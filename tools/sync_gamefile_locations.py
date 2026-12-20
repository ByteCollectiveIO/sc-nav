#!/usr/bin/env python3
"""sync_gamefile_locations.py — surface locations read from the game's own files.

A Genesis planet (Nyx I, Alpha 5.0) carries its surface sites in its object
container: `nyx1.socpak` holds a tree of sector > cluster > location, each with
a position and rotation relative to its parent. Composing those down the tree
gives every site's planet-local position, in the same body-local frame the
server computes in (see the Nyx I record's rotation offset and
test_nav_core.Nyx1MeasuredRecordTests, which checks one site against fixes
taken standing on it). Neither starmap.space nor the SC Wiki API lists these.

This tool turns one container file into `poi/gamefile_locations.json`, records
shaped like the wiki catalog's (`poi/locations.json`) so the same importer
(`nav_core.add_wiki_pois`) loads them, under the same org toggle. Run it
OFFLINE, by hand, once per game patch; review the git diff; commit.

Getting the input (on a PC with the game installed; nothing is fetched):
    1. Extract the container from Data.p4k with unp4k
       (github.com/dolkensp/unp4k), filter `nyx1.socpak`:
           unp4k.exe "<install>\\StarCitizen\\LIVE\\Data.p4k" nyx1.socpak
       -> Data\\ObjectContainers\\PU\\system\\nyx\\nyx1.socpak
    2. python tools/sync_gamefile_locations.py <that .socpak> \\
           --system Nyx --container Nyx1 --build <game build>

What is kept:
    * every location the game gives a display name, e.g.
      "location_ht_a_logistics_xl_hub_002_core (Covalex Main Site J6IT41)";
    * unnamed locations (caves, meteorite sites, probes), labelled from their
      template, e.g. "Meteorite Site 031";
    * named sectors and clusters (regions such as "Eastern Expanse").
What is dropped: "Unoccupied Territory" (the game's own placeholder for an
empty plot) and sectors/clusters with no display name (groupings, not places).
A display name the game repeats ("Campsite" x236) gets a number so each record
has its own name: the importer dedups by name.

Other containers merge: a run replaces the records of its own
(system, container) and keeps the rest of the file.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(REPO, "poi", "gamefile_locations.json")

PLACEHOLDER_NAMES = {"Unoccupied Territory"}
LOCATION_CLASSES = ("BaseLocationTemplate", "MissionLocationTemplate")
# locationType in the file: 1 sector, 2 cluster, 3 location.
REGION_TYPES = {"1": "Region", "2": "Area"}

# Template purpose token -> the POI type shown in the app. Anything not listed
# falls back to the token in title case.
TYPE_LABELS = {
    "campsite": "Campsite", "science": "Science Site", "surveyance": "Survey Site",
    "habitation": "Settlement", "securitypost": "Security Post",
    "construction": "Construction Site", "communications": "Comm Site",
    "extraction": "Extraction Site", "compound": "Compound",
    "logistics": "Logistics Site", "agriculture": "Farm", "moisture": "Moisture Farm",
    "outlaw": "Outlaw Cache", "meteorite": "Meteorite Site", "cave": "Cave",
    "probe": "Probe", "encounter": "Point of Interest",
}
_ENTITY_RE = re.compile(r"^(\S+?)(?: \((.*)\))?(?:-(\d+))?$")
_SIZE_TOKENS = {"xs", "s", "m", "l", "xl"}


def _qmul(a, b):
    w1, x1, y1, z1 = a
    w2, x2, y2, z2 = b
    return (w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2)


def _qrot(q, v):
    w, x, y, z = q
    return _qmul(_qmul(q, (0.0, *v)), (w, -x, -y, -z))[1:]


def _floats(text, default):
    return tuple(float(v) for v in text.split(",")) if text else default


def template_purpose(template: str) -> str:
    """'location_ht_a_logistics_xl_hub_002_core' -> 'logistics': the first
    token after the set prefix (location_<faction>_<variant>_)."""
    parts = template.split("_")
    if parts[:2] == ["location", "encounter"]:
        return "encounter"
    return parts[3] if len(parts) > 3 else (parts[-1] if parts else "")


def read_locations(xml_bytes: bytes) -> list[dict]:
    """Every location template in the container, with its position composed
    down the tree into the container's own frame (metres). `rot` is w,x,y,z."""
    root = ET.fromstring(xml_bytes)
    out: list[dict] = []

    def walk(node, pos, rot, depth):
        for group in node:
            if group.tag != "ChildObjectContainers":
                continue
            for child in group:
                a = child.attrib
                if a.get("class") not in LOCATION_CLASSES:
                    continue
                p = _floats(a.get("pos"), (0.0, 0.0, 0.0))
                r = _floats(a.get("rot"), (1.0, 0.0, 0.0, 0.0))
                turned = _qrot(rot, p)
                world = tuple(pos[i] + turned[i] for i in range(3))
                m = _ENTITY_RE.match(a.get("entityName") or "")
                out.append({
                    "guid": a.get("guid") or "",
                    "template": m.group(1) if m else (a.get("entityName") or ""),
                    "display": (m.group(2) or "").strip() if m else "",
                    "instance": m.group(3) if m else None,
                    "location_type": a.get("locationType") or "",
                    "depth": depth,
                    "pos_m": world,
                })
                walk(child, world, _qmul(rot, r), depth + 1)

    walk(root, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0, 0.0), 0)
    return out


