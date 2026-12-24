"""가상 투자.

추천 규칙(11-17 시뮬레이션 비교로 정함): 종목별 비중은 변동성 반비례(한 종목 최대 25%), 보유가 5거래일 이하이면
단기 과열·근거 약한 종목을 빼고, 매도 신호(고점 대비 −10%)를 따르면 그날 종가에 판 것으로 칩니다(선택).

1) 과거로 가상 투자해 보기(run_portfolio): 시뮬레이션과 같은 규칙(근거 점수 상위 N개)으로 시작 금액을 실제 주수(정수)로 나눠 사고,
   보유 기간이 지나면 팔아 다시 삽니다. 거래 비용은 살 때·팔 때 절반씩 뺍니다. 같은 돈을 지수·표본 평균에 넣었을 때와 비교합니다.
2) 오늘부터 추천대로 가상 투자(포트폴리오): AI분석 탭의 추천 종목을 같은 금액씩, **다음 거래일 시가**에 산 것으로 치고
   종료일 종가까지 매일 평가합니다. 같은 기간 지수와 비교합니다. 로그인한 사용자별로 저장합니다.
"""
import asyncio
import json
import logging
import math
import statistics
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from .briefing import KST, MARKET_GAUGES
from .history import fetch_daily_candles
from .redis_client import get_json, redis, set_json
from .exit_signals import MANAGED_TRAIL, TRAIL_ARM, TRAIL_DROP, exit_signals
from .managed import book_view, simulate_managed
from .signals import compute_signals
from .simulation import (
    COST,
    MIN_HISTORY,
    _candles,
    build_universe,
    exit_path_return,
    history_metrics,
    market_is_weak,
    passes_rules,
    position_weights,
    WEAK_MARKET_FRACTION,
)
from .toss_api import TossApiClient

logger = logging.getLogger(__name__)

MAX_PORTFOLIOS = 50
NAME_MAX = 40
MAX_PICKS = 5  # 통합 추천이 없던 예전 결과에서 쓰는 기본 수
# 자동 운용: 시장 약세(지수 평균선)를 보려면 만든 날보다 이만큼 앞부터 일봉이 필요(12-01: 120→150, '60일선 하락' 기준은 지수 80거래일 필요)
MANAGED_LOOKBACK_DAYS = 150
MAX_COUNT = 40  # 종목 수를 직접 정할 때(API)의 안전 상한. 화면은 추천이 고른 수를 그대로 씁니다.
PRICE_TTL = 5 * 60  # 장중에는 일봉의 오늘 봉이 현재가로 바뀌므로 5분마다 새로 받습니다


def session_close(market: str, day: str) -> datetime:
    """그날 장이 확실히 끝나는 한국 시간. 국장 15:40, 미장은 다음 날 06:30(서머타임이면 05:00, 아니면 06:00 마감)."""
    base = datetime.fromisoformat(day).replace(tzinfo=KST)
    if market.upper() == "KR":
        return base.replace(hour=15, minute=40)
    return (base + timedelta(days=1)).replace(hour=6, minute=30)


# --- 1) 과거로 가상 투자 -------------------------------------------------------------------

def run_portfolio(series: dict[str, list[dict[str, Any]]], names: dict[str, str], capital: float, horizon: int = 20,
                  top: int = 5, start_after: str | None = None, cost: float = COST,
                  benchmark: list[dict[str, Any]] | None = None, filtered: bool = False, sizing: str = "equal",
                  trail: float | None = None, regime: bool = False) -> dict[str, Any]:
    """시작 금액으로 리밸런스마다 근거 점수 상위 top개를 정수 주수로 사고, horizon거래일 뒤(또는 매도 신호가 난 날) 판 결과.

    filtered: 단기 과열·근거 약한 종목 제외. sizing: equal(같은 금액)·inverse_vol(변동성 반비례). trail: 고점 대비 매도 기준(소수).
    """
    calendar = sorted({candle["date"] for candles in series.values() for candle in candles})
    closes = {symbol: {candle["date"]: candle["close"] for candle in candles if candle.get("close")} for symbol, candles in series.items()}
    ordered = {symbol: [candle for candle in candles if candle.get("close")] for symbol, candles in series.items()}
    bench = {candle["date"]: candle["close"] for candle in (benchmark or []) if candle.get("close")}
    bench_days = sorted(bench)
    first = MIN_HISTORY
    if start_after:
        first = max(first, next((index for index, day in enumerate(calendar) if day >= start_after), len(calendar)))

    cash, universe_value, index_value = float(capital), float(capital), float(capital)
    periods: list[dict[str, Any]] = []
    equity: list[dict[str, Any]] = []
    for start in range(first, len(calendar) - horizon, horizon):
        day, end = calendar[start], calendar[start + horizon]
        rows = []
        for symbol, candles in ordered.items():
            history = [candle for candle in candles if candle["date"] <= day]
            if len(history) < MIN_HISTORY or history[-1]["date"] != day or end not in closes[symbol]:
                continue
            score = compute_signals(history[-260:])["score"]
            if score is None:
                continue
            row = {"symbol": symbol, "score": score, "buy": history[-1]["close"], "sell": closes[symbol][end], "sell_date": end,
                   "exit": None, **history_metrics([candle["close"] for candle in history[-61:]])}
            if trail:
                path = [candle for candle in candles if day < candle["date"] <= end]
                _, exit_index, reason = exit_path_return(row["buy"], [candle["close"] for candle in path], None, trail, TRAIL_ARM)
                if exit_index is not None:
                    row.update(sell=path[exit_index]["close"], sell_date=path[exit_index]["date"], exit=reason)
            rows.append(row)
        if len(rows) < top * 3:
            continue
        rows.sort(key=lambda row: (-row["score"], row["symbol"]))
        if not equity:
            equity.append({"date": day, "value": round(cash), "index_value": round(index_value), "universe_value": round(universe_value)})
        eligible = [row for row in rows if passes_rules(row["score"], row["r5"], row["r20"])] if filtered else rows
        picks = eligible[:top]
        weights = [weight * len(picks) / top for weight in position_weights([row["volatility"] for row in picks], sizing)]
        weak = bool(regime and market_is_weak([bench[known] for known in bench_days if known <= day][-60:]))
        if weak:
            weights = [weight * WEAK_MARKET_FRACTION for weight in weights]  # 약세장: 절반만 투자
        start_cash, trades, spent, proceeds = cash, [], 0.0, 0.0
        for weight, row in zip(weights, picks):
            shares = math.floor(start_cash * weight / (row["buy"] * (1 + cost / 2)))
            if shares <= 0:
                continue  # 1주 값이 배정 금액보다 비싼 종목은 건너뜁니다(현금으로 남김)
            paid = shares * row["buy"] * (1 + cost / 2)
            received = shares * row["sell"] * (1 - cost / 2)
            spent += paid
            proceeds += received
            trades.append({"symbol": row["symbol"], "name": names.get(row["symbol"], row["symbol"]), "score": row["score"],
                           "shares": shares, "weight": round(weight, 3), "buy_price": row["buy"], "sell_price": row["sell"],
                           "sell_date": row["sell_date"], "exit": row["exit"],
                           "profit": round(received - paid), "return": round(received / paid - 1, 4)})
        cash = start_cash - spent + proceeds
        universe_value *= 1 + statistics.fmean(row["sell"] / row["buy"] - 1 for row in rows)
        if day in bench and end in bench and bench[day]:
            index_value *= bench[end] / bench[day]
        periods.append({"date": day, "end": end, "start_value": round(start_cash), "end_value": round(cash),
                        "profit": round(cash - start_cash), "return": round(cash / start_cash - 1, 4),
                        "cash_left": round(start_cash - spent), "weak_market": weak, "trades": trades})
        equity.append({"date": end, "value": round(cash), "index_value": round(index_value), "universe_value": round(universe_value)})

    wins = sum(1 for period in periods if period["profit"] > 0)
    return {
        "capital": round(capital), "final_value": round(cash), "profit": round(cash - capital),
        "return": round(cash / capital - 1, 4) if capital else None,
        "index_final": round(index_value), "index_return": round(index_value / capital - 1, 4) if capital else None,
        "universe_final": round(universe_value), "universe_return": round(universe_value / capital - 1, 4) if capital else None,
        "period_count": len(periods), "winning_periods": wins,
        "start_date": periods[0]["date"] if periods else None, "end_date": periods[-1]["end"] if periods else None,
        "periods": periods, "equity": equity, "cost": cost,
        "rules": {"filtered": filtered, "sizing": sizing, "trail": trail, "regime": regime},
        "weak_periods": sum(1 for period in periods if period["weak_market"]),
        "early_exits": sum(1 for period in periods for trade in period["trades"] if trade["exit"]),
    }


