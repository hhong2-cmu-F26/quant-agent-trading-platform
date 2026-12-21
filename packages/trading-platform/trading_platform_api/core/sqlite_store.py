from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from .market_data import PriceBar
from .models import (
    AutomationState,
    OrderProposal,
    ResearchDocument,
    ResearchRun,
    utc_now,
)
from .store import (
    ModelT,
    RecordStore,
    ALL_TIME,
    PublishedWindow,
    bars_as_of,
    prepare_price_bar_batch,
)


class SQLiteStore(RecordStore):
    """Small durable repository for the early agent OS.

    The domain objects are stored as JSON documents. This keeps the first
    persistence layer flexible while the order/risk model is still evolving.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS objects (
                    kind TEXT NOT NULL,
                    id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (kind, id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_objects_kind ON objects(kind)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at)"
            )

            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_schedule_date
                   ON objects(json_extract(payload_json, '$.payload.schedule_date'))
                   WHERE kind = 'task'"""
            )

    def scheduled_jobs(self, agent_id: str, day: str) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT json_extract(payload_json, '$.payload.schedule_job')
                   FROM objects WHERE kind = 'task'
                   AND json_extract(payload_json, '$.payload.schedule_date') = ?
                   AND json_extract(payload_json, '$.agent_id') = ?""",
                (day, agent_id),
            )
            return {row[0] for row in rows if isinstance(row[0], str)}

    def save_price_bars(self, bars: list[PriceBar]) -> list[PriceBar]:
        normalized = [
            bar.model_copy(update={"symbol": bar.symbol.strip().upper()})
            for bar in bars
        ]
        if not normalized:
            return normalized
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = []
            for symbol in {bar.symbol for bar in normalized}:
                rows = conn.execute(
                    "SELECT payload_json FROM objects WHERE kind = 'price_bar' AND id >= ? AND id < ?",
                    (f"{symbol}:", f"{symbol};"),
                )
                # The range can also include a symbol containing a colon.
                current.extend(
                    bar
                    for bar in (PriceBar.model_validate_json(row[0]) for row in rows)
                    if bar.symbol == symbol
                )
            prepared = prepare_price_bar_batch(current, normalized)
            for bar in prepared:
                self._write_object(conn, "price_bar", self._bar_id(bar), bar)
        return prepared

    def list_price_bars(
        self, symbol: str, limit: int | None = 200, as_of: datetime | None = None
    ) -> list[PriceBar]:
        normalized_symbol = symbol.strip().upper()
        bars = [
            bar
            for bar in self._list("price_bar", PriceBar)
            if bar.symbol.upper() == normalized_symbol
        ]
        return bars_as_of(bars, as_of)[-limit if limit is not None else None :]

    def record_research_plan(
        self, run_id: str, proposal: OrderProposal | None, outcome: str
    ) -> tuple[str | None, bool]:
        """Store a plan and its optional proposal together, preserving any existing proposal."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = self._read_object(conn, "research_run", run_id, ResearchRun)
            if run is None:
                raise ValueError("research run not found")
            if run.proposal_id:
                return run.proposal_id, False
            run.proposal_id = proposal.id if proposal else None
            run.bridge_outcome = outcome
            if proposal:
                self._write_object(conn, "proposal", proposal.id, proposal)
            self._write_object(conn, "research_run", run_id, run)
            return run.proposal_id, True

    def list_research_documents(
        self,
        symbol: str,
        kind: str,
        published: PublishedWindow = ALL_TIME,
        limit: int = 50,
    ) -> list[ResearchDocument]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM objects WHERE kind = ? AND id LIKE ?",
                ("research_document", f"{kind}:{symbol.strip().upper()}:%"),
            ).fetchall()
        documents = [
            ResearchDocument.model_validate_json(row["payload_json"]) for row in rows
        ]
        return published.select(documents, symbol, kind, limit)

    def list_research_document_symbols(self, kind: str) -> list[str]:
        """Symbols with at least one stored document of ``kind`` (ids are kind:SYMBOL:hash)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM objects WHERE kind = ? AND id LIKE ?",
                ("research_document", f"{kind}:%"),
            ).fetchall()
        prefix = f"{kind}:"
        return sorted(
            {
                row["id"].split(":")[1]
                for row in rows
                if row["id"].startswith(prefix) and row["id"].count(":") >= 2
            }
        )

    def transition_automation(
        self, state: AutomationState, event: str, actor: str
    ) -> None:
        with self._connect() as conn:
            self._write_object(conn, "automation", "platform", state)
            self._write_audit(
                conn, event, {"actor": actor, **state.model_dump(mode="json")}
            )

    def audit(self, event_type: str, **payload) -> None:
        with self._connect() as conn:
            self._write_audit(conn, event_type, payload)

    @staticmethod
    def _write_audit(conn, event_type, payload):
        conn.execute(
            """
                INSERT INTO audit_events (event_type, payload_json, created_at)
                VALUES (?, ?, ?)
                """,
            (event_type, json.dumps(payload, default=str), utc_now().isoformat()),
        )

    def automation_events(self) -> list[dict]:
        from .store import AUTOMATION_EVENTS

        with self._connect() as conn:
            rows = conn.execute(
                """SELECT event_type, payload_json, created_at FROM audit_events
                   WHERE event_type IN (SELECT value FROM json_each(?)) ORDER BY id""",
                (json.dumps(AUTOMATION_EVENTS),),
            )
            return [
                {
                    "event_type": r["event_type"],
                    "created_at": r["created_at"],
                    "payload": json.loads(r["payload_json"]),
                }
                for r in rows
            ]

    def audit_since(self, cursor: int, since: datetime) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, event_type, payload_json, created_at FROM audit_events
                   WHERE id > ? AND created_at >= ? ORDER BY id""",
                (cursor, since.isoformat()),
            )
            return [
                {
                    "id": row["id"],
                    "event_type": row["event_type"],
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def list_audit_events(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_type, payload_json, created_at
                FROM audit_events
                ORDER BY id ASC
                """
            ).fetchall()
        return [
            {
                "event_type": row["event_type"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def save_fill(self, snapshot, position, ledger):
        with self._connect() as conn:
            self._write_object(conn, "portfolio", "sleeves", ledger)
            self._write_object(conn, "position", position.symbol.upper(), position)
            self._write_object(conn, "broker_order", snapshot.broker_order_id, snapshot)

    def _put(self, kind: str, object_id: str, model: BaseModel) -> None:
        with self._connect() as conn:
            self._write_object(conn, kind, object_id, model)

    @staticmethod
    def _write_object(
        conn: sqlite3.Connection, kind: str, object_id: str, model: BaseModel
    ) -> None:
        conn.execute(
            """
            INSERT INTO objects (kind, id, payload_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(kind, id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (kind, object_id, model.model_dump_json(), utc_now().isoformat()),
        )

    def _get(
        self, kind: str, object_id: str, model_type: type[ModelT]
    ) -> ModelT | None:
        with self._connect() as conn:
            return self._read_object(conn, kind, object_id, model_type)

    @staticmethod
    def _read_object(
        conn: sqlite3.Connection, kind: str, object_id: str, model_type: type[ModelT]
    ) -> ModelT | None:
        row = conn.execute(
            "SELECT payload_json FROM objects WHERE kind = ? AND id = ?",
            (kind, object_id),
        ).fetchone()
        if row is None:
            return None
        return model_type.model_validate_json(row["payload_json"])

    def _list(self, kind: str, model_type: type[ModelT]) -> list[ModelT]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM objects WHERE kind = ?",
                (kind,),
            ).fetchall()
        return [model_type.model_validate_json(row["payload_json"]) for row in rows]

    def _add_new(self, kind: str, items: list[tuple[str, BaseModel]]) -> int:
        if not items:
            return 0
        added = 0
        with self._connect() as conn:
            for object_id, model in items:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO objects (kind, id, payload_json, updated_at) VALUES (?, ?, ?, ?)",
                    (kind, object_id, model.model_dump_json(), utc_now().isoformat()),
                )
                added += cursor.rowcount
        return added

    def _bar_id(self, bar: PriceBar) -> str:
        return f"{bar.symbol.upper()}:{bar.timestamp.isoformat()}"
