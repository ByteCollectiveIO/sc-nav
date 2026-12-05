# Repeat runs: a light profit tracker on top of Ops — design (open questions)

Status: 🚧 **slices 1–4 built 2026-12-05** (§8; as-built model in §6.1) · 📐 design 2026-11-14 · **org answered 2026-11-25** (§9; re-cut below):
equal split, no leadership cut, org members only, loot sold after the run,
payouts both during and at the end. A short round 2 of questions is in §9.1.
Backlog #51. Builds on [event-operations.md](event-operations.md) (Ops); read
that doc's §5–§6 and §9 first, since this one changes none of it.

## 1. The request

A self-hosting org asked for a "Mission Profit Tracker", separate from the
event tools. Paraphrased:

> We run a gold farming mission in Pyro several times a day, and people
> join and leave all the time. We need a simple way to add or remove players
> at any point, record the total profit, track each person's payout, mark
> people as paid, and keep a receipt for every run. The goal is transparency:
> proof of payment, so nobody can claim they weren't paid or accuse leadership
> of keeping the money. The run leader isn't technical, so it has to be easy.

Their goals, in their words: **who took part, how much they earned, and
proof they were paid.**

Their answers (§9) sharpened it: the "gold farm" isn't mining. They loot NPC
ships' cargo holds and **sell the cargo later**, and they want the tool
**generic enough for other kinds of missions** too. So nothing on this screen
may assume mining, refining, or a sale at the end of each run.

## 2. What already exists

Ops (`#/ops`, shipped v1.18.0) already covers most of this, on the org's
`stable` channel:

| They asked for | Ops today |
|---|---|
| Add/remove players any time | Roster accepts members and named guests in every phase before Closed; edits after Live are logged |
| Record total profit | Ledger income rows with a *held by* person |
| Track individual payouts | `derive_op_split` (equal split, largest-remainder rounding, expenses first) → per-person share |
| Mark people as paid | `plan_op_transfers` → "A → B 142,000 aUEC"; the payer marks **Sent**, the recipient marks **Received** |
| Proof / receipts | Append-only op log; Mission record at `#/ops/<id>`; Discord summary on close |

The design intent was also the same as theirs: "make it transparent so
nobody can argue about payouts", with the log as the official record.

**So the gap is weight and repetition, not missing features.** Ops is built
around one planned operation: phases, a rules panel, contracts, loot rolls.
Running it six times a day for one repeated mission, by someone who isn't
technical, takes too many steps. And each run starts from nothing.

### 2.1 Why not a separate app

A second app would need its own split, transfers, proof and record, and the
org's money history would end up in two places that disagree. One engine with
a much simpler front door keeps one record and one set of tested math. To the
org it should still *feel* like its own thing (§4.1), which is what "separate"
was really asking for.

## 3. Gaps

1. **Presence is fixed per op, but play is fluid.** People join, leave and
   rejoin several times a day. Ops has one roster row per person with one
   optional `joined_at` / `left_at`, so a second stint can't be recorded, and
   every new run means rebuilding the roster and choosing rules again.
2. **The run screen is too heavy.** Phases, contracts and loot are noise for
   a farm loop.
3. **No view across runs.** "How much did I earn today, and have I been paid
   all of it?" can't be answered without opening every op.
4. **Proof has holes.** Received is strong, because the payer can't fake the
   recipient's tap, but:
   - guests have no account, so they can never confirm (moot for now: org
     members only, Q8);
   - members who never open the app leave payments unconfirmed forever;
   - Game.log has no aUEC transfer or wallet line (see the game-log notes in
     §12 of event-operations.md and the watcher captures), so there's no
     automatic proof to fall back on.
5. ~~No leadership / org cut.~~ Not a gap: the org takes no cut; the leader
   is just another share (§4.6).
6. **One sale can cover several runs.** Looted cargo piles up in the hold and
   gets sold later, often in one trip. Ops ties income to one op, so a sale
   that covers runs #2–#4 has no place to go (§4.3).

## 4. Proposal

### 4.1 The model: a session, people coming and going, runs inside it

