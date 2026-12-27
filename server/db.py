"""SQLite persistence for SC Nav's user-contributed data (Phase 2).

The upstream dataset (containers/poi) and the commodity/biome/fauna reference
lists stay as files — those are caches/seeds. What moves here is the mutable,
collaborative data that used to live in per-file JSON with whole-file rewrites
and in-memory id counters:

  * custom_pois      — user-created POIs (ids >= CUSTOM_ID_START)
  * observations     — resource + wildlife sightings (ids >= OBSERVATION_ID_START)
  * handles          — handle -> stable player_id registry
  * watcher_tokens   — hashed per-user watcher tokens

Row shapes mirror nav_core.custom_poi_to_dict / observation_to_dict so the
existing merge/parse code in nav_core is reused verbatim — nav_core never sees
the database. WAL mode + SQLite's single-writer locking give safe concurrent
reads with serialized writes; a process-level lock makes the shared connection
thread-safe for the occasional asyncio.to_thread caller.
"""

import json
import logging
import math
import sqlite3
import threading

log = logging.getLogger("sc-nav.db")

# Reserved id ranges so customs never collide with upstream item_ids (~1-2000)
# and observations never collide with custom POIs.
CUSTOM_ID_START = 1_000_000
OBSERVATION_ID_START = 2_000_000

_conn: sqlite3.Connection | None = None
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS custom_pois (
    id INTEGER PRIMARY KEY,
    name TEXT, system TEXT, container TEXT, type TEXT,
    local_km TEXT, global_m TEXT,
    latitude REAL, longitude REAL, height_m REAL,
    qt_marker INTEGER DEFAULT 0,
    owner_id INTEGER, owner_handle TEXT,
    note TEXT,
    private INTEGER DEFAULT 0     -- owner-only POI; hidden from the rest of the org
);

-- Admin quality-control overrides for imported (starmap/wiki) POIs. Keyed by the
-- STABLE natural key (system + wiki_name_key tokens), NOT the numeric id: starmap
-- item_ids shift per game patch and wiki dedup keeps the incumbent id, so ids don't
-- survive a re-import but the name-key does. Re-applied on every _rebuild_nav so an
-- admin's fix (flag a bogus POI bad, or force a QT-marker on/off) outlives imports.
CREATE TABLE IF NOT EXISTS poi_overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,     -- "<system_lower>::<tok>|<tok>|..." (nav_core.poi_override_key)
    system TEXT, name TEXT,       -- last-seen values, advisory only (display/search)
    name_key TEXT,               -- "|".join(wiki_name_key(name))
    bad INTEGER NOT NULL DEFAULT 0,   -- 1 = excluded from routing + search + destination
    qt_override INTEGER,         -- NULL = no override, 0 = force qt off, 1 = force qt on
    admin_id INTEGER, admin_handle TEXT,
    note TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL,
    system TEXT, container TEXT,
    local_km TEXT, global_m TEXT,
    latitude REAL, longitude REAL, height_m REAL,
    biome TEXT, note TEXT,
    owner_id INTEGER, owner_handle TEXT,
    observed_at TEXT,
    shard_id TEXT,           -- SC shard the sighting was made on (Game.log)
    data TEXT
);
CREATE INDEX IF NOT EXISTS observations_category ON observations(category);

-- Personal navigation bookmarks: one row = "this member pinned this observation."
-- Pins are private (only the pinning member sees them) and keep a node reachable
-- in the NEARBY list no matter how far it ranks by distance. Keyed by the member's
-- Discord id (matches members.discord_id) + the observation id.
CREATE TABLE IF NOT EXISTS observation_pins (
    member_id TEXT NOT NULL,
    obs_id    INTEGER NOT NULL,
    created   TEXT,
    PRIMARY KEY (member_id, obs_id)
);
CREATE INDEX IF NOT EXISTS observation_pins_member ON observation_pins(member_id);

-- NB: the UNIQUE index on handle_key is created in init() *after*
-- _migrate_handle_case has collapsed pre-fold duplicates — it can't live here,
-- because on an upgrading DB this script runs before that migration.
CREATE TABLE IF NOT EXISTS handles (
    player_id INTEGER PRIMARY KEY,
    handle TEXT UNIQUE,      -- display casing, as last reported by the owner
    handle_key TEXT,         -- case-folded identity (see _migrate_handle_case)
    first_seen TEXT, last_seen TEXT,
    discord_id TEXT          -- owning member; bound when a watcher posts the handle
);

-- Persistent member directory: the Discord identity captured at login (id +
-- display name + org nickname), the member's chosen primary in-game handle (for
-- display across the apps), and their directory opt-out. Previously this lived
-- only in the session cookie and was guessed at by _resolve_member_name; this
-- table makes display names durable and gives every surface one handle to show.
-- The Discord<->handle link itself lives in `handles` (bound by the watcher);
-- this table just persists the Discord-side names and the display preference.
CREATE TABLE IF NOT EXISTS members (
    discord_id     TEXT PRIMARY KEY,
    username       TEXT,              -- discord username
    display_name   TEXT,              -- discord global_name
    guild_nick     TEXT,              -- per-org nickname (member.nick)
    primary_handle TEXT,              -- chosen in-game handle for display
    directory_opt_out INTEGER NOT NULL DEFAULT 0,
    first_login TEXT, last_login TEXT
);

CREATE TABLE IF NOT EXISTS watcher_tokens (
    id TEXT PRIMARY KEY,
    hash TEXT UNIQUE,
    discord_id TEXT, display_name TEXT, label TEXT,
    created TEXT, last_used TEXT
);

-- A member's subscribed-calendar feed (/cal/<token>.ics). One per member: the
-- URL itself is the credential (calendar apps can't sign in), so only its hash
-- is stored and "new link" replaces the row. scope = mine | all.
CREATE TABLE IF NOT EXISTS calendar_feeds (
    discord_id TEXT PRIMARY KEY,
    hash TEXT UNIQUE NOT NULL,
    scope TEXT NOT NULL DEFAULT 'mine',
    created TEXT, last_used TEXT
);

-- Per-member cargo-planner ship prefs: the usable-SCU a member has learned for
-- each ship (stated catalog SCU minus what they can't physically stuff). Keyed
-- on the Discord member id; one row per (member, ship).
CREATE TABLE IF NOT EXISTS user_ships (
    discord_id TEXT NOT NULL,
    name TEXT NOT NULL,
    usable_scu REAL,
    last_used TEXT,
    PRIMARY KEY (discord_id, name)
);

-- Cargo-planner runs: one active route a member is executing, plus their
-- completed-run history. `data` is the JSON run blob (ordered stops, package
-- states, the active-stop cursor); ship/started_at/completed_at are denormalized
-- for history queries. At most one row per member has status='active'.
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    discord_id TEXT NOT NULL,
    status TEXT NOT NULL,          -- active | completed | abandoned
    ship TEXT,
    started_at TEXT,
    completed_at TEXT,
    data TEXT
);
CREATE INDEX IF NOT EXISTS runs_owner_status ON runs(discord_id, status);

-- Trade Route Planner run mode (#21, step 5). Same shape as `runs`, kept a
-- separate table because a trade run's blob differs from a cargo run's: it's an
-- ordered list of buy->sell *legs* (each with a per-leg buy/sell phase), not
-- packages/precedence. `data` is the JSON blob (legs + per-leg state + active
-- cursor + running profit); at most one active trade run per member.
CREATE TABLE IF NOT EXISTS trade_runs (
    id INTEGER PRIMARY KEY,
    discord_id TEXT NOT NULL,
    status TEXT NOT NULL,          -- active | completed | abandoned
    ship TEXT,
    started_at TEXT,
    completed_at TEXT,
    data TEXT
);
CREATE INDEX IF NOT EXISTS trade_runs_owner_status ON trade_runs(discord_id, status);

-- Event planner: guild-organized in-game events (raids, ops, survey/exploration
-- expeditions, meetups). `organizer_id` is the creating member; `roles` is the
-- JSON target roster [{role, needed}]; `start_at` is UTC ISO8601 (rendered local
-- in the client). `category` is a JSON list of flavors (an event can be both PvP
-- and PvE). `location` is the rally point (where the org forms up); the optional
-- `event_location` is where the activity actually happens. Cancelling sets status
-- rather than deleting, so a mistaken cancel is recoverable and the roster history
-- survives.
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    organizer_id TEXT NOT NULL,         -- Discord member id of the creator
    title TEXT, description TEXT,
    type TEXT, category TEXT,           -- type & category: JSON lists (1+ each)
    start_at TEXT,                      -- event start, UTC ISO8601
    signup_deadline TEXT,               -- optional UTC ISO8601; after it, signups lock
    duration_min INTEGER,
    location TEXT,                       -- rally point
    event_location TEXT,                 -- where the activity happens (optional)
    min_players INTEGER, max_players INTEGER,   -- max NULL = unlimited
    roles TEXT,                         -- JSON target roster: [{role, needed}]
    status TEXT NOT NULL DEFAULT 'scheduled',   -- scheduled | cancelled | completed
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS events_start ON events(start_at);

-- One signup per (event, member) — joining again upserts the role list. `roles`
-- is a JSON list of role names the member will fill (a medic who'll also escort
-- claims both). Withdrawn rows are kept (status flips) so a re-join is cheap.
CREATE TABLE IF NOT EXISTS event_signups (
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL,
    discord_id TEXT NOT NULL,
    roles TEXT,                         -- JSON list of role names
    status TEXT NOT NULL DEFAULT 'going',   -- going | maybe | withdrawn
    note TEXT,
    created_at TEXT,
    UNIQUE(event_id, discord_id)
);
CREATE INDEX IF NOT EXISTS event_signups_event ON event_signups(event_id);

-- Org inventory & goals + marketplace: a shared item catalog of anything not in
-- the uexcorp commodity/vehicle feeds (components, FPS gear, …). Feed items are
-- synthesized in catalog.py from the cached feeds and aren't stored here; only
-- the hand-entered customs live in this table (catalog id `custom:<id>`).
CREATE TABLE IF NOT EXISTS catalog_items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- commodity | ship | component | gear
    unit TEXT,                          -- SCU | each | …
    creator_id TEXT,                    -- Discord member who added it
    created_at TEXT
);

-- Per-member inventory ledger. SC has no shared org storage, so a holding is an
-- *attributed pledge*, never a pooled vault — every row is owned by a member.
-- A row earmarked to a goal (`goal_id` set) IS that member's contribution toward
-- it; `goal_id NULL` is a general (allocatable) holding. `item_name`/`unit` are
-- denormalized off the catalog at write time (like events.roles stores names) so
-- a later feed change can't strand a row. One row per (owner, item, location,
-- goal, quality) — logging more of a lot ADDS to it (the form is "I picked up
-- 4 more"); the inline editor SETS the absolute amount.
CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY,
    owner_id TEXT NOT NULL,             -- Discord member id
    item_id TEXT NOT NULL,             -- catalog id (commodity:/ship:/custom:)
    item_name TEXT, unit TEXT,
    qty REAL NOT NULL DEFAULT 0,
    location TEXT,                      -- free text (e.g. "Area18 hangar")
    note TEXT,
    goal_id INTEGER,                   -- earmarked goal, or NULL = general pool
    updated_at TEXT,
    quality INTEGER,                    -- #151: SC lot quality 0–1000; NULL = unrated
    location_poi_id INTEGER             -- #48: POI the location was picked from; NULL = free text only
);
CREATE INDEX IF NOT EXISTS inventory_owner ON inventory(owner_id);
CREATE INDEX IF NOT EXISTS inventory_goal ON inventory(goal_id);
CREATE INDEX IF NOT EXISTS inventory_item ON inventory(item_id);

-- Org procurement goals: a target with a deadline + priority and a JSON list of
-- line items [{item_id, item_name, unit, qty_needed}] (same JSON-blob pattern as
-- events.roles). Contributions are inventory rows pointed at the goal, so fill is
-- derived (derive_goal_progress), never stored. `priority` 1–10, 1 = highest.
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY,
    creator_id TEXT NOT NULL,           -- Discord member id of the creator
    title TEXT, description TEXT,
    priority INTEGER NOT NULL DEFAULT 5,
    deadline TEXT,                      -- optional UTC ISO8601; rendered local
    status TEXT NOT NULL DEFAULT 'active',   -- active | met | archived
    line_items TEXT,                    -- JSON: [{item_id, item_name, unit, qty_needed}]
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS goals_status ON goals(status);

