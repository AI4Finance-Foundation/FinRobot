"""Differential equivalence, edge-case, and bounded-memory tests for audit persistence."""

from __future__ import annotations

import json
import os
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from finrobot.audit.persistence import (
    _READ_CHUNK_BYTES,
    SessionSummary,
    _summarize_session_file,
    list_sessions,
    prune_sessions,
)


def _reference_summarize(path: Path) -> SessionSummary | None:
    """Simple line-by-line reference implementation matching baseline semantics."""
    title = ""
    created_at = ""
    last_active_at = ""
    turn_count = 0
    model = "unknown"
    user_id = "local"
    ticker: str | None = None

    with open(path, "rb") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                evt: Any = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(evt, dict):
                continue
            event_type = evt.get("event")
            ts: str = evt.get("timestamp", "")
            data: Any = evt.get("data", {})
            last_active_at = ts
            if event_type == "session_start":
                created_at = ts
                if isinstance(data, dict):
                    model = str(data.get("model", model))
                    user_id = str(data.get("user_id", user_id))
                    if data.get("ticker"):
                        ticker = str(data["ticker"])
            elif event_type == "context":
                if ticker is None and isinstance(data, dict):
                    bundle = data.get("context_bundle")
                    if isinstance(bundle, dict) and bundle.get("ticker"):
                        ticker = str(bundle["ticker"])
            elif event_type == "user_msg":
                turn_count += 1
                if not title and isinstance(data, dict):
                    title = str(data.get("text") or "")[:60]

    if not created_at:
        return None
    return SessionSummary(
        session_id=path.stem,
        title=title or "(无标题)",
        created_at=created_at,
        last_active_at=last_active_at,
        turn_count=turn_count,
        model=model,
        user_id=user_id,
        ticker=ticker,
    )


def _write_jsonl(path: Path, events: list[dict[str, Any]], *, ensure_ascii: bool = False) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for evt in events:
            fh.write(json.dumps(evt, ensure_ascii=ensure_ascii) + "\n")


def test_differential_equivalence_rich_transcripts(tmp_path: Path) -> None:
    """Verify exact equivalence across UTF-8, escapes, quotes, deep nesting, and key ordering."""
    events: list[dict[str, Any]] = [
        {
            "timestamp": "2026-06-01T00:00:00+00:00",
            "session_id": "rich-1",
            "event": "session_start",
            "data": {"user_id": "alice", "model": "gpt-test", "ticker": "NVDA"},
        },
        {
            "timestamp": "2026-06-01T00:00:01+00:00",
            "session_id": "rich-1",
            "event": "context",
            "data": {"context_bundle": {"ticker": "AAPL", "locale": "zh-CN"}},
        },
        {
            "timestamp": "2026-06-01T00:00:02+00:00",
            "session_id": "rich-1",
            "event": "user_msg",
            "data": {"text": '分析英伟达 "Blackwell" Q1 营收与自由现金流敏感性 — ' + "长文本" * 30},
        },
        {
            "timestamp": "2026-06-01T00:00:03+00:00",
            "session_id": "rich-1",
            "event": "tool_call",
            "data": {
                "tool_name": "get_financials",
                "args": {"ticker": "NVDA", "periods": [1, 2, 3]},
            },
        },
        {
            "timestamp": "2026-06-01T00:00:04+00:00",
            "session_id": "rich-1",
            "event": "tool_result",
            "data": {
                "tool_use_id": "tc-1",
                "result": {
                    "note": 'Path C:\\Users\\test\\nline1\\nline2 "quoted" \\"nested\\" \u4e2d\u6587',
                    "rows": [
                        {
                            "date": "2025-Q1",
                            "revenue": 131500000,
                            "ok": True,
                            "flag": False,
                            "extra": None,
                        },
                        {
                            "date": "2025-Q2",
                            "revenue": -0.0,
                            "sci": 1.25e-4,
                            "arr": [1, 2, {"k": "v"}],
                        },
                    ],
                },
            },
        },
        {
            "timestamp": "2026-06-01T00:00:05+00:00",
            "session_id": "rich-1",
            "event": "assistant_text",
            "data": {"text": 'Multi-line markdown:\n- Item 1\n- Item 2 with \\"quotes\\" and 😀'},
        },
        {
            "timestamp": "2026-06-01T00:00:06+00:00",
            "session_id": "rich-1",
            "event": "user_msg",
            "data": {"text": "Second question"},
        },
        {
            "timestamp": "2026-06-01T00:00:07+00:00",
            "session_id": "rich-1",
            "event": "error",
            "data": {"message": "transient timeout"},
        },
        {
            "timestamp": "2026-06-01T00:00:08+00:00",
            "session_id": "rich-1",
            "event": "session_end",
            "data": {"turns": 2},
        },
    ]

    for ensure_ascii in (False, True):
        p = tmp_path / f"rich_{ensure_ascii}.jsonl"
        _write_jsonl(p, events, ensure_ascii=ensure_ascii)
        assert _summarize_session_file(p) == _reference_summarize(p)