Play is fluid. Someone joins at 13:00, leaves at 14:10, comes back at 16:30
and leaves again at 17:15, and nobody should have to fill in a form for any
of that. So the thing the leader opens is the **session** (the day's farm),
not a run, and its main screen is a **crew board**:

```
┌ PYRO CARGO RAID · Sat 14 Nov ─ leader: <name> ───── RUN 4 · 0:38 ┐
│ ON THE RUN (5)                                                    │
│  [● Kestrel  0:38] [● Vex  0:38] [● Bolvangar  0:12]              │
│  [● Rook  0:38]    [● Mags  0:38]                                 │
│                                                                   │
│ OFF · seen today                                                  │
│  [○ Ash  left 15:02]  [○ Juno  left 13:40]     [+ someone new]    │
│                                                                   │
│                                         [ Run done ]              │
│ EARLIER RUNS                                                      │
│  #3  unsold · 6 crew                                           ›  │
│  #2  unsold · 5 crew                                           ›  │
│  #1  1,180,000 aUEC · sold · 6 crew · paid 4 of 6              ›  │
│                                        [ Record a sale ]          │
└───────────────────────────────────────────────────────────────────┘
```

Three ideas carry the whole design:

1. **Tapping a name is the only way to log presence.** Tap a name under
   ON THE RUN and it moves to OFF, stamped "left 15:02". Tap it under OFF and
   it moves back, stamped "back 16:30". Someone new goes in through
   **+ someone new** (member search) and starts ON. Org members only (§9 Q8):
   no guest entry on this screen, so every recipient can confirm a payment.
   Guests stay possible in full Ops.
2. **Every tap writes a timed stint** (in → out) to the session. Nobody
   types a time unless they need to correct one (§4.2).
3. **Runs are just the stretches between "Run done" taps.** Who earned a
   share of a run is worked out from the stints that overlap it (§4.4). The
   leader never builds a roster for a run.

A session is an ordinary set of operation rows underneath (one per run, plus
the session row), so the split, payments, log and Mission record are the Ops
engine unchanged. Contracts, loot, the rules panel and deputies are hidden on
this screen and stay reachable under "More". The entry point is the one
**Start an op** box in Ops (§4.1.1). The session name is free text
("Pyro cargo raid", "Bunker sweep") and nothing on the screen names an
activity, so it serves any repeated mission.

#### 4.1.1 Entry point: one button that asks (settled 2026-12-05)

There is no second button and no tile of its own. The Ops page's existing
**Quick op** box becomes **Start an op**, and it asks one question:

```
START AN OP
Name  [ Pyro cargo raid        ]

( ) One mission
    One crew, one payout at the end.
( ) Repeat runs
    Same mission over and over. People come and go;
    each run's take is split among who was on it.

                                   [ Start ]
```

- **One mission** is today's quick op, unchanged: the full Ops page with
  phases, rules, contracts, loot and guests.
- **Repeat runs** opens the session and its crew board (§4.1).
- **One mission** is pre-selected, so a member who used quick ops before gets
  exactly what they got before by pressing Start.

**Why one button:** two names side by side ("Quick op" and a "Quick Run")
read as heavy and light versions of the same thing, and they aren't. The
real difference is one mission versus the same mission repeated with a
changing crew, and the choice explains that at the moment someone has to
make it. Nobody has to learn two names.

**Rejected:** folding quick ops into sessions (a quick op = a session with
one run). It's tidier, but it would move guests, contracts and loot rolls
behind "More" for today's quick ops, and this design changes nothing in Ops.

**Naming:** "quick op" stays as the label for one-mission ops started here
(the board chip, the Settings copy); a session shows on the board as
**repeat runs**.

### 4.2 Logging in and out without mistakes

The non-technical leader will mis-tap, forget, and log things late. The screen
has to absorb that instead of punishing it:

- **Undo toast on every tap** (8 s): "Ash left at 15:02 · Undo · Earlier…".
  Undo deletes the stint edge outright, no log noise.
- **"Earlier…"** opens one row of quick picks: *5 · 15 · 30 · 60 min ago*
  or an exact time. That covers "he left a while ago, I forgot to tap" in one
  extra touch.
- **Bounce merge:** going back ON within 2 minutes of going OFF joins the two
  stints into one. A disconnect-and-rejoin, or a mis-tap noticed late, leaves
  no gap.
- **Fix it later from the timeline.** The session page has a timeline: one
  bar per person, stints drawn on it, run boundaries as vertical lines.

  ```
            13:00     14:00     15:00     16:00     17:00
  runs      |#1-------|#2--------|#3-------|#4-------|
  Kestrel   ███████████████████████████████████████████
  Ash       ████████████████          ███████████
  Juno      ███████
  Mags                     ████████████████████████████
  ```

  Tap a stint to drag or type its start/end, or delete it. Each edit is
  logged (who, old → new times). Once a run has a marked payment, editing a
  stint inside it re-plans only unmarked payments (event-operations.md §6.3),
  and says so before saving.
- **Forgotten check-outs.** Closing the session checks everyone still ON out
  at that moment, after showing who that is ("3 people still on — check them
  out now?"). A session idle for 12 h closes itself and checks everyone out
  at the **last activity**, not 12 h later, so nobody accrues a night of
  presence. Anyone ON for 4 h straight with no tap gets a quiet "still on?"
  marker on their chip.
- **Self check-in (pending §9 Q12).** Members can tap themselves on or off
  from their own screen, and the leader sees it happen live (WS, like the
  Ops roster). The log records "self". The leader can still correct it.

No automatic presence for now: we don't know of a Game.log line for party
join/leave. If a capture finds one, the watcher could feed the same stints
later (the [watcher-modular-hud.md](watcher-modular-hud.md) §9.2 captures are
where to look).

### 4.3 Runs and sales

The org sells looted cargo **after** the run (§9 Q1, Q2, Q13), and cargo from
several runs often sits in the hold until one trip sells it. So a run and a
sale are two separate things:

- **Run done** stamps the end of the current run and starts the next one at
  the same instant with whoever is ON. There is no separate "Run again" step.
  A finished run is **unsold**, which is the normal state, not a warning.
- **Record a sale** (on the session, not on one run): amount, who sold it
  (defaults to the leader, but any crew member can hold it, since cargo may be
  spread over several ships), and **which runs it covers**: a tick box per
  unsold run, all ticked by default. A tick box below it, "this sells
  everything from these runs", is on by default and marks those runs
  **sold**. Off = the runs show "part sold" and wait for another sale.
- **A sale that covers several runs is divided evenly across them** (pending
  §9.1 R1), then each run's part is split equally among that run's crew
  (§4.4). Nobody records what each run looted, and the org doesn't want
  inventory (Q9), so even division is the only rule a leader can apply
  without bookkeeping. The leader can type an uneven division per run in the
  same dialog when one run clearly carried more ("#2 was the big haul").
- Several sales can cover the same run (cargo sold at two terminals).
- An **expense** (fuel, repairs, a fine) is recorded the same way as a sale:
  amount, who paid it, which runs it covers. It comes off before the split.
- A run nobody earned anything on (wipe, server crash) gets **No take**, which
  marks it sold with a zero pot and keeps it on the record.

Rounding: per-person amounts are summed across runs **before** rounding, then
rounded once with largest remainder, so a three-way sale divided over four
runs doesn't leak an aUEC per step.

Nothing here assumes the loot is ore, cargo or bunker drops: a sale is just
aUEC that came in, which keeps the screen generic for any mission.

### 4.4 Turning presence into shares (org answer: split equally)

Every person who was on for **at least 2 minutes** of a run gets **one equal
share** of that run. That's the org's rule (Q4), and it's the simplest one to
explain: "on run #3 (joined 15:20) → 1 of 6 shares". The explanation line is
always shown beside each share, so nobody has to trust a number they can't
check. The 2-minute floor is the bounce window (§4.2): tapping someone on just
as the leader taps Run done doesn't give them a share of the run that ended.

- The leader can override one person's share in one run (the existing Ops
  `share_override` + required reason), e.g. someone who joined in the last
  five minutes. Whether joining or leaving partway should ever cost a share
  by default is §9.1 R3.
- Attendance labels are derived for the record: on the whole run = Present,
  joined after it started = Late, left before it ended = Left Early. They are
  labels only; they don't change the share.
- New pure function `run_crew(stints, run_start, run_end, min_s=120)` → the
  people with a share, tested. `derive_op_split` takes the weights as given
  (all 1, or the override).
- Offered but **not built**, since the org chose equal: by-time shares and
  full/half shares. If they ever want one, it's a change to `run_crew`'s
  weights, not to the data.

### 4.5 When payment happens (org answer: both)

The org pays **both** during the session and at the end (Q5/Q15). So there is
**one payment list per session**, always live: each person's earnings across
every sold run, minus what they've already been paid. Anyone can be paid from
it at any point, and that payment simply lowers what the list shows for them
afterwards. A person whose balance is zero drops off the list. "You were on
4 runs, earned 512,300, paid 512,300" is easy to follow when people drift in
and out all day, and it avoids 6 runs × 8 people = 48 separate per-run
payment lists.

The engine already works this way: payments are tracked as **owed minus
paid**, and only a marked payment is stored (event-operations.md §6.3). The
hard part is **someone who leaves before their runs are sold**.

#### Paying someone who's leaving

Their chip (ON or OFF) has **Pay now**, which shows two lines:

```
┌ Pay Ash now ────────────────────────────────────────────┐
│ Sold runs                  #1 #2    owed  212,400   [Pay] │
│ Unsold runs                #3 (1 of 6 shares)            │
│     ○ Pay later, when #3 is sold  (stays on final list)   │
│     ○ Cash out now for [ 90,000 ]  ≈ estimate 94,000      │
└───────────────────────────────────────────────────────────┘
```

1. **Owed for sold runs.** Exact, already computed. Paying it is
   an ordinary marked payment. Nothing else changes.
2. **Unsold runs.** Two honest options (which ones the org wants is
   §9.1 R4; until then only Pay later is built):
   - **Pay later** (default). They stay in those runs' split and appear on
     the final list only for those runs.
   - **Cash out.** The leader pays an agreed amount now (prefilled with an
     estimate: the session's average share per run so far × the unsold runs
     they were on). They're **removed from those runs' split**, and the cash-out
     amount comes off those runs' pots like an expense, shared by everyone
     still in them. The record says it plainly: "Ash cashed out at 15:02 for
     90,000, covering run #3". If #3 sells high or low, the rest of the crew
     carries that difference, which is the deal everyone can see.

What's deliberately **not** offered: an *advance* (pay an estimate but keep
them in the split, then settle up). If the estimate was high, the person who
left owes money back, and chasing someone who logged off for a refund is
the exact argument this tool exists to prevent.

