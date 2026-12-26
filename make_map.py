#!/usr/bin/env python3
"""Make map.json, the borders and towns behind the rain radar.

This is only needed to change the map; the app itself does not use it. It reads
files of Natural Earth (public domain, https://www.naturalearthdata.com), which
are at https://github.com/nvkelso/natural-earth-vector in the folder geojson:

    python3 make_map.py <folder with the five files named below>
"""
import json
import pathlib
import sys

from weather import RADAR_HEIGHT, RADAR_WIDTH, radar_grid

MARGIN = 5  # km around the radar's area


def read(folder, name):
    return json.loads((folder / (name + ".geojson")).read_text(encoding="utf-8"))["features"]


def lines_of(shape):
    kind, points = shape["type"], shape["coordinates"]
    if kind == "LineString":
        return [points]
    if kind in ("MultiLineString", "Polygon"):
        return points
    return [ring for polygon in points for ring in polygon]  # MultiPolygon


def inside(point):
    return -MARGIN <= point[0] <= RADAR_WIDTH + MARGIN and -MARGIN <= point[1] <= RADAR_HEIGHT + MARGIN


def simplify(points, tolerance=0.4):
    """Leave out the points that move the line by less than the tolerance, in km (Douglas and Peucker)."""
    keep, parts = {0, len(points) - 1}, [(0, len(points) - 1)]
    while parts:
        start, end = parts.pop()
        (x1, y1), (x2, y2) = points[start], points[end]
        length = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        farthest, at = 0, None
        for i in range(start + 1, end):
            x, y = points[i]
            away = (abs((x2 - x1) * (y1 - y) - (x1 - x) * (y2 - y1)) / length if length
                    else ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5)
            if away > farthest:
                farthest, at = away, i
        if farthest > tolerance:
            keep.add(at)
            parts += [(start, at), (at, end)]
    return [points[i] for i in sorted(keep)]


def layer(features):
    lines = []
    for feature in features:
        for line in lines_of(feature["geometry"]):
            piece = []
            for lon, lat, *_ in line:
                # Far away from Germany the projection is not worth the time.
                point = radar_grid(lat, lon) if 44 < lat < 58 and -2 < lon < 22 else None
                if point and inside(point):
                    piece.append(point)
                    continue
                if len(piece) > 1:
                    lines.append(piece)
                piece = []
            if len(piece) > 1:
                lines.append(piece)
    # One flat list per line: x, y, x, y ... in km from the top left corner of the radar's area
    return [[round(v, 1) for point in simplify(line) for v in point] for line in lines]


def main(folder):
    country = lambda f: f["properties"].get("ADM0_A3") or f["properties"].get("adm0_a3")
    towns = []
    for feature in read(folder, "ne_10m_populated_places"):
        p, (lon, lat, *_) = feature["properties"], feature["geometry"]["coordinates"]
        if 45 < lat < 57 and 0 < lon < 20 and inside(radar_grid(lat, lon)):
            x, y = radar_grid(lat, lon)
            towns.append([p["NAME_EN"] or p["NAME"], p["NAME_DE"] or p["NAME"], round(x, 1), round(y, 1), p["POP_MAX"]])
    towns.sort(key=lambda t: -t[4])
    result = {
        "states": layer(f for f in read(folder, "ne_10m_admin_1_states_provinces_lines") if country(f) == "DEU"),
        "borders": layer(read(folder, "ne_10m_admin_0_boundary_lines_land")),
        "coast": layer(read(folder, "ne_10m_coastline"))
        + layer(f for f in read(folder, "ne_10m_lakes") if (f["properties"].get("scalerank") or 99) <= 6),
        "towns": [t[:4] for t in towns],
    }
    target = pathlib.Path(__file__).resolve().parent / "map.json"
    target.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print("%s: %d kB, %s" % (target.name, target.stat().st_size // 1000, {k: len(v) for k, v in result.items()}))


if __name__ == "__main__":
    main(pathlib.Path(sys.argv[1]))
