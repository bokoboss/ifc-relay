from copy import deepcopy

import pytest
from shapely.geometry import box

from ifc_relay.engineering.railing_diagnostics import railing_interference


def polygon(x0, y0, x1, y1):
    return [list(point) for point in list(box(x0, y0, x1, y1).exterior.coords)[:-1]]


@pytest.mark.parametrize("base,reason,in_band", [
    (.5, "extrusion_only_at_reference_plane", True),
    (0., "source_face_at_reference_plane", True),
    (3., "xy_overlap_without_plane_contact", False),
])
def test_sloped_panel_is_compared_at_its_local_height(base, reason, in_band):
    # A vertical panel follows a 1:1 flight with a constant base clearance.
    rail = {"type": "IfcRailing", "ifc_entity_id": 1, "ifc_global_id": "panel",
            "level_key": 1, "key": 31, "z_offset": base, "height": 2.5,
            "polygon": polygon(0, .4, 2, .5)}
    mesh = {"vertices": [0,.45,base, 2,.45,base+2, 2,.45,base+2.5, 0,.45,base+.5],
            "indices": [0,1,2, 0,2,3]}
    flight = {"key": 41, "ifc_global_id": "flight", "start_level": 1, "end_level": 2,
              "start_z_offset": 0, "end_z_offset": 0, "polygon": [[0,0],[0,1],[2,1],[2,0]]}
    levels = [{"key": 1, "z": 0}, {"key": 2, "z": 2}]
    before = deepcopy(rail)
    [row] = railing_interference(levels, [], [flight], [rail], {1:mesh})
    assert row["reason"] == reason and row["source_face_in_walking_band"] is in_band
    assert row["source_minus_plane_m"] == pytest.approx([base, base + .5])
    assert row["target_source_global_ids"] == ["flight"]
    if reason == "extrusion_only_at_reference_plane":
        assert row["extrusion_plane_area_outside_source_z_bracket_m2"] > 0
    assert rail == before and row["disposition"] == "engineering_review"


def test_landing_uses_world_z_and_clips_mesh_to_overlap():
    levels = [{"key": 1, "z": 10}, {"key": 901, "z": 11}]
    area = {"key": 11, "generated_level": True, "landing_support": True, "level_key": 901,
            "polygon": polygon(1, 0, 2, 2), "ifc_source_global_ids": ["slab"]}
    rail = {"type": "IfcRailing", "ifc_entity_id": 1, "ifc_global_id": "panel", "key": 31,
            "level_key": 1, "height": 4, "z_offset": 0, "polygon": polygon(0, 0, 4, 1)}
    # The only near vertex belongs to the part outside the landing.
    mesh = {"vertices": [0,0,10, 4,0,14, 4,1,14], "indices": [0,1,2]}
    [row] = railing_interference(levels, [area], [], [rail], {1:mesh})
    assert row["local_source_world_z"] == pytest.approx([11, 12])
    assert row["target_levels"] == [901] and row["extrusions"][0]["level_key"] == 1
    assert row["target_source_global_ids"] == ["slab"] and row["reason"] == "source_face_at_reference_plane"
    mask = {"type": "walkable_void_mask", "level_key": 901, "polygon": area["polygon"]}
    assert railing_interference(levels, [area], [], [rail, mask], {1:mesh}) == []


def test_mesh_enclosing_the_plane_is_not_reported_as_extrusion_only():
    area = {"key": 12, "generated_level": True, "landing_support": True, "level_key": 1,
            "polygon": polygon(.5, .5, 1, 1), "ifc_source_global_ids": ["slab"]}
    rail = {"type": "IfcRailing", "ifc_entity_id": 1, "ifc_global_id": "panel", "key": 31,
            "level_key": 1, "height": 2, "z_offset": -1, "polygon": polygon(0, 0, 2, 2)}
    mesh = {"vertices": [0,0,-1, 2,0,-1, 2,2,-1, 0,2,-1, 0,0,1, 2,0,1, 2,2,1, 0,2,1],
            "indices": [0,1,2, 0,2,3, 4,5,6, 4,6,7]}
    [row] = railing_interference([{"key": 1, "z": 0}], [area], [], [rail], {1:mesh})
    assert row["reason"] == "source_extents_bracket_reference_plane"
    assert row["extrusion_plane_area_outside_source_z_bracket_m2"] == pytest.approx(0)


def test_contact_and_excess_extrusion_can_coexist_on_the_same_landing():
    area = {"key": 12, "generated_level": True, "landing_support": True, "level_key": 1,
            "polygon": polygon(0, 0, 2, 1), "ifc_source_global_ids": ["slab"]}
    rail = {"type": "IfcRailing", "ifc_entity_id": 1, "ifc_global_id": "panel", "key": 31,
            "level_key": 1, "height": 2, "z_offset": -1, "polygon": area["polygon"]}
    # Two sloping triangles cross the plane at x=1. The vertical end face
    # contributes a projected line to the overlay, with zero footprint area.
    mesh = {"vertices": [0,0,-1, 0,1,-1, 2,1,1, 2,0,1, 2,0,0],
            "indices": [0,1,2, 0,2,3, 2,3,4]}
    [row] = railing_interference([{"key": 1, "z": 0}], [area], [], [rail], {1: mesh})
    assert row["reason"] == "source_face_at_reference_plane"
    # Existing 5 mm vertical tolerance gives a 10 mm wide band at 1:1 slope.
    assert row["extrusion_plane_area_outside_source_z_bracket_m2"] == pytest.approx(1.99)


def test_disconnected_source_component_can_touch_outside_exported_footprint():
    levels = [{"key": 1, "z": 0}, {"key": 901, "z": 1.5}]
    landing = {"key": 11, "generated_level": True, "landing_support": True, "level_key": 901,
               "polygon": polygon(4, 0, 5, 1)}
    rail = {"type": "IfcRailing", "ifc_entity_id": 1, "ifc_global_id": "rail", "key": 31,
            "level_key": 1, "height": 2, "z_offset": 0, "polygon": polygon(0, 0, 2, 2)}
    mesh = {"vertices": [0,0,0, 2,0,0, 0,2,0, 4,0,1.5, 5,0,1.5, 4,1,1.5],
            "indices": [0,1,2, 3,4,5]}
    before = deepcopy((rail, mesh))
    gap = {**landing, "key": 12, "polygon": polygon(2.5, 0, 3, 1)}
    [row] = railing_interference(levels, [landing, gap], [], [rail], {1: mesh})
    assert row["target_key"] == 11 and row["reason"] == "source_face_at_reference_plane"
    assert row["source_face_at_plane_outside_exported_footprint"]
    assert row["xy_overlap_m2"] == 0 and not row["extrusions"][0]["at_reference_plane"]
    assert row["local_source_world_z"] == [1.5, 1.5]
    assert (rail, mesh) == before
