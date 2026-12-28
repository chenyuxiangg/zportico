import sqlite3

con = sqlite3.connect("file:/opt/zportico/data/api_v1.db?mode=ro", uri=True, timeout=5)
sid = "sess_94350232864e4026"

print("=== 各轮次收尾情况 ===")
for r in con.execute(
    "SELECT turn_id,"
    " SUM(type='turn.end') ends,"
    " SUM(type='turn.cancelled') cancels,"
    " COUNT(*) n, MAX(created_at) last"
    " FROM session_events WHERE session_id=? GROUP BY turn_id ORDER BY last DESC LIMIT 5",
    (sid,),
):
    print(r)

print("=== 最近 12 条事件 ===")
for r in con.execute(
    "SELECT stream_seq, type, turn_id, created_at FROM session_events"
    " WHERE session_id=? ORDER BY stream_seq DESC LIMIT 12",
    (sid,),
):
    print(r)

print("=== 会话记录 ===")
cols = [c[1] for c in con.execute("PRAGMA table_info(sessions)")]
row = con.execute(
    "SELECT id, worktree_status, updated_at, archived_at FROM sessions WHERE id=?", (sid,)
).fetchone()
print(row)

print("=== messages 尾部 ===")
for r in con.execute(
    "SELECT id, role, substr(content,1,60), created_at FROM messages"
    " WHERE session_id=? ORDER BY rowid DESC LIMIT 3",
    (sid,),
):
    print(r)
