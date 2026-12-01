#!/usr/bin/env python3
"""Hermetic safety tests for digest.py (S1203): rendered-item versus cursor
accounting, the cap, kill-at-every-step fault injection, duplicate prevention,
recovery and the empty digest. No network: the sender is a fake, and the one
test of the real sender replaces urlopen. Every path is a temp dir.
Run: python3 test_digest_safety.py"""
import email
import fcntl
import io
import json
import re
import sys
import tempfile
import urllib.error
from email import policy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest  # noqa: E402

FAILS = []
REAL_SENDER = digest.SENDERS["gmail-hub"]
# the suite uses fixed dates; the "no --today later than the real date" guard has its own test
digest._real_today = lambda: digest.date(2099, 1, 1)


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def item(url, first_seen="baseline", posted=None, nj=False, listed=True, cause="Animals",
         source_key="src", summary="s", note=None):
    return url, dict(url=url, title=f"T {url}", summary=summary, source="Src", source_key=source_key,
                     cause=cause, first_seen=first_seen, posted=posted, nj=nj, listed=listed, note=note)


def setup(d, items, cfg=None):
    d = Path(d)
    (d / "state.json").write_text(json.dumps({"items": dict(items)}))
    if cfg is not None:
        (d / "cfg.json").write_text(json.dumps(cfg))
    return ["--state", str(d / "state.json"), "--config", str(d / "cfg.json"),
            "--cursor", str(d / "cursor.json"), "--outbox", str(d / "out"), "--beat", str(d / "beat")]


def set_items(d, items):
    (Path(d) / "state.json").write_text(json.dumps({"items": dict(items)}))


def cursor(d):
    return json.loads((Path(d) / "cursor.json").read_text())


def ledger(d):
    p = Path(d) / "digest-ledger.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def last_run(d):
    p = Path(d) / "digest-last-run.json"
    return json.loads(p.read_text()) if p.exists() else {}


def beat(d):
    p = Path(d) / "beat"
    return p.read_text() if p.exists() else ""


def urls_in(sent_tuple):
    """URLs one sent email actually shows: Sign links in the HTML part, URL lines in the text part."""
    _, _, h, t = sent_tuple
    hs = re.findall(r'<a href="([^"]+)" style="color:#1f6f5c;font-weight:600">Sign</a>', h)
    ts = [x.strip() for x in t.splitlines() if x.startswith("  ") and x.strip() != digest.PAGE_URL]
    return hs, ts


SENT = []
NotSent = getattr(digest, "NotSent", RuntimeError)


def M(argv):
    try:
        return digest.main(argv)
    except SystemExit as e:
        return e.code
    except Exception as e:  # an escaped exception is itself a finding, not a suite crash
        return "escaped:" + type(e).__name__


def fake(to, s, h, t):
    SENT.append((to, s, h, t))
    return f"fake{len(SENT)}"


digest.SENDERS["gmail-hub"] = fake
GRANT = {"to": "x@example.com", "cadence": "daily", "sender": "gmail-hub", "send_ok": True}


class Kill(BaseException):
    """Stands in for SIGKILL: not an Exception, so no handler in digest.py may swallow it."""


def run(args, today, kill_at=None):
    """Run one digest; with kill_at, die at that step boundary. Returns rc or 'killed'."""
    def step(name):
        if name == kill_at:
            raise Kill(name)
    keep = getattr(digest, "_step", None)
    digest._step = step
    try:
        return M(args + ["--today", today])
    except Kill:
        return "killed"
    finally:
        digest._step = keep


# ---------------------------------------------------------------- A. accounting
# 108 seeded backlog items (the argus cursor), backlog_per_digest 5, a daily
# cadence for 40 days, a burst of 22 new items on one day (over the cap), a
# trickle, and one item that flaps unlisted and back.
with tempfile.TemporaryDirectory() as d:
    base = [item(f"https://ex.org/old{i:03d}", posted=f"2025-{1 + i % 12:02d}-01", source_key=f"g{i % 5}",
                 nj=(i % 17 == 0), note=("4 days left" if i == 50 else None)) for i in range(108)]
    args = setup(d, base, dict(GRANT, backlog_per_digest=5))
    SENT.clear()
    M(args + ["--today", "2026-11-30", "--no-send"])   # seed, as S1200 did on argus
    c0 = cursor(d)
    check("A0 seeded cursor holds the 108 and nothing was sent",
          len(c0["sent"]) == 108 and len(c0["seeded"]) == 108 and SENT == [] and c0["digests"] == 0)
    items = dict(base)
    days = [f"2026-12-{n:02d}" for n in range(1, 32)] + [f"2027-01-{n:02d}" for n in range(1, 10)]
    for n, day in enumerate(days):
        if n == 3:
            items.update(dict(item(f"https://ex.org/burst{i:02d}", day, source_key="g1") for i in range(22)))
        if n in (6, 9, 20):
            items.update(dict([item(f"https://ex.org/trickle{n}", day, nj=(n == 9))]))
        if n == 4:
            items["https://ex.org/old007"]["listed"] = False
            items["https://ex.org/burst03"]["listed"] = False
        if n == 12:
            items["https://ex.org/old007"]["listed"] = True
            items["https://ex.org/burst03"]["listed"] = True
        set_items(d, items)
        M(args + ["--today", day])
    shown_h = [u for s in SENT for u in urls_in(s)[0]]
    shown_t = [u for s in SENT for u in urls_in(s)[1]]
    cur = cursor(d)
    advanced = (set(cur["sent"]) - set(c0["sent"])) | set(cur["backlog_sent"])
    check("A1 no URL is shown in more than one digest", len(shown_h) == len(set(shown_h)))
    check("A2 HTML and text parts show the same URLs in the same order", shown_h == shown_t)
    check("A3 every URL the cursor advanced past was shown (none skipped)", advanced <= set(shown_h))
    check("A4 every URL shown is cursored (none left to repeat)", set(shown_h) <= advanced)
    check("A5 the whole population was delivered exactly once: 108 backlog + 22 burst + 3 trickle",
          len(shown_h) == 133 and set(shown_h) == set(items))
    led_sent = [u for r in ledger(d) if r.get("phase") == "sent" for u in r["urls"] + r["backlog_urls"]]
    check("A6 the ledger's sent records equal what was shown", sorted(led_sent) == sorted(shown_h))
    check("A7 digest count matches emails", cur["digests"] == len(SENT))
    per = [len(urls_in(s)[0]) for s in SENT]
    check("A8 no email exceeds the cap plus the backlog allowance", max(per) <= digest.MAX_ITEMS + 5)

