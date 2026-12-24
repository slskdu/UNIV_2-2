"""12-24 검증 ①손절 효과 ②많이 오른 종목 빼고도 석 달 교체가 이기는지. 논문 틀(app.paper_study), 기본 비용.
운용 중인 포트폴리오는 읽지도 바꾸지도 않음(덤프한 일봉만). 실행: py report_final/backtest_1224/lab2.py report_final/paper out.json"""
import json
import os
import sys

sys.path.insert(0, os.getcwd())

from app import paper_study as ps  # noqa: E402
from app.exit_signals import MANAGED_TRAIL  # noqa: E402
from app.validation import block_bootstrap_p  # noqa: E402

NO_STOP = 1.0


def stop_methods(market):
    trail = MANAGED_TRAIL[market]
    m = [{"key": "simple", "label": "단순 5종목(손절)", "book": {"decide": False}},
         {"key": "simple_nostop", "label": "단순 5종목(손절 없음)", "book": {"decide": False, "trail": NO_STOP}},
         {"key": "simple10", "label": "단순 10종목(손절)", "book": {"decide": False}, "top": 10},
         {"key": "simple10_nostop", "label": "단순 10종목(손절 없음)", "book": {"decide": False, "trail": NO_STOP}, "top": 10},
         {"key": "quarterly10", "label": "석 달 교체 10종목(손절 없음)", "book": {"decide": False, "rotate": True, "trail": NO_STOP}, "top": 10, "every": ps.QUARTER},
         {"key": "quarterly10_stop", "label": f"석 달 교체 10종목(손절 {round(trail * 100)}%)", "book": {"decide": False, "rotate": True, "trail": trail}, "top": 10, "every": ps.QUARTER}]
    return m + [{"key": "index", "label": "지수 보유", "derive": ("index",)}]


def leave_methods(market):
    return [{"key": "simple", "label": "단순 5종목", "book": {"decide": False}},
            {"key": "quarterly10", "label": "석 달 교체 10종목", "book": {"decide": False, "rotate": True, "trail": NO_STOP}, "top": 10, "every": ps.QUARTER},
            {"key": "index", "label": "지수 보유", "derive": ("index",)}]


def two_sided(diffs, block):
    a = block_bootstrap_p(diffs, block, ps.P_REPS, ps.SEED)
    b = block_bootstrap_p([-d for d in diffs], block, ps.P_REPS, ps.SEED)
    return None if a is None else min(1.0, 2 * min(a, b))


def run(market, data, methods_fn, pairs=()):
    base = next(m for m in ps.cost_models(market) if m.key == "base")
    ps.paper_methods = methods_fn
    result = ps.compute(market, data, [base], progress=lambda *_: None)
    windows = result["results"]["base"]
    block = max(1, round(result["window"] / result["step"]))
    rows = [{k: r.get(k) for k in ("key", "label", "median", "beat_index", "median_drawdown", "trades_per_year", "p_value", "p_holm", "median_sharpe")}
            for r in ps.summarize(result, "base")]
    out = []
    for a, b in pairs:
        diffs = [w[a]["total"] - w[b]["total"] for w in windows]
        out.append({"a": a, "b": b, "median_diff": ps.quantile(diffs, 0.5), "mean_diff": sum(diffs) / len(diffs),
                    "a_wins": sum(d > 0 for d in diffs) / len(diffs), "p_two_sided": two_sided(diffs, block)})
    return {"windows": len(windows), "rows": rows, "pairs": out}


def gainers(data, count):
    """기간 전체 가격 상승률 상위 종목."""
    ranked = sorted(((rows[-1]["close"] / rows[0]["close"] - 1, symbol) for symbol, rows in data["series"].items() if rows[0]["close"]), reverse=True)
    return [(symbol, data["names"].get(symbol, symbol), round(gain, 2)) for gain, symbol in ranked[:count]]


def main(folder, out):
    report = {"stop": {}, "leave_out": {}}
    pairs = [("simple_nostop", "simple"), ("simple10_nostop", "simple10"), ("quarterly10", "quarterly10_stop"), ("quarterly10", "simple10_nostop")]
    for market in ("KR", "US"):
        data = ps.load_dump(f"{folder}/data/paper_{market}.json")
        report["stop"][market] = run(market, data, stop_methods, pairs)
        print(market, "stop done", flush=True)
    data = ps.load_dump(f"{folder}/data/paper_KR.json")
    top = gainers(data, 5)
    report["leave_out"]["top_gainers"] = top
    for k in (0, 1, 3, 5):
        removed = {symbol for symbol, _, _ in top[:k]}
        trimmed = {**data, "series": {s: r for s, r in data["series"].items() if s not in removed}}
        report["leave_out"][f"minus{k}"] = run("KR", trimmed, leave_methods, [("quarterly10", "simple")])
        print("leave", k, flush=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
