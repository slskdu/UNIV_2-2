"""학술대회 논문용 롤링 검증(12-12): 거래비용 모델을 넣어 12-03 전략 후보 비교와 같은 틀로 다시 계산합니다.

- 틀: 시뮬레이션 표본 60종목의 약 5년 일봉, 매달(21거래일) 출발하는 1년(250거래일) 운용(app/validation.strategy_study와 같음).
- 방식: 국장 = 판단 모듈(지금 운용)·단순 방식·석 달마다 10종목 교체·코스피 보유(+ 추천 근거 약화 매도 켠 판단 모듈)
        미장 = 판단 모듈·단순 방식·S&P 50%+단순 10종목·S&P 500(SPY) 보유
- 비용: 없음 / 기존 왕복 0.3% 고정 / 기본(수수료·증권거래세(매도일 연도 세율)·슬리피지·SEC fee·환전) / 기본의 2배.
- 운용 중인 자동 운용 포트폴리오의 설정·장부는 읽지도 바꾸지도 않습니다(서버 Redis에서 덤프한 일봉만 씀).

실행: py -m app.paper_study report_final/paper  (data/paper_KR.json·paper_US.json을 읽어 같은 폴더에 CSV·PNG·결과 요약)
"""
from __future__ import annotations

import csv
import json
import math
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from .decision import live_rules
from .exit_signals import MANAGED_TRAIL, TRAIL_ARM
from .managed import Book, replay_book
from .simulation import MIN_HISTORY
from .validation import (CAPITAL, TESTED_RULES, TOP, WINDOW_DAYS, WINDOW_STEP, block_bootstrap, block_bootstrap_p, daily_scores, holm,
                         snapshots_from_scores)

# --- 거래비용 모델 -------------------------------------------------------------------------------
# 증권거래세(코스피 = 거래세 + 농어촌특별세 0.15%, 코스닥 = 거래세만 — 두 시장 합계가 해마다 같음). 매도한 날의 연도 세율.
KR_SELL_TAX = {2021: 0.0023, 2022: 0.0023, 2023: 0.0020, 2024: 0.0018, 2025: 0.0015, 2026: 0.0020}
SOURCES = [
    ("국내 수수료 0.015%(KRX 체결, 2026-07부터 무료 이벤트 종료 뒤 기본)", "토스증권 수수료 안내 정리(녹색경제신문 2026-06 '7월 달라지는 증권사 수수료', "
     "yunimam.com '토스증권 수수료 체계 2026년 5월 기준')", "2026-12-12 확인"),
    ("국내 유관기관 제비용 약 0.0036%", "토스증권 수수료 정리 글(knowmoney.kr, ttegl.com 2026)", "2026-12-12 확인"),
    ("증권거래세 연도별 합계 2021·2022 0.23%, 2023 0.20%, 2024 0.18%, 2025 0.15%, 2026 0.20%",
     "2022-12 세법 개정 합의(뉴시스·이투데이 2022-12-22), EY Global Tax News 2023-01, 2026 환원(아시아경제 2025-12-01 시행령 입법예고)", "2026-12-12 확인"),
    ("미장 수수료 매수·매도 각 0.1%", "토스증권 해외주식 수수료 정리(foxcg.com, elivo.co.kr 2026)", "2026-12-12 확인"),
    ("SEC fee 매도 대금의 0.00206%", "토스증권 해외주식 수수료 정리(tilnote.io 2026)", "2026-12-12 확인"),
    ("환전 스프레드 약 0.05%(정규 시간 95% 우대)", "토스 환전 우대 정리(sanhwabi.com, tilnote.io 2026)", "2026-12-12 확인"),
    ("슬리피지 한쪽 0.05%", "가정(시가 체결·대형주 표본). 2배 비용으로 민감도 확인", "-"),
]


@dataclass(frozen=True)
class CostModel:
    """한쪽 매매 비용률. 2배 비용 등은 scale로(세금까지 모두 곱함 — 민감도 확인용)."""
    key: str
    label: str
    commission: float = 0.0     # 매수·매도 각각
    slippage: float = 0.0       # 매수·매도 각각
    sell_tax: dict[int, float] = field(default_factory=dict)  # 국장 매도(연도별)
    sec_fee: float = 0.0        # 미장 매도
    fx: float = 0.0             # 환전 한 번(미장)
    fx_per_trade: bool = False  # True면 매매마다 원화↔달러 환전(토스 '원화로 주문'), False면 처음·끝에 한 번씩
    flat: float | None = None   # 기존 검증처럼 왕복 고정(한쪽 = flat/2)
    scale: float = 1.0

    def _tax(self, day: str) -> float:
        if not self.sell_tax:
            return 0.0
        year = int(day[:4])
        known = sorted(self.sell_tax)
        return self.sell_tax.get(year, self.sell_tax[known[0]] if year < known[0] else self.sell_tax[known[-1]])

    def buy_rate(self, day: str) -> float:
        if self.flat is not None:
            return self.flat / 2 * self.scale
        return (self.commission + self.slippage + (self.fx if self.fx_per_trade else 0.0)) * self.scale

    def sell_rate(self, day: str, etf: bool = False) -> float:
        """etf=True: 지수 보유(ETF)는 증권거래세 면제(국장)."""
        if self.flat is not None:
            return self.flat / 2 * self.scale
        tax = 0.0 if etf else self._tax(day)
        return (self.commission + self.slippage + tax + self.sec_fee + (self.fx if self.fx_per_trade else 0.0)) * self.scale

    def once_fx(self) -> float:
        """처음·끝에 한 번씩 환전하는 비용률(매매마다 환전이면 0)."""
        return 0.0 if self.flat is not None or self.fx_per_trade else self.fx * self.scale

    def round_trip(self, day: str) -> float:
        return self.buy_rate(day) + self.sell_rate(day)


