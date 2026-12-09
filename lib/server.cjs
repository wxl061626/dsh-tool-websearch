'use strict';
// 免密钥网页搜索 / 网页正文读取的 MCP 工具端：把 websearch.py 包成原生工具。
const { spawn } = require('node:child_process');
const { existsSync } = require('node:fs');
const { dirname, join, resolve } = require('node:path');

/**
 * 解析 websearch.py 的位置，按优先级：
 *   1. 环境变量 WEBSEARCH_SCRIPT（显式覆盖）
 *   2. 同包内的 backend/websearch.py（随仓库分发，装机即用）
 *   3. 从插件目录向上查找 tools/websearch.py（兼容源码目录布局）
 * 都找不到时停在候选路径上，调用时报错并给出明确提示。
 */
function resolveScript() {
  if (process.env.WEBSEARCH_SCRIPT) return resolve(process.env.WEBSEARCH_SCRIPT);
  const root = resolve(__dirname, '..');
  const bundled = join(root, 'backend', 'websearch.py');
  if (existsSync(bundled)) return bundled;
  let dir = root;
  for (let depth = 0; depth < 5; depth += 1) {
    const candidate = join(dir, 'tools', 'websearch.py');
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return bundled;
}

const PYTHON = process.env.WEBSEARCH_PYTHON || '/usr/bin/python3';
const SCRIPT = resolveScript();
const CWD = dirname(SCRIPT);

const definitions = [
  {
    name: 'search',
    description:
      '用免密钥搜索引擎搜网页（DuckDuckGo / 必应 RSS / 360 / 百度，按出口自动降级），返回标题、URL、摘要。需要看页面内容时再调用 read。',
    properties: {
      query: { type: 'string', description: '搜索词，中文或英文均可' },
      limit: { type: 'integer', minimum: 1, maximum: 50, description: '返回条数，默认 15' },
      proxy: { type: 'string', description: '可选，搜索请求走代理，如 socks5://127.0.0.1:7890' },
      mode: { type: 'string', enum: ['domestic', 'international'], description: '搜索模式：domestic 强制国内后端，international 强制国际后端（DuckDuckGo），不指定时自动探测' },
    },
    required: ['query'],
  },
  {
    name: 'read',
    description:
      '打开一个网页并读取正文（HTML 转 Markdown，去掉导航/页脚/广告）。返回标题、URL 和正文。',
    properties: {
      url: { type: 'string', description: '要打开的网页 URL' },
      max_chars: { type: 'integer', minimum: 500, maximum: 100000, description: '正文上限字数，默认 20000' },
      proxy: { type: 'string', description: '可选，请求走代理' },
    },
    required: ['url'],
  },
  {
    name: 'browse',
    description:
      '先搜索，再自动打开排名前 N 个结果读取正文，一次性返回搜索结果和页面正文。适合需要基于网页内容回答的场景。',
    properties: {
      query: { type: 'string', description: '搜索词' },
      open_top: { type: 'integer', minimum: 1, maximum: 10, description: '打开前几个结果，默认 2' },
      limit: { type: 'integer', minimum: 1, maximum: 50, description: '搜索结果条数，默认 15' },
      max_chars: { type: 'integer', minimum: 500, maximum: 100000, description: '单页正文上限字数，默认 20000' },
      proxy: { type: 'string', description: '可选，请求走代理' },
      mode: { type: 'string', enum: ['domestic', 'international'], description: '搜索模式：domestic 强制国内后端，international 强制国际后端（DuckDuckGo），不指定时自动探测' },
    },
    required: ['query'],
  },
];

const tools = definitions.map((definition) => ({
  name: definition.name,
  description: definition.description,
  inputSchema: {
    type: 'object',
    properties: definition.properties,
    required: definition.required,
    additionalProperties: false,
  },
}));

function bad(message) {
  return Object.assign(new Error(message), { code: 'INVALID_ARGUMENTS' });
}

function buildArgs(name, args) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw bad('arguments 必须是对象');
  const definition = definitions.find((item) => item.name === name);
  if (!definition) throw bad(`未知工具：${name}`);
  for (const key of Object.keys(args)) {
    if (!Object.hasOwn(definition.properties, key)) throw bad(`未知参数：${key}`);
  }
  for (const key of definition.required) {
    if (args[key] === undefined || args[key] === null || args[key] === '') {
      throw bad(`缺少参数：${key}`);
    }
  }
  const common = ['--json', '--timeout', '12', '--retries', '1'];
  if (typeof args.proxy === 'string' && args.proxy.trim()) common.push('--proxy', args.proxy.trim());
  if (typeof args.mode === 'string' && args.mode.trim()) common.push('--mode', args.mode.trim());
  if (name === 'search') {
    const limit = Number.isInteger(args.limit) ? args.limit : 15;
    return [...common, '-n', String(limit), '--', String(args.query)];
  }
  if (name === 'read') {
    const maxChars = Number.isInteger(args.max_chars) ? args.max_chars : 20000;
    return [...common, '--read', String(args.url), '--max-chars', String(maxChars)];
  }
  const limit = Number.isInteger(args.limit) ? args.limit : 15;
  const openTop = Number.isInteger(args.open_top) ? args.open_top : 2;
  const maxChars = Number.isInteger(args.max_chars) ? args.max_chars : 20000;
  return [
    ...common,
    '-n', String(limit),
    '--open-top', String(openTop),
    '--max-chars', String(maxChars),
    '--',
    String(args.query),
  ];
}

