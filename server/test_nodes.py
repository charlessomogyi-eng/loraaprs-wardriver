"""The node list for the RF planner. Run: python3 server/test_nodes.py"""
import os, sys, tempfile
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
d = tempfile.mkdtemp(); dbp = os.path.join(d, "p.db")
os.environ.update(WARDRIVER_DB=dbp, ROLLUP_DB=os.path.join(d, "r.db"), USAGE_DB=os.path.join(d, "u.db"), OPS_DB=os.path.join(d, "o.db"))
import listener as L, rollup

db = L.open_db(dbp); now = datetime.now(timezone.utc)


def store(line, minutes_ago=10):
    L.store(db, L.parse_tnc2(line), now=now - timedelta(minutes=minutes_ago))
    db.commit()


store("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&")          # iGate firmware
store("W1DIGI-1>APLG01,TCPIP*,qAC,T2TEST:!4526.00N/10031.00W#")           # digipeater firmware
store("W1CAR-9>APLRT1,WIDE1-1,qAR,W1GATE-10:!4527.00N/10032.00W>")        # a tracker is not a node
store("W1OLD-10>APLRG1,TCPIP*,qAC,T2TEST:!4528.00N/10033.00W&", 60 * 24 * 20)
rollup.catch_up(dbp)                                                      # first run: filled from what is kept
got = {n["call"]: n["type"] for n in rollup.node_list()}
assert got == {"W1GATE-10": "igate", "W1DIGI-1": "digi"}, got
store("W2GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4529.00N/10034.00W&")          # arrives later
store("W3HOME-10>APRS,TCPIP*,qAC,T2TEST:!4530.00N/10035.00W&")            # unknown firmware ...
store("W1CAR-9>APLRT1,qAR,W3HOME-10:!4527.00N/10032.00W>")                # ... but it heard LoRa on the air
rollup.catch_up(dbp)
got = {n["call"]: n["type"] for n in rollup.node_list()}
assert got == {"W1GATE-10": "igate", "W2GATE-10": "igate", "W3HOME-10": "igate", "W1DIGI-1": "digi"}, got
import api
code, body = api.nodes()
assert code == 200 and len(body["nodes"]) == 4 and body["days"] == 7, body
print("node list tests passed")
