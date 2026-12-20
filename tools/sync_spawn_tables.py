#!/usr/bin/env python3
"""sync_spawn_tables.py — what can spawn where, and how each ore is mined.

Reads a Star Citizen install (offline; nothing is fetched) and writes
`poi/spawn_tables.json`:

    ores    every mineable ore the game defines, with how it is mined
            (ship / roc / hand) and, for ship ores, its rarity tier. Read from
            the game's own rock classes: MineableRock_Surface<Tier>_<Ore> and
            MineableRock_Asteroid<Tier>_<Ore> are ship rocks, _GroundVehicle_
            ROC rocks, _FPS_ hand-mined ones. Covers every system.
    bodies  per planet, the closed list of ores, harvestables and fauna its
            spawn tables can place on the surface. Only planets built on the
            5.0 planet tech carry these tables in their own container (Nyx I:
            nyx1.socpak -> nyx1.ale, data.General.resourceDistributions and
            creatureDistributions); older bodies spawn from DataCore
            HarvestableProviderPresets, which this tool does not read yet, so
            they have no entry and the app shows no allow-list for them.
    aliases feed spellings -> the game's ("Caranite" in UEX is "Carinite").

Names are the game's English display names (global.ini), so they line up with
UEX's ore names once the "(Ore)"/"(Raw)" suffix is folded away, with the
curated fauna list, and with the harvestables list.

Usage (needs `pip install zstandard`; run by hand once per patch, review the
git diff, commit):
    python tools/sync_spawn_tables.py "C:\\...\\StarCitizen\\LIVE"
    python tools/sync_spawn_tables.py <install> --dry-run
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gamefiles  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(REPO, "poi", "spawn_tables.json")

# Planet container (the .socpak stem) -> (system, container) as the app spells
# them. A planet tech v5 body not listed here is reported and skipped: naming
# it is a review decision, not a guess.
BODIES = {"nyx1": ("Nyx", "Nyx1")}

# Feed spellings that differ from the game's. Key: the feed's bare name,
# lowercased; value: the game's display name.
ALIASES = {"caranite": "Carinite"}

METHOD_OF = {"Surface": "ship", "Asteroid": "ship", "GroundVehicle": "roc", "FPS": "hand"}
METHOD_ORDER = ("ship", "roc", "hand")
TIERS = ("Common", "Uncommon", "Rare", "Epic", "Legendary")
_ROCK_RE = re.compile(r"^EntityClassDefinition\.MineableRock_"
                      r"(Surface|Asteroid)?(Common|Uncommon|Rare|Epic|Legendary|Bespoke)?"
                      r"(GroundVehicle|FPS)?_([A-Za-z]+)")
# Rock classes that are not an ore: templates, test rocks, blockers, and the
# Vlk creature "pearls" (a creature drop, not a deposit).
_NOT_ORES = {"TEMPLATE", "Floor", "Valak", "VlkMineablePearls", "VlkIrradiatedMineablePearls"}

# CIG spells the grazer "quazi" in its species keys and "quasi" in its classes.
_SPECIES_RESPELL = {"quasigrazer": "quazigrazer"}


def rock_class(record_name: str):
    """'EntityClassDefinition.MineableRock_SurfaceRare_Gold_v5' -> ('Gold', 'ship', 'Rare').
    None for anything that isn't an ore rock."""
    if record_name.startswith("EntityClassDefinition.MineableRock_test"):
        return None
    m = _ROCK_RE.match(record_name)
    if not m:
        return None
    space, tier, small, ore = m.groups()
    kind = space or small
    if not kind or ore in _NOT_ORES:
        return None
    return ore, METHOD_OF[kind], tier if tier in TIERS else None


def ore_display(token: str, loc: dict) -> str:
    return loc.get(f"items_commodities_{token.lower()}") or token


def build_ores(records: dict, loc: dict) -> dict:
    """{display name: {"methods": [...], "tier": str|None}} over every ore rock class."""
    acc: dict[str, dict] = {}
    for name in records.values():
        rc = rock_class(name)
        if not rc:
            continue
        token, method, tier = rc
        e = acc.setdefault(ore_display(token, loc), {"methods": set(), "tiers": {}})
        e["methods"].add(method)
        if tier:
            e["tiers"][tier] = e["tiers"].get(tier, 0) + 1
    out = {}
    for ore, e in sorted(acc.items()):
        # A ship ore's tier is the one its rock classes agree on; where surface
        # and asteroid disagree, the commoner of the two (the honest floor).
        tier = min(e["tiers"], key=TIERS.index) if e["tiers"] else None
        out[ore] = {"methods": [m for m in METHOD_ORDER if m in e["methods"]], "tier": tier}
    return out


def species_display(entity_class: str, loc: dict) -> str | None:
    """'EntityClassDefinition.Boids_Birds_SphereFlying_Marok_Forest' -> 'Marok'.
    The longest run of the class's words that names a species key wins."""
    words = entity_class.split(".", 1)[-1].lower().split("_")
    words = [_SPECIES_RESPELL.get(w, w) for w in words]
    keys = {k: v for k, v in loc.items() if k.startswith("actor_species_creature_")}
    folded = {k.lower(): v for k, v in keys.items()}
    for n in range(len(words), 0, -1):
        for i in range(len(words) - n + 1):
            k = "actor_species_creature_" + "_".join(words[i:i + n])
            if k in folded:
                return folded[k]
    return None


def flora_display(resource_name: str, loc: dict) -> str | None:
    """'heart_of_woods' -> 'Heart of the Woods': the commodity whose key is
    closest to the resource's name (the two are spelled independently)."""
    want = re.sub(r"[^a-z0-9]", "", resource_name.lower())
    cands = {k[len("items_commodities_"):]: v for k, v in loc.items()
             if k.startswith("items_commodities_") and not re.search(r"_(desc?|raw|ore)$", k)}
    best = difflib.get_close_matches(want, list(cands), n=1, cutoff=0.75)
    return cands[best[0]] if best else None


