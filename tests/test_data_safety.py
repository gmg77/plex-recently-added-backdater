"""
Data-safety checks: quitting while busy, saving the original dates, switching
databases, and dates stored as text. Uses throwaway fake databases and a stock
sqlite3 binary standing in for Plex SQLite; no Plex needed.

Run from the repo root:  python tests/test_data_safety.py [path/to/sqlite3]
"""
import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SRC_SQLITE = sys.argv[1] if len(sys.argv) > 1 else shutil.which("sqlite3")
if not SRC_SQLITE:
    sys.exit("Needs a stock sqlite3 command-line binary (stands in for 'Plex SQLite'): "
             "pass its path as the first argument or put it on PATH.")
import plex_backdate_webapp as app  # noqa: E402

work = Path(tempfile.mkdtemp(prefix="backdater-data-"))
plex_sqlite = work / ("Plex SQLite.exe" if os.name == "nt" else "Plex SQLite")
shutil.copy(SRC_SQLITE, plex_sqlite)
app.LAST_OP_PATH = work / "state" / "last_op.json"
app.check_plex_status = lambda p: {"running": False, "wal_present": False, "wal_bytes": 0, "detail": ""}
T0 = 1_700_000_000
DAY = 86400
TEXT = "2021-03-14 10:00:00"

results = []
def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))

def make_db(name, rows):
    path = work / name
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, parent_id INTEGER, "
              "metadata_type INTEGER, title TEXT, added_at INTEGER)")
    c.executemany("INSERT INTO metadata_items VALUES (?,?,?,?,?)", rows)
    c.commit()
    c.close()
    return path

def dates(path):
    c = sqlite3.connect(path)
    try:
        return dict(c.execute("SELECT id, added_at FROM metadata_items"))
    finally:
        c.close()

class App:
    def __init__(self, db):
        self.state = app.AppState(str(db), str(plex_sqlite))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(self.state))
        self.state.server = self.server
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        try:
            c.request(method, path, json.dumps(body) if body is not None else None,
                      {"X-Session-Token": self.state.session_token})
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def send(self, path, ids, direction, **extra):
        return self.req("POST", path, {"item_ids": ids, "direction": direction, "shift_days": 1,
                                       "confirmed_stopped": True, **extra})

db_a = make_db("a.db", [(1, None, 1, "Movie in A", T0), (2, None, 1, "Other in A", T0)])
db_b = make_db("b.db", [(1, None, 1, "Unrelated movie in B", T0 + 5)])

# --- 1. Quitting while busy ---------------------------------------------------------
a = App(db_a)
real_shift = app.apply_shift
entered, release = threading.Event(), threading.Event()
def slow_shift(*args):
    entered.set()
    release.wait(20)
    return real_shift(*args)
app.apply_shift = slow_shift
answers = []
writer = threading.Thread(target=lambda: answers.append(a.send("/api/apply", [1], "back")))
writer.start()
entered.wait(10)
st, r = a.req("POST", "/api/shutdown", {})
check("Q1 quit refused while a write is running", st == 409 and a.thread.is_alive(), (st, r))
waiter = threading.Thread(target=app.wait_for_writes, args=(a.state,), daemon=True)
waiter.start()  # what Ctrl+C does
time.sleep(0.3)
check("Q2 Ctrl+C waits for the write", waiter.is_alive())
release.set()
writer.join(20)
waiter.join(5)
app.apply_shift = real_shift
check("Q3 the write finished, with undo info saved, before Ctrl+C went on",
      answers[0][0] == 200 and not waiter.is_alive() and dates(db_a)[1] == T0 - DAY
      and app.load_last_op()["item_ids"] == [1], answers)
st, _ = a.send("/api/apply", [1], "back")
check("Q4 nothing new can start while quitting", st == 409 and dates(db_a)[1] == T0 - DAY, st)
a.state.write_lock.release()
st, _ = a.req("POST", "/api/shutdown", {})
a.thread.join(5)
check("Q5 quit works when idle, and Ctrl+C afterwards does not hang",
      st == 200 and not a.thread.is_alive() and app.wait_for_writes(a.state) is None)
