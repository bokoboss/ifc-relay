"""Read the geometry and length-unit declarations stored in a saved INPX."""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET

from shapely import from_wkt
from shapely.geometry import Polygon

from ifc_relay.viswalk.export_geometry import INPX_GRID_M


LENGTH_TO_METRES = {
    "METERS": 1., "MILLIMETERS": .001, "CENTIMETERS": .01, "KILOMETERS": 1000.,
    "FEET": .3048, "INCHES": .0254, "YARDS": .9144, "MILES": 1609.344,
}
UNIT_GROUPS = {"short": "unitLenShort", "very_short": "unitLenVeryShort"}
XML_COLLECTIONS = {"levels": "levels/level", "areas": "areas/area",
                   "obstacles": "obstacles/obstacle", "ramps": "ramps/ramp"}


def network_xml(path):
    root = ET.parse(path).getroot()
    return root.find("netPara"), {name: {int(e.attrib["no"]): e for e in root.findall(xpath)}
                                 for name, xpath in XML_COLLECTIONS.items()}


def length_units(parameters):
    result = {}
    for group, attr in UNIT_GROUPS.items():
        name = parameters.get(attr) if parameters is not None else None
        if name not in LENGTH_TO_METRES:
            raise ValueError(f"Unsupported or missing INPX length unit {attr}={name}")
        result[group] = LENGTH_TO_METRES[name]
    return result


def _points(element):
    pts = [(float(p.attrib["x"]), float(p.attrib["y"])) for p in element.findall("geometry/points/point")]
    return pts[:-1] if len(pts) > 1 and pts[0] == pts[-1] else pts


def stair_dimensions(element):
    """The XML stores metres; the straight-run footprint determines physical width."""
    if element.get("type") != "STAIRWAY" or element.get("form", "STRAIGHTRUN") != "STRAIGHTRUN":
        return {}
    attrs = {"UsableWid": "usableWid", "Steps": "steps", "Rise": "rise", "Going": "going"}
    values = {name: float(element.attrib[field]) for name, field in attrs.items()}
    pts = _points(element)
    if len(pts) != 4:
        raise ValueError("Straight stair requires a four-corner INPX footprint")
    # The saved STRAIGHTRUN ring uses the first edge along the run. In A3
    # footLen could differ from that edge and from COM Length2D.
    values["Length2D"] = math.dist(pts[0], pts[1])
    values["Width"] = math.dist(pts[0], pts[-1])
    return values


def verify_saved_polygons(engine_report, records):
    issues = []
    counts = {}
    for group, report_group in (("areas", "areas"), ("obstacles", "vissim_obstacles"),
                                ("ramps", "vertical_connections")):
        expected = engine_report.get(report_group, [])
        counts[group] = len(expected)
        for row in expected:
            key = row["key"]
            element = records[group].get(key)
            points = _points(element) if element is not None else []
            reason = None
            if len(points) < 3 or len(set(points)) != len(points):
                reason = "missing_or_collapsed_saved_ring"
            else:
                saved = Polygon(points)
                target = from_wkt(row["wkt"])
                if not saved.is_valid or saved.is_empty or saved.area <= 0:
                    reason = "invalid_saved_polygon"
                elif (target.geom_type == "MultiPolygon" and len(target.geoms) != 1
                      or len((target.geoms[0] if target.geom_type == "MultiPolygon" else target).interiors) != 0):
                    reason = "saved_polygon_topology_mismatch"
                elif target.hausdorff_distance(saved) > INPX_GRID_M/math.sqrt(2) + 1e-9:
                    reason = "saved_geometry_mismatch"
                elif abs(target.symmetric_difference(saved).area) > target.length * INPX_GRID_M:
                    reason = "saved_geometry_area_mismatch"
            if reason:
                issues.append({"collection": group, "key": key, "reason": reason})
    return {"passed": not issues, "counts": counts, "findings": issues}
