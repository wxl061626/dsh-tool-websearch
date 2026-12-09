# websearch.py — 免密钥网页搜索

`tools/websearch.py` 是一个零依赖（仅 Python 3 标准库）、不需要任何 API key 的命令行搜索工具。
它直接抓取搜索引擎的结果页并解析成结构化条目，供脚本或 agent 用 bash 调用。

## 为什么不用内置的 `web_search`

内置搜索走 `@deepseek-ai/dsh-web-search-deepseek`，也就是 `api.deepseek.com/anthropic/v1/messages`
上的原生 `web_search` 工具，依赖 `DEEPSEEK_API_KEY` 计费。实测已经 402：

```
DeepSeek API error (HTTP 402): Insufficient Balance
```

而且它每次搜索要消耗一次模型轮次，结果固定最多 8 条、不能翻页。这个脚本是自己抓结果页，
不依赖账户余额，也不消耗模型调用。

## 后端

| 后端 | 说明 | 实测 |
|---|---|---|
| `bing-rss` | `cn.bing.com/search?format=rss`，结构化 XML，最快，约 10 条上限 | 中文好，1.0–1.5s；英文常只给官网首页 |
| `s360` | `www.so.com/s?q=…&pn=…`，真实地址在 `data-mdurl`，省掉解跳转 | 英文技术查询最准，支持翻页 |
| `baidu` | `m.baidu.com/s?word=…`，中文语料兜底，真实地址在 `data-log` 的 `mu` | 可用，噪音较多 |
| `ddg-html` | `html.duckduckgo.com/html/?q=…`，DuckDuckGo HTML，支持翻页 | 境外出口下唯一稳定的免密钥源 |

默认顺序同时看“出口位置”和“查询语言”（`default_backends_for()`）：

- 境外出口（VPN/代理）：`ddg-html → bing-rss → s360 → baidu`
- 境内出口、含中文：`bing-rss → s360 → baidu`
- 境内出口、纯英文/混合：`s360 → bing-rss → baidu`

出口用 `https://www.google.com/generate_204` 探测，结果缓存 10 分钟；若你给 `--proxy`，则直接认定为境外出口，优先走 `ddg-html`。

前面的后端失败、被限流、没有相关结果时自动降级，跨后端按归一化 URL 去重。
用 `-b` 显式指定则完全按你给的顺序，不再自适应。

**刻意没有采用必应网页版结果页**（`cn.bing.com/search?q=…`）：在本机出口 IP 上必应会返回
“标题正确、内容完全不相关”的反爬推荐页（例如搜 `python asyncio timeout` 却返回抖音、百度翻译），
这种假结果比没有结果更危险，所以必应只走 RSS 通道。

## 用法

```bash
cd /root/deepseek工作区/tools

./websearch.py "今日科技新闻"                       # 默认 15 条
./websearch.py -n 30 "python asyncio timeout"       # 每个查询最多 30 条
./websearch.py --json "查询一" "查询二" | jq .       # 机器可读，多查询
./websearch.py -b s360 -n 20 "某主题"                # 只用一个后端
./websearch.py -b baidu -b s360 "某主题"             # 指定降级顺序
./websearch.py -v "某主题"                           # 后端失败原因打到 stderr
./websearch.py --proxy socks5://127.0.0.1:7890 "kubernetes eviction"  # 搜索走代理，DSH 本体不受影响
./websearch.py --proxy http://127.0.0.1:1080 --json "python asyncio"
./websearch.py --open-top 3 "python asyncio timeout"          # 搜完打开前 3 个页面读正文
./websearch.py --read https://example.com/post                # 直接读一个网址
```

### 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `queries` | 必填（或用 `--read`） | 一个或多个查询词 |
| `-n, --max-results` | 15 | 每个查询的上限（按后端能力截断） |
| `-b, --backend` | 按出口与语言自适应 | `bing-rss` / `s360` / `baidu` / `ddg-html`，可重复以指定顺序 |
| `--json` | 关 | 输出 JSON 而非文本 |
| `--timeout` | 15 | 单次请求超时（秒） |
| `--retries` | 2 | 网络重试次数（429/5xx 才重试） |
| `--lang` | `zh-CN` | 必应市场区域，如 `en-US` |
| `--proxy` | 无 | 搜索请求走代理（如 `socks5://host:port` 或 `http://host:port`）；未给则走直连 |
| `--open-top N` | 0 | 搜完自动打开排名前 N 条结果并抓正文 |
| `--read URL` | 无 | 直接打开指定网页读正文，可重复；可与搜索词同时用 |
| `--max-chars` | 20000 | 单个网页正文输出上限（字） |
| `-q, --quiet` | 关 | 不显示浏览进度（进度写到 stderr，默认开启） |
| `-v, --verbose` | 关 | 打印后端失败原因 |

### 退出码

| 码 | 含义 |
|---|---|
| 0 | 至少一个查询拿到结果，或成功读到网页 |
| 2 | 用法错误（argparse） |
| 3 | 部分查询没有结果 |
| 4 | 所有查询/后端都没结果，且没读到任何网页 |

## 输出