def test_malformed_lines_control_chars_invalid_escapes_and_utf8(tmp_path: Path) -> None:
    """Verify malformed JSON, unescaped control bytes, invalid escapes, and invalid UTF-8 are skipped."""
    p = tmp_path / "corrupt_mix.jsonl"
    valid_start = json.dumps(
        {
            "timestamp": "2026-06-01T01:00:00+00:00",
            "session_id": "corrupt_mix",
            "event": "session_start",
            "data": {"user_id": "u1", "model": "test-m"},
        }
    ).encode("utf-8")
    valid_user1 = json.dumps(
        {
            "timestamp": "2026-06-01T01:00:01+00:00",
            "session_id": "corrupt_mix",
            "event": "user_msg",
            "data": {"text": "Valid turn 1"},
        }
    ).encode("utf-8")
    valid_asst = json.dumps(
        {
            "timestamp": "2026-06-01T01:00:05+00:00",
            "session_id": "corrupt_mix",
            "event": "assistant_text",
            "data": {"text": "Clean answer"},
        }
    ).encode("utf-8")

    # Reordered keys (non-canonical order) valid line
    reordered_valid = json.dumps(
        {
            "data": {"text": "Reordered keys turn"},
            "event": "user_msg",
            "session_id": "corrupt_mix",
            "timestamp": "2026-06-01T01:00:06+00:00",
        }
    ).encode("utf-8")

    # Lines that MUST be skipped without corrupting turn_count or last_active_at
    bad_unescaped_tab = (
        b'{"timestamp": "2026-06-01T01:99:00+00:00", "session_id": "corrupt_mix", '
        b'"event": "user_msg", "data": {"text": "bad\ttab"}}\n'
    )
    bad_nul = (
        b'{"timestamp": "2026-06-01T01:99:01+00:00", "session_id": "corrupt_mix", '
        b'"event": "user_msg", "data": {"text": "bad\x00nul"}}\n'
    )
    bad_escape = (
        b'{"timestamp": "2026-06-01T01:99:02+00:00", "session_id": "corrupt_mix", '
        b'"event": "user_msg", "data": {"text": "bad\\x22esc"}}\n'
    )
    bad_u_escape = (
        b'{"timestamp": "2026-06-01T01:99:03+00:00", "session_id": "corrupt_mix", '
        b'"event": "user_msg", "data": {"text": "bad\\u123G"}}\n'
    )
    bad_utf8 = (
        b'{"timestamp": "2026-06-01T01:99:04+00:00", "session_id": "corrupt_mix", '
        b'"event": "user_msg", "data": {"text": "bad\xff\xfeutf8"}}\n'
    )
    bad_truncated = (
        b'{"timestamp": "2026-06-01T01:99:05+00:00", "session_id": "corrupt_mix", '
        b'"event": "user_msg", "data": {"text": "truncated'
    )
    non_dict_lines = b'123\n"hello"\n[1, 2, 3]\nnull\n'

    # Note: chunk 1 has bad_unescaped_tab (forces fallback for chunk 1); put a second
    # valid chunk after > 128 KiB to also test chunk 2 independent scanning!
    filler = json.dumps(
        {
            "timestamp": "2026-06-01T01:00:04+00:00",
            "session_id": "corrupt_mix",
            "event": "tool_result",
            "data": {"blob": "A" * (_READ_CHUNK_BYTES + 5000)},
        }
    ).encode("utf-8")

    with open(p, "wb") as fh:
        fh.write(b"\n" + valid_start + b"\n")
        fh.write(bad_unescaped_tab)
        fh.write(valid_user1 + b"\n")
        fh.write(filler + b"\n")
        fh.write(bad_nul + bad_escape + bad_u_escape + bad_utf8 + bad_truncated + b"\n")
        fh.write(non_dict_lines)
        # Put clean chunk after corrupt chunk so fast path is exercised too
        fh.write(valid_asst + b"\n" + reordered_valid)

    # Reference also tolerates bad UTF-8 and non-dict JSON lines
    got = _summarize_session_file(p)
    ref = _reference_summarize(p)
    assert got == ref
    assert got is not None
    assert got.turn_count == 2
    assert got.last_active_at == "2026-06-01T01:00:06+00:00"
    assert got.title == "Valid turn 1"


