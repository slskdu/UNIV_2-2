import os
import tempfile
import unittest

from app.paper_labels import (ai_label, evaluate, kappa, link_for, read_marks, read_rows, read_sheet, read_unjudgeable, wilson, rule_label, sample, summary_text,
                              three, write_sheet)


def article(title, tone, score, source="ai"):
    return {"title": title, "tone": tone, "tone_score": score, "tone_source": source, "publisher": "p", "url": "u", "published_at": "2026-12-12"}


class LabelTest(unittest.TestCase):
    def test_ai_label_mapping(self):
        self.assertEqual(ai_label(article("a", "호재", 2)), "강한 호재")
        self.assertEqual(ai_label(article("a", "호재", 1)), "호재")
        self.assertEqual(ai_label(article("a", "악재", -2)), "강한 악재")
        self.assertEqual(ai_label(article("a", "중립", 0)), "중립")
        self.assertEqual(ai_label(article("a", "무관", 0)), "무관")
        self.assertIsNone(ai_label(article("a", "호재", 1, "rule")))

    def test_rule_label_uses_title_keywords(self):
        self.assertIn(rule_label({"title": "삼성전자 흑자전환"}), ("호재", "강한 호재"))
        self.assertEqual(rule_label({"title": "오늘의 일정 안내"}), "중립")
        self.assertEqual(three("강한 악재"), "악재")
        self.assertEqual(three("무관"), "중립/무관")

    def test_sample_balances_stocks_dedupes_and_skips_rule_only(self):
        results = [{"name": "A", "symbol": "A", "articles": [article(f"a{i}", "호재", 1) for i in range(10)] + [article("dup", "악재", -1)]},
                   {"name": "B", "symbol": "B", "articles": [article(f"b{i}", "중립", 0) for i in range(3)] + [article("dup", "악재", -1),
                                                                                                         article("r", "호재", 1, "rule")]}]
        picked = sample(results, size=8, seed=1)
        self.assertEqual(len(picked), 8)
        stocks = [item["stock"] for item in picked]
        self.assertEqual(stocks.count("B"), 3)
        self.assertEqual(len({item["title"] for item in picked}), 8)
        self.assertNotIn("r", {item["title"] for item in picked})
        self.assertEqual(sorted(item["id"] for item in picked), list(range(1, 9)))
        self.assertEqual(picked, sample(results, size=8, seed=1))

    def test_wilson_interval(self):
        low, high = wilson(50, 100)
        self.assertAlmostEqual(low, 0.4038, places=3)
        self.assertAlmostEqual(high, 0.5962, places=3)
        self.assertIsNone(wilson(0, 0))

    def test_kappa(self):
        self.assertAlmostEqual(kappa([("a", "a"), ("b", "b")]), 1.0)
        self.assertAlmostEqual(kappa([("a", "b"), ("b", "a")]), -1.0)

    def test_evaluate_and_sheet_round_trip(self):
        items = [{"id": 1, "stock": "A", "title": "t1", "title_ko": "", "publisher": "", "published_at": "", "url": "", "ai": "호재", "rule": "중립"},
                 {"id": 2, "stock": "A", "title": "t2", "title_ko": "", "publisher": "", "published_at": "", "url": "", "ai": "무관", "rule": "중립"},
                 {"id": 3, "stock": "A", "title": "t3", "title_ko": "", "publisher": "", "published_at": "", "url": "", "ai": "강한 악재", "rule": "악재"}]
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.xlsx")
            write_sheet(items, path)
            from openpyxl import load_workbook

            book = load_workbook(path)
            sheet = book["라벨링"]
            sheet["H2"], sheet["H3"], sheet["H4"] = "강한 호재", "무관", "엉뚱한 값"
            book.save(path)
            human = read_sheet(path)
        self.assertEqual(human, {1: "강한 호재", 2: "무관"})
        result = evaluate(items, human)
        self.assertEqual(result["labeled"], 2)
        self.assertEqual(result["ai"]["accuracy6"], 0.5)
        self.assertEqual(result["ai"]["accuracy3"], 1.0)
        self.assertEqual(result["rule"]["accuracy3"], 0.5)
        self.assertEqual(result["neutral_share"]["human"], 0.5)

    def test_enrich_keeps_labels_and_adds_links_and_summaries(self):
        items = [{"id": 1, "stock": "A", "title": "t1", "title_ko": "", "publisher": "", "published_at": "", "url": "https://news.google.com/" + "x" * 300},
                 {"id": 2, "stock": "A", "title": "t2", "title_ko": "", "publisher": "", "published_at": "", "url": "https://news.google.com/y"}]
        summaries = {"1": {"ok": True, "publisher_url": "https://pub.example/a", "summary": "eng", "summary_ko": "한글 요약", "source": "body"},
                     "2": {"ok": True, "blocked": True, "summary": "제목 풀이", "source": "title"}}
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.xlsx")
            write_sheet(items, path)
            from openpyxl import load_workbook

            book = load_workbook(path)
            book["라벨링"]["H2"], book["라벨링"]["I2"], book["라벨링"]["J2"] = "호재", "메모", "O"
            book.save(path)
            write_sheet(items, path, summaries, read_rows(path))
            self.assertEqual(read_sheet(path), {1: "호재"})
            self.assertEqual(read_marks(path), {1})
            book = load_workbook(path)
            book["라벨링"]["H3"] = "판단 불가"
            book.save(path)
            self.assertEqual(read_sheet(path), {1: "호재"})  # 판단 불가는 채점에서 빠짐
            self.assertEqual(read_unjudgeable(path), {2})
            book = load_workbook(path)
            sheet = book["라벨링"]
            self.assertEqual(sheet["G2"].hyperlink.target, "https://pub.example/a")
            self.assertEqual(sheet["K2"].value, "한글 요약")
            self.assertEqual(sheet["I2"].value, "메모")
            self.assertEqual(sheet["G3"].hyperlink.target, "https://news.google.com/y")
            self.assertIn("요약 없음", sheet["K3"].value)  # 제목만 보고 만든 설명은 넣지 않음
            book.close()
        self.assertEqual(summary_text({"ok": True, "summary": "s", "alternate": {"url": "u"}, "source": "body"}),
                         "(원문이 막혀 같은 내용의 다른 매체 기사 요약) s")
        self.assertEqual(link_for({"url": "g"}, None), "g")


if __name__ == "__main__":
    unittest.main()
