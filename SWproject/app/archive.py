"""매일 판단 재료 기록(feature archive): 몇 달 뒤 '기사·수급·AI 판단이 정말 맞았나'를 검증하려고 지금부터 쌓습니다.

지금까지의 검증(app/validation.py)은 과거 기사·수급·AI 판단 기록이 없어 가격(기술 지표)만으로 했습니다. 그래서 장이 끝난 뒤
하루 한 번, 종목마다 그날의 판단 재료를 그대로 남깁니다.
- 대상: 검증 표본(분야별 대표 약 60종목) + 그날 추천·위험 종목 + 자동 운용 보유 종목(시장마다 약 100종목)
- 내용: 근거 점수와 항목별 신호(이동평균·52주·모멘텀·RSI·거래량·변동성·낙폭·수급·유의사항·기사), 가격 흐름(5·20·60일 수익률,
  20일선 위/아래, RSI, 변동성), 국장 외국인·기관 최근 5일 순매수, 기사 논조 개수, 그날 추천에서의 역할(AI 추천·테마·위험)
- 저장: Redis가 아니라 디스크(ARCHIVE_DIR/{시장}/{날짜}.json.gz, 하루 수십 KB). 운영에서는 Docker 볼륨 market-archive.
  매일 백업(deploy/backup-redis.sh)에 같이 묶고, PC로도 내려받습니다(deploy/pull-backup.ps1).
- 미래 정보가 섞이지 않게 '그날 장 마감까지 알 수 있던 것'만 남깁니다(결과는 나중에 가격으로 따로 붙임).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .briefing import KST
from .decision import metrics
from .history import fetch_daily_candles
from .redis_client import get_json
from .signals import CANDLE_DAYS, cached_flows, stock_evidence
from .toss_api import TossApiClient, TossMaintenanceError

logger = logging.getLogger(__name__)

ARCHIVE_DIR = Path(os.getenv("ARCHIVE_DIR", str(Path(__file__).resolve().parent.parent / "archive")))
FEATURE_VERSION = 1
CONCURRENCY = 2


def archive_path(market: str, day: str) -> Path:
    return ARCHIVE_DIR / market.lower() / f"{day}.json.gz"


def save_day(market: str, day: str, payload: dict[str, Any]) -> Path:
    path = archive_path(market, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with gzip.open(temp, "wt", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, separators=(",", ":"))
    temp.replace(path)  # 쓰다 끊겨도 반쪽 파일이 남지 않게
    return path


def load_day(market: str, day: str) -> dict[str, Any] | None:
    path = archive_path(market, day)
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as file:
        return json.load(file)


def archived_days(market: str) -> list[str]:
    folder = ARCHIVE_DIR / market.lower()
    return sorted(path.name[:10] for path in folder.glob("*.json.gz")) if folder.exists() else []


def roles_from_snapshot(snapshot: dict[str, Any] | None) -> dict[str, list[str]]:
    """그날 추천 기록에서 종목별 역할(ai_pick·pick·combined·risk·ai_risk)."""
    roles: dict[str, list[str]] = {}
    for item in (snapshot or {}).get("items", []):
        roles.setdefault(item["symbol"], [])
        if item["kind"] not in roles[item["symbol"]]:
            roles[item["symbol"]].append(item["kind"])
    return roles


def stock_features(candles: list[dict[str, Any]], evidence: dict[str, Any], flows: list[dict[str, Any]] | None,
                   digest: dict[str, Any] | None, roles: list[str]) -> dict[str, Any]:
    """한 종목의 그날 판단 재료(JSON으로 작게)."""
    closes = [row["close"] for row in candles if row.get("close")]
    tech = metrics(closes[-61:]) or {}
    change60 = closes[-1] / closes[-61] - 1 if len(closes) > 60 else None
    daily = [closes[position] / closes[position - 1] - 1 for position in range(max(1, len(closes) - 20), len(closes))]
    volatility = (sum(value * value for value in daily) / len(daily)) ** 0.5 if daily else None
    row: dict[str, Any] = {
        "close": closes[-1] if closes else None, "date": candles[-1]["date"] if candles else None,
        "r5": _round(tech.get("r5")), "r20": _round(tech.get("r20")), "r60": _round(change60),
        "above_ma20": tech.get("above_ma20"), "rsi": _round(tech.get("rsi"), 1), "vol20": _round(volatility),
        "score": evidence.get("score"),
        "factors": {factor["key"]: factor["signal"] for factor in evidence.get("factors", [])},
        "roles": roles,
    }
    if flows:
        recent = flows[:5]  # signals.flow_factor와 같은 자료: 투자자별 netBuyVolume(주)
        for group, name in (("foreigner", "foreign_net5"), ("institution", "institution_net5")):
            try:
                row[name] = sum(float((record.get(group) or {}).get("netBuyVolume") or 0) for record in recent)
            except (TypeError, ValueError):
                pass
    if digest:
        row["news"] = {key: digest.get(key) for key in ("positive", "negative", "neutral", "relevant_count") if digest.get(key) is not None}
    return row


def _round(value: float | None, digits: int = 4) -> float | None:
    return round(value, digits) if isinstance(value, (int, float)) else None


async def universe_for(api: TossApiClient, market: str) -> list[str]:
    """그날 기록할 종목: 검증 표본 + 최신 추천 기록의 종목 + 자동 운용 보유 종목."""
    from .redis_client import redis
    from .simulation import build_universe

    symbols: list[str] = []
    try:
        symbols += [row["symbol"] for row in await build_universe(api, market)]
    except TossMaintenanceError:
        raise
    except Exception:
        logger.exception("archive universe failed: %s", market)
    history = await get_json(f"rec:history:v1:{market.lower()}") or []
    if history:
        symbols += [item["symbol"] for item in history[-1].get("items", [])]
    async for key in redis.scan_iter("vp:ledger:v1:*", count=200):
        ledger = await get_json(key) or {}
        symbols += [symbol for symbol in (ledger.get("held") or {}) if (symbol.isdigit() if market.lower() == "kr" else not symbol.isdigit())]
    return list(dict.fromkeys(symbols))


async def archive_market(api: TossApiClient, market: str, day: str) -> dict[str, Any]:
    """그날 판단 재료를 모아 저장. 결과 요약을 돌려줍니다(종목 수·실패 수·파일 크기)."""
    market_upper = market.upper()
    history = await get_json(f"rec:history:v1:{market.lower()}") or []
    latest = next((snapshot for snapshot in reversed(history) if snapshot.get("items")), None)
    roles = roles_from_snapshot(latest)
    symbols = await universe_for(api, market)
    flow_data = await get_json(f"insight:sector-flow:{market.lower()}") or {}
    semaphore = asyncio.Semaphore(CONCURRENCY)
    today = date.fromisoformat(day)
    stocks: dict[str, Any] = {}
    failed = 0

    async def one(symbol: str) -> None:
        nonlocal failed
        async with semaphore:
            try:
                candles = await fetch_daily_candles(api, symbol, today - timedelta(days=CANDLE_DAYS), today)
                candles = [row for row in candles if row["date"] <= day]
                if len(candles) < 30:
                    return
                evidence = await stock_evidence(api, symbol, market_upper, candles)
                flows = await cached_flows(api, symbol) if market_upper == "KR" else None
                news = await get_json(f"insight:stock-news:v10:{symbol}:7")
                digest = news.get("news_digest") if news and news.get("found") else None
                stocks[symbol] = stock_features(candles, evidence, flows, digest, roles.get(symbol, []))
            except TossMaintenanceError:
                raise
            except Exception:
                failed += 1
                logger.info("archive stock failed: %s %s", market, symbol)

    await asyncio.gather(*(one(symbol) for symbol in symbols))
    payload = {
        "version": FEATURE_VERSION, "market": market_upper, "day": day,
        "created_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "recommendation": {"generated_at": (latest or {}).get("generated_at"), "method": (latest or {}).get("method")},
        "sectors": {sector["name"]: {"flow": sector.get("flow"), "r1d": (sector.get("rates") or {}).get("1d"),
                                     "r1w": (sector.get("rates") or {}).get("1w"), "r1mo": (sector.get("rates") or {}).get("1mo")}
                    for sector in flow_data.get("sectors", []) if sector.get("name")},
        "stocks": stocks,
    }
    path = save_day(market, day, payload)
    return {"stocks": len(stocks), "failed": failed, "bytes": path.stat().st_size, "path": str(path)}
