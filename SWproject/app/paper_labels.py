"""학술대회 논문용 뉴스 분류 정확도 평가(12-12): 사람이 단 라벨과 AI 분류(6단계)·규칙 분류를 비교합니다.

1) 표본 만들기:  py -m app.paper_labels build report_final/paper  [기사 JSON 여러 개]
   - 앱의 /api/v1/stock-news 결과(AI 분류가 끝난 것)에서 AI 라벨이 붙은 기사를 모아 종목별 고르게 무작위 N건(시드 고정).
   - labeling/labeling_sheet.xlsx(사람 라벨 칸, 드롭다운)와 data/label_key.json(AI·규칙 라벨 — 라벨링 끝날 때까지 보지 않기, git 제외).
2) 채점:  py -m app.paper_labels score report_final/paper
   - 6단계 일치율, 3단계(호재·악재·중립/무관) 일치율, Cohen's kappa, 혼동 행렬, 중립·무관 비율(사람·AI·규칙).
"""
from __future__ import annotations

import json
import os
import random
import sys
from collections import Counter
from typing import Any

from .news_classifier import NEGATIVE, NEUTRAL, POSITIVE, UNRELATED, _classifiable_title, classify_title

LABELS = ("강한 호재", "호재", "중립", "악재", "강한 악재", "무관")
SAMPLE_SIZE = 100
SEED = 20261212
GUIDE = [
    ("강한 호재", "어닝 서프라이즈, 대형 수주·공급 계약, 목표가 대폭 상향, 사상 최고가처럼 주가에 크게 긍정적인 소식"),
    ("호재", "수요 증가, 신제품·증설, 협력, 규제 완화, 완만한 주가 상승 등 긍정적인 소식"),
    ("중립", "그 종목의 사업·주가와 관련은 있지만 좋고 나쁨을 가를 수 없는 소식(단순 시황 나열, 일정 안내 등)"),
    ("악재", "경쟁 심화, 비용 증가, 지연·차질, 완만한 주가 하락 등 부정적인 소식"),
    ("강한 악재", "실적 쇼크, 제재·수출 통제, 대형 소송·사고, 목표가 대폭 하향, 급락처럼 크게 부정적인 소식"),
    ("무관", "그 종목의 사업·주가와 거의 관계없는 소식(인물 동정, 결혼·연예, 사회공헌, 이름만 스친 기사, 차트·시세표 페이지)"),
]
RULES_TEXT = ("제목만 보고 판단합니다(링크는 헷갈릴 때만). 다른 회사 소식은 그 종목에 미치는 영향으로(경쟁사 호재는 보통 악재). "
              "AI에게 준 기준과 같습니다. 판단이 조금이라도 기운 쪽이 있으면 중립 대신 호재·악재를 고릅니다.")


def ai_label(article: dict[str, Any]) -> str | None:
    """앱이 붙인 AI 판정(tone·tone_score) → 6단계 라벨. AI 판정이 아니면 None."""
    if article.get("tone_source") != "ai":
        return None
    tone, score = article.get("tone"), article.get("tone_score", 0)
    if tone == UNRELATED:
        return "무관"
    if tone == POSITIVE:
        return "강한 호재" if score >= 2 else "호재"
    if tone == NEGATIVE:
        return "강한 악재" if score <= -2 else "악재"
    return "중립" if tone == NEUTRAL else None


def rule_label(article: dict[str, Any]) -> str:
    """제목 표현 규칙(AI 이전 방식)의 판정 → 6단계 라벨(규칙은 '무관'을 모름)."""
    score = classify_title(_classifiable_title(article))["tone_score"]
    return "강한 호재" if score >= 2 else "호재" if score > 0 else "강한 악재" if score <= -2 else "악재" if score < 0 else "중립"


def three(label: str | None) -> str | None:
    """3단계: 호재(강한 호재 포함)·악재(강한 악재 포함)·중립/무관."""
    if label is None:
        return None
    return "호재" if "호재" in label else "악재" if "악재" in label else "중립/무관"


