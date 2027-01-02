"""Differential equivalence, edge-case, and scaling tests for catalyst near-duplicate clustering."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest

import finrobot.engine.compute.operators.catalyst as cat_mod
from finrobot.engine.compute.operators.catalyst import (
    _DEDUP_JACCARD_MIN,
    _EVENT_TYPE_KEYWORD_BUCKETS,
    _GENERIC_ENTITY_WORDS,
    _TITLE_STOPWORDS,
    _disagreement_note,
    _event_type_bucket,
    _headline_entities,
    _is_near_duplicate,
    _jaccard,
    _strip_dominant_entities,
    _title_tokens,
    _url_domain,
    cluster_near_duplicates,
)
from finrobot.engine.models.financial import CatalystEvent

_CATEGORIES = ("earnings", "product_launch", "regulatory", "acquisition", "management", "market")
_SENTIMENTS = ("positive", "negative", "neutral")


def _reference_cluster_near_duplicates(events: list[CatalystEvent]) -> list[CatalystEvent]:
    """Direct O(N^2) brute-force reference implementation of single-linkage clustering."""
    n = len(events)
    if n <= 1:
        return [e.model_copy(update={"source_count": 1}) for e in events]

    entity_sets = _strip_dominant_entities([_headline_entities(e.headline) for e in events])
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for i in range(n):
        for j in range(i + 1, n):
            if find(i) != find(j) and _is_near_duplicate(
                events[i], events[j], entity_sets[i], entity_sets[j]
            ):
                union(i, j)

    clusters: dict[int, list[int]] = {}
    order: list[int] = []
    for i in range(n):
        root = find(i)
        if root not in clusters:
            clusters[root] = []
            order.append(root)
        clusters[root].append(i)

    result: list[CatalystEvent] = []
    for root in order:
        members = clusters[root]
        rep_idx = max(members, key=lambda k: (events[k].impact_score * events[k].probability, -k))
        rep = events[rep_idx].model_copy(update={"source_count": len(members)})
        if len(members) > 1:
            note = _disagreement_note([events[k] for k in members])
            if note:
                rep = rep.model_copy(update={"reasoning": f"{rep.reasoning} {note}".strip()})
        result.append(rep)
    return result


def _make_event(
    headline: str,
    *,
    category: str = "market",
    sentiment: str = "neutral",
    impact_score: int = 3,
    probability: float = 0.7,
    published: datetime | None = None,
    url: str | None = None,
    reasoning: str = "Analysis",
) -> CatalystEvent:
    return CatalystEvent(
        headline=headline,
        category=category,  # type: ignore[arg-type]
        sentiment=sentiment,  # type: ignore[arg-type]
        impact_score=impact_score,
        probability=probability,
        published=published,
        url=url,
        reasoning=reasoning,
    )


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://Example.COM/path/to/story?utm=1#top",
        "http://news.ycombinator.com:8080/item?id=1",
        "https://user:pass@Host.COM/x",
        "https://[::1]/ipv6",
        "https://[::1/malformed-ipv6",
        "//protocol-relative.example.com/a",
        "no-scheme.example.com/a",
        "mailto:editor@example.com",
        "http://",
        "https:///empty-host",
        "  https://leading-space.example.com/a",
        "ht\ttp://tab.example.com/a",
        "ht\ntp://newline.example.com/a",
        "bad scheme://invalid.example.com/a",
        "https://host.example.com;params/a",
        "https://host.example.com?q=1",
        "https://host.example.com#frag",
        "HTTP://UPPER.EXAMPLE.COM/A",
        "custom+1.0-a://MyHost.NET/z",
    ],
)
def test_url_domain_matches_urlparse_exactly(url: str | None) -> None:
    if not url:
        expected = None
    else:
        try:
            expected = urlparse(url).netloc.lower() or None
        except ValueError:
            expected = None
    assert _url_domain(url) == expected


def test_helper_parity_tokens_entities_buckets_jaccard() -> None:
    headlines = [
        "Company to acquire rival amid class action lawsuit",
        "Pursuit of growth drives Q3 revenue beat",
        "CEO steps down after workforce reduction and job cuts",
        "Investigating potential claims regarding Azure outages",
        "the and or of to in on for with at by from a an 12345 !!!",
        "",
        "A B C D Dynamics iPhone",
        "Fine print vs fined $50M penalty settlement antitrust probe",
        "Resignation announced as board names CEO successor",
        "Buyout takeover merger divestiture downsizing layoffs",
    ]
    for h in headlines:
        # _event_type_bucket parity with naive first-bucket substring scan
        low = h.lower()
        expected_bucket = None
        for bucket, phrases in _EVENT_TYPE_KEYWORD_BUCKETS.items():
            if any(p in low for p in phrases):
                expected_bucket = bucket
                break
        assert _event_type_bucket(h) == expected_bucket

        # _headline_entities parity against exact reference formula
        raw_ents = _headline_entities(h)
        expected_ents = frozenset(
            w.lower()
            for w in cat_mod._ENTITY_WORD_RE.findall(h)
            if len(w) >= 2
            and w.lower() not in _TITLE_STOPWORDS
            and w.lower() not in _GENERIC_ENTITY_WORDS
        )
        assert raw_ents == expected_ents

        # _title_tokens parity
        toks = _title_tokens(h)
        assert toks.isdisjoint(_TITLE_STOPWORDS)
        assert _jaccard(toks, toks) == (1.0 if toks else 0.0)
        assert _jaccard(frozenset(), frozenset()) == 0.0


def test_exact_window_boundary_3d23h59m_vs_4d00h00m() -> None:
    """Window boundary matches abs((a - b).days) <= 3 exactly (sub-microsecond precision)."""
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    just_in = t0 + timedelta(days=3, hours=23, minutes=59, seconds=59, microseconds=999999)
    just_out = t0 + timedelta(days=4, hours=0, minutes=0, seconds=0, microseconds=0)

    e0 = _make_event(
        "Acme launches cloud quantum chip breakthrough", published=t0, url="https://a.example/1"
    )
    e_in = _make_event(
        "Acme launches cloud quantum chip breakthrough",
        published=just_in,
        url="https://b.example/2",
    )
    e_out = _make_event(
        "Acme launches cloud quantum chip breakthrough",
        published=just_out,
        url="https://c.example/3",
    )

    assert cluster_near_duplicates([e0, e_in]) == _reference_cluster_near_duplicates([e0, e_in])
    assert len(cluster_near_duplicates([e0, e_in])) == 1

    assert cluster_near_duplicates([e0, e_out]) == _reference_cluster_near_duplicates([e0, e_out])
    assert len(cluster_near_duplicates([e0, e_out])) == 2

    # Symmetry check for non-midnight timestamps under _within_window
    t_a = datetime(2026, 6, 2, 2, 0, tzinfo=timezone.utc)
    t_b = datetime(2026, 6, 3, 9, 0, tzinfo=timezone.utc)  # 31 hours apart
    assert cat_mod._within_window(t_a, t_b) is True
    assert cat_mod._within_window(t_b, t_a) is True


def test_cross_signal_transitive_chain_and_disagreement_preservation() -> None:
    """Single-linkage chain bridging Signal A -> Signal B -> Signal C collapses to one cluster."""
    base = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    distractors = [
        _make_event(
            f"Acme routine product note number {i}",
            category="product_launch",
            published=base + timedelta(days=i),
            url=f"https://other{i}.example.com/n/{i}",
        )
        for i in range(5)
    ]
    # e0 (day 0) ~ e1 (day 2) via Signal A (same URL domain + same UTC day via TZ offset!)
    e0 = _make_event(
        "Acme division restructures operations completely",
        category="market",
        impact_score=2,
        probability=0.5,
        published=datetime(
            2026, 6, 1, 23, 0, tzinfo=timezone(timedelta(hours=-2))
        ),  # 2026-06-02 01:00 UTC
        url="https://wire.example.com/story-a",
        reasoning="Deal estimated at $700 million",
    )
    e1 = _make_event(
        "Acme plans Xbox job cuts amid gaming overhaul",
        category="market",
        impact_score=4,
        probability=0.7,
        published=datetime(2026, 6, 2, 18, 0, tzinfo=timezone.utc),  # same UTC day + < 3d from e0
        url="https://wire.example.com/story-b",
        reasoning="Deal estimated at $700M",
    )
    # e1 (day 2) ~ e2 (day 4) via Signal B (layoffs bucket + shared Xbox entity, low Jaccard)
    e2 = _make_event(
        "Xbox layoffs hit studio staff across three divisions",
        category="market",
        impact_score=5,
        probability=0.9,
        published=datetime(2026, 6, 4, 12, 0, tzinfo=timezone.utc),
        url="https://press.example.com/story-c",
        reasoning="Workforce impact 2000 jobs",
    )
    # e2 (day 4) ~ e3 (day 7) via Signal C (high title Jaccard, > 3d from e1)
    e3 = _make_event(
        "Xbox layoffs hit studio staff across four divisions",
        category="market",
        impact_score=5,
        probability=0.9,
        published=datetime(2026, 6, 7, 12, 0, tzinfo=timezone.utc),
        url="https://blog.example.com/story-d",
        reasoning="Workforce impact 1500 jobs",
    )

    basket = [e0, e1, *distractors[:2], e2, distractors[2], e3, *distractors[3:]]
    got = cluster_near_duplicates(basket)
    ref = _reference_cluster_near_duplicates(basket)
    assert got == ref
    merged = [e for e in got if e.category == "market"]
    assert len(merged) == 1
    assert merged[0].source_count == 4
    assert merged[0].headline == e2.headline  # tie between e2 & e3 resolves to earliest (e2)
    assert "[Sources report differing figures:" in merged[0].reasoning
    assert "[Source disagreement: importance scored 2-5 across 4 reports]" in merged[0].reasoning


def test_identical_token_cross_window_chain_not_missed() -> None:
    """e0 (day 0) and e1 (day 2) share identical tokens; e2 (day 5) is within window of e1 only."""
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    events = [
        _make_event(
            "Alpha beta gamma delta epsilon zeta", published=t0, url="https://u0.example/1"
        ),
        _make_event(
            "Alpha beta gamma delta epsilon zeta",
            published=t0 + timedelta(days=2),
            url="https://u1.example/2",
        ),
        _make_event(
            "Alpha beta gamma delta epsilon eta",
            published=t0 + timedelta(days=5),
            url="https://u2.example/3",
        ),
    ]
    got = cluster_near_duplicates(events)
    ref = _reference_cluster_near_duplicates(events)
    assert got == ref
    assert len(got) == 1
    assert got[0].source_count == 3


def test_empty_single_all_undated_and_naive_datetime_mix() -> None:
    assert cluster_near_duplicates([]) == []
    lone = _make_event("Single headline", published=datetime(2026, 6, 1, 0, 0))
    lone_out = cluster_near_duplicates([lone])
    assert len(lone_out) == 1 and lone_out[0].source_count == 1

    # Undated events never merge, even with identical headlines, and keep input order
    undated = [
        _make_event("Identical headline", published=None),
        _make_event("Identical headline", published=None),
    ]
    assert cluster_near_duplicates(undated) == _reference_cluster_near_duplicates(undated)
    assert len(cluster_near_duplicates(undated)) == 2

    # Naive + timezone-aware timestamps normalize identically to UTC
    mixed = [
        _make_event(
            "Same utc day wire headline",
            published=datetime(2026, 6, 1, 22, 0),
            url="https://w.example/1",
        ),
        _make_event(
            "Same utc day wire headline",
            published=datetime(
                2026, 6, 2, 1, 0, tzinfo=timezone(timedelta(hours=2))
            ),  # 2026-06-01 23:00 UTC
            url="https://w.example/2",
        ),
    ]
    assert cluster_near_duplicates(mixed) == _reference_cluster_near_duplicates(mixed)
    assert len(cluster_near_duplicates(mixed)) == 1


@pytest.mark.parametrize("window_days", [0, 1, 3])
@pytest.mark.parametrize("jaccard_min", [0.0, 0.5, 0.6, 1.0])
def test_threshold_parameter_equivalence_with_oracle(
    monkeypatch: pytest.MonkeyPatch, window_days: int, jaccard_min: float
) -> None:
    """Verify exact equivalence when module-level thresholds are tuned."""
    monkeypatch.setattr(cat_mod, "_DEDUP_WINDOW_DAYS", window_days)
    monkeypatch.setattr(cat_mod, "_DEDUP_JACCARD_MIN", jaccard_min)

    rng = random.Random(window_days * 100 + int(jaccard_min * 100))
    base = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    vocab = [f"w{k}" for k in range(10)]
    events: list[CatalystEvent] = []
    for i in range(45):
        dt = None if rng.random() < 0.1 else base + timedelta(hours=rng.randint(0, 120))
        words = rng.sample(vocab, rng.randint(0, 6))
        if rng.random() < 0.2:
            words = []  # stopword-only / empty token set
        headline = " ".join(words) if words else "the and of to"
        cat = rng.choice(["market", "regulatory", "earnings"])
        url = f"https://d{rng.randint(0, 3)}.example.com/{i}" if rng.random() < 0.6 else None
        events.append(
            _make_event(
                headline,
                category=cat,
                impact_score=rng.randint(1, 5),
                probability=rng.choice([0.25, 0.7, 1.0]),
                published=dt,
                url=url,
            )
        )
    assert cluster_near_duplicates(events) == _reference_cluster_near_duplicates(events)


def test_randomized_differential_oracle_120_trials() -> None:
    """Fuzz 120 randomized baskets covering all signals, timezones, entities, URLs, and disagreements."""
    base = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    tz_offsets = [
        timezone.utc,
        timezone(timedelta(hours=-5)),
        timezone(timedelta(hours=8)),
        timezone(timedelta(hours=5, minutes=30)),
    ]
    bucket_phrases = [
        "lawsuit",
        "antitrust probe",
        "class action",
        "layoffs",
        "job cuts",
        "acquisition",
        "buyout",
        "resigns",
        "steps down",
        "",
    ]
    entity_pool = ["Acme", "Xbox", "Azure", "Dynamics", "Alpha", "Beta", "Gamma", "Delta"]
    common_words = [
        "stock",
        "shares",
        "revenue",
        "billion",
        "quarter",
        "guidance",
        "margin",
        "cloud",
        "the",
        "and",
        "for",
        "with",
        "report",
        "reports",
    ]
    weird_urls = [
        None,
        "",
        "https://[::1/bad",
        "//rel.example.com/x",
        "https://wire0.example.com/a",
        "https://wire1.example.com/b",
        "https://wire2.example.com/c",
        "http://LOCAL.EXAMPLE.COM:8080/p",
    ]

    for seed in range(120):
        rng = random.Random(seed)
        n = rng.randint(2, 65)
        events = []
        for i in range(n):
            # Build connected clusters, rewrites, and noise
            if events and rng.random() < 0.45:
                ref = rng.choice(events)
                dt = None
                if ref.published is not None:
                    delta_h = rng.choice([0, 1, 12, 35, 72, 95, 96, 97, 144])
                    dt = ref.published + timedelta(hours=delta_h)
                ref_words = ref.headline.split()
                if rng.random() < 0.5 and len(ref_words) >= 3:
                    # Slight mutation (high Jaccard)
                    w = list(ref_words)
                    if rng.random() < 0.5 and len(w) > 3:
                        w[rng.randrange(len(w))] = rng.choice(common_words)
                    else:
                        w.append(f"v{rng.randint(1, 3)}")
                    headline = " ".join(w)
                else:
                    # Cross-media rewrite or entity/bucket tweak
                    ent = rng.choice(entity_pool)
                    bp = rng.choice(bucket_phrases)
                    extras = rng.sample(common_words, 3)
                    headline = f"{ent} {bp} {' '.join(extras)} r{rng.randint(0, 2)}".strip()
                cat = ref.category
                url = rng.choice(weird_urls)
            else:
                if rng.random() < 0.08:
                    dt = None
                else:
                    tz = rng.choice(tz_offsets)
                    dt = (base + timedelta(hours=rng.randint(0, 200))).astimezone(tz)
                ent = rng.choice(entity_pool)
                bp = rng.choice(bucket_phrases)
                extras = rng.sample(common_words, 3) + [f"u{i}a", f"u{i}b"]
                rng.shuffle(extras)
                headline = f"{ent} {bp} {' '.join(extras)}".strip()
                cat = rng.choice(_CATEGORIES)
                url = rng.choice(weird_urls)

            # Add occasional numeric claims to test _disagreement_note parity
            reasoning = f"Note {i}"
            if rng.random() < 0.25:
                reasoning += f" valued at ${rng.choice(['500 million', '500M', '750 million', '1.2 billion'])}"
            events.append(
                _make_event(
                    headline,
                    category=cat,
                    sentiment=rng.choice(_SENTIMENTS),
                    impact_score=rng.randint(1, 5),
                    probability=rng.choice([0.25, 0.7, 1.0]),
                    published=dt,
                    url=url,
                    reasoning=reasoning,
                )
            )
        got = cluster_near_duplicates(events)
        ref = _reference_cluster_near_duplicates(events)
        assert got == ref, f"Mismatch on randomized trial seed={seed} (n={n})"


def test_large_scale_dedup_completes_rapidly() -> None:
    """At N=3,000 across 6 categories over 90 days, indexed pruning stays far below O(N^2)."""
    rng = random.Random(2026)
    base = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    domains = [f"news{i}.example.com" for i in range(20)]
    common = ["stock", "shares", "quarter", "revenue", "billion", "guidance", "margin", "growth"]
    events: list[CatalystEvent] = []
    for i in range(3_000):
        if events and rng.random() < 0.35:
            ref = events[rng.randrange(len(events))]
            assert ref.published is not None
            dt = ref.published + timedelta(hours=rng.randint(1, 60))
            headline = ref.headline + f" u{rng.randint(1, 3)}"
            cat = ref.category
        else:
            dt = base + timedelta(days=rng.randint(0, 90), hours=rng.randint(0, 23))
            ws = rng.sample(common, 3) + [f"s{i}a", f"s{i}b", f"s{i}c", f"s{i}d"]
            headline = " ".join(ws)
            cat = rng.choice(_CATEGORIES)
        events.append(
            _make_event(
                headline,
                category=cat,
                sentiment=rng.choice(_SENTIMENTS),
                impact_score=rng.randint(1, 5),
                probability=0.7,
                published=dt,
                url=f"https://{rng.choice(domains)}/art/{i}",
                reasoning=f"Reason {i}",
            )
        )

    out = cluster_near_duplicates(events)
    assert 1 <= len(out) < len(events)
    assert sum(e.source_count for e in out) == len(events)
    # Confirm default calibration constants remain untouched
    assert _DEDUP_JACCARD_MIN == 0.6