def test_chunk_boundary_straddling_lines(tmp_path: Path) -> None:
    """Verify lines straddling _READ_CHUNK_BYTES boundaries are neither split nor duplicated."""
    p = tmp_path / "straddle.jsonl"
    _write_jsonl(
        p,
        [
            {
                "timestamp": "2026-06-02T01:00:00+00:00",
                "session_id": "straddle",
                "event": "session_start",
                "data": {"user_id": "local", "model": "m1", "ticker": "NVDA"},
            },
            {
                "timestamp": "2026-06-02T01:00:01+00:00",
                "session_id": "straddle",
                "event": "user_msg",
                "data": {"text": "First prompt"},
            },
            {
                "timestamp": "2026-06-02T01:00:02+00:00",
                "session_id": "straddle",
                "event": "tool_result",
                "data": {"blob": "B" * (_READ_CHUNK_BYTES - 40)},
            },
            {
                "timestamp": "2026-06-02T01:00:03+00:00",
                "session_id": "straddle",
                "event": "user_msg",
                "data": {"text": "Straddling prompt"},
            },
            {
                "timestamp": "2026-06-02T01:00:04+00:00",
                "session_id": "straddle",
                "event": "tool_result",
                "data": {"blob": "C" * (_READ_CHUNK_BYTES + 500)},
            },
            {
                "timestamp": "2026-06-02T01:00:05+00:00",
                "session_id": "straddle",
                "event": "user_msg",
                "data": {"text": "Trailing prompt without newline"},
            },
        ],
    )
    # Strip final newline so trailing line is handled via leftover path
    raw = p.read_bytes().rstrip(b"\n")
    p.write_bytes(raw)

    got = _summarize_session_file(p)
    ref = _reference_summarize(p)
    assert got == ref
    assert got is not None
    assert got.turn_count == 3
    assert got.last_active_at == "2026-06-02T01:00:05+00:00"
    assert got.title == "First prompt"


def test_oversized_single_line_and_missing_trailing_newline(tmp_path: Path) -> None:
    """Verify lines larger than _READ_CHUNK_BYTES and EOF without newline are handled."""
    p = tmp_path / "huge_line.jsonl"
    huge_payload = "X" * (_READ_CHUNK_BYTES * 2 + 1234)
    lines = [
        json.dumps(
            {
                "timestamp": "2026-06-02T00:00:00+00:00",
                "session_id": "huge_line",
                "event": "session_start",
                "data": {"user_id": "local", "model": "m1", "ticker": "MSFT"},
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-06-02T00:00:01+00:00",
                "session_id": "huge_line",
                "event": "user_msg",
                "data": {"text": "Huge prompt " + huge_payload},
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-06-02T00:00:02+00:00",
                "session_id": "huge_line",
                "event": "assistant_text",
                "data": {"text": "Done"},
            }
        ),
    ]
    # Write without trailing newline on the final line
    p.write_text("\n".join(lines), encoding="utf-8")

    got = _summarize_session_file(p)
    ref = _reference_summarize(p)
    assert got == ref
    assert got is not None
    assert got.turn_count == 1
    assert got.ticker == "MSFT"
    assert got.last_active_at == "2026-06-02T00:00:02+00:00"