def build_records(locations: list[dict], system: str, container: str) -> tuple[list[dict], dict]:
    """Catalog records + a count of what was kept and dropped."""
    kept, stats = [], {"read": len(locations), "placeholder": 0, "unnamed_region": 0}
    for loc in locations:
        region = REGION_TYPES.get(loc["location_type"])
        if loc["display"] in PLACEHOLDER_NAMES:
            stats["placeholder"] += 1
            continue
        if region and not loc["display"]:
            stats["unnamed_region"] += 1
            continue
        purpose = template_purpose(loc["template"])
        label = TYPE_LABELS.get(purpose, purpose.replace("_", " ").title() or "Location")
        kept.append((loc, region or label, loc["display"] or label))

    # A base name used once stands as it is; a repeated one is numbered, in an
    # order that depends only on the file's own identifiers.
    by_base: dict[str, list] = {}
    for item in kept:
        by_base.setdefault(item[2].casefold(), []).append(item)
    records = []
    for group in by_base.values():
        group.sort(key=lambda it: (it[0]["template"], int(it[0]["instance"] or 0), it[0]["guid"]))
        width = max(3, len(str(len(group))))
        for n, (loc, poi_type, base) in enumerate(group, 1):
            name = base if len(group) == 1 else f"{base} {n:0{width}d}"
            records.append({
                "uuid": loc["guid"],
                "name": name,
                "system": system,
                "container": container,
                "local_km": [round(v / 1000.0, 6) for v in loc["pos_m"]],
                "global_m": None,
                "type": poi_type,
                "qt_valid": False,
                "arrival_m": None,
                "template": loc["template"],
            })
    records.sort(key=lambda r: (r["name"].casefold(), r["uuid"]))
    stats["kept"] = len(records)
    return records, stats


CARRY_TOLERANCE_M = 1.0
_NUMBERED_RE = re.compile(r"^(.*) (\d+)$")


