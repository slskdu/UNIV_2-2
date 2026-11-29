"""판단 모듈 검증(walk-forward): 자동 운용 규칙이 정말 도움이 되는지 과거 약 1년으로 확인합니다.

방법
- 표본: 시뮬레이션과 같은 종목(분야마다 시가총액 상위 3개 → 거래대금 순 60개)과 일봉.
- 날마다 '추천': 그날 장 시작 전, 전날까지의 일봉만으로 근거 점수(app/signals.compute_signals, 기술 지표)를 매겨
  상위 TOP개를 AI 추천처럼, 하위 RISK개를 위험 종목으로 둡니다(과거의 기사·수급·AI 판단은 없어 기술 지표만).
- 운용: 실제 자동 운용과 같은 장부(app/managed.Book)·판단 모듈로 시가에 사고, 종가에 매도 판단(replay_book).
- 비교: 판단 모듈 전체 / 판단 모듈 없음(고점 대비 −10%·교체만) / 교체 끔 / 규칙을 하나씩 끈 것.
- walk-forward: 기간을 앞·뒤 절반으로 나눠, 규칙이 두 기간 모두에서 같은 방향으로 도움이 됐는지 봅니다.
  기준값(고점 대비 하락폭, 최소 근거 점수)은 앞 절반에서 가장 좋았던 값을 골라 뒤 절반에서 확인합니다(같은 데이터로 고르고 검증하지 않게).
한계: 기술 지표만·생존 편향(지금 상장 종목)·약 1년·분야 흐름 기록 없음(테마 흐름 규칙은 검증 못 함)·AI 점검 없음.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from .briefing import KST, MARKET_GAUGES
from .decision import ALL_RULES
from .exit_signals import MANAGED_TRAIL, TRAIL_ARM, TRAIL_DROP
from .managed import Book, replay_book
from .redis_client import get_json, set_json
from .signals import compute_signals
from .simulation import CANDLE_CONCURRENCY, COST, MIN_HISTORY, build_universe

logger = logging.getLogger(__name__)

TOP, RISK = 5, 5
SCORE_LOOKBACK = 260
RESULT_TTL = 24 * 60 * 60
CAPITAL = {"KR": 100_000_000, "US": 100_000}  # 정수 주 반올림 영향이 작도록 크게
# 분야 흐름은 지난 기록이 없어 검증 못 함. 갭 상승 건너뛰기는 11-29 검증으로 이미 끔(운용에서 빠짐).
TESTED_RULES = [rule for rule in ALL_RULES if rule not in {"falling_theme", "gap"}]
# 지금 운용과 바꿔 볼 후보(11-29): 약세장 투자 방식, 추천 근거 약화 매도 기준
EXPERIMENTS = [
    ("약세장: 전체 투자 비중 50% 유지(지금은 살 때마다 절반)", {"weak_mode": "target", "weak_target": 0.5}),
    ("약세장: 전체 투자 비중 70% 유지", {"weak_mode": "target", "weak_target": 0.7}),
    ("추천 근거 약화 매도: 20일 −10% 이하일 때(지금 −5%)", {"thesis_r20": -0.10}),
    ("추천 근거 약화 매도: 20일 −15% 이하일 때", {"thesis_r20": -0.15}),
    ("약세장 50% 유지 + 근거 약화 −10%", {"weak_mode": "target", "weak_target": 0.5, "thesis_r20": -0.10}),
    ("약세장 70% 유지 + 근거 약화 −10%", {"weak_mode": "target", "weak_target": 0.7, "thesis_r20": -0.10}),
]
RULE_LABELS = {"weak_half": "약세장 절반 투자", "weak_trail": "약세장 고점 대비 −7%", "min_score": "최소 근거 점수(50·약세장 60)",
               "overheat": "단기 과열 제외", "risk_sell": "위험 종목 지정 시 매도", "thesis": "추천 근거 약화 매도",
               "profit_take": "이익 실현(+25%·RSI 80)", "gap": "갭 상승(+3%) 매수 건너뛰기"}
TRAIL_GRID = (0.08, 0.10, 0.12, 0.15)
SCORE_GRID = (45, 50, 55, 60)


def daily_snapshots(series: dict[str, list[dict[str, Any]]], names: dict[str, str], start: int = MIN_HISTORY) -> list[dict[str, Any]]:
    """날마다 장 시작 전 추천: 전날까지의 일봉으로 근거 점수 상위 TOP개(ai_pick)·하위 RISK개(risk)."""
    scores: dict[str, dict[str, float]] = {}
    for symbol, rows in series.items():
        rows = [row for row in rows if row.get("close")]
        for position in range(start, len(rows)):
            score = compute_signals(rows[max(0, position - SCORE_LOOKBACK):position])["score"]
            if score is not None:
                scores.setdefault(rows[position]["date"], {})[symbol] = score
    snapshots = []
    for day in sorted(scores):
        ranked = sorted(scores[day].items(), key=lambda item: (-item[1], item[0]))
        if len(ranked) < TOP + RISK:
            continue
        items = [{"symbol": symbol, "name": names.get(symbol, symbol), "kind": "ai_pick", "evidence": score} for symbol, score in ranked[:TOP]]
        items += [{"symbol": symbol, "name": names.get(symbol, symbol), "kind": "risk", "evidence": score} for symbol, score in ranked[-RISK:]]
        snapshots.append({"date": day, "generated_at": f"{day} 08:00", "items": items})
    return snapshots


FOLDS = 4  # 검증 기간을 이만큼 구간으로 나눠, 규칙이 여러 구간에서 같은 방향으로 도움이 됐는지 봄


def _fold_bounds(days: list[str]) -> list[tuple[str, str]]:
    """[(구간 시작 직전 날, 구간 끝 날)] — 앞 구간의 끝이 다음 구간의 시작(기준)."""
    edges = [days[0]] + [days[min(len(days) - 1, (len(days) * part) // FOLDS)] for part in range(1, FOLDS)] + [days[-1]]
    return list(zip(edges[:-1], edges[1:]))


def stats(book: Book, capital: float, index: dict[str, float], days: list[str]) -> dict[str, Any]:
    """전체·앞 절반·뒤 절반·구간별(FOLDS) 수익률, 최대 낙폭, 매매 수, 지수 수익률."""
    values = {point["date"]: point["value"] for point in book.series}
    days = [day for day in days if day in values]
    if len(days) < FOLDS * 2:
        return {}
    middle = days[len(days) // 2]

    def ret(start_value: float, end_value: float) -> float:
        return round(end_value / start_value - 1, 4) if start_value else 0.0

    level_peak, worst = 0.0, 0.0
    for day in days:
        level_peak = max(level_peak, values[day])
        worst = min(worst, values[day] / level_peak - 1)
    index_ret = (lambda a, b: round(index[b] / index[a] - 1, 4) if index.get(a) and index.get(b) else None)
    trades = book.trades
    bounds = _fold_bounds(days)
    return {
        "total": ret(capital, values[days[-1]]), "first": ret(capital, values[middle]), "second": ret(values[middle], values[days[-1]]),
        "folds": [ret(capital if position == 0 else values[start], values[end]) for position, (start, end) in enumerate(bounds)],
        "index_folds": [index_ret(start, end) for start, end in bounds],
        "fold_ends": [end for _, end in bounds],
        "max_drawdown": round(worst, 4), "trades": len(trades), "sells": sum(1 for trade in trades if trade["action"] == "sell"),
        "index_total": index_ret(days[0], days[-1]), "index_first": index_ret(days[0], middle), "index_second": index_ret(middle, days[-1]),
        "start": days[0], "middle": middle, "end": days[-1],
    }


def run_book(series: dict[str, list[dict[str, Any]]], index_rows: list[dict[str, Any]], snapshots: list[dict[str, Any]],
             market: str, decide: bool = True, rules: frozenset[str] | None = None, rotate: bool = False,
             gap: bool = False, trail: float | None = None, min_score: float | None = None,
             ctx_options: dict[str, Any] | None = None) -> tuple[Book | None, list[str], float]:
    """기본은 지금 실제 운용 설정(판단 모듈 전체, 새 추천 교체 끔·갭 건너뛰기 끔·시장별 매도 기준 — 11-29부터)."""
    trail = MANAGED_TRAIL[market] if trail is None else trail
    first = snapshots[0]
    capital = CAPITAL[market]
    picks = [item for item in first["items"] if item["kind"] == "ai_pick"]
    calendar = sorted({row["date"] for row in index_rows if row["date"] >= first["date"]})
    created = max((row["date"] for row in index_rows if row["date"] < first["date"]), default=first["date"])
    portfolio = {"id": "validation", "market": market, "source": "ai", "created_date": created, "capital": capital,
                 "picks": [{"symbol": item["symbol"], "name": item["name"], "weight": 1 / len(picks)} for item in picks]}
    book = replay_book(portfolio, series, index_rows, snapshots, calendar[-1], COST, trail, TRAIL_ARM, rotate,
                       decide=decide, rules=rules, min_score=min_score, gap=gap and decide, ctx_options=ctx_options)
    return (None if isinstance(book, dict) else book), calendar, capital


def run_variant(series: dict[str, list[dict[str, Any]]], index_rows: list[dict[str, Any]], snapshots: list[dict[str, Any]],
                market: str, **options: Any) -> dict[str, Any]:
    book, calendar, capital = run_book(series, index_rows, snapshots, market, **options)
    if book is None:  # 표본 밖 종목은 없어야 함
        return {}
    return stats(book, capital, {row["date"]: row["close"] for row in index_rows}, calendar)


# --- 약세장 인버스 ETF 비교 ---------------------------------------------------------------------
INVERSE_ETF = {"KR": ("114800", "KODEX 인버스"), "US": ("SH", "ProShares Short S&P500")}
HEDGE_FRACTIONS = (0.2, 0.3, 0.5)
HEDGE_MAX_HOLDS = (20, 60)


def _average(values: list[float], days: int) -> float | None:
    return sum(values[-days:]) / days if len(values) >= days else None


def hedge_overlay(book: Book, capital: float, index_rows: list[dict[str, Any]], inverse_rows: list[dict[str, Any]],
                  fraction: float, max_hold: int, cost: float = COST) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """기본 운용(book)에 '약세장일 때 인버스 ETF'를 더한 하루하루 평가액.
    들어가기: 전날 지수가 60일선·20일선 모두 아래면 그날 시가에, 그때 전체 평가액의 fraction만큼(그날 놀고 있던 현금 안에서) 삽니다.
    빠지기: 전날 지수가 20일선 위로 올라왔거나 max_hold거래일을 채우면 그날 시가에 팝니다. max_hold로 나온 뒤에는
    지수가 한 번 20일선 위로 올라왔다가 다시 내려가야 다시 들어갑니다(약세가 길어도 오래 들고 있지 않게).
    인버스에 쓴 돈은 그 사이 기본 운용이 쓰지 않던 현금이라고 봅니다(근사: 기본 운용의 매수는 그대로 둠)."""
    closes = {row["date"]: row["close"] for row in index_rows}
    index_days = sorted(closes)
    bars = {row["date"]: row for row in inverse_rows if row.get("close")}
    base = {point["date"]: point for point in book.series}
    days = [day for day in sorted(base) if day in bars]
    holding, shares, paid, held, wait_reset = False, 0.0, 0.0, 0, False
    realized, trades, hedged_days = 0.0, 0, 0
    out = []
    for day in days:
        history = [closes[known] for known in index_days if known < day]
        ma20, ma60 = _average(history, 20), _average(history, 60)
        last = history[-1] if history else None
        below20 = bool(last and ma20 and last < ma20)
        weak = bool(last and ma60 and last < ma60)
        if wait_reset and not below20:
            wait_reset = False
        opening = bars[day].get("open") or bars[day]["close"]
        previous = out[-1]["value"] if out else capital
        if holding and (not below20 or held >= max_hold):
            realized += shares * opening * (1 - cost / 2) - paid
            wait_reset = held >= max_hold and below20
            holding, shares, paid, held = False, 0.0, 0.0, 0
            trades += 1
        elif not holding and weak and below20 and not wait_reset:
            cash = base[day].get("cash", 0.0)
            amount = min(previous * fraction, max(cash, 0.0))
            if amount > 0:
                shares = amount / (opening * (1 + cost / 2))
                paid, holding, held = amount, True, 0
                trades += 1
        if holding:
            held += 1
            hedged_days += 1
        unrealized = shares * bars[day]["close"] * (1 - cost / 2) - paid if holding else 0.0
        out.append({"date": day, "value": round(base[day]["value"] + realized + unrealized, 2)})
    return out, {"hedge_trades": trades, "hedged_days": hedged_days}


def series_stats(points: list[dict[str, Any]], capital: float) -> dict[str, Any]:
    values = {point["date"]: point["value"] for point in points}
    days = sorted(values)
    if len(days) < FOLDS * 2:
        return {}
    middle = days[len(days) // 2]
    peak, worst = 0.0, 0.0
    for day in days:
        peak = max(peak, values[day])
        worst = min(worst, values[day] / peak - 1)
    bounds = _fold_bounds(days)
    return {"total": round(values[days[-1]] / capital - 1, 4), "first": round(values[middle] / capital - 1, 4),
            "second": round(values[days[-1]] / values[middle] - 1, 4), "max_drawdown": round(worst, 4),
            "folds": [round(values[end] / (capital if position == 0 else values[start]) - 1, 4) for position, (start, end) in enumerate(bounds)]}


def hedge_study(book: Book, capital: float, index_rows: list[dict[str, Any]], inverse_rows: list[dict[str, Any]], market: str) -> dict[str, Any]:
    """비중·최대 보유 기간별로 인버스를 더했을 때와 안 더했을 때(같은 기본 운용)."""
    base = series_stats([{"date": point["date"], "value": point["value"]} for point in book.series
                         if point["date"] in {row["date"] for row in inverse_rows}], capital)
    closes = [row["close"] for row in inverse_rows if row.get("close")]
    rows = []
    for fraction in HEDGE_FRACTIONS:
        for max_hold in HEDGE_MAX_HOLDS:
            points, extra = hedge_overlay(book, capital, index_rows, inverse_rows, fraction, max_hold)
            result = {"fraction": fraction, "max_hold": max_hold, **series_stats(points, capital), **extra}
            result["verdict"] = verdict(result, base) if "first" in result else "계산 못 함"
            rows.append(result)
    symbol, name = INVERSE_ETF[market]
    return {"symbol": symbol, "name": name, "base": base, "rows": rows,
            "etf_return": round(closes[-1] / closes[0] - 1, 4) if len(closes) > 1 else None}


def verdict(full: dict[str, Any], off: dict[str, Any]) -> str:
    """규칙을 켰을 때(full)와 껐을 때(off)를 구간별(FOLDS)로: 모든 구간에서 켠 쪽이 나으면 도움, 하나 빼고 나으면 대체로 도움,
    반대면 해로움·대체로 해로움, 반반이면 엇갈림. 구간 자료가 없으면 앞·뒤 절반으로."""
    if not full or not off:
        return "계산 못 함"
    if full.get("folds") and off.get("folds") and len(full["folds"]) == len(off["folds"]):
        diffs = [a - b for a, b in zip(full["folds"], off["folds"])]
    else:
        diffs = [full["first"] - off["first"], full["second"] - off["second"]]
    if all(abs(diff) < 0.002 for diff in diffs):
        return "차이 없음"
    wins, total = sum(1 for diff in diffs if diff > 0.002), len(diffs)
    losses = sum(1 for diff in diffs if diff < -0.002)
    if wins == total:
        return f"도움({total}구간 모두)"
    if losses == total:
        return f"해로움({total}구간 모두) → 빼기 검토"
    if total > 2 and wins == total - 1:
        return f"대체로 도움({wins}/{total}구간)"
    if total > 2 and losses == total - 1:
        return f"대체로 해로움({losses}/{total}구간) → 빼기 검토"
    return f"엇갈림({wins}/{total}구간 도움, 판단 보류)"


def validate(series: dict[str, list[dict[str, Any]]], names: dict[str, str], index_rows: list[dict[str, Any]], market: str,
             progress=lambda text: None, inverse_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    progress("날마다 근거 점수 매기는 중")
    snapshots = daily_snapshots(series, names)
    if len(snapshots) < 40:
        return {"error": "검증할 기간이 너무 짧습니다."}
    full_rules = frozenset(TESTED_RULES)
    progress("규칙 비교 계산 중")
    # 기준 = 지금 실제 운용(판단 모듈 전체, 새 추천 교체 끔)
    book, calendar, capital = run_book(series, index_rows, snapshots, market, rules=full_rules)
    full = stats(book, capital, {row["date"]: row["close"] for row in index_rows}, calendar) if book else {}
    rows = [{"label": "판단 모듈 전체(지금 운용, 교체 끔)", "key": "full", **full},
            {"label": "판단 모듈 없음(고점 대비 −10%만, 교체 끔)", "key": "none",
             **run_variant(series, index_rows, snapshots, market, decide=False)},
            {"label": "새 추천 교체 켬(11-29 전 설정)", "key": "rotate",
             **run_variant(series, index_rows, snapshots, market, rules=full_rules, rotate=True)}]
    rules = []
    for rule in TESTED_RULES:
        off = run_variant(series, index_rows, snapshots, market, rules=full_rules - {rule})
        rules.append({"rule": rule, "label": RULE_LABELS[rule], "off": off, "verdict": verdict(full, off)})
    progress("바꿔 볼 후보 계산 중")
    experiments = []
    for label, options in EXPERIMENTS:
        result = run_variant(series, index_rows, snapshots, market, rules=full_rules, ctx_options=options)
        experiments.append({"label": label, "options": options, **result,
                            "verdict": verdict(result, full).replace(" → 빼기 검토", "").replace("도움", "바꾸면 나음").replace("해로움", "바꾸면 나쁨")})
    progress("기준값 고르는 중(앞 절반으로 고르고 뒤 절반으로 확인)")

    def tune(name: str, grid: tuple, current: float, make) -> dict[str, Any]:
        results = [{"value": value, **make(value)} for value in grid]
        results = [row for row in results if "first" in row]
        best = max(results, key=lambda row: row["first"])
        now = next((row for row in results if row["value"] == current), None)
        return {"name": name, "current": current, "chosen": best["value"], "rows": results,
                "chosen_second": best["second"], "current_second": now["second"] if now else None}

    tuning = [
        tune("고점 대비 하락폭", TRAIL_GRID, MANAGED_TRAIL[market],
             lambda value: run_variant(series, index_rows, snapshots, market, rules=full_rules, trail=value)),
        tune("최소 근거 점수", SCORE_GRID, 50,
             lambda value: run_variant(series, index_rows, snapshots, market, rules=full_rules, min_score=value)),
    ]
    hedge = None
    if book is not None and inverse_rows:
        progress("약세장 인버스 ETF 비교 중")
        hedge = hedge_study(book, capital, index_rows, inverse_rows, market)
    return {"rows": rows, "rules": rules, "experiments": experiments, "tuning": tuning, "hedge": hedge,
            "days": len(snapshots), "universe": len(series),
            "first_day": snapshots[0]["date"], "last_day": snapshots[-1]["date"]}


VALIDATION_HISTORY_DAYS = 1150  # 달력 기준 약 3.1년 → 근거 점수용 130거래일을 빼면 약 2.5년을 검증(11-29: 1년 2구간은 기준값 판정이 뒤집혀 늘림)


async def _long_candles(api: Any, symbol: str) -> list[dict[str, Any]]:
    """검증용 약 3년치 일봉(시가·종가·거래량, 하루 캐시)."""
    from datetime import date, timedelta

    from .history import fetch_daily_candles

    key = f"val:candles:v1:{symbol}:{date.today().isoformat()}"
    cached = await get_json(key)
    if cached is not None:
        return cached
    today = date.today()
    candles = await fetch_daily_candles(api, symbol, today - timedelta(days=VALIDATION_HISTORY_DAYS), today)
    slim = [{"date": row["date"], "open": row.get("open"), "close": row["close"], "volume": row.get("volume")} for row in candles if row.get("close")]
    await set_json(key, slim, RESULT_TTL)
    return slim


def _key(market: str) -> str:
    # v5: 자투리 돈이 매수 후보를 지우던 버그 고친 뒤(v4: 약 2.5년·4구간, v3: 11-29 운용 기준·약세장 방식·근거 약화 후보)
    return f"val:result:v5:{market}:{datetime.now(KST).date().isoformat()}"


async def get_validation(market: str) -> dict[str, Any] | None:
    return await get_json(_key(market))


async def run_validation(api: Any, market: str) -> None:
    """백그라운드 작업(몇 분). 진행 상황과 결과를 Redis에 남깁니다(하루 한 번 계산)."""
    key = _key(market)
    state = {"status": "running", "progress": "종목 표본을 고르는 중", "market": market.upper(),
             "started_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}
    await set_json(key, state, RESULT_TTL)
    try:
        universe = await build_universe(api, market)
        names = {row["symbol"]: row["name"] for row in universe}
        semaphore = asyncio.Semaphore(CANDLE_CONCURRENCY)

        async def load(symbol: str) -> tuple[str, list[dict[str, Any]]]:
            async with semaphore:
                try:
                    return symbol, await _long_candles(api, symbol)
                except Exception:
                    logger.exception("validation candles failed: %s", symbol)
                    return symbol, []

        await set_json(key, {**state, "progress": "과거 주가를 모으는 중"}, RESULT_TTL)
        series = {symbol: rows for symbol, rows in await asyncio.gather(*(load(row["symbol"]) for row in universe)) if len(rows) > MIN_HISTORY}
        index_symbol, index_name = MARKET_GAUGES[market.upper()][0]
        index_rows = await _long_candles(api, index_symbol)
        try:
            inverse_rows = await _long_candles(api, INVERSE_ETF[market.upper()][0])
        except Exception:
            logger.exception("validation inverse ETF candles failed: %s", market)
            inverse_rows = []
        loop = asyncio.get_running_loop()

        def progress(text: str) -> None:
            asyncio.run_coroutine_threadsafe(set_json(key, {**state, "progress": text}, RESULT_TTL), loop)

        result = await asyncio.to_thread(validate, series, names, index_rows, market.upper(), progress, inverse_rows)
        await set_json(key, {**state, **result, "status": "error" if result.get("error") else "done", "index_name": index_name,
                             "progress": result.get("error") or "완료", "finished_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")},
                       RESULT_TTL)
    except Exception as error:
        logger.exception("validation failed: %s", market)
        await set_json(key, {**state, "status": "error", "progress": f"실패: {type(error).__name__}"}, 10 * 60)