def test_context_mid_session_ticker_and_user_id_early_exit(tmp_path: Path) -> None:
    """Verify mid-session context ticker fallback and user_id early-exit."""
    p = tmp_path / "mid_ticker.jsonl"
    _write_jsonl(
        p,
        [
            {
                "timestamp": "2026-06-03T00:00:00+00:00",
                "session_id": "mid_ticker",
                "event": "session_start",
                "data": {"user_id": "alice", "model": "m1"},
            },
            {
                "timestamp": "2026-06-03T00:00:01+00:00",
                "session_id": "mid_ticker",
                "event": "context",
                "data": {"context_bundle": {"ticker": "TSLA"}},
            },
            {
                "timestamp": "2026-06-03T00:00:02+00:00",
                "session_id": "mid_ticker",
                "event": "user_msg",
                "data": {"text": "Analyze TSLA"},
            },
        ],
    )

    # Matching user_id picks up ticker from context
    s_match = _summarize_session_file(p, filter_user_id="alice", filter_ticker_norm="TSLA")
    assert s_match is not None
    assert s_match.ticker == "TSLA"

    # Non-matching ticker returns None
    assert _summarize_session_file(p, filter_user_id="alice", filter_ticker_norm="NVDA") is None

    # Non-matching user_id exits early without reading past line 1
    read_bytes = 0
    real_open = open

    class _CountingReader:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _CountingReader:
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.close()

        def readline(self, size: int = -1) -> bytes:
            nonlocal read_bytes
            data = self._inner.readline(size)
            read_bytes += len(data)
            return data

        def read(self, size: int = -1) -> bytes:
            nonlocal read_bytes
            data = self._inner.read(size)
            read_bytes += len(data)
            return data

    import finrobot.audit.persistence as pers

    had_open = hasattr(pers, "open")
    orig_open = getattr(pers, "open", None)
    try:
        pers.open = lambda file, mode="r", *a, **kw: _CountingReader(  # type: ignore[assignment, misc]
            real_open(file, mode, *a, **kw)
        )
        res = _summarize_session_file(p, filter_user_id="bob")
    finally:
        if had_open:
            pers.open = orig_open  # type: ignore[attr-defined]
        else:
            delattr(pers, "open")

    assert res is None
    # Should only have read line 1 (session_start), not the entire file
    assert read_bytes < p.stat().st_size


def test_session_start_on_later_line_user_id_mismatch(tmp_path: Path) -> None:
    """If session_start appears on line 2+ with non-matching user_id, fast scan returns None."""
    p = tmp_path / "late_start.jsonl"
    _write_jsonl(
        p,
        [
            {
                "timestamp": "2026-06-04T00:00:00+00:00",
                "session_id": "late_start",
                "event": "context",
                "data": {"context_bundle": {"ticker": "SPY"}},
            },
            {
                "timestamp": "2026-06-04T00:00:01+00:00",
                "session_id": "late_start",
                "event": "session_start",
                "data": {"user_id": "other_user", "model": "m1"},
            },
            {
                "timestamp": "2026-06-04T00:00:02+00:00",
                "session_id": "late_start",
                "event": "user_msg",
                "data": {"text": "Hello"},
            },
        ],
    )
    assert _summarize_session_file(p, filter_user_id="alice") is None
    assert _summarize_session_file(p, filter_user_id="other_user") == _reference_summarize(p)


