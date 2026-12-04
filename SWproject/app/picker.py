"""규칙으로 고르기(12-05, 판단 기준 개선 검증 ⑧의 결과를 그림자로 확인): AI 추천 대신 정해 둔 규칙으로 날마다 종목 순위를 매깁니다.

- 국장 fitted: 12-03 검증(표본 120종목, 2021-11~2024-11 20거래일 뒤 성적)으로 맞춘 일봉 근거 7가지 가중치 점수 상위
  (떼어 둔 최근 1년에 60·120종목 모두 지금 가중치보다 나았음).
- 미장 mom12: 12개월 수익률(최근 1달 제외) 상위(60·120종목 모두 S&P보다 나은 비율 87~90%, 떼어 둔 1년도 S&P보다 나았음).
장이 끝난 뒤(마감 20분 뒤) 하루 한 번, 표본(시뮬레이션과 같은 60종목)의 일봉으로 계산해 추천 기록과 같은 모양
(kind ai_pick, 순서 = 순위)으로 picker:history:v1:{규칙}:{시장}에 남깁니다. 이 규칙을 쓰는 그림자 포트폴리오만 이 기록을 봅니다.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any

from .briefing import KST
from .history import fetch_daily_candles
from .redis_client import get_json, redis, set_json
from .signals import technical_factors
from .simulation import build_universe

logger = logging.getLogger(__name__)

# 12-03 검증(⑧, 국장 표본 120종목)으로 맞춘 가중치 — 실제 근거 점수(signals.WEIGHTS)는 그대로 두고 이 그림자만 씀
FITTED_WEIGHTS_KR = {"ma_alignment": 0.73, "year_position": 1.75, "momentum": 0.61, "rsi": -1.13, "volume": 0.37,
                     "volatility": -2.0, "drawdown": -0.58}
PICKERS = {
    "fitted": {"market": "KR", "label": "맞춘 근거 가중치 점수 상위", "short": "맞춘 가중치"},
    "mom12": {"market": "US", "label": "12개월 모멘텀(최근 1달 제외) 상위", "short": "12개월 모멘텀"},
}
MARKET_PICKER = {spec["market"]: kind for kind, spec in PICKERS.items()}
LIST_SIZE = 10          # 기록에 남기는 순위 수(살 종목은 그중 앞에서부터, 판 자리는 다음 순위로)
CANDLE_DAYS = 400       # 12개월 수익률·52주 근거에 필요한 만큼(달력 기준)
HISTORY_KEEP = 120
PICK_DELAY = timedelta(minutes=20)


def history_key(kind: str, market: str) -> str:
    return f"picker:history:v1:{kind}:{market.lower()}"


def _weighted(signals: dict[str, int], weights: dict[str, float]) -> float | None:
    keys = [key for key in signals if weights.get(key)]
    total = sum(abs(weights[key]) for key in keys)
    return 50 + 50 * sum(weights[key] * signals[key] for key in keys) / total if total else None


def score_symbol(kind: str, candles: list[dict[str, Any]]) -> float | None:
    """마지막 종가까지의 일봉으로 규칙 점수(높을수록 먼저)."""
    rows = [row for row in candles if row.get("close")]
    if kind == "mom12":
        closes = [row["close"] for row in rows]
        return closes[-22] / closes[-253] - 1 if len(closes) >= 253 and closes[-253] else None
    if kind == "fitted":
        factors = technical_factors(rows[-260:])
        return _weighted({factor["key"]: factor["signal"] for factor in factors}, FITTED_WEIGHTS_KR) if factors else None
    raise ValueError(f"unknown picker: {kind}")


def rank(kind: str, series: dict[str, list[dict[str, Any]]], day: str) -> list[tuple[str, float]]:
    """그날 종가가 있는 종목만, 점수 높은 순(같으면 종목 코드 순)."""
    scores = []
    for symbol, rows in series.items():
        rows = [row for row in rows if row["date"] <= day]
        if not rows or rows[-1]["date"] != day:
            continue
        score = score_symbol(kind, rows)
        if score is not None:
            scores.append((symbol, score))
    return sorted(scores, key=lambda item: (-item[1], item[0]))


def make_snapshot(kind: str, ranked: list[tuple[str, float]], universe: list[dict[str, str]], day: str, now_text: str) -> dict[str, Any]:
    info = {row["symbol"]: row for row in universe}
    items = [{"symbol": symbol, "name": info.get(symbol, {}).get("name", symbol), "kind": "ai_pick", "theme": info.get(symbol, {}).get("sector", ""),
              "evidence": round(score * 100, 1) if kind == "mom12" else round(score), "rank": position + 1}
             for position, (symbol, score) in enumerate(ranked[:LIST_SIZE])]
    return {"date": day, "generated_at": now_text, "method": f"picker:{kind}", "items": items}


async def build_and_save(api: Any, kind: str, day: str, now: datetime) -> dict[str, Any]:
    """표본 60종목 일봉(캐시 없이 지금 받음: 장 마감 뒤의 그날 종가가 들어가게)으로 순위를 매겨 기록에 붙입니다."""
    market = PICKERS[kind]["market"]
    universe = await build_universe(api, market.lower())
    semaphore = asyncio.Semaphore(2)
    end = date.fromisoformat(day)

    async def load(symbol: str) -> tuple[str, list[dict[str, Any]]]:
        async with semaphore:
            try:
                return symbol, await fetch_daily_candles(api, symbol, end - timedelta(days=CANDLE_DAYS), end)
            except Exception:
                logger.exception("picker candles failed: %s", symbol)
                return symbol, []

    series = dict(await asyncio.gather(*(load(row["symbol"]) for row in universe)))
    ranked = rank(kind, series, day)
    if len(ranked) < LIST_SIZE:
        raise RuntimeError(f"not enough ranked stocks: {len(ranked)}")
    snapshot = make_snapshot(kind, ranked, universe, day, now.strftime("%Y-%m-%d %H:%M"))
    history = [item for item in await get_json(history_key(kind, market)) or [] if item["date"] != day] + [snapshot]
    await set_json(history_key(kind, market), history[-HISTORY_KEEP:], 400 * 24 * 3600)
    return snapshot


async def latest_snapshot(kind: str) -> dict[str, Any] | None:
    history = await get_json(history_key(kind, PICKERS[kind]["market"])) or []
    return history[-1] if history else None


async def maybe_pick(api: Any, market: str, now: datetime, is_open: bool, day: str, closes_at: datetime) -> None:
    """장이 끝나고 PICK_DELAY 뒤 하루 한 번(Redis 표시 picker:done). 실패하면 표시를 지워 다음 확인 때 다시."""
    kind = MARKET_PICKER.get(market.upper())
    if not kind or is_open or now < closes_at + PICK_DELAY:
        return
    flag = f"picker:done:{kind}:{market.lower()}:{day}"
    if not await redis.set(flag, now.strftime("%H:%M"), nx=True, ex=3 * 24 * 3600):
        return
    try:
        snapshot = await build_and_save(api, kind, day, now.astimezone(KST))
        logger.info("picker snapshot saved: %s %s %s", kind, day, [item["symbol"] for item in snapshot["items"][:5]])
    except Exception:
        await redis.delete(flag)
        logger.exception("picker failed: %s %s", kind, day)
