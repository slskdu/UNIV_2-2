"""14주차 분석(12-03): 실제 AI 추천 검증, 근거별 성적표.

① 실제 추천 검증(recommendation_study): 하루 한 번 남긴 추천 기록(rec:history)의 종목마다, 추천이 나온 뒤 처음 열린 장의
   직전 종가에 샀다고 보고 1·5·20거래일 뒤 수익률을 지수·표본(시뮬레이션 60종목 평균)과 비교합니다. 같은 날 같은 표본에서
   기술 지표 점수 상위 5개(지금까지 검증에서 추천 대신 쓴 것)·하위 5개의 성적도 나란히 둡니다.
② 근거별 성적표(factor_scorecard): 판단 재료 기록(archive)의 근거 신호(+/0/−)마다 그 종목이 그날 종가 뒤 1·5·20거래일 동안
   지수보다 나았는지. 가중치는 바꾸지 않고 계산만 합니다(데이터가 쌓이면 다시 돌림).
무거운 계산은 백그라운드 작업으로 돌리고 결과를 하루 동안 둡니다(키 research:{종류}:v1:{시장}:{날짜}).
"""
from __future__ import annotations

import asyncio
import logging
import statistics
from datetime import datetime
from typing import Any

from .briefing import KST, MARKET_GAUGES
from .managed import available
from .redis_client import get_json, set_json
from .signals import compute_signals
from .simulation import CANDLE_CONCURRENCY, _candles, _track_key, build_universe

logger = logging.getLogger(__name__)

HORIZONS = (1, 5, 20)
SMALL_SAMPLE = 30   # 관측(종목×날짜)이 이보다 적으면 '표본 적음'
SMALL_DAYS = 10     # 추천한 날이 이보다 적으면 '표본 적음'
TECH_TOP = 5
SCORE_LOOKBACK = 260
RESULT_TTL = 24 * 60 * 60
KIND_LABELS = {"combined": "통합 추천", "ai_pick": "AI 추천", "pick": "테마 추천", "risk": "위험 테마 종목", "ai_risk": "AI 위험 종목",
               "tech_top": f"기술 지표 상위 {TECH_TOP}(검증에서 쓴 대용 추천)", "tech_bottom": f"기술 지표 하위 {TECH_TOP}",
               "universe": "표본 전체 평균(60종목)"}
KIND_ORDER = ["combined", "ai_pick", "pick", "tech_top", "universe", "tech_bottom", "ai_risk", "risk"]
FACTOR_LABELS = {"ma_alignment": "이동평균 정배열", "year_position": "1년 고점 근처", "momentum": "20일 수익률(모멘텀)", "rsi": "RSI",
                 "volume": "거래량 동반 상승", "volatility": "변동성", "drawdown": "큰 낙폭 경험", "warnings": "매수 유의사항",
                 "flows": "외국인·기관 수급", "news": "기사 호재·악재", "pressure": "매수·매도 압력"}


class Prices:
    """종목별 날짜→종가와 지수 거래일 달력. 수익률은 지수 달력으로 같은 날짜끼리만 잽니다(그날 봉이 없으면 건너뜀)."""

    def __init__(self, candles: dict[str, list[dict[str, Any]]], index_rows: list[dict[str, Any]]):
        self.close = {symbol: {row["date"]: row["close"] for row in rows if row.get("close")} for symbol, rows in candles.items()}
        self.rows = candles
        self.index = {row["date"]: row["close"] for row in index_rows if row.get("close")}
        self.days = sorted(self.index)
        self.position = {day: position for position, day in enumerate(self.days)}

    def exit_day(self, entry: str, horizon: int) -> str | None:
        position = self.position.get(entry)
        if position is None or position + horizon >= len(self.days):
            return None
        return self.days[position + horizon]

    def change(self, symbol: str, entry: str, exit_day: str) -> float | None:
        closes = self.close.get(symbol) or {}
        start, end = closes.get(entry), closes.get(exit_day)
        return end / start - 1 if start and end else None

    def index_change(self, entry: str, exit_day: str) -> float:
        return self.index[exit_day] / self.index[entry] - 1


