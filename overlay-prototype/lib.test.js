"use strict";
const test = require("node:test"), assert = require("node:assert"), fs = require("node:fs"), path = require("node:path");
const lib = require("./lib.js");
const html = fs.readFileSync(path.join(__dirname, "../server/hud.html"), "utf8");

test("the page keeps the drawing code and loses the network", () => {
  const p = lib.overlayPage(html, 1);
  assert.match(p, /function hudShow\(/);
  assert.match(p, /Number\("1"\)/);
  assert.doesNotMatch(p, /WebSocket|fetch\(|XMLHttpRequest|sendBeacon|EventSource/);
  assert.equal(p.match(/<script/g).length, p.match(/<script nonce="{{NONCE}}">/g).length);
  assert.throws(() => lib.overlayPage(html.replaceAll("getting the data", "x"), 1));
});
test("server address", () => {
  assert.equal(lib.serverOrigin(" nav.example.org/#/nav "), "https://nav.example.org");
  assert.equal(lib.serverOrigin("http://localhost:8765"), "http://localhost:8765");
  for (const bad of ["http://nav.example.org", "", "javascript:alert(1)", "file:///etc", "https://a:b@x.org", "http://localhost.evil.org"])
    assert.equal(lib.serverOrigin(bad), null, bad);
});
test("sign-in stays on our server and Discord", () => {
  const o = "https://nav.example.org";
  for (const ok of [o + "/hud", "https://discord.com/oauth2/authorize", "https://ptb.discord.com/x"]) assert.ok(lib.signInMayOpen(ok, o), ok);
  for (const no of ["https://discord.com.evil.org/", "https://evildiscord.com/", "http://discord.com/", "file:///x", "https://nav.example.org.evil.org/"]) assert.ok(!lib.signInMayOpen(no, o), no);
});
test("the widget stays on screen on any monitor", () => {
  const size = { width: 340, height: 200 }, big = { width: 3840, height: 2160 }, small = { width: 1280, height: 720 };
  const f = lib.toFraction({ x: 3500, y: 1960 }, big, size);
  assert.deepEqual(lib.toPixels(f, big, size), { x: 3500, y: 1960 });
  assert.deepEqual(lib.toPixels(f, small, size), { x: 940, y: 520 });
  assert.deepEqual(lib.toFraction({ x: -50, y: 9999 }, small, size), { x: 0, y: 1 });
  assert.deepEqual(lib.toPixels(f, { width: 100, height: 100 }, size), { x: 0, y: 0 });
});
test("demo data matches what the server sends", () => {
  const p = lib.demoPayload(1, 1e12), py = fs.readFileSync(path.join(__dirname, "../server/hud.py"), "utf8");
  for (const k of [...Object.keys(p), ...Object.keys(p.nav)]) assert.ok(py.includes(`"${k}"`), k);
});
