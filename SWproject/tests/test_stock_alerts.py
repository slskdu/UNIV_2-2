"""종목 소식 알림(app/stock_alerts.py) 단위 테스트."""
import asyncio
import json
import unittest
from datetime import datetime
from unittest import mock

from app import stock_alerts as sa
from app.briefing import KST
from tests.test_insights import FakeRedis


def _patch_redis(fake):
    async def get_json(key):
        raw = fake.data.get(key)
        return json.loads(raw) if raw is not None else None

    async def set_json(key, value, ttl):
        fake.data[key] = json.dumps(value, ensure_ascii=False)

    return mock.patch.multiple(sa, redis=fake, get_json=get_json, set_json=set_json)


def _article(title, url, ts, tone="중립", strong=False, source="ai"):
    return {"title": title, "url": url, "published_ts": ts, "publisher": "매체", "published_at": "",
            "tone": tone, "tone_strong": strong, "tone_source": source}


class SettingsAndTargetsTest(unittest.TestCase):
    def test_normalize_settings_defaults_and_bools(self):
        settings = sa.normalize_settings(None)
        self.assertFalse(settings["enabled"])  # 처음에는 꺼져 있음(사용자가 켬)
        self.assertEqual(settings["sources"], {"real": True, "watch": True, "virtual": True})
        settings = sa.normalize_settings({"enabled": 1, "sources": {"real": 0, "junk": True}, "channels": "x", "daily_open": False})
        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["sources"], {"real": False, "watch": True, "virtual": True})  # 모르는 키는 버림
        self.assertEqual(settings["channels"], {"discord": True, "web": True})  # 잘못된 값은 기본값
        self.assertFalse(settings["daily_open"])

    def test_market_and_search_targets(self):
        self.assertEqual(sa.market_of("005930"), "KR")
        self.assertEqual(sa.market_of("NVDA"), "US")
        self.assertEqual(sa.market_of("NVDA", "kr"), "KR")
        kr = sa.search_targets({"symbol": "005930", "name": "삼성전자", "market": "KR"})
        self.assertEqual([target["query"] for target in kr], ['"삼성전자"'])
        us = sa.search_targets({"symbol": "MU", "name": "마이크론 테크놀로지", "market": "US"})
        self.assertEqual(us[1]["edition"], "us")
        self.assertEqual(us[1]["tickers"], ["MU"])
        # 두 글자 이하 이름: 국장은 '주가'를 붙이고, 미장은 티커로만
        self.assertEqual([target["query"] for target in sa.search_targets({"symbol": "012030", "name": "DB", "market": "KR"})], ['"DB" 주가'])
        self.assertEqual([target["query"] for target in sa.search_targets({"symbol": "POOL", "name": "풀", "market": "US"})], ["POOL stock"])

    def test_option_chain_pages_are_dropped(self):
        kept = sa.drop_noise([{"title": "MU Dec 2026 622.500 put (MU261204P00622500) stock price, news"},
                              {"title": "Why Micron Technology (MU) Stock Is Down Today"}])
        self.assertEqual([item["title"] for item in kept], ["Why Micron Technology (MU) Stock Is Down Today"])

    def test_collect_targets_merges_sources_and_skips_fixed(self):
        fake = FakeRedis()
        fake.data["vp:ledger:v1:alice:p1"] = json.dumps({"held": {
            "005930": {"name": "삼성전자"}, "SPY": {"name": "SPDR S&P 500", "fixed": True}}})
        portfolios = [{"id": "p1", "market": "KR", "managed": {"run_id": "r"}}, {"id": "p2", "market": "US"}]

        async def run(settings):
            with _patch_redis(fake), \
                    mock.patch.object(sa, "list_portfolios", new=mock.AsyncMock(return_value=portfolios)), \
                    mock.patch.object(sa, "get_watchlist", new=mock.AsyncMock(return_value=[{"symbol": "005930", "name": "삼성전자"}, {"symbol": "AAPL", "name": "애플"}])), \
                    mock.patch.object(sa, "real_holdings", new=mock.AsyncMock(return_value=([], "토스 키가 연결되지 않아"))):
                return await sa.collect_targets("alice", settings)

        targets, notes = asyncio.run(run(sa.normalize_settings({})))
        by_symbol = {target["symbol"]: target for target in targets}
        self.assertEqual(set(by_symbol), {"005930", "AAPL"})  # 계속 보유하는 SPY는 빠짐
        self.assertEqual(by_symbol["005930"]["sources"], ["watch", "virtual"])
        self.assertEqual(by_symbol["AAPL"]["market"], "US")
        self.assertTrue(notes)
        targets, _ = asyncio.run(run(sa.normalize_settings({"sources": {"real": False, "watch": False, "virtual": True}})))
        self.assertEqual([target["symbol"] for target in targets], ["005930"])