-- Goal contributions are *allocations drawn from a parent holding*, not duplicate
-- inventory rows. Committing 30 of a 50-unit holding records one allocation here
-- (qty 30) and leaves the holding's `available = qty - SUM(allocations)` at 20, so
-- a contribution is never double-counted in the org rollup. One allocation per
-- (holding, goal); deleting either the holding or the goal removes it.
-- A holding may be committed PAST its quantity: pledging what you haven't gathered
-- yet is legitimate ("I'll go mine it"), and the un-stocked remainder is derived,
-- never stored (see _ALLOC_SHORT_SQL) — so a promise never inflates org stock.
CREATE TABLE IF NOT EXISTS inventory_allocations (
    id INTEGER PRIMARY KEY,
    inventory_id INTEGER NOT NULL,      -- parent holding (inventory.id)
    goal_id INTEGER NOT NULL,
    qty REAL NOT NULL DEFAULT 0,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS inv_alloc_holding ON inventory_allocations(inventory_id);
CREATE INDEX IF NOT EXISTS inv_alloc_goal ON inventory_allocations(goal_id);

-- Org marketplace (design: docs/marketplace.md). SC has no auction house or item
-- API, so a listing is a *coordination board entry*, not an exchange: the app
-- records that two members agreed on terms; the goods + aUEC move in-game on
-- trust. aUEC only — never real money (fan project under CIG's IP). One row per
-- listing across all three modes (`mode` discriminator); offers/bids live in the
-- child table. `item_name`/`unit` are denormalized off the catalog at write time
-- (like events.roles / inventory) so a feed change can't strand a listing.
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    seller_id TEXT NOT NULL,            -- Discord member id of the seller
    item_id TEXT NOT NULL,             -- catalog id (commodity:/ship:/custom:)
    item_name TEXT, unit TEXT,
    qty REAL NOT NULL DEFAULT 1,
    mode TEXT NOT NULL DEFAULT 'sale', -- sale | auction | barter
    price_auec REAL,                   -- sale: fixed ask (aUEC)
    start_price REAL,                  -- auction: opening bid
    buyout_auec REAL,                  -- auction: optional instant-win price
    ends_at TEXT,                      -- auction: close time, UTC ISO8601
    want TEXT,                         -- barter: what the seller wants (free text)
    status TEXT NOT NULL DEFAULT 'open',   -- open | pending | completed | cancelled | expired
    note TEXT,
    buyer_id TEXT,                     -- set when a deal is struck (pending+)
    seller_confirmed INTEGER NOT NULL DEFAULT 0,   -- handoff confirmed by seller
    buyer_confirmed INTEGER NOT NULL DEFAULT 0,     -- handoff confirmed by buyer
    -- Denormalized board columns (refresh_listing_denorm keeps them current) so the
    -- browse board is pure SQL — filter/sort/page with no per-listing derivation.
    sort_price REAL,                   -- display/sort price: sale=price_auec,
                                       -- auction=high bid or start_price, barter=NULL
    offer_count INTEGER NOT NULL DEFAULT 0,         -- active offers/bids on the listing
    -- Optional crafted-item quality annotation (SC 4.8): JSON
    -- {quality:1-1000, band:1-8, stats:[{name,value}]} so a seller can advertise a
    -- crafted component's quality + per-stat values. Free-form like goals.line_items.
    attributes TEXT,
    -- Agreed aUEC frozen at completion (sale/auction = the accepted offer amount;
    -- barter stays NULL). Denormalized here so guild market stats are a pure
    -- listings query with no offer join.
    final_auec REAL,
    created_at TEXT, updated_at TEXT, completed_at TEXT
);
CREATE INDEX IF NOT EXISTS listings_status ON listings(status);
CREATE INDEX IF NOT EXISTS listings_seller ON listings(seller_id);
CREATE INDEX IF NOT EXISTS listings_item ON listings(item_id);
-- NB: the listings_sort_price index is created in init() *after* _ensure_column
-- adds sort_price — it can't live here, since on an upgrade this script runs before
-- the column exists (the listings table is already present, so CREATE TABLE is a
-- no-op and the column would be missing when the index references it).

-- One row per bid / offer / barter counter against a listing. For sale+auction
-- `amount_auec` is the aUEC bid/offer; for barter `offer_item_id` + `offer_note`
-- is the counter-item. The seller accepts one (→ the listing goes pending); the
-- rest are marked 'lost'. Bidders can withdraw an active offer.
CREATE TABLE IF NOT EXISTS listing_offers (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL,
    bidder_id TEXT NOT NULL,           -- Discord member id of the bidder
    amount_auec REAL,                  -- sale/auction: aUEC bid/offer
    offer_item_id TEXT,                -- barter: catalog id of the counter-item
    offer_item_name TEXT,              -- denormalized name of the counter-item
    offer_note TEXT,
    status TEXT NOT NULL DEFAULT 'active',  -- active | accepted | withdrawn | lost
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS listing_offers_listing ON listing_offers(listing_id);

-- Group Finder / LFG board (#19). Persisted so a redeploy or restart no longer
-- wipes active posts; the green→stale→age-off lifecycle is purely time-based off
-- `created` (the age-off + stale windows are live org settings, not stored here).
CREATE TABLE IF NOT EXISTS lfg (
    id INTEGER PRIMARY KEY,
    poster TEXT NOT NULL,              -- Discord member id of the poster
    direction TEXT NOT NULL,           -- lfm (hosting) | lfj (want in)
    tags TEXT,                         -- json list of playstyle tags
    slots INTEGER,                     -- lfm only: players needed
    note TEXT,
    rally TEXT,                        -- optional rally point
    comms INTEGER NOT NULL DEFAULT 0,  -- voice/comms expected
    responders TEXT,                   -- json list of member ids (joiners/pings)
    created REAL NOT NULL              -- epoch seconds; drives age/stale/age-off
);

-- Fleet roster / squad organizer (#20): a plan layer over event signups. Groups
-- are named units (squads/squadrons/ship crews) an organizer builds for an event;
-- assignments slot a signed-up member into exactly one group + seat. `events` and
-- `event_signups` stay untouched — the plan is organizer-owned, signups member-owned.
CREATE TABLE IF NOT EXISTS event_groups (
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL,          -- -> events.id
    parent_id INTEGER,                  -- -> event_groups.id (NULL = top-level)
    name TEXT NOT NULL,                 -- "Alpha Squad", "Drake Caterpillar #1"
    kind TEXT NOT NULL DEFAULT 'squad', -- squad | squadron | crew | section | wing
    ship TEXT,                          -- optional; for crew groups (from ships feed)
    capacity INTEGER,                   -- optional target size (drives "needs N more")
    leader_id TEXT,                     -- optional; a signup's discord_id
    notes TEXT,
    sort INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS event_groups_event ON event_groups(event_id);

-- A member's seat in the plan. UNIQUE(event_id, discord_id) enforces "one member,
-- one leaf group". Rows are deleted (not soft-flagged) on unassign — the plan is
-- freely re-drawn and carries no history worth keeping.
CREATE TABLE IF NOT EXISTS event_assignments (
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL,
    discord_id TEXT NOT NULL,
    group_id INTEGER NOT NULL,          -- -> event_groups.id
    slot TEXT,                          -- role/seat within the group (pilot, gunner…)
    created_at TEXT,
    UNIQUE(event_id, discord_id)
);
CREATE INDEX IF NOT EXISTS event_assignments_event ON event_assignments(event_id);

-- Reusable, org-shared group structures (#20 v1.1). A template snapshots a
-- plan's units (name/kind/ship/capacity — not members) as a JSON blob so an
-- organizer can stamp a standard squadron/squad layout onto a future event.
CREATE TABLE IF NOT EXISTS group_templates (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    groups TEXT NOT NULL,               -- JSON: [{name, kind, ship, capacity}]
    created_by TEXT,                    -- discord_id of the author
    created_at TEXT
);

-- Event templates (docs/event-operations.md §14): a saved preset bundling an
-- event's setup (types, roles, crew size, mission details…), its fleet layout
-- and — from ops slice 3 — its op rules. Org-shared. Events COPY a template
-- (events.template_snapshot), never link to it, so editing a template can't
-- change an event people already signed up for. Built-in presets live in code
-- (event_taxonomy.BUILTIN_TEMPLATES); `builtin_key` marks an org copy of one.
CREATE TABLE IF NOT EXISTS event_templates (
    -- AUTOINCREMENT on purpose: a plain rowid hands a deleted template's id to
    -- the next one created, which would graft the old template's history onto
    -- it AND make events created from the deleted one point at a stranger.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1, -- +1 on every content edit
    official INTEGER NOT NULL DEFAULT 0,-- admin-marked org standard
    created_by TEXT,
    created_at TEXT, updated_at TEXT,
    uses INTEGER NOT NULL DEFAULT 0,    -- events created from it ("most used" sort)
    event TEXT NOT NULL,                -- JSON: the event-setup fields
    rules TEXT,                         -- JSON op rule set; NULL until ops slice 3
    groups TEXT NOT NULL DEFAULT '[]',  -- JSON: [{name, kind, ship, capacity}]
    builtin_key TEXT                    -- set on a "copy to customize"
);

-- Who changed a template, when, and to what. Append-only: an Official
-- template's contents are effectively org policy, so its history is kept.
CREATE TABLE IF NOT EXISTS event_template_history (
    id INTEGER PRIMARY KEY,
    template_id INTEGER NOT NULL,
    version INTEGER,
    actor_id TEXT,
    action TEXT NOT NULL,               -- create | edit | rename | official | unofficial | delete
    snapshot TEXT,                      -- JSON: the template after the change
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS event_template_history_tpl
    ON event_template_history(template_id);

-- Operations (docs/event-operations.md §3/§5): the running instance of a
-- mission — event-linked ("Run mission", one op per event) or ad hoc (quick
-- op, event_id NULL). Phases move setup → live → settle → closed, with logged
-- resume/reopen. AUTOINCREMENT everywhere here for the same reason as
-- event_templates: a record's ids must never be handed to a newer record.
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER UNIQUE,            -- NULL = quick op
    name TEXT NOT NULL,
    organizer_id TEXT NOT NULL,
    deputies TEXT NOT NULL DEFAULT '[]',-- JSON list of discord_ids
    phase TEXT NOT NULL DEFAULT 'setup',-- setup | live | settle | closed
    template_id TEXT, template_name TEXT,
    rules TEXT,                         -- JSON money rule set (§4.1), seeded at creation
    rules_version INTEGER NOT NULL DEFAULT 1,  -- +1 per amendment after Setup
    started_at TEXT, ended_at TEXT, closed_at TEXT,
    created_at TEXT, updated_at TEXT
);

-- Who was in the op. A row is a MEMBER (discord_id) or a GUEST (free-text
-- name, no discord_id: money + loot later, never stats). Attendance is the
-- fact of the op; `signed_up` keeps the intent it was seeded from.
CREATE TABLE IF NOT EXISTS op_roster (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    discord_id TEXT,
    guest_name TEXT, guest_handle TEXT,
    signed_up TEXT NOT NULL DEFAULT 'none', -- going | waitlist | maybe | organizer | none
    attendance TEXT,                    -- present | late | left_early | excused | absent | NULL
    joined_at TEXT, left_at TEXT,
    group_name TEXT,                    -- fleet unit at seed time (snapshot)
    share_override REAL,                -- 1 / 0.5 / 0 beats the attendance rule
    share_reason TEXT,                  -- required whenever share_override is set
    added_by TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS op_roster_op ON op_roster(op_id);
CREATE UNIQUE INDEX IF NOT EXISTS op_roster_member
    ON op_roster(op_id, discord_id) WHERE discord_id IS NOT NULL;

-- The op's record of what happened and who did it. APPEND-ONLY: no route
-- updates or deletes a row (a setup-phase op that is discarded before it ever
-- went live takes its rows with it — nothing happened yet). Names are stored
-- in `payload` at write time so the record survives a guest row's removal.
CREATE TABLE IF NOT EXISTS op_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    actor_id TEXT,
    kind TEXT NOT NULL,
    payload TEXT,                       -- JSON
    reason TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS op_log_op ON op_log(op_id);

-- Contracts the organizer wants everyone to accept/have shared (§6.1.1). The
-- GAME pays these in equal cuts to everyone who had the contract shared, so
-- they're a checklist + a recorded amount, never pot money or transfers.
CREATE TABLE IF NOT EXISTS op_contracts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    note TEXT,
    amount INTEGER,                     -- what it pays (advertised, then actual)
    amount_actual INTEGER NOT NULL DEFAULT 0,  -- 1 once corrected to the real payout
    sort INTEGER NOT NULL DEFAULT 0,
    created_by TEXT, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS op_contracts_op ON op_contracts(op_id);
-- "✓ I have it" per player per contract — a checklist, not attendance.
CREATE TABLE IF NOT EXISTS op_contract_ticks (
    contract_id INTEGER NOT NULL,
    roster_id INTEGER NOT NULL,
    at TEXT,
    PRIMARY KEY (contract_id, roster_id)
);

-- Money the game left in one wallet (§6.1): income (loot/resources sold,
-- bonuses) held by a roster row, expenses paid by one. Never edited in place:
-- a mistake is VOIDED (kept, struck through, with who/why) and re-entered.
CREATE TABLE IF NOT EXISTS op_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                 -- income | expense
    bonus INTEGER NOT NULL DEFAULT 0,   -- income only: achievement bonus cash
    amount INTEGER NOT NULL,
    roster_id INTEGER NOT NULL,         -- holder (income) / payer (expense)
    category TEXT,                      -- expense: fuel | repair | cargo | ammo | rental | other
    note TEXT,
    entered_by TEXT, created_at TEXT,
    voided_at TEXT, voided_by TEXT, void_reason TEXT
);
CREATE INDEX IF NOT EXISTS op_ledger_op ON op_ledger(op_id);

-- Payments someone has acted on (§6.3): marked sent, received or disputed.
-- Planned payments are DERIVED from what's still owed after these, so only a
-- payment that was really made (or claimed) is ever fixed. `batch` counts
-- stored rows in order of first mark (kept for the record, not for planning).
CREATE TABLE IF NOT EXISTS op_transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    batch INTEGER NOT NULL,             -- 1 = the first plan, 2+ = corrections
    from_roster INTEGER NOT NULL,
    to_roster INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    sent_at TEXT, sent_by TEXT,
    received_at TEXT, received_by TEXT,
    disputed_at TEXT, disputed_by TEXT, dispute_note TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS op_transfers_op ON op_transfers(op_id);

-- Loot (§7). An item is rolled once; a re-roll VOIDS the roll (kept, struck
-- through, with the reason) and the item is open again.
CREATE TABLE IF NOT EXISTS op_loot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    qty INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    found_by INTEGER,                   -- roster row, optional
    status TEXT NOT NULL DEFAULT 'open',-- open | rolled
    created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS op_loot_op ON op_loot(op_id);
-- Need / Want / Pass per player per item. `set_by` ≠ the player = set on
-- their behalf, and the record says so.
CREATE TABLE IF NOT EXISTS op_loot_intents (
    loot_id INTEGER NOT NULL,
    roster_id INTEGER NOT NULL,
    intent TEXT NOT NULL,               -- need | want | pass
    set_by TEXT, set_at TEXT,
    PRIMARY KEY (loot_id, roster_id)
);
-- Every roll, forever. `weights` is the full table AT ROLL TIME (who, their
-- intent, factors, integer weight) — what Verify recomputes against.
CREATE TABLE IF NOT EXISTS op_rolls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id INTEGER NOT NULL,
    loot_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,               -- per-op roll number (HMAC message)
    mode TEXT NOT NULL,
    seed_idx INTEGER,                   -- which committed seed (random/weighted)
    weights TEXT NOT NULL,              -- JSON table
    pick INTEGER, total INTEGER,        -- random/weighted: the HMAC pick
    winner_roster INTEGER,
    rotation_before TEXT, rotation_after TEXT,   -- round robin (JSON roster ids)
    named_before TEXT, named_after TEXT,         -- named rotation (JSON discord ids)
    rules_version INTEGER,
    rolled_by TEXT, created_at TEXT,
    voided_at TEXT, voided_by TEXT, void_reason TEXT
);
CREATE INDEX IF NOT EXISTS op_rolls_op ON op_rolls(op_id);
-- Named rotations carried across ops ("Friday bunkers"): an order of MEMBER
-- discord ids (guests don't persist between ops).
CREATE TABLE IF NOT EXISTS op_rotations (
    name TEXT PRIMARY KEY,
    member_order TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT
);

-- Repeat runs (docs/mission-profit-tracker.md §4.1/§6, #51): a SESSION is an
-- operations row (kind 'session') whose roster rows are the crew (members
-- only); each RUN is an operations row (kind 'run', session_id = the session)
-- spanning started_at → ended_at. A stint is one stretch someone was on:
-- every on/off tap writes one edge. out_at NULL = on right now (at most one
-- open stint per person). Times are epoch seconds. `edited_at` is the wall
-- time of the last write, so an undo/"Earlier…" only applies to a fresh tap.
CREATE TABLE IF NOT EXISTS op_stints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    roster_id INTEGER NOT NULL,
    in_at REAL NOT NULL,
    out_at REAL,
    in_by TEXT NOT NULL,
    out_by TEXT,
    edited_at REAL NOT NULL,
    CHECK (out_at IS NULL OR out_at > in_at)
);
CREATE INDEX IF NOT EXISTS op_stints_session ON op_stints(session_id, roster_id);

-- Repeat runs loot log (#51 §4.9.1): what each run picked up, before it's
-- sold. No price (it's only known at the sale) and never inventory. A line
-- is SOLD while a live closing sale lists it in op_ledger.loot (derived, so
-- voiding the sale frees it).
CREATE TABLE IF NOT EXISTS op_loot_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    item TEXT NOT NULL,
    qty REAL NOT NULL,
    unit TEXT NOT NULL,
    holder_roster INTEGER,
    note TEXT,
    by_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    edited_at REAL
);
CREATE INDEX IF NOT EXISTS op_loot_log_session ON op_loot_log(session_id);

-- Trade planner favorites (#21): a member's saved trade-route configurations.
-- `data` is a JSON blob of the *plan config* (ship, usable SCU, start, mode,
-- filters, budget, manual legs) — NOT the resolved legs/prices. Prices move, so a
-- favorite re-plans against live UEX data every time it's loaded; only the setup is
-- persisted. `name` is the member's own label for the route.
CREATE TABLE IF NOT EXISTS trade_favorites (
    id INTEGER PRIMARY KEY,
    discord_id TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at TEXT,
    data TEXT
);
CREATE INDEX IF NOT EXISTS trade_favorites_owner ON trade_favorites(discord_id);

-- Pirate danger warnings (#24). A community-refreshable, time-bound danger board
-- for trade routes, modelled on `lfg`: `created` drives the green→stale→age-off
-- lifecycle (windows are live org settings, not stored here). A warning is either
-- a `point` (danger around one POI) or a `lane` (a snare between two anchor POIs);
-- `location` is always-kept free text so a survivor can post "Between Baijini and
-- Orison" mid-escape without picking exact POIs. Only anchored warnings can steer
-- the trade planner; unanchored ones are board-only intel.
-- Trade stock reports (#21): short-lived, org-shared market-condition
-- observations filed from trade run mode. `side` picks the half of the trade:
-- `supply` = the terminal had nothing/little to BUY (no-stock skip → `out`, a
-- well-short buy → `low`); `demand` = the terminal wouldn't/barely would take
-- the cargo at the SELL end (won't-buy report → `out`, a well-short sell →
-- `low`). `created` drives a pure time age-off (org setting stock_ageoff_min;
-- not stored here). One live row per (poi_id, commodity, side): a newer report
-- replaces the old. While fresh, `out` rows are dropped from the trade solver's
-- candidates on their side (supply → don't buy there, demand → don't sell
-- there); `low` rows only badge.
CREATE TABLE IF NOT EXISTS stock_reports (
    id          INTEGER PRIMARY KEY,
    poi_id      INTEGER NOT NULL,     -- the reported terminal (nav_core Poi.id)
    terminal    TEXT,                 -- display name, denormed for the board
    commodity   TEXT NOT NULL,
    side        TEXT NOT NULL DEFAULT 'supply',   -- supply (buy end) | demand (sell end)
    kind        TEXT NOT NULL,        -- out (none at all) | low (short)
    scu         REAL,                 -- observed SCU (low reports)
    poster      TEXT NOT NULL,        -- Discord member id of the reporter
    poster_name TEXT,                 -- display name at post time
    created     REAL NOT NULL         -- epoch seconds; drives age-off
);
CREATE INDEX IF NOT EXISTS stock_reports_pair ON stock_reports(poi_id, commodity);

-- Container availability (#46 follow-up): which cargo container sizes a
-- commodity is actually sold in, reported by a member standing at the kiosk.
-- The ONE piece of evidence that can rule a size OUT — the watcher's captured
-- box_size only ever confirms one exists. Keyed per COMMODITY, not per
-- terminal: sizes look like a property of the commodity, fixed per game patch,
-- so one report teaches the whole org. poi_id/terminal are kept as provenance
-- so this can be re-keyed per-terminal without losing the observations if that
-- assumption turns out wrong. One live row per (commodity, size); newest wins.
-- Ages off on the org setting container_ageoff_days (patch-scale, not the
-- stock board's hours).
CREATE TABLE IF NOT EXISTS container_reports (
    id          INTEGER PRIMARY KEY,
    commodity   TEXT NOT NULL,
    size        INTEGER NOT NULL,     -- SCU per box; one of nav_core.CONTAINER_SIZES
    available   INTEGER NOT NULL,     -- 1 = seen on the kiosk, 0 = seen absent
    poi_id      INTEGER,              -- where it was observed (provenance)
    terminal    TEXT,                 -- display name, denormed for the board
    poster      TEXT NOT NULL,        -- Discord member id of the reporter
    poster_name TEXT,                 -- display name at post time
    created     REAL NOT NULL         -- epoch seconds; drives age-off
);
CREATE INDEX IF NOT EXISTS container_reports_item ON container_reports(commodity, size);

-- Survey depletion reports (#37 slice 2): "⛏ mined out" filed against a
-- survey cluster (pocket key / zone slug). Down-ranks the cluster in
-- ORE-FIRST ROUTING ONLY — the survey record itself is untouched (rocks
-- respawn; the map is still right). Pure time age-off via the org setting
-- survey_depletion_ageoff_min (not stored here); one live row per key —
-- a newer report replaces the old.
CREATE TABLE IF NOT EXISTS survey_depletion (
    id          INTEGER PRIMARY KEY,
    key         TEXT NOT NULL,        -- cluster key: SVY-* | Wtn-* | zone slug
    system      TEXT NOT NULL,
    poster      TEXT NOT NULL,        -- Discord member id of the reporter
    poster_name TEXT,                 -- display name at post time
    created     REAL NOT NULL         -- epoch seconds; drives age-off
);
CREATE INDEX IF NOT EXISTS survey_depletion_key ON survey_depletion(key);

CREATE TABLE IF NOT EXISTS pirate_warnings (
    id            INTEGER PRIMARY KEY,
    poster        TEXT NOT NULL,      -- Discord member id of the reporter
    kind          TEXT NOT NULL,      -- point (around a POI) | lane (between two)
    threat        TEXT NOT NULL,      -- pvp (players) | pve (NPC pirates)
    severity      TEXT NOT NULL,      -- sighted | active | deadly
    system        TEXT,               -- resolved from anchors when available
    anchor_a_poi  INTEGER,            -- endpoint / centre POI id (nav_core Poi.id)
    anchor_b_poi  INTEGER,            -- second endpoint for lane; NULL for point
    location      TEXT,               -- free text, always kept
    note          TEXT,               -- optional detail
    confirmations TEXT,               -- json list of member ids who re-verified
    created       REAL NOT NULL       -- epoch seconds; a confirm/refresh bumps this
);

-- Call for help (#52, docs/call-for-help.md): a member in trouble, for the whole
-- org to see. The open calls live in SessionHub.help; this table survives a
-- restart and keeps a closed call readable for its link (deleted after 30 days).
-- NO coordinates here: everything in a row is org-readable.
CREATE TABLE IF NOT EXISTS help_calls (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reused: #/help/<id> is a shared link
    caller       TEXT NOT NULL,      -- Discord member id
    kind         TEXT NOT NULL,      -- medical | combat | fuel | stranded | other
    details      TEXT,               -- the caller's own words
    place        TEXT NOT NULL,      -- what a responder reads: "near X, Daymar"
    poi_id       INTEGER,            -- set when the caller picked a POI
    system       TEXT,
    shard        TEXT,
    fix_t        REAL,               -- when the fix behind `place` was taken; NULL = typed by hand
    responders   TEXT,               -- json list of member ids on their way
    restarted    TEXT,               -- json list of ids whose "On my way" already restarted the clock
    created      REAL NOT NULL,
    expires      REAL NOT NULL,
    closed       REAL,               -- NULL while open
    close_reason TEXT,               -- resolved | cancelled | expired | replaced | removed
    discord_msg    TEXT,             -- its Discord post, so we can keep it current
    discord_thread TEXT,             -- …and the forum thread that post is in, if any
    position     TEXT,               -- json, in the BODY's frame; responders only, gone once closed
    place_auto   INTEGER             -- 1 = `place` was filled in from a fix, so new fixes rewrite it
);

-- Member blueprint library (#25.1): which crafting recipes a member owns / can
-- make. Powers both the commission board's "N members can craft this" + "requests
-- I can craft" filter AND the Resource Manager's "seed a craft goal from one of my
-- blueprints" quick-pick. `blueprint_key` is the feed's BP_CRAFT_… id (denormalized
-- name would drift on a re-sync, so only the key is stored). One row per pair.
CREATE TABLE IF NOT EXISTS member_blueprints (
    id          INTEGER PRIMARY KEY,
    member_id   TEXT NOT NULL,         -- Discord member id
    blueprint_key TEXT NOT NULL,
    added_at    TEXT,
    UNIQUE (member_id, blueprint_key)
);
CREATE INDEX IF NOT EXISTS member_bp_member ON member_blueprints(member_id);
CREATE INDEX IF NOT EXISTS member_bp_key ON member_blueprints(blueprint_key);

-- Named survey zones (#36.1): a deliberately-named asteroid field the org is
-- surveying. A zone owns only its IDENTITY — its center/radius/density/ores are
-- always re-derived live from the survey marks tagged to it (survey.zone_id in
-- custom_pois), never stored, so a new mark refines it and a deleted mark heals
-- it (the #36 "derive, never cache the fit" rule). Org-visible (two members can
-- feed one zone); `slug` is the stable planner pin key, `closed` hides it from
-- default targets without losing data.
CREATE TABLE IF NOT EXISTS survey_zones (
    id        INTEGER PRIMARY KEY,
    slug      TEXT NOT NULL,             -- stable key from the name (pin target)
    name      TEXT NOT NULL,             -- display name
    system    TEXT NOT NULL,
    created_by TEXT,                     -- creator discord_id (perm checks; always present)
    owner_handle TEXT,                   -- creator's in-game handle, denormed for display
    created   REAL,
    closed    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (system, slug)
);
CREATE INDEX IF NOT EXISTS survey_zones_system ON survey_zones(system);

-- Trade transaction capture (#41): commodity buys/sells read from Game.log by
-- the watcher. A raw ledger — rows are never rewritten, only annotated with
-- the run/leg that consumed them and names resolved via the mapping tables.
CREATE TABLE IF NOT EXISTS trade_transactions (
    id            INTEGER PRIMARY KEY,
    member_id     INTEGER NOT NULL,
    t             TEXT NOT NULL,          -- the log line's own UTC stamp
    side          TEXT NOT NULL,          -- buy | sell (the player's side)
    resource_guid TEXT NOT NULL,          -- the game's commodity uuid
    commodity     TEXT,                   -- resolved name, when the mapping is known
    shop_name     TEXT NOT NULL,          -- the log's shop string
    poi_id        INTEGER,                -- resolved terminal POI, when known
    scu           REAL,
    unit_price    REAL,                   -- per SCU
    total         REAL,
    -- How the cargo moved. auto_load 1 = the kiosk loaded/unloaded the ship,
    -- 0 = freight elevator / hand-load; box_size × box_count is the SCU
    -- breakdown. Raw material for the loading-time model that turns dwell into
    -- an honest aUEC/hour — captured from day one because it can't be
    -- backfilled. NULL = an older watcher, or a patch that stopped saying.
    auto_load     INTEGER,
    box_size      REAL,                   -- SCU per box
    box_count     INTEGER,                -- boxes moved
    run_id        INTEGER,                -- trade run that consumed it (confirm)
    leg           INTEGER,
    created       REAL
);
CREATE INDEX IF NOT EXISTS trade_txns_member ON trade_transactions(member_id, created);

-- Learned mappings (#41): a pilot applying a detected transaction to a run leg
-- validates guid→commodity and shop→POI in one gesture; `confirms` counts
-- those validations. First validated mapping wins ties (see the helpers).
CREATE TABLE IF NOT EXISTS commodity_guids (
    guid      TEXT PRIMARY KEY,
    commodity TEXT NOT NULL,
    confirms  INTEGER NOT NULL DEFAULT 1,
    created   REAL
);
CREATE TABLE IF NOT EXISTS shop_pois (
    shop_name TEXT PRIMARY KEY,
    poi_id    INTEGER NOT NULL,
    confirms  INTEGER NOT NULL DEFAULT 1,
    created   REAL
);
-- The real shop→POI mapping (#41 fix, 2026-08-09). `shop_pois` keys on the log's
-- shopName, which is a PREFAB name: Pyro Gateway and Seraphim Station both report
-- `SCShop_Admin_lt_base_g` and differ only in shopId. A name-keyed mapping
-- therefore files one terminal's prices against another, silently, and the ≥2
-- confirm gate can't help — both confirms are honest, they're just about a name
-- that two places share. shopId is stable and unique, so it keys this table and
-- the name table survives only as a fallback for watchers too old to send one.
CREATE TABLE IF NOT EXISTS shop_ids (
    shop_id   TEXT PRIMARY KEY,
    poi_id    INTEGER NOT NULL,
    confirms  INTEGER NOT NULL DEFAULT 1,
    created   REAL
);

-- Org price observation ledger (#39 §6.1, created by #41): one row per real
-- observed price. `uex_state` is reserved for the parked outbound half so
-- slice 1 never needs a second concept.
CREATE TABLE IF NOT EXISTS price_reports (
    id            INTEGER PRIMARY KEY,
    terminal_id   INTEGER,               -- UEX terminal id, when known
    poi_id        INTEGER,
    commodity     TEXT NOT NULL,
    side          TEXT NOT NULL,          -- buy | sell (the player's side)
    price         REAL,                   -- per SCU
    scu           REAL,
    is_missing    INTEGER NOT NULL DEFAULT 0,
    reporter      INTEGER,
    reporter_name TEXT,
    created       REAL,
    uex_state     TEXT NOT NULL DEFAULT 'none'
);
CREATE INDEX IF NOT EXISTS price_reports_pair ON price_reports(poi_id, commodity);

-- Intelligence (docs/intelligence.md, backlog #50). The WHOLE data model ships
-- in slice 0, member features included, so later slices never need a migration
-- for something the design already decided. One store for every kind
-- (procedure | tactic | report | dossier | debrief | rfi): one search index, one
-- permission check, one link model. People are Discord ids (TEXT), like events
-- and ops; nothing here is keyed on PlayerID, so _merge_handle_rows is unaffected.
CREATE TABLE IF NOT EXISTS intel_entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,
    title         TEXT NOT NULL,
    slug          TEXT NOT NULL,
    summary       TEXT,
    body_md       TEXT NOT NULL DEFAULT '',
    body_html     TEXT NOT NULL DEFAULT '',      -- intel_md.render, on save
    status        TEXT NOT NULL DEFAULT 'draft', -- draft | published | archived
    visibility    TEXT NOT NULL DEFAULT 'org',   -- org | restricted
    author_id     TEXT NOT NULL,
    author_name   TEXT,                          -- kept as it was if access is revoked
    owner_id      TEXT,
    maintainers   TEXT NOT NULL DEFAULT '[]',    -- JSON list of discord ids
    system        TEXT,                          -- Stanton | Nyx | Pyro | NULL (any)
    patch         TEXT,                          -- build written for
    patch_confirmed TEXT,                        -- build last re-confirmed on
    activity      TEXT,                          -- #30 playstyle taxonomy
    review_due    TEXT,
    valid_until   TEXT,                          -- reports
    grade_rel     TEXT,                          -- A–F (reports)
    grade_cred    INTEGER,                       -- 1–6 (reports)
    header        TEXT,                          -- JSON: SALUTE fields / op snapshot / stance
    subject_kind  TEXT,                          -- dossiers: place | org
    subject_ref   TEXT,
    superseded_by INTEGER,
    accepted_comment_id INTEGER,                 -- rfi
    created_at    TEXT, updated_at TEXT, published_at TEXT
);
CREATE INDEX IF NOT EXISTS intel_entries_feed ON intel_entries(status, published_at);
CREATE INDEX IF NOT EXISTS intel_entries_kind ON intel_entries(kind, status);
-- One dossier per subject: a second "Ruin Station" opens the first instead.
CREATE UNIQUE INDEX IF NOT EXISTS intel_entries_subject
    ON intel_entries(subject_kind, subject_ref) WHERE subject_kind IS NOT NULL;

-- Full text per revision (readable diffs, one-click revert). `header` is in the
-- snapshot so an org dossier's stance change is a revertable revision too.
CREATE TABLE IF NOT EXISTS intel_revisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id   INTEGER NOT NULL,
    rev        INTEGER NOT NULL,
    title      TEXT, body_md TEXT, header TEXT,
    editor_id  TEXT, editor_name TEXT,
    note       TEXT,                             -- "What changed" (required on major)
    major      INTEGER NOT NULL DEFAULT 0,
    status     TEXT NOT NULL DEFAULT 'live',     -- live | suggested | rejected
    created_at TEXT,
    UNIQUE (entry_id, rev)
);

CREATE TABLE IF NOT EXISTS intel_comments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id   INTEGER NOT NULL,
    parent_id  INTEGER,                          -- one level of reply
    author_id  TEXT NOT NULL, author_name TEXT,
    body_md    TEXT, body_html TEXT,
    kind       TEXT NOT NULL DEFAULT 'comment',  -- comment | addendum | corroborate | dispute | answer
    created_at TEXT, edited_at TEXT, deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS intel_comments_entry ON intel_comments(entry_id, created_at);

-- Backlink index, rebuilt per save. `field` says where the reference sits: an
-- org dossier's "Seen at" counts ONLY field='salute_unit' (a sighting), while a
-- mention in the body is still a backlink.
CREATE TABLE IF NOT EXISTS intel_links (
    entry_id INTEGER NOT NULL,
    ref_kind TEXT NOT NULL,
    ref_id   TEXT NOT NULL,
    field    TEXT NOT NULL DEFAULT 'body',       -- body | salute_unit | salute_location | …
    PRIMARY KEY (entry_id, ref_kind, ref_id, field)
);
CREATE INDEX IF NOT EXISTS intel_links_target ON intel_links(ref_kind, ref_id);

-- Required reading (#50 slice 7): entries an event asks its crew to read,
-- in the organizer's order. A row per (event, entry), not a JSON column on
-- events, so "which events require this entry" is one indexed query.
CREATE TABLE IF NOT EXISTS event_reading (
    event_id INTEGER NOT NULL, entry_id INTEGER NOT NULL, position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (event_id, entry_id)
);
CREATE INDEX IF NOT EXISTS event_reading_entry ON event_reading(entry_id);
CREATE TABLE IF NOT EXISTS intel_reads (       -- required reading + unread markers
    member_id TEXT NOT NULL, entry_id INTEGER NOT NULL, rev INTEGER, read_at TEXT,
    PRIMARY KEY (member_id, entry_id)
);
CREATE TABLE IF NOT EXISTS intel_tags (
    entry_id INTEGER NOT NULL, tag TEXT NOT NULL,
    PRIMARY KEY (entry_id, tag)
);
CREATE INDEX IF NOT EXISTS intel_tags_tag ON intel_tags(tag);
CREATE TABLE IF NOT EXISTS intel_collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL, summary TEXT, owner_id TEXT,
    visibility TEXT NOT NULL DEFAULT 'org', created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS intel_collection_items (
    collection_id INTEGER NOT NULL, entry_id INTEGER NOT NULL, position INTEGER NOT NULL,
    PRIMARY KEY (collection_id, entry_id)
);
CREATE TABLE IF NOT EXISTS intel_watches (
    member_id TEXT NOT NULL,
    target_kind TEXT NOT NULL,                    -- entry | tag | collection
    target_id TEXT NOT NULL,
    created_at TEXT,
    PRIMARY KEY (member_id, target_kind, target_id)
);
CREATE TABLE IF NOT EXISTS intel_flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
    member_id TEXT NOT NULL, reason TEXT NOT NULL, note TEXT,
    resolved_by TEXT, resolved_at TEXT, created_at TEXT
);
-- Hide / unhide (slice 8b): every moderation action on an entry, kept.
CREATE TABLE IF NOT EXISTS intel_mod_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL, action TEXT NOT NULL,   -- hide | unhide | lock | unlock (a lock-role member, not only admins)
    admin_id TEXT NOT NULL, admin_name TEXT, note TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS intel_mod_log_entry ON intel_mod_log(entry_id);
CREATE INDEX IF NOT EXISTS intel_flags_target ON intel_flags(target_kind, target_id);
CREATE INDEX IF NOT EXISTS intel_collection_items_entry ON intel_collection_items(entry_id);
CREATE TABLE IF NOT EXISTS intel_discord_posts (
    entry_id INTEGER NOT NULL, rev INTEGER, channel_key TEXT NOT NULL,
    message_id TEXT, thread_id TEXT, posted_at TEXT
);
CREATE INDEX IF NOT EXISTS intel_discord_posts_entry ON intel_discord_posts(entry_id);
-- Import uploads (slice 8): the only image FILES the server ever stores.
CREATE TABLE IF NOT EXISTS intel_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE, mime TEXT NOT NULL, bytes INTEGER NOT NULL,
    width INTEGER, height INTEGER, import_id INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS intel_file_refs (
    file_id INTEGER NOT NULL, entry_id INTEGER NOT NULL,
    PRIMARY KEY (file_id, entry_id)
);
CREATE TABLE IF NOT EXISTS intel_imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id TEXT NOT NULL, status TEXT NOT NULL,
    files_total INTEGER, files_skipped INTEGER, bytes_stored INTEGER,
    report TEXT, created_at TEXT
);
"""

# Intelligence search backend, set by _init_intel_search at db.init:
# "fts5" (ranked full text) or "like" (substring fallback). The official
# python:3.12-slim image is expected to ship FTS5, but a SQLite built without it
# must degrade search, never fail the boot.
INTEL_SEARCH = "like"


def init(db_path) -> None:
    global _conn
    _conn = sqlite3.connect(str(db_path), check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA busy_timeout=5000")
    # WAL-safe durability relaxation: fsync on checkpoint, not per commit. A
    # power loss can drop the last few commits but can't corrupt the DB —
    # the right trade for per-position/per-capture writes on the event loop.
    _conn.execute("PRAGMA synchronous=NORMAL")
    with _lock, _conn:
        _conn.executescript(SCHEMA)
        # Migrate DBs created before a column existed (CREATE TABLE IF NOT EXISTS
        # won't add columns to an already-present table).
        _ensure_column("handles", "discord_id", "TEXT")
        # Case-folded handle identity (2026-08). The registry keyed on the raw
        # string, so one member's typo ("bolvangar" after "Bolvangar") split
        # their capture history across two PlayerIDs, and a second member could
        # claim a visually identical name. Fold first, then enforce it in the
        # schema — the index can only go on once the duplicates are gone.
        _ensure_column("handles", "handle_key", "TEXT")
        _migrate_handle_case()
        _conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS handles_key ON handles(handle_key)")
        # Who's-online prefs (#19): persisted so a refresh/reconnect doesn't wipe a
        # member's chosen status/activity or their "appear offline" privacy choice.
        _ensure_column("members", "online_status", "TEXT")
        _ensure_column("members", "online_activity", "TEXT")
        _ensure_column("members", "appear_offline", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("members", "playstyle_tags", "TEXT")   # JSON list, member profile (#30)
        _ensure_column("members", "notify_opt_out", "INTEGER NOT NULL DEFAULT 0")  # no Discord @-pings
        _ensure_column("members", "help_muted", "INTEGER NOT NULL DEFAULT 0")  # no call-for-help banner (#52)
        # Discord role ids as of the member's last sign-in (JSON list): what
        # Intelligence clearance + reviewer roles are checked against (#50).
        _ensure_column("members", "discord_roles", "TEXT")
        _ensure_column("members", "availability_note", "TEXT")   # "usually on: weekday evenings CET"
        _ensure_column("members", "crafter_note", "TEXT")        # storefront blurb; presence = storefront on
        _ensure_column("members", "active_survey_zone", "INTEGER")   # #36.1 active zone id
        # Off-boarding: unix seconds when an admin revoked this member's access.
        # Guild membership is only checked at OAuth login, so kicking someone
        # from Discord otherwise left their signed session valid for its full
        # 8h life and their watcher token valid forever.
        _ensure_column("members", "access_revoked_at", "REAL NOT NULL DEFAULT 0")
        _ensure_column("custom_pois", "note", "TEXT")
        _ensure_column("custom_pois", "private", "INTEGER DEFAULT 0")
        # Belt-survey payload (#36): JSON {rocks, ores, salvage, source} on
        # type=="survey" marks; NULL for every other POI.
        _ensure_column("custom_pois", "survey", "TEXT")
        # Capture time, epoch seconds (#37): feeds the radar heatmap's age
        # window and later survey-session derivation. NULL on pre-#37 rows —
        # readers must treat unknown age as "old" (ALL-window only).
        _ensure_column("custom_pois", "created", "REAL")
        _ensure_column("observations", "shard_id", "TEXT")
        # Game build the evidence was gathered in (#37.1 §12.1), stamped by
        # `_capture_observation` from the watcher's Game.log header. Landed
        # ahead of the staleness work that will read it: a patch reshuffles
        # planetary ore, so "is this area still worth landing in" is a question
        # only the build can answer, and retrofitting the column later leaves a
        # permanent blind era in the data. NULL on every pre-existing row.
        _ensure_column("observations", "game_build", "TEXT")
        # Surface survey zones (#37.1): the DECLARED anchor of a named mining
        # area on a body. NULL body == the #36.1 deep-space zone, whose boundary
        # is derived from its marks instead. `kind` is derived from this, never
        # stored — see _zone_kind_sql.
        _ensure_column("survey_zones", "body", "TEXT")
        _ensure_column("survey_zones", "center_lat", "REAL")
        _ensure_column("survey_zones", "center_lon", "REAL")
        _ensure_column("survey_zones", "radius_m", "REAL")
        _ensure_column("events", "event_location", "TEXT")
        _ensure_column("events", "signup_deadline", "TEXT")
        # Scheduled Discord reminders: stamped when the T-minus ping fires so a
        # restart or a slow tick can never double-ping (see events_due_for_reminder).
        _ensure_column("events", "reminded_at", "TEXT")
        # Mission details (FPS/PvP specifics, docs/event-operations.md §13) +
        # template provenance (§14.3): the id/version/name it was created from
        # and a SNAPSHOT of the template's contents at that moment, so "how
        # does this event differ from its template" survives the template
        # being edited or deleted.
        _ensure_column("events", "details", "TEXT")
        _ensure_column("events", "template_id", "TEXT")
        _ensure_column("events", "template_version", "INTEGER")
        _ensure_column("events", "template_name", "TEXT")
        _ensure_column("events", "template_snapshot", "TEXT")
        # Payout rules + contracts decided on the event, so signups see them
        # before committing (docs/event-operations.md §6.1.1/§13).
        _ensure_column("events", "rules", "TEXT")
        _ensure_column("events", "contracts", "TEXT")
        # Announcement banner: an image ref {kind: url|upload, …} or NULL.
        _ensure_column("events", "notify_image", "TEXT")
        # Organizer opt-in: @-ping the org's Discord role aliases for this
        # event's roles (docs/event-role-pings.md). 0 = off.
        _ensure_column("events", "ping_roles", "INTEGER NOT NULL DEFAULT 0")
        # The Discord message id of the event's "New event" post, so the app can
        # EDIT it as signups change (a webhook may edit its own messages).
        # NULL = never posted, or the post was deleted in Discord.
        _ensure_column("events", "announce_message_id", "TEXT")
        # Loot (ops slice 4): committed seeds [{seed, hash, revealed}] and the
        # op's round-robin rotation (roster ids).
        _ensure_column("operations", "loot_seeds", "TEXT")
        _ensure_column("operations", "loot_rotation", "TEXT")
        # 'op' = a mission; 'roll' = a standalone loot roll (the Ops app's
        # Loot roll tool): same roster/loot/log machinery, but never listed as
        # an op and never counted as attendance.
        _ensure_column("operations", "kind", "TEXT NOT NULL DEFAULT 'op'")
        # A dispute's arrived amount (a NUMBER, beside the free-text note), so
        # the page can say — and copy — what's still owed rather than the whole
        # payment (critique 2026-09-27: copying the full amount invited a
        # double send).
        _ensure_column("op_transfers", "disputed_arrived", "INTEGER")
        # #51 slice 4: one screenshot per payment (an intel_files row) and the
        # one "did it arrive?" nudge.
        _ensure_column("op_transfers", "proof_file_id", "INTEGER")
        _ensure_column("op_transfers", "nudged_at", "TEXT")
        # Repeat runs (#51): a run's parent session, and when it was marked
        # sold (No take = sold with nothing in; slice 2 adds sales).
        _ensure_column("operations", "session_id", "INTEGER")
        _ensure_column("operations", "sold_at", "TEXT")
        # Repeat-runs sales/expenses (#51 slice 2) live in the SESSION's ledger
        # and name the runs they cover: JSON {run_op_id: weight} (even = all 1;
        # an uneven split stores the typed aUEC as weights). `closes` = "this
        # sells everything from these runs" → those runs show sold. NULL covers
        # = an ordinary op's entry.
        _ensure_column("op_ledger", "covers", "TEXT")
        _ensure_column("op_ledger", "closes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("op_ledger", "loot", "TEXT")     # JSON list of op_loot_log ids a sale sold
        # A repeat-runs leader's typed payout for one person (aUEC, whole
        # session); everyone else shares the rest. NULL = the normal split.
        _ensure_column("op_roster", "pay_fixed", "INTEGER")
        _conn.execute("CREATE INDEX IF NOT EXISTS operations_session "
                      "ON operations(session_id)")
        # Personal vs org goals + blueprint-seeded craft goals (#14.2). A goal is
        # `org` (shared board, anyone contributes) or `personal` (only its creator
        # sees/fills it); `blueprint_key` tags a goal whose line items were seeded
        # from a crafting recipe's materials manifest.
        _ensure_column("goals", "visibility", "TEXT NOT NULL DEFAULT 'org'")
        _ensure_column("goals", "blueprint_key", "TEXT")
        # Craft-goal spec (#14.2 follow-up): how many crafts the goal covers plus
        # the per-slot material-quality asks ([{slot, input, min_q}] JSON — same
        # shape as a commission's attributes.spec.inputs) so the edit form can
        # restore the spec-builder sliders and the detail page can show targets.
        _ensure_column("goals", "blueprint_qty", "REAL")
        _ensure_column("goals", "blueprint_inputs", "TEXT")
        # Unlock goals (docs/blueprint-readiness.md): lines are recipes, progress
        # counts members holding them, scoped to a playstyle.
        _ensure_column("goals", "kind", "TEXT NOT NULL DEFAULT 'materials'")
        _ensure_column("goals", "unlock_spec", "TEXT")
        # Survey goals (#37.1 §11.2): {zone_id, target:{mode, value}, since}.
        # Progress is derived from the zone's evidence captured after `since`.
        _ensure_column("goals", "survey_spec", "TEXT")
        # Inventory pickup runs (#48): where a goal's materials get delivered. The
        # name is denormalized so a POI dropped by a starmap/wiki toggle still reads.
        _ensure_column("goals", "dropoff_poi_id", "INTEGER")
        _ensure_column("goals", "dropoff_name", "TEXT")
        # Demand-side stock reports: v0.38.0 created the table without `side`.
        _ensure_column("stock_reports", "side", "TEXT NOT NULL DEFAULT 'supply'")
        # Cargo-handling fields on the transaction ledger (#41 follow-up): the
        # first #41 build stored the money and not how the cargo moved.
        _ensure_column("trade_transactions", "auto_load", "INTEGER")
        _ensure_column("trade_transactions", "box_size", "REAL")
        _ensure_column("trade_transactions", "box_count", "INTEGER")
        _ensure_column("trade_transactions", "shop_id", "TEXT")
        # `shop_name` turned out NOT to identify a terminal (2026-08-09: Pyro
        # Gateway and Seraphim both log `SCShop_Admin_lt_base_g`), so the name
        # row now records which shop id it was learned from and whether it has
        # since been seen belonging to more than one place.
        _ensure_column("shop_pois", "shop_id", "TEXT")
        _ensure_column("shop_pois", "ambiguous", "INTEGER NOT NULL DEFAULT 0")
        denorm_added = _ensure_column("listings", "sort_price", "REAL")
        denorm_added |= _ensure_column("listings", "offer_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column("listings", "attributes", "TEXT")
        _ensure_column("listings", "final_auec", "REAL")
        # Craft commissions (#25): the recipe id + who sources the materials
        # (requester | crafter | split) — commission-mode listings only.
        _ensure_column("listings", "blueprint_key", "TEXT")
        _ensure_column("listings", "materials", "TEXT")
        # Marketplace meetup handle (display only; ownership stays on seller_id).
        _ensure_column("listings", "seller_handle", "TEXT")
        # Availability + pickup point (2026-08 review B8): when/how the goods
        # can actually change hands — the #1 coordination question in-org.
        _ensure_column("listings", "availability", "TEXT")
        _ensure_column("listings", "pickup_poi", "TEXT")
        # Detail-view counter (competitor idea #6): the seller's reprice signal
        # ("34 views, no offers"). Counted server-side, shown to the seller only.
        _ensure_column("listings", "views", "INTEGER NOT NULL DEFAULT 0")
        # Directed commission (storefronts): only this member may quote it.
        _ensure_column("listings", "directed_to", "TEXT")
        # Index the board's sort column now that it's guaranteed to exist (see the
        # note in SCHEMA — it can't be created inside the schema script on upgrade).
        _conn.execute("CREATE INDEX IF NOT EXISTS listings_sort_price ON listings(sort_price)")
        _migrate_inventory_allocations()
        # Lot quality (#151): the game keeps Q1–1000 on every commodity and stacks
        # each value separately, so quality joins the holding key. Existing rows
        # stay NULL (= unrated). The key was only ever code-enforced; the UNIQUE
        # index goes on only once a scan proves no duplicates already exist.
        _ensure_column("inventory", "quality", "INTEGER")
        _migrate_inventory_lot_key()
        # The POI a holding's location was picked from (#48), so a pickup run can
        # route to it. NOT part of the lot key — the free-text location still is.
        _ensure_column("inventory", "location_poi_id", "INTEGER")
        # How much of a contribution has been handed over (#48 v2); 0 = not yet.
        _ensure_column("inventory_allocations", "delivered_qty", "REAL NOT NULL DEFAULT 0")
        if denorm_added:                        # only on the boot that adds the columns
            _backfill_listing_denorm()
        # Intelligence slice 1: when the last MAJOR revision landed (the feed's
        # "updated" time; minor edits don't resurface an entry), and the summary
        # in each revision so revert restores it too.
        _ensure_column("intel_entries", "revised_at", "TEXT")
        _ensure_column("intel_revisions", "summary", "TEXT")
        # Slice 2 (access + review). status gains 'in_review' (entries) and
        # 'pending' | 'approved' | 'rejected' | 'withdrawn' (revisions): a major
        # revision waiting for review is a revision row that isn't live yet.
        _ensure_column("intel_entries", "submitted_at", "TEXT")
        _ensure_column("intel_entries", "doctrine_at", "TEXT")
        _ensure_column("intel_entries", "doctrine_by", "TEXT")
        _ensure_column("intel_revisions", "approved_by", "TEXT")
        _ensure_column("intel_revisions", "approved_at", "TEXT")
        _ensure_column("intel_revisions", "base_rev", "INTEGER")     # pending: the rev it was written on
        _ensure_column("intel_revisions", "fields", "TEXT")          # pending: JSON activity/system/tags
        # Slice 3 (#50): a reference's last known name (a deleted target still
        # renders as a struck-out chip saying what it was), and each member's
        # "new since you looked" mark on the feed.
        _ensure_column("intel_links", "label", "TEXT")
        _ensure_column("members", "intel_feed_seen", "TEXT")
        # Slice 6 (Discord publishing): what each recorded post was (publish |
        # revise | push | nudge), and a submission's 📣 choices, held until a
        # reviewer approves it (the post goes out at approval).
        _ensure_column("intel_discord_posts", "what", "TEXT")
        _ensure_column("intel_entries", "announce", "TEXT")
        # Slice 8b (collections, watch, flag + hide). A hidden entry is kept but
        # admin-visible only (every list filters it in _intel_vis_sql); `seen_at`
        # is when a member last opened an entry (watch's "updated" marker), kept
        # apart from `rev`, which stays the explicit "I've read it"; an event's
        # required reading can be a whole collection.
        _ensure_column("intel_entries", "hidden_at", "TEXT")
        _ensure_column("intel_entries", "hidden_by", "TEXT")
        _ensure_column("intel_reads", "seen_at", "TEXT")
        _ensure_column("intel_flags", "resolution", "TEXT")
        _ensure_column("intel_flags", "member_name", "TEXT")
        _ensure_column("events", "reading_collection", "INTEGER")
        # Lock (admins + the lock roles): a locked entry is read-only for everyone
        # else. Logged in intel_mod_log as lock / unlock.
        _ensure_column("intel_entries", "locked_at", "TEXT")
        _ensure_column("intel_entries", "locked_by", "TEXT")
        _ensure_column("help_calls", "discord_msg", "TEXT")
        _ensure_column("help_calls", "discord_thread", "TEXT")
        _ensure_column("help_calls", "position", "TEXT")
        _ensure_column("help_calls", "place_auto", "INTEGER")
        _init_intel_search()
        _migrate_nyx1_frame()


def _init_intel_search() -> None:
    """Create the Intelligence full-text index if this SQLite has FTS5.

    A self-contained FTS5 table (it keeps its own copy of the text, keyed by
    rowid = intel_entries.id), written by the entry save path rather than by
    triggers: the indexed `tags` column is a join over intel_tags, which an
    external-content table can't express without a view, and the 'delete'
    command needs the exact old values. Visibility is NOT stored here — search
    joins intel_entries and filters by marking in SQL."""
    global INTEL_SEARCH
    try:
        _conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS intel_fts USING fts5("
            "title, summary, body, tags, tokenize='porter unicode61')")
        INTEL_SEARCH = "fts5"
    except sqlite3.OperationalError as e:
        INTEL_SEARCH = "like"
        log.warning("intel search: SQLite %s has no FTS5 (%s); falling back to "
                    "LIKE search", sqlite3.sqlite_version, e)


# Marks a `handle_key` that deliberately claims nothing: the row lost a
# case-collision to a DIFFERENT member's binding, so it keeps its PlayerID (and
# its captures) but not the name. Prefixed rather than appended, and with a
# LEADING SPACE: a real key is `handle.strip().casefold()`, so it can never
# start with whitespace — the two namespaces cannot overlap whatever a member
# types into --handle. (A NUL separator would also be unique, but SQLite's
# string functions terminate at it, so the value can't be read back or grepped.)
ORPHAN_KEY_PREFIX = " #dup:"


def orphan_key(handle_key: str, player_id: int) -> str:
    return f"{ORPHAN_KEY_PREFIX}{player_id}:{handle_key}"


def _handle_fold(handle: str | None) -> str:
    """Case-folded identity of an in-game handle. Mirrors app.handle_key — kept
    here too so the migration doesn't import the app module."""
    return (handle or "").strip().casefold()


def _migrate_handle_case() -> None:
    """Backfill `handle_key` and collapse handles that differ only in casing.

    In-game handles are unique case-insensitively in RSI's own account system,
    so `Bolvangar` and `bolvangar` are never two different players — but this
    registry keyed on the raw reported string. A member who typo'd the casing
    into their watcher got a second PlayerID, splitting their captures; a
    different member could also register the variant and hold a visually
    identical name. Folding the key fixes both, and this collapses the rows
    already created before it did.

    Survivor rules, in order: a bound row beats an unbound one; among rows bound
    to the SAME member (and among all-unbound groups) the earliest-seen wins.
    Rows bound to DIFFERENT members are never merged automatically — that would
    silently move one person's contributions onto another's PlayerID, and it is
    unrecoverable. The earliest binding keeps the name (the same first-come rule
    the whole binding model uses) and the rest are parked as *orphans*: rows
    that keep their PlayerID and every capture attributed to it, but no longer
    claim the name. An admin resolves those explicitly via merge_handles.

    Idempotent: after it runs, every row has a key and no two claim the same one."""
    if not _conn.execute(
            "SELECT 1 FROM handles WHERE handle_key IS NULL LIMIT 1").fetchone():
        return
    groups: dict[str, list[dict]] = {}
    for r in _conn.execute("SELECT * FROM handles").fetchall():
        groups.setdefault(_handle_fold(r["handle"]), []).append(dict(r))

    def _age(row):
        # Earliest first_seen wins; a NULL stamp (pre-registry rows) sorts last,
        # then lowest PlayerID as a stable tiebreak.
        return (row["first_seen"] is None, row["first_seen"] or "", row["player_id"])

    merged = orphaned = 0
    for key, rows in groups.items():
        if len(rows) > 1:
            bound = sorted((r for r in rows if r["discord_id"]), key=_age)
            owners = {r["discord_id"] for r in bound}
            winner = bound[0] if bound else sorted(rows, key=_age)[0]
            for loser in rows:
                if loser["player_id"] == winner["player_id"]:
                    continue
                if loser["discord_id"] and len(owners) > 1:
                    # Contested by a different member — park it, don't move data.
                    _conn.execute(
                        "UPDATE handles SET handle_key=? WHERE player_id=?",
                        (orphan_key(key, loser["player_id"]), loser["player_id"]))
                    orphaned += 1
                    print(f"[sc-nav] handle {loser['handle']!r} collides with "
                          f"{winner['handle']!r} but is bound to a different "
                          f"member — parked for an admin merge")
                    continue
                _merge_handle_rows(loser["player_id"], winner["player_id"],
                                   winner["handle"])
                merged += 1
        else:
            winner = rows[0]
        _conn.execute("UPDATE handles SET handle_key=? WHERE player_id=?",
                      (key, winner["player_id"]))
    if merged or orphaned:
        print(f"[sc-nav] handle case migration: {merged} duplicate(s) merged, "
              f"{orphaned} parked for review")


def _merge_handle_rows(from_player_id: int, into_player_id: int,
                       into_handle: str | None) -> dict:
    """Re-attribute one PlayerID's contributions onto another, then drop its row.

    The PlayerID lands as `owner_id` in exactly two tables — custom_pois and
    observations. Every other member-owned table keys on the Discord id, which a
    merge doesn't touch. Caller holds `_lock` + the transaction."""
    counts = {}
    for table in ("custom_pois", "observations"):
        counts[table] = _conn.execute(
            f"UPDATE {table} SET owner_id=?, owner_handle=? WHERE owner_id=?",
            (into_player_id, into_handle, from_player_id)).rowcount
    counts["handles"] = _conn.execute(
        "DELETE FROM handles WHERE player_id=?", (from_player_id,)).rowcount
    return counts


# Nyx I's rotation offset (poi/containers.json RotationAdjustmentX), degrees.
# Until 2026-12 the record carried 0: our own zero, measured before anyone knew
# the game's surface frame. The 5.0 game files then gave a planet-local position
# for a site we had stood on (Covalex Main Site J6IT41), which puts the game's
# frame 117.38 degrees of longitude from ours; with this offset our fixes land
# ~50 m from that site. A body-local point saved under the old zero is the same
# place under the new one after turning it by MINUS this angle about z.
NYX1_FRAME_OFFSET_DEG = 117.37874734
_NYX1_FRAME_FLAG = "nyx1_frame_offset"


def _migrate_nyx1_frame() -> None:
    """Turn stored Nyx I body-local points into the game's surface frame.

    Runs once (meta flag), in the release that also changes the container
    record, so a row is converted exactly when the frame it was saved in stops
    being the one the server computes in. Only `local_km` and `longitude` move:
    latitude, height and distance from the centre don't depend on the zero.
    A fresh DB has no rows and just takes the flag."""
    if _conn.execute("SELECT 1 FROM meta WHERE key=?", (_NYX1_FRAME_FLAG,)).fetchone():
        return
    a = math.radians(-NYX1_FRAME_OFFSET_DEG)
    cos_a, sin_a = math.cos(a), math.sin(a)
    for table in ("custom_pois", "observations"):
        rows = _conn.execute(
            f"SELECT id, local_km FROM {table} WHERE system='Nyx' "
            "AND lower(container)='nyx1' AND local_km IS NOT NULL").fetchall()
        for r in rows:
            try:
                x, y, z = (float(v) for v in json.loads(r["local_km"]))
            except (TypeError, ValueError):
                continue
            nx, ny = x * cos_a - y * sin_a, x * sin_a + y * cos_a
            # same convention as nav_core.latlon_from_local
            lon = math.degrees(math.atan2(ny, nx)) % 360.0 - 180.0
            _conn.execute(
                f"UPDATE {table} SET local_km=?, longitude=? WHERE id=?",
                (json.dumps([nx, ny, z]), lon, r["id"]))
        if rows:
            print(f"[sc-nav] Nyx I frame: turned {len(rows)} {table} row(s) "
                  f"by -{NYX1_FRAME_OFFSET_DEG} deg")
    _conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES (?,?)",
                  (_NYX1_FRAME_FLAG, str(NYX1_FRAME_OFFSET_DEG)))


def _migrate_inventory_allocations() -> None:
    """Convert legacy goal-tagged inventory rows into the allocation model.

    The pre-v1.1 ledger stored a goal contribution as a *separate* inventory row
    with `goal_id` set, which double-counted against the org rollup and had no
    link to the holding it came from. Convert each such row into a plain holding
    (clear `goal_id`) plus one allocation of its full quantity against that goal.
    Idempotent: after it runs no goal-tagged inventory rows remain to convert."""
    rows = _conn.execute(
        "SELECT id, goal_id, qty, updated_at FROM inventory "
        "WHERE goal_id IS NOT NULL").fetchall()
    for r in rows:
        _conn.execute(
            "INSERT INTO inventory_allocations "
            "(inventory_id, goal_id, qty, created_at, updated_at) VALUES (?,?,?,?,?)",
            (r["id"], r["goal_id"], r["qty"], r["updated_at"], r["updated_at"]))
        _conn.execute("UPDATE inventory SET goal_id=NULL WHERE id=?", (r["id"],))


# The holding key (#151). `goal_id` is always NULL post-v1.1 so it's not part of
# it; NULLs are folded to sentinels because SQLite treats them as distinct in a
# UNIQUE index, which would let two unrated lots at the same place coexist.
_INV_LOT_KEY_SQL = "owner_id, item_id, COALESCE(location,''), COALESCE(quality,-1)"


def _migrate_inventory_lot_key() -> None:
    """Enforce one row per (owner, item, location, quality) with a UNIQUE index.

    The key was code-enforced only, so a silent duplicate may already exist on
    an old DB. Summing two rows without a person looking is the one
    irreversible move here, so collisions are LOGGED with their ids and left
    for an admin; the index is created only when the scan is clean (and the
    boot after the clean-up picks it up — idempotent)."""
    dupes = _conn.execute(
        f"SELECT {_INV_LOT_KEY_SQL}, GROUP_CONCAT(id) AS ids FROM inventory "
        f"GROUP BY {_INV_LOT_KEY_SQL} HAVING COUNT(*) > 1").fetchall()
    if dupes:
        for d in dupes:
            print(f"[sc-nav] inventory lot key collision: owner {d[0]} item {d[1]!r} "
                  f"location {d[2]!r} quality {d[3]} -> rows {d['ids']} "
                  "(merge or delete by hand; unique index deferred)")
        return
    _conn.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS inventory_lot ON inventory({_INV_LOT_KEY_SQL})")


def _ensure_column(table: str, column: str, decl: str) -> bool:
    """Add a column to an existing table if it's missing. Returns True when it
    actually added it (i.e. this is the migration boot), so a caller can run a
    one-time backfill only when the column was just introduced."""
    cols = {r["name"] for r in _conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        _conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        return True
    return False


def _j(v):
    return json.dumps(v) if v is not None else None


def _u(s):
    return json.loads(s) if s else None


# --- custom POIs -----------------------------------------------------------

_CUSTOM_COLS = ("id", "name", "system", "container", "type", "local_km",
                "global_m", "latitude", "longitude", "height_m", "qt_marker",
                "owner_id", "owner_handle", "note", "private")


def _custom_row_to_dict(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "name": r["name"], "system": r["system"],
        "container": r["container"], "type": r["type"],
        "local_km": _u(r["local_km"]), "global_m": _u(r["global_m"]),
        "latitude": r["latitude"], "longitude": r["longitude"],
        "height_m": r["height_m"], "qt_marker": bool(r["qt_marker"]),
        "owner_id": r["owner_id"], "owner_handle": r["owner_handle"],
        "note": r["note"], "private": bool(r["private"]),
        "survey": _u(r["survey"]),
        "created": r["created"],
    }


def add_custom_poi(d: dict) -> None:
    with _lock, _conn:
        _conn.execute(
            "INSERT OR REPLACE INTO custom_pois "
            "(id,name,system,container,type,local_km,global_m,latitude,longitude,"
            "height_m,qt_marker,owner_id,owner_handle,note,private,survey,created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d["id"], d.get("name"), d.get("system"), d.get("container"),
             d.get("type"), _j(d.get("local_km")), _j(d.get("global_m")),
             d.get("latitude"), d.get("longitude"), d.get("height_m"),
             1 if d.get("qt_marker") else 0, d.get("owner_id"), d.get("owner_handle"),
             d.get("note"), 1 if d.get("private") else 0,
             _j(d.get("survey")), d.get("created")),
        )


def clear_survey_pois(system: str) -> list[int]:
    """Delete every survey mark in `system` (admin patch-reset, #36). Returns
    the deleted ids so the caller can evict them from the live nav."""
    with _lock, _conn:
        rows = _conn.execute(
            "SELECT id FROM custom_pois WHERE type='survey' AND system=?",
            (system,)).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            _conn.execute(
                "DELETE FROM custom_pois WHERE type='survey' AND system=?",
                (system,))
    return ids


def _coords_finite(d: dict) -> bool:
    """False for a POI carrying NaN/Infinity coordinates.

    Such a row can never be serialized again (JSONResponse uses
    allow_nan=False), so one poisoned POI used to 500 the shared list for the
    whole org on every read — and reloaded from SQLite after a restart. The
    schema edge now rejects non-finite positions (`PositionIn`), so this is the
    recovery half: a row written before that fix is skipped rather than allowed
    to keep breaking the endpoint."""
    for key in ("local_km", "global_m"):
        v = d.get(key)
        if isinstance(v, (list, tuple)) and not all(
                isinstance(c, (int, float)) and math.isfinite(c) for c in v):
            return False
    return all(v is None or math.isfinite(v)
               for v in (d.get("latitude"), d.get("longitude"), d.get("height_m"))
               if isinstance(v, (int, float)) or v is None)


def list_custom_pois() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM custom_pois").fetchall()
    out, skipped = [], 0
    for r in rows:
        d = _custom_row_to_dict(r)
        if _coords_finite(d):
            out.append(d)
        else:
            skipped += 1
    if skipped:
        print(f"[sc-nav] skipped {skipped} custom POI(s) with non-finite "
              f"coordinates (unroutable + unserializable)")
    return out


# --- named survey zones (#36.1) --------------------------------------------


ZONE_KINDS = ("deep", "surface")


def _zone_kind_sql(kind: str | None) -> str:
    """The WHERE fragment selecting one zone kind, or "" for both.

    A zone's kind is DERIVED from `body`, never stored (#37.1 §2.4): NULL is a
    deep-space belt zone (#36.1), a container name is a surface zone. One less
    column that can disagree with itself.
    """
    if kind == "deep":
        return " AND body IS NULL"
    if kind == "surface":
        return " AND body IS NOT NULL"
    return ""


def list_survey_zones(system: str | None = None, kind: str | None = None,
                      body: str | None = None) -> list[dict]:
    """Every survey zone (org-shared), optionally scoped to one system, kind
    and/or body.

    **`kind` is not optional for belt callers** (#37.1 §7). Every reader that
    predates surface zones expects deep-space rows and hands what it gets to
    `survey_zones_state`, which emits `{kind:"zone", marks:0, status:"empty"}`
    for anything with no tagged marks — so an unfiltered read renders a phantom
    "Iron Ridge — empty, 0 marks" beside the real surface row in ATLAS, the
    export and Intel. Belt callers pass kind="deep".
    """
    sql = "SELECT * FROM survey_zones WHERE 1=1"
    args: list = []
    if system is not None:
        sql += " AND system=?"
        args.append(system)
    if body is not None:
        sql += " AND body=?"
        args.append(body)
    sql += _zone_kind_sql(kind) + " ORDER BY id"
    with _lock:
        rows = _conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def get_survey_zone(zone_id: int) -> dict | None:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM survey_zones WHERE id=?", (zone_id,)).fetchone()
    return dict(row) if row else None


def create_survey_zone(slug: str, name: str, system: str, created_by, owner_handle,
                       created: float, body: str | None = None,
                       center_lat: float | None = None, center_lon: float | None = None,
                       radius_m: float | None = None) -> int:
    """Create a zone; raises sqlite3.IntegrityError on a duplicate (system, slug)
    so the caller can 409.

    Passing `body` makes it a surface zone (#37.1): the anchor is declared, and
    everything inside it stays derived. Omitting it is the #36.1 deep-space
    zone, unchanged.
    """
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO survey_zones (slug, name, system, created_by, owner_handle, "
            "created, body, center_lat, center_lon, radius_m) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (slug, name, system, str(created_by) if created_by is not None else None,
             owner_handle, created, body, center_lat, center_lon, radius_m))
    return cur.lastrowid


def update_survey_zone(zone_id: int, name: str | None = None, slug: str | None = None,
                       closed: bool | None = None, radius_m: float | None = None) -> bool:
    sets, args = [], []
    if name is not None:
        sets.append("name=?"); args.append(name)
    if slug is not None:
        sets.append("slug=?"); args.append(slug)
    if closed is not None:
        sets.append("closed=?"); args.append(1 if closed else 0)
    if radius_m is not None:
        sets.append("radius_m=?"); args.append(float(radius_m))
    if not sets:
        return False
    args.append(zone_id)
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE survey_zones SET {', '.join(sets)} WHERE id=?", args)
    return cur.rowcount > 0


def delete_survey_zone(zone_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM survey_zones WHERE id=?", (zone_id,))
    return cur.rowcount > 0


# The columns a restore has to put back, in the order the INSERT writes them.
# `id` leads on purpose: the deleted zone's marks are re-tagged by that id and
# members' active-zone prefs name it, so an undo that minted a new id would
# restore a zone nobody was filing into.
_ZONE_COLS = ("id", "slug", "name", "system", "created_by", "owner_handle",
              "created", "closed", "body", "center_lat", "center_lon", "radius_m")


def restore_survey_zone(row: dict) -> int:
    """Re-insert a deleted zone verbatim, original id and all (the undo behind
    `POST /api/halo/survey/zones/{id}/restore`).

    Raises sqlite3.IntegrityError if the id or the (system, slug) pair has been
    taken since the delete — SQLite hands a fresh zone `max(rowid)+1`, so the
    deleted id is exactly the one the next zone created in this org gets. The
    caller turns that into a 409 rather than silently landing the marks on
    someone else's row.
    """
    cols = ",".join(_ZONE_COLS)
    qs = ",".join("?" * len(_ZONE_COLS))
    vals = [row.get(c) for c in _ZONE_COLS]
    with _lock, _conn:
        _conn.execute(f"INSERT INTO survey_zones ({cols}) VALUES ({qs})", vals)
    return int(row["id"])


def clear_survey_zones(system: str, kind: str | None = "deep") -> list[int]:
    """Delete a system's zones of one kind (admin patch-reset alongside the
    marks). Returns the deleted ids so the caller can untag any live marks + prefs.

    **Defaults to deep-space only, and that default is load-bearing** (#37.1 §9).
    The admin reset exists to clear a *belt* after a game patch, and it is gated
    on `nav.belts`. Before surface zones it deleted every row in the system,
    which would now take every named moon zone with it — unrelated work, by a
    different set of people, with no warning. Pass kind=None only to wipe both
    deliberately.
    """
    where = "system=?" + _zone_kind_sql(kind)
    with _lock, _conn:
        rows = _conn.execute(
            f"SELECT id FROM survey_zones WHERE {where}", (system,)).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            _conn.execute(f"DELETE FROM survey_zones WHERE {where}", (system,))
    return ids


def next_custom_poi_id() -> int:
    with _lock:
        row = _conn.execute(
            "SELECT COALESCE(MAX(id), ?) FROM custom_pois", (CUSTOM_ID_START - 1,)
        ).fetchone()
    return row[0] + 1


def delete_custom_poi(poi_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM custom_pois WHERE id=?", (poi_id,))
    return cur.rowcount > 0


def update_custom_poi_note(poi_id: int, note: str | None) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE custom_pois SET note=? WHERE id=?", (note, poi_id)
        )
    return cur.rowcount > 0


def update_custom_poi_private(poi_id: int, private: bool) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE custom_pois SET private=? WHERE id=?",
            (1 if private else 0, poi_id),
        )
    return cur.rowcount > 0


# --- poi overrides (admin quality control) ---------------------------------


def _override_row_to_dict(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "key": r["key"], "system": r["system"],
        "name": r["name"], "name_key": r["name_key"],
        "bad": bool(r["bad"]),
        "qt_override": None if r["qt_override"] is None else int(r["qt_override"]),
        "admin_id": r["admin_id"], "admin_handle": r["admin_handle"],
        "note": r["note"], "updated_at": r["updated_at"],
    }


def list_poi_overrides() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM poi_overrides ORDER BY id").fetchall()
    return [_override_row_to_dict(r) for r in rows]


def set_poi_override(d: dict) -> None:
    """Upsert one override by its stable `key`. `qt_override` is None|0|1."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO poi_overrides "
            "(key,system,name,name_key,bad,qt_override,admin_id,admin_handle,note,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "system=excluded.system, name=excluded.name, name_key=excluded.name_key, "
            "bad=excluded.bad, qt_override=excluded.qt_override, "
            "admin_id=excluded.admin_id, admin_handle=excluded.admin_handle, "
            "note=excluded.note, updated_at=excluded.updated_at",
            (d["key"], d.get("system"), d.get("name"), d.get("name_key"),
             1 if d.get("bad") else 0,
             None if d.get("qt_override") is None else int(d["qt_override"]),
             d.get("admin_id"), d.get("admin_handle"), d.get("note"),
             d.get("updated_at")),
        )


def delete_poi_override(override_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM poi_overrides WHERE id=?", (override_id,))
    return cur.rowcount > 0


def delete_poi_override_by_key(key: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM poi_overrides WHERE key=?", (key,))
    return cur.rowcount > 0


# --- observations ----------------------------------------------------------


def _obs_row_to_dict(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "category": r["category"], "system": r["system"],
        "container": r["container"], "local_km": _u(r["local_km"]),
        "global_m": _u(r["global_m"]), "latitude": r["latitude"],
        "longitude": r["longitude"], "height_m": r["height_m"],
        "biome": r["biome"], "note": r["note"], "owner_id": r["owner_id"],
        "owner_handle": r["owner_handle"], "observed_at": r["observed_at"],
        "shard_id": r["shard_id"],
        "game_build": r["game_build"],
        "data": _u(r["data"]) or {},
    }


def add_observation(d: dict) -> None:
    with _lock, _conn:
        _conn.execute(
            "INSERT OR REPLACE INTO observations "
            "(id,category,system,container,local_km,global_m,latitude,longitude,"
            "height_m,biome,note,owner_id,owner_handle,observed_at,shard_id,game_build,"
            "data) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d["id"], d.get("category"), d.get("system"), d.get("container"),
             _j(d.get("local_km")), _j(d.get("global_m")), d.get("latitude"),
             d.get("longitude"), d.get("height_m"), d.get("biome"), d.get("note"),
             d.get("owner_id"), d.get("owner_handle"), d.get("observed_at"),
             d.get("shard_id"), d.get("game_build"), _j(d.get("data") or {})),
        )


def list_observations() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM observations").fetchall()
    return [_obs_row_to_dict(r) for r in rows]


def next_observation_id() -> int:
    with _lock:
        row = _conn.execute(
            "SELECT COALESCE(MAX(id), ?) FROM observations", (OBSERVATION_ID_START - 1,)
        ).fetchone()
    return row[0] + 1


def delete_observation(obs_id: int) -> bool:
    with _lock, _conn:
        _conn.execute("DELETE FROM observation_pins WHERE obs_id=?", (obs_id,))
        cur = _conn.execute("DELETE FROM observations WHERE id=?", (obs_id,))
    return cur.rowcount > 0


def clear_observations() -> int:
    """Wipe every resource/wildlife/harvestable sighting (admin 'clear resource
    statistics'). Custom POIs and QT markers live in their own tables and are
    untouched. Returns the number of rows removed."""
    with _lock, _conn:
        _conn.execute("DELETE FROM observation_pins")
        cur = _conn.execute("DELETE FROM observations")
    return cur.rowcount


# --- observation pins (personal navigation bookmarks) ----------------------


def list_observation_pins(member_id: str) -> list[int]:
    """Observation ids this member has pinned (for their NEARBY bookmarks)."""
    with _lock:
        rows = _conn.execute(
            "SELECT obs_id FROM observation_pins WHERE member_id=?", (str(member_id),)
        ).fetchall()
    return [r[0] for r in rows]


def pin_observation(member_id: str, obs_id: int, created: str) -> None:
    with _lock, _conn:
        _conn.execute(
            "INSERT OR IGNORE INTO observation_pins (member_id,obs_id,created) "
            "VALUES (?,?,?)",
            (str(member_id), obs_id, created),
        )


def unpin_observation(member_id: str, obs_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM observation_pins WHERE member_id=? AND obs_id=?",
            (str(member_id), obs_id),
        )
    return cur.rowcount > 0


# --- handles ---------------------------------------------------------------


def all_handles() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM handles").fetchall()
    return [dict(r) for r in rows]


def upsert_handle(entry: dict) -> None:
    """Upsert by PlayerID. Deliberately NOT `INSERT OR REPLACE`: that resolves a
    UNIQUE conflict by DELETING the incumbent, so a bug that wrote a duplicate
    handle_key would quietly destroy the binding it collided with (and orphan
    every capture attributed to it). Conflicting on player_id alone means a
    duplicate name raises IntegrityError instead — callers that can legitimately
    hit one, like the legacy JSON import, already catch it."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO handles "
            "(player_id,handle,handle_key,first_seen,last_seen,discord_id) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(player_id) DO UPDATE SET "
            "  handle=excluded.handle, handle_key=excluded.handle_key, "
            "  first_seen=excluded.first_seen, last_seen=excluded.last_seen, "
            "  discord_id=excluded.discord_id",
            (entry["player_id"], entry["handle"],
             entry.get("handle_key") or _handle_fold(entry["handle"]),
             entry.get("first_seen"), entry.get("last_seen"),
             entry.get("discord_id")),
        )


def merge_handles(from_player_id: int, into_player_id: int,
                  into_handle: str | None) -> dict:
    """Fold one PlayerID into another (admin surgery; see _merge_handle_rows).

    Used for the two cases folding can't resolve on its own: a case collision
    between two different members' bindings, and a genuine rename ("Bolvangar"
    -> "Bolvangar1") where one member ended up with two PlayerIDs. Irreversible
    — the losing row is deleted and its captures now read as the winner's."""
    with _lock, _conn:
        return _merge_handle_rows(from_player_id, into_player_id, into_handle)


def set_handle_owner(player_id: int, discord_id: str | None) -> bool:
    """Re-point (or clear) a handle's owning member. Admin-only surgery: the
    normal binding path is trust-on-first-use and deliberately never transfers,
    so a handle stuck on a dead/wrong account can only be freed from here.
    Clearing leaves the PlayerID — and therefore every capture attributed to it —
    intact; only the Discord link drops."""
    with _lock, _conn:
        cur = _conn.execute("UPDATE handles SET discord_id=? WHERE player_id=?",
                            (discord_id, player_id))
    return cur.rowcount > 0


# --- members (Discord identity directory) ----------------------------------


def upsert_member(profile: dict) -> None:
    """Persist the Discord-side identity captured at login. Stamps `first_login`
    once (kept on re-login via COALESCE) and refreshes name fields + `last_login`
    every time. Never touches `primary_handle`/`directory_opt_out` — those are the
    member's own choices, set through their dedicated setters."""
    did = str(profile["id"])
    now = profile.get("now")
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, username, display_name, guild_nick, "
            "first_login, last_login, discord_roles) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET "
            "  username=excluded.username, display_name=excluded.display_name, "
            "  guild_nick=excluded.guild_nick, "
            "  first_login=COALESCE(members.first_login, excluded.first_login), "
            "  last_login=excluded.last_login, discord_roles=excluded.discord_roles",
            (did, profile.get("username"), profile.get("display_name"),
             profile.get("guild_nick"), now, now, json.dumps(sorted(profile.get("roles") or []))),
        )


def get_member(discord_id: str) -> dict | None:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM members WHERE discord_id=?", (str(discord_id),)).fetchone()
    return dict(row) if row else None


def all_members() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM members").fetchall()
    return [dict(r) for r in rows]


def set_primary_handle(discord_id: str, handle: str | None) -> None:
    """Set (or clear) a member's chosen display handle. The caller validates that
    `handle` is one the member actually owns; this just stores it, creating a stub
    member row if they somehow have none yet (deletion-then-reuse edge)."""
    did = str(discord_id)
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, primary_handle) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET primary_handle=excluded.primary_handle",
            (did, handle))


def set_member_note(discord_id: str, column: str, text: str | None) -> None:
    """Set one of the member free-text profile columns (availability_note /
    crafter_note). Column name is code-supplied, never user input."""
    assert column in ("availability_note", "crafter_note")
    with _lock, _conn:
        _conn.execute(
            f"INSERT INTO members (discord_id, {column}) VALUES (?,?) "
            f"ON CONFLICT(discord_id) DO UPDATE SET {column}=excluded.{column}",
            (str(discord_id), text))


def list_crafter_storefronts(blueprint_key: str | None = None) -> list[dict]:
    """Members with a crafter storefront (a non-empty crafter_note): their note
    + blueprint-library size, biggest library first. `blueprint_key` narrows to
    storefronts whose library holds that recipe ("who can build me an X?")."""
    sql = ("SELECT m.discord_id, m.crafter_note, "
           "(SELECT COUNT(*) FROM member_blueprints b WHERE b.member_id=m.discord_id) AS bp_count "
           "FROM members m WHERE m.crafter_note IS NOT NULL AND m.crafter_note != ''")
    params: list = []
    if blueprint_key:
        sql += (" AND EXISTS (SELECT 1 FROM member_blueprints b2 "
                "WHERE b2.member_id=m.discord_id AND b2.blueprint_key=?)")
        params.append(blueprint_key)
    sql += " ORDER BY bp_count DESC, m.discord_id"
    with _lock:
        rows = _conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def set_notify_opt_out(discord_id: str, opt_out: bool) -> None:
    """Member preference: never @-ping me on Discord (channel messages still
    mention my name in text — I'm just not in allowed_mentions)."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, notify_opt_out) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET notify_opt_out=excluded.notify_opt_out",
            (str(discord_id), 1 if opt_out else 0),
        )


def set_help_muted(discord_id: str, muted: bool) -> None:
    """Member preference: hide the site-wide call-for-help banner (#52)."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, help_muted) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET help_muted=excluded.help_muted",
            (str(discord_id), 1 if muted else 0),
        )


def set_access_revoked(discord_id: str, ts: float) -> None:
    """Stamp (or clear, with ts=0) a member's access-revocation time.

    Every session issued before `ts` stops being honored, so this is the
    off-boarding switch for someone who's been removed from the org. Keeping a
    timestamp rather than a boolean means re-admitting them is just a fresh
    login — their new session is issued after the stamp and passes."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, access_revoked_at) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET access_revoked_at=excluded.access_revoked_at",
            (str(discord_id), float(ts)),
        )


def all_access_revocations() -> dict[str, float]:
    """Every revoked member -> when. Loaded once at startup into the in-memory
    mirror the per-request check reads (app.revoked_access)."""
    with _lock:
        rows = _conn.execute(
            "SELECT discord_id, access_revoked_at FROM members "
            "WHERE access_revoked_at > 0").fetchall()
    return {r["discord_id"]: float(r["access_revoked_at"]) for r in rows}


def notify_opted_out(ids) -> set:
    """Which of these members have opted out of Discord @-pings."""
    ids = [str(i) for i in ids if i]
    if not ids:
        return set()
    q = ",".join("?" * len(ids))
    with _lock:
        rows = _conn.execute(
            f"SELECT discord_id FROM members WHERE notify_opt_out=1 "
            f"AND discord_id IN ({q})", ids).fetchall()
    return {r["discord_id"] for r in rows}


def set_directory_opt_out(discord_id: str, opt_out: bool) -> None:
    did = str(discord_id)
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, directory_opt_out) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET directory_opt_out=excluded.directory_opt_out",
            (did, 1 if opt_out else 0))


def set_online_prefs(discord_id: str, status: str, activity: str | None,
                     appear_offline: bool) -> None:
    """Persist a member's who's-online prefs (#19 step 2) so they survive a
    reconnect. Creates a stub member row if none exists yet (deletion-then-reuse
    edge), mirroring the other member-pref setters."""
    did = str(discord_id)
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, online_status, online_activity, appear_offline) "
            "VALUES (?,?,?,?) ON CONFLICT(discord_id) DO UPDATE SET "
            "  online_status=excluded.online_status, "
            "  online_activity=excluded.online_activity, "
            "  appear_offline=excluded.appear_offline",
            (did, status, activity, 1 if appear_offline else 0))


def set_member_playstyles(discord_id: str, tags: list[str]) -> None:
    """Persist a member's declared playstyle tags (#30) as a JSON list; an empty
    list clears back to NULL. Creates a stub member row if none exists yet
    (deletion-then-reuse edge), mirroring the other member-pref setters."""
    did = str(discord_id)
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, playstyle_tags) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET playstyle_tags=excluded.playstyle_tags",
            (did, json.dumps(tags) if tags else None))


def set_member_active_survey_zone(discord_id: str, zone_id: int | None) -> None:
    """Persist which survey zone (#36.1) a member is actively feeding — the tag
    stamped onto their next ⛏ marks. NULL clears it ("stop surveying"). Creates a
    stub member row if none exists, like the other member-pref setters."""
    did = str(discord_id)
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO members (discord_id, active_survey_zone) VALUES (?,?) "
            "ON CONFLICT(discord_id) DO UPDATE SET active_survey_zone=excluded.active_survey_zone",
            (did, zone_id))


def clear_active_survey_zone(zone_ids) -> list[str]:
    """Un-set the active-zone pref of every member currently feeding one of
    `zone_ids` — called when a zone is deleted so /api/me stops naming a zone
    that no longer exists. Returns the affected discord_ids so the in-memory
    member mirror can be healed to match."""
    ids = [int(z) for z in zone_ids]
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    with _lock, _conn:
        rows = _conn.execute(
            f"SELECT discord_id FROM members WHERE active_survey_zone IN ({q})",
            ids).fetchall()
        dids = [r["discord_id"] for r in rows]
        if dids:
            _conn.execute(
                f"UPDATE members SET active_survey_zone=NULL "
                f"WHERE active_survey_zone IN ({q})", ids)
    return dids


# --- watcher tokens --------------------------------------------------------


def all_tokens() -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM watcher_tokens").fetchall()
    return [dict(r) for r in rows]


def add_token(t: dict) -> None:
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO watcher_tokens (id,hash,discord_id,display_name,label,created,last_used) "
            "VALUES (?,?,?,?,?,?,?)",
            (t["id"], t["hash"], t["discord_id"], t.get("display_name"),
             t.get("label"), t.get("created"), t.get("last_used")),
        )


def delete_token(token_id: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM watcher_tokens WHERE id=?", (token_id,))
    return cur.rowcount > 0


# --- calendar feeds (per member) -------------------------------------------


def get_calendar_feed(discord_id: str) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM calendar_feeds WHERE discord_id=?",
                            (str(discord_id),)).fetchone()
    return dict(row) if row else None


def calendar_feed_by_hash(h: str) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM calendar_feeds WHERE hash=?", (h,)).fetchone()
    return dict(row) if row else None


def set_calendar_feed(discord_id: str, h: str, scope: str, created: str) -> None:
    """Create or REPLACE a member's feed — a new link kills the old one."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO calendar_feeds (discord_id, hash, scope, created, last_used) "
            "VALUES (?,?,?,?,NULL) ON CONFLICT(discord_id) DO UPDATE SET "
            "hash=excluded.hash, scope=excluded.scope, created=excluded.created, "
            "last_used=NULL", (str(discord_id), h, scope, created))


def set_calendar_feed_scope(discord_id: str, scope: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute("UPDATE calendar_feeds SET scope=? WHERE discord_id=?",
                            (scope, str(discord_id)))
    return cur.rowcount > 0


def touch_calendar_feed(discord_id: str, ts: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE calendar_feeds SET last_used=? WHERE discord_id=?",
                      (ts, str(discord_id)))


def delete_calendar_feed(discord_id: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM calendar_feeds WHERE discord_id=?",
                            (str(discord_id),))
    return cur.rowcount > 0


def delete_all_calendar_feeds() -> int:
    with _lock, _conn:
        return _conn.execute("DELETE FROM calendar_feeds").rowcount


def count_calendar_feeds() -> int:
    with _lock:
        return _conn.execute("SELECT COUNT(*) FROM calendar_feeds").fetchone()[0]


def calendar_events(discord_id: str | None, since_iso: str, limit: int = 500) -> list[dict]:
    """Events for a calendar feed: everything starting at/after `since_iso`
    (any status — a cancelled one rides along as STATUS:CANCELLED), soonest
    first. `discord_id` narrows to the member's own: ones they organize or
    have a live (going/maybe) signup on; None = every org event. Quick ops
    live in `operations`, not here, so ad-hoc runs never reach a calendar."""
    if discord_id is None:
        sql, args = "SELECT * FROM events WHERE start_at >= ?", [since_iso]
    else:
        sql = ("SELECT * FROM events WHERE start_at >= ? AND (organizer_id=? OR id IN "
               "(SELECT event_id FROM event_signups WHERE discord_id=? "
               "AND status IN ('going','maybe')))")
        args = [since_iso, str(discord_id), str(discord_id)]
    with _lock:
        rows = _conn.execute(sql + " ORDER BY start_at ASC LIMIT ?", (*args, limit)).fetchall()
    return [_event_row_to_dict(r) for r in rows]


# --- cargo-planner ship prefs (per member) ---------------------------------


def list_user_ships(discord_id: str) -> list[dict]:
    """A member's saved ships, most-recently-used first."""
    with _lock:
        rows = _conn.execute(
            "SELECT name, usable_scu, last_used FROM user_ships WHERE discord_id=? "
            "ORDER BY last_used DESC, name",
            (str(discord_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_user_ship(discord_id: str, name: str, usable_scu: float, last_used: str) -> None:
    """Remember (or update) a member's usable-SCU for a ship and stamp last_used."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO user_ships (discord_id, name, usable_scu, last_used) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(discord_id, name) DO UPDATE SET "
            "usable_scu=excluded.usable_scu, last_used=excluded.last_used",
            (str(discord_id), name, usable_scu, last_used),
        )


def delete_user_ship(discord_id: str, name: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM user_ships WHERE discord_id=? AND name=?",
            (str(discord_id), name),
        )
    return cur.rowcount > 0


# --- cargo-planner runs (per member) ---------------------------------------


def get_active_run(discord_id: str) -> dict | None:
    """The member's in-progress run as the parsed blob (with the row id), or
    None. At most one active run exists per member."""
    with _lock:
        row = _conn.execute(
            "SELECT id, ship, started_at, data FROM runs "
            "WHERE discord_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (str(discord_id),),
        ).fetchone()
    if row is None:
        return None
    run = _u(row["data"]) or {}
    run["id"] = row["id"]
    return run


def start_run(discord_id: str, ship: str | None, started_at: str, run: dict) -> int:
    """Persist a fresh active run, abandoning any prior active one (a member runs
    one route at a time). Returns the new run id."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE runs SET status='abandoned' WHERE discord_id=? AND status='active'",
            (str(discord_id),),
        )
        cur = _conn.execute(
            "INSERT INTO runs (discord_id, status, ship, started_at, data) "
            "VALUES (?, 'active', ?, ?, ?)",
            (str(discord_id), ship, started_at, _j(run)),
        )
    return cur.lastrowid


def update_run(discord_id: str, run_id: int, run: dict) -> None:
    """Persist progress on the active run (package states / active cursor)."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE runs SET data=? WHERE id=? AND discord_id=? AND status='active'",
            (_j(run), run_id, str(discord_id)),
        )


def complete_run(discord_id: str, run_id: int, completed_at: str, run: dict) -> None:
    """Mark the active run completed, freezing its final blob for history."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE runs SET status='completed', completed_at=?, data=? "
            "WHERE id=? AND discord_id=? AND status='active'",
            (completed_at, _j(run), run_id, str(discord_id)),
        )


def get_run(discord_id: str, run_id: int) -> dict | None:
    """One of the member's cargo runs (any status) as {status, data}, or None."""
    with _lock:
        row = _conn.execute("SELECT status, data FROM runs WHERE id=? AND discord_id=?",
                            (run_id, str(discord_id))).fetchone()
    return {"status": row["status"], "data": _u(row["data"]) or {}} if row else None


def set_run_data(discord_id: str, run_id: int, run: dict) -> None:
    """Rewrite a run's blob whatever its status (stamping a completed run's
    follow-up as applied, #48 v2)."""
    with _lock, _conn:
        _conn.execute("UPDATE runs SET data=? WHERE id=? AND discord_id=?",
                      (_j(run), run_id, str(discord_id)))


def abandon_run(discord_id: str) -> bool:
    """Drop the member's active run (they bailed). Returns whether one existed."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE runs SET status='abandoned' WHERE discord_id=? AND status='active'",
            (str(discord_id),),
        )
    return cur.rowcount > 0


def get_active_trade_run(discord_id: str) -> dict | None:
    """The member's in-progress trade run as the parsed blob (with the row id),
    or None. At most one active trade run exists per member."""
    with _lock:
        row = _conn.execute(
            "SELECT id, ship, started_at, data FROM trade_runs "
            "WHERE discord_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (str(discord_id),),
        ).fetchone()
    if row is None:
        return None
    run = _u(row["data"]) or {}
    run["id"] = row["id"]
    return run


def start_trade_run(discord_id: str, ship: str | None, started_at: str, run: dict) -> int:
    """Persist a fresh active trade run, abandoning any prior active one (a member
    trades one route at a time). Returns the new run id."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE trade_runs SET status='abandoned' WHERE discord_id=? AND status='active'",
            (str(discord_id),),
        )
        cur = _conn.execute(
            "INSERT INTO trade_runs (discord_id, status, ship, started_at, data) "
            "VALUES (?, 'active', ?, ?, ?)",
            (str(discord_id), ship, started_at, _j(run)),
        )
    return cur.lastrowid


def update_trade_run(discord_id: str, run_id: int, run: dict) -> None:
    """Persist progress on the active trade run (leg states / active cursor /
    replanned legs)."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE trade_runs SET data=? WHERE id=? AND discord_id=? AND status='active'",
            (_j(run), run_id, str(discord_id)),
        )


def complete_trade_run(discord_id: str, run_id: int, completed_at: str, run: dict) -> None:
    """Mark the active trade run completed, freezing its final blob for history."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE trade_runs SET status='completed', completed_at=?, data=? "
            "WHERE id=? AND discord_id=? AND status='active'",
            (completed_at, _j(run), run_id, str(discord_id)),
        )


def trade_run_record(run_id: int) -> dict | None:
    """One trade-run row's ownership + status — the delete permission check."""
    with _lock:
        r = _conn.execute(
            "SELECT id, discord_id, status FROM trade_runs WHERE id=?",
            (run_id,)).fetchone()
    return dict(r) if r else None


def delete_trade_run(run_id: int) -> bool:
    """Hard-delete one COMPLETED trade run. Exists because the realized-profit
    stats read every stored run's actuals forever — a single run whose figures
    were entered in the wrong unit (a −14M phantom loss, 2026-08-23 incident)
    skews personal AND guild totals until the row is gone. Completed-only: an
    active run is abandoned, never deleted."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM trade_runs WHERE id=? AND status='completed'", (run_id,))
    return cur.rowcount > 0


def abandon_trade_run(discord_id: str) -> bool:
    """Drop the member's active trade run (they bailed). Returns whether one
    existed."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE trade_runs SET status='abandoned' WHERE discord_id=? AND status='active'",
            (str(discord_id),),
        )
    return cur.rowcount > 0


def list_trade_run_history(discord_id: str, limit: int = 50) -> list[dict]:
    """A member's completed trade runs, freshest first (feeds #/trade history +
    quick-picks). Each parsed blob carries its row id + completed_at."""
    with _lock:
        rows = _conn.execute(
            "SELECT id, ship, started_at, completed_at, data FROM trade_runs "
            "WHERE discord_id=? AND status='completed' ORDER BY completed_at DESC LIMIT ?",
            (str(discord_id), limit),
        ).fetchall()
    out = []
    for r in rows:
        run = _u(r["data"]) or {}
        run["id"] = r["id"]
        run["completed_at"] = r["completed_at"]
        out.append(run)
    return out


def list_all_completed_trade_runs(since: str | None = None) -> list[dict]:
    """Every member's completed trade runs (for the guild trade stats board),
    freshest first. Each parsed blob carries its row id, owning `discord_id`, and
    `completed_at`. `since` (ISO ts) limits to the trailing-window; None is
    all-time."""
    q = ("SELECT id, discord_id, completed_at, data FROM trade_runs "
         "WHERE status='completed'")
    params: list = []
    if since:
        q += " AND completed_at >= ?"
        params.append(since)
    q += " ORDER BY completed_at DESC"
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    out = []
    for r in rows:
        run = _u(r["data"]) or {}
        run["id"] = r["id"]
        run["discord_id"] = r["discord_id"]
        run["completed_at"] = r["completed_at"]
        out.append(run)
    return out


def clear_trade_run_history() -> int:
    """Wipe finished trade runs (completed + abandoned) across all members for the
    admin 'clear trade statistics' action — zeroes the trade stats board and every
    member's trade history. Active runs are left alone. Returns rows removed."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM trade_runs WHERE status IN ('completed','abandoned')")
    return cur.rowcount


def get_cargo_session_start(discord_id: str) -> str | None:
    """The member's hauling-session marker (ISO ts): stats since this point are
    'this session'. None until they first start a session."""
    return _meta_get(f"cargo_session_start:{discord_id}")


def set_cargo_session_start(discord_id: str, ts: str) -> None:
    """Stamp the start of a fresh hauling session (the 'reset' action)."""
    _meta_set(f"cargo_session_start:{discord_id}", ts)


def get_trade_session_start(discord_id: str) -> str | None:
    """The member's trading-session marker (ISO ts): trade stats since this point
    are 'this session'. None until they first start a session."""
    return _meta_get(f"trade_session_start:{discord_id}")


def set_trade_session_start(discord_id: str, ts: str) -> None:
    """Stamp the start of a fresh trading session (the 'reset' action)."""
    _meta_set(f"trade_session_start:{discord_id}", ts)


# --- trade favorites (#21: saved trade-route configs) ----------------------

TRADE_FAVORITES_MAX = 40   # per-member cap, oldest culled on overflow


def list_trade_favorites(discord_id: str) -> list[dict]:
    """A member's saved trade-route favorites, freshest first. Each row is
    {id, name, created_at, config} where `config` is the parsed plan blob."""
    with _lock:
        rows = _conn.execute(
            "SELECT id, name, created_at, data FROM trade_favorites "
            "WHERE discord_id=? ORDER BY created_at DESC, id DESC",
            (str(discord_id),),
        ).fetchall()
    return [{"id": r["id"], "name": r["name"], "created_at": r["created_at"],
             "config": _u(r["data"]) or {}} for r in rows]


def save_trade_favorite(discord_id: str, name: str, config: dict, created_at: str) -> int:
    """Save (or replace-by-name) a trade-route favorite for a member. Saving under
    an existing name overwrites that favorite in place rather than duplicating it;
    the per-member cap culls the oldest on overflow. Returns the row id."""
    with _lock, _conn:
        existing = _conn.execute(
            "SELECT id FROM trade_favorites WHERE discord_id=? AND name=?",
            (str(discord_id), name),
        ).fetchone()
        if existing:
            _conn.execute(
                "UPDATE trade_favorites SET data=?, created_at=? WHERE id=?",
                (_j(config), created_at, existing["id"]),
            )
            return existing["id"]
        cur = _conn.execute(
            "INSERT INTO trade_favorites (discord_id, name, created_at, data) "
            "VALUES (?, ?, ?, ?)",
            (str(discord_id), name, created_at, _j(config)),
        )
        _conn.execute(
            "DELETE FROM trade_favorites WHERE discord_id=? AND id NOT IN ("
            "  SELECT id FROM trade_favorites WHERE discord_id=? "
            "  ORDER BY created_at DESC, id DESC LIMIT ?)",
            (str(discord_id), str(discord_id), TRADE_FAVORITES_MAX),
        )
    return cur.lastrowid


def delete_trade_favorite(discord_id: str, fav_id: int) -> bool:
    """Remove one of the member's saved favorites. Returns whether it existed."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM trade_favorites WHERE id=? AND discord_id=?",
            (fav_id, str(discord_id)),
        )
    return cur.rowcount > 0


# --- event planner (events + signups) --------------------------------------

# Columns a create/edit writes; `roles` and `category` are JSON. organizer_id,
# status and created_at are set on insert and never edited here (status flips via
# cancel_event); updated_at is stamped on every write.
_EVENT_EDITABLE = ("title", "description", "type", "category", "start_at",
                   "signup_deadline", "duration_min", "location", "event_location",
                   "min_players", "max_players", "roles", "details", "rules",
                   "contracts", "notify_image", "ping_roles")

# Columns the create/edit layer hands us as Python lists; stored as JSON text.
_EVENT_JSON = ("roles", "category", "type", "contracts")
# JSON-object columns (a dict, not a list): parsed on read, `{}` when empty.
_EVENT_JSON_OBJ = ("details", "template_snapshot", "rules", "notify_image")


def _event_json_list(raw) -> list:
    """Parse a stored multi-value column (`type` / `category`) into a list.
    Tolerates both the new JSON-list form and legacy single-string rows written
    before these axes went multi-value."""
    if not raw:
        return []
    try:
        parsed = _u(raw)
    except (ValueError, TypeError):
        parsed = None        # legacy plain-string row (not JSON)
    if isinstance(parsed, list):
        return parsed
    return [raw] if isinstance(raw, str) else []


def _event_row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["roles"] = _u(d.get("roles")) or []
    d["category"] = _event_json_list(d.get("category"))
    d["type"] = _event_json_list(d.get("type"))
    d["ping_roles"] = bool(d.get("ping_roles"))
    for k in _EVENT_JSON_OBJ:
        v = _u(d.get(k)) if d.get(k) else None
        d[k] = v if isinstance(v, dict) else ({} if k == "details" else None)
    if not isinstance(d.get("contracts"), list):
        d["contracts"] = _u(d.get("contracts")) if isinstance(d.get("contracts"), str) else []
        d["contracts"] = d["contracts"] if isinstance(d["contracts"], list) else []
    return d


def _signup_row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["roles"] = _u(d.get("roles")) or []
    return d


def create_event(d: dict) -> int:
    """Insert a new event (caller supplies validated fields + organizer_id +
    created_at/updated_at). Returns the new event id."""
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO events (organizer_id, title, description, type, category, "
            "start_at, signup_deadline, duration_min, location, event_location, "
            "min_players, max_players, roles, status, created_at, updated_at, "
            "details, template_id, template_version, template_name, "
            "template_snapshot, rules, contracts, notify_image, ping_roles) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(d["organizer_id"]), d.get("title"), d.get("description"),
             _j(d.get("type") or []), _j(d.get("category") or []), d.get("start_at"),
             d.get("signup_deadline"), d.get("duration_min"), d.get("location"),
             d.get("event_location"), d.get("min_players"), d.get("max_players"),
             _j(d.get("roles") or []), d.get("status", "scheduled"),
             d.get("created_at"), d.get("updated_at"),
             _j(d.get("details") or {}), d.get("template_id"),
             d.get("template_version"), d.get("template_name"),
             _j(d["template_snapshot"]) if d.get("template_snapshot") else None,
             _j(d["rules"]) if d.get("rules") else None, _j(d.get("contracts") or []),
             _j(d["notify_image"]) if d.get("notify_image") else None,
             1 if d.get("ping_roles") else 0),
        )
    return cur.lastrowid


def get_event(event_id: int) -> dict | None:
    """One event by id (roles parsed), or None."""
    with _lock:
        row = _conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    return _event_row_to_dict(row) if row else None


def list_events(scope: str, now_iso: str) -> list[dict]:
    """Events for the board. `scope='past'` → started before now, freshest first;
    anything else → scheduled events from now on, soonest first. Cancelled future
    events drop out of both (soft-hidden) but stay reachable by id."""
    if scope == "past":
        # status='completed' rides along regardless of the clock: an event the
        # organizer wrapped up early is history even if its start_at hasn't
        # passed yet (it left the upcoming scope the moment it completed).
        sql = ("SELECT * FROM events WHERE start_at < ? OR status='completed' "
               "ORDER BY start_at DESC")
    else:
        # Cancelled-but-future events stay on the board (with their Cancelled
        # badge) — a signed-up member who missed the Discord ping used to watch
        # the event just vanish.
        sql = ("SELECT * FROM events WHERE status IN ('scheduled','cancelled') "
               "AND start_at >= ? ORDER BY start_at ASC")
    with _lock:
        rows = _conn.execute(sql, (now_iso,)).fetchall()
    return [_event_row_to_dict(r) for r in rows]


def events_due_for_reminder(now_iso: str, until_iso: str) -> list[dict]:
    """Scheduled events starting within (now, until] that haven't been reminded
    yet. Past-start events fall out (start_at >= now), so unreminded rows for
    events the server missed while down never linger or fire a stale 'starts in
    -5 min' ping — they simply never remind."""
    sql = ("SELECT * FROM events WHERE status='scheduled' AND reminded_at IS NULL "
           "AND start_at >= ? AND start_at <= ? ORDER BY start_at ASC")
    with _lock:
        rows = _conn.execute(sql, (now_iso, until_iso)).fetchall()
    return [_event_row_to_dict(r) for r in rows]


def mark_event_reminded(event_id: int, ts: str) -> bool:
    """Stamp an event's reminder as sent. The `reminded_at IS NULL` guard makes
    this the atomic claim: only the first caller to stamp it returns True, so a
    racing tick can't re-fire. Returns whether this call did the stamping."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE events SET reminded_at=? WHERE id=? AND reminded_at IS NULL",
            (ts, event_id))
    return cur.rowcount > 0


def reset_event_reminder(event_id: int) -> None:
    """Re-arm the reminder after a reschedule. The reminder loop only fires on
    `reminded_at IS NULL`, so a moved event whose stamp survives the edit would
    never remind for its NEW time (and one moved earlier already advertised the
    wrong time in its fired ping)."""
    with _lock, _conn:
        _conn.execute("UPDATE events SET reminded_at=NULL WHERE id=?", (event_id,))


def update_event(event_id: int, fields: dict, updated_at: str) -> bool:
    """Replace the editable columns of an event (organizer/admin check is the
    caller's job). Returns whether a row matched."""
    sets = ", ".join(f"{c}=?" for c in _EVENT_EDITABLE)
    vals = [_j(fields.get(c) or []) if c in _EVENT_JSON
            else (_j(fields[c]) if fields.get(c) else None) if c in ("rules", "notify_image")
            else _j(fields.get(c) or {}) if c in _EVENT_JSON_OBJ
            else (1 if fields.get(c) else 0) if c == "ping_roles"
            else fields.get(c)
            for c in _EVENT_EDITABLE]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE events SET {sets}, updated_at=? WHERE id=?",
            (*vals, updated_at, event_id),
        )
    return cur.rowcount > 0


def set_event_announce_message(event_id: int, message_id: str | None) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE events SET announce_message_id=? WHERE id=?",
                      (message_id, event_id))


def complete_event(event_id: int, updated_at: str) -> bool:
    """Organizer wrap-up: flip status to 'completed', which turns the row into
    attendance history (phase derives to 'ended' regardless of the clock)."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE events SET status='completed', updated_at=? WHERE id=? "
            "AND status='scheduled'",
            (updated_at, event_id),
        )
    return cur.rowcount > 0


def cancel_event(event_id: int, updated_at: str) -> bool:
    """Soft-cancel: flip status to 'cancelled' (the row + roster survive)."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE events SET status='cancelled', updated_at=? WHERE id=?",
            (updated_at, event_id),
        )
    return cur.rowcount > 0


def list_signups(event_id: int) -> list[dict]:
    """All signups for an event (roles parsed), oldest first."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM event_signups WHERE event_id=? ORDER BY created_at, id",
            (event_id,),
        ).fetchall()
    return [_signup_row_to_dict(r) for r in rows]


def upsert_signup(event_id: int, discord_id: str, roles: list, status: str,
                  note: str | None, created_at: str) -> None:
    """Join (or update) a member's signup. UNIQUE(event_id, discord_id) makes a
    re-join overwrite roles/status/note; created_at is preserved from first join."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO event_signups (event_id, discord_id, roles, status, note, "
            "created_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(event_id, discord_id) DO UPDATE SET "
            "roles=excluded.roles, status=excluded.status, note=excluded.note",
            (event_id, str(discord_id), _j(roles or []), status, note, created_at),
        )


def withdraw_signup(event_id: int, discord_id: str) -> bool:
    """Member bows out: flip their signup to 'withdrawn' (kept, so re-joining is
    cheap). Returns whether they had a signup."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE event_signups SET status='withdrawn' WHERE event_id=? AND discord_id=?",
            (event_id, str(discord_id)),
        )
    return cur.rowcount > 0


# --- fleet roster / squad organizer (#20) ----------------------------------
# Groups + assignments are a plan layer over signups. All reads/writes are keyed
# by event_id so a plan can never leak across events.

_GROUP_EDITABLE = ("name", "kind", "ship", "capacity", "leader_id", "notes", "sort")


def _group_row_to_dict(r: sqlite3.Row) -> dict:
    return dict(r)


def list_event_groups(event_id: int) -> list[dict]:
    """All groups for an event, ordered by sort then id (stable board order)."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM event_groups WHERE event_id=? ORDER BY sort, id",
            (event_id,),
        ).fetchall()
    return [_group_row_to_dict(r) for r in rows]


def get_event_group(gid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM event_groups WHERE id=?", (gid,)).fetchone()
    return _group_row_to_dict(row) if row else None


def create_event_group(event_id: int, fields: dict) -> int:
    """Insert a group for an event (caller validates fields). Returns the id."""
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO event_groups (event_id, parent_id, name, kind, ship, "
            "capacity, leader_id, notes, sort) VALUES (?,?,?,?,?,?,?,?,?)",
            (event_id, fields.get("parent_id"), fields["name"],
             fields.get("kind", "squad"), fields.get("ship"), fields.get("capacity"),
             fields.get("leader_id"), fields.get("notes"), fields.get("sort", 0)),
        )
    return cur.lastrowid


def update_event_group(event_id: int, gid: int, fields: dict) -> bool:
    """Update a group's editable columns (scoped to its event). Only keys present
    in `fields` are written. Returns whether a row matched."""
    cols = [c for c in _GROUP_EDITABLE if c in fields]
    if not cols:
        return False
    sets = ", ".join(f"{c}=?" for c in cols)
    vals = [fields[c] for c in cols]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE event_groups SET {sets} WHERE id=? AND event_id=?",
            (*vals, gid, event_id),
        )
    return cur.rowcount > 0


def delete_event_group(event_id: int, gid: int) -> bool:
    """Delete a group and any assignments into it (members fall back to the
    unassigned pool). Child groups are re-parented to top-level so the plan stays
    reachable. Returns whether the group existed."""
    with _lock, _conn:
        _conn.execute("DELETE FROM event_assignments WHERE event_id=? AND group_id=?",
                      (event_id, gid))
        _conn.execute("UPDATE event_groups SET parent_id=NULL "
                      "WHERE event_id=? AND parent_id=?", (event_id, gid))
        cur = _conn.execute("DELETE FROM event_groups WHERE id=? AND event_id=?",
                            (gid, event_id))
    return cur.rowcount > 0


def list_event_assignments(event_id: int) -> list[dict]:
    """All seat assignments for an event."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM event_assignments WHERE event_id=? ORDER BY id",
            (event_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def set_event_assignment(event_id: int, discord_id: str, group_id: int,
                         slot: str | None, created_at: str) -> None:
    """Assign (or move) a member to a group + seat. UNIQUE(event_id, discord_id)
    makes a re-assign move them; created_at is preserved on first assign."""
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO event_assignments (event_id, discord_id, group_id, slot, "
            "created_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(event_id, discord_id) DO UPDATE SET "
            "group_id=excluded.group_id, slot=excluded.slot",
            (event_id, str(discord_id), group_id, slot, created_at),
        )


def clear_event_assignment(event_id: int, discord_id: str) -> bool:
    """Unassign a member back to the pool. Returns whether they had an assignment."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM event_assignments WHERE event_id=? AND discord_id=?",
            (event_id, str(discord_id)),
        )
    return cur.rowcount > 0


def list_group_templates() -> list[dict]:
    """All saved group templates (org-shared), freshest first."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM group_templates ORDER BY id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_group_template(tid: int) -> dict | None:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM group_templates WHERE id=?", (tid,)
        ).fetchone()
    return dict(row) if row else None


def create_group_template(name: str, groups_json: str, created_by: str,
                          created_at: str) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO group_templates (name, groups, created_by, created_at) "
            "VALUES (?,?,?,?)", (name, groups_json, str(created_by), created_at),
        )
    return cur.lastrowid


def delete_group_template(tid: int) -> bool:
    """Delete a template by id (caller enforces creator/admin permission)."""
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM group_templates WHERE id=?", (tid,))
    return cur.rowcount > 0


def _event_template_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["event"] = _u(d.get("event")) or {}
    d["rules"] = _u(d.get("rules")) if d.get("rules") else None
    d["groups"] = _u(d.get("groups")) or []
    d["official"] = bool(d.get("official"))
    return d


def list_event_templates() -> list[dict]:
    """All org event templates (built-ins are merged in by the caller)."""
    with _lock:
        rows = _conn.execute("SELECT * FROM event_templates ORDER BY id").fetchall()
    return [_event_template_row(r) for r in rows]


# --- notify images (announcement banners) -----------------------------------
# Banner uploads were removed 2026-10-06 (a banner is a link now). The table a
# pre-change deployment created is dropped once at startup.

def drop_legacy_notify_images() -> None:
    with _lock, _conn:
        _conn.execute("DROP TABLE IF EXISTS notify_images")


def get_event_template(tid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM event_templates WHERE id=?",
                            (tid,)).fetchone()
    return _event_template_row(row) if row else None


def _log_event_template(tid: int, actor_id: str, action: str, at: str) -> None:
    """Append one history row carrying the template as it now stands. Caller
    holds _lock + the transaction."""
    row = _conn.execute("SELECT * FROM event_templates WHERE id=?", (tid,)).fetchone()
    snap = _event_template_row(row) if row else None
    _conn.execute(
        "INSERT INTO event_template_history (template_id, version, actor_id, "
        "action, snapshot, created_at) VALUES (?,?,?,?,?,?)",
        (tid, snap["version"] if snap else None, str(actor_id), action,
         _j(snap) if snap else None, at))


def create_event_template(name: str, event: dict, groups: list, created_by: str,
                          at: str, builtin_key: str | None = None,
                          rules: dict | None = None) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO event_templates (name, version, official, created_by, "
            "created_at, updated_at, uses, event, rules, groups, builtin_key) "
            "VALUES (?,1,0,?,?,?,0,?,?,?,?)",
            (name, str(created_by), at, at, _j(event),
             _j(rules) if rules is not None else None, _j(groups or []),
             builtin_key))
        tid = cur.lastrowid
        _log_event_template(tid, created_by, "create", at)
    return tid


def update_event_template(tid: int, actor_id: str, at: str, *,
                          name: str | None = None, event: dict | None = None,
                          groups: list | None = None, rules: dict | None = None) -> bool:
    """Edit a template. A content change (event/groups/rules) bumps `version`;
    a rename alone doesn't (events diff against contents, not the label)."""
    sets, vals = [], []
    if name is not None:
        sets.append("name=?"); vals.append(name)
    content = event is not None or groups is not None or rules is not None
    if event is not None:
        sets.append("event=?"); vals.append(_j(event))
    if groups is not None:
        sets.append("groups=?"); vals.append(_j(groups))
    if rules is not None:
        sets.append("rules=?"); vals.append(_j(rules))
    if content:
        sets.append("version=version+1")
    if not sets:
        return False
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE event_templates SET {', '.join(sets)}, updated_at=? WHERE id=?",
            (*vals, at, tid))
        if cur.rowcount:
            _log_event_template(tid, actor_id, "edit" if content else "rename", at)
    return cur.rowcount > 0


def set_event_template_official(tid: int, official: bool, actor_id: str,
                                at: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE event_templates SET official=?, updated_at=? WHERE id=?",
            (1 if official else 0, at, tid))
        if cur.rowcount:
            _log_event_template(tid, actor_id,
                                "official" if official else "unofficial", at)
    return cur.rowcount > 0


def delete_event_template(tid: int, actor_id: str, at: str) -> bool:
    """Delete a template. Events created from it keep their snapshot; the
    history keeps a final 'delete' row naming who removed it."""
    with _lock, _conn:
        _log_event_template(tid, actor_id, "delete", at)
        cur = _conn.execute("DELETE FROM event_templates WHERE id=?", (tid,))
    return cur.rowcount > 0


def bump_event_template_uses(tid: int) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE event_templates SET uses=uses+1 WHERE id=?", (tid,))


def event_template_history(tid: int) -> list[dict]:
    """A template's change history, oldest first (snapshots omitted — the
    list is for 'who changed it when'; a snapshot is fetched on demand)."""
    with _lock:
        rows = _conn.execute(
            "SELECT id, template_id, version, actor_id, action, created_at "
            "FROM event_template_history WHERE template_id=? ORDER BY id",
            (tid,)).fetchall()
    return [dict(r) for r in rows]


# --- operations (docs/event-operations.md §3/§5) ---------------------------

def _op_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["deputies"] = _u(d.get("deputies")) or []
    d["rules"] = _u(d.get("rules")) if d.get("rules") else {}
    d["loot_seeds"] = _u(d.get("loot_seeds")) if d.get("loot_seeds") else []
    d["loot_rotation"] = _u(d.get("loot_rotation")) if d.get("loot_rotation") else None
    d["kind"] = d.get("kind") or "op"
    return d


def create_op(d: dict) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO operations (event_id, name, organizer_id, deputies, phase, "
            "template_id, template_name, rules, kind, started_at, loot_seeds, "
            "session_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d.get("event_id"), d["name"], str(d["organizer_id"]),
             _j(d.get("deputies") or []), d.get("phase", "setup"),
             d.get("template_id"), d.get("template_name"), _j(d.get("rules") or {}),
             d.get("kind") or "op", d.get("started_at"),
             _j(d["loot_seeds"]) if d.get("loot_seeds") else None,
             d.get("session_id"), d["created_at"], d["created_at"]))
    return cur.lastrowid


def get_op(op_id: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM operations WHERE id=?", (op_id,)).fetchone()
    return _op_row(row) if row else None


def get_op_by_event(event_id: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM operations WHERE event_id=?",
                            (event_id,)).fetchone()
    return _op_row(row) if row else None


def ops_for_events(event_ids) -> dict:
    """{event_id: {id, phase}} for the events that have an op (board badges)."""
    ids = [int(i) for i in event_ids]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    with _lock:
        rows = _conn.execute(
            f"SELECT id, event_id, phase FROM operations WHERE event_id IN ({marks})",
            ids).fetchall()
    return {r["event_id"]: {"id": r["id"], "phase": r["phase"]} for r in rows}


def list_ops(scope: str, discord_id: str | None = None, limit: int = 100) -> list[dict]:
    """Ops for a list. scope: active (not closed) · closed · quick_active /
    quick_closed (event_id NULL) · mine (managed by, or on the roster of,
    `discord_id`); rolls / rolls_closed / rolls_mine = the same for standalone
    loot rolls (kind='roll'), which the op scopes never include. A repeat-runs
    session (kind='session') lists with the ops; its runs (kind='run') never
    list on their own. Freshest first."""
    mine = ("(organizer_id = ? OR deputies LIKE ? OR id IN "
            "(SELECT op_id FROM op_roster WHERE discord_id = ?))",
            [str(discord_id), f'%"{discord_id}"%', str(discord_id)])
    where, args = {
        "active": ("phase != 'closed'", []),
        "closed": ("phase = 'closed'", []),
        "quick_active": ("event_id IS NULL AND phase != 'closed'", []),
        "quick_closed": ("event_id IS NULL AND phase = 'closed'", []),
        "mine": mine,
        "rolls": ("phase != 'closed'", []),
        "rolls_closed": ("phase = 'closed'", []),
        "rolls_mine": mine,
    }.get(scope, ("1=1", []))
    kinds = "('roll')" if scope.startswith("rolls") else "('op', 'session')"
    with _lock:
        rows = _conn.execute(
            f"SELECT * FROM operations WHERE COALESCE(kind, 'op') IN {kinds} AND {where} "
            "ORDER BY COALESCE(started_at, created_at) DESC LIMIT ?",
            (*args, limit)).fetchall()
    return [_op_row(r) for r in rows]


_OP_EDITABLE = ("name", "deputies", "phase", "started_at", "ended_at", "closed_at",
                "rules", "rules_version", "loot_seeds", "loot_rotation", "sold_at")


def update_op(op_id: int, fields: dict, at: str) -> bool:
    cols = [c for c in _OP_EDITABLE if c in fields]
    if not cols:
        return False
    vals = [(_j(fields[c]) if fields[c] is not None else None)
            if c in ("deputies", "rules", "loot_seeds", "loot_rotation") else fields[c]
            for c in cols]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE operations SET {', '.join(f'{c}=?' for c in cols)}, updated_at=? "
            "WHERE id=?", (*vals, at, op_id))
    return cur.rowcount > 0


def delete_op(op_id: int) -> bool:
    """Delete an op with everything on it. A one-mission op only in setup;
    a repeat-runs session at any point (`_session_can_delete`)."""
    with _lock, _conn:
        _conn.execute("DELETE FROM op_contract_ticks WHERE contract_id IN "
                      "(SELECT id FROM op_contracts WHERE op_id=?)", (op_id,))
        _conn.execute("DELETE FROM op_loot_intents WHERE loot_id IN "
                      "(SELECT id FROM op_loot WHERE op_id=?)", (op_id,))
        for t in ("op_contracts", "op_ledger", "op_transfers", "op_loot", "op_rolls"):
            _conn.execute(f"DELETE FROM {t} WHERE op_id=?", (op_id,))
        _conn.execute("DELETE FROM op_roster WHERE op_id=?", (op_id,))
        _conn.execute("DELETE FROM op_log WHERE op_id=?", (op_id,))
        # A repeat-runs session takes its runs, stints and loot log with it.
        # (Payment screenshots are orphaned and go with the hourly file sweep.)
        _conn.execute("DELETE FROM op_stints WHERE session_id=?", (op_id,))
        _conn.execute("DELETE FROM op_loot_log WHERE session_id=?", (op_id,))
        _conn.execute("DELETE FROM operations WHERE session_id=?", (op_id,))
        cur = _conn.execute("DELETE FROM operations WHERE id=?", (op_id,))
    return cur.rowcount > 0


# --- repeat runs: runs + stints (docs/mission-profit-tracker.md, #51) -------

def list_session_runs(session_id: int) -> list[dict]:
    """A session's runs, oldest first (run #1 = index 0)."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM operations WHERE session_id=? AND kind='run' ORDER BY id",
            (session_id,)).fetchall()
    return [_op_row(r) for r in rows]


_HAUL_FIELDS = ("run_id", "item", "qty", "unit", "holder_roster", "note")


def list_op_haul(session_id: int) -> list[dict]:
    with _lock:
        return [dict(r) for r in _conn.execute(
            "SELECT * FROM op_loot_log WHERE session_id=? ORDER BY id", (session_id,))]


def get_op_haul(lid: int) -> dict | None:
    with _lock:
        r = _conn.execute("SELECT * FROM op_loot_log WHERE id=?", (lid,)).fetchone()
    return dict(r) if r else None


def add_op_haul(session_id: int, line: dict, by: str, at: float) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_loot_log (session_id, run_id, item, qty, unit, holder_roster, note, "
            "by_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (session_id, *(line.get(k) for k in _HAUL_FIELDS), str(by), at))
    return cur.lastrowid


def update_op_haul(lid: int, line: dict, at: float) -> None:
    with _lock, _conn:
        _conn.execute(
            "UPDATE op_loot_log SET run_id=?, item=?, qty=?, unit=?, holder_roster=?, note=?, "
            "edited_at=? WHERE id=?", (*(line.get(k) for k in _HAUL_FIELDS), at, lid))


def delete_op_haul(lid: int) -> None:
    with _lock, _conn:
        _conn.execute("DELETE FROM op_loot_log WHERE id=?", (lid,))


def list_op_stints(session_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_stints WHERE session_id=? ORDER BY in_at, id",
                             (session_id,)).fetchall()
    return [dict(r) for r in rows]


def get_op_stint(stint_id: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM op_stints WHERE id=?", (stint_id,)).fetchone()
    return dict(row) if row else None


def add_op_stint(session_id: int, roster_id: int, in_at: float, by: str,
                 now: float) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_stints (session_id, roster_id, in_at, in_by, edited_at) "
            "VALUES (?,?,?,?,?)", (session_id, roster_id, in_at, str(by), now))
    return cur.lastrowid


def set_op_stint_edge(stint_id: int, edge: str, at: float | None, by: str | None,
                      now: float) -> bool:
    """Set (or, with at=None on 'out', reopen) one edge of a stint."""
    col, who = ("in_at", "in_by") if edge == "in" else ("out_at", "out_by")
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE op_stints SET {col}=?, {who}=COALESCE(?, {who}), edited_at=? WHERE id=?",
            (at, str(by) if by else None, now, stint_id))
    return cur.rowcount > 0


def close_open_stints(session_id: int, at: float, by: str, now: float) -> int:
    """Check everyone still on out at `at` (ending a session). A stint that
    began at or after `at` can't end there, so it's dropped instead."""
    with _lock, _conn:
        _conn.execute("DELETE FROM op_stints WHERE session_id=? AND out_at IS NULL "
                      "AND in_at >= ?", (session_id, at))
        cur = _conn.execute(
            "UPDATE op_stints SET out_at=?, out_by=?, edited_at=? "
            "WHERE session_id=? AND out_at IS NULL", (at, str(by), now, session_id))
    return cur.rowcount


def delete_op_stint(stint_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM op_stints WHERE id=?", (stint_id,))
    return cur.rowcount > 0


def add_op_roster(op_id: int, row: dict) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_roster (op_id, discord_id, guest_name, guest_handle, "
            "signed_up, attendance, group_name, added_by, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (op_id, row.get("discord_id"), row.get("guest_name"),
             row.get("guest_handle"), row.get("signed_up") or "none",
             row.get("attendance"), row.get("group_name"), row.get("added_by"),
             row["created_at"], row["created_at"]))
    return cur.lastrowid


def list_op_roster(op_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_roster WHERE op_id=? ORDER BY id",
                             (op_id,)).fetchall()
    return [dict(r) for r in rows]


def get_op_roster_row(rid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM op_roster WHERE id=?", (rid,)).fetchone()
    return dict(row) if row else None


_OP_ROSTER_EDITABLE = ("attendance", "joined_at", "left_at", "share_override",
                       "share_reason", "pay_fixed")


def update_op_roster(rid: int, fields: dict, at: str) -> bool:
    cols = [c for c in _OP_ROSTER_EDITABLE if c in fields]
    if not cols:
        return False
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE op_roster SET {', '.join(f'{c}=?' for c in cols)}, updated_at=? "
            "WHERE id=?", (*[fields[c] for c in cols], at, rid))
    return cur.rowcount > 0


def delete_op_roster(rid: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM op_roster WHERE id=?", (rid,))
    return cur.rowcount > 0


def op_log_add(op_id: int, actor_id: str | None, kind: str, payload: dict,
               reason: str | None, at: str) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_log (op_id, actor_id, kind, payload, reason, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (op_id, str(actor_id) if actor_id else None, kind, _j(payload or {}),
             reason, at))
    return cur.lastrowid


def list_op_log(op_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_log WHERE op_id=? ORDER BY id",
                             (op_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = _u(d.get("payload")) or {}
        out.append(d)
    return out


# --- op money: contracts, ledger, transfers (§6) ----------------------------

def list_op_contracts(op_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_contracts WHERE op_id=? ORDER BY sort, id",
                             (op_id,)).fetchall()
        ticks = _conn.execute(
            "SELECT t.contract_id, t.roster_id FROM op_contract_ticks t "
            "JOIN op_contracts c ON c.id = t.contract_id WHERE c.op_id=?",
            (op_id,)).fetchall()
    by = {}
    for t in ticks:
        by.setdefault(t["contract_id"], []).append(t["roster_id"])
    out = []
    for r in rows:
        d = dict(r)
        d["amount_actual"] = bool(d.get("amount_actual"))
        d["ticks"] = sorted(by.get(d["id"], []))
        out.append(d)
    return out


def get_op_contract(cid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM op_contracts WHERE id=?", (cid,)).fetchone()
    return dict(row) if row else None


def add_op_contract(op_id: int, c: dict, by: str, at: str) -> int:
    with _lock, _conn:
        n = _conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM op_contracts "
                          "WHERE op_id=?", (op_id,)).fetchone()[0]
        cur = _conn.execute(
            "INSERT INTO op_contracts (op_id, name, note, amount, amount_actual, sort, "
            "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (op_id, c["name"], c.get("note"), c.get("amount"),
             1 if c.get("amount_actual") else 0, n, str(by), at, at))
    return cur.lastrowid


def update_op_contract(cid: int, fields: dict, at: str) -> bool:
    cols = [k for k in ("name", "note", "amount", "amount_actual") if k in fields]
    if not cols:
        return False
    vals = [(1 if fields[k] else 0) if k == "amount_actual" else fields[k] for k in cols]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE op_contracts SET {', '.join(f'{c}=?' for c in cols)}, updated_at=? "
            "WHERE id=?", (*vals, at, cid))
    return cur.rowcount > 0


def delete_op_contract(cid: int) -> bool:
    with _lock, _conn:
        _conn.execute("DELETE FROM op_contract_ticks WHERE contract_id=?", (cid,))
        cur = _conn.execute("DELETE FROM op_contracts WHERE id=?", (cid,))
    return cur.rowcount > 0


def set_op_contract_tick(cid: int, roster_id: int, have: bool, at: str) -> None:
    with _lock, _conn:
        if have:
            _conn.execute("INSERT OR IGNORE INTO op_contract_ticks (contract_id, roster_id, at) "
                          "VALUES (?,?,?)", (cid, roster_id, at))
        else:
            _conn.execute("DELETE FROM op_contract_ticks WHERE contract_id=? AND roster_id=?",
                          (cid, roster_id))


def list_op_ledger(op_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_ledger WHERE op_id=? ORDER BY id",
                             (op_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["bonus"] = bool(d.get("bonus"))
        d["covers"] = ({int(k): v for k, v in _u(d["covers"]).items()}
                       if d.get("covers") else None)
        d["closes"] = bool(d.get("closes"))
        d["loot"] = [int(x) for x in _u(d["loot"])] if d.get("loot") else []
        out.append(d)
    return out


def add_op_ledger(op_id: int, e: dict) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_ledger (op_id, kind, bonus, amount, roster_id, category, note, "
            "entered_by, created_at, covers, closes, loot) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (op_id, e["kind"], 1 if e.get("bonus") else 0, int(e["amount"]),
             int(e["roster_id"]), e.get("category"), e.get("note"),
             str(e["entered_by"]), e["created_at"],
             _j({str(k): v for k, v in e["covers"].items()}) if e.get("covers") else None,
             1 if e.get("closes") else 0,
             _j([int(x) for x in e["loot"]]) if e.get("loot") else None))
    return cur.lastrowid


def get_op_ledger_entry(lid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM op_ledger WHERE id=?", (lid,)).fetchone()
    return dict(row) if row else None


def void_op_ledger(lid: int, by: str, reason: str | None, at: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE op_ledger SET voided_at=?, voided_by=?, void_reason=? "
            "WHERE id=? AND voided_at IS NULL", (at, str(by), reason, lid))
    return cur.rowcount > 0


def op_roster_money_refs(roster_id: int) -> int:
    """Live ledger entries + committed transfers naming a roster row. A row
    with money on it can't be removed (the record would lose where it went)."""
    with _lock:
        a = _conn.execute("SELECT COUNT(*) FROM op_ledger WHERE roster_id=? AND voided_at IS NULL",
                          (roster_id,)).fetchone()[0]
        b = _conn.execute("SELECT COUNT(*) FROM op_transfers WHERE from_roster=? OR to_roster=?",
                          (roster_id, roster_id)).fetchone()[0]
    return a + b


def list_op_transfers(op_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_transfers WHERE op_id=? ORDER BY batch, id",
                             (op_id,)).fetchall()
    return [dict(r) for r in rows]


def unsend_op_transfer(tid: int) -> bool:
    """Take back a "sent" mark (a mis-tap): the payment goes back to the plan,
    so it's deleted. Only while nothing else is on it (no receipt, dispute
    or screenshot)."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM op_transfers WHERE id=? AND received_at IS NULL "
            "AND disputed_at IS NULL AND proof_file_id IS NULL", (tid,))
    return cur.rowcount > 0


def set_op_transfer_proof(tid: int, file_id: int | None) -> bool:
    with _lock, _conn:
        cur = _conn.execute("UPDATE op_transfers SET proof_file_id=? WHERE id=? AND received_at IS NULL",
                            (file_id, tid))
    return cur.rowcount > 0


def op_proof_transfers(file_id: int) -> list[dict]:
    """The payments showing a stored image (to decide who may see it)."""
    with _lock:
        return [dict(r) for r in _conn.execute(
            "SELECT * FROM op_transfers WHERE proof_file_id=?", (file_id,))]


def session_nudges_due(sent_before: str) -> list[dict]:
    """Session payments marked sent before `sent_before`, still unconfirmed,
    undisputed and never nudged (#51 §4.7)."""
    with _lock:
        return [dict(r) for r in _conn.execute(
            "SELECT t.* FROM op_transfers t JOIN operations o ON o.id = t.op_id "
            "WHERE o.kind = 'session' AND t.sent_at IS NOT NULL AND t.sent_at < ? "
            "AND t.received_at IS NULL AND t.disputed_at IS NULL AND t.nudged_at IS NULL",
            (sent_before,))]


def claim_op_transfer_nudge(tid: int, at: str) -> bool:
    """Stamp the one nudge; only the caller that stamps it sends it."""
    with _lock, _conn:
        cur = _conn.execute("UPDATE op_transfers SET nudged_at=? WHERE id=? AND nudged_at IS NULL",
                            (at, tid))
    return cur.rowcount > 0


def get_op_transfer(tid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM op_transfers WHERE id=?", (tid,)).fetchone()
    return dict(row) if row else None


def commit_op_transfers(op_id: int, plan: list[dict], at: str) -> dict:
    """Store planned payment(s) as they're first marked. Returns
    {(from, to, amount): id}."""
    with _lock, _conn:
        batch = _conn.execute("SELECT COALESCE(MAX(batch), 0) + 1 FROM op_transfers "
                              "WHERE op_id=?", (op_id,)).fetchone()[0]
        ids = {}
        for t in plan:
            cur = _conn.execute(
                "INSERT INTO op_transfers (op_id, batch, from_roster, to_roster, amount, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (op_id, batch, t["from_roster"], t["to_roster"], int(t["amount"]), at))
            ids[(t["from_roster"], t["to_roster"], int(t["amount"]))] = cur.lastrowid
    return ids


def mark_op_transfer(tid: int, action: str, by: str, at: str, note: str | None = None,
                     arrived: int | None = None) -> bool:
    col = {"sent": ("sent_at", "sent_by"), "received": ("received_at", "received_by"),
           "dispute": ("disputed_at", "disputed_by")}[action]
    sets = f"{col[0]}=?, {col[1]}=?"
    vals = [at, str(by)]
    if action == "dispute":
        sets += ", dispute_note=?, disputed_arrived=?"
        vals += [note, arrived]
    if action == "received":        # a confirmed receipt settles any earlier dispute
        sets += ", disputed_at=NULL, disputed_by=NULL, dispute_note=NULL, disputed_arrived=NULL"
    with _lock, _conn:
        cur = _conn.execute(f"UPDATE op_transfers SET {sets} WHERE id=?", (*vals, tid))
    return cur.rowcount > 0


# --- op loot (§7) ------------------------------------------------------------

def list_op_loot(op_id: int) -> list[dict]:
    with _lock:
        items = [dict(r) for r in _conn.execute(
            "SELECT * FROM op_loot WHERE op_id=? ORDER BY id", (op_id,)).fetchall()]
        intents = _conn.execute(
            "SELECT i.* FROM op_loot_intents i JOIN op_loot l ON l.id = i.loot_id "
            "WHERE l.op_id=?", (op_id,)).fetchall()
    by = {}
    for i in intents:
        by.setdefault(i["loot_id"], {})[i["roster_id"]] = dict(i)
    for it in items:
        it["intents"] = by.get(it["id"], {})
    return items


def get_op_loot(lid: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM op_loot WHERE id=?", (lid,)).fetchone()
    return dict(row) if row else None


def add_op_loot(op_id: int, it: dict) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_loot (op_id, name, qty, note, found_by, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (op_id, it["name"], int(it.get("qty") or 1), it.get("note"), it.get("found_by"),
             str(it["created_by"]), it["created_at"]))
    return cur.lastrowid


def delete_op_loot(lid: int) -> bool:
    with _lock, _conn:
        _conn.execute("DELETE FROM op_loot_intents WHERE loot_id=?", (lid,))
        cur = _conn.execute("DELETE FROM op_loot WHERE id=?", (lid,))
    return cur.rowcount > 0


def set_op_loot_status(lid: int, status: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE op_loot SET status=? WHERE id=?", (status, lid))


def set_op_loot_intent(lid: int, roster_id: int, intent: str | None, by: str, at: str) -> None:
    with _lock, _conn:
        if intent is None:
            _conn.execute("DELETE FROM op_loot_intents WHERE loot_id=? AND roster_id=?",
                          (lid, roster_id))
        else:
            _conn.execute(
                "INSERT INTO op_loot_intents (loot_id, roster_id, intent, set_by, set_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(loot_id, roster_id) DO UPDATE SET "
                "intent=excluded.intent, set_by=excluded.set_by, set_at=excluded.set_at",
                (lid, roster_id, intent, str(by), at))


def op_roster_loot_refs(roster_id: int) -> int:
    """Live rolls a roster row won — removing them would orphan the result."""
    with _lock:
        return _conn.execute(
            "SELECT COUNT(*) FROM op_rolls WHERE winner_roster=? AND voided_at IS NULL",
            (roster_id,)).fetchone()[0]


_ROLL_JSON = ("weights", "rotation_before", "rotation_after", "named_before", "named_after")


def list_op_rolls(op_id: int) -> list[dict]:
    with _lock:
        rows = _conn.execute("SELECT * FROM op_rolls WHERE op_id=? ORDER BY seq",
                             (op_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in _ROLL_JSON:
            d[k] = _u(d[k]) if d.get(k) else None
        out.append(d)
    return out


def next_op_roll_seq(op_id: int) -> int:
    with _lock:
        return _conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM op_rolls WHERE op_id=?",
                             (op_id,)).fetchone()[0]


def add_op_roll(r: dict) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO op_rolls (op_id, loot_id, seq, mode, seed_idx, weights, pick, total, "
            "winner_roster, rotation_before, rotation_after, named_before, named_after, "
            "rules_version, rolled_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["op_id"], r["loot_id"], r["seq"], r["mode"], r.get("seed_idx"), _j(r["weights"]),
             r.get("pick"), r.get("total"), r.get("winner_roster"),
             *[(_j(r[k]) if r.get(k) is not None else None) for k in
               ("rotation_before", "rotation_after", "named_before", "named_after")],
             r.get("rules_version"), str(r["rolled_by"]), r["created_at"]))
    return cur.lastrowid


def void_op_roll(roll_id: int, by: str, reason: str, at: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE op_rolls SET voided_at=?, voided_by=?, void_reason=? "
            "WHERE id=? AND voided_at IS NULL", (at, str(by), reason, roll_id))
    return cur.rowcount > 0


def get_op_rotation(name: str) -> list[str]:
    with _lock:
        row = _conn.execute("SELECT member_order FROM op_rotations WHERE name=?",
                            (name,)).fetchone()
    return (_u(row["member_order"]) or []) if row else []


def set_op_rotation(name: str, order: list[str], at: str) -> None:
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO op_rotations (name, member_order, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET member_order=excluded.member_order, "
            "updated_at=excluded.updated_at", (name, _j(order), at))


def list_op_rotation_names() -> list[str]:
    with _lock:
        return [r["name"] for r in _conn.execute(
            "SELECT name FROM op_rotations ORDER BY updated_at DESC").fetchall()]


def member_ops_attended(discord_id: str, since_iso: str, exclude_op: int) -> int:
    """Distinct ops (other than `exclude_op`) a member took part in since
    `since_iso` — the weighted-loot attendance count (§7.3)."""
    with _lock:
        return _conn.execute(
            "SELECT COUNT(DISTINCT r.op_id) FROM op_roster r JOIN operations o ON o.id = r.op_id "
            "WHERE r.discord_id=? AND r.attendance IN ('present','late','left_early') "
            "AND COALESCE(o.kind, 'op') = 'op' "      # a quick loot roll isn't an op attended
            "AND o.id != ? AND COALESCE(o.started_at, o.created_at) >= ?",
            (str(discord_id), exclude_op, since_iso)).fetchone()[0]


# --- op participation + guest linking (ops slice 5, §5.3/§10) --------------
# Stats read CLOSED ops only (a live op's attendance isn't final), and never a
# standalone loot roll (kind='roll' — it isn't an op).
_CLOSED_OP_SQL = "o.phase = 'closed' AND COALESCE(o.kind, 'op') = 'op'"


def op_participation_rows() -> tuple[list[dict], dict]:
    """Every member roster row of a closed op + {op_id: organizer_id}."""
    with _lock:
        rows = _conn.execute(
            "SELECT r.op_id, r.discord_id, r.attendance, r.signed_up FROM op_roster r "
            f"JOIN operations o ON o.id = r.op_id WHERE r.discord_id IS NOT NULL AND {_CLOSED_OP_SQL}"
        ).fetchall()
        orgs = _conn.execute(
            f"SELECT o.id, o.organizer_id FROM operations o WHERE {_CLOSED_OP_SQL}").fetchall()
    return [dict(r) for r in rows], {r["id"]: r["organizer_id"] for r in orgs}


def member_op_history(discord_id: str, limit: int = 50) -> list[dict]:
    """A member's closed ops — on the roster or organizing — freshest first,
    with their own attendance on each."""
    did = str(discord_id)
    with _lock:
        rows = _conn.execute(
            "SELECT o.id, o.name, o.event_id, o.organizer_id, o.started_at, o.created_at, "
            "o.closed_at, r.attendance FROM operations o "
            "LEFT JOIN op_roster r ON r.op_id = o.id AND r.discord_id = ? "
            f"WHERE {_CLOSED_OP_SQL} AND (r.id IS NOT NULL OR o.organizer_id = ?) "
            "ORDER BY COALESCE(o.started_at, o.created_at) DESC LIMIT ?",
            (did, did, limit)).fetchall()
    return [dict(r) for r in rows]


def list_op_guest_rows() -> list[dict]:
    """Every guest roster row on an op (never a loot roll), with its op's name
    and date — the admin's guest → member linking list."""
    with _lock:
        rows = _conn.execute(
            "SELECT r.id, r.op_id, r.guest_name, r.guest_handle, r.attendance, "
            "o.name AS op_name, o.phase, COALESCE(o.started_at, o.created_at) AS op_at "
            "FROM op_roster r JOIN operations o ON o.id = r.op_id "
            "WHERE r.discord_id IS NULL AND COALESCE(o.kind, 'op') = 'op' "
            "ORDER BY op_at DESC, r.id").fetchall()
    return [dict(r) for r in rows]


def link_op_guest_row(rid: int, discord_id: str, at: str) -> str:
    """Turn one guest roster row into that member, in place, so the row's
    ledger, transfers and loot (all keyed on the row id) follow it.
    → 'ok' · 'missing' · 'not_guest' · 'clash' (the member is already on
    that op, and one op can't hold them twice)."""
    did = str(discord_id)
    with _lock, _conn:
        r = _conn.execute("SELECT op_id, discord_id FROM op_roster WHERE id=?", (rid,)).fetchone()
        if r is None:
            return "missing"
        if r["discord_id"]:
            return "not_guest"
        if _conn.execute("SELECT 1 FROM op_roster WHERE op_id=? AND discord_id=?",
                         (r["op_id"], did)).fetchone():
            return "clash"
        _conn.execute("UPDATE op_roster SET discord_id=?, guest_name=NULL, guest_handle=NULL, "
                      "updated_at=? WHERE id=?", (did, at, rid))
    return "ok"


def list_run_history(discord_id: str, limit: int = 50) -> list[dict]:
    """Completed runs, freshest first (feeds the deferred history/quick-picks)."""
    with _lock:
        rows = _conn.execute(
            "SELECT id, ship, started_at, completed_at, data FROM runs "
            "WHERE discord_id=? AND status='completed' ORDER BY completed_at DESC LIMIT ?",
            (str(discord_id), limit),
        ).fetchall()
    out = []
    for r in rows:
        run = _u(r["data"]) or {}
        run["id"] = r["id"]
        run["completed_at"] = r["completed_at"]
        out.append(run)
    return out


def list_all_completed_runs(since: str | None = None) -> list[dict]:
    """Every member's completed runs (for the guild leaderboard/stats), freshest
    first. Each parsed blob carries its row id, the owning `discord_id`, and
    `completed_at`. `since` (ISO ts) limits to runs completed at/after that point
    for the trailing-week window; None is all-time."""
    q = ("SELECT id, discord_id, completed_at, data FROM runs "
         "WHERE status='completed'")
    params: list = []
    if since:
        q += " AND completed_at >= ?"
        params.append(since)
    q += " ORDER BY completed_at DESC"
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    out = []
    for r in rows:
        run = _u(r["data"]) or {}
        run["id"] = r["id"]
        run["discord_id"] = r["discord_id"]
        run["completed_at"] = r["completed_at"]
        out.append(run)
    return out


def clear_run_history() -> int:
    """Wipe finished hauling runs (completed + abandoned) across all members for
    the admin 'clear cargo statistics' action — this zeroes the leaderboard,
    hauling stats, and every member's run history. In-progress (active) runs are
    left alone so a member mid-haul isn't disrupted. Returns rows removed."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM runs WHERE status IN ('completed','abandoned')")
    return cur.rowcount


# --- catalog (custom items) ------------------------------------------------


def add_catalog_item(name: str, kind: str, unit: str | None,
                     creator_id: str, created_at: str) -> int:
    """Insert a custom catalog item (anything not in a feed). Returns its row id;
    the catalog id surfaced to clients is `custom:<id>`."""
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO catalog_items (name, kind, unit, creator_id, created_at) "
            "VALUES (?,?,?,?,?)",
            (name, kind, unit, str(creator_id), created_at),
        )
    return cur.lastrowid


def list_catalog_items() -> list[dict]:
    """All custom catalog rows (catalog.py merges these with the feed items)."""
    with _lock:
        rows = _conn.execute("SELECT * FROM catalog_items ORDER BY name").fetchall()
    return [dict(r) for r in rows]


# --- inventory ledger ------------------------------------------------------


def _inventory_row_to_dict(r: sqlite3.Row) -> dict:
    return dict(r)


def upsert_inventory(owner_id: str, item_id: str, item_name: str, unit: str | None,
                     qty: float, location: str | None, note: str | None,
                     goal_id: int | None, updated_at: str,
                     quality: int | None = None, add: bool = False,
                     location_poi_id: int | None = None) -> dict:
    """Log a member's holding. One row per (owner, item, location, quality). An
    existing match has its quantity SET to the new value by default; with
    `add=True` the quantity is ADDED to it — the log form's semantics, since
    "4 more Iron at Baijini" typed twice means 8, not 4 (2026-09-12 user
    report: the second log silently overwrote the first). The absolute edit
    lives on the inline editor (`update_inventory`). A note only replaces the
    stored one when given, so a top-up doesn't blank it. A different quality
    is a different LOT (#151) — the game stacks per value and never blends, so
    neither do we. A `location_poi_id` (#48) only fills or replaces the stored
    one, never blanks it: the same location text is the same place. Returns
    the row plus `added` (the delta applied) and
    `merged` (True when an existing lot took it). (SQLite treats NULLs as
    distinct in a UNIQUE, so the match is done explicitly here with COALESCE
    rather than via an upsert conflict.)"""
    with _lock, _conn:
        existing = _conn.execute(
            "SELECT id FROM inventory WHERE owner_id=? AND item_id=? "
            "AND COALESCE(location,'')=COALESCE(?,'') "
            "AND COALESCE(goal_id,0)=COALESCE(?,0) "
            "AND COALESCE(quality,-1)=COALESCE(?,-1)",
            (str(owner_id), item_id, location, goal_id, quality),
        ).fetchone()
        if existing:
            _conn.execute(
                f"UPDATE inventory SET qty={'qty+?' if add else '?'}, item_name=?, unit=?, "
                "note=COALESCE(?, note), location_poi_id=COALESCE(?, location_poi_id), "
                "updated_at=? WHERE id=?",
                (qty, item_name, unit, note, location_poi_id, updated_at, existing["id"]),
            )
            rid = existing["id"]
        else:
            cur = _conn.execute(
                "INSERT INTO inventory (owner_id, item_id, item_name, unit, qty, "
                "location, note, goal_id, updated_at, quality, location_poi_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (str(owner_id), item_id, item_name, unit, qty, location, note,
                 goal_id, updated_at, quality, location_poi_id),
            )
            rid = cur.lastrowid
        row = _conn.execute("SELECT * FROM inventory WHERE id=?", (rid,)).fetchone()
    return {**_inventory_row_to_dict(row), "added": qty, "merged": existing is not None}


def list_inventory(owner_id: str | None = None, goal_id: int | None = None) -> list[dict]:
    """Inventory rows, optionally scoped to one member (`owner_id`) and/or one
    goal's contributions (`goal_id`). Freshest first."""
    q, params = "SELECT * FROM inventory", []
    where = []
    if owner_id is not None:
        where.append("owner_id=?")
        params.append(str(owner_id))
    if goal_id is not None:
        where.append("goal_id=?")
        params.append(goal_id)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY updated_at DESC, id DESC"
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    return [_inventory_row_to_dict(r) for r in rows]


def get_inventory(inv_id: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM inventory WHERE id=?", (inv_id,)).fetchone()
    return _inventory_row_to_dict(row) if row else None


def get_holding(owner_id: str, item_id: str, location: str | None,
                quality: int | None = None) -> dict | None:
    """A member's general (goal-less) lot of an item at a location + quality, if
    any — the parent a goal contribution draws from. Mirrors the upsert match key."""
    with _lock:
        row = _conn.execute(
            "SELECT * FROM inventory WHERE owner_id=? AND item_id=? "
            "AND COALESCE(location,'')=COALESCE(?,'') AND goal_id IS NULL "
            "AND COALESCE(quality,-1)=COALESCE(?,-1)",
            (str(owner_id), item_id, location, quality)).fetchone()
    return _inventory_row_to_dict(row) if row else None


def lot_key_clash(inv_id: int, owner_id: str, item_id: str, location: str | None,
                  quality: int | None) -> dict | None:
    """The OTHER holding (not `inv_id`) already sitting on this lot key, if any —
    what an edit that moves a row's location/quality would collide with. The
    caller 409s instead of letting the UNIQUE index raise (or, on a DB whose
    index is deferred, silently minting the duplicate)."""
    with _lock:
        row = _conn.execute(
            "SELECT * FROM inventory WHERE owner_id=? AND item_id=? "
            "AND COALESCE(location,'')=COALESCE(?,'') AND goal_id IS NULL "
            "AND COALESCE(quality,-1)=COALESCE(?,-1) AND id<>?",
            (str(owner_id), item_id, location, quality, inv_id)).fetchone()
    return _inventory_row_to_dict(row) if row else None


def split_inventory(inv_id: int, qty: float, quality: int | None,
                    location: str | None, updated_at: str,
                    location_poi_id: int | None = None) -> tuple[dict, dict]:
    """Move `qty` off a holding into the lot keyed (same owner + item, `location`,
    `quality`) — creating it, or SUMMING into it if it exists (safe: the moved
    portion carries no allocations by construction). The source row and every
    allocation on it are untouched, which is the whole point (#151 decision 2):
    a pledged lot is never re-rated under a goal, the re-rated part becomes a
    new row. The caller has already checked qty ≤ the source's unallocated
    stock and that the target key differs. Returns (source, target)."""
    with _lock, _conn:
        src = _conn.execute("SELECT * FROM inventory WHERE id=?", (inv_id,)).fetchone()
        tgt = _conn.execute(
            "SELECT * FROM inventory WHERE owner_id=? AND item_id=? "
            "AND COALESCE(location,'')=COALESCE(?,'') AND goal_id IS NULL "
            "AND COALESCE(quality,-1)=COALESCE(?,-1) AND id<>?",
            (src["owner_id"], src["item_id"], location, quality, inv_id)).fetchone()
        if tgt:
            _conn.execute("UPDATE inventory SET qty=qty+?, updated_at=? WHERE id=?",
                          (qty, updated_at, tgt["id"]))
            tid = tgt["id"]
        else:
            cur = _conn.execute(
                "INSERT INTO inventory (owner_id, item_id, item_name, unit, qty, "
                "location, note, goal_id, updated_at, quality, location_poi_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (src["owner_id"], src["item_id"], src["item_name"], src["unit"], qty,
                 location, src["note"], None, updated_at, quality, location_poi_id))
            tid = cur.lastrowid
        _conn.execute("UPDATE inventory SET qty=qty-?, updated_at=? WHERE id=?",
                      (qty, updated_at, inv_id))
        s = _conn.execute("SELECT * FROM inventory WHERE id=?", (inv_id,)).fetchone()
        t = _conn.execute("SELECT * FROM inventory WHERE id=?", (tid,)).fetchone()
    return _inventory_row_to_dict(s), _inventory_row_to_dict(t)


def allocation_count(inv_id: int) -> int:
    """How many goal commitments draw from a holding (0 = nothing depends on it)."""
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) AS n FROM inventory_allocations WHERE inventory_id=?",
            (inv_id,)).fetchone()
    return int(row["n"] or 0)


_INV_EDITABLE = ("qty", "location", "note", "unit", "quality", "location_poi_id")


def update_inventory(inv_id: int, fields: dict, updated_at: str) -> bool:
    """Edit an existing holding's qty/location/note/unit (owner/admin check is the
    caller's job). Only keys present in `fields` are written."""
    cols = [c for c in _INV_EDITABLE if c in fields]
    if not cols:
        return False
    sets = ", ".join(f"{c}=?" for c in cols)
    vals = [fields[c] for c in cols]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE inventory SET {sets}, updated_at=? WHERE id=?",
            (*vals, updated_at, inv_id))
    return cur.rowcount > 0


def delete_inventory(inv_id: int) -> bool:
    """Delete a holding and any goal allocations drawn from it (so removing a
    holding withdraws its contributions rather than orphaning them)."""
    with _lock, _conn:
        _conn.execute("DELETE FROM inventory_allocations WHERE inventory_id=?", (inv_id,))
        cur = _conn.execute("DELETE FROM inventory WHERE id=?", (inv_id,))
    return cur.rowcount > 0


# --- goal allocations (contributions drawn from a holding) ------------------


def committed_for_holding(inv_id: int) -> float:
    """Total quantity of a holding already committed to goals (Σ allocations)."""
    with _lock:
        row = _conn.execute(
            "SELECT COALESCE(SUM(qty),0) AS c FROM inventory_allocations "
            "WHERE inventory_id=?", (inv_id,)).fetchone()
    return float(row["c"] or 0)


def get_allocation(alloc_id: int) -> dict | None:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM inventory_allocations WHERE id=?", (alloc_id,)).fetchone()
    return dict(row) if row else None


def find_allocation(inv_id: int, goal_id: int) -> dict | None:
    """The existing allocation from a holding to a goal, if any (contributing again
    to the same goal from the same holding tops it up rather than duplicating)."""
    with _lock:
        row = _conn.execute(
            "SELECT * FROM inventory_allocations WHERE inventory_id=? AND goal_id=?",
            (inv_id, goal_id)).fetchone()
    return dict(row) if row else None


def add_allocation(inv_id: int, goal_id: int, qty: float, now: str) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO inventory_allocations "
            "(inventory_id, goal_id, qty, created_at, updated_at) VALUES (?,?,?,?,?)",
            (inv_id, goal_id, qty, now, now))
    return cur.lastrowid


def update_allocation(alloc_id: int, qty: float, now: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE inventory_allocations SET qty=?, updated_at=? WHERE id=?",
            (qty, now, alloc_id))
    return cur.rowcount > 0


def delete_allocation(alloc_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM inventory_allocations WHERE id=?", (alloc_id,))
    return cur.rowcount > 0


def set_allocation_delivered(alloc_id: int, qty: float, now: str) -> bool:
    """Record how much of a contribution has been handed over (#48 v2). The
    caller caps it at the stocked part; 0 = not delivered."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE inventory_allocations SET delivered_qty=?, updated_at=? WHERE id=?",
            (max(0.0, float(qty)), now, alloc_id))
    return cur.rowcount > 0


def move_holding(inv_id: int, qty: float, location: str, location_poi_id: int | None,
                 now: str, goal_id: int | None = None, delivered: float = 0.0) -> dict:
    """Move `qty` of a holding to another place — what a finished pickup run did
    in-game (#48 v2). The moved stock lands in the lot at (`location`, same item
    + quality), created or summed into. Pledges follow the stock: moving ALL of
    a holding carries every allocation on it (the source row is then removed);
    moving part carries only the `goal_id` allocation (the goal run that hauled
    it), the rest stay with the stock left behind. A carried allocation that
    meets one to the same goal on the target merges into it. `delivered` is
    added to the carried goal allocation's delivered amount. Returns the
    target holding."""
    with _lock, _conn:
        src = _conn.execute("SELECT * FROM inventory WHERE id=?", (inv_id,)).fetchone()
        qty = min(float(qty), float(src["qty"] or 0))
        whole = qty >= float(src["qty"] or 0) - 1e-9
        tgt = _conn.execute(
            "SELECT * FROM inventory WHERE owner_id=? AND item_id=? "
            "AND COALESCE(location,'')=COALESCE(?,'') AND goal_id IS NULL "
            "AND COALESCE(quality,-1)=COALESCE(?,-1) AND id<>?",
            (src["owner_id"], src["item_id"], location, src["quality"], inv_id)).fetchone()
        if whole and tgt is None:
            # Nothing to merge into: the holding itself moves (keeps its id + note).
            _conn.execute("UPDATE inventory SET location=?, location_poi_id=?, updated_at=? "
                          "WHERE id=?", (location, location_poi_id, now, inv_id))
            tid = inv_id
        else:
            if tgt is None:
                cur = _conn.execute(
                    "INSERT INTO inventory (owner_id, item_id, item_name, unit, qty, location, "
                    "note, goal_id, updated_at, quality, location_poi_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (src["owner_id"], src["item_id"], src["item_name"], src["unit"], qty,
                     location, src["note"], None, now, src["quality"], location_poi_id))
                tid = cur.lastrowid
            else:
                tid = tgt["id"]
                _conn.execute("UPDATE inventory SET qty=qty+?, updated_at=? WHERE id=?",
                              (qty, now, tid))
            carried = _conn.execute(
                "SELECT * FROM inventory_allocations WHERE inventory_id=?"
                + ("" if whole else " AND goal_id=?"),
                (inv_id,) if whole else (inv_id, goal_id)).fetchall()
            for a in carried:
                same = _conn.execute(
                    "SELECT * FROM inventory_allocations WHERE inventory_id=? AND goal_id=?",
                    (tid, a["goal_id"])).fetchone()
                if same:
                    _conn.execute(
                        "UPDATE inventory_allocations SET qty=qty+?, "
                        "delivered_qty=delivered_qty+?, updated_at=? WHERE id=?",
                        (a["qty"], a["delivered_qty"] or 0, now, same["id"]))
                    _conn.execute("DELETE FROM inventory_allocations WHERE id=?", (a["id"],))
                else:
                    _conn.execute("UPDATE inventory_allocations SET inventory_id=?, "
                                  "updated_at=? WHERE id=?", (tid, now, a["id"]))
            if whole:
                _conn.execute("DELETE FROM inventory WHERE id=?", (inv_id,))
            else:
                _conn.execute("UPDATE inventory SET qty=qty-?, updated_at=? WHERE id=?",
                              (qty, now, inv_id))
        if goal_id is not None and delivered > 0:
            _conn.execute(
                "UPDATE inventory_allocations SET delivered_qty=MIN(qty, delivered_qty+?), "
                "updated_at=? WHERE inventory_id=? AND goal_id=?",
                (delivered, now, tid, goal_id))
        row = _conn.execute("SELECT * FROM inventory WHERE id=?", (tid,)).fetchone()
    return _inventory_row_to_dict(row)


# How much of an allocation is NOT backed by stock the member has actually logged
# — the "still gathering" part of a pledge. A holding can be committed past its
# quantity (promising to gather is first-class), so on-hand stock is attributed to
# that holding's allocations **oldest first** (by id): each allocation is backed by
# whatever the holding has left after the earlier ones, and the remainder is short.
# Deterministic, so a member's older commitments never flip to "gathering" because
# they made a newer one.
_ALLOC_SHORT_SQL = (
    "MAX(0, MIN(a.qty, (SELECT COALESCE(SUM(x.qty),0) FROM inventory_allocations x "
    "WHERE x.inventory_id = a.inventory_id AND x.id <= a.id) - i.qty))")


def list_goal_contributions(goal_id: int | None = None) -> list[dict]:
    """Goal contributions as flat rows the fill math consumes — each allocation
    joined to its parent holding so it carries item/owner/location. Shaped like the
    old goal-tagged inventory rows ({item_id, item_name, unit, qty, owner_id,
    location, goal_id}) plus allocation/holding ids, so derive_goal_progress is
    unchanged. `short` is the un-stocked ("still gathering") part of each pledge.
    `goal_id` None returns every goal's contributions (board grouping)."""
    q = ("SELECT a.id AS allocation_id, a.goal_id, a.qty AS qty, "
         "a.delivered_qty AS delivered, "
         "a.inventory_id AS holding_id, i.owner_id, i.item_id, i.item_name, "
         "i.unit, i.location, i.location_poi_id, i.quality, i.qty AS holding_qty, "
         f"{_ALLOC_SHORT_SQL} AS short "
         "FROM inventory_allocations a "
         "JOIN inventory i ON i.id = a.inventory_id")
    params: list = []
    if goal_id is not None:
        q += " WHERE a.goal_id=?"
        params.append(goal_id)
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    return [dict(r) for r in rows]


def allocations_for_owner(owner_id: str) -> list[dict]:
    """A member's goal commitments, keyed to the holding they're drawn from, with
    the goal title + the un-stocked `short` part — powers the nested parent→child
    render in 'my holdings' (and the withdraw control on each commitment)."""
    with _lock:
        rows = _conn.execute(
            "SELECT a.id, a.inventory_id, a.goal_id, a.qty, a.delivered_qty AS delivered, "
            "g.title AS goal_title, "
            f"{_ALLOC_SHORT_SQL} AS short "
            "FROM inventory_allocations a JOIN inventory i ON i.id = a.inventory_id "
            "LEFT JOIN goals g ON g.id = a.goal_id WHERE i.owner_id=? "
            "ORDER BY a.id", (str(owner_id),)).fetchall()
    return [dict(r) for r in rows]


def get_allocation_full(alloc_id: int) -> dict | None:
    """An allocation joined to its parent holding — the shape the withdraw path
    needs (owner for the permission check, item/unit for the response)."""
    with _lock:
        row = _conn.execute(
            "SELECT a.id, a.inventory_id, a.goal_id, a.qty, i.owner_id, i.item_id, "
            "i.item_name, i.unit, i.location, i.quality, i.qty AS holding_qty "
            "FROM inventory_allocations a JOIN inventory i ON i.id = a.inventory_id "
            "WHERE a.id=?", (alloc_id,)).fetchone()
    return dict(row) if row else None


def holding_is_empty(inv_id: int) -> bool:
    """True when a holding declares no stock AND backs no commitments — an empty
    shell left behind by a withdrawn pledge, safe to delete so 'gathering' rows
    don't pile up as 0-qty ghosts in the member's inventory."""
    with _lock:
        row = _conn.execute(
            "SELECT i.qty AS qty, (SELECT COUNT(*) FROM inventory_allocations a "
            "WHERE a.inventory_id=i.id) AS n FROM inventory i WHERE i.id=?",
            (inv_id,)).fetchone()
    return bool(row) and float(row["qty"] or 0) <= 0 and not row["n"]


# --- goals -----------------------------------------------------------------


def _goal_row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["line_items"] = _u(d.get("line_items")) or []
    d["blueprint_inputs"] = _u(d.get("blueprint_inputs")) or []
    d["unlock_spec"] = _u(d.get("unlock_spec")) or None
    d["survey_spec"] = _u(d.get("survey_spec")) or None
    d["kind"] = d.get("kind") or "materials"
    return d


def create_goal(d: dict) -> int:
    """Insert a goal (caller supplies validated fields + creator_id + timestamps)."""
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO goals (creator_id, title, description, priority, deadline, "
            "status, line_items, visibility, blueprint_key, blueprint_qty, "
            "blueprint_inputs, created_at, updated_at, kind, unlock_spec, survey_spec, "
            "dropoff_poi_id, dropoff_name) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(d["creator_id"]), d.get("title"), d.get("description"),
             d.get("priority", 5), d.get("deadline"), d.get("status", "active"),
             _j(d.get("line_items") or []), d.get("visibility") or "org",
             d.get("blueprint_key"), d.get("blueprint_qty"),
             _j(d.get("blueprint_inputs") or []),
             d.get("created_at"), d.get("updated_at"),
             d.get("kind") or "materials",
             _j(d["unlock_spec"]) if d.get("unlock_spec") else None,
             _j(d["survey_spec"]) if d.get("survey_spec") else None,
             d.get("dropoff_poi_id"), d.get("dropoff_name")),
        )
    return cur.lastrowid


def get_goal(goal_id: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM goals WHERE id=?", (goal_id,)).fetchone()
    return _goal_row_to_dict(row) if row else None


def list_goals(status: str | None = None, viewer_id: str | None = None) -> list[dict]:
    """Goals sorted priority ascending (1 = highest) then soonest deadline, open-
    ended (NULL deadline) last. `status` filters when given. `viewer_id` scopes
    visibility: org goals are shown to everyone, personal goals only to their
    creator — so someone else's private craft goals never surface on the board."""
    q = "SELECT * FROM goals"
    where, params = [], []
    if status:
        where.append("status=?")
        params.append(status)
    if viewer_id is not None:
        where.append("(visibility='org' OR creator_id=?)")
        params.append(str(viewer_id))
    if where:
        q += " WHERE " + " AND ".join(where)
    # NULL deadlines sort last within a priority; SQLite orders NULL first, so key
    # on (deadline IS NULL) before deadline.
    q += " ORDER BY priority ASC, deadline IS NULL, deadline ASC, id DESC"
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    return [_goal_row_to_dict(r) for r in rows]


_GOAL_EDITABLE = ("title", "description", "priority", "deadline", "status",
                  "line_items", "visibility", "blueprint_key", "blueprint_qty",
                  "blueprint_inputs", "kind", "unlock_spec", "survey_spec",
                  "dropoff_poi_id", "dropoff_name")
_GOAL_JSON = ("line_items", "blueprint_inputs", "unlock_spec", "survey_spec")
_GOAL_SPECS = ("unlock_spec", "survey_spec")     # JSON, but NULL rather than []


def update_goal(goal_id: int, fields: dict, updated_at: str) -> bool:
    """Replace the editable columns of a goal (creator/admin check is the caller's
    job). Only the keys present in `fields` are written."""
    cols = [c for c in _GOAL_EDITABLE if c in fields]
    if not cols:
        return False
    sets = ", ".join(f"{c}=?" for c in cols)
    vals = [(_j(fields.get(c)) if fields.get(c) is not None else None) if c in _GOAL_SPECS
            else _j(fields.get(c) or []) if c in _GOAL_JSON else fields.get(c) for c in cols]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE goals SET {sets}, updated_at=? WHERE id=?",
            (*vals, updated_at, goal_id),
        )
    return cur.rowcount > 0


def set_goal_status(goal_id: int, status: str, updated_at: str) -> bool:
    """Flip just the status (used by the auto met/active recompute on read)."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE goals SET status=?, updated_at=? WHERE id=?",
            (status, updated_at, goal_id),
        )
    return cur.rowcount > 0


def delete_goal(goal_id: int) -> bool:
    """Hard-delete a goal and drop its allocations (the parent holdings survive as
    general inventory; only the earmarks against this goal go away)."""
    with _lock, _conn:
        _conn.execute("DELETE FROM inventory_allocations WHERE goal_id=?", (goal_id,))
        cur = _conn.execute("DELETE FROM goals WHERE id=?", (goal_id,))
    return cur.rowcount > 0


# --- member blueprint library (#25.1) --------------------------------------


def list_member_blueprints(member_id: str) -> list[dict]:
    """A member's saved crafting recipes, most-recently-added first."""
    with _lock:
        rows = _conn.execute(
            "SELECT blueprint_key, added_at FROM member_blueprints "
            "WHERE member_id=? ORDER BY added_at DESC, id DESC", (str(member_id),)
        ).fetchall()
    return [dict(r) for r in rows]


def add_member_blueprint(member_id: str, blueprint_key: str, added_at: str) -> bool:
    """Record that a member owns a blueprint. Idempotent (UNIQUE pair) — a repeat
    add is a no-op that still reports success."""
    with _lock, _conn:
        _conn.execute(
            "INSERT OR IGNORE INTO member_blueprints (member_id, blueprint_key, added_at) "
            "VALUES (?,?,?)", (str(member_id), blueprint_key, added_at))
    return True


def delete_member_blueprint(member_id: str, blueprint_key: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM member_blueprints WHERE member_id=? AND blueprint_key=?",
            (str(member_id), blueprint_key))
    return cur.rowcount > 0


def member_has_blueprint(member_id: str, blueprint_key: str) -> bool:
    with _lock:
        row = _conn.execute(
            "SELECT 1 FROM member_blueprints WHERE member_id=? AND blueprint_key=? LIMIT 1",
            (str(member_id), blueprint_key)).fetchone()
    return row is not None


def blueprint_crafters(blueprint_key: str) -> list[str]:
    """Members whose library contains this recipe — the WANTED announce
    @-mentions them so a craft request reaches the people who can take it."""
    with _lock:
        rows = _conn.execute(
            "SELECT DISTINCT member_id FROM member_blueprints "
            "WHERE blueprint_key=? ORDER BY member_id",
            (blueprint_key,)).fetchall()
    return [r["member_id"] for r in rows]


def blueprint_holders(keys=None) -> dict[str, list[str]]:
    """{blueprint_key: [member_id…]} — who holds each recipe. `keys` narrows;
    None = every recipe anyone holds. One query (the readiness table and
    unlock-goal progress both read it)."""
    q = "SELECT blueprint_key, member_id FROM member_blueprints"
    params: list = []
    keys = list(keys) if keys is not None else None
    if keys is not None:
        if not keys:
            return {}
        q += " WHERE blueprint_key IN (%s)" % ",".join("?" * len(keys))
        params = keys
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["blueprint_key"], []).append(r["member_id"])
    return out


def active_survey_goals() -> list[dict]:
    """Active survey goals — a capture inside one of their zones re-derives
    these to catch a first crossing (#37.1 §11.2). Few by nature: a priority
    zone is an org leader's call, not a per-member habit."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM goals WHERE kind='survey' AND status='active'").fetchall()
    return [_goal_row_to_dict(r) for r in rows]


def unlock_goals_naming(blueprint_key: str) -> list[dict]:
    """Active unlock goals whose spec names this recipe — the library add
    re-derives these to catch a first crossing."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM goals WHERE kind='unlock' AND status='active' "
            "AND unlock_spec LIKE ?", (f'%"{blueprint_key}"%',)).fetchall()
    return [_goal_row_to_dict(r) for r in rows]


def blueprint_crafter_counts(keys=None) -> dict[str, int]:
    """How many members can craft each blueprint, as {blueprint_key: count} — one
    grouped query for the commission board's "N members can craft this" chip (no
    N+1). `keys` narrows to the board's visible recipes; None counts all."""
    q = ("SELECT blueprint_key, COUNT(DISTINCT member_id) AS n "
         "FROM member_blueprints")
    params: list = []
    keys = list(keys) if keys is not None else None
    if keys is not None:
        if not keys:
            return {}
        q += " WHERE blueprint_key IN (%s)" % ",".join("?" * len(keys))
        params = keys
    q += " GROUP BY blueprint_key"
    with _lock:
        rows = _conn.execute(q, params).fetchall()
    return {r["blueprint_key"]: r["n"] for r in rows}


# --- marketplace listings + offers -----------------------------------------


_LISTING_EDITABLE = ("qty", "price_auec", "start_price", "buyout_auec", "ends_at",
                      "want", "note", "status", "attributes", "materials",
                      "availability", "pickup_poi")
_LISTING_JSON = ("attributes",)


def _listing_row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["seller_confirmed"] = bool(d.get("seller_confirmed"))
    d["buyer_confirmed"] = bool(d.get("buyer_confirmed"))
    d["attributes"] = _u(d.get("attributes"))     # JSON crafted-quality blob → dict
    return d


def _recompute_denorm(listing_id: int) -> None:
    """Recompute a listing's denormalized board columns from its current offers
    (caller must hold _lock). `sort_price` is the board's display/sort price —
    sale: the fixed ask; auction: the highest standing bid, else the start price
    (matches derive_auction_state.high_bid, which is the plain max); barter: NULL
    (no aUEC price). `offer_count` is the count of still-active offers."""
    row = _conn.execute(
        "SELECT mode, price_auec, start_price FROM listings WHERE id=?",
        (listing_id,)).fetchone()
    if row is None:
        return
    cnt = _conn.execute(
        "SELECT COUNT(*) AS c FROM listing_offers WHERE listing_id=? AND status='active'",
        (listing_id,)).fetchone()["c"]
    if row["mode"] == "sale":
        sort_price = row["price_auec"]
    elif row["mode"] == "auction":
        high = _conn.execute(
            "SELECT MAX(amount_auec) AS m FROM listing_offers WHERE listing_id=? "
            "AND status IN ('active','accepted')", (listing_id,)).fetchone()["m"]
        sort_price = high if high is not None else row["start_price"]
    elif row["mode"] in ("commission", "wtb"):
        # A craft request's / buy order's board price is the best (lowest)
        # standing quote/offer, else the poster's budget (commission budget may
        # be NULL = open to quotes; a wtb always posts its paying price).
        best = _conn.execute(
            "SELECT MIN(amount_auec) AS m FROM listing_offers WHERE listing_id=? "
            "AND status IN ('active','accepted')", (listing_id,)).fetchone()["m"]
        sort_price = best if best is not None else row["price_auec"]
    else:                                       # barter — no aUEC price
        sort_price = None
    _conn.execute("UPDATE listings SET sort_price=?, offer_count=? WHERE id=?",
                  (sort_price, int(cnt or 0), listing_id))


def refresh_listing_denorm(listing_id: int) -> None:
    """Public entry the endpoints call after any mutation (offer placed/withdrawn,
    deal settled, auction lapsed, listing created/price-edited) to keep the board's
    denormalized sort_price/offer_count current. Cheap; lets the board read stay
    pure SQL with no per-listing derivation."""
    with _lock, _conn:
        _recompute_denorm(listing_id)


def _backfill_listing_denorm() -> None:
    """One-time reconcile of the denorm columns for listings created before the
    columns existed — run only on the migration boot that adds them (init gates on
    `_ensure_column`'s return). Recomputes from the offers, the source of truth.
    Idempotent, but per-mutation maintenance keeps the columns current afterward, so
    this never runs again."""
    ids = [r["id"] for r in _conn.execute("SELECT id FROM listings").fetchall()]
    for lid in ids:
        _recompute_denorm(lid)


def open_listing_count(seller_id: str) -> int:
    """How many live listings this member is holding open — the flood guard's
    input. Closed/cancelled/settled rows don't count against them."""
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) AS n FROM listings WHERE seller_id=? AND status='open'",
            (str(seller_id),)).fetchone()
    return int(row["n"] if row else 0)


def create_listing(d: dict) -> int:
    """Insert a listing (caller supplies validated fields + seller_id + timestamps)."""
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO listings (seller_id, seller_handle, item_id, item_name, unit, "
            "qty, mode, price_auec, start_price, buyout_auec, ends_at, want, status, "
            "note, attributes, blueprint_key, materials, availability, pickup_poi, "
            "directed_to, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(d["seller_id"]), d.get("seller_handle"), d["item_id"],
             d.get("item_name"), d.get("unit"), d.get("qty", 1), d.get("mode", "sale"),
             d.get("price_auec"), d.get("start_price"), d.get("buyout_auec"),
             d.get("ends_at"), d.get("want"), d.get("status", "open"), d.get("note"),
             _j(d.get("attributes")), d.get("blueprint_key"), d.get("materials"),
             d.get("availability"), d.get("pickup_poi"), d.get("directed_to"),
             d.get("created_at"), d.get("updated_at")),
        )
        _recompute_denorm(cur.lastrowid)        # seed the board columns
    return cur.lastrowid


def get_listing(listing_id: int) -> dict | None:
    with _lock:
        row = _conn.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
    return _listing_row_to_dict(row) if row else None


# Board sort modes → SQL ORDER BY. Price/expiry push their NULLs (barter has no
# price; non-auctions have no end time) to the bottom regardless of direction so a
# sort never buries real rows under blanks. Every clause ends with `id` for a
# stable, deterministic page boundary.
_LISTING_SORTS = {
    "recent":     "created_at DESC, id DESC",
    "oldest":     "created_at ASC, id ASC",
    "price_asc":  "sort_price IS NULL, sort_price ASC, id DESC",
    "price_desc": "sort_price IS NULL, sort_price DESC, id DESC",
    "ending":     "ends_at IS NULL, ends_at ASC, id DESC",
}

# Item-kind filter values → the catalog id prefix they map to (the board filters by
# the listing's `item_id` prefix — no catalog join needed, no schema change).
_LISTING_KIND_PREFIX = {"commodity": "commodity:", "ship": "ship:",
                        "item": "item:", "custom": "custom:",
                        "blueprint": "blueprint:"}


def _like_needle(s: str) -> str:
    """A `%…%` LIKE pattern with the metacharacters in `s` escaped (backslash first,
    then % and _), paired with `ESCAPE '\\'` in the SQL so a literal % or _ in a
    search term doesn't act as a wildcard."""
    body = s.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{body}%"


def _listing_filter_sql(mode, item_id, seller_id, status, open_only,
                        q, kind, min_price, max_price,
                        min_quality=None, max_quality=None, band=None, stat=None,
                        bidder_id=None, craftable_by=None, avail=None):
    """Build the shared WHERE clause (+ params) for list_listings / count_listings
    so the browse and count queries can never drift apart. Crafted-quality filters
    (`min_quality`/`max_quality`/`band`/`stat`) read the JSON `attributes` blob with
    SQLite's json functions; a NULL blob (non-crafted listing) never matches them.
    `bidder_id` = listings this member has a live offer/bid/quote on or a struck
    deal in ("my activity"); `craftable_by` = commissions whose recipe is in this
    member's blueprint library (server-side, so it sees past the loaded page)."""
    where, params = [], []
    if mode:
        where.append("mode=?"); params.append(mode)
    if item_id:
        where.append("item_id=?"); params.append(item_id)
    if seller_id:
        where.append("seller_id=?"); params.append(str(seller_id))
    if bidder_id:
        # Their side of the deal-flow: an active offer, an accepted one (pending
        # deal awaiting confirms), or being the bound buyer. Withdrawn/lost
        # offers don't keep a listing in "my activity".
        where.append(
            "(buyer_id=? OR EXISTS (SELECT 1 FROM listing_offers lo "
            "WHERE lo.listing_id=listings.id AND lo.bidder_id=? "
            "AND lo.status IN ('active','accepted')))")
        params += [str(bidder_id), str(bidder_id)]
    if craftable_by:
        where.append(
            "blueprint_key IS NOT NULL AND blueprint_key IN "
            "(SELECT blueprint_key FROM member_blueprints WHERE member_id=?)")
        params.append(str(craftable_by))
    if avail:
        where.append("availability=?"); params.append(avail)
    if status:
        where.append("status=?"); params.append(status)
    elif open_only:
        where.append("status='open'")
    if q:
        where.append("LOWER(item_name) LIKE ? ESCAPE '\\'"); params.append(_like_needle(q))
    prefix = _LISTING_KIND_PREFIX.get(kind)
    if prefix:
        where.append("item_id LIKE ?"); params.append(f"{prefix}%")
    # Price range rides the denormalized sort_price (pure SQL — no post-derivation).
    # A min/max necessarily excludes barter, which has no price.
    if min_price is not None:
        where.append("sort_price IS NOT NULL AND sort_price >= ?"); params.append(min_price)
    if max_price is not None:
        where.append("sort_price IS NOT NULL AND sort_price <= ?"); params.append(max_price)
    # Crafted-quality filters over the JSON attributes blob.
    if min_quality is not None:
        where.append("CAST(json_extract(attributes,'$.quality') AS REAL) >= ?")
        params.append(min_quality)
    if max_quality is not None:
        where.append("CAST(json_extract(attributes,'$.quality') AS REAL) <= ?")
        params.append(max_quality)
    if band is not None:
        # Band is DERIVED from quality (⌈q ÷ 125⌉, floor 1 — #151 decision 3);
        # a pre-#151 blob that stored only a typed band still matches on it.
        # MAX(1, NULL) is NULL in SQLite, so the COALESCE falls through cleanly.
        where.append(
            "COALESCE(MAX(1, CAST((CAST(json_extract(attributes,'$.quality') AS REAL) + 124) "
            "/ 125 AS INTEGER)), json_extract(attributes,'$.band')) = ?")
        params.append(band)
    if stat:
        # Match a listing that carries a crafted stat whose name or value contains the
        # text. IFNULL(...,'[]') makes json_each a no-op on a missing/NULL stats array.
        needle = _like_needle(stat)
        where.append(
            "EXISTS (SELECT 1 FROM json_each(IFNULL(json_extract(listings.attributes,"
            "'$.stats'),'[]')) je WHERE LOWER(json_extract(je.value,'$.name')) LIKE ? "
            "ESCAPE '\\' OR LOWER(json_extract(je.value,'$.value')) LIKE ? ESCAPE '\\')")
        params += [needle, needle]
    return (" WHERE " + " AND ".join(where) if where else ""), params


def list_listings(mode: str | None = None, item_id: str | None = None,
                  seller_id: str | None = None, status: str | None = None,
                  open_only: bool = False, q: str | None = None,
                  kind: str | None = None, min_price: float | None = None,
                  max_price: float | None = None, sort: str = "recent",
                  limit: int | None = None, offset: int = 0,
                  min_quality: float | None = None, max_quality: float | None = None,
                  band: int | None = None, stat: str | None = None,
                  bidder_id: str | None = None,
                  craftable_by: str | None = None,
                  avail: str | None = None) -> tuple[list[dict], int]:
    """Browse listings with optional filters, a sort, and paging. Filters: mode /
    exact item / seller / status (or `open_only`), free-text `q` over the item name,
    item `kind` (catalog-id prefix), a `min_price`/`max_price` band over the
    denormalized sort_price, and the crafted-quality filters
    `min_quality`/`max_quality`/`band`/`stat` over the JSON attributes blob. `sort`
    is one of `_LISTING_SORTS` (default freshest). `limit`/`offset` page the result.
    Returns `(rows, total)` where `total` is the full unpaged match count, so the
    board can show "1–25 of N"."""
    clause, params = _listing_filter_sql(mode, item_id, seller_id, status,
                                         open_only, q, kind, min_price, max_price,
                                         min_quality, max_quality, band, stat,
                                         bidder_id, craftable_by, avail)
    order = _LISTING_SORTS.get(sort, _LISTING_SORTS["recent"])
    sql = f"SELECT * FROM listings{clause} ORDER BY {order}"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"; params = [*params, int(limit), int(max(0, offset))]
    with _lock:
        rows = _conn.execute(sql, params).fetchall()
        if limit is None:
            total = len(rows)
        else:
            cparams = params[:-2]               # drop LIMIT/OFFSET for the count
            total = _conn.execute(
                f"SELECT COUNT(*) AS c FROM listings{clause}", cparams).fetchone()["c"]
    return [_listing_row_to_dict(r) for r in rows], int(total)


def update_listing(listing_id: int, fields: dict, updated_at: str) -> bool:
    """Replace editable columns of a listing (seller/admin check is the caller's
    job). Only keys present in `fields` (and in the editable set) are written."""
    cols = [c for c in _LISTING_EDITABLE if c in fields]
    if not cols:
        return False
    sets = ", ".join(f"{c}=?" for c in cols)
    vals = [_j(fields[c]) if c in _LISTING_JSON else fields[c] for c in cols]
    with _lock, _conn:
        cur = _conn.execute(
            f"UPDATE listings SET {sets}, updated_at=? WHERE id=?",
            (*vals, updated_at, listing_id))
        _recompute_denorm(listing_id)           # price/start edits move sort_price
    return cur.rowcount > 0


def settle_listing(listing_id: int, buyer_id: str | None, status: str,
                   updated_at: str) -> bool:
    """Move a listing to `pending` with its buyer (a deal struck), or flip status
    for an expiry/cancel. Resets the dual-confirm flags when a new deal starts."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE listings SET status=?, buyer_id=?, seller_confirmed=0, "
            "buyer_confirmed=0, updated_at=? WHERE id=?",
            (status, str(buyer_id) if buyer_id is not None else None,
             updated_at, listing_id))
        _recompute_denorm(listing_id)           # keep the board count/price in step
    return cur.rowcount > 0


def confirm_listing(listing_id: int, side: str, updated_at: str,
                    completed_at: str | None = None) -> tuple[bool, bool]:
    """Record one side's handoff confirmation (`side` is 'seller' or 'buyer'). The
    deal is flipped to completed **atomically here** — inside this transaction,
    keyed off the OTHER side's current flag — rather than the caller deciding from
    an earlier read. That closes a race where buyer and seller confirming at once
    (or a double-submit) both saw the other flag still 0 and left the deal stuck
    `pending` with both flags set. `completed_at` is the timestamp to stamp if this
    confirm completes it (falls back to `updated_at`). Returns (updated, completed)."""
    col = "seller_confirmed" if side == "seller" else "buyer_confirmed"
    other_col = "buyer_confirmed" if side == "seller" else "seller_confirmed"
    with _lock, _conn:
        cur_row = _conn.execute(
            f"SELECT {other_col} AS other_flag, status FROM listings WHERE id=?",
            (listing_id,)).fetchone()
        if cur_row is None:
            return (False, False)
        completed = bool(cur_row["other_flag"]) and cur_row["status"] == "pending"
        sets = f"{col}=1, updated_at=?"
        params: list = [updated_at]
        if completed:
            # Freeze the agreed aUEC: every struck sale/auction leaves one accepted
            # offer holding the price; barter's accepted offer carries no amount.
            row = _conn.execute(
                "SELECT amount_auec FROM listing_offers WHERE listing_id=? "
                "AND status='accepted' ORDER BY id DESC LIMIT 1", (listing_id,)).fetchone()
            sets += ", status='completed', completed_at=?, final_auec=?"
            params += [completed_at or updated_at, row["amount_auec"] if row else None]
        params.append(listing_id)
        cur = _conn.execute(f"UPDATE listings SET {sets} WHERE id=?", params)
        _recompute_denorm(listing_id)
    return (cur.rowcount > 0, completed)


def set_listing_status(listing_id: int, status: str, updated_at: str) -> bool:
    """Flip just the status (used by the lazy auction-expiry recompute on read)."""
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE listings SET status=?, updated_at=? WHERE id=?",
            (status, updated_at, listing_id))
        _recompute_denorm(listing_id)
    return cur.rowcount > 0


def bump_listing_views(listing_id: int) -> None:
    """Count a non-seller detail view. A raw counter, not analytics — no viewer
    identity is stored."""
    with _lock, _conn:
        _conn.execute("UPDATE listings SET views=views+1 WHERE id=?", (listing_id,))


def touch_listing(listing_id: int, updated_at: str) -> bool:
    """Refresh a listing's `updated_at` without changing anything else — the
    one-click renew that clears the board's stale badge."""
    with _lock, _conn:
        cur = _conn.execute("UPDATE listings SET updated_at=? WHERE id=?",
                            (updated_at, listing_id))
    return cur.rowcount > 0


def delete_listing(listing_id: int) -> bool:
    """Hard-delete a listing and its offers."""
    with _lock, _conn:
        _conn.execute("DELETE FROM listing_offers WHERE listing_id=?", (listing_id,))
        cur = _conn.execute("DELETE FROM listings WHERE id=?", (listing_id,))
    return cur.rowcount > 0


def list_completed_listings(since: str | None = None) -> list[dict]:
    """Completed marketplace deals for guild market stats. `since` (ISO ts) limits
    to deals completed on/after it; None = all-time. Freshest first. Mirrors
    list_all_completed_runs — the derivation lives in nav_core."""
    sql = "SELECT * FROM listings WHERE status='completed'"
    params: list = []
    if since:
        sql += " AND completed_at >= ?"
        params.append(since)
    sql += " ORDER BY completed_at DESC"
    with _lock:
        rows = _conn.execute(sql, params).fetchall()
    return [_listing_row_to_dict(r) for r in rows]


def item_holders(item_id: str, exclude: str | None = None, limit: int = 15) -> list[str]:
    """Members whose Resource Manager holdings include this item (qty > 0),
    biggest stash first — the audience for a buy-order match alert. `exclude`
    drops the poster (no point telling a buyer about their own stock)."""
    with _lock:
        rows = _conn.execute(
            "SELECT owner_id, SUM(qty) AS total FROM inventory WHERE item_id=? "
            "GROUP BY owner_id HAVING total > 0 ORDER BY total DESC LIMIT ?",
            (item_id, int(limit) + 1)).fetchall()
    return [str(r["owner_id"]) for r in rows
            if str(r["owner_id"]) != str(exclude)][:limit]


def market_trend_rows(since_iso: str) -> dict:
    """Raw aggregates for the org market-trends panel: open listing counts per
    (item, mode) and settled per-unit deal prices since `since_iso`. Shaping
    (medians, top-N) happens in app code."""
    with _lock:
        open_rows = _conn.execute(
            "SELECT item_id, item_name, mode, COUNT(*) AS n FROM listings "
            "WHERE status='open' GROUP BY item_id, mode").fetchall()
        deals = _conn.execute(
            "SELECT item_id, item_name, final_auec, qty, completed_at FROM listings "
            "WHERE status='completed' AND final_auec IS NOT NULL "
            "AND completed_at >= ? ORDER BY completed_at DESC",
            (since_iso,)).fetchall()
    return {"open": [dict(r) for r in open_rows], "deals": [dict(r) for r in deals]}


def item_deal_prices(item_id: str, limit: int = 50) -> list[dict]:
    """Settled aUEC prices for one item, freshest first: the org's own price
    memory. final_auec is the ACCEPTED amount (a below-ask offer records what
    was really paid), so this is deals, not asks. Barter completions carry no
    final_auec and drop out."""
    with _lock:
        rows = _conn.execute(
            "SELECT final_auec, qty, completed_at FROM listings "
            "WHERE status='completed' AND item_id=? AND final_auec IS NOT NULL "
            "ORDER BY completed_at DESC LIMIT ?",
            (item_id, int(limit))).fetchall()
    return [dict(r) for r in rows]


def completed_deals_count(member_id: str) -> int:
    """How many listings a member has completed as seller or buyer — the only
    reputation signal in v1 (derived, never stored)."""
    did = str(member_id)
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) AS c FROM listings WHERE status='completed' "
            "AND (seller_id=? OR buyer_id=?)", (did, did)).fetchone()
    return int(row["c"] or 0)


def completed_deals_counts(member_ids) -> dict:
    """Completed-deals count for several members in one query — the board's
    reputation signal without an N+1 (one query for the whole page's sellers).
    Returns {member_id: count}; a member with no completed deals maps to 0."""
    ids = [str(m) for m in dict.fromkeys(member_ids) if m]
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    with _lock:
        rows = _conn.execute(
            f"SELECT seller_id, buyer_id FROM listings WHERE status='completed' "
            f"AND (seller_id IN ({ph}) OR buyer_id IN ({ph}))", (*ids, *ids)).fetchall()
    counts = {i: 0 for i in ids}
    idset = set(ids)
    for r in rows:
        if r["seller_id"] in idset:
            counts[r["seller_id"]] += 1
        if r["buyer_id"] in idset:
            counts[r["buyer_id"]] += 1
    return counts


def add_offer(listing_id: int, bidder_id: str, amount_auec: float | None,
              offer_item_id: str | None, offer_item_name: str | None,
              offer_note: str | None, created_at: str) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO listing_offers (listing_id, bidder_id, amount_auec, "
            "offer_item_id, offer_item_name, offer_note, status, created_at) "
            "VALUES (?,?,?,?,?,?,'active',?)",
            (listing_id, str(bidder_id), amount_auec, offer_item_id,
             offer_item_name, offer_note, created_at))
        _recompute_denorm(listing_id)           # offer_count++ / auction high bid
    return cur.lastrowid


def get_offer(offer_id: int) -> dict | None:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM listing_offers WHERE id=?", (offer_id,)).fetchone()
    return dict(row) if row else None


def list_offers(listing_id: int) -> list[dict]:
    """All offers on a listing, oldest first (so equal-amount bids tie-break by
    arrival — the rule derive_auction_state pins)."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM listing_offers WHERE listing_id=? "
            "ORDER BY created_at ASC, id ASC", (listing_id,)).fetchall()
    return [dict(r) for r in rows]


def set_offer_status(offer_id: int, status: str) -> bool:
    with _lock, _conn:
        cur = _conn.execute(
            "UPDATE listing_offers SET status=? WHERE id=?", (status, offer_id))
        row = _conn.execute(
            "SELECT listing_id FROM listing_offers WHERE id=?", (offer_id,)).fetchone()
        if row is not None:
            _recompute_denorm(row["listing_id"])    # withdraw/accept moves count/bid
    return cur.rowcount > 0


def reject_other_offers(listing_id: int, keep_offer_id: int) -> None:
    """Mark every active offer on a listing 'lost' except the accepted one (called
    when a deal is struck so the losing bids stop showing as open)."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE listing_offers SET status='lost' WHERE listing_id=? "
            "AND id!=? AND status='active'", (listing_id, keep_offer_id))
        _recompute_denorm(listing_id)