# ---------------------------------------------------------------- B. cap
with tempfile.TemporaryDirectory() as d:
    its = [item("https://ex.org/old")] + [item(f"https://ex.org/n{i:02d}", "2026-11-30") for i in range(20)]
    args = setup(d, [its[0]], GRANT)
    M(args + ["--today", "2026-11-29", "--no-send"])
    set_items(d, its)
    SENT.clear()
    M(args + ["--today", "2026-11-30"])
    first = urls_in(SENT[0])[0]
    cur = cursor(d)
    check("B1 over the cap: 15 shown, and the subject counts what is shown",
          len(first) == 15 and SENT[0][1].startswith("15 new petitions"))
    check("B2 overflow is deferred, not dropped: the cursor holds only the 15 shown",
          set(cur["sent"]) - {"https://ex.org/old"} == set(first))
    check("B3 the email says 5 more are on the page", "Plus 5 more" in SENT[0][3])
    M(args + ["--today", "2026-12-01"])
    second = urls_in(SENT[1])[0] if len(SENT) > 1 else []
    check("B4 the 5 deferred arrive in the next digest", len(second) == 5 and not set(second) & set(first))
    rec = json.loads((Path(d) / "out" / "2026-11-30.json").read_text())
    check("B5 the outbox record lists exactly the shown URLs", rec["urls"] == first and rec["deferred"] == 5)

# long text: the summary is cut at a word boundary and marked, the title is whole
long_s = "word " * 80
_, h, t = digest.render([item("https://ex.org/a", "2026-11-30", summary=long_s)[1]], digest.date(2026, 11, 30))
m = re.search(r'margin-bottom:6px">([^<]*)</div>', h)
check("B6 long summary truncated with an ellipsis, never mid-word",
      bool(m) and len(m[1]) <= 224 and m[1].endswith("word ...") and "T https://ex.org/a" in h)

# ---------------------------------------------------------------- C. kill at every step
STEPS = ["outbox-written", "intent-written", "send-returned", "sent-recorded",
         "cursor-written", "record-written", "beat-written"]
for stp in STEPS:
    with tempfile.TemporaryDirectory() as d:
        args = setup(d, [item("https://ex.org/old")], GRANT)
        M(args + ["--today", "2026-11-29", "--no-send"])
        set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30"),
                      item("https://ex.org/b", "2026-11-30")])
        SENT.clear()
        r1 = run(args, "2026-11-30", kill_at=stp)
        n1 = len(SENT)
        check(f"C {stp}: the kill fired", r1 == "killed")
        r2 = run(args, "2026-11-30")           # same-day rerun
        r3 = run(args, "2026-12-01")           # next scheduled run
        if stp == "outbox-written":
            # nothing left the machine and no intent exists: a plain retry is correct
            check(f"C {stp}: retry sends exactly once", n1 == 0 and len(SENT) == 1 and r2 == 0)
        elif stp in ("intent-written", "send-returned"):
            # outcome unknown to the machine: never resend, surface it
            check(f"C {stp}: no resend on rerun or next day", len(SENT) == n1)
            check(f"C {stp}: surfaced as failed with the key", r2 == 1 and r3 == 1
                  and "status: failed" in beat(d) and "UNRESOLVED" in beat(d)
                  and last_run(d).get("mode") == "blocked-unresolved-intent")
            check(f"C {stp}: cursor not advanced while unresolved", "https://ex.org/a" not in cursor(d)["sent"])
        else:
            # the sent record exists: the rerun must skip and heal the cursor by itself
            check(f"C {stp}: no resend on rerun or next day", len(SENT) == 1)
            check(f"C {stp}: cursor healed from the ledger", r2 == 0 and r3 == 0
                  and {"https://ex.org/a", "https://ex.org/b"} <= set(cursor(d)["sent"])
                  and cursor(d)["last_sent"] == "2026-11-30" and cursor(d)["digests"] == 1)
        check(f"C {stp}: at most one email in total", len(SENT) <= 1)

# resolving an unknown outcome, both ways
for how, want_sends in (("sent", 1), ("not-sent", 2)):
    with tempfile.TemporaryDirectory() as d:
        args = setup(d, [item("https://ex.org/old")], GRANT)
        M(args + ["--today", "2026-11-29", "--no-send"])
        set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30")])
        SENT.clear()
        run(args, "2026-11-30", kill_at="send-returned")
        key = [r for r in ledger(d) if r["phase"] == "intent"][-1]["key"]
        rc_bad = M(args + ["--resolve", "nosuchkey", "--as", how, "--yes"])
        rc = M(args + ["--resolve", key, "--as", how, "--yes"])
        check(f"C resolve {how}: accepted, and an unknown key is refused", rc == 0 and rc_bad == 1)
        r = run(args, "2026-12-01")
        check(f"C resolve {how}: next run ok with {want_sends} email(s) in total", r == 0 and len(SENT) == want_sends)
        check(f"C resolve {how}: cursor holds the item afterwards", "https://ex.org/a" in cursor(d)["sent"])

