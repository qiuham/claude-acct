// 翻译客户端：固定一次性 command bridge，stdin/stdout JSON，不经过常驻服务。
// proxy 放在 stdin JSON 中，不进入 argv/进程列表。

const DEFAULT_TIMEOUT_MS = 20_000
const BRIDGE_TIMEOUT_S = 18

export class TranslateError extends Error {
  constructor(code, status = 0) {
    super(String(code || 'unknown'))
    this.name = 'TranslateError'
    this.code = String(code || 'unknown')
    this.status = Number(status) || 0
  }
}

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
  return {
    enabled: asBool(options.enabled, true),
    keyFile: asString(options.key_file, ''),
    proxy: asString(options.proxy, ''),
  }
}

function bridgeProxy(value) {
  const raw = String(value || '').trim()
  if (!raw) return 'inherit'
  const low = raw.toLowerCase()
  if (low === 'none' || low === 'off' || low === 'direct') return 'none'
  return raw
}

export function errorMessage(code, status, purpose) {
  const prefix = purpose === 'prompt' ? '翻译失败' : '回复翻译失败'
  const reason = {
    timeout: '超时',
    proxy: '代理不可达',
    network: '网络错误',
    auth: '认证失败',
    rate_limit: '请求过于频繁',
    http_status: status ? `HTTP ${status}` : '服务异常',
    bad_response: '返回内容格式错误',
    truncated: '返回内容被截断',
    key_error: '缺少 DeepSeek key',
    input_too_long: '文本过长',
    validation: '译文校验失败',
    command: '翻译进程失败',
  }[code] || '翻译服务不可用'
  return `${prefix}（${reason}）`
}

function parseBridgeError(stderr) {
  const lines = String(stderr || '').trim().split(/\r?\n/).filter(Boolean)
  for (let i = lines.length - 1; i >= 0; i--) {
    try {
      const data = JSON.parse(lines[i])
      if (data && typeof data.code === 'string') {
        return new TranslateError(data.code, data.status || 0)
      }
    } catch {
      // 继续向前找
    }
  }
  return new TranslateError('command', 0)
}

function parseResponse(stdout) {
  let data
  try {
    data = JSON.parse(stdout)
  } catch {
    throw new TranslateError('bad_response', 0)
  }
  if (!data || typeof data !== 'object') throw new TranslateError('bad_response', 0)
  if (Array.isArray(data.segments)) {
    if (data.protocol !== 1) throw new TranslateError('bad_response', 0)
    for (const seg of data.segments) {
      if (!seg || typeof seg.id !== 'string' || typeof seg.text !== 'string' || !seg.text.trim()) {
        throw new TranslateError('bad_response', 0)
      }
    }
    return data.segments
  }
  if (typeof data.text === 'string' && data.text.trim()) {
    return [{ id: '', text: data.text }]
  }
  throw new TranslateError('bad_response', 0)
}

export async function translateSegments($, cfg, { segments, target, purpose, timeoutMs, context, instructions }) {
  const remaining = Number.isFinite(timeoutMs) ? Math.max(0, timeoutMs) : DEFAULT_TIMEOUT_MS
  if (remaining < 1200) throw new TranslateError('timeout', 0)
  const processTimeout = Math.min(DEFAULT_TIMEOUT_MS, Math.max(1200, Math.floor(remaining)))
  const bridgeTimeoutS = Math.max(1, Math.min(BRIDGE_TIMEOUT_S, Math.floor((processTimeout - 900) / 1000)))
  const script = `${$.plugin.root}/bridge/translator_bridge.py`
  const argv = ['python3', script, '--once']
  if (cfg.keyFile) argv.push('--key-file', cfg.keyFile)
  argv.push('--timeout', String(bridgeTimeoutS))
  const hasRepair = Array.isArray(segments) && segments.some(seg => seg && seg.previousOutput !== undefined)
  const request = {
    protocol: 1,
    target,
    purpose,
    proxy: bridgeProxy(cfg.proxy),
    segments,
  }
  if (!hasRepair && Array.isArray(context) && context.length) request.context = context
  if (!hasRepair && typeof instructions === 'string' && instructions.trim()) request.instructions = instructions
  let out
  try {
    out = await $.process.run(argv, {
      stdin: JSON.stringify(request),
      timeoutMs: processTimeout,
    })
  } catch (err) {
    const text = String(err?.message || '')
    if (/timeout|timed out/i.test(text)) throw new TranslateError('timeout', 0)
    throw new TranslateError('command', 0)
  }
  if (!out || out.exitCode !== 0) {
    throw parseBridgeError(out?.stderr)
  }
  const got = parseResponse(out.stdout)
  if (got.length !== segments.length) throw new TranslateError('bad_response', 0)
  const result = []
  for (let i = 0; i < segments.length; i++) {
    if (got[i].id !== segments[i].id) throw new TranslateError('bad_response', 0)
    result.push({ id: segments[i].id, text: got[i].text })
  }
  return result
}
