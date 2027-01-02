"""Exactness, boundary, and scaling tests for optimized report_drift lookup."""

from __future__ import annotations

import math
import random
import time
from enum import IntEnum

import pytest

from finrobot.engine.compute.operators.report_drift import (
    _ABS_EPSILON,
    _AMOUNT_RE,
    _SUFFIX_SCALE,
    ReportDrift,
    ReportDriftFinding,
    collect_numeric_leaves,
    detect_report_drift,
)


def _brute_nearest_gap(
    candidates: tuple[float, ...],
    leaves: list[float],
) -> float | None:
    """Reference O(|M| * |L|) brute-force implementation of nearest_gap."""
    if not leaves:
        return None
    return min(
        abs(value - leaf) / max(abs(leaf), _ABS_EPSILON) for value in candidates for leaf in leaves
    )


def _brute_detect_report_drift(
    report_text: str,
    canonical_leaves: list[float],
    *,
    tolerance: float = 0.01,
    approximation_band: float = 0.10,
    max_findings: int = 10,
) -> ReportDrift:
    """Reference brute-force detect_report_drift for differential fuzzing."""
    leaves = [leaf for leaf in canonical_leaves if math.isfinite(leaf)]
    total = 0
    findings: list[ReportDriftFinding] = []
    unmatched_count = 0
    approximate_count = 0
    orphan_occurrences = 0
    orphan_tokens: dict[str, None] = {}
    for match in _AMOUNT_RE.finditer(report_text):
        try:
            value = float(match.group("num").replace(",", ""))
        except ValueError:
            continue
        suffix = match.group("suffix")
        if suffix:
            value *= _SUFFIX_SCALE[suffix.lower()]
        if match.group("neg_pre") or match.group("neg_post"):
            candidates: tuple[float, ...] = (-value,)
        elif match.group("paren") and match.group("close"):
            candidates = (value, -value)
        else:
            candidates = (value,)
        total += 1
        gap = _brute_nearest_gap(candidates, leaves)
        if gap is not None and gap <= tolerance:
            continue
        unmatched_count += 1
        token = match.group(0).rstrip()
        if gap is not None and gap <= approximation_band:
            approximate_count += 1
        else:
            orphan_occurrences += 1
            orphan_tokens[token] = None
        if len(findings) < max_findings:
            findings.append(
                ReportDriftFinding(
                    token=token,
                    value=candidates[0],
                    nearest_gap=gap,
                )
            )
    return ReportDrift(
        total_dollar_amounts=total,
        unmatched=findings,
        unmatched_count=unmatched_count,
        approximate_count=approximate_count,
        orphan_count=orphan_occurrences,
        orphan_tokens=list(orphan_tokens),
    )


class TestPiecewiseBoundaryExactness:
    """Cover the counterexample regions where plain adjacent bisect fails."""

    def test_negative_exterior_beats_interior_band_for_positive_value(self) -> None:
        # v=0.05: leaf 0.0 has gap 0.05/0.005=10.0, whereas leaf -0.006 has
        # gap 0.056/0.006=9.333... (smaller despite being further in L1 distance).
        leaves = [-0.006, 0.0]
        drift = detect_report_drift("metric $0.05", leaves, tolerance=0.0)
        expected = _brute_nearest_gap((0.05,), leaves)
        assert expected is not None
        assert drift.unmatched_count == 1
        assert drift.unmatched[0].nearest_gap == expected

    def test_negative_exterior_beats_negative_interior_without_positive_leaves(self) -> None:
        # v=0.05: leaf -0.001 has gap 10.2, leaf -0.006 has gap 9.333...
        leaves = [-0.006, -0.001]
        drift = detect_report_drift("metric $0.05", leaves, tolerance=0.0)
        expected = _brute_nearest_gap((0.05,), leaves)
        assert expected is not None
        assert drift.unmatched[0].nearest_gap == expected

    def test_positive_exterior_beats_interior_for_negative_value(self) -> None:
        # Symmetric case: v=-0.05 with leaves [0.001, 0.006]
        leaves = [0.001, 0.006]
        drift = detect_report_drift("metric -$0.05", leaves, tolerance=0.0)
        expected = _brute_nearest_gap((-0.05,), leaves)
        assert expected is not None
        assert drift.unmatched[0].nearest_gap == expected

    def test_negative_value_nearest_at_far_positive_leaf(self) -> None:
        # v=-0.002 with leaves [0.005, 100.0]: leaf 0.005 has gap 1.4,
        # leaf 100.0 has gap 1.00002.
        leaves = [0.005, 100.0]
        drift = detect_report_drift("metric -$0.002", leaves, tolerance=0.0)
        expected = _brute_nearest_gap((-0.002,), leaves)
        assert expected is not None
        assert drift.unmatched[0].nearest_gap == expected

    def test_zero_and_epsilon_boundary_points(self) -> None:
        leaves = [-100.0, -_ABS_EPSILON, -0.001, 0.0, 0.001, _ABS_EPSILON, 100.0]
        probe_values = [
            -100.0,
            -0.05,
            -_ABS_EPSILON,
            -0.002,
            0.0,
            0.002,
            _ABS_EPSILON,
            0.05,
            100.0,
        ]
        report = " ".join(f"${v:.6f}" if v >= 0 else f"-${abs(v):.6f}" for v in probe_values)
        fast = detect_report_drift(report, leaves, tolerance=0.0, max_findings=len(probe_values))
        brute = _brute_detect_report_drift(
            report, leaves, tolerance=0.0, max_findings=len(probe_values)
        )
        assert fast == brute


