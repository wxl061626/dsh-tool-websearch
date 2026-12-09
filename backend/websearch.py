#!/usr/bin/env python3
"""免密钥网页搜索（离线可用、零第三方依赖）。

后端（按可用性自动降级）：
  1. bing-rss  必应 RSS 结果（结构化、最快，中文结果干净，约 10 条上限）
  2. s360      360 搜索（真实 URL 在 data-mdurl，支持 pn 翻页，英文技术查询最准）
  3. baidu     百度移动版结果页（中文语料兜底）
  4. ddg-html  DuckDuckGo HTML（境外出口下唯一稳定的免密钥源，支持翻页）

默认顺序同时看“出口位置”和“查询语言”：
  境外出口 → ddg-html 优先（国内后端从境外 IP 基本不可用）；
  境内出口 → 中文 bing-rss→s360→baidu，英文/混合 s360→bing-rss→baidu。
出口用 https://www.google.com/generate_204 探测，结果缓存 10 分钟。

注意：必应网页版结果页（cn.bing.com/search?q=…）在本机 IP 上会返回
"标题正确、内容无关"的反爬推荐页，因此不作为后端；必应只走 RSS 通道。

浏览网页（像官方搜索工具那样"点进去读"）：
  --open-top N   搜完自动打开排名前 N 个结果并抓正文（HTML→Markdown，去掉导航/页脚）
  --read URL     直接打开指定网页读正文（可重复）；可与搜索词同时用
  正文默认上限 20000 字，用 --max-chars 调整；进度（正在访问哪个引擎/打开哪个页面）写 stderr。

用法：
  ./websearch.py "今日科技新闻"
  ./websearch.py -n 12 "python asyncio timeout"
  ./websearch.py --json "a" "b" | jq .
  ./websearch.py -b s360 "query"
  ./websearch.py --open-top 3 "python asyncio timeout"
  ./websearch.py --read https://docs.python.org/3/library/asyncio-task.html

退出码：0 有结果（或读到了网页）/ 2 用法错误 / 3 部分查询失败 / 4 全部失败
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass

DEFAULT_LIMIT = 15
DEFAULT_TIMEOUT = 15.0
DEFAULT_RETRIES = 2
MAX_PAGES = 5   # 每个后端最多翻 5 页（DDG/s360 支持）
PAGE_SIZE = 10
DEFAULT_MAX_BYTES = 3_000_000  # 抓正文时的下载上限
DEFAULT_MAX_CHARS = 20_000     # 抓正文时的输出上限

# --------------------------------------------------------------------------
# 代理支持：DSH 本体保持国内直连（连 kilo API），只有搜索请求走国外代理。
# 优先级：CLI --proxy > 环境变量 HTTP_PROXY/HTTPS_PROXY > 直连。
# --------------------------------------------------------------------------
def _build_proxy_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    if not proxy_url:
        proxy_url = os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
    if not proxy_url:
        return urllib.request.build_opener()
    proxy_url = proxy_url.strip().rstrip("/")
    if "://" not in proxy_url:
        proxy_url = "http://" + proxy_url
    handlers = {
        "http": urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}),
    }
    return urllib.request.build_opener(*handlers.values())


def proxy_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    """按当前参数构建 opener（不缓存）：proxy 为 None 时自动拾取环境变量，均为空则直连。"""
    return _build_proxy_opener(proxy_url)

USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)

BACKENDS = ("bing-rss", "s360", "baidu", "ddg-html")
CJK = re.compile(r"[\u4e00-\u9fff]")


class FetchError(Exception):
    """网络层失败（连接、超时、非 2xx）。"""


@dataclass
class Result:
    title: str
    url: str
    snippet: str = ""
    published_at: str = ""
    backend: str = ""
    rank: int = 0

    def to_dict(self) -> dict:
        return {
            "rank": self.rank,
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_at": self.published_at,
            "backend": self.backend,
        }


@dataclass
class Page:
    """一次 HTTP 抓取的原始结果（raw 已按 Content-Encoding 解压）。"""

    raw: bytes
    final_url: str
    status: int
    content_type: str
    truncated: bool


# --------------------------------------------------------------------------
# 网络层
# --------------------------------------------------------------------------


def _decompress(raw: bytes, encoding: str) -> bytes:
    encoding = (encoding or "").lower()
    if encoding in ("gzip", "x-gzip"):
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    if encoding == "deflate":
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


def _sniff_charset(raw: bytes, content_type: str) -> str:
    """响应头没写 charset 时（很常见），从页面 head 里猜。"""
    match = re.search(r'charset=["\']?([\w.-]+)', content_type or "", re.I)
    if match:
        return match.group(1)
    head = raw[:16384].decode("latin-1", "ignore")
    match = re.search(r'<meta[^>]+charset=["\']?([\w.-]+)', head, re.I)
    if match:
        return match.group(1)
    match = re.search(r'content=["\'][^"\']*charset=([\w.-]+)', head, re.I)
    if match:
        return match.group(1)
    return ""


_CHARSET_ALIASES = {"gb2312": "gb18030", "gbk": "gb18030", "utf8": "utf-8"}


def decode_text(raw: bytes, content_type: str) -> tuple[str, str]:
    """按嗅探到的编码解码，返回 (文本, 实际使用的编码)。"""
    charset = _sniff_charset(raw, content_type)
    for candidate in (charset, "utf-8", "gb18030"):
        if not candidate:
            continue
        actual = _CHARSET_ALIASES.get(candidate.lower(), candidate)
        try:
            text = raw.decode(actual)
        except (UnicodeDecodeError, LookupError):
            continue
        return text, actual
    return raw.decode("utf-8", "replace"), "utf-8"


def http_get_bytes(
    url: str,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    mobile: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
    proxy: str | None = None,
) -> Page:
    """抓取 URL，返回解压后的原始字节；失败抛 FetchError。

    当 proxy 为 None 时使用模块级缓存 opener（由环境变量或 CLI 设置）。
    """
    last_error = FetchError(f"GET {url} failed")
    attempts = max(0, retries) + 1
    opener = proxy_opener(proxy) if proxy is not None else proxy_opener(None)
    for attempt in range(attempts):
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": MOBILE_UA if mobile else random.choice(USER_AGENTS),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
                "Accept-Encoding": "gzip, deflate",
                "Connection": "close",
            },
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(max_bytes)
                truncated = len(raw) >= max_bytes
                encoding = response.headers.get("Content-Encoding", "")
                content_type = response.headers.get("Content-Type", "")
                status = response.status
                final_url = response.geturl()
            return Page(
                raw=_decompress(raw, encoding),
                final_url=final_url,
                status=status,
                content_type=content_type,
                truncated=truncated,
            )
        except urllib.error.HTTPError as exc:
            last_error = FetchError(f"HTTP {exc.code} for {url}")
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable:
                raise last_error from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = FetchError(f"{type(exc).__name__}: {exc} ({url})")
        if attempt + 1 < attempts:
            time.sleep(0.8 * (attempt + 1))
    raise last_error


def http_get(
    url: str,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    mobile: bool = False,
    proxy: str | None = None,
) -> str:
    """抓取 URL 并返回解码后的文本（搜索后端用）。"""
    page = http_get_bytes(url, timeout, retries, mobile, proxy=proxy)
    return decode_text(page.raw, page.content_type)[0]


# --------------------------------------------------------------------------
# 网页正文读取：让 AI 真正"打开网页读内容"，而不只是看搜索摘要
# --------------------------------------------------------------------------

_DOC_DROP = re.compile(
    r"(?is)<(script|style|noscript|svg|iframe|canvas|template|form|button|select"
    r"|input|nav|footer|header|aside|dialog)\b[^>]*>.*?</\1>"
)
_DOC_COMMENT = re.compile(r"(?s)<!--.*?-->")
_DOC_BREAK = re.compile(r"(?i)<br\s*/?>")
_DOC_CELL = re.compile(r"(?i)</?(td|th)\b[^>]*>")
_DOC_BLOCK_OPEN = re.compile(
    r"(?is)<(?:p|div|section|article|table|ul|ol|dl|blockquote|pre|figure|figcaption"
    r"|tr|hr|center|dd|dt)\b[^>]*>"
)
_DOC_BLOCK_CLOSE = re.compile(
    r"(?is)</(?:p|div|section|article|table|ul|ol|dl|blockquote|pre|figure"
    r"|figcaption|tr|hr|center|dd|dt)>"
)
_DOC_NOISE = re.compile(
    r'(?is)<(div|section|aside|nav|ul|ol|span|td|form|header|footer)\b[^>]*'
    r'(?:class|id)="[^"]*(?:nav|sidebar|side-bar|toc|breadcrumb|menu|footer|header'
    r'|share|social|comment|related|recommend|advert|banner|ads?|copyright|pagination)'
    r'[^"]*"[^>]*>.*?</\1>'
)


def _strip_keep_lines(fragment: str) -> str:
    """去标签但保留换行结构（正文转换用，strip_tags 会把换行压成空格）。"""
    fragment = re.sub(
        r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", fragment
    )
    fragment = re.sub(r"(?s)<[^>]+>", " ", fragment)
    text = html.unescape(fragment)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\u00a0]{2,}", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


@dataclass
class Document:
    """一个被读取过的网页：标题 + 最终 URL + 正文（Markdown 风格纯文本）。"""

    title: str
    url: str
    text: str
    char_count: int
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "url": self.url,
            "chars": self.char_count,
            "truncated": self.truncated,
            "text": self.text,
        }


def _page_title(page: str) -> str:
    for pattern in (
        r"(?is)<title[^>]*>(.*?)</title>",
        r'(?is)<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r'(?is)<meta[^>]+name=["\']title["\'][^>]+content=["\']([^"\']+)["\']',
        r"(?is)<h1[^>]*>(.*?)</h1>",
    ):
        found = re.search(pattern, page)
        if found:
            title = strip_tags(found.group(1))
            if title:
                return title[:200]
    return ""


def _main_fragment(page: str) -> str:
    """优先取 <article>/<main>，内容太薄再退回 <body>。"""
    for pattern in (r"(?is)<article\b[^>]*>(.*?)</article>", r"(?is)<main\b[^>]*>(.*?)</main>"):
        blocks = re.findall(pattern, page)
        if blocks:
            joined = "".join(blocks)
            if len(strip_tags(joined)) > 200:
                return joined
    body = re.search(r"(?is)<body\b[^>]*>(.*)</body>", page)
    return body.group(1) if body else page


def html_to_markdown(fragment: str) -> str:
    """把 HTML 片段转成便于模型阅读的轻量 Markdown（无第三方依赖）。"""
    fragment = _DOC_COMMENT.sub(" ", fragment)
    fragment = _DOC_DROP.sub(" ", fragment)
    fragment = _DOC_NOISE.sub("\n", fragment)

    # 代码块先占位，避免里面的空白被折叠
    code_blocks: list[str] = []

    def stash_code(match: re.Match) -> str:
        code_blocks.append(strip_tags(match.group(1)))
        return f"\n@@CODE{len(code_blocks) - 1}@@\n"

    fragment = re.sub(r"(?is)<pre\b[^>]*>(.*?)</pre>", stash_code, fragment)

    for level in range(1, 7):
        fragment = re.sub(
            rf"(?is)<h{level}\b[^>]*>(.*?)</h{level}>",
            lambda match, lv=level: "\n" + "#" * lv + " " + strip_tags(match.group(1)) + "\n",
            fragment,
        )
    fragment = re.sub(
        r"(?is)<li\b[^>]*>(.*?)</li>",
        lambda match: "\n- " + strip_tags(match.group(1)) + "\n",
        fragment,
    )
    fragment = re.sub(
        r"(?is)<blockquote\b[^>]*>(.*?)</blockquote>",
        lambda match: "\n> " + strip_tags(match.group(1)) + "\n",
        fragment,
    )
    fragment = _DOC_CELL.sub("\t", fragment)
    fragment = _DOC_BREAK.sub("\n", fragment)
    fragment = _DOC_BLOCK_OPEN.sub("\n", fragment)
    fragment = _DOC_BLOCK_CLOSE.sub("\n", fragment)
    fragment = re.sub(r"(?i)</?(?:strong|b)\b[^>]*>", "**", fragment)

    text = _strip_keep_lines(fragment)

    def restore_code(match: re.Match) -> str:
        body = code_blocks[int(match.group(1))].strip("\n")
        fenced = "\n```\n" + body + "\n```\n"
        return fenced

    text = re.sub(r"@@CODE(\d+)@@", restore_code, text)

    lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.splitlines()]
    kept: list[str] = []
    blank = 0
    for line in lines:
        if not line:
            blank += 1
            continue
        if blank and kept:
            kept.append("")
        blank = 0
        kept.append(line)
    return "\n".join(kept).strip()


def read_page(
    url: str,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    proxy: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> Document:
    """打开一个网页，抽正文成 Markdown；非 HTML（纯文本/JSON）原样返回。"""
    page = http_get_bytes(
        url, timeout=timeout, retries=retries, max_bytes=DEFAULT_MAX_BYTES, proxy=proxy
    )
    final_url = page.final_url or url
    content_type = (page.content_type or "").lower()
    raw_text = decode_text(page.raw, page.content_type)[0]

    looks_html = "html" in content_type or bool(
        re.search(r"(?is)<(?:!doctype\s+html|html|body|head)\b", raw_text[:4000])
    )
    if not looks_html:
        title = urllib.parse.urlparse(final_url).path.rsplit("/", 1)[-1] or final_url
        text = raw_text.strip()
    else:
        title = _page_title(raw_text) or final_url
        text = html_to_markdown(_main_fragment(raw_text))

    truncated = len(text) > max_chars
    return Document(
        title=title,
        url=final_url,
        text=text[:max_chars],
        char_count=len(text),
        truncated=truncated,
    )


def format_documents_text(documents: list[Document]) -> str:
    blocks: list[str] = []
    for doc in documents:
        header = f"# {doc.title}\n<{doc.url}>\n_正文 {doc.char_count} 字"
        header += "（已截断）_" if doc.truncated else "_"
        blocks.append(header + "\n\n" + doc.text)
    return "\n\n---\n\n".join(blocks)


# --------------------------------------------------------------------------
# 文本工具
# --------------------------------------------------------------------------


def strip_tags(fragment: str) -> str:
    fragment = re.sub(
        r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", fragment
    )
    fragment = re.sub(r"(?i)</?(?:em|b|strong|i|u|mark|wbr)\b[^>]*>", "", fragment)
    fragment = re.sub(r"(?s)<[^>]+>", " ", fragment)
    text = html.unescape(fragment)
    return re.sub(r"\s+", " ", text).strip()


_JUNK_HOSTS = (
    "recommend_list.baidu.com",
    "nourl.ubs.baidu.com",
    "ikan.baidu.com",
    "ai.so.com",
    "fanyi.360.com",
)


def is_junk_url(url: str) -> bool:
    """搜索引擎自己的推荐位 / 聚合卡片，不是真实网页。"""
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(marker in host for marker in _JUNK_HOSTS)


_JSON_MARKERS = (
    '"$theme"',
    '"renderFlags"',
    '"not_struct"',
    '"isEncoding"',
    '"pageStyleUpgrade"',
    '"clk_info"',
    '"data-log"',
    '"microTagData"',
)


def clean_snippet(text: str, limit: int = 600) -> str:
    """去掉相对时间前缀，并截掉摘要后面跟着的页面 JSON。"""
    text = re.sub(
        r"^(?:\d+\s*(?:秒|分钟|小时|天|周|个月|月|年)前|昨天|前天|刚刚)\s*[-—]\s*", "", text
    )
    cut = min((idx for marker in _JSON_MARKERS if (idx := text.find(marker)) != -1), default=-1)
    if cut != -1:
        text = text[:cut]
    text = re.sub(r"[\s\"'\}\]\),;:：，；。]+$", "", text)
    return text.strip()[:limit]


def _relevance_tokens(query: str) -> set[str]:
    """英文按词、中文按二元组切分，用于判断结果是否沾边。"""
    lowered = query.lower()
    tokens = {word for word in re.findall(r"[a-z0-9][a-z0-9+#._-]*", lowered) if len(word) > 1}
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def is_relevant(query: str, *texts: str) -> bool:
    """查询词在标题/摘要/URL 里一条都对不上，就认为后端返回了兜底推荐页。"""
    tokens = _relevance_tokens(query)
    if not tokens:
        return True
    haystack = " ".join(texts).lower()
    matched = sum(1 for token in tokens if token in haystack)
    return matched >= max(1, -(-len(tokens) * 3 // 10))  # 至少命中 30%（向上取整）


def url_key(url: str) -> str:
    """去重键：忽略协议、fragment、跟踪参数与末尾斜杠。"""
    parsed = urllib.parse.urlparse(url.strip())
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not re.match(r"^(utm_|fbclid|gclid|spm|ref$|from$|source$)", key, re.I)
    ]
    path = parsed.path.rstrip("/") or "/"
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return f"{host}{path}?{urllib.parse.urlencode(query)}" if query else f"{host}{path}"


# --------------------------------------------------------------------------
# 后端 1：必应 RSS
# --------------------------------------------------------------------------


def _rss_field(item: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S | re.I)
    if not match:
        return ""
    value = match.group(1).strip()
    value = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", value, flags=re.S).strip()
    return html.unescape(value)


def parse_bing_rss(xml: str, limit: int = PAGE_SIZE) -> list[Result]:
    results: list[Result] = []
    for match in re.finditer(r"<item>(.*?)</item>", xml, re.S | re.I):
        item = match.group(1)
        url = _rss_field(item, "link")
        title = _rss_field(item, "title")
        if not url.startswith("http") or "bing.com/search" in url or is_junk_url(url):
            continue
        results.append(
            Result(
                title=strip_tags(title) or url,
                url=url,
                snippet=clean_snippet(strip_tags(_rss_field(item, "description"))),
                published_at=_rss_field(item, "pubDate"),
                backend="bing-rss",
                rank=len(results) + 1,
            )
        )
        if len(results) >= limit:
            break
    return results


def search_bing_rss(
    query: str,
    limit: int,
    timeout: float,
    retries: int,
    lang: str = "zh-CN",
    proxy: str | None = None,
) -> list[Result]:
    url = "https://cn.bing.com/search?" + urllib.parse.urlencode(
        {"q": query, "format": "rss", "count": max(limit, PAGE_SIZE), "mkt": lang}
    )
    return parse_bing_rss(http_get(url, timeout, retries, proxy=proxy), limit)


# --------------------------------------------------------------------------
# 后端 2：360 搜索（so.com）
# --------------------------------------------------------------------------

_S360_ITEM = re.compile(r'<li class="res-list"[^>]*>(.*?)</li>', re.S | re.I)


def parse_s360(page: str, limit: int = PAGE_SIZE) -> list[Result]:
    """data-mdurl 是 360 给出的真实目标地址，省掉解跳转。"""
    results: list[Result] = []
    for block in _S360_ITEM.findall(page):
        target = re.search(r'data-mdurl="([^"]+)"', block, re.I)
        if not target:
            continue
        url = html.unescape(target.group(1))
        if not url.startswith("http") or "so.com/link" in url or is_junk_url(url):
            continue
        title = ""
        heading = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.S | re.I)
        if heading:
            title = strip_tags(heading.group(1))
        snippet = ""
        for pattern in (
            r"<span[^>]*data-result-summary[^>]*>(.*?)</span>",
            r"<p[^>]*class=\"res-desc[^\"]*\"[^>]*>(.*?)</p>",
        ):
            found = re.search(pattern, block, re.S | re.I)
            if found:
                snippet = strip_tags(found.group(1))
                break
        if not snippet and len(block) < 20000:
            body = strip_tags(block)
            if title and body.startswith(title):
                body = body[len(title):]
            snippet = body[:240]
        published_at = ""
        date = re.search(r'<span class="[^"]*g-c-gray[^"]*"[^>]*>(.*?)</span>', block, re.S | re.I)
        if date:
            published_at = strip_tags(date.group(1)).strip(" -—")
        if not title:
            continue
        results.append(
            Result(
                title=title,
                url=url,
                snippet=clean_snippet(snippet),
                published_at=published_at,
                backend="s360",
                rank=len(results) + 1,
            )
        )
        if len(results) >= limit:
            break
    return results


def search_s360(
    query: str,
    limit: int,
    timeout: float,
    retries: int,
    lang: str = "zh-CN",
    proxy: str | None = None,
) -> list[Result]:
    results: list[Result] = []
    for page_index in range(1, MAX_PAGES + 1):
        if len(results) >= limit:
            break
        url = "https://www.so.com/s?" + urllib.parse.urlencode({"q": query, "pn": page_index})
        batch = parse_s360(http_get(url, timeout, retries, proxy=proxy), limit - len(results))
        if not batch:
            break
        results.extend(batch)
        if len(batch) < 5:  # 一页都凑不满，说明已经到底了
            break
        time.sleep(0.3)
    return results[:limit]


# 后端 3：百度移动版
# --------------------------------------------------------------------------

_BAIDU_BLOCK = re.compile(
    r'<div[^>]*class="c-result result[^"]*"[^>]*>.*?(?=<div[^>]*class="c-result result|</body>)',
    re.S | re.I,
)
_BAIDU_URL_PATTERNS = (
    re.compile(r'"mu"\s*:\s*"(https?://[^"]+)"'),
    re.compile(r'\\"mu\\"\s*:\s*\\"(https?://[^"\\]+)'),
    re.compile(r"&quot;mu&quot;\s*:\s*&quot;(https?://[^&]+)&quot;"),
)


def _baidu_real_url(block: str) -> str:
    for pattern in _BAIDU_URL_PATTERNS:
        match = pattern.search(block)
        if match:
            candidate = html.unescape(match.group(1))
            if "baidu.com/link" not in candidate:
                return candidate
    return ""


def parse_baidu(page: str, limit: int = PAGE_SIZE) -> list[Result]:
    results: list[Result] = []
    for block in _BAIDU_BLOCK.findall(page):
        url = _baidu_real_url(block)
        if not url or is_junk_url(url):
            continue
        title = ""
        heading = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.S | re.I)
        if heading:
            title = strip_tags(heading.group(1))
        snippet = ""
        for pattern in (
            r'<div[^>]*class="[^"]*(?:c-abstract|summary|abstract)[^"]*"[^>]*>(.*?)</div>',
            r'<div[^>]*class="[^"]*content-right[^"]*"[^>]*>(.*?)</div>',
        ):
            found = re.search(pattern, block, re.S | re.I)
            if found:
                candidate = strip_tags(found.group(1))
                if len(candidate) > len(snippet):
                    snippet = candidate
        if not snippet:
            body = strip_tags(block)
            if title and body.startswith(title):
                body = body[len(title):]
            snippet = body[:240]
        snippet = clean_snippet(snippet)
        if not title or title == url:
            continue
        results.append(
            Result(
                title=title,
                url=url,
                snippet=snippet[:600],
                backend="baidu",
                rank=len(results) + 1,
            )
        )
        if len(results) >= limit:
            break
    return results


def search_baidu(
    query: str,
    limit: int,
    timeout: float,
    retries: int,
    lang: str = "zh-CN",
    proxy: str | None = None,
) -> list[Result]:
    url = "https://m.baidu.com/s?" + urllib.parse.urlencode(
        {"word": query, "rn": max(limit, PAGE_SIZE)}
    )
    return parse_baidu(http_get(url, timeout, retries, mobile=True, proxy=proxy), limit)


# --------------------------------------------------------------------------
# 后端 4：DuckDuckGo HTML（境外出口下唯一稳定的免密钥源）
# --------------------------------------------------------------------------

_DDG_BLOCK = re.compile(
    r'(?is)<div[^>]*class="[^"]*\bresult\b[^"]*"[^>]*>(.*?)(?=<div[^>]*class="[^"]*\bresult\b|</body>)'
)
_DDG_LINK = re.compile(r'(?is)<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>')
_DDG_SNIPPET = re.compile(r'(?is)<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>')


def unwrap_ddg(url: str) -> str:
    """DDG 的结果链接常是 //duckduckgo.com/l/?uddg=<编码后的真实地址>。"""
    url = html.unescape(url).strip()
    if url.startswith("//"):
        url = "https:" + url
    if "duckduckgo.com/l/" in url:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        target = query.get("uddg", [""])[0]
        if target.startswith("http"):
            return target
    return url


