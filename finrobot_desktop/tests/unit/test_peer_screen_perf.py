"""Equivalence, edge-case, and scaling tests for indexed peer_screen."""

from __future__ import annotations

import math
import random
import time
from typing import Any

import pytest

from finrobot.engine.compute.operators.peer_screen import (
    PEER_ISSUER_MCAP_RATIO_TOL,
    PEER_SCREEN_HIGH_AFFINITY_FLOOR_BAND,
    PEER_SCREEN_MCAP_BAND,
    PEER_SCREEN_MIN_AFFINITY_FOR_SECTOR,
    PEER_SCREEN_SIZE_GAP_DEMOTE,
    PEER_SCREEN_TOP_N,
    PeerScreenResult,
    _base_symbol,
    _has_exchange_suffix,
    _is_non_common_listing,
    _median,
    _normalize_issuer_name,
    _same_issuer,
    _value_chain_compatible,
    screen_peers,
)


def _reference_screen_peers_nested(
    payload: dict[str, Any],
    target_ticker: str,
    *,
    top_n: int = PEER_SCREEN_TOP_N,
    mcap_band: float = PEER_SCREEN_MCAP_BAND,
    high_affinity_floor_band: float = PEER_SCREEN_HIGH_AFFINITY_FLOOR_BAND,
    min_affinity_for_sector: int = PEER_SCREEN_MIN_AFFINITY_FOR_SECTOR,
    protected_peers: frozenset[str] = frozenset(),
    size_gap_demote: float = PEER_SCREEN_SIZE_GAP_DEMOTE,
) -> PeerScreenResult:
    """Verbatim O(N^2) nested-scan reference oracle for differential fuzzing."""
    target = target_ticker.strip().upper()
    protected = frozenset(p.strip().upper() for p in protected_peers) - {target}
    profile = payload.get("profile") or {}
    target_profile = profile if isinstance(profile, dict) else {}
    target_mcap = float(target_profile.get("market_cap") or 0.0)
    if target_mcap <= 0:
        raise ValueError("missing target market cap")

    quotes_raw = payload.get("quotes") or {}
    quotes: dict[str, tuple[float, float | None]] = {}
    for sym, q in quotes_raw.items():
        if not isinstance(q, dict):
            continue
        mcap = float(q.get("market_cap") or 0.0)
        pe_raw = q.get("pe")
        pe = float(pe_raw) if pe_raw is not None else None
        quotes[str(sym).upper()] = (mcap, pe)

    active_raw = payload.get("active") or {}
    active: dict[str, bool] = (
        {str(sym).upper(): val for sym, val in active_raw.items() if isinstance(val, bool)}
        if isinstance(active_raw, dict)
        else {}
    )
    profiles_raw = payload.get("profiles") or {}
    profiles: dict[str, dict[str, Any]] = (
        {str(sym).upper(): p for sym, p in profiles_raw.items() if isinstance(p, dict)}
        if isinstance(profiles_raw, dict)
        else {}
    )
    tiers: list[list[str]] = [
        [str(s).upper() for s in payload.get("industry_screen") or []],
        [str(s).upper() for s in payload.get("stock_peers") or []],
        [str(s).upper() for s in payload.get("sector_screen") or []],
    ]

    def in_band(mcap: float, tier_idx: int) -> bool:
        if mcap <= 0:
            return False
        floor_band = mcap_band if tier_idx >= 3 else high_affinity_floor_band
        return target_mcap / floor_band <= mcap <= target_mcap * mcap_band

    def role_ok(sym: str) -> bool:
        return sym in protected or _value_chain_compatible(target_profile, profiles.get(sym))

    names_raw = payload.get("names") or {}
    cand_names: dict[str, str] = {}
    if isinstance(names_raw, dict):
        for sym, nm in names_raw.items():
            cand_names[str(sym).upper()] = _normalize_issuer_name(str(nm or ""))
    for sym, prof in profiles.items():
        if sym not in cand_names or not cand_names[sym]:
            cand_names[sym] = _normalize_issuer_name(str(prof.get("company_name") or ""))
    target_name = _normalize_issuer_name(str(target_profile.get("company_name") or ""))
    target_base = _base_symbol(target)

    raw_names: dict[str, str] = {}
    if isinstance(names_raw, dict):
        for sym, nm in names_raw.items():
            raw_names[str(sym).upper()] = str(nm or "")
    for sym, prof in profiles.items():
        raw_names.setdefault(sym, str(prof.get("company_name") or ""))

    non_common_drop = {
        sym
        for tier_syms in tiers
        for sym in tier_syms
        if sym != target and _is_non_common_listing(sym, raw_names.get(sym, ""))
    }
    dropped_non_common = sorted(s for s in non_common_drop if s in quotes)

    first_tier: dict[str, int] = {}
    for tier_idx, tier_syms in enumerate(tiers, start=1):
        for sym in tier_syms:
            if sym == target or sym not in quotes:
                continue
            first_tier.setdefault(sym, tier_idx)
    band_ok = [s for s, t in first_tier.items() if in_band(quotes[s][0], t)]

    def _keep_rank(sym: str) -> tuple[int, int, int, float, str]:
        return (
            0 if sym in protected else 1,
            0 if active.get(sym) is not False else 1,
            1 if _has_exchange_suffix(sym) else 0,
            -quotes[sym][0],
            sym,
        )

    dup_drop: set[str] = set()
    remaining: list[str] = []
    for sym in band_ok:
        if _same_issuer(
            quotes[sym][0],
            cand_names.get(sym, ""),
            _base_symbol(sym),
            target_mcap,
            target_name,
            target_base,
        ):
            dup_drop.add(sym)
        else:
            remaining.append(sym)
    issuer_groups: list[list[str]] = []
    for sym in remaining:
        for group in issuer_groups:
            rep = group[0]
            if _same_issuer(
                quotes[sym][0],
                cand_names.get(sym, ""),
                _base_symbol(sym),
                quotes[rep][0],
                cand_names.get(rep, ""),
                _base_symbol(rep),
            ):
                group.append(sym)
                break
        else:
            issuer_groups.append([sym])
    for group in issuer_groups:
        if len(group) > 1:
            primary = min(group, key=_keep_rank)
            dup_drop.update(s for s in group if s != primary)
    dropped_duplicate = sorted(dup_drop)

    dropped_nm: list[str] = []
    dropped_role: list[str] = []
    dropped_delisted: list[str] = []
    protected_inactive: list[str] = []
    eligible: list[tuple[str, int, float]] = []
    seen_pool: set[str] = set()
    for tier_idx, tier_syms in enumerate(tiers, start=1):
        for sym in tier_syms:
            if sym == target or sym in seen_pool or sym not in quotes:
                continue
            seen_pool.add(sym)
            mcap, pe = quotes[sym]
            if not in_band(mcap, tier_idx):
                continue
            if sym in dup_drop or sym in non_common_drop:
                continue
            if active.get(sym) is False:
                if sym in protected:
                    protected_inactive.append(sym)
                else:
                    dropped_delisted.append(sym)
                    continue
            if not role_ok(sym):
                dropped_role.append(sym)
                continue
            if pe is None or pe <= 0.0:
                dropped_nm.append(sym)
                continue
            eligible.append((sym, tier_idx, pe))

    high_affinity_count = sum(1 for _, t, _ in eligible if t <= 2)
    use_sector = high_affinity_count < min_affinity_for_sector
    eligible_pool_pes = [pe for _, t, pe in eligible if use_sector or t <= 2]

    chosen: list[str] = []
    tier_of: dict[str, int] = {}
    trace_picks: list[str] = []
    seen: set[str] = set()

    def _eligible(s: str, tier_idx: int) -> bool:
        return (
            s != target
            and s not in seen
            and s not in dup_drop
            and s not in non_common_drop
            and not (active.get(s) is False and s not in protected)
            and s in quotes
            and in_band(quotes[s][0], tier_idx)
            and role_ok(s)
            and quotes[s][1] is not None
            and (quotes[s][1] or 0.0) > 0.0
        )

    def _near(s: str) -> bool:
        if s in protected:
            return True
        mcap = quotes[s][0]
        return max(mcap, target_mcap) / min(mcap, target_mcap) <= size_gap_demote

    def _fill(
        ranked: list[tuple[int, float, str]], origin: dict[str, int] | int, far: bool
    ) -> None:
        for _pr, dist, sym in ranked:
            if len(chosen) >= top_n:
                return
            t = origin[sym] if isinstance(origin, dict) else origin
            chosen.append(sym)
            seen.add(sym)
            tier_of[sym] = t
            trace_picks.append(f"{sym}(T{t}{'→far' if far else ''}, {math.exp(dist):.2g}x size)")

    def _ranked(
        syms: list[str], tier_idx: int, *, near: bool | None
    ) -> list[tuple[int, float, str]]:
        return sorted(
            (0 if s in protected else 1, abs(math.log(quotes[s][0] / target_mcap)), s)
            for s in syms
            if _eligible(s, tier_idx) and (near is None or _near(s) == near)
        )

    far_origin: dict[str, int] = {}
    for tier_idx, tier_syms in enumerate(tiers[:2], start=1):
        for s in sorted(set(tier_syms)):
            if s not in far_origin and _eligible(s, tier_idx) and not _near(s):
                far_origin[s] = tier_idx

    for tier_idx, tier_syms in enumerate(tiers[:2], start=1):
        if len(chosen) >= top_n:
            break
        _fill(_ranked(sorted(set(tier_syms)), tier_idx, near=True), tier_idx, far=False)
    if len(chosen) < top_n and far_origin:
        far_ranked = sorted(
            (0 if s in protected else 1, abs(math.log(quotes[s][0] / target_mcap)), s)
            for s, t in far_origin.items()
            if _eligible(s, t)
        )
        _fill(far_ranked, far_origin, far=True)
    if len(chosen) < top_n and use_sector:
        _fill(_ranked(sorted(set(tiers[2])), 3, near=None), 3, far=False)

    selected_median = _median([p for s in chosen if (p := quotes[s][1]) is not None])
    pool_median = _median(eligible_pool_pes)

    sector_note = (
        f"high-affinity tier (same industry + mutual-rec) {high_affinity_count} firms "
        f">= {min_affinity_for_sector}, skipping the cross-industry same-sector tier"
        if not use_sector
        else f"high-affinity tier only {high_affinity_count} firms < {min_affinity_for_sector}, "
        f"enabling the same-sector tier to top up (strict band [{1 / mcap_band:.2g}x, {mcap_band:.0f}x])"
    )
    if far_origin:
        sector_note += (
            f"; {len(far_origin)} high-affinity candidate(s) beyond the {size_gap_demote:.0f}x "
            f"size gap demoted behind the near tiers into a global size-proximity pool "
            f"(mega-cap tier fix: tier priority is an affinity proxy and stops outranking "
            f"size past that gap)"
        )
    rationale = (
        f"Deterministic screen: candidate pool {len(seen_pool)} firms -> high-affinity market-cap band "
        f"[{1 / high_affinity_floor_band:.3g}x, {mcap_band:.0f}x] (genuine same-industry / mutual-rec "
        f"comparables are not dropped for being smaller) + consistent value-chain role + positive P/E "
        f"(membership gate pe>0; high-multiple peers are kept in the set, their distorted multiple marked "
        f"NM only at the median) -> after filtering, "
        f"{len(eligible_pool_pes)} firms (loss-making dropped {len(dropped_nm)}"
        f"{': ' + ', '.join(dropped_nm[:6]) if dropped_nm else ''}; "
        f"role-dropped {len(dropped_role)}"
        f"{': ' + ', '.join(dropped_role[:6]) if dropped_role else ''}; "
        f"non-common (preferred/warrant) dropped {len(dropped_non_common)}"
        f"{': ' + ', '.join(dropped_non_common[:6]) if dropped_non_common else ''}; "
        f"same-issuer duplicate listing dropped {len(dropped_duplicate)}"
        f"{': ' + ', '.join(dropped_duplicate[:6]) if dropped_duplicate else ''}; "
        f"delisted/renamed (inactive) dropped {len(dropped_delisted)}"
        f"{': ' + ', '.join(dropped_delisted[:6]) if dropped_delisted else ''}); "
        f"{sector_note} -> tiered by same-industry > mutual-rec > same-sector, "
        f"picking {len(chosen)} firms by within-tier size proximity: "
        f"{', '.join(trace_picks)}"
    )
    if protected_inactive:
        rationale += (
            f" [curation override: {', '.join(sorted(set(protected_inactive)))} flagged "
            f"inactive by provider (isActivelyTrading=false) but kept as curated peer(s)]"
        )

    return PeerScreenResult(
        tickers=chosen,
        tier_of=tier_of,
        rationale=rationale,
        dropped_nm=dropped_nm,
        dropped_role=dropped_role,
        dropped_non_common=dropped_non_common,
        dropped_duplicate=dropped_duplicate,
        dropped_delisted=dropped_delisted,
        pool_median_pe=pool_median,
        selected_median_pe=selected_median,
    )


