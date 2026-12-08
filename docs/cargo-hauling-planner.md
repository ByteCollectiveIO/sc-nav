# Cargo-hauling route planner — design

**Status:** designed 2026-06-20; **v1 BUILT and shipped 2026-06-21** (build-order
steps 0–5 all live). This doc captures the original decisions plus what actually
shipped. The **only** unbuilt v1 piece is the quantum-fuel / drive-range overlay,
**blocked** on a reuse-permitted CIG drive-data source (erkul rejected — see
*Quantum fuel & refueling*). Everything else below marked ✅ is live; ⛔ is
blocked; deferred items are listed at the end.

**Shipped beyond the original design** (enhancements added after v1 landed):
- **Multi-pickup grouped deliveries** — one commodity total spread across several
  pickup locations with an unknown per-location split (see *Multi-pickup
  deliveries* below). Commit `3a6f801`.
- **Guild hauling leaderboard + guild cargo stats** — `derive_guild_leaderboard`
  / `derive_guild_cargo_stats`, `GET /api/cargo/leaderboard` + `/api/cargo/stats`,
  `#/cargo-leaderboard` + `#/cargo-stats` views. Commit `4cc73be`.
- **Clear-route button + emphasized "start new session"** — a one-click reset of
  the entry form (also fires after a completed run), keeping ship/usable SCU.
  Commit `a518a8b`.

A planner for **cargo-hauling contracts**: take the pickups/dropoffs a player has
accepted, compute an efficient visiting order under cargo capacity, then guide
the player through the run and learn from completed runs.

**Out of scope:** commodities *trading* (buy-low/sell-high). UEX already serves
that; we deliberately don't duplicate it.

---

## Why this fits the existing system

Most of the hard parts already exist in `server/nav_core.py`:

- **Realistic travel-cost model** — `resource_hotspots` (~`nav_core.py:1294-1309`)
  already computes SC-accurate travel: jump to the nearest QT marker, plus the
  "you must QT to the parent planet first, then the moon" two-hop rule via
  `parent_planet` + `nearest_planet`. This is exactly the planner's cost
  function; it just needs generalizing from "player → hotspot" into a reusable
  `travel_cost(nav, from, to)` between any two stops.
- **Geo primitives** — `entity_global_m`, `dist3`, `great_circle`,
  `nearest_qt_marker`; every POI already carries `nearest_qt` /
  `nearest_qt_dist_m`.
- **Guidance loop** — `compute_state` already resolves a session `destination_id`
  into distance / surface-distance / bearing / ETA / nearest QT marker, streamed
  over `/ws` from the watcher's `/showlocation` → `/api/position` feed. The
  planner reuses this verbatim for turn-by-turn.
- **Conventions** — stateless compute endpoints (`/api/resource_hotspots`) and a
  hash-routed SPA (`#/stats`) to mirror.

---

## Three layers

The feature splits cleanly into **Plan** (stateless), **Execute** (stateful,
per-user), and **Learn** (persisted history).

```
Plan      compute optimal stop order            stateless POST /api/route/plan
Execute   walk the route, confirm cargo,        per-user run persisted in DB,
          live onboard-SCU                        driven by the position pipeline
Learn     completed-run history → quick-picks    per-user append-only log
```

---

## Data model

```
package  = { id, commodity, scu, from_id, to_id, state }
           state: pending → onboard → delivered
           from_id / to_id are POI ids; from→to encodes pickup-before-dropoff
           precedence for free.

contract = { id, reward?, packages[] }
           one accepted mission = N packages. reward is optional now but captured
           so the future "which contracts to accept" selector needs no rework.

ship     = { name, usable_scu }
           usable_scu is a single scalar capacity (see below).

run      = { id, owner_id, ship, contracts[], stops[], status, started_at }
           the active/executing route; persisted per-user.
```

### Why "package" (from→to) rather than separate pickup/dropoff lists

- The `from → to` link **encodes precedence for free** — you can't enter a pickup
  without its matching dropoff, which is exactly what the solver needs.
- It reads straight off the in-game mission screen (each cargo line has an origin
  and a destination), so there's no mental reshaping during entry.
- Multi-pickup / multi-dropoff is just several packages; the planner **merges
  visits** to any shared location into one stop.

### Multi-pickup deliveries (shipped 2026-06-21, commit `3a6f801`)

