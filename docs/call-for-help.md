# Call for help (#52)

**Status:** 📐 design 2026-12-27, not built. The idea, and building it before
the overlay, are agreed. Everything marked **(proposed)** is a default open to
change; the open questions are at the end.

## What it does

A member in trouble sends a call. The org sees it on the site and in Discord,
someone taps **On my way**, and the responder gets the caller as their
navigator destination.

It works fully without the overlay. The [overlay](overlay-app.md) later shows
the same calls as alerts.

**No game telemetry is used.** Position comes from the `/showlocation` fix the
watcher already sends, shard from `Game.log`, and the rest is typed. Keep it
that way: CIG's SDK licence (§5) bars pooling telemetry across players.

## The flow

1. **Call.** Pick a type, add an optional note, send. Place, system and shard
   are filled in from the last fix, with its age shown, and can be edited. With
   no fix, the caller types a place or picks a POI.
2. **Respond.** One tap on **On my way**. No approval step: everyone here is an
   org member. The list of responders is visible to all, so eight people don't
   answer one call. Tapping again withdraws.
3. **Navigate.** Responding offers **Set as destination**. It never replaces an
   existing destination without asking.
4. **Close.** The caller marks it **Resolved** or **Cancelled**; an admin can
   close any call. Otherwise it expires.

**Types (proposed):** medical · combat · fuel or stranded · other. Mining help
belongs in Group Finder.

**Lifetime (proposed):** 15 minutes. At 12 the caller is asked "Still need
help?", and yes restarts the clock. Only the caller can extend, so a forgotten
call can't stay up.

**One open call per member.** Sending another replaces the first and tells its
responders.

## Who sees the position

| | Whole org | Responders |
|---|---|---|
| Type, note, place name, system, shard, fix age | ✅ | ✅ |
| Exact coordinates | ❌ | ✅ |

The composer says this in one line above the Send button. Sending is the
consent.

**What this does and doesn't protect.** Navigator position sharing is on by
default, and it already gives every member the exact latitude and longitude of
anyone on a planet or moon (`_public_presence`). For those members the rule
hides nothing new. It matters **in space**, where sharing shows nothing, and
for members who **turned sharing off**. A call never changes the sharing
setting.

**While the call is open, a new real fix updates its position (proposed)**, so
responders follow a caller who moves. Heartbeats don't: they resend old
coordinates and must not make the fix look fresh. Closing the call removes the
position at once, for responders too.

## Getting noticed

People in game aren't looking at the site, so the board alone would fail.

- **Discord:** a new notify category `help`, with its own channel. An admin can
  set one role to ping, stored as a role ID like the
  [event role pings](event-role-pings.md), so members opt in by taking the role
  in Discord. The role must be mentionable, the same limit as event pings.
- **On the site:** a banner in every app, updated over the WebSocket, with
  **On my way** on it. Dismissing it is per call, per member.
- **To the caller:** the banner shows who is coming.
- **Overlay:** an alert, once that exists.

The Discord post carries type, place name, system, shard and note, **never
coordinates**. It links to the call. When the call closes the post is edited to
say so, as event posts already are.

**Pings are limited** to one per member per 10 minutes (proposed). A second call
inside that window still posts, without the ping. Extending never pings.

## Where it lives

No twelfth app tile (proposed):

- a **Call for help** button in the navigator, and in the site header on
  phones;
- the org-wide banner;
- `#/help/<id>` for one call, which is where the Discord link lands.

## Build notes

**Storage.** Table `help_calls`: id, caller, kind, note, place, poi_id, system,
shard, position, fix time, responders, created, extended, closed, close reason.
Open calls load into the hub at startup, like the LFG and danger boards. Closed
rows keep no position, and are deleted after 30 days (proposed).

**The position must be stored in the body's frame**, not as raw system
coordinates: planets rotate, so a system-frame point drifts off the caller
within seconds. Use the same path as captures, passing `Session.system` as the
hint for deep space, and the fix's own time (`sess.t`), not now.

**Broadcasts must not leak coordinates.** `send_to_all_clients` sends one frame
to everyone, so the public form of a call has no position field at all.
Responders get it from their own session frame.

**The destination is not a POI.** `POST /api/destination` takes a `poi_id`
today. Adding the caller to `nav.pois` would leak them into nearby lists,
search and the planners. Instead the session holds a call id, and
`compute_state` accepts a ready-made target. Closing the call clears it and
tells the responder why.

**Routes**, all session-only; the watcher token gains nothing:

| Route | Does |
|---|---|
| `GET /api/help` | open calls, public form |
| `POST /api/help` | send a call |
| `POST /api/help/{id}/respond` | toggle On my way |
| `POST /api/help/{id}/navigate` | make it my destination (responders only) |
| `POST /api/help/{id}/extend` | still need help (caller only) |
| `POST /api/help/{id}/close` | resolved or cancelled (caller or admin) |

Add a `help` rate-limit bucket. Off-boarding a member closes their call and
drops them as a responder.

**Tests that matter most:** the public frame and the Discord post never contain
coordinates; a non-responder can't navigate; withdrawing or closing removes the
position; a heartbeat doesn't refresh the fix; a call on a rotating body stays
put over time.

## Slices

1. **Board:** table, hub, routes, composer, banner, expiry.
2. **Discord:** category, role ping, cooldown, edit on close.
3. **Navigate:** position in the body frame, responder-only target.

1 and 2 are useful together. 3 is what makes it better than a Discord message,
so it should follow straight after.

## Left out

- **Ratings and trap reports.** Those guard against strangers. An admin can
  already remove a member.
- **Calls beyond the org.**
- **Calling from inside the game.** Needs the overlay app and a hotkey that
  can't be pressed by accident.
- **Automatic calls on death.** [#55](feature-backlog.md) could *offer* one;
  it must never send one by itself.

## Open questions

1. Are those four types right?
2. Is 15 minutes right, given how long crossing a system takes?
3. Should a new fix keep updating an open call, or should the position stay
   where the call was made?
4. Should a member be able to mute the site banner entirely?
