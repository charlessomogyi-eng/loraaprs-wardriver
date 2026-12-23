import os
import sqlite3
import tempfile

import backup

with tempfile.TemporaryDirectory() as d:
    live = sqlite3.connect(os.path.join(d, "packets.db"))
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE t(x)")
    live.execute("INSERT INTO t VALUES (1)")
    live.commit()
    live.execute("INSERT INTO t VALUES (2)")          # a write still in progress
    assert backup.run(d) == 0
    c = sqlite3.connect(os.path.join(d, "backup", "packets.db"))
    assert c.execute("SELECT x FROM t").fetchall() == [(1,)]
    c.close()
    live.commit()
    live.close()
    with open(os.path.join(d, "usage.db"), "wb") as f:  # a broken database is reported, the rest still copied
        f.write(b"not a database" * 100)
    assert backup.run(d) == 1
    assert sorted(os.listdir(os.path.join(d, "backup"))) == ["packets.db"]
    c = sqlite3.connect(os.path.join(d, "backup", "packets.db"))
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    c.close()
print("ok")