def cost_models(market: str, settings: dict[str, Any] | None = None) -> list[CostModel]:
    """비용 없음·기존 왕복 0.3%·기본·기본 2배. settings로 기본값을 바꿀 수 있음(PAPER_COSTS 환경 변수 JSON 또는 인자)."""
    settings = settings or {}
    if market == "KR":
        base = CostModel("base", "기본 비용", commission=settings.get("kr_commission", 0.00015 + 0.000036),
                         slippage=settings.get("slippage", 0.0005), sell_tax=settings.get("kr_sell_tax", KR_SELL_TAX))
    else:
        base = CostModel("base", "기본 비용", commission=settings.get("us_commission", 0.001), slippage=settings.get("slippage", 0.0005),
                         sec_fee=settings.get("sec_fee", 0.0000206), fx=settings.get("fx", 0.0005),
                         fx_per_trade=settings.get("fx_per_trade", False))
    return [replace(base, key="zero", label="비용 없음", scale=0.0),
            CostModel("flat03", "기존 왕복 0.3% 고정", flat=0.003),
            base,
            replace(base, key="double", label="기본 비용 2배", scale=2.0)]


def cost_book(model: CostModel):
    """매수·매도·평가에 model의 비용률을 쓰는 장부(Book의 cost/2 자리를 날짜별 비용률로)."""

    class CostBook(Book):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **kwargs)
            self.model = model
            self.liquidation = 0.0
            self.bought = 0.0  # 산 금액 합(회전율)

        def buy(self, symbol, name, budget, price, day, reason, when=None, weight=None, theme=""):
            self.cost = 2 * model.buy_rate(day)
            self.liquidation = model.sell_rate(day)
            done = super().buy(symbol, name, budget, price, day, reason, when, weight, theme)
            if done:
                self.bought += self.held[symbol]["shares"] * price
            return done

        def sell(self, symbol, price, day, reason, when=None):
            self.cost = 2 * model.sell_rate(day)
            self.liquidation = model.sell_rate(day)
            return super().sell(symbol, price, day, reason, when)

        def value(self) -> float:
            return self.cash + sum(item["shares"] * item.get("last_price", item["buy_price"]) * (1 - self.liquidation)
                                   for item in self.held.values())

        def mark(self, day, ctx=None, when=None):
            self.liquidation = model.sell_rate(day)
            super().mark(day, ctx, when)

    return CostBook


# --- 방식 ------------------------------------------------------------------------------------------
QUARTER = 63


def paper_methods(market: str) -> list[dict[str, Any]]:
    full = frozenset(TESTED_RULES) & live_rules(market)
    methods = [{"key": "decision", "label": "판단 모듈(지금 운용)", "book": {"rules": full}},
               {"key": "simple", "label": "단순 방식(5종목)", "book": {"decide": False}}]
    if market == "KR":
        methods += [{"key": "quarterly10", "label": "석 달마다 10종목 교체", "book": {"decide": False, "rotate": True, "trail": 1.0},
                     "top": 10, "every": QUARTER},
                    {"key": "index", "label": "코스피 보유", "derive": ("index",)},
                    {"key": "decision_thesis", "label": "판단 모듈 + 추천 근거 약화 매도", "book": {"rules": full | {"thesis"}}, "extra": True}]
    else:
        methods += [{"key": "simple_top10", "label": "단순 방식(10종목)", "book": {"decide": False}, "top": 10, "hidden": True},
                    {"key": "top10_idx50", "label": "S&P 50% + 단순 10종목", "derive": ("blend", "simple_top10", 0.5)},
                    {"key": "index", "label": "S&P 500 보유", "derive": ("index",)}]
    return methods


def _run(series: dict[str, list[dict[str, Any]]], rows: list[dict[str, Any]], chunk: list[dict[str, Any]], market: str,
         model: CostModel, decide: bool = True, rules: frozenset[str] | None = None, rotate: bool = False, trail: float | None = None) -> Book | None:
    """app/validation.run_book과 같은 설정(지금 실제 운용), 비용만 model로."""
    trail = MANAGED_TRAIL[market] if trail is None else trail
    first = chunk[0]
    picks = [item for item in first["items"] if item["kind"] == "ai_pick"]
    calendar = sorted({row["date"] for row in rows if row["date"] >= first["date"]})
    created = max((row["date"] for row in rows if row["date"] < first["date"]), default=first["date"])
    portfolio = {"id": "paper", "market": market, "source": "ai", "created_date": created, "capital": CAPITAL[market],
                 "picks": [{"symbol": item["symbol"], "name": item["name"], "weight": 1 / len(picks)} for item in picks]}
    book = replay_book(portfolio, series, rows, chunk, calendar[-1], 0.0, trail, TRAIL_ARM, rotate, decide=decide, rules=rules,
                       book_factory=cost_book(model))
    return None if isinstance(book, dict) else book


