"""Corroborate an unresolved upper end with its IFC treads and receiving floor."""
from __future__ import annotations

from collections import defaultdict
import math

import numpy as np
from ifcopenshell.util.unit import get_prefix_multiplier
from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

from ifc_relay.engineering.stair_geometry import AREA_EPS, StairFrame, mesh_triangles


TREAD_ELEVATION_TOLERANCE_M = 0.005
MIN_EDGE_CONTACT = 0.99
CORRECTION_REASON = "last_full_tread_plus_ifc_riser"


def _length_scale(unit, visited=()):
    if unit is None or getattr(unit, "UnitType", None) != "LENGTHUNIT" or unit.id() in visited:
        raise ValueError("unsupported_length_unit")
    if unit.is_a("IfcSIUnit") and unit.Name == "METRE":
        return get_prefix_multiplier(unit.Prefix)
    if unit.is_a() == "IfcConversionBasedUnit":
        factor = unit.ConversionFactor
        return float(factor.ValueComponent.wrappedValue) * _length_scale(factor.UnitComponent, (*visited, unit.id()))
    raise ValueError("unsupported_length_unit")


def _flight_dimensions(flight, project_scale, tolerance):
    psets = [r.RelatingPropertyDefinition for r in flight.IsDefinedBy
             if r.is_a("IfcRelDefinesByProperties") and r.RelatingPropertyDefinition.is_a("IfcPropertySet")
             and r.RelatingPropertyDefinition.Name == "Pset_StairFlightCommon"]
    if len(psets) != 1:
        raise ValueError("ambiguous_stair_properties" if psets else "missing_stair_property_set")
    dimensions = {}
    evidence = {}
    for name in ("RiserHeight", "TreadLength"):
        matches = [p for p in psets[0].HasProperties if p.Name == name]
        if len(matches) != 1:
            raise ValueError("ambiguous_stair_properties" if matches else "missing_stair_properties")
        prop = matches[0]
        nominal = prop.NominalValue if prop.is_a("IfcPropertySingleValue") else None
        if nominal is None or nominal.is_a() not in {"IfcPositiveLengthMeasure", "IfcLengthMeasure"}:
            raise ValueError("untyped_stair_dimension")
        scale = _length_scale(prop.Unit) if prop.Unit is not None else project_scale
        metres = float(nominal.wrappedValue) * scale
        if not math.isfinite(metres) or metres <= tolerance:
            raise ValueError("invalid_stair_dimension")

        direct = getattr(flight, name, None)
        if direct is not None:
            direct = float(direct)
            if not math.isfinite(direct) or direct <= 0:
                raise ValueError("invalid_stair_dimension")
        dimensions[name] = metres
        evidence[name] = {"property_m": metres, "property_unit_scale": scale, "direct_value": direct,
                          "direct_project_m": direct * project_scale if direct is not None else None,
                          "direct_interpretation": None}
    direct = [row for row in evidence.values() if row["direct_value"] is not None]
    if direct:
        # Prefer the declared unit. An exporter can write both direct dimensions
        # in a different unit; require one common interpretation and later mesh proof.
        def agrees(scale):
            return all(abs(row["direct_value"]*scale - row["property_m"]) <= tolerance for row in direct)

        if agrees(project_scale):
            label = "project_length_unit"
        else:
            alternatives = [name for name, scale in (("metre", 1.0), ("international_foot", .3048)) if agrees(scale)]
            label = (f"{alternatives[0]}_requires_tread_corroboration"
                     if len(direct) == 2 and len(alternatives) == 1 else "conflicting")
        for row in direct:
            row["direct_interpretation"] = label
    return dimensions["RiserHeight"], dimensions["TreadLength"], evidence


def ordinary_attribute_riser(flight, project_scale):
    """Keep the existing direct-riser path unless instance dimensions dispute it."""
    riser = getattr(flight, "RiserHeight", None)
    if not riser:
        return None
    try:
        _, _, evidence = _flight_dimensions(flight, project_scale, TREAD_ELEVATION_TOLERANCE_M)
    except ValueError as exc:
        return float(riser)*project_scale if str(exc) == "missing_stair_property_set" else None
    except (AttributeError, TypeError):
        return None
    return (float(riser)*project_scale
            if evidence["RiserHeight"]["direct_interpretation"] == "project_length_unit" else None)


def _horizontal_faces(mesh, frame):
    groups = defaultdict(list)
    for face in mesh_triangles(mesh):
        u, v = face[1] - face[0], face[2] - face[0]
        if np.ptp(face[:, 2]) > 1e-5 or u[0]*v[1] - u[1]*v[0] <= AREA_EPS:
            continue
        local = face[:, :2] - frame.origin
        groups[round(float(face[0, 2]), 5)].append(Polygon(np.column_stack((local @ frame.run, local @ frame.cross))))
    return [(z, unary_union(parts)) for z, parts in sorted(groups.items(), reverse=True)]