def carry_forward(records: list[dict], previous: list[dict],
                  tol_m: float = CARRY_TOLERANCE_M) -> int:
    """Keep each site's identity across patches, in place. A record that sits
    within `tol_m` of a previous record of the same type takes that record's
    uuid and name. Both are load-bearing: the app's POI id is crc32(uuid), and
    admin overrides key on the name. A patch reissues the game's guids and
    shuffles the file's order, so without this "Campsite 001" would name a
    different campsite after every sync (5.0 PTU -> LIVE: positions within
    0.31 m, 1,285 guids new, 646 numbers moved). Records with no match keep
    their own name unless a carried record has it; a numbered one takes the
    next number after any its base had in either sync.
    Returns how many were carried."""
    pool: dict[str, list[dict]] = {}
    for p in previous:
        pool.setdefault(p.get("type"), []).append(p)
    tol_km = tol_m / 1000.0
    claimed: set[int] = set()
    carried, fresh = 0, []
    for r in records:
        best, best_d = None, tol_km
        for p in pool.get(r["type"], ()):
            if id(p) in claimed:
                continue
            d = math.dist(p["local_km"], r["local_km"])
            if d <= best_d:
                best, best_d = p, d
        if best is None:
            fresh.append(r)
            continue
        claimed.add(id(best))
        r["uuid"], r["name"] = best["uuid"], best["name"]
        carried += 1
    fresh_ids = {id(r) for r in fresh}
    taken = {r["name"].casefold() for r in records if id(r) not in fresh_ids}
    # A new numbered site counts on from every number the last sync used,
    # never reusing a removed site's: an override may still name it.
    top: dict[str, tuple[int, int]] = {}
    for name in taken | {p["name"].casefold() for p in previous}:
        m = _NUMBERED_RE.match(name)
        if m:
            n, w = top.get(m.group(1), (0, 3))
            top[m.group(1)] = (max(n, int(m.group(2))), max(w, len(m.group(2))))
    for r in fresh:
        m = _NUMBERED_RE.match(r["name"])
        if not m and r["name"].casefold() not in taken:
            taken.add(r["name"].casefold())
            continue
        base = m.group(1) if m else r["name"]
        n, w = top.get(base.casefold(), (0, 3))
        n += 1
        while f"{base} {n:0{w}d}".casefold() in taken:
            n += 1
        r["name"] = f"{base} {n:0{w}d}"
        top[base.casefold()] = (n, w)
        taken.add(r["name"].casefold())
    records.sort(key=lambda r: (r["name"].casefold(), r["uuid"]))
    return carried


def read_container_xml(path: str) -> bytes:
    """The container's main XML: straight from a .socpak (a zip), or a file
    already unpacked from one."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            stem = os.path.splitext(os.path.basename(path))[0].lower()
            for info in z.infolist():
                if info.filename.replace("\\", "/").lower() == f"{stem}.xml":
                    return z.read(info)
        raise SystemExit(f"{path}: no {stem}.xml at the top of the archive")
    with open(path, "rb") as f:
        return f.read()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("source", help="a planet's .socpak, or its main .xml")
    ap.add_argument("--system", required=True, help="system name as the app spells it (Nyx)")
    ap.add_argument("--container", required=True, help="container name as the app spells it (Nyx1)")
    ap.add_argument("--build", required=True, help="game build the file came from")
    ap.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = ap.parse_args()

    records, stats = build_records(read_locations(read_container_xml(args.source)),
                                   args.system, args.container)
    radii = [math.sqrt(sum(v * v for v in r["local_km"])) for r in records]
    print(f"{args.system}/{args.container}: read {stats['read']}, kept {stats['kept']}, "
          f"dropped {stats['placeholder']} placeholder + {stats['unnamed_region']} unnamed region")
    if radii:
        print(f"  distance from centre: {min(radii):.3f} to {max(radii):.3f} km")

    doc = {"_meta": {}, "locations": []}
    if os.path.exists(OUT):
        with open(OUT, encoding="utf-8") as f:
            doc = json.load(f)
    mine = lambda r: (r.get("system"), r.get("container")) == (args.system, args.container)  # noqa: E731
    previous = [r for r in doc.get("locations", []) if mine(r)]
    others = [r for r in doc.get("locations", []) if not mine(r)]
    if previous:
        carried = carry_forward(records, previous)
        print(f"  carried forward {carried} of {len(records)} (uuid + name, same type within "
              f"{CARRY_TOLERANCE_M:g} m); new {len(records) - carried}, "
              f"gone {len(previous) - carried}")
    meta = doc.get("_meta") or {}
    builds = dict(meta.get("builds") or {})
    builds[f"{args.system}/{args.container}"] = str(args.build)
    doc = {
        "_meta": {
            "source": "Star Citizen game files (object containers in Data.p4k)",
            "generated_by": "tools/sync_gamefile_locations.py",
            "builds": builds,
            "record_count": len(others) + len(records),
        },
        "locations": sorted(others + records,
                            key=lambda r: (r["system"], r["container"], r["name"].casefold(), r["uuid"])),
    }
    if args.dry_run:
        print("  dry run: nothing written")
        return 0
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    print(f"  wrote {OUT} ({doc['_meta']['record_count']} records)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
