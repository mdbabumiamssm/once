"""Storage. SQLite from the standard library; five small tables.

For production beside an existing Postgres, these tables and the handful of
queries below are the whole surface to port.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).parent

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, key_hash TEXT UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS labels (
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, created_at TEXT NOT NULL, rx_ref TEXT, lang TEXT NOT NULL,
  facts_hash TEXT NOT NULL, facts_json TEXT NOT NULL, origin TEXT NOT NULL, verdict TEXT NOT NULL,
  reasons_json TEXT NOT NULL, label_json TEXT NOT NULL, evidence_json TEXT NOT NULL, config_id TEXT NOT NULL,
  model_calls INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
  cost_usd REAL NOT NULL, ms INTEGER NOT NULL, receipt_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS labels_tenant ON labels (tenant_id, created_at);
CREATE TABLE IF NOT EXISTS library (
  facts_hash TEXT NOT NULL, lang TEXT NOT NULL, source_json TEXT NOT NULL, label_json TEXT NOT NULL,
  reader_facts_json TEXT NOT NULL, status TEXT NOT NULL, approved_by TEXT, approved_at TEXT,
  created_at TEXT NOT NULL, config_id TEXT NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (facts_hash, lang));
"""

# Changes since the first schema, applied in order to a database of any age. The list only ever grows.
MIGRATIONS = [
    ["ALTER TABLE tenants ADD COLUMN revoked_at TEXT",
     "ALTER TABLE labels ADD COLUMN recorded_answers INTEGER NOT NULL DEFAULT 0",
     """CREATE TABLE IF NOT EXISTS signoffs (
          label_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, pharmacist TEXT NOT NULL, action TEXT NOT NULL,
          outcome TEXT NOT NULL, created_at TEXT NOT NULL)""",
     """CREATE TABLE IF NOT EXISTS idempotency (
          tenant_id TEXT NOT NULL, key TEXT NOT NULL, request_sha TEXT NOT NULL, status INTEGER NOT NULL,
          response_json TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY (tenant_id, key))"""],
]
SCHEMA_VERSION = 1 + len(MIGRATIONS)


def db_path() -> Path:
    return Path(os.environ.get("ONCE_DB") or ROOT / "once.db")


_ready: set[str] = set()


def _prepare(con: sqlite3.Connection) -> None:
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    version = con.execute("PRAGMA user_version").fetchone()[0] or 1
    for number, steps in enumerate(MIGRATIONS, start=2):
        if version >= number:
            continue
        for sql in steps:
            try:
                con.execute(sql)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e):     # a step that already ran is not an error
                    raise
        version = number
    con.execute(f"PRAGMA user_version = {version}")
    con.commit()


@contextmanager
def connect():
    """One short transaction: committed on success, rolled back on error, always closed."""
    path = db_path()
    fresh = str(path) not in _ready or not path.exists()   # also true after `app.py reset` removed the file
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    try:
        if fresh:
            _prepare(con)
            _ready.add(str(path))
        yield con
        con.commit()
    finally:
        con.close()


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


# ---- tenants
def ensure_tenant(tenant_id: str, name: str) -> None:
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO tenants (id, name, key_hash, created_at) VALUES (?,?,NULL,?)",
                    (tenant_id, name, now()))


def create_tenant(name: str) -> tuple[str, str]:
    """Returns (tenant_id, api_key). The key is shown once and only its hash is kept."""
    tenant_id = "tn_" + secrets.token_hex(6)
    key = "once_" + secrets.token_urlsafe(30)
    with connect() as con:
        con.execute("INSERT INTO tenants (id, name, key_hash, created_at) VALUES (?,?,?,?)",
                    (tenant_id, name, _hash_key(key), now()))
    return tenant_id, key


def rotate_key(tenant_id: str) -> str | None:
    """A new key for this tenant. The old one stops working at once. None if there is no such tenant."""
    key = "once_" + secrets.token_urlsafe(30)
    with connect() as con:
        done = con.execute("UPDATE tenants SET key_hash = ?, revoked_at = NULL WHERE id = ?",
                           (_hash_key(key), tenant_id)).rowcount
    return key if done else None