class TestEdgeCasesAndEquivalence:
    def test_duplicate_unsorted_and_non_finite_leaves(self) -> None:
        raw_leaves = [
            float("nan"),
            float("inf"),
            float("-inf"),
            100.0,
            100.0,
            -50.0,
            0.0,
            100,
        ]
        report = "Values $100.00, -$50.00, $0.00, $102.00, ($102.00), and $999.00."
        fast = detect_report_drift(report, (x for x in raw_leaves))
        brute = _brute_detect_report_drift(report, [x for x in raw_leaves if math.isfinite(x)])
        assert fast == brute

    def test_all_non_finite_leaves_behaves_as_empty(self) -> None:
        drift = detect_report_drift("price $12.50", [float("nan"), float("inf"), float("-inf")])
        assert drift.total_dollar_amounts == 1
        assert drift.unmatched_count == 1
        assert drift.orphan_count == 1
        assert drift.unmatched[0].nearest_gap is None

    def test_dual_sign_accounting_parens_matches_nearest_sign(self) -> None:
        # Leaf -100.0 is closer to -97.0 (3%) than +100.0 is to +97.0; test
        # asymmetric distances like +95.0 (5%) vs -102.0 (2%).
        leaves = [95.0, -102.0]
        drift = detect_report_drift("loss ($100.0)", leaves, tolerance=0.01)
        assert drift.unmatched_count == 1
        assert drift.approximate_count == 1
        assert drift.unmatched[0].value == 100.0
        expected = min(
            _brute_nearest_gap((100.0,), leaves) or 0.0,
            _brute_nearest_gap((-100.0,), leaves) or 0.0,
        )
        assert drift.unmatched[0].nearest_gap == expected

        # Exact match on negative sign only still short-circuits as matched.
        drift_exact = detect_report_drift("loss ($102.0)", leaves, tolerance=0.0)
        assert drift_exact.unmatched_count == 0

    def test_negative_and_nan_tolerance_do_not_accept_exact_match(self) -> None:
        leaves = [100.0]
        neg_tol = detect_report_drift("val $100.0", leaves, tolerance=-0.01)
        assert neg_tol.unmatched_count == 1
        assert neg_tol.unmatched[0].nearest_gap == 0.0

        nan_tol = detect_report_drift("val $100.0", leaves, tolerance=float("nan"))
        assert nan_tol.unmatched_count == 1
        assert nan_tol.unmatched[0].nearest_gap == 0.0

    def test_overflow_dollar_literal_matches_brute_force(self) -> None:
        huge = "$" + ("9" * 400)
        leaves = [-1e12, 0.0, 1e12]
        fast = detect_report_drift(f"huge {huge}", leaves)
        brute = _brute_detect_report_drift(f"huge {huge}", leaves)
        assert fast == brute

    def test_collect_numeric_leaves_preserves_subclass_handling(self) -> None:
        class MetricCode(IntEnum):
            REV = 42

        class CustomDict(dict):  # type: ignore[type-arg]
            pass

        payload = {
            "code": MetricCode.REV,
            "nested": CustomDict(a=1.5, b=True, c=float("nan")),
            "flag": False,
            "text": "100",
        }
        leaves = collect_numeric_leaves(payload)
        assert leaves == {42.0, 1.5}

    @pytest.mark.parametrize("seed", [1, 7, 42, 1337])
    def test_randomized_differential_fuzz_matches_brute_force(self, seed: int) -> None:
        rng = random.Random(seed)
        special = [
            -1e9,
            -100.0,
            -0.05,
            -0.006,
            -_ABS_EPSILON,
            -0.004,
            -0.001,
            0.0,
            0.001,
            0.004,
            _ABS_EPSILON,
            0.006,
            0.05,
            100.0,
            1e9,
        ]
        tokens: list[str] = []
        for idx in range(250):
            mode = rng.randrange(5)
            if mode == 0:
                v = rng.choice(special)
            elif mode == 1:
                v = rng.uniform(-0.02, 0.02)
            elif mode == 2:
                v = rng.uniform(-500.0, 500.0)
            elif mode == 3:
                v = -rng.uniform(0.0001, 1e6)
            else:
                v = rng.uniform(0.0001, 1e6)
            shape = rng.randrange(4)
            if shape == 0:
                tokens.append(f"t{idx} ${v:,.4f}")
            elif shape == 1:
                tokens.append(f"t{idx} -${abs(v):,.4f}")
            elif shape == 2:
                tokens.append(f"t{idx} (${abs(v):,.4f})")
            else:
                tokens.append(f"t{idx} USD {v:,.4f}B")
        report = " | ".join(tokens)

        for _ in range(10):
            n_leaves = rng.randint(0, 40)
            raw: list[float] = []
            for _ in range(n_leaves):
                pick = rng.randrange(4)
                if pick == 0:
                    raw.append(rng.choice(special))
                elif pick == 1:
                    raw.append(rng.uniform(-0.02, 0.02))
                elif pick == 2:
                    raw.append(rng.uniform(-1e9, 1e9))
                else:
                    raw.append(rng.choice([float("nan"), float("inf"), float("-inf")]))

            fast = detect_report_drift(report, raw, max_findings=50)
            brute = _brute_detect_report_drift(report, raw, max_findings=50)

            assert fast.total_dollar_amounts == brute.total_dollar_amounts
            assert fast.unmatched_count == brute.unmatched_count
            assert fast.approximate_count == brute.approximate_count
            assert fast.orphan_count == brute.orphan_count
            assert fast.orphan_tokens == brute.orphan_tokens
            assert len(fast.unmatched) == len(brute.unmatched)
            for f_item, b_item in zip(fast.unmatched, brute.unmatched, strict=True):
                assert f_item.token == b_item.token
                assert f_item.value == b_item.value
                assert f_item.nearest_gap is not None and b_item.nearest_gap is not None
                assert abs(f_item.nearest_gap - b_item.nearest_gap) <= 1e-15


def test_large_artifact_scaling_under_one_second() -> None:
    """20k numeric leaves x 2k tokens must finish well under 1s (vs ~10s brute force)."""
    rng = random.Random(2027)
    leaves = {
        round(rng.uniform(-1e10, 1e10), 2)
        if rng.random() < 0.2
        else round(10 ** rng.uniform(1, 10), 2)
        for _ in range(20_000)
    }
    leaf_list = list(leaves)
    report = " | ".join(
        f"row_{i} ${(rng.choice(leaf_list) * (1.0 if i % 3 else 1.04)):,.2f}" for i in range(2_000)
    )

    t0 = time.perf_counter()
    drift = detect_report_drift(report, leaves)
    elapsed = time.perf_counter() - t0

    assert drift.total_dollar_amounts == 2_000
    assert elapsed < 1.0, f"detect_report_drift regressed to {elapsed:.3f}s on 20k x 2k workload"