文本模式：

```
## 今日科技新闻
_5 条结果，来源：bing-rss+s360_
1. 今日十大科技新闻 - 今日头条
   https://www.toutiao.com/article/7656640211637879330/
   6月27日，OpenAI正式推出GPT-5.6有限预览版……
   时间：周二, 08 12月 2026 23:44:00 GMT
```

JSON 模式：

```json
{
  "tool": "websearch",
  "backends": ["bing-rss", "s360", "baidu"],
  "queries": [
    {
      "query": "…",
      "backends_used": ["bing-rss"],
      "count": 3,
      "results": [
        {"rank": 1, "title": "…", "url": "…", "snippet": "…",
         "published_at": "…", "backend": "bing-rss"}
      ],
      "filtered": 1,
      "errors": []
    }
  ],
  "sources": [{"title": "…", "url": "…"}],
  "pages": [
    {"title": "…", "url": "…", "chars": 37396, "truncated": true, "text": "Markdown 正文…"}
  ],
  "read_errors": [{"url": "…", "error": "HTTP 403 …"}]
}
```

`pages` 只在用了 `--open-top` / `--read` 时出现；`read_errors` 只在有页面读取失败时出现。

## 相关性过滤

后端在“查不到东西”时常常不报错，而是塞一堆兜底推荐（实测：乱码查询 `zxqvw qqkjv 39817`
会返回“香青兰”百科）。因此拿到结果后会做一次相关性检查：查询词（中文按二元组、英文按词）
在标题/摘要/URL 里的命中率低于 30% 的条目直接丢弃，`filtered` 记录丢弃数量；
某个后端被全部丢弃时继续降级，最终仍然没有结果就报错，而不是把垃圾结果交给你。

代价：极少数只靠同义词命中的真实结果会被误杀。需要宽松处理时用 `-b <后端>` 单独跑，
或直接调 `search_bing_rss()` 等函数绕过过滤。

## 浏览网页（像官方搜索接口那样"点进去读"）

搜索只给标题和摘要。要真正读页面内容，用这两个开关：

```bash
./websearch.py --open-top 3 "python asyncio timeout"      # 搜完自动打开前 3 条，附正文
./websearch.py --read https://docs.python.org/3/library/asyncio-task.html   # 直接读某个网址
./websearch.py --read https://a.com/x --read https://b.com/y --json         # 多个网址，JSON 输出
./websearch.py -n 10 --open-top 5 --max-chars 8000 "某主题"                  # 控制正文长度
```

- 抽取方式：优先 `<article>`/`<main>`，否则用 `<body>`；丢掉 script/style/nav/header/footer/aside、侧边栏、目录、页脚、评论、广告等噪音块，输出轻量 Markdown（标题、列表、代码块保留）。
- 非 HTML（纯文本、JSON）原样返回。
- 正文默认上限 20000 字，`--max-chars` 可调；JSON 里每页带 `chars` 和 `truncated` 字段。
- 读取失败不会中断整体流程，错误记在 `read_errors` 里。

文本输出示例：

```
📄 正在打开 https://docs.python.org/3/library/asyncio-task.html
   ✓ 读到 37396 字：Coroutines and tasks — Python 3.15.3 documentation

## 网页正文
# Coroutines and tasks — Python 3.15.3 documentation
<https://docs.python.org/3/library/asyncio-task.html>
_正文 37396 字（已截断）_

This section outlines high-level asyncio APIs to work with coroutines
and Tasks.
```

## 浏览过程可见

搜索过程会像官方搜索工具一样逐步回报状态，全部写到 **stderr**，因此 `--json` 的 stdout 依然干净可解析：

```
🔍 正在浏览网页："python asyncio timeout"
   → 正在访问 360 搜索 …
     ✓ 抓到 10 条，相关 3 条
   → 正在访问 必应 RSS …
     ✓ 抓到 2 条，相关 2 条
   ✓ 找到 5 条结果，来源：s360+bing-rss
```

后端不可用、抓到的全是无关条目时也会明说。要静默（脚本里只取结果）加 `-q`。
agent 调用时把 stderr 一并显示，用户就能实时看到“正在访问哪个搜索引擎、抓了几条”。

## 测试

```bash
cd /root/deepseek工作区/tools
python3 -m unittest discover -s tests -v
```

`tests/fixtures/` 里保存了三个后端的真实页面（`bing_rss.xml`、`s360.html`、`baidu_m.html`），
单测全程离线，不依赖网络。页面改版导致解析失效时，更新对应夹具并跑测试即可定位。

## 已知限制

- 抓 HTML 的结果结构随时可能变，夹具是“回归基线”，不是契约。
- 高频调用可能被限流；批量搜索建议在调用之间自行 `sleep`（内置翻页已留 0.3s 间隔）。
- 正文抽取是启发式的：单页应用、强反爬站点可能拿到空壳或登录页；这类页面请换 `--read` 单独试，
  失败会记在 `read_errors` 里，不会中断搜索。
- 百度后端偶尔混入百科、百家号等自家内容，已过滤推荐位，但内容质量仍不如前两个后端。