def build_body(ale: dict, records: dict, creatures: dict, resources: dict, loc: dict) -> dict:
    """One planet's allow-list from its .ale document."""
    g = ale["data"]["General"]
    ores, flora, fauna, problems = {}, set(), set(), []
    for rd in g.get("resourceDistributions") or []:
        res = resources.get(rd.get("planetResourceGUID"))
        for d in rd.get("distributions") or []:
            rc = rock_class(records.get(d.get("entityClass"), ""))
            if rc:
                token, method, _tier = rc
                ores.setdefault(ore_display(token, loc), set()).add(method)
            elif res is not None and not res.get("bMinable", True):
                name = flora_display(res.get("name", ""), loc)
                if name:
                    flora.add(name)
                else:
                    problems.append(f"flora {res.get('name')!r} has no display name")
    for cd in g.get("creatureDistributions") or []:
        cr = creatures.get(cd.get("creatureGUID"))
        cls = records.get((cr or {}).get("entityClass"), "")
        name = species_display(cls, loc) if cls else None
        if name:
            fauna.add(name)
        else:
            problems.append(f"creature {cd.get('creatureGUID')} ({cls or 'unknown class'}) has no species name")
    return {
        "ores": [{"name": n, "methods": [m for m in METHOD_ORDER if m in ms]}
                 for n, ms in sorted(ores.items())],
        "harvestables": sorted(flora),
        "fauna": sorted(fauna),
    }, problems


def _json_after_header(blob: bytes) -> dict:
    """A .ale is a CryChunk file wrapping one JSON document."""
    start = blob.index(b"{")
    return json.JSONDecoder(strict=False).raw_decode(blob[start:].decode("utf-8", "replace"))[0]


def _library(p4k, folder: str) -> dict:
    out = {}
    for path in p4k.names(folder):
        try:
            doc = json.loads(p4k.read(path))
        except (ValueError, KeyError):
            continue
        if doc.get("guid"):
            out[doc["guid"]] = doc
    return out


def read_planet_container(p4k, path: str) -> dict | None:
    """The planet's .ale document from inside its .socpak, or None."""
    import io
    import zipfile
    z = zipfile.ZipFile(io.BytesIO(p4k.read(path)))
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    for info in z.infolist():
        if info.filename.replace("\\", "/").lower() == f"{stem}.ale":
            # socpak headers and directory disagree on slashes; read via offset
            return _json_after_header(_zip_member(z, info))
    return None


def _zip_member(z, info) -> bytes:
    import struct
    import zlib
    f = z.fp
    f.seek(info.header_offset)
    head = f.read(30)
    nlen, xlen = struct.unpack_from("<HH", head, 26)
    f.seek(info.header_offset + 30 + nlen + xlen)
    raw = f.read(info.compress_size)
    return raw if info.compress_type == 0 else zlib.decompress(raw, -15)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("install", help="the game's channel folder, e.g. ...\\StarCitizen\\LIVE")
    ap.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = ap.parse_args()

    p4k = gamefiles.P4k(os.path.join(args.install, "Data.p4k"))
    build = ""
    try:
        with open(os.path.join(args.install, "build_manifest.id"), encoding="utf-8") as f:
            data = json.load(f)["Data"]
            build = f"{data.get('Version')} ({data.get('RequestedP4ChangeNum')})"
    except (OSError, ValueError, KeyError):
        pass
    print("reading Game2.dcb ...", flush=True)
    records = gamefiles.datacore_records(p4k.read("Data/Game2.dcb"))
    loc = gamefiles.localization(p4k.read("Data/Localization/english/global.ini"))
    creatures = _library(p4k, "data/libs/planets/creatures/")
    resources = _library(p4k, "data/libs/planets/resources/")

    ores = build_ores(records, loc)
    bodies, problems = {}, []
    for path in sorted(p4k.names("data/objectcontainers/pu/system/")):
        parts = path.split("/")
        if len(parts) != 6 or not path.endswith(".socpak"):
            continue
        stem = parts[-1][:-len(".socpak")]
        ale = None
        try:
            ale = read_planet_container(p4k, path)
        except ValueError:
            continue    # stars and skyboxes: a .ale that is not a planet document
        except Exception as exc:  # a broken container must not sink the rest
            problems.append(f"{path}: {exc}")
        general = ((ale or {}).get("data") or {}).get("General") or {}
        # Planet tech v4 bodies (every Stanton and Pyro planet in 5.0) carry
        # empty tables here; they spawn from DataCore presets instead.
        if general.get("bV5Planet") != "eV5":
            continue
        if stem not in BODIES:
            problems.append(f"{path}: planet tech v5 body not in BODIES — add it to name it")
            continue
        system, container = BODIES[stem]
        body, probs = build_body(ale, records, creatures, resources, loc)
        problems += [f"{system}/{container}: {p}" for p in probs]
        bodies[f"{system}/{container}"] = body
        print(f"  {system}/{container}: {len(body['ores'])} ores, "
              f"{len(body['harvestables'])} harvestables, {len(body['fauna'])} fauna")

    doc = {
        "_meta": {
            "source": "Star Citizen game files (Game2.dcb rock classes; planet .ale spawn tables)",
            "generated_by": "tools/sync_spawn_tables.py",
            "build": build,
        },
        "ores": ores,
        "bodies": bodies,
        "aliases": ALIASES,
    }
    print(f"{len(ores)} ores, {len(bodies)} bodies with spawn tables")
    for p in problems:
        print("  ! " + p)
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write("\n")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
