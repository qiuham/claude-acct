// 翻译客户端。默认每次通过一次性子进程调用插件自带的 bridge 脚本，不需要常驻服务；
// 也支持连接兼容的 HTTP JSON 服务。插件只知道文本协议，不读取 cca 的文件或环境。

const DEFAULT_ENDPOINT = 'http://127.0.0.1:18765/translate'
const DEFAULT_TRANSPORT = 'command'
const DEFAULT_TIMEOUT_MS = 20_000
const MIN_TIMEOUT_MS = 1_000
const MAX_TIMEOUT_MS = 60_000

function asBool(value, fallback) {
  if (value === true || value === 'true') return true
  if (value === false || value === 'false') return false
  return fallback
}

function asString(value, fallback) {
  if (typeof value !== 'string') return fallback
  const text = value.trim()
  return text || fallback
}

export function normalizeConfig(options = {}) {
  const timeout = Number.parseInt(String(options.timeout_ms ?? DEFAULT_TIMEOUT_MS), 10)
  const timeoutMs = Number.isFinite(timeout)
    ? Math.min(MAX_TIMEOUT_MS, Math.max(MIN_TIMEOUT_MS, timeout))
    : DEFAULT_TIMEOUT_MS
  const transport = asString(options.transport, DEFAULT_TRANSPORT)
  return {
    enabled: asBool(options.enabled, true),
    transport: transport === 'http' ? 'http' : 'command',
    keyFile: asString(options.key_file, ''),
    translateInput: asBool(options.translate_input, true),
    translateOutput: asBool(options.translate_output, true),
    translateHistory: asBool(options.translate_history, false),
    endpoint: asString(options.endpoint, DEFAULT_ENDPOINT),
    socketPath: asString(options.socket_path, ''),
    displayLanguage: asString(options.display_language, 'zh-Hans'),
    protectedCjk: ['allow', 'warn', 'block'].includes(asString(options.protected_cjk, 'warn'))
      ? asString(options.protected_cjk, 'warn') : 'warn',
    timeoutMs,
  }
}

function parseTranslation(stdout) {
  let data
  try {
    data = JSON.parse(stdout)
  } catch {
    throw new Error('translator returned invalid JSON')
  }
  if (!data || typeof data.text !== 'string' || !data.text.trim()) {
    throw new Error('translator returned empty text')
  }
  return data.text
}

async function translateViaCommand($, cfg, { text, target, purpose }) {
  const script = `${$.plugin.root}/bridge/translator_bridge.py`
  const argv = ['python3', script, '--once']
  if (cfg.keyFile) argv.push('--key-file', cfg.keyFile)
  const out = await $.process.run(argv, {
    stdin: JSON.stringify({ text, target, purpose }),
    timeoutMs: cfg.timeoutMs,
  })
  if (!out || out.exitCode !== 0) {
    throw new Error(`translator command failed (${out?.exitCode ?? '?'})`)
  }
  return parseTranslation(out.stdout)
}

async function translateViaHttp($, cfg, { text, target, purpose }) {
  const init = {
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify({ text, target, purpose }),
    timeoutMs: cfg.timeoutMs,
  }
  if (cfg.socketPath) init.socketPath = cfg.socketPath
  const res = await $.http.fetch(cfg.endpoint, init)
  if (!res || !res.ok) throw new Error(`translator HTTP ${res?.status ?? '?'}`)
  return parseTranslation(res.text)
}

/**
 * 调用翻译：
 *   默认 command：一次性运行打包的 bridge 脚本，stdin/stdout 传 JSON，不常驻；
 *   transport=http：POST <endpoint> { text, target, purpose } -> { text }
 * 服务/脚本实现方负责持有 DeepSeek key、选择模型和出网代理。
 */
export async function translateText($, cfg, payload) {
  if (cfg.transport === 'http') return translateViaHttp($, cfg, payload)
  return translateViaCommand($, cfg, payload)
}
