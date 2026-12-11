"""job_id_floor keeps IDs above those recorded by earlier managers."""
import threading
from types import SimpleNamespace
from unittest import mock
import xmlrpc.client

import pytest

from tests.test_manager_handover import load_zslurm


ARGS = ('job', 'true', '/work', {}, 1, 1000, 600, 0, None, 0, 0, 0, 0, 0, 0,
        'compute', 0, None, '', 'no', 0, 'owner')


@pytest.fixture(scope="module")
def module():
    return load_zslurm()


@pytest.fixture
def z(module):
    module.gb.lock = threading.RLock()
    module.gb.log_file = None
    module.jobs = module.JobManager()
    module.engines = module.EngineManager()
    module.status.instance_name = "source"
    module.status.manager_uuid = "source-uuid"
    module.status.handover_owned_aliases = set()
    module.status.config = {"autogrow_max_compute_nodes": 40}
    return module


def submit(z, token=None):
    return int(z.jobs.submit_job(*ARGS, token))


@pytest.mark.parametrize("value", [-1, "x", 1.5, True, 2000000001, [3]])
def test_invalid_floor_is_rejected(z, value):
    with pytest.raises(ValueError):
        z._cfg_job_id_floor(value)


def test_config_and_option_combine_to_larger_floor(z):
    assert z._cfg_job_id_floor(None, None) == 0
    assert z._cfg_job_id_floor("", None) == 0
    assert z._cfg_job_id_floor(5000000, None) == 5000000
    assert z._cfg_job_id_floor("5000000", 7000000) == 7000000
    assert z._cfg_job_id_floor(9000000, 7000000) == 9000000


def test_ids_start_at_floor_and_never_decrease(z):
    z.jobs.jobid_counter = 12
    assert z.jobs.apply_jobid_floor(5000000) == 5000000
    assert submit(z, "a") == 5000000
    assert submit(z, "b") == 5000001
    # A lower floor (or reapplying) never moves the counter backwards.
    z.jobs.apply_jobid_floor(10)
    assert submit(z, "c") == 5000002
    health = z.ping()
    assert health["job_id_floor"] == 5000000
    assert health["next_job_id"] == 5000003


def test_floor_below_random_start_keeps_counter(z):
    z.jobs.jobid_counter = 800000
    z.jobs.apply_jobid_floor(100)
    assert submit(z) == 800000


def handover(z, source_counter, source_floor, target_counter, target_floor,
             legacy=False):
    z.jobs.jobid_counter = source_counter
    z.jobs.jobid_floor = source_floor
    with mock.patch.object(z, '_manager_descriptor', return_value={
            'instance': 'source', 'manager_uuid': 'source-uuid'}):
        snapshot = z._build_handover_snapshot('ids', {'manager_uuid': 't'})
    snapshot = xmlrpc.client.loads(
        xmlrpc.client.dumps((snapshot,), allow_none=True))[0][0]
    if legacy:
        snapshot['manager'].pop('job_id_floor')
    z.jobs = z.JobManager()
    z.engines = z.EngineManager()
    z.jobs.jobid_counter = target_counter
    z.jobs.apply_jobid_floor(target_floor)
    z.status.instance_name = 'target'
    z.status.manager_uuid = 'target-uuid'
    z._apply_handover_snapshot(snapshot)
    return z.jobs


@pytest.mark.parametrize("source_counter,source_floor,target_counter,target_floor,expected", [
    (6000050, 6000000, 10, 0, 6000050),          # source issued IDs dominate
    (6000050, 6000000, 10, 9000000, 9000000),    # target floor dominates
    (6000050, 6000000, 7000000, 0, 7000000),     # target counter never decreases
    (20, 0, 10, 0, 20),                           # default behaviour unchanged
])
def test_handover_never_goes_below_issued_ids_or_floor(
        z, source_counter, source_floor, target_counter, target_floor, expected):
    jobs = handover(z, source_counter, source_floor, target_counter, target_floor)
    assert jobs.jobid_counter == expected
    assert jobs.jobid_floor == max(source_floor, target_floor)
    assert submit(z) == expected


def test_legacy_snapshot_without_floor_still_bounded_by_counter(z):
    jobs = handover(z, 6000050, 6000000, 10, 0, legacy=True)
    assert jobs.jobid_counter == 6000050
    assert jobs.jobid_floor == 0


def test_invalid_floor_fails_before_instance_registration(z, monkeypatch):
    monkeypatch.setattr(z.zslurm_shared, "get_config",
                        lambda *a, **k: {"job_id_floor": -5})
    monkeypatch.setattr(z, "_ensure_unique_instance",
                        lambda *a, **k: pytest.fail("instance registered"))
    monkeypatch.setattr(z, "_cleanup_unreachable_instances",
                        lambda: pytest.fail("cleanup ran"))
    with pytest.raises(ValueError):
        z.main_headless(SimpleNamespace(job_id_floor=None, recover_instance=None))
    monkeypatch.setattr(z.zslurm_shared, "get_config", lambda *a, **k: {})
    with pytest.raises(ValueError):
        z.main_headless(SimpleNamespace(job_id_floor=-1, recover_instance=None))