def index_points(index_rows: list[dict[str, Any]], start: str, end: str, capital: float, model: CostModel) -> list[dict[str, Any]]:
    """start 직전 종가에 지수(ETF)를 사서 end까지 보유. 평가액은 팔 때 비용(국장 ETF는 거래세 면제)을 뺀 값."""
    rows = [row for row in index_rows if row["date"] <= end]
    before = [row for row in rows if row["date"] < start]
    if not before:
        return []
    base = before[-1]["close"] * (1 + model.buy_rate(before[-1]["date"]))
    return [{"date": row["date"], "value": capital * row["close"] / base * (1 - model.sell_rate(row["date"], etf=True))}
            for row in rows if row["date"] >= start]


def blend(a: list[dict[str, Any]], b: list[dict[str, Any]], share_b: float) -> list[dict[str, Any]]:
    other = {point["date"]: point["value"] for point in b}
    return [{"date": point["date"], "value": (1 - share_b) * point["value"] + share_b * other[point["date"]]} for point in a if point["date"] in other]


def window_metrics(points: list[dict[str, Any]], capital: float, fx_once: float = 0.0) -> dict[str, float | None]:
    """1년 수익(처음·끝 환전 반영), 최대 낙폭, 연 변동성, 샤프(무위험 0), 칼마(수익 ÷ |최대 낙폭|)."""
    values = [capital] + [point["value"] for point in points]
    peak, worst = 0.0, 0.0
    for value in values:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    returns = [values[i] / values[i - 1] - 1 for i in range(1, len(values)) if values[i - 1]]
    mean = sum(returns) / len(returns) if returns else 0.0
    sd = math.sqrt(sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)) if len(returns) > 1 else 0.0
    total = values[-1] / capital * (1 - fx_once) ** 2 - 1
    return {"total": total, "max_drawdown": worst, "volatility": sd * math.sqrt(252) if sd else 0.0,
            "sharpe": mean / sd * math.sqrt(252) if sd else None, "calmar": total / abs(worst) if worst < 0 else None}


def run_window(series: dict[str, list[dict[str, Any]]], index_rows: list[dict[str, Any]], snaps: dict[int, list[dict[str, Any]]],
               methods: list[dict[str, Any]], market: str, model: CostModel, first: str, end: str) -> dict[str, dict[str, Any]] | None:
    """출발일 first~end 한 번 운용의 방식별 결과(수익·낙폭·변동성·샤프·칼마·매매 수·회전율)."""
    capital = CAPITAL[market]
    rows = [row for row in index_rows if row["date"] <= end]
    points: dict[str, list[dict[str, Any]]] = {}
    out: dict[str, dict[str, Any]] = {}
    for method in methods:
        if "book" not in method:
            continue
        chunk = [snapshot for snapshot in snaps[method.get("top", TOP)] if first <= snapshot["date"] <= end]
        if method.get("every"):
            chunk = chunk[::method["every"]]
        book = _run(series, rows, chunk, market, model, **method["book"])
        if book is None or not book.series:
            return None
        points[method["key"]] = [{"date": point["date"], "value": point["value"]} for point in book.series]
        average = sum(point["value"] for point in points[method["key"]]) / len(points[method["key"]])
        out[method["key"]] = {"trades": len(book.trades), "turnover": book.bought / average if average else None}
    for method in methods:
        kind = method.get("derive")
        if not kind:
            continue
        if kind[0] == "index":
            points[method["key"]] = index_points(index_rows, first, end, capital, model)
            out[method["key"]] = {"trades": 1, "turnover": 1.0}
        else:
            _, source, share = kind
            idx = points.get("index") or index_points(index_rows, first, end, capital, model)
            points[method["key"]] = blend(points[source], idx, share)
            out[method["key"]] = {"trades": out[source]["trades"], "turnover": (out[source]["turnover"] or 0) * (1 - share) + share}
    for key, values in points.items():
        if not values:
            return None
        out[key].update(window_metrics(values, capital, model.once_fx()))
    return out


# --- 병렬 계산(출발일 × 비용) ------------------------------------------------------------------------
_STATE: dict[str, Any] = {}


def _init(state: dict[str, Any]) -> None:
    _STATE.update(state)


def _task(job: tuple[str, int, str, str]) -> tuple[str, int, dict[str, dict[str, Any]] | None]:
    cost_key, position, first, end = job
    model = next(item for item in _STATE["models"] if item.key == cost_key)
    return cost_key, position, run_window(_STATE["series"], _STATE["index_rows"], _STATE["snaps"], _STATE["methods"],
                                          _STATE["market"], model, first, end)