Someone who cashes out and later comes back starts fresh: their new stints
earn normally in runs after the cash-out.

#### Data

- Payments made during a session belong to the session, not a run
  (`op_transfers.session_id`, nullable, `op_id` null for a session payment).
  This is the only payment list in run mode.
- Cash-outs get their own table (§6): who, amount, when, which runs it
  covers (the runs they were on that were unsold at that moment, frozen when
  the cash-out is recorded). `run_crew` leaves a cashed-out person out of a
  covered run; `derive_op_split` sees the cash-out as an expense of those
  runs, divided evenly across them.

### 4.6 No leadership cut (org answer)

Leadership takes no cut: the leader is just another share (Q3). So there is no
cut rule, and `derive_op_split` is untouched. Two things follow:

- The leader is ON from the moment they start the session, like anyone else,
  and earns a share of every run they're on.
- When the leader holds the money (the default "sold by"), the record shows
  the leader's own share as paid to themselves automatically, so the payment
  list never asks them to send money to themselves.

### 4.7 Proof of payment

The org hasn't said what counts as proof yet (§9.1 R5), so the default is all
three below. Because it's org members only (Q8), every recipient has an
account and can confirm.

| Level | How | Label |
|---|---|---|
| **Confirmed** | Recipient taps Received (exists today) | "received ✓" |
| **Attested** | Payer marks Paid and attaches a screenshot of the in-game transfer | "paid · screenshot" |