a.server.server_close()

seen = []
real_replace = os.replace
def spy(src, dst):
    seen.append((Path(src).name.endswith(".partial"), Path(dst).exists()))
    real_replace(src, dst)
app.os.replace = spy
info = app.create_db_backup(db_a)
app.os.replace = real_replace
check("Q6 backup only gets its real name once complete",
      seen == [(True, False)] and dates(Path(info["backup_path"])) == dates(db_a)
      and not list(work.glob("*.partial")), seen)

# --- 2. Original dates must be saved first --------------------------------------------
a = App(db_a)
before, good_path, good_op = dates(db_a), app.LAST_OP_PATH, a.state.last_op
blocker = work / "blocker"
blocker.write_text("a file where a folder is needed")
app.LAST_OP_PATH = blocker / "last_op.json"
st, r = a.send("/api/apply", [2], "now")
app.LAST_OP_PATH = good_path
check("U1 set to current date refused if the original dates cannot be saved",
      st == 500 and dates(db_a) == before and "Nothing was changed" in r["error"], (st, r))
check("U2 the earlier change can still be undone", good_op and a.state.last_op == good_op)

# --- 3. Switching databases -------------------------------------------------------------
a.req("POST", "/api/backup", {})
st, s = a.req("GET", "/api/status")
check("D1 backup and undo shown for their own database", s["last_backup"] and s["last_op"])
st, s = a.req("POST", "/api/config", {"db_path": str(db_b)})
check("D2 neither carries over to another database", s["last_backup"] is None and s["last_op"] is None, s)
got = [a.send(path, [1], "forward", db_path=str(db_a))[0] for path in ("/api/preview", "/api/apply")]
check("D3 a request built from the old database is refused", got == [409, 409] and dates(db_b)[1] == T0 + 5, got)
st, r = a.send("/api/apply", [1], "back", db_path=str(db_b))
check("D4 a request for the current database works", st == 200 and dates(db_b)[1] == T0 + 5 - DAY, r)
st, s = a.req("POST", "/api/config", {"db_path": str(db_a)})
check("D5 backup status returns when switching back", s["last_backup"] is not None)

# --- 4. Dates stored as text ----------------------------------------------------------------
db_t = make_db("t.db", [
    (1, None, 1, "Text movie", TEXT), (2, None, 1, "Normal movie", T0),
    (3, None, 2, "Show", T0 - DAY), (4, 3, 3, "Season", T0 - DAY), (5, 4, 4, "Text episode", TEXT),
    (6, None, 9, "Album", T0 - 2 * DAY), (7, 6, 10, "Text track", TEXT), (8, None, 1, "No date", None)])
a.req("POST", "/api/config", {"db_path": str(db_t)})
before = dates(db_t)
st, d = a.req("GET", "/api/items?limit=0")
items = {i["id"]: i for i in d.get("items", [])}
check("T1 list loads, shows the text date, and does not rank it as newest",
      st == 200 and items[1]["added_at_fmt"] == TEXT and [i["id"] for i in d["items"]][:3] == [2, 3, 6], d)
got = [a.send(path, [i], way)[0] for path in ("/api/preview", "/api/apply") for i in (1, 3, 6)
       for way in ("back", "forward", "now")]
check("T2 every change touching a text date is refused, also when it is nested",
      set(got) == {400} and dates(db_t) == before, got)
app.apply_shift(plex_sqlite, db_t, [1, 2], DAY)
check("T3 even a direct write skips text dates", dates(db_t)[1] == TEXT and dates(db_t)[2] == T0 - DAY)
st, r = a.send("/api/apply", [2, 8], "back")
check("T4 normal and missing dates still work", st == 200 and r["verified"] and dates(db_t)[2] == T0 - 2 * DAY, r)

a.server.shutdown()
a.server.server_close()
failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if failed else 0)
