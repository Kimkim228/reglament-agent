"""Чистка базы стенда перед записью видео: диалоги, обращения, разъяснения и журнал удаляются,
регламенты, пункты и эмбеддинги остаются. Нумерация обращений продолжается (AUTOINCREMENT),
входящие письма остаются без привязки, чтобы старые письма ящика не обрабатывались повторно."""
import sqlite3
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "/data/var/app.sqlite3"
c = sqlite3.connect(path)
before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
          for t in ("faq", "conversations", "messages", "tickets", "emails", "llm_calls", "queries", "documents", "chunks")}
with c:
    c.execute("DELETE FROM faq")
    c.execute("DELETE FROM messages")
    c.execute("DELETE FROM conversations")
    c.execute("DELETE FROM tickets")
    c.execute("DELETE FROM emails WHERE direction = 'out'")
    c.execute("UPDATE emails SET ticket_id = NULL")
    c.execute("DELETE FROM llm_calls")
    c.execute("DELETE FROM queries")
after = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
seq = dict(c.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
print("было:", before)
print("стало:", after)
print("следующее обращение после №", seq.get("tickets"))
