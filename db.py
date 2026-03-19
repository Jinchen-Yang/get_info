import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DbConfig:
    path: str = "data/portal.sqlite3"


def _utc_ts() -> int:
    return int(time.time())


def _ensure_parent_dir(db_path: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def connect(db_path: str) -> Iterable[sqlite3.Connection]:
    _ensure_parent_dir(db_path)
    con = sqlite3.connect(db_path)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        con.execute("PRAGMA foreign_keys=ON;")
        yield con
        con.commit()
    finally:
        con.close()


def migrate(con: sqlite3.Connection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        )
        """
    )
    row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    current = int(row["value"]) if row else 0
    if current >= SCHEMA_VERSION:
        return

    # v1: notices + runs
    if current < 1:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS notices (
              notice_id TEXT PRIMARY KEY,
              title TEXT NOT NULL,
              department TEXT,
              publish_date TEXT,
              original_url TEXT NOT NULL,
              raw_text TEXT,
              attachments_json TEXT,
              content_hash TEXT,
              llm_json TEXT,
              relevance INTEGER,
              status TEXT NOT NULL,
              retry_fetch INTEGER NOT NULL DEFAULT 0,
              retry_llm INTEGER NOT NULL DEFAULT 0,
              retry_push INTEGER NOT NULL DEFAULT 0,
              last_error_code TEXT,
              last_error_message TEXT,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              last_seen_at INTEGER NOT NULL
            )
            """
        )
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_notices_original_url ON notices(original_url)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_notices_status ON notices(status)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_notices_last_seen ON notices(last_seen_at)")

        con.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
              run_id TEXT PRIMARY KEY,
              started_at INTEGER NOT NULL,
              ended_at INTEGER,
              exit_code TEXT,
              summary_json TEXT
            )
            """
        )
        con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version', ?)", (str(1),))


def new_run(con: sqlite3.Connection, run_id: str) -> None:
    con.execute(
        "INSERT INTO runs(run_id, started_at) VALUES(?, ?)",
        (run_id, _utc_ts()),
    )


def end_run(con: sqlite3.Connection, run_id: str, exit_code: str, summary: Dict[str, Any]) -> None:
    con.execute(
        "UPDATE runs SET ended_at=?, exit_code=?, summary_json=? WHERE run_id=?",
        (_utc_ts(), exit_code, json.dumps(summary, ensure_ascii=False), run_id),
    )


def upsert_notice_stub(
    con: sqlite3.Connection,
    *,
    notice_id: str,
    title: str,
    publish_date: Optional[str],
    original_url: str,
) -> Tuple[bool, str]:
    """
    Returns (is_new, action) where action is one of:
    - inserted
    - updated_title
    - unchanged
    """
    now = _utc_ts()
    row = con.execute("SELECT title, publish_date, original_url, status FROM notices WHERE notice_id=?", (notice_id,)).fetchone()
    if not row:
        con.execute(
            """
            INSERT INTO notices(
              notice_id,title,department,publish_date,original_url,raw_text,attachments_json,content_hash,
              llm_json,relevance,status,created_at,updated_at,last_seen_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                notice_id,
                title,
                None,
                publish_date,
                original_url,
                None,
                None,
                None,
                None,
                None,
                "NEW",
                now,
                now,
                now,
            ),
        )
        return True, "inserted"

    # update last_seen and maybe title/date/url
    action = "unchanged"
    if row["title"] != title:
        action = "updated_title"
    con.execute(
        """
        UPDATE notices
        SET title=?, publish_date=COALESCE(?, publish_date), original_url=?, updated_at=?, last_seen_at=?
        WHERE notice_id=?
        """,
        (title, publish_date, original_url, now, now, notice_id),
    )
    return False, action


def mark_fetched(
    con: sqlite3.Connection,
    *,
    notice_id: str,
    department: Optional[str],
    raw_text: str,
    attachments_json: str,
    content_hash: str,
) -> None:
    now = _utc_ts()
    con.execute(
        """
        UPDATE notices
        SET department=?, raw_text=?, attachments_json=?, content_hash=?,
            status='FETCHED', last_error_code=NULL, last_error_message=NULL,
            updated_at=?
        WHERE notice_id=?
        """,
        (department, raw_text, attachments_json, content_hash, now, notice_id),
    )


def set_notice_error(
    con: sqlite3.Connection,
    *,
    notice_id: str,
    stage: str,
    code: str,
    message: str,
    retryable: bool,
) -> None:
    now = _utc_ts()
    if stage == "fetch":
        con.execute("UPDATE notices SET retry_fetch=retry_fetch+1 WHERE notice_id=?", (notice_id,))
        status = "FETCH_FAILED"
    elif stage == "llm":
        con.execute("UPDATE notices SET retry_llm=retry_llm+1 WHERE notice_id=?", (notice_id,))
        status = "LLM_FAILED"
    elif stage == "push":
        con.execute("UPDATE notices SET retry_push=retry_push+1 WHERE notice_id=?", (notice_id,))
        status = "PUSH_FAILED"
    else:
        status = "FAILED"
    con.execute(
        """
        UPDATE notices
        SET status=?, last_error_code=?, last_error_message=?, updated_at=?
        WHERE notice_id=?
        """,
        (status, code, message[:4000], now, notice_id),
    )


def mark_llm_done(con: sqlite3.Connection, *, notice_id: str, relevance: int, llm_json: str) -> None:
    now = _utc_ts()
    con.execute(
        """
        UPDATE notices
        SET llm_json=?, relevance=?, status='LLM_OK', last_error_code=NULL, last_error_message=NULL, updated_at=?
        WHERE notice_id=?
        """,
        (llm_json, relevance, now, notice_id),
    )


def mark_pushed(con: sqlite3.Connection, *, notice_id: str, push_result_json: str) -> None:
    now = _utc_ts()
    con.execute(
        """
        UPDATE notices
        SET status='PUSHED', updated_at=?, last_error_code=NULL, last_error_message=NULL
        WHERE notice_id=?
        """,
        (now, notice_id),
    )


def get_pending_for_llm(con: sqlite3.Connection, limit: int = 20) -> List[sqlite3.Row]:
    return con.execute(
        """
        SELECT * FROM notices
        WHERE status='FETCHED' AND (llm_json IS NULL OR llm_json='')
        ORDER BY publish_date DESC, notice_id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def get_pending_for_push(con: sqlite3.Connection, limit: int = 20) -> List[sqlite3.Row]:
    return con.execute(
        """
        SELECT * FROM notices
        WHERE status='LLM_OK' AND relevance=1
        ORDER BY publish_date DESC, notice_id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


def get_notice(con: sqlite3.Connection, notice_id: str) -> Optional[sqlite3.Row]:
    return con.execute("SELECT * FROM notices WHERE notice_id=?", (notice_id,)).fetchone()


def stats(con: sqlite3.Connection) -> Dict[str, Any]:
    rows = con.execute("SELECT status, COUNT(*) c FROM notices GROUP BY status").fetchall()
    by_status = {r["status"]: r["c"] for r in rows}
    total = con.execute("SELECT COUNT(*) c FROM notices").fetchone()["c"]
    return {"total": total, "by_status": by_status}

