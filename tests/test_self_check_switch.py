"""How the suite itself uses the self-check (see conftest.py)."""
import os

import pytest

from multilayer_optical_network.model import self_check


@pytest.mark.skipif(os.environ.get("OPTICAL_NET_SELF_CHECK") == "0", reason="switched off")
def test_tests_run_with_the_self_check_on():
    assert self_check.ENABLED


@pytest.mark.no_self_check(reason="proves that the marker works")
def test_a_marked_test_runs_without_it():
    assert not self_check.ENABLED
