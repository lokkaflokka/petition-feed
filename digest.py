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
    "weekday": "Sun",                  # exactly one of Mon Tue Wed Thu Fri Sat Sun
    "sender": "gmail-hub",             # the only sender implemented
    "send_ok": true,                   # the owner's standing OK; false = stage
    "granted": "2026-12-01 (who, how)", # provenance, free text
    "backlog_per_digest": 0,           # >0: also include up to N petitions that were
                                       # already open but never sent ("new to her")
    "max_per_digest": 5                # optional hard cap on petitions per email: new
  }                                    # first, backlog fills the rest; overflow waits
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
first digest is "what's new lately", not the whole page. The cursor advances
only past the items an email actually showed: new items over the cap of
MAX_ITEMS are deferred to the next digest, never marked sent unseen.

Send ledger (digest-ledger.jsonl beside the cursor, append-only, fsynced): the
record of what left this machine, and the duplicate guard. Per send:
  intent    written BEFORE the send call, with a content hash key and the URLs
  sent      written when the sender returns (message id)
  not-sent  written when the sender is certain nothing left (class NotSent)
  seed      written once, before the first intent: the cursor's original seed
A run that finds an intent with neither outcome (the process died around the
send, or the request timed out) does NOT resend: it fails with a failed beat
naming the key, every run, until someone looks in the Sent folder and records
the fact:  python3 digest.py --resolve KEY --as sent|not-sent --yes
(without --yes it prints the intent and what each answer will cause, and
changes nothing). Each run first folds the ledger's sent records into the
cursor, so a cursor that was not written cannot cause a repeat. A cursor that
is missing while a ledger exists is rebuilt from the seed and sent records; if
the ledger cannot rebuild it the run fails rather than reseed, because a reseed
would mark petitions she never saw as sent. A ledger whose LAST line is a
partial write (a crash during an append) is repaired with
  python3 digest.py --repair-ledger --yes
which backs the file up, drops that one line and nothing else, and refuses any
other damage. At most one digest goes out per calendar day, none while the
clock reads earlier than the last send, and none for a --today later than the
real date. A lock file beside the cursor makes a second concurrent run exit
without acting. digest-last-run.json beside the cursor records the outcome of
the most recent run, including nothing-new (it is not a heartbeat).

Identity: a petition is its URL without a trailing slash, the same in the
state file, the cursor and the ledger. A state item whose key is not its url
fails the run.

Outbox (default ~/.local/state/petition-feed/outbox/): YYYY-MM-DD.html, .txt
and .json for every run that had something to say, sent or staged.

Heartbeat ~/.proactive-heartbeat/petition-digest, written ONLY when the leg is
active (config send_ok true, or a config that cannot be read): success (details
say mode=sent|nothing-new|not-due) or failed (send error, invalid config such
as an unknown weekday, unwritable state, unresolved intent). Stage-only runs
write none, so no unscheduled beat reaches the system view. If the beat itself
cannot be written the run says so on stderr and exits non-zero.

Usage:
  python3 digest.py [--today YYYY-MM-DD] [--config F] [--cursor F] [--outbox D]
                    [--state F] [--beat F] [--ledger F] [--no-send]
  python3 digest.py --resolve KEY --as sent|not-sent [--yes]
  python3 digest.py --repair-ledger [--yes]