def propose_upper_end(flight, entity, mesh, source_surfaces, floors, heights, project_scale, *,
                      elevation_tolerance=TREAD_ELEVATION_TOLERANCE_M, min_edge_contact=MIN_EDGE_CONTACT):
    """Return the evidence and proposed level. Exit obstruction is checked by the caller."""
    original = flight["endpoint_support"]["end"]
    evidence = {"previous_level_key": flight["end_level"], "previous_z_offset_m": flight["end_z_offset"],
                "previous_endpoint_z_m": heights[flight["end_level"]] + flight["end_z_offset"],
                "previous_reason": original["reason"], "mesh_top_z_m": flight["z_top"],
                "elevation_tolerance_m": elevation_tolerance, "min_edge_contact": min_edge_contact}

    def reject(reason):
        return {**evidence, "reason": reason}, None

    if flight["endpoint_support"]["start"]["status"] == "unresolved":
        return reject("lower_end_unresolved")
    if (not entity.is_a("IfcStairFlight") or flight["steps_source"] != "ifc_attribute"
            or flight["direction_status"] != "derived_from_geometry"):
        return reject("requires_straight_flight_and_ifc_riser_count")
    try:
        riser, going, dimensions = _flight_dimensions(entity, project_scale, elevation_tolerance)
    except (AttributeError, TypeError, ValueError) as exc:
        return reject(str(exc) if isinstance(exc, ValueError) else "invalid_stair_properties")
    evidence["ifc_dimensions"] = dimensions
    if any(d["direct_interpretation"] == "conflicting" for d in dimensions.values()):
        return reject("conflicting_ifc_dimensions")
    frame = StairFrame.from_flight(flight)
    faces = _horizontal_faces(mesh, frame)
    treads = [(z, poly) for z, poly in faces
              if poly.area >= .90 * frame.width * going and poly.bounds[3]-poly.bounds[1] >= .95 * frame.width
              and abs(poly.bounds[2]-poly.bounds[0]-going) <= elevation_tolerance]
    if len(treads) < 2 or len(faces) < 3:
        return reject("treads_disagree_with_ifc_dimensions")
    strip_z, strip = faces[0]
    (last_z, last), (prior_z, prior) = treads[:2]
    evidence.update(last_full_tread_z_m=last_z, preceding_full_tread_z_m=prior_z,
                    last_full_tread_going_m=last.bounds[2]-last.bounds[0],
                    measured_riser_m=last_z-prior_z, terminal_strip_depth_m=strip.bounds[2]-strip.bounds[0])
    if (abs(strip_z-flight["z_top"]) > elevation_tolerance or strip_z <= last_z
            or strip.bounds[2]-strip.bounds[0] >= .25 * going
            or abs(strip.bounds[2]-frame.length) > elevation_tolerance
            or not -elevation_tolerance <= frame.length-last.bounds[2] <= .25 * going
            or abs(last_z-prior_z-riser) > elevation_tolerance
            or abs(last.bounds[0]-prior.bounds[0]-going) > elevation_tolerance):
        return reject("treads_disagree_with_ifc_dimensions")
    target_z = last_z + riser
    lower_z = heights[flight["start_level"]] + flight["start_z_offset"]
    evidence.update(target_z_m=target_z, lower_z_m=lower_z, ifc_riser_count=flight["steps"])
    if abs(target_z - lower_z - flight["steps"]*riser) > elevation_tolerance:
        return reject("target_disagrees_with_ifc_riser_count")

    edge = LineString(flight["top_edge"])
    parent = flight.get("ifc_parent_global_id")
    hits = []
    for surface in source_surfaces:
        level = surface["level_key"]
        z = heights[level]
        if (level == flight["start_level"] or (parent and surface.get("parent_guid") not in {None, parent})
                or abs(surface["z"]-target_z) > elevation_tolerance or abs(z-target_z) > elevation_tolerance
                or not 0 < z-flight["z_top"] < riser):
            continue
        hits.append({"level_key": level, "global_id": surface["global_id"], "source_floor_z_m": surface["z"],
                     "source_gap_m": surface["polygon"].distance(edge),
                     "source_contact_m": surface["polygon"].intersection(edge).length,
                     "exported_contact_m": floors.get(level, Polygon()).intersection(edge).length})
    evidence["receiving_candidates"] = sorted(hits, key=lambda h: (h["source_gap_m"], -h["source_contact_m"]))
    if not hits:
        return reject("no_receiving_floor_at_target_elevation")
    eligible = [h for h in hits if h["source_contact_m"] >= min_edge_contact * edge.length]
    if not eligible:
        return reject("insufficient_source_edge_contact")
    eligible = [h for h in eligible if h["exported_contact_m"] >= min_edge_contact * edge.length]
    if not eligible:
        return reject("insufficient_exported_edge_contact")
    if len({h["level_key"] for h in eligible}) != 1:
        return reject("ambiguous_receiving_levels")
    winner = max(eligible, key=lambda h: h["source_contact_m"])
    return {**evidence, "reason": CORRECTION_REASON}, winner