def parse_ddg_html(page: str, limit: int = PAGE_SIZE) -> list[Result]:
    results: list[Result] = []
    for block in _DDG_BLOCK.findall(page):
        link = _DDG_LINK.search(block)
        if not link:
            continue
        url = unwrap_ddg(link.group(1))
        title = strip_tags(link.group(2))
        if not url.startswith("http") or not title or is_junk_url(url):
            continue
        snippet = ""
        found = _DDG_SNIPPET.search(block)
        if found:
            snippet = clean_snippet(strip_tags(found.group(1)))
        results.append(
            Result(
                title=title,
                url=url,
                snippet=snippet,
                backend="ddg-html",
                rank=len(results) + 1,
            )
        )
        if len(results) >= limit:
            break
    return results


def search_ddg(
    query: str,
    limit: int,
    timeout: float,
    retries: int,
    lang: str = "zh-CN",
    proxy: str | None = None,
) -> list[Result]:
    results: list[Result] = []
    for page_index in range(MAX_PAGES):
        if len(results) >= limit:
            break
        params = {"q": query}
        if page_index:
            params["s"] = page_index * 30
        # DDG 的界面语言用 kl 参数控制：cn-zh / us-en
        params["kl"] = "cn-zh" if CJK.search(query) else "us-en"
        url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode(params)
        batch = parse_ddg_html(http_get(url, timeout, retries, proxy=proxy), limit - len(results))
        if not batch:
            break
        results.extend(batch)
        if len(batch) < 5:
            break
        time.sleep(0.3)
    return results[:limit]


