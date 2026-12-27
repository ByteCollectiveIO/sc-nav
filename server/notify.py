"""server/notify.py — Discord webhook dispatcher.

Everything the app has shipped so far is pull-only; this is the one piece that
lets the app *push* back to the org. We have no bot (OAuth scopes are
identify/guilds only — see server/auth.py), so delivery is a single
admin-configured incoming-webhook URL stored in `meta`. Full design in
docs/discord-notifications.md.

Design rules (do not regress):
- ``send()`` NEVER raises into the caller. A broken/slow webhook must not fail
  the user action that triggered the notification — we log and swallow.
- The blocking HTTP POST runs in a worker thread so a dead webhook can't stall
  the event loop or the request that fired it.
- Light in-memory dedup so a double-submit / retry doesn't double-post.
- ``allowed_mentions`` is locked down: never @everyone/@here, and only the
  explicit user ids + role ids the caller passes. This keeps app-generated
  content (and any ``<@&id>`` a member types) from mass-pinging. Role ids only
  ever come from admin settings: the event role aliases, on an event whose
  organizer turned role pings on (docs/event-role-pings.md), and the call for
  help role (docs/call-for-help.md).
- The webhook URL is a credential: validate it on write (anti-SSRF — only real
  Discord webhook hosts), store it, and mask it on read.
- Image attachments are decoration: a post Discord refuses BECAUSE of its files
  is re-sent without them (docs/discord-notification-customization.md §3.5).
  An announcement must never be lost to its artwork.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import db

# --- settings keys (meta table) ----------------------------------------------
# Each category has its OWN webhook URL, so an org can route on-topic messages to
# on-topic channels (e.g. events -> #events, marketplace -> #market). Putting the
# same URL in several categories is fine — they'll all post to that one channel.
# A category is "on" exactly when it has a valid webhook, so there's no separate
# enable toggle: clearing the URL turns that category off.
CATEGORIES = ("events", "marketplace", "goals", "records", "lfg", "pirates",
              "help",   # calls for help (#52)
              "survey", "ops",
              # Ops repeat-runs sessions (#51): receipts, reopens, confirm
              # nudges. Unset = the `ops` channel (then `events`), so an org
              # opts into a separate channel by setting it.
              "ops_session",
              # Intelligence (#50 slice 6): one default channel + per-kind
              # overrides; a kind with no override posts to `intel`.
              # `intel_restricted` is never a fallback: unset = RESTRICTED
              # entries post nothing at all.
              "intel", "intel_report", "intel_sop", "intel_rfi", "intel_debrief", "intel_restricted")
_FORUM_PREFIX = "discord_forum_"              # + category: "1" once Discord said it's a forum
_WEBHOOK_PREFIX = "discord_webhook_"          # + category, e.g. discord_webhook_events
_LEGACY_WEBHOOK_KEY = "discord_webhook_url"   # v0.13.0's single shared webhook
REMINDER_LEAD_KEY = "discord_reminder_lead_min"


def _webhook_key(category: str) -> str:
    return f"{_WEBHOOK_PREFIX}{category}"


# --- webhook URL validation / masking ----------------------------------------
# Only genuine Discord webhook endpoints. This is the anti-SSRF / open-relay
# guard: without it an admin (or anyone who compromises the settings form) could
# point the server at an arbitrary internal host. https only, known hosts only,
# path must be /api/webhooks/<id>/<token>.
_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$"
)


def is_valid_webhook_url(url: str) -> bool:
    return bool(_WEBHOOK_RE.match((url or "").strip()))


def mask(url: str) -> str:
    """A safe-to-display tail of the webhook token, e.g. '…AbCd'. Never returns
    enough to reconstruct the URL."""
    url = (url or "").strip()
    if not url:
        return ""
    tail = url.rsplit("/", 1)[-1]
    return "…" + tail[-4:] if len(tail) >= 4 else "…"


def webhook_url(category: str) -> str:
    """The configured webhook URL for a category, or '' if none/unknown."""
    if category not in CATEGORIES:
        return ""
    return (db.get_setting(_webhook_key(category), "") or "").strip()


def is_configured(category: str) -> bool:
    """Whether a category will fire — i.e. it has a valid webhook set."""
    return is_valid_webhook_url(webhook_url(category))


def any_configured() -> bool:
    return any(is_configured(c) for c in CATEGORIES)


def webhook_status() -> dict[str, dict]:
    """Per-category webhook state for the settings API: whether one is set, a
    masked tail to confirm which, and the last delivery outcome (a revoked
    webhook 404s forever and would otherwise look healthy). NEVER exposes the
    raw URL (it's a credential)."""
    out: dict[str, dict] = {}
    for c in CATEGORIES:
        h = _health.get(c) or {}
        out[c] = {"set": is_configured(c), "tail": mask(webhook_url(c)),
                  "last_ok": h.get("ok_at") or None,
                  "last_error": h.get("err") or "",
                  "last_error_at": h.get("err_at") or None,
                  "fails": int(h.get("fails") or 0),
                  "last_image_error": h.get("img_err") or "",
                  "last_image_error_at": h.get("img_err_at") or None}
    return out


def migrate_legacy_webhook() -> None:
    """v0.13.0 stored ONE `discord_webhook_url` shared by every category. Now each
    category has its own. On upgrade, seed every still-unset category from the
    legacy value (so notifications don't silently stop after the update) and then
    consume the legacy key. Idempotent: a no-op once the legacy key is gone."""
    legacy = (db.get_setting(_LEGACY_WEBHOOK_KEY, "") or "").strip()
    if not legacy:
        return
    if is_valid_webhook_url(legacy):
        for c in CATEGORIES:
            if not webhook_url(c):
                db.set_setting(_webhook_key(c), legacy)
    db.set_setting(_LEGACY_WEBHOOK_KEY, "")   # consumed — don't migrate twice


def set_webhook(category: str, url: str) -> None:
    """Store (or clear, with '') a category's webhook URL. Caller validates."""
    if category in CATEGORIES:
        db.set_setting(_webhook_key(category), (url or "").strip())
        db.set_setting(_FORUM_PREFIX + category, "")   # a new hook may be a plain channel
        db.set_setting(_GUILD_PREFIX + category, "")
        _health.pop(category, None)   # new hook = clean delivery slate


# --- forum channels ------------------------------------------------------------
# A webhook into a Discord FORUM channel must name a thread (`thread_name`) or
# post into one (`?thread_id=`); a plain post is refused with error 220001.
# Nothing in the webhook URL says which kind of channel it is, so the first
# refusal teaches us: the category is remembered as a forum and every later
# post opens a thread. Changing the URL forgets it (set_webhook).
_FORUM_CODE = 220001
_GUILD_PREFIX = "discord_guild_"              # + category: the webhook's server id (thread links)


def webhook_guild(category: str) -> str | None:
    """The Discord server id behind a category's webhook, learned after its
    first threaded post (a link to a thread needs it). None until then."""
    g = (db.get_setting(_GUILD_PREFIX + category, "") or "").strip()
    return g if g.isdigit() else None


def _fetch_guild(url: str) -> str | None:
    """GET the webhook object (a webhook may read itself) for its guild_id."""
    req = urllib.request.Request(url, headers={"User-Agent": "sc-nav/1.0"}, method="GET")
    with urllib.request.urlopen(req, timeout=10) as resp:
        g = str(json.loads(resp.read() or b"{}").get("guild_id") or "")
    return g if g.isdigit() else None


def is_forum(category: str) -> bool:
    return (db.get_setting(_FORUM_PREFIX + category, "") or "") == "1"


def _forum_refusal(exc: urllib.error.HTTPError) -> bool:
    """Is this Discord's "a forum post needs a thread" refusal? The error body
    can be read once, so the answer is cached on the exception."""
    if exc.code != 400:
        return False
    if not hasattr(exc, "_scnav_forum"):
        try:
            info = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            info = {}
        exc._scnav_forum = (info.get("code") == _FORUM_CODE
                            or "thread_name" in str(info.get("message", "")))
    return exc._scnav_forum


def _thread_name(payload: dict) -> str:
    """A forum thread's name: the embed title, else the text, else ours."""
    e = (payload.get("embeds") or [{}])[0]
    name = (e.get("title") or payload.get("content") or "Org Navigator").strip()
    return (name.splitlines()[0] if name else "Org Navigator")[:100]


def reminder_lead_min() -> int:
    try:
        return max(1, int(db.get_setting(REMINDER_LEAD_KEY, "30") or "30"))
    except (TypeError, ValueError):
        return 30


# --- delivery health ----------------------------------------------------------
# Webhooks die silently: a revoked/deleted webhook 404s on every send, forever,
# and the only trace used to be a stdout line. Track the last outcome per
# category so the settings UI can say "last delivery failed" instead of showing
# a green light on a dead hook. In-memory by design (single-process app): a
# restart clears it, and the next real send repopulates it.
_health: dict[str, dict] = {}


def _note_result(category: str, ok: bool, error: str = "") -> None:
    h = _health.setdefault(category, {"ok_at": 0.0, "err": "", "err_at": 0.0,
                                      "fails": 0})
    if ok:
        h.update(ok_at=time.time(), err="", fails=0)
    else:
        h.update(err=error[:200], err_at=time.time(), fails=int(h["fails"]) + 1)


def _note_image_dropped(category: str, error: str) -> None:
    """The message landed but its attached image didn't (degrade path). Kept apart
    from `err` on purpose: the webhook is healthy, so the row must not go red —
    it just has to say why the art went missing."""
    h = _health.setdefault(category, {"ok_at": 0.0, "err": "", "err_at": 0.0,
                                      "fails": 0})
    h.update(img_err=error[:200], img_err_at=time.time())


# --- dedup --------------------------------------------------------------------
# A double-submit, a client retry, or two broadcaster ticks racing can all try to
# post the same thing. Remember recent dedup keys briefly and drop repeats.
_DEDUP_TTL_S = 120.0
_recent: dict[str, float] = {}


def _dedup_seen(key: str) -> bool:
    now = time.monotonic()
    # opportunistic prune so the dict can't grow without bound
    if len(_recent) > 256:
        for k, exp in list(_recent.items()):
            if exp <= now:
                _recent.pop(k, None)
    exp = _recent.get(key)
    if exp and exp > now:
        return True
    _recent[key] = now + _DEDUP_TTL_S
    return False


# --- dispatch -----------------------------------------------------------------
# Discord allows ~30 messages/min per webhook. Sends used to fire as independent
# threads, so a burst (bidding war, event rush) could blow past the limit and
# shed messages after one capped retry. Pacing: each category reserves the next
# send slot SYNCHRONOUSLY (single-threaded event loop → atomic between awaits,
# no lock needed) and sleeps until its slot. 2.0s spacing = ≤30/min exactly.
SEND_SPACING_S = 2.0
_next_send: dict[str, float] = {}


async def _pace(category: str) -> None:
    now = time.monotonic()
    slot = max(now, _next_send.get(category, 0.0))
    _next_send[category] = slot + SEND_SPACING_S   # reserve BEFORE awaiting
    if slot > now:
        await asyncio.sleep(slot - now)


def _multipart(payload: dict, files: list[tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """Encode a webhook message + attachments as multipart/form-data: the JSON
    rides `payload_json`, each file is `files[n]`, and `attachments` maps the ids
    to filenames so an embed can point at `attachment://<filename>`. Filenames
    are ours (fixed ASCII), never user input, so no header escaping is needed."""
    boundary = "scnav" + secrets.token_hex(16)
    body = dict(payload)
    body["attachments"] = [{"id": i, "filename": f[0]} for i, f in enumerate(files)]
    out = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
           f"Content-Type: application/json\r\n\r\n".encode()
           + json.dumps(body).encode("utf-8") + b"\r\n"]
    for i, (name, data, mime) in enumerate(files):
        out.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[{i}]\"; "
                   f"filename=\"{name}\"\r\nContent-Type: {mime}\r\n\r\n".encode()
                   + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def _strip_attachments(payload: dict) -> dict:
    """The same message minus every `attachment://` image reference — what the
    degrade path re-sends. An external-URL image stays (Discord fetches it)."""
    out = dict(payload)
    out.pop("attachments", None)
    embeds = []
    for e in payload.get("embeds", []):
        e = dict(e)
        for slot in ("thumbnail", "image"):
            if str((e.get(slot) or {}).get("url", "")).startswith("attachment://"):
                e.pop(slot)
        embeds.append(e)
    if embeds:
        out["embeds"] = embeds
    return out


def _webhook_endpoint(url: str, path: str = "", query: str = "") -> str:
    """The webhook URL with `path` appended (e.g. "/messages/123") and `query`
    merged in, keeping any query it already has (a `?thread_id=` webhook)."""
    u = urllib.parse.urlsplit(url)
    q = "&".join(x for x in (u.query, query) if x)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path.rstrip("/") + path, q, ""))


