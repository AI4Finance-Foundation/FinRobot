"""Read-side helpers for session transcripts.

Scans ``~/.finrobot/sessions/*.jsonl`` files and returns typed
summaries or full event lists for replay / cmd+K search.
"""

from __future__ import annotations

import heapq
import json
import logging
import os
import re
from dataclasses import dataclass
from operator import itemgetter
from pathlib import Path

from finrobot.audit.transcript import _safe_session_path

logger = logging.getLogger(__name__)

# Retention cap for on-disk chat transcripts. Sessions are append-only JSONL
# files that otherwise accumulate forever; the writer prunes the oldest files
# past this cap on every session start (same constant-on-module precedent as
# ``run_store.RUN_EVENT_RETENTION_DAYS``). 500 sessions at typical transcript
# size keeps months of history while bounding both disk and the list scan.
SESSION_RETENTION_MAX = 500

# Control-byte lookup table: maps forbidden JSON control bytes (0x00..0x1f
# except '\n'=0x0a) to 0x00 and every other byte to 0x01. Translating a
# chunk bytearray in-place lets ``ba.find(0)`` detect unescaped control
# characters in C without allocating a copy.
_CTRL_MAP = bytes(0 if (b < 32 and b != 10) else 1 for b in range(256))
_SIMPLE_JSON_ESCAPES = frozenset(b"\\/bfnrt")
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")

# Possessive RFC-8259 JSONL line matcher (bytes) matching TranscriptWriter's
# canonical key layout:
#   {"timestamp": "...", "session_id": "...", "event": "...", "data": <top>}
# Matches are only trusted after external chunk preconditions verify valid
# UTF-8, absence of forbidden control bytes, and valid RFC-8259 backslash
# escapes. Lines with ``\"`` or non-canonical key ordering fall through to
# ``json.loads`` so every line preserves strict RFC-8259 semantics.
_Q = b'"'
_S = _Q + rb"[^" + _Q + rb"\n]++" + _Q
_NUM = rb"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?(?:[eE][+-]?[0-9]++)?+"
_P = rb"(?:" + _S + rb"|" + _NUM + rb"|true|false|null)"
_FO = rb"\{(?:" + _S + rb": " + _P + rb"(?:, " + _S + rb": " + _P + rb")*+)?\}"
_AO = rb"(?:" + _FO + rb"(?:, " + _FO + rb")*+)?"
_OO_VAL = rb"(?:" + _FO + rb"|" + _P + rb")"
_OO = rb"\{(?:" + _S + rb": " + _OO_VAL + rb"(?:, " + _S + rb": " + _OO_VAL + rb")*+)?\}"
_VAL_IN = rb"(?:" + _P + rb"|" + _OO + rb"|\[" + _AO + rb"\])"
_ITEM = _S + rb": " + _VAL_IN
_INNER = rb"(?:" + _ITEM + rb"(?:, " + _ITEM + rb")*+)?"
_VAL_TOP = rb"(?:\{" + _INNER + rb"\}|" + _P + rb"|\[" + _AO + rb"\])"
_TOP = rb"\{(?:" + _S + rb": " + _VAL_TOP + rb"(?:, " + _S + rb": " + _VAL_TOP + rb")*+)?\}"

_FAST_JSONL_LINE_B = re.compile(
    rb'\n\{"timestamp": "([^"\\\x00-\x1f]++)", '
    rb'"session_id": ' + _S + rb', "event": "([a-z_]++)", "data": ' + _TOP + rb"\}(?=\n|$)"
)

# Bounded binary chunk sizes keep peak memory O(1) regardless of file size.
_FIRST_LINE_PROBE_BYTES = 4096
_READ_CHUNK_BYTES = 128 * 1024


# Tests monkey-patch this attribute to redirect reads to a tmp dir.
# Production leaves it None so :func:`_default_dir` resolves to the
# unified sessions location at call time.
_DEFAULT_DIR: Path | None = None


