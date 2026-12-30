"""Compare the lines drawn on the annual report, without contacting Yahoo."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import matplotlib.dates as mdates
import pandas as pd
import pytest


@pytest.fixture
def chart(monkeypatch):
    # Avoid importing all the optional providers in finrobot.data_source.
    history = {}
    provider = SimpleNamespace(
        get_stock_data=lambda symbol, start, end: history[symbol],
        get_stock_info=lambda symbol: {"shortName": symbol},
    )
    monkeypatch.setitem(
        sys.modules,
        "finrobot.data_source.yfinance_utils",
        SimpleNamespace(YFinanceUtils=provider),
    )
    path = (
        Path(__file__).resolve().parents[1] / "finrobot" / "functional" / "charting.py"
    )
    spec = importlib.util.spec_from_file_location("finrobot.functional.charting", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with module.plt.rc_context():
        yield module, history


def test_share_performance_uses_common_exchange_dates(chart, monkeypatch, tmp_path):
    module, history = chart
    history["IPO"] = pd.DataFrame(
        {"Close": [50, 60, 55]},
        index=pd.DatetimeIndex(
            ["2025-06-02", "2025-06-03", "2025-06-04"], tz="Asia/Tokyo"
        ),
    )
    history["^GSPC"] = pd.DataFrame(
        {"Close": [80, 100, float("nan"), 105, 110]},
        index=pd.bdate_range("2025-05-30", periods=5, tz="America/New_York"),
    )
    axes = []
    savefig = module.plt.savefig

    def capture(path):
        axes.append(module.plt.gca())
        savefig(path)

    monkeypatch.setattr(module.plt, "savefig", capture)
    module.ReportChartUtils.get_share_performance("IPO", "2025-06-06", str(tmp_path))

    assert (tmp_path / "stock_performance.png").stat().st_size > 0
    stock, benchmark = axes[0].lines
    for line in (stock, benchmark):
        assert pd.DatetimeIndex(line.get_xdata()).strftime("%Y-%m-%d").tolist() == [
            "2025-06-02",
            "2025-06-04",
        ]
    assert stock.get_ydata() == pytest.approx([0, 10])
    assert benchmark.get_ydata() == pytest.approx([0, 5])
    # A newly listed stock should not extend the x-axis months past the filing.
    assert axes[0].get_xlim()[1] < mdates.date2num(pd.Timestamp("2025-06-06"))


@pytest.mark.parametrize(
    "dates", [[], ["2025-05-30"], ["2025-06-02"], ["2025-06-02"] * 2]
)
def test_share_performance_requires_two_common_closes(chart, dates, tmp_path):
    module, history = chart
    history["IPO"] = (
        pd.DataFrame({"Close": 50.0}, index=pd.DatetimeIndex(dates))
        if dates
        else pd.DataFrame()
    )
    history["^GSPC"] = pd.DataFrame(
        {"Close": [100, 105]}, index=pd.date_range("2025-06-02", periods=2)
    )
    with pytest.raises(ValueError, match="two common"):
        module.ReportChartUtils.get_share_performance(
            "IPO", "2025-06-06", str(tmp_path)
        )
    assert not (tmp_path / "stock_performance.png").exists()
