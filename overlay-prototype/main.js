"use strict";
// Overlay prototype (docs/overlay-app.md, O2). Throwaway: it exists to answer
// whether a transparent window over the game is safe and cheap enough.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const { app, BrowserWindow, Menu, Tray, globalShortcut, ipcMain, nativeImage, nativeTheme,
  powerMonitor, protocol, screen, session, shell } = require("electron");
const lib = require("./lib.js");

const HUD_VERSION = Number(fs.readFileSync(path.join(__dirname, "build/version.json"), "utf8"));
const WIDGET_W = 340, HIDE_KEY = "CommandOrControl+Shift+F9", MOVE_KEY = "CommandOrControl+Shift+F10";

// ---------- settings ----------
const CONFIG = path.join(app.getPath("userData"), "config.json");
const cfg = { server: "", demo: false, gpu: false, canvas: "monitor", display: null, pos: { x: 0.02, y: 0.3 }, back: 85, text: 100 };
try {
  const c = JSON.parse(fs.readFileSync(CONFIG, "utf8"));
  if (lib.serverOrigin(c.server || "")) cfg.server = lib.serverOrigin(c.server);
  for (const k of ["demo", "gpu"]) if (typeof c[k] === "boolean") cfg[k] = c[k];
  if (["monitor", "widget"].includes(c.canvas)) cfg.canvas = c.canvas;
  if (lib.BACK_STEPS.includes(c.back)) cfg.back = c.back;
  if (lib.TEXT_STEPS.includes(c.text)) cfg.text = c.text;
  if (Number.isFinite(c.display)) cfg.display = c.display;
  if (Number.isFinite(c.pos?.x) && Number.isFinite(c.pos?.y)) cfg.pos = { x: c.pos.x, y: c.pos.y };
} catch {}
const save = () => { try { fs.writeFileSync(CONFIG, JSON.stringify(cfg, null, 1)); } catch (e) { log("settings not saved", e.code); } };

// ---------- test log ----------
// Evidence for the go/no-go, on this PC only. Never a name, a place, a
// position, a server address or anything from a payload.
const LOG_DIR = path.join(app.getPath("userData"), "test-logs");
fs.mkdirSync(LOG_DIR, { recursive: true });
const LOG = path.join(LOG_DIR, `run-${new Date().toISOString().slice(0, 19).replace(/:/g, "")}.txt`);
const tally = { focusTaken: 0, clicksOnWidget: 0, clicksOutside: 0, crashes: 0, topLost: 0, drops: 0 };
function log(...x) {
  const line = `${new Date().toISOString()} ${x.map((v) => typeof v === "string" ? v : JSON.stringify(v)).join(" ")}\n`;
  try { fs.appendFileSync(LOG, line); } catch {}
}
process.on("uncaughtException", (e) => { tally.crashes++; log("ERROR", e.stack || String(e)); });

if (!app.requestSingleInstanceLock()) app.exit();
if (!cfg.gpu) app.disableHardwareAcceleration();     // only possible before 'ready'
nativeTheme.themeSource = "dark";
protocol.registerSchemesAsPrivileged([{ scheme: "overlay", privileges: { standard: true, secure: true } }]);

let win = null, setupWin = null, signInWin = null, tray = null;
let height = 120, hidden = false, moving = false, dragFrom = null, ready = false;
let conn = "wait", lastHud = null;

