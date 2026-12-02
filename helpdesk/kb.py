"""Knowledge base articles and ready replies (task 15)."""
from __future__ import annotations

import re

from .db import Database, iso, now


def words(q: str) -> list[str]:
    """Search words, cut to a rough stem so that word forms match: "принтерът" ~ "принтера", "паролата" ~ "парола"."""
    out = []
    for w in re.split(r"\W+", q or ""):
        if len(w) < 3:
            continue
        out.append(w if len(w) <= 5 else w[:max(5, len(w) - 3)])
    return out[:8]


class KnowledgeBase:
    def __init__(self, db: Database):
        self.db = db

    # ---- articles --------------------------------------------------------------------------

    def search(self, q: str = "", category: str = "", include_internal: bool = False, limit: int = 200):
        where, args = [], []
        if not include_internal:
            where.append("public=1")
        if category:
            where.append("category=?")
            args.append(category)
        for w in words(q):
            where.append("(title LIKE ? OR body LIKE ?)")
            args += [f"%{w}%"] * 2
        sql = "SELECT * FROM kb_articles" + (" WHERE " + " AND ".join(where) if where else "")
        return self.db.all(sql + " ORDER BY views DESC, updated_at DESC LIMIT ?", (*args, limit))

    def suggest(self, text: str, limit: int = 5):
        """Articles matching any word of a ticket subject - shown while a user types a new ticket."""
        ws = words(text)
        if not ws:
            return []
        score = " + ".join(["(CASE WHEN title LIKE ? THEN 3 ELSE 0 END + CASE WHEN body LIKE ? THEN 1 ELSE 0 END)"]
                           * len(ws))
        args = []
        for w in ws:
            args += [f"%{w}%", f"%{w}%"]
        return self.db.all(f"SELECT id, title, ({score}) s FROM kb_articles WHERE public=1 AND ({score}) > 0"
                           " ORDER BY s DESC, views DESC LIMIT ?", (*args, *args, limit))

    def get(self, aid: int):
        return self.db.one("SELECT * FROM kb_articles WHERE id=?", (aid,))

    def viewed(self, aid: int) -> None:
        self.db.run("UPDATE kb_articles SET views=views+1 WHERE id=?", (aid,))

    def save(self, data: dict, user_id: int, aid: int | None = None) -> int:
        ts = iso(now())
        if aid:
            self.db.run("UPDATE kb_articles SET title=?, body=?, category=?, public=?, updated_at=? WHERE id=?",
                        (data["title"], data["body"], data["category"], data["public"], ts, aid))
            return aid
        return self.db.run("INSERT INTO kb_articles (title, body, category, public, created_by, created_at, updated_at)"
                           " VALUES (?,?,?,?,?,?,?)",
                           (data["title"], data["body"], data["category"], data["public"], user_id, ts, ts))

    def delete(self, aid: int) -> None:
        self.db.run("DELETE FROM kb_articles WHERE id=?", (aid,))

    # ---- ready replies ---------------------------------------------------------------------

    def replies(self):
        return self.db.all("SELECT * FROM canned_responses ORDER BY title")

    def reply(self, rid: int):
        return self.db.one("SELECT * FROM canned_responses WHERE id=?", (rid,))

    def save_reply(self, title: str, body: str, user_id: int, rid: int | None = None) -> int:
        ts = iso(now())
        if rid:
            self.db.run("UPDATE canned_responses SET title=?, body=?, updated_at=? WHERE id=?", (title, body, ts, rid))
            return rid
        return self.db.run("INSERT INTO canned_responses (title, body, created_by, updated_at) VALUES (?,?,?,?)",
                           (title, body, user_id, ts))

    def delete_reply(self, rid: int) -> None:
        self.db.run("DELETE FROM canned_responses WHERE id=?", (rid,))
