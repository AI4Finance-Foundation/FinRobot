"""Each peer's EBITDA projection goes in the year after that peer's own last reported year."""

import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from modules.market_data_api import project_ebitda_for_peers


def _peers():
    # Shape returned by combine_peer_financial_data: one row per year, one column per ticker.
    # BBB has reported one more fiscal year than AAA.
    return pd.DataFrame(
        {
            "AAA": [100.0, 110.0, 121.0, np.nan],
            "BBB": [200.0, 220.0, 200.0, 240.0],
        },
        index=[2022, 2023, 2024, 2025],
    )


def test_projection_follows_each_peers_last_reported_year():
    projected = project_ebitda_for_peers(_peers(), num_projection_years=1)

    # AAA: growth 10% and 10%, mean 10% -> 2025 = 121 * 1.10 = 133.1
    assert projected.loc[2025, "AAA"] == pytest.approx(133.1)
    # BBB: growth +10%, -9.0909%, +20%, mean 6.9697% -> 2026 = 240 * 1.069697 = 256.727
    assert projected.loc[2026, "BBB"] == pytest.approx(256.7273, abs=1e-4)
    # AAA must not jump over 2025 into 2026
    assert pd.isna(projected.loc[2026, "AAA"])


def test_reported_values_are_not_overwritten():
    projected = project_ebitda_for_peers(_peers(), num_projection_years=2)

    assert projected.loc[2025, "BBB"] == 240.0
    assert list(projected.index) == [2022, 2023, 2024, 2025, 2026, 2027]
    # AAA: 2025 = 133.1, 2026 = 146.41
    assert projected.loc[2026, "AAA"] == pytest.approx(146.41)
    assert pd.isna(projected.loc[2027, "AAA"])
