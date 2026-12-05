# Ops

> Run a mission and keep an honest record — check people in, add guests,
> split the money, roll the loot, and log every change so nobody argues about
> who was there. **Route:** `#/ops` · `#/ops/<id>` · **Launcher group:** Rally the Org

<div align="center">
  <img src="../../images/readme_images/ops_live_screenshot.webp" alt="A live op page: the Setup, Live, Settle, Closed progress track with Live current, Took part / You / Pot so far tiles, End mission and Roll for loot buttons, and the ROSTER with Present, Late, Left early, Excused and Absent on each row, a walk-in tag and a guest who left early" width="820">
</div>

## What it is

The [Event Planner](event-planner.md) gets people to sign up. What actually
happens on the night is a different question: who turned up, who came late or
left early, who brought a friend from outside the org, how much the op made,
who's holding it, who gets the rare drop. That usually lives in someone's head
and a Discord argument the next day.

Ops is the running instance of a mission and its permanent record. It moves
through four phases — **Setup → Live → Settle → Closed** — and each phase
shows only the tools for that job. The organizer (and any deputies) mark
attendance as people arrive; anyone on the roster logs the money they're
holding or spent; the app works out each person's cut and the fewest payments
that settle everyone; and loot is rolled on the spot in a way anyone can check
afterwards. Every change, by whom and when, goes in an append-only **LOG**
that can't be edited.

An op is either **event-linked** — started with **Run mission** on an event,
so the signups, contracts and payout rules are already there — or a
**quick op** for a spur-of-the-moment run with no event behind it. For the
same mission repeated all day with a crew that comes and goes, start
**Repeat runs** instead (see below). There's also a standalone **Loot roll**
for a rare drop when no op is running.

## How to use it

### Start an op

1. **From an event**: on the event page, the organizer or an admin clicks
   `Run mission`. The op opens with everyone who signed up (going,
   waitlisted, maybe) and the organizer on its roster, tagged with how they
   signed up, plus the event's contracts and payout rules.
2. **Quick op**: open **Ops** from the launcher (`#/ops`). Under
   **Start an op**, type a name (e.g. `Tuesday salvage`), leave
   **One mission** picked, optionally pick a template (its name, contracts
   and payout rules come with it), and click `Start`.