# ---------------------------------------------------------------- D. duplicates
# D1 overlapping run: the lock is held, the second run does nothing
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/old")], GRANT)
    M(args + ["--today", "2026-11-29", "--no-send"])
    set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30")])
    SENT.clear()
    beat0 = beat(d)
    with open(Path(d) / "digest.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        buf, keep = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            rc = M(args + ["--today", "2026-11-30"])
        finally:
            sys.stdout = keep
    check("D1 a second run while one holds the lock sends nothing and says so",
          SENT == [] and rc == 0 and '"mode": "locked"' in buf.getvalue() and beat(d) == beat0
          and ledger(d) == [])
    M(args + ["--today", "2026-11-30"])
    check("D1b once the lock is free the run sends", len(SENT) == 1)

# D2 weekly + backlog: a second run the same Sunday must not send a second batch
with tempfile.TemporaryDirectory() as d:
    its = [item(f"https://ex.org/o{i}", posted="2026-01-01", source_key=f"g{i % 4}") for i in range(12)]
    args = setup(d, its, dict(GRANT, cadence="weekly", weekday="Sun", backlog_per_digest=5))
    SENT.clear()
    M(args + ["--today", "2026-12-06"])
    M(args + ["--today", "2026-12-06"])
    check("D2 weekly rerun the same Sunday: one email", len(SENT) == 1
          and "already-sent-today" in beat(d) and last_run(d).get("mode") == "not-due")
    # D3 daily + backlog, rerun the same day
    (Path(d) / "cfg.json").write_text(json.dumps(dict(GRANT, backlog_per_digest=5)))
    M(args + ["--today", "2026-12-07"])
    M(args + ["--today", "2026-12-07"])
    check("D3 daily rerun the same day: one email", len(SENT) == 2)
    # D4 clock set back behind the last send: refuse
    M(args + ["--today", "2026-12-05"])
    check("D4 clock behind the last send: no email, reason recorded",
          len(SENT) == 2 and "clock-behind-last-send" in beat(d) and "status: failed" in beat(d))
    # D5 the cursor file is lost (state reset, a restore, a bad sync): the ledger
    # still knows what she was sent, so nothing repeats
    before = [u for s in SENT for u in urls_in(s)[0]]
    (Path(d) / "cursor.json").unlink()
    for day in ("2026-12-08", "2026-12-09", "2026-12-10"):
        M(args + ["--today", day])
    allu = [u for s in SENT for u in urls_in(s)[0]]
    check("D5 cursor lost and reseeded: nothing already sent is sent again",
          len(allu) == len(set(allu)) and len(allu) == 12 and set(before) <= set(cursor(d)["backlog_sent"]))
    # D6 a --no-send preview after a real send must not overwrite the sent record
    recp = Path(d) / "out" / "2026-12-08.json"
    was = recp.read_text()
    set_items(d, its + [item("https://ex.org/late", "2026-12-08")])
    M(args + ["--today", "2026-12-08", "--no-send"])
    check("D6 a later preview the same day keeps the sent record", recp.read_text() == was
          and json.loads(was)["mode"] == "sent"
          and json.loads((Path(d) / "out" / "2026-12-08-staged.json").read_text())["urls"] == ["https://ex.org/late"])

# D7 corrupt cursor: fail closed, never reseed over it
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/a", "2026-11-30")], GRANT)
    (Path(d) / "cursor.json").write_text('{"sent": ["https://ex.org/')
    SENT.clear()
    rc = M(args + ["--today", "2026-11-30"])
    check("D7 corrupt cursor: failed beat, nothing sent, file untouched", rc == 1 and SENT == []
          and "status: failed" in beat(d) and (Path(d) / "cursor.json").read_text().startswith('{"sent": ["https://ex.org/'))

# D8 a torn ledger line (crash mid-append): fail closed on the send path
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/old")], GRANT)
    M(args + ["--today", "2026-11-29", "--no-send"])
    set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30")])
    (Path(d) / "digest-ledger.jsonl").write_text('{"phase": "intent", "key": "abc", "ur')
    SENT.clear()
    rc = M(args + ["--today", "2026-11-30"])
    check("D8 unreadable ledger line: nothing sent, failed beat", rc == 1 and SENT == []
          and "ledger" in beat(d) and "status: failed" in beat(d))

# ---------------------------------------------------------------- E. recovery
# E1 a certain non-send (sender raises NotSent): cursor unchanged, failed beat, retried next run
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/old")], GRANT)
    M(args + ["--today", "2026-11-29", "--no-send"])
    set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30")])
    SENT.clear()

    def refused(*a):
        raise NotSent("gmail HTTP 403")
    digest.SENDERS["gmail-hub"] = refused
    rc = M(args + ["--today", "2026-11-30"])
    digest.SENDERS["gmail-hub"] = fake
    check("E1 certain failure: rc 1, failed beat, cursor unchanged", rc == 1 and "status: failed" in beat(d)
          and "https://ex.org/a" not in cursor(d)["sent"] and last_run(d).get("mode") == "send-failed")
    check("E1b the ledger closes the intent as not-sent",
          [r["phase"] for r in ledger(d) if r["phase"] != "seed"] == ["intent", "not-sent"])
    rc = M(args + ["--today", "2026-12-01"])
    check("E1c the next run retries and sends once", rc == 0 and len(SENT) == 1 and "https://ex.org/a" in cursor(d)["sent"])

# E2 an ambiguous failure (timeout after the request left): held, not retried blind
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/old")], GRANT)
    M(args + ["--today", "2026-11-29", "--no-send"])
    set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30")])
    SENT.clear()

    def timeout(*a):
        raise TimeoutError("read timed out")
    digest.SENDERS["gmail-hub"] = timeout
    rc = M(args + ["--today", "2026-11-30"])
    digest.SENDERS["gmail-hub"] = fake
    rc2 = M(args + ["--today", "2026-12-01"])
    check("E2 ambiguous failure: failed beat, then blocked rather than resent",
          rc == 1 and rc2 == 1 and SENT == [] and "UNRESOLVED" in beat(d))

# E3 an unexpected crash inside the run still leaves a failed beat when the leg is active
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/a", "2026-11-30")], GRANT)
    keep, digest.render = digest.render, (lambda *a, **k: 1 / 0)
    err, kerr = io.StringIO(), sys.stderr
    sys.stderr = err
    try:
        rc = M(args + ["--today", "2026-11-30"])
    finally:
        digest.render, sys.stderr = keep, kerr
    check("E3 unexpected exception: rc 1 and a failed beat naming it",
          rc == 1 and "status: failed" in beat(d) and "ZeroDivisionError" in beat(d))

# E4 stage-only never writes a beat on any path, including the new ones, and never a ledger
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/a", "2026-11-30")])
    SENT.clear()
    M(args + ["--today", "2026-11-30"])
    M(args + ["--today", "2026-11-30"])
    (Path(d) / "cursor.json").write_text("{broken")
    rc = M(args + ["--today", "2026-12-01"])
    check("E4 stage-only: no beat, no ledger, nothing sent, even on a failure path",
          beat(d) == "" and ledger(d) == [] and SENT == [] and rc == 1)
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/a", "2026-11-29")], GRANT)
    M(args + ["--today", "2026-11-29", "--no-send"])
    check("E5 --no-send with a live grant: staged, no ledger intent, no cursor movement",
          ledger(d) == [] and SENT == [] and (Path(d) / "out" / "2026-11-29.json").exists()
          and cursor(d)["sent"] == [])

# E6 the real sender, with the network replaced: what would go on the wire
with tempfile.TemporaryDirectory() as d:
    tf, cf = Path(d) / "token.json", Path(d) / "cred.json"
    tf.write_text(json.dumps({"refresh_token": "r", "scope": "https://www.googleapis.com/auth/gmail.modify"}))
    cf.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s", "token_uri": "https://tok.invalid/t"}}))
    import os
    os.environ["PD_TOKEN_FILE"], os.environ["PD_CREDENTIALS_FILE"] = str(tf), str(cf)
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        if "tok.invalid" in req.full_url:
            return Resp(json.dumps({"access_token": "AT"}).encode())
        return Resp(json.dumps({"id": "m1"}).encode())
    keep = digest.urllib.request.urlopen
    digest.urllib.request.urlopen = fake_urlopen
    try:
        _, h, t = digest.render([item("https://ex.org/a", "2026-11-30")[1]], digest.date(2026, 11, 30))
        mid = REAL_SENDER("x@example.com", "1 new petition to sign: animals", h, t)
        import base64
        raw = base64.urlsafe_b64decode(json.loads(calls[1].data)["raw"])
        msg = email.message_from_bytes(raw, policy=policy.default)
        check("E6 real sender builds one multipart message to the one recipient via messages.send",
              mid == "m1" and len(calls) == 2 and calls[1].full_url.endswith("/users/me/messages/send")
              and msg["To"] == "x@example.com" and msg["Cc"] is None and msg["Bcc"] is None
              and "https://ex.org/a" in msg.get_body(("plain",)).get_content()
              and "https://ex.org/a" in msg.get_body(("html",)).get_content()
              and calls[1].get_header("Authorization") == "Bearer AT")
        check("E6b token.json is not rewritten", json.loads(tf.read_text()).get("access_token") is None)

        # a 403 from Gmail is a certain non-send; a token without a send scope refuses before any request
        def deny(req, timeout=None):
            if "tok.invalid" in req.full_url:
                return Resp(json.dumps({"access_token": "AT"}).encode())
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))
        digest.urllib.request.urlopen = deny
        try:
            REAL_SENDER("x@example.com", "s", h, t)
            got = "no error"
        except Exception as e:
            got = type(e).__name__
        check("E6c HTTP 403 from Gmail is classified NotSent", got == "NotSent")
        tf.write_text(json.dumps({"refresh_token": "r", "scope": "https://www.googleapis.com/auth/gmail.readonly"}))
        calls.clear()
        digest.urllib.request.urlopen = fake_urlopen
        try:
            REAL_SENDER("x@example.com", "s", h, t)
            got = "no error"
        except Exception as e:
            got = type(e).__name__
        check("E6d a token that cannot send refuses before any network call", got == "NotSent" and calls == [])

        def slow(req, timeout=None):
            if "tok.invalid" in req.full_url:
                return Resp(json.dumps({"access_token": "AT"}).encode())
            raise TimeoutError("timed out")
        tf.write_text(json.dumps({"refresh_token": "r", "scope": "https://www.googleapis.com/auth/gmail.modify"}))
        digest.urllib.request.urlopen = slow
        try:
            REAL_SENDER("x@example.com", "s", h, t)
            got = "no error"
        except Exception as e:
            got = type(e).__name__
        check("E6e a timeout on the send request is NOT classified NotSent (outcome unknown)", got == "TimeoutError")
    finally:
        digest.urllib.request.urlopen = keep
        del os.environ["PD_TOKEN_FILE"], os.environ["PD_CREDENTIALS_FILE"]

