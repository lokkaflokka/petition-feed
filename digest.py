#!/usr/bin/env python3
"""Email digest of petitions that are new since the last digest.

Runs after build.py (run_daily.py calls it). Reads state/items.json, picks the
listed items no earlier digest carried, renders a short HTML + text email, and
either STAGES it (writes it to the outbox, the default) or SENDS it.

It sends only when a local config file outside this repo says so. Nothing
personal lives in the repo: recipient, cadence, sender and the send OK are all
in the config.

Config (default ~/.config/petition-feed/digest.json, absent = stage only):
  {
    "to": "name@example.com",          # recipient
    "cadence": "daily" | "weekly",     # weekly sends on "weekday" (default Sun)
    "weekday": "Sun",
    "sender": "gmail-hub",             # the only sender implemented
    "send_ok": true,                   # the owner's standing OK; false = stage
    "granted": "2026-12-01 (who, how)", # provenance, free text
    "backlog_per_digest": 0            # >0: also include up to N petitions that were
  }                                    # already open but never sent ("new to her")
A digest goes out only when it has something: no new items and no unsent
backlog (or backlog_per_digest 0), no email. Measured 11/21 to 11/30: the five
sources added 1 genuinely new item in 9 days, so strict new-only sends rarely.

Sender "gmail-hub": Gmail API users.messages.send with the token the laptop hub
already holds (~/.config/mcp-gsuite/token.json). The access token is refreshed
in memory; token.json is never written. Scope is checked, never widened.

Cursor (default ~/.local/state/petition-feed/digest-cursor.json): the URLs any
earlier SENT digest carried. Staging never advances it, so the first real
digest covers everything new since the cursor was created. The first run
seeds the cursor with every listed item that is not currently new, so the
first digest is "what's new lately", not the whole page.

Outbox (default ~/.local/state/petition-feed/outbox/): YYYY-MM-DD.html, .txt
and .json for every run that had something to say, sent or staged.

Heartbeat ~/.proactive-heartbeat/petition-digest, written ONLY when the leg is
active (config send_ok true, or a config that cannot be read): success (details
say mode=sent|nothing-new|not-due) or failed (send or config error). Stage-only
runs write none, so no unscheduled beat reaches the system view.

Usage:
  python3 digest.py [--today YYYY-MM-DD] [--config F] [--cursor F] [--outbox D]
                    [--state F] [--beat F] [--no-send]
Exit: 0 ok (including staged and nothing-new), 1 failed.
Stdlib only.
"""
import argparse
import base64
import html
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
PAGE_URL = "https://lokkaflokka.github.io/petition-feed/"
NEW_DAYS = 10            # matches build.py: "new" for this many days after first seen
MAX_ITEMS = 15           # more than this: the rest are counted and linked to the page
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SEND_SCOPES = ("gmail.send", "gmail.modify", "gmail.compose", "mail.google.com")


# ------------------------------------------------------------------ selection

def is_new(v, today):
    fs = v.get("first_seen")
    if fs and fs != "baseline":
        return (today - date.fromisoformat(fs)).days < NEW_DAYS
    p = v.get("posted")
    return bool(p) and (today - date.fromisoformat(p)).days < NEW_DAYS


def seed_cursor(items, today):
    """First run: everything listed and not currently new counts as already seen."""
    seen = sorted(k for k, v in items.items() if v.get("listed") and not is_new(v, today))
    # "sent" = never offer as new; "seeded" = the backlog pool for backlog_per_digest
    return {"created": today.isoformat(), "sent": seen, "seeded": seen, "backlog_sent": [],
            "last_sent": None, "digests": 0}


def _days_left(v):
    import re
    m = re.match(r"(\d+) days left", v.get("note") or "")
    return int(m[1]) if m else 10**6


