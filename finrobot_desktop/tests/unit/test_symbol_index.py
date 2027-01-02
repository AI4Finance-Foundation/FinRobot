"""Unit tests for the homepage ticker autocomplete index (symbol_index).

Acceptance baseline frozen BEFORE implementation (spec
``specs/research/股票搜索-typeahead自动补全-设计-2026-06-16.md`` §8.2/§8.3).
Expected results trace to external truth (market-cap ordering of the real SEC
universe, verified live 2026-06-16: NVDA/AAPL/MSFT … descending).
"""

from __future__ import annotations

import asyncio
import random
import time

import pytest

from finrobot.engine.data import symbol_index as si
from finrobot.engine.data.symbol_index import (
    SymbolEntry,
    SymbolIndex,
    build_index_from_payload,
)
from finrobot.engine.data.ticker import validate_ticker

# SEC company_tickers.json shape: dict keyed by stringified rank "0".."N",
# insertion order = market-cap descending (the file's natural order). One junk
# row (illegal char) that MUST be excluded by the load-bearing invariant.
_FAKE_SEC = {
    "0": {"cik_str": 1, "ticker": "NVDA", "title": "NVIDIA CORP"},
    "1": {"cik_str": 2, "ticker": "AAPL", "title": "Apple Inc."},
    "2": {"cik_str": 3, "ticker": "MSFT", "title": "MICROSOFT CORP"},
    "3": {"cik_str": 4, "ticker": "AMAT", "title": "Applied Materials Inc"},
    "4": {"cik_str": 5, "ticker": "APO", "title": "Apollo Global Management"},
    "5": {"cik_str": 6, "ticker": "APP", "title": "AppLovin Corp"},
    "6": {"cik_str": 7, "ticker": "MU", "title": "Micron Technology Inc"},
    "7": {"cik_str": 8, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"},
    "8": {"cik_str": 9, "ticker": "BRK-A", "title": "BERKSHIRE HATHAWAY INC"},
    "9": {"cik_str": 10, "ticker": "AAOI", "title": "APPLIED OPTOELECTRONICS"},
    "10": {"cik_str": 11, "ticker": "BAD;X", "title": "Junk Co"},  # invalid -> excluded
}


@pytest.fixture
def index() -> SymbolIndex:
    return build_index_from_payload(_FAKE_SEC)


def _symbols(hits) -> list[str]:
    return [h.symbol for h in hits]


# --- build / invariant -----------------------------------------------------


def test_build_excludes_invalid_symbols(index: SymbolIndex) -> None:
    """Load-bearing invariant: every indexed symbol passes validate_ticker, so a
    suggestion can never be a symbol the workspace then 422s on. The junk row is
    dropped."""
    assert "BAD;X" not in {e.symbol for e in index.entries}
    for e in index.entries:
        # must not raise and must already be canonical (idempotent)
        assert validate_ticker(e.symbol) == e.symbol


def test_build_preserves_market_cap_rank(index: SymbolIndex) -> None:
    ranks = {e.symbol: e.rank for e in index.entries}
    assert ranks["NVDA"] < ranks["AAPL"] < ranks["MSFT"] < ranks["MU"]


# --- acceptance table 8.2 --------------------------------------------------


def test_exact_symbol_ranks_first(index: SymbolIndex) -> None:
    assert _symbols(index.search("AAPL"))[0] == "AAPL"


def test_exact_symbol_beats_bigger_name_match(index: SymbolIndex) -> None:
    """Typing the exact ticker APP surfaces AppLovin first even though Apple
    (bigger, name starts with 'app') also matches."""
    assert _symbols(index.search("APP"))[0] == "APP"


def test_prefix_ap_surfaces_apple_top3(index: SymbolIndex) -> None:
    """'ap' has NO symbol-prefix hit on AAPL (AAPL starts 'AA'); AAPL matches via
    the company-name word 'Apple' and must still rank in the top 3 on market cap,
    above smaller symbol-prefix hits like APO/APP."""
    top3 = _symbols(index.search("ap"))[:3]
    assert "AAPL" in top3
    assert top3[0] == "AAPL"


def test_prefix_nvd_nvidia_first(index: SymbolIndex) -> None:
    assert _symbols(index.search("nvd"))[0] == "NVDA"


def test_company_name_match(index: SymbolIndex) -> None:
    assert "AAPL" in _symbols(index.search("apple"))


def test_micro_ranks_msft_before_mu(index: SymbolIndex) -> None:
    """Both Microsoft and Micron match 'micro' by name; the bigger cap (MSFT)
    must come first."""
    hits = _symbols(index.search("micro"))
    assert hits.index("MSFT") < hits.index("MU")


def test_brk_returns_both_classes(index: SymbolIndex) -> None:
    hits = _symbols(index.search("brk"))
    assert "BRK-B" in hits and "BRK-A" in hits
    assert hits.index("BRK-B") < hits.index("BRK-A")  # B is the bigger/earlier class


def test_dotted_share_class_query_canonicalizes(index: SymbolIndex) -> None:
    """User types 'brk.b' (financial-press dot form); must match the canonical
    hyphen symbol the providers (and SEC) use, so selecting it navigates to a
    resolvable ticker."""
    assert _symbols(index.search("brk.b"))[0] == "BRK-B"


def test_limit_respected(index: SymbolIndex) -> None:
    assert len(index.search("a", limit=2)) == 2


# --- exact-match bonus calibration (real-rank ordering, spec "大盘股排第一") ----
# Built with real SEC ranks so the bonus magnitude is actually exercised (the
# small acceptance fixture above can't, since every rank < the bonus).


def _idx(*entries: tuple[str, str, int]) -> SymbolIndex:
    # Use the real _name_words (stop-word filtering included) so these fixtures
    # match production behaviour, not a hand-rolled split.
    return SymbolIndex(
        [SymbolEntry(sym, name, rank, si._name_words(name)) for sym, name, rank in entries]
    )


def test_micro_cap_exact_does_not_bury_megacap_name() -> None:
    """User types 'ap': the mega-cap name match AAPL (Apple, rank 2) must rank
    above the micro-cap EXACT ticker AP (Ampco-Pittsburgh, rank 4193). Otherwise
    a $60M shell buries Apple — violates the spec's '大盘股排第一'."""
    idx = _idx(("AAPL", "Apple Inc.", 2), ("AP", "Ampco-Pittsburgh Corp", 4193))
    assert idx.search("ap")[0].symbol == "AAPL"
    assert idx.search("AP")[0].symbol == "AAPL"


def test_mid_cap_exact_beats_megacap_name() -> None:
    """User types the exact ticker 'app': AppLovin (exact, rank 90) should win
    over Apple (name match, rank 2) — typing a real ticker is a strong intent."""
    idx = _idx(("AAPL", "Apple Inc.", 2), ("APP", "AppLovin Corp", 90))
    assert idx.search("app")[0].symbol == "APP"


def test_micro_cap_exact_does_not_bury_tesla() -> None:
    idx = _idx(("TSLA", "Tesla Inc.", 6), ("TE", "Tdh Holdings", 1886))
    assert idx.search("te")[0].symbol == "TSLA"


def test_short_query_ranks_by_market_cap_not_short_exact_ticker() -> None:
    """User decision (2026-06-16): for 1–2 char queries a mega-cap name match
    beats a short exact ticker (the user is usually mid-typing a longer ticker).
    The exact-ticker bonus only kicks in at >=3 chars."""
    one = _idx(("AAPL", "Apple Inc.", 2), ("A", "Agilent Technologies Inc", 300))
    assert one.search("a")[0].symbol == "AAPL"  # 1-char: Apple, not Agilent
    two = _idx(("AMZN", "Amazon Com Inc", 4), ("AM", "Antero Midstream Corp", 976))
    assert two.search("am")[0].symbol == "AMZN"  # 2-char: Amazon, not Antero
    # but a deliberate 3-char ticker still wins (bonus applies):
    three = _idx(("AAPL", "Apple Inc.", 2), ("APP", "AppLovin Corp", 90))
    assert three.search("app")[0].symbol == "APP"


def test_corporate_filler_words_excluded_from_name_match() -> None:
    """A query must not match a company via a corporate filler word: "c" should
    NOT surface NVIDIA through "NVIDIA Corp" (noise), only real name words /
    symbol prefixes."""
    idx = _idx(("NVDA", "NVIDIA Corp", 0), ("CSCO", "Cisco Systems Inc", 50))
    syms = [h.symbol for h in idx.search("c")]
    assert "NVDA" not in syms  # only matched via "Corp" -> excluded
    assert "CSCO" in syms  # symbol-prefix C + real word "Cisco"


# --- global singleton: self-heal vs backoff after a transient fetch failure ---


def test_empty_index_self_heals_after_backoff(monkeypatch) -> None:
    """A startup warm that failed (empty index) must not disable the typeahead for
    the whole session: once the backoff expires, the next request reloads."""
    monkeypatch.setattr(si, "_INDEX", SymbolIndex([]))
    monkeypatch.setattr(si, "_next_retry_at", time.monotonic() - 1)  # expired

    async def fake_load(_ua: str) -> SymbolIndex:
        return build_index_from_payload(_FAKE_SEC)

    monkeypatch.setattr(si, "load_symbol_index", fake_load)
    idx = asyncio.run(si.ensure_symbol_index("ua"))
    assert idx.search("nvda")[0].symbol == "NVDA"


def test_empty_index_in_backoff_serves_degraded_without_refetch(monkeypatch) -> None:
    """Within the backoff window an empty index serves [] and does NOT hit SEC —
    no per-keystroke hammer during an outage."""
    monkeypatch.setattr(si, "_INDEX", SymbolIndex([]))
    monkeypatch.setattr(si, "_next_retry_at", time.monotonic() + 1e6)
    calls = {"n": 0}

    async def fake_load(_ua: str) -> SymbolIndex:
        calls["n"] += 1
        return build_index_from_payload(_FAKE_SEC)

    monkeypatch.setattr(si, "load_symbol_index", fake_load)
    idx = asyncio.run(si.ensure_symbol_index("ua"))
    assert idx.entries == []
    assert calls["n"] == 0


# --- adversarial-QA hardening: None-safety + SEC schema drift ----------------


def test_search_tolerates_none_query(index: SymbolIndex) -> None:
    """Defensive: search must not raise on None even though the route never
    passes it (q: str = Query(""))."""
    assert index.search(None) == []  # type: ignore[arg-type]


def test_schema_drift_payload_falls_back_to_stale_cache(monkeypatch, tmp_path) -> None:
    """A non-None SEC payload that builds to 0 entries (field rename / error body)
    must NOT silently blank the typeahead: warn + serve the stale cache."""
    cache = tmp_path / "idx.json"
    si._write_cache(cache, build_index_from_payload(_FAKE_SEC))  # seed a good cache

    async def drifted_fetch(_ua: str) -> dict:
        return {"0": {"symbol": "X", "name": "Y"}}  # renamed fields -> 0 entries

    monkeypatch.setattr(si, "_fetch_sec", drifted_fetch)
    idx = asyncio.run(si.load_symbol_index("ua", cache_path=cache, force=True))
    assert idx.search("nvda")[0].symbol == "NVDA"  # served from stale cache, not blank


# --- dirty input / degradation --------------------------------------------


@pytest.mark.parametrize("q", ["", "   ", "zzzz", "'; --", "苹果", "A" * 50])
def test_dirty_input_safe_empty_or_no_crash(index: SymbolIndex, q: str) -> None:
    hits = index.search(q)  # must never raise
    assert isinstance(hits, list)
    if q.strip() in ("", "zzzz", "'; --", "苹果") or len(q) > 12:
        assert hits == []


def test_empty_payload_yields_empty_index_no_raise() -> None:
    for payload in ({}, None, []):
        idx = build_index_from_payload(payload)  # type: ignore[arg-type]
        assert idx.entries == []
        assert idx.search("a") == []


def test_duplicate_symbol_kept_once_best_rank() -> None:
    payload = {
        "0": {"cik_str": 1, "ticker": "FOO", "title": "Foo A"},
        "1": {"cik_str": 2, "ticker": "FOO", "title": "Foo B"},
    }
    idx = build_index_from_payload(payload)
    foos = [e for e in idx.entries if e.symbol == "FOO"]
    assert len(foos) == 1
    assert foos[0].rank == 0  # earliest (bigger cap) wins


# --- indexed search equivalence against brute-force oracle ----------------


def _brute_force_search(
    entries: list[SymbolEntry], q: str | None, limit: int = 8
) -> list[tuple[str, str]]:
    q_norm = (q or "").strip().upper()
    if not q_norm or limit <= 0:
        return []
    sym_variants = {q_norm}
    try:
        sym_variants.add(validate_ticker(q))  # type: ignore[arg-type]
    except ValueError:
        pass
    q_word = q.strip().lower()  # type: ignore[union-attr]
    exact_bonus = si._EXACT_MATCH_RANK_BONUS if len(q_norm) >= si._EXACT_BONUS_MIN_QUERY_LEN else 0
    by_symbol = {e.symbol: e for e in entries}
    scored: list[tuple[int, str]] = []
    for e in entries:
        exact = e.symbol in sym_variants
        sym_prefix = any(e.symbol.startswith(v) for v in sym_variants)
        name_prefix = any(w.startswith(q_word) for w in e.name_words)
        if not (exact or sym_prefix or name_prefix):
            continue
        scored.append((e.rank - (exact_bonus if exact else 0), e.symbol))
    scored.sort()
    return [(s, by_symbol[s].name) for _, s in scored[:limit]]


def test_indexed_search_matches_bruteforce_oracle_randomized() -> None:
    """Randomized non-monotonic / duplicate-rank universe must match brute-force
    linear scan + full sort 100% across query lengths, exact-bonus windows,
    dotted share-class variants, duplicate words, and limit values."""
    rng = random.Random(20260702)
    syms_pool = [
        "A",
        "AA",
        "AAA",
        "AAPL",
        "AAP",
        "APP",
        "AP",
        "AMZN",
        "B",
        "BA",
        "BRK-A",
        "BRK-B",
        "BF-A",
        "BF-B",
        "RIO.L",
        "MSFT",
        "MU",
        "NVDA",
        "GOOG",
        "Z",
        "ZB",
    ]
    words_pool = [
        "apple",
        "applovin",
        "applied",
        "apollo",
        "amazon",
        "alpha",
        "asset",
        "american",
        "berkshire",
        "hathaway",
        "beta",
        "micro",
        "microsoft",
        "micron",
        "nvidia",
        "global",
        "capital",
        "systems",
        "zeta",
        "zebra",
    ]
    for trial in range(5):
        entries: list[SymbolEntry] = []
        for _ in range(250):
            sym = rng.choice(syms_pool) + (
                rng.choice(["", "X", "Y", "Z", "-A", "-B"]) if rng.random() < 0.6 else ""
            )
            words = tuple(
                rng.choices(words_pool, k=rng.randint(0, 4))
            )  # allows repeated & empty words
            rank = rng.randint(-200, 2500) if trial % 2 == 0 else rng.randint(0, 40)
            entries.append(SymbolEntry(sym, " ".join(words) or sym, rank, words))

        idx = SymbolIndex(entries)
        queries = [
            "",
            "   ",
            None,
            "a",
            "A",
            "ap",
            "app",
            "APP",
            "aapl",
            "b",
            "br",
            "brk",
            "brk.b",
            "BRK-B",
            "bf.a",
            "rio.l",
            "micro",
            "zebra",
            "z",
            "zz",
            "zzz",
            "'; --",
            "苹果",
            "A" * 30,
            "  app  ",
            "0",
            "99",
        ]
        for q in queries:
            for lim in (-1, 0, 1, 2, 8, 25, 100):
                got = [(h.symbol, h.name) for h in idx.search(q, limit=lim)]  # type: ignore[arg-type]
                expected = _brute_force_search(entries, q, limit=lim)
                assert got == expected, f"trial={trial} q={q!r} limit={lim}: {got} != {expected}"


def test_prefix_upper_bound_excludes_next_letter_boundary() -> None:
    """Query 'a' must not leak symbol 'B' or name word 'B...' through bisect bounds."""
    idx = _idx(
        ("B", "Beta Holdings", 0),
        ("A", "Alpha Holdings", 50),
        ("AAPL", "Apple Inc", 10),
    )
    assert [h.symbol for h in idx.search("a", limit=10)] == ["AAPL", "A"]
    assert [h.symbol for h in idx.search("b", limit=10)] == ["B"]


def test_exact_bonus_boundary_and_negative_ranks() -> None:
    """Verify exact-match promotion window and non-monotonic / negative ranks."""
    idx = _idx(
        ("AAPL", "Apple Inc", 2),
        ("APP", "AppLovin Corp", 1002),  # score = 1002 - 1000 = 2, tie broken by symbol AAPL < APP
        ("APX", "AppX Inc", 1001),  # score = 1001 -> beats APP (1002-1000=2? No, 1001 > 2!)
        ("APPZ", "AppZeta", -500),  # negative rank -500 beats exact APP (score 2)
    )
    syms = [h.symbol for h in idx.search("app", limit=10)]
    assert syms == ["APPZ", "AAPL", "APP", "APX"]


def test_duplicate_symbols_constructed_directly() -> None:
    """Direct construction with duplicate symbols preserves exact brute-force semantics."""
    entries = [
        SymbolEntry("FOO", "Foo One", 10, ("foo",)),
        SymbolEntry("FOO", "Foo Two", 5, ("foo",)),
    ]
    idx = SymbolIndex(entries)
    got = [(h.symbol, h.name) for h in idx.search("foo", limit=5)]
    assert got == _brute_force_search(entries, "foo", limit=5)


def test_exact_match_tie_break_and_max_unicode_prefix_bound() -> None:
    """Exact match must win equal-score ties by symbol order, and U+10FFFF bounds must not leak."""
    # Exact symbol match tie-break when exact match has worse raw rank than non-exact match.
    entries_sym = [
        SymbolEntry("AAPL", "Apple Inc", 2, ("apple",)),
        SymbolEntry("AAP", "Advance Auto", 1002, ("advance",)),
    ]
    idx_sym = SymbolIndex(entries_sym)
    assert [h.symbol for h in idx_sym.search("aap", limit=1)] == ["AAP"]
    assert [(h.symbol, h.name) for h in idx_sym.search("aap", limit=1)] == _brute_force_search(
        entries_sym, "aap", limit=1
    )

    # Exact symbol match vs name-word prefix match at identical score.
    entries_word = [
        SymbolEntry("ZETA", "Apple Zeta", 5, ("apple", "zeta")),
        SymbolEntry("APP", "AppLovin", 1005, ("applovin",)),
    ]
    idx_word = SymbolIndex(entries_word)
    assert [h.symbol for h in idx_word.search("app", limit=1)] == ["APP"]
    assert [(h.symbol, h.name) for h in idx_word.search("app", limit=1)] == _brute_force_search(
        entries_word, "app", limit=1
    )

    # Queries ending in U+10FFFF must not scan/return unrelated higher-letter entries.
    entries_u = [
        SymbolEntry("AA", "Alpha A", 1, ("aa\U0010ffff", "alpha")),
        SymbolEntry("AB", "Beta Corp", 2, ("ab", "beta")),
        SymbolEntry("ZZ", "Zeta Corp", 3, ("\U0010ffff\U0010ffff", "zeta")),
    ]
    idx_u = SymbolIndex(entries_u)
    for q in ("aa\U0010ffff", "\U0010ffff", "\U0010ffff\U0010ffff"):
        for lim in (1, 2, 8):
            got = [(h.symbol, h.name) for h in idx_u.search(q, limit=lim)]
            expected = _brute_force_search(entries_u, q, limit=lim)
            assert got == expected, f"q={q!r} lim={lim}: {got} != {expected}"