def _post(url: str, payload: dict,
          files: list[tuple[str, bytes, str]] | None = None,
          method: str = "POST") -> dict | None:
    """Blocking request for one Discord webhook message (POST, or PATCH to edit
    one). Runs in a worker thread. Honors a 429's full retry_after (capped at
    30s — beyond that the message is better dropped than a thread parked); any
    other failure is logged by the caller. With `files`, the message goes as
    multipart (§3.5). Returns Discord's JSON reply when it sends one (it does
    for `?wait=true` posts and for edits), else None."""
    if files:
        body, ctype = _multipart(payload, files)
    else:
        body, ctype = json.dumps(payload).encode("utf-8"), "application/json"
    for attempt in range(2):
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": ctype, "User-Agent": "sc-nav/1.0"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                try:
                    return json.loads(raw) if raw else None
                except ValueError:
                    return None
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 0:
                try:
                    info = json.loads(exc.read().decode("utf-8") or "{}")
                    delay = min(float(info.get("retry_after", 1.0)), 30.0)
                except Exception:
                    delay = 1.0
                time.sleep(delay)
                continue
            raise


MENTIONS_PER_MESSAGE = 50    # Discord's allowed_mentions.users hard cap
ROLE_MENTIONS_MAX = 100      # Discord's allowed_mentions.roles hard cap
_CONTENT_CAP = 1900          # Discord hard-caps content at 2000 chars