The common case — a contract that states the SCU at each pickup — uses the plain
per-package model above. But some contracts give a commodity **total** spread over
several pickup locations **without** saying how much is at each (e.g. "deliver 3
SCU of Scrap to Port Tressler, collect from MIC-L5 *and* MIC-L4"). The per-pickup
SCU is unknown until you arrive, so it can't be entered.

For that case a package gains two optional fields:

```
package += { group?, group_scu? }
           group     = a shared id binding the pickup rows of one delivery
           group_scu = the delivery total (per-row scu is then unused/0)
```

Decisions (confirmed with the user):
- **Visit all** — the cargo is pre-distributed, so every listed pickup must be
  collected; each pickup precedes the single dropoff (rides on the existing
  `preds`).
- **Conservative capacity** — the full `group_scu` total is held onboard from the
  group's **first** pickup to its drop, counted **once**. Never under-plans
  capacity; the per-location split being unknown can't cause an over-capacity
  route. Implemented via `nav_core._stop_delta` threading a `seen_groups` set
  through `_bnb_order` / `_greedy_order` / `_min_capacity` and the output pass.
- **Totals dedupe** — `nav_core.packages_scu` counts a group's total once across
  stats / history / leaderboard; `Session.onboard_scu` counts it once while any
  pickup is aboard.
- **Run mode** — pickups check off per location; `PATCH /api/route/run` gained a
  `group` field so the single dropoff delivers the whole group at once.
- **UI** — a "+ add multi-pickup delivery" block (commodity + total + destination
  + a pickup list, no per-location SCU); plan/run/clone render the group as one
  unit. 6 tests in `MultiPickupGroupTests`.

---

## Ship capacity

- **Source:** the **uexcorp vehicles feed** (`https://api.uexcorp.uk/2.0/vehicles`,
  has `scu` per ship), fetched + cached as `ships.json` exactly like
  `commodities.json` today (`_fetch_json` → cache → load on startup → endpoint →
  re-fetch in `/api/refresh` + health counts; see
  `load_raw_commodity_names`/`COMMODITIES_URL` in `server/app.py` as the
  template). New `GET /api/ships`.
- **Stated vs. actual:** the stated cargo grid often differs from what a player
  can physically stuff (box tiling can leave you short; corridor-stuffing can
  exceed it). v1 models capacity as a **single "usable SCU" scalar**:
  - prefill the catalog's stated SCU,
  - let the user **override** it,
  - **remember it per ship** (per-user; see persistence).
- **Not in v1:** true 3D bin-packing of fixed-size cargo boxes (1/2/4/8/16/24/32
  SCU). The scalar `total SCU ≤ usable SCU` is the right abstraction; box-tiling
  awareness is a possible later refinement, not a v1 requirement.

### Commodity picker

Hauling commodities are **not** just raw ores, so the picker uses the **full**
`commodities.json` (all names), not the `is_raw==1` filter that the ore datalist
uses (`load_raw_commodity_names`).

---

## Plan layer — the solver

`POST /api/route/plan` → `{ packages[], usable_scu, start_id? }` →
ordered stops + per-leg detail.

1. **Build the stop set** — merge packages sharing a location into one stop; each
   stop carries its load list (pickups) and drop list (dropoffs).
2. **Cost matrix** — `travel_cost(nav, a, b)` for every stop pair, extracted from
   the `resource_hotspots` via-hop logic (nearest-QT-marker jump + planet→moon
   two-hop rule). `start_id` (current player position or first pickup) seeds it.
   - **Cross-system (v1, decided 2026-06-20):** the dataset already spans five
     systems (Stanton, Pyro, Nyx, Ellis, Sol) — `nav.systems`, and every entity
     carries `system`. But the current cost primitives are **intra-system only**:
     `nearest_qt_marker` is scoped to the target's system (returns nothing if no
     QT marker there). Two pieces are therefore required for v1:
     - **Jump-gate POIs** — add the inter-system gates (Stanton↔Pyro, etc.) as
       POIs flagged like QT markers, one endpoint per system.
     - **Inter-system routing in `travel_cost`** — when `a.system != b.system`,
       cost = `a → gate(A)` + gate traversal + `gate(B) → b`, recursing as a small
       graph over gates if the lane chains systems. Same via-hop primitives,
       just one level up: gates are the inter-system QT markers.
3. **Optimize** under two constraints:
   - **precedence** — a package's pickup stop precedes its dropoff stop;
   - **capacity** — onboard SCU never exceeds `usable_scu` at any point.
   - **≤ ~12 stops:** branch-and-bound with precedence + capacity pruning (Held-
     Karp DP is the alternative). Sub-millisecond at this scale.
   - **more:** nearest-neighbor seed + precedence-safe 2-opt / or-opt local
     search (reject any move that breaks precedence or capacity).
   - Pure stdlib — no solver dependency, matching the codebase ethos.