class RealtimeTest(unittest.TestCase):
    def test_new_articles_first_run_silent_then_only_new_fresh_and_distinct(self):
        fake = FakeRedis()
        now = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
        ts = now.timestamp()
        first = [_article("삼성전자, 4분기 실적 발표 앞둬", "u1", ts - 3600)]

        async def run():
            with _patch_redis(fake):
                quiet = await sa.new_articles("005930", first, now)
                fresh = await sa.new_articles("005930", first + [
                    _article("삼성전자 대형 수주 계약 체결", "u2", ts - 600),
                    _article("삼성전자 대형 수주 계약 체결했다", "u3", ts - 500),  # 같은 이야기(다른 매체)
                    _article("삼성전자 오래된 소식", "u4", ts - 24 * 3600),  # 너무 오래됨
                ], now)
                again = await sa.new_articles("005930", [_article("삼성전자 대형 수주 계약 체결", "u2", ts - 600)], now)
            return quiet, fresh, again

        quiet, fresh, again = asyncio.run(run())
        self.assertEqual(quiet, [])
        self.assertEqual([article["url"] for article in fresh], ["u2"])
        self.assertEqual(again, [])

    def test_realtime_sends_only_strong_news_to_chosen_channels(self):
        fake = FakeRedis()
        now = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
        targets = [{"symbol": "005930", "name": "삼성전자", "market": "KR", "sources": ["watch"]}]
        labeled = [_article("삼성전자 어닝 서프라이즈", "u1", now.timestamp(), "호재", True),
                   _article("삼성전자 신제품 공개", "u2", now.timestamp(), "호재", False)]
        settings = sa.normalize_settings({"enabled": True, "channels": {"discord": True, "web": True}})
        send = mock.AsyncMock(return_value=True)

        async def run():
            with _patch_redis(fake), \
                    mock.patch.object(sa, "collect_targets", new=mock.AsyncMock(return_value=(targets, []))), \
                    mock.patch.object(sa, "collect_news", new=mock.AsyncMock(return_value=[])), \
                    mock.patch.object(sa, "new_articles", new=mock.AsyncMock(return_value=labeled)), \
                    mock.patch.object(sa, "label_articles", new=mock.AsyncMock(return_value=labeled)), \
                    mock.patch.object(sa.notify, "send", new=send):
                sent = await sa.realtime_once(now, [("alice", settings), ("bob", sa.normalize_settings({"enabled": True, "realtime": False}))])
                return sent, await sa.get_feed("alice"), await sa.get_feed("bob")

        sent, feed, other = asyncio.run(run())
        self.assertEqual(sent, 1)
        self.assertEqual([item["title"] for item in feed], ["삼성전자 어닝 서프라이즈"])
        self.assertEqual(feed[0]["label"], "강한 호재")
        self.assertEqual(other, [])  # 실시간을 끈 사용자
        send.assert_awaited_once()
        self.assertIn("어닝 서프라이즈", send.await_args.kwargs["content"])
        self.assertEqual(send.await_args.kwargs["kind"], "alerts")

    def test_feed_is_capped_and_newest_first(self):
        fake = FakeRedis()

        async def run():
            with _patch_redis(fake):
                await sa.push_feed("alice", [{"n": index} for index in range(sa.FEED_MAX)])
                await sa.push_feed("alice", [{"n": "new1"}, {"n": "new2"}])
                return await sa.get_feed("alice", limit=500)

        feed = asyncio.run(run())
        self.assertEqual(len(feed), sa.FEED_MAX)
        self.assertEqual([item["n"] for item in feed[:2]], ["new2", "new1"])


