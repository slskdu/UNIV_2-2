"""자동 운용 검증 알림(Discord, 멘션): 판단 모듈이 지수를 그냥 들고 있는 것보다 나은지, 제대로 돌고 있는지.

세 가지(12-12 사용자와 정함)
- 이상 감지: 시장마다 장 마감 1시간 30분 뒤 하루 한 번 확인, 문제가 있을 때만 보냄(같은 문제는 7일에 한 번).
  장부가 멈춤 · 판단 재료 기록 빠짐 · 판단 모듈이 오래 현금인데 지수는 오름 · 그림자가 원본과 똑같음 ·
  오래 매매 없음 · 비상 정지선(−15%) 근처.
- 주간 점검: 토요일 09:00(미장 금요일 마감 뒤). 방식별 나눈 때부터 수익률·지수 대비·거래일 수·지난주 대비,
  종목 기억 성적표와 '판단에 써도 되는지' 조건.
- 판정 보고: 비교 묶음마다 나눈 때부터 20거래일이 찰 때마다. 최근 20거래일 지수 대비와,
  나눈 때부터 하루하루 지수 대비 차이가 우연 범위(평균 ÷ 표준오차가 ±2 안)인지.

장부·설정은 읽기만 합니다. 멘션할 사람은 서버 .env의 DISCORD_MENTION_USER_ID(숫자 사용자 ID).
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Any

from . import notify
from .briefing import KST
from .redis_client import get_json, redis, set_json

logger = logging.getLogger(__name__)

LOOP_SECONDS = 10 * 60
DAILY_DELAY = timedelta(minutes=90)  # 장 마감 요약(+25분)·판단 재료 기록(+40분)이 끝난 뒤
DAILY_WINDOW = timedelta(hours=6)
WEEKLY_DAY, WEEKLY_START, WEEKLY_END = 5, time(9, 0), time(13, 0)  # 토요일 09:00~13:00 사이 한 번
JUDGE_EVERY = 20  # 거래일
FLAG_SECONDS = 7 * 24 * 3600
MARKET_NAMES = {"KR": "국장", "US": "미장"}
BLOCK_NAMES = {"ab": "① 판단 모듈 vs 단순 방식", "weak": "② 약세장 기준 그림자", "blend": "③ S&P 50% + 단순 10종목",
               "rotation": "④ 석 달마다 통째 교체", "picker": "⑤ 규칙으로 고르기"}
KEY_NAMES = {"decision": "판단 모듈", "simple": "단순 방식", "shadow": "하락 추세 그림자", "blend": "S&P 50%+단순",
             "rotation": "석 달 교체", "picker": "규칙 고르기"}

# 이상 감지 기준
CASH_HIGH, CASH_DAYS, CASH_INDEX_UP = 0.9, 10, 0.03
IDLE_DAYS, IDLE_CASH = 10, 0.5
STOP_NEAR = -0.12  # 비상 정지(최고점 대비 −15%) 전에 미리
SAME_DAYS = 10
DECISION_ROLES = ("decision", "weak_shadow")  # 판단 모듈(약세장이면 현금이 정상) → '오래 현금' 검사, '매매 없음' 검사는 안 함

# 종목 기억을 판단에 쓸 조건(12-12)
MEMORY_MIN_5D, MEMORY_MIN_20D, PERSIST_MIN_PAIRS, PERSIST_MIN_AGREE, SIGN_WEEKS = 200, 50, 30, 0.55, 3


# --- 비교 묶음 만들기(virtual.method_summary와 같은 짝 규칙) -----------------------------------------

def _role(item: dict[str, Any]) -> str | None:
    return ((item.get("managed") or {}).get("ab") or {}).get("role")


def members(items: list[dict[str, Any]]) -> dict[tuple[str, str, str], list[tuple[dict[str, Any], str, float]]]:
    """(시장, 묶음, 방식) → [(포트폴리오 평가 결과, 나눈 때, 그때 평가액)]."""
    by_id = {item["id"]: item for item in items}
    out: dict[tuple[str, str, str], list[tuple[dict[str, Any], str, float]]] = defaultdict(list)
    for item in items:
        ab = (item.get("managed") or {}).get("ab") or {}
        if _role(item) != "decision" or ab.get("pair") not in by_id:
            continue
        market, twin = item["market"], by_id[ab["pair"]]
        out[(market, "ab", "decision")].append((item, ab["date"], ab["value"]))
        out[(market, "ab", "simple")].append((twin, ab["date"], twin["managed"]["ab"]["value"]))
        for other in items:
            other_ab = (other.get("managed") or {}).get("ab") or {}
            if other_ab.get("pair") != item["id"] or other is twin:
                continue
            role = other_ab.get("role")
            if role == "weak_shadow":
                out[(market, "weak", "decision")].append((item, other_ab["date"], other_ab["value"]))
                out[(market, "weak", "shadow")].append((other, other_ab["date"], other_ab["value"]))
            elif role in ("index_blend", "rotation", "picker"):
                block = "blend" if role == "index_blend" else role
                peers = other_ab.get("peers") or {}
                out[(market, block, "decision")].append((item, other_ab["date"], peers.get(item["id"], other_ab["value"])))
                if twin["id"] in peers:
                    out[(market, block, "simple")].append((twin, other_ab["date"], peers[twin["id"]]))
                out[(market, block, block)].append((other, other_ab["date"], other_ab["value"]))
    return out


def combined(group: list[tuple[dict[str, Any], str, float]], index_item: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """한 방식의 포트폴리오들을 합친 하루하루(장 마감) 평가액과 같은 날 지수. 나눈 때 뒤의 날만.
    지수는 index_item(같은 묶음의 판단 모듈 원본 — 나눈 때 전부터 기록이 있음)의 것을 씀. 그림자는 나눈 날 새로 만들어 그 전 지수가 없음."""
    from .virtual import _closed_before

    if not group:
        return None
    market = group[0][0]["market"]
    since = group[0][1]
    per_item = []
    for item, item_since, _ in group:
        per_item.append({point["date"]: point["value"] for point in item.get("series") or []
                         if not _closed_before(market, point["date"], item_since)})
    dates = sorted(set.intersection(*(set(values) for values in per_item))) if per_item else []
    first = index_item or group[0][0]
    index_points = [point for point in first.get("series") or [] if point.get("index_value")]
    before = [point for point in index_points if _closed_before(market, point["date"], since)]
    index_by_date = {point["date"]: point["index_value"] for point in index_points}
    if not before:
        return None
    return {"market": market, "since": since, "base": sum(base for _, _, base in group), "index_base": before[-1]["index_value"],
            "dates": [day for day in dates if day in index_by_date],
            "values": [sum(values[day] for values in per_item) for day in dates if day in index_by_date],
            "index": [index_by_date[day] for day in dates if day in index_by_date]}


def index_item(groups: dict[tuple[str, str, str], list], market: str, block: str) -> dict[str, Any] | None:
    base = groups.get((market, block, "decision")) or []
    return base[0][0] if base else None


def stats(series: dict[str, Any], window: int | None = None) -> dict[str, Any]:
    """나눈 때부터(또는 최근 window거래일) 수익률·지수·지수 대비, 하루하루 지수 대비 차이의 '평균 ÷ 표준오차'."""
    values = [series["base"]] + series["values"]
    index = [series["index_base"]] + series["index"]
    days = len(series["values"])
    start = 0 if window is None or window >= days else days - window
    ret = values[-1] / values[start] - 1 if values[start] else None
    idx = index[-1] / index[start] - 1 if index[start] else None
    diffs = [(values[i] / values[i - 1]) - (index[i] / index[i - 1]) for i in range(1, len(values)) if values[i - 1] and index[i - 1]]
    t = None
    if len(diffs) >= 2:
        mean = sum(diffs) / len(diffs)
        sd = math.sqrt(sum((d - mean) ** 2 for d in diffs) / (len(diffs) - 1))
        t = round(mean / (sd / math.sqrt(len(diffs))), 2) if sd > 0 else None
    return {"days": days, "return": ret, "index": idx, "excess": (ret - idx) if ret is not None and idx is not None else None, "t": t}


def chance_label(days: int, t: float | None) -> str:
    if days < 10 or t is None:
        return "표본 부족"
    if t >= 2:
        return "지수보다 나음(우연 범위 밖)"
    if t <= -2:
        return "지수보다 못함(우연 범위 밖)"
    return "아직 우연 범위 안"


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:+.2f}%"


def _pp(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:+.2f}%p"


def block_lines(groups: dict[tuple[str, str, str], list], market: str, last: dict[str, float] | None = None) -> tuple[list[str], dict[str, float]]:
    """묶음별 '방식: 수익률 (지수 대비, 거래일, 판정)' 줄과 이번 지수 대비 값(지난주 비교용)."""
    lines, now = [], {}
    for block, title in BLOCK_NAMES.items():
        keys = [key for (m, b, key) in groups if m == market and b == block]
        if not keys:
            continue
        rows = []
        index_text = ""
        for key in sorted(keys, key=lambda name: list(KEY_NAMES).index(name)):
            series = combined(groups[(market, block, key)], index_item(groups, market, block))
            if not series or not series["values"]:
                continue
            result = stats(series)
            index_text = f"지수 {_pct(result['index'])} · {result['days']}거래일"
            change = ""
            name = f"{block}:{key}"
            if result["excess"] is not None:
                now[name] = result["excess"]
                if last and name in last:
                    change = f", 지난주보다 {_pp(result['excess'] - last[name])}"
            rows.append(f"{KEY_NAMES[key]} {_pct(result['return'])} (지수 대비 {_pp(result['excess'])}{change}) — {chance_label(result['days'], result['t'])}")
        if rows:
            lines.append(f"**{title}** · {index_text}")
            lines += [f"　{row}" for row in rows]
    return lines, now


# --- 이상 감지 ---------------------------------------------------------------------------------

def _last_buy(item: dict[str, Any]) -> str | None:
    buys = [trade.get("date") or (trade.get("time") or "")[:10] for trade in item.get("trades") or [] if trade.get("action") == "buy"]
    return max(buys) if buys else None


def anomalies(items: list[dict[str, Any]], market: str, day: str, archived: bool) -> list[tuple[str, str]]:
    """(중복 막기 키, 설명) 목록."""
    found: list[tuple[str, str]] = []
    if not archived:
        found.append((f"archive:{market}:{day}", f"판단 재료 기록이 {day} 것이 없습니다(장 마감 뒤 기록 실패)."))
    for item in items:
        if item["market"] != market or not item.get("managed") or item.get("status") in ("pending", "finished"):
            continue
        name, role = item.get("name") or item["id"], _role(item)
        series = item.get("series") or []
        if item.get("as_of") and item["as_of"] < day:
            found.append((f"stale:{item['id']}", f"{name}: 장부가 {item['as_of']}에 멈춤({day} 장 마감이 반영 안 됨)."))
        value, cash = item.get("value"), item.get("cash_left") or 0
        cash_ratio = cash / value if value else 0
        if series and value:
            peak = max(point["value"] for point in series)
            drop = value / peak - 1 if peak else 0
            if drop <= STOP_NEAR:
                found.append((f"stop:{item['id']}", f"{name}: 최고점 대비 {_pct(drop)} — 비상 정지(−15%)에 가까움."))
        if role in DECISION_ROLES and cash_ratio >= CASH_HIGH:
            last_buy = _last_buy(item)
            idle = [point for point in series if not last_buy or point["date"] > last_buy]
            recent = [point for point in series if point.get("index_value")][-(CASH_DAYS + 1):]
            index_up = recent[-1]["index_value"] / recent[0]["index_value"] - 1 if len(recent) > CASH_DAYS else None
            if len(idle) >= CASH_DAYS and index_up is not None and index_up >= CASH_INDEX_UP:
                found.append((f"cash:{item['id']}", f"{name}: {len(idle)}거래일째 현금 {round(cash_ratio * 100)}%인데 지수는 최근 {CASH_DAYS}거래일 {_pct(index_up)} — 약세장 판정이 상승을 놓치는 중일 수 있음."))
        if role is not None and role not in DECISION_ROLES and cash_ratio >= IDLE_CASH:
            last_trade = max((trade.get("date") or (trade.get("time") or "")[:10] for trade in item.get("trades") or []), default=None)
            idle = [point for point in series if not last_trade or point["date"] > last_trade]
            if len(idle) >= IDLE_DAYS:
                found.append((f"idle:{item['id']}", f"{name}: {len(idle)}거래일 매매 없이 현금 {round(cash_ratio * 100)}%."))
    groups = members(items)
    for (m, block, key), group in groups.items():
        if m != market or key != "shadow":
            continue
        mine, base = combined(group, index_item(groups, m, block)), combined(groups.get((m, block, "decision"), []))
        if not (mine and base):
            continue
        if len(mine["values"]) >= SAME_DAYS and mine["values"] == base["values"]:
            found.append((f"same:{market}:{block}", f"{MARKET_NAMES[market]} {BLOCK_NAMES[block]}: {len(mine['values'])}거래일째 원본과 결과가 똑같음 — 두 약세장 기준이 갈리는 날이 아직 없어 비교 정보가 없음. "
                                                    "(이 알림은 한 번만 보내고, 두 기준이 처음 갈리는 날 다시 알림)"))
        else:
            theirs = dict(zip(base["dates"], base["values"]))
            split_day = next((day for day, value in zip(mine["dates"], mine["values"]) if day in theirs and value != theirs[day]), None)
            if split_day:
                found.append((f"diverged:{market}:{block}", f"{MARKET_NAMES[market]} {BLOCK_NAMES[block]}: 두 약세장 기준이 {split_day}에 처음 갈림 — 이제부터 그림자와 원본 비교 정보가 생김."))
    return found


# 한 번만 보내는 알림(12-24): 그림자 '똑같음'이 7일마다 반복되던 것 → 처음 한 번, 갈린 날 한 번.
ONCE_PREFIXES = ("same:", "diverged:")


async def new_flags(found: list[tuple[str, str]]) -> list[str]:
    fresh = []
    for key, text in found:
        ttl = None if key.startswith(ONCE_PREFIXES) else FLAG_SECONDS
        if await redis.set(f"verify:flag:{key}", "1", nx=True, ex=ttl):
            fresh.append(text)
    return fresh


# --- 종목 기억을 판단에 써도 되는지 ---------------------------------------------------------------

def persistence(events: list[dict[str, Any]]) -> dict[str, Any]:
    """같은 종목 AI 추천마다, 그 추천 날 이미 5일 성적이 나와 있던 가장 최근 AI 추천(8일 이상 앞)과 성적 방향(지수 대비)이 같은 비율.
    켜면 AI가 보게 될 '이 종목 지난 성적'이 다음 성적을 예고하는지 보는 것."""
    by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        if event.get("type") == "ai_pick" and "x5" in (event.get("outcome") or {}):
            by_symbol[event["symbol"]].append(event)
    pairs = agree = 0
    for rows in by_symbol.values():
        rows.sort(key=lambda event: event["day"])
        for current in rows:
            day = datetime.fromisoformat(current["day"])
            known = [row for row in rows if (day - datetime.fromisoformat(row["day"])).days >= 8]
            if not known:
                continue
            pairs += 1
            agree += (known[-1]["outcome"]["x5"] > 0) == (current["outcome"]["x5"] > 0)
    return {"pairs": pairs, "agree": round(agree / pairs, 3) if pairs else None}


async def memory_status(market: str, record_sign: bool) -> dict[str, Any]:
    from .stock_memory import index_key, memory_key, scorecard

    market = market.lower()
    events: list[dict[str, Any]] = []
    for symbol in await redis.smembers(index_key(market)):
        events += await get_json(memory_key(market, symbol)) or []
    five = next((row for row in scorecard(events, 5) if row["type"] == "ai_pick"), {})
    twenty = next((row for row in scorecard(events, 20) if row["type"] == "ai_pick"), {})
    persist = persistence(events)
    signs_key = f"verify:memory:signs:{market}"
    signs = await get_json(signs_key) or []
    if record_sign and five.get("avg_excess") is not None:
        signs = (signs + [1 if five["avg_excess"] > 0 else -1])[-12:]
        await set_json(signs_key, signs, 120 * 24 * 3600)
    checks = {
        f"5일 채점 AI 추천 {MEMORY_MIN_5D}건 이상": (five.get("graded") or 0) >= MEMORY_MIN_5D,
        f"20일 채점 {MEMORY_MIN_20D}건 이상": (twenty.get("graded") or 0) >= MEMORY_MIN_20D,
        f"앞선 성적이 다음에도 같은 방향(짝 {PERSIST_MIN_PAIRS}개 이상, {round(PERSIST_MIN_AGREE * 100)}% 이상)":
            persist["pairs"] >= PERSIST_MIN_PAIRS and (persist["agree"] or 0) >= PERSIST_MIN_AGREE,
        f"주간 방향 {SIGN_WEEKS}주 연속 같음": len(signs) >= SIGN_WEEKS and len(set(signs[-SIGN_WEEKS:])) == 1,
    }
    return {"five": five, "twenty": twenty, "persist": persist, "signs": signs, "checks": checks, "ready": all(checks.values())}


def memory_lines(market: str, status: dict[str, Any]) -> list[str]:
    five, twenty, persist = status["five"], status["twenty"], status["persist"]
    hit = "-" if five.get("hit_rate") is None else f"{round(five['hit_rate'] * 100)}%"
    agree = "-" if persist["agree"] is None else f"{round(persist['agree'] * 100)}%"
    lines = [f"**종목 기억(AI 추천 성적)** · 5일 뒤 {five.get('graded') or 0}건 채점, 지수 이긴 비율 {hit}, "
             f"평균 {_pp(five.get('avg_excess'))} · 20일 뒤 {twenty.get('graded') or 0}건 · "
             f"앞선 성적이 다음에도 같은 방향 {agree}(짝 {persist['pairs']}개)"]
    lines += [f"　{'✅' if ok else '❌'} {name}" for name, ok in status["checks"].items()]
    return lines


# --- 보내기 ---------------------------------------------------------------------------------

async def users_items(api: Any) -> list[dict[str, Any]]:
    """자동 운용 포트폴리오가 있는 사용자들의 평가 결과(화면 '내 가상 포트폴리오'와 같은 계산)."""
    from .virtual import evaluate_portfolios, list_portfolios

    items = []
    async for key in redis.scan_iter("vp:v1:*", count=200):
        username = key.split(":", 2)[2]
        if any(portfolio.get("managed") for portfolio in await list_portfolios(username)):
            items += await evaluate_portfolios(api, username)
    return items


def daily_due(market: str, now: datetime) -> str | None:
    from .managed_live import market_session, price_day
    from .virtual import session_close

    if market_session(market.lower(), now)[0]:
        return None
    day = price_day(market.lower(), now)
    start = session_close(market, day) + DAILY_DELAY
    return day if start <= now < start + DAILY_WINDOW else None


def weekly_due(now: datetime) -> str | None:
    local = now.astimezone(KST)
    return local.date().isoformat() if local.weekday() == WEEKLY_DAY and WEEKLY_START <= local.time() < WEEKLY_END else None


async def judge_messages(groups: dict[tuple[str, str, str], list], market: str) -> list[str]:
    """20거래일이 새로 찬 묶음마다 판정 글."""
    out = []
    for block, title in BLOCK_NAMES.items():
        base = combined(groups.get((market, block, "decision"), []))
        if not base:
            continue
        days = len(base["values"])
        step = days // JUDGE_EVERY
        key = f"verify:judge:{market}:{block}:{base['since']}"
        if step < 1 or int(await redis.get(key) or 0) >= step:
            continue
        lines = [f"**{MARKET_NAMES[market]} {title}** — 나눈 때({base['since']})부터 {days}거래일, 최근 {JUDGE_EVERY}거래일 판정"]
        for (m, b, method), group in groups.items():
            if m != market or b != block:
                continue
            series = combined(group, index_item(groups, market, block))
            if not series or not series["values"]:
                continue
            recent, total = stats(series, JUDGE_EVERY), stats(series)
            lines.append(f"　{KEY_NAMES[method]}: 최근 {JUDGE_EVERY}거래일 {_pct(recent['return'])}(지수 {_pct(recent['index'])}, {_pp(recent['excess'])}) · "
                         f"나눈 때부터 {_pp(total['excess'])}, 하루 차이 평균÷표준오차 {total['t'] if total['t'] is not None else '-'} → **{chance_label(total['days'], total['t'])}**")
        await redis.set(key, str(step))
        out.append("\n".join(lines))
    return out


async def daily_once(api: Any, now: datetime) -> int:
    """시장마다 장 마감 뒤 한 번: 이상 감지 + (20거래일이 찼으면) 판정 보고."""
    from .archive import archive_path

    sent = 0
    items: list[dict[str, Any]] | None = None
    for market in ("KR", "US"):
        day = daily_due(market, now)
        if not day or not await redis.set(f"verify:daily:{market}:{day}", now.strftime("%H:%M"), nx=True, ex=3 * 24 * 3600):
            continue
        if items is None:
            items = await users_items(api)
        found = await new_flags(anomalies(items, market, day, archive_path(market, day).exists()))
        if found:
            await notify.send(content=f"🚨 **{MARKET_NAMES[market]} 자동 운용 이상 감지** ({day} 장 마감 뒤)\n" + "\n".join(f"- {text}" for text in found),
                              kind="verify", mention=True)
            sent += 1
        for message in await judge_messages(members(items), market):
            await notify.send(content=f"⚖️ **20거래일 판정 보고**\n{message}\n(하루 차이 평균÷표준오차가 ±2 안이면 운으로도 나올 수 있는 차이)",
                              kind="verify", mention=True)
            sent += 1
    return sent


async def weekly_once(api: Any, now: datetime) -> bool:
    day = weekly_due(now)
    if not day or not await redis.set(f"verify:weekly:{day}", now.strftime("%H:%M"), nx=True, ex=3 * 24 * 3600):
        return False
    items = await users_items(api)
    groups = members(items)
    last = await get_json("verify:weekly:last") or {}
    embeds, snapshot, ready = [], {}, []
    for market in ("KR", "US"):
        lines, now_values = block_lines(groups, market, last.get(market))
        snapshot[market] = now_values
        status = await memory_status(market, record_sign=True)
        lines += [""] + memory_lines(market, status)
        if status["ready"] and await redis.set(f"verify:memory-ready:{market}", day, nx=True):
            ready.append(market)
        embeds.append({"title": f"{MARKET_NAMES[market]} 주간 검증 · {day}", "description": "\n".join(lines) or "자료 없음", "color": notify.COLORS["info"]})
    await set_json("verify:weekly:last", snapshot, 30 * 24 * 3600)
    await notify.send(content="🧪 **주간 검증 점검** — 나눈 때부터 지수 대비, 판정은 20거래일마다 따로 옵니다", embeds=embeds, kind="verify", mention=True)
    for market in ready:
        await notify.send(content=f"✅ **{MARKET_NAMES[market]} 종목 기억을 판단에 써도 되는 조건을 처음으로 모두 채웠습니다** — 켤지 정해 주세요(USE_IN_DECISIONS).",
                          kind="verify", mention=True)
    return True


async def verify_loop(api: Any) -> None:
    while True:
        now = datetime.now(KST)
        try:
            await daily_once(api, now)
            await weekly_once(api, now)
        except Exception:
            logger.exception("verify report failed")
        await asyncio.sleep(LOOP_SECONDS)
