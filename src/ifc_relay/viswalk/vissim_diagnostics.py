"""Translate Viswalk error-log records into source-mapped findings."""
from __future__ import annotations

import re


_RAMP = r'(?:ramp|stair(?:way)?)'
_KEY = r'\s+"?\s*(\d+)(?=\s*[:".]|\s|$)'
_END = r'(bottom|top|start|destination|end)'
_COLLISION = re.compile(r'\bobstacle' + _KEY + r'.*?\bintersects\s+with\s+(?:the\s+)?'
                        + _END + r'\s+of\s+' + _RAMP + _KEY, re.I)
_GROUND = re.compile(r'\bwalkable\s+ground\b.*?\bat\s+(?:the\s+)?'
                     + _END + r'\s+of\s+' + _RAMP + _KEY, re.I)
_ACCESS = re.compile(r'\b(length|width)\s+of\s+' + _RAMP + _KEY + r'.*?\b2D/3D\s+model' + _KEY, re.I)
_MIN_LENGTH = re.compile(r'\bat\s+least\s+([0-9]+(?:[.,][0-9]+)?)\s*(mm|cm|m|ft)\b', re.I)
_SEVERITIES = {"error", "critical error", "fatal error", "warning", "info", "information"}


def _end(text):
    return "start" if text.lower() in {"bottom", "start"} else "end"


def parse_log(text, mapping=None, *, max_records=None):
    """Parse English Viswalk messages and preserve every nonblank original line."""
    mapping = mapping or {}

    def obj(kind, key):
        refs = mapping.get(kind, {})
        return {"key": key, **refs.get(key, refs.get(str(key), {}))}

    rows = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        parts = raw.lstrip("\ufeff").split("\t")
        if not raw.strip("\ufeff \t"):
            continue
        if max_records is not None and len(rows) >= max_records:
            raise ValueError("Too many Viswalk log records.")
        prefix = parts[0].strip().lower()
        severity = prefix if prefix in _SEVERITIES and len(parts) > 1 else "unknown"
        message = parts[1].strip() if severity != "unknown" else raw.lstrip("\ufeff").strip()
        metadata = {}
        for field in parts[2:]:
            key, separator, value = field.partition(":")
            if separator:
                metadata[key.strip()] = value.strip()
        row = {"kind": "unknown", "severity": severity, "message": message, "raw": raw,
               "line": line_no, "metadata": metadata}
        if hit := _COLLISION.search(message):
            obstacle, end, stair = hit.groups()
            obstacle, stair = int(obstacle), int(stair)
            row.update(kind="obstacle_stair_collision",
                       pair={"obstacle_key": obstacle, "stair_key": stair, "end": _end(end)},
                       objects={"obstacle": obj("obstacles", obstacle), "stair": obj("ramps", stair)})
        elif hit := _GROUND.search(message):
            end, stair = hit.groups()
            stair = int(stair)
            row.update(kind="missing_walkable_ground", end=_end(end), stair_key=stair,
                       objects={"stair": obj("ramps", stair)})
        elif hit := _ACCESS.search(message):
            dimension, stair, model = hit.groups()
            stair, model = int(stair), int(model)
            row.update(kind="accessibility", stair_key=stair, pedestrian_model_key=model,
                       objects={"stair": obj("ramps", stair), "pedestrian_model": {"key": model}})
            if minimum := _MIN_LENGTH.search(message):
                value, unit = minimum.groups()
                field = "minimum_run_m" if dimension.lower() == "length" else "minimum_width_m"
                scale = {"mm": .001, "cm": .01, "m": 1., "ft": .3048}[unit.lower()]
                row[field] = float(value.replace(",", ".")) * scale
        rows.append(row)
    return rows


def network_logs(inpx_path, mapping):
    pattern = re.compile(re.escape(inpx_path.stem) + r"(?:_\d+)?\.err", re.I)
    rows = []
    for path in sorted(inpx_path.parent.iterdir()):
        if not path.is_file() or pattern.fullmatch(path.name) is None:
            continue
        raw = path.read_bytes()
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
        rows.extend({"file": path.name, **row} for row in parse_log(raw.decode(encoding, errors="replace"), mapping))
    return rows