def load_dump(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        dump = json.load(handle)
    candles = dump["candles"]
    index_rows = candles.pop(dump["index_symbol"])
    names = {row["symbol"]: row["name"] for row in dump["universe"]}
    series = {symbol: rows for symbol, rows in candles.items() if len(rows) > MIN_HISTORY}  # validation._load_candles와 같은 기준
    full_days = len(index_rows)
    return {"series": series, "names": names, "index_rows": index_rows, "index_name": dump["index_name"],
            "dropped": sorted(set(candles) - set(series)), "partial": sorted(symbol for symbol, rows in series.items() if len(rows) < full_days * 0.95),
            "universe": len(dump["universe"])}


def compute(market: str, data: dict[str, Any], models: list[CostModel], workers: int | None = None,
            window: int = WINDOW_DAYS, step: int = WINDOW_STEP, progress=print) -> dict[str, Any]:
    started = time.time()
    progress(f"{market}: 날마다 근거 점수 매기는 중")
    scores = daily_scores(data["series"])
    methods = paper_methods(market)
    snaps = {top: snapshots_from_scores(scores, data["names"], top) for top in sorted({method.get("top", TOP) for method in methods})}
    base = snaps[TOP]
    starts = list(range(0, len(base) - window + 1, step))
    windows = [(base[start]["date"], base[start + window - 1]["date"]) for start in starts]
    jobs = [(model.key, position, first, end) for model in models for position, (first, end) in enumerate(windows)]
    state = {"series": data["series"], "index_rows": data["index_rows"], "snaps": snaps, "methods": methods, "market": market, "models": models}
    results: dict[str, list[Any]] = {model.key: [None] * len(windows) for model in models}
    progress(f"{market}: 출발일 {len(windows)}번 × 비용 {len(models)}가지 = {len(jobs)}개 계산")
    with ProcessPoolExecutor(max_workers=workers or max(1, (os.cpu_count() or 2) - 2), initializer=_init, initargs=(state,)) as pool:
        for count, (cost_key, position, result) in enumerate(pool.map(_task, jobs, chunksize=1), 1):
            results[cost_key][position] = result
            if count % 20 == 0:
                progress(f"{market}: {count}/{len(jobs)}")
    complete = [position for position in range(len(windows)) if all(results[model.key][position] for model in models)]
    return {"market": market, "methods": methods, "windows": [windows[position] for position in complete],
            "results": {key: [values[position] for position in complete] for key, values in results.items()},
            "skipped_windows": len(windows) - len(complete), "days": len(base), "first_day": base[0]["date"], "last_day": base[-1]["date"],
            "seconds": round(time.time() - started, 1), "window": window, "step": step}


# --- 요약 ------------------------------------------------------------------------------------------
P_REPS = 5000
SEED = 7


def quantile(values: list[float], share: float) -> float | None:
    """선형 보간 분위수(numpy percentile 기본과 같음)."""
    ordered = sorted(values)
    if not ordered:
        return None
    spot = share * (len(ordered) - 1)
    low = math.floor(spot)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (spot - low)


def _mean(values: list[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def summarize(run: dict[str, Any], cost_key: str, positions: list[int] | None = None) -> list[dict[str, Any]]:
    """비용 cost_key의 방식별 요약(positions로 출발일 일부만). 지수 대비 초과수익 p값은 블록 부트스트랩(블록 = 겹치는 출발일 수),
    Holm 보정은 추가 비교(근거 약화 매도 켠 판단 모듈) 빼고 지수 말고 방식끼리 한 묶음."""
    windows = run["results"][cost_key]
    positions = list(range(len(windows))) if positions is None else positions
    windows = [windows[position] for position in positions]
    block = max(1, round(run["window"] / run["step"]))
    index = [window["index"]["total"] for window in windows]
    rows = []
    for method in run["methods"]:
        if method.get("hidden"):
            continue
        key = method["key"]
        totals = [window[key]["total"] for window in windows]
        excess = [value - base for value, base in zip(totals, index)]
        ci = block_bootstrap(excess, block) if key != "index" else None
        rows.append({
            "key": key, "label": method["label"], "extra": bool(method.get("extra")), "count": len(totals),
            "min": min(totals), "p25": quantile(totals, 0.25), "median": quantile(totals, 0.5), "p75": quantile(totals, 0.75), "max": max(totals),
            "mean": sum(totals) / len(totals),
            "beat_index": None if key == "index" else sum(1 for value in excess if value > 0) / len(excess),
            "median_excess": None if key == "index" else quantile(excess, 0.5),
            "mean_excess": None if key == "index" else sum(excess) / len(excess),
            "median_excess_ci90": ci["median"] if ci else None,
            "p_value": None if key == "index" else block_bootstrap_p(excess, block, P_REPS, SEED),
            "median_drawdown": quantile([window[key]["max_drawdown"] for window in windows], 0.5),
            "trades_per_year": _mean([window[key]["trades"] for window in windows]),
            "turnover": _mean([window[key]["turnover"] for window in windows]),
            "median_volatility": quantile([window[key]["volatility"] for window in windows], 0.5),
            "median_sharpe": quantile([window[key]["sharpe"] for window in windows if window[key]["sharpe"] is not None], 0.5),
            "median_calmar": quantile([window[key]["calmar"] for window in windows if window[key]["calmar"] is not None], 0.5),
        })
    family = [row for row in rows if row["p_value"] is not None and not row["extra"]]
    for row, adjusted in zip(family, holm([row["p_value"] for row in family])):
        row["p_holm"] = adjusted
    return rows


def breakeven(rows_by_cost: dict[str, list[dict[str, Any]]], base_round_trip: float) -> list[dict[str, Any]]:
    """초과수익 중앙값이 0이 되는 비용 배수(비용 없음 0·기본 1·2배 2 사이 선형 보간, 밖이면 1~2배 기울기로 외삽)."""
    out = []
    for row in rows_by_cost["base"]:
        if row["key"] == "index":
            continue
        points = [(scale, next(item["median_excess"] for item in rows_by_cost[key] if item["key"] == row["key"]))
                  for scale, key in ((0.0, "zero"), (1.0, "base"), (2.0, "double"))]
        scale, note = None, ""
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            if y0 >= 0 > y1 or y0 <= 0 < y1:
                scale = x0 + (x1 - x0) * y0 / (y0 - y1)
                break
        if scale is None:
            (x0, y0), (x1, y1) = points[1], points[2]
            if points[0][1] <= 0 and y0 <= 0 and y1 <= 0:
                note = "비용 없어도 지수 못 이김"
            elif y1 < y0:
                scale, note = x0 + (x1 - x0) * y0 / (y0 - y1), "2배 넘어 외삽"
            else:
                note = "비용이 늘어도 줄지 않음"
        out.append({"key": row["key"], "label": row["label"], "median_excess_zero": points[0][1], "median_excess_base": points[1][1],
                    "median_excess_double": points[2][1], "breakeven_scale": scale,
                    "breakeven_round_trip": scale * base_round_trip if scale is not None else None, "note": note})
    return out


def split_study(run: dict[str, Any], cost_key: str = "base", train_share: float = 0.6) -> dict[str, Any]:
    """앞 3년(train_share)에 끝난 출발과 뒤 2년에 시작한 출발로 나눠: 앞에서 고른 '근거 약화 매도 켬/끔'을 뒤에서 확인."""
    from datetime import date

    windows = run["windows"]
    # 나누는 날 = 전체 기간(첫 추천일~마지막 추천일)의 train_share 지점
    first_day, last_day = date.fromisoformat(run["first_day"]), date.fromisoformat(run["last_day"])
    split = (first_day + (last_day - first_day) * train_share).isoformat()
    train = [position for position, (first, end) in enumerate(windows) if end <= split]
    test = [position for position, (first, end) in enumerate(windows) if first >= split]
    out: dict[str, Any] = {"split": split, "train_count": len(train), "test_count": len(test)}
    if not train or not test:
        return out
    out["train"] = summarize(run, cost_key, train)
    out["test"] = summarize(run, cost_key, test)
    keys = {row["key"] for row in out["train"]}
    if {"decision", "decision_thesis"} <= keys:
        median = {row["key"]: row["median"] for row in out["train"]}
        chosen = "decision" if median["decision"] >= median["decision_thesis"] else "decision_thesis"
        test_median = {row["key"]: row["median"] for row in out["test"]}
        out["thesis_choice"] = {"chosen_in_train": chosen, "train_median_off": median["decision"], "train_median_on": median["decision_thesis"],
                                "test_median_off": test_median["decision"], "test_median_on": test_median["decision_thesis"],
                                "holds_in_test": (test_median["decision"] >= test_median["decision_thesis"]) == (chosen == "decision")}
    return out


# --- 내보내기 --------------------------------------------------------------------------------------
def _pct(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value * 100:+.{digits}f}%"


def _num(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _p(value: float | None) -> str:
    return "—" if value is None else ("<0.001" if value < 0.001 else f"{value:.3f}")


def write_csv(path: str, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    columns: list[str] = []
    for row in rows:
        columns += [key for key in row if key not in columns]
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: (json.dumps(value) if isinstance(value, (list, dict)) else value) for key, value in row.items()})


def markdown_table(rows: list[dict[str, Any]], market_name: str) -> str:
    head = ("| 방식 | 최소 | 25% | 중앙값 | 75% | 최대 | 지수보다 나은 비율 | 초과수익 중앙값 | 초과수익 평균 | p값 | Holm p | 최대 낙폭 중앙값 | "
            "1년 매매 횟수 | 회전율 | 샤프 중앙값 | 칼마 중앙값 |")
    lines = [head, "|" + "---|" * 16]
    for row in rows:
        if row["extra"]:
            continue
        beat = "—" if row["beat_index"] is None else f"{row['beat_index'] * 100:.0f}%"
        lines.append(f"| {row['label']} | {_pct(row['min'])} | {_pct(row['p25'])} | {_pct(row['median'])} | {_pct(row['p75'])} | {_pct(row['max'])} | "
                     f"{beat} | {_pct(row['median_excess'])} | {_pct(row['mean_excess'])} | "
                     f"{_p(row['p_value'])} | {_p(row.get('p_holm'))} | {_pct(row['median_drawdown'])} | {_num(row['trades_per_year'], 1)} | "
                     f"{_num(row['turnover'], 2)} | {_num(row['median_sharpe'])} | {_num(row['median_calmar'])} |")
    return "\n".join(lines)


TABLE1 = {"KR": ("decision", "simple", "quarterly10", "index"), "US": ("decision", "simple", "index")}
TABLE1_MARKET = {"KR": "국장", "US": "미장"}


def table1_rows(md: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """논문 표 1(계획서 형식): 시장·방식별 비용 0과 기본 비용의 1년 수익 중앙값, 기본 비용의 지수보다 나은 비율·낙폭·p값."""
    rows = []
    for item in md:
        zero = {row["key"]: row for row in item["rows_by_cost"]["zero"]}
        base = {row["key"]: row for row in item["rows_by_cost"]["base"]}
        for key in TABLE1.get(item["market"], ()):
            rows.append({"market": TABLE1_MARKET[item["market"]], "key": key, "label": base[key]["label"],
                         "median_zero": zero[key]["median"], "median_base": base[key]["median"], "beat_index": base[key]["beat_index"],
                         "median_drawdown": base[key]["median_drawdown"], "p_value": base[key]["p_value"]})
    return rows


TABLE2 = {"KR": ("decision", "decision_thesis", "simple", "quarterly10", "index"), "US": ("decision", "simple", "top10_idx50", "index")}


def table2_rows(splits: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """논문 표 2: 앞 3년·뒤 2년 방식별 1년 수익 중앙값과 지수보다 나은 비율(국장은 근거 약화 매도 켠 판단 모듈 포함)."""
    rows = []
    for market, split in splits.items():
        train = {row["key"]: row for row in split.get("train", [])}
        test = {row["key"]: row for row in split.get("test", [])}
        for key in TABLE2.get(market, ()):
            if key not in train or key not in test:
                continue
            rows.append({"market": TABLE1_MARKET[market], "key": key, "label": train[key]["label"], "split": split["split"],
                         "train_count": split["train_count"], "test_count": split["test_count"],
                         "train_median": train[key]["median"], "train_beat": train[key]["beat_index"],
                         "test_median": test[key]["median"], "test_beat": test[key]["beat_index"]})
    return rows


def boxplot(runs: dict[str, dict[str, Any]], cost_key: str, path: str, title: str) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.family"] = ["Malgun Gothic", "AppleGothic", "NanumGothic", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    hatches = ["", "///", "...", "xxx", "\\\\\\"]
    fig, axes = plt.subplots(1, len(runs), figsize=(6 * len(runs), 4.6), sharey=True)
    for axis, (market, run) in zip(axes if len(runs) > 1 else [axes], runs.items()):
        methods = [method for method in run["methods"] if not method.get("hidden") and not method.get("extra")]
        data = [[window[method["key"]]["total"] * 100 for window in run["results"][cost_key]] for method in methods]
        parts = axis.boxplot(data, patch_artist=True, widths=0.6, medianprops={"color": "black", "linewidth": 1.6},
                             flierprops={"marker": "o", "markerfacecolor": "white", "markeredgecolor": "black", "markersize": 4})
        for patch, hatch, gray in zip(parts["boxes"], hatches, ("0.85", "1.0", "0.7", "1.0")):
            patch.set_facecolor(gray)
            patch.set_hatch(hatch)
            patch.set_edgecolor("black")
        axis.axhline(0, color="black", linewidth=0.6, linestyle="--")
        axis.set_xticks(range(1, len(methods) + 1), [method["label"].replace("(", "\n(") for method in methods], fontsize=9)
        axis.set_title("국장(KOSPI 비교)" if market == "KR" else "미장(S&P 500 비교)", fontsize=11)
        axis.grid(axis="y", color="0.85", linewidth=0.5)
    (axes[0] if len(runs) > 1 else axes).set_ylabel("1년 수익률(%)")
    fig.suptitle(title, fontsize=11)
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    plt.close(fig)


def cost_plot(breakevens: dict[str, list[dict[str, Any]]], path: str) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams["font.family"] = ["Malgun Gothic", "AppleGothic", "NanumGothic", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    styles = [("-", "o"), ("--", "s"), (":", "^"), ("-.", "D")]
    fig, axes = plt.subplots(1, len(breakevens), figsize=(6 * len(breakevens), 4.2), sharey=True)
    for axis, (market, rows) in zip(axes if len(breakevens) > 1 else [axes], breakevens.items()):
        for row, (line, marker) in zip(rows, styles):
            axis.plot([0, 1, 2], [row["median_excess_zero"] * 100, row["median_excess_base"] * 100, row["median_excess_double"] * 100],
                      color="black", linestyle=line, marker=marker, markerfacecolor="white", label=row["label"])
        axis.axhline(0, color="black", linewidth=0.6)
        axis.set_xticks([0, 1, 2], ["비용 없음", "기본 비용", "기본 2배"])
        axis.set_title("국장" if market == "KR" else "미장", fontsize=11)
        axis.grid(axis="y", color="0.85", linewidth=0.5)
        axis.legend(fontsize=8, frameon=False)
    (axes[0] if len(breakevens) > 1 else axes).set_ylabel("지수 대비 초과수익 중앙값(%p)")
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    plt.close(fig)


def main(folder: str) -> None:
    started = time.time()
    settings = json.loads(os.environ.get("PAPER_COSTS", "{}"))
    runs, info = {}, {"seed": SEED, "p_reps": P_REPS, "window_days": WINDOW_DAYS, "step_days": WINDOW_STEP, "settings_override": settings}
    try:
        info["commit"] = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=False).stdout.strip()
    except OSError:
        info["commit"] = None
    for market in ("KR", "US"):
        data = load_dump(os.path.join(folder, "data", f"paper_{market}.json"))
        models = cost_models(market, settings)
        runs[market] = compute(market, data, models)
        runs[market].update({"models": models, "dropped": data["dropped"], "partial": data["partial"], "universe": data["universe"],
                             "used": len(data["series"]), "index_name": data["index_name"]})
    rows_out, md, breakevens, splits, thesis, params = [], [], {}, {}, [], []
    for market, run in runs.items():
        rows_by_cost = {model.key: summarize(run, model.key) for model in run["models"]}
        for model in run["models"]:
            for row in rows_by_cost[model.key]:
                rows_out.append({"market": market, "cost": model.key, "cost_label": model.label, **row})
        base_model = next(model for model in run["models"] if model.key == "base")
        round_trip = base_model.round_trip(run["last_day"]) + 2 * base_model.once_fx()
        breakevens[market] = breakeven(rows_by_cost, round_trip)
        splits[market] = split_study(run)
        for model in run["models"]:
            params.append({"market": market, "cost": model.key, "label": model.label, **{key: value for key, value in asdict(model).items() if key not in {"key", "label"}},
                           "round_trip_last_day": model.round_trip(run["last_day"]) + 2 * model.once_fx()})
        if market == "KR":
            for model in run["models"]:
                median = {row["key"]: row for row in rows_by_cost[model.key]}
                thesis.append({"cost": model.key, "cost_label": model.label, "median_off": median["decision"]["median"],
                               "median_on": median["decision_thesis"]["median"], "diff_off_minus_on": median["decision"]["median"] - median["decision_thesis"]["median"],
                               "beat_index_off": median["decision"]["beat_index"], "beat_index_on": median["decision_thesis"]["beat_index"],
                               "trades_off": median["decision"]["trades_per_year"], "trades_on": median["decision_thesis"]["trades_per_year"]})
        md.append({"market": market, "rows_by_cost": rows_by_cost})
    write_csv(os.path.join(folder, "summary_by_cost.csv"), rows_out)
    write_csv(os.path.join(folder, "breakeven_cost.csv"), [{"market": market, **row} for market, rows in breakevens.items() for row in rows])
    write_csv(os.path.join(folder, "thesis_rule_effect_KR.csv"), thesis)
    write_csv(os.path.join(folder, "cost_parameters.csv"), params)
    write_csv(os.path.join(folder, "cost_sources.csv"), [{"item": item, "source": source, "checked": checked} for item, source, checked in SOURCES])
    split_rows = []
    for market, split in splits.items():
        for part in ("train", "test"):
            for row in split.get(part, []):
                split_rows.append({"market": market, "part": part, "split_date": split["split"], **row})
    write_csv(os.path.join(folder, "out_of_sample_split.csv"), split_rows)
    raw = []
    for market, run in runs.items():
        for model in run["models"]:
            for (first, end), window in zip(run["windows"], run["results"][model.key]):
                for key, values in window.items():
                    raw.append({"market": market, "cost": model.key, "start": first, "end": end, "method": key, **values})
    write_csv(os.path.join(folder, "windows_raw.csv"), raw)
    boxplot(runs, "base", os.path.join(folder, "fig1_boxplot_base_cost.png"), "매달 출발 1년 운용 수익률 분포(기본 거래비용 반영)")
    boxplot(runs, "zero", os.path.join(folder, "fig1b_boxplot_zero_cost.png"), "매달 출발 1년 운용 수익률 분포(거래비용 없음)")
    cost_plot(breakevens, os.path.join(folder, "fig2_cost_sensitivity.png"))
    info.update({market: {"windows": len(run["windows"]), "skipped_windows": run["skipped_windows"], "first_day": run["first_day"],
                          "last_day": run["last_day"], "universe": run["universe"], "used": run["used"], "dropped": run["dropped"],
                          "partial_history": run["partial"], "seconds": run["seconds"], "index_name": run["index_name"]} for market, run in runs.items()})
    info["splits"] = {market: {key: value for key, value in split.items() if key not in {"train", "test"}} for market, split in splits.items()}
    info["total_seconds"] = round(time.time() - started, 1)
    with open(os.path.join(folder, "run_info.json"), "w", encoding="utf-8") as handle:
        json.dump(info, handle, ensure_ascii=False, indent=2)
    names = {"KR": "국장(비교 지수: 코스피)", "US": "미장(비교 지수: S&P 500, SPY)"}
    text = ["# 롤링 검증 결과(거래비용 반영)", "",
            f"- 기간: 국장 {info['KR']['first_day']}~{info['KR']['last_day']}(출발 {info['KR']['windows']}번), "
            f"미장 {info['US']['first_day']}~{info['US']['last_day']}(출발 {info['US']['windows']}번), 매달(21거래일) 출발 1년(250거래일) 운용",
            f"- 표본: 국장 {info['KR']['used']}/{info['KR']['universe']}종목, 미장 {info['US']['used']}/{info['US']['universe']}종목"
            f"(빠짐: {', '.join(info['US']['dropped'] + info['KR']['dropped']) or '없음'} — 일봉 130일 미만)",
            "- 지수 대비 = 같은 출발일·같은 비용의 지수 보유(ETF로 보고 살 때·팔 때 비용, 국장 ETF는 거래세 면제)와의 차이",
            f"- p값: '초과수익 평균 > 0' 한쪽 검정, 순환 블록 부트스트랩(블록 12 = 겹치는 출발일 수, {P_REPS}번, 시드 {SEED}). "
            "Holm p는 시장·비용마다 지수 말고 세 방식을 한 묶음으로 보정", ""]
    table1 = table1_rows(md)
    write_csv(os.path.join(folder, "table1.csv"), table1)
    text += ["## 표 1. 롤링 출발 1년 운용 결과(비용 반영)", "",
             "| 시장 | 방식 | 1년 수익 중앙값 (비용 0) | 1년 수익 중앙값 (비용 반영) | 지수보다 나은 비율 | 최대 낙폭(중앙값) | p값 |",
             "|---|---|---|---|---|---|---|"]
    for row in table1:
        beat = "-" if row["beat_index"] is None else f"{row['beat_index'] * 100:.0f}%"
        p = "-" if row["p_value"] is None else _p(row["p_value"])
        text.append(f"| {row['market']} | {row['label']} | {_pct(row['median_zero'])} | {_pct(row['median_base'])} | {beat} | "
                    f"{_pct(row['median_drawdown'])} | {p} |")
    text += ["", "지수보다 나은 비율·최대 낙폭·p값은 비용 반영 기준. p값: 초과수익 평균 > 0 한쪽 검정(블록 부트스트랩).", ""]
    table2 = table2_rows(splits)
    write_csv(os.path.join(folder, "table2.csv"), table2)
    text += ["## 표 2. 앞 3년 / 뒤 2년 나눠 본 결과(기본 비용, 1년 수익 중앙값과 지수보다 나은 비율)", "",
             "| 시장 | 방식 | 앞 3년 중앙값 | 앞 3년 나은 비율 | 뒤 2년 중앙값 | 뒤 2년 나은 비율 |", "|---|---|---|---|---|---|"]
    for row in table2:
        beat = lambda value: "-" if value is None else f"{value * 100:.0f}%"
        text.append(f"| {row['market']} | {row['label']} | {_pct(row['train_median'])} | {beat(row['train_beat'])} | "
                    f"{_pct(row['test_median'])} | {beat(row['test_beat'])} |")
    text += ["", "앞 3년 = 1년 운용이 나눈 날 전에 끝난 출발, 뒤 2년 = 나눈 날 뒤에 시작한 출발(국장 24·12번, 미장 25·13번). "
             "출발 수가 적어 p값은 쓰지 않음.", ""]
    for item in md:
        for key, label in (("base", "기본 비용"), ("zero", "비용 없음"), ("double", "기본 비용 2배"), ("flat03", "기존 왕복 0.3% 고정")):
            text += [f"## {names[item['market']]} — {label}", "", markdown_table(item["rows_by_cost"][key], names[item["market"]]), ""]
    text += ["## 손익분기 비용(지수 대비 초과수익 중앙값이 0이 되는 비용)", "",
             "| 시장 | 방식 | 비용 없음 | 기본 | 2배 | 손익분기(기본의 배수) | 손익분기 왕복 비용 | 비고 |", "|---|---|---|---|---|---|---|---|"]
    for market, rows in breakevens.items():
        for row in rows:
            text.append(f"| {market} | {row['label']} | {_pct(row['median_excess_zero'])} | {_pct(row['median_excess_base'])} | "
                        f"{_pct(row['median_excess_double'])} | {_num(row['breakeven_scale'], 2)} | {_pct(row['breakeven_round_trip'], 2)} | {row['note']} |")
    text += ["", "## 국장 '추천 근거 약화 매도'를 끈 효과(판단 모듈, 1년 수익 중앙값)", "",
             "| 비용 | 끔(지금 운용) | 켬 | 차이(끔 − 켬) | 지수보다 나은 비율 끔/켬 | 1년 매매 횟수 끔/켬 |", "|---|---|---|---|---|---|"]
    for row in thesis:
        text.append(f"| {row['cost_label']} | {_pct(row['median_off'])} | {_pct(row['median_on'])} | {_pct(row['diff_off_minus_on'])}p | "
                    f"{row['beat_index_off'] * 100:.0f}% / {row['beat_index_on'] * 100:.0f}% | {row['trades_off']:.0f} / {row['trades_on']:.0f} |")
    text += ["", "## 앞 3년 / 뒤 2년 나눠 확인(기본 비용, 방향만 — 출발 수가 적어 p값은 쓰지 않음)", ""]
    for market, split in splits.items():
        text += [f"**{names[market]}** — 나눈 날 {split['split']}: 앞(끝이 그 전) {split['train_count']}번, 뒤(시작이 그 뒤) {split['test_count']}번", "",
                 "| 방식 | 앞 중앙값 | 앞 지수보다 나은 비율 | 앞 초과수익 중앙값 | 뒤 중앙값 | 뒤 지수보다 나은 비율 | 뒤 초과수익 중앙값 |", "|---|---|---|---|---|---|---|"]
        test = {row["key"]: row for row in split.get("test", [])}
        for row in split.get("train", []):
            other = test.get(row["key"], {})
            beat = lambda value: "—" if value is None else f"{value * 100:.0f}%"
            text.append(f"| {row['label']} | {_pct(row['median'])} | {beat(row['beat_index'])} | {_pct(row['median_excess'])} | "
                        f"{_pct(other.get('median'))} | {beat(other.get('beat_index'))} | {_pct(other.get('median_excess'))} |")
        choice = split.get("thesis_choice")
        if choice:
            pick = "켬" if choice["chosen_in_train"] == "decision_thesis" else "끔"
            text.append(f"\n앞 3년만 봤다면 근거 약화 매도를 **{pick}**으로 골랐음(앞 중앙값 끔 {_pct(choice['train_median_off'])}, 켬 {_pct(choice['train_median_on'])}). "
                        f"뒤 2년에서는 끔 {_pct(choice['test_median_off'])}, 켬 {_pct(choice['test_median_on'])} → 앞에서 고른 쪽이 뒤에서 "
                        f"{'맞음' if choice['holds_in_test'] else '틀림'}.")
        text.append("")
    live_path = os.path.join(folder, "data", "live_paper.json")
    if os.path.exists(live_path):
        with open(live_path, encoding="utf-8") as handle:
            live = json.load(handle)
        write_csv(os.path.join(folder, "live_reference.csv"), live)
        text += ["## 참고: 실제 가상 운용(나눈 때부터, 표본이 매우 작아 결론에 쓰지 않음)", "",
                 "| 시장 | 묶음 | 방식 | 기간 | 거래일 | 수익 | 지수 대비 | t | 판정 |", "|---|---|---|---|---|---|---|---|---|"]
        for row in live:
            text.append(f"| {row['market']} | {row['block']} | {row['method']} | {row['first']}~{row['last']} | {row['days']} | {_pct(row['return'], 2)} | "
                        f"{_pct(row['excess'], 2)}p | {_num(row['t'])} | {row['label']} |")
        text.append("")
    text += [f"계산 시간: 전체 {info['total_seconds']:.0f}초(국장 {info['KR']['seconds']:.0f}초, 미장 {info['US']['seconds']:.0f}초), 커밋 {info.get('commit')}", ""]
    with open(os.path.join(folder, "results.md"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(text))
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join("report_final", "paper"))
