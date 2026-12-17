"""F2 (null vs missing vs 0 in connectivity), F3 (defaults reach the connectivity
diagnostic) and F5 (a failing railing diagnostic must not stop preparation, nor vanish)."""
from __future__ import annotations

import pytest

from ifc_relay.engineering.connectivity_service import analyze_connectivity
from tests.ifc_factory import Building, semantic_for
from tests.test_endpoint_validation import _model

FLOOR = [[-1, 0], [2, 0], [2, 2], [-1, 2]]


def _linked(group="obstacles", defaults=None, **fields):
    model = _model()
    model["areas"][0]["polygon"] = FLOOR
    if defaults is not None:
        model["defaults"] = defaults
    model[group] = [{"level_key": 1, "polygon": FLOOR, **fields}]
    return analyze_connectivity(model)["stairs_linked"]


@pytest.mark.parametrize("fields,expected", [
    ({}, 1),                              # missing -> default offset -2, height 1: ends below the floor
    ({"z_offset": None}, 1),              # null is "not specified": same as missing
    ({"z_offset": 0}, 0),                 # an explicit 0 is a value, not "use the default"
    ({"z_offset": 0, "height": None}, 0),
])
def test_z_offset_missing_null_and_zero_are_distinct(fields, expected):
    assert _linked(defaults={"z_offset": -2, "obstacle_height": 1.0}, **fields) == expected


@pytest.mark.parametrize("fields,expected", [
    ({"z_offset": 0}, 0),                 # missing -> default height 2.5 blocks
    ({"z_offset": 0, "height": None}, 0), # null -> default height 2.5 blocks
    ({"z_offset": 0, "height": 0}, 1),    # an explicit zero height blocks nothing
    ({"z_offset": 0, "height": 2.5}, 0),
])
def test_height_missing_null_and_zero_are_distinct(fields, expected):
    assert _linked(defaults={"obstacle_height": 2.5}, **fields) == expected


@pytest.mark.parametrize("group", ["walls", "columns", "obstacles"])
def test_null_fields_no_longer_abort_the_analysis(group):
    assert _linked(group, z_offset=None, height=None) == 0        # blocks like a record without the fields


@pytest.mark.parametrize("defaults", [None, {}, {"obstacle_height": None, "z_offset": None}])
def test_missing_or_null_defaults_use_the_engines_own_fallback(defaults):
    assert _linked(defaults=defaults, z_offset=0) == 0


@pytest.mark.parametrize("field", ["z_offset", "height"])
def test_a_non_numeric_value_is_still_an_error(field):
    with pytest.raises(ValueError):
        _linked(**{"z_offset": 0, "height": 1, field: "tall"})


def _building(tmp_path):
    b = Building([0, 3])
    for storey, z in zip(b.storeys, [0, 3]):
        b.slab([(-2, -2), (7, -2), (7, 5), (-2, 5)], z, storey)
    return b.write(tmp_path / "plain.ifc")


def test_connectivity_diagnostic_receives_the_models_own_defaults(tmp_path, monkeypatch):
    import ifc_relay.engineering.connectivity_service as connectivity_service

    captured = {}
    real = connectivity_service.analyze_connectivity

    def spy(model, **kwargs):
        captured.update(model)
        return real(model, **kwargs)

    monkeypatch.setattr(connectivity_service, "analyze_connectivity", spy)
    sem = semantic_for(_building(tmp_path))
    assert captured["defaults"] == sem["defaults"] and sem["defaults"]["obstacle_height"] == 1.2
    assert "error" not in sem["ifc_semantic"]["connectivity"]


def test_a_failing_railing_diagnostic_does_not_stop_preparation_and_is_reported(tmp_path, monkeypatch):
    import ifc_relay.engineering.railing_diagnostics as railing_diagnostics
    from ifc_relay.engineering.gate_service import gate_items

    def broken(*args, **kwargs):
        raise RuntimeError("degenerate railing geometry")

    path = _building(tmp_path)
    healthy = semantic_for(path)
    assert healthy["ifc_semantic"]["railing_interference_error"] is None

    monkeypatch.setattr(railing_diagnostics, "railing_interference", broken)
    sem = semantic_for(path)
    info = sem["ifc_semantic"]
    assert info["railing_interference"] == []
    assert "RuntimeError: degenerate railing geometry" in info["railing_interference_error"]
    assert any("degenerate railing geometry" in w for w in info["warnings"])
    assert sem["areas"] == healthy["areas"]            # nothing else about the model changed
    item = next(i for i in gate_items(sem, None) if i["id"] == "railing_diagnostic_failed")
    assert item["policy"] == "check"
    assert not any(i["id"] == "railing_diagnostic_failed" for i in gate_items(healthy, None))
