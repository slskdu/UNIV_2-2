"""자동 운용 검증 알림(app/verify_report.py)·Discord 멘션(app/notify.py) 단위 테스트."""
import asyncio
import unittest
from datetime import datetime
from unittest import mock

from app import notify
from app import verify_report as vr
from app.briefing import KST
from tests.test_insights import FakeRedis

DAYS = ["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
        "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]


def _series(values, index):
    return [{"date": day, "value": value, "index_value": idx} for day, value, idx in zip(DAYS, values, index)]


def _item(item_id, role, pair, since, base, values, index, **extra):
    return {"id": item_id, "name": item_id, "market": "KR", "status": "active", "value": values[-1], "cash_left": extra.pop("cash", 0),
            "as_of": extra.pop("as_of", DAYS[len(values) - 1]), "trades": extra.pop("trades", []),
            "managed": {"ab": {"role": role, "pair": pair, "date": since, "value": base}}, "series": _series(values, index), **extra}


INDEX = [100, 101, 102, 103, 104, 105, 106, 107, 108, 109, 110, 111]


def _items():
    decision = _item("d", "decision", "s", "2026-11-29 23:17", 1000, [1000] * 12, INDEX, cash=990)
    simple = _item("s", "simple", "d", "2026-11-29 23:17", 1000, [1000, 1010, 1020, 1000, 990, 1000, 1030, 1040, 1050, 1060, 1070, 1080], INDEX,
                   cash=100, trades=[{"action": "buy", "date": "2026-11-30"}])
    shadow = _item("w", "weak_shadow", "d", "2026-11-29 23:30", 1000, [1000] * 12, INDEX, cash=990)
    return [decision, simple, shadow]


class StatsTest(unittest.TestCase):
    def test_members_combined_and_excess(self):
        groups = vr.members(_items())
        self.assertEqual(set(groups), {("KR", "ab", "decision"), ("KR", "ab", "simple"), ("KR", "weak", "decision"), ("KR", "weak", "shadow")})
        decision = vr.combined(groups[("KR", "ab", "decision")])
        self.assertEqual(decision["dates"][0], "2026-11-30")  # 나눈 때(11/29 밤) 전에 끝난 11/27은 기준
        self.assertEqual(decision["index_base"], 100)
        result = vr.stats(decision)
        self.assertEqual(result["days"], 11)
        self.assertAlmostEqual(result["index"], 0.11)
        self.assertAlmostEqual(result["excess"], -0.11)
        simple = vr.stats(vr.combined(groups[("KR", "ab", "simple")]))
        self.assertAlmostEqual(simple["return"], 0.08)
        recent = vr.stats(vr.combined(groups[("KR", "ab", "simple")]), window=5)
        self.assertAlmostEqual(recent["return"], 1080 / 1030 - 1)

    def test_new_shadow_uses_decision_index(self):
        items = _items()
        rotation = _item("r", "rotation", "d", "2026-12-03 07:58", 1000, [1000] * 12, INDEX)
        rotation["series"] = [point for point in rotation["series"] if point["date"] >= "2026-12-03"]  # 나눈 날 새로 만들어 그 전 기록 없음
        rotation["series"] = [{**point, "index_value": None} for point in rotation["series"]]
        groups = vr.members(items + [rotation])
        lines, _ = vr.block_lines(groups, "KR", None)
        self.assertTrue(any(line.strip().startswith("석 달 교체") for line in lines))

    def test_chance_label(self):
        self.assertEqual(vr.chance_label(5, 3.0), "표본 부족")
        self.assertEqual(vr.chance_label(20, 2.5), "지수보다 나음(우연 범위 밖)")
        self.assertEqual(vr.chance_label(20, -2.1), "지수보다 못함(우연 범위 밖)")
        self.assertEqual(vr.chance_label(20, 0.4), "아직 우연 범위 안")
        steady = {"base": 100, "index_base": 100, "values": [101, 102, 103], "index": [100, 100, 100]}
        noisy = {"base": 100, "index_base": 100, "values": [101, 100.5, 101.6], "index": [100, 100, 100]}
        self.assertGreater(vr.stats(steady)["t"], vr.stats(noisy)["t"])

    def test_block_lines_show_change_from_last_week(self):
        lines, values = vr.block_lines(vr.members(_items()), "KR", {"ab:decision": -0.05})
        text = "\n".join(lines)
        self.assertIn("① 판단 모듈 vs 단순 방식", text)
        self.assertIn("지난주보다 -6.00%p", text)
        self.assertAlmostEqual(values["ab:decision"], -0.11)


class AnomalyTest(unittest.TestCase):
    def test_finds_cash_idle_shadow_same_archive_and_stale(self):
        items = _items()
        items[0]["as_of"] = "2026-12-11"
        found = dict(vr.anomalies(items, "KR", "2026-12-14", archived=False))
        self.assertIn("archive:KR:2026-12-14", found)
        self.assertIn("stale:d", found)  # 장부가 12/11에 멈춤
        self.assertIn("cash:d", found)  # 11거래일 현금 99%인데 지수 +10% 이상
        self.assertIn("same:KR:weak", found)  # 그림자가 원본과 똑같음
        self.assertNotIn("idle:s", found)  # 단순 방식은 현금이 적음
        self.assertNotIn("idle:w", found)  # 그림자도 판단 모듈이라 약세장 현금은 정상

    def test_drawdown_near_stop_and_quiet_when_fine(self):
        items = _items()
        items[1]["value"] = 900  # 최고 1080에서 −16.7%
        items[2]["series"][-1]["value"] = 1001  # 그림자가 원본과 다름
        found = dict(vr.anomalies(items, "KR", "2026-12-14", archived=True))
        self.assertIn("stop:s", found)
        self.assertNotIn("same:KR:weak", found)
        self.assertNotIn("archive:KR:2026-12-14", found)

    def test_flags_repeat_only_after_cooldown(self):
        fake = FakeRedis()

        async def run():
            with mock.patch.object(vr, "redis", fake):
                return await vr.new_flags([("a", "A"), ("b", "B")]), await vr.new_flags([("a", "A"), ("c", "C")])

        first, second = asyncio.run(run())
        self.assertEqual(first, ["A", "B"])
        self.assertEqual(second, ["C"])

    def test_shadow_same_once_then_diverged_once(self):
        """그림자 '똑같음'은 만료 없이 한 번만, 두 기준이 처음 갈리면 '갈림'을 한 번(12-24)."""
        items = _items()
        found = dict(vr.anomalies(items, "KR", "2026-12-14", archived=True))
        self.assertIn("same:KR:weak", found)
        self.assertNotIn("diverged:KR:weak", found)
        items[2]["series"][-1]["value"] = 1001  # 12-14에 그림자만 다름
        split = dict(vr.anomalies(items, "KR", "2026-12-14", archived=True))
        self.assertIn("diverged:KR:weak", split)
        self.assertIn("2026-12-14에 처음 갈림", split["diverged:KR:weak"])
        found = {key: text for key, text in found.items() if key.startswith(vr.ONCE_PREFIXES)}
        split = {key: text for key, text in split.items() if key.startswith(vr.ONCE_PREFIXES)}
        fake = FakeRedis()
        calls = []
        original = fake.set

        async def spy(key, value, ex=None, nx=False):
            calls.append((key, ex))
            return await original(key, value, ex=ex, nx=nx)

        fake.set = spy

        async def run():
            with mock.patch.object(vr, "redis", fake):
                return (await vr.new_flags(list(found.items())), await vr.new_flags(list(found.items())),
                        await vr.new_flags(list(split.items())), await vr.new_flags(list(split.items())))

        first, again, diverged, diverged_again = asyncio.run(run())
        self.assertEqual(len(first), 1)
        self.assertEqual(again, [])
        self.assertEqual(len(diverged), 1)
        self.assertEqual(diverged_again, [])
        self.assertTrue(all(ex is None for key, ex in calls if ":same:" in key or ":diverged:" in key))


class ScheduleTest(unittest.TestCase):
    def test_daily_and_weekly_windows(self):
        self.assertIsNone(vr.daily_due("KR", datetime(2026, 12, 14, 16, 0, tzinfo=KST)))  # 마감 뒤 90분 전
        self.assertEqual(vr.daily_due("KR", datetime(2026, 12, 14, 17, 20, tzinfo=KST)), "2026-12-14")
        self.assertEqual(vr.daily_due("US", datetime(2026, 12, 15, 8, 30, tzinfo=KST)), "2026-12-14")
        self.assertEqual(vr.weekly_due(datetime(2026, 12, 19, 9, 5, tzinfo=KST)), "2026-12-19")  # 토요일
        self.assertIsNone(vr.weekly_due(datetime(2026, 12, 18, 9, 5, tzinfo=KST)))

    def test_judge_once_per_twenty_days(self):
        fake = FakeRedis()
        values = [1000 + day for day in range(25)]
        index = [100 + day * 0.1 for day in range(25)]
        days = [f"2026-11-{27 + day:02d}" if day < 4 else f"2026-12-{day - 3:02d}" for day in range(25)]
        series = [{"date": day, "value": value, "index_value": idx} for day, value, idx in zip(days, values, index)]
        decision = {"id": "d", "market": "KR", "series": series, "managed": {"ab": {"role": "decision", "pair": "s", "date": "2026-11-27 23:00", "value": 1000}}}
        simple = {"id": "s", "market": "KR", "series": series, "managed": {"ab": {"role": "simple", "pair": "d", "date": "2026-11-27 23:00", "value": 1000}}}

        async def run():
            with mock.patch.object(vr, "redis", fake):
                groups = vr.members([decision, simple])
                return await vr.judge_messages(groups, "KR"), await vr.judge_messages(groups, "KR")

        first, second = asyncio.run(run())
        self.assertEqual(len(first), 1)
        self.assertIn("최근 20거래일", first[0])
        self.assertEqual(second, [])


class MemoryReadinessTest(unittest.TestCase):
    def test_persistence_needs_earlier_result_known(self):
        events = [
            {"type": "ai_pick", "symbol": "A", "day": "2026-11-20", "outcome": {"x5": 0.02}},
            {"type": "ai_pick", "symbol": "A", "day": "2026-11-23", "outcome": {"x5": -0.01}},  # 3일 뒤: 앞선 결과 아직 모름 → 짝 아님
            {"type": "ai_pick", "symbol": "A", "day": "2026-12-03", "outcome": {"x5": 0.03}},
            {"type": "ai_pick", "symbol": "B", "day": "2026-11-20", "outcome": {"x5": 0.01}},
            {"type": "ai_pick", "symbol": "B", "day": "2026-12-01", "outcome": {"x5": 0.04}},
            {"type": "risk", "symbol": "B", "day": "2026-12-02", "outcome": {"x5": 0.04}},
        ]
        result = vr.persistence(events)
        self.assertEqual(result["pairs"], 2)
        self.assertEqual(result["agree"], 0.5)


class MentionTest(unittest.TestCase):
    def test_mention_only_valid_numeric_id(self):
        with mock.patch.object(notify, "get_settings", return_value=mock.Mock(discord_mention_user_id="123456789012345678")):
            self.assertEqual(notify.mention_id(), "123456789012345678")
        for bad in ("", "jjh", "@me", "12345"):
            with mock.patch.object(notify, "get_settings", return_value=mock.Mock(discord_mention_user_id=bad)):
                self.assertIsNone(notify.mention_id())

    def test_send_mentions_one_user_only(self):
        posted = {}

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json):
                posted.update(json)
                return mock.Mock(status_code=204, raise_for_status=lambda: None)

        settings = mock.Mock(discord_webhook_url="https://example.invalid/hook", discord_mention_user_id="123456789012345678", notify_verify=True)
        with mock.patch.object(notify, "get_settings", return_value=settings), mock.patch.object(notify.httpx, "AsyncClient", Client):
            self.assertTrue(asyncio.run(notify.send(content="주간 점검", kind="verify", mention=True)))
        self.assertTrue(posted["content"].startswith("<@123456789012345678> "))
        self.assertEqual(posted["allowed_mentions"], {"parse": [], "users": ["123456789012345678"]})

    def test_long_digest_split_with_footer_counted(self):
        """미장 정리처럼 꼬리말이 붙은 임베드가 많으면 6,000자(꼬리말 포함) 안으로 나눠 여러 메시지로 보냄(12-24)."""
        footer = {"text": "참고용 정리입니다. 매수·매도 권유가 아닙니다."}
        embeds = [{"title": f"미장 장 마감 종목 소식 정리 ({i})", "description": "가" * 1500, "footer": footer} for i in range(9)]
        chunks = notify.chunk_embeds(embeds)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(sum(len(chunk) for chunk in chunks), 9)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), notify.EMBEDS_MAX)
            self.assertLessEqual(sum(notify.embed_size(embed) for embed in chunk), 6000)
        self.assertEqual(notify.embed_size({"title": "ab", "description": "cde", "footer": {"text": "fg"}, "fields": [{"name": "h", "value": "ij"}]}), 10)

        posts = []

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json):
                posts.append(json)
                return mock.Mock(status_code=204, raise_for_status=lambda: None)

        settings = mock.Mock(discord_webhook_url="https://example.invalid/hook", discord_mention_user_id="", notify_stock_alerts=True)
        with mock.patch.object(notify, "get_settings", return_value=settings), mock.patch.object(notify.httpx, "AsyncClient", Client):
            self.assertTrue(asyncio.run(notify.send(content="머리말", embeds=embeds, kind="alerts")))
        self.assertEqual(len(posts), len(chunks))
        self.assertEqual(posts[0]["content"], "머리말")
        self.assertTrue(all("content" not in body for body in posts[1:]))

    def test_message_bytes_limit_and_413_split(self):
        """글자 수는 한도 안이어도 본문이 크면 나누고, 그래도 413이면 반으로 나눠 다시 보냄(12-25)."""
        embeds = [{"title": f"정리 ({i})", "description": "가" * 750} for i in range(7)]  # 합계 5,300자, 약 16KB
        chunks = notify.chunk_embeds(embeds)
        self.assertEqual([embed["title"] for chunk in chunks for embed in chunk], [embed["title"] for embed in embeds])
        for chunk in chunks:
            self.assertLessEqual(sum(notify.embed_bytes(embed) for embed in chunk), notify.BYTES_MAX)
        alone = notify.chunk_embeds([{"title": "t", "description": "가" * 4096}])[0][0]
        self.assertLessEqual(notify.embed_bytes(alone), notify.BYTES_MAX)

        delivered = []

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json):
                if len(json["embeds"]) > 1:
                    return mock.Mock(status_code=413)
                delivered.append(json)
                return mock.Mock(status_code=204, raise_for_status=lambda: None)

        settings = mock.Mock(discord_webhook_url="https://example.invalid/hook", discord_mention_user_id="", notify_stock_alerts=True)
        with mock.patch.object(notify, "get_settings", return_value=settings), mock.patch.object(notify.httpx, "AsyncClient", Client):
            self.assertTrue(asyncio.run(notify.send(content="머리말", embeds=embeds, kind="alerts")))
        self.assertEqual([body["embeds"][0]["title"] for body in delivered], [embed["title"] for embed in embeds])
        self.assertEqual([body.get("content") for body in delivered], ["머리말"] + [None] * 6)

    def test_failed_send_logs_status_without_url(self):
        import httpx

        request = httpx.Request("POST", "https://example.invalid/secret-hook")
        response = httpx.Response(400, request=request, text='{"embeds": ["Embed size exceeds maximum size of 6000"]}')

        class Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json):
                return response

        settings = mock.Mock(discord_webhook_url="https://example.invalid/secret-hook", discord_mention_user_id="", notify_stock_alerts=True)
        with mock.patch.object(notify, "get_settings", return_value=settings), mock.patch.object(notify.httpx, "AsyncClient", Client), \
                self.assertLogs("app.notify", level="WARNING") as logs:
            self.assertFalse(asyncio.run(notify.send(embeds=[{"title": "t", "description": "d"}], kind="alerts")))
        text = "\n".join(logs.output)
        self.assertIn("400 alerts", text)
        self.assertIn("6000", text)
        self.assertNotIn("secret-hook", text)


if __name__ == "__main__":
    unittest.main()
