"""Compare two committed-input diagnostic snapshots without comparing export keys."""
from shapely import from_wkb
from shapely.geometry import Polygon

from ifc_relay.engineering.engineering_edits import AREA_EPS, digest


def _findings(info):
    rows = {}
    for item in info.get("diagnostics", []):
        source = item.get("ids", [])
        if source:
            identity = [item["code"], sorted(str(value) for value in source), item.get("end")]
            rows[digest(identity)] = {"kind": item["code"], "source_ids": source, "end": item.get("end")}
    for name in ("engineering_issues", "engineering_corridor_issues", "engineering_barrier_issues"):
        for item in info.get(name, []):
            if item.get("finding_open", True):
                rows[item["id"]] = {"kind": item["kind"],
                                    "source_ids": item["target"].get("source_global_ids") or [item.get("guid")]}
    for item in info.get("railing_interference", []):
        classification = item["overlap_class"]
        if classification != "no_positive_area_overlap":
            source = [item["source_global_id"], *item["target_source_global_ids"]]
            rows[digest(["railing", classification, item["target_type"], sorted(g or "" for g in source)])] = {
                "kind": classification, "source_ids": source, "barrier": item["source_global_id"],
                "projection_overlap": item.get("projection_overlap", []),
            }
    for item in (info.get("connectivity") or {}).get("stairs_not_linked", []):
        if guid := item.get("ifc_global_id"):
            for end, field in (("start", "bottom_connected"), ("end", "top_connected")):
                if item.get(field) is False:
                    rows[digest(["stairs_not_linked", guid, end])] = {
                        "kind": "stairs_not_linked", "source_ids": [guid], "end": end,
                    }
    for item in info.get("physical_corridor_obstructions", []):
        if guid := item.get("flight_global_id"):
            for source in item["sources"]:
                rows[digest(["physical_corridor_obstruction", guid, source["kind"], source["source_id"]])] = {
                    "kind": "physical_corridor_obstruction", "source_ids": [guid, source["source_id"]],
                }
    return rows


def _decision(edit):
    return {key: value for key, value in edit.items() if key != "registered_ifc_sha256"} if edit else None


def _addressed(edit, rows):
    target = edit["target"]
    if edit["kind"] == "endpoint_bind":
        guid, end = target["flight_global_id"], target["end"]
        return {digest(["stair_endpoint_unresolved", [guid], end]), digest(["stairs_not_linked", guid, end])}
    if edit["kind"] == "corridor_set":
        return {digest(["stairs_not_linked", target["flight_global_id"], end]) for end in ("start", "end")}
    if edit["kind"] == "barrier_projection_clip":
        mask = Polygon(edit["payload"]["polygon"])
        return {key for key, row in rows.items() if row["kind"] in {
            "exported_projection_only", "possible_numerical_grid_contact"}
            and row.get("barrier") == target["barrier_global_id"]
            and row["projection_overlap"]
            and all(part["level_ref"] == target["level_ref"] and from_wkb(part["wkb"]).difference(mask).area <= AREA_EPS
                    for part in row["projection_overlap"])}
    return set()


def correction_impact(before, after, *, registered_revision=False):
    previous = {edit["uid"]: edit for edit in before.get("engineering_edits", [])}
    current = {edit["uid"]: edit for edit in after.get("engineering_edits", [])}
    same_source = before.get("source_sha256") == after.get("source_sha256")
    if not same_source and not registered_revision:
        return None
    comparable = (same_source
                  and before.get("selection_overrides") == after.get("selection_overrides")
                  and before.get("manual_edits") == after.get("manual_edits"))
    old_outcomes = before.get("engineering_edit_outcomes", {})
    outcomes = after.get("engineering_edit_outcomes", {})
    invalidated = [{"uid": uid, "id": current[uid]["id"], "state": result["state"], "detail": result.get("detail")}
                   for uid, result in sorted(outcomes.items()) if uid in current
                   and result["state"] in {"stale", "conflict"}
                   and old_outcomes.get(uid, {}).get("state") in {"applied", "no_effect"}]
    changed = sorted(uid for uid in previous.keys() | current.keys() if _decision(previous.get(uid)) != _decision(current.get(uid)))
    if not changed and not invalidated:
        return before.get("correction_impact") if comparable else None
    old_rows, new_rows = _findings(before), _findings(after)
    cleared = old_rows.keys() - new_rows.keys()
    intended = []
    intended_ids = set()
    for uid in changed:
        edit = current.get(uid) or previous[uid]
        addressed = {edit["issue_id"]}
        if comparable and uid in current and outcomes.get(uid, {}).get("state") == "applied":
            addressed |= _addressed(edit, old_rows)
        intended_ids.update(addressed)
        intended.append({"uid": uid, "id": edit["id"], "kind": edit["kind"],
                         "issue_state": outcomes.get(uid, {}).get("issue_state", "unverified") if uid in current else "removed",
                         "resolved_findings": [old_rows[key] for key in sorted(cleared & addressed)] if comparable else []})

    return {
        "basis": "engineering_edits_only" if comparable else "mixed_inputs",
        "intended": intended,
        "additional_resolved": [old_rows[key] for key in sorted(cleared - intended_ids)],
        "introduced": [new_rows[key] for key in sorted(new_rows.keys() - old_rows.keys())],
        "invalidated_edits": invalidated,
    }
