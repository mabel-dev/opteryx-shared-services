"""The region table and the rule that a service reads only its own region."""

import pytest

from opteryx_shared_services import regions


@pytest.fixture(autouse=True)
def _no_region_set(monkeypatch):
    monkeypatch.delenv(regions.REGION_VARIABLE, raising=False)


def test_no_region_means_the_default_for_workspaces_and_services():
    assert regions.get_region(None) is regions.own_region()
    assert regions.own_region().name == "gcp-us-east1"


def test_the_default_region_keeps_todays_queues():
    region = regions.get_region(None)
    assert (region.interactive_pool, region.background_pool) == ("interactive", "background")


def test_a_service_reads_its_own_region_and_no_other(monkeypatch):
    assert regions.refusal("workspace 'a'", None) is None
    message = regions.refusal("workspace 'a'", "aws-us-east-1")
    assert "workspace 'a' is in aws-us-east-1" in message
    assert "https://odata.aws-us-east-1.opteryx.app" in message

    monkeypatch.setenv(regions.REGION_VARIABLE, "aws-us-east-1")
    assert regions.refusal("workspace 'a'", "aws-us-east-1") is None
    assert "gcp-us-east1" in regions.refusal("workspace 'a'", None)


@pytest.mark.parametrize("name", ["", "aws-eu-west-1", "AWS-US-EAST-1"])
def test_an_unknown_region_is_an_error_never_the_default(monkeypatch, name):
    assert "isn't a region" in regions.refusal("workspace 'a'", name)
    with pytest.raises(ValueError, match="unknown region"):
        regions.get_region(name)
    monkeypatch.setenv(regions.REGION_VARIABLE, name)
    with pytest.raises(ValueError, match="unknown region"):
        regions.own_region()


def test_no_two_regions_share_a_queue():
    queues = [{r.interactive_pool, r.background_pool} for r in regions.REGIONS.values()]
    assert len(set.union(*queues)) == sum(len(q) for q in queues)