def _message_id(resp) -> str | None:
    mid = resp.get("id") if isinstance(resp, dict) else None
    return str(mid) if mid and str(mid).isdigit() else None


def _cap_embed(embed: dict) -> dict:
    """Defensive caps (Discord: title 256, description 4096, field value 1024)
    so an oversized user string degrades to truncation, not a 400 that
    silently drops the whole message."""
    e = dict(embed)
    if e.get("title"):
        e["title"] = str(e["title"])[:256]
    if e.get("description"):
        e["description"] = str(e["description"])[:4096]
    for f in e.get("fields", []):
        f["name"] = str(f.get("name", ""))[:256]
        f["value"] = str(f.get("value", ""))[:1024]
    return e


def _role_ids(roles: list[str] | None) -> list[str]:
    seen: set[str] = set()
    ids = [str(r) for r in (roles or []) if str(r).isdigit()]
    return [i for i in ids if not (i in seen or seen.add(i))][:ROLE_MENTIONS_MAX]


def role_pings(roles: list[str] | None) -> str:
    """``<@&id>`` text for each role id — pair it with ``send(roles=…)``, or
    Discord renders the mention without pinging anyone."""
    return " ".join(f"<@&{i}>" for i in _role_ids(roles))


async def send(category: str, text: str, *, mentions: list[str] | None = None,
               roles: list[str] | None = None,
               dedup_key: str | None = None, embed: dict | None = None,
               files: list[tuple[str, bytes, str]] | None = None,
               wait: bool = False, thread_id: str | None = None,
               thread_name: str | None = None, info: bool = False) -> bool | str | dict:
    """Post ``text`` to ``category``'s Discord webhook. Returns True on a
    best-effort success, False if that category has no webhook / deduped /
    failed. NEVER raises — a notification problem must not break the caller's
    action.

    ``mentions`` is a list of Discord user-id strings; prefix the relevant id in
    the text with ``<@id>`` to actually ping them. We scope allowed_mentions to
    exactly those ids and never allow @everyone/@here/role pings. Callers with
    more than MENTIONS_PER_MESSAGE ids to ping must use ``send_paged``.

    ``roles`` is a list of Discord ROLE ids allowed to ping (write them into
    the text with ``role_pings``). Only admin-set role ids may feed this.

    ``embed`` is an optional Discord embed object (title/description/url/color/
    fields) sent alongside the text — webhook-native, no bot needed. Mentions
    inside embeds don't ping, so pings always ride in ``text``.

    ``files`` = [(filename, bytes, mime)] uploaded with the message; the embed
    refers to them as ``attachment://<filename>``. If Discord refuses the post
    because of them (400/413), it is re-sent once without them.

    ``wait=True`` asks Discord to reply with the created message, and on
    success returns its id (a non-empty str, still truthy) so the caller can
    EDIT it later (edit_message). Falls back to True when no id came back.

    Forum channels (see is_forum): the post opens a thread named
    ``thread_name`` (default: the embed title). ``thread_id`` posts INTO an
    existing thread; if Discord refuses that (deleted / locked) the message
    goes out as a fresh post instead. ``info=True`` returns
    ``{"message_id", "thread_id"}`` (thread_id only when the post is in a
    thread) instead of True/id, still False on failure.
    """
    url = webhook_url(category)
    if not is_valid_webhook_url(url):
        return False
    if dedup_key and _dedup_seen(dedup_key):
        return False

    users = [str(m) for m in (mentions or []) if str(m).isdigit()][:MENTIONS_PER_MESSAGE]
    payload = {
        "allowed_mentions": {"parse": [], "users": users},
    }
    role_ids = _role_ids(roles)
    if role_ids:
        payload["allowed_mentions"]["roles"] = role_ids
    text = (text or "").strip()
    if text:
        payload["content"] = text[:_CONTENT_CAP]
    if embed:
        payload["embeds"] = [_cap_embed(embed)]
    if "content" not in payload and "embeds" not in payload:
        return False   # Discord rejects an empty message; nothing to say
    wait = wait or info
    if is_forum(category) and not thread_id:
        payload["thread_name"] = (thread_name or _thread_name(payload))[:100]

    async def deliver(body: dict, tid: str | None):
        q = "&".join(x for x in ("wait=true" if wait else "", f"thread_id={tid}" if tid else "") if x)
        target = _webhook_endpoint(url, query=q) if q else url
        if not files:
            return await asyncio.to_thread(_post, target, body)
        try:
            resp = await asyncio.to_thread(_post, target, body, files)
            _health.get(category, {}).pop("img_err", None)   # art got through again
            return resp
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 413) or _forum_refusal(exc):
                raise
            # Degrade, don't drop: the art was the problem, the message isn't.
            resp = await asyncio.to_thread(_post, target, _strip_attachments(body))
            _note_image_dropped(category, f"Discord refused the image (HTTP {exc.code}); "
                                          "the message was sent without it")
            return resp

    tid = str(thread_id) if thread_id and str(thread_id).isdigit() else None
    try:
        await _pace(category)
        try:
            resp = await deliver(payload, tid)
        except urllib.error.HTTPError as exc:
            if tid and exc.code in (400, 403, 404):
                # The thread is gone or locked: start a fresh post instead.
                tid = None
                if is_forum(category):
                    payload["thread_name"] = (thread_name or _thread_name(payload))[:100]
                resp = await deliver(payload, None)
            elif not tid and "thread_name" not in payload and _forum_refusal(exc):
                db.set_setting(_FORUM_PREFIX + category, "1")
                payload["thread_name"] = (thread_name or _thread_name(payload))[:100]
                resp = await deliver(payload, None)
            else:
                raise
        _note_result(category, True)
        if info:
            ch = resp.get("channel_id") if isinstance(resp, dict) else None
            in_thread = bool(tid or "thread_name" in payload)
            if in_thread and not webhook_guild(category):
                try:
                    g = await asyncio.to_thread(_fetch_guild, url)
                    if g:
                        db.set_setting(_GUILD_PREFIX + category, g)
                except Exception:
                    pass   # only the "discuss in Discord" link needs it
            return {"message_id": _message_id(resp),
                    "thread_id": str(ch) if in_thread and ch and str(ch).isdigit() else None}
        return (_message_id(resp) or True) if wait else True
    except Exception as exc:   # log and swallow — see module docstring
        _note_result(category, False, str(exc))
        print(f"[sc-nav] discord notify failed: {exc}")
        return False


