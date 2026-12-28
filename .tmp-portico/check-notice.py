import sqlite3

con = sqlite3.connect("file:/opt/zportico/data/api_v1.db?mode=ro", uri=True, timeout=5)
cols = [c[1] for c in con.execute("PRAGMA table_info(messages)")]
print("messages cols:", cols)
rows = con.execute(
    "SELECT * FROM messages WHERE session_id=? ORDER BY rowid DESC LIMIT 2",
    ("sess_94350232864e4026",),
).fetchall()
for r in rows:
    print(str(r)[:400])
print("=== 是否含中断说明 ===")
n = con.execute(
    "SELECT COUNT(*) FROM messages WHERE session_id=? AND CAST(COALESCE("
    + ",".join(cols) + ") AS TEXT) LIKE '%服务端重启，这一轮被中断%'",
    ("sess_94350232864e4026",),
).fetchone()
print("count:", n)
