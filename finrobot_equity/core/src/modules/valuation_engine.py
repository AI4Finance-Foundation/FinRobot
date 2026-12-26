#!/usr/bin/env python
# coding: utf-8
"""
增强估值引擎模块
支持多种估值方法的综合分析
"""

import os
import re
import pandas as pd
import numpy as np
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _finite_float(val) -> Optional[float]:
    """Convert a value to a finite float, returning None for missing/bool/NaN/inf."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        val = val.replace('%', '').replace(',', '').replace('$', '').strip()
        if not val or val.upper() in ('N/A', 'NA', 'N/M', 'NONE', 'NULL', '-'):
            return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if np.isfinite(num) else None


def _year_sort_key(label) -> Tuple[int, int, str]:
    text = str(label).strip()
    m_year = re.search(r'(?<!\d)(\d{4})(?!\d)', text)
    if m_year:
        year = int(m_year.group(1))
        m_q = re.search(r'\bQ([1-4])\b', text, re.IGNORECASE)
        quarter = int(m_q.group(1)) if m_q else 0
        return (year, quarter, text)
    stripped = text.rstrip('AEae').strip()
    num = _finite_float(stripped)
    if num is not None:
        return (int(round(num)), 0, text)
    return (-1, 0, text)


def _format_currency_compact(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1e9:
        return f"{sign}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}${av / 1e6:.2f}M"
    return f"{sign}${av:,.1f}"


def _format_count_compact(val: float) -> str:
    av = abs(val)
    if av >= 1e9:
        return f"{val / 1e9:.2f}B"
    if av >= 1e6:
        return f"{val / 1e6:.2f}M"
    return f"{val:,.0f}"


def format_valuation_assumptions(assumptions: Dict) -> str:
    """Format valuation assumptions dict for HTML display without truncating key inputs."""
    if not assumptions:
        return "-"
    parts = []
    for k, v in assumptions.items():
        if isinstance(v, bool) or not isinstance(v, (int, float, np.number)):
            parts.append(f"{k}: {v}")
            continue
        num = float(v)
        if not np.isfinite(num):
            continue
        kl = str(k).lower()
        if any(tok in kl for tok in ('rate', 'growth', 'wacc', 'margin')):
            parts.append(f"{k}: {num * 100:.1f}%")
        elif 'multiple' in kl:
            parts.append(f"{k}: {num:.1f}x")
        elif 'shares' in kl:
            parts.append(f"{k}: {_format_count_compact(num)}")
        elif any(tok in kl for tok in ('ebitda', 'net debt', 'fcf', 'cash flow')):
            parts.append(f"{k}: {_format_currency_compact(num)}")
        elif isinstance(v, (int, np.integer)):
            parts.append(f"{k}: {int(v)}")
        else:
            parts.append(f"{k}: {num:.1f}")
    return "; ".join(parts) if parts else "-"


def build_peer_data_from_ev_ebitda_frame(
    peer_ev_ebitda_df: Optional[pd.DataFrame],
    exclude_ticker: Optional[str] = None,
) -> Dict[str, Dict[str, float]]:
    """Build {ticker: {'ev_ebitda': float}} from a pivoted years x tickers DataFrame.

    Uses each ticker's latest non-null EV/EBITDA multiple (sorted ascending by year).
    Skips non-positive/non-finite multiples and ``exclude_ticker`` when supplied.
    """
    if not isinstance(peer_ev_ebitda_df, pd.DataFrame) or peer_ev_ebitda_df.empty:
        return {}

    df = peer_ev_ebitda_df.copy()
    year_col = None
    for col in df.columns:
        if str(col).strip().lower() in ('year', 'unnamed: 0'):
            year_col = col
            break

    if year_col is not None:
        order = sorted(range(len(df)), key=lambda i: _year_sort_key(df[year_col].iloc[i]))
        df = df.iloc[order].drop(columns=[year_col])
    else:
        order = sorted(range(len(df)), key=lambda i: _year_sort_key(df.index[i]))
        df = df.iloc[order]

    excluded = exclude_ticker.strip().upper() if exclude_ticker else None
    peer_dict: Dict[str, Dict[str, float]] = {}

    for col in df.columns:
        ticker = str(col).strip()
        if not ticker or ticker.lower() in ('year', 'unnamed: 0'):
            continue
        if excluded and ticker.upper() == excluded:
            continue
        series = pd.to_numeric(df[col], errors='coerce').dropna()
        if series.empty:
            continue
        latest = _finite_float(series.iloc[-1])
        if latest is not None and latest > 0:
            peer_dict[ticker] = {'ev_ebitda': latest}

    return peer_dict


def extract_net_debt_from_balance_sheet(
    balance_sheet_df: Optional[pd.DataFrame],
) -> Optional[float]:
    """Extract latest-period net debt from a balance sheet DataFrame.

    Uses ``netDebt`` directly when present and finite; otherwise computes
    ``totalDebt - cash`` (falling back to ``longTermDebt + shortTermDebt`` for
    debt and ``cashAndShortTermInvestments`` / ``cashAndCashEquivalents`` for cash).
    Returns None when net debt cannot be determined.
    """
    if not isinstance(balance_sheet_df, pd.DataFrame) or balance_sheet_df.empty:
        return None

    df = balance_sheet_df.copy()
    if 'date' in df.columns:
        dates = pd.to_datetime(df['date'], errors='coerce')
        df = df.assign(_sort_date=dates).sort_values(
            '_sort_date', ascending=False, na_position='last', kind='mergesort'
        ).drop(columns=['_sort_date'])
    else:
        for col in ('year', 'calendarYear', 'fiscalYear'):
            if col in df.columns:
                years = pd.to_numeric(df[col], errors='coerce')
                df = df.assign(_sort_year=years).sort_values(
                    '_sort_year', ascending=False, na_position='last', kind='mergesort'
                ).drop(columns=['_sort_year'])
                break

    latest = df.iloc[0]

    if 'netDebt' in latest.index:
        direct = _finite_float(latest['netDebt'])
        if direct is not None:
            return direct

    total_debt = _finite_float(latest['totalDebt']) if 'totalDebt' in latest.index else None
    if total_debt is None:
        lt = _finite_float(latest['longTermDebt']) if 'longTermDebt' in latest.index else None
        st = _finite_float(latest['shortTermDebt']) if 'shortTermDebt' in latest.index else None
        if lt is not None or st is not None:
            total_debt = (lt or 0.0) + (st or 0.0)

    cash = None
    for cash_col in ('cashAndShortTermInvestments', 'cashAndCashEquivalents'):
        if cash_col in latest.index:
            cash = _finite_float(latest[cash_col])
            if cash is not None:
                break

    if total_debt is not None and cash is not None:
        return total_debt - cash

    return None


def prepare_valuation_inputs(
    analysis_df: Optional[pd.DataFrame],
    share_price,
    auto_fetched_metrics: Optional[Dict] = None,
    peer_ev_ebitda_df: Optional[pd.DataFrame] = None,
    analysis_dir: Optional[str] = None,
    company_ticker: Optional[str] = None,
) -> Tuple[Dict, Dict]:
    """Build (financial_data, peer_data) for ValuationEngine from report artifacts."""
    metrics = auto_fetched_metrics or {}
    current_price = _finite_float(share_price) or 0.0
    shares_outstanding = _finite_float(metrics.get('shares_outstanding'))
    if shares_outstanding is not None and shares_outstanding <= 0:
        shares_outstanding = None

    financial_data: Dict = {
        'analysis': analysis_df,
        'current_price': current_price,
        'shares_outstanding': shares_outstanding,
    }
    if company_ticker:
        financial_data['ticker'] = company_ticker

    if analysis_dir is not None:
        key_metrics_path = os.path.join(analysis_dir, 'key_metrics_raw_data.csv')
        if os.path.exists(key_metrics_path):
            try:
                km_df = pd.read_csv(key_metrics_path)
                if not km_df.empty:
                    financial_data['key_metrics'] = km_df
            except Exception as e:
                logger.warning(f"Could not load key metrics from {key_metrics_path}: {e}")

        balance_sheet_path = os.path.join(analysis_dir, 'balance_sheet_raw_data.csv')
        if os.path.exists(balance_sheet_path):
            try:
                bs_df = pd.read_csv(balance_sheet_path)
                if not bs_df.empty:
                    financial_data['balance_sheet'] = bs_df
                    net_debt = extract_net_debt_from_balance_sheet(bs_df)
                    if net_debt is not None:
                        financial_data['net_debt'] = net_debt
            except Exception as e:
                logger.warning(f"Could not load balance sheet from {balance_sheet_path}: {e}")

    peer_data = build_peer_data_from_ev_ebitda_frame(
        peer_ev_ebitda_df,
        exclude_ticker=company_ticker,
    )
    return financial_data, peer_data


def _compute_dcf_ev(
    base_fcf: float,
    wacc: float,
    growth_1_5: float,
    growth_6_10: float,
    terminal_growth: float,
    projection_years: int,
) -> float:
    """Compute DCF enterprise value at a given WACC."""
    pv_fcf = 0.0
    current_fcf = base_fcf
    for year in range(1, projection_years + 1):
        growth = growth_1_5 if year <= 5 else growth_6_10
        current_fcf *= (1 + growth)
        pv_fcf += current_fcf / ((1 + wacc) ** year)
    terminal_value = current_fcf * (1 + terminal_growth) / (wacc - terminal_growth)
    pv_terminal = terminal_value / ((1 + wacc) ** projection_years)
    return pv_fcf + pv_terminal


@dataclass
class ValuationResult:
    """估值结果数据类"""
    method: str
    target_price: float
    low_estimate: float
    high_estimate: float
    assumptions: Dict = field(default_factory=dict)
    confidence: float = 0.5
    description: str = ""


class ValuationEngine:
    """增强估值引擎 - 支持多种估值方法"""
    
    def __init__(self, financial_data: Dict, peer_data: Dict = None):
        """
        初始化估值引擎
        
        Args:
            financial_data: 公司财务数据
            peer_data: 同行公司数据
        """
        self.financial_data = financial_data or {}
        self.peer_data = peer_data or {}
        self.valuation_results: List[ValuationResult] = []
        self._attempted_methods: set = set()
        self.current_price = _finite_float(self.financial_data.get('current_price')) or 0.0
        shares = _finite_float(self.financial_data.get('shares_outstanding'))
        self.shares_outstanding: Optional[float] = (
            shares if (shares is not None and shares > 0) else None
        )

    def _run_missing_methods(self) -> None:
        """Run any valuation methods not yet attempted."""
        if 'EV/EBITDA' not in self._attempted_methods:
            self.calculate_ev_ebitda_valuation()
        if 'Peer Comparison' not in self._attempted_methods:
            self.calculate_peer_comparison_valuation()
        if 'DCF' not in self._attempted_methods:
            self.calculate_dcf_valuation()

    def _resolve_ebitda(self) -> Tuple[Optional[float], Optional[str]]:
        """Resolve EBITDA from the latest actual year in analysis, falling back to scalar ebitda."""
        ebitda, ebitda_year = self._get_latest_actual_metric('EBITDA')
        if ebitda is None:
            ebitda = _finite_float(self.financial_data.get('ebitda'))
        return ebitda, ebitda_year

    def _skipped(self, method: str, reason: str) -> ValuationResult:
        logger.warning(f"Skipping {method} valuation: {reason}")
        return ValuationResult(
            method=method,
            target_price=0.0,
            low_estimate=0.0,
            high_estimate=0.0,
            assumptions={},
            confidence=0.0,
            description=f"Skipped: {reason}",
        )

    def _get_net_debt(self) -> Optional[float]:
        """Resolve net debt from explicit scalar or balance sheet DataFrame."""
        if 'net_debt' in self.financial_data:
            nd = _finite_float(self.financial_data.get('net_debt'))
            if nd is not None:
                return nd
        balance_sheet = self.financial_data.get('balance_sheet')
        if isinstance(balance_sheet, pd.DataFrame):
            return extract_net_debt_from_balance_sheet(balance_sheet)
        return None

    def _get_latest_actual_year(self) -> Optional[str]:
        """Return the latest actual ('*A') column in the analysis DataFrame."""
        df = self.financial_data.get('analysis')
        if not isinstance(df, pd.DataFrame) or df.empty:
            return None
        actual_years = [c for c in df.columns if isinstance(c, str) and c.endswith('A')]
        if not actual_years:
            return None
        return max(actual_years, key=_year_sort_key)

    def _get_latest_actual_metric(self, metric: str) -> Tuple[Optional[float], Optional[str]]:
        """Return (value, year_col) from the latest actual ('*A') column with a finite value."""
        df = self.financial_data.get('analysis')
        if not isinstance(df, pd.DataFrame) or df.empty:
            return None, None
        actual_years = sorted(
            (c for c in df.columns if isinstance(c, str) and c.endswith('A')),
            key=_year_sort_key,
            reverse=True,
        )
        for year in actual_years:
            val = self._get_metric(metric, year=year)
            if val is not None:
                return val, year
        return None, None

    def _get_metric(self, metric: str, year: str = None) -> Optional[float]:
        """获取财务指标"""
        try:
            df = self.financial_data.get('analysis')
            if isinstance(df, pd.DataFrame) and not df.empty and 'metrics' in df.columns:
                row = df[df['metrics'] == metric]
                if not row.empty:
                    if year is not None:
                        if year not in df.columns:
                            return None
                        val = row[year].iloc[0]
                    else:
                        latest_actual = self._get_latest_actual_year()
                        if latest_actual is not None:
                            val = row[latest_actual].iloc[0]
                        else:
                            years = [
                                c for c in df.columns
                                if isinstance(c, str) and (c.endswith('A') or c.endswith('E'))
                            ]
                            if years:
                                val = row[max(years, key=_year_sort_key)].iloc[0]
                            else:
                                return None
                    return _finite_float(val)
            return None
        except Exception:
            return None

    def calculate_ev_ebitda_valuation(self, target_multiple: float = None) -> ValuationResult:
        """
        计算EV/EBITDA估值
        
        Args:
            target_multiple: 目标倍数（默认使用历史平均）
        
        Returns:
            估值结果
        """
        logger.info("Calculating EV/EBITDA valuation...")
        self._attempted_methods.add('EV/EBITDA')

        if self.shares_outstanding is None:
            return self._skipped('EV/EBITDA', 'missing shares_outstanding')

        net_debt = self._get_net_debt()
        if net_debt is None:
            return self._skipped('EV/EBITDA', 'missing net_debt')

        # 获取最新实际年份 EBITDA
        ebitda, ebitda_year = self._resolve_ebitda()
        if ebitda is None or ebitda <= 0:
            return self._skipped('EV/EBITDA', 'missing or non-positive EBITDA')

        # 获取历史EV/EBITDA倍数
        key_metrics = self.financial_data.get('key_metrics')
        hist_multiples = pd.Series(dtype=float)
        if isinstance(key_metrics, pd.DataFrame) and not key_metrics.empty:
            for col in ('enterpriseValueOverEBITDA', 'evToEBITDA'):
                if col in key_metrics.columns:
                    series = pd.to_numeric(key_metrics[col], errors='coerce').dropna()
                    series = series[(series > 0) & np.isfinite(series)]
                    if not series.empty:
                        hist_multiples = series
                        break

        if not hist_multiples.empty:
            avg_multiple = float(hist_multiples.mean())
            std_multiple = float(hist_multiples.std()) if len(hist_multiples) > 1 else 0.0
            if not np.isfinite(std_multiple):
                std_multiple = 0.0
            has_historical_multiple = True
        else:
            avg_multiple = 12.0  # 默认倍数
            std_multiple = 3.0
            has_historical_multiple = False

        used_default_multiple = target_multiple is None and not has_historical_multiple
        if target_multiple is None:
            target_multiple = avg_multiple
        else:
            parsed_multiple = _finite_float(target_multiple)
            if parsed_multiple is None or parsed_multiple <= 0:
                return self._skipped('EV/EBITDA', 'invalid target_multiple')
            target_multiple = parsed_multiple

        # 计算企业价值和股权价值
        ev = ebitda * target_multiple
        equity_value = ev - net_debt

        low_multiple = max(target_multiple - std_multiple, 0.0)
        target_price = equity_value / self.shares_outstanding
        low_price = (ebitda * low_multiple - net_debt) / self.shares_outstanding
        high_price = (ebitda * (target_multiple + std_multiple) - net_debt) / self.shares_outstanding

        assumptions: Dict = {'EBITDA': ebitda}
        if ebitda_year:
            assumptions['EBITDA Year'] = ebitda_year
        assumptions['Target Multiple'] = target_multiple
        if has_historical_multiple:
            assumptions['Historical Avg Multiple'] = avg_multiple
        elif used_default_multiple:
            assumptions['Default Multiple'] = avg_multiple
        assumptions['Net Debt'] = net_debt
        assumptions['Shares Outstanding'] = self.shares_outstanding

        multiple_note = " (default)" if used_default_multiple else ""
        result = ValuationResult(
            method='EV/EBITDA',
            target_price=max(target_price, 0.0),
            low_estimate=max(low_price, 0.0),
            high_estimate=max(high_price, 0.0),
            assumptions=assumptions,
            confidence=0.7,
            description=f"Based on {target_multiple:.1f}x EV/EBITDA multiple{multiple_note}"
        )

        self.valuation_results.append(result)
        logger.info(f"✅ EV/EBITDA valuation: ${target_price:.2f}")
        return result

    def calculate_peer_comparison_valuation(self) -> ValuationResult:
        """
        计算同行比较估值
        
        Returns:
            估值结果
        """
        logger.info("Calculating peer comparison valuation...")
        self._attempted_methods.add('Peer Comparison')

        if not self.peer_data:
            return self._skipped('Peer Comparison', 'no peer data available')

        if self.shares_outstanding is None:
            return self._skipped('Peer Comparison', 'missing shares_outstanding')

        net_debt = self._get_net_debt()
        if net_debt is None:
            return self._skipped('Peer Comparison', 'missing net_debt')

        # 收集同行估值倍数（同时支持 {ticker: {'ev_ebitda': float}} 和 {'ev_ebitda': DataFrame}）
        peer_multiples = []
        subject_ticker = self.financial_data.get('ticker')
        excluded = subject_ticker.strip().upper() if isinstance(subject_ticker, str) and subject_ticker.strip() else None

        for key, data in self.peer_data.items():
            if isinstance(data, pd.DataFrame):
                if key == 'ev_ebitda':
                    extracted = build_peer_data_from_ev_ebitda_frame(
                        data, exclude_ticker=subject_ticker
                    )
                    for peer_vals in extracted.values():
                        peer_multiples.append(peer_vals['ev_ebitda'])
            elif isinstance(data, dict) and 'ev_ebitda' in data:
                if excluded and str(key).strip().upper() == excluded:
                    continue
                val = _finite_float(data['ev_ebitda'])
                if val is not None and val > 0:
                    peer_multiples.append(val)

        if not peer_multiples:
            return self._skipped('Peer Comparison', 'no valid peer EV/EBITDA multiples')

        # 获取公司最新实际年份 EBITDA
        ebitda, ebitda_year = self._resolve_ebitda()
        if ebitda is None or ebitda <= 0:
            return self._skipped('Peer Comparison', 'missing or non-positive EBITDA')

        # 计算同行平均和范围
        avg_multiple = float(np.mean(peer_multiples))
        min_multiple = float(np.min(peer_multiples))
        max_multiple = float(np.max(peer_multiples))

        target_price = (ebitda * avg_multiple - net_debt) / self.shares_outstanding
        low_price = (ebitda * min_multiple - net_debt) / self.shares_outstanding
        high_price = (ebitda * max_multiple - net_debt) / self.shares_outstanding

        assumptions: Dict = {'EBITDA': ebitda}
        if ebitda_year:
            assumptions['EBITDA Year'] = ebitda_year
        assumptions['Peer Avg Multiple'] = avg_multiple
        assumptions['Peer Range'] = f"{min_multiple:.1f}x - {max_multiple:.1f}x"
        assumptions['Number of Peers'] = len(peer_multiples)
        assumptions['Net Debt'] = net_debt
        assumptions['Shares Outstanding'] = self.shares_outstanding

        result = ValuationResult(
            method='Peer Comparison',
            target_price=max(target_price, 0.0),
            low_estimate=max(low_price, 0.0),
            high_estimate=max(high_price, 0.0),
            assumptions=assumptions,
            confidence=0.6,
            description=f"Based on {len(peer_multiples)} peer companies"
        )

        self.valuation_results.append(result)
        logger.info(f"✅ Peer comparison valuation: ${target_price:.2f}")
        return result

    def calculate_dcf_valuation(self, assumptions: Dict = None) -> ValuationResult:
        """
        计算DCF估值（简化版）
        
        Args:
            assumptions: DCF假设参数
        
        Returns:
            估值结果
        """
        logger.info("Calculating DCF valuation...")
        self._attempted_methods.add('DCF')

        if self.shares_outstanding is None:
            return self._skipped('DCF', 'missing shares_outstanding')

        net_debt = self._get_net_debt()
        if net_debt is None:
            return self._skipped('DCF', 'missing net_debt')

        # 默认假设
        default_assumptions = {
            'growth_rate_1_5': 0.10,  # 1-5年增长率
            'growth_rate_6_10': 0.05,  # 6-10年增长率
            'terminal_growth': 0.025,  # 永续增长率
            'wacc': 0.10,  # 加权平均资本成本
            'projection_years': 10
        }

        if assumptions:
            default_assumptions.update(assumptions)

        # 获取基础FCF
        fcf = _finite_float(self.financial_data.get('free_cash_flow'))
        fcf_is_ebitda_proxy = False
        ebitda_year = None
        if fcf is None:
            ebitda, ebitda_year = self._resolve_ebitda()
            if ebitda is not None and ebitda > 0:
                fcf = ebitda * 0.6  # 简化假设：FCF = EBITDA * 60%
                fcf_is_ebitda_proxy = True

        if fcf is None or fcf <= 0:
            return self._skipped('DCF', 'missing or non-positive free cash flow')

        wacc = _finite_float(default_assumptions.get('wacc'))
        terminal_growth = _finite_float(default_assumptions.get('terminal_growth'))
        g1 = _finite_float(default_assumptions.get('growth_rate_1_5'))
        g2 = _finite_float(default_assumptions.get('growth_rate_6_10'))
        proj_years_raw = _finite_float(default_assumptions.get('projection_years'))
        projection_years = int(proj_years_raw) if proj_years_raw is not None else 0

        if (
            wacc is None
            or terminal_growth is None
            or g1 is None
            or g2 is None
            or projection_years <= 0
            or wacc <= -1.0
            or wacc <= terminal_growth
        ):
            return self._skipped('DCF', 'invalid WACC or terminal growth assumption')

        # 企业价值及 WACC ±1% 完整重算敏感性范围
        enterprise_value = _compute_dcf_ev(fcf, wacc, g1, g2, terminal_growth, projection_years)
        low_ev = _compute_dcf_ev(fcf, wacc + 0.01, g1, g2, terminal_growth, projection_years)
        high_wacc = wacc - 0.01
        wacc_clamped = False
        if high_wacc <= terminal_growth:
            high_wacc = (wacc + terminal_growth) / 2.0
            wacc_clamped = True
        high_ev = _compute_dcf_ev(fcf, high_wacc, g1, g2, terminal_growth, projection_years)

        # 股权价值及每股价值（净债务固定为真实资产负债表净债务）
        target_price = (enterprise_value - net_debt) / self.shares_outstanding
        low_price = (low_ev - net_debt) / self.shares_outstanding
        high_price = (high_ev - net_debt) / self.shares_outstanding

        dcf_assumptions = dict(default_assumptions)
        dcf_assumptions['growth_rate_1_5'] = g1
        dcf_assumptions['growth_rate_6_10'] = g2
        dcf_assumptions['terminal_growth'] = terminal_growth
        dcf_assumptions['wacc'] = wacc
        dcf_assumptions['projection_years'] = projection_years
        if wacc_clamped:
            dcf_assumptions['High-Case WACC'] = high_wacc
        dcf_assumptions['Base FCF'] = fcf
        if fcf_is_ebitda_proxy:
            dcf_assumptions['FCF Source'] = (
                f"60% of EBITDA ({ebitda_year})" if ebitda_year else "60% of EBITDA (proxy)"
            )
        dcf_assumptions['Net Debt'] = net_debt
        dcf_assumptions['Shares Outstanding'] = self.shares_outstanding

        result = ValuationResult(
            method='DCF',
            target_price=max(target_price, 0.0),
            low_estimate=max(low_price, 0.0),
            high_estimate=max(high_price, 0.0),
            assumptions=dcf_assumptions,
            confidence=0.5,
            description=f"Based on {wacc*100:.1f}% WACC"
        )

        self.valuation_results.append(result)
        logger.info(f"✅ DCF valuation: ${target_price:.2f}")
        return result

    def generate_football_field_data(self) -> Dict[str, Dict]:
        """
        生成足球场图数据
        
        Returns:
            估值方法和区间字典
        """
        if not self.valuation_results:
            self._run_missing_methods()
        
        football_data = {}
        for result in self.valuation_results:
            if result.target_price > 0:
                football_data[result.method] = {
                    'low': result.low_estimate,
                    'mid': result.target_price,
                    'high': result.high_estimate
                }
        
        # 添加当前价格
        if self.current_price > 0:
            football_data['current_price'] = self.current_price
        
        return football_data
    
    def synthesize_valuation(self) -> Dict:
        """
        综合多种估值方法得出结论
        
        Returns:
            综合估值结果
        """
        logger.info("Synthesizing valuation results...")
        
        if not self.valuation_results:
            self._run_missing_methods()
        
        # 加权平均（按置信度加权）
        total_weight = sum(r.confidence for r in self.valuation_results if r.target_price > 0)
        
        if total_weight == 0:
            return {'target_price': 0, 'range': (0, 0), 'methods_used': 0}
        
        weighted_price = sum(r.target_price * r.confidence 
                           for r in self.valuation_results if r.target_price > 0) / total_weight
        
        all_lows = [r.low_estimate for r in self.valuation_results if r.low_estimate > 0]
        all_highs = [r.high_estimate for r in self.valuation_results if r.high_estimate > 0]
        
        synthesis = {
            'target_price': weighted_price,
            'range': (min(all_lows) if all_lows else 0, max(all_highs) if all_highs else 0),
            'methods_used': len([r for r in self.valuation_results if r.target_price > 0]),
            'current_price': self.current_price,
            'upside': ((weighted_price / self.current_price) - 1) * 100 if self.current_price > 0 else 0,
            'individual_results': [
                {
                    'method': r.method,
                    'target': r.target_price,
                    'range': (r.low_estimate, r.high_estimate),
                    'confidence': r.confidence
                }
                for r in self.valuation_results if r.target_price > 0
            ]
        }
        
        logger.info(f"✅ Synthesized target price: ${weighted_price:.2f} "
                   f"(Range: ${synthesis['range'][0]:.2f} - ${synthesis['range'][1]:.2f})")
        
        return synthesis
    
    def explain_valuation_differences(self) -> str:
        """
        解释不同估值方法的差异
        
        Returns:
            差异解释文本
        """
        if len(self.valuation_results) < 2:
            return "Insufficient valuation methods for comparison."
        
        prices = [(r.method, r.target_price) for r in self.valuation_results if r.target_price > 0]
        if len(prices) < 2:
            return "Insufficient valid valuations for comparison."
        
        prices.sort(key=lambda x: x[1])
        lowest = prices[0]
        highest = prices[-1]
        
        diff_pct = ((highest[1] - lowest[1]) / lowest[1]) * 100 if lowest[1] > 0 else 0
        
        explanation_parts = [
            f"## Valuation Method Comparison\n",
            f"The valuation analysis reveals a range of ${lowest[1]:.2f} to ${highest[1]:.2f}, "
            f"representing a {diff_pct:.1f}% spread between methods.\n",
            f"\n### Key Differences:\n",
            f"- **{lowest[0]}** provides the most conservative estimate at ${lowest[1]:.2f}",
            f"- **{highest[0]}** suggests the highest value at ${highest[1]:.2f}",
        ]
        
        # 添加方法特定说明
        for result in self.valuation_results:
            if result.target_price > 0:
                explanation_parts.append(f"\n**{result.method}**: {result.description}")
        
        # 综合建议
        synthesis = self.synthesize_valuation()
        explanation_parts.append(f"\n### Synthesis:")
        explanation_parts.append(f"Weighted average target price: ${synthesis['target_price']:.2f}")
        if synthesis['upside'] != 0:
            direction = "upside" if synthesis['upside'] > 0 else "downside"
            explanation_parts.append(f"Implied {direction}: {abs(synthesis['upside']):.1f}%")
        
        return "\n".join(explanation_parts)


def create_valuation_engine(financial_data: Dict, peer_data: Dict = None) -> ValuationEngine:
    """创建估值引擎实例"""
    return ValuationEngine(financial_data, peer_data)


if __name__ == "__main__":
    print("Valuation Engine Module")
    print("Supported Methods:")
    print("- EV/EBITDA Multiple")
    print("- Peer Comparison")
    print("- DCF (Simplified)")
    print("Features:")
    print("- Football field chart data")
    print("- Valuation synthesis")
    print("- Difference explanation")
