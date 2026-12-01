#!/usr/bin/env python3
"""Hermetic tests for digest.py. No network: the sender is replaced by a fake.
Run: python3 test_digest.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest  # noqa: E402

FAILS = []
# fixed dates below; the "no --today later than the real date" guard is tested in test_digest_safety.py
digest._real_today = lambda: digest.date(2099, 1, 1)


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def item(url, first_seen="baseline", posted=None, nj=False, listed=True, cause="Animals"):
    return url, dict(url=url, title=f"T {url}", summary="s", source="Src", source_key="src",
                     cause=cause, first_seen=first_seen, posted=posted, nj=nj, listed=listed)


def setup(d, items, cfg=None):
    d = Path(d)
    (d / "state.json").write_text(json.dumps({"items": dict(items)}))
    if cfg is not None:
        (d / "cfg.json").write_text(json.dumps(cfg))
    return ["--state", str(d / "state.json"), "--config", str(d / "cfg.json"),
            "--cursor", str(d / "cursor.json"), "--outbox", str(d / "out"), "--beat", str(d / "beat")]


SENT = []
digest.SENDERS["gmail-hub"] = lambda to, s, h, t: (SENT.append((to, s, h, t)) or "fakeid123")
GRANT = {"to": "x@example.com", "cadence": "daily", "sender": "gmail-hub", "send_ok": True}

# 1. no config: first run seeds, stages the currently-new items only, never sends
with tempfile.TemporaryDirectory() as d:
    its = [item("old"), item("recent", "2026-11-25"), item("posted", posted="2026-11-28"),
           item("stale", "2026-11-01"), item("gone", "2026-11-29", listed=False)]
    args = setup(d, its)
    rc = digest.main(args + ["--today", "2026-11-30"])
    rec = json.loads((Path(d) / "out" / "2026-11-30.json").read_text())
    check("1a staged without config", rc == 0 and rec["mode"] == "staged" and rec["why_staged"] == "no-config")
    check("1b first digest = currently new, listed only", sorted(rec["urls"]) == ["posted", "recent"])
    check("1c nothing sent", SENT == [])
    cur = json.loads((Path(d) / "cursor.json").read_text())
    check("1d staging does not advance cursor", "recent" not in cur["sent"] and cur["last_sent"] is None)
    check("1e stage-only writes no heartbeat", not (Path(d) / "beat").exists())

# 2. grant present, daily: sends, advances cursor; second run same day says nothing-new
with tempfile.TemporaryDirectory() as d:
    its = [item("old"), item("nj1", "2026-11-29", nj=True), item("a", "2026-11-30")]
    args = setup(d, its, GRANT)
    SENT.clear()
    rc = digest.main(args + ["--today", "2026-11-30"])
    check("2a sent once", rc == 0 and len(SENT) == 1 and SENT[0][0] == "x@example.com")
    check("2b NJ listed first", SENT[0][3].index("T nj1") < SENT[0][3].index("T a"))
    check("2c subject counts", SENT[0][1].startswith("2 new petitions"))
    rc = digest.main(args + ["--today", "2026-11-30"])
    check("2d no repeat", len(SENT) == 1 and "mode=nothing-new" in (Path(d) / "beat").read_text())
    # a new item next day goes out alone
    st = json.loads((Path(d) / "state.json").read_text())
    st["items"].update(dict([item("b", "2026-12-01")]))
    (Path(d) / "state.json").write_text(json.dumps(st))
    digest.main(args + ["--today", "2026-12-01"])
    check("2e only the new item", len(SENT) == 2 and SENT[1][1].startswith("1 new petition to sign"))

# 3. send_ok false or --no-send: staged with reason
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("a", "2026-11-30")], dict(GRANT, send_ok=False))
    SENT.clear()
    digest.main(args + ["--today", "2026-11-30"])
    rec = json.loads((Path(d) / "out" / "2026-11-30.json").read_text())
    check("3a send_ok false stages", SENT == [] and rec["why_staged"] == "send_ok-not-true")
    check("3c send_ok false writes no heartbeat", not (Path(d) / "beat").exists())
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("a", "2026-11-30")])
    (Path(d) / "cfg.json").write_text("{not json")
    rc = digest.main(args + ["--today", "2026-11-30"])
    check("3d broken config: failed beat", rc == 1 and "status: failed" in (Path(d) / "beat").read_text())
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("a", "2026-11-30")], GRANT)
    digest.main(args + ["--today", "2026-11-30", "--no-send"])
    check("3b --no-send stages", SENT == [])

# 4. weekly cadence: not due midweek, due on the weekday, items accumulate
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("a", "2026-11-30")], dict(GRANT, cadence="weekly", weekday="Sun"))
    SENT.clear()
    digest.main(args + ["--today", "2026-12-02"])  # Wed
    check("4a weekly not due Wed", SENT == [] and "mode=not-due" in (Path(d) / "beat").read_text())
    digest.main(args + ["--today", "2026-12-06"])  # Sun
    check("4b weekly due Sun", len(SENT) == 1)

# 5. send failure: beat failed, cursor not advanced, rc 1
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("a", "2026-11-30")], GRANT)
    def boom(*a):
        raise RuntimeError("network down")
    digest.SENDERS["gmail-hub"], keep = boom, digest.SENDERS["gmail-hub"]
    rc = digest.main(args + ["--today", "2026-11-30"])
    digest.SENDERS["gmail-hub"] = keep
    cur = json.loads((Path(d) / "cursor.json").read_text())
    check("5a failed beat and rc", rc == 1 and "status: failed" in (Path(d) / "beat").read_text())
    check("5b cursor unchanged", "a" not in cur["sent"])

# 6. bad config values refuse to send
for bad, why in [({"send_ok": True, "sender": "gmail-hub", "cadence": "daily"}, "no-recipient"),
                 (dict(GRANT, sender="smtp"), "sender-unknown:smtp"),
                 (dict(GRANT, cadence="hourly"), "cadence-invalid")]:
    check(f"6 refuses {why}", digest.sendable(bad) == (False, why))

# 7. more than MAX_ITEMS: capped with a page link
its = [item(f"u{i:02d}", "2026-11-30") for i in range(20)]
s, h, t = digest.render([v for _, v in its], digest.date(2026, 11, 30))
check("7 cap and page link", "Plus 5 more" in t and digest.PAGE_URL in h)

# 9. backlog_per_digest: weekly emails carry unsent older petitions, never repeating
with tempfile.TemporaryDirectory() as d:
    its = [item(f"o{i}", posted=f"2026-0{1 + i % 9}-01") for i in range(6)]
    its[0][1]["note"] = "3 days left"
    args = setup(d, its, dict(GRANT, backlog_per_digest=2))
    SENT.clear()
    digest.main(args + ["--today", "2026-11-30"])
    check("9a backlog sends with no new items", len(SENT) == 1 and SENT[0][1].startswith("2 petitions to sign this week"))
    first = __import__("re").search(r"T (o\d)", SENT[0][3])[1]
    check("9b closing-soon first", first == "o0")
    digest.main(args + ["--today", "2026-12-01"])
    digest.main(args + ["--today", "2026-12-02"])
    digest.main(args + ["--today", "2026-12-03"])
    urls = [u for s in SENT for u in __import__("re").findall(r"T (o\d)", s[3])]
    check("9c no backlog repeats, pool drains", sorted(urls) == [f"o{i}" for i in range(6)] and len(SENT) == 3)
    check("9d drained pool -> nothing-new", "mode=nothing-new" in (Path(d) / "beat").read_text())
    # backlog default 0: strict new-only
with tempfile.TemporaryDirectory() as d:
    args = setup(d, [item("o1", posted="2026-01-01")], GRANT)
    SENT.clear()
    digest.main(args + ["--today", "2026-11-30"])
    check("9e default is strict new-only", SENT == [])

# 8. repo hygiene: no personal address in the code
src = (Path(__file__).resolve().parent / "digest.py").read_text()
check("8 no gmail address in code", "@gmail.com" not in src)

print(f"\n{'FAILED ' + str(len(FAILS)) if FAILS else 'all passed'}")
sys.exit(1 if FAILS else 0)