async def virtual_backtest(api: TossApiClient, market: str, capital: float, horizon: int, top: int, months: int,
                          follow_signals: bool = True) -> dict[str, Any]:
    universe = await build_universe(api, market)
    names = {row["symbol"]: row["name"] for row in universe}
    semaphore = asyncio.Semaphore(2)

    async def load(symbol: str) -> tuple[str, list[dict[str, Any]]]:
        async with semaphore:
            try:
                return symbol, await _candles(api, symbol)
            except Exception:
                logger.exception("virtual candles failed: %s", symbol)
                return symbol, []

    pairs = await asyncio.gather(*(load(row["symbol"]) for row in universe))
    series = {symbol: candles for symbol, candles in pairs if len(candles) > MIN_HISTORY}
    index_symbol, index_name = MARKET_GAUGES[market.upper()][0]
    benchmark = await _candles(api, index_symbol)
    start_after = (date.today() - timedelta(days=months * 30)).isoformat()
    # (가): 보유 5거래일 이하만 급등 종목 거르기, 비중 조절은 항상, 매도 신호는 선택
    result = await asyncio.to_thread(run_portfolio, series, names, capital, horizon, top, start_after, COST, benchmark,
                                     horizon <= 5, "inverse_vol", TRAIL_DROP if follow_signals else None, horizon <= 5)
    return {**result, "market": market.upper(), "currency": "KRW" if market.lower() == "kr" else "USD",
            "index_name": index_name, "universe_size": len(series), "horizon": horizon, "top": top, "months": months}


# --- 2) 오늘부터 추천대로 가상 투자 ------------------------------------------------------------

def next_tuesday(today: date) -> date:
    """오늘 다음에 오는 화요일(오늘이 화요일이면 다음 주 화요일)."""
    days = (1 - today.weekday()) % 7
    return today + timedelta(days=days or 7)


def _key(username: str) -> str:
    return f"vp:v1:{username}"


async def list_portfolios(username: str) -> list[dict[str, Any]]:
    return await get_json(_key(username)) or []


async def latest_recommendations(market: str, any_day: bool = False) -> dict[str, Any] | None:
    """AI분석 추천(30분 캐시). 캐시가 지났으면 오늘 남긴 추천 기록(app/simulation.record_recommendations)으로 대신합니다.
    any_day=True면 오늘 기록이 없을 때 가장 최근 기록을 씁니다(그림자 포트폴리오를 장 시작 전에 만들 때)."""
    cached = await get_json(f"insight:recommendations:v4:{market.lower()}")
    if cached:
        return cached
    history = await get_json(f"rec:history:v1:{market.lower()}") or []
    today = datetime.now(KST).strftime("%Y-%m-%d")
    snapshot = next((item for item in reversed(history) if item["date"] == today or any_day), None)
    if not snapshot:
        return None
    def stock(item: dict[str, Any]) -> dict[str, Any]:
        return {"symbol": item["symbol"], "name": item["name"], "theme": item.get("theme", ""), "evidence": {"score": item.get("evidence")}}
    return {
        "generated_at": snapshot.get("generated_at"),
        "ai_picks": [stock(item) for item in snapshot["items"] if item["kind"] == "ai_pick"],
        "combined_picks": [stock(item) for item in snapshot["items"] if item["kind"] == "combined"],
        "themes": [{"kind": "trend", "stocks": [stock(item) for item in snapshot["items"] if item["kind"] == "pick"]}],
    }


SOURCE_LABELS = {"all": "통합 추천", "ai": "AI 추천 종목", "theme": "추천 테마 종목"}


def natural_count(result: dict[str, Any], source: str) -> int:
    """추천이 정한 그대로의 종목 수: ai = AI가 고른 수, theme = 추천 테마 종목 수, all = 통합 추천 수(AI 추천을 모두 담음)."""
    ai = result.get("ai_picks") or []
    theme = [stock for group in result.get("themes", []) if group["kind"] != "risk" for stock in group.get("stocks", [])]
    if source == "ai":
        return len(ai)
    if source == "theme":
        return len({stock["symbol"] for stock in theme})
    return len(result.get("combined_picks") or []) or max(MAX_PICKS, len(ai))


def pick_recommendations(result: dict[str, Any], source: str, limit: int | None = None) -> list[dict[str, Any]]:
    """AI분석 결과에서 따라 살 종목(limit이 없으면 추천이 정한 수만큼, natural_count).

    ai = AI 추천 종목, theme = 추천 테마 종목 중 근거 점수 높은 순,
    all(통합) = ① AI와 테마 양쪽에서 모두 추천된 종목 → ② 나머지 AI 추천 → ③ 남는 자리를 테마 종목 근거 점수 순으로.
    종목마다 어느 쪽 추천인지(via: ai·theme)를 남깁니다.
    """
    limit = limit or natural_count(result, source)
    def evidence(stock: dict[str, Any]) -> float:
        return (stock.get("evidence") or {}).get("score") or 0

    ai = list(result.get("ai_picks") or [])
    theme = sorted(({**stock, "theme": stock.get("theme") or group.get("name", "")}
                    for group in result.get("themes", []) if group["kind"] != "risk" for stock in group.get("stocks", [])),
                   key=lambda stock: -evidence(stock))
    ai_symbols, theme_symbols = {stock["symbol"] for stock in ai}, {stock["symbol"] for stock in theme}
    if source == "ai":
        stocks = ai
    elif source == "theme":
        stocks = theme
    else:
        both = sorted((stock for stock in ai if stock["symbol"] in theme_symbols), key=lambda stock: -evidence(stock))
        # AI분석 탭 "통합 추천 종목"(상위 5개)을 먼저, 종목 수를 더 늘리면 같은 규칙(양쪽 추천 → AI → 테마 근거 순)으로 이어 붙입니다.
        stocks = list(result.get("combined_picks") or []) + both + ai + theme
    picked, seen = [], set()
    for stock in stocks:
        if stock["symbol"] in seen:
            continue
        seen.add(stock["symbol"])
        via = [name for name, symbols in (("ai", ai_symbols), ("theme", theme_symbols)) if stock["symbol"] in symbols]
        rates = stock.get("rates") or {}
        picked.append({"symbol": stock["symbol"], "name": stock["name"], "theme": stock.get("theme", ""),
                       "evidence": (stock.get("evidence") or {}).get("score"), "via": via,
                       "r5": rates["5d"] / 100 if rates.get("5d") is not None else None,
                       "r20": rates["20d"] / 100 if rates.get("20d") is not None else None,
                       "volatility": stock.get("volatility")})
        if len(picked) >= limit:
            break
    return picked


def trading_days(after: date, until: date) -> int:
    """after 다음 날부터 until까지의 평일 수(휴장일은 따지지 않음)."""
    return sum(1 for offset in range(1, (until - after).days + 1) if (after + timedelta(days=offset)).weekday() < 5)


SHORT_HOLD_DAYS = 5


def default_name(market: str, source: str, created: date) -> str:
    return f"{'국장' if market.lower() == 'kr' else '미장'} {SOURCE_LABELS.get(source, source)} {created.strftime('%m-%d')}"


def unique_name(name: str, existing: list[dict[str, Any]]) -> str:
    """같은 이름이 있으면 뒤에 (2), (3)…을 붙입니다."""
    taken = {item.get("name") for item in existing}
    if name not in taken:
        return name
    number = 2
    while f"{name} ({number})" in taken:
        number += 1
    return f"{name} ({number})"


def clean_name(name: str | None) -> str:
    return " ".join((name or "").split())[:NAME_MAX]


