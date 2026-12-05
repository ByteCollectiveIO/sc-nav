# Repeat runs: a light profit tracker on top of Ops (design)

Status: slices 1 to 4 built 2026-12-05 (§8; as-built notes in §6.1). Design
2026-11-14; the org answered on 2026-11-25 (§9): equal split, no leadership
cut, org members only, loot sold after the run, payouts both during and at
the end. Round 2 questions are in §9.1. **Revision 2026-12-05 (§4.9):** after
using it, we found the page doesn't show where loot goes during a run, guests
are needed after all, and the timeline spreads early taps too far apart. That
section is the next thing to build.

Backlog #51. Builds on [event-operations.md](event-operations.md) (Ops). Read
that doc's §5, §6 and §9 first; nothing here changes them.

## 1. The request

A self-hosting org asked for a "Mission Profit Tracker", separate from the
event tools. Paraphrased:

> We run a gold farming mission in Pyro several times a day, and people
> join and leave all the time. We need a simple way to add or remove players
> at any point, record the total profit, track each person's payout, mark
> people as paid, and keep a receipt for every run. The goal is transparency:
> proof of payment, so nobody can claim they weren't paid or accuse leadership
> of keeping the money. The run leader isn't technical, so it has to be easy.

In their words, they want to know who took part, how much each person
earned, and proof that they were paid.

Their answers (§9) changed the picture. The "gold farm" isn't mining: they
loot NPC ships' cargo holds and sell the cargo later. They also want the tool
to work for other kinds of missions, so nothing on this screen may assume
mining, refining, or a sale at the end of each run.

## 2. What already exists