- **Screenshot attachments** reuse the Intelligence image pipeline
  (`server/intel_files.py`: magic-byte sniff, pixel cap, WebP re-encode, which
  also strips metadata). Visible to the session's crew and admins. Counts
  toward the org's image quota. One image per payment, replaceable until the
  recipient confirms. This covers members who never open the app.
- **Discord receipt:** on session close, post a plain receipt to the `ops`
  notify category: session name, runs, sales, crew, each person's total and
  paid / confirmed state, with a link to the record. No pings by default; it's
  a record (same call as event-operations.md §9.3).
- **Confirm nudge (optional):** one ping per unconfirmed recipient, 24 h after
  the payer marks Paid. Honors `notify_opt_out` like every other ping. Opt-in
  per org.

### 4.8 What stays out

- **No inventory** (Q9, confirmed). Sales are aUEC on the session record only.
  Nothing touches the Resource Manager, and the looted cargo itself is never
  itemized.
- **Shared contracts are never money here** (Q6, confirmed). The game pays
  everyone it was shared with in equal cuts (in-game confirmed,
  event-operations.md §6.1.1).
- **No loot division.** PvE loot (bunkers) is sold later too (Q2), so it's a
  sale like any other. The Ops loot tools stay hidden on this screen.
- **No guests.** Org members only for now (Q8). Adding guests later means
  bringing back the Attested-only wording for people who can't confirm.