def sample(results: list[dict[str, Any]], size: int = SAMPLE_SIZE, seed: int = SEED) -> list[dict[str, Any]]:
    """AI 라벨이 붙은 기사만, 같은 제목은 한 번, 종목별로 고르게(남는 자리는 많은 종목에서) 무작위로 size건 → 순서도 섞음."""
    rng = random.Random(seed)
    pools: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    for result in results:
        for article in result.get("articles") or []:
            label = ai_label(article)
            title = (article.get("title") or "").strip()
            if label is None or not title or title in seen:
                continue
            seen.add(title)
            pools.setdefault(result["name"], []).append({
                "stock": result["name"], "symbol": result.get("symbol"), "title": title, "title_ko": article.get("title_ko") or "",
                "publisher": article.get("publisher") or "", "published_at": article.get("published_at") or "", "url": article.get("url") or "",
                "ai": label, "rule": rule_label(article)})
    for pool in pools.values():
        rng.shuffle(pool)
    picked: list[dict[str, Any]] = []
    names = sorted(pools)
    while len(picked) < size and any(pools[name] for name in names):
        for name in names:
            if pools[name] and len(picked) < size:
                picked.append(pools[name].pop())
    rng.shuffle(picked)
    for number, item in enumerate(picked, 1):
        item["id"] = number
    return picked


def write_sheet(items: list[dict[str, Any]], path: str) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    sheet = book.active
    sheet.title = "라벨링"
    header = ["번호", "종목", "제목", "한국어 제목(번역)", "출처", "날짜", "링크", "사람 라벨", "메모"]
    sheet.append(header)
    for item in items:
        sheet.append([item["id"], item["stock"], item["title"], item["title_ko"] if item["title_ko"] != item["title"] else "",
                      item["publisher"], item["published_at"], item["url"], "", ""])
    widths = [6, 12, 70, 50, 14, 16, 20, 12, 24]
    for column, width in zip("ABCDEFGHI", widths):
        sheet.column_dimensions[column].width = width
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    fill = PatternFill("solid", fgColor="FFF2CC")
    for row in range(2, len(items) + 2):
        sheet[f"H{row}"].fill = fill
        for column in "CD":
            sheet[f"{column}{row}"].alignment = Alignment(wrap_text=True, vertical="top")
    rule = DataValidation(type="list", formula1='"' + ",".join(LABELS) + '"', allow_blank=True, showDropDown=False)
    rule.error, rule.errorTitle = "목록에서 고르세요: " + ", ".join(LABELS), "라벨"
    sheet.add_data_validation(rule)
    rule.add(f"H2:H{len(items) + 1}")
    sheet.freeze_panes = "C2"
    guide = book.create_sheet("기준")
    guide.append(["라벨", "뜻"])
    for label, text in GUIDE:
        guide.append([label, text])
    guide.append([])
    guide.append(["방법", RULES_TEXT])
    guide.column_dimensions["A"].width = 12
    guide.column_dimensions["B"].width = 110
    book.save(path)


def read_sheet(path: str) -> dict[int, str]:
    """사람 라벨 {번호: 라벨}(빈칸·목록 밖 값은 뺌)."""
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True)
    try:
        labels = {}
        for row in book["라벨링"].iter_rows(min_row=2, values_only=True):
            if row and row[0] is not None and row[7] and str(row[7]).strip() in LABELS:
                labels[int(row[0])] = str(row[7]).strip()
        return labels
    finally:
        book.close()


def kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Cohen's kappa(두 평가자의 우연 일치를 뺀 일치도)."""
    if not pairs:
        return None
    count = len(pairs)
    observed = sum(1 for a, b in pairs if a == b) / count
    first, second = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(first[label] * second[label] for label in set(first) | set(second)) / count ** 2
    return (observed - expected) / (1 - expected) if expected < 1 else None