def backlog(items, cursor, n):
    """Up to n listed items she has never been sent and that were already on the
    page when the cursor was seeded ("new to her"): closing soonest first, then
    New Jersey, then most recently posted, spread across groups."""
    if n <= 0:
        return []
    old, done = set(cursor.get("seeded", [])), set(cursor.get("backlog_sent", []))
    pool = [v for k, v in items.items() if v.get("listed") and k in old and k not in done]
    pool.sort(key=lambda v: (_days_left(v), 0 if v.get("nj") else 1,
                             "".join(chr(255 - ord(c)) for c in (v.get("posted") or ""))))
    out, used = [], {}
    for v in pool:  # at most 2 per group per digest
        if used.get(v.get("source_key"), 0) < 2:
            out.append(v)
            used[v.get("source_key")] = used.get(v.get("source_key"), 0) + 1
        if len(out) == n:
            break
    return out


def pick(items, cursor):
    sent = set(cursor["sent"])
    fresh = [v for k, v in items.items() if v.get("listed") and k not in sent]
    # New Jersey block first; inside each block newest first
    nj =sorted((v for v in fresh if v.get("nj")), key=_recency, reverse=True)
    rest = sorted((v for v in fresh if not v.get("nj")), key=_recency, reverse=True)
    return nj + rest


def _recency(v):
    fs = v.get("first_seen") if v.get("first_seen") != "baseline" else ""
    return (fs or "", v.get("posted") or "", v.get("title") or "")


def due(cfg, cursor, today):
    if not cfg or cfg.get("cadence", "weekly") == "daily":
        return True
    wd = cfg.get("weekday", "Sun")
    if WEEKDAYS[today.weekday()] == wd:
        return True
    last = cursor.get("last_sent")  # a missed weekday catches up after 7 days
    return bool(last) and (today - date.fromisoformat(last)).days >= 7


# ------------------------------------------------------------------ render

def subject(items, extra=()):
    causes = sorted({v.get("cause", "") for v in list(items) + list(extra)} - {""})
    what = " and ".join(c.lower() for c in causes) or "petitions"
    n = len(items)
    if n and extra:
        return f"{n} new petition{'s' if n != 1 else ''} + {len(extra)} more to sign: {what}"
    if n:
        return f"{n} new petition{'s' if n != 1 else ''} to sign: {what}"
    return f"{len(extra)} petitions to sign this week: {what}"


def _rows(shown):
    rows_h, rows_t = [], []
    for v in shown:
        tag = " (New Jersey)" if v.get("nj") and not v.get("title", "").startswith("New Jersey") else ""
        note = f" · {v['note']}" if v.get("note") else ""
        summ = (v.get("summary") or "")[:220]
        rows_h.append(
            '<tr><td style="padding:12px 0;border-bottom:1px solid #e4e2dc">'
            f'<div style="font-size:12px;color:#6b6a65">{html.escape(v.get("source", ""))} · '
            f'{html.escape(v.get("cause", ""))}{html.escape(tag + note)}</div>'
            f'<div style="font-size:16px;font-weight:600;margin:3px 0">{html.escape(v.get("title", ""))}</div>'
            + (f'<div style="font-size:14px;color:#44433f;margin-bottom:6px">{html.escape(summ)}</div>' if summ else "")
            + f'<a href="{html.escape(v["url"])}" style="color:#1f6f5c;font-weight:600">Sign</a>'
            '</td></tr>')
        rows_t.append(f"- {v.get('title', '')}{tag} ({v.get('source', '')})\n  {v['url']}")
    return rows_h, rows_t


def _section(title, rows_h):
    head = f'<p style="font-size:15px;font-weight:600;margin:18px 0 0">{html.escape(title)}</p>'
    return f'{head}<table style="width:100%;border-collapse:collapse">{"".join(rows_h)}</table>'


