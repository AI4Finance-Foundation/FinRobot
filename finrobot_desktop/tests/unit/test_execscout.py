"""Offline tests for the optional ExecScout pay vote in the governance report."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from finrobot.artifact.builders import build_equity_research_artifact
from finrobot.config import FinRobotSettings
from finrobot.engine.compute.operators.ownership import compute_ownership_governance
from finrobot.engine.data.cache import DataCache
from finrobot.engine.data.factory import build_provider_chain
from finrobot.engine.data.interface import ProviderError
from finrobot.engine.data.layer import DataLayer
from finrobot.engine.data.providers.execscout_provider import ExecScoutProvider
from finrobot.engine.data.types import DataType
from finrobot.engine.models.sec import OwnershipGovernanceAnalysis
from finrobot.engine.pipelines.base import PipelineResult
from finrobot.engine.pipelines.equity_research import _execute_ownership_governance_analysis

# Welltower proposal 3, as reported in Item 5.07 of this 8-K.
_FILING = "https://www.sec.gov/Archives/edgar/data/766704/000119312526237176/d113025d8k.htm"
_VOTE = {
    "ticker": "WELL",
    "meeting": "2026-05-21",
    "for": 120364416,
    "against": 515585650,
    "abstain": 1208877,
    "support": 18.9267,
    "filing": _FILING,
}
_SNAPSHOT = {
    "schemaVersion": 1,
    "dataset": "sp500-say-on-pay",
    "checked": "2026-05-25",
    "lowestDirectors": [{"ticker": "WELL", "director": "not a pay proposal"}],
    "records": [_VOTE],
}


def _analysis(snapshot, ticker="WELL"):
    return compute_ownership_governance(
        insider_data=None,
        institutional_data=None,
        proxy_data=None,
        vote_data=snapshot,
        ticker=ticker,
    )


def test_provider_requires_opt_in():
    for enabled in (False, True):
        settings = FinRobotSettings(execscout_enabled=enabled)
        assert ("execscout" in [p.name for p in build_provider_chain(settings)]) is enabled
    assert not FinRobotSettings().execscout_enabled


async def test_vote_persists_without_exposing_ticker_or_other_issuers(tmp_path, monkeypatch):
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(200, json=_SNAPSHOT)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw)
    )
    layer = DataLayer([ExecScoutProvider()], DataCache(str(tmp_path / "votes.db")))
    deps = SimpleNamespace(data_layer=layer, settings=FinRobotSettings())
    try:
        off = await _execute_ownership_governance_analysis(None, deps, "", {}, "WELL")
        assert not requests
        assert not off.structured.say_on_pay
        assert "say_on_pay" not in off.structured.degraded_sections

        deps.settings.execscout_enabled = True
        step = await _execute_ownership_governance_analysis(None, deps, "", {}, "well")
        other = await _execute_ownership_governance_analysis(None, deps, "", {}, "OTHER")
        assert other.structured.say_on_pay is None
        assert other.structured.degraded_reasons["say_on_pay"] == "no_recent_filings"
        assert len(requests) == 1
        assert str(requests[0].url) == "https://execscout.org/api/v1/sp500/say-on-pay.json"
        assert not requests[0].content and "authorization" not in requests[0].headers
        assert "18.93%" in step.text
        result = PipelineResult(
            steps={"ownership_governance_analysis": step.text},
            structured_data={"ownership_governance_analysis": step.structured},
        )
        saved = build_equity_research_artifact(result, "WELL", deps=deps)
        data = saved.outputs.structured["ownership_governance"]
        assert "records" not in data
        assert data["say_on_pay"]["support_pct"] == pytest.approx(18.9267, abs=0.00005)
        vote = OwnershipGovernanceAnalysis.model_validate(data).say_on_pay
        assert vote.filing_url == _FILING
        assert vote.abstentions == 1208877
        assert vote.votes_for + vote.votes_against == 635950066
    finally:
        await layer.close()


@pytest.mark.parametrize(
    "change",
    [
        {"for": None},
        {"against": -1},
        {"against": False},
        {"for": 0, "against": 0},
        {"support": 70},
        {"support": None},
        {"support": float("nan")},
        {"director": "nominee"},
        {"withheld": 1},
        {"meeting": "2026-06-01"},
        {"filing": "https://www.sec.gov.invalid/filing"},
    ],
)
def test_invalid_ballot_never_becomes_a_number(change):
    report = _analysis({**_SNAPSHOT, "records": [{**_VOTE, **change}]})
    assert report.say_on_pay is None
    assert report.degraded_reasons["say_on_pay"] == "parse_failed"


def test_duplicate_rows_are_ambiguous():
    report = _analysis({**_SNAPSHOT, "records": [_VOTE, _VOTE]})
    assert report.degraded_reasons["say_on_pay"] == "parse_failed"


def test_no_votes_against_and_unknown_abstentions():
    row = {**_VOTE, "ticker": "TEST-B", "against": 0, "abstain": None, "support": 100}
    report = _analysis({**_SNAPSHOT, "records": [row]}, "test.b")
    assert report.say_on_pay.support_pct == 100
    assert report.say_on_pay.abstentions is None


async def test_provider_error_is_optional():
    deps = SimpleNamespace(
        settings=FinRobotSettings(execscout_enabled=True),
        data_layer=SimpleNamespace(fetch=AsyncMock(side_effect=ProviderError("offline"))),
    )
    step = await _execute_ownership_governance_analysis(None, deps, "", {}, "WELL")
    assert step.structured.say_on_pay is None
    assert step.structured.degraded_reasons["say_on_pay"] == "fetch_error"
    assert "say_on_pay" in step.structured.degraded_sections


@pytest.mark.parametrize(
    "body",
    [
        {"dataset": "sp500-director-votes"},
        {"records": [None]},
        {"checked": "malformed"},
        {"schemaVersion": 2},
        {"schemaVersion": True},
        {"checked": "2999-01-01"},
        {"records": []},
    ],
)
async def test_unrecognized_snapshot_fails_before_caching(body, monkeypatch):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={**_SNAPSHOT, **body}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    with pytest.raises(ProviderError):
        await ExecScoutProvider().fetch("SP500", DataType.SP500_SAY_ON_PAY)


@pytest.mark.parametrize("status,body", [(503, b"offline"), (200, b"bad JSON"), (200, b"x" * 129)])
async def test_bad_or_oversize_response_is_optional(monkeypatch, status, body):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(status, content=body))
    monkeypatch.setattr("finrobot.engine.data.providers.execscout_provider._MAX_BYTES", 128)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    with pytest.raises(ProviderError) as error:
        await ExecScoutProvider().fetch("SP500", DataType.SP500_SAY_ON_PAY)
    if len(body) > 128:
        assert "size limit" in str(error.value)


async def test_provider_refuses_a_research_ticker():
    with pytest.raises(ProviderError, match="only supplies"):
        await ExecScoutProvider().fetch("WELL", DataType.SP500_SAY_ON_PAY)
