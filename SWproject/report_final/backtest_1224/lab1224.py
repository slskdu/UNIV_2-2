"""12-24 후보 백테스트: ① 약세장 규칙 끔 ② 매매 줄이기(10종목·월 1회 교체·손절 없음) ④ 미장 지수 비중 70%.
논문 틀(app.paper_study) 그대로, 기본 비용. 운용 중인 포트폴리오는 읽지도 바꾸지도 않음(덤프한 일봉만)."""
import json
import sys
from datetime import date

from app import paper_study as ps
from app.decision import live_rules
from app.validation import TESTED_RULES, block_bootstrap_p

MONTH = 21
WEAK = {"weak_half", "weak_trail"}


def methods(market):
    full = frozenset(TESTED_RULES) & live_rules(market)
    m = [{"key": "decision", "label": "판단 모듈(지금)", "book": {"rules": full}},
         {"key": "decision_noweak", "label": "① 판단 모듈 − 약세장 규칙", "book": {"rules": full - WEAK}},
         {"key": "simple", "label": "단순 방식(5종목, 손절)", "book": {"decide": False}},
         {"key": "simple10", "label": "단순 10종목(손절, 매일 채움)", "book": {"decide": False}, "top": 10},
         {"key": "monthly10", "label": "② 10종목 월 1회 교체(손절 없음)", "book": {"decide": False, "rotate": True, "trail": 1.0}, "top": 10, "every": MONTH}]
    if market == "KR":
        m += [{"key": "quarterly10", "label": "석 달 교체 10종목", "book": {"decide": False, "rotate": True, "trail": 1.0}, "top": 10, "every": ps.QUARTER}]
    else:
        m += [{"key": "idx50", "label": "S&P 50% + 단순 10", "derive": ("blend", "simple10", 0.5)},
              {"key": "idx70", "label": "④ S&P 70% + 단순 10", "derive": ("blend", "simple10", 0.7)},
              {"key": "idx70m", "label": "④ S&P 70% + 월 교체 10", "derive": ("blend", "monthly10", 0.7)}]
    m += [{"key": "index", "label": "코스피 보유" if market == "KR" else "S&P 500 보유", "derive": ("index",)}]
    return m


PAIRS = {"KR": [("decision_noweak", "decision"), ("monthly10", "simple"), ("monthly10", "quarterly10"), ("simple10", "simple")],
         "US": [("decision_noweak", "decision"), ("idx70", "index"), ("idx70", "idx50"), ("idx70m", "index"), ("monthly10", "simple")]}


def two_sided(diffs, block):
    a = block_bootstrap_p(diffs, block, ps.P_REPS, ps.SEED)
    b = block_bootstrap_p([-d for d in diffs], block, ps.P_REPS, ps.SEED)
    return None if a is None else min(1.0, 2 * min(a, b))


def main(folder, out):
    report = {}
    for market in ("KR", "US"):
        data = ps.load_dump(f"{folder}/data/paper_{market}.json")
        base = next(m for m in ps.cost_models(market) if m.key == "base")
        ps.paper_methods = methods  # compute()가 부르는 방식 목록만 바꿈
        run = ps.compute(market, data, [base])
        rows = ps.summarize(run, "base")
        windows = run["results"]["base"]
        block = max(1, round(run["window"] / run["step"]))
        pairs = []
        for a, b in PAIRS[market]:
            diffs = [w[a]["total"] - w[b]["total"] for w in windows]
            pairs.append({"a": a, "b": b, "median_diff": ps.quantile(diffs, 0.5), "mean_diff": sum(diffs) / len(diffs),
                          "a_wins": sum(d > 0 for d in diffs) / len(diffs), "p_two_sided": two_sided(diffs, block)})
        first_day, last_day = date.fromisoformat(run["first_day"]), date.fromisoformat(run["last_day"])
        split = (first_day + (last_day - first_day) * 0.6).isoformat()
        train = [i for i, (f, e) in enumerate(run["windows"]) if e <= split]
        test = [i for i, (f, e) in enumerate(run["windows"]) if f >= split]
        tr, te = ps.summarize(run, "base", train), ps.summarize(run, "base", test)
        report[market] = {"windows": len(windows), "split": split, "train_n": len(train), "test_n": len(test),
                          "rows": rows, "pairs": pairs,
                          "split_rows": [{"key": r["key"], "train_median": r["median"], "train_beat": r["beat_index"],
                                          "test_median": s["median"], "test_beat": s["beat_index"]} for r, s in zip(tr, te)]}
        print(market, "done", run["seconds"], "s", flush=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
