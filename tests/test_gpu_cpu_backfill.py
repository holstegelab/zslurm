"""Automatic CPU backfill on GPU workers; no Slurm/GPU allocation needed."""
import pytest
import zslurm_gpu as gpu

from test_gpu import module, z, engine, submit, start  # noqa: F401 (fixtures)


def cpu(z, cores=4, memory=1024, runtime=30, priority=100, dependency=None):
    return submit(z, partition='compute', count=0, cores=cores, memory=memory,
                  runtime=runtime, priority=priority, dependency=dependency)


def granted(z, e, free_cpu=None, free_mem=None):
    return [g[0] for g in start(z, e, free_cpu, free_mem)]


def test_cpu_job_backfills_busy_gpu_worker_without_flag(z):
    e = engine(z)
    gpu_job = submit(z)
    assert granted(z, e) == [gpu_job]
    jid = cpu(z, cores=20)
    assert granted(z, e, e.cores - 4) == [jid]
    job = z.jobs.jobs_by_id[jid]
    assert job.state == 'RUNNING' and job.node_id == e.engine_id
    assert job.gpu_devices == [] and e.gpu_allocations == {gpu_job: ['GPU-A']}
    assert e.res_cpu_reserved == 24


def test_backfill_leaves_per_device_share_for_gpu_work(z):
    e = engine(z)
    submit(z)  # 4 cores/1 GPU: reserve max(1.25, 4) cores per device
    start(z, e)
    first, second = cpu(z, cores=20), cpu(z, cores=20)
    assert granted(z, e, e.cores - 4) == [first]
    assert z.jobs.jobs_by_id[second].state == 'PENDING'
    assert gpu.backfill_headroom(e, z.jobs.jobs_by_id.values(), z.status.config)[0] == 16
    # The second device's share is still free for another GPU job.
    other = submit(z)
    assert granted(z, e, e.cores - 24) == [other]


def test_queued_gpu_job_raises_reservation(z):
    e = engine(z)
    submit(z)
    start(z, e)
    submit(z, count=2, cores=40)  # 20 cores/device; waits for both devices
    small, large = cpu(z, cores=4), cpu(z, cores=5)
    assert granted(z, e, e.cores - 4) == [small]
    assert z.jobs.jobs_by_id[large].state == 'PENDING'


def test_memory_reservation_and_caps(z):
    e = engine(z)
    submit(z)
    start(z, e)
    z.status.config['gpu_cpu_backfill_max_cores'] = 8
    z.status.config['gpu_cpu_backfill_max_mem_mb'] = 2048
    too_many_cores, too_much_memory, fits = cpu(z, cores=9), cpu(z, memory=4096), cpu(z, cores=8)
    assert granted(z, e, e.cores - 4) == [fits]
    assert {z.jobs.jobs_by_id[j].state for j in (too_many_cores, too_much_memory)} == {'PENDING'}


def test_idle_gpu_worker_without_gpu_demand_takes_no_backfill(z):
    e = engine(z)
    jid = cpu(z)
    assert not start(z, e)
    assert z.jobs.jobs_by_id[jid].state == 'PENDING'
    # A dependency-blocked GPU job is not demand that keeps the pilot alive.
    submit(z, dependency='afterok:' + cpu(z, cores=100))
    assert not start(z, e)


def test_runnable_gpu_demand_opens_backfill_and_gpu_still_starts(z):
    e = engine(z)
    jid = cpu(z, cores=30, priority=200)
    gpu_job = submit(z, count=2, cores=8)
    assert granted(z, e) == [jid, gpu_job]


def test_backfill_can_be_disabled(z):
    e = engine(z)
    submit(z)
    start(z, e)
    z.status.config['gpu_cpu_backfill_enable'] = False
    jid = cpu(z)
    assert not start(z, e, e.cores - 4)
    assert z.jobs.jobs_by_id[jid].state == 'PENDING'


def test_backfill_respects_remaining_pilot_time(z):
    e = engine(z)
    e.timeleft = 3600
    submit(z)
    start(z, e)
    long_job, short_job = cpu(z, runtime=7200), cpu(z, runtime=600)
    assert granted(z, e, e.cores - 4) == [short_job]
    assert z.jobs.jobs_by_id[long_job].state == 'PENDING'


def test_phasing_out_gpu_worker_backfills_only_its_window(z):
    e = engine(z)
    e.timeleft = 6 * 3600
    gpu_job = submit(z, runtime=3 * 3600)
    start(z, e)
    z.jobs.jobs_by_id[gpu_job].starttime = None
    e.status, e.phaseout_reason = z.PHASING_OUT, 'consolidation'
    z.status.config['phaseout_backfill_min_job_age_sec'] = 0
    # Consolidation drain: window = 3 h residual work - 30 min margin.
    over, inside = cpu(z, runtime=3 * 3600), cpu(z, runtime=3600)
    assert granted(z, e, e.cores - 4) == [inside]
    assert z.jobs.jobs_by_id[over].state == 'PENDING'