function formatSearch(payload) {
  const lines = [];
  for (const entry of payload.queries || []) {
    const backends = (entry.backends_used || []).join('+') || '无';
    lines.push(`查询「${entry.query}」：${entry.count} 条结果，来源 ${backends}`);
    for (const item of entry.results || []) {
      lines.push(`${item.rank}. ${item.title}`);
      lines.push(`   ${item.url}`);
      if (item.snippet) lines.push(`   ${item.snippet}`);
      if (item.published_at) lines.push(`   时间：${item.published_at}`);
    }
    if (entry.filtered) lines.push(`（已丢弃 ${entry.filtered} 条与查询无关的条目）`);
    if (!(entry.results || []).length) {
      for (const error of entry.errors || []) lines.push(`失败：${error}`);
    }
  }
  return lines.join('\n');
}

function formatPages(payload) {
  return (payload.pages || [])
    .map((page) => `## ${page.title}\n<${page.url}>\n${page.text}`)
    .join('\n\n---\n\n');
}

function formatReadErrors(payload) {
  const errors = payload.read_errors || [];
  if (!errors.length) return '';
  return errors.map((item) => `读取失败 ${item.url}：${item.error}`).join('\n');
}

function run(args, onProgress, signal) {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON, [SCRIPT, ...args], {
      cwd: CWD,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    let settled = false;
    const abort = () => {
      if (!settled) child.kill('SIGKILL');
    };
    if (signal) signal.addEventListener('abort', abort, { once: true });
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => {
      stdout += chunk;
      if (stdout.length > 8_000_000) child.kill('SIGKILL');
    });
    child.stderr.setEncoding('utf8');
    let buffer = '';
    child.stderr.on('data', (chunk) => {
      stderr += chunk;
      if (stderr.length > 200_000) stderr = stderr.slice(-100_000);
      buffer += chunk;
      let index;
      while ((index = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, index).trim();
        buffer = buffer.slice(index + 1);
        if (line) onProgress(line);
      }
    });
    child.on('error', (error) => {
      settled = true;
      reject(new Error(`无法启动搜索脚本：${error.message}`));
    });
    child.on('close', (code) => {
      settled = true;
      if (signal) signal.removeEventListener('abort', abort);
      if (signal && signal.aborted) {
        reject(new Error('已取消'));
        return;
      }
      if (buffer.trim()) onProgress(buffer.trim());
      resolve({ code, stdout, stderr });
    });
  });
}