def _default_dir() -> Path:
    if _DEFAULT_DIR is not None:
        return _DEFAULT_DIR
    from finrobot.paths import SESSIONS_DIR

    return SESSIONS_DIR


@dataclass
class SessionSummary:
    """Lightweight summary derived from a single ``.jsonl`` session file."""

    session_id: str
    title: str
    created_at: str
    last_active_at: str
    turn_count: int
    model: str
    user_id: str
    ticker: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "created_at": self.created_at,
            "last_active_at": self.last_active_at,
            "turn_count": self.turn_count,
            "model": self.model,
            "user_id": self.user_id,
            "ticker": self.ticker,
        }


def _session_path(session_id: str, base_dir: Path | None = None) -> Path:
    # Defense-in-depth (BUG-089): the read side also refuses any session_id
    # whose resolved path escapes the sessions dir, so a traversal stem can
    # never read attacker-chosen files. Raises ValueError on violation.
    return _safe_session_path(base_dir or _default_dir(), session_id)


def list_sessions(
    user_id: str | None = None,
    ticker: str | None = None,
    base_dir: Path | None = None,
    limit: int | None = None,
) -> list[SessionSummary]:
    """Scan disk and return session summaries sorted newest-first.

    Candidate files are visited in mtime-descending order so a ``limit`` stops
    parsing as soon as the page is full — for an append-only JSONL a file's
    mtime is the write time of its last event, i.e. the same order as
    ``last_active_at``, so the page is the true newest-N without summarising
    every transcript on disk on every list call.

    Args:
        user_id: If given, only return sessions that match this user_id.
        ticker: If given, only return sessions tagged with this ticker
            (case-insensitive).
        base_dir: Override the default session directory.
        limit: If given, return at most this many (filtered) summaries.
            ``None`` keeps the full-scan behaviour. Must be >= 1.

    Returns:
        List of ``SessionSummary`` sorted by ``last_active_at`` descending.
    """
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")
    base = base_dir or _default_dir()
    ticker_norm = ticker.upper() if ticker else None
    candidates: list[tuple[float, str, Path]] = []
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".jsonl"):
                    continue
                try:
                    candidates.append((entry.stat().st_mtime, name[:-6] or name, Path(entry.path)))
                except OSError as exc:
                    logger.warning("Skipping unstatable session file %s: %s", entry.path, exc)
    except (FileNotFoundError, NotADirectoryError):
        return []
    candidates.sort(key=itemgetter(0), reverse=True)
    summaries: list[SessionSummary] = []
    for _, session_id, path in candidates:
        try:
            summary = _summarize_session_file(
                path,
                session_id=session_id,
                filter_user_id=user_id,
                filter_ticker_norm=ticker_norm,
            )
        except (OSError, json.JSONDecodeError, KeyError) as exc:
            logger.warning("Skipping unreadable session file %s: %s", path, exc)
            continue
        if summary is None:
            continue
        summaries.append(summary)
        if limit is not None and len(summaries) >= limit:
            break
    summaries.sort(key=lambda s: s.last_active_at, reverse=True)
    return summaries


def prune_sessions(
    max_sessions: int = SESSION_RETENTION_MAX,
    base_dir: Path | None = None,
) -> int:
    """Delete the oldest transcript files beyond the ``max_sessions`` cap.

    Retention policy for the otherwise-unbounded sessions dir: keep the
    ``max_sessions`` most recently written files (mtime order — the last-event
    write time for append-only JSONL) and unlink the rest. Called by the write
    side on every session start, so the cap holds without a scheduler. Unlink
    failures are logged and skipped — pruning must never break a chat turn.

    Returns:
        Number of files deleted.
    """
    if max_sessions < 1:
        raise ValueError(f"max_sessions must be >= 1, got {max_sessions}")
    base = base_dir or _default_dir()
    files: list[tuple[float, str]] = []
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                if not entry.name.endswith(".jsonl"):
                    continue
                try:
                    files.append((entry.stat().st_mtime, entry.path))
                except OSError:
                    continue
    except (FileNotFoundError, NotADirectoryError):
        return 0
    excess = len(files) - max_sessions
    if excess <= 0:
        return 0
    victims = (
        heapq.nsmallest(excess, files, key=itemgetter(0))
        if excess <= 32
        else sorted(files, key=itemgetter(0))[:-max_sessions]
    )
    deleted = 0
    for _, fpath in victims:
        try:
            os.unlink(fpath)
            deleted += 1
        except OSError as exc:
            logger.warning("Failed to prune session file %s: %s", fpath, exc)
    if deleted:
        logger.info("Pruned %d chat transcript(s) past the %d-session cap", deleted, max_sessions)
    return deleted