# --------------------------------------------------------------------------
# 出口检测：境外出口下国内后端会失效，需要切换默认顺序
# --------------------------------------------------------------------------

_EGRESS_PROBE_URL = "https://www.google.com/generate_204"
_EGRESS_CACHE_FILE = os.path.join(
    os.path.expanduser("~/.cache"), "dsh-websearch", "egress.json"
)
_EGRESS_TTL = 600  # 秒
_egress_memo: dict[str, object] = {"value": None, "ts": 0.0}


def _read_egress_cache() -> tuple[bool, float] | None:
    try:
        with open(_EGRESS_CACHE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return bool(data["foreign"]), float(data["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_egress_cache(foreign: bool, ts: float) -> None:
    try:
        os.makedirs(os.path.dirname(_EGRESS_CACHE_FILE), exist_ok=True)
        with open(_EGRESS_CACHE_FILE, "w", encoding="utf-8") as handle:
            json.dump({"foreign": foreign, "ts": ts}, handle)
    except OSError:
        pass


def _probe_foreign(timeout: float = 4.0) -> bool:
    """204 = 能直连 Google（说明在墙外/走代理）；超时或失败视为境内。"""
    request = urllib.request.Request(
        _EGRESS_PROBE_URL,
        headers={"User-Agent": random.choice(USER_AGENTS)},
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status in (200, 204)
    except Exception:  # 探测失败只代表当前出口不通境外，不该中断搜索
        return False


def detect_foreign(timeout: float = 4.0, ttl: int = _EGRESS_TTL) -> bool:
    """当前出口是否在墙外（带 10 分钟缓存，避免每次搜索都探测）。"""
    now = time.time()
    if _egress_memo["value"] is not None and now - float(_egress_memo["ts"]) < ttl:
        return bool(_egress_memo["value"])
    cached = _read_egress_cache()
    if cached and now - cached[1] < ttl:
        _egress_memo.update(value=cached[0], ts=cached[1])
        return cached[0]
    foreign = _probe_foreign(timeout)
    _egress_memo.update(value=foreign, ts=now)
    _write_egress_cache(foreign, now)
    return foreign


# --------------------------------------------------------------------------
# 编排
# --------------------------------------------------------------------------

SEARCHERS = {
    "bing-rss": search_bing_rss,
    "s360": search_s360,
    "baidu": search_baidu,
    "ddg-html": search_ddg,
}


def default_backends_for(
    query: str,
    proxy: str | None = None,
    mode: str | None = None,
) -> tuple[str, ...]:
    """按出口位置、查询语言和显式模式选择默认顺序。

    参数 mode（对应 CLI --mode）：
      - "domestic"   强制使用国内后端（必应 RSS / 360 / 百度），忽略环境探测；
      - "international" 强制使用国际后端（DuckDuckGo 优先），忽略环境探测；
      - None         自动探测：--proxy 或境外出口时优先 DuckDuckGo，境内按语言自适应。
    """
    # 显式模式优先，不探测环境
    if mode == "domestic":
        if CJK.search(query):
            return ("bing-rss", "s360", "baidu")
        return ("s360", "bing-rss", "baidu")
    if mode == "international":
        return ("ddg-html", "bing-rss", "s360", "baidu")

    # 自动探测模式（原有行为）
    if proxy or detect_foreign():
        return ("ddg-html", "bing-rss", "s360", "baidu")
    if CJK.search(query):
        return ("bing-rss", "s360", "baidu")
    return ("s360", "bing-rss", "baidu")


def search_one(
    query: str,
    backends: tuple[str, ...],
    limit: int,
    timeout: float,
    retries: int,
    lang: str,
    verbose: bool = False,
    proxy: str | None = None,
) -> tuple[list[Result], list[str], list[str], int]:
    """按顺序尝试后端，去重后凑满 limit 条。

    返回 (结果, 出错信息, 实际用到的后端, 因不相关被丢弃的条数)。
    """
    results: list[Result] = []
    errors: list[str] = []
    used: list[str] = []
    seen: set[str] = set()
    filtered = 0

    for backend in backends:
        if len(results) >= limit:
            break
        _progress(f'   → 正在访问 {BACKEND_LABELS.get(backend, backend)} …')
        try:
            try:
                batch = SEARCHERS[backend](
                    query,
                    limit - len(results),
                    timeout,
                    retries,
                    lang,
                    proxy=proxy,
                )
            except TypeError:
                # 兼容旧签名（不带 proxy 参数的后端/测试桩）
                batch = SEARCHERS[backend](
                    query, limit - len(results), timeout, retries, lang
                )
        except Exception as exc:  # 单个后端失败不应中断整体搜索
            errors.append(f"{backend}: {exc}")
            _progress(f"     ✗ {BACKEND_LABELS.get(backend, backend)} 不可用：{exc}")
            if verbose:
                print(f"[warn] {backend} 失败: {exc}", file=sys.stderr)
            continue
        raw_count = len(batch)
        relevant = [
            item for item in batch
            if is_relevant(query, item.title, item.snippet, item.url)
        ]
        filtered += raw_count - len(relevant)
        batch = relevant
        if not batch:
            errors.append(f"{backend}: 没有与查询相关的条目")
            _progress(f"     ✗ 抓到 {raw_count} 条，但都与查询无关，已丢弃")
            continue
        _progress(f"     ✓ 抓到 {raw_count} 条，相关 {len(batch)} 条")
        used.append(backend)
        for item in batch:
            key = url_key(item.url)
            if key in seen or not item.url.startswith("http"):
                continue
            seen.add(key)
            item.backend = backend
            item.rank = len(results) + 1
            results.append(item)
            if len(results) >= limit:
                break

    return results[:limit], errors, used, filtered


BACKEND_LABELS = {
    "bing-rss": "必应 RSS",
    "s360": "360 搜索",
    "baidu": "百度移动版",
    "ddg-html": "DuckDuckGo",
}

_PROGRESS_ENABLED = True


def set_progress(enabled: bool) -> None:
    global _PROGRESS_ENABLED
    _PROGRESS_ENABLED = enabled


def _progress(message: str) -> None:
    """把浏览进度写到 stderr：既不干扰 stdout 的 JSON/文本结果，又能让调用方看到过程。"""
    if _PROGRESS_ENABLED:
        print(message, file=sys.stderr, flush=True)


def search_queries(
    queries: list[str],
    backends: tuple[str, ...] | None,
    limit: int,
    timeout: float,
    retries: int,
    lang: str,
    verbose: bool = False,
    proxy: str | None = None,
    mode: str | None = None,
) -> dict:
    payload = {"queries": []}
    for query in queries:
        chosen = backends or default_backends_for(query, proxy=proxy, mode=mode)
        shown = query if len(query) <= 60 else query[:60] + "…"
        _progress(f'🔍 正在浏览网页："{shown}"')
        results, errors, used, filtered = search_one(
            query, chosen, limit, timeout, retries, lang, verbose, proxy=proxy
        )
        if results:
            _progress(f'   ✓ 找到 {len(results)} 条结果，来源：{"+".join(used) or "?"}')
        else:
            _progress("   ✗ 未找到相关结果")
        payload["queries"].append(
            {
                "query": query,
                "backends_requested": list(chosen),
                "backends_used": used,
                "count": len(results),
                "results": [item.to_dict() for item in results],
                "filtered": filtered,
                "errors": errors,
            }
        )
    seen: set[str] = set()
    sources = []
    for entry in payload["queries"]:
        for item in entry["results"]:
            key = url_key(item["url"])
            if key in seen:
                continue
            seen.add(key)
            sources.append({"title": item["title"], "url": item["url"]})
    payload["sources"] = sources
    return payload


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------


def format_text(payload: dict) -> str:
    blocks: list[str] = []
    for entry in payload["queries"]:
        lines = [f"## {entry['query']}"]
        if entry["results"]:
            used = "+".join(entry["backends_used"]) or "?"
            lines.append(f"_{len(entry['results'])} 条结果，来源：{used}_")
            for item in entry["results"]:
                lines.append(f"{item['rank']}. {item['title']}")
                lines.append(f"   {item['url']}")
                if item["snippet"]:
                    lines.append(f"   {item['snippet']}")
                if item["published_at"]:
                    lines.append(f"   时间：{item['published_at']}")
        else:
            lines.append("_没有结果_")
            for error in entry["errors"]:
                lines.append(f"- {error}")
        if entry.get("filtered"):
            lines.append(f"_已丢弃 {entry['filtered']} 条与查询无关的条目_")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="websearch.py",
        description="免密钥网页搜索：DuckDuckGo / 必应 RSS / 360 / 百度，按出口与语言自动降级。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  websearch.py 今日科技新闻\n"
            "  websearch.py -n 12 'python asyncio timeout'\n"
            "  websearch.py --json 'query a' 'query b'\n"
            "  websearch.py -b s360 -n 20 'topic'\n"
            "  websearch.py --open-top 3 'python asyncio timeout'   # 搜完再打开前 3 个页面读正文\n"
            "  websearch.py --read https://docs.python.org/3/library/asyncio-task.html"
        ),
    )
    parser.add_argument("queries", nargs="*", help="一个或多个搜索词（只用 --read 时可省略）")
    parser.add_argument(
        "-n", "--max-results", type=int, default=DEFAULT_LIMIT,
        help=f"每个查询最多返回条数（默认 {DEFAULT_LIMIT}）",
    )
    parser.add_argument(
        "-b", "--backend", action="append", choices=BACKENDS,
        help="指定后端（可重复，按顺序尝试）；默认自动：境外出口 ddg-html 优先，境内按语言选自适应顺序",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="单请求超时秒数")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help="网络重试次数")
    parser.add_argument("--lang", default="zh-CN", help="必应市场区域，如 zh-CN / en-US")
    parser.add_argument(
        "--proxy", metavar="URL",
        help="给搜索请求走代理（如 socks5://127.0.0.1:7890 或 http://127.0.0.1:1080）。"
             "DSH 本体不受影响，仍保持直连。",
    )
    parser.add_argument(
        "--mode", metavar="MODE",
        choices=("domestic", "international"),
        help="强制指定搜索模式：domestic 用国内后端（必应/360/百度），international 用国际后端（DuckDuckGo）。"
             "未指定时自动探测：境内自适应，境外优先 DuckDuckGo。",
    )
    parser.add_argument(
        "--open-top", type=int, default=0, metavar="N",
        help="搜索后自动打开排名前 N 个结果并抓取正文（像真的点进去读网页）",
    )
    parser.add_argument(
        "--read", action="append", metavar="URL", default=None,
        help="直接打开指定网页并输出正文（可重复；与搜索同时使用时先搜后读）",
    )
    parser.add_argument(
        "--max-chars", type=int, default=DEFAULT_MAX_CHARS,
        help=f"单个网页正文输出上限（默认 {DEFAULT_MAX_CHARS} 字）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="把后端失败原因打到 stderr")
    parser.add_argument(
        "-q", "--quiet", action="store_true",
        help="不显示浏览进度（进度写到 stderr，默认开启，不影响 JSON/文本结果）",
    )
    args = parser.parse_args(argv)

    if args.max_results < 1:
        parser.error("--max-results 必须 >= 1")
    if args.open_top < 0:
        parser.error("--open-top 不能为负数")

    queries = list(dict.fromkeys(query.strip() for query in args.queries if query.strip()))
    read_urls = list(dict.fromkeys(url.strip() for url in (args.read or []) if url.strip()))
    if not queries and not read_urls:
        parser.error("至少需要一个搜索词，或用 --read/--open-top 指定要读的网页")

    set_progress(not args.quiet)
    backends = tuple(args.backend) if args.backend else None
    proxy = args.proxy or None
    mode = args.mode

    payload: dict = {"queries": []}
    if queries:
        payload = search_queries(
            queries,
            backends,
            args.max_results,
            args.timeout,
            args.retries,
            args.lang,
            args.verbose,
            proxy=proxy,
            mode=mode,
        )
    payload["tool"] = "websearch"
    payload["backends"] = list(backends) if backends else list(BACKENDS)

    # --open-top：把前 N 条结果真的打开，抓正文
    documents: list[Document] = []
    if args.open_top:
        targets: list[str] = []
        seen_targets: set[str] = set()
        for entry in payload["queries"]:
            for item in entry["results"]:
                key = url_key(item["url"])
                if key in seen_targets:
                    continue
                seen_targets.add(key)
                targets.append(item["url"])
                if len(targets) >= args.open_top:
                    break
            if len(targets) >= args.open_top:
                break
        for url in targets:
            _progress(f"📄 正在打开 {url}")
            try:
                doc = read_page(
                    url, timeout=args.timeout, retries=args.retries,
                    proxy=proxy, max_chars=args.max_chars,
                )
            except Exception as exc:
                _progress(f"   ✗ 读取失败：{exc}")
                payload.setdefault("read_errors", []).append({"url": url, "error": str(exc)})
                continue
            _progress(f"   ✓ 读到 {doc.char_count} 字：{doc.title[:50]}")
            documents.append(doc)

    # --read：直接指定要读的网页
    for url in read_urls:
        _progress(f"📄 正在打开 {url}")
        try:
            doc = read_page(
                url, timeout=args.timeout, retries=args.retries,
                proxy=proxy, max_chars=args.max_chars,
            )
        except Exception as exc:
            _progress(f"   ✗ 读取失败：{exc}")
            payload.setdefault("read_errors", []).append({"url": url, "error": str(exc)})
            continue
        _progress(f"   ✓ 读到 {doc.char_count} 字：{doc.title[:50]}")
        documents.append(doc)

    if documents:
        payload["pages"] = [doc.to_dict() for doc in documents]

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        parts: list[str] = []
        if queries:
            parts.append(format_text(payload))
        if documents:
            parts.append("## 网页正文\n" + format_documents_text(documents))
        if not parts:
            parts.append("_没有读取到任何内容_")
        print("\n\n".join(parts))

    total = sum(entry["count"] for entry in payload["queries"])
    if documents:
        return 0 if (total or not queries) else 3
    if queries:
        if total:
            failed = sum(1 for entry in payload["queries"] if not entry["results"])
            return 3 if failed else 0
        return 4
    return 4


if __name__ == "__main__":
    sys.exit(main())