4. **Output per leg:** QT marker / gate to jump to, distance, bearing, "via parent
   planet" and "via jump gate" flags, leg ETA, and **running onboard SCU**. Plus a
   run-level summary:
   - **Feasibility** — **peak load** and **minimum capacity required**, so an
     over-capacity bundle is reported ("these three contracts can't co-load on
     your Freelancer — drop one or take two trips") instead of silently producing
     a bad route.
   - **Total run time** — Σ leg ETAs + a per-stop loading-dwell constant. This is
     the answer to the player's *"how much time do I have to play"* decision in the
     accept step, and the denominator for the deferred reward-per-hour selector
     (reward is already captured per contract). Cheap to surface now.
   - **Fuel/refuel advisory** — see *Quantum fuel & refueling* below.

---

## Quantum fuel & refueling — advisory, not a constraint

**Decided 2026-06-20: v1 treats fuel as an advisory overlay, not a solver
constraint.** The route is still optimized purely on travel cost; fuel is layered
on top so the player decides, matching how SC hauling actually works.

**Hard data reality (verified against the uexcorp feed 2026-06-20):** the uexcorp
catalog gives us **no usable range data**. `fuel_quantum` is `0` for every vehicle
(field exists but unpopulated), and the only real signal, `is_quantum_capable`
(0/1), is true for every haul ship — so it's near-useless. Effective QT range is
**loadout-dependent** (the equipped *quantum drive* + the hull's quantum-fuel
tank), which the uexcorp ship catalog can't know.

**But range is computable from CIG game facts (decided 2026-06-21).** It decomposes
into two facts plus one player choice:

```
max single-jump range ≈ hull_quantum_fuel_capacity / drive_fuel_per_distance
per-leg QT time        ≈ overhead + leg_distance / drive_driveSpeed
```

- `drive_driveSpeed`, `drive_fuel_per_distance` (`quantumFuelRequirement`), and the
  two-stage accel rates are **per quantum-drive** game facts.
- `hull_quantum_fuel_capacity` is a **per-hull** game fact.
- The only thing the catalog can't know — *which drive is equipped* — is a small
  **player choice** (a drive dropdown), not an unknowable.

Both fact tables come from **CIG game data** via an openly-licensed extract (e.g.
scunpacked-style game-file dumps) or whatever UEX exposes — the same kind of
offline-cached feed as `commodities.json`. We compute `maxDistance` and per-leg
time ourselves; no third-party calculator is shipped or called at runtime. The
overhead constant (spool-up + accel/decel + cooldown, ~28 s for the sampled drive)
and the cruise term were validated against a known calculator's output and confirm
the linear-in-distance model holds at Gm scale.

> **Licensing note (2026-06-21) — why we compute this ourselves.**
> [erkul.games](https://erkul.games) exposes a private API whose loadout blob
> already contains a computed `results.travelTime.maxDistance`, which would have
> auto-filled the range field from a pasted share link. **We deliberately do not
> use it.** erkul content is licensed **CC BY-NC-ND 4.0**
> (Attribution-NonCommercial-NoDerivatives): bundling/redistributing their compiled
> `qdrives` feed or building on their calculator *output* implicates **NoDerivatives**,
> and the org/multi-user direction makes the **NonCommercial** clause a future
> liability; their `server.erkul.games/*` endpoints are also an undocumented private
> API (ToS/load risk). The *underlying numbers* (drive speed, fuel-per-distance, hull
> fuel tank) are **CIG game facts, not erkul's to license**, so we source those facts
> from a reuse-permitted dataset (now the SC Wiki API, backlog #26) and do the math
> in-house. The early local reference copies of the erkul responses
> (`docs/qdrives.json`, `docs/loadout.json`) have been removed. This supersedes any
> earlier "paste your erkul link" idea.

- **Cumulative QT distance — always shown (free).** The cost matrix already
  computes per-leg QT distance, so the plan always displays per-leg and total QT
  distance. This is truthful with zero new data and is useful on its own.
- **Drive picker → computed per-ship range (decided 2026-06-21).** The player picks
  their ship (→ hull fuel tank) and their equipped quantum drive from a dropdown
  (→ drive speed + fuel-per-distance); the planner **computes** effective range and
  accurate per-leg time. This replaces the earlier "manual range number, no prefill"
  plan — it's still player-supplied (the drive choice) but now yields a real
  computed range and a real ETA instead of a hand-typed guess. The chosen drive is
  remembered per ship (per-user) alongside usable SCU; a manual range override stays
  available as a fallback. While no drive is chosen and no override is set, the
  planner shows distances but raises **no** warnings.
- **Flagging — only once a range is set.** With a range entered, flag any leg (or
  the run as a whole) whose cumulative QT distance exceeds it. No silent rerouting.
- **Opt-in refuel stops.** A *"consider refuel stops"* toggle (only meaningful once
  a range exists). When on, the planner inserts the nearest refuel-capable POI
  (stations / rest stops) as an advisory waypoint before a flagged leg; when off,
  it only warns. Refuel POIs are surfaced, never forced.
- **Interaction with jump gates** — cross-system lanes are the most likely to trip
  the range warning, so the fuel overlay and the gate routing are designed
  together: a gate leg reports its own QT distance into the same cumulative budget.

---

## Execute layer — running the route

Reuses the existing destination/guidance loop; adds a checklist and auto-advance.

- **Start run:** the active stop's POI becomes the session `destination_id`, so
  existing nav (distance / bearing / ETA / QT marker via `compute_state`) guides
  the player there with zero new nav code.
- **Arrival detection:** active-stop distance drops below a threshold — reuse the
  container `detection_radius()` for stations, a small surface-distance for
  surface POIs. Broadcast an `arrived` flag over `/ws`.
- **Confirm on arrival (decided — do NOT auto-complete):** arriving ≠ cargo
  transferred (loading is a manual freight-elevator action). On arrival, surface
  the stop's **package checklist**; the player confirms what actually
  loaded/dropped. Checking a pickup flips `pending→onboard` and **adds** its SCU
  to live onboard load; checking a dropoff flips `onboard→delivered` and **frees**
  it. Completion is **per-package within a stop** (freight elevator is per-box;
  you may not load everything in one pass).
- **Advance:** when a stop's packages are resolved, advance `destination_id` to
  the next stop. Live readout: "cargo aboard: 412 / 696 SCU".
- **Durability (decided):** the active run **persists per-user in the DB**, so a
  mid-haul server restart / reconnect resumes where you left off (this revises the
  earlier "session-only like `destination_id`" lean).

---

## Learn layer — history & faster entry

- Append each completed run to a **per-user append-only log** (same spirit as
  `observations`): packages, reward, ship used, route taken, timestamps.
- **Primary payoff (data-entry accelerator):** frequency-ranked **quick-picks +
  typeahead priors** — the user's most-hauled `from→to` lanes, commodities, and
  SCU amounts float to the top of the pickers. Plus a "clone previous contract"
  shortcut for back-to-back similar lanes.
- **Analytics:** feeds the existing `#/stats` page — aUEC/hour, best lanes.

### Why manual entry, and the one automation path left

`Game.log` **does not contain contract details** (verified 2026-06-20 — only
contract-broker *connection* info to the SC backend; manifest / locations /
commodities never hit the log). So the watcher **cannot** auto-ingest contracts.

Therefore data entry is **manual** for v1, made painless by the history priors
above. The **only** remaining automation candidate is **OCR of the in-game
contract-manager screen** (screenshot → parse manifest) — brittle across UI
patches and a project in its own right, so it's a clearly-deferred future spike,
not v1.

### Run clock → measured run time → calibrated estimates (2026-12)

**Problem (tester report, 2026-12):** the planned run time is about **half** the
real time on multi-stop runs. The model is nominal: per jump 30 s + distance at
179,000 km/s (+300 s a gate), plus a flat `STOP_DWELL_S` = 120 s a stop. It has
no landing/ATC/hangar/elevator time, no armistice exit, no atmospheric
descent/ascent for surface stops, no QT acceleration (short hops are much
slower than cruise speed implies), and loading alone measured
~85 s + 0.33 s/SCU (auto-load; docs/trade-transaction-capture.md §6). Worse, every
completed run FROZE that estimate as its time, so history TIME, aUEC/hour, the
hauling leaderboard and record pings all ran ~2× optimistic.

**Built (capture + honest stats):**
- **Run clock** in run mode: ▶ Start clock (as you undock), ⏸ Pause / ▶ Resume,
  stopped by the last delivery. `run.clock.segments`; PATCH
  `/api/route/run {clock: start|pause}`.
- **Per-stop stamps:** `stops[k].arrived_at` (first fix inside the arrival
  radius; needs the watcher) and `stops[k].done_at` (cursor passed). Together
  they split a run into flight vs time at a stop.
- A timed run stores `actual_time_s`; `nav_core.run_time_s` makes it THE run
  time in every stat. Untimed runs keep the estimate. A clock that ran under
  max(2 min, ¼ of the estimate) doesn't count (`run_clock_counts`): that's a
  clock started late, and it would otherwise post a bogus aUEC/hour record.
- History shows each timed run's real vs planned time, and the median
  clocked ÷ estimated ratio over timed runs (`run_time_ratio`).

**Next, once ~10–20 timed runs exist (user call: no stopgap constant before
data):** fit from the stamps, medians throughout (AFK pilots are in the sample):
1. time at a stop = `done_at − arrived_at`, by stop kind (station / surface
   outpost / city; `nav_core` stop kinds from #34) and SCU moved;
2. flight time = `arrived_at(k) − done_at(k−1)` against the leg's distance,
   `via_planet` and gate flags → an effective speed + per-jump overhead;
3. replace the nominal constants for DISPLAY in the cargo planner, labelled
   "calibrated from N timed runs". The cargo solver orders by distance, so this
   never re-orders a route. The TRADE solver ranks by per-hour, and its rule
   ("don't wire unmeasured dwell into ranking") stands until the fit is
   reviewed against real data.

---

## Persistence (DB)

Per-user data keys on the Discord member id (`user["id"]`, i.e. `discord_id` — the
identity used throughout `server/db.py`, e.g. the `handles.discord_id` and
`watcher_tokens.discord_id` columns). New tables (follow the existing
`CREATE TABLE IF NOT EXISTS` + `_ensure_column` migration pattern in
`server/db.py`):

- **`user_ships`** — `(discord_id, name, usable_scu, last_used)`; remembers each
  ship's learned usable SCU per user. (Alternatively fold a single "current ship"
  onto the user profile, but a small fleet table matches "remember per ship".)
- **`runs`** — `(id, discord_id, status, ship, started_at, completed_at, data)`
  where `data` is the JSON contracts/packages/stops/state blob (mirrors how
  `observations`/`custom_pois` store a JSON payload). Active run = the row with
  `status='active'`; completed runs become the history log.

`/api/me` currently returns session-derived fields only; extend it (or add a
sibling endpoint) to carry the user's saved ship + usable SCU.

---

## Endpoints (new)

- `GET  /api/ships` — uexcorp vehicles catalog (name + stated SCU).
- `POST /api/route/plan` — stateless optimize (above).
- `POST /api/route/run` — start/persist an active run (sets `destination_id`).
- `PATCH /api/route/run` — check off package(s) at a stop; advance.
- `DELETE /api/route/run` — abandon the active run.
- `GET  /api/route/history` — completed runs + derived quick-picks/priors.
- Ship prefs ride on `/api/me` (GET) + `/api/me`-style PUT.

---

## UI integration — the app shell

The planner is the **second app** in what has been a single-app SPA, so it forces
a question the navigator never had to answer: *what is "home"?* Today the SPA
lands authed users straight on the navigator — `main-view` is the implicit home
("everything that isn't a sub-view"), and `#/settings` / `#/setup` /
`#/leaderboard` / `#/stats` are sibling views toggled by `applyView()`
(`server/static/index.html` ~l.1951). Anonymous deep-links already bounce behind
the login gate.

To host more than one app, insert an **app launcher** between the Discord gate and
the apps:

```
Discord login-gate (anonymous overlay — unchanged)
        ↓  authed, empty hash
#/            → App Launcher  (new home; also the future-expansion landing page)
#/nav         → Resource Navigator  (was the implicit main-view)
#/route       → Cargo Planner
#/stats #/leaderboard #/setup #/settings → as today
```

This is a **re-parenting, not a router rewrite**: promote `main-view` to a named
`#/nav` view, make empty-hash render the launcher, and add the launcher + `#/route`
as two more branches in `applyView()` — same pattern as the existing sub-views.
The map being hidden-by-default is already safe (`drawMap` bails on a 0-dim canvas
and redraws on return), so demoting it from always-present costs nothing.

Note this launcher is a **post-auth** surface, distinct from the existing
**pre-auth** login splash (which shows the org logo beside the built-in one);
don't conflate them.

### Decisions baked in

- **Launcher is home, but skippable.** Empty hash renders the launcher; deep
  links stay live so a user can bookmark `#/nav` or `#/route` and never see it.
  **No** silent auto-redirect to a "last app" — that turns the launcher into a
  flicker and kills its discovery value. A "remember last app" jump can come
  later as an *explicit* affordance, not a redirect.
- **Stats/Leaderboard become app-scoped, not global chrome.** The planner has its
  own analytics (aUEC/hour, best lanes — see Learn layer), so `#/stats` forks per
  app. Settings/Setup stay global (account + org). Don't bake "Stats is global"
  any deeper; let each app own its stats content.
- **"Back" = home.** Today ⚙ toggles Navigation↔Settings and doubles as back. With
  a launcher, make the org-logo / title in the top-left always link to `#/` (home
  = launcher) and let ⚙ stay purely Settings. This is the one real chrome
  refactor the shell needs.

### Sequencing

Build the shell **before** the planner UI (it's step 0 below), so `#/route` drops
into a home that already exists rather than retrofitting a launcher around a
shipped planner and touching both at once.

---

## Client (`#/route` SPA view)

- **Ship picker** — typeahead from `/api/ships` → prefill stated SCU → override →
  remembered.
- **Contract entry** — package rows (commodity typeahead from full
  `commodities.json`, SCU, from/to via existing POI search biased to cargo-capable
  types: Distribution Center, Orbital Station, Landing Zone, RestStop, major
  Outposts — plus ~15 hauling-hub quick-picks and history-ranked recents).
  Optional reward field. "Clone previous contract" shortcut.
- **Plan output** — ordered stop list with per-leg nav detail + feasibility
  summary (peak load / min capacity / infeasible flag).
- **Run mode** — current/next stop, the per-package arrival checklist, live
  onboard-SCU readout. Reuses the existing destination/guidance UI.

Built CSS-only / hand-rolled to match the existing SPA (`server/static/index.html`).

---

## Build order (bottom-up)

0. **App shell** — app launcher at `#/`, navigator re-parented to `#/nav`, launcher
   + `#/route` branches in `applyView()`, top-left logo/title → home (see *UI
   integration* above). Land this first so the planner slots into a real shell.
1. Ship feed — `GET /api/ships` + `user_ships` persistence + `/api/me` carry.
   Add a **quantum-drive catalog** (drive speed + fuel-per-distance, from CIG game
   data, offline-cached like `commodities.json`) and a hull→quantum-fuel-capacity
   fact, so the planner **computes** effective range from a per-ship drive choice
   (remembered per user). Manual range override kept as a fallback. Do **not** use
   erkul (CC BY-NC-ND / private API — see *Quantum fuel & refueling*).
   - ✅ **Ships feed SHIPPED 2026-06-21.** `load_ships()` + `GET /api/ships`
     (cargo-capable spaceships, name + stated SCU, from the uexcorp vehicles feed,
     cached `poi/ships.json` — full rows kept for the deferred drive work), wired
     into `/api/refresh` + `/api/health`.
   - ✅ **Ship-pref persistence SHIPPED 2026-06-21.** `user_ships` table
     `(discord_id, name, usable_scu, last_used)` in `server/db.py`
     (`list/upsert/delete_user_ship`); `GET /api/me` carries the saved fleet;
     `PUT /api/me/ship` (upsert + stamp last_used) and `DELETE /api/me/ship`.
   - ⛔ **Quantum-drive catalog + computed range: NOT built** — blocked on the
     CIG drive-data sourcing decision (erkul rejected; need a reuse-permitted
     extract). The fuel/refuel advisory waits on this.
2. ✅ **SHIPPED 2026-06-21.** `travel_cost(nav, src, dst)` extracted into
   `server/nav_core.py` + cross-system jump-gate routing + `plan_route` solver +
   `POST /api/route/plan` (`server/app.py`). 12 tests in `test_nav_core.py`
   (precedence / capacity / merging / via-hop / cross-system lane). Notes:
   - **Gate model:** functioning network is the **Stanton — Pyro — Nyx chain**
     (`GATE_LINKS`; Stanton↔Nyx routes via Pyro). The Terra/Magnus jump points in
     the dataset are **not** functioning gates and are excluded. `GATE_ENDPOINTS`
     only has clean Stanton-side (id 480) + Nyx-side (id 642) POIs; the **Pyro
     side has no gate POI in the data**, so Pyro-side legs degrade to an
     approach-only cost and the leg is flagged `partial: True`. `GATE_TRAVERSAL_M`
     is a tunable per-tunnel constant.
   - **`_intra_leg` refinement:** a directly-QT-able destination (a flagged QT
     marker, OR any space POI such as a station / jump point) aims at its own
     position; only a *non-marker surface POI* gets the nearest-marker
     substitution. This fixed the gate (a space POI) collapsing its source-side
     hop onto an unrelated nearby planet marker.
   - **Per-leg ETA + total run time** use **nominal** constants
     (`QT_CRUISE_SPEED_MS`, `QT_LEG_OVERHEAD_S`, `STOP_DWELL_S`) — distance is
     exact; time becomes drive-accurate once the step-1 drive catalog lands.
   - **Fuel/refuel advisory: NOT yet built** (needs the drive catalog). Plan
     output already carries per-leg + cumulative QT distance, so the overlay is a
     later add.
   - **Live-position start seed: ✅ SHIPPED 2026-06-21** (in step 4, below) — the
     "📍 my current location" `start_here` path seeds from `sess.pos` via
     `nav_core.position_start`. `start_id` (a chosen POI) and a free start remain.
3. ✅ **Run persistence + arrival detection SHIPPED 2026-06-21.** `runs` table
   `(id, discord_id, status, ship, started_at, completed_at, data)` in `db.py`
   (`get_active_run` / `start_run` / `update_run` / `complete_run` / `abandon_run`
   / `list_run_history`); the JSON `data` blob holds ordered stops + per-package
   state (`pending → onboard → delivered`) + the active-stop cursor. The active
   run lives on `Session.run` and is **reloaded in `hub.get` on session create**,
   so it resumes across restart / reconnect. Arrival = the live guidance distance
   to the active stop under `ARRIVAL_SURFACE_M` (5 km) / `ARRIVAL_SPACE_M` (50 km);
   `Session.run_view()` rides on `nav_state["run"]` (broadcast over `/ws`) and
   carries the `arrived` flag + live onboard SCU. Generous thresholds are safe —
   arrival only surfaces the checklist, never auto-completes.
4. ✅ **`#/route` entry → plan UI SHIPPED 2026-06-21** (`server/static/index.html`).
   Launcher card enabled (`#/route`), view wired into `applyView()`. Ship picker
   (datalist from `/api/ships`, prefills stated SCU or the member's saved
   override, "remember" → `PUT /api/me/ship`); package rows (free-text commodity
   + SCU + two type-to-search POI pickers resolving to ids via `/api/pois`);
   `POST /api/route/plan` → rendered summary (stops / packages / peak vs usable
   SCU / QT distance / est. time, infeasible → min-capacity message) + ordered
   stop list (per-leg QT marker / distance / ETA / via-planet / cross-system gate
   badge, running onboard SCU). CSS-only, matches the SPA.
   - ✅ **Run mode (execute) SHIPPED 2026-06-21.** "Start this run" on the plan →
     `POST /api/route/run` (re-solves server-side, 409 if infeasible). Run panel
     (`#route-run`): ship + onboard/usable SCU bar, ordered stops with the active
     one highlighted, the active stop's per-package **checklist** (load toggles
     pending↔onboard, drop toggles onboard↔delivered → `PATCH /api/route/run`),
     "skip to next stop" (force-advance), "abandon" (`DELETE`). Auto-advances past
     fully-resolved stops; finishing the last stop completes the run. Driven by
     both the HTTP responses *and* live `/ws` state (a `runSig` guard skips no-op
     redraws so the checklist doesn't thrash). Resumes via `GET /api/route/run` on
     entering `#/route`. Endpoints + lifecycle + arrival + resume verified
     end-to-end over HTTP (forged session + simulated positions).
   - ✅ **Start-from location SHIPPED 2026-06-21.** A "START FROM" control: a POI
     picker (`start_id`) **or** "📍 my current location" (`start_here` → the
     server seeds from the caller's live `sess.pos` via `nav_core.position_start`,
     a synthetic space-POI whose system is `system_at(pos)`). Live position wins
     over a chosen POI; absent both, the run still begins free at the first stop.
     `plan_route` gained a `start_pos` param; plan output carries `summary.start`
     for display. Both `/plan` and `/run` honor it (400 if `start_here` without a
     live fix). Verified end-to-end over HTTP.
   - ✅ **Container-station locations SHIPPED 2026-06-21.** Lagrange stations
     (Wide Forest etc.), jump points, and naval/refinery/asteroid bases live only
     in the **container** catalog, not the POI catalog, yet are the bulk of cargo
     pickup/dropoff points. `nav_core.synth_container_pois` (run inside
     `parse_data`, so every load/refresh path) adds the cargo-relevant station
     container types as directly-QT-able space POIs (reserved id range
     `CONTAINER_POI_START` = 3M+, crc32 of internal name → stable across
     restarts), skipping any whose name already exists as a POI. Lagrange stations
     fold their L-code into the name ("Wide Forest Station (ARC-L1)") so players
     can search "ARC-L1". They flow through `/api/pois` (searchable in both apps)
     and route like any space POI. **Side benefit:** these 28–29 stations are
     present even when the starmap POI catalog is OFF.
   - ✅ **Multi-pickup delivery entry SHIPPED 2026-06-21** — see *Multi-pickup
     deliveries* under Data model.
   - ✅ **Clear-route button SHIPPED 2026-06-21** (commit `a518a8b`). `clearRoute()`
     wipes all cargo lines (one fresh row), payouts, start location, and plan
     output for a fresh start, keeping ship + usable SCU; it also runs on "Plan
     another route" after a completed run, so finished routes no longer leave
     their entries behind. The "↻ start new session" button got accent emphasis.
   - **Dependency:** the from/to pickers search `/api/pois`. The planet-orbital
     stations + surface POIs still need the starmap catalog enabled (default OFF)
     or custom POIs; the container-stations above are always available.
5. History log + frequency-ranked quick-picks/priors + `#/stats` hooks.
   - ✅ **History + quick-picks SHIPPED 2026-06-21.** `GET /api/route/history`
     returns the member's completed runs (freshest first, each summarized with
     resolved POI names + the full package list for cloning) plus
     `nav_core.derive_quick_picks` output: frequency-ranked **lanes** (from→to,
     names resolved, unresolvable POIs dropped), **commodities** (each carrying
     the SCU amount most often booked), and **ships**. `nav_core.run_packages`
     normalizes the stored blob shape. The `#/route` view gained a **RECENT
     HAULS** panel above PACKAGES: frequent-lane chips (click → prefilled package
     row), a last-runs list with a **clone** button (refills the whole form +
     ship), and the member's top commodities floated to the head of the commodity
     datalist (`data-prior`-tagged so repeat visits don't accumulate dupes). The
     history reloads on run completion. 5 tests in `test_nav_core.py`
     (`QuickPicksTests`); endpoint verified end-to-end via TestClient.
   - ✅ **Reward capture + hauling analytics SHIPPED 2026-06-21.** Reward is
     **per-contract**, keyed by the package `contract` grouping label, with the
     ungrouped packages folding into a `""` bucket; the **run total payout is the
     sum** (decided with the user — matches how SC missions pay, one reward per
     mission, and reuses the existing grouping). `RoutePlanIn.rewards:
     dict[str,float]` (validated by `_clean_rewards`: ≤`_MAX_PACKAGES` entries,
     label ≤`_CONTRACT_MAX`, amount 0..`_MAX_REWARD`=1e12, blanks dropped). It's
     **display-only/advisory — never affects routing**; `_apply_reward_summary`
     layers `total_reward` + `auec_per_hour` (= reward ÷ run time) onto the plan
     summary. `/run` freezes `rewards`/`total_reward`/`total_time_s`/
     `total_distance_m` into the run blob so completed runs need no re-solve.
     `nav_core.run_total_reward` + `derive_run_stats` (totals + overall aUEC/hr);
     history endpoint returns a `stats` block and per-run `reward`/`auec_per_hour`
     /`rewards`. **UI:** a CONTRACT PAYOUTS section (`#route-rewards`) auto-derived
     from the contract labels in use (+ "(no contract)" bucket), amounts kept in
     `rewardByLabel` across re-renders; PAYOUT + aUEC/HR metrics on the plan
     summary; a HAULING STATS strip + per-run 💰 payout in RECENT HAULS; clone
     restores a run's per-contract payouts. 6 tests (`RunStatsTests`); full
     plan→run→complete→history flow verified end-to-end via TestClient.
     **Analytics live in `#/route`, not the org-wide `#/stats`** (which is
     resource/dataset-scoped) — consistent with the doc's "each app owns its stats
     content". Folding them into a future app-scoped `#/stats` fork is optional.
     **Deferred within this:** reward isn't attributed per-lane (a contract spans
     lanes), so "best lane" stays frequency-ranked; "best contract" by aUEC/hr is
     not isolatable (contracts share a route) — per-run aUEC/hr is the granular
     view shipped.
   - ✅ **Session vs. recent stat scoping SHIPPED 2026-06-21.** A player-controlled
     **session marker** (one per-user ISO timestamp in the `meta` table under
     `cargo_session_start:{discord_id}`, via `db.get/set_cargo_session_start`) lets
     a player track *this play session* instead of only the rolling window. The
     history endpoint returns **two** `derive_run_stats` blocks — `stats` over the
     recent 50-run window and `session_stats` over runs with
     `completed_at >= session_start` (ISO-UTC strings compare lexicographically) —
     plus `session_start`. `POST /api/route/session/reset` stamps "now" (the
     reset = start-new-session action; **non-destructive** — runs + quick-picks
     untouched). UI: a **Session ⇄ Recent** seg toggle in the RECENT HAULS header
     (re-renders from the already-loaded payload, no refetch; default Session) and
     a "↻ start new session" button under the cards with a "since <time>" note.
     Only the stat boxes are scoped; LAST RUNS + FREQUENT LANES always use the
     full window. Verified end-to-end (reset partitions session vs recent).
   - ✅ **Guild hauling leaderboard + guild cargo stats SHIPPED** (commit
     `4cc73be`). `nav_core.derive_guild_leaderboard` groups completed runs by
     `discord_id` and runs `derive_run_stats` per member (top-earner + aUEC/hr
     boards); `derive_guild_cargo_stats` adds guild-wide totals, hauler count, and
     top commodities / lanes / ships. `GET /api/cargo/leaderboard` +
     `GET /api/cargo/stats` (both with a `range` window); `#/cargo-leaderboard` +
     `#/cargo-stats` SPA views. This is the app-scoped analytics surface the doc
     anticipated ("each app owns its stats content").

**In v1 (decided 2026-06-20):** cross-system jump-gate routing; total-run-time
estimate; quantum-fuel range + opt-in refuel advisory (range **computed** from a
CIG-sourced drive catalog + per-ship drive choice, decided 2026-06-21 — not erkul).

**Deferred:** contract *selection* ("which to accept" — reward + run-time now
captured, so reward-per-hour is a thin later add), box-size/bin-packing, OCR
contract ingestion, anything trading-related.