Exit: 0 ok (including staged and nothing-new), 1 failed.
Stdlib only.
"""
import argparse
import base64
import fcntl
import hashlib
import html
import json
import os
import shutil
import socket
import sys
import traceback
import urllib.error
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


def _ident(url):
    """A petition's identity: its URL without a trailing slash, so the same
    page listed with and without one is one item. Stored values keep the URL
    as the source gave it; only comparisons use this."""
    return (url or "").rstrip("/")


def _idset(urls):
    return {_ident(u) for u in urls}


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
    old, done = _idset(cursor.get("seeded", [])), _idset(cursor.get("backlog_sent", []))
    pool = [v for v in items.values()
            if v.get("listed") and _ident(v["url"]) in old and _ident(v["url"]) not in done]
    pool.sort(key=lambda v: (_days_left(v), 0 if v.get("nj") else 1,
                             "".join(chr(255 - ord(c)) for c in (v.get("posted") or ""))))
    out, used, seen = [], {}, set()
    for v in pool:  # at most 2 per group per digest, one per identity
        if used.get(v.get("source_key"), 0) < 2 and _ident(v["url"]) not in seen:
            seen.add(_ident(v["url"]))
            out.append(v)
            used[v.get("source_key")] = used.get(v.get("source_key"), 0) + 1
        if len(out) == n:
            break
    return out


def pick(items, cursor):
    sent, fresh = _idset(cursor["sent"]), []
    for v in items.values():  # one per identity
        if v.get("listed") and _ident(v["url"]) not in sent:
            sent.add(_ident(v["url"]))
            fresh.append(v)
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
        summ = _clip(v.get("summary") or "")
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


def _clip(text, n=220):
    """At most n characters, cut at a word boundary and marked when cut."""
    if len(text) <= n:
        return text
    cut = text[:n]
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip() + " ..."


def render(items, today, extra=(), cap=MAX_ITEMS, last_sent=None):
    """Shows items[:cap] and every extra. The caller must advance the
    cursor past exactly those, never past the overflow. The new-items heading
    names the date of the previous email when there was one (S1204: it used to
    print the date of THIS email, and said "since the last email" on the first)."""
    shown, more = items[:cap], len(items) - cap
    rows_h, rows_t = _rows(shown)
    xh, xt = _rows(list(extra))
    secs_h, secs_t = [], []
    if rows_h:
        try:
            head = f"New since the last email ({date.fromisoformat(last_sent).strftime('%b %-d')})"
        except (TypeError, ValueError):
            head = "Newly posted"
        secs_h.append(_section(head, rows_h))
        secs_t.append(f"{head}:\n\n" + "\n".join(rows_t) + "\n")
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
    return subject(shown, extra), body_h, body_t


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


class NotSent(Exception):
    """A sender raises this only when it is CERTAIN nothing left this machine
    (refused before the request, connection never made, or a 4xx answer). Any
    other exception from a sender means the outcome is unknown."""


def send_gmail_hub(to, subj, body_h, body_t):
    """Returns the sent message id. Raises NotSent when certainly not sent,
    anything else when the outcome is unknown (for example a timeout)."""
    tf = os.environ.get("PD_TOKEN_FILE", str(HOME / ".config/mcp-gsuite/token.json"))
    cf = os.environ.get("PD_CREDENTIALS_FILE", str(HOME / ".config/mcp-gsuite/credentials.json"))
    try:  # everything before the send request: nothing can have left yet
        at = _hub_token(tf, cf)
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subj
        msg.set_content(body_t)
        msg.add_alternative(body_h, subtype="html")
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    except Exception as e:
        raise NotSent(f"before-send {type(e).__name__}: {str(e)[:80]}") from e
    req = urllib.request.Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        data=json.dumps({"raw": raw}).encode(), method="POST",
        headers={"Authorization": f"Bearer {at}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read()).get("id", "")
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500:  # Gmail answered and refused
            raise NotSent(f"gmail HTTP {e.code}") from e
        raise  # 5xx: unknown
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.gaierror, ConnectionRefusedError)):  # never connected
            raise NotSent(f"no-connection {type(e.reason).__name__}") from e
        raise


SENDERS = {"gmail-hub": send_gmail_hub}


# ------------------------------------------------------------------ state files

PHASES = ("seed", "intent", "sent", "not-sent")


def _step(name):
    """Step boundary marker. Does nothing here; the safety suite replaces it to
    kill the run at each boundary."""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def _real_today():
    """The machine's local date. The suites replace it; nothing else may."""
    return datetime.now().astimezone().date()


