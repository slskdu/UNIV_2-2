"""실제 자동 운용 장부(장중 5분 판단) 대 같은 추천 기록을 일봉으로 다시 계산한 결과(백테스트 방식) 비교(12-24).

서버 market-app 컨테이너 안에서 실행. 읽기 전용: 포트폴리오·장부·추천 기록은 읽기만 하고 쓰지 않음.
일봉은 새 토스 연결을 만들지 않고(토큰 충돌) 앱의 /api/v1/price-history로 받음(앱 캐시만 생김).
실행(컨테이너): python live_vs_replay.py > out.json
"""
import asyncio
import json
from datetime import datetime, timedelta

import httpx

from app.briefing import MARKET_GAUGES
from app.picker import PICKERS, history_key
from app.redis_client import get_json, redis
from app.virtual import MANAGED_LOOKBACK_DAYS, ledger_key, list_portfolios, managed_strategy, replay_managed

BASE = "http://127.0.0.1:9000/api/v1/price-history"


def trade_key(trade):
    return (trade.get("date") or (trade.get("time") or "")[:10], trade.get("action"), trade.get("symbol"))


async def main():
    out = []
    cache = {}
    async with httpx.AsyncClient(timeout=60) as client:
        async def candles(symbol, start, end):
            key = (symbol, start, end)
            if key not in cache:
                for attempt in range(3):
                    response = await client.get(BASE, params={"symbol": symbol, "start": start, "end": end})
                    if response.status_code == 200:
                        cache[key] = [{"date": c["date"], "open": c.get("open"), "close": c["close"]} for c in response.json()["candles"] if c.get("close")]
                        break
                    await asyncio.sleep(3 * (attempt + 1))
                else:
                    cache[key] = []
                await asyncio.sleep(0.4)
            return cache[key]

        histories = {}
        async for key in redis.scan_iter("vp:v1:*", count=200):
            username = key.split(":", 2)[2]
            for portfolio in await list_portfolios(username):
                managed = portfolio.get("managed")
                if not managed:
                    continue
                market = portfolio["market"]
                ledger = await get_json(ledger_key(username, portfolio["id"])) or {}
                series = ledger.get("series") or []
                if not series:
                    continue
                kind = managed.get("picker")
                hkey = history_key(kind, PICKERS[kind]["market"]) if kind in PICKERS else f"rec:history:v1:{market.lower()}"
                if hkey not in histories:
                    histories[hkey] = await get_json(hkey) or []
                last_day = series[-1]["date"]
                start = (datetime.fromisoformat(portfolio["created_date"]) - timedelta(days=MANAGED_LOOKBACK_DAYS)).date().isoformat()
                index_symbol = MARKET_GAUGES[market][0][0]

                async def fetch(symbols, start=start, last_day=last_day):
                    return {symbol: await candles(symbol, start, last_day) for symbol in symbols}

                prices = await fetch([pick["symbol"] for pick in portfolio["picks"]] + [index_symbol])
                row = {"id": portfolio["id"], "name": portfolio.get("name"), "market": market, "strategy": managed_strategy(portfolio),
                       "role": next((v.get("role") for v in managed.values() if isinstance(v, dict) and v.get("role")), None),
                       "created": portfolio["created_date"], "last_day": last_day, "capital": portfolio["capital"]}
                try:
                    run = await replay_managed(fetch, portfolio, prices, index_symbol, histories[hkey], last_day)
                except Exception as error:  # noqa: BLE001
                    row["error"] = repr(error)[:200]
                    out.append(row)
                    continue
                if run is None:
                    row["error"] = "replay failed"
                    out.append(row)
                    continue
                live_value = series[-1]["value"]
                replay_series = {p["date"]: p["value"] for p in run.get("series") or []}
                replay_value = replay_series.get(last_day) or (run["series"][-1]["value"] if run.get("series") else None)
                live_trades = [t for t in ledger.get("trades") or [] if t.get("action") in ("buy", "sell")]
                replay_trades = [t for t in run.get("trades") or [] if t.get("action") in ("buy", "sell")]
                lk, rk = {trade_key(t) for t in live_trades}, {trade_key(t) for t in replay_trades}
                loose = lambda keys: {(a, s) for _, a, s in keys}  # 날짜 무시
                row.update({
                    "live_return": live_value / portfolio["capital"] - 1, "replay_return": (replay_value / portfolio["capital"] - 1) if replay_value else None,
                    "live_trades": len(live_trades), "replay_trades": len(replay_trades),
                    "same_day_match": len(lk & rk), "any_day_match": len(loose(lk) & loose(rk)),
                    "only_live": sorted(lk - rk)[:12], "only_replay": sorted(rk - lk)[:12],
                    "live_reasons": sorted({(t.get("reason") or "")[:40] for t in live_trades if trade_key(t) in (lk - rk)})[:10],
                })
                out.append(row)
    print(json.dumps(out, ensure_ascii=False, default=str))


asyncio.run(main())
