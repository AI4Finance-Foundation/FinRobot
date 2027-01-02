"""Deterministic peer screening for comps (ADR-0014).

What this code does that raw LLM cannot: same candidate payload always yields
the same peer set, with a numeric trace an analyst can re-derive by hand. The
retired LLM selection picked different sets run-to-run, swinging the published
comps_pe target ±30% within one day (MSFT $487 → $636, 2026-06-05) — a number
that moves without the market moving is worse than no number.

Selection = tiered business affinity, then size proximity within tier
(empirically validated 2026-06-05 against MSFT/KO/NVDA/ADBE; pure size
proximity without tiers turned MSFT's comp sheet into a semiconductor basket):

  Tier 1  same FMP industry        (closest business definition)   ─┐ high
  Tier 2  FMP stock_peers list     (cross-recommendations)          ─┘ affinity
  Tier 3  same FMP sector          (cross-industry breadth fill — used ONLY when
                                    the affinity tiers can't field a viable set)

Within each tier candidates must pass the eligibility screen:
  - market cap inside the tier's band. The CEILING is 20x for every tier (never
    compare UP to a giant). The FLOOR differs by affinity: the high-affinity
    tiers (1, 2) use a wide 1/200x floor — a same-industry / cross-recommended
    name is a real comp even when much smaller, and a symmetric 1/20x floor
    excludes every actual peer of a mega-cap industry LEADER (TSLA's 1/20 floor
    is $77B, above all automakers but Toyota). The low-affinity sector tier (3)
    keeps the strict 1/20x floor so breadth fill can't drag in a $5B "peer".
  - positive trailing P/E (loss-makers carry no earnings-multiple information and
    are not trading comps; a NEGATIVE P/E is excluded here)

Tier 3 (cross-industry) is skipped entirely when tiers 1+2 yield ≥3 eligible
names: ≥3 genuine comps stand on their own, and padding an automaker's sheet with
same-sector retailers (Home Depot / McDonald's) only dilutes the median.

Note the MEMBER gate is only ``pe > 0`` — a positive-but-high trailing P/E (AMD
at 156x, ARM at 399x, both textbook NVDA competitors) stays IN the set for the
competitive landscape. The not-meaningful (NM) cap that keeps a distorting
multiple out of the comps_pe MEDIAN lives downstream in
``multiples.calculate_peer_statistics`` / ``calculate_core_pe`` (the touch-5
identity/multiple decoupling): membership and median-eligibility are separate
questions, so AMD can be a peer AND have its 156x trailing print excluded from
the median while its 62.5x FORWARD print drives ``median_forward_pe``.

then rank by |log(mcap / target_mcap)| ascending (ties: alphabetical), filling
``top_n`` slots tier by tier — with one re-ordering rule for the high-affinity
tiers (the mega-cap tier fix, 2026-07-07): a Tier-1/Tier-2 candidate whose size
gap vs the target exceeds ``PEER_SCREEN_SIZE_GAP_DEMOTE`` is DEMOTED behind both
near tiers into a single "far" pool ranked globally by size proximity. Tier
priority is a proxy for business affinity, but for a $2.9T target a same-industry
label 30x away carries less comp information than a cross-recommended mega-cap
1.5x away: MSFT's Software-Infrastructure Tier 1 fields 20 mid-caps that ate all
7 slots by same-tier size proximity while FMP's own stock_peers cross-
recommendations (AAPL/GOOGL/NVDA, ~1.6x) never got a slot — pricing MSFT off a
PLTR/PANW-median forward P/E (a +61% re-rating premise, 2026-07-07 external
review). Candidates within the gap keep exact tier order, so a small/mid-cap
target whose Tier 1 is size-adjacent is untouched; a curated/protected cohort
member is NEVER demoted (curation must beat every downstream gate — the
2026-06-14 MU lesson: WDC/STX sit >5x from MU and are precisely the members the
demotion would otherwise evict).
"""

from __future__ import annotations

import math
import re
from typing import Any, Final

from finrobot.engine.primitives.industry import semiconductor_role

from pydantic import BaseModel

PEER_SCREEN_TOP_N: Final[int] = 7
"""Slots to fill. 6-8 is the standard comp-sheet size; 7 keeps medians odd."""

PEER_SCREEN_MCAP_BAND: Final[float] = 20.0
"""Eligible market-cap band for the LOW-affinity sector tier: a same-sector but
cross-industry name must be within [1/20, 20]x of the target to be a comp."""

