"""Discord 알림: 장 마감 요약(시장 + 투자 결과), 자동 운용 매매, 서버 오류.

웹훅 주소는 서버 .env의 DISCORD_WEBHOOK_URL(비밀값). 비어 있으면 아무것도 보내지 않습니다.
- 장 마감 요약: 장이 끝나고 그날 최종 추천·예약 주문까지 만든 뒤(마감 25분 뒤부터) 시장마다 하루 한 번.
  매매가 없는 날도 보냅니다(시장 요약과 포트폴리오 성적은 매일 볼 가치가 있어서).
- 매매 알림: 장중 5분 확인에서 사고판 것이 있으면 그때 한 번에 묶어서.
- 오류 알림: app.* 로거의 ERROR를 같은 내용은 1시간에 한 번만, 전체는 1시간에 10건까지.
Discord 한도: 메시지 2,000자, 임베드 설명 4,096자, 임베드 10개, 합계 6,000자 → 넘으면 나눠 보내거나 잘라 냅니다.
글자 수가 한도 안이어도 본문이 크면 413이라(12-25: 약 11KB 실패, 10.5KB까지는 성공) 메시지당 BYTES_MAX로도 나눕니다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import time as time_module
from typing import Any

import httpx

from .config import get_settings

logger = logging.getLogger(__name__)

CONTENT_MAX, DESCRIPTION_MAX, EMBEDS_MAX, TOTAL_MAX = 2000, 4096, 10, 5800
COLORS = {"up": 0xD33D4D, "down": 0x2672C8, "info": 0x667085, "error": 0xB42318}  # 한국식: 오르면 빨강, 내리면 파랑


def enabled(kind: str = "") -> bool:
    settings = get_settings()
    if not settings.discord_webhook_url:
        return False
    return {"close": settings.notify_market_close, "trades": settings.notify_trades, "errors": settings.notify_errors,
            "alerts": settings.notify_stock_alerts, "verify": settings.notify_verify}.get(kind, True)


def mention_id() -> str | None:
    """멘션할 Discord 사용자 ID(숫자만). 없거나 잘못된 값이면 None(멘션 없이 보냄)."""
    value = (get_settings().discord_mention_user_id or "").strip()
    return value if value.isdigit() and 15 <= len(value) <= 21 else None


def _clip(text: str, size: int) -> str:
    text = str(text or "")
    return text if len(text) <= size else text[: size - 1] + "…"


MESSAGES_MAX = 10  # 임베드가 한 메시지 한도를 넘으면 나눠 보내는 최대 개수
BYTES_MAX = 8000  # 한 메시지의 임베드 본문 크기(UTF-8 JSON)


def embed_size(embed: dict[str, Any]) -> int:
    """Discord가 6,000자 한도에 세는 글자 수: 제목·설명·꼬리말·작성자·필드(12-24: 꼬리말을 빼고 세다 미장 정리가 400으로 실패)."""
    size = len(embed.get("title") or "") + len(embed.get("description") or "")
    size += len((embed.get("footer") or {}).get("text") or "") + len((embed.get("author") or {}).get("name") or "")
    size += sum(len(field.get("name") or "") + len(field.get("value") or "") for field in embed.get("fields") or [])
    return size


def embed_bytes(embed: dict[str, Any]) -> int:
    """보낼 때의 본문 크기(한글은 글자당 3바이트)."""
    return len(json.dumps(embed, ensure_ascii=False).encode("utf-8"))


def _fit_one(embed: dict[str, Any]) -> dict[str, Any]:
    embed = {**embed, "title": _clip(embed.get("title", ""), 250), "description": _clip(embed.get("description", ""), DESCRIPTION_MAX)}
    over = embed_size(embed) - TOTAL_MAX
    if over > 0:
        embed["description"] = _clip(embed["description"], max(100, len(embed["description"]) - over))
    while embed_bytes(embed) > BYTES_MAX and len(embed["description"]) > 100:
        embed["description"] = _clip(embed["description"], max(100, int(len(embed["description"]) * 0.9)))
    return embed


def chunk_embeds(embeds: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """한 메시지에 임베드 10개·6,000자(여유 두고 TOTAL_MAX)·BYTES_MAX까지 넣고, 넘치면 다음 메시지로 나눕니다(최대 MESSAGES_MAX개)."""
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    total = weight = 0
    for embed in embeds:
        embed = _fit_one(embed)
        size, heavy = embed_size(embed), embed_bytes(embed)
        if current and (len(current) >= EMBEDS_MAX or total + size > TOTAL_MAX or weight + heavy > BYTES_MAX):
            chunks.append(current)
            current, total, weight = [], 0, 0
        current.append(embed)
        total += size
        weight += heavy
    if current:
        chunks.append(current)
    if len(chunks) > MESSAGES_MAX:
        logger.warning("discord embeds cut: %d messages -> %d", len(chunks), MESSAGES_MAX)
    return chunks[:MESSAGES_MAX]


def fit_embeds(embeds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """한 메시지에 들어가는 만큼(첫 묶음)."""
    chunks = chunk_embeds(embeds)
    return chunks[0] if chunks else []


async def send(content: str = "", embeds: list[dict[str, Any]] | None = None, kind: str = "", mention: bool = False) -> bool:
    """웹훅으로 보냅니다. 실패해도 예외를 내지 않습니다(알림이 매매를 막지 않게).
    mention=True면 DISCORD_MENTION_USER_ID 한 사람만 멘션(그 밖의 @everyone·역할 멘션은 막아 둠)."""
    if not enabled(kind):
        return False
    payload: dict[str, Any] = {"username": "시장분석 봇", "allowed_mentions": {"parse": []}}
    user = mention_id() if mention else None
    if user:
        content = f"<@{user}> {content}"
        payload["allowed_mentions"] = {"parse": [], "users": [user]}
    if content:
        payload["content"] = _clip(content, CONTENT_MAX)
    payloads = [payload]
    if embeds:
        chunks = chunk_embeds(embeds)
        payloads = [{**payload, "embeds": chunk} if index == 0 else
                     {"username": payload["username"], "allowed_mentions": {"parse": []}, "embeds": chunk}
                     for index, chunk in enumerate(chunks)] or [payload]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            while payloads:
                body = payloads.pop(0)
                response = await client.post(get_settings().discord_webhook_url, json=body)
                if response.status_code == 429:
                    await asyncio.sleep(min(5.0, float(response.json().get("retry_after", 1))))
                    response = await client.post(get_settings().discord_webhook_url, json=body)
                parts = body.get("embeds") or []
                if response.status_code == 413 and len(parts) > 1:  # 너무 크면 반으로 나눠 다시(머리말·멘션은 앞쪽에만)
                    half = len(parts) // 2
                    rest = {"username": body["username"], "allowed_mentions": {"parse": []}, "embeds": parts[half:]}
                    payloads[:0] = [{**body, "embeds": parts[:half]}, rest]
                    continue
                response.raise_for_status()
        return True
    except httpx.HTTPStatusError as error:  # 웹훅 주소가 로그에 남지 않게 상태 코드와 Discord 응답 앞부분만
        logger.warning("discord notify failed: %s %s %s", error.response.status_code, kind or "-", _clip(error.response.text, 200).replace("\n", " "))
        return False
    except Exception as error:
        logger.warning("discord notify failed: %s %s", type(error).__name__, kind or "-")
        return False


# --- 장 마감 요약 ----------------------------------------------------------------------------

def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:+.2f}%"


def _money(value: float, currency: str) -> str:
    return f"${value:,.0f}" if currency == "USD" else f"{value / 10_000:,.1f}만원"


def market_embed(market: str, day: str, index_name: str, index_rows: list[dict[str, Any]], weak: bool | None,
                 flow: dict[str, Any] | None, narrative: str | None) -> dict[str, Any]:
    """오늘 시장: 지수 등락·약세장 여부·강한/약한 분야·흐름이 바뀐 분야·AI 해석(있으면)."""
    lines = []
    today = [row for row in index_rows if row["date"] <= day]
    change = None
    if len(today) >= 2:
        change = today[-1]["close"] / today[-2]["close"] - 1
        lines.append(f"**{index_name}** {today[-1]['close']:,.2f} ({_pct(change)})")
    if weak is not None:
        lines.append("시장 상태: " + ("약세장(지수가 60일 평균선 아래) — 자동 운용은 절반만 투자" if weak else "60일 평균선 위"))
    sectors = [sector for sector in (flow or {}).get("sectors", []) if (sector.get("rates") or {}).get("1d") is not None]
    if sectors:
        ranked = sorted(sectors, key=lambda sector: -sector["rates"]["1d"])
        lines.append("강한 분야: " + ", ".join(f"{sector['name']} {sector['rates']['1d']:+.1f}%" for sector in ranked[:3]))
        lines.append("약한 분야: " + ", ".join(f"{sector['name']} {sector['rates']['1d']:+.1f}%" for sector in ranked[-3:][::-1]))
        rising = [sector["name"] for sector in sectors if sector.get("flow") in {"반등 전환", "상승 지속"}][:5]
        falling = [sector["name"] for sector in sectors if sector.get("flow") in {"하락 전환", "하락 지속"}][:5]
        if rising:
            lines.append("오르는 흐름: " + ", ".join(rising))
        if falling:
            lines.append("내리는 흐름: " + ", ".join(falling))
    if narrative:
        lines.append(f"\n> {_clip(narrative, 500)}")
    color = COLORS["info"] if change is None else COLORS["up"] if change >= 0 else COLORS["down"]
    return {"title": f"{'국장' if market == 'KR' else '미장'} 장 마감 · {day}", "description": "\n".join(lines) or "시장 자료가 없습니다.", "color": color}


def portfolio_embed(portfolio: dict[str, Any], ledger: dict[str, Any], day: str, index_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """포트폴리오 하나: 평가액·오늘·누적 수익률·지수 대비, 오늘 매매, 다음 장 예약."""
    currency = portfolio.get("currency") or ("USD" if portfolio["market"] == "US" else "KRW")
    capital = float(portfolio["capital"])
    value = ledger["cash"] + sum(item["shares"] * item.get("last_price", item["buy_price"]) * (1 - 0.0015) for item in ledger["held"].values())
    series = ledger.get("series") or []
    earlier = [point for point in series if point["date"] < day]
    today_return = value / earlier[-1]["value"] - 1 if earlier and earlier[-1]["value"] else None
    rows = [row for row in index_rows if portfolio["created_date"] < row["date"] <= day]
    index_return = rows[-1]["close"] / (rows[0].get("open") or rows[0]["close"]) - 1 if rows else None
    total = value / capital - 1
    lines = [f"평가액 **{_money(value, currency)}** · 오늘 {_pct(today_return)} · 누적 **{_pct(total)}**"
             + (f" (지수 {_pct(index_return)}, {(total - index_return) * 100:+.2f}%p)" if index_return is not None else ""),
             f"보유 {len(ledger['held'])}종목 · 현금 {_money(ledger['cash'], currency)}"
             + (f"(약세장이라 남겨 둔 돈 {_money(ledger.get('reserve') or 0, currency)})" if ledger.get("reserve") else "")]
    trades = [trade for trade in ledger.get("trades") or [] if trade["date"] == day]
    if trades:
        lines.append(f"\n**오늘 매매 {len(trades)}건**")
        for trade in trades[-8:]:
            mark = "🔴 매수" if trade["action"] == "buy" else "🔵 매도"
            result = f" ({_pct(trade['return'])})" if trade.get("return") is not None else ""
            lines.append(f"{(trade.get('time') or '')[11:]} {mark} {trade['name']}{result} — {_clip(trade.get('reason', ''), 70)}")
    else:
        lines.append("오늘 매매 없음")
    plan = ledger.get("plan") or {}
    if plan and not plan.get("executed") and plan.get("orders"):
        lines.append(f"\n**다음 장 예약({plan.get('for_day')} 시가)**")
        for order in plan["orders"][:6]:
            lines.append(f"{'매수' if order['action'] == 'buy' else '매도'} {order['name']} — {_clip(order.get('reason', ''), 60)}")
    color = COLORS["up"] if (today_return or 0) >= 0 else COLORS["down"]
    return {"title": f"{portfolio.get('name') or portfolio['source']}", "description": "\n".join(lines), "color": color}


def trades_message(market: str, entries: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> str:
    """장중 매매 알림 한 통(포트폴리오별로 묶어서)."""
    lines = [f"**{'국장' if market == 'KR' else '미장'} 자동 운용 매매**"]
    for portfolio, trades in entries:
        lines.append(f"__{portfolio.get('name') or portfolio['source']}__")
        for trade in trades:
            mark = "🔴 매수" if trade["action"] == "buy" else "🔵 매도"
            result = f" ({_pct(trade['return'])})" if trade.get("return") is not None else ""
            lines.append(f"{(trade.get('time') or trade['date'])[11:]} {mark} {trade['name']} {trade['shares']}주{result} — {_clip(trade.get('reason', ''), 80)}")
    return "\n".join(lines)


# --- 오류 알림(로그 핸들러) ---------------------------------------------------------------------

class DiscordErrorHandler(logging.Handler):
    """app.* ERROR 로그를 Discord로(같은 내용 1시간 1번, 전체 1시간 10건). 보내기는 별도 스레드에서(로그 쓰는 쪽을 막지 않게)."""

    PER_MESSAGE_SECONDS = 3600
    HOURLY_LIMIT = 10

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self._seen: dict[str, float] = {}
        self._sent: list[float] = []
        self._queue: queue.Queue[str] = queue.Queue(maxsize=50)
        threading.Thread(target=self._worker, daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        if not record.name.startswith("app.") or record.name == __name__ or not enabled("errors"):
            return
        if record.exc_info and type(record.exc_info[1]).__name__ == "TossMaintenanceError":
            return  # 토스 점검은 오류가 아님(점검 시작은 toss_api가 경고로 한 번 남김)
        now = time_module.time()
        key = f"{record.name}:{record.getMessage()[:120]}"
        if now - self._seen.get(key, 0) < self.PER_MESSAGE_SECONDS:
            return
        self._sent = [stamp for stamp in self._sent if now - stamp < 3600]
        if len(self._sent) >= self.HOURLY_LIMIT:
            return
        self._seen[key] = now
        self._sent.append(now)
        detail = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            detail += f"\n{type(record.exc_info[1]).__name__}: {_clip(str(record.exc_info[1]), 300)}"
        try:
            self._queue.put_nowait(f"⚠️ **서버 오류** `{record.name}`\n```{_clip(detail, 1500)}```")
        except queue.Full:
            pass

    def _worker(self) -> None:
        while True:
            message = self._queue.get()
            try:
                httpx.post(get_settings().discord_webhook_url, json={"username": "시장분석 봇", "content": message,
                                                                    "allowed_mentions": {"parse": []}}, timeout=10)
            except Exception:
                pass  # 오류 알림 실패를 다시 로그로 남기면 되풀이될 수 있어 조용히 넘어감


def install_error_handler() -> None:
    if enabled("errors"):
        logging.getLogger().addHandler(DiscordErrorHandler())