def render(items, today, extra=()):
    shown, more = items[:MAX_ITEMS], len(items) - MAX_ITEMS
    rows_h, rows_t = _rows(shown)
    xh, xt = _rows(list(extra))
    secs_h, secs_t = [], []
    if rows_h:
        secs_h.append(_section(f"New since the last email ({today.strftime('%b %-d')})", rows_h))
        secs_t.append(f"New since the last email ({today.strftime('%b %-d')}):\n\n" + "\n".join(rows_t) + "\n")
    if xh:
        lead = "Also open, not sent to you before" if rows_h else "Open now, not sent to you before"
        secs_h.append(_section(lead, xh))
        secs_t.append(f"{lead}:\n\n" + "\n".join(xt) + "\n")
    tail_h = (f'<p style="font-size:14px">Plus {more} more on <a href="{PAGE_URL}">the full list</a>.</p>'
              if more > 0 else "")
    tail_t = f"\nPlus {more} more on the full list: {PAGE_URL}\n" if more > 0 else ""
    body_h = (
        '<!doctype html><html><body style="margin:0;padding:16px;background:#f6f5f1;'
        'font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#1d1d1b">'
        '<div style="max-width:600px;margin:0 auto">'
        f'{"".join(secs_h)}{tail_h}'
        f'<p style="font-size:12.5px;color:#6b6a65;margin-top:18px">Each Sign link opens the group\'s own page. '
        f'Everything open right now: <a href="{PAGE_URL}" style="color:#6b6a65">{PAGE_URL}</a></p>'
        '</div></body></html>')
    body_t = ("\n".join(secs_t) + tail_t
              + f"\nEach link opens the group's own page. Everything open right now: {PAGE_URL}\n")
    return subject(items, extra), body_h, body_t


# ------------------------------------------------------------------ send

