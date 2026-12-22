"""Tests for signals.py and the signal values in /v1/heard, against a small stand-in for an IS2 server.
It is written from the published protocol; it is not aprsc itself. Run: python3 server/test_signals.py"""
import os, socket, struct, sys, tempfile, threading, time
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
d = tempfile.mkdtemp()
os.environ.update(WARDRIVER_DB=os.path.join(d, "p.db"), USAGE_DB=os.path.join(d, "u.db"), OPS_DB=os.path.join(d, "ops.db"))
import listener as L, rollup, signals as S, api as A

# the small Protocol Buffers part
assert S.varint(300) == b"\xac\x02" and list(S.fields(S.field(1, 300) + S.field(3, "ab"))) == [(1, 300), (3, b"ab")]
assert list(S.fields(bytes([21 << 3 & 127 | 5 | 128, 1]) + struct.pack("<f", -97.5))) == [(21, -97.5)]
for bad in (b"\x0a\x05ab", b"\x08", b"\x08" + b"\xff" * 12, b"\x0b"):
    try: list(S.fields(bad)); assert False, bad
    except ValueError: pass
PK = "N0CALL-8>APRT,WIDE1-1,qAR,W1GATE-10:=/abcdefgh>x"
assert S.parse(PK, -97.5, 8.25) == ("N0CALL-8", "W1GATE-10", 1, -97.5, 8.2, "=/abcdefgh>x")
assert S.parse(PK.replace("WIDE1-1", "K1DIG-1*"), -97, None)[2] == 0                 # the digipeater's signal, not the station's
assert S.parse(PK, None, 1) is None and S.parse(PK, 500, 1) is None and S.parse(PK.replace("qAR", "qAC"), -90, 1) is None


def packet(line, rssi=None, snr=None):
    b = S.field(1, 2) + S.field(2, line)
    if rssi is not None: b += S.varint(21 << 3 | 5) + struct.pack("<f", rssi)
    if snr is not None: b += S.varint(22 << 3 | 5) + struct.pack("<f", snr)
    return S.field(25, b)


def msg(kind, body):
    m = S.field(1, kind) + body
    return b"\x02\x00" + struct.pack(">H", len(m)) + m + b"\x03"


seen = {}


def server(sock, is2):
    c, _ = sock.accept(); f = c.makefile("rb")
    c.sendall(b"# aprsc test\r\n")
    seen["hello"], seen["login"] = f.readline(), f.readline()
    if not is2:
        c.sendall(b"# logresp N0CALL-W2 unverified, server TEST\r\n"); c.close(); return
    c.sendall(b"#is2 hello v=1\r\n" + msg(2, S.field(21, S.field(1, "TEST"))))

    def read():
        h = f.read(4); b = f.read(struct.unpack(">H", h[2:])[0] + 1); assert b[-1] == 3
        return dict(S.fields(b[:-1]))
    seen["request"] = dict(S.fields(read()[22]))
    c.sendall(msg(4, S.field(23, S.field(1, 1))))
    seen["filter"] = dict(S.fields(read()[26]))
    c.sendall(msg(7, S.field(26, S.field(1, 3) + S.field(2, 1) + S.field(3, "u/APL*"))))
    c.sendall(msg(5, S.field(24, S.field(1, 1) + S.field(2, 7) + S.field(3, b"xy"))))
    seen["pong"] = dict(S.fields(read()[24]))
    two = msg(6, packet(PK, -97.5, 8.25) + packet("N0CALL-8>APRT,qAR,W2GATE-10:=/bbbbbbbb>y"))     # the second has no signal value
    c.sendall(two[:9]); time.sleep(0.1); c.sendall(two[9:])                                      # a frame split over two reads
    c.sendall(msg(6, packet("N0CALL-8>APRT,qAR,W9GATE-10:=/cccccccc>z", -120, -15)))
    c.close()


def serve(is2):
    s = socket.create_server(("127.0.0.1", 0)); S.HOST, S.PORT = s.getsockname()
    threading.Thread(target=server, args=(s, is2), daemon=True).start()


serve(False)
try: S.session("N0CALL-W2", "u/APL*", 30); assert False
except S.NotOffered: pass
serve(True)
try: S.session("N0CALL-W2", "u/APL*", 30); assert False
except OSError as e: assert "closed" in str(e), e
assert seen["hello"] == b"#is2 hello v=1\r\n" and b"pass -1" in seen["login"], seen
assert seen["request"][1] == b"N0CALL-W2" and seen["filter"][3] == b"u/APL*" and seen["filter"][1] == 2, seen
assert seen["pong"] == {1: 2, 2: 7, 3: b"xy"}, seen
rows = S.lookup("N0CALL-8", time.time() - 60, time.time() + 60)
assert [(r[1], r[2], r[3], r[4]) for r in rows] == [("W1GATE-10", 1, -97.5, 8.2), ("W9GATE-10", 1, -120, -15)], rows

import sqlite3
logged = [r[0] for r in sqlite3.connect(os.environ["OPS_DB"]).execute("SELECT msg FROM events WHERE src='signals'")]
assert "filter active: u/APL*" in logged, logged

# joined to the packets of the ordinary feed
db = L.open_db(os.environ["WARDRIVER_DB"]); now = datetime.now(timezone.utc)
L.store(db, L.parse_tnc2("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&"), now=now - timedelta(minutes=5))
L.store(db, L.parse_tnc2(PK), now=now - timedelta(seconds=2))
L.store(db, L.parse_tnc2("N0CALL-8>APRT,K1DIG-1*,qAR,W1GATE-10:=/bbbbbbbb>y"), now=now - timedelta(seconds=1)); db.commit()
rollup.catch_up(os.environ["WARDRIVER_DB"])
code, r = A.heard({"call": ["n0call-8"]})
by = {p["info"]: p for p in r["packets"]}
assert code == 200 and len(r["packets"]) == 3, r
assert by["=/abcdefgh>x"]["rssi"] == -97.5 and by["=/abcdefgh>x"]["direct"] is True and "path" not in by["=/abcdefgh>x"], r
assert "rssi" not in by["=/bbbbbbbb>y"] and by["=/bbbbbbbb>y"]["direct"] is False, r
assert by["=/cccccccc>z"]["igate"] == "W9GATE-10" and by["=/cccccccc>z"]["rf"] == 1, "a hearing only the second feed saw"
assert r["igates"] == {"W1GATE-10": (45.41667, -100.5)}, r["igates"]
S.SIGNALS_DB = os.path.join(d, "none.db"); rollup.ROLLUP_DB = os.path.join(d, "none2.db")
code, r = A.heard({"call": ["n0call-8"]})
assert code == 200 and len(r["packets"]) == 2 and r["igates"] == {}, "works without either extra file"
print("all signal tests passed")