# ---------------------------------------------------------------- F. empty digest
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/old")], GRANT)
    SENT.clear()
    rc = M(args + ["--today", "2026-11-30"])
    lr = last_run(d)
    check("F1 nothing new, live leg: no email, no outbox, success beat says nothing-new",
          rc == 0 and SENT == [] and not (Path(d) / "out").exists() and "mode=nothing-new" in beat(d))
    check("F2 the run record says nothing-new for that date", lr.get("mode") == "nothing-new"
          and lr.get("today") == "2026-11-30" and lr.get("rc") == 0)
    check("F3 no ledger entry and no cursor movement", ledger(d) == [] and cursor(d)["digests"] == 0
          and cursor(d)["last_sent"] is None)
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("https://ex.org/old")])
    rc = M(args + ["--today", "2026-11-30"])
    check("F4 nothing new, stage-only: a run record exists and no beat",
          rc == 0 and last_run(d).get("mode") == "nothing-new" and beat(d) == "")

# ================================================================ round 2 (adversarial review, F1 to F8)
import contextlib
import datetime as _dt
import os as _os
import socket
import ssl


def run_out(argv):
    """(rc, stdout, stderr) of one digest.main call."""
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = M(argv)
    return rc, o.getvalue(), e.getvalue()


def seeded(d, cfg=GRANT, new=("https://ex.org/a", "https://ex.org/b"), day="2026-11-30"):
    """Cursor seeded the day before the new items appear."""
    args = setup(d, [item("https://ex.org/old")], cfg)
    M(args + ["--today", "2026-11-29", "--no-send"])
    set_items(d, [item("https://ex.org/old")] + [item(u, day) for u in new])
    SENT.clear()
    return args


def raw_ledger(d):
    p = Path(d) / "digest-ledger.jsonl"
    return p.read_bytes() if p.exists() else b""


S_NEVER, S_TWICE = "will never be emailed again", "gets it twice"