async def edit_message(category: str, message_id: str, *, embed: dict,
                       files: list[tuple[str, bytes, str]] | None = None,
                       thread_id: str | None = None) -> str:
    """Replace the embed of a message this category's webhook posted (a webhook
    may edit its own messages; no bot needed). Returns "ok", "gone" (Discord
    404: the message or webhook no longer exists, so the caller should stop
    editing it) or "error". NEVER raises. With `files`, the message's
    attachments are replaced by these (multipart), so `attachment://` images
    in the new embed resolve. A refused attachment degrades to a text-only
    edit, as with send(). A message in a forum post needs its `thread_id`, or
    Discord answers 404 as if it were gone."""
    url = webhook_url(category)
    if not is_valid_webhook_url(url) or not str(message_id or "").isdigit():
        return "error"
    target = _webhook_endpoint(url, path=f"/messages/{message_id}",
                               query=f"thread_id={thread_id}" if str(thread_id or "").isdigit() else "")
    payload = {"embeds": [_cap_embed(embed)], "allowed_mentions": {"parse": []}}
    try:
        await _pace(category)
        try:
            await asyncio.to_thread(_post, target, payload, files or None, "PATCH")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return "gone"
            if not files or exc.code not in (400, 413):
                raise
            await asyncio.to_thread(_post, target, _strip_attachments(payload), None, "PATCH")
        return "ok"
    except Exception as exc:   # an edit is a nicety; never break the caller
        print(f"[sc-nav] discord edit failed: {exc}")
        return "error"


