"""Autogrow with one preferred entry that names several partitions ("normal,infinite")."""
from unittest import mock

import pytest

from test_autogrow_fat_policy import add_jobs, module, queue_pilot, z  # noqa: F401

PART = 'normal,infinite'


@pytest.fixture
def spider(z):
    z.status.autogrow_prefer_partitions = [(PART, False)]
    z.status.autogrow_fallback_partition = PART
    z.status.default_partition = PART
    z.status.autogrow_fat_partitions = []
    z.status.autogrow_engine_cores = 64
    z.status.node_profiles = {PART: {'cores': 64, 'mem_gb': 256}}
    return z


def plan(z):
    occupancy = {PART: {'scratch': {'states': {}}, 'no_scratch': {'states': {}}}}
    with mock.patch.object(z.zslurm_shared, 'slurm_partition_state_counts_by_scratch',
                           return_value=occupancy):
        return z.compute_autogrow_plan([], 'compute')


def test_profile_configured_under_the_combined_name_is_used(spider):
    assert spider.compute_partition_profile(PART) == {'cores': 64, 'mem_gb': 256}


def test_members_are_still_combined_without_an_exact_profile(spider):
    spider.status.node_profiles = {'normal': {'cores': 64, 'mem_gb': 512},
                                   'infinite': {'cores': 48, 'mem_gb': 768}}
    assert spider.compute_partition_profile(PART) == {'cores': 48.0, 'mem_gb': 512.0}


def test_growth_is_sized_with_the_combined_profile(spider):
    # 11 jobs of 68 GiB need three 256 GiB pilots; a missing profile counted as
    # 1 core / 1 GiB and asked for 151 pilots (capped at 40 in production).
    add_jobs(spider, 11, cpu=2.35, mem_mb=69632)
    result = plan(spider)
    assert result['best_part'] == PART
    assert result['raw_best_nodes'] == 3
    assert 1 <= result['best_nodes'] <= 3


def test_queued_combined_pilot_is_credited_at_its_own_capacity(spider):
    # queue_pilot() reports 128 cores / 224 GiB: enough for this backlog, while
    # the 64-core profile would not be.
    add_jobs(spider, 100)
    queue_pilot(spider, 'q1', PART)
    result = plan(spider)
    assert result['raw_best_nodes'] == 0
    assert result['best_nodes'] == 0