async def create_portfolio(username: str, market: str, capital_krw: float, source: str, end_date: date,
                           recommendations: dict[str, Any], fx: float | None, group: str | None = None,
                           name: str | None = None, auto_sell: bool = False, weak_market: bool | None = None,
                           count: int | None = None, managed: bool = False, rotate: bool = False) -> dict[str, Any]:
    # 종목 수는 정하지 않으면(None) 추천이 고른 그대로(AI가 고른 수 등)입니다.
    requested = count
    count = max(1, min(MAX_COUNT, count)) if count else natural_count(recommendations, source)
    candidates = pick_recommendations(recommendations, source, limit=max(count, 1) * 2)
    if not candidates:
        raise ValueError("따라 살 추천 종목이 없습니다. AI분석 탭에서 추천을 먼저 계산하세요.")
    today = datetime.now(KST).date()
    # 자동 운용은 종료일 없이 계속 들고 가므로 단기 보유 규칙(과열 제외·약세장 절반)을 쓰지 않습니다.
    short = not managed and trading_days(today, end_date) <= SHORT_HOLD_DAYS
    excluded: list[dict[str, Any]] = []
    if short:
        # (가) 5거래일 이하로 짧게 들고 있을 때만, 단기 과열·근거 약한 종목을 빼고 다음 후보로 채웁니다.
        kept = []
        for pick in candidates:
            if pick["evidence"] is None or passes_rules(pick["evidence"], pick["r5"], pick["r20"]):
                kept.append(pick)
            else:
                reason = "근거 점수 55점 미만" if pick["evidence"] < 55 else "단기 과열(20일 +30% 또는 5일 +20% 초과)"
                excluded.append({"symbol": pick["symbol"], "name": pick["name"], "reason": reason})
        candidates = kept
    picks = candidates[:count]
    if not picks:
        raise ValueError("규칙(단기 과열·근거 약한 종목 제외)을 통과한 추천 종목이 없습니다. 종료일을 더 뒤로 잡아 보세요.")
    # 단기 보유인데 지수가 60일 평균선 아래(약세장)면 절반만 투자하고 나머지는 현금으로 둡니다.
    scale = WEAK_MARKET_FRACTION if short and weak_market else 1.0
    for pick, weight in zip(picks, position_weights([pick.get("volatility") for pick in picks], "inverse_vol")):
        pick["weight"] = round(weight * scale, 4)
    currency = "KRW" if market.lower() == "kr" else "USD"
    if currency == "USD" and not fx:
        raise ValueError("환율을 불러오지 못해 원화 금액을 달러로 바꿀 수 없습니다.")
    created = datetime.now(KST)
    items = await list_portfolios(username)
    if len(items) >= MAX_PORTFOLIOS:
        raise ValueError(f"가상 포트폴리오는 {MAX_PORTFOLIOS}개까지 만들 수 있습니다. 지난 것을 지워 주세요.")
    portfolio = {
        "id": uuid.uuid4().hex[:12], "market": market.upper(), "currency": currency, "source": source,
        "name": unique_name(clean_name(name) or default_name(market, source, created.date()), items),
        "created_at": created.strftime("%Y-%m-%d %H:%M"), "created_date": created.date().isoformat(), "end_date": end_date.isoformat(),
        "capital_krw": round(capital_krw), "capital": round(capital_krw / fx, 2) if currency == "USD" else round(capital_krw),
        "fx_at_create": fx, "recommended_at": recommendations.get("generated_at"), "picks": picks,
        "group": group,  # "세 가지 모두 비교"로 함께 만든 포트폴리오 묶음
        "rules": {"sizing": "inverse_vol", "filtered": short, "auto_sell": auto_sell or managed, "trail": TRAIL_DROP,
                  "weak_market": bool(short and weak_market), "invest_fraction": scale},
        "excluded": excluded,
        "requested_count": requested,  # None = 추천이 고른 수를 따름(자동 운용도 새 추천의 종목 수를 따름)
    }
    if managed:
        portfolio.update(managed={"rotate": rotate, "since": created.date().isoformat(), "run_id": uuid.uuid4().hex[:12]}, open_ended=True)
    await redis.set(_key(username), json.dumps(items + [portfolio], ensure_ascii=False))
    return portfolio


async def rename_portfolio(username: str, portfolio_id: str, name: str) -> dict[str, Any]:
    items = await list_portfolios(username)
    target = next((item for item in items if item["id"] == portfolio_id), None)
    if not target:
        raise ValueError("가상 포트폴리오를 찾을 수 없습니다.")
    cleaned = clean_name(name)
    if not cleaned:
        raise ValueError("이름을 입력하세요.")
    target["name"] = unique_name(cleaned, [item for item in items if item["id"] != portfolio_id])
    await redis.set(_key(username), json.dumps(items, ensure_ascii=False))
    return target


MAX_END_DAYS = 180


def check_end_date(created_date: str, end_date: date, today: date) -> None:
    """종료일 바꾸기 검사: 만든 날 뒤여야 하고, 오늘부터 MAX_END_DAYS일 안이어야 합니다(지난 날짜로 앞당기는 것도 허용)."""
    if end_date <= date.fromisoformat(created_date):
        raise ValueError("종료일은 만든 날 뒤로 정하세요.")
    if (end_date - today).days > MAX_END_DAYS:
        raise ValueError(f"종료일은 오늘부터 {MAX_END_DAYS}일 안으로 정하세요.")


async def change_end_date(username: str, portfolio_id: str, end_date: date) -> list[dict[str, Any]]:
    """만든 뒤에 종료일을 바꿉니다(더 오래 들고 있었다면 / 일찍 팔았다면). '세 가지 비교'로 함께 만든 묶음은 모두 같이 바꿉니다.
    처음 정한 종료일은 original_end_date로 남깁니다. 종목·비중·규칙(만들 때 정한 단기 보유 규칙 포함)은 그대로입니다."""
    items = await list_portfolios(username)
    target = next((item for item in items if item["id"] == portfolio_id), None)
    if not target:
        raise LookupError("가상 포트폴리오를 찾을 수 없습니다.")
    check_end_date(target["created_date"], end_date, datetime.now(KST).date())
    group = target.get("group")
    changed = [item for item in items if item["id"] == portfolio_id or (group and item.get("group") == group)]
    for item in changed:
        item.setdefault("original_end_date", item["end_date"])
        item["end_date"] = end_date.isoformat()
        item["open_ended"] = False  # 종료일을 정하면 자동 운용도 그날로 끝냄
    await redis.set(_key(username), json.dumps(items, ensure_ascii=False))
    return changed


async def set_managed(username: str, portfolio_id: str, enabled: bool, rotate: bool = False) -> dict[str, Any]:
    """자동 운용 켜기/끄기. 켜면 만든 날부터 이 규칙이었던 것으로 다시 계산하고 종료일 없이 계속 이어 갑니다.
    끄면 원래 방식(처음 산 종목 그대로, 정한 종료일까지)으로 돌아갑니다."""
    items = await list_portfolios(username)
    target = next((item for item in items if item["id"] == portfolio_id), None)
    if not target:
        raise LookupError("가상 포트폴리오를 찾을 수 없습니다.")
    group = target.get("group")
    for item in items:
        if item["id"] != portfolio_id and not (group and item.get("group") == group):
            continue  # '세 가지 비교' 묶음은 함께 켜고 끕니다
        # 켜거나 끌 때마다 장중 매매 장부를 새로 시작합니다(run_id가 바뀌면 예전 장부는 쓰지 않음).
        await redis.delete(ledger_key(username, item["id"]))
        if enabled:
            item["managed"] = {"rotate": rotate, "since": datetime.now(KST).date().isoformat(), "run_id": uuid.uuid4().hex[:12]}
            item["open_ended"] = True
            item.setdefault("original_end_date", item["end_date"])
        else:
            item["managed"] = None
            item["open_ended"] = False
    await redis.set(_key(username), json.dumps(items, ensure_ascii=False))
    return target


async def set_rotate(username: str, portfolio_id: str, rotate: bool) -> dict[str, Any]:
    """'새 추천에서 빠지면 팔고 교체'만 켜거나 끕니다. 장부(run_id)는 그대로라 지금 보유·매매 기록이 이어집니다.
    끄면 매도 신호(고점 대비 하락·위험 지정·AI 점검·근거 약화 등)가 날 때만 팔고, 그 돈으로 최신 추천을 삽니다.
    '세 가지 비교' 묶음은 함께 바꿉니다."""
    items = await list_portfolios(username)
    target = next((item for item in items if item["id"] == portfolio_id), None)
    if not target or not target.get("managed"):
        raise LookupError("자동 운용 중인 가상 포트폴리오를 찾을 수 없습니다.")
    group = target.get("group")
    for item in items:
        if item.get("managed") and (item["id"] == portfolio_id or (group and item.get("group") == group)):
            item["managed"] = {**item["managed"], "rotate": rotate}
    await redis.set(_key(username), json.dumps(items, ensure_ascii=False))
    return target


def ledger_value(ledger: dict[str, Any], cost: float = COST) -> float:
    """장부의 지금 평가액(현금 + 보유 종목을 마지막 가격에 팔면 받을 금액)."""
    return float(ledger.get("cash") or 0) + sum(item["shares"] * item.get("last_price", item["buy_price"]) * (1 - cost / 2)
                                               for item in (ledger.get("held") or {}).values())


WEAK_SHADOW_RULE = "ma60_falling"


