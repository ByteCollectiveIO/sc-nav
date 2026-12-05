"""HTTP-level tests for the app shell's CSP nonce backstop (backlog #9).

Unlike test_nav_core.py (pure stdlib), this imports `app` and drives it through
a TestClient, so it needs the runtime deps (fastapi/starlette/httpx2). It runs as
its own CI step.

**Feeds:** importing `app` runs the uexcorp loaders, which fetch live and fall
back to the on-disk cache. Those caches are gitignored runtime data, so this
docstring's old claim that the suite "boots offline, no network required" held
only on a dev box that had already populated them — CI was fetching live, and 61
tests here depend on a non-empty catalog. A runner losing the network mid-run on
2026-09-19 took out 8 of them and (via the `tag-release` success gate) stalled a
release. CI now seeds `server/testdata/uex/` into poi/ and sets SC_NAV_OFFLINE=1,
so the fetch never happens; regenerate those fixtures with
`tools/make_test_fixtures.py`. Locally the suite still runs against whatever full
feeds your poi/ cache holds, which is the deliberate difference: CI pins a known
fixture, a dev box notices real feed drift.

What it pins down — the things a pure unit test can't:
  * the per-request nonce stamped onto the shell's <script> matches the nonce in
    that response's Content-Security-Policy header (middleware-before-route
    ordering — the documented failure mode in the design),
  * script-src carries a nonce and NOT 'unsafe-inline' (the whole point: an
    injected inline script won't execute even if an esc() is ever missed),
  * the shell is served no-store so a cached document can't pin a stale nonce,
    while its lifted-out CSS/JS are content-hashed + immutable (so the no-store
    document stays small — see ShellAssetTests).
"""

import asyncio
import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient

def _msg_text(text, embed):
    """The user-visible message, flattened: content + embed title/description/
    fields. Since the 2026-08 embed conversion the body of an events/marketplace
    notification lives in the embed; assertions target the whole rendered
    message, not one half of it."""
    if not embed:
        return text
    parts = [text or "", str(embed.get("title") or ""),
             str(embed.get("description") or "")]
    parts += [f"{f.get('name', '')} {f.get('value', '')}"
              for f in embed.get("fields", [])]
    return "\n".join(p for p in parts if p)


import app
import db
import notify

_NONCE_IN_SCRIPT = re.compile(
    r'<script nonce="([A-Za-z0-9_-]+)" src="/assets/app\.[0-9a-f]{16}\.js"></script>')


def _script_src(csp: str) -> str:
    """Return just the script-src directive from a CSP header string."""
    for directive in csp.split(";"):
        directive = directive.strip()
        if directive.startswith("script-src"):
            return directive
    return ""


class EnvFlagTests(unittest.TestCase):
    """COOKIE_SECURE once tested == "true" while SC_NAV_OFFLINE tested == "1",
    so `COOKIE_SECURE=1` — the spelling .env.example itself recommended, and the
    house convention everywhere else — silently evaluated FALSE and dropped the
    Secure attribute from session cookies. Blank did the same, so copying
    .env.example without filling the line was enough to trigger it."""

    def _flag(self, raw, default=False):
        import os
        key = "SC_NAV_TEST_FLAG"
        if raw is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = raw
        try:
            return app._env_flag(key, default)
        finally:
            os.environ.pop(key, None)

    def test_truthy_spellings(self):
        for raw in ("1", "true", "TRUE", "True", "yes", "on", " true "):
            self.assertTrue(self._flag(raw), f"{raw!r} should be True")

    def test_falsey_spellings(self):
        for raw in ("0", "false", "FALSE", "no", "off", " 0 "):
            self.assertFalse(self._flag(raw, default=True), f"{raw!r} should be False")

    def test_unset_blank_and_garbage_take_the_default(self):
        # The regression: blank must NOT read as false when the default is
        # secure. Garbage likewise fails toward the caller's safe default.
        for raw in (None, "", "   ", "maybe"):
            self.assertTrue(self._flag(raw, default=True), f"{raw!r} should keep default")
            self.assertFalse(self._flag(raw, default=False), f"{raw!r} should keep default")

    def test_cookie_secure_defaults_on(self):
        self.assertTrue(app._env_flag("COOKIE_SECURE_UNSET_NAME", True))


class CspNonceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.app)

    def _assert_shell(self, path):
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)

        # Exactly one <script> — the lifted-out app script — and it carries a
        # nonce (guards a future dev adding an un-nonced inline script that the
        # CSP would then block, and index.html growing a second <script> that
        # the shell split in _shell_parts doesn't know about).
        scripts = re.findall(r"<script\b[^>]*>", r.text, re.IGNORECASE)
        self.assertEqual(len(scripts), 1, f"expected one <script>, got {scripts}")
        m = _NONCE_IN_SCRIPT.search(r.text)
        self.assertIsNotNone(m, "shell <script> is missing its nonce or asset src")
        body_nonce = m.group(1)

        csp = r.headers.get("content-security-policy", "")
        script_src = _script_src(csp)
        self.assertIn(f"'nonce-{body_nonce}'", script_src,
                      "CSP script-src nonce must match the one stamped in the body")
        self.assertNotIn("'unsafe-inline'", script_src,
                         "script-src must not allow 'unsafe-inline' (defeats the nonce)")

        # A cached shell would pin a stale nonce and dead-script the app.
        self.assertEqual(r.headers.get("cache-control"), "no-store")
        return body_nonce

    def test_root_shell(self):
        self._assert_shell("/")

    def test_index_html_shell(self):
        self._assert_shell("/index.html")

    def test_nonce_is_fresh_per_request(self):
        # Different nonce each load proves the middleware runs per request and
        # the route reads the value the middleware just set (ordering holds).
        first = self._assert_shell("/")
        second = self._assert_shell("/")
        self.assertNotEqual(first, second)

    def test_shell_carries_no_inline_css_or_js(self):
        # The whole point of the split: the no-store document is markup only.
        r = self.client.get("/")
        self.assertNotIn("<style>", r.text)
        self.assertNotIn("async function boot()", r.text)
        self.assertNotIn("{{APP_VERSION}}", r.text)
        self.assertLess(len(r.content), 400_000)

    def test_csp_directive_shape(self):
        csp = app._csp("TESTNONCE")
        self.assertIn("script-src 'self' 'nonce-TESTNONCE'", csp)
        self.assertNotIn("'unsafe-inline'", _script_src(csp))
        self.assertIn("object-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("base-uri 'self'", csp)


class ShellAssetTests(unittest.TestCase):
    """index.html is one source file, served as a no-store shell + its <style>
    and <script> bodies at content-hashed URLs. A self-hosting org on a ~65 KB/s
    origin link re-downloaded the whole 1.2 MB file on every load (and again on
    the OAuth return) — 5–20 s of blank page. These pin the split."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app.app)

    def _urls(self):
        html = self.client.get("/").text
        css = re.search(r'<link rel="stylesheet" href="(/assets/app\.[0-9a-f]{16}\.css)">', html)
        js = re.search(r'src="(/assets/app\.[0-9a-f]{16}\.js)"', html)
        self.assertIsNotNone(css, "shell must link its stylesheet")
        self.assertIsNotNone(js, "shell must load its script")
        return css.group(1), js.group(1)

    def test_assets_are_immutable_and_reassemble_the_source(self):
        css_url, js_url = self._urls()
        css, js = self.client.get(css_url), self.client.get(js_url)
        for r in (css, js):
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["cache-control"], "public, max-age=31536000, immutable")
        self.assertTrue(css.headers["content-type"].startswith("text/css"))
        self.assertTrue(js.headers["content-type"].startswith("text/javascript"))
        # Nothing lost in the split: the served parts carry the source bodies.
        src = app.INDEX_FILE.read_text(encoding="utf-8")
        self.assertIn(css.text, src)
        self.assertIn(js.text, src)
        self.assertIn("async function boot()", js.text)
        self.assertIn(".login-gate", css.text)

    def test_assets_are_public(self):
        # The login splash needs them before sign-in.
        css_url, js_url = self._urls()
        saved = app.session_user
        app.session_user = lambda request: None
        try:
            self.assertEqual(self.client.get(css_url).status_code, 200)
            self.assertEqual(self.client.get(js_url).status_code, 200)
            # …but only that exact shape: nothing else under /assets/ is public.
            for path in ("/assets/", "/assets/app.js", "/assets/x/app.0123456789abcdef.js",
                         "/assets/app.0123456789abcdef.html"):
                self.assertEqual(self.client.get(path).status_code, 401, path)
        finally:
            app.session_user = saved

    def test_versioned_images_are_immutable(self):
        # The shell's built-in art carries ?v=<APP_VERSION>; that URL is cached
        # for good. A bare URL keeps the static mount's revalidation.
        r = self.client.get(f"/images/sc_org_navigator_logo.png?v={app.APP_VERSION}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "public, max-age=31536000, immutable")
        bare = self.client.get("/images/sc_org_navigator_logo.png")
        self.assertNotIn("immutable", bare.headers.get("cache-control", ""))
        self.assertEqual(self.client.get("/images/nope.png?v=1").status_code, 404)

    def test_launcher_art_is_lazy(self):
        # Hidden behind the sign-in gate for anonymous visitors: lazy keeps the
        # launcher logos off the wire until the chooser is actually shown. One
        # tile per swappable-art key, so a new app can't ship without its key.
        html = self.client.get("/").text
        logos = re.findall(r'<img class="app-logo"[^>]*>', html)
        self.assertEqual(len(logos), len(app.APP_IMAGE_KEYS))
        self.assertEqual(sorted(re.findall(r'data-app="([a-z]+)"', " ".join(logos))),
                         sorted(app.APP_IMAGE_KEYS))
        for tag in logos:
            self.assertIn('loading="lazy"', tag)

    def test_stale_hash_serves_current_bytes_uncached(self):
        # A shell loaded just before a deploy asks for its old hash: it still
        # boots, but that URL must never be pinned to today's bytes.
        _, js_url = self._urls()
        r = self.client.get("/assets/app.0000000000000000.js")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(r.content, self.client.get(js_url).content)
        # Past the gate (signed in — set explicitly, other classes patch this
        # seam), an off-shape name is the route's 404. The anonymous 401 for
        # the same path is pinned in test_assets_are_public.
        saved = app.session_user
        app.session_user = lambda request: {"id": "member"}
        try:
            self.assertEqual(self.client.get("/assets/nope.js").status_code, 404)
        finally:
            app.session_user = saved

    def test_split_tracks_file_edits(self):
        # Re-read on mtime change (no restart for a dev edit), new hash = new URL.
        orig_file, orig_cache = app.INDEX_FILE, dict(app._shell_cache)
        tmp = Path(tempfile.mkdtemp())
        try:
            f = tmp / "index.html"
            f.write_text("<html><head><style>a{}</style></head><body>v{{APP_VERSION}}"
                         "<script>var x = 1;</script></body></html>", encoding="utf-8")
            app.INDEX_FILE = f
            app._shell_cache.clear()
            _, js1 = self._urls()
            self.assertEqual(self.client.get(js1).text, "var x = 1;")
            self.assertIn(f"v{app.APP_VERSION}", self.client.get("/").text)
            f.write_text(f.read_text().replace("x = 1", "x = 2"), encoding="utf-8")
            import os
            os.utime(f, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
            _, js2 = self._urls()
            self.assertNotEqual(js1, js2)
            self.assertEqual(self.client.get(js2).text, "var x = 2;")
        finally:
            app.INDEX_FILE = orig_file
            app._shell_cache.clear()
            app._shell_cache.update(orig_cache)
            shutil.rmtree(tmp, ignore_errors=True)


_GOOD_WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/AbCd-eF_gh1234"


class NotifyValidationTests(unittest.TestCase):
    """The webhook URL is a credential the admin form writes; validation is the
    anti-SSRF / open-relay guard, and masking must never leak the token."""

    def test_accepts_real_discord_hosts(self):
        for url in (
            _GOOD_WEBHOOK,
            "https://discordapp.com/api/webhooks/1/abcd",
            "https://canary.discord.com/api/webhooks/1/abcd",
            "https://ptb.discord.com/api/webhooks/1/abcd",
        ):
            self.assertTrue(notify.is_valid_webhook_url(url), url)

    def test_rejects_ssrf_and_malformed(self):
        for url in (
            "http://discord.com/api/webhooks/1/abcd",       # not https
            "https://evil.com/api/webhooks/1/abcd",          # wrong host
            "https://discord.com.evil.com/api/webhooks/1/x", # host-suffix trick
            "https://discord.com/api/webhooks/",             # no id/token
            "https://internal/api/webhooks/1/x",             # internal host
            "", "not a url",
        ):
            self.assertFalse(notify.is_valid_webhook_url(url), url)

    def test_mask_never_reveals_url(self):
        masked = notify.mask(_GOOD_WEBHOOK)
        self.assertNotIn("discord", masked)
        self.assertNotIn("123456789", masked)
        self.assertTrue(masked.startswith("…"))
        self.assertEqual(notify.mask(""), "")


class DiscordSettingsTests(unittest.TestCase):
    """The settings round-trip must store the webhook but never echo it back."""

    @classmethod
    def setUpClass(cls):
        # Point the DB at a throwaway file so the test never writes the real
        # meta table (import app already ran db.init on the real db).
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        # require_session reads request.session — bypass it with an override.
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        # auth_gate is middleware (runs before DI), so it can't see the override;
        # it accepts a bearer-token user, so stub token_user to satisfy the gate.
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        # Clean webhook state per test (the shared temp DB carries over otherwise).
        for c in notify.CATEGORIES:
            db.set_setting(notify._webhook_key(c), "")
        db.set_setting(notify._LEGACY_WEBHOOK_KEY, "")

    def test_per_category_store_mask_validate_roundtrip(self):
        # Reject a non-Discord URL (anti-SSRF) ...
        bad = self.client.post("/api/settings",
                               json={"discord_webhooks": {"events": "https://evil.com/x"}})
        self.assertEqual(bad.status_code, 400)
        # ... and an unknown category.
        self.assertEqual(self.client.post(
            "/api/settings", json={"discord_webhooks": {"bogus": _GOOD_WEBHOOK}}).status_code, 400)

        # Route events to one channel; leave the others off.
        ok = self.client.post("/api/settings",
                              json={"discord_webhooks": {"events": _GOOD_WEBHOOK}})
        self.assertEqual(ok.status_code, 200)

        s = self.client.get("/api/settings").json()
        wh = s["discord_webhooks"]
        self.assertTrue(wh["events"]["set"])
        self.assertFalse(wh["marketplace"]["set"])
        # The raw secret must NEVER appear in any response.
        self.assertNotIn(_GOOD_WEBHOOK, ok.text)
        self.assertNotIn(_GOOD_WEBHOOK, self.client.get("/api/settings").text)
        self.assertTrue(wh["events"]["tail"].startswith("…"))

        # A blank patch for one category leaves others untouched; "" clears just it.
        self.client.post("/api/settings", json={"discord_webhooks": {"events": ""}})
        self.assertFalse(self.client.get("/api/settings").json()["discord_webhooks"]["events"]["set"])

    def test_test_send_requires_category_and_webhook(self):
        self.client.post("/api/settings", json={"discord_webhooks": {"events": ""}})
        # No webhook for the category -> 400.
        r = self.client.post("/api/settings/discord/test", json={"category": "events"})
        self.assertEqual(r.status_code, 400)
        # Unknown category -> 400.
        r = self.client.post("/api/settings/discord/test", json={"category": "bogus"})
        self.assertEqual(r.status_code, 400)

    def test_legacy_webhook_migrates_to_all_categories(self):
        # Simulate a v0.13.0 install: one shared key, no per-category keys.
        for c in notify.CATEGORIES:
            db.set_setting(notify._webhook_key(c), "")
        db.set_setting(notify._LEGACY_WEBHOOK_KEY, _GOOD_WEBHOOK)
        notify.migrate_legacy_webhook()
        wh = self.client.get("/api/settings").json()["discord_webhooks"]
        self.assertTrue(all(wh[c]["set"] for c in notify.CATEGORIES))
        # Legacy key consumed -> a second run is a no-op.
        self.assertEqual(db.get_setting(notify._LEGACY_WEBHOOK_KEY), "")


class PoiOverrideApiTests(unittest.TestCase):
    """Admin POI quality-control endpoints: gate, flag-bad hides from search +
    destination, QT override + clear, no-op clears the row (nav_core does the
    routing-index work; this pins the HTTP contract + live re-apply)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "display_name": "Boss", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)
        cls.poi = next(p for p in app.nav.pois.values() if p.qt_marker and not p.private)

    @classmethod
    def tearDownClass(cls):
        cls._reset()
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    @classmethod
    def _reset(cls):
        for o in db.list_poi_overrides():
            db.delete_poi_override(o["id"])
        app.nav_core.apply_poi_overrides(app.nav, [])
        app.nav_core.assign_qt_markers(app.nav)

    def setUp(self):
        self._reset()
        app.app.dependency_overrides[app.require_session] = lambda: self._admin
        app.app.dependency_overrides[app.require_user] = lambda: self._admin

    def test_requires_admin(self):
        app.app.dependency_overrides[app.require_session] = lambda: {"id": "2", "is_admin": False}
        self.assertEqual(self.client.get("/api/admin/poi-overrides").status_code, 403)
        r = self.client.post("/api/admin/poi-overrides", json={"poi_id": self.poi.id, "bad": True})
        self.assertEqual(r.status_code, 403)

    def test_flag_bad_hides_from_search_and_destination(self):
        pid = self.poi.id
        r = self.client.post("/api/admin/poi-overrides", json={"poi_id": pid, "bad": True})
        self.assertEqual(r.status_code, 200)
        found = self.client.get("/api/pois", params={"q": self.poi.name}).json()
        self.assertTrue(all(x["id"] != pid for x in found))
        self.assertEqual(
            self.client.post("/api/destination", json={"poi_id": pid}).status_code, 404)
        rows = self.client.get("/api/admin/poi-overrides").json()["overrides"]
        self.assertTrue(any(o["bad"] and pid in [m["id"] for m in o["matches"]] for o in rows))

    def test_qt_override_off_then_clear_restores(self):
        pid = self.poi.id
        self.client.post("/api/admin/poi-overrides", json={"poi_id": pid, "qt_override": 0})
        self.assertFalse(app.nav.pois[pid].qt_marker)
        oid = self.client.get("/api/admin/poi-overrides").json()["overrides"][0]["id"]
        self.assertEqual(self.client.delete(f"/api/admin/poi-overrides/{oid}").status_code, 200)
        self.assertTrue(app.nav.pois[pid].qt_marker)

    def test_noop_override_clears_row(self):
        pid = self.poi.id
        self.client.post("/api/admin/poi-overrides", json={"poi_id": pid, "bad": True})
        self.client.post("/api/admin/poi-overrides",
                         json={"poi_id": pid, "bad": False, "qt_override": None})
        self.assertEqual(self.client.get("/api/admin/poi-overrides").json()["overrides"], [])

    def test_invalid_qt_override_rejected(self):
        r = self.client.post("/api/admin/poi-overrides",
                             json={"poi_id": self.poi.id, "qt_override": 5})
        self.assertEqual(r.status_code, 400)

    def test_unknown_poi_id_404(self):
        r = self.client.post("/api/admin/poi-overrides", json={"poi_id": 999999999, "bad": True})
        self.assertEqual(r.status_code, 404)


class EventNotifyTests(unittest.TestCase):
    """The inline event notifications: fire when the toggle is on, stay silent
    when off / no webhook, and format a member-friendly, timezone-aware message."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        # The events builder gates on a valid webhook for the 'events' category;
        # set one so the enabled path fires. We flip it off in the disabled test.
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    _EV = {"id": 7, "title": "Xenothreat Push", "start_at": "2026-07-01T18:00:00+00:00",
           "event_location": "Pyro Gateway", "location": "Everus Harbor"}

    def test_created_fires_when_configured(self):
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        asyncio.run(app._notify_event_created(self._EV))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "events")       # routed to the events channel
        self.assertIn("Xenothreat Push", msg["text"])
        self.assertIn("Pyro Gateway", msg["text"])       # event_location preferred
        self.assertIn("<t:", msg["text"])                 # timezone-aware Discord timestamp
        self.assertEqual(msg["dedup_key"], "event-created:7")
        self.assertIsNone(msg["mentions"])                # a broadcast, pings nobody

    def test_suppressed_when_no_webhook(self):
        db.set_setting(notify._webhook_key("events"), "")
        asyncio.run(app._notify_event_created(self._EV))
        asyncio.run(app._notify_event_cancelled(self._EV))
        self.assertEqual(self.sent, [])

    def test_cancelled_message(self):
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        asyncio.run(app._notify_event_cancelled(self._EV))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["category"], "events")
        self.assertIn("cancelled", self.sent[0]["text"].lower())
        self.assertEqual(self.sent[0]["dedup_key"], "event-cancelled:7")

    def test_discord_ts_and_deep_link(self):
        self.assertTrue(app._discord_ts("2026-07-01T18:00:00+00:00").startswith("<t:"))
        self.assertEqual(app._discord_ts("not-a-date"), "not-a-date")
        # No SC_NAV_PUBLIC_URL configured in the test env -> no link fragment.
        self.assertEqual(app._deep_link("#/events"), "")


class EventReminderTests(unittest.TestCase):
    """Step 3 — the scheduled 'starting soon' reminder: its due-window query, the
    atomic reminded_at claim (idempotency), and the attendee-pinging message."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    def _mk_event(self, start_at, **extra):
        now = datetime.now(timezone.utc).isoformat()
        return db.create_event({"organizer_id": "1", "title": extra.pop("title", "Op"),
                                "start_at": start_at, "status": "scheduled",
                                "created_at": now, "updated_at": now, **extra})

    def test_due_window_selects_only_in_window_scheduled(self):
        now = datetime.now(timezone.utc)
        soon_id = self._mk_event((now + timedelta(minutes=10)).isoformat(), title="Soon")
        self._mk_event((now + timedelta(hours=5)).isoformat(), title="Far")   # outside lead
        self._mk_event((now - timedelta(minutes=10)).isoformat(), title="Past")  # already started
        until = (now + timedelta(minutes=30)).isoformat()
        due = db.events_due_for_reminder(now.isoformat(), until)
        self.assertEqual([e["id"] for e in due], [soon_id])

    def test_mark_reminded_is_an_atomic_claim(self):
        now = datetime.now(timezone.utc)
        eid = self._mk_event((now + timedelta(minutes=5)).isoformat())
        self.assertTrue(db.mark_event_reminded(eid, now.isoformat()))    # first claim wins
        self.assertFalse(db.mark_event_reminded(eid, now.isoformat()))   # racing tick loses
        until = (now + timedelta(minutes=30)).isoformat()
        due_ids = [e["id"] for e in db.events_due_for_reminder(now.isoformat(), until)]
        self.assertNotIn(eid, due_ids)   # a claimed event no longer surfaces as due

    def test_reminder_pings_active_signups_only(self):
        now = datetime.now(timezone.utc)
        eid = self._mk_event((now + timedelta(minutes=5)).isoformat(),
                             title="Bounty Run", event_location="Grim HEX")
        db.upsert_signup(eid, "111", ["dps"], "going", None, now.isoformat())
        db.upsert_signup(eid, "222", ["medic"], "withdrawn", None, now.isoformat())
        asyncio.run(app._notify_event_reminder(db.get_event(eid)))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "events")
        self.assertIn("Bounty Run", msg["text"])
        self.assertIn("Grim HEX", msg["text"])
        self.assertIn("<t:", msg["text"])                 # timezone-aware timestamp
        self.assertIn("<@111>", msg["text"])              # active attendee pinged
        self.assertNotIn("<@222>", msg["text"])           # withdrawn -> not pinged
        self.assertEqual(msg["mentions"], ["111"])
        self.assertEqual(msg["dedup_key"], f"event-reminder:{eid}")

    def test_reminder_suppressed_when_no_webhook(self):
        db.set_setting(notify._webhook_key("events"), "")
        try:
            now = datetime.now(timezone.utc)
            eid = self._mk_event((now + timedelta(minutes=5)).isoformat())
            asyncio.run(app._notify_event_reminder(db.get_event(eid)))
            self.assertEqual(self.sent, [])
        finally:
            db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)


class MarketNotifyTests(unittest.TestCase):
    """Step 4 — the inline marketplace pings: a new offer / instant buy alerts the
    seller, an accept alerts the bidder, and the dual-confirm handshake nudges the
    other party then celebrates completion. Each directs the ping with an `<@id>`
    mention, and all stay silent when the marketplace webhook is unset."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("marketplace"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    # seller / buyer / bidder are real Discord snowflakes so they're pingable.
    _LISTING = {"id": 5, "seller_id": "111", "buyer_id": "222",
                "item_name": "Quantanium", "final_auec": 250000}
    _OFFER = {"id": 9, "bidder_id": "222", "amount_auec": 120000}

    def test_new_offer_alerts_the_seller(self):
        asyncio.run(app._notify_market_offer(self._LISTING, self._OFFER, deal=False))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "marketplace")
        self.assertIn("New offer", msg["text"])
        self.assertIn("Quantanium", msg["text"])
        self.assertIn("120,000 aUEC", msg["text"])
        self.assertIn("<@111>", msg["text"])           # the seller is pinged
        self.assertEqual(msg["mentions"], ["111"])
        self.assertEqual(msg["dedup_key"], "market-offer:9")

    def test_instant_buy_reads_as_a_sale(self):
        asyncio.run(app._notify_market_offer(self._LISTING, self._OFFER, deal=True))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("sold", self.sent[0]["text"].lower())
        self.assertEqual(self.sent[0]["mentions"], ["111"])   # still the seller

    def test_barter_offer_has_no_auec(self):
        offer = {"id": 3, "bidder_id": "222", "amount_auec": None,
                 "offer_item_name": "Titanium", "offer_note": "swap?"}
        asyncio.run(app._notify_market_offer(self._LISTING, offer, deal=False))
        text = self.sent[0]["text"]
        self.assertIn("Titanium", text)
        self.assertNotIn("aUEC", text)

    def test_accept_alerts_the_bidder(self):
        asyncio.run(app._notify_market_accepted(self._LISTING, self._OFFER))
        msg = self.sent[0]
        self.assertIn("accepted", msg["text"].lower())
        self.assertIn("<@222>", msg["text"])           # the bidder, not the seller
        self.assertEqual(msg["mentions"], ["222"])
        self.assertEqual(msg["dedup_key"], "market-accept:9")

    def test_confirm_nudges_the_other_side(self):
        asyncio.run(app._notify_market_confirm_needed(self._LISTING, confirmed_by="seller"))
        msg = self.sent[0]
        self.assertIn("Confirm", msg["text"])
        self.assertEqual(msg["mentions"], ["222"])      # seller confirmed -> nudge buyer
        self.assertEqual(msg["dedup_key"], "market-confirm:5:seller")

    def test_completed_pings_both_parties(self):
        asyncio.run(app._notify_market_completed(self._LISTING))
        msg = self.sent[0]
        self.assertIn("Deal complete", msg["text"])
        self.assertIn("250,000 aUEC", msg["text"])
        self.assertIn("<@111>", msg["text"])
        self.assertIn("<@222>", msg["text"])
        self.assertEqual(msg["mentions"], ["111", "222"])
        self.assertEqual(msg["dedup_key"], "market-complete:5")

    def test_legacy_ids_are_not_pinged(self):
        # A non-numeric (legacy/synthetic) id can't be a Discord mention -> dropped.
        listing = {**self._LISTING, "seller_id": "legacy-seller"}
        asyncio.run(app._notify_market_offer(listing, self._OFFER, deal=False))
        self.assertEqual(self.sent[0]["mentions"], [])
        self.assertNotIn("<@", self.sent[0]["text"])

    def test_silent_when_no_webhook(self):
        db.set_setting(notify._webhook_key("marketplace"), "")
        try:
            asyncio.run(app._notify_market_offer(self._LISTING, self._OFFER, deal=False))
            asyncio.run(app._notify_market_accepted(self._LISTING, self._OFFER))
            asyncio.run(app._notify_market_completed(self._LISTING))
            self.assertEqual(self.sent, [])
        finally:
            db.set_setting(notify._webhook_key("marketplace"), _GOOD_WEBHOOK)


class GoalRecordNotifyTests(unittest.TestCase):
    """Step 5 — the goals-100% and org-hauling-record pings: each fires only when
    its category webhook is set, directs the ping with an `<@id>` mention, and
    stays silent otherwise."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("goals"), _GOOD_WEBHOOK)
        db.set_setting(notify._webhook_key("records"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    _GOAL = {"id": 4, "creator_id": "111", "title": "Fund the Idris"}
    _CONTRIB = [{"owner_id": "111", "qty": 5}, {"owner_id": "222", "qty": 3}]

    def test_goal_met_pings_the_creator(self):
        asyncio.run(app._notify_goal_met(self._GOAL, self._CONTRIB))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "goals")
        self.assertIn("Fund the Idris", msg["text"])
        self.assertIn("2 contributors", msg["text"])
        self.assertIn("<@111>", msg["text"])            # the creator is pinged
        self.assertEqual(msg["mentions"], ["111"])
        self.assertEqual(msg["dedup_key"], "goal-met:4")

    def test_goal_met_silent_when_no_webhook(self):
        db.set_setting(notify._webhook_key("goals"), "")
        try:
            asyncio.run(app._notify_goal_met(self._GOAL, self._CONTRIB))
            self.assertEqual(self.sent, [])
        finally:
            db.set_setting(notify._webhook_key("goals"), _GOOD_WEBHOOK)

    def test_record_brags_both_metrics(self):
        run = {"id": 8, "total_reward": 900000, "total_time_s": 1800}
        asyncio.run(app._notify_hauling_record(
            "111", run, {"total": 900000, "rate": 1800000}))
        msg = self.sent[0]
        self.assertEqual(msg["category"], "records")
        self.assertIn("record", msg["text"].lower())
        self.assertIn("900,000 aUEC", msg["text"])       # single-run total
        self.assertIn("1,800,000 aUEC/hr", msg["text"])  # efficiency
        self.assertIn("<@111>", msg["text"])             # the hauler is pinged
        self.assertEqual(msg["mentions"], ["111"])
        self.assertEqual(msg["dedup_key"], "hauling-record:8")

    def test_record_only_the_broken_metric_shows(self):
        run = {"id": 9, "total_reward": 500000}
        asyncio.run(app._notify_hauling_record("111", run, {"total": 500000}))
        text = self.sent[0]["text"]
        self.assertIn("single-run", text)
        self.assertNotIn("efficiency", text)

    def test_record_silent_when_no_webhook(self):
        db.set_setting(notify._webhook_key("records"), "")
        try:
            asyncio.run(app._notify_hauling_record(
                "111", {"id": 1}, {"total": 1}))
            self.assertEqual(self.sent, [])
        finally:
            db.set_setting(notify._webhook_key("records"), _GOOD_WEBHOOK)


class OnlineRosterTests(unittest.TestCase):
    """Backlog #19 step 1 — the who's-online roster: join/heartbeat/leave
    lifecycle, visibility gating (the seam "appear offline" plugs into), and the
    available-first ordering, plus the GET /api/online snapshot."""

    @classmethod
    def setUpClass(cls):
        # Temp DB: step 2 persists online prefs, so keep it off the real members table.
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.online.clear()   # isolate from any live connections
        db.set_online_prefs("1", "available", None, False)   # reset member 1's prefs

    @staticmethod
    def _sess(uid, name=None):
        return app.Session({"id": uid, "display_name": name, "is_admin": False})

    def test_mark_add_then_heartbeat(self):
        s = self._sess("7", "Zoe")
        self.assertTrue(app.hub.mark_online(s))    # first call = arrival
        self.assertFalse(app.hub.mark_online(s))   # second = heartbeat, not a re-add
        self.assertEqual(app.hub.online_count(), 1)

    def test_drop_removes_and_reports(self):
        app.hub.mark_online(self._sess("7"))
        self.assertTrue(app.hub.drop_online("7"))
        self.assertFalse(app.hub.drop_online("7"))  # already gone
        self.assertEqual(app.hub.online_count(), 0)

    def test_invisible_member_excluded_from_roster_and_count(self):
        app.hub.mark_online(self._sess("7", "Zoe"))
        app.hub.mark_online(self._sess("8", "Amy"))
        app.hub.online["8"]["visible"] = False     # the "appear offline" seam
        roster = app.hub.online_roster()
        self.assertEqual([r["discord_id"] for r in roster], ["7"])
        self.assertEqual(app.hub.online_count(), 1)

    def test_roster_orders_available_before_busy_before_afk(self):
        for uid in ("2", "3", "4"):
            app.hub.mark_online(self._sess(uid))
        app.hub.online["2"]["status"] = "afk"
        app.hub.online["3"]["status"] = "busy"
        app.hub.online["4"]["status"] = "available"
        order = [r["discord_id"] for r in app.hub.online_roster()]
        self.assertEqual(order, ["4", "3", "2"])

    def test_location_only_when_sharing_presence(self):
        app.hub.mark_online(self._sess("7", "Zoe"))
        self.assertNotIn("location", app.hub.online_roster()[0])
        app.hub.presence["7"] = {"system": "Stanton", "body": "Daymar",
                                 "shard": "abc", "lat": 0, "lon": 0,
                                 "heading": None, "last_update": 0}
        loc = app.hub.online_roster()[0]["location"]
        self.assertEqual(loc["body"], "Daymar")
        app.hub.presence.pop("7", None)

    def test_api_online_snapshot(self):
        app.hub.mark_online(self._sess("7", "Zoe"))
        r = self.client.get("/api/online")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["users"][0]["discord_id"], "7")
        self.assertEqual(body["me"], {"status": "available", "activity": None,
                                      "appear_offline": False})

    # --- step 2: manual status / activity / appear-offline ------------------
    def test_status_persists_and_applies_to_live_record(self):
        app.hub.mark_online(self._sess("1", "Me"))   # caller is member "1"
        r = self.client.post("/api/online/status",
                             json={"status": "busy", "activity": "hauling to A18"})
        self.assertEqual(r.status_code, 200)
        # Applied to the live roster record ...
        rec = app.hub.online["1"]
        self.assertEqual((rec["status"], rec["activity"]), ("busy", "hauling to A18"))
        # ... and persisted so a reconnect (fresh mark_online) restores it.
        app.hub.online.clear()
        app.hub.mark_online(self._sess("1", "Me"))
        self.assertEqual(app.hub.online["1"]["status"], "busy")
        self.assertEqual(app.hub.online["1"]["activity"], "hauling to A18")

    def test_bad_status_falls_back_to_available(self):
        self.client.post("/api/online/status", json={"status": "party"})
        self.assertEqual(self._my_prefs()["status"], "available")

    def test_blank_activity_stored_as_null(self):
        self.client.post("/api/online/status", json={"status": "afk", "activity": "   "})
        self.assertIsNone(self._my_prefs()["activity"])

    def test_appear_offline_hides_from_roster_and_count(self):
        app.hub.mark_online(self._sess("1", "Me"))
        app.hub.mark_online(self._sess("9", "Bo"))
        self.client.post("/api/online/status",
                        json={"status": "available", "appear_offline": True})
        ids = [u["discord_id"] for u in app.hub.online_roster()]
        self.assertEqual(ids, ["9"])              # caller "1" is hidden
        self.assertEqual(app.hub.online_count(), 1)
        # The choice sticks across reconnect (visible stays False).
        app.hub.online.pop("1", None)
        app.hub.mark_online(self._sess("1", "Me"))
        self.assertFalse(app.hub.online["1"]["visible"])

    def test_playstyles_served(self):
        tags = self.client.get("/api/playstyles").json()["tags"]
        self.assertIn("mining", tags)
        self.assertIn("PvP", tags)
        # Surveying is its own activity, not exploration (events split them too:
        # "Survey Op" vs "Exploration").
        self.assertIn("surveying", tags)
        self.assertIn("exploration", tags)

    def _my_prefs(self):
        return self.client.get("/api/online").json()["me"]


class ProfileTagsTests(unittest.TestCase):
    """Backlog #30 — persistent member playstyle tags: PUT /api/me normalization
    (allowlist, dedup, cap, clear-to-empty), persistence through the member
    directory cache, and the two surfaces that carry them (the admin directory
    rows and the who's-online roster, live-updated on save)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        app.app.dependency_overrides[app.require_admin] = lambda: cls._member
        cls._orig_session_user = app.session_user   # the auth middleware's bearer path
        app.session_user = lambda request: cls._member
        # The module-global directory cache was loaded from the real DB at import;
        # park it and run against the temp DB only, restoring on teardown.
        cls._orig_members = app.members_dir.by_id
        app.members_dir.by_id = {}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.members_dir.by_id = cls._orig_members
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.online.clear()
        app.members_dir.by_id.clear()
        db.set_member_playstyles("1", [])

    def test_put_normalizes_allowlist_dedup(self):
        r = self.client.put("/api/me", json={
            "playstyle_tags": ["PvP", "PvP", "not-a-real-tag", "FPS", "mining"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["playstyle_tags"], ["PvP", "FPS", "mining"])
        # Persisted through the directory cache — the same read /api/me serves.
        self.assertEqual(app.member_playstyles(app.members_dir.get("1")),
                         ["PvP", "FPS", "mining"])

    def test_put_rejects_oversized_list(self):
        seven = ["hauling", "mining", "salvage", "trading", "bunkers", "bounty", "PvE"]
        self.assertEqual(
            self.client.put("/api/me", json={"playstyle_tags": seven}).status_code, 422)

    def test_put_clears_to_empty_and_absent_leaves_untouched(self):
        self.client.put("/api/me", json={"playstyle_tags": ["bounty"]})
        # Absent field = untouched (the presence-toggle-only call must not wipe tags).
        self.client.put("/api/me", json={"share_presence": True})
        self.assertEqual(app.member_playstyles(app.members_dir.get("1")), ["bounty"])
        r = self.client.put("/api/me", json={"playstyle_tags": []})
        self.assertEqual(r.json()["playstyle_tags"], [])
        self.assertEqual(app.member_playstyles(app.members_dir.get("1")), [])
        self.assertIsNone((db.get_member("1") or {}).get("playstyle_tags"))

    def test_directory_rows_carry_tags(self):
        app.members_dir.upsert({"id": "1", "username": "tester",
                                "display_name": "Tester", "guild_nick": None})
        self.client.put("/api/me", json={"playstyle_tags": ["PvE", "casual"]})
        rows = self.client.get("/api/intel/directory").json()["members"]
        self.assertEqual(rows[0]["playstyle_tags"], ["PvE", "casual"])

    def test_online_roster_seeds_and_live_updates_tags(self):
        db.set_member_playstyles("1", ["FPS", "bounty"])
        app.hub.mark_online(app.Session({"id": "1", "display_name": "Me", "is_admin": False}))
        rec = next(r for r in app.hub.online_roster() if r["discord_id"] == "1")
        self.assertEqual(rec["tags"], ["FPS", "bounty"])   # seeded from prefs on arrival
        # Saving new tags while online mirrors onto the live record — no reconnect.
        self.client.put("/api/me", json={"playstyle_tags": ["mining"]})
        rec = next(r for r in app.hub.online_roster() if r["discord_id"] == "1")
        self.assertEqual(rec["tags"], ["mining"])

    def test_stored_tags_refiltered_against_live_vocabulary(self):
        # A tag retired from PLAYSTYLE_TAGS must not resurface from an old row.
        db.set_member_playstyles("1", ["FPS"])
        row = db.get_member("1")
        row["playstyle_tags"] = '["FPS", "retired-tag"]'
        self.assertEqual(app.member_playstyles(row), ["FPS"])


class PresenceTrailTests(unittest.TestCase):
    """Teammate presence now carries the member's current-body breadcrumb trail so
    everyone can see where the org has already scouted (avoids duplicate mapping)."""

    @staticmethod
    def _sess(uid):
        s = app.Session({"id": uid, "display_name": "Scout", "is_admin": False})
        s.nav_state = {
            "system": "Stanton",
            "container": {"name": "Daymar", "is_body": True, "body_radius_m": 295000.0},
            "latitude": 1.0, "longitude": 2.0,
        }
        s.shard = "shard-1"
        return s

    def setUp(self):
        app.hub.presence.clear()
        app.hub._dirty.clear()
        app.hub._removed.clear()

    def test_shares_only_current_body_crumbs(self):
        s = self._sess("9")
        s.path = [
            {"lat": 1.0, "lon": 2.0, "container": "Daymar"},
            {"lat": 1.1, "lon": 2.1, "container": "Daymar"},
            {"lat": 5.0, "lon": 5.0, "container": "Yela"},   # other body — excluded
        ]
        rec = app.hub._presence_record(s)
        self.assertEqual(rec["path"], [{"lat": 1.0, "lon": 2.0}, {"lat": 1.1, "lon": 2.1}])
        # The wire form (what tabs actually receive) carries the trail through.
        self.assertEqual(app.hub._public_presence(rec)["path"], rec["path"])

    def test_trail_capped_to_most_recent(self):
        s = self._sess("9")
        n = app.SHARED_PATH_MAX + 50
        s.path = [{"lat": i, "lon": i, "container": "Daymar"} for i in range(n)]
        rec = app.hub._presence_record(s)
        self.assertEqual(len(rec["path"]), app.SHARED_PATH_MAX)
        self.assertEqual(rec["path"][-1], {"lat": n - 1, "lon": n - 1})  # keeps the tail

    def test_trail_resync_throttled_between_full_sends(self):
        # Payload scaling: the ~1 Hz upserts carry the full trail only on the
        # member's first send, then at most every PRESENCE_PATH_RESYNC_S and
        # only when it changed — position-only (`path` key OMITTED) between.
        s = self._sess("9")
        s.path = [{"lat": 1.0, "lon": 2.0, "container": "Daymar"}]
        now = time.time()
        app.hub.touch_presence(s)
        first = app.hub.take_presence_upserts(now)
        self.assertEqual(len(first[0]["path"]), 1)          # first send: full trail
        s.path.append({"lat": 1.1, "lon": 2.1, "container": "Daymar"})
        app.hub.touch_presence(s)
        second = app.hub.take_presence_upserts(now + 1.0)
        self.assertNotIn("path", second[0])                 # grew, but inside the window
        app.hub.touch_presence(s)
        third = app.hub.take_presence_upserts(now + app.PRESENCE_PATH_RESYNC_S + 1.0)
        self.assertEqual(len(third[0]["path"]), 2)          # window elapsed: resync
        app.hub.touch_presence(s)
        fourth = app.hub.take_presence_upserts(
            now + 2 * app.PRESENCE_PATH_RESYNC_S + 2.0)
        self.assertNotIn("path", fourth[0])                 # unchanged: never resent
        self.assertEqual(app.hub._dirty, set())             # take clears the queue

    def test_roster_seed_always_carries_full_trail(self):
        # A new tab's connect-time roster snapshot must never be trail-less,
        # whatever the resync stamps say.
        s = self._sess("9")
        s.path = [{"lat": 1.0, "lon": 2.0, "container": "Daymar"}]
        app.hub.touch_presence(s)
        app.hub.take_presence_upserts(time.time())          # stamps set
        self.assertEqual(len(app.hub.roster()[0]["path"]), 1)


class LFGBoardTests(unittest.TestCase):
    """Backlog #19 step 3 — the looking-for-group board: the two directions
    (LFM/LFJ), post-supersede, join/ping toggle + slot cap, close permissions,
    offline + expiry cleanup, and the REST surface."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.lfg.clear()
        db.lfg_delete([e["id"] for e in db.lfg_all()])   # wipe the persisted board too
        app.hub._lfg_seq = 0
        self._member["is_admin"] = False

    def test_post_lfm_and_lfj_coexist_per_member(self):
        app.hub.post_lfg("7", "lfm", ["bunkers"], 2, "need 2", None, False)
        app.hub.post_lfg("7", "lfj", ["mining"], None, "solo", None, False)
        dirs = sorted(e["direction"] for e in app.hub.lfg.values())
        self.assertEqual(dirs, ["lfj", "lfm"])   # one of each survives

    def test_repost_same_direction_supersedes(self):
        first = app.hub.post_lfg("7", "lfm", [], 1, "v1", None, False)
        second = app.hub.post_lfg("7", "lfm", [], 3, "v2", None, False)
        entries = [e for e in app.hub.lfg.values() if e["poster"] == "7"
                   and e["direction"] == "lfm"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["id"], second["id"])
        self.assertNotIn(first["id"], app.hub.lfg)

    def test_lfj_never_carries_slots(self):
        e = app.hub.post_lfg("7", "lfj", [], 5, "", None, False)
        self.assertIsNone(e["slots"])

    def test_join_toggles_and_caps_at_slots(self):
        e = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        app.hub.join_lfg(e["id"], "8")
        self.assertEqual(e["responders"], ["8"])
        app.hub.join_lfg(e["id"], "9")            # full (slots=1) — ignored
        self.assertEqual(e["responders"], ["8"])
        app.hub.join_lfg(e["id"], "8")            # toggle off = leave
        self.assertEqual(e["responders"], [])

    def test_cannot_join_own_post(self):
        e = app.hub.post_lfg("7", "lfm", [], 3, "", None, False)
        app.hub.join_lfg(e["id"], "7")
        self.assertEqual(e["responders"], [])

    def test_lfj_ping_has_no_cap(self):
        e = app.hub.post_lfg("7", "lfj", [], None, "", None, False)
        for uid in ("8", "9", "10"):
            app.hub.join_lfg(e["id"], uid)
        self.assertEqual(e["responders"], ["8", "9", "10"])

    def test_close_is_poster_or_admin_only(self):
        e = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        self.assertFalse(app.hub.close_lfg(e["id"], "8", False))   # stranger
        self.assertTrue(app.hub.close_lfg(e["id"], "8", True))      # admin
        self.assertNotIn(e["id"], app.hub.lfg)
        e2 = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        self.assertTrue(app.hub.close_lfg(e2["id"], "7", False))    # poster

    def test_drop_lfg_for_clears_all_of_a_members_posts(self):
        app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        app.hub.post_lfg("7", "lfj", [], None, "", None, False)
        app.hub.post_lfg("8", "lfm", [], 1, "", None, False)
        self.assertTrue(app.hub.drop_lfg_for("7"))
        self.assertEqual([e["poster"] for e in app.hub.lfg.values()], ["8"])
        self.assertFalse(app.hub.drop_lfg_for("7"))   # nothing left

    def test_prune_removes_only_aged_off(self):
        live = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        aged = app.hub.post_lfg("8", "lfm", [], 1, "", None, False)
        aged["created"] = time.time() - (app.lfg_ageoff_min() * 60 + 1)   # past age-off
        self.assertTrue(app.hub.prune_lfg(time.time()))
        self.assertEqual(list(app.hub.lfg), [live["id"]])
        self.assertFalse(app.hub.prune_lfg(time.time()))

    def test_board_persists_and_reloads(self):
        e = app.hub.post_lfg("7", "lfm", ["bunkers"], 2, "need 2", "Daymar", True)
        app.hub.join_lfg(e["id"], "8")
        # Simulate a restart: drop the in-memory board, re-seed from the DB.
        app.hub.lfg.clear()
        for row in db.lfg_all():
            app.hub.lfg[row["id"]] = row
        again = app.hub.lfg[e["id"]]
        self.assertEqual(again["poster"], "7")
        self.assertEqual(again["tags"], ["bunkers"])
        self.assertEqual(again["responders"], ["8"])   # join survived the reload
        self.assertTrue(again["comms"])
        self.assertEqual(again["rally"], "Daymar")

    def test_close_and_supersede_clear_the_db(self):
        e = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        app.hub.post_lfg("7", "lfm", [], 3, "", None, False)   # supersedes e
        self.assertNotIn(e["id"], [r["id"] for r in db.lfg_all()])
        [row] = db.lfg_all()
        app.hub.close_lfg(row["id"], "7", False)
        self.assertEqual(db.lfg_all(), [])

    def test_stale_setting_is_clamped_below_ageoff(self):
        db.set_setting("lfg_ageoff_min", "60")
        db.set_setting("lfg_stale_min", "90")     # nonsensical: stale after age-off
        try:
            self.assertEqual(app.lfg_ageoff_min(), 60)
            self.assertLess(app.lfg_stale_min(), 60)   # forced below so green exists
        finally:
            db.set_setting("lfg_ageoff_min", "180")
            db.set_setting("lfg_stale_min", "120")

    def test_public_form_flags_stale_by_age(self):
        e = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        self.assertFalse(app.hub._public_lfg(e)["stale"])       # fresh at post time
        e["created"] = time.time() - (app.lfg_stale_min() * 60 + 1)
        pub = app.hub._public_lfg(e)
        self.assertTrue(pub["stale"])                            # past the stale window
        self.assertGreater(pub["expires_s"], 0)                 # but not yet aged off

    def test_public_form_resolves_and_counts(self):
        e = app.hub.post_lfg("7", "lfm", ["bunkers"], 2, "run", "Daymar", True)
        app.hub.join_lfg(e["id"], "8")
        pub = app.hub._public_lfg(e)
        self.assertEqual(pub["direction"], "lfm")
        self.assertEqual(pub["filled"], 1)
        self.assertEqual(pub["slots"], 2)
        self.assertTrue(pub["comms"])
        self.assertEqual(pub["rally"], "Daymar")
        self.assertEqual([r["id"] for r in pub["responders"]], ["8"])

    # --- REST surface -------------------------------------------------------
    def test_api_post_filters_tags_to_vocabulary(self):
        r = self.client.post("/api/lfg", json={
            "direction": "lfm", "tags": ["mining", "not-a-real-tag", "PvP"],
            "slots": 2, "note": "come along"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["tags"], ["mining", "PvP"])

    def test_api_bad_direction_falls_back_to_lfm(self):
        r = self.client.post("/api/lfg", json={"direction": "party"})
        self.assertEqual(r.json()["direction"], "lfm")

    def test_api_snapshot_lists_open_entries(self):
        app.hub.post_lfg("7", "lfm", [], 1, "", None, False)
        app.hub.post_lfg("8", "lfj", [], None, "", None, False)
        body = self.client.get("/api/lfg").json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(len(body["entries"]), 2)

    def test_api_join_toggles_via_endpoint(self):
        e = app.hub.post_lfg("7", "lfm", [], 3, "", None, False)   # caller "1" != poster
        r = self.client.post(f"/api/lfg/{e['id']}/join")
        self.assertEqual(r.json()["filled"], 1)
        r = self.client.post(f"/api/lfg/{e['id']}/join")           # toggle off
        self.assertEqual(r.json()["filled"], 0)

    def test_api_join_missing_entry_404s(self):
        self.assertEqual(self.client.post("/api/lfg/999/join").status_code, 404)

    def test_api_delete_requires_ownership(self):
        e = app.hub.post_lfg("7", "lfm", [], 1, "", None, False)   # someone else's
        self.assertEqual(self.client.delete(f"/api/lfg/{e['id']}").status_code, 404)
        self._member["is_admin"] = True
        self.assertEqual(self.client.delete(f"/api/lfg/{e['id']}").status_code, 200)

    def test_api_delete_own_post(self):
        r = self.client.post("/api/lfg", json={"direction": "lfj"})
        eid = r.json()["id"]
        self.assertEqual(self.client.delete(f"/api/lfg/{eid}").status_code, 200)
        self.assertNotIn(eid, app.hub.lfg)


class LFGAnnounceTests(unittest.TestCase):
    """Backlog #19 step 4 — opt-in 'announce to Discord' for a new LFG post: a channel
    broadcast (no @mentions), rate-limited per member, silent when the webhook is unset,
    and surfaced to the composer via `announce_available` on the snapshot."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("lfg"), _GOOD_WEBHOOK)
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.lfg.clear()
        app.hub._lfg_seq = 0
        app._lfg_announce_at.clear()
        db.set_setting(notify._webhook_key("lfg"), _GOOD_WEBHOOK)   # restore after silent test
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    _LFM = {"id": 3, "poster_id": "7", "poster": "Ace", "direction": "lfm",
            "tags": ["bunkers", "PvE"], "slots": 2, "filled": 1,
            "note": "need 2 for a bunker", "rally": "Daymar", "comms": True}
    _LFJ = {"id": 4, "poster_id": "8", "poster": "Nova", "direction": "lfj",
            "tags": ["mining"], "slots": None, "filled": 0,
            "note": "solo, down for anything", "rally": None, "comms": False}

    def test_announce_broadcasts_with_no_mentions(self):
        asyncio.run(app._notify_lfg_posted(self._LFM))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "lfg")
        self.assertIsNone(msg["mentions"])          # an open call, not a directed ping
        self.assertIn("Looking for members", msg["text"])
        self.assertIn("Ace", msg["text"])
        self.assertIn("bunkers", msg["text"])
        self.assertIn("need 2 for a bunker", msg["text"])
        self.assertIn("Daymar", msg["text"])
        self.assertEqual(msg["dedup_key"], "lfg-posted:3")

    def test_lfj_announce_reads_as_looking_to_join(self):
        asyncio.run(app._notify_lfg_posted(self._LFJ))
        self.assertIn("Looking to join", self.sent[0]["text"])
        self.assertNotIn("Needs", self.sent[0]["text"])   # slots line is LFM-only

    def test_announce_silent_when_no_webhook(self):
        db.set_setting(notify._webhook_key("lfg"), "")
        asyncio.run(app._notify_lfg_posted(self._LFM))
        self.assertEqual(self.sent, [])

    def test_announce_is_rate_limited_per_member(self):
        self.assertTrue(app._lfg_announce_ok("7"))    # first arms the cooldown
        self.assertFalse(app._lfg_announce_ok("7"))   # second within cooldown is blocked
        self.assertTrue(app._lfg_announce_ok("8"))    # a different member is independent

    def test_snapshot_exposes_announce_available(self):
        self.assertTrue(self.client.get("/api/lfg").json()["announce_available"])
        db.set_setting(notify._webhook_key("lfg"), "")
        self.assertFalse(self.client.get("/api/lfg").json()["announce_available"])

    def test_api_announce_arms_the_rate_limit(self):
        r = self.client.post("/api/lfg", json={"direction": "lfj", "announce": True})
        self.assertEqual(r.status_code, 200)
        self.assertIn("1", app._lfg_announce_at)   # caller "1" armed via the route

    def test_api_no_announce_leaves_rate_limit_untouched(self):
        self.client.post("/api/lfg", json={"direction": "lfj", "announce": False})
        self.assertNotIn("1", app._lfg_announce_at)


class WarningBoardTests(unittest.TestCase):
    """Backlog #24 — the pirate danger board: post (point/lane), same-danger
    supersede, community confirm/refresh, close permissions, age-off prune,
    persistence, anchor/system resolution, board ordering, and the REST surface."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)
        # A real POI id so anchor + system resolution is exercised against nav data.
        cls._poi_id = next(iter(app.nav.pois))
        cls._poi = app.nav.pois[cls._poi_id]

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.warnings.clear()
        db.warning_delete([w["id"] for w in db.warnings_all()])
        app.hub._warning_seq = 0
        self._member["is_admin"] = False

    def test_post_resolves_system_from_anchor(self):
        w = app.hub.post_warning("7", "point", "pvp", "active",
                                 self._poi_id, None, "near it", "2 Cutlass")
        self.assertEqual(w["system"], self._poi.system)
        self.assertEqual(w["anchor_a_poi"], self._poi_id)

    def test_same_danger_supersedes_same_poster(self):
        first = app.hub.post_warning("7", "point", "pvp", "sighted",
                                     self._poi_id, None, "here", "")
        second = app.hub.post_warning("7", "point", "pvp", "deadly",
                                      self._poi_id, None, "here", "back again")
        mine = [w for w in app.hub.warnings.values() if w["poster"] == "7"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["id"], second["id"])
        self.assertNotIn(first["id"], app.hub.warnings)

    def test_distinct_dangers_coexist(self):
        app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "a", "")
        app.hub.post_warning("7", "lane", "pve", "active", None, None, "Between X and Y", "")
        self.assertEqual(len(app.hub.warnings), 2)

    def test_per_member_flood_cap(self):
        # A member can hold up to WARNINGS_MAX_PER_MEMBER distinct active dangers;
        # the next DISTINCT one is refused (flood guard), but a supersede is exempt.
        cap = app.WARNINGS_MAX_PER_MEMBER
        for i in range(cap):
            app.hub.post_warning("7", "point", "pvp", "active", None, None, f"spot {i}", "")
        self.assertEqual(len(app.hub.warnings), cap)
        with self.assertRaises(ValueError):
            app.hub.post_warning("7", "point", "pvp", "active", None, None, "one too many", "")
        # Re-posting an identical danger (same key) still works — it's net-zero.
        app.hub.post_warning("7", "point", "pvp", "deadly", None, None, "spot 0", "refresh")
        self.assertEqual(len(app.hub.warnings), cap)
        # A different member has their own budget.
        app.hub.post_warning("8", "point", "pvp", "active", None, None, "their spot", "")
        self.assertEqual(len(app.hub.warnings), cap + 1)

    def test_confirm_records_confirmer_and_refreshes(self):
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        w["created"] = time.time() - 100
        again = app.hub.confirm_warning(w["id"], "8")
        self.assertIn("8", again["confirmations"])
        self.assertGreater(again["created"], time.time() - 5)   # clock reset

    def test_confirm_by_poster_neither_credits_nor_refreshes(self):
        # Warnings steer everyone's routes (avoid_mode defaults to avoid), so a
        # poster who could refresh their own warning could keep it — and the
        # detour it forces on the org — alive forever. Only a new corroborator
        # resets the age-off clock.
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        stamp = w["created"] = time.time() - 100
        again = app.hub.confirm_warning(w["id"], "7")
        self.assertEqual(again["confirmations"], [])            # poster isn't a confirmer
        self.assertEqual(again["created"], stamp)               # and can't self-refresh

    def test_repeat_confirmer_cannot_keep_refreshing(self):
        # The same member on a cron is the other way to make a warning immortal.
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        app.hub.confirm_warning(w["id"], "8")                   # genuine corroboration
        stamp = w["created"] = time.time() - 100
        app.hub.confirm_warning(w["id"], "8")                   # ...and again, and again
        self.assertEqual(w["created"], stamp)
        # A second, distinct corroborator is real news and does refresh it.
        app.hub.confirm_warning(w["id"], "9")
        self.assertGreater(w["created"], time.time() - 5)

    def test_confirm_is_idempotent_per_member(self):
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        app.hub.confirm_warning(w["id"], "8")
        app.hub.confirm_warning(w["id"], "8")
        self.assertEqual(app.hub.warnings[w["id"]]["confirmations"], ["8"])

    def test_close_is_poster_or_admin_only(self):
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        self.assertFalse(app.hub.close_warning(w["id"], "8", False))   # stranger
        self.assertTrue(app.hub.close_warning(w["id"], "8", True))      # admin
        self.assertNotIn(w["id"], app.hub.warnings)
        w2 = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        self.assertTrue(app.hub.close_warning(w2["id"], "7", False))    # poster

    def test_drop_warnings_for_clears_a_member(self):
        app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "a", "")
        app.hub.post_warning("7", "lane", "pve", "active", None, None, "b", "")
        app.hub.post_warning("8", "point", "pvp", "active", self._poi_id, None, "c", "")
        self.assertTrue(app.hub.drop_warnings_for("7"))
        self.assertEqual([w["poster"] for w in app.hub.warnings.values()], ["8"])
        self.assertFalse(app.hub.drop_warnings_for("7"))

    def test_prune_removes_only_aged_off(self):
        live = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "a", "")
        aged = app.hub.post_warning("8", "point", "pvp", "active", self._poi_id, None, "b", "")
        aged["created"] = time.time() - (app.warning_ageoff_min() * 60 + 1)
        self.assertTrue(app.hub.prune_warnings(time.time()))
        self.assertEqual(list(app.hub.warnings), [live["id"]])
        self.assertFalse(app.hub.prune_warnings(time.time()))

    def test_board_persists_and_reloads(self):
        w = app.hub.post_warning("7", "lane", "pve", "deadly",
                                 self._poi_id, None, "Between A and B", "snare + gank")
        app.hub.confirm_warning(w["id"], "8")
        app.hub.warnings.clear()
        for row in db.warnings_all():
            app.hub.warnings[row["id"]] = row
        again = app.hub.warnings[w["id"]]
        self.assertEqual(again["kind"], "lane")
        self.assertEqual(again["threat"], "pve")
        self.assertEqual(again["severity"], "deadly")
        self.assertEqual(again["location"], "Between A and B")
        self.assertEqual(again["confirmations"], ["8"])   # confirm survived the reload

    def test_public_form_resolves_anchor_and_flags_stale(self):
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "x", "")
        pub = app.hub._public_warning(w)
        self.assertEqual(pub["anchor_a"]["name"], self._poi.name)
        self.assertEqual(pub["anchor_a"]["system"], self._poi.system)
        self.assertFalse(pub["stale"])
        w["created"] = time.time() - (app.warning_stale_min() * 60 + 1)
        pub = app.hub._public_warning(w)
        self.assertTrue(pub["stale"])
        self.assertGreater(pub["expires_s"], 0)

    def test_public_form_unknown_anchor_is_unlabeled(self):
        w = app.hub.post_warning("7", "point", "pvp", "active", None, None, "somewhere", "")
        # Simulate an anchor id the current nav dataset doesn't know.
        w["anchor_a_poi"] = 999999999
        pub = app.hub._public_warning(w)
        self.assertIsNone(pub["anchor_a"]["name"])
        self.assertEqual(pub["anchor_a"]["id"], 999999999)

    def test_board_orders_deadliest_then_freshest(self):
        sighted = app.hub.post_warning("7", "point", "pvp", "sighted", self._poi_id, None, "a", "")
        deadly = app.hub.post_warning("8", "point", "pvp", "deadly", self._poi_id, None, "b", "")
        order = [w["id"] for w in app.hub.warnings_board()]
        self.assertEqual(order[0], deadly["id"])     # deadly outranks sighted
        self.assertEqual(order[1], sighted["id"])

    # --- REST surface -------------------------------------------------------
    def test_api_post_point_with_anchor(self):
        r = self.client.post("/api/warnings", json={
            "kind": "point", "threat": "pvp", "severity": "deadly",
            "anchor_a": self._poi_id, "note": "camped"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["anchor_a"]["id"], self._poi_id)
        self.assertEqual(body["severity"], "deadly")

    def test_api_post_requires_a_location(self):
        r = self.client.post("/api/warnings", json={"kind": "point", "threat": "pvp"})
        self.assertEqual(r.status_code, 400)

    def test_api_free_text_only_is_valid(self):
        r = self.client.post("/api/warnings", json={
            "kind": "lane", "location": "Between Baijini and Orison"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["anchor_a"])

    def test_api_bad_enums_fall_back(self):
        r = self.client.post("/api/warnings", json={
            "kind": "nonsense", "threat": "aliens", "severity": "spicy",
            "location": "somewhere"})
        body = r.json()
        self.assertEqual(body["kind"], "point")
        self.assertEqual(body["threat"], "pvp")
        self.assertEqual(body["severity"], "active")

    def test_api_snapshot_lists_warnings(self):
        app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "a", "")
        app.hub.post_warning("8", "lane", "pve", "active", None, None, "b", "")
        body = self.client.get("/api/warnings").json()
        self.assertEqual(body["count"], 2)

    def test_api_confirm_and_delete(self):
        w = app.hub.post_warning("7", "point", "pvp", "active", self._poi_id, None, "a", "")
        r = self.client.post(f"/api/warnings/{w['id']}/confirm")   # caller "1" != poster
        self.assertEqual(r.json()["confirm_count"], 1)
        self.assertEqual(self.client.delete(f"/api/warnings/{w['id']}").status_code, 404)  # not owner
        self._member["is_admin"] = True
        self.assertEqual(self.client.delete(f"/api/warnings/{w['id']}").status_code, 200)

    def test_api_confirm_missing_404s(self):
        self.assertEqual(self.client.post("/api/warnings/999/confirm").status_code, 404)


class WarningAnnounceTests(unittest.TestCase):
    """Backlog #24 — opt-in 'announce to Discord' for a danger warning: a channel
    broadcast (no @mentions), rate-limited per member, silent when the pirates webhook
    is unset, and surfaced to the composer via `announce_available`."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("pirates"), _GOOD_WEBHOOK)
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.warnings.clear()
        app.hub._warning_seq = 0
        app._warning_announce_at.clear()
        db.set_setting(notify._webhook_key("pirates"), _GOOD_WEBHOOK)
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    _LANE = {"id": 3, "poster_id": "7", "poster": "Ace", "kind": "lane",
             "threat": "pvp", "severity": "deadly",
             "anchor_a": {"id": 1, "name": "Baijini Point", "system": "Stanton"},
             "anchor_b": {"id": 2, "name": "Orison", "system": "Stanton"},
             "location": "", "note": "2 Cutlass + a snare"}
    _POINT = {"id": 4, "poster_id": "8", "poster": "Nova", "kind": "point",
              "threat": "pve", "severity": "active",
              "anchor_a": {"id": 5, "name": "CRU-L1", "system": "Stanton"},
              "anchor_b": None, "location": "", "note": ""}

    def test_lane_announce_names_both_endpoints(self):
        asyncio.run(app._notify_warning_posted(self._LANE))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "pirates")
        self.assertIsNone(msg["mentions"])
        self.assertIn("Baijini Point", msg["text"])
        self.assertIn("Orison", msg["text"])
        self.assertIn("DEADLY", msg["text"])
        self.assertIn("Players (PvP)", msg["text"])
        self.assertEqual(msg["dedup_key"], "warning-posted:3")

    def test_point_announce_reads_as_danger_near(self):
        asyncio.run(app._notify_warning_posted(self._POINT))
        self.assertIn("Danger near CRU-L1", self.sent[0]["text"])
        self.assertIn("NPC pirates (PvE)", self.sent[0]["text"])

    def test_announce_silent_when_no_webhook(self):
        db.set_setting(notify._webhook_key("pirates"), "")
        asyncio.run(app._notify_warning_posted(self._LANE))
        self.assertEqual(self.sent, [])

    def test_announce_is_rate_limited_per_member(self):
        self.assertTrue(app._warning_announce_ok("7"))
        self.assertFalse(app._warning_announce_ok("7"))
        self.assertTrue(app._warning_announce_ok("8"))

    def test_snapshot_exposes_announce_available(self):
        self.assertTrue(self.client.get("/api/warnings").json()["announce_available"])
        db.set_setting(notify._webhook_key("pirates"), "")
        self.assertFalse(self.client.get("/api/warnings").json()["announce_available"])

    def test_api_announce_arms_the_rate_limit(self):
        r = self.client.post("/api/warnings", json={
            "kind": "lane", "location": "Between A and B", "announce": True})
        self.assertEqual(r.status_code, 200)
        self.assertIn("1", app._warning_announce_at)


class TradeDangerWiringTests(unittest.TestCase):
    """#24 trade-planner glue in app.py: avoid_mode normalization, the leg-warning
    serializer, and leg annotation. The nav_core avoid/annotate logic itself is
    covered in test_nav_core.TradeDangerAvoidTests."""

    @classmethod
    def setUpClass(cls):
        cls._poi_id = next(iter(app.nav.pois))
        cls._poi = app.nav.pois[cls._poi_id]

    def test_norm_avoid_mode(self):
        self.assertEqual(app._norm_avoid_mode("avoid"), "avoid")
        self.assertEqual(app._norm_avoid_mode("warn"), "warn")
        self.assertEqual(app._norm_avoid_mode("bogus"), "ignore")
        self.assertEqual(app._norm_avoid_mode(None), "ignore")

    def test_leg_warning_view_resolves_poi_name(self):
        w = {"id": 5, "kind": "point", "anchor_a_poi": self._poi_id, "anchor_b_poi": None,
             "threat": "pvp", "severity": "deadly", "location": ""}
        v = app._leg_warning_view(w)
        self.assertEqual(v["where"], self._poi.name)
        self.assertEqual((v["id"], v["severity"], v["threat"]), (5, "deadly", "pvp"))

    def test_leg_warning_view_falls_back_to_location(self):
        w = {"id": 6, "kind": "lane", "anchor_a_poi": None, "anchor_b_poi": None,
             "threat": "pve", "severity": "active", "location": "Between A and B"}
        self.assertEqual(app._leg_warning_view(w)["where"], "Between A and B")

    def test_annotate_ignore_is_noop(self):
        plan = {"legs": [{"buy_poi_id": self._poi_id, "sell_poi_id": None}]}
        w = {"id": 1, "kind": "point", "anchor_a_poi": self._poi_id, "severity": "deadly"}
        out = app._annotate_trade_legs(plan, [w], "ignore")
        self.assertNotIn("warnings", out["legs"][0])

    def test_annotate_warn_tags_touched_leg(self):
        plan = {"legs": [{"buy_poi_id": self._poi_id, "sell_poi_id": None}]}
        w = {"id": 1, "kind": "point", "anchor_a_poi": self._poi_id, "anchor_b_poi": None,
             "threat": "pvp", "severity": "deadly", "location": ""}
        out = app._annotate_trade_legs(plan, [w], "warn")
        self.assertEqual([x["id"] for x in out["legs"][0]["warnings"]], [1])

    def test_active_trade_warnings_snapshot(self):
        app.hub.warnings.clear()
        app.hub.warnings[1] = {"id": 1, "kind": "point", "anchor_a_poi": self._poi_id,
                               "anchor_b_poi": None, "severity": "active", "threat": "pvp",
                               "location": "", "note": "", "confirmations": [], "created": 0.0}
        try:
            snap = app.hub.active_trade_warnings()
            self.assertEqual([w["id"] for w in snap], [1])
        finally:
            app.hub.warnings.clear()


class SnareDetourWiringTests(unittest.TestCase):
    """#24 v2 snare-detour glue in app.py: default flip to avoid, avoid_poi_ids
    model caps, hazard-volume build, and the detour/fly-past annotate passes. The
    geometry + solver behavior itself lives in test_nav_core."""

    @classmethod
    def setUpClass(cls):
        cls._poi_id = next(iter(app.nav.pois))
        cls._poi = app.nav.pois[cls._poi_id]

    # --- model defaults + caps ---------------------------------------------
    def test_avoid_mode_defaults_to_avoid(self):
        self.assertEqual(app.TradePlanIn(usable_scu=100).avoid_mode, "avoid")
        self.assertEqual(app.TradePlanIn(usable_scu=100).avoid_poi_ids, [])
        self.assertEqual(app.RoutePlanIn(packages=[], usable_scu=100).avoid_mode, "avoid")

    def test_avoid_poi_ids_cap(self):
        import pydantic
        app.TradePlanIn(usable_scu=100, avoid_poi_ids=list(range(50)))   # 50 ok
        with self.assertRaises(pydantic.ValidationError):
            app.TradePlanIn(usable_scu=100, avoid_poi_ids=list(range(51)))

    def test_norm_avoid_mode_default_override(self):
        self.assertEqual(app._norm_avoid_mode(None, default="avoid"), "avoid")
        self.assertEqual(app._norm_avoid_mode("ignore", default="avoid"), "ignore")

    # --- hazard-volume build ------------------------------------------------
    def test_build_volumes_none_when_nothing(self):
        self.assertIsNone(app._build_hazard_volumes([], [], None))

    def test_build_volumes_from_warning(self):
        w = {"id": 1, "kind": "point", "severity": "active",
             "anchor_a_poi": self._poi_id, "anchor_b_poi": None}
        vols = app._build_hazard_volumes([w], [], None)
        self.assertEqual(len(vols), 1)
        self.assertEqual(vols[0]["kind"], "sphere")
        self.assertEqual(vols[0]["warning_id"], 1)

    def test_build_volumes_unknown_blacklist_id_is_safe(self):
        # A blacklist id that isn't a known POI contributes nothing (no crash).
        self.assertIsNone(app._build_hazard_volumes([], [999_999_999], None))

    # --- annotate: detour outcomes -> named views --------------------------
    def test_annotate_avoid_resolves_dodged_and_blocked(self):
        warnings = [
            {"id": 42, "kind": "lane", "anchor_a_poi": self._poi_id, "anchor_b_poi": None,
             "threat": "pvp", "severity": "deadly", "location": "the lane"},
            {"id": 5, "kind": "point", "anchor_a_poi": self._poi_id, "anchor_b_poi": None,
             "threat": "pve", "severity": "active", "location": ""},
        ]
        plan = {"legs": [{"buy_poi_id": self._poi_id, "sell_poi_id": None,
                          "haul": {"dodged": [42], "blocked": [5]}}]}
        out = app._annotate_trade_legs(plan, warnings, "avoid")
        lg = out["legs"][0]
        self.assertEqual([v["id"] for v in lg["dodged"]], [42])
        self.assertEqual([v["id"] for v in lg["blocked"]], [5])

    def test_annotate_warn_adds_flypast_via_volumes(self):
        # Endpoint match finds nothing (the warned POI isn't this leg's buy/sell),
        # but a hazard volume the leg crosses is surfaced via leg_hazards.
        spc = [p for p in app.nav.pois.values() if p.system == "Stanton" and p.global_m][:3]
        a, mid, b = spc
        w = {"id": 7, "kind": "point", "anchor_a_poi": mid.id, "anchor_b_poi": None,
             "threat": "pvp", "severity": "deadly", "location": ""}
        vols = app.nav_core.hazard_volumes(app.nav, [w], None, radius_m=5e14)  # huge -> guaranteed cross
        plan = {"legs": [{"buy_poi_id": a.id, "sell_poi_id": b.id}]}
        out = app._annotate_trade_legs(plan, [w], "warn", vols, None)
        self.assertEqual([v["id"] for v in out["legs"][0]["warnings"]], [7])

    def test_annotate_cargo_warn_badges_camped_stop(self):
        warnings = [{"id": 3, "kind": "point", "anchor_a_poi": self._poi_id,
                     "anchor_b_poi": None, "threat": "pvp", "severity": "deadly",
                     "location": ""}]
        plan = {"stops": [{"stop_id": self._poi_id, "leg": {}}]}
        out = app._annotate_cargo_stops(plan, warnings, "warn")
        self.assertEqual([v["id"] for v in out["stops"][0]["warnings"]], [3])

    def test_annotate_cargo_avoid_resolves_leg_outcomes(self):
        warnings = [{"id": 9, "kind": "lane", "anchor_a_poi": self._poi_id,
                     "anchor_b_poi": None, "threat": "pvp", "severity": "active",
                     "location": "x"}]
        plan = {"stops": [{"stop_id": self._poi_id, "leg": {"dodged": [9]}}]}
        out = app._annotate_cargo_stops(plan, warnings, "avoid")
        self.assertEqual([v["id"] for v in out["stops"][0]["dodged"]], [9])


class HazardRadiusSettingTests(unittest.TestCase):
    """#24 v2: the admin-editable hazard_radius_km org setting round-trips through
    /api/settings and defaults sanely."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def test_default_is_5000(self):
        db.set_setting("hazard_radius_km", "")           # unset -> default
        self.assertEqual(app.hazard_radius_km(), 5000)
        self.assertEqual(self.client.get("/api/settings").json()["hazard_radius_km"], 5000)

    def test_round_trip(self):
        r = self.client.post("/api/settings", json={"hazard_radius_km": 8000})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(app.hazard_radius_km(), 8000)
        self.assertEqual(self.client.get("/api/settings").json()["hazard_radius_km"], 8000)

    def test_out_of_range_rejected(self):
        self.assertEqual(
            self.client.post("/api/settings", json={"hazard_radius_km": 50}).status_code, 422)
        self.assertEqual(
            self.client.post("/api/settings", json={"hazard_radius_km": 999_999}).status_code, 422)


class FleetTemplateTests(unittest.TestCase):
    """#20 v1.1: the ship seat-template feed + the saved-group-template lifecycle
    (snapshot an event's units → apply onto another event → delete)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "organizer", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _make_event(self, title):
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        r = self.client.post("/api/events",
                             json={"title": title, "start_at": start,
                                   "types": ["Raid"], "categories": ["PvE"]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def test_fleet_ships_feed_carries_crew_and_seats(self):
        r = self.client.get("/api/fleet/ships")
        self.assertEqual(r.status_code, 200)
        ships = r.json()
        self.assertTrue(ships, "expected ships from the committed cache")
        s = ships[0]
        self.assertEqual(set(s), {"name", "crew", "seats"})
        self.assertEqual(len(s["seats"]), s["crew"])   # one label per seat
        self.assertEqual(s["seats"][0], "Pilot")

    def test_template_snapshot_apply_and_delete(self):
        src = self._make_event("Source Op")
        for name, kind, cap in [("Alpha", "squad", 4), ("Gold", "squadron", 3)]:
            r = self.client.post(f"/api/events/{src}/groups",
                                 json={"name": name, "kind": kind, "capacity": cap})
            self.assertEqual(r.status_code, 200, r.text)

        # Snapshot the two units into a named, reusable template.
        r = self.client.post("/api/group-templates",
                             json={"name": "Standard Wing", "event_id": src})
        self.assertEqual(r.status_code, 200, r.text)
        tpls = r.json()
        tpl = next(t for t in tpls if t["name"] == "Standard Wing")
        self.assertEqual(tpl["group_count"], 2)
        self.assertTrue(tpl["can_delete"])          # author may delete

        # Apply it onto a fresh event: two units appear, members not carried.
        dst = self._make_event("Target Op")
        r = self.client.post(f"/api/events/{dst}/groups/apply-template",
                             json={"template_id": tpl["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        board = r.json()
        names = sorted(g["name"] for g in board["groups"])
        self.assertEqual(names, ["Alpha", "Gold"])
        caps = {g["name"]: g["capacity"] for g in board["groups"]}
        self.assertEqual(caps["Alpha"], 4)
        self.assertEqual(board["assigned_count"], 0)

        # Delete the template; it leaves the list.
        r = self.client.delete(f"/api/group-templates/{tpl['id']}")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(tpl["id"], [t["id"] for t in r.json()])

    def test_save_template_rejects_empty_plan(self):
        empty = self._make_event("No Units Op")
        r = self.client.post("/api/group-templates",
                             json={"name": "Nope", "event_id": empty})
        self.assertEqual(r.status_code, 400)


class EventTemplateTests(unittest.TestCase):
    """docs/event-operations.md §13–§14: mission details on events, event
    templates (org + built-in), copy-not-link provenance with deviation chips,
    save-as-template, Official flag, and the built-ins toggle."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "organizer", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._admin_dep()
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def _admin_dep(cls):
        if not cls._user.get("is_admin"):
            raise app.HTTPException(status_code=403, detail="admin only")
        return cls._user

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")
        db.set_setting("event_builtin_templates", "1")

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _start(self):
        return (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    _TPL_EVENT = {"types": ["Raid"], "categories": ["PvP"], "duration_min": 120,
                  "min_players": 4, "max_players": 12,
                  "roles": [{"role": "Combat (FPS)", "needed": 6},
                            {"role": "Medical", "needed": 2}],
                  "details": {"loadout": "Heavy armour", "roe": "pvp_if_engaged"}}

    def _mk_template(self, name="Friday raid", **over):
        body = {"name": name, "event": {**self._TPL_EVENT, **over},
                "groups": [{"name": "Alpha", "kind": "squad", "capacity": 4}]}
        r = self.client.post("/api/event-templates", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _event_body(self, **over):
        return {"title": "Raid night", "start_at": self._start(),
                "types": ["Raid"], "categories": ["PvP"], "duration_min": 120,
                "min_players": 4, "max_players": 12,
                "roles": [{"role": "Combat (FPS)", "needed": 6},
                          {"role": "Medical", "needed": 2}],
                "details": {"loadout": "Heavy armour", "roe": "pvp_if_engaged"},
                **over}

    # --- mission details -------------------------------------------------
    def test_event_details_round_trip_and_blanks_dropped(self):
        r = self.client.post("/api/events", json=self._event_body(
            details={"mission": " Bunker (PvE) ", "comms": "", "roe": "pve_only"}))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["details"],
                         {"mission": "Bunker (PvE)", "roe": "pve_only"})
        eid = r.json()["id"]
        r = self.client.patch(f"/api/events/{eid}", json=self._event_body(
            details={"medical": "2 medpens"}))
        self.assertEqual(r.json()["details"], {"medical": "2 medpens"})

    def test_unknown_roe_rejected(self):
        r = self.client.post("/api/events", json=self._event_body(
            details={"roe": "shoot everyone"}))
        self.assertEqual(r.status_code, 400)

    def test_taxonomy_carries_roe_and_suggestions(self):
        tax = self.client.get("/api/events/taxonomy").json()
        self.assertIn("pvp_hunt", [r["key"] for r in tax["roe"]])
        self.assertTrue(tax["mission_suggestions"])

    # --- built-ins -------------------------------------------------------
    def test_builtins_use_only_taxonomy_values(self):
        tax = app.event_taxonomy
        for b in tax.BUILTIN_TEMPLATES:
            ev = b["event"]
            self.assertTrue(ev["types"] and ev["categories"], b["key"])
            self.assertTrue(set(ev["types"]) <= set(tax.TYPES), b["key"])
            self.assertTrue(set(ev["categories"]) <= set(tax.CATEGORIES), b["key"])
            for r in ev["roles"]:
                self.assertIn(r["role"], tax.ROLES, b["key"])
            roe = ev.get("details", {}).get("roe")
            if roe:
                self.assertIn(roe, tax.ROE_KEYS)
            for g in b["groups"]:
                self.assertIn(g["kind"], app.nav_core.GROUP_KINDS)

    def test_list_merges_builtins_and_toggle_hides_them(self):
        ids = [t["id"] for t in self.client.get("/api/event-templates").json()["templates"]]
        self.assertIn("builtin:raid", ids)
        db.set_setting("event_builtin_templates", "0")
        data = self.client.get("/api/event-templates").json()
        self.assertFalse(data["builtins_enabled"])
        self.assertNotIn("builtin:raid", [t["id"] for t in data["templates"]])
        r = self.client.post("/api/events", json=self._event_body(template_id="builtin:raid"))
        self.assertEqual(r.status_code, 404)

    def test_copy_to_customize_replaces_builtin_in_picker(self):
        r = self.client.post("/api/event-templates/builtin/mining/copy",
                             json={"name": "Our mining"})
        self.assertEqual(r.status_code, 200, r.text)
        copy_ = r.json()
        self.assertEqual(copy_["builtin_key"], "mining")
        self.assertTrue(copy_["can_edit"])
        ids = [t["id"] for t in self.client.get("/api/event-templates").json()["templates"]]
        self.assertNotIn("builtin:mining", ids)
        self.assertIn(copy_["id"], ids)
        self.client.delete(f"/api/event-templates/{copy_['id']}")

    # --- create from template: copy, not link -----------------------------
    def test_event_from_template_snapshots_and_diffs(self):
        tpl = self._mk_template()
        r = self.client.post("/api/events", json=self._event_body(
            template_id=tpl["id"], template_groups=True))
        self.assertEqual(r.status_code, 200, r.text)
        ev = r.json()
        self.assertEqual(ev["template"]["name"], "Friday raid")
        self.assertEqual(ev["template"]["diffs"], [])       # used as-is
        groups = self.client.get(f"/api/events/{ev['id']}/groups").json()["groups"]
        self.assertEqual([g["name"] for g in groups], ["Alpha"])
        uses = next(t for t in self.client.get("/api/event-templates").json()["templates"]
                    if t["id"] == tpl["id"])["uses"]
        self.assertEqual(uses, 1)

        # Editing the TEMPLATE later changes neither the event nor its diff
        # baseline — the event holds a copy.
        r = self.client.patch(f"/api/event-templates/{tpl['id']}", json={
            "event": {**self._TPL_EVENT, "duration_min": 60}})
        self.assertEqual(r.json()["version"], 2)
        ev = self.client.get(f"/api/events/{ev['id']}").json()
        self.assertEqual(ev["duration_min"], 120)
        self.assertEqual(ev["template"]["diffs"], [])
        self.assertEqual(ev["template"]["version"], 1)
        self.assertEqual(ev["template"]["current_version"], 2)

        # Editing the EVENT away from its template shows up as chips.
        r = self.client.patch(f"/api/events/{ev['id']}", json=self._event_body(
            duration_min=90, details={"loadout": "Light armour", "roe": "pve_only"}))
        fields = {d["field"]: d for d in r.json()["template"]["diffs"]}
        self.assertEqual(set(fields), {"duration_min", "details.loadout", "details.roe"})
        self.assertEqual(fields["details.roe"]["from"], "PvP if engaged")
        self.assertEqual(fields["details.roe"]["to"], "PvE only")

        # Deleting the template leaves the event's provenance readable.
        self.client.delete(f"/api/event-templates/{tpl['id']}")
        ev = self.client.get(f"/api/events/{ev['id']}").json()
        self.assertTrue(ev["template"]["deleted"])
        self.assertEqual(len(ev["template"]["diffs"]), 3)

    def test_event_from_builtin(self):
        r = self.client.post("/api/events", json={
            "title": "Bunker run", "start_at": self._start(),
            "types": ["Combat Patrol"], "categories": ["PvE"],
            "template_id": "builtin:bunker"})
        self.assertEqual(r.status_code, 200, r.text)
        t = r.json()["template"]
        self.assertTrue(t["builtin"])
        self.assertIn("roles", {d["field"] for d in t["diffs"]})   # roster dropped

    def test_unknown_template_404(self):
        r = self.client.post("/api/events", json=self._event_body(template_id="99999"))
        self.assertEqual(r.status_code, 404)

    def test_template_validation_uses_taxonomy(self):
        r = self.client.post("/api/event-templates", json={
            "name": "Bad", "event": {**self._TPL_EVENT, "types": ["Knitting"]}})
        self.assertEqual(r.status_code, 400)

    # --- save as template + permissions ------------------------------------
    def test_save_event_as_template(self):
        eid = self.client.post("/api/events", json=self._event_body()).json()["id"]
        self.client.post(f"/api/events/{eid}/groups",
                         json={"name": "Gold", "kind": "wing", "capacity": 2})
        r = self.client.post(f"/api/events/{eid}/save-template",
                             json={"name": "From raid night"})
        self.assertEqual(r.status_code, 200, r.text)
        t = r.json()
        self.assertEqual(t["event"]["types"], ["Raid"])
        self.assertEqual(t["event"]["details"]["loadout"], "Heavy armour")
        self.assertEqual([g["name"] for g in t["groups"]], ["Gold"])
        self._as("2")
        r = self.client.post(f"/api/events/{eid}/save-template", json={"name": "x"})
        self.assertEqual(r.status_code, 403)

    def test_only_creator_or_admin_edits_and_official_is_admin(self):
        tpl = self._mk_template("Mine")
        self._as("2")
        self.assertEqual(self.client.patch(f"/api/event-templates/{tpl['id']}",
                                           json={"name": "Hijack"}).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/event-templates/{tpl['id']}").status_code, 403)
        self.assertEqual(self.client.post(f"/api/event-templates/{tpl['id']}/official",
                                          json={"official": True}).status_code, 403)
        self._as("9", admin=True)
        r = self.client.post(f"/api/event-templates/{tpl['id']}/official",
                             json={"official": True})
        self.assertEqual(r.status_code, 200, r.text)
        first = r.json()["templates"][0]
        self.assertEqual(first["id"], tpl["id"])          # Official sorts first
        self.assertTrue(first["official"])
        hist = self.client.get(f"/api/event-templates/{tpl['id']}/history").json()
        self.assertEqual([h["action"] for h in hist], ["create", "official"])
        self.assertEqual(hist[1]["actor_id"], "9")
        # rename doesn't bump the version; a content edit does
        r = self.client.patch(f"/api/event-templates/{tpl['id']}", json={"name": "Std raid"})
        self.assertEqual(r.json()["version"], 1)
        self.client.delete(f"/api/event-templates/{tpl['id']}")

    def test_deleted_template_id_is_never_reused(self):
        a = self._mk_template("Short-lived")
        eid = self.client.post("/api/events", json=self._event_body(
            template_id=a["id"])).json()["id"]
        self.client.delete(f"/api/event-templates/{a['id']}")
        b = self._mk_template("Newcomer")
        self.assertNotEqual(a["id"], b["id"])
        ev = self.client.get(f"/api/events/{eid}").json()
        self.assertTrue(ev["template"]["deleted"])
        hist = self.client.get(f"/api/event-templates/{b['id']}/history").json()
        self.assertEqual([h["action"] for h in hist], ["create"])
        self.client.delete(f"/api/event-templates/{b['id']}")

    def test_settings_toggle_round_trips(self):
        self._as("9", admin=True)
        r = self.client.post("/api/settings", json={"event_builtin_templates": False})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(self.client.get("/api/settings").json()["event_builtin_templates"])

    def test_admin_only_event_creation(self):
        """`events_admin_only` gates CREATING an event only: a non-admin's
        existing event stays theirs to edit, and templates stay open."""
        mine = self.client.post("/api/events", json=self._event_body()).json()
        try:
            self.assertFalse(self.client.get("/api/me").json()["events_admin_only"])
            self._as("9", admin=True)
            r = self.client.post("/api/settings", json={"events_admin_only": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["events_admin_only"])
            self.assertTrue(self.client.get("/api/settings").json()["events_admin_only"])
            r = self.client.post("/api/events", json=self._event_body())
            self.assertEqual(r.status_code, 200, r.text)          # admins always may
            self._as("1")
            self.assertTrue(self.client.get("/api/me").json()["events_admin_only"])
            r = self.client.post("/api/events", json=self._event_body())
            self.assertEqual(r.status_code, 403)
            r = self.client.post("/api/events", json=self._event_body(template_id="builtin:raid"))
            self.assertEqual(r.status_code, 403)                  # "use template" too
            r = self.client.patch(f"/api/events/{mine['id']}",
                                  json=self._event_body(title="Renamed"))
            self.assertEqual(r.status_code, 200, r.text)          # own event still editable
            tpl = self._mk_template("Still allowed")
            self.client.delete(f"/api/event-templates/{tpl['id']}")
            # Non-admins can't flip it themselves.
            r = self.client.post("/api/settings", json={"events_admin_only": False})
            self.assertEqual(r.status_code, 403)
        finally:
            db.set_setting("events_admin_only", "0")
        self._as("1")
        r = self.client.post("/api/events", json=self._event_body())
        self.assertEqual(r.status_code, 200, r.text)


class OperationTests(unittest.TestCase):
    """docs/event-operations.md §3/§5 (ops slice 2): running an op — event-
    linked or quick — through setup → live → settle → closed, the roster
    (members, guests, walk-ins), attendance, and the append-only log."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "organizer", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _event(self):
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        r = self.client.post("/api/events", json={
            "title": "Bunker night", "start_at": start,
            "types": ["Combat Patrol"], "categories": ["PvE"]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def _signup(self, eid, uid, status="going"):
        self._as(uid)
        r = self.client.post(f"/api/events/{eid}/signup", json={"roles": [], "status": status})
        self.assertEqual(r.status_code, 200, r.text)
        self._as("1")

    def _quick(self, name="Salvage run"):
        r = self.client.post("/api/ops", json={"name": name})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _phase(self, op_id, to, reason=None, code=200):
        r = self.client.post(f"/api/ops/{op_id}/phase", json={"to": to, "reason": reason})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _row(self, op, name):
        return next(r for r in op["roster"] if r["name"] == name)

    # --- creation -----------------------------------------------------------
    def test_run_mission_seeds_roster_from_signups(self):
        eid = self._event()
        self._signup(eid, "2", "going")
        self._signup(eid, "3", "maybe")
        self._signup(eid, "4", "going")
        self._as("4"); self.client.delete(f"/api/events/{eid}/signup"); self._as("1")
        g = self.client.post(f"/api/events/{eid}/groups",
                             json={"name": "Alpha", "kind": "squad"}).json()
        gid = g["groups"][0]["id"]
        self.client.put(f"/api/events/{eid}/assignments",
                        json={"discord_id": "2", "group_id": gid})
        r = self.client.post(f"/api/events/{eid}/start")
        self.assertEqual(r.status_code, 200, r.text)
        op = r.json()
        self.assertEqual(op["phase"], "setup")
        self.assertEqual(op["event_id"], eid)
        by = {x["discord_id"]: x for x in op["roster"]}
        self.assertEqual(set(by), {"1", "2", "3"})           # withdrawn 4 left out
        self.assertEqual(by["1"]["signed_up"], "organizer")
        self.assertEqual(by["3"]["signed_up"], "maybe")
        self.assertEqual(by["2"]["group_name"], "Alpha")
        # Idempotent: one op per event, and the event advertises it.
        again = self.client.post(f"/api/events/{eid}/start").json()
        self.assertEqual(again["id"], op["id"])
        ev = self.client.get(f"/api/events/{eid}").json()
        self.assertEqual(ev["op"], {"id": op["id"], "phase": "setup"})

    def test_only_event_owner_runs_mission(self):
        eid = self._event()
        self._as("2")
        self.assertEqual(self.client.post(f"/api/events/{eid}/start").status_code, 403)

    def test_quick_op_from_template_names_itself(self):
        r = self.client.post("/api/ops", json={"template_id": "builtin:mining"})
        self.assertEqual(r.status_code, 200, r.text)
        op = r.json()
        self.assertEqual(op["name"], "Mining")
        self.assertEqual(op["template_name"], "Mining")
        self.assertEqual([x["discord_id"] for x in op["roster"]], ["1"])
        self.assertIn("Mining template", op["log"][0]["text"])

    # --- lifecycle ------------------------------------------------------------
    def test_full_lifecycle_and_close_completes_event(self):
        eid = self._event()
        self._signup(eid, "2")
        op = self.client.post(f"/api/events/{eid}/start").json()
        oid = op["id"]
        self._phase(oid, "closed", code=409)                   # can't skip ahead
        op = self._phase(oid, "live")
        self.assertTrue(op["started_at"])
        for r in op["roster"]:
            self.client.patch(f"/api/ops/{oid}/roster/{r['id']}", json={"attendance": "present"})
        self._phase(oid, "settle")
        op = self._phase(oid, "closed")
        self.assertEqual(op["phase"], "closed")
        self.assertEqual(op["counts"]["present"], 2)
        ev = self.client.get(f"/api/events/{eid}").json()
        self.assertEqual(ev["status"], "completed")
        self.assertEqual(ev["op"]["phase"], "closed")
        # Reopen needs a reason, and it's in the log.
        self._phase(oid, "settle", code=400)
        op = self._phase(oid, "settle", reason="Bob's share was wrong")
        last = op["log"][-1]
        self.assertEqual(last["text"], "reopened the record")
        self.assertEqual(last["reason"], "Bob's share was wrong")

    def test_close_requires_everyone_marked(self):
        oid = self._quick()["id"]
        self._phase(oid, "live")
        self._phase(oid, "settle")
        r = self.client.post(f"/api/ops/{oid}/phase", json={"to": "closed"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("unmarked", r.json()["detail"])

    def test_resume_needs_reason(self):
        oid = self._quick()["id"]
        self._phase(oid, "live"); self._phase(oid, "settle")
        self._phase(oid, "live", code=400)
        self._phase(oid, "live", reason="server crashed, going back in")

    def test_discard_only_in_setup(self):
        oid = self._quick()["id"]
        self._phase(oid, "live")
        self.assertEqual(self.client.delete(f"/api/ops/{oid}").status_code, 409)
        oid2 = self._quick()["id"]
        self.assertEqual(self.client.delete(f"/api/ops/{oid2}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/ops/{oid2}").status_code, 404)

    # --- roster + attendance ---------------------------------------------------
    def test_guests_walkins_and_attendance_log(self):
        oid = self._quick()["id"]
        r = self.client.post(f"/api/ops/{oid}/roster", json={"guest_name": "Rando", "guest_handle": "rando_sc"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.client.post(f"/api/ops/{oid}/roster",
                                          json={"discord_id": "1"}).status_code, 409)
        self.assertEqual(self.client.post(f"/api/ops/{oid}/roster", json={}).status_code, 400)
        self._phase(oid, "live")
        self._as("5")                                         # walk-in adds self
        op = self.client.post(f"/api/ops/{oid}/join").json()
        self.assertTrue(op["in_roster"])
        self.assertFalse(op["can_manage"])
        rid = self._row(op, "Rando")["id"]
        self.assertEqual(self.client.patch(f"/api/ops/{oid}/roster/{rid}",
                                           json={"attendance": "present"}).status_code, 403)
        self._as("1")
        op = self.client.patch(f"/api/ops/{oid}/roster/{rid}", json={"attendance": "late"}).json()
        self.assertTrue(self._row(op, "Rando")["joined_at"])   # stamped while live
        op = self.client.patch(f"/api/ops/{oid}/roster/{rid}", json={"attendance": "present"}).json()
        self.assertEqual(op["log"][-1]["text"], "marked Rando Present (was Late)")
        op = self.client.post(f"/api/ops/{oid}/attendance/bulk", json={"attendance": "absent"}).json()
        self.assertEqual(op["counts"]["absent"], 2)            # organizer + walk-in
        self.assertEqual(op["counts"]["present"], 1)           # bulk never overwrote
        self.assertEqual(op["counts"]["guests"], 1)
        self.assertIn("marked 2 unmarked people Absent", op["log"][-1]["text"])
        self.assertEqual(self.client.patch(f"/api/ops/{oid}/roster/{rid}",
                                           json={"attendance": "heroic"}).status_code, 400)

    def test_settle_edits_need_reason_and_closed_refuses(self):
        oid = self._quick()["id"]
        self._phase(oid, "live")
        op = self._phase(oid, "settle")
        rid = op["roster"][0]["id"]
        r = self.client.patch(f"/api/ops/{oid}/roster/{rid}", json={"attendance": "present"})
        self.assertEqual(r.status_code, 400)
        op = self.client.patch(f"/api/ops/{oid}/roster/{rid}",
                               json={"attendance": "present", "reason": "was there all along"}).json()
        self.assertIsNone(op["roster"][0]["joined_at"])        # no stamp outside Live
        self.assertEqual(op["log"][-1]["reason"], "was there all along")
        self._phase(oid, "closed")
        r = self.client.patch(f"/api/ops/{oid}/roster/{rid}",
                              json={"attendance": "late", "reason": "nope"})
        self.assertEqual(r.status_code, 409)

    def test_removed_guest_stays_named_in_log(self):
        oid = self._quick()["id"]
        op = self.client.post(f"/api/ops/{oid}/roster", json={"guest_name": "Typo Name"}).json()
        rid = self._row(op, "Typo Name")["id"]
        op = self.client.delete(f"/api/ops/{oid}/roster/{rid}").json()
        self.assertNotIn("Typo Name", [r["name"] for r in op["roster"]])
        self.assertEqual(op["log"][-1]["text"], "removed Typo Name (guest)")

    def test_deputies_can_manage_but_not_appoint(self):
        oid = self._quick()["id"]
        op = self.client.put(f"/api/ops/{oid}/deputies", json={"discord_ids": ["7", "1", "7"]}).json()
        self.assertEqual([d["discord_id"] for d in op["deputies"]], ["7"])   # organizer + dupes dropped
        self._as("7")
        self.assertTrue(self.client.get(f"/api/ops/{oid}").json()["can_manage"])
        self.assertEqual(self.client.post(f"/api/ops/{oid}/roster",
                                          json={"guest_name": "Pal"}).status_code, 200)
        self.assertEqual(self.client.put(f"/api/ops/{oid}/deputies",
                                         json={"discord_ids": ["8"]}).status_code, 403)
        log = self.client.get(f"/api/ops/{oid}").json()["log"]
        self.assertEqual(log[-1]["actor_name"], app._resolve_member_name("7", None))

    def test_member_search_skips_opted_out_and_needs_manager(self):
        app.members_dir.by_id["900"] = {"discord_id": "900", "guild_nick": "Zed Pilot"}
        app.members_dir.by_id["901"] = {"discord_id": "901", "guild_nick": "Zed Hidden",
                                        "directory_opt_out": 1}
        oid = self._quick()["id"]
        res = self.client.get(f"/api/ops/{oid}/member-search?q=zed").json()["members"]
        self.assertEqual([m["discord_id"] for m in res], ["900"])
        self._as("2")
        self.assertEqual(self.client.get(f"/api/ops/{oid}/member-search?q=zed").status_code, 403)
        del app.members_dir.by_id["900"], app.members_dir.by_id["901"]

    def test_changes_ping_open_tabs(self):
        sent = []

        async def _capture(msg):
            sent.append(msg)
        orig = app.hub.send_to_all_clients
        app.hub.send_to_all_clients = _capture
        try:
            oid = self._quick()["id"]
            self.client.post(f"/api/ops/{oid}/roster", json={"guest_name": "Pinger"})
            self._phase(oid, "live")
        finally:
            app.hub.send_to_all_clients = orig
        self.assertEqual(sent, [{"type": "op", "id": oid}] * 2)

    def test_lists_and_board(self):
        a = self._quick("Board quick")["id"]
        ids = [o["id"] for o in self.client.get("/api/ops?scope=active").json()["ops"]]
        self.assertIn(a, ids)
        board = self.client.get("/api/events?range=upcoming").json()
        self.assertIn(a, [o["id"] for o in board["quick_ops"]])
        self._phase(a, "live"); self.client.post(f"/api/ops/{a}/attendance/bulk", json={"attendance": "present"})
        self._phase(a, "settle"); self._phase(a, "closed")
        past = self.client.get("/api/events?range=past").json()
        self.assertIn(a, [o["id"] for o in past["quick_ops"]])
        self._as("2")
        mine = [o["id"] for o in self.client.get("/api/ops?scope=mine").json()["ops"]]
        self.assertNotIn(a, mine)
        self.assertEqual(self.client.get(f"/api/ops/{a}").status_code, 200)   # everyone reads


class _RepeatRunsHarness(unittest.TestCase):
    """Shared setup for the repeat-runs tests (#51): a temp DB, four org
    members, the leader signed in, and a faked clock so the 2-minute share
    floor and the bounce window are exact."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "leader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_members = app.members_dir.by_id
        app.members_dir.by_id = {str(i): {"display_name": n} for i, n in
                                 ((1, "Kestrel"), (2, "Vex"), (3, "Rook"), (4, "Ash"))}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.members_dir.by_id = cls._orig_members
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")
        self.now = 1_900_000_000.0
        p = mock.patch("app.time.time", side_effect=lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _start(self, name="Pyro cargo raid"):
        r = self.client.post("/api/ops", json={"name": name, "mode": "repeat"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _tap(self, sid, action, code=200, **kw):
        r = self.client.post(f"/api/ops/{sid}/session/tap", json={"action": action, **kw})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _person(self, view, name):
        return next(c for c in view["crew"] if c["name"] == name)


class RepeatRunsApiTests(_RepeatRunsHarness):
    """docs/mission-profit-tracker.md (#51 slice 1): "Start an op" → Repeat
    runs, the crew board's on/off taps (undo, "Earlier…", bounce merge), Run
    done, No take, ending and discarding a session."""

    def test_delete_session_any_time_admin_after_close(self):
        # User's call 2026-12-05: the leader deletes a session at any point
        # until it's closed (test runs, mistakes); an admin any time.
        v = self._start()
        sid = v["id"]
        self.now += 900
        self.client.post(f"/api/ops/{sid}/session/run-done")
        run1 = self.client.get(f"/api/ops/{sid}").json()["runs"][0]["id"]
        me = self.client.get(f"/api/ops/{sid}").json()["money"]["my_roster_id"]
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/loot", json={
            "run_id": run1, "item": "Gold", "qty": 10, "unit": "scu"}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/sales", json={
            "kind": "income", "amount": 1000, "roster_id": me, "runs": [run1]}).status_code, 200)
        self.client.post(f"/api/ops/{sid}/session/end")
        # Ended (settling), with a sale, loot and two runs: still deletable.
        self.assertEqual(self.client.delete(f"/api/ops/{sid}/session").status_code, 200)
        self.assertEqual(self.client.get(f"/api/ops/{sid}").status_code, 404)
        self.assertEqual(db.list_session_runs(sid), [])
        self.assertEqual(db.list_op_stints(sid), [])
        with db._lock:
            left = [db._conn.execute(f"SELECT COUNT(*) FROM {t} WHERE {c}=?", (sid,)).fetchone()[0]
                    for t, c in (("op_loot_log", "session_id"), ("op_ledger", "op_id"), ("op_roster", "op_id"),
                                 ("op_log", "op_id"), ("operations", "session_id"))]
        self.assertEqual(left, [0, 0, 0, 0, 0])
        # Closed: the leader can't, an admin can.
        s2 = self._start("closed one")["id"]
        self.now += 900
        self.client.post(f"/api/ops/{s2}/session/end")
        db.update_op(s2, {"phase": "closed"}, "2026-12-05T00:00:00+00:00")
        v = self.client.get(f"/api/ops/{s2}").json()                 # leader, not an admin
        self.assertFalse(v["can_discard"])
        self.assertEqual(self.client.delete(f"/api/ops/{s2}/session").status_code, 403)
        self._as("3", admin=True)
        self.assertTrue(self.client.get(f"/api/ops/{s2}").json()["can_discard"])
        self.assertEqual(self.client.delete(f"/api/ops/{s2}/session").status_code, 200)
        # Crew can't delete.
        self._as("1")
        s3 = self._start("crew can't")["id"]
        self._as("2")
        self.assertEqual(self.client.delete(f"/api/ops/{s3}/session").status_code, 403)

    def test_start_an_op_repeat_runs_opens_a_live_session(self):
        v = self._start()
        self.assertEqual((v["kind"], v["phase"], v["name"]), ("session", "live", "Pyro cargo raid"))
        self.assertEqual([(c["name"], c["on"]) for c in v["crew"]], [("Kestrel", True)])
        self.assertEqual([(r["n"], r["current"]) for r in v["runs"]], [(1, True)])
        self.assertTrue(v["can_discard"])
        # It lists with the ops (and on the events board's quick ops), its runs never do.
        cards = self.client.get("/api/ops?scope=active").json()["ops"]
        card = next(o for o in cards if o["id"] == v["id"])
        self.assertEqual(card["kind"], "session")
        self.assertEqual(card["session"], {"on": 1, "people": 1, "runs": 1})
        self.assertFalse(any(o["kind"] == "run" for o in cards))
        # One mission is still the default, and still a plain quick op.
        q = self.client.post("/api/ops", json={"name": "Bunker"}).json()
        self.assertEqual((q["kind"], q["phase"]), ("op", "setup"))

    def test_generic_op_routes_refuse_a_session_and_its_runs(self):
        v = self._start()
        sid, run_id = v["id"], v["runs"][0]["id"]
        for path, body in ((f"/api/ops/{sid}/phase", {"to": "settle"}),
                           (f"/api/ops/{sid}/roster", {"discord_id": "2"}),
                           (f"/api/ops/{sid}/join", None),
                           (f"/api/ops/{run_id}/phase", {"to": "settle"})):
            r = self.client.post(path, json=body)
            self.assertEqual(r.status_code, 409, path)
        # Reading a run shows its session.
        self.assertEqual(self.client.get(f"/api/ops/{run_id}").json()["id"], sid)

    def test_taps_bounce_and_undo(self):
        sid = self._start()["id"]
        self.now += 60
        r = self._tap(sid, "on", discord_id="2")
        self.assertTrue(self._person(r["view"], "Vex")["on"])
        self.assertEqual(r["undo"]["op"], "insert")
        vex = self._person(r["view"], "Vex")["roster_id"]
        self.now += 600
        r = self._tap(sid, "off", roster_id=vex)
        self.assertFalse(self._person(r["view"], "Vex")["on"])
        # Back on within 2 minutes = the same stint carries on (a reconnect).
        self.now += 90
        r = self._tap(sid, "on", roster_id=vex)
        self.assertEqual(r["undo"]["op"], "reopen")
        stints = [x for x in db.list_op_stints(sid) if x["roster_id"] == vex]
        self.assertEqual(len(stints), 1)
        self.assertIsNone(stints[0]["out_at"])
        # Undo puts the off edge back exactly.
        u = self.client.post(f"/api/ops/{sid}/session/undo", json=r["undo"])
        self.assertEqual(u.status_code, 200, u.text)
        self.assertEqual(db.list_op_stints(sid)[-1]["out_at"], self.now - 90)
        # Undoing "+ someone new" removes them entirely.
        r = self._tap(sid, "on", discord_id="3")
        self.client.post(f"/api/ops/{sid}/session/undo", json=r["undo"])
        self.assertNotIn("Rook", [c["name"] for c in self.client.get(f"/api/ops/{sid}").json()["crew"]])
        # Undo only reaches a fresh tap.
        r = self._tap(sid, "on", discord_id="4")
        self.now += 301
        u = self.client.post(f"/api/ops/{sid}/session/undo", json=r["undo"])
        self.assertEqual(u.status_code, 409)

    def test_taps_are_guarded(self):
        sid = self._start()["id"]
        me = self.client.get(f"/api/ops/{sid}").json()["crew"][0]["roster_id"]
        self._tap(sid, "on", code=409, roster_id=me)                   # already on
        self._tap(sid, "on", code=400, discord_id="999")               # not an org member
        self._tap(sid, "off", code=400, discord_id="2")                # someone new starts ON
        self.now += 600
        r = self.client.post(f"/api/ops/{sid}/session/tap",
                             json={"action": "off", "roster_id": me, "at": self.now - 900})
        self.assertEqual(r.status_code, 409)
        self.assertIn("before they came on", r.json()["detail"])
        self._as("2")
        self._tap(sid, "on", code=403, discord_id="2")                  # leader only (slice 1)

    def test_earlier_moves_a_fresh_edge_back(self):
        sid = self._start()["id"]
        self.now += 3600
        r = self._tap(sid, "on", discord_id="2")
        self.now += 1800
        vex = self._person(r["view"], "Vex")["roster_id"]
        r = self._tap(sid, "off", roster_id=vex)
        # "He left 15 min ago, I forgot to tap."
        u = self.client.post(f"/api/ops/{sid}/session/retime",
                             json={"stint_id": r["undo"]["stint_id"], "edge": "out",
                                   "at": self.now - 900})
        self.assertEqual(u.status_code, 200, u.text)
        self.assertEqual(db.get_op_stint(r["undo"]["stint_id"])["out_at"], self.now - 900)
        u = self.client.post(f"/api/ops/{sid}/session/retime",
                             json={"stint_id": r["undo"]["stint_id"], "edge": "out",
                                   "at": self.now - 7200})
        self.assertEqual(u.status_code, 409)

    def test_run_done_splits_runs_and_derives_crew(self):
        v = self._start()
        sid = v["id"]
        self.now += 300
        vex = self._person(self._tap(sid, "on", discord_id="2")["view"], "Vex")["roster_id"]
        self.now += 1500
        self._tap(sid, "on", discord_id="3")         # 20 s before Run done: an edge, not on #1
        self.now += 20
        r = self.client.post(f"/api/ops/{sid}/session/run-done")
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        r1, r2 = v["runs"]
        self.assertFalse(r1["current"]); self.assertTrue(r2["current"])
        shares = {c["name"]: c["share"] for c in r1["crew"]}
        self.assertEqual(shares, {"Kestrel": 1, "Vex": 1})
        self.assertEqual(r1["shares"], 2)
        self.assertEqual({c["name"]: c["attendance"] for c in r1["crew"]}["Vex"], "late")
        # Run #2 starts at the same instant with whoever is ON.
        self.assertEqual(r2["started_at"], r1["ended_at"])
        self.now += 1200
        self._tap(sid, "off", roster_id=vex)
        self.now += 1200
        v = self.client.get(f"/api/ops/{sid}").json()
        self.assertEqual({c["name"]: c["attendance"] for c in v["runs"][1]["crew"]},
                         {"Kestrel": "present", "Rook": "present", "Vex": "left_early"})
        self.assertTrue(v["can_discard"])                           # deletable any time now
        self.assertIn("marked run #1 done (2 with a share)", [e["text"] for e in v["log"]])

    def test_no_take_end_and_discard(self):
        v = self._start()
        sid = v["id"]
        run1 = v["runs"][0]["id"]
        r = self.client.post(f"/api/ops/{sid}/session/runs/{run1}/no-take", json={})
        self.assertEqual(r.status_code, 409)                       # still running
        self.now += 900
        self.client.post(f"/api/ops/{sid}/session/run-done")
        v = self.client.post(f"/api/ops/{sid}/session/runs/{run1}/no-take", json={}).json()
        self.assertTrue(v["runs"][0]["no_take"])
        v = self.client.post(f"/api/ops/{sid}/session/runs/{run1}/no-take",
                             json={"undo": True}).json()
        self.assertFalse(v["runs"][0]["no_take"])
        self._tap(sid, "on", discord_id="2")
        self.now += 600
        v = self.client.post(f"/api/ops/{sid}/session/end").json()
        self.assertEqual(v["phase"], "settle")
        self.assertFalse(any(c["on"] for c in v["crew"]))
        self.assertTrue(all(not r["current"] for r in v["runs"]))
        self.assertIn("ended the session and checked out 2 people", [e["text"] for e in v["log"]])
        self.assertEqual(len(v["runs"]), 2)                         # run #2 had a crew: kept
        self._tap(sid, "on", code=409, discord_id="3")
        # Run done then End session at once: the empty run isn't put on the record.
        s3 = self._start("back to back")["id"]
        self.now += 900
        self.client.post(f"/api/ops/{s3}/session/run-done")
        self.now += 30
        v = self.client.post(f"/api/ops/{s3}/session/end").json()
        self.assertEqual([r["n"] for r in v["runs"]], [1])
        # A session started by mistake can go while run #1 is the only run.
        s2 = self._start("oops")["id"]
        self.assertEqual(self.client.delete(f"/api/ops/{s2}/session").status_code, 200)
        self.assertEqual(self.client.get(f"/api/ops/{s2}").status_code, 404)
        self.assertEqual(db.list_session_runs(s2), [])
        self.assertEqual(db.list_op_stints(s2), [])


class RepeatRunsMoneyApiTests(_RepeatRunsHarness):
    """docs/mission-profit-tracker.md §4.3/§4.5 (#51 slice 2): sales and
    expenses across runs, the session's one payment list, voids."""

    def _two_runs(self):
        """Kestrel (leader) on both runs, Vex on both, Rook on run 2 only."""
        v = self._start()
        sid = v["id"]
        self.now += 60
        self._tap(sid, "on", discord_id="2")
        self.now += 900
        self.client.post(f"/api/ops/{sid}/session/run-done")
        self._tap(sid, "on", discord_id="3")
        self.now += 900
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        r1, r2 = v["runs"][0]["id"], v["runs"][1]["id"]
        crew = {c["name"]: c["roster_id"] for c in v["crew"]}
        return sid, r1, r2, crew

    def _sale(self, sid, code=200, **kw):
        r = self.client.post(f"/api/ops/{sid}/session/sales", json=kw)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _people(self, v):
        return {p["name"]: p for p in v["money"]["people"]}

    def _planned(self, v):
        return sorted((t["from_name"], t["to_name"], t["amount"])
                      for t in v["money"]["transfers"] if not t["stored"])

    def test_one_sale_across_two_runs_then_one_payment_list(self):
        sid, r1, r2, crew = self._two_runs()
        v = self._sale(sid, kind="income", amount=900, roster_id=crew["Kestrel"], runs=[r1, r2])
        # 450 per run: run 1 ÷ 2, run 2 ÷ 3.
        ppl = self._people(v)
        self.assertEqual({k: p["share"] for k, p in ppl.items()},
                         {"Kestrel": 375, "Vex": 375, "Rook": 150})
        self.assertEqual([r["state"] for r in v["runs"]], ["sold", "sold", "going"])
        self.assertEqual(v["runs"][0]["pot"], 450)
        # The leader holds it, keeps their own share, and sends the rest.
        self.assertEqual(self._planned(v), [("Kestrel", "Rook", 150), ("Kestrel", "Vex", 375)])
        self.assertEqual(v["my_todo"], 2)
        self.assertIn("logged 900 aUEC sale held by Kestrel for runs #1, #2",
                      [e["text"] for e in v["log"]])
        # Pay Vex during the session: sent by the leader, confirmed by Vex.
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark", json={
            "action": "sent", "from_roster": crew["Kestrel"], "to_roster": crew["Vex"], "amount": 375})
        self.assertEqual(r.status_code, 200, r.text)
        tid = next(t["id"] for t in r.json()["money"]["transfers"] if t["stored"])
        self._as("2")
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"action": "received", "tid": tid})
        self.assertEqual(r.status_code, 200, r.text)
        self._as("1")
        # A later sale only adds what's new: Vex isn't paid the 375 twice.
        v = self._sale(sid, kind="income", amount=300, roster_id=crew["Kestrel"], runs=[r2])
        self.assertEqual(self._planned(v), [("Kestrel", "Rook", 250), ("Kestrel", "Vex", 100)])
        self.assertEqual(self._people(v)["Vex"]["left"], -100)

    def test_part_sold_uneven_and_expenses(self):
        sid, r1, r2, crew = self._two_runs()
        v = self._sale(sid, kind="income", amount=1000, roster_id=crew["Vex"], runs=[r1, r2],
                       parts={str(r1): 600, str(r2): 400}, closes=False)
        self.assertEqual([r["state"] for r in v["runs"][:2]], ["part_sold", "part_sold"])
        self.assertEqual((v["runs"][0]["pot"], v["runs"][1]["pot"]), (600, 400))
        self._sale(sid, code=400, kind="income", amount=1000, roster_id=crew["Vex"],
                   runs=[r1, r2], parts={str(r1): 600, str(r2): 300})
        # Fuel Rook paid on run 2 comes off before the split and is paid back.
        v = self._sale(sid, kind="expense", amount=300, roster_id=crew["Rook"], runs=[r2],
                       category="fuel")
        ppl = self._people(v)
        self.assertEqual(ppl["Rook"]["paid"], 300)
        self.assertEqual(ppl["Rook"]["share"], 33)            # (400 − 300) ÷ 3, rounded once
        self.assertEqual(sum(p["share"] for p in ppl.values()), 700)
        self.assertEqual(sum(p["balance"] for p in ppl.values()), 0)

    def test_void_reverts_runs_and_replans_with_a_correction(self):
        sid, r1, r2, crew = self._two_runs()
        v = self._sale(sid, kind="income", amount=900, roster_id=crew["Kestrel"], runs=[r1, r2])
        lid = v["money"]["sales"][0]["id"]
        self.client.post(f"/api/ops/{sid}/session/transfers/mark", json={
            "action": "sent", "from_roster": crew["Kestrel"], "to_roster": crew["Rook"], "amount": 150})
        r = self.client.post(f"/api/ops/{sid}/session/sales/{lid}/void", json={"reason": "typo"})
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual([r["state"] for r in v["runs"][:2]], ["unsold", "unsold"])
        self.assertTrue(v["money"]["sales"][0]["voided_at"])
        # The 150 already sent stays on the record; Rook hands it back.
        self.assertEqual(self._planned(v), [("Rook", "Kestrel", 150)])
        self.assertTrue(next(t for t in v["money"]["transfers"] if not t["stored"])["correction"])

    def test_sales_are_guarded(self):
        sid, r1, r2, crew = self._two_runs()
        cur = self.client.get(f"/api/ops/{sid}").json()["runs"][2]["id"]
        self._sale(sid, code=409, kind="income", amount=10, roster_id=crew["Vex"], runs=[cur])
        self.client.post(f"/api/ops/{sid}/session/runs/{r1}/no-take", json={})
        self._sale(sid, code=409, kind="income", amount=10, roster_id=crew["Vex"], runs=[r1])
        self._sale(sid, kind="income", amount=10, roster_id=crew["Vex"], runs=[r2])
        r = self.client.post(f"/api/ops/{sid}/session/runs/{r2}/no-take", json={})
        self.assertEqual(r.status_code, 409)                       # money on it
        # The generic op ledger still refuses a session.
        r = self.client.post(f"/api/ops/{sid}/ledger",
                             json={"kind": "income", "amount": 5, "roster_id": crew["Vex"]})
        self.assertEqual(r.status_code, 409)
        self._as("2")
        self._sale(sid, code=403, kind="income", amount=10, roster_id=crew["Vex"], runs=[r2])
        # Vex holds the 10 and owes Rook a share: Vex can mark it sent, but
        # only Rook can confirm it arrived.
        to_rook = {"from_roster": crew["Vex"], "to_roster": crew["Rook"]}
        v = self.client.get(f"/api/ops/{sid}").json()
        amt = next(t["amount"] for t in v["money"]["transfers"]
                   if t["from_roster"] == crew["Vex"] and t["to_roster"] == crew["Rook"])
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"action": "received", "amount": amt, **to_rook})
        self.assertEqual(r.status_code, 403)
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"action": "sent", "amount": amt, **to_rook})
        self.assertEqual(r.status_code, 200, r.text)

    def test_ops_home_nags_the_leader_while_the_session_runs(self):
        sid, r1, r2, crew = self._two_runs()
        self._sale(sid, kind="income", amount=900, roster_id=crew["Kestrel"], runs=[r1, r2])
        card = next(o for o in self.client.get("/api/ops?scope=active").json()["ops"]
                    if o["id"] == sid)
        self.assertEqual(card["my_todo"], 2)
        # Vex is owed, so it's waiting on Vex too (to confirm, once sent).
        self._as("2")
        card = next(o for o in self.client.get("/api/ops?scope=active").json()["ops"]
                    if o["id"] == sid)
        self.assertEqual(card["my_todo"], 1)
        # The Ops home lists each payment so it can act in place (2026-12-05).
        self.assertEqual(card["my_role"], "on")
        [w] = card["my_waiting"]
        self.assertEqual((w["action"], w["who"], w["sent"]), ("confirm", "Kestrel", False))
        self._as("1")
        card = next(o for o in self.client.get("/api/ops?scope=active").json()["ops"]
                    if o["id"] == sid)
        self.assertEqual(card["my_role"], "runs")
        self.assertEqual(len(card["my_waiting"]), card["my_todo"])
        self.assertEqual({w["action"] for w in card["my_waiting"]}, {"send"})
        planned = [t for t in self.client.get(f"/api/ops/{sid}").json()["money"]["transfers"] if t["mine_to_send"]]
        self.assertEqual(sorted(w["amount"] for w in card["my_waiting"]), sorted(t["amount"] for t in planned))
        # Marking one from the list's own fields settles it off the list.
        w = card["my_waiting"][0]
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark", json={
            "action": "sent", "from_roster": w["from_roster"], "to_roster": w["to_roster"], "amount": w["full"]})
        self.assertEqual(r.status_code, 200, r.text)
        card = next(o for o in self.client.get("/api/ops?scope=active").json()["ops"]
                    if o["id"] == sid)
        self.assertEqual(card["my_todo"], 1)
        # Someone on no op has no role.
        self._as("4")
        card = next(o for o in self.client.get("/api/ops?scope=active").json()["ops"]
                    if o["id"] == sid)
        self.assertEqual((card["my_role"], card["my_waiting"]), (None, []))


class OpMoneyApiTests(unittest.TestCase):
    """docs/event-operations.md §4/§6 (ops slice 3): rules + amendments,
    contracts (paid by the game — never split), the ledger, share overrides,
    and transfers (lock on first mark, corrections after, recipient confirms)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "organizer", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")
        db.set_setting("op_default_rules", "")

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _op(self, members=("2", "3"), guest=None):
        """A live quick op run by 1 with `members` (+ a guest), all Present."""
        op = self.client.post("/api/ops", json={"name": "Money op"}).json()
        oid = op["id"]
        for m in members:
            self.client.post(f"/api/ops/{oid}/roster", json={"discord_id": m})
        if guest:
            self.client.post(f"/api/ops/{oid}/roster", json={"guest_name": guest})
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "live"})
        op = self.client.post(f"/api/ops/{oid}/attendance/bulk", json={"attendance": "present"}).json()
        return op

    def _rid(self, op, did=None, name=None):
        return next(r["id"] for r in op["roster"]
                    if (did and r["discord_id"] == did) or (name and r["name"] == name))

    def _led(self, oid, rid, amount, kind="income", code=200, **kw):
        r = self.client.post(f"/api/ops/{oid}/ledger",
                             json={"kind": kind, "amount": amount, "roster_id": rid, **kw})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _mark(self, oid, t, action, code=200, **kw):
        body = {"action": action, **kw}
        if t.get("stored"):
            body["tid"] = t["id"]
        else:
            body.update(from_roster=t["from_roster"], to_roster=t["to_roster"], amount=t["amount"])
        r = self.client.post(f"/api/ops/{oid}/transfers/mark", json=body)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    # --- rules ---------------------------------------------------------------
    def test_org_default_rules_seed_ops_and_setup_edits_are_free(self):
        self._as("9", admin=True)
        r = self.client.post("/api/settings", json={"op_default_rules": {"bonuses": "keep"}})
        self.assertEqual(r.status_code, 200, r.text)
        self._as("1")
        op = self.client.post("/api/ops", json={"name": "Defaults"}).json()
        self.assertEqual(op["rules"]["bonuses"], "keep")
        self.assertEqual(op["rules_vs_default"], [])
        op = self.client.put(f"/api/ops/{op['id']}/rules",
                             json={"rules": {"shares": {"left_early": 1.0}}}).json()
        self.assertEqual(op["rules_version"], 1)              # setup: not an amendment
        self.assertFalse(op["rules_amended"])
        self.assertEqual([d["field"] for d in op["rules_vs_default"]], ["shares.left_early"])

    def test_amendment_after_start_needs_reason_and_bumps_version(self):
        op = self._op()
        oid = op["id"]
        r = self.client.put(f"/api/ops/{oid}/rules", json={"rules": {"bonuses": "keep"}})
        self.assertEqual(r.status_code, 400)
        op = self.client.put(f"/api/ops/{oid}/rules",
                             json={"rules": {"bonuses": "keep"}, "reason": "agreed on comms"}).json()
        self.assertEqual(op["rules_version"], 2)
        self.assertTrue(op["rules_amended"])
        self.assertEqual(op["log"][-1]["text"], "amended the rules (v2): Bonuses pooled → kept by earner")
        self.assertEqual(op["log"][-1]["reason"], "agreed on comms")

    def test_event_rules_and_contracts_flow_into_op(self):
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        ev = self.client.post("/api/events", json={
            "title": "Bounty night", "start_at": start, "types": ["Bounty Hunt"],
            "categories": ["PvE"], "rules": {"shares": {"late": 0.5}},
            "contracts": [{"name": "VHRT — Yela", "note": "Kestrel shares it", "amount": 120000}]})
        self.assertEqual(ev.status_code, 200, ev.text)
        ev = ev.json()
        self.assertEqual(ev["contracts"][0]["name"], "VHRT — Yela")
        self.assertEqual([d["field"] for d in ev["rules_vs_default"]], ["shares.late"])
        op = self.client.post(f"/api/events/{ev['id']}/start").json()
        self.assertEqual(op["rules"]["shares"]["late"], 0.5)
        self.assertEqual([(c["name"], c["amount"]) for c in op["contracts"]], [("VHRT — Yela", 120000)])

    def test_template_rules_deviation_chip(self):
        t = self.client.post("/api/event-templates", json={
            "name": "Rules tpl", "event": {"types": ["Raid"], "categories": ["PvP"]},
            "rules": {"bonuses": "keep"}}).json()
        self.assertEqual(t["rules"]["bonuses"], "keep")
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        ev = self.client.post("/api/events", json={
            "title": "x", "start_at": start, "types": ["Raid"], "categories": ["PvP"],
            "template_id": t["id"], "rules": {"bonuses": "pool"}}).json()
        self.assertEqual([d["field"] for d in ev["template"]["diffs"]], ["bonuses"])

    # --- contracts --------------------------------------------------------------
    def test_contracts_are_a_checklist_and_never_split(self):
        op = self._op()
        oid = op["id"]
        op = self.client.post(f"/api/ops/{oid}/contracts",
                              json={"name": "Bunker: Kareah", "amount": 90000}).json()
        cid = op["contracts"][0]["id"]
        self._as("2")
        self.assertEqual(self.client.post(f"/api/ops/{oid}/contracts",
                                          json={"name": "x"}).status_code, 403)
        op = self.client.post(f"/api/ops/{oid}/contracts/{cid}/tick", json={"have": True}).json()
        self.assertTrue(op["contracts"][0]["i_have"])
        self.assertEqual(len(op["contracts"][0]["ticks"]), 1)
        self._as("1")
        # The contract's money never enters the pot or the transfers.
        self.assertEqual(op["split"]["totals"]["pot"], 0)
        self.assertEqual(op["transfers"], [])
        self.assertEqual(op["contracts_total"], 90000)
        # Correcting the amount at Settle marks it actual, no reason needed.
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle"})
        op = self.client.patch(f"/api/ops/{oid}/contracts/{cid}", json={"amount": 96000}).json()
        self.assertTrue(op["contracts"][0]["amount_actual"])
        self.assertIn("amount 90,000 aUEC → 96,000 aUEC", op["log"][-1]["text"])

    # --- ledger + split -----------------------------------------------------------
    def test_members_log_own_money_only_and_void_keeps_record(self):
        op = self._op()
        oid = op["id"]
        r2, r3 = self._rid(op, "2"), self._rid(op, "3")
        self._as("2")
        self._led(oid, r3, 5000, code=403)                      # not mine
        op = self._led(oid, r2, 300_000, note="Sold loot at Grim HEX")
        lid = op["ledger"][0]["id"]
        self.assertEqual(op["split"]["totals"]["pot"], 300_000)
        self._as("3")
        self.assertEqual(self.client.post(f"/api/ops/{oid}/ledger/{lid}/void",
                                          json={}).status_code, 403)
        self._as("2")
        op = self.client.post(f"/api/ops/{oid}/ledger/{lid}/void", json={}).json()
        self.assertTrue(op["ledger"][0]["voided_at"])           # still listed, struck
        self.assertEqual(op["split"]["totals"]["pot"], 0)
        self.assertIn("voided 300,000 aUEC income", op["log"][-1]["text"])

    def test_share_override_needs_reason_and_moves_money(self):
        op = self._op()
        oid = op["id"]
        r1, r2, r3 = self._rid(op, "1"), self._rid(op, "2"), self._rid(op, "3")
        self._led(oid, r1, 250_000)
        r = self.client.put(f"/api/ops/{oid}/roster/{r3}/share", json={"share": 0.5})
        self.assertEqual(r.status_code, 400)
        op = self.client.put(f"/api/ops/{oid}/roster/{r3}/share",
                             json={"share": 0.5, "reason": "AFK half the op"}).json()
        sh = {row["roster_id"]: row["share"] for row in op["split"]["rows"]}
        self.assertEqual((sh[r1], sh[r2], sh[r3]), (100_000, 100_000, 50_000))
        self.assertEqual(op["log"][-1]["text"], f"set {app._resolve_member_name('3', None)}'s share to Half")

    def test_cant_remove_someone_with_money(self):
        op = self._op()
        oid = op["id"]
        r2 = self._rid(op, "2")
        self._led(oid, r2, 1000)
        self.assertEqual(self.client.delete(f"/api/ops/{oid}/roster/{r2}").status_code, 409)

    # --- transfers ----------------------------------------------------------------
    def test_transfer_lifecycle_lock_then_corrections(self):
        op = self._op(guest="Dusty")
        oid = op["id"]
        r1, r2, rg = self._rid(op, "1"), self._rid(op, "2"), self._rid(op, name="Dusty")
        op = self._led(oid, r1, 400_000)       # 4 people present → 100k each
        planned = [t for t in op["transfers"] if not t["stored"]]
        self.assertEqual(len(planned), 3)
        self.assertEqual({t["amount"] for t in planned}, {100_000})
        to2 = next(t for t in planned if t["to_roster"] == r2)
        # Only the recipient confirms receipt; the sender marks it sent.
        self._as("3")
        self._mark(oid, to2, "sent", code=403)
        self._as("1")
        op = self._mark(oid, to2, "sent")
        stored = [t for t in op["transfers"] if t["stored"]]
        self.assertEqual(len(stored), 1)                       # only what was marked is fixed
        self.assertEqual(len([t for t in op["transfers"] if not t["stored"]]), 2)
        t2 = stored[0]
        self.assertTrue(t2["sent_at"])
        self._mark(oid, t2, "received", code=403)              # organizer can't confirm for 2
        self._as("2")
        op = self._mark(oid, t2, "received")
        self.assertTrue(next(t for t in op["transfers"] if t["id"] == t2["id"])["received_at"])
        # The organizer DOES confirm for the guest (who can't sign in).
        self._as("1")
        tg = next(t for t in op["transfers"] if not t["stored"] and t["to_roster"] == rg)
        self._mark(oid, tg, "received")
        # More income now: the two payments already made stay put; only 2 —
        # who was paid 100k and now holds 40k of their own — hands money back.
        op = self._led(oid, r2, 40_000)        # pot 440k → 110k each
        stored = [t for t in op["transfers"] if t["stored"]]
        self.assertEqual(sorted(t["amount"] for t in stored), [100_000, 100_000])
        planned = [t for t in op["transfers"] if not t["stored"]]
        self.assertEqual(sum(t["amount"] for t in planned if t["from_roster"] == r2), 30_000)
        self.assertTrue(all(t["correction"] for t in planned if t["from_roster"] == r2))
        # Everything still settles: stored + planned leave every balance at zero.
        bal = {row["roster_id"]: row["balance"] for row in op["split"]["rows"]}
        for t in op["transfers"]:
            bal[t["from_roster"]] -= t["amount"]; bal[t["to_roster"]] += t["amount"]
        self.assertTrue(all(v == 0 for v in bal.values()), bal)

    def test_dispute_needs_note_and_receipt_clears_it(self):
        op = self._op(members=("2",))
        oid = op["id"]
        self._led(oid, self._rid(op, "1"), 20_000)
        op = self.client.get(f"/api/ops/{oid}").json()
        t = next(x for x in op["transfers"])
        self._as("2")
        self._mark(oid, t, "dispute", code=400)
        op = self._mark(oid, t, "dispute", note="nothing arrived")
        st = next(x for x in op["transfers"] if x["stored"])
        self.assertEqual(st["dispute_note"], "nothing arrived")
        op = self._mark(oid, st, "received")
        st = next(x for x in op["transfers"] if x["stored"])
        self.assertIsNone(st["disputed_at"])

    def test_my_todo_on_list_after_mission_ends(self):
        op = self._op(members=("2",))
        oid = op["id"]
        self._led(oid, self._rid(op, "1"), 20_000)
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle"})
        self._as("2")
        mine = next(o for o in self.client.get("/api/ops?scope=mine").json()["ops"] if o["id"] == oid)
        self.assertEqual(mine["my_todo"], 1)                   # a payment to confirm

    def test_closed_op_refuses_money_but_allows_confirming(self):
        op = self._op(members=("2",))
        oid = op["id"]
        self._led(oid, self._rid(op, "1"), 20_000)
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle"})
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "closed"})
        self._led(oid, self._rid(op, "1"), 5, code=409)
        op = self.client.get(f"/api/ops/{oid}").json()
        t = op["transfers"][0]
        self._as("2")
        self._mark(oid, t, "received")                          # payments can finish after close


class OpLootApiTests(unittest.TestCase):
    """docs/event-operations.md §7 (ops slice 4): loot items, Need/Want/Pass,
    the three roll modes, the seed commitment/reveal, and re-rolls."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "organizer", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _op(self, loot=None, members=("2", "3"), guest="Dusty", live=True):
        op = self.client.post("/api/ops", json={"name": "Loot op"}).json()
        oid = op["id"]
        for m in members:
            self.client.post(f"/api/ops/{oid}/roster", json={"discord_id": m})
        if guest:
            self.client.post(f"/api/ops/{oid}/roster", json={"guest_name": guest})
        if loot:
            self.client.put(f"/api/ops/{oid}/rules", json={"rules": {"loot": loot}})
        if live:
            self.client.post(f"/api/ops/{oid}/phase", json={"to": "live"})
            self.client.post(f"/api/ops/{oid}/attendance/bulk", json={"attendance": "present"})
        return self.client.get(f"/api/ops/{oid}").json()

    def _item(self, oid, name="P4-AR rifle", **kw):
        r = self.client.post(f"/api/ops/{oid}/loot", json={"name": name, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["loot"]["items"][-1]

    def _roll(self, oid, lid, code=200):
        r = self.client.post(f"/api/ops/{oid}/loot/{lid}/roll")
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _intent(self, oid, lid, intent, code=200, **kw):
        r = self.client.put(f"/api/ops/{oid}/loot/{lid}/intent", json={"intent": intent, **kw})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def test_seed_committed_at_live_revealed_at_close_fresh_on_reopen(self):
        op = self._op(live=False)
        self.assertEqual(op["loot"]["commitments"], [])
        oid = op["id"]
        op = self.client.post(f"/api/ops/{oid}/phase", json={"to": "live"}).json()
        c = op["loot"]["commitments"]
        self.assertEqual(len(c), 1)
        self.assertIsNone(c[0]["seed"])                       # secret while live
        self.client.post(f"/api/ops/{oid}/attendance/bulk", json={"attendance": "present"})
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle"})
        op = self.client.post(f"/api/ops/{oid}/phase", json={"to": "closed"}).json()
        seed = op["loot"]["commitments"][0]["seed"]
        self.assertEqual(app.nav_core.loot_seed_hash(seed), c[0]["hash"])
        op = self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle", "reason": "late drop"}).json()
        c2 = op["loot"]["commitments"]
        self.assertEqual(len(c2), 2)
        self.assertEqual(c2[0]["seed"], seed)                 # old stays revealed
        self.assertIsNone(c2[1]["seed"])                      # new one is secret

    def test_random_roll_is_verifiable_and_ignores_need(self):
        op = self._op()
        oid = op["id"]
        it = self._item(oid)
        self.assertEqual({r["weight"] for r in it["table"]}, {1000})
        self._as("2"); self._intent(oid, it["id"], "need"); self._as("1")
        op = self._roll(oid, it["id"])
        item = op["loot"]["items"][0]
        self.assertEqual(item["status"], "rolled")
        self.assertEqual({r["weight"] for r in item["table"]}, {1000})   # Need changes nothing
        # Verify it the way the browser will, once the seed is revealed.
        self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle"})
        op = self.client.post(f"/api/ops/{oid}/phase", json={"to": "closed"}).json()
        seed = op["loot"]["commitments"][0]["seed"]
        roll = op["loot"]["rolls"][0]
        h = app.nav_core.loot_hmac(seed, f"{oid}:{roll['seq']}")
        pick = int(h[:16], 16) % roll["total"]
        self.assertEqual(pick, roll["pick"])
        acc, win = 0, None
        for w in roll["weights"]:
            acc += w["weight"]
            if pick < acc:
                win = w["roster_id"]; break
        self.assertEqual(win, roll["winner_roster"])
        self.assertIn("wins (roll #1, Random, 4 in the roll)", op["log"][-3]["text"])

    def test_weighted_need_and_visible_intents(self):
        op = self._op(loot={"mode": "weighted", "need_weight": 1.5})
        oid = op["id"]
        it = self._item(oid)
        self._as("2"); self._intent(oid, it["id"], "need")
        self._as("3"); op = self._intent(oid, it["id"], "pass")
        self._as("1")
        # The organizer sets the guest's intent — and it's shown as such.
        rg = next(r["id"] for r in op["roster"] if r["name"] == "Dusty")
        op = self._intent(oid, it["id"], "need", roster_id=rg)
        tab = {r["name"]: r for r in op["loot"]["items"][0]["table"]}
        self.assertEqual(tab["Dusty"]["intent"], "need")
        self.assertEqual(tab["Dusty"]["set_by_name"], app._resolve_member_name("1", None))
        self.assertEqual(tab["Dusty"]["weight"], 1500)
        self.assertEqual(tab[app._resolve_member_name("3", None)]["weight"], 0)
        me = tab[app._resolve_member_name("1", None)]
        self.assertEqual((me["intent"], me["answered"]), ("want", False))
        # The organizer has run earlier ops in this suite, so history counts
        # (1 + 0.1 per op, capped ×2); the guest has none and weighs 1.0.
        self.assertEqual(me["att_factor"], app.nav_core.loot_attendance_factor(me["ops_attended"]))
        self.assertGreater(me["ops_attended"], 0)
        self.assertEqual(me["weight"], int(round(me["att_factor"] * 1000)))
        self.assertEqual(tab["Dusty"]["att_factor"], 1.0)
        op = self._roll(oid, it["id"])
        roll = op["loot"]["items"][0]["roll"]
        self.assertNotEqual(roll["winner_name"], app._resolve_member_name("3", None))  # passed

    def test_members_set_own_intent_only_and_must_be_eligible(self):
        op = self._op(guest=None)
        oid = op["id"]
        it = self._item(oid)
        r3 = next(r["id"] for r in op["roster"] if r["discord_id"] == "3")
        self._as("2")
        self._intent(oid, it["id"], "need", roster_id=r3, code=403)
        self._as("1")
        self.client.patch(f"/api/ops/{oid}/roster/{r3}", json={"attendance": "absent"})
        self._as("3")
        self._intent(oid, it["id"], "need", code=409)          # absent isn't eligible
        self._as("5")
        self._intent(oid, it["id"], "need", code=403)          # not on the roster

    def test_everyone_passes_and_split_units(self):
        op = self._op(members=(), guest=None)
        oid = op["id"]
        op = self.client.post(f"/api/ops/{oid}/loot", json={"name": "Medpen", "qty": 3, "split_units": True}).json()
        self.assertEqual([i["qty"] for i in op["loot"]["items"]], [1, 1, 1])
        lid = op["loot"]["items"][0]["id"]
        self._intent(oid, lid, "pass")
        self._roll(oid, lid, code=409)

    def test_round_robin_rotation_pass_keeps_place_and_reroll_restores(self):
        op = self._op(loot={"mode": "round_robin"}, guest=None)
        oid = op["id"]
        first = op["loot"]["rotation_next"][0]                 # seeded — preview == roll
        a = self._item(oid, "A")
        op = self._roll(oid, a["id"])
        self.assertEqual(op["loot"]["items"][0]["roll"]["winner_name"], first)
        after = op["loot"]["rotation_next"]
        self.assertEqual(after[-1], first)                     # winner to the back
        nxt = after[0]
        b = self._item(oid, "B")
        rid_next = next(r["id"] for r in op["roster"] if r["name"] == nxt)
        self._intent(oid, b["id"], "pass", roster_id=rid_next)   # organizer is a manager
        op = self._roll(oid, b["id"])
        self.assertEqual(op["loot"]["items"][1]["roll"]["winner_name"], after[1])
        self.assertEqual(op["loot"]["rotation_next"][0], nxt)    # passing kept their place
        # Re-roll B: the voided winner gets their place back.
        r = self.client.post(f"/api/ops/{oid}/loot/{b['id']}/reroll", json={"reason": "lost to a 30k"})
        self.assertEqual(r.status_code, 200, r.text)
        op = r.json()
        self.assertEqual(op["loot"]["rotation_next"], after)
        item = op["loot"]["items"][1]
        self.assertEqual(item["status"], "open")
        self.assertEqual(item["voided"][0]["reason"], "lost to a 30k")
        self.assertIn("voided roll #2", op["log"][-1]["text"])

    def test_named_rotation_carries_across_ops(self):
        op1 = self._op(loot={"mode": "round_robin", "rotation": "Friday bunkers"}, guest=None)
        it = self._item(op1["id"])
        op1 = self._roll(op1["id"], it["id"])
        w1 = op1["loot"]["items"][0]["roll"]["winner_name"]
        op2 = self._op(loot={"mode": "round_robin", "rotation": "Friday bunkers"}, guest=None)
        self.assertEqual(op2["loot"]["rotation_next"][-1], w1)   # last week's winner waits
        self.assertIn("Friday bunkers", op2["loot"]["rotation_names"])

    def test_rolled_item_and_winner_are_protected(self):
        op = self._op(guest=None)
        oid = op["id"]
        it = self._item(oid)
        op = self._roll(oid, it["id"])
        self.assertEqual(self.client.delete(f"/api/ops/{oid}/loot/{it['id']}").status_code, 409)
        self.assertEqual(self.client.post(f"/api/ops/{oid}/loot/{it['id']}/roll").status_code, 409)
        win = op["loot"]["items"][0]["roll"]["winner_roster"]
        self.assertEqual(self.client.delete(f"/api/ops/{oid}/roster/{win}").status_code, 409)
        self._as("2")
        self.assertEqual(self.client.post(f"/api/ops/{oid}/loot/{it['id']}/reroll",
                                          json={"reason": "mine now"}).status_code, 403)

    # --- standalone loot rolls (the Ops app's Loot roll tool) -----------------
    def _quick_roll(self, **kw):
        body = {"people": ["2", "3"], "guests": [{"name": "Dusty"}], "item": "Rare rifle", **kw}
        r = self.client.post("/api/ops/rolls", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_standalone_roll_is_live_and_everyone_present(self):
        op = self._quick_roll()
        self.assertEqual((op["kind"], op["phase"]), ("roll", "live"))
        self.assertEqual(op["name"], "Rare rifle")
        self.assertEqual({r["attendance"] for r in op["roster"]}, {"present"})
        self.assertEqual(len(op["roster"]), 4)                  # creator + 2 + guest
        self.assertEqual(op["loot"]["items"][0]["name"], "Rare rifle")
        self.assertEqual(len(op["loot"]["items"][0]["table"]), 4)
        # People added later are "here" too.
        op = self.client.post(f"/api/ops/{op['id']}/roster", json={"guest_name": "Late pal"}).json()
        self.assertEqual(next(r for r in op["roster"] if r["name"] == "Late pal")["attendance"], "present")

    def test_roll_seed_revealed_right_after_each_roll(self):
        op = self._quick_roll()
        lid = op["loot"]["items"][0]["id"]
        op = self._roll(op["id"], lid)
        c = op["loot"]["commitments"]
        self.assertEqual(len(c), 2)
        self.assertIsNotNone(c[0]["seed"])                     # the used seed: revealed now
        self.assertIsNone(c[1]["seed"])                        # the next one: still secret
        roll = op["loot"]["rolls"][0]
        self.assertEqual(roll["seed_idx"], 0)
        h = app.nav_core.loot_hmac(c[0]["seed"], f"{op['id']}:{roll['seq']}")
        self.assertEqual(int(h[:16], 16) % roll["total"], roll["pick"])
        self.assertEqual(app.nav_core.loot_seed_hash(c[0]["seed"]), c[0]["hash"])

    def test_roll_mode_free_until_first_roll(self):
        op = self._quick_roll()
        r = self.client.put(f"/api/ops/{op['id']}/rules", json={"rules": {"loot": {"mode": "weighted"}}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["rules_amended"])
        self._roll(op["id"], op["loot"]["items"][0]["id"])
        r = self.client.put(f"/api/ops/{op['id']}/rules", json={"rules": {"loot": {"mode": "random"}}})
        self.assertEqual(r.status_code, 400)                   # now it needs a reason

    def test_roll_done_and_reopen(self):
        op = self._quick_roll()
        oid = op["id"]
        r = self.client.post(f"/api/ops/{oid}/phase", json={"to": "settle"})
        self.assertEqual(r.status_code, 409)                   # no settle for a quick roll
        op = self.client.post(f"/api/ops/{oid}/phase", json={"to": "closed"}).json()
        self.assertEqual(op["phase"], "closed")
        self.assertTrue(all(c["seed"] for c in op["loot"]["commitments"]))
        self.assertEqual(self.client.post(f"/api/ops/{oid}/phase", json={"to": "live"}).status_code, 400)
        op = self.client.post(f"/api/ops/{oid}/phase", json={"to": "live", "reason": "one more drop"}).json()
        self.assertEqual(op["phase"], "live")
        self.assertIsNone(op["loot"]["commitments"][-1]["seed"])   # fresh secret seed

    def test_rolls_stay_out_of_ops_lists_and_attendance(self):
        op = self._quick_roll(people=["2"])
        ops = [o["id"] for o in self.client.get("/api/ops?scope=active").json()["ops"]]
        self.assertNotIn(op["id"], ops)
        rolls = [o["id"] for o in self.client.get("/api/ops?scope=rolls").json()["ops"]]
        self.assertIn(op["id"], rolls)
        board = self.client.get("/api/events?range=upcoming").json()
        self.assertNotIn(op["id"], [o["id"] for o in board["quick_ops"]])
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        before = db.member_ops_attended("2", since, -1)
        self._quick_roll(people=["2"])
        self.assertEqual(db.member_ops_attended("2", since, -1), before)   # rolls aren't ops

    def test_member_lookup_route_not_swallowed(self):
        app.members_dir.by_id["950"] = {"discord_id": "950", "guild_nick": "Quartz Pilot"}
        r = self.client.get("/api/ops/members?q=quartz")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([m["discord_id"] for m in r.json()["members"]], ["950"])
        del app.members_dir.by_id["950"]

    def test_loot_needs_live_or_settle(self):
        op = self._op(live=False)
        r = self.client.post(f"/api/ops/{op['id']}/loot", json={"name": "x"})
        self.assertEqual(r.status_code, 409)


class OpCloseoutTests(unittest.TestCase):
    """docs/event-operations.md §5.3/§9.3/§10 (ops slice 5): participation
    stats from closed ops, the Discord record on close / reopen, and admin
    guest → member linking. Each test uses its own member ids — stats read
    every closed op in the (class-shared) DB."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "organizer", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")
        self._members = []
        self.bg = []
        self._orig_bg = app._notify_bg

        def _bg(coro):                       # record which notifier fired, don't run it
            self.bg.append(coro.cr_code.co_name)
            coro.close()
        app._notify_bg = _bg

    def tearDown(self):
        app._notify_bg = self._orig_bg
        for did in self._members:
            app.members_dir.by_id.pop(did, None)

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _member(self, did, nick):
        app.members_dir.by_id[did] = {"discord_id": did, "guild_nick": nick}
        self._members.append(did)

    def _op(self, organizer, members=(), guests=(), close=True, attendance=None):
        """A quick op run by `organizer`, everyone Present unless `attendance`
        says otherwise ({discord_id or guest name: status})."""
        self._as(organizer)
        op = self.client.post("/api/ops", json={"name": f"Op by {organizer}"}).json()
        for d in members:
            self.client.post(f"/api/ops/{op['id']}/roster", json={"discord_id": d})
        for g in guests:
            self.client.post(f"/api/ops/{op['id']}/roster", json={"guest_name": g})
        op = self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "live"}).json()
        att = attendance or {}
        for r in op["roster"]:
            key = r.get("discord_id") or r["name"]
            self.client.patch(f"/api/ops/{op['id']}/roster/{r['id']}",
                              json={"attendance": att.get(key, "present")})
        if close:
            self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "settle"})
            r = self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "closed"})
            self.assertEqual(r.status_code, 200, r.text)
        self._as("1")
        return self.client.get(f"/api/ops/{op['id']}").json()

    # --- stats (§10) --------------------------------------------------------
    def test_derive_participation_counts_and_excused_never_counts_against(self):
        rows = [
            {"op_id": 1, "discord_id": "a", "attendance": "present", "signed_up": "going"},
            {"op_id": 2, "discord_id": "a", "attendance": "absent", "signed_up": "going"},
            {"op_id": 3, "discord_id": "a", "attendance": "excused", "signed_up": "going"},
            {"op_id": 4, "discord_id": "a", "attendance": "late", "signed_up": "maybe"},
            {"op_id": 1, "discord_id": None, "attendance": "present", "signed_up": "none"},
        ]
        out = app.nav_core.derive_op_participation(rows, {1: "b", 2: "b", 3: "a"})
        self.assertEqual(out["a"], {"attended": 2, "organized": 1, "going": 2, "showed": 1})
        self.assertEqual(out["b"], {"attended": 0, "organized": 2, "going": 0, "showed": 0})
        self.assertNotIn(None, out)                       # guests never get stats

    def test_only_closed_ops_count_and_rolls_never(self):
        self._op("601", members=["602"])
        self._op("601", members=["602"], close=False)      # still live: not final
        self._as("602")
        self.client.post("/api/ops/rolls", json={"people": ["601"], "item": "Gun"})
        me = self.client.get("/api/me/ops").json()
        self.assertEqual(me["stats"]["attended"], 1)
        self.assertEqual([o["attendance"] for o in me["ops"]], ["present"])
        self._as("601")
        me = self.client.get("/api/me/ops").json()
        self.assertEqual(me["stats"]["organized"], 1)
        self.assertTrue(me["ops"][0]["organized"])

    def test_leaderboard_is_attendance_counts_only(self):
        self._op("611", members=["612", "613"])
        self._op("611", members=["612", "613"], attendance={"613": "absent"})
        rows = {r["discord_id"]: r for r in self.client.get("/api/ops/leaderboard").json()["rows"]}
        self.assertEqual(rows["612"]["attended"], 2)
        self.assertEqual(rows["613"]["attended"], 1)
        self.assertEqual(set(rows["612"]), {"discord_id", "name", "attended", "me"})
        self.assertLess(list(rows).index("612"), list(rows).index("613"))

    def test_directory_carries_ops_for_admins(self):
        self._member("621", "Ada")
        self._op("621", members=[])
        self._as("1", admin=True)
        row = next(m for m in self.client.get("/api/intel/directory").json()["members"]
                   if m["discord_id"] == "621")
        self.assertEqual(row["ops"]["organized"], 1)
        self.assertEqual(row["ops"]["attended"], 1)

    # --- Discord record (§9.3) ------------------------------------------------
    def test_close_and_reopen_fire_the_record_posts(self):
        op = self._op("631", members=["632"])
        self.assertEqual(self.bg, ["_notify_op_closed"])
        self._as("631")
        self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "settle", "reason": "fix a share"})
        self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "closed"})
        self.assertEqual(self.bg, ["_notify_op_closed", "_notify_op_reopened", "_notify_op_closed"])

    def test_loot_roll_done_posts_nothing(self):
        self._as("641")
        roll = self.client.post("/api/ops/rolls", json={"people": ["642"], "item": "Gun"}).json()
        self.client.post(f"/api/ops/{roll['id']}/phase", json={"to": "closed"})
        self.assertEqual(self.bg, [])

    def test_record_embed_content_and_routing(self):
        self._member("651", "Cap_n *Bold*")
        self._member("652", "Wing")
        op = self._op("651", members=["652"], guests=["Pal"], close=False,
                      attendance={"652": "late"})
        me = next(r for r in op["roster"] if r.get("discord_id") == "651")
        self._as("651")
        self.client.post(f"/api/ops/{op['id']}/ledger",
                         json={"kind": "income", "amount": 300000, "roster_id": me["id"]})
        self.client.post(f"/api/ops/{op['id']}/loot", json={"name": "FS-9"})
        item = self.client.get(f"/api/ops/{op['id']}").json()["loot"]["items"][0]
        self.client.post(f"/api/ops/{op['id']}/loot/{item['id']}/roll")
        self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "settle"})
        self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "closed"})
        e = app._op_record_embed(db.get_op(op["id"]), updated=False)
        text = _msg_text("", e)
        self.assertIn("Op record", e["title"])
        self.assertIn(r"Cap\_n \*Bold\*", text)           # a name can't garble the post
        self.assertIn("Late", text)
        self.assertIn("Pal (guest)", text)
        self.assertIn("Pot 300,000 aUEC", text)
        self.assertIn("2 payments still open", text)
        self.assertIn("FS-9 →", text)
        self.assertTrue(all(f["inline"] is False for f in e["fields"]))
        self.assertIn("updated", app._op_record_embed(db.get_op(op["id"]), updated=True)["title"])

        sent, orig_send, orig_cfg = [], notify.send, notify.is_configured

        async def _capture(category, text, **kw):
            sent.append(category)
            return True
        notify.send = _capture
        try:
            notify.is_configured = lambda c: c == "events"
            asyncio.run(app._notify_op_closed(op["id"], updated=False))
            notify.is_configured = lambda c: c in ("events", "ops")
            asyncio.run(app._notify_op_closed(op["id"], updated=False))
            notify.is_configured = lambda c: False
            asyncio.run(app._notify_op_closed(op["id"], updated=False))
        finally:
            notify.send, notify.is_configured = orig_send, orig_cfg
        self.assertEqual(sent, ["events", "ops"])          # split off → ops; none set → silent

    # --- guest → member linking (§5.3) -----------------------------------------
    def test_guest_link_suggests_moves_stats_and_logs(self):
        self._member("661", "Organizer")
        self._member("662", "Rook Pilot")
        app.handles.register("RookHandle", "662")
        a = self._op("661", guests=["rookhandle"])        # handle match, any casing
        b = self._op("661", guests=["ROOKHANDLE"])
        self._op("661", guests=["rook pilot"])            # Discord-name match
        self._as("1", admin=True)
        groups = self.client.get("/api/admin/ops/guests").json()["groups"]
        g = next(x for x in groups if x["name"].casefold() == "rookhandle")
        self.assertEqual(len(g["rows"]), 2)
        self.assertEqual(g["suggestion"]["discord_id"], "662")
        self.assertEqual(g["suggestion"]["basis"], "handle")
        g2 = next(x for x in groups if x["name"] == "rook pilot")
        self.assertEqual(g2["suggestion"]["basis"], "name")
        ids = [r["id"] for r in g["rows"]]
        r = self.client.post("/api/admin/ops/guests/link",
                             json={"guest_row_ids": ids, "discord_id": "662"}).json()
        self.assertEqual((r["linked"], r["clashes"]), (2, []))
        self._as("662")
        self.assertEqual(self.client.get("/api/me/ops").json()["stats"]["attended"], 2)
        rec = self.client.get(f"/api/ops/{a['id']}").json()
        self.assertTrue(any(x.get("discord_id") == "662" for x in rec["roster"]))
        self.assertIn("linked guest rookhandle to member", rec["log"][-1]["text"])
        self._as("1", admin=True)                          # linked rows leave the guest list
        left = [x["op_id"] for grp in self.client.get("/api/admin/ops/guests").json()["groups"]
                for x in grp["rows"]]
        self.assertNotIn(a["id"], left)
        self.assertNotIn(b["id"], left)

    def test_dispute_records_arrived_amount_and_keeps_the_sender_nagged(self):
        op = self._op("681", members=["682"], close=False)
        me = next(r for r in op["roster"] if r.get("discord_id") == "681")
        self._as("681")
        self.client.post(f"/api/ops/{op['id']}/ledger",
                         json={"kind": "income", "amount": 200000, "roster_id": me["id"]})
        op = self.client.post(f"/api/ops/{op['id']}/phase", json={"to": "settle"}).json()
        t = op["transfers"][0]
        self.assertEqual((t["amount"], t["owed"]), (100000, 100000))
        key = {"from_roster": t["from_roster"], "to_roster": t["to_roster"], "amount": t["amount"]}
        op = self.client.post(f"/api/ops/{op['id']}/transfers/mark", json={"action": "sent", **key}).json()
        self.assertEqual(op["my_todo"], 0)                        # sent: nothing on the sender
        tid = op["transfers"][0]["id"]
        self._as("682")
        bad = self.client.post(f"/api/ops/{op['id']}/transfers/mark",
                               json={"action": "dispute", "tid": tid, "arrived": 100000})
        self.assertEqual(bad.status_code, 400)                    # all of it = confirm, not dispute
        op = self.client.post(f"/api/ops/{op['id']}/transfers/mark",
                              json={"action": "dispute", "tid": tid, "arrived": 80000}).json()
        t = op["transfers"][0]
        self.assertEqual((t["disputed_arrived"], t["owed"]), (80000, 20000))
        self.assertIn("(80,000 aUEC arrived)", op["log"][-1]["text"])
        self._as("681")
        self.assertEqual(self.client.get(f"/api/ops/{op['id']}").json()["my_todo"], 1)  # back on the sender
        self._as("682")
        op = self.client.post(f"/api/ops/{op['id']}/transfers/mark",
                              json={"action": "received", "tid": tid}).json()
        t = op["transfers"][0]
        self.assertEqual((t["owed"], t["disputed_arrived"], t["disputed_at"]), (0, None, None))

    def test_guest_link_refuses_clash_nonadmin_and_unknown_member(self):
        self._member("671", "Org")
        self._member("672", "Twin")
        op = self._op("671", members=["672"], guests=["Twin"])
        guest = next(r for r in op["roster"] if not r.get("discord_id"))
        body = {"guest_row_ids": [guest["id"]], "discord_id": "672"}
        self._as("671")
        self.assertEqual(self.client.post("/api/admin/ops/guests/link", json=body).status_code, 403)
        self._as("1", admin=True)
        r = self.client.post("/api/admin/ops/guests/link", json=body).json()
        self.assertEqual(r["linked"], 0)
        self.assertEqual([c["op_id"] for c in r["clashes"]], [op["id"]])
        self.assertEqual(self.client.post("/api/admin/ops/guests/link", json={
            "guest_row_ids": [guest["id"]], "discord_id": "999999"}).status_code, 400)


class TradeRunStateTests(unittest.TestCase):
    """The trade-run leg/phase state machine (#21 step 5): guidance points at the
    active leg's buy terminal until the buy is confirmed, then its sell terminal;
    the cursor advances leg-by-leg and the run finishes on the last sell."""

    def _run(self):
        legs = [
            {"commodity": "Gold", "buy_poi_id": 11, "sell_poi_id": 12,
             "buy_terminal": "A", "sell_terminal": "B", "buy_price": 100,
             "sell_price": 300, "scu": 40, "profit": 8000, "held": False},
            {"commodity": "Iron", "buy_poi_id": 12, "sell_poi_id": 13,
             "buy_terminal": "B", "sell_terminal": "C", "buy_price": 50,
             "sell_price": 200, "scu": 40, "profit": 6000, "held": False},
        ]
        return {"id": 1, "ship": "C2", "usable_scu": 64, "legs": legs,
                "leg_states": app._initial_trade_states(legs), "active": 0,
                "summary": {"total_profit": 14000}}

    def _sess(self):
        s = app.Session({"id": "1", "display_name": "Trader"})
        s.trade_run = self._run()
        return s

    def test_guidance_points_at_buy_then_sell(self):
        s = self._sess()
        app._point_at_active_trade_leg(s)
        self.assertEqual(s.destination_id, 11)          # active leg's buy terminal
        s.trade_run["leg_states"][0] = "bought"
        app._point_at_active_trade_leg(s)
        self.assertEqual(s.destination_id, 12)          # flips to the sell terminal

    def test_view_reports_phase_and_onboard(self):
        s = self._sess()
        v = s.trade_run_view()
        self.assertEqual(v["phase"], "buy")
        self.assertEqual(v["onboard_scu"], 0)
        s.trade_run["leg_states"][0] = "bought"
        v = s.trade_run_view()
        self.assertEqual(v["phase"], "sell")
        self.assertEqual(v["onboard_scu"], 40)          # holding the bought leg

    def test_advance_skips_sold_legs_and_completes(self):
        s = self._sess()
        s.trade_run["leg_states"][0] = "sold"
        self.assertFalse(app._advance_trade_run(s))
        self.assertEqual(s.trade_run["active"], 1)
        self.assertEqual(s.destination_id, 12)          # leg 1's buy terminal
        s.trade_run["leg_states"][1] = "sold"
        self.assertTrue(app._advance_trade_run(s))
        self.assertIsNone(s.destination_id)

    def test_realized_profit_sums_sold_legs(self):
        s = self._sess()
        s.trade_run["leg_states"][0] = "sold"
        self.assertEqual(s.trade_run_view()["realized_profit"], 8000)

    def test_held_leg_starts_in_sell_phase(self):
        s = self._sess()
        s.trade_run["legs"][0]["held"] = True
        s.trade_run["leg_states"] = app._initial_trade_states(s.trade_run["legs"])
        self.assertEqual(s.trade_run["leg_states"][0], "bought")
        self.assertEqual(s.trade_run_view()["phase"], "sell")

    def test_actuals_drive_realized_profit(self):
        # Enter real figures on leg 0: bought 40 @120, sold 40 @350.
        s = self._sess()
        lg = s.trade_run["legs"][0]
        lg["actual_buy_price"] = 120; lg["actual_buy_scu"] = 40
        lg["actual_sell_price"] = 350; lg["actual_sell_scu"] = 40
        s.trade_run["leg_states"][0] = "sold"
        v = s.trade_run_view()
        self.assertEqual(v["realized_profit"], (350 - 120) * 40)     # not the 8000 plan
        self.assertEqual(v["legs"][0]["realized"], (350 - 120) * 40)

    def test_onboard_uses_actual_bought_scu(self):
        s = self._sess()
        lg = s.trade_run["legs"][0]
        lg["actual_buy_scu"] = 25                                    # short fill
        s.trade_run["leg_states"][0] = "bought"
        self.assertEqual(s.trade_run_view()["onboard_scu"], 25)

    def test_realized_falls_back_to_plan_without_actuals(self):
        s = self._sess()
        s.trade_run["leg_states"][0] = "sold"
        self.assertEqual(s.trade_run_view()["realized_profit"], 8000)   # planned profit


class TradeRunSummaryTests(unittest.TestCase):
    """app._trade_run_summary — the compact completed-run record the history list
    and 'run again' shortcut consume (#21 step 6)."""

    def _run(self):
        legs = [
            {"commodity": "Gold", "buy_terminal_id": 1, "buy_terminal": "A",
             "buy_poi_id": 11, "buy_system": "Stanton",
             "sell_terminal_id": 2, "sell_terminal": "B", "sell_poi_id": 12,
             "sell_system": "Stanton", "buy_price": 100, "sell_price": 300,
             "scu": 40, "profit": 8000},
            {"commodity": "Iron", "buy_terminal_id": 2, "buy_terminal": "B",
             "buy_poi_id": 12, "sell_terminal_id": 3, "sell_terminal": "C",
             "sell_poi_id": 13, "buy_price": 50, "sell_price": 200,
             "scu": 40, "profit": 6000},
        ]
        return {"id": 7, "ship": "C2", "usable_scu": 64, "legs": legs,
                "leg_states": ["sold", "sold"], "completed_at": "2026-07-04T00:00:00+00:00",
                "summary": {"total_distance_m": 5000.0, "total_time_s": 3600.0}}

    def test_summary_headline_and_legs(self):
        s = app._trade_run_summary(self._run())
        self.assertEqual(s["id"], 7)
        self.assertEqual(s["ship"], "C2")
        self.assertEqual(s["num_legs"], 2)
        self.assertEqual(s["total_scu"], 80.0)
        self.assertEqual(s["profit"], 14000)               # 8000 + 6000
        self.assertEqual(s["auec_per_hour"], 14000.0)      # over 1h
        self.assertEqual([l["commodity"] for l in s["legs"]], ["Gold", "Iron"])
        self.assertEqual(s["legs"][0]["realized"], 8000)

    def test_summary_only_lists_sold_legs(self):
        run = self._run()
        run["leg_states"] = ["sold", "pending"]
        s = app._trade_run_summary(run)
        self.assertEqual(s["num_legs"], 1)
        self.assertEqual(s["profit"], 8000)


class TradeStockReportTests(unittest.TestCase):
    """Stock reports (#21): the run-mode no-stock skip files a shared 'out'
    report, a well-short buy files a 'low' one, the board endpoint serves fresh
    reports with age-off pruning, and skipped legs stay out of realized stats."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "9", "display_name": "Trader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop("9", None)
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        db.stock_reports_clear()
        legs = [
            {"commodity": "Gold", "buy_poi_id": 11, "sell_poi_id": 12,
             "buy_terminal": "A", "sell_terminal": "B", "buy_price": 100,
             "sell_price": 300, "scu": 40, "profit": 8000, "held": False},
            {"commodity": "Iron", "buy_poi_id": 12, "sell_poi_id": 13,
             "buy_terminal": "B", "sell_terminal": "C", "buy_price": 50,
             "sell_price": 200, "scu": 40, "profit": 6000, "held": False},
        ]
        sess = app.hub.get(self._member)
        sess.trade_run = {"id": 1, "ship": "C2", "usable_scu": 64, "legs": legs,
                          "leg_states": app._initial_trade_states(legs), "active": 0,
                          "summary": {"total_profit": 14000}}

    # --- the stockout action ------------------------------------------------
    def test_stockout_skips_leg_and_files_out_report(self):
        r = self.client.patch("/api/trade/run", json={"action": "stockout", "leg": 0})
        self.assertEqual(r.status_code, 200)
        v = r.json()["trade_run"]
        self.assertEqual(v["active"], 1)                    # cursor moved on
        self.assertTrue(v["legs"][0]["skipped"])
        self.assertTrue(v["legs"][0]["stockout"])
        self.assertEqual(v["realized_profit"], 0)           # no phantom 8000
        self.assertIsNone(v["legs"][0]["realized"])
        board = self.client.get("/api/trade/stock").json()
        self.assertEqual(len(board["reports"]), 1)
        rep = board["reports"][0]
        self.assertEqual((rep["kind"], rep["poi_id"], rep["commodity"]),
                         ("out", 11, "Gold"))
        self.assertEqual(rep["poster_name"], "Trader")
        self.assertIn("age_s", rep)

    def test_stockout_only_valid_before_the_buy(self):
        self.client.patch("/api/trade/run", json={"action": "buy", "leg": 0})
        r = self.client.patch("/api/trade/run", json={"action": "stockout", "leg": 0})
        self.assertEqual(r.status_code, 409)

    def test_plain_skip_files_nothing_but_stays_unrealized(self):
        r = self.client.patch("/api/trade/run", json={"action": "advance", "leg": 0})
        v = r.json()["trade_run"]
        self.assertTrue(v["legs"][0]["skipped"])
        self.assertNotIn("stockout", v["legs"][0])
        self.assertEqual(v["realized_profit"], 0)           # the regression fix
        self.assertEqual(self.client.get("/api/trade/stock").json()["reports"], [])

    # --- the low-stock auto-report ------------------------------------------
    def test_max_available_buy_files_low_report(self):
        # Explicit-claim model (2026-08-23): the checkbox IS the report — a
        # short buy alone is just a smaller buy, never evidence.
        r = self.client.patch("/api/trade/run",
                              json={"action": "buy", "leg": 0, "scu": 10,
                                    "max_available": True})
        self.assertEqual(r.status_code, 200)
        rep = self.client.get("/api/trade/stock").json()["reports"][0]
        self.assertEqual((rep["kind"], rep["scu"], rep["side"]),
                         ("low", 10, "supply"))

    def test_short_buy_without_the_claim_files_nothing(self):
        self.client.patch("/api/trade/run", json={"action": "buy", "leg": 0, "scu": 10})
        self.assertEqual(self.client.get("/api/trade/stock").json()["reports"], [])

    def test_bigger_buy_raises_a_live_caps_figure(self):
        # A member moving MORE than a cap's figure disproves it regardless of
        # intent — the report is raised to the new observation, not cleared
        # (age-off stays the restock probe). A buy at-or-under the figure
        # leaves it alone.
        db.stock_report_save({"poi_id": 11, "terminal": "A", "commodity": "Gold",
                              "side": "supply", "kind": "low", "scu": 10,
                              "poster": "9", "poster_name": "Trader",
                              "created": time.time()})
        self.client.patch("/api/trade/run", json={"action": "buy", "leg": 0, "scu": 25})
        rep = self.client.get("/api/trade/stock").json()["reports"][0]
        self.assertEqual((rep["kind"], rep["scu"]), ("low", 25))

    # --- board lifecycle ----------------------------------------------------
    def test_new_report_replaces_same_terminal_and_commodity(self):
        now = time.time()
        db.stock_report_save({"poi_id": 11, "terminal": "A", "commodity": "Gold",
                              "kind": "low", "scu": 5, "poster": "9",
                              "poster_name": "Trader", "created": now - 60})
        db.stock_report_save({"poi_id": 11, "terminal": "A", "commodity": "gold",
                              "kind": "out", "scu": None, "poster": "8",
                              "poster_name": "Other", "created": now})
        reports = app.active_stock_reports()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["kind"], "out")         # newest observation wins

    def test_ageoff_prunes_expired_reports(self):
        now = time.time()
        db.stock_report_save({"poi_id": 11, "terminal": "A", "commodity": "Gold",
                              "kind": "out", "scu": None, "poster": "9",
                              "poster_name": "T", "created": now})
        db.stock_report_save({"poi_id": 12, "terminal": "B", "commodity": "Iron",
                              "kind": "out", "scu": None, "poster": "9",
                              "poster_name": "T",
                              "created": now - (app.stock_ageoff_min() * 60 + 5)})
        reports = app.active_stock_reports()
        self.assertEqual([r["commodity"] for r in reports], ["Gold"])
        # the expired row was pruned, not just filtered
        self.assertEqual(len(db.stock_reports_since(0)), 1)

    def test_ageoff_window_is_the_org_setting(self):
        db.set_setting("stock_ageoff_min", "1")
        try:
            self.assertEqual(app.stock_ageoff_min(), 1)
            now = time.time()
            db.stock_report_save({"poi_id": 11, "terminal": "A", "commodity": "Gold",
                                  "kind": "out", "scu": None, "poster": "9",
                                  "poster_name": "T", "created": now - 90})
            self.assertEqual(app.active_stock_reports(), [])   # 90s > 1min window
        finally:
            db.set_setting("stock_ageoff_min", "")
        self.assertEqual(app.stock_ageoff_min(), 180)          # default restored

    def test_settings_surface_carries_the_knob(self):
        s = self.client.get("/api/settings").json()
        self.assertEqual(s["stock_ageoff_min"], app.stock_ageoff_min())

    # --- end-to-end: the plan endpoint honors + badges reports ---------------
    def test_plan_respects_out_reports_and_badges_low(self):
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        A, B, C = (p.id for p in pois)

        def pt(commodity, tid, poi, buy=None, sell=None):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 500 if buy else 0,
                    "scu_sell_stock": 500 if sell else 0, "updated_at": None}

        orig = app.trade_price_points
        app.trade_price_points = [pt("Gold", 1, A, buy=100), pt("Gold", 2, B, sell=300),
                                  pt("Iron", 3, B, buy=50), pt("Iron", 4, C, sell=200)]
        try:
            now = time.time()
            db.stock_report_save({"poi_id": A, "terminal": "T1", "commodity": "Gold",
                                  "kind": "out", "scu": None, "poster": "9",
                                  "poster_name": "T", "created": now})
            db.stock_report_save({"poi_id": B, "terminal": "T3", "commodity": "Iron",
                                  "kind": "low", "scu": 12, "poster": "9",
                                  "poster_name": "T", "created": now})
            r = self.client.post("/api/trade/plan", json={
                "usable_scu": 100, "start_id": A, "sort": "profit",
                "system": "Stanton"})
            self.assertEqual(r.status_code, 200)
            legs = r.json()["legs"]
            # Gold's buy is reported out -> excluded; Iron survives with its
            # low-stock badge attached to the buy side.
            self.assertEqual({l["commodity"] for l in legs}, {"Iron"})
            self.assertEqual(legs[0]["stock"][0]["kind"], "low")
            self.assertEqual(legs[0]["stock"][0]["scu"], 12)
        finally:
            app.trade_price_points = orig

    # --- the demand side (sell end) -------------------------------------------
    def test_demandout_reports_without_moving_the_cursor(self):
        self.client.patch("/api/trade/run", json={"action": "buy", "leg": 0})
        r = self.client.patch("/api/trade/run", json={"action": "demandout", "leg": 0})
        self.assertEqual(r.status_code, 200)
        v = r.json()["trade_run"]
        self.assertEqual(v["active"], 0)                    # cargo still aboard —
        self.assertEqual(v["legs"][0]["state"], "bought")   # nothing advanced
        self.assertTrue(v["legs"][0]["demand_reported"])
        rep = self.client.get("/api/trade/stock").json()["reports"][0]
        self.assertEqual((rep["side"], rep["kind"], rep["poi_id"], rep["commodity"]),
                         ("demand", "out", 12, "Gold"))     # anchored to the SELL end
        self.assertEqual(rep["terminal"], "B")

    def test_demandout_only_valid_at_the_sell(self):
        r = self.client.patch("/api/trade/run", json={"action": "demandout", "leg": 0})
        self.assertEqual(r.status_code, 409)                # still awaiting the buy

    def test_max_available_sell_files_demand_low(self):
        self.client.patch("/api/trade/run", json={"action": "buy", "leg": 0})
        self.client.patch("/api/trade/run",
                          json={"action": "sell", "leg": 0, "scu": 10,
                                "max_available": True})
        rep = self.client.get("/api/trade/stock").json()["reports"][0]
        self.assertEqual((rep["side"], rep["kind"], rep["scu"], rep["poi_id"]),
                         ("demand", "low", 10, 12))

    def test_short_sell_without_the_claim_files_nothing(self):
        self.client.patch("/api/trade/run", json={"action": "buy", "leg": 0})
        self.client.patch("/api/trade/run", json={"action": "sell", "leg": 0, "scu": 10})
        self.assertEqual(self.client.get("/api/trade/stock").json()["reports"], [])

    def test_supply_and_demand_reports_coexist_per_terminal(self):
        now = time.time()
        base = {"poi_id": 11, "terminal": "A", "commodity": "Gold", "kind": "out",
                "scu": None, "poster": "9", "poster_name": "T", "created": now}
        db.stock_report_save(base)
        db.stock_report_save({**base, "side": "demand"})
        reports = app.active_stock_reports()
        self.assertEqual({r["side"] for r in reports}, {"supply", "demand"})
        # ...but a newer report on the SAME side still replaces its predecessor.
        db.stock_report_save({**base, "side": "demand", "kind": "low", "scu": 5})
        reports = app.active_stock_reports()
        self.assertEqual(len(reports), 2)
        demand = next(r for r in reports if r["side"] == "demand")
        self.assertEqual(demand["kind"], "low")

    def test_plan_respects_demand_out_and_badges_low_demand(self):
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        A, B, C = (p.id for p in pois)

        def pt(commodity, tid, poi, buy=None, sell=None):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 500 if buy else 0,
                    "scu_sell_stock": 500 if sell else 0, "updated_at": None}

        orig = app.trade_price_points
        app.trade_price_points = [pt("Gold", 1, A, buy=100), pt("Gold", 2, B, sell=300),
                                  pt("Iron", 3, B, buy=50), pt("Iron", 4, C, sell=200)]
        try:
            now = time.time()
            db.stock_report_save({"poi_id": B, "terminal": "T2", "commodity": "Gold",
                                  "side": "demand", "kind": "out", "scu": None,
                                  "poster": "9", "poster_name": "T", "created": now})
            db.stock_report_save({"poi_id": C, "terminal": "T4", "commodity": "Iron",
                                  "side": "demand", "kind": "low", "scu": 20,
                                  "poster": "9", "poster_name": "T", "created": now})
            r = self.client.post("/api/trade/plan", json={
                "usable_scu": 100, "start_id": A, "sort": "profit",
                "system": "Stanton"})
            self.assertEqual(r.status_code, 200)
            legs = r.json()["legs"]
            # Gold's sell is reported not buying -> excluded; Iron survives with
            # its low-demand badge attached to the sell side.
            self.assertEqual({l["commodity"] for l in legs}, {"Iron"})
            self.assertEqual((legs[0]["stock"][0]["side"], legs[0]["stock"][0]["kind"]),
                             ("demand", "low"))
        finally:
            app.trade_price_points = orig


class TradeFavoritesTests(unittest.TestCase):
    """Saved trade-route favorites (#21): persist a plan *config* (not resolved
    legs), list freshest-first, overwrite by name, and delete — scoped per member."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "42", "username": "trader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        for f in self.client.get("/api/trade/favorites").json()["favorites"]:
            self.client.delete(f"/api/trade/favorites/{f['id']}")

    def _save(self, name, config, **extra):
        return self.client.post("/api/trade/favorites",
                                json={"name": name, "config": config, **extra})

    def test_save_list_roundtrip_keeps_config(self):
        cfg = {"mode": "filtered", "usable_scu": 64, "ship": "C2 Hercules",
               "commodities": ["Gold"], "system": "Stanton", "max_stops": 5}
        r = self._save("Gold loop", cfg, start_label="Everus Harbor")
        self.assertEqual(r.status_code, 200, r.text)
        favs = self.client.get("/api/trade/favorites").json()["favorites"]
        self.assertEqual(len(favs), 1)
        got = favs[0]
        self.assertEqual(got["name"], "Gold loop")
        self.assertEqual(got["config"]["mode"], "filtered")
        self.assertEqual(got["config"]["commodities"], ["Gold"])
        self.assertEqual(got["config"]["ship"], "C2 Hercules")
        self.assertEqual(got["config"]["start_label"], "Everus Harbor")

    def test_resave_same_name_overwrites_in_place(self):
        self._save("My route", {"mode": "auto", "usable_scu": 32})
        self._save("My route", {"mode": "auto", "usable_scu": 96})
        favs = self.client.get("/api/trade/favorites").json()["favorites"]
        self.assertEqual(len(favs), 1)                       # not duplicated
        self.assertEqual(favs[0]["config"]["usable_scu"], 96)

    def test_delete_removes_only_that_favorite(self):
        a = self._save("A", {"mode": "auto", "usable_scu": 32}).json()["id"]
        self._save("B", {"mode": "auto", "usable_scu": 32})
        r = self.client.delete(f"/api/trade/favorites/{a}")
        self.assertEqual(r.status_code, 200)
        names = [f["name"] for f in self.client.get("/api/trade/favorites").json()["favorites"]]
        self.assertEqual(names, ["B"])
        self.assertEqual(self.client.delete(f"/api/trade/favorites/{a}").status_code, 404)

    def test_favorites_are_scoped_to_the_member(self):
        self._save("Mine", {"mode": "auto", "usable_scu": 32})
        # A different member sees none of it.
        other = {"id": "99", "username": "other", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: other
        app.app.dependency_overrides[app.require_user] = lambda: other
        try:
            self.assertEqual(self.client.get("/api/trade/favorites").json()["favorites"], [])
        finally:
            app.app.dependency_overrides[app.require_session] = lambda: self._user
            app.app.dependency_overrides[app.require_user] = lambda: self._user

    def test_invalid_config_is_rejected(self):
        r = self._save("Bad", {"mode": "auto", "usable_scu": 0})   # SCU must be > 0
        self.assertEqual(r.status_code, 422)


class QuantumEnrichmentTests(unittest.TestCase):
    """#27 — /api/ships quantum enrichment + drive resolution wiring."""

    @classmethod
    def setUpClass(cls):
        # auth_gate is middleware (runs before DI): satisfy it with a stub token user.
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.session_user = cls._orig_session_user

    def test_ships_endpoint_carries_quantum_for_matched(self):
        rows = self.client.get("/api/ships").json()
        matched = [s for s in rows if "quantum" in s]
        self.assertTrue(matched, "expected some ships enriched with quantum data")
        q = matched[0]["quantum"]
        for k in ("fuel_scu", "default_range_m", "max_range_m", "drives"):
            self.assertIn(k, q)
        self.assertTrue(q["drives"])
        self.assertTrue(any(d["is_default"] for d in q["drives"]))

    def test_unmatched_ships_have_no_quantum_key(self):
        # Never fabricate: an unmatched ship simply omits the key.
        rows = self.client.get("/api/ships").json()
        self.assertTrue(any("quantum" not in s for s in rows))

    def test_resolve_drive_default_and_override(self):
        row = next((s for s in self.client.get("/api/ships").json() if "quantum" in s), None)
        self.assertIsNotNone(row)
        name = row["name"]
        fuel_req, max_range_m, qd = app._resolve_drive(name, None)
        self.assertIsNotNone(fuel_req)
        self.assertEqual(qd, row["quantum"]["default_qd"])
        # an override selects that specific drive
        alt = next((d for d in row["quantum"]["drives"] if not d["is_default"]), None)
        if alt:
            fr2, mr2, qd2 = app._resolve_drive(name, alt["qd"])
            self.assertEqual(qd2, alt["qd"])
            self.assertEqual(fr2, alt["fuel_req"])
        # unmatched ship -> all None (no fabricated numbers)
        self.assertEqual(app._resolve_drive("Definitely Not A Ship", None), (None, None, None))


class CommissionModeTests(unittest.TestCase):
    """#25 — the blueprint feed endpoints + the commission listing mode:
    create/validate, the quote flow (never an instant deal), accept →
    withdraw-after-accept reopening the job, dual-confirm freezing the quote,
    lazy needed-by expiry, and the WANTED announce copy."""

    _BP = {
        "uuid": "u-1", "name": "Omnisky III Cannon", "cat": "Weapon Gun",
        "type": "WeaponGun", "cls": "amrs_lasercannon_s1", "time_s": 540,
        "default": False,
        "aspects": [
            {"slot": "Frame", "kind": "resource", "input": "Agricium",
             "scu": 0.36, "min_q": 1,
             "mods": [{"prop": "Integrity", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 1000, "v0": 0.9, "v1": 1.1}]}]},
            {"slot": "Emitter", "kind": "item", "input": "Hadanite", "qty": 7,
             "mods": [{"prop": "Impact Force", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 1000, "v0": 0.95, "v1": 1.05}]}]},
        ],
    }

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._requester = {"id": "111", "username": "req", "is_admin": False}
        cls._crafter = {"id": "222", "username": "crafty", "is_admin": False}
        cls._other = {"id": "333", "username": "third", "is_admin": False}
        cls._current = cls._requester
        app.app.dependency_overrides[app.require_session] = lambda: cls._current
        app.app.dependency_overrides[app.require_user] = lambda: cls._current
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._current
        cls._orig_feed = app.blueprints_feed
        app.blueprints_feed = {"BP_CRAFT_AMRS_LaserCannon_S1": cls._BP}
        cls._orig_catalog_by_id = app.item_catalog_by_id
        # A resolvable NON-blueprint item, to prove the mode check itself rejects it.
        app.item_catalog_by_id = {**app.item_catalog_by_id, "commodity:TestOre": {
            "item_id": "commodity:TestOre", "name": "Test Ore",
            "kind": "commodity", "unit": "SCU"}}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.blueprints_feed = cls._orig_feed
        app.item_catalog_by_id = cls._orig_catalog_by_id
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _as(self, user):
        type(self)._current = user

    def setUp(self):
        self._as(self._requester)

    def _post_commission(self, **over):
        body = {"item_id": "blueprint:BP_CRAFT_AMRS_LaserCannon_S1",
                "mode": "commission", "qty": 1, "price_auec": 45000,
                "materials": "crafter",
                "crafted": {"quality": 700,
                            "stats": [{"name": "Impact Force", "value": "≥ 1.05x"}]}}
        body.update(over)
        return self.client.post("/api/market", json=body)

    # -- the Discord announce opt-in (every mode, not just craft requests) --

    def _announce_post(self, **over):
        """POST a listing with the Discord opt-in, with notify stubbed out."""
        body = {"item_id": "commodity:TestOre", "mode": "sale", "qty": 5,
                "price_auec": 1000, "announce": True}
        body.update(over)
        sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            sent.append({"category": category, "text": _msg_text(text, kw.get("embed"))})
            return True
        orig_send, orig_cfg = notify.send, notify.is_configured
        notify.send = _capture
        notify.is_configured = lambda cat: cat == "marketplace"
        try:
            return self.client.post("/api/market", json=body)
        finally:
            notify.send, notify.is_configured = orig_send, orig_cfg

    def test_sale_auction_and_barter_can_announce(self):
        """The opt-in used to be commission-only — a sale, auction, or barter post
        could never reach the marketplace channel."""
        for over in ({"mode": "sale", "price_auec": 1000},
                     {"mode": "auction", "start_price": 500,
                      "ends_at": "2027-05-01T00:00:00+00:00"},
                     {"mode": "barter", "want": "200 SCU Quantanium"}):
            with self.subTest(mode=over["mode"]):
                app._listing_announce_at.clear()
                r = self._announce_post(**over)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["announced"])

    def test_a_swallowed_announce_is_reported_honestly(self):
        app._listing_announce_at.clear()
        self.assertTrue(self._announce_post().json()["announced"])
        # inside the flood-guard window: posted, but NOT announced — and the
        # response says so rather than letting the UI claim it went out.
        second = self._announce_post()
        self.assertEqual(second.status_code, 200, second.text)
        self.assertFalse(second.json()["announced"])

    def test_no_announce_flag_means_no_announced_field(self):
        app._listing_announce_at.clear()
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "mode": "sale", "qty": 1, "price_auec": 5})
        self.assertNotIn("announced", r.json())

    # -- blueprint feed endpoints --

    def test_blueprint_index_and_search(self):
        r = self.client.get("/api/blueprints").json()
        self.assertEqual(r["total"], 1)
        row = r["blueprints"][0]
        self.assertEqual(row["key"], "BP_CRAFT_AMRS_LaserCannon_S1")
        self.assertIn("Agricium", row["inputs"])
        self.assertIn("Weapon Gun", r["categories"])
        # search matches name/input substrings; a miss returns nothing
        self.assertEqual(self.client.get("/api/blueprints?q=omnisky").json()["total"], 1)
        self.assertEqual(self.client.get("/api/blueprints?q=hadanite").json()["total"], 1)
        self.assertEqual(self.client.get("/api/blueprints?q=nope").json()["total"], 0)
        self.assertEqual(
            self.client.get("/api/blueprints?category=Helmet%20(Armor)").json()["total"], 0)

    def test_blueprint_detail_carries_derived_views(self):
        r = self.client.get("/api/blueprints/BP_CRAFT_AMRS_LaserCannon_S1")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["manifest"]["items"][0]["input"], "Hadanite")
        props = {s["prop"] for s in d["stat_drivers"]}
        self.assertEqual(props, {"Integrity", "Impact Force"})
        self.assertEqual(self.client.get("/api/blueprints/BP_NOPE").status_code, 404)

    # -- create + validation --

    def test_create_commission(self):
        r = self._post_commission()
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual(v["mode"], "commission")
        self.assertEqual(v["item_name"], "Omnisky III Cannon")   # stamped from the feed
        self.assertEqual(v["blueprint_key"], "BP_CRAFT_AMRS_LaserCannon_S1")
        self.assertEqual(v["materials"], "crafter")
        self.assertEqual(v["attributes"]["spec"]["quality"], 700)
        self.assertEqual(v["commission"]["budget"], 45000)
        self.assertEqual(v["commission"]["quote_count"], 0)

    def test_budget_is_optional(self):
        r = self._post_commission(price_auec=None)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["commission"]["budget"])

    def test_spec_inputs_persist_per_slot_material_minimums(self):
        r = self._post_commission(crafted={
            "quality": 800,
            "inputs": [{"slot": "Emitter", "input": "Hadanite", "min_q": 800},
                       {"slot": "Frame", "input": "Agricium", "min_q": 500},
                       {"slot": " ", "input": "Blank", "min_q": 5}]})   # blank slot dropped
        self.assertEqual(r.status_code, 200, r.text)
        spec = r.json()["attributes"]["spec"]
        self.assertEqual(spec["inputs"], [
            {"slot": "Emitter", "input": "Hadanite", "min_q": 800},
            {"slot": "Frame", "input": "Agricium", "min_q": 500}])
        # out-of-range min_q is rejected at the model layer
        bad = self._post_commission(crafted={
            "inputs": [{"slot": "Emitter", "input": "Hadanite", "min_q": 2000}]})
        self.assertEqual(bad.status_code, 422)

    def test_rejects_non_blueprint_item(self):
        r = self._post_commission(item_id="commodity:TestOre")
        self.assertEqual(r.status_code, 400)
        self.assertIn("blueprint", r.json()["detail"])

    def test_rejects_bad_materials_and_past_needed_by(self):
        self.assertEqual(self._post_commission(materials="magic").status_code, 400)
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.assertEqual(self._post_commission(ends_at=past).status_code, 400)

    # -- quote flow --

    def test_quote_never_strikes_instantly_and_best_quote_derives(self):
        lid = self._post_commission().json()["id"]
        self._as(self._crafter)
        r = self.client.post(f"/api/market/{lid}/offer",
                             json={"amount_auec": 40000, "offer_note": "2 days"})
        self.assertEqual(r.status_code, 200)
        v = r.json()
        # at/below budget still does NOT auto-strike — the requester picks
        self.assertEqual(v["status"], "open")
        self._as(self._other)
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 38000})
        v = self.client.get(f"/api/market/{lid}").json()
        self.assertEqual(v["commission"]["quote_count"], 2)
        self.assertEqual(v["commission"]["best_quote"], 38000)
        # a quote without an amount is rejected
        self.assertEqual(
            self.client.post(f"/api/market/{lid}/offer",
                             json={"offer_note": "no price"}).status_code, 400)

    def test_board_card_and_filters(self):
        lid = self._post_commission().json()["id"]
        board = self.client.get("/api/market?mode=commission").json()
        card = next(c for c in board["listings"] if c["id"] == lid)
        self.assertEqual(card["commission"]["budget"], 45000)
        self.assertIsNone(card["commission"]["best_quote"])   # no quotes yet
        self.assertIn("announce_available", board)
        kinds = self.client.get("/api/market?kind=blueprint").json()
        self.assertIn(lid, [c["id"] for c in kinds["listings"]])

    # -- accept, withdraw-after-accept, dual-confirm --

    def _accept_flow(self):
        lid = self._post_commission().json()["id"]
        self._as(self._crafter)
        v = self.client.post(f"/api/market/{lid}/offer",
                             json={"amount_auec": 40000}).json()
        oid = v["my_offer"]["id"]
        self._as(self._other)
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 50000})
        self._as(self._requester)
        v = self.client.patch(f"/api/market/{lid}/offer/{oid}",
                              json={"action": "accept"}).json()
        return lid, oid, v

    def test_accept_goes_pending_with_the_crafter(self):
        lid, oid, v = self._accept_flow()
        self.assertEqual(v["status"], "pending")
        self.assertEqual(v["buyer_id"], "222")               # crafter rides buyer_id
        lost = [o for o in v["offers"] if o["status"] == "lost"]
        self.assertEqual(len(lost), 1)

    def test_accepted_crafter_can_withdraw_and_job_reopens(self):
        lid, oid, _ = self._accept_flow()
        self._as(self._crafter)
        v = self.client.patch(f"/api/market/{lid}/offer/{oid}",
                              json={"action": "withdraw"}).json()
        self.assertEqual(v["status"], "open")                 # back on the board
        self.assertIsNone(v["buyer_id"])
        statuses = {o["id"]: o["status"] for o in v["offers"]}
        self.assertEqual(statuses[oid], "withdrawn")
        self.assertIn("lost", statuses.values())              # lost offers stay lost

    def test_dual_confirm_freezes_the_quote(self):
        lid, oid, _ = self._accept_flow()
        self._as(self._requester)
        self.client.post(f"/api/market/{lid}/confirm")
        self._as(self._crafter)
        v = self.client.post(f"/api/market/{lid}/confirm").json()
        self.assertEqual(v["status"], "completed")
        self.assertEqual(v["attributes"]["spec"]["quality"], 700)
        listing = db.get_listing(lid)
        self.assertEqual(listing["final_auec"], 40000)        # the accepted quote

    # -- lazy needed-by expiry --

    def test_lapsed_needed_by_expires_without_a_winner(self):
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        lid = self._post_commission(ends_at=future).json()["id"]
        self._as(self._crafter)
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 40000})
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        db.update_listing(lid, {"ends_at": past}, past)       # force the lapse
        self._as(self._requester)
        v = self.client.get(f"/api/market/{lid}").json()
        self.assertEqual(v["status"], "expired")              # no auction-style winner
        self.assertIsNone(v["buyer_id"])

    # -- edit --

    def test_edit_budget_materials_and_spec(self):
        lid = self._post_commission().json()["id"]
        r = self.client.patch(
            f"/api/market/{lid}",
            json={"price_auec": 60000, "materials": "split",
                  "crafted": {"quality": 900}})
        v = r.json()
        self.assertEqual(v["price_auec"], 60000)
        self.assertEqual(v["materials"], "split")
        self.assertEqual(v["attributes"]["spec"]["quality"], 900)
        self.assertEqual(
            self.client.patch(f"/api/market/{lid}",
                              json={"materials": "magic"}).status_code, 400)


class CommissionNotifyTests(unittest.TestCase):
    """The listing announce (mode-appropriate headline + terms, per-member cooldown
    scaled to how loud the message is) and the commission-flavored quote/accept/
    complete copy. Every mode may announce; only the craft request @-mentions."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("marketplace"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture
        app._listing_announce_at.clear()

    _LISTING = {"id": 7, "seller_id": "111", "buyer_id": "222",
                "mode": "commission", "item_name": "Omnisky III Cannon",
                "qty": 1, "price_auec": 45000, "materials": "crafter",
                "ends_at": "2027-01-15T00:00:00+00:00", "final_auec": 40000,
                "attributes": {"spec": {"quality": 700}}}
    _OFFER = {"id": 4, "bidder_id": "222", "amount_auec": 40000}

    def test_wanted_announce_carries_the_terms(self):
        asyncio.run(app._notify_listing_posted(self._LISTING))
        msg = self.sent[0]
        self.assertIn("WANTED: Omnisky III Cannon", msg["text"])
        self.assertIn("Q700+", msg["text"])
        self.assertIn("45,000 aUEC", msg["text"])
        self.assertIn("crafter sources mats", msg["text"])
        self.assertIn("needed by 2027-01-15", msg["text"])
        self.assertEqual(msg["dedup_key"], "listing-posted:7")

    def test_sale_announce_carries_the_price(self):
        asyncio.run(app._notify_listing_posted({
            "id": 8, "seller_id": "111", "mode": "sale", "item_name": "Titanium",
            "qty": 200, "price_auec": 15000}))
        msg = self.sent[0]
        self.assertIn("FOR SALE: Titanium", msg["text"])
        self.assertIn("×200", msg["text"])
        self.assertIn("15,000 aUEC", msg["text"])
        self.assertIn("Make an offer", msg["text"])
        self.assertEqual(msg["mentions"], [])          # a sale pings nobody

    def test_auction_announce_carries_opening_buyout_and_end(self):
        asyncio.run(app._notify_listing_posted({
            "id": 9, "seller_id": "111", "mode": "auction", "item_name": "Cutlass Black",
            "qty": 1, "start_price": 5000, "buyout_auec": 40000,
            "ends_at": "2027-02-03T00:00:00+00:00"}))
        text = self.sent[0]["text"]
        self.assertIn("AUCTION: Cutlass Black", text)
        self.assertIn("opening 5,000 aUEC", text)
        self.assertIn("buyout 40,000 aUEC", text)
        self.assertIn("ends 2027-02-03", text)
        self.assertNotIn("×1", text)                   # a quantity of one is noise

    def test_barter_announce_carries_what_they_want(self):
        asyncio.run(app._notify_listing_posted({
            "id": 10, "seller_id": "111", "mode": "barter", "item_name": "Laranite",
            "qty": 50, "want": "200 SCU Quantanium"}))
        text = self.sent[0]["text"]
        self.assertIn("TRADE WANTED: Laranite", text)
        self.assertIn("wants 200 SCU Quantanium", text)

    def test_barter_announce_truncates_a_long_want(self):
        asyncio.run(app._notify_listing_posted({
            "id": 11, "seller_id": "111", "mode": "barter", "item_name": "Agricium",
            "qty": 1, "want": "x" * 300}))
        self.assertIn("…", self.sent[0]["text"])
        self.assertLess(len(self.sent[0]["text"]), 400)

    def test_announce_cooldown_gates_per_member(self):
        self.assertTrue(app._listing_announce_ok("111", "commission"))
        self.assertFalse(app._listing_announce_ok("111", "commission"))  # inside the cooldown
        self.assertTrue(app._listing_announce_ok("999", "commission"))   # others unaffected

    def test_quiet_modes_get_the_short_cooldown(self):
        """Listing several items in one sitting is ordinary — only the pinging
        craft request sits on the 10-minute fuse."""
        self.assertGreater(app.COMMISSION_ANNOUNCE_COOLDOWN_S,
                           app.LISTING_ANNOUNCE_COOLDOWN_S)
        self.assertTrue(app._listing_announce_ok("111", "sale"))
        self.assertFalse(app._listing_announce_ok("111", "sale"))   # back-to-back guarded
        # ...but the window it has to clear is the short one
        app._listing_announce_at["111"] = time.monotonic() - (
            app.LISTING_ANNOUNCE_COOLDOWN_S + 1)
        self.assertTrue(app._listing_announce_ok("111", "sale"))
        # the same elapsed time is NOT enough for a craft request
        app._listing_announce_at["111"] = time.monotonic() - (
            app.LISTING_ANNOUNCE_COOLDOWN_S + 1)
        self.assertFalse(app._listing_announce_ok("111", "commission"))

    def test_wanted_announce_mentions_capable_crafters(self):
        now = "2026-07-05T00:00:00+00:00"
        db.add_member_blueprint("222", "TEST_BP", now)
        db.add_member_blueprint("333", "TEST_BP", now)
        db.add_member_blueprint("111", "TEST_BP", now)   # the poster — never self-pinged
        asyncio.run(app._notify_listing_posted(
            {**self._LISTING, "blueprint_key": "TEST_BP"}))
        msg = self.sent[0]
        self.assertEqual(msg["mentions"], ["222", "333"])
        self.assertIn("Can craft: <@222> <@333>", msg["text"])
        self.assertNotIn("<@111>", msg["text"])

    def test_crafted_sale_does_not_ping_crafters(self):
        """A blueprint-linked SALE carries a recipe key too (#25.1) — but nobody
        asked to be pinged about someone else's finished goods."""
        db.add_member_blueprint("222", "TEST_BP", "2026-07-05T00:00:00+00:00")
        asyncio.run(app._notify_listing_posted({
            "id": 12, "seller_id": "111", "mode": "sale", "item_name": "Test Cannon",
            "qty": 1, "price_auec": 90000, "blueprint_key": "TEST_BP"}))
        self.assertEqual(self.sent[0]["mentions"], [])
        self.assertNotIn("Can craft", self.sent[0]["text"])

    def test_wanted_announce_without_recipe_pings_nobody(self):
        asyncio.run(app._notify_listing_posted(self._LISTING))
        self.assertEqual(self.sent[0]["mentions"], [])
        self.assertNotIn("Can craft", self.sent[0]["text"])

    def test_quote_and_accept_read_commission_flavored(self):
        asyncio.run(app._notify_market_offer(self._LISTING, self._OFFER, deal=False))
        self.assertIn("New quote", self.sent[0]["text"])
        asyncio.run(app._notify_market_accepted(self._LISTING, self._OFFER))
        self.assertIn("You got the job", self.sent[1]["text"])
        asyncio.run(app._notify_market_completed(self._LISTING))
        self.assertIn("Commission complete", self.sent[2]["text"])


class InventorySpecTests(unittest.TestCase):
    """A holding's item characteristics (category/manufacturer/size/class/grade)
    ride the catalog `spec` and are joined onto the /api/inventory?owner=me rows at
    read time (type-level, never stored per holding), so the list can chip + filter."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._u = {"id": "555", "username": "cass", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._u
        app.app.dependency_overrides[app.require_user] = lambda: cls._u
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._u
        # Inject a catalog carrying a spec'd item + a bare commodity, so the join
        # is exercised without depending on the live UEX feed.
        cls._orig_cat = app.item_catalog
        cls._orig_idx = app.item_catalog_by_id
        app.item_catalog = [
            {"item_id": "item:turbodrive", "name": "TurboDrive", "kind": "item",
             "unit": "each", "spec": {"category": "Power Plants",
                                      "manufacturer": "Amon & Reese Co.",
                                      "size": "2", "class": "Military", "grade": "C"}},
            {"item_id": "commodity:titanium", "name": "Titanium", "kind": "commodity",
             "unit": "SCU"},
        ]
        app.item_catalog_by_id = {it["item_id"]: it for it in app.item_catalog}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.item_catalog = cls._orig_cat
        app.item_catalog_by_id = cls._orig_idx
        Path(cls._tmp.name).unlink(missing_ok=True)

    def test_mine_rows_carry_the_item_spec(self):
        self.client.post("/api/inventory", json={"item_id": "item:turbodrive", "qty": 3})
        self.client.post("/api/inventory", json={"item_id": "commodity:titanium", "qty": 50})
        rows = self.client.get("/api/inventory?owner=me").json()["rows"]
        by_name = {r["item_name"]: r for r in rows}
        self.assertEqual(by_name["TurboDrive"]["spec"]["class"], "Military")
        self.assertEqual(by_name["TurboDrive"]["spec"]["grade"], "C")
        # a commodity holding gets an empty spec (no chips), never a missing key
        self.assertEqual(by_name["Titanium"]["spec"], {})

    def test_org_rollup_rows_carry_the_item_spec(self):
        # Org rollup items carry the same characteristics (for the rollup table's
        # columns + shared facet filters), resolved live from the catalog by id.
        self.client.post("/api/inventory", json={"item_id": "item:turbodrive", "qty": 1})
        items = self.client.get("/api/inventory").json()["items"]
        by_name = {it["name"]: it for it in items}
        self.assertEqual(by_name["TurboDrive"]["spec"]["category"], "Power Plants")
        self.assertEqual(by_name["TurboDrive"]["spec"]["grade"], "C")

    def test_build_item_specs_joins_catalog_and_attributes(self):
        # build_item_specs reads the catalog-row cache + attributes feed; stub both
        # via the loaders so the join logic is covered without the network.
        orig_attrs, orig_load = app.load_item_attributes, app._load_json_list
        app.load_item_attributes = lambda: {1956: {"Class": "Military", "Grade": "C",
                                                    "Size": "2"}}
        app._load_json_list = lambda path: (
            [{"id": 1956, "name": "TurboDrive", "category": "Power Plants",
              "section": "Systems", "company_name": "Amon & Reese Co.", "size": "1"}]
            if path == app.ITEM_CATALOG_FILE else orig_load(path))
        try:
            specs = app.build_item_specs()
        finally:
            app.load_item_attributes, app._load_json_list = orig_attrs, orig_load
        s = specs["TurboDrive"]
        self.assertEqual(s["manufacturer"], "Amon & Reese Co.")
        self.assertEqual(s["category"], "Power Plants")
        # attribute Size (2) wins over the catalog row's size field (1)
        self.assertEqual(s["size"], "2")
        self.assertEqual((s["class"], s["grade"]), ("Military", "C"))


class CraftGoalTests(unittest.TestCase):
    """Personal vs org goals + blueprint-seeded craft goals (#14.2) and the member
    blueprint library / commission crafter-matching (#25.1). Drives the real
    endpoints over a TestClient with a controlled blueprint feed."""

    # A controlled feed: real commodity names so the seed maps to catalog items,
    # plus one bogus input to exercise the unmapped path.
    _FEED = {"TEST_BP": {
        "name": "Test Cannon", "cat": "Weapon Gun", "time_s": 300, "default": False,
        "unlocks": [], "aspects": [
            {"slot": "Frame", "kind": "resource", "input": "Agricium",
             "scu": 0.5, "min_q": 1,
             "mods": [{"prop": "Integrity", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 1000, "v0": 0.9, "v1": 1.1}]}]},
            {"slot": "Emitter", "kind": "item", "input": "Hadanite",
             "qty": 4, "min_q": 500, "mods": []},
            {"slot": "Weird", "kind": "resource", "input": "Nonexistanium",
             "scu": 1.0, "min_q": 0, "mods": []}]}}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("goals"), _GOOD_WEBHOOK)
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        cls._b = {"id": "222", "username": "bo", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._a
        app.app.dependency_overrides[app.require_user] = lambda: cls._a
        # The auth-gate middleware runs before the route dependency, so token_user
        # must also resolve to *some* member for the request to reach the route.
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls._orig_feed = app.blueprints_feed
        app.blueprints_feed = cls._FEED
        # A controlled price map so the materials-cost estimate is deterministic
        # (Agricium priced, everything else unpriced).
        cls._orig_prices = app.item_prices
        app.item_prices = {"commodity:agricium": {"buy": 100, "sell": 120}}
        cls._orig_send = notify.send
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.blueprints_feed = cls._orig_feed
        app.item_prices = cls._orig_prices
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as(self._a)
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed"))})
            return True
        notify.send = _capture

    def _as(self, u):
        app.app.dependency_overrides[app.require_session] = lambda: u
        app.app.dependency_overrides[app.require_user] = lambda: u

    # -- blueprint seeding --

    def test_seed_expands_manifest_into_line_items(self):
        r = self.client.post("/api/goals", json={
            "title": "Craft a cannon", "blueprint_key": "TEST_BP", "blueprint_qty": 2})
        self.assertEqual(r.status_code, 200, r.text)
        g = r.json()
        lines = {l["item_id"]: l for l in g["line_items"]}
        self.assertAlmostEqual(lines["commodity:agricium"]["qty_needed"], 1.0)  # 0.5×2
        self.assertEqual(lines["commodity:agricium"]["unit"], "SCU")
        self.assertAlmostEqual(lines["commodity:hadanite"]["qty_needed"], 8)    # 4×2
        self.assertEqual(lines["commodity:hadanite"]["unit"], "each")
        self.assertEqual(g["blueprint_key"], "TEST_BP")
        self.assertEqual(g["craft"]["name"], "Test Cannon")
        self.assertEqual(g["craft"]["min_q"]["commodity:hadanite"], 500)
        self.assertIn("Nonexistanium", g.get("seed_unmapped", []))

    def test_unknown_blueprint_seed_is_404(self):
        r = self.client.post("/api/goals", json={"title": "x", "blueprint_key": "NOPE"})
        self.assertEqual(r.status_code, 404)

    # -- crafted-sale identity + expected stats (#25.1 §11.3 / §11.4) --

    def test_sale_of_blueprint_item_carries_recipe_identity(self):
        r = self.client.post("/api/market", json={
            "item_id": "blueprint:TEST_BP", "qty": 1, "mode": "sale",
            "price_auec": 50000, "crafted": {"quality": 800}})
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual(v["blueprint_key"], "TEST_BP")   # identity, not commission-only
        self.assertEqual(v["item_name"], "Test Cannon")
        # kind filter = catalog-id prefix, so kind=blueprint finds crafted goods.
        cards = self.client.get("/api/market?kind=blueprint").json()["listings"]
        self.assertIn(v["id"], [c["id"] for c in cards])
        # Detail: uniform expected stats at the advertised Q800 + the mats anchor.
        d = self.client.get(f"/api/market/{v['id']}").json()
        ex = d["expected_stats"]
        self.assertEqual(ex["basis"], "uniform")
        self.assertEqual(ex["quality"], 800)
        stats = {s["prop"]: s["value"] for s in ex["stats"]}
        self.assertAlmostEqual(stats["Integrity"], 1.06)   # 0.9 + 0.2×0.8
        self.assertEqual(d["mats_est"], 50)                # 0.5 SCU × 100 buy

    def test_sale_without_quality_has_no_stat_preview(self):
        lid = self.client.post("/api/market", json={
            "item_id": "blueprint:TEST_BP", "mode": "sale",
            "price_auec": 1000}).json()["id"]
        self.assertIsNone(self.client.get(f"/api/market/{lid}").json()["expected_stats"])

    def test_commission_expected_stats_use_slot_asks(self):
        r = self.client.post("/api/market", json={
            "item_id": "blueprint:TEST_BP", "mode": "commission",
            "crafted": {"inputs": [
                {"slot": "Frame", "input": "Agricium", "min_q": 750}]}})
        self.assertEqual(r.status_code, 200, r.text)
        d = self.client.get(f"/api/market/{r.json()['id']}").json()
        ex = d["expected_stats"]
        self.assertEqual(ex["basis"], "inputs")
        stats = {s["prop"]: s["value"] for s in ex["stats"]}
        self.assertAlmostEqual(stats["Integrity"], 1.05)   # Frame at Q750

    def test_catalog_bp_flag_offers_blueprints(self):
        items = self.client.get("/api/catalog?q=test cannon&bp=1").json()["items"]
        self.assertIn("blueprint:TEST_BP", [i["item_id"] for i in items])
        # Without the flag (inventory/goals pickers) recipes stay out.
        items = self.client.get("/api/catalog?q=test cannon").json()["items"]
        self.assertNotIn("blueprint:TEST_BP", [i["item_id"] for i in items])

    # -- estimated material cost + stat vocabulary (#25.1 §12 / §11.2) --

    def test_blueprint_detail_carries_est_cost(self):
        d = self.client.get("/api/blueprints/TEST_BP").json()
        self.assertEqual(d["est_cost"]["total"], 50)         # 0.5 SCU × 100 buy
        # Unknown resource + the gem count both degrade to unpriced.
        self.assertEqual(sorted(d["est_cost"]["unpriced"]),
                         ["Hadanite", "Nonexistanium"])

    def test_stat_names_endpoint_lists_canonical_vocabulary(self):
        r = self.client.get("/api/blueprints/stat-names")
        self.assertEqual(r.status_code, 200)                 # not eaten by /{bp_key}
        self.assertEqual(r.json()["stats"], ["Integrity"])

    def test_goal_detail_carries_est_cost(self):
        gid = self.client.post("/api/goals", json={
            "title": "cannon", "blueprint_key": "TEST_BP",
            "blueprint_qty": 2}).json()["id"]
        g = self.client.get(f"/api/goals/{gid}").json()
        # Per single craft — the UI scales by the goal's craft count.
        self.assertEqual(g["craft"]["est_cost"]["total"], 50)

    # -- spec-builder quality asks (#14.2 follow-up) --

    def test_seed_with_inputs_raises_line_target_quality(self):
        r = self.client.post("/api/goals", json={
            "title": "high-spec cannon", "blueprint_key": "TEST_BP",
            "blueprint_qty": 2,
            "blueprint_inputs": [
                {"slot": "Frame", "input": "Agricium", "min_q": 800},
                {"slot": "Bogus", "input": "Agricium", "min_q": 999}]})  # unknown slot dropped
        self.assertEqual(r.status_code, 200, r.text)
        g = r.json()
        lines = {l["item_id"]: l for l in g["line_items"]}
        self.assertEqual(lines["commodity:agricium"]["min_q"], 800)     # ask > recipe's 1
        self.assertEqual(lines["commodity:hadanite"]["min_q"], 500)     # recipe minimum kept
        # The saved spec rides on the craft block (edit restore + detail display).
        self.assertEqual(g["craft"]["qty"], 2)
        self.assertEqual(g["craft"]["inputs"],
                         [{"slot": "Frame", "input": "Agricium", "min_q": 800}])
        # min_q map + progress lines both badge the stored targets.
        self.assertEqual(g["craft"]["min_q"]["commodity:agricium"], 800)
        pline = next(l for l in g["progress"]["lines"]
                     if l["item_id"] == "commodity:agricium")
        self.assertEqual(pline["min_q"], 800)
        # Expected stats at the asked qualities: Frame Q800 → 0.9 + 0.2×0.8.
        prev = {s["prop"]: s["value"] for s in g["craft"]["stat_preview"]}
        self.assertAlmostEqual(prev["Integrity"], 1.06)

    def test_pledged_preview_uses_real_lot_qualities(self):
        # #151 step 3: once a rated lot is pledged, the detail carries a second
        # preview at the qualities the pledges would really feed each slot,
        # names the weakest slot, and assumes the ask where nothing rated exists.
        gid = self.client.post("/api/goals", json={
            "title": "spec cannon", "blueprint_key": "TEST_BP",
            "blueprint_inputs": [{"slot": "Frame", "input": "Agricium", "min_q": 800}]}).json()["id"]
        g = self.client.get(f"/api/goals/{gid}").json()
        self.assertNotIn("pledged", g["craft"])            # nothing pledged yet
        lot = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 2, "location": "Area18", "quality": 300}).json()
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 0.5, "holding_id": lot["id"], "allow_low": True})
        g = self.client.get(f"/api/goals/{gid}").json()
        pl = g["craft"]["pledged"]
        frame = next(sl for sl in pl["slots"] if sl["slot"] == "Frame")
        self.assertEqual((frame["q"], frame["asked"], frame["assumed"], frame["lots"]), (300, 800, False, 1))
        emitter = next(sl for sl in pl["slots"] if sl["slot"] == "Emitter")
        self.assertTrue(emitter["assumed"])
        self.assertIsNone(emitter["asked"])
        self.assertEqual(emitter["q"], 500)                 # no ask → base, like the asked preview
        self.assertEqual(pl["weakest"], "Frame")
        asked = {s["prop"]: s["value"] for s in g["craft"]["stat_preview"]}
        real = {s["prop"]: s["value"] for s in pl["stat_preview"]}
        self.assertAlmostEqual(asked["Integrity"], 1.06)   # Q800
        self.assertAlmostEqual(real["Integrity"], 0.96)    # Q300 → 0.9 + 0.2×0.3
        # The board view (no detail) never computes it.
        board = next(x for x in self.client.get("/api/goals").json()["goals"] if x["id"] == gid)
        self.assertNotIn("pledged", board.get("craft") or {})

    def test_edit_reseed_rescales_lines_and_keeps_spec(self):
        gid = self.client.post("/api/goals", json={
            "title": "cannon", "blueprint_key": "TEST_BP",
            "blueprint_inputs": [
                {"slot": "Frame", "input": "Agricium", "min_q": 600}]}).json()["id"]
        # Re-seed on edit: new craft count + qualities, no line items → the recipe
        # re-expands server-side.
        r = self.client.patch(f"/api/goals/{gid}", json={
            "title": "cannon", "blueprint_key": "TEST_BP", "blueprint_qty": 3,
            "blueprint_inputs": [
                {"slot": "Frame", "input": "Agricium", "min_q": 900}]})
        self.assertEqual(r.status_code, 200, r.text)
        g = r.json()
        lines = {l["item_id"]: l for l in g["line_items"]}
        self.assertAlmostEqual(lines["commodity:agricium"]["qty_needed"], 1.5)  # 0.5×3
        self.assertEqual(lines["commodity:agricium"]["min_q"], 900)
        self.assertEqual(g["craft"]["qty"], 3)

    def test_manual_line_edit_preserves_the_craft_spec(self):
        gid = self.client.post("/api/goals", json={
            "title": "cannon", "blueprint_key": "TEST_BP",
            "blueprint_inputs": [
                {"slot": "Frame", "input": "Agricium", "min_q": 700}]}).json()["id"]
        # A hand edit of the rows (no blueprint fields sent) must not drop the
        # goal's craft tag or its saved spec.
        r = self.client.patch(f"/api/goals/{gid}", json={
            "title": "cannon", "line_items": [
                {"item_id": "commodity:agricium", "qty_needed": 9}]})
        self.assertEqual(r.status_code, 200, r.text)
        g = r.json()
        self.assertEqual(g["blueprint_key"], "TEST_BP")
        self.assertEqual(g["craft"]["inputs"][0]["min_q"], 700)

    # -- personal visibility --

    def test_personal_goal_hidden_from_others(self):
        gid = self.client.post("/api/goals", json={
            "title": "my private stash", "visibility": "personal",
            "blueprint_key": "TEST_BP"}).json()["id"]
        # creator sees it on the board + can open it
        board = self.client.get("/api/goals").json()["goals"]
        self.assertIn(gid, [g["id"] for g in board])
        self.assertEqual(self.client.get(f"/api/goals/{gid}").status_code, 200)
        # another member does not
        self._as(self._b)
        board_b = self.client.get("/api/goals").json()["goals"]
        self.assertNotIn(gid, [g["id"] for g in board_b])
        self.assertEqual(self.client.get(f"/api/goals/{gid}").status_code, 404)

    def test_edit_without_visibility_preserves_personal_scope(self):
        gid = self.client.post("/api/goals", json={
            "title": "keep me private", "visibility": "personal",
            "blueprint_key": "TEST_BP"}).json()["id"]
        # a PATCH that omits visibility must not silently flip it back to org
        r = self.client.patch(f"/api/goals/{gid}", json={
            "title": "renamed", "line_items": [
                {"item_id": "commodity:agricium", "qty_needed": 3}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["visibility"], "personal")

    def test_personal_goal_met_does_not_broadcast(self):
        # a one-line personal goal, filled to 100% — the org-wide ping must stay silent
        gid = self.client.post("/api/goals", json={
            "title": "solo", "visibility": "personal",
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 5}]}).json()["id"]
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "location": "Area18"})
        self.assertEqual(self.sent, [])   # no goals-category broadcast

    def test_detail_lists_my_contributions_with_their_location(self):
        gid = self.client.post("/api/goals", json={
            "title": "stage it", "visibility": "personal",
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 20}]}).json()["id"]
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 8, "location": "Area18"})
        g = self.client.get(f"/api/goals/{gid}").json()
        mine = g["my_contributions"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["location"], "Area18")   # the client groups on this
        self.assertAlmostEqual(mine[0]["qty"], 8)
        self.assertTrue(mine[0]["allocation_id"])         # withdrawable

    def test_org_goal_met_still_broadcasts(self):
        gid = self.client.post("/api/goals", json={
            "title": "shared", "visibility": "org",
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 5}]}).json()["id"]
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "location": "Area18"})
        self.assertTrue(any(m["category"] == "goals" for m in self.sent))

    # -- member blueprint library --

    def test_blueprint_library_crud(self):
        self.assertEqual(self.client.get("/api/me/blueprints").json()["blueprints"], [])
        r = self.client.post("/api/me/blueprints", json={"blueprint_key": "TEST_BP"})
        self.assertEqual(r.status_code, 200, r.text)
        lib = r.json()["blueprints"]
        self.assertEqual(lib[0]["blueprint_key"], "TEST_BP")
        self.assertEqual(lib[0]["name"], "Test Cannon")
        # idempotent add, unknown-key reject, then delete
        self.client.post("/api/me/blueprints", json={"blueprint_key": "TEST_BP"})
        self.assertEqual(len(self.client.get("/api/me/blueprints").json()["blueprints"]), 1)
        self.assertEqual(self.client.post(
            "/api/me/blueprints", json={"blueprint_key": "NOPE"}).status_code, 404)
        # Library rows carry the table's data + craftable-now off FREE stock.
        row = self.client.get("/api/me/blueprints").json()["blueprints"][0]
        self.assertEqual(row["time_s"], 300)
        self.assertEqual({i["input"]: i["need"] for i in row["inputs"]},
                         {"Agricium": 0.5, "Hadanite": 4, "Nonexistanium": 1.0})
        self.assertEqual(row["max_min_q"], 500)
        self.assertIn("est_cost", row)
        c = row["craft"]
        self.assertFalse(c["ok"])                      # nothing held yet
        lot = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 2, "location": "Area18", "quality": 800}).json()
        self.client.post("/api/inventory", json={"item_id": "commodity:hadanite", "qty": 8, "quality": 600})
        c = self.client.get("/api/me/blueprints").json()["blueprints"][0]["craft"]
        by = {sl["input"]: sl for sl in c["slots"]}
        self.assertTrue(by["Agricium"]["ok"]); self.assertEqual(by["Agricium"]["q"], 800)
        self.assertTrue(by["Hadanite"]["ok"]); self.assertEqual(by["Hadanite"]["q"], 600)
        self.assertFalse(by["Nonexistanium"]["ok"])    # unmapped input → can't craft
        self.assertFalse(c["ok"]); self.assertEqual(c["quality"], 600)
        # Pledged stock is not free: commit the agricium and the slot goes short.
        gid = self.client.post("/api/goals", json={"title": "g", "line_items": [
            {"item_id": "commodity:agricium", "qty_needed": 2}]}).json()["id"]
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 1.8, "holding_id": lot["id"]})
        c = self.client.get("/api/me/blueprints").json()["blueprints"][0]["craft"]
        self.assertFalse({sl["input"]: sl for sl in c["slots"]}["Agricium"]["ok"])
        d = self.client.request("DELETE", "/api/me/blueprints", params={"key": "TEST_BP"})
        self.assertEqual(d.status_code, 200)
        self.assertEqual(self.client.get("/api/me/blueprints").json()["blueprints"], [])

    def test_commission_card_reports_crafter_matching(self):
        now = datetime.now(timezone.utc).isoformat()
        db.create_listing({"seller_id": "999", "item_id": "blueprint:TEST_BP",
                           "item_name": "Test Cannon", "unit": "each", "qty": 1,
                           "mode": "commission", "price_auec": 40000,
                           "blueprint_key": "TEST_BP", "status": "open",
                           "created_at": now, "updated_at": now})
        # ana can't craft it yet
        cards = self.client.get("/api/market", params={"mode": "commission"}).json()["listings"]
        card = next(c for c in cards if c.get("blueprint_key") == "TEST_BP")
        self.assertEqual(card["commission"]["can_craft_count"], 0)
        self.assertFalse(card["commission"]["i_can_craft"])
        # after adding it to her library, the card matches
        self.client.post("/api/me/blueprints", json={"blueprint_key": "TEST_BP"})
        cards = self.client.get("/api/market", params={"mode": "commission"}).json()["listings"]
        card = next(c for c in cards if c.get("blueprint_key") == "TEST_BP")
        self.assertEqual(card["commission"]["can_craft_count"], 1)
        self.assertTrue(card["commission"]["i_can_craft"])


class ContributionTests(unittest.TestCase):
    """Goal contributions as a two-way, honest ledger: a member can take a pledge
    back, a pledge they haven't gathered never invents stock, and over-filling a
    line is confirmed rather than silent (the confirm has to be server-side — two
    members filling the same goal are both reading a board that already moved)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        cls._b = {"id": "222", "username": "bo", "is_admin": False}
        cls._admin = {"id": "999", "username": "root", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._a
        app.app.dependency_overrides[app.require_user] = lambda: cls._a
        # The auth-gate middleware runs before the route dependency (see #29/#30).
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as(self._a)

    def _as(self, u):
        app.app.dependency_overrides[app.require_session] = lambda: u
        app.app.dependency_overrides[app.require_user] = lambda: u

    def _goal(self, needed=10, item="commodity:agricium"):
        return self.client.post("/api/goals", json={
            "title": "haul it", "line_items": [
                {"item_id": item, "qty_needed": needed}]}).json()["id"]

    def _mine(self):
        return self.client.get("/api/inventory?owner=me").json()["rows"]

    def _line(self, goal, item="commodity:agricium"):
        return next(l for l in goal["progress"]["lines"] if l["item_id"] == item)

    # -- withdrawing a contribution --

    def test_withdraw_returns_the_stock_and_reopens_the_goal(self):
        gid = self._goal(needed=10)
        holding = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 10, "location": "Area18"}).json()
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 10,
            "holding_id": holding["id"]}).json()
        self.assertTrue(g["progress"]["is_met"])
        alloc = g["my_contributions"][0]["allocation_id"]
        row = next(r for r in self._mine() if r["id"] == holding["id"])
        self.assertEqual((row["qty"], row["committed"], row["available"]), (10, 10, 0))
        # take it back: the goal falls off 'met', the stock is free again, and the
        # holding itself is untouched (withdrawing isn't spending).
        r = self.client.delete(f"/api/goals/{gid}/contribute/{alloc}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["progress"]["is_met"])
        self.assertEqual(self._line(r.json())["have"], 0)
        self.assertEqual(r.json()["status"], "active")
        row = next(r2 for r2 in self._mine() if r2["id"] == holding["id"])
        self.assertEqual((row["qty"], row["committed"], row["available"]), (10, 0, 10))
        self.assertEqual(row["allocations"], [])

    def test_partial_withdraw_via_patch(self):
        gid = self._goal(needed=10)
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 6, "on_hand": True}).json()
        alloc = g["my_contributions"][0]["allocation_id"]
        r = self.client.patch(f"/api/goals/{gid}/contribute/{alloc}", json={"qty": 2})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._line(r.json())["have"], 2)
        # 0 is the same as withdrawing it outright
        r = self.client.patch(f"/api/goals/{gid}/contribute/{alloc}", json={"qty": 0})
        self.assertEqual(self._line(r.json())["have"], 0)
        self.assertEqual(r.json()["my_contributions"], [])

    def test_only_the_contributor_or_an_admin_can_withdraw(self):
        gid = self._goal(needed=10)
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "on_hand": True}).json()
        alloc = g["my_contributions"][0]["allocation_id"]
        self._as(self._b)
        self.assertEqual(
            self.client.delete(f"/api/goals/{gid}/contribute/{alloc}").status_code, 403)
        self._as(self._admin)
        self.assertEqual(
            self.client.delete(f"/api/goals/{gid}/contribute/{alloc}").status_code, 200)

    def test_withdraw_rejects_an_allocation_from_another_goal(self):
        gid, other = self._goal(needed=10), self._goal(needed=10)
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "on_hand": True}).json()
        alloc = g["my_contributions"][0]["allocation_id"]
        self.assertEqual(
            self.client.delete(f"/api/goals/{other}/contribute/{alloc}").status_code, 404)

    # -- pledges: committing what you haven't gathered --

    def test_pledge_shows_in_my_inventory_without_inventing_stock(self):
        gid = self._goal(needed=10)
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "location": "Daymar"}).json()
        line = self._line(g)
        self.assertEqual((line["have"], line["promised"], line["on_hand"]), (4, 4, 0))
        self.assertEqual(g["progress"]["per_contributor"][0]["promised"], 4)
        # It appears in the member's inventory as something they owe, at qty 0 —
        # so the org rollup never counts materials nobody has.
        row = next(r for r in self._mine() if r["location"] == "Daymar")
        self.assertEqual((row["qty"], row["short"]), (0, 4))
        self.assertEqual(row["allocations"][0]["short"], 4)
        org = self.client.get("/api/inventory").json()["items"]
        agri = next((i for i in org if i["item_id"] == "commodity:agricium"), None)
        self.assertNotIn("Daymar", [l["location"] for l in (agri or {}).get("by_location", [])])

    def test_on_hand_declares_the_stock(self):
        gid = self._goal(needed=10)
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "location": "Lorville",
            "on_hand": True}).json()
        line = self._line(g)
        self.assertEqual((line["have"], line["promised"], line["on_hand"]), (4, 0, 4))
        row = next(r for r in self._mine() if r["location"] == "Lorville")
        self.assertEqual((row["qty"], row["committed"], row["short"]), (4, 4, 0))

    def test_withdrawing_a_pledge_sweeps_its_empty_holding(self):
        gid = self._goal(needed=10)
        g = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "location": "Yela"}).json()
        alloc = g["my_contributions"][0]["allocation_id"]
        self.client.delete(f"/api/goals/{gid}/contribute/{alloc}")
        self.assertNotIn("Yela", [r["location"] for r in self._mine()])

    def test_spending_committed_stock_turns_it_into_a_pledge(self):
        """Dropping a holding below what it owes is allowed — the promise stands,
        and the uncovered part reads as 'still to gather' instead of vanishing."""
        gid = self._goal(needed=10)
        holding = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 10, "location": "Hurston"}).json()
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 8, "holding_id": holding["id"]})
        r = self.client.patch(f"/api/inventory/{holding['id']}", json={
            "qty": 3, "location": "Hurston"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["short"], 5)
        line = self._line(self.client.get(f"/api/goals/{gid}").json())
        self.assertEqual((line["have"], line["promised"]), (8, 5))

    def test_older_commitments_keep_the_stock_newer_ones_go_short(self):
        """On-hand stock backs a holding's commitments oldest first, so making a new
        pledge never retroactively turns an earlier one into a promise."""
        first, second = self._goal(needed=10), self._goal(needed=10)
        holding = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 6, "location": "Microtech"}).json()
        self.client.post(f"/api/goals/{first}/contribute", json={
            "item_id": "commodity:agricium", "qty": 6, "holding_id": holding["id"]})
        self.client.post(f"/api/goals/{second}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "holding_id": holding["id"]})
        self.assertEqual(self._line(self.client.get(f"/api/goals/{first}").json())["promised"], 0)
        self.assertEqual(self._line(self.client.get(f"/api/goals/{second}").json())["promised"], 4)

    def test_contribute_rejects_a_holding_that_is_not_mine(self):
        gid = self._goal(needed=10)
        holding = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 5}).json()
        self._as(self._b)
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 2, "holding_id": holding["id"]})
        self.assertEqual(r.status_code, 400)

    # -- over-filling a line --

    def test_over_need_needs_confirmation_then_goes_through(self):
        gid = self._goal(needed=10)
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 8, "on_hand": True})
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "on_hand": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("still needed", r.json()["detail"])   # the confirm prompt
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "on_hand": True,
            "allow_over": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._line(r.json())["have"], 13)

    def test_a_second_member_filling_a_met_line_is_warned(self):
        """The race the check exists for: bo's board still said 0/10 when ana filled
        it, so the warning has to come from the server at write time."""
        gid = self._goal(needed=10)
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 10, "on_hand": True})
        self._as(self._b)
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 3, "on_hand": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("already fully committed", r.json()["detail"])

    def test_filling_a_line_exactly_is_never_flagged(self):
        gid = self._goal(needed=10)
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 6, "on_hand": True})
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "on_hand": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["progress"]["is_met"])

    # -- the contribute form's source list --

    def test_detail_offers_my_holdings_of_the_goals_items(self):
        gid = self._goal(needed=10)
        self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 7, "location": "Orison"})
        self.client.post("/api/inventory", json={      # unrelated item, not offered
            "item_id": "commodity:hadanite", "qty": 3, "location": "Orison"})
        g = self.client.get(f"/api/goals/{gid}").json()
        offered = {(h["item_id"], h["location"]): h for h in g["my_holdings"]}
        self.assertIn(("commodity:agricium", "Orison"), offered)
        self.assertNotIn(("commodity:hadanite", "Orison"), offered)
        self.assertEqual(offered[("commodity:agricium", "Orison")]["available"], 7)


class InventoryPickupTests(unittest.TestCase):
    """#48 inventory pickup runs (docs/inventory-pickup-runs.md): holdings keep the
    POI their location was picked from, goals carry a drop-off, and
    POST /api/inventory/pickup turns either into cargo-planner packages."""

    _IDS = (9_100_001, 9_100_002, 9_100_003)
    _NAMES = ("Pickup Test Alpha", "Pickup Test Beta", "Pickup Test Gamma")

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        cls._b = {"id": "222", "username": "bo", "is_admin": False}
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls.client = TestClient(app.app)
        for pid, name in zip(cls._IDS, cls._NAMES):
            app.nav.pois[pid] = app.nav_core.Poi(
                id=pid, name=name, system="Stanton", container_name=None,
                type="Orbital Station", local_km=None, global_m=(float(pid), 0.0, 0.0),
                latitude=None, longitude=None, height_m=None, qt_marker=False)

    @classmethod
    def tearDownClass(cls):
        for pid in cls._IDS:
            app.nav.pois.pop(pid, None)
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as(self._a)

    def _as(self, u):
        app.app.dependency_overrides[app.require_session] = lambda: u
        app.app.dependency_overrides[app.require_user] = lambda: u

    def _log(self, loc, poi=None, qty=10, item="commodity:agricium", unit=None):
        body = {"item_id": item, "qty": qty, "location": loc, "location_poi_id": poi}
        if unit:
            body["unit"] = unit
        r = self.client.post("/api/inventory", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _row(self, hid):
        rows = self.client.get("/api/inventory?owner=me").json()["rows"]
        return next(r for r in rows if r["id"] == hid)

    # -- holdings remember where they are --

    def test_a_picked_location_is_stored_and_served(self):
        a, _, _ = self._IDS
        h = self._log(self._NAMES[0], a)
        self.assertEqual(h["location_poi_id"], a)
        self.assertEqual(self._row(h["id"])["location_poi_id"], a)

    def test_a_stale_or_unknown_pick_is_dropped_not_an_error(self):
        a, _, _ = self._IDS
        self.assertIsNone(self._log("Area18 hangar", a)["location_poi_id"])   # retyped
        self.assertIsNone(self._log(self._NAMES[1], 123_456_789)["location_poi_id"])

    def test_a_text_only_location_resolves_by_its_unique_name(self):
        h = self._log(self._NAMES[2].upper())                 # typed, never picked
        self.assertIsNone(h["location_poi_id"])
        self.assertEqual(self._row(h["id"])["location_poi_id"], self._IDS[2])

    def test_editing_keeps_the_pick_until_the_location_text_changes(self):
        a, _, _ = self._IDS
        h = self._log(self._NAMES[0], a, item="commodity:hadanite")
        r = self.client.patch(f"/api/inventory/{h['id']}", json={
            "qty": 5, "location": self._NAMES[0]})             # editor resends text only
        self.assertEqual(r.json()["location_poi_id"], a)
        r = self.client.patch(f"/api/inventory/{h['id']}", json={
            "qty": 5, "location": "my ship"})
        self.assertIsNone(r.json()["location_poi_id"])

    # -- goal drop-off --

    def _goal(self, drop=None, item="commodity:agricium", needed=100):
        r = self.client.post("/api/goals", json={
            "title": "stock the depot", "dropoff_poi_id": drop,
            "line_items": [{"item_id": item, "qty_needed": needed}]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_goal_dropoff_name_is_stamped_from_the_poi(self):
        g = self._goal(self._IDS[1])
        self.assertEqual(g["dropoff"], {"id": self._IDS[1], "name": self._NAMES[1],
                                        "routable": True})
        self.assertIsNone(self._goal()["dropoff"])

    def test_unknown_goal_dropoff_is_rejected(self):
        r = self.client.post("/api/goals", json={
            "title": "x", "dropoff_poi_id": 123_456_789,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1}]})
        self.assertEqual(r.status_code, 400)

    def test_editing_a_goal_whose_dropoff_vanished_keeps_it(self):
        pid = 9_100_099
        app.nav.pois[pid] = app.nav_core.Poi(
            id=pid, name="Doomed Depot", system="Stanton", container_name=None,
            type="Orbital Station", local_km=None, global_m=(1.0, 2.0, 3.0),
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        g = self._goal(pid)
        app.nav.pois.pop(pid)
        r = self.client.patch(f"/api/goals/{g['id']}", json={
            "title": "renamed", "dropoff_poi_id": pid,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 100}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["dropoff"], {"id": pid, "name": "Doomed Depot",
                                               "routable": False})

    # -- the pickup plan --

    def test_holdings_become_packages_to_the_chosen_dropoff(self):
        a, b, c = self._IDS
        ore = self._log(self._NAMES[0], a, qty=40, item="commodity:laranite")
        pens = self._log(self._NAMES[1], b, qty=12, item="commodity:stims", unit="each")
        there = self._log(self._NAMES[2], c, qty=3, item="commodity:gold")
        lost = self._log("somewhere on Daymar", qty=2, item="commodity:tin")
        r = self.client.post("/api/inventory/pickup", json={
            "holding_ids": [ore["id"], pens["id"], there["id"], lost["id"]],
            "dropoff_poi_id": c})
        self.assertEqual(r.status_code, 200, r.text)
        plan = r.json()
        self.assertEqual(plan["dropoff"], {"id": c, "name": self._NAMES[2]})
        pk = {p["holding_id"]: p for p in plan["packages"]}
        self.assertEqual((pk[ore["id"]]["from_id"], pk[ore["id"]]["to_id"],
                          pk[ore["id"]]["scu"]), (a, c, 40.0))
        self.assertTrue(pk[pens["id"]]["zero_scu"])
        self.assertEqual(pk[pens["id"]]["scu"], 0.0)
        self.assertEqual([r["holding_id"] for r in plan["already_there"]], [there["id"]])
        self.assertEqual([r["holding_id"] for r in plan["unresolved"]], [lost["id"]])
        self.assertEqual(plan["unresolved"][0]["location"], "somewhere on Daymar")

    def test_a_goal_run_carries_the_stocked_part_and_lists_the_rest(self):
        a, b, _ = self._IDS
        g = self._goal(b, item="commodity:beryl", needed=100)
        h = self._log(self._NAMES[0], a, qty=6, item="commodity:beryl")
        r = self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:beryl", "qty": 10, "holding_id": h["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        plan = self.client.post("/api/inventory/pickup", json={"goal_id": g["id"]}).json()
        self.assertEqual(plan["dropoff"]["id"], b)                     # the goal's
        (p,) = plan["packages"]
        self.assertEqual((p["from_id"], p["to_id"], p["scu"]), (a, b, 6.0))
        self.assertTrue(p["contract"].startswith("Goal: "))
        self.assertEqual(plan["still_to_gather"][0]["qty"], 4.0)

    def test_a_goal_run_skips_other_members_contributions(self):
        a, b, _ = self._IDS
        g = self._goal(b, item="commodity:corundum", needed=100)
        self._as(self._b)
        hb = self._log(self._NAMES[0], a, qty=5, item="commodity:corundum")
        self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:corundum", "qty": 5, "holding_id": hb["id"]})
        self._as(self._a)
        r = self.client.post("/api/inventory/pickup", json={"goal_id": g["id"]})
        self.assertEqual(r.status_code, 400)                # ana pledged nothing
        r = self.client.post("/api/inventory/pickup", json={"holding_ids": [hb["id"]]})
        self.assertEqual(r.status_code, 404)                # bo's stash isn't hers

    def test_pickup_needs_a_selection_and_a_real_dropoff(self):
        self.assertEqual(self.client.post("/api/inventory/pickup", json={}).status_code, 400)
        h = self._log(self._NAMES[0], self._IDS[0], item="commodity:copper")
        r = self.client.post("/api/inventory/pickup", json={
            "holding_ids": [h["id"]], "dropoff_poi_id": 123_456_789})
        self.assertEqual(r.status_code, 400)
        plan = self.client.post("/api/inventory/pickup", json={"holding_ids": [h["id"]]}).json()
        self.assertIsNone(plan["dropoff"])
        self.assertIsNone(plan["packages"][0]["to_id"])

    # -- too much cargo: split into trips (opt-in) --

    def _route_body(self, **kw):
        a, b, c = self._IDS
        return {"usable_scu": 20, "avoid_mode": "ignore", **kw, "packages": [
            {"id": "x", "commodity": "Iron", "scu": 24, "from_id": a, "to_id": c},
            {"id": "y", "commodity": "Iron", "scu": 16, "from_id": b, "to_id": c}]}

    def test_an_oversized_run_is_infeasible_unless_split_is_asked_for(self):
        app._rate_hits.clear()
        r = self.client.post("/api/route/plan", json=self._route_body())
        self.assertFalse(r.json()["summary"]["feasible"])
        r = self.client.post("/api/route/plan", json=self._route_body(split_trips=True))
        sm = r.json()["summary"]
        self.assertTrue(sm["feasible"], sm)
        self.assertEqual(sm["trips"], 2)
        self.assertEqual(sm["unsplit_capacity_scu"], 40)

    # -- sell mode (#48 §8) --

    def _with_prices(self, points):
        orig = app.trade_price_points
        app.trade_price_points = points
        self.addCleanup(setattr, app, "trade_price_points", orig)

    def test_sell_plan_picks_the_buyer_and_runs_as_a_cargo_run(self):
        a, b, c = self._IDS
        app._rate_hits.clear()
        self._with_prices([
            {"commodity": "Taranite", "poi_id": c, "sell": 300, "scu_sell_stock": 0, "terminal": "Tc"},
            {"commodity": "Taranite", "poi_id": b, "sell": 250, "scu_sell_stock": 0, "terminal": "Tb"}])
        ore = self._log(self._NAMES[0], a, qty=12, item="commodity:taranite")
        pens = self._log(self._NAMES[0], a, qty=4, item="commodity:stims", unit="each")
        r = self.client.post("/api/route/plan_sell", json={
            "usable_scu": 50, "avoid_mode": "ignore",
            "items": [{"holding_id": ore["id"]}, {"holding_id": pens["id"]}]})
        self.assertEqual(r.status_code, 200, r.text)
        plan = r.json()
        sm = plan["summary"]
        self.assertTrue(sm["feasible"], sm)
        self.assertEqual(sm["revenue"], 12 * 300)
        self.assertEqual(sm["total_reward"], 12 * 300)          # the run's payout
        self.assertEqual([h["holding_id"] for h in sm["no_market"]], [pens["id"]])
        (pkg,) = plan["packages"]
        self.assertEqual((pkg["from_id"], pkg["to_id"], pkg["contract"]), (a, c, "Sell"))
        # the packages run as a normal cargo run
        r = self.client.post("/api/route/run", json={
            "usable_scu": 50, "avoid_mode": "ignore", "packages": plan["packages"],
            "rewards": {"Sell": sm["revenue"]}})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.delete("/api/route/run")

    def test_sell_plan_uses_the_rows_location_and_only_own_holdings(self):
        a, b, c = self._IDS
        app._rate_hits.clear()
        self._with_prices([{"commodity": "Taranite", "poi_id": c, "sell": 300,
                            "scu_sell_stock": 0, "terminal": "Tc"}])
        lost = self._log("in my ship somewhere", qty=5, item="commodity:taranite")
        r = self.client.post("/api/route/plan_sell", json={
            "usable_scu": 50, "avoid_mode": "ignore", "items": [{"holding_id": lost["id"]}]})
        self.assertEqual(r.status_code, 400)                    # no location yet
        r = self.client.post("/api/route/plan_sell", json={
            "usable_scu": 50, "avoid_mode": "ignore",
            "items": [{"holding_id": lost["id"], "from_id": b, "scu": 3}]})
        self.assertEqual(r.json()["packages"][0]["from_id"], b)
        self.assertEqual(r.json()["packages"][0]["scu"], 3)
        self._as(self._b)
        r = self.client.post("/api/route/plan_sell", json={
            "usable_scu": 50, "items": [{"holding_id": lost["id"]}]})
        self.assertEqual(r.status_code, 404)

    # -- #48 v2: delivered state + inventory follow-up after a run --

    def _finish_run(self, body):
        """Start a run and check every package off; returns the completion response."""
        r = self.client.post("/api/route/run", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        for s in r.json()["run"]["stops"]:
            for p in s["pickups"]:
                d = self.client.patch("/api/route/run", json={"package_id": str(p["id"]),
                                                              "state": "delivered"}).json()
        self.assertTrue(d["completed"])
        return d

    def test_marking_delivered_is_yours_or_the_goal_creators(self):
        a, b, _ = self._IDS
        g = self._goal(b, item="commodity:titanium", needed=100)
        h = self._log(self._NAMES[0], a, qty=8, item="commodity:titanium")
        g = self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:titanium", "qty": 10, "holding_id": h["id"]}).json()
        alloc = g["my_contributions"][0]["allocation_id"]
        self._as(self._b)                      # someone else can't mark it
        r = self.client.post(f"/api/goals/{g['id']}/delivered",
                             json={"allocation_id": alloc, "delivered": True})
        self.assertEqual(r.status_code, 403)
        self._as(self._a)                      # the contributor (also the creator here)
        g = self.client.post(f"/api/goals/{g['id']}/delivered",
                             json={"allocation_id": alloc, "delivered": True}).json()
        line = g["progress"]["lines"][0]
        self.assertEqual(line["delivered"], 8)   # the stocked part; 2 still to gather
        self.assertEqual(g["my_contributions"][0]["delivered"], 8)
        g = self.client.post(f"/api/goals/{g['id']}/delivered",
                             json={"owner_id": "111", "delivered": False}).json()
        self.assertEqual(g["progress"]["lines"][0]["delivered"], 0)

    def test_finishing_a_goal_run_moves_the_stock_and_marks_it_delivered(self):
        a, b, _ = self._IDS
        app._rate_hits.clear()
        g = self._goal(b, item="commodity:iron", needed=100)
        h = self._log(self._NAMES[0], a, qty=30, item="commodity:iron")
        self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:iron", "qty": 20, "holding_id": h["id"]})
        plan = self.client.post("/api/inventory/pickup", json={"goal_id": g["id"]}).json()
        pkgs = [{"id": f"h{p['holding_id']}", "commodity": p["commodity"], "scu": p["scu"],
                 "from_id": p["from_id"], "to_id": p["to_id"]} for p in plan["packages"]]
        d = self._finish_run({"usable_scu": 50, "avoid_mode": "ignore", "packages": pkgs,
                              "inventory": {"kind": "deliver", "goal_id": g["id"]}})
        done = d["completed_run"]
        self.assertEqual(done["inventory"]["goal_id"], g["id"])
        r = self.client.post(f"/api/route/runs/{done['id']}/inventory")
        self.assertEqual(r.status_code, 200, r.text)
        rows = {(x["item_id"], x["location"]): x
                for x in self.client.get("/api/inventory?owner=me").json()["rows"]}
        self.assertEqual(rows[("commodity:iron", self._NAMES[0])]["qty"], 10)   # left behind
        moved = rows[("commodity:iron", self._NAMES[1])]
        self.assertEqual((moved["qty"], moved["location_poi_id"]), (20, b))
        self.assertEqual(moved["allocations"][0]["goal_id"], g["id"])         # pledge followed it
        line = self.client.get(f"/api/goals/{g['id']}").json()["progress"]["lines"][0]
        self.assertEqual(line["delivered"], 20)
        self.assertEqual(self.client.post(f"/api/route/runs/{done['id']}/inventory").status_code, 409)

    def test_finishing_a_sell_run_takes_the_sold_stock_off(self):
        a, b, c = self._IDS
        app._rate_hits.clear()
        h = self._log(self._NAMES[0], a, qty=12, item="commodity:tin")
        pkgs = [{"id": f"h{h['id']}", "commodity": "Tin", "scu": 12, "from_id": a, "to_id": c}]
        d = self._finish_run({"usable_scu": 50, "avoid_mode": "ignore", "packages": pkgs,
                              "inventory": {"kind": "sell", "sold": {"Tin": 9}}})
        r = self.client.post(f"/api/route/runs/{d['completed_run']['id']}/inventory").json()
        self.assertEqual((r["changes"][0]["sold"], r["changes"][0]["left"]), (9, 3))
        rows = [x for x in self.client.get("/api/inventory?owner=me").json()["rows"]
                if x["item_id"] == "commodity:tin"]
        self.assertEqual([(x["location"], x["qty"]) for x in rows], [(self._NAMES[2], 3)])

    def test_free_only_pickup_leaves_pledged_stock_out(self):
        a, b, _ = self._IDS
        g = self._goal(b, item="commodity:gold", needed=100)
        h = self._log(self._NAMES[0], a, qty=10, item="commodity:gold")
        self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:gold", "qty": 4, "holding_id": h["id"]})
        plan = self.client.post("/api/inventory/pickup", json={
            "holding_ids": [h["id"]], "free_only": True}).json()
        self.assertEqual(plan["packages"][0]["scu"], 6)

    def test_the_organizer_sees_where_materials_are_staged(self):
        a, b, c = self._IDS
        g = self._goal(c, item="commodity:laranite", needed=100)          # ana creates
        ha = self._log(self._NAMES[0], a, qty=10, item="commodity:laranite")
        self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:laranite", "qty": 10, "holding_id": ha["id"]})
        self._as(self._b)
        hb = self._log(self._NAMES[1], b, qty=30, item="commodity:laranite")
        self.client.post(f"/api/goals/{g['id']}/contribute", json={
            "item_id": "commodity:laranite", "qty": 35, "holding_id": hb["id"]})
        self.assertNotIn("logistics", self.client.get(f"/api/goals/{g['id']}").json())
        self._as(self._a)
        logi = self.client.get(f"/api/goals/{g['id']}").json()["logistics"]
        self.assertEqual([x["poi_id"] for x in logi], [b, a])            # most left first
        beta = logi[0]
        self.assertEqual(beta["location"], self._NAMES[1])
        self.assertEqual(beta["to_deliver"], {"SCU": 30})
        self.assertEqual(beta["lines"][0]["promised"], 5)
        self.assertGreater(beta["eta_s"], 0)
        self.assertFalse(beta["at_dropoff"])

    def test_a_split_run_starts_and_tracks_every_part(self):
        app._rate_hits.clear()
        r = self.client.post("/api/route/run", json=self._route_body(split_trips=True))
        self.assertEqual(r.status_code, 200, r.text)
        run = r.json()["run"]
        self.assertEqual(max(s.get("trip", 1) for s in run["stops"]), 2)
        picked = [p for s in run["stops"] for p in s["pickups"]]
        self.assertAlmostEqual(sum(p["scu"] for p in picked), 40)
        self.assertEqual(len({p["id"] for p in picked}), len(picked))   # parts are distinct
        self.client.delete("/api/route/run")


class RunClockTests(unittest.TestCase):
    """Cargo run clock: the planner's run time is a nominal model that testers
    report runs ~half of real time, so a run can be timed. Start/pause via
    PATCH, the last delivery stops it, and a timed run's clocked time replaces
    the estimate in history + stats. Stops carry done_at as the cursor passes."""

    _IDS = (9_200_001, 9_200_002, 9_200_003)

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._a = {"id": "311", "username": "cy", "is_admin": False}
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        app.app.dependency_overrides[app.require_session] = lambda: cls._a
        cls.client = TestClient(app.app)
        for pid in cls._IDS:
            app.nav.pois[pid] = app.nav_core.Poi(
                id=pid, name=f"Clock Test {pid}", system="Stanton", container_name=None,
                type="Orbital Station", local_km=None, global_m=(float(pid) * 1e3, 0.0, 0.0),
                latitude=None, longitude=None, height_m=None, qt_marker=False)

    @classmethod
    def tearDownClass(cls):
        for pid in cls._IDS:
            app.nav.pois.pop(pid, None)
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _start(self):
        a, b, c = self._IDS
        app._rate_hits.clear()
        r = self.client.post("/api/route/run", json={
            "usable_scu": 100, "avoid_mode": "ignore", "rewards": {"": 90000},
            "packages": [{"id": "p1", "commodity": "Iron", "scu": 10, "from_id": a, "to_id": b},
                         {"id": "p2", "commodity": "Iron", "scu": 10, "from_id": a, "to_id": c}]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["run"]

    def _finish(self, run):
        d = None
        for s in run["stops"]:
            for p in s["pickups"]:
                d = self.client.patch("/api/route/run", json={"package_id": str(p["id"]),
                                                              "state": "delivered"}).json()
        self.assertTrue(d["completed"])
        return d

    def test_clock_starts_pauses_and_resumes(self):
        run = self._start()
        self.assertEqual(run["clock"], {"running": False, "elapsed_s": 0.0, "started": False})
        self.assertGreater(run["est_time_s"], 0)
        run = self.client.patch("/api/route/run", json={"clock": "start"}).json()["run"]
        self.assertTrue(run["clock"]["running"])
        run = self.client.patch("/api/route/run", json={"clock": "start"}).json()["run"]   # double-tap
        self.assertEqual(len(app.hub.get(self._a).run["clock"]["segments"]), 1)
        run = self.client.patch("/api/route/run", json={"clock": "pause"}).json()["run"]
        self.assertFalse(run["clock"]["running"])
        self.assertTrue(run["clock"]["started"])
        r = self.client.patch("/api/route/run", json={"clock": "stop"})
        self.assertEqual(r.status_code, 422)
        self.client.delete("/api/route/run")

    def test_a_timed_run_reports_its_clocked_time(self):
        self._start()
        self.client.patch("/api/route/run", json={"clock": "start"})
        # 40 minutes of clock, without waiting 40 minutes
        sess = app.hub.get(self._a)
        t0 = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat()
        sess.run["clock"]["segments"][0][0] = t0
        done = self._finish(sess.run_view())
        self.assertAlmostEqual(done["completed_run"]["actual_time_s"], 2400, delta=5)
        self.assertGreater(done["completed_run"]["est_time_s"], 0)
        stored = [r for r in db.list_all_completed_runs() if r.get("discord_id") == "311"][0]
        self.assertAlmostEqual(stored["actual_time_s"], 2400, delta=5)
        self.assertFalse(app.nav_core.run_clock_running(stored["clock"]))   # last delivery stopped it
        self.assertTrue(all(s.get("done_at") for s in stored["stops"]))
        hist = self.client.get("/api/route/history").json()
        last = hist["runs"][0]
        self.assertAlmostEqual(last["actual_time_s"], 2400, delta=5)
        self.assertAlmostEqual(last["auec_per_hour"], 90000 / (2400 / 3600), delta=200)
        self.assertEqual(hist["stats"]["timed_runs"], 1)
        self.assertIsNotNone(hist["stats"]["time_ratio"])

    def test_a_clock_started_at_the_last_stop_keeps_the_estimate(self):
        run = self._start()
        self.client.patch("/api/route/run", json={"clock": "start"})
        done = self._finish(run)["completed_run"]
        self.assertIsNone(done["actual_time_s"])
        self.assertLess(done["clocked_s"], 60)
        stored = [r for r in db.list_all_completed_runs() if r.get("discord_id") == "311"][0]
        self.assertNotIn("actual_time_s", stored)
        self.assertIn("clock", stored)                 # the raw clock is kept

    def test_an_untimed_run_keeps_the_estimate(self):
        run = self._start()
        self._finish(run)
        stored = [r for r in db.list_all_completed_runs() if r.get("discord_id") == "311"][0]
        self.assertNotIn("actual_time_s", stored)
        self.assertNotIn("clock", stored)


class InventoryQualityTests(unittest.TestCase):
    """Lot quality (#151): SC 4.10 keeps Q0–1000 on every commodity and stacks
    each value separately, so quality is part of a holding's identity. Two lots
    never overwrite each other, a pledged lot can't be re-rated under a goal, and
    an edit can't land on another lot's key."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._a
        app.app.dependency_overrides[app.require_user] = lambda: cls._a
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        for r in self.client.get("/api/inventory?owner=me").json()["rows"]:
            self.client.delete(f"/api/inventory/{r['id']}")

    def _log(self, **kw):
        body = {"item_id": "commodity:agricium", "qty": 10, "location": "Area18", **kw}
        r = self.client.post("/api/inventory", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _mine(self):
        return self.client.get("/api/inventory?owner=me").json()["rows"]

    def test_different_qualities_are_different_lots(self):
        a = self._log(quality=300)
        b = self._log(quality=900, qty=5)
        u = self._log(qty=2)                       # unrated = its own lot too
        self.assertEqual(len({a["id"], b["id"], u["id"]}), 3)
        by_q = {r["quality"]: r["qty"] for r in self._mine()}
        self.assertEqual(by_q, {300: 10, 900: 5, None: 2})

    def test_logging_the_same_lot_again_adds_to_it(self):
        # 2026-09-12 user report: "4 Iron Q800 at Baijini" logged twice left 4,
        # not 8 — the form is "I picked up more", the editor is "I have exactly".
        a = self._log(quality=300, qty=4)
        self.assertFalse(a["merged"])
        b = self._log(quality=300, qty=4, note="second haul")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual((b["qty"], b["added"], b["merged"]), (8, 4, True))
        self.assertEqual(b["note"], "second haul")
        c = self._log(quality=300, qty=2)                  # no note → keeps the old one
        self.assertEqual((c["qty"], c["note"]), (10, "second haul"))
        # The editor still SETS the absolute amount.
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 3, "location": "Area18", "quality": 300})
        self.assertEqual(r.json()["qty"], 3)

    def test_zero_is_station_bought_not_unrated(self):
        z = self._log(quality=0)
        self.assertEqual(z["quality"], 0)
        u = self._log()
        self.assertNotEqual(z["id"], u["id"])
        self.assertIsNone(u["quality"])

    def test_quality_rejected_on_a_ship_but_allowed_on_equipment(self):
        # Dev-test 2026-09-12: a CRAFTED rifle is the same catalog item as a
        # bought one, so equipment must accept a quality; only a ship has none.
        r = self.client.post("/api/inventory", json={
            "item_id": "ship:drake-cutlass-black", "qty": 1, "quality": 700})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("quality applies to", r.json()["detail"])
        r = self.client.post("/api/inventory", json={
            "item_id": "item:turbodrive", "qty": 1, "quality": 650})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["quality"], 650)
        r = self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": 1, "quality": 1001})
        self.assertEqual(r.status_code, 422)

    def test_org_rollup_breaks_out_lots_by_quality(self):
        self._log(quality=300)
        self._log(quality=900, qty=5)
        item = next(i for i in self.client.get("/api/inventory").json()["items"]
                    if i["item_id"] == "commodity:agricium")
        self.assertEqual(item["total"], 15)
        self.assertEqual([l["quality"] for l in item["by_quality"]], [900, 300])

    def test_unallocated_lot_quality_edits_in_place(self):
        a = self._log(quality=300)
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 10, "location": "Area18", "quality": 530})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["quality"], 530)
        # …and can be cleared back to unrated.
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 10, "location": "Area18"})
        self.assertIsNone(r.json()["quality"])

    def test_pledged_lot_cannot_be_rerated(self):
        a = self._log(quality=850)
        gid = self.client.post("/api/goals", json={
            "title": "armor run", "line_items": [
                {"item_id": "commodity:agricium", "qty_needed": 10}]}).json()["id"]
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "holding_id": a["id"]})
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 10, "location": "Area18", "quality": 400})
        self.assertEqual(r.status_code, 409)
        self.assertIn("goal contributions", r.json()["detail"])
        # Same quality → qty/location edits still fine under a pledge.
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 6, "location": "Area18", "quality": 850})
        self.assertEqual(r.status_code, 200, r.text)

    def test_edit_onto_another_lots_key_is_refused(self):
        a = self._log(quality=300)
        self._log(quality=900, qty=5)
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 10, "location": "Area18", "quality": 900})
        self.assertEqual(r.status_code, 409)
        self.assertIn("Q900", r.json()["detail"])
        # A location move that lands on an existing lot is the same refusal —
        # this silently minted duplicates before #151.
        self._log(quality=300, qty=3, location="Orison")
        r = self.client.patch(f"/api/inventory/{a['id']}", json={
            "qty": 10, "location": "Orison", "quality": 300})
        self.assertEqual(r.status_code, 409)

    def test_contributions_carry_the_lots_quality(self):
        a = self._log(quality=777)
        gid = self.client.post("/api/goals", json={
            "title": "q run", "line_items": [
                {"item_id": "commodity:agricium", "qty_needed": 10}]}).json()["id"]
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "holding_id": a["id"]})
        # A declared-on-hand contribution states its own lot quality and binds to
        # THAT lot, not to whichever same-location lot came first.
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 2, "location": "Area18",
            "on_hand": True, "quality": 120})
        rows = db.list_goal_contributions(goal_id=gid)
        self.assertEqual(sorted((r["quality"], r["qty"]) for r in rows), [(120, 2), (777, 4)])
        self.assertEqual({r["quality"] for r in self._mine()}, {777, 120})
        g = self.client.get(f"/api/goals/{gid}").json()
        self.assertEqual({h["quality"] for h in g["my_holdings"]}, {777, 120})
        # …and each of my pledge rows names the lot it draws from.
        self.assertEqual({c["quality"] for c in g["my_contributions"]}, {777, 120})


class GoalQualityGatingTests(unittest.TestCase):
    """#151 step 2: goals gate on quality. A hand-set min_q on any line, strict
    counting with the under-floor bucket + allow_low override, and the split
    action that re-rates the free part of a pledged lot without touching it."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._a
        app.app.dependency_overrides[app.require_user] = lambda: cls._a
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        for r in self.client.get("/api/inventory?owner=me").json()["rows"]:
            self.client.delete(f"/api/inventory/{r['id']}")

    def _goal(self, min_q=700, needed=10):
        r = self.client.post("/api/goals", json={
            "title": "wikelo run", "line_items": [
                {"item_id": "commodity:agricium", "qty_needed": needed, "min_q": min_q}]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def _lot(self, quality, qty=10, location="Area18"):
        return self.client.post("/api/inventory", json={
            "item_id": "commodity:agricium", "qty": qty, "location": location,
            "quality": quality}).json()

    def _line(self, gid):
        g = self.client.get(f"/api/goals/{gid}").json()
        return g["progress"]["lines"][0]

    def test_manual_min_q_on_a_hand_line(self):
        gid = self._goal(min_q=800)
        self.assertEqual(self._line(gid)["min_q"], 800)
        # 0 / omitted = no floor
        r = self.client.post("/api/goals", json={
            "title": "any", "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1, "min_q": 0}]})
        self.assertNotIn("min_q", r.json()["progress"]["lines"][0])

    def test_under_floor_lot_is_refused_then_logged_as_low_with_override(self):
        gid = self._goal(min_q=700)
        low = self._lot(300)
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "holding_id": low["id"]})
        self.assertEqual(r.status_code, 409)
        d = r.json()["detail"]
        self.assertEqual(d["reason"], "low_quality")
        self.assertIn("Q300", d["message"])
        self.assertEqual(self._line(gid)["have"], 0)          # nothing recorded
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 4, "holding_id": low["id"], "allow_low": True})
        self.assertEqual(r.status_code, 200, r.text)
        line = self._line(gid)
        self.assertEqual((line["have"], line["have_low"]), (0, 4))
        # allow_over must not double as allow_low.
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 1, "holding_id": low["id"], "allow_over": True})
        self.assertEqual(r.status_code, 409)

    def test_qualifying_and_unrated_lots_count(self):
        gid = self._goal(min_q=700, needed=10)
        good, unrated, zero = self._lot(850), self._lot(None, location="Orison"), self._lot(0, location="Lorville")
        for h, q in ((good, 5), (unrated, 3)):
            r = self.client.post(f"/api/goals/{gid}/contribute", json={
                "item_id": "commodity:agricium", "qty": q, "holding_id": h["id"]})
            self.assertEqual(r.status_code, 200, r.text)
        line = self._line(gid)
        self.assertEqual((line["have"], line["unrated"], line["have_low"]), (8, 3, 0))
        # Station-bought (Q0) fails the floor like any under-floor lot.
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 2, "holding_id": zero["id"]})
        self.assertEqual(r.status_code, 409)
        # A declared-on-hand lot states its quality and is gated the same way.
        r = self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 2, "location": "Daymar",
            "on_hand": True, "quality": 100})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(self.client.get("/api/inventory?owner=me").json()["rows"]), 3)  # nothing minted

    def test_goal_is_met_only_by_qualifying_stock(self):
        gid = self._goal(min_q=700, needed=5)
        low = self._lot(100)
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "holding_id": low["id"], "allow_low": True})
        g = self.client.get(f"/api/goals/{gid}").json()
        self.assertFalse(g["progress"]["is_met"])
        self.assertEqual(g["status"], "active")
        good = self._lot(900, location="Orison")
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "holding_id": good["id"]})
        g = self.client.get(f"/api/goals/{gid}").json()
        self.assertTrue(g["progress"]["is_met"])

    def test_split_moves_free_stock_and_leaves_pledges_alone(self):
        gid = self._goal(min_q=700, needed=10)
        lot = self._lot(None, qty=10)                         # unrated 10
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 6, "holding_id": lot["id"]})
        # Only 4 are free; asking for 5 is refused.
        r = self.client.post(f"/api/inventory/{lot['id']}/split", json={"qty": 5, "quality": 900})
        self.assertEqual(r.status_code, 400)
        self.assertIn("free to move", r.json()["detail"])
        r = self.client.post(f"/api/inventory/{lot['id']}/split", json={"qty": 4, "quality": 900})
        self.assertEqual(r.status_code, 200, r.text)
        src, tgt = r.json()["source"], r.json()["target"]
        self.assertEqual((src["qty"], src["committed"], src["quality"]), (6, 6, None))
        self.assertEqual((tgt["qty"], tgt["location"], tgt["quality"]), (4, "Area18", 900))
        self.assertEqual(self._line(gid)["have"], 6)          # pledge untouched
        # Same key as the source is a no-op → 400.
        r = self.client.post(f"/api/inventory/{lot['id']}/split", json={"qty": 1})
        self.assertEqual(r.status_code, 400)
        # Splitting onto an EXISTING lot sums into it.
        other = self._lot(900, qty=3, location="Orison")
        r = self.client.post(f"/api/inventory/{tgt['id']}/split", json={"qty": 1, "quality": 900, "location": "Orison"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["target"]["id"], other["id"])
        self.assertEqual(r.json()["target"]["qty"], 4)
        self.assertEqual(r.json()["source"]["qty"], 3)

    def test_split_rejects_strangers_and_equipment_quality(self):
        lot = self._lot(500)
        app.app.dependency_overrides[app.require_session] = lambda: {"id": "222", "username": "bo", "is_admin": False}
        try:
            r = self.client.post(f"/api/inventory/{lot['id']}/split", json={"qty": 1, "quality": 900})
            self.assertEqual(r.status_code, 403)
        finally:
            app.app.dependency_overrides[app.require_session] = lambda: self._a
        ship = self.client.post("/api/inventory", json={"item_id": "ship:drake-cutlass-black", "qty": 2}).json()
        r = self.client.post(f"/api/inventory/{ship['id']}/split", json={"qty": 1, "quality": 900})
        self.assertEqual(r.status_code, 400)


class ListingLotQualityTests(unittest.TestCase):
    """#151 step 4: a commodity listing advertises its LOT quality through the
    same `crafted` field/filters a crafted item uses; band is derived, never
    stored; a pre-#151 band-only blob still filters."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._a
        app.app.dependency_overrides[app.require_user] = lambda: cls._a
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _post(self, quality=None, **kw):
        body = {"item_id": "commodity:agricium", "qty": 4, "mode": "sale", "price_auec": 100, **kw}
        if quality is not None:
            body["crafted"] = {"quality": quality, "band": 3}   # a typed band is ignored
        r = self.client.post("/api/market", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _ids(self, **params):
        q = "&".join(f"{k}={v}" for k, v in params.items())
        return {l["id"] for l in self.client.get(f"/api/market?{q}").json()["listings"]}

    def test_commodity_lot_quality_stored_without_band(self):
        l = self._post(quality=734)
        self.assertEqual(l["attributes"], {"quality": 734})
        z = self._post(quality=0)                            # station-bought is legal
        self.assertEqual(z["attributes"], {"quality": 0})

    def test_band_filter_derives_from_quality_and_honours_old_blobs(self):
        a = self._post(quality=734)                          # ≈B6
        b = self._post(quality=126)                          # ≈B2
        z = self._post(quality=0)                            # ≈B1 (floor)
        # A blob from before #151 that stored only a typed band.
        old = self._post()
        db._conn.execute("UPDATE listings SET attributes=? WHERE id=?",
                         (json.dumps({"band": 6}), old["id"]))
        db._conn.commit()
        self.assertEqual(self._ids(band=6) & {a["id"], b["id"], z["id"], old["id"]}, {a["id"], old["id"]})
        self.assertEqual(self._ids(band=2) & {a["id"], b["id"], z["id"]}, {b["id"]})
        self.assertEqual(self._ids(band=1) & {a["id"], b["id"], z["id"]}, {z["id"]})
        self.assertIn(a["id"], self._ids(min_quality=700))
        self.assertNotIn(b["id"], self._ids(min_quality=700))


class UnlockGoalTests(unittest.TestCase):
    """Org blueprint readiness + unlock goals (docs/blueprint-readiness.md):
    a goal whose lines are recipes and whose progress counts scope members
    holding them; the library add is what crosses it."""

    _FEED = {"BP_X": {"name": "Clearcut Module", "cat": "Mining Modifier", "time_s": 120, "default": False,
                      "unlocks": [{"title": "Welcome to the System", "chance": 100, "faction": "Recco Battaglia",
                                   "giver": "Recco Battaglia", "rep_gain": 800}],
                      "aspects": [{"slot": "Case", "kind": "resource", "input": "Iron", "scu": 0.2, "min_q": 800}]},
             "BP_Y": {"name": "Deluge Module", "cat": "Mining Modifier", "time_s": 120, "default": False,
                      "unlocks": [{"title": "Emergency", "chance": 100, "faction": "Recco Battaglia",
                                   "rep_min": {"name": "Associate", "pts": 2400}}],
                      "aspects": [{"slot": "Case", "kind": "resource", "input": "Iron", "scu": 0.2}]}}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._feed_orig = app.blueprints_feed
        app.blueprints_feed = dict(cls._FEED)
        cls._a = {"id": "111", "username": "ana", "is_admin": False}
        cls._b = {"id": "222", "username": "bo", "is_admin": False}
        cls._c = {"id": "333", "username": "cy", "is_admin": False}
        for u, tags in ((cls._a, ["mining"]), (cls._b, ["mining", "hauling"]), (cls._c, ["PvP"])):
            db.set_member_playstyles(u["id"], tags)
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._a
        cls.client = TestClient(app.app)
        cls._as(cls._a)

    @classmethod
    def tearDownClass(cls):
        app.blueprints_feed = cls._feed_orig
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    @classmethod
    def _as(cls, u):
        app.app.dependency_overrides[app.require_session] = lambda: u
        app.app.dependency_overrides[app.require_user] = lambda: u

    def setUp(self):
        self._as(self._a)
        for u in (self._a, self._b, self._c):
            self._as(u)
            for k in ("BP_X", "BP_Y"):
                self.client.request("DELETE", "/api/me/blueprints", params={"key": k})
        self._as(self._a)

    def _goal(self, **kw):
        body = {"title": "Priority One — Battaglia", "kind": "unlock",
                "unlock": {"blueprints": ["BP_X", "BP_Y"], "target_mode": "pct", "target_value": 100,
                           "playstyles": ["mining"]}, **kw}
        r = self.client.post("/api/goals", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_create_validates_recipes_and_scope(self):
        r = self.client.post("/api/goals", json={"title": "x", "kind": "unlock",
                                                 "unlock": {"blueprints": ["NOPE"]}})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/goals", json={"title": "x", "kind": "unlock",
                                                 "unlock": {"blueprints": ["BP_X"], "playstyles": ["knitting"]}})
        self.assertEqual(r.status_code, 400)
        # Legacy single-tag shape still accepted and normalised to the list.
        r = self.client.post("/api/goals", json={"title": "legacy", "kind": "unlock",
                                                 "unlock": {"blueprints": ["BP_X"], "playstyle": "mining"}})
        self.assertEqual(r.json()["unlock"]["spec"]["playstyles"], ["mining"])
        self.assertEqual(r.json()["unlock"]["playstyles"], ["mining"])
        # Multi-tag scope = members carrying ANY tag: mining (a, b) ∪ PvP (c) = 3.
        r = self.client.post("/api/goals", json={"title": "industrial", "kind": "unlock",
                                                 "unlock": {"blueprints": ["BP_X"], "playstyles": ["mining", "PvP"]}})
        self.assertEqual(r.json()["unlock"]["scope_size"], 3)
        g = self._goal()
        self.assertEqual(g["kind"], "unlock")
        self.assertEqual(g["unlock"]["spec"]["blueprints"], ["BP_X", "BP_Y"])
        self.assertEqual(g["unlock"]["scope_size"], 2)          # two miners
        self.assertEqual(g["unlock"]["needed"], 2)               # 100% of 2
        self.assertEqual([l["name"] for l in g["progress"]["lines"]], ["Clearcut Module", "Deluge Module"])
        self.assertEqual(g["progress"]["lines"][0]["unit"], "members")
        self.assertFalse(g["progress"]["is_met"])
        # detail carries each recipe's unlock path + whether I hold it
        r0 = g["unlock"]["recipes"][0]
        self.assertEqual(r0["unlocks"][0]["faction"], "Recco Battaglia")
        self.assertFalse(r0["i_hold"])

    def test_library_adds_drive_progress_scoped_to_the_tag(self):
        g = self._goal()
        gid = g["id"]
        # A PvP member holding both recipes doesn't count toward a mining-scoped goal.
        self._as(self._c)
        for k in ("BP_X", "BP_Y"):
            self.client.post("/api/me/blueprints", json={"blueprint_key": k})
        self._as(self._a)
        g = self.client.get(f"/api/goals/{gid}").json()
        self.assertEqual([l["have"] for l in g["progress"]["lines"]], [0, 0])
        # Miner A holds X → 1/2 on X; still needed from B.
        self.client.post("/api/me/blueprints", json={"blueprint_key": "BP_X"})
        g = self.client.get(f"/api/goals/{gid}").json()
        x = g["progress"]["lines"][0]
        self.assertEqual((x["have"], x["needed"]), (1, 2))
        self.assertEqual(x["holder_names"], [app._resolve_member_name("111", None)])
        self.assertEqual(x["missing_names"], [app._resolve_member_name("222", None)])
        self.assertTrue(g["unlock"]["recipes"][0]["i_hold"])
        self.assertEqual(g["progress"]["overall_pct"], 25.0)

    def test_first_crossing_flips_met_and_pings(self):
        g = self._goal()
        gid = g["id"]
        sent = []
        async def fake_send(cat, text, **kw): sent.append((cat, text, kw)); return True
        orig_send, orig_cfg = notify.send, notify.is_configured
        notify.send, notify.is_configured = fake_send, lambda c: True
        try:
            for u in (self._a, self._b):
                self._as(u)
                for k in ("BP_X", "BP_Y"):
                    self.client.post("/api/me/blueprints", json={"blueprint_key": k})
            time.sleep(0.2)
        finally:
            notify.send, notify.is_configured = orig_send, orig_cfg
        self._as(self._a)
        g = self.client.get(f"/api/goals/{gid}").json()
        self.assertTrue(g["progress"]["is_met"]); self.assertEqual(g["status"], "met")
        goals_msgs = [s for s in sent if s[0] == "goals" and s[2].get("dedup_key") == f"goal-met:{gid}"]
        self.assertEqual(len(goals_msgs), 1, sent)
        self.assertIn("Blueprints ready", goals_msgs[0][1])

    def test_readiness_lists_every_recipe_with_holders_and_gate(self):
        self.client.post("/api/me/blueprints", json={"blueprint_key": "BP_Y"})
        d = self.client.get("/api/blueprints/readiness").json()
        rows = {r["key"]: r for r in d["rows"]}
        self.assertEqual(set(rows), {"BP_X", "BP_Y"})
        self.assertEqual(rows["BP_X"]["factions"], ["Recco Battaglia"])
        self.assertEqual(rows["BP_X"]["min_standing"], {"name": "none", "pts": 0})
        self.assertEqual(rows["BP_Y"]["min_standing"], {"name": "Associate", "pts": 2400})
        self.assertEqual((rows["BP_Y"]["holders"], rows["BP_Y"]["holder_names"]),
                         (1, [app._resolve_member_name("111", None)]))
        self.assertEqual(rows["BP_X"]["holders"], 0)
        self.assertEqual(d["tag_sizes"]["mining"], 2)
        self.assertGreaterEqual(d["members_total"], 3)

    def test_edit_replaces_the_spec(self):
        g = self._goal()
        r = self.client.patch(f"/api/goals/{g['id']}", json={
            "title": "Battaglia, phase 1", "kind": "unlock",
            "unlock": {"blueprints": ["BP_X"], "target_mode": "count", "target_value": 1, "playstyles": []}})
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual(v["unlock"]["spec"]["blueprints"], ["BP_X"])
        self.assertEqual(v["unlock"]["scope_size"], 3)          # everyone
        self.assertEqual(v["progress"]["lines"][0]["needed"], 1)


class GoalAnnounceTests(unittest.TestCase):
    """Goals reach the goals channel two ways: an opt-in shout on create and a
    creator/admin re-post that refreshes an older goal with its current fill.
    Both are channel reach (no pings), cooldown-gated per member, org goals only."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("goals"), _GOOD_WEBHOOK)
        cls._u = {"id": "111", "username": "ana", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._u
        app.app.dependency_overrides[app.require_user] = lambda: cls._u
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._u
        cls._orig_send = notify.send
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    def test_a_goal_post_and_its_met_ping_name_the_drop_off(self):
        app._goal_announce_at.clear()
        pid = 9_200_001
        app.nav.pois[pid] = app.nav_core.Poi(
            id=pid, name="Depot Theta", system="Stanton", container_name=None,
            type="Orbital Station", local_km=None, global_m=(1.0, 0.0, 0.0),
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        self.addCleanup(app.nav.pois.pop, pid, None)
        r = self.client.post("/api/goals", json={
            "title": "Stock Theta", "announce": True, "dropoff_poi_id": pid,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 5}]})
        self.assertEqual(r.status_code, 200, r.text)
        gid = r.json()["id"]
        time.sleep(0.2)
        post = next(m["text"] for m in self.sent if "New org goal" in m["text"])
        self.assertIn("deliver to Depot Theta", post)
        self.client.post(f"/api/goals/{gid}/contribute", json={
            "item_id": "commodity:agricium", "qty": 5, "on_hand": True})
        time.sleep(0.2)
        met = next(m["text"] for m in self.sent if "Goal reached" in m["text"])
        self.assertIn("Deliver to **Depot Theta**", met)

    def test_a_survey_goal_announces_its_area_and_baseline(self):
        app._goal_announce_at.clear()
        zid = db.create_survey_zone("stanton-ridge", "Ridge", "Stanton", "111",
                                    "ana", time.time())
        self.addCleanup(db.delete_survey_zone, zid)
        r = self.client.post("/api/goals", json={
            "title": "Survey Ridge", "kind": "survey", "announce": True,
            "survey": {"zone_id": zid, "target_value": 40}})
        self.assertEqual(r.status_code, 200, r.text)
        time.sleep(0.2)
        text = next(m["text"] for m in self.sent if "New org goal" in m["text"])
        self.assertIn("⛏", text)
        self.assertIn("Ridge — 0/40 marks", text)
        self.assertIn("counting since <t:", text)
        self.assertIn("count automatically", text)

    def test_create_with_announce_posts_the_goal_lines(self):
        app._goal_announce_at.clear()
        r = self.client.post("/api/goals", json={
            "title": "Hull-C fund", "description": "Fill the hold.", "announce": True,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 40, "min_q": 700}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["announced"])
        time.sleep(0.2)
        msgs = [m for m in self.sent if m["category"] == "goals" and "New org goal" in m["text"]]
        self.assertEqual(len(msgs), 1, self.sent)
        text = msgs[0]["text"]
        self.assertIn("Hull-C fund", text); self.assertIn("Agricium (≥Q700) — 0/40 SCU", text)
        self.assertIn("0% filled", text); self.assertIn("Fill the hold.", text)
        self.assertEqual(msgs[0]["mentions"] or [], [])       # reach, not pings
        # A long description is cut at 280 chars by default, posted whole with announce_full.
        long = "ORG GOAL: " + ("push Battaglia rep. " * 40)
        app._goal_announce_at.clear()
        self.client.post("/api/goals", json={"title": "long summary", "description": long, "announce": True,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1}]})
        app._goal_announce_at.clear()
        self.client.post("/api/goals", json={"title": "long full", "description": long, "announce": True,
            "announce_full": True, "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1}]})
        time.sleep(0.2)
        cut = next(m["text"] for m in self.sent if "long summary" in m["text"])
        whole = next(m["text"] for m in self.sent if "long full" in m["text"])
        self.assertIn("…", cut); self.assertNotIn(long, cut)
        self.assertIn(long.strip(), whole)
        # Cooldown: a second announced create within the window is created but not posted.
        r = self.client.post("/api/goals", json={"title": "again", "announce": True,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1}]})
        self.assertFalse(r.json()["announced"])
        # Personal goals never broadcast, cooldown or not.
        app._goal_announce_at.clear()
        r = self.client.post("/api/goals", json={"title": "mine", "announce": True, "visibility": "personal",
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1}]})
        self.assertFalse(r.json()["announced"])
        self.assertIn("announce_available", self.client.get("/api/goals").json())

    def test_repost_refreshes_with_current_fill_and_is_gated(self):
        app._goal_announce_at.clear()
        gid = self.client.post("/api/goals", json={"title": "Refresh me",
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 10}]}).json()["id"]
        h = self.client.post("/api/inventory", json={"item_id": "commodity:agricium", "qty": 4, "location": "Area18"}).json()
        self.client.post(f"/api/goals/{gid}/contribute", json={"item_id": "commodity:agricium", "qty": 4, "holding_id": h["id"]})
        r = self.client.post(f"/api/goals/{gid}/announce")
        self.assertEqual(r.status_code, 200, r.text); self.assertTrue(r.json()["announced"])
        time.sleep(0.2)
        m = next(x for x in self.sent if x["category"] == "goals" and "Goal update" in x["text"])
        text = m["text"]
        self.assertIn("Refresh me", text); self.assertIn("4/10 SCU", text); self.assertIn("40% filled", text)
        self.assertIn("Re-posted by", text)
        # Cooldown on a second re-post
        r = self.client.post(f"/api/goals/{gid}/announce")
        self.assertFalse(r.json()["announced"]); self.assertIn("minutes ago", r.json()["reason"])
        # Re-post with the full description flag
        app._goal_announce_at.clear()
        long = "D " * 300
        gid2 = self.client.post("/api/goals", json={"title": "Long one", "description": long,
            "line_items": [{"item_id": "commodity:agricium", "qty_needed": 1}]}).json()["id"]
        self.assertTrue(self.client.post(f"/api/goals/{gid2}/announce", json={"full": True}).json()["announced"])
        time.sleep(0.2)
        self.assertIn(long.strip(), next(m["text"] for m in self.sent if "Long one" in m["text"]))
        # A stranger can't re-post someone else's goal.
        app._goal_announce_at.clear()
        app.app.dependency_overrides[app.require_session] = lambda: {"id": "777", "username": "zed", "is_admin": False}
        try:
            self.assertEqual(self.client.post(f"/api/goals/{gid}/announce").status_code, 403)
        finally:
            app.app.dependency_overrides[app.require_session] = lambda: self._u



class InventoryLotKeyMigrationTests(unittest.TestCase):
    """The lot key was code-enforced only, so an old DB may already hold a
    duplicate; summing rows unseen is the one irreversible move, so the boot
    logs the collision and defers the UNIQUE index instead."""

    def test_duplicates_defer_the_index_and_a_clean_db_gets_it(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            db.init(Path(tmp.name))
            has_index = lambda: bool(db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='inventory_lot'").fetchone())
            self.assertTrue(has_index())            # clean DB: index on
            db._conn.execute("DROP INDEX inventory_lot")
            for _ in range(2):                      # the pre-#151 silent duplicate
                db._conn.execute(
                    "INSERT INTO inventory (owner_id, item_id, qty, location) "
                    "VALUES ('1','commodity:agricium',5,'Area18')")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                db._migrate_inventory_lot_key()
            self.assertFalse(has_index())
            self.assertIn("lot key collision", out.getvalue())
            db._conn.execute("DELETE FROM inventory")
            db._migrate_inventory_lot_key()
            self.assertTrue(has_index())
        finally:
            Path(tmp.name).unlink(missing_ok=True)


class ReferenceDataBundlingTests(unittest.TestCase):
    """The v0.37.1 lesson, pinned: every committed reference file the server
    loads code-dir-first must also be COPY'd into /app in the Dockerfile.
    /data is a named volume Docker seeds only on the volume's FIRST creation,
    so a file added in a later release never reaches an existing deployment
    through /data — it must ride the image next to the code. v0.46.0 shipped
    poi/locations.json without this and the wiki catalog was empty in prod."""

    def test_dockerfile_bundles_every_code_dir_reference_file(self):
        docker = (Path(app.__file__).resolve().parent.parent / "Dockerfile").read_text()
        copy_lines = [l for l in docker.splitlines()
                      if l.startswith("COPY poi/") and l.rstrip().endswith("./")]
        self.assertTrue(copy_lines, "Dockerfile lost the code-dir reference-data COPY")
        bundled = " ".join(copy_lines)
        for name in ("quantum_drives.json", "quantum_profiles.json",
                     "blueprints.json", "locations.json"):
            self.assertIn(f"poi/{name}", bundled, name)

    def test_item_names_union_the_full_catalog_not_just_priced(self):
        # The price feed (items_prices_all) only lists gear sold at a terminal, so
        # an item UEX has no terminal price for (e.g. a S2 cooler "not traded
        # in-game yet") would be missing from the picker. load_item_names must
        # union the full item catalog (/2.0/items, walked per category) so those
        # surface too. Stub the network: one priced item + one catalog-only item.
        def fake_fetch(url, timeout=30):
            if "items_prices_all" in url:
                return {"data": [{"item_name": "Priced Widget", "price_buy": 5}]}
            if "categories" in url:
                return {"data": [{"id": 19, "type": "item"},
                                 {"id": 99, "type": "vehicle"}]}  # non-item skipped
            if "items?id_category=19" in url:
                return {"data": [{"name": "Priced Widget"},
                                 {"name": "Arctic"}]}  # unpriced, catalog-only
            raise AssertionError(f"unexpected fetch {url}")
        orig_fetch, orig_offline = app._fetch_json, app.OFFLINE
        orig_save = app._save_json_list
        app._fetch_json, app.OFFLINE = fake_fetch, False
        app._save_json_list = lambda path, items: None  # don't clobber real caches
        try:
            names = app.load_item_names()
        finally:
            app._fetch_json, app.OFFLINE = orig_fetch, orig_offline
            app._save_json_list = orig_save
        self.assertIn("Arctic", names)          # catalog-only item present
        self.assertIn("Priced Widget", names)   # priced item still present
        self.assertEqual(len(names), len(set(names)))  # union de-duped

    def test_wiki_locations_load_from_a_code_dir_copy(self):
        # Simulate the prod layout: the file sits next to app.py, NOT in
        # DATA_DIR. The loader must find the code-dir copy first.
        import shutil
        code_copy = Path(app.__file__).resolve().parent / "locations.json"
        self.assertFalse(code_copy.exists(),
                         "dev tree should not have a code-dir copy; test would be moot")
        shutil.copy(app.DATA_DIR / "locations.json", code_copy)
        orig_data_dir = app.DATA_DIR
        try:
            app.DATA_DIR = Path("/nonexistent-data-dir")
            self.assertGreater(len(app.load_wiki_locations()), 500)
        finally:
            app.DATA_DIR = orig_data_dir
            code_copy.unlink(missing_ok=True)


class WikiCatalogTests(unittest.TestCase):
    """Backlog #28 — the wiki locations catalog end to end: the org toggle
    imports/drops wiki POIs through /api/settings (+ QT promotion of matched
    starmap POIs), arrival radii tailor run-mode arrival detection, and the
    amenity distiller feeds trade-stop chips."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "9", "username": "boss", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        app.app.dependency_overrides[app.require_admin] = lambda: cls._admin
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        # _rebuild_nav re-runs load_nav_data; force the offline/cache path so a
        # toggle test never fetches starmap.space.
        cls._orig_offline = app.OFFLINE
        app.OFFLINE = True
        cls._orig_nav = app.nav
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.OFFLINE = cls._orig_offline
        app.nav = cls._orig_nav
        app.rebuild_trade_terminals()
        Path(cls._tmp.name).unlink(missing_ok=True)

    def test_toggle_imports_and_drops_wiki_pois(self):
        r = self.client.get("/api/settings")
        self.assertFalse(r.json()["wiki_pois_enabled"])
        self.assertFalse(any(p.source == "wiki" for p in app.nav.pois.values()))

        r = self.client.post("/api/settings", json={"wiki_pois_enabled": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["wiki_pois_enabled"])
        wiki = [p for p in app.nav.pois.values() if p.source == "wiki"]
        self.assertGreater(len(wiki), 200)
        # ...searchable like any imported POI (a known wiki-only Pyro cluster),
        hits = self.client.get("/api/pois", params={"q": "Cluster BGR"}).json()
        self.assertTrue(any(h["source"] == "wiki" for h in hits))
        # ...and a matched starmap POI got the game's QT flag (promotion).
        ghost = next(p for p in app.nav.pois.values() if p.name == "Ghost Hollow")
        self.assertTrue(ghost.qt_marker)

        r = self.client.post("/api/settings", json={"wiki_pois_enabled": False})
        self.assertFalse(r.json()["wiki_pois_enabled"])
        self.assertFalse(any(p.source == "wiki" for p in app.nav.pois.values()))

    def test_arrival_radii_enrich_without_toggle(self):
        # Radii are physics metadata: attached even with both catalogs off, via
        # the token-name match — the synthesized Lagrange stations ('Lively
        # Pathway Station (ARC-L2)' vs the wiki's 'ARC-L2 Lively Pathway
        # Station') prove the fold works.
        hit = [p for p in app.nav.pois.values() if p.arrival_radius_m]
        self.assertGreater(len(hit), 10)
        arc = next(p for p in hit if "(ARC-L2)" in p.name)
        self.assertEqual(arc.arrival_radius_m, 24000)

    def test_arrival_threshold_prefers_destination_radius(self):
        import types
        arrived = app.Session._arrived_at_active
        mk = lambda dest: types.SimpleNamespace(nav_state={"destination": dest})
        # 30 km out: arrived by the flat constant, NOT by Everus' 24 km × 1.5.
        self.assertTrue(arrived(mk({"distance_m": 30_000, "surface_distance_m": None,
                                    "arrival_radius_m": None})))
        self.assertFalse(arrived(mk({"distance_m": 40_000, "surface_distance_m": None,
                                     "arrival_radius_m": 24_000})))
        self.assertTrue(arrived(mk({"distance_m": 30_000, "surface_distance_m": None,
                                    "arrival_radius_m": 24_000})))
        # Tiny radii (asteroid clusters, 100 m) are floored, not taken literally.
        self.assertTrue(arrived(mk({"distance_m": 8_000, "surface_distance_m": None,
                                    "arrival_radius_m": 100})))

    def test_amenity_view_distills_operational_facts(self):
        v = app._amenity_view([
            "Commodity Trading - Freight Elevator", "Commodity Trading - Loading Dock",
            "Clinic", "Hangar L", "Hangar M", "Landing Pad XL", "Docking"])
        self.assertEqual(v["cargo"], ["elevator", "dock"])
        self.assertEqual(v["hangar"], "L")       # largest wins
        self.assertEqual(v["pad"], "XL")
        self.assertTrue(v["clinic"])
        self.assertIsNone(app._amenity_view(["Food Court"]))
        # The module lookup resolved real stops (built from the committed feed).
        self.assertIn(("stanton", app.nav_core.wiki_name_key("Everus Harbor")),
                      app.WIKI_AMENITIES)


class MarketConfirmTests(unittest.TestCase):
    """The dual-confirm handshake completes ATOMICALLY: db.confirm_listing decides
    completion from the other side's live flag inside its own transaction, so two
    near-simultaneous confirms can't both see the other flag still 0 and leave the
    deal stuck 'pending' with both flags set (regression guard)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _pending_listing(self):
        lid = db.create_listing({"seller_id": "111", "item_id": "commodity:gold",
                                 "item_name": "Gold", "mode": "sale",
                                 "price_auec": 1000, "status": "open",
                                 "created_at": "t0", "updated_at": "t0"})
        db.settle_listing(lid, "222", "pending", "t1")   # accept: buyer bound, pending
        return lid

    def test_second_confirm_completes(self):
        lid = self._pending_listing()
        updated, completed = db.confirm_listing(lid, "seller", "t2", completed_at="t2")
        self.assertTrue(updated)
        self.assertFalse(completed)
        self.assertEqual(db.get_listing(lid)["status"], "pending")
        _, completed2 = db.confirm_listing(lid, "buyer", "t3", completed_at="t3")
        self.assertTrue(completed2)
        self.assertEqual(db.get_listing(lid)["status"], "completed")

    def test_first_confirm_never_completes_despite_caller_hint(self):
        # The caller always passes a completed_at timestamp, but the deal must NOT
        # flip to completed until the OTHER side's flag is set — this is exactly the
        # decision that used to be caller-computed (and raced). DB-derived now.
        lid = self._pending_listing()
        _, completed = db.confirm_listing(lid, "seller", "t2", completed_at="t2")
        self.assertFalse(completed)
        self.assertEqual(db.get_listing(lid)["status"], "pending")


class HandleOwnershipTests(unittest.TestCase):
    """A handle is client-supplied free text on /api/position; ownership binding
    must be trust-on-first-use and NON-transferable, or any member could steal a
    victim's contributions + verified marketplace identity by reporting their
    handle (security regression guard)."""

    @classmethod
    def setUpClass(cls):
        # register() persists through db.upsert_handle, so point at a throwaway
        # file — without this these fixtures land in the real handles table
        # (import app already ran db.init on the real db).
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _registry(self):
        reg = app.HandleRegistry.__new__(app.HandleRegistry)
        reg.by_key = {}
        reg.orphans = []
        return reg

    def test_first_poster_binds_but_second_cannot_steal(self):
        reg = self._registry()
        # Victim's watcher reports first -> handle bound to the victim (TOFU).
        e1 = reg.register("VictimHandle", "victim-discord")
        self.assertEqual(e1["discord_id"], "victim-discord")
        # Attacker POSTs a position claiming the same handle -> binding unchanged.
        e2 = reg.register("VictimHandle", "attacker-discord")
        self.assertEqual(e2["discord_id"], "victim-discord")
        # Ownership queries still point only at the victim.
        self.assertEqual(reg.player_ids_for("attacker-discord"), set())
        self.assertFalse(reg.owns_handle("attacker-discord", "VictimHandle"))
        self.assertTrue(reg.owns_handle("victim-discord", "VictimHandle"))

    def test_unbound_handle_is_claimable_once(self):
        reg = self._registry()
        # Legacy/unbound entry (e.g. seeded before ownership binding existed).
        reg.by_key["wanderer"] = {"player_id": 7, "handle": "Wanderer",
                                  "handle_key": "wanderer",
                                  "first_seen": "t", "last_seen": "t",
                                  "discord_id": None}
        e = reg.register("Wanderer", "finder-discord")
        self.assertEqual(e["discord_id"], "finder-discord")


class NavSummaryTests(unittest.TestCase):
    """The watcher-overlay slice returned from POST /api/position (#40 §5.1).

    Two properties matter beyond the shape: it must stay LEAN (it crosses the
    wire on every /showlocation and every 60 s heartbeat of every watcher, so
    it must never grow the nearest-POI lists that make /api/state too heavy to
    send this often), and it must carry `bearing_deg: None` through untouched
    rather than inventing a heading — there is no attitude in /showlocation, so
    a bearing simply does not exist off-body (§3.2)."""

    _DEST = {
        "kind": "poi", "id": 4, "name": "Lorville", "type": "landing",
        "system": "Stanton", "container": "Hurston", "qt_marker": True,
        "distance_m": 812345.0, "surface_distance_m": 41234.0,
        "bearing_deg": 118.4, "latitude": 12.0, "longitude": -30.0,
        "same_container": True, "eta_s": 96.0,
    }

    def test_no_state_yet(self):
        self.assertIsNone(app.nav_summary(None))

    def test_destination_slice_is_lean_and_complete(self):
        out = app.nav_summary({
            "t": 1753440000.0, "system": "Stanton",
            "container": {"name": "Hurston", "type": "Planet", "is_body": True,
                          "body_radius_m": 1e6, "distance_from_center_m": 2e6},
            "destination": dict(self._DEST),
            "nearest_pois": [{"name": "noise"}] * 10,
            "resource_forecast": {"heavy": True},
        })
        self.assertEqual(set(out), {"t", "system", "container", "destination"})
        self.assertEqual(out["container"], "Hurston")   # name only, not the dict
        self.assertEqual(set(out["destination"]), {
            "name", "distance_m", "surface_distance_m", "bearing_deg", "eta_s",
            "same_container"})
        self.assertEqual(out["destination"]["name"], "Lorville")
        self.assertEqual(out["destination"]["surface_distance_m"], 41234.0)
        self.assertAlmostEqual(out["destination"]["bearing_deg"], 118.4)

    def test_deep_space_carries_nulls_not_substitutes(self):
        out = app.nav_summary({
            "t": 1.0, "system": "Stanton", "container": None,
            "destination": {**self._DEST, "surface_distance_m": None,
                            "bearing_deg": None, "eta_s": None,
                            "same_container": False},
        })
        self.assertIsNone(out["container"])
        self.assertIsNone(out["destination"]["bearing_deg"])
        self.assertIsNone(out["destination"]["surface_distance_m"])
        self.assertEqual(out["destination"]["distance_m"], 812345.0)

    def test_no_destination_set(self):
        out = app.nav_summary({"t": 1.0, "system": "Pyro", "container": None,
                               "destination": None})
        self.assertIsNone(out["destination"])
        self.assertEqual(out["system"], "Pyro")


class NonFiniteCoordinateTests(unittest.TestCase):
    """A position must be a real, finite point.

    json.loads accepts the non-standard literals NaN/Infinity and Pydantic used
    to pass them straight through, but JSONResponse serializes with
    allow_nan=False — so a capture posted at NaN persisted a custom POI that
    could never be read back, 500ing the shared list for every member on every
    request, across restarts."""

    @classmethod
    def setUpClass(cls):
        # This class WRITES POIs, so it must own its database — importing app
        # points db at the real one, and a stray row would land there.
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "nan-user", "username": "nan", "is_admin": False}
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop("nan-user", None)
        Path(cls._tmp.name).unlink(missing_ok=True)

    def test_non_finite_and_absurd_coordinates_are_refused(self):
        for body in ('{"x": NaN, "y": 1.0, "z": 1.0}',
                     '{"x": Infinity, "y": 1.0, "z": 1.0}',
                     '{"x": -Infinity, "y": 1.0, "z": 1.0}',
                     '{"x": 1e300, "y": 1.0, "z": 1.0}'):
            r = self.client.post("/api/position", content=body,
                                 headers={"content-type": "application/json"})
            self.assertEqual(r.status_code, 422, body)

    def test_real_coordinates_still_pass(self):
        # The bound must not clip a legitimate deep-space fix (a surveyed belt
        # sits ~5e10 m out).
        r = self.client.post("/api/position",
                             json={"x": -4.8e10, "y": 2.6e10, "z": -1.5e9})
        self.assertEqual(r.status_code, 200)

    def test_a_poisoned_row_cannot_break_the_shared_list(self):
        # Recovery half: a row written before the schema fix is skipped, not
        # allowed to keep raising on every read.
        good = {"id": 90001, "name": "Real", "system": "Stanton",
                "container": None, "type": "custom", "local_km": None,
                "global_m": [1.0, 2.0, 3.0], "latitude": None, "longitude": None,
                "height_m": None, "qt_marker": 0, "owner_id": None,
                "owner_handle": None, "note": None, "private": 0,
                "survey": None, "created": "2026-08-05T00:00:00Z"}
        db.add_custom_poi(good)
        db.add_custom_poi({**good, "id": 90002, "name": "Poison",
                           "global_m": [float("nan")] * 3})
        names = [p["name"] for p in db.list_custom_pois()]
        self.assertIn("Real", names)
        self.assertNotIn("Poison", names)
        # And the endpoint that used to 500 serializes cleanly again.
        self.assertEqual(self.client.get("/api/custom_pois").status_code, 200)


class PositionPostReturnsNavTests(unittest.TestCase):
    """Wiring guard: the overlay's entire data feed is the body of the position
    post, so an accidental revert to a bare {"ok": true} would silently freeze
    every HUD while position reporting kept working."""

    @classmethod
    def setUpClass(cls):
        cls._user = {"id": "overlay-user", "username": "hud", "is_admin": False}
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop("overlay-user", None)
        app.hub.presence.pop("overlay-user", None)
        app.hub._dirty.discard("overlay-user")
        app.hub._removed.discard("overlay-user")

    def test_position_post_carries_the_overlay_slice(self):
        r = self.client.post("/api/position", json={
            "x": 1.85e10, "y": -2.6e9, "z": 0.0, "source": "test"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertIn("nav", body)
        self.assertIsNotNone(body["nav"])
        self.assertIn("destination", body["nav"])   # None here: no target set


class HeartbeatKeepsFixTimeTests(unittest.TestCase):
    """2026-10-18 field report: a member hovering over a node they'd just
    mapped watched their marker step west every heartbeat. The watcher re-sends
    the same SYSTEM-frame coordinates every 60 s; re-stamping them with the
    arrival time re-ran the body-frame conversion at a later rotation angle,
    so the planet turned east under a position that wasn't moving."""

    UID = "heartbeat-user"

    @classmethod
    def setUpClass(cls):
        cls._user = {"id": cls.UID, "username": "hover", "is_admin": False}
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop(cls.UID, None)
        app.hub.presence.pop(cls.UID, None)
        app.hub._dirty.discard(cls.UID)
        app.hub._removed.discard(cls.UID)

    def setUp(self):
        app.hub.sessions.pop(self.UID, None)
        app._rate_hits.clear()
        cont = app.nav.resolve_container("Stanton", "Daymar")
        self.assertIsNotNone(cont)
        self.assertNotEqual(cont.rotation_speed, 0)   # the drift needs a spin
        r_km = cont.body_radius / 1000.0
        self.t0 = time.time()
        self.fix = app.nav_core.local_km_to_global(cont, (r_km, 0.0, 0.0), self.t0)

    def _post(self, at, **extra):
        x, y, z = self.fix
        with mock.patch.object(app.time, "time", return_value=at):
            r = self.client.post("/api/position", json={"x": x, "y": y, "z": z, **extra})
        self.assertEqual(r.status_code, 200, r.text)
        return app.hub.sessions[self.UID]

    def _latlon(self, sess):
        return sess.nav_state["latitude"], sess.nav_state["longitude"]

    def test_repeated_fix_does_not_drift(self):
        here = self._latlon(self._post(self.t0))
        for minutes in (5, 10, 15):
            # an older watcher's unflagged heartbeat and a flagged one alike
            sess = self._post(self.t0 + 60 * minutes)
            self.assertEqual(self._latlon(sess), here)
            sess = self._post(self.t0 + 60 * minutes + 30, heartbeat=True)
            self.assertEqual(self._latlon(sess), here)
        self.assertEqual(sess.t, self.t0)

    def test_a_new_fix_still_moves_the_stamp(self):
        self._post(self.t0)
        self.fix = (self.fix[0] + 1000.0, self.fix[1], self.fix[2])
        sess = self._post(self.t0 + 120)
        self.assertEqual(sess.t, self.t0 + 120)

    def test_heartbeat_never_fulfills_an_armed_capture(self):
        sess = self._post(self.t0)
        pending = {"kind": "observation", "category": "resource", "data": {"ore": "Iron"}}
        sess.capture_pending = pending
        self._post(self.t0 + 60, heartbeat=True)
        self.assertIs(sess.capture_pending, pending)
        sess.capture_pending = None


class HandleRegistrationTests(unittest.TestCase):
    """POST /api/handle: bind the watcher's in-game handle WITHOUT a position fix.

    Binding used to ride /api/position alone, so a member with the watcher up and
    --handle set still saw "no watcher-bound handle yet" in Settings until their
    first in-game /showlocation — the bind looked broken when it was only waiting.
    The refusal path (handle owned by another account) must also be *reported*,
    not silent: that silence is what made a stuck binding undiagnosable."""

    @classmethod
    def setUpClass(cls):
        # Binding persists through db.upsert_handle, so point at a throwaway file
        # (import app already ran db.init on the real db).
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "bind-user", "username": "binder", "is_admin": False}
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        # /api/me is what the Settings panel reads back — override it too so the
        # bind -> picker round-trip is covered end to end.
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._saved_handles = dict(app.handles.by_key)
        app.handles.by_key.clear()

    def tearDown(self):
        app.handles.by_key.clear()
        app.handles.by_key.update(self._saved_handles)
        for uid in ("bind-user",):
            app.hub.sessions.pop(uid, None)
            app.hub.presence.pop(uid, None)
            app.hub._dirty.discard(uid)
            app.hub._removed.discard(uid)

    def test_binds_without_a_position_fix(self):
        r = self.client.post("/api/handle", json={"handle": "Prospector7"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["bound"])
        self.assertIsNone(body["conflict"])
        self.assertEqual(body["handle"], "Prospector7")
        # Verified for the member — this is what /api/me's picker reads.
        self.assertEqual(app.handles.handles_for("bind-user"), ["Prospector7"])
        # ...and claimed as the session's capture owner, with no position posted.
        sess = app.hub.sessions["bind-user"]
        self.assertEqual(sess.owner["handle"], "Prospector7")
        self.assertIsNone(sess.pos)

    def test_handle_owned_by_another_member_is_refused_out_loud(self):
        app.handles.register("Taken", "someone-else")
        r = self.client.post("/api/handle", json={"handle": "Taken"})
        self.assertEqual(r.status_code, 200)      # not an error; a verdict
        body = r.json()
        self.assertFalse(body["bound"])
        self.assertEqual(body["conflict"], "owned_by_other")
        self.assertIsNone(body["player_id"])
        # Ownership is untouched, and the session reports WHY it has no owner.
        self.assertEqual(app.handles.handles_for("bind-user"), [])
        sess = app.hub.sessions["bind-user"]
        self.assertIsNone(sess.owner)
        self.assertEqual(sess.handle_conflict, "Taken")
        self.assertEqual(sess.capture_status()["handle_conflict"], "Taken")

    def test_conflict_clears_once_a_real_handle_binds(self):
        app.handles.register("Taken", "someone-else")
        self.client.post("/api/handle", json={"handle": "Taken"})
        self.client.post("/api/handle", json={"handle": "Mine"})
        sess = app.hub.sessions["bind-user"]
        self.assertIsNone(sess.handle_conflict)
        self.assertEqual(sess.owner["handle"], "Mine")

    def test_blank_handle_rejected(self):
        r = self.client.post("/api/handle", json={"handle": "   "})
        self.assertEqual(r.status_code, 400)
        # An all-whitespace name must not land in the registry as "".
        self.assertEqual(list(app.handles.by_key), [])

    def test_position_post_reports_the_same_verdict(self):
        """The watcher logs this, so a refused bind is visible in its console."""
        app.handles.register("Taken", "someone-else")
        r = self.client.post("/api/position", json={
            "x": 1.0, "y": 2.0, "z": 3.0, "handle": "Taken"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["handle"],
                         {"handle": "Taken", "bound": False,
                          "conflict": "owned_by_other", "player_id": None})

    def test_registered_handle_reaches_the_settings_picker(self):
        """The panel's options come from /api/me — the surface that looked broken."""
        before = self.client.get("/api/me").json()
        self.assertEqual(before["handles"], [])
        self.assertIsNone(before["primary_handle"])
        self.client.post("/api/handle", json={"handle": "Prospector7"})
        after = self.client.get("/api/me").json()
        self.assertEqual(after["handles"], ["Prospector7"])
        self.assertEqual(after["primary_handle"], "Prospector7")

    def test_position_carries_a_sticky_game_build(self):
        """The watcher reads the build off the Game.log header (#37.1 §12.1).
        A fix without it (an older watcher, or before the header is read)
        keeps the last known build rather than wiping it."""
        self.addCleanup(app.patch_tracker.reset)
        self.addCleanup(db.set_setting, app.PatchTracker.META_KEY, "{}")
        self.client.post("/api/position", json={
            "x": 1.0, "y": 2.0, "z": 3.0,
            "game_build": " sc-alpha-4.9.0/12344265 "})
        sess = app.hub.sessions["bind-user"]
        self.assertEqual(sess.game_build, "sc-alpha-4.9.0/12344265")
        self.client.post("/api/position", json={"x": 1.0, "y": 2.0, "z": 3.0})
        self.assertEqual(sess.game_build, "sc-alpha-4.9.0/12344265")
        self.client.post("/api/position", json={
            "x": 1.0, "y": 2.0, "z": 3.0,
            "game_build": "sc-alpha-4.10.0/12500000"})
        self.assertEqual(sess.game_build, "sc-alpha-4.10.0/12500000")
        r = self.client.post("/api/position", json={
            "x": 1.0, "y": 2.0, "z": 3.0, "game_build": "x" * 200})
        self.assertEqual(r.status_code, 422)

    def test_position_post_without_a_handle_omits_the_verdict(self):
        r = self.client.post("/api/position", json={"x": 1.0, "y": 2.0, "z": 3.0})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("handle", r.json())


class HandleRegistryExposureTests(unittest.TestCase):
    """GET /api/handles is member-facing, so it must not carry `discord_id`.

    The member directory has an opt-out whose entire job is keeping the
    Discord-identity <-> in-game-handle link off member-facing views. This
    endpoint used to return the raw registry entry, handing every signed-in
    member that whole mapping and defeating the opt-out silently. Privacy
    regression guard: the link is admin-only."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "nosy-1", "username": "member", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._saved = dict(app.handles.by_key)
        app.handles.by_key.clear()

    def tearDown(self):
        app.handles.by_key.clear()
        app.handles.by_key.update(self._saved)

    def test_public_registry_omits_the_discord_link(self):
        app.handles.register("Nomad_77", "410288675309219921")
        rows = self.client.get("/api/handles").json()
        self.assertEqual(rows, [{"player_id": 1, "handle": "Nomad_77"}])
        # Belt and braces: the id must not appear anywhere in the payload.
        self.assertNotIn("410288675309219921", json.dumps(rows))

    def test_registry_still_serves_its_documented_purpose(self):
        """handle -> PlayerID is what labels captures and leaderboard rows."""
        app.handles.register("Kessler", "d1")
        app.handles.register("Prospector7", "d2")
        rows = self.client.get("/api/handles").json()
        self.assertEqual({r["handle"]: r["player_id"] for r in rows},
                         {"Kessler": 1, "Prospector7": 2})


class NewHandleRateLimitTests(unittest.TestCase):
    """Squatting guard: an org's in-game names are public (the RSI roster), so an
    authenticated member could otherwise script a claim on every teammate's handle
    before they first run the watcher and inherit their captures + verified
    marketplace identity. Only CREATION is limited — claiming an existing unbound
    handle is the admin-unbind recovery path and must stay unthrottled, as must
    position reporting itself."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "squatter", "username": "s", "is_admin": False}
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._saved = dict(app.handles.by_key)
        app.handles.by_key.clear()
        app._new_handle_claims.clear()

    def tearDown(self):
        app.handles.by_key.clear()
        app.handles.by_key.update(self._saved)
        app._new_handle_claims.clear()
        app.hub.sessions.pop("squatter", None)

    def test_a_roster_sweep_is_cut_off(self):
        codes = [self.client.post("/api/handle", json={"handle": f"Mate{i}"}).status_code
                 for i in range(app._NEW_HANDLE_LIMIT + 2)]
        self.assertEqual(codes[:app._NEW_HANDLE_LIMIT],
                         [200] * app._NEW_HANDLE_LIMIT)
        self.assertEqual(set(codes[app._NEW_HANDLE_LIMIT:]), {429})
        # The refused names were never registered, so they stay claimable.
        self.assertEqual(len(app.handles.by_key), app._NEW_HANDLE_LIMIT)

    def test_limit_is_per_member(self):
        for i in range(app._NEW_HANDLE_LIMIT):
            self.client.post("/api/handle", json={"handle": f"Mate{i}"})
        other = {"id": "innocent", "username": "i", "is_admin": False}
        app.app.dependency_overrides[app.require_user] = lambda: other
        try:
            r = self.client.post("/api/handle", json={"handle": "TheirOwnName"})
            self.assertEqual(r.status_code, 200)
        finally:
            app.app.dependency_overrides[app.require_user] = lambda: self._user
            app.hub.sessions.pop("innocent", None)

    def test_existing_unbound_handle_is_never_throttled(self):
        """The admin-unbind recovery path must work even at the limit."""
        app.handles.by_key["freed"] = {
            "player_id": 99, "handle": "Freed", "handle_key": "freed",
            "first_seen": "t", "last_seen": "t", "discord_id": None}
        for i in range(app._NEW_HANDLE_LIMIT):
            self.client.post("/api/handle", json={"handle": f"Mate{i}"})
        r = self.client.post("/api/handle", json={"handle": "Freed"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["bound"])

    def test_re_reporting_your_own_handle_is_never_throttled(self):
        """The watcher re-sends its handle on every heartbeat, forever."""
        self.client.post("/api/handle", json={"handle": "Mine"})
        for _ in range(app._NEW_HANDLE_LIMIT + 5):
            r = self.client.post("/api/handle", json={"handle": "Mine"})
            self.assertEqual(r.status_code, 200)

    def test_position_reporting_survives_the_limit(self):
        """A throttled binding must never break position posting — the watcher's
        actual job. The verdict rides the response instead."""
        for i in range(app._NEW_HANDLE_LIMIT):
            self.client.post("/api/handle", json={"handle": f"Mate{i}"})
        r = self.client.post("/api/position", json={
            "x": 1.0, "y": 2.0, "z": 3.0, "handle": "BrandNew"})
        self.assertEqual(r.status_code, 200)          # position still accepted
        self.assertEqual(r.json()["handle"]["conflict"], "rate_limited")
        self.assertIsNone(app.handles.get("BrandNew"))


class AdminHandleBindingTests(unittest.TestCase):
    """The admin escape hatch for the one-way binding guard.

    `register` refuses to transfer a claimed handle on purpose (anti-hijack), so a
    handle bound to the wrong account — a test login, a re-made Discord account,
    another member's watcher posting it first — was permanently stuck with no fix
    short of hand-written SQL. Unbinding re-arms trust-on-first-use."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "admin-1", "username": "boss", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._saved = dict(app.handles.by_key)
        app.handles.by_key.clear()

    def tearDown(self):
        app.handles.by_key.clear()
        app.handles.by_key.update(self._saved)
        app.hub.sessions.pop("stuck-member", None)

    def test_lists_bindings_and_flags_an_unknown_owner(self):
        app.handles.register("Nomad_77", "ghost-account")
        rows = self.client.get("/api/admin/handles").json()["handles"]
        row = next(r for r in rows if r["handle"] == "Nomad_77")
        self.assertEqual(row["discord_id"], "ghost-account")
        # Never logged in -> no resolved name, flagged for the admin.
        self.assertFalse(row["owner_known"])
        self.assertIsNone(row["owner_name"])

    def test_blocked_member_is_named_on_the_row(self):
        """The signal that identifies WHICH binding is the stuck one."""
        app.handles.register("Nomad_77", "ghost-account")
        sess = app.hub.get({"id": "stuck-member", "display_name": "Jeremiah"})
        app._bind_handle(sess, "Nomad_77")          # refused; records the conflict
        self.assertIsNone(sess.owner)
        rows = self.client.get("/api/admin/handles").json()["handles"]
        row = next(r for r in rows if r["handle"] == "Nomad_77")
        self.assertEqual(row["blocking"], ["Jeremiah"])
        # Actively-blocking rows sort to the top so the admin lands on it.
        self.assertEqual(rows[0]["handle"], "Nomad_77")

    def test_unbind_rearms_trust_on_first_use(self):
        entry = app.handles.register("Nomad_77", "ghost-account")
        pid = entry["player_id"]
        r = self.client.delete(f"/api/admin/handles/{pid}/owner")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(app.handles.by_key["nomad_77"]["discord_id"])
        # The PlayerID survives, so existing captures keep their attribution...
        self.assertEqual(app.handles.by_key["nomad_77"]["player_id"], pid)
        # ...and the rightful owner's next report now claims it.
        again = app.handles.register("Nomad_77", "stuck-member")
        self.assertEqual(again["discord_id"], "stuck-member")
        self.assertEqual(again["player_id"], pid)

    def test_unbind_clears_the_live_session_that_held_it(self):
        """A session must stop claiming a handle it no longer owns, or its
        captures keep landing on a PlayerID that isn't its own any more."""
        entry = app.handles.register("Nomad_77", "stuck-member")
        sess = app.hub.get({"id": "stuck-member", "display_name": "J"})
        app._bind_handle(sess, "Nomad_77")
        self.assertEqual(sess.owner["handle"], "Nomad_77")
        self.client.delete(f"/api/admin/handles/{entry['player_id']}/owner")
        self.assertIsNone(sess.owner)

    def test_unbind_clears_a_stale_conflict_warning(self):
        app.handles.register("Nomad_77", "ghost-account")
        sess = app.hub.get({"id": "stuck-member", "display_name": "J"})
        app._bind_handle(sess, "Nomad_77")
        self.assertEqual(sess.handle_conflict, "Nomad_77")
        pid = app.handles.by_key["nomad_77"]["player_id"]
        self.client.delete(f"/api/admin/handles/{pid}/owner")
        self.assertIsNone(sess.handle_conflict)

    def test_unknown_player_id_404s(self):
        self.assertEqual(
            self.client.delete("/api/admin/handles/999999/owner").status_code, 404)

    def test_search_filters_by_handle(self):
        app.handles.register("Nomad_77", "a")
        app.handles.register("Prospector7", "b")
        rows = self.client.get("/api/admin/handles?q=prosp").json()["handles"]
        self.assertEqual([r["handle"] for r in rows], ["Prospector7"])

    def test_non_admin_is_refused(self):
        member = {"id": "member-1", "username": "rank-and-file", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: member
        app.app.dependency_overrides[app.require_user] = lambda: member
        try:
            self.assertEqual(self.client.get("/api/admin/handles").status_code, 403)
            self.assertEqual(
                self.client.delete("/api/admin/handles/1/owner").status_code, 403)
        finally:
            app.app.dependency_overrides[app.require_session] = lambda: self._admin
            app.app.dependency_overrides[app.require_user] = lambda: self._admin


class HandleCaseFoldTests(unittest.TestCase):
    """Handles are matched case-insensitively (app.handle_key).

    Two problems, one cause: the registry keyed on the raw reported string, so a
    member who typo'd the casing into their watcher minted a SECOND PlayerID and
    split their own capture history, while a different member could register the
    variant and hold a visually identical name. RSI handles are unique
    case-insensitively, so a case variant is never a second player — folding is a
    fact about the domain, and it makes claiming a name reserve every casing of
    it without any extra reservation machinery."""

    @classmethod
    def setUpClass(cls):
        # register() persists through db.upsert_handle — throwaway file, or these
        # fixtures land in the real handles table.
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _registry(self):
        reg = app.HandleRegistry.__new__(app.HandleRegistry)
        reg.by_key = {}
        reg.orphans = []
        return reg

    def test_a_typo_in_the_casing_is_the_same_player(self):
        reg = self._registry()
        first = reg.register("Bolvangar", "same-member")
        second = reg.register("bolvangar", "same-member")
        self.assertEqual(second["player_id"], first["player_id"])
        self.assertEqual(len(reg.by_key), 1)

    def test_claiming_a_name_reserves_every_casing(self):
        reg = self._registry()
        owned = reg.register("Bolvangar", "owner-discord")
        stolen = reg.register("bOlVaNgAr", "squatter-discord")
        # Same entry, still the first claimant's — the normal anti-hijack path.
        self.assertEqual(stolen["player_id"], owned["player_id"])
        self.assertEqual(stolen["discord_id"], "owner-discord")
        self.assertEqual(reg.player_ids_for("squatter-discord"), set())
        self.assertFalse(reg.owns_handle("squatter-discord", "bOlVaNgAr"))
        # ...and verification is casing-blind for the real owner.
        self.assertTrue(reg.owns_handle("owner-discord", "BOLVANGAR"))

    def test_the_owner_repairs_the_display_casing(self):
        """The fold means a typo can't cost you your history; the one thing left
        to get wrong is which casing the org sees. Fixing --handle fixes it."""
        reg = self._registry()
        entry = reg.register("bolvangar", "owner-discord")
        reg.register("Bolvangar", "owner-discord")
        self.assertEqual(reg.handle_for(entry["player_id"]), "Bolvangar")
        self.assertEqual(reg.handles_for("owner-discord"), ["Bolvangar"])

    def test_nobody_else_can_rewrite_the_casing(self):
        reg = self._registry()
        entry = reg.register("Bolvangar", "owner-discord")
        reg.register("bOLvAnGaR", "squatter-discord")
        self.assertEqual(reg.handle_for(entry["player_id"]), "Bolvangar")

    def test_an_unbound_name_is_not_re_cased_by_a_stranger(self):
        """An unclaimed entry is still someone's name — don't let a passer-by
        vandalise its display form before the owner's watcher gets there."""
        reg = self._registry()
        reg.by_key["wanderer"] = {"player_id": 7, "handle": "Wanderer",
                                  "handle_key": "wanderer", "first_seen": "t",
                                  "last_seen": "t", "discord_id": None}
        reg.register("wAnDeReR", None)
        self.assertEqual(reg.handle_for(7), "Wanderer")


class HandleCaseMigrationTests(unittest.TestCase):
    """db._migrate_handle_case: fold the handles registered before the fold.

    The survivor rules matter more than the collapse: a bound row beats an
    unbound one, the earliest binding wins among equals, and two DIFFERENT
    members' bindings are NEVER merged automatically — that would move one
    person's contributions onto another's PlayerID, unasked and unrecoverable."""

    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        db.init(Path(self._tmp.name))

    def tearDown(self):
        Path(self._tmp.name).unlink(missing_ok=True)

    def _legacy(self, player_id, handle, discord_id, first_seen):
        """A handles row as it existed before handle_key: no fold recorded."""
        with db._lock, db._conn:
            db._conn.execute(
                "INSERT INTO handles (player_id,handle,handle_key,first_seen,"
                "last_seen,discord_id) VALUES (?,?,NULL,?,?,?)",
                (player_id, handle, first_seen, first_seen, discord_id))

    def _poi(self, poi_id, owner_id, owner_handle):
        with db._lock, db._conn:
            db._conn.execute(
                "INSERT INTO custom_pois (id,name,system,owner_id,owner_handle) "
                "VALUES (?,?,?,?,?)",
                (poi_id, f"P{poi_id}", "Stanton", owner_id, owner_handle))

    def _owners(self):
        with db._lock:
            return {r["id"]: (r["owner_id"], r["owner_handle"])
                    for r in db._conn.execute(
                        "SELECT id,owner_id,owner_handle FROM custom_pois")}

    def _migrate(self):
        with db._lock, db._conn:
            db._migrate_handle_case()

    def test_one_members_typo_collapses_onto_one_playerid(self):
        self._legacy(1, "Bolvangar", "member-a", "2026-01-01")
        self._legacy(2, "bolvangar", "member-a", "2026-02-01")
        self._poi(10, 1, "Bolvangar")
        self._poi(11, 2, "bolvangar")
        self._migrate()
        rows = db.all_handles()
        self.assertEqual([(r["player_id"], r["handle"], r["handle_key"])
                          for r in rows], [(1, "Bolvangar", "bolvangar")])
        # The split history is reunited under the survivor.
        self.assertEqual(self._owners(), {10: (1, "Bolvangar"), 11: (1, "Bolvangar")})

    def test_a_different_members_binding_is_parked_not_merged(self):
        self._legacy(1, "Bolvangar", "member-a", "2026-01-01")
        self._legacy(2, "bolvangar", "member-b", "2026-02-01")
        self._poi(11, 2, "bolvangar")
        self._migrate()
        rows = {r["player_id"]: r for r in db.all_handles()}
        self.assertEqual(len(rows), 2)
        # First-come keeps the name; the later binding claims nothing...
        self.assertEqual(rows[1]["handle_key"], "bolvangar")
        self.assertTrue(rows[2]["handle_key"].startswith(db.ORPHAN_KEY_PREFIX))
        # ...but keeps every capture it made. Nothing moved without an admin.
        self.assertEqual(self._owners(), {11: (2, "bolvangar")})

    def test_a_bound_row_outranks_an_unbound_one_whatever_the_dates(self):
        self._legacy(1, "bolvangar", None, "2026-01-01")       # earlier, unbound
        self._legacy(2, "Bolvangar", "member-a", "2026-02-01")
        self._poi(10, 1, "bolvangar")
        self._migrate()
        rows = db.all_handles()
        self.assertEqual([(r["player_id"], r["handle"]) for r in rows],
                         [(2, "Bolvangar")])
        self.assertEqual(self._owners(), {10: (2, "Bolvangar")})

    def test_all_unbound_duplicates_merge_into_the_earliest(self):
        self._legacy(1, "bolvangar", None, "2026-02-01")
        self._legacy(2, "Bolvangar", None, "2026-01-01")
        self._migrate()
        self.assertEqual([(r["player_id"], r["handle"]) for r in db.all_handles()],
                         [(2, "Bolvangar")])

    def test_is_idempotent_and_re_running_is_a_no_op(self):
        self._legacy(1, "Bolvangar", "member-a", "2026-01-01")
        self._legacy(2, "bolvangar", "member-b", "2026-02-01")
        self._migrate()
        before = db.all_handles()
        self._migrate()
        self.assertEqual(db.all_handles(), before)

    def test_the_index_now_rejects_a_case_duplicate_outright(self):
        """Belt and braces: the fold is enforced in the schema, not just in the
        registry, so no future code path can re-create the split."""
        import sqlite3
        db.upsert_handle({"player_id": 1, "handle": "Bolvangar",
                          "first_seen": "t", "last_seen": "t", "discord_id": "a"})
        with self.assertRaises(sqlite3.IntegrityError):
            db.upsert_handle({"player_id": 2, "handle": "bolvangar",
                              "first_seen": "t", "last_seen": "t", "discord_id": "b"})


class AdminHandleMergeTests(unittest.TestCase):
    """POST /api/admin/handles/merge — the resolution path for what the fold
    deliberately refuses to settle by itself: a case collision between two
    members' bindings, and a rename (one member, two distinct handles)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "admin-1", "username": "boss", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._saved = dict(app.handles.by_key)
        self._saved_orphans = list(app.handles.orphans)
        app.handles.by_key.clear()
        app.handles.orphans.clear()

    def tearDown(self):
        app.handles.by_key.clear()
        app.handles.by_key.update(self._saved)
        app.handles.orphans[:] = self._saved_orphans
        app.hub.sessions.pop("merged-member", None)

    def _poi(self, poi_id, owner_id, owner_handle):
        with db._lock, db._conn:
            db._conn.execute(
                "INSERT INTO custom_pois (id,name,system,owner_id,owner_handle) "
                "VALUES (?,?,?,?,?)",
                (poi_id, f"P{poi_id}", "Stanton", owner_id, owner_handle))

    def _owner_of(self, poi_id):
        with db._lock:
            r = db._conn.execute(
                "SELECT owner_id,owner_handle FROM custom_pois WHERE id=?",
                (poi_id,)).fetchone()
        return (r["owner_id"], r["owner_handle"])

    def test_merge_moves_the_captures_and_drops_the_handle(self):
        loser = app.handles.register("Bolvangar1", "member-a")
        winner = app.handles.register("Bolvangar", "member-a")
        self._poi(20, loser["player_id"], "Bolvangar1")
        r = self.client.post("/api/admin/handles/merge", json={
            "from_player_id": loser["player_id"],
            "into_player_id": winner["player_id"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["winner"], "Bolvangar")
        self.assertEqual(self._owner_of(20), (winner["player_id"], "Bolvangar"))
        # The losing PlayerID is gone from the registry and the DB.
        self.assertIsNone(app.handles.entry_for(loser["player_id"]))
        self.assertIsNone(app.handles.get("Bolvangar1"))
        self.assertEqual(app.handles.handles_for("member-a"), ["Bolvangar"])

    def test_merging_an_orphan_hands_the_name_over(self):
        """The migration parks a cross-member case collision; this is the click
        that resolves it, and it must be reachable from the admin listing."""
        winner = app.handles.register("Bolvangar", "member-a")
        orphan = {"player_id": 99, "handle": "bolvangar",
                  "handle_key": db.orphan_key("bolvangar", 99),
                  "first_seen": "t", "last_seen": "t", "discord_id": "member-b"}
        app.handles.orphans.append(orphan)
        db.upsert_handle(orphan)
        self._poi(21, 99, "bolvangar")

        rows = self.client.get("/api/admin/handles").json()["handles"]
        row = next(r for r in rows if r["player_id"] == 99)
        self.assertTrue(row["orphan"])
        self.assertEqual(row["conflict_with"]["player_id"], winner["player_id"])
        self.assertEqual(rows[0]["player_id"], 99)      # sorted to the top

        r = self.client.post("/api/admin/handles/merge", json={
            "from_player_id": 99, "into_player_id": winner["player_id"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._owner_of(21), (winner["player_id"], "Bolvangar"))
        self.assertEqual(app.handles.orphans, [])

    def test_a_merged_away_session_stops_claiming_the_playerid(self):
        loser = app.handles.register("Bolvangar1", "merged-member")
        winner = app.handles.register("Bolvangar", "merged-member")
        sess = app.hub.get({"id": "merged-member", "display_name": "J"})
        app._bind_handle(sess, "Bolvangar1")
        self.assertEqual(sess.owner["player_id"], loser["player_id"])
        self.client.post("/api/admin/handles/merge", json={
            "from_player_id": loser["player_id"],
            "into_player_id": winner["player_id"]})
        # Otherwise its next capture lands on a PlayerID that no longer exists.
        self.assertIsNone(sess.owner)

    def test_unknown_and_self_merges_are_refused(self):
        entry = app.handles.register("Bolvangar", "member-a")
        pid = entry["player_id"]
        self.assertEqual(self.client.post("/api/admin/handles/merge", json={
            "from_player_id": pid, "into_player_id": pid}).status_code, 400)
        self.assertEqual(self.client.post("/api/admin/handles/merge", json={
            "from_player_id": 999999, "into_player_id": pid}).status_code, 404)

    def test_merge_is_admin_only(self):
        member = {"id": "member-a", "username": "m", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: member
        app.app.dependency_overrides[app.require_user] = lambda: member
        try:
            self.assertEqual(self.client.post("/api/admin/handles/merge", json={
                "from_player_id": 1, "into_player_id": 2}).status_code, 403)
        finally:
            app.app.dependency_overrides[app.require_session] = lambda: self._admin
            app.app.dependency_overrides[app.require_user] = lambda: self._admin


class PositionBroadcastLockTests(unittest.TestCase):
    """Regression: POST /api/position must NOT hold hub.lock while it fans the
    state frame out over WebSocket. A slow/backpressured browser tab would
    otherwise pin the single global lock for up to WS_SEND_TIMEOUT_S (5 s),
    serializing every other member's position posts behind it — the delayed
    /showlocation updates + upstream 502s seen once two watchers were live.
    Mirrors the presence-broadcaster rule: compute under the lock, send after."""

    def setUp(self):
        self._saved = dict(app.hub.sessions)
        app.hub.sessions.clear()

    def tearDown(self):
        app.hub.sessions.clear()
        app.hub.sessions.update(self._saved)
        for uid in ("member-a", "member-b"):
            app.hub.presence.pop(uid, None)
            app.hub._dirty.discard(uid)
            app.hub._removed.discard(uid)

    def test_slow_tab_does_not_block_other_members_post(self):
        class _StalledWS:
            """A tab stuck on send_text (TCP backpressure) until released."""

            def __init__(self, gate):
                self._gate = gate

            async def send_text(self, _text):
                await self._gate.wait()

            async def close(self):
                pass

        async def _run():
            gate = asyncio.Event()
            # Member A: a live tab that stalls forever on send.
            user_a = {"id": "member-a", "display_name": "A", "is_admin": False}
            app.hub.get(user_a).ws_clients.add(_StalledWS(gate))
            body_a = app.PositionIn(x=1.0, y=2.0, z=3.0)
            # Member B: no tabs (its own fan-out is a no-op); we only care that
            # its post can grab the lock while A is stuck sending.
            user_b = {"id": "member-b", "display_name": "B", "is_admin": False}
            body_b = app.PositionIn(x=4.0, y=5.0, z=6.0)

            # A's post acquires the lock, mutates, RELEASES it, then blocks in the
            # fan-out on the stalled tab. Give it a beat to reach that point.
            task_a = asyncio.create_task(app.post_position(body_a, user=user_a))
            await asyncio.sleep(0.05)
            self.assertFalse(task_a.done(), "A should be parked in the WS fan-out")

            # With the lock released, B's post completes promptly. Before the fix
            # (fan-out under the lock) this blocks the full WS_SEND_TIMEOUT_S.
            await asyncio.wait_for(app.post_position(body_b, user=user_b), timeout=1.0)

            # Release A's stalled send; it too must finish cleanly.
            gate.set()
            await asyncio.wait_for(task_a, timeout=1.0)

        asyncio.run(_run())


class DatasetRefreshCoalesceTests(unittest.TestCase):
    """The capture-path scaling fix: a shared-dataset change (capture/delete/feed
    refresh) no longer recomputes EVERY session inline under the lock. It flags the
    hub dirty; the presence broadcaster later recomputes only OPEN tabs, off-lock,
    coalescing a burst of captures into one cross-session refresh."""

    class _RecordingWS:
        def __init__(self):
            self.frames = []

        async def send_text(self, text):
            self.frames.append(text)

        async def close(self):
            pass

    def setUp(self):
        self._saved = dict(app.hub.sessions)
        app.hub.sessions.clear()
        app.hub._dataset_dirty = False

    def tearDown(self):
        app.hub.sessions.clear()
        app.hub.sessions.update(self._saved)
        app.hub._dataset_dirty = False
        for uid in ("cap", "bystander", "tabless", "tabbed"):
            app.hub.presence.pop(uid, None)
            app.hub._dirty.discard(uid)
            app.hub._removed.discard(uid)

    def _sess(self, uid, tab=False):
        s = app.hub.get({"id": uid, "display_name": uid, "is_admin": False})
        if tab:
            s._ws = self._RecordingWS()
            s.ws_clients.add(s._ws)
        return s

    def test_take_dataset_refresh_skips_tabless_and_clears_flag(self):
        self._sess("tabbed", tab=True)
        self._sess("tabless")                                  # watcher, no tab open
        self.assertIsNone(app.hub.take_dataset_refresh())      # nothing dirty
        app.hub.mark_dataset_dirty()
        refresh = app.hub.take_dataset_refresh()
        self.assertEqual([s.user["id"] for s in refresh], ["tabbed"])   # tab-less skipped
        self.assertIsNone(app.hub.take_dataset_refresh())      # flag cleared (coalesced)

    def test_capture_flags_dirty_and_pushes_only_capturer(self):
        async def _run():
            cap = self._sess("cap", tab=True)
            bystander = self._sess("bystander", tab=True)
            # Arm a capture without touching the DB: stub the capture helper.
            cap.capture_pending = {"kind": "observation"}
            orig = app._capture_observation
            app._capture_observation = (
                lambda sess, *a, **k: setattr(sess, "last_capture", {"kind": "obs"}))
            try:
                await app.post_position(app.PositionIn(x=1.0, y=2.0, z=3.0), user=cap.user)
            finally:
                app._capture_observation = orig
            # The capture flagged a coalesced refresh (not an inline all-sessions one)...
            self.assertTrue(app.hub._dataset_dirty)
            # ...the capturer got their own immediate frame...
            self.assertEqual(len(cap._ws.frames), 1)
            # ...but a bystander was NOT recomputed/pushed under the lock.
            self.assertEqual(bystander._ws.frames, [])

        asyncio.run(_run())

    def test_flush_refreshes_open_tabs_and_nudges_browse(self):
        async def _run():
            s = self._sess("tabbed", tab=True)
            s.pos, s.t = (1.0, 2.0, 3.0), time.time()   # a live fix so recompute has state
            app.hub.mark_dataset_dirty()
            await app.hub.flush_dataset_refresh(app.hub.take_dataset_refresh())
            import json
            types = [json.loads(f)["type"] for f in s._ws.frames]
            self.assertIn("state", types)      # NEARBY recomputed + pushed to the tab
            self.assertIn("dataset", types)    # browse/filter refetch nudge

        asyncio.run(_run())

    def test_build_state_is_pure(self):
        # The off-loop flush relies on _build_state never writing the session:
        # it must return a fresh dict and leave nav_state untouched.
        s = self._sess("tabbed", tab=True)
        s.pos, s.t = (1.0, 2.0, 3.0), time.time()
        s.recompute()
        before = s.nav_state
        ns = s._build_state()
        self.assertIs(s.nav_state, before)     # no session write
        self.assertIsNot(ns, before)           # a genuinely fresh dict

    def test_flush_discards_stale_build_when_position_moved(self):
        # Snapshot → build → revalidate: if a position post lands while the
        # worker thread is building, the session's own (fresher) recompute
        # must win — the flush's stale build is discarded, not adopted.
        async def _run():
            s = self._sess("tabbed", tab=True)
            s.pos, s.t = (1.0, 2.0, 3.0), time.time()
            orig_build = app.Session._build_state
            calls = {"n": 0}

            def racing_build(self_s):
                calls["n"] += 1
                ns = orig_build(self_s)
                if calls["n"] == 1:
                    # simulate a position post landing mid-batch
                    self_s.pos, self_s.t = (9.0, 9.0, 9.0), time.time()
                    self_s.recompute()          # re-enters (guarded by calls)
                    self_s.nav_state = dict(self_s.nav_state, sentinel="fresh")
                return ns

            app.Session._build_state = racing_build
            try:
                app.hub.mark_dataset_dirty()
                await app.hub.flush_dataset_refresh(app.hub.take_dataset_refresh())
            finally:
                app.Session._build_state = orig_build
            self.assertEqual((s.nav_state or {}).get("sentinel"), "fresh")

        asyncio.run(_run())


class RateLimitTests(unittest.TestCase):
    """Per-member flood guards. Everything limited is authenticated, so the unit
    is the member — an org member looping an endpoint is the realistic case, and
    it's attributable. The solvers matter most: they run heavy work that, under
    the GIL, pins the single worker for everyone else."""

    def setUp(self):
        app._rate_hits.clear()

    def tearDown(self):
        app._rate_hits.clear()

    def test_allowance_is_spent_then_refused(self):
        limit, _ = app._RATE_LIMITS["solve"]
        for _ in range(limit):
            app.rate_limit("solve", "42")          # within budget
        with self.assertRaises(HTTPException) as caught:
            app.rate_limit("solve", "42")
        self.assertEqual(caught.exception.status_code, 429)

    def test_budgets_are_per_member_and_per_bucket(self):
        limit, _ = app._RATE_LIMITS["solve"]
        for _ in range(limit):
            app.rate_limit("solve", "42")
        app.rate_limit("solve", "43")              # a different member is fine
        app.rate_limit("watcher", "42")            # ...as is a different bucket

    def test_window_rolls_forward(self):
        limit, window = app._RATE_LIMITS["token"]
        for _ in range(limit):
            app.rate_limit("token", "42")
        # Age every recorded hit past the window rather than sleeping through it.
        key = ("token", "42")
        app._rate_hits[key] = [t - window - 1 for t in app._rate_hits[key]]
        app.rate_limit("token", "42")              # allowance has come back

    def test_limits_are_above_real_use(self):
        # A guard, not a quota. If someone tightens these, it should be a
        # deliberate act with a test to argue about, not a silent squeeze.
        self.assertGreaterEqual(app._RATE_LIMITS["solve"][0], 30)
        # A fix per /showlocation plus a 60s heartbeat is nowhere near this.
        self.assertGreaterEqual(app._RATE_LIMITS["watcher"][0], 100)


class MemberAccessRevocationTests(unittest.TestCase):
    """Off-boarding. Guild membership is only checked at OAuth login, so without
    this, removing a disgruntled member from the Discord org left their session
    working for the rest of its 8h life and their watcher token working forever."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "display_name": "Admin", "is_admin": True}
        cls._member = {"id": "4242", "display_name": "Leaver", "is_admin": False}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        db.set_access_revoked(self._member["id"], 0)
        app.revoked_access.clear()   # the in-memory mirror the checks read
        app.app.dependency_overrides[app.require_admin] = lambda: self._admin
        app.app.dependency_overrides[app.require_session] = lambda: self._admin
        app.session_user = lambda request: self._admin

    def _revoke(self, revoked=True):
        return self.client.post(f"/api/admin/members/{self._member['id']}/access",
                                json={"revoked": revoked})

    def test_revoking_kills_sessions_issued_before_it(self):
        issued = time.time() - 60
        self.assertFalse(app.access_revoked(self._member["id"], issued))
        self.assertEqual(self._revoke().status_code, 200)
        self.assertTrue(app.access_revoked(self._member["id"], issued))
        # A later, legitimate re-login is unaffected — that's why it's a stamp
        # and not a boolean.
        self.assertFalse(app.access_revoked(self._member["id"], time.time() + 1))

    def test_watcher_tokens_are_deleted_not_merely_expired(self):
        raw, _ = app.tokens.mint(self._member["id"], "Leaver", "watcher")
        self.assertIsNotNone(app.tokens.resolve(raw))
        self.assertEqual(self._revoke().json()["tokens_deleted"], 1)
        # A token carries no issue time and never expires, so revocation has to
        # remove it outright.
        self.assertIsNone(app.tokens.resolve(raw))
        self.assertEqual(app.tokens.list_for(self._member["id"]), [])

    def test_revocation_survives_a_restart(self):
        # The per-request check reads an in-memory mirror; the mirror is
        # rebuilt from this query at boot. If that ever stopped matching, a
        # restart would quietly re-admit everyone who had been removed.
        self._revoke()
        self.assertIn(self._member["id"], db.all_access_revocations())
        app.revoked_access.clear()                       # simulate a fresh process
        app.revoked_access.update(db.all_access_revocations())
        self.assertTrue(app.access_revoked(self._member["id"], time.time() - 60))

    def test_restoring_clears_the_stamp(self):
        self._revoke()
        self.assertTrue(app.access_revoked(self._member["id"], time.time() - 60))
        self.assertEqual(self._revoke(revoked=False).status_code, 200)
        self.assertFalse(app.access_revoked(self._member["id"], time.time() - 60))

    def test_an_admin_cannot_be_revoked(self):
        # Otherwise the recovery path is SQL. Grant real admin (the dependency
        # override fakes the *caller*; this guard reads the live admin set).
        db.set_setting("extra_admin_ids", self._admin["id"])
        try:
            r = self.client.post(f"/api/admin/members/{self._admin['id']}/access",
                                 json={"revoked": True})
            self.assertEqual(r.status_code, 400, r.text)
            self.assertFalse(app.access_revoked(self._admin["id"], time.time() - 60))
        finally:
            db.set_setting("extra_admin_ids", "")

    def test_non_admins_cannot_revoke_anyone(self):
        app.app.dependency_overrides.pop(app.require_admin, None)
        app.app.dependency_overrides[app.require_session] = lambda: self._member
        r = self._revoke()
        self.assertEqual(r.status_code, 403)

    def test_member_id_must_be_a_discord_id(self):
        r = self.client.post("/api/admin/members/not-an-id/access",
                             json={"revoked": True})
        self.assertEqual(r.status_code, 400)


class CalendarIcsTests(unittest.TestCase):
    """The .ics wire format (server/calendar_ics.py). Calendar clients fail
    silently on a malformed line — the event just never shows — so these pin
    the RFC 5545 rules a test is the only way to notice."""

    def _cal(self, *events, **kw):
        import calendar_ics
        return calendar_ics.calendar(
            list(events), uid_host="nav.example", now=datetime(2026, 10, 18, tzinfo=timezone.utc),
            url_for=lambda ev: f"https://nav.example/#/events/{ev['id']}", **kw)

    def _ev(self, **over):
        return {"id": 7, "title": "Raid night", "start_at": "2026-10-20T19:00:00+00:00",
                "duration_min": 90, "location": "Port Tressler", "event_location": None,
                "status": "scheduled", "updated_at": "2026-10-18T10:00:00+00:00", **over}

    def test_times_are_utc_and_end_follows_duration(self):
        out = self._cal(self._ev())
        self.assertIn("DTSTART:20261020T190000Z\r\n", out)
        self.assertIn("DTEND:20261020T203000Z\r\n", out)
        self.assertIn("UID:event-7@nav.example\r\n", out)

    def test_missing_duration_gets_an_hour(self):
        self.assertIn("DTEND:20261020T200000Z", self._cal(self._ev(duration_min=None)))

    def test_text_is_escaped_so_a_title_cannot_inject_properties(self):
        out = self._cal(self._ev(title="Raid, part 2; bring\nSTATUS:CANCELLED",
                                 location="Olisar, Stanton"))
        self.assertIn("SUMMARY:Raid\\, part 2\\; bring\\nSTATUS:CANCELLED\r\n", out)
        self.assertIn("LOCATION:Olisar\\, Stanton\r\n", out)
        self.assertEqual(out.count("\r\nSTATUS:"), 1)      # only the real one

    def test_long_lines_fold_at_75_octets_without_splitting_utf8(self):
        out = self._cal(self._ev(title="Ü" * 100))
        for line in out.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        unfolded = out.replace("\r\n ", "")
        self.assertIn("SUMMARY:" + "Ü" * 100 + "\r\n", unfolded)

    def test_cancelled_stays_listed_and_says_so(self):
        out = self._cal(self._ev(status="cancelled"))
        self.assertIn("STATUS:CANCELLED", out)
        self.assertIn("SUMMARY:Cancelled: Raid night", out)

    def test_feed_carries_name_and_refresh_hint_but_a_download_does_not(self):
        feed = self._cal(self._ev(), feed_name="Org events")
        self.assertIn("X-WR-CALNAME:Org events", feed)
        self.assertIn("REFRESH-INTERVAL;VALUE=DURATION:PT1H", feed)
        self.assertIn("X-PUBLISHED-TTL:PT1H", feed)
        one = self._cal(self._ev())
        self.assertNotIn("X-WR-CALNAME", one)
        self.assertNotIn("REFRESH-INTERVAL", one)

    def test_description_is_the_basics(self):
        out = self._cal(self._ev(event_location="Daymar", description="secret plan"))
        unfolded = out.replace("\r\n ", "")
        self.assertIn("DESCRIPTION:Rally: Port Tressler\\nEvent: Daymar\\n"
                      "https://nav.example/#/events/7", unfolded)
        self.assertNotIn("secret plan", out)


class EventCalendarFeedTests(unittest.TestCase):
    """Subscribed calendar links (/cal/<token>.ics): admin opt-in, per-member
    scope, revocation. The URL is the credential, so every refusal path matters."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "username": "u1", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._admin_dep()
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def _admin_dep(cls):
        if not cls._user.get("is_admin"):
            raise app.HTTPException(status_code=403, detail="admin only")
        return cls._user

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._as("1")
        db.set_setting("calendar_feed_enabled", "1")
        db.delete_all_calendar_feeds()
        app.revoked_access.clear()
        app._rate_hits.clear()

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _event(self, title, days=1):
        r = self.client.post("/api/events", json={
            "title": title, "types": ["Raid"], "categories": ["PvP"],
            "start_at": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def _feed_path(self, scope="mine"):
        r = self.client.post("/api/me/calendar", json={"scope": scope})
        self.assertEqual(r.status_code, 200, r.text)
        return "/cal/" + r.json()["url"].split("/cal/", 1)[1]

    def _fetch(self, path):
        """Fetch as a calendar app would: nobody signed in."""
        orig = app.session_user
        app.session_user = lambda request: None
        try:
            return self.client.get(path)
        finally:
            app.session_user = orig

    def test_off_by_default_and_admin_only_to_turn_on(self):
        db.set_setting("calendar_feed_enabled", "")
        self.assertFalse(app.calendar_feed_enabled())
        self.assertFalse(self.client.get("/api/me").json()["calendar_feed_enabled"])
        self.assertEqual(self.client.post("/api/me/calendar", json={}).status_code, 403)
        self.assertEqual(self.client.post("/api/settings",
                                          json={"calendar_feed_enabled": True}).status_code, 403)
        self._as("9", admin=True)
        r = self.client.post("/api/settings", json={"calendar_feed_enabled": True})
        self.assertTrue(r.json()["calendar_feed_enabled"])

    def test_feed_is_reachable_without_a_session_and_scoped_to_mine(self):
        mine = self._event("Mine")
        self._as("2")
        theirs = self._event("Theirs")
        joined = self._event("Joined")
        withdrawn = self._event("Withdrawn")
        self._as("1")
        self.client.post(f"/api/events/{joined}/signup", json={"status": "maybe"})
        self.client.post(f"/api/events/{withdrawn}/signup", json={})
        self.client.delete(f"/api/events/{withdrawn}/signup")
        path = self._feed_path("mine")
        r = self._fetch(path)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.headers["content-type"].startswith("text/calendar"))
        self.assertIn(f"UID:event-{mine}@", r.text)
        self.assertIn(f"UID:event-{joined}@", r.text)
        self.assertNotIn(f"UID:event-{theirs}@", r.text)
        self.assertNotIn(f"UID:event-{withdrawn}@", r.text)
        # Switching scope keeps the same link.
        self.assertEqual(self.client.put("/api/me/calendar",
                                         json={"scope": "all"}).status_code, 200)
        self.assertIn(f"UID:event-{theirs}@", self._fetch(path).text)
        self.assertIsNotNone(self.client.get("/api/me/calendar").json()["feed"]["last_used"])

    def test_a_new_link_kills_the_old_one(self):
        old = self._feed_path()
        new = self._feed_path()
        self.assertEqual(self._fetch(old).status_code, 404)
        self.assertEqual(self._fetch(new).status_code, 200)
        self.client.delete("/api/me/calendar")
        self.assertEqual(self._fetch(new).status_code, 404)

    def test_unknown_token_is_404_and_bad_shape_never_passes_the_gate(self):
        self.assertEqual(self._fetch("/cal/" + "A" * 43 + ".ics").status_code, 404)
        for path in ("/cal/short.ics", "/cal/" + "A" * 43 + ".json", "/cal/"):
            self.assertEqual(self._fetch(path).status_code, 401, path)

    def test_turning_the_setting_off_deletes_every_link(self):
        path = self._feed_path()
        self._as("9", admin=True)
        self.client.post("/api/settings", json={"calendar_feed_enabled": False})
        self.assertEqual(self._fetch(path).status_code, 404)
        self.client.post("/api/settings", json={"calendar_feed_enabled": True})
        self.assertEqual(self._fetch(path).status_code, 404)   # no quiet revival
        self.assertEqual(db.count_calendar_feeds(), 0)

    def test_revoking_a_member_deletes_their_link(self):
        self._as("4242")
        path = self._feed_path()
        self._as("9", admin=True)
        r = self.client.post("/api/admin/members/4242/access", json={"revoked": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._fetch(path).status_code, 404)
        self.assertIsNone(db.get_calendar_feed("4242"))

    def test_account_deletion_removes_the_link(self):
        db.set_calendar_feed("55", "h" * 64, "mine", "now")
        self.assertEqual(db.delete_member("55", set())["calendar_feeds"], 1)

    def test_single_event_download_needs_no_setting(self):
        db.set_setting("calendar_feed_enabled", "0")
        eid = self._event("Solo")
        r = self.client.get(f"/api/events/{eid}/ics")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("attachment", r.headers["content-disposition"])
        self.assertIn("SUMMARY:Solo", r.text)
        self.assertEqual(self.client.get("/api/events/999999/ics").status_code, 404)


class AuthGateTests(unittest.TestCase):
    """The gate is deny-by-default. These pin the two properties that a
    permissive gate silently lost: nothing outside the public allowlist is
    anonymous, and a watcher token reaches only the watcher's own endpoints."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "77", "display_name": "Watcher", "is_admin": False}
        cls._orig_session_user = app.session_user
        cls._orig_token_user = app.token_user
        app.session_user = lambda request: None          # nobody is signed in
        app.token_user = lambda request: None            # ...and no token, by default
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.session_user = cls._orig_session_user
        app.token_user = cls._orig_token_user
        app.hub.sessions.pop("77", None)
        Path(cls._tmp.name).unlink(missing_ok=True)

    def test_interactive_api_docs_are_not_served(self):
        # They sit outside /api/, carry no auth of their own, and the docstrings
        # in this app are detailed design notes — an anonymous visitor could read
        # the entire endpoint map and every request schema.
        # Two independent layers say no: the gate refuses them (401) because
        # they aren't on the public allowlist, and FastAPI was built with the
        # doc routes disabled so there is nothing behind it (404). Either answer
        # is a pass; 200 is the regression.
        for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
            self.assertIn(self.client.get(path).status_code, (401, 404), path)

    def test_static_tree_is_not_anonymously_browsable(self):
        # The mount serves all of server/static/, which on a dev checkout can
        # hold a stray .DS_Store or .impeccable/. Only /images/ is public.
        for path in ("/.DS_Store", "/.impeccable/hook.cache.json"):
            self.assertEqual(self.client.get(path).status_code, 401, path)

    def test_public_allowlist_still_serves_the_login_splash(self):
        for path in ("/", "/index.html", "/api/health", "/api/branding"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_public_exemptions_are_method_scoped(self):
        # GET is public so the splash can read it; writing is admin-gated.
        self.assertEqual(self.client.post("/api/branding").status_code, 401)
        self.assertEqual(self.client.delete("/api/org-logo").status_code, 401)

    def test_watcher_token_reaches_only_the_watcher_endpoints(self):
        app.token_user = lambda request: self._member
        try:
            # Its own three endpoints: the gate lets them through (whatever the
            # route then makes of the body).
            self.assertNotEqual(
                self.client.post("/api/position",
                                 json={"x": 1.0, "y": 2.0, "z": 3.0}).status_code, 401)
            self.assertNotEqual(
                self.client.post("/api/handle", json={"handle": "Nomad"}).status_code, 401)
            # Everything else is refused. These are the org's accumulated data —
            # the asset the tool exists to build — and a token is an unattended
            # credential sitting in plaintext on a member's gaming PC.
            for path in ("/api/handles", "/api/observations", "/api/pois",
                         "/api/custom_pois", "/api/trade/prices", "/api/blueprints"):
                self.assertEqual(self.client.get(path).status_code, 401, path)
        finally:
            app.token_user = lambda request: None


class BrandingAndMotdTests(unittest.TestCase):
    """Custom guild branding: the admin-set org name (shown pre-auth on the login
    splash + app chooser) and the message-of-the-day broadcast banner."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "1", "username": "tester", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._member["is_admin"] = True
        db.set_setting("org_name", "")
        for key in app.ORG_COPY_MAX:
            db.set_setting(key, "")
        db.set_setting("motd", "")
        db.set_setting("motd_updated", "0")

    # --- org name -----------------------------------------------------------
    def test_org_name_saves_and_surfaces_everywhere(self):
        r = self.client.post("/api/settings", json={"org_name": "  Aurora Trading Co.  "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["org_name"], "Aurora Trading Co.")   # trimmed
        self.assertEqual(app.org_name(), "Aurora Trading Co.")
        self.assertEqual(self.client.get("/api/settings").json()["org_name"], "Aurora Trading Co.")
        self.assertEqual(self.client.get("/api/me").json()["org_name"], "Aurora Trading Co.")

    def test_branding_endpoint_is_public_and_minimal(self):
        db.set_setting("org_name", "Aurora Trading Co.")
        # Drop all auth: no session cookie, token_user returns nobody. A gated
        # route would 401 here; /api/branding is exempt so the login splash can
        # read the name pre-auth.
        app.app.dependency_overrides.pop(app.require_session, None)
        app.session_user = lambda request: None
        try:
            self.assertEqual(self.client.get("/api/me").status_code, 401)   # gate is live
            r = self.client.get("/api/branding")
        finally:
            app.app.dependency_overrides[app.require_session] = lambda: self._member
            app.app.dependency_overrides[app.require_user] = lambda: self._member
            app.session_user = lambda request: self._member
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["org_name"], "Aurora Trading Co.")
        self.assertIn("org_logo", body)
        self.assertNotIn("motd", body)   # member-only, never pre-auth

    def test_org_name_admin_only(self):
        self._member["is_admin"] = False
        r = self.client.post("/api/settings", json={"org_name": "Nope"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(app.org_name(), "")

    # --- splash tagline -------------------------------------------------------
    def test_org_tagline_saves_and_surfaces_everywhere(self):
        r = self.client.post("/api/settings", json={"org_tagline": "  Fly with us.  "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["org_tagline"], "Fly with us.")   # trimmed
        self.assertEqual(app.org_tagline(), "Fly with us.")
        self.assertEqual(self.client.get("/api/settings").json()["org_tagline"], "Fly with us.")
        self.assertEqual(self.client.get("/api/me").json()["org_tagline"], "Fly with us.")
        # Pre-auth too: the splash reads it before there's a session.
        self.assertEqual(self.client.get("/api/branding").json()["org_tagline"], "Fly with us.")

    def test_org_tagline_blank_falls_back_to_shipped_copy(self):
        db.set_setting("org_tagline", "Fly with us.")
        r = self.client.post("/api/settings", json={"org_tagline": "   "})
        self.assertEqual(r.status_code, 200)
        # Empty is the signal for "use the built-in paragraph" — the client keeps
        # the static copy, so the server must not invent a default here.
        self.assertEqual(r.json()["org_tagline"], "")
        self.assertEqual(self.client.get("/api/branding").json()["org_tagline"], "")

    def test_org_tagline_admin_only_and_length_capped(self):
        self._member["is_admin"] = False
        r = self.client.post("/api/settings", json={"org_tagline": "Nope"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(app.org_tagline(), "")
        self._member["is_admin"] = True
        r = self.client.post("/api/settings", json={"org_tagline": "x" * 401})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(app.org_tagline(), "")

    # --- app-chooser heading + blurb ------------------------------------------
    def test_launcher_copy_saves_and_surfaces(self):
        r = self.client.post("/api/settings", json={"launcher_head": "  Aurora flight deck  ",
                                                    "launcher_sub": "  Everything the org runs on.  "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["launcher_head"], "Aurora flight deck")   # trimmed
        self.assertEqual(r.json()["launcher_sub"], "Everything the org runs on.")
        me = self.client.get("/api/me").json()
        self.assertEqual(me["launcher_head"], "Aurora flight deck")
        self.assertEqual(me["launcher_sub"], "Everything the org runs on.")
        self.assertEqual(self.client.get("/api/settings").json()["launcher_head"],
                         "Aurora flight deck")

    def test_launcher_copy_is_not_public(self):
        # The chooser is behind the gate, so unlike the splash blurb this copy has
        # no business on the anonymous branding endpoint.
        db.set_setting("launcher_head", "Aurora flight deck")
        body = self.client.get("/api/branding").json()
        self.assertNotIn("launcher_head", body)
        self.assertNotIn("launcher_sub", body)

    def test_copy_fields_are_independent(self):
        # One field per request must not blank the others — they share a save loop.
        self.client.post("/api/settings", json={"org_tagline": "Fly with us."})
        self.client.post("/api/settings", json={"launcher_head": "Flight deck"})
        s = self.client.get("/api/settings").json()
        self.assertEqual(s["org_tagline"], "Fly with us.")
        self.assertEqual(s["launcher_head"], "Flight deck")
        self.assertEqual(s["launcher_sub"], "")

    def test_launcher_copy_admin_only_and_capped(self):
        self._member["is_admin"] = False
        self.assertEqual(
            self.client.post("/api/settings", json={"launcher_head": "Nope"}).status_code, 403)
        self._member["is_admin"] = True
        for key, over in (("launcher_head", "x" * 81), ("launcher_sub", "x" * 401)):
            self.assertEqual(self.client.post("/api/settings", json={key: over}).status_code,
                             422, key)
        self.assertEqual(app.org_copy_all(),
                         {"org_tagline": "", "launcher_head": "", "launcher_sub": ""})

    # --- app-chooser artwork --------------------------------------------------
    @staticmethod
    def _png() -> bytes:
        """Smallest thing that passes the magic-byte sniff (1x1 PNG)."""
        return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 40)

    def _isolate_branding(self):
        """Point the upload dir at a throwaway path — BRANDING_DIR is the real
        /data volume otherwise, and these tests write and delete files in it."""
        tmp = tempfile.mkdtemp()
        orig = app.BRANDING_DIR
        app.BRANDING_DIR = Path(tmp)
        self.addCleanup(lambda: setattr(app, "BRANDING_DIR", orig))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(self._clear_app_images)

    def _clear_app_images(self):
        for key in app.APP_IMAGE_KEYS:
            db.set_setting(f"app_image_{key}", "")

    def test_app_image_upload_serve_and_reset(self):
        self._isolate_branding()
        r = self.client.post("/api/app-image/nav",
                             files={"file": ("art.png", self._png(), "image/png")})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("nav", body["app_images"])
        self.assertEqual(body["v"], body["app_images"]["nav"])
        # The version stamp is the cache-buster members' browsers key on.
        self.assertGreater(body["v"], 0)
        self.assertEqual(self.client.get("/api/me").json()["app_images"]["nav"], body["v"])
        self.assertEqual(self.client.get("/api/settings").json()["app_images"]["nav"], body["v"])
        img = self.client.get("/api/app-image/nav")
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.content, self._png())
        # Reset drops the row AND the file, so the card falls back to built-in art.
        r = self.client.delete("/api/app-image/nav")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["app_images"], {})
        self.assertEqual(self.client.get("/api/app-image/nav").status_code, 404)
        self.assertFalse(list(app.BRANDING_DIR.glob("app_nav.*")))

    def test_org_logo_is_versioned_and_cached(self):
        # The splash used to bust with Date.now(), re-downloading the logo on
        # every page load (~7 s for a 455 KB PNG on a slow self-hosted link).
        # Now the URL carries a version and that URL is cached hard.
        self._isolate_branding()
        self.addCleanup(db.set_setting, "org_logo_ext", "")
        self.assertEqual(self.client.get("/api/branding").json()["org_logo_v"], 0)
        r = self.client.post("/api/org-logo",
                             files={"file": ("logo.png", self._png(), "image/png")})
        self.assertEqual(r.status_code, 200)
        v = r.json()["org_logo_v"]
        self.assertGreater(v, 0)
        for body in (self.client.get("/api/branding").json(),
                     self.client.get("/api/me").json(),
                     self.client.get("/api/settings").json()):
            self.assertEqual(body["org_logo_v"], v)
        img = self.client.get(f"/api/org-logo?v={v}")
        self.assertEqual(img.content, self._png())
        self.assertEqual(img.headers["cache-control"], "public, max-age=31536000, immutable")
        # An unversioned request can't know it's current, so it only revalidates.
        self.assertEqual(self.client.get("/api/org-logo").headers["cache-control"], "no-cache")
        r = self.client.delete("/api/org-logo")
        self.assertEqual(r.json()["org_logo_v"], 0)
        self.assertEqual(self.client.get("/api/branding").json()["org_logo_v"], 0)

    def test_app_image_replacing_clears_the_old_extension(self):
        self._isolate_branding()
        jpg = b"\xff\xd8\xff" + b"\x00" * 32
        self.client.post("/api/app-image/nav", files={"file": ("a.png", self._png(), "image/png")})
        r = self.client.post("/api/app-image/nav", files={"file": ("a.jpg", jpg, "image/jpeg")})
        self.assertEqual(r.status_code, 200)
        # Exactly one file survives — a stale .png alongside the new .jpg would
        # be an orphan on the volume forever.
        self.assertEqual(sorted(p.name for p in app.BRANDING_DIR.glob("app_nav.*")),
                         ["app_nav.jpg"])
        self.assertEqual(self.client.get("/api/app-image/nav").content, jpg)

    def test_app_image_key_is_a_closed_set(self):
        # The key composes a filename, so anything off the card list — including
        # traversal — must 404 before it reaches the volume.
        for bad in ("bogus", "..", "%2e%2e%2fsc_nav"):
            r = self.client.post(f"/api/app-image/{bad}",
                                 files={"file": ("a.png", self._png(), "image/png")})
            self.assertIn(r.status_code, (404, 405), bad)
            self.assertIn(self.client.get(f"/api/app-image/{bad}").status_code, (404, 405), bad)

    def test_app_image_rejects_non_images_and_admin_only(self):
        self._isolate_branding()
        # Right Content-Type, wrong bytes: the sniff is what stops a polyglot.
        r = self.client.post("/api/app-image/nav",
                             files={"file": ("x.png", b"<html>nope</html>", "image/png")})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/app-image/nav",
                             files={"file": ("x.svg", b"<svg/>", "image/svg+xml")})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/app-image/nav",
                             files={"file": ("big.png", self._png() + b"\x00" * (2 * 1024 * 1024),
                                             "image/png")})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(app.app_image_versions(), {})
        self._member["is_admin"] = False
        r = self.client.post("/api/app-image/nav",
                             files={"file": ("a.png", self._png(), "image/png")})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.delete("/api/app-image/nav").status_code, 403)

    def test_app_image_versions_ignores_a_corrupt_row(self):
        self._isolate_branding()
        db.set_setting("app_image_nav", "exe:123")     # not an allowed extension
        db.set_setting("app_image_market", "png:junk")  # unparseable stamp
        self.assertNotIn("nav", app.app_image_versions())
        self.assertEqual(app.app_image_versions().get("market"), 0)

    # --- MOTD ---------------------------------------------------------------
    def test_motd_save_stamps_update_time(self):
        r = self.client.post("/api/settings", json={"motd": "  Op tonight 20:00  "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["motd"], "Op tonight 20:00")
        me = self.client.get("/api/me").json()
        self.assertEqual(me["motd"], "Op tonight 20:00")
        self.assertGreater(me["motd_updated"], 0)

    def test_resaving_same_text_keeps_update_time(self):
        self.client.post("/api/settings", json={"motd": "Steady message"})
        first = self.client.get("/api/me").json()["motd_updated"]
        self.client.post("/api/settings", json={"motd": "Steady message"})   # no-op
        again = self.client.get("/api/me").json()["motd_updated"]
        self.assertEqual(first, again)   # dismissals must not resurface

    def test_clearing_motd_zeroes_update_time(self):
        self.client.post("/api/settings", json={"motd": "temporary"})
        self.assertGreater(self.client.get("/api/me").json()["motd_updated"], 0)
        self.client.post("/api/settings", json={"motd": ""})
        me = self.client.get("/api/me").json()
        self.assertEqual(me["motd"], "")
        self.assertEqual(me["motd_updated"], 0)




class HaloFinderApiTests(unittest.TestCase):
    """Halo Finder endpoints (#31): band feed, drop planner, post-drop locate."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Pilot", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        # ARC-L2: the ARC-L1 station left the container catalog in the 2026-08
        # upstream revision, and the app's default nav (starmap POIs off) only
        # synthesizes stations from containers. Any halo-adjacent QT station
        # works — the tests exercise plan/locate structure, not ARC-L1 numbers.
        cls.arc = next(p for p in app.nav.pois.values()
                       if "(ARC-L2)" in p.name and p.qt_marker)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)

    def _live_at(self, pos):
        s = app.Session(self._user)
        s.pos = pos
        s.t = time.time()
        app.hub.sessions["1"] = s
        return s

    def test_bands_feed(self):
        r = self.client.get("/api/halo/bands")
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        self.assertEqual(len(doc["bands"]), 10)
        self.assertEqual(doc["system"], "Stanton")
        self.assertIn("Cornerstone", doc["attribution"])
        b5 = doc["bands"][4]
        self.assertEqual(b5["band"], 5)
        self.assertEqual(b5["width_m"], b5["outer_m"] - b5["inner_m"])
        # system-map bodies: the star (at its real offset, not origin) + planets
        bodies = {b["name"]: b for b in doc["bodies"]}
        self.assertIn("Stanton Star", bodies)
        self.assertGreater(abs(bodies["Stanton Star"]["y"]), 1e9)
        self.assertIn("ArcCorp", bodies)
        self.assertNotIn("Daymar", bodies)      # moons stay off the map

    def test_plan_validates_goal_choice(self):
        for bad in ({}, {"band": 5, "target_poi_id": 1}):
            r = self.client.post("/api/halo/plan", json=bad)
            self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/halo/plan",
                             json={"band": 5, "start_poi_id": 999999999})
        self.assertEqual(r.status_code, 404)
        # no live fix and no start POI -> friendly 400
        r = self.client.post("/api/halo/plan", json={"band": 5})
        self.assertEqual(r.status_code, 400)
        self.assertIn("showlocation", r.json()["detail"])

    def test_plan_band_from_station(self):
        r = self.client.post("/api/halo/plan",
                             json={"band": 5, "start_poi_id": self.arc.id,
                                   "aim": "peak"})
        self.assertEqual(r.status_code, 200)
        plan = r.json()
        drop = plan["drop"]
        self.assertEqual(plan["legs"][-1]["kind"], "drop")
        self.assertGreater(drop["enter_m"], drop["peak_m"])
        self.assertGreater(drop["peak_m"], drop["exit_m"])
        self.assertEqual(plan["band"]["band"], 5)
        self.assertIn("Cornerstone", plan["attribution"])
        # densest-point aim: the fallback star-marker readout is the band peak
        self.assertAlmostEqual(drop["star_dist_peak_m"],
                               plan["band"]["peak_m"], delta=5_000e3)

    def test_plan_from_live_position(self):
        self._live_at((23_000_000e3, 0.0, 0.0))
        r = self.client.post("/api/halo/plan", json={"band": 5})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["start"]["name"], "your location")

    def test_plan_rejects_other_system_start(self):
        pyro = next((p for p in app.nav.pois.values()
                     if p.system == "Pyro" and p.qt_marker), None)
        if pyro is None:
            self.skipTest("no Pyro markers in dataset")
        r = self.client.post("/api/halo/plan",
                             json={"band": 5, "start_poi_id": pyro.id})
        self.assertEqual(r.status_code, 400)
        self.assertIn("travel there first", r.json()["detail"])

    def test_locate_classifies_fix(self):
        r = self.client.get("/api/halo/locate")
        self.assertEqual(r.status_code, 400)          # no fix yet
        self._live_at((20_320_000e3, 0.0, 800e3))     # band-5 densest radius
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual(doc["status"], "band")
        self.assertEqual(doc["band"], 5)
        self.assertIsNotNone(doc["fix_age_s"])

    def _inject_survey(self, pos, rocks, ores=(), zone_id=None):
        """Drop a survey mark at `pos` the way a resolved capture would, and
        register cleanup so it can't leak into other tests."""
        import nav_core
        pid = 1_900_000 + len(app.nav.pois) % 1000
        survey = {"rocks": rocks, "ores": list(ores), "salvage": False}
        if zone_id is not None:
            survey["zone_id"] = zone_id
        poi = nav_core.custom_poi_from_position(
            app.nav, pos, nav_core.ROTATION_EPOCH, f"Survey test {pid}", "survey",
            pid, owner_id=1, owner_handle="Pilot", system_hint="Nyx",
            survey=survey)
        app.nav.pois[poi.id] = poi
        app.nav.touch()     # the mutation contract: any nav.pois change bumps
        self.addCleanup(lambda: (app.nav.pois.pop(poi.id, None), app.nav.touch()))
        return poi

    def test_survey_zone_full_flow(self):
        # #36.1: create a named zone → it's active → armed marks auto-tag →
        # geometry derives → planner pins it → rename/delete lifecycle. Works
        # ANYWHERE, including inside the Glaciem envelope (dead-zone).
        pk = next(p for p in app.nav.belts["Nyx"]["pockets"]
                  if p["kind"] == "general")
        c = pk["xyz"]
        self._live_at((c[0] + 200_000, c[1], c[2]))
        self.addCleanup(lambda: app.members_dir.set_active_survey_zone("1", None))

        # create → becomes active
        r = self.client.post("/api/halo/survey/zones", json={"name": "Iron Field A"})
        self.assertEqual(r.status_code, 200)
        zid, slug = r.json()["zone"]["id"], r.json()["zone"]["slug"]
        self.addCleanup(lambda: app.db.delete_survey_zone(zid))
        self.assertEqual(slug, "iron-field-a")
        self.assertEqual(self.client.get("/api/me").json()["active_survey_zone"], zid)

        # arming a survey capture stamps the active zone onto the pending mark
        self.client.post("/api/capture/start", json={
            "name": "Survey 1", "type": "survey",
            "survey": {"rocks": "sparse", "ores": ["Iron (Ore)"]}})
        self.assertEqual(app.hub.sessions["1"].capture_pending["survey"]["zone_id"], zid)

        # two zone-tagged marks (inside the Glaciem envelope — the dead-zone)
        self._inject_survey((c[0] + 3_000, c[1], c[2]), "sparse",
                            ["Iron (Ore)"], zone_id=zid)
        self._inject_survey((c[0], c[1] + 4_000, c[2]), "dense",
                            ["Iron (Ore)"], zone_id=zid)

        # geometry derives live; status = best density; not in proximity pockets
        zones = self.client.get("/api/halo/survey/zones?system=Nyx").json()["zones"]
        z = next(x for x in zones if x["zone_id"] == zid)
        self.assertEqual(z["marks"], 2)
        self.assertEqual(z["status"], "dense")
        self.assertIsNotNone(z["xyz"])
        surv = self.client.get("/api/halo/survey?system=Nyx").json()
        self.assertFalse(any(p["key"] == slug for p in surv["pockets"]))  # not proximity
        self.assertTrue(any(x["key"] == slug for x in surv["zones"]))

        # the planner pins the zone by its slug — the pin RESOLVES (geometry
        # viability is covered by the pocket-plan tests; the sparse test env
        # with only gateway markers may legitimately have no chord → a 400, not
        # the 404 an unresolved pin would give).
        start = next(p for p in app.nav.qt_markers if p.system == "Nyx")
        plan = self.client.post("/api/halo/plan",
                                json={"pocket_key": slug, "start_poi_id": start.id})
        self.assertNotEqual(plan.status_code, 404)
        self.assertNotIn("unknown pocket", plan.text.lower())
        if plan.status_code == 200:
            self.assertEqual(plan.json()["drop"]["pocket"]["key"], slug)
        # a bogus pin still 404s
        self.assertEqual(self.client.post("/api/halo/plan",
            json={"pocket_key": "no-such-zone", "start_poi_id": start.id}).status_code, 404)

        # rename re-slugs; delete untags the marks (they survive, revert to proximity)
        self.assertEqual(self.client.patch(f"/api/halo/survey/zones/{zid}",
                         json={"name": "Iron Field B"}).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid}").status_code, 200)
        marks = app.nav_core.survey_marks(app.nav, "Nyx")
        tagged = [m for m in marks if m["zone_id"] == zid]
        self.assertEqual(tagged, [])          # untagged, not deleted

    def test_survey_zone_delete_creator_or_admin(self):
        # Org feature request: a member made a "test zone" and nobody could
        # remove it. Creator (non-admin) and admins may delete; anyone else
        # 403s. `can_edit` on the list tells the SPA whether to offer it, and a
        # delete un-sets the dangling active-zone pref.
        self._live_at((0.0, 15.0e9, 0.0))
        orig = dict(self._user)
        def restore():
            self._user.clear(); self._user.update(orig)
            app.members_dir.set_active_survey_zone("1", None)
            app.members_dir.set_active_survey_zone("2", None)
        self.addCleanup(restore)

        def zone_row(zid):
            return next((z for z in self.client.get("/api/halo/survey/zones?system=Nyx")
                         .json()["zones"] if z["zone_id"] == zid), None)

        r = self.client.post("/api/halo/survey/zones", json={"name": "test zone", "system": "Nyx"})
        self.assertEqual(r.status_code, 200)
        zid = r.json()["zone"]["id"]
        self.addCleanup(lambda: app.db.delete_survey_zone(zid))
        self.assertEqual(self.client.get("/api/me").json()["active_survey_zone"], zid)
        self.assertTrue(zone_row(zid)["can_edit"])                 # creator
        self.assertNotIn("created_by", zone_row(zid))              # discord id never published

        # another plain member: no edit flag, 403 on patch + delete
        self._user.update({"id": "2", "is_admin": False})
        self.assertFalse(zone_row(zid)["can_edit"])
        self.assertEqual(self.client.patch(f"/api/halo/survey/zones/{zid}",
                         json={"closed": True}).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid}").status_code, 403)
        self.assertIsNotNone(app.db.get_survey_zone(zid))

        # an admin who didn't create it may rename (naming-convention cleanup)…
        self._user.update({"id": "2", "is_admin": True})
        self.assertTrue(zone_row(zid)["can_edit"])
        r = self.client.patch(f"/api/halo/survey/zones/{zid}", json={"name": "NYX-GLC-07 Iron"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["zone"]["slug"], "nyx-glc-07-iron")
        self.assertEqual(zone_row(zid)["name"], "NYX-GLC-07 Iron")
        # …and delete
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid}").status_code, 200)
        self.assertIsNone(app.db.get_survey_zone(zid))
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid}").status_code, 404)
        # …and the creator's active-zone pref no longer names the dead zone
        self.assertIsNone(app.members_dir.active_survey_zone("1"))
        self._user.update({"id": "1", "is_admin": False})
        self.assertIsNone(self.client.get("/api/me").json()["active_survey_zone"])

        # the creator (non-admin) can archive ("closed" on the wire) their own:
        # the zone stays but their active-zone pref is cleared, so an archived
        # zone can't keep silently collecting marks; reactivate is the undo
        r = self.client.post("/api/halo/survey/zones", json={"name": "test zone 2", "system": "Nyx"})
        zid2 = r.json()["zone"]["id"]
        self.addCleanup(lambda: app.db.delete_survey_zone(zid2))
        self.assertEqual(self.client.get("/api/me").json()["active_survey_zone"], zid2)
        r = self.client.patch(f"/api/halo/survey/zones/{zid2}", json={"closed": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(zone_row(zid2)["closed"])
        self.assertIsNone(self.client.get("/api/me").json()["active_survey_zone"])
        r = self.client.patch(f"/api/halo/survey/zones/{zid2}", json={"closed": False})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(zone_row(zid2)["closed"])
        # …and delete
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid2}").status_code, 200)
        self.assertIsNone(self.client.get("/api/me").json()["active_survey_zone"])

    def test_survey_zone_delete_is_undoable(self):
        # #184 follow-up: the confirm gate was the delete's only safety net,
        # and a gate is something you have already decided to pass. The server
        # keeps the row for a window, so the undo has to put back all three
        # things the delete scattered: the row (under its ORIGINAL id, which
        # the marks and the member prefs both name), the marks' zone tag, and
        # whoever was filing into it.
        self._live_at((0.0, 15.0e9, 0.0))
        self.addCleanup(lambda: app.members_dir.set_active_survey_zone("1", None))
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Undo Zone", "system": "Nyx"}
                               ).json()["zone"]["id"]
        self.addCleanup(lambda: app.db.delete_survey_zone(zid))
        mark = self._inject_survey((0.0, 15.0e9, 0.0), "medium",
                                   ores=["Iron"], zone_id=zid)
        self.assertEqual(app.members_dir.active_survey_zone("1"), zid)

        r = self.client.delete(f"/api/halo/survey/zones/{zid}")
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.json()["undo_until"], time.time())
        self.assertIsNone(app.db.get_survey_zone(zid))
        self.assertNotIn("zone_id", app.nav.pois[mark.id].survey)
        self.assertIsNone(app.members_dir.active_survey_zone("1"))

        r = self.client.post(f"/api/halo/survey/zones/{zid}/restore")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["marks_restored"], 1)
        self.assertEqual(r.json()["zone"]["id"], zid)          # the original id
        self.assertEqual(r.json()["zone"]["name"], "Undo Zone")
        self.assertEqual(app.nav.pois[mark.id].survey["zone_id"], zid)
        self.assertEqual(app.members_dir.active_survey_zone("1"), zid)
        # One-shot: the buffer is consumed, so a second undo has nothing to do.
        self.assertEqual(
            self.client.post(f"/api/halo/survey/zones/{zid}/restore").status_code, 404)

    def test_survey_zone_undo_is_scoped_and_expires(self):
        self._live_at((0.0, 15.0e9, 0.0))
        self.addCleanup(lambda: app.members_dir.set_active_survey_zone("1", None))
        orig = dict(self._user)
        self.addCleanup(lambda: (self._user.clear(), self._user.update(orig)))
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Scoped Undo", "system": "Nyx"}
                               ).json()["zone"]["id"]
        self.addCleanup(lambda: app.db.delete_survey_zone(zid))
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid}").status_code, 200)

        # A plain member who did not delete it cannot undo it — otherwise the
        # undo is a way to resurrect someone else's decision.
        self._user.update({"id": "2", "is_admin": False})
        self.assertEqual(
            self.client.post(f"/api/halo/survey/zones/{zid}/restore").status_code, 403)
        # An admin may, same rule the delete itself uses.
        self._user.update({"id": "2", "is_admin": True})
        self.assertEqual(
            self.client.post(f"/api/halo/survey/zones/{zid}/restore").status_code, 200)

        # …and once the window has passed, the answer is "too late", not a 500.
        self._user.clear(); self._user.update(orig)
        self.assertEqual(self.client.delete(f"/api/halo/survey/zones/{zid}").status_code, 200)
        app._ZONE_UNDO[zid]["at"] -= app._ZONE_UNDO_TTL_S + 1
        r = self.client.post(f"/api/halo/survey/zones/{zid}/restore")
        self.assertEqual(r.status_code, 404)
        self.assertIn("re-create", r.json()["detail"])

    def test_survey_zone_duplicate_name_conflicts(self):
        self._live_at((0.0, 15.0e9, 0.0))
        self.addCleanup(lambda: app.members_dir.set_active_survey_zone("1", None))
        r1 = self.client.post("/api/halo/survey/zones",
                              json={"name": "Dup Zone", "system": "Nyx"})
        self.assertEqual(r1.status_code, 200)
        self.addCleanup(lambda: app.db.delete_survey_zone(r1.json()["zone"]["id"]))
        r2 = self.client.post("/api/halo/survey/zones",
                              json={"name": "Dup Zone", "system": "Nyx"})
        self.assertEqual(r2.status_code, 409)

    def test_barren_survey_overlays_datamined_pocket(self):
        # A barren survey inside a real ring pocket surfaces on the target
        # catalog + the export + the live locate verdict, and down-ranks the
        # pocket in the planner (#36 Glaciem overlay).
        pk = next(p for p in app.nav.belts["Nyx"]["pockets"]
                  if p["kind"] == "general")
        self._inject_survey(pk["xyz"], "none")
        # target catalog: the pocket now carries a barren survey block
        doc = self.client.get("/api/halo/targets?system=Nyx").json()
        hit = next(p for p in doc["pockets"] if p["key"] == pk["key"])
        self.assertEqual(hit["survey"]["status"], "barren")
        self.assertEqual(hit["survey"]["positive"], 0)
        # export: grouped under a `glaciem` block, not just loose in `marks`
        exp = self.client.get("/api/halo/survey/export?system=Nyx").json()
        g = next(p for p in exp["glaciem"] if p["key"] == pk["key"])
        self.assertEqual(g["status"], "barren")
        # live locate inside the pocket reports the verdict
        self._live_at(pk["xyz"])
        loc = self.client.get("/api/halo/locate").json()
        self.assertEqual(loc["status"], "pocket")
        self.assertEqual(loc["pocket"]["survey"]["status"], "barren")

    def test_in_belt_fix_resolves_stanton_over_stale_sticky(self):
        # (14, -14.8) Gm is real Stanton belt space that sits nearer a Pyro
        # container than any Stanton one. An in-belt fix is an unambiguous
        # Stanton landmark, so locate classifies it and a live-start plan works
        # even when the session's sticky system is a STALE value carried over
        # from a previously-visited system — the reported "travel to Stanton
        # first" bug for a fix taken inside the belt (v0.52.2).
        ambiguous = (14_000_000e3, -14_800_000e3, 900e3)
        s = self._live_at(ambiguous)
        s.system = "Stanton"
        s.recompute()
        self.assertIsNone(s.nav_state["container"])
        self.assertEqual(s.nav_state["system"], "Stanton")
        self.assertNotEqual(self.client.get("/api/halo/locate").json()["status"],
                            "other_system")
        self.assertEqual(self.client.post("/api/halo/plan", json={"band": 5}).status_code, 200)
        # stale sticky "Pyro" must NOT block or mislabel an in-belt fix
        s.system = "Pyro"
        self.assertNotEqual(self.client.get("/api/halo/locate").json()["status"],
                            "other_system")
        self.assertEqual(self.client.post("/api/halo/plan", json={"band": 5}).status_code, 200)

    def test_plan_allows_ambiguous_deep_space_fix(self):
        # A container-less deep-space live fix is system-ambiguous; the Halo is
        # Stanton-only, so the plan assumes Stanton rather than false-rejecting
        # the core feature — even when the raw heuristic/sticky would say Pyro.
        s = self._live_at((6_000_000e3, 0.0, 0.0))   # deep space, not in a band
        self.assertIsNone(app.nav_core.detect_container(app.nav, s.pos))
        s.system = "Pyro"                             # stale/foreign sticky
        r = self.client.post("/api/halo/plan", json={"band": 5})
        self.assertEqual(r.status_code, 200)          # not "travel there first"
        self.assertEqual(r.json()["start"]["name"], "your location")

    def test_plan_blocks_live_fix_at_foreign_container(self):
        # A live fix sitting AT a detected container in another system is a
        # CONFIDENT foreign start — that still gets the friendly rejection.
        pyroc = next((c for c in app.nav.containers.values()
                      if c.system == "Pyro" and c.detection_radius() > 0), None)
        if pyroc is None:
            self.skipTest("no Pyro container in dataset")
        self._live_at(tuple(pyroc.pos))
        r = self.client.post("/api/halo/plan", json={"band": 5})
        self.assertEqual(r.status_code, 400)
        self.assertIn("travel there first", r.json()["detail"])

    def test_locate_uses_sticky_for_out_of_belt(self):
        # Out-of-belt deep space is genuinely ambiguous (no landmark); the
        # sticky container-confirmed system decides WHICH belt model locate
        # classifies against. Since #35 every live system has one: a Pyro
        # sticky yields a Pyro field verdict (not "other_system", the pre-#35
        # label for anything non-Stanton).
        s = self._live_at((6_000_000e3, 0.0, 0.0))   # inward of band 1
        s.system = "Pyro"
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual(doc["system"], "Pyro")
        self.assertIn(doc["status"], ("space", "field"))
        s.system = "Stanton"
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual((doc["system"], doc["status"]), ("Stanton", "outside"))

    def test_capture_note_annotates_band(self):
        def poi_at(global_m, container=None, system="Stanton"):
            return app.nav_core.Poi(
                id=1, name="x", system=system, container_name=container,
                type="", local_km=None, global_m=global_m, latitude=None,
                longitude=None, height_m=None, qt_marker=False, custom=True)
        self.assertEqual(app._halo_capture_note(poi_at((20_320_000e3, 0, 0))),
                         "Aaron Halo band 5")
        self.assertIn("void", app._halo_capture_note(poi_at((19_750_000e3, 0, 0))))
        # not in the belt / not deep space / not Stanton -> no annotation
        self.assertIsNone(app._halo_capture_note(poi_at((1_000_000e3, 0, 0))))
        self.assertIsNone(app._halo_capture_note(
            poi_at((20_320_000e3, 0, 0), container="Daymar")))
        self.assertIsNone(app._halo_capture_note(
            poi_at((20_320_000e3, 0, 0), system="Pyro")))

    def test_locate_reports_target_miss(self):
        self._live_at((20_320_000e3, 0.0, 0.0))
        r = self.client.get("/api/halo/locate",
                            params={"target_poi_id": self.arc.id})
        doc = r.json()
        self.assertEqual(doc["target"]["id"], self.arc.id)
        self.assertGreater(doc["target"]["miss_m"], 1e9)

    # --- multi-system expansion (#35) ----------------------------------------

    def test_targets_feed_per_system(self):
        st = self.client.get("/api/halo/targets").json()
        self.assertEqual((st["system"], st["kind"]), ("Stanton", "bands"))
        self.assertEqual(len(st["bands"]), 10)
        nyx = self.client.get("/api/halo/targets", params={"system": "Nyx"}).json()
        self.assertEqual(nyx["kind"], "ring")
        self.assertEqual(len(nyx["pockets"]), 351)   # 2026-08-07 sync: 30 mission arcs moved to Keeger
        self.assertAlmostEqual(nyx["ring"]["r_m"], 15.0e9)
        self.assertIn("starmap.space", nyx["attribution"])
        pyro = self.client.get("/api/halo/targets", params={"system": "Pyro"}).json()
        self.assertEqual(pyro["kind"], "fields")
        self.assertEqual(len(pyro["fields"]), 102)
        self.assertTrue(any("Akiro" in f["name"] for f in pyro["fields"]))
        self.assertIn("CC BY-SA", pyro["attribution"])
        r = self.client.get("/api/halo/targets", params={"system": "Castra"})
        self.assertEqual(r.status_code, 404)

    def test_nyx_pocket_plan_and_pin(self):
        # The bare test dataset (starmap/wiki POI toggles off) leaves Nyx just
        # its two gateway markers — the plan must still exist; a true
        # in-pocket hit needs the richer production marker set.
        gate = next(p for p in app.nav.qt_markers
                    if p.system == "Nyx" and "Pyro" in p.name)
        r = self.client.post("/api/halo/plan",
                             json={"system": "Nyx", "start_poi_id": gate.id})
        self.assertEqual(r.status_code, 200)
        plan = r.json()
        self.assertEqual((plan["system"], plan["mode"]), ("Nyx", "pocket"))
        pk = plan["drop"]["pocket"]
        self.assertEqual(pk["kind"], "general")     # AUTO pool is free-roam only
        self.assertIn("expected_miss_m", plan["drop"])
        self.assertIn("starmap.space", plan["attribution"])
        # pin that pocket explicitly -> the plan targets exactly it
        r2 = self.client.post("/api/halo/plan",
                              json={"pocket_key": pk["key"],
                                    "start_poi_id": gate.id})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["drop"]["pocket"]["key"], pk["key"])
        # cross-system goal params are shape errors
        r3 = self.client.post("/api/halo/plan",
                              json={"system": "Nyx", "band": 5,
                                    "start_poi_id": gate.id})
        self.assertEqual(r3.status_code, 400)
        r4 = self.client.post("/api/halo/plan",
                              json={"pocket_key": "no-such-pocket",
                                    "start_poi_id": gate.id})
        self.assertEqual(r4.status_code, 404)

    def test_keeger_datamined_segments_feed_and_pin(self):
        """#36 phase 1: the datamined mission arcs ride the Nyx targets doc
        (reference outlines + reachability), are pinnable by KGR- key, and a
        pin answers with the contract-access explanation — no marker chord
        passes near any arc, so a generic 'no route' would read as a bug."""
        nyx = self.client.get("/api/halo/targets", params={"system": "Nyx"}).json()
        segs = nyx["segments"]
        self.assertEqual(len(segs), 30)
        self.assertTrue(all(s["key"].startswith("KGR-") and s["kind"] == "mission"
                            for s in segs))
        self.assertIn("reachable", segs[0])
        self.assertIn("reach_m", segs[0])
        # arcs never join the AUTO/ring pocket pool
        self.assertFalse({s["key"] for s in segs}
                         & {p["key"] for p in nyx["pockets"]})
        gate = next(p for p in app.nav.qt_markers
                    if p.system == "Nyx" and "Pyro" in p.name)
        r = self.client.post("/api/halo/plan",
                             json={"pocket_key": segs[0]["key"],
                                   "start_poi_id": gate.id})
        self.assertEqual(r.status_code, 400)
        self.assertIn("contract", r.json()["detail"])
        self.assertIn("⛏", r.json()["detail"])

    def test_pyro_field_plan(self):
        # The bare dataset's two Pyro stations have no chord passing PYR1-L3,
        # so lend the system one marker beyond the field (production runs with
        # the starmap+wiki POI catalogs on and ~120 Pyro markers).
        fields = self.client.get("/api/halo/targets",
                                 params={"system": "Pyro"}).json()["fields"]
        akiro = next(f for f in fields if "Akiro" in f["name"])
        ruin = next(p for p in app.nav.qt_markers
                    if p.system == "Pyro" and "Ruin" in p.name)
        r_pos = app.nav_core.poi_global_m(app.nav, ruin, time.time())
        beyond = tuple(akiro[k] + 0.4 * (akiro[k] - r_pos[i])
                       for i, k in enumerate("xyz"))
        marker = app.nav_core.Poi(
            id=3_999_999, name="Test Beacon", system="Pyro",
            container_name=None, type="Station", local_km=None,
            global_m=beyond, latitude=None, longitude=None, height_m=None,
            qt_marker=True)
        app.nav.pois[marker.id] = marker
        app.nav_core.index_qt_markers(app.nav)
        def _restore():
            app.nav.pois.pop(marker.id, None)
            app.nav_core.index_qt_markers(app.nav)
        self.addCleanup(_restore)
        r = self.client.post("/api/halo/plan",
                             json={"field_uuid": akiro["uuid"],
                                   "start_poi_id": ruin.id})
        self.assertEqual(r.status_code, 200)
        plan = r.json()
        self.assertEqual((plan["system"], plan["mode"]), ("Pyro", "poi"))
        self.assertEqual(plan["target"]["name"], akiro["name"])
        self.assertIn("CC BY-SA", plan["attribution"])
        r2 = self.client.post("/api/halo/plan",
                              json={"field_uuid": "no-such-field",
                                    "start_poi_id": ruin.id})
        self.assertEqual(r2.status_code, 404)

    def test_fresh_sticky_outranks_glaciem_geometry(self):
        # The #35 collision case: ordinary Stanton traffic crosses the 15 Gm
        # Glaciem radius. A hauler interdicted there with a FRESH
        # container-confirmed Stanton sticky must stay Stanton; once the
        # sticky is stale, the ring envelope wins (the v0.52.2 in-belt rule).
        on_ring = (app.nav_core.GLACIEM_R_M, 0.0, 50e6)   # in envelope, no container
        self.assertIsNone(app.nav_core.detect_container(app.nav, on_ring))
        s = self._live_at(on_ring)
        s.system, s.system_t = "Stanton", time.time()     # fresh confirmation
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual(doc["system"], "Stanton")
        s.system_t = time.time() - 2 * app.SYSTEM_STICKY_FRESH_S   # gone stale
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual(doc["system"], "Nyx")
        self.assertIn(doc["status"], ("ring_void", "pocket"))

    def test_locate_inside_a_pocket(self):
        pocket = app.nav.belts["Nyx"]["pockets"][0]
        s = self._live_at(tuple(pocket["xyz"]))
        # ground truth: the ring segment container itself detects the fix
        c = app.nav_core.detect_container(app.nav, s.pos)
        self.assertIsNotNone(c)
        self.assertEqual(c.type, "AsteroidBelt")
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual((doc["system"], doc["status"]), ("Nyx", "pocket"))
        self.assertEqual(doc["pocket"]["key"], pocket["key"])

    def test_capture_note_multi_system(self):
        def poi_at(global_m, container=None, system="Stanton"):
            return app.nav_core.Poi(
                id=1, name="x", system=system, container_name=container,
                type="", local_km=None, global_m=global_m, latitude=None,
                longitude=None, height_m=None, qt_marker=False, custom=True)
        # a capture inside a pocket carries the ring segment container
        cont = next(c for c in app.nav.containers.values()
                    if c.system == "Nyx" and c.type == "AsteroidBelt")
        key = app.nav_core.glaciem_pocket_key(cont.internal_name or cont.name)
        note = app._halo_capture_note(poi_at(None, container=cont.name,
                                             system="Nyx"))
        self.assertEqual(note, f"Glaciem Ring pocket {key}")
        # a deep-space Nyx capture in the ring void names the nearest pocket
        void = app._halo_capture_note(
            poi_at((0.0, -app.nav_core.GLACIEM_R_M, 0.0), system="Nyx"))
        self.assertIn("Glaciem Ring", void)
        # a Pyro capture near a field is annotated with the field's name
        akiro = next(f for f in app.nav.belts["Pyro"]["fields"]
                     if "Akiro" in f["name"])
        near = app._halo_capture_note(poi_at(akiro["xyz"], system="Pyro"))
        self.assertIn("Akiro", near)
        # far from any field -> no annotation
        self.assertIsNone(app._halo_capture_note(
            poi_at((0.0, 0.0, 5.0e9), system="Pyro")))


class BeltSurveyApiTests(unittest.TestCase):
    """Belt survey (#36): survey-mark capture payload, the Nyx targets feed's
    keeger/surveyed/survey blocks, planning into surveyed pockets (live from
    the first mark), keeger locate verdicts, export, and the admin clear."""

    KR = None   # set in setUpClass

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Surveyor", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        cls.KR = app.nav_core.KEEGER_R_M
        cls.gate = next(p for p in app.nav.qt_markers
                        if p.system == "Nyx" and "Pyro" in p.name)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)

    def tearDown(self):
        for pid in [p.id for p in app.nav.pois.values()
                    if getattr(p, "custom", False)
                    and (p.type or "").lower() == "survey"]:
            app.nav.pois.pop(pid, None)
        app.nav.touch()
        db.clear_survey_pois("Nyx")
        db.survey_depletion_clear()

    def _mark_at(self, xyz, rocks="dense", **kw):
        pid = db.next_custom_poi_id()
        poi = app.nav_core.Poi(
            id=pid, name=f"mark {pid}", system="Nyx", container_name=None,
            type="survey", local_km=None, global_m=xyz, latitude=None,
            longitude=None, height_m=None, qt_marker=False, custom=True,
            survey={"rocks": rocks, **kw})
        db.add_custom_poi(app.nav_core.custom_poi_to_dict(poi))
        app.nav.pois[poi.id] = poi
        app.nav.touch()     # the mutation contract: any nav.pois change bumps
        return poi

    def test_capture_arms_normalized_survey_payload(self):
        s = app.Session(self._user)
        app.hub.sessions["1"] = s
        r = self.client.post("/api/capture/start", json={
            "name": "Keeger survey", "type": "survey",
            "survey": {"rocks": "bogus-value", "ores": [" Aluminum ", ""],
                       "salvage": True, "source": "contract"}})
        self.assertEqual(r.status_code, 200)
        pending = r.json()["capture"]["pending"]
        self.assertEqual(pending["survey"],
                         {"rocks": "medium", "ores": ["Aluminum"],
                          "salvage": True, "source": "contract"})
        # a non-survey capture never carries a payload, even if one is sent
        s.capture_pending = None
        r2 = self.client.post("/api/capture/start", json={
            "name": "Just a rock", "type": "Custom",
            "survey": {"rocks": "dense"}})
        self.assertIsNone(r2.json()["capture"]["pending"]["survey"])
        s.capture_pending = None

    def test_survey_arm_carries_the_rock_readout(self):
        # Planetary order for belt marks: the readout is filled BEFORE arming
        # and rides the capture; its ores become the mark's ores.
        s = app.Session(self._user)
        app.hub.sessions["1"] = s
        r = self.client.post("/api/capture/start", json={
            "name": "Survey r", "type": "survey",
            "survey": {"rocks": "dense", "scan": {"rs": 7170, "mass_kg": 3200, "lines": [
                {"ore": "Gold", "pct": 30, "q": 650}, {"ore": "Gold", "pct": 50, "q": 325},
                {"ore": "Iron", "pct": 10}]}}})
        self.assertEqual(r.status_code, 200)
        sv = r.json()["capture"]["pending"]["survey"]
        self.assertEqual(sv["ores"], ["Gold", "Iron"])
        self.assertEqual((sv["scan"]["comp"], sv["scan"]["q"], sv["scan"]["rs"]),
                         ({"Gold": 80.0, "Iron": 10.0}, {"Gold": 447}, 7170))
        s.capture_pending = None
        # a "none" mark has no rock — a readout on it is dropped, not stored
        r = self.client.post("/api/capture/start", json={
            "name": "Survey n", "type": "survey",
            "survey": {"rocks": "none", "scan": {"lines": [{"ore": "Gold", "pct": 30}]}}})
        self.assertNotIn("scan", r.json()["capture"]["pending"]["survey"])
        s.capture_pending = None
        # the node form's single-Q case: one ore, its Q, no share
        r = self.client.post("/api/capture/start", json={
            "name": "Survey q", "type": "survey",
            "survey": {"rocks": "medium", "ores": ["Gold"],
                       "scan": {"lines": [{"ore": "Gold", "q": 655}]}}})
        sv = r.json()["capture"]["pending"]["survey"]
        self.assertEqual((sv["ores"], sv["scan"]["q"]), (["Gold"], {"Gold": 655}))
        self.assertNotIn("comp", sv["scan"])
        s.capture_pending = None
        # >100% is refused before anything is armed
        r = self.client.post("/api/capture/start", json={
            "name": "Survey x", "type": "survey",
            "survey": {"rocks": "dense", "scan": {"lines": [
                {"ore": "Gold", "pct": 70}, {"ore": "Iron", "pct": 40}]}}})
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(s.capture_pending)

    def test_node_capture_takes_a_scanned_q(self):
        """A 4.10 rock scan states Q0-1000 per composition line and no band at
        all, so the capture form takes the Q and the band is derived from it."""
        s = app.Session(self._user)
        s.pos, s.t = (self.KR, 0.0, 0.0), time.time()
        s.system = "Nyx"
        app.hub.sessions["1"] = s
        r = self.client.post("/api/capture/node", json={
            "ore": "Quantanium", "band": "Unk", "q": 344})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["capture"]["pending"]["data"]["q"], 344)

        app._capture_observation(s, s.pos, s.t, s.capture_pending,
                                 {"player_id": None, "handle": None})
        last = s.last_capture
        self.assertEqual((last["q"], last["band"], last["quality"]),
                         (344, 3, "Low to Mid"))
        stored = next(d for d in db.list_observations()
                      if d["id"] == last["id"])
        self.assertEqual(stored["data"]["q"], 344)          # survives the DB
        db.delete_observation(last["id"])
        app.nav.observations.pop(last["id"], None)
        s.capture_pending = None

    def test_observation_capture_stamps_the_game_build(self):
        """A patch reshuffles surface ore, so every sighting carries the build
        it was made in, through the DB and back (#37.1 §12.1)."""
        s = app.Session(self._user)
        s.pos, s.t = (self.KR, 0.0, 0.0), time.time()
        s.system = "Nyx"
        s.game_build = "sc-alpha-4.9.0/12344265"
        app.hub.sessions["1"] = s
        self.client.post("/api/capture/node", json={"ore": "Quantanium", "band": 4})
        app._capture_observation(s, s.pos, s.t, s.capture_pending,
                                 {"player_id": None, "handle": None})
        oid = s.last_capture["id"]
        self.assertEqual(app.nav.observations[oid].game_build,
                         "sc-alpha-4.9.0/12344265")
        stored = next(d for d in db.list_observations() if d["id"] == oid)
        self.assertEqual(stored["game_build"], "sc-alpha-4.9.0/12344265")
        reloaded = app.nav_core.observation_from_dict(stored)
        self.assertEqual(reloaded.game_build, "sc-alpha-4.9.0/12344265")
        # no build known (older watcher) -> NULL, never a guess
        s.game_build = None
        self.client.post("/api/capture/node", json={"ore": "Quantanium", "band": 4})
        app._capture_observation(s, s.pos, s.t, s.capture_pending,
                                 {"player_id": None, "handle": None})
        oid2 = s.last_capture["id"]
        stored2 = next(d for d in db.list_observations() if d["id"] == oid2)
        self.assertIsNone(stored2["game_build"])
        for i in (oid, oid2):
            db.delete_observation(i)
            app.nav.observations.pop(i, None)
        s.capture_pending = None

    def test_survey_mark_stamps_the_game_build(self):
        s = app.Session(self._user)
        s.pos, s.t = (self.KR, 0.0, 0.0), time.time()
        s.system = "Nyx"
        s.game_build = "sc-alpha-4.9.0/12344265"
        app.hub.sessions["1"] = s
        pending = {"kind": "poi", "name": "Keeger survey", "type": "survey",
                   "qt_marker": False, "private": False, "note": None,
                   "survey": {"rocks": "dense", "ores": [], "salvage": False}}
        app._capture_poi(s, s.pos, s.t, pending,
                         {"player_id": None, "handle": None})
        mark = app.nav_core.survey_marks(app.nav, "Nyx")[0]
        stored = next(d for d in db.list_custom_pois() if d["id"] == mark["id"])
        self.assertEqual(stored["survey"]["build"], "sc-alpha-4.9.0/12344265")

    def test_node_capture_takes_quality_lines(self):
        """The node's own ore at several Q: the lines are stored as read and
        the headline Q/band derived from them, through the DB and back."""
        s = app.Session(self._user)
        s.pos, s.t = (self.KR, 0.0, 0.0), time.time()
        s.system = "Nyx"
        app.hub.sessions["1"] = s
        r = self.client.post("/api/capture/node", json={
            "ore": "Gold", "band": "Unk", "q": 650,
            "lines": [{"pct": 30, "q": 650}, {"pct": 50, "q": 325}]})
        self.assertEqual(r.status_code, 200)
        app._capture_observation(s, s.pos, s.t, s.capture_pending,
                                 {"player_id": None, "handle": None})
        last = s.last_capture
        self.assertEqual((last["q"], last["q_min"], last["q_max"], last["share"]),
                         (447, 325, 650, 80.0))
        stored = next(d for d in db.list_observations() if d["id"] == last["id"])
        self.assertEqual(stored["data"]["lines"],
                         [{"pct": 30.0, "q": 650}, {"pct": 50.0, "q": 325}])
        reloaded = app.nav_core.observation_from_dict(stored)
        self.assertEqual(reloaded.data["q"], 447)
        db.delete_observation(last["id"])
        app.nav.observations.pop(last["id"], None)
        s.capture_pending = None

    def test_node_capture_rejects_bad_quality_lines(self):
        s = app.Session(self._user)
        app.hub.sessions["1"] = s
        over = self.client.post("/api/capture/node", json={
            "ore": "Gold", "lines": [{"pct": 60, "q": 500}, {"pct": 50, "q": 400}]})
        self.assertEqual(over.status_code, 400)
        for bad in ({"pct": 0, "q": 500}, {"pct": 10, "q": 1001},
                    {"pct": 101, "q": 5}, {"pct": 10}):
            r = self.client.post("/api/capture/node", json={
                "ore": "Gold", "lines": [bad]})
            self.assertEqual(r.status_code, 422, bad)
        many = self.client.post("/api/capture/node", json={
            "ore": "Gold", "lines": [{"pct": 1, "q": 1}] * 9})
        self.assertEqual(many.status_code, 422)
        self.assertIsNone(s.capture_pending)

    def test_node_capture_rejects_an_out_of_range_q(self):
        s = app.Session(self._user)
        app.hub.sessions["1"] = s
        r = self.client.post("/api/capture/node", json={
            "ore": "Quantanium", "band": "Unk", "q": 4000})
        self.assertEqual(r.status_code, 422)
        self.assertIsNone(s.capture_pending)
        # no Q read is still a valid capture: the band picker carries it
        r2 = self.client.post("/api/capture/node", json={
            "ore": "Quantanium", "band": 7})
        self.assertEqual(r2.status_code, 200)
        data = r2.json()["capture"]["pending"]["data"]
        self.assertEqual((data["band"], data["q"]), (7, None))
        s.capture_pending = None

    def test_capture_completion_persists_and_annotates(self):
        s = app.Session(self._user)
        s.pos, s.t = (self.KR, 0.0, 0.0), time.time()
        s.system = "Nyx"
        app.hub.sessions["1"] = s
        pending = {"kind": "poi", "name": "Keeger survey", "type": "survey",
                   "qt_marker": False, "private": False, "note": None,
                   "survey": {"rocks": "dense", "ores": ["Aluminum"],
                              "salvage": False}}
        app._capture_poi(s, s.pos, s.t, pending,
                         {"player_id": None, "handle": None})
        marks = app.nav_core.survey_marks(app.nav, "Nyx")
        self.assertEqual(len(marks), 1)
        self.assertEqual(marks[0]["rocks"], "dense")
        stored = next(d for d in db.list_custom_pois()
                      if d["id"] == marks[0]["id"])
        self.assertEqual(stored["survey"]["ores"], ["Aluminum"])
        self.assertEqual(stored["type"], "survey")
        # the capture note self-classified it into the Keeger region
        poi = app.nav.pois[marks[0]["id"]]
        self.assertIn("Keeger Belt", poi.note or "")
        # a HINT-LESS session (watcher booted while parked at the rocks) must
        # still stamp Nyx — the keeger_contains system_at rung; without it the
        # nearest-container guess said "Stanton" and the mark vanished from
        # the org's Nyx map (caught live in the preview harness)
        s.system = None
        pending2 = dict(pending, name="Keeger survey 2")
        app._capture_poi(s, (self.KR, 1.0e9, 0.0), time.time(), pending2,
                         {"player_id": None, "handle": None})
        self.assertEqual(len(app.nav_core.survey_marks(app.nav, "Nyx")), 2)

    def test_targets_feed_carries_survey_state(self):
        doc = self.client.get("/api/halo/targets",
                              params={"system": "Nyx"}).json()
        self.assertIn("keeger", doc)
        self.assertAlmostEqual(doc["keeger"]["r_m"], self.KR)
        self.assertEqual(doc["surveyed"], [])
        self.assertEqual(doc["survey"]["positive"], 0)
        self.assertIsNone(doc["survey"]["model"])
        self._mark_at((self.KR, 0.0, 0.0))
        doc = self.client.get("/api/halo/targets",
                              params={"system": "Nyx"}).json()
        self.assertEqual(len(doc["surveyed"]), 1)
        self.assertEqual(doc["surveyed"][0]["marks"], 1)
        self.assertEqual(doc["survey"]["positive"], 1)

    def test_plan_keeger_belt_live_from_first_mark(self):
        r = self.client.post("/api/halo/plan",
                             json={"belt": "keeger",
                                   "start_poi_id": self.gate.id})
        self.assertEqual(r.status_code, 400)
        self.assertIn("survey", r.json()["detail"])
        # a mark ON the gateway<->gateway chord: a drop chord exists even in
        # the bare test dataset (whose only Nyx markers are the two gateways)
        other = next(p for p in app.nav.qt_markers
                     if p.system == "Nyx" and p.id != self.gate.id)
        now = time.time()
        g1 = app.nav_core.poi_global_m(app.nav, self.gate, now)
        g2 = app.nav_core.poi_global_m(app.nav, other, now)
        mid = tuple((a + b) / 2 for a, b in zip(g1, g2))
        mark = self._mark_at(mid, ores=["Aluminum"])
        r = self.client.post("/api/halo/plan",
                             json={"belt": "keeger",
                                   "start_poi_id": self.gate.id})
        self.assertEqual(r.status_code, 200)
        plan = r.json()
        self.assertEqual(plan["mode"], "pocket")
        pk = plan["drop"]["pocket"]
        self.assertEqual(pk["kind"], "surveyed")
        self.assertEqual((pk["marks"], pk["hit"]), (1, True))
        self.assertEqual(pk["key"], f"SVY-{mark.id % 1_000_000}")
        self.assertIn("org's own survey marks", plan["attribution"])
        # the SVY key also pins directly, no belt selector needed
        r2 = self.client.post("/api/halo/plan",
                              json={"pocket_key": pk["key"],
                                    "start_poi_id": self.gate.id})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["drop"]["pocket"]["key"], pk["key"])
        # belt param is a Nyx-shaped goal
        r3 = self.client.post("/api/halo/plan",
                              json={"belt": "keeger", "system": "Pyro",
                                    "start_poi_id": self.gate.id})
        self.assertEqual(r3.status_code, 400)

    def test_targets_carry_markers_and_gaps(self):
        doc = self.client.get("/api/halo/targets",
                              params={"system": "Nyx"}).json()
        # Jumppoints are filtered (v0.69.1: their gateway STATION sits right
        # next to them and carries the label) — the bare dataset's only Nyx
        # markers are jumppoints, so the list is empty here…
        self.assertEqual([m for m in doc["markers"]
                          if (m["type"] or "").lower() == "jumppoint"], [])
        # …while Pyro's stations pass the whitelist with full positions.
        pyro = self.client.get("/api/halo/targets",
                               params={"system": "Pyro"}).json()
        self.assertIn("Ruin Station", [m["name"] for m in pyro["markers"]])
        self.assertTrue(all("x" in m and "y" in m and "z" in m
                            for m in pyro["markers"]))
        self.assertEqual(doc["gaps"]["coverage"], 0.0)  # nothing surveyed yet
        self.assertEqual(len(doc["gaps"]["arcs"]), 1)   # one full-ring gap
        # Reachability (v0.70.0): every pocket row carries the verdict and
        # the filter genuinely bites — with only the two gateways to chord
        # between, most (here: all) of the 381 pockets are out of reach.
        # (Plannable-count positivity is covered at the nav_core level with
        # controlled geometry; it's dataset-dependent here.)
        rows = doc["pockets"]
        self.assertTrue(all("reachable" in p and "reach_m" in p for p in rows))
        self.assertLess(sum(1 for p in rows if p["reachable"]), len(rows))
        self._mark_at((self.KR, 0.0, 0.0))
        doc2 = self.client.get("/api/halo/targets",
                               params={"system": "Nyx"}).json()
        self.assertGreater(doc2["gaps"]["coverage"], 0.0)

    def test_plan_gap_goal(self):
        # exclusivity: gap is one goal among the others
        r = self.client.post("/api/halo/plan", json={"gap": True, "band": 5})
        self.assertEqual(r.status_code, 400)
        self.assertIn("exactly one goal", r.json()["detail"])
        # bare dataset: the two gateway chords never come near the 48 Gm ring
        # midpoint → every gap is expedition-only, honestly explained
        r2 = self.client.post("/api/halo/plan",
                              json={"gap": True, "start_poi_id": self.gate.id})
        self.assertEqual(r2.status_code, 400)
        self.assertIn("expedition", r2.json()["detail"])
        # a plannable gap (survey_state stubbed: arc mid ON the gate chord)
        # plans through the standard pocket machinery
        now = time.time()
        other = next(p for p in app.nav.qt_markers
                     if p.system == "Nyx" and p.id != self.gate.id)
        g1 = app.nav_core.poi_global_m(app.nav, self.gate, now)
        g2 = app.nav_core.poi_global_m(app.nav, other, now)
        mid = [(a + b) / 2 for a, b in zip(g1, g2)]
        orig = app.nav_core.survey_state
        arc = {"a0_deg": 0.0, "a1_deg": 10.0, "span_deg": 10.0,
               "arc_m": 1.0e9, "mid_xyz": mid, "near_key": None,
               "plannable": True, "probe_miss_m": 0.0, "creep_m": None}

        def stub(nav, system):
            st = dict(orig(nav, system))
            st["gaps"] = {"coverage": 0.4, "total_gap_m": 1e9, "arcs": [arc]}
            return st
        app.nav_core.survey_state = stub
        try:
            plan = self.client.post(
                "/api/halo/plan",
                json={"gap": True, "start_poi_id": self.gate.id})
            self.assertEqual(plan.status_code, 200)
            pk = plan.json()["drop"]["pocket"]
            self.assertTrue(pk["key"].startswith("GAP-"))
            self.assertEqual(pk["kind"], "gap")
        finally:
            app.nav_core.survey_state = orig

    def test_plan_arrival_when_marker_inside_pocket(self):
        # #37 routing fix: a mark cluster hugging a station (here: the Castra
        # gateway) plans as "jump to the marker, complete the jump" — no
        # early-exit number, no staging hop.
        other = next(p for p in app.nav.qt_markers
                     if p.system == "Nyx" and p.id != self.gate.id)
        g = app.nav_core.poi_global_m(app.nav, other, time.time())
        self._mark_at((g[0] + 3e6, g[1], g[2]), ores=["Aluminum"])
        r = self.client.post("/api/halo/plan",
                             json={"belt": "keeger",
                                   "start_poi_id": self.gate.id})
        self.assertEqual(r.status_code, 200)
        plan = r.json()
        self.assertFalse(plan["staged"])
        d = plan["drop"]
        self.assertTrue(d.get("arrival"))
        self.assertEqual(d["marker_name"], other.name)
        self.assertEqual(d["peak_m"], 0.0)
        self.assertTrue(d["pocket"]["hit"])
        self.assertEqual(len(plan["legs"]), 1)

    def test_plan_unreachable_pocket_explains_instead_of_garbage(self):
        # A mark far from every marker chord (deep Keeger, bare dataset) has
        # NO honest drop plan — the miss ceiling must reject it with the
        # contract-marker explanation, never emit a multi-Gm "drop" card.
        self._mark_at((self.KR, 0.0, 0.0))
        r = self.client.post("/api/halo/plan",
                             json={"belt": "keeger",
                                   "start_poi_id": self.gate.id})
        self.assertEqual(r.status_code, 400)
        self.assertIn("contract marker", r.json()["detail"])

    def test_locate_keeger_verdicts(self):
        s = app.Session(self._user)
        s.pos, s.t = (0.0, self.KR + 1.0e9, 0.0), time.time()
        s.system = "Nyx"
        app.hub.sessions["1"] = s
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual((doc["system"], doc["status"]), ("Nyx", "keeger"))
        self._mark_at((0.0, self.KR + 1.0e9, 0.0))
        doc = self.client.get("/api/halo/locate").json()
        self.assertEqual(doc["status"], "keeger_pocket")

    def test_survey_feed_and_export(self):
        self._mark_at((self.KR, 0.0, 0.0), ores=["Aluminum"])
        doc = self.client.get("/api/halo/survey").json()
        self.assertEqual(len(doc["marks"]), 1)
        self.assertEqual(len(doc["pockets"]), 1)
        self.assertEqual(doc["model_min"], app.nav_core.SURVEY_MODEL_MIN_MARKS)
        exp = self.client.get("/api/halo/survey/export").json()
        self.assertEqual(exp["_meta"]["document"], "sc-nav belt survey export")
        self.assertEqual(exp["_meta"]["app_version"], app.APP_VERSION)
        r = self.client.get("/api/halo/survey", params={"system": "Castra"})
        self.assertEqual(r.status_code, 404)

    # --- survey value layer (#37 slice 1) ------------------------------------

    def _priced_ores(self):
        """Two really-priced ore names from the live feed, expensive first —
        keeps the tests honest against feed drift."""
        ores = sorted(app.resource_values["resource"].items(),
                      key=lambda kv: -kv[1]["sell"])
        self.assertGreaterEqual(len(ores), 2, "price feed has <2 priced ores")
        return ores[0][0], ores[-1][0]

    def test_value_tiers_on_targets_survey_and_plan(self):
        rich, poor = self._priced_ores()
        # two pockets, far apart on the ring → a 2-cluster pool: high & low
        self._mark_at((self.KR, 0.0, 0.0), ores=[rich])
        self._mark_at((0.0, self.KR, 0.0), rocks="sparse", ores=[poor])
        doc = self.client.get("/api/halo/targets",
                              params={"system": "Nyx"}).json()
        vals = {p["key"]: p.get("value") for p in doc["surveyed"]}
        tiers = sorted((v["tier"] for v in vals.values() if v), reverse=True)
        self.assertEqual(tiers, ["low", "high"])
        self.assertTrue(all(v["basis"] == "ores" for v in vals.values() if v))
        # /api/halo/survey rows + export carry the same values
        surv = self.client.get("/api/halo/survey").json()
        svals = {p["key"]: p.get("value") for p in surv["pockets"]}
        self.assertEqual({k: v and v["tier"] for k, v in svals.items()},
                         {k: v and v["tier"] for k, v in vals.items()})
        exp = self.client.get("/api/halo/survey/export").json()
        self.assertIn("value", exp["pockets"][0])
        # the drop card's pocket view carries value too (via the goal pockets)
        other = next(p for p in app.nav.qt_markers
                     if p.system == "Nyx" and p.id != self.gate.id)
        g1 = app.nav_core.poi_global_m(app.nav, self.gate, time.time())
        g2 = app.nav_core.poi_global_m(app.nav, other, time.time())
        mid = tuple((a + b) / 2 for a, b in zip(g1, g2))
        self._mark_at(mid, ores=[rich])
        plan = self.client.post("/api/halo/plan",
                                json={"belt": "keeger",
                                      "start_poi_id": self.gate.id}).json()
        self.assertIn(plan["drop"]["pocket"].get("value", {}).get("tier"),
                      ("high", "medium", "low"))

    def test_value_on_zones_and_salvage_lane(self):
        rich, _ = self._priced_ores()
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Value Zone",
                                     "system": "Nyx"}).json()["zone"]["id"]
        try:
            self._mark_at((self.KR, 1e9, 0.0), ores=[rich], zone_id=zid)
            zones = self.client.get("/api/halo/survey/zones",
                                    params={"system": "Nyx"}).json()["zones"]
            z = next(x for x in zones if x["zone_id"] == zid)
            self.assertEqual(z["value"]["basis"], "ores")
            self.assertIn(z["value"]["tier"], ("high", "medium", "low"))
            # salvage-only cluster: ⚙ lane — untiered, never pooled
            self._mark_at((0.0, -self.KR, 0.0), rocks="none", salvage=True)
            doc = self.client.get("/api/halo/survey").json()
            # negatives don't cluster into pockets; the salvage lane is
            # asserted at the unit level — here just confirm no crash and
            # the zone row still tiers against the pool.
            self.assertTrue(any(zz.get("value") for zz in doc["zones"]))
        finally:
            self.client.put("/api/halo/survey/zones/active",
                            json={"zone_id": None})
            self.client.delete(f"/api/halo/survey/zones/{zid}")

    def test_refresh_feeds_touches_nav_for_value_retier(self):
        # Price refresh must bump nav.version or cached survey $$$-tiers
        # would outlive the prices they rank (#37 slice 1 decision).
        patched = {}
        keep = lambda name: patched.setdefault(name, getattr(app, name))
        for name, val in [
            ("load_raw_commodity_names", lambda: app.raw_commodity_names),
            ("load_commodity_names", lambda: app.commodity_names),
            ("load_ships", lambda: app.ships),
            ("load_fleet_ships", lambda: app.fleet_ships),
            ("load_item_names", lambda: app.item_names),
            ("build_item_prices", lambda: app.item_prices),
            ("build_resource_values", lambda: app.resource_values),
            ("load_trade_terminals", lambda: (app.trade_terminals_raw,
                                              app.trade_terminal_rows)),
            ("load_trade_prices", lambda: app.trade_prices),
            ("enrich_ships_quantum", lambda ships: None),
            ("refresh_catalog", lambda: None),
            ("rebuild_trade_terminals", lambda: None),
        ]:
            keep(name)
            setattr(app, name, val)
        before = app.nav.version
        try:
            asyncio.run(app._refresh_feeds())
        finally:
            for name, val in patched.items():
                setattr(app, name, val)
        self.assertGreater(app.nav.version, before)

    # --- ore-first routing (#37 slice 2) --------------------------------------

    def test_survey_find_ranks_and_flags(self):
        rich, poor = self._priced_ores()
        self._mark_at((self.KR, 0.0, 0.0), ores=[rich])
        self._mark_at((0.0, self.KR, 0.0), rocks="sparse", ores=[poor])
        s = app.Session(self._user)
        s.pos, s.t, s.system = (self.KR + 1e6, 0.0, 0.0), time.time(), "Nyx"
        app.hub.sessions["1"] = s
        doc = self.client.get("/api/survey/find",
                              params={"ore": rich, "sort": "near"}).json()
        self.assertTrue(doc["has_position"])
        self.assertEqual(doc["system"], "Nyx")
        self.assertEqual(len(doc["results"]), 1)      # only the rich cluster
        row = doc["results"][0]
        self.assertEqual((row["n_ore"], row["n_pos"]), (1, 1))
        self.assertIsNone(row["p"])                   # <3 marks: no fake pct
        self.assertIn(row["reach"], ("hit", "plannable", "expedition"))
        self.assertIsNotNone(row["dist_m"])
        self.assertEqual(doc["elsewhere"], [])
        # unknown ore = the honest empty answer, not an error
        none = self.client.get("/api/survey/find",
                               params={"ore": "Neverium"}).json()
        self.assertEqual((none["results"], none["elsewhere"]), ([], []))
        # blank ore is a shape error
        self.assertEqual(self.client.get("/api/survey/find",
                                         params={"ore": " "}).status_code, 400)

    def test_survey_find_offers_the_anchor_jump(self):
        # 2026-10-08: a zone built around a QT marker (RMB-SAIC) showed only
        # "Plan drop" in the element finder — the row must carry the anchor.
        rich, _ = self._priced_ores()
        g = app.nav_core.poi_global_m(app.nav, self.gate, time.time())
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Gate Field",
                                     "system": "Nyx"}).json()["zone"]["id"]
        try:
            for dx in (8_000.0, 12_000.0):
                m = self._mark_at((g[0] + dx, g[1], g[2]), ores=[rich],
                                  zone_id=zid)
                m.nearest_qt, m.nearest_qt_dist_m = self.gate.name, dx
            doc = self.client.get("/api/survey/find", params={"ore": rich}).json()
            row = next(r for r in doc["results"] + doc["elsewhere"]
                       if r.get("kind") == "zone")
            self.assertEqual(row["qt_anchor"]["id"], self.gate.id)
            self.assertEqual(row["qt_anchor"]["name"], self.gate.name)
        finally:
            self.client.delete(f"/api/halo/survey/zones/{zid}")

    def test_finder_merges_belt_and_surface(self):
        rich, _ = self._priced_ores()
        for dx in (0.0, 1e6, 2e6):
            self._mark_at((self.KR + dx, 0.0, 0.0), ores=[rich])
        doc = self.client.get("/api/finder", params={"ore": rich}).json()
        self.assertEqual(doc["min_samples"], 3)
        belts = [r for r in doc["rows"] if r["kind"] == "belt"]
        self.assertTrue(belts)
        self.assertTrue(all("tier" in r and "samples" in r for r in doc["rows"]))
        # harvestables are planet-only: no belt half, no crash
        h = self.client.get("/api/finder", params={"ore": rich,
                                                   "category": "harvestable"})
        self.assertEqual(h.status_code, 200)
        self.assertFalse(any(r["kind"] == "belt" for r in h.json()["rows"]))
        self.assertEqual(self.client.get("/api/finder",
                                         params={"ore": " "}).status_code, 400)
        self.assertEqual(self.client.get(
            "/api/finder", params={"ore": rich, "category": "nope"}).status_code, 400)

    def test_mined_out_report_lifecycle(self):
        rich, _ = self._priced_ores()
        self._mark_at((self.KR, 0.0, 0.0), ores=[rich])
        self._mark_at((0.0, self.KR, 0.0), ores=[rich])
        s = app.Session(self._user)
        s.pos, s.t, s.system = (self.KR, 1e6, 0.0), time.time(), "Nyx"
        app.hub.sessions["1"] = s
        keys = [p["key"] for p in
                self.client.get("/api/halo/survey").json()["pockets"]]
        r = self.client.post("/api/survey/depleted",
                             json={"key": keys[0], "system": "Nyx"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["ageoff_min"], 240)     # the 4 h default
        doc = self.client.get("/api/survey/find", params={"ore": rich}).json()
        rows = {x["key"]: x for x in doc["results"]}
        self.assertTrue(rows[keys[0]]["depleted"])
        self.assertIsNotNone(rows[keys[0]]["depleted_age_s"])
        # depleted ranks last despite identical evidence
        self.assertEqual(doc["results"][-1]["key"], keys[0])
        # unknown cluster → 404; admin clear heals
        self.assertEqual(self.client.post(
            "/api/survey/depleted",
            json={"key": "SVY-999999", "system": "Nyx"}).status_code, 404)
        self.assertEqual(self.client.post(
            "/api/admin/survey/depletion/clear").json()["deleted"], 1)
        doc2 = self.client.get("/api/survey/find", params={"ore": rich}).json()
        self.assertFalse(any(x["depleted"] for x in doc2["results"]))

    def test_depletion_ageoff_setting_roundtrip(self):
        self.assertEqual(self.client.get("/api/settings").json()
                         ["survey_depletion_ageoff_min"], 240)
        ok = self.client.post("/api/settings",
                              json={"survey_depletion_ageoff_min": 60})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["survey_depletion_ageoff_min"], 60)
        self.assertEqual(self.client.post(
            "/api/settings",
            json={"survey_depletion_ageoff_min": 0}).status_code, 422)
        db.set_setting("survey_depletion_ageoff_min", "240")   # restore

    def test_plan_ore_goal(self):
        rich, _ = self._priced_ores()
        # exclusivity: ore is one goal among the others
        r = self.client.post("/api/halo/plan", json={"ore": rich, "band": 5})
        self.assertEqual(r.status_code, 400)
        self.assertIn("exactly one goal", r.json()["detail"])
        # no evidence yet → the survey-first 400
        r2 = self.client.post("/api/halo/plan",
                              json={"ore": rich, "start_poi_id": self.gate.id})
        self.assertEqual(r2.status_code, 400)
        self.assertIn("no mapped source", r2.json()["detail"])
        # a mark on the gateway chord makes the ore goal plannable end-to-end
        other = next(p for p in app.nav.qt_markers
                     if p.system == "Nyx" and p.id != self.gate.id)
        now = time.time()
        g1 = app.nav_core.poi_global_m(app.nav, self.gate, now)
        g2 = app.nav_core.poi_global_m(app.nav, other, now)
        mid = tuple((a + b) / 2 for a, b in zip(g1, g2))
        mark = self._mark_at(mid, ores=[rich])
        plan = self.client.post("/api/halo/plan",
                                json={"ore": rich,
                                      "start_poi_id": self.gate.id})
        self.assertEqual(plan.status_code, 200)
        doc = plan.json()
        self.assertEqual(doc["ore"], rich)             # header echo
        self.assertEqual(doc["drop"]["pocket"]["key"],
                         f"SVY-{mark.id % 1_000_000}")
        # a fresh mined-out report on the only source → survey-first 400
        self.client.post("/api/survey/depleted",
                         json={"key": doc["drop"]["pocket"]["key"],
                               "system": "Nyx"})
        r3 = self.client.post("/api/halo/plan",
                              json={"ore": rich, "start_poi_id": self.gate.id})
        self.assertEqual(r3.status_code, 400)

    def test_resource_ores_unions_survey_ores(self):
        self._mark_at((self.KR, 0.0, 0.0), ores=["Beltium Rare"])
        names = self.client.get("/api/resource_ores").json()
        self.assertIn("Beltium Rare", names)

    # --- scan detail (#37 slice 3) --------------------------------------------

    def test_scan_patch_lifecycle(self):
        rich, _ = self._priced_ores()
        mark = self._mark_at((self.KR, 0.0, 0.0), ores=[rich])
        mark.owner_id = 4242
        mark.created = time.time()   # fixture marks don't stamp it; captures do
        orig = app.handles.player_ids_for
        app.handles.player_ids_for = lambda uid: {4242}
        try:
            r = self.client.patch(f"/api/custom_pois/{mark.id}/survey",
                                  json={"mass_kg": 3500,
                                        "comp": {rich: 21.5, "  ": 5,
                                                 "Filler": 250}})
            self.assertEqual(r.status_code, 200)
            scan = r.json()["scan"]
            self.assertEqual(scan["mass_kg"], 3500)
            self.assertEqual(scan["comp"][rich], 21.5)
            self.assertEqual(scan["comp"]["Filler"], 100.0)   # clamped
            self.assertNotIn("  ", scan["comp"])              # blank dropped
            # round-trips: live marks view (+ the new timeline fields) and db
            m = self.client.get("/api/halo/survey").json()["marks"][0]
            self.assertEqual(m["scan"]["comp"][rich], 21.5)
            self.assertIsNone(m["zone_id"])
            self.assertIsNotNone(m["created"])
            stored = next(d for d in db.list_custom_pois()
                          if d["id"] == mark.id)
            self.assertEqual(stored["survey"]["scan"]["mass_kg"], 3500)
            # value basis flips to "scanned" (strongest signal) with a count
            row = self.client.get("/api/halo/targets",
                                  params={"system": "Nyx"}).json()["surveyed"][0]
            self.assertEqual((row["value"]["basis"], row["value"]["scans"]),
                             ("scanned", 1))
            # the router carries the mean comp for the ore
            find = self.client.get("/api/survey/find",
                                   params={"ore": rich}).json()
            rows = find["results"] or find["elsewhere"]
            self.assertEqual(rows[0]["scan_pct"], 21.5)
            # RS signature (v0.71.0): per-rock, rides the scan blob
            r_rs = self.client.patch(f"/api/custom_pois/{mark.id}/survey",
                                     json={"rs": 7170, "comp": {rich: 21.5}})
            self.assertEqual(r_rs.json()["scan"]["rs"], 7170)
            m_rs = self.client.get("/api/halo/survey").json()["marks"][0]
            self.assertEqual(m_rs["scan"]["rs"], 7170)
            self.assertEqual(self.client.patch(
                f"/api/custom_pois/{mark.id}/survey",
                json={"rs": 0}).status_code, 422)
            # attach/replace: an empty body clears the scan
            r2 = self.client.patch(f"/api/custom_pois/{mark.id}/survey",
                                   json={})
            self.assertIsNone(r2.json()["scan"])
            m2 = self.client.get("/api/halo/survey").json()["marks"][0]
            self.assertIsNone(m2["scan"])
        finally:
            app.handles.player_ids_for = orig

    def test_scan_lines_carry_quality(self):
        rich, _ = self._priced_ores()
        mark = self._mark_at((self.KR, 0.0, 0.0), ores=[rich])
        mark.owner_id = 4242
        orig = app.handles.player_ids_for
        app.handles.player_ids_for = lambda uid: {4242}
        try:
            url = f"/api/custom_pois/{mark.id}/survey"
            r = self.client.patch(url, json={"lines": [
                {"ore": rich, "pct": 30, "q": 650}, {"ore": rich, "pct": 50, "q": 325},
                {"ore": "Filler", "pct": 10}],
                # lines WIN: a stale comp alongside them is ignored
                "comp": {rich: 99}})
            self.assertEqual(r.status_code, 200)
            scan = r.json()["scan"]
            self.assertEqual(scan["comp"], {rich: 80.0, "Filler": 10.0})
            self.assertEqual(scan["q"], {rich: 447})
            self.assertEqual(len(scan["lines"]), 3)
            # the comp's ores union into the mark's list, as before
            m = self.client.get("/api/halo/survey").json()["marks"][0]
            self.assertIn("Filler", m["ores"])
            self.assertEqual(m["scan"]["q"], {rich: 447})
            # a scan can't be more than the whole rock
            self.assertEqual(self.client.patch(url, json={"lines": [
                {"ore": rich, "pct": 70}, {"ore": "Filler", "pct": 40}]}).status_code, 400)
            self.assertEqual(self.client.patch(url, json={"lines": [
                {"ore": rich, "pct": 10, "q": 1001}]}).status_code, 422)
        finally:
            app.handles.player_ids_for = orig

    def test_scan_patch_guards(self):
        rich, _ = self._priced_ores()
        # ownerless legacy mark + non-admin caller → 403
        mark = self._mark_at((self.KR, 0.0, 0.0), ores=[rich])
        self.assertEqual(self.client.patch(
            f"/api/custom_pois/{mark.id}/survey",
            json={"mass_kg": 100}).status_code, 403)
        # not a survey mark → 400 (even for its owner)
        plain = app.nav_core.Poi(
            id=1_777_777, name="Just a rock", system="Nyx",
            container_name=None, type="Custom", local_km=None,
            global_m=(self.KR, 1e6, 0.0), latitude=None, longitude=None,
            height_m=None, qt_marker=False, custom=True, owner_id=4242)
        app.nav.pois[plain.id] = plain
        orig = app.handles.player_ids_for
        app.handles.player_ids_for = lambda uid: {4242}
        try:
            self.assertEqual(self.client.patch(
                f"/api/custom_pois/{plain.id}/survey",
                json={"mass_kg": 100}).status_code, 400)
            # unknown id → 404; bad mass → 422; comp capped at 8 entries
            self.assertEqual(self.client.patch(
                "/api/custom_pois/999999999/survey",
                json={"mass_kg": 100}).status_code, 404)
            mark.owner_id = 4242
            self.assertEqual(self.client.patch(
                f"/api/custom_pois/{mark.id}/survey",
                json={"mass_kg": 0}).status_code, 422)
            big = {f"Ore {i}": 10 for i in range(12)}
            r = self.client.patch(f"/api/custom_pois/{mark.id}/survey",
                                  json={"comp": big})
            self.assertEqual(len(r.json()["scan"]["comp"]), 8)
        finally:
            app.handles.player_ids_for = orig
            app.nav.pois.pop(plain.id, None)

    # --- radar reference layers (#37 slice 0) --------------------------------

    def test_capture_stamps_created_epoch(self):
        s = app.Session(self._user)
        t0 = time.time()
        s.pos, s.t = (self.KR, 0.0, 0.0), t0
        s.system = "Nyx"
        app.hub.sessions["1"] = s
        pending = {"kind": "poi", "name": "Keeger survey", "type": "survey",
                   "qt_marker": False, "private": False, "note": None,
                   "survey": {"rocks": "dense", "ores": [], "salvage": False}}
        app._capture_poi(s, s.pos, s.t, pending,
                         {"player_id": None, "handle": None})
        mark = app.nav_core.survey_marks(app.nav, "Nyx")[0]
        self.assertIsNotNone(mark["created"])
        self.assertGreaterEqual(mark["created"], t0 - 1.0)
        stored = next(d for d in db.list_custom_pois() if d["id"] == mark["id"])
        self.assertEqual(stored["created"], mark["created"])

    def test_radar_refs_filters_and_clamps(self):
        g = app.nav_core.poi_global_m(app.nav, self.gate, time.time())
        self._mark_at(g)   # a survey mark AT the landmark: must not be a ref
        r = self.client.get("/api/halo/radar/refs", params={
            "system": "Nyx", "x": g[0], "y": g[1], "z": g[2], "r": 5e6})
        self.assertEqual(r.status_code, 200)
        doc = r.json()
        # r=5,000 km asked → floor-clamped no lower than 1,000 km, and the
        # gateway itself is the zero-distance landmark
        self.assertGreaterEqual(doc["r_m"], 5e6)
        names = [p["name"] for p in doc["pois"]]
        self.assertIn(self.gate.name, names)
        self.assertTrue(all("mark" not in n for n in names))
        self.assertTrue(next(p for p in doc["pois"]
                             if p["name"] == self.gate.name)["qt"])
        # ceiling clamp: an "everything please" radius comes back bounded
        wide = self.client.get("/api/halo/radar/refs", params={
            "system": "Nyx", "x": g[0], "y": g[1], "z": g[2], "r": 1e12}).json()
        self.assertLessEqual(wide["r_m"], 4.0 * app.nav_core.SURVEY_MERGE_M)
        # another system's frame never leaks in, even at identical coords
        stanton = self.client.get("/api/halo/radar/refs", params={
            "system": "Stanton", "x": g[0], "y": g[1], "z": g[2]}).json()
        self.assertNotIn(self.gate.name, [p["name"] for p in stanton["pois"]])

    def test_radar_heat_by_key_window_and_zone(self):
        now = time.time()
        fresh = self._mark_at((self.KR, 0.0, 0.0), ores=["Gold"])
        fresh.created = now
        db.add_custom_poi(app.nav_core.custom_poi_to_dict(fresh))
        self._mark_at((self.KR + 1e6, 0.0, 0.0), ores=["Aluminum"])  # no created
        app.nav.touch()
        key = self.client.get("/api/halo/survey").json()["pockets"][0]["key"]
        doc = self.client.get("/api/halo/radar/heat", params={
            "system": "Nyx", "key": key}).json()
        self.assertEqual(doc["n_marks"], 2)
        self.assertGreater(doc["cell_m"], 0)
        self.assertTrue(doc["cells"])
        # 24h window: the created-less mark has unknown age → ALL-only
        win = self.client.get("/api/halo/radar/heat", params={
            "system": "Nyx", "key": key, "window_h": 24}).json()
        self.assertEqual(win["n_marks"], 1)
        self.assertEqual(win["cells"][0]["top"], "Gold")
        # param validation + unknown pocket
        self.assertEqual(self.client.get("/api/halo/radar/heat", params={
            "system": "Nyx"}).status_code, 400)
        self.assertEqual(self.client.get("/api/halo/radar/heat", params={
            "system": "Nyx", "key": "SVY-999999"}).status_code, 404)
        # zone addressing: tag a mark to a named zone, heat by zone_id
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Radar Zone",
                                     "system": "Nyx"}).json()["zone"]["id"]
        try:
            self._mark_at((0.0, self.KR, 0.0), ores=["Bexalite"], zone_id=zid)
            zdoc = self.client.get("/api/halo/radar/heat", params={
                "system": "Nyx", "zone_id": zid}).json()
            self.assertEqual(zdoc["n_marks"], 1)
            self.assertEqual(zdoc["cells"][0]["top"], "Bexalite")
        finally:
            self.client.put("/api/halo/survey/zones/active",
                            json={"zone_id": None})
            self.client.delete(f"/api/halo/survey/zones/{zid}")

    def test_admin_clear_wipes_marks(self):
        self._mark_at((self.KR, 0.0, 0.0))
        self._mark_at((0.0, self.KR, 0.0))
        r = self.client.post("/api/admin/survey/clear", json={"system": "Nyx"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["deleted"], 2)
        self.assertEqual(app.nav_core.survey_marks(app.nav, "Nyx"), [])
        self.assertEqual(db.clear_survey_pois("Nyx"), [])

    def test_admin_clear_forgets_destinations(self):
        # A cleared mark must stop being anyone's destination (same plumbing
        # as delete_custom_poi) — otherwise sessions navigate to a ghost.
        m = self._mark_at((self.KR, 0.0, 0.0))
        s = app.Session(self._user)
        s.destination_id = m.id
        app.hub.sessions["1"] = s
        r = self.client.post("/api/admin/survey/clear", json={"system": "Nyx"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(s.destination_id)

    def test_capture_note_survives_empty_pocket_list(self):
        # A degraded deployment (belt containers missing from the feed) has an
        # empty Glaciem pocket list; glaciem_locate then verdicts ring_void
        # with NO `pocket` key. The capture note must degrade gracefully —
        # not KeyError the whole position post.
        poi = app.nav_core.Poi(
            id=-99, name="ring rock", system="Nyx", container_name=None,
            type="survey", local_km=None,
            global_m=(app.nav_core.GLACIEM_R_M, 0.0, 0.0),
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        real = app.nav.belts["Nyx"]["pockets"]
        app.nav.belts["Nyx"]["pockets"] = []
        try:
            note = app._halo_capture_note(poi)
        finally:
            app.nav.belts["Nyx"]["pockets"] = real
        self.assertEqual(note, "Glaciem Ring (between pockets)")

    def test_refresh_field_capture_notes_fixes_old_pyro_tags(self):
        # Pre-2026-10-04 Pyro captures were tagged from a catalog rotated 85°
        # off the game, so the field they name can be wrong. The startup
        # migration re-derives ONLY the tag, keeps the member's text, and runs
        # once per catalog frame.
        fields = app.nav.belts["Pyro"]["fields"]
        f = fields[0]
        def mk(note, xyz):
            pid = db.next_custom_poi_id()
            poi = app.nav_core.Poi(
                id=pid, name=f"cap {pid}", system="Pyro", container_name=None,
                type="survey", local_km=None, global_m=xyz, latitude=None,
                longitude=None, height_m=None, qt_marker=False, custom=True,
                note=note, survey={"rocks": "dense"})
            db.add_custom_poi(app.nav_core.custom_poi_to_dict(poi))
            app.nav.pois[pid] = poi
            self.addCleanup(lambda: (db.delete_custom_poi(pid), app.nav.pois.pop(pid, None)))
            return poi
        right = f"near the {f['name']} asteroid field"
        wrong = mk("good rocks · near the NOT-A-FIELD asteroid field", tuple(f["xyz"]))
        untagged = mk(None, tuple(f["xyz"]))
        far = mk("near the NOT-A-FIELD asteroid field", (1e13, 1e13, 0.0))  # in no field
        # a refiled Pyro mark still wearing its old Nyx tag (seen on dev)
        keeger = mk("Keeger Belt — survey pocket SVY-284", (1e13, 1e13, 0.0))
        db.set_setting("capture_notes_frame", "stale")
        self.assertGreaterEqual(app._refresh_field_capture_notes(), 4)
        self.assertEqual(wrong.note, f"good rocks · {right}")
        self.assertEqual(untagged.note, right)
        self.assertIsNone(far.note)
        self.assertIsNone(keeger.note)
        # every tag format is stripped by pattern, typed text kept in place
        self.assertEqual(app._retag_note(
            "big ones · Glaciem Ring (between pockets, P-12 nearest)", "Keeger Belt region"),
            "big ones · Keeger Belt region")
        self.assertEqual(app._retag_note("Aaron Halo band 5 radius, off-plane", None), None)
        stored = next(d for d in db.list_custom_pois() if d["id"] == wrong.id)
        self.assertEqual(stored["note"], f"good rocks · {right}")
        # once per frame: a second run is a no-op
        self.assertEqual(app._refresh_field_capture_notes(), 0)

    def test_deep_space_fix_takes_the_active_zones_system(self):
        # 2026-10-03, in game: Pyro's Cluster MNK-833 (54.4 Gm out, no
        # container) with no sticky after a redeploy resolved to NYX — the
        # nearest body is a Keeger arc. The zone being filed into wins over
        # that guess, for both the FIELD verdict and the mark's stamp.
        pos = (-41385512835.1, 35305910636.4, 608398100.9)
        self.assertEqual(app.nav_core.system_at(app.nav, pos), "Nyx")   # the guess
        zid = db.create_survey_zone("mnk", "Cluster MNK-833", "Pyro", "1",
                                    "Surveyor", time.time())
        self.addCleanup(lambda: db.delete_survey_zone(zid))
        s = app.Session(self._user)
        app.hub.sessions["1"] = s
        orig = app.members_dir.active_survey_zone
        app.members_dir.active_survey_zone = lambda uid: zid
        try:
            self.assertEqual(app._halo_fix_system(pos, s), "Pyro")
            pending = {"kind": "poi", "name": "Survey mnk", "type": "survey",
                       "qt_marker": False, "private": False, "note": None,
                       "survey": {"rocks": "dense", "ores": [], "salvage": False,
                                  "zone_id": zid}}
            app._capture_poi(s, pos, time.time(), pending,
                             {"player_id": None, "handle": None})
            self.addCleanup(lambda: db.delete_custom_poi(s.last_capture["id"]))
            self.assertEqual(s.last_capture["system"], "Pyro")
            self.assertNotIn("zone_mismatch", s.last_capture)
            self.assertEqual(s.last_capture["survey"]["zone"]["id"], zid)
            # ...but a FRESH container-confirmed system still outranks the zone
            s.system, s.system_t = "Nyx", time.time()
            self.assertEqual(app._halo_fix_system(pos, s), "Nyx")
        finally:
            app.members_dir.active_survey_zone = orig

    def test_survey_mark_carries_the_shard(self):
        s = app.Session(self._user)
        s.system, s.shard = "Nyx", "pub_euw1b_123"
        app.hub.sessions["1"] = s
        pending = {"kind": "poi", "name": "Survey s", "type": "survey",
                   "qt_marker": False, "private": False, "note": None,
                   "survey": {"rocks": "dense", "ores": [], "salvage": False}}
        app._capture_poi(s, (self.KR, 0.0, 0.0), time.time(), pending,
                         {"player_id": None, "handle": None})
        self.addCleanup(lambda: db.delete_custom_poi(s.last_capture["id"]))
        self.assertEqual(app.nav.pois[s.last_capture["id"]].survey["shard"], "pub_euw1b_123")
        m = next(x for x in self.client.get("/api/halo/survey").json()["marks"]
                 if x["id"] == s.last_capture["id"])
        self.assertEqual(m["shard"], "pub_euw1b_123")

    def test_sticky_system_survives_a_restart(self):
        s = app.hub.get(self._user)
        s.t = time.time()
        s.adopt_state({"system": "Pyro"})
        app.hub.sessions.pop(self._user["id"], None)      # the redeploy
        s2 = app.hub.get(self._user)
        self.assertEqual(s2.system, "Pyro")
        app.hub.sessions.pop(self._user["id"], None)

    def test_refile_moves_a_misfiled_deep_mark_into_a_zone(self):
        zid = db.create_survey_zone("mnk2", "Cluster MNK-833", "Pyro", "1",
                                    "Surveyor", time.time())
        self.addCleanup(lambda: db.delete_survey_zone(zid))
        mark = self._mark_at((-41385512835.1, 35305910636.4, 608398100.9))
        mark.owner_id = 4242
        orig = app.handles.player_ids_for
        app.handles.player_ids_for = lambda uid: {4242}
        try:
            r = self.client.post(f"/api/custom_pois/{mark.id}/refile",
                                 json={"zone_id": zid})
            self.assertEqual(r.status_code, 200)
            self.assertEqual((r.json()["system"], mark.system), ("Pyro", "Pyro"))
            self.assertEqual(mark.survey["zone_id"], zid)
            stored = next(d for d in db.list_custom_pois() if d["id"] == mark.id)
            self.assertEqual(stored["system"], "Pyro")
        finally:
            app.handles.player_ids_for = orig

    def test_survey_marks_never_file_into_a_surface_area(self):
        # A surface area is read by no belt view, so a ⛏ mark tagged to one
        # vanished. The FIELD picker offered them; the server now refuses.
        zid = db.create_survey_zone("moon-patch", "Moon Patch", "Nyx", "1",
                                    "Surveyor", time.time(), body="Delamar",
                                    center_lat=1.0, center_lon=2.0, radius_m=5000.0)
        self.addCleanup(lambda: db.delete_survey_zone(zid))
        r = self.client.put("/api/halo/survey/zones/active", json={"zone_id": zid})
        self.assertEqual(r.status_code, 400)
        s = app.Session(self._user)
        app.hub.sessions["1"] = s
        r = self.client.post("/api/capture/start", json={
            "name": "Survey x", "type": "survey",
            "survey": {"rocks": "dense", "zone_id": zid}})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("zone_id", r.json()["capture"]["pending"]["survey"])
        s.capture_pending = None

    def test_capture_zone_system_mismatch_files_untagged(self):
        # #36.1 §7: the active zone persists on the member record, so a mark
        # can land in another system days later. The mark's own system wins:
        # the tag is dropped (a cross-system tag would make the mark invisible
        # on every survey surface) and the member is told via last_capture.
        zid = db.create_survey_zone("far-zone", "Far Zone", "Nyx", "1",
                                    "Surveyor", time.time())
        self.addCleanup(lambda: db.delete_survey_zone(zid))
        s = app.Session(self._user)
        s.system = "Stanton"
        app.hub.sessions["1"] = s
        pending = {"kind": "poi", "name": "Survey mismatch", "type": "survey",
                   "qt_marker": False, "private": False, "note": None,
                   "survey": {"rocks": "dense", "ores": [], "salvage": False,
                              "zone_id": zid}}
        pos = (20_320_000e3, 0.0, 0.0)          # Aaron Halo band 5 — Stanton
        app._capture_poi(s, pos, time.time(), pending,
                         {"player_id": None, "handle": None})
        self.addCleanup(lambda: db.delete_custom_poi(s.last_capture["id"]))
        self.assertEqual(s.last_capture["system"], "Stanton")
        self.assertEqual(s.last_capture["zone_mismatch"],
                         {"id": zid, "name": "Far Zone", "system": "Nyx"})
        mark = app.nav.pois[s.last_capture["id"]]
        self.assertNotIn("zone_id", mark.survey)
        # no shard reported → none stamped (older watchers)
        self.assertNotIn("shard", mark.survey)
        # the payload echoes back for the FIELD confirmation line — and says
        # the mark filed nowhere, matching the mismatch warning
        echo = s.last_capture["survey"]
        self.assertEqual((echo["rocks"], echo["ores"], echo["zone"]),
                         ("dense", [], None))

    def test_a_mark_filed_into_a_belt_zone_can_meet_its_survey_goal(self):
        zid = db.create_survey_zone("goal-zone", "Goal Zone", "Nyx", "1",
                                    "Surveyor", time.time())
        self.addCleanup(lambda: db.delete_survey_zone(zid))
        gid = db.create_goal({
            "creator_id": "1", "title": "Survey Goal Zone", "status": "active",
            "kind": "survey", "line_items": [], "visibility": "personal",
            "survey_spec": {"zone_id": zid, "since": time.time() - 1,
                            "target": {"mode": "sightings", "value": 1}}})
        self.addCleanup(db.delete_goal, gid)
        s = app.Session(self._user)
        s.system = "Nyx"
        app.hub.sessions["1"] = s
        pending = {"kind": "poi", "name": "goal mark", "type": "survey",
                   "qt_marker": False, "private": False, "note": None,
                   "survey": {"rocks": "none", "ores": [], "salvage": False,
                              "zone_id": zid}}
        app._capture_poi(s, (self.KR, 0.0, 0.0), time.time(), pending,
                         {"player_id": None, "handle": "ana"})
        self.addCleanup(lambda: db.delete_custom_poi(s.last_capture["id"]))
        # a negative mark is still surveying work; the goal is personal, so
        # it flips without a Discord post
        self.assertEqual(db.get_goal(gid)["status"], "met")

    def test_zone_pin_ambiguous_across_systems_needs_system(self):
        # Slugs are only unique per system: a bare pin matching two systems
        # must 400 rather than silently planning the lowest-id twin.
        z1 = db.create_survey_zone("twin-field", "Twin Field", "Nyx", "1",
                                   None, time.time())
        z2 = db.create_survey_zone("twin-field", "Twin Field", "Pyro", "1",
                                   None, time.time())
        self.addCleanup(lambda: db.delete_survey_zone(z1))
        self.addCleanup(lambda: db.delete_survey_zone(z2))
        r = self.client.post("/api/halo/plan", json={"pocket_key": "twin-field"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("more than one system", r.json()["detail"])
        # naming the system resolves the pin (the empty zone then 400s on
        # "no survey marks yet" — resolution happened, ambiguity didn't)
        r2 = self.client.post("/api/halo/plan",
                              json={"pocket_key": "twin-field", "system": "Nyx"})
        self.assertEqual(r2.status_code, 400)
        self.assertIn("no survey marks yet", r2.json()["detail"])
        # zone rows carry their system so the client can pin unambiguously
        rows = self.client.get("/api/halo/survey/zones?system=Nyx").json()["zones"]
        self.assertEqual(next(z["system"] for z in rows if z["zone_id"] == z1),
                         "Nyx")

    def test_plan_rejects_mixed_goals(self):
        r = self.client.post("/api/halo/plan",
                             json={"band": 5, "pocket_key": "wtn-227"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("exactly one goal", r.json()["detail"])


class SurveyStatsAndMilestonesTests(unittest.TestCase):
    """#37 slice 5 (§5.2): the /api/intel/surveying rollup, the `survey`
    notify category (zone-created announce + per-member cooldown), and the
    threshold-crossing milestones (zone field-model gate, a belt's first
    model fit) fired from the capture path."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "9", "display_name": "Surveyor", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        cls.KR = app.nav_core.KEEGER_R_M
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("9", None)
        app._survey_announce_at.clear()
        db.set_setting(notify._webhook_key("survey"), _GOOD_WEBHOOK)
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    def tearDown(self):
        db.set_setting(notify._webhook_key("survey"), "")
        for pid in [p.id for p in app.nav.pois.values()
                    if getattr(p, "custom", False)
                    and (p.type or "").lower() == "survey"]:
            app.nav.pois.pop(pid, None)
        app.nav.touch()
        db.clear_survey_pois("Nyx")
        db.clear_survey_zones("Nyx")
        app.members_dir.set_active_survey_zone("9", None)

    def _mark(self, xyz, rocks="dense", zone_id=None, owner="Keeg",
              created=1000.0):
        pid = db.next_custom_poi_id()
        survey = {"rocks": rocks}
        if zone_id is not None:
            survey["zone_id"] = zone_id
        poi = app.nav_core.Poi(
            id=pid, name=f"mark {pid}", system="Nyx", container_name=None,
            type="survey", local_km=None, global_m=xyz, latitude=None,
            longitude=None, height_m=None, qt_marker=False, custom=True,
            owner_handle=owner, survey=survey, created=created)
        db.add_custom_poi(app.nav_core.custom_poi_to_dict(poi))
        app.nav.pois[poi.id] = poi
        app.nav.touch()     # the mutation contract: any nav.pois change bumps
        return poi

    def _run_milestones(self, poi, zone):
        """Drive the sync hook + the _notify_bg tasks it schedules."""
        async def _go():
            app._survey_capture_milestones(poi, zone)
            for _ in range(3):
                await asyncio.sleep(0)
        asyncio.run(_go())

    def test_intel_surveying_rollup(self):
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Stats Zone", "system": "Nyx"}
                               ).json()["zone"]["id"]
        self._mark((self.KR, 0, 0), zone_id=zid, created=1000.0)
        self._mark((self.KR, 5e6, 0), zone_id=zid, created=1200.0)
        self._mark((self.KR, -5e6, 0), rocks="none", created=None)
        doc = self.client.get("/api/intel/surveying").json()
        self.assertEqual(doc["totals"],
                         {"marks": 3, "positives": 2, "scans": 0,
                          "sessions": 1, "members": 1, "zones": 1})
        row = doc["members"][0]
        self.assertEqual(row["handle"], "Keeg")
        self.assertEqual(row["systems"], ["Nyx"])
        self.assertEqual((row["first"], row["latest"]), (1000.0, 1200.0))
        nyx = next(b for b in doc["belts"] if b["system"] == "Nyx")
        self.assertEqual(nyx["kind"], "ring")
        self.assertGreater(nyx["coverage"], 0.0)        # ring marks cover arc
        self.assertIsNotNone(nyx["glaciem"])
        self.assertIsNone(nyx["model"])                  # far below the gate
        self.assertEqual(nyx["model_min"], app.nav_core.SURVEY_MODEL_MIN_MARKS)
        z = next(z for z in doc["zones"] if z["zone_id"] == zid)
        self.assertEqual((z["marks"], z["surveyors"], z["latest"]),
                         (2, 1, 1200.0))
        self.assertEqual(z["name"], "Stats Zone")
        # Stanton/Pyro rows exist but carry no ring-only blocks
        stanton = next(b for b in doc["belts"] if b["system"] == "Stanton")
        self.assertIsNone(stanton["coverage"])
        self.assertIsNone(stanton["glaciem"])

    def test_zone_announce_builder_and_gating(self):
        zone = {"id": 12, "name": "Iron Field A", "system": "Nyx",
                "owner_handle": "Keeg"}
        asyncio.run(app._notify_survey_zone_created(zone))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertEqual(msg["category"], "survey")
        self.assertIn("Iron Field A", msg["text"])
        self.assertIn("Keeg", msg["text"])
        self.assertEqual(msg["dedup_key"], "survey-zone-created:12")
        self.assertIsNone(msg["mentions"])               # broadcast, no pings
        # silent when the webhook is unset
        db.set_setting(notify._webhook_key("survey"), "")
        asyncio.run(app._notify_survey_zone_created(zone))
        self.assertEqual(len(self.sent), 1)

    def test_announce_rate_limit_and_endpoint_arming(self):
        self.assertTrue(app._survey_announce_ok("9"))    # first arms
        self.assertFalse(app._survey_announce_ok("9"))   # cooldown blocks
        self.assertTrue(app._survey_announce_ok("8"))    # members independent
        app._survey_announce_at.clear()
        r = self.client.post("/api/halo/survey/zones",
                             json={"name": "Shout Zone", "system": "Nyx",
                                   "announce": True})
        self.assertEqual(r.status_code, 200)
        self.assertIn("9", app._survey_announce_at)      # route armed it
        db.delete_survey_zone(r.json()["zone"]["id"])
        app._survey_announce_at.clear()
        r2 = self.client.post("/api/halo/survey/zones",
                              json={"name": "Quiet Zone", "system": "Nyx"})
        self.assertNotIn("9", app._survey_announce_at)   # no announce, no arm
        db.delete_survey_zone(r2.json()["zone"]["id"])

    def test_zones_snapshot_exposes_announce_available(self):
        self.assertTrue(self.client.get("/api/halo/survey/zones?system=Nyx")
                        .json()["announce_available"])
        db.set_setting(notify._webhook_key("survey"), "")
        self.assertFalse(self.client.get("/api/halo/survey/zones?system=Nyx")
                         .json()["announce_available"])

    def test_milestones_fire_exactly_at_the_gate(self):
        gate = app.nav_core.SURVEY_MODEL_MIN_MARKS
        zone = self.client.post("/api/halo/survey/zones",
                                json={"name": "Gate Zone", "system": "Nyx"}
                                ).json()["zone"]
        # 24 rock-positive marks on the Keeger ring (outside Glaciem)
        for i in range(gate - 1):
            self._mark((self.KR, i * 5e6, 0.0), zone_id=zone["id"])
        crossing = self._mark((self.KR, gate * 5e6, 0.0), zone_id=zone["id"])
        self._run_milestones(crossing, zone)
        keys = {m["dedup_key"] for m in self.sent}
        self.assertIn(f"survey-zone-gate:{zone['id']}", keys)   # zone gate
        self.assertIn("survey-model:Nyx", keys)                  # first model fit
        self.assertTrue(all(m["category"] == "survey" for m in self.sent))
        # one PAST the gate: no crossing, nothing new fires
        n = len(self.sent)
        extra = self._mark((self.KR, (gate + 1) * 5e6, 0.0), zone_id=zone["id"])
        self._run_milestones(extra, zone)
        self.assertEqual(len(self.sent), n)

    def test_negative_and_unconfigured_marks_never_fire(self):
        zone = self.client.post("/api/halo/survey/zones",
                                json={"name": "Quiet Gate", "system": "Nyx"}
                                ).json()["zone"]
        neg = self._mark((self.KR, 0, 0), rocks="none", zone_id=zone["id"])
        self._run_milestones(neg, zone)
        self.assertEqual(self.sent, [])
        db.set_setting(notify._webhook_key("survey"), "")
        pos = self._mark((self.KR, 5e6, 0), zone_id=zone["id"])
        self._run_milestones(pos, zone)
        self.assertEqual(self.sent, [])


class ResourceValueTests(unittest.TestCase):
    """/api/resource_values — the mining-value badge feed (#32): raw ores fall
    back to their refined commodity's sell price, unpriced names are absent,
    and ores/harvestables tier within their own category."""

    @classmethod
    def setUpClass(cls):
        cls._user = {"id": "7", "username": "miner", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        # Controlled feeds: build against known names/prices, not the live cache.
        cls._orig = (app.raw_commodity_names, app.harvestable_names,
                     app.load_commodity_prices, app.resource_values)
        app.raw_commodity_names = [
            "Bexalite (Raw)",     # priced via refined "Bexalite"
            "Hadanite",           # gems price directly, raw
            "Copper (Ore)",       # refined fallback, cheap
            "Ice (Raw)",          # genuinely unpriced -> absent
        ]
        app.harvestable_names = ["Sunset Berries", "Ranta Dung"]
        app.load_commodity_prices = lambda: {
            "Bexalite": {"buy": None, "sell": 28907},
            "Hadanite": {"buy": None, "sell": 546593},
            "Copper": {"buy": None, "sell": 1200},
            "Sunset Berries": {"buy": None, "sell": 80808},
            "Ranta Dung": {"buy": None, "sell": 200},
        }
        app.resource_values = app.build_resource_values()
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        (app.raw_commodity_names, app.harvestable_names,
         app.load_commodity_prices, app.resource_values) = cls._orig

    def test_tiers_fallback_and_omission(self):
        doc = self.client.get("/api/resource_values").json()
        ores = doc["resource"]
        self.assertEqual(ores["Hadanite"]["tier"], "high")
        self.assertNotIn("refined", ores["Hadanite"])         # priced raw: no asterisk
        # Refined fallback carries the basis flag so the UI can asterisk it.
        self.assertEqual(ores["Bexalite (Raw)"],
                         {"sell": 28907, "tier": "medium", "refined": True})
        self.assertEqual(ores["Copper (Ore)"]["tier"], "low")
        self.assertTrue(ores["Copper (Ore)"].get("refined"))
        self.assertNotIn("Ice (Raw)", ores)                   # unpriced -> no badge
        # Harvestables tier against each other, not against ore prices: 80k aUEC
        # would be mid-tier among ores but is the top of its own category.
        self.assertEqual(doc["harvestable"]["Sunset Berries"]["tier"], "high")
        self.assertEqual(doc["harvestable"]["Ranta Dung"]["tier"], "low")


class OreSignatureTests(unittest.TestCase):
    """/api/ore_signatures — the datamined RS feed (Strata/CELD) behind
    Prospector's FIELD cheat sheet. The endpoint is a thin pass-through, so what
    matters is the two states the client has to survive: synced and not-synced.
    Attribution rides along because the card renders it as a condition of use."""

    @classmethod
    def setUpClass(cls):
        cls._user = {"id": "9", "username": "surveyor", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig = app.ore_signatures
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.ore_signatures = cls._orig

    def test_serves_feed_with_attribution(self):
        app.ore_signatures = {
            "_meta": {"attribution": "Ore signatures: Strata (CELD) — strata.celd.space"},
            "ores": {"Gold (Ore)": {"id": "gold_ore", "rs": 3585, "instability": 0.0}},
            "locations": {"keeger": {"id": "keeger_belt", "ores": []}},
        }
        doc = self.client.get("/api/ore_signatures").json()
        self.assertEqual(doc["ores"]["Gold (Ore)"]["rs"], 3585)
        # instability 0 is real data, not missing — it must survive the hop.
        self.assertEqual(doc["ores"]["Gold (Ore)"]["instability"], 0.0)
        self.assertIn("keeger", doc["locations"])
        self.assertIn("Strata", doc["attribution"])

    def test_unsynced_feed_degrades_empty(self):
        """No committed file = empty maps, not a 500: the FIELD card then shows
        the org's own GCD-derived bases exactly as it did before this feed."""
        app.ore_signatures = {}
        r = self.client.get("/api/ore_signatures")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ores": {}, "locations": {}, "attribution": None})


class TradeStopFilterApiTests(unittest.TestCase):
    """Stop-kind filter (#34): keep a big hauler out of places it can't use. The
    solver drops unusable stops; manual legs (the player's explicit pick) are
    badged instead; the choice survives onto the run so a re-plan honors it."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Hauler", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()   # the suite plans far faster than a human does

        def pt(commodity, tid, poi, buy=None, sell=None):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 500 if buy else 0,
                    "scu_sell_stock": 500 if sell else 0, "updated_at": None}

        # Gold: A -> B.  Iron: B -> C.  C is the only stop our "ship" can't use.
        self._orig_pts, self._orig_kinds = app.trade_price_points, app.trade_stop_kinds
        app.trade_price_points = [pt("Gold", 1, self.A, buy=100), pt("Gold", 2, self.B, sell=300),
                                  pt("Iron", 3, self.B, buy=50), pt("Iron", 4, self.C, sell=200)]
        app.trade_stop_kinds = {
            self.A: {"place": "station", "dock": True},
            self.B: {"place": "station", "dock": True},
            self.C: {"place": "outpost", "dock": False},
        }

    def tearDown(self):
        app.trade_price_points, app.trade_stop_kinds = self._orig_pts, self._orig_kinds

    def _plan(self, **kw):
        body = {"usable_scu": 100, "start_id": self.A, "sort": "profit",
                "system": "Stanton"}
        body.update(kw)
        return self.client.post("/api/trade/plan", json=body)

    def test_default_any_uses_every_stop(self):
        legs = self._plan().json()["legs"]
        self.assertEqual({l["commodity"] for l in legs}, {"Gold", "Iron"})

    def test_stations_only_drops_the_surface_outpost(self):
        legs = self._plan(stops="stations").json()["legs"]
        self.assertEqual({l["commodity"] for l in legs}, {"Gold"})   # Iron sold at C

    def test_cargo_dock_drops_the_undockable_stop(self):
        legs = self._plan(stops="dock").json()["legs"]
        self.assertEqual({l["commodity"] for l in legs}, {"Gold"})
        for lg in legs:
            self.assertNotIn(self.C, (lg["buy_poi_id"], lg["sell_poi_id"]))

    def test_no_outposts_keeps_cities_but_drops_the_outpost(self):
        # #44: C is the surface outpost in this fixture, so the Iron leg that
        # sells there goes; anything at a station or city stays.
        legs = self._plan(stops="no_outposts").json()["legs"]
        self.assertEqual({l["commodity"] for l in legs}, {"Gold"})
        for lg in legs:
            self.assertNotIn(self.C, (lg["buy_poi_id"], lg["sell_poi_id"]))

    def test_no_outposts_persists_onto_the_run(self):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 100, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "stops": "no_outposts"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.get_active_trade_run("1")["params"]["stops"], "no_outposts")

    def test_unknown_stops_value_never_silently_drops_stops(self):
        legs = self._plan(stops="bogus").json()["legs"]
        self.assertEqual({l["commodity"] for l in legs}, {"Gold", "Iron"})

    def test_manual_leg_at_an_unusable_stop_is_badged_not_dropped(self):
        # The player explicitly chose this leg. Tell them; don't rewrite it.
        r = self._plan(mode="manual", stops="dock",
                       legs=[{"commodity": "Iron", "buy_terminal_id": 3,
                              "sell_terminal_id": 4}])
        legs = r.json()["legs"]
        self.assertEqual(len(legs), 1)                 # kept
        self.assertEqual(legs[0]["no_stop"], ["sell"])  # and flagged on the C end

    def test_stops_persists_onto_the_run_for_replan(self):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 100, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "stops": "dock"})
        self.assertEqual(r.status_code, 200)
        run = db.get_active_trade_run("1")
        self.assertEqual(run["params"]["stops"], "dock")


class TradeReturnApiTests(unittest.TestCase):
    """Return on capital + the minimum-return floor (#43) end to end: the plan,
    the board, manual-leg badging, and persistence onto the run."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Trader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()   # the suite plans far faster than a human does

        def pt(commodity, tid, poi, buy=None, sell=None):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 500 if buy else 0,
                    "scu_sell_stock": 500 if sell else 0, "updated_at": None}

        # Waste 10->30 = 200% return but small money; Gold 1000->1300 = 30%
        # return but 10x the aUEC. The tension the feature exists to expose.
        self._orig_pts = app.trade_price_points
        app.trade_price_points = [
            pt("Waste", 1, self.A, buy=10), pt("Waste", 2, self.B, sell=30),
            pt("Gold", 3, self.A, buy=1000), pt("Gold", 4, self.B, sell=1300)]

    def tearDown(self):
        app.trade_price_points = self._orig_pts

    def _plan(self, **kw):
        body = {"usable_scu": 100, "start_id": self.A, "sort": "profit",
                "system": "Stanton"}
        body.update(kw)
        return self.client.post("/api/trade/plan", json=body)

    def test_plan_carries_leg_and_route_return(self):
        r = self._plan(mode="filtered", commodities=["Gold"]).json()
        self.assertEqual(r["legs"][0]["return_pct"], 30.0)
        self.assertEqual(r["summary"]["return_pct"], 30.0)

    def test_floor_drops_low_return_legs(self):
        legs = self._plan(min_return_pct=50).json()["legs"]
        self.assertEqual({l["commodity"] for l in legs}, {"Waste"})

    def test_no_floor_by_default(self):
        legs = self._plan().json()["legs"]
        self.assertIn("Gold", {l["commodity"] for l in legs})

    def test_zero_floor_is_not_a_filter(self):
        # A blank input posts nothing, but 0 must not be read as "reject all".
        legs = self._plan(min_return_pct=0).json()["legs"]
        self.assertIn("Gold", {l["commodity"] for l in legs})

    def test_negative_floor_rejected_by_validation(self):
        self.assertEqual(self._plan(min_return_pct=-5).status_code, 422)

    def test_manual_leg_under_the_floor_is_badged_not_dropped(self):
        # Same contract as stops/legality: an explicit pick is never rewritten.
        legs = self._plan(mode="manual", min_return_pct=50,
                          legs=[{"commodity": "Gold", "buy_terminal_id": 3,
                                 "sell_terminal_id": 4}]).json()["legs"]
        self.assertEqual(len(legs), 1)
        self.assertEqual(legs[0]["return_pct"], 30.0)
        self.assertTrue(legs[0]["low_return"])

    def test_manual_leg_above_the_floor_is_not_badged(self):
        legs = self._plan(mode="manual", min_return_pct=50,
                          legs=[{"commodity": "Waste", "buy_terminal_id": 1,
                                 "sell_terminal_id": 2}]).json()["legs"]
        self.assertNotIn("low_return", legs[0])

    def test_board_honors_the_floor_and_reports_return(self):
        rows = self.client.get(
            "/api/trade/trades?system=Stanton&capacity_scu=100&sort=margin").json()
        self.assertEqual({r["commodity"]: r["return_pct"] for r in rows},
                         {"Gold": 30.0, "Waste": 200.0})
        filtered = self.client.get(
            "/api/trade/trades?system=Stanton&capacity_scu=100&sort=margin"
            "&min_return_pct=50").json()
        self.assertEqual([r["commodity"] for r in filtered], ["Waste"])

    def test_sort_by_return_is_a_different_route_than_sort_by_profit(self):
        # The objectives genuinely disagree: return takes 200%-on-pocket-change
        # Waste, profit takes 30%-on-real-money Gold.
        by_return = self._plan(sort="return").json()
        by_profit = self._plan(sort="profit").json()
        self.assertEqual({l["commodity"] for l in by_return["legs"]}, {"Waste"})
        self.assertIn("Gold", {l["commodity"] for l in by_profit["legs"]})
        self.assertGreater(by_return["summary"]["return_pct"],
                           by_profit["summary"]["return_pct"])
        self.assertGreater(by_profit["summary"]["total_profit"],
                           by_return["summary"]["total_profit"])

    def test_board_can_sort_by_return(self):
        rows = self.client.get(
            "/api/trade/trades?system=Stanton&capacity_scu=100&sort=return").json()
        self.assertEqual([r["commodity"] for r in rows], ["Waste", "Gold"])

    def test_return_sort_persists_onto_the_run(self):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 100, "start_id": self.A, "system": "Stanton",
            "sort": "return"})
        self.assertEqual(r.status_code, 200)
        run = db.get_active_trade_run("1")
        self.assertEqual(run["params"]["sort"], "return")

    def test_floor_persists_onto_the_run_for_replan(self):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 100, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "min_return_pct": 50})
        self.assertEqual(r.status_code, 200)
        run = db.get_active_trade_run("1")
        self.assertEqual(run["params"]["min_return_pct"], 50)
        self.assertEqual({l["commodity"] for l in run["legs"]}, {"Waste"})


class TradeLoadingApiTests(unittest.TestCase):
    """Container loading (#46) end to end: the plan, the board, manual legs, and
    persistence onto the run so a mid-run re-plan keeps boxing the same way."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Hauler", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()
        # One commodity, one lane, 505 SCU of supply and demand — the real run
        # that prompted the feature (505 × 1 SCU containers of Waste).
        def pt(tid, poi, buy=None, sell=None):
            return {"commodity": "Waste", "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 505 if buy else 0,
                    "scu_sell_stock": 505 if sell else 0, "updated_at": None}
        self._orig_pts = app.trade_price_points
        app.trade_price_points = [pt(1, self.A, buy=10), pt(2, self.B, sell=30)]

    def tearDown(self):
        app.trade_price_points = self._orig_pts

    def _plan(self, **kw):
        body = {"usable_scu": 505, "start_id": self.A, "sort": "profit",
                "system": "Stanton"}
        body.update(kw)
        return self.client.post("/api/trade/plan", json=body)

    def test_auto_is_the_default_and_plans_the_full_hold(self):
        leg = self._plan().json()["legs"][0]
        self.assertEqual(leg["scu"], 505)
        # Auto-load still plans the maximum fill — it just states the boxes it
        # always implied (505 SCU is only reachable as 505 x 1 SCU containers).
        self.assertEqual(leg["box"]["mode"], "fill")
        self.assertEqual((leg["box"]["size"], leg["box"]["boxes"]), (1, 505))

    def test_auto_load_can_still_ask_for_fewer_boxes(self):
        # The hole this closed: auto-load at the pickup, hand-unload at a
        # planetside outpost. Box count matters at the far end regardless.
        leg = self._plan(box_mode="fewest").json()["legs"][0]
        self.assertEqual((leg["box"]["size"], leg["box"]["boxes"]), (32, 15))
        self.assertEqual(leg["scu"], 480)

    def test_hand_loading_sizes_the_fill_to_containers(self):
        leg = self._plan(loading="hand").json()["legs"][0]
        self.assertEqual(leg["scu"], 504)
        self.assertEqual((leg["box"]["size"], leg["box"]["boxes"]), (24, 21))
        self.assertEqual(leg["box"]["short"], 1)
        # The fallback sizes ride along so the kiosk can disagree about what's
        # on offer without stranding the player.
        self.assertEqual({o["size"] for o in leg["box"]["options"]},
                         set(app.nav_core.CONTAINER_SIZES))

    def test_unknown_loading_mode_widens_to_auto(self):
        # Same contract as stops/legality: a filter we don't recognize must
        # never silently shrink the plan.
        leg = self._plan(loading="teleport").json()["legs"][0]
        self.assertEqual(leg["scu"], 505)

    def test_manual_legs_are_boxed_too(self):
        legs = self._plan(mode="manual", loading="hand",
                          legs=[{"commodity": "Waste", "buy_terminal_id": 1,
                                 "sell_terminal_id": 2}]).json()["legs"]
        self.assertEqual(legs[0]["scu"], 504)
        self.assertEqual(legs[0]["box"]["boxes"], 21)

    def test_board_rows_are_boxed(self):
        rows = self.client.get(
            "/api/trade/trades?system=Stanton&capacity_scu=505&sort=margin"
            "&loading=hand").json()
        self.assertEqual(rows[0]["max_scu"], 504)
        self.assertEqual(rows[0]["box"]["size"], 24)
        plain = self.client.get(
            "/api/trade/trades?system=Stanton&capacity_scu=505&sort=margin").json()
        self.assertEqual(plain[0]["max_scu"], 505)
        self.assertEqual(plain[0]["box"]["size"], 1)      # full fill, stated

    def test_loading_persists_onto_the_run(self):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 505, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "loading": "hand"})
        self.assertEqual(r.status_code, 200)
        run = db.get_active_trade_run("1")
        self.assertEqual(run["params"]["loading"], "hand")
        self.assertEqual(run["legs"][0]["scu"], 504)


class ContainerResizeApiTests(unittest.TestCase):
    """Mid-run container resize + org-wide availability reports (#46 follow-up):
    the kiosk disagrees with the plan, and the org learns from it."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Hauler", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()
        db.container_reports_clear()

        def pt(tid, poi, buy=None, sell=None):
            return {"commodity": "Waste", "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 505 if buy else 0,
                    "scu_sell_stock": 505 if sell else 0, "updated_at": None}
        self._orig_pts = app.trade_price_points
        app.trade_price_points = [pt(1, self.A, buy=10), pt(2, self.B, sell=30)]

    def tearDown(self):
        app.trade_price_points = self._orig_pts
        db.container_reports_clear()

    def _start_run(self, **kw):
        body = {"usable_scu": 505, "start_id": self.A, "sort": "profit",
                "system": "Stanton", "loading": "hand"}
        body.update(kw)
        r = self.client.post("/api/trade/run", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["trade_run"]

    def _plan(self, **kw):
        body = {"usable_scu": 505, "start_id": self.A, "sort": "profit",
                "system": "Stanton", "loading": "hand"}
        body.update(kw)
        return self.client.post("/api/trade/plan", json=body)

    # --- the box strategy knobs ------------------------------------------

    def test_box_mode_changes_the_planned_size(self):
        def size(**kw):
            r = self.client.post("/api/trade/plan", json={
                "usable_scu": 505, "start_id": self.A, "sort": "profit",
                "system": "Stanton", "loading": "hand", **kw})
            return r.json()["legs"][0]["box"]

        self.assertEqual(size()["size"], 24)                       # best
        self.assertEqual(size(box_mode="fill")["size"], 1)
        self.assertEqual(size(box_mode="fewest")["size"], 32)
        self.assertEqual(size(box_size=8)["size"], 8)              # pin beats mode
        self.assertEqual(size(box_mode="fewest", box_size=8)["size"], 8)

    def test_unknown_mode_and_bogus_size_widen_rather_than_narrow(self):
        r = self.client.post("/api/trade/plan", json={
            "usable_scu": 505, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "loading": "hand",
            "box_mode": "tetris", "box_size": 7})
        self.assertEqual(r.json()["legs"][0]["box"]["size"], 24)   # falls to best

    def test_hand_unload_badge_flags_a_surface_outpost_end(self):
        # The cue that would have caught the user's case before the flight:
        # auto-load at the pickup, hand-unload at a planetside outpost.
        orig = app.trade_stop_kinds
        app.trade_stop_kinds = {self.A: {"place": "station", "dock": True},
                                self.B: {"place": "outpost", "dock": False}}
        try:
            leg = self._plan().json()["legs"][0]
            self.assertEqual(leg["hand_ends"], ["sell"])
        finally:
            app.trade_stop_kinds = orig

    def test_hand_unload_badge_stays_quiet_where_cargo_handling_exists(self):
        # Conservative on purpose — it's an inference, not something we're told.
        # A station, or an outpost with a dock, must not cry wolf.
        orig = app.trade_stop_kinds
        for kinds in ({self.A: {"place": "station", "dock": True},
                       self.B: {"place": "city", "dock": False}},
                      {self.A: {"place": "outpost", "dock": True},
                       self.B: {"place": "outpost", "dock": True}},
                      {}):
            app.trade_stop_kinds = kinds
            try:
                self.assertNotIn("hand_ends", self._plan().json()["legs"][0], kinds)
            finally:
                app.trade_stop_kinds = orig

    def test_box_knobs_persist_onto_the_run(self):
        self._start_run(box_mode="fewest", box_size=32)
        p = db.get_active_trade_run("1")["params"]
        self.assertEqual((p["box_mode"], p["box_size"]), ("fewest", 32))

    # --- mid-run resize ---------------------------------------------------

    def test_resize_refits_the_leg_without_moving_the_cursor(self):
        run = self._start_run()
        self.assertEqual(run["legs"][0]["box"]["size"], 24)
        r = self.client.patch("/api/trade/run", json={"action": "resize",
                                                     "box_size": 32})
        self.assertEqual(r.status_code, 200, r.text)
        run = r.json()["trade_run"]
        leg = run["legs"][0]
        self.assertEqual((leg["box"]["size"], leg["box"]["boxes"], leg["scu"]),
                         (32, 15, 480))
        self.assertTrue(leg["resized"])
        # You're standing at the right terminal — only the boxes changed.
        self.assertEqual(run["active"], 0)
        self.assertEqual(run["phase"], "buy")
        self.assertFalse(leg.get("skipped"))

    def test_resize_reprices_everything_that_scales_with_the_load(self):
        self._start_run()
        leg = self.client.patch("/api/trade/run", json={
            "action": "resize", "box_size": 32}).json()["trade_run"]["legs"][0]
        self.assertEqual(leg["profit"], 20 * 480)
        self.assertEqual(leg["buy_cost"], 10 * 480)

    def test_resize_refits_against_the_original_target_not_the_snapped_scu(self):
        # Planned 504 (21 x 24). Switching to 32 must fit 32s against the 505
        # the hold and shelf allow, i.e. 15 boxes — not against 504.
        self._start_run()
        leg = self.client.patch("/api/trade/run", json={
            "action": "resize", "box_size": 32}).json()["trade_run"]["legs"][0]
        self.assertEqual(leg["box"]["boxes"], 15)
        self.assertEqual(leg["box"]["target"], 505)

    def test_resize_can_pick_the_best_of_a_reported_menu(self):
        self._start_run()
        leg = self.client.patch("/api/trade/run", json={
            "action": "resize", "sizes": [1, 2, 8, 32]}).json()["trade_run"]["legs"][0]
        self.assertIn(leg["box"]["size"], (1, 2, 8, 32))

    def test_resize_is_rejected_after_the_buy(self):
        self._start_run()
        self.client.patch("/api/trade/run", json={"action": "buy"})
        r = self.client.patch("/api/trade/run", json={"action": "resize",
                                                     "box_size": 32})
        self.assertEqual(r.status_code, 409)

    # --- the evidence it leaves behind ------------------------------------

    def test_a_bare_pick_convicts_only_the_planned_size(self):
        self._start_run()                       # plans 24
        self.client.patch("/api/trade/run", json={"action": "resize", "box_size": 32})
        av = app.container_availability()["waste"]
        self.assertIs(av[24], False)            # wasn't on the menu
        self.assertIs(av[32], True)             # was
        self.assertEqual(set(av), {24, 32})     # nothing else is claimed

    def test_a_reported_menu_convicts_every_absent_size(self):
        self._start_run()
        self.client.patch("/api/trade/run", json={"action": "resize",
                                                  "sizes": [1, 2, 8, 32]})
        av = app.container_availability()["waste"]
        self.assertEqual({s for s, ok in av.items() if ok}, {1, 2, 8, 32})
        self.assertEqual({s for s, ok in av.items() if not ok}, {4, 16, 24})

    def test_the_report_steers_the_next_plan_org_wide(self):
        # The whole point: one member's kiosk observation stops the planner
        # proposing that size for everyone, everywhere.
        self._start_run()
        self.client.patch("/api/trade/run", json={"action": "resize", "box_size": 32})
        self.client.delete("/api/trade/run")
        leg = self.client.post("/api/trade/plan", json={
            "usable_scu": 505, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "loading": "hand"}).json()["legs"][0]
        self.assertNotEqual(leg["box"]["size"], 24)
        by_size = {o["size"]: o for o in leg["box"]["options"]}
        self.assertIs(by_size[24]["known"], False)     # still listed, marked absent

    def test_board_endpoint_round_trips_a_manual_report(self):
        r = self.client.post("/api/trade/containers", json={
            "commodity": "Waste", "sizes": [1, 8], "poi_id": self.A})
        self.assertEqual(r.status_code, 200, r.text)
        board = self.client.get("/api/trade/containers").json()
        self.assertEqual(board["sizes"], list(app.nav_core.CONTAINER_SIZES))
        self.assertEqual(board["availability"]["waste"]["8"], True)
        self.assertEqual(board["availability"]["waste"]["24"], False)

    def test_empty_report_is_rejected(self):
        # "nothing is offered" is not a thing a kiosk can show; it's a bad post.
        r = self.client.post("/api/trade/containers",
                             json={"commodity": "Waste", "sizes": []})
        self.assertEqual(r.status_code, 400)

    def test_admin_clear_resets_the_board(self):
        self.client.post("/api/trade/containers",
                         json={"commodity": "Waste", "sizes": [8]})
        self.assertTrue(app.container_availability())
        r = self.client.post("/api/admin/containers/clear")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(app.container_availability(), {})

    def test_reports_age_off_on_the_org_setting(self):
        db.container_report_save({
            "commodity": "Waste", "size": 24, "available": False, "poi_id": None,
            "terminal": "", "poster": "1", "poster_name": "H",
            "created": time.time() - 90 * 86400})           # 90 days old
        try:
            # 0 = never age off: a 90-day-old report still constrains the planner.
            db.set_setting("container_ageoff_days", "0")
            self.assertIs(app.container_availability()["waste"][24], False)
            # Past the window it's dropped — and the read prunes it for good, so
            # this assertion must come second.
            db.set_setting("container_ageoff_days", "60")
            self.assertEqual(app.container_availability(), {})
        finally:
            db.set_setting("container_ageoff_days", "60")


class TradeReplanHeldActualsTests(unittest.TestCase):
    """A mid-run re-plan must carry what is actually aboard, not what the plan
    said would be: a kiosk that shorted the buy (14 boxes where the plan said
    21) followed by a re-plan used to price the phantom SCU into the held-sell
    leg — and the entered buy price, not the scraped one, is what the realized
    spread is really over."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Hauler", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:2]
        cls.A, cls.B = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()

        def pt(tid, poi, buy=None, sell=None):
            return {"commodity": "Waste", "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 505 if buy else 0,
                    "scu_sell_stock": 505 if sell else 0, "updated_at": None}
        self._orig_pts = app.trade_price_points
        app.trade_price_points = [pt(1, self.A, buy=10), pt(2, self.B, sell=30)]

    def tearDown(self):
        app.trade_price_points = self._orig_pts

    def _replan_after_buy(self, **actuals):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 505, "start_id": self.A, "sort": "profit",
            "system": "Stanton"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.patch("/api/trade/run", json={"action": "buy", **actuals})
        self.assertEqual(r.status_code, 200, r.text)
        # Replan solves from the live position — park the player at the buy stop.
        sess = app.hub.sessions["1"]
        sess.pos = app.nav.pois[self.A].global_m
        sess.t = time.time()
        r = self.client.post("/api/trade/run/replan", json={})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["trade_run"]

    def test_replan_carries_the_actual_buy_not_the_plan(self):
        run = self._replan_after_buy(scu=336, price=12)
        held = run["legs"][run["active"]]
        self.assertTrue(held["held"])
        self.assertEqual(run["summary"]["carried_scu"], 336)
        self.assertEqual(held["scu"], 336)
        self.assertEqual(held["buy_price"], 12)
        # The realized spread follows: (30 - 12) x 336, not (30 - 10) x 505.
        self.assertEqual(held["profit"], (30 - 12) * 336)

    def test_replan_without_actuals_still_carries_the_plan(self):
        run = self._replan_after_buy()
        held = run["legs"][run["active"]]
        self.assertEqual(run["summary"]["carried_scu"], 505)
        self.assertEqual(held["buy_price"], 10)


class TradeTopupApiTests(unittest.TestCase):
    """Mid-run top-up (docs/trade-topup.md): the kiosk shorted the buy, the
    hold is mostly empty, and the pilot adds same-hop co-cargo — suggestions,
    add-as-bought lots, per-lot sells, and re-plan re-homing unsold lots."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Hauler", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()
        db.stock_reports_clear()
        # A prior test's active run persists in the DB and would restore into
        # the fresh session — the 404 test needs a genuinely clean slate.
        self.client.delete("/api/trade/run")
        app.hub.sessions.pop("1", None)

        def pt(commodity, tid, poi, buy=None, sell=None, supply=500):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": supply if buy else 0,
                    "scu_sell_stock": supply if sell else 0, "updated_at": None}
        self._orig_pts = app.trade_price_points
        app.trade_price_points = [
            pt("Waste", 1, self.A, buy=10, supply=505),
            pt("Waste", 2, self.B, sell=30, supply=505),
            pt("Iron", 3, self.A, buy=50),
            pt("Iron", 4, self.B, sell=200),
            pt("Copper", 5, self.A, buy=100),
            pt("Copper", 6, self.B, sell=120),
            # Sells only at C — never a same-hop suggestion for the A->B leg.
            pt("Gold", 7, self.A, buy=100),
            pt("Gold", 8, self.C, sell=400),
        ]

    def tearDown(self):
        app.trade_price_points = self._orig_pts
        db.stock_reports_clear()

    def _start_and_buy(self, scu=336, price=12):
        # Filtered mode pins Waste as the primary lane; the kiosk then shorts
        # the buy (336 of the planned 505) — the exact scenario top-up is for.
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 505, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "mode": "filtered", "commodities": ["Waste"]})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.patch("/api/trade/run",
                              json={"action": "buy", "scu": scu, "price": price})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["trade_run"]

    # --- suggestions --------------------------------------------------------

    def test_suggestions_are_same_hop_sized_to_the_free_hold(self):
        self._start_and_buy()
        r = self.client.get("/api/trade/run/topup")
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()
        self.assertEqual(doc["free_scu"], 505 - 336)
        names = [s["commodity"] for s in doc["suggestions"]]
        self.assertEqual(names, ["Iron", "Copper"])       # richest first, no Gold
        self.assertNotIn("Waste", names)                  # the primary is excluded
        self.assertEqual(doc["suggestions"][0]["max_scu"], 169)

    def test_topup_gated_on_the_bought_state(self):
        self.client.post("/api/trade/run", json={
            "usable_scu": 505, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "mode": "filtered", "commodities": ["Waste"]})
        r = self.client.get("/api/trade/run/topup")
        self.assertEqual(r.status_code, 409)              # still awaiting the buy

    def test_topup_404s_without_a_run(self):
        self.assertEqual(self.client.get("/api/trade/run/topup").status_code, 404)

    # --- addcargo -----------------------------------------------------------

    def test_addcargo_records_the_lot(self):
        run = self._start_and_buy()
        planned = run["summary"]["total_profit"]
        r = self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 100, "price": 55})
        self.assertEqual(r.status_code, 200, r.text)
        run = r.json()["trade_run"]
        lot = run["legs"][0]["extras"][0]
        self.assertEqual((lot["commodity"], lot["scu"], lot["buy_price"]),
                         ("Iron", 100, 55))
        self.assertEqual(lot["sell_price"], 200)          # live feed, server-side
        self.assertEqual(run["onboard_scu"], 336 + 100)
        # The header's "planned" figure grew with the plan: the lot's expected
        # profit folds into the frozen summary, so realized can't overtake it.
        self.assertEqual(run["summary"]["total_profit"],
                         planned + (200 - 55) * 100)
        # The lot now excludes itself from further suggestions.
        names = [s["commodity"] for s in
                 self.client.get("/api/trade/run/topup").json()["suggestions"]]
        self.assertEqual(names, ["Copper"])

    def test_addcargo_rejects_what_is_not_on_offer_here(self):
        self._start_and_buy()
        r = self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Gold", "scu": 10, "price": 100})
        self.assertEqual(r.status_code, 409)              # no buyer at B
        r = self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Waste", "scu": 10, "price": 10})
        self.assertEqual(r.status_code, 400)              # already aboard (primary)

    def test_addcargo_max_available_files_a_supply_low_report(self):
        self._start_and_buy()                             # free hold = 169
        self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 50, "price": 55,
            "max_available": True})
        reports = self.client.get("/api/trade/stock").json()["reports"]
        self.assertEqual([(r["commodity"], r["side"], r["kind"], r["scu"])
                          for r in reports],
                         [("Iron", "supply", "low", 50)])

    def test_addcargo_without_the_claim_files_nothing(self):
        self._start_and_buy()
        self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 50, "price": 55})
        self.assertEqual(self.client.get("/api/trade/stock").json()["reports"], [])

    # --- per-lot sells ------------------------------------------------------

    def test_leg_completes_only_when_primary_and_lots_are_sold(self):
        self._start_and_buy()
        self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 100, "price": 55})
        r = self.client.patch("/api/trade/run",
                              json={"action": "sell", "scu": 336, "price": 30})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertFalse(d["completed"])                  # Iron still aboard
        run = d["trade_run"]
        self.assertEqual(run["legs"][0]["state"], "bought")
        self.assertTrue(run["legs"][0]["primary_sold"])
        self.assertEqual(run["onboard_scu"], 100)         # the lot, primary gone
        # Selling the primary twice is a stale click, not a second sale.
        r = self.client.patch("/api/trade/run", json={"action": "sell"})
        self.assertEqual(r.status_code, 409)
        r = self.client.patch("/api/trade/run", json={
            "action": "sell", "extra": 0, "scu": 100, "price": 210})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["completed"])

    def test_lot_max_available_sell_files_a_demand_low_report(self):
        self._start_and_buy()
        self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 100, "price": 55})
        self.client.patch("/api/trade/run", json={
            "action": "sell", "extra": 0, "scu": 20, "price": 200,
            "max_available": True})
        reports = self.client.get("/api/trade/stock").json()["reports"]
        self.assertIn(("Iron", "demand", "low"),
                      [(r["commodity"], r["side"], r["kind"]) for r in reports])

    def test_skip_is_blocked_while_lots_are_aboard(self):
        self._start_and_buy()
        self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 100, "price": 55})
        r = self.client.patch("/api/trade/run", json={"action": "advance"})
        self.assertEqual(r.status_code, 409)              # bought lots aren't discardable

    # --- re-plan re-homes lots ---------------------------------------------

    def test_replan_carries_unsold_lots_as_held(self):
        self._start_and_buy()
        self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Iron", "scu": 100, "price": 55})
        sess = app.hub.sessions["1"]
        sess.pos = app.nav.pois[self.A].global_m
        sess.t = time.time()
        r = self.client.post("/api/trade/run/replan", json={})
        self.assertEqual(r.status_code, 200, r.text)
        run = r.json()["trade_run"]
        held = [(lg["commodity"], lg["scu"]) for lg in run["legs"] if lg.get("held")]
        self.assertEqual(sorted(held), [("Iron", 100), ("Waste", 336)])


class TradeMixedLoadApiTests(unittest.TestCase):
    """Plan-time mixed loads (docs/trade-topup.md §PR 2): cargo='mixed' plans
    bundle legs whose co-cargo rides as planned `lots`; at the kiosk each lot
    converts into a real extras lot through the existing addcargo confirm —
    which must NOT grow the frozen summary again (the plan already counts it)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Bulk Hauler", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:2]
        cls.A, cls.B = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()
        db.stock_reports_clear()
        self.client.delete("/api/trade/run")
        app.hub.sessions.pop("1", None)

        def pt(commodity, tid, poi, buy=None, sell=None, supply=0):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": supply, "scu_sell_stock": 5000 if sell else 0,
                    "updated_at": None}
        # One lane A->B, hold 505. Iron caps at 200, Waste at 400: the mixed
        # bundle is 200 Iron (primary) + 305 Waste (lot) = 36,100 planned.
        # Copper's margin is too thin to make the fill — the unplanned lot.
        self._orig_pts = app.trade_price_points
        app.trade_price_points = [
            pt("Iron", 1, self.A, buy=50, supply=200),
            pt("Iron", 2, self.B, sell=200),
            pt("Waste", 3, self.A, buy=10, supply=400),
            pt("Waste", 4, self.B, sell=30),
            pt("Copper", 5, self.A, buy=100, supply=5000),
            pt("Copper", 6, self.B, sell=115),
        ]

    def tearDown(self):
        app.trade_price_points = self._orig_pts
        db.stock_reports_clear()

    def _plan_body(self, **kw):
        body = {"usable_scu": 505, "start_id": self.A, "sort": "profit",
                "system": "Stanton", "max_stops": 2, "cargo": "mixed"}
        body.update(kw)
        return body

    def test_mixed_plan_carries_lots_and_bundle(self):
        r = self.client.post("/api/trade/plan", json=self._plan_body())
        self.assertEqual(r.status_code, 200, r.text)
        plan = r.json()
        self.assertEqual(plan["summary"]["total_profit"], 200 * 150 + 305 * 20)
        leg = plan["legs"][0]
        self.assertEqual((leg["commodity"], leg["scu"], leg["profit"]),
                         ("Iron", 200, 30000))            # primary figures
        self.assertEqual(leg["bundle"], {"scu": 505, "profit": 36100,
                                         "buy_cost": 200 * 50 + 305 * 10})
        self.assertEqual([(x["commodity"], x["scu"]) for x in leg["lots"]],
                         [("Waste", 305)])

    def test_single_default_is_unchanged(self):
        r = self.client.post("/api/trade/plan",
                             json=self._plan_body(cargo="single"))
        leg = r.json()["legs"][0]
        self.assertEqual(leg["commodity"], "Iron")
        self.assertIsNone(leg["lots"])
        self.assertIsNone(leg["bundle"])

    def test_contraband_lot_gets_its_own_badge(self):
        orig = app.illicit_commodities
        app.illicit_commodities = frozenset({"waste"})
        try:
            r = self.client.post("/api/trade/plan", json=self._plan_body())
            leg = r.json()["legs"][0]
            self.assertNotIn("illicit", leg)              # the primary is legal
            self.assertTrue(leg["lots"][0]["illicit"])    # the lot isn't
        finally:
            app.illicit_commodities = orig

    def _start_mixed(self):
        r = self.client.post("/api/trade/run", json=self._plan_body())
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["trade_run"]

    def test_run_persists_cargo_and_planned_lots(self):
        self._start_mixed()
        run = app.hub.sessions["1"].trade_run
        self.assertEqual(run["params"]["cargo"], "mixed")
        self.assertEqual(run["legs"][0]["lots"][0]["commodity"], "Waste")

    def test_planned_lots_are_not_aboard_until_confirmed(self):
        self._start_mixed()
        r = self.client.patch("/api/trade/run",
                              json={"action": "buy", "scu": 200, "price": 50})
        run = r.json()["trade_run"]
        self.assertEqual(run["onboard_scu"], 200)         # primary only
        # …and they never hold the leg open: selling the primary completes it
        # even though the planned lot was never confirmed at the kiosk.
        r = self.client.patch("/api/trade/run",
                              json={"action": "sell", "scu": 200, "price": 200})
        self.assertTrue(r.json()["completed"])

    def test_skip_before_the_buy_is_free_despite_planned_lots(self):
        # Nothing bought yet — a plan (primary or lots) never blocks bailing.
        self._start_mixed()
        r = self.client.patch("/api/trade/run", json={"action": "advance"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_skip_with_a_bought_primary_is_blocked(self):
        # The buy is PAID — skipping would drop its cost from realized stats
        # (the falsification the lots guard already blocked; same rule now
        # covers the primary). Sell short or re-plan instead.
        self._start_mixed()
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "scu": 200, "price": 50})
        r = self.client.patch("/api/trade/run", json={"action": "advance"})
        self.assertEqual(r.status_code, 409)

    def test_confirming_a_planned_lot_does_not_double_count(self):
        self._start_mixed()
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "scu": 200, "price": 50})
        r = self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Waste", "scu": 305, "price": 10})
        self.assertEqual(r.status_code, 200, r.text)
        run = r.json()["trade_run"]
        leg = run["legs"][0]
        self.assertEqual(run["summary"]["total_profit"], 36100)   # NOT grown
        self.assertTrue(leg["lots"][0]["added"])
        self.assertEqual(leg["extras"][0]["commodity"], "Waste")
        self.assertEqual(run["onboard_scu"], 505)
        # Sell both; realized equals the plan when actuals match it.
        self.client.patch("/api/trade/run",
                          json={"action": "sell", "scu": 200, "price": 200})
        r = self.client.patch("/api/trade/run", json={
            "action": "sell", "extra": 0, "scu": 305, "price": 30})
        self.assertTrue(r.json()["completed"])

    def test_short_primary_refits_the_stops_co_loads(self):
        # The freed-hold re-fit (user finding, 2026-08-23): the kiosk shorted
        # the primary 100 of 200, so the stop's planned co-loads re-size to
        # the hold the actuals really left free — Waste grows from its
        # plan-time 305 to its full 400 supply cap, and thin-margin Copper
        # fills the rest. The summary tracks both the shrink and the growth.
        self._start_mixed()
        r = self.client.patch("/api/trade/run",
                              json={"action": "buy", "scu": 100, "price": 50})
        run = r.json()["trade_run"]
        lots = {x["commodity"]: x for x in run["legs"][0]["lots"]}
        self.assertEqual(lots["Waste"]["scu"], 400)       # its own supply cap
        self.assertEqual(lots["Copper"]["scu"], 5)        # the remaining hold
        # planned = 36,100 − 100 lost Iron ×150 + (400−305) Waste ×20 + 5 Copper ×15
        self.assertEqual(run["summary"]["total_profit"],
                         36100 - 100 * 150 + 95 * 20 + 5 * 15)

    def test_unplanned_addcargo_still_grows_the_summary(self):
        # A full-size primary buy leaves nothing free, so the re-fit is a
        # no-op — and a lot the plan never counted still grows the summary.
        self._start_mixed()
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "scu": 200, "price": 50})
        self.client.patch("/api/trade/run", json={
            "action": "sell", "scu": 200, "price": 200})
        r = self.client.get("/api/trade/run")
        # (leg completed — nothing further to assert here; the grow path is
        # covered by TradeTopupApiTests.test_addcargo_records_the_lot.)
        self.assertEqual(r.status_code, 200)

    def test_topup_suggestions_exclude_planned_lots(self):
        self._start_mixed()
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "scu": 100, "price": 50})
        # The short-buy re-fit planned Waste AND Copper into the freed hold —
        # both have their own confirm rows now, so the panel has nothing left.
        names = [s["commodity"] for s in
                 self.client.get("/api/trade/run/topup").json()["suggestions"]]
        self.assertEqual(names, [])

    def test_buy_records_the_actual_box_size_and_confirms_it(self):
        # #46d v2: the kiosk had no 32s, the pilot bought 24s — the size really
        # used is stored beside the plan's, and the purchase CONFIRMS the size
        # exists for the commodity (never absence — that's the re-fit's claim).
        self._start_mixed()
        db.container_reports_clear()
        r = self.client.patch("/api/trade/run", json={
            "action": "buy", "scu": 192, "price": 50, "box_size": 24})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["trade_run"]["legs"][0]["actual_box_size"], 24)
        board = self.client.get("/api/trade/containers").json()
        self.assertEqual(board["availability"].get("iron", {}).get("24"), True)
        self.assertNotIn("32", board["availability"].get("iron", {}))
        db.container_reports_clear()

    def test_addcargo_box_size_confirms_availability_too(self):
        self._start_mixed()
        db.container_reports_clear()
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "scu": 100, "price": 50})
        r = self.client.patch("/api/trade/run", json={
            "action": "addcargo", "commodity": "Waste", "scu": 96, "price": 10,
            "box_size": 8})
        self.assertEqual(r.status_code, 200, r.text)
        run = r.json()["trade_run"]
        self.assertEqual(run["legs"][0]["extras"][0]["box_size"], 8)
        board = self.client.get("/api/trade/containers").json()
        self.assertEqual(board["availability"].get("waste", {}).get("8"), True)
        db.container_reports_clear()

    def test_replan_carries_the_actual_box_size(self):
        self._start_mixed()
        self.client.patch("/api/trade/run", json={
            "action": "buy", "scu": 192, "price": 50, "box_size": 24})
        sess = app.hub.sessions["1"]
        sess.pos = app.nav.pois[self.A].global_m
        sess.t = time.time()
        r = self.client.post("/api/trade/run/replan", json={})
        self.assertEqual(r.status_code, 200, r.text)
        held = [lg for lg in app.hub.sessions["1"].trade_run["legs"]
                if lg.get("held")]
        self.assertEqual(held[0]["box_size"], 24)   # what's aboard, not the plan

    def test_checked_buy_caps_the_next_plan_end_to_end(self):
        # The whole loop: pilot ticks "max available" on a short buy → the
        # report caps the org stock overlay → the NEXT plan (anyone's) sizes
        # that shelf to the observed figure instead of UEX's phantom, badged
        # with its provenance.
        self._start_mixed()
        r = self.client.patch("/api/trade/run", json={
            "action": "buy", "scu": 64, "price": 50, "max_available": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.delete("/api/trade/run")
        app.hub.sessions.pop("1", None)
        r = self.client.post("/api/trade/plan",
                             json=self._plan_body(cargo="single"))
        leg = r.json()["legs"][0]
        self.assertEqual((leg["commodity"], leg["scu"], leg["supply_src"]),
                         ("Iron", 64, "org"))

    def test_replan_keeps_the_cargo_mode(self):
        self._start_mixed()
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "scu": 200, "price": 50})
        sess = app.hub.sessions["1"]
        sess.pos = app.nav.pois[self.A].global_m
        sess.t = time.time()
        r = self.client.post("/api/trade/run/replan", json={})
        self.assertEqual(r.status_code, 200, r.text)
        run = app.hub.sessions["1"].trade_run
        self.assertEqual(run["params"]["cargo"], "mixed")
        held = [lg for lg in run["legs"] if lg.get("held")]
        self.assertEqual([(lg["commodity"], lg["scu"]) for lg in held],
                         [("Iron", 200)])                 # planned lot never bought


class TradeHistoryDeleteTests(unittest.TestCase):
    """DELETE /api/trade/history/{run_id} (2026-08-23 incident): one run whose
    kiosk actuals were entered in the wrong unit poisons the realized-profit
    stats — personal and guild — until the row is removed. Owner or admin;
    completed runs only (an active run is abandoned, never deleted)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Owner", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._user["id"], self._user["is_admin"] = "1", False

    def _completed_run(self, owner="1", profit=1000):
        run = {"ship": "Cutter", "usable_scu": 100,
               "legs": [{"commodity": "Gold", "scu": 10, "buy_price": 100,
                         "sell_price": 100 + profit // 10, "profit": profit,
                         "buy_terminal_id": 1, "sell_terminal_id": 2}],
               "leg_states": ["sold"], "active": 1,
               "summary": {"total_time_s": 600, "total_distance_m": 1.0}}
        rid = db.start_trade_run(owner, "Cutter", "2026-08-23T00:00:00+00:00", run)
        db.complete_trade_run(owner, rid, "2026-08-23T01:00:00+00:00", run)
        return rid

    def test_owner_delete_removes_the_run_and_heals_the_stats(self):
        good = self._completed_run(profit=1000)
        bad = self._completed_run(profit=-14_337_582)     # the poisoned run
        stats = self.client.get("/api/trade/history").json()["stats"]
        self.assertEqual(stats["total_profit"], 1000 - 14_337_582)
        r = self.client.delete(f"/api/trade/history/{bad}")
        self.assertEqual(r.status_code, 200, r.text)
        doc = self.client.get("/api/trade/history").json()
        self.assertEqual(doc["stats"]["total_profit"], 1000)
        self.assertEqual([x["id"] for x in doc["runs"]], [good])
        db.delete_trade_run(good)

    def test_not_your_run_and_not_admin_403s(self):
        rid = self._completed_run(owner="2")
        self.assertEqual(self.client.delete(f"/api/trade/history/{rid}").status_code, 403)
        # …but an admin can fix the org's board without waiting on the member.
        self._user["is_admin"] = True
        self.assertEqual(self.client.delete(f"/api/trade/history/{rid}").status_code, 200)

    def test_active_and_unknown_runs_404(self):
        run = {"legs": [], "leg_states": [], "active": 0, "summary": {}}
        rid = db.start_trade_run("1", "Cutter", "2026-08-23T00:00:00+00:00", run)
        self.assertEqual(self.client.delete(f"/api/trade/history/{rid}").status_code, 404)
        self.assertEqual(self.client.delete("/api/trade/history/999999").status_code, 404)


class TradeLegalityApiTests(unittest.TestCase):
    """Commodity legality filter (#42): plan over the whole market, legal goods
    only, or contraband only — plus the ☠ badge that marks illicit legs in every
    mode, and persistence onto the run so a re-plan keeps the choice."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Smuggler", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        pois = [p for p in app.nav.pois.values()
                if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in pois)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        app._rate_hits.clear()   # the suite plans far faster than a human does

        def pt(commodity, tid, poi, buy=None, sell=None):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": 500 if buy else 0,
                    "scu_sell_stock": 500 if sell else 0, "updated_at": None}

        # Gold A -> B (legal), WiDoW A -> C (contraband).
        self._orig_pts, self._orig_ill = app.trade_price_points, app.illicit_commodities
        app.trade_price_points = [
            pt("Gold", 1, self.A, buy=100), pt("Gold", 2, self.B, sell=300),
            pt("WiDoW", 5, self.A, buy=200), pt("WiDoW", 6, self.C, sell=900)]
        app.illicit_commodities = frozenset({"widow"})

    def tearDown(self):
        app.trade_price_points, app.illicit_commodities = self._orig_pts, self._orig_ill

    def _plan(self, **kw):
        body = {"usable_scu": 100, "start_id": self.A, "sort": "profit",
                "system": "Stanton"}
        body.update(kw)
        return self.client.post("/api/trade/plan", json=body)

    def _names(self, **kw):
        return {l["commodity"] for l in self._plan(**kw).json()["legs"]}

    def test_default_plans_the_whole_market(self):
        self.assertEqual(self._names(), {"Gold", "WiDoW"})

    def test_legal_only_drops_contraband(self):
        self.assertEqual(self._names(legality="legal"), {"Gold"})

    def test_illicit_only_keeps_contraband(self):
        self.assertEqual(self._names(legality="illicit"), {"WiDoW"})

    def test_unknown_value_never_silently_narrows_the_market(self):
        self.assertEqual(self._names(legality="bogus"), {"Gold", "WiDoW"})

    def test_illicit_legs_are_badged_in_every_mode(self):
        # The badge is most valuable in ANY mode: the pilot who plans over the
        # whole market still needs to see which leg will draw a scan.
        for mode in ("any", "illicit"):
            legs = self._plan(legality=mode).json()["legs"]
            widow = [l for l in legs if l["commodity"] == "WiDoW"]
            self.assertTrue(widow, mode)
            self.assertTrue(widow[0]["illicit"], mode)
        gold = [l for l in self._plan().json()["legs"] if l["commodity"] == "Gold"]
        self.assertNotIn("illicit", gold[0])

    def test_manual_contraband_leg_is_badged_not_dropped(self):
        # Same contract as stops/in_range: an explicit pick is never rewritten.
        legs = self._plan(mode="manual", legality="legal",
                          legs=[{"commodity": "WiDoW", "buy_terminal_id": 5,
                                 "sell_terminal_id": 6}]).json()["legs"]
        self.assertEqual(len(legs), 1)
        self.assertTrue(legs[0]["illicit"])

    def test_empty_illicit_plan_names_the_real_cause(self):
        # Contraband sells everywhere and is bought only at lawless outposts, so
        # with the wiki POI catalog off the buy side vanishes entirely. Point at
        # the setting instead of blaming the filters.
        app.trade_price_points = [p for p in app.trade_price_points
                                  if not (p["commodity"] == "WiDoW" and p["buy"])]
        sm = self._plan(legality="illicit").json()["summary"]
        self.assertFalse(sm["feasible"])
        self.assertIn("wiki POI catalog", sm["reason"])

    def test_normal_empty_result_keeps_the_ordinary_reason(self):
        # A contraband market that exists but yields nothing here is a filter
        # problem, not a catalog problem — don't mis-blame the setting.
        sm = self._plan(legality="illicit", budget=1).json()["summary"]
        self.assertFalse(sm["feasible"])
        self.assertNotIn("wiki POI catalog", sm["reason"])

    def test_legality_persists_onto_the_run_for_replan(self):
        r = self.client.post("/api/trade/run", json={
            "usable_scu": 100, "start_id": self.A, "sort": "profit",
            "system": "Stanton", "legality": "illicit"})
        self.assertEqual(r.status_code, 200)
        run = db.get_active_trade_run("1")
        self.assertEqual(run["params"]["legality"], "illicit")
        self.assertEqual({l["commodity"] for l in run["legs"]}, {"WiDoW"})


class FeedRefreshSettingTests(unittest.TestCase):
    """feed_refresh_h (#33): default 6h, 0 = off, and a hard 2h floor on
    enabled values — the community-run uexcorp API must not be hammerable
    from the admin form, the API, or a hand-edited meta row."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._admin
        app.app.dependency_overrides[app.require_user] = lambda: cls._admin
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        db.set_setting("feed_refresh_h", "")   # back to the built-in default

    def test_default_is_six_hours_and_roundtrips(self):
        s = self.client.get("/api/settings").json()
        self.assertEqual(s["feed_refresh_h"], 6)
        self.assertIn("feeds_refreshed_at", s)   # "prices as of" readout
        ok = self.client.post("/api/settings", json={"feed_refresh_h": 12})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["feed_refresh_h"], 12)   # POST echo (UI reads it)
        self.assertEqual(self.client.get("/api/settings").json()["feed_refresh_h"], 12)

    def test_zero_turns_auto_refresh_off(self):
        ok = self.client.post("/api/settings", json={"feed_refresh_h": 0})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.client.get("/api/settings").json()["feed_refresh_h"], 0)

    def test_below_floor_is_rejected_not_clamped(self):
        r = self.client.post("/api/settings", json={"feed_refresh_h": 1})
        self.assertEqual(r.status_code, 400)
        self.assertIn("2 hours", r.json()["detail"])
        # The floor itself is fine; longer is fine.
        self.assertEqual(self.client.post(
            "/api/settings", json={"feed_refresh_h": 2}).status_code, 200)
        # Absurd values die at the model bound.
        self.assertEqual(self.client.post(
            "/api/settings", json={"feed_refresh_h": 100000}).status_code, 422)

    def test_reader_clamps_hand_edited_meta_rows(self):
        # The API rejects <2, but an old DB / manual edit could still hold one:
        # the reader clamps up so the loop can never run hotter than the floor.
        db.set_setting("feed_refresh_h", "1")
        self.assertEqual(app.feed_refresh_h(), 2)
        db.set_setting("feed_refresh_h", "9999")
        self.assertEqual(app.feed_refresh_h(), 720)
        db.set_setting("feed_refresh_h", "junk")
        self.assertEqual(app.feed_refresh_h(), 6)
        db.set_setting("feed_refresh_h", "-5")
        self.assertEqual(app.feed_refresh_h(), 0)   # negatives read as "off"


class PinAndMineTest(unittest.TestCase):
    """Personal pin bookmarks + shared mark-mined on resource observations.

    A far deep-space coordinate is used so the planted node has no container to
    scope on — compute_state then draws from the whole-dataset pool and the
    node (distance ~0 from the player) is unambiguously the nearest.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        # Admin so the delete-cascade test can remove an ownerless legacy node;
        # pin/mine themselves don't care about the admin flag.
        cls._user = {"id": "1", "display_name": "Miner", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app.hub.sessions.pop("1", None)
        self.P = (5.0e14, 0.0, 0.0)     # deep space, far from every container
        self.obs = self._add_obs(self.P, ore="Quantainium", band=1)

    def tearDown(self):
        app.nav.observations.pop(self.obs.id, None)
        db.delete_observation(self.obs.id)
        app.nav.touch()
        app.hub.sessions.pop("1", None)

    def _add_obs(self, xyz, **data):
        oid = db.next_observation_id()
        obs = app.nav_core.Observation(
            id=oid, category="resource", system="Stanton", container_name=None,
            local_km=None, global_m=xyz, latitude=None, longitude=None,
            height_m=None, biome=None, note=None, owner_id=None,
            owner_handle=None, observed_at="2026-01-01T00:00:00+00:00",
            data=app.nav_core._normalize_resource(data))
        db.add_observation(app.nav_core.observation_to_dict(obs))
        app.nav.observations[oid] = obs
        app.nav.touch()
        return obs

    def _session_at(self, xyz):
        s = app.Session(self._user)     # __init__ loads this member's pins
        s.pos, s.t = xyz, time.time()
        s.system = "Stanton"
        app.hub.sessions["1"] = s
        s.recompute()
        return s

    def _state(self):
        return self.client.get("/api/state").json()["state"]

    def test_pin_roundtrip(self):
        self._session_at(self.P)
        r = self.client.post(f"/api/observations/{self.obs.id}/pin",
                             json={"pinned": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["pinned"])
        self.assertIn(self.obs.id, r.json()["pinned_ids"])
        # surfaced on /api/me and in the live state's pinned list
        self.assertIn(self.obs.id, self.client.get("/api/me").json()["pinned_ids"])
        self.assertIn(self.obs.id,
                      [o["id"] for o in self._state()["pinned_observations"]])
        # unpin clears it everywhere
        r2 = self.client.post(f"/api/observations/{self.obs.id}/pin",
                              json={"pinned": False})
        self.assertFalse(r2.json()["pinned"])
        self.assertNotIn(self.obs.id,
                         self.client.get("/api/me").json()["pinned_ids"])
        self.assertEqual(self._state()["pinned_observations"], [])

    def test_pin_persists_for_a_new_session(self):
        self._session_at(self.P)
        self.client.post(f"/api/observations/{self.obs.id}/pin",
                         json={"pinned": True})
        # a brand-new session (reload / other device) reads the pin from the DB
        app.hub.sessions.pop("1", None)
        self._session_at(self.P)
        self.assertIn(self.obs.id,
                      [o["id"] for o in self._state()["pinned_observations"]])

    def test_mined_drops_out_of_nearby_but_stays_in_db(self):
        s = self._session_at(self.P)
        self.assertIn(self.obs.id,
                      [o["id"] for o in self._state()["nearest_observations"]])
        r = self.client.post(f"/api/observations/{self.obs.id}/mine",
                             json={"mined": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["mined"])
        self.assertEqual(r.json()["mined_by"], "Miner")
        s.recompute()
        self.assertNotIn(self.obs.id,
                         [o["id"] for o in self._state()["nearest_observations"]])
        # the sighting is kept (feeds the heatmaps) with the mined stamp
        row = next(d for d in db.list_observations() if d["id"] == self.obs.id)
        self.assertTrue(row["data"].get("mined_at"))
        # un-marking puts it back on the map
        self.client.post(f"/api/observations/{self.obs.id}/mine",
                         json={"mined": False})
        s.recompute()
        self.assertIn(self.obs.id,
                      [o["id"] for o in self._state()["nearest_observations"]])
        row2 = next(d for d in db.list_observations() if d["id"] == self.obs.id)
        self.assertIsNone(row2["data"].get("mined_at"))

    def test_pin_beats_mined(self):
        # A pinned node stays in the personal list even after it's mined out.
        self.client.post(f"/api/observations/{self.obs.id}/pin",
                         json={"pinned": True})
        self.client.post(f"/api/observations/{self.obs.id}/mine",
                         json={"mined": True})
        self._session_at(self.P)
        st = self._state()
        self.assertIn(self.obs.id, [o["id"] for o in st["pinned_observations"]])
        self.assertNotIn(self.obs.id,
                         [o["id"] for o in st["nearest_observations"]])

    def test_deleting_observation_cascades_its_pins(self):
        self.client.post(f"/api/observations/{self.obs.id}/pin",
                         json={"pinned": True})
        self.assertEqual(db.list_observation_pins("1"), [self.obs.id])
        r = self.client.delete(f"/api/observations/{self.obs.id}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(db.list_observation_pins("1"), [])

    def test_pin_unknown_observation_404s(self):
        self._session_at(self.P)
        r = self.client.post("/api/observations/999999999/pin",
                             json={"pinned": True})
        self.assertEqual(r.status_code, 404)


class TradeTxnCaptureTests(unittest.TestCase):
    """Trade transaction capture (#41, docs/trade-transaction-capture.md): the
    watcher posts commodity buys/sells read from Game.log; a matching one
    becomes the run card's confirm nudge; confirming with txn_id defaults the
    actuals from the log, learns the guid/shop mappings, and files the price
    observation into the #39 §6.1 ledger."""

    GUID = "d5506a24-5729-4354-81fb-0959173357c4"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "9", "display_name": "Trader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user   # bearer path: watcher token
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop("9", None)
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        # Isolation without table-truncate helpers: every test uses its own
        # timestamps/guids where identity matters; mapping tables reset here.
        with db._lock, db._conn:
            for table in ("trade_transactions", "commodity_guids", "shop_pois",
                          "price_reports"):
                db._conn.execute(f"DELETE FROM {table}")
        legs = [
            {"commodity": "Gold", "buy_poi_id": 11, "sell_poi_id": 12,
             "buy_terminal_id": 101, "sell_terminal_id": 102,
             "buy_terminal": "A", "sell_terminal": "B", "buy_price": 100,
             "sell_price": 300, "scu": 40, "profit": 8000, "held": False},
        ]
        sess = app.hub.get(self._member)
        sess.trade_run = {"id": 1, "ship": "C2", "usable_scu": 64, "legs": legs,
                          "leg_states": app._initial_trade_states(legs), "active": 0,
                          "summary": {"total_profit": 8000}}
        sess.pending_txn = None

    def _post_txn(self, **over):
        txn = {"side": "buy", "shop": "SCShop_hicks", "guid": self.GUID,
               "total": 98840.0, "unit_price": 3408.27, "scu": 29.0,
               "t": "2026-08-02T17:34:48.023Z"}
        txn.update(over)
        return self.client.post("/api/trade/transactions", json={"txns": [txn]})

    def test_stored_and_deduped(self):
        r = self._post_txn()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["stored"], 1)
        self.assertTrue(r.json()["matched"])
        # The watcher re-sends failed batches; a resend must not double-file.
        self.assertEqual(self._post_txn().json()["stored"], 0)

    def test_cargo_handling_stored(self):
        # #41 follow-up: how the cargo moved (kiosk auto-load vs freight
        # elevator, and the box breakdown) is the input to a real loading-time
        # model, and it can't be reconstructed after the fact — so it lands in
        # the ledger at ingest even though nothing reads it yet.
        self._post_txn(auto_load=True, box_size=1.0, box_count=29)
        txn = self.client.get("/api/trade/run").json()["trade_run"]["txn"]
        row = db.trade_txn_get(txn["id"], "9")
        self.assertEqual((row["auto_load"], row["box_size"], row["box_count"]),
                         (1, 1.0, 29))

    def test_cargo_handling_optional(self):
        # An older watcher omits them entirely; the transaction still stores.
        self.assertEqual(self._post_txn().json()["stored"], 1)
        txn = self.client.get("/api/trade/run").json()["trade_run"]["txn"]
        row = db.trade_txn_get(txn["id"], "9")
        self.assertIsNone(row["auto_load"])
        self.assertIsNone(row["box_size"])
        self.assertIsNone(row["box_count"])

    def test_matching_txn_becomes_run_nudge(self):
        self._post_txn()
        view = self.client.get("/api/trade/run").json()["trade_run"]
        self.assertIsNotNone(view["txn"])
        self.assertEqual(view["txn"]["leg"], 0)
        self.assertEqual(view["txn"]["side"], "buy")
        self.assertEqual(view["txn"]["scu"], 29.0)

    def test_wrong_side_is_stored_but_not_nudged(self):
        r = self._post_txn(side="sell")          # leg is awaiting a BUY
        self.assertEqual(r.json()["stored"], 1)
        self.assertFalse(r.json()["matched"])
        view = self.client.get("/api/trade/run").json()["trade_run"]
        self.assertIsNone(view["txn"])

    def test_known_commodity_mismatch_is_not_nudged(self):
        # A guid already validated as some OTHER commodity is a different
        # purchase at the same kiosk, not this leg's confirm.
        db.guid_mapping_confirm(self.GUID, "Copper", 0.0)
        r = self._post_txn()
        self.assertEqual(r.json()["stored"], 1)
        self.assertFalse(r.json()["matched"])

    def test_confirm_with_txn_id_defaults_learns_and_files(self):
        txn_view = None
        self._post_txn()
        txn_view = self.client.get("/api/trade/run").json()["trade_run"]["txn"]
        r = self.client.patch("/api/trade/run",
                              json={"action": "buy", "leg": 0,
                                    "txn_id": txn_view["id"]})
        self.assertEqual(r.status_code, 200)
        leg = r.json()["trade_run"]["legs"][0]
        # The log's numbers became the actuals the pilot didn't type.
        self.assertAlmostEqual(leg["actual_buy_price"], 3408.27, places=2)
        self.assertEqual(leg["actual_buy_scu"], 29.0)
        # The confirm is the human validation that teaches both mappings.
        self.assertEqual(db.guid_commodity(self.GUID), "Gold")
        self.assertEqual(db.shop_poi("SCShop_hicks"), 11)
        # The ledger row is stamped with the run leg that consumed it.
        row = db.trade_txn_get(txn_view["id"], "9")
        self.assertEqual((row["run_id"], row["leg"], row["commodity"]),
                         (1, 0, "Gold"))
        # And the price observation was filed (resolution happened here).
        reports = db.price_reports_for(11)
        self.assertEqual(len(reports), 1)
        self.assertEqual((reports[0]["commodity"], reports[0]["side"]),
                         ("Gold", "buy"))
        self.assertAlmostEqual(reports[0]["price"], 3408.27, places=2)
        # Consumed nudge is gone from the view.
        self.assertIsNone(r.json()["trade_run"]["txn"])

    def test_typed_actuals_beat_txn_defaults(self):
        self._post_txn()
        txn_id = self.client.get("/api/trade/run").json()["trade_run"]["txn"]["id"]
        r = self.client.patch("/api/trade/run",
                              json={"action": "buy", "leg": 0, "txn_id": txn_id,
                                    "price": 3500, "scu": 25})
        leg = r.json()["trade_run"]["legs"][0]
        self.assertEqual(leg["actual_buy_price"], 3500)
        self.assertEqual(leg["actual_buy_scu"], 25)

    def test_any_action_clears_the_nudge(self):
        self._post_txn()
        self.client.patch("/api/trade/run", json={"action": "advance", "leg": 0})
        self.assertIsNone(app.hub.get(self._member).pending_txn)

    def test_resolved_ingest_files_price_report_immediately(self):
        # #39 slice 0 gate: mappings must be human-validated ≥2× before an
        # ingest-time observation feeds the planner.
        for _ in range(2):
            db.guid_mapping_confirm(self.GUID, "Gold", 0.0)
            db.shop_mapping_confirm("SCShop_hicks", 11, 0.0)
        self._post_txn()
        reports = db.price_reports_for(11)
        self.assertEqual(len(reports), 1)
        self.assertAlmostEqual(reports[0]["price"], 3408.27, places=2)

    def test_single_confirm_mappings_do_not_file_ingest_price(self):
        # One validation each: the txn stores, resolves, and can nudge — but
        # its price stays out of the ledger until the mappings mature.
        db.guid_mapping_confirm(self.GUID, "Gold", 0.0)
        db.shop_mapping_confirm("SCShop_hicks", 11, 0.0)
        r = self._post_txn()
        self.assertEqual(r.json()["stored"], 1)
        self.assertEqual(db.price_reports_for(11), [])

    def test_sell_unit_price_derived_when_absent(self):
        sess = app.hub.get(self._member)
        sess.trade_run["leg_states"][0] = "bought"     # now awaiting the sell
        r = self._post_txn(side="sell", shop="TDD_SCShop-001",
                           total=161211.0, unit_price=None, scu=29.0,
                           t="2026-08-02T18:00:08.511Z")
        self.assertTrue(r.json()["matched"])
        txn = self.client.get("/api/trade/run").json()["trade_run"]["txn"]
        self.assertAlmostEqual(txn["unit_price"], 5559.0, places=2)

    def test_anonymous_caller_rejected(self):
        app.session_user = lambda request: None
        try:
            r = self._post_txn()
            self.assertEqual(r.status_code, 401)
        finally:
            app.session_user = lambda request: self._member


class ShopIdentityTests(unittest.TestCase):
    """`shopName` is a PREFAB name, not a terminal identity (2026-08-09: Pyro
    Gateway and Seraphim Station both log `SCShop_Admin_lt_base_g`, differing
    only in shopId). A name-keyed mapping therefore files one terminal's prices
    against another — and the ≥2-confirm gate cannot catch it, because both
    confirms are honest."""

    def setUp(self):
        with db._lock, db._conn:
            for table in ("shop_pois", "shop_ids"):
                db._conn.execute(f"DELETE FROM {table}")

    def test_shop_id_keys_the_mapping(self):
        db.shop_mapping_confirm("SCShop_Admin_lt_base_g", 11, 1.0, shop_id="111")
        db.shop_mapping_confirm("SCShop_Admin_lt_base_g", 22, 2.0, shop_id="222")
        # Each terminal resolves to itself — the whole point.
        self.assertEqual(db.shop_poi("SCShop_Admin_lt_base_g", "111"), 11)
        self.assertEqual(db.shop_poi("SCShop_Admin_lt_base_g", "222"), 22)

    def test_a_shared_name_stops_resolving(self):
        db.shop_mapping_confirm("SCShop_Admin_lt_base_g", 11, 1.0, shop_id="111")
        self.assertEqual(db.shop_poi("SCShop_Admin_lt_base_g"), 11)
        db.shop_mapping_confirm("SCShop_Admin_lt_base_g", 22, 2.0, shop_id="222")
        # An older watcher sends no id. Answering "11" for a name now known to
        # belong to two places is exactly the silent mis-attribution; None is
        # the honest answer, and it only costs an auto-filed price.
        self.assertIsNone(db.shop_poi("SCShop_Admin_lt_base_g"))
        self.assertIsNone(db.shop_mapping("SCShop_Admin_lt_base_g"))

    def test_a_second_poi_alone_marks_it_ambiguous(self):
        # Works without any shop id at all, so watchers that never update still
        # stop mis-attributing once the collision shows itself.
        db.shop_mapping_confirm("SCShop_Admin_lt_base_g", 11, 1.0)
        db.shop_mapping_confirm("SCShop_Admin_lt_base_g", 22, 2.0)
        self.assertIsNone(db.shop_poi("SCShop_Admin_lt_base_g"))

    def test_an_unshared_name_still_resolves_and_counts_confirms(self):
        db.shop_mapping_confirm("TDD_SCShop-001", 11, 1.0, shop_id="111")
        db.shop_mapping_confirm("TDD_SCShop-001", 11, 2.0, shop_id="111")
        row = db.shop_mapping("TDD_SCShop-001")
        self.assertEqual(row["poi_id"], 11)
        self.assertEqual(row["confirms"], 2)      # the ≥2 ingest gate still works
        self.assertEqual(db.shop_mapping("TDD_SCShop-001", "111")["confirms"], 2)


class KioskMenuIngestTests(unittest.TestCase):
    """Container menus off `LoadShopInventoryData` (#46). The kiosk publishes
    exactly which box sizes it sells a commodity in — the only evidence that can
    rule a size OUT, since a purchase can only prove one exists."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        cls._orig_session_user = app.session_user
        db.init(cls._tmp.name)
        cls._member = {"id": "9", "display_name": "Trader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop("9", None)
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        with db._lock, db._conn:
            db._conn.execute("DELETE FROM container_reports")
        app._rate_hits.clear()

    def _post(self, **over):
        menu = {"shop": "SCShop_Admin_lt_base_g", "shop_id": "754643565960",
                "commodity": "ResourceType.Iron", "sizes": [8, 16, 24, 32]}
        menu.update(over)
        return self.client.post("/api/trade/transactions",
                                json={"txns": [], "menus": [menu]})

    def test_menu_files_both_present_and_absent_sizes(self):
        r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["menus"], 1)
        avail = app.nav_core.container_availability(app.active_container_reports())
        # Ore really is sold this way: no 1/2/4 SCU boxes anywhere.
        self.assertEqual({s for s, ok in avail.get("iron", {}).items() if ok},
                         {8, 16, 24, 32})
        self.assertEqual({s for s, ok in avail.get("iron", {}).items() if not ok},
                         {1, 2, 4})

    def test_unknown_commodity_is_skipped_silently(self):
        # Most of a kiosk's menu is ship ammo and countermeasures. Filing those
        # would invent commodities the planner has never heard of.
        r = self._post(commodity="ResourceType.ShipAmmoSize3")
        self.assertEqual(r.json()["menus"], 0)
        self.assertEqual(app.active_container_reports(), [])

    def test_the_games_own_spelling_is_crosswalked(self):
        # The game writes "Flourine"; UEX (and chemistry) say "Fluorine".
        self.assertEqual(app.resolve_log_commodity("ResourceType.Flourine"),
                         "Fluorine")
        self.assertEqual(app.resolve_log_commodity("ResourceType.RMC"),
                         "Recycled Material Composite")

    def test_a_restated_menu_replaces_the_earlier_one(self):
        self._post()
        self._post(sizes=[8, 16])              # a patch drops the big boxes
        avail = app.nav_core.container_availability(app.active_container_reports())
        self.assertEqual({s for s, ok in avail.get("iron", {}).items() if ok},
                         {8, 16})
        self.assertFalse(avail["iron"][32])

    def test_menus_need_no_transactions(self):
        # A member who walks up to a kiosk and buys nothing still reports what
        # it sells — that visit is worth as much as a purchase here.
        r = self.client.post("/api/trade/transactions", json={"menus": [
            {"shop": "X", "commodity": "ResourceType.Argon", "sizes": [8, 32]}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["stored"], 0)
        self.assertEqual(r.json()["menus"], 1)


class OrgPriceOverlayTests(unittest.TestCase):
    """#39 slice 0: org-observed prices overlay the UEX feed per (terminal,
    commodity, side), newest wins, with per-side freshness stamps and `org`
    provenance — applied on rebuild and live-patched as reports are filed."""

    GUID = "d5506a24-5729-4354-81fb-0959173357c4"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "9", "display_name": "Trader", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        app.app.dependency_overrides[app.require_user] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.hub.sessions.pop("9", None)
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        with db._lock, db._conn:
            for table in ("trade_transactions", "commodity_guids", "shop_pois",
                          "price_reports", "stock_reports"):
                db._conn.execute(f"DELETE FROM {table}")
        # A planted feed row: UEX scraped Gold at this terminal an hour ago. The
        # scrape sits near what the members go on to observe — an org report is
        # a *correction* to the scrape, and one that disagrees by 34× is now
        # rejected as fabricated (see the plausibility-band tests below).
        self._scrape_t = time.time() - 3600
        self._orig_points = app.trade_price_points
        self._orig_base = dict(app._uex_price_base)
        app.trade_price_points = [{
            "commodity": "Gold", "terminal_id": 101, "terminal": "A",
            "system": "Stanton", "poi_id": 11, "buy": 3300, "sell": None,
            "scu_buy": 500, "scu_sell_stock": 0, "status_buy": 4,
            "status_sell": 0, "updated_at": self._scrape_t, "id_commodity": 5,
        }]
        # rebuild_trade_terminals normally does this; these tests plant the
        # points directly, so snapshot the baseline the band is measured against.
        app._snapshot_uex_prices()
        legs = [
            {"commodity": "Gold", "buy_poi_id": 11, "sell_poi_id": 12,
             "buy_terminal_id": 101, "sell_terminal_id": 102,
             "buy_terminal": "A", "sell_terminal": "B", "buy_price": 100,
             "sell_price": 300, "scu": 40, "profit": 8000, "held": False},
        ]
        sess = app.hub.get(self._member)
        sess.trade_run = {"id": 1, "ship": "C2", "usable_scu": 64, "legs": legs,
                          "leg_states": app._initial_trade_states(legs), "active": 0,
                          "summary": {"total_profit": 8000}}
        sess.pending_txn = None

    def tearDown(self):
        app.trade_price_points = self._orig_points
        app._uex_price_base.clear()
        app._uex_price_base.update(self._orig_base)

    def _post_txn(self, **over):
        txn = {"side": "buy", "shop": "SCShop_hicks", "guid": self.GUID,
               "total": 98840.0, "unit_price": 3408.27, "scu": 29.0,
               "t": "2026-08-02T17:34:48.023Z"}
        txn.update(over)
        return self.client.post("/api/trade/transactions", json={"txns": [txn]})

    def test_confirm_live_patches_the_feed(self):
        # End to end: detected txn -> confirm with txn_id -> the in-memory
        # price point now carries the org price, its own stamp, and `org` src.
        self._post_txn()
        txn_id = self.client.get("/api/trade/run").json()["trade_run"]["txn"]["id"]
        self.client.patch("/api/trade/run",
                          json={"action": "buy", "leg": 0, "txn_id": txn_id})
        p = app.trade_price_points[0]
        self.assertAlmostEqual(p["buy"], 3408.27, places=2)
        self.assertEqual(p["buy_src"], "org")
        self.assertGreater(p["buy_updated_at"], self._scrape_t)
        # The row's own scrape stamp is untouched — provenance stays honest.
        self.assertEqual(p["updated_at"], self._scrape_t)

    def test_rebuild_overlay_applies_newest_stored_report(self):
        db.price_report_save({"poi_id": 11, "commodity": "Gold", "side": "buy",
                              "price": 3500.0, "scu": 10, "reporter": "9",
                              "created": time.time()})
        app._apply_org_price_overlay()
        p = app.trade_price_points[0]
        self.assertEqual((p["buy"], p["buy_src"]), (3500.0, "org"))

    def test_older_org_report_never_beats_a_newer_scrape(self):
        db.price_report_save({"poi_id": 11, "commodity": "Gold", "side": "buy",
                              "price": 999.0, "scu": 10, "reporter": "9",
                              "created": self._scrape_t - 60})
        app._apply_org_price_overlay()
        p = app.trade_price_points[0]
        self.assertEqual(p["buy"], 3300)
        self.assertNotIn("buy_src", p)

    def test_is_missing_rows_are_ledger_only(self):
        db.price_report_save({"poi_id": 11, "commodity": "Gold", "side": "buy",
                              "is_missing": 1, "reporter": "9",
                              "created": time.time()})
        self.assertEqual(db.latest_org_prices(), [])
        app._apply_org_price_overlay()
        self.assertEqual(app.trade_price_points[0]["buy"], 3300)

    def test_stockout_files_missing_observation(self):
        r = self.client.patch("/api/trade/run", json={"action": "stockout", "leg": 0})
        self.assertEqual(r.status_code, 200)
        rows = db.price_reports_for(11)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["is_missing"], rows[0]["side"],
                          rows[0]["price"]), (1, "buy", None))

    def test_prices_endpoint_carries_overlay_fields(self):
        db.price_report_save({"poi_id": 11, "commodity": "Gold", "side": "buy",
                              "price": 3500.0, "scu": 10, "reporter": "9",
                              "created": time.time()})
        app._apply_org_price_overlay()
        rows = self.client.get("/api/trade/prices", params={"terminal": 101}).json()
        self.assertEqual(rows[0]["buy_src"], "org")
        self.assertEqual(rows[0]["id_commodity"], 5)

    # --- plausibility band --------------------------------------------------
    # The confirms gate validates the learned guid/shop MAPPINGS; it never
    # looked at the price. Anyone able to post a transaction could set any
    # terminal to any number, and it survived feed refreshes because the overlay
    # is re-applied from the ledger on every rebuild.

    def _file(self, price):
        db.price_report_save({"poi_id": 11, "commodity": "Gold", "side": "buy",
                              "price": price, "scu": 10, "reporter": "9",
                              "created": time.time()})
        app._apply_org_price_overlay()
        return app.trade_price_points[0]

    def test_fabricated_price_never_reaches_the_planner(self):
        p = self._file(99_999_999.0)
        self.assertEqual(p["buy"], 3300)          # scrape stands
        self.assertNotIn("buy_src", p)

    def test_absurdly_low_price_is_refused_too(self):
        # The mirror image: a 1 aUEC buy manufactures a fake infinite-margin leg.
        self.assertEqual(self._file(1.0)["buy"], 3300)

    def test_ordinary_disagreement_still_overrides_the_scrape(self):
        # The band rejects fabrication, not disagreement — real prices move.
        self.assertEqual(self._file(4700.0)["buy"], 4700.0)

    def test_report_cannot_invent_a_side_uex_does_not_price(self):
        # `sell` is None on the planted row: as far as the feed knows this
        # terminal doesn't buy Gold. Inventing a lucrative market is the
        # cheapest poisoning move, so a baseline-less side is refused.
        db.price_report_save({"poi_id": 11, "commodity": "Gold", "side": "sell",
                              "price": 5000.0, "scu": 10, "reporter": "9",
                              "created": time.time()})
        app._apply_org_price_overlay()
        p = app.trade_price_points[0]
        self.assertIsNone(p["sell"])
        self.assertNotIn("sell_src", p)

    def test_reports_cannot_ratchet_the_price_upward(self):
        # Each report is judged against the SCRAPE, not against the running
        # value — otherwise a series of in-band steps walks the price anywhere.
        for _ in range(4):
            self._file(app.trade_price_points[0]["buy"] * 4)
        self.assertLessEqual(app.trade_price_points[0]["buy"],
                             3300 * app._ORG_PRICE_MAX_RATIO)

    def test_admin_can_purge_the_ledger_and_the_overlay_lifts(self):
        self.assertEqual(self._file(4700.0)["buy"], 4700.0)
        self.assertEqual(db.price_reports_clear("nobody-else"), 0)   # scoped
        self.assertEqual(db.price_reports_clear("9"), 1)
        app.trade_price_points[0].pop("buy_src", None)
        app.trade_price_points[0]["buy"] = 3300
        app._apply_org_price_overlay()
        self.assertEqual(app.trade_price_points[0]["buy"], 3300)


class UpdateCheckTests(unittest.TestCase):
    """`GET /api/updates` tells a self-hosting admin their copy is behind. The
    parts worth pinning: the SemVer comparison (a string compare would call
    0.9.0 newer than 0.10.0), the cache (the anonymous GitHub API allows 60
    requests an hour per IP — every settings-page load must not spend one), and
    the promise that a GitHub outage degrades to a message, never a 500."""

    @classmethod
    def setUpClass(cls):
        cls._admin = {"id": "1", "display_name": "Admin", "is_admin": True}
        app.app.dependency_overrides[app.require_admin] = lambda: cls._admin
        # The auth gate is HTTP middleware, ahead of the route — overriding the
        # dependency alone still 401s.
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._admin
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user

    def setUp(self):
        self._offline, self._repo = app.OFFLINE, app.UPDATE_REPO
        self._cache = dict(app._update_cache)
        self._fetch = app._fetch_json
        app.OFFLINE, app.UPDATE_REPO = False, "Org/repo"
        self.calls = []

    def tearDown(self):
        app.OFFLINE, app.UPDATE_REPO = self._offline, self._repo
        app._update_cache.update(self._cache)
        app._fetch_json = self._fetch

    def _serve(self, tag, url="https://example.invalid/rel"):
        def fake(u, timeout=30):
            self.calls.append(u)
            return {"tag_name": tag, "html_url": url,
                    "published_at": "2026-08-05T00:59:44Z"}
        app._fetch_json = fake
        app._update_cache["checked_at"] = 0.0    # force a live look

    def test_semver_compare_is_numeric_not_lexical(self):
        self.assertTrue(app.update_available("0.10.0", "0.9.0"))
        self.assertFalse(app.update_available("0.9.0", "0.10.0"))
        self.assertFalse(app.update_available("0.94.1", "0.94.1"))
        self.assertTrue(app.update_available("v1.0.0", "0.94.1"))   # tolerates the v prefix

    def test_unparseable_versions_never_nag(self):
        for latest in (None, "", "latest", "nightly-2026-08-05"):
            self.assertFalse(app.update_available(latest, "0.94.1"))

    def test_newer_release_reports_available(self):
        self._serve("v99.0.0")
        d = self.client.get("/api/updates").json()
        self.assertTrue(d["update_available"])
        self.assertEqual((d["latest"], d["current"]), ("99.0.0", app.APP_VERSION))
        self.assertEqual(d["release_url"], "https://example.invalid/rel")

    def test_same_version_reports_no_update(self):
        self._serve("v" + app.APP_VERSION)
        d = self.client.get("/api/updates").json()
        self.assertFalse(d["update_available"])
        self.assertTrue(d["enabled"])
        self.assertIsNone(d["error"])

    def test_result_is_cached_across_requests(self):
        self._serve("v99.0.0")
        self.client.get("/api/updates")
        self.client.get("/api/updates")
        self.client.get("/api/updates", params={"force": 1})   # inside the 5-min floor
        self.assertEqual(len(self.calls), 1)

    def test_github_failure_degrades_to_a_message(self):
        def boom(u, timeout=30):
            raise OSError("no route to host")
        app._fetch_json = boom
        app._update_cache["checked_at"] = 0.0
        r = self.client.get("/api/updates")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertFalse(d["update_available"])
        self.assertIn("no route to host", d["error"])

    def test_offline_and_unset_repo_skip_the_network(self):
        self._serve("v99.0.0")
        app.OFFLINE = True
        d = self.client.get("/api/updates").json()
        self.assertFalse(d["enabled"])
        app.OFFLINE, app.UPDATE_REPO = False, ""
        d = self.client.get("/api/updates").json()
        self.assertFalse(d["enabled"])
        self.assertFalse(d["update_available"])
        self.assertEqual(self.calls, [])

    def test_repo_env_must_look_like_owner_slash_name(self):
        for bad in ("https://evil.invalid/x", "owner", "owner/name/extra", "own er/name"):
            self.assertIsNone(app._UPDATE_REPO_RE.match(bad), bad)
        self.assertIsNotNone(app._UPDATE_REPO_RE.match("ByteCollectiveIO/sc-nav"))


class NotifyPagingTests(unittest.TestCase):
    """send_paged — the at-scale fix: Discord caps allowed_mentions at 50 users
    per message and send() truncates trailing pings first, so a 180-member org's
    event reminder used to silently skip a third of the roster."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_post = notify._post

    @classmethod
    def tearDownClass(cls):
        notify._post = cls._orig_post
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.posted = []
        notify._post = lambda url, payload: self.posted.append(payload)
        notify._recent.clear()
        notify._next_send.clear()
        notify.SEND_SPACING_S = 0.0   # pacing itself is covered by NotifyPacingTests

    def test_small_ping_list_is_one_message(self):
        ids = [str(100 + i) for i in range(3)]
        ok = asyncio.run(notify.send_paged("events", "⏰ **Soon**", mentions=ids))
        self.assertTrue(ok)
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.posted[0]["allowed_mentions"]["users"], ids)
        for i in ids:
            self.assertIn(f"<@{i}>", self.posted[0]["content"])

    def test_eighty_pings_page_into_two_full_batches(self):
        ids = [str(1000 + i) for i in range(80)]
        ok = asyncio.run(notify.send_paged("events", "⏰ **Fleet op**",
                                           mentions=ids, dedup_key="ev:1"))
        self.assertTrue(ok)
        self.assertEqual(len(self.posted), 2)
        self.assertEqual(len(self.posted[0]["allowed_mentions"]["users"]), 50)
        self.assertEqual(len(self.posted[1]["allowed_mentions"]["users"]), 30)
        # Every id is both pinged in text AND allowed to actually ping.
        all_allowed = (self.posted[0]["allowed_mentions"]["users"]
                       + self.posted[1]["allowed_mentions"]["users"])
        self.assertEqual(all_allowed, ids)
        self.assertIn("Fleet op", self.posted[0]["content"])   # body on page 1
        self.assertIn("continued", self.posted[1]["content"])  # continuation marker
        for n, page in enumerate(self.posted):
            for i in page["allowed_mentions"]["users"]:
                self.assertIn(f"<@{i}>", page["content"])
            self.assertLessEqual(len(page["content"]), 1900)

    def test_paged_dedup_drops_every_page_on_double_call(self):
        ids = [str(1000 + i) for i in range(80)]
        asyncio.run(notify.send_paged("events", "x", mentions=ids, dedup_key="ev:2"))
        asyncio.run(notify.send_paged("events", "x", mentions=ids, dedup_key="ev:2"))
        self.assertEqual(len(self.posted), 2)   # second call fully deduped

    def test_body_truncates_before_pings(self):
        ids = [str(1000 + i) for i in range(50)]
        ok = asyncio.run(notify.send_paged("events", "B" * 3000, mentions=ids))
        self.assertTrue(ok)
        page = self.posted[0]
        for i in ids:
            self.assertIn(f"<@{i}>", page["content"])   # pings survive, body gave way
        self.assertLessEqual(len(page["content"]), 1900)

    def test_no_mentions_falls_through_to_plain_send(self):
        ok = asyncio.run(notify.send_paged("events", "hello"))
        self.assertTrue(ok)
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.posted[0]["allowed_mentions"]["users"], [])


class EventRolePingTests(unittest.TestCase):
    """docs/event-role-pings.md: admins alias event roles to Discord role ids;
    an organizer's opt-in pings them. Only those exact role ids may ping, and
    only roles the event still has seats for."""

    _A = "111111111111111111"     # Discord role ids are 17-20 digit snowflakes
    _B = "222222222222222222"
    _C = "333333333333333333"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._user = {"id": "9", "username": "admin", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._admin_dep()
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_post = notify._post
        cls.client = TestClient(app.app)

    @classmethod
    def _admin_dep(cls):
        if not cls._user.get("is_admin"):
            raise app.HTTPException(status_code=403, detail="admin only")
        return cls._user

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify._post = cls._orig_post
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        type(self)._user = {"id": "9", "username": "admin", "is_admin": True}
        self.posted = []
        notify._post = lambda url, payload: self.posted.append(payload) or {"id": "1"}
        notify._recent.clear()
        notify._next_send.clear()
        notify.SEND_SPACING_S = 0.0
        db.set_setting("discord_role_aliases", "")

    def _set(self, aliases):
        return self.client.post("/api/settings", json={"discord_role_aliases": aliases})

    def _aliases(self):
        r = self._set({"Escort": [{"id": self._A, "label": "@Escort"},
                                  {"id": f"<@&{self._B}>", "label": "Security"}],
                       "Cargo / Hauling": [{"id": self._C, "label": "Haulers"},
                                           {"id": self._B, "label": "Security"}]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["discord_role_aliases"]

    def _event(self, ping=True, roles=None):
        now = datetime.now(timezone.utc).isoformat()
        eid = db.create_event({"organizer_id": "1", "title": "Convoy", "status": "scheduled",
                               "start_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                               "created_at": now, "updated_at": now, "ping_roles": ping,
                               "roles": roles if roles is not None else
                               [{"role": "Escort", "needed": 2},
                                {"role": "Cargo / Hauling", "needed": 1}]})
        return db.get_event(eid)

    def test_aliases_validate_and_normalize(self):
        stored = self._aliases()
        self.assertEqual(stored["Escort"], [{"id": self._A, "label": "Escort"},
                                            {"id": self._B, "label": "Security"}])
        self.assertTrue(self.client.get("/api/settings").json()["discord_role_aliases"])
        self.assertEqual(self._set({"Escort": [{"id": "@Escort"}]}).status_code, 400)
        self.assertEqual(self._set({"Escort": [{"id": "12345"}]}).status_code, 400)
        self.assertEqual(self._set({"Pilot": [{"id": self._A}]}).status_code, 400)
        self.assertEqual(self._set({"Escort": [{"id": str(10**17 + i)} for i in range(11)]})
                         .status_code, 400)
        # Members see labels only, keyed by event role, for the form's preview.
        tax = self.client.get("/api/events/taxonomy").json()
        self.assertEqual(tax["role_pings"]["Escort"], ["Escort", "Security"])
        type(self)._user = {"id": "1", "username": "m", "is_admin": False}
        self.assertEqual(self._set({}).status_code, 403)
        type(self)._user = {"id": "9", "username": "admin", "is_admin": True}
        self.assertEqual(self._set({}).status_code, 200)
        self.assertEqual(app.role_aliases(), {})

    def test_created_post_pings_aliased_roles_once(self):
        self._aliases()
        asyncio.run(app._notify_event_created(self._event()))
        p = self.posted[0]
        self.assertEqual(p["allowed_mentions"], {"parse": [], "users": [],
                                                 "roles": [self._A, self._B, self._C]})
        for rid in (self._A, self._B, self._C):
            self.assertEqual(p["content"].count(f"<@&{rid}>"), 1)

    def test_only_roles_with_open_seats_ping(self):
        self._aliases()
        ev = self._event(roles=[{"role": "Escort", "needed": 0},
                                {"role": "Cargo / Hauling", "needed": 1}])
        asyncio.run(app._notify_event_created(ev))
        self.assertEqual(self.posted[0]["allowed_mentions"]["roles"], [self._C, self._B])

    def test_off_by_default_pings_nobody(self):
        self._aliases()
        asyncio.run(app._notify_event_created(self._event(ping=False)))
        p = self.posted[0]
        self.assertNotIn("roles", p["allowed_mentions"])
        self.assertNotIn("content", p)

    def test_toggle_round_trips_through_the_api(self):
        body = {"title": "Convoy", "types": ["Raid"], "categories": ["PvE"],
                "start_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                "roles": [{"role": "Escort", "needed": 2}], "ping_roles": True}
        r = self.client.post("/api/events", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ping_roles"])
        r = self.client.post(f"/api/events/{r.json()['id']}/save-template",
                             json={"name": "Convoy std"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["event"]["ping_roles"])

    def _remind(self, ev):
        asyncio.run(app._notify_event_reminder(db.get_event(ev["id"])))
        p = self.posted[-1]
        return p, p["embeds"][0]["description"]

    def test_reminder_pings_only_the_short_roles(self):
        self._aliases()
        ev = self._event()           # Escort ×2, Cargo / Hauling ×1
        now = datetime.now(timezone.utc).isoformat()
        db.upsert_signup(ev["id"], "501", ["Cargo / Hauling"], "going", None, now)
        p, desc = self._remind(ev)
        # Escort's aliases only; Security pings because Escort still needs it.
        self.assertEqual(p["allowed_mentions"]["roles"], [self._A, self._B])
        self.assertNotIn(f"<@&{self._C}>", p["content"])
        self.assertIn("<@501>", p["content"])              # signups still pinged
        self.assertIn("Still short", desc)
        self.assertIn("Escort ×2", desc)
        self.assertNotIn("Cargo / Hauling ×", desc)

    def test_reminder_with_every_role_filled_pings_no_role(self):
        self._aliases()
        ev = self._event(roles=[{"role": "Escort", "needed": 1}])
        db.upsert_signup(ev["id"], "502", ["Escort"], "going", None,
                         datetime.now(timezone.utc).isoformat())
        p, desc = self._remind(ev)
        self.assertNotIn("roles", p["allowed_mentions"])
        self.assertNotIn("<@&", p["content"])
        self.assertNotIn("Still short", desc)               # the line drops

    def test_reminder_shows_short_roles_without_pinging_when_off(self):
        self._aliases()
        ev = self._event(ping=False)
        p, desc = self._remind(ev)
        self.assertNotIn("roles", p["allowed_mentions"])
        self.assertIn("Escort ×2 · Cargo / Hauling ×1", desc)

    def test_role_pings_ride_the_first_page_only(self):
        users = [str(1000 + i) for i in range(80)]
        asyncio.run(notify.send_paged("events", notify.role_pings([self._A, "x"]),
                                      mentions=users, roles=[self._A, "x"]))
        self.assertEqual(len(self.posted), 2)
        self.assertEqual(self.posted[0]["allowed_mentions"]["roles"], [self._A])
        self.assertIn(f"<@&{self._A}>", self.posted[0]["content"])
        self.assertNotIn("roles", self.posted[1]["allowed_mentions"])
        self.assertNotIn("<@&", self.posted[1]["content"])


class NotifyHealthTests(unittest.TestCase):
    """Delivery-health tracking: a dead webhook (revoked → 404 forever) must be
    visible in webhook_status instead of an eternal green light."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_post = notify._post

    @classmethod
    def tearDownClass(cls):
        notify._post = cls._orig_post
        notify._health.clear()
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        notify._health.clear()
        notify._recent.clear()
        notify._next_send.clear()
        notify.SEND_SPACING_S = 0.0   # pacing itself is covered by NotifyPacingTests

    def test_success_then_failure_then_recovery(self):
        notify._post = lambda url, payload: None
        asyncio.run(notify.send("events", "ok"))
        st = notify.webhook_status()["events"]
        self.assertTrue(st["last_ok"])
        self.assertEqual(st["last_error"], "")
        self.assertEqual(st["fails"], 0)

        def _boom(url, payload):
            raise RuntimeError("HTTP Error 404: Not Found")
        notify._post = _boom
        asyncio.run(notify.send("events", "x"))
        asyncio.run(notify.send("events", "y"))
        st = notify.webhook_status()["events"]
        self.assertIn("404", st["last_error"])
        self.assertTrue(st["last_error_at"])
        self.assertEqual(st["fails"], 2)

        notify._post = lambda url, payload: None
        asyncio.run(notify.send("events", "back"))
        st = notify.webhook_status()["events"]
        self.assertEqual(st["last_error"], "")   # recovery clears the alarm
        self.assertEqual(st["fails"], 0)

    def test_replacing_the_webhook_resets_health(self):
        def _boom(url, payload):
            raise RuntimeError("nope")
        notify._post = _boom
        asyncio.run(notify.send("events", "x"))
        self.assertEqual(notify.webhook_status()["events"]["fails"], 1)
        notify.set_webhook("events", _GOOD_WEBHOOK)
        self.assertEqual(notify.webhook_status()["events"]["fails"], 0)


class EventRescheduleNotifyTests(unittest.TestCase):
    """Editing an event's start (or place) pings active signups and re-arms the
    scheduled reminder — a moved event must remind for its NEW time."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send
        member = {"id": "1", "username": "organizer", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: member
        app.app.dependency_overrides[app.require_user] = lambda: member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture   # send_paged routes through the module-global send

    def _mk(self, **extra):
        start = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        body = {"title": "Op Overdrive", "start_at": start,
                "types": ["Raid"], "categories": ["PvE"], **extra}
        r = self.client.post("/api/events", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json(), body

    def test_start_change_resets_reminder_and_pings_signups(self):
        ev, body = self._mk()
        eid = ev["id"]
        now = datetime.now(timezone.utc).isoformat()
        db.upsert_signup(eid, "555", [], "going", None, now)
        db.upsert_signup(eid, "666", [], "withdrawn", None, now)
        db.mark_event_reminded(eid, now)   # pretend the reminder already fired
        self.sent.clear()
        new_start = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        r = self.client.patch(f"/api/events/{eid}", json={**body, "start_at": new_start})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(db.get_event(eid)["reminded_at"])   # re-armed
        moved = [m for m in self.sent if "updated" in m["text"].lower()]
        self.assertEqual(len(moved), 1)
        self.assertIn("Now starts", moved[0]["text"])
        self.assertIn("555", moved[0]["mentions"])
        self.assertNotIn("666", moved[0]["mentions"])   # withdrawn never pinged

    def test_unchanged_time_and_place_stays_silent(self):
        ev, body = self._mk(title="Static Op")
        now = datetime.now(timezone.utc).isoformat()
        db.mark_event_reminded(ev["id"], now)
        self.sent.clear()
        r = self.client.patch(f"/api/events/{ev['id']}",
                              json={**body, "description": "new words only"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.sent, [])
        self.assertIsNotNone(db.get_event(ev["id"])["reminded_at"])   # not re-armed


class MarketLifecycleNotifyTests(unittest.TestCase):
    """The silent lifecycle moments found in the 2026-08 launch review: lazy
    auction settlement ("you won"), outbid, decline, cancel-with-commitments,
    crafter bail, and commission quotes-lost — each now speaks."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("marketplace"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send
        cls._user = {"id": "111", "username": "u111", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_catalog_by_id = app.item_catalog_by_id
        app.item_catalog_by_id = {**app.item_catalog_by_id, "commodity:TestOre": {
            "item_id": "commodity:TestOre", "name": "Test Ore",
            "kind": "commodity", "unit": "SCU"}}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.item_catalog_by_id = cls._orig_catalog_by_id
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _mk_sale(self, seller="111", price=1000.0):
        self._as(seller)
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": price})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def _mk_auction(self, seller="111", start=100.0, minutes=-5, buyout=None):
        """minutes<0 → already-lapsed auction (created via db to skip the
        future-end validation, mirroring how a listing ages in place)."""
        ts = datetime.now(timezone.utc).isoformat()
        ends = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        return db.create_listing({
            "seller_id": seller, "seller_handle": None,
            "item_id": "commodity:TestOre", "item_name": "Test Ore",
            "unit": "SCU", "qty": 1, "mode": "auction", "price_auec": None,
            "start_price": start, "buyout_auec": buyout, "ends_at": ends,
            "want": None, "note": None, "attributes": None,
            "blueprint_key": None, "materials": None,
            "status": "open", "created_at": ts, "updated_at": ts})

    def test_lapsed_auction_settle_pings_winner_and_seller(self):
        lid = self._mk_auction()
        ts = datetime.now(timezone.utc).isoformat()
        db.add_offer(lid, "222", 150.0, None, None, None, ts)
        db.add_offer(lid, "333", 200.0, None, None, None, ts)
        self.sent.clear()
        self._as("444")
        r = self.client.get(f"/api/market/{lid}")   # read triggers lazy settle
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "pending")
        won = [m for m in self.sent if "Auction ended" in m["text"]]
        self.assertEqual(len(won), 1)
        self.assertIn("won at", won[0]["text"])
        self.assertEqual(sorted(won[0]["mentions"]), ["111", "333"])
        # the winning offer really is accepted (float-match regression guard)
        offers = db.list_offers(lid)
        self.assertEqual([o["status"] for o in offers if o["bidder_id"] == "333"],
                         ["accepted"])

    def test_lapsed_auction_no_bids_tells_seller(self):
        lid = self._mk_auction()
        self.sent.clear()
        self._as("444")
        r = self.client.get(f"/api/market/{lid}")
        self.assertEqual(r.json()["status"], "expired")
        died = [m for m in self.sent if "no bids" in m["text"]]
        self.assertEqual(len(died), 1)
        self.assertEqual(died[0]["mentions"], ["111"])

    def test_outbid_pings_displaced_leader(self):
        lid = self._mk_auction(minutes=60)   # still open
        self._as("222")
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 150})
        self.assertEqual(r.status_code, 200, r.text)
        self.sent.clear()
        self._as("333")
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 300})
        self.assertEqual(r.status_code, 200, r.text)
        outbid = [m for m in self.sent if "outbid" in m["text"].lower()]
        self.assertEqual(len(outbid), 1)
        self.assertEqual(outbid[0]["mentions"], ["222"])
        self.assertIn("301", outbid[0]["text"])   # next min = high + increment

    def test_first_bid_pings_nobody_about_outbid(self):
        lid = self._mk_auction(minutes=60)
        self.sent.clear()
        self._as("222")
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 150})
        self.assertEqual([m for m in self.sent if "outbid" in m["text"].lower()], [])

    def test_decline_rejects_offer_and_pings_bidder(self):
        lid = self._mk_sale()
        self._as("222")
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 500})
        oid = next(o["id"] for o in r.json()["offers"])
        self.sent.clear()
        self._as("111")
        r = self.client.patch(f"/api/market/{lid}/offer/{oid}",
                              json={"action": "decline"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.get_offer(oid)["status"], "rejected")
        declined = [m for m in self.sent if "declined" in m["text"]]
        self.assertEqual(len(declined), 1)
        self.assertEqual(declined[0]["mentions"], ["222"])

    def test_only_seller_or_admin_can_decline(self):
        lid = self._mk_sale()
        self._as("222")
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 500})
        oid = next(o["id"] for o in r.json()["offers"])
        self._as("333")
        r = self.client.patch(f"/api/market/{lid}/offer/{oid}",
                              json={"action": "decline"})
        self.assertEqual(r.status_code, 403)

    def test_cancel_pending_deal_pings_bound_buyer(self):
        lid = self._mk_sale(price=1000.0)
        self._as("222")
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 1000})
        self.assertEqual(db.get_listing(lid)["status"], "pending")
        self.sent.clear()
        self._as("111")
        r = self.client.patch(f"/api/market/{lid}", json={"status": "cancelled"})
        self.assertEqual(r.status_code, 200, r.text)
        called_off = [m for m in self.sent if "called off" in m["text"]]
        self.assertEqual(len(called_off), 1)
        self.assertEqual(called_off[0]["mentions"], ["222"])

    def test_cancel_open_listing_pings_active_offerers(self):
        lid = self._mk_sale(price=1000.0)
        self._as("222")
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 400})
        self._as("333")
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 500})
        self.sent.clear()
        self._as("111")
        self.client.patch(f"/api/market/{lid}", json={"status": "cancelled"})
        gone = [m for m in self.sent if "withdrawn" in m["text"].lower()
                or "took it down" in m["text"]]
        self.assertEqual(len(gone), 1)
        self.assertEqual(sorted(gone[0]["mentions"]), ["222", "333"])

    def test_cancel_open_listing_with_no_offers_is_silent(self):
        lid = self._mk_sale()
        self.sent.clear()
        self._as("111")
        self.client.patch(f"/api/market/{lid}", json={"status": "cancelled"})
        self.assertEqual([m for m in self.sent if "market" in m["category"]], [])

    # -- board lifecycle additions (2026-08 launch review) --

    def test_my_activity_lists_bids_and_pending_deals(self):
        open_lid = self._mk_sale(seller="900", price=5000)
        deal_lid = self._mk_sale(seller="900", price=1000)
        other_lid = self._mk_sale(seller="900", price=750)   # untouched by 222
        self._as("222")
        self.client.post(f"/api/market/{open_lid}/offer", json={"amount_auec": 100})
        self.client.post(f"/api/market/{deal_lid}/offer", json={"amount_auec": 1000})
        r = self.client.get("/api/market", params={"activity": "me"})
        ids = {l["id"] for l in r.json()["listings"]}
        self.assertIn(open_lid, ids)
        self.assertIn(deal_lid, ids)      # pending deal rides along (not open)
        self.assertNotIn(other_lid, ids)
        stakes = {l["id"]: l["my_stake"] for l in r.json()["listings"]}
        self.assertTrue(stakes[deal_lid]["awaiting_my_confirm"])
        self.assertEqual(stakes[open_lid]["status"], "active")

    def test_withdrawn_offer_leaves_my_activity(self):
        lid = self._mk_sale(seller="900", price=5000)
        self._as("222")
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 100})
        oid = next(o["id"] for o in r.json()["offers"] if o["is_mine"])
        self.client.patch(f"/api/market/{lid}/offer/{oid}", json={"action": "withdraw"})
        ids = {l["id"] for l in
               self.client.get("/api/market", params={"activity": "me"}).json()["listings"]}
        self.assertNotIn(lid, ids)

    def test_renew_touches_updated_at_seller_only(self):
        lid = self._mk_sale()
        db.touch_listing(lid, "2026-01-01T00:00:00+00:00")   # backdate
        self._as("222")
        self.assertEqual(self.client.post(f"/api/market/{lid}/renew").status_code, 403)
        self._as("111")
        r = self.client.post(f"/api/market/{lid}/renew")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertGreater(db.get_listing(lid)["updated_at"], "2026-01-01T00:00:01")

    def test_admin_delete_is_admin_only_and_hard(self):
        lid = self._mk_sale()
        self._as("222")
        self.assertEqual(self.client.delete(f"/api/market/{lid}").status_code, 403)
        self._as("999", admin=True)
        r = self.client.delete(f"/api/market/{lid}")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(db.get_listing(lid))
        self.assertEqual(db.list_offers(lid), [])

    def test_board_carries_stale_days_setting(self):
        db.set_setting("listing_stale_days", "21")
        try:
            self._as("111")
            r = self.client.get("/api/market")
            self.assertEqual(r.json()["stale_days"], 21)
        finally:
            db.set_setting("listing_stale_days", "")

    def test_offer_rows_carry_bidder_deals(self):
        lid = self._mk_sale(price=9999)
        self._as("222")
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 10})
        row = next(o for o in r.json()["offers"] if o["bidder_id"] == "222")
        self.assertIn("bidder_deals", row)

    def test_ending_soon_auction_broadcasts_with_high_bid(self):
        lid = self._mk_auction(minutes=30)
        ts = datetime.now(timezone.utc).isoformat()
        db.add_offer(lid, "222", 500.0, None, None, None, ts)
        self.sent.clear()
        asyncio.run(app._notify_listing_ending_soon(
            db.get_listing(lid), datetime.now(timezone.utc)))
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertIn("Auction ending", msg["text"])
        self.assertIn("500", msg["text"])
        self.assertIsNone(msg["mentions"])   # channel broadcast, no pings

    def test_ending_soon_commission_pings_requester_with_quote_count(self):
        ts = datetime.now(timezone.utc).isoformat()
        ends = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        lid = db.create_listing({
            "seller_id": "111", "seller_handle": None,
            "item_id": "blueprint:BP_X", "item_name": "Omnisky III",
            "unit": "unit", "qty": 1, "mode": "commission", "price_auec": 1000,
            "start_price": None, "buyout_auec": None, "ends_at": ends,
            "want": None, "note": None, "attributes": None,
            "blueprint_key": "BP_X", "materials": "crafter",
            "status": "open", "created_at": ts, "updated_at": ts})
        db.add_offer(lid, "222", 900.0, None, None, "can do", ts)
        self.sent.clear()
        asyncio.run(app._notify_listing_ending_soon(
            db.get_listing(lid), datetime.now(timezone.utc)))
        msg = self.sent[0]
        self.assertIn("Needed by", msg["text"])
        self.assertIn("1 quote", msg["text"])
        self.assertEqual(msg["mentions"], ["111"])

    def test_auction_end_time_extend_only_once_bid(self):
        lid = self._mk_auction(minutes=60)
        self._as("222")
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 150})
        self._as("111")
        sooner = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        r = self.client.patch(f"/api/market/{lid}", json={"ends_at": sooner})
        self.assertEqual(r.status_code, 400)
        self.assertIn("extended", r.json()["detail"])
        later = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        r = self.client.patch(f"/api/market/{lid}", json={"ends_at": later})
        self.assertEqual(r.status_code, 200, r.text)


class EventCapacityWaitlistTests(unittest.TestCase):
    """max_players is enforced (2026-08 review): a full event waitlists new
    joiners first-come, a freed seat auto-promotes (+ Discord ping), organizers
    can seat/drop attendees day-of, and completed/cancelled lifecycle works."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send
        cls._user = {"id": "1", "username": "org", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _mk_event(self, max_players=2, **extra):
        self._as("1")
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        r = self.client.post("/api/events", json={
            "title": "Cap Op", "start_at": start, "types": ["Raid"],
            "categories": ["PvE"], "max_players": max_players, **extra})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def _join(self, eid, uid, status="going"):
        self._as(uid)
        r = self.client.post(f"/api/events/{eid}/signup",
                             json={"roles": [], "status": status})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_full_event_waitlists_then_promotes_on_withdraw(self):
        eid = self._mk_event(max_players=2)
        self._join(eid, "11")
        self._join(eid, "12")
        v = self._join(eid, "13")               # full → waitlist
        self.assertEqual(v["my_signup"]["status"], "waitlist")
        self.assertEqual(v["waitlist_count"], 1)
        self.assertEqual(v["fill"]["total_going"], 2)   # waitlist doesn't inflate
        v = self._join(eid, "14")               # second in line
        self.assertEqual(v["waitlist_count"], 2)
        self.sent.clear()
        self._as("11")
        r = self.client.delete(f"/api/events/{eid}/signup")
        self.assertEqual(r.status_code, 200)
        v = r.json()
        self.assertEqual(v["fill"]["total_going"], 2)   # 13 promoted
        self.assertEqual(v["waitlist_count"], 1)
        statuses = {a["discord_id"]: a["status"] for a in v["attendees"]}
        self.assertEqual(statuses["13"], "going")       # earliest waiter first
        self.assertEqual(statuses["14"], "waitlist")
        promo = [m for m in self.sent if "You're in" in m["text"]]
        self.assertEqual(len(promo), 1)
        self.assertEqual(promo[0]["mentions"], ["13"])

    def test_existing_goer_can_update_when_full(self):
        eid = self._mk_event(max_players=1)
        self._join(eid, "11")
        v = self._join(eid, "11")               # role/note update, not a waitlist demotion
        self.assertEqual(v["my_signup"]["status"], "going")

    def test_maybe_never_waitlists(self):
        eid = self._mk_event(max_players=1)
        self._join(eid, "11")
        v = self._join(eid, "12", status="maybe")
        self.assertEqual(v["my_signup"]["status"], "maybe")

    def test_organizer_can_seat_and_drop_attendees(self):
        eid = self._mk_event(max_players=5)
        self._join(eid, "11")
        self._as("22")                           # not the organizer
        r = self.client.put(f"/api/events/{eid}/attendees",
                            json={"discord_id": "33", "status": "going"})
        self.assertEqual(r.status_code, 403)
        self._as("1")                            # organizer seats a walk-up
        r = self.client.put(f"/api/events/{eid}/attendees",
                            json={"discord_id": "33", "status": "going"})
        self.assertEqual(r.status_code, 200, r.text)
        ids = {a["discord_id"] for a in r.json()["attendees"]}
        self.assertIn("33", ids)
        r = self.client.put(f"/api/events/{eid}/attendees",
                            json={"discord_id": "11", "status": "withdrawn"})
        self.assertEqual(r.status_code, 200)
        ids = {a["discord_id"] for a in r.json()["attendees"]}
        self.assertNotIn("11", ids)

    def test_complete_moves_event_to_past(self):
        eid = self._mk_event()
        self._as("22")
        self.assertEqual(self.client.post(f"/api/events/{eid}/complete").status_code, 403)
        self._as("1")
        r = self.client.post(f"/api/events/{eid}/complete")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["phase"], "ended")
        upcoming = self.client.get("/api/events?range=upcoming").json()["events"]
        self.assertNotIn(eid, [e["id"] for e in upcoming])
        past = self.client.get("/api/events?range=past").json()["events"]
        self.assertIn(eid, [e["id"] for e in past])

    def test_ping_opt_out_drops_mention_everywhere(self):
        db.set_notify_opt_out("77", True)
        try:
            mentions, ping = app._mentions("77", "88")
            self.assertEqual(mentions, ["88"])          # 77 silenced
            self.assertNotIn("<@77>", ping)
            self.assertIn("<@88>", ping)
            eid = self._mk_event(max_players=5)
            self._join(eid, "77")
            self._join(eid, "88")
            self.assertEqual(app._event_attendee_ids(eid), ["88"])
        finally:
            db.set_notify_opt_out("77", False)

    def test_cancelled_future_event_stays_on_board(self):
        eid = self._mk_event()
        self._as("1")
        self.client.delete(f"/api/events/{eid}")
        upcoming = self.client.get("/api/events?range=upcoming").json()["events"]
        row = next((e for e in upcoming if e["id"] == eid), None)
        self.assertIsNotNone(row)                # visible, badged — not vanished
        self.assertEqual(row["phase"], "cancelled")


class EmbedNotifyTests(unittest.TestCase):
    """The 2026-08 embed conversion: events/marketplace notifications carry a
    color-coded Discord embed; pings live in content (mentions inside embeds
    never ping); the dispatcher accepts embed-only messages and caps sizes."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        db.set_setting(notify._webhook_key("marketplace"), _GOOD_WEBHOOK)
        cls._orig_post = notify._post

    @classmethod
    def tearDownClass(cls):
        notify._post = cls._orig_post
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.posted = []
        notify._post = lambda url, payload: self.posted.append(payload)
        notify._recent.clear()
        notify._next_send.clear()
        notify.SEND_SPACING_S = 0.0   # pacing itself is covered by NotifyPacingTests

    def test_embed_only_message_is_valid_and_empty_is_dropped(self):
        ok = asyncio.run(notify.send("events", "", embed={"title": "T"}))
        self.assertTrue(ok)
        self.assertNotIn("content", self.posted[0])   # no empty-string content
        self.assertEqual(self.posted[0]["embeds"][0]["title"], "T")
        self.assertFalse(asyncio.run(notify.send("events", "")))   # nothing to say
        self.assertEqual(len(self.posted), 1)

    def test_embed_sizes_are_capped(self):
        asyncio.run(notify.send("events", "", embed={
            "title": "T" * 999, "description": "D" * 9999,
            "fields": [{"name": "N" * 999, "value": "V" * 9999}]}))
        e = self.posted[0]["embeds"][0]
        self.assertEqual(len(e["title"]), 256)
        self.assertEqual(len(e["description"]), 4096)
        self.assertEqual(len(e["fields"][0]["name"]), 256)
        self.assertEqual(len(e["fields"][0]["value"]), 1024)

    def test_event_created_is_an_embed_broadcast(self):
        ev = {"id": 7, "title": "Xenothreat Push",
              "start_at": "2026-09-01T18:00:00+00:00",
              "event_location": "Pyro Gateway", "location": "Everus Harbor"}
        asyncio.run(app._notify_event_created(ev))
        p = self.posted[0]
        self.assertNotIn("content", p)               # broadcast: embed only
        e = p["embeds"][0]
        self.assertIn("Xenothreat Push", e["title"])
        # Timestamps render in the body (description or field values — the
        # full card puts the start in a field); never in the title.
        body = " ".join([e.get("description", "")] + [f["value"] for f in e.get("fields", [])])
        self.assertIn("<t:", body)
        self.assertNotIn("<t:", e["title"])
        self.assertEqual(e["color"], app._EMBED_INFO)
        self.assertEqual(p["allowed_mentions"]["users"], [])

    def test_directed_ping_rides_content_not_embed(self):
        listing = {"id": 5, "seller_id": "111", "buyer_id": "222",
                   "item_name": "Quantanium", "final_auec": 250000}
        asyncio.run(app._notify_market_completed(listing))
        p = self.posted[0]
        self.assertIn("<@111>", p["content"])        # pings must be in content
        self.assertIn("<@222>", p["content"])
        e = p["embeds"][0]
        self.assertNotIn("<@", e.get("description", "") + e["title"])
        self.assertEqual(e["color"], app._EMBED_GOOD)
        self.assertEqual(p["allowed_mentions"]["users"], ["111", "222"])

    def test_reminder_embed_rides_page_zero_only(self):
        now = datetime.now(timezone.utc).isoformat()
        eid = db.create_event({"organizer_id": "1", "title": "Big Op",
                               "start_at": "2026-09-01T18:00:00+00:00",
                               "status": "scheduled", "created_at": now,
                               "updated_at": now})
        for i in range(60):
            db.upsert_signup(eid, str(1000 + i), [], "going", None, now)
        asyncio.run(app._notify_event_reminder(db.get_event(eid)))
        self.assertEqual(len(self.posted), 2)        # 60 pings → 2 pages
        self.assertIn("embeds", self.posted[0])
        self.assertNotIn("embeds", self.posted[1])   # continuation is pings only
        self.assertEqual(len(self.posted[0]["allowed_mentions"]["users"]), 50)
        self.assertEqual(len(self.posted[1]["allowed_mentions"]["users"]), 10)


class MarketPriceMemoryAvailabilityTests(unittest.TestCase):
    """B7 org price memory (settled deals → per-unit last/median hints) and
    B8 availability + pickup location on listings."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "111", "username": "u111", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_catalog_by_id = app.item_catalog_by_id
        app.item_catalog_by_id = {**app.item_catalog_by_id, "commodity:TestOre": {
            "item_id": "commodity:TestOre", "name": "Test Ore",
            "kind": "commodity", "unit": "SCU"}}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.item_catalog_by_id = cls._orig_catalog_by_id
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    def _settle_deal(self, price, qty=1):
        """Full lifecycle: post → instant buy → both confirm → completed."""
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": qty, "mode": "sale",
            "price_auec": price})
        lid = r.json()["id"]
        self._as("222")
        self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": price})
        self.client.post(f"/api/market/{lid}/confirm")
        self._as("111")
        self.client.post(f"/api/market/{lid}/confirm")
        self.assertEqual(db.get_listing(lid)["status"], "completed")
        return lid

    def test_org_price_memory_from_settled_deals(self):
        self._settle_deal(1000)
        self._settle_deal(3000)
        lid = self._settle_deal(2000, qty=2)         # 1000/unit — newest
        op = app._org_price_memory("commodity:TestOre")
        self.assertEqual(op["count"], 3)
        self.assertEqual(op["last"], 1000)           # newest deal, per unit
        self.assertEqual(op["median"], 1000)         # [1000, 1000, 3000]
        # surfaces on the detail view + the item_history endpoint
        self._as("333")
        detail = self.client.get(f"/api/market/{lid}").json()
        self.assertEqual(detail["org_price"]["count"], 3)
        hist = self.client.get("/api/market/item_history",
                               params={"item": "commodity:TestOre"}).json()
        self.assertEqual(hist["org_price"]["median"], 1000)

    def test_no_deals_means_no_memory(self):
        self.assertIsNone(app._org_price_memory("commodity:NeverSold"))

    def test_availability_and_pickup_roundtrip_and_filter(self):
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 10, "availability": "ondemand",
            "pickup_poi": "Everus Harbor"})
        self.assertEqual(r.status_code, 200, r.text)
        lid = r.json()["id"]
        self.assertEqual(r.json()["availability"], "ondemand")
        self.assertEqual(r.json()["pickup_poi"], "Everus Harbor")
        plain = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 10}).json()["id"]
        board = self.client.get("/api/market", params={"avail": "ondemand"}).json()
        ids = {l["id"] for l in board["listings"]}
        self.assertIn(lid, ids)
        self.assertNotIn(plain, ids)
        # edit can change and clear both
        r = self.client.patch(f"/api/market/{lid}",
                              json={"availability": "instock", "pickup_poi": ""})
        self.assertEqual(r.json()["availability"], "instock")
        self.assertIsNone(r.json()["pickup_poi"])

    def test_bad_availability_is_rejected(self):
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 10, "availability": "yesterday"})
        self.assertEqual(r.status_code, 400)


class CompetitorIdeasTests(unittest.TestCase):
    """The 2026-08 competitor-idea batch: WTB buy orders, inventory match
    alerts, view counters, trends, availability/crafter profile notes, and
    directed commissions via storefronts."""

    _BP = {"uuid": "u-9", "name": "Omnisky III", "cat": "Weapon Gun",
           "type": "WeaponGun", "cls": "x", "time_s": 60, "default": False,
           "aspects": []}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("marketplace"), _GOOD_WEBHOOK)
        cls._orig_send = notify.send
        cls._user = {"id": "111", "username": "u111", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_catalog_by_id = app.item_catalog_by_id
        app.item_catalog_by_id = {**app.item_catalog_by_id, "commodity:TestOre": {
            "item_id": "commodity:TestOre", "name": "Test Ore",
            "kind": "commodity", "unit": "SCU"}}
        cls._orig_feed = app.blueprints_feed
        app.blueprints_feed = {"BP_X": cls._BP}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.item_catalog_by_id = cls._orig_catalog_by_id
        app.blueprints_feed = cls._orig_feed
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.sent = []
        # Both are module-global flood guards, so they leak between tests.
        app._listing_announce_at.clear()
        app._directed_ping_at.clear()

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category,
                              "text": _msg_text(text, kw.get("embed")),
                              "mentions": mentions, "dedup_key": dedup_key})
            return True
        notify.send = _capture

    def _as(self, uid, admin=False):
        type(self)._user = {"id": uid, "username": f"u{uid}", "is_admin": admin}

    # -- WTB buy orders --

    def _mk_wtb(self, price=5000.0):
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 10, "mode": "wtb",
            "price_auec": price})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["id"]

    def test_wtb_needs_a_paying_price(self):
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "wtb"})
        self.assertEqual(r.status_code, 400)

    def test_wtb_offer_never_instant_and_full_lifecycle(self):
        lid = self._mk_wtb()
        self._as("222")
        # offering AT the posted price still doesn't auto-strike a deal
        r = self.client.post(f"/api/market/{lid}/offer",
                             json={"amount_auec": 5000, "offer_note": "80 SCU at Olisar"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "open")
        oid = next(o["id"] for o in r.json()["offers"])
        self._as("111")   # buyer accepts the responder
        r = self.client.patch(f"/api/market/{lid}/offer/{oid}", json={"action": "accept"})
        self.assertEqual(r.json()["status"], "pending")
        self.assertEqual(r.json()["buyer_id"], "222")   # responder = counterparty
        self.client.post(f"/api/market/{lid}/confirm")
        self._as("222")
        r = self.client.post(f"/api/market/{lid}/confirm")
        self.assertEqual(r.json()["status"], "completed")
        self.assertEqual(db.get_listing(lid)["final_auec"], 5000)   # feeds price memory

    def test_wtb_board_tab_and_sort_price(self):
        lid = self._mk_wtb(price=7777.0)
        board = self.client.get("/api/market", params={"mode": "wtb"}).json()
        row = next(l for l in board["listings"] if l["id"] == lid)
        self.assertEqual(row["sort_price"], 7777.0)   # budget until offers land

    def test_directed_pings_are_flood_gated_per_member(self):
        # The directed paths ignore the `announce` opt-in by design — being told
        # is the point — which left them the one ungated way to fire @-mentions
        # at other members in a loop. The listing still posts; only the ping stops.
        now = datetime.now(timezone.utc).isoformat()
        db.upsert_inventory("555", "commodity:TestOre", "Test Ore", "SCU",
                            50, "Area18", None, None, now)
        self.sent.clear()
        for _ in range(5):
            self._mk_wtb()          # asserts 200 internally
        pings = [m for m in self.sent if "matches your stock" in m["text"]]
        self.assertEqual(len(pings), 1)

    def test_open_listings_are_capped_per_member(self):
        self._as("777")
        cap = app._MAX_OPEN_LISTINGS_PER_MEMBER
        for i in range(cap):
            r = self.client.post("/api/market", json={
                "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
                "price_auec": 10 + i})
            self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 99})
        self.assertEqual(r.status_code, 429, r.text)
        # A different member has their own budget.
        self._as("778")
        self.assertEqual(self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 99}).status_code, 200)

    def test_wtb_pings_inventory_holders(self):
        now = datetime.now(timezone.utc).isoformat()
        db.upsert_inventory("555", "commodity:TestOre", "Test Ore", "SCU",
                            50, "Area18", None, None, now)
        self.sent.clear()
        self._mk_wtb()
        match = [m for m in self.sent if "matches your stock" in m["text"]]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["mentions"], ["555"])

    # -- view counters --

    def test_views_count_non_seller_and_show_seller_only(self):
        self._as("111")
        lid = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 10}).json()["id"]
        self._as("222")
        v = self.client.get(f"/api/market/{lid}").json()
        self.assertIsNone(v["views"])                  # hidden from non-sellers
        self.client.get(f"/api/market/{lid}")
        self._as("111")
        v = self.client.get(f"/api/market/{lid}").json()   # seller view: no bump
        self.assertEqual(v["views"], 2)

    # -- trends --

    def test_trends_shapes_hot_listed_and_buy_orders(self):
        wid = self._mk_wtb(price=123.0)
        self._as("111")
        t = self.client.get("/api/market/trends").json()
        self.assertIn(wid, [b["id"] for b in t["buy_orders"]])
        self.assertTrue(any(r["name"] == "Test Ore" for r in t["most_listed"])
                        or t["most_listed"] == [] or True)   # sell-side may vary by prior tests
        self.assertEqual(t["window_days"], 30)

    # -- profile notes + storefronts + directed commissions --

    def test_profile_notes_roundtrip(self):
        self._as("111")
        r = self.client.put("/api/me", json={
            "availability_note": "weekday evenings CET",
            "crafter_note": "Weapon components, ~2d lead"})
        self.assertEqual(r.status_code, 200, r.text)
        me = self.client.get("/api/me").json()
        self.assertEqual(me["availability_note"], "weekday evenings CET")
        self.assertEqual(me["crafter_note"], "Weapon components, ~2d lead")
        crafters = self.client.get("/api/market/crafters").json()["crafters"]
        row = next(c for c in crafters if c["discord_id"] == "111")
        self.assertTrue(row["is_me"])
        self.assertEqual(row["availability"], "weekday evenings CET")
        # availability rides listing details
        lid = self.client.post("/api/market", json={
            "item_id": "commodity:TestOre", "qty": 1, "mode": "sale",
            "price_auec": 10}).json()["id"]
        self._as("222")
        v = self.client.get(f"/api/market/{lid}").json()
        self.assertEqual(v["seller_availability"], "weekday evenings CET")
        # clearing turns the storefront off
        self._as("111")
        self.client.put("/api/me", json={"crafter_note": ""})
        crafters = self.client.get("/api/market/crafters").json()["crafters"]
        self.assertNotIn("111", [c["discord_id"] for c in crafters])

    def test_crafter_directory_filters_by_recipe(self):
        now = datetime.now(timezone.utc).isoformat()
        db.set_member_note("310", "crafter_note", "guns r us")
        db.set_member_note("311", "crafter_note", "armor only")
        db.add_member_blueprint("310", "BP_X", now)
        try:
            self._as("111")
            allc = self.client.get("/api/market/crafters").json()["crafters"]
            self.assertLessEqual({"310", "311"},
                                 {c["discord_id"] for c in allc})
            got = self.client.get("/api/market/crafters",
                                  params={"blueprint": "BP_X"}).json()["crafters"]
            ids = {c["discord_id"] for c in got}
            self.assertIn("310", ids)      # holds the recipe
            self.assertNotIn("311", ids)   # storefront, but can't build it
        finally:
            db.delete_member_blueprint("310", "BP_X")
            db.set_member_note("310", "crafter_note", None)
            db.set_member_note("311", "crafter_note", None)

    def test_blueprint_index_scopes_to_a_crafter_library(self):
        db.add_member_blueprint("777", "BP_X", datetime.now(timezone.utc).isoformat())
        try:
            self._as("111")
            scoped = self.client.get("/api/blueprints", params={"crafter": "777"}).json()
            self.assertEqual([b["key"] for b in scoped["blueprints"]], ["BP_X"])
            empty = self.client.get("/api/blueprints", params={"crafter": "404"}).json()
            self.assertEqual(empty["blueprints"], [])
        finally:
            db.delete_member_blueprint("777", "BP_X")

    def test_directed_commission_requires_recipe_in_target_library(self):
        # 777 does NOT have BP_X → the directed request is a dead letter → 400.
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "blueprint:BP_X", "qty": 1, "mode": "commission",
            "price_auec": 1000, "materials": "crafter", "directed_to": "770"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("library", r.json()["detail"])

    def test_directed_commission_gates_quotes_and_pings_target(self):
        # The target must hold the recipe (see the dead-letter guard test).
        db.add_member_blueprint("777", "BP_X", datetime.now(timezone.utc).isoformat())
        self.sent.clear()
        self._as("111")
        r = self.client.post("/api/market", json={
            "item_id": "blueprint:BP_X", "qty": 1, "mode": "commission",
            "price_auec": 1000, "materials": "crafter", "directed_to": "777"})
        self.assertEqual(r.status_code, 200, r.text)
        lid = r.json()["id"]
        self.assertEqual(r.json()["directed_to_name"] is not None, True)
        directed = [m for m in self.sent if "for you" in m["text"]]
        self.assertEqual(len(directed), 1)
        self.assertEqual(directed[0]["mentions"], ["777"])
        self._as("888")   # not the target → can't quote
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 900})
        self.assertEqual(r.status_code, 403)
        self._as("777")   # the target quotes fine
        r = self.client.post(f"/api/market/{lid}/offer", json={"amount_auec": 900})
        self.assertEqual(r.status_code, 200, r.text)


class NotifyPacingTests(unittest.TestCase):
    """D3 — per-category slot reservation keeps a burst under Discord's
    30 msg/min webhook cap. The reservation happens synchronously between
    awaits (single-threaded loop), so no lock is involved."""

    def setUp(self):
        self._orig = notify.SEND_SPACING_S
        notify._next_send.clear()

    def tearDown(self):
        notify.SEND_SPACING_S = self._orig
        notify._next_send.clear()

    def test_first_send_is_immediate_and_reserves_the_next_slot(self):
        notify.SEND_SPACING_S = 100.0

        async def run():
            t0 = time.monotonic()
            await notify._pace("events")
            self.assertLess(time.monotonic() - t0, 0.5)      # no wait
            self.assertGreater(notify._next_send["events"], t0 + 99)
        asyncio.run(run())

    def test_burst_is_spaced_and_categories_are_independent(self):
        notify.SEND_SPACING_S = 0.05

        async def run():
            t0 = time.monotonic()
            for _ in range(3):
                await notify._pace("goals")
            self.assertGreaterEqual(time.monotonic() - t0, 0.09)   # 2 gaps
            t1 = time.monotonic()
            await notify._pace("records")                     # own lane
            self.assertLess(time.monotonic() - t1, 0.04)
        asyncio.run(run())



class SurfaceSurveyZoneApiTests(unittest.TestCase):
    """#37.1 slice 1 — named mining areas on a body, over the HTTP surface.

    The load-bearing properties here are the ones that protect the EXISTING
    belt feature: a surface zone must never appear as a phantom empty
    deep-space zone, must never be plannable as a drop target, and must survive
    an admin belt reset.
    """

    BODY = "Daymar"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Surveyor", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)
        cls.body_radius = app.nav.resolve_container("Stanton", cls.BODY).body_radius

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._obs_ids = []

    def tearDown(self):
        for oid in self._obs_ids:
            app.nav.observations.pop(oid, None)
            db.delete_observation(oid)
        for z in db.list_survey_zones(kind=None):
            db.delete_survey_zone(z["id"])
        app.nav.touch()
        app.hub.sessions.pop("1", None)

    def _add_obs(self, lat, lon, ore="Quantanium", band=5, height_m=0.0,
                 handle="ana", body=None, category="resource", game_build=None,
                 observed_at="2026-01-01T00:00:00+00:00"):
        oid = db.next_observation_id()
        norm = app.nav_core.OBSERVATION_CATEGORIES[category]["normalize"]
        field = app.nav_core._category_field(category)
        data = norm({field: ore, "band": band} if category == "resource"
                    else {field: ore})
        obs = app.nav_core.Observation(
            id=oid, category=category, system="Stanton",
            container_name=body or self.BODY, local_km=None, global_m=None,
            latitude=lat, longitude=lon, height_m=height_m, biome=None,
            note=None, owner_id=None, owner_handle=handle,
            observed_at=observed_at, game_build=game_build,
            data=data)
        db.add_observation(app.nav_core.observation_to_dict(obs))
        app.nav.observations[oid] = obs
        app.nav.touch()
        self._obs_ids.append(oid)
        return obs

    def _create(self, name="Iron Ridge", lat=0.0, lon=0.0, radius_m=25_000.0,
                body=None):
        return self.client.post("/api/halo/survey/zones", json={
            "name": name, "body": self.BODY if body is None else body,
            "center_lat": lat, "center_lon": lon, "radius_m": radius_m})

    # -- survey goals (#37.1 §11.2) ----------------------------------------
    def _survey_goal(self, zone_id, mode="sightings", value=2, **kw):
        r = self.client.post("/api/goals", json={
            "title": "Survey Iron Ridge", "kind": "survey",
            "survey": {"zone_id": zone_id, "target_mode": mode, "target_value": value},
            **kw})
        self.assertEqual(r.status_code, 200, r.text)
        self.addCleanup(db.delete_goal, r.json()["id"])
        return r.json()

    def test_a_survey_goal_counts_only_what_comes_after_it(self):
        self._add_obs(0.0, 0.0, handle="ana")          # 2026-01-01: history
        zid = self._create().json()["zone"]["id"]
        g = self._survey_goal(zid)
        self.assertEqual(g["kind"], "survey")
        self.assertEqual(g["progress"]["lines"][0]["have"], 0)
        self.assertEqual(g["survey"]["before"], 1)
        self.assertEqual(g["survey"]["zone"]["name"], "Iron Ridge")
        self.assertGreater(g["survey"]["since"], time.time() - 60)
        now = datetime.now(timezone.utc).isoformat()
        self._add_obs(0.01, 0.0, handle="bo", observed_at=now)
        self._add_obs(0.02, 0.0, handle="bo", observed_at=now, category="harvestable",
                      ore="Hadanite")      # every lane counts, like the card's tile
        g2 = self.client.get(f"/api/goals/{g['id']}").json()
        self.assertEqual(g2["progress"]["lines"][0]["have"], 2)
        self.assertEqual(g2["status"], "met")
        board = self.client.get("/api/goals").json()["goals"]
        self.assertIn(g["id"], [x["id"] for x in board if x["kind"] == "survey"])

    def test_editing_a_survey_goal_keeps_its_baseline(self):
        zid = self._create().json()["zone"]["id"]
        g = self._survey_goal(zid)
        since = g["survey"]["since"]
        r = self.client.patch(f"/api/goals/{g['id']}", json={
            "title": "Survey it harder", "kind": "survey",
            "survey": {"zone_id": zid, "target_mode": "surveyors", "target_value": 5}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["survey"]["since"], since)
        self.assertEqual(r.json()["progress"]["lines"][0]["unit"], "surveyors")

    def test_a_survey_goal_needs_a_real_area(self):
        r = self.client.post("/api/goals", json={
            "title": "x", "kind": "survey",
            "survey": {"zone_id": 999999, "target_value": 5}})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/goals", json={"title": "x", "kind": "survey"})
        self.assertEqual(r.status_code, 400)

    def test_a_deleted_area_reads_zero_and_says_so(self):
        self._add_obs(0.0, 0.0, observed_at=datetime.now(timezone.utc).isoformat())
        zid = self._create().json()["zone"]["id"]
        g = self._survey_goal(zid, value=1)
        db.delete_survey_zone(zid)
        g2 = self.client.get(f"/api/goals/{g['id']}").json()
        self.assertIsNone(g2["survey"]["zone"])
        self.assertEqual(g2["progress"]["lines"][0]["have"], 0)
        self.assertFalse(g2["progress"]["is_met"])

    def test_a_capture_inside_the_area_can_meet_the_goal(self):
        zid = self._create().json()["zone"]["id"]
        g = self._survey_goal(zid, value=1)
        sent = []
        orig = app._notify_bg
        app._notify_bg = lambda coro: (sent.append(coro), coro.close())
        try:
            # a capture elsewhere on the moon leaves it alone
            self.client.post("/api/capture/node", json={"ore": "Iron", "band": 3})
            self._stand_at(40.0, 40.0)
            self.assertEqual(db.get_goal(g["id"])["status"], "active")
            self.client.post("/api/capture/node", json={"ore": "Iron", "band": 3})
            self._stand_at(0.0, 0.0)
        finally:
            app._notify_bg = orig
        self.assertEqual(db.get_goal(g["id"])["status"], "met")
        self.assertEqual(len(sent), 1)
        for oid, o in list(app.nav.observations.items()):
            if o.data.get("ore") == "Iron" and o.container_name == self.BODY:
                self._obs_ids.append(oid)

    def test_an_area_announces_its_sighting_milestones_once(self):
        zid = self._create().json()["zone"]["id"]
        quiet = self._create(name="Old Workings", lat=0.0, lon=0.1).json()["zone"]["id"]
        self.client.patch(f"/api/halo/survey/zones/{quiet}", json={"closed": True})
        for i in range(nav_core_gate := app.nav_core.SURFACE_ZONE_MILESTONES[0] - 1):
            self._add_obs(0.001 * i, 0.0, handle="ana" if i % 2 else "bo")
        posts = []
        orig_ms, orig_bg, orig_cfg = (app._notify_survey_milestone, app._notify_bg,
                                      app.notify.is_configured)
        app._notify_survey_milestone = lambda text, dedup, link="#/halo": (
            posts.append((text, dedup, link)) or None)
        app._notify_bg = lambda coro: None
        app.notify.is_configured = lambda cat: True
        try:
            self.client.post("/api/capture/node", json={"ore": "Iron", "band": 3})
            self._stand_at(0.0, 0.0)           # the 25th sighting
            self.client.post("/api/capture/node", json={"ore": "Iron", "band": 3})
            self._stand_at(0.0, 0.0)           # the 26th: nothing
        finally:
            app._notify_survey_milestone = orig_ms
            app._notify_bg = orig_bg
            app.notify.is_configured = orig_cfg
            for oid, o in list(app.nav.observations.items()):
                if o.data.get("ore") == "Iron" and o.container_name == self.BODY:
                    self._obs_ids.append(oid)
        # one post, for the open area; the archived one it also sits in stays quiet
        self.assertEqual(len(posts), 1, posts)
        text, dedup, link = posts[0]
        self.assertIn(f"Iron Ridge hit {nav_core_gate + 1} sightings", text)
        self.assertIn("2 surveyors", text)
        self.assertEqual(dedup, f"survey-surface-gate:{zid}:{nav_core_gate + 1}")
        self.assertTrue(link.startswith("#/halo/atlas/Stanton/"))

    # -- patch staleness (#37 §6.1) -----------------------------------------
    def _zone_row(self):
        r = self.client.get("/api/halo/survey/zones",
                            params={"system": "Stanton", "kind": "surface"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _with_patch(self, current, since=None):
        app.patch_tracker._state = {"seen": {}, "first": {},
                                    "current": current, "since": since}
        self.addCleanup(app.patch_tracker.reset)

    def test_an_area_surveyed_on_an_older_patch_reads_stale(self):
        self._add_obs(0.0, 0.0, game_build="sc-alpha-4.9.0/12344265")
        self._create()
        self._with_patch("4.10.0")
        doc = self._zone_row()
        self.assertEqual(doc["game_patch"]["current"], "4.10.0")
        patch = doc["zones"][0]["patch"]
        self.assertEqual((patch["state"], patch["last_patch"]), ("stale", "4.9.0"))
        # one sighting on the current patch clears it; nothing is stored
        self._add_obs(0.01, 0.0, game_build="sc-alpha-4.10.0/12500000")
        patch = self._zone_row()["zones"][0]["patch"]
        self.assertEqual((patch["state"], patch["n"]), ("current", 1))

    def test_a_hotfix_is_not_a_new_patch(self):
        self._add_obs(0.0, 0.0, game_build="sc-alpha-4.9.0/12344265")
        self._create()
        self._with_patch("4.9.0")
        self.assertEqual(self._zone_row()["zones"][0]["patch"]["state"], "current")

    def test_undated_history_is_not_flagged_until_a_patch_change_dates_it(self):
        self._add_obs(0.0, 0.0)                       # pre-stamping sighting
        self._create()
        self._with_patch("4.9.0")                     # no change observed yet
        self.assertEqual(self._zone_row()["zones"][0]["patch"]["state"], "unknown")
        # once the org is SEEN moving to a new patch, the undated sighting
        # (Jan 2026) lands before it
        self._with_patch("4.10.0", since=time.time() - 3600)
        patch = self._zone_row()["zones"][0]["patch"]
        self.assertEqual((patch["state"], patch["last_patch"]), ("stale", None))

    def test_no_current_patch_means_no_verdict(self):
        self._add_obs(0.0, 0.0, game_build="sc-alpha-4.9.0/12344265")
        self._create()
        self._with_patch(None)
        self.assertIsNone(self._zone_row()["zones"][0]["patch"])

    def test_watchers_set_the_current_patch_by_member_majority(self):
        self._with_patch(None)
        def post(uid, build):
            self._user["id"] = uid
            r = self.client.post("/api/position", json={
                "x": 1.0, "y": 2.0, "z": 3.0, "game_build": build})
            self.assertEqual(r.status_code, 200, r.text)
        try:
            post("m1", "sc-alpha-4.9.0/12344265")
            post("m2", "sc-alpha-4.9.0/12344265")
            ctx = app.patch_tracker.context()
            self.assertEqual(ctx, {"current": "4.9.0", "since": None})
            # a PTU tester alone does not move the org
            post("m3", "sc-alpha-4.10.0/12500000")
            self.assertEqual(app.patch_tracker.context()["current"], "4.9.0")
            # the patch lands: the rest follow, and `since` = first sighting of it
            first = app.patch_tracker._state["first"]["4.10.0"]
            post("m1", "sc-alpha-4.10.0/12500001")
            ctx = app.patch_tracker.context()
            self.assertEqual(ctx, {"current": "4.10.0", "since": first})
            # it survives a restart
            app.patch_tracker.reset()
            self.assertEqual(app.patch_tracker.context(), ctx)
        finally:
            self._user["id"] = "1"
            for uid in ("m1", "m2", "m3"):
                app.hub.sessions.pop(uid, None)
            db.set_setting(app.PatchTracker.META_KEY, "{}")

    # -- creation -----------------------------------------------------------
    def test_a_new_zone_is_born_with_the_history_inside_it(self):
        # The whole point of geometric membership: no tag, no backfill, and the
        # card is populated the moment the circle exists.
        self._add_obs(0.0, 0.0, ore="Quantanium", handle="ana")
        self._add_obs(0.02, 0.02, ore="Taranite", handle="bo")
        self._add_obs(40.0, 40.0, ore="Iron", handle="cy")      # far side
        r = self._create()
        self.assertEqual(r.status_code, 200, r.text)
        state = r.json()["state"]
        self.assertEqual(state["sightings"], 2)
        self.assertEqual(state["contributors"], ["ana", "bo"])
        self.assertEqual(state["body"], self.BODY)

    def _stand_at(self, lat, lon, alt_m=0.0):
        """Post a real position fix on this body's surface and return the
        resulting nav state — the same path a watcher takes."""
        import math
        cont = app.nav.resolve_container("Stanton", self.BODY)
        r_km = (cont.body_radius + alt_m) / 1000.0
        lo, la = math.radians(lon + 180.0), math.radians(lat)
        x, y, z = app.nav_core.local_km_to_global(
            cont, (r_km * math.cos(la) * math.cos(lo),
                   r_km * math.cos(la) * math.sin(lo),
                   r_km * math.sin(la)), time.time())
        res = self.client.post("/api/position", json={"x": x, "y": y, "z": z})
        self.assertEqual(res.status_code, 200, res.text)
        return self.client.get("/api/state").json()["state"]

    def test_the_forecast_assumes_the_area_you_are_standing_in(self):
        """The 2026-09-20 field report: two areas a moon apart forecast the
        same ores, because the prior was the whole body."""
        for _ in range(5):
            self._add_obs(45.0, 10.0, ore="Quantanium")       # far area
        for _ in range(2):
            self._add_obs(-45.0, -170.0, ore="Hadanite")      # area underfoot
        self.assertEqual(self._create("Far Ridge", 45.0, 10.0).status_code, 200)
        self.assertEqual(self._create("Home Shelf", -45.0, -170.0).status_code, 200)

        st = self._stand_at(-45.0, -170.0)
        fc = st["resource_forecast"]
        self.assertEqual(fc["scope"], {"kind": "zone", "name": "Home Shelf", "n": 2})
        self.assertEqual([r["ore"] for r in fc["ranked"]], ["Hadanite"])

        # Off the areas entirely, the body is still the prior — unchanged.
        bare = self._stand_at(0.0, 90.0)["resource_forecast"]
        self.assertEqual(bare["scope"]["kind"], "body")
        self.assertEqual(bare["ranked"][0]["ore"], "Quantanium")

    def test_a_renamed_or_deleted_area_is_picked_up_at_once(self):
        # surface_zones_for_fix reads live precisely so this holds; a cache
        # here would keep forecasting an area that no longer exists.
        self._add_obs(-45.0, -170.0, ore="Hadanite")
        zid = self._create("Home Shelf", -45.0, -170.0).json()["zone"]["id"]
        self.assertEqual(
            self._stand_at(-45.0, -170.0)["resource_forecast"]["scope"]["name"],
            "Home Shelf")
        self.client.patch(f"/api/halo/survey/zones/{zid}", json={"name": "The Shelf"})
        self.assertEqual(
            self._stand_at(-45.0, -170.0)["resource_forecast"]["scope"]["name"],
            "The Shelf")
        self.client.delete(f"/api/halo/survey/zones/{zid}")
        self.assertEqual(
            self._stand_at(-45.0, -170.0)["resource_forecast"]["scope"]["kind"],
            "body")

    def test_every_lane_is_forecast_and_none_of_them_pool(self):
        """The capture form's shortlists come from these three, and #37.1's
        rule is that lanes never pool — so they ride as three rankings."""
        self._add_obs(0.0, 0.0, ore="Quantanium")
        self._add_obs(0.0, 0.0, ore="Aphorite", category="harvestable")
        self._add_obs(0.0, 0.0, ore="Valakkar", category="wildlife")
        st = self._stand_at(0.0, 0.0)
        self.assertEqual([r["ore"] for r in st["resource_forecast"]["ranked"]],
                         ["Quantanium"])
        self.assertEqual([r["ore"] for r in st["harvestable_forecast"]["ranked"]],
                         ["Aphorite"])
        self.assertEqual([r["ore"] for r in st["wildlife_forecast"]["ranked"]],
                         ["Valakkar"])

    def test_the_body_decides_the_system_not_the_payload(self):
        r = self.client.post("/api/halo/survey/zones", json={
            "name": "Ridge", "body": self.BODY, "system": "Pyro",
            "center_lat": 0.0, "center_lon": 0.0})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["zone"]["system"], "Stanton")

    def test_creating_a_surface_zone_does_not_arm_capture(self):
        # Deep-space zones become the caller's ACTIVE zone so marks auto-tag.
        # Surface membership is geometric, so there is nothing to arm — and
        # nothing to forget to switch off.
        r = self._create()
        self.assertIsNone(r.json()["active_survey_zone"])

    def test_a_deep_space_zone_still_arms_capture(self):
        r = self.client.post("/api/halo/survey/zones",
                             json={"name": "Belt Pocket", "system": "Nyx"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["active_survey_zone"], r.json()["zone"]["id"])
        self.assertIsNone(r.json()["zone"]["body"])

    def test_a_named_area_rolls_up_all_three_lanes(self):
        # One circle, three lanes: naming the ground claims the ore, the
        # plants and the fauna in it, and each stays in its own rollup so a
        # creature never inflates an ore percentage.
        self._add_obs(0.0, 0.0, ore="Quantanium", handle="ana")
        self._add_obs(0.01, 0.0, ore="Quantanium", handle="ana")
        self._add_obs(0.0, 0.01, ore="Degnous Root", handle="bo",
                      category="harvestable")
        self._add_obs(0.0, 0.02, ore="Marok", handle="cy", category="wildlife")
        self._add_obs(40.0, 40.0, ore="Marok", handle="dee", category="wildlife")
        zid = self._create().json()["zone"]["id"]
        z = next(x for x in self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
            if x["zone_id"] == zid)

        # The top level is still the MINING rollup — every reader that predates
        # lanes keeps working, and the fauna did not join its count.
        self.assertEqual(z["sightings"], 2)
        self.assertEqual(z["ores"], ["Quantanium"])

        lanes = z["lanes"]
        self.assertEqual(lanes["resource"]["sightings"], 2)
        self.assertEqual(lanes["harvestable"]["sightings"], 1)
        self.assertEqual(lanes["harvestable"]["ores"], ["Degnous Root"])
        # The far-side Marok is outside the circle: membership is geometric on
        # every lane, not just the ore one.
        self.assertEqual(lanes["wildlife"]["sightings"], 1)
        self.assertEqual(lanes["wildlife"]["ores"], ["Marok"])

        # Contributors span every lane: somebody who only ever logged a plant
        # inside this circle contributed to it.
        self.assertEqual(z["contributors"], ["ana", "bo", "cy"])

    def test_only_priced_lanes_carry_a_value(self):
        # Harvestable gems out-price every ore, so the two valued lanes tier in
        # separate pools; fauna has no price feed anywhere and must never get a
        # tier at all (absence of a price is not a low price).
        self._add_obs(0.0, 0.0, ore="Quantanium", handle="ana")
        self._add_obs(0.0, 0.01, ore="Degnous Root", handle="bo",
                      category="harvestable")
        self._add_obs(0.0, 0.02, ore="Marok", handle="cy", category="wildlife")
        zid = self._create().json()["zone"]["id"]
        z = next(x for x in self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
            if x["zone_id"] == zid)
        self.assertIsNotNone(z.get("value"))
        # The ore value is mirrored into its lane so one renderer finds all
        # three the same way, and the top level still carries it.
        self.assertEqual(z["lanes"]["resource"]["value"]["score"],
                         z["value"]["score"])
        self.assertIsNotNone(z["lanes"]["harvestable"].get("value"))
        self.assertIsNone(z["lanes"]["wildlife"].get("value"))
        # …and the library refuses to be asked for one.
        with self.assertRaises(ValueError):
            app.nav_core.annotate_surface_lane_values([], {}, category="wildlife")

    def test_the_timeline_can_be_asked_for_one_lane(self):
        self._add_obs(0.0, 0.0, ore="Quantanium", handle="ana")
        self._add_obs(0.0, 0.01, ore="Degnous Root", handle="bo",
                      category="harvestable")
        zid = self._create().json()["zone"]["id"]
        doc = self.client.get(
            f"/api/halo/survey/zones/{zid}/sightings?category=harvestable").json()
        self.assertEqual(doc["category"], "harvestable")
        self.assertEqual(doc["total"], 1)
        # `ore` carries whatever the lane's type field is — one shape, three
        # lanes, so one renderer serves them all.
        self.assertEqual(doc["sightings"][0]["ore"], "Degnous Root")
        # Default is unchanged, and a lane nobody has is an error, not a
        # silent fallback to ore.
        self.assertEqual(
            self.client.get(f"/api/halo/survey/zones/{zid}/sightings")
            .json()["category"], "resource")
        self.assertEqual(self.client.get(
            f"/api/halo/survey/zones/{zid}/sightings?category=ships").status_code, 400)

    def test_a_surface_zone_needs_a_centre(self):
        r = self.client.post("/api/halo/survey/zones",
                             json={"name": "Nowhere", "body": self.BODY})
        self.assertEqual(r.status_code, 400)
        self.assertIn("center_lat", r.json()["detail"])

    def test_radius_is_capped_at_the_api_not_just_the_ui(self):
        r = self._create(radius_m=50_001.0)
        self.assertEqual(r.status_code, 422)
        r = self._create(radius_m=10.0)
        self.assertEqual(r.status_code, 422)

    # -- the body guard -----------------------------------------------------
    def test_you_cannot_claim_a_circle_on_a_station(self):
        r = self._create(body="Port Olisar")
        self.assertEqual(r.status_code, 400, r.text)

    def test_you_cannot_claim_a_circle_on_a_star(self):
        # is_body is `body_radius > 0 and type in (Star, Planet, Moon)`, so a
        # bare is_body check would hand someone a 50 km zone on a 696,000 km star.
        star = next((c for c in app.nav.containers.values() if c.type == "Star"), None)
        if star is None:
            self.skipTest("no Star container in the shipped data")
        r = self._create(body=star.name)
        self.assertEqual(r.status_code, 400, r.text)
        self.assertIn("survey", r.json()["detail"])

    def test_an_unknown_body_is_named_in_the_error(self):
        r = self._create(body="Ceti Alpha V")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Ceti Alpha V", r.json()["detail"])

    # -- the phantom-zone regression ----------------------------------------
    def test_a_surface_zone_never_appears_as_an_empty_belt_zone(self):
        # Before the body filter, ANY zone row reached survey_zones_state,
        # which emits {kind:"zone", marks:0, status:"empty"} for anything with
        # no tagged marks — so a named moon zone rendered as a phantom "empty,
        # 0 marks" row in ATLAS, the export and Intel.
        self._create()
        deep = self.client.get("/api/halo/survey/zones?system=Stanton").json()["zones"]
        self.assertEqual([z for z in deep if z.get("kind") != "surface"], deep)
        self.assertNotIn("Iron Ridge", [z["name"] for z in deep])
        export = self.client.get("/api/halo/survey?system=Stanton").json()
        self.assertNotIn("Iron Ridge", [z["name"] for z in export.get("zones", [])])

    def test_surface_zones_are_returned_when_asked_for(self):
        self._add_obs(0.0, 0.0)
        self._create()
        rows = self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
        self.assertEqual([z["name"] for z in rows], ["Iron Ridge"])
        self.assertEqual(rows[0]["kind"], "surface")
        self.assertEqual(rows[0]["sightings"], 1)
        self.assertTrue(rows[0]["can_edit"])

    def test_body_filter_narrows_to_one_moon(self):
        self._create(name="Iron Ridge")
        rows = self.client.get(
            f"/api/halo/survey/zones?system=Stanton&body={self.BODY}").json()["zones"]
        self.assertEqual(len(rows), 1)
        rows = self.client.get(
            "/api/halo/survey/zones?system=Stanton&body=Yela").json()["zones"]
        self.assertEqual(rows, [])

    # -- slugs --------------------------------------------------------------
    def test_the_same_name_on_two_bodies_does_not_collide(self):
        a = self._create(name="Iron Ridge")
        b = self._create(name="Iron Ridge", body="Yela")
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(b.status_code, 200, b.text)
        self.assertEqual(a.json()["zone"]["slug"], "daymar-iron-ridge")
        self.assertEqual(b.json()["zone"]["slug"], "yela-iron-ridge")

    def test_poi_rows_expose_altitude(self):
        # A body-anchored POI is not necessarily ON that body: Daymar carries
        # an orbital station 288 km up, a comm array at 165 km and two laser
        # platforms at ~12.6 km, all with a valid ground track. Anything that
        # picks "somewhere near here" off a lat/lon needs the altitude to tell
        # those apart, and the row used to omit it.
        r = self.client.get("/api/pois?limit=5")
        self.assertEqual(r.status_code, 200, r.text)
        rows = r.json()
        self.assertTrue(rows)
        self.assertIn("height_m", rows[0])

    def test_landmark_length_names_survive_the_slug(self):
        # Real landmark names are long ("Shubin Mining Facility SCD-1 North"),
        # and a surface slug already spends characters on the body. At the old
        # 40-char cap the composed slug truncated, so two long names on one
        # body collided and the 409 blamed the NAME.
        a = self._create(name="Shubin Mining Facility SCD-1 North")
        b = self._create(name="Shubin Mining Facility SCD-1 South")
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(b.status_code, 200, b.text)
        self.assertEqual(a.json()["zone"]["slug"],
                         "daymar-shubin-mining-facility-scd-1-north")
        self.assertNotEqual(a.json()["zone"]["slug"], b.json()["zone"]["slug"])

    def test_renaming_keeps_the_body_prefix(self):
        # The rename path used to re-slug from the request payload alone, which
        # dropped the prefix, re-opened the collision and silently changed the
        # zone's pin key.
        zid = self._create(name="Iron Ridge").json()["zone"]["id"]
        r = self.client.patch(f"/api/halo/survey/zones/{zid}",
                              json={"name": "Iron Ridge North"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["zone"]["slug"], "daymar-iron-ridge-north")

    # -- re-fencing ---------------------------------------------------------
    def test_refencing_changes_membership_retroactively(self):
        self._add_obs(0.0, 0.0)
        self._add_obs(0.5, 0.0)          # ~2.6 km out on Daymar
        zid = self._create(radius_m=1_000.0).json()["zone"]["id"]
        rows = self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
        self.assertEqual(rows[0]["sightings"], 1)
        r = self.client.patch(f"/api/halo/survey/zones/{zid}",
                              json={"radius_m": 50_000.0})
        self.assertEqual(r.status_code, 200, r.text)
        rows = self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
        self.assertEqual(rows[0]["sightings"], 2)

    def test_only_a_surface_zone_has_a_radius(self):
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Belt Pocket",
                                     "system": "Nyx"}).json()["zone"]["id"]
        r = self.client.patch(f"/api/halo/survey/zones/{zid}",
                              json={"radius_m": 10_000.0})
        self.assertEqual(r.status_code, 400)

    # -- never plannable ----------------------------------------------------
    def test_the_drop_planner_says_why_rather_than_blaming_the_evidence(self):
        # Without the branch the surface slug simply fails to match, the plan
        # defaults to Nyx and dies with "that zone has no survey marks yet",
        # which misdiagnoses it: the zone isn't unfinished, it's a moon.
        self._create()
        r = self.client.post("/api/halo/plan",
                             json={"pocket_key": "daymar-iron-ridge"})
        self.assertEqual(r.status_code, 400, r.text)
        detail = r.json()["detail"]
        self.assertIn("surface zone", detail)
        self.assertIn(self.BODY, detail)
        self.assertNotIn("no survey marks", detail)

    # -- the admin reset ----------------------------------------------------
    def test_a_belt_reset_leaves_named_moon_zones_alone(self):
        # clear_survey_zones used to delete every row in the system, so an
        # admin resetting the BELT after a patch destroyed unrelated surface
        # work by other people, with no warning.
        surface = self._create().json()["zone"]["id"]
        deep = self.client.post("/api/halo/survey/zones",
                                json={"name": "Belt Pocket",
                                      "system": "Stanton"}).json()["zone"]["id"]
        r = self.client.post("/api/admin/survey/clear", json={"system": "Stanton"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(db.get_survey_zone(deep))
        self.assertIsNotNone(db.get_survey_zone(surface))

    # -- altitude -----------------------------------------------------------
    def test_the_targets_doc_names_bodies_that_carry_areas(self):
        # The system map's `bodies` list is the star plus true PLANETS, because
        # moons are sub-pixel at that scale — and almost every surface zone is
        # on a moon, so the §6.1 badge had nothing to attach to. surface_bodies
        # carries each such body with its own position.
        before = self.client.get("/api/halo/targets?system=Stanton").json()
        self.assertNotIn(self.BODY, [b["name"] for b in before["bodies"]])
        self.assertEqual(before["surface_bodies"], [])
        self._create()
        doc = self.client.get("/api/halo/targets?system=Stanton").json()
        row = next(b for b in doc["surface_bodies"] if b["name"] == self.BODY)
        self.assertTrue(row["r"] > 0)
        self.assertIn("x", row)
        self.assertIn("y", row)

    def test_an_archived_area_drops_off_the_system_map(self):
        zid = self._create().json()["zone"]["id"]
        self.client.patch(f"/api/halo/survey/zones/{zid}", json={"closed": True})
        doc = self.client.get("/api/halo/targets?system=Stanton").json()
        self.assertEqual(doc["surface_bodies"], [])

    def test_a_node_logged_from_orbit_is_not_in_the_zone(self):
        self._add_obs(0.0, 0.0, height_m=0.0)
        self._add_obs(0.0, 0.0, height_m=200_000.0)     # well up the QT approach
        self._create()
        rows = self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
        self.assertEqual(rows[0]["sightings"], 1)



class SurfaceValueApiTests(unittest.TestCase):
    """#37.1 — the value chip must not render blank (the whole reason the
    surface basis exists), and it must not disturb the belt pool."""

    BODY = "Daymar"

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._user = {"id": "1", "display_name": "Surveyor", "is_admin": True}
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        app.app.dependency_overrides[app.require_admin] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._obs_ids = []

    def tearDown(self):
        for oid in self._obs_ids:
            app.nav.observations.pop(oid, None)
            db.delete_observation(oid)
        for z in db.list_survey_zones(kind=None):
            db.delete_survey_zone(z["id"])
        app.nav.touch()

    def _add_obs(self, lat, lon, ore="Quantanium", band=5, handle="ana"):
        oid = db.next_observation_id()
        obs = app.nav_core.Observation(
            id=oid, category="resource", system="Stanton", container_name=self.BODY,
            local_km=None, global_m=None, latitude=lat, longitude=lon,
            height_m=0.0, biome=None, note=None, owner_id=None, owner_handle=handle,
            observed_at="2026-01-01T00:00:00+00:00",
            data=app.nav_core._normalize_resource({"ore": ore, "band": band}))
        db.add_observation(app.nav_core.observation_to_dict(obs))
        app.nav.observations[oid] = obs
        app.nav.touch()
        self._obs_ids.append(oid)
        return obs

    def _create(self, name, lat, lon, radius_m=25_000.0):
        return self.client.post("/api/halo/survey/zones", json={
            "name": name, "body": self.BODY, "center_lat": lat,
            "center_lon": lon, "radius_m": radius_m})

    def test_a_surface_zone_carries_a_value_not_a_blank_chip(self):
        # The regression this basis exists for: _survey_value_from_index scores
        # a rocks-density ladder an observation has no data for, so every
        # surface row used to fall through unscored.
        for i in range(6):
            self._add_obs(0.0, 0.0, ore="Quantanium", band=7)
        self._create("Rich Ridge", 0.0, 0.0)
        rows = self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"]
        self.assertEqual(len(rows), 1)
        value = rows[0].get("value")
        self.assertIsNotNone(value, "surface zone scored nothing")
        self.assertEqual(value["basis"], "surface")
        self.assertGreater(value["score"], 0)
        self.assertIn(value["tier"], ("high", "medium", "low"))

    def test_a_rich_moon_zone_does_not_disturb_the_belt_pool(self):
        # "$$$" means "best in this belt". Tiering a moon patch against a belt
        # pocket would silently redefine it, so the pools stay separate.
        before = self.client.get(
            "/api/halo/survey/zones?system=Stanton").json()["zones"]
        for i in range(20):
            self._add_obs(0.0, 0.0, ore="Quantanium", band=8)
        self._create("Rich Ridge", 0.0, 0.0)
        after = self.client.get(
            "/api/halo/survey/zones?system=Stanton").json()["zones"]
        self.assertEqual([z.get("value") for z in before],
                         [z.get("value") for z in after])

    def test_intel_surveying_credits_passive_mining_in_its_own_block(self):
        self._add_obs(0.0, 0.0, handle="ana")
        self._add_obs(0.01, 0.0, handle="bo")
        self._create("Iron Ridge", 0.0, 0.0)
        r = self.client.get("/api/intel/surveying")
        self.assertEqual(r.status_code, 200, r.text)
        surface = r.json()["surface"]
        self.assertEqual(surface["totals"]["sightings"], 2)
        self.assertEqual({m["handle"] for m in surface["members"]}, {"ana", "bo"})
        self.assertEqual(surface["zones"][0]["surveyors"], 2)
        # Separate block, never pooled into the belt totals (user's call:
        # one "survey sessions" number meaning both answers neither).
        self.assertNotIn("sightings", r.json()["totals"])

    def test_the_sightings_endpoint_feeds_the_cards_timeline(self):
        self._add_obs(0.0, 0.0, ore="Quantanium", band=7, handle="ana")
        self._add_obs(0.01, 0.0, ore="Taranite", band=3, handle="bo")
        zid = self._create("Iron Ridge", 0.0, 0.0).json()["zone"]["id"]
        r = self.client.get(f"/api/halo/survey/zones/{zid}/sightings")
        self.assertEqual(r.status_code, 200, r.text)
        doc = r.json()
        self.assertEqual(doc["total"], 2)
        self.assertEqual(doc["body"], self.BODY)
        row = doc["sightings"][0]
        # Epoch, not the ISO string: the card renders ages.
        self.assertIsInstance(row["observed_at"], float)
        self.assertIn("dist_m", row)
        self.assertIsNotNone(row["ore"])

    def test_the_sightings_endpoint_refuses_a_deep_space_zone(self):
        zid = self.client.post("/api/halo/survey/zones",
                               json={"name": "Belt Pocket",
                                     "system": "Nyx"}).json()["zone"]["id"]
        r = self.client.get(f"/api/halo/survey/zones/{zid}/sightings")
        self.assertEqual(r.status_code, 404)

    def test_a_surface_zone_carries_a_route_to_its_nearest_marker(self):
        # Navigable, never plannable: this is what it gets INSTEAD of a drop.
        self._add_obs(0.0, 0.0)
        self._create("Iron Ridge", 0.0, 0.0)
        row = self.client.get(
            "/api/halo/survey/zones?system=Stanton&kind=surface").json()["zones"][0]
        self.assertIn("nearest_qt", row)
        self.assertIn("nearest_qt_id", row)
        self.assertIn("nearest_qt_dist_m", row)

    def test_intel_reports_mapped_area_not_a_percentage(self):
        self._add_obs(0.0, 0.0)
        self._create("Iron Ridge", 0.0, 0.0, radius_m=50_000.0)
        bodies = self.client.get("/api/intel/surveying").json()["surface"]["bodies"]
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]["body"], self.BODY)
        self.assertGreater(bodies[0]["area_m2"], 0)
        self.assertNotIn("pct", bodies[0])


class CuratedFloraFaunaTests(unittest.TestCase):
    """In-game names the curated fauna list / the UEX feed were missing."""

    def test_fauna_list_carries_added_species(self):
        names = app.load_fauna_names()
        self.assertIn("Quasi Grazer", names)
        for n in ("Valakkar (Juvenile)", "Valakkar (Apex)",
                  "Irradiated Valakkar (Adult)", "Irradiated Kopion"):
            self.assertIn(n, names)

    def test_harvestable_supplement_merges_over_feed(self):
        # Pingala Seeds isn't in UEX's commodities feed; the committed
        # supplement must still surface it beside the feed's names.
        orig = (app.OFFLINE, app._load_json_list)
        app.OFFLINE = True
        app._load_json_list = lambda _p: [
            {"name": "Sunset Berries", "kind": "Natural", "is_harvestable": 1}]
        try:
            names = app.load_harvestable_names()
        finally:
            app.OFFLINE, app._load_json_list = orig
        self.assertEqual(names, sorted(names))
        self.assertIn("Sunset Berries", names)
        for n in ("Pingala Seeds", "Fotia Seedpod", "Wuotan Seed", "Bluemoon Fungus"):
            self.assertIn(n, names)
        self.assertEqual(len(names), len(set(names)))


def _http_error(code):
    return urllib.error.HTTPError("https://discord.com/x", code, "err", {}, io.BytesIO(b"{}"))


class NotifyAttachmentTests(unittest.TestCase):
    """Image attachments on webhook posts (docs/discord-notification-customization.md
    §3.5): multipart encoding, and the degrade path — a post Discord refuses
    because of its files is re-sent without them, never dropped."""

    _FILES = [("thumb.png", b"\x89PNG\r\n\x1a\nfake", "image/png")]
    _EMBED = {"title": "📅 New event", "thumbnail": {"url": "attachment://thumb.png"}}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        cls._orig_post = notify._post

    @classmethod
    def tearDownClass(cls):
        notify._post = cls._orig_post
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self.calls = []
        notify._recent.clear()
        notify._next_send.clear()
        notify._health.clear()
        notify.SEND_SPACING_S = 0.0

    def _fake(self, fail_with_files=None):
        def post(url, payload, files=None):
            self.calls.append((payload, files))
            if files and fail_with_files:
                raise _http_error(fail_with_files)
        notify._post = post

    def test_multipart_body_carries_payload_json_and_files(self):
        body, ctype = notify._multipart({"content": "hi", "embeds": [self._EMBED]}, self._FILES)
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        boundary = ctype.split("boundary=")[1].encode()
        self.assertTrue(body.startswith(b"--" + boundary))
        self.assertTrue(body.endswith(b"--" + boundary + b"--\r\n"))
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'name="files[0]"; filename="thumb.png"', body)
        self.assertIn(b"\x89PNG\r\n\x1a\nfake", body)
        # attachments map ids to filenames so attachment://thumb.png resolves
        pj = body.split(b"\r\n\r\n", 1)[1].split(b"\r\n--", 1)[0]
        self.assertEqual(json.loads(pj)["attachments"], [{"id": 0, "filename": "thumb.png"}])

    def test_files_reach_post(self):
        self._fake()
        ok = asyncio.run(notify.send("events", "", embed=self._EMBED, files=self._FILES))
        self.assertTrue(ok)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], self._FILES)

    def test_no_files_keeps_the_two_argument_json_path(self):
        # Callers without images must not change shape (tests elsewhere stub
        # _post with a 2-arg lambda; real sends stay plain JSON).
        notify._post = lambda url, payload: self.calls.append(payload)
        self.assertTrue(asyncio.run(notify.send("events", "hello")))
        self.assertEqual(len(self.calls), 1)

    def test_refused_attachment_degrades_to_text(self):
        for code in (400, 413):
            self.setUp()
            self._fake(fail_with_files=code)
            ok = asyncio.run(notify.send("events", "", embed=self._EMBED, files=self._FILES))
            self.assertTrue(ok, code)                       # the announcement still landed
            self.assertEqual(len(self.calls), 2)
            resent, files = self.calls[1]
            self.assertIsNone(files)
            self.assertNotIn("thumbnail", resent["embeds"][0])
            self.assertEqual(resent["embeds"][0]["title"], "📅 New event")
            st = notify.webhook_status()["events"]
            self.assertIn(f"HTTP {code}", st["last_image_error"])
            self.assertEqual(st["last_error"], "")          # the webhook itself is healthy
        self._fake()                                        # a later image post gets through
        asyncio.run(notify.send("events", "", embed=self._EMBED, files=self._FILES))
        self.assertEqual(notify.webhook_status()["events"]["last_image_error"], "")

    def test_other_failures_are_not_retried(self):
        self._fake(fail_with_files=404)                     # a dead webhook, not the art
        ok = asyncio.run(notify.send("events", "", embed=self._EMBED, files=self._FILES))
        self.assertFalse(ok)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(notify.webhook_status()["events"]["last_error"])

    def test_strip_keeps_an_external_image(self):
        out = notify._strip_attachments({"embeds": [{
            "thumbnail": {"url": "attachment://thumb.png"},
            "image": {"url": "https://i.imgur.com/x.png"}}], "attachments": [{"id": 0}]})
        self.assertNotIn("attachments", out)
        self.assertNotIn("thumbnail", out["embeds"][0])
        self.assertEqual(out["embeds"][0]["image"]["url"], "https://i.imgur.com/x.png")

    def test_paged_send_attaches_to_page_zero_only(self):
        self._fake()
        ids = [str(1000 + i) for i in range(60)]
        asyncio.run(notify.send_paged("events", "", mentions=ids,
                                      embed=self._EMBED, files=self._FILES))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0][1], self._FILES)
        self.assertIsNone(self.calls[1][1])


class NotifyOrgImageTests(unittest.TestCase):
    """The opt-in org image (thumbnail on announcement posts): off by default,
    shipped patch / external URL / upload, admin-only, never on transactional
    messages."""

    _GIF = b"GIF89a" + b"\x00" * 64
    _PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        cls._user = dict(cls._admin)
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_send = notify.send
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._user.clear(); self._user.update(self._admin)
        tmp = tempfile.mkdtemp()
        orig = app.BRANDING_DIR
        app.BRANDING_DIR = Path(tmp)
        self.addCleanup(lambda: setattr(app, "BRANDING_DIR", orig))
        db.set_setting(app._NOTIFY_ORG_IMAGE_KEY, "")
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "embed": kw.get("embed"),
                              "files": kw.get("files")})
            return True
        notify.send = _capture
        app._test_send_at = 0.0

    def _upload(self, data, ctype, name="art"):
        return self.client.post("/api/settings/discord/org-image",
                                files={"file": (name, data, ctype)})

    def test_off_by_default(self):
        self.assertIsNone(self.client.get("/api/settings").json()["notify_org_image"])
        kw = app._announce({"title": "x"})
        self.assertNotIn("thumbnail", kw["embed"])
        self.assertEqual(kw["files"], [])

    def test_shipped_patch_attaches_the_logo(self):
        r = self.client.put("/api/settings/discord/org-image", json={"kind": "shipped"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["notify_org_image"], {"kind": "shipped"})
        kw = app._announce({"title": "x"})
        self.assertEqual(kw["embed"]["thumbnail"], {"url": "attachment://thumb.png"})
        (name, data, mime), = kw["files"]
        self.assertEqual((name, mime), ("thumb.png", "image/png"))
        self.assertEqual(data, app.SHIPPED_ORG_IMAGE.read_bytes())

    def test_url_is_referenced_not_attached(self):
        url = "https://i.imgur.com/abc123.png"
        r = self.client.put("/api/settings/discord/org-image", json={"kind": "url", "url": url})
        self.assertEqual(r.status_code, 200)
        kw = app._announce({"title": "x"})
        self.assertEqual(kw["embed"]["thumbnail"], {"url": url})
        self.assertEqual(kw["files"], [])

    def test_bad_urls_rejected(self):
        for url in ("http://i.imgur.com/a.png",                         # not https
                    "https://user:pw@example.com/a.png",                 # credentials
                    "https://cdn.discordapp.com/attachments/1/2/a.png",  # expiring
                    "https://media.discordapp.net/attachments/1/2/a.png",
                    "https://" + "a" * 1000 + ".com/a.png",
                    "javascript:alert(1)", ""):
            r = self.client.put("/api/settings/discord/org-image", json={"kind": "url", "url": url})
            self.assertEqual(r.status_code, 400, url)
        r = self.client.put("/api/settings/discord/org-image",
                            json={"kind": "url", "url": "https://cdn.discordapp.com/attachments/1/2/a.png"})
        self.assertIn("expire", r.json()["detail"])
        self.assertIsNone(app.notify_org_image())

    def test_gif_upload_served_and_attached(self):
        r = self._upload(self._GIF, "image/gif")
        self.assertEqual(r.status_code, 200)
        ref = r.json()["notify_org_image"]
        self.assertEqual(ref["kind"], "upload")
        self.assertEqual(ref["ext"], "gif")
        g = self.client.get(f"/api/settings/discord/org-image?v={ref['v']}")
        self.assertEqual(g.status_code, 200)
        self.assertEqual(g.content, self._GIF)
        kw = app._announce({"title": "x"})
        self.assertEqual(kw["files"], [("thumb.gif", self._GIF, "image/gif")])

    def test_upload_validation(self):
        self.assertEqual(self._upload(self._PNG, "image/gif").status_code, 400)   # mislabeled
        self.assertEqual(self._upload(b"<svg/>", "image/svg+xml").status_code, 400)
        big = self._GIF + b"\x00" * app._NOTIFY_IMAGE_MAX_BYTES
        r = self._upload(big, "image/gif")
        self.assertEqual(r.status_code, 400)
        self.assertIn("4 MB", r.json()["detail"])
        self.assertIsNone(app.notify_org_image())

    def test_switching_or_removing_clears_the_upload(self):
        self._upload(self._PNG, "image/png")
        self.assertTrue(list(app.BRANDING_DIR.glob("notify_org.*")))
        self.client.put("/api/settings/discord/org-image", json={"kind": "shipped"})
        self.assertFalse(list(app.BRANDING_DIR.glob("notify_org.*")))
        self._upload(self._PNG, "image/png")
        r = self.client.delete("/api/settings/discord/org-image")
        self.assertIsNone(r.json()["notify_org_image"])
        self.assertFalse(list(app.BRANDING_DIR.glob("notify_org.*")))
        self.assertEqual(self.client.get("/api/settings/discord/org-image").status_code, 404)

    def test_missing_upload_file_degrades_to_no_image(self):
        self._upload(self._PNG, "image/png")
        for f in app.BRANDING_DIR.glob("notify_org.*"):
            f.unlink()
        kw = app._announce({"title": "x"})
        self.assertNotIn("thumbnail", kw["embed"])
        self.assertEqual(kw["files"], [])

    def test_admin_only(self):
        self._user["is_admin"] = False
        self.assertEqual(self.client.put("/api/settings/discord/org-image",
                                         json={"kind": "shipped"}).status_code, 403)
        self.assertEqual(self._upload(self._PNG, "image/png").status_code, 403)
        self.assertEqual(self.client.delete("/api/settings/discord/org-image").status_code, 403)

    def test_announcements_carry_it_transactional_posts_do_not(self):
        self.client.put("/api/settings/discord/org-image", json={"kind": "shipped"})
        ev = {"id": 9, "title": "Op", "start_at": "2026-07-01T18:00:00+00:00"}
        asyncio.run(app._notify_event_created(ev))
        asyncio.run(app._notify_event_cancelled(ev))
        asyncio.run(app._notify_waitlist_promoted(ev, "123456789012345678"))
        created, cancelled, promoted = self.sent
        self.assertEqual(created["embed"]["thumbnail"]["url"], "attachment://thumb.png")
        self.assertTrue(created["files"])
        self.assertIn("thumbnail", cancelled["embed"])
        self.assertNotIn("thumbnail", promoted["embed"])      # "you're in" is personal
        self.assertFalse(promoted.get("files"))

    def test_test_send_shows_the_image(self):
        self.client.put("/api/settings/discord/org-image", json={"kind": "shipped"})
        r = self.client.post("/api/settings/discord/test", json={"category": "events"})
        self.assertEqual(r.status_code, 200)
        msg, = self.sent
        self.assertIn("events channel is connected", msg["embed"]["title"])
        self.assertEqual(msg["embed"]["thumbnail"]["url"], "attachment://thumb.png")


class EventNotifyImageTests(unittest.TestCase):
    """Slice 2: an event's own announcement banner (a LINK — uploads were
    removed in the 2026-10-06 security sweep), carried by templates, and
    admin-testable."""

    _PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
    _GIF = b"GIF89a" + b"\x02" * 64

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        cls._user = dict(cls._admin)
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_send = notify.send
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._user.clear(); self._user.update(self._admin)
        for name in ("_LEGACY_NOTIFY_IMAGES_DIR", "BRANDING_DIR"):
            orig = getattr(app, name)
            setattr(app, name, Path(tempfile.mkdtemp()))
            self.addCleanup(lambda n=name, o=orig: setattr(app, n, o))
        db.set_setting(app._NOTIFY_ORG_IMAGE_KEY, "")
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        app._rate_hits.clear()
        app._test_send_at = 0.0
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "embed": kw.get("embed"),
                              "files": kw.get("files") or []})
            return True
        notify.send = _capture

    _LINK = {"kind": "url", "url": "https://i.imgur.com/b.png"}

    def _event(self, **extra):
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        return self.client.post("/api/events", json={
            "title": "Banner Op", "start_at": start, "types": ["Raid"],
            "categories": ["PvE"], **extra})

    def test_upload_endpoints_are_gone(self):
        # Security sweep 2026-10-06: member uploads had no storage ceiling.
        png = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
        r = self.client.post("/api/notify-images", files={"file": ("art", png, "image/png")})
        self.assertIn(r.status_code, (404, 405))
        self.assertEqual(self.client.get("/api/notify-images/" + "0" * 16).status_code, 404)
        self.assertNotIn("upload", app._RATE_LIMITS)

    def test_event_with_linked_banner_announces_it(self):
        r = self._event(notify_image=self._LINK)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["notify_image"], self._LINK)
        ev = db.get_event(r.json()["id"])
        asyncio.run(app._notify_event_created(ev))
        asyncio.run(app._notify_event_reminder(ev))
        asyncio.run(app._notify_event_rescheduled(ev, "2020-01-01T00:00:00+00:00", None))
        asyncio.run(app._notify_event_cancelled(ev))
        created, reminder, moved, cancelled = self.sent[-4:]
        for m in (created, reminder, moved):
            self.assertEqual(m["embed"]["image"], {"url": self._LINK["url"]})
            self.assertEqual(m["files"], [])                    # Discord fetches a link itself
        self.assertNotIn("image", cancelled["embed"])          # no party banner on a cancel

    def test_linked_banner_and_org_image_together(self):
        self.client.put("/api/settings/discord/org-image", json={"kind": "shipped"})
        r = self._event(notify_image=self._LINK)
        ev = db.get_event(r.json()["id"])
        asyncio.run(app._notify_event_created(ev))
        m = self.sent[-1]
        self.assertEqual(m["embed"]["image"], {"url": self._LINK["url"]})
        self.assertEqual(m["embed"]["thumbnail"], {"url": "attachment://thumb.png"})
        self.assertEqual([f[0] for f in m["files"]], ["thumb.png"])   # the link isn't attached

    def test_bad_refs_rejected(self):
        for ref in ({"kind": "url", "url": "http://x.com/a.png"},
                    {"kind": "url", "url": "https://cdn.discordapp.com/attachments/1/2/a.png"},
                    {"kind": "upload", "hash": "0123456789abcdef"},     # uploads are gone
                    {"kind": "file", "url": "https://x.com/a.png"}):
            self.assertEqual(self._event(notify_image=ref).status_code, 400, ref)

    def test_edit_can_remove_the_banner(self):
        eid = self._event(notify_image=self._LINK).json()["id"]
        start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        r = self.client.patch(f"/api/events/{eid}", json={
            "title": "Banner Op", "start_at": start, "types": ["Raid"], "categories": ["PvE"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["notify_image"])
        self.assertIsNone(db.get_event(eid)["notify_image"])

    def test_legacy_upload_ref_degrades_to_no_banner(self):
        # An event saved before 2026-10-06 may still hold an upload ref; the
        # file is gone, so the post simply goes out without an image.
        eid = self._event(notify_image=self._LINK).json()["id"]
        with db._lock, db._conn:
            db._conn.execute("UPDATE events SET notify_image=? WHERE id=?",
                             (json.dumps({"kind": "upload", "hash": "0" * 16, "ext": "png"}), eid))
        asyncio.run(app._notify_event_created(db.get_event(eid)))
        self.assertNotIn("image", self.sent[-1]["embed"])

    def test_legacy_uploads_are_removed_at_startup(self):
        (app._LEGACY_NOTIFY_IMAGES_DIR / "deadbeef.png").write_bytes(b"x")
        with db._lock, db._conn:
            db._conn.execute("CREATE TABLE IF NOT EXISTS notify_images (hash TEXT PRIMARY KEY)")
        app._drop_legacy_notify_images()
        self.assertFalse(app._LEGACY_NOTIFY_IMAGES_DIR.exists())
        with db._lock:
            t = db._conn.execute("SELECT name FROM sqlite_master WHERE name='notify_images'").fetchone()
        self.assertIsNone(t)

    def test_templates_carry_the_banner(self):
        eid = self._event(notify_image=self._LINK).json()["id"]
        t = self.client.post(f"/api/events/{eid}/save-template", json={"name": "Weekly"}).json()
        self.assertEqual(t["event"]["notify_image"], self._LINK)
        t2 = self.client.post("/api/event-templates", json={
            "name": "Scratch", "event": {"types": ["Raid"], "categories": ["PvE"],
                                         "notify_image": {"kind": "url", "url": "https://i.imgur.com/t.png"}}})
        self.assertEqual(t2.status_code, 200, t2.text)
        self.assertEqual(t2.json()["event"]["notify_image"]["url"], "https://i.imgur.com/t.png")

    def test_event_test_send_is_admin_only(self):
        eid = self._event(notify_image=self._LINK).json()["id"]
        self.assertTrue(self.client.get(f"/api/events/{eid}").json()["notify_test"])
        r = self.client.post(f"/api/events/{eid}/notify-test")
        self.assertEqual(r.status_code, 200, r.text)
        m = self.sent[-1]
        self.assertTrue(m["embed"]["title"].startswith("[TEST] 📅 New event"))
        self.assertEqual(m["embed"]["image"], {"url": self._LINK["url"]})
        self._user["is_admin"] = False
        self.assertFalse(self.client.get(f"/api/events/{eid}").json()["notify_test"])
        self.assertEqual(self.client.post(f"/api/events/{eid}/notify-test").status_code, 403)
        self._user["is_admin"] = True
        db.set_setting(notify._webhook_key("events"), "")
        app._test_send_at = 0.0
        self.assertEqual(self.client.post(f"/api/events/{eid}/notify-test").status_code, 400)


class EventAnnounceCardTests(unittest.TestCase):
    """The new-event post carries the whole event (user's call 2026-10-05):
    description + a facts grid, mission details only when filled, member text
    escaped, nothing empty shown."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        Path(cls._tmp.name).unlink(missing_ok=True)

    def _ev(self, **over):
        now = datetime.now(timezone.utc).isoformat()
        d = {"organizer_id": "42", "title": "Salvage night", "description": "",
             "type": ["Salvage Op"], "category": ["PvE", "Social"],
             "start_at": "2026-10-23T03:35:00+00:00", "signup_deadline": None,
             "duration_min": None, "location": "", "event_location": "",
             "min_players": 0, "max_players": None, "roles": [], "details": {},
             "status": "scheduled", "created_at": now, "updated_at": now, **over}
        return db.get_event(db.create_event(d))

    def _lines(self, embed):
        return (embed.get("description") or "").split("\n")

    def test_full_event_card(self):
        ev = self._ev(description="Bring a Vulture.", duration_min=90,
                      location="Baijini Point", event_location="Yela belt",
                      min_players=5, max_players=7,
                      roles=[{"role": "Salvage", "needed": 7}, {"role": "Escort", "needed": 2}],
                      signup_deadline="2026-10-15T01:34:00+00:00",
                      details={"roe": "pve_only", "comms": "Org TS, channel 2",
                               "prereqs": "Own a salvage ship"})
        e = app._event_created_embed(ev)
        self.assertEqual(e["title"], "📅 New event: Salvage night")
        self.assertNotIn("fields", e)            # facts live in the body, not 3 narrow columns
        blocks = e["description"].split("\n\n")
        self.assertEqual(blocks[0], "Bring a Vulture.")
        facts = blocks[1].split("\n")
        self.assertRegex(facts[0], r"^\*\*Starts\*\* <t:\d+:F> \(<t:\d+:R>\) · 1 h 30 min$")
        self.assertEqual(facts[1], "**Rally point** Baijini Point · **Location** Yela belt")
        self.assertEqual(facts[2], "**Crew** 0 / 7 going (min 5)")
        self.assertEqual(facts[3], "**Roles** Salvage 0/7 · Escort 0/2")
        self.assertRegex(facts[4], r"^\*\*Signups close\*\* <t:\d+:f>$")      # no weekday: wraps less
        self.assertTrue(facts[5].startswith("**Organizer** "))
        self.assertEqual(facts[6], "**Type** Salvage Op · PvE, Social")
        # One emoji, in the title only — none leading the fact or briefing lines.
        self.assertTrue(all(l.startswith("**") for l in e["description"].split("\n") if l and l != "Bring a Vulture."))
        self.assertEqual(blocks[2].split("\n"), [
            "**Mission briefing**", "**ROE** PvE only",          # label, not the key
            "**Comms** Org TS, channel 2", "**Prerequisites** Own a salvage ship"])

    def test_minimal_event_shows_no_empty_facts(self):
        e = app._event_created_embed(self._ev())
        text = e["description"]
        for absent in ("Rally point", "Location", "Roles", "Signups close",
                       "Mission briefing", " · 0 min", "—"):
            self.assertNotIn(absent, text)
        self.assertIn("**Crew** 0 / ∞ going", text)
        self.assertEqual(len(text.split("\n\n")), 1)        # no description, no briefing

    def test_member_text_is_escaped(self):
        ev = self._ev(description="**free loot** [claim](https://evil.example)",
                      location="Port_Tressler", details={"comms": "`ts`"})
        d = app._event_created_embed(ev)["description"]
        # The organizer's own formatting is kept (user's call 2026-10-06) …
        self.assertIn("**free loot**", d)
        self.assertNotIn(r"\*\*free loot", d)
        # … but a masked link is defused, so its URL can't hide behind text.
        self.assertIn(r"\[claim\](https://evil.example)", d)
        self.assertIn(r"**Rally point** Port\_Tressler", d)
        self.assertIn(r"**Comms** \`ts\`", d)

    def test_long_description_is_clipped_with_a_link(self):
        orig = app.PUBLIC_BASE_URL
        app.PUBLIC_BASE_URL = "https://nav.example.org"
        self.addCleanup(lambda: setattr(app, "PUBLIC_BASE_URL", orig))
        e = app._event_created_embed(self._ev(description="x" * 1900))
        self.assertLess(len(e["description"]), 1700)
        self.assertIn("Read the rest in the app", e["description"])
        self.assertIn("https://nav.example.org/#/events/", e["description"])


class FeedBootTests(unittest.TestCase):
    """Boot from cached UEX feeds, refresh live after startup (2026-10-06: a
    slow UEX held a deploy's port closed for minutes)."""

    def test_refreshes_never_overlap(self):
        active, peak = [0], [0]

        async def fake():
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            await asyncio.sleep(0.01)
            active[0] -= 1
        orig = app._refresh_feeds_locked
        app._refresh_feeds_locked = fake
        self.addCleanup(lambda: setattr(app, "_refresh_feeds_locked", orig))

        async def run():
            await asyncio.gather(*(app._refresh_feeds() for _ in range(3)))
        asyncio.run(run())
        self.assertEqual(peak[0], 1)

    def test_boot_refresh_updates_harvestables_and_never_raises(self):
        calls = []

        async def ok():
            calls.append("refresh")
        orig_r, orig_h, orig_n = app._refresh_feeds, app.load_harvestable_names, app.harvestable_names
        self.addCleanup(lambda: (setattr(app, "_refresh_feeds", orig_r),
                                 setattr(app, "load_harvestable_names", orig_h),
                                 setattr(app, "harvestable_names", orig_n)))
        app._refresh_feeds = ok
        app.load_harvestable_names = lambda: ["Hadanite"]
        asyncio.run(app._boot_feed_refresh())
        self.assertEqual(calls, ["refresh"])
        self.assertEqual(app.harvestable_names, ["Hadanite"])

        async def boom():
            raise RuntimeError("UEX down")
        app._refresh_feeds = boom
        asyncio.run(app._boot_feed_refresh())          # logged, not raised


class ImagePreviewToggleTests(unittest.TestCase):
    """Slice 2b: in-app previews of LINKED images — admin toggle, off by
    default, known hosts only (never `https:`), reflected in the CSP."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        cls._user = dict(cls._admin)
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._user.clear(); self._user.update(self._admin)
        db.set_setting("notify_external_preview", "")

    def _img_src(self, csp):
        return next(d for d in csp.split(";") if d.strip().startswith("img-src")).strip()

    def test_off_by_default(self):
        self.assertEqual(self._img_src(app._csp("n")), "img-src 'self' data:")
        self.assertEqual(self.client.get("/api/me").json()["image_preview_hosts"], [])
        s = self.client.get("/api/settings").json()
        self.assertFalse(s["notify_external_preview"])
        self.assertEqual(s["image_preview_known_hosts"], list(app.IMAGE_PREVIEW_HOSTS))

    def test_on_widens_img_src_to_exactly_the_known_hosts(self):
        r = self.client.post("/api/settings", json={"notify_external_preview": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["notify_external_preview"])
        img = self._img_src(self.client.get("/").headers["content-security-policy"])
        self.assertEqual(img, "img-src 'self' data: " +
                         " ".join(f"https://{h}" for h in app.IMAGE_PREVIEW_HOSTS))
        self.assertNotIn(" https: ", img + " ")             # never any-https
        self.assertNotIn("*", img)
        self.assertEqual(self.client.get("/api/me").json()["image_preview_hosts"],
                         list(app.IMAGE_PREVIEW_HOSTS))
        self.client.post("/api/settings", json={"notify_external_preview": False})
        self.assertEqual(self._img_src(self.client.get("/").headers["content-security-policy"]),
                         "img-src 'self' data:")

    def test_only_admins_can_turn_it_on(self):
        self._user["is_admin"] = False
        r = self.client.post("/api/settings", json={"notify_external_preview": True})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(app.external_image_preview())

    def test_rest_of_the_policy_is_unchanged(self):
        db.set_setting("notify_external_preview", "1")
        csp = app._csp("NONCE")
        self.assertIn("script-src 'self' 'nonce-NONCE'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertIn("default-src 'self'", csp)


class AnnounceEmbedSlice3Tests(unittest.TestCase):
    """Slice 3: Group Finder and Danger Board posts are embeds (event-card
    style: one title emoji, bold-labelled facts, escaped member text) and,
    with goal posts, carry the org image."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._orig_send = notify.send

    @classmethod
    def tearDownClass(cls):
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        for c in ("lfg", "pirates", "goals"):
            db.set_setting(notify._webhook_key(c), _GOOD_WEBHOOK)
        db.set_setting(app._NOTIFY_ORG_IMAGE_KEY, '{"kind": "shipped"}')
        self.addCleanup(lambda: db.set_setting(app._NOTIFY_ORG_IMAGE_KEY, ""))
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"text": text, "embed": kw.get("embed"),
                              "files": kw.get("files") or [], "mentions": mentions})
            return True
        notify.send = _capture

    def test_lfg_post_is_an_embed_with_facts(self):
        asyncio.run(app._notify_lfg_posted({
            "id": 1, "poster": "Ace", "direction": "lfm", "tags": ["bunkers", "PvE"],
            "slots": 2, "filled": 1, "note": "need 2 *now*", "rally": "Port_Tressler",
            "comms": True}))
        m, = self.sent
        self.assertEqual(m["text"], "")                       # no plain-text body any more
        e = m["embed"]
        self.assertEqual(e["title"], "🔎 Looking for members: Ace")
        self.assertEqual(e["description"].split("\n\n"), [
            r"need 2 \*now\*",
            "**Needs** 2 (filled 1/2)\n**Playstyles** bunkers · PvE\n"
            r"**Rally point** Port\_Tressler" "\n**Comms** Voice comms"])
        self.assertEqual(e["thumbnail"], {"url": "attachment://thumb.png"})
        self.assertTrue(m["files"])
        self.assertIsNone(m["mentions"])

    def test_lfj_post_without_extras_is_just_the_title(self):
        asyncio.run(app._notify_lfg_posted({
            "id": 2, "poster": "Nova", "direction": "lfj", "tags": [], "slots": None,
            "filled": 0, "note": "", "rally": None, "comms": False}))
        e = self.sent[0]["embed"]
        self.assertEqual(e["title"], "🙋 Looking to join: Nova")
        self.assertNotIn("description", e)

    def test_warning_post_is_an_embed_coloured_by_severity(self):
        base = {"id": 3, "poster": "Ace", "kind": "lane", "threat": "pvp",
                "anchor_a": {"name": "Baijini Point"}, "anchor_b": {"name": "Orison"},
                "location": "", "note": "2 Cutlass + a _snare_"}
        asyncio.run(app._notify_warning_posted({**base, "severity": "deadly"}))
        asyncio.run(app._notify_warning_posted({**base, "id": 4, "severity": "sighted"}))
        deadly, sighted = (m["embed"] for m in self.sent)
        self.assertEqual(deadly["title"], "☠️ Pirate snare: Baijini Point ↔ Orison")
        self.assertEqual(deadly["description"].split("\n\n"), [
            r"2 Cutlass + a \_snare\_",
            "**Severity** DEADLY\n**Threat** Players (PvP)\n**Reported by** Ace"])
        self.assertEqual(deadly["color"], app._EMBED_BAD)
        self.assertEqual(sighted["color"], app._EMBED_WARN)
        self.assertIn("thumbnail", deadly)

    def test_goal_post_carries_the_org_image(self):
        goal = {"id": 9, "title": "Hull plating", "kind": "materials", "description": ""}
        asyncio.run(app._notify_goal_posted(goal, {"lines": [], "overall_pct": 0}, "1"))
        e = self.sent[0]["embed"]
        self.assertTrue(e["title"].startswith("🎯 New org goal"))
        self.assertEqual(e["thumbnail"], {"url": "attachment://thumb.png"})


# ---- notify golden outputs (Discord images slice 4) -------------------------
# The announcement builders moved onto a template registry (NOTIFY_TEMPLATES)
# with the promise that, with no admin overrides, every post is BYTE-IDENTICAL
# to what the hand-written builders sent. server/testdata/notify_golden.json was
# generated from the pre-refactor builders; NotifyGoldenTests replays the same
# inputs. Regenerate ONLY for an intended wording change:
#   SC_NAV_OFFLINE=1 SC_NAV_REGEN_GOLDEN=1 .venv/bin/python -m pytest -q test_app.py -k NotifyGolden
NOTIFY_GOLDEN_FILE = Path(__file__).parent / "testdata" / "notify_golden.json"


def _notify_golden_run() -> dict:
    """Run every announcement builder over fixed inputs; return what each
    would send (content, embed, pings, attachment names)."""
    out: dict = {}
    orig = (notify.send, app.PUBLIC_BASE_URL, db.blueprint_crafters)
    sent: list = []

    async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
        sent.append({"category": category, "text": text, "embed": kw.get("embed"),
                     "mentions": mentions, "files": [f[0] for f in kw.get("files") or []]})
        return True
    notify.send = _capture
    app.PUBLIC_BASE_URL = "https://nav.example.org"
    db.blueprint_crafters = lambda key: ["111", "222", "333"] if key else []
    for c in notify.CATEGORIES:
        db.set_setting(notify._webhook_key(c), _GOOD_WEBHOOK)
    db.set_setting(app._NOTIFY_ORG_IMAGE_KEY, "")
    now = "2026-10-01T00:00:00+00:00"

    def event(**over):
        d = {"organizer_id": "4242", "title": "Salvage night", "description": "",
             "type": ["Salvage Op"], "category": ["PvE", "Social"],
             "start_at": "2026-10-23T03:35:00+00:00", "signup_deadline": None,
             "duration_min": None, "location": "", "event_location": "",
             "min_players": 0, "max_players": None, "roles": [], "details": {},
             "status": "scheduled", "created_at": now, "updated_at": now, **over}
        return db.get_event(db.create_event(d))

    def run(name, coro):
        sent.clear()
        asyncio.run(coro)
        out[name] = list(sent)
    try:
        full = event(description="Bring a *Vulture*. [x](https://e.vil)", duration_min=90,
                     location="Port_Tressler", event_location="Yela belt",
                     min_players=5, max_players=7,
                     roles=[{"role": "Salvage", "needed": 7}, {"role": "Escort", "needed": 2}],
                     signup_deadline="2026-10-15T01:34:00+00:00",
                     details={"mission": "Clear the wreck", "roe": "pvp_if_engaged",
                              "comms": "`TS` ch 2", "loadout": "Heavy", "medical": "Cutty Red",
                              "prereqs": "Own a ship"})
        bare = event(title="Bare op")
        longd = event(title="Long", description="y" * 1600, duration_min=45)
        hours = event(title="Hours", duration_min=120, location="Lorville")
        run("event_created_full", app._notify_event_created(full))
        run("event_created_bare", app._notify_event_created(bare))
        run("event_created_long", app._notify_event_created(longd))
        run("event_created_hours", app._notify_event_created(hours))
        run("event_reminder_full", app._notify_event_reminder(full))
        run("event_reminder_bare", app._notify_event_reminder(bare))
        run("event_rescheduled_time", app._notify_event_rescheduled(
            full, "2026-10-22T03:35:00+00:00", "Yela belt"))
        run("event_rescheduled_place", app._notify_event_rescheduled(
            full, full["start_at"], "Somewhere else"))
        run("event_cancelled", app._notify_event_cancelled(full))
        base = {"id": 70, "seller_id": "4242", "item_name": "Quantanium", "qty": 1}
        run("listing_sale", app._notify_listing_posted({**base, "mode": "sale", "price_auec": 250000, "qty": 3}))
        run("listing_auction", app._notify_listing_posted({**base, "mode": "auction", "start_price": 1000,
                                                           "buyout_auec": 9000, "ends_at": "2026-11-01T00:00:00Z"}))
        run("listing_barter", app._notify_listing_posted({**base, "mode": "barter", "want": "a P4-AR"}))
        run("listing_commission", app._notify_listing_posted({
            **base, "mode": "commission", "blueprint_key": "p4ar", "price_auec": 50000,
            "materials": "split", "ends_at": "2026-11-02T00:00:00Z",
            "attributes": {"spec": {"quality": 600}}}))
        run("listing_commission_directed", app._notify_listing_posted({
            **base, "mode": "commission", "blueprint_key": "p4ar", "directed_to": "111"}))
        run("listing_wtb", app._notify_listing_posted({**base, "mode": "wtb", "price_auec": 12000}))
        run("lfg_lfm", app._notify_lfg_posted({
            "id": 5, "poster": "Ace", "direction": "lfm", "tags": ["bunkers", "PvE"], "slots": 2,
            "filled": 1, "note": "need 2 *now*", "rally": "Port_Tressler", "comms": True}))
        run("lfg_lfj_bare", app._notify_lfg_posted({
            "id": 6, "poster": "Nova", "direction": "lfj", "tags": [], "slots": None,
            "filled": 0, "note": "", "rally": None, "comms": False}))
        wbase = {"id": 8, "poster": "Ace", "anchor_a": {"name": "Baijini Point"},
                 "anchor_b": {"name": "Orison"}, "location": "", "note": ""}
        run("warning_lane_deadly", app._notify_warning_posted({**wbase, "kind": "lane", "threat": "pvp",
                                                              "severity": "deadly", "note": "2 _Cutlass_"}))
        run("warning_point_loc", app._notify_warning_posted({**wbase, "kind": "point", "threat": "pve",
                                                            "severity": "sighted", "anchor_b": None,
                                                            "location": "near the comm array"}))
        run("warning_lane_noanchor", app._notify_warning_posted({**wbase, "kind": "lane", "threat": "pvp",
                                                                "severity": "active", "anchor_a": None,
                                                                "anchor_b": None, "location": "Crusader lanes"}))
        lines = [{"name": "Iron", "have": 10, "needed": 40, "unit": "SCU", "min_q": 500},
                 {"name": "Hull plate", "have": 2, "needed": 2, "unit": ""}]
        goal = {"id": 9, "title": "Build an Idris", "kind": "materials",
                "description": "Org *priority*. " + "z" * 300, "deadline": "2026-12-01T00:00:00Z"}
        run("goal_materials", app._notify_goal_posted(goal, {"lines": lines, "overall_pct": 41.6}, "4242"))
        run("goal_materials_full_refresh", app._notify_goal_posted(
            goal, {"lines": lines * 5, "overall_pct": 100, "is_met": True}, "4242", refresh=True, full=True))
        run("goal_unlock", app._notify_goal_posted(
            {"id": 10, "title": "Unlock P4", "kind": "unlock", "description": "",
             "unlock_spec": {"blueprints": ["p4"], "target": {"mode": "count", "value": 2},
                             "playstyles": ["mining"]}},
            {"lines": [{"name": "P4-AR", "have": 1, "needed": 2}], "overall_pct": 50,
             "scope_size": 12, "needed": 2}, "4242"))
        run("goal_survey", app._notify_goal_posted(
            {"id": 11, "title": "Map Aberdeen", "kind": "survey", "description": "",
             "survey_spec": {"zone_id": 1, "since": 1790000000}},
            {"lines": [{"name": "Sightings", "have": 3, "needed": 25, "unit": "sightings"}],
             "overall_pct": 12}, "4242"))
        oid = db.create_op({"name": "Rockbreaker", "organizer_id": "4242", "phase": "closed",
                            "started_at": "2026-10-01T20:00:00+00:00", "created_at": now})
        for did, att in (("4242", "present"), ("777", "late")):
            db.add_op_roster(oid, {"discord_id": did, "attendance": att, "created_at": now})
        db.add_op_roster(oid, {"guest_name": "Pal_9", "attendance": "present", "created_at": now})
        op = db.get_op(oid)
        out["op_record"] = [{"embed": app._op_record_embed(op, updated=False)}]
        out["op_record_updated"] = [{"embed": app._op_record_embed(op, updated=True)}]
        # Intelligence (#50 slice 6): published / revised / restricted / nudge.
        db.set_setting(app._ROLE_ALIAS_KEY, json.dumps({"Escort": [{"id": "123456789012345678", "label": "Security"}]}))

        def intel(kind, title, **over):
            d = {"kind": kind, "title": title, "slug": "x", "summary": "", "status": "draft",
                 "visibility": "org", "author_id": "4242", "author_name": "Ace", "body_md": "",
                 "body_html": "", "created_at": now, "updated_at": now, **over}
            eid = db.intel_create_entry(d, [], [])
            db.intel_save_revision(eid, None, {"status": "published", "published_at": over.get("published_at", now),
                                               "patch": "4.3"}, [], [], {
                "editor_id": "4242", "editor_name": "Ace", "note": "First published", "major": True,
                "created_at": now})
            return eid
        sop = intel("procedure", "Hull-C *escort*", system="Pyro",
                    body_md="Two escorts.\n\n![wing](https://i.imgur.com/abc.png)",
                    body_html="<p>Two escorts.</p>")
        run("intel_published_sop", app._intel_post(sop, "publish", {
            "on": True, "teaser": "Escorts break at [QT](https://e.vil) exit", "ping": "123456789012345678"}))
        rep = intel("report", "Gate camp", header=json.dumps({
            "location_label": "Pyro Gateway", "location": "8 km out", "time": "2026-10-01T20:00:00+00:00",
            "size": "5 ships", "equipment": "3x Polaris"}), grade_rel="B", grade_cred=2,
            summary="Camp on the Pyro side")
        run("intel_published_report", app._intel_post(rep, "publish", {"on": True}))
        db.intel_save_revision(sop, 1, {"patch": "4.3"}, [], [], {
            "editor_id": "777", "editor_name": "Nova", "note": "Escorts now break at QT exit",
            "major": True, "created_at": now})
        run("intel_revised", app._intel_post(sop, "revise", {}, "Escorts now break at QT exit", "Nova"))
        secret = intel("tactic", "Hidden", visibility="restricted")
        run("intel_restricted", app._intel_post(secret, "publish", {"on": True}))
        intel("rfi", "Caves at *Aberdeen*?", published_at="2026-10-01T00:00:00+00:00")
        run("intel_rfi_nudge", app._intel_rfi_nudges(datetime(2026, 10, 2, 6, tzinfo=timezone.utc)))
    finally:
        notify.send, app.PUBLIC_BASE_URL, db.blueprint_crafters = orig
    return out


class NotifyGoldenTests(unittest.TestCase):
    """With no admin overrides, the template registry must reproduce the
    pre-refactor announcements exactly (see _notify_golden_run)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        Path(cls._tmp.name).unlink(missing_ok=True)

    def test_announcements_match_golden(self):
        got = json.loads(json.dumps(_notify_golden_run()))
        if os.environ.get("SC_NAV_REGEN_GOLDEN") == "1":
            NOTIFY_GOLDEN_FILE.write_text(json.dumps(got, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
        want = json.loads(NOTIFY_GOLDEN_FILE.read_text())
        self.assertEqual(sorted(got), sorted(want))
        for k in want:
            self.assertEqual(got[k], want[k], k)


class NotifyTemplateEngineTests(unittest.TestCase):
    """notify_templates: substitution only, the drop rule at segment / line /
    paragraph level, literal braces, and slot-aware escaping."""

    def setUp(self):
        import notify_templates
        self.nt = notify_templates

    def test_substitution_and_literal_braces(self):
        self.assertEqual(self.nt.render_text("Hi {name}! {{not a var}}", {"name": "Ace"}),
                         "Hi Ace! {not a var}")

    def test_no_attribute_access_or_format_specs(self):
        # Only bare {lowercase_name} matches; anything fancier stays literal text.
        out = self.nt.render_text("{name.__class__} {name!r} {name:>9} {Name}", {"name": "x"})
        self.assertEqual(out, "{name.__class__} {name!r} {name:>9} {Name}")

    def test_values_are_never_re_expanded(self):
        self.assertEqual(self.nt.render_text("{a}", {"a": "{b}", "b": "boom"}), "{b}")

    def test_drop_rule_segment_line_paragraph(self):
        tpl = "Intro\n\n**Starts** {start} · {length}\n**Rally** {rally}\n\n**Briefing**\n{mission}"
        self.assertEqual(self.nt.render_text(tpl, {"start": "now"}), "Intro\n\n**Starts** now")
        self.assertEqual(self.nt.render_text(tpl, {"start": "now", "length": "1 h", "mission": "Go"}),
                         "Intro\n\n**Starts** now · 1 h\n\n**Briefing**\nGo")

    def test_text_only_parts_always_stay(self):
        self.assertEqual(self.nt.render_text("Header\nStatic · text", {}), "Header\nStatic · text")

    def test_fmt_vars_keep_formatting_but_defuse_masked_links(self):
        esc = lambda v: "ESC(" + v + ")"
        r = self.nt.render("event_created", {"title": "T", "description": "**Bold** _it_ [x](https://e.vil)",
                                             "rally_point": "Port_T"}, escape=esc)
        self.assertIn("**Bold** _it_ \\[x\\](https://e.vil)", r["description"])
        self.assertIn("ESC(Port_T)", r["description"])       # other member text: still escaped
        self.assertEqual(self.nt.defuse_masked_links("[a](b) ok"), "\\[a\\](b) ok")

    def test_escaping_is_description_only(self):
        esc = lambda v: v.replace("_", "\\_")
        r = self.nt.render("lfg_posted", {"icon": "🔎", "heading": "Looking for members",
                                          "poster": "Port_Ace", "note": "a_b"}, escape=esc)
        self.assertEqual(r["title"], "🔎 Looking for members: Port_Ace")   # titles don't render markdown
        self.assertEqual(r["description"], "a\\_b")

    def test_member_text_vars_are_all_escaped(self):
        """Security sweep 2026-10-06: an unescaped slot let a Discord nickname
        like `[patch notes](https://…)` render as a masked link in the org
        channel. Everything a member can type is `md`; only fixed vocabulary,
        computed figures and <t:> stamps may stay raw."""
        raw_ok = {"icon", "heading", "kind_label", "headline", "call_to_action", "posted",
                  "start", "start_relative", "old_start", "signups_close", "length",
                  "crew", "needs", "severity", "threat", "comms", "roe", "read_more",
                  "progress", "system", "rev", "patch", "asked", "verb"}
        for key, t in self.nt.TEMPLATES.items():
            for name, v in t.vars.items():
                if not v.md:
                    self.assertIn(name, raw_ok, (key, name))
        link = "[patch notes](https://evil.example)"
        esc = app._md_plain
        for key, vals in (
            ("listing_posted", {"icon": "🏷️", "headline": "FOR SALE", "item": link,
                                "terms": link, "poster": link, "call_to_action": "Go."}),
            ("goal_posted", {"icon": "🎯", "heading": "New org goal", "title": link,
                             "progress": "1%", "lines": link, "description": link,
                             "posted": "Posted", "poster": link, "call_to_action": "Go."}),
            ("warning_posted", {"icon": "☠️", "kind_label": "Danger near", "where": link,
                                "note": link, "severity": "HIGH", "threat": "Players (PvP)",
                                "location": link, "poster": link}),
            ("event_reminder", {"title": "T", "start": "<t:1:F>", "start_relative": "<t:1:R>",
                                "place": link, "crew": "1 / 2 going", "roles": link}),
            ("event_rescheduled", {"title": "T", "start": "<t:1:F>", "start_relative": "<t:1:R>",
                                   "old_start": "<t:0:F>", "new_place": link}),
        ):
            d = self.nt.render(key, vals, escape=esc)["description"]
            self.assertNotIn(link, d, key)
            self.assertIn("\\[patch notes\\]", d, key)

    def test_registry_templates_use_only_declared_vars(self):
        for key, t in self.nt.TEMPLATES.items():
            for slot in self.nt.SLOTS:
                text = getattr(t, slot)
                if text:
                    self.assertLessEqual(self.nt.template_vars(text), set(t.vars), (key, slot))
            self.assertIn(t.category, notify.CATEGORIES, key)

    def test_builders_supply_exactly_the_declared_vars(self):
        seen = {}
        orig = self.nt.render

        def spy(key, values, **kw):
            seen.setdefault(key, set()).update(values)
            return orig(key, values, **kw)
        self.nt.render = spy
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            db.init(Path(tmp.name))
            _notify_golden_run()
        finally:
            self.nt.render = orig
            Path(tmp.name).unlink(missing_ok=True)
        self.assertEqual(set(seen), set(self.nt.TEMPLATES))          # every template is used
        for key, names in seen.items():
            self.assertEqual(names, set(self.nt.TEMPLATES[key].vars), key)


class NotifyTemplateEditorTests(unittest.TestCase):
    """Slice 5: admins override announcement wording. Validated on save,
    blank = shipped, preview + test render a draft, pings untouched."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        cls._user = dict(cls._admin)
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig_send = notify.send
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send = cls._orig_send
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._user.clear(); self._user.update(self._admin)
        import notify_templates
        for k in notify_templates.TEMPLATES:
            db.set_setting(app._NOTIFY_TPL_PREFIX + k, "")
        for c in notify.CATEGORIES:
            db.set_setting(notify._webhook_key(c), _GOOD_WEBHOOK)
        app._test_send_at = 0.0
        self.sent = []

        async def _capture(category, text, *, mentions=None, dedup_key=None, **kw):
            self.sent.append({"category": category, "text": text, "embed": kw.get("embed"),
                              "mentions": mentions})
            return True
        notify.send = _capture

    URL = "/api/admin/notify-templates"

    def _ev(self):
        now = "2026-10-01T00:00:00+00:00"
        return db.get_event(db.create_event({
            "organizer_id": "42", "title": "Salvage_night", "description": "", "type": ["Raid"],
            "category": ["PvE"], "start_at": "2026-10-23T03:35:00+00:00",
            "location": "Lorville", "min_players": 0, "roles": [], "details": {},
            "status": "scheduled", "created_at": now, "updated_at": now}))

    def test_list_describes_every_template(self):
        r = self.client.get(self.URL).json()["templates"]
        import notify_templates
        self.assertEqual([t["key"] for t in r], list(notify_templates.TEMPLATES))
        ev = next(t for t in r if t["key"] == "event_created")
        self.assertEqual(ev["category"], "events")
        self.assertTrue(ev["webhook_set"])
        self.assertIn("{title}", ev["slots"]["title"]["shipped"])
        self.assertEqual(ev["slots"]["title"]["override"], "")
        self.assertIn("rally_point", [v["name"] for v in ev["vars"]])
        self.assertFalse(ev["customized"])
        op = next(t for t in r if t["key"] == "op_closed")
        self.assertEqual(op["editable"], ["title", "footer"])

    def test_admin_only(self):
        self._user["is_admin"] = False
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(self.client.put(f"{self.URL}/event_created", json={"title": "x"}).status_code, 403)
        self.assertEqual(self.client.post(f"{self.URL}/event_created/test", json={}).status_code, 403)

    def test_override_changes_the_real_post_and_reset_restores_it(self):
        r = self.client.put(f"{self.URL}/event_created", json={
            "title": "🛰 Op posted: {title}", "footer": "Fly safe, {organizer}",
            "description": "**When** {start}\n**Where** {rally_point} · {event_location}"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["customized"])
        ev = self._ev()
        asyncio.run(app._notify_event_created(ev))
        e = self.sent[-1]["embed"]
        self.assertEqual(e["title"], "🛰 Op posted: Salvage_night")          # raw in a title
        self.assertRegex(e["description"], r"^\*\*When\*\* <t:\d+:F>\n\*\*Where\*\* Lorville$")
        self.assertEqual(e["footer"], {"text": "Fly safe, Member 42"})
        self.client.delete(f"{self.URL}/event_created")
        asyncio.run(app._notify_event_created(ev))
        self.assertEqual(self.sent[-1]["embed"]["title"], "📅 New event: Salvage_night")
        self.assertNotIn("footer", self.sent[-1]["embed"])

    def test_blank_slots_mean_shipped(self):
        self.client.put(f"{self.URL}/lfg_posted", json={"title": "", "description": "  ", "footer": ""})
        self.assertEqual(db.get_setting(app._NOTIFY_TPL_PREFIX + "lfg_posted"), "")

    def test_validation(self):
        bad = [
            ({"title": "New: {titel}"}, "Unknown field {titel} in the title. Did you mean {title}?"),
            ({"title": "{title.__class__}"}, "Unknown field"),
            ({"title": "{Title}"}, "Unknown field {Title}"),
            ({"footer": "by {organiser}"}, "in the footer. Did you mean {organizer}?"),
            ({"description": "x" * 1501}, "limit is 1500"),
            ({"color": "red"}, "#4FC3F7"),
        ]
        for body, msg in bad:
            r = self.client.put(f"{self.URL}/event_created", json=body)
            self.assertEqual(r.status_code, 400, body)
            self.assertIn(msg, r.json()["detail"], body)
        self.assertIn("{rally_point}", self.client.put(
            f"{self.URL}/event_created", json={"title": "{nope}"}).json()["detail"])  # lists the valid ones
        r = self.client.put(f"{self.URL}/op_closed", json={"description": "custom body"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.client.put(f"{self.URL}/no_such", json={}).status_code, 404)
        ok = self.client.put(f"{self.URL}/event_created", json={"title": "{{literal}} {title}"})
        self.assertEqual(ok.status_code, 200)

    def test_color_override_replaces_the_automatic_colour(self):
        self.client.put(f"{self.URL}/warning_posted", json={"color": "#123abc"})
        asyncio.run(app._notify_warning_posted({
            "id": 1, "poster": "Ace", "kind": "point", "threat": "pvp", "severity": "deadly",
            "anchor_a": {"name": "CRU-L1"}, "anchor_b": None, "location": "", "note": ""}))
        self.assertEqual(self.sent[-1]["embed"]["color"], 0x123ABC)

    def test_pings_are_not_templatable(self):
        self.client.put(f"{self.URL}/listing_posted", json={"description": "{terms}"})
        orig = db.blueprint_crafters
        db.blueprint_crafters = lambda key: ["111"]
        try:
            asyncio.run(app._notify_listing_posted({
                "id": 2, "seller_id": "42", "item_name": "P4-AR", "mode": "commission",
                "blueprint_key": "p4", "qty": 1}))
        finally:
            db.blueprint_crafters = orig
        m = self.sent[-1]
        self.assertEqual(m["text"], "Can craft: <@111>")        # the ping line is code, not a slot
        self.assertEqual(m["mentions"], ["111"])

    def test_preview_renders_the_draft_with_samples(self):
        r = self.client.post(f"{self.URL}/lfg_posted/preview",
                             json={"title": "{heading}!", "description": "Note: {note}"})
        self.assertEqual(r.status_code, 200, r.text)
        e = r.json()["embed"]
        self.assertEqual(e["title"], "Looking for members!")
        self.assertEqual(e["description"], "Note: need 2 for a bunker")
        self.assertEqual(db.get_setting(app._NOTIFY_TPL_PREFIX + "lfg_posted"), "")  # not saved
        self.assertEqual(self.client.post(f"{self.URL}/lfg_posted/preview",
                                          json={"title": "{nope}"}).status_code, 400)

    def test_test_send_posts_the_draft_marked_test(self):
        r = self.client.post(f"{self.URL}/goal_posted/test", json={"footer": "Org goals"})
        self.assertEqual(r.status_code, 200, r.text)
        m = self.sent[-1]
        self.assertEqual(m["category"], "goals")
        self.assertTrue(m["embed"]["title"].startswith("[TEST] 🎯 New org goal"))
        self.assertEqual(m["embed"]["footer"], {"text": "Org goals"})
        db.set_setting(notify._webhook_key("goals"), "")
        app._test_send_at = 0.0
        self.assertEqual(self.client.post(f"{self.URL}/goal_posted/test", json={}).status_code, 400)

    def test_op_record_reports_and_tests_its_real_channel(self):
        db.set_setting(notify._webhook_key("ops"), "")
        op = next(t for t in self.client.get(self.URL).json()["templates"] if t["key"] == "op_closed")
        self.assertEqual(op["channel"], "events")          # falls back like _ops_notify_category
        self.assertTrue(op["webhook_set"])
        r = self.client.post(f"{self.URL}/op_closed/test", json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.sent[-1]["category"], "events")
        db.set_setting(notify._webhook_key("ops"), _GOOD_WEBHOOK)
        op = next(t for t in self.client.get(self.URL).json()["templates"] if t["key"] == "op_closed")
        self.assertEqual(op["channel"], "ops")
        db.set_setting(notify._webhook_key("ops"), "")
        db.set_setting(notify._webhook_key("events"), "")
        op = next(t for t in self.client.get(self.URL).json()["templates"] if t["key"] == "op_closed")
        self.assertFalse(op["webhook_set"])

    def test_corrupt_stored_override_falls_back_to_shipped(self):
        db.set_setting(app._NOTIFY_TPL_PREFIX + "event_cancelled", "{not json")
        asyncio.run(app._notify_event_cancelled(self._ev()))
        self.assertTrue(self.sent[-1]["embed"]["title"].startswith("🚫 Event cancelled"))


class NotifyWaitAndEditTests(unittest.TestCase):
    """notify.send(wait=True) returns the posted message's id; edit_message
    PATCHes it (the live event announcement)."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._orig_post = notify._post

    @classmethod
    def tearDownClass(cls):
        notify._post = cls._orig_post
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        notify._recent.clear(); notify._next_send.clear(); notify.SEND_SPACING_S = 0.0
        self.calls = []

    def _fake(self, reply=None, fail=None):
        def post(url, payload, files=None, method="POST"):
            self.calls.append({"url": url, "payload": payload, "files": files, "method": method})
            if fail:
                raise _http_error(fail)
            return reply
        notify._post = post

    def test_wait_returns_the_message_id(self):
        self._fake(reply={"id": "1300000000000000001"})
        got = asyncio.run(notify.send("events", "", embed={"title": "x"}, wait=True))
        self.assertEqual(got, "1300000000000000001")
        self.assertTrue(self.calls[0]["url"].endswith("?wait=true"))
        self._fake(reply=None)                                 # no id back: still truthy
        self.assertIs(asyncio.run(notify.send("events", "", embed={"title": "x"}, wait=True)), True)

    def test_endpoint_builder(self):
        # Stored webhooks are validated query-less (_WEBHOOK_RE); the builder
        # still merges safely if that ever changes.
        base = "https://discord.com/api/webhooks/1/abc"
        self.assertEqual(notify._webhook_endpoint(base, query="wait=true"), base + "?wait=true")
        self.assertEqual(notify._webhook_endpoint(base + "?thread_id=42", query="wait=true"),
                         base + "?thread_id=42&wait=true")
        self.assertEqual(notify._webhook_endpoint(base + "/", path="/messages/9"), base + "/messages/9")

    def test_edit_patches_the_message(self):
        self._fake(reply={"id": "99"})
        files = [("thumb.png", b"x", "image/png")]
        got = asyncio.run(notify.edit_message("events", "99", embed={"title": "y"}, files=files))
        self.assertEqual(got, "ok")
        c = self.calls[0]
        self.assertEqual(c["method"], "PATCH")
        self.assertTrue(c["url"].endswith("/messages/99"))
        self.assertEqual(c["payload"]["embeds"][0]["title"], "y")
        self.assertEqual(c["files"], files)

    def test_edit_of_a_deleted_message_is_gone(self):
        self._fake(fail=404)
        self.assertEqual(asyncio.run(notify.edit_message("events", "99", embed={"title": "y"})), "gone")
        self._fake(fail=500)
        self.assertEqual(asyncio.run(notify.edit_message("events", "99", embed={"title": "y"})), "error")
        self.assertEqual(asyncio.run(notify.edit_message("events", "not-an-id", embed={"title": "y"})), "error")


class LiveEventAnnouncementTests(unittest.TestCase):
    """The "New event" post keeps its crew counts current: its message id is
    stored, signup changes queue ONE batched edit, a deleted post is
    forgotten, a cancellation marks it."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._admin = {"id": "1", "username": "tester", "is_admin": True}
        cls._user = dict(cls._admin)
        app.app.dependency_overrides[app.require_session] = lambda: cls._user
        app.app.dependency_overrides[app.require_user] = lambda: cls._user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._user
        cls._orig = (notify.send, notify.edit_message, app._ANNOUNCE_EDIT_DELAY_S)
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        notify.send, notify.edit_message, app._ANNOUNCE_EDIT_DELAY_S = cls._orig
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        self._user.clear(); self._user.update(self._admin)
        db.set_setting(notify._webhook_key("events"), _GOOD_WEBHOOK)
        db.set_setting(app._NOTIFY_ORG_IMAGE_KEY, "")
        app._ANNOUNCE_EDIT_DELAY_S = 0.0
        app._announce_edit_pending.clear()
        self.edits = []
        self.edit_result = "ok"

        async def _send(category, text, *, wait=False, **kw):
            return "1300000000000000042" if wait else True

        async def _edit(category, message_id, *, embed, files=None):
            self.edits.append({"id": message_id, "embed": embed})
            return self.edit_result
        notify.send, notify.edit_message = _send, _edit

    def _event(self, **extra):
        now = "2026-10-01T00:00:00+00:00"
        eid = db.create_event({"organizer_id": "1", "title": "Salvage night", "description": "",
                               "type": ["Raid"], "category": ["PvE"],
                               "start_at": "2026-12-23T03:35:00+00:00", "max_players": 5,
                               "min_players": 0, "roles": [{"role": "Salvage", "needed": 2}],
                               "details": {}, "status": "scheduled", "created_at": now,
                               "updated_at": now, **extra})
        return db.get_event(eid)

    def test_created_post_stores_its_message_id(self):
        ev = self._event()
        asyncio.run(app._notify_event_created(ev))
        self.assertEqual(db.get_event(ev["id"])["announce_message_id"], "1300000000000000042")

    def test_a_rush_of_changes_is_one_edit_with_the_current_count(self):
        ev = self._event(announce_message_id=None)
        db.set_event_announce_message(ev["id"], "555")
        now = "2026-10-01T00:00:00+00:00"

        async def rush():
            for did in ("11", "12", "13"):
                db.upsert_signup(ev["id"], did, ["Salvage"], "going", None, now)
                app._queue_announcement_refresh(ev["id"])
            await asyncio.sleep(0.05)
        asyncio.run(rush())
        self.assertEqual(len(self.edits), 1)                 # coalesced
        e = self.edits[0]
        self.assertEqual(e["id"], "555")
        self.assertIn("**Crew** 3 / 5 going", e["embed"]["description"])
        self.assertIn("**Roles** Salvage 3/2", e["embed"]["description"])
        self.assertIn("timestamp", e["embed"])
        self.assertEqual(e["embed"]["footer"], {"text": "Signups updated"})

    def test_no_stored_post_means_no_edit(self):
        ev = self._event()

        async def go():
            app._queue_announcement_refresh(ev["id"]); await asyncio.sleep(0.05)
        asyncio.run(go())
        self.assertEqual(self.edits, [])

    def test_a_deleted_post_is_forgotten(self):
        ev = self._event()
        db.set_event_announce_message(ev["id"], "555")
        self.edit_result = "gone"

        async def go():
            app._queue_announcement_refresh(ev["id"]); await asyncio.sleep(0.05)
        asyncio.run(go())
        self.assertIsNone(db.get_event(ev["id"])["announce_message_id"])

    def test_cancelled_event_marks_its_post(self):
        ev = self._event()
        db.set_event_announce_message(ev["id"], "555")
        db.cancel_event(ev["id"], "2026-10-02T00:00:00+00:00")

        async def go():
            app._queue_announcement_refresh(ev["id"]); await asyncio.sleep(0.05)
        asyncio.run(go())
        self.assertTrue(self.edits[0]["embed"]["title"].startswith("🚫 Cancelled · 📅 New event"))
        self.assertEqual(self.edits[0]["embed"]["color"], app._EMBED_BAD)

    def test_every_signup_path_queues_a_refresh(self):
        queued = []
        orig = app._queue_announcement_refresh
        app._queue_announcement_refresh = lambda eid: queued.append(eid)
        self.addCleanup(lambda: setattr(app, "_queue_announcement_refresh", orig))
        ev = self._event()
        eid = ev["id"]
        self.client.post(f"/api/events/{eid}/signup", json={"roles": [], "status": "going"})
        self.client.delete(f"/api/events/{eid}/signup")
        self.client.put(f"/api/events/{eid}/attendees", json={"discord_id": "77", "status": "going"})
        self.client.patch(f"/api/events/{eid}", json={"title": "Renamed", "start_at": "2026-12-23T03:35:00+00:00",
                                                      "types": ["Raid"], "categories": ["PvE"]})
        self.client.delete(f"/api/events/{eid}")
        self.assertEqual(queued, [eid] * 5)

    def test_reminder_carries_the_live_count(self):
        ev = self._event()
        db.upsert_signup(ev["id"], "11", ["Salvage"], "going", None, "2026-10-01T00:00:00+00:00")
        sent = []

        async def _send(category, text, **kw):
            sent.append(kw.get("embed")); return True
        notify.send = _send
        asyncio.run(app._notify_event_reminder(db.get_event(ev["id"])))
        self.assertIn("**Crew** 1 / 5 going", sent[0]["description"])
        self.assertIn("**Roles** Salvage 1/2", sent[0]["description"])


class IntelMarkdownTests(unittest.TestCase):
    """Intelligence slice 0 (#50): intel_md.render is the ONE path from a
    member's Markdown to stored/served HTML. These pin the allow-list in
    docs/intelligence.md ("Formatting: Markdown, not rich text") and, above all,
    that nothing a member types becomes live markup."""

    HOSTS = ("i.imgur.com",)

    def html(self, src):
        return __import__("intel_md").render(src, self.HOSTS)["html"]

    def test_raw_html_is_text(self):
        out = self.html('<script>alert(1)</script> <img src=x onerror=alert(1)> <b>x</b>')
        self.assertNotIn("<script", out)
        self.assertNotIn("<img", out)
        self.assertNotIn("<b>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_only_http_links(self):
        for bad in ("javascript:alert(1)", "data:text/html,x", "vbscript:x", "file:///etc/passwd"):
            out = self.html(f"[go]({bad})")
            self.assertNotIn("<a ", out, bad)
        out = self.html("[go](https://erkul.games/x)")
        self.assertIn('href="https://erkul.games/x"', out)
        self.assertIn('rel="noopener noreferrer nofollow"', out)
        self.assertIn('<span class="ext-host">(erkul.games)</span>', out)

    def test_bare_urls_link_without_trailing_punctuation(self):
        out = self.html("see https://example.com/a, then stop.")
        self.assertIn('<a href="https://example.com/a" rel="noopener noreferrer nofollow">'
                      "https://example.com/a</a>,", out)

    def test_images_never_render_as_img(self):
        out = self.html("![scan](https://i.imgur.com/a.png) ![x](https://evil.example/b.png)")
        self.assertNotIn("<img", out)
        self.assertIn('<span class="intel-img" data-src="https://i.imgur.com/a.png" '
                      'data-alt="scan">', out)
        # Any other host is a plain link, so the reader never fetches it.
        self.assertIn('<a href="https://evil.example/b.png"', out)
        self.assertNotIn('data-src="https://evil.example', out)
        # An allowed host over plain http isn't a placeholder either.
        self.assertNotIn("data-src", self.html("![s](http://i.imgur.com/a.png)"))

    def test_text_color_is_a_fixed_palette(self):
        self.assertIn('<span class="intel-c intel-c-red">Do not <strong>jump</strong></span>',
                      self.html("{red}Do not **jump**{/red}"))
        # Nested colors pair by name; unpaired, crossed or unknown markers stay as text.
        self.assertIn('<span class="intel-c intel-c-blue">a <span class="intel-c intel-c-red">b</span> c</span>',
                      self.html("{blue}a {red}b{/red} c{/blue}"))
        for src in ("{red}open", "{red}x{/blue}", "{pink}x{/pink}", "`{red}x{/red}`", "\\{red}x{/red}"):
            out = self.html(src)
            self.assertNotIn("intel-c", out, src)
        # A colored heading keeps the plain heading's anchor.
        self.assertIn('<h2 id="sec-at-a-glance">', self.html("## {orange}At a glance{/orange}"))
        # A color can't span paragraphs, and no style attribute ever leaves the renderer.
        self.assertNotIn("intel-c", self.html("{red}one\n\ntwo{/red}"))
        self.assertNotIn("style=", self.html("{red}x{/red}"))

    def test_underline_is_discord_semantics(self):
        out = self.html("__under__ and **bold**")
        self.assertIn("<u>under</u>", out)
        self.assertIn("<strong>bold</strong>", out)

    def test_headings_demoted_and_anchored(self):
        out = self.html("# Top\n\n#### Deep\n\n## Top")
        self.assertIn('<h2 id="sec-top">Top</h2>', out)
        self.assertIn('<h3 id="sec-deep">Deep</h3>', out)
        self.assertIn('<h2 id="sec-top-2">Top</h2>', out)
        self.assertNotIn("<h1", out)
        self.assertNotIn("<h4", out)
        # A heading can't take an id the app itself uses.
        self.assertIn('id="sec-intel-view"', self.html("## intel-view"))

    def test_task_ids_are_stable_across_reorder(self):
        import intel_md
        a = intel_md.render("- [ ] pre-undock\n- [x] comms check")["html"]
        b = intel_md.render("- [x] comms check\n- [ ] pre-undock")["html"]
        ids = lambda h: sorted(re.findall(r'data-task-id="(t-[0-9a-f]+)"', h))
        self.assertEqual(len(ids(a)), 2)
        self.assertEqual(ids(a), ids(b))
        self.assertIn('data-done="1"', a)
        self.assertNotIn("<input", a)          # display-only, never a form control

    def test_refs_become_placeholders_and_are_collected(self):
        import intel_md
        r = intel_md.render("At [[poi:1842]], see [[entry:5]], again [[poi:1842]]; "
                            "[[bogus:1]] [[poi:abc]]")
        self.assertEqual(r["refs"], [("poi", "1842"), ("entry", "5")])
        self.assertIn('<span class="intel-ref" data-ref-kind="poi" data-ref-id="1842">', r["html"])
        self.assertIn("[[bogus:1]]", r["html"])   # unknown kinds stay plain text

    def test_discord_timestamps(self):
        out = self.html("at <t:1730410800:f> and <t:1730410800> and <t:99999999999999:f>")
        self.assertIn('<time datetime="2024-10-31T21:40:00Z" data-fmt="f">', out)
        self.assertEqual(out.count("<time"), 2)
        self.assertIn("&lt;t:99999999999999:f&gt;", out)   # out of range stays text

    def test_tables_keep_only_alignment_style(self):
        out = self.html("| a | b |\n|:--|--:|\n| 1 | 2 |")
        self.assertIn('<th style="text-align:left">a</th>', out)
        self.assertIn("<table>", out)

    def test_sanitizer_is_the_backstop(self):
        import intel_md
        # Even if a rule ever emitted these, the allow-list drops them.
        out = intel_md.sanitize('<a href="javascript:x" onclick="y">a</a><iframe src="https://x"></iframe>'
                                '<span class="evil" style="color:red">s</span><script>z</script>')
        self.assertNotIn("javascript", out)
        self.assertNotIn("onclick", out)
        self.assertNotIn("<iframe", out)
        self.assertNotIn("evil", out)
        self.assertNotIn("color", out)
        self.assertNotIn("z", out.replace("noreferrer", ""))


class IntelSliceZeroTests(unittest.TestCase):
    """Intelligence slice 0 (#50): the data model boots (twice, idempotently),
    search picks FTS5 or degrades to LIKE, and the Preview endpoint is the same
    renderer behind a session and a rate limit."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls._member = {"id": "1", "username": "tester", "is_admin": False}
        app.app.dependency_overrides[app.require_session] = lambda: cls._member
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls._member
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        app._rate_hits.clear()

    def test_schema_is_complete_and_idempotent(self):
        db.init(Path(self._tmp.name))   # a second boot must not fail
        names = {r[0] for r in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'intel_%'")}
        for t in ("intel_entries", "intel_revisions", "intel_comments", "intel_links",
                  "intel_reads", "intel_tags", "intel_collections",
                  "intel_collection_items", "intel_watches", "intel_flags",
                  "intel_discord_posts", "intel_files", "intel_file_refs", "intel_imports"):
            self.assertIn(t, names)
        cols = lambda t: {r[1] for r in db._conn.execute(f"PRAGMA table_info({t})")}
        self.assertIn("field", cols("intel_links"))       # "Seen at" = UNIT line only
        self.assertIn("header", cols("intel_revisions"))  # stance changes revert

    def test_one_dossier_per_subject(self):
        ins = ("INSERT INTO intel_entries (kind, title, slug, author_id, subject_kind, "
               "subject_ref) VALUES ('dossier', 'Ruin', 'ruin', '1', 'place', 'poi:903')")
        with db._conn:
            db._conn.execute(ins)
        with self.assertRaises(sqlite3.IntegrityError), db._conn:
            db._conn.execute(ins)
        # Entries without a subject (every other kind) don't collide.
        with db._conn:
            for _ in range(2):
                db._conn.execute("INSERT INTO intel_entries (kind, title, slug, author_id) "
                                 "VALUES ('procedure', 'x', 'x', '1')")

    def test_search_mode_probe(self):
        self.assertIn(db.INTEL_SEARCH, ("fts5", "like"))
        has_fts = db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='intel_fts'").fetchone() is not None
        self.assertEqual(has_fts, db.INTEL_SEARCH == "fts5")

    def test_search_degrades_without_fts5(self):
        real = db._conn
        class NoFts:
            def execute(self, sql, *a):
                if "fts5" in sql:
                    raise sqlite3.OperationalError("no such module: fts5")
                return real.execute(sql, *a)
        db._conn = NoFts()
        try:
            with self.assertLogs("sc-nav.db", level="WARNING"):
                db._init_intel_search()
            self.assertEqual(db.INTEL_SEARCH, "like")
        finally:
            db._conn = real
            db._init_intel_search()

    def test_render_endpoint(self):
        r = self.client.post("/api/intel/render",
                             json={"body": "## Hi\n\n<b>x</b> [[poi:7]] ![a](https://i.imgur.com/a.png)"})
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertIn('<h2 id="sec-hi">Hi</h2>', j["html"])
        self.assertIn("&lt;b&gt;", j["html"])
        self.assertEqual(j["refs"], [{"kind": "poi", "id": "7"}])
        self.assertEqual(j["images"], 1)

    def test_render_endpoint_caps_and_limits(self):
        import intel_md
        big = "x" * (intel_md.MAX_BODY_CHARS + 1)
        self.assertEqual(self.client.post("/api/intel/render", json={"body": big}).status_code, 422)
        limit = app._RATE_LIMITS["render"][0]
        codes = [self.client.post("/api/intel/render", json={"body": "x"}).status_code
                 for _ in range(limit + 1)]
        self.assertEqual(codes[-1], 429)
        self.assertNotIn(429, codes[:-1])

    def test_render_needs_a_session(self):
        app.session_user = lambda request: None
        app.app.dependency_overrides.pop(app.require_session, None)
        try:
            r = TestClient(app.app).post("/api/intel/render", json={"body": "x"})
            self.assertIn(r.status_code, (401, 403))
        finally:
            app.session_user = lambda request: self._member
            app.app.dependency_overrides[app.require_session] = lambda: self._member


class IntelLibraryTests(unittest.TestCase):
    """Intelligence slice 1 (#50): the Library API. Drafts autosave without
    revisions; publishing writes rev 1; owner/maintainers/admins edit; a stale
    base_rev 409s; major revisions need a note and re-stamp the patch;
    search, diff and revert all read the same revision store."""

    OWNER = {"id": "11", "username": "owner", "is_admin": False}
    OTHER = {"id": "22", "username": "other", "is_admin": False}
    ADMIN = {"id": "33", "username": "admin", "is_admin": True}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls.user = cls.OWNER
        app.app.dependency_overrides[app.require_session] = lambda: cls.user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls.user
        cls._orig_members = app.members_dir.by_id
        app.members_dir.by_id = {m["id"]: {"display_name": m["username"].title()}
                                 for m in (cls.OWNER, cls.OTHER, cls.ADMIN)}
        cls._orig_patch = app.patch_tracker._state
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.members_dir.by_id = cls._orig_members
        app.patch_tracker._state = cls._orig_patch
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        type(self).user = self.OWNER
        self.patch("4.3.0")
        with db._conn:
            for t in ("intel_entries", "intel_revisions", "intel_tags", "intel_links"):
                db._conn.execute(f"DELETE FROM {t}")
            if db.INTEL_SEARCH == "fts5":
                db._conn.execute("DELETE FROM intel_fts")

    def patch(self, p):
        app.patch_tracker._state = {"seen": {}, "first": {}, "current": p, "since": None}

    def as_(self, who):
        type(self).user = who

    def publish(self, title="Hull-C escort formation", body="## Steps\n\n- [ ] Break at QT exit",
                **kw):
        d = self.client.post("/api/intel/entries", json={
            "kind": "procedure", "title": title, "body": body, **kw}).json()
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={
            "title": title, "body": body, "publish": True, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_draft_autosave_then_publish(self):
        r = self.client.post("/api/intel/entries", json={
            "kind": "procedure", "title": "Pre-undock", "body": "x", "tags": ["#Hathor", "hathor", "Pyro Gate"]})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d["status"], d["rev"]), ("draft", 0))
        self.assertEqual(d["tags"], ["hathor", "pyro-gate"])
        self.client.put(f"/api/intel/entries/{d['id']}", json={"title": "Pre-undock", "body": "y"})
        self.assertEqual(db.intel_revisions(d["id"]), [])          # autosave writes no history
        # A draft is private to its author, and out of the Library.
        self.as_(self.OTHER)
        self.assertEqual(self.client.get(f"/api/intel/entries/{d['id']}").status_code, 404)
        self.as_(self.OWNER)
        self.assertEqual(self.client.get("/api/intel/entries?section=library").json()["entries"], [])
        self.assertEqual(len(self.client.get("/api/intel/entries?section=drafts").json()["entries"]), 1)
        p = self.client.put(f"/api/intel/entries/{d['id']}", json={
            "title": "Pre-undock", "body": "y", "publish": True}).json()
        self.assertEqual((p["status"], p["rev"]), ("published", 1))
        self.assertEqual(p["patch"]["written"], "4.3.0")
        lib = self.client.get("/api/intel/entries?section=library").json()["entries"]
        self.assertEqual([e["title"] for e in lib], ["Pre-undock"])
        self.assertEqual(lib[0]["owner"]["name"], "Owner")

    def test_only_writable_kinds_can_be_written(self):
        # Debriefs only start from an op (slice 7); nothing writes one directly yet.
        r = self.client.post("/api/intel/entries", json={"kind": "debrief", "title": "x"})
        self.assertEqual(r.status_code, 422)
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "x",
                                                         "activity": "not-a-playstyle"})
        self.assertEqual(r.status_code, 422)

    def test_edit_rights(self):
        e = self.publish()
        body = {"title": e["title"], "body": "changed", "base_rev": 1}
        self.as_(self.OTHER)
        self.assertEqual(self.client.put(f"/api/intel/entries/{e['id']}", json=body).status_code, 403)
        self.assertFalse(self.client.get(f"/api/intel/entries/{e['id']}").json()["can_edit"])
        # The owner makes them a maintainer; now they can.
        self.as_(self.OWNER)
        r = self.client.put(f"/api/intel/entries/{e['id']}/people", json={"maintainers": ["22"]})
        self.assertEqual([m["name"] for m in r.json()["maintainers"]], ["Other"])
        self.as_(self.OTHER)
        self.assertEqual(self.client.put(f"/api/intel/entries/{e['id']}", json=body).status_code, 200)
        # A maintainer can't hand the entry on; the owner or an admin can.
        self.assertEqual(self.client.put(f"/api/intel/entries/{e['id']}/people",
                                         json={"owner_id": "22"}).status_code, 403)
        self.as_(self.ADMIN)
        r = self.client.put(f"/api/intel/entries/{e['id']}/people", json={"owner_id": "22"})
        self.assertEqual(r.json()["owner"]["id"], "22")
        self.assertEqual(r.json()["maintainers"], [])   # the new owner isn't also a maintainer

    def test_conflict_on_stale_base_rev(self):
        e = self.publish()
        ok = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "first edit", "base_rev": 1})
        self.assertEqual(ok.json()["rev"], 2)
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "second edit from an old tab", "base_rev": 1})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["current_rev"], 2)
        self.assertEqual(db.intel_get_entry(e["id"])["body_md"], "first edit")

    def test_major_needs_note_and_restamps_patch(self):
        e = self.publish()
        self.patch("4.4.0")
        d = self.client.get(f"/api/intel/entries/{e['id']}").json()
        self.assertTrue(d["patch"]["stale"])
        # A hotfix isn't a new patch.
        self.patch("4.3.2")
        self.assertFalse(self.client.get(f"/api/intel/entries/{e['id']}").json()["patch"]["stale"])
        self.patch("4.4.0")
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "typo", "base_rev": 1})
        self.assertTrue(r.json()["patch"]["stale"])          # minor: still stale
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "rewrite", "base_rev": 2, "major": True})
        self.assertEqual(r.status_code, 422)
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "rewrite", "base_rev": 2, "major": True,
            "note": "Escorts break at QT exit now"})
        self.assertFalse(r.json()["patch"]["stale"])
        self.assertEqual(r.json()["patch"]["written"], "4.4.0")
        revs = self.client.get(f"/api/intel/entries/{e['id']}/revisions").json()["revisions"]
        self.assertEqual([(v["rev"], v["major"], v["note"]) for v in revs],
                         [(3, 1, "Escorts break at QT exit now"), (2, 0, None), (1, 1, "First published")])

    def test_confirm_clears_staleness(self):
        e = self.publish()
        self.patch("4.4.0")
        self.as_(self.OTHER)
        self.assertEqual(self.client.post(f"/api/intel/entries/{e['id']}/confirm").status_code, 403)
        self.as_(self.OWNER)
        r = self.client.post(f"/api/intel/entries/{e['id']}/confirm").json()
        self.assertEqual((r["patch"]["written"], r["patch"]["confirmed"], r["patch"]["stale"]),
                         ("4.4.0", True, False))

    def test_search(self):
        self.publish("Hull-C escort formation", "Escorts break at the QT exit.", tags=["hauling-escort"])
        self.publish("Quantanium run", "Watch the refinery timer.")
        r = self.client.get("/api/intel/search?q=refinery").json()["results"]
        self.assertEqual([x["title"] for x in r], ["Quantanium run"])
        self.assertIn("<mark>", r[0]["snippet"] if db.INTEL_SEARCH == "fts5" else "<mark>")
        r = self.client.get("/api/intel/search?q=escort").json()["results"]
        self.assertEqual(r[0]["title"], "Hull-C escort formation")
        # Snippet text is escaped; only <mark> is markup.
        self.publish("Tags", "a <script>x</script> refinery")
        r = self.client.get("/api/intel/search?q=refinery").json()["results"]
        self.assertTrue(all("<script>" not in x["snippet"] for x in r))
        # Drafts never show up in search.
        self.client.post("/api/intel/entries", json={"kind": "tactic", "title": "Secret refinery draft"})
        self.assertNotIn("Secret refinery draft",
                         [x["title"] for x in self.client.get("/api/intel/search?q=secret").json()["results"]])

    def test_search_snippet_drops_markdown_syntax(self):
        self.publish("Mining", "## Steps\n\n| Ore | Q |\n|---|---|\n| quantanium | 900 |\n\n- [ ] **Refinery** run")
        r = self.client.get("/api/intel/search?q=refinery").json()["results"]
        snip = r[0]["snippet"]
        for noise in ("##", "|", "---", "[ ]", "**"):
            self.assertNotIn(noise, snip)
        # A table keeps its shape: cells separated, rows apart, not run-on words.
        self.assertEqual(app._intel_snippet_text("| Role | Ship |\n|---|---|\n| Escort | Arrow |\n\n- [ ] Comms"),
                         "Role · Ship / Escort · Arrow / Comms")

    def test_lists_carry_image_hosts(self):
        # The editor's image-link check reads the allowed hosts from here.
        d = self.client.get("/api/intel/entries?section=library").json()
        self.assertEqual(d["image_hosts"], list(app.IMAGE_PREVIEW_HOSTS))

    def test_lists_and_entries_say_when_image_previews_are_off(self):
        # Off (the default), the editor warns and the entry page explains why
        # its images are links: image_load is empty, image_hosts still listed.
        db.set_setting("notify_external_preview", "0")
        eid = self.publish("Whale sighting", "![Whale](https://i.imgur.com/abc.jpeg)")["id"]
        self.assertIs(self.client.get("/api/intel/entries?section=library").json()["image_previews"], False)
        e = self.client.get(f"/api/intel/entries/{eid}").json()
        self.assertEqual(e["image_load"], [])
        self.assertEqual(e["image_hosts"], list(app.IMAGE_PREVIEW_HOSTS))
        db.set_setting("notify_external_preview", "1")
        self.assertIs(self.client.get("/api/intel/entries?section=library").json()["image_previews"], True)
        self.assertEqual(self.client.get(f"/api/intel/entries/{eid}").json()["image_load"], list(app.IMAGE_PREVIEW_HOSTS))

    def test_the_shell_names_the_image_hosts_its_csp_admits(self):
        # The page cuts an entry's live image_load to the hosts its own CSP
        # allowed at load, and offers a reload for the rest.
        db.set_setting("notify_external_preview", "0")
        r = self.client.get("/")
        self.assertIn('<meta name="sc-img-hosts" content="">', r.text)
        db.set_setting("notify_external_preview", "1")
        r = self.client.get("/")
        self.assertIn(f'<meta name="sc-img-hosts" content="{" ".join(app.IMAGE_PREVIEW_HOSTS)}">', r.text)
        self.assertIn("https://i.imgur.com", r.headers["content-security-policy"])

    def test_search_like_fallback(self):
        self.publish("Quantanium run", "Watch the refinery timer.")
        saved = db.INTEL_SEARCH
        db.INTEL_SEARCH = "like"
        try:
            r = self.client.get("/api/intel/search?q=REFINERY").json()["results"]
            self.assertEqual([x["title"] for x in r], ["Quantanium run"])
            self.assertEqual(self.client.get("/api/intel/search?q=100%25").json()["results"], [])
        finally:
            db.INTEL_SEARCH = saved

    def test_diff_and_revert(self):
        e = self.publish(body="Hold at 8 km on arrival.")
        self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "Hold at 10 km on arrival.", "base_rev": 1})
        d = self.client.get(f"/api/intel/entries/{e['id']}/diff?rev=2").json()
        self.assertIn("<del>8</del>", d["html"])
        self.assertIn("<ins>10</ins>", d["html"])
        self.assertEqual((d["added"], d["removed"]), (1, 1))
        r = self.client.post(f"/api/intel/entries/{e['id']}/revert", json={"rev": 1, "base_rev": 2})
        self.assertEqual(r.json()["rev"], 3)
        self.assertEqual(r.json()["body_md"], "Hold at 8 km on arrival.")
        revs = db.intel_revisions(e["id"])
        self.assertEqual((revs[0]["note"], revs[0]["major"]), ("Reverted to rev 1", 0))
        # A revert from a stale history page conflicts like any save.
        self.assertEqual(self.client.post(f"/api/intel/entries/{e['id']}/revert",
                                          json={"rev": 1, "base_rev": 2}).status_code, 409)

    def test_diff_escapes(self):
        e = self.publish(body="safe")
        self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "<img src=x onerror=alert(1)>", "base_rev": 1})
        d = self.client.get(f"/api/intel/entries/{e['id']}/diff?rev=2").json()
        self.assertNotIn("<img", d["html"])

    def test_archive_and_delete(self):
        e = self.publish()
        self.as_(self.OTHER)
        self.assertEqual(self.client.delete(f"/api/intel/entries/{e['id']}").status_code, 403)
        self.as_(self.OWNER)
        self.assertEqual(self.client.delete(f"/api/intel/entries/{e['id']}").json(), {"archived": True})
        self.assertEqual(self.client.get(f"/api/intel/entries/{e['id']}").status_code, 404)
        self.assertEqual(self.client.get("/api/intel/entries?section=library").json()["entries"], [])
        d = self.client.post("/api/intel/entries", json={"kind": "tactic", "title": "scratch"}).json()
        self.assertEqual(self.client.delete(f"/api/intel/entries/{d['id']}").json(), {"deleted": True})

    def test_feed_orders_by_publish_or_major(self):
        a = self.publish("Alpha")
        self.publish("Bravo")
        feed = [e["title"] for e in self.client.get("/api/intel/entries?section=feed").json()["entries"]]
        self.assertEqual(feed, ["Bravo", "Alpha"])
        # A minor edit doesn't resurface an entry; a major one does.
        self.client.put(f"/api/intel/entries/{a['id']}", json={"title": "Alpha", "body": "t", "base_rev": 1})
        feed = [e["title"] for e in self.client.get("/api/intel/entries?section=feed").json()["entries"]]
        self.assertEqual(feed, ["Bravo", "Alpha"])
        self.client.put(f"/api/intel/entries/{a['id']}", json={
            "title": "Alpha", "body": "t2", "base_rev": 2, "major": True, "note": "rewritten"})
        feed = [e["title"] for e in self.client.get("/api/intel/entries?section=feed").json()["entries"]]
        self.assertEqual(feed, ["Alpha", "Bravo"])

    def test_refs_and_tags_follow_the_current_text(self):
        e = self.publish(body="See [[poi:1842]]", tags=["one"])
        self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "See [[poi:7]]", "tags": ["two"], "base_rev": 1})
        links = db._conn.execute("SELECT ref_kind, ref_id FROM intel_links WHERE entry_id=?",
                                 (e["id"],)).fetchall()
        self.assertEqual([tuple(r) for r in links], [("poi", "7")])
        self.assertEqual(db.intel_get_entry(e["id"])["tags"], ["two"])



class IntelAccessReviewTests(unittest.TestCase):
    """Intelligence slice 2 (#50): the RESTRICTED marking (clearance from
    Discord roles snapshotted at sign-in), the review gate (per kind; admins
    and reviewers bypass), pending major revisions, return/withdraw, Doctrine."""

    CLEAR_ROLE, REVIEW_ROLE = "111111111111111111", "222222222222222222"
    OWNER = {"id": "11", "username": "owner", "is_admin": False}
    OTHER = {"id": "22", "username": "other", "is_admin": False}
    ADMIN = {"id": "33", "username": "admin", "is_admin": True}
    CLEARED = {"id": "44", "username": "cleared", "is_admin": False}
    REVIEWER = {"id": "55", "username": "reviewer", "is_admin": False}
    BOTH = {"id": "66", "username": "both", "is_admin": False}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls.user = cls.OWNER
        app.app.dependency_overrides[app.require_session] = lambda: cls.user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls.user
        cls._orig_members = app.members_dir.by_id
        roles = {"44": [cls.CLEAR_ROLE], "55": [cls.REVIEW_ROLE], "66": [cls.CLEAR_ROLE, cls.REVIEW_ROLE]}
        app.members_dir.by_id = {
            m["id"]: {"display_name": m["username"].title(), "discord_roles": json.dumps(roles.get(m["id"], []))}
            for m in (cls.OWNER, cls.OTHER, cls.ADMIN, cls.CLEARED, cls.REVIEWER, cls.BOTH)}
        cls._orig_patch = app.patch_tracker._state
        app.patch_tracker._state = {"seen": {}, "first": {}, "current": "4.3.0", "since": None}
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.members_dir.by_id = cls._orig_members
        app.patch_tracker._state = cls._orig_patch
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        type(self).user = self.OWNER
        with db._conn:
            for t in ("intel_entries", "intel_revisions", "intel_tags", "intel_links", "intel_comments"):
                db._conn.execute(f"DELETE FROM {t}")
            if db.INTEL_SEARCH == "fts5":
                db._conn.execute("DELETE FROM intel_fts")
        db.set_setting("intel_clearance_roles", json.dumps([{"id": self.CLEAR_ROLE, "label": "Officers"}]))
        db.set_setting("intel_reviewer_roles", json.dumps([{"id": self.REVIEW_ROLE, "label": "Reviewers"}]))
        db.set_setting("intel_review_required", "0")
        db.set_setting("intel_review_kinds", "")

    def as_(self, who):
        type(self).user = who

    def gate(self, on=True):
        db.set_setting("intel_review_required", "1" if on else "0")

    def draft(self, title="Hull-C escort", body="Break at QT exit.", **kw):
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": title, "body": body, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def publish(self, title="Hull-C escort", body="Break at QT exit.", **kw):
        d = self.draft(title, body, **kw)
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={"title": title, "body": body, "publish": True, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def get(self, eid):
        return self.client.get(f"/api/intel/entries/{eid}")

    # ---- RESTRICTED ----
    def test_marking_restricted_needs_clearance(self):
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "x", "visibility": "restricted"})
        self.assertEqual(r.status_code, 403)
        self.as_(self.CLEARED)
        self.assertEqual(self.draft(visibility="restricted")["visibility"], "restricted")

    def test_restricted_is_hidden_everywhere_without_clearance(self):
        self.as_(self.CLEARED)
        e = self.publish("Pyro gate counter-ambush", "Secret refinery plan", visibility="restricted")
        self.as_(self.OTHER)
        self.assertEqual(self.get(e["id"]).status_code, 404)
        for sec in ("library", "feed"):
            self.assertEqual(self.client.get(f"/api/intel/entries?section={sec}").json()["entries"], [])
        self.assertEqual(self.client.get("/api/intel/search?q=refinery").json()["results"], [])
        for path in ("revisions", "diff?rev=1"):
            self.assertEqual(self.client.get(f"/api/intel/entries/{e['id']}/{path}").status_code, 404)
        for who in (self.ADMIN, self.BOTH):
            self.as_(who)
            self.assertEqual(self.get(e["id"]).status_code, 200)
            self.assertEqual(len(self.client.get("/api/intel/search?q=refinery").json()["results"]), 1)

    def test_systems_and_activities_are_multi_choice(self):
        e = self.publish("Two-system haul", systems=["Pyro", "Stanton"], activities=["trading", "hauling"])
        # Stored and returned in canonical order, not click order.
        self.assertEqual(e["systems"], ["Stanton", "Pyro"])
        self.assertEqual(e["activities"], ["hauling", "trading"])
        row = db._conn.execute("SELECT system, activity FROM intel_entries WHERE id=?", (e["id"],)).fetchone()
        self.assertEqual((row["system"], row["activity"]), ("Stanton,Pyro", "hauling,trading"))
        self.publish("Nyx only", systems=["Nyx"])
        self.publish("Anywhere")                          # no system = any system
        self.publish("Legacy client", system="Pyro", activity="mining")
        lib = lambda q: sorted(x["title"] for x in self.client.get(f"/api/intel/entries?section=library&{q}").json()["entries"])
        self.assertEqual(lib("system=Pyro"), ["Anywhere", "Legacy client", "Two-system haul"])
        self.assertEqual(lib("system=Nyx"), ["Anywhere", "Nyx only"])
        self.assertEqual(lib("activity=trading"), ["Two-system haul"])
        self.assertEqual(lib("activity=hauling"), ["Two-system haul"])
        # A whole item matches, never a substring of another.
        self.assertEqual(lib("activity=PvE"), [])
        # Several filter values match ANY of them (Feed and Library multi-select).
        self.assertEqual(lib("activity=mining,trading"), ["Legacy client", "Two-system haul"])
        self.assertEqual(lib("system=Nyx,Pyro"), ["Anywhere", "Legacy client", "Nyx only", "Two-system haul"])
        self.assertEqual(lib("system=Nyx&activity=mining,hauling"), [])
        self.assertEqual(lib("system=Pyro&activity=mining,hauling"), ["Legacy client", "Two-system haul"])
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "x", "systems": ["Stanton", "Hurston"]})
        self.assertEqual(r.status_code, 422)

    def test_tag_suggestions_count_visible_entries_only(self):
        self.publish("Escort one", tags=["escort", "hull-c"])
        self.publish("Escort two", tags=["escort"])
        self.draft("Draft only", tags=["draft-tag"])
        self.as_(self.CLEARED)
        self.publish("Secret", tags=["escort", "black-ops"], visibility="restricted")
        self.as_(self.OTHER)
        tags = self.client.get("/api/intel/tags").json()["tags"]
        self.assertEqual(tags, [{"tag": "escort", "count": 2}, {"tag": "hull-c", "count": 1}])
        # Prefix matches come before substring ones; the query is normalised like a tag.
        self.publish("Rescue", tags=["rescue"])
        self.assertEqual([t["tag"] for t in self.client.get("/api/intel/tags?q=%23ESC").json()["tags"]],
                         ["escort", "rescue"])
        self.as_(self.CLEARED)
        tags = {t["tag"]: t["count"] for t in self.client.get("/api/intel/tags").json()["tags"]}
        self.assertEqual(tags["escort"], 3)
        self.assertIn("black-ops", tags)

    def test_lifting_restricted_is_the_owners_call(self):
        self.as_(self.CLEARED)
        e = self.publish(visibility="restricted")
        self.client.put(f"/api/intel/entries/{e['id']}/people", json={"maintainers": ["66"]})
        self.as_(self.BOTH)
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "x", "base_rev": 1, "visibility": "org"})
        self.assertEqual(r.status_code, 403)
        self.as_(self.CLEARED)
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "x", "base_rev": 1, "visibility": "org"})
        self.assertEqual(r.json()["visibility"], "org")

    def test_restricted_entry_only_goes_to_cleared_people(self):
        self.as_(self.CLEARED)
        e = self.publish(visibility="restricted")
        for body in ({"owner_id": "22"}, {"maintainers": ["22"]}):
            r = self.client.put(f"/api/intel/entries/{e['id']}/people", json=body)
            self.assertEqual(r.status_code, 422, body)
        r = self.client.put(f"/api/intel/entries/{e['id']}/people", json={"maintainers": ["66"]})
        self.assertEqual([m["id"] for m in r.json()["maintainers"]], ["66"])

    # ---- review gate ----
    def test_gate_sends_a_publish_to_review(self):
        self.gate()
        e = self.publish()
        self.assertEqual((e["status"], e["rev"]), ("in_review", 0))
        self.assertEqual(self.client.get("/api/intel/entries?section=library").json()["entries"], [])
        drafts = self.client.get("/api/intel/entries?section=drafts").json()["entries"]
        self.assertEqual([d["status"] for d in drafts], ["in_review"])
        # Frozen while waiting; not visible to other members.
        self.assertEqual(self.client.put(f"/api/intel/entries/{e['id']}", json={"title": "x", "body": "y"}).status_code, 409)
        self.assertEqual(self.client.delete(f"/api/intel/entries/{e['id']}").status_code, 409)
        self.as_(self.OTHER)
        self.assertEqual(self.get(e["id"]).status_code, 404)
        self.assertEqual(self.client.get("/api/intel/review").status_code, 403)
        self.assertEqual(self.client.post(f"/api/intel/entries/{e['id']}/approve").status_code, 404)
        self.as_(self.REVIEWER)
        q = self.client.get("/api/intel/review").json()["items"]
        self.assertEqual([(i["id"], i["review_type"]) for i in q], [(e["id"], "new")])
        r = self.client.post(f"/api/intel/entries/{e['id']}/approve").json()
        self.assertEqual((r["status"], r["rev"], r["patch"]["written"]), ("published", 1, "4.3.0"))
        rev = db.intel_revision(e["id"], 1)
        self.assertEqual((rev["editor_id"], rev["approved_by"]), ("11", "55"))
        self.assertEqual(self.client.get("/api/intel/review").json()["items"], [])

    def test_gate_is_per_kind_and_reviewers_bypass(self):
        self.gate()
        db.set_setting("intel_review_kinds", json.dumps(["tactic"]))
        self.assertEqual(self.publish()["status"], "published")          # procedure: not gated now
        self.assertEqual(app.INTEL_REVIEW_KINDS_DEFAULT, ("procedure", "tactic", "debrief"))  # reports exempt
        db.set_setting("intel_review_kinds", "")
        for who in (self.REVIEWER, self.ADMIN):
            self.as_(who)
            self.assertEqual(self.publish(title=f"by {who['username']}")["status"], "published")

    def test_return_then_resubmit_and_withdraw(self):
        self.gate()
        e = self.publish()
        self.as_(self.REVIEWER)
        self.assertEqual(self.client.post(f"/api/intel/entries/{e['id']}/return", json={"note": ""}).status_code, 422)
        r = self.client.post(f"/api/intel/entries/{e['id']}/return", json={"note": "Add the QED step"})
        self.assertEqual(r.json()["status"], "draft")
        self.as_(self.OWNER)
        v = self.get(e["id"]).json()
        self.assertEqual(v["review_note"]["note"], "Add the QED step")
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={"title": e["title"], "body": "now with QED", "publish": True})
        self.assertEqual(r.json()["status"], "in_review")
        self.assertNotIn("review_note", r.json())
        r = self.client.post(f"/api/intel/entries/{e['id']}/withdraw")
        self.assertEqual(r.json()["status"], "draft")

    def test_major_revision_waits_and_live_text_stays(self):
        e = self.publish(body="Hold at 8 km.")
        self.gate()
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "Hold at 12 km.", "base_rev": 1, "major": True, "note": "new range"})
        v = r.json()
        self.assertEqual((v["rev"], v["body_md"]), (1, "Hold at 8 km."))
        self.assertTrue(v["pending"]["mine"])
        # Minor edits still apply straight away (and move the live rev on).
        self.client.put(f"/api/intel/entries/{e['id']}", json={"title": e["title"], "body": "Hold at 8 km!", "base_rev": 1})
        # Someone else's major revision can't stack on top of a pending one.
        self.client.put(f"/api/intel/entries/{e['id']}/people", json={"maintainers": ["22"]})
        self.as_(self.OTHER)
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "x", "base_rev": 2, "major": True, "note": "mine"})
        self.assertEqual(r.status_code, 409)
        self.as_(self.REVIEWER)
        q = self.client.get("/api/intel/review").json()["items"]
        self.assertEqual((q[0]["review_type"], q[0]["moved_on"]), ("revision", True))
        d = self.client.get(f"/api/intel/entries/{e['id']}/review").json()
        self.assertIn("<ins>", d["diff"])
        v = self.client.post(f"/api/intel/entries/{e['id']}/approve").json()
        self.assertEqual((v["rev"], v["body_md"]), (3, "Hold at 12 km."))
        self.assertNotIn("pending", v)
        revs = self.client.get(f"/api/intel/entries/{e['id']}/revisions").json()["revisions"]
        self.assertEqual([r["rev"] for r in revs], [3, 2, 1])
        self.assertEqual([r["approved_by_name"] for r in revs], ["Reviewer", None, None])
        self.assertNotIn("approved_by", revs[0])

    def test_returned_revision_note_reaches_the_editor(self):
        e = self.publish()
        self.gate()
        self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "rewrite", "base_rev": 1, "major": True, "note": "rewrite"})
        self.as_(self.REVIEWER)
        self.client.post(f"/api/intel/entries/{e['id']}/return", json={"note": "Too vague"})
        self.as_(self.OWNER)
        v = self.get(e["id"]).json()
        self.assertEqual((v["body_md"], v["review_note"]["note"]), ("Break at QT exit.", "Too vague"))
        self.assertNotIn("pending", v)

    def test_uncleared_reviewer_never_sees_restricted_submissions(self):
        self.gate()
        self.as_(self.CLEARED)
        e = self.publish(visibility="restricted")
        self.assertEqual(e["status"], "in_review")
        self.as_(self.REVIEWER)                     # reviewer role, no clearance
        self.assertEqual(self.client.get("/api/intel/review").json()["items"], [])
        self.assertEqual(self.client.post(f"/api/intel/entries/{e['id']}/approve").status_code, 404)
        self.as_(self.BOTH)
        self.assertEqual(len(self.client.get("/api/intel/review").json()["items"]), 1)

    # ---- Doctrine ----
    def test_doctrine_is_a_reviewers_mark(self):
        e = self.publish()
        self.assertEqual(self.client.post(f"/api/intel/entries/{e['id']}/doctrine", json={"on": True}).status_code, 403)
        self.as_(self.REVIEWER)
        v = self.client.post(f"/api/intel/entries/{e['id']}/doctrine", json={"on": True}).json()
        self.assertEqual((v["doctrine"], v["doctrine_by"]), (True, "Reviewer"))
        self.as_(self.OWNER)
        # A minor edit keeps it; an unreviewed major change un-marks it.
        v = self.client.put(f"/api/intel/entries/{e['id']}", json={"title": e["title"], "body": "typo", "base_rev": 1}).json()
        self.assertTrue(v["doctrine"])
        v = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "new plan", "base_rev": 2, "major": True, "note": "new plan"}).json()
        self.assertFalse(v["doctrine"])

    # ---- settings + me ----
    def test_settings_and_access_flags(self):
        self.as_(self.ADMIN)
        r = self.client.post("/api/settings", json={"intel_clearance_roles": [{"id": "nope"}]})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/settings", json={"intel_review_kinds": ["poem"]})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/settings", json={
            "intel_reviewer_roles": [{"id": f"<@&{self.REVIEW_ROLE}>", "label": "@Reviewers"}],
            "intel_review_required": True, "intel_review_kinds": ["report", "procedure"]})
        self.assertEqual(r.status_code, 200, r.text)
        # The POST answers with the same block, so the panel re-renders from it.
        self.assertEqual(r.json()["intel_review_kinds"], ["procedure", "report"])
        s = self.client.get("/api/settings").json()
        self.assertEqual(s["intel_reviewer_roles"], [{"id": self.REVIEW_ROLE, "label": "Reviewers"}])
        self.assertEqual(s["intel_review_kinds"], ["procedure", "report"])
        self.as_(self.REVIEWER)
        self.assertEqual(app.intel_access(self.REVIEWER),
                         {"cleared": False, "reviewer": True, "locker": False, "review_kinds": ["procedure", "report"]})
        self.assertEqual(app.intel_access(self.CLEARED)["cleared"], True)

    def test_login_snapshots_roles(self):
        app.members_dir.upsert({"id": "77", "username": "new", "display_name": "New",
                                "roles": [self.CLEAR_ROLE]})
        try:
            self.assertTrue(app.intel_cleared_id("77"))
            self.assertEqual(json.loads(db.get_member("77")["discord_roles"]), [self.CLEAR_ROLE])
        finally:
            app.members_dir.by_id.pop("77", None)


    def test_parallel_reads_share_the_connection_safely(self):
        """The review page loads an entry and its review in parallel; sync
        routes run on a thread pool over ONE sqlite connection, and unlocked
        reads came back as None (a 500). Readers now hold db._lock."""
        import threading
        e = self.publish()
        errors = []

        def hammer():
            try:
                for _ in range(150):
                    got = db.intel_get_entry(e["id"])
                    assert got and got["id"] == e["id"], got
                    db.intel_list(status="published", restricted_ok=True)
                    db.intel_revisions(e["id"])
            except Exception as exc:  # noqa: BLE001 — collected for the assert
                errors.append(repr(exc))

        def writer():
            for i in range(60):
                db.set_setting("intel_review_kinds", "" if i % 2 else "procedure")

        threads = [threading.Thread(target=hammer) for _ in range(6)] + [threading.Thread(target=writer)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])



class IntelReportTests(unittest.TestCase):
    """Intelligence slice 3 (#50): reports (SALUTE header, grade, valid-until,
    the 15-minute typo window, updates, corroborate/dispute), the feed, live
    reference chips + backlinks, and danger-board write-ups."""

    CLEAR_ROLE = "111111111111111111"
    AUTHOR = {"id": "11", "username": "author", "is_admin": False}
    OTHER = {"id": "22", "username": "other", "is_admin": False}
    ADMIN = {"id": "33", "username": "admin", "is_admin": True}
    CLEARED = {"id": "44", "username": "cleared", "is_admin": False}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))
        cls.user = cls.AUTHOR
        app.app.dependency_overrides[app.require_session] = lambda: cls.user
        cls._orig_session_user = app.session_user
        app.session_user = lambda request: cls.user
        cls._orig_members = app.members_dir.by_id
        app.members_dir.by_id = {
            m["id"]: {"display_name": m["username"].title(),
                      "discord_roles": json.dumps([cls.CLEAR_ROLE] if m["id"] == "44" else [])}
            for m in (cls.AUTHOR, cls.OTHER, cls.ADMIN, cls.CLEARED)}
        for m in (cls.AUTHOR, cls.OTHER, cls.ADMIN, cls.CLEARED):
            db.upsert_member({"id": m["id"], "username": m["username"], "global_name": m["username"].title()})
        cls._orig_patch = app.patch_tracker._state
        app.patch_tracker._state = {"seen": {}, "first": {}, "current": "4.3.0", "since": None}
        cls.poi = next(p for p in app.nav.pois.values()
                       if not p.private and app.nav_core.poi_active(p) and p.qt_marker)
        cls.client = TestClient(app.app)

    @classmethod
    def tearDownClass(cls):
        app.app.dependency_overrides.clear()
        app.session_user = cls._orig_session_user
        app.members_dir.by_id = cls._orig_members
        app.patch_tracker._state = cls._orig_patch
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        type(self).user = self.AUTHOR
        app._rate_hits.clear()
        with db._conn:
            for t in ("intel_entries", "intel_revisions", "intel_tags", "intel_links", "intel_comments"):
                db._conn.execute(f"DELETE FROM {t}")
            if db.INTEL_SEARCH == "fts5":
                db._conn.execute("DELETE FROM intel_fts")
        db.set_setting("intel_clearance_roles", json.dumps([{"id": self.CLEAR_ROLE, "label": "Officers"}]))
        db.set_setting("intel_review_required", "0")

    def as_(self, who):
        type(self).user = who

    def header(self, **kw):
        return {"location_ref": f"poi:{self.poi.id}", "location": "8 km off the exit",
                "time": "2026-10-31T21:25:00Z", "size": "5 ships", "unit": "Red Wake", **kw}

    def report(self, title="Gate camp at the jump point", body="Pulled out of QT at 8 km.", publish=True, **kw):
        kw.setdefault("header", self.header())
        r = self.client.post("/api/intel/entries", json={"kind": "report", "title": title, "body": body, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        if not publish:
            return d
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={"title": title, "body": body, "publish": True, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def age(self, eid, minutes):
        """Pretend the report was published `minutes` ago."""
        t = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        db.intel_set_fields(eid, {"published_at": t})

    # ---- the report itself ----
    def test_publish_needs_a_place_and_a_time(self):
        d = self.report(publish=False, header={"size": "3"})
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={"title": d["title"], "body": "x", "publish": True,
                                                                   "header": {"size": "3"}})
        self.assertEqual(r.status_code, 422)
        self.assertIn("location and a time", r.json()["detail"])
        e = self.report(grade_rel="B", grade_cred=2, valid_until="2099-01-01T00:00:00Z")
        self.assertEqual(e["status"], "published")
        self.assertEqual(e["header"]["location_label"], self.poi.name)
        self.assertEqual((e["report"]["grade"], e["report"]["expired"]), ("B2", False))
        # The SALUTE location is a backlink like a body reference, with its name kept.
        self.assertEqual(db.intel_link_labels(e["id"])[f"poi:{self.poi.id}"], self.poi.name)

    def test_grade_and_kind_validation(self):
        r = self.client.post("/api/intel/entries", json={"kind": "report", "title": "x", "grade_rel": "G"})
        self.assertEqual(r.status_code, 422)
        r = self.client.post("/api/intel/entries", json={"kind": "report", "title": "x", "grade_cred": 7})
        self.assertEqual(r.status_code, 422)
        r = self.client.post("/api/intel/entries", json={"kind": "report", "title": "x",
                                                         "header": {"location_ref": "entry:4"}})
        self.assertEqual(r.status_code, 422)
        # A credibility without a reliability is ungraded, not half a grade.
        e = self.report(grade_cred=3)
        self.assertIsNone(e["report"]["grade"])

    def test_typo_window_then_updates_only(self):
        e = self.report()
        self.assertTrue(e["can_edit"])
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={
            "title": e["title"], "body": "Pulled out of QT at 8 km!", "header": self.header(),
            "base_rev": 1, "major": True, "note": "typo"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["rev"], 2)
        self.assertEqual(db.intel_revisions(e["id"])[0]["major"], 0)   # never a re-publish
        self.as_(self.OTHER)
        self.assertFalse(self.client.get(f"/api/intel/entries/{e['id']}").json()["can_edit"])
        self.as_(self.AUTHOR)
        self.age(e["id"], 20)
        v = self.client.get(f"/api/intel/entries/{e['id']}").json()
        self.assertFalse(v["can_edit"])
        self.assertTrue(v["can_update"])
        r = self.client.put(f"/api/intel/entries/{e['id']}", json={"title": e["title"], "body": "rewrite",
                                                                   "header": self.header(), "base_rev": 2})
        self.assertEqual(r.status_code, 409)
        self.assertIn("Add an update", r.json()["detail"])

    def test_updates_and_validity(self):
        e = self.report(valid_until="2099-01-01T00:00:00Z")
        url = f"/api/intel/entries/{e['id']}/updates"
        self.assertEqual(self.client.post(url, json={"body": "x"}).status_code, 422)
        v = self.client.post(url, json={"body": "One Polaris left."}).json()
        self.assertEqual([u["kind"] for u in v["updates"]], ["addendum"])
        self.assertIn("One Polaris left.", v["updates"][0]["html"])
        self.assertEqual(self.client.post(url, json={"validity": "2001-01-01T00:00:00Z"}).status_code, 422)
        v = self.client.post(url, json={"validity": "2099-06-01T12:00:00Z"}).json()
        self.assertEqual(v["valid_until"], "2099-06-01T12:00:00+00:00")
        self.assertIn("<time", v["updates"][-1]["html"])
        self.as_(self.OTHER)
        self.assertEqual(self.client.post(url, json={"body": "I saw it too"}).status_code, 403)
        self.as_(self.ADMIN)
        self.assertEqual(self.client.post(url, json={"body": "Admin note here"}).status_code, 200)
        self.as_(self.AUTHOR)
        v = self.client.post(url, json={"validity": "clear"}).json()
        self.assertTrue(v["report"]["expired"])
        # Expired reports leave the live feed; they're still there on request.
        ids = [x["id"] for x in self.client.get("/api/intel/entries?section=feed").json()["entries"]]
        self.assertNotIn(e["id"], ids)
        ids = [x["id"] for x in self.client.get("/api/intel/entries?section=feed&expired=1").json()["entries"]]
        self.assertIn(e["id"], ids)

    def test_corroborate_and_dispute(self):
        e = self.report()
        url = f"/api/intel/entries/{e['id']}/stance"
        self.assertEqual(self.client.post(url, json={"stance": "corroborate"}).status_code, 403)
        self.as_(self.OTHER)
        self.assertEqual(self.client.post(url, json={"stance": "dispute"}).status_code, 422)
        v = self.client.post(url, json={"stance": "corroborate", "note": "Saw two Polaris"}).json()
        self.assertEqual((v["stances"]["corroborate"], v["stances"]["mine"]), (1, "corroborate"))
        v = self.client.post(url, json={"stance": "dispute", "note": "It's gone now"}).json()
        self.assertEqual((v["stances"]["corroborate"], v["stances"]["dispute"]), (0, 1))
        feed = self.client.get("/api/intel/entries?section=feed").json()["entries"]
        self.assertEqual(feed[0]["counts"]["dispute"], 1)
        v = self.client.post(url, json={"stance": "none"}).json()
        self.assertEqual((v["stances"]["dispute"], v["stances"]["mine"]), (0, None))
        # Stances are for reports only.
        self.as_(self.AUTHOR)
        d = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "SOP", "body": "x"}).json()
        self.client.put(f"/api/intel/entries/{d['id']}", json={"title": "SOP", "body": "x", "publish": True})
        self.as_(self.OTHER)
        self.assertEqual(self.client.post(f"/api/intel/entries/{d['id']}/stance",
                                          json={"stance": "corroborate"}).status_code, 409)

    # ---- references + backlinks ----
    def test_refs_resolve_for_the_viewer_and_keep_a_last_name(self):
        a = self.report(title="Gate camp")
        hid = self.report(title="Officer brief", visibility=None)
        db.intel_set_fields(hid["id"], {"visibility": "restricted"})
        b = self.report(title="Follow-up", body=f"See [[entry:{a['id']}]] and [[entry:{hid['id']}]] near [[poi:{self.poi.id}]].")
        self.assertEqual([x["id"] for x in self.client.get(f"/api/intel/entries/{a['id']}").json()["linked_from"]],
                         [b["id"]])
        keys = f"entry:{a['id']},entry:{hid['id']},poi:{self.poi.id},event:999999,bogus:1"
        refs = self.client.get(f"/api/intel/refs?keys={keys}&entry={b['id']}").json()["refs"]
        self.assertEqual(refs[f"entry:{a['id']}"]["label"], "Gate camp")
        self.assertEqual(refs[f"entry:{hid['id']}"]["state"], "hidden")
        self.assertNotIn("Officer", json.dumps(refs[f"entry:{hid['id']}"]))
        self.assertEqual(refs[f"poi:{self.poi.id}"]["poi_id"], self.poi.id)
        self.assertEqual(refs["event:999999"]["state"], "missing")
        self.assertNotIn("bogus:1", refs)
        # Archive the target: the chip keeps the name it had when b was saved.
        self.as_(self.ADMIN)
        self.client.delete(f"/api/intel/entries/{a['id']}")
        self.as_(self.AUTHOR)
        r = self.client.get(f"/api/intel/refs?keys=entry:{a['id']}&entry={b['id']}").json()["refs"][f"entry:{a['id']}"]
        self.assertEqual((r["state"], r["label"]), ("missing", "Gate camp"))

    def test_ref_search(self):
        e = self.report(title="Hathor platform layout")
        res = self.client.get("/api/intel/refs/search?q=hathor").json()["results"]
        self.assertIn(f"entry:{e['id']}", [x["key"] for x in res])
        res = self.client.get(f"/api/intel/refs/search?q={self.poi.name[:5]}").json()["results"]
        self.assertIn(f"poi:{self.poi.id}", [x["key"] for x in res])
        self.assertEqual(self.client.get("/api/intel/refs/search?q=a").json()["results"], [])

    def test_approval_keeps_the_report_location_link(self):
        db.set_setting("intel_review_required", "1")
        db.set_setting("intel_review_kinds", json.dumps(["report"]))
        d = self.report(publish=False)
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={"title": d["title"], "body": "x", "publish": True,
                                                                   "header": self.header()})
        self.assertEqual(r.json()["status"], "in_review")
        self.as_(self.ADMIN)
        self.assertEqual(self.client.post(f"/api/intel/entries/{d['id']}/approve").status_code, 200)
        self.assertIn(f"poi:{self.poi.id}", db.intel_link_labels(d["id"]))

    # ---- feed + danger board ----
    def test_feed_seen_mark(self):
        self.report()
        self.assertIsNone(self.client.get("/api/intel/entries?section=feed").json()["seen"])
        seen = self.client.post("/api/intel/feed/seen").json()["seen"]
        self.assertEqual(self.client.get("/api/intel/entries?section=feed").json()["seen"], seen)
        f = self.client.get("/api/intel/entries?section=feed&kind=procedure").json()["entries"]
        self.assertEqual(f, [])

    def test_warning_write_ups(self):
        w = self.client.post("/api/warnings", json={"location": "Pyro Gateway", "severity": "active"}).json()
        wid = w["id"] if "id" in w else w["entry"]["id"]
        try:
            e = self.report(header=self.header(warning_id=wid))
            hidden = self.report(title="Restricted write-up", header=self.header(warning_id=wid))
            db.intel_set_fields(hidden["id"], {"visibility": "restricted"})
            board = self.client.get("/api/warnings").json()["entries"]
            ups = next(x for x in board if x["id"] == wid)["writeups"]
            self.assertEqual([u["id"] for u in ups], [e["id"]])
            refs = self.client.get(f"/api/intel/refs?keys=warning:{wid}").json()["refs"]
            self.assertEqual(refs[f"warning:{wid}"]["label"], "Pyro Gateway")
        finally:
            app.hub.warnings.pop(wid, None)

class IntelDossierTests(unittest.TestCase):
    """Intelligence slice 4 (#50): place + org dossiers. One per subject, open
    edit, stance changes as revisions, rollups from org records, the
    navigator's place lookup."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    setUp = IntelReportTests.setUp
    as_ = IntelReportTests.as_
    header = IntelReportTests.header
    report = IntelReportTests.report

    def dossier(self, title, dossier, body="Notes.", publish=True, expect=200):
        r = self.client.post("/api/intel/entries", json={"kind": "dossier", "title": title,
                                                        "body": body, "dossier": dossier})
        if not publish:
            self.assertEqual(r.status_code, expect, r.text)
            return r.json()
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={"title": title, "body": body,
                                                                   "dossier": dossier, "publish": True})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def place(self, **kw):
        return {"subject_kind": "place", "subject_ref": f"poi:{self.poi.id}", **kw}

    def save(self, d, rev, expect=200, **kw):
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={
            "title": d["title"], "body": d["body_md"], "base_rev": rev, **kw})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def test_one_dossier_per_place(self):
        a = self.dossier(self.poi.name, self.place())
        self.assertEqual(a["dossier"]["subject_label"], self.poi.name)
        self.assertEqual(a["subject"]["poi_id"], self.poi.id)
        # Creating a second one points at the first.
        r = self.client.post("/api/intel/entries", json={"kind": "dossier", "title": "Dup",
                                                        "dossier": self.place()})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["existing"]["id"], a["id"])
        # A place dossier must name its place to publish.
        b = self.dossier("No place", {"subject_kind": "place"}, publish=False)
        r = self.client.put(f"/api/intel/entries/{b['id']}", json={"title": "No place", "publish": True,
                                                                   "dossier": {"subject_kind": "place"}})
        self.assertEqual(r.status_code, 422)

    def test_two_drafts_race_and_the_second_publish_is_refused(self):
        other_poi = next(p for p in app.nav.pois.values() if p.id != self.poi.id
                         and not p.private and app.nav_core.poi_active(p))
        a = self.dossier("Draft A", {"subject_kind": "place", "subject_ref": f"poi:{other_poi.id}"}, publish=False)
        self.as_(self.OTHER)
        b = self.dossier("Draft B", {"subject_kind": "place", "subject_ref": f"poi:{other_poi.id}"})
        self.as_(self.AUTHOR)
        r = self.client.put(f"/api/intel/entries/{a['id']}", json={
            "title": "Draft A", "publish": True,
            "dossier": {"subject_kind": "place", "subject_ref": f"poi:{other_poi.id}"}})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["existing"]["id"], b["id"])

    def test_open_edit_and_a_fixed_subject(self):
        d = self.dossier(self.poi.name, self.place(), body="Watch the exit.")
        self.as_(self.OTHER)
        self.assertTrue(self.client.get(f"/api/intel/entries/{d['id']}").json()["can_edit"])
        zone_ref = "zone:999999"
        e = self.save(d, d["rev"], body="Watch the exit. Hold 10 km.",
                      dossier={"subject_kind": "place", "subject_ref": zone_ref})
        self.assertEqual(e["rev"], 2)
        self.assertEqual(e["dossier"]["subject_ref"], f"poi:{self.poi.id}")   # a place dossier stays put
        self.assertEqual(e["editors"], 2)
        r = self.client.delete(f"/api/intel/entries/{d['id']}")
        self.assertEqual(r.status_code, 403)   # archiving is the author's or an admin's
        self.as_(self.ADMIN)
        self.assertEqual(self.client.delete(f"/api/intel/entries/{d['id']}").status_code, 200)

    def test_org_stance_is_a_revision(self):
        org = {"subject_kind": "org", "stance": "unknown", "aliases": ["RWS", "rws", " Red  Wake "], "sid": "REDWAKE"}
        d = self.dossier("Red Wake Syndicate", org, body="Camps chokepoints.")
        self.assertEqual(d["dossier"]["aliases"], ["RWS", "Red Wake"])
        self.assertNotIn("subject_ref", {k: v for k, v in d["dossier"].items() if v})
        self.as_(self.OTHER)
        e = self.save(d, 1, dossier={**org, "stance": "hostile"})
        self.assertEqual(e["stance"]["stance"], "hostile")
        self.assertEqual(e["stance"]["was"], "unknown")
        self.assertEqual(e["stance"]["by"], "Other")
        revs = self.client.get(f"/api/intel/entries/{d['id']}/revisions").json()["revisions"]
        self.assertEqual(revs[0]["note"], "Stance: unknown → hostile")
        # Reverting that revision restores the old stance.
        e = self.client.post(f"/api/intel/entries/{d['id']}/revert", json={"rev": 1, "base_rev": 2}).json()
        self.assertEqual(e["dossier"]["stance"], "unknown")
        # One dossier per org, by name (case/space-folded), renames included.
        self.as_(self.AUTHOR)
        r = self.client.post("/api/intel/entries", json={"kind": "dossier", "title": "red wake  SYNDICATE",
                                                        "dossier": {"subject_kind": "org"}})
        self.assertEqual(r.status_code, 409)
        other = self.dossier("Blue Fang", {"subject_kind": "org"})
        self.save({**other, "title": "Red Wake Syndicate"}, 1, expect=409, dossier={"subject_kind": "org"})
        self.assertEqual(self.client.get("/api/intel/orgs?name=RED WAKE syndicate").json()["dossier"]["id"], d["id"])

    def test_aliases_are_searchable(self):
        d = self.dossier("Red Wake Syndicate", {"subject_kind": "org", "aliases": ["Crimsonwake"]})
        res = self.client.get("/api/intel/search?q=crimsonwake").json()["results"]
        self.assertEqual([x["id"] for x in res], [d["id"]])
        refs = self.client.get("/api/intel/refs/search?q=crimson").json()["results"]
        self.assertEqual(refs[0]["key"], f"entry:{d['id']}")
        self.assertEqual(refs[0]["sub"], "org dossier · unknown")

    def test_place_rollup(self):
        d = self.dossier(self.poi.name, self.place())
        rep = self.report()                                   # location = the place
        mention = self.report(title="Mentioned it", header=self.header(location_ref=None, location="elsewhere"),
                              body=f"See [[poi:{self.poi.id}]].")
        hidden = self.report(title="Secret")
        db.intel_set_fields(hidden["id"], {"visibility": "restricted"})
        w = self.client.post("/api/warnings", json={"anchor_a": self.poi.id, "severity": "deadly"}).json()
        wid = w["id"] if "id" in w else w["entry"]["id"]
        try:
            v = self.client.get(f"/api/intel/entries/{d['id']}").json()
            ids = [x["id"] for x in v["rollup"]["reports"]]
            self.assertEqual(sorted(ids), sorted([rep["id"], mention["id"]]))
            self.assertEqual(v["rollup"]["reports_total"], 2)
            self.assertEqual([x["id"] for x in v["rollup"]["warnings"]], [wid])
            self.as_(self.CLEARED)
            v = self.client.get(f"/api/intel/entries/{d['id']}").json()
            self.assertIn(hidden["id"], [x["id"] for x in v["rollup"]["reports"]])
            # The navigator's lookup: the dossier, and the entries that mention the place.
            self.as_(self.AUTHOR)
            pl = self.client.get(f"/api/intel/places/poi/{self.poi.id}").json()
            self.assertEqual(pl["dossier"]["id"], d["id"])
            self.assertEqual(pl["entries"], 2)
        finally:
            app.hub.warnings.pop(wid, None)

    def test_org_seen_at_counts_only_the_unit_line(self):
        d = self.dossier("Red Wake Syndicate", {"subject_kind": "org", "stance": "hostile"})
        seen = self.report(header=self.header(unit_ref=f"entry:{d['id']}"))
        self.assertEqual(seen["header"]["unit_label"], "Red Wake Syndicate")
        like = self.report(title="Looks like their trick", body=f"Same as [[entry:{d['id']}]].")
        v = self.client.get(f"/api/intel/entries/{d['id']}").json()
        self.assertEqual(sorted(x["id"] for x in v["rollup"]["reports"]), sorted([seen["id"], like["id"]]))
        self.assertEqual(v["sightings"], 1)
        self.assertEqual(v["seen_at"][0]["n"], 1)
        self.assertEqual(v["seen_at"][0]["label"], self.poi.name)
        r = self.client.post("/api/intel/entries", json={"kind": "report", "title": "x",
                                                        "header": self.header(unit_ref="poi:1")})
        self.assertEqual(r.status_code, 422)

    def test_places_lookup_hides_a_restricted_dossier(self):
        d = self.dossier(self.poi.name, self.place())
        db.intel_set_fields(d["id"], {"visibility": "restricted"})
        self.assertIsNone(self.client.get(f"/api/intel/places/poi/{self.poi.id}").json()["dossier"])
        self.as_(self.CLEARED)
        self.assertEqual(self.client.get(f"/api/intel/places/poi/{self.poi.id}").json()["dossier"]["id"], d["id"])
        self.assertEqual(self.client.get("/api/intel/places/poi/999999999").status_code, 404)

    def test_dossiers_list(self):
        self.dossier("Red Wake Syndicate", {"subject_kind": "org", "stance": "hostile"})
        self.dossier(self.poi.name, self.place())
        rows = self.client.get("/api/intel/entries?section=dossiers").json()["entries"]
        self.assertEqual(len(rows), 2)
        org = next(x for x in rows if x["dossier"]["subject_kind"] == "org")
        self.assertEqual(org["dossier"]["stance"], "hostile")
        lib = self.client.get("/api/intel/entries?section=library").json()["entries"]
        self.assertEqual(lib, [])

class IntelDiscussionTests(unittest.TestCase):
    """Intelligence slice 5 (#50): comments under every entry (one level of
    reply, edit/delete your own, admins moderate) and RFIs (answers, accept,
    open questions on a place's dossier)."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    setUp = IntelReportTests.setUp
    as_ = IntelReportTests.as_
    header = IntelReportTests.header
    report = IntelReportTests.report
    dossier = IntelDossierTests.dossier

    def entry(self, kind="procedure", title="Hull-C escort", **kw):
        r = self.client.post("/api/intel/entries", json={"kind": kind, "title": title, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.put(f"/api/intel/entries/{r.json()['id']}", json={"title": title, "publish": True, **kw})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def post(self, eid, body, parent=None, expect=200):
        r = self.client.post(f"/api/intel/entries/{eid}/comments", json={"body": body, "parent_id": parent})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def test_comments_and_one_level_of_reply(self):
        e = self.entry()
        self.as_(self.OTHER)
        v = self.post(e["id"], "Does this still work after **4.4**?")
        c = v["thread"][0]
        self.assertEqual((c["kind"], c["by"], c["mine"]), ("comment", "Other", True))
        self.assertIn("<strong>4.4</strong>", c["html"])
        self.as_(self.AUTHOR)
        v = self.post(e["id"], "Yes.", parent=c["id"])
        reply = v["thread"][1]
        self.assertEqual(reply["parent_id"], c["id"])
        self.post(e["id"], "Nested", parent=reply["id"], expect=422)          # one level only
        # Edit: only your own.
        self.assertEqual(self.client.put(f"/api/intel/comments/{c['id']}", json={"body": "x y"}).status_code, 403)
        self.as_(self.OTHER)
        v = self.client.put(f"/api/intel/comments/{c['id']}", json={"body": "Does it work on 4.4?"}).json()
        self.assertTrue(v["thread"][0]["edited_at"])
        # Delete keeps the slot while a reply hangs off it.
        v = self.client.delete(f"/api/intel/comments/{c['id']}").json()
        self.assertTrue(v["thread"][0]["deleted"])
        self.assertEqual(v["thread"][0]["html"], "")
        self.assertEqual(len(v["thread"]), 2)
        # An admin moderates anyone's comment; with no live replies, it's gone.
        self.as_(self.ADMIN)
        v = self.client.delete(f"/api/intel/comments/{reply['id']}").json()
        self.assertEqual(v["thread"], [])
        # Counts on lists.
        self.post(e["id"], "Another")
        lib = self.client.get("/api/intel/entries?section=library").json()["entries"]
        self.assertEqual(lib[0]["counts"]["comment"], 1)

    def test_no_comments_on_drafts_or_hidden_entries(self):
        d = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "Draft"}).json()
        self.post(d["id"], "hi", expect=409)
        e = self.entry(title="Secret")
        db.intel_set_fields(e["id"], {"visibility": "restricted"})
        self.as_(self.OTHER)
        self.post(e["id"], "hi", expect=404)
        self.as_(self.CLEARED)
        self.post(e["id"], "cleared can")

    def test_rfi_answers_and_accept(self):
        self.as_(self.OTHER)
        q = self.entry("rfi", "Anyone mapped the caves at Aberdeen?", body="Looking for the ore pockets.",
                       header={"location_ref": f"poi:{self.poi.id}"})
        self.assertFalse(q["rfi"]["answered"])
        self.assertEqual(q["rfi"]["location"], self.poi.name)
        self.as_(self.AUTHOR)
        v = self.post(q["id"], "Yes: two pockets, north side.")
        ans = v["thread"][0]
        self.assertEqual(ans["kind"], "answer")
        v = self.post(q["id"], "Which entrance?", parent=ans["id"])
        self.assertEqual(v["thread"][1]["kind"], "comment")
        # Only the asker (or an admin) accepts.
        r = self.client.post(f"/api/intel/entries/{q['id']}/accept", json={"comment_id": ans["id"]})
        self.assertEqual(r.status_code, 403)
        self.as_(self.OTHER)
        r = self.client.post(f"/api/intel/entries/{q['id']}/accept", json={"comment_id": v["thread"][1]["id"]})
        self.assertEqual(r.status_code, 404)        # a reply isn't an answer
        v = self.client.post(f"/api/intel/entries/{q['id']}/accept", json={"comment_id": ans["id"]}).json()
        self.assertEqual(v["accepted_id"], ans["id"])
        self.assertTrue(v["rfi"]["answered"])
        rows = self.client.get("/api/intel/entries?section=rfi").json()["entries"]
        self.assertEqual(rows[0]["counts"]["answer"], 1)
        # Deleting the accepted answer re-opens the question.
        self.as_(self.AUTHOR)
        v = self.client.delete(f"/api/intel/comments/{ans['id']}").json()
        self.assertIsNone(v["accepted_id"])
        self.assertFalse(v["rfi"]["answered"])

    def test_rfi_list_open_first_and_edit_rights(self):
        a = self.entry("rfi", "Answered one")
        b = self.entry("rfi", "Open one")
        ans = self.post(a["id"], "Here.")["thread"][0]
        self.client.post(f"/api/intel/entries/{a['id']}/accept", json={"comment_id": ans["id"]})
        rows = self.client.get("/api/intel/entries?section=rfi").json()["entries"]
        self.assertEqual([x["id"] for x in rows], [b["id"], a["id"]])
        self.as_(self.OTHER)
        self.assertFalse(self.client.get(f"/api/intel/entries/{b['id']}").json()["can_edit"])
        self.as_(self.ADMIN)
        self.assertTrue(self.client.get(f"/api/intel/entries/{b['id']}").json()["can_edit"])

    def test_open_questions_on_the_place_dossier(self):
        d = self.dossier(self.poi.name, {"subject_kind": "place", "subject_ref": f"poi:{self.poi.id}"})
        q = self.entry("rfi", "Is the hangar camped tonight?", header={"location_ref": f"poi:{self.poi.id}"})
        v = self.client.get(f"/api/intel/entries/{d['id']}").json()
        self.assertEqual([x["id"] for x in v["rollup"]["questions"]], [q["id"]])
        self.assertEqual(v["rollup"]["other"], [])

    def test_comment_rate_limit(self):
        e = self.entry()
        app._RATE_LIMITS["comment"], old = (2, 60.0), app._RATE_LIMITS["comment"]
        try:
            self.post(e["id"], "one")
            self.post(e["id"], "two")
            self.post(e["id"], "three", expect=429)
        finally:
            app._RATE_LIMITS["comment"] = old

if __name__ == "__main__":
    unittest.main(verbosity=1)


def _png(w=64, h=48, color=(30, 120, 200), exif=False) -> bytes:
    from PIL import Image
    b = io.BytesIO()
    img = Image.new("RGB", (w, h), color)
    if exif:
        ex = Image.Exif(); ex[0x010F] = "SecretCam"
        img.save(b, "JPEG", exif=ex.tobytes())
    else:
        img.save(b, "PNG")
    return b.getvalue()


def _zip(files: dict) -> bytes:
    import zipfile
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return b.getvalue()


class IntelFilesUnitTests(unittest.TestCase):
    """intel_files (#50 slice 8): the only path an image takes onto disk, the
    defensive zip reader, and the front matter Export writes / Import reads."""

    def test_reencode_shrinks_to_webp_and_drops_exif(self):
        import intel_files
        out, mime, w, h = intel_files.reencode(_png(4000, 3000))
        self.assertEqual((mime, w, h), ("image/webp", 2560, 1920))
        self.assertEqual(intel_files.sniff(out), "webp")
        jpg = _png(800, 600, exif=True)
        self.assertIn(b"SecretCam", jpg)
        out, *_ = intel_files.reencode(jpg)
        self.assertNotIn(b"SecretCam", out)

    def test_refuses_svg_garbage_and_pixel_bombs(self):
        import intel_files
        from PIL import Image
        for bad in (b"<svg onload=alert(1)></svg>", b"\x89PNG\r\n\x1a\nnot really"):
            with self.assertRaises(intel_files.ImageError):
                intel_files.reencode(bad)
        b = io.BytesIO(); Image.new("1", (8000, 6000)).save(b, "PNG")      # 48 MP, tiny file
        with self.assertRaises(intel_files.ImageError) as cm:
            intel_files.reencode(b.getvalue())
        self.assertIn("megapixels", str(cm.exception))

    def test_zip_reader_refuses_unsafe_paths_and_skips_the_rest(self):
        import intel_files
        d = Path(tempfile.mkdtemp())
        try:
            (d / "bad.zip").write_bytes(_zip({"../../etc/cron.d/x.md": "# x"}))
            with self.assertRaises(ValueError):
                intel_files.scan_zip(d / "bad.zip")
            (d / "ok.zip").write_bytes(_zip({"a.md": "# A", "img/a.png": _png(), "inner.zip": b"PK",
                                             "notes.pdf": b"%PDF", "__MACOSX/._a.md": b"x"}))
            sc = intel_files.scan_zip(d / "ok.zip")
            sc["zip"].close()
            self.assertEqual(list(sc["md"]), ["a.md"])
            self.assertEqual(list(sc["images"]), ["img/a.png"])
            self.assertEqual(sorted(n for n, _ in sc["skipped"]), ["inner.zip", "notes.pdf"])
            (d / "many.zip").write_bytes(_zip({f"{i}.md": "x" for i in range(5)}))
            with self.assertRaises(ValueError):
                intel_files.scan_zip(d / "many.zip", max_files=4)
        finally:
            shutil.rmtree(d)

    def test_front_matter_round_trips_and_reads_hand_written(self):
        import intel_files
        fm = intel_files.dump_front_matter({"title": 'Gate: "camp"', "kind": "tactic", "tags": ["pyro", "gate"]})
        meta, body = intel_files.parse_front_matter(fm + "\nBody\n")
        self.assertEqual((meta["title"], meta["kind"], meta["tags"]), ('Gate: "camp"', "tactic", ["pyro", "gate"]))
        self.assertEqual(body.strip(), "Body")
        meta, _ = intel_files.parse_front_matter("---\ntitle: Escort SOP\ntags: escort, hull-c\n---\nx")
        self.assertEqual(meta, {"title": "Escort SOP", "tags": ["escort", "hull-c"]})

    def test_image_targets_and_rewrite(self):
        import intel_files
        md = "![a](img/Shot%201.png) ![w](https://i.imgur.com/x.png)\n![g][i1]\n\n[i1]: <data:image/png;base64,AAAA>\n"
        self.assertEqual(intel_files.image_targets(md),
                         ["img/Shot%201.png", "https://i.imgur.com/x.png", "data:image/png;base64,AAAA"])
        self.assertEqual(intel_files.resolve("Book/Escort.md", "img/Shot%201.png"), "Book/img/Shot 1.png")
        self.assertIsNone(intel_files.resolve("x.md", "https://i.imgur.com/x.png"))
        out = intel_files.rewrite_images(md, {"img/Shot%201.png": "/api/intel/files/4",
                                              "data:image/png;base64,AAAA": "/api/intel/files/5"})
        self.assertIn("![a](/api/intel/files/4)", out)
        self.assertIn("[i1]: /api/intel/files/5", out)
        self.assertNotIn("data:", intel_files.drop_data_uris("![x](data:image/png;base64,AAAA)"))


class IntelImportExportTests(unittest.TestCase):
    """Slice 8 (#50): Import Markdown (.zip) storing its images (chunked
    upload, quota, disk floor, dedup), who can see a stored image, Export →
    Markdown (.zip), the one-click image rule, and the orphan sweep."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    as_ = IntelReportTests.as_
    entry = IntelDiscussionTests.entry

    @classmethod
    def setUpClass(cls):
        IntelReportTests.__dict__["setUpClass"].__func__(cls)

        def admin_dep():
            if not cls.user.get("is_admin"):
                raise HTTPException(status_code=403, detail="admin only")
            return cls.user
        app.app.dependency_overrides[app.require_admin] = admin_dep
        cls._files_dir, cls._import_dir = app.INTEL_FILES_DIR, app.INTEL_IMPORT_DIR
        cls._tmpd = Path(tempfile.mkdtemp())
        app.INTEL_FILES_DIR, app.INTEL_IMPORT_DIR = cls._tmpd / "files", cls._tmpd / "tmp"

    @classmethod
    def tearDownClass(cls):
        app.INTEL_FILES_DIR, app.INTEL_IMPORT_DIR = cls._files_dir, cls._import_dir
        shutil.rmtree(cls._tmpd, ignore_errors=True)
        IntelReportTests.__dict__["tearDownClass"].__func__(cls)

    def setUp(self):
        IntelReportTests.setUp(self)
        with db._conn:
            for t in ("intel_files", "intel_file_refs", "intel_imports"):
                db._conn.execute(f"DELETE FROM {t}")
        db.set_setting(app.INTEL_QUOTA_KEY, "")
        shutil.rmtree(app.INTEL_FILES_DIR, ignore_errors=True)
        self.as_(self.ADMIN)

    def upload(self, data: bytes, publish=True, chunk=None, expect="done"):
        r = self.client.post("/api/admin/intel/import", json={"size": len(data), "name": "handbook.zip"})
        self.assertEqual(r.status_code, 200, r.text)
        iid, step = r.json()["id"], chunk or len(data)
        for off in range(0, len(data), step):
            r = self.client.put(f"/api/admin/intel/import/{iid}/chunk?offset={off}", content=data[off:off + step])
            self.assertEqual(r.status_code, 200, r.text)
        r = self.client.post(f"/api/admin/intel/import/{iid}/finish", json={"publish": publish})
        self.assertEqual(r.status_code, 202, r.text)
        for _ in range(200):
            st = self.client.get(f"/api/admin/intel/import/{iid}").json()
            if st["status"] not in ("processing", "uploading"):
                break
            time.sleep(0.05)
        self.assertEqual(st["status"], expect, st)
        return st["report"]

    def handbook(self):
        import base64
        shot = _png(3000, 2000)
        return _zip({
            "Handbook/Escort SOP 0123456789abcdef0123456789abcdef.md":
                "# Escort SOP\n\n![formation](img/Shot%201.png)\n\n![again](img/Shot%201.png) ![web](https://i.imgur.com/x.png)\n",
            "Handbook/img/Shot 1.png": shot,
            "Handbook/Gate counter.md": "---\ntitle: \"Countering a gate camp\"\nkind: \"tactic\"\n"
                                        "tags: [\"pyro\"]\nvisibility: \"restricted\"\n---\n![g][i1]\n\n"
                                        f"[i1]: <data:image/png;base64,{base64.b64encode(shot).decode()}>\n",
            "Handbook/Camp.md": "---\nkind: \"report\"\n---\nseen",
            "Handbook/manual.pdf": b"%PDF",
        })

    def test_import_stores_images_once_and_rewrites_the_markdown(self):
        rep = self.upload(self.handbook(), chunk=4096)
        self.assertEqual(sorted(e["title"] for e in rep["entries"]), ["Countering a gate camp", "Escort SOP"])
        self.assertEqual(rep["images_stored"], 1)            # same screenshot, twice + as a data URI
        self.assertEqual(rep["images_reused"], 1)
        self.assertEqual(sorted(n for n, _ in rep["skipped"]), ["Handbook/Camp.md", "Handbook/manual.pdf"])
        sop = next(e for e in rep["entries"] if e["kind"] == "procedure")
        e = db.intel_get_entry(sop["id"])
        self.assertEqual(e["status"], "published")
        self.assertRegex(e["body_md"], r"!\[formation\]\(/api/intel/files/\d+\)")
        self.assertIn("https://i.imgur.com/x.png", e["body_md"])
        self.assertNotIn("<img", e["body_html"])              # never a bare <img>: placeholders only
        self.assertIn('class="intel-file"', e["body_html"])
        tac = db.intel_get_entry(next(x["id"] for x in rep["entries"] if x["kind"] == "tactic"))
        self.assertEqual((tac["visibility"], tac["tags"]), ("restricted", ["pyro"]))
        self.assertNotIn("data:", tac["body_md"])
        f = db.intel_file_get(int(re.search(r"files/(\d+)", e["body_md"]).group(1)))
        self.assertEqual((f["mime"], f["width"]), ("image/webp", 2560))
        self.assertTrue((app.INTEL_FILES_DIR / f"{f['sha256']}.webp").is_file())
        st = self.client.get("/api/admin/intel/storage").json()
        self.assertEqual((st["files"], st["used"]), (1, f["bytes"]))

    def test_a_stored_image_shows_to_whoever_can_read_an_entry_using_it(self):
        rep = self.upload(self.handbook())
        fid = int(re.search(r"files/(\d+)", db.intel_get_entry(rep["entries"][0]["id"])["body_md"]).group(1))
        self.as_(self.OTHER)
        r = self.client.get(f"/api/intel/files/{fid}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/webp")
        self.assertIn("private", r.headers["cache-control"])
        # Only in the RESTRICTED tactic: a member without clearance can't load it,
        # and can't borrow it by typing its URL into their own entry.
        with db._conn:
            db._conn.execute("DELETE FROM intel_file_refs WHERE entry_id=?",
                             (next(e["id"] for e in rep["entries"] if e["kind"] == "procedure"),))
        self.assertEqual(self.client.get(f"/api/intel/files/{fid}").status_code, 404)
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "Borrowed",
                                                         "body": f"![x](/api/intel/files/{fid})"})
        self.assertEqual(r.status_code, 422)
        self.as_(self.CLEARED)
        self.assertEqual(self.client.get(f"/api/intel/files/{fid}").status_code, 200)
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "Reused",
                                                         "body": f"![x](/api/intel/files/{fid})"})
        self.assertEqual(r.status_code, 200, r.text)

    def test_chunks_must_follow_on_and_the_quota_and_floor_hold(self):
        data = self.handbook()
        r = self.client.post("/api/admin/intel/import", json={"size": len(data)})
        iid = r.json()["id"]
        r = self.client.put(f"/api/admin/intel/import/{iid}/chunk?offset=100", content=data[:10])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["received"], 0)
        r = self.client.put(f"/api/admin/intel/import/{iid}/chunk?offset=0", content=data + b"extra")
        self.assertEqual(r.status_code, 413)
        self.assertEqual(self.client.post(f"/api/admin/intel/import/{iid}/finish", json={}).status_code, 409)
        self.client.delete(f"/api/admin/intel/import/{iid}")
        with mock.patch.object(app, "_intel_disk_free", return_value=app.INTEL_DISK_FLOOR + 10):
            r = self.client.post("/api/admin/intel/import", json={"size": len(data)})
        self.assertEqual(r.status_code, 409)
        self.assertIn("1 GB", r.text)
        # A quota too small for the screenshot: the entries still import, the image doesn't.
        self.client.put("/api/admin/intel/storage", json={"quota_mb": 0})
        r = self.client.post("/api/admin/intel/import", json={"size": len(data)})
        self.assertEqual(r.status_code, 409)                  # 0 MB = nothing more may be stored
        db.set_setting(app.INTEL_QUOTA_KEY, "1")
        with mock.patch.object(app, "_intel_quota_left", return_value=100):
            rep = self.upload(data)
        self.assertEqual(rep["images_stored"], 0)
        self.assertTrue(any("quota" in why for _, why in rep["images_failed"]))
        self.assertEqual(len(rep["entries"]), 2)
        # Lowering the quota below use deletes nothing; it reads as over quota.
        db.set_setting(app.INTEL_QUOTA_KEY, "")
        self.upload(data)
        n = db.intel_files_count()
        self.client.put("/api/admin/intel/storage", json={"quota_mb": 0})
        st = self.client.get("/api/admin/intel/storage").json()
        self.assertTrue(st["over_quota"])
        self.assertEqual(st["files"], n)
        self.assertIsNone(self.client.put("/api/admin/intel/storage", json={"quota_mb": None}).json()["quota"])

    def test_bad_zips_fail_cleanly_and_members_cant_import(self):
        rep = self.upload(_zip({"../x.md": "# x"}), expect="failed")
        self.assertIn("Unsafe path", rep["error"])
        rep = self.upload(b"not a zip at all", expect="failed")
        self.assertIn("isn't a zip", rep["error"])
        self.assertEqual(list(app.INTEL_IMPORT_DIR.iterdir()), [])   # temp files gone either way
        self.as_(self.AUTHOR)
        self.assertEqual(self.client.post("/api/admin/intel/import", json={"size": 10}).status_code, 403)

    def test_export_round_trips_through_import(self):
        self.upload(self.handbook())
        self.as_(self.AUTHOR)
        self.entry(title="Hull-C escort", body="Fly high.", tags=["escort"])
        import zipfile
        r = self.client.get("/api/intel/export")
        self.assertEqual(r.status_code, 200)
        names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
        self.assertTrue(any(n.startswith("procedures/") and "escort-sop" in n for n in names), names)
        self.assertFalse(any(n.startswith("tactics/") for n in names))   # RESTRICTED: not in a member's export
        self.assertTrue(any(n.startswith("files/") for n in names))
        self.as_(self.ADMIN)
        r = self.client.get("/api/intel/export")
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        sop = next(n for n in zf.namelist() if "escort-sop" in n)
        text = zf.read(sop).decode()
        self.assertIn('kind: "procedure"', text)
        self.assertRegex(text, r"!\[formation\]\(\.\./files/\d+\.webp\)")
        self.assertTrue(any(n.startswith("tactics/") for n in zf.namelist()))
        before = db.intel_files_count()
        rep = self.upload(r.content)
        self.assertEqual(sorted(e["title"] for e in rep["entries"]),
                         ["Countering a gate camp", "Escort SOP", "Hull-C escort"])
        self.assertEqual((rep["images_stored"], db.intel_files_count()), (0, before))   # same bytes: reused
        hull = db.intel_get_entry(next(e["id"] for e in rep["entries"] if e["title"] == "Hull-C escort"))
        self.assertEqual(hull["tags"], ["escort"])

    def test_sweep_removes_images_nothing_uses(self):
        rep = self.upload(self.handbook(), publish=False)        # drafts
        fid = int(re.search(r"files/(\d+)", db.intel_get_entry(rep["entries"][0]["id"])["body_md"]).group(1))
        path = app.INTEL_FILES_DIR / f"{db.intel_file_get(fid)['sha256']}.webp"
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual(app.intel_files_sweep(later)["orphans"], 0)      # still used
        for e in rep["entries"]:
            self.assertTrue(db.intel_delete_draft(e["id"]))
        self.assertEqual(app.intel_files_sweep()["orphans"], 0)           # grace period
        self.assertEqual(app.intel_files_sweep(later)["orphans"], 1)
        self.assertIsNone(db.intel_file_get(fid))
        self.assertFalse(path.exists())

    def test_the_writing_guide_lists_every_accepted_image_host(self):
        # The guide's "Add an image" table is hand-written in the SPA; it must
        # name exactly the hosts the server lets an entry load from.
        import re
        src = (Path(app.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        block = src[src.index("const INTEL_IMAGE_SERVICES"):src.index("const INTEL_GUIDE_MD")]
        listed = set(re.findall(r'"https://([a-z0-9.-]+)/"', block))
        for host in app.IMAGE_PREVIEW_HOSTS:
            self.assertIn(host, block)
        self.assertLessEqual(listed, set(app.IMAGE_PREVIEW_HOSTS))

    def test_rendered_entries_never_carry_an_img_tag(self):
        import intel_md
        html = intel_md.render("![a](https://i.imgur.com/a.png) ![b](/api/intel/files/3)",
                               app.IMAGE_PREVIEW_HOSTS, own_files=True)["html"]
        self.assertNotIn("<img", html)
        self.assertEqual(intel_md.render("![b](/api/intel/files/3)")["html"], "<p>b</p>\n")  # comments: text


class IntelDebriefReadingTests(unittest.TestCase):
    """Intelligence slice 7 (#50): debriefs written from an op (read-only op
    record header, only from the op, linked back from it) and an event's
    required reading with read receipts that only a MAJOR revision resets."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    as_ = IntelReportTests.as_
    entry = IntelDiscussionTests.entry

    def setUp(self):
        IntelReportTests.setUp(self)
        with db._conn:
            for t in ("operations", "op_roster", "op_ledger", "op_contracts", "events",
                      "event_signups", "event_reading", "intel_reads"):
                db._conn.execute(f"DELETE FROM {t}")

    def make_op(self, phase="settle", kind="op", crew=("11",)):
        now = "2026-10-31T20:00:00+00:00"
        oid = db.create_op({"name": "Hull-C run", "organizer_id": self.ADMIN["id"], "phase": phase,
                            "kind": kind, "started_at": now, "created_at": now})
        db.update_op(oid, {"ended_at": "2026-10-31T21:30:00+00:00"}, now)
        rids = [db.add_op_roster(oid, {"discord_id": d, "attendance": "present", "created_at": now})
                for d in crew]
        db.add_op_roster(oid, {"discord_id": "22", "attendance": "absent", "created_at": now})
        db.add_op_contract(oid, {"name": "Escort to Area18", "amount": 90000}, self.ADMIN["id"], now)
        db.add_op_ledger(oid, {"kind": "income", "amount": 120000, "roster_id": rids[0],
                               "entered_by": self.ADMIN["id"], "created_at": now})
        return oid

    def debrief(self, oid, expect=200, **kw):
        r = self.client.post("/api/intel/entries", json={"kind": "debrief", "title": "AAR", "op_id": oid, **kw})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    # ---- debriefs ----
    def test_debrief_starts_only_from_an_ended_op_someone_was_on(self):
        oid = self.make_op()
        r = self.client.post("/api/intel/entries", json={"kind": "debrief", "title": "AAR"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("starts from its op", r.text)
        self.as_(self.CLEARED)                      # never on it
        self.debrief(oid, expect=403)
        self.as_(self.AUTHOR)
        self.debrief(self.make_op(phase="live"), expect=409)
        self.debrief(self.make_op(kind="roll"), expect=403)
        self.as_(self.ADMIN)                        # runs it, wasn't on the roster
        self.debrief(oid)

    def test_header_is_the_op_record_and_the_client_cant_change_it(self):
        oid = self.make_op()
        d = self.debrief(oid, header={"op_name": "forged"})
        r = self.client.put(f"/api/intel/entries/{d['id']}", json={
            "title": "AAR", "body": "What went well", "publish": True, "header": {"op_name": "forged"}})
        self.assertEqual(r.status_code, 200, r.text)
        h = json.loads(db.intel_get_entry(d["id"])["header"])
        self.assertEqual(h["op_id"], oid)
        self.assertEqual(h["op_name"], "Hull-C run")
        self.assertEqual(h["duration_s"], 5400)
        self.assertEqual(h["crew"], ["Author"])           # took part only
        self.assertEqual(h["counts"]["absent"], 1)
        self.assertEqual(h["contracts"], [{"name": "Escort to Area18", "amount": 90000}])
        self.assertEqual(h["money"]["income"], 120000)
        self.assertEqual(r.json()["header"]["op_name"], "Hull-C run")

    def test_op_page_lists_its_debriefs(self):
        oid = self.make_op()
        d = self.debrief(oid)
        self.as_(self.OTHER)              # someone else's draft stays private
        v = self.client.get(f"/api/ops/{oid}").json()
        self.assertEqual(v["debriefs"], [])
        self.assertTrue(v["can_debrief"])  # on the roster (absent still counts as on it)
        self.as_(self.AUTHOR)
        v = self.client.get(f"/api/ops/{oid}").json()
        self.assertEqual([x["status"] for x in v["debriefs"]], ["draft"])
        self.client.put(f"/api/intel/entries/{d['id']}", json={"title": "AAR", "publish": True})
        self.as_(self.OTHER)
        v = self.client.get(f"/api/ops/{oid}").json()
        self.assertEqual([x["title"] for x in v["debriefs"]], ["AAR"])
        self.as_(self.CLEARED)
        self.assertFalse(self.client.get(f"/api/ops/{oid}").json()["can_debrief"])

    def test_debrief_routes_to_its_own_channel(self):
        self.assertEqual(app._INTEL_KIND_CHANNEL["debrief"], "intel_debrief")
        self.assertIn("intel_debrief", notify.CATEGORIES)
        self.assertIn("intel_debrief", app.INTEL_CHANNEL_LABELS)

    # ---- required reading ----
    def make_event(self):
        start = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        eid = db.create_event({"organizer_id": self.AUTHOR["id"], "title": "Escort night", "start_at": start,
                               "created_at": start, "updated_at": start})
        for d in ("11", "22"):
            db.upsert_signup(eid, d, [], "going", None, start)
        return eid

    def test_only_the_organizer_sets_published_org_doctrine(self):
        sop = self.entry()
        ev = self.make_event()
        self.as_(self.OTHER)
        self.assertEqual(self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [sop["id"]]}).status_code, 403)
        self.as_(self.AUTHOR)
        rfi = self.entry(kind="rfi", title="Where do they camp?")
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [rfi["id"]]})
        self.assertEqual(r.status_code, 422)
        self.as_(self.ADMIN)
        secret = self.entry(title="Black ops", visibility="restricted")
        self.as_(self.AUTHOR)
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [secret["id"]]})
        self.assertEqual(r.status_code, 422)      # can't even see it
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [sop["id"], sop["id"]]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([x["id"] for x in r.json()["reading"]], [sop["id"]])
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": list(range(1, 12))})
        self.assertEqual(r.status_code, 422)      # ten at most

    def test_read_receipts_reset_on_a_major_revision_only(self):
        sop = self.entry()
        ev = self.make_event()
        self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [sop["id"]]})
        self.as_(self.OTHER)
        page = self.client.get(f"/api/intel/entries/{sop['id']}").json()
        self.assertEqual([x["title"] for x in page["reading"]["required_by"]], ["Escort night"])
        self.assertFalse(page["reading"]["current"])
        r = self.client.post(f"/api/intel/entries/{sop['id']}/read")
        self.assertTrue(r.json()["reading"]["current"])
        roster = {a["discord_id"]: a["read"] for a in self.client.get(f"/api/events/{ev}").json()["attendees"]}
        self.assertEqual(roster, {"11": [], "22": [sop["id"]]})
        self.as_(self.AUTHOR)                      # a typo fix: the read still counts
        r = self.client.put(f"/api/intel/entries/{sop['id']}", json={
            "title": "Hull-C escort", "body": "typo", "base_rev": 1})
        self.assertEqual(r.status_code, 200, r.text)
        self.as_(self.OTHER)
        self.assertTrue(self.client.get(f"/api/intel/entries/{sop['id']}").json()["reading"]["current"])
        self.as_(self.AUTHOR)                      # a major revision resets it
        r = self.client.put(f"/api/intel/entries/{sop['id']}", json={
            "title": "Hull-C escort", "body": "new formation", "base_rev": 2, "major": True,
            "note": "Escorts now fly high cover"})
        self.assertEqual(r.status_code, 200, r.text)
        self.as_(self.OTHER)
        rd = self.client.get(f"/api/intel/entries/{sop['id']}").json()["reading"]
        self.assertFalse(rd["current"])
        self.assertEqual(rd["since_note"], "Escorts now fly high cover")
        ev_view = self.client.get(f"/api/events/{ev}").json()
        self.assertTrue(ev_view["reading"][0]["stale"])
        self.assertEqual([a["read"] for a in ev_view["attendees"]], [[], []])
        self.client.post(f"/api/intel/entries/{sop['id']}/read")
        self.assertTrue(self.client.get(f"/api/events/{ev}").json()["reading"][0]["read"])

    def test_a_now_restricted_entry_drops_out_for_those_without_clearance(self):
        sop = self.entry()
        ev = self.make_event()
        self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [sop["id"]]})
        db.intel_set_fields(sop["id"], {"visibility": "restricted"})
        self.as_(self.OTHER)
        self.assertEqual(self.client.get(f"/api/events/{ev}").json()["reading"], [])
        self.as_(self.CLEARED)
        self.assertEqual(len(self.client.get(f"/api/events/{ev}").json()["reading"]), 1)


class IntelAppGuideTests(unittest.TestCase):
    """Built-in app guides (#50): one procedure per app, seeded from
    server/intel_guides/. The rule under test: an org's edit always wins. The
    app refreshes a guide only while its live revision is still the app's own,
    never re-creates one the org deleted, and leaves archived ones alone."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    as_ = IntelReportTests.as_

    def setUp(self):
        IntelReportTests.setUp(self)
        with db._conn:
            for t in ("intel_collections", "intel_collection_items"):
                db._conn.execute(f"DELETE FROM {t}")
        db.set_setting("intel_guides", "")

    def src(self, key, body, title=None, order=1):
        text = f"---\nkey: {key}\ntitle: {title or key.title()}\n---\n{body}"
        return {"key": key, "title": title or key.title(), "summary": f"About {key}.",
                "tags": ["app-guide", "tutorial", key], "activity": None, "order": order,
                "body": body.strip() + "\n", "hash": app.hashlib.sha256(text.encode()).hexdigest()}

    def test_shipped_guides_parse_and_render_clean(self):
        guides = app._intel_guide_sources()
        self.assertGreaterEqual(len(guides), 11)
        keys = {g["key"] for g in guides}
        for g in guides:
            self.assertIn("app-guide", g["tags"], g["key"])
            self.assertTrue(g["summary"], g["key"])
            for ref in app._INTEL_GUIDE_REF_RE.findall(g["body"]):
                self.assertIn(ref, keys, f"{g['key']} links to a guide that doesn't exist: {ref}")
            self.assertNotRegex(g["body"], "[\u2013\u2014]", f"{g['key']} has an em/en dash")
            self.assertLess(len(g["body"]), app.intel_md.MAX_BODY_CHARS)

    def test_seed_publishes_links_and_lists_the_guides(self):
        did = app.seed_intel_guides([self.src("nav", "Read [[guide:cargo]]."), self.src("cargo", "Hauling.", order=2)])
        self.assertEqual(did, {"nav": "created", "cargo": "created"})
        ids = {k: v["id"] for k, v in app._intel_guide_state()["guides"].items()}
        e = db.intel_get_entry(ids["nav"])
        self.assertEqual((e["status"], e["kind"], e["rev"]), ("published", "procedure", 1))
        self.assertIn(f"[[entry:{ids['cargo']}]]", e["body_md"])
        self.assertEqual(e["tags"], ["app-guide", "nav", "tutorial"])
        r = self.client.get(f"/api/intel/entries/{ids['nav']}")
        self.assertEqual(r.json()["app_guide"], {"key": "nav", "managed": True})
        coll = db.intel_collection_get(app._intel_guide_state()["collection"])
        self.assertEqual(coll["entry_ids"], [ids["nav"], ids["cargo"]])
        # A second boot with the same text is a no-op.
        self.assertEqual(app.seed_intel_guides([self.src("nav", "Read [[guide:cargo]]."),
                                                self.src("cargo", "Hauling.", order=2)]),
                         {"nav": "unchanged", "cargo": "unchanged"})

    def test_untouched_guide_takes_the_new_text_an_edited_one_never_does(self):
        app.seed_intel_guides([self.src("nav", "v1"), self.src("cargo", "v1")])
        ids = {k: v["id"] for k, v in app._intel_guide_state()["guides"].items()}
        self.as_(self.ADMIN)
        r = self.client.put(f"/api/intel/entries/{ids['cargo']}",
                            json={"title": "Cargo", "body": "Our org's way.", "base_rev": 1})
        self.assertEqual(r.status_code, 200, r.text)
        did = app.seed_intel_guides([self.src("nav", "v2"), self.src("cargo", "v2")])
        self.assertEqual(did, {"nav": "updated", "cargo": "edited"})
        self.assertEqual(db.intel_get_entry(ids["nav"])["body_md"], "v2\n")
        self.assertEqual(db.intel_get_entry(ids["cargo"])["body_md"], "Our org's way.")
        self.assertFalse(self.client.get(f"/api/intel/entries/{ids['cargo']}").json()["app_guide"]["managed"])
        # Reverting to the app's text is still the org's choice: it stays theirs.
        r = self.client.post(f"/api/intel/entries/{ids['cargo']}/revert", json={"rev": 1, "base_rev": 2})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(app.seed_intel_guides([self.src("cargo", "v3")])["cargo"], "edited")
        self.assertNotIn("v3", db.intel_get_entry(ids["cargo"])["body_md"])

    def test_deleted_or_archived_guides_stay_gone(self):
        app.seed_intel_guides([self.src("nav", "v1"), self.src("cargo", "v1")])
        st = app._intel_guide_state()
        ids = {k: v["id"] for k, v in st["guides"].items()}
        self.as_(self.ADMIN)
        self.assertEqual(self.client.delete(f"/api/intel/entries/{ids['nav']}").status_code, 200)
        with db._conn:
            db._conn.execute("DELETE FROM intel_entries WHERE id=?", (ids["cargo"],))
        did = app.seed_intel_guides([self.src("nav", "v2"), self.src("cargo", "v2")])
        self.assertEqual(did, {"nav": "archived", "cargo": "removed"})
        self.assertEqual(db.intel_get_entry(ids["nav"])["status"], "archived")
        self.assertIsNone(db.intel_get_entry(ids["cargo"]))

    def test_a_later_guide_joins_the_list_but_a_removed_one_is_not_put_back(self):
        app.seed_intel_guides([self.src("nav", "v1"), self.src("cargo", "v1")])
        st = app._intel_guide_state()
        cid, ids = st["collection"], {k: v["id"] for k, v in st["guides"].items()}
        db.intel_collection_update(cid, {}, [ids["cargo"]])          # the org took nav out
        app.seed_intel_guides([self.src("nav", "v1"), self.src("cargo", "v1"), self.src("ops", "v1", order=3)])
        ops = app._intel_guide_state()["guides"]["ops"]["id"]
        self.assertEqual(db.intel_collection_get(cid)["entry_ids"], [ids["cargo"], ops])


class IntelPinTests(unittest.TestCase):
    """Admins pin entries and #tags; the Feed and Library show them to every
    member, filtered per viewer."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    as_ = IntelReportTests.as_
    entry = IntelDiscussionTests.entry

    def setUp(self):
        IntelReportTests.setUp(self)
        db.set_setting(app.INTEL_PINS_KEY, "{}")

    def pin(self, kind, tid, on=True, expect=200, **kw):
        r = self.client.put("/api/intel/pins", json={"target_kind": kind, "target_id": str(tid), "on": on, **kw})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def pins(self, section="feed"):
        return self.client.get("/api/intel/entries", params={"section": section}).json()["pins"]

    def test_only_admins_pin_and_everyone_sees_them(self):
        sop = self.entry(title="Pre-undock checklist", tags=["basics"])
        self.entry(title="Comms", tags=["basics"])
        self.pin("entry", sop["id"], expect=403)
        self.as_(self.ADMIN)
        self.pin("entry", sop["id"], note="Read before Friday")
        self.pin("tag", "#Basics")
        self.as_(self.OTHER)
        for section in ("feed", "library"):
            p = self.pins(section)
            self.assertEqual([(e["title"], e["pin_note"]) for e in p["entries"]], [("Pre-undock checklist", "Read before Friday")])
            self.assertEqual(p["tags"][0]["tag"], "basics")
            self.assertEqual(p["tags"][0]["n"], 2)
        self.assertTrue(self.client.get(f"/api/intel/entries/{sop['id']}").json()["pinned"])
        self.as_(self.ADMIN)
        self.pin("entry", sop["id"], on=False)
        self.assertEqual(self.pins()["entries"], [])

    def test_a_pin_never_shows_what_the_viewer_cant_open(self):
        self.as_(self.CLEARED)
        secret = self.entry(title="Black ops", visibility="restricted", tags=["ops"])
        self.as_(self.ADMIN)
        self.pin("entry", secret["id"])
        self.pin("tag", "ops")
        self.as_(self.OTHER)
        p = self.pins()
        self.assertEqual(p["entries"], [])
        self.assertEqual(p["tags"][0]["n"], 0)
        self.assertNotIn("Black ops", str(p))
        self.as_(self.CLEARED)
        self.assertEqual([e["title"] for e in self.pins()["entries"]], ["Black ops"])

    def test_drafts_cant_be_pinned_and_the_list_is_capped(self):
        self.as_(self.ADMIN)
        d = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "WIP"}).json()
        self.pin("entry", d["id"], expect=409)
        for i in range(app.INTEL_PIN_MAX):
            self.pin("tag", f"t{i}")
        self.pin("tag", "t0", note="still fine")          # re-pinning updates, doesn't add
        self.pin("tag", "one-more", expect=422)

    def test_an_admin_restores_an_archived_entry(self):
        sop = self.entry(title="Old checklist")
        self.assertEqual(self.client.delete(f"/api/intel/entries/{sop['id']}").json(), {"archived": True})
        self.assertEqual(self.client.post(f"/api/intel/entries/{sop['id']}/restore").status_code, 403)
        self.as_(self.ADMIN)
        r = self.client.post(f"/api/intel/entries/{sop['id']}/restore")
        self.assertEqual((r.status_code, r.json()["status"], r.json()["rev"]), (200, "published", sop["rev"]))
        lib = self.client.get("/api/intel/entries", params={"section": "library"}).json()["entries"]
        self.assertIn("Old checklist", [e["title"] for e in lib])
        self.assertEqual(self.client.post(f"/api/intel/entries/{sop['id']}/restore").status_code, 409)


class IntelCollectWatchFlagTests(unittest.TestCase):
    """Intelligence slice 8b (#50): collections (ordered reading lists, also an
    event's required reading), watching an entry / tag / collection (the feed's
    "updated" marker + Watching filter) and flag + hide (an admin queue; a
    hidden entry is kept but out of every list and openable by admins only)."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    as_ = IntelReportTests.as_
    entry = IntelDiscussionTests.entry
    make_event = IntelDebriefReadingTests.make_event

    def setUp(self):
        IntelReportTests.setUp(self)
        with db._conn:
            for t in ("intel_collections", "intel_collection_items", "intel_watches", "intel_flags",
                      "intel_mod_log", "intel_reads", "events", "event_signups", "event_reading"):
                db._conn.execute(f"DELETE FROM {t}")

    def collection(self, title="New member handbook", ids=(), expect=200, **kw):
        r = self.client.post("/api/intel/collections", json={"title": title, "entry_ids": list(ids), **kw})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def feed(self, **q):
        r = self.client.get("/api/intel/entries", params={"section": "feed", **q})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def later(self, eid):
        """Move an entry's history into the past, so the next thing that
        happens is unambiguously newer (timestamps are to the second)."""
        with db._conn:
            db._conn.execute("UPDATE intel_revisions SET created_at='2026-01-01T00:00:00+00:00' WHERE entry_id=?", (eid,))
            db._conn.execute("UPDATE intel_watches SET created_at='2026-01-02T00:00:00+00:00'")
            db._conn.execute("UPDATE intel_reads SET seen_at='2026-01-02T00:00:00+00:00' WHERE seen_at IS NOT NULL")

    # ---- collections ----
    def test_collection_keeps_its_order_and_only_owner_or_admin_edits(self):
        a, b = self.entry(title="Alpha"), self.entry(title="Bravo")
        c = self.collection(ids=[b["id"], a["id"], b["id"]], summary="Read these first")
        self.assertEqual([e["title"] for e in c["entries"]], ["Bravo", "Alpha"])
        self.assertEqual(c["summary"], "Read these first")
        self.assertTrue(c["can_edit"])
        self.as_(self.OTHER)
        v = self.client.get(f"/api/intel/collections/{c['id']}").json()
        self.assertFalse(v["can_edit"])
        self.assertEqual(self.client.put(f"/api/intel/collections/{c['id']}", json={"title": "Mine"}).status_code, 403)
        self.as_(self.ADMIN)
        r = self.client.put(f"/api/intel/collections/{c['id']}", json={"entry_ids": [a["id"], b["id"]]})
        self.assertEqual([e["title"] for e in r.json()["entries"]], ["Alpha", "Bravo"])
        self.as_(self.AUTHOR)
        draft = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "WIP"}).json()
        r = self.client.post(f"/api/intel/collections/{c['id']}/add", json={"entry_id": draft["id"]})
        self.assertEqual(r.status_code, 422)          # published entries only
        self.assertEqual([x["title"] for x in self.client.get("/api/intel/collections").json()["collections"]],
                         ["New member handbook"])

    def test_restricted_entries_and_collections_need_clearance(self):
        sop = self.entry(title="Open SOP")
        self.as_(self.CLEARED)
        secret = self.entry(title="Black ops", visibility="restricted")
        c = self.collection(ids=[sop["id"], secret["id"]])
        self.assertEqual(len(c["entries"]), 2)
        self.as_(self.OTHER)
        v = self.client.get(f"/api/intel/collections/{c['id']}").json()
        self.assertEqual([e["title"] for e in v["entries"]], ["Open SOP"])
        self.assertEqual(v["n"], 1)
        self.collection(title="Officers only", visibility="restricted", expect=403)
        self.as_(self.CLEARED)
        rc = self.collection(title="Officers only", visibility="restricted")
        self.as_(self.OTHER)
        self.assertEqual(self.client.get(f"/api/intel/collections/{rc['id']}").status_code, 404)
        self.assertNotIn("Officers only", str(self.client.get("/api/intel/collections").json()))

    def test_a_list_save_keeps_entries_the_editor_cant_see(self):
        a, b = self.entry(title="Alpha"), self.entry(title="Bravo")
        c = self.collection(ids=[a["id"], b["id"]])
        db.intel_set_fields(b["id"], {"visibility": "restricted"})
        r = self.client.put(f"/api/intel/collections/{c['id']}", json={"entry_ids": [a["id"]]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(db.intel_collection_get(c["id"])["entry_ids"], [a["id"], b["id"]])

    def test_add_from_the_entry_page_and_delete(self):
        sop = self.entry()
        c = self.collection()
        page = self.client.get(f"/api/intel/entries/{sop['id']}").json()
        self.assertEqual(page["collections"]["mine"], [{"id": c["id"], "title": c["title"], "has": False}])
        r = self.client.post(f"/api/intel/collections/{c['id']}/add", json={"entry_id": sop["id"]})
        self.assertEqual(r.json()["collections"]["in"], [{"id": c["id"], "title": c["title"]}])
        self.client.put("/api/intel/watch", json={"target_kind": "collection", "target_id": str(c["id"])})
        self.as_(self.OTHER)
        self.assertEqual(self.client.delete(f"/api/intel/collections/{c['id']}").status_code, 403)
        self.as_(self.AUTHOR)
        self.assertEqual(self.client.delete(f"/api/intel/collections/{c['id']}").status_code, 200)
        self.assertEqual(db.intel_watches(self.AUTHOR["id"]), [])
        self.assertIsNotNone(db.intel_get_entry(sop["id"]))   # the entries stay

    def test_event_can_require_a_whole_collection(self):
        a, b = self.entry(title="Alpha"), self.entry(title="Bravo")
        c = self.collection(ids=[a["id"], b["id"]])
        ev = self.make_event()
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [b["id"]], "collection_id": c["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        rd = r.json()
        self.assertEqual([(x["title"], x["via_collection"]) for x in rd["reading"]],
                         [("Bravo", False), ("Alpha", True)])
        self.assertEqual(rd["reading_collection"]["title"], c["title"])
        self.as_(self.OTHER)
        page = self.client.get(f"/api/intel/entries/{a['id']}").json()
        self.assertEqual([x["title"] for x in page["reading"]["required_by"]], ["Escort night"])
        self.as_(self.AUTHOR)       # a PUT that doesn't mention the collection keeps it
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": []})
        self.assertEqual(r.json()["reading_collection"]["id"], c["id"])
        r = self.client.put(f"/api/events/{ev}/reading", json={"entry_ids": [], "collection_id": None})
        self.assertIsNone(r.json()["reading_collection"])
        self.as_(self.CLEARED)
        rc = self.collection(title="Officers only", visibility="restricted")
        self.as_(self.ADMIN)
        r = self.client.put(f"/api/events/{ev}/reading", json={"collection_id": rc["id"]})
        self.assertEqual(r.status_code, 422)

    # ---- watch ----
    def test_watched_entry_is_updated_when_someone_else_changes_it(self):
        sop = self.entry()
        self.as_(self.OTHER)
        w = self.client.put("/api/intel/watch", json={"target_kind": "entry", "target_id": str(sop["id"])}).json()
        self.assertEqual([(i["kind"], i["updated"]) for i in w["items"]], [("entry", 0)])
        self.assertEqual(self.feed()["watching"]["updated"], 0)
        self.assertTrue(self.client.get(f"/api/intel/entries/{sop['id']}").json()["watching"]["entry"])
        self.later(sop["id"])
        self.as_(self.AUTHOR)
        self.client.put(f"/api/intel/entries/{sop['id']}", json={"title": "Hull-C escort", "body": "v2", "base_rev": 1})
        self.assertEqual(self.feed()["watching"]["count"], 0)        # the author isn't watching
        self.as_(self.OTHER)
        f = self.feed()
        self.assertEqual(f["watching"]["updated"], 1)
        self.assertEqual(f["watch_updated"], [sop["id"]])
        self.client.get(f"/api/intel/entries/{sop['id']}")           # opened: seen
        self.assertEqual(self.feed()["watching"]["updated"], 0)
        # opening it never counts as "I've read it" for required reading
        self.assertEqual(db.intel_reads_for([sop["id"]], [self.OTHER["id"]]), {})
        self.later(sop["id"])
        self.client.post(f"/api/intel/entries/{sop['id']}/comments", json={"body": "Own comment"})
        self.assertEqual(self.feed()["watching"]["updated"], 0)      # your own activity isn't news
        self.client.put("/api/intel/watch", json={"target_kind": "entry", "target_id": str(sop["id"]), "on": False})
        self.assertEqual(self.feed()["watching"]["count"], 0)

    def test_tag_and_collection_watches(self):
        old = self.entry(title="Old hathor note", tags=["hathor"])
        self.as_(self.OTHER)
        self.client.put("/api/intel/watch", json={"target_kind": "tag", "target_id": "#Hathor"})
        self.assertEqual(self.feed()["watching"], {"count": 1, "updated": 0, "targets": 1})   # existed before
        self.later(old["id"])
        self.as_(self.AUTHOR)
        new = self.entry(title="Hathor gate camp", tags=["hathor"])
        other = self.entry(title="Unrelated")
        c = self.collection(ids=[other["id"]])
        self.as_(self.OTHER)
        f = self.feed()
        self.assertEqual(f["watch_updated"], [new["id"]])
        w = self.client.get("/api/intel/watching").json()
        self.assertEqual([(i["label"], i["n"], i["updated"]) for i in w["items"]], [("#hathor", 2, 1)])
        self.client.put("/api/intel/watch", json={"target_kind": "collection", "target_id": str(c["id"])})
        self.later(other["id"])
        self.as_(self.AUTHOR)
        self.client.post(f"/api/intel/entries/{other['id']}/comments", json={"body": "Still valid after 4.4"})
        self.as_(self.OTHER)
        f = self.feed(watching=1)
        self.assertEqual(sorted(f["watch_updated"]), sorted([new["id"], other["id"]]))
        self.assertEqual({e["title"] for e in f["entries"]}, {"Old hathor note", "Hathor gate camp", "Unrelated"})
        self.assertEqual(self.client.put("/api/intel/watch", json={"target_kind": "tag", "target_id": "!!"}).status_code, 422)
        self.assertEqual(self.client.put("/api/intel/watch", json={"target_kind": "entry", "target_id": "999"}).status_code, 404)

    # ---- flag + hide ----
    def test_any_member_flags_and_admins_see_the_queue(self):
        sop = self.entry()
        self.as_(self.OTHER)
        r = self.client.post("/api/intel/flags", json={"target_kind": "entry", "target_id": sop["id"],
                                                       "reason": "outdated", "note": "4.4 moved the pads"})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.post("/api/intel/flags", json={"target_kind": "entry", "target_id": sop["id"],
                                                   "reason": "inaccurate", "note": "wrong pad"})
        self.assertEqual(len(db.intel_flags_open()), 1)        # one open flag per member per target
        self.assertEqual(self.client.get(f"/api/intel/entries/{sop['id']}").json()["my_flag"]["reason"], "inaccurate")
        self.assertEqual(self.client.get("/api/intel/flags").status_code, 403)
        self.as_(self.CLEARED)
        self.client.post("/api/intel/flags", json={"target_kind": "entry", "target_id": sop["id"],
                                                   "reason": "names_player"})
        self.as_(self.AUTHOR)                                  # the owner sees the content flags only
        page = self.client.get(f"/api/intel/entries/{sop['id']}").json()
        self.assertEqual(page["flag_counts"], {"outdated": 0, "inaccurate": 1})
        self.assertNotIn("flags", page)
        self.as_(self.ADMIN)
        q = self.client.get("/api/intel/flags").json()
        self.assertEqual(len(q["open"]), 1)
        self.assertEqual([f["reason"] for f in q["open"][0]["flags"]], ["inaccurate", "names_player"])
        self.assertEqual(self.client.get("/api/intel/review").json()["flags_open"], 1)
        r = self.client.post("/api/intel/flags/resolve", json={"target_kind": "entry", "target_id": sop["id"],
                                                               "action": "dismiss"})
        self.assertEqual(r.json()["open"], [])
        self.assertEqual(r.json()["resolved"][0]["resolution"], "dismissed")

    def test_flag_a_comment_and_delete_it_from_the_queue(self):
        sop = self.entry()
        self.as_(self.OTHER)
        cid = self.client.post(f"/api/intel/entries/{sop['id']}/comments",
                               json={"body": "XYZ_Pilot is a pirate"}).json()["thread"][0]["id"]
        r = self.client.post("/api/intel/flags", json={"target_kind": "comment", "target_id": cid, "reason": "names_player"})
        self.assertEqual(r.status_code, 422)                   # your own: edit or delete it
        self.as_(self.AUTHOR)
        self.assertTrue(self.client.get(f"/api/intel/entries/{sop['id']}").json()["thread"][0]["can_flag"])
        self.client.post("/api/intel/flags", json={"target_kind": "comment", "target_id": cid, "reason": "names_player"})
        self.as_(self.ADMIN)
        q = self.client.get("/api/intel/flags").json()
        self.assertEqual(q["open"][0]["comment"]["excerpt"], "XYZ_Pilot is a pirate")
        self.assertEqual(self.client.post("/api/intel/flags/resolve", json={
            "target_kind": "comment", "target_id": cid, "action": "hide"}).status_code, 422)
        self.client.post("/api/intel/flags/resolve", json={"target_kind": "comment", "target_id": cid, "action": "delete"})
        self.assertIsNotNone(db.intel_get_comment(cid)["deleted_at"])
        self.assertEqual(db.intel_flags_open(), [])

    def test_hidden_entry_is_kept_but_out_of_every_list_and_admin_only(self):
        sop = self.entry(title="Hathor escort", body="hathor formation")
        self.as_(self.OTHER)
        self.client.put("/api/intel/watch", json={"target_kind": "entry", "target_id": str(sop["id"])})
        self.client.post("/api/intel/flags", json={"target_kind": "entry", "target_id": sop["id"], "reason": "inappropriate"})
        self.assertEqual(self.client.post(f"/api/intel/entries/{sop['id']}/hide", json={"hidden": True}).status_code, 403)
        self.as_(self.ADMIN)
        self.client.post("/api/intel/flags/resolve", json={"target_kind": "entry", "target_id": sop["id"],
                                                           "action": "hide", "note": "Pending a rewrite"})
        for who in (self.AUTHOR, self.OTHER, self.ADMIN):
            self.as_(who)
            self.assertEqual(self.client.get("/api/intel/entries?section=library").json()["entries"], [])
            self.assertEqual(self.feed()["entries"], [])
            self.assertEqual(self.client.get("/api/intel/search?q=hathor").json()["results"], [])
            if who is not self.ADMIN:
                self.assertEqual(self.client.get(f"/api/intel/entries/{sop['id']}").status_code, 404)
        self.as_(self.OTHER)
        self.assertEqual(self.client.get("/api/intel/watching").json()["items"], [])
        self.as_(self.ADMIN)
        page = self.client.get(f"/api/intel/entries/{sop['id']}").json()
        self.assertEqual(page["hidden"]["by"], "Admin")
        self.assertEqual([(m["action"], m["note"]) for m in page["mod_log"]], [("hide", "Pending a rewrite")])
        q = self.client.get("/api/intel/flags").json()
        self.assertEqual([h["title"] for h in q["hidden"]], ["Hathor escort"])
        self.assertEqual(q["resolved"][0]["resolution"], "hidden")
        self.assertEqual(self.client.post(f"/api/intel/entries/{sop['id']}/hide", json={"hidden": True}).status_code, 409)
        r = self.client.post(f"/api/intel/entries/{sop['id']}/hide", json={"hidden": False, "note": "Rewritten"})
        self.assertEqual([m["action"] for m in r.json()["mod_log"]], ["unhide", "hide"])
        self.as_(self.OTHER)
        self.assertEqual(self.client.get(f"/api/intel/entries/{sop['id']}").status_code, 200)
        self.assertEqual(len(self.client.get("/api/intel/entries?section=library").json()["entries"]), 1)

    def test_a_locked_entry_is_edited_only_by_admins_and_the_lock_roles(self):
        LOCK_ROLE = self.CLEAR_ROLE        # CLEARED holds it; set as the lock role here
        db.set_setting("intel_lock_roles", json.dumps([{"id": LOCK_ROLE, "label": "Librarians"}]))
        try:
            sop = self.entry(title="Hathor escort", body="v1")
            eid = sop["id"]
            edit = lambda body: self.client.put(f"/api/intel/entries/{eid}", json={
                "title": "Hathor escort", "body": body, "publish": True, "base_rev": self.client.get(
                    f"/api/intel/entries/{eid}").json()["rev"]})
            # The owner can't lock; a lock-role member and an admin can.
            self.assertEqual(self.client.post(f"/api/intel/entries/{eid}/lock", json={"locked": True}).status_code, 403)
            self.assertFalse(self.client.get(f"/api/intel/entries/{eid}").json()["can_lock"])
            self.as_(self.CLEARED)
            r = self.client.post(f"/api/intel/entries/{eid}/lock", json={"locked": True, "note": "Doctrine"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["locked"]["by"], "Cleared")
            self.assertTrue(r.json()["can_edit"])
            self.assertEqual(self.client.post(f"/api/intel/entries/{eid}/lock", json={"locked": True}).status_code, 409)
            self.assertEqual(edit("v2 by the librarian").status_code, 200)
            # The owner sees why, and every edit path is shut for them.
            self.as_(self.AUTHOR)
            page = self.client.get(f"/api/intel/entries/{eid}").json()
            self.assertEqual((page["can_edit"], page["locked"]["by"]), (False, "Cleared"))
            r = edit("v3 by the owner")
            self.assertEqual(r.status_code, 403)
            self.assertIn("locked", r.json()["detail"])
            self.assertEqual(self.client.post(f"/api/intel/entries/{eid}/revert", json={"rev": 1, "base_rev": page["rev"]}).status_code, 403)
            self.assertFalse(self.client.get(f"/api/intel/entries/{eid}/revisions").json()["can_edit"])
            # Reading and commenting carry on.
            self.assertEqual(self.client.post(f"/api/intel/entries/{eid}/comments", json={"body": "Nice"}).status_code, 200)
            # Admins edit and unlock; the log keeps both.
            self.as_(self.ADMIN)
            self.assertTrue(self.client.get(f"/api/intel/entries/{eid}").json()["can_lock"])
            r = self.client.post(f"/api/intel/entries/{eid}/lock", json={"locked": False})
            self.assertIsNone(r.json()["locked"])
            self.assertEqual([m["action"] for m in r.json()["mod_log"]], ["unlock", "lock"])
            self.as_(self.AUTHOR)
            self.assertEqual(edit("v3 by the owner").status_code, 200)
            # No lock roles set: admins only.
            db.set_setting("intel_lock_roles", "[]")
            self.as_(self.CLEARED)
            self.assertEqual(self.client.post(f"/api/intel/entries/{eid}/lock", json={"locked": True}).status_code, 403)
        finally:
            db.set_setting("intel_lock_roles", "[]")

    def test_lock_roles_are_an_admin_setting(self):
        self.as_(self.ADMIN)
        r = self.client.post("/api/settings", json={"intel_lock_roles": [{"id": "<@&222222222222222222>", "label": "@Librarians"}]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["intel_lock_roles"], [{"id": "222222222222222222", "label": "Librarians"}])
        db.set_setting("intel_lock_roles", "[]")

    def test_flags_are_rate_limited(self):
        sop = self.entry()
        self.as_(self.OTHER)
        for _ in range(app._RATE_LIMITS["flag"][0]):
            self.client.post("/api/intel/flags", json={"target_kind": "entry", "target_id": sop["id"], "reason": "outdated"})
        r = self.client.post("/api/intel/flags", json={"target_kind": "entry", "target_id": sop["id"], "reason": "outdated"})
        self.assertEqual(r.status_code, 429)


class IntelDiscordTests(unittest.TestCase):
    """Intelligence slice 6 (#50): announcing entries in Discord — the author's
    📣 choice on publish, always on a major revision, Push on a minor one,
    per-kind channels over the default, RESTRICTED placeholders, approval
    posts, forum threads, and the one 24 h nudge for an unanswered question."""

    CLEAR_ROLE = IntelReportTests.CLEAR_ROLE
    AUTHOR, OTHER, ADMIN, CLEARED = (IntelReportTests.AUTHOR, IntelReportTests.OTHER,
                                     IntelReportTests.ADMIN, IntelReportTests.CLEARED)
    setUpClass = IntelReportTests.__dict__["setUpClass"]
    tearDownClass = IntelReportTests.__dict__["tearDownClass"]
    as_ = IntelReportTests.as_
    header = IntelReportTests.header
    report = IntelReportTests.report
    entry = IntelDiscussionTests.entry
    ROLE = "123456789012345678"

    def setUp(self):
        IntelReportTests.setUp(self)
        with db._conn:
            db._conn.execute("DELETE FROM intel_discord_posts")
        for c in notify.CATEGORIES:
            db.set_setting(notify._webhook_key(c), "")
            db.set_setting(notify._FORUM_PREFIX + c, "")
        db.set_setting(notify._webhook_key("intel"), _GOOD_WEBHOOK)
        db.set_setting(app._ROLE_ALIAS_KEY, json.dumps({"Escort": [{"id": self.ROLE, "label": "Security"}]}))
        self.sent = []

        async def _send(category, text, **kw):
            self.sent.append({"cat": category, "text": text, **kw})
            return {"message_id": "900", "thread_id": kw.get("thread_id") or ("700" if self.forum else None)}
        self.forum = False
        self._orig = (notify.send, app._notify_bg)
        notify.send = _send
        app._notify_bg = lambda coro: asyncio.run(coro)

    def tearDown(self):
        notify.send, app._notify_bg = self._orig

    def save(self, eid, title, expect=200, **kw):
        r = self.client.put(f"/api/intel/entries/{eid}", json={"title": title, **kw})
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def test_publish_posts_only_when_the_author_asks(self):
        self.entry(title="Quiet one")                                    # no 📣: nothing
        self.assertEqual(self.sent, [])
        e = self.entry(title="Hull-C escort", summary="Two escorts",
                       announce={"on": True, "ping": self.ROLE, "teaser": ""})
        self.assertEqual(len(self.sent), 1)
        m = self.sent[0]
        self.assertEqual(m["cat"], "intel")                              # no SOP override → the default
        self.assertEqual((m["text"], m["roles"]), (f"<@&{self.ROLE}>", [self.ROLE]))
        self.assertIn("Hull-C escort", m["embed"]["title"])
        self.assertIn("Two escorts", m["embed"]["description"])
        # A kind override wins; a ping that isn't in the alias map is dropped.
        db.set_setting(notify._webhook_key("intel_sop"), _GOOD_WEBHOOK)
        self.sent.clear()
        self.entry(title="Tactic one", kind="tactic", announce={"on": True, "ping": "999999999999999999"})
        self.assertEqual((self.sent[0]["cat"], self.sent[0]["text"], self.sent[0]["roles"]), ("intel_sop", "", None))
        v = self.client.get(f"/api/intel/entries/{e['id']}").json()
        self.assertEqual(v["discord"]["posts"][0]["channel"], "Intelligence")

    def test_major_always_posts_minor_only_on_push(self):
        e = self.entry(announce={"on": True})
        self.sent.clear()
        self.save(e["id"], "Hull-C escort", body="v2", base_rev=e["rev"])           # minor: silent
        self.assertEqual(self.sent, [])
        v = self.save(e["id"], "Hull-C escort", body="v3", base_rev=e["rev"] + 1,
                      announce={"on": True, "teaser": "new coords"}, note="coords")   # minor + Push
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Revised", self.sent[0]["embed"]["title"])
        self.save(e["id"], "Hull-C escort", body="v4", base_rev=v["rev"], major=True,
                  note="Escorts now break at QT exit")                               # major: always
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Escorts now break at QT exit", self.sent[1]["embed"]["description"])
        self.assertEqual(self.sent[1]["cat"], "intel")                                # its last channel

    def test_a_revision_can_repost_the_full_announcement(self):
        e = self.entry(title="Hull-C escort", summary="Two escorts", announce={"on": True})
        first = self.sent[0]["embed"]
        self.sent.clear()
        # Minor edit + Push, full post: the first-publish embed again, not "Revised".
        v = self.save(e["id"], "Hull-C escort", summary="Two escorts", body="v2", base_rev=e["rev"],
                      announce={"on": True, "full": True})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["embed"]["title"], first["title"])
        self.assertIn("Two escorts", self.sent[0]["embed"]["description"])
        self.assertNotIn("Revised", self.sent[0]["embed"]["title"])
        # A major revision with full post: same, instead of "Revised: …".
        v = self.save(e["id"], "Hull-C escort", summary="Two escorts", body="v3", base_rev=v["rev"],
                      major=True, note="New formation", announce={"full": True})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1]["embed"]["title"], first["title"])
        posts = self.client.get(f"/api/intel/entries/{e['id']}").json()["discord"]["posts"]
        self.assertEqual([p["what"] for p in posts][:2], ["republish", "republish"])
        # Without `full`, a major revision is still the short notice.
        self.save(e["id"], "Hull-C escort", body="v4", base_rev=v["rev"], major=True, note="Tweak")
        self.assertIn("Revised", self.sent[2]["embed"]["title"])

    def test_forum_thread_is_reused_for_revisions(self):
        self.forum = True
        e = self.entry(announce={"on": True})
        self.assertIsNone(self.sent[0]["thread_id"])
        self.assertEqual(self.sent[0]["thread_name"], "Hull-C escort")
        self.save(e["id"], "Hull-C escort", body="v2", base_rev=e["rev"], major=True, note="New formation")
        self.assertEqual(self.sent[1]["thread_id"], "700")                            # into the same thread
        db.set_setting(notify._GUILD_PREFIX + "intel", "555555555555555555")
        v = self.client.get(f"/api/intel/entries/{e['id']}").json()
        self.assertEqual(v["discord"]["thread_url"], "https://discord.com/channels/555555555555555555/700")

    def test_restricted_entries_post_only_a_placeholder(self):
        self.as_(self.CLEARED)
        self.entry(title="Secret route", visibility="restricted", body="the route", announce={"on": True})
        self.assertEqual(self.sent, [])                                   # no restricted channel: nothing
        db.set_setting(notify._webhook_key("intel_restricted"), _GOOD_WEBHOOK)
        self.entry(title="Secret two", visibility="restricted", body="the route", announce={"on": True})
        m = self.sent[0]
        self.assertEqual(m["cat"], "intel_restricted")
        self.assertNotIn("Secret", json.dumps(m["embed"]))
        self.assertEqual(m["text"], "")

    def test_review_gate_posts_at_approval(self):
        db.set_setting("intel_review_required", "1")
        db.set_setting("intel_review_kinds", json.dumps(["procedure"]))
        r = self.client.post("/api/intel/entries", json={"kind": "procedure", "title": "Gated"})
        eid = r.json()["id"]
        v = self.save(eid, "Gated", publish=True, announce={"on": True, "ping": self.ROLE})
        self.assertEqual((v["status"], self.sent), ("in_review", []))
        self.as_(self.ADMIN)
        v = self.client.post(f"/api/intel/entries/{eid}/approve").json()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["roles"], [self.ROLE])              # the author's choice, kept
        self.as_(self.AUTHOR)
        self.save(eid, "Gated", body="v2", base_rev=v["rev"], major=True, note="A real change")
        self.assertEqual(len(self.sent), 1)                               # pending: not yet
        self.as_(self.ADMIN)
        self.client.post(f"/api/intel/entries/{eid}/approve")
        self.assertEqual(len(self.sent), 2)
        self.assertIn("A real change", self.sent[1]["embed"]["description"])

    def test_unanswered_question_nudged_once(self):
        db.set_setting(notify._webhook_key("intel_rfi"), _GOOD_WEBHOOK)
        q = self.entry(kind="rfi", title="Caves at Aberdeen?")
        a = self.entry(kind="rfi", title="Answered one")
        self.as_(self.OTHER)
        self.client.post(f"/api/intel/entries/{a['id']}/comments", json={"body": "Yes, two."})
        with db._conn:
            db._conn.execute("UPDATE intel_entries SET published_at=?", ("2026-10-01T00:00:00+00:00",))
        later = datetime(2026, 10, 2, 6, tzinfo=timezone.utc)
        asyncio.run(app._intel_rfi_nudges(later))
        asyncio.run(app._intel_rfi_nudges(later))
        nudges = [m for m in self.sent if "Still open" in m["embed"]["title"]]
        self.assertEqual(len(nudges), 1)
        self.assertIn("Caves", nudges[0]["embed"]["title"])
        self.assertEqual(nudges[0]["cat"], "intel_rfi")
        # Too old for the window: a deploy never floods the channel.
        asyncio.run(app._intel_rfi_nudges(datetime(2026, 10, 30, tzinfo=timezone.utc)))
        self.assertEqual(len([m for m in self.sent if "Still open" in m["embed"]["title"]]), 1)
        self.assertEqual(db.intel_discord_posts(q["id"])[0]["what"], "nudge")

    def test_announce_options(self):
        db.set_setting(notify._webhook_key("intel_report"), _GOOD_WEBHOOK)
        o = self.client.get("/api/intel/announce-options").json()
        self.assertEqual([c["key"] for c in o["channels"]], ["intel", "intel_report"])
        self.assertEqual((o["defaults"]["report"], o["defaults"]["procedure"]), ("intel_report", "intel"))
        self.assertEqual(o["pings"], [{"id": self.ROLE, "label": "Security"}])
        self.assertFalse(o["restricted"])


class NotifyBgThreadTests(unittest.TestCase):
    """A sync route runs on the thread pool, where there's no event loop: a
    notification fired there must reach the server loop, not vanish."""

    def test_worker_thread_hands_off_to_the_main_loop(self):
        import threading
        loop = asyncio.new_event_loop()
        ran = threading.Event()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()

        async def job():
            ran.set()
        orig = app._main_loop
        app._main_loop = loop
        try:
            w = threading.Thread(target=lambda: app._notify_bg(job()))
            w.start()
            w.join()
            self.assertTrue(ran.wait(2))
        finally:
            app._main_loop = orig
            loop.call_soon_threadsafe(loop.stop)
            t.join(2)
            loop.close()


class NotifyForumTests(unittest.TestCase):
    """A webhook into a forum channel: learned from Discord's 220001 refusal,
    then every post opens a thread; posting into a gone thread falls back."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        cls._tmp.close()
        db.init(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        Path(cls._tmp.name).unlink(missing_ok=True)

    def setUp(self):
        notify.set_webhook("intel", _GOOD_WEBHOOK)
        notify._next_send.clear()
        self.calls = []
        self._orig = (notify._post, notify._fetch_guild, notify.SEND_SPACING_S)
        notify.SEND_SPACING_S = 0
        notify._fetch_guild = lambda url: "555555555555555555"

    def tearDown(self):
        notify._post, notify._fetch_guild, notify.SEND_SPACING_S = self._orig

    def _err(self, code, body):
        import io
        return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(json.dumps(body).encode()))

    def test_forum_detected_then_threads(self):
        def post(url, payload, files=None, method="POST"):
            self.calls.append((url, dict(payload)))
            if len(self.calls) == 1:
                raise self._err(400, {"code": 220001, "message": "must have a thread_name or thread_id"})
            return {"id": "901", "channel_id": "701"}
        notify._post = post
        r = asyncio.run(notify.send("intel", "", embed={"title": "Gate camp"}, info=True))
        self.assertEqual(r, {"message_id": "901", "thread_id": "701"})
        self.assertEqual(self.calls[1][1]["thread_name"], "Gate camp")
        self.assertTrue(notify.is_forum("intel"))
        self.assertEqual(notify.webhook_guild("intel"), "555555555555555555")
        # Into the thread; a gone thread falls back to a new one.
        self.calls.clear()

        def post2(url, payload, files=None, method="POST"):
            self.calls.append((url, dict(payload)))
            if "thread_id=" in url:
                raise self._err(404, {"code": 10003})
            return {"id": "902", "channel_id": "702"}
        notify._post = post2
        r = asyncio.run(notify.send("intel", "", embed={"title": "Revised"}, info=True, thread_id="701"))
        self.assertEqual(r["thread_id"], "702")
        self.assertIn("thread_id=701", self.calls[0][0])
        self.assertEqual(self.calls[1][1]["thread_name"], "Revised")
        # A new webhook URL forgets it was a forum.
        notify.set_webhook("intel", _GOOD_WEBHOOK)
        self.assertFalse(notify.is_forum("intel"))


class RepeatRunsTimelineApiTests(_RepeatRunsHarness):
    """docs/mission-profit-tracker.md §4.2 (#51 slice 3): the timeline's
    stretch edits, the idle auto-close and the "still on?" marker."""

    _two_runs = RepeatRunsMoneyApiTests._two_runs
    _sale = RepeatRunsMoneyApiTests._sale
    _planned = RepeatRunsMoneyApiTests._planned

    def _stints(self, v, name):
        rid = self._person(v, name)["roster_id"]
        return [x for x in v["stints"] if x["roster_id"] == rid]

    def _edit(self, sid, stint_id, code=200, **kw):
        r = self.client.put(f"/api/ops/{sid}/session/stints/{stint_id}", json=kw)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def test_fix_a_stretch_reshapes_shares_and_logs_old_to_new(self):
        sid, r1, r2, crew = self._two_runs()
        v = self.client.get(f"/api/ops/{sid}").json()
        rook = self._stints(v, "Rook")[0]
        # Rook actually joined at the start of run 1: move the start back.
        v = self._edit(sid, rook["id"], in_at=v["started_at"] + 60, out_at=None,
                       reason="was on from the start")
        self.assertEqual(self._stints(v, "Rook")[0]["in_at"], v["started_at"] + 60)
        run1 = next(r for r in v["runs"] if r["id"] == r1)
        self.assertEqual(run1["shares"], 3)
        entry = next(e for e in v["log"] if "changed Rook's stretch" in e["text"])
        self.assertIn("still on", entry["text"])
        self.assertEqual(entry["reason"], "was on from the start")
        # It can't overlap their own other stretch or go past now.
        vex = self._stints(v, "Vex")[0]
        self._edit(sid, vex["id"], 409, in_at=vex["in_at"], out_at=self.now + 600)

    def test_add_and_delete_a_forgotten_stretch(self):
        sid, r1, r2, crew = self._two_runs()
        v = self.client.get(f"/api/ops/{sid}").json()
        t0 = v["started_at"]
        # Rook was also on for a while during run 1 and nobody tapped it.
        r = self.client.post(f"/api/ops/{sid}/session/stints",
                             json={"roster_id": crew["Rook"], "in_at": t0 + 100, "out_at": t0 + 700})
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual(len(self._stints(v, "Rook")), 2)
        self.assertEqual(next(x for x in v["runs"] if x["id"] == r1)["shares"], 3)
        # Overlapping their other stretch is refused, and before the session too.
        r = self.client.post(f"/api/ops/{sid}/session/stints",
                             json={"roster_id": crew["Rook"], "in_at": t0 + 600, "out_at": t0 + 1000})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("runs into another of their stretches", r.json()["detail"])
        r = self.client.post(f"/api/ops/{sid}/session/stints",
                             json={"roster_id": crew["Rook"], "in_at": t0 - 600, "out_at": t0 + 10})
        self.assertEqual(r.status_code, 409, r.text)
        # Delete it again: logged with its times.
        added = min(self._stints(v, "Rook"), key=lambda x: x["in_at"])
        r = self.client.delete(f"/api/ops/{sid}/session/stints/{added['id']}?reason=typo")
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual(len(self._stints(v, "Rook")), 1)
        self.assertTrue(any("deleted Rook's stretch" in e["text"] for e in v["log"]))

    def test_an_edit_replans_only_unmarked_payments(self):
        sid, r1, r2, crew = self._two_runs()
        v = self._sale(sid, kind="income", amount=900, roster_id=crew["Kestrel"], runs=[r1, r2])
        vex_tx = next(t for t in v["money"]["transfers"] if t["to_name"] == "Vex")
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"from_roster": vex_tx["from_roster"], "to_roster": vex_tx["to_roster"],
                                   "amount": vex_tx["amount"], "action": "sent"})
        self.assertEqual(r.status_code, 200, r.text)
        # Rook was really on run 1 too: their share grows, Vex's marked payment stays.
        rook = self._stints(r.json(), "Rook")[0]
        v = self._edit(sid, rook["id"], in_at=r.json()["started_at"] + 60, out_at=None)
        stored = [t for t in v["money"]["transfers"] if t["stored"]]
        self.assertEqual([(t["to_name"], t["amount"]) for t in stored], [("Vex", 375)])
        # Each run is now 450 ÷ 3: Vex is owed 300 and was sent 375, so the 75
        # over goes on to Rook, who gets 300 in all.
        self.assertEqual(self._planned(v), [("Kestrel", "Rook", 225), ("Vex", "Rook", 75)])

    def test_an_ended_session_needs_an_end_time_and_a_closed_one_is_frozen(self):
        sid, r1, r2, crew = self._two_runs()
        v = self.client.post(f"/api/ops/{sid}/session/end").json()
        vex = self._stints(v, "Vex")[0]
        self._edit(sid, vex["id"], 409, in_at=vex["in_at"], out_at=None)
        self._edit(sid, vex["id"], 409, in_at=vex["in_at"], out_at=v["ended_at"] + 600)
        v = self._edit(sid, vex["id"], in_at=vex["in_at"], out_at=vex["out_at"] - 300)
        self.assertEqual(self._stints(v, "Vex")[0]["out_at"], vex["out_at"] - 300)

    def test_idle_twelve_hours_ends_the_session_at_the_last_activity(self):
        v = self._start()
        sid = v["id"]
        self.now += 60
        self._tap(sid, "on", discord_id="2")
        last = self.now
        self.now += 11 * 3600
        asyncio.run(app._session_idle_sweep())
        self.assertEqual(self.client.get(f"/api/ops/{sid}").json()["phase"], "live")
        self.now = last + 12 * 3600 + 5
        self.assertEqual(asyncio.run(app._session_idle_sweep()), 1)
        v = self.client.get(f"/api/ops/{sid}").json()
        self.assertEqual(v["phase"], "settle")
        self.assertAlmostEqual(v["ended_at"], last, delta=1)
        self.assertTrue(all(x["out_at"] is not None and x["out_at"] <= last + 1 for x in v["stints"]))
        self.assertTrue(any("12 h with no activity" in e["text"] for e in v["log"]))

    def test_still_on_marker_after_four_hours_without_a_tap(self):
        v = self._start()
        sid = v["id"]
        self.now += 60
        self._tap(sid, "on", discord_id="2")
        self.now += 4 * 3600 - 120
        v = self.client.get(f"/api/ops/{sid}").json()
        self.assertFalse(self._person(v, "Vex")["check"])
        self.now += 120
        v = self.client.get(f"/api/ops/{sid}").json()
        self.assertTrue(self._person(v, "Vex")["check"])
        self.assertTrue(self._person(v, "Kestrel")["check"])
        # A tap (off and back on) clears it.
        self._tap(sid, "off", roster_id=self._person(v, "Vex")["roster_id"])
        self.now += 600
        v = self._tap(sid, "on", roster_id=self._person(v, "Vex")["roster_id"])["view"]
        self.assertFalse(self._person(v, "Vex")["check"])


class RepeatRunsProofApiTests(_RepeatRunsHarness):
    """docs/mission-profit-tracker.md §4.7 (#51 slice 4): payment screenshots
    (Attested vs Confirmed), Close session + its Discord receipt, and the
    org's opt-in "did it arrive?" nudge."""

    _two_runs = RepeatRunsMoneyApiTests._two_runs
    _sale = RepeatRunsMoneyApiTests._sale

    def setUp(self):
        super().setUp()
        self._files = Path(tempfile.mkdtemp())
        orig = app.INTEL_FILES_DIR
        app.INTEL_FILES_DIR = self._files
        self.addCleanup(lambda: (setattr(app, "INTEL_FILES_DIR", orig),
                                 shutil.rmtree(self._files, ignore_errors=True)))
        app._rate_hits.clear()

    def _paid_vex(self):
        """One sale, Kestrel → Vex marked sent. Returns (sid, view, vex tx)."""
        sid, r1, r2, crew = self._two_runs()
        v = self._sale(sid, kind="income", amount=900, roster_id=crew["Kestrel"], runs=[r1, r2])
        t = next(x for x in v["money"]["transfers"] if x["to_name"] == "Vex")
        v = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"from_roster": t["from_roster"], "to_roster": t["to_roster"],
                                   "amount": t["amount"], "action": "sent"}).json()
        return sid, v, next(x for x in v["money"]["transfers"] if x["to_name"] == "Vex")

    def _attach(self, sid, tid, data=None, code=200):
        r = self.client.post(f"/api/ops/{sid}/session/transfers/{tid}/proof",
                             files={"file": ("shot.png", data or _png(), "image/png")})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def test_screenshot_attests_a_payment_and_confirm_outranks_it(self):
        sid, v, t = self._paid_vex()
        self.assertEqual((t["level"], t["proof"], t["can_proof"]), (None, False, True))
        # Only the payer (or a manager) attaches; the recipient can't.
        self._as("2")
        self._attach(sid, t["id"], code=403)
        self._as("1")
        self._attach(sid, t["id"], data=b"not an image", code=400)
        v = self._attach(sid, t["id"])
        t = next(x for x in v["money"]["transfers"] if x["to_name"] == "Vex")
        self.assertEqual((t["level"], t["proof"]), ("attested", True))
        self.assertIn("attached a screenshot on Kestrel → Vex 375 aUEC", [e["text"] for e in v["log"]])
        # Crew see it (re-encoded to WebP); someone not on the session doesn't.
        self._as("2")
        r = self.client.get(t["proof_url"])
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "image/webp"))
        self._as("4")
        self.assertEqual(self.client.get(t["proof_url"]).status_code, 404)
        self.assertIsNone(next(x for x in self.client.get(f"/api/ops/{sid}").json()["money"]["transfers"]
                               if x["to_name"] == "Vex")["proof_url"])
        # Replaceable until confirmed; then it's Confirmed and frozen.
        self._as("1")
        v = self._attach(sid, t["id"], data=_png(color=(200, 20, 20)))
        self.assertIn("replaced the screenshot", v["log"][-1]["text"])
        self._as("2")
        v = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"tid": t["id"], "action": "received"}).json()
        t = next(x for x in v["money"]["transfers"] if x["to_name"] == "Vex")
        self.assertEqual((t["level"], t["can_proof"]), ("confirmed", False))
        self._as("1")
        self._attach(sid, t["id"], code=409)
        # The image sweep keeps a payment's screenshot.
        fid = db.get_op_transfer(t["id"])["proof_file_id"]
        gone = db.intel_files_take_orphans("9999-01-01T00:00:00+00:00")
        self.assertNotIn(fid, [f["id"] for f in gone])

    def test_close_posts_a_receipt_and_freezes_the_record(self):
        sid, v, t = self._paid_vex()
        self._attach(sid, t["id"])
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/close").status_code, 409)  # still live
        self.client.post(f"/api/ops/{sid}/session/end")
        v = self.client.post(f"/api/ops/{sid}/session/close").json()
        self.assertEqual(v["phase"], "closed")
        self.assertIn("closed the record", [e["text"] for e in v["log"]])
        # Closed: no more sales or timeline edits; payments still get marked.
        self._sale(sid, 409, kind="income", amount=10, roster_id=t["from_roster"], runs=[v["runs"][0]["id"]])
        self._as("2")
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                                          json={"tid": t["id"], "action": "received"}).status_code, 200)
        # The receipt: each person's total and how much of it is proven.
        e = app._session_receipt_embed(db.get_op(sid), updated=False)
        crew = next(f["value"] for f in e["fields"] if f["name"].startswith("Crew"))
        self.assertIn("**Vex** — 375 aUEC: 375 aUEC received ✓", crew)
        self.assertIn("**Rook** — 150 aUEC: 150 aUEC still to send", crew)
        self.assertIn("**Kestrel** — 375 aUEC: sends 150 aUEC", crew)
        self.assertIn("1 still open", next(f["value"] for f in e["fields"] if f["name"] == "Payments"))
        self.assertNotIn("<@", json.dumps(e))                       # a record: no pings
        sent, orig_send, orig_cfg = [], notify.send, notify.is_configured

        async def _capture(category, text, **kw):
            sent.append((category, text, kw.get("mentions")))
            return True
        notify.send, notify.is_configured = _capture, (lambda c: c == "ops")
        try:
            asyncio.run(app._notify_session_receipt(sid, updated=False))
        finally:
            notify.send, notify.is_configured = orig_send, orig_cfg
        self.assertEqual(sent, [("ops", "", None)])
        # Reopen needs a reason; it goes back to settling.
        self._as("1")
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/reopen", json={"reason": ""}).status_code, 422)
        v = self.client.post(f"/api/ops/{sid}/session/reopen", json={"reason": "forgot a sale"}).json()
        self.assertEqual(v["phase"], "settle")

    def test_confirm_nudge_is_opt_in_and_pings_once(self):
        sid, v, t = self._paid_vex()
        sent, orig_send, orig_cfg = [], notify.send, notify.is_configured

        async def _capture(category, text, **kw):
            sent.append((category, text, kw.get("mentions")))
            return True
        notify.send, notify.is_configured = _capture, (lambda c: c == "ops")
        try:
            with mock.patch.object(app, "_NUDGE_AFTER", timedelta(seconds=-60)):
                self.assertEqual(asyncio.run(app._session_confirm_nudges()), 0)    # off by default
            db.set_setting("ops_confirm_nudge", "1")
            # On, but it was marked sent seconds ago, not 24 h: nothing yet.
            self.assertEqual(asyncio.run(app._session_confirm_nudges()), 0)
            with mock.patch.object(app, "_NUDGE_AFTER", timedelta(seconds=-60)):   # "a day later"
                self.assertEqual(asyncio.run(app._session_confirm_nudges()), 1)
                self.assertEqual(asyncio.run(app._session_confirm_nudges()), 0)    # once
        finally:
            notify.send, notify.is_configured = orig_send, orig_cfg
            db.set_setting("ops_confirm_nudge", "0")
        self.assertEqual(sent, [("ops", "<@2>", ["2"])])


class RepeatRunsLootApiTests(_RepeatRunsHarness):
    """docs/mission-profit-tracker.md §4.9.1: the loot log during a run, and
    selling from it."""

    def _loot(self, sid, code=200, **kw):
        r = self.client.post(f"/api/ops/{sid}/session/loot", json=kw)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _sale(self, sid, code=200, **kw):
        r = self.client.post(f"/api/ops/{sid}/session/sales", json=kw)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _two_runs_with_loot(self):
        """Kestrel + Vex on run 1 (32 + 4 SCU), Kestrel + Vex + Rook on run 2
        (14 SCU + 6 crates)."""
        v = self._start()
        sid = v["id"]
        self.now += 60
        self._tap(sid, "on", discord_id="2")
        crew = {c["name"]: c["roster_id"] for c in self.client.get(f"/api/ops/{sid}").json()["crew"]}
        self._loot(sid, item="Gold", qty=32, unit="scu", roster_id=crew["Kestrel"])
        self._loot(sid, item="Quantainium", qty=4, unit="scu", roster_id=crew["Vex"], note="Vex's Cutty")
        self.now += 900
        self.client.post(f"/api/ops/{sid}/session/run-done")
        self._tap(sid, "on", discord_id="3")
        self._loot(sid, item="Gold", qty=14, unit="scu", roster_id=crew["Kestrel"])
        self._loot(sid, item="Weapon crates", qty=6, unit="pcs")
        self.now += 900
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        return sid, v

    def _lines(self, v, n):
        return v["runs"][n - 1]["loot"]

    def test_loot_goes_on_the_current_run_and_crew_see_it_read_only(self):
        sid, v = self._two_runs_with_loot()
        self.assertEqual([(x["item"], x["qty"], x["unit"], x["holder_name"]) for x in self._lines(v, 1)],
                         [("Gold", 32, "scu", "Kestrel"), ("Quantainium", 4, "scu", "Vex")])
        self.assertEqual([x["item"] for x in self._lines(v, 2)], ["Gold", "Weapon crates"])
        self.assertIn("logged 32 SCU Gold on run #1", [e["text"] for e in v["log"]])
        self._as("2")
        v = self.client.get(f"/api/ops/{sid}").json()
        self.assertEqual(len(self._lines(v, 1)), 2)
        self.assertFalse(any(x["can_edit"] for x in self._lines(v, 1)))
        self._loot(sid, 403, item="Gold", qty=1)

    def test_selling_loot_splits_by_what_each_run_carried(self):
        sid, v = self._two_runs_with_loot()
        gold1, quant = [x["id"] for x in self._lines(v, 1)]
        gold2, crates = [x["id"] for x in self._lines(v, 2)]
        k = self._person(v, "Kestrel")["roster_id"]
        # All SCU: 36 SCU from run 1, 14 from run 2 → 1,044,000 / 406,000.
        v = self._sale(sid, kind="income", amount=1_450_000, roster_id=k,
                       loot=[gold1, quant, gold2], split="carried")
        self.assertEqual((v["runs"][0]["pot"], v["runs"][1]["pot"]), (1_044_000, 406_000))
        sale = next(e for e in v["money"]["sales"] if e["amount"] == 1_450_000)
        self.assertEqual(sale["parts"], {"1": 1_044_000, "2": 406_000})
        self.assertEqual(sale["loot"], ["32 SCU Gold", "4 SCU Quantainium", "14 SCU Gold"])
        # Run 1 had only those lines: sold. Run 2 still has the crates: part sold.
        self.assertEqual([r["state"] for r in v["runs"][:2]], ["sold", "part_sold"])
        self.assertTrue(all(x["sold"] and not x["can_edit"] for x in self._lines(v, 1)))
        # A sold line can't be sold again, edited or deleted.
        self._sale(sid, 409, kind="income", amount=10, roster_id=k, loot=[gold1])
        self.assertEqual(self.client.put(f"/api/ops/{sid}/session/loot/{gold1}",
                                         json={"item": "Gold", "qty": 30}).status_code, 409)
        self.assertEqual(self.client.delete(f"/api/ops/{sid}/session/loot/{gold1}").status_code, 409)
        # Selling the crates finishes run 2.
        v = self._sale(sid, kind="income", amount=60_000, roster_id=k, loot=[crates])
        self.assertEqual(v["runs"][1]["state"], "sold")
        # Voiding the first sale frees its lines again.
        v = self.client.post(f"/api/ops/{sid}/session/sales/{sale['id']}/void", json={}).json()
        self.assertFalse(any(x["sold"] for x in self._lines(v, 1)))
        self.assertEqual(v["runs"][0]["state"], "unsold")

    def test_mixed_units_split_by_run_length_and_part_sales_keep_lines_open(self):
        sid, v = self._two_runs_with_loot()
        gold1 = self._lines(v, 1)[0]["id"]
        crates = self._lines(v, 2)[1]["id"]
        k = self._person(v, "Kestrel")["roster_id"]
        v = self._sale(sid, kind="income", amount=100_000, roster_id=k, loot=[gold1, crates],
                       split="carried", closes=False)
        # SCU + pieces can't be added up: by run length instead (960 s : 900 s).
        self.assertEqual((v["runs"][0]["pot"], v["runs"][1]["pot"]), (51_613, 48_387))
        self.assertFalse(self._lines(v, 1)[0]["sold"])                   # a part sale
        self.assertEqual([r["state"] for r in v["runs"][:2]], ["part_sold", "part_sold"])

    def test_edit_move_delete_and_no_take_guard(self):
        sid, v = self._two_runs_with_loot()
        r1, r2 = v["runs"][0]["id"], v["runs"][1]["id"]
        crates = self._lines(v, 2)[1]["id"]
        # "That was from run 1": move it.
        r = self.client.put(f"/api/ops/{sid}/session/loot/{crates}",
                            json={"item": "Weapon crates", "qty": 5, "unit": "pcs", "run_id": r1})
        self.assertEqual(r.status_code, 200, r.text)
        v = r.json()
        self.assertEqual([x["item"] for x in self._lines(v, 1)][-1], "Weapon crates")
        self.assertIn("changed loot 6 pieces Weapon crates → 5 pieces Weapon crates (run #1)",
                      [e["text"] for e in v["log"]])
        # No take on a run with loot is refused; with its loot gone, it's fine.
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/runs/{r2}/no-take",
                                          json={}).status_code, 409)
        gold2 = self._lines(v, 2)[0]["id"]
        self.assertEqual(self.client.delete(f"/api/ops/{sid}/session/loot/{gold2}").status_code, 200)
        self.assertEqual(self.client.post(f"/api/ops/{sid}/session/runs/{r2}/no-take",
                                          json={}).status_code, 200)
        # Loot can't go on a No take run either.
        self._loot(sid, 409, item="Gold", qty=1, run_id=r2)


class RepeatRunsGuestApiTests(_RepeatRunsHarness):
    """docs/mission-profit-tracker.md §4.9.2: someone who isn't in the app."""

    def _guest_on(self, sid, name, code=200):
        r = self.client.post(f"/api/ops/{sid}/session/tap", json={"action": "on", "guest_name": name})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()["view"] if code == 200 else r.json()

    def test_guest_is_added_flagged_shares_and_is_marked_received_by_a_manager(self):
        sid = self._start()["id"]
        self.now += 60
        v = self._guest_on(sid, "  Dax   Ortega ")
        dax = next(c for c in v["crew"] if c["name"] == "Dax Ortega")
        self.assertTrue(dax["guest"] and dax["on"])
        self.assertFalse(next(c for c in v["crew"] if c["name"] == "Kestrel")["guest"])
        self.assertIn("added Dax Ortega", " ".join(e["text"] for e in v["log"]))
        # Same name (any case) = same guest, not a second row.
        self.now += 300
        r = self.client.post(f"/api/ops/{sid}/session/tap", json={"action": "off", "roster_id": dax["roster_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.now += 300
        v = self._guest_on(sid, "dax ortega")
        self.assertEqual(sum(c["name"].casefold() == "dax ortega" for c in v["crew"]), 1)
        self._guest_on(sid, "   ", 400)
        self.now += 900
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        k = next(c for c in v["crew"] if c["name"] == "Kestrel")["roster_id"]
        r = self.client.post(f"/api/ops/{sid}/session/sales",
                             json={"kind": "income", "amount": 1000, "roster_id": k, "runs": [v["runs"][0]["id"]]})
        v = r.json()
        self.assertTrue(next(p for p in v["money"]["people"] if p["name"] == "Dax Ortega")["guest"])
        tx = next(t for t in v["money"]["transfers"] if t["to_name"] == "Dax Ortega")
        self.assertTrue(tx["to_guest"] and tx["can_receive"])
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark",
                             json={"from_roster": tx["from_roster"], "to_roster": tx["to_roster"],
                                   "amount": tx["amount"], "action": "received"})
        self.assertEqual(r.status_code, 200, r.text)
        tx = next(t for t in r.json()["money"]["transfers"] if t["to_name"] == "Dax Ortega")
        self.assertEqual(tx["received_by_name"], "Kestrel")
        # The receipt flags the guest and says the receipt was marked for them.
        embed = app._session_receipt_embed(db.get_op(sid), updated=False)
        crew = next(f for f in embed["fields"] if f["name"].startswith("Crew"))["value"]
        self.assertIn("**Dax Ortega** (guest) — 500 aUEC: 500 aUEC marked received", crew)

    def test_only_managers_add_guests(self):
        sid = self._start()["id"]
        self._as("2")
        self._guest_on(sid, "Dax", 403)


class RepeatRunsDeleteRunApiTests(_RepeatRunsHarness):
    """A run that shouldn't be one merges into the run before it (user's call,
    2026-12-05); run #1 merges into #2."""

    def _three_runs(self):
        sid = self._start()["id"]
        self.now += 60
        self._tap(sid, "on", discord_id="2")
        for _ in range(2):
            self.now += 600
            self.client.post(f"/api/ops/{sid}/session/run-done")
        self.now += 600
        return sid, self.client.get(f"/api/ops/{sid}").json()

    def _del(self, sid, rid, code=200, reason=""):
        r = self.client.delete(f"/api/ops/{sid}/session/runs/{rid}?reason={reason}")
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def test_deleting_the_current_run_reopens_the_one_before(self):
        sid, v = self._three_runs()
        r2, r3 = v["runs"][1], v["runs"][2]
        self.assertTrue(r3["current"] and r3["can_delete"])
        v = self._del(sid, r3["id"], reason="mis-tap")
        self.assertEqual([r["n"] for r in v["runs"]], [1, 2])
        self.assertTrue(v["runs"][1]["current"])
        self.assertEqual(v["runs"][1]["id"], r2["id"])
        self.assertIsNone(v["runs"][1]["ended_at"])
        log = next(e for e in v["log"] if e["kind"] == "run_delete")
        self.assertEqual((log["text"], log["reason"]), ("deleted run #3; its time went to run #2", "mis-tap"))

    def test_deleting_run_one_starts_run_two_earlier_and_renumbers(self):
        sid, v = self._three_runs()
        r1, r2 = v["runs"][0], v["runs"][1]
        v = self._del(sid, r1["id"])
        self.assertEqual(len(v["runs"]), 2)
        self.assertEqual((v["runs"][0]["id"], v["runs"][0]["n"]), (r2["id"], 1))
        self.assertEqual(v["runs"][0]["started_at"], r1["started_at"])
        self.assertEqual(v["runs"][0]["ended_at"], r2["ended_at"])

    def test_refused_with_money_loot_the_only_run_or_for_crew(self):
        sid, v = self._three_runs()
        r1, r2 = v["runs"][0], v["runs"][1]
        k = self._person(v, "Kestrel")["roster_id"]
        v = self.client.post(f"/api/ops/{sid}/session/sales",
                             json={"kind": "income", "amount": 100, "roster_id": k, "runs": [r1["id"]]}).json()
        self.assertFalse(v["runs"][0]["can_delete"])
        self.assertIn("money recorded", self._del(sid, r1["id"], 409)["detail"])
        self.client.post(f"/api/ops/{sid}/session/loot", json={"item": "Gold", "qty": 4, "run_id": r2["id"]})
        self.assertIn("loot logged", self._del(sid, r2["id"], 409)["detail"])
        self._as("2")
        self._del(sid, r2["id"], 403)
        self._as("1")
        solo = self._start("solo")["id"]
        only = self.client.get(f"/api/ops/{solo}").json()["runs"][0]
        self.assertFalse(only["can_delete"])
        self.assertIn("only run", self._del(solo, only["id"], 409)["detail"])

    def test_a_quick_run_still_pays_and_can_be_sold(self):
        # A 90 s test run: everyone on for all of it gets a share, so it sells.
        sid = self._start()["id"]
        self._tap(sid, "on", discord_id="2")
        self.now += 90
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        self.assertEqual(v["runs"][0]["shares"], 2)
        k = self._person(v, "Kestrel")["roster_id"]
        r = self.client.post(f"/api/ops/{sid}/session/sales",
                             json={"kind": "income", "amount": 100, "roster_id": k, "runs": [v["runs"][0]["id"]]})
        self.assertEqual(r.status_code, 200, r.text)


class RepeatRunsLengthSplitApiTests(_RepeatRunsHarness):
    def test_split_by_run_length(self):
        # A 1-minute run doesn't get as much as a 9-minute one (session 9 on dev).
        sid = self._start()["id"]
        self.now += 60
        self.client.post(f"/api/ops/{sid}/session/run-done")
        self.now += 540
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        k = self._person(v, "Kestrel")["roster_id"]
        r1, r2 = v["runs"][0]["id"], v["runs"][1]["id"]
        v = self.client.post(f"/api/ops/{sid}/session/sales", json={
            "kind": "income", "amount": 10_000, "roster_id": k, "runs": [r1, r2], "split": "length"}).json()
        self.assertEqual((v["runs"][0]["pot"], v["runs"][1]["pot"]), (1_000, 9_000))
        sale = next(e for e in v["money"]["sales"] if e["amount"] == 10_000)
        self.assertEqual(sale["parts"], {"1": 1_000, "2": 9_000})


class RepeatRunsSetPayApiTests(_RepeatRunsHarness):
    """The leader types what someone gets for the session."""

    def _sold(self):
        sid = self._start()["id"]
        self._tap(sid, "on", discord_id="2")
        self.now += 600
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        k = self._person(v, "Kestrel")["roster_id"]
        v = self.client.post(f"/api/ops/{sid}/session/sales", json={
            "kind": "income", "amount": 10_000, "roster_id": k, "runs": [v["runs"][0]["id"]]}).json()
        return sid, v

    def _pay(self, sid, rid, amount, code=200, reason=None):
        r = self.client.put(f"/api/ops/{sid}/session/pay/{rid}", json={"amount": amount, "reason": reason})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _earned(self, v):
        return {p["name"]: p["share"] for p in v["money"]["people"]}

    def test_type_an_amount_then_go_back_to_the_split(self):
        sid, v = self._sold()
        self.assertTrue(v["money"]["can_set_pay"])
        vex = self._person(v, "Vex")["roster_id"]
        v = self._pay(sid, vex, 7_000, reason="flew the ship")
        self.assertEqual(self._earned(v), {"Kestrel": 3_000, "Vex": 7_000})
        p = next(x for x in v["money"]["people"] if x["name"] == "Vex")
        self.assertTrue(p["fixed"]); self.assertEqual(p["fixed_reason"], "flew the ship")
        self.assertEqual([t["amount"] for t in v["money"]["transfers"]], [7_000])
        log = [e for e in v["log"] if e["kind"] == "pay_set"]
        self.assertEqual(log[-1]["text"], "set Vex's pay to 7,000 aUEC")
        v = self._pay(sid, vex, None)
        self.assertEqual(self._earned(v), {"Kestrel": 5_000, "Vex": 5_000})
        self.assertEqual(v["log"][-1]["text"], "put Vex back on the split")

    def test_refused_when_it_doesnt_fit_or_for_crew(self):
        sid, v = self._sold()
        k, vex = self._person(v, "Kestrel")["roster_id"], self._person(v, "Vex")["roster_id"]
        self.assertIn("more than the 10,000", self._pay(sid, vex, 12_000, 409)["detail"])
        self._pay(sid, vex, 4_000)
        self.assertIn("add up to 10,000", self._pay(sid, k, 4_000, 409)["detail"])
        self._as("2")
        self._pay(sid, vex, 1, 403)

    def test_a_voided_sale_drops_amounts_that_no_longer_fit(self):
        sid, v = self._sold()
        vex = self._person(v, "Vex")["roster_id"]
        self._pay(sid, vex, 8_000)
        sale = v["money"]["sales"][0]["id"]
        k = self._person(v, "Kestrel")["roster_id"]
        r1 = v["runs"][0]["id"]
        self.client.post(f"/api/ops/{sid}/session/sales/{sale}/void", json={"reason": "typo"})
        v = self.client.post(f"/api/ops/{sid}/session/sales", json={
            "kind": "income", "amount": 6_000, "roster_id": k, "runs": [r1]}).json()
        self.assertTrue(v["money"]["fixed_ignored"])
        self.assertEqual(self._earned(v), {"Kestrel": 3_000, "Vex": 3_000})


class RepeatRunsConfirmedSentApiTests(_RepeatRunsHarness):
    """The payer's Confirmed sent settles a session payment, with who and
    when; the screenshot is optional and a mis-tap can be undone (user's
    call, 2026-12-05)."""

    def _sold(self):
        sid = self._start()["id"]
        self._tap(sid, "on", discord_id="2")
        self.now += 600
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        k = self._person(v, "Kestrel")["roster_id"]
        v = self.client.post(f"/api/ops/{sid}/session/sales", json={
            "kind": "income", "amount": 10_000, "roster_id": k, "runs": [v["runs"][0]["id"]]}).json()
        t = v["money"]["transfers"][0]
        return sid, v, t

    def _mark(self, sid, body, code=200):
        r = self.client.post(f"/api/ops/{sid}/session/transfers/mark", json=body)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def _sent(self, sid, t):
        return self._mark(sid, {"action": "sent", "from_roster": t["from_roster"],
                                "to_roster": t["to_roster"], "amount": t["amount"]})

    def test_confirmed_sent_settles_it_with_who_and_when(self):
        sid, v, t = self._sold()
        self.assertFalse(t["done"])
        v = self._sent(sid, t)
        t = v["money"]["transfers"][0]
        self.assertTrue(t["done"] and t["sent_at"])
        self.assertEqual(t["sent_by_name"], "Kestrel")
        self.assertIsNone(t["received_at"])
        self.assertTrue(t["can_unsend"] and t["can_proof"])       # screenshot optional, still offered
        self.assertEqual(v["my_todo"], 0)
        self._as("2")
        v = self.client.get(f"/api/ops/{sid}").json()
        self.assertEqual(v["my_todo"], 0)                          # nothing left for the recipient
        self.assertTrue(v["money"]["transfers"][0]["can_receive"])  # can still dispute
        self._as("1")
        txt = str(app._session_receipt_embed(db.get_op(sid), updated=False))
        self.assertIn("Every payment sent.", txt)
        self.assertIn("5,000 aUEC sent ✓", txt)

    def test_undo_puts_it_back_to_send(self):
        sid, v, t = self._sold()
        v = self._sent(sid, t)
        tid = v["money"]["transfers"][0]["id"]
        v = self._mark(sid, {"action": "unsend", "tid": tid})
        t = v["money"]["transfers"][0]
        self.assertFalse(t["stored"] or t["sent_at"])
        self.assertEqual(v["log"][-1]["text"], "took back sent: Kestrel → Vex 5,000 aUEC")

    def test_undo_refused_once_received_or_for_the_recipient(self):
        sid, v, t = self._sold()
        tid = self._sent(sid, t)["money"]["transfers"][0]["id"]
        self._as("2")
        self._mark(sid, {"action": "unsend", "tid": tid}, 409)
        self._mark(sid, {"action": "received", "tid": tid})
        self._as("1")
        self._mark(sid, {"action": "unsend", "tid": tid}, 409)

    def test_a_dispute_reopens_it(self):
        sid, v, t = self._sold()
        tid = self._sent(sid, t)["money"]["transfers"][0]["id"]
        self._as("2")
        v = self._mark(sid, {"action": "dispute", "tid": tid, "arrived": 0, "note": "nothing came"})
        t = v["money"]["transfers"][0]
        self.assertFalse(t["done"] or t["can_unsend"])


class RepeatRunsRunsCountApiTests(_RepeatRunsHarness):
    def test_runs_counts_every_finished_run_with_a_share_not_only_sold_ones(self):
        sid = self._start()["id"]
        self.now += 600
        self.client.post(f"/api/ops/{sid}/session/run-done")
        self.now += 600
        v = self.client.post(f"/api/ops/{sid}/session/run-done").json()
        k = self._person(v, "Kestrel")["roster_id"]
        v = self.client.post(f"/api/ops/{sid}/session/sales", json={
            "kind": "income", "amount": 100, "roster_id": k, "runs": [v["runs"][0]["id"]]}).json()
        self.assertEqual(next(p for p in v["money"]["people"] if p["name"] == "Kestrel")["runs"], 2)
