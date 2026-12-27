import os, sys
sys.path.insert(0, os.getcwd())
from shop import db
con_path = db.path()
db.start()
con = db.connect()
with con:
    con.executemany("INSERT INTO bookings (room, day, hour, user_id) VALUES (?, ?, ?, ?)",
                    [("Lab", "2026-12-01", 10, 2), ("Lab", "2026-12-01", 10, 3), ("Studio", "2026-12-01", 9, 2), ("Lab", "2026-12-02", 14, 3), ("Lab", "2026-12-02", 14, 2)])
con.close()
