"""Offline check of the "no posts read" dashboard warning: python test_feed.py"""
import json
import urllib.request
from datetime import datetime

import webview as w

at = lambda h, m, day=30: datetime(2026, 12, day, h, m, tzinfo=w.ET).timestamp()


def setup(started, **feed):
    w._FEED.update(watch=True, started=started, contact=0.0, last_read=0.0, running=True, seconds=30, **feed)


setup(at(9, 30))
w.note_feed({"lastRead": at(12, 23) * 1000, "running": True, "seconds": 30}, at(12, 24))
assert w.feed_warning(at(12, 25)) == ""
w.note_feed({"lastRead": at(12, 23) * 1000, "running": True, "seconds": 30}, at(12, 27))
msg = w.feed_warning(at(12, 27))
assert msg.startswith("No posts read since 12:23 PM ET. X may be blank"), msg
assert "not responding" in w.feed_warning(at(12, 40))
w.note_feed({"lastRead": at(12, 23) * 1000, "running": False}, at(12, 40))
assert "press Start" in w.feed_warning(at(12, 40))
assert w.feed_warning(at(16, 0)) == "" and w.feed_warning(at(8, 59, 31)) == ""      # outside hours
assert w.feed_warning(at(9, 1, 31)) == "" and "on Dec 30" in w.feed_warning(at(9, 5, 31))  # next morning
assert w.feed_warning(at(12, 0, 26)) == ""                                           # Saturday
w.note_feed({"lastRead": at(12, 41) * 1000}, at(12, 41))
assert w.feed_warning(at(12, 42)) == ""                                              # recovered
setup(at(10, 0))
assert w.feed_warning(at(10, 2)) == "" and "yet" in w.feed_warning(at(10, 5))
for bad in (None, [], "x", {"lastRead": "x", "seconds": None}):
    w.note_feed(bad, at(10, 5))
setup(at(10, 0)); w._FEED["watch"] = False
assert w.feed_warning(at(12, 0)) == ""

# Over HTTP: a heartbeat with no posts is accepted, and old clients without "feed" still work.
got = []
w.set_ingest_handler(lambda p: got.append(p) or {"accepted": len(p)}, watch_feed=True)
srv = w.serve(0)
port = srv.server_address[1]
w._local_hosts = lambda _p: {f"127.0.0.1:{port}"}


def call(path, body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", None if body is None else json.dumps(body).encode())
    return json.load(urllib.request.urlopen(req, timeout=5))


assert call("/api/ingest", {"posts": [], "feed": {"lastRead": 1000, "running": True, "seconds": 30}}) == {"accepted": 0}
assert w._FEED["last_read"] == 1.0
assert call("/api/ingest", {"posts": [{"id": "1"}]}) == {"accepted": 1}
assert "feed_warning" in call("/api/table")
print("feed warning: all checks passed")