async def create_weak_shadows(username: str, rule: str = WEAK_SHADOW_RULE, suffix: str = " · 하락 추세 약세장") -> list[dict[str, Any]]:
    """그림자 포트폴리오(12-01): 판단 모듈 포트폴리오(A/B 원본)마다 지금 상태 그대로 복제해, 약세장 판단 방식만 rule로 바꿔 함께 운용.
    managed["ab"] = {date, value(나눈 때 평가액), pair(원본 id), role: "weak_shadow"} — 원본의 그 뒤 수익률과 비교합니다.
    이미 같은 rule의 그림자가 있는 원본은 건너뜁니다."""
    from .simulation import WEAK_RULES

    if rule not in WEAK_RULES:
        raise ValueError(f"알 수 없는 약세장 기준: {rule}")
    items = await list_portfolios(username)
    today = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    done = {(item.get("managed") or {}).get("ab", {}).get("pair") for item in items
            if (item.get("managed") or {}).get("ab", {}).get("role") == "weak_shadow" and item["managed"].get("weak_rule") == rule}
    shadows, ledgers, group_map = [], {}, {}
    for item in items:
        managed = item.get("managed")
        if not managed or (managed.get("ab") or {}).get("role") != "decision" or item["id"] in done:
            continue
        ledger = await get_json(ledger_key(username, item["id"]))
        if not ledger or ledger.get("run_id") != managed.get("run_id"):
            continue
        shadow_id, run_id = uuid.uuid4().hex[:12], uuid.uuid4().hex[:12]
        if item.get("group") and item["group"] not in group_map:
            group_map[item["group"]] = uuid.uuid4().hex[:8]
        shadow = json.loads(json.dumps(item, ensure_ascii=False))
        shadow.update(id=shadow_id, name=clean_name(f"{item.get('name') or default_name(item['market'], item['source'], date.fromisoformat(item['created_date']))}{suffix}"),
                      group=group_map.get(item.get("group")) if item.get("group") else None)
        shadow["managed"] = {**managed, "strategy": "decision", "weak_rule": rule, "run_id": run_id, "since": today[:10],
                             "ab": {"date": today, "value": round(ledger_value(ledger), 2), "pair": item["id"], "role": "weak_shadow"}}
        shadow_ledger = {**json.loads(json.dumps(ledger, ensure_ascii=False)), "run_id": run_id, "notices": [], "updated_at": None}
        shadow_ledger.pop("plan", None)
        shadows.append(shadow)
        ledgers[shadow_id] = shadow_ledger
    if not shadows:
        return []
    if len(items) + len(shadows) > MAX_PORTFOLIOS:
        raise ValueError(f"가상 포트폴리오는 {MAX_PORTFOLIOS}개까지입니다.")
    for shadow_id, ledger in ledgers.items():
        await redis.set(ledger_key(username, shadow_id), json.dumps(ledger, ensure_ascii=False))
    await redis.set(_key(username), json.dumps(items + shadows, ensure_ascii=False))
    return shadows


BLEND_SHADOW_SHARE, BLEND_SHADOW_COUNT = 0.5, 10