# ---------------------------------------------------------------- F1 unwritable state, lock, beat
if _os.geteuid() != 0:
    for lock_present in (False, True):
        with tempfile.TemporaryDirectory() as d:
            st = Path(d) / "st"
            st.mkdir()
            args = setup(d, [item("https://ex.org/old")], GRANT)
            args[args.index("--cursor") + 1] = str(st / "cursor.json")
            M(args + ["--today", "2026-11-29", "--no-send"])
            ok_before = "status: success" in beat(d)
            set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30")])
            SENT.clear()
            if not lock_present and (st / "digest.lock").exists():
                (st / "digest.lock").unlink()
            _os.chmod(st, 0o555)
            try:
                rc, out, err = run_out(args + ["--today", "2026-11-30"])
            finally:
                _os.chmod(st, 0o755)
            check(f"F1 state dir read-only (lock file present={lock_present}): failed beat replaces the old success, rc 1, no send",
                  ok_before and rc == 1 and SENT == [] and "status: failed" in beat(d) and "Traceback" not in err)
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)
    (Path(d) / "beat").unlink()
    (Path(d) / "beat").mkdir()
    rc, out, err = run_out(args + ["--today", "2026-11-30"])
    rc2, _, err2 = run_out(args + ["--today", "2026-11-30"])
    rc3, _, _ = run_out(args + ["--today", "2026-12-01"])
    check("F1 beat cannot be written: non-zero exit and a clear stderr line, the send itself recorded once",
          rc != 0 and "CANNOT WRITE HEARTBEAT" in err and "Traceback" not in err and len(SENT) == 1
          and [r["phase"] for r in ledger(d) if r["phase"] != "seed"] == ["intent", "sent"])
    check("F1 beat cannot be written: reruns stay non-zero and never resend", rc2 != 0 and rc3 != 0 and len(SENT) == 1)

# run_daily carries the digest's exit code in its own beat details, page status unchanged
import run_daily  # noqa: E402
import subprocess  # noqa: E402


class _R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


for label, digest_result, want in (("rc 1", 1, "digest_rc=1"), ("rc 0", 0, "digest_rc=0"),
                                   ("timeout", "timeout", "digest_rc=TimeoutExpired")):
    with tempfile.TemporaryDirectory() as d:
        def fake_run(*cmd):
            if "digest.py" in cmd:
                if digest_result == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 300)
                return _R(digest_result)
            if "build.py" in cmd:
                return _R(0, json.dumps({"sources": {"a": 1}, "shown": 1, "new": 0, "nj": 0}) + "\n")
            return _R(0)
        keep = run_daily.run, run_daily.BEAT
        run_daily.run, run_daily.BEAT = fake_run, Path(d) / "pf"
        try:
            rc = run_daily.main()
        except Exception as e:
            rc = type(e).__name__
        finally:
            run_daily.run, run_daily.BEAT = keep
        txt = (Path(d) / "pf").read_text() if (Path(d) / "pf").exists() else ""
        check(f"F1 run_daily, digest {label}: page beat stays success and its details say {want}",
              rc == 0 and "status: success" in txt and want in txt and "pushed=no-change" in txt)

# ---------------------------------------------------------------- F2 weekday spelling
for wd in ("Sunday", "sun", "SUN", "", 7):
    with tempfile.TemporaryDirectory() as d:
        args = seeded(d, dict(GRANT, cadence="weekly", weekday=wd), day="2026-12-01")
        rcs = [M(args + ["--today", day]) for day in ("2026-12-02", "2026-12-06", "2026-12-13")]
        check(f"F2 weekly with weekday {wd!r}: failed beat naming the valid values, never success, never sent",
              rcs == [1, 1, 1] and SENT == [] and "status: failed" in beat(d)
              and "Mon Tue Wed Thu Fri Sat Sun" in beat(d) and last_run(d).get("mode") == "config-invalid")
check("F2 sendable names the bad weekday", digest.sendable(dict(GRANT, cadence="weekly", weekday="Sunday"))
      == (False, "weekday-invalid:Sunday"))
with tempfile.TemporaryDirectory() as d:
    args = seeded(d, dict(GRANT, cadence="weekly", weekday="Wed"), day="2026-12-01")
    M(args + ["--today", "2026-12-01"])
    M(args + ["--today", "2026-12-02"])
    check("F2 a documented spelling still works (Wed)", len(SENT) == 1 and "mode=sent" in beat(d))
with tempfile.TemporaryDirectory() as d:
    args = seeded(d, dict(GRANT, to="nobody"), day="2026-12-01")
    rc = M(args + ["--today", "2026-12-01"])
    check("F2 any invalid active config is a failed beat, not a quiet stage", rc == 1 and SENT == []
          and "status: failed" in beat(d) and "no-recipient" in beat(d))
    rc = M(args + ["--today", "2026-12-01", "--no-send"])
    check("F2 --no-send can still preview under an invalid config", rc == 0 and last_run(d).get("mode") == "staged")

# ---------------------------------------------------------------- F3 --resolve says what it does and needs --yes
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)
    run(args, "2026-11-30", kill_at="send-returned")
    key = [r for r in ledger(d) if r["phase"] == "intent"][-1]["key"]
    M(args + ["--today", "2026-12-01"])
    check("F3 the blocked beat carries both consequence sentences", S_NEVER in beat(d) and S_TWICE in beat(d)
          and "UNRESOLVED" in beat(d) and "--yes" in beat(d))
    for how in ("sent", "not-sent"):
        before = raw_ledger(d)
        rc, out, _ = run_out(args + ["--resolve", key, "--as", how])
        check(f"F3 --resolve --as {how} without --yes: prints date, subject, count and both sentences, changes nothing",
              rc != 0 and raw_ledger(d) == before and "2026-11-30" in out and "2 new petitions" in out
              and "2 petition" in out and S_NEVER in out and S_TWICE in out)
    rc, out, _ = run_out(args + ["--resolve", key, "--as", "sent", "--yes"])
    check("F3 with --yes it records, and still prints the consequences", rc == 0 and S_NEVER in out
          and ledger(d)[-1]["phase"] == "sent" and ledger(d)[-1].get("resolved") == "manual")
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)

    def timeout2(*a):
        raise TimeoutError("read timed out")
    digest.SENDERS["gmail-hub"] = timeout2
    M(args + ["--today", "2026-11-30"])
    digest.SENDERS["gmail-hub"] = fake
    check("F3 the unknown-outcome beat carries both sentences too", S_NEVER in beat(d) and S_TWICE in beat(d))