def _valid_json_escapes(buf: bytes, start: int) -> bool:
    """Verify every backslash from ``start`` onward begins a valid RFC-8259 escape."""
    n = len(buf)
    valid_simple = _SIMPLE_JSON_ESCAPES
    valid_hex = _HEX_BYTES
    find_bs = buf.find
    pos = start
    while pos != -1:
        nxt = pos + 1
        if nxt >= n:
            return False
        b = buf[nxt]
        if b in valid_simple:
            pos = find_bs(b"\\", nxt + 1)
        elif b == 117:  # 'u'
            if (
                nxt + 4 < n
                and buf[nxt + 1] in valid_hex
                and buf[nxt + 2] in valid_hex
                and buf[nxt + 3] in valid_hex
                and buf[nxt + 4] in valid_hex
            ):
                pos = find_bs(b"\\", nxt + 5)
            else:
                return False
        else:
            return False
    return True


@dataclass(slots=True)
class _SummaryState:
    title: str = ""
    created_at: str = ""
    last_active_at: str = ""
    turn_count: int = 0
    model: str = "unknown"
    user_id: str = "local"
    ticker: str | None = None


def _apply_event_dict(
    evt: object,
    state: _SummaryState,
    filter_user_id: str | None,
) -> bool:
    """Update summary state from a parsed JSON object.

    Returns ``False`` when ``filter_user_id`` is set and a ``session_start``
    event establishes a non-matching ``user_id`` so callers can exit early.
    """
    if not isinstance(evt, dict):
        return True
    event_type = evt.get("event")
    ts: str = evt.get("timestamp", "")
    data = evt.get("data")
    state.last_active_at = ts
    if event_type == "session_start":
        state.created_at = ts
        if isinstance(data, dict):
            state.model = str(data.get("model", state.model))
            uid = str(data.get("user_id", state.user_id))
            state.user_id = uid
            start_ticker = data.get("ticker")
            if start_ticker:
                state.ticker = str(start_ticker)
            if filter_user_id is not None and uid != filter_user_id:
                return False
        elif filter_user_id is not None and state.user_id != filter_user_id:
            return False
    elif event_type == "context":
        # ContextBar bundle: pick up the ticker if session_start didn't
        # carry one (e.g. ticker selected mid-session).
        if state.ticker is None and isinstance(data, dict):
            bundle = data.get("context_bundle")
            if isinstance(bundle, dict):
                bundle_ticker = bundle.get("ticker")
                if bundle_ticker:
                    state.ticker = str(bundle_ticker)
    elif event_type == "user_msg":
        state.turn_count += 1
        if not state.title and isinstance(data, dict):
            state.title = str(data.get("text") or "")[:60]
    return True


def _scan_fallback_chunk(
    chunk: bytes,
    path: Path,
    state: _SummaryState,
    filter_user_id: str | None,
) -> bool:
    """Parse ``chunk`` lines via ``json.loads``. Returns ``False`` on user_id mismatch."""
    if not chunk or chunk.isspace():
        return True
    loads = json.loads
    for raw_line in chunk.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            evt = loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Skipping malformed JSONL line in %s", path)
            continue
        if not _apply_event_dict(evt, state, filter_user_id):
            return False
    return True


