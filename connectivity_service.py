"""Pedestrian connectivity diagnostic on the semantic model - geometry only (P1-04).

This is a pre-flight diagnostic, not routing verification: it does not know
origins, exits, clear widths or Viswalk's route choice. "Connected" here means
the free walking space touches; it does not mean every person can reach an exit.

Geometry can be valid while people still cannot get anywhere: a room whose door
was not converted, a floor reached by no stair. This builds a graph:

* node  = a connected piece of free walking space on one level
          (walkable areas of the level minus wall/column/obstacle footprints)
* edge  = a stair/ramp whose bottom end touches one node and top end another

and reports every zone that cannot be reached from the largest network, or -
when the engineer marked exits/origins on the plan (``anchors``) - every zone
that cannot be reached from any marked exit. It runs
on the semantic model alone (no Vissim) and never changes the model.
"""
from __future__ import annotations

import math
from typing import Any

from shapely import from_wkb
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from semantic_geometry import polygon_components

# Free-space pieces smaller than this are slivers between touching obstacles.
MIN_ZONE_AREA = 1.0
# Obstacles starting this high above their level do not block walking.
HEADROOM_CLEAR = 2.0
# The Geometry Engine requires more than this intersection area at a ramp end.
END_AREA_M2 = 1e-6


def _poly(points: list[list[float]] | None) -> Polygon | None:
    if not points or len(points) < 3:
        return None
    p = Polygon(points)
    return p if p.is_valid else p.buffer(0)


def _footprint(rec: dict[str, Any]) -> Any:
    if rec.get("polygon"):
        return _poly(rec["polygon"])
    if rec.get("start") and rec.get("end"):
        return LineString([rec["start"], rec["end"]]).buffer(float(rec.get("thickness") or 0.1) / 2, cap_style=2)
    if rec.get("center"):
        cx, cy = rec["center"]
        if rec.get("shape") == "circle":
            return Point(cx, cy).buffer(float(rec.get("diameter") or 0.3) / 2)
        w, d = float(rec.get("width") or 0.3), float(rec.get("depth") or 0.3)
        a = math.radians(float(rec.get("rotation_deg") or 0.0))
        ux, uy, vx, vy = math.cos(a) * w / 2, math.sin(a) * w / 2, -math.sin(a) * d / 2, math.cos(a) * d / 2
        return Polygon([(cx - ux - vx, cy - uy - vy), (cx + ux - vx, cy + uy - vy),
                        (cx + ux + vx, cy + uy + vy), (cx - ux + vx, cy - uy + vy)])
    return None


def _ends(vc: dict[str, Any]) -> tuple[Any, Any]:
    pts = vc.get("polygon") or []
    if len(pts) == 4:
        polygon = _poly(pts)
        return tuple(LineString(edge).buffer(.1, cap_style=2).intersection(polygon)
                     for edge in (pts[:2], pts[2:]))
    if vc.get("bottom_edge") and vc.get("top_edge"):
        return LineString(vc["bottom_edge"]), LineString(vc["top_edge"])
    c = _poly(pts).centroid if pts else Point(0, 0)
    return c, c


def _number(rec: dict[str, Any], defaults: dict[str, Any], key: str, default_key: str, fallback: float) -> float:
    """A record's numeric field, as the Geometry Engine reads it.

    Absent or null means "not specified": the model default applies, then the
    engine's own fallback. An explicit 0 is a real value and is kept (``x or
    default`` would discard it). A value that is not a number still raises: that is
    bad input, not an unspecified field."""
    for value in (rec.get(key), defaults.get(default_key)):
        if value is not None:
            return float(value)
    return float(fallback)


def corridor_identity(flight: dict[str, Any]) -> str | None:
    if not (flight.get("corridor_count", 0) > 1 or flight.get("corridor_index", 0) > 1):
        return None
    if flight.get("stair_output_identity"):
        return flight["stair_output_identity"]
    guid, index = flight.get("ifc_global_id"), flight.get("corridor_index")
    return f"{guid}:{index}" if guid and index else f"corridor-output:{flight['key']}"


def walking_blockers(model: dict[str, Any]) -> dict[int, list[Any]]:
    blockers: dict[int, list[Any]] = {}
    defaults = model.get("defaults") or {}
    for key, height_key, fallback in (("walls", "wall_height", 3.), ("columns", "column_height", 3.),
                                      ("obstacles", "obstacle_height", 1.)):
        for rec in model.get(key, []):
            if rec.get("type") != "walkable_void_mask":
                base = _number(rec, defaults, "z_offset", "z_offset", 0.)
                height = _number(rec, defaults, "height", height_key, fallback)
                if base >= HEADROOM_CLEAR or base + height <= 0:
                    continue
            geom = _footprint(rec)
            if geom is not None and not geom.is_empty:
                blockers.setdefault(int(rec["level_key"]), []).append(geom)
    return blockers