def entry_day(snapshot: dict[str, Any], days: list[str], market: str) -> str | None:
    """추천이 나온 뒤 처음 열린 장(managed.available과 같은 기준)의 직전 거래일 = 그 종가에 산 것으로 봄."""
    for position, day in enumerate(days):
        if available(snapshot, day, market):
            return days[position - 1] if position else None
    return None


def _stats(observations: list[dict[str, float]], dates: set[str]) -> dict[str, Any]:
    returns = [item["ret"] for item in observations]
    excess = [item["ret"] - item["index"] for item in observations]
    vs_sample = [item["ret"] - item["sample"] for item in observations if item.get("sample") is not None]
    count = len(returns)
    return {
        "count": count, "days": len(dates),
        "mean": round(statistics.fmean(returns), 4) if returns else None,
        "median": round(statistics.median(returns), 4) if returns else None,
        "excess": round(statistics.fmean(excess), 4) if excess else None,
        "beat_index": round(sum(1 for value in excess if value > 0) / count, 3) if count else None,
        "vs_sample": round(statistics.fmean(vs_sample), 4) if vs_sample else None,
        "small": count < SMALL_SAMPLE or len(dates) < SMALL_DAYS,
    }


def _tech_scores(prices: Prices, symbols: list[str], day: str) -> dict[str, float]:
    scores = {}
    for symbol in symbols:
        rows = [row for row in prices.rows.get(symbol) or [] if row["date"] <= day and row.get("close")]
        if len(rows) < 60:
            continue
        score = compute_signals(rows[-SCORE_LOOKBACK:])["score"]
        if score is not None:
            scores[symbol] = score
    return scores


def recommendation_study(history: list[dict[str, Any]], prices: Prices, universe: list[str], market: str,
                         horizons: tuple[int, ...] = HORIZONS) -> dict[str, Any]:
    """추천 종류별·보유 기간별 성적(수익률, 지수 대비, 지수보다 나은 비율, 표본 평균 대비)."""
    observations: dict[str, dict[int, list[dict[str, float]]]] = {}
    dates: dict[str, dict[int, set[str]]] = {}
    entries, pending = [], 0
    for snapshot in sorted(history, key=lambda item: item["date"]):
        entry = entry_day(snapshot, prices.days, market)
        if entry is None:
            pending += 1
            continue
        entries.append(entry)
        groups: dict[str, list[str]] = {}
        for item in snapshot.get("items") or []:
            groups.setdefault(item["kind"], [])
            if item["symbol"] not in groups[item["kind"]]:
                groups[item["kind"]].append(item["symbol"])
        scores = _tech_scores(prices, universe, entry)
        ranked = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))
        if len(ranked) >= TECH_TOP * 2:
            groups["tech_top"], groups["tech_bottom"] = ranked[:TECH_TOP], ranked[-TECH_TOP:]
        groups["universe"] = list(universe)
        for horizon in horizons:
            exit_day = prices.exit_day(entry, horizon)
            if exit_day is None:
                continue
            index_change = prices.index_change(entry, exit_day)
            sample = [value for symbol in universe if (value := prices.change(symbol, entry, exit_day)) is not None]
            sample_mean = statistics.fmean(sample) if sample else None
            for kind, symbols in groups.items():
                for symbol in symbols:
                    change = prices.change(symbol, entry, exit_day)
                    if change is None:
                        continue
                    observations.setdefault(kind, {}).setdefault(horizon, []).append({"ret": change, "index": index_change, "sample": sample_mean})
                    dates.setdefault(kind, {}).setdefault(horizon, set()).add(entry)
    rows = []
    for kind in KIND_ORDER + sorted(set(observations) - set(KIND_ORDER)):
        if kind not in observations:
            continue
        rows.append({"kind": kind, "label": KIND_LABELS.get(kind, kind),
                     "horizons": {str(horizon): _stats(observations[kind].get(horizon, []), dates.get(kind, {}).get(horizon, set()))
                                  for horizon in horizons}})
    return {"rows": rows, "horizons": list(horizons), "snapshots": len(history), "pending": pending,
            "first_entry": min(entries) if entries else None, "last_entry": max(entries) if entries else None,
            "small_sample": SMALL_SAMPLE, "small_days": SMALL_DAYS}


