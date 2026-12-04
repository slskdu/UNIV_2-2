"""자동 운용 장중 확인 루프: 장이 열려 있는 동안 5분마다 자동 운용 포트폴리오를 확인해 사고팝니다(가상, 실제 주문 없음).

- 처음 볼 때(또는 자동 운용을 다시 켰을 때) 마지막으로 끝난 장까지를 일봉으로 다시 계산해 장부(ledger)를 만들고, 그 뒤로 장중에 이어 갑니다.
- 사고팔 때는 판단 모듈(app/decision.py)을 씁니다. 확인할 때마다 시장마다 한 번 판단 자료를 만듭니다.
  시장 약세(대표 지수 60일 평균선 아래), 분야 흐름(insight:sector-flow), 종목의 최근 가격 흐름,
  AI 점검(하루 한 번, 그날 첫 확인 때 보유 종목 전체를 AI가 hold/sell로 점검)이 들어갑니다.
- 현재가는 일봉의 오늘 봉(장중에는 지금 가격)으로 봅니다. 오늘 봉이 없으면(휴장일) 거래하지 않습니다.
- 서버 부담: 자동 운용 포트폴리오가 가진 종목, 최근 추천 후보, 대표 지수만 종목마다 일봉 한 번(5분 캐시 공유)씩 받습니다.
  AI는 시장마다 하루 한 번만 부릅니다.
- 자동 운용을 끄거나 다시 켜면(run_id가 바뀜) 예전 장부는 버리고 새로 시작합니다.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import notify
from .briefing import KST, MARKET_GAUGES
from .decision import RISK_KINDS, Context, ai_review, live_rules, metrics, snapshot_info
from .exit_signals import TRAIL_ARM
from .managed import (
    check_prices,
    execute_plan,
    live_tick,
    needed_symbols,
    next_session_day,
    plan_orders,
    plan_signature,
    snapshot_id,
    usable_snapshots,
)
from .redis_client import get_json, redis, set_json
from .market_calendar import close_time, is_trading_day, previous_trading_day
from .simulation import COST, market_is_weak
from .stock_memory import events_from_history, events_from_review, events_from_trades, grade_market, history_lines, safe_remember
from .toss_api import TossApiClient, TossMaintenanceError
from .virtual import (
    MANAGED_LOOKBACK_DAYS,
    _recent_candles,
    ledger_key,
    list_portfolios,
    managed_params,
    managed_plan_key,
    managed_strategy,
    managed_weak_rule,
    rotation_due,
    visible_history,
    replay_managed,
    session_close,
)

logger = logging.getLogger(__name__)

TICK_SECONDS = 5 * 60
NEW_YORK = ZoneInfo("America/New_York")
SESSIONS = {"KR": (KST, time(9, 0), time(15, 30)), "US": (NEW_YORK, time(9, 30), time(16, 0))}
REVIEW_TTL = 3 * 24 * 3600
HALT_DRAWDOWN = 0.15  # 비상 정지: 포트폴리오 평가액이 최고점 대비 이만큼 빠지면 새 매수 정지(−10% 안으로 회복하면 다시)


def market_session(market: str, now: datetime) -> tuple[bool, str]:
    """(지금 정규장이 열려 있는지, 그 시장 기준 오늘 날짜). 주말·거래소 휴장일은 닫힘, 미국 조기 폐장일은 13:00까지(app/market_calendar).
    달력이 틀려도 '오늘 봉이 없으면 거래 안 함'이 한 번 더 막습니다."""
    zone, opens, _ = SESSIONS[market.upper()]
    local = now.astimezone(zone)
    today = local.date()
    is_open = is_trading_day(market, today) and opens <= local.time() < close_time(market, today)
    return is_open, today.isoformat()


def price_day(market: str, when: datetime) -> str:
    """그 시각의 '현재가'가 속한 장 날짜(그 시장 기준): 장중·장 마감 뒤면 그날, 장 시작 전·휴장일이면 직전 거래일.
    판단 기록의 기준일로 씁니다(장 시작 전에 만든 추천의 가격은 전날 종가)."""
    zone, opens, _ = SESSIONS[market.upper()]
    local = when.astimezone(zone)
    day = local.date()
    if is_trading_day(market, day) and local.time() >= opens:
        return day.isoformat()
    return previous_trading_day(market, day).isoformat()


def is_late(market: str, now: datetime) -> bool:
    """마감 1시간 전부터(국장 14:30, 미장 15:00 · 조기 폐장일은 12:00)."""
    zone = SESSIONS[market.upper()][0]
    local = now.astimezone(zone)
    closes = close_time(market, local.date())
    late_from = (datetime.combine(local.date(), closes) - timedelta(hours=1)).time()
    return local.time() >= late_from


def review_key(market: str, day: str) -> str:
    return f"vp:ai-review:v1:{market.lower()}:{day}"


async def _candles(api: TossApiClient, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
    try:
        return await _recent_candles(api, symbol, start, end)
    except TossMaintenanceError:
        return []  # 토스 점검 중: 오늘 봉이 없는 것처럼(그 확인 때는 거래 안 함)
    except Exception:
        logger.exception("managed live price failed: %s", symbol)
        return []


async def recent_candles(api: TossApiClient, symbols: list[str], today: str) -> dict[str, list[dict[str, Any]]]:
    """판단(20일선·RSI·60일선)에 쓸 만큼의 일봉. 오늘 봉은 장중 지금 가격."""
    start = (datetime.fromisoformat(today) - timedelta(days=MANAGED_LOOKBACK_DAYS)).date().isoformat()
    semaphore = asyncio.Semaphore(2)

    async def one(symbol: str) -> tuple[str, list[dict[str, Any]]]:
        async with semaphore:
            return symbol, await _candles(api, symbol, start, today)

    return dict(await asyncio.gather(*(one(symbol) for symbol in symbols)))


async def boot_ledger(api: TossApiClient, portfolio: dict[str, Any], history: list[dict[str, Any]], now: datetime) -> dict[str, Any] | None:
    """마지막으로 끝난 장까지 일봉으로 다시 계산한 장부."""
    today = now.date().isoformat()
    start = (datetime.fromisoformat(portfolio["created_date"]) - timedelta(days=MANAGED_LOOKBACK_DAYS)).date().isoformat()
    index_symbol = MARKET_GAUGES[portfolio["market"]][0][0]

    async def fetch(symbols: list[str]) -> dict[str, list[dict[str, Any]]]:
        return {symbol: await _candles(api, symbol, start, today) for symbol in symbols}

    prices = await fetch([pick["symbol"] for pick in portfolio["picks"]] + [index_symbol])
    closed_days = [row["date"] for row in prices.get(index_symbol, []) if session_close(portfolio["market"], row["date"]) <= now]
    last_day = max(closed_days, default=portfolio["created_date"])
    run = await replay_managed(fetch, portfolio, prices, index_symbol, history, last_day)
    if run is None:
        return None
    return {**run["state"], "booted_through": last_day}


def review_positions(entries: list[dict[str, Any]], candles: dict[str, list[dict[str, Any]]], snapshot: dict[str, Any] | None,
                     flows: dict[str, str]) -> list[dict[str, Any]]:
    """AI 점검에 넘길 보유 종목 수치(종목마다 한 번)."""
    info = snapshot_info(snapshot)
    positions, seen = [], set()
    for entry in entries:
        for symbol, item in (entry["ledger"].get("held") or {}).items():
            rows = candles.get(symbol) or []
            if symbol in seen or not rows or item.get("fixed"):
                continue  # 계속 보유 종목(지수 섞기의 지수 몫)은 AI 점검 대상이 아님
            seen.add(symbol)
            price = rows[-1]["close"]
            tech = metrics([row["close"] for row in rows]) or {}
            row_info = info.get(symbol, {})
            theme = item.get("theme") or row_info.get("theme") or ""
            positions.append({
                "symbol": symbol, "name": item["name"], "price": price, "gain": round((price / item["buy_price"] - 1) * 100, 1),
                "from_peak": round((price / max(item["peak"], price) - 1) * 100, 1),
                "r5": round(tech["r5"] * 100, 1) if tech.get("r5") is not None else None,
                "r20": round(tech["r20"] * 100, 1) if tech.get("r20") is not None else None,
                "ma20": None if tech.get("above_ma20") is None else ("위" if tech["above_ma20"] else "아래"),
                "rsi": round(tech["rsi"]) if tech.get("rsi") is not None else None,
                "evidence": row_info.get("evidence"), "recommended": bool(row_info) and not (row_info.get("kinds", set()) & RISK_KINDS),
                "risk": bool(row_info.get("kinds", set()) & RISK_KINDS), "theme": theme, "theme_flow": flows.get(theme),
            })
    return positions


async def attach_history(market: str, positions: list[dict[str, Any]], now: datetime) -> None:
    lines = await history_lines(market, [position["symbol"] for position in positions], now.date().isoformat())
    for position in positions:
        if position["symbol"] in lines:
            position["hist"] = lines[position["symbol"]]


async def load_entries(api: TossApiClient, now: datetime, histories: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """운용 중인 자동 운용 포트폴리오와 장부(없으면 만들기)."""
    entries = []
    async for key in redis.scan_iter("vp:v1:*", count=200):
        username = key.split(":", 2)[2]
        for portfolio in await list_portfolios(username):
            managed = portfolio.get("managed")
            if not managed:
                continue
            if not portfolio.get("open_ended") and now.date().isoformat() > portfolio["end_date"]:
                continue  # 운용을 끝낸 포트폴리오
            market = portfolio["market"].lower()
            if market not in histories:
                histories[market] = await get_json(f"rec:history:v1:{market}") or []
            run_id = managed.get("run_id")
            ledger = await get_json(ledger_key(username, portfolio["id"]))
            changed = False
            if not ledger or ledger.get("run_id") != run_id:
                ledger = await boot_ledger(api, portfolio, histories[market], now)
                if ledger is None:
                    continue
                ledger["run_id"], changed = run_id, True
            entries.append({"username": username, "portfolio": portfolio, "ledger": ledger, "run_id": run_id, "changed": changed})
    return entries


async def picker_histories(entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """규칙으로 고르기 그림자(managed.picker)가 볼 규칙 순위 기록(app/picker.py)."""
    from .picker import PICKERS, history_key

    kinds = {(entry["portfolio"].get("managed") or {}).get("picker") for entry in entries} - {None}
    return {kind: await get_json(history_key(kind, PICKERS[kind]["market"])) or [] for kind in kinds if kind in PICKERS}


def base_history(entry: dict[str, Any], history: list[dict[str, Any]], pickers: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    kind = (entry["portfolio"].get("managed") or {}).get("picker")
    return pickers.get(kind, []) if kind else history


async def tick_market(api: TossApiClient, market: str, entries: list[dict[str, Any]], history: list[dict[str, Any]], now: datetime) -> int:
    """한 시장의 운용 중 포트폴리오를 장중 한 번 확인."""
    is_open, day = market_session(market, now)
    if not is_open:
        return 0
    now_text = now.strftime("%Y-%m-%d %H:%M")
    index_symbol = MARKET_GAUGES[market.upper()][0][0]
    pickers = await picker_histories(entries)
    symbols = list(dict.fromkeys([symbol for entry in entries
                                  for symbol in needed_symbols(entry["ledger"], entry["portfolio"],
                                                               visible_history(entry["portfolio"], entry["ledger"], base_history(entry, history, pickers), now_text), now_text)]
                                 + [order["symbol"] for entry in entries for order in (entry["ledger"].get("plan") or {}).get("orders", [])]
                                 + [index_symbol]))
    candles = await recent_candles(api, symbols, now.date().isoformat())
    quotes = {symbol: rows[-1]["close"] for symbol, rows in candles.items() if rows and rows[-1]["date"] == day and symbol != index_symbol}
    if not quotes:
        return 0  # 오늘 봉이 하나도 없으면 휴장일
    flow_data = await get_json(f"insight:sector-flow:{market.lower()}") or {}
    flows = {sector["name"]: sector.get("flow") for sector in flow_data.get("sectors", []) if sector.get("name")}
    index_closes = [row["close"] for row in candles.get(index_symbol, [])]
    weak = bool(market_is_weak(index_closes))
    ready = [snapshot for snapshot in usable_snapshots(history, "all") if (snapshot.get("generated_at") or f"{snapshot['date']} 23:59") <= now_text]
    latest = ready[-1] if ready else None
    review = await get_json(review_key(market, day))
    if review is None:
        # 그날 첫 확인: 보유 종목 전체를 AI가 한 번 점검(결과가 비어도 남겨 그날 다시 부르지 않음)
        positions = review_positions(entries, candles, latest, flows)
        await attach_history(market, positions, now)  # 종목별 판단 기록 한 줄(USE_IN_DECISIONS를 켰을 때만)
        review = await ai_review(market.upper(), positions, weak)
        await set_json(review_key(market, day), review, REVIEW_TTL)
        await safe_remember(market, events_from_review(review, positions, now_text, day, weak))
    ctx = Context(weak_market=weak, flows=flows, review=review, late=is_late(market, now), halt_drawdown=HALT_DRAWDOWN, rules=live_rules(market),
                  tech=lambda symbol: metrics([row["close"] for row in candles.get(symbol, [])]))
    # 예약 주문 체결용: 오늘 시가·전날 종가, 판단은 전날 종가까지의 흐름으로(예약을 만든 기준과 같게)
    opens = {symbol: {"open": rows[-1].get("open") or rows[-1]["close"], "prev_close": rows[-2]["close"] if len(rows) > 1 else None}
             for symbol, rows in candles.items() if rows and rows[-1]["date"] == day}
    plan_ctx = Context(weak_market=weak, flows=flows, review=review, late=True, rules=live_rules(market),
                       tech=lambda symbol: metrics([row["close"] for row in candles.get(symbol, []) if row["date"] < day]))
    new_trades: list[dict[str, Any]] = []
    for entry in entries:
        portfolio = entry["portfolio"]
        trail, rotate = managed_params(portfolio)
        strategy = managed_strategy(portfolio)
        # 단순 방식(A/B 비교용)은 판단 모듈 없이: 고점 대비 하락으로만 팔고, 판 돈으로 추천 순서대로 삼(비상 정지·분할 대응은 같음)
        entry_ctx, entry_plan_ctx = (None, None) if strategy == "simple" else (ctx, plan_ctx)
        entry_weak = weak
        if entry_ctx is not None and managed_weak_rule(portfolio):  # 그림자: 약세장 판단 방식만 다름
            entry_weak = bool(market_is_weak(index_closes, managed_weak_rule(portfolio)))
            entry_ctx = dataclasses.replace(ctx, weak_market=entry_weak)
            entry_plan_ctx = dataclasses.replace(plan_ctx, weak_market=entry_weak)
        before = len(entry["ledger"].get("trades") or [])
        # 정기 통째 교체 그림자: 교체할 때가 아니면 지난 교체 때까지의 추천만 봄
        due = rotation_due(portfolio, entry["ledger"], now_text)
        entry_history = visible_history(portfolio, entry["ledger"], base_history(entry, history, pickers), now_text)
        used_before = entry["ledger"].get("used_snapshot")
        # 분할·병합 반영, 믿기 어려운 가격의 종목은 이번 확인에서 빼기
        entry["ledger"], suspicious = check_prices(entry["ledger"], candles, day, market, now_text)
        entry_quotes = {symbol: price for symbol, price in quotes.items() if symbol not in suspicious}
        entry_opens = {symbol: bar for symbol, bar in opens.items() if symbol not in suspicious}
        plan = entry["ledger"].get("plan")
        if plan and not plan.get("executed") and plan.get("for_day", day) <= day:
            if plan.get("signature") != plan_signature(trail, rotate, managed_plan_key(portfolio)):
                # 예약을 만든 뒤 설정이 바뀜(장이 열리기 전에 다시 만들 틈이 없었음): 옛 예약은 버리고 장중 판단에 맡김
                logger.info("stale plan dropped: %s %s", portfolio["id"], plan.get("signature"))
                entry["ledger"] = {**entry["ledger"], "plan": {**plan, "executed": True, "executed_at": now_text, "dropped": True, "orders": []}}
            else:
                entry["ledger"] = {**entry["ledger"], **execute_plan(entry["ledger"], portfolio, entry_opens, entry_history, day, now_text, COST,
                                                                     trail, TRAIL_ARM, rotate, entry_plan_ctx)}
        state = live_tick(entry["ledger"], portfolio, entry_quotes, entry_history, day, now_text, COST, trail, TRAIL_ARM, rotate, entry_ctx,
                          halt_drawdown=HALT_DRAWDOWN)
        entry["ledger"] = {**entry["ledger"], **state, "updated_at": now_text,
                           "context": {"weak_market": entry_weak, "late": ctx.late, "review_count": len(review)}}
        if (portfolio.get("managed") or {}).get("rotate_every") and entry["ledger"].get("started") and (
                not entry["ledger"].get("rotated_at") and not used_before or due and entry["ledger"].get("used_snapshot") != used_before):
            entry["ledger"]["rotated_at"] = now_text  # 처음 매수 또는 이번 교체 시각(다음 교체는 이로부터 rotate_every거래일 뒤)
        entry["changed"] = True
        new_trades += entry["ledger"]["trades"][before:]
    if new_trades:
        await safe_remember(market, events_from_trades(new_trades, day))
        if notify.enabled("trades"):
            grouped = [(entry["portfolio"], [trade for trade in entry["ledger"]["trades"] if trade.get("time") == now_text])
                       for entry in entries]
            await notify.send(notify.trades_message(market.upper(), [item for item in grouped if item[1]]), kind="trades")
    return len(entries)


CLOSE_REPORT_DELAY = timedelta(minutes=25)  # 장 마감(session_close) 뒤 이만큼 지나고, 그날 최종 추천 기록이 끝난 뒤에 보냄
CLOSE_REPORT_WINDOW = timedelta(hours=6)


async def close_report(api: TossApiClient, market: str, entries: list[dict[str, Any]], now: datetime) -> bool:
    """장 마감 요약을 Discord로(시장마다 하루 한 번). 보냈으면 True."""
    if not notify.enabled("close") or market_session(market, now)[0]:
        return False
    day = price_day(market, now)
    ready = session_close(market.upper(), day) + CLOSE_REPORT_DELAY
    if not (ready <= now < ready + CLOSE_REPORT_WINDOW):
        return False
    record = await redis.get(f"insight:auto-record:{market}:{day}")
    if (record in (None, "running")) and now < ready + timedelta(minutes=40):
        return False  # 그날 최종 추천 기록(장 마감 15분 뒤)을 조금 더 기다림
    if not await redis.set(f"notify:close:{market}:{day}", now.strftime("%H:%M"), nx=True, ex=3 * 24 * 3600):
        return False
    index_symbol, index_name = MARKET_GAUGES[market.upper()][0]
    index_rows = (await recent_candles(api, [index_symbol], now.date().isoformat())).get(index_symbol, [])
    if not index_rows or index_rows[-1]["date"] != day:
        return False  # 휴장일
    narrative = None
    try:
        from .api.insight_routes import _single_market_briefing

        briefing = await _single_market_briefing(api, market.upper(), refresh=False)
        story = briefing.get("narrative") or {}
        narrative = " ".join(filter(None, [story.get("headline"), story.get("summary")]))
    except Exception:
        logger.exception("close report briefing failed: %s", market)
    flow = await get_json(f"insight:sector-flow:{market.lower()}")
    embeds = [notify.market_embed(market.upper(), day, index_name, index_rows, market_is_weak([row["close"] for row in index_rows]), flow, narrative)]
    embeds += [notify.portfolio_embed(entry["portfolio"], entry["ledger"], day, index_rows) for entry in entries if entry["ledger"].get("started")]
    return await notify.send(embeds=embeds, kind="close")


async def plan_market(api: TossApiClient, market: str, entries: list[dict[str, Any]], history: list[dict[str, Any]], now: datetime) -> int:
    """장이 닫혀 있을 때: 다음 장 시가 예약 주문을 만듭니다(새 추천이 나오면 다시 만듦). 만든 포트폴리오 수를 돌려줍니다."""
    is_open, _ = market_session(market, now)
    if is_open:
        return 0
    zone, opens_at, _ = SESSIONS[market.upper()]
    for_day = next_session_day(market, now.astimezone(zone), opens_at)
    now_text = now.strftime("%Y-%m-%d %H:%M")

    pickers = await picker_histories(entries)

    def seen(entry: dict[str, Any]) -> list[dict[str, Any]]:  # 정기 통째 교체 그림자는 교체할 때가 아니면 지난 교체 때까지의 추천만, 규칙 그림자는 규칙 순위 기록
        return visible_history(entry["portfolio"], entry["ledger"], base_history(entry, history, pickers), now_text)

    def latest_id(entry: dict[str, Any]) -> str | None:
        portfolio = entry["portfolio"]
        ready = [snapshot for snapshot in usable_snapshots(seen(entry), portfolio.get("source", "all"))
                 if (snapshot.get("generated_at") or f"{snapshot['date']} 23:59") <= now_text]
        return snapshot_id(ready[-1]) if ready else None

    todo = []
    for entry in entries:
        if not entry["ledger"].get("started"):
            continue  # 처음 매수는 장이 열리면 지금 가격으로
        plan = entry["ledger"].get("plan") or {}
        trail, rotate = managed_params(entry["portfolio"])
        if (plan and not plan.get("executed") and plan.get("for_day") == for_day and plan.get("based_on") == latest_id(entry)
                and plan.get("signature") == plan_signature(trail, rotate, managed_plan_key(entry["portfolio"]))):
            continue  # 이미 최신 추천·지금 설정으로 만든 예약이 있음(설정이 바뀌었으면 다시 만듦)
        todo.append(entry)
    if not todo:
        return 0
    index_symbol = MARKET_GAUGES[market.upper()][0][0]
    symbols = list(dict.fromkeys([symbol for entry in todo for symbol in needed_symbols(entry["ledger"], entry["portfolio"], seen(entry), now_text)]
                                 + [index_symbol]))
    candles = await recent_candles(api, symbols, now.date().isoformat())
    closes = {symbol: rows[-1]["close"] for symbol, rows in candles.items() if rows and symbol != index_symbol}
    flow_data = await get_json(f"insight:sector-flow:{market.lower()}") or {}
    flows = {sector["name"]: sector.get("flow") for sector in flow_data.get("sectors", []) if sector.get("name")}
    index_closes = [row["close"] for row in candles.get(index_symbol, [])]
    weak = bool(market_is_weak(index_closes))
    review = await get_json(review_key(market, for_day))
    if review is None:
        # 다음 장 AI 점검을 장 마감 뒤에 미리(그 결과를 예약 매도에 넣고, 다음 장 첫 확인 때는 다시 부르지 않음)
        ready = [snapshot for snapshot in usable_snapshots(history, "all") if (snapshot.get("generated_at") or f"{snapshot['date']} 23:59") <= now_text]
        positions = review_positions(entries, candles, ready[-1] if ready else None, flows)
        await attach_history(market, positions, now)  # 종목별 판단 기록 한 줄(USE_IN_DECISIONS를 켰을 때만)
        review = await ai_review(market.upper(), positions, weak)
        await set_json(review_key(market, for_day), review, REVIEW_TTL)
        # 장 마감 뒤 점검이라 가격은 그날 종가: 판단한 날은 마지막 장 날짜로 남깁니다
        last_day = max((rows[-1]["date"] for rows in candles.values() if rows), default=for_day)
        await safe_remember(market, events_from_review(review, positions, now_text, last_day, weak))
    ctx = Context(weak_market=weak, flows=flows, review=review, late=True, rules=live_rules(market),
                  tech=lambda symbol: metrics([row["close"] for row in candles.get(symbol, [])]))
    for entry in todo:
        trail, rotate = managed_params(entry["portfolio"])
        strategy = managed_strategy(entry["portfolio"])
        entry_ctx = None if strategy == "simple" else ctx
        rule = managed_weak_rule(entry["portfolio"])
        if entry_ctx is not None and rule:
            entry_ctx = dataclasses.replace(ctx, weak_market=bool(market_is_weak(index_closes, rule)))
        entry["ledger"]["plan"] = plan_orders(entry["ledger"], entry["portfolio"], closes, seen(entry), for_day, now_text, COST, trail,
                                              TRAIL_ARM, rotate, entry_ctx, managed_plan_key(entry["portfolio"]))
        entry["changed"] = True
    return len(todo)


ARCHIVE_DELAY = timedelta(minutes=40)  # 장 마감(session_close) 뒤 이만큼 지나고 그날 최종 추천 기록이 끝난 뒤
_archive_tasks: dict[str, asyncio.Task] = {}


async def maybe_archive(api: TossApiClient, market: str, now: datetime) -> None:
    """장이 끝난 뒤 하루 한 번 판단 재료 기록(app/archive.py)을 백그라운드로 시작(5분 확인을 막지 않게)."""
    from .archive import archive_market

    if market_session(market, now)[0] or market in _archive_tasks:
        return
    day = price_day(market, now)
    if now < session_close(market.upper(), day) + ARCHIVE_DELAY:
        return
    if not await redis.set(f"archive:done:{market}:{day}", now.strftime("%H:%M"), nx=True, ex=3 * 24 * 3600):
        return

    async def job() -> None:
        try:
            result = await archive_market(api, market, day)
            logger.info("feature archive saved: %s %s %s", market, day, {key: result[key] for key in ("stocks", "failed", "bytes")})
        except TossMaintenanceError:
            await redis.delete(f"archive:done:{market}:{day}")  # 점검 끝나면 다시
        except Exception:
            await redis.delete(f"archive:done:{market}:{day}")
            logger.exception("feature archive failed: %s %s", market, day)

    task = asyncio.create_task(job())
    _archive_tasks[market] = task
    task.add_done_callback(lambda _: _archive_tasks.pop(market, None))


async def run_once(api: TossApiClient, now: datetime | None = None) -> int:
    """모든 사용자의 자동 운용 포트폴리오를 한 번 확인합니다. 장중 확인한 포트폴리오 수를 돌려줍니다."""
    now = now or datetime.now(KST)
    histories: dict[str, list[dict[str, Any]]] = {}
    entries = await load_entries(api, now, histories)
    checked = 0
    for market in ("kr", "us"):
        group = [entry for entry in entries if entry["portfolio"]["market"].lower() == market]
        if group:
            checked += await tick_market(api, market, group, histories.get(market, []), now)
            planned = await plan_market(api, market, group, histories.get(market, []), now)
            if planned:
                logger.info("managed plan: %s %d portfolios", market, planned)
        try:
            if await close_report(api, market, group, now):
                logger.info("close report sent: %s", market)
        except Exception:
            logger.exception("close report failed: %s", market)
        await maybe_archive(api, market, now)
        try:
            from .picker import maybe_pick

            is_open, _ = market_session(market, now)
            last_day = price_day(market, now)
            await maybe_pick(api, market, now, is_open, last_day, session_close(market.upper(), last_day))
        except TossMaintenanceError:
            pass
        except Exception:
            logger.exception("picker hook failed: %s", market)
    for market in ("kr", "us"):
        # 처음 한 번: 이미 쌓인 하루 추천 기록으로 종목별 판단 기록을 채움
        if await redis.set(f"stock:memory:backfilled:v1:{market}", now.strftime("%Y-%m-%d %H:%M"), nx=True):
            history = histories.get(market)
            if history is None:
                history = await get_json(f"rec:history:v1:{market}") or []
            await safe_remember(market, events_from_history(market, history))
        # 종목별 판단 기록 채점: 장이 닫혀 있을 때 하루 한 번(판단 뒤 1·5·20거래일 수익률)
        if market_session(market, now)[0]:
            continue
        if await redis.set(f"stock:memory:graded:{market}:{now.date().isoformat()}", now.strftime("%H:%M"), nx=True, ex=2 * 24 * 3600):
            try:
                graded = await grade_market(api, market, now.date().isoformat())
                logger.info("stock memory graded: %s %d symbols", market, graded)
            except Exception:
                logger.exception("stock memory grade failed: %s", market)
    for entry in entries:
        if not entry["changed"]:
            continue
        # 저장 직전에 다시 확인: 그사이 자동 운용을 끄거나 다시 켰거나 지웠으면 버립니다.
        current = next((item for item in await list_portfolios(entry["username"]) if item["id"] == entry["portfolio"]["id"]), None)
        if current and (current.get("managed") or {}).get("run_id") == entry["run_id"]:
            await redis.set(ledger_key(entry["username"], entry["portfolio"]["id"]), json.dumps(entry["ledger"], ensure_ascii=False))
    return checked


async def managed_live_loop(api: TossApiClient) -> None:
    while True:
        try:
            checked = await run_once(api)
            if checked:
                logger.info("managed live tick: %d portfolios", checked)
        except Exception:
            logger.exception("managed live tick failed")
        await asyncio.sleep(TICK_SECONDS)
