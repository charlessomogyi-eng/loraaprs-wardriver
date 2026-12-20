"""Tests for listener.py. Run: python3 server/test_listener.py"""
import os, socket, sqlite3, subprocess, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import listener as L

# q construct and iGate
p = L.parse_tnc2("N0CALL-8>APLRT1,WIDE1-1,WIDE2-1,qAR,W1GATE-10:!4903.50N/07201.75W>hi")
assert (p["src"], p["dst"], p["path"], p["q"], p["igate"]) == ("N0CALL-8", "APLRT1", ["WIDE1-1", "WIDE2-1"], "qAR", "W1GATE-10")
p = L.parse_tnc2("N0CALL-8>APLRT1,TCPIP*,qAC,T2TEST:>status")
assert p["q"] == "qAC" and p["path"] == ["TCPIP*"]
assert L.parse_tnc2("garbage") is None

# positions: APRS spec examples, not real stations
near = lambda a, b: abs(a - b) < 1e-4
la, lo = L.parse_position("!4903.50N/07201.75W-Test"); assert near(la, 49.058333) and near(lo, -72.029167)
la, lo = L.parse_position("@092345z4903.50N/07201.75W>"); assert near(la, 49.058333)
la, lo = L.parse_position("=/5L!!<*e7>7P["); assert near(la, 49.5) and near(lo, -72.75)
assert L.parse_position(":N0CALL   :msg") is None

# end to end against a fake APRS-IS server
lines = [
    "# aprsc 2.1 test",
    "# logresp T2TEST unverified, server T2FAKE",
    "N0CALL-8>APLRT1,WIDE1-1,qAR,W1GATE-10:=/5L!!<*e7>7P[",
    "N0CALL-9>APLRT1,TCPIP*,qAC,T2TEST:>internet only",
    "# keepalive",
]
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1); port = srv.getsockname()[1]
login = []
def serve():
    c, _ = srv.accept()
    login.append(c.recv(200).decode())
    for l in lines:
        c.sendall((l + "\r\n").encode())
    time.sleep(1.5); c.close()
threading.Thread(target=serve, daemon=True).start()
d = tempfile.mkdtemp(); db = os.path.join(d, "t.db")
env = dict(os.environ, APRSIS_LOGIN="N0TEST", APRSIS_SERVER="127.0.0.1", APRSIS_PORT=str(port), WARDRIVER_DB=db)
proc = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(__file__), "listener.py")], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
time.sleep(3); proc.terminate(); out = proc.communicate()[0].decode()
assert login and login[0].startswith("user N0TEST pass -1 vers ") and "filter u/APL*" in login[0], login
rows = sqlite3.connect(db).execute("SELECT src, q, igate, rf, round(lat,3), round(lon,3) FROM packets ORDER BY id").fetchall()
assert rows == [("N0CALL-8", "qAR", "W1GATE-10", 1, 49.5, -72.75), ("N0CALL-9", "qAC", "T2TEST", 0, None, None)], rows
st = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "listener.py"), "--stats"], env=env, capture_output=True, text=True).stdout
assert "2 packets" in st and "1 heard on RF" in st, st
# refuses to run without a login
r = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "listener.py")], env=dict(env, APRSIS_LOGIN="N0CALL"), capture_output=True, text=True)
assert r.returncode != 0
# pruning keeps recent packets, drops old ones
pdb = L.open_db(os.path.join(d, "p.db"))
from datetime import datetime, timezone, timedelta
pk = L.parse_tnc2("N0CALL-8>APLRT1,qAR,W1GATE-10:>x")
L.store(pdb, pk, now=datetime.now(timezone.utc) - timedelta(days=40))
L.store(pdb, pk, now=datetime.now(timezone.utc) - timedelta(days=1))
assert L.prune(pdb, 30) == 1 and pdb.execute("SELECT COUNT(*) FROM packets").fetchone()[0] == 1
assert "database size" in st
print("all listener tests passed")