def _hub_token(token_file, creds_file):
    tok = json.loads(Path(token_file).read_text())
    scope = tok.get("scope") or " ".join(tok.get("scopes") or [])
    if not any(s in scope for s in SEND_SCOPES):
        raise RuntimeError("token scope cannot send; refusing rather than widening")
    client = json.loads(Path(creds_file).read_text())
    client = client.get("installed") or client.get("web") or client
    data = urllib.parse.urlencode({
        "client_id": client.get("client_id", ""), "client_secret": client.get("client_secret", ""),
        "refresh_token": tok.get("refresh_token", ""), "grant_type": "refresh_token"}).encode()
    req = urllib.request.Request(client.get("token_uri", "https://oauth2.googleapis.com/token"), data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        at = json.loads(r.read()).get("access_token")
    if not at:
        raise RuntimeError("token refresh returned no access_token")
    return at


def send_gmail_hub(to, subj, body_h, body_t):
    """Returns the sent message id. Raises on any failure."""
    tf = os.environ.get("PD_TOKEN_FILE", str(HOME / ".config/mcp-gsuite/token.json"))
    cf = os.environ.get("PD_CREDENTIALS_FILE", str(HOME / ".config/mcp-gsuite/credentials.json"))
    at = _hub_token(tf, cf)
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subj
    msg.set_content(body_t)
    msg.add_alternative(body_h, subtype="html")
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    req = urllib.request.Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        data=json.dumps({"raw": raw}).encode(), method="POST",
        headers={"Authorization": f"Bearer {at}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read()).get("id", "")


SENDERS = {"gmail-hub": send_gmail_hub}


# ------------------------------------------------------------------ main

def _write_beat(path, status, details):
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    path.write_text(f"timestamp: {ts}\nstatus: {status}\ncost_usd: 0\ndetails: {details}\n")


def sendable(cfg):
    """(True, '') when the config authorizes a send, else (False, reason)."""
    if not cfg:
        return False, "no-config"
    if cfg.get("send_ok") is not True:
        return False, "send_ok-not-true"
    if not cfg.get("to") or "@" not in cfg["to"]:
        return False, "no-recipient"
    if cfg.get("sender") not in SENDERS:
        return False, f"sender-unknown:{cfg.get('sender')}"
    if cfg.get("cadence", "weekly") not in ("daily", "weekly"):
        return False, "cadence-invalid"
    return True, ""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--today")
    ap.add_argument("--state", default=str(ROOT / "state" / "items.json"))
    ap.add_argument("--config", default=str(HOME / ".config/petition-feed/digest.json"))
    ap.add_argument("--cursor", default=str(HOME / ".local/state/petition-feed/digest-cursor.json"))
    ap.add_argument("--outbox", default=str(HOME / ".local/state/petition-feed/outbox"))
    ap.add_argument("--beat", default=str(HOME / ".proactive-heartbeat/petition-digest"))
    ap.add_argument("--no-send", action="store_true", help="stage even if the config allows sending")
    a = ap.parse_args(argv)
    today = date.fromisoformat(a.today) if a.today else datetime.now().astimezone().date()
    beat_p = Path(a.beat)

    # The heartbeat is the production signal, so only an ACTIVE leg writes it:
    # a config with send_ok true (or a config that exists but cannot be read,
    # which means someone meant to activate). Stage-only runs write no beat, so
    # nothing reaches the system view before a cadence is registered.
    def _live():
        try:
            return json.loads(Path(a.config).read_text()).get("send_ok") is True
        except FileNotFoundError:
            return False
        except Exception:
            return True
    live = _live()

    def beat(path, status, details):
        if live:
            _write_beat(path, status, details)

    try:
        items = json.loads(Path(a.state).read_text())["items"]
    except Exception as e:
        beat(beat_p, "failed", f"state unreadable {type(e).__name__}")
        return 1
    cfg = None
    if Path(a.config).exists():
        try:
            cfg = json.loads(Path(a.config).read_text())
        except Exception as e:
            beat(beat_p, "failed", f"config unreadable {type(e).__name__}")
            return 1
    cur_p = Path(a.cursor)
    cursor = json.loads(cur_p.read_text()) if cur_p.exists() else None
    seeded = cursor is None
    if seeded:
        cursor = seed_cursor(items, today)
        cur_p.parent.mkdir(parents=True, exist_ok=True)
        cur_p.write_text(json.dumps(cursor, indent=1) + "\n")

    fresh = pick(items, cursor)
    try:
        n_back = int((cfg or {}).get("backlog_per_digest", 0))
    except (TypeError, ValueError):
        n_back = 0
    extra = backlog(items, cursor, n_back)
    ok, why = sendable(cfg)
    if a.no_send:
        ok, why = False, "no-send-flag"
    if not fresh and not extra:
        beat(beat_p, "success", f"mode=nothing-new seeded={seeded} cursor={len(cursor['sent'])}")
        print(json.dumps({"mode": "nothing-new", "new": 0}))
        return 0
    if ok and not due(cfg, cursor, today):
        beat(beat_p, "success", f"mode=not-due pending={len(fresh)} cadence={cfg.get('cadence')}")
        print(json.dumps({"mode": "not-due", "new": len(fresh)}))
        return 0

    subj, body_h, body_t = render(fresh, today, extra)
    out = Path(a.outbox)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / today.isoformat()
    stem.with_suffix(".html").write_text(body_h)
    stem.with_suffix(".txt").write_text(f"Subject: {subj}\n\n{body_t}")
    rec = {"date": today.isoformat(), "subject": subj, "count": len(fresh),
           "urls": [v["url"] for v in fresh], "backlog_urls": [v["url"] for v in extra],
           "mode": "staged", "why_staged": why or None}

    if not ok:
        stem.with_suffix(".json").write_text(json.dumps(rec, indent=1) + "\n")
        beat(beat_p, "success", f"mode=staged reason={why} new={len(fresh)} outbox={stem.name}")
        print(json.dumps({"mode": "staged", "new": len(fresh), "reason": why}))
        return 0

    try:
        mid = SENDERS[cfg["sender"]](cfg["to"], subj, body_h, body_t)
    except Exception as e:
        rec.update(mode="send-failed", error=type(e).__name__)
        stem.with_suffix(".json").write_text(json.dumps(rec, indent=1) + "\n")
        beat(beat_p, "failed", f"send {type(e).__name__}: {str(e)[:120]} new={len(fresh)}")
        return 1
    cursor["sent"] = sorted(set(cursor["sent"]) | {v["url"] for v in fresh})
    cursor["backlog_sent"] = sorted(set(cursor.get("backlog_sent", [])) | {v["url"] for v in extra})
    cursor["last_sent"] = today.isoformat()
    cursor["digests"] = cursor.get("digests", 0) + 1
    cur_p.write_text(json.dumps(cursor, indent=1) + "\n")
    rec.update(mode="sent", message_id=mid, why_staged=None)
    stem.with_suffix(".json").write_text(json.dumps(rec, indent=1) + "\n")
    beat(beat_p, "success", f"mode=sent new={len(fresh)} id={mid}")
    print(json.dumps({"mode": "sent", "new": len(fresh), "id": mid}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