async def send_paged(category: str, body: str, *,
                     mentions: list[str] | None = None,
                     roles: list[str] | None = None,
                     dedup_key: str | None = None,
                     embed: dict | None = None,
                     files: list[tuple[str, bytes, str]] | None = None) -> bool:
    """Post ``body`` plus a ``<@id>`` ping for EVERY mention, split across as
    many messages as Discord's caps require. ``send`` silently drops pings past
    50 ids and truncation eats trailing pings first — at 180-member org scale
    that means a third of an event's roster never hears about it. Message 1 =
    body + first ping batch; later messages are ping continuations. The body is
    truncated before pings, never the other way around. ``roles`` ride page 1
    only (with the body that names them): a role ping per page would ping the
    same people once per 50 attendees. Returns True only if every page posted."""
    seen: set[str] = set()
    ids = [str(m) for m in (mentions or []) if str(m).isdigit()]
    ids = [i for i in ids if not (i in seen or seen.add(i))]
    if not ids:
        return await send(category, body, roles=roles, dedup_key=dedup_key,
                          embed=embed, files=files)
    batches = [ids[i:i + MENTIONS_PER_MESSAGE]
               for i in range(0, len(ids), MENTIONS_PER_MESSAGE)]
    ok = True
    for n, batch in enumerate(batches):
        pings = " ".join(f"<@{i}>" for i in batch)
        head = (body if n == 0 else "↳ (continued)")[:_CONTENT_CAP - len(pings) - 1]
        # Page 0 keeps the caller's dedup key; continuations get their own so a
        # racing double-call drops every page, not just the first.
        key = dedup_key if (dedup_key is None or n == 0) else f"{dedup_key}:p{n}"
        ok = await send(category, f"{head}\n{pings}", mentions=batch,
                        roles=roles if n == 0 else None,
                        dedup_key=key, embed=embed if n == 0 else None,
                        files=files if n == 0 else None) and ok
    return ok