Ops (`#/ops`, shipped v1.18.0, on the org's `stable` channel) already covers
most of the request:

| They asked for | Ops today |
|---|---|
| Add/remove players any time | Roster accepts members and named guests in every phase before Closed; edits after Live are logged |
| Record total profit | Ledger income rows with a *held by* person |
| Track individual payouts | `derive_op_split` (equal split, largest-remainder rounding, expenses first) gives each person's share |
| Mark people as paid | `plan_op_transfers` gives "A → B 142,000 aUEC"; the payer marks Sent, the recipient marks Received |
| Proof / receipts | Append-only op log; Mission record at `#/ops/<id>`; Discord summary on close |

Ops was also built to make payouts transparent so nobody can argue about
them, with the log as the official record.

What Ops lacks is a light way to repeat a run. It is built around one
planned operation, with phases, a rules panel, contracts and loot rolls.
Running it six times a day for the same mission, by a leader who isn't
technical, takes too many steps, and each run starts from nothing.

### 2.1 Why not a separate app

A second app would need its own split, transfers, proof and record, and the
org's money history would end up in two places that disagree. One engine
with a simpler front door keeps one record and one set of tested math. The
org can still experience it as its own thing (§4.1), which is what they
meant by "separate".

## 3. Gaps

1. Presence is fixed per op, but play is fluid. People join, leave and
   rejoin several times a day. Ops has one roster row per person with one
   optional `joined_at` / `left_at`, so it can't record a second stint, and
   every new run means rebuilding the roster and choosing rules again.
2. The run screen is too heavy. Phases, contracts and loot rolls get in the
   way of a farm loop.
3. There's no view across runs. "How much did I earn today, and have I been
   paid all of it?" means opening every op.
4. Proof has holes. Received is strong, because the payer can't fake the
   recipient's tap, but:
   - guests have no account, so they can never confirm;
   - members who never open the app leave payments unconfirmed forever;
   - Game.log has no aUEC transfer or wallet line (see the game-log notes in
     §12 of event-operations.md and the watcher captures), so there's no
     automatic proof to fall back on.
5. One sale can cover several runs. Looted cargo piles up in the hold and
   gets sold later, often in one trip. Ops ties income to one op, so a sale
   covering runs #2 to #4 has nowhere to go (§4.3).

A leadership cut was on this list until the org said they take none (§4.6).

## 4. Proposal

### 4.1 The model: a session, people coming and going, runs inside it

Someone joins at 13:00, leaves at 14:10, comes back at 16:30 and leaves
again at 17:15, and nobody should fill in a form for any of that. So the
leader opens a **session** (the day's farm) rather than a run, and its main
screen is a crew board:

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

(§4.9 reorders this screen around the current run.)

The design rests on three rules:

1. Tapping a name is the only way to log presence. Tap a name under ON THE
   RUN and it moves to OFF, stamped "left 15:02". Tap it under OFF and it
   moves back, stamped "back 16:30". Someone new goes in through
   **+ someone new** and starts ON. The org said members only (§9 Q8), so
   slices 1 to 4 have no guest entry; §4.9.2 adds guests back.
2. Every tap writes a timed stint (in → out) to the session. Nobody types a
   time unless they need to correct one (§4.2).
3. A run is the stretch between two **Run done** taps. Who earned a share of
   a run comes from the stints that overlap it (§4.4), so the leader never
   builds a roster for a run.

Underneath, a session is an ordinary set of operation rows (one per run,
plus the session row), so the split, payments, log and Mission record are
the Ops engine unchanged. Contracts, loot rolls, the rules panel and
deputies don't appear on this screen. The entry point is the **Start an
op** box in Ops (§4.1.1). The session name is free text ("Pyro cargo raid",
"Bunker sweep"), and nothing on the screen names an activity, so any
repeated mission fits.

#### 4.1.1 Entry point: one button that asks (settled 2026-12-05)

There is no second button and no tile of its own. The Ops page's **Quick
op** box became **Start an op**, and it asks one question:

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

- **One mission** is the old quick op, unchanged: the full Ops page with
  phases, rules, contracts, loot and guests. It's pre-selected, so a member
  who used quick ops before gets the same thing by pressing Start.
- **Repeat runs** opens the session and its crew board (§4.1).

Two names side by side ("Quick op" and a "Quick Run") read as heavy and
light versions of the same thing. The real difference is one mission versus
the same mission repeated with a changing crew, and the choice explains that
when someone has to make it.

We also considered folding quick ops into sessions (a quick op as a session
with one run). That would move guests, contracts and loot rolls out of
today's quick ops, and this design leaves Ops alone, so we didn't.

"Quick op" stays as the label for one-mission ops started here (the board
chip, the Settings copy). A session shows on the board as **repeat runs**.

### 4.2 Logging in and out without mistakes

The leader will mis-tap, forget, and log things late, and the screen has to
absorb that:

- Every tap shows an undo toast for 8 s: "Ash left at 15:02 · Undo ·
  Earlier…". Undo deletes the stint edge outright and leaves no log entry.
- **Earlier…** opens one row of quick picks (5, 15, 30 or 60 min ago) or an
  exact time, which covers "he left a while ago, I forgot to tap" in one
  extra touch.
- Going back ON within 2 minutes of going OFF joins the two stints into one,
  so a disconnect and rejoin, or a mis-tap noticed late, leaves no gap.
- The session page has a timeline: one bar per person, stints drawn on it,
  run boundaries as vertical lines.

  ```
            13:00     14:00     15:00     16:00     17:00
  runs      |#1-------|#2--------|#3-------|#4-------|
  Kestrel   ███████████████████████████████████████████
  Ash       ████████████████          ███████████
  Juno      ███████
  Mags                     ████████████████████████████
  ```

  Tap a stint to change its start or end, or delete it. Each edit is logged
  (who, old → new times). If a run already has a marked payment, editing a
  stint in it re-plans only the unmarked payments (event-operations.md
  §6.3), and the editor says so before saving.
- Ending the session checks everyone still ON out at that moment, after
  showing who that is. A session idle for 12 h ends itself and checks
  everyone out at the last activity, not 12 h later, so nobody accrues a
  night of presence. Anyone ON for 4 h straight with no tap gets a quiet
  "still on?" marker on their chip.
- Self check-in waits on the org (§9 Q12, R6). If they want it, members tap
  themselves on or off from their own screen, the leader sees it live (WS,
  like the Ops roster), the log records "self", and the leader can still
  correct it.

There's no automatic presence, because we don't know of a Game.log line for
party join or leave. If a capture finds one, the watcher could feed the same
stints later; the [watcher-modular-hud.md](watcher-modular-hud.md) §9.2
captures are where to look.

### 4.3 Runs and sales

The org sells looted cargo after the run (§9 Q1, Q2, Q13), and cargo from
several runs often sits in the hold until one trip sells it. So a run and a
sale are separate things:

- **Run done** ends the current run and starts the next one at the same
  instant with whoever is ON. A finished run is **unsold** until a sale
  covers it, and that's the normal state.
- **Record a sale** belongs to the session, not to one run. It takes the
  amount, who holds the money (any crew member, since cargo may be spread
  over several ships), and the runs it covers: a tick box per unsold run,
  all ticked by default. Below that, "This sells everything from these runs"
  is on by default and marks those runs **sold**. Turned off, the runs show
  **part sold** and wait for another sale.
- A sale that covers several runs is divided evenly across them (pending
  §9.1 R1), then each run's part is split equally among that run's crew
  (§4.4). Until §4.9.1, nobody records what each run looted, so even
  division was the only rule a leader could apply without bookkeeping. The
  leader can type an uneven division per run in the same form when one run
  carried more ("#2 was the big haul").
- Several sales can cover the same run (cargo sold at two terminals).
- An **expense** (fuel, repairs, a fine) is recorded the same way: amount,
  who paid it, which runs it covers. It comes off before the split.
- A run that earned nothing (wipe, server crash) gets **No take**, which
  marks it done with a zero pot and keeps it on the record.

Each person's amounts are summed across runs before rounding and then
rounded once, with largest remainder, so a three-way sale divided over four
runs doesn't leak an aUEC per step.

A sale is aUEC that came in. It doesn't assume the loot was ore, cargo or
bunker drops, which keeps the screen usable for any mission.

### 4.4 Turning presence into shares (org answer: split equally)

Everyone who was on for at least 2 minutes of a run gets one equal share of
that run. That's the org's rule (Q4), and it's easy to explain: "on run #3
(joined 15:20), 1 of 6 shares". The page shows that line beside each share,
so nobody has to trust a number they can't check. The 2-minute floor matches
the bounce window (§4.2): tapping someone on just as the leader taps Run
done doesn't give them a share of the run that ended.

- Attendance labels are derived for the record: on the whole run = Present,
  joined after it started = Late, left before it ended = Left early. They
  don't change the share.
- `run_crew(stints, run_start, run_end, min_s=120)` in `nav_core` returns
  the people with a share, and it's tested.
- Not built: overriding one person's share in one run (Ops has
  `share_override` with a required reason). Whether joining or leaving
  partway should ever cost a share is §9.1 R3; if the org says yes, this is
  where it goes.
- By-time shares and full/half shares were offered and not built, since the
  org chose equal. Either would change `run_crew`'s weights, not the data.

### 4.5 When payment happens (org answer: both)

The org pays both during the session and at the end (Q5, Q15), so each
session has one payment list, always live. It shows each person's earnings
across every sale, minus what they've already been paid. Anyone can be paid
from it at any point, and that payment lowers what the list shows for them
afterwards. "You were on 4 runs, earned 512,300, paid 512,300" is easy to
follow when people drift in and out all day, and it avoids 6 runs × 8
people = 48 separate payment lists.

The engine already works this way: payments are tracked as owed minus paid,
and only a marked payment is stored (event-operations.md §6.3). The open
problem is someone who leaves before their runs are sold.

#### Paying someone who's leaving

This is slice 5, and it's built only if the org wants it (§9.1 R4). Their
chip would get **Pay now**, which shows two lines:

```
┌ Pay Ash now ────────────────────────────────────────────┐
│ Sold runs                  #1 #2    owed  212,400   [Pay] │
│ Unsold runs                #3 (1 of 6 shares)            │
│     ○ Pay later, when #3 is sold  (stays on final list)   │
│     ○ Cash out now for [ 90,000 ]  ≈ estimate 94,000      │
└───────────────────────────────────────────────────────────┘
```

1. What they're owed from sales so far is exact, and paying it is an
   ordinary marked payment. The payment list already does this today.
2. For runs not sold yet there are two options:
   - **Pay later** (the default, and today's behavior). They stay in those
     runs' split and get paid when the runs sell.
   - **Cash out.** The leader pays an agreed amount now, prefilled with an
     estimate (the session's average share per run so far × the unsold runs
     they were on). They're removed from those runs' split, and the cash-out
     comes off those runs' pots like an expense shared by everyone still in
     them. The record says so: "Ash cashed out at 15:02 for 90,000, covering
     run #3". If #3 sells high or low, the rest of the crew carries the
     difference, and everyone can see that.

An advance (pay an estimate, keep them in the split, settle up later) isn't
offered. If the estimate was high, the person who left owes money back, and
chasing someone who logged off for a refund is the argument this tool
exists to prevent.

Someone who cashes out and comes back later starts fresh: their new stints
earn normally in runs after the cash-out.

Data: cash-outs would get their own table (§6) recording who, how much,
when, and which runs it covers (the runs they were on that were unsold at
that moment, frozen when it's recorded). `run_crew` would leave a
cashed-out person out of a covered run, and the split would treat the
cash-out as an expense of those runs, divided evenly across them.

### 4.6 No leadership cut (org answer)

Leadership takes no cut: the leader is just another share (Q3). So there's
no cut rule. The leader is ON from the moment they start the session and
earns a share of every run they're on. When the leader holds a sale, they
keep their own share and the payment list only asks them to send the rest.

### 4.7 Proof of payment

**Changed 2026-12-05 (user's call):** a screenshot shouldn't be needed to
settle a payment. The payer's (or a manager's) **Confirmed sent** settles a
session payment and records `sent_by` + `sent_at`, shown on the row. The
recipient's confirm and the screenshot are optional extras; a dispute
reopens it. **Undo** (`action: "unsend"`) deletes the stored payment so it
re-plans, refused once it's received, disputed or has a screenshot. View
fields `done`, `can_unsend`, `sent_by_name`; the receipt says "Every payment
sent". One-mission Ops keep recipient confirmation.

The org hasn't said what counts as proof yet (§9.1 R5), so all of these are
on:

| Level | How | Label |
|---|---|---|
| Confirmed | The recipient taps Received | "✓ received" |
| Attested | The payer marks it sent and attaches a screenshot of the in-game transfer | "paid · screenshot" |

- Screenshots reuse the Intelligence image pipeline (`server/intel_files.py`:
  magic-byte sniff, pixel cap, WebP re-encode, which also strips metadata).
  The session's crew and admins can see them, and they count toward the
  org's image quota. A payment has one image, replaceable until the
  recipient confirms. This covers members who never open the app.
- When the session closes, a plain receipt posts to the `ops` notify
  category: session name, runs, sales, each person's total and how much of
  it is confirmed, attested or still open, with a link to the record. It
  pings nobody, since it's a record (same call as event-operations.md §9.3).
- An org can opt in to a confirm nudge: 24 h after a payment is marked sent
  and still unconfirmed, its recipient gets one ping. It honors
  `notify_opt_out` like every other ping.

### 4.8 What stays out

- Inventory (Q9, confirmed). Sales are aUEC on the session record, and
  nothing touches the Resource Manager. The loot log in §4.9.1 is a note on
  the session, not inventory: it holds no prices and moves no stock.
- Shared contracts as money (Q6, confirmed). The game pays everyone it was
  shared with in equal cuts (in-game confirmed, event-operations.md §6.1.1).
- Loot division. PvE loot (bunkers) is sold later too (Q2), so it's a sale
  like any other, and the Ops loot rolls don't appear on this screen.
- Hourly pay rates or wages. Shares come only from sales and who was on
  (§4.4).

### 4.9 Revision 2026-12-05: the leader's flow

After using slices 1 to 4, starting a session and adding people made sense,
but the page breaks down after that. It offers Run done, End session and
Record a sale, and nothing for "we just picked up 32 SCU of gold". The
leader has nowhere to write down loot while the run is going, so when it's
time to sell, they have to remember which run carried what. Two smaller
problems came up at the same time: the org will want to add people who
aren't in the app, and the timeline spread three people added within a
minute far apart.

#### 4.9.1 A loot log for each run

Each run gets a short list of what was picked up. A line holds:

- what it is, as free text ("Gold", "Quantainium", "Weapon crates");
- how much, as a number and a unit (SCU or pieces);
- who has it, a crew member, defaulting to the leader. Cargo is spread over
  ships, and the person holding it is usually the one who sells it;
- an optional note.

A line has no price. The value is only known when it sells, and a guessed
value would end up in someone's payout.

During the run, the current run's card has **Log loot** beside **Run
done**. The form remembers the last item and holder. It opens on the item
box the first time and on the amount after that, so logging the same cargo
again takes one number. A line
goes on the current run by default, and the leader can move it to an
earlier run ("that was from #2").

Selling uses the log. **Record a sale** lists the unsold loot lines, grouped
by run, instead of bare run tick boxes:

```
RECORD A SALE
Amount  [ 1,450,000 ]  held by [ Kestrel ▾ ]

What did it sell?
  #3  [x] 32 SCU Gold          (Kestrel)
      [x]  4 SCU Quantainium   (Vex)
  #4  [x] 18 SCU Gold          (Kestrel)
      [ ]  6 crates            (Mags)

Split across runs   ( ) by how much each run carried   ( ) evenly
                    #3 ≈ 1,044,000   #4 ≈ 406,000
[x] This sells everything ticked
```

- Ticking a line ticks its run, and the runs come from the lines, so the
  leader picks the cargo rather than recalling run numbers.
- When every ticked line has the same unit, the sale can be split across
  runs by how much each run carried. In the example, #3 carried 36 of the
  50 SCU, so it gets 36/50 of the sale. With mixed units ("SCU" and
  "crates"), even is the only automatic choice, and typed amounts per run
  still work. By how much each run carried is the default (§4.9.4).
- "This sells everything ticked" marks those lines sold. A run is sold once
  all its lines are, and part sold while some are left. A run with no lines
  works as it does today.
- Each run row shows its loot ("32 SCU Gold, 4 SCU Quantainium") and whether
  each line is sold, so the board answers "what's still in the hold, and
  whose ship is it in?"
- Lines can be edited or deleted until they're sold, and voiding the sale
  frees them again. Every change is logged.

The log still fits the org's Q9 answer ("light and ephemeral, no
inventory"): lines live on the session record only, and nothing reaches the
Resource Manager.

#### 4.9.2 Guests

The org said members only (Q8). We're adding guests anyway (product call,
2026-12-05), because a pickup pilot who isn't in the app still flies the run
and still gets paid.

- **+ someone new** finds members as now. If the typed name matches nobody,
  the list ends with "Add *Name* as a guest (not in the app)". Ops already
  stores guests this way (`op_roster.guest_name`).
- A guest's chip looks different everywhere: a dashed outline in a separate
  color token and a small "guest" tag. The timeline row, Who gets what, the
  payments list and the receipt all mark them too.
- Shares don't change: a guest on a run gets a share like anyone else.
- Proof is the weak spot, since a guest can't sign in to confirm. As in Ops,
  a manager can mark a guest's payment received, and it shows as
  "received (marked by Kestrel)" rather than "✓ received". Once it's marked
  sent, the payment row prompts for a screenshot, and the receipt tags the
  guest and says "marked received".
- Nudges skip guests, since they have no Discord id to ping.
- Guests earn no stats. An admin can link a guest to a member later with the
  existing Ops guest-linking tool, which moves their record over.

#### 4.9.3 The timeline scale

The timeline's axis runs from the session start to now, with a 60-second
minimum. Three people added a minute apart in a session two or three minutes
old land about a third of the width apart, which reads as hours.

The axis will be at least one hour wide, growing from the start, with tick
marks every 15 minutes while it's under two hours (every other label hidden
on a phone), and a "now" line while the session is live. People added a minute
apart then sit a couple of pixels apart, as they should. After an hour the
axis is the session's real length, as today.

#### 4.9.4 Page order

The live page currently stacks everything: crew, runs, timeline, money, log.
It will follow the order the leader works in:

1. **This run**: the run number and clock, who's on, **Log loot** and
   **Run done**, and this run's loot so far.
2. **Off · seen today** and **+ someone new**.
3. **Runs**: each earlier run with its crew, loot and sold state.
4. **Selling and paying**: Record a sale, Record an expense, Who gets what,
   Payments.
5. **Timeline** and **Log**, collapsed while the session is live.

Two product calls were ours rather than the org's. Both were built as
proposed (2026-12-05):

- A sale splits across runs by how much each run carried whenever every
  ticked line shares a unit, since that's what the log is for. Even and
  typed amounts are one choice away.
- Crew see the loot log read-only; it's how a crew member checks that their
  4 SCU was written down.

## 5. Permissions

Same as Ops (event-operations.md §3.2): the session's creator is the
organizer, deputies and admins share their powers, and crew see everything
and confirm payments addressed to them. Run done, the loot log, sales,
expenses, and ending or closing the session are for managers. Tapping other
people in and out is for managers; tapping yourself would open to members if
the org turns on self check-in (§4.2). Any member can start a session, the
same as a quick op, so the org doesn't need a separate "run leader" role.

## 6. Data model (sketch)

The original sketch is below. §6.1 records what was actually built, which
is leaner.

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

-- §4.9.1 loot log (revision 2026-12-05)
CREATE TABLE op_loot_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL,
  run_id INTEGER NOT NULL,                 -- the run op it came from
  item TEXT NOT NULL,
  qty REAL NOT NULL,
  unit TEXT NOT NULL,                      -- scu | pcs
  holder_roster INTEGER,                   -- whose ship (op_roster row)
  note TEXT,
  by_id TEXT NOT NULL,
  created_at REAL NOT NULL,
  edited_at REAL
);
ALTER TABLE op_ledger ADD COLUMN loot TEXT;  -- JSON list of loot line ids a sale sells
```

Run boundaries are the runs' own `started_at` / `ended_at`. Who has a share,
each run's pot and the per-person session rollup are derived, never stored,
like Ops stats. Stint edits go to `op_log` with old → new times; an undo
within the toast window doesn't.

### 6.1 As built

Slice 1 (session + crew board):

- There are no `op_sessions` / `op_session_people` tables. A session is an
  `operations` row with `kind = 'session'` (like the loot roll's
  `kind = 'roll'`), and its crew is that op's `op_roster` (members only).
  Each run is an `operations` row with `kind = 'run'` and `session_id` = the
  session, spanning `started_at` to `ended_at`. Stats queries count only
  `kind = 'op'`, so sessions and runs never inflate attendance.
- `op_stints` is as sketched, keyed by the session's roster row, in epoch
  seconds, plus `edited_at` (the wall time of the last write). Undo and
  "Earlier…" only touch a tap made in the last 5 minutes. Taps write no log
  rows, since the stints are the record; Run done, No take and End session
  do.
- `operations.sold_at` marks a run sold; slice 1 only sets it for No take.
- The generic op routes refuse a session or a run (409, `_require_op`
  kinds). The session has its own routes under `/api/ops/{id}/session/…`
  (tap, undo, retime, run-done, `runs/{rid}/no-take`, end, and DELETE).
  DELETE removes the session with everything on it: whoever runs it can at
  any point until it's closed, an admin any time (user's call 2026-12-05:
  test runs, mistakes and stale sessions mustn't pile up;
  `_session_can_delete`, view `can_discard`). One confirm that lists
  what goes (typing the name back was dropped: a memory test, not a
  confirmation). `GET /api/ops/{id}` answers with
  the session view; a run's id shows its session.
- Ending a session drops the current run if nobody has a share of it yet
  (Run done tapped just before End session), instead of recording an empty
  run.
- Pure logic lives in `nav_core`: `plan_stint_tap`, `plan_stint_retime`,
  `run_crew` (`RUN_MIN_S`, `RUN_BOUNCE_S`).
- Self check-in (§4.2, pending R6) isn't built: only the leader, a deputy or
  an admin taps.

Slice 2 (sales + the payment list):

- There's no `op_transfers.session_id`. Sales, expenses and payments sit on
  the session's own op row (`op_ledger.op_id` / `op_transfers.op_id` = the
  session), so the Ops payment engine is reused as is (`_op_payments`,
  `_mark_transfer`). `op_ledger` gains `covers` (JSON {run id: weight}; even
  is all 1, an uneven split stores the typed aUEC) and `closes` ("this sells
  everything from these runs").
- Run state is derived and never stored: sold (a live sale on it says it
  sells everything), part sold, unsold, or no take. Voiding a sale reverts
  it. No take is refused on a run with money on it, and a sale can't cover a
  run that's still going, marked No take, or has nobody with a share.
- Every live sale counts toward the payment list, part sold or not. It's
  aUEC already in someone's wallet, so paying it out during the session is
  exact. The earlier wording "Pay now covers sold runs only" (§4.5) was
  about estimates for unsold runs, which is slice 5's cash-out.
- An expense on a run that hasn't sold is held until that run has a sale.
  Nobody is charged for fuel before there's cargo money, and whoever paid it
  is paid back once the run sells. The browser pass found this: fuel over an
  unsold run made the crew "owe" money. A run that sells for less than its
  expenses still shows the loss.
- `nav_core.session_split` divides each entry across runs by weight, then
  equally among each run's crew, and rounds what each person is owed once
  (largest remainder), so balances always add up to zero.
- The leader's own share needed nothing special: whoever holds a sale keeps
  their own share and the plan only sends the rest.

Slice 3 (timeline + loose ends):

- The timeline sits under Runs: one bar per person, run starts as dashed
  lines, and an open stretch fades out at "now". It's collapsed while the
  session is live and open once it has ended. Tapping a bar fixes its start
  or end (typed to the minute; the stored seconds are kept when a minute is
  unchanged) or deletes it, and **+** adds a stretch nobody tapped. Routes
  are `POST /session/stints` and `PUT|DELETE /session/stints/{id}`; the rules
  are in `nav_core.check_stint` (not before the start, not past now or the
  end, no overlap with the person's own stretches, and only their latest
  may stay open, only while live). Each edit is logged old → new with an
  optional reason, and the session log shows reasons.
- Edits are allowed until the session is closed, including after it ends.
  Shares re-derive and only unmarked payments re-plan, and the editor says
  so when any payment is marked. A marked payment that turns out too big
  comes back as a correction, as in Ops.
- The End session confirm names who is still on (slice 1). The idle
  auto-close rides the minute sweep loop (`_session_idle_sweep`): 12 h with
  no activity (a tap, a stint edit, a run boundary, or anything logged, such
  as a sale) ends the session at the last activity, through the same
  `_end_session` as the button.
- A crew chip on for 4 h with no tap or edit shows a dashed "still on?" tag
  (`check` on the chip). It's a hint only.
- Errors that quote times are built in the browser, in local time. The
  server's 409 doesn't quote times, since its clock is UTC.

Slice 4 (proof + receipts):

- Screenshot: `POST /session/transfers/{tid}/proof` (multipart, up to 15 MB
  in) by the payer or a manager, on a payment marked sent and not yet
  confirmed; replacing is the same call. `intel_files.reencode` (sniff, pixel
  cap, WebP, metadata stripped) feeds the Intelligence file store via
  `_store_image` (dedup, image quota, 1 GB disk floor), and the id lands in
  `op_transfers.proof_file_id`. A `GET` on the same path serves it to the
  session's crew, its managers and admins only (`proof_url` is null for
  anyone else), never through `/api/intel/files`. The intel sweep keeps any
  file a payment uses. The rate bucket is `proof`.
- `level` on each payment view is `confirmed` (received), `attested` (sent
  with a screenshot, "paid · screenshot") or null. Confirmed outranks
  attested, and a confirmed payment's screenshot is frozen.
- Close session (`/session/close`, settle → closed) stops sales, voids and
  timeline edits; payments can still be marked and screenshots attached.
  Reopen (`/session/reopen`, reason required) goes back to settle and posts
  the same "record reopened" note as Ops. Both log as `phase`.
- The receipt (`_session_receipt_embed`) posts on close to the `ops`
  category (else `events`): runs (sold, part sold, no take), sold, expenses
  and split, then each person's earnings with received ✓, paid · screenshot,
  sent but unconfirmed, still to send, or sends, and how many payments are
  still open. No pings. Closing again after a reopen posts "Receipt
  updated". It's a plain embed, not a customizable template, like the
  reopen note.
- Confirm nudge: setting `ops_confirm_nudge` (Settings → Apps, under Ops
  payout defaults; off by default). `_session_confirm_nudges` runs on the
  minute sweep: a session payment sent 24 h or more ago, unconfirmed and
  undisputed, pings its recipient once (`nudged_at` claim; `_mentions`
  honors the ping opt-out). Sessions only; Ops payments aren't nudged.

Edges only (2026-12-05, user's call, session 18 on dev): the 30 s floor
went. Anyone present on a run gets a share however short (a run logged
after the fact has everyone tapped on seconds apart). `nav_core.run_crew`
drops only edge slivers, and a person whose only time is slivers isn't
listed on that run: a stretch carried over and ended within `RUN_EDGE_S`
(30 s) of the run's start, or begun within 30 s of an ENDED run's end (and
more than 30 s after its start) that carries on past it. The loot form's
item field uses the shared catalog picker; a typed name matching a list
item (any case) snaps to it, anything else saves as typed with a hint.

Typed payouts (2026-12-05, user's call: "the owner should also be able to
just modify the values", the timeline stays the precise way):

- `PUT /session/pay/{roster_id}` {amount|null, reason?}, leader/deputy/admin,
  not closed. Stored in `op_roster.pay_fixed` (+ `share_reason`), logged
  `pay_set`. `nav_core.session_split(fixed=)`: a typed person's share is the
  amount; the rest of the split goes to everyone else in proportion to
  their normal share. Refused (409) if the typed amounts exceed the split,
  or if everyone is typed and it doesn't add up. If a later void makes them
  not fit, they're ignored (`fixed_ignored`) rather than leaving a split
  that doesn't add up. Per whole session, not per run.

Shares and splits after the first real test (2026-12-05, user's call):

- Anyone present on a run gets a share. The floor is `RUN_SHARE_S` = 30 s
  (or all of a shorter run), which only ignores an edge overlap: someone
  still checked on a few seconds after Run done while the leader taps them
  off. Checking in late no longer costs a share; the leader fixes time on
  the timeline. `RUN_MIN_S` (2 min) is now only the late / left-early label
  threshold and the End session "mis-tap run" length. This replaces the
  2-minute share floor in §4.4.
- A sale or expense splits across its runs by run length by default (split
  `length`; covers = each run's seconds). Mixed-unit loot falls back to
  length too. Even and typed are still offered; the API default stays even.
  Found on dev: session 9's 82-second test run took half of a 10,000 sale.

Follow-ups after trying the revision (2026-12-05):

- A run shorter than 2 minutes lowers the share floor to its own length, so
  whoever was on for all of it gets a share (`nav_core.run_crew`). Before,
  a quick run had no shares, so Record a sale stayed disabled with a hint
  that wrongly said "Tap Run done first"; the hint now says what's missing.
  End session drops a trailing run only when it's under 2 minutes with no
  loot (it used to be "nobody has a share").
- Delete a run (`DELETE /session/runs/{id}`, user's call): its time merges
  into the run before it, as if that Run done was never tapped; run #1
  merges into #2. Refused for the only run, a run with live sales or loot,
  and a closed session. Shares re-derive, runs renumber (numbers are
  positions), log kind `run_delete` with an optional reason. Voided sales
  that named the deleted run drop it from their run list.

Revision §4.9 (built 2026-12-05):

- Loot log: `POST /session/loot` (no `run_id` = the run that's going),
  `PUT|DELETE /session/loot/{id}` (also moves a line to another run). The
  db helpers are `*_op_haul`, and the log kinds are `haul_add|haul_edit|haul_delete`,
  because Ops' loot rolls already own `*_op_loot` and `loot_add`.
- A line has no `sale_id`. A sale lists the lines it sells in
  `op_ledger.loot`, and a line is sold while a live sale that says it sells
  everything (`closes`) lists it (`_session_sold_loot`). Voiding the sale
  frees the lines with nothing to undo. A sold line can't be edited, moved,
  deleted or sold again (409).
- `SessionSaleIn` takes `loot` (line ids; their runs are covered too, and
  `runs` may then be empty) and `split` even|carried. Carried uses
  `nav_core.loot_carried_weights` ({run: total qty}, or None when units
  differ, which falls back to even) as the `covers` weights. Typed `parts`
  still win. The view's sale `parts` are now aUEC per run whatever the
  weights were, and each sale carries its `loot` labels.
- Run state with loot: sold once every line is sold, or a closing sale that
  names no loot; part sold while any sale covers it or a line is sold. A
  run with no lines works as before. No take is refused on a run with loot
  (409), and loot can't go on a No take run.
- Each run view carries `loot` (with `holder_name`, `sold`, `can_edit`).
  Crew see it read-only.
- Guests: `SessionTapIn.guest_name` puts a guest on (an `op_roster` row with
  `guest_name`; the same name in any case is the same guest). `crew[].guest`,
  `people[].guest`, payments `from_guest`/`to_guest` and `received_by_name`
  (set when someone other than the recipient marked it received; Ops
  payments get it too). The receipt prints "(guest)" and "marked received".
  The nudge already skipped anyone without a Discord id.
- Timeline: the axis is at least `TL_MIN_SPAN_S` (1 h) from the start, with
  15-minute ticks under 2 h and a "now" line while live.

## 7. Settled calls this design inherits (don't undo)

- Received counts; Sent alone never closes a payment.
- Only a marked payment is stored; the rest re-plans from what's still owed.
- Rules are amendable with a logged reason, never hard-locked.
- Contracts are a checklist, never pot money.
- Player-to-player aUEC transfers have no fee.

## 8. Build slices (re-cut 2026-11-25 after the org's answers)

1. Built 2026-12-05: session + crew board. The **Start an op** box with its
   One mission / Repeat runs choice (§4.1.1), sessions, members, stints, tap
   on/off with undo, "Earlier…" back-dating, bounce merge, Run done, No take,
   `run_crew` equal shares and tests.
2. Built 2026-12-05: sales + the session payment list. Sales and expenses
   across runs (even division, optional uneven), sold and part sold state,
   the one live payment list (owed minus paid), paying during the session,
   the leader's own share settled automatically, and the per-person rollup.
3. Built 2026-12-05: timeline + loose ends. Timeline with stint editing,
   forgotten check-outs, idle auto-close, "still on?" markers. Self check-in
   waits on R6.
4. Built 2026-12-05: proof + receipts. Screenshot on a payment, Attested and
   Confirmed labels, Discord receipt on close, optional confirm nudge.
5. Cash-out for unsold runs, only if R4 says they pay people for runs that
   haven't sold yet.
6. Built 2026-12-05: the revision in §4.9. Loot log + selling from it
   (§4.9.1), guests (§4.9.2), the timeline scale (§4.9.3) and the page
   order (§4.9.4).

Dropped: the org cut slice (no cut, Q3). Guest support was dropped after Q8
and came back in §4.9.2.

## 9. Open questions (sent to the org 2026-11-14, answered 2026-11-25)

The org answered nine combined questions, mapped onto the table below. A
blank answer means they didn't cover it, and the default is what gets built.

| # | Question | Why it matters | Default if unanswered | Org answer |
|---|---|---|---|---|
| Q1 | What is a "gold farming run"? Mining, refining, selling, with one total divided? Does each person sell their own and report what they made? | Decides whether income is one row held by the leader or many rows held by each crew member | One total, held by the leader | Not mining. They loot NPC ships' cargo holds and sell the cargo later. Must stay generic for other missions. → §4.3 sales across runs; any crew member can hold a sale |
| Q2 | For PvE runs like bunkers, is loot divided on the spot or sold later? | Whether run mode needs loot rolls (Ops has them) | No loot rolls; sold loot = income | Sold later. → a sale like any other, no loot rolls |
| Q3 | Does leadership take a cut (e.g. 10% for the org)? Percentage or flat? Who holds it? | §4.6 | No cut | No cut; leadership is just another player getting a share. → §4.6, cut slice dropped |
| Q4 | How is the split worked out when people come and go: by time on the run, full/half shares, or anyone who was on gets a full share? | §4.4 picks the presence rule | By time | Split equally. → one equal share per run for anyone on 2 min or more (§4.4); edge case asked again in R3 |
| Q5 | Are people paid after every run, or once at the end of the session? (See also Q15.) | §4.5, and the biggest piece of new work | Per run (existing behavior) | Both. Profit is handled after the run is done. → one live payment list per session (§4.5) |
| Q6 | Are shared contracts counted as profit? | The game pays them already; counting them again double-pays | Never in the pot (shown beside it) | No. Matches the default |
| Q7 | What counts as proof for you: recipient confirmation, a screenshot, a Discord receipt? | §4.7 scope | All three, nudge off | Not answered (asked again in R5) |
| Q8 | Is it only org members, or do non-org mates join too? | Guests can't confirm, so proof for them is weaker | Guests allowed, labeled | Org members only for now. → no guests in slices 1 to 4; we add them back in §4.9.2 (2026-12-05) |
| Q9 | Should amounts be light and per-run only, not tied to any inventory? | Confirms §4.8 | Yes, per run only | Yes, light and ephemeral. → the §4.9.1 loot log stays off the Resource Manager |
| Q10 | Do you want it to show as its own tile, or is a "Runs" tab inside Ops fine? | Naming and entry point only, no engine change | "Runs" tab in Ops | Settled by us 2026-12-05: no tile and no tab. The Ops **Start an op** box asks One mission or Repeat runs (§4.1.1) |
| Q11 | Have you used Ops (`#/ops`) already? What felt wrong about it? | Tells us what to strip from run mode | none | Not answered (R7) |
| Q12 | Should members be able to check themselves in and out from their own screen, or only the leader? | §4.2 self check-in | On for members; leader can correct | Not answered (R6) |
| Q13 | Does a run have a clear end (mission turned in, ore sold), or is it one long grind with periodic sales? | Whether "Run done" is a natural tap | Leader taps Run done | Partly: profit is handled after the run, cargo sold later. → Run done stays; sales are separate (§4.3) |
| Q14 | Roughly how long is a run, and how often does someone leave mid-run? | Whether a share rule beyond equal is needed | none | Not answered (R3) |
| Q15 | Do you pay out at the end, during, or both? If someone plays an hour and leaves, are they paid on the spot? Does that cover runs not sold yet? | §4.5 Pay now and cash-out | At the end; Pay now covers sold runs only | Both. Whether an on-the-spot payment covers unsold runs is not answered (R4) |