def test_unnamed_representative_first_cross_interaction_exact() -> None:
    """Verify exact representative-first grouping when named and unnamed listings mix.

    - RY (no name, base='RY', 200B) arrives first.
    - RY.TO (name='ROYALBANKOFCANADA', base='RY', 205B) matches RY via unnamed fallback.
    - RYCL (name='ROYALBANKOFCANADA', base='RYCL', 195B) does NOT match RY because
      representative RY has empty name and base 'RYCL' != 'RY', so RYCL forms its own group.
    """
    payload = {
        "profile": {
            "company_name": "JPMorgan Chase & Co.",
            "sector": "Financial Services",
            "industry": "Banks - Diversified",
            "market_cap": 700_000_000_000.0,
        },
        "industry_screen": ["RY", "RY.TO", "RYCL", "BAC"],
        "stock_peers": [],
        "sector_screen": [],
        "quotes": {
            "RY": {"market_cap": 200_000_000_000.0, "pe": 14.0},
            "RY.TO": {"market_cap": 205_000_000_000.0, "pe": 14.5},
            "RYCL": {"market_cap": 195_000_000_000.0, "pe": 13.5},
            "BAC": {"market_cap": 350_000_000_000.0, "pe": 12.0},
        },
        "names": {
            "RY": "",
            "RY.TO": "Royal Bank of Canada",
            "RYCL": "Royal Bank of Canada",
            "BAC": "Bank of America Corp",
        },
    }
    opt = screen_peers(payload, "JPM")
    ref = _reference_screen_peers_nested(payload, "JPM")
    assert opt.model_dump() == ref.model_dump()
    assert "RY" in opt.tickers
    assert "RY.TO" in opt.dropped_duplicate
    assert "RYCL" in opt.tickers