// ---------- the overlay window ----------
function display() {
  const all = screen.getAllDisplays();
  return all.find((d) => d.id === cfg.display) || screen.getPrimaryDisplay();
}
const fade = () => send("fade", { back: cfg.back, text: cfg.text });
const send = (kind, x) => { if (win && !win.isDestroyed() && ready) win.webContents.send("to-page", kind, x); };
function place() {
  if (!win || win.isDestroyed()) return;
  const b = display().bounds, size = { width: WIDGET_W, height };
  const at = lib.toPixels(cfg.pos, b, size), full = cfg.canvas === "monitor";
  const want = full ? b : { x: b.x + at.x, y: b.y + at.y, ...size };
  // Twice: moving to a monitor with other scaling, the first call can still be
  // sized with the old monitor's.
  for (let i = 0; i < 2; i++) {
    const h = win.getBounds();
    if (["x", "y", "width", "height"].some((k) => h[k] !== want[k])) win.setBounds(want);
  }
  send("place", full ? at : { x: 0, y: 0 });
}
function mouse(over) {
  // Flying: every click goes to the game. Only while moving the widget do we ask
  // Windows for mouse movement, because that needs a system-wide mouse hook.
  if (!moving) win.setIgnoreMouseEvents(true);
  else if (over || cfg.canvas === "widget") win.setIgnoreMouseEvents(false);
  else win.setIgnoreMouseEvents(true, { forward: true });
}
function makeWindow() {
  ready = false;
  win = new BrowserWindow({
    ...display().bounds, show: false, transparent: true, frame: false, thickFrame: false, roundedCorners: false,
    hasShadow: false, resizable: false, maximizable: false, minimizable: false, fullscreenable: false,
    focusable: false, skipTaskbar: true, title: "Org Navigator Overlay Prototype", enableLargerThanScreen: true,
    webPreferences: { preload: path.join(__dirname, "preload.js"), partition: "page", backgroundThrottling: false,
      devTools: !app.isPackaged },
  });
  win.setAlwaysOnTop(true, "screen-saver");
  mouse(false);
  win.on("focus", () => { tally.focusTaken++; log("FOCUS TAKEN"); });
  win.on("always-on-top-changed", (_e, on) => { if (!on) { tally.topLost++; log("on-top lost, putting it back"); win.setAlwaysOnTop(true, "screen-saver"); } });
  win.webContents.on("render-process-gone", (_e, d) => {
    tally.crashes++; log("PAGE CRASHED", d.reason, d.exitCode); ready = false;
    setTimeout(() => { if (win && !win.isDestroyed()) win.reload(); }, 2000);
  });
  win.loadURL("overlay://app/hud");
}
function setHidden(on) { hidden = on; if (on) { setMoving(false); win.hide(); } else { win.showInactive(); place(); } log(on ? "hidden" : "shown"); menu(); }
function setMoving(on) {
  if (moving === on || (on && hidden)) return;
  moving = on; dragFrom = null; mouse(false); send("moving", on); log(on ? "moving on" : "moving off"); menu();
}

ipcMain.on("from-page", (e, kind, x) => {
  if (setupWin && e.sender === setupWin.webContents) {
    if (kind === "ready") setupWin.webContents.send("to-page", "server", cfg.server);
    if (kind === "setup" && x) setup(x);
    return;
  }
  if (!win || e.sender !== win.webContents) return;
  if (kind === "ready") {
    ready = true; place(); fade(); send("moving", moving);
    if (lastHud) send("hud", lastHud);
    send("conn", conn);
    if (!hidden) win.showInactive();
  } else if (kind === "height" && Number.isFinite(x) && x > 0 && x < 4000) { if (x !== height) { height = x; place(); } }
  else if (kind === "over") mouse(!!x);
  else if (kind === "click") tally[x ? "clicksOnWidget" : "clicksOutside"]++;
  else if (kind === "drag" && moving && x) {
    const b = display().bounds, size = { width: WIDGET_W, height };
    if (x.start) dragFrom = lib.toPixels(cfg.pos, b, size);
    else if (x.end) { dragFrom = null; save(); }
    else if (dragFrom && Number.isFinite(x.dx) && Number.isFinite(x.dy)) {
      cfg.pos = lib.toFraction({ x: dragFrom.x + x.dx, y: dragFrom.y + x.dy }, b, size); place();
    }
  }
});

// ---------- data: only this process talks to the server ----------
let ws = null, retry = null, wait = 1000, demoTimer = null, attempt = 0;
const setConn = (c) => { if (conn !== c) { if (c === "lost") tally.drops++; log("connection:", c); } conn = c; send("conn", c); menu(); };
function show(p) { lastHud = p; conn = "live"; send("hud", p); }
function stopData() {
  attempt++;
  clearTimeout(retry); clearInterval(demoTimer); demoTimer = null; lastHud = null;
  if (ws) { const old = ws; ws = null; try { old.close(); } catch {} }
}
async function startData() {
  stopData();
  if (cfg.demo) {
    log("data: demo");
    const tick = () => show(lib.demoPayload(HUD_VERSION, Date.now()));
    demoTimer = setInterval(tick, 1000); tick(); menu(); return;
  }
  if (!cfg.server) return setConn("out");
  const mine = attempt, kept = conn === "lost";
  if (!kept) setConn("wait");
  const cookies = await loginSession().cookies.get({ url: cfg.server });
  if (mine !== attempt) return;
  if (!cookies.length) return setConn("out");
  const sock = ws = new WebSocket(cfg.server.replace(/^http/, "ws") + "/ws/hud",
    { headers: { Cookie: cookies.map((c) => `${c.name}=${c.value}`).join("; "), Origin: cfg.server } });
  sock.onmessage = (e) => {
    if (sock !== ws) return;
    let m; try { m = JSON.parse(e.data); } catch { return; }
    if (m.type === "hud") { wait = 1000; if (conn !== "live") { log("connection: live"); show(m.data); menu(); } else show(m.data); }
  };
  sock.onclose = (e) => {
    if (sock !== ws) return;
    ws = null;
    if (e.code === 1008) { lastHud = null; return setConn("out"); }
    setConn(e.code === 1013 ? "full" : "lost");
    retry = setTimeout(startData, wait);
    wait = Math.min(wait * 2, 15000);
  };
  sock.onerror = () => {};     // onclose follows
}
setInterval(() => { if (ws && ws.readyState === 1) ws.send("ping"); }, 20000);