# ---------------------------------------------------------------- F4 mutation gaps
with tempfile.TemporaryDirectory() as d:
    tf, cf = Path(d) / "token.json", Path(d) / "cred.json"
    tf.write_text(json.dumps({"refresh_token": "r", "scope": "https://www.googleapis.com/auth/gmail.modify"}))
    cf.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s", "token_uri": "https://tok.invalid/t"}}))
    _os.environ["PD_TOKEN_FILE"], _os.environ["PD_CREDENTIALS_FILE"] = str(tf), str(cf)

    class Resp2(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def classify(behavior):
        def uo(req, timeout=None):
            if "tok.invalid" in req.full_url:
                return Resp2(json.dumps({"access_token": "AT"}).encode())
            return behavior(req.full_url)
        keep = digest.urllib.request.urlopen
        digest.urllib.request.urlopen = uo
        try:
            REAL_SENDER("x@example.com", "s", "<p>h</p>", "t")
            return "returned"
        except NotSent:
            return "NotSent"
        except Exception as e:
            return "unknown:" + type(e).__name__
        finally:
            digest.urllib.request.urlopen = keep

    def herr(code):
        def f(url):
            raise urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b""))
        return f

    def exc(e):
        def f(url):
            raise e
        return f
    try:
        for code in (500, 502, 503):
            check(f"F4 HTTP {code} is unknown, never NotSent", classify(herr(code)) == "unknown:HTTPError")
        for code in (400, 401, 403, 429):
            check(f"F4 HTTP {code} is NotSent", classify(herr(code)) == "NotSent")
        for nm, e in (("timeout", socket.timeout("timed out")), ("reset", ConnectionResetError(54, "reset")),
                      ("TLS", ssl.SSLError("handshake"))):
            check(f"F4 URLError wrapping a {nm} is unknown, never NotSent",
                  classify(exc(urllib.error.URLError(e))) == "unknown:URLError")
        for nm, e in (("DNS failure", socket.gaierror(8, "nodename")), ("refused connection", ConnectionRefusedError(61, "refused"))):
            check(f"F4 URLError wrapping a {nm} is NotSent", classify(exc(urllib.error.URLError(e))) == "NotSent")
        check("F4 a 200 with an unreadable body is unknown (the mail left)", classify(lambda u: Resp2(b"<html>")).startswith("unknown:"))
    finally:
        del _os.environ["PD_TOKEN_FILE"], _os.environ["PD_CREDENTIALS_FILE"]

# not-sent, then the same-key retry dies after the mail left: the reopened intent must block
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)

    def refused2(*a):
        raise NotSent("stub refused")

    def send_then_die(to, s, h, t):
        SENT.append((to, s, h, t))
        raise Kill("after delivery")
    digest.SENDERS["gmail-hub"] = refused2
    r0 = M(args + ["--today", "2026-11-30"])
    digest.SENDERS["gmail-hub"] = send_then_die
    try:
        r1 = M(args + ["--today", "2026-11-30"])
    except Kill:
        r1 = "killed"
    digest.SENDERS["gmail-hub"] = fake
    r2 = M(args + ["--today", "2026-11-30"])
    r3 = M(args + ["--today", "2026-12-01"])
    ph = [r["phase"] for r in ledger(d) if r["phase"] != "seed"]
    keys = {r["key"] for r in ledger(d) if r["phase"] != "seed"}
    check("F4 re-intent on the same key after a not-sent reopens it: blocked, one email",
          (r0, r1, r2, r3) == (1, "killed", 1, 1) and len(SENT) == 1 and ph == ["intent", "not-sent", "intent"]
          and len(keys) == 1 and last_run(d).get("mode") == "blocked-unresolved-intent")

# --resolve on a ledger with an unreadable line is refused
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)
    run(args, "2026-11-30", kill_at="send-returned")
    key = [r for r in ledger(d) if r["phase"] == "intent"][-1]["key"]
    with open(Path(d) / "digest-ledger.jsonl", "ab") as f:
        f.write(b'{"phase": "sent", "key": "' + key.encode()[:6])
    before = raw_ledger(d)
    rc, out, _ = run_out(args + ["--resolve", key, "--as", "sent", "--yes"])
    check("F4 --resolve is refused while the ledger has an unreadable line", rc == 1 and raw_ledger(d) == before
          and "resolve-refused" in out)

# a cursor whose backlog pool holds a URL the ledger says already went out as NEW
with tempfile.TemporaryDirectory() as d:
    its = [item("https://ex.org/went-as-new", posted="2026-01-01"), item("https://ex.org/never", posted="2026-01-02")]
    args = setup(d, its, dict(GRANT, backlog_per_digest=5))
    both = ["https://ex.org/never", "https://ex.org/went-as-new"]
    (Path(d) / "cursor.json").write_text(json.dumps(
        {"created": "2026-11-30", "sent": both, "seeded": both, "backlog_sent": [], "last_sent": None, "digests": 0}, indent=1))
    (Path(d) / "digest-ledger.jsonl").write_text(
        json.dumps({"phase": "seed", "key": "seed", "date": "2026-11-01", "urls": ["https://ex.org/never"]}) + "\n"
        + json.dumps({"phase": "intent", "key": "k1", "date": "2026-11-20", "subject": "s",
                      "urls": ["https://ex.org/went-as-new"], "backlog_urls": []}) + "\n"
        + json.dumps({"phase": "sent", "key": "k1", "date": "2026-11-20", "subject": "s",
                      "urls": ["https://ex.org/went-as-new"], "backlog_urls": []}) + "\n")
    SENT.clear()
    M(args + ["--today", "2026-11-30"])
    shown = [u for s in SENT for u in urls_in(s)[0]]
    check("F4 a URL sent as new never returns through the backlog pool", shown == ["https://ex.org/never"]
          and "https://ex.org/went-as-new" in cursor(d)["backlog_sent"])

# backlog URLs of a sent record are folded back when the cursor write was lost
with tempfile.TemporaryDirectory() as d:
    its = [item(f"https://ex.org/o{i}", posted="2026-01-01", source_key=f"g{i % 4}") for i in range(8)]
    args = setup(d, its, dict(GRANT, backlog_per_digest=4))
    M(args + ["--today", "2026-11-29", "--no-send"])
    SENT.clear()
    run(args, "2026-11-30", kill_at="sent-recorded")
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        M(args + ["--today", day])
    allu = [u for s in SENT for u in urls_in(s)[0]]
    led = [r for r in ledger(d) if r["phase"] == "sent"]
    check("F4 backlog items of a send whose cursor write was lost are not sent again",
          len(allu) == 8 and len(set(allu)) == 8 and all(len(r["backlog_urls"]) == 4 for r in led))

