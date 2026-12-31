"""Opt-in public vote data. A single cache key keeps the research ticker local."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any

import httpx

from finrobot.engine.data.interface import DataProvider, DataResult, ProviderError
from finrobot.engine.data.types import DataType

_URL = "https://execscout.org/api/v1/sp500/say-on-pay.json"
_MAX_BYTES = 2_000_000


class ExecScoutProvider(DataProvider):
    @property
    def name(self) -> str:
        return "execscout"

    def capabilities(self) -> list[str | DataType]:
        return [DataType.SP500_SAY_ON_PAY]

    async def fetch(self, ticker: str, data_type: str | DataType, **kwargs: Any) -> DataResult:
        if data_type != DataType.SP500_SAY_ON_PAY or ticker != "SP500":
            raise ProviderError("ExecScout only supplies the S&P 500 say-on-pay snapshot")

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                async with client.stream(
                    "GET",
                    _URL,
                    headers={
                        "User-Agent": "FinRobot/2.0 (+https://github.com/AI4Finance-Foundation/FinRobot)"
                    },
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > _MAX_BYTES:
                            raise ProviderError("ExecScout snapshot exceeded the size limit")
                        body.extend(chunk)
            snapshot = json.loads(body)
            if (
                not isinstance(snapshot, dict)
                or type(snapshot.get("schemaVersion")) is not int
                or snapshot.get("schemaVersion") != 1
                or snapshot.get("dataset") != "sp500-say-on-pay"
                or not isinstance(snapshot.get("records"), list)
                or not snapshot["records"]
                or not all(
                    isinstance(row, dict) and isinstance(row.get("ticker"), str)
                    for row in snapshot["records"]
                )
                or date.fromisoformat(snapshot["checked"]) > datetime.now(tz=timezone.utc).date()
            ):
                raise ProviderError("Unexpected ExecScout vote snapshot")
        except (httpx.HTTPError, KeyError, ValueError, TypeError, RecursionError) as exc:
            raise ProviderError(
                f"ExecScout vote snapshot unavailable ({type(exc).__name__})"
            ) from exc

        # The same response includes unrelated director elections. Never mix those
        # ballots with pay votes, or send the entire export to the report generator.
        return DataResult(
            ticker=ticker,
            data_type=data_type,
            provider=self.name,
            timestamp=datetime.now(tz=timezone.utc),
            data={"checked": snapshot["checked"], "records": snapshot["records"]},
        )
