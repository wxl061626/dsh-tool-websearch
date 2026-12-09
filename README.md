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

## 依赖

- 一个带 `dsh-mcp-client` 的 DeepSeek Harness 安装
- 后端命令行脚本 `websearch.py`（零第三方依赖，Python 3.10+），随项目一起分发或自行放置

`websearch.py` 已随仓库放在 `backend/`。脚本路径写在 `lib/server.cjs` 顶部，默认指向本机安装位置：

```js
const PYTHON = '/usr/bin/python3';
const SCRIPT = '/root/deepseek工作区/tools/websearch.py';
const CWD = '/root/deepseek工作区/tools';
```

装在别处时改这三行即可（或用环境变量覆盖，见下）。

### 可选环境变量

| 变量 | 作用 |
|---|---|
| `WEBSEARCH_PYTHON` | 覆盖 Python 可执行文件路径 |
| `WEBSEARCH_SCRIPT` | 覆盖 `websearch.py` 路径 |

## 安装

```bash
# 1. 放进任意目录
git clone https://github.com/<你的用户名>/dsh-tool-websearch /root/dsha-tool-websearch

# 2. 链接共享依赖（指向 DSH 自带的 node_modules）
ln -sfn /usr/local/lib/node_modules/@deepseek-ai/dsh/node_modules /root/dsha-tool-websearch/node_modules

# 3. 注册进 profile（$DSH_HOME/profiles/<name>/package.json）
```

在 profile 的 `package.json` 里加两处：

```json
{
  "dependencies": {
    "dsh-tool-websearch": "link:/root/dsha-tool-websearch"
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

## 卸载

从 profile 的 `dependencies` 与 `bundles` 里删掉 `dsh-tool-websearch`，再执行一次 `dsh plugin --profile <name> install`。

## 结构

```
dsha-tool-websearch/
├── package.json          # dsh.bundle.patch 指向 cordis.patch.yml
├── cordis.patch.yml      # 把插件插入 profile 组合树
├── LICENSE
└── lib/
    ├── index.js          # 插件入口：用 dsh-mcp-client 起一个 stdio MCP 服务
    └── server.cjs        # MCP 服务实现：定义工具、调用 websearch.py、转发进度
```

## 许可

MIT
