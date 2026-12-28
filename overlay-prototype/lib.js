"use strict";
// Everything that can be checked without Electron (lib.test.js).

const SPLIT = "// ---------- getting the data (browser host) ----------";

// server/hud.html -> the overlay's page: the same drawing code, with the browser's
// network section cut off and replaced by payloads handed over by the main process.
function overlayPage(html, version) {
  const cut = html.indexOf(SPLIT), end = html.lastIndexOf("</script>");
  if (cut < 0 || end < cut || html.split("<script>").length !== 2 || !html.includes("</style>"))
    throw new Error("server/hud.html no longer has the shape this expects");
  return (html.slice(0, cut) + HOST_JS + html.slice(end))
    .replace("{{HUD_VERSION}}", String(version))
    .replace("</style>", HOST_CSS + "</style>")
    // Navigation only, always drawn, so a test run always has something on screen.
    .replace("<script>", `<script nonce="{{NONCE}}">localStorage.setItem("scHud",`
      + `'{"nav":"on","alerts":"off","run":"off","clear":true}');</script>\n<script nonce="{{NONCE}}">`);
}

const HOST_CSS = `
  /* ---- overlay prototype ---- */
  html, body { overflow: hidden; background: transparent !important; }
  body { padding: 0; min-height: 0; user-select: none; cursor: default; }
  .wrap { position: fixed; left: 0; top: 0; width: 340px; margin: 0; }
  .strip { margin: 0 0 6px; min-height: 0; padding: 4px 12px; font-size: 13px; }
  .strip, .w, .note { background: rgb(20 26 35 / var(--back, .85));
    border: 1px solid rgb(36 48 68 / var(--back, .85)); border-radius: 8px; }
  /* The outline keeps text readable over a bright planet once the background is faint. */
  .wrap { opacity: var(--text-fade, 1); text-shadow: 0 0 3px #000, 0 0 2px #000, 0 1px 1px #000; }
  .moving .wrap { opacity: 1; }
  .note { padding: 10px 12px; }
  .grid { display: block; }
  .dist { font-size: 44px; }
  #set-btn, #set, .btn { display: none !important; }
  .moving .wrap { outline: 2px dashed var(--accent); outline-offset: -1px; cursor: move; }
`;

const HOST_JS = `// ---------- getting the data (overlay host) ----------
const wrap = document.querySelector(".wrap"), root = document.documentElement;
let moving = false, drag = null, over = false;
overlay.on((kind, x) => {
  if (kind === "hud") hudShow(x);
  else if (kind === "conn") hudConn(x);
  else if (kind === "place") { wrap.style.left = x.x + "px"; wrap.style.top = x.y + "px"; }
  else if (kind === "fade") {
    root.style.setProperty("--back", x.back / 100); root.style.setProperty("--text-fade", x.text / 100);
    // Grey text needs the dark panel behind it; without one it goes nearly white.
    if (x.back <= 50) root.style.setProperty("--dim", "#cdd6e3"); else root.style.removeProperty("--dim");
  }
  else if (kind === "moving") { moving = x; drag = null; over = false; root.classList.toggle("moving", x); }
});
new ResizeObserver(() => overlay.send("height", Math.ceil(wrap.getBoundingClientRect().height))).observe(wrap);
addEventListener("mousemove", (e) => {
  if (!moving) return;
  const now = !!drag || wrap.contains(e.target);
  if (now !== over) overlay.send("over", over = now);
});
addEventListener("pointerdown", (e) => {
  const on = wrap.contains(e.target);
  overlay.send("click", on);      // counted in the log: outside the widget must stay 0
  if (!moving || !on) return;
  drag = { x: e.screenX, y: e.screenY };
  wrap.setPointerCapture(e.pointerId);
  overlay.send("drag", { start: true, dx: 0, dy: 0 });
});
addEventListener("pointermove", (e) => {
  if (drag) overlay.send("drag", { dx: e.screenX - drag.x, dy: e.screenY - drag.y });
});
for (const ev of ["pointerup", "pointercancel"]) addEventListener(ev, () => {
  if (drag) { drag = null; overlay.send("drag", { end: true }); }
});
overlay.send("ready");
`;

// "https://nav.example.org/#/nav" -> "https://nav.example.org", or null.
// Plain http only for a server on this same PC: the sign-in cookie travels with it.
function serverOrigin(text) {
  let u;
  try { u = new URL(/^[a-z]+:\/\//i.test(text = String(text).trim()) ? text : "https://" + text); } catch { return null; }
  if (u.username || u.password) return null;
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  return u.protocol === "https:" || (u.protocol === "http:" && local) ? u.origin : null;
}

// Where the sign-in window may go: our server and Discord, nothing else.
function signInMayOpen(url, origin) {
  let u;
  try { u = new URL(url); } catch { return false; }
  return u.origin === origin || (u.protocol === "https:" && (u.hostname === "discord.com" || u.hostname.endsWith(".discord.com")));
}

const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), Math.max(lo, hi));
// The widget's spot is kept as a fraction of the free space, so it stays on
// screen when the monitor, its resolution or its scaling changes.
const toPixels = (pos, area, size) => ({
  x: Math.round(clamp(pos.x, 0, 1) * Math.max(0, area.width - size.width)),
  y: Math.round(clamp(pos.y, 0, 1) * Math.max(0, area.height - size.height)) });
const toFraction = (px, area, size) => ({
  x: clamp(px.x / Math.max(1, area.width - size.width), 0, 1),
  y: clamp(px.y / Math.max(1, area.height - size.height), 0, 1) });

// A made-up flight for testing without a server: ten minutes, then again.
function demoPayload(version, nowMs) {
  const t = Math.floor(nowMs / 1000), left = 600 - t % 600;
  return { v: version, now: nowMs / 1000, fix_t: t - t % 20, place: { container: "Demo flight", system: "Stanton" },
    nav: { name: "Demo destination", help: false, target_t: null, system: "Stanton", container: "Daymar",
      distance_m: left * 850, surface_distance_m: null, bearing_deg: null, eta_s: left, nearest_qt: null },
    runs: [], help: [], help_open: [], danger: [] };
}

// Whole percentages the tray menu offers. Text never goes fully invisible: an
// overlay that is running but can't be seen looks broken (hiding has a hotkey).
const BACK_STEPS = [100, 85, 70, 50, 30, 15, 0], TEXT_STEPS = [100, 85, 70, 50, 30];

module.exports = { BACK_STEPS, TEXT_STEPS, overlayPage, serverOrigin, signInMayOpen, toPixels, toFraction, demoPayload };
