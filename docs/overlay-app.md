# Overlay app (#53)

**Status:** O1 (the `/hud` page) built 2026-12-27, not yet tried in game or in
SC Overlay. The O2 prototype is built and **waiting for its flight tests on
Windows**; the rest is 📐 design. Agreed: the overlay is a separate
track from feature work, built in stages, with a go/no-go point after the
prototype. Everything marked **(proposed)** is open to change.

This sets a new direction for the overlay. Where it disagrees with
[watcher-hud-interaction.md](watcher-hud-interaction.md) (#40.1) or
[watcher-modular-hud.md](watcher-modular-hud.md) (#40.2), this doc wins. Their
`Game.log` findings and Windows lessons still stand.

## Why change

- **Light** is one fixed 300 px tkinter box. A third of it is a permanent
  drag hint, and its settings are in a JSON file.
- **Heavy** is the whole site in an Edge or Chrome window that we find and keep
  on top. You alt-tab to use it, and it has its own Discord sign-in with an
  8-hour session.
- You choose one in a console prompt at startup.

The limit is how the overlay is hosted, not its styling. tkinter can't give us
real transparency, smooth fading or good layout, and we don't control the
browser.

## What two other overlays taught us

Read from source on 2026-12-27; neither was run.

**SC Overlay** (SubliminalsTV) is Electron: one transparent, click-through
window across all monitors, with web widgets on it.
- Worth having: drag, resize and stack; separate fade for background and text;
  a hotkey per widget; an arrange mode.
- Their comments record crashes on **AMD** cards from GPU-composited
  transparency, so GPU acceleration is off by default.
- Several fixes come from spanning every monitor: clicks swallowed on other
  screens, and mixed display scaling.

**Spooner Systems** is a C# app using WebView2, with small native windows drawn
over the game.
- Worth having: elements that appear only when needed, never take focus, and
  are hidden from stream capture by default.
- The ordinary WebView2 control took focus from the game, and they had to
  change how it was hosted.

**Ideas only, no code.** SC Overlay is FSL-1.1-MIT (free forks allowed, terms
attached), and Spooner's licence bars presenting its code or design as your
own. Talk to SC Overlay's author before O3.

## The design

### One HUD page, two hosts

`/hud` is a small page of its own, not a view in the main app (proposed). The
main app is over 1 MB and opens every board at once; the overlay runs beside a
game that is already hard on the CPU, and should be able to reach only what it
shows.

The page draws widgets from one versioned payload and doesn't know where the
payload came from:

| Host | How data arrives |
|---|---|
| Browser: second monitor, tablet | WebSocket and `GET /api/hud`, normal sign-in |
| Overlay app | handed over by the app; **the page has no network access** |

In the app, only the main process talks to our server. That keeps the token
away from page code, and it makes the telemetry rule below enforceable.

### Widgets

| Widget | Shows | Appears when |
|---|---|---|
| Navigation | target, distance, bearing, ETA, fix age | a destination is set |
| Alerts | calls for help, danger on your route | something happens, then fades |
| Current run | next cargo or trade stop, what to load or drop | a run is active |
| Target picker | pinned and nearby places | opened by hotkey |
| Quick capture | arm a capture, see what it saved | opened by hotkey |

The first three are display only and make up O1. The two that change things
come in O3.

**Widgets show themselves when they matter** and stay out of the way otherwise,
with a per-widget override for always on or always off.

**Fix age always shows.** A stale distance that looks live is worse than
nothing.

### The window

Electron, with one transparent canvas **on the game's monitor only**
(proposed). That should avoid most of the multi-monitor trouble above. Why not
the others:
- **WebView2:** a smaller download, but the focus problem would be ours to
  solve, in a language this project doesn't use.
- **Better tkinter:** cheapest, and never reaches the look or layout we want.
- **One window per widget:** the fallback if the prototype shows a full-screen
  transparent window costs too much.

Three states:

| State | Behaviour |
|---|---|
| Flying | click-through, never takes focus |
| Interact | clickable only over a widget, while the key is held |
| Arrange | drag, resize, stack, fade; entered on purpose |

It stays out of the game itself: no injection, no memory reading and no input
sent to it. It needs borderless or windowed mode. Star Citizen reads the mouse
directly, so moving the cursor over a widget can still turn the ship; no
overlay design fixes that.

### Signing in

- **Browser:** the existing Discord session. Nothing new.
- **App:** a new **HUD token**, separate from the watcher token (proposed). It
  can read the HUD payload and, from O3, make a short named list of the
  member's own changes. Hash-only on the server, revocable in Settings, deleted
  when a member is off-boarded, and encrypted by Windows on the PC.

Don't widen the watcher token instead, as #40.2 §5 suggested. It sits in plain
text on gaming PCs, and the
[2026-08 security review](security-review-2026-08.md) narrowed it for that
reason.

### Telemetry stays on the PC

O1 to O3 use no game telemetry. O4 does, and then CIG's SDK licence applies to
the app. Read on 2026-12-27, it requires us to keep telemetry on the player's
device (§5), show it only to the player it concerns, and never let an update
trigger a gameplay action (§4).

So telemetry is read and used inside the app, and **never sent to our server,
logged, or included in a report**. The page can't leak it, having no network
access. The process that talks to the server needs a test proving no telemetry
field reaches a request. Re-read the licence before starting O4.

## Stages

Each ships on its own. The current overlays get bug fixes only, and stay until
O3 has proven itself.

### O1. The `/hud` page
Navigation, alerts and current run, in any browser. Reuses what the server
already works out. Also try it in SC Overlay's "Web Page" widget, which may let
us test in game before writing an app.

*Useful even if the rest never happens.*

**As built:**
- **The page** is `server/hud.html`, about 18 KB in one file. Its drawing code
  takes a payload and never touches the network (a test checks this); only the
  last few lines, the browser's way of getting data, do.
- **The payload** comes from `server/hud.py`, version 1. New fields keep the
  version. Renaming one, or changing what it means, raises it, and an open page
  then asks to be reloaded. Times are absolute, so ages count on by themselves.
- **Live updates** use a socket of their own, `/ws/hud`, which carries only this
  payload. A HUD doesn't put you on the who's-online list, because nobody is
  sitting there to answer.
- **Danger on your route** covers this leg and up to six stops ahead, with the
  planners' hazard sizes. A trip on one body uses the straight line, not a jump.
- **Alerts** show for a minute, then fade. They come back when something changes:
  a danger moves onto this leg or gets worse, or someone answers your own call.
  Members who muted calls for help don't see them here either.
- **Fix age** turns amber at 45 seconds and red at 2 minutes, like the watcher's
  overlay. From 2 minutes the distance is greyed out too.
- **Settings** stay in that browser: each widget when needed, always or never,
  keep the screen on, and a see-through background for overlay tools.
- The page refuses to be framed by another site, like the rest of the app. An
  overlay tool that opens it as a real page works; one that uses a frame won't.

### O2. Prototype, then decide
A throwaway Electron window showing navigation only. Fly it on at least one
NVIDIA and one AMD card, with GPU acceleration off and on.

**Go** only if all of these hold (thresholds proposed):
- a two-hour session on each card with no game or driver crash;
- average frame rate drops no more than 3%, and no new stutter;
- it never takes focus, or eats a click outside a widget;
- it survives alt-tab, a game restart, a monitor being unplugged, and mixed
  display scaling.

If only the full-screen canvas fails, retry with one window per widget. If that
fails too, stop: `/hud` stays, and so do today's overlays.

**As built** (`overlay-prototype/`; its README has the test steps). Delete the
folder once the decision is made.
- **It draws `server/hud.html` itself**, with the network section cut off when it
  is built, on a page that is refused all network access. That is the O3 split
  of page and main process, already proven.
- **Both window designs are in it**: whole monitor, and widget only. One round of
  testing can answer both.
- **Background and text fade separately**, picked from the tray menu. A dark
  outline keeps the text readable with no background. O3 makes this per widget.
- **No HUD token yet.** Testers sign in with Discord in a window of the app, so
  the server gets no new kind of credential before there is a decision. Demo data
  needs no server or account, so anyone with an AMD card can test.
- **The test log stays on the PC** and records crashes, lost focus, clicks that
  landed on it, monitor changes, its own load, and whether the GPU is really in
  use. Frame rates have to come from CapFrameX or PresentMon.
- **Left for O3:** hold-a-key to interact (Electron can't see a key being
  released, so moving the widget is a switch here), and finding the game's
  monitor by itself (it is a tray menu choice here).

### O3. The app
- Arrange mode, saved layouts, per-widget fade, size and hotkey.
- Hidden from stream capture by default, with a switch.
- Target picker and quick capture.
- **The Python watcher bundled inside** with its own Python, so members install
  one thing and see no console. The script stays available on its own.
- Installer and updater, built in CI.
- Then retire the light and heavy modes.

### O4. Position estimates (#56)
Moves the last fix along between `/showlocation`s, using the player's own speed,
heading and vertical speed. Must look different from a real fix, show its
uncertainty growing, and give up rather than guess once that gets large. Near a
planet or moon first.

## Costs to accept before O3

- A download of roughly 100 MB (estimate), instead of a small script.
- **Windows warns about unsigned apps.** Signing costs money every year.
- **An updater is a way to run code on members' PCs.** Unsigned, its safety
  rests on whoever controls the release account. Decide how releases are
  verified before shipping one.
- **Version mismatch.** Self-hosted orgs update on their own schedule, so the
  app must cope with older servers. That's why the payload carries a version.
- Testing needs real Windows PCs with both makes of card.

## Open questions

1. Would members install an app in place of the script? Ask before O3, not
   after.
2. Who can test on AMD for O2?
3. Is signing worth paying for?
4. Which matters most in flight: navigation, the current run, or alerts?
