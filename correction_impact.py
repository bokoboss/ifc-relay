"""Compare two committed-input diagnostic snapshots without comparing export keys."""
from engineering_edits import digest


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
                "kind": classification, "source_ids": source,
            }
    return rows


def correction_impact(before, after):
    previous = {edit["uid"]: edit for edit in before.get("engineering_edits", [])}
    current = {edit["uid"]: edit for edit in after.get("engineering_edits", [])}
    comparable = (before.get("source_sha256") == after.get("source_sha256")
                  and before.get("selection_overrides") == after.get("selection_overrides")
                  and before.get("manual_edits") == after.get("manual_edits"))
    changed = sorted(uid for uid in previous.keys() | current.keys() if previous.get(uid) != current.get(uid))
    if not changed:
        return before.get("correction_impact") if comparable else None
    old_rows, new_rows = _findings(before), _findings(after)
    old_outcomes = before.get("engineering_edit_outcomes", {})
    outcomes = after.get("engineering_edit_outcomes", {})
    intended = []
    intended_ids = set()
    for uid in changed:
        edit = current.get(uid) or previous[uid]
        target = edit["target"]
        intended_ids.add(edit["issue_id"])
        if edit["kind"] == "endpoint_bind":
            intended_ids.add(digest(["stair_endpoint_unresolved", [target["flight_global_id"]], target["end"]]))
        intended.append({"uid": uid, "id": edit["id"], "kind": edit["kind"],
                         "issue_state": outcomes.get(uid, {}).get("issue_state", "unverified") if uid in current else "removed"})

    return {
        "basis": "engineering_edits_only" if comparable else "mixed_inputs",
        "intended": intended,
        "additional_resolved": [old_rows[key] for key in sorted(old_rows.keys() - new_rows.keys() - intended_ids)],
        "introduced": [new_rows[key] for key in sorted(new_rows.keys() - old_rows.keys())],
        "invalidated_edits": [{"uid": uid, "id": current[uid]["id"], "state": result["state"], "detail": result.get("detail")}
                             for uid, result in sorted(outcomes.items())
                             if result["state"] in {"stale", "conflict"}
                             and old_outcomes.get(uid, {}).get("state") in {"applied", "no_effect"}],
    }
