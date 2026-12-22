"""A5.2 explicit stair endpoint bindings against local receiving evidence."""
from __future__ import annotations

from collections import Counter, defaultdict

from shapely.geometry import LineString, Polygon, box
from shapely.strtree import STRtree

from ifc_relay.engineering.engineering_edits import binding_matches, digest, geometry_signature
from ifc_relay.ifc.ifc_vertical_service import END_OVERLAP, SURFACE_MATCH_TOLERANCE
from ifc_relay.ifc.semantic_geometry import polygon_components
from ifc_relay.engineering.stair_endpoints import MIN_EDGE_CONTACT
from ifc_relay.engineering.stair_geometry import AREA_EPS, EDGE_NUMERIC_M


class EndpointBindings:
    def __init__(self, edits, area_evidence, source_sha256):
        self.by_target = defaultdict(list)
        self.outcomes = {}
        self.issues = []
        self.evidence = area_evidence
        self.source_sha256 = source_sha256
        for edit in edits:
            self.by_target[edit["issue_id"]].append(edit)
            self.outcomes[edit["uid"]] = {
                "revision": edit["revision"], "state": "stale", "issue_state": "unverified",
                "detail": "The source flight or receiving evidence no longer resolves uniquely.",
            }

    def index(self, model, surfaces):
        self.flights = Counter(flight.get("ifc_global_id") for flight in model["vertical_connections"]
                               if flight["type"] == "stairway")
        self.surfaces = []
        for surface in surfaces:
            if surface.get("global_id"):
                self.surfaces.append(surface)
        levels = {level["key"]: level["z"] for level in model["levels"]}
        for area in model["areas"]:
            uid = area.get("engineering_edit_uid")
            if uid:
                key = area["level_key"]
                self.surfaces.append({"global_id": None, "level_key": key, "z": levels[key],
                                      "polygon": Polygon(area["polygon"]),
                                      "dependency": [uid, area["engineering_edit_revision"]]})
        self.indexed = STRtree([surface["polygon"] for surface in self.surfaces])

    def _candidates(self, flight, frame, side, bands, clearance, source_fingerprint):
        x = 0 if side == "start" else frame.length
        left, right = (x - END_OVERLAP, x) if side == "start" else (x, x + END_OVERLAP)
        probe = frame.world(box(left, 0, right, frame.width))
        edge = LineString([frame.point(x, 0), frame.point(x, frame.width)])
        source_z = flight["z_bottom" if side == "start" else "z_top"]
        other = "end" if side == "start" else "start"
        other_z = bands.z[flight[f"{other}_level"]] + flight[f"{other}_z_offset"]
        rows = []
        for i in self.indexed.query(probe.buffer(SURFACE_MATCH_TOLERANCE), predicate="intersects"):
            surface = self.surfaces[i]
            key, shape = surface["level_key"], surface["polygon"]
            ref = self.evidence.stable_level_ref(key)
            level_z, surface_z = bands.z[key], float(surface["z"])
            offset = surface_z - level_z
            effective = shape.intersection(bands.floors.get(key, Polygon()))
            locator = {"level_ref": ref, "source_global_id": surface["global_id"],
                       "dependency": surface.get("dependency"), "surface_geometry": digest(geometry_signature(shape))}
            surface_id = digest(locator)
            reason = None
            clear = None
            if ref is None or flight["direction_status"] != "derived_from_geometry":
                reason = "unverified_source_or_level"
            elif max(source_z, surface_z, level_z) - min(source_z, surface_z, level_z) > SURFACE_MATCH_TOLERANCE:
                reason = "height_mismatch"
            elif key == flight[f"{other}_level"] or (side == "start" and surface_z >= other_z) or (
                    side == "end" and surface_z <= other_z):
                reason = "incompatible_flight_levels"
            else:
                candidate_flight = {**flight, f"{side}_level": key, f"{side}_z_offset": offset}
                clear, obstructions = clearance(bands, candidate_flight, frame, side, (0., frame.width),
                                                physical_levels=True, limit_sides=side == "end")
                if clear is None:
                    reason = "approach_obstructed" if obstructions else "no_clear_receiving_approach"
            lo, hi = clear or (0., frame.width)
            receiving_edge = LineString([frame.point(x, lo), frame.point(x, hi)])
            contact = effective.buffer(EDGE_NUMERIC_M).intersection(receiving_edge).length
            receiving = effective.intersection(frame.world(box(left, lo, right, hi)))
            if reason is None:
                if contact < MIN_EDGE_CONTACT * receiving_edge.length or receiving.area <= AREA_EPS:
                    reason = "insufficient_selected_surface_contact"
                elif len([part for part in polygon_components(receiving) if part.area > AREA_EPS]) != 1:
                    reason = "ambiguous_source_or_surface"
            target = {"flight_global_id": flight["ifc_global_id"], "end": side,
                      "edge": list(map(list, edge.coords)), "source_z": source_z, "receiving": locator}
            fingerprint_evidence = {
                "binding": target, "flight_geometry": source_fingerprint,
                "receiving_z": surface_z, "bottom_z": surface.get("bottom_z"),
                "receiving_parent": surface.get("parent_guid"), "approach": geometry_signature(receiving),
            }
            if clear is not None and clear != (0., frame.width):
                fingerprint_evidence["clear_interval_m"] = clear
            fingerprint = self.evidence.fingerprint(key, fingerprint_evidence) if ref is not None else None
            rows.append({"id": surface_id, "source_global_id": surface["global_id"], "dependency": surface.get("dependency"),
                         "level_key": key, "surface_z": surface_z, "effective_z": surface_z,
                         "offset": offset, "contact_m": round(contact, 6), "reason": reason,
                         "editable": reason is None, "target": target, "target_fingerprint": fingerprint,
                         "approach_wkb": geometry_signature(receiving), "clear_interval_m": clear,
                         "outline": list(shape.exterior.coords)[:-1],
                         "approach_outline": list(receiving.exterior.coords)[:-1] if receiving.geom_type == "Polygon" else []})
        counts = Counter(row["id"] for row in rows)
        for row in rows:
            if counts[row["id"]] > 1 or self.flights[flight["ifc_global_id"]] != 1:
                row.update(editable=False, reason="ambiguous_source_or_surface")
        return sorted(rows, key=lambda row: (not row["editable"], abs(row["surface_z"] - source_z), row["id"]))

    def refine(self, flight, source_flight, frame, mesh, bands, clearance):
        guid = flight.get("ifc_global_id")
        if not guid:
            return flight, None
        engineering_interval = None
        source_fingerprint = None
        for side in ("start", "end"):
            automatic = flight["endpoint_support"][side]
            issue_id = digest(["stair_endpoint", guid, side])
            edits = self.by_target.get(issue_id, [])
            if automatic["status"] != "unresolved" and not edits:
                continue
            if source_fingerprint is None:
                source_fingerprint = digest([source_flight["bottom_edge"], source_flight["top_edge"],
                                             source_flight["z_bottom"], source_flight["z_top"],
                                             source_flight.get("steps"), source_flight.get("ifc_parent_global_id"),
                                             mesh.get("vertices", []), mesh.get("indices", [])])
            surfaces = self._candidates(flight, frame, side, bands, clearance, source_fingerprint)
            edge = flight["bottom_edge" if side == "start" else "top_edge"]
            source_z = source_flight["z_bottom" if side == "start" else "z_top"]
            key = flight[f"{side}_level"]
            issue = {"id": issue_id, "kind": "stair_endpoint", "guid": guid, "end": side, "edge": edge,
                     "level_key": key, "point": [(a+b)/2 for a, b in zip(*edge)], "source_z": source_z,
                     "effective_z": bands.z[key] + flight[f"{side}_z_offset"],
                     "offset": flight[f"{side}_z_offset"],
                     "reason": automatic.get("tread_fallback", {}).get("reason", automatic["reason"]),
                     "automatic_candidate": automatic, "surfaces": surfaces}
            self.issues.append(issue)
            for edit in edits:
                outcome = self.outcomes[edit["uid"]]
                if len(edits) != 1:
                    outcome.update(state="conflict", detail="Multiple corrections own this source endpoint.")
                    continue
                chosen = [row for row in surfaces if row["id"] == edit["payload"]["receiving_surface_id"]]
                if (edit.get("schema_version") != 1 or len(chosen) != 1 or not chosen[0]["editable"]
                        or edit["target_fingerprint"] != chosen[0]["target_fingerprint"]
                        or edit["target"] != chosen[0]["target"] or not binding_matches(edit, self.source_sha256)):
                    continue
                surface = chosen[0]
                support = {"status": "engineering_bound", "reason": "selected_receiving_surface",
                           "source_global_id": surface["source_global_id"], "level_key": surface["level_key"],
                           "source_z": source_z, "surface_z": surface["effective_z"],
                           "delta_z": surface["effective_z"] - source_z, "contact_length_m": surface["contact_m"],
                           "engineering_edit_uid": edit["uid"], "engineering_edit_revision": edit["revision"],
                           "receiving_surface_id": surface["id"], "receiving_approach_wkb": surface["approach_wkb"],
                           "automatic_candidate": automatic, "clear_interval_m": list(surface["clear_interval_m"])}
                flight = {**flight, f"{side}_level": surface["level_key"], f"{side}_z_offset": surface["offset"],
                          "level_match": {**flight["level_match"], side: "engineering_bound"},
                          "endpoint_support": {**flight["endpoint_support"], side: support}}
                outcome.update(state="applied", issue_state="open", level_key=surface["level_key"],
                               detail="Waiting for a graph link to the selected receiving surface.")
                if side == "end":
                    engineering_interval = surface["clear_interval_m"]
        return flight, engineering_interval