- **No hour-by-hour pay rates or wages.** Shares come only from sales and who
  was on (§4.4).

## 5. Permissions

Same as Ops (event-operations.md §3.2): the run's creator is the organizer;
deputies and admins share their powers; crew see everything and confirm
payments addressed to them. **Run done**, sales, expenses and session close
are organizer-only; tapping *other people* in and out is organizer-only, tapping
yourself is open to members if the org turns on self check-in (§4.2).
The org may want a "run leader" role that can start runs without being an
admin; today any member can create a quick op, so this already holds.

## 6. Data model (sketch)

```sql
ALTER TABLE operations ADD COLUMN mode TEXT NOT NULL DEFAULT 'full';  -- full | run
ALTER TABLE operations ADD COLUMN session_id INTEGER;                 -- NULL unless run mode

CREATE TABLE op_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,   -- AUTOINCREMENT on every record table (Ops rule)
  name TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  closed_at REAL,
  rules TEXT                               -- JSON snapshot: min_s, self check-in
);

-- one row per person per session (members only, §4.8); runs derive their
-- roster rows from this + the stints
CREATE TABLE op_session_people (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL,
  discord_id TEXT NOT NULL
);

-- §4.3: a sale or expense belongs to the session and names the runs it covers.
-- op_ledger.op_id is NOT NULL today, so a session entry points at the session's
-- own operation row and carries the runs here.
ALTER TABLE op_ledger ADD COLUMN covers TEXT;  -- JSON {run_op_id: weight}, even = all 1
ALTER TABLE operations ADD COLUMN sold_at REAL; -- run: "everything sold" (or No take)

-- §4.2: every in/out tap. out_at NULL = ON right now (at most one open per person)
CREATE TABLE op_stints (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL,
  person_id INTEGER NOT NULL,              -- op_session_people.id
  in_at REAL NOT NULL,
  out_at REAL,
  in_by TEXT NOT NULL, out_by TEXT,        -- actor ids; "self" is visible as actor == person
  CHECK (out_at IS NULL OR out_at > in_at)
);

-- §4.5: the one payment list is per session
ALTER TABLE op_transfers ADD COLUMN session_id INTEGER;

-- §4.5 cash-out: paid now, removed from the split of runs not yet sold
CREATE TABLE op_cashouts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL,
  person_id INTEGER NOT NULL,
  amount INTEGER NOT NULL,                 -- aUEC, agreed and paid
  at REAL NOT NULL,
  covers TEXT NOT NULL,                    -- JSON list of run op ids, frozen at record time
  by_id TEXT NOT NULL,
  transfer_id INTEGER                      -- the marked payment that carried it
);

-- §4.7 proof
ALTER TABLE op_transfers ADD COLUMN proof_file_id INTEGER;  -- intel_files row
```

Run boundaries are the runs' own `started_at` / `ended_at`. Org settings gain
`ops_run_rules` (the session default: self check-in on/off). Who has a share,
each run's pot and the per-person session rollup are derived, never stored,
like Ops stats. Stint edits go to `op_log` with old → new
times; undo within the toast window doesn't.

### 6.1 As built (slice 1)

Leaner than the sketch above, with the same behaviour:

- **No `op_sessions` / `op_session_people` tables.** A session is an
  `operations` row with `kind = 'session'` (like the loot roll's
  `kind = 'roll'`), and its crew is that op's `op_roster` (members only).
  Each run is an `operations` row with `kind = 'run'` and `session_id` = the
  session, spanning `started_at` → `ended_at`. Stats queries already count
  only `kind = 'op'`, so sessions and runs never inflate attendance.