// ---------- signing in ----------
const loginSession = () => session.fromPartition("persist:sign-in");
function showSetup(msg) {
  if (setupWin) { setupWin.focus(); } else {
    setupWin = new BrowserWindow({ width: 580, height: 440, useContentSize: true, resizable: false, maximizable: false, autoHideMenuBar: true,
      backgroundColor: "#0b0e13", webPreferences: { preload: path.join(__dirname, "preload.js"), partition: "page", devTools: !app.isPackaged } });
    setupWin.on("closed", () => { setupWin = null; });
    setupWin.loadURL("overlay://app/setup");
  }
  if (msg) setupWin.webContents.send("to-page", "msg", msg);
}
function setup(x) {
  if (x.demo) { cfg.demo = true; save(); startData(); setupWin.close(); return; }
  const origin = lib.serverOrigin(x.server || "");
  if (!origin) return showSetup("That isn't an https:// address.");
  cfg.server = origin; cfg.demo = false; save(); signIn();
}
function signIn() {
  if (signInWin) return signInWin.focus();
  const origin = cfg.server;
  stopData();
  signInWin = new BrowserWindow({ width: 520, height: 820, autoHideMenuBar: true, title: "Sign in",
    webPreferences: { partition: "persist:sign-in", devTools: !app.isPackaged } });
  const wc = signInWin.webContents;
  const guard = (e) => { if (!lib.signInMayOpen(e.url, origin)) e.preventDefault(); };
  wc.on("will-navigate", guard); wc.on("will-redirect", guard);
  wc.setWindowOpenHandler(() => ({ action: "deny" }));
  // /auth/login?to=hud lands on /hud when it worked.
  wc.on("did-navigate", (_e, url, code) => {
    const u = new URL(url);
    if (u.origin === origin && u.pathname === "/hud" && code < 400) { setupWin?.close(); signInWin.close(); }
  });
  wc.on("did-fail-load", (_e, code, _d, _u, mainFrame) => {
    if (mainFrame && code !== -3) { showSetup("Couldn't reach that address. Check it and try again."); signInWin?.close(); }
  });
  signInWin.on("closed", () => { signInWin = null; startData(); });
  signInWin.loadURL(origin + "/auth/login?to=hud").catch(() => {});
}
async function signOut() { stopData(); await loginSession().clearStorageData(); setConn("out"); }

// ---------- tray ----------
function menu() {
  if (!tray) return;
  const pick = (label, on, click, extra) => ({ label, type: "radio", checked: on, click, ...extra });
  const set = (k, v, after) => () => { cfg[k] = v; save(); log("setting", k, k === "display" ? "" : v); after(); };
  const status = cfg.demo ? "Demo data" : { live: "Connected", wait: "Connecting…", lost: "Connection lost, retrying", full: "Too many HUDs open", out: "Not signed in" }[conn];
  tray.setToolTip(`Overlay prototype: ${status}`);
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: status, enabled: false },
    { label: hidden ? "Show overlay" : "Hide overlay", accelerator: HIDE_KEY, registerAccelerator: false, click: () => setHidden(!hidden) },
    { label: "Move the widget", type: "checkbox", checked: moving, enabled: !hidden, accelerator: MOVE_KEY, registerAccelerator: false, click: () => setMoving(!moving) },
    { type: "separator" },
    { label: "Monitor", submenu: screen.getAllDisplays().map((d, i) => pick(`${i + 1}: ${d.label || "Monitor"} ${d.size.width}×${d.size.height} at ${Math.round(d.scaleFactor * 100)}%`, d.id === display().id, set("display", d.id, () => { place(); menu(); }))) },
    { label: "Background", submenu: lib.BACK_STEPS.map((n) => pick(n === 100 ? "Solid" : n ? `${n}%` : "None", n === cfg.back, set("back", n, fade))) },
    { label: "Text", submenu: lib.TEXT_STEPS.map((n) => pick(n === 100 ? "Full strength" : `${n}%`, n === cfg.text, set("text", n, fade))) },
    { label: "Window size", submenu: [
      pick("Whole monitor (test this first)", cfg.canvas === "monitor", set("canvas", "monitor", rebuild)),
      pick("Widget only (the fallback)", cfg.canvas === "widget", set("canvas", "widget", rebuild))] },
    { label: "GPU acceleration (restarts)", submenu: [
      pick("Off", !cfg.gpu, set("gpu", false, relaunch)), pick("On", cfg.gpu, set("gpu", true, relaunch))] },
    { type: "separator" },
    { label: "Sign in or demo data…", click: () => showSetup() },
    { label: "Sign out", enabled: !cfg.demo && conn !== "out", click: signOut },
    { label: "Open test logs", click: () => { summary("so far"); shell.openPath(LOG_DIR); } },
    { type: "separator" },
    { label: "Quit", click: () => app.quit() },
  ]));
}
function rebuild() { setMoving(false); const old = win; makeWindow(); old.destroy(); menu(); }
function relaunch() { app.relaunch(); app.quit(); }

