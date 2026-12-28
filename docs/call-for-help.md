# Call for help (#52)

**Status:** ✅ all three slices built 2026-12-27; not yet tried in game. The idea, and building it before
the overlay, are agreed. The four open questions were settled the same day (see
[Settled](#settled-2026-12-27)). Anything still marked **(proposed)** is a
default open to change.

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

1. **Call.** Pick a type, add details in your own words, send. Place and system
   are filled in from the last fix, with its age shown, and can be edited. With
   no fix, the caller types a place or picks a POI. The shard comes from the
   watcher and is never typed.
2. **Respond.** One tap on **On my way**. No approval step: everyone here is an
   org member. The list of responders is visible to all, so eight people don't
   answer one call. Tapping again withdraws.
3. **Navigate.** Responding offers **Set as destination**. It never replaces an
   existing destination without asking.
4. **Close.** The caller marks it **Resolved** or **Cancelled**; an admin can
   close any call. Otherwise it expires.

**Types:** medical · combat · fuel · stranded · other. The type tells a
responder what to bring: fuel needs a refuelling ship, stranded only a spare
seat. Mining help belongs in Group Finder.

**Details.** A free-text box, for what a type can't say: "watch out for the
anti-air turrets on the way to me". It is optional, but always visible in the
composer, with an example as its placeholder. It goes to Discord and the
landing page word for word, so a responder reads it before setting off.

- Up to 500 characters, line breaks kept (proposed).
- The caller can edit it while the call is open, and the Discord post is edited
  to match (proposed). An edit never pings.
- It is text from a member going to a channel: it can't ping anyone
  (`allowed_mentions` stays locked to the help role), and `esc()` covers it on
  the site.
- The whole org can read it, so if a caller types coordinates there, everyone
  sees them. The composer says who sees it.

**Lifetime:** 30 minutes, because a rescue takes time to mount. At 25 the caller
is asked "Still need help?", and yes restarts the clock.

- **On my way** also restarts it (proposed). The caller is in game and will
  often miss the question, and an expiry would clear the destination of someone
  already flying. Each member restarts it once per call, so tapping on and off
  can't hold a call open.
- Only the caller can extend by hand, and every call ends 2 hours after it was
  sent (proposed), so a forgotten one can't stay up.

**One open call per member.** Sending another replaces the first and tells its
responders.

## Who sees the position

| | Whole org | Responders |
|---|---|---|
| Type, details, place name, system, shard, fix age | ✅ | ✅ |
| Exact coordinates | ❌ | ✅ |

The composer says this in one line above the Send button, and that new fixes
update the position until the call closes. Sending is the consent.

**What this does and doesn't protect.** Navigator position sharing is on by
default, and it already gives every member the exact latitude and longitude of
anyone on a planet or moon (`_public_presence`). For those members the rule
hides nothing new. It matters **in space**, where sharing shows nothing, and
for members who **turned sharing off**. A call never changes the sharing
setting.

**While the call is open, a new real fix updates its position**, so responders
follow a caller who moves. Heartbeats don't: they resend old coordinates and
must not make the fix look fresh. Closing the call removes the position at once,
for responders too.

**Except when the caller has clearly left.** Someone who dies and takes a fix at
the hospital would drag their responders there. If the new fix is in a different
system, on a different body, on a different shard or more than 100 km away, the
call keeps its old position and asks the caller: "Move your call here?"

## Getting noticed

People in game aren't looking at the site, so the board alone would fail.

- **Discord:** every call posts a message, through a new notify category `help`
  with its own channel. An admin can set one role to ping, stored as a role ID
  like the [event role pings](event-role-pings.md), so members opt in by taking
  the role in Discord. The role must be mentionable, the same limit as event pings.
- **On the site:** a banner in every app, updated over the WebSocket, with
  **On my way** on it. Dismissing it is per call, per member. A member can also
  mute the banner in their profile. Muting leaves a small count of open calls in
  the header, and never hides your own call or one you are responding to. It is
  separate from the Discord opt-out, which covers @mentions of you.
- **To the caller:** the banner shows who is coming.
- **Overlay:** an alert, once that exists.

The Discord post carries the caller, type, place name, system, shard and the
details in full, **never coordinates we hold**. It links to the call's landing
page. When the call closes the post is edited to say so, as event posts already
are.

**Pings are limited** to one per member per 10 minutes (proposed). A second call
inside that window still posts, without the ping. Extending never pings.

## Where it lives

No twelfth app tile (proposed):

- a **Call for help** button in the Out in the 'Verse apps, and in the site header on
  phones;
- the org-wide banner;
- the landing pages below.

**Landing pages.**

- **`#/help/<id>`, one call.** Where the Discord link and the banner go. Type,
  caller, details, place, system, shard, fix age, time left and who is coming,
  with **On my way** and **Set as destination** at the top. The caller sees
  **Resolved**, **Cancel**, **Still need help** and the details editor instead.
  It must work well on a phone, since that is where a Discord ping is often
  opened.
- **`#/help`, all open calls**, newest first, with the composer. The header
  count and the navigator button go here.

A link to a closed call says how it ended and links to `#/help`, never an error.
A signed-out member must come back to the call after signing in. That needs
building: `/auth/login` keeps no return address today, so the `#/help/<id>` part
of the link is lost. Save the route in `sessionStorage` before sign-in and
restore it once, accepting only our own `#/` routes.

## Build notes

**Storage.** Table `help_calls`: id, caller, kind, details, place, poi_id,
system, shard, position, fix time, responders, created, expires, closed, close
reason, Discord message id. Open calls load into the hub at startup, like the
LFG and danger boards. Closed rows keep no position, and are deleted after 30
days (proposed).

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
| `GET /api/help/{id}` | one call, open or recently closed, public form |
| `PATCH /api/help/{id}` | edit the details (caller only) |
| `POST /api/help/{id}/move` | move the call to my latest fix (caller only) |
| `POST /api/help/{id}/respond` | On my way, or not any more: `{"on": true}` or `false`, so a double tap can't undo itself |
| `POST /api/help/{id}/navigate` | make it my destination (responders only) |
| `POST /api/help/{id}/extend` | still need help (caller only) |
| `POST /api/help/{id}/close` | resolved or cancelled (caller or admin) |

Add a `help` rate-limit bucket. Off-boarding a member closes their call and
drops them as a responder.

**Tests that matter most:** the public frame and the Discord post never contain
the stored coordinates; details can't ping anyone; a fix on another body, system
or shard doesn't move the call until the caller says so; toggling **On my way**
restarts the clock once, and never past 2 hours; a non-responder can't navigate;
withdrawing or closing removes the position; a heartbeat doesn't refresh the
fix; a call on a rotating body stays put over time.

## Slices

1. **Board:** table, hub, routes, composer, landing pages, banner and its mute,
   expiry.
2. **Discord:** category, post with details and link, role ping, cooldown, edit
   on change and close.
3. **Navigate:** position in the body frame, responder-only target.

1 and 2 are useful together. 3 is what makes it better than a Discord message,
so it should follow straight after.

### Shard matching, as built (2026-12-27, after the first test on dev)

Members don't know their shard, so nothing asks for it. It comes from the
watcher (`Game.log`), and it decides whether a responder can help right away.

- **Fresh or unknown.** A shard counts for 5 minutes after the watcher last sent
  it (`HELP_SHARD_FRESH_S`; it re-sends every 60 seconds). Unknown is said as
  unknown, never as "different". The call goes out either way.
- **An open call follows the caller to a new shard**, and picks one up if the
  watcher starts late. If the watcher goes quiet, the call keeps the last one.
- **Everyone else** sees *Same shard as you* or *Different shard*, worked out in
  their own browser.
- **The caller** sees who else is on their shard, by name, on the form and on
  their call. The board everyone gets carries only the count.
- **Responders** are tagged same or different next to their name.
- **Members who don't share their location, or appear offline,** are never
  counted, named or tagged for others.
- **The Discord post** says "2 members on the same shard", with no names.

### Slice 3 as built (2026-12-27)

- **The rescue lies on top of the member's own destination.** `Session.help_target_id`
  is separate from `destination_id`, so a cargo stop or a picked place comes back
  when the call ends or the member clears it. Meanwhile the run never counts as
  "arrived". Choosing another destination ends the rescue guidance.
- **One way out for the position.** `SessionHub.help_target` is the only reader
  that turns `call["position"]` into a destination. It re-checks on every build
  that the call is open and the member is on their way. Closing deletes the
  position from memory and from the database.
- **Everyone else sees `has_position`**, true or false, and nothing more.
- **Over 100 km also asks** (`HELP_FOLLOW_M`), added to the settled list: dying on
  Hurston and waking up in Lorville is the same body.
- **A picked POI is the position.** A typed place has none, until the caller's
  next fix in the same system. The caller's own words for the place are kept.
- **Heartbeats can't place a call.** After a server restart the first thing we
  hear is a heartbeat, and nobody knows when that position was taken
  (`Session.fix_real`). On a turning body it would be the wrong spot.
- **The in-game overlay needs no change:** it shows the caller as the target,
  because the target comes back with every position it posts.

### Slice 2 as built (2026-12-27)

- **One post per call**, through the notify category `help` and the editable
  template `help_posted`. It carries the details, place, system, shard, how many
  members share the shard, who is on the way, when the call runs out, and a link.
- **It is edited, never repeated.** Any change to the board queues an edit
  (`hub.refresh_help_posts`). One worker per call (`_edit_help_post`) waits 3
  seconds, compares the post with what is true now, and stops when they match.
  So a burst costs one edit, and an old edit can't land on top of a newer one.
- **Closing** puts how it ended in front of the title: green for resolved, grey
  otherwise.
- **A failed edit** is retried three times. A post deleted in Discord is left
  alone. A forum channel works: the edit names the thread it is in.
- **The ping** is one role, set under Settings › Discord (`help_ping_role`). A
  ping counts against the 10 minutes only if the message went out. The times are
  kept in memory, so a restart clears them.
- **The form says what will happen**: whether the call goes to Discord, which
  role it pings, or that it won't ping this time.
- **Leaving the org or deleting your account** while your call is open takes your
  name, place, shard and details off the post. Posts of calls that had already
  closed stay as they are.

### Slice 1 as built

- **The filled-in place skips the caller's private POIs**, or a call would name
  one to the whole org.
- **The button is one header pill**, `#help-link`: "Help" in the apps you use
  while flying (the launcher's Out in the 'Verse group: Navigator, Cargo Planner,
  Trade Route Planner, Prospector) and on phones, and a count everywhere while
  calls are open. It started in the navigator only.
- **Responders are told why a call ended** by a notice in the banner. The `help`
  frame carries `ended` next to the board.
- **No type is preselected**, because a wrong one sends the wrong ship.
- **Sign-in return** covers every `#/` route, not only calls. It lives in the
  tab, so it can't follow a member whose phone finishes sign-in in another app.

## Left out

- **Ratings and trap reports.** Those guard against strangers. An admin can
  already remove a member.
- **Calls beyond the org.**
- **Calling from inside the game.** Needs the overlay app and a hotkey that
  can't be pressed by accident.
- **Automatic calls on death.** [#55](feature-backlog.md) could *offer* one;
  it must never send one by itself.

## Settled (2026-12-27)

1. **Types:** fuel and stranded are separate, so there are five.
2. **Lifetime:** 30 minutes, not 15.
3. **Moving:** a new fix updates an open call, unless the caller has changed
   system, body or shard, or is over 100 km away. Then we ask.
4. **Mute:** members can mute the site banner.
5. **Reach:** every call gets a Discord message and a landing page.
6. **Details:** the caller's free text goes to Discord with the call.
