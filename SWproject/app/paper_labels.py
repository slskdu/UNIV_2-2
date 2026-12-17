"""학술대회 논문용 뉴스 분류 정확도 평가(12-12): 사람이 단 라벨과 AI 분류(6단계)·규칙 분류를 비교합니다.

1) 표본 만들기:  py -m app.paper_labels build report_final/paper  [기사 JSON 여러 개]
   - 앱의 /api/v1/stock-news 결과(AI 분류가 끝난 것)에서 AI 라벨이 붙은 기사를 모아 종목별 고르게 무작위 N건(시드 고정).
   - labeling/labeling_sheet.xlsx(사람 라벨 칸, 드롭다운)와 data/label_key.json(AI·규칙 라벨 — 라벨링 끝날 때까지 보지 않기, git 제외).
1-1) 원문 링크·참고용 요약 넣기:  py -m app.paper_labels enrich report_final/paper data/label_summaries.json
   - 서버의 기사 요약(규칙 요약, AI 안 씀)으로 받은 결과를 넣음. 이미 고른 라벨·메모는 그대로 옮김.
2) 채점:  py -m app.paper_labels score report_final/paper
   - 6단계 일치율, 3단계(호재·악재·중립/무관) 일치율, Cohen's kappa, 혼동 행렬, 중립·무관 비율(사람·AI·규칙).
"""
from __future__ import annotations

import json
import math
import os
import random
import sys
from collections import Counter
from typing import Any

from .news_classifier import NEGATIVE, NEUTRAL, POSITIVE, UNRELATED, _classifiable_title, classify_title

LABELS = ("강한 호재", "호재", "중립", "악재", "강한 악재", "무관")
UNJUDGEABLE = "판단 불가"  # 기사를 못 열거나 내용을 이해 못 한 줄: 채점에서 빼고 건수만 보고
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
SUMMARY_TEXT = ("AI는 제목만 보고 분류했으므로 요약(K열)은 제목만으로 도저히 모를 때만 봅니다. 요약을 보고 골랐으면 J열(요약 참고)에 O를 고릅니다 "
                "— 채점 때 그 줄을 뺀 '제목만' 결과도 따로 냅니다.")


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


SUMMARY_MARK = "O"
LINK_MAX = 255  # 엑셀 하이퍼링크 주소 길이 한도(넘으면 눌러도 안 열림)


def summary_text(result: dict[str, Any] | None) -> str:
    """서버 요약 결과 → 시트 '요약(참고용)' 칸. 제목만 보고 만든 설명(source=title)은 기사 정보가 아니라 넣지 않음."""
    if not result or not result.get("ok") or result.get("source") == "title":
        return ""
    text = (result.get("summary_ko") or result.get("summary") or "").strip()
    if text and result.get("alternate"):
        text = "(원문이 막혀 같은 내용의 다른 매체 기사 요약) " + text
    return text


def link_for(item: dict[str, Any], result: dict[str, Any] | None) -> str:
    """언론사 원문 주소(받았으면) → 없으면 Google 뉴스 주소."""
    return (result or {}).get("publisher_url") or item["url"]