def test_backfill_does_not_pin_gpu_worker_after_gpu_work_ends(z):
    e = engine(z)
    gpu_job = submit(z)
    start(z, e)
    running = cpu(z)
    assert granted(z, e, e.cores - 4) == [running]
    z.jobs.job_done(gpu_job, 0)
    later = cpu(z)
    assert not start(z, e, e.cores - 4)
    assert z.jobs.jobs_by_id[later].state == 'PENDING'
    assert z.jobs.jobs_by_id[running].state == 'RUNNING'  # never killed
    z.jobs.job_done(running, 0)
    assert not e.jobs and not e.res_cpu_reserved and not e.gpu_allocations


def test_lost_backfill_grant_is_replayed_not_regranted(z):
    e = engine(z)
    submit(z)
    start(z, e)
    jid = cpu(z, cores=30)
    first = z.jobs.request_jobs(e.engine_id, e.cores - 4, e.totmem, 'gpu')
    assert [g[0] for g in first] == [jid]
    assert first[0][4]['ZSLURM_GPUS'] == '0' and first[0][4]['ZSLURM_GPU_DEVICES'] == ''
    assert z.jobs.request_jobs(e.engine_id, e.cores - 4, e.totmem, 'gpu') == first


def test_backfill_never_takes_over_a_cpu_workers_grant(z):
    e, c = engine(z), engine(z, 'cpu', devices=())
    submit(z)
    start(z, e)
    jid = cpu(z)
    assert [g[0] for g in z.jobs.request_jobs('cpu', c.cores, c.totmem, 'compute')] == [jid]
    assert not z.jobs.request_jobs(e.engine_id, e.cores - 4, e.totmem, 'gpu')
    assert z.jobs.jobs_by_id[jid].node_id == 'cpu'


def test_backfill_lease_growth_stays_within_budget(z):
    e = engine(z)
    submit(z)
    start(z, e)
    jid = cpu(z, cores=30)
    start(z, e, e.cores - 4)
    assert z.jobs.resize_running_job(e.engine_id, jid, 10, 1024)['ok']
    other = cpu(z, cores=26)
    assert granted(z, e, e.cores - 14) == [other]
    result = z.jobs.resize_running_job(e.engine_id, jid, 30, 1024)
    assert not result['ok'] and result['code'] == 4
    assert z.jobs.resize_running_job(e.engine_id, jid, 10, 512)['ok']
    assert e.res_cpu_reserved == 40


def test_autogrow_credits_gpu_backfill_headroom(z):
    e = engine(z)
    submit(z)
    start(z, e)
    fits, too_big = cpu(z, cores=30), cpu(z, cores=30)
    pending = [z.jobs.jobs_by_id[j] for j in (fits, too_big)]
    assert z._cpu_backfill_unabsorbed(pending, [e], 0) == pending[1:]
    z.status.config['gpu_cpu_backfill_enable'] = False
    assert z._cpu_backfill_unabsorbed(pending, [e], 0) == pending


def test_idle_gpu_worker_is_not_credited_and_cpu_never_grows_gpu(z):
    e = engine(z)
    pending = [z.jobs.jobs_by_id[cpu(z)]]
    assert z._cpu_backfill_unabsorbed(pending, [e], 0) == pending
    assert z.compute_gpu_autogrow_plan([e])['best_nodes'] == 0


def test_handover_keeps_running_backfill_as_cpu_job(z, monkeypatch):
    e = engine(z, cid='123')
    submit(z)
    start(z, e)
    jid = cpu(z)
    start(z, e, e.cores - 4)
    monkeypatch.setattr(z, '_manager_descriptor', lambda *a, **k: {'instance': 'source', 'manager_uuid': 'source-uuid'})
    snapshot = z._build_handover_snapshot('ok', {'manager_uuid': 'target-uuid'})
    z._validate_gpu_handover_snapshot(snapshot)
    record = next(j for j in snapshot['jobs'] if str(j['jobid']) == str(jid))
    assert record['state'] == 'RUNNING' and record['ngpus'] == 0


def test_compute_autogrow_plan_ignores_absorbed_cpu_demand(z, monkeypatch):
    monkeypatch.setattr(z.zslurm_shared, 'slurm_partition_state_counts_by_scratch',
                        lambda *a, **k: {'normal': {'no_scratch': {'states': {'IDLE': 4}}}})
    z.status.autogrow_prefer_partitions = [('normal', False)]
    z.status.config['autogrow_require_idle_nodes'] = False
    e = engine(z)
    submit(z)
    start(z, e)
    cpu(z, cores=30)
    plan = z.compute_autogrow_plan([e], 'compute')
    assert plan['eligible_n'] == 0 and not plan.get('best_nodes')
    cpu(z, cores=30)
    plan = z.compute_autogrow_plan([e], 'compute')
    assert plan['eligible_n'] == 1 and plan['best_nodes'] == 1