- **`op_stints`** as sketched, keyed by the session's roster row, epoch
  seconds, plus `edited_at` (the wall time of the last write): Undo and
  "Earlier…" only touch a tap made in the last 5 minutes. Taps write no
  log rows (the stints are the record); Run done, No take and End session do.
- **`operations.sold_at`** marks a run sold; slice 1 only sets it for No take.
- The generic op routes refuse a session or a run (409, `_require_op`
  kinds); the session has its own routes under `/api/ops/{id}/session/…`
  (tap, undo, retime, run-done, `runs/{rid}/no-take`, end, DELETE =
  discard while run #1 is the only run). `GET /api/ops/{id}` answers with
  the session view; a run's id shows its session.
- **Ending a session** drops the current run if nobody has a share of it yet
  (Run done tapped just before End session), instead of recording an empty run.
- Pure logic in `nav_core`: `plan_stint_tap`, `plan_stint_retime`,
  `run_crew` (`RUN_MIN_S`, `RUN_BOUNCE_S`).
- Self check-in (§4.2, pending R6) is not built: only the leader, a deputy
  or an admin taps.

Slice 2 (sales + the payment list):

- **No `op_transfers.session_id`.** Sales, expenses and payments sit on the
  session's own op row (`op_ledger.op_id` / `op_transfers.op_id` = the
  session), so the Ops payment engine is reused as is (`_op_payments`,
  `_mark_transfer`). `op_ledger` gains `covers` (JSON {run id: weight}; even =
  all 1, an uneven split stores the typed aUEC) and `closes` ("this sells
  everything from these runs").
- **Run state is derived**, never stored: sold (a live sale on it says it
  sells everything) · part sold · unsold · no take. Voiding a sale reverts it.
  No take is refused on a run with money on it, and a sale can't cover a run
  that's still going, marked No take, or has nobody with a share.
- **Every live sale counts toward the payment list, part sold or not.** It's
  aUEC already in someone's wallet, so paying it out during the session is
  exact; "Pay now covers sold runs only" (§4.5) was about *estimates* for
  unsold runs, which is the cash-out of slice 5.
- **An expense on a run that hasn't sold is held** until that run has a sale:
  nobody is charged for fuel before there's cargo money, and whoever paid it
  is paid back once the run sells (found in the browser pass: fuel over an
  unsold run made the crew "owe" money). A run that sells for less than its
  expenses still shows the loss.
- `nav_core.session_split` divides each entry across runs by weight, then
  equally among each run's crew, and rounds what each person is owed ONCE
  (largest remainder), so balances always add up to zero.
- Leader's own share: nothing special was needed. Whoever holds a sale keeps
  their own share and the plan only sends the rest.

Slice 3 (timeline + loose ends):

- **Timeline** under Runs: one bar per person, run starts as dashed lines,
  an open stretch fades out at "now". It's collapsed while the session is
  live and open once it has ended. Tap a bar to fix its start/end (typed to
  the minute; the stored seconds are kept when a minute is unchanged) or
  delete it; **+** adds a stretch nobody tapped. Routes
  `POST /session/stints`, `PUT|DELETE /session/stints/{id}`; rules in
  `nav_core.check_stint` (not before the start, not past now or the end,
  no overlap with their own stretches, only their latest may stay open and
  only while live). Each is logged old → new with an optional reason, and
  the session log now shows reasons.
- Edits are allowed until the session is **closed**, including after it
  ends. Shares re-derive and only unmarked payments re-plan; the editor
  says so when any payment is marked. A marked payment that turns out too
  big comes back as a correction, as in Ops.
- **Forgotten check-outs:** the End session confirm already names who is
  still on (slice 1). **Idle auto-close** rides the minute sweep loop
  (`_session_idle_sweep`): 12 h with no activity (a tap, a stint edit, a
  run boundary or anything logged, like a sale) ends the session AT the
  last activity, via the same `_end_session` as the button.
- **"Still on?"**: a crew chip on 4 h with no tap or edit shows a quiet
  dashed "still on?" tag (`check` on the chip). It's a hint only.
- Errors that quote times are built in the browser (local time); the
  server's 409 doesn't quote times, since its clock is UTC.

Slice 4 (proof + receipts):

- **Screenshot:** `POST /session/transfers/{tid}/proof` (multipart, ≤ 15 MB
  in) by the payer or a manager, on a payment marked sent and not yet
  confirmed; replacing is the same call. `intel_files.reencode` (sniff, pixel
  cap, WebP, metadata stripped) → the Intelligence file store via
  `_store_image` (dedup, image quota, 1 GB disk floor) →
  `op_transfers.proof_file_id`. Served by `GET` on the same path to the
  session's crew, its managers and admins only (`proof_url` is null for
  anyone else), never through `/api/intel/files`. The intel sweep keeps
  any file a payment uses. Rate bucket `proof`.