PEER_SCREEN_HIGH_AFFINITY_FLOOR_BAND: Final[float] = 200.0
"""Wider FLOOR divisor for the high-affinity tiers (same industry + stock_peers).

A same-industry or explicitly cross-recommended company is a real trading comp
even when it is much smaller — relative multiples (P/E, EV/EBITDA) are size-
normalised. The symmetric 20x floor breaks for mega-cap industry LEADERS: for
TSLA ($1.5T) the 1/20 floor is $77B, which excludes every actual automaker but
Toyota (GM $75.5B misses by $1.3B; Ferrari/Ford/Honda/Stellantis/Rivian all
below it) — so the sheet backfilled from the Consumer-Cyclical SECTOR with
McDonald's/Home Depot/TJX. The floor is widened to 1/200x for the affinity tiers
(≈$7.7B for TSLA: keeps TM/GM/RACE/Geely, drops micro-cap EV startups) while the
CEILING stays 20x (don't compare UP to a giant). The sector tier keeps the
strict band. Empirically validated 2026-06-09 against TSLA/MSFT/KO/NVDA."""

PEER_SCREEN_MIN_AFFINITY_FOR_SECTOR: Final[int] = 3
"""High-affinity peer count at/above which the cross-industry sector tier is NOT
used. With ≥3 genuine same-industry / cross-recommended comps a sheet stands on
its own; padding it with same-sector-different-industry names (retail for an
automaker) only dilutes the median. Below 3, sector breadth fill is the lesser
evil (some comp signal beats none) — the original mega-cap-thin-industry net."""

PEER_SCREEN_SIZE_GAP_DEMOTE: Final[float] = 5.0
"""Size-gap ratio (max/min vs the target) beyond which a HIGH-affinity candidate
(Tier 1 same-industry or Tier 2 stock_peers) loses its tier priority and is
demoted into the shared "far" pool drained AFTER both near tiers, ranked
globally by size proximity. Within the gap, tier order is untouched.

Calibration (2026-07-07, lead-signed, probed at G ∈ {3, 5, 7} on the
MSFT/AAPL/GOOGL/NVDA/AMZN/KO/JPM/MU/TSLA basket): 7/9 tickers keep an
identical set across the whole G range (their high-affinity candidates are
size-adjacent, or the far pool refills in the same proximity order), so the
value is structurally insensitive; G=5 is the robust midpoint. What it fixes:
a mega-cap whose same-industry tier holds only names 7–90x smaller (MSFT,
GOOGL) now leads with its cross-recommended true peers (~1.5x) instead of
letting Tier-1 label priority anchor the comps median on mid-caps. Ordinary
leader premia over genuine same-size peers (2–3x gaps) are untouched. NOT a
financial calibration of any multiple — it re-orders selection priority only;
eligibility (band / role / P/E member gates) and the sector-tier rule are
unchanged, and a protected/curated member is never demoted."""

PEER_ISSUER_MCAP_RATIO_TOL: Final[float] = 3.0
"""Same-issuer dedup guard: two candidates are only collapsed as ONE issuer when
their market caps agree within this ratio (max/min ≤ 3). Two listings of one
company (RY.TO / RY — Royal Bank of Canada on Toronto vs NYSE) carry a near-equal
market cap once FX-normalised (≈1x); dual-class shares (GOOGL / GOOG) differ only
by the class float split (≈1.05x). The identity signal is the normalized company
NAME; this size band is only a sanity guard that stops a name-normalization
collision (two DIFFERENT firms whose names collapse to the same token) from
merging a $10B name-twin into a $300B issuer. 3x leaves margin for quote-timing /
share-count drift while still blocking any real size mismatch."""

# Legal-form + share-class tokens stripped from a company name before comparing
# issuer identity. Deliberately conservative — legal suffixes and class markers
# ONLY, never semantic words like HOLDINGS / GROUP / AMERICAN — so distinct
# issuers that merely share a common word are NOT collapsed (the Coca-Cola family
# KO / KOF / COKE / CCEP each normalize to a DIFFERENT token, so they never merge).
_ISSUER_NAME_NOISE_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "THE",
        "INC",
        "INCORPORATED",
        "CORP",
        "CORPORATION",
        "CO",
        "COMPANY",
        "LTD",
        "LIMITED",
        "LLC",
        "LLP",
        "LP",
        "PLC",
        "SA",
        "SAB",
        "AG",
        "NV",
        "SE",
        "AB",
        "ASA",
        "OYJ",
        "SPA",
        "KGAA",
        "GMBH",
        "CLASS",
        "CL",
        "SERIES",
        "SER",
        "ADR",
    }
)