def _decode_fast_line(body: bytes, start: int, end: int, path: Path) -> object | None:
    """Decode a fast-matched JSONL line, logging and skipping on decode error."""
    try:
        evt: object = json.loads(body[start:end])
        return evt
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("Skipping malformed JSONL line in %s", path)
        return None


def _scan_body_fast(
    body: bytes,
    path: Path,
    state: _SummaryState,
    filter_user_id: str | None,
) -> bool:
    """Validate and scan a ``\\n``-delimited chunk without allocating dicts for ignored events."""
    if len(body) <= 1:
        return True

    # 1. Validate UTF-8 before allocating bytearray so temporary decoded str is freed immediately.
    if not body.isascii():
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            return _scan_fallback_chunk(body, path, state, filter_user_id)

    # 2. Check forbidden control bytes (0x00..0x1f except '\n') via single-pass C translate
    #    and verify all backslashes form valid RFC-8259 escapes.
    ctrl_mask = body.translate(_CTRL_MAP)
    has_ctrl = ctrl_mask.find(0) != -1
    del ctrl_mask
    if has_ctrl:
        return _scan_fallback_chunk(body, path, state, filter_user_id)

    bs_pos = body.find(b"\\")
    if bs_pos != -1 and not _valid_json_escapes(body, bs_pos):
        return _scan_fallback_chunk(body, path, state, filter_user_id)

    pos = 0
    n_body = len(body)
    fast_find = _FAST_JSONL_LINE_B.finditer
    for m in fast_find(body):
        m_start = m.start()
        if m_start > pos:
            if not _scan_fallback_chunk(body[pos:m_start], path, state, filter_user_id):
                return False
        ts_str = body[m_start + 16 : m.end(1)].decode("utf-8")
        ev_b = body[m.start(2) : m.end(2)]
        if (
            ev_b == b"assistant_text"
            or ev_b == b"tool_result"
            or ev_b == b"tool_call"
            or ev_b == b"session_end"
            or ev_b == b"error"
        ):
            state.last_active_at = ts_str
        elif ev_b == b"user_msg":
            if not state.title:
                evt2 = _decode_fast_line(body, m_start + 1, m.end(), path)
                if evt2 is not None:
                    _apply_event_dict(evt2, state, None)
            else:
                state.last_active_at = ts_str
                state.turn_count += 1
        elif ev_b == b"context":
            if state.ticker is None:
                evt2 = _decode_fast_line(body, m_start + 1, m.end(), path)
                if evt2 is not None:
                    _apply_event_dict(evt2, state, None)
            else:
                state.last_active_at = ts_str
        elif ev_b == b"session_start":
            evt2 = _decode_fast_line(body, m_start + 1, m.end(), path)
            if evt2 is not None and not _apply_event_dict(evt2, state, filter_user_id):
                return False
        else:
            state.last_active_at = ts_str
        pos = m.end()

    if pos < n_body - 1:
        if not _scan_fallback_chunk(body[pos:], path, state, filter_user_id):
            return False
    return True