- **Labels:** `level` on each payment view = `confirmed` (received) ·
  `attested` (sent + screenshot, "paid · screenshot") · null. Confirmed
  outranks Attested; a confirmed payment's screenshot is frozen.
- **Close session** (`/session/close`, settle → closed): no more sales,
  voids or timeline edits; payments can still be marked and screenshots
  attached. **Reopen** (`/session/reopen`, reason required) → settle; posts
  the same "record reopened" note as Ops. Both log as `phase`.
- **Receipt** (`_session_receipt_embed`) on close, to the `ops` category
  (else `events`): runs (sold / part sold / no take), sold / expenses /
  split, then per person earned + received ✓ / paid · screenshot / sent,
  unconfirmed / still to send / sends, and how many payments are still
  open. No pings. A re-close after a reopen posts "Receipt updated". Built
  as a plain embed, not a customizable template (like the reopen note).
- **Confirm nudge:** setting `ops_confirm_nudge` (Settings → Apps, Ops
  payout defaults; off by default). `_session_confirm_nudges` on the minute
  sweep: a session payment sent ≥ 24 h ago, unconfirmed and undisputed,
  pings its recipient once (`nudged_at` claim; `_mentions` honors the
  ping opt-out). Sessions only; Ops payments aren't nudged.

## 7. Settled calls this design inherits (don't undo)

- Received counts; Sent alone never closes a payment.
- Only a marked payment is stored; the rest re-plans from what's still owed.
- Rules are amendable with a logged reason, never hard-locked.
- Contracts are a checklist, never pot money.
- Player-to-player aUEC transfers have no fee.

## 8. Build slices (re-cut 2026-11-25 after the org's answers)

1. ✅ **Session + crew board** (built 2026-12-05). The **Start an op** box with its One mission /
   Repeat runs choice (§4.1.1), sessions, members, stints, tap on/off with
   undo, "Earlier…" back-dating, bounce merge, Run done, No take, `run_crew` equal
   shares + tests.
2. ✅ **Sales + the session payment list** (built 2026-12-05). Record a sale / expense across runs
   (even division, optional uneven), sold / part sold state, the one live
   payment list (owed − paid), Pay now for sold runs, leader's own share
   auto-settled, session page with the per-person rollup. This is the core
   of "paid both during and at the end".
3. ✅ **Timeline + loose ends** (built 2026-12-05; self check-in still waits on R6). Timeline view with stint editing, forgotten
   check-outs, idle auto-close, "still on?" markers, self check-in (if R6
   says yes).
4. ✅ **Proof + receipts** (built 2026-12-05). Screenshot attachment on a payment, Attested vs
   Confirmed labels, Discord receipt on session close, optional confirm
   nudge.
5. **Cash-out for unsold runs.** Only if R4 says they pay people for runs
   that haven't sold yet.

Dropped: the org cut slice (no cut, Q3) and guest support in run mode (Q8).

## 9. Open questions (sent to the org 2026-11-14, answered 2026-11-25)

The org answered nine combined questions; they map onto the table below. A
blank answer means they didn't cover it, and the default is what gets built.