async def create_index_blend_shadows(username: str, market: str = "US", share: float = BLEND_SHADOW_SHARE, count: int = BLEND_SHADOW_COUNT,
                                     recommendations: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """지수 섞기 그림자(12-03, 사용자 선택: 미장 'S&P 50% + 단순 10종목'): 판단 모듈 원본마다 지금 평가액과 같은 돈으로
    지수(SPY)를 share만큼 계속 보유(팔지 않음)하고, 나머지는 최신 추천 최대 count종목을 같은 금액씩 사서 단순 방식으로 운용.
    처음 매수는 장이 열리면 그때 가격으로(장부는 서버가 만듦). managed["ab"]에 나눈 때·평가액·짝(원본)과 원본·단순 방식 쌍둥이의
    그때 평가액(peers)을 남겨, 같은 때부터 비교합니다. 운용 중인 다른 포트폴리오는 바꾸지 않습니다."""
    index_symbol, index_name = MARKET_GAUGES[market.upper()][0]
    recommendations = recommendations or await latest_recommendations(market)
    if not recommendations:
        raise ValueError("따라 살 추천이 없습니다. 오늘 추천 기록이 생긴 뒤 다시 하세요.")
    items = await list_portfolios(username)
    now = datetime.now(KST)
    by_id = {item["id"]: item for item in items}
    done = {((item.get("managed") or {}).get("ab") or {}).get("pair") for item in items
            if ((item.get("managed") or {}).get("ab") or {}).get("role") == "index_blend"}
    created = []
    for item in items:
        ab = (item.get("managed") or {}).get("ab") or {}
        if item["market"] != market.upper() or ab.get("role") != "decision" or item["id"] in done:
            continue
        ledger = await get_json(ledger_key(username, item["id"]))
        if not ledger or ledger.get("run_id") != item["managed"].get("run_id"):
            continue
        value = round(ledger_value(ledger), 2)
        peers = {item["id"]: value}
        twin = by_id.get(ab.get("pair"))
        if twin:
            twin_ledger = await get_json(ledger_key(username, twin["id"]))
            if twin_ledger:
                peers[twin["id"]] = round(ledger_value(twin_ledger), 2)
        stocks = [stock for stock in pick_recommendations(recommendations, item["source"], limit=count * 2) if stock["symbol"] != index_symbol][:count]
        if not stocks:
            continue
        picks = [{"symbol": index_symbol, "name": index_name, "weight": share, "fixed": True}] + [
            {"symbol": stock["symbol"], "name": stock["name"], "theme": stock.get("theme", ""), "weight": round((1 - share) / len(stocks), 6)}
            for stock in stocks]
        capital_krw = round(item.get("capital_krw", 0) * value / item["capital"]) if item.get("capital") else None
        shadow = {
            "id": uuid.uuid4().hex[:12], "market": item["market"], "currency": item["currency"], "source": item["source"],
            "name": clean_name(f"{item.get('name') or default_name(item['market'], item['source'], date.fromisoformat(item['created_date']))}"
                               f" · S&P {round(share * 100)}%+단순 {count}종목"),
            "created_at": now.strftime("%Y-%m-%d %H:%M"), "created_date": now.date().isoformat(), "end_date": item["end_date"],
            "capital_krw": capital_krw, "capital": value, "fx_at_create": item.get("fx_at_create"),
            "recommended_at": recommendations.get("generated_at"), "picks": picks, "group": None,
            "rules": {"sizing": "equal", "filtered": False, "auto_sell": True, "trail": TRAIL_DROP, "weak_market": False, "invest_fraction": 1.0},
            "excluded": [], "requested_count": count, "open_ended": True,
            "managed": {"rotate": False, "strategy": "simple", "index_share": share, "since": now.date().isoformat(), "run_id": uuid.uuid4().hex[:12],
                        "ab": {"date": now.strftime("%Y-%m-%d %H:%M"), "value": value, "pair": item["id"], "role": "index_blend", "peers": peers}},
        }
        created.append(shadow)
    if not created:
        return []
    if len(items) + len(created) > MAX_PORTFOLIOS:
        raise ValueError(f"가상 포트폴리오는 {MAX_PORTFOLIOS}개까지입니다.")
    await redis.set(_key(username), json.dumps(items + created, ensure_ascii=False))
    return created


PICKER_COUNT = 5


async def create_picker_shadows(username: str, market: str, count: int = PICKER_COUNT, snapshot: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """규칙으로 고르기 그림자(12-05, 사용자 선택): 판단 모듈 원본마다 지금 평가액과 같은 돈으로, AI 추천 대신 규칙 순위
    (app/picker.py — 국장 맞춘 근거 가중치, 미장 12개월 모멘텀) 상위 count종목을 같은 금액씩 사서 단순 방식으로 운용
    (검증 ⑧과 같은 방식: 고점 대비 하락으로 팔고 판 돈으로 그날 순위 다음 종목을 삼). 순위는 장이 끝난 뒤 하루 한 번 새로 매김."""
    from .picker import MARKET_PICKER, PICKERS, latest_snapshot

    kind = MARKET_PICKER.get(market.upper())
    if not kind:
        raise ValueError("이 시장에는 규칙으로 고르기가 없습니다.")
    snapshot = snapshot or await latest_snapshot(kind)
    if not snapshot or len(snapshot.get("items") or []) < count:
        raise ValueError("아직 규칙 순위 기록이 없습니다. 장이 끝나고 20분 뒤 서버가 만듭니다.")
    items = await list_portfolios(username)
    now = datetime.now(KST)
    by_id = {item["id"]: item for item in items}
    done = {((item.get("managed") or {}).get("ab") or {}).get("pair") for item in items
            if ((item.get("managed") or {}).get("ab") or {}).get("role") == "picker"}
    stocks = snapshot["items"][:count]
    created = []
    for item in items:
        ab = (item.get("managed") or {}).get("ab") or {}
        # 규칙 순위는 추천 방식(통합·AI·테마)과 상관없이 같으므로 시장마다 하나, '통합' 원본과 짝지음
        if item["market"] != market.upper() or ab.get("role") != "decision" or item.get("source") != "all" or item["id"] in done:
            continue
        ledger = await get_json(ledger_key(username, item["id"]))
        if not ledger or ledger.get("run_id") != item["managed"].get("run_id"):
            continue
        value = round(ledger_value(ledger), 2)
        peers = {item["id"]: value}
        twin = by_id.get(ab.get("pair"))
        if twin and (twin_ledger := await get_json(ledger_key(username, twin["id"]))):
            peers[twin["id"]] = round(ledger_value(twin_ledger), 2)
        capital_krw = round(item.get("capital_krw", 0) * value / item["capital"]) if item.get("capital") else None
        created.append({
            "id": uuid.uuid4().hex[:12], "market": item["market"], "currency": item["currency"], "source": "ai",
            "name": clean_name(f"{'국장' if item['market'] == 'KR' else '미장'} 규칙으로 고르기 · {PICKERS[kind]['short']} {count}종목"),
            "created_at": now.strftime("%Y-%m-%d %H:%M"), "created_date": now.date().isoformat(), "end_date": item["end_date"],
            "capital_krw": capital_krw, "capital": value, "fx_at_create": item.get("fx_at_create"),
            "recommended_at": snapshot.get("generated_at"), "group": None,
            "picks": [{"symbol": stock["symbol"], "name": stock["name"], "theme": stock.get("theme", ""), "weight": round(1 / count, 6)} for stock in stocks],
            "rules": {"sizing": "equal", "filtered": False, "auto_sell": True, "trail": TRAIL_DROP, "weak_market": False, "invest_fraction": 1.0},
            "excluded": [], "requested_count": count, "open_ended": True,
            "managed": {"rotate": False, "strategy": "simple", "picker": kind, "since": now.date().isoformat(), "run_id": uuid.uuid4().hex[:12],
                        "ab": {"date": now.strftime("%Y-%m-%d %H:%M"), "value": value, "pair": item["id"], "role": "picker", "peers": peers,
                               "original_source": item["source"]}},
        })
    if not created:
        return []
    if len(items) + len(created) > MAX_PORTFOLIOS:
        raise ValueError(f"가상 포트폴리오는 {MAX_PORTFOLIOS}개까지입니다.")
    await redis.set(_key(username), json.dumps(items + created, ensure_ascii=False))
    return created


ROTATION_EVERY, ROTATION_COUNT = 63, 10


async def create_rotation_shadows(username: str, market: str = "KR", every: int = ROTATION_EVERY, count: int = ROTATION_COUNT,
                                  recommendations: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """정기 통째 교체 그림자(12-03, 사용자 선택: 국장 '석 달마다 상위 10종목 통째 교체'): 판단 모듈 원본마다 지금 평가액과 같은 돈으로
    최신 추천 최대 count종목을 같은 금액씩 사서, 고점 대비로는 팔지 않고(trail 1.0) every거래일마다 그때 추천 상위 count종목으로
    통째로 바꿉니다(빠진 종목은 팔고 새 종목을 삼, rotate). 그 사이 새 추천은 보지 않습니다(visible_history). 비상 정지·분할 대응은 같음."""
    recommendations = recommendations or await latest_recommendations(market, any_day=True)
    if not recommendations:
        raise ValueError("따라 살 추천이 없습니다. 오늘 추천 기록이 생긴 뒤 다시 하세요.")
    items = await list_portfolios(username)
    now = datetime.now(KST)
    by_id = {item["id"]: item for item in items}
    done = {((item.get("managed") or {}).get("ab") or {}).get("pair") for item in items
            if ((item.get("managed") or {}).get("ab") or {}).get("role") == "rotation"}
    created = []
    for item in items:
        ab = (item.get("managed") or {}).get("ab") or {}
        if item["market"] != market.upper() or ab.get("role") != "decision" or item["id"] in done:
            continue
        ledger = await get_json(ledger_key(username, item["id"]))
        if not ledger or ledger.get("run_id") != item["managed"].get("run_id"):
            continue
        value = round(ledger_value(ledger), 2)
        peers = {item["id"]: value}
        twin = by_id.get(ab.get("pair"))
        if twin and (twin_ledger := await get_json(ledger_key(username, twin["id"]))):
            peers[twin["id"]] = round(ledger_value(twin_ledger), 2)
        stocks = pick_recommendations(recommendations, item["source"], limit=count)[:count]
        if not stocks:
            continue
        picks = [{"symbol": stock["symbol"], "name": stock["name"], "theme": stock.get("theme", ""), "weight": round(1 / len(stocks), 6)}
                 for stock in stocks]
        capital_krw = round(item.get("capital_krw", 0) * value / item["capital"]) if item.get("capital") else None
        created.append({
            "id": uuid.uuid4().hex[:12], "market": item["market"], "currency": item["currency"], "source": item["source"],
            "name": clean_name(f"{item.get('name') or default_name(item['market'], item['source'], date.fromisoformat(item['created_date']))}"
                               f" · 석 달마다 {count}종목 교체"),
            "created_at": now.strftime("%Y-%m-%d %H:%M"), "created_date": now.date().isoformat(), "end_date": item["end_date"],
            "capital_krw": capital_krw, "capital": value, "fx_at_create": item.get("fx_at_create"),
            "recommended_at": recommendations.get("generated_at"), "picks": picks, "group": None,
            "rules": {"sizing": "equal", "filtered": False, "auto_sell": True, "trail": 1.0, "weak_market": False, "invest_fraction": 1.0},
            "excluded": [], "requested_count": count, "open_ended": True,
            "managed": {"rotate": True, "strategy": "simple", "trail": 1.0, "rotate_every": every, "since": now.date().isoformat(),
                        "run_id": uuid.uuid4().hex[:12],
                        "ab": {"date": now.strftime("%Y-%m-%d %H:%M"), "value": value, "pair": item["id"], "role": "rotation", "peers": peers}},
        })
    if not created:
        return []
    if len(items) + len(created) > MAX_PORTFOLIOS:
        raise ValueError(f"가상 포트폴리오는 {MAX_PORTFOLIOS}개까지입니다.")
    await redis.set(_key(username), json.dumps(items + created, ensure_ascii=False))
    return created


async def create_ab_twins(username: str, suffix: str = " · 단순 방식") -> list[dict[str, Any]]:
    """A/B 비교(11-29): 자동 운용 포트폴리오마다 지금 상태(보유·현금·기록) 그대로 복제한 '단순 방식' 쌍둥이를 만듭니다.
    원본은 판단 모듈, 쌍둥이는 고점 대비 하락으로만 팔기. 둘 다 managed["ab"]에 나눈 날·그때 평가액·짝을 남겨 그 뒤 수익률을 비교합니다.
    이미 나눈 포트폴리오는 건너뜁니다."""
    items = await list_portfolios(username)
    today = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    twins, ledgers = [], {}
    group_map: dict[str, str] = {}
    for item in items:
        managed = item.get("managed")
        if not managed or managed.get("ab") or managed.get("strategy") == "simple":
            continue
        ledger = await get_json(ledger_key(username, item["id"]))
        if not ledger or ledger.get("run_id") != managed.get("run_id"):
            continue  # 장부가 아직 없으면(처음 계산 전) 나누지 않음
        value = round(ledger_value(ledger), 2)
        twin_id = uuid.uuid4().hex[:12]
        run_id = uuid.uuid4().hex[:12]
        if item.get("group") and item["group"] not in group_map:
            group_map[item["group"]] = uuid.uuid4().hex[:8]
        twin = json.loads(json.dumps(item, ensure_ascii=False))
        twin.update(id=twin_id, name=clean_name(f"{item.get('name') or default_name(item['market'], item['source'], date.fromisoformat(item['created_date']))}{suffix}"),
                    group=group_map.get(item.get("group")) if item.get("group") else None)
        twin["managed"] = {**managed, "strategy": "simple", "run_id": run_id, "since": today[:10],
                           "ab": {"date": today, "value": value, "pair": item["id"], "role": "simple"}}
        managed["ab"] = {"date": today, "value": value, "pair": twin_id, "role": "decision"}
        twin_ledger = {**json.loads(json.dumps(ledger, ensure_ascii=False)), "run_id": run_id, "notices": [], "updated_at": None}
        twin_ledger.pop("plan", None)  # 예약은 단순 방식 기준으로 다시 만듦
        twins.append(twin)
        ledgers[twin_id] = twin_ledger
    if not twins:
        return []
    if len(items) + len(twins) > MAX_PORTFOLIOS:
        raise ValueError(f"가상 포트폴리오는 {MAX_PORTFOLIOS}개까지입니다.")
    for twin_id, ledger in ledgers.items():
        await redis.set(ledger_key(username, twin_id), json.dumps(ledger, ensure_ascii=False))
    await redis.set(_key(username), json.dumps(items + twins, ensure_ascii=False))
    return twins


async def delete_portfolio(username: str, portfolio_id: str) -> None:
    items = [item for item in await list_portfolios(username) if item["id"] != portfolio_id]
    await redis.set(_key(username), json.dumps(items, ensure_ascii=False))
    await redis.delete(ledger_key(username, portfolio_id))


async def _recent_candles(api: TossApiClient, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
    key = f"vp:candles:v1:{symbol}:{start}:{end}"
    cached = await get_json(key)
    if cached is not None:
        return cached
    candles = await fetch_daily_candles(api, symbol, date.fromisoformat(start), date.fromisoformat(end))
    slim = [{"date": candle["date"], "open": candle.get("open"), "close": candle["close"]} for candle in candles if candle.get("close")]
    await set_json(key, slim, PRICE_TTL)
    return slim


def evaluate(portfolio: dict[str, Any], prices: dict[str, list[dict[str, Any]]], index_candles: list[dict[str, Any]],
             today: str, cost: float = COST, now: datetime | None = None) -> dict[str, Any]:
    """가상 포트폴리오 평가. 매수는 만든 날 다음 거래일 시가, 평가는 종료일까지의 가격. 지금 팔면 받을 금액(매도 비용 차감)으로 셉니다.

    - 종목별 비중(weight)이 있으면 그 비율로, 없으면(예전 포트폴리오) 같은 금액으로 삽니다.
    - auto_sell이면 매도 신호(고점 대비 −10%)가 난 날 종가에 판 것으로 치고, 그 뒤에는 현금으로 둡니다.
    - 아직 들고 있는 종목마다 매도 신호(app/exit_signals.py)를 붙입니다.
    - 장중에는 일봉의 오늘 봉이 현재가라 그 시점 가격으로 평가하고(live), 종료일 장이 끝난 뒤에만 "종료"로 봅니다.
    """
    now = now or datetime.fromisoformat(f"{today}T23:59").replace(tzinfo=KST)
    created, end = portfolio["created_date"], portfolio["end_date"]
    capital = portfolio["capital"]
    rules = portfolio.get("rules") or {}
    auto_sell = bool(rules.get("auto_sell"))
    trail = rules.get("trail") or TRAIL_DROP
    picks = portfolio["picks"]

    def window(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [candle for candle in candles if created < candle["date"] <= end]

    holdings, cash = [], float(capital)
    for pick in picks:
        rows = window(prices.get(pick["symbol"], []))
        if not rows:
            holdings.append({**pick, "status": "pending"})
            continue
        budget = capital * pick.get("weight", 1 / len(picks))
        buy = rows[0].get("open") or rows[0]["close"]
        shares = math.floor(budget / (buy * (1 + cost / 2)))
        paid = shares * buy * (1 + cost / 2)
        cash -= paid
        sold_index = None
        if auto_sell and shares:
            _, sold_index, _ = exit_path_return(buy, [candle["close"] for candle in rows], None, trail, TRAIL_ARM)
        last_row = rows[sold_index] if sold_index is not None else rows[-1]
        last = last_row["close"]
        value = shares * last * (1 - cost / 2)
        holding = {**pick, "status": ("sold" if sold_index is not None else "bought") if shares else "too_expensive",
                   "buy_date": rows[0]["date"], "buy_price": buy, "shares": shares, "last_price": last,
                   "last_date": last_row["date"], "cost": round(paid, 2), "value": round(value, 2),
                   "profit": round(value - paid, 2), "return": round(value / paid - 1, 4) if paid else None}
        if sold_index is not None:
            holding.update(sold_date=last_row["date"], sold_price=last, exit_reason="고점 대비 하락")
        elif shares:
            history = [candle for candle in prices.get(pick["symbol"], []) if candle["date"] <= end]
            holding["signal"] = exit_signals(history, buy, rows[0]["date"])
        holdings.append(holding)
    owned = [holding for holding in holdings if holding.get("status") in {"bought", "sold"}]
    if not owned:
        return {**portfolio, "status": "pending", "holdings": holdings, "series": [],
                "message": f"{created} 다음 거래일 시가에 사는 것으로 칩니다. 장이 열리면 반영됩니다."}

    # 날짜별 평가액(종가, 매도 비용 차감). 판 종목은 판 날부터 그 금액으로 고정합니다.
    days = sorted({candle["date"] for holding in owned for candle in window(prices[holding["symbol"]])})
    by_symbol = {holding["symbol"]: {candle["date"]: candle["close"] for candle in window(prices[holding["symbol"]])} for holding in owned}
    index_rows = window(index_candles)
    index_entry = (index_rows[0].get("open") or index_rows[0]["close"]) if index_rows else None
    index_by_date = {candle["date"]: candle["close"] for candle in index_rows}
    series, index_last, last_close = [], None, {}
    for day in days:
        total = cash
        for holding in owned:
            symbol = holding["symbol"]
            if holding["status"] == "sold" and day >= holding["sold_date"]:
                total += holding["value"]
                continue
            if day in by_symbol[symbol]:
                last_close[symbol] = by_symbol[symbol][day]
            total += holding["shares"] * last_close.get(symbol, holding["buy_price"]) * (1 - cost / 2)
        index_last = index_by_date.get(day, index_last)
        series.append({"date": day, "value": round(total, 2),
                       "index_value": round(capital * index_last / index_entry, 2) if index_entry and index_last else None})
    value = series[-1]["value"]
    finished = now >= session_close(portfolio["market"], end)
    live = not finished and now < session_close(portfolio["market"], days[-1])  # 마지막 봉의 장이 아직 진행 중
    signal_counts = {level: sum(1 for holding in owned if (holding.get("signal") or {}).get("level") == level) for level in ("sell", "watch")}
    return {
        **portfolio, "status": "finished" if finished else "active", "live": live, "holdings": holdings, "series": series,
        "cash_left": round(cash, 2), "value": value, "profit": round(value - capital, 2), "return": round(value / capital - 1, 4),
        "index_value": series[-1]["index_value"],
        "index_return": round(series[-1]["index_value"] / capital - 1, 4) if series[-1]["index_value"] else None,
        "as_of": days[-1], "signal_counts": signal_counts,
        "sold_count": sum(1 for holding in owned if holding["status"] == "sold"),
    }


# --- 세 방식 비교 요약(12-03, 성과 발표용) ------------------------------------------------------
METHOD_LABELS = {"decision": "판단 모듈(60일선 약세장)", "simple": "단순 방식", "shadow": "판단 모듈(하락 추세 약세장)",
                 "blend": f"S&P {round(BLEND_SHADOW_SHARE * 100)}% + 단순 {BLEND_SHADOW_COUNT}종목",
                 "rotation": f"석 달({ROTATION_EVERY}거래일)마다 {ROTATION_COUNT}종목 통째 교체",
                 "picker": f"규칙으로 고르기 {PICKER_COUNT}종목(국장 맞춘 근거 가중치 · 미장 12개월 모멘텀)", "index": "지수 그대로 보유"}


def _closed_before(market: str, day: str, since: str) -> bool:
    """그 장 날짜(day)의 종가가 나눈 때(since, 한국 시간) 전에 나왔는지. 국장은 그날 15:40, 미장은 다음 날 아침에 마감."""
    return session_close(market, day).strftime("%Y-%m-%d %H:%M") <= since


def _since_stats(item: dict[str, Any], since: str, base_value: float) -> dict[str, Any]:
    """나눈 때(since 'YYYY-MM-DD HH:MM', 그때 평가액 base_value)부터 지금까지: 수익률·최대 낙폭·매매 수·현금 비중."""
    points = [point for point in item.get("series") or [] if not _closed_before(item["market"], point["date"], since)]
    values = [base_value] + [point["value"] for point in points] + ([item["value"]] if item.get("value") is not None else [])
    peak, worst = base_value, 0.0
    for value in values:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1 if peak else 0.0)
    trades = [trade for trade in item.get("trades") or [] if (trade.get("time") or trade.get("date") or "")[:16] >= since]
    value = item.get("value")
    return {"since": since, "return": round(value / base_value - 1, 4) if value is not None and base_value else None,
            "max_drawdown": round(worst, 4), "trades": len(trades),
            "cash_ratio": round((item.get("cash_left") or 0) / value, 3) if value else None,
            "value": value, "base_value": base_value}


def _index_since(item: dict[str, Any], since: str) -> float | None:
    """나눈 날 직전 종가 기준 지수 수익률(포트폴리오 평가 series의 index_value)."""
    points = [point for point in item.get("series") or [] if point.get("index_value")]
    before = [point for point in points if _closed_before(item["market"], point["date"], since)]
    if not before or not points:
        return None
    return round(points[-1]["index_value"] / before[-1]["index_value"] - 1, 4)


def method_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """판단 모듈(원본)마다 짝인 단순 방식(A/B)·하락 추세 그림자·지수를 나눈 때부터 한 줄씩 비교합니다.
    단순 방식·지수는 A/B를 나눈 때부터, 그림자는 그림자를 나눈 때부터(그 비교용으로 원본도 같은 때부터 한 줄 더).
    시장별 합계(포트폴리오 평가액 합)도 붙입니다. 장부 값은 읽기만 합니다."""
    by_id = {item["id"]: item for item in items}
    role = lambda item: ((item.get("managed") or {}).get("ab") or {}).get("role")  # noqa: E731
    groups = []
    for item in items:
        ab = (item.get("managed") or {}).get("ab") or {}
        if role(item) != "decision" or ab.get("pair") not in by_id:
            continue
        twin = by_id[ab["pair"]]
        shadow = next((other for other in items if role(other) == "weak_shadow" and other["managed"]["ab"].get("pair") == item["id"]), None)
        since = ab["date"]
        index_return = _index_since(item, since)
        rows = [{"key": "decision", "block": "ab", **_since_stats(item, since, ab["value"])},
                {"key": "simple", "block": "ab", **_since_stats(twin, since, twin["managed"]["ab"]["value"])},
                {"key": "index", "block": "ab", "since": since, "return": index_return}]
        if shadow:
            shadow_ab = shadow["managed"]["ab"]
            rows += [{"key": "decision", "block": "weak", **_since_stats(item, shadow_ab["date"], shadow_ab["value"])},
                     {"key": "shadow", "block": "weak", **_since_stats(shadow, shadow_ab["date"], shadow_ab["value"])},
                     {"key": "index", "block": "weak", "since": shadow_ab["date"], "return": _index_since(item, shadow_ab["date"])}]
        for shadow_role, block in (("index_blend", "blend"), ("rotation", "rotation"), ("picker", "picker")):
            other = next((candidate for candidate in items if role(candidate) == shadow_role and candidate["managed"]["ab"].get("pair") == item["id"]), None)
            if not other:
                continue
            other_ab = other["managed"]["ab"]
            peers = other_ab.get("peers") or {}
            rows += [{"key": "decision", "block": block, **_since_stats(item, other_ab["date"], peers.get(item["id"], other_ab["value"]))}]
            if twin["id"] in peers:
                rows += [{"key": "simple", "block": block, **_since_stats(twin, other_ab["date"], peers[twin["id"]])}]
            rows += [{"key": block, "block": block, **_since_stats(other, other_ab["date"], other_ab["value"])},
                     {"key": "index", "block": block, "since": other_ab["date"], "return": _index_since(item, other_ab["date"])}]
        for row in rows:
            row["label"] = METHOD_LABELS[row["key"]]
            pair_index = next((other["return"] for other in rows if other["key"] == "index" and other["block"] == row["block"]), None)
            row["excess"] = (round(row["return"] - pair_index, 4) if row.get("return") is not None and pair_index is not None and row["key"] != "index" else None)
        groups.append({"market": item["market"], "source": item.get("source"), "name": item.get("name"), "rows": rows})
    totals = []
    for market in sorted({group["market"] for group in groups}):
        market_groups = [group for group in groups if group["market"] == market]
        for block in ("ab", "weak", "blend", "rotation", "picker"):
            for key in ("decision", "simple", "shadow", "blend", "rotation", "picker"):
                picked = [row for group in market_groups for row in group["rows"] if row["key"] == key and row["block"] == block]
                if not picked or len(picked) != len(market_groups) or any(row.get("value") is None for row in picked):
                    continue
                value, base = sum(row["value"] for row in picked), sum(row["base_value"] for row in picked)
                totals.append({"market": market, "key": key, "label": METHOD_LABELS[key], "block": block, "since": picked[0]["since"],
                               "return": round(value / base - 1, 4) if base else None, "trades": sum(row["trades"] for row in picked),
                               "cash_ratio": round(sum(row["cash_ratio"] * row["value"] for row in picked) / value, 3) if value else None})
    return {"groups": groups, "totals": totals}


def ledger_key(username: str, portfolio_id: str) -> str:
    """자동 운용 장중 매매 장부(app/managed_live.py가 장중 5분마다 갱신)."""
    return f"vp:ledger:v1:{username}:{portfolio_id}"


def managed_weak_rule(portfolio: dict[str, Any]) -> str | None:
    """이 포트폴리오만 쓰는 약세장 판단 방식(simulation.WEAK_RULES). None이면 운용 기본(simulation.WEAK_RULE)."""
    return (portfolio.get("managed") or {}).get("weak_rule")


def managed_plan_key(portfolio: dict[str, Any]) -> str:
    """예약 서명에 넣는 운용 방식(방식 + 약세장 기준). 바뀌면 예약을 다시 만듦."""
    rule = managed_weak_rule(portfolio)
    return managed_strategy(portfolio) + (f"+weak={rule}" if rule else "")


def managed_strategy(portfolio: dict[str, Any]) -> str:
    """자동 운용 방식: "decision" = 판단 모듈(시장·추천·AI 점검), "simple" = 고점 대비 하락으로만 팔기(11-29 A/B 비교용 쌍둥이)."""
    return (portfolio.get("managed") or {}).get("strategy") or "decision"


def managed_params(portfolio: dict[str, Any]) -> tuple[float, bool]:
    """자동 운용의 (고점 대비 매도 기준, 새 추천 교체). 매도 기준은 시장별(MANAGED_TRAIL: 국장 12%·미장 10%)."""
    managed = portfolio.get("managed") or {}
    if managed.get("trail") is not None:  # 포트폴리오만의 기준(예: 정기 통째 교체 그림자는 1.0 = 고점 대비로 팔지 않음)
        return float(managed["trail"]), bool(managed.get("rotate"))
    trail = MANAGED_TRAIL.get(portfolio["market"].upper(), (portfolio.get("rules") or {}).get("trail") or TRAIL_DROP)
    return trail, bool(managed.get("rotate"))


def _trading_days_after(market: str, start: str, end: str) -> int:
    """start(날짜) 다음 날부터 end(날짜)까지 장이 열린 날 수."""
    from .market_calendar import is_trading_day

    first, last = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    return sum(1 for offset in range(1, (last - first).days + 1) if is_trading_day(market, first + timedelta(days=offset)))


def rotation_due(portfolio: dict[str, Any], ledger: dict[str, Any], now_text: str) -> bool:
    """정기 통째 교체(managed.rotate_every 거래일마다)에서 이번에 새 추천을 볼 때인지."""
    managed = portfolio.get("managed") or {}
    every = managed.get("rotate_every")
    if not every:
        return True
    since = ledger.get("rotated_at") or (managed.get("ab") or {}).get("date") or f"{managed.get('since')} 00:00"
    return _trading_days_after(portfolio["market"], since, now_text) >= every


def visible_history(portfolio: dict[str, Any], ledger: dict[str, Any], history: list[dict[str, Any]], now_text: str) -> list[dict[str, Any]]:
    """정기 통째 교체 포트폴리오는 교체할 때가 아니면 지난 교체 때까지의 추천만 봅니다(그 사이 새 추천으로 사고팔지 않게)."""
    if rotation_due(portfolio, ledger, now_text):
        return history
    managed = portfolio.get("managed") or {}
    since = ledger.get("rotated_at") or (managed.get("ab") or {}).get("date") or f"{managed.get('since')} 00:00"
    return [snapshot for snapshot in history if (snapshot.get("generated_at") or f"{snapshot['date']} 23:59") <= since]


async def replay_managed(fetch, portfolio: dict[str, Any], prices: dict[str, list[dict[str, Any]]], index_symbol: str,
                         history: list[dict[str, Any]], last_day: str, decide: bool | None = None) -> dict[str, Any] | None:
    """일봉으로 다시 계산(새로 살 종목의 가격이 필요하면 fetch(symbols)로 받아 prices에 넣고 다시). 실패하면 None.
    decide=False면 판단 모듈 없이(매도 신호 고점 대비 −10%·교체만) — 비교용."""
    trail, rotate = managed_params(portfolio)
    decide = managed_strategy(portfolio) != "simple" if decide is None else decide
    for _ in range(30):
        run = simulate_managed(portfolio, prices, prices.get(index_symbol, []), history, last_day, COST, trail, TRAIL_ARM, rotate, decide=decide,
                               rotate_every=(portfolio.get("managed") or {}).get("rotate_every"))
        if not run.get("missing"):
            return run
        prices.update(await fetch(run["missing"]))
    logger.warning("managed portfolio %s: too many price rounds", portfolio["id"])
    return None


COMPARE_TTL = 30 * 60


async def compare_variants(fetch, portfolio: dict[str, Any], prices: dict[str, list[dict[str, Any]]], index_symbol: str,
                           history: list[dict[str, Any]], last_day: str, actual: dict[str, Any]) -> dict[str, Any]:
    """같은 출발점(만든 날·처음 종목)에서 규칙만 바꿨다면: 판단 모듈(실제 장부) · 매도 신호만 · 그대로 보유 · 지수.
    비교 대상은 일봉으로 다시 계산합니다(30분 캐시)."""
    key = f"vp:compare:v1:{portfolio['id']}:{(portfolio.get('managed') or {}).get('run_id')}:{last_day}"
    cached = await get_json(key)
    if cached is None:
        signals = await replay_managed(fetch, portfolio, prices, index_symbol, history, last_day, decide=False)
        signals_value = (signals["series"][-1]["value"] if signals and signals.get("series") else None)
        plain = {key_: value for key_, value in portfolio.items() if key_ not in {"managed", "open_ended"}}
        hold = evaluate({**plain, "end_date": last_day, "rules": {**(portfolio.get("rules") or {}), "auto_sell": False}},
                        prices, prices.get(index_symbol, []), last_day)
        capital = portfolio["capital"]
        cached = {"signals_only": round(signals_value / capital - 1, 4) if signals_value else None,
                  "hold": hold.get("return"), "as_of": last_day}
        await set_json(key, cached, COMPARE_TTL)
    return {"decision": actual.get("return"), **cached, "index": actual.get("index_return")}


def evaluate_managed(portfolio: dict[str, Any], prices: dict[str, list[dict[str, Any]]], index_candles: list[dict[str, Any]],
                     snapshots: list[dict[str, Any]], end: str, cost: float = COST, now: datetime | None = None,
                     ledger: dict[str, Any] | None = None) -> dict[str, Any]:
    """자동 운용 포트폴리오 평가(app/managed.py). 결과 모양은 evaluate와 같고 매매 내역(trades)이 더 붙습니다.
    장중 매매 장부(ledger)가 있으면 그것으로, 없으면 일봉으로 다시 계산합니다. prices에 없는 종목이 필요하면 {"missing": [...]}."""
    if ledger is not None:
        run = book_view(ledger, cost, prices, end)
    else:
        trail, rotate = managed_params(portfolio)
        run = simulate_managed(portfolio, prices, index_candles, snapshots, end, cost, trail, TRAIL_ARM, rotate,
                               decide=managed_strategy(portfolio) != "simple", rotate_every=(portfolio.get("managed") or {}).get("rotate_every"))
        if run.get("missing"):
            return run
    capital = portfolio["capital"]
    if not run["series"]:
        message = ("장이 열려 있으면 서버가 5분 안에 지금 가격으로 삽니다. 장이 닫혀 있으면 다음 장이 열릴 때 삽니다."
                   if portfolio.get("open_ended") else f"{portfolio['created_date']} 다음 거래일 시가에 사는 것으로 칩니다. 장이 열리면 반영됩니다.")
        return {**portfolio, "status": "pending", "holdings": [{**pick, "status": "pending"} for pick in portfolio["picks"]], "series": [],
                "trades": [], "message": message}
    holdings = run["holdings"]
    trail, _ = managed_params(portfolio)
    for holding in holdings:
        history = [candle for candle in prices.get(holding["symbol"], []) if candle["date"] <= end]
        holding["signal"] = exit_signals(history, holding["buy_price"], holding["buy_date"], trail=trail)
    rows = [candle for candle in index_candles if portfolio["created_date"] < candle["date"] <= end]
    index_entry = (rows[0].get("open") or rows[0]["close"]) if rows else None
    index_by_date, index_last, series = {candle["date"]: candle["close"] for candle in rows}, None, []
    for point in run["series"]:
        index_last = index_by_date.get(point["date"], index_last)
        series.append({**point, "index_value": round(capital * index_last / index_entry, 2) if index_entry and index_last else None})
    value, days = series[-1]["value"], [point["date"] for point in series]
    now = now or datetime.now(KST)
    finished = not portfolio.get("open_ended") and now >= session_close(portfolio["market"], portfolio["end_date"])
    live = not finished and now < session_close(portfolio["market"], days[-1])
    signal_counts = {level: sum(1 for holding in holdings if holding["signal"].get("level") == level) for level in ("sell", "watch")}
    return {
        **portfolio, "status": "finished" if finished else "active", "live": live, "holdings": holdings + run["closed"],
        "series": series, "trades": run["trades"], "cash_left": run["cash"], "waiting_cash": run["pending_cash"],
        "reserve_cash": run.get("reserve_cash", 0), "plan": run.get("plan"), "trail": trail,
        "halted": run.get("halted", False), "notices": run.get("notices", []), "peak_value": run.get("peak_value"),
        "value": value, "profit": round(value - capital, 2), "return": round(value / capital - 1, 4),
        "index_value": series[-1]["index_value"],
        "index_return": round(series[-1]["index_value"] / capital - 1, 4) if series[-1]["index_value"] else None,
        "as_of": days[-1], "signal_counts": signal_counts, "sold_count": len(run["closed"]), "used_snapshot": run["used_snapshot"],
        "intraday": ledger is not None, "ledger_updated_at": (ledger or {}).get("updated_at"),
    }


async def evaluate_portfolios(api: TossApiClient, username: str) -> list[dict[str, Any]]:
    items = await list_portfolios(username)
    today = datetime.now(KST).date()
    results = []
    semaphore = asyncio.Semaphore(2)
    history_cache: dict[str, list[dict[str, Any]]] = {}

    async def candles(symbol: str, start: str, end: str) -> tuple[str, list[dict[str, Any]]]:
        async with semaphore:
            try:
                return symbol, await _recent_candles(api, symbol, start, end)
            except Exception:
                logger.exception("virtual price failed: %s", symbol)
                return symbol, []

    for portfolio in reversed(items):
        if not portfolio.get("name"):
            portfolio = {**portfolio, "name": default_name(portfolio["market"], portfolio["source"], date.fromisoformat(portfolio["created_date"]))}
        end = today if portfolio.get("open_ended") else min(date.fromisoformat(portfolio["end_date"]) + timedelta(days=1), today)
        # 매도 신호(20일 평균선·RSI)를 계산하려고 산 날보다 60일 앞부터 받습니다.
        # 자동 운용은 시장 약세(지수 60거래일 평균선)도 보므로 120일 앞부터.
        lookback = MANAGED_LOOKBACK_DAYS if portfolio.get("managed") else 60
        start = (date.fromisoformat(portfolio["created_date"]) - timedelta(days=lookback)).isoformat()
        index_symbol, index_name = MARKET_GAUGES[portfolio["market"]][0]
        pairs = await asyncio.gather(*(candles(pick["symbol"], start, end.isoformat()) for pick in portfolio["picks"]),
                                     candles(index_symbol, start, end.isoformat()))
        prices = dict(pairs)
        if portfolio.get("managed"):
            market = portfolio["market"].lower()
            if market not in history_cache:
                history_cache[market] = await get_json(f"rec:history:v1:{market}") or []
            last_day = end.isoformat() if portfolio.get("open_ended") else min(portfolio["end_date"], today.isoformat())

            async def fetch(symbols: list[str], start: str = start, end: date = end) -> dict[str, list[dict[str, Any]]]:
                return dict(await asyncio.gather(*(candles(symbol, start, end.isoformat()) for symbol in symbols)))

            ledger = await get_json(ledger_key(username, portfolio["id"]))
            if ledger and ledger.get("run_id") == portfolio["managed"].get("run_id"):
                # 장중 매매 장부: 지금 가진 종목의 가격만 더 받으면 됩니다.
                prices.update(await fetch([symbol for symbol in (ledger.get("held") or {}) if symbol not in prices]))
                result = evaluate_managed(portfolio, prices, prices.get(index_symbol, []), [], last_day, ledger=ledger)
            else:
                run_ok = await replay_managed(fetch, portfolio, prices, index_symbol, history_cache[market], last_day)
                result = (evaluate_managed(portfolio, prices, prices.get(index_symbol, []), history_cache[market], last_day)
                          if run_ok else {**portfolio, "status": "pending", "holdings": [], "series": [], "trades": [],
                                          "message": "가격을 불러오지 못했습니다. 잠시 뒤 다시 보세요."})
            if result.get("status") != "pending":
                try:
                    result["comparison"] = await compare_variants(fetch, portfolio, prices, index_symbol, history_cache[market], last_day, result)
                except Exception:
                    logger.exception("managed comparison failed: %s", portfolio["id"])
        else:
            result = evaluate(portfolio, prices, prices.get(index_symbol, []), today.isoformat(), now=datetime.now(KST))
        results.append({**result, "index_name": index_name})
    return results