def _sync(fd):
    """To the disk, not just the drive cache, where the platform can (macOS
    F_FULLFSYNC); otherwise fsync."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:
            pass
    os.fsync(fd)


def _atomic_write(path, data):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
        f.flush()
        _sync(f.fileno())
    os.replace(tmp, path)


def _write_beat(path, status, details):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"timestamp: {_now()}\nstatus: {status}\ncost_usd: 0\ndetails: {details}\n")


def _ledger_lines(path):
    """[(raw bytes, record or None)] for every non-empty line; None = unreadable."""
    out = []
    if not path.exists():
        return out
    for raw in path.read_bytes().split(b"\n"):
        if not raw.strip():
            continue
        try:
            r = json.loads(raw.decode("utf-8"))
            if not isinstance(r, dict) or r.get("phase") not in PHASES or not r.get("key"):
                raise ValueError("not a ledger record")
            out.append((raw, r))
        except ValueError:
            out.append((raw, None))
    return out


def ledger_read(path):
    """(records, bad): bad counts the lines that are not a ledger record."""
    lines = _ledger_lines(path)
    return [r for _, r in lines if r is not None], sum(1 for _, r in lines if r is None)


def ledger_append(path, rec):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(dict(rec, at=_now())) + "\n")
        f.flush()
        _sync(f.fileno())


def open_intents(recs):
    """Intents whose latest record is still the intent: outcome unknown."""
    last = {}
    for r in recs:
        last[r["key"]] = r
    return [r for r in last.values() if r["phase"] == "intent"]


def reconcile(cursor, recs):
    """Fold the ledger's sent records into the cursor; True when it changed.
    The ledger is the record of what left, so a cursor that was never written,
    was lost or was reseeded still cannot offer a sent URL again."""
    sent = [r for r in recs if r["phase"] == "sent"]
    if not sent:
        return False
    before = json.dumps(cursor, sort_keys=True)
    urls = {u for r in sent for u in list(r.get("urls", [])) + list(r.get("backlog_urls", []))}
    cursor["sent"] = sorted(set(cursor.get("sent", [])) | urls)
    # every sent URL also leaves the backlog pool: after a reseed, an item that
    # went out as new can sit in "seeded"
    cursor["backlog_sent"] = sorted(set(cursor.get("backlog_sent", [])) | urls)
    cursor["last_sent"] = max([r["date"] for r in sent] + [cursor.get("last_sent") or ""])
    cursor["digests"] = max(cursor.get("digests", 0), len({r["key"] for r in sent}))
    return json.dumps(cursor, sort_keys=True) != before


def send_key(to, today, urls, backlog_urls, subj, body_t):
    blob = json.dumps([to, today.isoformat(), urls, backlog_urls, subj, body_t])
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


# ------------------------------------------------------------------ main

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
    if cfg.get("cadence", "weekly") == "weekly" and cfg.get("weekday", "Sun") not in WEEKDAYS:
        return False, f"weekday-invalid:{cfg.get('weekday')}"
    if "max_per_digest" in cfg and _cap(cfg) is None:
        return False, f"max_per_digest-invalid:{cfg.get('max_per_digest')}"
    return True, ""


def _cap(cfg):
    """The configured per-email cap (a positive int), or None when absent or invalid."""
    v = (cfg or {}).get("max_per_digest")
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


VALID = ("Valid: to = an address; sender = gmail-hub; cadence = daily or weekly; "
         "weekday = exactly one of " + " ".join(WEEKDAYS))


def _live(config):
    """The heartbeat is the production signal, so only an ACTIVE leg writes it:
    a config with send_ok true (or a config that exists but cannot be read,
    which means someone meant to activate). Stage-only runs write no beat, so
    nothing reaches the system view before a cadence is registered."""
    try:
        return json.loads(Path(config).read_text()).get("send_ok") is True
    except FileNotFoundError:
        return False
    except Exception:
        return True


def _count(rec):
    return len(rec.get("urls") or []) + len(rec.get("backlog_urls") or [])


def _consequences(n):
    return (f"As sent: these {n} petitions will never be emailed again. "
            f"As not-sent: they will be emailed again on the next run, and if the message is in Sent "
            f"the recipient gets it twice.")


def _resolve(led_p, key, how, yes):
    """Record the looked-up outcome of an intent the machine could not settle.
    Prints the intent and what each answer causes; changes nothing without yes."""
    recs, bad = ledger_read(led_p)
    hit = [r for r in open_intents(recs) if r["key"] == key]
    if bad or len(hit) != 1 or how not in ("sent", "not-sent"):
        print(json.dumps({"mode": "resolve-refused", "key": key, "as": how, "unreadable_lines": bad,
                          "open_keys": [r["key"] for r in open_intents(recs)]}))
        return 1
    n = _count(hit[0])
    print(f"Intent {key}: date {hit[0].get('date')}, subject {hit[0].get('subject')!r}, {n} petition URLs.")
    print(_consequences(n))
    if not yes:
        print(f"Nothing changed. To record it as {how}: digest.py --resolve {key} --as {how} --yes")
        return 1
    rec = {k: hit[0].get(k) for k in ("key", "date", "subject", "urls", "backlog_urls")}
    ledger_append(led_p, dict(rec, phase=how, resolved="manual"))
    print(json.dumps({"mode": "resolved", "key": key, "as": how}))
    return 0


def _repair(led_p, yes):
    """Drop ONE unreadable line, and only when it is the last line (a crash
    during an append). Any other damage is refused. The file is copied first."""
    lines = _ledger_lines(led_p)
    bad = [i for i, (_, r) in enumerate(lines) if r is None]
    if not bad:
        print(json.dumps({"mode": "repair-nothing-to-do", "lines": len(lines)}))
        return 0
    if bad != [len(lines) - 1]:
        print(json.dumps({"mode": "repair-refused", "unreadable_line_numbers": [i + 1 for i in bad], "lines": len(lines),
                          "why": "only a single unreadable LAST line is repaired here; this needs a person"}))
        return 1
    dropped = lines[-1][0].decode("utf-8", "replace")
    note = ("If the dropped line was a partial intent, nothing had been sent. If it was a partial sent or not-sent "
            "record, its intent becomes UNRESOLVED and the next run asks for --resolve.")
    if not yes:
        print(json.dumps({"mode": "repair-preview", "would_drop_last_line": dropped[:400], "would_keep_lines": len(lines) - 1,
                          "note": note, "to_apply": "digest.py --repair-ledger --yes"}))
        return 1
    bak = led_p.with_name(f"{led_p.name}.bak-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}")
    shutil.copy2(led_p, bak)
    _atomic_write(led_p, b"".join(raw + b"\n" for raw, _ in lines[:-1]))
    print(json.dumps({"mode": "repaired", "dropped_last_line": dropped[:400], "kept_lines": len(lines) - 1,
                      "backup": str(bak), "note": note}))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--today")
    ap.add_argument("--state", default=str(ROOT / "state" / "items.json"))
    ap.add_argument("--config", default=str(HOME / ".config/petition-feed/digest.json"))
    ap.add_argument("--cursor", default=str(HOME / ".local/state/petition-feed/digest-cursor.json"))
    ap.add_argument("--outbox", default=str(HOME / ".local/state/petition-feed/outbox"))
    ap.add_argument("--beat", default=str(HOME / ".proactive-heartbeat/petition-digest"))
    ap.add_argument("--ledger", help="default: digest-ledger.jsonl beside the cursor")
    ap.add_argument("--no-send", action="store_true", help="stage even if the config allows sending")
    ap.add_argument("--resolve", metavar="KEY", help="settle an intent whose outcome is unknown")
    ap.add_argument("--as", dest="resolve_as", choices=("sent", "not-sent"))
    ap.add_argument("--repair-ledger", action="store_true", help="drop a torn LAST ledger line, after a backup")
    ap.add_argument("--yes", action="store_true", help="apply --resolve or --repair-ledger (without it: show only)")
    a = ap.parse_args(argv)
    cur_p = Path(a.cursor)
    led_p = Path(a.ledger) if a.ledger else cur_p.with_name("digest-ledger.jsonl")
    admin = bool(a.resolve or a.repair_ledger)
    live = _live(a.config) and not admin
    unbeaten = []

    def beat(status, details):
        if not live:
            return
        try:
            _write_beat(Path(a.beat), status, details)
        except OSError as e:  # nothing better is possible: say it and exit non-zero
            unbeaten.append(status)
            sys.stderr.write(f"digest: CANNOT WRITE HEARTBEAT {a.beat} ({type(e).__name__}: {e}); "
                             f"it would have said: status={status} {details}\n")

    def fail(what, e):
        beat("failed", f"{what} ({type(e).__name__}): not running")
        sys.stderr.write(f"digest: {what}: {type(e).__name__}: {e}\n")
        print(json.dumps({"mode": "failed", "error": what}))
        return 1

    try:
        cur_p.parent.mkdir(parents=True, exist_ok=True)
        if not os.access(cur_p.parent, os.W_OK):
            raise PermissionError(f"not writable: {cur_p.parent}")
        lock = open(cur_p.with_name("digest.lock"), "w")
    except OSError as e:
        return fail("state directory or lock file not writable", e)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:  # another run holds it and owns the beat and the records
            print(json.dumps({"mode": "locked"}))
            return 1 if admin else 0
        except OSError as e:
            return fail("lock not usable", e)
        if a.resolve:
            return _resolve(led_p, a.resolve, a.resolve_as, a.yes)
        if a.repair_ledger:
            return _repair(led_p, a.yes)
        rc = _run(a, cur_p, led_p, live, beat)
        return rc or (1 if unbeaten else 0)
    finally:
        lock.close()


def _run(a, cur_p, led_p, live, beat):
    today = date.fromisoformat(a.today) if a.today else _real_today()

    def done(rc, mode, **kw):
        """One line on stdout and the last-run record, for every outcome."""
        out = dict({"mode": mode}, **kw)
        print(json.dumps(out))
        try:
            _atomic_write(cur_p.with_name("digest-last-run.json"), json.dumps(
                dict(out, today=today.isoformat(), rc=rc, live=live, at=_now()), indent=1) + "\n")
        except OSError as e:
            sys.stderr.write(f"digest: cannot write digest-last-run.json ({type(e).__name__})\n")
            return rc or 1
        return rc

    try:
        return _digest(a, today, cur_p, led_p, beat, done)
    except Exception as e:  # never die without a signal when the leg is active
        traceback.print_exc()
        beat("failed", f"crashed {type(e).__name__}: {str(e)[:120]}")
        return done(1, "crashed", error=type(e).__name__)


def _digest(a, today, cur_p, led_p, beat, done):
    try:
        items = json.loads(Path(a.state).read_text())["items"]
    except Exception as e:
        beat("failed", f"state unreadable {type(e).__name__}")
        return done(1, "failed", error="state unreadable")
    odd = [k for k, v in items.items() if not isinstance(v, dict) or v.get("url") != k]
    if odd:  # one identity everywhere: filter, cursor and ledger all use the item's url
        beat("failed", f"state has {len(odd)} item(s) whose key is not its url (first: {odd[0][:80]}): not sending")
        return done(1, "failed", error="item key is not its url", count=len(odd))
    cfg = None
    if Path(a.config).exists():
        try:
            cfg = json.loads(Path(a.config).read_text())
        except Exception as e:
            beat("failed", f"config unreadable {type(e).__name__}")
            return done(1, "failed", error="config unreadable")
    recs, bad = ledger_read(led_p)
    seeded = not cur_p.exists() and not recs and not bad
    if seeded:
        cursor = seed_cursor(items, today)
        _atomic_write(cur_p, json.dumps(cursor, indent=1) + "\n")
    elif not cur_p.exists():
        # The cursor is gone but sends are on record. A fresh seed would mark
        # every petition older than NEW_DAYS as sent, including ones no email
        # ever showed, so rebuild exactly from the ledger or stop.
        seed = [r for r in recs if r["phase"] == "seed"]
        if bad or not seed:
            beat("failed", f"cursor missing while the send ledger {led_p.name} exists and cannot rebuild it"
                           f" ({'unreadable lines' if bad else 'no seed record'}): not reseeding."
                           " Restore digest-cursor.json from a backup")
            return done(1, "failed", error="cursor missing, ledger cannot rebuild it")
        first = sorted(seed[0].get("urls", []))
        cursor = {"created": seed[0].get("date"), "sent": first, "seeded": first, "backlog_sent": [],
                  "last_sent": None, "digests": 0, "rebuilt": today.isoformat()}
        _atomic_write(cur_p, json.dumps(cursor, indent=1) + "\n")
    else:
        try:
            cursor = json.loads(cur_p.read_text())
            if not isinstance(cursor, dict) or not isinstance(cursor.get("sent"), list):
                raise ValueError("no sent list")
        except Exception as e:  # never reseed over a damaged cursor
            beat("failed", f"cursor unreadable {type(e).__name__}: not reseeding over it")
            return done(1, "failed", error="cursor unreadable")
    if reconcile(cursor, recs):
        _atomic_write(cur_p, json.dumps(cursor, indent=1) + "\n")
    pending = open_intents(recs)

    fresh = pick(items, cursor)
    try:
        n_back = int((cfg or {}).get("backlog_per_digest", 0))
    except (TypeError, ValueError):
        n_back = 0
    cap = _cap(cfg)
    cap_new = MAX_ITEMS if cap is None else min(MAX_ITEMS, cap)
    if cap is not None:  # S1204: new first, the backlog only fills what the cap leaves
        n_back = max(0, min(n_back, cap - min(len(fresh), cap_new)))
    extra = backlog(items, cursor, n_back)
    ok, why = sendable(cfg)
    if not ok and not a.no_send and isinstance(cfg, dict) and cfg.get("send_ok") is True:
        # an active config that cannot send is a failure, never a quiet stage or not-due
        beat("failed", f"config invalid ({why}): not sending. {VALID}")
        return done(1, "config-invalid", reason=why)
    if a.no_send:
        ok, why = False, "no-send-flag"
    if ok and a.today and today > _real_today():
        beat("failed", f"--today {today.isoformat()} is later than the real date {_real_today().isoformat()}: not sending")
        return done(1, "today-in-future", today_arg=today.isoformat())
    if ok and bad:
        beat("failed", f"send ledger has {bad} unreadable line(s) ({led_p.name}): not sending until it is repaired."
                       " If it is only a torn last line: digest.py --repair-ledger (shows it), then --repair-ledger --yes")
        return done(1, "blocked-ledger-unreadable", unreadable_lines=bad)
    if ok and pending:
        p = pending[0]
        beat("failed", f"UNRESOLVED send intent key={p['key']} date={p.get('date')}: outcome unknown, not resending."
                       f" Look in the Sent folder for that date, then: digest.py --resolve {p['key']} --as sent|not-sent --yes."
                       f" {_consequences(_count(p))}")
        return done(1, "blocked-unresolved-intent", key=p["key"], date=p.get("date"), subject=p.get("subject"))
    if not fresh and not extra:
        beat("success", f"mode=nothing-new seeded={seeded} cursor={len(cursor['sent'])}")
        return done(0, "nothing-new", new=0)
    last = cursor.get("last_sent")
    if ok and last and date.fromisoformat(last) == today:  # one digest per day, whatever the cadence
        beat("success", f"mode=not-due reason=already-sent-today pending={len(fresh)}")
        return done(0, "not-due", new=len(fresh), reason="already-sent-today")
    if ok and last and date.fromisoformat(last) > today:
        beat("failed", f"clock-behind-last-send today={today.isoformat()} last_sent={last}: not sending")
        return done(1, "not-due", new=len(fresh), reason="clock-behind-last-send")
    if ok and not due(cfg, cursor, today):
        beat("success", f"mode=not-due pending={len(fresh)} cadence={cfg.get('cadence')}")
        return done(0, "not-due", new=len(fresh))

    # the email shows fresh[:cap_new] and every extra; the rest wait for the next digest
    shown, deferred = fresh[:cap_new], max(0, len(fresh) - cap_new)
    subj, body_h, body_t = render(fresh, today, extra, cap=cap_new, last_sent=cursor.get("last_sent"))
    urls, burls = [v["url"] for v in shown], [v["url"] for v in extra]
    out = Path(a.outbox)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / today.isoformat()
    if not ok:
        try:  # a preview after a real send that day must not overwrite its record
            if json.loads((out / f"{today.isoformat()}.json").read_text()).get("mode") == "sent":
                stem = out / f"{today.isoformat()}-staged"
        except Exception:
            pass

    def put(suffix, text):
        stem.with_name(stem.name + suffix).write_text(text)

    put(".html", body_h)
    put(".txt", f"Subject: {subj}\n\n{body_t}")
    rec = {"date": today.isoformat(), "subject": subj, "count": len(shown), "urls": urls,
           "deferred": deferred, "backlog_urls": burls, "mode": "staged", "why_staged": why or None}

    if not ok:
        put(".json", json.dumps(rec, indent=1) + "\n")
        beat("success", f"mode=staged reason={why} new={len(shown)} outbox={stem.name}")
        return done(0, "staged", new=len(shown), backlog=len(extra), deferred=deferred, reason=why)

    key = send_key(cfg["to"], today, urls, burls, subj, body_t)
    base = {"key": key, "date": today.isoformat(), "subject": subj, "urls": urls, "backlog_urls": burls}
    _step("outbox-written")
    if not any(r["phase"] == "seed" for r in recs):  # once: what the cursor started from
        ledger_append(led_p, {"phase": "seed", "key": "seed", "date": cursor.get("created"),
                              "urls": cursor.get("seeded", [])})
    ledger_append(led_p, dict(base, phase="intent"))
    _step("intent-written")
    try:
        mid = SENDERS[cfg["sender"]](cfg["to"], subj, body_h, body_t)
    except NotSent as e:  # certain: close the intent, retry on the next run
        ledger_append(led_p, dict(base, phase="not-sent", error=str(e)[:160]))
        rec.update(mode="send-failed", error=str(e)[:160], key=key)
        put(".json", json.dumps(rec, indent=1) + "\n")
        beat("failed", f"send not-sent ({str(e)[:100]}) new={len(shown)}: cursor unchanged, retries next run")
        return done(1, "send-failed", new=len(shown), error=str(e)[:160])
    except Exception as e:  # unknown: the intent stays open and blocks any resend
        rec.update(mode="send-unknown", error=type(e).__name__, key=key)
        put(".json", json.dumps(rec, indent=1) + "\n")
        beat("failed", f"send {type(e).__name__}: {str(e)[:80]} new={len(shown)}: outcome unknown, UNRESOLVED key={key}."
                       f" Look in the Sent folder, then: digest.py --resolve {key} --as sent|not-sent --yes."
                       f" {_consequences(len(urls) + len(burls))}")
        return done(1, "send-unknown", new=len(shown), key=key, error=type(e).__name__)
    _step("send-returned")
    sent_rec = dict(base, phase="sent", message_id=mid)
    ledger_append(led_p, sent_rec)
    _step("sent-recorded")
    reconcile(cursor, recs + [sent_rec])
    _atomic_write(cur_p, json.dumps(cursor, indent=1) + "\n")
    _step("cursor-written")
    rec.update(mode="sent", message_id=mid, why_staged=None, key=key)
    put(".json", json.dumps(rec, indent=1) + "\n")
    _step("record-written")
    beat("success", f"mode=sent new={len(shown)} backlog={len(extra)} deferred={deferred} id={mid}")
    _step("beat-written")
    return done(0, "sent", new=len(shown), backlog=len(extra), deferred=deferred, id=mid, key=key)


if __name__ == "__main__":
    sys.exit(main())