# --- account deletion (privacy: erase a member) ----------------------------


def delete_member(discord_id: str, player_ids: set[int]) -> dict:
    """Erase a member's personal data for an account-deletion request, in one
    transaction. Their *contributions* (custom POIs / observations) are kept for
    the org but de-identified: owner_id/owner_handle are nulled for every
    PlayerID the member owned. Everything personal — watcher tokens, saved ships,
    cargo runs, the handle->Discord bindings, and the hauling-session marker — is
    hard-deleted. Returns per-table counts; the caller mirrors these changes in
    the in-memory caches under the hub lock."""
    did = str(discord_id)
    counts = {"pois_anonymized": 0, "pois_deleted": 0, "observations_anonymized": 0}
    with _lock, _conn:
        if player_ids:
            marks = ",".join("?" * len(player_ids))
            ids = list(player_ids)
            # Private POIs were never shared with the org, so de-identifying them
            # would just leave invisible orphans — hard-delete them instead.
            counts["pois_deleted"] = _conn.execute(
                f"DELETE FROM custom_pois "
                f"WHERE private=1 AND owner_id IN ({marks})", ids).rowcount
            counts["pois_anonymized"] = _conn.execute(
                f"UPDATE custom_pois SET owner_id=NULL, owner_handle=NULL "
                f"WHERE owner_id IN ({marks})", ids).rowcount
            counts["observations_anonymized"] = _conn.execute(
                f"UPDATE observations SET owner_id=NULL, owner_handle=NULL "
                f"WHERE owner_id IN ({marks})", ids).rowcount
        counts["tokens"] = _conn.execute(
            "DELETE FROM watcher_tokens WHERE discord_id=?", (did,)).rowcount
        counts["calendar_feeds"] = _conn.execute(
            "DELETE FROM calendar_feeds WHERE discord_id=?", (did,)).rowcount
        counts["ships"] = _conn.execute(
            "DELETE FROM user_ships WHERE discord_id=?", (did,)).rowcount
        counts["runs"] = _conn.execute(
            "DELETE FROM runs WHERE discord_id=?", (did,)).rowcount
        counts["handles"] = _conn.execute(
            "DELETE FROM handles WHERE discord_id=?", (did,)).rowcount
        # Inventory pledges are personal holdings — hard-delete them, withdrawing
        # any goal allocations drawn from them first so none dangle.
        _conn.execute(
            "DELETE FROM inventory_allocations WHERE inventory_id IN "
            "(SELECT id FROM inventory WHERE owner_id=?)", (did,))
        counts["inventory"] = _conn.execute(
            "DELETE FROM inventory WHERE owner_id=?", (did,)).rowcount
        # The member's blueprint library is personal — drop it.
        counts["blueprints"] = _conn.execute(
            "DELETE FROM member_blueprints WHERE member_id=?", (did,)).rowcount
        # Personal goals were never shared — hard-delete them (and their
        # allocations) rather than leave de-identified orphans nobody can see.
        _conn.execute(
            "DELETE FROM inventory_allocations WHERE goal_id IN "
            "(SELECT id FROM goals WHERE creator_id=? AND visibility='personal')", (did,))
        counts["goals_deleted"] = _conn.execute(
            "DELETE FROM goals WHERE creator_id=? AND visibility='personal'", (did,)).rowcount
        # Org goals + custom catalog items are shared reference data — keep them but
        # de-identify the creator (mirrors how shared POIs are anonymized).
        counts["goals_anonymized"] = _conn.execute(
            "UPDATE goals SET creator_id='' WHERE creator_id=?", (did,)).rowcount
        _conn.execute(
            "UPDATE catalog_items SET creator_id='' WHERE creator_id=?", (did,))
        # Calls for help say where someone was and when: delete theirs, and take
        # them off the closed calls they answered.
        counts["help_calls"] = _conn.execute(
            "DELETE FROM help_calls WHERE caller=?", (did,)).rowcount
        for row in _conn.execute(
                "SELECT id, responders, restarted FROM help_calls").fetchall():
            old = [_u(row["responders"]) or [], _u(row["restarted"]) or []]
            new = [[u for u in ids if u != did] for ids in old]
            if new != old:
                _conn.execute("UPDATE help_calls SET responders=?, restarted=? WHERE id=?",
                              (_j(new[0]), _j(new[1]), row["id"]))
        # Marketplace listings are personal member-to-member sales — hard-delete the
        # member's own listings (and their offers), and their bids on others'.
        # Where they were merely a buyer, de-identify rather than delete the seller's
        # record (mirrors how shared POIs are anonymized, not removed).
        _conn.execute(
            "DELETE FROM listing_offers WHERE listing_id IN "
            "(SELECT id FROM listings WHERE seller_id=?)", (did,))
        _conn.execute("DELETE FROM listing_offers WHERE bidder_id=?", (did,))
        counts["listings"] = _conn.execute(
            "DELETE FROM listings WHERE seller_id=?", (did,)).rowcount
        _conn.execute(
            "UPDATE listings SET buyer_id=NULL WHERE buyer_id=?", (did,))
        _conn.execute("DELETE FROM meta WHERE key=?",
                      (f"cargo_session_start:{did}",))
        # Drop the persisted Discord identity row (names + primary handle +
        # directory preference). Re-login re-creates a fresh stub via upsert_member.
        counts["member"] = _conn.execute(
            "DELETE FROM members WHERE discord_id=?", (did,)).rowcount
    return counts


