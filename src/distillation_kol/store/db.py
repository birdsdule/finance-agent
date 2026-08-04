"""SQLite 存储层：raw_items / beliefs / profiles，含 FTS5 关键词检索。

检索基线用 SQLite 内置 FTS5（零依赖、免费）。后续可在 store/vector.py 接语义向量。
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable
from datetime import date, datetime, timezone
from pathlib import Path

from ..models import (
    BeliefStatus,
    BeliefType,
    BeliefUnit,
    KOLPlaybook,
    KOLProfile,
    RawItem,
    Source,
    Stance,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kol_id       TEXT NOT NULL,
    source       TEXT NOT NULL,
    url          TEXT NOT NULL,
    published_at TEXT,
    text         TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    distilled    INTEGER NOT NULL DEFAULT 0,
    UNIQUE(kol_id, content_hash)
);

CREATE TABLE IF NOT EXISTS beliefs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kol_id         TEXT NOT NULL,
    type           TEXT NOT NULL,
    subject        TEXT NOT NULL,
    statement      TEXT NOT NULL,
    stance         TEXT NOT NULL,
    quote          TEXT NOT NULL,
    effective_date TEXT,
    confidence     REAL NOT NULL DEFAULT 0.6,
    source_item_id INTEGER,
    source_url     TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active',
    superseded_by  INTEGER,
    created_at     TEXT NOT NULL,
    FOREIGN KEY(source_item_id) REFERENCES raw_items(id)
);
CREATE INDEX IF NOT EXISTS idx_beliefs_kol_status ON beliefs(kol_id, status);
CREATE INDEX IF NOT EXISTS idx_beliefs_subject ON beliefs(kol_id, subject);

CREATE TABLE IF NOT EXISTS profiles (
    kol_id     TEXT NOT NULL,
    version    INTEGER NOT NULL,
    summary_md TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(kol_id, version)
);

CREATE TABLE IF NOT EXISTS playbooks (
    kol_id      TEXT NOT NULL,
    version     INTEGER NOT NULL,
    playbook_md TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY(kol_id, version)
);

CREATE VIRTUAL TABLE IF NOT EXISTS beliefs_fts USING fts5(
    subject, statement, quote,
    content='beliefs', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS beliefs_ai AFTER INSERT ON beliefs BEGIN
    INSERT INTO beliefs_fts(rowid, subject, statement, quote)
    VALUES (new.id, new.subject, new.statement, new.quote);
END;
CREATE TRIGGER IF NOT EXISTS beliefs_ad AFTER DELETE ON beliefs BEGIN
    INSERT INTO beliefs_fts(beliefs_fts, rowid, subject, statement, quote)
    VALUES ('delete', old.id, old.subject, old.statement, old.quote);
END;
CREATE TRIGGER IF NOT EXISTS beliefs_au AFTER UPDATE ON beliefs BEGIN
    INSERT INTO beliefs_fts(beliefs_fts, rowid, subject, statement, quote)
    VALUES ('delete', old.id, old.subject, old.statement, old.quote);
    INSERT INTO beliefs_fts(rowid, subject, statement, quote)
    VALUES (new.id, new.subject, new.statement, new.quote);
END;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value is not None else None


class Store:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Idempotent column adds for DBs created by older versions."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(raw_items)")}
        if "distilled" not in cols:
            self.conn.execute("ALTER TABLE raw_items ADD COLUMN distilled INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- raw_items ----------
    def add_raw_item(self, item: RawItem) -> int | None:
        """插入原始内容；按 (kol_id, content_hash) 去重。返回新 id，重复则 None。"""
        h = item.content_hash or content_hash(item.text)
        try:
            cur = self.conn.execute(
                """INSERT INTO raw_items
                   (kol_id, source, url, published_at, text, fetched_at, content_hash)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    item.kol_id,
                    item.source.value,
                    item.url,
                    _iso(item.published_at),
                    item.text,
                    item.fetched_at.isoformat() if item.fetched_at else _now(),
                    h,
                ),
            )
            self.conn.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # 已存在

    def existing_urls(self, kol_id: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT url FROM raw_items WHERE kol_id=?", (kol_id,)
        ).fetchall()
        return {r["url"] for r in rows}

    def last_fetched_at(self, kol_id: str) -> datetime | None:
        row = self.conn.execute(
            "SELECT MAX(fetched_at) AS m FROM raw_items WHERE kol_id=?", (kol_id,)
        ).fetchone()
        return datetime.fromisoformat(row["m"]) if row and row["m"] else None

    def pending_raw_items(self, kol_id: str) -> list[RawItem]:
        """Raw items not yet distilled (regardless of whether they yielded beliefs)."""
        rows = self.conn.execute(
            "SELECT * FROM raw_items WHERE kol_id=? AND distilled=0 ORDER BY published_at",
            (kol_id,),
        ).fetchall()
        return [self._row_to_raw(r) for r in rows]

    def mark_distilled(self, item_id: int) -> None:
        self.conn.execute("UPDATE raw_items SET distilled=1 WHERE id=?", (item_id,))
        self.conn.commit()

    # ---------- beliefs ----------
    def add_belief(self, b: BeliefUnit) -> int:
        cur = self.conn.execute(
            """INSERT INTO beliefs
               (kol_id, type, subject, statement, stance, quote, effective_date,
                confidence, source_item_id, source_url, status, superseded_by, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                b.kol_id,
                b.type.value,
                b.subject,
                b.statement,
                b.stance.value,
                b.quote,
                _iso(b.effective_date),
                b.confidence,
                b.source_item_id,
                b.source_url,
                b.status.value,
                b.superseded_by,
                _now(),
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def mark_superseded(self, belief_id: int, by_id: int) -> None:
        self.conn.execute(
            "UPDATE beliefs SET status=?, superseded_by=? WHERE id=?",
            (BeliefStatus.SUPERSEDED.value, by_id, belief_id),
        )
        self.conn.commit()

    def active_beliefs(
        self, kol_id: str, types: Iterable[BeliefType] | None = None
    ) -> list[BeliefUnit]:
        sql = "SELECT * FROM beliefs WHERE kol_id=? AND status='active'"
        params: list = [kol_id]
        if types:
            marks = ",".join("?" * len(list(types)))
            sql += f" AND type IN ({marks})"
            params += [t.value for t in types]
        sql += " ORDER BY effective_date DESC"
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_belief(r) for r in rows]

    def search_beliefs(self, kol_id: str, query: str, limit: int = 8) -> list[BeliefUnit]:
        """FTS5 关键词检索 active beliefs；无命中时回退最近条目。"""
        fts_query = " OR ".join(_tokenize(query)) or query
        try:
            rows = self.conn.execute(
                """SELECT b.* FROM beliefs_fts f
                   JOIN beliefs b ON b.id = f.rowid
                   WHERE beliefs_fts MATCH ? AND b.kol_id=? AND b.status='active'
                   ORDER BY rank LIMIT ?""",
                (fts_query, kol_id, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if not rows:
            rows = self.conn.execute(
                """SELECT * FROM beliefs WHERE kol_id=? AND status='active'
                   ORDER BY effective_date DESC LIMIT ?""",
                (kol_id, limit),
            ).fetchall()
        return [self._row_to_belief(r) for r in rows]

    def recent_beliefs_since(self, kol_id: str, since: datetime) -> list[BeliefUnit]:
        rows = self.conn.execute(
            "SELECT * FROM beliefs WHERE kol_id=? AND created_at>=? ORDER BY created_at DESC",
            (kol_id, since.isoformat()),
        ).fetchall()
        return [self._row_to_belief(r) for r in rows]

    # ---------- profiles ----------
    def save_profile(self, profile: KOLProfile) -> None:
        row = self.conn.execute(
            "SELECT MAX(version) AS v FROM profiles WHERE kol_id=?", (profile.kol_id,)
        ).fetchone()
        version = (row["v"] or 0) + 1
        self.conn.execute(
            "INSERT INTO profiles(kol_id, version, summary_md, updated_at) VALUES (?,?,?,?)",
            (profile.kol_id, version, profile.summary_md, _now()),
        )
        self.conn.commit()

    def latest_profile(self, kol_id: str) -> KOLProfile | None:
        row = self.conn.execute(
            "SELECT * FROM profiles WHERE kol_id=? ORDER BY version DESC LIMIT 1", (kol_id,)
        ).fetchone()
        if not row:
            return None
        return KOLProfile(
            kol_id=row["kol_id"],
            version=row["version"],
            summary_md=row["summary_md"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    # ---------- playbooks (research methodology) ----------
    def save_playbook(self, playbook: KOLPlaybook) -> KOLPlaybook:
        row = self.conn.execute(
            "SELECT MAX(version) AS v FROM playbooks WHERE kol_id=?", (playbook.kol_id,)
        ).fetchone()
        version = (row["v"] or 0) + 1
        updated = _now()
        self.conn.execute(
            "INSERT INTO playbooks(kol_id, version, playbook_md, updated_at) VALUES (?,?,?,?)",
            (playbook.kol_id, version, playbook.playbook_md, updated),
        )
        self.conn.commit()
        playbook.version = version
        playbook.updated_at = datetime.fromisoformat(updated)
        return playbook

    def latest_playbook(self, kol_id: str) -> KOLPlaybook | None:
        row = self.conn.execute(
            "SELECT * FROM playbooks WHERE kol_id=? ORDER BY version DESC LIMIT 1", (kol_id,)
        ).fetchone()
        if not row:
            return None
        return KOLPlaybook(
            kol_id=row["kol_id"],
            version=row["version"],
            playbook_md=row["playbook_md"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    # ---------- row mappers ----------
    @staticmethod
    def _row_to_raw(r: sqlite3.Row) -> RawItem:
        return RawItem(
            id=r["id"],
            kol_id=r["kol_id"],
            source=Source(r["source"]),
            url=r["url"],
            published_at=datetime.fromisoformat(r["published_at"]) if r["published_at"] else None,
            text=r["text"],
            fetched_at=datetime.fromisoformat(r["fetched_at"]),
            content_hash=r["content_hash"],
        )

    @staticmethod
    def _row_to_belief(r: sqlite3.Row) -> BeliefUnit:
        return BeliefUnit(
            id=r["id"],
            kol_id=r["kol_id"],
            type=BeliefType(r["type"]),
            subject=r["subject"],
            statement=r["statement"],
            stance=Stance(r["stance"]),
            quote=r["quote"],
            effective_date=date.fromisoformat(r["effective_date"]) if r["effective_date"] else None,
            confidence=r["confidence"],
            source_item_id=r["source_item_id"],
            source_url=r["source_url"],
            status=BeliefStatus(r["status"]),
            superseded_by=r["superseded_by"],
        )


def _tokenize(query: str) -> list[str]:
    """粗粒度切词，构造 FTS OR 查询；过滤标点。"""
    cleaned = "".join(c if c.isalnum() or c.isspace() else " " for c in query)
    return [t for t in cleaned.split() if len(t) > 1]
