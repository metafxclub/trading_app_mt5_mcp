"""Durable, account-bound order intents. This module never calls a broker.

A reserved intent is deliberately unresolved until positive evidence is saved.
Crashes and timeouts must never turn a write into an automatic retry.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


UNRESOLVED = frozenset({"submitting", "unknown", "placed", "partial", "filled"})


class IntentConflict(ValueError):
    pass


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def fingerprint(value: object) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


class ExecutionStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS intents (request_id TEXT PRIMARY KEY, "
                     "account TEXT NOT NULL, fingerprint TEXT NOT NULL, payload TEXT NOT NULL, "
                     "receipt TEXT NOT NULL, unresolved INTEGER NOT NULL, created_at TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "request_id TEXT NOT NULL, recorded_at TEXT NOT NULL, receipt TEXT NOT NULL)")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _read(row):
        if row is None:
            return None
        return {"request_id": row["request_id"], "account": row["account"],
                "fingerprint": row["fingerprint"], "payload": json.loads(row["payload"]),
                "receipt": json.loads(row["receipt"]), "created_at": row["created_at"]}

    def get(self, request_id: str):
        with self._connect() as conn:
            return self._read(conn.execute("SELECT * FROM intents WHERE request_id=?", (request_id,)).fetchone())

    def pending(self, account: str):
        with self._connect() as conn:
            return [self._read(row) for row in conn.execute(
                "SELECT * FROM intents WHERE account=? AND unresolved=1 ORDER BY created_at", (account,))]

    def reserve(self, request_id: str, account: str, request_fingerprint: str, payload: dict):
        """Return (record, newly_reserved). Only the new reservation may dispatch."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM intents WHERE request_id=?", (request_id,)).fetchone()
            if row is not None:
                if row["account"] != account or row["fingerprint"] != request_fingerprint:
                    raise IntentConflict("request_id already belongs to a different account or request")
                return self._read(row), False
            if conn.execute("SELECT 1 FROM intents WHERE account=? AND unresolved=1 LIMIT 1", (account,)).fetchone():
                raise IntentConflict("execution_unresolved: reconcile the existing intent; never resend it")
            now = datetime.now(timezone.utc).isoformat()
            receipt = {"request_id": request_id, "account_identity": account, "ok": False,
                       "execution_state": "submitting", "verified": False, "replayed": False,
                       "ticket": None, "reply": None, "reason_code": "dispatch_reserved", "created_at": now}
            conn.execute("INSERT INTO intents VALUES (?,?,?,?,?,?,?)", (
                request_id, account, request_fingerprint, canonical(payload), canonical(receipt), 1, now))
            conn.execute("INSERT INTO events (request_id,recorded_at,receipt) VALUES (?,?,?)", (request_id, now, canonical(receipt)))
            return {"request_id": request_id, "account": account, "fingerprint": request_fingerprint,
                    "payload": payload, "receipt": receipt, "created_at": now}, True

    def save(self, request_id: str, receipt: dict):
        """Append evidence; keep every prior receipt in the event table."""
        now = datetime.now(timezone.utc).isoformat()
        receipt = {**receipt, "updated_at": now}
        unresolved = receipt.get("execution_state") in UNRESOLVED and receipt.get("verified") is not True
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM intents WHERE request_id=?", (request_id,)).fetchone()
            if not current:
                raise IntentConflict("intent does not exist")
            previous = json.loads(current["receipt"])
            if previous.get("verified") is True:
                # A slower concurrent reconciliation cannot erase already verified evidence.
                return previous
            conn.execute("UPDATE intents SET receipt=?,unresolved=? WHERE request_id=?", (canonical(receipt), int(unresolved), request_id))
            conn.execute("INSERT INTO events (request_id,recorded_at,receipt) VALUES (?,?,?)", (request_id, now, canonical(receipt)))
        return receipt