class PeerScreenResult(BaseModel):
    """Deterministic screening outcome + the trace that makes it auditable."""

    tickers: list[str]
    """Selected peers, tier order then size-proximity order."""

    tier_of: dict[str, int]
    """Selected ticker → tier (1 = same industry, 2 = stock_peers, 3 = sector)."""

    rationale: str
    """Algorithm trace: pool size → eligibility cuts → per-pick tier/size ratio.

    Replaces the retired LLM free-text rationale so the report's peer list is
    re-derivable by hand instead of justified by prose."""

    dropped_nm: list[str]
    """Eligible-by-size candidates excluded for a non-positive (loss-maker) P/E.

    The MEMBER gate is ``pe > 0`` only — a positive-but-high P/E (AMD 156x, ARM
    399x) stays in the set; the NM cap that keeps a distorting multiple out of the
    median lives downstream in ``multiples``. So this list is loss-makers, not
    high-multiple names (touch-5 identity/multiple decoupling)."""

    dropped_role: list[str] = []
    """Candidates excluded because their value-chain role does not match the target.

    Example: for a fabless/design semiconductor target, foundries (TSM/UMC/GFS)
    and semiconductor equipment vendors (ASML/LRCX/AMAT/KLAC) are suppliers, not
    trading-comps. The rule is deterministic and based on provider profile text,
    not on LLM rationale wording.
    """

    dropped_non_common: list[str] = []
    """Candidates excluded as a NON-common-stock listing (preferred / warrant / unit /
    right), which are not trading comps for a common-equity valuation.

    A preferred listing (FMP ``MER-PK`` = Merrill Lynch preferred series K, ``RY-PZ``,
    ``BAC-PB``) trades on its coupon near par (~$25), not on the issuer's common
    equity, and FMP attributes the PARENT's market cap + income statement to it — so
    it double-weights the parent AND its bank net-revenue caliber collapses to
    non-positive, which then failed the WHOLE peer set's sanity check (Citigroup
    comps 2026-07-02: MER-PK → statistical_bench degraded → median_pb=None, a single
    bad listing crashing the report). Dropped here so it never enters the set; the
    same-issuer dedup only caught the ones whose common was ALSO present (RY-PZ.TO
    beside RY), which is why MER-PK slipped through.
    """

    dropped_duplicate: list[str] = []
    """Candidates excluded as the redundant listing of an issuer already in the set.

    A company cross-listed on two exchanges (RY.TO Toronto + RY NYSE = Royal Bank
    of Canada) or carrying dual share classes (GOOGL + GOOG = Alphabet) arrives as
    two candidate tickers with near-identical market cap. Counting both double-
    weights that one issuer in the peer MEDIAN (JPM's median P/B was inflated +26%
    by RY.TO and RY both landing in the set, 2026-07-02). The redundant listing —
    the exchange-suffixed / non-target-market one — is dropped here so each issuer
    contributes to the median exactly once; the surviving primary listing keeps its
    slot and the freed slot is refilled from the pool.
    """

    dropped_delisted: list[str] = []
    """Candidates excluded as a delisted / renamed listing the provider flags
    ``isActivelyTrading=False``.

    A dead ticker freezes at its last trade with a stale market cap (VMware ``VMW``,
    absorbed into Broadcom 2023, prints a ~$61B cap at a frozen $142.48; old Block
    ``SQ``, renamed ``XYZ`` in 2025, prints a stale cap) — it is not a live trading
    comp and pollutes the peer median / competitive landscape. Only an EXPLICIT
    ``False`` lands here; a candidate whose liveness is UNKNOWN (absent from the
    payload's ``active`` map — a stale pre-``active`` cache row, or a stock-peers-only
    name whose profile fetch failed) is NOT dropped, so a missing signal never
    mis-kills a live peer. A protected/curated cohort member flagged inactive is kept
    (curation override) and disclosed in the rationale, not listed here.
    """

    pool_median_pe: float | None
    """Median trailing P/E of the FULL eligible pool (pre-top-N). Baseline for
    the selection tripwire: a selected-set median far from the pool median
    means the top-N slice is unrepresentative of the candidate universe."""

    selected_median_pe: float | None
    """Median trailing P/E of the selected set (selection-stage, as-reported
    caliber — the published comps multiple is recomputed downstream on the
    normalized core caliber; this one only drives the tripwire + trace)."""


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _value_chain_compatible(
    target_profile: dict[str, Any],
    candidate_profile: dict[str, Any] | None,
) -> bool:
    target_role = semiconductor_role(target_profile)
    if target_role is None:
        return True

    candidate_role = semiconductor_role(candidate_profile)
    if candidate_role is None:
        return False

    if target_role == "design":
        return candidate_role in {"design", "semiconductor_other"}
    if target_role in {"foundry", "equipment"}:
        return candidate_role == target_role
    return candidate_role not in {"foundry", "equipment"} or target_role == candidate_role


def _normalize_issuer_name(name: str) -> str:
    """Collapse a company name to a stable issuer key for cross-listing dedup.

    Uppercases, drops punctuation, removes legal-form / share-class noise tokens
    (``_ISSUER_NAME_NOISE_TOKENS``) and any trailing single-letter class marker,
    then joins the rest with no separators. "Royal Bank of Canada" (RY and RY.TO
    both) → ``ROYALBANKOFCANADA``; "Alphabet Inc. Class A" / "Alphabet Inc." →
    ``ALPHABET``. Returns ``""`` for an empty/absent name (no identity → the caller
    falls back to the base symbol and never merges on an empty key)."""
    tokens = [
        t for t in _ALNUM_TOKEN_RE.findall(name.upper()) if t not in _ISSUER_NAME_NOISE_TOKENS
    ]
    while tokens and len(tokens[-1]) == 1 and tokens[-1].isalpha():
        tokens.pop()  # trailing class letter ("ALPHABET A")
    return "".join(tokens)