def evaluate(items: list[dict[str, Any]], human: dict[int, str]) -> dict[str, Any]:
    """사람 라벨이 있는 기사로 AI·규칙 각각의 일치율·kappa·혼동 행렬, 라벨 분포."""
    rows = [item for item in items if item["id"] in human]
    out: dict[str, Any] = {"labeled": len(rows), "total": len(items)}
    for who in ("ai", "rule"):
        six = [(human[item["id"]], item[who]) for item in rows]
        tri = [(three(a), three(b)) for a, b in six]
        relevant = [(a == "무관", b == "무관") for a, b in six]
        out[who] = {
            "accuracy6": sum(1 for a, b in six if a == b) / len(six) if six else None, "kappa6": kappa(six),
            "accuracy3": sum(1 for a, b in tri if a == b) / len(tri) if tri else None, "kappa3": kappa(tri),
            "relevance_agree": sum(1 for a, b in relevant if a == b) / len(relevant) if relevant else None,
            "confusion3": {f"{a}→{b}": count for (a, b), count in sorted(Counter(tri).items())},
            "per_class3": {},
        }
        for label in ("호재", "악재", "중립/무관"):
            predicted = sum(1 for _, b in tri if b == label)
            actual = sum(1 for a, _ in tri if a == label)
            hit = sum(1 for a, b in tri if a == b == label)
            out[who]["per_class3"][label] = {"precision": hit / predicted if predicted else None, "recall": hit / actual if actual else None,
                                             "support": actual}
    out["distribution"] = {who: dict(Counter(item[who] if who != "human" else human[item["id"]] for item in rows))
                           for who in ("human", "ai", "rule")}
    out["neutral_share"] = {who: sum(1 for item in rows if three(item[who] if who != "human" else human[item["id"]]) == "중립/무관") / len(rows)
                            if rows else None for who in ("human", "ai", "rule")}
    return out


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _num(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def report(result: dict[str, Any]) -> str:
    lines = [f"# 뉴스 분류 정확도(사람 라벨 {result['labeled']}/{result['total']}건 기준)", "",
             "| 분류 방식 | 6단계 일치율 | 6단계 kappa | 3단계 일치율 | 3단계 kappa | 무관 여부 일치율 | 중립·무관 비율 |", "|---|---|---|---|---|---|---|"]
    for who, name in (("ai", "AI(6단계 라벨, 지금 방식)"), ("rule", "제목 표현 규칙(이전 방식)")):
        item = result[who]
        lines.append(f"| {name} | {_pct(item['accuracy6'])} | {_num(item['kappa6'])} | {_pct(item['accuracy3'])} | {_num(item['kappa3'])} | "
                     f"{_pct(item['relevance_agree'])} | {_pct(result['neutral_share'][who])} |")
    lines.append(f"| 사람(기준) | — | — | — | — | — | {_pct(result['neutral_share']['human'])} |")
    lines += ["", "3단계 = 호재(강한 호재 포함)·악재(강한 악재 포함)·중립/무관. 규칙 방식은 '무관'을 고를 수 없음.", "",
              "**3단계 클래스별(AI)**", "", "| 클래스 | 정밀도 | 재현율 | 사람 라벨 수 |", "|---|---|---|---|"]
    for label, value in result["ai"]["per_class3"].items():
        lines.append(f"| {label} | {_pct(value['precision'])} | {_pct(value['recall'])} | {value['support']} |")
    lines += ["", "**혼동 행렬(사람 → AI, 3단계)**", "", "| 사람 \\ AI | 호재 | 악재 | 중립/무관 |", "|---|---|---|---|"]
    for actual in ("호재", "악재", "중립/무관"):
        cells = [str(result["ai"]["confusion3"].get(f"{actual}→{predicted}", 0)) for predicted in ("호재", "악재", "중립/무관")]
        lines.append(f"| {actual} | " + " | ".join(cells) + " |")
    lines += ["", "**라벨 분포(6단계)**", "", "| 라벨 | 사람 | AI | 규칙 |", "|---|---|---|---|"]
    for label in LABELS:
        lines.append(f"| {label} | " + " | ".join(str(result["distribution"][who].get(label, 0)) for who in ("human", "ai", "rule")) + " |")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> None:
    command, folder = argv[0], argv[1]
    os.makedirs(os.path.join(folder, "labeling"), exist_ok=True)
    key_path = os.path.join(folder, "data", "label_key.json")
    sheet_path = os.path.join(folder, "labeling", "labeling_sheet.xlsx")
    if command == "build":
        results = []
        for path in argv[2:]:
            with open(path, encoding="utf-8") as handle:
                results.append(json.load(handle))
        items = sample(results)
        with open(key_path, "w", encoding="utf-8") as handle:
            json.dump({"seed": SEED, "items": items, "counts": dict(Counter(item["stock"] for item in items))}, handle, ensure_ascii=False, indent=1)
        write_sheet(items, sheet_path)
        print(f"{len(items)}건", dict(Counter(item["stock"] for item in items)))
    elif command == "score":
        with open(key_path, encoding="utf-8") as handle:
            items = json.load(handle)["items"]
        result = evaluate(items, read_sheet(sheet_path))
        with open(os.path.join(folder, "labeling", "label_results.json"), "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=1)
        text = report(result)
        with open(os.path.join(folder, "labeling", "label_results.md"), "w", encoding="utf-8") as handle:
            handle.write(text)
        print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
