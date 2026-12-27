"""The curated top-level public API (`__init__.py`'s `_LAZY_IMPORTS` +
`__getattr__`) must actually resolve every name it advertises in `__all__`."""
import tomllib
from pathlib import Path

import multilayer_optical_network


def test_all_public_names_resolve_to_importable_objects():
    for name in multilayer_optical_network.__all__:
        obj = getattr(multilayer_optical_network, name)
        assert obj is not None, f"{name!r} resolved to None"


def test_the_real_network_is_public():
    assert {"RealNetwork", "load_real_network", "sync_failures", "both_networks"} <= set(
        multilayer_optical_network.__all__)


def test_the_version_is_the_same_in_both_places():
    project = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert multilayer_optical_network.__version__ == project["project"]["version"]
