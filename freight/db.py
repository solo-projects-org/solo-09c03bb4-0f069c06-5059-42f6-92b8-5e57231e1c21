"""SQLite persistence for the code table, source documents and ticket lines.

The app keeps three kinds of state:

* ``code_table`` - the single, replaceable code table;
* ``documents`` / ``cargo_lines`` - immutable snapshots of every document that
  was put into the warehouse (ticket order is preserved);
* ``previews`` - short-lived, server-side previews that a confirm request may
  refer to.  A preview is bound to the code-table version it was made against.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS code_table (
    code       TEXT PRIMARY KEY,
    cargo      TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_no       TEXT NOT NULL UNIQUE,
    code_string  TEXT NOT NULL,
    ticket_count INTEGER NOT NULL,
    segmentation TEXT NOT NULL,          -- JSON array of codes, ticket order
    imported_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cargo_lines (
    line_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id     INTEGER NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    ticket_no  INTEGER NOT NULL,
    code       TEXT NOT NULL,
    cargo      TEXT NOT NULL,
    UNIQUE (doc_id, ticket_no)
);

CREATE INDEX IF NOT EXISTS idx_cargo_lines_doc ON cargo_lines(doc_id, ticket_no);

CREATE TABLE IF NOT EXISTS previews (
    token         TEXT PRIMARY KEY,
    doc_no        TEXT NOT NULL,
    code_string   TEXT NOT NULL,
    ticket_count  INTEGER NOT NULL,
    segmentation  TEXT NOT NULL,          -- JSON array, ticket order
    table_version TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

TABLE_VERSION_KEY = "code_table_version"


def connect(database_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(database_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(database_path: str) -> None:
    conn = connect(database_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(database_path: str):
    conn = connect(database_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --- code table -----------------------------------------------------------


def read_code_table(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT code, cargo FROM code_table").fetchall()
    return {row["code"]: row["cargo"] for row in rows}


def get_code_table(database_path: str) -> dict[str, str]:
    conn = connect(database_path)
    try:
        return read_code_table(conn)
    finally:
        conn.close()


def read_table_version(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (TABLE_VERSION_KEY,)
    ).fetchone()
    return row["value"] if row else ""


def get_table_version(database_path: str) -> str:
    conn = connect(database_path)
    try:
        return read_table_version(conn)
    finally:
        conn.close()


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def replace_code_table(
    conn: sqlite3.Connection,
    codes: dict[str, str],
    version: str,
) -> None:
    """Swap the whole table.  Caller must have run the conflict checks first."""
    conn.execute("DELETE FROM code_table")
    conn.executemany(
        "INSERT INTO code_table(code, cargo) VALUES(?, ?)",
        sorted(codes.items()),
    )
    set_meta(conn, TABLE_VERSION_KEY, version)


# --- documents ------------------------------------------------------------


def list_documents(database_path: str) -> list[sqlite3.Row]:
    conn = connect(database_path)
    try:
        return conn.execute(
            "SELECT doc_id, doc_no, code_string, ticket_count, segmentation, imported_at "
            "FROM documents ORDER BY doc_id DESC"
        ).fetchall()
    finally:
        conn.close()


def get_document(database_path: str, doc_no: str) -> sqlite3.Row | None:
    conn = connect(database_path)
    try:
        return find_document(conn, doc_no)
    finally:
        conn.close()


def find_document(conn: sqlite3.Connection, doc_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM documents WHERE doc_no = ?", (doc_no,)
    ).fetchone()


def get_document_lines(database_path: str, doc_id: int) -> list[sqlite3.Row]:
    conn = connect(database_path)
    try:
        return read_document_lines(conn, doc_id)
    finally:
        conn.close()


def read_document_lines(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT ticket_no, code, cargo FROM cargo_lines "
        "WHERE doc_id = ? ORDER BY ticket_no",
        (doc_id,),
    ).fetchall()


def read_all_documents(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM documents ORDER BY doc_id"
    ).fetchall()


def insert_document(
    conn: sqlite3.Connection,
    doc_no: str,
    code_string: str,
    ticket_count: int,
    segmentation: list[str],
    codes: dict[str, str],
) -> int:
    cur = conn.execute(
        "INSERT INTO documents(doc_no, code_string, ticket_count, segmentation) "
        "VALUES(?, ?, ?, ?)",
        (
            doc_no,
            code_string,
            ticket_count,
            json.dumps(segmentation, ensure_ascii=False),
        ),
    )
    doc_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO cargo_lines(doc_id, ticket_no, code, cargo) "
        "VALUES(?, ?, ?, ?)",
        [
            (doc_id, ticket_no, code, codes[code])
            for ticket_no, code in enumerate(segmentation, start=1)
        ],
    )
    return doc_id


# --- previews -------------------------------------------------------------


def save_preview(
    database_path: str,
    token: str,
    doc_no: str,
    code_string: str,
    ticket_count: int,
    segmentation: list[str],
    table_version: str,
) -> None:
    with transaction(database_path) as conn:
        conn.execute(
            "INSERT INTO previews(token, doc_no, code_string, ticket_count, "
            "segmentation, table_version) VALUES(?, ?, ?, ?, ?, ?)",
            (
                token,
                doc_no,
                code_string,
                ticket_count,
                json.dumps(segmentation, ensure_ascii=False),
                table_version,
            ),
        )


def find_preview(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM previews WHERE token = ?", (token,)
    ).fetchone()


def delete_preview(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM previews WHERE token = ?", (token,))