class DailyDigestTest(unittest.TestCase):
    def test_digest_due_windows(self):
        at = lambda *args: datetime(*args, tzinfo=KST)  # noqa: E731
        self.assertEqual(sa.digest_due("KR", "open", at(2026, 12, 7, 8, 30)), "2026-12-07")  # 월요일
        self.assertIsNone(sa.digest_due("KR", "open", at(2026, 12, 7, 9, 10)))
        self.assertIsNone(sa.digest_due("KR", "open", at(2026, 12, 5, 8, 30)))  # 토요일
        self.assertEqual(sa.digest_due("KR", "close", at(2026, 12, 7, 16, 15)), "2026-12-07")
        self.assertIsNone(sa.digest_due("KR", "close", at(2026, 12, 7, 15, 50)))
        self.assertEqual(sa.digest_due("US", "open", at(2026, 12, 7, 22, 40)), "2026-12-07")  # 뉴욕 08:40
        self.assertEqual(sa.digest_due("US", "close", at(2026, 12, 8, 7, 10)), "2026-12-07")
        self.assertIsNone(sa.digest_due("US", "close", at(2026, 12, 8, 12, 0)))

    def test_rule_digest_and_embeds(self):
        stock = {"symbol": "A", "name": "에이"}
        empty = sa.rule_digest(stock, [])
        self.assertEqual(empty["tone"], "중립")
        text = sa.rule_digest(stock, [_article("에이 수주", "u", 0, "호재"), _article("에이 소송", "v", 0, "악재"), _article("에이 증설", "w", 0, "호재")])
        self.assertEqual(text["tone"], "긍정")
        self.assertIn("기사 3건(호재 2·악재 1)", text["news"])
        items = [{"symbol": f"S{i}", "name": f"종목{i}", "price": "1일 +1.00%", "count": 1, "positive": 1, "negative": 0,
                  "news": "소식", "outlook": "볼 점", "tone": "긍정"} for i in range(7)]
        embeds = sa.digest_embeds("KR", "open", "2026-12-07", items, {"S0": ["watch", "virtual"]})
        self.assertEqual(len(embeds), 2)  # 5종목씩
        self.assertIn("국장 장 시작 전", embeds[0]["title"])
        self.assertIn("(관심·자동 운용)", embeds[0]["description"])
        self.assertIn("매수·매도 권유가 아닙니다", embeds[0]["footer"]["text"])

    def test_price_line(self):
        rows = [{"close": 100.0}] * 15 + [{"close": 110.0}] * 5 + [{"close": 121.0}]
        self.assertEqual(sa.price_line(rows), "1일 +10.00% · 5일 +10.00% · 20일 +21.00%")
        self.assertEqual(sa.price_line([]), "")

    def test_daily_once_sends_once_per_market_day(self):
        fake = FakeRedis()
        now = datetime(2026, 12, 7, 8, 30, tzinfo=KST)
        targets = [{"symbol": "005930", "name": "삼성전자", "market": "KR", "sources": ["virtual"]},
                   {"symbol": "AAPL", "name": "애플", "market": "US", "sources": ["watch"]}]
        digest = [{"symbol": "005930", "name": "삼성전자", "market": "KR", "price": "", "count": 2, "positive": 1, "negative": 0,
                   "news": "소식", "outlook": "볼 점", "tone": "긍정", "by": "AI", "articles": []}]
        build = mock.AsyncMock(return_value=digest)
        send = mock.AsyncMock(return_value=True)
        settings = sa.normalize_settings({"enabled": True, "channels": {"discord": False, "web": True}})

        async def run():
            with _patch_redis(fake), \
                    mock.patch.object(sa, "collect_targets", new=mock.AsyncMock(return_value=(targets, []))), \
                    mock.patch.object(sa, "build_digest", new=build), mock.patch.object(sa.notify, "send", new=send):
                first = await sa.daily_once(None, now, [("alice", settings)])
                second = await sa.daily_once(None, now, [("alice", settings)])
                return first, second, await sa.get_feed("alice")

        first, second, feed = asyncio.run(run())
        self.assertEqual((first, second), (1, 0))  # 같은 날 두 번 보내지 않음
        self.assertEqual([stock["symbol"] for stock in build.await_args.args[3]], ["005930"])  # 국장 종목만
        self.assertEqual(feed[0]["kind"], "daily_open")
        self.assertEqual(feed[0]["items"][0]["sources"], ["virtual"])
        send.assert_not_awaited()  # Discord를 끈 사용자


if __name__ == "__main__":
    unittest.main()