# Preferred-share listings are not common-equity trading comps. FMP encodes them
# with a ``-P<series>`` class segment after a HYPHEN: ``MER-PK`` (Merrill Lynch pref
# series K), ``RY-PZ``, ``BAC-PB``, ``WFC-PL``, ``TD-PFK`` (P + multi-letter series),
# and bare ``-P``. Common-stock DUAL-CLASS listings ALSO use a hyphen (BRK-B, HEI-A,
# GEF-B) — those are real comps, so we match ONLY a ``P``-prefixed class code (which
# only preferred uses), never a bare ``-A``/``-B`` class letter. Checked against the
# base symbol (exchange suffix ``.TO`` stripped first).
_PREFERRED_TICKER_RE: Final[re.Pattern[str]] = re.compile(r"-P[A-Z]{0,3}$")
# Name-based backstop for a non-common listing whose ticker carries NO ``-P`` marker
# (a bare 3-letter symbol) — the case the ticker regex above misses entirely. FMP
# lists a preferred / baby-bond under a plain symbol named after its PARENT plus an
# instrument descriptor (AEB "Aegon N.V. PERP CAP FLTG RT", AED "PERP CAP SECS",
# AEH "PRP CP SEC 6.375", ATHS "Athene Holding Ltd. 7.250% Fixe"): these fetch the
# PARENT's balance sheet against a ~$25-par price → a garbage ~6x P/B that dragged
# HIG's / AIG's insurer P/B median to 2-4x the true value (2026-07-06). The tokens
# are the perpetual-capital / capital-securities / subordinated-note phrases specific
# to preferreds — deliberately multi-word ("CAP SEC", not bare "CAP") so a real name
# like "Arch Capital" / "Ares Capital" / "Aegon Ltd." (the actual common) is untouched.
_NON_COMMON_NAME_TOKENS: Final[tuple[str, ...]] = (
    "PFD",
    "PREF",
    "PREFERRED",
    "WARRANT",
    "PERP CAP",
    "PRP CP",
    "CAP SEC",
    "CAP FLTG",
    "CP SEC",
    "SUBORDINAT",
    "DEBENTURE",
)
# A coupon rate spelled into the name ("7.250%", "6.375%", "5.5%") is a preferred /
# note / baby-bond signature — a common-equity name never carries a rate. The primary
# general catch for the bare-symbol preferreds the token list can't enumerate.
_COUPON_RATE_RE: Final[re.Pattern[str]] = re.compile(r"\d\.\d{1,3}\s*%")
# Alphanumeric token extractor matching ``ch.isalnum()`` across all Unicode code
# points (excludes ``_`` which ``\w`` would include).
_ALNUM_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[^\W_]+")


def _is_non_common_listing(ticker: str, raw_name: str) -> bool:
    """Whether a candidate is a non-common-stock listing (preferred / warrant / …),
    which must not enter a common-equity comp set."""
    return _is_non_common_listing_base(_base_symbol(ticker), raw_name)


def _is_non_common_listing_base(base: str, raw_name: str) -> bool:
    """Non-common check using an already-normalized base symbol."""
    if _PREFERRED_TICKER_RE.search(base):
        return True
    if not raw_name:
        return False
    up = raw_name.upper()
    if any(tok in up for tok in _NON_COMMON_NAME_TOKENS):
        return True
    return _COUPON_RATE_RE.search(up) is not None


def _base_symbol(ticker: str) -> str:
    """Ticker with any exchange suffix stripped (``RY.TO`` → ``RY``, ``RY`` → ``RY``).

    Used only as the FALLBACK issuer key when a company name is unavailable — a
    shared base symbol across a suffixed / unsuffixed pair is a strong cross-listing
    signal (also covers dual-class dotted US tickers ``BRK.A`` / ``BRK.B``)."""
    return ticker.upper().split(".", 1)[0]


def _has_exchange_suffix(ticker: str) -> bool:
    """Whether the ticker carries an exchange suffix (a ``.`` segment, e.g. ``.TO``).

    Drives the "keep the primary listing" rule: within a same-issuer group the
    unsuffixed listing (the US / target-market ticker ``RY``) is preferred over the
    exchange-suffixed one (``RY.TO``)."""
    return "." in ticker