async function call(name, args, context) {
  const argv = buildArgs(name, args);
  const { code, stdout, stderr } = await run(argv, context.onProgress, context.signal);
  let payload;
  try {
    payload = JSON.parse(stdout);
  } catch {
    const detail = (stderr || stdout || '').trim().slice(-2000);
    return {
      content: [{ type: 'text', text: `搜索脚本没有返回可解析的结果（exit ${code}）。\n${detail}` }],
      isError: true,
    };
  }
  const parts = [];
  if ((payload.queries || []).length) parts.push(formatSearch(payload));
  const pages = formatPages(payload);
  if (pages) parts.push(pages);
  const readErrors = formatReadErrors(payload);
  if (readErrors) parts.push(readErrors);
  const text = parts.filter(Boolean).join('\n\n---\n\n') || '没有找到任何结果。';
  const failed = code !== 0 && !pages && !(payload.queries || []).some((entry) => entry.count);
  return { content: [{ type: 'text', text }], isError: failed };
}

function start() {
  const active = new Map();
  const cancelled = new Set();
  let buffer = '';
  let queue = Promise.resolve();
  let ended = false;
  let pending = 0;

  const send = (message) => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');

  async function receive(message) {
    const { id, method, params = {} } = message;
    if (method === 'notifications/cancelled') {
      if (active.has(params.requestId)) active.get(params.requestId).abort();
      else cancelled.add(params.requestId);
      return;
    }
    if (id === undefined) return;
    if (ended || cancelled.delete(id)) {
      send({ id, error: { code: -32800, message: 'Request cancelled' } });
      return;
    }
    try {
      let result;
      if (method === 'initialize') {
        result = {
          protocolVersion: params.protocolVersion || '2025-03-26',
          capabilities: { tools: { listChanged: false } },
          serverInfo: { name: 'DSH Websearch', version: '0.1.0' },
          instructions:
            '免密钥网页搜索工具。search 只返回标题/URL/摘要；需要页面内容时调用 read 打开具体 URL，或直接用 browse 一次性搜索并读取前 N 个页面正文。',
        };
      } else if (method === 'ping') {
        result = {};
      } else if (method === 'tools/list') {
        result = { tools };
      } else if (method === 'tools/call') {
        const controller = new AbortController();
        active.set(id, controller);
        const progressToken = params._meta && params._meta.progressToken;
        let step = 0;
        const onProgress = (line) => {
          if (progressToken === undefined) return;
          step += 1;
          send({
            method: 'notifications/progress',
            params: { progressToken, progress: step, message: line },
          });
        };
        try {
          result = await call(params.name, params.arguments || {}, {
            onProgress,
            signal: controller.signal,
          });
        } finally {
          active.delete(id);
        }
      } else {
        send({ id, error: { code: -32601, message: 'Method not found' } });
        return;
      }
      send({ id, result });
    } catch (error) {
      send({
        id,
        result: {
          content: [{ type: 'text', text: `网页搜索不可用：${error.message || 'UNKNOWN'}` }],
          isError: true,
        },
      });
    }
  }

  process.stdin.setEncoding('utf8');
  process.stdin.on('data', (chunk) => {
    buffer += chunk;
    if (buffer.length > 1024 * 1024) process.exit(1);
    let end;
    while ((end = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, end);
      buffer = buffer.slice(end + 1);
      if (!line.trim()) continue;
      let value;
      try {
        value = JSON.parse(line);
      } catch {
        send({ id: null, error: { code: -32700, message: 'Parse error' } });
        continue;
      }
      if (pending >= 8) {
        send({ id: value.id ?? null, error: { code: -32000, message: 'Request queue full' } });
        continue;
      }
      pending += 1;
      queue = queue.then(() => receive(value)).finally(() => { pending -= 1; });
    }
  });
  process.stdin.on('end', () => {
    ended = true;
    for (const controller of active.values()) controller.abort();
  });
  process.stdout.on('error', (error) => {
    if (error.code === 'EPIPE') process.exit(0);
  });
}

if (require.main === module) start();

module.exports = { definitions, tools, buildArgs, call };
