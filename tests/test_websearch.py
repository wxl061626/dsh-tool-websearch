#!/usr/bin/env python3
"""websearch.py 的离线单测：全部基于 tests/fixtures 里保存的真实页面。"""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import websearch as ws  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


class TestBingRss(unittest.TestCase):
    def test_parses_items(self):
        results = ws.parse_bing_rss(read("bing_rss.xml"), limit=10)
        self.assertGreaterEqual(len(results), 5)
        for item in results:
            self.assertTrue(item.url.startswith("http"), item.url)
            self.assertNotIn("bing.com/search", item.url)
            self.assertTrue(item.title)
            self.assertTrue(item.snippet, f"{item.url} 没有摘要")
        self.assertEqual([item.rank for item in results], list(range(1, len(results) + 1)))
        self.assertTrue(all(item.backend == "bing-rss" for item in results))

    def test_respects_limit(self):
        self.assertLessEqual(len(ws.parse_bing_rss(read("bing_rss.xml"), limit=2)), 2)


class TestS360(unittest.TestCase):
    def test_parses_real_urls(self):
        results = ws.parse_s360(read("s360.html"))
        self.assertGreaterEqual(len(results), 5)
        for item in results:
            self.assertTrue(item.url.startswith("http"), item.url)
            self.assertNotIn("so.com/link", item.url)
            self.assertNotIn("ai.so.com", item.url)
            self.assertTrue(item.title, item.url)
            self.assertTrue(item.snippet, f"{item.url} 没有摘要")
        self.assertEqual(len({ws.url_key(item.url) for item in results}), len(results))
        self.assertEqual([item.rank for item in results], list(range(1, len(results) + 1)))

    def test_skips_cards_without_target(self):
        page = '<li class="res-list"><h3><a>AI 卡片</a></h3></li>'
        self.assertEqual(ws.parse_s360(page), [])


class TestBaidu(unittest.TestCase):
    def test_parses_mobile_results(self):
        results = ws.parse_baidu(read("baidu_m.html"))
        self.assertGreaterEqual(len(results), 5)
        for item in results:
            self.assertTrue(item.url.startswith("http"), item.url)
            self.assertNotIn("baidu.com/link", item.url)
            self.assertTrue(item.title, item.url)
            self.assertTrue(item.snippet, f"{item.url} 没有摘要")


class TestUrlHandling(unittest.TestCase):
    def test_url_key_normalises(self):
        a = ws.url_key("https://www.Example.com/a/b/?utm_source=x&fbclid=y#frag")
        b = ws.url_key("http://example.com/a/b")
        self.assertEqual(a, b)
        self.assertNotEqual(ws.url_key("https://example.com/a"), ws.url_key("https://example.com/b"))


class TestBackendOrdering(unittest.TestCase):
    def test_chinese_query_prefers_bing_when_domestic(self):
        # mock 境内出口
        with mock.patch.object(ws, 'detect_foreign', return_value=False):
            self.assertEqual(ws.default_backends_for("今日科技新闻")[0], "bing-rss")
            self.assertEqual(ws.default_backends_for("今日科技新闻混合 python")[0], "bing-rss")

    def test_english_query_prefers_s360_when_domestic(self):
        with mock.patch.object(ws, 'detect_foreign', return_value=False):
            self.assertEqual(ws.default_backends_for("kubernetes pod eviction")[0], "s360")
            self.assertEqual(ws.default_backends_for("python asyncio timeout")[0], "s360")

    def test_foreign_exit_prefers_ddg(self):
        with mock.patch.object(ws, 'detect_foreign', return_value=True):
            self.assertEqual(ws.default_backends_for("kubernetes pod eviction")[0], "ddg-html")
            self.assertEqual(ws.default_backends_for("今日科技新闻")[0], "ddg-html")

    def test_explicit_backends_override_order(self):
        def nothing(query, limit, timeout, retries, lang):
            return []

        with mock.patch.dict(ws.SEARCHERS, {"s360": nothing}, clear=True):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = ws.main(["--json", "-b", "s360", "中文查询"])
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["queries"][0]["backends_requested"], ["s360"])
        self.assertEqual(code, 4)