// ---------- start ----------
const started = Date.now();
function summary(what) { log("SUMMARY", what, { minutes: Math.round((Date.now() - started) / 60000), gpu: cfg.gpu, gpuReally: gpuState(), canvas: cfg.canvas, ...tally }); }
// What Chromium really does, which can differ from the setting (a blocked driver, say).
const gpuState = () => app.getGPUFeatureStatus().gpu_compositing;
const displays = () => screen.getAllDisplays().map((d) => `${d.size.width}x${d.size.height}@${d.scaleFactor}`).join(" ");
app.on("window-all-closed", () => {});     // it lives in the tray
app.on("second-instance", () => showSetup());
app.on("child-process-gone", (_e, d) => { if (d.reason !== "clean-exit") { tally.crashes++; log("PROCESS CRASHED", d.type, d.reason, d.exitCode); } });
app.on("will-quit", () => { globalShortcut.unregisterAll(); summary("at exit"); });

app.whenReady().then(async () => {
  // The page gets two documents and nothing else: no server, no internet.
  const page = session.fromPartition("page");
  page.protocol.handle("overlay", (req) => {
    const file = { "/hud": "build/hud.html", "/setup": "setup.html" }[new URL(req.url).pathname];
    if (!file) return new Response("", { status: 404 });
    const nonce = crypto.randomBytes(16).toString("base64");
    return new Response(fs.readFileSync(path.join(__dirname, file), "utf8").replaceAll("{{NONCE}}", nonce), { headers: {
      "content-type": "text/html; charset=utf-8",
      "content-security-policy": `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'` } });
  });
  page.webRequest.onBeforeRequest((d, done) => done({ cancel: !/^(overlay|devtools):/.test(d.url) }));
  for (const s of [page, loginSession()]) s.setPermissionRequestHandler((_wc, _p, done) => done(false));

  log("start", { app: app.getVersion(), electron: process.versions.electron, os: `${os.platform()} ${os.release()}`, gpu: cfg.gpu, canvas: cfg.canvas, displays: displays() });
  tray = new Tray(nativeImage.createFromPath(path.join(__dirname, "build/icon.png")).resize({ width: 16, height: 16 }));
  makeWindow(); menu();
  for (const [key, fn] of [[HIDE_KEY, () => setHidden(!hidden)], [MOVE_KEY, () => setMoving(!moving)]])
    if (!globalShortcut.register(key, fn)) log("hotkey taken by another app", key);
  for (const ev of ["display-added", "display-removed", "display-metrics-changed"])
    screen.on(ev, () => { log(ev, displays()); place(); menu(); });
  powerMonitor.on("resume", () => { log("resumed from sleep"); startData(); });
  setInterval(() => {
    const m = app.getAppMetrics();
    log("load", { cpu: +m.reduce((a, p) => a + p.cpu.percentCPUUsage, 0).toFixed(1), mb: Math.round(m.reduce((a, p) => a + p.memory.workingSetSize, 0) / 1024) });
  }, 60000);
  setInterval(() => summary("every 10 min"), 600000);
  startData();
  if (!cfg.demo && !cfg.server) showSetup();
  // Asked late: before the GPU process has reported in, the answer is always "off".
  setTimeout(async () => {
    log("drawing with the GPU:", gpuState());
    try {
      const g = await app.getGPUInfo("basic");
      log("graphics", (g.gpuDevice || []).map((d) => ({ vendor: { 4318: "NVIDIA", 4098: "AMD", 32902: "Intel" }[d.vendorId] || d.vendorId, device: d.deviceId, active: d.active, driver: d.driverVersion })));
    } catch { log("graphics card not readable while GPU acceleration is off"); }
  }, 8000);
});