def _same_issuer(
    mcap_a: float,
    name_a: str,
    base_a: str,
    mcap_b: float,
    name_b: str,
    base_b: str,
) -> bool:
    """Whether two candidates are the SAME issuer (a cross-listing / dual-class pair).

    Requires the market caps to agree within ``PEER_ISSUER_MCAP_RATIO_TOL`` (the
    sanity guard), then: when BOTH normalized names are present, the names are
    authoritative — equal ⇒ same issuer, different ⇒ different issuer even if the
    base symbols coincide (this is the veto that stops the same ticker string
    meaning different companies on two exchanges from merging). When a name is
    missing (a stale payload without the ``names`` map) it falls back to base-symbol
    equality. Either market cap ≤ 0 → never merge (fail-safe: keep both)."""
    if mcap_a <= 0 or mcap_b <= 0:
        return False
    if max(mcap_a, mcap_b) / min(mcap_a, mcap_b) > PEER_ISSUER_MCAP_RATIO_TOL:
        return False
    if name_a and name_b:
        return name_a == name_b
    return base_a == base_b


def screen_peers(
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
    """Screen the raw PEER_CANDIDATES payload into a deterministic peer set.

    ``payload`` is the raw dict shipped by the provider
    (``DataType.PEER_CANDIDATES``): profile / stock_peers / industry_screen /
    sector_screen / quotes. Defensive parsing here mirrors the
    forward_estimates precedent — the operator owns interpretation, the
    provider stays raw.

    ``protected_peers`` is the hand-curated commodity-cyclical cohort
    (``cyclical_peers.cyclical_peer_group``) for a memory/storage target — the
    one set the provider's industry tags AND the description-based role
    classifier BOTH fail on. Two failure modes the curated anchor must override:
    (1) a pure storage maker's description carries no semiconductor token, so
    ``semiconductor_role`` returns None and the value-chain gate rejects it
    (Seagate/STX: "global provider of advanced data storage technology", zero
    chip/wafer/semiconductor words — role-dropped while it IS MU's真同业); and
    (2) even a cohort member that survives the role gate (WDC) loses the
    intra-tier size-proximity race to the giant logic-semis also tagged
    "Semiconductors" (AMD $846B / AVGO $1.8T / NVDA $4.95T vs WDC $182B), so it
    never reaches the top-N. A protected member therefore bypasses the role gate
    AND is PINNED to the front of Tier 1 (ahead of size-proximity fill). It
    still must clear the size band + ``pe > 0`` member gate and have a provider
    quote — protection asserts "this is a genuine comp", not "ship it blind".
    Empirically validated 2026-06-14: MU keeps WDC/STX/SNDK instead of a sheet
    of 5 logic semis whose growth-stock P/E mispriced the comps median.

    Raises:
        ValueError: when the target's market cap is unavailable (eligibility
            is undefined without it) — callers degrade the comps step.
    """
    target = target_ticker.strip().upper()
    protected = frozenset(p.strip().upper() for p in protected_peers) - {target}
    profile = payload.get("profile") or {}
    target_profile = profile if isinstance(profile, dict) else {}
    try:
        target_mcap = float(target_profile.get("market_cap") or 0.0)
    except (TypeError, ValueError):
        target_mcap = 0.0
    if target_mcap <= 0:
        raise ValueError(
            f"peer screen for {target}: target market cap unavailable in candidate "
            "payload — size band undefined, comps step must degrade"
        )

    quotes_raw = payload.get("quotes") or {}
    quotes: dict[str, tuple[float, float | None]] = {}
    for sym, q in quotes_raw.items():
        if not isinstance(q, dict):
            continue
        try:
            mcap = float(q.get("market_cap") or 0.0)
        except (TypeError, ValueError):
            continue
        pe_raw = q.get("pe")
        try:
            pe = float(pe_raw) if pe_raw is not None else None
        except (TypeError, ValueError):
            pe = None
        quotes[str(sym).upper()] = (mcap, pe)

    # Liveness (isActivelyTrading) per candidate. Only genuine booleans are kept:
    # an absent sym is UNKNOWN, not dead, so an old pre-``active`` cache payload (no
    # key at all) or a candidate the provider couldn't classify is never dropped for
    # liveness. The gate below acts ONLY on an explicit ``active[sym] is False``.
    active_raw = payload.get("active") or {}
    active: dict[str, bool] = {}
    if isinstance(active_raw, dict):
        for sym, val in active_raw.items():
            if isinstance(val, bool):
                active[str(sym).upper()] = val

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

    # Precompute target role and market-cap band bounds once instead of
    # recomputing semiconductor_role(target_profile) and target_mcap divisions
    # on every candidate across multiple tier passes.
    target_role = semiconductor_role(target_profile)
    min_mcap_high = target_mcap / high_affinity_floor_band
    min_mcap_sector = target_mcap / mcap_band
    max_mcap = target_mcap * mcap_band

    # ── Same-issuer dedup (cross-listing / dual-class) ────────────────────────
    # A company reachable under two tickers (RY.TO Toronto + RY NYSE = Royal Bank
    # of Canada; GOOGL + GOOG = Alphabet) must count ONCE, or its multiple double-
    # weights the peer median (JPM median P/B +26%, 2026-07-02). Issuer identity =
    # normalized company name (authoritative) with a market-cap sanity band; the
    # base symbol is the fallback key when a name is unavailable. Names come from
    # the provider's top-level ``names`` map, falling back to the semiconductor
    # ``profiles`` company_name (the only target class that ships profiles).
    names_raw = payload.get("names") or {}
    cand_names: dict[str, str] = {}
    raw_names: dict[str, str] = {}
    if isinstance(names_raw, dict):
        for sym, nm in names_raw.items():
            up_sym = str(sym).upper()
            raw_str = str(nm or "")
            cand_names[up_sym] = _normalize_issuer_name(raw_str)
            raw_names[up_sym] = raw_str
    for sym, prof in profiles.items():
        raw_names.setdefault(sym, str(prof.get("company_name") or ""))
        if not cand_names.get(sym):
            cand_names[sym] = _normalize_issuer_name(str(prof.get("company_name") or ""))
    target_name = _normalize_issuer_name(str(target_profile.get("company_name") or ""))
    target_base = _base_symbol(target)

    # Single pass over tiers: record first-seen tier for every unique non-target
    # symbol, count quoted pool size, and detect non-common listings (preferred /
    # warrant / baby-bond) once per unique quoted ticker.
    first_tier: dict[str, int] = {}
    non_common_drop: set[str] = set()
    seen_pool_count = 0
    raw_names_get = raw_names.get
    for tier_idx, tier_syms in enumerate(tiers, start=1):
        for sym in tier_syms:
            if sym == target or sym in first_tier:
                continue
            first_tier[sym] = tier_idx
            if sym in quotes:
                seen_pool_count += 1
                if _is_non_common_listing_base(_base_symbol(sym), raw_names_get(sym, "")):
                    non_common_drop.add(sym)
    dropped_non_common = sorted(non_common_drop)

    def _keep_rank(sym: str) -> tuple[int, int, int, float, str]:
        # Lower = kept. Prefer a curated/protected member, then a LIVE listing over a
        # delisted / renamed one, then the primary listing (no exchange suffix = US /
        # target-market ticker), then the larger cap (more-liquid listing), ties broken
        # alphabetically for determinism. The liveness key demotes ONLY an explicit
        # isActivelyTrading=False — UNKNOWN ranks WITH live (``is not False``) so a pair
        # whose liveness is unknown (RY / RY.TO) still resolves on the no-suffix key
        # exactly as before. This is what keeps the live listing of a same-issuer pair:
        # old Block SQ (False) loses to XYZ (True) even though SQ's stale frozen cap is
        # the larger of the two (which would otherwise win the -cap tiebreak).
        return (
            0 if sym in protected else 1,
            0 if active.get(sym) is not False else 1,
            1 if _has_exchange_suffix(sym) else 0,
            -quotes[sym][0],
            sym,
        )

    tol = PEER_ISSUER_MCAP_RATIO_TOL
    dup_drop: set[str] = set()
    remaining: list[str] = []
    base_of: dict[str, str] = {}
    cand_names_get = cand_names.get

    # Filter band-eligible candidates and exclude target self-comps in one pass.
    for sym, tier_idx in first_tier.items():
        q = quotes.get(sym)
        if q is None:
            continue
        mcap = q[0]
        min_mcap = min_mcap_sector if tier_idx >= 3 else min_mcap_high
        if mcap <= 0 or not (min_mcap <= mcap <= max_mcap):
            continue
        base = _base_symbol(sym)
        base_of[sym] = base
        if max(mcap, target_mcap) / min(mcap, target_mcap) <= tol:
            nm = cand_names_get(sym, "")
            if (nm == target_name) if (nm and target_name) else (base == target_base):
                dup_drop.add(sym)
                continue
        remaining.append(sym)

    # Hash-indexed O(N) issuer grouping preserving exact representative-first
    # insertion-order equivalence of _same_issuer():
    #   - Every newly created group gets a monotonically increasing group_id.
    #   - Named groups (rep has non-empty norm_name) are indexed in
    #     named_groups[norm_name] in ascending group_id order.
    #   - Unnamed groups (rep has empty norm_name) are indexed in
    #     unnamed_groups[base] in ascending group_id order.
    #   - All groups (named + unnamed) are indexed in groups_by_base[base] in
    #     ascending group_id order.
    # For an incoming named candidate, both named_groups[nm] and
    # unnamed_groups[base] are checked and the compatible match with the smaller
    # group_id wins — matching the earliest-created group in insertion order.
    named_groups: dict[str, list[tuple[int, float, list[str]]]] = {}
    unnamed_groups: dict[str, list[tuple[int, float, list[str]]]] = {}
    groups_by_base: dict[str, list[tuple[int, float, list[str]]]] = {}
    multi_member_groups: list[list[str]] = []
    next_group_id = 0

    for sym in remaining:
        mcap = quotes[sym][0]
        nm = cand_names_get(sym, "")
        base = base_of[sym]
        matched_group: list[str] | None = None

        if nm:
            named_gid: int | None = None
            named_grp: list[str] | None = None
            nbuckets = named_groups.get(nm)
            if nbuckets is not None:
                for gid, rep_mcap, grp in nbuckets:
                    lo, hi = (mcap, rep_mcap) if mcap <= rep_mcap else (rep_mcap, mcap)
                    if hi / lo <= tol:
                        named_gid = gid
                        named_grp = grp
                        break

            unnamed_gid: int | None = None
            unnamed_grp: list[str] | None = None
            ubuckets = unnamed_groups.get(base)
            if ubuckets is not None:
                for gid, rep_mcap, grp in ubuckets:
                    lo, hi = (mcap, rep_mcap) if mcap <= rep_mcap else (rep_mcap, mcap)
                    if hi / lo <= tol:
                        unnamed_gid = gid
                        unnamed_grp = grp
                        break

            if (
                named_gid is not None
                and named_grp is not None
                and (unnamed_gid is None or named_gid < unnamed_gid)
            ):
                named_grp.append(sym)
                matched_group = named_grp
            elif unnamed_grp is not None:
                unnamed_grp.append(sym)
                matched_group = unnamed_grp
            else:
                grp = [sym]
                named_groups.setdefault(nm, []).append((next_group_id, mcap, grp))
                groups_by_base.setdefault(base, []).append((next_group_id, mcap, grp))
                next_group_id += 1

            if matched_group is not None and len(matched_group) == 2:
                multi_member_groups.append(matched_group)
        else:
            bbuckets = groups_by_base.get(base)
            if bbuckets is not None:
                for _gid, rep_mcap, grp in bbuckets:
                    lo, hi = (mcap, rep_mcap) if mcap <= rep_mcap else (rep_mcap, mcap)
                    if hi / lo <= tol:
                        grp.append(sym)
                        matched_group = grp
                        break
            if matched_group is None:
                grp = [sym]
                unnamed_groups.setdefault(base, []).append((next_group_id, mcap, grp))
                groups_by_base.setdefault(base, []).append((next_group_id, mcap, grp))
                next_group_id += 1
            elif len(matched_group) == 2:
                multi_member_groups.append(matched_group)

    for group in multi_member_groups:
        primary = min(group, key=_keep_rank)
        dup_drop.update(s for s in group if s != primary)
    dropped_duplicate = sorted(dup_drop)

    # Single-pass eligibility, value-chain role, log-size distance, and
    # near/far partitioning — avoids re-scanning tiers, re-running
    # semiconductor_role(), re-computing math.log(), and re-checking _eligible().
    dropped_nm: list[str] = []
    dropped_role: list[str] = []
    dropped_delisted: list[str] = []
    protected_inactive: list[str] = []  # curated members the provider flags inactive
    high_affinity_count = 0
    # Pre-keyed sort tuples: (prot_rank, log_dist, sym, pe) / (prot_rank, log_dist, sym, tier, pe)
    tier1_near: list[tuple[int, float, str, float]] = []
    tier2_near: list[tuple[int, float, str, float]] = []
    tier3_eligible: list[tuple[int, float, str, float]] = []
    far_origin: dict[str, int] = {}
    far_entries: list[tuple[int, float, str, int, float]] = []

    profiles_get = profiles.get
    for sym, tier_idx in first_tier.items():
        q = quotes.get(sym)
        if q is None:
            continue
        mcap, pe = q
        min_mcap = min_mcap_sector if tier_idx >= 3 else min_mcap_high
        if mcap <= 0 or not (min_mcap <= mcap <= max_mcap):
            continue
        if sym in dup_drop:
            # Redundant listing of an issuer kept elsewhere in the set (or the
            # target itself under another ticker) — already in dropped_duplicate.
            continue
        if sym in non_common_drop:
            # Preferred / warrant / non-common listing — already in
            # dropped_non_common; not a common-equity trading comp.
            continue
        is_prot = sym in protected
        if active.get(sym) is False:
            if is_prot:
                protected_inactive.append(sym)
            else:
                dropped_delisted.append(sym)
                continue
        if not is_prot and target_role is not None:
            candidate_role = semiconductor_role(profiles_get(sym))
            if candidate_role is None:
                dropped_role.append(sym)
                continue
            if target_role == "design":
                if candidate_role not in ("design", "semiconductor_other"):
                    dropped_role.append(sym)
                    continue
            elif target_role in ("foundry", "equipment"):
                if candidate_role != target_role:
                    dropped_role.append(sym)
                    continue
            elif candidate_role in ("foundry", "equipment"):
                dropped_role.append(sym)
                continue
        if pe is None or pe <= 0.0:
            dropped_nm.append(sym)
            continue

        prot_rank = 0 if is_prot else 1
        log_dist = abs(math.log(mcap / target_mcap))
        if tier_idx <= 2:
            high_affinity_count += 1
            is_near = (
                True
                if is_prot
                else (max(mcap, target_mcap) / min(mcap, target_mcap) <= size_gap_demote)
            )
            if is_near:
                if tier_idx == 1:
                    tier1_near.append((prot_rank, log_dist, sym, pe))
                else:
                    tier2_near.append((prot_rank, log_dist, sym, pe))
            else:
                far_origin[sym] = tier_idx
                far_entries.append((prot_rank, log_dist, sym, tier_idx, pe))
        else:
            tier3_eligible.append((prot_rank, log_dist, sym, pe))

    # The cross-industry sector tier (3) is breadth fill of last resort: skip it
    # entirely when the high-affinity tiers (1+2) already field a viable set.
    use_sector = high_affinity_count < min_affinity_for_sector
    eligible_pool_pes = [pe for _, _, _, pe in tier1_near]
    eligible_pool_pes.extend(pe for _, _, _, pe in tier2_near)
    eligible_pool_pes.extend(pe for _, _, _, _, pe in far_entries)
    if use_sector:
        eligible_pool_pes.extend(pe for _, _, _, pe in tier3_eligible)

    chosen: list[str] = []
    tier_of: dict[str, int] = {}
    trace_picks: list[str] = []
    chosen_pes: list[float] = []

    # Near high-affinity tiers first, exact tier order — sorting each bucket
    # lazily only when slots remain to fill.
    if tier1_near:
        tier1_near.sort()
        for _prot_rank, dist, sym, pe in tier1_near:
            if len(chosen) >= top_n:
                break
            chosen.append(sym)
            tier_of[sym] = 1
            chosen_pes.append(pe)
            trace_picks.append(f"{sym}(T1, {math.exp(dist):.2g}x size)")

    if len(chosen) < top_n and tier2_near:
        tier2_near.sort()
        for _prot_rank, dist, sym, pe in tier2_near:
            if len(chosen) >= top_n:
                break
            chosen.append(sym)
            tier_of[sym] = 2
            chosen_pes.append(pe)
            trace_picks.append(f"{sym}(T2, {math.exp(dist):.2g}x size)")

    # Demoted far pool: drained AFTER both near tiers, ranked GLOBALLY by size
    # proximity across Tier 1 + Tier 2.
    if len(chosen) < top_n and far_entries:
        far_entries.sort()
        for _prot_rank, dist, sym, origin_tier, pe in far_entries:
            if len(chosen) >= top_n:
                break
            chosen.append(sym)
            tier_of[sym] = origin_tier
            chosen_pes.append(pe)
            trace_picks.append(f"{sym}(T{origin_tier}→far, {math.exp(dist):.2g}x size)")

    # Sector breadth fill of last resort — untouched by the demotion rule.
    if len(chosen) < top_n and use_sector and tier3_eligible:
        tier3_eligible.sort()
        for _prot_rank, dist, sym, pe in tier3_eligible:
            if len(chosen) >= top_n:
                break
            chosen.append(sym)
            tier_of[sym] = 3
            chosen_pes.append(pe)
            trace_picks.append(f"{sym}(T3, {math.exp(dist):.2g}x size)")

    selected_median = _median(chosen_pes)
    pool_median = _median(eligible_pool_pes)

    sector_note = (
        f"high-affinity tier (same industry + mutual-rec) {high_affinity_count} firms "
        f">= {min_affinity_for_sector}, skipping the cross-industry same-sector tier"
        if not use_sector
        else f"high-affinity tier only {high_affinity_count} firms < {min_affinity_for_sector}, "
        f"enabling the same-sector tier to top up (strict band [{1 / mcap_band:.2g}x, {mcap_band:.0f}x])"
    )
    if far_origin:
        # Demotion is a re-ordering, not a drop — but the trace must still say who
        # was demoted and why, or the tier labels in the picks read as contradictory
        # (a T2 pick ahead of T1 names). Mirrors the cap-trim naming lesson
        # (2026-07-03): every silently re-ranked candidate is a broken audit trail.
        sector_note += (
            f"; {len(far_origin)} high-affinity candidate(s) beyond the {size_gap_demote:.0f}x "
            f"size gap demoted behind the near tiers into a global size-proximity pool "
            f"(mega-cap tier fix: tier priority is an affinity proxy and stops outranking "
            f"size past that gap)"
        )
    rationale = (
        f"Deterministic screen: candidate pool {seen_pool_count} firms -> high-affinity market-cap band "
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
        # Rare: a curated cohort member (e.g. a storage peer for MU) the provider flags
        # inactive. It is kept by the curation override (it beat the liveness gate), so
        # the analyst-facing trace must disclose the override rather than hide it.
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