def test_unnamed_before_named_insertion_order_parity() -> None:
    """When an unnamed group is created before a named group sharing a later candidate's
    normalized name and base symbol, the earlier unnamed group must win insertion-order
    representative-first matching (RY.TO -> RBC.L -> RY counterexample)."""
    payload = {
        "profile": {
            "company_name": "Target Corp",
            "sector": "Financials",
            "industry": "Banks",
            "market_cap": 200_000_000_000.0,
        },
        "industry_screen": ["RY.TO", "RBC.L", "RY"],
        "stock_peers": [],
        "sector_screen": [],
        "quotes": {
            "RY.TO": {"market_cap": 100_000_000_000.0, "pe": 12.0},
            "RBC.L": {"market_cap": 100_000_000_000.0, "pe": 13.0},
            "RY": {"market_cap": 100_000_000_000.0, "pe": 12.5},
        },
        "names": {
            "RY.TO": "",
            "RBC.L": "ROYAL",
            "RY": "ROYAL",
        },
    }
    opt = screen_peers(payload, "TGT")
    ref = _reference_screen_peers_nested(payload, "TGT")
    assert opt.model_dump() == ref.model_dump()
    assert set(opt.tickers) == {"RY", "RBC.L"}
    assert opt.dropped_duplicate == ["RY.TO"]


