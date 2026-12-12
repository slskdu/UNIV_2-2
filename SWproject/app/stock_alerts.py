"""종목 소식 알림(12-05): 보유·관심·자동 운용 종목의 새 기사와 하루 정리(소식·앞으로 볼 점)를 Discord와 웹 화면으로.

- 대상 종목(사용자가 고름): 실제 계좌 보유(토스 키가 연결돼 있을 때) · 관심 종목 · 가상 자동 운용 보유(계속 보유하는 지수 ETF 제외).
- 실시간: 30분마다 종목별 Google 뉴스(최근 1일)를 확인해 처음 보는 기사 중 AI(없으면 제목 규칙)가
  '강한 호재'·'강한 악재'로 본 것만 바로 알림. 같은 이야기를 여러 매체가 쓴 것은 한 번만. 종목을 처음 볼 때는
  이미 나온 기사를 '본 것'으로만 표시하고 알리지 않음(처음 켤 때 알림이 쏟아지지 않게).
  Google 뉴스 RSS는 진짜 실시간이 아니라 몇 분~수십 분 늦게 올라오는 경우도 있습니다.
- 하루 정리: 장 시작 전(국장 08:20, 미장 뉴욕 08:30 = 한국 22:30, 서머타임 21:30)과 장 마감 뒤(마감 30분 뒤)에
  시장마다 종목별 최근 기사 수·호재/악재·주가 흐름과 AI가 쓴 '소식 요약'·'앞으로 볼 점'(참고용, 매수·매도 권유 아님).
- 받는 곳: 웹(내 계좌 탭 '종목 소식 알림' 목록, 최근 200건)과 Discord(서버에 연결된 한 채널).
- 국내 공시(DART)는 API 키가 따로 필요해 아직 넣지 않았습니다(공시 기사는 뉴스로 들어옴).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import notify
from .account import AccountClient, get_watchlist, normalize_holdings
from .ai_client import ai_enabled, chat_completion
from .briefing import KST
from .market_calendar import is_trading_day
from .news_classifier import NEGATIVE, POSITIVE, _ai_labels, classify_articles, merge_ai_labels
from .redis_client import get_json, redis, set_json
from .sector_news import collect_news, title_similarity
from .virtual import ledger_key, list_portfolios, session_close

logger = logging.getLogger(__name__)

SETTINGS_KEY = "alerts:settings:v1:{username}"
FEED_KEY = "alerts:feed:v1:{username}"
SEEN_KEY = "alerts:seen:v1:{symbol}"
HOLDINGS_KEY = "alerts:holdings:v1:{username}"
FEED_MAX = 1000  # 새 기사 알림이 하루 수십 건이라 200건이면 사흘 만에 밀려남(12-12)
NEWS_CACHE_KEY = "alerts:news:v1:{symbol}"
NEWS_CACHE_SECONDS = 20 * 60  # 실시간·하루 정리·급변동이 같은 종목 기사를 다시 검색하지 않게
NEWS_CACHE_ARTICLES = 20
SEARCH_PAUSE = 1.0  # 실시간 확인 때 종목 사이 쉬는 초(Google 뉴스 429 방지)
COOLDOWN_KEY = "alerts:cool:v1:{symbol}:{tone}"
COOLDOWN_SECONDS = 6 * 3600  # 같은 종목·같은 방향(강한 호재/악재)은 6시간에 한 번만
MORE_TITLES = 5
SEEN_MAX = 300
SEEN_TTL = 7 * 24 * 3600
HOLDINGS_TTL = 30 * 60
REALTIME_SECONDS = 30 * 60
LOOP_SECONDS = 5 * 60
FRESH_HOURS = 12  # 이보다 오래된 기사는 새로 검색에 걸려도 알리지 않음
SIMILAR = 0.5  # 이미 본 기사 제목과 이만큼 비슷하면 같은 이야기로 봄
NEW_YORK = ZoneInfo("America/New_York")
OPEN_WINDOWS = {"KR": (KST, time(8, 20), time(9, 0)), "US": (NEW_YORK, time(8, 30), time(9, 30))}
CLOSE_DELAY = timedelta(minutes=30)
CLOSE_WINDOW = timedelta(hours=4)
SOURCE_LABELS = {"real": "보유", "watch": "관심", "virtual": "자동 운용"}
MARKET_LABELS = {"KR": "국장", "US": "미장"}
DIGEST_TITLES = 8
AI_STOCKS_PER_CALL = 8

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False,
    "sources": {"real": True, "watch": True, "virtual": True},
    "channels": {"discord": True, "web": True},
    "realtime": True,
    "daily_open": True,
    "daily_close": True,
    "price": True,  # 주가 급변동(전일 종가 대비 ±5·8·12%를 처음 넘을 때)
    "exit": True,  # 매도 신호가 새로 생길 때(실제 보유·관심 종목)
}


# --- 설정 ------------------------------------------------------------------------------------

def normalize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """저장된(또는 화면에서 받은) 설정을 기본값과 합쳐 참/거짓만 남깁니다."""
    raw = raw or {}
    out: dict[str, Any] = {}
    for key, default in DEFAULT_SETTINGS.items():
        if isinstance(default, dict):
            given = raw.get(key) if isinstance(raw.get(key), dict) else {}
            out[key] = {name: bool(given.get(name, value)) for name, value in default.items()}
        else:
            out[key] = bool(raw.get(key, default))
    return out


async def load_settings(username: str) -> dict[str, Any]:
    return normalize_settings(await get_json(SETTINGS_KEY.format(username=username)))


async def save_settings(username: str, raw: dict[str, Any]) -> dict[str, Any]:
    settings = normalize_settings(raw)
    await redis.set(SETTINGS_KEY.format(username=username), json.dumps(settings, ensure_ascii=False))
    return settings


async def alert_users() -> list[tuple[str, dict[str, Any]]]:
    """알림을 켠 사용자와 설정."""
    users = []
    async for key in redis.scan_iter("alerts:settings:v1:*", count=200):
        username = key.split(":", 3)[3]
        settings = await load_settings(username)
        if settings["enabled"]:
            users.append((username, settings))
    return users


# --- 대상 종목 -------------------------------------------------------------------------------

def market_of(symbol: str, hint: str | None = None) -> str:
    hint = (hint or "").upper()
    if hint in ("KR", "US"):
        return hint
    return "KR" if re.fullmatch(r"\d{6}", symbol or "") else "US"


def _add(targets: dict[str, dict[str, Any]], symbol: str, name: str, market: str, source: str, **extra: Any) -> None:
    if not symbol:
        return
    entry = targets.setdefault(symbol, {"symbol": symbol, "name": name or symbol, "market": market, "sources": []})
    if source not in entry["sources"]:
        entry["sources"].append(source)
    for key, value in extra.items():
        if value is not None and key not in entry:
            entry[key] = value  # 실제 보유 평균가(average_price), 관심 등록일(watch_since)


async def virtual_holdings(username: str) -> list[dict[str, Any]]:
    """운용 중인 자동 운용 포트폴리오들이 지금 가진 종목(계속 보유하는 지수 ETF는 뺌)."""
    found: dict[str, dict[str, Any]] = {}
    for portfolio in await list_portfolios(username):
        if not portfolio.get("managed"):
            continue
        ledger = await get_json(ledger_key(username, portfolio["id"])) or {}
        for symbol, item in (ledger.get("held") or {}).items():
            if item.get("fixed") or symbol in found:
                continue
            found[symbol] = {"symbol": symbol, "name": item.get("name") or symbol, "market": portfolio.get("market", "")}
    return list(found.values())


async def real_holdings(username: str) -> tuple[list[dict[str, Any]], str | None]:
    """실제 계좌 보유 종목(30분 캐시). 키가 없거나 실패하면 빈 목록과 이유."""
    cached = await get_json(HOLDINGS_KEY.format(username=username))
    if cached is not None:
        return cached, None
    from .users import get_user, user_api  # 순환 import를 피하려 함수 안에서

    user = await get_user(username)
    if not user or not (user.get("toss") or {}).get("client_id"):
        return [], "토스 키가 연결되지 않아 실제 계좌 보유 종목은 볼 수 없습니다."
    try:
        api = await user_api(user)
        items = normalize_holdings(await AccountClient(api).holdings())["items"]
    except Exception as error:
        logger.warning("alert holdings failed: %s %s", username, type(error).__name__)
        return [], "실제 계좌 보유 종목을 불러오지 못했습니다."
    holdings = [{"symbol": item["symbol"], "name": item["name"], "market": item.get("market") or "", "average_price": item.get("average_price")}
                for item in items if item.get("symbol")]
    await set_json(HOLDINGS_KEY.format(username=username), holdings, HOLDINGS_TTL)
    return holdings, None


async def collect_targets(username: str, settings: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """설정에서 고른 출처의 종목을 합칩니다. 같은 종목은 출처를 함께 표시."""
    targets: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    sources = settings["sources"]
    if sources["real"]:
        holdings, note = await real_holdings(username)
        if note:
            notes.append(note)
        for item in holdings:
            _add(targets, item["symbol"], item["name"], market_of(item["symbol"], item.get("market")), "real", average_price=item.get("average_price"))
    if sources["watch"]:
        for item in await get_watchlist(username):
            _add(targets, item["symbol"], item.get("name", ""), market_of(item["symbol"]), "watch", watch_since=item.get("added_at"))
    if sources["virtual"]:
        for item in await virtual_holdings(username):
            _add(targets, item["symbol"], item["name"], market_of(item["symbol"], item.get("market")), "virtual")
    return list(targets.values()), notes


OPTION_PAGE = re.compile(r"\b(?:put|call)\b.*\([A-Z.]{1,6}\d{6}[PC]\d+\)", re.IGNORECASE)  # 옵션 시세 페이지(기사 아님)


def drop_noise(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [article for article in articles if not OPTION_PAGE.search(article.get("title", ""))]


async def fetch_news(stock: dict[str, Any], max_articles: int) -> list[dict[str, Any]]:
    """종목 기사(최근 1일). 20분 동안은 저장해 둔 결과를 다시 씀(빈 결과는 429일 수 있어 저장 안 함)."""
    key = NEWS_CACHE_KEY.format(symbol=stock["symbol"])
    cached = await get_json(key)
    if cached is None:
        cached = drop_noise(await collect_news(search_targets(stock), days=1, per_target=10, max_articles=NEWS_CACHE_ARTICLES))
        if cached:
            await set_json(key, cached, NEWS_CACHE_SECONDS)
    return cached[:max_articles]


def search_targets(stock: dict[str, Any]) -> list[dict[str, Any]]:
    """종목 하나의 검색어: 한국어 이름(한국판), 미장은 티커로 미국판도.

    '풀'·'DB'처럼 두 글자 이하 이름은 다른 기사 제목에도 흔히 들어가므로 국장은 '주가'를 붙여 찾고,
    미장은 한국어 이름 검색을 빼고 티커로만 찾습니다.
    """
    name, symbol = stock["name"], stock["symbol"]
    us = stock["market"] == "US"
    short = len(name.replace(" ", "")) <= 2
    targets = [] if us and short else [{"label": name, "query": f'"{name}" 주가' if short else f'"{name}"', "kind": "stock"}]
    if us and re.fullmatch(r"[A-Z.\-]{1,6}", symbol):
        targets.append({"label": name, "query": f"{symbol} stock", "kind": "stock", "names": [], "tickers": [symbol], "edition": "us"})
    return targets


# --- 실시간 새 기사 --------------------------------------------------------------------------

async def new_articles(symbol: str, articles: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """처음 보는 기사만. 종목을 처음 볼 때는 모두 본 것으로 표시만 하고 빈 목록."""
    key = SEEN_KEY.format(symbol=symbol)
    seen = await get_json(key)
    first = seen is None
    seen = seen or {"urls": [], "titles": []}
    cutoff = (now - timedelta(hours=FRESH_HOURS)).timestamp()
    fresh = []
    for article in sorted(articles, key=lambda item: item.get("published_ts", 0)):
        title = article.get("title", "")
        if article["url"] in seen["urls"] or any(title_similarity(title, old) >= SIMILAR for old in seen["titles"]):
            continue
        seen["urls"].append(article["url"])
        seen["titles"].append(title)
        if not first and article.get("published_ts", 0) >= cutoff:
            fresh.append(article)
    seen = {"urls": seen["urls"][-SEEN_MAX:], "titles": seen["titles"][-SEEN_MAX:]}
    await set_json(key, seen, SEEN_TTL)
    return fresh


async def label_articles(articles: list[dict[str, Any]], subject: str) -> list[dict[str, Any]]:
    """제목 규칙으로 먼저 분류하고, AI가 되면 AI 판정(강한 호재·호재·중립·악재·강한 악재·무관)으로 바꿉니다."""
    if not articles:
        return []
    from .translator import attach_korean_titles

    try:
        articles = await attach_korean_titles(articles)
    except Exception:
        logger.exception("alert translation failed")
    classified = [{**article, "tone_source": "rule"} for article in classify_articles(articles)]
    if not ai_enabled():
        return classified
    titles = [article.get("title_ko") or article["title"] for article in classified]
    try:
        labels = await _ai_labels(titles, subject)
    except Exception:
        logger.warning("alert AI labels failed: %s", subject)
        return classified
    if len(labels) != len(titles):
        return classified
    return merge_ai_labels(classified, [labels], batch_size=len(titles))[0]


def is_important(article: dict[str, Any]) -> bool:
    return bool(article.get("tone_strong")) and article.get("tone") in (POSITIVE, NEGATIVE)


def group_alerts(stock: dict[str, Any], articles: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """같은 종목·같은 방향의 강한 기사는 한 알림으로: 가장 최근 기사 + 같은 소식 제목 몇 개."""
    by_tone: dict[str, list[dict[str, Any]]] = {}
    for article in sorted(articles, key=lambda item: item.get("published_ts", 0), reverse=True):
        by_tone.setdefault(article.get("tone", ""), []).append(article)
    items = []
    for group in by_tone.values():
        item = alert_item(stock, group[0], now)
        item["more"] = [{"title": article.get("title_ko") or article["title"], "url": article["url"]} for article in group[1:1 + MORE_TITLES]]
        item["more_count"] = len(group) - 1
        items.append(item)
    return items


async def pass_cooldown(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """같은 종목·같은 방향 알림을 6시간 안에 또 보냈으면 뺍니다(제목만 다른 같은 사건 반복 방지). 뺀 기사는 하루 정리에 들어감."""
    kept = []
    for item in items:
        key = COOLDOWN_KEY.format(symbol=item["symbol"], tone=item["tone"])
        if await redis.set(key, now.strftime("%Y-%m-%d %H:%M"), nx=True, ex=COOLDOWN_SECONDS):
            kept.append(item)
    return kept


def alert_item(stock: dict[str, Any], article: dict[str, Any], now: datetime) -> dict[str, Any]:
    return {
        "kind": "news", "time": now.strftime("%Y-%m-%d %H:%M"), "market": stock["market"],
        "symbol": stock["symbol"], "name": stock["name"],
        "title": article.get("title_ko") or article["title"], "original_title": article["title"] if article.get("title_ko") else "",
        "url": article["url"], "publisher": article.get("publisher", ""), "published_at": article.get("published_at", ""),
        "label": ("강한 " if article.get("tone_strong") else "") + article.get("tone", ""), "tone": article.get("tone", ""),
        "by": "AI" if article.get("tone_source") == "ai" else "규칙",
    }


async def push_feed(username: str, items: list[dict[str, Any]]) -> None:
    if not items:
        return
    key = FEED_KEY.format(username=username)
    feed = await get_json(key) or []
    feed = (items[::-1] + feed)[:FEED_MAX]  # 최신이 앞
    await redis.set(key, json.dumps(feed, ensure_ascii=False))


async def get_feed(username: str, limit: int = 50) -> list[dict[str, Any]]:
    return (await get_json(FEED_KEY.format(username=username)) or [])[:limit]


def news_message(items: list[dict[str, Any]], sources: dict[str, list[str]]) -> str:
    """실시간 알림 Discord 글."""
    lines = ["📰 **종목 소식 알림** (강한 호재·악재만)"]
    for item in items:
        mark = "🔴" if item["tone"] == POSITIVE else "🔵"
        tags = "·".join(SOURCE_LABELS[source] for source in sources.get(item["symbol"], []))
        lines.append(f"{mark} **{item['name']}** ({MARKET_LABELS.get(item['market'], item['market'])}{' · ' + tags if tags else ''}) "
                     f"{item['label']}({item['by']}) — {item['title']} <{item['url']}>")
        if item.get("more_count"):
            lines.append(f"   └ 같은 방향 소식 {item['more_count']}건 더: " + " / ".join(more["title"] for more in item.get("more", [])[:2]))
    return "\n".join(lines)


async def realtime_once(now: datetime, users: list[tuple[str, dict[str, Any]]] | None = None) -> int:
    """알림을 켠 사용자들의 종목을 한 번 확인합니다. 보낸 알림 수를 돌려줍니다."""
    users = users if users is not None else await alert_users()
    users = [(username, settings) for username, settings in users if settings["realtime"]]
    if not users:
        return 0
    per_user: dict[str, list[dict[str, Any]]] = {}
    stocks: dict[str, dict[str, Any]] = {}
    for username, settings in users:
        targets, _ = await collect_targets(username, settings)
        per_user[username] = targets
        for target in targets:
            stocks.setdefault(target["symbol"], target)
    async def check(stock: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            articles = await fetch_news(stock, 20)
            fresh = await new_articles(stock["symbol"], articles, now)
            labeled = await label_articles(fresh, stock["name"])
        except Exception:
            logger.exception("alert check failed: %s", stock["symbol"])
            return []
        return await pass_cooldown(group_alerts(stock, [article for article in labeled if is_important(article)], now), now)

    # 한 종목씩 차례로(동시에 여러 개 검색하면 Google 뉴스가 429로 막음)
    found: dict[str, list[dict[str, Any]]] = {}
    for index, stock in enumerate(stocks.values()):
        if index and SEARCH_PAUSE:
            await asyncio.sleep(SEARCH_PAUSE)
        found[stock["symbol"]] = await check(stock)
    sent = 0
    for username, settings in users:
        mine = {target["symbol"]: target["sources"] for target in per_user[username]}
        items = [item for symbol in mine for item in found.get(symbol, [])]
        if not items:
            continue
        sent += len(items)
        if settings["channels"]["web"]:
            await push_feed(username, items)
        if settings["channels"]["discord"]:
            await notify.send(content=news_message(items, mine), kind="alerts")
    return sent


# --- 하루 정리(장 시작 전·장 마감 뒤) -----------------------------------------------------------

def digest_due(market: str, kind: str, now: datetime) -> str | None:
    """지금 보낼 하루 정리가 있으면 그 거래일(YYYY-MM-DD), 없으면 None."""
    if kind == "open":
        zone, start, end = OPEN_WINDOWS[market]
        local = now.astimezone(zone)
        if is_trading_day(market, local.date()) and start <= local.time() < end:
            return local.date().isoformat()
        return None
    local_day = now.astimezone(NEW_YORK if market == "US" else KST).date()
    for day in (local_day, local_day - timedelta(days=1)):
        if not is_trading_day(market, day):
            continue
        ready = session_close(market, day.isoformat()) + CLOSE_DELAY
        if ready <= now < ready + CLOSE_WINDOW:
            return day.isoformat()
    return None


def _change(rows: list[dict[str, Any]], days: int) -> float | None:
    if len(rows) <= days or not rows[-1 - days].get("close"):
        return None
    return round((rows[-1]["close"] / rows[-1 - days]["close"] - 1) * 100, 2)


def price_line(rows: list[dict[str, Any]]) -> str:
    parts = [f"{label} {value:+.2f}%" for label, value in (("1일", _change(rows, 1)), ("5일", _change(rows, 5)), ("20일", _change(rows, 20))) if value is not None]
    return " · ".join(parts)


def rule_digest(stock: dict[str, Any], articles: list[dict[str, Any]]) -> dict[str, Any]:
    """AI 없이: 기사 수·호재/악재와 가장 최근 제목."""
    positive = sum(1 for article in articles if article.get("tone") == POSITIVE)
    negative = sum(1 for article in articles if article.get("tone") == NEGATIVE)
    tone = "긍정" if positive > negative else "부정" if negative > positive else "중립"
    if not articles:
        return {"news": "최근 하루 새 기사가 없습니다.", "outlook": "", "tone": "중립"}
    latest = articles[0].get("title_ko") or articles[0]["title"]
    return {"news": f"기사 {len(articles)}건(호재 {positive}·악재 {negative}). 최근: {latest}", "outlook": "", "tone": tone}


async def ai_digest(stocks: list[dict[str, Any]], kind: str) -> dict[str, dict[str, str]]:
    """종목별 '소식 요약'·'앞으로 볼 점'(AI, 종목 8개씩 한 번). 실패하면 빈 dict(규칙으로 대신)."""
    if not ai_enabled() or not stocks:
        return {}
    when = "장 시작 전: 밤사이·최근 하루 소식과 오늘 볼 점" if kind == "open" else "장 마감 뒤: 오늘 소식과 다음 거래일에 볼 점"
    result: dict[str, dict[str, str]] = {}
    for start in range(0, len(stocks), AI_STOCKS_PER_CALL):
        chunk = stocks[start:start + AI_STOCKS_PER_CALL]
        rows = [{"symbol": stock["symbol"], "name": stock["name"], "price": stock["price"], "titles": stock["titles"]} for stock in chunk]
        prompt = (
            f"투자 참고용 종목 소식 정리({when})입니다. 아래 종목마다 최근 기사 제목과 주가 흐름을 보고\n"
            "- news: 무슨 소식이 있었는지 한국어 1~2문장(제목에 있는 사실만, 기사가 없으면 '새 소식 없음')\n"
            "- outlook: 앞으로 지켜볼 점 1~2문장(예정된 일정·확인할 변수·흐름이 이어질지 등. 주가를 단정해 예측하거나 사라·팔라고 하지 말 것)\n"
            "- tone: 소식 전체의 분위기 '긍정'|'중립'|'부정'\n"
            '을 JSON으로만 답하세요: {"stocks": [{"symbol": "...", "news": "...", "outlook": "...", "tone": "..."}]}\n\n'
            + json.dumps(rows, ensure_ascii=False)
        )
        try:
            answer = await chat_completion([{"role": "user", "content": prompt}], temperature=0.2, json_mode=True, timeout=30.0)
            for row in json.loads(answer).get("stocks", []):
                symbol = str(row.get("symbol", ""))
                if symbol in {stock["symbol"] for stock in chunk}:
                    tone = str(row.get("tone", "중립"))
                    result[symbol] = {"news": str(row.get("news", "")).strip()[:300], "outlook": str(row.get("outlook", "")).strip()[:300],
                                      "tone": tone if tone in ("긍정", "중립", "부정") else "중립"}
        except Exception:
            logger.warning("alert AI digest failed (%d stocks)", len(chunk))
    return result


async def build_digest(api: Any, market: str, kind: str, stocks: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """종목별 하루 정리(사용자 여럿이 같은 종목을 보면 한 번만 계산)."""
    from .managed_live import recent_candles

    candles = await recent_candles(api, [stock["symbol"] for stock in stocks], now.date().isoformat()) if api else {}
    semaphore = asyncio.Semaphore(1)  # Google 뉴스 429 방지(실시간 확인과 같은 기준)

    async def news_for(stock: dict[str, Any]) -> list[dict[str, Any]]:
        async with semaphore:
            try:
                articles = await fetch_news(stock, 15)
            except Exception:
                logger.exception("alert digest news failed: %s", stock["symbol"])
                return []
        from .translator import attach_korean_titles

        try:
            articles = await attach_korean_titles(articles)
        except Exception:
            pass
        return classify_articles(articles)

    news = await asyncio.gather(*(news_for(stock) for stock in stocks))
    rows = []
    for stock, articles in zip(stocks, news):
        rows.append({**stock, "articles": articles, "price": price_line(candles.get(stock["symbol"], [])),
                     "titles": [article.get("title_ko") or article["title"] for article in articles[:DIGEST_TITLES]]})
    written = await ai_digest(rows, kind)
    out = []
    for row in rows:
        text = written.get(row["symbol"]) or rule_digest(row, row["articles"])
        positive = sum(1 for article in row["articles"] if article.get("tone") == POSITIVE)
        negative = sum(1 for article in row["articles"] if article.get("tone") == NEGATIVE)
        out.append({
            "symbol": row["symbol"], "name": row["name"], "market": market, "price": row["price"],
            "count": len(row["articles"]), "positive": positive, "negative": negative,
            "news": text["news"], "outlook": text["outlook"], "tone": text["tone"], "by": "AI" if row["symbol"] in written else "규칙",
            "articles": [{"title": article.get("title_ko") or article["title"], "url": article["url"]} for article in row["articles"][:3]],
        })
    return out


def digest_embeds(market: str, kind: str, day: str, items: list[dict[str, Any]], sources: dict[str, list[str]]) -> list[dict[str, Any]]:
    title = f"{MARKET_LABELS[market]} {'장 시작 전 종목 소식·볼 점' if kind == 'open' else '장 마감 종목 소식 정리'} ({day})"
    embeds, block = [], []
    for item in items:
        tags = "·".join(SOURCE_LABELS[source] for source in sources.get(item["symbol"], []))
        lines = [f"**{item['name']}** ({tags}) {item['price']} · 기사 {item['count']}건(호재 {item['positive']}·악재 {item['negative']}) · {item['tone']}",
                 f"소식: {item['news']}"]
        if item["outlook"]:
            lines.append(f"볼 점: {item['outlook']}")
        block.append("\n".join(lines))
        if len(block) == 5:
            embeds.append(block)
            block = []
    if block:
        embeds.append(block)
    color = notify.COLORS["info"]
    return [{"title": title if index == 0 else f"{title} ({index + 1})", "description": "\n\n".join(part), "color": color,
             "footer": {"text": "참고용 정리입니다. 매수·매도 권유가 아닙니다."}} for index, part in enumerate(embeds)]


async def daily_once(api: Any, now: datetime, users: list[tuple[str, dict[str, Any]]] | None = None) -> int:
    """보낼 때가 된 하루 정리를 보냅니다. 보낸 사용자 수."""
    sent = 0
    for market in ("KR", "US"):
        for kind in ("open", "close"):
            day = digest_due(market, kind, now)
            if not day:
                continue
            if users is None:
                users = await alert_users()
            wanted = [(username, settings) for username, settings in users if settings[f"daily_{kind}"]]
            if not wanted or not await redis.set(f"alerts:daily:{kind}:{market}:{day}", now.strftime("%H:%M"), nx=True, ex=3 * 24 * 3600):
                continue
            per_user, stocks = {}, {}
            for username, settings in wanted:
                targets = [target for target in (await collect_targets(username, settings))[0] if target["market"] == market]
                per_user[username] = targets
                for target in targets:
                    stocks.setdefault(target["symbol"], target)
            if not stocks:
                continue
            try:
                items = {item["symbol"]: item for item in await build_digest(api, market, kind, list(stocks.values()), now)}
            except Exception:
                logger.exception("alert digest failed: %s %s", market, kind)
                continue
            for username, settings in wanted:
                mine = {target["symbol"]: target["sources"] for target in per_user[username]}
                rows = [items[symbol] for symbol in mine if symbol in items]
                if not rows:
                    continue
                rows.sort(key=lambda row: -row["count"])
                sent += 1
                if settings["channels"]["web"]:
                    await push_feed(username, [{"kind": f"daily_{kind}", "time": now.strftime("%Y-%m-%d %H:%M"), "market": market, "day": day,
                                                "items": [{**row, "sources": mine[row["symbol"]]} for row in rows]}])
                if settings["channels"]["discord"]:
                    await notify.send(embeds=digest_embeds(market, kind, day, rows, mine), kind="alerts")
    return sent


# --- 주가 급변동·매도 신호(장중 5분마다) ------------------------------------------------------

MOVE_LEVELS = (0.05, 0.08, 0.12)
MOVE_KEY = "alerts:move:v1:{username}:{market}:{day}"
EXIT_KEY = "alerts:exit:v1:{username}"


def day_change(rows: list[dict[str, Any]], day: str) -> tuple[float, float] | None:
    """(오늘 지금 가격, 전일 종가 대비 변화율). 오늘 봉이 없으면 None."""
    rows = [row for row in rows if row.get("close")]
    if len(rows) < 2 or rows[-1]["date"] != day or not rows[-2]["close"]:
        return None
    return rows[-1]["close"], rows[-1]["close"] / rows[-2]["close"] - 1


def move_level(change: float) -> int:
    """넘은 단계 수(0이면 아직 ±5% 안)."""
    return sum(1 for level in MOVE_LEVELS if abs(change) >= level)


def new_exit_signals(target: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """실제 보유(평균가)나 관심 종목(관심 등록일 종가)을 기준으로 본 매도 신호. 자동 운용만 가진 종목은 매매 알림이 따로 있어 제외."""
    from .exit_signals import exit_signals

    rows = [row for row in rows if row.get("close")]
    if not rows:
        return None
    if target.get("average_price") and "real" in target["sources"]:
        result = exit_signals(rows, target["average_price"], None)
        basis = f"평균 매입가 {target['average_price']:,.2f}"
    elif target.get("watch_since") and "watch" in target["sources"]:
        since = [row for row in rows if row["date"] >= target["watch_since"]]
        if not since:
            return None
        result = exit_signals(rows, since[0]["close"], since[0]["date"])
        basis = f"관심 등록({since[0]['date']}) 종가 {since[0]['close']:,.2f}"
    else:
        return None
    sells = [signal for signal in result.get("signals", []) if signal.get("level") == "sell"]
    return {"signals": sells, "basis": basis} if sells else None


def move_message(items: list[dict[str, Any]], sources: dict[str, list[str]]) -> str:
    lines = ["⚡ **주가 급변동·매도 신호**"]
    for item in items:
        tags = "·".join(SOURCE_LABELS[source] for source in sources.get(item["symbol"], []))
        head = f"**{item['name']}** ({MARKET_LABELS.get(item['market'], item['market'])}{' · ' + tags if tags else ''})"
        if item["kind"] == "move":
            mark = "📈" if item["change"] > 0 else "📉"
            lines.append(f"{mark} {head} 전일 대비 {item['change'] * 100:+.1f}% (지금 {item['price']:,.2f}) · {item['index_text']}")
        else:
            lines.append(f"🚨 {head} 매도 신호: " + " / ".join(f"{signal['label']} — {signal['text']}" for signal in item["signals"]) + f" ({item['basis']})")
        for article in item.get("articles", []):
            lines.append(f"   └ {article['title']} <{article['url']}>")
    return "\n".join(lines)


def index_text(market: str, change: float | None, stock_change: float) -> str:
    name = "코스피" if market == "KR" else "S&P 500(SPY)"
    if change is None:
        return f"{name} 정보 없음"
    gap = stock_change - change
    note = "시장 전체가 함께 움직임" if abs(change) >= abs(stock_change) * 0.6 else "종목만 크게 움직임"
    return f"{name} {change * 100:+.1f}% → {note}(차이 {gap * 100:+.1f}%p)"


async def recent_titles(stock: dict[str, Any], count: int = 2) -> list[dict[str, str]]:
    try:
        articles = await fetch_news(stock, 6)
        from .translator import attach_korean_titles

        articles = await attach_korean_titles(articles[:count])
    except Exception:
        logger.warning("move news failed: %s", stock["symbol"])
        return []
    return [{"title": article.get("title_ko") or article["title"], "url": article["url"]} for article in articles[:count]]


async def price_once(api: Any, now: datetime, users: list[tuple[str, dict[str, Any]]] | None = None) -> int:
    """장이 열린 시장의 대상 종목 지금 가격을 보고 급변동·새 매도 신호를 알립니다. 보낸 알림 수."""
    from .briefing import MARKET_GAUGES
    from .managed_live import market_session, recent_candles

    users = users if users is not None else await alert_users()
    users = [(username, settings) for username, settings in users if settings["price"] or settings["exit"]]
    sent = 0
    for market in ("KR", "US"):
        is_open, day = market_session(market, now)
        if not is_open or not users:
            continue
        per_user: dict[str, list[dict[str, Any]]] = {}
        stocks: dict[str, dict[str, Any]] = {}
        for username, settings in users:
            targets = [target for target in (await collect_targets(username, settings))[0] if target["market"] == market]
            per_user[username] = targets
            for target in targets:
                stocks.setdefault(target["symbol"], target)
        if not stocks:
            continue
        index_symbol = MARKET_GAUGES[market][0][0]
        candles = await recent_candles(api, [*stocks, index_symbol], now.date().isoformat())
        index_move = day_change(candles.get(index_symbol, []), day)
        news_cache: dict[str, list[dict[str, str]]] = {}
        for username, settings in users:
            move_key = MOVE_KEY.format(username=username, market=market, day=day)
            moved = await get_json(move_key) or {}
            exits = await get_json(EXIT_KEY.format(username=username)) or {}
            items = []
            for target in per_user[username]:
                rows = candles.get(target["symbol"], [])
                now_move = day_change(rows, day)
                if settings["price"] and now_move:
                    price, change = now_move
                    level, side = move_level(change), "up" if change > 0 else "down"
                    state = moved.setdefault(target["symbol"], {"up": 0, "down": 0})
                    if level > state[side]:
                        state[side] = level
                        items.append({"kind": "move", "symbol": target["symbol"], "name": target["name"], "market": market, "price": price,
                                      "change": round(change, 4), "level": MOVE_LEVELS[level - 1],
                                      "index_change": round(index_move[1], 4) if index_move else None,
                                      "index_text": index_text(market, index_move[1] if index_move else None, change)})
                if settings["exit"]:
                    found = new_exit_signals(target, rows)
                    keys = sorted(signal["key"] for signal in found["signals"]) if found else []
                    old = exits.get(target["symbol"], [])
                    if found and any(key not in old for key in keys):
                        items.append({"kind": "exit", "symbol": target["symbol"], "name": target["name"], "market": market,
                                      "signals": [{"key": signal["key"], "label": signal["label"], "text": signal["text"]} for signal in found["signals"]],
                                      "basis": found["basis"]})
                    if keys:
                        exits[target["symbol"]] = keys
                    else:
                        exits.pop(target["symbol"], None)
            await set_json(move_key, moved, 2 * 24 * 3600)
            await set_json(EXIT_KEY.format(username=username), exits, 30 * 24 * 3600)
            if not items:
                continue
            for item in items:
                if item["symbol"] not in news_cache:
                    news_cache[item["symbol"]] = await recent_titles(stocks[item["symbol"]])
                item["articles"] = news_cache[item["symbol"]]
                item["time"] = now.strftime("%Y-%m-%d %H:%M")
            sent += len(items)
            mine = {target["symbol"]: target["sources"] for target in per_user[username]}
            if settings["channels"]["web"]:
                await push_feed(username, [{**item, "sources": mine.get(item["symbol"], [])} for item in items])
            if settings["channels"]["discord"]:
                await notify.send(content=move_message(items, mine), kind="alerts")
    return sent


async def stock_alert_loop(api: Any) -> None:
    """5분마다: 주가 급변동·매도 신호(장중), 새 기사 확인은 30분에 한 번, 하루 정리는 보낼 때가 되면."""
    while True:
        now = datetime.now(KST)
        try:
            users = await alert_users()
            if users:
                if await redis.set("alerts:realtime:last", now.strftime("%Y-%m-%d %H:%M"), nx=True, ex=REALTIME_SECONDS - 60):
                    sent = await realtime_once(now, users)
                    if sent:
                        logger.info("stock alerts sent: %d", sent)
                await daily_once(api, now, users)
                moved = await price_once(api, now, users)
                if moved:
                    logger.info("stock move alerts sent: %d", moved)
        except Exception:
            logger.exception("stock alert tick failed")
        await asyncio.sleep(LOOP_SECONDS)