# --- one-time migration from the legacy JSON files -------------------------


# --- Group Finder / LFG board (#19) -----------------------------------------


def _lfg_row_to_dict(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "poster": r["poster"], "direction": r["direction"],
        "tags": _u(r["tags"]) or [], "slots": r["slots"], "note": r["note"] or "",
        "rally": r["rally"], "comms": bool(r["comms"]),
        "responders": _u(r["responders"]) or [], "created": r["created"],
    }


def lfg_all() -> list[dict]:
    """Every persisted LFG entry, for seeding the in-memory board at boot."""
    with _lock:
        rows = _conn.execute("SELECT * FROM lfg").fetchall()
    return [_lfg_row_to_dict(r) for r in rows]


def lfg_upsert(e: dict) -> None:
    """Persist one entry (insert on post, replace on join/leave)."""
    with _lock, _conn:
        _conn.execute(
            "INSERT OR REPLACE INTO lfg "
            "(id,poster,direction,tags,slots,note,rally,comms,responders,created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (e["id"], e["poster"], e["direction"], _j(e.get("tags") or []),
             e.get("slots"), e.get("note") or "", e.get("rally"),
             1 if e.get("comms") else 0, _j(e.get("responders") or []), e["created"]),
        )


def lfg_delete(ids) -> None:
    """Remove one entry (int) or several (iterable of ids)."""
    ids = [ids] if isinstance(ids, int) else list(ids)
    if not ids:
        return
    with _lock, _conn:
        _conn.executemany("DELETE FROM lfg WHERE id=?", [(i,) for i in ids])


