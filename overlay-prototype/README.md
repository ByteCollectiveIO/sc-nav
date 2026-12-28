# Overlay prototype

A throwaway test build for stage O2 of [the overlay app design](https://github.com/ByteCollectiveIO/sc-nav/blob/main/docs/overlay-app.md).
It answers one question: **can a transparent window sit over Star Citizen
without crashing anything, costing frames or getting in the way?** It will be
deleted once that's decided, so please test it rather than get attached to it.

It draws one widget, your destination, over the game. It doesn't touch the game:
nothing is injected, no memory is read and no input is sent.

## Start it

1. Unzip it anywhere on a 64-bit Windows 10 or 11 PC and run
   `overlay-prototype.exe`.
2. Windows will warn that the app is unrecognised, because it isn't signed.
   Choose **More info**, then **Run anyway**, if you trust where you got it.
3. Choose **Use demo data** (no account needed), or type your org's Navigator
   address and sign in with Discord.
4. Set the game to **Borderless** or **Windowed**. Nothing can draw over exclusive
   fullscreen.

| Key | Does |
|---|---|
| Ctrl+Shift+F9 | hide or show the overlay |
| Ctrl+Shift+F10 | start or stop moving the widget; drag it while this is on |

Everything else is in the icon by the clock: how see-through the background and
the text are, which monitor, window size, GPU acceleration, sign in, logs, quit. To remove it, quit, delete the folder, and
delete `%APPDATA%\Org Navigator Overlay Prototype`.

## What to test

**1. Frame rate, about 15 minutes for each GPU setting.** Use
[CapFrameX](https://www.capframex.com/) or PresentMon. Stand somewhere quiet and
don't move the camera. Record 60 seconds with the overlay hidden, then 60 seconds
shown, three times each, alternating. Then switch **GPU acceleration** in the
tray menu and do it again. Note the average and the 1% low. Look for stutter
once a second, which is how often the widget redraws.

**2. A two-hour session.** Play normally with it showing, on the GPU setting that
did better. Then, if you can, one on the other setting.

**3. Try to break it.** Alt-tab a lot. Restart the game with the overlay running.
Unplug or switch off a monitor. Move between monitors with different scaling.
Click and drag all over the screen, including through the widget: the game
should get every click. Try the move key in the middle of a fight.

If the whole-monitor window causes trouble, set **Window size** to **Widget
only** and repeat test 1. That's the fallback design.

## What to report

- Graphics card and driver version, Windows version, monitors and their scaling.
- The frame rate numbers for each GPU setting, hidden and shown.
- Any crash of the game, the driver or the overlay, and what you were doing.
- Any time the game lost focus, or a click didn't reach it.
- The files from **Open test logs**. They hold times, monitor sizes, the overlay's
  own processor and memory use, crashes and click counts. They never hold your
  name, position, destination or server address.

**It passes** if two hours on each make of card bring no crash, the average
frame rate drops no more than 3% with no new stutter, it never takes focus or a
click, and it survives everything in test 3.

## Build it

Needs Node 22.12 or newer. From this folder: `npm ci`, then `npm start` to run it,
`npm test` for the checks, or `npm run pack` for
`dist/overlay-prototype-win-x64.zip` (works from macOS, Linux or Windows).

`server/hud.html` stays the only copy of the drawing code. `prep.mjs` cuts off its
network section and adds the overlay's own way of getting data.
