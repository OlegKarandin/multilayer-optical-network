"""A short run of the random-operation hunt, always with the same seeds. See
`random_operations.py` for how to run a long one."""
import pytest

from multilayer_optical_network.gnpy_adapter import adapter
from multilayer_optical_network.model import spectrum
from tests import random_operations


@pytest.mark.parametrize("slots, first", [(48, 0), (4, 100)])
def test_random_operations_find_nothing(monkeypatch, slots, first):
    monkeypatch.setattr(spectrum, "_DEFAULT_NUM_SLOTS", slots)
    monkeypatch.setattr(adapter, "gated_qot", random_operations.fake_gated)
    reports = random_operations.hunt(first, first + 8, 25)
    assert not reports, "\n".join(reports)


def test_the_hunt_notices_a_planted_fault(monkeypatch):
    """A hunt that can find nothing proves nothing: here a lookup that always answers
    "no service affected" must be reported."""
    monkeypatch.setattr(adapter, "gated_qot", random_operations.fake_gated)
    monkeypatch.setattr(random_operations, "affected_services", lambda model, asset: ())
    reports = random_operations.hunt(0, 3, 25)
    assert any("affected_services" in r or "exposure" in r for r in reports)