def revoke_tenant(tenant_id: str) -> bool:
    """The tenant's key stops working. Its labels, receipts and usage are kept."""
    with connect() as con:
        return con.execute("UPDATE tenants SET key_hash = NULL, revoked_at = ? WHERE id = ? AND key_hash IS NOT NULL",
                           (now(), tenant_id)).rowcount == 1


def tenant_for_key(key: str):
    if not key:
        return None
    with connect() as con:
        return con.execute("SELECT id, name FROM tenants WHERE key_hash = ? AND revoked_at IS NULL",
                           (_hash_key(key),)).fetchone()


def list_tenants() -> list[dict]:
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT id, name, created_at, key_hash IS NOT NULL AS has_key, revoked_at FROM tenants")]


# ---- labels
def save_label(rec: dict) -> None:
    cols = ("id", "tenant_id", "created_at", "rx_ref", "lang", "facts_hash", "facts_json", "origin", "verdict",
            "reasons_json", "label_json", "evidence_json", "config_id", "model_calls", "tokens_in", "tokens_out",
            "cost_usd", "ms", "receipt_json", "recorded_answers")
    with connect() as con:
        con.execute(f"INSERT INTO labels ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    tuple(rec.get(c, 0) if c == "recorded_answers" else rec[c] for c in cols))


def get_label(tenant_id: str, label_id: str):
    with connect() as con:
        row = con.execute("SELECT * FROM labels WHERE id = ? AND tenant_id = ?", (label_id, tenant_id)).fetchone()
    return dict(row) if row else None


def list_labels(tenant_id: str, verdict: str | None = None, waiting: bool = False, limit: int = 50,
                before: str | None = None) -> list[dict]:
    """Newest first. `waiting` keeps only held labels nobody has signed off. `before` is the id to continue after."""
    q = ["""SELECT l.id, l.created_at, l.rx_ref, l.lang, l.verdict, l.origin, l.reasons_json, l.label_json,
                   s.pharmacist AS signed_off_by, s.action AS signoff_action, s.created_at AS signed_off_at
            FROM labels l LEFT JOIN signoffs s ON s.label_id = l.id WHERE l.tenant_id = ?"""]
    args: list = [tenant_id]
    if verdict:
        q.append("AND l.verdict = ?")
        args.append(verdict)
    if waiting:
        q.append("AND l.verdict = 'HOLD' AND s.label_id IS NULL")
    if before:
        q.append("AND l.rowid < COALESCE((SELECT rowid FROM labels WHERE id = ? AND tenant_id = ?), 0)")
        args += [before, tenant_id]
    q.append("ORDER BY l.rowid DESC LIMIT ?")
    args.append(max(1, min(int(limit), 200)))
    with connect() as con:
        return [dict(r) for r in con.execute(" ".join(q), args)]


def usage(tenant_id: str) -> list[dict]:
    q = """SELECT substr(created_at, 1, 7) AS month, COUNT(*) AS labels,
                  SUM(verdict = 'RELEASE') AS released, SUM(verdict = 'HOLD') AS held,
                  SUM(origin = 'library') AS from_library, SUM(origin = 'external') AS external_checks,
                  SUM(model_calls) AS model_calls, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out,
                  ROUND(SUM(cost_usd), 4) AS model_cost_usd, CAST(AVG(ms) AS INTEGER) AS avg_ms
           FROM labels WHERE tenant_id = ? GROUP BY month ORDER BY month DESC"""
    with connect() as con:
        return [dict(r) for r in con.execute(q, (tenant_id,))]


# ---- what a pharmacist did about a held label. One decision per label, never changed afterwards.
def save_signoff(label_id: str, tenant_id: str, pharmacist: str, action: str, outcome: str) -> bool:
    with connect() as con:
        return con.execute("""INSERT OR IGNORE INTO signoffs (label_id, tenant_id, pharmacist, action, outcome, created_at)
                              VALUES (?,?,?,?,?,?)""", (label_id, tenant_id, pharmacist, action, outcome, now())).rowcount == 1


def get_signoff(label_id: str):
    with connect() as con:
        row = con.execute("SELECT pharmacist, action, outcome, created_at FROM signoffs WHERE label_id = ?",
                          (label_id,)).fetchone()
    return dict(row) if row else None


# ---- a request repeated with the same Idempotency-Key gets the first answer, not a second label
IDEMPOTENCY_HOURS = 24
IDEMPOTENCY_BUSY_S = 300      # a claim older than this was abandoned by a crashed request and may be taken over


def idem_begin(tenant_id: str, key: str, request_sha: str) -> tuple[str, dict | None]:
    """Claim the key before any work is done, so that two copies of one request cannot both run.
    Returns ("new", None) for the request that should run, ("replay", row) when the answer is already known,
    ("conflict", None) when the key was used for a different request, and ("busy", None) while the first is running."""
    t = time.time()
    with connect() as con:
        con.execute("DELETE FROM idempotency WHERE created < ?", (t - IDEMPOTENCY_HOURS * 3600,))
        con.execute("DELETE FROM idempotency WHERE tenant_id = ? AND key = ? AND status = 0 AND created < ?",
                    (tenant_id, key, t - IDEMPOTENCY_BUSY_S))
        claimed = con.execute("""INSERT OR IGNORE INTO idempotency (tenant_id, key, request_sha, status, response_json, created)
                                 VALUES (?,?,?,0,'',?)""", (tenant_id, key, request_sha, t)).rowcount == 1
        if claimed:
            return "new", None
        row = dict(con.execute("SELECT request_sha, status, response_json FROM idempotency WHERE tenant_id = ? AND key = ?",
                               (tenant_id, key)).fetchone())
    if row["request_sha"] != request_sha:
        return "conflict", None
    return ("busy", None) if row["status"] == 0 else ("replay", row)


def idem_finish(tenant_id: str, key: str, status: int, response: dict) -> None:
    with connect() as con:
        con.execute("UPDATE idempotency SET status = ?, response_json = ? WHERE tenant_id = ? AND key = ?",
                    (status, json.dumps(response, ensure_ascii=False), tenant_id, key))


def idem_clear(tenant_id: str, key: str) -> None:
    """The request reached no verdict (the model was unreachable): the same key may be tried again."""
    with connect() as con:
        con.execute("DELETE FROM idempotency WHERE tenant_id = ? AND key = ?", (tenant_id, key))


# ---- library of labels that already passed the gate
def library_get(facts_hash: str, lang: str):
    with connect() as con:
        row = con.execute("SELECT * FROM library WHERE facts_hash = ? AND lang = ?", (facts_hash, lang)).fetchone()
    return dict(row) if row else None


def library_put(facts_hash: str, lang: str, source: dict, label: dict, reader_facts: dict, config_id: str) -> None:
    with connect() as con:
        con.execute("""INSERT OR IGNORE INTO library (facts_hash, lang, source_json, label_json, reader_facts_json,
                       status, created_at, config_id) VALUES (?,?,?,?,?,'gate_checked',?,?)""",
                    (facts_hash, lang, json.dumps(source, ensure_ascii=False), json.dumps(label, ensure_ascii=False),
                     json.dumps(reader_facts, ensure_ascii=False), now(), config_id))


def library_reread(facts_hash: str, lang: str, reader_facts: dict, config_id: str) -> None:
    """The same label, read again by the gate as it is now. A reviewer's approval of the text still stands."""
    with connect() as con:
        con.execute("UPDATE library SET reader_facts_json = ?, config_id = ? WHERE facts_hash = ? AND lang = ?",
                    (json.dumps(reader_facts, ensure_ascii=False), config_id, facts_hash, lang))


def library_used(facts_hash: str, lang: str) -> None:
    with connect() as con:
        con.execute("UPDATE library SET uses = uses + 1 WHERE facts_hash = ? AND lang = ?", (facts_hash, lang))


def library_approve(facts_hash: str, lang: str, who: str) -> bool:
    with connect() as con:
        cur = con.execute("""UPDATE library SET status = 'reviewer_approved', approved_by = ?, approved_at = ?
                             WHERE facts_hash = ? AND lang = ?""", (who, now(), facts_hash, lang))
        return cur.rowcount == 1


def library_remove(facts_hash: str, lang: str) -> bool:
    with connect() as con:
        return con.execute("DELETE FROM library WHERE facts_hash = ? AND lang = ?", (facts_hash, lang)).rowcount == 1


def library_list() -> list[dict]:
    with connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM library ORDER BY created_at DESC LIMIT 500")]