def lfg_delete_for(poster: str) -> None:
    """Remove every entry a member posted."""
    with _lock, _conn:
        _conn.execute("DELETE FROM lfg WHERE poster=?", (poster,))


# --- Pirate danger warnings (#24) -------------------------------------------


def _warning_row_to_dict(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "poster": r["poster"], "kind": r["kind"],
        "threat": r["threat"], "severity": r["severity"], "system": r["system"],
        "anchor_a_poi": r["anchor_a_poi"], "anchor_b_poi": r["anchor_b_poi"],
        "location": r["location"] or "", "note": r["note"] or "",
        "confirmations": _u(r["confirmations"]) or [], "created": r["created"],
    }


def warnings_all() -> list[dict]:
    """Every persisted warning, for seeding the in-memory board at boot."""
    with _lock:
        rows = _conn.execute("SELECT * FROM pirate_warnings").fetchall()
    return [_warning_row_to_dict(r) for r in rows]


def warning_upsert(e: dict) -> None:
    """Persist one warning (insert on post, replace on confirm/refresh)."""
    with _lock, _conn:
        _conn.execute(
            "INSERT OR REPLACE INTO pirate_warnings "
            "(id,poster,kind,threat,severity,system,anchor_a_poi,anchor_b_poi,"
            "location,note,confirmations,created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (e["id"], e["poster"], e["kind"], e["threat"], e["severity"],
             e.get("system"), e.get("anchor_a_poi"), e.get("anchor_b_poi"),
             e.get("location") or "", e.get("note") or "",
             _j(e.get("confirmations") or []), e["created"]),
        )


