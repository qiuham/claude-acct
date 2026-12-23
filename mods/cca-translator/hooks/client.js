// 翻译服务客户端。插件只知道一个简单的 HTTP JSON 契约，不读取 cca 的文件或环境。

const DEFAULT_ENDPOINT = 'http://127.0.0.1:18765/translate'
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
  return {
    enabled: asBool(options.enabled, true),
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

/**
 * 调用翻译服务：
 *   POST <endpoint> { text, target, purpose } -> { text }
 * 服务实现方负责持有 DeepSeek key、选择模型和出网代理。
 */
export async function translateText($, cfg, { text, target, purpose }) {
  const init = {
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify({ text, target, purpose }),
    timeoutMs: cfg.timeoutMs,
  }
  if (cfg.socketPath) init.socketPath = cfg.socketPath
  const res = await $.http.fetch(cfg.endpoint, init)
  if (!res || !res.ok) throw new Error(`translator HTTP ${res?.status ?? '?'}`)
  let data
  try {
    data = JSON.parse(res.text)
  } catch {
    throw new Error('translator returned invalid JSON')
  }
  if (!data || typeof data.text !== 'string' || !data.text.trim()) {
    throw new Error('translator returned empty text')
  }
  return data.text
}
