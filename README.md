# dsh-tool-websearch

把免密钥网页搜索 / 网页正文读取接入 [DeepSeek Harness](https://github.com/deepseek-ai/dsh) 的原生工具。
不需要任何 API key，不消耗模型调用。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `mcp__websearch__search` | 搜网页，返回标题 / URL / 摘要 |
| `mcp__websearch__read` | 打开一个 URL，抓正文并转成 Markdown |
| `mcp__websearch__browse` | 搜索后自动打开排名前 N 个结果读正文 |

搜索后端按出口位置和查询语言自动降级：境内走必应 RSS / 360 / 百度，境外或给 `proxy` 时优先 DuckDuckGo。
进度（正在访问哪个引擎、正在打开哪个页面）通过 MCP `notifications/progress` 实时推给前端。

## 安装

仓库自带后端脚本（`backend/websearch.py`），**装到哪个目录都能直接用**，不需要改代码。

```bash
# 1. 克隆到任意位置，例如 ~/dsh-tool-websearch
git clone https://github.com/wxl061626/dsh-tool-websearch.git ~/dsh-tool-websearch

# 2. 链接共享依赖，指向 DSH 自带的 node_modules（路径按你的安装位置调整）
ln -sfn "$(dirname "$(dirname "$(readlink -f "$(command -v dsh)")")")/node_modules" \
        ~/dsh-tool-websearch/node_modules

# 3. 注册进 profile，见下
```

### 注册进 profile

编辑 `$DSH_HOME/profiles/<name>/package.json`，加两处（`link:` 后面换成你实际的克隆路径）：

```json
{
  "dependencies": {
    "dsh-tool-websearch": "link:/home/你的用户名/dsh-tool-websearch"
  },
  "dsh": {
    "profile": {
      "bundles": ["...", "dsh-tool-websearch"]
    }
  }
}
```

然后：

```bash
dsh plugin --profile <name> install
dsh --profile <name> --dump-config | grep websearch   # 应看到 - id: tool-websearch
```

重启 DSH App 后，工具会出现在工具列表里。

## 依赖

- 一个带 `dsh-mcp-client` 的 DeepSeek Harness 安装
- Python 3.10+（后端 `websearch.py` 只用标准库，无需 pip 安装任何东西）

### 可选环境变量

一般不用设置。只有把 `websearch.py` 挪到仓库外面时才需要：

| 变量 | 作用 |
|---|---|
| `WEBSEARCH_PYTHON` | 覆盖 Python 可执行文件路径，默认 `/usr/bin/python3` |
| `WEBSEARCH_SCRIPT` | 覆盖 `websearch.py` 路径，默认用仓库内的 `backend/websearch.py` |

脚本查找顺序：`WEBSEARCH_SCRIPT` → 同包 `backend/websearch.py` → 向上查找 `tools/websearch.py`。

## 直接用命令行

`backend/websearch.py` 也可以脱离插件单独跑：

```bash
python3 backend/websearch.py "查询词"              # 搜索
python3 backend/websearch.py --open-top 3 "查询词" # 搜完打开前 3 页
python3 backend/websearch.py --read https://example.com   # 直接读网页
python3 backend/websearch.py --json "查询词"       # 结构化输出
```

完整参数见 [backend/README.md](backend/README.md)。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

全程离线，基于 `tests/fixtures/` 里保存的真实页面样本。

## 卸载

从 profile 的 `dependencies` 与 `bundles` 里删掉 `dsh-tool-websearch`，再执行一次 `dsh plugin --profile <name> install`。

## 结构

```
dsh-tool-websearch/
├── package.json          # dsh.bundle.patch 指向 cordis.patch.yml
├── cordis.patch.yml      # 把插件插入 profile 组合树
├── LICENSE
├── backend/
│   ├── websearch.py      # 搜索 + 网页正文抽取，零第三方依赖
│   └── README.md
├── lib/
│   ├── index.js          # 插件入口：用 dsh-mcp-client 起一个 stdio MCP 服务
│   └── server.cjs        # MCP 服务实现：定义工具、调用 websearch.py、转发进度
└── tests/                # 离线单测与页面样本
```

## 许可

MIT
