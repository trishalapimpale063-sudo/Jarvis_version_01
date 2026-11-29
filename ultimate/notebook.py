"""Local notebook and in-app reminders. Separate from conversation and skills."""
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import sqlite3
import time

PATH = Path(__file__).resolve().parents[1] / "memory" / "ultimate_notes.sqlite3"
KINDS = ("Note", "To-do", "Reminder")
ALERT_BATCH = 8


class Notebook:
    def __init__(self, path=None):
        self.path = path or PATH

    @contextmanager
    def _db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=.25)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute('''CREATE TABLE IF NOT EXISTS entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, title TEXT NOT NULL,
                    body TEXT NOT NULL, category TEXT NOT NULL, done INTEGER NOT NULL, due REAL,
                    alerted INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
                    updated REAL NOT NULL)''')
                db.execute("""CREATE INDEX IF NOT EXISTS reminder_schedule ON entries(alerted, due)
                    WHERE kind='Reminder' AND done=0""")
                yield db
        finally:
            db.close()

    def items(self, query=""):
        query = query[:100].strip()
        with self._db() as db:
            return [dict(row) for row in db.execute('''SELECT * FROM entries WHERE
                instr(lower(title || ' ' || body || ' ' || category), lower(?)) > 0
                ORDER BY done, updated DESC LIMIT 150''', (query,))]

    def save(self, *, kind, title, body="", category="", done=False, due=None, id=None, revision=None):
        title, body, category = title.strip(), body.strip(), category.strip()
        if kind not in KINDS or not title or len(title) > 100 or len(body) > 6000 or len(category) > 50:
            raise ValueError("Enter a title up to 100 characters, with optional category and note.")
        if kind == "Reminder" and (due is None or due <= 0):
            raise ValueError("Choose a date and time for the reminder.")
        due = due if kind == "Reminder" else None
        with self._db() as db:
            if id is None:
                return db.execute('''INSERT INTO entries(kind,title,body,category,done,due,updated)
                    VALUES(?,?,?,?,?,?,?)''', (kind, title, body, category, int(done), due, time.time())).lastrowid
            row = db.execute('''UPDATE entries SET kind=?, title=?, body=?, category=?,done=?,
                alerted=CASE WHEN due IS ? THEN alerted ELSE 0 END, due=?,revision=revision+1,updated=?
                WHERE id=? AND revision=?''', (kind, title, body, category, int(done), due, due, time.time(), id, revision))
            if row.rowcount != 1:
                raise ValueError("This item changed since it was opened. Refresh and try again.")
            return id

    def delete(self, id, revision):
        with self._db() as db:
            if db.execute("DELETE FROM entries WHERE id=? AND revision=?", (id, revision)).rowcount != 1:
                raise ValueError("This item changed since it was opened. Refresh and try again.")

    def due(self, now=None):
        if not self.path.exists():
            return []
        with self._db() as db:
            rows = self._claim_due(db, time.time() if now is None else now, 1)
            return [r['title'] for r in rows]

    @staticmethod
    def _claim_due(db, now, state, limit=3):
        return db.execute('''UPDATE entries SET alerted=?
            WHERE id IN (SELECT id FROM entries WHERE kind='Reminder' AND done=0 AND alerted=0 AND due<=?
            ORDER BY due,id LIMIT ?) RETURNING id,due,title''', (state, now, limit)).fetchall()

    def reminder_status(self, now):
        """Keep one manageable batch outstanding. State 2 awaits acknowledgement."""
        if not self.path.exists():
            return (), None
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            pending = db.execute('''SELECT id,due,title FROM entries WHERE kind='Reminder'
                AND done=0 AND alerted=2 ORDER BY due,id LIMIT ?''', (ALERT_BATCH,)).fetchall()
            if len(pending) < ALERT_BATCH:
                pending.extend(self._claim_due(db, now, 2, ALERT_BATCH - len(pending)))
            alerts = tuple(sorted((tuple(row) for row in pending), key=lambda r: (r[1], r[0])))
            deadline = None
            if len(alerts) < ALERT_BATCH:
                deadline = db.execute('''SELECT min(due) FROM entries WHERE kind='Reminder'
                    AND done=0 AND alerted=0''').fetchone()[0]
            return alerts, deadline

    def acknowledge(self, alerts):
        with self._db() as db:
            db.executemany("UPDATE entries SET alerted=1 WHERE id=? AND due=? AND title=? AND alerted=2", alerts)

    def briefing(self):
        if not self.path.exists():
            return []
        with self._db() as db:
            rows = db.execute('''SELECT kind, title, due FROM entries
                WHERE done=0 AND kind IN ('Reminder','To-do') ORDER BY due IS NULL, due, updated DESC LIMIT 3''')
            return [f"{r['kind']} · {r['title']}" + (datetime.fromtimestamp(r['due']).strftime(' · %d %b, %H:%M') if r['due'] else '')
                    for r in rows]