def warning_delete(ids) -> None:
    """Remove one warning (int) or several (iterable of ids)."""
    ids = [ids] if isinstance(ids, int) else list(ids)
    if not ids:
        return
    with _lock, _conn:
        _conn.executemany("DELETE FROM pirate_warnings WHERE id=?", [(i,) for i in ids])


def warning_delete_for(poster: str) -> None:
    """Remove every warning a member posted (e.g. an admin purging a member)."""
    with _lock, _conn:
        _conn.execute("DELETE FROM pirate_warnings WHERE poster=?", (poster,))


# --- Call for help (#52) ----------------------------------------------------


_HELP_COLS = ("caller", "kind", "details", "place", "poi_id", "system", "shard", "fix_t",
              "responders", "restarted", "created", "expires", "closed", "close_reason",
              "discord_msg", "discord_thread", "position", "place_auto")


def _help_row_to_dict(r: sqlite3.Row) -> dict:
    out = {"id": r["id"], **{c: r[c] for c in _HELP_COLS}}
    out["details"] = out["details"] or ""
    out["responders"] = _u(r["responders"]) or []
    out["restarted"] = _u(r["restarted"]) or []
    out["position"] = _u(r["position"]) or None
    out["place_auto"] = bool(r["place_auto"])
    return out


def _help_values(c: dict) -> list:
    return [_j(c.get(k) or []) if k in ("responders", "restarted")
            else (_j(c[k]) if c.get(k) else None) if k == "position"
            else c.get(k) for k in _HELP_COLS]