3. The Ops home starts with **Start an op** (Enter starts it; it needs a
   name). Under it, **Waiting on you** lists each payment you have to send
   or confirm, with the amount, the person and the button right there
   (**Confirmed sent** / **Mark sent** / **Confirm received**). Then
   **Running now**, with **Yours** (you run it or you're on it, tagged)
   above **Others in the org**, **Settling up**, and **RECORDS** (`All` or
   `Mine`), one line per op, the newest 10 and **Show more**. Quick ops
   also appear on the Event Planner's board and calendar.

### Repeat runs

For one mission farmed several times a day while people drop in and out.
Under **Start an op**, pick **Repeat runs**, name it (e.g. `Pyro cargo raid`)
and click `Start`. You're on, and run 1 is going.

- The page is four panels, top to bottom: **Run N** (the live run, cyan
  edge), **Earlier runs**, **Money** and **Record** (Timeline, Log). While
  a run is going, Money is one line (the sum: sold − expenses = to split)
  with **Record a sale**, and the rest folds under **Show…**. After **End
  session** Money moves to the top with **Payments** first.
- Crew who aren't running it get a **You earned / Still to get** readout
  under the title, the sum behind it ("230,000 your share + 30,000
  expenses paid back = 260,000 to get"), and their own payment with
  **Confirm received** right there.
- **Run N** holds everything you do during a run: **Run done** at the top
  right (on a phone it's pinned to the bottom of the screen with the run
  clock), then who's **On the run** (each chip times this run), who's
  **Off · seen today**, **Add someone**, and **Loot this run** with
  **Log loot**. Tapped Run done by mistake? **Delete run N** under it
  merges the run back. **End session** is at the foot of the panel.
  Times read "33 s", "42 min" or "1 h 05".
- **Tap a name** to check someone off (✕ on the chip) or back on (+).
  **Add someone** finds an org
  member and puts them on. Someone who isn't in the app goes on with
  **Add *Name* as a guest**: their chip has a dashed outline and a
  **guest** tag, and they're tagged everywhere their name shows. Each tap shows a toast for a few seconds:
  **Undo** reverses it, **Earlier…** moves it back 5, 15, 30 or 60 minutes
  (or to an exact time) when you tapped late. Back on within 2 minutes of
  going off counts as one stretch, so a disconnect costs nothing.
- **Log loot** as you pick it up: how much (SCU or pieces), what it is (type
  and pick from the org's item list, the same one inventory and goals use;
  a name that isn't on it still saves as typed) and
  whose ship it's in, with an optional note. There's no price; that comes
  with the sale. The form remembers the last item and ship, so logging more
  of the same is one number, and **Same again** on the newest line repeats
  it in one tap. Enter saves. Lines can be fixed (✎), moved to another run
  or deleted (✕) until they're sold. Crew see the log but can't change it.
- **Run done** ends the run and starts the next one with whoever is on.
- **Earlier runs** is a card per run, newest first. The number is colored by
  state and the tag says it (sold, part sold, unsold, no take); runs with
  something left to sell open by themselves. Each shows who was on and its loot. An earlier
  run has its own **Log loot on #N**. Everyone on a run gets one equal
  share of it, however short their time, so a run logged after the fact
  pays everyone you tapped on. Only a Run done edge doesn't count: someone
  carried over and checked off within 30 s of the new run's start, or
  tapped on in the last 30 s before Run done, isn't on that run at all.
  Fix anyone's time on the **Timeline**. "Joined late" and "left early" are labels only.
  A run that earned nothing (a wipe) gets **No take**. A run that shouldn't
  be one (a mis-tapped Run done) can be deleted with **Delete run…**: its
  time goes to the run before it (run #1's to #2), shares are worked out
  again and the runs renumber. It's logged, and it's only offered while
  the run has no sales or loot on it.
- **Who gets what**: tap **✎** next to someone's amount to type what they
  get for the whole session (0 takes them off). Everyone else shares the
  rest, and the payments update. A typed amount is marked **set**; **Back
  to split** undoes it. **Pay someone not listed…** pays a crew member the
  timeline missed. If a voided sale means the typed amounts no longer fit,
  everyone goes back to the normal split and the page says so.
- **Record a sale** when cargo sells: the amount, who holds the money, and
  what sold. With loot logged, tick the lines that sold (each ticks its
  run); runs with no loot are ticked as a whole. **Split** is by what each
  run carried when the ticked lines share a unit (36 SCU from #2 and 14 SCU
  from #4 split 36:14), otherwise by run length (a 10-minute run gets a
  quarter of what a 40-minute one does); evenly or typed per run are one
  choice away. Split only appears once two runs are ticked, and shows each run's
  aUEC as you type the amount. Fully sold runs are folded under
  **Sold runs**. Leave **This sells everything ticked** on to mark those lines sold,
  or untick it for a part sale. A run is sold once all its loot is. Voiding
  the sale frees the lines again. **Record an expense** works the same
  way: it comes off before the split once its runs sell, and whoever paid it
  gets it back.
- **Who gets what** shows each person's earnings across the session and what
  they still send or get. **Payments** is one list for the whole session:
  pay anyone in-game at any point, then tap **Confirmed sent**. That
  settles the payment and records who tapped it and when (**✓ sent ·
  Kestrel 2:14 PM**). Tapped it by mistake? **Undo** puts it back to send,
  until the recipient confirms or a screenshot is added. Later sales only
  add what's new. A mistake is voided (✕), never erased.
- **Proof is optional:** **Add screenshot (optional)** attaches a
  screenshot of the in-game transfer, which only the session's crew and
  admins can open. The recipient doesn't have to do anything; if the money
  didn't arrive they tap **Didn't arrive…** to say how much did, which
  reopens the payment. Guests are paid the same way.
- **Close session** once it has ended makes the record final and posts a
  receipt to the Ops Discord channel: each person's earnings and how much
  is sent or still owed. Payments can still be marked
  after closing; **Reopen…** (with a reason) fixes a sale or the timeline.
- Admins can turn on **Remind recipients to confirm** (Settings → Apps):
  a day after a payment is marked sent and still unconfirmed, its
  recipient gets one ping asking if it arrived.
- **Delete session…** at the foot of **Record** removes the session and
  everything on it (runs, loot, sales, payments). Whoever runs it can do it
  at any point until it's closed; an admin can delete any session, closed
  ones too, to keep the list tidy. One confirm, which lists what goes. It can't be undone, and a receipt already
  posted to Discord stays there.
- **Timeline** shows everyone's stretches against the runs. Tap a stretch
  to fix its times or delete it, or **+** to add one somebody forgot to
  tap. It works after the session ends too, and every change is logged.
  A chip on for 4 hours with no tap says **still on?**, a hint to check.
- **End session** checks everyone out and ends the current run. Its runs stay
  on the page to be sold and paid out. A session left with no activity for
  12 hours ends itself, at its last activity.

### Setup — build the roster

- Open **Add to the roster**: search an **Org member** (type 2+ letters), or
  add a **Guest (not in the org / not on Discord)** with an optional RSI
  handle, then `Add guest`. Guests share money and loot like anyone else but
  don't get stats until they join the org. Members who hide from the
  directory won't show in the search; they can add themselves.
- **Walk-ins**: anyone not on the roster sees `I'm here — add me`. It puts
  you on the roster; the organizer still marks your attendance.
- **Deputies** (organizer or admin): add co-leads who can run the op with you
  — mark attendance, add people, change phase.
- Set the **Payout rules** (`Change`) and add **CONTRACTS** now if you
  didn't on the event.
- When ready, `Start mission`. Nothing counts as attendance before this.
  A setup op that never started can be thrown away with `Discard`.

### Live — mark attendance and log as you go


1. Mark each person `Present`, `Late`, `Left early`, `Excused` or `Absent`.
   `Late` and `Left early` stamp the time. When the rest are all one way,
   use `Mark the N unmarked Present` (`…or Absent`) — it never touches marks
   already made.
2. **CONTRACTS**: everyone on the roster ticks `I have it` for each contract;
   the row shows `N/M have it`, and hovering it names who still needs it.
   Contracts are paid by the game in equal cuts to everyone who has them, so
   they sit beside the pot as a checklist, never in the split.
3. **Ledger** (in **PAYOUT**): log money as it happens — `Income` (loot or
   resources sold), `Bonus` (achievement bonus cash) or `Expense` (with a
   category), the amount, who holds or paid it, and a note, then `Log it`.
   Anyone on the roster can log their own; the organizer can log for anyone.
   A mistake is voided with `✕` and stays on the record, struck through.
4. Readouts at the top show how many are unmarked (or took part), your own
   status, and the **Pot so far**.
5. `End mission` when the op is over.

### Loot

<div align="center">
  <img src="../../images/readme_images/ops_loot_screenshot.webp" alt="The LOOT panel in Random mode: the seed fingerprint with Verify all rolls, the add-item row, and two rolled items each with its trophy winner, roll number, Void &amp; re-roll button, and a table of who answered Need, Want or Pass and the odds each had" width="820">
</div>

1. A manager adds an item (`Add item`) — name, quantity, who found it, and
   `roll each separately` for a stack. Mid-mission, `🎲 Roll for loot` in the
   header jumps straight to it.
2. Everyone eligible taps `Need`, `Want` or `Pass` on their own row (a
   manager can set it on someone's behalf, and the row says so). Every answer
   is visible to everyone. No answer counts as Want; people not yet marked
   can't roll until they are.
3. The manager clicks `Roll`. The confirm shows everyone's answer and odds,
   and answers lock. The winner shows with a 🏆 and the roll number.
4. How the winner is picked is part of the payout rules (**Loot rolls**):
   - **Random** — everyone who didn't pass has the same chance.
   - **Weighted** — Need counts for more than Want (`Need weighs` ×1 to ×2),
     and so does recent attendance, capped at ×2 so a newcomer always has a
     real chance.
   - **Round robin** — items go in turn order to the next person who didn't
     pass. Passing keeps your place; the winner goes to the back. Name the
     **Rotation** (e.g. "Friday bunkers") to carry the turn order to the next
     op.
   - **Who can roll** picks which attendance statuses are eligible.
5. **Verifiable rolls**: each random or weighted roll is drawn from a secret
   seed whose fingerprint is shown before the roll and revealed right after.
   Anyone can click `Verify all N rolls` and their browser recomputes every
   roll from the revealed seeds. A roll that has to be redone (say, lost to a
   server crash) uses `Void & re-roll…` with a reason: the old roll stays
   struck through on the record.

### Settle — the split and the payments

<div align="center">
  <img src="../../images/readme_images/ops_payout_screenshot.webp" alt="A closed op record: the progress track ending at Closed, You get / Your cut / Pot / Payments open tiles, the open-payment notice and Reopen, then PAYOUT with the rules, the ledger, the Split table, and a payment disputed with only part of it arrived, offering Rest arrived and Still short…" width="820">
</div>

1. Finish marking anyone unmarked — an unmarked person gets no share. Edits
   in this phase need a reason, which goes in the log.
2. **Split**: the pot (income, minus expenses if they're paid back first),
   each person's share by attendance, their cut, what they're holding and
   what they've paid out, and whether they send or get. A loss is shared the
   same way a profit would be. A manager can override one person's share
   (Full / Half / None) from their roster row, with a reason shown to all.
3. **Payments**: the fewest payments that settle everyone. Copy an amount
   with `⧉`, send it in-game, then `Mark sent`. Only the **recipient** can
   `Confirm received`. If it didn't all arrive, they click `Dispute…` and
   enter how much did — the row then shows what's still owed, and once the
   rest arrives the recipient clicks `Rest arrived` (or `Still short…`).
   A payment someone has marked stays put; the rest re-plan if the ledger or
   shares change.
4. `Close the record` once everyone is marked. Open payments stay open and
   can still be settled after closing. `Resume mission` (with a reason)
   takes the op back to Live if you went back in.

### Payout rules and amendments

The rules come from the event (or template), or your org's defaults set by an
admin in Settings › Apps (**OPS PAYOUT DEFAULTS**). Chips beside **Rules**
show how this op differs from the org default. They can be changed freely in
Setup; after the mission starts, a change is an **amendment** — it needs a
reason, bumps the rules version, and everyone sees a "Rules amended mid-op"
banner.

### Closed — the record

- The closed op is the record: attendance, the split and the loot. Closing an
  event-linked op marks its event completed.
- If an admin has set up a Discord channel for Ops (or, failing that,
  Events), closing posts a summary there: who attended by status, the pot and
  a full share, open payments, and loot winners. It pings nobody. Reopening
  posts a note, and closing again posts as an update.
- `Reopen` (with a reason) brings a closed record back to Settle. Every
  reopen is in the log.

### Loot roll (no op needed)

On the Ops home, **LOOT ROLL** is one line until you tap **Roll for it**. It
rolls for a single drop: say what dropped,
add who's in (org members and guests), pick the mode, and `Start roll`. Share
the page with `Copy link` so everyone picks Need, Want or Pass on their own
screen. It uses the same rules and Verify as an op's loot. `Done` closes it
(it can be reopened with a reason); open and recent rolls are listed under
the tool.

### Your ops and the org's

- **Settings › My ops** (only you see it): how many closed ops you attended,
  how many you ran, how often you showed up when you'd signed up Going, any
  payments waiting on you, and a list of your closed ops.
- **Org Intel › Leaderboards › Attendance**: ops attended, counted from closed
  records. It's a count only — no public surface shows a no-show rate.
- **Admins** see each member's op figures (attended, run, showed up when
  signed up) in Org Intel's member directory, and
  **OPS GUESTS → MEMBERS** in Settings › Members links someone who ran ops as
  a guest to their member account once they join. It suggests matches by
  name or RSI handle, but nothing is linked until you click; their share,
  payments and loot move with them and each op logs the link.

## Features

| Area | What you get |
|---|---|
| Two ways in | Event-linked ops (signups, contracts and rules carried over) or a quick op with an optional template. |
| Phases | Setup → Live → Settle → Closed, each showing only its tools; Resume and Reopen need a reason. |
| Attendance | Present / Late / Left early / Excused / Absent, arrival and leave times, bulk-mark the rest, walk-in self-add, guests with RSI handles, deputies. |
| Money | Ledger of income, bonuses and expenses; shares by attendance; per-person overrides with reasons; a split that adds up exactly; the fewest payments, confirmed by the recipient, with disputes that record how much arrived. |
| Contracts | A per-op checklist of who has each contract shared, with advertised and actual amounts, kept apart from the split. |
| Loot | Need / Want / Pass in the open; Random, Weighted or Round robin with named rotations; verifiable seeded rolls; void-and-re-roll with a reason. |
| Record | An append-only log of every change, a closed record per op, and a Discord summary on close. |
| Stats | Private My ops figures, a count-only Attendance leaderboard, admin guest linking. |

## Works with the rest of the suite

Ops picks up where the [Event Planner](event-planner.md) leaves off: the event
page shows the op's phase and links to it, the board and calendar include quick
ops and mark days with a record, and closing the op completes the event.
Templates and payout defaults are shared between the two apps. Member search
uses the org's member directory, honouring its hide-me setting. Closed records
feed the Attendance leaderboard in [Org Intel](org-intel.md).

## Tips

- Agree the payout rules on the event before people sign up — once the
  mission starts, a change is a public amendment.
- Mark people as they arrive rather than at the end; `Late` and `Left early`
  only stamp the time while the mission is live.
- If someone was expected but didn't come, mark them `Absent` rather than
  removing them — that's the honest record.
- Log money in the wallet it's actually in. The payments list then tells
  each holder exactly who to send what.
- Recipients: confirm a payment as soon as it lands, so the payer's row
  clears and the record can read as settled.

---
<sub>Part of the <a href="./README.md">SC Org Navigator app suite</a>. Design/reference spec: <a href="../event-operations.md">docs/event-operations.md</a>.</sub>