def analyze_connectivity(model: dict[str, Any], *, zones_out: list | None = None,
                         bindings_out: dict[str, list[bool]] | None = None) -> dict[str, Any]:
    levels = {int(l["key"]): l for l in model.get("levels", [])}
    blockers = walking_blockers(model)
    endpoint_probes: dict[int, list[Any]] = {}
    for vc in model.get("vertical_connections", []):
        for end, geom in zip(("start", "end"), _ends(vc)):
            support = vc.get("endpoint_support", {}).get(end, {})
            if support.get("status") != "unresolved":
                support_key = int(support.get("level_key", vc[f"{end}_level"]))
                endpoint_probes.setdefault(support_key, []).append(geom)
    landing_floors: dict[int, Any] = {}
    for a in model.get("areas", []):
        if a.get("landing_support"):
            key = int(a["level_key"])
            landing_floors[key] = unary_union([landing_floors.get(key, Polygon()), _poly(a["polygon"])])
    nodes: list[dict[str, Any]] = []
    by_level: dict[int, list[int]] = {}
    for level_key in sorted({int(a["level_key"]) for a in model.get("areas", [])}):
        floor = unary_union([p for a in model["areas"] if int(a["level_key"]) == level_key
                             for p in [_poly(a.get("polygon"))] if p is not None])
        if blockers.get(level_key):
            floor = floor.difference(unary_union(blockers[level_key]))
        parts = polygon_components(floor)
        for part in parts:
            small_support = (level_key in landing_floors and part.intersection(landing_floors[level_key]).area > 1e-8
                             and any(part.intersects(end) for end in endpoint_probes.get(level_key, [])))
            if part.is_empty or (part.area < MIN_ZONE_AREA and not small_support):
                continue
            by_level.setdefault(level_key, []).append(len(nodes))
            nodes.append({"level_key": level_key, "geom": part})

    parent = list(range(len(nodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def touching(level_key: int, end: Any) -> list[int]:
        hits = []
        for i in by_level.get(level_key, []):
            contact = nodes[i]["geom"].intersection(end)
            # Older inputs can supply an explicit edge instead of a ramp polygon.
            if contact.area > END_AREA_M2 or (end.geom_type == "LineString" and contact.length > 0):
                hits.append(i)
        return hits

    stair_links = []
    dangling = []
    for vc in model.get("vertical_connections", []):
        bottom, top = _ends(vc)
        hits = []
        engineering_uids = []
        reasons = {}
        for end, geom in (("start", bottom), ("end", top)):
            key = int(vc[f"{end}_level"])
            support = vc.get("endpoint_support", {}).get(end, {})
            if support.get("engineering_edit_uid"):
                engineering_uids.append(support["engineering_edit_uid"])
            support_key = int(support.get("level_key", key))
            if support.get("status") == "unresolved":
                hit, reason = [], support.get("reason", "unsupported_endpoint")
            elif key not in levels or support_key not in levels:
                hit, reason = [], "unknown_endpoint_level"
            else:
                z = float(levels[key]["z"]) + float(vc.get(f"{end}_z_offset") or 0)
                node_z = float(levels[support_key]["z"])
                surface_z = float(support.get("surface_z", node_z))
                if max(z, node_z, surface_z) - min(z, node_z, surface_z) > .005:
                    hit, reason = [], "endpoint_z_mismatch"
                else:
                    hit = touching(support_key, geom)
                    reason = "connected" if hit else "no_free_walking_space"
                    if support.get("status") == "engineering_bound":
                        # The exported end and the approved approach must touch
                        # the same free-space component. Exit reachability is a
                        # separate graph query and cannot substitute for this.
                        witness = from_wkb(support["receiving_approach_wkb"]).intersection(geom)
                        hit = [i for i in hit if nodes[i]["geom"].intersection(witness).area > END_AREA_M2]
                        if len(hit) != 1:
                            reason = "ambiguous_receiving_component" if hit else "selected_receiving_component_not_touched"
                            hit = []
            hits.append(hit)
            reasons[end] = reason
        a, b = hits
        if bindings_out is not None:
            for uid in engineering_uids:
                bindings_out.setdefault(uid, []).append(bool(a and b))
        if not a or not b:
            dangling.append({"key": vc.get("key"), "ifc_global_id": vc.get("ifc_global_id"),
                             **({"stair_output_identity": identity} if (identity := corridor_identity(vc)) else {}),
                             "start_level": vc["start_level"], "end_level": vc["end_level"],
                             "bottom_connected": bool(a), "top_connected": bool(b),
                             "reasons": reasons})
            continue
        for i in a + b:
            parent[find(i)] = find(a[0])
        stair_links.append(vc.get("key"))

    groups: dict[int, list[int]] = {}
    for i in range(len(nodes)):
        groups.setdefault(find(i), []).append(i)
    ranked = sorted(groups.values(), key=lambda g: -sum(nodes[i]["geom"].area for i in g))

    # Roots: networks touched by an engineer-marked exit; else the largest network.
    anchor_hits: dict[str, int] = {}
    rooted: set[int] = set()
    for anchor in model.get("anchors") or []:
        shape = _poly(anchor.get("polygon"))
        hit = [i for i in by_level.get(int(anchor["level_key"]), [])
               if shape is not None and nodes[i]["geom"].intersects(shape)]
        anchor_hits[str(anchor.get("id"))] = len(hit)
        rooted.update(find(i) for i in hit)
    if rooted:
        basis = "anchors"
        main = [i for g in ranked if find(g[0]) in rooted for i in g]
        unreached = [g for g in ranked if find(g[0]) not in rooted]
    else:
        basis = "largest"
        main = ranked[0] if ranked else []
        unreached = ranked[1:]
    if zones_out is not None:
        reached = set(main)
        zones_out.extend((node["level_key"], node["geom"], i in reached) for i, node in enumerate(nodes))
    isolated = []
    for group in unreached:
        for i in group:
            g = nodes[i]["geom"]
            isolated.append({
                "level_key": nodes[i]["level_key"],
                "level_name": levels.get(nodes[i]["level_key"], {}).get("name"),
                "area_m2": round(g.area, 2),
                "centroid": [round(g.centroid.x, 3), round(g.centroid.y, 3)],
                "polygon": [[round(x, 3), round(y, 3)] for x, y in list(g.exterior.coords)[:-1]],
            })
    isolated.sort(key=lambda z: -z["area_m2"])
    main_levels = sorted({nodes[i]["level_key"] for i in main})
    return {
        "zones": len(nodes),
        "networks": len(ranked),
        "basis": basis,
        "anchors": anchor_hits,
        "networks_reached": len(rooted) if rooted else (1 if ranked else 0),
        "main_network_area_m2": round(sum(nodes[i]["geom"].area for i in main), 2),
        "main_network_levels": main_levels,
        "isolated_zones": isolated,
        "isolated_area_m2": round(sum(z["area_m2"] for z in isolated), 2),
        "stairs_linked": len(stair_links),
        "stairs_not_linked": dangling,
        "min_zone_area_m2": MIN_ZONE_AREA,
    }


def connectivity_warnings(result: dict[str, Any]) -> list[str]:
    out = []
    iso = result["isolated_zones"]
    if iso and result.get("basis") == "anchors":
        top = ", ".join(f"level {z['level_key']} {z['area_m2']:.1f} m2 at ({z['centroid'][0]:.1f}, {z['centroid'][1]:.1f})"
                        for z in iso[:5])
        out.append(
            f"Connectivity (geometry-only): {len(iso)} walking zone(s) ({result['isolated_area_m2']:.1f} m2) cannot reach any "
            f"engineer-marked exit ({len(result.get('anchors') or {})} marked). Largest: {top}. "
            "Check for missing doors/openings or stairs, or mark another exit."
        )
    elif iso:
        top = ", ".join(f"level {z['level_key']} {z['area_m2']:.1f} m2 at ({z['centroid'][0]:.1f}, {z['centroid'][1]:.1f})"
                        for z in iso[:5])
        out.append(
            f"Connectivity (geometry-only): {len(iso)} walking zone(s) ({result['isolated_area_m2']:.1f} m2) cannot be reached from the "
            f"main pedestrian network (levels {result['main_network_levels']}). Largest: {top}. "
            "Check for missing doors/openings or stairs."
        )
    for aid, hits in (result.get("anchors") or {}).items():
        if not hits:
            out.append(f"Connectivity (geometry-only): exit mark {aid} touches no free walking space and is ignored.")
    for d in result["stairs_not_linked"]:
        side = "bottom" if not d["bottom_connected"] else "top"
        out.append(
            f"Connectivity (geometry-only): stair/ramp {d['ifc_global_id'] or d['key']} ({d['start_level']} -> {d['end_level']}) "
            f"{side} end does not reach free walking space (blocked by a wall/obstacle or no floor)."
        )
    return out