def _buckets(row: dict[str, Any]) -> dict[str, str]:
    """판단 재료 한 줄 → 근거별 구간(+, 0, − 또는 점수대)."""
    out = {f"factor:{key}": {1: "+", 0: "0", -1: "−"}.get(signal, "0") for key, signal in (row.get("factors") or {}).items()}
    score = row.get("score")
    if score is not None:
        out["score"] = "60점 이상" if score >= 60 else "45~59점" if score >= 45 else "45점 미만"
    for key in ("foreign_net5", "institution_net5"):
        if row.get(key) is not None:
            out[key] = "+" if row[key] > 0 else "−" if row[key] < 0 else "0"
    news = row.get("news") or {}
    if news.get("relevant_count"):
        tone = (news.get("positive") or 0) - (news.get("negative") or 0)
        out["news_tone"] = "+" if tone > 0 else "−" if tone < 0 else "0"
    out["recommended"] = "추천됨" if any(role in {"ai_pick", "pick", "combined"} for role in row.get("roles") or []) else "추천 안 됨"
    return out


SCORECARD_LABELS = {"score": "근거 점수", "foreign_net5": "외국인 5일 순매수", "institution_net5": "기관 5일 순매수",
                    "news_tone": "기사 호재−악재(7일)", "recommended": "그날 추천 여부"}
BUCKET_ORDER = ["+", "0", "−", "60점 이상", "45~59점", "45점 미만", "추천됨", "추천 안 됨"]


def factor_scorecard(archives: list[dict[str, Any]], prices: Prices, horizons: tuple[int, ...] = HORIZONS) -> dict[str, Any]:
    """근거별·구간별로 그 뒤 지수 대비 수익률(평균)과 지수보다 나은 비율. 신호 근거는 '+ 평균 − (− 평균)'(차이)도."""
    cells: dict[str, dict[str, dict[int, list[float]]]] = {}
    days_used: dict[int, set[str]] = {}
    for payload in archives:
        for symbol, row in (payload.get("stocks") or {}).items():
            entry = row.get("date")
            if entry not in prices.position:
                continue
            buckets = _buckets(row)
            for horizon in horizons:
                exit_day = prices.exit_day(entry, horizon)
                change = prices.change(symbol, entry, exit_day) if exit_day else None
                if change is None:
                    continue
                excess = change - prices.index_change(entry, exit_day)
                days_used.setdefault(horizon, set()).add(entry)
                for feature, bucket in buckets.items():
                    cells.setdefault(feature, {}).setdefault(bucket, {}).setdefault(horizon, []).append(excess)
    features = []
    for feature in sorted(cells, key=lambda key: (not key.startswith("factor:"), key)):
        key = feature.split(":", 1)[1] if feature.startswith("factor:") else feature
        label = FACTOR_LABELS.get(key, key) if feature.startswith("factor:") else SCORECARD_LABELS.get(key, key)
        buckets = []
        for bucket in sorted(cells[feature], key=lambda name: BUCKET_ORDER.index(name) if name in BUCKET_ORDER else 99):
            stats = {}
            for horizon in horizons:
                values = cells[feature][bucket].get(horizon, [])
                stats[str(horizon)] = {"count": len(values), "excess": round(statistics.fmean(values), 4) if values else None,
                                       "beat_index": round(sum(1 for value in values if value > 0) / len(values), 3) if values else None,
                                       "small": len(values) < SMALL_SAMPLE}
            buckets.append({"bucket": bucket, "horizons": stats})
        spread = {}
        by_name = {item["bucket"]: item["horizons"] for item in buckets}
        for horizon in horizons:
            plus, minus = (by_name.get("+") or {}).get(str(horizon)), (by_name.get("−") or {}).get(str(horizon))
            if plus and minus and plus["excess"] is not None and minus["excess"] is not None:
                spread[str(horizon)] = round(plus["excess"] - minus["excess"], 4)
        features.append({"key": feature, "label": label, "buckets": buckets, "spread": spread})
    return {"features": features, "horizons": list(horizons), "archive_days": sorted(payload.get("day") for payload in archives),
            "graded_days": {str(horizon): len(days) for horizon, days in days_used.items()}, "small_sample": SMALL_SAMPLE}