def write_sheet(items: list[dict[str, Any]], path: str, summaries: dict[str, Any] | None = None,
                keep: dict[int, tuple[Any, Any, Any]] | None = None) -> None:
    """라벨링 시트. summaries(번호 → 서버 요약 결과)가 있으면 원문 링크·참고용 요약을 넣고, keep(번호 → 라벨·메모·요약 참고)은 그대로 옮김."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    summaries, keep = summaries or {}, keep or {}
    book = Workbook()
    sheet = book.active
    sheet.title = "라벨링"
    header = ["번호", "종목", "제목", "한국어 제목(번역)", "출처", "날짜", "링크", "사람 라벨", "메모", "요약 참고", "요약(참고용, 제목으로 모를 때만)"]
    sheet.append(header)
    for row, item in enumerate(items, 2):
        result = summaries.get(str(item["id"]))
        label, memo, mark = keep.get(item["id"], ("", "", ""))
        link = link_for(item, result)
        sheet.append([item["id"], item["stock"], item["title"], item["title_ko"] if item["title_ko"] != item["title"] else "",
                      item["publisher"], item["published_at"], "열기" if len(link) <= LINK_MAX else link, label or "", memo or "", mark or "",
                      summary_text(result) or ("요약 없음(원문을 읽지 못함)" if summaries else "")])
        if len(link) <= LINK_MAX:
            sheet[f"G{row}"].hyperlink = link
            sheet[f"G{row}"].font = Font(color="0563C1", underline="single")
    widths = [6, 12, 60, 45, 14, 16, 8, 12, 20, 9, 70]
    for column, width in zip("ABCDEFGHIJK", widths):
        sheet.column_dimensions[column].width = width
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    fill = PatternFill("solid", fgColor="FFF2CC")
    for row in range(2, len(items) + 2):
        sheet[f"H{row}"].fill = fill
        for column in "CDK":
            sheet[f"{column}{row}"].alignment = Alignment(wrap_text=True, vertical="top")
    choices = (*LABELS, UNJUDGEABLE)
    rule = DataValidation(type="list", formula1='"' + ",".join(choices) + '"', allow_blank=True, showDropDown=False)
    rule.error, rule.errorTitle = "목록에서 고르세요: " + ", ".join(choices), "라벨"
    sheet.add_data_validation(rule)
    rule.add(f"H2:H{len(items) + 1}")
    mark_rule = DataValidation(type="list", formula1=f'"{SUMMARY_MARK}"', allow_blank=True, showDropDown=False)
    sheet.add_data_validation(mark_rule)
    mark_rule.add(f"J2:J{len(items) + 1}")
    sheet.freeze_panes = "C2"
    guide = book.create_sheet("기준")
    guide.append(["라벨", "뜻"])
    for label, text in GUIDE:
        guide.append([label, text])
    guide.append([])
    guide.append(["방법", RULES_TEXT])
    guide.append(["요약", SUMMARY_TEXT])
    guide.append([UNJUDGEABLE, "제목·요약·원문을 봐도 무슨 내용인지 알 수 없을 때(기사가 안 열림, 언어를 못 읽음 등). 채점에서 빠지고 건수만 보고합니다."])
    guide.column_dimensions["A"].width = 12
    guide.column_dimensions["B"].width = 110
    book.save(path)


def read_rows(path: str) -> dict[int, tuple[Any, Any, Any]]:
    """시트의 번호 → (사람 라벨, 메모, 요약 참고) 그대로(빈 줄 포함)."""
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True)
    try:
        rows = {}
        for row in book["라벨링"].iter_rows(min_row=2, values_only=True):
            if row and row[0] is not None:
                padded = tuple(row) + (None,) * 10
                rows[int(row[0])] = (padded[7], padded[8], padded[9])
        return rows
    finally:
        book.close()


def read_sheet(path: str) -> dict[int, str]:
    """사람 라벨 {번호: 라벨}(빈칸·목록 밖 값은 뺌)."""
    return {number: str(label).strip() for number, (label, _, _) in read_rows(path).items() if label and str(label).strip() in LABELS}


def read_unjudgeable(path: str) -> set[int]:
    """'판단 불가'로 고른 줄."""
    return {number for number, (label, _, _) in read_rows(path).items() if label and str(label).strip() == UNJUDGEABLE}


def read_marks(path: str) -> set[int]:
    """요약을 보고 고른 줄(요약 참고 = O)."""
    return {number for number, (_, _, mark) in read_rows(path).items() if mark and str(mark).strip().upper() == SUMMARY_MARK}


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


def wilson(hits: int, count: int, z: float = 1.96) -> tuple[float, float] | None:
    """일치율의 95% 신뢰구간(Wilson)."""
    if not count:
        return None
    rate, scale = hits / count, 1 + z * z / count
    center, margin = rate + z * z / (2 * count), z * math.sqrt(rate * (1 - rate) / count + z * z / (4 * count * count))
    return (center - margin) / scale, (center + margin) / scale


def extras(items: list[dict[str, Any]], human: dict[int, str]) -> str:
    """논문용 덧붙임: 일치율 95% 신뢰구간, 종목별 AI 3단계 일치율, 방향 있는 기사끼리의 호재·악재 일치."""
    rows = [item for item in items if item["id"] in human]
    if not rows:
        return ""
    lines = ["", "**일치율 95% 신뢰구간(Wilson)**", "", "| 분류 방식 | 6단계 | 3단계 |", "|---|---|---|"]
    for who, name in (("ai", "AI"), ("rule", "규칙")):
        cells = []
        for same in (lambda a, b: a == b, lambda a, b: three(a) == three(b)):
            low, high = wilson(sum(1 for item in rows if same(human[item["id"]], item[who])), len(rows))
            cells.append(f"{low * 100:.1f}~{high * 100:.1f}%")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    lines += ["", "**종목별 AI 3단계 일치율**", "", "| 종목 | 건수 | 일치율 |", "|---|---|---|"]
    for stock in sorted({item["stock"] for item in rows}):
        group = [item for item in rows if item["stock"] == stock]
        lines.append(f"| {stock} | {len(group)} | {_pct(sum(1 for item in group if three(human[item['id']]) == three(item['ai'])) / len(group))} |")
    directional = [item for item in rows if three(human[item["id"]]) != "중립/무관" and three(item["ai"]) != "중립/무관"]
    if directional:
        hits = sum(1 for item in directional if three(human[item["id"]]) == three(item["ai"]))
        lines += ["", f"사람·AI 모두 방향(호재·악재)을 고른 {len(directional)}건 중 방향 일치 {hits}건({_pct(hits / len(directional))})."]
    return "\n".join(lines) + "\n"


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
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # Windows 콘솔(cp949)에서 '—' 같은 글자로 멈추지 않게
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
        human, marks = read_sheet(sheet_path), read_marks(sheet_path)
        result = evaluate(items, human)
        title_only = evaluate(items, {number: label for number, label in human.items() if number not in marks})
        result["summary_marked"] = len(marks & set(human))
        result["unjudgeable"] = sorted(read_unjudgeable(sheet_path))
        with open(os.path.join(folder, "labeling", "label_results.json"), "w", encoding="utf-8") as handle:
            json.dump({**result, "title_only": title_only}, handle, ensure_ascii=False, indent=1)
        text = report(result) + extras(items, human)
        if result["unjudgeable"]:
            text += f"\n**판단 불가로 뺀 기사 {len(result['unjudgeable'])}건**(번호 {', '.join(map(str, result['unjudgeable']))})\n"
        if result["summary_marked"]:
            text += (f"\n**요약을 보고 고른 {result['summary_marked']}건을 뺀 결과(제목만, {title_only['labeled']}건)**: "
                     f"AI 6단계 {_pct(title_only['ai']['accuracy6'])}·kappa {_num(title_only['ai']['kappa6'])}, "
                     f"3단계 {_pct(title_only['ai']['accuracy3'])}·kappa {_num(title_only['ai']['kappa3'])}\n")
        with open(os.path.join(folder, "labeling", "label_results.md"), "w", encoding="utf-8") as handle:
            handle.write(text)
        print(text)
    elif command == "enrich":
        # 서버에서 받은 원문 주소·요약(번호 → 결과)을 시트에 넣음. 이미 고른 라벨·메모·요약 참고는 그대로.
        with open(key_path, encoding="utf-8") as handle:
            items = json.load(handle)["items"]
        with open(argv[2], encoding="utf-8") as handle:
            summaries = json.load(handle)
        keep = read_rows(sheet_path) if os.path.exists(sheet_path) else {}
        write_sheet(items, sheet_path, summaries, keep)
        print(f"요약 {sum(1 for item in items if summary_text(summaries.get(str(item['id']))))}/{len(items)}건, "
              f"원문 링크 {sum(1 for item in items if (summaries.get(str(item['id'])) or {}).get('publisher_url'))}건, 옮긴 라벨 {sum(1 for v in keep.values() if v[0])}건")


if __name__ == "__main__":
    main(sys.argv[1:])