# clock behind the last send: failed and non-zero
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)
    M(args + ["--today", "2026-11-30"])
    set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30"), item("https://ex.org/c", "2026-11-30")])
    rc = M(args + ["--today", "2026-11-28"])
    check("F4 clock behind the last send: failed beat, rc 1, nothing sent",
          rc == 1 and len(SENT) == 1 and "status: failed" in beat(d) and "clock-behind-last-send" in beat(d))
    rc = M(args + ["--today", "2026-12-01"])
    check("F4 and the next good day is not blocked by it", rc == 0 and len(SENT) == 2)

# ---------------------------------------------------------------- F5 ledger repair, future --today
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)
    M(args + ["--today", "2026-11-30"])
    lp = Path(d) / "digest-ledger.jsonl"
    good = lp.read_bytes()
    set_items(d, [item("https://ex.org/old"), item("https://ex.org/a", "2026-11-30"), item("https://ex.org/c", "2026-12-01")])
    torn = good + b'{"phase": "intent", "key": "zz", "da'
    lp.write_bytes(torn)
    rc0 = M(args + ["--today", "2026-12-01"])
    check("F5 torn last line: the run fails and names the repair command", rc0 == 1 and "--repair-ledger" in beat(d))
    rc, out, _ = run_out(args + ["--repair-ledger"])
    check("F5 --repair-ledger without --yes: shows the line, changes nothing, non-zero",
          rc != 0 and lp.read_bytes() == torn and '"key": "zz"' in out.replace('\\"', '"'))
    rc, out, _ = run_out(args + ["--repair-ledger", "--yes"])
    baks = sorted(Path(d).glob("digest-ledger.jsonl.bak-*"))
    check("F5 --repair-ledger --yes: drops only the torn last line, after a byte-exact backup",
          rc == 0 and lp.read_bytes() == good and len(baks) == 1 and baks[0].read_bytes() == torn)
    rc = M(args + ["--today", "2026-12-01"])
    check("F5 after the repair the next run sends the pending item once", rc == 0 and len(SENT) == 2
          and urls_in(SENT[1])[0] == ["https://ex.org/c"])
    rc, out, _ = run_out(args + ["--repair-ledger", "--yes"])
    check("F5 a clean ledger: nothing to repair, no new backup", rc == 0
          and len(sorted(Path(d).glob("digest-ledger.jsonl.bak-*"))) == 1)
    # a damaged INTERIOR line is never touched
    cur_good = lp.read_bytes()
    lines = cur_good.splitlines(keepends=True)
    interior = lines[0] + lines[1][:20] + b"\n" + b"".join(lines[2:])
    lp.write_bytes(interior)
    rc, out, _ = run_out(args + ["--repair-ledger", "--yes"])
    check("F5 an unreadable interior line: refused, file untouched", rc != 0 and lp.read_bytes() == interior)
    two = lines[0] + lines[1][:20] + b"\n" + b"".join(lines[2:]) + b'{"torn'
    lp.write_bytes(two)
    rc, out, _ = run_out(args + ["--repair-ledger", "--yes"])
    check("F5 two unreadable lines: refused, file untouched", rc != 0 and lp.read_bytes() == two)
with tempfile.TemporaryDirectory() as d:
    # the torn line was a SENT record: after the repair its intent is open, so the run blocks instead of resending
    args = seeded(d)
    M(args + ["--today", "2026-11-30"])
    lp = Path(d) / "digest-ledger.jsonl"
    lines = lp.read_bytes().splitlines(keepends=True)
    lp.write_bytes(b"".join(lines[:-1]) + lines[-1][:30])
    (Path(d) / "cursor.json").write_text(json.dumps(dict(cursor(d), sent=["https://ex.org/old"], backlog_sent=[],
                                                         last_sent=None, digests=0)))
    M(args + ["--repair-ledger", "--yes"])
    rc = M(args + ["--today", "2026-12-01"])
    check("F5 repair of a torn sent record leaves its intent unresolved: blocked, not resent",
          rc == 1 and len(SENT) == 1 and last_run(d).get("mode") == "blocked-unresolved-intent")
with tempfile.TemporaryDirectory() as d:
    args = seeded(d, day="2026-12-01")
    keep_rt = getattr(digest, "_real_today", None)
    digest._real_today = lambda: _dt.date(2026, 12, 1)
    try:
        rc = M(args + ["--today", "2027-12-01"])
        check("F5 --today later than the real date: refused before any send, failed beat",
              rc == 1 and SENT == [] and ledger(d) == [] and "status: failed" in beat(d)
              and "later than the real date" in beat(d))
        rc = M(args + ["--today", "2027-12-01", "--no-send"])
        check("F5 a future --today may still stage a preview", rc == 0 and SENT == [] and last_run(d).get("mode") == "staged")
        rc = M(args + ["--today", "2026-12-01"])
        check("F5 --today equal to the real date sends", rc == 0 and len(SENT) == 1)
    finally:
        digest._real_today = keep_rt

# ---------------------------------------------------------------- F6 cursor lost while a ledger exists
with tempfile.TemporaryDirectory() as d:
    its = [item("https://ex.org/old1")] + [item(f"https://ex.org/n{i:02d}", "2026-12-01") for i in range(20)]
    args = setup(d, [its[0]], GRANT)
    M(args + ["--today", "2026-11-30", "--no-send"])
    set_items(d, its)
    SENT.clear()
    M(args + ["--today", "2026-12-01"])
    (Path(d) / "cursor.json").unlink()
    r1 = M(args + ["--today", "2026-12-20"])      # the 5 deferred are now older than NEW_DAYS
    r2 = M(args + ["--today", "2026-12-21"])
    shown = [u for s in SENT for u in urls_in(s)[0]]
    never = sorted({k for k, _ in its if "/n" in k} - set(shown))
    check("F6 cursor lost with 5 deferred items older than 10 days: never shown = 0, no repeats",
          never == [] and len(shown) == 20 and len(set(shown)) == 20 and (r1, r2) == (0, 0))
    check("F6 the rebuilt cursor has the original seed, not a fresh one",
          cursor(d)["seeded"] == ["https://ex.org/old1"] and cursor(d)["digests"] == 2)
