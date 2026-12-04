"""판단 기준 개선 검증(12-03): 과거 약 5년 일봉으로 ① 근거 점수 가중치 ② 종목 고르는 방식 ③ 시장 폭 약세장 기준을 시험합니다.

같은 틀
- 기간을 셋으로: 앞(약 3년) = 가중치를 정하는 기간, 그다음(약 1년) = 확인 기간, 마지막 250거래일 = 떼어 둔 기간(무엇을 고를 때도 보지 않고
  마지막에 한 번만 확인). 매달 출발 1년 운용 비교는 떼어 둔 기간 전까지만 쓰고, 떼어 둔 기간은 한 번 운용한 결과를 따로 보여 줍니다.
- '나은 비율'에는 90% 구간(블록 부트스트랩, validation.block_bootstrap)을 붙여 운과 실력을 가립니다.
- 표본은 시뮬레이션처럼 분야별 시가총액 상위 종목(기본 60개, 120개로 늘려 볼 수 있음, 지금 상장 종목만 = 생존 편향).
- 근거는 일봉으로만 계산하는 7가지(기사·수급·유의사항·AI 판단은 과거 기록이 없어 빠짐).
운용 중인 포트폴리오와 실제 점수 계산(signals.WEIGHTS)은 바꾸지 않습니다.
"""
from __future__ import annotations

import asyncio
import logging
import math
import statistics
from datetime import datetime
from typing import Any

from .briefing import KST, MARKET_GAUGES
from .decision import live_rules
from .redis_client import get_json, set_json
from .signals import TECHNICAL_KEYS, WEIGHTS, technical_factors
from .simulation import MIN_HISTORY, build_universe
from .validation import (
    CAPITAL, RESULT_TTL, SCORE_LOOKBACK, TESTED_RULES, TOP, WINDOW_DAYS, WINDOW_STEP,
    _index_points, _load_candles, _median, _summarize_windows, _window_result, run_book, series_stats, snapshots_from_scores,
)

logger = logging.getLogger(__name__)

HOLDOUT_DAYS = 250
FIT_SHARE = 0.75          # 떼어 둔 기간 전 자료 중 앞 75%(약 3년)로 가중치를 정하고 나머지(약 1년)로 확인
HORIZONS = (5, 20)
FIT_HORIZON = 20
SECTOR_PICKS = 1          # 분야 나누기: 분야마다 최대 1종목
BREADTH_MA = 50
SIZES = (60, 120)
FACTOR_LABELS = {"ma_alignment": "이동평균 정배열", "year_position": "1년 고점 근처", "momentum": "20일 수익률(모멘텀)", "rsi": "RSI",
                 "volume": "거래량 동반 상승", "volatility": "변동성", "drawdown": "큰 낙폭 경험"}


# --- 자료: 날마다(장 시작 전, 전날 종가까지) 종목별 근거 신호·지표와 그 뒤 수익률 ------------------------------------
def factor_table(series: dict[str, list[dict[str, Any]]], start: int = MIN_HISTORY) -> dict[str, dict[str, dict[str, Any]]]:
    """{판단한 날: {종목: {"signals": {근거: −1/0/1}, "entry": 산 것으로 보는 날(전날), "mom12": 12-1개월 수익률, "vol60": 60일 변동성}}}"""
    table: dict[str, dict[str, dict[str, Any]]] = {}
    for symbol, rows in series.items():
        rows = [row for row in rows if row.get("close")]
        closes = [row["close"] for row in rows]
        for position in range(start, len(rows)):
            factors = technical_factors(rows[max(0, position - SCORE_LOOKBACK):position])
            if not factors:
                continue
            last = position - 1
            mom12 = closes[last - 21] / closes[last - 252] - 1 if last >= 252 and closes[last - 252] else None
            changes = [closes[index] / closes[index - 1] - 1 for index in range(max(1, last - 59), last + 1) if closes[index - 1]]
            vol60 = statistics.pstdev(changes) if len(changes) >= 20 else None
            table.setdefault(rows[position]["date"], {})[symbol] = {
                "signals": {factor["key"]: factor["signal"] for factor in factors}, "entry": rows[last]["date"], "mom12": mom12, "vol60": vol60}
    return table