def test_list_sessions_and_prune_sessions_large_excess(tmp_path: Path) -> None:
    """Verify list_sessions filters and prune_sessions both small (<=32) and large (>32) excess."""
    # Missing directory returns [] / 0
    missing = tmp_path / "does_not_exist"
    assert list_sessions(base_dir=missing) == []
    assert prune_sessions(max_sessions=10, base_dir=missing) == 0

    # Create 50 sessions (excess > 32 exercises the full sort branch in prune_sessions)
    for i in range(50):
        sid = f"s-{i:03d}"
        p = tmp_path / f"{sid}.jsonl"
        _write_jsonl(
            p,
            [
                {
                    "timestamp": f"2026-06-01T00:{i:02d}:00+00:00",
                    "session_id": sid,
                    "event": "session_start",
                    "data": {"user_id": "u_even" if i % 2 == 0 else "u_odd", "model": "m"},
                },
                {
                    "timestamp": f"2026-06-01T01:{i:02d}:00+00:00",
                    "session_id": sid,
                    "event": "user_msg",
                    "data": {"text": f"Prompt {i}"},
                },
            ],
        )
        mtime = 1_700_000_000 + i * 10
        os.utime(p, (mtime, mtime))

    # Non-jsonl file must be ignored by both list_sessions and prune_sessions
    (tmp_path / "notes.txt").write_text("ignore", encoding="utf-8")

    all_u_even = list_sessions(user_id="u_even", base_dir=tmp_path)
    assert len(all_u_even) == 25
    assert all(s.user_id == "u_even" for s in all_u_even)
    # Sorted newest-first by last_active_at
    assert all_u_even[0].session_id == "s-048"
    assert all_u_even[-1].session_id == "s-000"

    limited = list_sessions(limit=5, base_dir=tmp_path)
    assert [s.session_id for s in limited] == ["s-049", "s-048", "s-047", "s-046", "s-045"]

    # Prune 50 down to 5 (excess = 45 > 32)
    deleted = prune_sessions(max_sessions=5, base_dir=tmp_path)
    assert deleted == 45
    remaining = sorted(p.stem for p in tmp_path.glob("*.jsonl"))
    assert remaining == ["s-045", "s-046", "s-047", "s-048", "s-049"]
    assert (tmp_path / "notes.txt").exists()

    # Prune 5 down to 3 (excess = 2 <= 32 -> heapq.nsmallest branch)
    deleted_small = prune_sessions(max_sessions=3, base_dir=tmp_path)
    assert deleted_small == 2
    assert sorted(p.stem for p in tmp_path.glob("*.jsonl")) == ["s-047", "s-048", "s-049"]

    with pytest.raises(ValueError):
        prune_sessions(max_sessions=0, base_dir=tmp_path)