def test_same_name_multiple_mcap_buckets_above_ratio_tolerance() -> None:
    """Same normalized name separated by >3x market cap stays in distinct buckets,
    while intermediate caps attach to the first compatible representative."""
    payload = {
        "profile": {
            "company_name": "Target Corp",
            "sector": "Industrials",
            "industry": "Machinery",
            "market_cap": 500_000_000_000.0,
        },
        "industry_screen": ["A1", "A2", "A3", "A4"],
        "stock_peers": [],
        "sector_screen": [],
        "quotes": {
            "A1": {"market_cap": 10_000_000_000.0, "pe": 15.0},
            "A2": {"market_cap": 25_000_000_000.0, "pe": 16.0},  # 2.5x of A1 -> joins A1
            "A3": {"market_cap": 100_000_000_000.0, "pe": 18.0},  # 10x of A1 -> new bucket
            "A4": {"market_cap": 180_000_000_000.0, "pe": 19.0},  # 1.8x of A3 -> joins A3
        },
        "names": {
            "A1": "Apex Holdings Inc.",
            "A2": "Apex Holdings Inc.",
            "A3": "Apex Holdings Inc.",
            "A4": "Apex Holdings Inc.",
        },
    }
    opt = screen_peers(payload, "TGT")
    ref = _reference_screen_peers_nested(payload, "TGT")
    assert opt.model_dump() == ref.model_dump()
    # A2 dropped into A1's group (A1 larger? no, A2 larger -> A2 kept, A1 dropped).
    # A4 dropped into A3's group (A4 larger -> A4 kept, A3 dropped).
    assert opt.dropped_duplicate == ["A1", "A3"]
    assert set(opt.tickers) == {"A2", "A4"}


