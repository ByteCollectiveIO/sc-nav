"""Core navigation math for the SC nav server.

Pure standard-library functions over the containers.json / poi.json dataset.
All coordinate conventions here were verified empirically against the dataset:

- Container positions are meters in the star system's global frame
  (origin = system center, NOT the star — Stanton's star is ~3.2 Gm off origin).
- Surface POI positions are kilometers in the parent body's *rotating* local
  frame (origin = body center).
- POIs with Planet == "Space" store global meters directly.
- latitude  = asin(z / r)                      (matches stored values < 0.01 deg)
- longitude360 = atan2(y, x) mod 360          (matches stored values < 0.01 deg)
- longitude (+/-180 form) = longitude360 - 180

The one thing that cannot be verified offline is the rotation epoch below —
it must be calibrated in game (see README "Calibrating rotation").
"""

from __future__ import annotations

import itertools
import json
import math
import re
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- Rotation model calibration knobs ---------------------------------------
# Community-established simulation epoch. If standing at a known POI shows a
# consistent east/west offset on rotating bodies, tune these.
ROTATION_EPOCH = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
# +1: bodies rotate counterclockwise looking down +Z (local->global = +theta).
# Flip to -1 if calibration shows mirrored rotation drift.
ROTATION_SIGN = 1.0

DEG = math.degrees
RAD = math.radians


@dataclass
class Container:
    name: str
    system: str
    type: str
    internal_name: str
    pos: tuple[float, float, float]  # meters, system frame
    body_radius: float               # meters
    om_radius: float                 # meters
    grid_radius: float               # meters
    rotation_speed: float            # hours per revolution (0 = no spin)
    rotation_adjustment: float       # degrees

    @property
    def is_body(self) -> bool:
        return self.body_radius > 0 and self.type in ("Star", "Planet", "Moon")

    def detection_radius(self) -> float:
        """How close (m) counts as 'at' this container."""
        return max(self.grid_radius, self.om_radius, self.body_radius * 1.5)


@dataclass
class Poi:
    id: int
    name: str
    system: str
    container_name: str | None       # None for Planet == "Space"
    type: str
    local_km: tuple[float, float, float] | None  # body-local km (surface POIs)
    global_m: tuple[float, float, float] | None  # system meters (space POIs)
    latitude: float | None
    longitude: float | None          # +/-180 form
    height_m: float | None
    qt_marker: bool
    custom: bool = False             # user-created, lives in custom_pois.json
    owner_id: int | None = None      # PlayerID who recorded it (custom only)
    owner_handle: str | None = None
    private: bool = False            # owner-only; hidden from the rest of the org
    note: str | None = None          # free-text context; upstream POIs map from Comment
    nearest_qt: str | None = None    # name of nearest QT-marker POI (computed)
    nearest_qt_dist_m: float | None = None  # distance to that marker, meters
    source: str = "starmap"          # catalog origin: "starmap" | "wiki" (#28)
    arrival_radius_m: float | None = None   # per-POI QT arrival radius (#28b)
    # Belt-survey payload (#36, type=="survey" customs only):
    # {rocks: none|sparse|medium|dense, ores: [...], salvage: bool, source: ...}
    survey: dict | None = None
    # Capture time, epoch seconds (custom POIs, #37). None on pre-#37 rows and
    # on imported catalog POIs — treat unknown as "old", never as "now".
    created: float | None = None
    # Admin quality control (poi_overrides table). `disabled` = flagged bad →
    # excluded from routing + search + destination. `qt_marker_base` = the imported
    # qt_marker value captured on first override-apply, so clearing a QT override
    # restores the real value with no reload (stored per-object, not on NavData, to
    # survive out-of-band nav.pois mutation like _capture_poi / account deletion).
    disabled: bool = False
    qt_marker_base: bool | None = None


@dataclass
class Observation:
    """One *sighting* of an ephemeral, user-recorded thing at a location.

    Stored as an append-only log (not an editable entity) because the things
    it records respawn pseudo-randomly — the value is the history of where/what
    was seen, which feeds clustering and heatmaps later. Position is stored in
    the parent body's rotating frame, identical to POIs.

    `category` selects the kind ("resource", "wildlife", …); `data` holds the
    category-specific fields (resource: ore/band/quality; wildlife: species).
    Common geo/owner/biome/note/timestamp fields are shared across categories
    so one capture/serialize/search/summary path serves them all."""

    id: int
    category: str
    system: str
    container_name: str | None
    local_km: tuple[float, float, float] | None
    global_m: tuple[float, float, float] | None
    latitude: float | None
    longitude: float | None
    height_m: float | None           # auto-captured altitude (spawn-rule input)
    biome: str | None                # optional manual field
    note: str | None
    owner_id: int | None
    owner_handle: str | None
    observed_at: str                 # ISO timestamp of the sighting
    data: dict                       # category-specific fields
    # SC shard the sighting was made on (e.g. "pub_use1b_12030094_130"), read
    # from Game.log by the watcher. Ephemeral nodes only exist on their shard,
    # so this is what lets a client hide nodes that aren't on its server. None
    # for legacy records and captures with no shard known.
    shard_id: str | None = None
    # Game build the sighting was made in (`sc-alpha-4.9.0/12344265`, from the
    # watcher's Game.log header). A patch reshuffles surface ore, so this is
    # what patch-staleness will compare (#37.1 §12.1). None for legacy records
    # and captures from a watcher that couldn't read the build.
    game_build: str | None = None
    nearest_qt: str | None = None    # name of nearest QT-marker POI (computed)
    nearest_qt_dist_m: float | None = None  # distance to that marker, meters


def container_name_key(name: str) -> str:
    """Drift-stable form of a container name: lowercased, every non-alnum run
    (hyphens, tabs, spaces) folded to one space. 'ARC-L1', 'ARC L1' and
    'Wide Forest Station\\t' all key identically, so stored data anchored under
    one feed revision's spelling resolves under another's."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name.lower()).split())


@dataclass
class NavData:
    containers: dict[tuple[str, str], Container] = field(default_factory=dict)
    pois: dict[int, Poi] = field(default_factory=dict)
    observations: dict[int, Observation] = field(default_factory=dict)
    systems: list[str] = field(default_factory=list)
    # QT-marker indexes (filled by assign_qt_markers)
    qt_markers: list = field(default_factory=list)               # all qt_marker POIs
    qt_by_container: dict = field(default_factory=dict)           # (system,container) -> [Poi]
    # Per-system asteroid drop-target registry (#35, filled by build_belt_registry)
    belts: dict = field(default_factory=dict)                     # system -> registry row
    # Jump-gate endpoints, (from_system, to_system) -> Poi (build_gate_registry)
    gates: dict = field(default_factory=dict)
    # Drift-tolerant container resolution (see resolve_container):
    # (system, container_name_key) -> Container over the parsed set, plus
    # resolution-ONLY ghosts for anchors that vanished upstream. Ghosts are
    # deliberately absent from `containers` so they never synth POIs, never
    # detect_container a new capture, and never enter the belt registry.
    container_keys: dict = field(default_factory=dict)
    ghost_containers: dict = field(default_factory=dict)
    # Monotonic mutation counter: bump (via touch()) after ANY in-place change
    # to pois/observations — including field edits that don't change a count
    # (note/private/survey edits, override flips). Derived-product caches key
    # on it; count-based keys alias a delete followed by an add.
    version: int = 0

    def touch(self) -> None:
        self.version += 1

    def resolve_container(self, system: str, name: str) -> Container | None:
        """Container by (system, name), tolerant of upstream naming drift.
        Exact key first, then a case/hyphen/whitespace-folded match (the
        2026-08-06 starmap revision renamed 'ARC-L1' -> 'ARC L1', and the old
        feed carried warts like 'Wide Forest Station\\t'), then ghost geometry
        registered for anchors that vanished from the dataset entirely (see
        register_ghost_containers). Stored custom POIs/observations reference
        containers by the name current at capture time — this is what keeps
        that data resolvable across feed revisions."""
        hit = self.containers.get((system, name))
        if hit is not None:
            return hit
        key = (system, container_name_key(name))
        hit = self.container_keys.get(key)
        if hit is not None:
            return hit
        return self.ghost_containers.get(key)

    def container_of(self, entity) -> Container | None:
        """Parent container of any positioned entity (Poi or Observation —
        both carry container_name + system)."""
        if entity.container_name is None:
            return None
        return self.resolve_container(entity.system, entity.container_name)


def load_data(data_dir: str | Path) -> NavData:
    data_dir = Path(data_dir)
    return parse_data(
        json.loads((data_dir / "containers.json").read_text()),
        json.loads((data_dir / "poi.json").read_text()),
    )


def parse_data(containers_raw: list[dict], pois_raw: list[dict]) -> NavData:
    nav = NavData()

    for c in containers_raw:
        cont = Container(
            name=c["ObjectContainer"],
            system=c["System"],
            type=c["Type"],
            internal_name=c.get("InternalName") or "",
            pos=(float(c["XCoord"]), float(c["YCoord"]), float(c["ZCoord"])),
            body_radius=float(c.get("BodyRadius") or 0),
            om_radius=float(c.get("OrbitalMarkerRadius") or 0),
            grid_radius=float(c.get("GRIDRadius") or 0),
            rotation_speed=float(c.get("RotationSpeedX") or 0),
            rotation_adjustment=float(c.get("RotationAdjustmentX") or 0),
        )
        nav.containers[(cont.system, cont.name)] = cont

    # Folded-name index for drift-tolerant resolution (resolve_container).
    # setdefault: if one dataset ever carried both spellings, first row wins —
    # the exact-key lookup still reaches the other.
    for cont in nav.containers.values():
        nav.container_keys.setdefault(
            (cont.system, container_name_key(cont.name)), cont)

    for p in pois_raw:
        is_space = p["Planet"] == "Space"
        xyz = (float(p["XCoord"]), float(p["YCoord"]), float(p["ZCoord"]))
        poi = Poi(
            id=int(p["item_id"]),
            name=p["PoiName"],
            system=p["System"],
            container_name=None if is_space else p["Planet"],
            type=p.get("Type") or "Unknown",
            local_km=None if is_space else xyz,
            global_m=xyz if is_space else None,
            latitude=p.get("Latitude"),
            longitude=p.get("Longitude"),
            height_m=p.get("Height"),
            # Jumpable marker if QTMarker==1, OR Type=="Landing Zone" (major
            # cities like Area18 are QT destinations but are sometimes flagged
            # 0/null upstream). QTMarker is 1/-1/0/null; only 1 counts (bool()
            # would wrongly treat -1 as truthy). Derived here, not by editing
            # the data, so it survives starmap.space refreshes.
            qt_marker=(
                p.get("QTMarker") in (1, "1")
                or (p.get("Type") or "").strip() == "Landing Zone"
            ),
            # Upstream catalog carries a capital-C Comment for some POIs; surface
            # it (read-only) through the same note field custom POIs now use.
            note=p.get("Comment") or None,
        )
        nav.pois[poi.id] = poi

    nav.systems = sorted({c.system for c in nav.containers.values()})
    synth_container_pois(nav)
    return nav


# Container types that are dockable cargo locations (Lagrange stations, jump
# points, asteroid/refinery/naval bases) but live only in the container catalog,
# not the POI catalog — so they aren't otherwise searchable or pickable as
# pickup/dropoff stops. Bodies, bare Lagrange points and asteroid belts are not
# cargo destinations and stay out.
_STATION_CONTAINER_TYPES = {
    "RestStop", "Refinery Station", "Naval Station", "AsteroidBase", "Jumppoint",
}
# Reserved POI id range for these synthesized container-stations (well clear of
# starmap ids ~<50k, custom 1M+, observations 2M+). Ids are derived from the
# container's internal name so they're stable across restarts (run persistence
# can reference them).
CONTAINER_POI_START = 3_000_000


def _station_lagrange_code(internal_name: str | None) -> str | None:
    """The Lagrange designation players actually search by, pulled from a
    station's internal name ('ARC-L1-A Station' -> 'ARC-L1'); None when the name
    isn't Lagrange-style (e.g. 'PYR6 Station', 'Hurston-Wikelo')."""
    base = re.sub(r"[-\s]*[A-Z]?\s*Station\s*$", "", internal_name or "").strip()
    return base if re.search(r"-L[1-5]\b", base) else None


def synth_container_pois(nav: NavData) -> None:
    """Add cargo-relevant station containers to nav.pois as directly-QT-able
    space POIs, so the navigator + cargo planner can search and route to them.
    Skips any whose name already exists as a POI. Lagrange stations get their
    L-code folded into the name ('Wide Forest Station (ARC-L1)') for search."""
    existing = {p.name.strip().lower() for p in nav.pois.values()}
    used_ids = set(nav.pois)
    for cont in nav.containers.values():
        if cont.type not in _STATION_CONTAINER_TYPES:
            continue
        if cont.name.strip().lower() in existing:
            continue
        base = re.sub(r"\s+", " ", cont.name).strip()   # raw names carry stray tabs
        code = _station_lagrange_code(cont.internal_name)
        name = f"{base} ({code})" if code and code.lower() not in base.lower() else base
        pid = CONTAINER_POI_START + (zlib.crc32((cont.internal_name or cont.name).encode()) % 900_000)
        while pid in used_ids:        # crc collisions are vanishingly rare; probe anyway
            pid += 1
        used_ids.add(pid)
        nav.pois[pid] = Poi(
            id=pid, name=name, system=cont.system, container_name=None,
            type=cont.type, local_km=None, global_m=cont.pos,
            latitude=None, longitude=None, height_m=None, qt_marker=True,
        )


# ---------------------------------------------------------------------------
# Wiki locations catalog (#28): poi/locations.json, distilled from the SC Wiki
# API by tools/sync_locations.py. Two consumers: add_wiki_pois imports the
# records as routable POIs (org-toggled, like the starmap catalog), and
# annotate_arrival_radii attaches per-POI QT arrival radii to *whatever* POIs
# are loaded (always on — physics metadata, not content).
# ---------------------------------------------------------------------------

# Reserved id range for wiki-catalog POIs, derived from the record uuid so ids
# are stable across syncs and restarts. Clear of starmap (<50k), custom (1M+),
# observations (2M+) and synthesized container-stations (3M+).
WIKI_POI_START = 4_000_000

# Wiki entity types -> the display vocabulary the POI catalog already uses.
_WIKI_TYPE_LABELS = {
    "Manmade": "Station",
    "Manmade_VisibleOnInteraction": "Station",
    "LandingZone": "Landing Zone",
    "Asteroid_ValidQT": "Asteroid Cluster",
    "Asteroid": "Asteroid Cluster",
    "NavPoint": "Nav Point",
    "JumpPoint": "Jump Point",
    "PointOfInterest": "Point of Interest",
}


def wiki_name_key(name: str) -> tuple[str, ...]:
    """Order-insensitive token key for matching one place name across catalogs.
    Handles the naming drift between the sources: 'ARC-L1 Wide Forest Station'
    (wiki) vs 'Wide Forest Station (ARC-L1)' (synth_container_pois' fold) vs
    'ARC L1' vs 'ARC-L1' — lowercase, strip quotes/parens, fold hyphens to
    spaces, compare as a sorted token set."""
    cleaned = re.sub(r"[()\"'’]", " ", (name or "").lower()).replace("-", " ")
    return tuple(sorted(cleaned.split()))


def poi_override_key(poi: "Poi") -> str:
    """Stable natural key for an admin quality-control override: system + the
    order-insensitive name tokens. Deliberately NOT the numeric id — starmap
    item_ids shift per game patch and wiki dedup keeps the incumbent id, so ids
    don't survive a re-import but this key does. Two POIs sharing this key (the
    same collisions wiki dedup already handles) intentionally share one override."""
    return f"{poi.system.lower()}::" + "|".join(wiki_name_key(poi.name))


def poi_active(poi: "Poi") -> bool:
    """False when an admin has flagged this POI 'bad' (poi_overrides). Disabled
    POIs are excluded from routing (QT markers, destination) and search but stay
    in nav.pois so an admin can un-flag them."""
    return not getattr(poi, "disabled", False)


def apply_poi_overrides(nav: NavData, overrides: list[dict]) -> None:
    """Apply admin quality-control overrides to the live POI set, in place.

    Called on every rebuild AFTER merge_custom_pois/merge_all_observations and
    BEFORE assign_qt_markers, so a forced QT flip propagates into the marker index
    and a flagged POI drops out of routing. Each override is keyed by
    poi_override_key and applies to every POI matching that key.

    `qt_marker` is reversible: the imported value is captured once per Poi in
    `qt_marker_base` (fresh Poi objects each import re-capture it), so clearing an
    override restores the real value without a feed reload."""
    ovmap: dict[str, dict] = {o["key"]: o for o in overrides}
    for p in nav.pois.values():
        if p.qt_marker_base is None:
            p.qt_marker_base = p.qt_marker
        # Reset to imported state first, so a removed override reverts cleanly.
        p.disabled = False
        p.qt_marker = p.qt_marker_base
        ov = ovmap.get(poi_override_key(p))
        if not ov:
            continue
        p.disabled = bool(ov.get("bad"))
        qt = ov.get("qt_override")
        if qt is not None:
            p.qt_marker = bool(qt)


# Pyro's RMB-* derelict mining sites: the wiki types them plain `Asteroid`, whose
# type-level valid_quantum_travel_destination is False (still so in 4.10.1), so
# the feed says qt_valid=false. In-game they ARE quantum targets (user-verified
# 2026-10-06: an org zone built around RMB-SAIC was being drop-planned via
# Terminus instead of "jump to RMB-SAIC"). Each record carries its own QT
# arrival radius. The PYR# L# Lagrange fields share the type but are NOT
# confirmed QT-able in-game, so they stay drop targets.
_PYRO_RMB_RE = re.compile(r"^RMB-[A-Z]+$")


def correct_wiki_qt_valid(locations: list[dict]) -> int:
    """Flip qt_valid on for wiki records the feed mislabels as non-jumpable
    (today: Pyro's RMB-* sites, see _PYRO_RMB_RE). Applied at load, not baked
    into poi/locations.json, so a re-sync can't silently undo it. Mutates in
    place; returns the number of records corrected."""
    n = 0
    for rec in locations:
        if (rec.get("system") == PYRO_SYSTEM and not rec.get("qt_valid")
                and rec.get("type") == "Asteroid"
                and rec.get("arrival_m")
                and _PYRO_RMB_RE.match(str(rec.get("name") or "").strip())):
            rec["qt_valid"] = True
            n += 1
    return n


def add_wiki_pois(nav: NavData, locations: list[dict], source: str = "wiki") -> int:
    """Import wiki-catalog locations into nav.pois as routable POIs (#28a).

    Also loads the game-file catalog (poi/gamefile_locations.json, records of
    the same shape from tools/sync_gamefile_locations.py) with
    source="gamefile"; call it after the wiki one so the wiki record wins a
    shared name.

    Dedup is by (system, token-set name) against everything already loaded —
    starmap POIs, containers, synthesized stations — with the incumbent
    winning, so enabling both catalogs never doubles a place. Never matches on
    position: a POI CIG moved between patches would otherwise double up.
    Call after parse_data/synth_container_pois and before merge_custom_pois
    (custom POIs are user content and may legitimately shadow names).
    Returns the number of POIs added."""
    existing: set[tuple[str, tuple[str, ...]]] = set()
    for p in nav.pois.values():
        existing.add((p.system.lower(), wiki_name_key(p.name)))
    for (system, cname) in nav.containers:
        existing.add((system.lower(), wiki_name_key(cname)))

    added = 0
    for rec in locations:
        key = (rec["system"].lower(), wiki_name_key(rec["name"]))
        if key in existing:
            continue
        existing.add(key)
        pid = WIKI_POI_START + (zlib.crc32(rec["uuid"].encode()) % 900_000)
        while pid in nav.pois:          # crc collisions are vanishingly rare; probe anyway
            pid += 1
        local = rec.get("local_km")
        glob = rec.get("global_m")
        # These catalogs carry only x/y/z. Without a lat/lon a surface POI has
        # no bearing or surface distance (_geo_fields) and never draws on the
        # map, so derive the same fields the starmap feed ships.
        lat = lon = height = None
        body = nav.containers.get((rec["system"], rec.get("container"))) if local else None
        if body is not None and body.is_body:
            lat, lon, r_km = latlon_from_local(local)
            height = r_km * 1000.0 - body.body_radius
        nav.pois[pid] = Poi(
            id=pid,
            name=rec["name"],
            system=rec["system"],
            container_name=rec.get("container") if local else None,
            type=_WIKI_TYPE_LABELS.get(rec.get("type") or "", rec.get("type") or "Unknown"),
            local_km=tuple(local) if local else None,
            global_m=tuple(glob) if glob else None,
            latitude=lat, longitude=lon, height_m=height,
            qt_marker=bool(rec.get("qt_valid")),
            source=source,
            arrival_radius_m=rec.get("arrival_m"),
        )
        added += 1
    return added


def upgrade_qt_markers(nav: NavData, locations: list[dict]) -> int:
    """Promote loaded POIs the wiki catalog knows to be QT destinations (#28a).

    The starmap feed's QTMarker coverage trails the game (150 markers in
    Stanton vs ~550 qt_valid in 4.8 game data — CIG made most outposts QT-able
    in recent patches), so places both catalogs know would stay unroutable
    after dedup. Same derive-don't-edit precedent as parse_data's Landing Zone
    rule. Conservative on purpose: only when the record's name maps to exactly
    ONE loaded POI in that system AND the container agrees (generic repeated
    names like 'Derelict Outpost' never mass-upgrade). Runs under the same org
    toggle as add_wiki_pois. Returns the number of POIs promoted."""
    by_key: dict[tuple[str, tuple[str, ...]], list[Poi]] = {}
    for p in nav.pois.values():
        by_key.setdefault((p.system.lower(), wiki_name_key(p.name)), []).append(p)
    n = 0
    for rec in locations:
        if not rec.get("qt_valid"):
            continue
        cands = by_key.get((rec["system"].lower(), wiki_name_key(rec["name"]))) or []
        if len(cands) != 1:
            continue
        p = cands[0]
        if p.qt_marker or p.custom or p.source == "wiki":
            continue
        rec_container = rec.get("container") if rec.get("local_km") else None
        if (p.container_name or None) != rec_container:
            continue
        p.qt_marker = True
        n += 1
    return n


def annotate_arrival_radii(nav: NavData, locations: list[dict]) -> int:
    """Attach wiki per-POI QT arrival radii to loaded POIs by name (#28b).

    Enrichment, not content: runs regardless of the wiki-POI org toggle, and
    touches starmap/synthesized POIs the wiki also knows (custom POIs won't
    name-match, by design). Radii sharpen run-mode arrival detection; a POI
    with no match keeps None and the caller's flat threshold applies.
    Returns the number of POIs annotated."""
    radii: dict[tuple[str, tuple[str, ...]], float] = {}
    for rec in locations:
        if rec.get("arrival_m"):
            radii[(rec["system"].lower(), wiki_name_key(rec["name"]))] = float(rec["arrival_m"])
    hit = 0
    for p in nav.pois.values():
        if p.arrival_radius_m is None:
            r = radii.get((p.system.lower(), wiki_name_key(p.name)))
            if r:
                p.arrival_radius_m = r
                hit += 1
    return hit


# ---------------------------------------------------------------------------
# Trade-terminal crosswalk: UEX commodity terminals -> routable nav POIs.
#
# UEX terminal rows say WHICH station / outpost / city a terminal sits in (by
# UEX's own ids and place names) but carry no game-file x/y/z. We place each
# terminal on the map by name-matching its location against the POI catalog we
# already have — the same technique synth_container_pois uses to route to
# stations that live only in the container catalog. Several terminals (shops)
# can resolve to the same physical POI. A terminal that doesn't resolve is left
# out of routing (and reported to the caller), never silently mis-placed.
# ---------------------------------------------------------------------------


def _norm_terminal_name(s: str | None) -> str:
    """Case/space-folded key for matching a place name across the two datasets."""
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _terminal_place_candidates(row: dict) -> list[str]:
    """Location names to try matching a terminal against, best anchor first.
    A terminal's `name` (e.g. 'Admin - ARC-L1', 'Platinum Bay - CRU-L4') carries
    a shop-type prefix, so the *physical* location comes from displayname and the
    specific place-name fields; `name`/`nickname` are last-resort fallbacks."""
    out: list[str] = []
    for key in ("displayname", "space_station_name", "outpost_name",
                "city_name", "nickname", "name"):
        v = row.get(key)
        if v and v not in out:
            out.append(v)
    return out


def _terminal_poi_resolver(nav: NavData):
    """Build the name-matcher that places a UEX terminal row on a routable POI.
    Factored out of match_terminals so terminal_stop_kinds can run the *same*
    placement over the unfiltered feed (every terminal type, not just commodity
    desks) — a station's cargo capability is often only stated on a non-commodity
    row (Levski flags its loading dock on 'Cargo Services', not on its commodity
    desk). Matching tries, per place-name candidate:
      1. exact normalized name (station/outpost/city as-is),
      2. Lagrange word-order flip — 'CRU-L4 Shallow Fields Station' (UEX) vs
         'Shallow Fields Station (CRU-L4)' (synth_container_pois' fold),
      3. gateway word-order flip — 'Pyro Gateway' (UEX) vs 'Gateway Station
         Pyro' (dataset).
    Matches against POIs only (travel_cost needs a Poi; synth_container_pois has
    already promoted the station containers we care about into nav.pois)."""
    by_name: dict[str, Poi] = {}
    lag_index: dict[tuple[str, str], Poi] = {}   # (l-code, base) -> poi
    for p in nav.pois.values():
        by_name.setdefault(_norm_terminal_name(p.name), p)
        m = re.search(r"([A-Z]{2,4}-L[1-5])", p.name)
        if m:
            base = re.sub(r"[()]|" + re.escape(m.group(1)), "", p.name)
            lag_index.setdefault((m.group(1).lower(), _norm_terminal_name(base)), p)

    def resolve(row: dict) -> Poi | None:
        for cand in _terminal_place_candidates(row):
            # drop a trailing system qualifier: 'Pyro Gateway (Stanton)'.
            cand = re.sub(r"\s*\((Stanton|Pyro|Nyx|Terra|Magnus)\)\s*$", "",
                          cand, flags=re.I).strip()
            key = _norm_terminal_name(cand)
            if key in by_name:
                return by_name[key]
            lag = re.match(r"([A-Z]{2,4}-L[1-5])\s+(.*)", cand)
            if lag:
                base = _norm_terminal_name(re.sub(r"\bstation\b", "", lag.group(2)))
                hit = lag_index.get((lag.group(1).lower(), base))
                if hit:
                    return hit
            gate = re.match(r"(.*)\s+Gateway$", cand, flags=re.I)
            if gate:
                hit = by_name.get(_norm_terminal_name(f"Gateway Station {gate.group(1)}"))
                if hit:
                    return hit
        return None

    return resolve


def match_terminals(nav: NavData, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Resolve UEX terminal rows to routable nav POIs by name.

    Returns ``(resolved, unmatched)`` where each resolved entry is
    ``{id, name, system, poi_id, poi_name}`` (``id`` = UEX terminal id) and each
    unmatched entry is the original row (for logging / coverage stats)."""
    resolve = _terminal_poi_resolver(nav)
    resolved: list[dict] = []
    unmatched: list[dict] = []
    for row in rows:
        poi = resolve(row)
        if poi is None:
            unmatched.append(row)
            continue
        resolved.append({
            "id": row.get("id"),
            "name": row.get("displayname") or row.get("name") or poi.name,
            "system": row.get("star_system_name") or poi.system,
            "poi_id": poi.id,
            "poi_name": poi.name,
        })
    return resolved, unmatched


# ---------------------------------------------------------------------------
# Stop kinds: can this ship physically trade here? (#34)
#
# Big freighters can't use every terminal. A Hull-C has no landing gear at all —
# it can only ever moor at a station cargo dock — and even ships that *can* land
# planetside find it a chore. So a trade stop has two facts worth knowing:
#
#   place — "station" (orbital), "city" (planetary landing zone) or "outpost"
#           (surface). From UEX's own location ids, which are unambiguous.
#   dock  — the station has a cargo dock (docking collar + loading dock), the
#           thing a Hull-C/D/E or Kraken moors to. UEX states this per *terminal*
#           (`has_loading_dock`), but a station has many terminal desks and only
#           some carry the flag — Levski declares its dock on 'Cargo Services',
#           never on its commodity desk. So the flag is OR-ed across every
#           terminal at the POI, which is why this runs over the unfiltered feed.
#
# The two are independent axes, not nested: Levski is a *planetary* landing zone
# that nonetheless has a Hull-C cargo dock, so "stations only" excludes it while
# "cargo dock" keeps it. That's correct — they answer different questions ("I
# hate surface landings" vs "my ship physically cannot land").
# ---------------------------------------------------------------------------

STOP_MODES = ("any", "no_outposts", "stations", "dock")

# Jump gateways are one station template, stamped out once per jump point, and
# every one of them has a cargo deck. UEX only flags `has_loading_dock` on some
# of them (the Nyx-side gateways are missing it — the system is newly added and
# its rows are thin), so we assert the capability from the architecture instead
# of trusting a feed that is demonstrably incomplete here.
_GATEWAY_RE = re.compile(r"\bgateway\b", re.I)


def terminal_stop_kinds(nav: NavData, rows: list[dict]) -> dict[int, dict]:
    """Classify every POI that has a UEX terminal on it: {poi_id: {place, dock}}.

    `rows` must be the *unfiltered* live terminal feed (all types) — see the
    module note above on why a commodity-only view under-reports cargo docks.
    A POI with no terminal row simply isn't in the map (it can't be a trade
    endpoint anyway; every price point resolves through this same crosswalk)."""
    resolve = _terminal_poi_resolver(nav)
    out: dict[int, dict] = {}
    for row in rows:
        poi = resolve(row)
        if poi is None:
            continue
        rec = out.setdefault(poi.id, {"place": None, "dock": False})
        # A place is a station if ANY of its rows say so; outpost/city rows on the
        # same POI are then just desks inside it. Station wins, city beats outpost.
        if row.get("id_space_station"):
            rec["place"] = "station"
        elif row.get("id_city") and rec["place"] != "station":
            rec["place"] = "city"
        elif row.get("id_outpost") and rec["place"] is None:
            rec["place"] = "outpost"
        if row.get("has_loading_dock"):
            rec["dock"] = True
    for poi_id, rec in out.items():
        if rec["place"] is None:
            rec["place"] = "outpost"        # unclassifiable: assume the strict case
        poi = nav.pois.get(poi_id)
        if poi is not None and _GATEWAY_RE.search(poi.name or ""):
            rec["dock"] = True              # see _GATEWAY_RE
    return out


def stop_exclusions(stop_kinds: dict[int, dict], mode: str) -> frozenset[int]:
    """The POIs a `mode` ('no_outposts' | 'stations' | 'dock') forbids as a buy
    or sell stop —
    ready to hand the solver as `exclude_poi_ids`. Empty for 'any' (and for any
    unrecognized mode: an unknown restriction must never silently drop stops).

    Exclusion is positive-knowledge-only in one direction and strict in the
    other: a POI we have no classification for is left OUT of the returned set
    (it has no terminal, so it can never be a trade endpoint), but a POI we *do*
    know and that fails the test is always excluded. A Hull-C is never routed to
    a stop we merely failed to classify, because such stops don't exist in the
    price feed."""
    if mode == "no_outposts":
        # Stations + cities, no outposts. A city (Lorville, Area18, New Babbage,
        # Orison, Levski) loads under a roof through a freight elevator; an
        # outpost means suiting up and hauling boxes across the surface. Players
        # who want the indoor experience are excluding the *outpost*, not asking
        # for orbit — which is exactly what 'stations' would have given them.
        return frozenset(pid for pid, rec in stop_kinds.items()
                         if rec["place"] == "outpost")
    if mode == "stations":
        return frozenset(pid for pid, rec in stop_kinds.items()
                         if rec["place"] != "station")
    if mode == "dock":
        return frozenset(pid for pid, rec in stop_kinds.items() if not rec["dock"])
    return frozenset()


# ---------------------------------------------------------------------------
# Rotation + frame transforms
# ---------------------------------------------------------------------------


def rotation_degrees(container: Container, t_unix: float) -> float:
    """Body's current rotation angle around +Z, degrees."""
    if container.rotation_speed == 0:
        return 0.0
    hours = (t_unix - ROTATION_EPOCH) / 3600.0
    revolutions = hours / container.rotation_speed
    return ROTATION_SIGN * ((revolutions * 360.0 + container.rotation_adjustment) % 360.0)


def _rot_z(v: tuple[float, float, float], deg: float) -> tuple[float, float, float]:
    a = RAD(deg)
    c, s = math.cos(a), math.sin(a)
    return (v[0] * c - v[1] * s, v[0] * s + v[1] * c, v[2])


def global_to_local_km(container: Container, pos_m, t_unix: float):
    """System-frame meters -> body-local km (rotating frame)."""
    rel = (
        pos_m[0] - container.pos[0],
        pos_m[1] - container.pos[1],
        pos_m[2] - container.pos[2],
    )
    unrot = _rot_z(rel, -rotation_degrees(container, t_unix))
    return (unrot[0] / 1000.0, unrot[1] / 1000.0, unrot[2] / 1000.0)


def local_km_to_global(container: Container, local_km, t_unix: float):
    """Body-local km (rotating frame) -> system-frame meters."""
    rot = _rot_z(local_km, rotation_degrees(container, t_unix))
    return (
        rot[0] * 1000.0 + container.pos[0],
        rot[1] * 1000.0 + container.pos[1],
        rot[2] * 1000.0 + container.pos[2],
    )


def poi_global_m(nav: NavData, entity, t_unix: float):
    """Global system-frame position of a Poi or ResourceNode at time t."""
    if entity.global_m is not None:
        return entity.global_m
    container = nav.container_of(entity)
    if container is None or entity.local_km is None:
        return None
    return local_km_to_global(container, entity.local_km, t_unix)


# Both POIs and resource nodes resolve their position the same way.
entity_global_m = poi_global_m


# ---------------------------------------------------------------------------
# Spherical helpers
# ---------------------------------------------------------------------------


def latlon_from_local(local_km) -> tuple[float, float, float]:
    """Returns (latitude, longitude(+/-180), radius_km). Convention verified
    against the dataset: lon360 = atan2(y, x); in-game longitude = lon360 - 180."""
    x, y, z = local_km
    r = math.sqrt(x * x + y * y + z * z)
    if r == 0:
        return 0.0, 0.0, 0.0
    lat = DEG(math.asin(max(-1.0, min(1.0, z / r))))
    lon360 = DEG(math.atan2(y, x)) % 360.0
    lon = lon360 - 180.0
    return lat, lon, r


def local_km_from_latlon(lat, lon, radius_m) -> tuple[float, float, float]:
    """Inverse of latlon_from_local on the body surface: (lat, lon ±180) ->
    body-local km at sea level. Used to place a grid-cell center back into the
    rotating frame so we can find the QT marker nearest to it."""
    r = radius_m / 1000.0
    lon360 = RAD(lon + 180.0)
    return (r * math.cos(RAD(lat)) * math.cos(lon360),
            r * math.cos(RAD(lat)) * math.sin(lon360),
            r * math.sin(RAD(lat)))


def great_circle(lat1, lon1, lat2, lon2, radius_m) -> tuple[float, float]:
    """Returns (surface distance m, initial bearing deg 0..360, 0=N, 90=E)."""
    p1, p2 = RAD(lat1), RAD(lat2)
    dl = RAD(lon2 - lon1)
    sin_p1, cos_p1 = math.sin(p1), math.cos(p1)
    sin_p2, cos_p2 = math.sin(p2), math.cos(p2)

    central = math.acos(
        max(-1.0, min(1.0, sin_p1 * sin_p2 + cos_p1 * cos_p2 * math.cos(dl)))
    )
    bearing = DEG(
        math.atan2(
            math.sin(dl) * cos_p2,
            cos_p1 * sin_p2 - sin_p1 * cos_p2 * math.cos(dl),
        )
    ) % 360.0
    return central * radius_m, bearing


def dist3(a, b) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


# ---------------------------------------------------------------------------
# Container detection + nav state
# ---------------------------------------------------------------------------


def detect_container(nav: NavData, pos_m) -> Container | None:
    """Nearest container whose detection radius covers the position.
    Searched across all systems — /showlocation doesn't say which system the
    player is in, so proximity to a known body is what identifies it."""
    best, best_d = None, math.inf
    for c in nav.containers.values():
        radius = c.detection_radius()
        if radius <= 0:
            continue
        d = dist3(pos_m, c.pos)
        if d <= radius and d < best_d:
            best, best_d = c, d
    return best


def _geo_fields(nav, entity, t, pos_m, player_lat, player_lon, surface_radius_m):
    """Distance / surface-distance / bearing common to POIs and nodes."""
    gp = entity_global_m(nav, entity, t)
    out = {
        "distance_m": dist3(pos_m, gp) if gp else None,
        "bearing_deg": None,
        "surface_distance_m": None,
        "latitude": entity.latitude,
        "longitude": entity.longitude,
    }
    if (
        player_lat is not None
        and surface_radius_m
        and entity.latitude is not None
        and entity.longitude is not None
    ):
        sd, bearing = great_circle(
            player_lat, player_lon, entity.latitude, entity.longitude, surface_radius_m
        )
        out["surface_distance_m"] = sd
        out["bearing_deg"] = bearing
    return out


def _poi_base(poi) -> dict:
    return {
        "kind": "poi",
        "id": poi.id,
        "name": poi.name,
        "type": poi.type,
        "system": poi.system,
        "container": poi.container_name or "Space",
        "qt_marker": poi.qt_marker,
        "custom": poi.custom,
        "latitude": poi.latitude,
        "longitude": poi.longitude,
        # Altitude above the surface. A body-anchored POI is NOT necessarily on
        # the ground: Daymar alone carries an orbital station 288 km up, a comm
        # array at 165 km and two laser platforms at ~12.6 km, all with a
        # perfectly good ground track. Anything picking "somewhere near here"
        # off a lat/lon has to be able to tell those apart (#37.1).
        "height_m": poi.height_m,
        "owner_id": poi.owner_id,
        "owner_handle": poi.owner_handle,
        "private": getattr(poi, "private", False),
        "note": poi.note,
        "nearest_qt": poi.nearest_qt,
        "nearest_qt_dist_m": poi.nearest_qt_dist_m,
        "source": getattr(poi, "source", "starmap"),
        "arrival_radius_m": getattr(poi, "arrival_radius_m", None),
    }


def obs_mined(obs) -> bool:
    """True if this sighting has been flagged as already-mined. The flag lives
    under the observation's `data` (so it round-trips through every persist path
    without a schema change); a mined node is a depleted node — hidden from the
    live NEARBY list + map for everyone, but kept in the log for the heatmaps
    and still recoverable via search."""
    data = getattr(obs, "data", None)
    return bool(data and data.get("mined_at"))


def _observation_base(obs) -> dict:
    cat = OBSERVATION_CATEGORIES[obs.category]
    # Flatten category data first (ore/band/quality or species for the UI),
    # then set the canonical fields so a data key can never clobber them.
    out = dict(obs.data)
    out.update({
        "kind": obs.category,
        "id": obs.id,
        "name": cat["display_name"](obs.data),
        "type": obs.data.get(cat["type_field"]),
        "system": obs.system,
        "container": obs.container_name or "Space",
        "latitude": obs.latitude,
        "longitude": obs.longitude,
        "biome": obs.biome,
        "note": obs.note,
        "owner_id": obs.owner_id,
        "owner_handle": obs.owner_handle,
        "observed_at": obs.observed_at,
        "shard_id": obs.shard_id,
        "nearest_qt": obs.nearest_qt,
        "nearest_qt_dist_m": obs.nearest_qt_dist_m,
        "custom": True,
    })
    return out


def _poi_summary(nav, poi, t, pos_m, player_lat=None, player_lon=None, surface_radius_m=None):
    out = _poi_base(poi)
    out.update(_geo_fields(nav, poi, t, pos_m, player_lat, player_lon, surface_radius_m))
    return out


def _observation_summary(nav, obs, t, pos_m, player_lat=None, player_lon=None, surface_radius_m=None):
    out = _observation_base(obs)
    out.update(_geo_fields(nav, obs, t, pos_m, player_lat, player_lon, surface_radius_m))
    return out


def poi_visible_to(poi, viewer_owner_ids) -> bool:
    """A POI is visible to a viewer unless it's marked private and owned by
    someone else. Privacy is keyed on the in-game PlayerID(s) the viewer owns
    (`viewer_owner_ids`); shared POIs are visible to everyone."""
    if not getattr(poi, "private", False):
        return True
    return poi.owner_id is not None and poi.owner_id in viewer_owner_ids


def build_scope_index(nav: "NavData"):
    """Bucket POIs/observations by (system, container_name) so `compute_state`
    can pull just the entities in a viewer's current scope instead of scanning
    the whole dataset on every call. container_name None = space entities.

    Returns (pois_by_scope, obs_by_scope): pois_by_scope[(system, container)] is
    a list of Poi; obs_by_scope[(system, container)] is {category: [Observation]}.
    """
    pois_by_scope: dict = {}
    # list() snapshots: this can run from worker threads (dataset-refresh
    # flush, solvers) while the event loop mutates the dicts under hub.lock.
    for p in list(nav.pois.values()):
        pois_by_scope.setdefault((p.system, p.container_name), []).append(p)
    obs_by_scope: dict = {}
    for o in list(nav.observations.values()):
        (obs_by_scope.setdefault((o.system, o.container_name), {})
                     .setdefault(o.category, []).append(o))
    return pois_by_scope, obs_by_scope


def scope_index(nav: "NavData"):
    """Cached (pois_by_scope, obs_by_scope) for `nav`, rebuilt lazily on any
    mutation. Keyed on nav.version (bumped by every mutation site via touch())
    — counts alone alias a delete followed by an add across separate requests,
    leaving a stale index. Counts stay in the key as belt-and-suspenders for a
    mutation site that forgets to touch()."""
    key = (getattr(nav, "version", 0), len(nav.pois), len(nav.observations))
    cache = getattr(nav, "_scope_cache", None)
    if cache is None or cache[0] != key:
        cache = (key, *build_scope_index(nav))
        nav._scope_cache = cache
    return cache[1], cache[2]


def obs_by_category(nav: "NavData") -> dict:
    """Cached {category: [Observation]} over the whole dataset — the candidate
    pool for deep-space fixes (no container to scope on) and the element
    finder. Derived from scope_index's buckets so it shares the same
    invalidation; consumers must treat it as read-only."""
    key = (getattr(nav, "version", 0), len(nav.pois), len(nav.observations))
    cache = getattr(nav, "_obs_cat_cache", None)
    if cache is None or cache[0] != key:
        _, obs_idx = scope_index(nav)
        by_cat: dict = {}
        for scoped in obs_idx.values():
            for cat, lst in scoped.items():
                by_cat.setdefault(cat, []).extend(lst)
        cache = (key, by_cat)
        nav._obs_cat_cache = cache
    return cache[1]


def compute_state(
    nav: NavData,
    pos_m,
    t_unix: float,
    destination_id: int | None = None,
    prev_pos=None,
    prev_t: float | None = None,
    nearest_count: int = 10,
    viewer_owner_ids=frozenset(),
    pinned_ids=frozenset(),
    surface_zones=(),
    target: Poi | None = None,
) -> dict:
    """Full navigation state for one position sample. `viewer_owner_ids` are the
    PlayerIDs the viewer owns, used to hide other members' private POIs.
    `pinned_ids` are observation ids this viewer bookmarked — always surfaced in
    their own list regardless of distance rank. `surface_zones` are the org's
    named areas (#37.1); the one under the fix scopes the resource forecast.
    `target` is a ready-made destination that wins over `destination_id`: a
    call for help (#52), which must never sit in nav.pois where lists, search
    and the planners would find it. The caller checks who may see it."""
    container = detect_container(nav, pos_m)

    lat = lon = None
    altitude_m = None
    surface_radius_m = None
    if container is not None and container.is_body:
        local = global_to_local_km(container, pos_m, t_unix)
        lat, lon, r_km = latlon_from_local(local)
        altitude_m = r_km * 1000.0 - container.body_radius
        surface_radius_m = container.body_radius

    speed_ms = None
    if prev_pos is not None and prev_t is not None and t_unix > prev_t:
        dt = t_unix - prev_t
        if dt <= 300:
            speed_ms = dist3(pos_m, prev_pos) / dt

    def _nearest(entities, summarize):
        rows = [
            summarize(nav, e, t_unix, pos_m, lat, lon, surface_radius_m)
            for e in entities
        ]
        return sorted(
            (r for r in rows if r["distance_m"] is not None),
            key=lambda r: r["distance_m"],
        )[:nearest_count]

    # Scope candidates up front instead of scanning the whole dataset: at a
    # container, only that container's entities + the system's space entities are
    # in range; in deep space everything is in scope (no container to narrow on).
    # This is O(entities in scope), not O(dataset), which matters because a busy
    # org accumulates thousands of observations and every position sample (and
    # every coalesced dataset refresh) recomputes this.
    pois_idx, obs_idx = scope_index(nav)
    if container is not None:
        skey = container.system
        cand_pois = pois_idx.get((skey, container.name), []) + pois_idx.get((skey, None), [])
        here = obs_idx.get((skey, container.name), {})
        space = obs_idx.get((skey, None), {})
        # Per-category so a dense category (e.g. resources) can't starve a sparse
        # one (e.g. wildlife) out of the merged list.
        obs_by_cat = {cat: here.get(cat, []) + space.get(cat, [])
                      for cat in OBSERVATION_CATEGORIES}
    else:
        cand_pois = list(nav.pois.values())
        # Whole-dataset pool, but from the version-keyed cache — a deep-space
        # fix (haulers in QT, halo miners) must not re-bucket every
        # observation per position sample.
        obs_by_cat = obs_by_category(nav)

    visible_pois = [p for p in cand_pois if poi_visible_to(p, viewer_owner_ids)]
    # Survey marks (#36) are a specialized mapping artifact — a single pocket can
    # hold hundreds, which would swamp the distance-capped NEARBY list and starve
    # out real POIs. Split them into their own list so the navigator can hide
    # them by default (toggle) while keeping them searchable.
    survey_pois = [p for p in visible_pois
                   if (p.type or "").strip().lower() == SURVEY_POI_TYPE]
    main_pois = [p for p in visible_pois
                 if (p.type or "").strip().lower() != SURVEY_POI_TYPE]
    nearest_pois = _nearest(main_pois, _poi_summary)
    nearest_survey = _nearest(survey_pois, _poi_summary)
    nearest_observations = []
    for cat in OBSERVATION_CATEGORIES:
        # Mined-out nodes are depleted — drop them from the candidate pool so
        # they neither draw on the map nor consume a scarce top-N NEARBY slot.
        live = [o for o in obs_by_cat.get(cat, []) if not obs_mined(o)]
        nearest_observations += _nearest(live, _observation_summary)

    # Pinned observations (personal bookmarks) are surfaced in their own list
    # regardless of distance rank — resolved from the whole dataset by id, since
    # a bookmark you want to fly back to is usually NOT one of the nearest few.
    pinned_observations = []
    for oid in pinned_ids:
        obs = nav.observations.get(oid)
        if obs is None:
            continue
        same = (container is not None
                and obs.container_name == container.name
                and obs.system == container.system)
        row = _observation_summary(
            nav, obs, t_unix, pos_m,
            lat if same else None,
            lon if same else None,
            surface_radius_m if same else None,
        )
        row["pinned"] = True
        pinned_observations.append(row)
    pinned_observations.sort(
        key=lambda r: (r["surface_distance_m"] if r["surface_distance_m"] is not None
                       else r["distance_m"] if r["distance_m"] is not None else math.inf)
    )

    # "What's around me" forecast — only meaningful on a body surface. Ores and
    # harvestables are forecast separately (their compositions are never pooled).
    forecast = None
    harvestable_forecast = None
    wildlife_forecast = None
    biome_hint = None
    if container is not None and container.is_body and lat is not None:
        # Which named area the fix is standing in, so the forecast assumes THIS
        # ground rather than the whole moon. The client runs the same predicate
        # for its "you're in <area>" chip and deliberately does not receive a
        # zone field here; this is the test done once, for the pass over the
        # body's sightings we were already paying for.
        zone = forecast_zone_at(surface_zones, container.system, container.name,
                                lat, lon, container.body_radius, altitude_m)
        forecast, harvestable_forecast, wildlife_forecast = (
            resource_forecast(
                nav, container.system, container.name, lat, lon,
                container.body_radius, category=cat, zone=zone)
            for cat in ("resource", "harvestable", "wildlife")
        )
        biome_hint = zone_biomes(nav, container.system, container.name,
                                 container.body_radius, zone)

    destination = None
    dest_entity = nav.pois.get(destination_id)
    # Never route to another member's private POI, even if its id is known.
    if dest_entity is not None and not poi_visible_to(dest_entity, viewer_owner_ids):
        dest_entity = None
    # Drop a session that's still holding a destination an admin has since flagged
    # bad — otherwise it would keep routing to a POI hidden from everyone else.
    if dest_entity is not None and not poi_active(dest_entity):
        dest_entity = None
    if dest_entity is None:
        dest_entity = nav.observations.get(destination_id)
    if target is not None:
        dest_entity = target
    if dest_entity is not None:
        # Same body only if both name AND system match — names can repeat
        # across the multi-system dataset (matches _in_scope's guard).
        same_container = (
            container is not None
            and dest_entity.container_name == container.name
            and dest_entity.system == container.system
        )
        # Pick the summarizer from the entity we actually resolved, not from a
        # second id lookup that could disagree if an id ever exists in both.
        summarize = _observation_summary if isinstance(dest_entity, Observation) else _poi_summary
        destination = summarize(
            nav,
            dest_entity,
            t_unix,
            pos_m,
            lat if same_container else None,
            lon if same_container else None,
            surface_radius_m if same_container else None,
        )
        destination["same_container"] = same_container
        destination["eta_s"] = None
        # Explicit None check: a true surface distance of 0.0 (standing on it)
        # must not fall back to the 3D distance.
        guide = destination["surface_distance_m"]
        if guide is None:
            guide = destination["distance_m"]
        if speed_ms and speed_ms > 1 and guide is not None:
            destination["eta_s"] = guide / speed_ms

    return {
        "t": t_unix,
        "position": {"x": pos_m[0], "y": pos_m[1], "z": pos_m[2]},
        "system": container.system if container else None,
        "container": (
            {
                "name": container.name,
                "type": container.type,
                "distance_from_center_m": dist3(pos_m, container.pos),
                "body_radius_m": container.body_radius,
                "is_body": container.is_body,
            }
            if container
            else None
        ),
        "latitude": lat,
        "longitude": lon,
        "altitude_m": altitude_m,
        "speed_ms": speed_ms,
        "destination": destination,
        "nearest_pois": nearest_pois,
        "nearest_survey": nearest_survey,
        "nearest_observations": nearest_observations,
        "pinned_observations": pinned_observations,
        "resource_forecast": forecast,
        "wildlife_forecast": wildlife_forecast,
        "harvestable_forecast": harvestable_forecast,
        "biome_hint": biome_hint,
    }


# ---------------------------------------------------------------------------
# Custom (user-created) POIs
# ---------------------------------------------------------------------------

# Reserved ID range so customs never collide with upstream item_ids (~1-2000).
CUSTOM_ID_START = 1_000_000


def _frame_at(nav: NavData, pos_m, t_unix: float, system_hint: str | None = None):
    """Resolve a global position into storage form: returns
    (system, container_name, local_km, global_m, lat, lon, height_m).

    Deep space is ambiguous from coordinates alone: every system's data is
    centered on its own (0,0,0) in one shared numeric space, so the raw
    nearest-container heuristic can name the wrong system 20 Gm out (an Aaron
    Halo position can sit nearer a Pyro container than any Stanton one).
    `system_hint` — the caller's context (the session's last container-
    confirmed system) — wins when detection fails; the heuristic is the
    fallback of last resort. Stamping "Unknown" would make travel_cost treat
    the POI as cross-system and unroutable."""
    container = detect_container(nav, pos_m)
    if container is None:
        system = system_hint or system_at(nav, pos_m) or "Unknown"
        return system, None, None, tuple(pos_m), None, None, None
    local = global_to_local_km(container, pos_m, t_unix)
    lat = lon = height = None
    if container.body_radius > 0:
        lat, lon, r_km = latlon_from_local(local)
        height = r_km * 1000.0 - container.body_radius
    return container.system, container.name, local, None, lat, lon, height


def custom_poi_from_position(
    nav: NavData,
    pos_m,
    t_unix: float,
    name: str,
    poi_type: str,
    poi_id: int,
    owner_id: int | None = None,
    owner_handle: str | None = None,
    qt_marker: bool = False,
    private: bool = False,
    note: str | None = None,
    system_hint: str | None = None,
    survey: dict | None = None,
) -> Poi:
    """Create a POI at a global position, stored the same way the upstream
    dataset stores it: body-local rotating-frame km when at a container,
    global meters when in open space.

    Set qt_marker=True to record the POI as a jumpable quantum-travel marker
    (e.g. an Orbital Marker the user is mapping) so it becomes a candidate
    nearest-jump target for every other entity. `system_hint` disambiguates a
    deep-space capture (see _frame_at)."""
    system, cname, local, gm, lat, lon, height = _frame_at(nav, pos_m, t_unix, system_hint)
    poi = Poi(
        id=poi_id,
        name=name,
        system=system,
        container_name=cname,
        type=poi_type,
        local_km=local,
        global_m=gm,
        latitude=lat,
        longitude=lon,
        height_m=height,
        qt_marker=bool(qt_marker),
        custom=True,
        owner_id=owner_id,
        owner_handle=owner_handle,
        private=bool(private),
        note=note,
        survey=survey,
        created=t_unix,
    )
    poi.nearest_qt, poi.nearest_qt_dist_m = nearest_qt_marker(nav, poi, t_unix)
    return poi


def custom_poi_to_dict(poi: Poi) -> dict:
    return {
        "id": poi.id,
        "name": poi.name,
        "system": poi.system,
        "container": poi.container_name,
        "type": poi.type,
        "local_km": list(poi.local_km) if poi.local_km else None,
        "global_m": list(poi.global_m) if poi.global_m else None,
        "latitude": poi.latitude,
        "longitude": poi.longitude,
        "height_m": poi.height_m,
        "qt_marker": poi.qt_marker,
        "owner_id": poi.owner_id,
        "owner_handle": poi.owner_handle,
        "private": poi.private,
        "note": poi.note,
        "survey": poi.survey,
        "created": poi.created,
    }


def poi_from_custom_dict(d: dict) -> Poi:
    return Poi(
        id=int(d["id"]),
        name=d["name"],
        system=d.get("system") or "Unknown",
        container_name=d.get("container"),
        type=d.get("type") or "Custom",
        local_km=tuple(d["local_km"]) if d.get("local_km") else None,
        global_m=tuple(d["global_m"]) if d.get("global_m") else None,
        latitude=d.get("latitude"),
        longitude=d.get("longitude"),
        height_m=d.get("height_m"),
        qt_marker=bool(d.get("qt_marker")),
        custom=True,
        owner_id=d.get("owner_id"),
        owner_handle=d.get("owner_handle"),
        private=bool(d.get("private")),
        note=d.get("note"),
        survey=d.get("survey") or None,
        created=d.get("created"),
    )


def merge_custom_pois(nav: NavData, custom_dicts: list[dict]) -> None:
    for d in custom_dicts:
        try:
            poi = poi_from_custom_dict(d)
        except (KeyError, ValueError, TypeError) as exc:
            print(f"[sc-nav] skipping bad custom POI record: {exc}")
            continue
        nav.pois[poi.id] = poi


def register_ghost_containers(nav: NavData, snapshot_loader) -> list[str]:
    """Recover position resolution for stored data whose anchor container
    vanished from the current dataset. A capture inside a container's grid is
    stored container-relative (local_km, no global_m) — correct for rotating
    bodies, but it makes the data unreadable the day upstream deletes the
    container (2026-08-06: 'Wide Forest Station', whose 70,000 km grid held
    the org's ARC-L1 cluster survey marks). For each unresolvable anchor
    referenced by a merged custom POI or observation, pull the container's
    geometry from the shipped snapshot (`snapshot_loader()` -> raw feed rows,
    called only when something is actually missing) and register it as a
    resolution-only ghost. Returns the ghosted names for the caller's log.

    Space containers don't rotate (rotation_speed 0), so snapshot geometry
    resolves those anchors exactly; for a rotating body the snapshot's
    rotation params are the same physical constants. Anchors absent from the
    snapshot too stay unresolved — better dark than guessed."""
    entities = [p for p in nav.pois.values() if p.custom] + \
               list(nav.observations.values())
    missing = {(e.system, e.container_name) for e in entities
               if e.container_name is not None and e.global_m is None
               and nav.resolve_container(e.system, e.container_name) is None}
    if not missing:
        return []
    snap = parse_data(snapshot_loader() or [], [])
    ghosted = []
    for system, name in missing:
        cont = snap.resolve_container(system, name)
        if cont is None:
            continue
        nav.ghost_containers[(system, container_name_key(name))] = cont
        ghosted.append(f"{name.strip()} ({system})")
    return sorted(ghosted)


# ---------------------------------------------------------------------------
# Observations (ephemeral user-recorded things — append-only log per category)
# ---------------------------------------------------------------------------

# Shared id space across all observation categories, above custom POIs (1M).
OBSERVATION_ID_START = 2_000_000


UNKNOWN_QUALITY = "Unk"

# SC 4.10's fine-grained material scale. A scanned rock states it per
# composition line ("74.45% QUANTANIUM (RAW) 344"), which is where a surveyor
# reads it from; the scanner no longer shows the coarse B1-B8 grouping at all.
MATERIAL_Q_MAX = 1000


def clean_material_q(q) -> int | None:
    """A reported Q0-1000 material quality, or None when it wasn't read.
    The capture endpoint bounds its own input (NodeCaptureIn 422s out of range);
    this clamps instead so a record arriving any other way still derives a band
    rather than silently losing one."""
    try:
        return max(0, min(MATERIAL_Q_MAX, int(q)))
    except (TypeError, ValueError):
        return None


# A rock scan can list the node's own ore more than once, at different Q
# ("30% GOLD 650" + "50% GOLD 325"), and a single Q field made the surveyor pick
# which one to type — so the same rock was stored as Q650 by one member and
# Q325 by the next. The lines are the scan as read; the headline Q is DERIVED
# from them (share-weighted) so every record answers the same question.
# Other ores in the rock are deliberately out of scope: a secondary line must
# never count as a sighting of that ore, and the node's `ore` stays the unit
# the forecasts count.
QUALITY_LINES_MAX = 8


def clean_quality_lines(lines) -> list[dict] | None:
    """[{pct, q}] with a positive share and a readable Q, or None when nothing
    usable was given. Clamps rather than raises — the capture endpoint bounds
    its own input; this keeps a record arriving any other way derivable."""
    if not isinstance(lines, list):
        return None
    out = []
    for ln in lines[:QUALITY_LINES_MAX]:
        if not isinstance(ln, dict):
            continue
        q = clean_material_q(ln.get("q"))
        try:
            pct = float(ln.get("pct"))
        except (TypeError, ValueError):
            continue
        if q is None or not math.isfinite(pct) or pct <= 0:
            continue
        out.append({"pct": round(min(pct, 100.0), 2), "q": q})
    return out or None


def quality_lines_summary(lines: list[dict]) -> dict:
    """The headline figures one set of lines implies: `q` = share-weighted Q
    (what mining the rock out yields on average), `q_min`/`q_max` = the spread,
    `share` = how much of the rock is this ore, in percent."""
    total = sum(ln["pct"] for ln in lines)
    return {
        # half-up, not Python's banker's round: the form previews this in JS
        # (Math.round), and the preview must match what gets stored
        "q": int(math.floor(sum(ln["pct"] * ln["q"] for ln in lines) / total + 0.5)),
        "q_min": min(ln["q"] for ln in lines),
        "q_max": max(ln["q"] for ln in lines),
        "share": round(min(total, 100.0), 2),
    }


def quality_for_band(band) -> str:
    # Band is unknown until a node is mined; band None/non-numeric -> "Unk".
    try:
        band = max(1, min(8, int(band)))
    except (TypeError, ValueError):
        return UNKNOWN_QUALITY
    if band == 1:
        return "Lowest"
    if band <= 4:
        return "Low to Mid"
    if band <= 6:
        return "Good / High"
    if band == 7:
        return "Very High"
    return "Perfect"


def _normalize_resource(data: dict) -> dict:
    data = dict(data)
    # Q is the finer reading AND the only one 4.10 actually shows, so when it's
    # present the band is a pure projection of it (same rule as a marketplace
    # lot) and the two can never drift apart. `band` survives as the sole input
    # for pre-4.10 records and for a scan nobody read the numbers off.
    lines = clean_quality_lines(data.get("lines"))
    for k in ("lines", "q_min", "q_max", "share"):
        data.pop(k, None)
    if lines:
        # Lines win over a typed Q the same way Q wins over a band: the finer
        # reading is the one the coarser one is derived from.
        data["lines"] = lines
        data.update(quality_lines_summary(lines))
    q = clean_material_q(data.get("q"))
    data["q"] = q
    raw_band = quality_band(q) if q is not None else data.get("band")
    try:
        band = max(1, min(8, int(raw_band)))
    except (TypeError, ValueError):
        band = None                                 # unknown until scanned
    data["band"] = band
    data["quality"] = quality_for_band(band)        # always derived from band
    data["ore"] = (data.get("ore") or "Unknown")
    return data


def _normalize_wildlife(data: dict) -> dict:
    data = dict(data)
    data["species"] = (data.get("species") or "Unknown")
    return data


def _normalize_harvestable(data: dict) -> dict:
    data = dict(data)
    data["name"] = (data.get("name") or "Unknown")
    return data


# Per-category behavior. Adding a category is one entry here plus a capture
# endpoint — no new dataclass/store/search/summary code.
OBSERVATION_CATEGORIES = {
    "resource": {
        "file": "resource_nodes.json",
        "type_field": "ore",
        "search_fields": ("ore",),
        "normalize": _normalize_resource,
        "display_name": lambda d: f"{d.get('ore')} (B{d.get('band') if d.get('band') is not None else '?'})",
    },
    "wildlife": {
        "file": "wildlife.json",
        "type_field": "species",
        "search_fields": ("species",),
        "normalize": _normalize_wildlife,
        "display_name": lambda d: d.get("species") or "Wildlife",
    },
    "harvestable": {
        "file": "harvestables.json",   # no legacy file; kept for symmetry
        "type_field": "name",
        "search_fields": ("name",),
        "normalize": _normalize_harvestable,
        "display_name": lambda d: d.get("name") or "Harvestable",
    },
}


def observation_from_position(
    nav: NavData,
    pos_m,
    t_unix: float,
    category: str,
    data: dict,
    obs_id: int,
    biome: str | None = None,
    note: str | None = None,
    owner_id: int | None = None,
    owner_handle: str | None = None,
    observed_at: str | None = None,
    shard_id: str | None = None,
    system_hint: str | None = None,
    game_build: str | None = None,
) -> Observation:
    if category not in OBSERVATION_CATEGORIES:
        raise ValueError(f"unknown observation category: {category}")
    data = OBSERVATION_CATEGORIES[category]["normalize"](data)
    system, cname, local, gm, lat, lon, height = _frame_at(nav, pos_m, t_unix, system_hint)
    obs = Observation(
        id=obs_id,
        category=category,
        system=system,
        container_name=cname,
        local_km=local,
        global_m=gm,
        latitude=lat,
        longitude=lon,
        height_m=height,
        biome=biome,
        note=note,
        owner_id=owner_id,
        owner_handle=owner_handle,
        observed_at=observed_at or datetime.now(timezone.utc).isoformat(),
        data=data,
        shard_id=shard_id,
        game_build=game_build,
    )
    obs.nearest_qt, obs.nearest_qt_dist_m = nearest_qt_marker(nav, obs, t_unix)
    return obs


def observation_to_dict(obs: Observation) -> dict:
    return {
        "id": obs.id,
        "category": obs.category,
        "system": obs.system,
        "container": obs.container_name,
        "local_km": list(obs.local_km) if obs.local_km else None,
        "global_m": list(obs.global_m) if obs.global_m else None,
        "latitude": obs.latitude,
        "longitude": obs.longitude,
        "height_m": obs.height_m,
        "biome": obs.biome,
        "note": obs.note,
        "owner_id": obs.owner_id,
        "owner_handle": obs.owner_handle,
        "observed_at": obs.observed_at,
        "shard_id": obs.shard_id,
        "game_build": obs.game_build,
        "data": obs.data,
    }


# Category fields that pre-generalization records stored at the top level
# instead of under "data" (resource nodes had ore/band/quality flat).
_LEGACY_FLAT_FIELDS = ("ore", "band", "quality", "species")


def observation_from_dict(d: dict, category: str | None = None) -> Observation:
    category = d.get("category") or category
    if category not in OBSERVATION_CATEGORIES:
        raise ValueError(f"unknown observation category: {category!r}")
    # Back-compat: if there's no "data" sub-dict, recover the category fields
    # from the legacy flat layout so old resource_nodes.json isn't reset to
    # Unknown/B1/Lowest on load.
    raw = d.get("data")
    if raw is None:
        raw = {k: d[k] for k in _LEGACY_FLAT_FIELDS if k in d}
    return Observation(
        id=int(d["id"]),
        category=category,
        system=d.get("system") or "Unknown",
        container_name=d.get("container"),
        local_km=tuple(d["local_km"]) if d.get("local_km") else None,
        global_m=tuple(d["global_m"]) if d.get("global_m") else None,
        latitude=d.get("latitude"),
        longitude=d.get("longitude"),
        height_m=d.get("height_m"),
        biome=d.get("biome"),
        note=d.get("note"),
        owner_id=d.get("owner_id"),
        owner_handle=d.get("owner_handle"),
        observed_at=d.get("observed_at") or "",
        shard_id=d.get("shard_id"),
        game_build=d.get("game_build"),
        data=OBSERVATION_CATEGORIES[category]["normalize"](raw),
    )


def merge_observations(nav: NavData, dicts: list[dict], category: str | None = None) -> None:
    for d in dicts:
        try:
            obs = observation_from_dict(d, category)
        except (KeyError, ValueError, TypeError) as exc:
            # One malformed/unknown-category record must not abort startup.
            print(f"[sc-nav] skipping bad observation record: {exc}")
            continue
        nav.observations[obs.id] = obs


def surface_distance_m(lat1, lon1, lat2, lon2, radius_m) -> float:
    """Great-circle distance only (drops the bearing) — used for breadcrumb
    move-distance gating."""
    return great_circle(lat1, lon1, lat2, lon2, radius_m)[0]


# ---------------------------------------------------------------------------
# Nearest QT (quantum-travel) marker
# ---------------------------------------------------------------------------


def index_qt_markers(nav: NavData) -> None:
    """Build the lookup of QT-marker POIs used by nearest_qt_marker. Private POIs
    are excluded: a QT marker is shared navigation infrastructure, and a private
    one would otherwise leak its name/location via every entity's nearest_qt."""
    nav.qt_markers = [p for p in nav.pois.values()
                      if p.qt_marker and not getattr(p, "private", False)
                      and poi_active(p)]
    nav.qt_by_container = {}
    for p in nav.qt_markers:
        nav.qt_by_container.setdefault((p.system, p.container_name), []).append(p)


def nearest_qt_marker(nav: NavData, target, t_ref: float):
    """(name, distance_m) of the nearest jumpable QT-marker POI to `target`
    (a Poi or Observation). A target that is itself a QT marker returns its own
    name at distance 0. Prefers a marker on the same body (rotation-invariant
    local distance); falls back to the nearest QT marker elsewhere in the same
    system. Returns (None, None) if there's no QT marker in the system."""
    if getattr(target, "qt_marker", False):
        return target.name, 0.0
    system = target.system
    # Same-body candidates: compare in the body-local frame (km, time-invariant).
    if target.container_name is not None and target.local_km is not None:
        best, best_d = None, math.inf
        for p in nav.qt_by_container.get((system, target.container_name), []):
            if p is target or p.local_km is None:
                continue
            d = dist3(target.local_km, p.local_km)
            if d < best_d:
                best, best_d = p, d
        if best is not None:
            return best.name, best_d * 1000.0       # km -> meters
    # Fallback: nearest QT marker anywhere in the same system (global meters).
    # Body centers are static in the dataset, so this is rotation-insensitive.
    tg = entity_global_m(nav, target, t_ref)
    if tg is None:
        return None, None
    best, best_d = None, math.inf
    for p in nav.qt_markers:
        if p.system != system or p is target:
            continue
        pg = entity_global_m(nav, p, t_ref)
        if pg is None:
            continue
        d = dist3(tg, pg)
        if d < best_d:
            best, best_d = p, d
    return (best.name, best_d) if best else (None, None)


def assign_qt_markers(nav: NavData, t_ref: float | None = None) -> None:
    """(Re)build the QT index and assign every POI/observation its nearest
    QT-marker name + distance. Run after load and after a dataset refresh.
    Scales with TOTAL entities (~33 ms at today's 2.1k POIs, ~280 ms with 10k
    observations) and single-marker events run under hub.lock on the event
    loop — those use qt_marker_added / qt_marker_removed instead; this full
    rebuild stays for feed loads and admin override sweeps."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    index_qt_markers(nav)
    for p in nav.pois.values():
        p.nearest_qt, p.nearest_qt_dist_m = nearest_qt_marker(nav, p, t_ref)
    for o in nav.observations.values():
        o.nearest_qt, o.nearest_qt_dist_m = nearest_qt_marker(nav, o, t_ref)


def _has_tier1_marker(nav: NavData, e, exclude=None) -> bool:
    """Whether `e` has any same-body QT-marker candidate (excluding `exclude`)
    — if one exists, e's assignment is (or will be) the same-body tier, which
    beats ANY off-body marker regardless of distance (nearest_qt_marker's
    preference order)."""
    if e.container_name is None or e.local_km is None:
        return False
    for p in nav.qt_by_container.get((e.system, e.container_name), ()):
        if p is e or p is exclude or p.local_km is None:
            continue
        return True
    return False


def qt_marker_added(nav: NavData, m, t_ref: float | None = None) -> None:
    """Fold ONE newly-jumpable marker into the index + nearest assignments —
    a new marker can only IMPROVE an assignment, so this is a single
    compare-per-entity pass (~0.7 ms) instead of the full O(entities ×
    markers) rebuild. Tier rule preserved: a same-body marker beats any
    off-body one outright; distances compare only within a tier."""
    if (not getattr(m, "qt_marker", False) or getattr(m, "private", False)
            or not poi_active(m)):
        return
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    if not any(p is m for p in nav.qt_markers):
        nav.qt_markers.append(m)
        nav.qt_by_container.setdefault((m.system, m.container_name), []).append(m)
    m.nearest_qt, m.nearest_qt_dist_m = m.name, 0.0
    mg = entity_global_m(nav, m, t_ref)
    for bucket in (nav.pois.values(), nav.observations.values()):
        for e in list(bucket):
            if e is m or e.system != m.system or getattr(e, "qt_marker", False):
                continue
            tier1 = (m.container_name is not None
                     and e.container_name == m.container_name
                     and e.local_km is not None and m.local_km is not None)
            if tier1:
                d = dist3(e.local_km, m.local_km) * 1000.0
                if (not _has_tier1_marker(nav, e, exclude=m)
                        or e.nearest_qt_dist_m is None
                        or d < e.nearest_qt_dist_m):
                    e.nearest_qt, e.nearest_qt_dist_m = m.name, d
            else:
                # Fallback tier: can never beat a same-body assignment.
                if _has_tier1_marker(nav, e, exclude=m) or mg is None:
                    continue
                eg = entity_global_m(nav, e, t_ref)
                if eg is None:
                    continue
                d = dist3(eg, mg)
                if e.nearest_qt_dist_m is None or d < e.nearest_qt_dist_m:
                    e.nearest_qt, e.nearest_qt_dist_m = m.name, d


def qt_marker_removed(nav: NavData, name: str,
                      t_ref: float | None = None) -> None:
    """A marker stopped being jumpable (deleted, went private, flagged bad):
    rebuild the small index, then re-resolve ONLY the entities that pointed at
    it (~1 ms for the worst real marker's 48 dependents). Call AFTER the
    disqualifying mutation so index_qt_markers excludes it."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    index_qt_markers(nav)
    for bucket in (nav.pois.values(), nav.observations.values()):
        for e in list(bucket):
            if e.nearest_qt == name:
                e.nearest_qt, e.nearest_qt_dist_m = nearest_qt_marker(nav, e, t_ref)


def search_pois(
    nav: NavData,
    query: str = "",
    system: str | None = None,
    container: str | None = None,
    poi_type: str | None = None,
    owner_id: int | None = None,
    limit: int = 25,
    viewer_owner_ids=frozenset(),
) -> list[dict]:
    q = query.strip().lower()
    results = []
    for p in nav.pois.values():
        if not poi_active(p):           # admin-flagged bad → hidden from search
            continue
        if not poi_visible_to(p, viewer_owner_ids):
            continue
        if system and p.system != system:
            continue
        if container and (p.container_name or "Space") != container:
            continue
        if poi_type and p.type != poi_type:
            continue
        if owner_id is not None and p.owner_id != owner_id:
            continue
        name = p.name.lower()
        if q and q not in name:
            continue
        rank = 0 if name.startswith(q) else 1
        results.append((rank, len(name), _poi_base(p)))
    results.sort(key=lambda r: (r[0], r[1], r[2]["name"]))
    return [r[2] for r in results[:limit]]


def search_observations(
    nav: NavData,
    query: str = "",
    category: str | None = None,
    system: str | None = None,
    container: str | None = None,
    type_value: str | None = None,
    owner_id: int | None = None,
    limit: int = 50,
) -> list[dict]:
    q = query.strip().lower()
    results = []
    for obs in nav.observations.values():
        if category and obs.category != category:
            continue
        if system and obs.system != system:
            continue
        if container and (obs.container_name or "Space") != container:
            continue
        cat = OBSERVATION_CATEGORIES[obs.category]
        if type_value and obs.data.get(cat["type_field"]) != type_value:
            continue
        if owner_id is not None and obs.owner_id != owner_id:
            continue
        if q and not any(q in str(obs.data.get(f, "")).lower() for f in cat["search_fields"]):
            continue
        results.append(_observation_base(obs))
    # newest sightings first
    results.sort(key=lambda r: r["observed_at"], reverse=True)
    return results[:limit]


# ---------------------------------------------------------------------------
# Resource-node statistics (spatial ore composition over a body)
# ---------------------------------------------------------------------------
#
# Ore nodes respawn in different exact spots, but type composition is believed
# to cluster by area. We bin sightings into an equal-area grid on the body and
# estimate, per area, the probability of each ore — many ores coexist, so the
# output is always a *composition*, never a single label.
#
# Sparsity is handled two ways so a solo logger gets useful answers early:
#   * Shrinkage: each area's composition is pulled toward the body-wide base
#     rate by a Dirichlet prior, so one node never reads as "100% X".
#   * Neighborhood blend: the "what's around me" forecast pools the player's
#     own cell with its ring-1 neighbors (distance-weighted).
# Both are presence-only estimates: an empty area means "not yet logged", not
# "nothing spawns" — coverage normalization is a later phase.

# Equal-area grid cell size (meters, target edge near the equator). Cells are
# uniform in longitude and in sin(latitude) — the Lambert cylindrical
# equal-area trick — so every cell covers the same area regardless of latitude.
RESOURCE_CELL_M = 2000.0
# Dirichlet/Laplace prior strength (pseudo-counts) pulling a sparse area toward
# the body base rate. Roughly the sample size at which local data and the prior
# carry equal weight.
RESOURCE_PRIOR_STRENGTH = 6.0
# Forecast neighborhood weights by Chebyshev ring distance (own cell vs ring-1).
_FORECAST_RING_WEIGHT = {0: 1.0, 1: 0.5}


def grid_dims(radius_m: float, cell_m: float = RESOURCE_CELL_M) -> tuple[int, int]:
    """(n_lon, n_lat) cell counts for a body of the given radius. lon spans the
    full circumference (2 pi R); lat spans pole-to-pole as sin(lat) over 2 R."""
    n_lon = max(1, round(2 * math.pi * radius_m / cell_m))
    n_lat = max(1, round(2 * radius_m / cell_m))
    return n_lon, n_lat


def grid_cell(lat: float, lon: float, radius_m: float, cell_m: float = RESOURCE_CELL_M):
    """(i_lon, i_lat) equal-area cell index for a lat/lon on a body."""
    n_lon, n_lat = grid_dims(radius_m, cell_m)
    u = ((lon + 180.0) % 360.0) / 360.0
    v = (math.sin(RAD(lat)) + 1.0) / 2.0
    i_lon = min(n_lon - 1, int(u * n_lon))
    i_lat = min(n_lat - 1, max(0, int(v * n_lat)))
    return i_lon, i_lat


def grid_cell_center(i_lon: int, i_lat: int, radius_m: float, cell_m: float = RESOURCE_CELL_M):
    """(lat, lon) of the center of an equal-area cell — used to draw the map
    heatmap and to measure neighbor distance."""
    n_lon, n_lat = grid_dims(radius_m, cell_m)
    lon = (i_lon + 0.5) / n_lon * 360.0 - 180.0
    sin_lat = max(-1.0, min(1.0, 2.0 * (i_lat + 0.5) / n_lat - 1.0))
    return DEG(math.asin(sin_lat)), lon


# The forecast / element-finder / heatmap stats are category-agnostic: they bin
# sightings into the equal-area grid and rank by a type field. Resources rank by
# "ore", harvestables by "name". Each function takes `category` and reads that
# category's type field, so harvestables reuse the exact same math (kept on its
# own data — ore and harvestable compositions are never pooled).
def _type_of(o: Observation, field: str) -> str:
    return o.data.get(field) or "Unknown"


def _category_field(category: str) -> str:
    return OBSERVATION_CATEGORIES[category]["type_field"]


def _obs_on_body(nav: NavData, system: str, body: str,
                 category: str = "resource") -> list[Observation]:
    # The scope index already buckets by (system, container) + category, so a
    # body's sightings are an O(1) lookup — this used to scan every
    # observation the org ever recorded, ×4 per on-body position sample
    # (resource_forecast twice, each hitting this + body_base_rate).
    _, obs_idx = scope_index(nav)
    return [
        o for o in obs_idx.get((system, body), {}).get(category, [])
        if o.latitude is not None and o.longitude is not None
    ]


def _wilson_lower_bound(successes: float, n: float, z: float = 1.96) -> float:
    """Lower bound of the Wilson score interval for a proportion — high only
    when the observed ratio is high AND backed by enough samples. Used to rank
    hotspots so a lucky 3/3 doesn't outrank a solid 8/10."""
    if n <= 0:
        return 0.0
    phat = successes / n
    z2 = z * z
    centre = phat + z2 / (2 * n)
    margin = z * math.sqrt((phat * (1 - phat) + z2 / (4 * n)) / n)
    return max(0.0, (centre - margin) / (1 + z2 / n))


def _wilson_upper_bound(successes: float, n: float, z: float = 1.96) -> float:
    """Upper end of the same interval `_wilson_lower_bound` gives the lower end
    of. It exists for one case the lower bound cannot serve: evidence of
    ABSENCE. Nought ore in sixty marks has no lower bound to converge \u2014 but its
    upper bound says "under 6% of this ground holds anything", which is a
    settled answer, and a thoroughly-surveyed barren zone has to be able to say
    so (survey_health)."""
    if n <= 0:
        return 1.0
    phat = successes / n
    z2 = z * z
    centre = phat + z2 / (2 * n)
    margin = z * math.sqrt((phat * (1 - phat) + z2 / (4 * n)) / n)
    return min(1.0, (centre + margin) / (1 + z2 / n))


def _shrunk_composition(counts: dict, total: float, prior: dict, alpha: float) -> dict:
    """P(ore) for a (possibly fractional) count dict, pulled toward `prior` by
    `alpha` pseudo-counts. With no local data this returns `prior`."""
    denom = total + alpha
    if denom <= 0:
        return dict(prior)
    return {
        ore: (counts.get(ore, 0.0) + alpha * prior.get(ore, 0.0)) / denom
        for ore in (set(counts) | set(prior))
    }


def body_base_rate(nav: NavData, system: str, body: str,
                   category: str = "resource") -> tuple[dict, int]:
    """(composition, n) of every sighting of `category` on the body — the prior
    that each area shrinks toward."""
    field = _category_field(category)
    counts: dict[str, int] = {}
    for o in _obs_on_body(nav, system, body, category):
        counts[_type_of(o, field)] = counts.get(_type_of(o, field), 0) + 1
    n = sum(counts.values())
    if n == 0:
        return {}, 0
    return {ore: c / n for ore, c in counts.items()}, n


def _ranked(comp: dict, counts: dict) -> list[dict]:
    rows = [
        {"ore": ore, "p": p, "n": int(counts.get(ore, 0))}
        for ore, p in comp.items()
    ]
    rows.sort(key=lambda r: (-r["p"], r["ore"]))
    return rows


def forecast_zone_at(zones, system: str, body: str, lat, lon,
                     body_radius_m: float, height_m=None) -> dict | None:
    """The named surface area (#37.1) a fix is standing in, or None.

    Overlapping zones both own a point by design (surface_zone_contains takes
    no side), but a forecast needs ONE prior, so the SMALLEST containing circle
    wins: it is the most specific claim anyone has made about this ground.
    Archived zones are skipped — the org stopped vouching for them."""
    hits = [
        z for z in zones
        if z.get("body") == body
        and (z.get("system") or system) == system
        and not z.get("closed")
        and surface_zone_contains(z, lat, lon, body_radius_m, height_m)
    ]
    if not hits:
        return None
    return min(hits, key=lambda z: float(z.get("radius_m") or 0) or math.inf)


def zone_biomes(nav: NavData, system: str, body: str, radius_m: float,
                zone: dict | None) -> dict | None:
    """Biomes the org has logged inside the named area the fix stands in, most
    chosen first: {"zone", "ranked": [{"biome", "n"}], "n"}. None outside an
    area or before any sighting in it carries a biome.

    Feeds the capture forms' biome dropdowns — a body can list 20+ biomes and
    an area's surveyor keeps picking the same one or two. Unlike the forecasts
    this pools EVERY lane: a biome is a property of the ground, not of what was
    found on it, so a plant logged here says as much about it as an ore does.
    Scoped to the zone only (no body fallback): a body-wide favourite is just
    the biome most of the org happened to survey, which is no reason to assume
    it underfoot."""
    if zone is None:
        return None
    counts: dict[str, int] = {}
    for cat in OBSERVATION_CATEGORIES:
        for o in _obs_on_body(nav, system, body, cat):
            b = (o.biome or "").strip()
            if b and surface_zone_contains(zone, o.latitude, o.longitude,
                                           radius_m, o.height_m):
                counts[b] = counts.get(b, 0) + 1
    if not counts:
        return None
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    return {"zone": zone.get("name") or "this area",
            "ranked": [{"biome": b, "n": n} for b, n in ranked],
            "n": sum(counts.values())}


def resource_forecast(
    nav: NavData, system: str, body: str, lat: float, lon: float,
    radius_m: float, cell_m: float = RESOURCE_CELL_M, category: str = "resource",
    zone: dict | None = None,
) -> dict | None:
    """Ranked type likelihoods (ore for resources, name for harvestables) for the
    player's neighborhood (own cell + ring-1, distance-weighted), shrunk toward
    a base rate. None until the body has at least one sighting of the category.

    **The prior is the smallest thing the org has actually named.** Standing in
    a survey area, that area IS the prior; otherwise it is the whole body. The
    body-wide prior is what made two areas on opposite sides of one moon read
    the same: at RESOURCE_PRIOR_STRENGTH pseudo-marks against a handful of real
    local ones, the far side's ore mix outvoted the ground underfoot (2026-09-20
    report — 5 Quantanium marks 180° away ranked ABOVE the 2 Hadanite marks at
    the player's feet). Scoping the prior also makes the forecast agree with the
    zone's own detail card, which only ever counted its own members.

    Local evidence deliberately stays UNSCOPED — a node 3 km away is relevant
    whether or not an org-drawn circle happens to include it. The zone decides
    what to assume, not what was seen.

    One pass serves all three tallies (body / zone / local ring); it used to
    take two, since body_base_rate walked the same list."""
    field = _category_field(category)
    n_lon, _ = grid_dims(radius_m, cell_m)
    pi, pj = grid_cell(lat, lon, radius_m, cell_m)
    body_counts: dict[str, int] = {}
    zone_counts: dict[str, int] = {}
    weighted: dict[str, float] = {}
    counts: dict[str, int] = {}
    total_w = 0.0
    n_local = 0
    for o in _obs_on_body(nav, system, body, category):
        ore = _type_of(o, field)
        body_counts[ore] = body_counts.get(ore, 0) + 1
        if zone is not None and surface_zone_contains(
                zone, o.latitude, o.longitude, radius_m, o.height_m):
            zone_counts[ore] = zone_counts.get(ore, 0) + 1
        oi, oj = grid_cell(o.latitude, o.longitude, radius_m, cell_m)
        ring = max(min((oi - pi) % n_lon, (pi - oi) % n_lon), abs(oj - pj))
        w = _FORECAST_RING_WEIGHT.get(ring)
        if w is None:
            continue
        weighted[ore] = weighted.get(ore, 0.0) + w
        counts[ore] = counts.get(ore, 0) + 1
        total_w += w
        n_local += 1
    n_body = sum(body_counts.values())
    if n_body == 0:
        return None
    n_zone = sum(zone_counts.values())
    # An EMPTY area falls back to the body: a zone claimed five minutes ago has
    # nothing to say yet, and "no prior at all" would leave the first mark
    # asserting 100% of the ground on its own.
    if n_zone:
        prior_counts, prior_n = zone_counts, n_zone
        scope = {"kind": "zone", "name": zone.get("name") or "this area", "n": n_zone}
    else:
        prior_counts, prior_n = body_counts, n_body
        scope = {"kind": "body", "name": body, "n": n_body}
    base = {ore: c / prior_n for ore, c in prior_counts.items()}
    comp = _shrunk_composition(weighted, total_w, base, RESOURCE_PRIOR_STRENGTH)
    return {
        "ranked": _ranked(comp, counts),
        "n_local": n_local,
        "n_body": n_body,          # unchanged meaning: sightings on this body
        "scope": scope,            # what the prior was actually built from
        "cell_m": cell_m,
    }


def resource_cells(
    nav: NavData, system: str, body: str, radius_m: float,
    cell_m: float = RESOURCE_CELL_M, category: str = "resource",
) -> list[dict]:
    """Per-cell shrunk type composition for every cell with at least one sighting
    of `category` (the only cells we can speak to) — drives the map heatmap."""
    field = _category_field(category)
    base, base_n = body_base_rate(nav, system, body, category)
    if base_n == 0:
        return []
    cells: dict[tuple[int, int], dict] = {}
    for o in _obs_on_body(nav, system, body, category):
        key = grid_cell(o.latitude, o.longitude, radius_m, cell_m)
        c = cells.setdefault(key, {})
        c[_type_of(o, field)] = c.get(_type_of(o, field), 0) + 1
    out = []
    for (i, j), counts in cells.items():
        n = sum(counts.values())
        comp = _shrunk_composition(counts, n, base, RESOURCE_PRIOR_STRENGTH)
        clat, clon = grid_cell_center(i, j, radius_m, cell_m)
        out.append({
            "lat": clat, "lon": clon, "n": n,
            # "top" = the ore actually logged most here (raw plurality), so a
            # sparse cell shows what *you found* rather than collapsing to the
            # body's dominant ore under the prior. "comp" stays the shrunk
            # probability used for the specific-ore heatmap and the forecast.
            "top": max(counts, key=counts.get),
            "comp": comp,
        })
    return out


def resource_ore_names(nav: NavData, category: str = "resource") -> list[str]:
    """Sorted type names that appear in sightings of `category` (ore for
    resources, name for harvestables) — populates the element-finder picker."""
    field = _category_field(category)
    return sorted({_type_of(o, field) for o in nav.observations.values()
                   if o.category == category})


def resource_value_tiers(sell_prices: dict) -> dict:
    """Relative-value tier per material name from its aUEC/SCU sell reference:
    {name: {"sell", "tier" high|medium|low}}. Tiers are terciles of the *rank*
    within the given population (tier ores against ores, harvestables against
    harvestables — different price regimes), so buckets self-adjust when a
    patch rebalances the economy and price outliers can't squash the scale.
    Names without a positive numeric price are omitted — no signal, no badge
    (an absent chip must mean "unpriced", never "worthless")."""
    priced = {n: float(p) for n, p in sell_prices.items()
              if isinstance(p, (int, float)) and p > 0}
    if not priced:
        return {}
    ranked = sorted(priced.values())
    n = len(ranked)
    lo_cut = ranked[(n + 2) // 3 - 1]      # top of the bottom third
    hi_cut = ranked[n - (n + 2) // 3]      # bottom of the top third
    return {
        name: {"sell": round(sell),
               "tier": ("medium" if lo_cut == hi_cut   # flat spread — no contrast
                        else "high" if sell >= hi_cut
                        else "low" if sell <= lo_cut
                        else "medium")}
        for name, sell in priced.items()
    }


# Body hierarchy is encoded in InternalName, not Type (the dataset types moons
# as "Planet"): a planet is "<System><number>" (e.g. Stanton2 = Crusader) and a
# moon appends a letter ("Stanton2b" = Daymar, moon of Crusader).
_MOON_RE = re.compile(r"^(.+?\d+)[a-z]+$")


def parent_planet(nav: NavData, moon: Container) -> Container | None:
    """The planet a moon orbits, from its InternalName (Stanton2b -> Stanton2),
    or None if the body isn't a moon."""
    m = _MOON_RE.match(moon.internal_name or "")
    if not m:
        return None
    parent_internal = m.group(1)
    return next(
        (c for c in nav.containers.values()
         if c.system == moon.system and c.internal_name == parent_internal and c is not moon),
        None,
    )


def _planets_in_system(nav: NavData, system: str) -> list[Container]:
    """Top-level planets (QT-reachable directly): bodies whose InternalName ends
    in a digit — moons end in a letter — excluding stars."""
    return [
        c for c in nav.containers.values()
        if c.system == system and c.body_radius > 0 and c.type != "Star"
        and not _MOON_RE.match(c.internal_name or "")
        and re.search(r"\d$", c.internal_name or "")
    ]


def nearest_planet(nav: NavData, system: str, pos) -> Container | None:
    planets = _planets_in_system(nav, system)
    return min(planets, key=lambda p: dist3(pos, p.pos)) if planets else None


def system_at(nav: NavData, pos) -> str | None:
    """The system a raw position is in: the container detected at it, else the
    nearest container's system (deep space between bodies)."""
    c = detect_container(nav, pos)
    if c is not None:
        return c.system
    # Deep space: the nearest-container guess is unreliable near the origin
    # because per-system frames overlap there (Pyro/Nyx bodies sit at their
    # own (0,0,0)). The Aaron Halo is a known Stanton landmark ~20 Gm out, so
    # a fix inside its ring is unambiguously Stanton — resolve it directly
    # rather than letting a coincidentally-close Pyro/Nyx body win (#31).
    # The Glaciem Ring is the same landmark for Nyx at 15 Gm (#35); its
    # envelope is kept razor-thin because — unlike 20 Gm — ordinary Stanton
    # and Pyro traffic does cross 15 Gm (callers with a fresh sticky system
    # resolve that collision; see app._halo_fix_system).
    if halo_contains(pos):
        return HALO_SYSTEM
    if glaciem_contains(pos):
        return GLACIEM_SYSTEM
    # The Keeger Belt (#36) at 48 Gm: only Pyro's outer traffic plausibly
    # crosses it (Stanton's outermost body orbits 28.9 Gm — a nearest-container
    # guess naming Stanton out here is physically absurd, and that's exactly
    # what it does). Fresh-sticky callers still override (see
    # app._halo_fix_system); this rung fixes the hint-less case — e.g. a
    # watcher booted while already parked at the rocks.
    if keeger_contains(pos):
        return GLACIEM_SYSTEM
    best, best_d = None, math.inf
    for cont in nav.containers.values():
        d = dist3(pos, cont.pos)
        if d < best_d:
            best, best_d = cont, d
    return best.system if best is not None else (nav.systems[0] if nav.systems else None)


def position_start(nav: NavData, pos) -> Poi:
    """A synthetic space-POI standing in for the player's live position, so the
    route planner can seed the first leg from where they actually are (the
    show_location feed) — travel_cost only needs a `src` with a system + a
    resolvable global position."""
    return Poi(
        id=-1, name="your location", system=system_at(nav, pos), container_name=None,
        type="", local_km=None, global_m=(pos[0], pos[1], pos[2]),
        latitude=None, longitude=None, height_m=None, qt_marker=False,
    )


# ---------------------------------------------------------------------------
# Travel cost — the reusable QT-distance primitive for the route planner.
#
# This generalizes the per-hotspot travel proxy in resource_hotspots into a
# cost between any two stops. The intra-system rule is identical to the one
# proven there: jump to the destination's nearest QT marker, and if the
# destination is a moon you aren't already neighboring, hop to its parent
# planet first (player -> planet -> moon).
# ---------------------------------------------------------------------------

# Currently-functioning jump-gate network (in-game): Stanton, Pyro and Nyx are
# each directly linked to the other two (Stanton<->Nyx is a direct lane, NOT a
# route through Pyro). The Terra/Magnus jump points present in the dataset are
# NOT functioning gates, so they are deliberately excluded here.
GATE_LINKS: dict[str, list[str]] = {
    "Stanton": ["Pyro", "Nyx"],
    "Pyro": ["Stanton", "Nyx"],
    "Nyx": ["Pyro", "Stanton"],
}

# Gate on a system's side, toward a neighbor: (from_system, to_system) -> the
# names it goes by, best first. Resolved by NAME (build_gate_registry), never by
# id — catalog ids shift between imports. The Stanton/Nyx jump points are
# container-synthesized POIs and always load; Pyro carries no jump-point
# container at all, so its side comes from the wiki catalog's gateway stations
# (same spot as the jump point, within a few km), read whether or not the org
# imported wiki POIs. A side that still won't resolve falls back to the
# system's star (see _gate_poi) — never to "free".
GATE_NAMES: dict[tuple[str, str], tuple[str, ...]] = {
    ("Stanton", "Pyro"): ("Jumppoint Pyro", "Jump Point to Pyro", "Pyro Gateway"),
    ("Pyro", "Stanton"): ("Stanton Gateway",),
    ("Pyro", "Nyx"): ("Nyx Gateway",),
    ("Nyx", "Pyro"): ("Jumppoint_Nyx_Pyro", "Pyro Gateway", "Gateway Station Pyro"),
    # Stanton has no jump-point container toward Nyx — wiki gateway only. On
    # the Nyx side the container is (mis)named for Castra but sits within ~4 km
    # of the Stanton Gateway; it's the same gate.
    ("Stanton", "Nyx"): ("Nyx Gateway",),
    ("Nyx", "Stanton"): ("Stanton Gateway", "Nyx - Castra Jump Point"),
}

# Time to go through a gate once you've arrived at it: request the jump, line
# up with the aperture, the tunnel itself, and clearing the exit point before
# the next quantum jump. An ESTIMATE pending an in-game timing — it is TIME,
# kept apart from distance (leg `gate_s`), so it never feeds fuel or range.
# The cargo solver, which orders stops by distance, prices it as the distance
# a QT drive covers in that time (_leg_cost_m). It used to be a 1 Gm
# "distance" (~6 s of flight), and with the Pyro side of the gate costed at
# zero a Pyro→Stanton→Pyro round trip undercut any Pyro→Pyro hop: 129 of 200
# random 3×3 Stanton→Pyro cargo bundles crossed the gate more than once.
GATE_TRAVERSAL_S = 300.0


def _nearest_qt_poi(nav: NavData, target, t_ref: float):
    """The nearest jumpable QT-marker Poi to `target` (or `target` itself if it
    is one). Same selection rule as nearest_qt_marker — prefer a marker on the
    same body (rotation-invariant local distance), else nearest in-system — but
    returns the Poi so callers can resolve its position."""
    if getattr(target, "qt_marker", False):
        return target
    system = target.system
    if target.container_name is not None and target.local_km is not None:
        best, best_d = None, math.inf
        for p in nav.qt_by_container.get((system, target.container_name), []):
            if p is target or p.local_km is None:
                continue
            d = dist3(target.local_km, p.local_km)
            if d < best_d:
                best, best_d = p, d
        if best is not None:
            return best
    tg = entity_global_m(nav, target, t_ref)
    if tg is None:
        return None
    best, best_d = None, math.inf
    for p in nav.qt_markers:
        if p.system != system or p is target:
            continue
        pg = entity_global_m(nav, p, t_ref)
        if pg is None:
            continue
        d = dist3(tg, pg)
        if d < best_d:
            best, best_d = p, d
    return best


def _intra_leg(nav: NavData, from_pos, dst, t_ref: float):
    """(distance_m, via, qt_marker_name) for an in-system hop from a global
    position to a destination Poi, applying the planet->moon two-hop rule."""
    cont = nav.container_of(dst)
    # A directly QT-able destination — a flagged QT marker, or any space POI
    # (stations and jump points float in the system frame) — is its own aim
    # point. Only a non-marker surface POI needs the nearest-marker substitute
    # (you can't quantum to a bare surface point; you jump to its marker first).
    if getattr(dst, "qt_marker", False) or cont is None:
        ref = entity_global_m(nav, dst, t_ref)
        marker_name = dst.name
    else:
        marker = _nearest_qt_poi(nav, dst, t_ref)
        ref = entity_global_m(nav, marker, t_ref) if marker is not None else cont.pos
        marker_name = marker.name if marker is not None else None
    if ref is None:
        return None, None, marker_name
    parent = parent_planet(nav, cont) if cont is not None else None
    in_local = parent is not None and nearest_planet(nav, dst.system, from_pos) is parent
    if parent is not None and not in_local:
        dist = dist3(from_pos, parent.pos) + dist3(parent.pos, ref)
        via = parent.name
    else:
        dist = dist3(from_pos, ref)
        via = None
    return dist, via, marker_name


def _resolve_gate(nav: NavData, system: str, names, locations=()) -> Poi | None:
    """The first of `names` found in `system`: loaded POIs first (any catalog),
    then the wiki records as a stand-in Poi kept OUT of nav.pois — a gate
    position is routing geometry, not a place the org chose to list."""
    for name in names:
        want = name.casefold()
        for p in nav.pois.values():
            if p.system == system and (p.name or "").casefold() == want:
                return p
        for rec in locations or ():
            if (rec.get("system") == system and (rec.get("name") or "").casefold() == want
                    and rec.get("global_m")):
                return Poi(id=-1, name=rec["name"], system=system, container_name=None,
                           type="Jump Gate", local_km=None, global_m=tuple(rec["global_m"]),
                           latitude=None, longitude=None, height_m=None,
                           qt_marker=True, source="wiki")
    return None


def build_gate_registry(nav: NavData, locations=()) -> dict:
    """Resolve every GATE_NAMES side into nav.gates (unresolved sides stay out
    and fall back per _gate_poi). Call after the catalogs are loaded."""
    nav.gates = {}
    for (a, b), names in GATE_NAMES.items():
        g = _resolve_gate(nav, a, names, locations)
        if g is not None:
            nav.gates[(a, b)] = g
    return nav.gates


def _gate_poi(nav: NavData, from_system: str, to_system: str):
    """(gate Poi, known) on `from_system`'s side toward `to_system`. Unknown =
    the system's star at the origin, which can only OVER-state the trip (it is
    never closer to both a stop and the far gate than the real gate is to
    neither) — the old approach-only floor made a missing side free, and the
    cargo solver bounced across the gate to exploit it."""
    key = (from_system, to_system)
    if key not in nav.gates:                 # nav built without the registry
        g = _resolve_gate(nav, from_system, GATE_NAMES.get(key, ()))
        if g is not None:
            nav.gates[key] = g
    g = nav.gates.get(key)
    if g is not None:
        return g, True
    return Poi(id=-1, name=f"{from_system} (gate position unknown)", system=from_system,
               container_name=None, type="Jump Gate", local_km=None,
               global_m=(0.0, 0.0, 0.0), latitude=None, longitude=None,
               height_m=None, qt_marker=True), False


# ---------------------------------------------------------------------------
# Snare-detour routing (#24 v2) — hazard geometry.
#
# Upgrades danger handling from endpoint matching to flight-path geometry: a
# danger warning becomes a *volume* (a sphere at a point warning's anchor, a
# capsule along a lane warning's two anchors), and a QT leg's real jump
# segments are tested against those volumes. A conflicting segment is either
# routed around with an inserted waypoint (`_detour_via`) or, when an endpoint
# we must visit sits inside a volume, flagged `blocked`. All pure geometry,
# zero dependencies — see docs/snare-detour-routing.md.
# ---------------------------------------------------------------------------

# Severity-scaled hazard radius. Base is an org setting (hazard_radius_km);
# these multipliers are fixed in code.
HAZARD_SEVERITY_SCALE = {"sighted": 0.5, "active": 1.0, "deadly": 1.5}
DEFAULT_HAZARD_RADIUS_M = 5_000_000.0    # 5,000 km — a berth wide enough to
                                         # cover anchor imprecision + roaming
                                         # pirates; trivial at Gm leg scales.
_DETOUR_BUDGET = 1.5                      # give up past +50% distance -> blocked


def _seg_point_dist(p0, p1, c) -> float:
    """Minimum distance from segment p0->p1 to point c (clamped projection)."""
    dx, dy, dz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
    L2 = dx * dx + dy * dy + dz * dz
    if L2 == 0.0:
        return dist3(p0, c)
    t = ((c[0] - p0[0]) * dx + (c[1] - p0[1]) * dy + (c[2] - p0[2]) * dz) / L2
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    proj = (p0[0] + t * dx, p0[1] + t * dy, p0[2] + t * dz)
    return dist3(proj, c)


def _seg_seg_dist(p0, p1, q0, q1) -> float:
    """Minimum distance between segments p0->p1 and q0->q1 (Ericson's clamped
    closest-point-of-two-segments; handles parallel + degenerate cases)."""
    d1 = (p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2])
    d2 = (q1[0] - q0[0], q1[1] - q0[1], q1[2] - q0[2])
    r = (p0[0] - q0[0], p0[1] - q0[1], p0[2] - q0[2])
    a = d1[0] * d1[0] + d1[1] * d1[1] + d1[2] * d1[2]     # |d1|^2
    e = d2[0] * d2[0] + d2[1] * d2[1] + d2[2] * d2[2]     # |d2|^2
    f = d2[0] * r[0] + d2[1] * r[1] + d2[2] * r[2]
    EPS = 1e-9
    if a <= EPS and e <= EPS:                             # both are points
        return dist3(p0, q0)
    if a <= EPS:                                          # seg1 is a point
        s = 0.0
        t = min(1.0, max(0.0, f / e))
    else:
        c = d1[0] * r[0] + d1[1] * r[1] + d1[2] * r[2]
        if e <= EPS:                                      # seg2 is a point
            t = 0.0
            s = min(1.0, max(0.0, -c / a))
        else:
            b = d1[0] * d2[0] + d1[1] * d2[1] + d1[2] * d2[2]
            denom = a * e - b * b
            s = min(1.0, max(0.0, (b * f - c * e) / denom)) if denom > EPS else 0.0
            t = (b * s + f) / e
            if t < 0.0:
                t = 0.0
                s = min(1.0, max(0.0, -c / a))
            elif t > 1.0:
                t = 1.0
                s = min(1.0, max(0.0, (b - c) / a))
    c1 = (p0[0] + s * d1[0], p0[1] + s * d1[1], p0[2] + s * d1[2])
    c2 = (q0[0] + t * d2[0], q0[1] + t * d2[1], q0[2] + t * d2[2])
    return dist3(c1, c2)


def _point_in_volume(c, vol) -> bool:
    if vol["kind"] == "capsule" and vol.get("b") is not None:
        return _seg_point_dist(vol["a"], vol["b"], c) < vol["r"]
    return dist3(vol["a"], c) < vol["r"]


def segment_hits(p0, p1, volumes) -> list[dict]:
    """The volumes that segment p0->p1 enters (sphere: seg->point < r; capsule:
    seg->seg < r). Caller should pre-filter volumes to the segment's system."""
    hits = []
    for v in volumes:
        if v["kind"] == "capsule" and v.get("b") is not None:
            d = _seg_seg_dist(p0, p1, v["a"], v["b"])
        else:
            d = _seg_point_dist(p0, p1, v["a"])
        if d < v["r"]:
            hits.append(v)
    return hits


def hazard_volumes(nav: NavData, warnings, t_ref, *,
                   radius_m=DEFAULT_HAZARD_RADIUS_M, extra_point_ids=()) -> list[dict]:
    """Turn active danger warnings (#24) + a personal blacklist into hazard
    volumes for the detour engine. Each volume is {kind: 'sphere'|'capsule',
    a, b, r, warning_id, system}. A `point` warning with a resolvable anchor ->
    sphere; a `lane` warning with both anchors -> capsule; un-anchored warnings
    contribute nothing (same rule as trade_avoid_sets). `extra_point_ids`
    (blacklisted POI ids) become spheres with warning_id=None at base radius.
    Radius scales with severity for warnings, ×1.0 for the blacklist."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    vols = []
    for w in warnings or ():
        scale = HAZARD_SEVERITY_SCALE.get(w.get("severity"), 1.0)
        r = radius_m * scale
        a_id, b_id = w.get("anchor_a_poi"), w.get("anchor_b_poi")
        if w.get("kind") == "lane":
            if a_id is None or b_id is None or a_id == b_id:
                continue
            pa, pb = nav.pois.get(a_id), nav.pois.get(b_id)
            if pa is None or pb is None:
                continue
            ga, gb = poi_global_m(nav, pa, t_ref), poi_global_m(nav, pb, t_ref)
            if ga is None or gb is None:
                continue
            vols.append({"kind": "capsule", "a": ga, "b": gb, "r": r,
                         "warning_id": w.get("id"), "system": pa.system})
        else:
            if a_id is None:
                continue
            pa = nav.pois.get(a_id)
            if pa is None:
                continue
            ga = poi_global_m(nav, pa, t_ref)
            if ga is None:
                continue
            vols.append({"kind": "sphere", "a": ga, "b": None, "r": r,
                         "warning_id": w.get("id"), "system": pa.system})
    for pid in extra_point_ids or ():
        p = nav.pois.get(pid)
        if p is None:
            continue
        g = poi_global_m(nav, p, t_ref)
        if g is None:
            continue
        vols.append({"kind": "sphere", "a": g, "b": None, "r": radius_m,
                     "warning_id": None, "system": p.system})
    return vols


def system_path(from_system: str, to_system: str) -> list[str] | None:
    """Shortest chain of systems through the functioning gate network, inclusive
    of both ends (e.g. Stanton -> Nyx == [Stanton, Pyro, Nyx]). None if
    unconnected."""
    if from_system == to_system:
        return [from_system]
    seen = {from_system}
    queue: list[list[str]] = [[from_system]]
    while queue:
        path = queue.pop(0)
        for nxt in GATE_LINKS.get(path[-1], []):
            if nxt in seen:
                continue
            if nxt == to_system:
                return path + [nxt]
            seen.add(nxt)
            queue.append(path + [nxt])
    return None


def travel_cost(nav: NavData, src, dst, t_ref: float | None = None, *,
                avoid=None, memo=None) -> dict:
    """QT travel cost from `src` to `dst`, with optional snare-detour handling.

    With `avoid=None` (the default) this is the pure straight-line QT cost — the
    behavior and returned dict are byte-for-byte identical to the legacy model,
    so every existing caller is unaffected. With `avoid` = a list of hazard
    volumes (see hazard_volumes), the leg's real jump segments are tested and,
    on conflict, a detour waypoint is synthesized (#24 v2); the returned dict
    then also carries `waypoints`/`detour_m`/`dodged`/`blocked` and `distance_m`
    includes the added detour distance. `memo` (an optional per-solve dict keyed
    by (src, dst)) caches results so the greedy inner loop re-costs each POI pair
    at most once."""
    # Consult the memo before any costing — the no-hazard path (avoid=None, the
    # common case) also benefits: the greedy solver re-costs the same POI pairs
    # across restarts/legs, so without this every pair was recomputed from
    # scratch (~50x redundancy at production POI scale). t_ref is in the key so a
    # per-solve memo (constant t_ref) stays correct; hazard volumes are constant
    # per memo, so keying on (src, dst, t_ref) is sufficient.
    key = None
    if memo is not None:
        key = (getattr(src, "id", id(src)), getattr(dst, "id", id(dst)), t_ref)
        if key in memo:
            return memo[key]
    result = _base_travel_cost(nav, src, dst, t_ref)
    if avoid:
        _apply_detours(nav, src, dst, t_ref, avoid, result)
    if memo is not None:
        memo[key] = result
    return result


def _base_travel_cost(nav: NavData, src, dst, t_ref: float | None = None) -> dict:
    """QT travel cost from stop `src` to stop `dst` (both Poi). Returns a dict:

        distance_m    total QT distance flown for the leg (gates excluded)
        qt_marker     name of the marker to jump to on arrival (or None)
        via           parent planet for the moon two-hop rule (or None)
        cross_system  True if the leg crosses a jump gate
        via_gate      list of system names traversed, gate-first (or None)
        partial       True if a gate side's position was unknown and the
                      system's star stood in for it (an over-estimate)
        gate_s        time spent going through gates (0 in-system)

    Cross-system legs route through the functioning gate network (GATE_LINKS):
    src -> exit gate, then gate to gate across any transit system, then entry
    gate -> dst, using the same intra-system primitives one level up."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    from_pos = entity_global_m(nav, src, t_ref)
    if from_pos is None:
        return {"distance_m": None, "qt_marker": None, "via": None,
                "cross_system": False, "via_gate": None, "partial": True,
                "gate_s": 0.0}

    if src.system == dst.system:
        dist, via, marker = _intra_leg(nav, from_pos, dst, t_ref)
        return {"distance_m": dist, "qt_marker": marker, "via": via,
                "cross_system": False, "via_gate": None, "partial": dist is None,
                "gate_s": 0.0}

    path = system_path(src.system, dst.system)
    if path is None:                          # unconnected systems
        return {"distance_m": None, "qt_marker": None, "via": None,
                "cross_system": True, "via_gate": None, "partial": True,
                "gate_s": 0.0}

    # Fly to the exit gate, through each gate on the path (a transit system is
    # crossed gate-to-gate), then from the last entry gate to dst. Every hop is
    # the in-system primitive one level up; distance is what the QT drive
    # flies, the gates themselves are time (`gate_s`).
    total = 0.0
    partial = False
    pos = from_pos
    via = marker = None
    for i in range(len(path) - 1):
        out_gate, known = _gate_poi(nav, path[i], path[i + 1])
        partial |= not known
        d, _, _ = _intra_leg(nav, pos, out_gate, t_ref)
        total += d or 0.0
        in_gate, known = _gate_poi(nav, path[i + 1], path[i])
        partial |= not known
        pos = entity_global_m(nav, in_gate, t_ref)
    d, via, marker = _intra_leg(nav, pos, dst, t_ref)
    if d is None:
        return {"distance_m": None, "qt_marker": marker, "via": via,
                "cross_system": True, "via_gate": path, "partial": True,
                "gate_s": 0.0}
    total += d
    return {"distance_m": total, "qt_marker": marker, "via": via,
            "cross_system": True, "via_gate": path, "partial": partial,
            "gate_s": GATE_TRAVERSAL_S * (len(path) - 1)}


def _intra_segments(nav: NavData, from_pos, dst, system: str, t_ref: float) -> list[dict]:
    """The real QT jump segments of an in-system hop from a global position to
    `dst`, mirroring _intra_leg's geometry (planet->moon two-hop included) but
    returning the segment endpoints for hazard testing. Each = {a, b, system}."""
    cont = nav.container_of(dst)
    if getattr(dst, "qt_marker", False) or cont is None:
        ref = entity_global_m(nav, dst, t_ref)
    else:
        marker = _nearest_qt_poi(nav, dst, t_ref)
        ref = entity_global_m(nav, marker, t_ref) if marker is not None else cont.pos
    if ref is None:
        return []
    parent = parent_planet(nav, cont) if cont is not None else None
    in_local = parent is not None and nearest_planet(nav, dst.system, from_pos) is parent
    if parent is not None and not in_local:
        return [{"a": from_pos, "b": parent.pos, "system": system},
                {"a": parent.pos, "b": ref, "system": system}]
    return [{"a": from_pos, "b": ref, "system": system}]


def _leg_segments(nav: NavData, src, dst, t_ref: float) -> list[dict]:
    """Decompose a travel_cost leg into its testable QT jump segments (global
    endpoints tagged by system) for snare-detour hazard testing. Mirrors
    travel_cost's own decomposition; the gate tunnel itself is not testable
    space (a camped gate is a point warning caught by the approach segment's
    endpoint test)."""
    from_pos = entity_global_m(nav, src, t_ref)
    if from_pos is None:
        return []
    if src.system == dst.system:
        return _intra_segments(nav, from_pos, dst, src.system, t_ref)
    path = system_path(src.system, dst.system)
    if path is None:
        return []
    segs, pos = [], from_pos
    for i in range(len(path) - 1):
        out_gate, _ = _gate_poi(nav, path[i], path[i + 1])
        segs += _intra_segments(nav, pos, out_gate, path[i], t_ref)
        in_gate, _ = _gate_poi(nav, path[i + 1], path[i])
        pos = entity_global_m(nav, in_gate, t_ref)
    if pos is not None:
        segs += _intra_segments(nav, pos, dst, dst.system, t_ref)
    return segs


def _detour_via(nav: NavData, p0, p1, volumes, system: str, t_ref: float):
    """Cheapest single QT marker W in `system` whose two hops p0->W and W->p1
    both clear every volume. Returns (Poi|None, added_distance_m). Pruned by the
    ellipse bound d(p0,W)+d(W,p1) < _DETOUR_BUDGET·d(p0,p1) before the (more
    expensive) segment tests."""
    direct = dist3(p0, p1)
    budget = _DETOUR_BUDGET * direct
    best, best_total = None, math.inf
    for w in nav.qt_markers:
        if w.system != system:
            continue
        wp = entity_global_m(nav, w, t_ref)
        if wp is None:
            continue
        total = dist3(p0, wp) + dist3(wp, p1)
        if total >= budget or total >= best_total:
            continue
        # A segment ending inside a volume registers as a hit, so this also
        # rejects a candidate marker that itself sits in the hazard.
        if segment_hits(p0, wp, volumes) or segment_hits(wp, p1, volumes):
            continue
        best, best_total = w, total
    # v2.1: two-waypoint fallback for heavily overlapping capsules — deferred.
    if best is None:
        return None, 0.0
    return best, best_total - direct


def _apply_detours(nav: NavData, src, dst, t_ref, volumes, result) -> None:
    """Augment a base travel_cost result with snare-detour analysis (#24 v2):
    test each real jump segment against the hazard volumes and, per conflict,
    insert a detour waypoint or flag the danger `blocked` (an endpoint we must
    visit sits inside a volume, or no clearing marker exists within budget).
    Mutates `result` in place — detour distance folds into `distance_m`."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    waypoints, dodged, blocked = [], [], []
    detour_m = 0.0
    for seg in _leg_segments(nav, src, dst, t_ref):
        vols = [v for v in volumes if v["system"] == seg["system"]]
        hits = segment_hits(seg["a"], seg["b"], vols) if vols else []
        if not hits:
            continue
        pending = []
        for v in hits:
            if _point_in_volume(seg["a"], v) or _point_in_volume(seg["b"], v):
                if v.get("warning_id") is not None:
                    blocked.append(v["warning_id"])   # camped endpoint — no reroute
            else:
                pending.append(v)
        if not pending:
            continue
        W, added = _detour_via(nav, seg["a"], seg["b"], pending, seg["system"], t_ref)
        if W is None:
            for v in pending:
                if v.get("warning_id") is not None:
                    blocked.append(v["warning_id"])
        else:
            waypoints.append({"id": W.id, "name": W.name})
            detour_m += added
            for v in pending:
                if v.get("warning_id") is not None:
                    dodged.append(v["warning_id"])
    if detour_m and result.get("distance_m") is not None:
        result["distance_m"] += detour_m
    if waypoints:
        result["waypoints"] = waypoints
    if detour_m:
        result["detour_m"] = detour_m
    blocked = list(dict.fromkeys(blocked))
    bset = set(blocked)
    dodged = [w for w in dict.fromkeys(dodged) if w not in bset]
    if dodged:
        result["dodged"] = dodged
    if blocked:
        result["blocked"] = blocked


def resource_hotspots(
    nav: NavData, ore: str, system: str | None = None, body: str | None = None,
    limit: int = 20, cell_m: float = RESOURCE_CELL_M,
    from_pos=None, t_ref: float | None = None, sort: str = "likely",
    category: str = "resource",
) -> list[dict]:
    """Known areas richest in `ore`, ranked, across every body (optionally
    filtered to one system/body) — a "where do I fly to mine X" planner.

    Bins resource sightings per body into the equal-area grid. Each cell reports
    the empirical hit rate of `ore` (n_ore / n samples there), but the base rank
    uses the Wilson lower bound of that rate, so a well-sampled 8/10 outranks a
    lucky 3/3 — the planner trusts a percentage more once it's backed by more
    visits. Each hotspot carries the QT marker to jump to.

    With `from_pos` (the player's global position), each hotspot also gets the
    straight-line travel distance to its jump marker, and `sort` chooses how to
    order:
      "likely" — by confidence-adjusted likelihood (ignores distance).
      "near"   — by travel distance (closest first).
      "value"  — likelihood discounted by travel, to trade off rich vs close.
    Without `from_pos` it always falls back to "likely"."""
    ore = ore.strip()
    if not ore:
        return []
    field = _category_field(category)
    groups: dict[tuple[str, str], list[Observation]] = {}
    for o in obs_by_category(nav).get(category, []):
        if o.latitude is None or o.longitude is None:
            continue
        if (system and o.system != system) or (body and o.container_name != body):
            continue
        groups.setdefault((o.system, o.container_name), []).append(o)

    out = []
    for (sys, bod), obs in groups.items():
        cont = nav.containers.get((sys, bod))
        if cont is None or cont.body_radius <= 0:
            continue
        cells: dict[tuple[int, int], dict] = {}
        for o in obs:
            key = grid_cell(o.latitude, o.longitude, cont.body_radius, cell_m)
            c = cells.setdefault(key, {"counts": {}, "bands": []})
            c["counts"][_type_of(o, field)] = c["counts"].get(_type_of(o, field), 0) + 1
            if _type_of(o, field) == ore and isinstance(o.data.get("band"), (int, float)):
                c["bands"].append(o.data["band"])
        for key, c in cells.items():
            n_ore = c["counts"].get(ore, 0)
            if n_ore == 0:
                continue
            n = sum(c["counts"].values())
            clat, clon = grid_cell_center(*key, cont.body_radius, cell_m)
            out.append({
                "system": sys, "body": bod, "lat": clat, "lon": clon,
                "p": n_ore / n, "score": _wilson_lower_bound(n_ore, n),
                "n": n, "n_ore": n_ore,
                "avg_band": (sum(c["bands"]) / len(c["bands"])) if c["bands"] else None,
            })

    # Keep a generous likelihood-ranked pool, then attach jump marker + travel
    # for just that pool (so distance can reorder a sane set without running the
    # marker search over every cell).
    out.sort(key=lambda r: (-r["score"], -r["n_ore"], -r["n"]))
    out = out[: max(limit * 4, 50)]
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    for h in out:
        cont = nav.containers.get((h["system"], h["body"]))
        target = Poi(
            id=-1, name="", system=h["system"], container_name=h["body"], type="",
            local_km=local_km_from_latlon(h["lat"], h["lon"], cont.body_radius),
            global_m=None, latitude=h["lat"], longitude=h["lon"], height_m=None,
            qt_marker=False,
        )
        h["nearest_qt"], h["nearest_qt_dist_m"] = nearest_qt_marker(nav, target, ROTATION_EPOCH)
        h["nearest_qt_id"] = next(
            (p.id for p in nav.qt_markers
             if p.name == h["nearest_qt"] and p.system == h["system"]),
            None,
        )
        # Travel proxy: distance from the player to the jump marker (its position
        # at t_ref, since rotating bodies move their markers), falling back to
        # the body center when the hotspot has no QT marker.
        #
        # Business rule: a moon is only reachable directly when you're already in
        # its planet's neighborhood (your nearest planet IS its parent). From
        # anywhere else you must QT to the parent planet first, then the moon —
        # so the cost is player->planet + planet->moon, and we flag the via-hop.
        h["travel_m"] = None
        h["via"] = None
        if from_pos is not None:
            marker = nav.pois.get(h["nearest_qt_id"]) if h["nearest_qt_id"] is not None else None
            ref = entity_global_m(nav, marker, t_ref) if marker is not None else cont.pos
            if ref is not None:
                parent = parent_planet(nav, cont)
                in_local_system = (
                    parent is not None
                    and nearest_planet(nav, cont.system, from_pos) is parent
                )
                if parent is not None and not in_local_system:
                    h["via"] = parent.name
                    h["travel_m"] = dist3(from_pos, parent.pos) + dist3(parent.pos, ref)
                else:
                    h["travel_m"] = dist3(from_pos, ref)

    if from_pos is not None and sort in ("near", "value"):
        if sort == "near":
            out.sort(key=lambda r: (r["travel_m"] if r["travel_m"] is not None else math.inf,
                                    -r["score"]))
        else:  # "value": likelihood discounted by travel, scaled to the data
            travels = sorted(r["travel_m"] for r in out if r["travel_m"] is not None)
            scale = max(travels[len(travels) // 2], 1.0) if travels else 1.0
            def value(r):
                tm = r["travel_m"] if r["travel_m"] is not None else scale * 10
                return r["score"] / (1 + tm / scale)
            out.sort(key=lambda r: (-value(r), -r["score"]))
    # else: keep the likelihood order already in place
    return out[:limit]


# ---------------------------------------------------------------------------
# Route planner — the pickup-and-delivery solver.
#
# A `package` = {id?, commodity, scu, from_id, to_id}; from->to encodes
# pickup-before-dropoff precedence for free. plan_route merges packages sharing
# a location into one stop, then orders the stops to minimize total QT distance
# under two constraints: precedence (a package's pickup precedes its dropoff)
# and capacity (onboard SCU never exceeds usable_scu). Pure stdlib.
# ---------------------------------------------------------------------------

# Planner timing knobs. Nominal until the drive catalog lands (build-order step
# 1), at which point per-leg time becomes drive-accurate; distance is exact now.
QT_CRUISE_SPEED_MS = 179_000_000.0   # ~179,000 km/s, nominal QT cruise speed
QT_LEG_OVERHEAD_S = 30.0             # spool-up + accel/decel + cooldown per jump
STOP_DWELL_S = 120.0                 # loading/unloading dwell per stop

# Above this many stops, exhaustive branch-and-bound is replaced by a
# precedence/capacity-safe nearest-neighbor pass. Real cargo runs sit well under
# this; the bound keeps the worst case bounded.
_BNB_MAX_STOPS = 11


def _leg_time_s(distance_m):
    if distance_m is None:
        return None
    return QT_LEG_OVERHEAD_S + distance_m / QT_CRUISE_SPEED_MS


def leg_eta_s(leg):
    """Flight time of a travel_cost leg: the QT flying plus any gates crossed.
    Use this, not _leg_time_s(distance), on anything travel_cost returned —
    distance alone leaves the jump tunnels out."""
    if leg is None or leg.get("distance_m") is None:
        return None
    return _leg_time_s(leg["distance_m"]) + (leg.get("gate_s") or 0.0)


def _leg_cost_m(leg):
    """A leg's ordering cost for the distance-minimizing cargo solver: QT
    distance plus each gate's time priced as the distance the drive would have
    covered meanwhile, so crossing a gate is never cheaper than its time."""
    d = leg.get("distance_m")
    if d is None:
        return math.inf
    return d + (leg.get("gate_s") or 0.0) * QT_CRUISE_SPEED_MS


def _pkg_view(p):
    # `contract` is a player-supplied grouping label, carried through for display
    # only (it never affects routing) so the UI can colour-group packages and
    # flag which contract a dropoff completes.
    return {"id": p["id"], "commodity": p["commodity"], "scu": p["scu"],
            "from_id": p["from_id"], "to_id": p["to_id"], "contract": p.get("contract"),
            "group": p.get("group"), "group_scu": p.get("group_scu")}


def leg_fuel_scu(distance_m, fuel_req):
    """Quantum fuel (SCU) burned flying `distance_m` on a drive whose `fuel_req`
    is SCU per gigameter (1 Gm = 1e9 m). `None` fuel_req (unknown ship) or `None`
    distance (unroutable leg) -> `None`; the planner then shows no fuel figure
    rather than a fabricated one (#27)."""
    if fuel_req is None or distance_m is None:
        return None
    return distance_m / 1e9 * fuel_req


def _leg_view(leg, fuel_req=None, max_range_m=None):
    if leg is None:
        return None
    v = {"distance_m": leg["distance_m"], "eta_s": leg_eta_s(leg),
         "qt_marker": leg["qt_marker"], "via": leg["via"],
         "cross_system": leg["cross_system"], "via_gate": leg["via_gate"],
         "partial": leg["partial"], "gate_s": leg.get("gate_s") or 0.0}
    # Snare-detour extras (#24 v2), present only when the leg was costed with
    # hazard volumes and something actually conflicted.
    for k in ("waypoints", "detour_m", "dodged", "blocked"):
        if leg.get(k):
            v[k] = leg[k]
    # Quantum fuel/range annotation (#27) — only when a drive is known. Distance
    # here is already post-detour, so fuel over a re-routed path is automatic.
    if fuel_req is not None:
        d = leg["distance_m"]
        v["fuel_scu"] = leg_fuel_scu(d, fuel_req)
        v["over_range"] = bool(max_range_m is not None and d is not None and d > max_range_m)
    return v


def _fuel_summary(leg_views):
    """Aggregate the per-leg fuel/range annotations of a route's leg views into
    (total_fuel_scu, over_range_count, worst_leg_m). Legs without a `fuel_scu`
    (unknown ship / unroutable) are ignored. Returns all-None when no leg carried
    a drive annotation."""
    fuels = [lv["fuel_scu"] for lv in leg_views
             if lv and lv.get("fuel_scu") is not None]
    over = sum(1 for lv in leg_views if lv and lv.get("over_range"))
    dists = [lv["distance_m"] for lv in leg_views
             if lv and lv.get("distance_m") is not None]
    if not fuels and not any("fuel_scu" in lv for lv in leg_views if lv):
        return None, None, None
    return (round(sum(fuels), 3) if fuels else 0.0,
            over, max(dists) if dists else None)


def _stop_delta(stops, gpick, gdrop, gtot, j, seen):
    """Onboard SCU change from visiting stop j, given the groups already started
    (`seen`). Static (normal-package) load/drop plus the conservative group rule:
    a multi-pickup group's full total joins the hold at its *first* pickup and
    leaves at its drop. Returns (delta, newly_seen_group_ids)."""
    d = stops[j]["load_scu"] - stops[j]["drop_scu"]
    newly = []
    for g in gpick[j]:
        if g not in seen:
            d += gtot[g]
            newly.append(g)
    for g in gdrop[j]:
        if g in seen:            # always true: precedence puts all pickups first
            d -= gtot[g]
    return d, newly


def _preds_cyclic(preds) -> bool:
    """True when the precedence sets admit no complete visiting order (a cycle:
    e.g. A->B and B->A packages under one visit per location). Kahn-style
    peeling; O(n^2) on the handful of stops a cargo bundle has."""
    done = set()
    while len(done) < len(preds):
        free = [j for j in range(len(preds))
                if j not in done and preds[j] <= done]
        if not free:
            return True
        done.update(free)
    return False


def plan_route(nav: NavData, packages, usable_scu, start_id=None, start_pos=None,
               t_ref=None, *, avoid_volumes=None,
               fuel_req=None, max_range_m=None, in_range_only=False) -> dict:
    """Order accepted cargo packages into an efficient run.

    Returns {summary, stops}. `summary` carries feasibility (peak load vs.
    usable_scu, and the minimum capacity the bundle actually requires), totals
    (distance, time), and counts. `stops` is the ordered visit list, each with
    its pickups/dropoffs, the arrival leg detail, and running onboard SCU.
    An over-capacity or unconnected bundle returns feasible=False with an empty
    stop list and the min_capacity_scu needed to make it work.

    Round-trip contract sets (A->B and B->A in one bundle) are planned by
    letting the run pass a location twice: the one-visit-per-location model
    makes such precedence circular (each stop would have to precede the other),
    so on detecting a cycle every both-role location is split into a drop node
    + a pickup node — all precedence then runs pickup->drop (bipartite, always
    orderable) and the same location may appear as two stops in the result."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    usable_scu = float(usable_scu)

    # --- normalize packages ---
    pkgs = []
    for i, p in enumerate(packages):
        fid, tid = int(p["from_id"]), int(p["to_id"])
        if fid not in nav.pois or tid not in nav.pois:
            raise ValueError(f"unknown POI id in package {p.get('id') if p.get('id') is not None else i}")
        # Fall back to the row index when no id was supplied (a present-but-None
        # `id`, as Pydantic emits, must still get a unique index — not stay None).
        pid = p.get("id")
        if pid is None:
            pid = i
        pkgs.append({"id": pid, "commodity": p.get("commodity"),
                     "scu": float(p.get("scu") or 0), "from_id": fid, "to_id": tid,
                     "contract": p.get("contract"), "group": p.get("group"),
                     "group_scu": float(p["group_scu"]) if p.get("group_scu") is not None else None})

    if not pkgs:
        return {"summary": {"feasible": True, "num_stops": 0, "num_packages": 0,
                            "usable_scu": usable_scu, "peak_load_scu": 0.0,
                            "min_capacity_scu": 0.0, "total_distance_m": 0.0,
                            "total_time_s": 0.0, "start_id": None}, "stops": []}

    # --- merge packages sharing a location into visit nodes ---
    loc_ids = []
    for p in pkgs:
        for lid in (p["from_id"], p["to_id"]):
            if lid not in loc_ids:
                loc_ids.append(lid)

    def _build_nodes(split_ids):
        """Visit nodes for the ordering search: normally one per location; a
        location in `split_ids` becomes two — its dropoffs on one node, its
        pickups on another — so the run may pass it twice. The drop node is
        built first so tie-breaking (DFS scans ascending) prefers unloading
        before loading at a shared pad. Multi-pickup groups carry their total
        once (group_scu), accounted dynamically during ordering — full total
        held from the group's first pickup to its drop — so they're kept out
        of the static per-node load/drop sums. Their precedence (every pickup
        before the drop) still rides on `preds`."""
        nodes, pick_at, drop_at = [], {}, {}
        for lid in loc_ids:
            if lid in split_ids:
                drop_at[lid] = len(nodes)
                nodes.append({"id": lid, "poi": nav.pois[lid], "loads": [],
                              "drops": [], "load_scu": 0.0, "drop_scu": 0.0})
                pick_at[lid] = len(nodes)
            else:
                pick_at[lid] = drop_at[lid] = len(nodes)
            nodes.append({"id": lid, "poi": nav.pois[lid], "loads": [],
                          "drops": [], "load_scu": 0.0, "drop_scu": 0.0})
        preds = [set() for _ in nodes]
        groups = {}   # gid -> {"total": float, "picks": set(node idx), "drop": node idx}
        pkg_nodes = []  # per package: (pickup node idx, drop node idx)
        for pi, p in enumerate(pkgs):
            a, b = pick_at[p["from_id"]], drop_at[p["to_id"]]
            pkg_nodes.append((a, b))
            nodes[a]["loads"].append(pi)
            nodes[b]["drops"].append(pi)
            g = p.get("group")
            if g is None:
                nodes[a]["load_scu"] += p["scu"]
                nodes[b]["drop_scu"] += p["scu"]
            else:
                info = groups.setdefault(g, {"total": 0.0, "picks": set(), "drop": b})
                if p.get("group_scu") is not None:
                    info["total"] = float(p["group_scu"])
                info["picks"].add(a)
                info["drop"] = b
            if a != b:
                preds[b].add(a)
        return nodes, preds, groups, pkg_nodes

    stops, preds, groups, pkg_nodes = _build_nodes(frozenset())
    # Round-trip contracts (A->B + B->A) make one-visit-per-location precedence
    # circular — no order can satisfy it (and min-capacity comes back inf, which
    # would break JSON serialization downstream). Split every location that both
    # loads and drops cargo: precedence edges then only ever run from a pickup
    # node to a drop node, so the graph is bipartite — always orderable — at the
    # price of the route possibly passing a location twice (which is exactly the
    # physical fix a hauler flies).
    if _preds_cyclic(preds):
        froms = {p["from_id"] for p in pkgs}
        tos = {p["to_id"] for p in pkgs}
        stops, preds, groups, pkg_nodes = _build_nodes(froms & tos)
    n = len(stops)

    # Per-stop group views for the dynamic onboard accounting (see _stop_delta).
    gpick = [[] for _ in range(n)]   # groups with a pickup at this stop
    gdrop = [[] for _ in range(n)]   # groups whose dropoff is this stop
    gtot = {}                        # gid -> delivery total
    for g, info in groups.items():
        gtot[g] = info["total"]
        for sidx in info["picks"]:
            gpick[sidx].append(g)
        gdrop[info["drop"]].append(g)

    # --- cost matrix ---
    # A shared memo makes the snare-detour search run at most once per POI pair
    # per solve (no-op when avoid_volumes is None — the fast path).
    memo = {}
    legs = [[None] * n for _ in range(n)]
    dmat = [[math.inf] * n for _ in range(n)]
    for a in range(n):
        for b in range(n):
            if a == b:
                continue
            if stops[a]["id"] == stops[b]["id"]:
                # split-node pair: same pad, no travel — synthesized (not costed)
                # so hazard volumes can never wedge the two halves of one
                # physical stop apart.
                leg = {"distance_m": 0.0, "qt_marker": None, "via": None,
                       "cross_system": False, "via_gate": None, "partial": False,
                       "gate_s": 0.0}
            else:
                leg = travel_cost(nav, stops[a]["poi"], stops[b]["poi"], t_ref,
                                  avoid=avoid_volumes, memo=memo)
            legs[a][b] = leg
            dmat[a][b] = _leg_cost_m(leg)
    # Start seed: a live position (show_location) wins over a chosen POI; absent
    # both, the run begins free at the optimizer's first stop.
    if start_pos is not None:
        start_poi = position_start(nav, start_pos)
    elif start_id is not None:
        start_poi = nav.pois.get(int(start_id))
    else:
        start_poi = None
    start_legs = [None] * n
    start_d = [0.0] * n
    if start_poi is not None:
        for b in range(n):
            leg = travel_cost(nav, start_poi, stops[b]["poi"], t_ref,
                              avoid=avoid_volumes, memo=memo)
            start_legs[b] = leg
            start_d[b] = _leg_cost_m(leg)

    def step_cost(prev, j):
        return start_d[j] if prev is None else dmat[prev][j]

    gctx = (gpick, gdrop, gtot)

    # --- minimum capacity the bundle requires (precedence only, min peak) ---
    min_cap = _min_capacity(stops, preds, n, gctx)

    # A per-leg range cap forbids any hop the ship can't cover on a full tank —
    # active only when the player opts into "in-range only" and a drive is known
    # (#27). All stops must be visited, so an over-range hop makes an ordering
    # infeasible (unlike the selective trade solver, which just drops the trade).
    max_leg_m = max_range_m if (in_range_only and max_range_m) else None
    # The cap judges the distance FLOWN, not the ordering cost (which carries
    # gate time), so it's applied by blanking over-range hops up front.
    if max_leg_m is not None:
        def _over(leg):
            return (leg is not None and leg["distance_m"] is not None
                    and leg["distance_m"] > max_leg_m)
        cdmat = [[math.inf if _over(legs[a][b]) else dmat[a][b] for b in range(n)]
                 for a in range(n)]
        cstart_d = [math.inf if _over(start_legs[b]) else start_d[b] for b in range(n)]
    else:
        cdmat, cstart_d = dmat, start_d

    def capped_step(prev, j):
        return cstart_d[j] if prev is None else cdmat[prev][j]

    # --- order the stops (minimize travel cost under precedence + capacity) ---
    if n <= _BNB_MAX_STOPS:
        order, peak = _bnb_order(stops, preds, cdmat, cstart_d, usable_scu, n, gctx)
    else:
        order, peak = _greedy_order(stops, preds, capped_step, usable_scu, n, gctx)

    if order is None:
        # Distinguish a range failure from a capacity/connectivity one so the UI
        # can tell the player to uncheck "in-range only" or switch drives: re-solve
        # without the cap; if that succeeds, range was the blocker.
        range_infeasible = False
        if max_leg_m is not None:
            if n <= _BNB_MAX_STOPS:
                alt, _ = _bnb_order(stops, preds, dmat, start_d, usable_scu, n, gctx)
            else:
                alt, _ = _greedy_order(stops, preds, step_cost, usable_scu, n, gctx)
            range_infeasible = alt is not None
        # min_cap is finite whenever an order exists at *some* capacity; guard
        # anyway — a non-finite float in the summary is unserializable (the
        # response layer rejects NaN/inf) and 500s the whole plan request.
        return {"summary": {"feasible": False, "num_stops": len(loc_ids),
                            "num_packages": len(pkgs), "usable_scu": usable_scu,
                            "peak_load_scu": None,
                            "min_capacity_scu": (round(min_cap, 2)
                                                 if math.isfinite(min_cap) else None),
                            "total_distance_m": None, "total_time_s": None,
                            "range_infeasible": range_infeasible,
                            "start_id": start_poi.id if (start_poi and start_poi.id >= 0) else None,
                            "start": start_poi.name if start_poi else None}, "stops": []}

    # --- build output ---
    # Fold consecutive same-location visit nodes back into one physical stop:
    # a split-node pair the order didn't actually separate is one landing, and
    # in the common (unsplit) case this is a 1:1 pass-through.
    out_stops = []
    node_stop = {}                # node idx -> out_stops idx
    stop_nodes = []               # out_stops idx -> [node idx, ...] in visit order
    total_dist = 0.0
    for k, si in enumerate(order):
        s = stops[si]; poi = s["poi"]
        if out_stops and out_stops[-1]["stop_id"] == s["id"]:
            node_stop[si] = len(out_stops) - 1
            stop_nodes[-1].append(si)
            continue                       # merged: the inter-node leg is 0 m
        leg = start_legs[si] if k == 0 else legs[order[k - 1]][si]
        if leg and leg["distance_m"] is not None:
            total_dist += leg["distance_m"]
        node_stop[si] = len(out_stops)
        stop_nodes.append([si])
        out_stops.append({
            "stop_id": s["id"], "name": poi.name, "system": poi.system,
            "type": poi.type, "pickups": [], "dropoffs": [],
            "leg": _leg_view(leg, fuel_req=fuel_req, max_range_m=max_range_m),
        })
    # Place packages: pickups at their visit; each plain dropoff hoisted to the
    # EARLIEST visit of its destination at/after the pickup. The solver keeps a
    # split location's drops on one node (conservative for capacity — cargo is
    # held longer there), but a revisit plan must not *display* inbound cargo
    # as carried past its stop and delivered on the way back. Group drops stay
    # on the solver's node: their conservative accounting is anchored there.
    loads = [0.0] * len(out_stops)
    drops = [0.0] * len(out_stops)
    for pi, p in enumerate(pkgs):
        kp = node_stop[pkg_nodes[pi][0]]
        kd = node_stop[pkg_nodes[pi][1]]
        if p.get("group") is None:
            kd = min((k2 for k2 in range(kp, kd)
                      if out_stops[k2]["stop_id"] == p["to_id"]), default=kd)
            loads[kp] += p["scu"]
            drops[kd] += p["scu"]
        out_stops[kp]["pickups"].append(_pkg_view(p))
        out_stops[kd]["dropoffs"].append(_pkg_view(p))
    # Running onboard from the hoisted placement (groups keep the solver's
    # node-level conservative accounting; only the static part is re-placed).
    onboard = peak_out = 0.0
    seen = set()
    for k2, out in enumerate(out_stops):
        delta = loads[k2] - drops[k2]
        for si in stop_nodes[k2]:
            gdelta, newly = _stop_delta(stops, gpick, gdrop, gtot, si, seen)
            delta += gdelta - (stops[si]["load_scu"] - stops[si]["drop_scu"])
            seen.update(newly)
        onboard += delta
        peak_out = max(peak_out, onboard)
        out["onboard_scu"] = round(onboard, 2)
    total_time = sum((s["leg"]["eta_s"] or 0.0)
                     for s in out_stops if s["leg"]) + STOP_DWELL_S * len(out_stops)

    summary = {"feasible": True, "num_stops": len(out_stops),
               "num_packages": len(pkgs),
               "usable_scu": usable_scu, "peak_load_scu": round(peak_out, 2),
               "min_capacity_scu": round(min_cap, 2),
               "total_distance_m": total_dist, "total_time_s": total_time,
               "start_id": start_poi.id if (start_poi and start_poi.id >= 0) else None,
               "start": start_poi.name if start_poi else None}
    if fuel_req is not None:
        tf, oc, wl = _fuel_summary([s["leg"] for s in out_stops])
        summary["total_fuel_scu"] = tf
        summary["over_range_count"] = oc
        summary["worst_leg_m"] = wl
    return {"summary": summary, "stops": out_stops}


def _bnb_order(stops, preds, dmat, start_d, cap, n, gctx):
    """Branch-and-bound: least-cost precedence+capacity-feasible order. An inf
    entry is a forbidden hop (unroutable, or over range under "in-range only").
    Returns (order, peak_load) or (None, None) if no feasible order exists."""
    gpick, gdrop, gtot = gctx
    best = {"cost": math.inf, "order": None, "peak": None}

    def dfs(order, visited, onboard, cost, peak, seen):
        if cost >= best["cost"]:
            return
        if len(order) == n:
            best.update(cost=cost, order=list(order), peak=peak)
            return
        prev = order[-1] if order else None
        for j in range(n):
            if j in visited or not preds[j].issubset(visited):
                continue
            delta, newly = _stop_delta(stops, gpick, gdrop, gtot, j, seen)
            no = onboard + delta
            if no > cap + 1e-9:
                continue
            step = start_d[j] if prev is None else dmat[prev][j]
            if step == math.inf:
                continue
            dfs(order + [j], visited | {j}, no, cost + step, max(peak, no),
                seen | set(newly))

    dfs([], set(), 0.0, 0.0, 0.0, frozenset())
    return (best["order"], best["peak"]) if best["order"] is not None else (None, None)


def _greedy_order(stops, preds, step_cost, cap, n, gctx):
    """Nearest-neighbor fallback for large stop sets: at each step take the
    nearest precedence- and capacity-feasible stop (inf = forbidden hop)."""
    gpick, gdrop, gtot = gctx
    order, visited = [], set()
    onboard = peak = 0.0
    seen = set()
    prev = None
    while len(order) < n:
        cands = [
            j for j in range(n)
            if j not in visited and preds[j].issubset(visited)
            and onboard + _stop_delta(stops, gpick, gdrop, gtot, j, seen)[0] <= cap + 1e-9
            and step_cost(prev, j) != math.inf
        ]
        if not cands:
            return None, None
        j = min(cands, key=lambda j: step_cost(prev, j))
        delta, newly = _stop_delta(stops, gpick, gdrop, gtot, j, seen)
        onboard += delta
        peak = max(peak, onboard)
        seen.update(newly)
        order.append(j); visited.add(j); prev = j
    return order, peak


def _min_capacity(stops, preds, n, gctx):
    """Minimum peak onboard SCU achievable over any precedence-valid order —
    i.e. the smallest ship the bundle can possibly fit on. Exhaustive for small
    sets, greedy (least-load-first) above the bound."""
    gpick, gdrop, gtot = gctx
    if n > _BNB_MAX_STOPS:
        visited = set()
        onboard = peak = 0.0
        seen = set()
        while len(visited) < n:
            cands = [j for j in range(n) if j not in visited and preds[j].issubset(visited)]
            j = min(cands, key=lambda j: _stop_delta(stops, gpick, gdrop, gtot, j, seen)[0])
            delta, newly = _stop_delta(stops, gpick, gdrop, gtot, j, seen)
            onboard += delta
            peak = max(peak, onboard)
            seen.update(newly)
            visited.add(j)
        return peak
    best = {"peak": math.inf}

    def dfs(visited, onboard, peak, seen):
        if peak >= best["peak"]:
            return
        if len(visited) == n:
            best["peak"] = peak
            return
        for j in range(n):
            if j in visited or not preds[j].issubset(visited):
                continue
            delta, newly = _stop_delta(stops, gpick, gdrop, gtot, j, seen)
            no = onboard + delta
            dfs(visited | {j}, no, max(peak, no), seen | set(newly))

    dfs(set(), 0.0, 0.0, frozenset())
    return best["peak"]


def _poi_name(nav: NavData, pid):
    poi = nav.pois.get(int(pid)) if pid is not None else None
    return poi.name if poi else None


def run_packages(run: dict) -> list[dict]:
    """The package records of a stored run, regardless of which shape it was
    persisted in. Active/completed runs keep packages as an id->record dict;
    fall back to scraping the stops' pickups for any older blob."""
    pkgs = run.get("packages")
    if isinstance(pkgs, dict):
        return list(pkgs.values())
    if isinstance(pkgs, list):
        return pkgs
    out = []
    for s in run.get("stops", []):
        out.extend(s.get("pickups", []))
    return out


def derive_goal_logistics(rows) -> list[dict]:
    """Where a goal's materials are staged, for its organizer (#48): the
    contributions grouped by location, each group listing who holds what there
    — `to_deliver` (stocked, not handed over yet), `delivered`, `promised`
    (pledged but not gathered: no location to collect from yet, so it's
    reported but never counts toward a place). Rows carry {owner_id, item_id,
    item_name, unit, quality, qty, short, delivered, location, poi_id} with
    `poi_id` already resolved (None = free text). Groups key on the POI when
    known, else the case-folded text; one line per (member, item, quality).
    Totals are per unit (SCU and "each" never add up). Busiest place first:
    most SCU left to deliver, then most of anything, then name."""
    groups: dict = {}
    for r in rows or []:
        qty = _qty(r.get("qty"))
        promised = min(_qty(r.get("short")), qty)
        delivered = min(_qty(r.get("delivered")), qty - promised)
        to_deliver = qty - promised - delivered
        loc = (r.get("location") or "").strip()
        key = ("poi", r["poi_id"]) if r.get("poi_id") is not None else ("text", loc.casefold())
        g = groups.setdefault(key, {"location": loc or None, "poi_id": r.get("poi_id"),
                                    "lines": {}, "to_deliver": {}, "delivered": {}, "promised": {}})
        unit = r.get("unit") or ""
        lk = (r.get("owner_id"), r.get("item_id"), r.get("quality"))
        ln = g["lines"].setdefault(lk, {"owner_id": r.get("owner_id"), "item_id": r.get("item_id"),
                                        "item_name": r.get("item_name"), "unit": unit,
                                        "quality": r.get("quality"), "to_deliver": 0.0,
                                        "delivered": 0.0, "promised": 0.0})
        for k, v in (("to_deliver", to_deliver), ("delivered", delivered), ("promised", promised)):
            ln[k] += v
            if v > 0:
                g[k][unit] = g[k].get(unit, 0.0) + v
    out = []
    for g in groups.values():
        lines = sorted(g.pop("lines").values(), key=lambda l: (-l["to_deliver"], l["item_name"] or ""))
        out.append({**g, "lines": lines,
                    "contributors": len({l["owner_id"] for l in lines})})
    def rank(g):
        scu = sum(v for u, v in g["to_deliver"].items() if u.strip().lower() == "scu")
        return (-scu, -sum(g["to_deliver"].values()), (g["location"] or "~").casefold())
    return sorted(out, key=rank)


# --- sell mode (#48 §8, docs/inventory-pickup-runs.md) ---
# Consolidate and sell: the pickups are fixed (your holdings), the drop-off is
# part of the answer. For each commodity keep its best few buyers, try every
# commodity -> buyer assignment through the cargo solver, and score the routes.

SELL_TOP_K = 3                 # buyers kept per commodity
SELL_MAX_SOLVES = 81           # 4 commodities x 3 buyers; beyond it k shrinks
SELL_OVERFLOW_BUYERS = 3      # buyers one commodity may be split across (v2)


def _sell_candidates(points, avoid_poi_ids, avoid_sells, exclude_poi_ids, key):
    """One commodity's buyers, best price first, one point per POI (a station
    with several kiosks routes to the same place). Unusable stops (#34) and
    stops reported not buying are out for good; camped stops (#24) are out
    unless they're the only buyers left — held cargo must keep somewhere to go,
    the same override the trade planner gives sunk cargo. Returns
    (points, used_avoided)."""
    best: dict[int, dict] = {}
    for p in points:
        pid = p.get("poi_id")
        if pid is None or pid in exclude_poi_ids or (pid, key) in avoid_sells:
            continue
        if pid not in best or int(p["sell"]) > int(best[pid]["sell"]):
            best[pid] = p
    ranked = sorted(best.values(), key=lambda p: -int(p["sell"]))
    safe = [p for p in ranked if p["poi_id"] not in avoid_poi_ids]
    return (safe, False) if safe or not ranked else (ranked, True)


def plan_sell_route(nav: NavData, prices, holdings, usable_scu, *, start_id=None,
                    start_pos=None, t_ref=None, sort="per_hour", single_terminal=False,
                    max_age_s=None, now_ts=None, demand_caps=None,
                    avoid_poi_ids=None, avoid_sells=None, exclude_poi_ids=None,
                    split_trips=False, **route_kw) -> dict:
    """Pick where to sell each commodity of a holding selection, and the route.

    `holdings`: [{holding_id, commodity (feed name), scu, from_id, label}]; a
    0-SCU / unpriced item belongs in `no_market` and is never planned.
    `sort`: 'per_hour' (aUEC per hour of route, default — the goods are already
    owned, so there's no buy cost: the trade-off is money against flying time)
    or 'total' (most aUEC, time breaks ties). `single_terminal` keeps only
    stations that buy EVERYTHING selected. `split_trips` lets a haul bigger
    than the hold become several trips (plan_route_trips).

    Each commodity keeps its top SELL_TOP_K buyers plus the best station that
    buys everything (one stop is often the winner without topping any single
    price); every assignment is solved, capped at SELL_MAX_SOLVES — k drops
    until it fits, down to one buyer each (`simplified`). A buyer's demand
    (`scu_sell_stock`, or the org's stated cap) limits what sells there. Each
    assignment is also tried with the rest sent on to the next-best buyers
    (split sales, up to SELL_OVERFLOW_BUYERS per commodity) and the better
    route wins; whatever the last buyer can't take is still delivered and
    reported as `left_over`. Returns plan_route's shape for the best route,
    with summary.revenue / auec_per_hour / sales (one per commodity x buyer) /
    alternatives (the next two distinct routes, each with its `packages`) /
    no_market, and `packages` — the holding->buyer rows (a holding split
    between buyers as `h<id>~<n>` parts), ready to run as a normal cargo plan."""
    avoid_poi_ids = frozenset(avoid_poi_ids or ())
    avoid_sells = frozenset(avoid_sells or ())
    exclude_poi_ids = frozenset(exclude_poi_ids or ())
    now = now_ts if now_ts is not None else time.time()
    by_name = {}
    for p in prices:
        if p.get("commodity"):
            by_name.setdefault(p["commodity"].strip().casefold(), p["commodity"])
    sellable, no_market, groups = [], [], {}
    for h in holdings:
        name = by_name.get((h.get("commodity") or "").strip().casefold())
        if not name or float(h.get("scu") or 0) <= 0:
            no_market.append(h)
            continue
        sellable.append({**h, "commodity": name})
        groups.setdefault(name, []).append(sellable[-1])
    points = _sell_points(prices, max_age_s=max_age_s, now_ts=now, names=groups.keys(),
                          demand_caps=demand_caps)
    cands, flagged = {}, set()
    for name in list(groups):
        ranked, used_avoided = _sell_candidates(points.get(name, ()), avoid_poi_ids,
                                                avoid_sells, exclude_poi_ids,
                                                name.strip().lower())
        if not ranked:                       # priced once, but no usable buyer now
            no_market.extend(groups.pop(name))
            continue
        cands[name] = ranked
        if used_avoided:
            flagged.add(name)
    sellable = [h for h in sellable if h["commodity"] in groups]
    empty = {"summary": {"feasible": False, "reason": "nothing selected has a known buyer",
                         "num_stops": 0, "num_packages": 0, "usable_scu": float(usable_scu),
                         "no_market": no_market}, "stops": [], "packages": []}
    if not groups:
        return empty
    names = sorted(groups)
    held = {n: sum(float(h["scu"]) for h in groups[n]) for n in names}
    # Stations that buy everything selected, best total revenue first.
    common = set.intersection(*({p["poi_id"] for p in cands[n]} for n in names))
    point_at = {n: {p["poi_id"]: p for p in cands[n]} for n in names}

    def revenue(n, pid):
        p = point_at[n][pid]
        cap = float(p.get("scu_sell_stock") or 0)
        sold = min(held[n], cap) if cap > 0 else held[n]
        return sold * int(p["sell"]), sold

    one_stop = sorted(common, key=lambda pid: -sum(revenue(n, pid)[0] for n in names))
    if single_terminal:
        if not one_stop:
            return {**empty, "summary": {**empty["summary"],
                    "reason": "no single station buys everything selected"}}
        assignments = [{n: pid for n in names} for pid in one_stop[:SELL_TOP_K]]
        simplified = False
    else:
        def options_for(k):
            out = []
            for n in names:
                opts = [p["poi_id"] for p in cands[n][:k]]
                if one_stop and one_stop[0] not in opts:
                    opts.append(one_stop[0])
                out.append(opts)
            return out

        k = SELL_TOP_K
        options = options_for(k)
        while k > 1 and math.prod(len(o) for o in options) > SELL_MAX_SOLVES:
            k -= 1
            options = options_for(k)
        simplified = k < SELL_TOP_K
        if math.prod(len(o) for o in options) > SELL_MAX_SOLVES:
            # Too many commodities even at one buyer each (+ the one-stop): try
            # the best buyer for each, and everything at the best one-stop.
            options = None
            assignments = [{n: cands[n][0]["poi_id"] for n in names}]
            if one_stop:
                assignments.append({n: one_stop[0] for n in names})
            simplified = True
        else:
            assignments = [dict(zip(names, c)) for c in itertools.product(*options)]
    solve = plan_route_trips if split_trips else plan_route

    def cap_of(n, pid):
        c = float(point_at[n][pid].get("scu_sell_stock") or 0)
        return c if c > 0 else math.inf

    def overflow_route(asg):
        """Where demand runs out, send the rest on to the next-best buyers (up to
        SELL_OVERFLOW_BUYERS in all) — None when no commodity is capped short."""
        route, any_split = {}, False
        for n in names:
            chain = [asg[n]]
            if cap_of(n, asg[n]) < held[n] - 1e-9:
                chain += [p["poi_id"] for p in cands[n]
                          if p["poi_id"] != asg[n]][:SELL_OVERFLOW_BUYERS - 1]
            any_split = any_split or len(chain) > 1
            route[n] = chain
        return route if any_split else None

    def build(route):
        """Packages + sales for a route {commodity: [buyer poi, ...]}: each buyer
        is filled to its demand in turn; the last takes whatever is left (past
        its demand that's `left_over`, still delivered). A holding that spans
        two buyers is carried as parts `h<id>~<n>`. Also returns the route as
        actually used (buyers that end up carrying nothing dropped)."""
        pkgs, sales, total, used = [], [], 0.0, {}
        for n in names:
            buyers = route[n]
            carried = [0.0] * len(buyers)
            bi, room = 0, cap_of(n, buyers[0])
            for h in groups[n]:
                left, part, whole = float(h["scu"]), 0, None
                while left > 1e-9:
                    last = bi == len(buyers) - 1
                    take = left if last else min(left, room)
                    if take <= 1e-9:
                        bi += 1
                        room = cap_of(n, buyers[bi])
                        continue
                    if whole is None:
                        whole = take >= float(h["scu"]) - 1e-9
                    part += 1
                    pkgs.append({"id": f"h{h['holding_id']}" if whole else f"h{h['holding_id']}~{part}",
                                 "commodity": n, "scu": round(take, 6),
                                 "from_id": int(h["from_id"]), "to_id": buyers[bi],
                                 "from_name": nav.pois[int(h["from_id"])].name,
                                 "to_name": nav.pois[buyers[bi]].name,
                                 "contract": h.get("label")})
                    carried[bi] += take
                    left -= take
                    room -= take
            used[n] = [pid for i, pid in enumerate(buyers) if carried[i] > 0]
            for i, pid in enumerate(buyers):
                if carried[i] <= 0:
                    continue
                p = point_at[n][pid]
                sold = min(carried[i], cap_of(n, pid))
                got = sold * int(p["sell"])
                total += got
                sales.append({"commodity": n, "poi_id": pid, "station": nav.pois[pid].name,
                              "terminal": p.get("terminal"), "price": int(p["sell"]),
                              "scu_held": held[n], "scu_carried": round(carried[i], 6),
                              "scu_sold": sold, "left_over": round(carried[i] - sold, 6),
                              "revenue": got, "capped": bool(p.get("demand_capped")),
                              "source": p.get("sell_src") or "uex",
                              "updated_at": p.get("sell_updated_at") or p.get("updated_at"),
                              "camped": n in flagged and pid in avoid_poi_ids})
        return pkgs, sales, total, used

    def sold_by(sales):
        """SCU expected to sell, per commodity — what a finished run takes off
        the holdings (#48 v2)."""
        out = {}
        for s_ in sales:
            out[s_["commodity"]] = out.get(s_["commodity"], 0.0) + s_["scu_sold"]
        return out

    def label(route):
        stops = {pid for n in names for pid in route[n]}
        if len(stops) == 1:
            return f"Sell all at {nav.pois[next(iter(stops))].name}"
        return ", ".join(f"{n} → {' + '.join(nav.pois[p].name for p in route[n])}" for n in names)

    routes = []
    for asg in assignments:
        routes.append({n: [asg[n]] for n in names})
        over = overflow_route(asg)
        if over:
            routes.append(over)
    scored, first_fail, seen = [], None, set()
    for route in routes:
        pkgs, sales, total, route = build(route)
        sig = tuple((n, tuple(route[n])) for n in names)
        if sig in seen:                 # an overflow nobody needed = the base route
            continue
        seen.add(sig)
        plan = solve(nav, pkgs, usable_scu, start_id, start_pos, t_ref, **route_kw)
        if not plan["summary"]["feasible"]:
            first_fail = first_fail or plan
            continue
        hours = (plan["summary"]["total_time_s"] or 0) / 3600
        per_hour = total / hours if hours > 0 else total
        key = (-per_hour, plan["summary"]["total_time_s"]) if sort != "total" \
            else (-total, plan["summary"]["total_time_s"])
        scored.append((key, route, plan, pkgs, total, per_hour, sales))
    if not scored:
        fail = first_fail or empty
        fail["summary"]["no_market"] = no_market
        fail.setdefault("packages", [])
        return fail
    scored.sort(key=lambda s: s[0])
    _, route, plan, pkgs, total, per_hour, sales = scored[0]
    sm = plan["summary"]
    sm.update(revenue=round(total), auec_per_hour=round(per_hour), sort=sort,
              sales=sales, no_market=no_market, simplified=simplified,
              assignment_label=label(route),
              split_sales=sum(len(route[n]) > 1 for n in names), sold=sold_by(sales),
              alternatives=[{"label": label(r), "revenue": round(t), "auec_per_hour": round(ph),
                             "total_time_s": p["summary"]["total_time_s"], "packages": k,
                             "sold": sold_by(sl)}
                            for _, r, p, k, t, ph, sl in scored[1:3]])
    return {**plan, "packages": pkgs}


def plan_route_trips(nav: NavData, packages, usable_scu, start_id=None, start_pos=None,
                     t_ref=None, **kw) -> dict:
    """plan_route, but a bundle too big for the hold is split into several trips
    instead of coming back infeasible (the player opts in — `split_trips`).

    Only a CAPACITY failure splits: a bundle that's unconnected or out of range
    returns plan_route's answer untouched, and so does one with multi-pickup
    groups (their total is unknown per pickup, so it can't be divided).

    Trips are filled greedily from where the ship is (the start, else the first
    package's destination) by nearest pickup, two ways — whole packages first,
    and split-freely — and the faster plan wins (see `fill`); plan_route orders
    each trip exactly, and the next trip starts where it ended. A package that doesn't
    fit whole is carried in parts across trips, each part its own package
    (`<id>.<n>`), so run mode checks parts off like any package. Filling counts
    every pickup as aboard until the end of the trip, which is exact for a
    single drop-off and conservative for several. 0-SCU packages ride trip 1.
    The result is one plan: stops in trip order, each stamped `trip`, with the
    drop-off repeated per trip (run mode already handles a revisited stop)."""
    plan = plan_route(nav, packages, usable_scu, start_id, start_pos, t_ref, **kw)
    sm = plan["summary"]
    if sm["feasible"] or not packages:
        sm["trips"] = 1 if plan["stops"] else 0
        return plan
    need = sm.get("min_capacity_scu")
    if sm.get("range_infeasible") or need is None or need <= float(usable_scu) + 1e-9:
        return plan
    if any(p.get("group") is not None for p in packages):
        sm["reason"] = "multi-pickup deliveries can't be split into trips"
        return plan
    usable = float(usable_scu)
    norm = [{**p, "id": i if p.get("id") is None else p["id"]} for i, p in enumerate(packages)]
    zero = [p for p in norm if float(p.get("scu") or 0) <= 0]
    if start_id is not None:
        origin = nav.pois[start_id]
    elif start_pos is not None:
        origin = position_start(nav, start_pos)
    else:
        origin = nav.pois[int(next(p for p in norm if p not in zero)["to_id"])]
    memo = {}

    def eta(a, b):
        if a.id == b.id:
            return 0.0
        k = (a.id, b.id)
        if k not in memo:
            memo[k] = leg_eta_s(travel_cost(nav, a, b, t_ref)) or 0.0
        return memo[k]

    def fill(whole_first):
        """Build the trips one hold at a time. `whole_first` takes the nearest
        package that fits WHOLE and only splits one to fill an empty hold, so a
        holding isn't topped-off in one trip and revisited in the next; the
        plain greedy splits freely, which can save a whole trip. Returns the
        list of trip plans, or an infeasible plan_route result."""
        left = [{"pkg": p, "left": float(p.get("scu") or 0), "parts": 0}
                for p in norm if p not in zero]
        trips, at = [], origin
        while left:
            space, chunk, here = usable, [], at
            while space > 1e-9 and left:
                near = lambda r: eta(here, nav.pois[int(r["pkg"]["from_id"])])
                fits = [r for r in left if r["left"] <= space + 1e-9]
                if whole_first and fits:
                    r = min(fits, key=near)
                elif whole_first and chunk:
                    break                  # nothing fits whole: close this trip
                else:
                    r = min(left, key=near)
                take = min(r["left"], space)
                whole = r["parts"] == 0 and take >= r["left"] - 1e-9
                r["parts"] += 1
                chunk.append({**r["pkg"], "scu": round(take, 6)} if whole else
                             {**r["pkg"], "scu": round(take, 6),
                              "id": f"{r['pkg']['id']}.{r['parts']}"})
                r["left"] -= take
                space -= take
                here = nav.pois[int(r["pkg"]["from_id"])]
                if r["left"] <= 1e-9:
                    left.remove(r)
            first = not trips
            tp = plan_route(nav, (zero + chunk) if first else chunk, usable,
                            start_id if first else at.id, start_pos if first else None,
                            t_ref, **kw)
            if not tp["summary"]["feasible"]:
                return tp                  # e.g. a leg out of range — say so as-is
            trips.append(tp)
            at = nav.pois[tp["stops"][-1]["stop_id"]]
        return trips

    best = None
    for whole_first in (True, False):
        trips = fill(whole_first)
        if isinstance(trips, dict):
            return trips
        key = (sum(t["summary"]["total_time_s"] for t in trips),
               sum(t["summary"]["num_stops"] for t in trips))
        if best is None or key < best[0]:
            best = (key, trips)
    trips = best[1]
    stops = []
    for n, tp in enumerate(trips, 1):
        for s in tp["stops"]:
            stops.append({**s, "trip": n})
    sums = [t["summary"] for t in trips]
    summary = {**sums[0],
               "num_stops": len(stops),
               "num_packages": sum(s["num_packages"] for s in sums),
               "peak_load_scu": max(s["peak_load_scu"] for s in sums),
               "min_capacity_scu": max(s["min_capacity_scu"] for s in sums),
               "total_distance_m": sum(s["total_distance_m"] for s in sums),
               "total_time_s": sum(s["total_time_s"] for s in sums),
               "trips": len(trips), "unsplit_capacity_scu": need,
               # how many packages ride in parts (`<id>.<n>`) across trips
               "split_packages": len({str(p["id"]).rsplit(".", 1)[0]
                                      for s in stops for p in s["pickups"]
                                      if str(p["id"]) not in {str(q["id"]) for q in norm}})}
    if "total_fuel_scu" in summary:
        tf, oc, wl = _fuel_summary([s["leg"] for s in stops])
        summary.update(total_fuel_scu=tf, over_range_count=oc, worst_leg_m=wl)
    return {"summary": summary, "stops": stops}


def packages_scu(packages) -> float:
    """Total SCU a package list represents. A multi-pickup group's pickup rows
    share one delivery total (`group_scu`) instead of per-row `scu`, so the total
    is counted once per group; normal rows sum their own `scu`."""
    total = 0.0
    seen = set()
    for p in packages:
        g = p.get("group")
        if g is None:
            total += float(p.get("scu") or 0)
        elif g not in seen:
            seen.add(g)
            total += float(p.get("group_scu") or 0)
    return total


# --- inventory pickup runs (#48, docs/inventory-pickup-runs.md) ---
# A holding's location is free text (the POI picker only suggests), so turning a
# selection of holdings into cargo-planner packages needs the text tied back to a
# POI. A picked POI is stored as `location_poi_id`; older rows fall back to an
# exact name match, which is only trusted when it's unambiguous.

def poi_name_index(nav: NavData) -> dict:
    """POI name -> every POI id carrying it (names are not unique), under two
    keys: the case-folded name, and ("tokens", wiki_name_key(name)) — the
    order-insensitive form that absorbs the catalogs' naming drift ('ARC-L1
    Wide Forest Station' vs 'Wide Forest Station (ARC-L1)' vs 'ARC L1 …')."""
    idx: dict = {}
    for pid, p in nav.pois.items():
        if p.name:
            idx.setdefault(p.name.strip().casefold(), []).append(pid)
            idx.setdefault(("tokens", wiki_name_key(p.name)), []).append(pid)
    return idx


def resolve_location_poi(nav: NavData, text, poi_id=None, index=None) -> int | None:
    """The POI a holding sits at: its stored `poi_id` while that POI still exists
    (a starmap/wiki toggle can remove it), else the ONE POI whose name equals
    the location text, else the ONE whose name has the same words in any order
    (a station the catalogs renamed since it was logged — 2026-10-18: holdings
    logged at 'Wide Forest Station (ARC-L1)' read as unknown once the POI became
    'ARC-L1 Wide Forest Station'). Ambiguity at either step is None — routing a
    pickup to the wrong one of two same-named stations is worse than asking."""
    if poi_id is not None and int(poi_id) in nav.pois:
        return int(poi_id)
    text = (text or "").strip()
    if not text:
        return None
    idx = index if index is not None else poi_name_index(nav)
    for key in (text.casefold(), ("tokens", wiki_name_key(text))):
        ids = [i for i in idx.get(key) or () if i in nav.pois]   # a cached index may
        if ids:                                                  # name a removed POI
            return ids[0] if len(ids) == 1 else None
    return None


def build_pickup_plan(items, dropoff_id) -> dict:
    """Split a pickup selection into what the cargo planner can route and what
    it can't. Each item: {holding_id, item_name, unit, qty (the carryable amount),
    short (promised but not in stock), quality, location, from_id, from_name,
    label}. Returns:

    - `packages`: holding -> drop-off rows for `plan_route`. Only SCU counts
      against the hold; any other unit (each, L, …) rides as a 0-SCU stop so the
      route still visits it (`zero_scu`).
    - `unresolved`: carryable, but the location isn't a known POI (or is blank)
      — the player picks it in the planner.
    - `already_there`: sitting at the drop-off; nothing to haul.
    - `still_to_gather`: the `short` part of a pledge — not in any hangar, so
      never a stop.
    With no drop-off yet, nothing is `already_there` and packages carry
    `to_id` None for the player to fill."""
    out = {"packages": [], "unresolved": [], "already_there": [], "still_to_gather": []}
    for it in items:
        qty, short = float(it.get("qty") or 0), float(it.get("short") or 0)
        unit = it.get("unit") or ""
        name = it.get("item_name") or ""
        if short > 0:
            out["still_to_gather"].append({"holding_id": it.get("holding_id"),
                                           "item_name": name, "unit": unit,
                                           "qty": short, "label": it.get("label")})
        if qty <= 0:
            continue
        zero = unit.strip().lower() != "scu"
        q = it.get("quality")
        commodity = (f"{qty:g} {unit} {name}" if zero else name) + \
            (f" Q{q}" if q is not None else "")
        row = {"holding_id": it.get("holding_id"), "item_name": name, "unit": unit,
               "qty": qty, "commodity": commodity, "scu": 0.0 if zero else qty,
               "zero_scu": zero, "location": it.get("location"),
               "from_id": it.get("from_id"), "from_name": it.get("from_name"),
               "to_id": dropoff_id, "contract": it.get("label")}
        if row["from_id"] is None:
            out["unresolved"].append(row)
        elif dropoff_id is not None and row["from_id"] == dropoff_id:
            out["already_there"].append(row)
        else:
            out["packages"].append(row)
    return out


def run_total_reward(run: dict) -> float:
    """A run's total payout: the stored total if present, else the sum of its
    per-contract rewards (older blobs may carry only the rewards map)."""
    total = run.get("total_reward")
    if total is not None:
        return float(total)
    rw = run.get("rewards")
    if isinstance(rw, dict):
        return float(sum(v for v in rw.values() if v))
    return 0.0


# ---------------------------------------------------------------------------
# Run clock (cargo run mode). The planner's run time is a NOMINAL model (QT
# distance at a fixed cruise speed + 30 s per jump + STOP_DWELL_S per stop)
# that testers report runs about half of real multi-stop time. The clock is how
# the real time gets measured: the player starts it on undocking, pauses it
# for anything that isn't the run, and run completion closes it. `clock` on the
# run blob = {"segments": [[start_iso, end_iso | None], ...]}; an open last
# segment = running. A completed timed run stores `actual_time_s`, which
# replaces the estimate in every stat (`run_time_s`). Per-stop `arrived_at`
# (watcher position) and `done_at` (cursor passed) stamps ride on the stops so
# the error can later be split into flight vs time at a stop; nothing fits a
# model from them yet (wait for real runs).
# ---------------------------------------------------------------------------

def _iso_ts(s) -> float | None:
    try:
        return datetime.fromisoformat(s).timestamp() if s else None
    except (TypeError, ValueError):
        return None


def run_clock_elapsed_s(clock, now_ts: float) -> float:
    """Seconds the run clock has run: closed segments plus an open one up to
    `now_ts`. Malformed segments count as zero, never negative."""
    total = 0.0
    for seg in (clock or {}).get("segments") or []:
        if not isinstance(seg, (list, tuple)) or len(seg) != 2:
            continue
        a = _iso_ts(seg[0])
        b = _iso_ts(seg[1]) if seg[1] else now_ts
        if a is not None and b is not None and b > a:
            total += b - a
    return total


def run_clock_running(clock) -> bool:
    segs = (clock or {}).get("segments") or []
    return bool(segs) and segs[-1][1] is None


def run_clock_apply(clock, action: str, now_iso: str) -> dict:
    """`start` opens a segment (start and resume are the same act), `pause`
    closes the open one. Idempotent both ways: a double-tap is a no-op."""
    segs = [list(s) for s in ((clock or {}).get("segments") or [])]
    running = bool(segs) and segs[-1][1] is None
    if action == "start" and not running:
        segs.append([now_iso, None])
    elif action == "pause" and running:
        segs[-1][1] = now_iso
    elif action not in ("start", "pause"):
        raise ValueError(f"unknown clock action {action!r}")
    return {"segments": segs}


def run_clock_view(clock, now_ts: float) -> dict:
    return {"running": run_clock_running(clock),
            "elapsed_s": round(run_clock_elapsed_s(clock, now_ts), 1),
            "started": bool((clock or {}).get("segments"))}


# A clocked time this far under the estimate is a clock started late (at the
# last stop, say), not a fast run: the model UNDER-estimates. Counting it would
# skew the median and could post a bogus aUEC/hour org record.
RUN_CLOCK_MIN_S = 120.0
RUN_CLOCK_MIN_FRACTION = 0.25


def run_clock_counts(clocked_s: float, est_s) -> bool:
    return clocked_s >= max(RUN_CLOCK_MIN_S, RUN_CLOCK_MIN_FRACTION * float(est_s or 0))


def run_time_s(run: dict) -> float:
    """The time a completed run took: its clocked time when it was timed, else
    the planner's estimate (all runs before the clock, and untimed ones)."""
    actual = run.get("actual_time_s")
    if actual:
        return float(actual)
    return float(run.get("total_time_s") or 0)


def run_time_ratio(runs):
    """Median clocked ÷ estimated time over the timed runs, and how many there
    were — the planner's error as measured, and the seed of any later
    calibration. Median, because a pilot who forgot to pause is in the sample."""
    ratios = sorted(float(r["actual_time_s"]) / float(r["total_time_s"])
                    for r in runs
                    if r.get("actual_time_s") and r.get("total_time_s"))
    if not ratios:
        return None, 0
    n = len(ratios)
    med = ratios[n // 2] if n % 2 else (ratios[n // 2 - 1] + ratios[n // 2]) / 2
    return round(med, 2), n


def derive_run_stats(runs) -> dict:
    """Headline hauling analytics over a member's completed runs: totals plus the
    overall aUEC/hour (reward ÷ run time). Pure derivation over the stored blobs;
    runs predating reward/time capture contribute 0 and are simply diluted. Run
    time is the clocked time where a run was timed (`run_time_s`)."""
    total_reward = total_scu = total_dist = total_time = 0.0
    for run in runs:
        total_reward += run_total_reward(run)
        total_scu += packages_scu(run_packages(run))
        total_dist += float(run.get("total_distance_m") or 0)
        total_time += run_time_s(run)
    per_hr = (total_reward / (total_time / 3600.0)) if total_time > 0 else None
    ratio, timed = run_time_ratio(runs)
    return {
        "num_runs": len(runs),
        "total_reward": round(total_reward, 2),
        "total_scu": round(total_scu, 2),
        "total_distance_m": round(total_dist, 2),
        "total_time_s": round(total_time, 2),
        "auec_per_hour": round(per_hr, 2) if per_hr is not None else None,
        "timed_runs": timed,
        "time_ratio": ratio,
    }


def _run_rate(run: dict):
    """A run's aUEC/hour, or None when it lacks a positive reward+time to derive one."""
    reward = run_total_reward(run)
    t = run_time_s(run)
    return (reward / (t / 3600.0)) if (reward > 0 and t > 0) else None


def derive_run_record(run: dict, prior_runs) -> dict:
    """Which org-wide hauling records a just-completed `run` set against every
    `prior_run` (all other completed runs, org-wide). Returns
    `{"total": auec, "rate": auec_per_hour}` with a key present only when this run
    *strictly* beats an established prior best on that metric — the very first
    qualifying run doesn't count as a record (there's nothing to beat), so the
    channel isn't pinged for a lone haul. Pure derivation over the stored blobs."""
    out: dict = {}
    reward = run_total_reward(run)
    prior_rewards = [r for r in (run_total_reward(p) for p in prior_runs) if r > 0]
    if reward > 0 and prior_rewards and reward > max(prior_rewards):
        out["total"] = reward
    rate = _run_rate(run)
    prior_rates = [r for r in (_run_rate(p) for p in prior_runs) if r]
    if rate is not None and prior_rates and rate > max(prior_rates):
        out["rate"] = rate
    return out


def derive_quick_picks(nav: NavData, runs, limit: int = 12) -> dict:
    """Frequency-ranked data-entry priors from a member's completed runs: the
    lanes (from->to) they haul most, the commodities they carry (with the SCU
    amount they most often book), and the ships they run. Feeds the planner's
    quick-picks so repeat hauls re-enter in a couple of clicks. Pure derivation
    over the persisted run blobs — names are resolved against the live catalog."""
    lane_ct, ship_ct = {}, {}
    commodity_ct, commodity_scu = {}, {}
    for run in runs:
        ship = (run.get("ship") or "").strip()
        if ship:
            ship_ct[ship] = ship_ct.get(ship, 0) + 1
        for p in run_packages(run):
            fid, tid = p.get("from_id"), p.get("to_id")
            if fid is not None and tid is not None:
                lane_ct[(int(fid), int(tid))] = lane_ct.get((int(fid), int(tid)), 0) + 1
            name = (p.get("commodity") or "").strip()
            if name:
                commodity_ct[name] = commodity_ct.get(name, 0) + 1
                scu = p.get("scu") or p.get("group_scu")
                if scu:
                    by = commodity_scu.setdefault(name, {})
                    by[float(scu)] = by.get(float(scu), 0) + 1

    lanes = []
    for (fid, tid), ct in sorted(lane_ct.items(), key=lambda kv: (-kv[1], kv[0])):
        fn, tn = _poi_name(nav, fid), _poi_name(nav, tid)
        if fn is None or tn is None:
            continue                       # a POI that no longer resolves — skip
        lanes.append({"from_id": fid, "from_name": fn, "to_id": tid,
                      "to_name": tn, "count": ct})
        if len(lanes) >= limit:
            break

    commodities = []
    for name, ct in sorted(commodity_ct.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]:
        scu = None
        by = commodity_scu.get(name)
        if by:                             # the SCU amount most often booked for it
            scu = max(by.items(), key=lambda kv: (kv[1], kv[0]))[0]
        commodities.append({"commodity": name, "count": ct, "scu": scu})

    ships = [{"ship": s, "count": c}
             for s, c in sorted(ship_ct.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
    return {"lanes": lanes, "commodities": commodities, "ships": ships}


# ---------------------------------------------------------------------------
# Trade-route planner (#21): best-single-trade ranking.
#
# The building block under every planning mode: given live per-terminal prices,
# find the most profitable buy->sell pairs for a commodity across the map. A
# "trade" is buy commodity C at terminal A, sell at terminal B (B pays more than
# A charges). Ranked by margin (profit/SCU) or, once ship capacity + the QT leg
# are folded in, by throughput (profit/hour) — the number a trader actually
# optimizes. Reuses travel_cost + _leg_time_s verbatim; surfaced directly as
# manual-mode suggestions and as the seed set for the multi-leg solver (step 3).
# ---------------------------------------------------------------------------

# Cap on buy->sell pairs we cost a QT leg for. Pairs are pre-ranked by margin and
# only the richest are priced for travel, keeping the ranking cheap without
# dropping a realistic best-per-hour trade (high throughput needs margin too).
_TRADE_TRAVEL_BUDGET = 400


# ---------------------------------------------------------------------------
# Cargo container sizing (#46)
#
# A commodity kiosk sells in BOXES, not in loose SCU: you pick a container size
# and a count, so the purchasable quantities are the multiples of that size.
# Planning a flat "505 SCU" quietly assumes 1 SCU boxes — 505 of them, which a
# player who is hand-loading (freight elevator, no auto-load) has to move one at
# a time. The same 505 is 21 boxes at 24 SCU for one SCU less.
#
# So every fill gets a container `mode` (best/fill/fewest) or an exact pinned
# size, travelling as one `box_policy`. `loading` only picks the DEFAULT mode —
# a kiosk that stows the hold for you argues for the fullest fill, moving the
# boxes yourself argues for the balanced pick — and never gates the choice.
#
# It can't gate it, because loading is a property of one END of a leg, not of a
# run: buying where a station auto-loads says nothing about unloading at a
# surface outpost by hand. A run that auto-loads at the pickup and hand-unloads
# at the drop still wants few boxes, so 'auto' must not mean 'don't ask' (it
# used to, and quietly committed those runs to 505 × 1 SCU containers).
#
# Availability is EVIDENCE-ONLY, never inferred. Not every commodity is offered
# in every size and no feed we have says which (UEX carries prices and flags,
# the wiki only documents that the seven sizes exist). Two kinds of evidence
# exist and only one can rule a size out:
#   - the box_size the watcher captures per transaction (#41 §6) — confirms a
#     size is sold, can never prove one isn't;
#   - a member standing at the kiosk reporting what the menu offered (#46
#     follow-up) — a direct negative observation, which CAN rule one out.
# Only the second feeds `container_availability`. Reported-absent sizes drop out
# of the PICK pool; every size still renders in the options list, because the
# player at the terminal outranks a report that may predate a patch.
# ---------------------------------------------------------------------------

CONTAINER_SIZES = (1, 2, 4, 8, 16, 24, 32)   # SCU per box, kiosk-selectable
LOADING_MODES = ("auto", "hand")
# What a hand-loading player is optimizing when the sizes disagree:
#   best   — the marginal-rate pick below: nearly the fullest hold, far fewer boxes
#   fill   — most SCU aboard, whatever the box count (usually 1 SCU containers)
#   fewest — fewest boxes to move, whatever the load costs
# Plus an exact pinned size, which overrides the mode entirely.
BOX_MODES = ("best", "fill", "fewest")

# Hand-load trade rate: how many boxes a step up in container size must save to
# justify giving up one SCU of load. At 1.0, dropping 505 SCU to 504 to go from
# 505 boxes to 21 is an easy yes, while dropping a further 24 SCU to save only 6
# more boxes is a no. Deliberately a pure exchange rate, not a time value: we
# have no measured per-box handling time yet (see docs/trade-transaction-capture.md
# §6), and inventing one would silently re-rank routes on a guess.
_BOXES_PER_SCU = 1.0


def box_fit(scu, size: int) -> tuple[int, int]:
    """(box count, SCU actually loaded) when a target load is bought in `size`
    boxes. Rounds DOWN — the kiosk sells whole boxes and overshooting the hold
    isn't an option."""
    scu = int(scu or 0)
    if size <= 0 or scu <= 0:
        return 0, 0
    count = scu // size
    return count, count * size


def pack_exact(scu) -> list[dict]:
    """Fewest boxes that sum to EXACTLY `scu`, as [{size, count}] largest-first —
    the mixed-size fill, bought as one purchase per size at the same kiosk.

    Greedy largest-first is provably optimal for this denomination set: by
    Kozen-Zaks the smallest counterexample of a greedy coin system, if one
    exists, is below the sum of the two largest coins (24 + 32 = 56), and an
    exhaustive DP check over that range finds none (test_nav_core covers it)."""
    scu = int(scu or 0)
    out = []
    for size in sorted(CONTAINER_SIZES, reverse=True):
        count, loaded = box_fit(scu, size)
        if count:
            out.append({"size": size, "count": count})
            scu -= loaded
    return out


def container_availability(reports) -> dict[str, dict[int, bool]]:
    """Fold container-availability reports into `{commodity_lower: {size: bool}}`
    — True = a member saw that size on the kiosk, False = a member stood there
    and it was NOT offered. Newest report per (commodity, size) wins.

    Keyed per COMMODITY, not per terminal: which container sizes a commodity is
    sold in looks like a property of the commodity (fixed per game patch), so one
    member's observation teaches the whole org everywhere. The reports keep their
    poi_id anyway, so this can be re-keyed to per-terminal without losing data if
    that assumption ever proves wrong."""
    out: dict[str, dict[int, bool]] = {}
    for r in sorted(reports or (), key=lambda r: r.get("created") or 0):
        name = (r.get("commodity") or "").strip().lower()
        size = int(r.get("size") or 0)
        if not name or size not in CONTAINER_SIZES:
            continue
        out.setdefault(name, {})[size] = bool(r.get("available"))
    return out


def allowed_container_sizes(availability, commodity) -> tuple[int, ...]:
    """The sizes a fill may be planned in: everything except those a member has
    reported absent for this commodity. Unknown counts as allowed — absence of
    evidence is not evidence of absence, and over-restricting the pool would
    silently shrink loads on nothing but a gap in reporting."""
    known = (availability or {}).get((commodity or "").strip().lower()) or {}
    return tuple(s for s in CONTAINER_SIZES if known.get(s) is not False)


def box_options(scu, sizes=None) -> list[dict]:
    """Every container size costed for a target load, largest box first:
    {size, boxes, scu, short}. `short` is the SCU given up to that size.
    `sizes` restricts which are costed (default: all)."""
    target = int(scu or 0)
    pool = CONTAINER_SIZES if sizes is None else sizes
    out = []
    for size in sorted(pool, reverse=True):
        count, loaded = box_fit(target, size)
        if count:
            out.append({"size": size, "boxes": count, "scu": loaded,
                        "short": target - loaded})
    return out


def _box_frontier(options: list[dict]) -> list[dict]:
    """The Pareto-efficient container sizes for a load — those no other size
    beats on BOTH fill and box count — richest fill first. Sizes that carry less
    in more boxes are strictly worse and never worth showing as the pick."""
    ranked = sorted(options, key=lambda o: (-o["scu"], o["boxes"]))
    front, best_boxes = [], None
    for o in ranked:
        if best_boxes is None or o["boxes"] < best_boxes:
            front.append(o)
            best_boxes = o["boxes"]
    return front


def best_box_size(scu, mode="best", pin=None, sizes=None) -> dict | None:
    """The container size to actually buy a hand-loaded fill in, as one of the
    `box_options` rows (None when there's nothing to load). `sizes` restricts the
    pool to what's believed available; `pin` forces an exact size when it fits.

    `mode`:
      fill   — the fullest hold, box count be damned (usually 1 SCU containers),
      fewest — the fewest boxes to move, load be damned,
      best   — the marginal-rate walk: step down the Pareto frontier from the
               fullest hold while each step's boxes-saved-per-SCU-given-up clears
               `_BOXES_PER_SCU`.

    'best' exists because a percentage fill floor misbehaves at both ends: 98%
    would reject 3 × 32 SCU boxes for a 100 SCU hold (96 SCU) in favour of 25 × 4,
    while 95% would throw away 25 SCU of a 505 SCU load to save six boxes. The
    marginal rate gets both right — and 'fill'/'fewest' are exactly the two
    extremes it interpolates between, for players who want the end of the range."""
    opts = box_options(scu, sizes=sizes)
    if not opts:
        return None
    if pin:
        for o in opts:
            if o["size"] == pin:
                return o
        # Pinned size unavailable or too big for the load — fall through to the
        # mode rather than refusing to plan. `box_plan` flags it so the UI can say
        # so; silently planning the pinned size at 0 boxes would be worse.
    front = _box_frontier(opts)
    if mode == "fill":
        return front[0]
    if mode == "fewest":
        return front[-1]
    best = front[0]
    for cand in front[1:]:
        given_up = best["scu"] - cand["scu"]
        saved = best["boxes"] - cand["boxes"]
        if given_up <= 0 or saved / given_up >= _BOXES_PER_SCU:
            best = cand
    return best


def box_plan(scu, mode="best", pin=None, availability=None, commodity=None) -> dict | None:
    """The full container picture for a load: the size to buy it in, what that
    costs in fill, every alternative, and the mixed-size purchase that hits the
    target exactly. None when there's nothing to load.

    {size, boxes, scu, short, target, mode, options: [...], exact: {boxes, mix}}
    — `target` is the pre-container load, kept so a mid-run resize can re-fit
    against the original ask rather than against an already-snapped figure.

    Every size appears in `options`, each annotated `known` (True = a member
    confirmed it on the kiosk, False = a member found it absent, missing =
    nobody's looked). Reported-absent sizes are excluded from the PICK but never
    from the list: the player standing at the terminal is the authority, and a
    stale report must not hide a size that's actually there."""
    target = int(scu or 0)
    known = (availability or {}).get((commodity or "").strip().lower()) or {}
    pool = allowed_container_sizes(availability, commodity) if availability else None
    pick = best_box_size(target, mode=mode, pin=pin, sizes=pool)
    if pick is None:
        # Every believed-available size is bigger than the load; the kiosk still
        # sells 1 SCU boxes, so fall back to the unrestricted pool.
        pick = best_box_size(target, mode=mode, pin=pin)
    if pick is None:
        return None
    plan = dict(pick)
    plan["target"] = target
    plan["mode"] = mode if mode in BOX_MODES else "best"
    if pin:
        plan["pin"] = pin
        if pick["size"] != pin:
            plan["pin_unfit"] = True      # asked-for size doesn't fit this load
    plan["options"] = [
        (o | {"known": known[o["size"]]}) if o["size"] in known else o
        for o in box_options(target)
    ]
    if plan["short"]:
        mix = pack_exact(target)
        plan["exact"] = {"boxes": sum(m["count"] for m in mix), "mix": mix}
    return plan


# What each loading method makes a sensible STARTING point — not a limit. The
# kiosk stowing your hold argues for the fullest fill; moving the boxes yourself
# argues for the balanced pick. Either can be overridden, because `loading` is a
# property of ONE END of a leg: buying where a kiosk auto-loads says nothing
# about unloading at a surface outpost by hand, and a run with a hand-unload at
# the far end wants few boxes no matter how they got aboard (user, 2026-08-09).
_LOADING_DEFAULT_MODE = {"auto": "fill", "hand": "best"}


def box_policy(loading="auto", mode=None, pin=None, availability=None) -> dict:
    """The container-sizing policy for one solve. Always returns a policy: every
    fill is bought in boxes of *some* size, so the only question is which, and
    'auto-load' answers 'the fullest' rather than 'don't ask'.

    `mode` None takes the loading method's default (`fill` for auto, `best` for
    hand) — which is why auto-load still plans the maximum fill it always did,
    now with the box breakdown stated instead of implied."""
    return {"mode": mode if mode in BOX_MODES else _LOADING_DEFAULT_MODE.get(loading, "fill"),
            "pin": pin if pin in CONTAINER_SIZES else None,
            "availability": availability or {}}


def plan_box_load(scu, box, commodity=None) -> dict | None:
    """Apply a `box_policy` to a target load. None (no policy, or nothing to
    load) means the load stands as-is."""
    if not box or int(scu or 0) <= 0:
        return None
    return box_plan(scu, mode=box.get("mode", "best"), pin=box.get("pin"),
                    availability=box.get("availability"), commodity=commodity)


def _clamp_scu(capacity, supply, demand):
    """SCU actually movable on a trade: your hold, capped by what's for sale and
    what the buyer will take. Supply/demand of 0 means unknown (UEX often lacks
    live stock), so it doesn't clamp — only positive figures do. Returns None when
    capacity is unset."""
    scu = float(capacity) if capacity else None
    if scu is None:
        return None
    for lim in (supply, demand):
        if lim and lim > 0:
            scu = min(scu, float(lim))
    return scu


def trade_return_pct(buy_price, profit_per_scu):
    """Return on capital for one buy->sell trade, as a percent: what the aUEC
    you tie up earns you. profit / cost, NOT profit / revenue — capital is the
    binding constraint in trading, so 'I turned 100k into 163k' is the number a
    trader acts on (#43).

    Deliberately computed from PRICES, not from the costed totals: both profit
    and cost scale with SCU, so the ratio is identical at any load size. That
    makes it well-defined before a hold size, a budget or a supply cap is known,
    and immune to the zero-SCU edge. None when there's no capital at risk — a
    held leg's cargo is already paid for, so its return isn't this leg's to
    claim."""
    if not buy_price or buy_price <= 0 or profit_per_scu is None:
        return None
    return round(100.0 * profit_per_scu / buy_price, 1)


def _trade_row(name, src, dst, margin, capacity_scu, budget=None,
               box=None) -> dict:
    """A single buy->sell trade record (no travel yet) from a buy price point
    `src` and sell price point `dst`. Travel fields (distance/eta/via_gate) and
    profit_per_hour are filled by the caller when a route/leg is costed. When
    `capacity_scu` is given, max_scu clamps to available supply/demand and the
    profit/cost totals follow. `budget` (aUEC on hand) further clamps the load so
    buy_cost never exceeds what the player can afford — trades are sequential, so
    the binding capital constraint is one hold-fill at a time. `*_updated_at` carry
    each side's UEX scrape time (unix s) for freshness badges.

    `box` (#46) is the container policy (`box_policy`, None = auto-load). Under
    one, the load is snapped down to a whole number of containers and the row's
    `box` carries the container plan; profit/cost follow the snapped figure, so
    the solver ranks on what the player can really buy rather than on a fill
    that only exists as 1 SCU boxes."""
    row = {
        "commodity": name,
        "buy_terminal_id": src.get("terminal_id"), "buy_terminal": src.get("terminal"),
        "buy_poi_id": src.get("poi_id"), "buy_system": src.get("system"),
        "sell_terminal_id": dst.get("terminal_id"), "sell_terminal": dst.get("terminal"),
        "sell_poi_id": dst.get("poi_id"), "sell_system": dst.get("system"),
        "buy_price": int(src["buy"]), "sell_price": int(dst["sell"]),
        "profit_per_scu": margin,
        "return_pct": trade_return_pct(int(src["buy"]), margin),   # #43
        "supply_scu": src.get("scu_buy") or 0,
        "demand_scu": dst.get("scu_sell_stock") or 0,
        # Org stock overlay: the supply/demand figure above is a member's
        # stated shelf maximum, not the UEX scrape (stock_supply_caps).
        "supply_src": ("org" if src.get("supply_capped") else None),
        "demand_src": ("org" if dst.get("demand_capped") else None),
        # Per-side stamps: an org-overlaid side (#39 slice 0) carries its own
        # observation time; otherwise both fall back to the row's scrape time.
        "buy_updated_at": src.get("buy_updated_at") or src.get("updated_at"),
        "sell_updated_at": dst.get("sell_updated_at") or dst.get("updated_at"),
        "buy_src": src.get("buy_src"), "sell_src": dst.get("sell_src"),
        "distance_m": None, "eta_s": None, "cross_system": None, "via_gate": None,
        "max_scu": None, "trade_profit": None, "buy_cost": None, "profit_per_hour": None,
        "box": None,
    }
    max_scu = _clamp_scu(capacity_scu, row["supply_scu"], row["demand_scu"])
    if max_scu and budget and row["buy_price"] > 0:
        max_scu = min(max_scu, math.floor(budget / row["buy_price"]))
    if max_scu:
        # Snap LAST: the container fit is judged against the load that survived
        # every other cap (hold, supply, demand, budget), never against the raw
        # hold size — buying 3 × 32 SCU when the shelf holds 70 is not a plan.
        _set_trade_load(row, int(max_scu), margin, box=box)
    return row


def _set_trade_load(row: dict, scu: int, margin: int, *, box=None) -> dict:
    """Write a load size onto a trade row, applying the container policy and
    re-deriving everything that scales with it. The one place a row's SCU is set,
    so a hand-loaded plan can never quote a fill its boxes can't reach."""
    scu = int(scu or 0)
    if scu <= 0:
        row["max_scu"] = row["trade_profit"] = row["buy_cost"] = None
        row["box"] = None
        return row
    plan = plan_box_load(scu, box, row.get("commodity"))
    if plan:
        scu = plan["scu"]
    row["max_scu"] = scu
    row["trade_profit"] = int(round(margin * scu))
    row["buy_cost"] = int(round(row["buy_price"] * scu))
    row["box"] = plan
    return row


def rank_trades(nav: NavData, prices, *, commodity=None, system=None,
                capacity_scu=None, min_margin=0, min_return_pct=None,
                limit=50, sort="auto", box=None,
                budget=None, max_age_s=None, now_ts=None, t_ref=None,
                supply_caps=None, demand_caps=None) -> list[dict]:
    """Best buy->sell trades over the live price feed, richest first.

    `prices` is the resolved per-terminal price list (the shape /api/trade/prices
    emits: commodity, terminal_id, terminal, system, poi_id, buy, sell, scu_buy,
    scu_sell_stock). For each commodity we pair every terminal that sells it *to*
    you (a `buy` price) with every terminal that buys it *from* you (a `sell`
    price) at a positive margin, then cost the QT leg between the two POIs.

    Filters: `commodity` (one name), `system` (both ends in-system — no gate hop),
    `min_margin` (an aUEC/SCU floor — an absolute spread, NOT a percentage) and
    `min_return_pct` (#43, the percentage floor: return on capital). The two
    answer different questions and both apply: 500 aUEC/SCU on a cheap commodity
    is a huge return on little capital, while the same spread on Quantanium is
    noise. `capacity_scu` (usable SCU) enables the
    throughput fields (max_scu, trade_profit, buy_cost, profit_per_hour), and
    a `box` policy (#46) sizes those to whole cargo containers. `sort`:
      "margin"    — profit per SCU (needs no capacity or travel),
      "per_hour"  — trade_profit / leg time (needs capacity; travel-priced),
      "return"    — return on capital (#43; needs neither capacity nor travel),
      "auto"      — per_hour when capacity is given, else margin.
    Returns up to `limit` trade dicts."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    now = now_ts if now_ts is not None else time.time()
    cnorm = (commodity or "").strip().lower()

    # bucket price points per commodity: buy-side (sells to you) / sell-side.
    buyers: dict[str, list] = {}
    sellers: dict[str, list] = {}
    for p in prices:
        name = p.get("commodity")
        if not name or (cnorm and name.strip().lower() != cnorm):
            continue
        if system and p.get("system") != system:
            continue
        # Freshness is judged per side: an org-overlaid buy price (#39 slice 0)
        # can rescue a point whose sell-side scrape has gone stale, and vice
        # versa — the sides are independent observations.
        # Org stock overlay: the board sizes to member-observed shelf maxima
        # too, or it and the planner would disagree about the best trade.
        if p.get("buy") and _price_fresh(p, max_age_s, now, side="buy"):
            buyers.setdefault(name, []).append(
                _cap_price_point(p, supply_caps, "scu_buy", "supply_capped")
                if supply_caps else p)
        if p.get("sell") and _price_fresh(p, max_age_s, now, side="sell"):
            sellers.setdefault(name, []).append(
                _cap_price_point(p, demand_caps, "scu_sell_stock", "demand_capped")
                if demand_caps else p)

    # positive-margin candidate pairs (cheap — no travel cost yet).
    cand = []
    for name, srcs in buyers.items():
        dsts = sellers.get(name)
        if not dsts:
            continue
        for src in srcs:
            for dst in dsts:
                if src.get("poi_id") == dst.get("poi_id"):
                    continue                      # same dock — not a trade
                margin = int(dst["sell"]) - int(src["buy"])
                if margin <= 0 or margin < min_margin:
                    continue
                if min_return_pct:                # #43 percentage floor
                    ret = trade_return_pct(int(src["buy"]), margin)
                    if ret is None or ret < min_return_pct:
                        continue
                cand.append((margin, name, src, dst))
    cand.sort(key=lambda c: -c[0])

    want_hour = bool(capacity_scu) and sort in ("per_hour", "auto")   # 'return' needs no travel
    window = cand[:_TRADE_TRAVEL_BUDGET] if want_hour else cand[:max(limit, 1)]

    out = []
    for margin, name, src, dst in window:
        row = _trade_row(name, src, dst, margin, capacity_scu, budget=budget,
                         box=box)
        if want_hour:
            sp, dp = nav.pois.get(src.get("poi_id")), nav.pois.get(dst.get("poi_id"))
            if sp is not None and dp is not None:
                leg = travel_cost(nav, sp, dp, t_ref)
                row["distance_m"] = leg["distance_m"]
                row["cross_system"] = leg["cross_system"]
                row["via_gate"] = leg["via_gate"]
                row["eta_s"] = leg_eta_s(leg)
                if row["eta_s"] and row["trade_profit"] is not None:
                    hours = (row["eta_s"] + STOP_DWELL_S) / 3600.0
                    if hours > 0:
                        row["profit_per_hour"] = int(round(row["trade_profit"] / hours))
        out.append(row)

    keyfn = {
        "margin": lambda r: r["profit_per_scu"],
        # Return with a budget = the multiple on the bankroll (#44 fix): the
        # denominator is the constant max spend, so ranking reduces to the run's
        # profit and a fat % on pocket change stops topping the board. Without a
        # budget the raw price ratio stands (no honest bankroll to divide by).
        "return": (lambda r: (r["trade_profit"] if r["trade_profit"] is not None else -1)) if budget
                  else (lambda r: (r["return_pct"] if r["return_pct"] is not None else -1)),
        "per_hour": lambda r: (r["profit_per_hour"] if r["profit_per_hour"] is not None else -1),
    }.get(sort)
    if keyfn is None:                             # "auto"
        keyfn = ((lambda r: (r["profit_per_hour"] if r["profit_per_hour"] is not None else -1))
                 if want_hour else (lambda r: r["profit_per_scu"]))
    out.sort(key=lambda r: -keyfn(r))
    return out[:limit]


# ---------------------------------------------------------------------------
# Trade-route planner (#21) step 3: multi-leg solver.
#
# Choosing WHICH buy/sell pairs to include (not just ordering a fixed set) makes
# this an orienteering/prize-collecting problem — strictly harder than the cargo
# planner's fixed-package ordering. v1 uses the recommended heuristic: rank single
# trades (rank_trades' pairs), greedily chain the best per-hour continuation from
# the current position, and multi-start from each of the top seeds to escape the
# myopic local optimum. Each leg fills the hold with one commodity and empties it
# at the sell, so capacity stays a scalar and travel_cost is reused verbatim.
# ---------------------------------------------------------------------------

_TRADE_RESTARTS = 6           # greedy re-seeds (unforced + top-N forced first legs)


def _start_ref(start: Poi | None) -> dict | None:
    if start is None:
        return None
    return {"id": start.id, "name": start.name, "system": start.system}


def _dist_of(leg) -> float:
    return (leg["distance_m"] or 0.0) if leg else 0.0


def _price_fresh(p, max_age_s, now, side=None) -> bool:
    """Whether a price point is fresh enough to plan on. `side` checks that
    side's own stamp when an org overlay refreshed it (#39 slice 0), falling
    back to the row-level scrape time. When `max_age_s` is set,
    a point older than that — or one with no scrape timestamp at all (we can't
    vouch for it) — is dropped."""
    if not max_age_s:
        return True
    ts = (side and p.get(f"{side}_updated_at")) or p.get("updated_at")
    return ts is not None and (now - ts) <= max_age_s


# Commodity legality filter (#42). UEX flags contraband per commodity
# (`is_illegal` — 18 of 204: WiDoW, SLAM, Altruciatoxin, Osoian Hides…), and
# running it is a different game: better margins, but scans, CrimeStat and
# monitored airspace. Some pilots want it out of every plan, some want nothing
# else, so it's a three-way filter rather than a checkbox.
#
# A preference, not a physical constraint — so, like avoid_poi_ids and unlike
# exclude_poi_ids (#34), it filters what you newly *buy* and never touches a
# held-cargo sell leg. Switching to LEGAL mid-run must not strand the WiDoW
# already in your hold with no buyer; you finish the run you started.
TRADE_LEGALITY = ("any", "legal", "illicit")

# Plan-time mixed loads (docs/trade-topup.md §PR 2). `single` = one commodity
# per leg, byte-for-byte the pre-mixed behavior; `mixed` = the candidate
# generator fills the hold across several commodities per (buy, sell) POI pair.
# At 2,200 SCU nearly every commodity is supply-capped, so ranking a lane on
# its single best commodity is systematically wrong — a lane with four mediocre
# commodities can beat a lane with one great one. Opt-in: a small hold gains
# nothing (the fill degenerates to the best single commodity, test-pinned).
CARGO_MODES = ("single", "mixed")


def legality_allows(name, mode, illicit) -> bool:
    """Does this commodity pass the legality filter? `illicit` is a set of
    lowered commodity names (the org's copy of UEX `is_illegal`).

    Both degradations are deliberate: a name the feed doesn't list counts as
    legal, so an unknown or newly-added commodity can never vanish from a
    LEGAL-only plan; and with no flags loaded at all, ILLICIT-only matches
    nothing rather than quietly returning the legal market."""
    if mode not in ("legal", "illicit"):
        return True
    return (str(name or "").strip().lower() in illicit) == (mode == "illicit")


def _sell_points(prices, *, max_age_s=None, now_ts=None, system=None, names=None,
                 demand_caps=None) -> dict[str, list]:
    """Every fresh sell-side price point, by commodity name — where a commodity
    can be sold and for how much. Shared by the trade planner (the sell end of
    each buy->sell pair) and sell mode (plan_sell_route), so both judge sell
    prices the same way: per-side freshness (#39 slice 0) and the org demand
    overlay (`demand_caps`, member-stated maxima replacing the feed's figure).
    `names` restricts to those commodities (exact feed names). No legality
    filter on purpose: it's a buy-side preference, and held cargo always keeps
    its buyers (see TRADE_LEGALITY)."""
    now = now_ts if now_ts is not None else time.time()
    want = set(names) if names is not None else None
    out: dict[str, list] = {}
    for p in prices:
        name = p.get("commodity")
        if not name or (want is not None and name not in want):
            continue
        if system and p.get("system") != system:
            continue
        if p.get("sell") and _price_fresh(p, max_age_s, now, side="sell"):
            out.setdefault(name, []).append(
                _cap_price_point(p, demand_caps, "scu_sell_stock", "demand_capped")
                if demand_caps else p)
    return out


def _trade_candidates(prices, capacity_scu, *, system=None, commodities=None,
                      budget=None, max_age_s=None, now_ts=None,
                      legality="any", illicit=frozenset(), min_return_pct=None,
                      avoid_poi_ids=frozenset(), avoid_pairs=frozenset(),
                      avoid_buys=frozenset(), avoid_sells=frozenset(),
                      exclude_poi_ids=frozenset(), box=None,
                      supply_caps=None, demand_caps=None) -> list[dict]:
    """Every movable positive-margin buy->sell trade (no travel yet), richest
    total-profit first — the pool the greedy chain draws from. `commodities` (a
    name set) restricts to filtered mode; `legality` + `illicit` filter
    contraband in or out (#42, orthogonal to `commodities` — both apply);
    `min_return_pct` drops trades whose return on capital is below the player's
    floor (#43); `box` (#46, a `box_policy`) sizes each fill to whole cargo
    containers; `system` keeps both ends in-system.
    `budget` caps each load to what the player can afford; `max_age_s` drops price
    points older than that (stale-data opt-out). `avoid_poi_ids` drops any trade
    that buys or sells at a warned POI (a camped station); `avoid_pairs` (a set of
    frozenset({buy_poi, sell_poi})) drops the exact snared lane — both from the
    pirate danger board (#24). `avoid_buys` / `avoid_sells` (sets of
    (poi_id, commodity_lower), from stock reports) each drop only their own side:
    a terminal a member found out of stock still *sells* fine, and one that
    stopped buying (no demand) still *buys* fine.

    `exclude_poi_ids` (#34) is the *physical* exclusion — stops this ship can't
    use at all (a Hull-C at a surface outpost it cannot land on). It reads like
    `avoid_poi_ids` here but the two are not interchangeable: danger avoidance is
    a preference the solver may override to offload sunk cargo, while an
    unusable stop is never an option. See replan_trade_route.

    `supply_caps`/`demand_caps` (the org stock overlay, stock_supply_caps):
    member-stated shelf maxima that replace the feed's supply/demand figures
    per (poi, commodity) side — the fill sizes to what a member really found,
    so a short shelf stops winning the ranking on phantom volume."""
    now = now_ts if now_ts is not None else time.time()
    cset = {c.strip().lower() for c in commodities} if commodities else None
    buyers: dict[str, list] = {}
    for p in prices:
        name = p.get("commodity")
        if not name or (cset and name.strip().lower() not in cset):
            continue
        if not legality_allows(name, legality, illicit):
            continue
        if system and p.get("system") != system:
            continue
        # Freshness is judged per side: an org-overlaid buy price (#39 slice 0)
        # can rescue a point whose sell-side scrape has gone stale, and vice
        # versa — the sides are independent observations.
        if p.get("buy") and _price_fresh(p, max_age_s, now, side="buy"):
            buyers.setdefault(name, []).append(
                _cap_price_point(p, supply_caps, "scu_buy", "supply_capped")
                if supply_caps else p)
    # Only commodities with a buy side matter here, and buyers already passed
    # the legality filter — so the shared sell-side pass needs no legality.
    sellers = _sell_points(prices, max_age_s=max_age_s, now_ts=now, system=system,
                           names=buyers.keys(), demand_caps=demand_caps)
    rows = []
    for name, srcs in buyers.items():
        key = name.strip().lower()
        for dst in sellers.get(name, ()):
            for src in srcs:
                sid, did = src.get("poi_id"), dst.get("poi_id")
                if sid == did:
                    continue
                if sid in avoid_poi_ids or did in avoid_poi_ids:
                    continue            # a camped buy/sell POI (avoid mode, #24)
                if sid in exclude_poi_ids or did in exclude_poi_ids:
                    continue            # a stop this ship can't use (#34)
                if avoid_buys and (sid, key) in avoid_buys:
                    continue            # reported out of stock — buy side only
                if avoid_sells and (did, key) in avoid_sells:
                    continue            # reported no demand — sell side only
                if avoid_pairs and frozenset((sid, did)) in avoid_pairs:
                    continue            # a snared buy->sell lane (avoid mode, #24)
                margin = int(dst["sell"]) - int(src["buy"])
                if margin <= 0:
                    continue
                if min_return_pct:              # #43 minimum return on capital
                    ret = trade_return_pct(int(src["buy"]), margin)
                    if ret is None or ret < min_return_pct:
                        continue
                row = _trade_row(name, src, dst, margin, capacity_scu,
                                 budget=budget, box=box)
                if row["max_scu"]:            # need a movable quantity to be real
                    rows.append(row)
    rows.sort(key=lambda r: -(r["trade_profit"] or 0))
    return rows


def _commodity_cap(row):
    """A commodity's own movable ceiling at one pair — supply/demand only, never
    the hold (the bundle fill owns the hold). Same rule as _clamp_scu: 0/unknown
    doesn't clamp. None = uncapped."""
    caps = [v for v in (row.get("supply_scu"), row.get("demand_scu")) if v and v > 0]
    return float(min(caps)) if caps else None


def _bundle_fill(rows, capacity_scu, budget, box, key) -> list[tuple]:
    """One greedy fill of the hold across a pair's per-commodity best trades, in
    `key` order. Each lot takes as much as its own supply/demand cap, the
    remaining hold and the remaining budget allow, box-snapped (#46) like any
    other fill. Returns [(row, scu, box_plan)]."""
    hold = float(capacity_scu)
    funds = float(budget) if budget else None
    lots = []
    for r in sorted(rows, key=key):
        if hold < 1:
            break
        cap = _commodity_cap(r)
        take = hold if cap is None else min(hold, cap)
        if funds is not None and r["buy_price"] > 0:
            take = min(take, math.floor(funds / r["buy_price"]))
        take = int(take)
        if take <= 0:
            continue
        plan = plan_box_load(take, box, r["commodity"])
        if plan:
            take = plan["scu"]
        if take <= 0:
            continue
        lots.append((r, take, plan))
        hold -= take
        if funds is not None:
            funds -= take * r["buy_price"]
    return lots


def _lot_view(r, scu, plan) -> dict:
    """One planned co-cargo lot as it rides a bundle leg (`leg.lots`,
    docs/trade-topup.md §PR 2). A superset of the run-mode extras fields so the
    add-as-bought confirm can prefill straight from it, plus the plan economics
    the leg card renders. Note the lot is a PLAN — it only becomes cargo when
    the pilot confirms it at the kiosk (`addcargo`), which keeps PR 1's
    lots-are-actuals invariant intact."""
    margin = r["profit_per_scu"]
    return {
        "commodity": r["commodity"], "scu": scu,
        "buy_price": r["buy_price"], "sell_price": r["sell_price"],
        "profit_per_scu": margin,
        "profit": int(round(margin * scu)),
        "buy_cost": int(round(r["buy_price"] * scu)),
        "return_pct": r.get("return_pct"),
        "supply_scu": r.get("supply_scu") or 0,
        "demand_scu": r.get("demand_scu") or 0,
        "supply_src": r.get("supply_src"), "demand_src": r.get("demand_src"),
        "buy_terminal": r.get("buy_terminal"), "buy_terminal_id": r.get("buy_terminal_id"),
        "sell_terminal": r.get("sell_terminal"), "sell_terminal_id": r.get("sell_terminal_id"),
        "buy_updated_at": r.get("buy_updated_at"), "sell_updated_at": r.get("sell_updated_at"),
        "buy_src": r.get("buy_src"), "sell_src": r.get("sell_src"),
        "box": plan,
    }


def _trade_bundle_candidates(prices, capacity_scu, *, system=None, commodities=None,
                             budget=None, max_age_s=None, now_ts=None,
                             legality="any", illicit=frozenset(), min_return_pct=None,
                             avoid_poi_ids=frozenset(), avoid_pairs=frozenset(),
                             avoid_buys=frozenset(), avoid_sells=frozenset(),
                             exclude_poi_ids=frozenset(), box=None,
                             supply_caps=None, demand_caps=None) -> list[dict]:
    """Mixed-load candidate generator (docs/trade-topup.md §PR 2): one aggregate
    row per (buy POI, sell POI) pair, its hold greedy-filled across every
    commodity that survives the per-lot filters — which is `_trade_candidates`
    itself, so freshness, legality (#42), stock avoids, the return floor (#43)
    and the container policy (#46) all apply per lot with zero duplicated
    filtering. The solver core doesn't change: `_greedy_route` reads
    trade_profit / buy_cost / endpoints, and those carry the BUNDLE totals.

    Fill rule: richest margin/SCU first, each lot capped by its own
    supply/demand and box-snapped. When a budget is set, a second fill ordered
    by return-per-aUEC runs too and the more profitable of the two stands —
    with the wallet binding instead of the hold, margin order can waste capital
    on an expensive commodity a cheaper one out-earns.

    The richest lot's figures are the row's top-level fields (it becomes the
    leg primary); the rest ride as `lots`. The returned pool is a SUPERSET:
    every single-commodity row plus one bundle row per multi-commodity pair —
    a route may still ping-pong one lane with several single fills (more SCU
    over more hops), and the objective decides between that and the one-hop
    bundle. The greedy's used-set consumes every commodity a bundle buys, so
    one shelf never sells twice. A fill that degenerates to one lot emits
    nothing (its single row is already in the pool) — which makes the
    small-hold equivalence obligation structural: with the hold under every
    cap, the mixed pool IS the single pool."""
    singles = _trade_candidates(
        prices, capacity_scu, system=system, commodities=commodities,
        budget=budget, max_age_s=max_age_s, now_ts=now_ts,
        legality=legality, illicit=illicit, min_return_pct=min_return_pct,
        avoid_poi_ids=avoid_poi_ids, avoid_pairs=avoid_pairs,
        avoid_buys=avoid_buys, avoid_sells=avoid_sells,
        exclude_poi_ids=exclude_poi_ids, box=box,
        supply_caps=supply_caps, demand_caps=demand_caps)
    pairs: dict[tuple, dict] = {}
    for r in singles:
        best = pairs.setdefault((r["buy_poi_id"], r["sell_poi_id"]), {})
        cur = best.get(r["commodity"])
        if cur is None or r["profit_per_scu"] > cur["profit_per_scu"]:
            best[r["commodity"]] = r
    rows = list(singles)
    for by_name in pairs.values():
        pool = list(by_name.values())
        fill = _bundle_fill(pool, capacity_scu, budget, box,
                            key=lambda r: -r["profit_per_scu"])
        if budget:
            alt = _bundle_fill(pool, capacity_scu, budget, box,
                               key=lambda r: -(r["profit_per_scu"] / r["buy_price"])
                               if r["buy_price"] > 0 else 0.0)
            if (sum(s * r["profit_per_scu"] for r, s, _ in alt)
                    > sum(s * r["profit_per_scu"] for r, s, _ in fill)):
                fill = alt
        if len(fill) < 2:
            continue          # degenerate: its single row is already in the pool
        fill.sort(key=lambda t: -(t[0]["profit_per_scu"] * t[1]))
        prim, prim_scu, prim_plan = fill[0]
        total_scu = sum(s for _, s, _ in fill)
        total_profit = sum(int(round(r["profit_per_scu"] * s)) for r, s, _ in fill)
        total_cost = sum(int(round(r["buy_price"] * s)) for r, s, _ in fill)
        row = dict(prim)
        # Solver-facing figures are the bundle's: the chain builder, the return
        # accept test and _cost_route's totals all read these three.
        row["max_scu"] = total_scu
        row["trade_profit"] = total_profit
        row["buy_cost"] = total_cost
        row["box"] = prim_plan
        row["return_pct"] = (round(100.0 * total_profit / total_cost, 1)
                             if total_cost > 0 else prim.get("return_pct"))
        # The leg keeps speaking in primary terms (run mode's buy confirm, the
        # low-stock fraction, realized stats) — _cost_route reads this split.
        row["primary"] = {"scu": prim_scu,
                          "profit": int(round(prim["profit_per_scu"] * prim_scu)),
                          "buy_cost": int(round(prim["buy_price"] * prim_scu))}
        row["lots"] = [_lot_view(r, s, p) for r, s, p in fill[1:]]
        rows.append(row)
    rows.sort(key=lambda r: -(r["trade_profit"] or 0))
    return rows


def topup_candidates(prices, free_scu, *, buy_poi_id, sell_poi_id,
                     exclude=frozenset(), max_age_s=None, now_ts=None,
                     legality="any", illicit=frozenset(), min_return_pct=None,
                     avoid_buys=frozenset(), avoid_sells=frozenset(),
                     box=None, limit=8,
                     supply_caps=None, demand_caps=None) -> list[dict]:
    """Mid-run top-up suggestions (docs/trade-topup.md): everything buyable at
    the active leg's buy POI that sells at its sell POI, sized to the FREE
    hold. Same hop as the cargo already aboard, so travel is identical for
    every candidate and richest-profit order IS profit-per-hour order — no
    routing needed. `exclude` (lowered commodity names) drops the primary and
    already-added lots: the kiosk just ran dry on the primary, and more of an
    existing lot belongs on its row. Honors the same per-lot filters as the
    planners — freshness per side, stock-report avoid sets, legality (#42),
    the return floor (#43), the container policy (#46). The run's budget is
    deliberately NOT reapplied: remaining bankroll mid-run is unknowable
    server-side, so rows carry `buy_cost` and the pilot knows their wallet."""
    now = now_ts if now_ts is not None else time.time()
    if not free_scu or free_scu <= 0 or buy_poi_id is None or sell_poi_id is None:
        return []
    srcs: dict[str, dict] = {}
    dsts: dict[str, dict] = {}
    for p in prices:
        name = p.get("commodity")
        if not name or name.strip().lower() in exclude:
            continue
        if not legality_allows(name, legality, illicit):
            continue
        key = name.strip().lower()
        # Best desk per commodity and side at each end: cheapest fresh buy
        # here, richest fresh sell there.
        if (p.get("poi_id") == buy_poi_id and p.get("buy")
                and _price_fresh(p, max_age_s, now, side="buy")
                and not (avoid_buys and (buy_poi_id, key) in avoid_buys)):
            cur = srcs.get(name)
            if cur is None or int(p["buy"]) < int(cur["buy"]):
                srcs[name] = (_cap_price_point(p, supply_caps, "scu_buy",
                                               "supply_capped")
                              if supply_caps else p)
        if (p.get("poi_id") == sell_poi_id and p.get("sell")
                and _price_fresh(p, max_age_s, now, side="sell")
                and not (avoid_sells and (sell_poi_id, key) in avoid_sells)):
            cur = dsts.get(name)
            if cur is None or int(p["sell"]) > int(cur["sell"]):
                dsts[name] = (_cap_price_point(p, demand_caps, "scu_sell_stock",
                                               "demand_capped")
                              if demand_caps else p)
    rows = []
    for name, src in srcs.items():
        dst = dsts.get(name)
        if dst is None:
            continue
        margin = int(dst["sell"]) - int(src["buy"])
        if margin <= 0:
            continue
        if min_return_pct:              # #43 — a floor the run was planned under
            ret = trade_return_pct(int(src["buy"]), margin)
            if ret is None or ret < min_return_pct:
                continue
        row = _trade_row(name, src, dst, margin, free_scu, box=box)
        if row["max_scu"]:
            rows.append(row)
    rows.sort(key=lambda r: -(r["trade_profit"] or 0))
    return rows[:limit]


def refit_stop_lots(prices, free_scu, *, buy_poi_id, sell_poi_id, budget=None,
                    exclude=frozenset(), commodities=None, max_age_s=None,
                    now_ts=None, legality="any", illicit=frozenset(),
                    min_return_pct=None, avoid_buys=frozenset(),
                    avoid_sells=frozenset(), box=None, supply_caps=None,
                    demand_caps=None) -> list[dict]:
    """Re-size a stop's planned co-loads after the primary's ACTUALS land
    (docs/trade-topup.md §PR 2 follow-up): a kiosk that shorted the buy frees
    hold AND capital — the plan-time lots were sized against a budget the
    primary was expected to consume, so a 998k plan that really cost 284k
    leaves 716k the stored lots know nothing about. Same hop, so this is a
    pure re-fill: `topup_candidates` supplies the per-commodity pool (every
    per-lot filter + the stock overlay applied), `_bundle_fill` packs the free
    hold under the REMAINING budget — margin order, with the return-per-aUEC
    refill when the wallet binds, exactly like plan time. Returns lots in
    `_lot_view` shape, richest first, ready to replace the leg's unconfirmed
    `lots`."""
    if not free_scu or free_scu <= 0:
        return []
    pool = topup_candidates(
        prices, int(free_scu), buy_poi_id=buy_poi_id, sell_poi_id=sell_poi_id,
        exclude=exclude, max_age_s=max_age_s, now_ts=now_ts,
        legality=legality, illicit=illicit, min_return_pct=min_return_pct,
        avoid_buys=avoid_buys, avoid_sells=avoid_sells, box=box,
        limit=_TOPUP_REFIT_POOL, supply_caps=supply_caps,
        demand_caps=demand_caps)
    if commodities:
        # A filtered-mode run's plan claims to honor the commodity pick — its
        # auto-refitted lots must too (the manual top-up panel deliberately
        # doesn't: there the pilot IS the filter).
        cset = {c.strip().lower() for c in commodities}
        pool = [r for r in pool
                if (r.get("commodity") or "").strip().lower() in cset]
    fill = _bundle_fill(pool, free_scu, budget, box,
                        key=lambda r: -r["profit_per_scu"])
    if budget:
        alt = _bundle_fill(pool, free_scu, budget, box,
                           key=lambda r: -(r["profit_per_scu"] / r["buy_price"])
                           if r["buy_price"] > 0 else 0.0)
        if (sum(sc * r["profit_per_scu"] for r, sc, _ in alt)
                > sum(sc * r["profit_per_scu"] for r, sc, _ in fill)):
            fill = alt
    fill.sort(key=lambda t: -(t[0]["profit_per_scu"] * t[1]))
    return [_lot_view(r, sc, plan) for r, sc, plan in fill]


_TOPUP_REFIT_POOL = 24   # commodities considered when re-filling a stop


def trade_avoid_sets(warnings) -> tuple[frozenset, frozenset]:
    """Turn active anchored danger warnings (#24) into the two exclusion sets the
    trade solver understands: `avoid_poi_ids` (POIs never to buy/sell at — a camped
    `point` warning's anchor) and `avoid_pairs` (exact snared buy<->sell lanes — a
    `lane` warning's two anchors as a frozenset). A warning missing the anchor(s) it
    needs is board-only intel and contributes nothing. Order-independent; safe on an
    empty/None list."""
    poi_ids, pairs = set(), set()
    for w in warnings or ():
        a, b = w.get("anchor_a_poi"), w.get("anchor_b_poi")
        if w.get("kind") == "lane":
            if a is not None and b is not None and a != b:
                pairs.add(frozenset((a, b)))
        elif a is not None:                     # point (a lane missing an end is inert)
            poi_ids.add(a)
    return frozenset(poi_ids), frozenset(pairs)


def trade_leg_warnings(leg: dict, warnings) -> list[dict]:
    """The active danger warnings (#24) that touch one costed trade leg — for the
    'warn' planner mode's per-leg badges. A `point` warning touches a leg when its
    anchor is the leg's buy or sell POI (loading/unloading at a camped station); a
    `lane` warning touches when its two anchors ARE the leg's buy and sell POIs
    (flying the exact snared lane). Deadliest first. Detecting a snare the leg merely
    flies *past* (between other POIs) is v2 — the straight-line nav model has no
    waypoints to test against."""
    ends = {leg.get("buy_poi_id"), leg.get("sell_poi_id")}
    ends.discard(None)
    hits = []
    for w in warnings or ():
        a, b = w.get("anchor_a_poi"), w.get("anchor_b_poi")
        if w.get("kind") == "lane":
            if a is not None and b is not None and len(ends) == 2 and {a, b} == ends:
                hits.append(w)
        elif a is not None and a in ends:
            hits.append(w)
    rank = {"deadly": 0, "active": 1, "sighted": 2}
    hits.sort(key=lambda w: rank.get(w.get("severity"), 9))
    return hits


def _report_side(r: dict) -> str:
    """A report's trade side; rows written before the demand feature (no `side`)
    are supply-side by construction."""
    return r.get("side") or "supply"


def _stock_avoid_pairs(reports, side) -> frozenset:
    """The (poi_id, commodity_lower) pairs with a fresh `out` report on `side`.
    Only `kind == 'out'` excludes — a 'low' report is a badge, not a routing veto
    (a short shelf / soft market can still be worth the stop). Safe on an
    empty/None list; reports missing a POI anchor or commodity contribute
    nothing."""
    pairs = set()
    for r in reports or ():
        if r.get("kind") != "out" or _report_side(r) != side:
            continue
        pid, name = r.get("poi_id"), r.get("commodity")
        if pid is not None and name:
            pairs.add((pid, name.strip().lower()))
    return frozenset(pairs)


def stock_avoid_buys(reports) -> frozenset:
    """Buy-side exclusion set: terminals members recently found *out of stock*
    (supply-side `out` reports)."""
    return _stock_avoid_pairs(reports, "supply")


def stock_avoid_sells(reports) -> frozenset:
    """Sell-side exclusion set: terminals members recently found *not buying*
    the commodity (demand-side `out` reports)."""
    return _stock_avoid_pairs(reports, "demand")


def _stock_caps(reports, side) -> dict:
    """The org stock overlay's cap map: {(poi_id, commodity_lower): scu} from
    fresh `low` reports carrying a member-stated maximum on `side`. Only rows
    with a positive figure cap — a figure-less low report stays a badge. One
    live row per (poi, commodity, side) by construction, so no merging."""
    caps = {}
    for r in reports or ():
        if r.get("kind") != "low" or _report_side(r) != side:
            continue
        pid, name, scu = r.get("poi_id"), r.get("commodity"), r.get("scu")
        if pid is not None and name and scu and scu > 0:
            caps[(pid, name.strip().lower())] = float(scu)
    return caps


def stock_supply_caps(reports) -> dict:
    """Buy-side sizing caps: a member stood at the kiosk and stated 'this is
    all it had'. The solver believes UEX's supply figure otherwise — which is
    how a 544 SCU shelf kept planning as a 1,888 SCU money-maker: the lane won
    the ranking BECAUSE of volume that didn't exist. Capping the fill re-prices
    the lane at its real size, and the ranking fixes itself — no score penalty,
    no exclusion; a short shelf can still be the best real trade in the system.
    Age-off is the restock probe: when the report expires, one plan over-asks
    at the UEX figure again, and that pilot's next checked buy re-caps it."""
    return _stock_caps(reports, "supply")


def stock_demand_caps(reports) -> dict:
    """Sell-side twin: 'this is all they'd take'. Caps the demand clamp only —
    a held-cargo sell leg is never capped (sunk cargo must offload somewhere,
    and selling into a soft market beats not selling at all)."""
    return _stock_caps(reports, "demand")


def _cap_price_point(p, caps, field, flag):
    """One side of a price point under the org stock overlay: when a fresh
    member observation caps this (poi, commodity), return a copy whose supply/
    demand figure is the observed maximum, flagged so the row can badge its
    provenance. The observation REPLACES the feed figure rather than min()-ing
    with it — it's newer and it's first-hand; where UEX says 0 (unknown) the
    observation is also strictly more information."""
    cap = caps.get((p.get("poi_id"), (p.get("commodity") or "").strip().lower()))
    if cap is None:
        return p
    return {**p, field: cap, flag: True}


def trade_leg_stock(leg: dict, reports) -> list[dict]:
    """The active stock reports that touch one costed trade leg — a supply-side
    report matches the leg's *buy* end, a demand-side report its *sell* end,
    always on the leg's own commodity — for per-leg badges ("reported out of
    stock 45m ago", "won't buy here"). Out-of-stock first, then low, freshest
    first within a kind."""
    name = (leg.get("commodity") or "").strip().lower()
    if not name:
        return []
    end = {"supply": leg.get("buy_poi_id"), "demand": leg.get("sell_poi_id")}
    hits = [r for r in reports or ()
            if r.get("poi_id") is not None
            and r.get("poi_id") == end.get(_report_side(r))
            and (r.get("commodity") or "").strip().lower() == name]
    rank = {"out": 0, "low": 1}
    hits.sort(key=lambda r: (rank.get(r.get("kind"), 9), -(r.get("created") or 0)))
    return hits


def leg_hazards(nav: NavData, src, dst, volumes, t_ref) -> list:
    """Warning ids whose hazard volumes the *direct* (un-detoured) leg src->dst
    crosses (#24 v2). Warn mode uses this to badge fly-past dangers the endpoint
    match (trade_leg_warnings) can't see — the leg merely passing near a snare,
    not buying/selling in it — without changing the route. Deadliest-first order
    isn't guaranteed here (ids only); the caller resolves + ranks."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    ids = []
    for seg in _leg_segments(nav, src, dst, t_ref):
        vols = [v for v in volumes if v["system"] == seg["system"]]
        for v in segment_hits(seg["a"], seg["b"], vols) if vols else ():
            if v.get("warning_id") is not None:
                ids.append(v["warning_id"])
    return list(dict.fromkeys(ids))


def _cost_route(nav: NavData, chosen: list[dict], start: Poi | None, t_ref,
                *, avoid=None, memo=None, fuel_req=None, max_range_m=None,
                budget=None) -> dict:
    """Walk an ordered list of trade rows from `start`, costing the QT legs
    (reposition to each buy terminal, then the loaded haul to its sell terminal)
    and accumulating profit/time/distance. Returns {summary, legs}. `avoid`
    (hazard volumes) + `memo` thread snare-detour costing into every leg;
    `fuel_req`/`max_range_m` (when a drive is known, #27) annotate each leg with
    fuel_scu/over_range and add fuel totals to the summary. `budget` (max spend)
    adds `return_on_budget_pct` — the multiple on the player's bankroll."""
    legs, pos, prev_sell = [], start, None
    total_profit = total_dist = total_time = 0.0
    deadhead_time = loaded_time = 0.0
    peak_capital = 0
    oldest_ts = None
    feasible = bool(chosen)
    stops = 0
    for row in chosen:
        held = bool(row.get("held"))              # cargo already aboard (mid-run re-plan)
        # A held leg has no buy terminal to fly to — you start already loaded, so
        # the "buy" position is the current position (`start`) and there's no empty
        # approach or extra buy-stop.
        bp = start if held else nav.pois.get(row["buy_poi_id"])
        sp = nav.pois.get(row["sell_poi_id"])
        approach = (travel_cost(nav, pos, bp, t_ref, avoid=avoid, memo=memo)
                    if (pos is not None and bp is not None) else None)
        haul = (travel_cost(nav, bp, sp, t_ref, avoid=avoid, memo=memo)
                if (bp is not None and sp is not None) else None)
        if haul is None or haul["distance_m"] is None:
            feasible = False
        if not held and row["buy_poi_id"] != prev_sell:   # buying where we just sold = one stop
            stops += 1
        stops += 1
        total_profit += row["trade_profit"] or 0
        total_dist += _dist_of(approach) + _dist_of(haul)
        approach_t = (leg_eta_s(approach) or 0.0) if approach else 0.0
        haul_t = (leg_eta_s(haul) or 0.0) if haul else 0.0
        deadhead_time += approach_t          # flying to the buy = empty hold
        loaded_time += haul_t                # flying the haul = loaded
        total_time += approach_t + haul_t + 2 * STOP_DWELL_S
        peak_capital = max(peak_capital, row["buy_cost"] or 0)
        lot_stamps = [ts for x in (row.get("lots") or ())
                      for ts in (x.get("buy_updated_at"), x.get("sell_updated_at"))]
        for ts in (row.get("buy_updated_at"), row.get("sell_updated_at"), *lot_stamps):
            if ts is not None and (oldest_ts is None or ts < oldest_ts):
                oldest_ts = ts
        # Mixed loads (docs/trade-topup.md §PR 2): the row's solver-facing
        # figures are bundle totals, but the LEG keeps speaking in primary
        # terms — run mode's buy confirm, its low-stock fraction and realized
        # stats all treat leg scu/profit as one commodity's. The co-cargo plan
        # rides as `lots`, the stop-level totals as `bundle`.
        prim = row.get("primary")
        legs.append({
            # .get: a row that skipped _trade_row (manual legs) lacks the
            # provenance keys — absent must read as None, not KeyError.
            k: row.get(k) for k in (
                "commodity", "buy_terminal_id", "buy_terminal", "buy_poi_id", "buy_system",
                "sell_terminal_id", "sell_terminal", "sell_poi_id", "sell_system",
                "buy_price", "sell_price", "profit_per_scu", "supply_scu", "demand_scu",
                "supply_src", "demand_src",
                "buy_updated_at", "sell_updated_at", "buy_src", "sell_src")
        } | {
            "scu": (prim["scu"] if prim else row["max_scu"]),
            "profit": (prim["profit"] if prim else row["trade_profit"]),
            "buy_cost": (prim["buy_cost"] if prim else row["buy_cost"]),
            "lots": row.get("lots") or None,
            "bundle": ({"scu": row["max_scu"], "profit": row["trade_profit"],
                        "buy_cost": row["buy_cost"]} if row.get("lots") else None),
            # Container plan (#46) — present only in hand-load mode; a held leg's
            # cargo is already boxed and aboard, so it never carries one.
            "box": None if held else row.get("box"),
            # Set only on a held leg (the plan's own size lives in `box`): the
            # containers already aboard, so the sell step can ask for the price
            # in the unit the kiosk shows (#46).
            "box_size": row.get("box_size"),
            "held": held,
            # Return on capital (#43). None on a held leg: its cargo is already
            # paid for (buy_cost 0), so there is no capital at risk for this leg
            # to be a return *on* — showing one next to "0 capital" would lie.
            "return_pct": None if held else row.get("return_pct"),
            "to_buy": None if held else (_leg_view(approach, fuel_req, max_range_m) if approach else None),
            "haul": _leg_view(haul, fuel_req, max_range_m) if haul else None,
        })
        pos = sp if sp is not None else pos
        prev_sell = row["sell_poi_id"]
    hours = total_time / 3600.0
    move = deadhead_time + loaded_time
    summary = {
        "feasible": feasible and bool(legs),
        "legs": len(legs), "stops": stops,
        "total_profit": int(round(total_profit)),
        "peak_capital": int(peak_capital),
        "total_distance_m": total_dist,
        "total_time_s": total_time,
        "deadhead_time_s": deadhead_time,
        "loaded_time_s": loaded_time,
        "loaded_pct": int(round(100 * loaded_time / move)) if move > 0 else None,
        "oldest_updated_at": oldest_ts,
        "profit_per_hour": int(round(total_profit / hours)) if hours > 0 else None,
        # Route return on capital (#43) is measured against PEAK capital, not the
        # sum of the buys: trades are sequential, so the same aUEC is recycled
        # leg after leg. What the trader has to front is the largest single
        # hold-fill, and that's what the profit is a return *on*. Summing the
        # buys would understate a good multi-leg route badly.
        "return_pct": (round(100.0 * total_profit / peak_capital, 1)
                       if peak_capital > 0 else None),
    }
    if budget:
        # Return on the BANKROLL (#44 fix): what the player's max-spend money
        # earned, not what the (possibly tiny) deployed slice earned. max() keeps
        # it honest if a manual route fronts more than the stated budget.
        summary["return_on_budget_pct"] = (
            round(100.0 * total_profit / max(peak_capital, budget), 1)
            if bool(legs) else None)
    if fuel_req is not None:
        views = [lv for leg in legs for lv in (leg.get("to_buy"), leg.get("haul"))]
        tf, oc, wl = _fuel_summary(views)
        summary["total_fuel_scu"] = tf
        summary["over_range_count"] = oc
        summary["worst_leg_m"] = wl
    return {"summary": summary, "legs": legs}


def _greedy_route(nav, cands, start, max_legs, optimize, t_ref, first=None,
                  deadhead_weight=1.0, *, avoid=None, memo=None, max_leg_m=None,
                  budget=None) -> list[dict]:
    """Build a trade chain by repeatedly taking the best-scoring reachable trade
    from the current position. `optimize` = 'profit' (raw), 'per_hour'
    (throughput) or 'return' (#43, profit per aUEC of capital). `deadhead_weight` > 1 penalizes empty-hold repositioning: it
    scales the approach (empty) leg's time in the per-hour score, and in profit
    mode shrinks a trade's score by its approach time — so a fuller-hold chain wins
    even at some profit cost. `first` forces the opening leg (multi-start seed).
    With `avoid` (hazard volumes) a candidate whose haul can't be routed around a
    danger (`blocked`) is skipped — the snare-aware analog of avoid mode.
    `max_leg_m` (in-range only, #27) drops a candidate whose haul OR approach hop
    exceeds the ship's tank — an over-range trade is simply unusable from here.
    `budget` re-denominates return mode onto the player's BANKROLL (see below)."""
    chosen, pos, used = [], start, set()
    # Return mode needs the running route ratio, because a leg that scores well
    # on its own can still make the ROUTE worse (see the accept test below).
    run_profit, run_peak = 0.0, 0
    key = lambda r: (r["commodity"], r["buy_poi_id"], r["sell_poi_id"])
    # A mixed-load bundle (§PR 2) buys SEVERAL commodities at one stop, so it
    # consumes a used-key per lot: taking the bundle and then a single fill of
    # one of its commodities on the same lane would sell one shelf twice. On a
    # single-commodity row this is exactly the old one-key behavior.
    keys = lambda r: [key(r)] + [(x["commodity"], r["buy_poi_id"], r["sell_poi_id"])
                                 for x in (r.get("lots") or ())]
    while len(chosen) < max_legs:
        pool = [first] if (first is not None and not chosen) else cands
        pick, pick_score = None, 0.0
        for r in pool:
            if any(k in used for k in keys(r)):
                continue
            bp = nav.pois.get(r["buy_poi_id"])
            sp = nav.pois.get(r["sell_poi_id"])
            if bp is None or sp is None:
                continue
            haul = travel_cost(nav, bp, sp, t_ref, avoid=avoid, memo=memo)
            if haul["distance_m"] is None:
                continue
            if avoid and haul.get("blocked"):
                continue                      # camped haul with no reroute — skip
            if max_leg_m is not None and haul["distance_m"] > max_leg_m:
                continue                      # loaded haul out of range — skip
            profit = r["trade_profit"] or 0
            # With a range cap the approach must be measured even in profit mode,
            # so an out-of-range reposition drops the candidate.
            approach = (travel_cost(nav, pos, bp, t_ref, avoid=avoid, memo=memo)
                        if (pos is not None and (optimize != "profit" or deadhead_weight > 1.0
                                                 or max_leg_m is not None))
                        else None)
            if (max_leg_m is not None and approach is not None
                    and approach["distance_m"] is not None
                    and approach["distance_m"] > max_leg_m):
                continue                      # empty reposition out of range — skip
            approach_t = (leg_eta_s(approach) or 0.0) if approach else 0.0
            if optimize == "return":
                # Return (#43/#44). Two denominators, deliberately:
                #  - With a BUDGET (max spend), return means "the multiple on the
                #    money you brought": profit / max(buy_cost, budget). The
                #    bankroll is a constant, so under-deploying capital stops
                #    paying — a 200%-on-1k Waste run reads 1% against a 100k
                #    bankroll and loses to the route that actually uses it.
                #    (Live regression this fixes: 874% return, 115 aUEC capital,
                #    1,005 profit in 40 min beating every real route.)
                #  - Without a budget there is no honest denominator but the
                #    trade's own capital, so the raw scale-invariant ratio
                #    stands (the UI nudges toward setting max spend).
                # Same deadhead shrink as profit mode either way.
                raw = ((r["trade_profit"] or 0.0) / max(r.get("buy_cost") or 0, budget)
                       if budget else (r.get("return_pct") or 0.0))
                score = raw / (1.0 + (deadhead_weight - 1.0) * (approach_t / 3600.0))
            elif optimize == "profit":
                # empty-hold hours shrink the score; weight 1.0 => raw profit.
                score = profit / (1.0 + (deadhead_weight - 1.0) * (approach_t / 3600.0))
            else:
                eta = (approach_t * deadhead_weight
                       + (leg_eta_s(haul) or 0.0) + 2 * STOP_DWELL_S)
                score = profit / (eta / 3600.0) if eta > 0 else 0.0
            if score > pick_score:
                pick, pick_score = r, score
        if pick is None:
            break
        if optimize == "return" and not budget:
            # Greedy is myopic about a RATIO in a way it isn't about a sum. Route
            # return is total_profit / peak_capital, so appending a leg with a
            # bigger buy_cost raises the denominator for everyone: chaining a
            # 30%-on-100k trade after a 200%-on-1k one drops the route from 200%
            # to 32%. Profit and per-hour modes can't lose by adding a positive
            # leg; this one can, so it stops when the route stops improving.
            # Exact, not a heuristic — the summary is built from these same two
            # numbers, so no route costing is needed here. With a budget the
            # denominator is the constant bankroll, so any positive leg improves
            # the route (same monotonicity as profit mode) and no stop applies.
            cost = pick.get("buy_cost") or 0
            new_peak = max(run_peak, cost)
            cur = (run_profit / run_peak) if run_peak else 0.0
            nxt = ((run_profit + (pick["trade_profit"] or 0)) / new_peak) if new_peak else 0.0
            if chosen and nxt <= cur:
                break
            run_profit += pick["trade_profit"] or 0
            run_peak = new_peak
        chosen.append(pick)
        used.update(keys(pick))
        sp = nav.pois.get(pick["sell_poi_id"])
        pos = sp if sp is not None else pos
    return chosen


def _route_score(summary, optimize, deadhead_weight, budget=None) -> float:
    """Rank a costed route. profit mode -> total profit shrunk by empty-hold hours;
    per_hour mode -> profit over time with deadhead time up-weighted; return mode
    (#43) -> the route's return on capital, same shrink as profit — except with a
    `budget` (#44 fix), where return is re-denominated on the bankroll
    (profit / max(peak_capital, budget)) so under-deployment stops winning.
    weight 1.0 reduces to raw total_profit / profit_per_hour (unchanged behavior)."""
    dh = summary.get("deadhead_time_s") or 0.0
    if optimize == "return":
        raw = (100.0 * summary["total_profit"] / max(summary.get("peak_capital") or 0, budget)
               if budget else (summary.get("return_pct") or 0.0))
        return raw / (1.0 + (deadhead_weight - 1.0) * (dh / 3600.0))
    if optimize == "profit":
        return summary["total_profit"] / (1.0 + (deadhead_weight - 1.0) * (dh / 3600.0))
    eff_hours = (summary["total_time_s"] + (deadhead_weight - 1.0) * dh) / 3600.0
    return summary["total_profit"] / eff_hours if eff_hours > 0 else 0.0


def _solve_route(nav, cands, start, max_legs, optimize, t_ref, deadhead_weight,
                 *, avoid=None, memo=None, max_leg_m=None, budget=None) -> list[dict]:
    """Multi-start greedy over the candidate pool, keeping the best route BY THE
    REQUESTED OBJECTIVE from chains built under EVERY leg-scoring heuristic —
    not just the requested one. Greedy chains diverge per scoring mode, and on
    live data a chain built chasing raw profit can turn out to be the best
    route per HOUR; before this pooling, the per-hour pool simply never
    contained it (user-reported live inversion: per_hour 389k/hr while the
    profit sort's route ran 489k/hr). Ranking a pooled superset makes the
    ordering guarantee structural: Best aUEC/hr meets or beats the other
    sorts on aUEC/hr, Most profit on profit, Best return on return — because
    each mode's selection considers every chain the others would have built.
    Returns the chosen trade rows (empty if nothing chains). `avoid`/`memo`
    thread snare-detour costing into every leg cost; `max_leg_m` enforces the
    in-range-only cap (#27); `budget` re-denominates return mode (#44 fix)."""
    if not cands or max_legs < 1:
        return []
    routes, seen = [], set()
    def add(chain):
        # The sig names lot commodities too (§PR 2): a bundle and a bare single
        # fill of its primary on the same lane are different routes, and the
        # dedup must not throw one of them away before scoring.
        sig = tuple((r["commodity"], r["buy_poi_id"], r["sell_poi_id"],
                     tuple(x["commodity"] for x in (r.get("lots") or ())))
                    for r in chain)
        if chain and sig not in seen:
            seen.add(sig)
            routes.append(chain)
    for builder in ("per_hour", "profit", "return"):
        add(_greedy_route(nav, cands, start, max_legs, builder, t_ref,
                          deadhead_weight=deadhead_weight, avoid=avoid, memo=memo,
                          max_leg_m=max_leg_m, budget=budget))
        for seed in cands[:_TRADE_RESTARTS]:
            add(_greedy_route(nav, cands, start, max_legs, builder, t_ref,
                              first=seed, deadhead_weight=deadhead_weight,
                              avoid=avoid, memo=memo, max_leg_m=max_leg_m,
                              budget=budget))
    best, best_score = [], -1.0
    for chosen in routes:
        score = _route_score(_cost_route(nav, chosen, start, t_ref,
                                         avoid=avoid, memo=memo)["summary"],
                             optimize, deadhead_weight, budget=budget)
        if score > best_score:
            best, best_score = chosen, score
    return best


def plan_trade_route(nav: NavData, prices, usable_scu, *, start_id=None,
                     start_pos=None, max_stops=6, commodities=None, system=None,
                     sort="per_hour", budget=None, deadhead_weight=1.0,
                     max_age_s=None, now_ts=None, t_ref=None,
                     legality="any", illicit=None, min_return_pct=None,
                     box=None, cargo="single",
                     supply_caps=None, demand_caps=None,
                     avoid_poi_ids=None, avoid_pairs=None, avoid_volumes=None,
                     avoid_buys=None, avoid_sells=None, exclude_poi_ids=None,
                     fuel_req=None, max_range_m=None, in_range_only=False) -> dict:
    """Auto / filtered trade-route solver: pick and order the buy->sell trades that
    maximize profit (sort='profit') or profit/hour (sort='per_hour', default) for a
    `usable_scu` hold, starting from a POI (`start_id`) or live position
    (`start_pos`), within a `max_stops` budget. `commodities` (name list) restricts
    to filtered mode; `legality` ('any'|'legal'|'illicit') + `illicit` (lowered
    contraband names) filter by legality (#42); `system` locks to intra-system
    trades. `budget` caps each
    hold-fill to affordable aUEC; `deadhead_weight` > 1 trades profit for less
    empty-hold flight; `max_age_s` drops stale price points; `exclude_poi_ids`
    (#34) drops stops the ship can't physically use; a `box` policy (#46) sizes
    every fill to whole cargo containers; `cargo="mixed"` fills each stop across
    several commodities (docs/trade-topup.md §PR 2 — only the candidate
    generator changes). Returns {summary, legs, start}
    — the same shape cost_trade_legs produces for manual mode."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    optimize = sort if sort in ("profit", "return") else "per_hour"
    avoid_poi_ids = frozenset(avoid_poi_ids or ())
    avoid_pairs = frozenset(frozenset(p) for p in (avoid_pairs or ()))
    exclude_poi_ids = frozenset(exclude_poi_ids or ())
    memo = {}
    start = None
    if start_id is not None:
        start = nav.pois.get(start_id)
    elif start_pos is not None:
        start = position_start(nav, start_pos)

    # Decision 5 (#24 v2): with hazard volumes, a snared lane is usually still
    # viable via a detour, so we stop dropping it (`avoid_pairs`) and let the
    # solver pay the honest detour distance in each leg's score instead. Camped
    # endpoints (`avoid_poi_ids`) still drop — no geometry fixes a camped terminal.
    cand_pairs = frozenset() if avoid_volumes else avoid_pairs
    gen = _trade_bundle_candidates if cargo == "mixed" else _trade_candidates
    cands = gen(prices, usable_scu, system=system, commodities=commodities,
                budget=budget, max_age_s=max_age_s, now_ts=now_ts,
                legality=legality, illicit=frozenset(illicit or ()),
                min_return_pct=min_return_pct,
                avoid_poi_ids=avoid_poi_ids, avoid_pairs=cand_pairs,
                avoid_buys=frozenset(avoid_buys or ()),
                avoid_sells=frozenset(avoid_sells or ()),
                exclude_poi_ids=exclude_poi_ids, box=box,
                supply_caps=supply_caps, demand_caps=demand_caps)
    max_legs = max(1, max_stops // 2)
    if not cands:
        empty = _cost_route(nav, [], start, t_ref)
        empty["summary"]["reason"] = "no profitable trades for these filters"
        empty["summary"]["usable_scu"] = float(usable_scu)
        empty["start"] = _start_ref(start)
        return empty

    max_leg_m = max_range_m if (in_range_only and max_range_m) else None
    chosen = _solve_route(nav, cands, start, max_legs, optimize, t_ref, deadhead_weight,
                          avoid=avoid_volumes, memo=memo, max_leg_m=max_leg_m,
                          budget=budget)
    best = _cost_route(nav, chosen, start, t_ref, avoid=avoid_volumes, memo=memo,
                       fuel_req=fuel_req, max_range_m=max_range_m, budget=budget)
    best["summary"]["usable_scu"] = float(usable_scu)
    best["start"] = _start_ref(start)
    return best


def cost_trade_legs(nav: NavData, prices, legs_in, usable_scu, *, start_id=None,
                    start_pos=None, budget=None, t_ref=None, avoid_volumes=None,
                    box=None, fuel_req=None, max_range_m=None,
                    supply_caps=None, demand_caps=None) -> dict:
    """Manual mode: cost a player-chosen ordered list of legs (each
    {commodity, buy_terminal_id, sell_terminal_id, scu?}) into the same
    {summary, legs, start} shape the solver returns — no route selection, just live
    prices + running profit/time. A leg's `scu` optionally caps the load below the
    supply/demand/hold maximum; `budget` caps each fill to affordable aUEC. Raises
    ValueError on an unknown/unpriced leg. Manual legs are never dropped, but with
    `avoid_volumes` they get costed detours + `blocked` badges (#24 v2).
    A `box` policy (#46) sizes each fill to whole containers — a hand-stated SCU
    is a ceiling like any other cap, so it snaps too."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    idx = {(p["commodity"], p["terminal_id"]): p for p in prices}
    chosen = []
    for lg in legs_in:
        name = lg["commodity"]
        src = idx.get((name, lg["buy_terminal_id"]))
        dst = idx.get((name, lg["sell_terminal_id"]))
        if src is None or dst is None or not src.get("buy") or not dst.get("sell"):
            raise ValueError(f"leg references an unknown or unpriced terminal for {name}")
        # Org stock overlay: a hand-picked leg is never dropped, but it IS
        # sized to the shelf a member really found — same as every other cap.
        if supply_caps:
            src = _cap_price_point(src, supply_caps, "scu_buy", "supply_capped")
        if demand_caps:
            dst = _cap_price_point(dst, demand_caps, "scu_sell_stock", "demand_capped")
        margin = int(dst["sell"]) - int(src["buy"])
        row = _trade_row(name, src, dst, margin, usable_scu, budget=budget,
                         box=box)
        scu = lg.get("scu")
        if scu:                                   # honor an explicit per-leg cap
            # Re-snap: the cap is applied to the pre-container load, so a hand
            # plan re-fits boxes to what the player actually asked to carry.
            capped = min(int(scu), row["max_scu"] or int(scu))
            _set_trade_load(row, capped, margin, box=box)
        chosen.append(row)
    start = None
    if start_id is not None:
        start = nav.pois.get(start_id)
    elif start_pos is not None:
        start = position_start(nav, start_pos)
    costed = _cost_route(nav, chosen, start, t_ref, avoid=avoid_volumes, memo={},
                         fuel_req=fuel_req, max_range_m=max_range_m, budget=budget)
    costed["summary"]["usable_scu"] = float(usable_scu)
    costed["start"] = _start_ref(start)
    return costed


def _held_sell_leg(nav, prices, held, start, *, system, max_age_s, now, t_ref,
                   optimize, avoid=None, memo=None,
                   avoid_sells=frozenset(),
                   exclude_poi_ids=frozenset()) -> tuple[dict | None, "Poi | None"]:
    """The best buyer for cargo the player is already carrying (sunk cost), as a
    sell-only leg. The buy is already paid for, so buy_cost going forward is 0 and
    profit is the realized spread over the recorded buy price. Prefers a buyer in
    the locked `system`, but a held load must be offloadable somewhere — falls back
    to any system if the lock strands it. `avoid_sells` drops buyers with a fresh
    no-demand report — unlike danger volumes (which only make a buyer costlier), a
    terminal that won't take the cargo is a hard no. `exclude_poi_ids` (#34) is the
    same kind of hard no for the opposite reason: the ship cannot dock there. Note
    this leg ignores `avoid_poi_ids` (a sunk load must be offloadable even if its
    only buyer is camped — you can run a blockade) but it can NOT ignore this one:
    no amount of daring lands a Hull-C on a moon. Returns (leg_row, sell_poi) or
    (None, None) when nothing usable buys the commodity."""
    name = held.get("commodity")
    scu = int(round(float(held.get("scu") or 0)))
    buy_price = int(held.get("buy_price") or 0)
    cnorm = (name or "").strip().lower()

    def buyers(locked):
        out = []
        for p in prices:
            if (p.get("commodity") or "").strip().lower() != cnorm:
                continue
            if locked and system and p.get("system") != system:
                continue
            if not p.get("sell") or not _price_fresh(p, max_age_s, now):
                continue
            if avoid_sells and (p.get("poi_id"), cnorm) in avoid_sells:
                continue
            if p.get("poi_id") in exclude_poi_ids:
                continue
            if nav.pois.get(p.get("poi_id")) is None:
                continue
            out.append(p)
        return out

    pts = buyers(True) or buyers(False)
    if not pts or scu <= 0:
        return None, None
    best, best_score, best_poi = None, -1e18, None
    for p in pts:
        sp = nav.pois.get(p["poi_id"])
        leg = travel_cost(nav, start, sp, t_ref, avoid=avoid, memo=memo) if start is not None else None
        eta = leg_eta_s(leg)
        revenue = int(p["sell"]) * scu
        if optimize == "profit":
            score = revenue
        else:
            hours = ((eta or 0.0) + STOP_DWELL_S) / 3600.0
            score = revenue / hours if hours > 0 else float(revenue)
        if score > best_score:
            best, best_score, best_poi = p, score, sp
    margin = int(best["sell"]) - buy_price
    row = {
        "commodity": name,
        "buy_terminal_id": None, "buy_terminal": "carried cargo",
        "buy_poi_id": (start.id if start is not None else None),
        "buy_system": (start.system if start is not None else None),
        "sell_terminal_id": best.get("terminal_id"), "sell_terminal": best.get("terminal"),
        "sell_poi_id": best.get("poi_id"), "sell_system": best.get("system"),
        "buy_price": buy_price, "sell_price": int(best["sell"]),
        "profit_per_scu": margin,
        "supply_scu": 0, "demand_scu": best.get("scu_sell_stock") or 0,
        "buy_updated_at": None, "sell_updated_at": best.get("updated_at"),
        "distance_m": None, "eta_s": None, "cross_system": None, "via_gate": None,
        "max_scu": scu, "trade_profit": int(round(margin * scu)), "buy_cost": 0,
        "profit_per_hour": None, "held": True,
        # No box PLAN — this cargo is bought and boxed — but the size it's boxed
        # in is a fact worth keeping: the sell kiosk prices per container (#46).
        "box_size": held.get("box_size"),
    }
    return row, best_poi


def replan_trade_route(nav: NavData, prices, usable_scu, *, start_id=None,
                       start_pos=None, held=None, max_stops=6, commodities=None,
                       system=None, sort="per_hour", budget=None,
                       deadhead_weight=1.0, max_age_s=None, now_ts=None,
                       t_ref=None, legality="any", illicit=None,
                       min_return_pct=None, box=None, cargo="single",
                       supply_caps=None, demand_caps=None,
                       avoid_poi_ids=None, avoid_pairs=None,
                       avoid_volumes=None, avoid_buys=None, avoid_sells=None,
                       exclude_poi_ids=None,
                       fuel_req=None, max_range_m=None, in_range_only=False) -> dict:
    """Re-solve a trade route from the player's *current* position mid-run,
    carrying forward any sunk cargo. `held` = {commodity, scu, buy_price} or a
    LIST of them (top-up lots ride the hold beside the primary,
    docs/trade-topup.md): cargo that's been paid for but not yet sold. The new
    plan must offload every lot first (best reachable buyer per commodity —
    each sell leg is flagged `held`, has no buy approach, and needs no forward
    capital; lots are chained greedily, best-scoring first, each next lot from
    the previous sell stop), then chain further trades with the freed hold.
    Without `held` this is just plan_trade_route from the live position.
    Returns the {summary, legs, start} shape; the summary carries
    `carried_commodity`/`carried_scu` when sunk cargo was folded in, and
    `stranded_held` (commodity names) when SOME lots found no buyer while the
    rest still planned."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    optimize = sort if sort in ("profit", "return") else "per_hour"
    now = now_ts if now_ts is not None else time.time()
    avoid_poi_ids = frozenset(avoid_poi_ids or ())
    avoid_pairs = frozenset(frozenset(p) for p in (avoid_pairs or ()))
    exclude_poi_ids = frozenset(exclude_poi_ids or ())
    memo = {}

    held_lots = [h for h in (held if isinstance(held, (list, tuple))
                             else ([held] if held else []))
                 if h and float(h.get("scu") or 0) > 0]
    held_scu = sum(float(h["scu"]) for h in held_lots)
    if held_scu <= 0:
        return plan_trade_route(
            nav, prices, usable_scu, start_id=start_id, start_pos=start_pos,
            max_stops=max_stops, commodities=commodities, system=system, sort=sort,
            budget=budget, deadhead_weight=deadhead_weight, max_age_s=max_age_s,
            now_ts=now_ts, t_ref=t_ref, legality=legality, illicit=illicit,
            min_return_pct=min_return_pct, box=box, cargo=cargo,
            supply_caps=supply_caps, demand_caps=demand_caps,
            avoid_poi_ids=avoid_poi_ids,
            avoid_pairs=avoid_pairs, avoid_volumes=avoid_volumes,
            avoid_buys=avoid_buys, avoid_sells=avoid_sells,
            exclude_poi_ids=exclude_poi_ids,
            fuel_req=fuel_req, max_range_m=max_range_m, in_range_only=in_range_only)

    start = None
    if start_id is not None:
        start = nav.pois.get(start_id)
    elif start_pos is not None:
        start = position_start(nav, start_pos)

    # Each held-cargo sell leg is costed with volumes too — you're already
    # loaded, so a detour on the sell approach is exactly what a mid-run
    # reroute is for. It also honors demand-side stock reports (`avoid_sells`):
    # "this terminal won't buy my cargo → re-plan" is exactly the moment a
    # fresh no-demand report must steer the replacement buyer. Lots are sold
    # greedily: the best-scoring lot from the live position first, the next
    # from that sell stop, and so on — a lot with no buyer strands (named in
    # the summary) while the sellable rest still plans.
    avoid_sell_set = frozenset(avoid_sells or ())
    held_rows, stranded = [], []
    pos = start
    remaining = list(held_lots)
    while remaining:
        best = None                                  # (score, idx, row, poi)
        for i, lot in enumerate(remaining):
            row, poi = _held_sell_leg(
                nav, prices, lot, pos, system=system, max_age_s=max_age_s,
                now=now, t_ref=t_ref, optimize=optimize, avoid=avoid_volumes,
                memo=memo, avoid_sells=avoid_sell_set,
                exclude_poi_ids=exclude_poi_ids)
            if row is None:
                continue
            leg = (travel_cost(nav, pos, poi, t_ref, avoid=avoid_volumes, memo=memo)
                   if pos is not None else None)
            eta = leg_eta_s(leg)
            revenue = row["sell_price"] * int(round(float(lot.get("scu") or 0)))
            hours = ((eta or 0.0) + STOP_DWELL_S) / 3600.0
            score = (revenue if optimize == "profit"
                     else (revenue / hours if hours > 0 else float(revenue)))
            if best is None or score > best[0]:
                best = (score, i, row, poi)
        if best is None:
            stranded.extend(str(l.get("commodity")) for l in remaining)
            break
        _, i, row, poi = best
        held_rows.append(row)
        remaining.pop(i)
        pos = poi if poi is not None else pos
    carried_names = ", ".join(str(l.get("commodity")) for l in held_lots)
    if not held_rows:
        empty = _cost_route(nav, [], start, t_ref)
        # Name the constraint that stranded the cargo: "nobody buys Titanium" and
        # "nobody your ship can dock at buys Titanium" want very different fixes.
        empty["summary"]["reason"] = (
            f"no reachable buyer for held {carried_names} — try widening STOPS"
            if exclude_poi_ids
            else f"no known buyer for held {carried_names}")
        empty["summary"]["usable_scu"] = float(usable_scu)
        empty["summary"]["carried_commodity"] = carried_names
        empty["summary"]["carried_scu"] = held_scu
        empty["start"] = _start_ref(start)
        return empty

    # Chain further trades from the sell terminal with the freed (full) hold. The
    # held-cargo sell leg above is left unfiltered — a sunk load must be offloadable
    # even if its only buyer sits in a warned zone, and switching to LEGAL mid-run
    # (#42) must not strand contraband already aboard — but the continuation
    # honors both preferences.
    cand_pairs = frozenset() if avoid_volumes else avoid_pairs
    gen = _trade_bundle_candidates if cargo == "mixed" else _trade_candidates
    cands = gen(prices, usable_scu, system=system,
                commodities=commodities, budget=budget,
                max_age_s=max_age_s, now_ts=now,
                legality=legality, illicit=frozenset(illicit or ()),
                min_return_pct=min_return_pct,
                avoid_poi_ids=avoid_poi_ids, avoid_pairs=cand_pairs,
                avoid_buys=frozenset(avoid_buys or ()),
                avoid_sells=frozenset(avoid_sells or ()),
                exclude_poi_ids=exclude_poi_ids, box=box,
                supply_caps=supply_caps, demand_caps=demand_caps)
    cont_legs = max(0, (max_stops - len(held_rows)) // 2)   # held sells used stops
    max_leg_m = max_range_m if (in_range_only and max_range_m) else None
    cont = _solve_route(nav, cands, pos, cont_legs, optimize, t_ref,
                        deadhead_weight, avoid=avoid_volumes, memo=memo,
                        max_leg_m=max_leg_m, budget=budget) if cont_legs else []
    best = _cost_route(nav, held_rows + cont, start, t_ref, avoid=avoid_volumes, memo=memo,
                       fuel_req=fuel_req, max_range_m=max_range_m, budget=budget)
    best["summary"]["usable_scu"] = float(usable_scu)
    best["summary"]["carried_commodity"] = carried_names
    best["summary"]["carried_scu"] = held_scu
    if stranded:
        best["summary"]["stranded_held"] = stranded
    best["start"] = _start_ref(start)
    return best


def _lot_realized(lot: dict) -> int:
    """Realized profit for one top-up lot (docs/trade-topup.md). A lot's buy
    figures ARE actuals — it exists because the pilot typed what the kiosk
    sold them (add-as-bought) — so only the sell side has a plan to fall
    back to."""
    sp, ss = lot.get("actual_sell_price"), lot.get("actual_sell_scu")
    sell_price = sp if sp is not None else lot.get("sell_price")
    sell_scu = ss if ss is not None else lot.get("scu")
    return int(round((sell_price or 0) * (sell_scu or 0)
                     - (lot.get("buy_price") or 0) * (lot.get("scu") or 0)))


def trade_leg_realized(leg: dict) -> int | None:
    """Realized profit for a completed leg. Prefers the actual buy/sell figures the
    player entered at the terminal (`actual_buy_price`/`actual_buy_scu`,
    `actual_sell_price`/`actual_sell_scu`) over the plan's — so earnings stats
    reflect what really happened, not UEX's possibly-stale scrape. Each side falls
    back to its planned value when unentered; a held leg's buy is the sunk
    `buy_price`/`scu`. Returns the plan's `profit` when nothing was entered.
    Top-up lots riding the leg (`extras`, docs/trade-topup.md) add their own
    realized profit on top."""
    bp, bs = leg.get("actual_buy_price"), leg.get("actual_buy_scu")
    sp, ss = leg.get("actual_sell_price"), leg.get("actual_sell_scu")
    if bp is None and bs is None and sp is None and ss is None:
        base = leg.get("profit")                       # nothing entered — planned
    else:
        buy_price = bp if bp is not None else leg.get("buy_price")
        buy_scu = bs if bs is not None else leg.get("scu")
        sell_price = sp if sp is not None else leg.get("sell_price")
        sell_scu = ss if ss is not None else leg.get("scu")
        base = int(round((sell_price or 0) * (sell_scu or 0)
                         - (buy_price or 0) * (buy_scu or 0)))
    extras = leg.get("extras") or ()
    if not extras:
        return base
    return int(base or 0) + sum(_lot_realized(x) for x in extras)


# ---------------------------------------------------------------------------
# Trade-route planner (#21): history + statistics (step 6).
#
# Same Learn-layer shape as the cargo planner (derive_run_stats / quick_picks /
# guild_cargo_stats), over the trade_runs blobs instead. The headline aUEC number
# is *realized* profit — the actual buy/sell figures a player entered at each
# terminal (trade_leg_realized), not UEX's scraped estimate — so a trader's stats
# reflect what they actually earned. Distance/time ride from the frozen plan
# summary (updated on every re-plan). Pure derivations over the stored blobs.
# ---------------------------------------------------------------------------


def _trade_sold_legs(run: dict) -> list[dict]:
    """A run's transacted legs. Prefers the parallel `leg_states` (a completed run
    is all 'sold'; a mid-run blob mixes states) and returns only the sold ones;
    falls back to every leg when states are missing or mis-sized (older blobs).
    A `skipped` leg (bailed / stock-out) is never transacted — it parks in the
    'sold' state to move the cursor, but counting its *planned* profit as realized
    would inflate every stat, so it's dropped here."""
    legs = run.get("legs") or []
    states = run.get("leg_states")
    if not states or len(states) != len(legs):
        return [l for l in legs if not l.get("skipped")]
    return [l for l, st in zip(legs, states) if st == "sold" and not l.get("skipped")]


def trade_run_realized(run: dict) -> int:
    """A trade run's realized aUEC profit: the sum of each sold leg's realized
    profit (entered actuals, else the plan — see `trade_leg_realized`). Mirrors the
    live tally `Session.trade_run_view` shows in run mode so history agrees."""
    return int(sum(trade_leg_realized(l) or 0 for l in _trade_sold_legs(run)))


def trade_run_scu(run: dict) -> float:
    """Total SCU actually moved across a run's sold legs — the entered sell SCU
    when the player recorded it, else the planned load. Top-up lots count too."""
    total = 0.0
    for l in _trade_sold_legs(run):
        total += float(l.get("actual_sell_scu") or l.get("scu") or 0)
        for x in (l.get("extras") or ()):
            total += float(x.get("actual_sell_scu") or x.get("scu") or 0)
    return total


def _trade_run_summary_num(run: dict, key: str) -> float:
    """A numeric field off a run's frozen plan `summary` (distance/time totals),
    0 when absent."""
    return float((run.get("summary") or {}).get(key) or 0)


def derive_trade_run_stats(runs) -> dict:
    """Headline trading analytics over a set of completed trade runs: realized
    profit, SCU moved, distance/time, and the overall aUEC/hour (realized profit ÷
    run time). Runs predating a metric contribute 0 and are simply diluted, same as
    the cargo planner's `derive_run_stats`."""
    total_profit = total_scu = total_dist = total_time = 0.0
    for run in runs:
        total_profit += trade_run_realized(run)
        total_scu += trade_run_scu(run)
        total_dist += _trade_run_summary_num(run, "total_distance_m")
        total_time += _trade_run_summary_num(run, "total_time_s")
    per_hr = (total_profit / (total_time / 3600.0)) if total_time > 0 else None
    return {
        "num_runs": len(runs),
        "total_profit": int(round(total_profit)),
        "total_scu": round(total_scu, 2),
        "total_distance_m": round(total_dist, 2),
        "total_time_s": round(total_time, 2),
        "auec_per_hour": round(per_hr, 2) if per_hr is not None else None,
    }


def _trade_lane_pick(leg: dict, count: int) -> dict:
    """A quick-pick / top-lane row from a sample leg: the commodity plus both
    terminals (id + name + system + resolved POI id), so the UI can re-enter the
    whole buy→sell leg in manual mode with one click."""
    return {
        "commodity": leg.get("commodity"),
        "buy_terminal_id": leg.get("buy_terminal_id"), "buy_terminal": leg.get("buy_terminal"),
        "buy_poi_id": leg.get("buy_poi_id"), "buy_system": leg.get("buy_system"),
        "sell_terminal_id": leg.get("sell_terminal_id"), "sell_terminal": leg.get("sell_terminal"),
        "sell_poi_id": leg.get("sell_poi_id"), "sell_system": leg.get("sell_system"),
        "count": count,
    }


def _tally_trade_legs(runs):
    """Shared fold over a run set's sold legs for the quick-picks / stats builders.
    Returns per-commodity SCU + count, per-lane count + a sample leg, and per-ship
    count. A `held` leg (carried cargo from a re-plan) has no real buy terminal, so
    it counts toward its commodity but never toward a lane."""
    lane_ct, lane_meta = {}, {}
    commodity_ct, commodity_scu = {}, {}
    ship_ct = {}
    for run in runs:
        ship = (run.get("ship") or "").strip()
        if ship:
            ship_ct[ship] = ship_ct.get(ship, 0) + 1
        for l in _trade_sold_legs(run):
            name = (l.get("commodity") or "").strip()
            if not name:
                continue
            commodity_ct[name] = commodity_ct.get(name, 0) + 1
            commodity_scu[name] = commodity_scu.get(name, 0.0) + \
                float(l.get("actual_sell_scu") or l.get("scu") or 0)
            if l.get("held"):
                continue
            btid, stid = l.get("buy_terminal_id"), l.get("sell_terminal_id")
            if btid is not None and stid is not None:
                k = (name, btid, stid)
                lane_ct[k] = lane_ct.get(k, 0) + 1
                lane_meta[k] = l
    return lane_ct, lane_meta, commodity_ct, commodity_scu, ship_ct


def _trade_top_lanes(nav: NavData, lane_ct, lane_meta, limit) -> list[dict]:
    """Lanes ranked by frequency, dropping any whose terminals no longer resolve on
    the live map (so a stale lane never re-enters an unroutable leg)."""
    out = []
    for k, ct in sorted(lane_ct.items(), key=lambda kv: (-kv[1], str(kv[0]))):
        l = lane_meta[k]
        if nav.pois.get(l.get("buy_poi_id")) is None or nav.pois.get(l.get("sell_poi_id")) is None:
            continue
        out.append(_trade_lane_pick(l, ct))
        if len(out) >= limit:
            break
    return out


def derive_trade_quick_picks(nav: NavData, runs, limit: int = 12) -> dict:
    """Frequency-ranked data-entry priors from a member's completed trade runs: the
    buy→sell lanes they run most (for one-click manual re-entry), the commodities
    they trade (with the SCU amount they most often move — a filter prior), and the
    ships they fly. Feeds `#/trade`'s quick-picks; pure derivation over the blobs."""
    lane_ct, lane_meta, commodity_ct, commodity_scu, ship_ct = _tally_trade_legs(runs)
    # commodity_scu here is a total; quick-picks want the *most-often-moved* amount,
    # so re-fold sold legs into a per-commodity SCU histogram.
    scu_hist: dict = {}
    for run in runs:
        for l in _trade_sold_legs(run):
            name = (l.get("commodity") or "").strip()
            scu = l.get("actual_sell_scu") or l.get("scu")
            if name and scu:
                by = scu_hist.setdefault(name, {})
                by[float(scu)] = by.get(float(scu), 0) + 1

    lanes = _trade_top_lanes(nav, lane_ct, lane_meta, limit)
    commodities = []
    for name, ct in sorted(commodity_ct.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]:
        scu = None
        by = scu_hist.get(name)
        if by:                             # the SCU amount most often moved for it
            scu = max(by.items(), key=lambda kv: (kv[1], kv[0]))[0]
        commodities.append({"commodity": name, "count": ct, "scu": scu})
    ships = [{"ship": s, "count": c}
             for s, c in sorted(ship_ct.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
    return {"lanes": lanes, "commodities": commodities, "ships": ships}


def derive_guild_trade_stats(nav: NavData, runs, limit: int = 15) -> dict:
    """Guild-wide trading aggregates for the `#/trade-stats` page: the headline
    totals (realized profit / SCU / distance / time + aUEC/hour, via
    `derive_trade_run_stats`), a count of distinct traders, and the top commodities
    (by total SCU moved), busiest lanes, and most-flown ships across every member's
    completed trade runs. The top-traders board + weekly series are added by the
    endpoint (it owns name resolution + the iso-week helper)."""
    base = derive_trade_run_stats(runs)
    traders = {str(r.get("discord_id")) for r in runs if r.get("discord_id")}
    lane_ct, lane_meta, commodity_ct, commodity_scu, ship_ct = _tally_trade_legs(runs)
    commodities = [
        {"commodity": n, "scu": round(commodity_scu[n], 2), "count": commodity_ct[n]}
        for n in sorted(commodity_scu, key=lambda k: (-commodity_scu[k], k))[:limit]
    ]
    lanes = _trade_top_lanes(nav, lane_ct, lane_meta, limit)
    ships = [{"ship": s, "count": c}
             for s, c in sorted(ship_ct.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
    return {**base, "num_traders": len(traders), "top_commodities": commodities,
            "top_lanes": lanes, "top_ships": ships}


def derive_trade_leaderboard(runs) -> list[dict]:
    """Per-member trading tallies for the top-traders board. Groups completed trade
    runs by owning `discord_id` and runs `derive_trade_run_stats` over each group,
    so a member's whole trading record collapses to one row (the stat block plus a
    `display_name` lifted from their most recent run that carried one). The endpoint
    resolves missing names and ranks. Runs lacking a discord_id are skipped."""
    by_member: dict[str, list] = {}
    for run in runs:
        did = str(run.get("discord_id") or "")
        if not did:
            continue
        by_member.setdefault(did, []).append(run)
    rows = []
    for did, member_runs in by_member.items():
        name = next((r.get("display_name") for r in member_runs if r.get("display_name")), None)
        rows.append({"discord_id": did, "display_name": name,
                     **derive_trade_run_stats(member_runs)})
    return rows


def derive_guild_leaderboard(runs) -> list[dict]:
    """Per-member hauling tallies for the guild leaderboard. Groups completed
    runs by their owning `discord_id` and runs `derive_run_stats` over each
    group, so one member's whole hauling record collapses to a single row (the
    stat block plus a `display_name` lifted from their most recent run that
    carried one). The endpoint resolves missing names, ranks, and splits the
    rows into the top-earner and aUEC/hour boards. Runs lacking a discord_id
    (shouldn't happen for persisted runs) are skipped."""
    by_member: dict[str, list] = {}
    for run in runs:
        did = str(run.get("discord_id") or "")
        if not did:
            continue
        by_member.setdefault(did, []).append(run)
    rows = []
    for did, member_runs in by_member.items():
        # member_runs preserve the freshest-first order they arrived in, so the
        # first that carries a name is the most recent one.
        name = next((r.get("display_name") for r in member_runs if r.get("display_name")), None)
        rows.append({"discord_id": did, "display_name": name,
                     **derive_run_stats(member_runs)})
    return rows


def derive_guild_cargo_stats(nav: NavData, runs, limit: int = 15) -> dict:
    """Guild-wide hauling aggregates for the cargo Statistics page: the headline
    totals (reward / SCU / distance / time + aUEC/hour, via `derive_run_stats`)
    plus a count of distinct haulers, and the top commodities (by total SCU
    moved), busiest lanes, and most-run ships across every member's completed
    runs. Pure derivation; POI ids resolve against the live catalog and lanes
    that no longer resolve are dropped. The weekly activity series is added by
    the endpoint, which owns the iso-week helper."""
    base = derive_run_stats(runs)
    haulers = {str(r.get("discord_id")) for r in runs if r.get("discord_id")}
    lane_ct, ship_ct = {}, {}
    commodity_scu, commodity_ct = {}, {}
    for run in runs:
        ship = (run.get("ship") or "").strip()
        if ship:
            ship_ct[ship] = ship_ct.get(ship, 0) + 1
        seen_groups = set()   # a multi-pickup group's total counts once per run
        for p in run_packages(run):
            fid, tid = p.get("from_id"), p.get("to_id")
            if fid is not None and tid is not None:
                lane_ct[(int(fid), int(tid))] = lane_ct.get((int(fid), int(tid)), 0) + 1
            name = (p.get("commodity") or "").strip()
            if name:
                g = p.get("group")
                if g is None:
                    commodity_scu[name] = commodity_scu.get(name, 0.0) + float(p.get("scu") or 0)
                    commodity_ct[name] = commodity_ct.get(name, 0) + 1
                elif g not in seen_groups:
                    seen_groups.add(g)
                    commodity_scu[name] = commodity_scu.get(name, 0.0) + float(p.get("group_scu") or 0)
                    commodity_ct[name] = commodity_ct.get(name, 0) + 1

    lanes = []
    for (fid, tid), ct in sorted(lane_ct.items(), key=lambda kv: (-kv[1], kv[0])):
        fn, tn = _poi_name(nav, fid), _poi_name(nav, tid)
        if fn is None or tn is None:
            continue                       # a POI that no longer resolves — skip
        lanes.append({"from_id": fid, "from_name": fn, "to_id": tid,
                      "to_name": tn, "count": ct})
        if len(lanes) >= limit:
            break
    commodities = [
        {"commodity": n, "scu": round(commodity_scu[n], 2), "count": commodity_ct[n]}
        for n in sorted(commodity_scu, key=lambda k: (-commodity_scu[k], k))[:limit]
    ]
    ships = [{"ship": s, "count": c}
             for s, c in sorted(ship_ct.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
    return {**base, "num_haulers": len(haulers), "top_commodities": commodities,
            "top_lanes": lanes, "top_ships": ships}


def derive_market_stats(listings, limit: int = 15) -> dict:
    """Guild marketplace aggregates for the Org Intel Market section, over
    *completed* deals only (the dual-confirm handshake; expired/cancelled
    listings never reach here, so this measures confirmed trades, not ads).
    aUEC volume and the seller board cover sale + auction deals (`final_auec`
    frozen at completion); barter deals are counted on their own — goods-for-
    goods, no aUEC. Pure derivation: returns seller member ids for the endpoint
    to name + rank, and the weekly volume series is added there."""
    auec_volume = items_moved = 0.0
    barter_deals = 0
    traders: set[str] = set()
    seller_auec: dict[str, float] = {}
    seller_deals: dict[str, int] = {}
    item_qty: dict[str, float] = {}
    item_ct: dict[str, int] = {}
    for lst in listings:
        sid = str(lst.get("seller_id") or "")
        bid = str(lst.get("buyer_id") or "")
        if sid:
            traders.add(sid)
        if bid:
            traders.add(bid)
        qty = float(lst.get("qty") or 0)
        items_moved += qty
        name = (lst.get("item_name") or "").strip()
        if name:
            item_qty[name] = item_qty.get(name, 0.0) + qty
            item_ct[name] = item_ct.get(name, 0) + 1
        if lst.get("mode") == "barter":
            barter_deals += 1
            continue
        amt = lst.get("final_auec")
        amt = float(amt) if amt is not None else 0.0
        auec_volume += amt
        if sid:
            seller_auec[sid] = seller_auec.get(sid, 0.0) + amt
            seller_deals[sid] = seller_deals.get(sid, 0) + 1
    top_sellers = [
        {"discord_id": sid, "auec": round(seller_auec[sid], 2),
         "deals": seller_deals.get(sid, 0)}
        for sid in sorted(seller_auec, key=lambda k: (-seller_auec[k], k))[:limit]
    ]
    top_items = [
        {"item": n, "qty": round(item_qty[n], 2), "count": item_ct[n]}
        for n in sorted(item_qty, key=lambda k: (-item_qty[k], k))[:limit]
    ]
    return {
        "num_deals": len(listings),
        "auec_volume": round(auec_volume, 2),
        "items_moved": round(items_moved, 2),
        "num_traders": len(traders),
        "barter_deals": barter_deals,
        "auec_deals": len(listings) - barter_deals,
        "top_sellers": top_sellers,
        "top_items": top_items,
    }


def derive_event_fill(event: dict, signups) -> dict:
    """Fill of an event against its target roster (design: docs/event-planner.md).

    `event` carries `min_players`, `max_players` (None ⇒ unlimited) and a target
    roster `roles=[{role, needed}]`; `signups` is the list of signups, each with
    a `roles` list and a `status` (going | maybe | withdrawn; missing ⇒ going).

    The one rule the headline and the bars disagree on, on purpose: a member
    counts toward **every role they list** for the per-role bars (a medic who'll
    also escort fills both), but `total_going` counts **distinct members** — so a
    5-person op where two people each cover Medical and Escort shows `5 players`
    up top and full Medical *and* Escort bars below, and neither figure lies.
    Pure derivation; the list endpoint embeds this so cards render without N+1."""
    going = [s for s in signups if (s.get("status") or "going") == "going"]

    # Distinct members. UNIQUE(event_id, discord_id) should already guarantee one
    # signup per member, but de-dupe defensively so a stray double never inflates
    # the headcount (or any role bar).
    seen, members = set(), []
    for s in going:
        did = s.get("discord_id")
        if did in seen:
            continue
        seen.add(did)
        members.append(s)
    total = len(members)

    min_players = int(event.get("min_players") or 0)
    max_players = event.get("max_players")
    max_players = int(max_players) if max_players is not None else None

    role_filled: dict[str, int] = {}
    for s in members:
        for role in {r for r in (s.get("roles") or []) if r}:   # per-member set
            role_filled[role] = role_filled.get(role, 0) + 1

    roster = []
    for r in (event.get("roles") or []):
        needed = int(r.get("needed") or 0)
        filled = role_filled.get(r.get("role"), 0)
        roster.append({"role": r.get("role"), "needed": needed, "filled": filled,
                       "short": max(0, needed - filled)})

    return {
        "total_going": total,
        "min_players": min_players,
        "max_players": max_players,
        "spots_left": None if max_players is None else max(0, max_players - total),
        "min_met": total >= min_players,
        "is_full": max_players is not None and total >= max_players,
        "roster": roster,
    }


# How long a no-duration event stays "live" after its start before it's treated as
# finished — events without a set duration have no real end time, so we give them a
# grace window rather than flipping to finished the instant they start.
EVENT_LIVE_GRACE_MIN = 180


def _parse_event_dt(s):
    """Parse a stored event timestamp (UTC ISO8601) to an aware datetime, or None.
    Tolerates the trailing-Z form the same way `_normalize_event_start` does."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def derive_event_phase(event: dict, now_dt: datetime) -> dict:
    """Lifecycle phase of an event, derived purely from its timestamps + status.

    No stored phase column: an event moves Open → Signups closed → Live → Finished
    on its own as the clock passes its signup deadline, start, and end. `cancelled`
    and an explicit `completed` status are the only stored overrides.

      open    — accepting signups (now < signup close)
      closed  — signups locked, not started yet (signup close ≤ now < start)
      live    — under way (start ≤ now < end)
      ended   — finished (now ≥ end, or status 'completed')
      cancelled — explicitly cancelled

    `signup close` is the signup deadline if set, else the start. `end` is
    start + duration, or start + EVENT_LIVE_GRACE_MIN when no duration is set.
    Returns the phase plus the derived `signups_open` flag and the resolved
    `signup_close` / `end_at` ISO strings (None when start is unparseable)."""
    status = event.get("status")
    start = _parse_event_dt(event.get("start_at"))
    deadline = _parse_event_dt(event.get("signup_deadline"))
    signup_close = deadline or start
    if start is not None:
        dur = event.get("duration_min")
        grace = int(dur) if dur else EVENT_LIVE_GRACE_MIN
        end_at = start + timedelta(minutes=grace)
    else:
        end_at = None

    if status == "cancelled":
        phase = "cancelled"
    elif start is None:
        phase = "open"                          # malformed start: leave it joinable
    elif status == "completed" or now_dt >= end_at:
        phase = "ended"
    elif now_dt >= start:
        phase = "live"
    elif signup_close is not None and now_dt >= signup_close:
        phase = "closed"
    else:
        phase = "open"

    return {
        "phase": phase,
        "signups_open": phase == "open",
        "signup_close": signup_close.isoformat() if signup_close else None,
        "end_at": end_at.isoformat() if end_at else None,
    }


# --- event templates: "how does this event differ from its template" --------
# docs/event-operations.md §14.3. An event COPIES its template at creation
# (events.template_snapshot); this compares the event as it stands now against
# that copy, so signups can see "this one's run differently" before they commit.

_TPL_DETAIL_LABELS = (("mission", "Mission"), ("loadout", "Loadout"),
                      ("medical", "Medical"), ("comms", "Comms"),
                      ("roe", "Rules of engagement"), ("prereqs", "Prerequisites"))


def _tpl_fmt(v, kind: str = "", labels: dict | None = None) -> str:
    """One field value as the short text a deviation chip shows."""
    if kind == "roles":
        return ", ".join(f"{r.get('role')} ×{r.get('needed')}" for r in (v or [])) or "none"
    if isinstance(v, list):
        return ", ".join(str(x) for x in v) or "none"
    if v is None or v == "":
        return "—"
    if labels and v in labels:
        return labels[v]
    return str(v)


def event_template_diffs(event: dict, snapshot_event: dict,
                         roe_labels: dict | None = None,
                         snapshot_rules: dict | None = None) -> list[dict]:
    """Fields where `event` (an events row: `type`/`category` lists, `roles`,
    `details`…) departs from the template contents it was created from.

    Returns [{field, label, from, to}] with display strings, in form order.
    The crew-shape fields (types, categories, duration, player counts, roles)
    are always compared — they're what a template exists to fix. Free-text
    fields (places, description, mission details) are compared only where the
    template STATED a value: every event names its own rally point, so "—" →
    "Port Tressler" is not a deviation, but a template's "Heavy armour"
    becoming "Light armour" is. Description reports only that it was edited.
    """
    t = snapshot_event or {}
    out = []

    def add(field, label, a, b, kind="", labels=None):
        out.append({"field": field, "label": label,
                    "from": _tpl_fmt(a, kind, labels), "to": _tpl_fmt(b, kind, labels)})

    def as_set(v):
        return sorted(v or [])

    if as_set(event.get("type")) != as_set(t.get("types")):
        add("types", "Type", t.get("types") or [], event.get("type") or [])
    if as_set(event.get("category")) != as_set(t.get("categories")):
        add("categories", "Category", t.get("categories") or [],
            event.get("category") or [])
    for field, label in (("duration_min", "Duration (min)"),
                         ("min_players", "Min players"),
                         ("max_players", "Max players")):
        a, b = t.get(field), event.get(field)
        if field == "min_players":
            a, b = a or 0, b or 0
        if a != b:
            add(field, label, a, b)
    roles_key = lambda rs: sorted((r.get("role"), int(r.get("needed") or 0))
                                  for r in (rs or []))
    if roles_key(event.get("roles")) != roles_key(t.get("roles")):
        add("roles", "Roles", t.get("roles") or [], event.get("roles") or [], "roles")
    for field, label in (("location", "Rally point"),
                         ("event_location", "Event location")):
        a = (t.get(field) or "").strip()
        if a and a != (event.get(field) or "").strip():
            add(field, label, a, event.get(field))
    a = (t.get("description") or "").strip()
    if a and a != (event.get("description") or "").strip():
        out.append({"field": "description", "label": "Description",
                    "from": None, "to": None, "edited": True})
    td, ed = t.get("details") or {}, event.get("details") or {}
    for key, label in _TPL_DETAIL_LABELS:
        a = (td.get(key) or "").strip()
        if a and a != (ed.get(key) or "").strip():
            add(f"details.{key}", label, a, ed.get(key),
                labels=roe_labels if key == "roe" else None)
    names = lambda cs: [(c.get("name") or "").strip() for c in (cs or [])]
    if t.get("contracts") and names(t.get("contracts")) != names(event.get("contracts")):
        out.append({"field": "contracts", "label": "Contracts",
                    "from": None, "to": None, "edited": True})
    # Payout rules: compared only when the template stated some (a template
    # saved before rules existed has none, and "org default" isn't a change).
    if snapshot_rules is not None and event.get("rules") is not None:
        out.extend(op_rules_diff(snapshot_rules, event.get("rules")))
    return out


# --- operations (docs/event-operations.md §3/§5) ----------------------------
# The running instance of a mission. Pure rules only; storage + permissions
# live in app.py.

OP_PHASES = ("setup", "live", "settle", "closed")

# (from, to) → the action's name. Forward-only, except the two reversals that
# the SC-is-buggy call (§2.1) needs — and those two require a logged reason.
OP_TRANSITIONS = {
    ("setup", "live"): "start",
    ("live", "settle"): "end",
    ("settle", "closed"): "close",
    ("settle", "live"): "resume",
    ("closed", "settle"): "reopen",
}
OP_REASON_ACTIONS = ("resume", "reopen")

# Attendance, in check-in order. `counts` = whether the status means the person
# took part (drives the default share in slice 3 and stats in slice 5).
OP_ATTENDANCE = (
    {"key": "present", "label": "Present", "took_part": True},
    {"key": "late", "label": "Late", "took_part": True},
    {"key": "left_early", "label": "Left early", "took_part": True},
    {"key": "excused", "label": "Excused", "took_part": False},
    {"key": "absent", "label": "Absent", "took_part": False},
)
OP_ATTENDANCE_KEYS = tuple(a["key"] for a in OP_ATTENDANCE)
OP_ATTENDANCE_LABEL = {a["key"]: a["label"] for a in OP_ATTENDANCE}


def op_transition(frm: str, to: str) -> str | None:
    """The action a phase change is, or None when it isn't allowed."""
    return OP_TRANSITIONS.get((frm, to))


def op_attendance_counts(roster) -> dict:
    """Per-status tallies over an op roster, plus `unmarked`, `took_part`,
    `guests` and `total`."""
    out = {k: 0 for k in OP_ATTENDANCE_KEYS}
    out.update(unmarked=0, took_part=0, guests=0, total=0)
    took = {a["key"] for a in OP_ATTENDANCE if a["took_part"]}
    for r in roster or []:
        out["total"] += 1
        if not r.get("discord_id"):
            out["guests"] += 1
        a = r.get("attendance")
        if a in out:
            out[a] += 1
            if a in took:
                out["took_part"] += 1
        else:
            out["unmarked"] += 1
    return out


def derive_op_participation(rows, organizers) -> dict:
    """Participation stats per member (docs/event-operations.md §10), derived
    from CLOSED ops only — a live op's attendance isn't final — and never
    stored, so a guest linked to a member later counts at once.

    `rows`: member roster rows {op_id, discord_id, attendance, signed_up}.
    `organizers`: {op_id: organizer discord_id}.
    → {discord_id: {attended, organized, going, showed}}. `going`/`showed` is
    "showed when signed up": of the ops a member signed up Going for, how many
    they took part in. Excused never counts against anyone, so an excused
    Going row leaves both numbers alone."""
    took = {a["key"] for a in OP_ATTENDANCE if a["took_part"]}
    out: dict = {}

    def slot(did):
        return out.setdefault(str(did), {"attended": 0, "organized": 0, "going": 0, "showed": 0})

    for r in rows or []:
        did = r.get("discord_id")
        if not did:
            continue
        s = slot(did)
        a = r.get("attendance")
        if a in took:
            s["attended"] += 1
        if r.get("signed_up") == "going" and a != "excused":
            s["going"] += 1
            if a in took:
                s["showed"] += 1
    for did in (organizers or {}).values():
        if did:
            slot(did)["organized"] += 1
    return out


# --- op money: rules, split, transfers (docs/event-operations.md §4/§6) ----
# Contracts are NOT here on purpose: a shared contract is paid out by the game
# in equal cuts to everyone who had it shared, so the tool records it and never
# moves that money (§6.1.1). The split only divides what the game left in one
# wallet: loot and resources sold (+ bonuses under the `bonuses` rule).

OP_SHARE_VALUES = (1.0, 0.5, 0.0)
OP_SHARE_LABEL = {1.0: "Full", 0.5: "Half", 0.0: "None"}
OP_BONUS_MODES = ("pool", "keep")
# Loot (§7). Weighted mode's attendance factor is fixed policy, not a knob:
# 1 + 0.1 per op attended in the last 90 days, capped at ×2 — the cap is what
# keeps a veteran with Need vs a recruit with Want at 3:1, not a lock-out.
LOOT_MODES = ("random", "weighted", "round_robin")
LOOT_MODE_LABEL = {"random": "Random", "weighted": "Weighted", "round_robin": "Round robin"}
LOOT_NEED_WEIGHTS = (1.0, 1.25, 1.5, 1.75, 2.0)
LOOT_ELIGIBLE_KEYS = ("present", "late", "left_early", "excused")
LOOT_ATTENDANCE = {"window_days": 90, "per_op": 0.1, "cap": 2.0}
LOOT_INTENTS = ("need", "want", "pass")

OP_DEFAULT_RULES = {
    "shares": {"present": 1.0, "late": 1.0, "left_early": 0.5,
               "excused": 0.0, "absent": 0.0},
    "expenses_first": True,
    "bonuses": "pool",
    "loot": {"mode": "random", "need_weight": 1.5,
             "eligible": ["present", "late", "left_early"], "rotation": None},
}


def normalize_op_rules(raw, base: dict | None = None) -> dict:
    """A full, valid rule set: `raw` over `base` (default: OP_DEFAULT_RULES).
    Unknown keys are dropped; a bad value keeps the base's. Shares snap to the
    three the UI offers (Full / Half / None)."""
    base = base or OP_DEFAULT_RULES
    raw = raw if isinstance(raw, dict) else {}
    bl = base.get("loot") or OP_DEFAULT_RULES["loot"]
    out = {"shares": dict(base.get("shares") or OP_DEFAULT_RULES["shares"]),
           "expenses_first": bool(base.get("expenses_first", True)),
           "bonuses": base.get("bonuses") if base.get("bonuses") in OP_BONUS_MODES else "pool",
           "loot": {"mode": bl.get("mode") if bl.get("mode") in LOOT_MODES else "random",
                    "need_weight": bl.get("need_weight") if bl.get("need_weight") in LOOT_NEED_WEIGHTS else 1.5,
                    "eligible": [k for k in LOOT_ELIGIBLE_KEYS if k in (bl.get("eligible") or [])]
                                or list(OP_DEFAULT_RULES["loot"]["eligible"]),
                    "rotation": bl.get("rotation") or None}}
    for k, v in (raw.get("shares") or {}).items():
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if k in OP_ATTENDANCE_KEYS and fv in OP_SHARE_VALUES:
            out["shares"][k] = fv
    if isinstance(raw.get("expenses_first"), bool):
        out["expenses_first"] = raw["expenses_first"]
    if raw.get("bonuses") in OP_BONUS_MODES:
        out["bonuses"] = raw["bonuses"]
    rl = raw.get("loot") if isinstance(raw.get("loot"), dict) else {}
    if rl.get("mode") in LOOT_MODES:
        out["loot"]["mode"] = rl["mode"]
    try:
        nw = float(rl.get("need_weight")) if rl.get("need_weight") is not None else None
    except (TypeError, ValueError):
        nw = None
    if nw in LOOT_NEED_WEIGHTS:
        out["loot"]["need_weight"] = nw
    if isinstance(rl.get("eligible"), list):
        el = [k for k in LOOT_ELIGIBLE_KEYS if k in rl["eligible"]]
        if el:
            out["loot"]["eligible"] = el
    if "rotation" in rl:
        name = str(rl.get("rotation") or "").strip()[:40]
        out["loot"]["rotation"] = name or None
    return out


def op_rules_diff(a: dict, b: dict) -> list[dict]:
    """Field-level differences from rule set `a` to `b`, as display strings:
    [{field, label, from, to}]. Used for org-default chips, amendments and
    template deviation chips."""
    a, b = normalize_op_rules(a), normalize_op_rules(b)
    out = []
    for key in OP_ATTENDANCE_KEYS:
        x, y = a["shares"][key], b["shares"][key]
        if x != y:
            out.append({"field": f"shares.{key}",
                        "label": f"{OP_ATTENDANCE_LABEL[key]} share",
                        "from": OP_SHARE_LABEL[x], "to": OP_SHARE_LABEL[y]})
    if a["expenses_first"] != b["expenses_first"]:
        yn = lambda v: "paid back first" if v else "not paid back"
        out.append({"field": "expenses_first", "label": "Expenses",
                    "from": yn(a["expenses_first"]), "to": yn(b["expenses_first"])})
    if a["bonuses"] != b["bonuses"]:
        lab = {"pool": "pooled", "keep": "kept by earner"}
        out.append({"field": "bonuses", "label": "Bonuses",
                    "from": lab[a["bonuses"]], "to": lab[b["bonuses"]]})
    la, lb = a["loot"], b["loot"]
    if la["mode"] != lb["mode"]:
        out.append({"field": "loot.mode", "label": "Loot",
                    "from": LOOT_MODE_LABEL[la["mode"]], "to": LOOT_MODE_LABEL[lb["mode"]]})
    if la["need_weight"] != lb["need_weight"]:
        out.append({"field": "loot.need_weight", "label": "Need weight",
                    "from": f"×{la['need_weight']:g}", "to": f"×{lb['need_weight']:g}"})
    if la["eligible"] != lb["eligible"]:
        el = lambda v: ", ".join(OP_ATTENDANCE_LABEL[k] for k in v)
        out.append({"field": "loot.eligible", "label": "Loot eligibility",
                    "from": el(la["eligible"]), "to": el(lb["eligible"])})
    if la["rotation"] != lb["rotation"]:
        out.append({"field": "loot.rotation", "label": "Rotation",
                    "from": la["rotation"] or "this op only", "to": lb["rotation"] or "this op only"})
    return out


# --- loot rolls (§7) ------------------------------------------------------------
# Verifiable: every random/weighted pick is HMAC-SHA256(seed, "<op>:<seq>")
# taken modulo the total of an INTEGER weight table (thousandths), so the
# browser's Verify recomputes the exact same winner with BigInt — no floats.

def loot_seed_hash(seed_hex: str) -> str:
    import hashlib
    return hashlib.sha256(bytes.fromhex(seed_hex)).hexdigest()


def loot_hmac(seed_hex: str, message: str) -> str:
    import hashlib, hmac
    return hmac.new(bytes.fromhex(seed_hex), message.encode(), hashlib.sha256).hexdigest()


def loot_attendance_factor(ops_attended: int) -> float:
    c = LOOT_ATTENDANCE
    return min(c["cap"], round(1 + c["per_op"] * max(0, ops_attended), 4))


def loot_weight_table(candidates: list[dict], mode: str, need_weight: float) -> list[dict]:
    """`candidates` = eligible roster rows in roster order, each with
    {roster_id, name, intent (need|want|pass|None), set_by_name, ops_attended}.
    No answer counts as Want. Pass weighs 0. Returns the rows with
    intent_factor, att_factor, weight (int, thousandths) and odds (0–1)."""
    rows = []
    for c in candidates:
        intent = c.get("intent") or "want"
        att = loot_attendance_factor(c.get("ops_attended") or 0) if mode == "weighted" else 1.0
        inf = (need_weight if intent == "need" else 1.0) if mode == "weighted" else 1.0
        w = 0 if intent == "pass" else int(round(att * inf * 1000))
        rows.append({**c, "intent": intent, "answered": bool(c.get("intent")),
                     "att_factor": att, "intent_factor": inf, "weight": w})
    total = sum(r["weight"] for r in rows)
    for r in rows:
        r["odds"] = (r["weight"] / total) if total else 0.0
    return rows


def loot_pick(seed_hex: str, op_id: int, seq: int, table: list[dict]) -> dict | None:
    """The weighted pick for roll `seq`. Returns {pick, total, index} or None
    when nobody has weight (everyone passed)."""
    total = sum(r["weight"] for r in table)
    if total <= 0:
        return None
    pick = int(loot_hmac(seed_hex, f"{op_id}:{seq}")[:16], 16) % total
    acc = 0
    for i, r in enumerate(table):
        acc += r["weight"]
        if pick < acc:
            return {"pick": pick, "total": total, "index": i}
    return None                                   # unreachable


def loot_rotation_init(roster_ids: list[int], seed_hex: str, op_id: int,
                       first: list[int] | None = None) -> list[int]:
    """The starting rotation: `first` (a named rotation carried across ops, in
    its order) then everyone else in a SEEDED shuffle — the organizer doesn't
    pick who goes first."""
    first = [r for r in (first or []) if r in roster_ids]
    rest = [r for r in roster_ids if r not in first]
    rest.sort(key=lambda r: loot_hmac(seed_hex, f"{op_id}:rotation:{r}"))
    return first + rest


def loot_rotation_next(order: list[int], candidates: list[dict]) -> tuple[int | None, list[int]]:
    """Round robin: the item goes to the first person in `order` who is a
    candidate and didn't Pass (Pass keeps your place). Candidates not yet in
    the rotation join at the back. The winner moves to the back."""
    order = list(order) + [c["roster_id"] for c in candidates if c["roster_id"] not in order]
    live = {c["roster_id"] for c in candidates if (c.get("intent") or "want") != "pass"}
    winner = next((r for r in order if r in live), None)
    if winner is None:
        return None, order
    return winner, [r for r in order if r != winner] + [winner]


def _largest_remainder(total: int, weights: list[float]) -> list[int]:
    """Split integer `total` in proportion to `weights` so the parts sum to
    exactly `total`. Leftover units go to the largest fractional remainders,
    ties to the earlier index (deterministic). Negative totals split by
    magnitude and carry the sign."""
    wsum = sum(weights)
    if wsum <= 0 or total == 0:
        return [0] * len(weights)
    sign = -1 if total < 0 else 1
    mag = abs(total)
    exact = [mag * w / wsum for w in weights]
    parts = [int(e) for e in exact]
    left = mag - sum(parts)
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - parts[i]), i))
    for i in order[:left]:
        parts[i] += 1
    return [sign * p for p in parts]


def derive_op_split(roster: list[dict], ledger: list[dict], rules: dict) -> dict:
    """The money view of an op (§6.2). `roster` rows carry id, attendance,
    share_override; `ledger` rows carry kind income|expense, amount,
    roster_id, bonus, voided_at. Voided entries are ignored.

    Returns {rows: [{roster_id, weight, share, held, bonus_kept, paid, owed,
    balance}], totals: {...}, warnings: [...]}. balance > 0 = this person
    sends money, < 0 = receives it."""
    rules = normalize_op_rules(rules)
    live = [e for e in ledger or [] if not e.get("voided_at")]
    held, kept, paid = {}, {}, {}
    income = poolable = bonus_kept = expenses = 0
    for e in live:
        amt, rid = int(e.get("amount") or 0), e.get("roster_id")
        if e.get("kind") == "expense":
            expenses += amt
            paid[rid] = paid.get(rid, 0) + amt
            continue
        income += amt
        if e.get("bonus") and rules["bonuses"] == "keep":
            bonus_kept += amt
            kept[rid] = kept.get(rid, 0) + amt
        else:
            poolable += amt
            held[rid] = held.get(rid, 0) + amt
    reimburse = rules["expenses_first"]
    # Without payback, an expense is simply the payer's own cost; the pot is
    # the gross and nobody owes them for it.
    pot = poolable - (expenses if reimburse else 0)
    weights = []
    unmarked = 0
    for r in roster or []:
        ov = r.get("share_override")
        if ov is not None:
            w = float(ov)
        elif r.get("attendance"):
            w = rules["shares"].get(r["attendance"], 0.0)
        else:
            w, unmarked = 0.0, unmarked + 1
        weights.append(w)
    shares = _largest_remainder(pot, weights)
    rows = []
    for r, w, sh in zip(roster or [], weights, shares):
        rid = r["id"]
        p_ = paid.get(rid, 0) if reimburse else 0
        owed = sh + p_
        rows.append({"roster_id": rid, "weight": w, "share": sh,
                     "held": held.get(rid, 0), "bonus_kept": kept.get(rid, 0),
                     "paid": paid.get(rid, 0), "owed": owed,
                     "balance": held.get(rid, 0) - owed})
    wsum = sum(weights)
    warnings = []
    if unmarked:
        warnings.append({"key": "unmarked", "n": unmarked})
    if wsum <= 0 and (poolable or expenses):
        warnings.append({"key": "no_shares"})
    if pot < 0:
        warnings.append({"key": "loss", "amount": pot})
    # Money that can't be placed (no one holds a share) must stay visible.
    orphan = [e["roster_id"] for e in live if e.get("roster_id") not in
              {r["id"] for r in roster or []}]
    if orphan:
        warnings.append({"key": "orphan_entries", "n": len(orphan)})
    return {"rows": rows, "warnings": warnings,
            "totals": {"income": income, "poolable": poolable, "bonus_kept": bonus_kept,
                       "expenses": expenses, "pot": pot, "weight_total": wsum,
                       "per_full_share": int(pot / wsum) if wsum > 0 else 0,
                       "reimburse": reimburse}}


def op_residual_balances(balances: dict, committed: list[dict]) -> dict:
    """What each person still has to send (+) / receive (−) once transfers
    already committed to are counted. A committed transfer from A to B of x
    lowers A's remaining send by x and B's remaining receive by x."""
    out = dict(balances)
    for t in committed or []:
        out[t["from_roster"]] = out.get(t["from_roster"], 0) - int(t["amount"])
        out[t["to_roster"]] = out.get(t["to_roster"], 0) + int(t["amount"])
    return out


def plan_op_transfers(balances: dict, order: list | None = None) -> list[dict]:
    """Settle `balances` ({roster_id: + sends / − receives}) with few
    transfers: repeatedly match the largest sender with the largest receiver
    (at most n−1 transfers). Ties break on `order` (roster order), so the
    same inputs always give the same plan. Returns [{from_roster, to_roster,
    amount}]."""
    pos = {rid: i for i, rid in enumerate(order or sorted(balances, key=str))}
    rank = lambda rid: pos.get(rid, len(pos))
    senders = {k: v for k, v in balances.items() if v > 0}
    receivers = {k: -v for k, v in balances.items() if v < 0}
    out = []
    while senders and receivers:
        s_ = max(senders, key=lambda k: (senders[k], -rank(k)))
        r_ = max(receivers, key=lambda k: (receivers[k], -rank(k)))
        amt = min(senders[s_], receivers[r_])
        out.append({"from_roster": s_, "to_roster": r_, "amount": amt})
        senders[s_] -= amt
        receivers[r_] -= amt
        if not senders[s_]:
            del senders[s_]
        if not receivers[r_]:
            del receivers[r_]
    return out


# --- repeat runs (docs/mission-profit-tracker.md §4.1–§4.4, #51) ------------
# A session is a day of the same mission with a crew that comes and goes. The
# leader taps people on and off; each tap writes one edge of a timed STINT
# (in → out, out None = on right now). Runs are the stretches between "Run
# done" taps, and who earned a share of a run is DERIVED from the stints that
# overlap it — never a roster someone builds. Times are epoch seconds.

RUN_MIN_S = 120      # late / left-early LABEL threshold; also "a run this short is a mis-tap" at End session
RUN_EDGE_S = 30      # a stretch that only touches the first/last 30 s of a run as a Run done
                     # carry-over isn't on that run at all (user's call 2026-12-05); anyone
                     # else present gets a share, however short
RUN_BOUNCE_S = 120   # back ON within this of going OFF joins the two stints (§4.2)
RUN_SKEW_S = 60      # a tap stamped this far ahead of the server clock is allowed (clamped)


def plan_stint_tap(stints: list[dict], action: str, at: float, now: float,
                   session_start: float, bounce_s: float = RUN_BOUNCE_S) -> dict:
    """What one on/off tap does to ONE person's stints ({id, in_at, out_at}).

    Returns {"op": "insert", "in_at"} · {"op": "reopen", "stint_id",
    "prev_out"} (bounce merge: the last stint simply carries on) ·
    {"op": "close", "stint_id", "out_at"} — or {"error": key, ...} with key
    already_on | not_on | future | before_session | overlap (+ "until") |
    before_in (+ "in_at"). `at` is the time the tap stands for: now, or an
    earlier time picked with "Earlier…"."""
    if at > now + RUN_SKEW_S:
        return {"error": "future"}
    at = min(at, now)
    rows = sorted(stints or [], key=lambda s: s["in_at"])
    open_ = next((s for s in rows if s.get("out_at") is None), None)
    if action == "on":
        if open_ is not None:
            return {"error": "already_on"}
        if at < session_start:
            return {"error": "before_session"}
        last = rows[-1] if rows else None
        if last is not None and at < last["out_at"]:
            return {"error": "overlap", "until": last["out_at"]}
        if last is not None and at - last["out_at"] <= bounce_s:
            return {"op": "reopen", "stint_id": last["id"], "prev_out": last["out_at"]}
        return {"op": "insert", "in_at": at}
    if action == "off":
        if open_ is None:
            return {"error": "not_on"}
        if at <= open_["in_at"]:
            return {"error": "before_in", "in_at": open_["in_at"]}
        return {"op": "close", "stint_id": open_["id"], "out_at": at}
    return {"error": "bad_action"}


def plan_stint_retime(stints: list[dict], stint_id: int, edge: str, at: float,
                      now: float, session_start: float) -> dict:
    """Move one edge of one stint to `at` ("Earlier…" after a tap). The
    stint must stay positive and must not run into its neighbours; nothing is
    merged by a re-time. Returns {"ok": True, "at"} or {"error": key, ...}."""
    if at > now + RUN_SKEW_S:
        return {"error": "future"}
    at = min(at, now)
    rows = sorted(stints or [], key=lambda s: s["in_at"])
    i = next((k for k, s in enumerate(rows) if s["id"] == stint_id), None)
    if i is None:
        return {"error": "unknown"}
    s = rows[i]
    prev_ = rows[i - 1] if i > 0 else None
    next_ = rows[i + 1] if i + 1 < len(rows) else None
    if edge == "in":
        if at < session_start:
            return {"error": "before_session"}
        if s.get("out_at") is not None and at >= s["out_at"]:
            return {"error": "after_out", "out_at": s["out_at"]}
        if prev_ is not None and at < prev_["out_at"]:
            return {"error": "overlap", "until": prev_["out_at"]}
        return {"ok": True, "at": at}
    if edge == "out":
        if s.get("out_at") is None:
            return {"error": "not_off"}
        if at <= s["in_at"]:
            return {"error": "before_in", "in_at": s["in_at"]}
        if next_ is not None and at > next_["in_at"]:
            return {"error": "overlap", "until": next_["in_at"]}
        return {"ok": True, "at": at}
    return {"error": "bad_edge"}


def check_stint(stints: list[dict], stint_id, in_at: float, out_at: float | None,
                session_start: float, limit: float, allow_open: bool) -> dict:
    """Validate one stint (new: stint_id None, or an edit of `stint_id`)
    against the same person's other stints — the timeline's fix-it-later
    edit (docs/mission-profit-tracker.md §4.2). `limit` = the latest time it
    may reach (now, or when the session ended). out_at None = still on, only
    allowed while the session runs and only for their latest stretch.
    Returns {"ok": True} or {"error": key, ...}: before_session · future ·
    before_in (+in_at) · needs_out · not_latest · overlap (+from, +until)."""
    if in_at < session_start:
        return {"error": "before_session"}
    if in_at > limit + RUN_SKEW_S or (out_at is not None and out_at > limit + RUN_SKEW_S):
        return {"error": "future"}
    if out_at is not None and out_at <= in_at:
        return {"error": "before_in", "in_at": in_at}
    others = [s for s in stints or [] if s["id"] != stint_id]
    if out_at is None:
        if not allow_open:
            return {"error": "needs_out"}
        if any(s["in_at"] >= in_at or s.get("out_at") is None for s in others):
            return {"error": "not_latest"}
    end = out_at if out_at is not None else float("inf")
    for s in sorted(others, key=lambda x: x["in_at"]):
        s_end = s["out_at"] if s.get("out_at") is not None else float("inf")
        if in_at < s_end and end > s["in_at"]:
            return {"error": "overlap", "from": s["in_at"], "until": s.get("out_at")}
    return {"ok": True}


def run_crew(stints: list[dict], run_start: float, run_end: float,
             min_s: float = RUN_MIN_S, edge_s: float = RUN_EDGE_S,
             ended: bool = True) -> list[dict]:
    """Who was on a run, from the session's stints ({person_id, in_at,
    out_at}; out_at None = still on, counted up to `run_end`).

    One row per person on the run, in order of first arrival: {person_id,
    seconds, share, attendance}. Anyone present gets one equal share (the
    org's split, §4.4), however short their time: a run logged after the
    fact has everyone tapped on a few seconds apart (user's call
    2026-12-05, session 18 on dev). Only EDGE slivers don't count, and a
    person whose only time on the run is slivers isn't on it at all (not
    listed): a stretch carried over from the run before and ended within
    `edge_s` of this run's start (checked off right after Run done), or one
    begun within `edge_s` of this run's end, well after its start, that
    carries on past it (tapped on just before Run done: they're on the
    next run). The second needs `ended` (the current run has no end yet).
    `attendance` is a LABEL for the record: present / late (first on more
    than min_s after the start) / left_early (last off more than min_s
    before the end); it never changes the share."""
    per: dict = {}
    for s in stints or []:
        tin = float(s["in_at"])
        tout = float(s["out_at"]) if s.get("out_at") is not None else None
        a = max(tin, run_start)
        b = min(tout if tout is not None else run_end, run_end)
        if b <= a:
            continue
        carried_off = tin < run_start and tout is not None and tout <= run_start + edge_s
        joined_at_end = (ended and tin >= run_end - edge_s and tin > run_start + edge_s
                         and (tout is None or tout >= run_end))
        if carried_off or joined_at_end:
            continue
        p = per.setdefault(s["person_id"], {"person_id": s["person_id"], "seconds": 0.0,
                                            "first": a, "last": b})
        p["seconds"] += b - a
        p["first"] = min(p["first"], a)
        p["last"] = max(p["last"], b)
    out = []
    for p in sorted(per.values(), key=lambda p: (p["first"], str(p["person_id"]))):
        if p["first"] > run_start + min_s:
            att = "late"
        elif p["last"] < run_end - min_s:
            att = "left_early"
        else:
            att = "present"
        out.append({"person_id": p["person_id"], "seconds": int(round(p["seconds"])),
                    "share": 1, "attendance": att})
    return out


def _round_exact(values: dict) -> dict:
    """Round exact (Fraction) amounts to whole aUEC ONCE, largest remainder,
    so the rounded parts add up to the rounded total (no aUEC leaks per step)."""
    from fractions import Fraction
    import math
    if not values:
        return {}
    total = round(sum(values.values(), Fraction(0)))
    floors = {k: math.floor(v) for k, v in values.items()}
    left = total - sum(floors.values())
    order = sorted(values, key=lambda k: (-(values[k] - floors[k]), str(k)))
    for k in order[:max(0, left)]:
        floors[k] += 1
    return floors


def loot_carried_weights(lines: list[dict]) -> dict | None:
    """How much each run carried, from the loot lines a sale sells (#51
    §4.9.1): {run_id: total qty}. None when the lines don't share one unit
    (32 SCU and 6 crates can't be added up), so the caller splits evenly."""
    if not lines or len({str(x["unit"]) for x in lines}) != 1:
        return None
    out: dict = {}
    for x in lines:
        out[x["run_id"]] = out.get(x["run_id"], 0) + float(x["qty"])
    return out if all(v > 0 for v in out.values()) else None


def session_split(crews: dict, entries: list[dict], fixed: dict | None = None) -> dict:
    """The money of a repeat-runs session (docs/mission-profit-tracker.md
    §4.3/§4.5, #51 slice 2) — one list for the whole session, not one per run.

    `crews` = {run_id: [person_id with a share]} (from run_crew). `entries` =
    live sales/expenses: {id, kind income|expense, amount, holder (person who
    holds the sale / paid the expense), covers {run_id: weight}}. Each entry is
    divided across the runs it covers by weight (even = all 1; an uneven split
    stores the typed amounts as weights), then each run's part equally among
    that run's crew. Expenses come off before the split and are paid back to
    whoever paid them — but only on a run that has had a sale: an expense on a
    run with nothing sold yet is HELD (nobody is charged for fuel before there
    is cargo money, and its payer is paid back once the run sells). Amounts
    are summed exactly across every run and rounded once per person.

    Returns {rows: {person: {share, kept, held, paid, owed, balance, runs}},
    runs: {run_id: {income, expenses, pot, crew}}, unplaced, held_expenses,
    totals}. balance > 0 = this person sends money, < 0 = receives it (as
    derive_op_split). Money on a run with nobody sharing it can't be placed:
    it stays with whoever holds it (`kept`) and shows in `unplaced`.

    `fixed` = {person: aUEC}: amounts the leader typed (user's call
    2026-12-05: a leader just types what someone gets). A fixed person's
    share IS that amount; everyone else shares what's left of the split, in
    proportion to their normal share. If the amounts no longer fit (more
    than the split, or nobody left to take the rest while it isn't exact),
    they're ignored and `fixed_ignored` is True, so a voided sale can never
    leave a split that doesn't add up."""
    from fractions import Fraction
    zero = Fraction(0)

    def parts(e):
        covers = {k: Fraction(v) for k, v in (e.get("covers") or {}).items() if Fraction(v) > 0}
        wsum = sum(covers.values(), zero)
        return {k: Fraction(int(e["amount"])) * w / wsum for k, w in covers.items()} if wsum else {}

    run_income: dict = {}
    for e in entries or []:
        if e["kind"] != "expense":
            for rid, part in parts(e).items():
                run_income[rid] = run_income.get(rid, zero) + part
    share_x: dict = {}       # each person's exact share of the pots
    credit_x: dict = {}      # expenses they paid that count (paid back)
    keep_x: dict = {}        # unplaceable money that stays with its holder
    held: dict = {}
    paid: dict = {}
    runs = {rid: {"income": zero, "expenses": zero, "crew": len(set(c))}
            for rid, c in (crews or {}).items()}
    unplaced = zero
    pending = zero
    for e in entries or []:
        amt = int(e["amount"])
        expense = e["kind"] == "expense"
        holder = e["holder"]
        if expense:
            paid[holder] = paid.get(holder, 0) + amt
        else:
            held[holder] = held.get(holder, 0) + amt
        split_parts = parts(e)
        if not split_parts:              # covers nothing: it stays with its holder
            unplaced += -amt if expense else amt
            if expense:
                credit_x[holder] = credit_x.get(holder, zero) + amt
            keep_x[holder] = keep_x.get(holder, zero) + (-amt if expense else amt)
            continue
        for rid, part in split_parts.items():
            if expense and not run_income.get(rid):
                pending += part           # held until the run sells
                continue
            r = runs.setdefault(rid, {"income": zero, "expenses": zero, "crew": 0})
            r["expenses" if expense else "income"] += part
            if expense:
                credit_x[holder] = credit_x.get(holder, zero) + part
            signed = -part if expense else part
            crew = sorted(set((crews or {}).get(rid) or []), key=str)
            if not crew:
                unplaced += signed
                keep_x[holder] = keep_x.get(holder, zero) + signed
                continue
            for p in crew:
                share_x[p] = share_x.get(p, zero) + signed / len(crew)
    fix = {p: Fraction(int(a)) for p, a in (fixed or {}).items() if a is not None}
    fixed_ignored = False
    if fix:
        pool = sum(share_x.values(), zero)
        rest = {p: v for p, v in share_x.items() if p not in fix}
        rest_sum = sum(rest.values(), zero)
        left_over = pool - sum(fix.values(), zero)
        if pool > 0 and left_over >= 0 and (rest_sum > 0 or left_over == 0):
            for p in rest:
                share_x[p] = left_over * rest[p] / rest_sum if rest_sum else zero
            share_x.update(fix)
        else:
            fixed_ignored, fix = True, {}
    people = set(share_x) | set(keep_x) | set(held) | set(paid)
    # What each person is owed (share + kept + expenses paid back) is rounded
    # ONCE; it adds up to everything held, so the balances add up to zero.
    owed = _round_exact({p: share_x.get(p, zero) + keep_x.get(p, zero) + credit_x.get(p, zero)
                         for p in people})
    shares = _round_exact({p: share_x.get(p, zero) for p in people})
    on_runs: dict = {}
    for rid, crew in (crews or {}).items():
        if run_income.get(rid):
            for p in set(crew):
                on_runs[p] = on_runs.get(p, 0) + 1
    rows = {}
    for p in sorted(people, key=str):
        rows[p] = {"share": shares.get(p, 0), "kept": round(keep_x.get(p, zero)),
                   "held": held.get(p, 0), "paid": paid.get(p, 0),
                   "paid_back": round(credit_x.get(p, zero)), "owed": owed.get(p, 0),
                   "balance": held.get(p, 0) - owed.get(p, 0), "runs": on_runs.get(p, 0),
                   "fixed": p in fix}
    income = sum(held.values())
    expenses = sum(paid.values())
    return {"rows": rows,
            "runs": {rid: {"income": round(r["income"]), "expenses": round(r["expenses"]),
                           "pot": round(r["income"] - r["expenses"]), "crew": r["crew"]}
                     for rid, r in runs.items()},
            "unplaced": round(unplaced), "held_expenses": round(pending),
            "fixed_ignored": fixed_ignored,
            "split_total": round(sum(share_x.values(), zero)),
            "totals": {"income": income, "expenses": expenses, "pot": income - expenses}}


# --- fleet roster / squad organizer (#20) ----------------------------------
# The plan (groups + assignments) is a layer over the signups. These pure helpers
# turn the three stored lists (groups, assignments, going-signups) into the board
# the client renders and the Discord manifest — no DB, no I/O.

GROUP_KINDS = ("squad", "squadron", "crew", "section", "wing")

# uexcorp is_* role flags → the specialist seat they imply, in priority order.
# A role-specialized ship gets one flavored seat in its default template.
SHIP_ROLE_FLAGS = (
    ("is_medical", "Medic"), ("is_mining", "Mining Op"),
    ("is_salvage", "Salvage Op"), ("is_refuel", "Fuel Op"),
    ("is_repair", "Repair Op"), ("is_science", "Science Op"),
    ("is_datarunner", "Data Op"),
)


def ship_seat_template(crew, traits=()) -> list[str]:
    """A default seat layout for a `crew`-size ship (design:
    docs/fleet-roster-squad-organizer.md, #20 v1.1). `traits` is a set of the
    ship's uexcorp is_* role flags, which flavor one specialist seat (a medical
    ship gets a Medic, a mining ship a Mining Op). Pure + deterministic so the
    ships feed, the endpoint, and the tests share one source of truth.

    Returns exactly `crew` seat labels: Pilot, Co-Pilot (crew>=2), an optional
    specialist seat, then Turret 1..N to fill the rest. Suggestions only — the
    organizer freely renames a seat when assigning."""
    try:
        n = int(crew)
    except (TypeError, ValueError):
        n = 1
    n = max(1, min(n, 50))
    traits = set(traits)
    seats = ["Pilot"]
    if n >= 2:
        seats.append("Co-Pilot")
    specialist = next((label for flag, label in SHIP_ROLE_FLAGS if flag in traits), None)
    if specialist and len(seats) < n:
        seats.append(specialist)
    turret = 1
    while len(seats) < n:
        seats.append(f"Turret {turret}")
        turret += 1
    return seats[:n]


def derive_roster_board(groups, assignments, signups, names=None) -> dict:
    """Assemble the organizer's roster board (design: docs/fleet-roster-squad-organizer.md).

    Inputs are the three stored lists for one event:
      `groups`      — [{id, parent_id, name, kind, ship, capacity, leader_id, notes, sort}]
      `assignments` — [{discord_id, group_id, slot}]
      `signups`     — event signups ([{discord_id, roles, status}])
    `names` optionally maps discord_id → display name (else a short stub is used).

    Only members who are a *going* signup can hold a seat, so an assignment whose
    member has withdrawn (or was never a signup) is dropped — the plan self-heals
    as the roster changes. Returns:

      {groups: [{...group, members: [{discord_id, name, slot, is_leader}],
                 filled, capacity, short}],
       unassigned: [{discord_id, name, roles}],   # going members with no seat
       assigned_count, total_going}

    Groups keep their stored order; each carries its members (leader first) and a
    fill/capacity readout. Pure derivation so the endpoint fans it out N+1-free."""
    names = names or {}

    def nm(did):
        return names.get(did) or f"Member {str(did)[-4:]}"

    going = {}
    for s in signups:
        if (s.get("status") or "going") == "going":
            going[s.get("discord_id")] = s        # UNIQUE keeps this one-per-member

    by_group: dict[int, list] = {}
    seated = set()
    for a in assignments:
        did = a.get("discord_id")
        if did not in going or did in seated:      # withdrawn / stray double
            continue
        seated.add(did)
        by_group.setdefault(a.get("group_id"), []).append(a)

    out_groups = []
    for g in groups:
        gid = g.get("id")
        leader = g.get("leader_id")
        members = []
        for a in by_group.get(gid, []):
            did = a.get("discord_id")
            members.append({"discord_id": did, "name": nm(did),
                            "slot": a.get("slot") or "", "is_leader": did == leader})
        # Leader first, then by name for a stable, readable order.
        members.sort(key=lambda m: (not m["is_leader"], m["name"].lower()))
        cap = g.get("capacity")
        cap = int(cap) if cap not in (None, "") else None
        filled = len(members)
        out_groups.append({
            "id": gid, "parent_id": g.get("parent_id"), "name": g.get("name"),
            "kind": g.get("kind"), "ship": g.get("ship"), "notes": g.get("notes"),
            "leader_id": leader, "sort": g.get("sort") or 0,
            "members": members, "filled": filled, "capacity": cap,
            "short": None if cap is None else max(0, cap - filled),
        })

    unassigned = [
        {"discord_id": did, "name": nm(did), "roles": s.get("roles") or []}
        for did, s in going.items() if did not in seated
    ]
    unassigned.sort(key=lambda m: m["name"].lower())

    return {
        "groups": out_groups,
        "unassigned": unassigned,
        "assigned_count": len(seated),
        "total_going": len(going),
    }


def build_event_manifest(event, board) -> str:
    """Render a roster board as Discord-flavored markdown — the op order at a
    glance, ready to paste or auto-post (#18). `event` supplies the header
    (title/start/rally); `board` is a derive_roster_board() result. Pure text."""
    lines = [f"**{event.get('title') or 'Event'} — Fleet Manifest**"]
    start = _parse_event_dt(event.get("start_at"))
    if start:
        # Discord renders <t:…> in each viewer's timezone; an op order without
        # its H-hour isn't an op order.
        ts = int(start.timestamp())
        lines.append(f"Starts: <t:{ts}:F> (<t:{ts}:R>)")
    where = event.get("location")
    if where:
        lines.append(f"Rally: {where}")
    lines.append("")

    for g in board.get("groups", []):
        head = g["name"]
        bits = []
        if g.get("ship"):
            bits.append(g["ship"])
        cap = g.get("capacity")
        bits.append(f"{g['filled']}/{cap}" if cap is not None else f"{g['filled']}")
        head += f" ({', '.join(bits)})"
        lines.append(f"__{head}__")
        if g["members"]:
            for m in g["members"]:
                tag = " ⭐" if m["is_leader"] else ""
                seat = f" — {m['slot']}" if m["slot"] else ""
                lines.append(f"• {m['name']}{seat}{tag}")
        else:
            lines.append("• _(empty)_")
        lines.append("")

    pool = board.get("unassigned", [])
    if pool:
        lines.append(f"__Unassigned ({len(pool)})__")
        for m in pool:
            lines.append(f"• {m['name']}")
    return "\n".join(lines).rstrip()


def _qty(v) -> float:
    """Coerce a stored quantity to a float, treating junk as 0."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def derive_inventory_rollup(rows) -> list[dict]:
    """Org inventory rollup (design: docs/org-inventory-goals.md).

    SC has no shared org storage, so the "org inventory" is never a stored total —
    it's this derived `SUM(qty) GROUP BY item` over every member's attributed
    pledges. `rows` is the inventory ledger ([{item_id, item_name, unit, qty,
    owner_id, location, ...}]). Returns one entry per item, biggest total first:

      {item_id, name, unit, total, holders (distinct owners),
       by_owner: [{owner_id, qty}], by_location: [{location, qty}],
       by_quality: [{quality, qty}], by_band: [{band, qty, lots: [{quality, qty}]}]}

    Pure derivation so the endpoint can fan it out without an N+1; the per-owner /
    per-location / per-quality breakdowns power the expandable rows in the
    #/inventory view. `by_quality` keys on the exact lot quality (#151; None =
    unrated), best first — the game stacks per value, so the org sees the lots
    it actually has rather than one blended number."""
    items: dict[str, dict] = {}
    for r in rows or []:
        iid = r.get("item_id")
        qty = _qty(r.get("qty"))
        # Empty rows never enter the rollup: a holding at 0 is either stock the
        # member has run out of or the shell an un-gathered goal pledge hangs off,
        # and neither is materials the org can count on.
        if not iid or qty <= 0:
            continue
        it = items.get(iid)
        if it is None:
            it = items[iid] = {
                "item_id": iid,
                "name": r.get("item_name") or iid,
                "unit": r.get("unit"),
                "total": 0.0,
                "by_owner": {},
                "by_location": {},
                "by_quality": {},
            }
        it["total"] += qty
        owner = r.get("owner_id")
        it["by_owner"][owner] = it["by_owner"].get(owner, 0.0) + qty
        loc = (r.get("location") or "").strip() or "—"
        it["by_location"][loc] = it["by_location"].get(loc, 0.0) + qty
        q = r.get("quality")
        q = int(q) if isinstance(q, (int, float)) else None
        it["by_quality"][q] = it["by_quality"].get(q, 0.0) + qty

    out = []
    for it in items.values():
        by_owner = sorted(({"owner_id": o, "qty": q} for o, q in it["by_owner"].items()),
                          key=lambda x: x["qty"], reverse=True)
        by_location = sorted(({"location": l, "qty": q} for l, q in it["by_location"].items()),
                             key=lambda x: x["qty"], reverse=True)
        # Best quality first, unrated last.
        by_quality = sorted(({"quality": q, "qty": n} for q, n in it["by_quality"].items()),
                            key=lambda x: (x["quality"] is None, -(x["quality"] or 0)))
        # Band-grouped view (#151 step 5): one row per exact Q value is
        # unreadable at org scale, so the org sees B8…B1 + unrated (the game's
        # planned folder view), each carrying its exact lots for the expand.
        bands: dict = {}
        for lot in by_quality:
            b = quality_band(lot["quality"])
            grp = bands.setdefault(b, {"band": b, "qty": 0.0, "lots": []})
            grp["qty"] += lot["qty"]
            grp["lots"].append(lot)
        by_band = sorted(bands.values(), key=lambda g: (g["band"] is None, -(g["band"] or 0)))
        out.append({
            "item_id": it["item_id"], "name": it["name"], "unit": it["unit"],
            "total": it["total"], "holders": len(it["by_owner"]),
            "by_owner": by_owner, "by_location": by_location,
            "by_quality": by_quality, "by_band": by_band,
        })
    out.sort(key=lambda x: x["total"], reverse=True)
    return out


def quality_band(quality) -> int | None:
    """The approximate scanner band (B1–B8) for a Q0–1000 lot quality — ⌈q ÷ 125⌉
    with a floor of 1 (Q0 is B1). None for an unrated lot. The frontend's
    `qualityBand` is the same rule; the in-game mapping is unverified, so every
    surface labels it ≈."""
    if quality is None:
        return None
    try:
        q = int(quality)
    except (TypeError, ValueError):
        return None
    return max(1, min(8, -(-q // 125)))


def lot_qualifies(quality, min_q) -> bool:
    """Does a lot of `quality` (None = unrated) satisfy a line's `min_q` floor?
    No floor → always. Unrated → yes (the org can't verify; blocking would punish
    every pre-#151 row — the caller reports the qty as `unrated` instead). Q0 is
    station-bought, a real value, and fails any floor ≥ 1."""
    try:
        floor = int(min_q or 0)
    except (TypeError, ValueError):
        floor = 0
    if floor <= 0 or quality is None:
        return True
    try:
        return int(quality) >= floor
    except (TypeError, ValueError):
        return True


def derive_goal_progress(goal: dict, inventory_rows) -> dict:
    """Fill of a procurement goal against its line items (design:
    docs/org-inventory-goals.md).

    `goal` carries `line_items=[{item_id, item_name, unit, qty_needed}]`;
    `inventory_rows` are the contributions earmarked to this goal (the ledger rows
    with `goal_id == goal id`). Returns per-line `{item_id, name, unit, needed,
    have, pct, short}` plus an overall `pct` and a `per_contributor` breakdown.

    A contribution row may carry a `short` — the part its member has pledged but
    not actually logged as stock yet ("I'll go gather it"). Pledges still count
    toward `have`, because a promise is what the goal board is *for*; the promised
    total rides alongside as `promised` (per line and per contributor) so the org
    can tell secured materials from ones still in the ground.

    The pinned rule: a line's `pct` is `have/needed` capped at 100, but the
    headline `overall_pct` is `total have / total needed` summed *across lines*
    (also capped) — so a goal one line over and one line short doesn't read as
    "done" off the average. `have` per line sums only contributions of that item,
    so a stray contribution of an off-list item doesn't inflate any line.
    `is_met` is true when every line is fully covered.

    Quality gating (#151 step 2): a line with `min_q` counts only lots whose
    `quality` meets it — `have` is the qualifying qty, `have_low` the under-floor
    qty (reported, never counted; it's real material the org holds, just not
    for THIS line). An unrated lot (quality None) qualifies but its qty rides
    along as `unrated` so the board says how much of the fill is unverified;
    Q0 (station-bought) is a real value and does NOT qualify against a floor.
    A line without `min_q` is unchanged: everything counts."""
    minq_by_item = {li.get("item_id"): int(li.get("min_q") or 0)
                    for li in (goal.get("line_items") or [])}
    # Sum contributed quantity per item, and total contributed per member — each
    # with the still-being-gathered part tracked alongside it.
    have_by_item: dict[str, float] = {}
    low_by_item: dict[str, float] = {}
    unrated_by_item: dict[str, float] = {}
    promised_by_item: dict[str, float] = {}
    by_contributor: dict[str, float] = {}
    low_by_contributor: dict[str, float] = {}
    promised_by_contributor: dict[str, float] = {}
    delivered_by_item: dict[str, float] = {}
    delivered_by_contributor: dict[str, float] = {}
    for r in inventory_rows or []:
        iid = r.get("item_id")
        qty = _qty(r.get("qty"))
        promised = min(_qty(r.get("short")), qty)
        # Handed over (#48 v2): never more than the stocked part of the pledge.
        delivered = min(_qty(r.get("delivered")), qty - promised)
        owner = r.get("owner_id")
        if not lot_qualifies(r.get("quality"), minq_by_item.get(iid, 0)):
            low_by_item[iid] = low_by_item.get(iid, 0.0) + qty
            low_by_contributor[owner] = low_by_contributor.get(owner, 0.0) + qty
            by_contributor.setdefault(owner, 0.0)
            continue
        if iid:
            have_by_item[iid] = have_by_item.get(iid, 0.0) + qty
            promised_by_item[iid] = promised_by_item.get(iid, 0.0) + promised
            if minq_by_item.get(iid) and r.get("quality") is None:
                unrated_by_item[iid] = unrated_by_item.get(iid, 0.0) + qty
        by_contributor[owner] = by_contributor.get(owner, 0.0) + qty
        promised_by_contributor[owner] = promised_by_contributor.get(owner, 0.0) + promised
        if delivered > 0:
            if iid:
                delivered_by_item[iid] = delivered_by_item.get(iid, 0.0) + delivered
            delivered_by_contributor[owner] = delivered_by_contributor.get(owner, 0.0) + delivered

    lines, total_need, total_have, all_met = [], 0.0, 0.0, True
    for li in (goal.get("line_items") or []):
        iid = li.get("item_id")
        needed = _qty(li.get("qty_needed"))
        have = have_by_item.get(iid, 0.0)
        # A line counts at most its need toward the overall fill, so over-supplying
        # one item can't paper over a shortfall on another.
        total_need += needed
        total_have += min(have, needed) if needed > 0 else have
        pct = 100.0 if needed <= 0 else min(100.0, have / needed * 100.0)
        if needed > 0 and have < needed:
            all_met = False
        promised = min(promised_by_item.get(iid, 0.0), have)
        line = {
            "item_id": iid,
            "name": li.get("item_name") or iid,
            "unit": li.get("unit"),
            "needed": needed,
            "have": have,
            "pct": round(pct, 1),
            "short": max(0.0, needed - have),
            # Of what's committed: how much is stock somebody has actually logged
            # vs. still promised. `have` = on_hand + promised, always.
            "promised": promised,
            "on_hand": have - promised,
            # Of the on-hand part, how much is already at the drop-off (#48 v2).
            "delivered": min(delivered_by_item.get(iid, 0.0), have - promised),
        }
        # A quality floor (craft goals: recipe minimum max'd with the member's
        # slider asks; any goal: a hand-set floor for contract hand-ins) gates
        # the count — under-floor and unrated qty are reported beside it.
        if li.get("min_q"):
            line["min_q"] = int(li["min_q"])
            line["have_low"] = low_by_item.get(iid, 0.0)
            line["unrated"] = unrated_by_item.get(iid, 0.0)
        lines.append(line)

    overall = 100.0 if total_need <= 0 else min(100.0, total_have / total_need * 100.0)
    per_contributor = sorted(
        ({"owner_id": o, "qty": q,
          "promised": min(promised_by_contributor.get(o, 0.0), q),
          **({"delivered": delivered_by_contributor[o]} if delivered_by_contributor.get(o) else {}),
          **({"low": low_by_contributor[o]} if low_by_contributor.get(o) else {})}
         for o, q in by_contributor.items()),
        key=lambda x: x["qty"], reverse=True)
    return {
        "lines": lines,
        "overall_pct": round(overall, 1),
        "is_met": bool(lines) and all_met,
        "per_contributor": per_contributor,
    }


# Smallest raise (aUEC) a new bid must clear over the standing high bid, so the
# next-minimum the UI shows and the endpoint enforces agree.
MIN_BID_INCREMENT = 1


def derive_auction_state(listing: dict, offers, now: datetime) -> dict:
    """Live state of a marketplace listing's bidding (design: docs/marketplace.md).

    `listing` carries `mode`, `start_price`, `buyout_auec`, `ends_at`, `status`;
    `offers` is the child rows ([{id, bidder_id, amount_auec, status, created_at}]).
    Returns the standing high bid + bidder, whether the listing is closed, the
    computed winner (auctions only), and the next minimum acceptable bid.

    Two rules the tests pin:
      * **Tie-break by arrival** — equal aUEC amounts never displace an earlier
        bid, so the first to reach a price holds the lead (bids are scanned oldest
        first and a later equal amount doesn't beat the standing high).
      * **Buyout short-circuit** — if any bid meets `buyout_auec`, the auction is
        closed instantly and won by the *earliest* bid that hit the buyout, even
        before `ends_at`.

    Pure derivation; the endpoints embed it (and lazily flip a closed auction to
    pending/expired on read, like the cargo run's arrival check) so there's no
    background job. Non-auction modes get a usable `bid_count` / `high_bid` too."""
    mode = listing.get("mode")
    status = listing.get("status")
    # A struck or dead listing is closed regardless of the clock.
    terminal = status in ("pending", "completed", "cancelled", "expired")

    # Standing bids: active (or already-accepted) aUEC offers, oldest first so the
    # tie-break favors the earliest bid at any given amount.
    bids = [o for o in (offers or [])
            if o.get("amount_auec") is not None
            and (o.get("status") or "active") in ("active", "accepted")]
    bids.sort(key=lambda o: (o.get("created_at") or "", o.get("id") or 0))

    high = None
    for o in bids:
        # Strictly greater, so a later equal amount can't unseat the earlier bid.
        if high is None or _qty(o.get("amount_auec")) > _qty(high.get("amount_auec")):
            high = o
    high_bid = _qty(high.get("amount_auec")) if high else None
    high_bidder = high.get("bidder_id") if high else None

    buyout = listing.get("buyout_auec")
    buyout = _qty(buyout) if buyout is not None else None
    bought_out, buyout_winner = False, None
    if buyout is not None and buyout > 0:
        for o in bids:                      # oldest first → earliest to hit it wins
            if _qty(o.get("amount_auec")) >= buyout:
                bought_out, buyout_winner = True, o
                break

    ends = _parse_event_dt(listing.get("ends_at"))
    time_up = ends is not None and now >= ends
    is_closed = terminal or bought_out or time_up

    winner_id, winning_amount = None, None
    if is_closed and mode == "auction":
        win = buyout_winner or high
        if win is not None:
            winner_id = win.get("bidder_id")
            winning_amount = _qty(win.get("amount_auec"))

    start = listing.get("start_price")
    start = _qty(start) if start is not None else 0.0
    next_min_bid = high_bid + MIN_BID_INCREMENT if high_bid is not None else start

    return {
        "bid_count": len(bids),
        "high_bid": high_bid,
        "high_bidder": high_bidder,
        "is_closed": is_closed,
        "bought_out": bought_out,
        "time_up": time_up,
        "winner_id": winner_id,
        "winning_amount": winning_amount,
        "next_min_bid": next_min_bid,
        "ends_at": listing.get("ends_at"),
    }


# ---------------------------------------------------------------------------
#
#   BLUEPRINT CRAFT COMMISSIONS (#25)
#
#   Pure helpers over the committed blueprint feed (poi/blueprints.json,
#   distilled by tools/sync_blueprints.py from the SC Wiki API — design:
#   docs/blueprint-craft-commissions.md). A blueprint record:
#     {name, cat, time_s, default, aspects: [
#        {slot, kind: 'resource'|'item', input, scu|qty, min_q?, sel?,
#         mods: [{prop, dir, mode: 'multiplier'|'additive',
#                 ranges: [{q0, q1, v0, v1}]}]}]}
#
# ---------------------------------------------------------------------------


def blueprint_manifest(bp: dict, qty: float = 1) -> dict:
    """The materials bill for crafting `qty` of a blueprint, aggregated across
    both ingredient kinds: resources (ore/refined, SCU) and items (countable
    gems, units). Duplicate inputs across slots sum; a demanded min quality
    max-wins (the crafter has to satisfy the strictest slot). Powers the
    commission manifest panel and the Discord post."""
    qty = max(float(qty or 1), 1.0)
    res: dict[str, dict] = {}
    items: dict[str, dict] = {}
    for a in bp.get("aspects") or []:
        name = a.get("input")
        if not name:
            continue
        min_q = int(a.get("min_q") or 0)
        if a.get("kind") == "item":
            row = items.setdefault(name, {"input": name, "qty": 0, "slots": [], "min_q": 0})
            row["qty"] += (a.get("qty") or 0) * qty
        else:
            row = res.setdefault(name, {"input": name, "scu": 0.0, "slots": [], "min_q": 0})
            row["scu"] = round(row["scu"] + (a.get("scu") or 0.0) * qty, 6)
        row["slots"].append(a.get("slot"))
        row["min_q"] = max(row["min_q"], min_q)
    time_s = bp.get("time_s") or 0
    return {
        "resources": sorted(res.values(), key=lambda r: -r["scu"]),
        "items": sorted(items.values(), key=lambda r: -r["qty"]),
        "time_s": time_s,
        "total_time_s": round(time_s * qty),
        "max_min_q": max([r["min_q"] for r in (*res.values(), *items.values())] or [0]),
    }


def blueprint_goal_lines(bp: dict, qty: float, resolve, input_qs: dict | None = None) -> dict:
    """Turn a blueprint's materials manifest into procurement-goal line items —
    the bridge that lets a member seed a "collect everything to craft X" goal
    straight from a recipe (Resource Manager × the blueprint feed). `resolve`
    is a callback mapping a material name to a catalog item ({item_id, name} or
    None); the app passes commodity-slug resolution. Resource inputs become SCU
    line items, gem/item inputs become "each" counts (the manifest quantity is a
    count, so the unit is fixed by kind, not inherited from the catalog), and
    each line carries the strictest min-quality demanded — the recipe's own
    minimum max'd with the member's per-slot quality asks (`input_qs`, {slot: q}
    from the spec-builder sliders) across every slot consuming that input.
    Advisory, since inventory doesn't track quality. Inputs that don't resolve
    to a catalog item are returned in `unmapped` so the caller can warn instead
    of silently dropping them."""
    man = blueprint_manifest(bp, qty)
    req_by_input: dict[str, int] = {}
    for a in bp.get("aspects") or []:
        q = (input_qs or {}).get(a.get("slot"))
        if a.get("input") and q:
            name = a["input"]
            req_by_input[name] = max(req_by_input.get(name, 0), int(q))
    lines, unmapped = [], []
    for rows, qkey, unit in ((man["resources"], "scu", "SCU"),
                             (man["items"], "qty", "each")):
        for r in rows:
            name = r.get("input")
            item = resolve(name) if name else None
            if not item:
                if name:
                    unmapped.append(name)
                continue
            lines.append({
                "item_id": item["item_id"],
                "item_name": item.get("name") or name,
                "unit": unit,
                "qty_needed": round(float(r.get(qkey) or 0), 6),
                "min_q": max(int(r.get("min_q") or 0), req_by_input.get(name, 0)),
            })
    return {"lines": lines, "unmapped": unmapped}


def blueprint_material_cost(bp: dict, price_of) -> dict:
    """Estimated aUEC cost of ONE craft's materials (#25.1 §12). `price_of` maps
    an input material name to an aUEC-per-SCU reference (or None). Only resource
    (SCU) inputs are priced — gem/item ingredients are counts with no per-unit
    price source yet, so they degrade into `unpriced` alongside resources the
    price feed doesn't know. `total` is None when nothing priced at all. Scales
    linearly with craft count, so callers multiply client-side."""
    man = blueprint_manifest(bp, 1)
    total, priced_any, unpriced = 0.0, False, []
    for r in man["resources"]:
        p = price_of(r.get("input"))
        if p:
            total += float(p) * float(r.get("scu") or 0)
            priced_any = True
        else:
            unpriced.append(r["input"])
    unpriced += [r["input"] for r in man["items"]]
    return {"total": round(total) if priced_any else None, "unpriced": unpriced}


def _mod_extremes(mod: dict) -> tuple[float, float]:
    """The lowest/highest value a modifier can reach across its full quality
    span (piecewise segments included — endpoints are the extremes of a linear
    segment, so scanning endpoints is exact)."""
    vals = [v for r in mod.get("ranges") or [] for v in (r.get("v0"), r.get("v1"))
            if v is not None]
    if not vals:
        return (1.0, 1.0)
    return (min(vals), max(vals))


def blueprint_stat_drivers(bp: dict) -> list[dict]:
    """Invert a blueprint's aspects→modifiers into the spec-builder vocabulary:
    per finished stat, which slot/input drives it and over what effect range
    ("Damage Mitigation ← Shell (Stileron): ×0.85–×1.15"). Where several aspects
    drive one stat, the combined range composes across them — multiplicatively
    for multiplier mods, additively for additive ones (independent sliders)."""
    stats: dict[str, dict] = {}
    for a in bp.get("aspects") or []:
        for m in a.get("mods") or []:
            prop = m.get("prop")
            if not prop:
                continue
            lo, hi = _mod_extremes(m)
            entry = stats.setdefault(prop, {
                "prop": prop, "dir": m.get("dir") or "higher",
                "mode": m.get("mode") or "multiplier", "drivers": []})
            entry["drivers"].append({
                "slot": a.get("slot"), "input": a.get("input"), "kind": a.get("kind"),
                "v_min": lo, "v_max": hi, "mode": m.get("mode") or "multiplier",
                "ranges": m.get("ranges") or []})
    out = []
    for entry in stats.values():
        c_lo, c_hi = None, None
        for d in entry["drivers"]:
            if c_lo is None:
                c_lo, c_hi = d["v_min"], d["v_max"]
            elif d["mode"] == "additive":
                c_lo, c_hi = c_lo + d["v_min"], c_hi + d["v_max"]
            else:
                c_lo, c_hi = c_lo * d["v_min"], c_hi * d["v_max"]
        entry["combined_min"] = round(c_lo, 6)
        entry["combined_max"] = round(c_hi, 6)
        out.append(entry)
    return sorted(out, key=lambda e: e["prop"])


def blueprint_quality_effect(mod: dict, q: float) -> float:
    """A modifier's value at input quality `q` (0–1000): piecewise-linear
    interpolation over its ranges. `q` clamps to the covered span; a gap
    between segments (e.g. 0–500 / 501–1000) resolves to the nearer edge.
    Additive-mode values are integer steps in the data, so they round."""
    ranges = sorted(mod.get("ranges") or [], key=lambda r: (r.get("q0") or 0))
    if not ranges:
        return 1.0
    q = max(min(float(q), ranges[-1].get("q1") or 1000), ranges[0].get("q0") or 0)
    seg = ranges[0]
    for r in ranges:
        q0 = r.get("q0") or 0
        if q0 <= q:
            seg = r
        if q0 <= q <= (r.get("q1") if r.get("q1") is not None else 1000):
            seg = r
            break
    q0, q1 = seg.get("q0") or 0, seg.get("q1") if seg.get("q1") is not None else 1000
    v0, v1 = seg.get("v0"), seg.get("v1")
    if v0 is None or v1 is None:
        return 1.0
    if q1 <= q0:
        val = v1
    else:
        t = (max(min(q, q1), q0) - q0) / (q1 - q0)
        val = v0 + (v1 - v0) * t
    if (mod.get("mode") or "multiplier") == "additive":
        return float(round(val))
    return round(val, 6)


def blueprint_stat_preview(bp: dict, qualities: dict | None = None) -> list[dict]:
    """The expected finished stats at given per-aspect input qualities
    (`{slot: q}`, default 500 = base). Same-stat modifiers across aspects
    compose multiplicatively (multiplier mode) / additively (additive mode) —
    an *estimate*, clearly labeled so in the UI; the app never pretends it can
    verify in-game stats."""
    qualities = qualities or {}
    out = []
    for entry in blueprint_stat_drivers(bp):
        val = None
        for d in entry["drivers"]:
            q = qualities.get(d["slot"], 500)
            eff = blueprint_quality_effect({"mode": d["mode"], "ranges": d["ranges"]}, q)
            if val is None:
                val = eff
            elif d["mode"] == "additive":
                val += eff
            else:
                val *= eff
        out.append({"prop": entry["prop"], "dir": entry["dir"], "mode": entry["mode"],
                    "value": round(val, 6) if val is not None else None})
    return out


def pledged_slot_qualities(bp: dict, rows, resolve) -> dict:
    """What the goal's pledges would actually feed each crafting slot (#151
    step 3). For each aspect with an input material, the RATED contributions of
    that material (`rows` = goal contributions carrying `item_id`/`qty`/
    `quality`; `resolve(input name) -> catalog item | None`) collapse to one
    qty-weighted average quality — the fabricator averages mixed lots by
    volume, so that's the honest single number. Unrated lots can't inform a
    stat, so they only ride along as `unrated_qty`. Returns
    `{slot: {q, qty, lots, unrated_qty}}` for slots with at least one rated
    pledge; slots with none are absent (the caller falls back to the ask)."""
    by_item: dict[str, dict] = {}
    for r in rows or []:
        iid = r.get("item_id")
        qty = _qty(r.get("qty"))
        if not iid or qty <= 0:
            continue
        acc = by_item.setdefault(iid, {"w": 0.0, "qty": 0.0, "lots": 0, "unrated_qty": 0.0})
        q = r.get("quality")
        if q is None:
            acc["unrated_qty"] += qty
            continue
        try:
            qv = float(q)
        except (TypeError, ValueError):
            acc["unrated_qty"] += qty
            continue
        acc["w"] += qv * qty
        acc["qty"] += qty
        acc["lots"] += 1
    out: dict[str, dict] = {}
    for a in bp.get("aspects") or []:
        slot, name = a.get("slot"), a.get("input")
        if not slot or not name:
            continue
        item = resolve(name)
        acc = by_item.get((item or {}).get("item_id")) if item else None
        if not acc or acc["qty"] <= 0:
            continue
        out[slot] = {"q": int(round(acc["w"] / acc["qty"])), "qty": acc["qty"],
                     "lots": acc["lots"], "unrated_qty": acc["unrated_qty"]}
    return out


def derive_unlock_progress(spec: dict, holders_by_key: dict, scope_ids, names: dict | None = None) -> dict:
    """Progress of a blueprint-UNLOCK goal (docs/blueprint-readiness.md): the
    lines are recipes, the count is MEMBERS. `spec` = {blueprints, target:
    {mode: count|pct, value}, playstyle}; `holders_by_key` = {key: [member
    ids]}; `scope_ids` = the members the target is measured over (those
    carrying the playstyle tag, or everyone); `names` = {key: recipe name}.
    Per recipe `have` = scope members holding it, `needed` = the count, or
    ⌈pct% × scope⌉ (min 1); `is_met` when every recipe meets its target.
    `per_contributor` is recipes-held per scope member (the shape the board
    already renders), `missing` per recipe = scope members still without it.
    A count target above the scope size can never be met — reported as-is so
    the organiser sees it rather than a silently capped bar."""
    scope = [str(m) for m in (scope_ids or [])]
    scope_set = set(scope)
    tgt = spec.get("target") or {}
    mode, val = tgt.get("mode") or "count", float(tgt.get("value") or 1)
    if mode == "pct":
        needed = max(1, int(-(-len(scope) * min(100.0, max(0.0, val)) // 100))) if scope else 1
    else:
        needed = max(1, int(val))
    lines: list = []
    all_met, total_have, held_by = True, 0, {}
    for key in spec.get("blueprints") or []:
        holders = [str(h) for h in holders_by_key.get(key, []) if str(h) in scope_set]
        have = len(holders)
        pct = 100.0 if needed <= 0 else min(100.0, have / needed * 100.0)
        if have < needed:
            all_met = False
        total_have += min(have, needed)
        for h in holders:
            held_by[h] = held_by.get(h, 0) + 1
        lines.append({
            "item_id": key, "key": key, "name": (names or {}).get(key) or key, "unit": "members",
            "needed": needed, "have": have, "pct": round(pct, 1),
            "short": max(0, needed - have), "promised": 0, "on_hand": have,
            "holders": holders, "missing": [m for m in scope if m not in set(holders)],
        })
    n = len(lines)
    overall = 100.0 if n == 0 else min(100.0, total_have / (needed * n) * 100.0)
    per_contributor = sorted(({"owner_id": m, "qty": c, "promised": 0} for m, c in held_by.items()),
                             key=lambda x: (-x["qty"], x["owner_id"]))
    return {"lines": lines, "overall_pct": round(overall, 1), "is_met": bool(lines) and all_met,
            "per_contributor": per_contributor, "scope_size": len(scope), "needed": needed,
            "target": {"mode": mode, "value": val}}


SURVEY_GOAL_MODES = ("sightings", "surveyors")


def derive_survey_goal_progress(spec: dict, zone: dict | None, evidence) -> dict:
    """Progress of a SURVEY goal (#37.1 §11.2): "log N sightings in this area",
    or "get N different members surveying it".

    `evidence` = (owner_handle, epoch) per piece of evidence in the zone as it
    is NOW (a re-fence moves the count, deliberately: the goal is about the
    place, and the place is what the zone says it is). Only evidence at or
    after `spec.since` counts. Membership is retroactive, so without that
    baseline a goal declared over ground the org already works would be born
    complete, measuring nothing the leader asked for (§11.3). What came before
    is reported as `before`, so the page can say so rather than hide it.

    `zone` = {name, kind} or None when the zone has been deleted; a goal over
    a missing zone reads 0 and can't be met. Returns the materials-goal shape
    (one line, unit sightings|marks|surveyors) so the board renders it as-is."""
    tgt = spec.get("target") or {}
    mode = tgt.get("mode") if tgt.get("mode") in SURVEY_GOAL_MODES else "sightings"
    needed = max(1, int(float(tgt.get("value") or 1)))
    since = float(spec.get("since") or 0.0)
    counted, before = [], 0
    for handle, ts in (evidence if zone is not None else []):
        if ts is not None and ts >= since:
            counted.append(handle)
        else:
            before += 1
    per: dict[str, int] = {}
    for h in counted:
        if h:
            per[h] = per.get(h, 0) + 1
    have = len(counted) if mode == "sightings" else len(per)
    if mode == "surveyors":
        unit = "surveyors"
    else:
        unit = "sightings" if (zone or {}).get("kind") == "surface" else "marks"
    pct = min(100.0, have / needed * 100.0)
    line = {"item_id": f"zone:{spec.get('zone_id')}", "key": spec.get("zone_id"),
            "name": (zone or {}).get("name") or "(deleted area)", "unit": unit,
            "needed": needed, "have": have, "pct": round(pct, 1),
            "short": max(0, needed - have), "promised": 0, "on_hand": have}
    per_contributor = sorted(
        ({"owner_id": h, "display_name": h, "qty": n, "promised": 0}
         for h, n in per.items()),
        key=lambda x: (-x["qty"], x["owner_id"]))
    return {"lines": [line], "overall_pct": round(pct, 1),
            "is_met": zone is not None and have >= needed,
            "per_contributor": per_contributor, "needed": needed,
            "counted": len(counted), "before": before,
            "target": {"mode": mode, "value": needed}}


def craftable_from_holdings(bp: dict, holdings, resolve) -> dict:
    """What a member could craft RIGHT NOW from their free stock (blueprint
    library page). `holdings` = their inventory rows (`item_id`, `available`
    — pledged qty is not free — and `quality`); `resolve(input name)` → catalog
    item or None. Per slot the need is filled from the member's lots BEST
    QUALITY FIRST, the way a crafter loads the fabricator, and the quality of
    that fill is reported (qty-weighted over its rated part; unrated lots are
    drawn once rated ones run out and can't inform a stat). Returns
    {ok, crafts, quality, slots:[{slot, input, need, have, ok, q, unrated,
    assumed}], stat_preview} — `quality` is the LOWEST slot quality (the
    marketplace's "overall = weakest input" rule), None when nothing is
    rated; a slot with no rated lot is `assumed` (base 500) for the preview."""
    lots_by_item: dict[str, list] = {}
    for r in holdings or []:
        iid = r.get("item_id")
        free = _qty(r.get("available", r.get("qty")))
        if not iid or free <= 0:
            continue
        q = r.get("quality")
        try:
            q = int(q) if q is not None else None
        except (TypeError, ValueError):
            q = None
        lots_by_item.setdefault(iid, []).append((q, free))
    slots, qualities, crafts, ok_all = [], {}, None, True
    for a in bp.get("aspects") or []:
        slot, name = a.get("slot"), a.get("input")
        if not slot or not name:
            continue
        need = float(a.get("qty") if a.get("kind") == "item" else (a.get("scu") or 0.0)) or 0.0
        item = resolve(name)
        # A slot's quality floor (e.g. Clearcut: Iron ≥ Q800) rules lots out
        # the same way a goal line's min_q does — unrated passes, flagged.
        floor = int(a.get("min_q") or 0)
        lots = sorted((l for l in lots_by_item.get((item or {}).get("item_id"), [])
                       if lot_qualifies(l[0], floor)),
                      key=lambda l: (l[0] is None, -(l[0] or 0)))   # best first, unrated last
        have = sum(f for _, f in lots)
        ok = need <= 0 or have + 1e-9 >= need
        # Fill the need best-first; weight the rated part.
        left, w, rated, unrated = need, 0.0, 0.0, 0.0
        for q, free in lots:
            if left <= 1e-9:
                break
            take = min(free, left)
            left -= take
            if q is None:
                unrated += take
            else:
                w += q * take
                rated += take
        q_fill = int(round(w / rated)) if rated > 0 else None
        row = {"slot": slot, "input": name, "need": need, "have": have, "ok": ok,
               "q": q_fill, "unrated": unrated, "assumed": q_fill is None,
               **({"min_q": floor} if floor > 1 else {})}
        slots.append(row)
        qualities[slot] = q_fill if q_fill is not None else 500
        if need > 0:
            n = int((have + 1e-9) // need) if have + 1e-9 >= need else 0
            crafts = n if crafts is None else min(crafts, n)
        ok_all = ok_all and ok
    rated_qs = [r["q"] for r in slots if r["q"] is not None]
    return {
        "ok": bool(slots) and ok_all,
        "crafts": crafts or 0,
        "quality": min(rated_qs) if rated_qs else None,
        "slots": slots,
        "stat_preview": blueprint_stat_preview(bp, qualities) if slots else [],
    }


def commission_board_state(listing: dict, offers) -> dict:
    """Live quote state of a craft-request listing for its board card / detail
    view (mirrors derive_auction_state's role, much simpler: no tie-breaks or
    winner derivation — the requester picks a quote manually). Best quote =
    the lowest active aUEC amount; a lapsed needed-by date just expires the
    request (no winner), which the endpoint settles lazily on read."""
    quotes = [o for o in (offers or [])
              if o.get("amount_auec") is not None
              and (o.get("status") or "active") in ("active", "accepted")]
    amounts = [_qty(o.get("amount_auec")) for o in quotes]
    budget = listing.get("price_auec")
    return {
        "quote_count": len(quotes),
        "best_quote": min(amounts) if amounts else None,
        "budget": _qty(budget) if budget is not None else None,
        "ends_at": listing.get("ends_at"),
    }


# ---------------------------------------------------------------------------
# Halo Finder (#31) — Aaron Halo QT-drop geometry + planner.
#
# The Aaron Halo is Stanton's ring asteroid belt (between Crusader's and
# ArcCorp's orbits). It has no quantum markers: you QT *through* it between two
# ordinary markers and manually exit partway. This module answers "set
# destination X, jump, exit when the HUD distance-to-destination readout hits
# D" for a chosen density band or a custom POI inside the belt — plus a staging
# leg when no clean direct chord exists, and post-drop classification of the
# next /showlocation fix. Full design: docs/halo-finder.md.
# ---------------------------------------------------------------------------

HALO_SYSTEM = "Stanton"
HALO_ATTRIBUTION = "Band survey: CaptSheppard / Cornerstone — cstone.space"

# Band model from "Aaron Halo — Detailed Shape and Density Survey",
# CaptSheppard / Cornerstone (cstone.space; surveyed 3.16.1, unchanged through
# 4.x). Datum: the Stanton starmap marker == our system origin (0,0,0) — NOT
# the star container, which sits offset ~(0.136, 1.294, 2.923) Gm. Bands are
# origin-centered cylindrical annuli about the z=0 plane. All values meters.
# `peak_m` is the surveyed densest radius; `density` is the relative peak
# density (band 5 ≈ 3× any other) for the picker strip — geometry only, spawn
# data is server-side.
HALO_BANDS = [
    {"band": 1,  "inner_m": 19_673_000e3, "outer_m": 19_715_000e3, "peak_m": 19_702_000e3, "half_height_m": 625e3,   "density": 0.30},
    {"band": 2,  "inner_m": 19_815_000e3, "outer_m": 19_914_000e3, "peak_m": 19_857_000e3, "half_height_m": 2_070e3, "density": 0.30},
    {"band": 3,  "inner_m": 19_914_000e3, "outer_m": 20_071_000e3, "peak_m": 19_995_000e3, "half_height_m": 4_046e3, "density": 0.25},
    {"band": 4,  "inner_m": 20_129_000e3, "outer_m": 20_230_000e3, "peak_m": 20_168_000e3, "half_height_m": 2_912e3, "density": 0.30},
    {"band": 5,  "inner_m": 20_230_000e3, "outer_m": 20_407_000e3, "peak_m": 20_320_000e3, "half_height_m": 4_998e3, "density": 1.00},
    {"band": 6,  "inner_m": 20_407_000e3, "outer_m": 20_540_000e3, "peak_m": 20_471_000e3, "half_height_m": 5_000e3, "density": 0.35},
    {"band": 7,  "inner_m": 20_540_000e3, "outer_m": 20_750_000e3, "peak_m": 20_662_000e3, "half_height_m": 4_998e3, "density": 0.30},
    {"band": 8,  "inner_m": 20_793_000e3, "outer_m": 20_968_000e3, "peak_m": 20_881_000e3, "half_height_m": 3_487e3, "density": 0.25},
    {"band": 9,  "inner_m": 21_046_000e3, "outer_m": 21_132_000e3, "peak_m": 21_082_000e3, "half_height_m": 2_400e3, "density": 0.20},
    {"band": 10, "inner_m": 21_159_000e3, "outer_m": 21_299_000e3, "peak_m": 21_207_000e3, "half_height_m": 2_008e3, "density": 0.25},
]

# The starmap dataset ships a placeholder POI "Aaron Halo - Band" (id 8000)
# sitting at (0,0,0) — never geometry, never a candidate.
HALO_PLACEHOLDER_POI_IDS = frozenset({8000})

# The drop point must sit well before the destination marker's auto-arrival
# deceleration; closer than this and the ship starts braking inside the window.
HALO_DROP_MIN_M = 200_000e3

# Celestial-body obstruction margin: the game refuses QT routes that graze a
# body, so candidate chords are tested against body_radius × this factor.
HALO_BODY_MARGIN = 1.2

# POI mode: a direct chord that already passes within this of the target is
# "good enough" — don't bother scanning staged (T, M) pairs.
HALO_POI_MISS_GOOD_M = 20_000e3


def body_volumes(nav: NavData, system: str, margin: float = HALO_BODY_MARGIN) -> list[dict]:
    """Obstruction volumes for every celestial body in `system` (star, planets,
    moons), shaped like hazard_volumes entries so segment_hits works unchanged.
    `body_r` keeps the unmargined radius for chord_obstructed's endpoint rule.
    Body positions are static in SC, so callers may build these once. Note the
    Stanton star is NOT at the origin — its container position is used."""
    return [{"kind": "sphere", "a": c.pos, "b": None,
             "r": c.body_radius * margin, "body_r": c.body_radius,
             "warning_id": None, "system": c.system, "body": c.name}
            for c in nav.containers.values()
            if c.system == system and c.is_body]


def chord_obstructed(p0, p1, volumes) -> bool:
    """Body-obstruction test for a candidate QT chord (halo planner).

    Unlike a raw segment_hits pass, a margined volume that CONTAINS a chord
    endpoint must not veto the chord outright: a station in low orbit (e.g.
    Baijini Point, 910 km from ArcCorp's center vs a 960 km margin sphere) sits
    inside its planet's margin bubble, and the game happily lets you QT out of
    orbit. For endpoint-containing volumes the chord is blocked only if it dips
    DEEPER toward the body than the endpoint already sits (floored at the hard
    body radius — surface outposts sit at/under the dataset's body sphere, and
    the real move is "lift off, jump to something overhead"). The safety margin
    applies unchanged to every body the chord merely flies past."""
    for v in volumes or ():
        d = _seg_point_dist(p0, p1, v["a"])
        if d >= v["r"]:
            continue                       # clears the margin sphere entirely
        contained = [x for x in (dist3(p0, v["a"]), dist3(p1, v["a"])) if x < v["r"]]
        if contained and v.get("body_r") is not None:
            floor = min([v["body_r"]] + contained)
            if d >= floor * 0.999:         # tolerance: the endpoint itself is
                continue                   # often the segment's closest point
        return True
    return False


def halo_band(n: int) -> dict:
    """Band row by 1-based band number; ValueError outside 1–10."""
    if not isinstance(n, int) or not 1 <= n <= len(HALO_BANDS):
        raise ValueError(f"unknown halo band {n!r}")
    return HALO_BANDS[n - 1]


# Off-plane slack for the *system* discriminator (halo_contains). The belt disk
# itself is thin (band half-heights ≤ 5000 km), but a drop can exit QT well off
# the plane; 1 Gm is generous for any realistic fix yet still a razor-thin torus
# (2 Gm tall, ~1.6 Gm wide, at ~20 Gm radius) — far too specific for a genuine
# Pyro/Nyx deep-space fix to land in by coincidence.
HALO_PLANE_TOLERANCE_M = 1.0e9


def halo_contains(pos) -> bool:
    """True when `pos` lies inside the Aaron Halo ring envelope: cylindrical
    radius within the band table AND near the ecliptic. The halo is centered on
    the Stanton system origin at ~20 Gm radius, a region no Pyro/Nyx body
    occupies — so this is a reliable landmark for disambiguating a deep-space
    fix's system (see system_at). Broader than halo_locate's per-band lookup:
    void gaps and off-plane fixes at halo radius still count as "in the halo"
    for system purposes."""
    r = math.hypot(pos[0], pos[1])
    return (HALO_BANDS[0]["inner_m"] <= r <= HALO_BANDS[-1]["outer_m"]
            and abs(pos[2]) <= HALO_PLANE_TOLERANCE_M)


def _ring_crossings(p0, p1, r_m: float) -> list[float]:
    """The t values in (0,1) where segment p0->p1 crosses cylindrical radius
    r_m about the origin — a quadratic in the xy components only (the belt is
    an annulus about the z=0 plane; at ≤5,000 km of z over ~20 Gm of radius the
    3D and cylindrical radii agree within ~1 km). Sorted ascending; tangent
    grazes (double roots) return nothing."""
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    a = dx * dx + dy * dy
    if a == 0.0:
        return []
    b = 2.0 * (p0[0] * dx + p0[1] * dy)
    c = p0[0] * p0[0] + p0[1] * p0[1] - r_m * r_m
    disc = b * b - 4.0 * a * c
    if disc <= 0.0:
        return []
    s = math.sqrt(disc)
    return sorted(t for t in ((-b - s) / (2.0 * a), (-b + s) / (2.0 * a))
                  if 0.0 < t < 1.0)


def _crossing_steepness_deg(p0, p1, pc) -> float:
    """How radially the chord p0->p1 crosses the ring at point pc: 90° = dead
    radial (short window, precise radius control), 0° = tangential graze
    (stretched window, sloppy radius)."""
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    chord = math.hypot(dx, dy)
    radial = math.hypot(pc[0], pc[1])
    if chord == 0.0 or radial == 0.0:
        return 90.0
    cos_r = abs((dx * pc[0] + dy * pc[1]) / (chord * radial))
    return math.degrees(math.asin(min(1.0, cos_r)))


def halo_band_crossings(p0, p1, band: dict) -> list[dict]:
    """Crossing intervals of `band` along the chord p0->p1, in travel order.

    Roots of the inner/outer radii partition the segment; each sub-interval
    whose midpoint radius lies inside the annulus AND whose ends are within the
    band's half-height is a crossing. Distances are 3D (what the in-game HUD
    distance-to-destination readout shows). Each interval:
      {t_enter, t_peak, t_exit, enter_m, peak_m, exit_m, crossing_xyz,
       star_dist_peak_m, steep_deg}
    where *_m = distance from that point to the destination p1, t_peak is the
    densest-radius crossing (or the radial extremum clipped to the interval
    when the chord never reaches the peak radius), and star_dist_peak_m is the
    drop point's distance to the Stanton origin marker (the patch-proof
    fallback readout)."""
    h = band["half_height_m"]
    d = (p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2])

    def P(t):
        return (p0[0] + t * d[0], p0[1] + t * d[1], p0[2] + t * d[2])

    events = [0.0] + sorted(set(_ring_crossings(p0, p1, band["inner_m"])
                                + _ring_crossings(p0, p1, band["outer_m"]))) + [1.0]
    out = []
    for t0, t1 in zip(events, events[1:]):
        pm = P((t0 + t1) / 2.0)
        if not band["inner_m"] <= math.hypot(pm[0], pm[1]) <= band["outer_m"]:
            continue
        pe, px = P(t0), P(t1)
        if abs(pe[2]) > h or abs(px[2]) > h:
            continue                     # crosses the radius but over/under the rocks
        peak_ts = [t for t in _ring_crossings(p0, p1, band["peak_m"]) if t0 <= t <= t1]
        if peak_ts:
            tp = peak_ts[0]
        else:
            # Chord stays on one side of the densest radius: aim for the radial
            # extremum (xy perigee/apogee), clipped into the interval.
            a2 = d[0] * d[0] + d[1] * d[1]
            t_star = -(p0[0] * d[0] + p0[1] * d[1]) / a2 if a2 else (t0 + t1) / 2.0
            tp = min(max(t_star, t0), t1)
        pp = P(tp)
        out.append({
            "t_enter": t0, "t_peak": tp, "t_exit": t1,
            "enter_m": dist3(pe, p1), "peak_m": dist3(pp, p1), "exit_m": dist3(px, p1),
            "crossing_xyz": pp,
            "star_dist_peak_m": math.dist(pp, (0.0, 0.0, 0.0)),
            "steep_deg": _crossing_steepness_deg(p0, p1, pp),
        })
    return out


def halo_locate(pos) -> dict:
    """Classify a position fix against the band model: inside a band (or at a
    band radius but off-plane), in a void between bands, or outside the belt
    entirely. Pure cylindrical-radius + z lookup — the post-drop verdict and
    the navigator's in-belt chip."""
    r, z = math.hypot(pos[0], pos[1]), pos[2]
    view = {"r_m": r, "z_m": z}
    for b in HALO_BANDS:
        if b["inner_m"] <= r <= b["outer_m"]:
            view.update({
                "status": "band" if abs(z) <= b["half_height_m"] else "band_offplane",
                "band": b["band"],
                "inside_m": r - b["inner_m"],       # radial depth past the inner edge
                "to_outer_m": b["outer_m"] - r,
                "off_peak_m": r - b["peak_m"],      # signed: + = outside the densest radius
                "half_height_m": b["half_height_m"],
            })
            return view
    if r < HALO_BANDS[0]["inner_m"]:
        view.update({"status": "outside", "side": "inward",
                     "near_band": 1, "to_belt_m": HALO_BANDS[0]["inner_m"] - r})
        return view
    if r > HALO_BANDS[-1]["outer_m"]:
        view.update({"status": "outside", "side": "outward",
                     "near_band": HALO_BANDS[-1]["band"],
                     "to_belt_m": r - HALO_BANDS[-1]["outer_m"]})
        return view
    for a, b in zip(HALO_BANDS, HALO_BANDS[1:]):
        if a["outer_m"] < r < b["inner_m"]:
            view.update({"status": "void",
                         "between": [a["band"], b["band"]],
                         "to_inner_band_m": r - a["outer_m"],
                         "to_outer_band_m": b["inner_m"] - r})
            return view
    return view      # unreachable with a well-formed band table


def _seg_sphere_ts(p0, p1, c, r_m: float) -> list[float]:
    """The t values in [0,1] where segment p0->p1 crosses the sphere |P-c|=r_m
    (full 3D — used for the POI-mode drop window). Clipped to the segment."""
    d = (p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2])
    f = (p0[0] - c[0], p0[1] - c[1], p0[2] - c[2])
    a = d[0] * d[0] + d[1] * d[1] + d[2] * d[2]
    if a == 0.0:
        return []
    b = 2.0 * (f[0] * d[0] + f[1] * d[1] + f[2] * d[2])
    k = f[0] * f[0] + f[1] * f[1] + f[2] * f[2] - r_m * r_m
    disc = b * b - 4.0 * a * k
    if disc <= 0.0:
        return []
    s = math.sqrt(disc)
    return sorted(min(1.0, max(0.0, t))
                  for t in ((-b - s) / (2.0 * a), (-b + s) / (2.0 * a)))


def _minmax_norm(vals: list[float]) -> list[float]:
    lo, hi = min(vals), max(vals)
    span = hi - lo
    return [(v - lo) / span if span else 0.5 for v in vals]


def _halo_band_candidate(s_pos, marker, m_pos, band: dict, volumes) -> dict | None:
    """One scored-scan candidate: the chord s_pos->marker crossed against a
    band. None when the chord misses the band (radius or z-height), the drop
    would land inside the marker's auto-arrival approach, or a celestial body
    obstructs the plotted route (the game refuses to plot those)."""
    crossings = halo_band_crossings(s_pos, m_pos, band)
    if not crossings:
        return None
    cross = crossings[0]                  # first along the travel direction
    if cross["exit_m"] < HALO_DROP_MIN_M:
        return None
    if volumes and chord_obstructed(s_pos, m_pos, volumes):
        return None
    plotted_m = dist3(s_pos, m_pos)
    return {
        "marker": marker, "m_pos": m_pos, "cross": cross,
        "second": crossings[1] if len(crossings) > 1 else None,
        "window_m": cross["enter_m"] - cross["exit_m"],
        "flown_m": plotted_m - cross["peak_m"],
        "plotted_m": plotted_m,
    }


# Arrival plans (#37 routing fix): the shortest jump worth planning at all.
# Below this you're effectively already there — sublight it.
HALO_ARRIVAL_MIN_M = 1_000e3
# Cost sanity for staging (#37 routing fix): a staged in-pocket hit must not
# cost an order of magnitude more flying than a direct near-miss that a short
# sublight creep would close. Ratios, tunable.
HALO_STAGE_COST_X = 10.0          # staged total flown vs direct flown
HALO_DIRECT_MISS_OK_X = 3.0       # direct miss acceptable within N × envelope


def _halo_arrival_candidate(s_pos, marker, m_pos, p_star, volumes) -> dict | None:
    """Arrival-mode candidate (#37 routing fix): the aim marker itself sits
    inside/at the target, so the plan is simply "jump to the marker and let
    the jump COMPLETE" — you arrive in the rocks. No early exit means no
    reaction window, so neither the HALO_DROP_MIN_M run-up floor nor the
    between-endpoints clamp applies (they exist for early-exit drops; this is
    the QV-Breaker-station-inside-the-field case they were blind to). The
    chord still has to be clear and long enough to quantum at all."""
    plotted = dist3(s_pos, m_pos)
    if plotted < HALO_ARRIVAL_MIN_M:
        return None
    if volumes and chord_obstructed(s_pos, m_pos, volumes):
        return None
    return {
        "marker": marker, "m_pos": m_pos, "miss_m": dist3(m_pos, p_star),
        "arrival": True,
        "cross": {"t_enter": 1.0, "t_peak": 1.0, "t_exit": 1.0,
                  "enter_m": 0.0, "peak_m": 0.0, "exit_m": 0.0,
                  "crossing_xyz": m_pos,
                  "star_dist_peak_m": math.dist(m_pos, (0.0, 0.0, 0.0)),
                  "steep_deg": None},
        "second": None, "window_m": 0.0,
        "flown_m": plotted, "plotted_m": plotted,
    }


def _halo_poi_candidate(s_pos, marker, m_pos, p_star, volumes) -> dict | None:
    """POI-mode candidate: closest approach of the chord s_pos->marker to the
    target point. None when the approach clamps to an endpoint (the chord
    doesn't actually pass the target), the drop point sits too close to the
    marker, or the chord is obstructed."""
    d = (m_pos[0] - s_pos[0], m_pos[1] - s_pos[1], m_pos[2] - s_pos[2])
    L2 = d[0] * d[0] + d[1] * d[1] + d[2] * d[2]
    if L2 == 0.0:
        return None
    t = ((p_star[0] - s_pos[0]) * d[0] + (p_star[1] - s_pos[1]) * d[1]
         + (p_star[2] - s_pos[2]) * d[2]) / L2
    if not 0.0 < t < 1.0:
        return None
    pc = (s_pos[0] + t * d[0], s_pos[1] + t * d[1], s_pos[2] + t * d[2])
    drop_m = dist3(pc, m_pos)
    if drop_m < HALO_DROP_MIN_M:
        return None
    if volumes and chord_obstructed(s_pos, m_pos, volumes):
        return None
    miss_m = dist3(pc, p_star)
    # Reaction window: the stretch of the chord within (miss + slack) of the
    # target — exit anywhere inside it and you're never much worse than the
    # best-case miss.
    slack = max(miss_m, 25_000e3)
    ts = _seg_sphere_ts(s_pos, m_pos, p_star, miss_m + slack)
    t0, t1 = (ts[0], ts[-1]) if len(ts) >= 2 else (t, t)
    p_in = (s_pos[0] + t0 * d[0], s_pos[1] + t0 * d[1], s_pos[2] + t0 * d[2])
    p_out = (s_pos[0] + t1 * d[0], s_pos[1] + t1 * d[1], s_pos[2] + t1 * d[2])
    return {
        "marker": marker, "m_pos": m_pos, "miss_m": miss_m,
        "cross": {
            "t_enter": t0, "t_peak": t, "t_exit": t1,
            "enter_m": dist3(p_in, m_pos), "peak_m": drop_m,
            "exit_m": dist3(p_out, m_pos), "crossing_xyz": pc,
            "star_dist_peak_m": math.dist(pc, (0.0, 0.0, 0.0)),
            "steep_deg": None,
        },
        "second": None,
        "window_m": dist3(p_in, m_pos) - dist3(p_out, m_pos),
        "flown_m": dist3(s_pos, pc),
        "plotted_m": dist3(s_pos, m_pos),
    }


def _score_halo_band_cands(cands: list[dict], aim: str) -> None:
    """Attach a comparable `score` to each band-mode candidate (min-max
    normalized within this scan). `aim` flips the steepness weight: "peak"
    wants a radial crossing (precise radius control at the densest point),
    "band" wants a long forgiving window."""
    wins = _minmax_norm([c["window_m"] for c in cands])
    flown = _minmax_norm([c["flown_m"] for c in cands])
    steep = _minmax_norm([c["cross"]["steep_deg"] for c in cands])
    for c, w, f, s in zip(cands, wins, flown, steep):
        if aim == "peak":
            c["score"] = 0.5 * s + 0.3 * w + 0.2 * (1.0 - f)
        else:
            c["score"] = 0.6 * w + 0.25 * (1.0 - f) + 0.15 * (1.0 - s)


def _score_halo_poi_cands(cands: list[dict]) -> None:
    """POI-mode score: miss distance dominates (getting within visual/radar
    range IS the product), flown distance breaks ties."""
    miss = _minmax_norm([c["miss_m"] for c in cands])
    flown = _minmax_norm([c["flown_m"] for c in cands])
    for c, m, f in zip(cands, miss, flown):
        c["score"] = 0.8 * (1.0 - m) + 0.2 * (1.0 - f)


def _halo_drop_view(cand: dict, drive_speed_ms=None) -> dict:
    """The wire `drop` block: everything the pilot needs on one card."""
    speed = drive_speed_ms or QT_CRUISE_SPEED_MS
    cross = cand["cross"]
    view = {
        "marker_id": cand["marker"].id, "marker_name": cand["marker"].name,
        "marker_xyz": list(cand["m_pos"]),
        "enter_m": cross["enter_m"], "peak_m": cross["peak_m"],
        "exit_m": cross["exit_m"], "window_m": cand["window_m"],
        "window_s": cand["window_m"] / speed if speed else None,
        "star_dist_peak_m": cross["star_dist_peak_m"],
        "crossing_xyz": list(cross["crossing_xyz"]),
        "steep_deg": cross["steep_deg"],
        "plotted_m": cand["plotted_m"], "flown_m": cand["flown_m"],
    }
    if cand.get("miss_m") is not None:
        view["expected_miss_m"] = cand["miss_m"]
    if cand.get("arrival"):
        # Arrival plan (#37 routing fix): complete the jump, no early exit —
        # the client renders "ARRIVE AT <marker>" instead of an EXIT number.
        view["arrival"] = True
        if cand.get("pocket") is not None:
            # Post-arrival creep (v0.71.0): how far past the envelope the
            # marker sits — 0 means you arrive inside the rocks.
            radius = (cand["pocket"].get("grid_radius_m")
                      or GLACIEM_POCKET_RADIUS_M)
            view["creep_m"] = max(0.0, cand["miss_m"] - radius)
    if cand.get("pocket") is not None:                       # pocket mode (#35)
        pk = cand["pocket"]
        view["pocket"] = {"key": pk["key"], "kind": pk["kind"],
                          "xyz": list(pk["xyz"]),
                          "grid_radius_m": (pk.get("grid_radius_m")
                                            or GLACIEM_POCKET_RADIUS_M),
                          "hit": bool(cand.get("hit"))}
        if pk.get("name"):                     # named zone (#36.1)
            view["pocket"]["name"] = pk["name"]
        if pk.get("marks"):                    # surveyed pockets (#36) carry
            view["pocket"]["marks"] = pk["marks"]     # their confidence badge
            view["pocket"]["density"] = pk.get("density")
            view["pocket"]["ores"] = pk.get("ores") or []
        if pk.get("survey"):     # datamined pocket with org survey overlay (#36)
            view["pocket"]["survey"] = pk["survey"]
        if pk.get("value"):      # org survey value tier (#37 slice 1)
            view["pocket"]["value"] = pk["value"]
    if cand.get("second"):
        s = cand["second"]
        view["second_crossing"] = {"enter_m": s["enter_m"], "peak_m": s["peak_m"],
                                   "exit_m": s["exit_m"]}
    return view


def _halo_drop_leg(from_name: str, cand: dict, fuel_req=None, max_range_m=None) -> dict:
    """The final leg view: jump toward the marker, exit early at the drop
    point. `distance_m` is the distance actually flown (start -> drop);
    `plotted_m` is the full plotted route the drive must accept."""
    leg = {"kind": "drop", "from": from_name, "to": cand["marker"].name,
           "distance_m": cand["flown_m"], "eta_s": _leg_time_s(cand["flown_m"]),
           "plotted_m": cand["plotted_m"]}
    if fuel_req is not None:
        leg["fuel_scu"] = leg_fuel_scu(cand["flown_m"], fuel_req)
        leg["over_range"] = bool(max_range_m is not None
                                 and cand["plotted_m"] > max_range_m)
    return leg


def plan_halo_drop(nav: NavData, *, start, band: int | None = None,
                   target=None, pockets=None, system: str = HALO_SYSTEM,
                   aim: str = "band", markers=None, volumes=None,
                   avoid_poi_ids=None, allow_staging: bool = True,
                   t_ref: float | None = None, drive_speed_ms: float | None = None,
                   fuel_req=None, max_range_m=None, alternates: int = 3) -> dict:
    """Plan a QT drop into an asteroid belt/field (#31, multi-system #35).

    `start` is any positioned Poi (position_start for a live fix); exactly one
    of `band` (1-10, Aaron Halo) / `target` (a Poi near the belt, or a
    synthetic Poi at a Pyro field anchor) / `pockets` (Glaciem Ring pocket
    dicts — the solver picks the pocket the geometry makes cheapest) selects
    the goal. Scans candidate destination markers (`markers`, default:
    `system`'s QT markers), rejecting obstructed chords (`volumes`, see
    body_volumes) and drops inside the auto-arrival approach, then scores by
    drop-window length / flown distance / crossing steepness (`aim` flips the
    steepness preference; POI mode scores by miss distance, pocket mode by
    in-pocket hit then flown distance). When no direct chord works
    (`allow_staging`), a staging hop through the cheapest viable marker T is
    planned via the existing travel_cost machinery.

    Returns {system, mode, start, band|target, aim, legs, drop, alternates,
    attribution}; raises ValueError when no viable plan exists or inputs are
    inconsistent. All geometry is time-invariant (nothing moves in SC), so
    plans can be computed now and flown later."""
    if (band is not None) + (target is not None) + (pockets is not None) != 1:
        raise ValueError("pick exactly one of band / target / pockets")
    if pockets is not None and not pockets:
        raise ValueError("no pockets to target (dataset missing the ring?)")
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    s_pos = entity_global_m(nav, start, t_ref)
    if s_pos is None:
        raise ValueError("start position unresolvable")
    band_row = halo_band(band) if band is not None else None
    p_star = None
    if target is not None:
        p_star = entity_global_m(nav, target, t_ref)
        if p_star is None:
            raise ValueError("target position unresolvable")

    avoid = set(avoid_poi_ids or ()) | set(HALO_PLACEHOLDER_POI_IDS)
    if markers is None:
        markers = [p for p in nav.qt_markers if p.system == system]
    cands_from = {}          # marker id -> global pos, resolved once

    def usable(m) -> bool:
        return (m.id not in avoid and m.id != getattr(start, "id", None)
                and (target is None or m.id != target.id))

    def marker_pos(m):
        if m.id not in cands_from:
            cands_from[m.id] = entity_global_m(nav, m, t_ref)
        return cands_from[m.id]

    def scan(from_pos):
        out = []
        for m in markers:
            if not usable(m):
                continue
            m_pos = marker_pos(m)
            if m_pos is None:
                continue
            # Early-exit drops need a HALO_DROP_MIN_M run-up; ARRIVAL plans
            # (#37 routing fix) don't — a marker sitting in the rocks is a
            # valid destination however close it is.
            near = dist3(from_pos, m_pos) < HALO_DROP_MIN_M
            if band_row is not None:
                if near:
                    continue
                c = _halo_band_candidate(from_pos, m, m_pos, band_row, volumes)
                if c is not None:
                    out.append(c)
            elif pockets is not None:
                # Pocket mode (#35): every pocket is a candidate target on
                # this chord. Obstruction depends only on the chord, so test
                # it once per marker, not per pocket.
                if volumes and chord_obstructed(from_pos, m_pos, volumes):
                    continue
                for pk in pockets:
                    radius = pk.get("grid_radius_m") or GLACIEM_POCKET_RADIUS_M
                    # Arrival window (v0.71.0, the ARC-L2 lesson): the marker
                    # counts as "in the rocks" out to a 500 km post-arrival
                    # creep — marks ringing a station often fit an envelope
                    # that stops just short of it, and staging across the
                    # system to save a 5-minute creep is never the plan.
                    if dist3(m_pos, pk["xyz"]) <= radius + POCKET_REACH_MAX_M:
                        a = _halo_arrival_candidate(from_pos, m, m_pos,
                                                    pk["xyz"], None)
                        if a is not None:
                            a["pocket"] = pk
                            a["hit"] = True
                            out.append(a)
                    if near:
                        continue
                    c = _halo_poi_candidate(from_pos, m, m_pos, pk["xyz"], None)
                    if c is not None and c["miss_m"] <= POCKET_MISS_CEILING_M:
                        c["pocket"] = pk
                        c["hit"] = c["miss_m"] <= radius
                        out.append(c)
            else:
                if dist3(m_pos, p_star) <= HALO_POI_MISS_GOOD_M:
                    # The marker already sits within a good miss of the
                    # target: arriving beats any early-exit geometry.
                    a = _halo_arrival_candidate(from_pos, m, m_pos, p_star,
                                                volumes)
                    if a is not None:
                        out.append(a)
                if near:
                    continue
                c = _halo_poi_candidate(from_pos, m, m_pos, p_star, volumes)
                if c is not None:
                    out.append(c)
        if out:
            if band_row is not None:
                _score_halo_band_cands(out, aim)
            elif pockets is not None:
                _score_halo_pocket_cands(out)
            else:
                _score_halo_poi_cands(out)
            out.sort(key=lambda c: -c["score"])
        return out

    direct = scan(s_pos)
    staged, stage_poi, stage_leg = [], None, None
    if band_row is not None:
        need_staged = not direct
    elif pockets is not None:
        need_staged = not any(c["hit"] for c in direct)
    else:
        need_staged = not direct or direct[0]["miss_m"] > HALO_POI_MISS_GOOD_M
    if allow_staging and need_staged:
        # Staging markers we can cleanly reach from the start.
        stages = [m for m in markers
                  if usable(m) and marker_pos(m) is not None
                  and dist3(s_pos, marker_pos(m)) > 1.0
                  and not (volumes and chord_obstructed(s_pos, marker_pos(m), volumes))]
        if band_row is not None or pockets is not None:
            # Band/pocket mode: nearest-first — the first T whose onward
            # chords cross the band (or hit a pocket) is (near-)cheapest, and
            # goal quality barely depends on T. Pocket mode holds out for a
            # true in-pocket hit; when NO stage hits (sparse-marker systems),
            # it keeps the stage with the smallest near-miss — a staged
            # near-miss can still beat the direct chord by orders of magnitude.
            near_miss = None
            for T in sorted(stages, key=lambda m: dist3(s_pos, marker_pos(m))):
                found = [c for c in scan(marker_pos(T)) if c["marker"].id != T.id]
                if not found:
                    continue
                if pockets is not None and not any(c["hit"] for c in found):
                    if (near_miss is None
                            or found[0]["miss_m"] < near_miss[0][0]["miss_m"]):
                        near_miss = (found, T)
                    continue
                staged, stage_poi = found, T
                break
            if not staged and near_miss is not None:
                staged, stage_poi = near_miss
        else:
            # POI mode: the whole point of staging is lining a chord up with
            # the target, so optimize miss over all (T, M) pairs. The pair scan
            # is cheap projections; the (pricier) obstruction test is deferred
            # to the miss-sorted walk below and stops once the best clean T has
            # its alternates.
            pairs = []
            for T in stages:
                t_pos = marker_pos(T)
                for m in markers:
                    if not usable(m) or m.id == T.id:
                        continue
                    m_pos = marker_pos(m)
                    if m_pos is None or dist3(t_pos, m_pos) < HALO_DROP_MIN_M:
                        continue
                    c = _halo_poi_candidate(t_pos, m, m_pos, p_star, None)
                    if c is not None:
                        pairs.append((c, T))
            pairs.sort(key=lambda ct: (ct[0]["miss_m"], ct[0]["flown_m"]))
            for c, T in pairs:
                if stage_poi is not None and T.id != stage_poi.id:
                    continue                 # alternates share the staging hop
                if volumes and chord_obstructed(marker_pos(T), c["m_pos"], volumes):
                    continue
                stage_poi = T
                staged.append(c)
                if len(staged) > alternates:
                    break
        if staged and stage_poi is not None:
            leg = travel_cost(nav, start, stage_poi, t_ref, avoid=volumes)
            stage_leg = _leg_view(leg, fuel_req, max_range_m)
            stage_leg.update({"kind": "travel", "from": start.name,
                              "to": stage_poi.name,
                              "to_xyz": list(marker_pos(stage_poi))})

    # Staging must earn the extra jump: POI mode when it *materially* beats
    # the direct miss; pocket mode when it turns a direct near-miss into a
    # true in-pocket hit — or, when nothing hits anywhere, when it materially
    # beats the direct miss (the POI rule again).
    if pockets is not None:
        direct_hit = any(c["hit"] for c in direct)
        staged_hit = any(c["hit"] for c in staged)
        use_staged = bool(staged) and (
            not direct
            or (staged_hit and not direct_hit)
            or (not staged_hit and not direct_hit
                and staged[0]["miss_m"] < 0.6 * direct[0]["miss_m"]))
        if (use_staged and staged_hit and not direct_hit and direct
                and stage_leg is not None):
            # Cost sanity (#37 routing fix): a staged hit must EARN its
            # detour. When the direct chord already near-misses within a few
            # pocket radii and the staged route flies an order of magnitude
            # farther, the pilot closes the difference at sublight far faster
            # than crossing the system twice — plan the direct near-miss.
            best_d = min(direct, key=lambda c: c["miss_m"])
            radius = ((best_d.get("pocket") or {}).get("grid_radius_m")
                      or GLACIEM_POCKET_RADIUS_M)
            staged_total = ((stage_leg.get("distance_m") or 0.0)
                            + staged[0]["flown_m"])
            if (best_d["miss_m"] <= HALO_DIRECT_MISS_OK_X * radius
                    and staged_total > HALO_STAGE_COST_X
                    * max(best_d["flown_m"], 1.0)):
                use_staged = False
                # The near-miss must front the pool — direct[0] is the best
                # SCORE, which can be a farther-flying smaller miss; the
                # sanity rule is about this specific candidate.
                direct = ([best_d]
                          + [c for c in direct if c is not best_d])
    else:
        use_staged = bool(staged) and (
            not direct or (band_row is None
                           and staged[0]["miss_m"] < 0.6 * direct[0]["miss_m"]))
    pool = staged if use_staged else direct
    if not pool:
        if pockets is not None and str(pockets[0].get("key", "")).startswith("KGR-"):
            # Datamined Keeger arcs sit BETWEEN the station chords — measured
            # against the live dataset, the best marker-pair approach misses
            # every arc by 0.6–27 Gm, so no drop can deliver you there.
            raise ValueError(
                "no jump route passes anywhere near this datamined arc — the "
                "Keeger mission arcs sit between the station chords, Gm off "
                "every marker pair. Believed contract-gated: accept the mining "
                "contract and QT to its mission marker, then ⛏ mark what you "
                "find — your marks are the org's verification record")
        if pockets is not None and pockets[0].get("kind") == "surveyed":
            raise ValueError(
                "no jump route passes near this pocket — surveyed rocks are "
                "only drop-reachable when a marker chord crosses them; "
                "revisit via a contract marker (the mark stays on the org's map)")
        raise ValueError("no viable drop route from here"
                         + ("" if allow_staging else " (staging disabled)"))

    # Alternates offer different jump targets, not rescored twins: one
    # candidate per marker. Band/POI scans already have that shape (one
    # candidate per marker); pocket mode generates one per (marker, pocket)
    # pair, so without this the list would be the best pocket four times over.
    best = pool[0]
    alts, seen = [], {best["marker"].id}
    for c in pool[1:]:
        if c["marker"].id in seen:
            continue
        seen.add(c["marker"].id)
        alts.append(c)
        if len(alts) >= max(0, alternates):
            break
    from_name = stage_poi.name if use_staged else start.name
    legs = ([stage_leg] if use_staged else []) + \
        [_halo_drop_leg(from_name, best, fuel_req, max_range_m)]
    plan = {
        "system": system,
        "mode": ("band" if band_row is not None
                 else "pocket" if pockets is not None else "poi"),
        "start": {"id": getattr(start, "id", None), "name": start.name,
                  "xyz": list(s_pos)},
        "aim": aim if band_row is not None else None,
        "staged": use_staged,
        "legs": legs,
        "drop": _halo_drop_view(best, drive_speed_ms),
        # Full drop + leg views per alternate, so the client can promote one
        # to the main card without a re-plan round trip.
        "alternates": [{"drop": _halo_drop_view(c, drive_speed_ms),
                        "leg": _halo_drop_leg(from_name, c, fuel_req, max_range_m)}
                       for c in alts],
        # Surveyed pockets are the org's own measurements, not game data —
        # credit accordingly (#36).
        "attribution": (SURVEY_ATTRIBUTION
                        if pockets is not None and pockets
                        and pockets[0].get("kind") == "surveyed"
                        else BELT_ATTRIBUTIONS.get(system, HALO_ATTRIBUTION)),
    }
    if band_row is not None:
        plan["band"] = dict(band_row, width_m=band_row["outer_m"] - band_row["inner_m"])
    if target is not None:
        plan["target"] = {"id": target.id, "name": target.name,
                          "xyz": list(p_star)}
    return plan


# ---------------------------------------------------------------------------
# Halo Finder multi-system expansion (#35): the Nyx Glaciem Ring + Pyro's
# deep-space asteroid fields. Full design: docs/halo-finder-expansion.md.
#
# The Glaciem Ring is a circumstellar ring at 15.000 Gm from the Nyx origin —
# but its minable content covers only ~4% of the circumference, in 351
# discrete pocket containers (datamined; in containers.json as
# Type=="AsteroidBelt"; 381 until the 2026-08 upstream revision moved 30
# mission arcs to the 48 Gm Keeger Belt — the ring-envelope gate in
# glaciem_pockets is what keeps those out). An Aaron-style "exit at radius R"
# drop lands in empty
# ring ~96% of the time, so the planner aims chords at POCKET CENTERS instead
# (pocket mode below — POI closest-approach over the whole target set).
#
# Pyro has no belt at all: its asteroid content is ~150 discrete sites. The 47
# with quantum markers need no planner; the 102 unmarked resource fields (PYR
# L-point fields + RMB derelict mining sites, from the wiki locations feed)
# are single-point drop targets — the existing POI mode with a registry
# target. Pyro VI/V planetary rings were researched and DO NOT exist in-game.
# ---------------------------------------------------------------------------

GLACIEM_SYSTEM = "Nyx"
PYRO_SYSTEM = "Pyro"

# Ring geometry from the datamined segment containers (build 10679008,
# 2025-11-12): centers at cylindrical r = 14.9968–15.0025 Gm, z = 0 (max
# |z| 114 km, the Levski segment), each a ~6,000 km cube grid (GRIDRadius
# 5,196 km = sqrt(3) x 3,000 km). Some rows carry GRIDRadius 0 upstream — the
# pocket constant is the fallback.
GLACIEM_R_M = 15.0e9
GLACIEM_POCKET_RADIUS_M = 5_196_152.5

# A datamined pocket the org has surveyed and found EMPTY (all in-pocket marks
# rocks="none") is down-ranked, not dropped: rock spawns vary between instances
# and a single survey — however thorough — is strong evidence, not proof. The
# penalty multiplies the pocket-mode score so a known-barren pocket loses to any
# UNSURVEYED one (unknown, maybe rocks) yet still beats a worse-geometry barren
# neighbour, and stays selectable when every candidate is barren.
GLACIEM_BARREN_PENALTY = 0.5

# Envelope for the *system* discriminator (glaciem_contains). Deliberately far
# tighter than HALO_PLANE_TOLERANCE_M: the Aaron annulus at ~20 Gm is a region
# no Stanton body neighbors, but ordinary Stanton traffic (Hurston 12.85 Gm <->
# Crusader 19.1 Gm) and Pyro traffic (Monox 10.6 <-> Bloom 17.8 Gm) cross
# 15 Gm constantly — a loose envelope would misname routine deep-space fixes.
# ±75,000 km radially and off-plane still comfortably wraps the physical ring
# (centers ±2.5 Mm, pockets ±5.2 Mm) plus a sloppy manual drop. A FRESH
# container-confirmed sticky system outranks this envelope entirely (see
# app._halo_fix_system).
GLACIEM_ENVELOPE_M = 75e6

GLACIEM_ATTRIBUTION = ("Ring geometry: Star Citizen game data "
                       "via the starmap.space dataset")
PYRO_FIELDS_ATTRIBUTION = ("Field catalog: Star Citizen Wiki API "
                           "(CC BY-SA 4.0) — api.star-citizen.wiki")
BELT_ATTRIBUTIONS = {HALO_SYSTEM: HALO_ATTRIBUTION,
                     GLACIEM_SYSTEM: GLACIEM_ATTRIBUTION,
                     PYRO_SYSTEM: PYRO_FIELDS_ATTRIBUTION}


def glaciem_contains(pos) -> bool:
    """True when `pos` lies inside the Glaciem Ring envelope: cylindrical
    radius within GLACIEM_ENVELOPE_M of the 15 Gm ring AND near the z=0 plane.
    The Nyx sibling of halo_contains — a deep-space landmark for system
    disambiguation, kept razor-thin because 15 Gm IS crossed by ordinary
    Stanton/Pyro traffic (see the constant's comment)."""
    r = math.hypot(pos[0], pos[1])
    return (abs(r - GLACIEM_R_M) <= GLACIEM_ENVELOPE_M
            and abs(pos[2]) <= GLACIEM_ENVELOPE_M)


def glaciem_pocket_key(container_name: str) -> str:
    """Player-facing pocket key from a ring segment container name:
    'Glaciemring_Segment_Wtn-022' -> 'Wtn-022' (engine suffixes stripped)."""
    key = container_name.strip()
    key = key.split("_", 1)[1] if "_" in key else key    # drop "Glaciemring_"
    key = key[len("Segment_"):] if key.startswith("Segment_") else key
    return re.sub(r"_?Fstreamable$", "", key, flags=re.IGNORECASE)


def glaciem_pockets(nav: NavData) -> list[dict]:
    """The Glaciem Ring's minable pocket containers, derived from
    nav.containers at registry-build time (never duplicated as data — a
    starmap refresh that moves the ring moves the planner automatically).
    Kinds: "general" (Wtn free-roam segments), "mission" (QV Breaker
    mining-rights arcs, believed contract-gated), "levski" (the Delamar
    segment — you'd just fly from Levski). Sorted by ring angle for a stable
    order and the arc map."""
    out = []
    for c in nav.containers.values():
        if c.system != GLACIEM_SYSTEM or c.type != "AsteroidBelt":
            continue
        # A Nyx AsteroidBelt container is no longer proof of ring membership:
        # the 2026-08-06 starmap revision moved 30 QV Breaker mission arcs
        # (same Mission_Genrl keys, new keeger_segment_* container names) out
        # to the 48 Gm Keeger Belt. Planned as Glaciem pockets they'd aim
        # drops 33 Gm off the ring, so gate on the ring envelope. The excluded
        # segments stay out of the registry for now — surfacing them as
        # datamined Keeger pockets is a #36 design question, not a side effect.
        if not glaciem_contains(c.pos):
            continue
        key = glaciem_pocket_key(c.internal_name or c.name)
        low = key.lower()
        kind = ("mission" if low.startswith("mission")
                else "levski" if low.startswith("levski") else "general")
        out.append({"key": key, "kind": kind, "xyz": c.pos,
                    "grid_radius_m": c.grid_radius or GLACIEM_POCKET_RADIUS_M})
    out.sort(key=lambda p: math.atan2(p["xyz"][1], p["xyz"][0]))
    return out


def _pocket_radar_fields(pos, pk) -> dict:
    """Geometry the live in-pocket radar draws from (#36): the pocket center,
    its envelope radius (datamined grid radius, or a survey pocket's fitted
    extent), and the fix's in-plane offset from center (dx, dy) + off-plane dz.
    Shared by the Glaciem + Keeger locate verdicts so the client draws both the
    same way."""
    c = pk["xyz"]
    return {
        "center_xyz": [c[0], c[1], c[2]],
        "grid_radius_m": pk.get("grid_radius_m") or GLACIEM_POCKET_RADIUS_M,
        "dx": pos[0] - c[0], "dy": pos[1] - c[1], "dz": pos[2] - c[2],
    }


def glaciem_locate(pos, pockets: list[dict]) -> dict:
    """Classify a fix against the Glaciem Ring: inside a pocket (rocks), in
    the ring but between pockets (pretty, empty), or off the ring — with the
    nearest pocket and how far along the ring it sits, so a near-miss drop can
    creep over sublight or re-plan. The Nyx counterpart of halo_locate."""
    r, z = math.hypot(pos[0], pos[1]), pos[2]
    view = {"r_m": r, "z_m": z, "ring_r_m": GLACIEM_R_M}
    nearest, d = None, math.inf
    for pk in pockets or ():
        dd = dist3(pos, pk["xyz"])
        if dd < d:
            nearest, d = pk, dd
    if nearest is not None:
        # Arc distance along the ring to the pocket (the useful "how far off
        # was my drop" number — radial/z misses are small by construction).
        da = abs(math.atan2(pos[1], pos[0])
                 - math.atan2(nearest["xyz"][1], nearest["xyz"][0]))
        if da > math.pi:
            da = 2 * math.pi - da
        view["pocket"] = {"key": nearest["key"], "kind": nearest["kind"],
                          "center_off_m": d, "arc_m": da * GLACIEM_R_M,
                          **_pocket_radar_fields(pos, nearest)}
        if nearest.get("survey"):     # org survey overlay (#36), when annotated
            view["pocket"]["survey"] = nearest["survey"]
    if nearest is not None and d <= (nearest.get("grid_radius_m")
                                     or GLACIEM_POCKET_RADIUS_M):
        view["status"] = "pocket"
    elif glaciem_contains(pos):
        view["status"] = "ring_void"
    else:
        view.update({"status": "off_ring", "to_ring_m": abs(r - GLACIEM_R_M)})
    return view


def annotate_glaciem_survey(pockets: list[dict], marks: list[dict]) -> list[dict]:
    """Overlay the datamined Glaciem pockets (#35) with the org's in-pocket
    survey findings (#36): a Glaciem mark's rocks/ores are ground truth about
    the exact pocket it sits in, but #36's `survey_pockets` deliberately skips
    the ring (its pockets are already mapped), so those marks were inert. This
    ties them back to their pocket.

    Each mark belongs to its NEAREST pocket when within that pocket's grid
    radius (pocket centers are ~247,000 km apart on the ring vs a ~5,196 km
    radius, so assignment is unambiguous). Per pocket, `survey` carries:
      status  barren  — has marks, every one rocks="none" (surveyed empty)
              sparse|medium|dense — best positive density found
              (absent)— unsurveyed
      marks/positive counts, `closest_center_m` (how near center was checked —
      the barren-confidence signal), union of `ores`, any `salvage`.

    Marks tagged to a named zone (#36.1) are skipped — a deliberately-zoned
    mark belongs to its zone, not the datamined overlay (no double-count).

    Returns NEW pocket dicts; the registry list is never mutated."""
    buckets: dict[int, list[tuple]] = {}
    for m in marks:
        if m.get("zone_id") is not None:
            continue
        best_i, best_d = None, math.inf
        for i, pk in enumerate(pockets):
            d = dist3(m["xyz"], pk["xyz"])
            if d < best_d:
                best_i, best_d = i, d
        if best_i is None:
            continue
        pk = pockets[best_i]
        if best_d <= (pk.get("grid_radius_m") or GLACIEM_POCKET_RADIUS_M):
            buckets.setdefault(best_i, []).append((m, best_d))
    out = []
    for i, pk in enumerate(pockets):
        pk2 = dict(pk)
        mm = buckets.get(i)
        if mm:
            positives = [m for m, _ in mm if m["positive"]]
            status = (max((m["rocks"] for m in positives),
                          key=lambda r: SURVEY_ROCKS.index(r))
                      if positives else "barren")
            pk2["survey"] = {
                "status": status,
                "marks": len(mm),
                "positive": len(positives),
                "closest_center_m": min(d for _, d in mm),
                "ores": sorted({o for m in positives for o in m["ores"]}),
                "ore_counts": _survey_ore_counts(positives),
                **_survey_scan_stats(positives),
                "salvage": any(m["salvage"] for m, _ in mm),
            }
        out.append(pk2)
    return out


def glaciem_pocket_survey(pos, pockets: list[dict]):
    """The survey verdict for the pocket a fix sits in, if any: the `survey`
    block from the nearest annotated pocket when `pos` is inside it, else None.
    Feeds glaciem_locate's in-pocket note so the navigator says 'surveyed
    barren' the moment you re-enter a mapped-empty pocket."""
    nearest, d = None, math.inf
    for pk in pockets or ():
        dd = dist3(pos, pk["xyz"])
        if dd < d:
            nearest, d = pk, dd
    if nearest is None:
        return None
    if d <= (nearest.get("grid_radius_m") or GLACIEM_POCKET_RADIUS_M):
        return nearest.get("survey")
    return None


# Shell labels for the field picker, keyed by planet container internal name.
_PYRO_SHELL_LABELS = {
    "pyro1": "Pyro I", "pyro2": "Pyro II (Monox)", "pyro3": "Pyro III (Bloom)",
    "pyro4": "Pyro IV", "pyro5": "Pyro V", "pyro6": "Terminus (Pyro VI)",
}
# The Akiro Cluster ("Pyro Cluster Alpha") has no live marker or position row
# in 4.x game data; the community anchors it to Pyro I's L3 point — so that
# field wears the name players actually search for.
_AKIRO_FIELD_NAME = "PYR1 L3"


def pyro_fields(nav: NavData, locations: list[dict]) -> list[dict]:
    """Pyro's unmarked deep-space asteroid resource fields from the wiki
    locations feed: type Asteroid*, has_resources, and NO quantum marker loaded
    in `nav` (a jumpable site is an ordinary jump target — no drop planning
    needed). Judged against the loaded markers, not the record's qt_valid: the
    RMB-* sites are qt_valid (correct_wiki_qt_valid) but only become markers
    when the org imports the wiki catalog, and until then a drop plan is the
    only way the app can get you there.
    Grouped for the picker by orbital shell (nearest planet by cylindrical
    radius); sorted inside-out. Built at registry time, independent of the
    wiki_pois_enabled org toggle — these are planner targets, not catalog
    POIs."""
    shells = [(c, math.hypot(c.pos[0], c.pos[1]))
              for c in _planets_in_system(nav, PYRO_SYSTEM)]

    def shell_of(g):
        if not shells:
            return None
        r = math.hypot(g[0], g[1])
        c, _ = min(shells, key=lambda t: abs(t[1] - r))
        return _PYRO_SHELL_LABELS.get((c.internal_name or c.name).lower(),
                                      c.name)

    jumpable = {wiki_name_key(p.name) for p in nav.pois.values()
                if p.system == PYRO_SYSTEM and p.qt_marker}
    out = []
    for rec in locations or ():
        if rec.get("system") != PYRO_SYSTEM:
            continue
        if not str(rec.get("type") or "").startswith("Asteroid"):
            continue
        if not rec.get("has_resources"):
            continue
        if wiki_name_key(str(rec.get("name") or "")) in jumpable:
            continue
        g = rec.get("global_m")
        if not g:
            continue
        name = str(rec.get("name") or "").strip()
        if name == _AKIRO_FIELD_NAME:
            name = f"Akiro Cluster ({name})"
        out.append({"uuid": rec.get("uuid"), "name": name,
                    "xyz": (float(g[0]), float(g[1]), float(g[2])),
                    "shell": shell_of(g)})
    out.sort(key=lambda f: (math.hypot(f["xyz"][0], f["xyz"][1]), f["name"]))
    return out


def field_locate(pos, fields: list[dict]) -> dict:
    """Classify a Pyro fix against the field catalog: at the nearest field
    (within visual/radar range of its anchor) or in open space, with the miss
    distance either way. The Pyro counterpart of halo_locate."""
    view = {"r_m": math.hypot(pos[0], pos[1]), "z_m": pos[2]}
    nearest, d = None, math.inf
    for f in fields or ():
        dd = dist3(pos, f["xyz"])
        if dd < d:
            nearest, d = f, dd
    if nearest is None:
        view["status"] = "space"
        return view
    view["field"] = {"uuid": nearest["uuid"], "name": nearest["name"],
                     "shell": nearest["shell"], "miss_m": d}
    view["status"] = "field" if d <= HALO_POI_MISS_GOOD_M else "space"
    return view


def build_belt_registry(nav: NavData, locations: list[dict]) -> dict:
    """The per-system drop-target registry (nav.belts): Stanton keeps the
    surveyed band model, Nyx derives ring + pockets from the containers,
    Pyro derives point fields from the wiki locations feed. Rebuilt with the
    nav dataset; rows degrade to empty target lists when a system's source
    data is missing (old cached datasets)."""
    return {
        HALO_SYSTEM: {"kind": "bands", "bands": HALO_BANDS,
                      "attribution": HALO_ATTRIBUTION},
        GLACIEM_SYSTEM: {"kind": "ring", "r_m": GLACIEM_R_M,
                         "pocket_radius_m": GLACIEM_POCKET_RADIUS_M,
                         "pockets": glaciem_pockets(nav),
                         # Datamined Keeger arcs (#36 phase 1): reference
                         # geometry + explicit pin targets, never AUTO.
                         "segments": keeger_segments(nav),
                         "attribution": GLACIEM_ATTRIBUTION},
        PYRO_SYSTEM: {"kind": "fields", "fields": pyro_fields(nav, locations),
                      "attribution": PYRO_FIELDS_ATTRIBUTION},
    }


def _score_halo_pocket_cands(cands: list[dict]) -> None:
    """Pocket-mode score: an in-pocket hit beats any near-miss outright, and
    among hits the shorter flight wins (anywhere inside a pocket is rocks —
    precision beyond the hit threshold buys nothing). Among misses the scan is
    effectively POI mode: miss distance dominates, flown breaks ties."""
    miss = _minmax_norm([c["miss_m"] for c in cands])
    flown = _minmax_norm([c["flown_m"] for c in cands])
    for c, m, f in zip(cands, miss, flown):
        if c["hit"]:
            c["score"] = 1.0 + 0.25 * (1.0 - f) + 0.1 * (1.0 - m)
        else:
            c["score"] = 0.8 * (1.0 - m) + 0.2 * (1.0 - f)
        # Down-rank a pocket the org surveyed empty (#36) — never eliminate it
        # (spawns vary; keep it selectable if it's all that's left).
        if (c.get("pocket") or {}).get("survey", {}).get("status") == "barren":
            c["score"] *= GLACIEM_BARREN_PENALTY


# ---------------------------------------------------------------------------
# Belt survey (#36): crowd-sourced field mapping. Full design:
# docs/belt-survey.md.
#
# The Keeger Belt is implemented and lootable (HPP_Nyx_KeegerBelt mining +
# salvage; the People's Service Stations ring it at exactly 48.000 Gm) but has
# ZERO container geometry in the starmap dump — nothing to aim drops at. So
# players map it themselves: one-tap survey marks (custom POIs, type
# "survey") record rock density / ores / salvage at exact fixes. A
# rock-positive mark is GROUND TRUTH, not an estimate — so tier-1 surveyed
# pockets are plannable org-wide from the very first mark, refining as nearby
# marks merge; only the tier-2 field model (ring width/height stats — the
# exportable artifact) waits for a sample size.
# ---------------------------------------------------------------------------

SURVEY_POI_TYPE = "survey"
SURVEY_ROCKS = ("none", "sparse", "medium", "dense")
# Density → weight for aggregation (#37): the ratios matter, not the units —
# scores only ever compare to each other. Shared by the radar heatmap now and
# the survey value model (design doc §3.2) later; tune in ONE place.
SURVEY_DENSITY_W = {"none": 0.0, "sparse": 1.0, "medium": 2.5, "dense": 5.0}

# Keeger region envelope: centerline from the station ring (exactly 48.000 Gm,
# z=0); width/thickness are generous starting constants, superseded by the
# fitted field model once one exists. A GUARDED system-disambiguation rung
# like the other belts (fresh sticky always overrides): Pyro's V<->VI traffic
# does cross 48 Gm, but the alternative — the raw nearest-container guess —
# names STANTON out here, whose outermost body orbits 28.9 Gm. Caught live in
# the preview harness: a hint-less session's first-ever fix at the rocks
# stamped its survey mark "Stanton" and the mark vanished from the Nyx map.
KEEGER_R_M = 48.0e9
KEEGER_RADIAL_TOL_M = 2.5e9
KEEGER_Z_TOL_M = 1.0e9

# Tier-1 clustering: marks within this of a cluster centroid merge into it
# (~2 pocket widths — rocks that close are one field for planning purposes).
SURVEY_MERGE_M = 2.0 * GLACIEM_POCKET_RADIUS_M
# Pocket-mode sanity ceiling: a candidate whose closest approach misses the
# pocket by more than this is not a way to reach rocks (100,000 km is hours
# of sublight) — presenting it as a drop plan would be garbage dressed as
# guidance. Chord coverage of the 48 Gm Keeger annulus is sparse with ~9 Nyx
# markers, so far-flung marks legitimately have NO plan; the mark still lives
# on the org's map and the 400 explains it (see plan_halo_drop).
POCKET_MISS_CEILING_M = 100_000e3
# Tier-2 gate: below this many rock-positive marks, ring statistics would be
# noise dressed as knowledge. Tier-1 targeting never waits for this.
SURVEY_MODEL_MIN_MARKS = 25
# Survey-session bridge (#37 §5.2): consecutive marks by one member count as
# one sitting while the gap stays under this and the zone tag doesn't change.
SURVEY_SESSION_GAP_S = 30 * 60.0

SURVEY_ATTRIBUTION = "Field map: this org's own survey marks (in-game fixes)"


def _survey_ore_counts(positives: list[dict]) -> dict:
    """{ore name: number of positive marks listing it} — the per-cluster
    evidence the ore-first router's likelihood fraction is built from (#37
    slice 2). Keys keep the surveyor's original spelling; matching normalizes
    on both sides."""
    counts: dict[str, int] = {}
    for m in positives:
        for ore in m.get("ores") or []:
            counts[ore] = counts.get(ore, 0) + 1
    return counts


# A belt rock's scan (#37 slice 3) as the scanner prints it: one line per
# composition entry, each with its own share AND its own Q ("62% IRON 410",
# "8% GOLD 655"). Unlike a planetary node's quality lines, EVERY ore on the
# rock is kept — a belt scan is a composition record, not a sighting of one
# ore, and the mark's `ores` already unions the scanned ores in. One ore may
# appear on more than one line; `comp` sums its share and `q` share-weights
# its quality over the lines that state one, the same rule as
# quality_lines_summary.
SCAN_LINES_MAX = 10
# Below this many quality-stating scans a zone's value is NOT quality-weighted:
# one lucky Q900 rock would otherwise double a field's score on a sample of one.
BELT_QUALITY_MIN_SCANS = 3


def clean_scan_lines(lines) -> list[dict]:
    """[{ore, pct, q?}] with a name and a positive share; Q optional (an
    unread Q is still a valid composition line). Clamps instead of raising,
    like clean_quality_lines."""
    out = []
    if not isinstance(lines, list):
        return out
    for ln in lines:
        if len(out) >= SCAN_LINES_MAX:
            break
        if not isinstance(ln, dict):
            continue
        ore = str(ln.get("ore") or "").strip()
        q = clean_material_q(ln.get("q")) if ln.get("q") is not None else None
        try:
            pct = float(ln.get("pct")) if ln.get("pct") is not None else None
        except (TypeError, ValueError):
            pct = None
        if pct is not None and (not math.isfinite(pct) or pct <= 0):
            pct = None
        # A line needs an ore and at least one reading: a share, or a Q alone
        # (the node form's single-Q case — quality known, share not read).
        if not ore or (pct is None and q is None):
            continue
        row = {"ore": ore}
        if pct is not None:
            row["pct"] = round(min(pct, 100.0), 2)
        if q is not None:
            row["q"] = q
        out.append(row)
    return out


def scan_lines_rollup(lines: list[dict]) -> tuple[dict, dict]:
    """(comp, q) for a set of clean scan lines: comp = {ore: summed pct}
    (capped at 100, 1 dp — the shape every scan reader already speaks), q =
    {ore: share-weighted Q} over the lines of that ore that stated one."""
    comp: dict[str, float] = {}
    qw: dict[str, list[float]] = {}
    bare: dict[str, list[int]] = {}      # Q with no share (single-Q case)
    for ln in lines:
        if "pct" in ln:
            comp[ln["ore"]] = comp.get(ln["ore"], 0.0) + ln["pct"]
        if "q" in ln:
            if "pct" in ln:
                acc = qw.setdefault(ln["ore"], [0.0, 0.0])
                acc[0] += ln["pct"] * ln["q"]
                acc[1] += ln["pct"]
            else:
                bare.setdefault(ln["ore"], []).append(ln["q"])
    comp = {o: round(min(p, 100.0), 1) for o, p in comp.items()}
    # half-up, matching quality_lines_summary and the JS preview; a share-
    # weighted Q wins, a bare Q (no share read) stands in when it's all there is
    q = {o: int(math.floor(s / w + 0.5)) for o, (s, w) in qw.items() if w > 0}
    for o, qs in bare.items():
        q.setdefault(o, int(math.floor(sum(qs) / len(qs) + 0.5)))
    return comp, q


def _survey_quality_stats(positives: list[dict]) -> dict:
    """Per-ore and zone-level quality off the scans that state a Q:
    `scan_q` {ore: {n, q, q_min, q_max, band}} — n rated rocks, mean Q, spread,
    mean band (each rock counts once per ore; `band` is what the value weight
    reads, mirroring surface_value's avg_band) — plus `bands` {"1".."8": n}
    and `avg_band` in the exact shape surface_zone_fit emits, so one band
    chart serves both cards. Empty dict when no scan states a Q."""
    per: dict[str, list[int]] = {}
    rated = 0
    for m in positives:
        sq = (m.get("scan") or {}).get("q") or {}
        got = False
        for ore, q in sq.items():
            if isinstance(q, (int, float)):
                per.setdefault(ore, []).append(int(q))
                got = True
        rated += got
    if not rated:
        return {}
    bands: dict[int, int] = {}
    scan_q = {}
    for ore, qs in per.items():
        bs = [quality_band(q) for q in qs]
        for b in bs:
            bands[b] = bands.get(b, 0) + 1
        scan_q[ore] = {"n": len(qs), "q": round(sum(qs) / len(qs)),
                       "q_min": min(qs), "q_max": max(qs),
                       "band": round(sum(bs) / len(bs), 2)}
    return {
        "q_scans": rated,
        "scan_q": scan_q,
        "bands": {str(b): bands[b] for b in sorted(bands)},
        "avg_band": round(sum(b * c for b, c in bands.items()) / sum(bands.values()), 2),
    }


def _survey_scan_stats(positives: list[dict]) -> dict:
    """Scanner evidence rollup (#37 slice 3): {"scans": n, "scan_comp":
    {ore: mean pct}} over the positive marks that carry a scan comp — the
    strongest per-cluster signal (actual composition, not just presence).
    Mean is across SCANNED marks only: an unscanned mark says nothing about
    percentages. Empty dict when nothing is scanned, so the field is absent
    rather than zeroed.

    RS signatures (v0.71.0, user design): every material has a base radar
    signature (Gold 3585) and every contact reads an integer multiple —
    visible from ~25 km, the identify-at-a-distance trick. `rs_seen` lists
    the distinct signatures recorded here; `rs_bases` derives {ore: base}
    by GCD across rocks whose mark lists EXACTLY ONE ore (single-ore rocks
    are the unambiguous samples)."""
    sums: dict[str, float] = {}
    counts: dict[str, int] = {}
    rs_seen: set[int] = set()
    rs_by_ore: dict[str, list[int]] = {}
    scans = 0
    for m in positives:
        sc = m.get("scan") or {}
        comp = sc.get("comp") or {}
        rs = sc.get("rs")
        # A Q-only readout (the node form's single-Q case) is a scan too.
        if not comp and not rs and not sc.get("q"):
            continue
        scans += 1
        if isinstance(rs, int) and rs > 0:
            rs_seen.add(rs)
            ores = m.get("ores") or []
            if len(ores) == 1:
                rs_by_ore.setdefault(ores[0], []).append(rs)
        for ore, pct in comp.items():
            if isinstance(pct, (int, float)):
                sums[ore] = sums.get(ore, 0.0) + float(pct)
                counts[ore] = counts.get(ore, 0) + 1
    if not scans:
        return {}
    out = {"scans": scans,
           "scan_comp": {ore: round(sums[ore] / counts[ore], 1)
                         for ore in sums}}
    if rs_seen:
        out["rs_seen"] = sorted(rs_seen)
    bases = {ore: math.gcd(*vals) if len(vals) > 1 else vals[0]
             for ore, vals in rs_by_ore.items()}
    if bases:
        out["rs_bases"] = bases
    out.update(_survey_quality_stats(positives))
    return out


def keeger_contains(pos) -> bool:
    """True when `pos` lies inside the Keeger Belt region envelope. Region
    classification only (locate/chip/capture notes) — never a system
    discriminator (see the constants' comment)."""
    r = math.hypot(pos[0], pos[1])
    return (abs(r - KEEGER_R_M) <= KEEGER_RADIAL_TOL_M
            and abs(pos[2]) <= KEEGER_Z_TOL_M)


def keeger_segment_key(container_name: str) -> str:
    """Belt-qualified key for a datamined Keeger segment container:
    'keeger_segment_mission_genrl_001_001' -> 'KGR-mission_genrl_001_001'.
    The KGR- prefix is load-bearing: the 2026-08 upstream revision moved these
    arcs FROM the Glaciem Ring, where the same trailing key names a tombstoned
    pocket at 15 Gm — an unqualified key would point at two different places
    across the org's data layers (old capture notes, saved pins)."""
    key = container_name.strip()
    key = key.split("_", 1)[1] if "_" in key else key      # drop "keeger_"
    if key.lower().startswith("segment_"):
        key = key[len("segment_"):]
    return "KGR-" + re.sub(r"_?Fstreamable$", "", key, flags=re.IGNORECASE)


def keeger_segments(nav: NavData) -> list[dict]:
    """Datamined Keeger Belt segments (2026-08 upstream revision — the belt
    finally has container geometry). Claimed GEOMETRICALLY, like the Glaciem
    gate: a Nyx AsteroidBelt container belongs to whichever belt envelope
    holds it, and one in neither is reported rather than silently classified.
    These are REFERENCE + explicit drop targets only: they never join a
    planner's AUTO pool (all current segments are mission arcs, believed
    contract-gated and unverified in-game — the org's ⛏ marks inside them are
    the verification instrument) and they never displace the org's surveyed
    pockets/zones, which stay the belt's primary map."""
    out, unclaimed = [], []
    for c in nav.containers.values():
        if c.system != GLACIEM_SYSTEM or c.type != "AsteroidBelt":
            continue
        if glaciem_contains(c.pos):
            continue
        if not keeger_contains(c.pos):
            unclaimed.append(c.name)
            continue
        name = c.internal_name or c.name
        out.append({"key": keeger_segment_key(name),
                    "kind": ("mission" if "mission" in name.lower()
                             else "general"),
                    "xyz": c.pos,
                    "grid_radius_m": c.grid_radius or GLACIEM_POCKET_RADIUS_M})
    if unclaimed:
        print(f"[sc-nav] {len(unclaimed)} Nyx belt container(s) fit neither "
              f"the Glaciem nor Keeger envelope: {', '.join(sorted(unclaimed)[:5])}")
    out.sort(key=lambda p: math.atan2(p["xyz"][1], p["xyz"][0]))
    return out


def survey_marks(nav: NavData, system: str,
                 t_ref: float | None = None) -> list[dict]:
    """All org-visible survey marks in `system`, positions resolved to global
    meters. Private marks stay out — the survey is a team artifact, and a
    hidden mark must not leak through the org's pocket list. Sorted by id
    (capture order) so clustering is deterministic."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    out = []
    # Snapshot: this runs from solver threads while the event loop mutates
    # nav.pois under hub.lock — iterating the live dict there raises
    # RuntimeError. list() is atomic under the GIL.
    for p in list(nav.pois.values()):
        if not p.custom or p.private:
            continue
        if (p.type or "").strip().lower() != SURVEY_POI_TYPE:
            continue
        if p.system != system:
            continue
        g = poi_global_m(nav, p, t_ref)
        if g is None:
            continue
        s = getattr(p, "survey", None) or {}
        rocks = s.get("rocks") if s.get("rocks") in SURVEY_ROCKS else "medium"
        zid = s.get("zone_id")
        out.append({"id": p.id, "name": p.name, "xyz": tuple(g),
                    "rocks": rocks, "positive": rocks != "none",
                    "ores": list(s.get("ores") or []),
                    "salvage": bool(s.get("salvage")),
                    "zone_id": zid if isinstance(zid, int) else None,
                    "owner_handle": p.owner_handle,
                    # Capture epoch (#37); None on pre-#37 marks — unknown age
                    # reads as "old" (age-windowed views keep it out of every
                    # window except ALL).
                    "created": p.created,
                    # Scanner readout, attached after the fact (#37 slice 3).
                    "scan": s.get("scan") or None,
                    # Game build the mark was dropped in (#37 §6.1); None on
                    # marks from before stamping or an older watcher.
                    "build": s.get("build") or None,
                    # Shard the mark was dropped on (None before 2026-10-04).
                    "shard": s.get("shard") or None,
                    # Nearest jumpable QT marker (assign_qt_markers keeps it
                    # current) — what makes a zone QT-anchored (belt parity).
                    "nearest_qt": p.nearest_qt,
                    "nearest_qt_dist_m": p.nearest_qt_dist_m})
    out.sort(key=lambda m: m["id"])
    return out


def survey_cluster_fit(members: list[dict], negatives: list[dict]) -> dict:
    """Derive one pocket's geometry from its member marks + the negatives that
    bound it — the shared reducer behind both proximity clusters (#36
    survey_pockets) and named zones (#36.1 survey_zones_state).

    Center = centroid of the POSITIVE marks (a rock is ground truth about where
    the field is); a wholly-negative set ("we checked here, empty") falls back to
    all members so a barren zone still has a location. Radius = the default
    pocket radius or 1.2x the members' spread, whichever is larger, capped inward
    to 0.8x the nearest "nothing here" mark (negatives bound the edge). Returns
    center/radius/status/ores/salvage/closest + counts; keyless (the caller keys
    it)."""
    positives = [m for m in members if m["positive"]]
    basis = positives or members
    n = len(basis)
    centroid = tuple(sum(m["xyz"][i] for m in basis) / n for i in range(3)) \
        if n else (0.0, 0.0, 0.0)
    spread = max((dist3(m["xyz"], centroid) for m in members), default=0.0)
    radius = max(GLACIEM_POCKET_RADIUS_M, 1.2 * spread)
    near_neg = min((dist3(ng["xyz"], centroid) for ng in negatives), default=math.inf)
    if near_neg < 2.0 * radius:
        radius = max(500e3, min(radius, 0.8 * near_neg))
    status = (max((m["rocks"] for m in positives), key=lambda r: SURVEY_ROCKS.index(r))
              if positives else "barren")
    ore_counts = _survey_ore_counts(positives)
    return {
        "xyz": centroid,
        "grid_radius_m": radius,
        "marks": len(members),
        "positive": len(positives),
        "status": status,
        "density": status if positives else None,
        "ores": sorted({o for m in positives for o in m["ores"]}),
        # Per-ore positive-mark tally (#37 slice 2): how many positive marks
        # LIST each ore — the k of the ore-routing likelihood fraction.
        "ore_counts": ore_counts,
        # …and that fraction's sample-size-honest form, the same Wilson lower
        # bound `surface_zone_fit` emits for a moon patch. Both kinds of zone
        # now carry it, so one reader can rank a belt pocket's ores and a
        # planetside area's ores with the same statistic (ATLAS's ORES column
        # orders by this x price, which is `surface_value`'s own score term).
        "ore_likely": {o: round(_wilson_lower_bound(k, len(positives)), 4)
                       for o, k in ore_counts.items()},
        # Scanner rollup (#37 slice 3): scans count + mean comp% per ore.
        **_survey_scan_stats(positives),
        "salvage": any(m["salvage"] for m in members),
        "closest_center_m": min((dist3(m["xyz"], centroid) for m in members),
                                default=0.0),
    }


def survey_pockets(nav: NavData, system: str,
                   t_ref: float | None = None) -> list[dict]:
    """Tier-1 fit: rock-positive survey marks clustered into plannable
    pockets, live from the FIRST mark. Marks inside the (datamined) Glaciem
    envelope are excluded — those rocks are already mapped; this pool is the
    unmapped space, which for Nyx today means the Keeger Belt.

    Greedy centroid clustering (mark counts are small): a mark joins the
    nearest cluster within SURVEY_MERGE_M of its centroid, else starts one.
    Pocket envelope = the default pocket radius or the cluster's spread,
    whichever is larger — capped by the nearest "nothing here" mark, which is
    how negatives bound a field's edge. Keys are stable while their anchor
    mark (the cluster's lowest id) survives. Output shape = #35 pocket dicts,
    so plan_halo_drop consumes them untouched.

    Marks tagged to a named zone (#36.1) are excluded — they belong to a
    deliberate zone (survey_zones_state), never a proximity cluster."""
    marks = [m for m in survey_marks(nav, system, t_ref) if m["zone_id"] is None]
    positives = [m for m in marks
                 if m["positive"] and not glaciem_contains(m["xyz"])]
    negatives = [m for m in marks
                 if not m["positive"] and not glaciem_contains(m["xyz"])]
    clusters: list[dict] = []
    for m in positives:
        best, best_d = None, SURVEY_MERGE_M
        for c in clusters:
            d = dist3(m["xyz"], c["centroid"])
            if d <= best_d:
                best, best_d = c, d
        if best is None:
            clusters.append({"members": [m], "centroid": m["xyz"]})
        else:
            best["members"].append(m)
            n = len(best["members"])
            best["centroid"] = tuple(
                sum(mm["xyz"][i] for mm in best["members"]) / n
                for i in range(3))
    out = []
    for c in clusters:
        fit = survey_cluster_fit(c["members"], negatives)
        out.append({
            "key": f"SVY-{min(m['id'] for m in c['members']) % 1_000_000}",
            "kind": "surveyed", **fit,
        })
    out.sort(key=lambda p: math.atan2(p["xyz"][1], p["xyz"][0]))
    return out


# Gap probe bound (#37 slice 4): interval union yields ~clusters+1 arcs, so
# this is a backstop, not a working limit.
GAP_PROBE_MAX = 24

# Post-drop sublight flight a player will actually fly (user call,
# v0.70.0): ~200 km is comfortable, 500 km is the ceiling — beyond that
# it's too far to creep and too short to re-QT without overshooting.
POCKET_REACH_MAX_M = 500e3


def pocket_reach(nav: NavData, system: str, pockets: list[dict]) -> list[dict]:
    """Reachability per ring pocket (#37, v0.70.0): Nyx has so few QT
    markers that most of the 381 Glaciem pockets can't be dropped into with
    any precision — the best marker-pair chord misses them by Mm. Annotate
    each pocket with `reach_m` (post-drop sublight flight: best chord miss
    minus the pocket envelope, floored at 0) and `reachable` (flight ≤
    POCKET_REACH_MAX_M), so pickers/maps can hide the ones nobody can
    actually get to. Non-mutating copies — inputs are registry/cache rows."""
    mpos = []
    for p in nav.qt_markers:
        if p.system == system and poi_active(p) and not p.private:
            g = entity_global_m(nav, p, ROTATION_EPOCH)
            if g is not None:
                mpos.append(g)
    pairs = [(mpos[i], mpos[j]) for i in range(len(mpos))
             for j in range(i + 1, len(mpos))]
    out = []
    for pk in pockets:
        best = min((_seg_point_dist(a, b, pk["xyz"]) for a, b in pairs),
                   default=None)
        radius = pk.get("grid_radius_m") or GLACIEM_POCKET_RADIUS_M
        flight = None if best is None else max(0.0, best - radius)
        out.append({**pk, "reach_m": flight,
                    "reachable": bool(flight is not None
                                      and flight <= POCKET_REACH_MAX_M)})
    return out


def survey_gaps(nav: NavData, system: str, marks: list[dict],
                pockets: list[dict] | None = None) -> dict:
    """Keeger coverage gaps (#37 slice 4, design §5.1): where has nobody
    surveyed yet, and can a drop plan even reach it?

    Exact angle-interval union — NOT the design doc's 0.25° ring sampling: a
    mark covers only ±SURVEY_MERGE_M along the 48 Gm ring (±0.0124°), far
    finer than any sane sample step, so sampling would miss real coverage
    between samples. Each near-ring mark covers [θ−w, θ+w]; the union's
    complement IS the gap list, and coverage is the honest covered fraction.

    Each gap arc carries a plannability verdict (the slice-2 chord-miss
    probe, start-independent over public marker-PAIR chords): "plannable"
    when some chord passes within POCKET_MISS_CEILING_M of the arc midpoint,
    else expedition with the sublight creep distance. Derived on read;
    cached by survey_state."""
    R = KEEGER_R_M
    w = SURVEY_MERGE_M / R
    two_pi = 2.0 * math.pi
    angles = []
    for m in marks:
        r = math.hypot(m["xyz"][0], m["xyz"][1])
        if abs(r - R) > KEEGER_RADIAL_TOL_M + SURVEY_MERGE_M:
            continue                     # off the belt — covers no ring arc
        angles.append(math.atan2(m["xyz"][1], m["xyz"][0]) % two_pi)
    gaps_rad: list[tuple[float, float]] = []
    if not angles:
        covered = 0.0
        gaps_rad.append((0.0, two_pi))
    else:
        iv = sorted(((a - w), (a + w)) for a in angles)
        merged = [list(iv[0])]
        for lo, hi in iv[1:]:
            if lo <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        # Seam: the circle wraps — an interval past 2π (or below 0) touches
        # the other end. Merge across the seam by comparing on the unrolled
        # circle, then read gaps off the covered spans.
        if len(merged) > 1 and merged[-1][1] >= merged[0][0] + two_pi:
            merged[0][0] = merged[-1][0] - two_pi
            merged.pop()
        covered = min(1.0, sum(hi - lo for lo, hi in merged) / two_pi)
        if covered < 1.0:
            for i, (lo, hi) in enumerate(merged):
                nxt = merged[(i + 1) % len(merged)][0] + (two_pi if i == len(merged) - 1 else 0.0)
                if nxt - hi > 1e-9:
                    gaps_rad.append((hi, nxt))
    # Plannability probe chords: every pair of public markers in the system.
    mpos = []
    for p in nav.qt_markers:
        if p.system == system and poi_active(p) and not p.private:
            g = entity_global_m(nav, p, ROTATION_EPOCH)
            if g is not None:
                mpos.append(g)
    pairs = [(mpos[i], mpos[j]) for i in range(len(mpos))
             for j in range(i + 1, len(mpos))]
    arcs = []
    for lo, hi in gaps_rad:
        mid = (lo + hi) / 2.0
        mid_xyz = (R * math.cos(mid), R * math.sin(mid), 0.0)
        arcs.append({
            "a0_deg": round(math.degrees(lo % two_pi), 2),
            "a1_deg": round(math.degrees(lo % two_pi) + math.degrees(hi - lo), 2),
            "span_deg": round(math.degrees(hi - lo), 2),
            "arc_m": (hi - lo) * R,
            "mid_xyz": list(mid_xyz),
            "near_key": min(
                (pk for pk in (pockets or []) if pk.get("xyz")),
                key=lambda pk: dist3(pk["xyz"], mid_xyz), default={}).get("key"),
        })
    arcs.sort(key=lambda a: -a["arc_m"])
    for a in arcs[:GAP_PROBE_MAX]:
        best = min((_seg_point_dist(pa, pb, a["mid_xyz"]) for pa, pb in pairs),
                   default=None)
        a["probe_miss_m"] = best
        a["plannable"] = bool(best is not None
                              and best <= POCKET_MISS_CEILING_M)
        a["creep_m"] = None if a["plannable"] else best
    for a in arcs[GAP_PROBE_MAX:]:
        a["probe_miss_m"] = None
        a["plannable"] = False
        a["creep_m"] = None
    return {"coverage": covered, "total_gap_m": sum(a["arc_m"] for a in arcs),
            "arcs": arcs}


def survey_state(nav: NavData, system: str) -> dict:
    """Version-keyed cache of a system's survey derivations at the default
    rotation reference: `marks` (all org-visible survey marks), `pockets`
    (tier-1 proximity clusters), and — for a ring system — `glaciem` (the
    datamined pockets with the org survey overlay). The products stay
    derived-never-stored (#36); the cache only collapses the many reads
    between mutations (every locate poll, targets fetch, plan, capture note)
    into one compute per dataset change. Invalidated by nav.touch(); the POI
    count rides along as belt-and-suspenders for a direct mutation that forgot
    it (same discipline as scope_index)."""
    ver = (getattr(nav, "version", 0), len(nav.pois))
    cache = getattr(nav, "_survey_cache", None)
    hit = cache.get(system) if cache is not None else None
    if hit is not None and hit[0] == ver:
        return hit[1]
    belt = (nav.belts or {}).get(system) or {}
    marks = survey_marks(nav, system)
    pockets = survey_pockets(nav, system)
    state = {
        "marks": marks,
        "pockets": pockets,
        "glaciem": (annotate_glaciem_survey(belt.get("pockets") or [], marks)
                    if belt.get("kind") == "ring" else None),
        # Keeger coverage gaps (#37 slice 4) — ring systems only.
        "gaps": (survey_gaps(nav, system, marks, pockets)
                 if belt.get("kind") == "ring" else None),
    }
    if cache is None:
        cache = {}
        nav._survey_cache = cache
    cache[system] = (ver, state)
    return state


# A belt zone is QT-ANCHORED when most of its marks sit within this of one
# jumpable marker (a station, a Pyro field's own marker): surveyors there
# quantum to the marker and fly the rest sublight, so the zone is NAVIGABLE the
# way a surface area is — Set destination + fly to a mark — rather than only
# drop-plannable. 100 km is a couple of minutes of sublight.
BELT_QT_ANCHOR_M = 100_000.0


def belt_zone_qt_anchor(nav: NavData, members: list[dict], system: str) -> dict | None:
    """{id, name, dist_m, marks} for the marker at least half of a zone's marks
    lie within BELT_QT_ANCHOR_M of (dist_m = their median distance), or None.
    A majority, not "any": one mark dropped on the way out of a station must
    not re-brand a deep-belt field as a station pocket."""
    near: dict[str, list[float]] = {}
    for m in members:
        name, d = m.get("nearest_qt"), m.get("nearest_qt_dist_m")
        if name and isinstance(d, (int, float)) and d <= BELT_QT_ANCHOR_M:
            near.setdefault(name, []).append(float(d))
    if not near:
        return None
    name, ds = max(near.items(), key=lambda kv: (len(kv[1]), -min(kv[1])))
    if 2 * len(ds) < len(members):
        return None
    pid = next((p.id for p in nav.qt_markers
                if p.name == name and p.system == system), None)
    if pid is None:
        return None
    ds.sort()
    return {"id": pid, "name": name, "dist_m": round(ds[len(ds) // 2]),
            "marks": len(ds)}


def survey_zones_state(nav: NavData, system: str, zones: list[dict],
                       t_ref: float | None = None) -> list[dict]:
    """Named survey zones (#36.1) as plannable pockets: group the org's marks by
    their `zone_id` tag (deliberate membership, NOT proximity) and fit each with
    survey_cluster_fit. Unlike survey_pockets this does NOT exclude the Glaciem
    envelope — a zone is allowed ANYWHERE (open space, the ring dead-zone between
    datamined pockets, any system). Output shape = #35 pocket dicts (kind="zone",
    key=slug) so plan_halo_drop + the radar consume them untouched. A zone with
    no marks yet is emitted with `marks: 0` and no geometry so the UI can still
    show it as active."""
    marks = (survey_state(nav, system)["marks"] if t_ref is None
             else survey_marks(nav, system, t_ref))
    by_zone: dict[int, list[dict]] = {}
    for m in marks:
        if m["zone_id"] is not None:
            by_zone.setdefault(m["zone_id"], []).append(m)
    # Negatives across the whole system bound a zone's edge just like a cluster's
    # — a "nothing here" mark near a zone tightens it even if untagged.
    negatives = [m for m in marks if not m["positive"]]
    out = []
    for z in zones:
        members = by_zone.get(z["id"], [])
        row = {"key": z["slug"], "kind": "zone", "zone_id": z["id"],
               "name": z["name"], "system": z.get("system") or system,
               "closed": bool(z.get("closed")),
               "owner_handle": z.get("owner_handle"),
               # Everyone who dropped a mark in this zone (#38 playtest note 1):
               # backs the ATLAS "find my surveys" surveyor filter — the zone
               # owner is only its creator, not necessarily a contributor.
               "contributors": sorted({m["owner_handle"] for m in members
                                       if m.get("owner_handle")})}
        if members:
            fit = survey_cluster_fit(members, negatives)
            row.update(fit)
            row["health"] = belt_zone_health(fit, members)
            # Positives only: a patch that moves a field is disproven by a
            # rock found on the new build, not by open space logged there.
            row["patches"] = patch_evidence(
                (m.get("build"), m.get("created")) for m in members if m["positive"])
            # Mirror the datamined-overlay `survey` shape so the barren
            # down-rank, drop-view badge, and frontend treat a zone uniformly.
            row["survey"] = {k: fit[k] for k in
                             ("status", "marks", "positive", "ores",
                              "salvage", "closest_center_m")}
            row["qt_anchor"] = belt_zone_qt_anchor(nav, members, row["system"])
        else:
            row["health"] = _health_score(0.0, 0.0, 0.0, 0.0, 0, BELT_HEALTH_BUCKETS)
            row.update({"xyz": None, "grid_radius_m": None, "marks": 0,
                        "positive": 0, "status": "empty", "ores": [],
                        "salvage": False})
        out.append(row)
    return out


# --- surface survey zones (#37.1) -------------------------------------------
# Named mining areas on a planet or moon. The deep-space zone (#36.1) derives
# its boundary from the marks tagged to it; a surface zone DECLARES its circle,
# because there is no negative evidence to bound it with — a body with no
# sighting at a spot proves nothing. Everything inside stays derived.
#
# Membership is GEOMETRIC and RETROACTIVE: a circle drawn today owns every
# resource observation the org ever logged inside it. No tag, no backfill, no
# capture-flow change — and no way to forget to press start, which is the
# failure mode the belt side had to design an "active zone" around. It is also
# what makes passive contribution free: a member who has never heard of the
# zone still fills it in by mining normally.

SURFACE_ZONE_RADIUS_MAX_M = 50_000.0      # one landing's RANGE (user's call)
SURFACE_ZONE_RADIUS_DEFAULT_M = 25_000.0  # "claim here" without thinking
SURFACE_ZONE_RADIUS_MIN_M = 500.0         # below this it's a node, not an area

# How far above the surface still counts as being IN the zone.
#
# This ceiling is NOT decoration. `_frame_at` stamps a latitude/longitude
# whenever `container.body_radius > 0` — it checks neither `is_body` nor
# altitude — and `detection_radius()` is `body_radius * 1.5`, so a fix up to
# half a body-radius up (~442 km over Daymar, i.e. most of the QT approach)
# carries a perfectly valid ground track and would otherwise join a zone it
# merely flew over. 10 km covers a ROC or ship prospecting run at working
# altitude with room to spare.
SURFACE_ZONE_MAX_HEIGHT_M = 10_000.0

# Which observation category a surface area's PRIMARY rollup is made of. The
# top level of a zone row is the mining rollup and always has been, so every
# reader that predates lanes keeps working unchanged.
SURFACE_ZONE_CATEGORY = "resource"

# …and the three kinds of ground evidence a named area rolls up, in the order
# they are shown. ONE circle, three lanes — not three kinds of zone: a member
# who names the ground they are standing on should not have to name it again
# for the plants and a third time for the fauna, and the ground does not care
# which of them you came for.
#
# **The lanes never pool**, which is the whole reason they are lanes. Two
# independent reasons:
#   * a fauna sighting in a mining rollup inflates every count on the card and
#     every ore percentage under it;
#   * harvestable gems out-price every ore by an order of magnitude (Hadanite
#     ~552k/SCU against Quantainium ~146k and Iron ~1k), so one merged score
#     would let a single gem sighting decide a zone that is otherwise a
#     mediocre iron patch. Each lane tiers in its own pool, exactly as
#     `annotate_surface_values` refuses to tier a moon patch against a belt
#     pocket, so "$$$" keeps meaning "best of its kind in this system".
SURFACE_ZONE_LANES = ("resource", "harvestable", "wildlife")
# Sighting counts at which a named surface area announces itself to the
# `survey` channel (#37.1 §11.5). Counted over every lane, like the card's
# Sightings tile. Fired only when the count lands EXACTLY on a gate, so each
# is one post, never one per capture. A ladder rather than one gate because a
# busy area passes 25 in an evening and the org still wants to hear about 250.
SURFACE_ZONE_MILESTONES = (25, 100, 250, 500)

# The lanes that can carry a VALUE at all. Wildlife is deliberately absent and
# must stay absent: `build_resource_values` prices `resource` and
# `harvestable` because both are sold by the SCU, and nothing anywhere states
# what an animal is worth. A fauna lane is presence evidence — what lives
# here, and how sure are we — never a profit claim.
SURFACE_ZONE_VALUED_LANES = ("resource", "harvestable")


def surface_zone_anchor(zone: dict):
    """(body, lat, lon, radius_m) for a surface zone, or None for a deep-space
    one. The single place that decides a zone's kind: `body` present and the
    circle fully specified. `kind` is never stored (see db._zone_kind_sql)."""
    body = zone.get("body")
    lat, lon, radius = zone.get("center_lat"), zone.get("center_lon"), zone.get("radius_m")
    if not body or lat is None or lon is None or not radius:
        return None
    return str(body), float(lat), float(lon), float(radius)


def surface_zone_contains(zone: dict, lat, lon, body_radius_m: float,
                          height_m=None) -> bool:
    """Is (lat, lon[, height]) inside this zone's circle?

    A pure per-zone predicate with no tie-breaking, so overlapping zones BOTH
    own a point (#37.1 §2.2). Assigning each point to exactly one zone would
    need an arbitrary rule, and that rule would silently rewrite history the
    moment anyone edited a radius.

    An unknown `height_m` counts as ground: it is auto-captured, so None means
    a legacy row rather than an orbital one, and the repo's standing rule is
    that unknown means allowed.
    """
    anchor = surface_zone_anchor(zone)
    if anchor is None or lat is None or lon is None or body_radius_m <= 0:
        return False
    _body, z_lat, z_lon, radius_m = anchor
    if height_m is not None and height_m > SURFACE_ZONE_MAX_HEIGHT_M:
        return False
    dist_m, _bearing = great_circle(lat, lon, z_lat, z_lon, body_radius_m)
    return dist_m <= radius_m


def surface_zone_members(nav: NavData, zone: dict, body_radius_m: float,
                         category: str = SURFACE_ZONE_CATEGORY) -> list[Observation]:
    """Every observation geometrically inside `zone`.

    `_obs_on_body` already does the O(1) scope_index bucket lookup and guards
    both coordinates, so this is a filter over one body's sightings, never a
    dataset scan.
    """
    anchor = surface_zone_anchor(zone)
    if anchor is None:
        return []
    body, _lat, _lon, _r = anchor
    system = zone.get("system") or ""
    return [
        o for o in _obs_on_body(nav, system, body, category)
        if surface_zone_contains(zone, o.latitude, o.longitude, body_radius_m, o.height_m)
    ]


def _obs_epoch(observed_at) -> float | None:
    """An observation's ISO `observed_at` as epoch seconds, or None.

    Observations carry an ISO string where marks carry a numeric `created`;
    every consumer written for marks needs this conversion (see
    survey_stats_marks).
    """
    if not observed_at:
        return None
    try:
        dt = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


# Exactly what `surface_zone_fit` emits — used to mirror the ore rollup into
# `lanes["resource"]` without running the fit twice, so one lane renderer can
# read all three and the top level stays where every older reader expects it.
_LANE_KEYS = (
    "sightings", "surveyors", "surveyor_count", "ores", "ore_counts",
    "ore_comp", "ore_likely", "bands", "avg_band", "worked", "freshest",
    "oldest", "area_m2", "status",
)


def surface_zone_fit(members: list[Observation], body_radius_m: float,
                     radius_m: float | None = None,
                     category: str = SURFACE_ZONE_CATEGORY) -> dict:
    """The derived rollup for one surface zone.

    Shares NO code with `survey_cluster_fit` on purpose: different evidence,
    different scale, and forcing one function to serve both is how the belt
    fitter's 5,196 km floor would sneak back in.

    What it counts are SIGHTINGS, not distinct rocks. Nodes respawn, so working
    the same outcrop on five trips files five rows. For "how much evidence do we
    have" that is exactly right; for "how rich is this place" it is a mild bias
    toward whatever gets re-logged most. Do NOT try to de-duplicate — nothing in
    the data distinguishes a respawn from a re-sighting — the card says it
    instead.

    The `ore_*` key names are historical, not a claim about the contents: the
    fitter reads whatever `category`'s type field is, so on the harvestable
    lane `ores` holds plant and gem names and on the fauna lane it holds
    species. They keep the ore spelling ON PURPOSE — one shape means one
    renderer, and a zone's three lanes are read by the same code.

    `ore_comp` is emitted in PERCENT, matching what `scan_comp` already carries
    and what the frontend chart prints literally (it applies no x100).
    `ore_likely` is the Wilson lower bound of each ore's hit rate, the same
    statistic `resource_hotspots` ranks the anonymous grid with, so a named zone
    and an unnamed cell covering the same ground can never disagree.
    """
    field = _category_field(category)
    n = len(members)
    counts: dict[str, int] = {}
    bands: dict[int, int] = {}
    surveyors, stamps = set(), []
    worked = 0
    for o in members:
        counts[_type_of(o, field)] = counts.get(_type_of(o, field), 0) + 1
        band = o.data.get("band")
        if isinstance(band, (int, float)):
            b = max(1, min(8, int(band)))
            bands[b] = bands.get(b, 0) + 1
        if o.owner_handle:
            surveyors.add(o.owner_handle)
        ts = _obs_epoch(o.observed_at)
        if ts is not None:
            stamps.append(ts)
        if obs_mined(o):
            worked += 1
    ores = sorted(counts, key=lambda k: (-counts[k], k))
    return {
        "sightings": n,
        "surveyors": sorted(surveyors),
        "surveyor_count": len(surveyors),
        "ores": ores,
        "ore_counts": dict(counts),
        # Percent units — see the docstring.
        "ore_comp": {k: round(100.0 * v / n, 2) for k, v in counts.items()} if n else {},
        "ore_likely": {k: round(_wilson_lower_bound(v, n), 4) for k, v in counts.items()},
        "bands": {str(b): bands[b] for b in sorted(bands)},
        "avg_band": (round(sum(b * c for b, c in bands.items()) / sum(bands.values()), 2)
                     if bands else None),
        "worked": worked,
        "freshest": max(stamps) if stamps else None,
        "oldest": min(stamps) if stamps else None,
        "area_m2": (surface_cap_area_m2(radius_m, body_radius_m)
                    if radius_m else None),
        "status": "empty" if n == 0 else ("thin" if n < 10 else "surveyed"),
    }


def surface_cap_area_m2(radius_m: float, body_radius_m: float) -> float:
    """Area of the spherical cap a zone covers.

    Reported as an absolute area, never as a share of the body: a maximum 50 km
    zone is ~7,840 km2 against Daymar's ~1,093,600 km2, i.e. 0.72%, so a
    percentage reads as a rounding error forever.
    """
    if radius_m <= 0 or body_radius_m <= 0:
        return 0.0
    # Cap height for a great-circle surface radius r on a sphere R.
    theta = min(math.pi, float(radius_m) / float(body_radius_m))
    return 2.0 * math.pi * body_radius_m * body_radius_m * (1.0 - math.cos(theta))


def body_coverage(zones: list[dict], body_radius_m: float,
                  cell_m: float = RESOURCE_CELL_M) -> dict:
    """How much of a body the org has named, as absolute area.

    Union, never sum (zones may overlap by design). The union of N overlapping
    spherical caps needs inclusion-exclusion, so rasterize onto the SAME
    equal-area lattice the ore heatmap already bins into and count distinct
    cells — exact enough for a caption, and it reuses the projection the body
    plate is drawn in.
    """
    anchors = [a for a in (surface_zone_anchor(z) for z in zones) if a]
    if not anchors or body_radius_m <= 0:
        return {"zones": 0, "area_m2": 0.0, "cells": 0}
    n_lon, n_lat = grid_dims(body_radius_m, cell_m)
    cell_area = (4.0 * math.pi * body_radius_m * body_radius_m) / float(n_lon * n_lat)
    cells: set[tuple[int, int]] = set()
    for _body, lat, lon, radius_m in anchors:
        # Walk the cells of the anchor's bounding band and keep those whose
        # centre falls inside the cap. At RESOURCE_CELL_M a 50 km zone is a
        # handful of cells, so this stays cheap.
        dlat = math.degrees(radius_m / body_radius_m)
        lat_lo, lat_hi = max(-90.0, lat - dlat), min(90.0, lat + dlat)
        i_lat_lo = grid_cell(lat_lo, lon, body_radius_m, cell_m)[1]
        i_lat_hi = grid_cell(lat_hi, lon, body_radius_m, cell_m)[1]
        for i_lat in range(min(i_lat_lo, i_lat_hi), max(i_lat_lo, i_lat_hi) + 1):
            for i_lon in range(n_lon):
                c_lat, c_lon = grid_cell_center(i_lon, i_lat, body_radius_m, cell_m)
                if great_circle(c_lat, c_lon, lat, lon, body_radius_m)[0] <= radius_m:
                    cells.add((i_lon, i_lat))
    return {"zones": len(anchors), "cells": len(cells),
            "area_m2": len(cells) * cell_area}


def surface_zones_state(nav: NavData, system: str, zones: list[dict]) -> list[dict]:
    """Derived state for every SURFACE zone in `system`.

    The sibling of `survey_zones_state`, and deliberately NOT the same function:
    these rows must never reach `plan_halo_drop`. There is no quantum drop onto
    a moon's surface, so a surface zone is navigable (via its nearest QT marker)
    but never plannable — the row carries no `xyz`/`grid_radius_m` pocket
    geometry at all, so it cannot be mistaken for a #35 pocket dict.
    """
    out = []
    for z in zones:
        anchor = surface_zone_anchor(z)
        if anchor is None:
            continue
        body, lat, lon, radius_m = anchor
        # containers are keyed (system, name), and stored rows reference the
        # name current at capture time — resolve_container folds the upstream
        # naming drift that would otherwise orphan a zone's body.
        container = nav.resolve_container(z.get("system") or system, body)
        body_radius_m = float(getattr(container, "body_radius", 0.0) or 0.0)
        members = surface_zone_members(nav, z, body_radius_m)
        members_all = list(members)
        row = {
            "key": z["slug"], "kind": "surface", "zone_id": z["id"],
            "name": z["name"], "system": z.get("system") or system,
            "body": body, "center_lat": lat, "center_lon": lon,
            "radius_m": radius_m, "body_radius_m": body_radius_m or None,
            "closed": bool(z.get("closed")),
            "owner_handle": z.get("owner_handle"),
            # Everyone whose sightings land inside the circle — which, because
            # membership is geometric, includes members who never opened
            # Prospector. That is the point of passive contribution.
            "contributors": sorted({o.owner_handle for o in members if o.owner_handle}),
        }
        row.update(surface_zone_fit(members, body_radius_m, radius_m))
        # The other two lanes, on the SAME circle (#37.1 lanes). Each is the
        # identical rollup over its own category, so one renderer serves all
        # three and nothing about ore leaks into plants or fauna.
        row["lanes"] = {"resource": {k: row[k] for k in _LANE_KEYS if k in row}}
        for cat in SURFACE_ZONE_LANES:
            if cat == SURFACE_ZONE_CATEGORY:
                continue
            lane_members = surface_zone_members(nav, z, body_radius_m, category=cat)
            row["lanes"][cat] = surface_zone_fit(
                lane_members, body_radius_m, radius_m, category=cat)
            members_all.extend(lane_members)
        # Contributors span every lane. Membership is geometric, so somebody
        # who has only ever logged Hadanite inside this circle contributed to
        # it just as much as the miners did — crediting only the ore lane made
        # the card quietly tell them they had not.
        row["contributors"] = sorted(
            {o.owner_handle for o in members_all if o.owner_handle})
        # Health is computed over the MINING lane, which is what the row's
        # value, bands and ore mix are all about. Rolling plants and fauna into
        # it would let a botanist's afternoon certify an ore picture nobody has
        # sampled (#37.2).
        row["health"] = surface_zone_health(z, members, body_radius_m)
        # Staleness evidence per lane, same rule as health: the row's top level
        # is the MINING picture, so it is the ore sightings that must be
        # re-checked after a patch. A lane carries its own.
        row["patches"] = patch_evidence(
            (o.game_build, _obs_epoch(o.observed_at)) for o in members)
        # Navigable, never plannable (#37.1 §4): what a surface zone gets
        # INSTEAD of being a drop target is a route to the nearest quantum
        # marker, and the last leg flown by hand.
        #
        # There is no one helper for this. `nearest_qt_marker` wants an ENTITY
        # with .system/.container_name/.local_km and yields only a name and a
        # distance; the id comes from a separate name+system scan. So follow
        # resource_hotspots' recipe exactly: synthesize a throwaway Poi at the
        # centre, resolve, then scan. (That scan is ambiguous if two markers in
        # a system share a name — inherited, not introduced here.)
        if container is not None and body_radius_m > 0:
            target = Poi(
                id=-1, name="", system=row["system"], container_name=body, type="",
                local_km=local_km_from_latlon(lat, lon, body_radius_m),
                global_m=None, latitude=lat, longitude=lon, height_m=None,
                qt_marker=False,
            )
            row["nearest_qt"], row["nearest_qt_dist_m"] = nearest_qt_marker(
                nav, target, ROTATION_EPOCH)
            row["nearest_qt_id"] = next(
                (p.id for p in nav.qt_markers
                 if p.name == row["nearest_qt"] and p.system == row["system"]),
                None)
        else:
            row["nearest_qt"] = row["nearest_qt_id"] = row["nearest_qt_dist_m"] = None
        out.append(row)
    return out


# --- survey value layer (#37 slice 1) ---------------------------------------
# "Is this field worth mining?" — a relative-value score per surveyed
# pocket/zone from the org's own marks × the #32 price feed. Bases, honest and
# stated: "ores" (listed ores are priced), "density" (rocks seen, no priced
# ores — the category median stands in), "salvage" (wreck signal only — a
# different economy, never tiered against ore scores). Tiers are terciles
# across ONE per-system pool (a "$$$" means "best in this belt"), exactly the
# #32 resource_value_tiers mechanics. Derived on read; nothing stored.

# No leading \s*: every caller .strip()s the result, and a `\s*` prefix made
# .sub() quadratic on long runs of interior spaces (CodeQL py/polynomial-redos;
# ore names reach this from member input).
_ORE_SUFFIX_RE = re.compile(r"\((?:Raw|Ore)\)$", re.IGNORECASE)


def _ore_price_index(prices: dict) -> tuple[dict, float | None]:
    """(lookup, median_sell) from a build_resource_values category dict.
    Lookup keys: exact lowercased names first, then suffix-stripped aliases
    (a free-typed "Gold" still prices against "Gold (Raw)"; an alias never
    shadows a real entry). Median is over the real entries only — it backs
    the "density" basis when a cluster lists no priced ores."""
    exact: dict[str, float] = {}
    for name, entry in (prices or {}).items():
        sell = entry.get("sell") if isinstance(entry, dict) else entry
        if isinstance(sell, (int, float)) and sell > 0:
            exact[name.strip().lower()] = float(sell)
    idx = dict(exact)
    for name in list(exact):
        idx.setdefault(_ORE_SUFFIX_RE.sub("", name).strip(), exact[name])
    median = _pct(sorted(exact.values()), 0.5) if exact else None
    return idx, median


def _cluster_survey_signal(cluster: dict) -> dict:
    """The rocks/ores/salvage signal of any cluster shape we value: fit dicts
    (surveyed pockets, zones) carry it at top level; datamined Glaciem pockets
    carry it in their org-overlay `survey` sub-dict."""
    return cluster if "positive" in cluster else (cluster.get("survey") or {})


def _survey_value_from_index(sig: dict, idx: dict,
                             median_sell: float | None) -> dict | None:
    positives = int(sig.get("positive") or 0)
    salvage = bool(sig.get("salvage"))
    if positives <= 0:
        # No rock signal: a salvage-only cluster gets the ⚙ lane (untiered);
        # barren/empty gets NO value at all — the status line already says it.
        return ({"score": None, "tier": None, "basis": "salvage",
                 "salvage": True} if salvage else None)
    density = sig.get("density") or sig.get("status") or "medium"
    w = SURVEY_DENSITY_W.get(density, SURVEY_DENSITY_W["medium"])
    # "scanned" basis (#37 slice 3) — the strongest signal: actual mean
    # composition % × price, not mere ore presence. Any priced comp entry
    # qualifies; unpriced-only scans fall through to the presence bases.
    scan_comp = sig.get("scan_comp") or {}
    if scan_comp:
        # Quality weight (belt ore parity): each ore's price term scales by its
        # own mean band over the pivot — surface_value's avg_band rule, applied
        # per ore because a belt rock is a mix and a Q900 trace line must not
        # lift the iron that makes up the rock. Gated on a minimum number of
        # quality-stating scans; an ore no scan rated keeps weight 1.
        scan_q = (sig.get("scan_q") or {}
                  if int(sig.get("q_scans") or 0) >= BELT_QUALITY_MIN_SCANS else {})
        expect = 0.0
        priced = False
        for ore, pct in scan_comp.items():
            s = idx.get(ore.strip().lower())
            if s is None:
                s = idx.get(_ORE_SUFFIX_RE.sub("", ore).strip().lower())
            if s is not None and isinstance(pct, (int, float)):
                qb = (scan_q.get(ore) or {}).get("band")
                qw = float(qb) / SURFACE_BAND_PIVOT if qb else 1.0
                expect += (float(pct) / 100.0) * s * qw
                priced = True
        if priced:
            return {"score": round(w * expect), "tier": None,
                    "basis": "scanned", "scans": int(sig.get("scans") or 0),
                    "quality": bool(scan_q),
                    "avg_band": sig.get("avg_band") if scan_q else None,
                    "salvage": salvage}
    sells = []
    for ore in sig.get("ores") or []:
        s = idx.get(ore.strip().lower())
        if s is None:
            s = idx.get(_ORE_SUFFIX_RE.sub("", ore).strip().lower())
        if s is not None:
            sells.append(s)
    if sells:
        return {"score": round(w * sum(sells) / len(sells)), "tier": None,
                "basis": "ores", "salvage": salvage}
    if median_sell:
        return {"score": round(w * median_sell), "tier": None,
                "basis": "density", "salvage": salvage}
    return ({"score": None, "tier": None, "basis": "salvage",
             "salvage": True} if salvage else None)


def survey_value(cluster: dict, prices: dict) -> dict | None:
    """Value one cluster against a build_resource_values category dict:
    {score, tier: None, basis, salvage} or None when there's nothing honest
    to say. Tier stays None here — it's relative, so only the pool step
    (annotate_survey_values) can stamp it."""
    idx, median = _ore_price_index(prices)
    return _survey_value_from_index(_cluster_survey_signal(cluster), idx, median)


def annotate_survey_values(clusters: list[dict], prices: dict) -> list[dict]:
    """Value + tier every cluster of ONE tercile pool (call once per system —
    tiers are only comparable within the pool they were cut from). Returns
    copies ({**c, "value": ...}); never mutates the inputs — the pockets come
    straight out of the version-keyed survey_state cache. Unscoreable rows
    pass through without a `value` key: no signal, no badge."""
    idx, median = _ore_price_index(prices)
    vals: dict[str, dict] = {}
    for c in clusters:
        v = _survey_value_from_index(_cluster_survey_signal(c), idx, median)
        if v is not None:
            vals[c["key"]] = v
    tiers = resource_value_tiers({k: v["score"] for k, v in vals.items()
                                  if v["score"]})
    out = []
    for c in clusters:
        v = vals.get(c["key"])
        if v is None:
            out.append(c)
            continue
        t = tiers.get(c["key"])
        out.append({**c, "value": ({**v, "tier": t["tier"]} if t else dict(v))})
    return out


# --- ore-first routing (#37 slice 2) ----------------------------------------
# "Take me to the Quantainium": rank every survey cluster that has EVIDENCE
# of the ore (a positive mark listing it) by likelihood × density, gate by
# drop plannability, and let the caller sort by likelihood / distance /
# value. The planetary element-finder reflex, extended to the belts.


def _ore_key(name) -> str:
    """Normalized ore-name key for matching free-typed survey ores against a
    requested ore ('gold' == 'Gold (Raw)' == 'GOLD (ORE)')."""
    return _ORE_SUFFIX_RE.sub("", (name or "").strip()).strip().lower()


def find_ore_in_space(nav: NavData, ore: str, clusters: list[dict], *,
                      start=None, t_ref: float | None = None,
                      sort: str = "likely", depleted=frozenset(),
                      markers=None) -> list[dict]:
    """Ranked deep-space sources for `ore` over one system's survey clusters
    (#37 slice 2, design §4.1). Only clusters with EVIDENCE rank — at least
    one positive mark listing the ore; an empty result is the honest "no
    mapped source" answer, never a guess.

    Likelihood = (k listing marks / n positive marks) shrunk toward the
    pool-wide rate by RESOURCE_PRIOR_STRENGTH pseudo-marks — a lucky 2-mark
    zone can't outrank a proven 20-mark one. Rank score multiplies by the
    density weight (more rocks = more chances). `p` is emitted only at ≥3
    positive marks (§4.3: early data guides, it doesn't promise).

    Reach (needs `start` + `markers`): best closest-approach of any
    start→marker jump chord to the cluster center — "hit" inside the pocket
    envelope, "plannable" inside POCKET_MISS_CEILING_M, else "expedition"
    with the sublight creep distance. Expeditions and `depleted` clusters
    (the ⛏ mined-out board) always rank AFTER clean plannable rows, flagged
    never hidden."""
    key = _ore_key(ore)
    alpha = RESOURCE_PRIOR_STRENGTH
    sigs, tot_k, tot_n = [], 0, 0
    for c in clusters:
        sig = _cluster_survey_signal(c)
        n = int(sig.get("positive") or 0)
        if n <= 0:
            sigs.append(None)
            continue
        k = sum(v for name, v in (sig.get("ore_counts") or {}).items()
                if _ore_key(name) == key)
        sigs.append((sig, n, k))
        tot_k += k
        tot_n += n
    if tot_n <= 0 or tot_k <= 0:
        return []
    prior_p = tot_k / tot_n
    # Scan sharpening prior (#37 slice 3): the pool's mean scanned comp% for
    # this ore. UNSCANNED clusters use it as their multiplier when any scans
    # exist — so scanning above the pool mean up-ranks and below down-ranks,
    # and nobody is ever punished for contributing a scan (a literal
    # ×comp%-only-when-scanned would rank honest data below ignorance).
    pool_pcts = []
    for packed in sigs:
        if packed is None:
            continue
        for name, v in (packed[0].get("scan_comp") or {}).items():
            if _ore_key(name) == key and isinstance(v, (int, float)):
                pool_pcts.append(float(v))
    pool_scan_mean = (sum(pool_pcts) / len(pool_pcts)) if pool_pcts else None
    start_pos = (entity_global_m(nav, start, t_ref or ROTATION_EPOCH)
                 if start is not None else None)
    marker_pos = ([entity_global_m(nav, m, t_ref or ROTATION_EPOCH)
                   for m in markers or []] if start_pos is not None else [])
    marker_pos = [p for p in marker_pos if p is not None]
    rows = []
    for c, packed in zip(clusters, sigs):
        if packed is None:
            continue
        sig, n, k = packed
        if k <= 0 or not c.get("xyz"):
            continue
        density = sig.get("density") or sig.get("status") or "medium"
        w = SURVEY_DENSITY_W.get(density, SURVEY_DENSITY_W["medium"])
        p = (k + alpha * prior_p) / (n + alpha)
        # Scan sharpening (#37 slice 3, §4.1): a cluster's own mean scanned
        # comp% scales its rank; unscanned clusters fall back to the pool's
        # scanned mean (see pool_scan_mean above) so the comparison is
        # comp-vs-comp, never data-vs-ignorance.
        scan_pct = next((float(v) for name, v in
                         (sig.get("scan_comp") or {}).items()
                         if _ore_key(name) == key
                         and isinstance(v, (int, float))), None)
        eff_pct = scan_pct if scan_pct is not None else pool_scan_mean
        rank = p * w * (eff_pct / 100.0 if eff_pct is not None else 1.0)
        radius = c.get("grid_radius_m") or GLACIEM_POCKET_RADIUS_M
        reach = creep_m = dist_m = None
        if start_pos is not None and marker_pos:
            best_miss = min(_seg_point_dist(start_pos, mp, c["xyz"])
                            for mp in marker_pos)
            if best_miss <= radius:
                reach = "hit"
            elif best_miss <= POCKET_MISS_CEILING_M:
                reach = "plannable"
            else:
                reach, creep_m = "expedition", best_miss
        if start is not None:
            dest = Poi(id=-2, name=c.get("name") or c["key"],
                       system=getattr(start, "system", None) or "",
                       container_name=None, type="", local_km=None,
                       global_m=tuple(c["xyz"]), latitude=None,
                       longitude=None, height_m=None, qt_marker=False)
            dist_m = travel_cost(nav, start, dest, t_ref)["distance_m"]
        is_dep = c["key"] in depleted
        rows.append({
            "key": c["key"], "kind": c.get("kind"),
            "name": c.get("name"), "system": c.get("system"),
            "xyz": list(c["xyz"]), "grid_radius_m": radius,
            "marks": sig.get("marks"), "n_pos": n, "n_ore": k,
            "p": (p if n >= FINDER_MIN_SAMPLES else None),  # §4.3 honesty gate
            "score": rank, "scan_pct": scan_pct,
            "ores": sig.get("ores") or [], "value": c.get("value"),
            "salvage": bool(sig.get("salvage")),
            "depleted": is_dep, "reach": reach, "creep_m": creep_m,
            "dist_m": dist_m,
            # A QT-anchored zone (belt_zone_qt_anchor) is reached by jumping
            # to its marker — the finder offers that instead of a drop plan.
            "qt_anchor": c.get("qt_anchor"),
            # rank bucket: clean → expedition → mined-out (never hidden)
            "_b": 2 if is_dep else (1 if reach == "expedition" else 0),
        })
    if sort == "near" and start_pos is not None:
        rows.sort(key=lambda r: (r["_b"],
                                 r["dist_m"] if r["dist_m"] is not None
                                 else math.inf, -r["score"]))
    elif sort == "value":
        dists = sorted(r["dist_m"] for r in rows if r["dist_m"] is not None)
        scale = max(1.0, _pct(dists, 0.5)) if dists else None

        def _vrank(r):
            v = (r.get("value") or {}).get("score") or 0
            base = r["score"] * (1.0 + v)
            if scale is not None:
                d = r["dist_m"] if r["dist_m"] is not None else scale * 10
                base /= 1.0 + d / scale
            return (r["_b"], -base)
        rows.sort(key=_vrank)
    else:
        rows.sort(key=lambda r: (r["_b"], -r["score"], -r["n_pos"]))
    for r in rows:
        del r["_b"]
    return rows


# The §4.3 honesty gate, shared by both halves of the element finder: below
# this many samples an area shows a COUNT ("1 of 1 node"), never a percentage,
# and ranks behind every area that clears it.
FINDER_MIN_SAMPLES = 3


def merge_finder_rows(surface: list[dict], belt: list[dict],
                      sort: str = "likely") -> list[dict]:
    """One ranked element-finder list from planet-surface hotspots
    (resource_hotspots) and belt survey clusters (find_ore_in_space rows;
    other-system rows flagged `afar`). Each input arrives in its own sort order
    and keeps it; the two are interleaved, never re-scored against each other.

    2026-10-08: the finder showed two stacked tables, and a lone surface node
    read "100%" above a belt zone where 8 of 27 marks were the ore — the planet
    table had no honesty gate, and even its Wilson rank prefers 1/1 (0.21) to
    8/27 (0.16). So rows are tiered first:
      0  evidence: >= FINDER_MIN_SAMPLES samples
      1  early lead: fewer samples (shown as a count, `p` None)
      2  belt expedition (no jump chord near it from here)
      3  belt reported mined out
    In "near" order distance is the point, so tiers 0 and 1 share a rank.
    Within a tier the two lists merge by their heads: the Wilson lower bound of
    (n_ore, samples) — or travel distance in "near" order.

    Rows come back as the input dicts plus `kind` ("surface"|"belt"),
    `samples`, `tier`, and `p` gated (None under the threshold)."""
    def prep(r, kind):
        n = int((r.get("n") if kind == "surface" else r.get("n_pos")) or 0)
        row = {**r, "kind": kind, "samples": n}
        if n < FINDER_MIN_SAMPLES:
            row["p"] = None
        if kind == "belt" and r.get("depleted"):
            tier = 3
        elif kind == "belt" and r.get("reach") == "expedition":
            tier = 2
        elif n < FINDER_MIN_SAMPLES and sort != "near":
            tier = 1
        else:
            tier = 0
        row["tier"] = tier
        row["_conf"] = _wilson_lower_bound(int(r.get("n_ore") or 0), n)
        row["_dist"] = r.get("travel_m") if kind == "surface" else r.get("dist_m")
        return row

    def better(a, b):
        if sort == "near":
            da = a["_dist"] if a["_dist"] is not None else math.inf
            db = b["_dist"] if b["_dist"] is not None else math.inf
            if da != db:
                return da < db
        return (a["_conf"], a["n_ore"]) >= (b["_conf"], b["n_ore"])

    left = [prep(r, "surface") for r in surface]
    right = [prep(r, "belt") for r in belt]
    out = []
    for tier in sorted({r["tier"] for r in left + right}):
        a = [r for r in left if r["tier"] == tier]
        b = [r for r in right if r["tier"] == tier]
        i = j = 0
        while i < len(a) and j < len(b):
            if better(a[i], b[j]):
                out.append(a[i]); i += 1
            else:
                out.append(b[j]); j += 1
        out.extend(a[i:]); out.extend(b[j:])
    for r in out:
        del r["_conf"], r["_dist"]
    return out


# --- radar reference layers (#37 slice 0) ----------------------------------


def radar_ref_pois(nav: NavData, system: str, center, radius_m: float,
                   viewer_owner_ids=None, cap: int = 16,
                   t_ref: float | None = None) -> list[dict]:
    """Reference POIs near a pocket center for the radar overlay: fixed
    landmarks (stations, gateways, org pins) that orient a pilot the pocket
    geometry can't — QT-marked ones are the only markers actually visible
    in-game from deep space. Filters: admin-disabled out, survey marks out
    (they're the heatmap's layer, not a landmark), private POIs only for
    their owner, and SAME SYSTEM ONLY — every system's coords center on its
    own (0,0,0), so a bare distance filter would pull cross-system phantoms.
    Nearest `cap` within `radius_m`, distance-sorted."""
    t_ref = ROTATION_EPOCH if t_ref is None else t_ref
    owner_ids = viewer_owner_ids or set()
    out = []
    for p in list(nav.pois.values()):     # snapshot; see survey_marks
        if not poi_active(p) or p.system != system:
            continue
        if (p.type or "").strip().lower() == SURVEY_POI_TYPE:
            continue
        if not poi_visible_to(p, owner_ids):
            continue
        g = poi_global_m(nav, p, t_ref)
        if g is None:
            continue
        d = dist3(g, center)
        if d > radius_m:
            continue
        out.append({"id": p.id, "name": p.name,
                    "x": g[0], "y": g[1], "z": g[2], "dist_m": d,
                    "type": p.type, "source": p.source,
                    "custom": bool(p.custom), "qt": bool(p.qt_marker)})
    out.sort(key=lambda r: r["dist_m"])
    return out[:cap]


def _heat_cell_size(grid_radius_m: float) -> float:
    """Nice-rounded heatmap cell edge ≈ 1/8 of the pocket radius (a 16×16-ish
    grid at full-pocket zoom — coarse enough that an evening of marks fills
    cells, fine enough to show structure)."""
    raw = max(grid_radius_m, 8_000.0) / 8.0
    mag = 10.0 ** math.floor(math.log10(raw))
    for mult in (5.0, 2.0, 1.0):
        if mult * mag <= raw:
            return mult * mag
    return mag


def survey_heat_cells(marks: list[dict], center, grid_radius_m: float,
                      window_s: float | None = None,
                      t_ref: float | None = None) -> dict:
    """The pocket-plane mirror of resource_cells (#37): bucket a pocket's
    survey marks into square (dx, dy) cells — top-down like the radar, z
    ignored — so the heatmap can show where mineables actually spawn and, via
    the age window, whether that pattern moves over time.

    `window_s` keeps only marks created within the window of `t_ref`; a mark
    with no `created` (pre-#37) has unknown age and appears in the ALL view
    only — never guessed fresh. Per cell: mark counts, mean density weight
    (SURVEY_DENSITY_W), plurality `top` ore, `comp` shrunk toward the
    pocket-wide ore rate (the resource_cells prior discipline), `barren`
    (surveyed-empty ≠ unsurveyed — negatives stay first-class), and the
    newest member's epoch. Derived on read, never stored."""
    members = [m for m in marks
               if dist3(m["xyz"], center) <= 1.2 * grid_radius_m]
    if window_s is not None:
        cutoff = (t_ref or 0.0) - window_s
        members = [m for m in members
                   if m.get("created") is not None and m["created"] >= cutoff]
    cell_m = _heat_cell_size(grid_radius_m)
    # Pocket-wide ore rate = the shrinkage prior, from the SAME windowed pool
    # so a 7-day view isn't dragged toward last patch's ores.
    pool: dict[str, int] = {}
    for m in members:
        if m["positive"]:
            for ore in m["ores"]:
                pool[ore] = pool.get(ore, 0) + 1
    pool_n = sum(pool.values())
    prior = {ore: c / pool_n for ore, c in pool.items()} if pool_n else {}
    cells: dict[tuple[int, int], list[dict]] = {}
    for m in members:
        key = (math.floor((m["xyz"][0] - center[0]) / cell_m),
               math.floor((m["xyz"][1] - center[1]) / cell_m))
        cells.setdefault(key, []).append(m)
    out = []
    for (i, j), ms in cells.items():
        counts: dict[str, int] = {}
        for m in ms:
            if m["positive"]:
                for ore in m["ores"]:
                    counts[ore] = counts.get(ore, 0) + 1
        n_ore = sum(counts.values())
        pos_n = sum(1 for m in ms if m["positive"])
        times = [m["created"] for m in ms if m.get("created") is not None]
        out.append({
            # Cell-center offset from the pocket center, radar dx/dy meters.
            "dx": (i + 0.5) * cell_m, "dy": (j + 0.5) * cell_m,
            "n": len(ms), "pos_n": pos_n,
            "density": sum(SURVEY_DENSITY_W.get(m["rocks"], 0.0)
                           for m in ms) / len(ms),
            "barren": pos_n == 0,
            # Plurality ore actually logged here (raw counts, ties broken
            # alphabetically for determinism); comp = shrunk probabilities.
            "top": (min(sorted(counts), key=lambda o: -counts[o])
                    if counts else None),
            "comp": _shrunk_composition(counts, n_ore, prior,
                                        RESOURCE_PRIOR_STRENGTH),
            "last_t": max(times) if times else None,
        })
    out.sort(key=lambda c: (c["dx"], c["dy"]))
    return {"cell_m": cell_m, "cells": out, "n_marks": len(members)}


def _pct(sorted_vals: list[float], p: float) -> float:
    """Percentile by linear interpolation over a pre-sorted list."""
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def survey_field_model(marks: list[dict]) -> dict | None:
    """Tier-2 fit: ring-level statistics over rock-positive marks — the
    exportable field model. None below SURVEY_MODEL_MIN_MARKS: percentile
    claims from a handful of points would be noise dressed as knowledge
    (tier-1 targeting keeps working regardless). Coverage = fraction of
    1-degree ring bins holding at least one positive mark."""
    pos = [m for m in marks if m["positive"]]
    if len(pos) < SURVEY_MODEL_MIN_MARKS:
        return None
    rs = sorted(math.hypot(m["xyz"][0], m["xyz"][1]) for m in pos)
    zs = sorted(abs(m["xyz"][2]) for m in pos)
    bins = {int(math.degrees(math.atan2(m["xyz"][1], m["xyz"][0])) % 360)
            for m in pos}
    return {
        "samples": len(pos),
        "r_med_m": _pct(rs, 0.5),
        "r_inner_m": _pct(rs, 0.05),
        "r_outer_m": _pct(rs, 0.95),
        "half_height_m": _pct(zs, 0.95),
        "coverage": len(bins) / 360.0,
    }


def derive_survey_stats(marks: list[dict]) -> dict:
    """Org survey activity, derived live from the marks themselves (#37 §5.2).

    No survey_runs table: a *session* is read out of the mark stream — one
    member's consecutive marks bridge into a sitting while the `created` gap
    stays under SURVEY_SESSION_GAP_S and the zone tag doesn't change — so
    deleting marks heals the stats. Marks without a `created` stamp (pre-#37)
    still count in every tally but never in sessions or first/latest: unknown
    age is never guessed. Callers rolling up several systems tag each mark
    with a `system` key first (survey_marks emits none).

    Returns {totals, members (ranked marks desc), zones ({zone_id: activity})}.
    """
    members: dict[str, dict] = {}
    zones: dict[int, dict] = {}
    stamped: dict[str, list[dict]] = {}
    for m in marks:
        who = m.get("owner_handle") or "unknown"
        row = members.setdefault(who, {
            "handle": who, "marks": 0, "positives": 0, "scans": 0,
            "sessions": 0, "first": None, "latest": None,
            "systems": set(), "zones": set()})
        row["marks"] += 1
        row["positives"] += 1 if m.get("positive") else 0
        row["scans"] += 1 if m.get("scan") else 0
        if m.get("system"):
            row["systems"].add(m["system"])
        created = m.get("created")
        if isinstance(created, (int, float)):
            row["first"] = created if row["first"] is None else min(row["first"], created)
            row["latest"] = created if row["latest"] is None else max(row["latest"], created)
            stamped.setdefault(who, []).append(m)
        zid = m.get("zone_id")
        if zid is not None:
            row["zones"].add(zid)
            z = zones.setdefault(zid, {"marks": 0, "positives": 0, "scans": 0,
                                       "latest": None, "surveyors": set()})
            z["marks"] += 1
            z["positives"] += 1 if m.get("positive") else 0
            z["scans"] += 1 if m.get("scan") else 0
            z["surveyors"].add(who)
            if isinstance(created, (int, float)):
                z["latest"] = created if z["latest"] is None else max(z["latest"], created)
    for who, ms in stamped.items():
        ms.sort(key=lambda m: m["created"])
        prev = None
        for m in ms:
            if (prev is None or m["created"] - prev["created"] > SURVEY_SESSION_GAP_S
                    or m.get("zone_id") != prev.get("zone_id")):
                members[who]["sessions"] += 1
            prev = m
    out_members = sorted(
        ({**row, "systems": sorted(row["systems"]), "zones": len(row["zones"])}
         for row in members.values()),
        key=lambda r: (-r["marks"], r["handle"].lower()))
    out_zones = {zid: {**z, "surveyors": len(z["surveyors"])}
                 for zid, z in zones.items()}
    return {
        "totals": {
            "marks": len(marks),
            "positives": sum(r["positives"] for r in out_members),
            "scans": sum(r["scans"] for r in out_members),
            "sessions": sum(r["sessions"] for r in out_members),
            "members": len(out_members),
            "zones": len(out_zones),
        },
        "members": out_members,
        "zones": out_zones,
    }



# --- surface value basis + activity adapter (#37.1) -------------------------
# Two things that LOOK like they carry over from the belt side and do not.
#
# 1. VALUE. `_survey_value_from_index` scores `SURVEY_DENSITY_W[density] x
#    price` and bails when `positives <= 0` — it is built on the rocks-density
#    ladder a survey MARK carries. An observation has ore, band and quality:
#    no positives, no rocks, no density, and not even the salvage escape
#    hatch. Every surface row would fall through unscored and every value chip
#    would render blank. So surface zones get a fifth basis of their own.
#
# 2. ACTIVITY. `derive_survey_stats` buckets on a `zone_id` tag that geometric
#    membership never sets, and sessionizes on a numeric `created` where an
#    observation carries an ISO string. Without an adapter every surface zone
#    reports `surveyors: 0, latest: None`, and "mining is surveying" quietly
#    isn't true.

# Band is the signal-strength read of a deposit, 1..8. Weighting is linear and
# normalized at band 4, so an average-band-4 zone scores its raw expected
# price and the ladder neither inflates nor flattens the range.
SURFACE_BAND_PIVOT = 4.0


def surface_value(fit: dict, idx: dict, median_sell: float | None) -> dict | None:
    """Score one surface zone: band weight x expected ore price, discounted
    for sample size. None when there is nothing honest to say.

    The composition weight is the **Wilson lower bound** of each ore's hit
    rate, not its raw share — the same statistic `resource_hotspots` ranks the
    anonymous grid with, so a named zone and an unnamed cell over the same
    ground can never disagree. It also does the sample-size work for free:
    three lucky Quantanium hits score as ~0.44 of a Quantanium zone, twenty as
    ~0.84, where raw composition would call both of them 100%.
    """
    n = int(fit.get("sightings") or 0)
    if n <= 0:
        return None                      # empty zone: the status line says it
    likely = fit.get("ore_likely") or {}
    expect, priced = 0.0, False
    for ore, p in likely.items():
        sell = idx.get(ore.strip().lower())
        if sell is None:
            sell = idx.get(_ORE_SUFFIX_RE.sub("", ore).strip().lower())
        if sell is not None and isinstance(p, (int, float)):
            expect += float(p) * sell
            priced = True
    if not priced:
        # Ores seen but none of them priced (an unlisted or newly-added ore).
        # The category median stands in, exactly as the belt "density" basis
        # does — the zone is still evidence, just not price-resolvable.
        if not median_sell:
            return None
        expect = median_sell * _wilson_lower_bound(n, n)
    avg_band = fit.get("avg_band")
    w = (float(avg_band) / SURFACE_BAND_PIVOT) if avg_band else 1.0
    return {"score": round(w * expect), "tier": None, "basis": "surface",
            "priced": priced, "sightings": n, "avg_band": avg_band,
            "salvage": False}


def annotate_surface_values(zones: list[dict], prices: dict) -> list[dict]:
    """Value + tier every surface zone of ONE pool. Returns copies.

    **Its own pool, deliberately.** A `$$$` chip means "best in this pool", so
    tiering a moon patch against a belt pocket would silently redefine what the
    badge says. Cut the terciles across surface zones only and `$$$` means
    "the best surface area we know in this system" — a different and honest
    claim. Call once per system, like annotate_survey_values.
    """
    idx, median = _ore_price_index(prices)
    vals: dict[str, dict] = {}
    for z in zones:
        v = surface_value(z, idx, median)
        if v is not None:
            vals[z["key"]] = v
    tiers = resource_value_tiers({k: v["score"] for k, v in vals.items()
                                  if v["score"]})
    out = []
    for z in zones:
        v = vals.get(z["key"])
        if v is None:
            out.append(z)
            continue
        t = tiers.get(z["key"])
        val = {**v, "tier": t["tier"]} if t else dict(v)
        # Mirrored into the ore lane as well as the top level: the top level is
        # where every reader that predates lanes looks, the lane is where one
        # renderer can find all three the same way.
        lanes = dict(z.get("lanes") or {})
        if lanes.get(SURFACE_ZONE_CATEGORY) is not None:
            lanes[SURFACE_ZONE_CATEGORY] = {**lanes[SURFACE_ZONE_CATEGORY],
                                            "value": dict(val)}
        out.append({**z, "value": val, "lanes": lanes} if lanes
                   else {**z, "value": val})
    return out


# --- survey health (#37.2) -------------------------------------------------
# "Can I trust these numbers yet?" \u2014 NOT "how much work has been done". The two
# diverge, and picking the wrong one is how a health bar becomes a guilt bar.
#
# Health is ORTHOGONAL TO VALUE and must stay that way: a thoroughly-surveyed
# barren patch is ~100% healthy and worth nothing, and that pairing is the most
# useful thing the org can be told about a piece of ground. Never blend them.

# Buckets are FIXED PER ZONE, not absolute-size cells. At the app's 2 km
# resource grid a 50 km zone holds ~1,960 cells, so even 200 perfectly-spread
# sightings would read 10% and the bar would be useless forever. Health is
# about SPREAD, not resolution \u2014 and a fixed count is also what lets a 5 km
# zone and a 50 km zone carry comparable percentages.
SURFACE_HEALTH_WEDGES = 12
SURFACE_HEALTH_RINGS = 2          # boundary at R/sqrt(2): equal AREA per ring
BELT_HEALTH_SHELLS = 2            # boundary at R/cbrt(2): equal VOLUME per shell
SURFACE_HEALTH_BUCKETS = SURFACE_HEALTH_WEDGES * SURFACE_HEALTH_RINGS
BELT_HEALTH_BUCKETS = 8 * BELT_HEALTH_SHELLS      # octants x shells

# The picture counts as SETTLED when the interval on it sits inside this band.
# A STATED TOLERANCE is what makes 100% reachable: scoring "lower bound over
# raw share" only reaches 1.0 in the low thousands of marks, so the bar
# asymptotes near 80% and never retires. Measured on the prototype corpus,
# 0.05 also gives the best gradient \u2014 a real survey climbs 68% -> 96% between
# 120 and 250 marks, which is the range where a member can see their own
# contribution move the number. Looser (0.07+) and 120 marks already reads 93%,
# so there is no reason to keep going.
SURVEY_SETTLED_TOL = 0.05
SURVEY_HEALTH_HALFLIFE_D = 120.0

# Coverage and convergence MULTIPLY. A weighted sum lets a zone buy health it
# has not earned: measured on the prototype, 80 marks in a single wedge scored
# 46% under a sum, nearly all of it from convergence, scan depth and freshness
# \u2014 three measures of how good the SAMPLE is, which say nothing when the sample
# does not represent the zone. As gates it reads 9%, which is both honest and
# instructive to whoever is farming one outcrop.
#
# Scan depth and freshness are per-sample quality MODIFIERS, so they attenuate
# rather than contribute: a zone with no scanner readings still has a real
# presence picture, it just cannot be valued as precisely.
_HEALTH_MOD_FLOOR = 0.70
_HEALTH_MOD_SCAN = 0.20
_HEALTH_MOD_FRESH = 0.10


def _health_convergence(counts: dict, n: int) -> float:
    """How settled the mix is: interval half-width against SURVEY_SETTLED_TOL,
    weighted by each type's share so the dominant ores dominate the verdict.

    `counts` is {type: how many pieces of evidence mentioned it} and `n` is the
    evidence those were counted over. With NO types at all the zone is not
    unmeasurable \u2014 the claim it makes is "there is nothing here", which
    converges through the upper bound instead."""
    if n <= 0:
        return 0.0
    if not counts:
        hi = _wilson_upper_bound(0, n)
        return min(1.0, SURVEY_SETTLED_TOL / hi) if hi > 0 else 1.0
    total = sum(counts.values()) or 1
    acc = 0.0
    for _t, k in counts.items():
        half = max((k / n) - _wilson_lower_bound(k, n), 1e-9)
        acc += (k / total) * min(1.0, SURVEY_SETTLED_TOL / half)
    return min(1.0, acc)


def _health_freshness(ages_d: list[float]) -> float:
    """MEDIAN age on a half-life decay, not the mean: one recent visit must not
    refresh a year-old survey. Nodes respawn and patches move distributions, so
    old evidence is weaker evidence even when there is a lot of it."""
    if not ages_d:
        return 0.0
    ages = sorted(ages_d)
    return 0.5 ** (ages[len(ages) // 2] / SURVEY_HEALTH_HALFLIFE_D)


def _health_score(coverage: float, convergence: float, scan: float,
                  fresh: float, seen: int, total: int) -> dict:
    core = coverage * convergence
    mod = (_HEALTH_MOD_FLOOR + _HEALTH_MOD_SCAN * scan + _HEALTH_MOD_FRESH * fresh)
    # `next` is a KEY, not a sentence: the frontend owns copy everywhere else in
    # this app, and it is the side that knows the sector count to quote.
    if coverage < 0.9:
        nxt = "coverage"
    elif convergence < 0.8:
        nxt = "convergence"
    elif scan < 0.5:
        nxt = "scan"
    elif fresh < 0.5:
        nxt = "fresh"
    else:
        nxt = "settled"
    return {"score": round(core * mod, 4),
            "coverage": round(coverage, 4), "convergence": round(convergence, 4),
            "scan": round(scan, 4), "fresh": round(fresh, 4),
            "sectors_seen": seen, "sectors": total, "next": nxt}


def surface_zone_health(zone: dict, members: list, body_radius_m: float,
                        now: float | None = None) -> dict:
    """Health for a ground area: wedges x equal-area rings over its circle.

    A NEGATIVE-looking sighting still covers its sector. "Nothing here" is real
    evidence and this codebase already treats it as first-class \u2014 which is what
    makes the gameable behaviour (drive the blank sectors and log honestly) the
    behaviour the org wants anyway."""
    anchor = surface_zone_anchor(zone)
    if anchor is None or body_radius_m <= 0:
        return _health_score(0.0, 0.0, 0.0, 0.0, 0, SURFACE_HEALTH_BUCKETS)
    _body, z_lat, z_lon, radius_m = anchor
    now = time.time() if now is None else now
    seen, counts, banded, ages = set(), {}, 0, []
    for o in members:
        if o.latitude is None or o.longitude is None:
            continue
        dist_m, bearing = great_circle(o.latitude, o.longitude, z_lat, z_lon,
                                       body_radius_m)
        if dist_m > radius_m:
            continue
        wedge = int((bearing % 360.0) / (360.0 / SURFACE_HEALTH_WEDGES))
        ring = 0 if dist_m <= radius_m / math.sqrt(2) else 1
        seen.add((wedge, ring))
        ore = o.data.get("ore")
        if ore:
            counts[ore] = counts.get(ore, 0) + 1
        if o.data.get("band"):
            banded += 1
        ts = _obs_epoch(o.observed_at)
        ages.append(max(0.0, (now - ts) / 86400.0) if ts else 3650.0)
    n = len(ages)
    return _health_score(
        len(seen) / SURFACE_HEALTH_BUCKETS, _health_convergence(counts, n),
        (banded / n) if n else 0.0, _health_freshness(ages),
        len(seen), SURFACE_HEALTH_BUCKETS)


def belt_zone_health(fit: dict, members: list[dict],
                     now: float | None = None) -> dict:
    """Health for a deep-space zone. Same four components, different geometry:
    a pocket is a 3D scatter, not a cap, so spread is octants x equal-volume
    shells inside the fitted envelope rather than wedges x rings.

    Denominator is POSITIVE marks, matching `ore_counts`: a "nothing here" mark
    lists no ore, so it is not a trial the ore fraction could have failed \u2014 but
    it does still cover its octant, which is the point of logging it."""
    centre, radius = fit.get("xyz"), fit.get("grid_radius_m") or 0.0
    if not centre or radius <= 0 or not members:
        return _health_score(0.0, 0.0, 0.0, 0.0, 0, BELT_HEALTH_BUCKETS)
    now = time.time() if now is None else now
    inner = radius / (2.0 ** (1.0 / 3.0))
    seen, ages = set(), []
    for m in members:
        d = dist3(m["xyz"], centre)
        if d > radius:
            continue
        octant = ((1 if m["xyz"][0] >= centre[0] else 0)
                  | (2 if m["xyz"][1] >= centre[1] else 0)
                  | (4 if m["xyz"][2] >= centre[2] else 0))
        seen.add((octant, 0 if d <= inner else 1))
        ts = m.get("created")
        ages.append(max(0.0, (now - ts) / 86400.0) if ts else 3650.0)
    positives = [m for m in members if m.get("positive")]
    n_pos = len(positives)
    scans = int(fit.get("scans") or 0)
    return _health_score(
        len(seen) / BELT_HEALTH_BUCKETS,
        _health_convergence(_survey_ore_counts(positives), n_pos),
        (scans / n_pos) if n_pos else 0.0, _health_freshness(ages),
        len(seen), BELT_HEALTH_BUCKETS)


# --- patch staleness (#37 §6.1, #37.1 §12.1) ----------------------------------
#
# A patch reshuffles where ore spawns, so evidence gathered on an older build is
# a claim nobody has re-checked. Captures carry the watcher's build
# (`sc-alpha-4.9.0/12344265`); a zone is STALE when none of its evidence is from
# the org's current patch. Nothing is stored: the verdict is derived per read,
# and one sighting on the current patch clears it, the "still active?" confirm
# of the danger board made automatic.
#
# Compared at the PATCH (the version in the branch name), not the changelist:
# a hotfix ships a new changelist without moving a rock, and flagging every
# zone org-wide each time one lands would teach people to ignore the badge.
# `sc-alpha-4.8.0-hotfix` is patch 4.8.0.

# How recently a member's watcher must have reported for their build to count
# toward the org's current patch. The current patch is STICKY beyond it (see
# `current_patch`), so a quiet week never un-knows it.
PATCH_WINDOW_S = 72 * 3600
# Bounded + anchored on a non-digit so .search() stays linear on a long digit
# run (CodeQL py/polynomial-redos; the build string comes from the watcher).
_PATCH_RE = re.compile(r"(?<!\d)(\d{1,9})\.(\d{1,9})(?:\.(\d{1,9}))?")


def patch_of(build) -> str | None:
    """`sc-alpha-4.9.0/12344265` -> `4.9.0`; None when it can't be read."""
    if not build:
        return None
    m = _PATCH_RE.search(str(build).split("/", 1)[0])
    if not m:
        return None
    return f"{m.group(1)}.{m.group(2)}.{m.group(3) or 0}"


def _patch_order(patch: str) -> tuple:
    try:
        return tuple(int(x) for x in patch.split("."))
    except (AttributeError, ValueError):
        return ()


def current_patch(seen: dict, now: float,
                  window_s: float = PATCH_WINDOW_S) -> str | None:
    """The org's current patch: what most MEMBERS' watchers reported in the
    last `window_s`. Counted per member, not per post, so one parked
    heartbeat can't outvote a squadron. A majority rather than the newest
    because PTU testers run ahead of everyone else; a tie goes to the newer
    patch. None when nobody reported inside the window."""
    tally: dict[str, int] = {}
    for rec in seen.values():
        p, t = rec.get("patch"), rec.get("t") or 0.0
        if p and now - t <= window_s:
            tally[p] = tally.get(p, 0) + 1
    if not tally:
        return None
    return max(tally, key=lambda p: (tally[p], _patch_order(p)))


def patch_evidence(items) -> dict:
    """Summarize (build, epoch) pairs into what a staleness verdict needs,
    independent of what the current patch is, so a cached zone view stays
    valid when the patch changes: {by_patch: {patch: {n, last}},
    unstamped: {n, last}}. Unstamped = captured before build stamping or by
    an older watcher."""
    by_patch: dict[str, dict] = {}
    unstamped = {"n": 0, "last": None}
    for build, ts in items:
        p = patch_of(build)
        rec = by_patch.setdefault(p, {"n": 0, "last": None}) if p else unstamped
        rec["n"] += 1
        if ts is not None and (rec["last"] is None or ts > rec["last"]):
            rec["last"] = ts
    return {"by_patch": by_patch, "unstamped": unstamped}


def zone_patch_state(evidence: dict | None, ctx: dict | None) -> dict | None:
    """Is this zone's evidence from the org's current patch?

    `ctx` = {current, since}: `since` is when the org was first seen on the
    current patch, and is set ONLY when a change from an earlier patch was
    actually observed. It lets unstamped evidence be placed in time: live
    players can't stay on the old build after a patch, so anything captured
    after `since` was captured on it, and anything before it wasn't.

    Returns None when there's nothing to judge (no current patch known, or no
    evidence), else {state: current|stale|unknown, current, ...}. `unknown` =
    only unstamped evidence and no observed patch change to date it by; the
    UI stays quiet about it rather than flag data it can't place."""
    current = (ctx or {}).get("current")
    if not current or not evidence:
        return None
    by_patch = evidence.get("by_patch") or {}
    un = evidence.get("unstamped") or {}
    if not by_patch and not un.get("n"):
        return None
    since = (ctx or {}).get("since")
    if current in by_patch:
        return {"state": "current", "current": current,
                "n": by_patch[current]["n"]}
    if since is not None and un.get("last") is not None and un["last"] >= since:
        return {"state": "current", "current": current, "n": None,
                "inferred": True}
    if by_patch:
        last_patch = max(by_patch, key=lambda p: (by_patch[p]["last"] or 0.0,
                                                  _patch_order(p)))
        return {"state": "stale", "current": current, "last_patch": last_patch,
                "last": by_patch[last_patch]["last"]}
    if since is not None:
        return {"state": "stale", "current": current, "last_patch": None,
                "last": un.get("last")}
    return {"state": "unknown", "current": current}


def annotate_surface_lane_values(zones: list[dict], prices: dict,
                                 category: str = "harvestable") -> list[dict]:
    """Value + tier ONE non-ore lane across a pool of surface zones.

    The sibling of `annotate_surface_values`, and separate for the same reason
    that one is separate from `annotate_survey_values`: a `$$$` means "best in
    this pool", so the pool has to be things that compare. Harvestable gems
    out-price every ore by an order of magnitude, so tiering them together
    would mean `$$$` silently changed from "a rich field" to "has a gem in it".
    Two pools, two chips, two honest claims.

    Scores through `surface_value` unchanged — a lane fit is the same shape as
    the top-level rollup, so it needs no lane-aware scorer. `avg_band` is None
    off the ore lane, which lands on the neutral weight: a band is a mining
    scanner reading and says nothing about a plant.

    Wildlife is never passed here (see SURFACE_ZONE_VALUED_LANES).
    """
    if category not in SURFACE_ZONE_VALUED_LANES:
        raise ValueError(f"{category} carries no price, so it carries no value")
    idx, median = _ore_price_index(prices)
    vals: dict[str, dict] = {}
    for z in zones:
        lane = (z.get("lanes") or {}).get(category)
        if not lane:
            continue
        v = surface_value(lane, idx, median)
        if v is not None:
            vals[z["key"]] = v
    tiers = resource_value_tiers({k: v["score"] for k, v in vals.items()
                                  if v["score"]})
    out = []
    for z in zones:
        v = vals.get(z["key"])
        if v is None:
            out.append(z)
            continue
        t = tiers.get(z["key"])
        lanes = dict(z.get("lanes") or {})
        lanes[category] = {**lanes[category],
                           "value": ({**v, "tier": t["tier"]} if t else dict(v))}
        out.append({**z, "lanes": lanes})
    return out


def surface_stats_marks(nav: NavData, zones: list[dict]) -> tuple[list[dict], list[dict]]:
    """Adapt a system's surface-zone members into the mark-shaped dicts
    `derive_survey_stats` consumes. Returns (per_zone, unique).

    Two streams, because overlapping zones are a feature and double-counting is
    not (#37.1 section 2.2):

      * **per_zone** emits one row per (zone, observation) pair, which is what
        the per-zone rollups want — both cards legitimately count a node inside
        both circles.
      * **unique** emits one row per observation id, which is what org totals,
        member ranks and sessions want. Without it a member who happens to mine
        on overlapping ground outranks one who doesn't, for no work.

    `unique` rows deliberately carry `zone_id: None`. derive_survey_stats
    splits a session when the zone tag changes, and crossing an invisible
    circle is not the start of a new mining session — for surface evidence the
    30-minute gap is the whole story.
    """
    per_zone: list[dict] = []
    unique: dict[int, dict] = {}
    for z in zones:
        anchor = surface_zone_anchor(z)
        if anchor is None:
            continue
        body, _lat, _lon, _r = anchor
        system = z.get("system") or ""
        container = nav.resolve_container(system, body)
        body_radius_m = float(getattr(container, "body_radius", 0.0) or 0.0)
        for o in surface_zone_members(nav, z, body_radius_m):
            row = {
                "owner_handle": o.owner_handle,
                # Every resource observation IS a positive sighting: something
                # was seen. There is no negative evidence on the surface —
                # which is exactly why a zone's circle is declared, not fitted.
                "positive": True,
                "scan": o.data.get("band") is not None,
                "created": _obs_epoch(o.observed_at),
                "system": system,
                "body": body,
                "obs_id": o.id,
                "zone_id": z["id"],
            }
            per_zone.append(row)
            unique.setdefault(o.id, {**row, "zone_id": None})
    return per_zone, list(unique.values())


def derive_surface_survey_stats(nav: NavData, zones: list[dict]) -> dict:
    """Org surface-mining activity, in derive_survey_stats' shape.

    Kept SEPARATE from the belt totals rather than pooled into them (user's
    call): surveying a belt and mining a moon are different activities, and one
    "survey sessions" number that means both answers neither. Same shape so one
    renderer serves both; different block so the numbers stay honest.

    Counts are `sightings`, not `marks` — and a sighting is not a distinct
    rock. Nodes respawn, so working the same outcrop across five trips files
    five rows. That is the right answer for "how much evidence do we have" and
    a known bias for "how rich is this place"; nothing in the data can tell the
    two apart, so the card says so rather than guessing.

    **ORE ONLY, and deliberately so (user's call, 2026-09-20).** A named area
    rolls up three lanes (SURFACE_ZONE_LANES) and this counts one of them. That
    is not an oversight to be tidied up later: in the live game harvestables
    and fauna exist to satisfy CONTRACTS, not to be sold by the SCU, so their
    value to a member is knowing WHERE one is — which the zone card, the
    element finder and the map already give them. Rolling them into "how much
    has the org surveyed" would inflate a coverage number that exists to answer
    "how much of this system do we know pays", and a moon with forty logged
    Maroks and no ore does not pay.

    Revisit only if CIG gives either category a sale price: `build_resource_values`
    already prices `harvestable`, so the trigger is a real market for it, not a
    code change here. Until then `surface_stats_marks` stays on the ore lane and
    the two are read in the zone card instead.
    """
    per_zone, unique = surface_stats_marks(nav, zones)
    # Each half comes from the run that computes it correctly: per-zone tallies
    # from the paired stream, everything member-or-org-wide from the de-duped
    # one.
    paired = derive_survey_stats(per_zone)
    deduped = derive_survey_stats(unique)
    zone_counts = {r["handle"]: r["zones"] for r in paired["members"]}
    members = [{**{k: v for k, v in row.items() if k != "marks"},
                "sightings": row["marks"],
                "zones": zone_counts.get(row["handle"], 0)}
               for row in deduped["members"]]
    totals = {k: v for k, v in deduped["totals"].items() if k != "marks"}
    totals["sightings"] = deduped["totals"]["marks"]
    totals["zones"] = len(paired["zones"])
    return {"totals": totals, "members": members,
            "zones": {zid: {**z, "sightings": z.pop("marks")}
                      for zid, z in paired["zones"].items()}}


def _segment_at(pos, segments) -> dict | None:
    """The datamined Keeger segment whose envelope holds `pos`, as a locate
    annotation (key/kind/offset + radar geometry), or None."""
    for sg in segments or ():
        d = dist3(pos, sg["xyz"])
        if d <= sg["grid_radius_m"]:
            return {"key": sg["key"], "kind": sg["kind"], "center_off_m": d,
                    **_pocket_radar_fields(pos, sg)}
    return None


def keeger_locate(pos, pockets: list[dict],
                  segments: list[dict] | None = None) -> dict | None:
    """Classify a fix against the Keeger region + the org's surveyed pockets:
    inside a surveyed pocket, in the region between them, or None (not Keeger
    space — the caller falls back to its other verdicts). A fix inside a
    datamined segment (#36 phase 1) gets a `segment` annotation on WHICHEVER
    verdict applies — the org's surveyed pocket stays the primary identity
    (surveyed-by-players is the belt's theme; the arc is context), but with no
    org pocket there the segment's envelope feeds the radar."""
    r, z = math.hypot(pos[0], pos[1]), pos[2]
    seg = _segment_at(pos, segments)
    nearest, d = None, math.inf
    for pk in pockets or ():
        dd = dist3(pos, pk["xyz"])
        if dd < d:
            nearest, d = pk, dd
    if nearest is not None and d <= nearest["grid_radius_m"]:
        return {"status": "keeger_pocket", "r_m": r, "z_m": z,
                "pocket": {"key": nearest["key"], "marks": nearest["marks"],
                           "center_off_m": d, **_pocket_radar_fields(pos, nearest)},
                **({"segment": seg} if seg else {})}
    if not keeger_contains(pos):
        return None
    view = {"status": "keeger", "r_m": r, "z_m": z,
            "to_ring_m": abs(r - KEEGER_R_M)}
    if seg:
        view["segment"] = seg
    if nearest is not None:
        view["pocket"] = {"key": nearest["key"], "marks": nearest["marks"],
                          "center_off_m": d}
    return view