def _summarize_session_file(
    path: Path,
    *,
    session_id: str | None = None,
    filter_user_id: str | None = None,
    filter_ticker_norm: str | None = None,
) -> SessionSummary | None:
    """Parse a ``.jsonl`` file into a ``SessionSummary``.

    Returns ``None`` if the file has no ``session_start`` event (incomplete
    or corrupt file that should be skipped without raising).
    """
    state = _SummaryState()
    resolved_session_id = session_id if session_id is not None else path.stem

    with open(path, "rb") as fh:
        # Probe line 1 cheaply so user_id-filtered queries can skip non-matching
        # transcripts after reading only the session_start line.
        line1 = fh.readline(_FIRST_LINE_PROBE_BYTES)
        if not line1:
            return None
        if not line1.endswith(b"\n"):
            line1 += fh.readline()
            if not line1.endswith(b"\n"):
                if not _scan_fallback_chunk(line1, path, state, filter_user_id):
                    return None
                buf = b""
                eof = True
            else:
                if not _scan_fallback_chunk(line1, path, state, filter_user_id):
                    return None
                buf = fh.read(_READ_CHUNK_BYTES)
                eof = len(buf) < _READ_CHUNK_BYTES
        else:
            if not _scan_fallback_chunk(line1, path, state, filter_user_id):
                return None
            buf = fh.read(_READ_CHUNK_BYTES)
            eof = len(buf) < _READ_CHUNK_BYTES

        while buf:
            cut = buf.rfind(b"\n")
            if cut > 0:
                body = buf[: cut + 1]
                leftover = buf[cut + 1 :]
                # Release buf reference before allocating validation/regex buffers.
                buf = b""
            else:
                # Either no '\n' in buf, or only byte 0 is '\n' (next line > chunk size).
                more = fh.readline()
                if not _scan_fallback_chunk(buf + more, path, state, filter_user_id):
                    return None
                if not more:
                    break
                buf = fh.read(_READ_CHUNK_BYTES)
                eof = len(buf) < _READ_CHUNK_BYTES
                continue

            if not _scan_body_fast(body, path, state, filter_user_id):
                return None
            if eof:
                if leftover and not _scan_fallback_chunk(leftover, path, state, filter_user_id):
                    return None
                break
            nxt = fh.read(_READ_CHUNK_BYTES)
            eof = len(nxt) < _READ_CHUNK_BYTES
            buf = leftover + nxt

    if not state.created_at:
        return None
    if filter_user_id is not None and state.user_id != filter_user_id:
        return None
    if filter_ticker_norm is not None and (state.ticker or "").upper() != filter_ticker_norm:
        return None
    return SessionSummary(
        session_id=resolved_session_id,
        title=state.title or "(无标题)",
        created_at=state.created_at,
        last_active_at=state.last_active_at,
        turn_count=state.turn_count,
        model=state.model,
        user_id=state.user_id,
        ticker=state.ticker,
    )


def delete_session(session_id: str, base_dir: Path | None = None) -> bool:
    """Delete a session's ``.jsonl`` file from disk.

    Uses the same traversal-safe path resolution as the read side
    (:func:`_session_path` → :func:`_safe_session_path`), so a malicious stem
    (``../`` / absolute / separator) whose resolved path escapes the sessions
    dir is rejected before any unlink — a delete can never touch an
    attacker-chosen file outside the sessions dir (BUG-089).

    Args:
        session_id: The session identifier (stem of the ``.jsonl`` filename).
        base_dir: Override the default session directory.

    Returns:
        ``True`` if the file existed and was deleted; ``False`` if it did not
        exist, if ``session_id`` is unsafe (traversal stem), or if the unlink
        failed with an ``OSError`` — mirroring the read side, which logs and
        degrades rather than 500-ing the caller.
    """
    try:
        path = _session_path(session_id, base_dir)
    except ValueError:
        logger.warning("Rejected unsafe session_id for delete: %r", session_id)
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("Failed to delete session file %s: %s", path, exc)
        return False
    return True


def load_session_transcript(
    session_id: str,
    base_dir: Path | None = None,
) -> list[dict[str, object]]:
    """Load all events from a session's ``.jsonl`` file.

    Malformed lines are skipped with a debug log; they never raise.

    Args:
        session_id: The session identifier (stem of the ``.jsonl`` filename).
        base_dir: Override the default session directory.

    Returns:
        List of event dicts in chronological order.  Empty list if file not
        found or if ``session_id`` is unsafe (traversal stem — BUG-089), so the
        route surfaces a clean 404 rather than reading an attacker-chosen file.
    """
    try:
        path = _session_path(session_id, base_dir)
    except ValueError:
        logger.warning("Rejected unsafe session_id for transcript read: %r", session_id)
        return []
    if not path.exists():
        return []
    events: list[dict[str, object]] = []
    with open(path, encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                logger.debug("Skipping malformed JSONL line in session %s", session_id)
    return events