def test_normalize_issuer_name_unicode_and_noise_tokens() -> None:
    assert _normalize_issuer_name("The Royal Bank of Canada Class A") == "ROYALBANKOFCANADA"
    assert _normalize_issuer_name("Société Générale S.A.") == "SOCIÉTÉGÉNÉRALE"
    assert _normalize_issuer_name("A.P. Møller - Mærsk A/S") == "APMØLLERMÆRSK"
    assert _normalize_issuer_name("Foo_Bar Inc.") == "FOOBAR"
    assert _normalize_issuer_name("3M Company") == "3M"
    assert _normalize_issuer_name("") == ""


@pytest.mark.parametrize("seed", [3, 19, 42, 99, 777])
@pytest.mark.parametrize("semi", [False, True])
def test_randomized_differential_equivalence_against_nested_oracle(seed: int, semi: bool) -> None:
    """Randomized multi-regime payloads must match the O(N^2) nested oracle field-for-field."""
    rng = random.Random(seed + (1000 if semi else 0))
    target_mcap = 500_000_000_000.0
    n = 160

    quotes: dict[str, dict[str, float | None]] = {}
    names: dict[str, str] = {}
    profiles: dict[str, dict[str, str]] = {}
    active: dict[str, bool] = {}
    syms: list[str] = []
    issuer_pool = [f"Distinct Issuer {k}" for k in range(25)] + ["Collision Name", ""]

    mcap_by_sym: dict[str, float] = {}
    name_by_sym: dict[str, str] = {}
    for i in range(n):
        if i > 5 and rng.random() < 0.25:
            ref_sym = rng.choice(syms)
            suffix = rng.choice([".TO", ".L", ".HK", ".DE", ""])
            base = ref_sym.split(".", 1)[0].split("-", 1)[0]
            sym = f"{base}{suffix}" if suffix else f"{base}-B"
            if sym in quotes:
                sym = f"X{i:04d}{suffix}"
            mcap = mcap_by_sym[ref_sym] * rng.uniform(0.6, 1.8)
            nm = name_by_sym[ref_sym]
        elif rng.random() < 0.12:
            sym = f"P{i:04d}-PK" if rng.random() < 0.5 else f"B{i:04d}"
            mcap = target_mcap * 10 ** rng.uniform(-2.4, 1.3)
            nm = (
                f"Company {i} 6.375% Notes" if not sym.endswith("-PK") else f"Company {i} Preferred"
            )
        else:
            sym = f"S{i:04d}"
            mcap = target_mcap * 10 ** rng.uniform(-2.5, 1.4)
            nm = rng.choice(issuer_pool) if rng.random() < 0.35 else f"Unique Firm {i}"
        syms.append(sym)
        mcap_by_sym[sym] = mcap
        name_by_sym[sym] = nm
        pe_raw: float | None = (
            None
            if rng.random() < 0.05
            else (-rng.uniform(0.5, 40.0) if rng.random() < 0.18 else rng.uniform(4.0, 120.0))
        )
        quotes[sym] = {"market_cap": mcap, "pe": pe_raw}
        if rng.random() < 0.9:
            names[sym] = nm
        active[sym] = rng.random() > 0.15
        if semi or rng.random() < 0.3:
            desc = rng.choice(
                [
                    "Designs, develops, and supplies integrated circuits and GPU chipsets.",
                    "Operates semiconductor wafer foundry and fabrication processes.",
                    "Develops semiconductor equipment systems and lithography tools.",
                    "General industrial and enterprise software provider.",
                ]
            )
            profiles[sym] = {
                "company_name": nm or f"Fallback Firm {i}",
                "industry": "Semiconductors" if semi else "Software",
                "description": desc,
            }

    rng.shuffle(syms)
    payload = {
        "profile": {
            "company_name": "Target Corp Inc.",
            "sector": "Technology",
            "industry": "Semiconductors" if semi else "Software - Infrastructure",
            "market_cap": target_mcap,
            "description": (
                "Designs GPUs and integrated circuits." if semi else "Enterprise cloud software."
            ),
        },
        "industry_screen": syms[:70],
        "stock_peers": syms[40:110],
        "sector_screen": syms[70:],
        "quotes": quotes,
        "names": names,
        "profiles": profiles,
        "active": active,
    }
    protected = frozenset({syms[10], syms[50], "UNQUOTED"})

    for demote in (PEER_SCREEN_SIZE_GAP_DEMOTE, float("inf")):
        opt = screen_peers(payload, "TGT", protected_peers=protected, size_gap_demote=demote)
        ref = _reference_screen_peers_nested(
            payload, "TGT", protected_peers=protected, size_gap_demote=demote
        )
        assert opt.model_dump() == ref.model_dump()