def test_bounded_peak_memory_large_transcript(tmp_path: Path) -> None:
    """Streaming summary of a multi-megabyte transcript stays bounded in memory."""
    p = tmp_path / "large_mem.jsonl"
    big_text = "Detailed valuation breakdown and peer multiples. " * 200  # ~9.8 KiB
    with open(p, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(
            json.dumps(
                {
                    "timestamp": "2026-06-05T00:00:00+00:00",
                    "session_id": "large_mem",
                    "event": "session_start",
                    "data": {"user_id": "local", "model": "m1", "ticker": "NVDA"},
                }
            )
            + "\n"
        )
        for turn in range(400):
            ts = f"2026-06-05T00:{turn // 60:02d}:{turn % 60:02d}+00:00"
            fh.write(
                json.dumps(
                    {
                        "timestamp": ts,
                        "session_id": "large_mem",
                        "event": "user_msg",
                        "data": {"text": f"Turn {turn}"},
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "timestamp": ts,
                        "session_id": "large_mem",
                        "event": "assistant_text",
                        "data": {"text": big_text},
                    }
                )
                + "\n"
            )

    assert p.stat().st_size > 4_000_000

    tracemalloc.start()
    try:
        summary = _summarize_session_file(p)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert summary is not None
    assert summary.turn_count == 400
    assert summary.ticker == "NVDA"
    # Peak Python heap allocation must remain well below file size (bounded chunking)
    assert peak_bytes < 2 * 1024 * 1024


def test_trailing_escaped_quote_rejected_and_valid_escaped_backslash_accepted(
    tmp_path: Path,
) -> None:
    """Malformed trailing `\\"` must not match the fast path, while valid `\\\\"` still works."""
    p = tmp_path / "escaped_quote.jsonl"
    valid_start = (
        b'{"timestamp": "2026-06-06T00:00:00+00:00", "session_id": "escaped_quote", '
        b'"event": "session_start", "data": {"user_id": "local", "model": "m1"}}\n'
    )
    valid_user1 = (
        b'{"timestamp": "2026-06-06T00:00:01+00:00", "session_id": "escaped_quote", '
        b'"event": "user_msg", "data": {"text": "Valid first question"}}\n'
    )
    # Malformed trailing \" on both assistant_text and user_msg
    bad_asst_trailing_quote = (
        b'{"timestamp": "2026-06-06T99:00:00+00:00", "session_id": "escaped_quote", '
        b'"event": "assistant_text", "data": {"text": "abc\\"}}\n'
    )
    bad_user_trailing_quote = (
        b'{"timestamp": "2026-06-06T99:00:01+00:00", "session_id": "escaped_quote", '
        b'"event": "user_msg", "data": {"text": "abc\\"}}\n'
    )
    # Valid trailing escaped backslash before closing quote
    valid_trailing_backslash = (
        b'{"timestamp": "2026-06-06T00:00:02+00:00", "session_id": "escaped_quote", '
        b'"event": "assistant_text", "data": {"text": "path\\\\"}}\n'
    )
    p.write_bytes(
        valid_start
        + valid_user1
        + bad_asst_trailing_quote
        + bad_user_trailing_quote
        + valid_trailing_backslash
    )

    got = _summarize_session_file(p)
    ref = _reference_summarize(p)
    assert got == ref
    assert got is not None
    assert got.turn_count == 1
    assert got.last_active_at == "2026-06-06T00:00:02+00:00"

    # Also verify list_sessions handles the file cleanly when title is still empty
    p_empty_title = tmp_path / "escaped_quote_empty_title.jsonl"
    p_empty_title.write_bytes(
        valid_start
        + bad_user_trailing_quote
        + (
            b'{"timestamp": "2026-06-06T00:00:03+00:00", "session_id": "escaped_quote_empty_title", '
            b'"event": "user_msg", "data": {"text": "Real prompt"}}\n'
        )
    )
    listed = list_sessions(base_dir=tmp_path)
    by_id = {s.session_id: s for s in listed}
    assert "escaped_quote_empty_title" in by_id
    assert by_id["escaped_quote_empty_title"] == _reference_summarize(p_empty_title)
    assert by_id["escaped_quote_empty_title"].turn_count == 1
    assert by_id["escaped_quote_empty_title"].title == "Real prompt"


def test_unescaped_newline_inside_string_not_matched_across_lines(tmp_path: Path) -> None:
    """Unescaped literal `\\n` inside a JSON string must not bridge lines in `_FAST_JSONL_LINE_B`."""
    p = tmp_path / "split_newline.jsonl"
    valid_start = (
        b'{"timestamp": "2026-06-07T00:00:00+00:00", "session_id": "split_newline", '
        b'"event": "session_start", "data": {"user_id": "local", "model": "m1"}}\n'
    )
    bad_split_asst = (
        b'{"timestamp": "2026-06-07T99:00:00+00:00", "session_id": "split_newline", '
        b'"event": "assistant_text", "data": {"text": "unterminated\nstill_inside"}}\n'
    )
    bad_split_user = (
        b'{"timestamp": "2026-06-07T99:00:01+00:00", "session_id": "split_newline", '
        b'"event": "user_msg", "data": {"text": "unterminated\nstill_inside"}}\n'
    )
    valid_user = (
        b'{"timestamp": "2026-06-07T00:00:05+00:00", "session_id": "split_newline", '
        b'"event": "user_msg", "data": {"text": "Valid turn"}}\n'
    )
    p.write_bytes(valid_start + bad_split_asst + bad_split_user + valid_user)

    got = _summarize_session_file(p)
    ref = _reference_summarize(p)
    assert got == ref
    assert got is not None
    assert got.turn_count == 1
    assert got.last_active_at == "2026-06-07T00:00:05+00:00"
    assert got.title == "Valid turn"


def test_double_braced_invalid_json_skipped_and_fast_decode_handles_decode_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Invalid double-braced `{{}}` JSON must be rejected; `_scan_body_fast` never crashes on bad JSON."""
    import finrobot.audit.persistence as pers
    from finrobot.audit.persistence import (
        _FAST_JSONL_LINE_B,
        _SummaryState,
        _scan_body_fast,
    )

    bad_double_brace = (
        b'{"timestamp": "2026-06-08T99:00:00+00:00", "session_id": "dbl_brace", '
        b'"event": "user_msg", "data": {"a": {"b": {{}}}}}'
    )
    assert _FAST_JSONL_LINE_B.search(b"\n" + bad_double_brace + b"\n") is None

    p = tmp_path / "dbl_brace.jsonl"
    valid_start = (
        b'{"timestamp": "2026-06-08T00:00:00+00:00", "session_id": "dbl_brace", '
        b'"event": "session_start", "data": {"user_id": "local", "model": "m1"}}\n'
    )
    valid_asst = (
        b'{"timestamp": "2026-06-08T00:00:05+00:00", "session_id": "dbl_brace", '
        b'"event": "assistant_text", "data": {"text": "Clean"}}\n'
    )
    p.write_bytes(valid_start + bad_double_brace + b"\n" + valid_asst)

    got = _summarize_session_file(p)
    ref = _reference_summarize(p)
    assert got == ref
    assert got is not None
    assert got.turn_count == 0
    assert got.last_active_at == "2026-06-08T00:00:05+00:00"

    # Defense-in-depth: if loads() fails inside _scan_body_fast on a user_msg line,
    # it must log and skip the corrupt line instead of propagating JSONDecodeError.
    def _boom(_: bytes) -> Any:
        raise json.JSONDecodeError("corrupt", "", 0)

    monkeypatch.setattr(pers.json, "loads", _boom)
    chunk = (
        b'\n{"timestamp": "2026-06-08T99:00:00+00:00", "session_id": "dbl_brace", '
        b'"event": "user_msg", "data": {"text": "bad"}}\n'
    )
    state = _SummaryState(
        created_at="2026-06-08T00:00:00+00:00",
        last_active_at="2026-06-08T00:00:00+00:00",
    )
    with caplog.at_level("WARNING", logger="finrobot.audit.persistence"):
        assert _scan_body_fast(chunk, p, state, None) is True
    assert state.turn_count == 0
    assert state.last_active_at == "2026-06-08T00:00:00+00:00"
    assert any("Skipping malformed JSONL line" in rec.message for rec in caplog.records)


def test_dotfile_jsonl_stem_matches_pathlib(tmp_path: Path) -> None:
    """A transcript literally named `.jsonl` must preserve `.jsonl` as its session_id."""
    p = tmp_path / ".jsonl"
    _write_jsonl(
        p,
        [
            {
                "timestamp": "2026-06-09T00:00:00+00:00",
                "session_id": ".jsonl",
                "event": "session_start",
                "data": {"user_id": "local", "model": "m1"},
            },
            {
                "timestamp": "2026-06-09T00:00:01+00:00",
                "session_id": ".jsonl",
                "event": "user_msg",
                "data": {"text": "Dotfile session"},
            },
        ],
    )
    listed = list_sessions(base_dir=tmp_path)
    assert len(listed) == 1
    assert listed[0].session_id == Path(".jsonl").stem == ".jsonl"
    assert listed[0] == _reference_summarize(p)