### 9.1 Round 2 (short, to send back)

Written for the run leader, in plain words:

| # | Question | What it decides | Default until answered |
|---|---|---|---|
| R1 | When you sell, is it usually cargo from several runs at once? If so, is it fair to split that sale evenly across those runs? | §4.3 even division across runs (the §4.9.1 loot log may make this moot) | Even, with a manual override |
| R2 | Who usually sells the cargo: the leader, or whoever has it in their ship? | Who holds a sale, and so who sends the payments | Leader by default, anyone can be picked |
| R3 | If someone joins or leaves partway through a run, do they still get a full equal share of that run? | §4.4: whether equal ever needs a "partial" | Yes, full share |
| R4 | If someone leaves before their runs are sold, do you pay them an estimate right then, or pay them later once it sells? | §4.5 cash-out (slice 5) | Pay later |
| R5 | What would you accept as proof someone was paid: they tap "received" in the app, a screenshot of the transfer, a post in Discord? Any or all? | §4.7 | All three |
| R6 | Should members be able to check themselves on and off a run, or only the leader? | §4.2 self check-in | Members can, leader can fix |
| R7 | Have you tried Ops (`#/ops`)? What felt heavy about it? | What to strip from the Repeat runs screen (the entry point is settled, §4.1.1) | none |