def help_open_calls() -> list[dict]:
    """Every call still open, for seeding the in-memory board at boot."""
    with _lock:
        rows = _conn.execute("SELECT * FROM help_calls WHERE closed IS NULL").fetchall()
    return [_help_row_to_dict(r) for r in rows]


def help_get(call_id: int) -> dict | None:
    with _lock:
        r = _conn.execute("SELECT * FROM help_calls WHERE id=?", (call_id,)).fetchone()
    return _help_row_to_dict(r) if r else None


def help_insert(c: dict) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            f"INSERT INTO help_calls ({','.join(_HELP_COLS)}) "
            f"VALUES ({','.join('?' * len(_HELP_COLS))})", _help_values(c))
        return int(cur.lastrowid)


def help_update(c: dict) -> None:
    with _lock, _conn:
        _conn.execute(
            f"UPDATE help_calls SET {','.join(k + '=?' for k in _HELP_COLS)} WHERE id=?",
            [*_help_values(c), c["id"]])


def help_purge(closed_before: float) -> None:
    """Delete calls that closed before a time (30-day retention)."""
    with _lock, _conn:
        _conn.execute("DELETE FROM help_calls WHERE closed IS NOT NULL AND closed < ?",
                      (closed_before,))


def _stock_row_to_dict(r) -> dict:
    return {
        "id": r["id"], "poi_id": r["poi_id"], "terminal": r["terminal"] or "",
        "commodity": r["commodity"], "side": r["side"] or "supply",
        "kind": r["kind"], "scu": r["scu"],
        "poster": r["poster"], "poster_name": r["poster_name"] or "",
        "created": r["created"],
    }


def stock_report_save(e: dict) -> int:
    """File one stock report, replacing any live report for the same
    (poi_id, commodity, side) — the newest observation on that side is the only
    one that matters; a supply and a demand report on the same terminal +
    commodity coexist. Returns the new row id."""
    side = e.get("side") or "supply"
    with _lock, _conn:
        _conn.execute(
            "DELETE FROM stock_reports "
            "WHERE poi_id=? AND lower(commodity)=lower(?) AND side=?",
            (e["poi_id"], e["commodity"], side))
        cur = _conn.execute(
            "INSERT INTO stock_reports "
            "(poi_id,terminal,commodity,side,kind,scu,poster,poster_name,created) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (e["poi_id"], e.get("terminal") or "", e["commodity"], side,
             e["kind"], e.get("scu"), e["poster"], e.get("poster_name") or "",
             e["created"]))
        return cur.lastrowid


def stock_report_delete(poi_id: int, commodity: str, side: str) -> bool:
    """Clear the live report for one (poi, commodity, side) — the evidence-based
    retraction: a member just observed the shelf back at (or beyond) the feed's
    figure, so the cap must not outlive the shortage it described."""
    with _lock, _conn:
        cur = _conn.execute(
            "DELETE FROM stock_reports "
            "WHERE poi_id=? AND lower(commodity)=lower(?) AND side=?",
            (poi_id, commodity, side))
    return cur.rowcount > 0


def stock_reports_since(cutoff: float) -> list[dict]:
    """The live stock board: every report filed after `cutoff` (epoch seconds),
    freshest first. Expired rows are pruned in the same pass so the table never
    accumulates."""
    with _lock, _conn:
        _conn.execute("DELETE FROM stock_reports WHERE created < ?", (cutoff,))
        rows = _conn.execute(
            "SELECT * FROM stock_reports ORDER BY created DESC").fetchall()
    return [_stock_row_to_dict(r) for r in rows]


def stock_reports_clear() -> int:
    """Admin wipe of the stock board. Returns rows removed."""
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM stock_reports")
        return cur.rowcount


# --- container availability reports (#46 follow-up) -------------------------


def _container_row_to_dict(r) -> dict:
    return {
        "id": r["id"], "commodity": r["commodity"], "size": r["size"],
        "available": bool(r["available"]), "poi_id": r["poi_id"],
        "terminal": r["terminal"] or "", "poster": r["poster"],
        "poster_name": r["poster_name"] or "", "created": r["created"],
    }


def container_report_save(e: dict) -> int:
    """File one container-availability report, replacing any live row for the
    same (commodity, size) — the newest look at the kiosk is the only one that
    matters, and a later 'it's there after all' must be able to undo an earlier
    'it's absent'. Returns the new row id."""
    with _lock, _conn:
        _conn.execute(
            "DELETE FROM container_reports WHERE lower(commodity)=lower(?) AND size=?",
            (e["commodity"], int(e["size"])))
        cur = _conn.execute(
            "INSERT INTO container_reports "
            "(commodity,size,available,poi_id,terminal,poster,poster_name,created) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (e["commodity"], int(e["size"]), 1 if e.get("available") else 0,
             e.get("poi_id"), e.get("terminal") or "", e["poster"],
             e.get("poster_name") or "", e["created"]))
        return cur.lastrowid


def container_reports_since(cutoff: float) -> list[dict]:
    """Live container reports: everything filed after `cutoff` (epoch seconds),
    freshest first, pruning expired rows in the same pass."""
    with _lock, _conn:
        _conn.execute("DELETE FROM container_reports WHERE created < ?", (cutoff,))
        rows = _conn.execute(
            "SELECT * FROM container_reports ORDER BY created DESC").fetchall()
    return [_container_row_to_dict(r) for r in rows]


def container_reports_clear() -> int:
    """Admin wipe of the container-availability board. Returns rows removed."""
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM container_reports")
        return cur.rowcount


# --- survey depletion reports (#37 slice 2) ---------------------------------


def survey_depletion_save(e: dict) -> int:
    """File one ⛏ mined-out report, replacing any live report for the same
    cluster key (case-insensitive — keys are slugs/SVY ids). Returns the new
    row id."""
    with _lock, _conn:
        _conn.execute("DELETE FROM survey_depletion WHERE lower(key)=lower(?)",
                      (e["key"],))
        cur = _conn.execute(
            "INSERT INTO survey_depletion (key,system,poster,poster_name,created) "
            "VALUES (?,?,?,?,?)",
            (e["key"], e["system"], e["poster"], e.get("poster_name") or "",
             e["created"]))
        return cur.lastrowid


def survey_depletion_since(cutoff: float) -> list[dict]:
    """Live mined-out reports filed after `cutoff`, freshest first; expired
    rows are pruned in the same pass (the stock-report discipline)."""
    with _lock, _conn:
        _conn.execute("DELETE FROM survey_depletion WHERE created < ?", (cutoff,))
        rows = _conn.execute(
            "SELECT * FROM survey_depletion ORDER BY created DESC").fetchall()
    return [{"id": r["id"], "key": r["key"], "system": r["system"],
             "poster": r["poster"], "poster_name": r["poster_name"] or "",
             "created": r["created"]} for r in rows]


def survey_depletion_clear(system: str | None = None) -> int:
    """Admin wipe of the mined-out board (optionally one system's)."""
    with _lock, _conn:
        cur = (_conn.execute("DELETE FROM survey_depletion WHERE system=?",
                             (system,)) if system
               else _conn.execute("DELETE FROM survey_depletion"))
        return cur.rowcount


def _meta_get(key: str):
    with _lock:
        row = _conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _meta_set(key: str, value: str) -> None:
    with _lock, _conn:
        _conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES (?,?)", (key, value))


# --- settings (key/value in the meta table) --------------------------------


def get_setting(key: str, default: str | None = None) -> str | None:
    v = _meta_get(key)
    return default if v is None else v


def set_setting(key: str, value: str) -> None:
    _meta_set(key, value)


def import_legacy_json(data_dir, observation_categories) -> None:
    """One-time import of the old per-file JSON into the DB. Guarded by a meta
    flag so it runs exactly once (even if the user later deletes every row),
    and the JSON files are left in place as a backup."""
    if _meta_get("legacy_imported"):
        return

    def _read(name):
        try:
            return json.loads((data_dir / name).read_text())
        except (OSError, ValueError):
            return []

    for d in _read("custom_pois.json"):
        try:
            add_custom_poi(d)
        except (sqlite3.Error, KeyError, TypeError) as exc:
            print(f"[sc-nav] legacy custom POI import skipped: {exc}")

    for category, spec in observation_categories.items():
        for d in _read(spec["file"]):
            d = dict(d)
            d.setdefault("category", category)
            try:
                add_observation(d)
            except (sqlite3.Error, KeyError, TypeError) as exc:
                print(f"[sc-nav] legacy observation import skipped: {exc}")

    for h in _read("handles.json"):
        try:
            upsert_handle(h)
        except (sqlite3.Error, KeyError) as exc:
            print(f"[sc-nav] legacy handle import skipped: {exc}")

    for t in _read("watcher_tokens.json"):
        try:
            add_token(t)
        except (sqlite3.Error, KeyError) as exc:
            print(f"[sc-nav] legacy token import skipped: {exc}")

    _meta_set("legacy_imported", "1")
    print("[sc-nav] legacy JSON imported into SQLite")


# ---------------------------------------------------------------------------
# Trade transaction capture (#41) — see docs/trade-transaction-capture.md
# ---------------------------------------------------------------------------


def trade_txn_save(e: dict) -> tuple[int, bool]:
    """Store one log-observed transaction. Dedup on the natural key (member +
    log timestamp + side + guid + total): the watcher re-sends failed batches,
    and a resend must never double-file. Returns (row id, created?)."""
    with _lock, _conn:
        row = _conn.execute(
            "SELECT id FROM trade_transactions WHERE member_id=? AND t=? AND "
            "side=? AND resource_guid=? AND total=?",
            (e["member_id"], e["t"], e["side"], e["resource_guid"],
             e["total"])).fetchone()
        if row:
            return row["id"], False
        auto = e.get("auto_load")
        cur = _conn.execute(
            "INSERT INTO trade_transactions (member_id,t,side,resource_guid,"
            "commodity,shop_name,shop_id,poi_id,scu,unit_price,total,auto_load,"
            "box_size,box_count,created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (e["member_id"], e["t"], e["side"], e["resource_guid"],
             e.get("commodity"), e["shop_name"], e.get("shop_id"),
             e.get("poi_id"), e.get("scu"),
             e.get("unit_price"), e.get("total"),
             None if auto is None else int(auto),
             e.get("box_size"), e.get("box_count"), e["created"]))
        return cur.lastrowid, True


def trade_txn_get(txn_id: int, member_id: int) -> dict | None:
    """One transaction, scoped to its owner (a txn_id from a request body must
    never reach another member's row)."""
    with _lock:
        row = _conn.execute(
            "SELECT * FROM trade_transactions WHERE id=? AND member_id=?",
            (txn_id, member_id)).fetchone()
    return dict(row) if row else None


def trade_txn_consume(txn_id: int, member_id: int, *, commodity: str | None,
                      poi_id: int | None, run_id, leg: int) -> None:
    """Stamp the run leg that confirmed this transaction, plus any resolution
    the confirm just established."""
    with _lock, _conn:
        _conn.execute(
            "UPDATE trade_transactions SET commodity=COALESCE(?,commodity), "
            "poi_id=COALESCE(?,poi_id), run_id=?, leg=? "
            "WHERE id=? AND member_id=?",
            (commodity, poi_id, run_id, leg, txn_id, member_id))


def guid_commodity(guid: str) -> str | None:
    """The learned commodity name for a resource guid, or None."""
    with _lock:
        row = _conn.execute(
            "SELECT commodity FROM commodity_guids WHERE guid=?",
            (guid,)).fetchone()
    return row["commodity"] if row else None


def guid_mapping_confirm(guid: str, commodity: str, now: float) -> None:
    """Record one validated guid→commodity observation. Agreement increments
    `confirms`; disagreement leaves the incumbent alone — the first validated
    mapping wins, and a genuinely wrong one is an admin DELETE, not a race."""
    with _lock, _conn:
        row = _conn.execute("SELECT commodity FROM commodity_guids WHERE guid=?",
                            (guid,)).fetchone()
        if row is None:
            _conn.execute(
                "INSERT INTO commodity_guids (guid,commodity,confirms,created) "
                "VALUES (?,?,1,?)", (guid, commodity, now))
        elif row["commodity"].lower() == commodity.lower():
            _conn.execute(
                "UPDATE commodity_guids SET confirms=confirms+1 WHERE guid=?",
                (guid,))


def shop_poi(shop_name: str, shop_id: str | None = None) -> int | None:
    """The learned POI id for a log shop, or None. See `shop_mapping`."""
    row = shop_mapping(shop_name, shop_id)
    return row["poi_id"] if row else None


def shop_mapping_confirm(shop_name: str, poi_id: int, now: float,
                         shop_id: str | None = None) -> None:
    """Same policy as guid_mapping_confirm, for shop→POI — but keyed on the
    kiosk's stable `shop_id` when the watcher sends one.

    The name row is still maintained, for watchers too old to report an id, and
    it now carries an `ambiguous` flag. A name is marked ambiguous the moment it
    is confirmed at a second POI, or under a second shop id — either proves the
    name is a prefab shared by several terminals, and a shared name must stop
    resolving rather than keep answering with whichever place was seen first."""
    with _lock, _conn:
        if shop_id:
            row = _conn.execute("SELECT poi_id FROM shop_ids WHERE shop_id=?",
                                (shop_id,)).fetchone()
            if row is None:
                _conn.execute(
                    "INSERT INTO shop_ids (shop_id,poi_id,confirms,created) "
                    "VALUES (?,?,1,?)", (shop_id, poi_id, now))
            elif row["poi_id"] == poi_id:
                _conn.execute(
                    "UPDATE shop_ids SET confirms=confirms+1 WHERE shop_id=?",
                    (shop_id,))
        row = _conn.execute(
            "SELECT poi_id, shop_id FROM shop_pois WHERE shop_name=?",
            (shop_name,)).fetchone()
        if row is None:
            _conn.execute(
                "INSERT INTO shop_pois (shop_name,poi_id,shop_id,confirms,created) "
                "VALUES (?,?,?,1,?)", (shop_name, poi_id, shop_id, now))
        elif row["poi_id"] != poi_id or (
                shop_id and row["shop_id"] and row["shop_id"] != shop_id):
            _conn.execute(
                "UPDATE shop_pois SET ambiguous=1 WHERE shop_name=?", (shop_name,))
        else:
            _conn.execute(
                "UPDATE shop_pois SET confirms=confirms+1, shop_id=COALESCE(shop_id,?) "
                "WHERE shop_name=?", (shop_id, shop_name))


def price_report_save(e: dict) -> int:
    """Append one observed-price row to the #39 §6.1 ledger."""
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO price_reports (terminal_id,poi_id,commodity,side,"
            "price,scu,is_missing,reporter,reporter_name,created) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (e.get("terminal_id"), e.get("poi_id"), e["commodity"], e["side"],
             e.get("price"), e.get("scu"), 1 if e.get("is_missing") else 0,
             e.get("reporter"), e.get("reporter_name") or "", e["created"]))
        return cur.lastrowid


def price_reports_clear(reporter: str | None = None) -> int:
    """Admin purge of the observed-price ledger, org-wide or for one reporter.

    The overlay re-applies this ledger onto the feed on every rebuild, so a bad
    (or fabricated) run of reports outlives restarts and feed refreshes. Without
    this, the only way to retire them was hand-editing SQLite. Scoping to a
    `reporter` is the surgical version: drop one member's reports and leave
    everyone else's evidence intact. Returns rows removed."""
    with _lock, _conn:
        cur = (_conn.execute("DELETE FROM price_reports WHERE reporter=?",
                             (reporter,)) if reporter
               else _conn.execute("DELETE FROM price_reports"))
        return cur.rowcount


def price_reports_for(poi_id: int | None = None, limit: int = 100) -> list[dict]:
    """Recent price observations, freshest first — the ledger reader the #39
    slice-0 overlay will grow into; today it serves tests and admin curiosity."""
    with _lock:
        if poi_id is None:
            rows = _conn.execute(
                "SELECT * FROM price_reports ORDER BY created DESC LIMIT ?",
                (limit,)).fetchall()
        else:
            rows = _conn.execute(
                "SELECT * FROM price_reports WHERE poi_id=? "
                "ORDER BY created DESC LIMIT ?", (poi_id, limit)).fetchall()
    return [dict(r) for r in rows]


def guid_mapping(guid: str) -> dict | None:
    """Full guid→commodity mapping row (incl. `confirms`), or None."""
    with _lock:
        row = _conn.execute("SELECT * FROM commodity_guids WHERE guid=?",
                            (guid,)).fetchone()
    return dict(row) if row else None


def shop_mapping(shop_name: str, shop_id: str | None = None) -> dict | None:
    """Full shop→POI mapping row (incl. `confirms`), or None.

    Prefers the shop-id mapping — the only one that actually identifies a
    terminal. Falls back to the name for older watchers, but NOT once that name
    has been seen at more than one place: answering from a prefab name shared by
    two stations is exactly how a price ends up filed against the wrong one."""
    with _lock:
        if shop_id:
            row = _conn.execute("SELECT * FROM shop_ids WHERE shop_id=?",
                                (shop_id,)).fetchone()
            if row:
                return dict(row)
        row = _conn.execute(
            "SELECT * FROM shop_pois WHERE shop_name=? AND COALESCE(ambiguous,0)=0",
            (shop_name,)).fetchone()
    return dict(row) if row else None


def latest_org_prices() -> list[dict]:
    """#39 slice 0 overlay reader: the newest real price observation per
    (poi_id, commodity, side). `is_missing` rows are ledger-only — the stock
    board owns absence semantics; mixing them in here would duplicate them."""
    with _lock:
        rows = _conn.execute(
            "SELECT * FROM price_reports "
            "WHERE is_missing=0 AND price IS NOT NULL AND poi_id IS NOT NULL "
            "ORDER BY created ASC").fetchall()
    latest: dict[tuple, dict] = {}
    for r in rows:                       # ASC + overwrite = newest per key wins
        d = dict(r)
        latest[(d["poi_id"], (d["commodity"] or "").lower(), d["side"])] = d
    return list(latest.values())


# ---- Intelligence (#50, slice 1: the Library) ----
# Entries are drafts until published. A draft has no revisions (autosave
# overwrites it); publishing writes rev 1, and every later save of a published
# entry writes rev n+1 with the full text, so history, diffs and revert never
# need to replay anything.

class IntelConflict(Exception):
    """The entry moved on since the editor opened it (base_rev is stale)."""

    def __init__(self, current_rev: int):
        super().__init__(current_rev)
        self.current_rev = current_rev


_INTEL_ENTRY_COLS = ("kind", "title", "slug", "summary", "body_md", "body_html",
                     "status", "visibility", "author_id", "author_name", "owner_id",
                     "maintainers", "system", "patch", "patch_confirmed", "activity",
                     "header", "created_at", "updated_at", "published_at", "revised_at",
                     "submitted_at", "doctrine_at", "doctrine_by",
                     "grade_rel", "grade_cred", "valid_until", "subject_kind", "subject_ref",
                     "accepted_comment_id", "announce")


def _intel_read(fn):
    """Hold _lock for a whole Intelligence read. FastAPI runs sync routes on a
    thread pool and they all share one connection; an unlocked read racing
    another thread's statement came back as None (a 500 on the review page,
    which loads an entry and its review in parallel). Public readers only:
    the private helpers below run inside writers that already hold the
    (non-reentrant) lock."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with _lock:
            return fn(*a, **kw)
    return wrapper


def _intel_row(r) -> dict:
    d = dict(r)
    try:
        d["maintainers"] = json.loads(d.get("maintainers") or "[]")
    except (TypeError, ValueError):
        d["maintainers"] = []
    return d


def _intel_tags_for(ids) -> dict[int, list[str]]:
    ids = list(ids)
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    out: dict[int, list[str]] = {i: [] for i in ids}
    for r in _conn.execute(f"SELECT entry_id, tag FROM intel_tags WHERE entry_id IN ({q}) "
                           "ORDER BY tag", ids):
        out[r["entry_id"]].append(r["tag"])
    return out


def _intel_current_rev(entry_id: int) -> int:
    r = _conn.execute("SELECT MAX(rev) FROM intel_revisions WHERE entry_id=? AND status='live'",
                      (entry_id,)).fetchone()
    return r[0] or 0


def _intel_write_side_tables(entry_id: int, tags, refs) -> None:
    """Tags, backlinks and the search row follow the entry's current text.
    `refs` items are (kind, id) for the body, or (kind, id, field, label) —
    field names where it sits (body | salute_location), label is the target's
    name when it was saved. Caller holds _lock and an open transaction."""
    _conn.execute("DELETE FROM intel_tags WHERE entry_id=?", (entry_id,))
    _conn.executemany("INSERT OR IGNORE INTO intel_tags (entry_id, tag) VALUES (?,?)",
                      [(entry_id, t) for t in tags])
    _conn.execute("DELETE FROM intel_links WHERE entry_id=?", (entry_id,))
    rows = []
    for r in refs:
        k, i = r[0], str(r[1])
        if k == "file":
            # A stored image (slice 8). Refs only ever ADD on a save: a file
            # stays while any revision of the entry used it, so History and
            # revert never show a hole. Deleting the entry drops them.
            _conn.execute("INSERT OR IGNORE INTO intel_file_refs (file_id, entry_id) VALUES (?,?)",
                          (int(i), entry_id))
            continue
        field = r[2] if len(r) > 2 else "body"
        label = r[3] if len(r) > 3 else None
        rows.append((entry_id, k, i, field, label))
    _conn.executemany("INSERT OR IGNORE INTO intel_links (entry_id, ref_kind, ref_id, field, label) "
                      "VALUES (?,?,?,?,?)", rows)
    if INTEL_SEARCH == "fts5":
        e = _conn.execute("SELECT title, summary, body_md, kind, header FROM intel_entries WHERE id=?",
                          (entry_id,)).fetchone()
        words = list(tags)
        if e["kind"] == "dossier":   # an org dossier is found by any of its aliases
            try:
                words += [str(a) for a in (json.loads(e["header"] or "{}").get("aliases") or [])]
            except (TypeError, ValueError, AttributeError):
                pass
        _conn.execute("DELETE FROM intel_fts WHERE rowid=?", (entry_id,))
        _conn.execute("INSERT INTO intel_fts (rowid, title, summary, body, tags) VALUES (?,?,?,?,?)",
                      (entry_id, e["title"], e["summary"] or "", e["body_md"], " ".join(words)))


def intel_create_entry(d: dict, tags, refs) -> int:
    cols = [c for c in _INTEL_ENTRY_COLS if c in d]
    vals = [json.dumps(d[c]) if c == "maintainers" else d[c] for c in cols]
    with _lock, _conn:
        cur = _conn.execute(f"INSERT INTO intel_entries ({','.join(cols)}) "
                            f"VALUES ({','.join('?' * len(cols))})", vals)
        _intel_write_side_tables(cur.lastrowid, tags, refs)
    return cur.lastrowid


@_intel_read
def intel_get_entry(entry_id: int) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_entries WHERE id=?", (entry_id,)).fetchone()
    if not r:
        return None
    d = _intel_row(r)
    d["tags"] = _intel_tags_for([entry_id])[entry_id]
    d["rev"] = _intel_current_rev(entry_id)
    return d


def intel_update_draft(entry_id: int, fields: dict, tags, refs) -> None:
    """Overwrite a draft in place (autosave; also submit-for-review, which sets
    status='in_review' in the same write). Only ever touches a draft."""
    sets = ", ".join(f"{c}=?" for c in fields)
    vals = [json.dumps(v) if c == "maintainers" else v for c, v in fields.items()]
    with _lock, _conn:
        cur = _conn.execute(f"UPDATE intel_entries SET {sets} WHERE id=? AND status='draft'",
                            vals + [entry_id])
        if cur.rowcount:
            _intel_write_side_tables(entry_id, tags, refs)


def intel_save_revision(entry_id: int, base_rev: int | None, fields: dict, tags, refs,
                        rev_meta: dict) -> int:
    """Write a new revision and make it current. `base_rev` is the revision the
    editor started from; a different current revision raises IntelConflict
    (two people editing one SOP get a conflict, not a silent overwrite).
    `base_rev=None` is the publish of a draft (rev 1)."""
    sets = ", ".join(f"{c}=?" for c in fields)
    vals = [json.dumps(v) if c == "maintainers" else v for c, v in fields.items()]
    with _lock, _conn:
        cur_rev = _intel_current_rev(entry_id)
        if (base_rev or 0) != cur_rev:
            raise IntelConflict(cur_rev)
        new_rev = cur_rev + 1
        _conn.execute(f"UPDATE intel_entries SET {sets} WHERE id=?", vals + [entry_id])
        e = _conn.execute("SELECT title, summary, body_md, header FROM intel_entries WHERE id=?",
                          (entry_id,)).fetchone()
        _conn.execute(
            "INSERT INTO intel_revisions (entry_id, rev, title, summary, body_md, header, "
            "editor_id, editor_name, note, major, status, created_at, approved_by, approved_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,'live',?,?,?)",
            (entry_id, new_rev, e["title"], e["summary"], e["body_md"], e["header"],
             rev_meta["editor_id"], rev_meta.get("editor_name"), rev_meta.get("note") or None,
             1 if rev_meta.get("major") else 0, rev_meta["created_at"],
             rev_meta.get("approved_by"), rev_meta.get("approved_at")))
        _intel_write_side_tables(entry_id, tags, refs)
    return new_rev


def intel_set_fields(entry_id: int, fields: dict) -> None:
    """Metadata that isn't a revision (owner, maintainers, patch re-confirm, status)."""
    sets = ", ".join(f"{c}=?" for c in fields)
    vals = [json.dumps(v) if c == "maintainers" else v for c, v in fields.items()]
    with _lock, _conn:
        _conn.execute(f"UPDATE intel_entries SET {sets} WHERE id=?", vals + [entry_id])


def intel_delete_draft(entry_id: int) -> bool:
    with _lock, _conn:
        cur = _conn.execute("DELETE FROM intel_entries WHERE id=? AND status='draft'", (entry_id,))
        if cur.rowcount:
            for t in ("intel_tags", "intel_links", "intel_file_refs"):
                _conn.execute(f"DELETE FROM {t} WHERE entry_id=?", (entry_id,))
            if INTEL_SEARCH == "fts5":
                _conn.execute("DELETE FROM intel_fts WHERE rowid=?", (entry_id,))
    return bool(cur.rowcount)


@_intel_read
def intel_revisions(entry_id: int) -> list[dict]:
    rows = _conn.execute(
        "SELECT rev, title, editor_id, editor_name, note, major, created_at, approved_by FROM intel_revisions "
        "WHERE entry_id=? AND status='live' ORDER BY rev DESC", (entry_id,)).fetchall()
    return [dict(r) for r in rows]


@_intel_read
def intel_revision(entry_id: int, rev: int) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_revisions WHERE entry_id=? AND rev=? AND status='live'",
                      (entry_id, rev)).fetchone()
    return dict(r) if r else None


def _intel_vis_sql(restricted_ok: bool) -> str:
    # The RESTRICTED filter lives in SQL, so no list, queue or search can leak
    # a restricted row to a member without clearance (#50 slice 2).
    # A hidden entry (slice 8b) is out of every list for everyone, admins
    # included: they reach it from the flag queue's Hidden list or its link.
    return " AND e.hidden_at IS NULL" + ("" if restricted_ok else " AND e.visibility='org'")