class Forward:
    """산 날(entry) 종가에서 지수 달력으로 h거래일 뒤 종가까지 수익률·지수 대비."""

    def __init__(self, series: dict[str, list[dict[str, Any]]], index_rows: list[dict[str, Any]]):
        self.close = {symbol: {row["date"]: row["close"] for row in rows if row.get("close")} for symbol, rows in series.items()}
        self.index = {row["date"]: row["close"] for row in index_rows if row.get("close")}
        self.days = sorted(self.index)
        self.position = {day: index for index, day in enumerate(self.days)}

    def exit_day(self, entry: str, horizon: int) -> str | None:
        position = self.position.get(entry)
        return self.days[position + horizon] if position is not None and position + horizon < len(self.days) else None

    def excess(self, symbol: str, entry: str, horizon: int) -> float | None:
        exit_day = self.exit_day(entry, horizon)
        start, end = self.close.get(symbol, {}).get(entry), self.close.get(symbol, {}).get(exit_day) if exit_day else None
        if not start or not end:
            return None
        return end / start - 1 - (self.index[exit_day] / self.index[entry] - 1)


def periods(days: list[str], holdout: int = HOLDOUT_DAYS, fit_share: float = FIT_SHARE) -> dict[str, tuple[str, str]]:
    """{fit: (첫날, 끝날), test: …, holdout: …} — 판단한 날 기준."""
    if len(days) < holdout + 100:
        holdout = max(20, len(days) // 5)
    inside = days[:-holdout]
    cut = int(len(inside) * fit_share)
    return {"fit": (inside[0], inside[cut - 1]), "test": (inside[cut], inside[-1]), "holdout": (days[-holdout], days[-1])}


def _in(day: str, span: tuple[str, str]) -> bool:
    return span[0] <= day <= span[1]


def weighted_score(signals: dict[str, int], weights: dict[str, float]) -> float | None:
    """signals.summarize_evidence와 같은 0~100점(가중치가 음수면 그 신호를 거꾸로 보는 것, 나누는 값은 가중치 절댓값 합)."""
    keys = [key for key in signals if weights.get(key)]
    total = sum(abs(weights[key]) for key in keys)
    return 50 + 50 * sum(weights[key] * signals[key] for key in keys) / total if total else None


# --- ① 근거 가중치 ------------------------------------------------------------------------------
MIN_GROUP = 30  # 한쪽 신호 종목이 이보다 적으면 차이를 내지 않음


def _spread(plus: list[float], zero: list[float], minus: list[float]) -> float | None:
    """신호가 맞는 방향이면 +인 차이. +와 −가 다 있으면 +평균 − −평균, 한쪽만 나오는 근거(예: 변동성은 −·0만)는 0(중립)과 비교."""
    big = lambda values: len(values) >= MIN_GROUP  # noqa: E731
    if big(plus) and big(minus):
        return statistics.fmean(plus) - statistics.fmean(minus)
    if big(plus) and big(zero):
        return statistics.fmean(plus) - statistics.fmean(zero)
    if big(minus) and big(zero):
        return statistics.fmean(zero) - statistics.fmean(minus)
    return None
def factor_study(table: dict[str, dict[str, dict[str, Any]]], forward: Forward, spans: dict[str, tuple[str, str]]) -> dict[str, Any]:
    """근거마다·기간마다 신호 +/− 종목의 h거래일 뒤 지수 대비 평균과 그 차이. 가중치는 '정하는 기간'의 20거래일 차이로 정합니다.
    정하는 기간의 판단은 그 뒤 수익률이 확인 기간으로 넘어가지 않게 끝에서 FIT_HORIZON일을 뺍니다."""
    fit_days = [day for day in sorted(table) if _in(day, spans["fit"])]
    fit_last = fit_days[-FIT_HORIZON - 1] if len(fit_days) > FIT_HORIZON else spans["fit"][1]
    cells: dict[tuple[str, str, int, int], list[float]] = {}
    for day, stocks in table.items():
        period = next((name for name, span in spans.items() if _in(day, span)), None)
        if period is None or period == "fit" and day > fit_last:
            continue
        for symbol, row in stocks.items():
            for horizon in HORIZONS:
                value = forward.excess(symbol, row["entry"], horizon)
                if value is None:
                    continue
                for key, signal in row["signals"].items():
                    cells.setdefault((key, period, horizon, signal), []).append(value)
    rows, spreads = [], {}
    for key in TECHNICAL_KEYS:
        row = {"key": key, "label": FACTOR_LABELS.get(key, key), "current_weight": WEIGHTS.get(key, 0.0), "periods": {}}
        for period in spans:
            row["periods"][period] = {}
            for horizon in HORIZONS:
                plus, zero, minus = (cells.get((key, period, horizon, signal), []) for signal in (1, 0, -1))
                spread = _spread(plus, zero, minus)
                row["periods"][period][str(horizon)] = {"spread": round(spread, 4) if spread is not None else None,
                                                         "plus": len(plus), "zero": len(zero), "minus": len(minus)}
                if period == "fit" and horizon == FIT_HORIZON:
                    spreads[key] = spread
        rows.append(row)
    scale = max((abs(value) for value in spreads.values() if value is not None), default=0.0)
    fitted = {key: round(2 * value / scale, 2) if scale and value is not None else 0.0 for key, value in spreads.items()}
    for row in rows:
        row["fitted_weight"] = fitted.get(row["key"], 0.0)
        # 확인·떼어 둔 기간에도 정하는 기간과 같은 방향(부호)이었나
        sign = math.copysign(1, spreads[row["key"]]) if spreads.get(row["key"]) else 0
        row["same_direction"] = {period: (row["periods"][period][str(FIT_HORIZON)]["spread"] or 0) * sign > 0 for period in ("test", "holdout")}
    return {"rows": rows, "fitted": fitted, "fit_last": fit_last}


def _rank(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    position = 0
    while position < len(order):
        end = position
        while end + 1 < len(order) and values[order[end + 1]] == values[order[position]]:
            end += 1
        for index in range(position, end + 1):
            ranks[order[index]] = (position + end) / 2
        position = end + 1
    return ranks


def score_quality(table: dict[str, dict[str, dict[str, Any]]], forward: Forward, spans: dict[str, tuple[str, str]],
                  weight_sets: dict[str, dict[str, float]], horizon: int = FIT_HORIZON) -> dict[str, Any]:
    """점수 품질(IC): 날마다 점수 순위와 그 뒤 지수 대비 수익률 순위의 상관(스피어만)을 기간별로 평균. 0.03~0.05면 쓸 만한 편."""
    out: dict[str, dict[str, Any]] = {}
    for name, weights in weight_sets.items():
        out[name] = {}
        for period, span in spans.items():
            values = []
            for day in sorted(table):
                if not _in(day, span):
                    continue
                pairs = [(score, value) for row_symbol, row in table[day].items()
                         if (score := weighted_score(row["signals"], weights)) is not None
                         and (value := forward.excess(row_symbol, row["entry"], horizon)) is not None]
                if len(pairs) < 10:
                    continue
                scores, rets = _rank([pair[0] for pair in pairs]), _rank([pair[1] for pair in pairs])
                if len(set(scores)) < 2:
                    continue
                try:
                    values.append(statistics.correlation(scores, rets))
                except statistics.StatisticsError:
                    continue
            mean = statistics.fmean(values) if values else None
            # 20거래일 수익률은 날끼리 겹치므로 독립 표본은 대략 날 수 / horizon
            spread = statistics.pstdev(values) / math.sqrt(max(1, len(values) / horizon)) if len(values) > 1 else None
            out[name][period] = {"ic": round(mean, 4) if mean is not None else None, "days": len(values),
                                 "t": round(mean / spread, 2) if mean is not None and spread else None}
    return out


# --- ② 고르는 방식 ------------------------------------------------------------------------------
def selection_scores(table: dict[str, dict[str, dict[str, Any]]], weight_sets: dict[str, dict[str, float]]) -> dict[str, dict[str, dict[str, float]]]:
    """방식마다 {날: {종목: 점수}} — 높은 순으로 고름."""
    methods: dict[str, dict[str, dict[str, float]]] = {f"score_{name}": {} for name in weight_sets}
    methods.update({"mom12": {}, "lowvol": {}, "score_lowvol": {}})
    for day, stocks in table.items():
        current = {symbol: weighted_score(row["signals"], weight_sets["current"]) for symbol, row in stocks.items()}
        for name, weights in weight_sets.items():
            methods[f"score_{name}"][day] = {symbol: score for symbol, row in stocks.items()
                                             if (score := weighted_score(row["signals"], weights)) is not None}
        methods["mom12"][day] = {symbol: row["mom12"] for symbol, row in stocks.items() if row["mom12"] is not None}
        methods["lowvol"][day] = {symbol: -row["vol60"] for symbol, row in stocks.items() if row["vol60"] is not None}
        # 지금 점수 상위 15개 중 변동성 낮은 순
        top = sorted((symbol for symbol in current if current[symbol] is not None), key=lambda symbol: -current[symbol])[:15]
        methods["score_lowvol"][day] = {symbol: -stocks[symbol]["vol60"] for symbol in top if stocks[symbol]["vol60"] is not None}
    return methods


def sector_snapshots(scores: dict[str, dict[str, float]], names: dict[str, str], sectors: dict[str, str], top: int = TOP) -> list[dict[str, Any]]:
    """점수 순으로 고르되 분야마다 SECTOR_PICKS개까지(한 분야 쏠림 막기)."""
    snapshots = []
    for day in sorted(scores):
        ranked = sorted(scores[day].items(), key=lambda item: (-item[1], item[0]))
        if len(ranked) < top * 2:
            continue
        picked, used = [], {}
        for symbol, score in ranked:
            sector = sectors.get(symbol) or symbol
            if used.get(sector, 0) >= SECTOR_PICKS:
                continue
            used[sector] = used.get(sector, 0) + 1
            picked.append((symbol, score))
            if len(picked) == top:
                break
        items = [{"symbol": symbol, "name": names.get(symbol, symbol), "kind": "ai_pick", "evidence": score} for symbol, score in picked]
        snapshots.append({"date": day, "generated_at": f"{day} 08:00", "items": items})
    return snapshots


def breadth_map(series: dict[str, list[dict[str, Any]]], days: list[str], ma: int = BREADTH_MA) -> dict[str, dict[str, float]]:
    """시장 폭: 그날 종가 기준 표본 중 ma일선 위 종목 비율. prev = 전날까지(장 시작 전 판단), same = 그날까지(종가 판단)."""
    above: dict[str, list[int]] = {}
    for rows in series.values():
        closes = [(row["date"], row["close"]) for row in rows if row.get("close")]
        running = 0.0
        for index, (day, close) in enumerate(closes):
            running += close
            if index >= ma:
                running -= closes[index - ma][1]
            if index >= ma - 1:
                above.setdefault(day, []).append(1 if close > running / ma else 0)
    same = {day: sum(values) / len(values) for day, values in above.items() if len(values) >= 10}
    ordered = sorted(same)
    prev = {}
    for day in days:
        earlier = [known for known in ordered if known < day][-1:] if day not in same else None
        if earlier is None:
            position = ordered.index(day)
            earlier = ordered[position - 1:position] if position else []
        prev[day] = same[earlier[0]] if earlier else None
    return {"same": same, "prev": prev}


# --- 비교 운용(매달 출발 + 떼어 둔 기간) ------------------------------------------------------------------
def compare_methods(methods: list[dict[str, Any]], series: dict[str, list[dict[str, Any]]], index_rows: list[dict[str, Any]],
                    spans: dict[str, tuple[str, str]], market: str, base: str, progress=lambda text: None, label: str = "",
                    window: int = WINDOW_DAYS, step: int = WINDOW_STEP) -> dict[str, Any]:
    """methods = [{key, label, snapshots, options}]. 떼어 둔 기간 전에서 매달 출발 1년 운용 비교 + 떼어 둔 기간 한 번 운용."""
    capital = CAPITAL[market]
    closes = {row["date"]: row["close"] for row in index_rows}
    base_days = [snapshot["date"] for snapshot in methods[0]["snapshots"] if snapshot["date"] < spans["holdout"][0]]
    starts = list(range(0, len(base_days) - window + 1, step))
    results: dict[str, list[dict[str, float]]] = {method["key"]: [] for method in methods}
    index_returns, windows = [], []

    def run(method: dict[str, Any], first: str, last: str) -> list[dict[str, Any]] | None:
        if method.get("index"):
            return _index_points(index_rows, first, last, capital)
        chunk = [snapshot for snapshot in method["snapshots"] if first <= snapshot["date"] <= last]
        if method.get("every"):
            chunk = chunk[::method["every"]]
        if not chunk:
            return None
        rows = [row for row in index_rows if row["date"] <= last]
        book, _, _ = run_book(series, rows, chunk, market, **method.get("options", {}))
        return [{"date": point["date"], "value": point["value"]} for point in book.series] if book is not None and book.series else None

    for count, start in enumerate(starts):
        if count % 5 == 0:
            progress(f"{label} 출발일 바꿔 보는 중({count}/{len(starts)})")
        first, last = base_days[start], base_days[min(len(base_days) - 1, start + window - 1)]
        points = {method["key"]: run(method, first, last) for method in methods}
        if any(not value for value in points.values()):
            continue
        for key, value in points.items():
            results[key].append(_window_result(value, capital))
        before = [day for day in closes if day < first]
        index_returns.append(closes[last] / closes[max(before)] - 1 if before else None)
        windows.append({"start": first, "end": last})
    labels = {method["key"]: method["label"] for method in methods}
    summary = _summarize_windows(results, index_returns, windows, base, labels, [method["key"] for method in methods], window, step)
    progress(f"{label} 떼어 둔 기간 계산 중")
    first, last = spans["holdout"]
    before = [day for day in closes if day < first]
    holdout_index = closes[last] / closes[max(before)] - 1 if before and last in closes else None
    holdout = {}
    for method in methods:
        points = run(method, first, last)
        if points:
            stats = series_stats(points, capital)
            holdout[method["key"]] = {"total": stats.get("total"), "max_drawdown": stats.get("max_drawdown"),
                                      "excess": round(stats["total"] - holdout_index, 4) if stats.get("total") is not None and holdout_index is not None else None}
    for row in summary.get("rows", []):
        row["holdout"] = holdout.get(row["key"])
    return {**summary, "holdout_span": list(spans["holdout"]), "holdout_index": round(holdout_index, 4) if holdout_index is not None else None}


def improve_study(series: dict[str, list[dict[str, Any]]], names: dict[str, str], sectors: dict[str, str],
                  index_rows: list[dict[str, Any]], market: str, progress=lambda text: None,
                  window: int = WINDOW_DAYS, step: int = WINDOW_STEP, holdout: int = HOLDOUT_DAYS) -> dict[str, Any]:
    progress("날마다 근거 신호 계산 중")
    table = factor_table(series)
    days = sorted(day for day, stocks in table.items() if len(stocks) >= TOP * 2)
    if len(days) < 200:
        return {"error": "검증할 기간이 너무 짧습니다."}
    table = {day: table[day] for day in days}
    spans = periods(days, holdout)
    forward = Forward(series, index_rows)
    progress("① 근거별 성적·가중치 계산 중")
    factors = factor_study(table, forward, spans)
    current = {key: WEIGHTS.get(key, 0.0) for key in TECHNICAL_KEYS}
    weight_sets = {"current": current, "fitted": factors["fitted"],
                   "fitted_pos": {key: max(0.0, value) for key, value in factors["fitted"].items()},
                   "equal": {key: 1.0 for key in TECHNICAL_KEYS}}
    quality = score_quality(table, forward, spans, weight_sets)
    weight_labels = {"current": "지금 가중치", "fitted": "맞춘 가중치(거꾸로 된 근거는 뒤집어 씀)", "fitted_pos": "맞춘 가중치(+만, 거꾸로 된 근거는 뺌)",
                     "equal": "모두 같은 가중치"}
    progress("② 고르는 방식 준비 중")
    scores = selection_scores(table, weight_sets)
    snaps = {key: snapshots_from_scores(value, names) for key, value in scores.items()}
    snaps["sector"] = sector_snapshots(scores["score_current"], names, sectors)
    simple = {"decide": False}
    selection_methods = [
        {"key": "score_current", "label": "근거 점수 상위 5(지금)", "snapshots": snaps["score_current"], "options": simple},
        {"key": "score_fitted", "label": "맞춘 가중치 점수 상위 5", "snapshots": snaps["score_fitted"], "options": simple},
        {"key": "score_fitted_pos", "label": "맞춘 가중치(+만) 점수 상위 5", "snapshots": snaps["score_fitted_pos"], "options": simple},
        {"key": "score_equal", "label": "같은 가중치 점수 상위 5", "snapshots": snaps["score_equal"], "options": simple},
        {"key": "mom12", "label": "12개월 모멘텀 상위 5(최근 1달 제외)", "snapshots": snaps["mom12"], "options": simple},
        {"key": "lowvol", "label": "변동성 낮은 5", "snapshots": snaps["lowvol"], "options": simple},
        {"key": "score_lowvol", "label": "점수 상위 15 중 변동성 낮은 5", "snapshots": snaps["score_lowvol"], "options": simple},
        {"key": "sector", "label": "점수 순, 분야마다 1종목씩 5", "snapshots": snaps["sector"], "options": simple},
        {"key": "index", "label": "지수 그대로 보유", "snapshots": snaps["score_current"], "index": True},
    ]
    # 고를 종목이 없는 방식(예: 맞춘 가중치가 모두 −라 '+만' 남기면 근거가 하나도 없음)은 빼고 비교(한 방식이 비면 출발일 비교 전체가 비지 않게)
    skipped = [method["label"] for method in selection_methods if not method.get("index") and len(method["snapshots"]) < len(snaps["score_current"]) // 2]
    selection_methods = [method for method in selection_methods if method["label"] not in skipped]
    selection = compare_methods(selection_methods, series, index_rows, spans, market, "score_current", progress, "②", window, step)
    selection["skipped"] = skipped
    progress("③ 시장 폭 약세장 기준 준비 중")
    breadth = breadth_map(series, sorted({row["date"] for row in index_rows}))
    full_rules = frozenset(TESTED_RULES) & live_rules(market)
    weak_methods = [{"key": f"weak_{rule}", "label": label, "snapshots": snaps["score_current"],
                     "options": {"rules": full_rules, "ctx_options": {"weak_rule": rule, "breadth": breadth}}}
                    for rule, label in (("ma60", "지수 60일선 아래(지금)"), ("ma60_falling", "60일선 아래 + 60일선 하락"),
                                        ("breadth40", f"표본 중 {BREADTH_MA}일선 위 종목 40% 미만"), ("breadth50", f"표본 중 {BREADTH_MA}일선 위 종목 50% 미만"),
                                        ("breadth40+ma60", "60일선 아래이면서 50일선 위 종목 40% 미만"))]
    weak = compare_methods(weak_methods, series, index_rows, spans, market, "weak_ma60", progress, "③", window, step)
    latest = max(breadth["same"]) if breadth["same"] else None
    return {
        "spans": {name: list(span) for name, span in spans.items()}, "universe": len(series), "days": len(days),
        "factors": factors["rows"], "fit_last": factors["fit_last"],
        "quality": [{"key": name, "label": weight_labels[name], "weights": weight_sets[name], **quality[name]} for name in weight_sets],
        "selection": selection, "weak": weak, "breadth_now": round(breadth["same"][latest], 3) if latest else None, "breadth_day": latest,
    }


# --- 백그라운드 작업 ------------------------------------------------------------------------------
def _key(market: str, size: int) -> str:
    return f"val:improve:v2:{market}:{size}:{datetime.now(KST).date().isoformat()}"


async def get_improve(market: str, size: int) -> dict[str, Any] | None:
    return await get_json(_key(market, size))


async def run_improve(api: Any, market: str, size: int) -> None:
    key = _key(market, size)
    state = {"status": "running", "progress": "종목 표본을 고르는 중", "market": market.upper(), "size": size,
             "started_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}
    await set_json(key, state, RESULT_TTL)
    try:
        universe = await build_universe(api, market, size=size, per_sector=max(3, size // 20))
        names = {row["symbol"]: row["name"] for row in universe}
        sectors = {row["symbol"]: row.get("sector") or "" for row in universe}
        await set_json(key, {**state, "progress": f"과거 주가를 모으는 중({len(universe)}종목)"}, RESULT_TTL)
        series = await _load_candles(api, [row["symbol"] for row in universe])
        index_symbol, index_name = MARKET_GAUGES[market.upper()][0]
        index_rows = (await _load_candles(api, [index_symbol]))[index_symbol]
        loop = asyncio.get_running_loop()

        def progress(text: str) -> None:
            asyncio.run_coroutine_threadsafe(set_json(key, {**state, "progress": text}, RESULT_TTL), loop)

        result = await asyncio.to_thread(improve_study, series, names, sectors, index_rows, market.upper(), progress)
        await set_json(key, {**state, **result, "status": "error" if result.get("error") else "done", "index_name": index_name,
                             "progress": result.get("error") or "완료", "finished_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}, RESULT_TTL)
    except Exception as error:
        logger.exception("improve study failed: %s %s", market, size)
        await set_json(key, {**state, "status": "error", "progress": f"실패: {type(error).__name__}"}, 10 * 60)
