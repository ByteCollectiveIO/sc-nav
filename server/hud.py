"""The overlay payload (#53, docs/overlay-app.md): what `/hud` draws.

Pure: takes what the server already worked out (nav_state, run views, the help
and danger boards) and returns the small slice the HUD widgets show. Nothing is
re-derived here, and nothing may be added that the member couldn't already see
in the main app.

`v` is the contract version. A HUD host can be newer or older than the server it
talks to (self-hosting orgs update on their own schedule), so: adding a field is
fine at the same version; renaming one or changing what it means is a new one.
Times are absolute server seconds next to `now`, never ages, so a page can keep
counting between payloads without trusting its own clock.
"""

HUD_VERSION = 1

# Longest load/drop list sent; the page says how many more there are.
MAX_ITEMS = 6


def nav_view(state: dict | None, pending: str | None = None) -> dict | None:
    """The Navigation widget. `pending` names a destination that is set while
    there is no position yet, so the widget can say what it is waiting for."""
    dest = (state or {}).get("destination")
    if not dest:
        return {"name": pending, "waiting": True} if pending else None
    qt = dest.get("nearest_qt")     # a name; a QT marker's nearest is itself
    return {
        "name": dest.get("name"),
        "help": dest.get("kind") == "help",
        # A caller's position has an age of its own; a place doesn't.
        "target_t": dest.get("fix_t"),
        "system": dest.get("system"),
        "container": dest.get("container"),
        "distance_m": dest.get("distance_m"),
        "surface_distance_m": dest.get("surface_distance_m"),
        # Surface only, and None in space: the game reports where you are, not
        # which way you face. The page shows the gap, never a made-up compass.
        "bearing_deg": dest.get("bearing_deg"),
        "eta_s": dest.get("eta_s"),
        "nearest_qt": None if dest.get("same_container") or qt == dest.get("name") else qt,
    }


def _merge(items) -> tuple[list[dict], int]:
    """Sum equal (verb, commodity) lines, biggest first; -> (shown, how many more)."""
    out: dict = {}
    for verb, name, scu, part in items:
        row = out.setdefault((verb, name), {"do": verb, "name": name or "Cargo",
                                            "scu": 0.0, "part": False})
        row["scu"] = round(row["scu"] + float(scu or 0), 2)
        row["part"] = row["part"] or part
    rows = sorted(out.values(), key=lambda r: (r["do"] not in ("drop", "sell"), -r["scu"]))
    return rows[:MAX_ITEMS], max(0, len(rows) - MAX_ITEMS)


def cargo_view(run: dict | None) -> dict | None:
    """The Current run widget for a cargo run (`Session.run_view`): the active
    stop and what is still to do there."""
    if not run or run.get("done"):
        return None
    k, stops = run["active"], run["stops"]
    stop, items, groups = stops[k], [], set()
    for p in stop["dropoffs"]:
        if p["state"] == "delivered":
            continue
        gid = p.get("group")
        if gid is not None:             # one delivery spread over several pickups
            if gid in groups:
                continue
            groups.add(gid)
        items.append(("drop", p.get("commodity"),
                      p.get("group_scu") if gid is not None else p.get("scu"), False))
    for p in stop["pickups"]:
        if p["state"] == "pending":
            # Part of a grouped delivery: how much is here isn't known, only the
            # total, which this pickup must not claim as its own.
            gid = p.get("group")
            items.append(("load", p.get("commodity"),
                          p.get("group_scu") if gid is not None else p.get("scu"),
                          gid is not None))
    shown, more = _merge(items)
    return {
        "kind": "cargo", "stop": stop.get("name"), "system": stop.get("system"),
        "n": k + 1, "of": len(stops), "arrived": bool(run.get("arrived")),
        "onboard_scu": run.get("onboard_scu"), "usable_scu": run.get("usable_scu"),
        "items": shown, "more": more,
        "next": stops[k + 1].get("name") if k + 1 < len(stops) else None,
    }


def trade_view(run: dict | None) -> dict | None:
    """The Current run widget for a trade run (`Session.trade_run_view`)."""
    if not run or run.get("done"):
        return None
    k, legs = run["active"], run["legs"]
    leg, items = legs[k], []
    if run["phase"] == "buy":
        stop, then = leg.get("buy_terminal"), leg.get("sell_terminal")
        items.append(("buy", leg.get("commodity"), leg.get("scu"), False))
        items += [("buy", x.get("commodity"), x.get("scu"), False)
                  for x in leg.get("lots") or () if not x.get("added")]
    else:
        stop = leg.get("sell_terminal")
        after = legs[k + 1] if k + 1 < len(legs) else None
        then = after and (after.get("sell_terminal") if after.get("state") == "bought"
                          else after.get("buy_terminal"))
        if not leg.get("primary_sold"):
            items.append(("sell", leg.get("commodity"),
                          leg["actual_buy_scu"] if leg.get("actual_buy_scu") is not None
                          else leg.get("scu"), False))
        items += [("sell", x.get("commodity"), x.get("scu"), False)
                  for x in leg.get("extras") or () if not x.get("sold")]
    shown, more = _merge(items)
    return {
        "kind": "trade", "stop": stop, "system": None,
        "n": k + 1, "of": len(legs), "arrived": bool(run.get("arrived")),
        "onboard_scu": run.get("onboard_scu"), "usable_scu": run.get("usable_scu"),
        "items": shown, "more": more, "next": then or None,
    }


def help_view(entries, uid: str, muted: bool = False) -> list[dict]:
    """Open calls for help, from the org-wide board form (`hub.help_board`), so
    a position can't get in. Muting hides other people's calls, never your own
    or one you're answering: the same rule as the site banner."""
    out = []
    for c in entries:
        mine = c["caller_id"] == uid
        coming = any(r["id"] == uid for r in c["responders"])
        if muted and not (mine or coming):
            continue
        out.append({
            "id": c["id"], "caller": c["caller"], "kind": c["kind"],
            "place": c["place"], "system": c["system"], "details": c["details"],
            "mine": mine, "coming": coming,
            "responders": [r["name"] for r in c["responders"]],
        })
    out.sort(key=lambda c: (not c["mine"], not c["coming"]))
    return out


def payload(*, now, state, fix_t, pending=None, run=None, trade_run=None,
            help_entries=(), uid="", muted=False, danger=()) -> dict:
    cont = (state or {}).get("container")
    return {
        "v": HUD_VERSION, "now": now,
        "fix_t": fix_t if state else None,
        "place": {"system": state.get("system"),
                  "container": cont.get("name") if cont else None} if state else None,
        "nav": nav_view(state, pending),
        "runs": [r for r in (cargo_view(run), trade_view(trade_run)) if r],
        "help": help_view(help_entries, uid, muted),
        # Every open call, muted or not: how a page tells "ended" from "hidden".
        "help_open": [c["id"] for c in help_entries],
        "danger": list(danger),
    }