def test_large_pool_5000_candidates_runs_under_half_second() -> None:
    """5,000-candidate pool must complete well under 0.5s (vs >5s O(N^2) nested scan)."""
    rng = random.Random(2027)
    target_mcap = 500_000_000_000.0
    n = 5_000
    quotes: dict[str, dict[str, float]] = {}
    names: dict[str, str] = {}
    syms: list[str] = []
    mcap_by_sym: dict[str, float] = {}
    name_by_sym: dict[str, str] = {}
    for i in range(n):
        if i > 0 and i % 7 == 0:
            prev = f"C{i - 1:05d}"
            sym = f"{prev}.TO"
            mcap = mcap_by_sym[prev] * 1.02
            nm = name_by_sym[prev]
        else:
            sym = f"C{i:05d}"
            mcap = target_mcap * 10 ** rng.uniform(-2.2, 1.2)
            nm = f"Collision {i % 40}" if i % 10 else f"Unique {i}"
        syms.append(sym)
        mcap_by_sym[sym] = mcap
        name_by_sym[sym] = nm
        quotes[sym] = {"market_cap": mcap, "pe": 20.0 + (i % 30)}
        if nm:
            names[sym] = nm

    payload = {
        "profile": {
            "company_name": "Target Corp",
            "sector": "Technology",
            "industry": "Software",
            "market_cap": target_mcap,
        },
        "industry_screen": syms[:2000],
        "stock_peers": syms[1500:3500],
        "sector_screen": syms[2500:],
        "quotes": quotes,
        "names": names,
    }
    t0 = time.perf_counter()
    res = screen_peers(payload, "TGT")
    elapsed = time.perf_counter() - t0
    assert len(res.tickers) == PEER_SCREEN_TOP_N
    assert PEER_ISSUER_MCAP_RATIO_TOL == 3.0
    assert elapsed < 0.5, f"screen_peers regressed to {elapsed:.3f}s on 5k candidates"
