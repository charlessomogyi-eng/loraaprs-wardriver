"""An iGate with the sender's own callsign counts only near its position. Run: python3 server/test_own_igate.py"""
import os, sys, tempfile
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
d = tempfile.mkdtemp(); dbp = os.path.join(d, "p.db")
os.environ.update(WARDRIVER_DB=dbp, ROLLUP_DB=os.path.join(d, "r.db"), USAGE_DB=os.path.join(d, "u.db"), OPS_DB=os.path.join(d, "o.db"))
import listener as L, api as A

db = L.open_db(dbp); now = datetime.now(timezone.utc)


def store(line, minutes_ago):
    L.store(db, L.parse_tnc2(line), now=now - timedelta(minutes=minutes_ago))


near, far, farther = "!4526.00N/10030.00W>", "!4540.00N/10030.00W>", "!4545.00N/10030.00W>"   # about 2, 28 and 37 km from the iGates
store("N0CALL-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&", 300)
store("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&", 300)
store(f"N0CALL-8>APLRT1,WIDE1-1,qAR,N0CALL-10:{near}", 100)          # own iGate, near it: counts
store(f"N0CALL-8>APLRT1,WIDE1-1,qAR,N0CALL-10:{near}", 99)           # twice, so it can set a reach
store(f"N0CALL-8>APLRT1,WIDE1-1,qAR,N0CALL-10:{far}", 90)            # own iGate, far from where it says it is: does not
store(f"N0CALL-8>APLRT1,K1DIG-10*,qAR,N0CALL-10:{farther}", 80)      # through a digipeater: counts
store(f"N0OTHER-8>APLRT1,WIDE1-1,qAR,W1GATE-10:{far}", 70)           # someone else's iGate: counts
db.commit()

tiles = lambda lat_min: A.tile16(45 + lat_min / 60, -100.5)
cov = A.compute_coverage(7)
got = {(cov["tiles"][i], cov["tiles"][i + 1]) for i in range(0, len(cov["tiles"]), 6)}
assert got == {tiles(26), tiles(40), tiles(45)}, got
far_row = [cov["tiles"][i + 2:i + 4] for i in range(0, len(cov["tiles"]), 6) if (cov["tiles"][i], cov["tiles"][i + 1]) == tiles(40)][0]
assert list(far_row) == [1, 1], far_row                              # only the other station, through the other iGate
board = A.compute_board(7)
mine = [r for r in board["all"]["explorer"] if r["call"] == "N0CALL-8"][0]
assert mine["squares"] == 2, mine
reach = [r for r in board["all"]["reach"] if r["call"] == "N0CALL-8"]
assert reach and reach[0]["reach_km"] < 10, reach
print("own iGate tests passed")
