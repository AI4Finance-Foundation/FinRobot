"""Query-plan, zero-redundant-parse, concurrency, and migration tests for RunStore optimizations."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import finrobot.run_store as run_store_mod
from finrobot.events import RunCompleted, RunStarted, StepStarted
from finrobot.run_store import RunStore, _RUN_SELECT_COLUMNS


def _explain(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return " | ".join(str(r[3]) for r in rows)


@pytest.mark.asyncio
async def test_explain_query_plans_avoid_full_scans_and_temp_btrees(tmp_path: Path) -> None:
    """Verify every hot RunStore query hits its target index with zero TEMP B-TREE sorts."""
    store = RunStore(tmp_path / "runs.db")
    try:
        rec = await store.create_run("equity_research", "AAPL")
        await store.append_event(
            rec.run_id,
            RunStarted(
                event="run.started",
                run_id=rec.run_id,
                pipeline_type="equity_research",
                ticker="AAPL",
                total_steps=1,
            ),
        )
        await store.add_artifact(
            rec.run_id,
            artifact_type="equity_research",
            format="json",
            file_path="/api/artifacts/a1",
        )
        await store.close()

        conn = sqlite3.connect(tmp_path / "runs.db")
        try:
            rcols = run_store_mod._RUN_SELECT_COLUMNS_QUALIFIED
            latest_plan = _explain(
                conn,
                f"SELECT {rcols} FROM runs r "
                f"JOIN ("
                f"SELECT run_id, "
                f"ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY created_at DESC) AS rn "
                f"FROM runs WHERE ticker IN (?, ?)"
                f") latest ON r.run_id = latest.run_id WHERE latest.rn = 1",
                ("AAPL", "MSFT"),
            )
            assert "idx_runs_ticker_created" in latest_plan
            assert "TEMP B-TREE" not in latest_plan

            reconcile_plan = _explain(
                conn,
                "SELECT run_id FROM runs WHERE status IN ('created', 'running')",
            )
            assert "idx_runs_status_completed" in reconcile_plan
            assert "COVERING INDEX" in reconcile_plan

            active_list_plan = _explain(
                conn,
                f"SELECT {_RUN_SELECT_COLUMNS} FROM runs "
                f"WHERE status IN (?, ?) ORDER BY created_at DESC LIMIT ?",
                ("created", "running", 50),
            )
            assert "idx_runs_status_completed" in active_list_plan
            assert "SCAN runs" not in active_list_plan

            prune_plan = _explain(
                conn,
                "DELETE FROM run_events WHERE run_id IN ("
                "SELECT run_id FROM runs "
                "WHERE status IN ('completed', 'failed', 'cancelled') "
                "AND completed_at IS NOT NULL AND completed_at < ?)",
                ("2026-01-01T00:00:00+00:00",),
            )
            assert "idx_runs_status_completed" in prune_plan
            assert "COVERING INDEX" in prune_plan
            assert "idx_events_run" in prune_plan
            assert "SCAN runs" not in prune_plan

            events_plan = _explain(
                conn,
                "SELECT seq, event, created_at FROM run_events "
                "WHERE run_id = ? AND seq > ? ORDER BY seq ASC",
                (rec.run_id, 0),
            )
            assert "idx_events_run" in events_plan
            assert "TEMP B-TREE" not in events_plan

            remove_art_plan = _explain(
                conn,
                "DELETE FROM run_artifacts WHERE file_path = ?",
                ("/api/artifacts/a1",),
            )
            assert "idx_run_artifacts_file_path" in remove_art_plan
            assert "SCAN run_artifacts" not in remove_art_plan

            list_art_plan = _explain(
                conn,
                "SELECT artifact_type, format, file_path, created_at "
                "FROM run_artifacts WHERE run_id = ? ORDER BY created_at ASC",
                (rec.run_id,),
            )
            assert "idx_run_artifacts_run_created" in list_art_plan
            assert "TEMP B-TREE" not in list_art_plan
        finally:
            conn.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_latest_runs_by_ticker_parses_only_one_json_per_ticker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Window-function filtering ensures json.loads runs once per matching ticker, not once per historical row."""
    db_path = tmp_path / "history.db"
    store = RunStore(db_path)
    try:
        await store._ensure_connection()
        conn = await store._ensure_connection()
        base = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
        payload = json.dumps({"score": 42, "notes": "x" * 1000})
        rows = []
        tickers = [f"T{i:03d}" for i in range(20)]
        for ti, tkr in enumerate(tickers):
            for r in range(25):
                ts = (base + timedelta(hours=r)).isoformat()
                rid = f"run_{tkr}_{r:02d}"
                rows.append(
                    (
                        rid,
                        "equity_research",
                        tkr,
                        "completed",
                        ts,
                        ts,
                        12.0,
                        "ok",
                        payload,
                        None,
                        "en",
                        None,
                    )
                )
        # Also insert a tied timestamp pair for T000 to ensure exactly 1 record is returned
        tie_ts = (base + timedelta(hours=30)).isoformat()
        rows.append(
            (
                "run_T000_tie_a",
                "equity_research",
                "T000",
                "completed",
                tie_ts,
                tie_ts,
                10.0,
                "ok",
                payload,
                None,
                "en",
                None,
            )
        )
        rows.append(
            (
                "run_T000_tie_b",
                "equity_research",
                "T000",
                "completed",
                tie_ts,
                tie_ts,
                10.0,
                "ok",
                payload,
                None,
                "en",
                None,
            )
        )
        await conn.executemany("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        await conn.commit()

        decode_calls = 0
        real_loads = json.loads

        def counting_loads(s: str | bytes | bytearray, *args: Any, **kwargs: Any) -> Any:
            nonlocal decode_calls
            decode_calls += 1
            return real_loads(s, *args, **kwargs)

        monkeypatch.setattr(run_store_mod.json, "loads", counting_loads)

        # Include lowercase duplicates and a missing ticker
        result = await store.latest_runs_by_ticker(
            [t.lower() for t in tickers] + tickers + ["MISSING"]
        )
        assert len(result) == 20
        assert "MISSING" not in result
        assert decode_calls == 20
        for tkr in tickers:
            assert result[tkr].ticker == tkr
        assert result["T000"].run_id in {"run_T000_tie_a", "run_T000_tie_b"}
        assert await store.latest_runs_by_ticker([]) == {}
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_append_event_uses_single_returning_statement_and_is_concurrent_safe(
    tmp_path: Path,
) -> None:
    """append_event uses INSERT ... RETURNING seq (1 SQL statement), stays monotonic under concurrency, and preserves BUG-034."""
    store = RunStore(tmp_path / "events.db")
    try:
        r1 = await store.create_run("dcf", "AAPL")
        r2 = await store.create_run("dcf", "MSFT")
        conn = await store._ensure_connection()

        traced_sql: list[str] = []

        def _trace(sql: str) -> None:
            traced_sql.append(sql.strip())

        await conn.set_trace_callback(_trace)
        try:
            seq1 = await store.append_event(
                r1.run_id,
                RunStarted(
                    event="run.started",
                    run_id=r1.run_id,
                    pipeline_type="dcf",
                    ticker="AAPL",
                    total_steps=1,
                ),
            )
            seq2 = await store.append_event(
                r1.run_id,
                StepStarted(
                    event="step.started",
                    run_id=r1.run_id,
                    step=1,
                    total=1,
                    name="compute",
                ),
            )
            seq_other = await store.append_event(
                r2.run_id,
                RunStarted(
                    event="run.started",
                    run_id=r2.run_id,
                    pipeline_type="dcf",
                    ticker="MSFT",
                    total_steps=1,
                ),
            )
        finally:
            await conn.set_trace_callback(None)

        assert (seq1, seq2, seq_other) == (1, 2, 1)
        insert_stmts = [s for s in traced_sql if "INSERT INTO run_events" in s]
        select_stmts = [s for s in traced_sql if "SELECT seq FROM run_events" in s]
        assert len(insert_stmts) == 3
        assert all("RETURNING seq" in s for s in insert_stmts)
        assert select_stmts == []

        # Concurrent appends serialize cleanly on the shared aiosqlite connection
        seqs = await asyncio.gather(
            *(
                store.append_event(
                    r1.run_id,
                    StepStarted(
                        event="step.started",
                        run_id=r1.run_id,
                        step=k,
                        total=25,
                        name=f"step-{k}",
                    ),
                )
                for k in range(25)
            )
        )
        assert sorted(seqs) == list(range(3, 28))

        # BUG-034 invariant: terminal event is visible in run_events BEFORE status flips to terminal
        seen_event_before_status = False
        real_update = store.update_run

        async def spy_update(run_id: str, **kwargs: Any) -> None:
            nonlocal seen_event_before_status
            evts = await store.get_events_after(run_id, 0)
            if any(e.event.get("event") == "run.completed" for e in evts):
                seen_event_before_status = True
            await real_update(run_id, **kwargs)

        store.update_run = spy_update  # type: ignore[method-assign]
        await store.finish_run(
            r1.run_id,
            RunCompleted(
                event="run.completed",
                run_id=r1.run_id,
                ticker="AAPL",
                duration_s=1.5,
                result_url="/api/artifacts/art_1",
            ),
            status="completed",
            completed_at="2026-06-01T00:00:00+00:00",
            duration_s=1.5,
        )
        assert seen_event_before_status is True
        done = await store.get_run(r1.run_id)
        assert done is not None and done.status == "completed"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_legacy_db_upgrade_adds_all_new_indexes_and_works_end_to_end(tmp_path: Path) -> None:
    """An on-disk legacy DB lacking new columns/indexes upgrades cleanly and executes optimized queries."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE runs (
                run_id        TEXT PRIMARY KEY,
                pipeline_type TEXT NOT NULL,
                ticker        TEXT NOT NULL,
                status        TEXT NOT NULL CHECK (status IN ('created', 'running', 'completed', 'failed')),
                created_at    TEXT NOT NULL,
                completed_at  TEXT,
                duration_s    REAL,
                result_text   TEXT,
                result_json   TEXT,
                error         TEXT
            );
            CREATE TABLE run_events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id     TEXT NOT NULL REFERENCES runs(run_id),
                seq        INTEGER NOT NULL,
                event      TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE run_artifacts (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id        TEXT NOT NULL REFERENCES runs(run_id),
                artifact_type TEXT NOT NULL,
                format        TEXT NOT NULL,
                file_path     TEXT,
                created_at    TEXT NOT NULL
            );
            INSERT INTO runs (run_id, pipeline_type, ticker, status, created_at, completed_at, result_json)
            VALUES
                ('old_1', 'research', 'NVDA', 'completed', '2026-01-01T00:00:00+00:00', '2026-01-01T00:01:00+00:00', '{"v":1}'),
                ('old_2', 'research', 'NVDA', 'running', '2026-01-02T00:00:00+00:00', NULL, NULL);
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = RunStore(db_path)
    try:
        latest = await store.latest_runs_by_ticker(["nvda"])
        assert list(latest.keys()) == ["NVDA"]
        assert latest["NVDA"].run_id == "old_2"
        assert latest["NVDA"].language is None
        assert latest["NVDA"].source_artifact_id is None

        seq = await store.append_event(
            "old_2",
            StepStarted(
                event="step.started",
                run_id="old_2",
                step=1,
                total=2,
                name="collect",
            ),
        )
        assert seq == 1
        reconciled = await store.reconcile_orphaned_runs()
        assert reconciled == 1
        assert await store.get_events_after("old_2", 1)
    finally:
        await store.close()

    # Verify all new indexes exist after migration
    check_conn = sqlite3.connect(db_path)
    try:
        names = {
            r[0]
            for r in check_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert {
            "idx_runs_ticker",
            "idx_runs_ticker_created",
            "idx_runs_created",
            "idx_runs_status_completed",
            "idx_events_run",
            "idx_run_artifacts_run",
            "idx_run_artifacts_run_created",
            "idx_run_artifacts_file_path",
        } <= names
    finally:
        check_conn.close()