# ---- review (slice 2) ----
@_intel_read
def intel_pending(entry_id: int) -> dict | None:
    """The major revision waiting for review on a published entry, if any.
    Its `rev` is a negative placeholder: the real number is given at approval
    (minor edits may land in between)."""
    r = _conn.execute("SELECT * FROM intel_revisions WHERE entry_id=? AND status='pending' "
                      "ORDER BY id DESC LIMIT 1", (entry_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    try:
        d["fields"] = json.loads(d.get("fields") or "{}")
    except ValueError:
        d["fields"] = {}
    return d


def intel_submit_pending(entry_id: int, d: dict) -> int:
    """Park a major revision for review, replacing the same editor's earlier
    pending one (re-submitting after more edits)."""
    with _lock, _conn:
        _conn.execute("UPDATE intel_revisions SET status='withdrawn' WHERE entry_id=? "
                      "AND status='pending' AND editor_id=?", (entry_id, d["editor_id"]))
        nxt = _conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM intel_revisions").fetchone()[0]
        cur = _conn.execute(
            "INSERT INTO intel_revisions (entry_id, rev, title, summary, body_md, header, editor_id, "
            "editor_name, note, major, status, created_at, base_rev, fields) "
            "VALUES (?,?,?,?,?,?,?,?,?,1,'pending',?,?,?)",
            (entry_id, -nxt, d["title"], d.get("summary"), d["body_md"], d.get("header"),
             d["editor_id"], d.get("editor_name"), d.get("note"), d["created_at"],
             d.get("base_rev"), json.dumps(d.get("fields") or {})))
    return cur.lastrowid


def intel_set_revision_status(rev_id: int, status: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE intel_revisions SET status=? WHERE id=?", (status, rev_id))


@_intel_read
def intel_review_queue(restricted_ok: bool) -> list[dict]:
    """Everything a reviewer can act on: drafts submitted for review, and
    published entries with a major revision waiting. Oldest first."""
    vis = _intel_vis_sql(restricted_ok)
    rows = _conn.execute(
        "SELECT e.*, p.id AS p_id, p.editor_id AS p_editor_id, p.editor_name AS p_editor_name, "
        "p.note AS p_note, p.created_at AS p_created_at, p.base_rev AS p_base_rev, "
        "(SELECT MAX(rev) FROM intel_revisions r WHERE r.entry_id=e.id AND r.status='live') AS rev "
        "FROM intel_entries e LEFT JOIN intel_revisions p ON p.entry_id=e.id AND p.status='pending' "
        f"WHERE (e.status='in_review' OR (e.status='published' AND p.id IS NOT NULL)){vis} "
        "ORDER BY COALESCE(p.created_at, e.submitted_at)").fetchall()
    out = [_intel_row(r) for r in rows]
    tags = _intel_tags_for(d["id"] for d in out)
    for d in out:
        d["tags"] = tags.get(d["id"], [])
    return out


def intel_add_comment(entry_id: int, author_id: str, author_name: str | None, body: str,
                      kind: str, created_at: str, body_html: str | None = None,
                      parent_id: int | None = None) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO intel_comments (entry_id, parent_id, author_id, author_name, body_md, body_html, "
            "kind, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (entry_id, parent_id, author_id, author_name, body, body_html, kind, created_at))
    return cur.lastrowid


# ---- discussion (slice 5): comments under every entry, RFI answers ----
INTEL_THREAD_KINDS = ("comment", "answer")


@_intel_read
def intel_thread(entry_id: int) -> list[dict]:
    """Every comment and answer on an entry, oldest first, deleted ones
    included (a deleted comment with replies keeps its place)."""
    return [dict(r) for r in _conn.execute(
        "SELECT * FROM intel_comments WHERE entry_id=? AND kind IN (?,?) ORDER BY created_at, id",
        (entry_id,) + INTEL_THREAD_KINDS)]


# ---- Required reading + read receipts (#50 slice 7) ----
@_intel_read
def event_reading(event_id: int) -> list[int]:
    return [r[0] for r in _conn.execute(
        "SELECT entry_id FROM event_reading WHERE event_id=? ORDER BY position, entry_id", (event_id,))]


def set_event_reading(event_id: int, entry_ids: list[int]) -> None:
    with _lock, _conn:
        _conn.execute("DELETE FROM event_reading WHERE event_id=?", (event_id,))
        _conn.executemany("INSERT INTO event_reading (event_id, entry_id, position) VALUES (?,?,?)",
                          [(event_id, eid, n) for n, eid in enumerate(entry_ids)])


@_intel_read
def events_requiring(entry_id: int, since_iso: str) -> list[dict]:
    """Scheduled events starting after `since_iso` that require this entry."""
    return [dict(r) for r in _conn.execute(
        "SELECT ev.id, ev.title, ev.start_at FROM event_reading er JOIN events ev ON ev.id = er.event_id "
        "WHERE er.entry_id=? AND ev.status='scheduled' AND ev.start_at > ? ORDER BY ev.start_at",
        (entry_id, since_iso))]


def intel_ack_read(member_id: str, entry_id: int, rev: int, at: str) -> None:
    with _lock, _conn:
        _conn.execute("INSERT INTO intel_reads (member_id, entry_id, rev, read_at) VALUES (?,?,?,?) "
                      "ON CONFLICT(member_id, entry_id) DO UPDATE SET rev=excluded.rev, read_at=excluded.read_at",
                      (str(member_id), entry_id, rev, at))


@_intel_read
def intel_reads_for(entry_ids, member_ids=None) -> dict:
    """{(member_id, entry_id): rev read} for these entries (and members)."""
    entry_ids = list(entry_ids)
    if not entry_ids:
        return {}
    # rev IS NULL = only ever opened (seen_at, slice 8b), never "I've read it".
    q = f"SELECT member_id, entry_id, rev FROM intel_reads WHERE rev IS NOT NULL AND entry_id IN ({','.join('?' * len(entry_ids))})"
    args = list(entry_ids)
    if member_ids is not None:
        member_ids = [str(m) for m in member_ids]
        if not member_ids:
            return {}
        q += f" AND member_id IN ({','.join('?' * len(member_ids))})"
        args += member_ids
    return {(r[0], r[1]): r[2] for r in _conn.execute(q, args)}


@_intel_read
def intel_major_revs(entry_ids) -> dict:
    """{entry_id: {"rev", "note"}} — each entry's latest LIVE major revision:
    the one a read receipt must be at or past (a minor edit doesn't reset it)."""
    entry_ids = list(entry_ids)
    if not entry_ids:
        return {}
    out = {}
    for r in _conn.execute(
            "SELECT entry_id, rev, note FROM intel_revisions r WHERE major=1 AND status='live' "
            f"AND entry_id IN ({','.join('?' * len(entry_ids))}) "
            "AND rev = (SELECT MAX(rev) FROM intel_revisions x WHERE x.entry_id=r.entry_id AND x.major=1 "
            "AND x.status='live')", entry_ids):
        out[r[0]] = {"rev": r[1], "note": r[2]}
    return out


@_intel_read
def intel_op_debriefs(op_id: int, restricted_ok: bool) -> list[dict]:
    """Every debrief written from this op, any status (the caller filters:
    published for everyone, unpublished only for its author), newest first."""
    return [dict(r) for r in _conn.execute(
        "SELECT e.id, e.title, e.slug, e.status, e.author_id, e.author_name, e.created_at, e.published_at "
        "FROM intel_links l JOIN intel_entries e ON e.id = l.entry_id "
        "WHERE l.ref_kind='op' AND l.ref_id=? AND l.field='debrief_op' AND e.kind='debrief' "
        f"AND e.status != 'archived'{_intel_vis_sql(restricted_ok)} "
        "ORDER BY COALESCE(e.published_at, e.created_at) DESC", (str(op_id),))]


# ---- stored images + import + export (#50 slice 8) ----
@_intel_read
def intel_file_get(file_id: int) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_files WHERE id=?", (file_id,)).fetchone()
    return dict(r) if r else None


def intel_file_add(sha: str, mime: str, size: int, w: int, h: int, import_id: int | None, at: str) -> tuple[int, bool]:
    """(id, created). The same bytes are stored once (dedup by hash)."""
    with _lock, _conn:
        r = _conn.execute("SELECT id FROM intel_files WHERE sha256=?", (sha,)).fetchone()
        if r:
            return r[0], False
        cur = _conn.execute("INSERT INTO intel_files (sha256, mime, bytes, width, height, import_id, created_at) "
                            "VALUES (?,?,?,?,?,?,?)", (sha, mime, size, w, h, import_id, at))
        return cur.lastrowid, True


@_intel_read
def intel_files_used() -> int:
    return _conn.execute("SELECT COALESCE(SUM(bytes), 0) FROM intel_files").fetchone()[0]


@_intel_read
def intel_files_count() -> int:
    return _conn.execute("SELECT COUNT(*) FROM intel_files").fetchone()[0]


@_intel_read
def intel_file_entry_ids(file_id: int, limit: int = 200) -> list[int]:
    return [r[0] for r in _conn.execute(
        "SELECT entry_id FROM intel_file_refs WHERE file_id=? LIMIT ?", (file_id, limit))]


@_intel_read
def intel_files_for(entry_ids) -> dict[int, list[dict]]:
    """{entry_id: [file rows]} — what an export packs next to each entry."""
    entry_ids = list(entry_ids)
    if not entry_ids:
        return {}
    out: dict[int, list[dict]] = {}
    for r in _conn.execute(
            "SELECT r.entry_id, f.* FROM intel_file_refs r JOIN intel_files f ON f.id = r.file_id "
            f"WHERE r.entry_id IN ({','.join('?' * len(entry_ids))})", entry_ids):
        d = dict(r)
        out.setdefault(d.pop("entry_id"), []).append(d)
    return out


def intel_files_take_orphans(before_iso: str) -> list[dict]:
    """Delete the rows of stored images nothing references any more (older
    than `before_iso`, so an import's fresh files aren't raced) and return
    them, so the caller removes the bytes from disk."""
    with _lock, _conn:
        rows = [dict(r) for r in _conn.execute(
            "SELECT * FROM intel_files f WHERE created_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM intel_file_refs r WHERE r.file_id = f.id) "
            # A payment screenshot (#51) keeps its image too.
            "AND NOT EXISTS (SELECT 1 FROM op_transfers t WHERE t.proof_file_id = f.id)", (before_iso,))]
        _conn.executemany("DELETE FROM intel_files WHERE id=?", [(r["id"],) for r in rows])
    return rows


@_intel_read
def intel_file_shas() -> set[str]:
    return {r[0] for r in _conn.execute("SELECT sha256 FROM intel_files")}


def intel_import_create(admin_id: str, at: str) -> int:
    with _lock, _conn:
        return _conn.execute("INSERT INTO intel_imports (admin_id, status, created_at) VALUES (?, 'uploading', ?)",
                             (str(admin_id), at)).lastrowid


def intel_import_update(import_id: int, fields: dict) -> None:
    sets = ", ".join(f"{c}=?" for c in fields)
    with _lock, _conn:
        _conn.execute(f"UPDATE intel_imports SET {sets} WHERE id=?", list(fields.values()) + [import_id])


@_intel_read
def intel_import_get(import_id: int) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_imports WHERE id=?", (import_id,)).fetchone()
    return dict(r) if r else None


@_intel_read
def intel_tag_counts(q: str = "", restricted_ok: bool = False, limit: int = 12) -> list[dict]:
    """Tags in use on live entries the viewer can see, most-used first: the
    editor's tag suggestions. A tag only on a RESTRICTED entry stays hidden
    from a member without clearance (the name alone can leak the subject)."""
    q = (q or "").strip().lower()
    like = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = _conn.execute(
        "SELECT t.tag, COUNT(*) AS n FROM intel_tags t JOIN intel_entries e ON e.id=t.entry_id "
        "WHERE e.status='published'" + _intel_vis_sql(restricted_ok) +
        (" AND t.tag LIKE ? ESCAPE '\\'" if q else "") +
        " GROUP BY t.tag ORDER BY (t.tag LIKE ? ESCAPE '\\') DESC, n DESC, t.tag LIMIT ?",
        ((f"%{like}%",) if q else ()) + (f"{like}%", max(1, min(int(limit), 50)))).fetchall()
    return [{"tag": r["tag"], "count": r["n"]} for r in rows]


@_intel_read
def intel_imports_recent(limit: int = 5) -> list[dict]:
    return [dict(r) for r in _conn.execute(
        "SELECT * FROM intel_imports WHERE status != 'uploading' ORDER BY id DESC LIMIT ?", (limit,))]


@_intel_read
def intel_export_rows(restricted_ok: bool) -> list[dict]:
    """Every published entry (an admin's export includes RESTRICTED ones)."""
    rows = [_intel_row(r) for r in _conn.execute(
        "SELECT e.* FROM intel_entries e WHERE e.status='published'"
        f"{_intel_vis_sql(restricted_ok)} ORDER BY e.kind, e.id")]
    tags = _intel_tags_for([r["id"] for r in rows])
    for r in rows:
        r["tags"] = tags.get(r["id"], [])
        r["rev"] = _intel_current_rev(r["id"])
    return rows


# ---- Discord posts (#50 slice 6) ----
def intel_record_discord_post(entry_id: int, rev: int | None, category: str, what: str,
                              message_id: str | None, thread_id: str | None, at: str) -> None:
    with _lock, _conn:
        _conn.execute("INSERT INTO intel_discord_posts (entry_id, rev, channel_key, message_id, "
                      "thread_id, posted_at, what) VALUES (?,?,?,?,?,?,?)",
                      (entry_id, rev, category, message_id, thread_id, at, what))


@_intel_read
def intel_discord_posts(entry_id: int) -> list[dict]:
    """An entry's Discord posts, newest first."""
    return [dict(r) for r in _conn.execute(
        "SELECT * FROM intel_discord_posts WHERE entry_id=? ORDER BY posted_at DESC, rowid DESC",
        (entry_id,))]


@_intel_read
def intel_rfis_to_nudge(published_before: str, published_after: str) -> list[dict]:
    """Published, org-visible questions asked in the window, with no live
    answer and never nudged. The window's far edge keeps a deploy from nudging
    every old question at once."""
    return [dict(r) for r in _conn.execute(
        "SELECT * FROM intel_entries e WHERE e.kind='rfi' AND e.status='published' AND e.hidden_at IS NULL "
        "AND e.visibility='org' AND e.published_at <= ? AND e.published_at > ? "
        "AND NOT EXISTS (SELECT 1 FROM intel_comments c WHERE c.entry_id=e.id "
        "  AND c.kind='answer' AND c.deleted_at IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM intel_discord_posts d WHERE d.entry_id=e.id AND d.what='nudge')",
        (published_before, published_after))]


@_intel_read
def intel_get_comment(comment_id: int) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_comments WHERE id=?", (comment_id,)).fetchone()
    return dict(r) if r else None


def intel_edit_comment(comment_id: int, body: str, body_html: str, at: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE intel_comments SET body_md=?, body_html=?, edited_at=? "
                      "WHERE id=? AND deleted_at IS NULL", (body, body_html, at, comment_id))


def intel_delete_comment(comment_id: int, at: str) -> None:
    """Soft delete: the text goes, the row stays so replies keep their place.
    A deleted answer stops being the accepted one."""
    with _lock, _conn:
        _conn.execute("UPDATE intel_comments SET deleted_at=?, body_md=NULL, body_html=NULL WHERE id=?",
                      (at, comment_id))
        _conn.execute("UPDATE intel_entries SET accepted_comment_id=NULL WHERE accepted_comment_id=?",
                      (comment_id,))


# ---- reports (slice 3): updates, corroborate / dispute, backlinks ----
INTEL_STANCES = ("corroborate", "dispute")


@_intel_read
def intel_comments_for(entry_id: int, kinds) -> list[dict]:
    kinds = list(kinds)
    rows = _conn.execute(
        f"SELECT * FROM intel_comments WHERE entry_id=? AND kind IN ({','.join('?' * len(kinds))}) "
        "AND deleted_at IS NULL ORDER BY created_at, id", [entry_id] + kinds).fetchall()
    return [dict(r) for r in rows]


def intel_set_stance(entry_id: int, member_id: str, name: str | None, stance: str | None,
                     note: str, created_at: str) -> None:
    """One stance per member per report: a new one replaces the old, None
    withdraws it. Hard delete: a withdrawn corroboration isn't history."""
    with _lock, _conn:
        _conn.execute("DELETE FROM intel_comments WHERE entry_id=? AND author_id=? AND kind IN (?,?)",
                      (entry_id, member_id) + INTEL_STANCES)
        if stance:
            _conn.execute(
                "INSERT INTO intel_comments (entry_id, author_id, author_name, body_md, kind, created_at) "
                "VALUES (?,?,?,?,?,?)", (entry_id, member_id, name, note or None, stance, created_at))


@_intel_read
def intel_comment_counts(ids) -> dict[int, dict]:
    ids = list(ids)
    out: dict[int, dict] = {i: {} for i in ids}
    if not ids:
        return out
    for r in _conn.execute(
            f"SELECT entry_id, kind, COUNT(*) AS n FROM intel_comments WHERE entry_id IN "
            f"({','.join('?' * len(ids))}) AND deleted_at IS NULL GROUP BY entry_id, kind", ids):
        out[r["entry_id"]][r["kind"]] = r["n"]
    return out


@_intel_read
def intel_backlinks(ref_kind: str, ref_ids, restricted_ok: bool, limit: int = 50) -> list[dict]:
    """Published entries that reference any of `ref_ids` of one kind, newest
    first, each once (with the ref id it matched)."""
    ref_ids = [str(i) for i in ref_ids]
    if not ref_ids:
        return []
    rows = _conn.execute(
        "SELECT e.id, e.kind, e.title, e.slug, e.summary, e.visibility, e.published_at, "
        "e.revised_at, e.valid_until, MIN(l.ref_id) AS ref_id "
        "FROM intel_links l JOIN intel_entries e ON e.id = l.entry_id "
        f"WHERE l.ref_kind=? AND l.ref_id IN ({','.join('?' * len(ref_ids))}) "
        f"AND e.status='published'{_intel_vis_sql(restricted_ok)} "
        "GROUP BY e.id ORDER BY COALESCE(e.revised_at, e.published_at) DESC LIMIT ?",
        [ref_kind] + ref_ids + [limit]).fetchall()
    return [dict(r) for r in rows]


@_intel_read
def intel_link_labels(entry_id: int) -> dict[str, str]:
    """{"kind:id": last known name} for one entry's references."""
    return {f"{r['ref_kind']}:{r['ref_id']}": r["label"] for r in _conn.execute(
        "SELECT ref_kind, ref_id, label FROM intel_links WHERE entry_id=? AND label IS NOT NULL",
        (entry_id,))}


@_intel_read
def intel_title_matches(q: str, restricted_ok: bool, limit: int = 8) -> list[dict]:
    pat = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = _conn.execute(
        "SELECT e.id, e.kind, e.title, e.slug, e.visibility, e.header FROM intel_entries e "
        "WHERE e.status='published' AND (e.title LIKE ? ESCAPE '\\' "
        "OR (e.kind='dossier' AND e.header LIKE ? ESCAPE '\\'))"
        f"{_intel_vis_sql(restricted_ok)} "
        "ORDER BY COALESCE(e.revised_at, e.published_at) DESC LIMIT ?", (pat, pat, limit)).fetchall()
    return [dict(r) for r in rows]


def ref_search_rows(q: str, limit: int = 6) -> dict[str, list[dict]]:
    """Events, ops and survey zones whose name matches `q` (the reference
    inserter; POIs and entries are matched by the caller)."""
    pat = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with _lock:
        ev = _conn.execute("SELECT id, title, start_at, status FROM events WHERE title LIKE ? ESCAPE '\\' "
                           "ORDER BY start_at DESC LIMIT ?", (pat, limit)).fetchall()
        ops = _conn.execute("SELECT id, name, phase, started_at, created_at FROM operations "
                            "WHERE name LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT ?", (pat, limit)).fetchall()
        zones = _conn.execute("SELECT * FROM survey_zones WHERE name LIKE ? ESCAPE '\\' "
                              "ORDER BY name LIMIT ?", (pat, limit)).fetchall()
    return {"event": [dict(r) for r in ev], "op": [dict(r) for r in ops],
            "zone": [dict(r) for r in zones]}


# ---- dossiers (slice 4) ----
@_intel_read
def intel_subject_holder(subject_kind: str, subject_ref: str) -> dict | None:
    """The published (or archived) dossier holding a subject, if any: one
    dossier per place or org (the partial UNIQUE index backs this up)."""
    r = _conn.execute("SELECT id, slug, title, status, visibility, hidden_at FROM intel_entries "
                      "WHERE subject_kind=? AND subject_ref=?", (subject_kind, subject_ref)).fetchone()
    return dict(r) if r else None


@_intel_read
def intel_link_rows_to(ref_kind: str, ref_ids, restricted_ok: bool, fields=None) -> list[dict]:
    """Every (published entry, field) pair referencing the targets: a dossier
    rollup needs WHERE each reference sits (an org's "Seen at" counts only
    the SALUTE unit line)."""
    ref_ids = [str(i) for i in ref_ids]
    if not ref_ids:
        return []
    fsql, fargs = "", []
    if fields:
        fsql = f" AND l.field IN ({','.join('?' * len(fields))})"
        fargs = list(fields)
    rows = _conn.execute(
        "SELECT l.entry_id, l.ref_id, l.field, e.kind FROM intel_links l "
        "JOIN intel_entries e ON e.id = l.entry_id "
        f"WHERE l.ref_kind=? AND l.ref_id IN ({','.join('?' * len(ref_ids))}){fsql} "
        f"AND e.status='published'{_intel_vis_sql(restricted_ok)}",
        [ref_kind] + ref_ids + fargs).fetchall()
    return [dict(r) for r in rows]


@_intel_read
def intel_revision_trail(entry_id: int) -> list[dict]:
    """Live revisions oldest first, with their header snapshot: an org
    dossier's stance history (since when, what before, set by whom)."""
    return [dict(r) for r in _conn.execute(
        "SELECT rev, header, editor_id, editor_name, created_at FROM intel_revisions "
        "WHERE entry_id=? AND status='live' ORDER BY rev", (entry_id,))]


def events_named_at(name: str, limit: int = 8) -> list[dict]:
    """Events whose rally point or activity location is this place's name
    (free text, so an exact case-insensitive match)."""
    with _lock:
        rows = _conn.execute(
            "SELECT id, title, start_at, status FROM events WHERE status != 'cancelled' "
            "AND (LOWER(TRIM(location))=LOWER(?) OR LOWER(TRIM(event_location))=LOWER(?)) "
            "ORDER BY start_at DESC LIMIT ?", (name, name, limit)).fetchall()
    return [dict(r) for r in rows]


def intel_feed_seen(member_id: str) -> str | None:
    with _lock:
        r = _conn.execute("SELECT intel_feed_seen FROM members WHERE discord_id=?",
                          (str(member_id),)).fetchone()
    return r[0] if r else None


def set_intel_feed_seen(member_id: str, at: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE members SET intel_feed_seen=? WHERE discord_id=?", (at, str(member_id)))


@_intel_read
def intel_latest_comment(entry_id: int, kind: str) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_comments WHERE entry_id=? AND kind=? AND deleted_at IS NULL "
                      "ORDER BY id DESC LIMIT 1", (entry_id, kind)).fetchone()
    return dict(r) if r else None


@_intel_read
def intel_live_rev_created(entry_id: int) -> str | None:
    r = _conn.execute("SELECT created_at FROM intel_revisions WHERE entry_id=? AND status='live' "
                      "ORDER BY rev DESC LIMIT 1", (entry_id,)).fetchone()
    return r[0] if r else None


@_intel_read
def intel_list(*, kinds=None, status="published", author_id=None, activity=None,
               system=None, tag=None, order="title", restricted_ok=False,
               live_at: str | None = None, ids=None, limit=500) -> list[dict]:
    """`live_at` (an ISO time) drops reports whose valid-until has passed;
    `ids` narrows to those entries (a dossier's rollup)."""
    statuses = [status] if isinstance(status, str) else list(status)
    where = [f"e.status IN ({','.join('?' * len(statuses))})"]
    args: list = statuses
    if kinds:
        where.append(f"e.kind IN ({','.join('?' * len(kinds))})")
        args += list(kinds)
    if author_id is not None:
        where.append("e.author_id=?")
        args.append(str(author_id))
    # activity / system hold a comma-joined list ("Stanton,Pyro"): match a
    # whole item, never a substring. Several filter values = ANY of them.
    # No system on the entry = any system, so it always matches.
    acts = [activity] if isinstance(activity, str) else list(activity or [])
    syss = [system] if isinstance(system, str) else list(system or [])
    if acts:
        where.append("(" + " OR ".join(["(',' || e.activity || ',') LIKE ?"] * len(acts)) + ")")
        args += [f"%,{a},%" for a in acts]
    if syss:
        where.append("(e.system IS NULL OR " + " OR ".join(["(',' || e.system || ',') LIKE ?"] * len(syss)) + ")")
        args += [f"%,{x},%" for x in syss]
    if tag:
        where.append("EXISTS (SELECT 1 FROM intel_tags t WHERE t.entry_id=e.id AND t.tag=?)")
        args.append(tag)
    if live_at:
        where.append("(e.valid_until IS NULL OR e.valid_until > ?)")
        args.append(live_at)
    if ids is not None:
        ids = [int(i) for i in ids]
        if not ids:
            return []
        where.append(f"e.id IN ({','.join('?' * len(ids))})")
        args += ids
    order_sql = {"title": "e.title COLLATE NOCASE",
                 "recent": "COALESCE(e.revised_at, e.published_at, e.updated_at) DESC",
                 "updated": "e.updated_at DESC"}[order]
    rows = _conn.execute(
        "SELECT e.id, e.kind, e.title, e.slug, e.summary, e.status, e.visibility, e.author_id, "
        "e.author_name, e.owner_id, e.maintainers, e.system, e.patch, e.patch_confirmed, "
        "e.activity, e.created_at, e.updated_at, e.published_at, e.revised_at, "
        "e.submitted_at, e.doctrine_at, e.header, e.grade_rel, e.grade_cred, e.valid_until, "
        "e.subject_kind, e.subject_ref, e.accepted_comment_id, "
        "(SELECT MAX(rev) FROM intel_revisions r WHERE r.entry_id=e.id AND r.status='live') AS rev "
        f"FROM intel_entries e WHERE {' AND '.join(where)}{_intel_vis_sql(restricted_ok)} "
        f"ORDER BY {order_sql} LIMIT ?", args + [limit]).fetchall()
    out = [_intel_row(r) for r in rows]
    tags = _intel_tags_for(d["id"] for d in out)
    for d in out:
        d["tags"] = tags.get(d["id"], [])
    return out



@_intel_read
def intel_search(q: str, *, kinds=None, restricted_ok=False, limit=40) -> list[dict]:
    """Published entries matching `q`, best first, each with a short `snippet`
    whose matches are wrapped in \\x02…\\x03 (the caller escapes, then marks).
    FTS5 when present (bm25, title weighted highest), else a LIKE scan."""
    import re as _re
    terms = [t for t in _re.findall(r"\w+", q.lower()) if t][:8]
    if not terms:
        return []
    kind_sql, kind_args = "", []
    if kinds:
        kind_sql = f" AND e.kind IN ({','.join('?' * len(kinds))})"
        kind_args = list(kinds)
    vis = _intel_vis_sql(restricted_ok)
    if INTEL_SEARCH == "fts5":
        match = " ".join(f'"{t}"*' for t in terms)
        rows = _conn.execute(
            "SELECT e.id, e.kind, e.title, e.slug, e.summary, e.activity, e.system, "
            "e.owner_id, e.author_name, e.patch, e.patch_confirmed, e.visibility, e.doctrine_at, "
            "e.header, e.grade_rel, e.grade_cred, e.valid_until, e.published_at, "
            "snippet(intel_fts, 2, char(2), char(3), '…', 14) AS snippet "
            "FROM intel_fts JOIN intel_entries e ON e.id = intel_fts.rowid "
            f"WHERE intel_fts MATCH ? AND e.status='published'{kind_sql}{vis} "
            "ORDER BY bm25(intel_fts, 10.0, 4.0, 1.0, 6.0) LIMIT ?",
            [match] + kind_args + [limit]).fetchall()
    else:
        like_where, like_args = [], []
        for t in terms:
            pat = "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            like_where.append("(e.title LIKE ? ESCAPE '\\' OR e.summary LIKE ? ESCAPE '\\' "
                              "OR e.body_md LIKE ? ESCAPE '\\' "
                              "OR (e.kind='dossier' AND e.header LIKE ? ESCAPE '\\'))")
            like_args += [pat, pat, pat, pat]
        rows = _conn.execute(
            "SELECT e.id, e.kind, e.title, e.slug, e.summary, e.activity, e.system, "
            "e.owner_id, e.author_name, e.patch, e.patch_confirmed, e.visibility, e.doctrine_at, "
            "e.header, e.grade_rel, e.grade_cred, e.valid_until, e.published_at, "
            "e.summary AS snippet "
            f"FROM intel_entries e WHERE e.status='published' AND {' AND '.join(like_where)}"
            f"{kind_sql}{vis} ORDER BY e.title COLLATE NOCASE LIMIT ?",
            like_args + kind_args + [limit]).fetchall()
    return [dict(r) for r in rows]


# ---- collections (#50 slice 8b): ordered reading lists ----
@_intel_read
def intel_collections_list(restricted_ok: bool) -> list[dict]:
    vis = "" if restricted_ok else " WHERE c.visibility='org'"
    return [dict(r) for r in _conn.execute(
        "SELECT c.*, (SELECT COUNT(*) FROM intel_collection_items i WHERE i.collection_id=c.id) AS n "
        f"FROM intel_collections c{vis} ORDER BY c.title COLLATE NOCASE")]


@_intel_read
def intel_collection_get(collection_id: int) -> dict | None:
    r = _conn.execute("SELECT * FROM intel_collections WHERE id=?", (collection_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["entry_ids"] = [x[0] for x in _conn.execute(
        "SELECT entry_id FROM intel_collection_items WHERE collection_id=? ORDER BY position, entry_id",
        (collection_id,))]
    return d


def _intel_collection_items(collection_id: int, entry_ids) -> None:
    _conn.execute("DELETE FROM intel_collection_items WHERE collection_id=?", (collection_id,))
    _conn.executemany("INSERT INTO intel_collection_items (collection_id, entry_id, position) VALUES (?,?,?)",
                      [(collection_id, int(e), n) for n, e in enumerate(entry_ids)])


def intel_collection_create(d: dict, entry_ids) -> int:
    with _lock, _conn:
        cur = _conn.execute(
            "INSERT INTO intel_collections (title, summary, owner_id, visibility, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (d["title"], d.get("summary"), d["owner_id"], d.get("visibility") or "org",
             d["created_at"], d["created_at"]))
        _intel_collection_items(cur.lastrowid, entry_ids)
    return cur.lastrowid


def intel_collection_update(collection_id: int, fields: dict, entry_ids=None) -> None:
    allowed = {k: v for k, v in fields.items() if k in ("title", "summary", "visibility", "owner_id", "updated_at")}
    with _lock, _conn:
        if allowed:
            sets = ", ".join(f"{k}=?" for k in allowed)
            _conn.execute(f"UPDATE intel_collections SET {sets} WHERE id=?", list(allowed.values()) + [collection_id])
        if entry_ids is not None:
            _intel_collection_items(collection_id, entry_ids)


def intel_collection_add(collection_id: int, entry_id: int, at: str) -> bool:
    """Append an entry (False when it's already in the collection)."""
    with _lock, _conn:
        if _conn.execute("SELECT 1 FROM intel_collection_items WHERE collection_id=? AND entry_id=?",
                         (collection_id, entry_id)).fetchone():
            return False
        pos = _conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM intel_collection_items "
                            "WHERE collection_id=?", (collection_id,)).fetchone()[0]
        _conn.execute("INSERT INTO intel_collection_items (collection_id, entry_id, position) VALUES (?,?,?)",
                      (collection_id, entry_id, pos))
        _conn.execute("UPDATE intel_collections SET updated_at=? WHERE id=?", (at, collection_id))
    return True


def intel_collection_delete(collection_id: int) -> None:
    """The collection and its list go; its entries don't. Watches on it and an
    event's 'read this collection' go with it."""
    with _lock, _conn:
        _conn.execute("DELETE FROM intel_collection_items WHERE collection_id=?", (collection_id,))
        _conn.execute("DELETE FROM intel_watches WHERE target_kind='collection' AND target_id=?",
                      (str(collection_id),))
        _conn.execute("UPDATE events SET reading_collection=NULL WHERE reading_collection=?", (collection_id,))
        _conn.execute("DELETE FROM intel_collections WHERE id=?", (collection_id,))


@_intel_read
def intel_collections_with(entry_id: int, restricted_ok: bool) -> list[dict]:
    vis = "" if restricted_ok else " AND c.visibility='org'"
    return [dict(r) for r in _conn.execute(
        "SELECT c.id, c.title, c.owner_id FROM intel_collections c JOIN intel_collection_items i "
        f"ON i.collection_id=c.id WHERE i.entry_id=?{vis} ORDER BY c.title COLLATE NOCASE", (entry_id,))]


@_intel_read
def event_reading_collection(event_id: int) -> int | None:
    r = _conn.execute("SELECT reading_collection FROM events WHERE id=?", (event_id,)).fetchone()
    return r[0] if r else None


def set_event_reading_collection(event_id: int, collection_id: int | None) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE events SET reading_collection=? WHERE id=?", (collection_id, event_id))


@_intel_read
def events_requiring_via_collection(entry_id: int, since_iso: str) -> list[dict]:
    """Scheduled events whose required collection holds this entry."""
    return [dict(r) for r in _conn.execute(
        "SELECT ev.id, ev.title, ev.start_at FROM events ev JOIN intel_collection_items i "
        "ON i.collection_id = ev.reading_collection WHERE i.entry_id=? AND ev.status='scheduled' "
        "AND ev.start_at > ? ORDER BY ev.start_at", (entry_id, since_iso))]


# ---- watch (slice 8b): entry | tag | collection ----
INTEL_WATCH_KINDS = ("entry", "tag", "collection")


def intel_watch_set(member_id: str, target_kind: str, target_id: str, on: bool, at: str) -> None:
    with _lock, _conn:
        if on:
            _conn.execute("INSERT OR IGNORE INTO intel_watches (member_id, target_kind, target_id, created_at) "
                          "VALUES (?,?,?,?)", (str(member_id), target_kind, str(target_id), at))
        else:
            _conn.execute("DELETE FROM intel_watches WHERE member_id=? AND target_kind=? AND target_id=?",
                          (str(member_id), target_kind, str(target_id)))


@_intel_read
def intel_watches(member_id: str) -> list[dict]:
    return [dict(r) for r in _conn.execute(
        "SELECT target_kind, target_id, created_at FROM intel_watches WHERE member_id=? "
        "ORDER BY created_at DESC", (str(member_id),))]


@_intel_read
def intel_watched_entries(member_id: str) -> dict[int, str]:
    """{entry_id: when the member started watching it} — directly, through a
    watched tag, or through a watched collection (the earliest wins)."""
    out: dict[int, str] = {}
    for eid, at in _conn.execute(
            "SELECT CAST(w.target_id AS INTEGER), w.created_at FROM intel_watches w "
            "WHERE w.member_id=? AND w.target_kind='entry' "
            "UNION ALL SELECT t.entry_id, w.created_at FROM intel_watches w JOIN intel_tags t "
            "ON t.tag = w.target_id WHERE w.member_id=? AND w.target_kind='tag' "
            "UNION ALL SELECT i.entry_id, w.created_at FROM intel_watches w JOIN intel_collection_items i "
            "ON i.collection_id = CAST(w.target_id AS INTEGER) WHERE w.member_id=? AND w.target_kind='collection'",
            (str(member_id),) * 3):
        if eid not in out or (at or "") < out[eid]:
            out[eid] = at or ""
    return out


@_intel_read
def intel_activity_since(entry_ids, member_id: str) -> dict[int, dict]:
    """Per entry: the latest thing someone ELSE did to it (a live revision, a
    comment, answer or report update) and when this member last opened it."""
    entry_ids = [int(i) for i in entry_ids]
    if not entry_ids:
        return {}
    q = ",".join("?" * len(entry_ids))
    mid = str(member_id)
    out = {i: {"last": None, "seen": None} for i in entry_ids}
    for eid, at in _conn.execute(
            f"SELECT entry_id, MAX(created_at) FROM intel_revisions WHERE entry_id IN ({q}) "
            "AND status='live' AND COALESCE(editor_id,'') != ? GROUP BY entry_id", entry_ids + [mid]):
        out[eid]["last"] = at
    for eid, at in _conn.execute(
            f"SELECT entry_id, MAX(created_at) FROM intel_comments WHERE entry_id IN ({q}) "
            "AND kind IN ('comment','answer','addendum') AND deleted_at IS NULL AND author_id != ? "
            "GROUP BY entry_id", entry_ids + [mid]):
        if at and (out[eid]["last"] or "") < at:
            out[eid]["last"] = at
    for eid, at in _conn.execute(
            f"SELECT entry_id, seen_at FROM intel_reads WHERE member_id=? AND entry_id IN ({q})",
            [mid] + entry_ids):
        out[eid]["seen"] = at
    return out


def intel_mark_seen(member_id: str, entry_id: int, at: str) -> None:
    """Opened (not "I've read it": that's `rev`, set only by the read button)."""
    with _lock, _conn:
        _conn.execute("INSERT INTO intel_reads (member_id, entry_id, seen_at) VALUES (?,?,?) "
                      "ON CONFLICT(member_id, entry_id) DO UPDATE SET seen_at=excluded.seen_at",
                      (str(member_id), entry_id, at))


# ---- flag + hide (slice 8b) ----
def intel_flag_add(target_kind: str, target_id: str, member_id: str, member_name: str | None,
                   reason: str, note: str | None, at: str) -> int:
    """One open flag per member per target: flagging again replaces the
    reason and note rather than stacking a second row."""
    with _lock, _conn:
        r = _conn.execute("SELECT id FROM intel_flags WHERE target_kind=? AND target_id=? AND member_id=? "
                          "AND resolved_at IS NULL", (target_kind, str(target_id), str(member_id))).fetchone()
        if r:
            _conn.execute("UPDATE intel_flags SET reason=?, note=?, created_at=? WHERE id=?",
                          (reason, note, at, r[0]))
            return r[0]
        cur = _conn.execute(
            "INSERT INTO intel_flags (target_kind, target_id, member_id, member_name, reason, note, created_at) "
            "VALUES (?,?,?,?,?,?,?)", (target_kind, str(target_id), str(member_id), member_name, reason, note, at))
    return cur.lastrowid


@_intel_read
def intel_flags_open(target_kind: str | None = None, target_id: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM intel_flags WHERE resolved_at IS NULL", []
    if target_kind:
        q += " AND target_kind=? AND target_id=?"
        args += [target_kind, str(target_id)]
    return [dict(r) for r in _conn.execute(q + " ORDER BY created_at, id", args)]


@_intel_read
def intel_flags_resolved(limit: int = 20) -> list[dict]:
    return [dict(r) for r in _conn.execute(
        "SELECT * FROM intel_flags WHERE resolved_at IS NOT NULL ORDER BY resolved_at DESC, id DESC LIMIT ?",
        (limit,))]


def intel_flags_resolve(target_kind: str, target_id: str, by: str, resolution: str, at: str) -> int:
    with _lock, _conn:
        cur = _conn.execute("UPDATE intel_flags SET resolved_by=?, resolved_at=?, resolution=? "
                            "WHERE target_kind=? AND target_id=? AND resolved_at IS NULL",
                            (by, at, resolution, target_kind, str(target_id)))
    return cur.rowcount


@_intel_read
def intel_flag_count_open() -> int:
    return _conn.execute("SELECT COUNT(DISTINCT target_kind || ':' || target_id) FROM intel_flags "
                         "WHERE resolved_at IS NULL").fetchone()[0]


def intel_set_hidden(entry_id: int, hidden: bool, admin_id: str, admin_name: str | None,
                     note: str | None, at: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE intel_entries SET hidden_at=?, hidden_by=? WHERE id=?",
                      (at if hidden else None, admin_id if hidden else None, entry_id))
        _conn.execute("INSERT INTO intel_mod_log (entry_id, action, admin_id, admin_name, note, created_at) "
                      "VALUES (?,?,?,?,?,?)", (entry_id, "hide" if hidden else "unhide", admin_id,
                                               admin_name, note, at))


def intel_set_locked(entry_id: int, locked: bool, member_id: str, member_name: str | None,
                     note: str | None, at: str) -> None:
    with _lock, _conn:
        _conn.execute("UPDATE intel_entries SET locked_at=?, locked_by=? WHERE id=?",
                      (at if locked else None, member_id if locked else None, entry_id))
        _conn.execute("INSERT INTO intel_mod_log (entry_id, action, admin_id, admin_name, note, created_at) "
                      "VALUES (?,?,?,?,?,?)", (entry_id, "lock" if locked else "unlock", member_id,
                                               member_name, note, at))


@_intel_read
def intel_mod_log(entry_id: int) -> list[dict]:
    return [dict(r) for r in _conn.execute(
        "SELECT * FROM intel_mod_log WHERE entry_id=? ORDER BY created_at DESC, id DESC", (entry_id,))]


@_intel_read
def intel_hidden_entries(limit: int = 100) -> list[dict]:
    return [dict(r) for r in _conn.execute(
        "SELECT id, kind, title, slug, hidden_at, hidden_by, author_name FROM intel_entries "
        "WHERE hidden_at IS NOT NULL ORDER BY hidden_at DESC LIMIT ?", (limit,))]