| # | Question | Why it matters | Default if unanswered | Org answer |
|---|---|---|---|---|
| Q1 | What is a "gold farming run"? Mining → refining → selling, with one total divided? Does each person sell their own and report what they made? | Decides whether income is one row held by the leader or many rows held by each crew member | One total, held by the leader | **Not mining.** They loot NPC ships' cargo holds and sell the cargo later. Must stay generic for other missions. → §4.3 sales across runs, any crew member can hold a sale |
| Q2 | For PvE runs like bunkers, is loot divided on the spot or sold later? | Whether run mode needs loot (Ops has it, hidden in run mode) | Loot hidden; sold loot = income | **Sold later.** → a sale like any other, loot tools hidden |
| Q3 | Does leadership take a cut (e.g. 10% for the org)? Percentage or flat? Who holds it? | §4.6 | No cut | **No cut;** leadership is just another player getting a share. → §4.6, cut slice dropped |
| Q4 | How is the split worked out when people come and go: by time on the run, full/half shares, or anyone who was on gets a full share? | §4.4 picks the session's presence rule | By time | **Split equally.** → one equal share per run for anyone on ≥ 2 min (§4.4); edge case asked again in R3 |
| Q5 | Are people paid after every run, or once at the end of the session? (See also Q15.) | §4.5 fork, and the biggest piece of new work | Per run (existing behavior) | **Both.** Profit is handled after the run is done. → one live payment list per session (§4.5) |
| Q6 | Are shared contracts counted as profit? | They're paid by the game already; counting them again double-pays | Never in the pot (shown beside it) | **No.** Matches the default |
| Q7 | What counts as proof for you: recipient confirmation, a screenshot, a Discord receipt? | §4.7 scope | All three, nudge off | Not answered (asked again in R5) |
| Q8 | Is it only org members, or do non-org mates join too? | Guests can't confirm, so proof for them is weaker | Guests allowed, labeled | **Org members only** for now. → no guests in run mode |
| Q9 | Should amounts be light and per-run only, not tied to any inventory? | Confirms §4.8 | Yes, per run only | **Yes**, light and ephemeral |
| Q10 | Do you want it to show as its own tile, or is a "Runs" tab inside Ops fine? | Naming and entry point only, no engine change | "Runs" tab in Ops | **Settled by us 2026-12-05:** no tile and no tab. The Ops **Start an op** box asks *One mission* or *Repeat runs* (§4.1.1) |
| Q11 | Have you used Ops (`#/ops`) already? What felt wrong about it? | Tells us exactly what to strip from run mode | — | Not answered (R7) |
| Q12 | Should members be able to check themselves in and out from their own screen, or only the leader? | §4.2 self check-in | On for members; leader can correct | Not answered (R6) |
| Q13 | Does a run have a clear end (mission turned in, ore sold), or is it one long grind with periodic sales? | Whether "Run done" is a natural tap | Leader taps Run done | Partly: profit is handled after the run, cargo sold later. → Run done stays; sales are separate (§4.3) |
| Q14 | Roughly how long is a run, and how often does someone leave mid-run? | Whether a share rule beyond equal is needed | — | Not answered (R3) |
| Q15 | Do you pay out at the end, during, or both? If someone plays an hour and leaves, are they paid on the spot? Does that cover runs not sold yet? | §4.5 Pay now and cash-out | At the end; Pay now covers sold runs only | **Both.** Whether an on-the-spot payment covers unsold runs is not answered (R4) |

### 9.1 Round 2 (short, to send back)

Written for the run leader, plain words:

| # | Question | What it decides | Default until answered |
|---|---|---|---|
| R1 | When you sell, is it usually cargo from several runs at once? If so, is it fair to split that sale evenly across those runs? | §4.3 even division across runs | Even, with a manual override |
| R2 | Who usually sells the cargo: the leader, or whoever has it in their ship? | Who "holds" a sale, and so who sends the payments | Leader by default, anyone can be picked |
| R3 | If someone joins or leaves partway through a run, do they still get a full equal share of that run? | §4.4: whether equal ever needs a "partial" | Yes, full share; leader can override with a reason |
| R4 | If someone leaves before their runs are sold, do you pay them an estimate right then, or pay them later once it sells? | §4.5 cash-out (slice 5) | Pay later |
| R5 | What would you accept as proof someone was paid: they tap "received" in the app, a screenshot of the transfer, a post in Discord? Any or all? | §4.7 | All three |
| R6 | Should members be able to check themselves on and off a run, or only the leader? | §4.2 self check-in | Members can, leader can fix |
| R7 | Have you tried Ops (`#/ops`)? What felt heavy about it? | What to strip from the Repeat runs screen (the entry point is settled, §4.1.1) | — |