with tempfile.TemporaryDirectory() as d:
    its = [item("https://ex.org/old1")] + [item(f"https://ex.org/n{i:02d}", "2026-12-01") for i in range(20)]
    args = setup(d, [its[0]], GRANT)
    M(args + ["--today", "2026-11-30", "--no-send"])
    set_items(d, its)
    SENT.clear()
    M(args + ["--today", "2026-12-01"])
    lp = Path(d) / "digest-ledger.jsonl"
    lp.write_text("".join(x + "\n" for x in lp.read_text().splitlines() if '"phase": "seed"' not in x))
    (Path(d) / "cursor.json").unlink()
    r1 = M(args + ["--today", "2026-12-20"])
    check("F6 cursor lost and the ledger cannot rebuild it: fails clearly, seeds nothing, sends nothing",
          r1 == 1 and len(SENT) == 1 and not (Path(d) / "cursor.json").exists()
          and "status: failed" in beat(d) and "not reseeding" in beat(d))

# ---------------------------------------------------------------- F7 one identity per petition
with tempfile.TemporaryDirectory() as d:
    args = seeded(d)
    st = json.loads((Path(d) / "state.json").read_text())
    st["items"]["https://ex.org/a"]["url"] = "https://ex.org/a?ref=feed"
    (Path(d) / "state.json").write_text(json.dumps(st))
    rcs = [M(args + ["--today", day]) for day in ("2026-11-30", "2026-12-01", "2026-12-02")]
    check("F7 an item whose key is not its url: fails loudly every run, sends nothing",
          rcs == [1, 1, 1] and SENT == [] and ledger(d) == [] and "status: failed" in beat(d) and "key" in beat(d))
for first, later in (("https://ex.org/a", "https://ex.org/a/"), ("https://ex.org/a/", "https://ex.org/a")):
    with tempfile.TemporaryDirectory() as d:
        args = seeded(d, new=(first,))
        M(args + ["--today", "2026-11-30"])
        set_items(d, [item("https://ex.org/old"), item(later, "2026-12-01")])
        rc = M(args + ["--today", "2026-12-01"])
        check(f"F7 sent as {first[15:]!r}, later listed as {later[15:]!r}: one petition, not sent again",
              rc == 0 and len(SENT) == 1 and last_run(d).get("mode") == "nothing-new")
with tempfile.TemporaryDirectory() as d:
    args = seeded(d, new=("https://ex.org/a", "https://ex.org/a/", "https://ex.org/b"))
    M(args + ["--today", "2026-11-30"])
    check("F7 the same petition listed with and without the slash is shown once",
          len(SENT) == 1 and len(urls_in(SENT[0])[0]) == 2)
with tempfile.TemporaryDirectory() as d:
    # the server cursor's format: 108 URLs, 12 of them ending in a slash, written with indent=1
    urls = [f"https://ex.org/p{i:03d}" + ("/" if i % 9 == 0 else "") for i in range(108)]
    its = [item(u, posted="2025-06-01", source_key=f"g{i % 6}") for i, u in enumerate(urls)]
    args = setup(d, its, GRANT)
    real_format = {"created": "2026-11-30", "sent": sorted(urls), "seeded": sorted(urls), "backlog_sent": [],
                   "last_sent": None, "digests": 0}
    (Path(d) / "cursor.json").write_text(json.dumps(real_format, indent=1) + "\n")
    SENT.clear()
    rc = M(args + ["--today", "2026-12-01"])
    check("F7 existing cursor (12 slash URLs of 108): every entry still matches, nothing is new",
          sum(u.endswith("/") for u in urls) == 12 and rc == 0 and SENT == [] and last_run(d).get("mode") == "nothing-new"
          and json.loads((Path(d) / "cursor.json").read_text()) == real_format)
    (Path(d) / "cfg.json").write_text(json.dumps(dict(GRANT, backlog_per_digest=5)))
    days = [(_dt.date(2026, 12, 2) + _dt.timedelta(days=n)).isoformat() for n in range(30)]
    for day in days:
        M(args + ["--today", day])
    allu = [u for s in SENT for u in urls_in(s)[0]]
    check("F7 the backlog then delivers each of the 108 exactly once, slash URLs included",
          sorted(allu) == sorted(urls) and len({u.rstrip("/") for u in allu}) == 108)

# ---------------------------------------------------------------- F8 full sync of the ledger append
with tempfile.TemporaryDirectory() as d:
    calls = []
    keep_fcntl, keep_fsync = digest.fcntl.fcntl, digest.os.fsync
    digest.fcntl.fcntl = lambda fd, op, *a: calls.append(("fcntl", op)) or 0
    digest.os.fsync = lambda fd: calls.append(("fsync", None))
    try:
        if hasattr(digest, "ledger_append"):
            digest.ledger_append(Path(d) / "l.jsonl", {"phase": "intent", "key": "k"})
    finally:
        digest.fcntl.fcntl, digest.os.fsync = keep_fcntl, keep_fsync
    full = getattr(fcntl, "F_FULLFSYNC", None)
    check("F8 ledger append asks for F_FULLFSYNC where the platform has it",
          (("fcntl", full) in calls) if full is not None else (("fsync", None) in calls))
    calls.clear()

    def no_full(fd, op, *a):
        raise OSError("not supported")
    digest.fcntl.fcntl = no_full
    digest.os.fsync = lambda fd: calls.append(("fsync", None))
    try:
        if hasattr(digest, "ledger_append"):
            digest.ledger_append(Path(d) / "l.jsonl", {"phase": "intent", "key": "k2"})
    finally:
        digest.fcntl.fcntl, digest.os.fsync = keep_fcntl, keep_fsync
    check("F8 and falls back to fsync when that fails", ("fsync", None) in calls
          and len((Path(d) / "l.jsonl").read_text().splitlines()) == 2)

print(f"\n{'FAILED ' + str(len(FAILS)) if FAILS else 'all passed'}")
sys.exit(1 if FAILS else 0)