class TestRelevance(unittest.TestCase):
    def test_matching_query_passes(self):
        self.assertTrue(ws.is_relevant("python asyncio", "Python 异步编程", "…"))
        self.assertTrue(ws.is_relevant("今日科技新闻", "今日十大科技新闻", ""))

    def test_unrelated_results_are_rejected(self):
        self.assertFalse(ws.is_relevant("zxqvw qqkjv 39817", "香青兰（唇形科青兰属植物）_百度百科", "一年生草本"))

    def test_partial_match_threshold(self):
        tokens = ws._relevance_tokens("python asyncio timeout best practice")
        self.assertEqual(len(tokens), 5)
        # 只命中 1 个词不够（5 个词需命中 2 个）
        self.assertFalse(ws.is_relevant("python asyncio timeout best practice", "python 入门"))
        self.assertTrue(ws.is_relevant("python asyncio timeout best practice", "python asyncio 教程"))

    def test_irrelevant_batch_is_counted_as_filtered(self):
        def searcher(query, limit, timeout, retries, lang):
            return [ws.Result(title="香青兰", url="https://baike.baidu.com/x", snippet="草本")]

        with mock.patch.dict(ws.SEARCHERS, {"bing-rss": searcher}, clear=True):
            results, errors, used, filtered = ws.search_one("zxqvw 39817", ("bing-rss",), 5, 5, 0, "zh-CN")
        self.assertEqual(results, [])
        self.assertEqual(filtered, 1)
        self.assertTrue(any("没有与查询相关" in error for error in errors))


class TestOrchestration(unittest.TestCase):
    def _fake(self, backend, shared=False):
        def searcher(query, limit, timeout, retries, lang):
            return [
                ws.Result(
                    title=f"{query}-{backend}-{i}",
                    url=f"https://example.com/{'common' if shared else backend}/{i}",
                    snippet="s",
                    backend=backend,
                    rank=i + 1,
                )
                for i in range(3)
            ]
        return searcher

    def test_dedupes_across_backends_and_fills_limit(self):
        fake = {"one": self._fake("one"), "two": self._fake("two")}
        with mock.patch.dict(ws.SEARCHERS, fake, clear=True):
            results, errors, used, filtered = ws.search_one("q", ("one", "two"), 6, 5, 0, "zh-CN")
        self.assertEqual(len(results), 6)
        self.assertEqual(used, ["one", "two"])
        self.assertEqual([item.rank for item in results], [1, 2, 3, 4, 5, 6])
        self.assertEqual(len({item.url for item in results}), 6)

    def test_duplicate_urls_across_backends_are_collapsed(self):
        fake = {"one": self._fake("one", shared=True), "two": self._fake("two", shared=True)}
        with mock.patch.dict(ws.SEARCHERS, fake, clear=True):
            results, errors, used, filtered = ws.search_one("q", ("one", "two"), 6, 5, 0, "zh-CN")
        self.assertEqual(len(results), 3)
        self.assertEqual([item.rank for item in results], [1, 2, 3])

    def test_backend_failure_falls_through(self):
        calls = []

        def broken(query, limit, timeout, retries, lang):
            calls.append("broken")
            raise ws.FetchError("boom")

        def ok(query, limit, timeout, retries, lang):
            calls.append("ok")
            return [ws.Result(title="t", url="https://example.com/x", snippet="s")]

        with mock.patch.dict(ws.SEARCHERS, {"broken": broken, "ok": ok}, clear=True):
            results, errors, used, filtered = ws.search_one("q", ("broken", "ok"), 5, 5, 0, "zh-CN")
        self.assertEqual(calls, ["broken", "ok"])
        self.assertEqual(used, ["ok"])
        self.assertEqual(len(results), 1)
        self.assertTrue(errors and "boom" in errors[0])

    def test_all_backends_failing_gives_no_results(self):
        def broken(query, limit, timeout, retries, lang):
            raise ws.FetchError("down")

        with mock.patch.dict(ws.SEARCHERS, {"x": broken}, clear=True):
            results, errors, used, filtered = ws.search_one("q", ("x",), 5, 5, 0, "zh-CN")
        self.assertEqual(results, [])
        self.assertEqual(used, [])
        self.assertTrue(errors)


class TestCli(unittest.TestCase):
    def _run(self, argv):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = ws.main(argv)
        return code, buffer.getvalue()

    def _patched(self):
        def searcher(query, limit, timeout, retries, lang):
            return [ws.Result(title=f"{query} 的结果", url="https://example.com/1", snippet="摘要")]

        return mock.patch.dict(ws.SEARCHERS, {"bing-rss": searcher}, clear=True)

    def test_json_output(self):
        with self._patched():
            code, out = self._run(["--json", "-b", "bing-rss", "测试查询"])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["tool"], "websearch")
        self.assertEqual(payload["queries"][0]["query"], "测试查询")
        self.assertEqual(payload["queries"][0]["results"][0]["url"], "https://example.com/1")
        self.assertEqual(payload["sources"][0]["url"], "https://example.com/1")
        self.assertEqual([item["rank"] for item in payload["queries"][0]["results"]], [1])

    def test_text_output(self):
        with self._patched():
            code, out = self._run(["-b", "bing-rss", "测试查询"])
        self.assertEqual(code, 0)
        self.assertIn("## 测试查询", out)
        self.assertIn("https://example.com/1", out)
        self.assertIn("摘要", out)

    def test_multiple_queries_and_dedupe_sources(self):
        with self._patched():
            code, out = self._run(["--json", "-b", "bing-rss", "a", "a", "b"])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual([entry["query"] for entry in payload["queries"]], ["a", "b"])
        self.assertEqual(len(payload["sources"]), 1)

    def test_empty_results_exit_code_4(self):
        def nothing(query, limit, timeout, retries, lang):
            return []

        with mock.patch.dict(ws.SEARCHERS, {"bing-rss": nothing}, clear=True):
            code, out = self._run(["-b", "bing-rss", "nothing"])
        self.assertEqual(code, 4)
        self.assertIn("没有结果", out)


