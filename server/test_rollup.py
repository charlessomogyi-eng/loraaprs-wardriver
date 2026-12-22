"""Tests for rollup.py. Run: python3 server/test_rollup.py"""
import os, sqlite3, sys, tempfile
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
d = tempfile.mkdtemp(); p = os.environ["WARDRIVER_DB"] = os.path.join(d, "p.db")
import listener as L, rollup as R
db = L.open_db(p); now = datetime.now(timezone.utc)
def put(line, **ago): L.store(db, L.parse_tnc2(line), now=now - timedelta(**ago)); db.commit()
q = lambda s: sqlite3.connect(R.ROLLUP_DB).execute(s).fetchall()
HERE_, FAR = "!4525.00N/10030.00W>", "!5500.00N/10030.00W>"
put("W1GATE-10>APLRG1,TCPIP*,qAC,T2:!4525.00N/10030.00W&", days=3)
put(f"N0A-9>APLRT1,qAR,W1GATE-10:{HERE_}", days=2)
put(f"N0A-9>APLRT1,K1D-1*,qAR,W1GATE-10:{HERE_}", minutes=9)
put(f"N0A-9>APLRT1,qAR,W1GATE-10:{HERE_}", minutes=8)
put(f"N0A-9>APLRT1,qAR,W1GATE-10:{FAR}", minutes=7)                       # 1000 km from the iGate: ignored
R.CHUNK = 2                                                             # more than one chunk
assert R.catch_up(p) == 5 and R.catch_up(p) == 0
assert q("SELECT SUM(n), SUM(direct) FROM hits") == [(3, 2)], q("SELECT * FROM hits")
assert q("SELECT src FROM stations ORDER BY src") == [("N0A-9",), ("W1GATE-10",)]
put(f"N0A-9>APLRT1,qAR,W1GATE-10:{HERE_}", minutes=1)
assert R.catch_up(p) == 1 and q("SELECT SUM(n), SUM(direct) FROM hits") == [(4, 3)]            # only the new one is added
days = q("SELECT day, packets, stations FROM daily ORDER BY day")
assert len(days) == 2 and days[0] == ((now - timedelta(days=2)).strftime("%Y-%m-%d"), 1, 1) and days[1][1] == 0, days
db.execute("DELETE FROM packets"); db.commit()                            # a fresh packet database starts numbering again
put(f"N0B-9>APLRT1,qAR,W1GATE-10:{HERE_}", minutes=1)
assert R.catch_up(p) == 1 and ("N0B-9",) in q("SELECT src FROM stations")
assert R.positions(["W1GATE-10", "NOPE"]) == {"W1GATE-10": (45.41667, -100.5)}
print("all rollup tests passed")