# --- 백그라운드 작업 ------------------------------------------------------------------------------
KINDS = ("recs", "factors")


def _key(kind: str, market: str) -> str:
    return f"research:{kind}:v1:{market.lower()}:{datetime.now(KST).date().isoformat()}"


async def get_research(kind: str, market: str) -> dict[str, Any] | None:
    return await get_json(_key(kind, market))


async def _load_prices(api: Any, symbols: list[str], market: str) -> Prices:
    index_symbol = MARKET_GAUGES[market.upper()][0][0]
    semaphore = asyncio.Semaphore(CANDLE_CONCURRENCY)

    async def one(symbol: str) -> tuple[str, list[dict[str, Any]]]:
        async with semaphore:
            try:
                return symbol, await _candles(api, symbol)
            except Exception:
                logger.exception("research candles failed: %s", symbol)
                return symbol, []

    candles = dict(await asyncio.gather(*(one(symbol) for symbol in dict.fromkeys([*symbols, index_symbol]))))
    return Prices({symbol: rows for symbol, rows in candles.items() if symbol != index_symbol}, candles.get(index_symbol, []))


async def run_research(api: Any, kind: str, market: str) -> None:
    """kind = recs(실제 추천 검증) | factors(근거별 성적표). 진행 상황과 결과를 Redis에 남깁니다."""
    from .archive import archived_days, load_day

    key = _key(kind, market)
    state = {"status": "running", "progress": "자료를 모으는 중", "market": market.upper(),
             "started_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}
    await set_json(key, state, RESULT_TTL)
    try:
        index_name = MARKET_GAUGES[market.upper()][0][1]
        if kind == "recs":
            history = await get_json(_track_key(market)) or []
            universe = [row["symbol"] for row in await build_universe(api, market)]
            symbols = sorted({item["symbol"] for snapshot in history for item in snapshot.get("items") or []} | set(universe))
            await set_json(key, {**state, "progress": f"일봉을 모으는 중({len(symbols)}종목)"}, RESULT_TTL)
            prices = await _load_prices(api, symbols, market)
            await set_json(key, {**state, "progress": "계산 중"}, RESULT_TTL)
            result = await asyncio.to_thread(recommendation_study, history, prices, universe, market.upper())
        else:
            archives = [payload for day in archived_days(market) if (payload := load_day(market, day))]
            symbols = sorted({symbol for payload in archives for symbol in payload.get("stocks") or {}})
            await set_json(key, {**state, "progress": f"일봉을 모으는 중({len(symbols)}종목)"}, RESULT_TTL)
            prices = await _load_prices(api, symbols, market)
            await set_json(key, {**state, "progress": "계산 중"}, RESULT_TTL)
            result = await asyncio.to_thread(factor_scorecard, archives, prices)
        await set_json(key, {**state, **result, "status": "done", "progress": "완료", "index_name": index_name,
                             "finished_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}, RESULT_TTL)
    except Exception as error:
        logger.exception("research failed: %s %s", kind, market)
        await set_json(key, {**state, "status": "error", "progress": f"실패: {type(error).__name__}"}, 10 * 60)