class TestReadPage(unittest.TestCase):
    def test_title_and_body_extraction(self):
        page = read("article.html")
        self.assertEqual(ws._page_title(page), "测试文章 · 示例站")
        markdown = ws.html_to_markdown(ws._main_fragment(page))
        self.assertIn("异步超时处理指南", markdown)
        self.assertIn("第一段", markdown)
        self.assertIn("&", markdown)  # 实体已解码
        self.assertNotIn("不要这段页眉", markdown)
        self.assertNotIn("不要这段页脚", markdown)
        # 块级结构必须保留换行，而不是压成一行
        self.assertGreater(len(markdown.splitlines()), 5)
        self.assertIn("要点一", markdown)
        self.assertIn("```", markdown)  # 代码块

    def test_read_page_uses_http_and_marks_truncation(self):
        raw = read("article.html").encode("utf-8")
        fake = ws.Page(raw=raw, final_url="https://example.com/post", status=200,
                       content_type="text/html; charset=utf-8", truncated=False)
        with mock.patch.object(ws, "http_get_bytes", return_value=fake):
            doc = ws.read_page("https://example.com/post", max_chars=80)
        self.assertEqual(doc.url, "https://example.com/post")
        self.assertEqual(doc.title, "测试文章 · 示例站")
        self.assertTrue(doc.truncated)
        self.assertEqual(len(doc.text), 80)
        self.assertGreater(doc.char_count, 80)

    def test_plain_text_page_is_passed_through(self):
        fake = ws.Page(raw=b"just text\nsecond line", final_url="https://e.com/a.txt",
                       status=200, content_type="text/plain; charset=utf-8", truncated=False)
        with mock.patch.object(ws, "http_get_bytes", return_value=fake):
            doc = ws.read_page("https://e.com/a.txt")
        self.assertIn("just text", doc.text)
        self.assertEqual(doc.char_count, len(doc.text))
        self.assertFalse(doc.truncated)

    def test_format_documents_text(self):
        docs = [ws.Document(title="标题", url="https://e.com/1", text="正文内容", char_count=4)]
        out = ws.format_documents_text(docs)
        self.assertIn("# 标题", out)
        self.assertIn("https://e.com/1", out)
        self.assertIn("正文内容", out)


class TestCliRead(unittest.TestCase):
    def _run(self, argv):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = ws.main(argv)
        return code, buffer.getvalue()

    def test_read_flag_outputs_page(self):
        doc = ws.Document(title="某页", url="https://e.com/x", text="页面正文", char_count=4)
        with mock.patch.object(ws, "read_page", return_value=doc):
            code, out = self._run(["--read", "https://e.com/x", "-q"])
        self.assertEqual(code, 0)
        self.assertIn("某页", out)
        self.assertIn("页面正文", out)

    def test_open_top_reads_top_results(self):
        def searcher(query, limit, timeout, retries, lang, proxy=None):
            return [
                ws.Result(title="查询一结果", url="https://e.com/1", snippet="关于查询"),
                ws.Result(title="查询二结果", url="https://e.com/2", snippet="关于查询"),
            ]

        doc = ws.Document(title="正文", url="https://e.com/1", text="读到了", char_count=3)
        with mock.patch.dict(ws.SEARCHERS, {"bing-rss": searcher}, clear=True), \
                mock.patch.object(ws, "read_page", return_value=doc) as reader:
            code, out = self._run(["-b", "bing-rss", "--open-top", "1", "-q", "查询"])
        self.assertEqual(code, 0)
        self.assertEqual(reader.call_count, 1)
        self.assertIn("读到了", out)

    def test_read_only_without_queries(self):
        doc = ws.Document(title="T", url="https://e.com", text="x", char_count=1)
        with mock.patch.object(ws, "read_page", return_value=doc):
            code, out = self._run(["--read", "https://e.com", "-q"])
        self.assertEqual(code, 0)
        self.assertIn("T", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
