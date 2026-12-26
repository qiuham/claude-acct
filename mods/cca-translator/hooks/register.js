// cca-translator：中文输入先翻英文再提交；回复只在界面显示中文（display-only）。
// 身份用 session.append.uuid + ui.render.requestId；持久化用 $.store。

import {
  TranslateError,
  errorMessage,
  normalizeConfig,
  translateSegments,
} from './client.js'
import {
  buildTemplate,
  firstBlockRenderId,
  hashNorm,
  hasScriptCjk,
  normalizeForHash,
  normalizeFullwidth,
  restoreTemplate,
  splitTextSegments,
} from './text.js'

const INPUT_FAILED = '翻译失败或不可用，已阻止发送（输入没有发给 Claude）'
const INPUT_INVALID = '英文译文校验失败，已阻止发送（输入没有发给 Claude）'
const OUTPUT_FAILED = '回复翻译失败，显示英文原文'
const MAX_SEGMENT_CHARS = 2800
const PENDING_TTL_MS = 60_000
const SAVE_DEBOUNCE_MS = 200
const SAVE_MAX_INPUTS = 400
const SAVE_MAX_ROWS = 500
const SAVE_MAX_FALLBACK = 200
const SESSION_TTL_MS = 30 * 24 * 60 * 60 * 1000
const MAX_SESSION_BYTES = 512 * 1024
const STORE_TARGET_BYTES = 3_500_000
const TOTAL_TRANSLATION_BUDGET_MS = 20_000
const STREAM_SEGMENT_BUDGET_MS = 7000
const STREAM_STEP_BUDGET_MS = 15_000
const STREAM_MAX_CONSECUTIVE_FAILURES = 2
const STREAM_FIRST_MIN_SEGMENT_CHARS = 20
const STREAM_FOLLOWUP_MIN_SEGMENT_CHARS = 80
const STREAM_TRANSLATE_CONCURRENCY = 2
const RECAP_CONTEXT_MAX_CHARS = 600
const RECAP_CONTEXT_PROMPT_MAX_CHARS = 400
const TRANSLATOR_AGENTS_PATH = '.claude/translator/AGENTS.md'
const TRANSLATOR_INSTRUCTIONS_MAX_CHARS = 1200
const TRANSLATOR_FILE_READ_MAX_CHARS = 16000
const TRANSLATOR_FILE_READ_TIMEOUT_MS = 1200
const TRANSLATOR_ENV_TIMEOUT_MS = 500
const STREAM_MAX_MAPPINGS = 100
const STREAM_MAX_SEGMENT_CHARS = 600
const BTW_PANE_ID = 'cca-btw'
const BTW_MAX_HISTORY = 20
const BTW_TIMEOUT_MS = 120_000
const MAX_REPLY_ATTEMPTS = 2

class ProtectedCjkError extends Error {
  constructor(kinds) {
    super('protected content contains CJK')
    this.name = 'ProtectedCjkError'
    this.kinds = kinds
  }
}

function kindLabel(kinds) {
  const map = { fenced_code: '代码块', inline_code: '行内代码', url: 'URL', path: '路径' }
  const labels = [...new Set((kinds || []).map(k => map[k] || k))]
  return labels.join('、') || '受保护内容'
}

function isUserOrigin(origin, allowUnclassified = false) {
  if (!origin || typeof origin !== 'object') return allowUnclassified === true
  if (origin.kind === 'composer' || origin.kind === 'bridge') return true
  if (origin.kind === 'plugin') return origin.asUser === true
  if (allowUnclassified && origin.kind === 'unclassified') return true
  return false
}

function cancelTimer(timer) {
  if (timer && typeof timer.cancel === 'function') {
    try { timer.cancel() } catch { /* 已触发或宿主无取消 */ }
  }
}

function jsonBytesString(text) {
  try { return new TextEncoder().encode(String(text || '')).length } catch { return String(text || '').length * 3 }
}

function jsonBytes(value) {
  try { return jsonBytesString(JSON.stringify(value)) } catch { return 0 }
}

function isCommandLike(text) {
  const trimmed = String(text || '').trimStart()
  return trimmed.startsWith('/') || trimmed.startsWith('!')
}

function textBlocks(content) {
  if (typeof content === 'string') return [content]
  if (!Array.isArray(content)) return []
  const out = []
  for (const block of content) {
    if (typeof block === 'string') out.push(block)
    else if (block && block.type === 'text' && typeof block.text === 'string') out.push(block.text)
  }
  return out
}

function sanitizeRecapContextText(text, maxChars) {
  let value = String(text || '').replace(/\r\n?/g, '\n')
  value = value.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ')
  value = value.replace(/(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:\1[`~]*|(?![\s\S]))/g, ' ')
  value = value.replace(/(`+)(?:(?!\1)[^\n])*?\1/g, ' ')
  value = value.replace(/^(?: {4}|\t).*$/gm, ' ')
  value = value.replace(/\[\[CCA[^\]]*\]\]/gi, ' ')
  value = value.replace(/<\/?(?:SRC|CTX)(?:_[^>\n]{0,120}|[0-9A-Fa-f]{4,120})>/gi, ' ')
  if (/\[\[CCA|<\/?(?:SRC|CTX)(?:_|[0-9A-Fa-f]{4})/i.test(value)) return ''
  value = value.replace(/\s+/g, ' ').trim()
  if (maxChars > 0 && value.length > maxChars) value = value.slice(0, maxChars).trim()
  return value
}

function sanitizeInstructionsText(text) {
  let value = String(text || '').replace(/\r\n?/g, '\n')
  value = value.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ')
  value = value.replace(/\[\[CCA[^\]]*\]\]/gi, ' ')
  value = value.replace(/<\/?(?:SRC|CTX)(?:_[^>\n]{0,120}|[0-9A-Fa-f]{4,120})>/gi, ' ')
  value = value.replace(/\[\[CCA[^\n]*|<\/?(?:SRC|CTX)(?:_|[0-9A-Fa-f]{4})[^\n]*/gi, ' ')
  value = value.split('\n').map(line => line.replace(/[ \t]+/g, ' ').trim()).join('\n')
  value = value.replace(/\n{3,}/g, '\n\n').trim()
  if (value.length > TRANSLATOR_INSTRUCTIONS_MAX_CHARS) value = value.slice(0, TRANSLATOR_INSTRUCTIONS_MAX_CHARS).trim()
  return value
}

async function readOptionalTextFile($, path) {
  try {
    const read = Promise.resolve().then(() => $.fs.read(path)).then(result => {
      const text = typeof result === 'string' ? result : (result && typeof result.text === 'string' ? result.text : '')
      return text.length > TRANSLATOR_FILE_READ_MAX_CHARS ? text.slice(0, TRANSLATOR_FILE_READ_MAX_CHARS) : text
    })
    let timer = null
    try {
      return await Promise.race([
        read,
        new Promise(resolve => {
          timer = $.clock.after(TRANSLATOR_FILE_READ_TIMEOUT_MS, () => resolve(''))
        }),
      ])
    } finally {
      cancelTimer(timer)
    }
  } catch {
    return ''
  }
}

function rememberRecapText(s, text) {
  if (!s) return ''
  const clean = sanitizeRecapContextText(text, RECAP_CONTEXT_MAX_CHARS)
  s.recentRecap = clean
  return clean
}

function recapContextFor(s, purpose, sourceText) {
  if (!s || !s.recentRecap) return undefined
  const maxChars = purpose === 'prompt' ? RECAP_CONTEXT_PROMPT_MAX_CHARS : RECAP_CONTEXT_MAX_CHARS
  const clean = sanitizeRecapContextText(s.recentRecap, maxChars)
  if (!clean) return undefined
  const sourceClean = sourceText ? sanitizeRecapContextText(sourceText, maxChars) : ''
  if (sourceClean && normalizeForHash(clean) === normalizeForHash(sourceClean)) return undefined
  return [clean]
}

function trimTrailingSlash(path) {
  return String(path || '').replace(/\/+$/, '')
}

async function withClockTimeout($, promise, ms, fallback) {
  let timer = null
  try {
    return await Promise.race([
      promise,
      new Promise(resolve => {
        timer = $.clock.after(ms, () => resolve(fallback))
      }),
    ])
  } catch {
    return fallback
  } finally {
    cancelTimer(timer)
  }
}

async function translatorAgentsPaths($) {
  const paths = []
  const add = (path) => {
    if (path && !paths.includes(path)) paths.push(path)
  }
  let homePromise
  let configPromise
  try { homePromise = $.env.get('HOME') } catch { homePromise = Promise.resolve('') }
  try { configPromise = $.env.get('CLAUDE_CONFIG_DIR') } catch { configPromise = Promise.resolve('') }
  const [home, configDir] = await Promise.all([
    withClockTimeout($, homePromise, TRANSLATOR_ENV_TIMEOUT_MS, ''),
    withClockTimeout($, configPromise, TRANSLATOR_ENV_TIMEOUT_MS, ''),
  ])
  if (home) add(trimTrailingSlash(home) + '/.claude/translator/AGENTS.md')
  if (configDir) add(trimTrailingSlash(configDir) + '/translator/AGENTS.md')
  add(TRANSLATOR_AGENTS_PATH)
  return paths
}

async function loadTranslationFileContext($) {
  const paths = await translatorAgentsPaths($)
  const raws = await Promise.all(paths.map(path => readOptionalTextFile($, path)))
  const parts = []
  for (const raw of raws) {
    const clean = sanitizeInstructionsText(raw)
    if (clean && !parts.includes(clean)) parts.push(clean)
  }
  // 预算优先留给更具体的层级（项目 > 账号 > 全局），避免全局文件占满后项目指令被截掉。
  const selected = []
  let used = 0
  for (let i = parts.length - 1; i >= 0; i--) {
    const sepCost = selected.length ? 2 : 0
    const room = TRANSLATOR_INSTRUCTIONS_MAX_CHARS - used - sepCost
    if (room <= 0) break
    let piece = parts[i]
    if (piece.length > room) piece = piece.slice(0, room).trim()
    if (!piece) continue
    selected.unshift(piece)
    used += piece.length + sepCost
  }
  const instructions = selected.join('\n\n').trim()
  return { instructions: instructions || undefined }
}

function emptySession(sid) {
  return {
    sid,
    loaded: false,
    loading: null,
    version: 0,
    inputs: new Map(),
    rows: new Map(),
    fallbackOutputs: new Map(),
    recentRecap: '',
    saveTimer: null,
    saving: Promise.resolve(),
    dirty: false,
    rev: 0,
    outputWarned: false,
  }
}

function sessionState(ctx, sid) {
  let s = ctx.sessions.get(sid)
  if (!s) {
    s = emptySession(sid)
    ctx.sessions.set(sid, s)
  }
  return s
}

function storeKey(sid) {
  return 'session:' + hashNorm(sid)
}

async function getSessionId($, fallback = '') {
  try {
    const sid = await $.session.id()
    if (typeof sid === 'string' && sid) return sid
  } catch {
    // 宿主没提供 session.id 时使用已记录的当前会话
  }
  return fallback || 'default'
}

function validStoreValue(value, sid, now = Date.now()) {
  if (!value || typeof value !== 'object') return null
  if (value.version !== 1 || value.hashAlgo !== 'sha256-norm-v1' || value.lang !== 'zh-Hans'
      || value.sessionId !== sid) return null
  if (typeof value.updatedAt === 'number' && value.updatedAt > 0 && now - value.updatedAt > SESSION_TTL_MS) {
    return null
  }
  return value
}

function normalizeInputRecord(record) {
  return {
    original: typeof record.original === 'string' ? record.original : '',
    translatedKeyHash: typeof record.translatedKeyHash === 'string' ? record.translatedKeyHash : '',
    passthrough: record.passthrough === true,
    ambiguous: record.ambiguous === true,
    at: Number(record.at) || 0,
  }
}

function isMatchedInput(r) {
  return !!(r && r.ambiguous !== true && r.passthrough !== true && r.translatedKeyHash && r.original)
}

function mergeInputRecord(a, b) {
  // ambiguous 保持单向升级；临时 passthrough（匹配失败）可被真正绑定原文的记录恢复，
  // 但两个不同的成功匹配互相冲突时保守标 ambiguous。
  const ambiguous = a.ambiguous === true || b.ambiguous === true
  if (ambiguous) {
    return {
      original: '',
      translatedKeyHash: a.translatedKeyHash || b.translatedKeyHash || '',
      passthrough: false,
      ambiguous: true,
      at: Math.max(a.at || 0, b.at || 0),
    }
  }
  const aMatch = isMatchedInput(a)
  const bMatch = isMatchedInput(b)
  if (aMatch && bMatch) {
    if (a.original !== b.original || a.translatedKeyHash !== b.translatedKeyHash) {
      return {
        original: '',
        translatedKeyHash: '',
        passthrough: false,
        ambiguous: true,
        at: Math.max(a.at || 0, b.at || 0),
      }
    }
    return {
      original: a.original,
      translatedKeyHash: a.translatedKeyHash,
      passthrough: false,
      ambiguous: false,
      at: Math.max(a.at || 0, b.at || 0),
    }
  }
  if (aMatch || bMatch) {
    const best = aMatch ? a : b
    return {
      original: best.original,
      translatedKeyHash: best.translatedKeyHash,
      passthrough: false,
      ambiguous: false,
      at: Math.max(a.at || 0, b.at || 0),
    }
  }
  const passthrough = a.passthrough === true || b.passthrough === true
  return {
    original: '',
    translatedKeyHash: a.translatedKeyHash || b.translatedKeyHash || '',
    passthrough,
    ambiguous: false,
    at: Math.max(a.at || 0, b.at || 0),
  }
}

function mergeDiskIntoSession(s, disk) {
  if (!disk) return
  for (const [uuid, record] of Object.entries(disk.inputs || {})) {
    if (!record || typeof record !== 'object') continue
    const incoming = normalizeInputRecord(record)
    const local = s.inputs.get(uuid)
    s.inputs.set(uuid, local ? mergeInputRecord(local, incoming) : incoming)
  }
  for (const [uuid, row] of Object.entries(disk.rows || {})) {
    if (!row || !Array.isArray(row.blocks)) continue
    const blocks = row.blocks.filter(b => b && typeof b.sourceHash === 'string'
      && typeof b.translation === 'string' && b.translation.trim())
      .map(b => ({ sourceHash: b.sourceHash, translation: b.translation, at: Number(b.at) || 0 }))
    if (!blocks.length) continue
    const local = s.rows.get(uuid)
    if (!local) {
      s.rows.set(uuid, { blocks, at: Number(row.at) || 0 })
      continue
    }
    for (const block of blocks) {
      if (!local.blocks.some(b => b.sourceHash === block.sourceHash)) local.blocks.push(block)
    }
    local.at = Math.max(local.at || 0, Number(row.at) || 0)
  }
  for (const [hash, item] of Object.entries(disk.fallbackOutputs || {})) {
    if (!item || typeof item.translation !== 'string' || s.fallbackOutputs.has(hash)) continue
    s.fallbackOutputs.set(hash, { translation: item.translation, at: Number(item.at) || 0 })
  }
}

async function loadSession($, ctx, s) {
  if (s.loaded) return
  if (s.loading) return s.loading
  if (!ctx.cfg.enabled) return
  s.loading = (async () => {
    try {
      let held
      try {
        held = await $.store.get(storeKey(s.sid), { isVersioned: true })
      } catch {
        held = undefined
      }
      const value = held && typeof held === 'object' && 'value' in held ? held.value : held
      const version = held && typeof held === 'object' && typeof held.version === 'number' ? held.version : 0
      s.version = version
      mergeDiskIntoSession(s, validStoreValue(value, s.sid))
    } finally {
      s.loaded = true
      s.loading = null
      if (ctx.currentSid === s.sid) {
        try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      }
    }
  })()
  return s.loading
}

function ensureSession($, ctx) {
  return (async () => {
    const sid = await getSessionId($, ctx.currentSid)
    if (!sid) return null
    if (sid !== ctx.currentSid) {
      ctx.currentSid = sid
      ctx.activeTurn = null
    }
    const s = sessionState(ctx, sid)
    await loadSession($, ctx, s)
    return s
  })()
}

async function loadDisplayPref($, ctx) {
  if (ctx.prefsLoaded) return
  if (ctx.prefsLoading) return ctx.prefsLoading
  if (!ctx.cfg.enabled) return
  ctx.prefsLoading = (async () => {
    try {
      const value = await $.store.get('pref:display')
      if (value === 'original' || value === 'translated') ctx.displayMode = value
    } catch {
      // 读不到偏好时保持默认译文显示
    } finally {
      ctx.prefsLoaded = true
      ctx.prefsLoading = null
    }
  })()
  return ctx.prefsLoading
}

async function saveDisplayPref($, ctx, mode) {
  ctx.displayMode = mode
  ctx.prefsLoaded = true
  try { await $.store.set('pref:display', mode) } catch { /* 偏好持久化失败不影响本次会话 */ }
}

async function setEnabledRuntime($, ctx, enabled) {
  ctx.cfg.enabled = enabled
  let persisted = true
  let note = ''
  try {
    const result = await $.config.set({ key: $.plugin.name + '.enabled', value: enabled })
    if (result && result.deny) {
      persisted = false
      note = String(result.deny)
    }
  } catch {
    persisted = false
  }
  try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
  return { persisted, note }
}

async function registerTranslateCommand($, ctx) {
  if (ctx.commandRegistered) return
  ctx.commandRegistered = true
  try {
    const list = await $.command.list()
    if (Array.isArray(list) && list.some(one => String(one && one.name || '').toLowerCase() === 'cca')) return
  } catch {
    // 查不到列表时按未注册处理，尝试兜底注册
  }
  try {
    await $.command.register({
      name: 'cca',
      description: 'cca：translate 翻译开关/显示；btw 旁路提问',
      argumentHint: 'translate on|off|en|zh|status|swap | btw <问题>',
      immediate: true,
    })
  } catch {
    // 已由面板插件注册或宿主不支持；/cca translate 仍由 command.run 钩子处理
  }
}

function commandStatusText(ctx) {
  const enabledText = ctx.cfg.enabled ? '开启' : '关闭'
  const displayText = ctx.displayMode === 'original' ? '原文（原始英文对话）' : '译文（中文显示）'
  return `翻译：${enabledText}；显示：${displayText}。用法：/cca translate on|off|en|zh|status|swap；快捷键：F2/Alt+Z 切换显示，F4/Alt+X 开关翻译`
}

function renderSession($, ctx) {
  if (ctx.currentSid && ctx.prefsLoaded) {
    const cached = ctx.sessions.get(ctx.currentSid)
    if (cached && cached.loaded) return Promise.resolve(cached)
  }
  return (async () => {
    const sid = await getSessionId($, ctx.currentSid)
    if (!sid) return null
    if (sid !== ctx.currentSid) {
      ctx.currentSid = sid
      ctx.activeTurn = null
    }
    const s = sessionState(ctx, sid)
    // 恢复会话/rewind 时历史消息可能在 session.start 之前就要渲染；
    // 这里等待一次本地 store 读取，保证第一帧就是中文，而不是等 invalidate 重绘。
    await loadDisplayPref($, ctx)
    await loadSession($, ctx, s)
    return s
  })()
}

function serializeSession(s) {
  const inputs = {}
  for (const [uuid, r] of s.inputs) {
    inputs[uuid] = {
      original: (r.ambiguous || r.passthrough) ? '' : (r.original || ''),
      translatedKeyHash: r.translatedKeyHash || '',
      passthrough: r.passthrough === true,
      ambiguous: r.ambiguous === true,
      at: r.at || 0,
    }
  }
  const rows = {}
  for (const [uuid, r] of s.rows) {
    rows[uuid] = {
      blocks: (r.blocks || []).map(b => ({ sourceHash: b.sourceHash, translation: b.translation, at: b.at || 0 })),
      at: r.at || 0,
    }
  }
  const fallbackOutputs = {}
  for (const [hash, r] of s.fallbackOutputs) {
    fallbackOutputs[hash] = { translation: r.translation, at: r.at || 0 }
  }
  return {
    version: 1,
    hashAlgo: 'sha256-norm-v1',
    lang: 'zh-Hans',
    sessionId: s.sid,
    updatedAt: Date.now(),
    inputs,
    rows,
    fallbackOutputs,
  }
}

function trimSession(s) {
  const now = Date.now()
  const trimMap = (map, max) => {
    for (const [key, value] of [...map.entries()]) {
      const at = Number(value && value.at) || 0
      if (at > 0 && now - at > SESSION_TTL_MS) map.delete(key)
    }
    if (map.size <= max) return
    const entries = [...map.entries()].sort((a, b) => (a[1].at || 0) - (b[1].at || 0))
    for (let i = 0; i < entries.length - max; i++) map.delete(entries[i][0])
  }
  trimMap(s.inputs, SAVE_MAX_INPUTS)
  trimMap(s.rows, SAVE_MAX_ROWS)
  trimMap(s.fallbackOutputs, SAVE_MAX_FALLBACK)
  if (jsonBytes(serializeSession(s)) <= MAX_SESSION_BYTES) return
  const candidates = []
  for (const [key, value] of s.inputs) candidates.push({ map: s.inputs, key, at: value.at || 0 })
  for (const [key, value] of s.rows) candidates.push({ map: s.rows, key, at: value.at || 0 })
  for (const [key, value] of s.fallbackOutputs) candidates.push({ map: s.fallbackOutputs, key, at: value.at || 0 })
  candidates.sort((a, b) => a.at - b.at)
  for (const item of candidates) {
    if (jsonBytes(serializeSession(s)) <= MAX_SESSION_BYTES) break
    item.map.delete(item.key)
  }
}

function scheduleSave($, ctx, s) {
  if (!ctx.cfg.enabled) return
  s.rev += 1
  s.dirty = true
  if (s.saveTimer) return
  let timer = null
  timer = $.clock.after(SAVE_DEBOUNCE_MS, () => {
    s.saveTimer = null
    void flushSave($, ctx, s)
  })
  s.saveTimer = timer
}

async function evictOldSessions($, keepKey, keepBytes) {
  let keys = []
  try { keys = await $.store.keys() } catch { return 0 }
  const candidates = []
  let total = keepBytes
  for (const key of Array.isArray(keys) ? keys : []) {
    if (typeof key !== 'string' || !key.startsWith('session:') || key === keepKey) continue
    try {
      const held = await $.store.get(key, { isVersioned: true })
      const value = held && typeof held === 'object' && 'value' in held ? held.value : held
      const version = held && typeof held === 'object' && typeof held.version === 'number' ? held.version : 0
      const bytes = jsonBytes(value)
      total += bytes
      candidates.push({ key, version, bytes, updatedAt: Number(value && value.updatedAt) || 0 })
    } catch {
      // 读不出的旧 key 不在这里删，避免误删
    }
  }
  candidates.sort((a, b) => a.updatedAt - b.updatedAt)
  let removed = 0
  for (const item of candidates) {
    if (total <= STORE_TARGET_BYTES && removed > 0) break
    try {
      await $.store.delete(item.key, { ifVersion: item.version })
      total -= item.bytes
      removed += 1
    } catch {
      // 被其他进程更新或删除，跳过
    }
  }
  return removed
}

function flushSave($, ctx, s) {
  if (!ctx.cfg.enabled) return Promise.resolve()
  trimSession(s)
  const startRev = s.rev
  s.saving = s.saving.then(async () => {
    const key = storeKey(s.sid)
    let evicted = false
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        let held
        try {
          held = await $.store.get(key, { isVersioned: true })
        } catch {
          held = undefined
        }
        const value = held && typeof held === 'object' && 'value' in held ? held.value : held
        const version = held && typeof held === 'object' && typeof held.version === 'number' ? held.version : 0
        mergeDiskIntoSession(s, validStoreValue(value, s.sid))
        trimSession(s)
        const payload = serializeSession(s)
        try {
          const result = await $.store.set(key, payload, { ifVersion: version })
          if (result && typeof result === 'object' && result.isSet === false) continue
          if (result && typeof result === 'object' && typeof result.version === 'number') s.version = result.version
          if (s.rev === startRev) s.dirty = false
          return
        } catch {
          if (!evicted) {
            evicted = true
            await evictOldSessions($, key, jsonBytes(payload))
            continue
          }
          if (attempt === 2) return
        }
      } catch {
        if (attempt === 2) return
      }
    }
  }).catch(() => {})
  return s.saving
}

function removePendingInput(ctx, item) {
  const index = ctx.pendingInputs.indexOf(item)
  if (index >= 0) ctx.pendingInputs.splice(index, 1)
}

function cleanPendingInputs(ctx) {
  const now = Date.now()
  ctx.pendingInputs = ctx.pendingInputs.filter(item => now < item.expiresAt)
}

function findPendingMatches(ctx, sid, texts) {
  const variants = new Set()
  if (texts.length === 1) variants.add(texts[0])
  if (texts.length > 1) {
    variants.add(texts.join(''))
    variants.add(texts.join('\n'))
    variants.add(texts.join('\n\n'))
  }
  for (const t of texts) variants.add(t)
  const normalized = new Set([...variants].map(v => normalizeForHash(v)))
  return ctx.pendingInputs.filter(item => item.sessionId === sid
    && (variants.has(item.translated) || normalized.has(normalizeForHash(item.translated))))
}

function lookupInputRecord(s, requestId, keyHash) {
  if (!s) return null
  if (requestId && s.inputs.has(requestId)) {
    const r = s.inputs.get(requestId)
    if (r.translatedKeyHash === keyHash || r.passthrough || r.ambiguous) return r
    return null
  }
  if (requestId) {
    const norm = firstBlockRenderId(requestId)
    const matches = []
    for (const [uuid, record] of s.inputs) {
      if (firstBlockRenderId(uuid) === norm && (record.translatedKeyHash === keyHash || record.passthrough || record.ambiguous)) {
        matches.push(record)
      }
    }
    if (matches.length === 1) return matches[0]
  }
  return null
}

function lookupPendingOriginal(ctx, s, text) {
  if (!ctx || !s || !text) return ''
  const now = Date.now()
  const norm = normalizeForHash(text)
  const matches = ctx.pendingInputs.filter(item => item.sessionId === s.sid
    && now < item.expiresAt
    && normalizeForHash(item.translated) === norm)
  if (!matches.length) return ''
  const originals = new Set(matches.map(item => item.original))
  if (originals.size !== 1) return ''
  return matches[0].original || ''
}

function hasInputIdentity(s, requestId) {
  if (!s || !requestId) return false
  if (s.inputs.has(requestId)) return true
  const norm = firstBlockRenderId(requestId)
  for (const uuid of s.inputs.keys()) {
    if (firstBlockRenderId(uuid) === norm) return true
  }
  return false
}

function lookupAssistantTranslation(s, requestId, sourceHash) {
  if (!s) return ''
  return lookupAssistantInMaps(s.rows, s.fallbackOutputs, requestId, sourceHash)
}

function lookupAssistantInMaps(rows, fallbackOutputs, requestId, sourceHash) {
  const findRow = (uuid) => {
    const row = rows.get(uuid)
    if (!row) return undefined
    return row.blocks.find(b => b.sourceHash === sourceHash && b.translation)?.translation || ''
  }
  if (requestId) {
    const exact = findRow(requestId)
    if (exact) return exact
    const norm = firstBlockRenderId(requestId)
    const matches = []
    for (const uuid of rows.keys()) {
      if (firstBlockRenderId(uuid) === norm) {
        const found = findRow(uuid)
        if (found) matches.push(found)
      }
    }
    if (matches.length === 1) return matches[0]
  }
  const fallback = fallbackOutputs.get(sourceHash)
  return fallback?.translation || ''
}

function hasAssistantIdentity(s, requestId, sourceHash) {
  if (!s || !requestId) return false
  if (s.rows.has(requestId)) return true
  const norm = firstBlockRenderId(requestId)
  for (const [uuid, row] of s.rows) {
    if (firstBlockRenderId(uuid) === norm && row.blocks.some(b => b.sourceHash === sourceHash)) return true
  }
  return false
}

async function ensureCrossIndex($, ctx) {
  if (ctx.crossLoaded) return
  if (ctx.crossLoading) return ctx.crossLoading
  ctx.crossLoading = (async () => {
    try {
      let keys = []
      try { keys = await $.store.keys() } catch { keys = [] }
      for (const key of Array.isArray(keys) ? keys : []) {
        if (typeof key !== 'string' || !key.startsWith('session:')) continue
        let held
        try { held = await $.store.get(key, { isVersioned: true }) } catch { continue }
        const value = held && typeof held === 'object' && 'value' in held ? held.value : held
        if (!validStoreValue(value, value && value.sessionId)) continue
        for (const [uuid, record] of Object.entries(value.inputs || {})) {
          if (!record || typeof record !== 'object') continue
          const incoming = normalizeInputRecord(record)
          const existing = ctx.crossInputs.get(uuid)
          ctx.crossInputs.set(uuid, existing ? mergeInputRecord(existing, incoming) : incoming)
        }
        for (const [uuid, row] of Object.entries(value.rows || {})) {
          if (!row || !Array.isArray(row.blocks)) continue
          const blocks = row.blocks.filter(b => b && typeof b.sourceHash === 'string'
            && typeof b.translation === 'string' && b.translation.trim())
            .map(b => ({ sourceHash: b.sourceHash, translation: b.translation, at: Number(b.at) || 0 }))
          if (!blocks.length) continue
          let local = ctx.crossRows.get(uuid)
          if (!local) {
            local = { blocks: [], at: 0 }
            ctx.crossRows.set(uuid, local)
          }
          for (const block of blocks) {
            if (!local.blocks.some(b => b.sourceHash === block.sourceHash)) local.blocks.push(block)
          }
          local.at = Math.max(local.at || 0, Number(row.at) || 0)
        }
        for (const [hash, item] of Object.entries(value.fallbackOutputs || {})) {
          if (!item || typeof item.translation !== 'string' || ctx.crossFallback.has(hash)) continue
          ctx.crossFallback.set(hash, { translation: item.translation, at: Number(item.at) || 0 })
        }
      }
      ctx.crossLoaded = true
    } finally {
      ctx.crossLoading = null
    }
  })()
  return ctx.crossLoading
}

function lookupCrossInput(ctx, requestId, keyHash) {
  if (!requestId) return null
  const matches = []
  const consider = (record) => {
    if (!record) return
    if (record.translatedKeyHash === keyHash || record.passthrough || record.ambiguous) matches.push(record)
  }
  consider(ctx.crossInputs.get(requestId))
  if (!matches.length) {
    const norm = firstBlockRenderId(requestId)
    for (const [uuid, record] of ctx.crossInputs) {
      if (firstBlockRenderId(uuid) === norm) consider(record)
    }
  }
  if (matches.length === 1) return matches[0]
  if (matches.length > 1) {
    const distinct = new Set(matches.map(r => `${r.ambiguous}|${r.passthrough}|${r.translatedKeyHash}|${r.original}`))
    if (distinct.size === 1) return matches[0]
  }
  return null
}

function lookupCrossAssistant(ctx, requestId, sourceHash) {
  return lookupAssistantInMaps(ctx.crossRows, ctx.crossFallback, requestId, sourceHash)
}

async function translateAll($, ctx, source, { target, purpose, requireEnglish, budgetMs, noRepair, context, instructions }) {
  const deadlineAt = Date.now() + (budgetMs || TOTAL_TRANSLATION_BUDGET_MS)
  const chunks = splitTextSegments(source, MAX_SEGMENT_CHARS)
  const prepared = []
  for (let index = 0; index < chunks.length; index++) {
    const raw = chunks[index]
    const lead = raw.match(/^\s*/)[0]
    const trail = raw.slice(lead.length).match(/\s*$/)[0]
    const core = raw.slice(lead.length, raw.length - trail.length)
    const built = buildTemplate(core)
    if (target === 'en' && built.protectedCjkKinds.length) {
      throw new ProtectedCjkError(built.protectedCjkKinds)
    }
    if (!built.hasProse) {
      prepared.push({ kind: 'raw', text: raw })
      continue
    }
    if (target === 'en' && !built.hasCjkProse) {
      prepared.push({ kind: 'raw', text: raw })
      continue
    }
    if (target !== 'en' && !built.hasLatinProse) {
      prepared.push({ kind: 'raw', text: raw })
      continue
    }
    prepared.push({ kind: 'trans', id: 's' + index, built, raw, lead, trail })
  }
  const toTranslate = prepared.filter(p => p.kind === 'trans')
  if (!toTranslate.length) return requireEnglish ? normalizeFullwidth(source) : source

  let fileInstructions = instructions
  const fileContext = context
  if (fileInstructions === undefined) {
    const loaded = await loadTranslationFileContext($)
    fileInstructions = loaded.instructions
  }

  const send = (segments, useExtras = true) => {
    const timeoutMs = deadlineAt - Date.now()
    if (timeoutMs < 1200) return Promise.reject(new TranslateError('timeout', 0))
    const hasRepair = Array.isArray(segments) && segments.some(seg => seg && seg.previousOutput !== undefined)
    const allowExtras = !hasRepair && useExtras
    return translateSegments($, ctx.cfg, {
      segments,
      target,
      purpose,
      timeoutMs,
      context: allowExtras ? fileContext : undefined,
      instructions: allowExtras ? fileInstructions : undefined,
    })
  }

  const outMap = new Map()
  let first
  try {
    first = await send(toTranslate.map(item => ({ id: item.id, text: item.built.template })))
  } catch (err) {
    const hasExtras = (fileContext && fileContext.length) || fileInstructions
    if (hasExtras && err instanceof TranslateError && err.code === 'bad_response') {
      first = await send(toTranslate.map(item => ({ id: item.id, text: item.built.template })), false)
    } else {
      throw err
    }
  }
  const firstById = new Map(first.map(item => [item.id, item.text]))
  const failed = []
  for (const item of toTranslate) {
    const raw = firstById.get(item.id)
    try {
      const restored = restoreTemplate(raw, item.built, { requireEnglish }).trim()
      outMap.set(item.id, restored)
    } catch (err) {
      if (err && err.code === 'validation') failed.push({ item, raw, err })
      else throw err
    }
  }
  if (failed.length) {
    if (noRepair) {
      const err = new Error('translation validation failed')
      err.code = 'validation'
      throw err
    }
    const repaired = await send(failed.map(({ item, raw, err }) => ({
      id: item.id,
      text: item.built.template,
      previousOutput: raw,
      reason: err.message,
    })))
    const repairedById = new Map(repaired.map(item => [item.id, item.text]))
    for (const { item } of failed) {
      const raw = repairedById.get(item.id)
      const restored = restoreTemplate(raw, item.built, { requireEnglish }).trim()
      outMap.set(item.id, restored)
    }
  }
  let out = ''
  for (const item of prepared) {
    if (item.kind === 'raw') out += item.text
    else out += item.lead + outMap.get(item.id) + item.trail
  }
  if (requireEnglish && hasScriptCjk(out)) {
    const err = new Error('translation still contains CJK')
    err.code = 'validation'
    throw err
  }
  return out
}

function analyzeStreamPrefix(text) {
  let fence = null
  let inlineLen = 0
  const prose = []
  const lines = text.split('\n')
  for (let li = 0; li < lines.length; li++) {
    const line = lines[li]
    if (fence) {
      const close = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line)
      if (close && close[1][0] === fence.char && close[1].length >= fence.len && /^\s*$/.test(close[2])) {
        fence = null
      }
      continue
    }
    const open = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line)
    if (inlineLen === 0 && open && !(open[1][0] === '`' && open[2].includes('`'))) {
      fence = { char: open[1][0], len: open[1].length }
      continue
    }
    let i = 0
    while (i < line.length) {
      if (line[i] === '`') {
        let j = i
        while (j < line.length && line[j] === '`') j += 1
        const runLen = j - i
        if (inlineLen === 0) inlineLen = runLen
        else if (inlineLen === runLen) inlineLen = 0
        i = j
        continue
      }
      if (inlineLen === 0) prose.push(line[i])
      i += 1
    }
    if (li < lines.length - 1 && inlineLen === 0 && !fence) prose.push('\n')
  }
  return { open: fence !== null || inlineLen !== 0, prose: prose.join('') }
}

function canCutStreamPrefix(text, end) {
  if (end <= 0) return false
  const info = analyzeStreamPrefix(text.slice(0, end))
  if (info.open) return false
  const prose = info.prose
  if ((prose.match(/\*\*/g) || []).length % 2 !== 0) return false
  if ((prose.match(/__/g) || []).length % 2 !== 0) return false
  // 未闭合的 Markdown 链接
  const linkOpen = prose.lastIndexOf('](')
  if (linkOpen > prose.lastIndexOf(')')) return false
  return true
}

function isAbbreviationPeriod(text, index) {
  const before = text.slice(Math.max(0, index - 5), index + 1)
  return /(?:\b(?:e\.g|i\.e|vs|etc|mr|mrs|ms|dr|prof|st|jr|sr|no))\.$/i.test(before)
}

function isListNumberPeriod(text, index) {
  const lineStart = text.lastIndexOf('\n', index - 1) + 1
  const prefix = text.slice(lineStart, index + 1)
  return /^\s*(?:\d+|[A-Za-z])\.$/.test(prefix)
}

function splitStableStreamSegment(buffer, final, minSentenceChars = STREAM_FIRST_MIN_SEGMENT_CHARS) {
  if (!buffer) return null
  // 先按段落分隔，其次按句末标点；代码围栏/行内代码未闭合时不切。
  let search = buffer.indexOf('\n\n')
  while (search !== -1) {
    let end = search + 2
    while (end < buffer.length && /\s/.test(buffer[end])) end++
    if (canCutStreamPrefix(buffer, end)) return { segment: buffer.slice(0, end), rest: buffer.slice(end) }
    search = buffer.indexOf('\n\n', search + 2)
  }
  const sentence = /[.!?](?:["')\]]*)\s+/g
  let match
  while ((match = sentence.exec(buffer))) {
    const end = match.index + match[0].length
    if (end < minSentenceChars) continue
    if (isAbbreviationPeriod(buffer, match.index)) continue
    if (isListNumberPeriod(buffer, match.index)) continue
    if (canCutStreamPrefix(buffer, end)) return { segment: buffer.slice(0, end), rest: buffer.slice(end) }
  }
  if (buffer.length > STREAM_MAX_SEGMENT_CHARS) {
    let end = STREAM_MAX_SEGMENT_CHARS
    while (end > 160 && !/\s/.test(buffer[end])) end--
    if (end > 160) {
      while (end < buffer.length && /\s/.test(buffer[end])) end++
      if (canCutStreamPrefix(buffer, end)) return { segment: buffer.slice(0, end), rest: buffer.slice(end) }
    }
  }
  if (final) return { segment: buffer, rest: '' }
  return null
}

function createStreamQueue() {
  const items = []
  let waiter = null
  let closed = false
  return {
    push(item) {
      if (closed) return
      if (waiter) {
        const resolve = waiter
        waiter = null
        resolve(item)
      } else {
        items.push(item)
      }
    },
    close() {
      if (closed) return
      closed = true
      if (waiter) {
        const resolve = waiter
        waiter = null
        resolve(null)
      }
    },
    next() {
      if (items.length) return Promise.resolve(items.shift())
      if (closed) return Promise.resolve(null)
      return new Promise(resolve => { waiter = resolve })
    },
  }
}

function createStreamTranslator($, ctx) {
  let active = 0
  let cancelled = false
  let failures = 0
  let usedMs = 0
  let activeSince = 0
  const waiting = []
  const jobs = new Set()
  const settle = (job, result) => {
    if (job.settled) return
    job.resolve(result)
  }
  const elapsedMs = () => usedMs + (activeSince ? Date.now() - activeSince : 0)
  const pump = () => {
    while (!cancelled && active < STREAM_TRANSLATE_CONCURRENCY && waiting.length) {
      const job = waiting.shift()
      const remainingBudget = STREAM_STEP_BUDGET_MS - elapsedMs()
      if (remainingBudget < 1200 || failures >= STREAM_MAX_CONSECUTIVE_FAILURES) {
        settle(job, { text: job.text, failed: true })
        continue
      }
      if (active === 0) activeSince = Date.now()
      active += 1
      jobs.add(job)
      const budgetMs = Math.min(STREAM_SEGMENT_BUDGET_MS, remainingBudget)
      translateAll($, ctx, job.text, {
        target: 'zh-Hans',
        purpose: 'reply',
        requireEnglish: false,
        budgetMs,
        noRepair: true,
        context: recapContextFor(ctx.sessions.get(ctx.currentSid), 'reply', job.text),
      }).then(
        text => {
          failures = 0
          settle(job, { text, failed: false })
        },
        () => {
          failures += 1
          settle(job, { text: job.text, failed: true })
        },
      ).finally(() => {
        active -= 1
        if (active === 0 && activeSince) {
          usedMs += Date.now() - activeSince
          activeSince = 0
        }
        jobs.delete(job)
        pump()
      })
    }
  }
  return {
    translate(text) {
      const built = buildTemplate(text)
      if (!built.hasProse || !built.hasLatinProse) {
        return Promise.resolve({ text, failed: false })
      }
      return new Promise(resolve => {
        const job = {
          text,
          settled: false,
          resolve: (value) => {
            if (job.settled) return
            job.settled = true
            resolve(value)
          },
        }
        if (cancelled) {
          job.resolve({ text, failed: true, cancelled: true })
          return
        }
        waiting.push(job)
        pump()
      })
    },
    cancel() {
      cancelled = true
      while (waiting.length) {
        const job = waiting.shift()
        settle(job, { text: job.text, failed: true, cancelled: true })
      }
      for (const job of jobs) {
        settle(job, { text: job.text, failed: true, cancelled: true })
      }
    },
  }
}

function normalizeStreamMappingText(text) {
  return String(text || '')
}

function findStreamMappingIndex(ctx, text) {
  const wanted = normalizeStreamMappingText(text)
  if (!wanted) return -1
  for (let i = 0; i < ctx.streamMappings.length; i++) {
    const item = ctx.streamMappings[i]
    if (item && item.translated && normalizeStreamMappingText(item.translated) === wanted) return i
  }
  const norm = normalizeForHash(wanted)
  if (!norm) return -1
  for (let i = 0; i < ctx.streamMappings.length; i++) {
    const item = ctx.streamMappings[i]
    if (item && item.translated && normalizeForHash(item.translated) === norm) return i
  }
  return -1
}

function lookupStreamTranslation(ctx, text, sourceHash) {
  if (!ctx || !text) return ''
  const norm = normalizeForHash(text)
  if (Array.isArray(ctx.streamMappings) && ctx.streamMappings.length) {
    for (let i = ctx.streamMappings.length - 1; i >= 0; i--) {
      const item = ctx.streamMappings[i]
      if (!item || !item.translated) continue
      if (item.original === text) return item.translated
      if (norm && normalizeForHash(item.original) === norm) return item.translated
    }
  }
  const key = sourceHash || hashNorm(text)
  if (key && ctx.partialPreviews && ctx.partialPreviews.has(key)) {
    return ctx.partialPreviews.get(key) || ''
  }
  return ''
}

function applyStreamMappings(ctx, e) {
  const out = { event: e, cacheRows: [], failedRows: [], previews: [], changed: false }
  if (!e || e.door !== 'response' || !e.message || e.message.type !== 'assistant'
      || (e.agentId !== undefined && e.agentId !== null)) return out
  const content = e.message.content
  const takeMapping = (text) => {
    const index = findStreamMappingIndex(ctx, text)
    if (index === -1) return null
    const mapping = ctx.streamMappings.splice(index, 1)[0]
    if (!mapping || !mapping.original) return null
    out.changed = true
    if (mapping.failed) {
      out.failedRows.push({ original: mapping.original })
      if (mapping.translated && mapping.translated !== mapping.original) {
        out.previews.push({ original: mapping.original, translated: mapping.translated })
      }
    } else if (mapping.original !== mapping.translated) {
      out.cacheRows.push({ original: mapping.original, translated: mapping.translated })
    }
    return mapping.original
  }
  if (typeof content === 'string') {
    const original = takeMapping(content)
    if (original !== null) out.event = { ...e, message: { ...e.message, content: original } }
    return out
  }
  if (!Array.isArray(content)) return out
  const blocks = content.map(block => {
    if (!block || block.type !== 'text' || typeof block.text !== 'string' || !block.text) return block
    const original = takeMapping(block.text)
    return original === null ? block : { ...block, text: original }
  })
  if (out.changed) out.event = { ...e, message: { ...e.message, content: blocks } }
  return out
}

function selectFinalBlocks(turn, answer, isAborted) {
  const rows = turn?.rows || []
  const all = []
  for (const row of rows) {
    for (const text of row.texts || []) {
      if (text && text.trim()) all.push({ uuid: row.uuid, text })
    }
  }
  const answerNorm = normalizeForHash(answer)
  const exact = all.filter(b => normalizeForHash(b.text) === answerNorm)
  if (exact.length === 1) return exact
  if (isAborted) {
    const lastRow = [...rows].reverse().find(row => (row.texts || []).some(t => t && t.trim()))
    if (lastRow) {
      const texts = lastRow.texts.filter(t => t && t.trim())
      return [{ uuid: lastRow.uuid, text: texts[texts.length - 1] }]
    }
  } else {
    const contained = all.filter(b => {
      const n = normalizeForHash(b.text)
      return n && (answerNorm.includes(n) || n.includes(answerNorm))
    })
    if (contained.length) return contained
  }
  return [{ uuid: '', text: answer }]
}

function replyErrorRetryable(err) {
  if (!(err instanceof TranslateError)) return false
  if (err.code === 'http_status') return err.status >= 500
  return ['timeout', 'network', 'proxy', 'rate_limit', 'command', 'truncated'].includes(err.code)
}

async function translateReplyBlock($, ctx, s, block, attempt = 1, quiet = false) {
  if (!block.text || !block.text.trim()) return
  const built = buildTemplate(block.text)
  if (!built.hasProse || !built.hasLatinProse) return
  const sourceHash = hashNorm(block.text)
  if (lookupAssistantTranslation(s, block.uuid || '', sourceHash)) return
  const inflightKey = `${s.sid}:${block.uuid || ''}:${sourceHash}`
  if (ctx.replyInflight.has(inflightKey)) return
  ctx.replyInflight.add(inflightKey)
  try {
    const translation = await translateAll($, ctx, block.text, {
      target: 'zh-Hans',
      purpose: 'reply',
      requireEnglish: false,
      context: recapContextFor(s, 'reply', block.text),
    })
    if (!translation || !translation.trim()) throw new Error('empty reply translation')
    const at = Date.now()
    if (block.uuid) {
      let row = s.rows.get(block.uuid)
      if (!row) {
        row = { blocks: [], at }
        s.rows.set(block.uuid, row)
      }
      const existing = row.blocks.find(b => b.sourceHash === sourceHash)
      if (existing) existing.translation = translation
      else row.blocks.push({ sourceHash, translation, at })
      row.at = at
    } else {
      s.fallbackOutputs.set(sourceHash, { translation, at })
    }
    ctx.partialPreviews.delete(sourceHash)
    scheduleSave($, ctx, s)
    s.outputWarned = false
    if (ctx.currentSid === s.sid) {
      try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    }
  } catch (err) {
    if (attempt < MAX_REPLY_ATTEMPTS && replyErrorRetryable(err)) {
      let timer = null
      timer = $.clock.after(1000, () => {
        ctx.retryTimers.delete(timer)
        void translateReplyBlock($, ctx, s, block, attempt + 1)
      })
      ctx.retryTimers.add(timer)
      return
    }
    if (!quiet && !s.outputWarned) {
      s.outputWarned = true
      if (ctx.currentSid === s.sid) {
        try { $.ui.toast(err instanceof TranslateError ? errorMessage(err.code, err.status, 'reply') : OUTPUT_FAILED) } catch { /* 无界面时忽略 */ }
      }
    }
  } finally {
    ctx.replyInflight.delete(inflightKey)
  }
}

function scheduleHistoricalTranslation($, ctx, s, block) {
  const uuid = block.uuid || ''
  if (!block || !block.text) return
  const sourceHash = hashNorm(block.text)
  const key = `${s.sid}:${uuid || 'fallback'}:${sourceHash}`
  if (ctx.backfillTried.has(key)) return
  const built = buildTemplate(block.text)
  if (!built.hasProse || !built.hasLatinProse) return
  ctx.backfillTried.add(key)
  ctx.backfillQueue.push({ s, block: { uuid, text: block.text } })
  if (!ctx.backfillRunning) {
    ctx.backfillRunning = true
    void (async () => {
      try {
        while (ctx.backfillQueue.length) {
          const task = ctx.backfillQueue.shift()
          if (!ctx.cfg.enabled || !task) continue
          await translateReplyBlock($, ctx, task.s, task.block, MAX_REPLY_ATTEMPTS, true)
        }
      } finally {
        ctx.backfillRunning = false
      }
    })()
  }
}

async function findOriginalForTranslatedInput($, ctx, text) {
  const keyHash = hashNorm(text)
  const originals = new Set()
  try {
    const s = await ensureSession($, ctx)
    if (s) {
      for (const record of s.inputs.values()) {
        if (!record.ambiguous && !record.passthrough && record.original
            && record.translatedKeyHash === keyHash) originals.add(record.original)
      }
    }
  } catch { /* 忽略加载失败 */ }
  await ensureCrossIndex($, ctx)
  for (const record of ctx.crossInputs.values()) {
    if (!record.ambiguous && !record.passthrough && record.original
        && record.translatedKeyHash === keyHash) originals.add(record.original)
  }
  return originals.size === 1 ? [...originals][0] : ''
}

function looksLikeCompactionSummary(text) {
  const head = String(text || '').trimStart()
  return /^(?:This session is being continued from a previous conversation|The following is a summary of the conversation|Summary of the conversation so far)/i.test(head)
}

function recapNoticeName(e) {
  if (!e || !e.message || e.message.type !== 'system') return ''
  if (e.agentId !== undefined && e.agentId !== null) return ''
  return e.message.name || e.message.subtype || ''
}

function isRecapNotice(e) {
  const name = recapNoticeName(e)
  return name === 'away_summary' || name === 'post_turn_summary'
}

function isRollingRecapNotice(e) {
  return recapNoticeName(e) === 'away_summary'
}

async function translateRecapNotice($, ctx, e) {
  if (!isRecapNotice(e)) return null
  await loadDisplayPref($, ctx)
  if (ctx.displayMode === 'original') return null
  const blocks = Array.isArray(e.message.content) ? e.message.content : []
  const content = []
  let changed = false
  for (const block of blocks) {
    if (block && block.type === 'text' && typeof block.text === 'string' && block.text.trim()) {
      try {
        const translated = await translateAll($, ctx, block.text, {
          target: 'zh-Hans',
          purpose: 'reply',
          requireEnglish: false,
          context: [],
        })
        if (translated && translated.trim() && translated !== block.text) {
          content.push({ ...block, text: translated })
          changed = true
          continue
        }
      } catch {
        // 摘要行是非关键展示：翻译失败时保留原文，不阻塞写入 transcript
      }
    }
    content.push(block)
  }
  if (!changed) return null
  return { ...e, message: { ...e.message, content } }
}

async function maybeRestorePromptText($, ctx) {
  if (!ctx.cfg.enabled) return false
  let text = ''
  try {
    const box = await $.prompt.read()
    text = typeof box?.text === 'string' ? box.text : ''
  } catch {
    return false
  }
  if (!text.trim()) return false
  const original = await findOriginalForTranslatedInput($, ctx, text)
  if (!original || original === text) return false
  try {
    const result = await $.prompt.fill({ text: original, mode: 'replace' })
    return !(result && result.isFilled === false)
  } catch {
    return false
  }
}

async function finishTurn($, ctx, s, turn, answer, isAborted) {
  if (!s || !ctx.cfg.enabled) return
  ctx.turnFinishing += 1
  try {
    for (const block of selectFinalBlocks(turn, answer, isAborted)) {
      await translateReplyBlock($, ctx, s, block)
    }
  } finally {
    ctx.turnFinishing -= 1
  }
}

function btwErrorText(err) {
  if (err instanceof ProtectedCjkError) {
    return `问题里的受保护内容（${kindLabel(err.kinds)}）含中文，已取消`
  }
  if (err instanceof TranslateError) return errorMessage(err.code, err.status, 'prompt')
  const message = err && err.message ? String(err.message) : ''
  return message ? `btw 失败：${message}` : 'btw 失败'
}

async function openBtwPane($) {
  try {
    await $.ui.open({
      id: BTW_PANE_ID,
      title: 'btw',
      focus: true,
      closeOnEscape: true,
      rows: 22,
      columns: 90,
    })
  } catch { /* 无界面/无 pane 时忽略 */ }
}

function renderBtwPane($, e, next, ctx) {
  const st = ctx.btw
  if (!st) return next(e)
  const el = $.ui.resolve(e)
  const { Box, Text, Button } = el
  const width = Math.max(40, (Number(e.props?.bodyColumns) || 80) - 2)
  const entry = st.history.length ? st.history[Math.max(0, Math.min(st.index, st.history.length - 1))] : null
  const showOriginal = ctx.displayMode === 'original'
  const children = [Text({ bold: true, children: [showOriginal ? 'btw（原文）' : 'btw（译文）'] })]
  if (entry) {
    const questionShown = showOriginal ? (entry.questionEnglish || entry.questionOriginal) : entry.questionOriginal
    children.push(Text({ dimColor: true, wrap: 'wrap', children: [`问：${questionShown}`] }))
    if (entry.loading) children.push(Text({ dimColor: true, children: ['思考中…'] }))
    const answerShown = showOriginal ? entry.answerEn : (entry.answerZh || entry.answerEn)
    if (answerShown) children.push(Text({ wrap: 'wrap', children: [answerShown] }))
    if (entry.error) children.push(Text({ color: 'warning', wrap: 'wrap', children: [entry.error] }))
  } else {
    children.push(Text({ dimColor: true, children: ['用法：/cca btw <问题>（只问当前会话上下文，不进入对话历史）'] }))
  }
  const controls = []
  if (st.history.length > 1) {
    controls.push(Button({
      key: 'btw-prev', plain: true, hotkey: '[', label: '[',
      onPress: () => {
        if (st.index > 0) st.index -= 1
        try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      },
    }))
    controls.push(Text({ dimColor: true, children: [` ${Math.max(0, st.index) + 1}/${st.history.length} `] }))
    controls.push(Button({
      key: 'btw-next', plain: true, hotkey: ']', label: ']',
      onPress: () => {
        if (st.index < st.history.length - 1) st.index += 1
        try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      },
    }))
  }
  controls.push(Text({ dimColor: true, children: ['F2/Alt+Z 原文/译文 · Esc 关闭'] }))
  children.push(Box({ flexDirection: 'row', children: controls }))
  return Box({ flexDirection: 'column', width, children })
}

async function runBtwCommand($, ctx, questionText) {
  const question = String(questionText || '').trim()
  const st = ctx.btw
  if (question.toLowerCase() === 'clear') {
    if (st.abort) { try { st.abort.abort() } catch { /* 忽略 */ } }
    st.history = []
    st.index = -1
    await openBtwPane($)
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    return
  }
  if (!question) {
    await openBtwPane($)
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    return
  }
  if (st.abort) { try { st.abort.abort() } catch { /* 忽略 */ } }
  for (const old of st.history) {
    if (old.loading) { old.loading = false; old.error = '已取消' }
  }
  const seq = ++st.seq
  let controller = null
  try { controller = new AbortController() } catch { controller = null }
  st.abort = controller
  const entry = { questionOriginal: question, questionEnglish: '', answerEn: '', answerZh: '', error: '', loading: true }
  st.history.push(entry)
  if (st.history.length > BTW_MAX_HISTORY) st.history.shift()
  st.index = st.history.length - 1
  await openBtwPane($)
  try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
  void (async () => {
    try {
      let questionEnglish = question
      if (hasScriptCjk(question)) {
        questionEnglish = await translateAll($, ctx, question, {
          target: 'en', purpose: 'prompt', requireEnglish: true,
          context: recapContextFor(ctx.sessions.get(ctx.currentSid), 'prompt', question),
        })
      }
      if (st.seq !== seq) return
      entry.questionEnglish = questionEnglish
      const promptText = `Side question (answer directly in plain text; do not use tools):\n${questionEnglish}`
      const opts = controller ? { signal: controller.signal } : undefined
      let result
      try {
        result = await $.model.complete({
          from: {},
          prompt: promptText,
          maxTokens: 2048,
          timeoutMs: BTW_TIMEOUT_MS,
        }, opts)
      } catch (err) {
        const message = String(err && err.message || err || '')
        if (!/nothing to read|no request|host check/i.test(message)) throw err
        // 新会话/恢复后宿主可能没有 held request；退回显式带上下文消息的 completion。
        const model = await $.session.model()
        const history = await $.session.messages({ as: 'api', last: 20 })
        const messages = Array.isArray(history) ? history : []
        result = await $.model.complete({
          model,
          prompt: [...messages, { role: 'user', content: [{ type: 'text', text: promptText }] }],
          maxTokens: 2048,
          timeoutMs: BTW_TIMEOUT_MS,
        }, opts)
      }
      if (st.seq !== seq) return
      if (!result || result.isAnswered !== true || !String(result.text || '').trim()) {
        const reason = result && result.reason ? `${result.reason}${result.status ? ` ${result.status}` : ''}` : '模型没有返回文本'
        throw new Error(`模型调用失败（${reason}）`)
      }
      entry.answerEn = String(result.text).trim()
      try {
        entry.answerZh = await translateAll($, ctx, entry.answerEn, {
          target: 'zh-Hans', purpose: 'reply', requireEnglish: false,
          context: recapContextFor(ctx.sessions.get(ctx.currentSid), 'reply', entry.answerEn),
        })
      } catch {
        entry.error = '回复翻译失败，显示英文原文'
      }
      if (st.seq !== seq) return
      entry.loading = false
      try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    } catch (err) {
      if (st.seq !== seq) return
      entry.loading = false
      entry.error = (err && err.name === 'AbortError') ? '已取消' : btwErrorText(err)
      try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    } finally {
      if (st.abort === controller) st.abort = null
    }
  })()
}

const ASK_CACHE_MAX = 500
const ASK_BATCH_SIZE = 9
const ASK_TRANSLATE_TIMEOUT_MS = 15000
const ASK_MAX_ITEM_CHARS = 2000
const ASK_MAX_FIELDS = 60
const ASK_MAX_SOURCE_CHARS = 6000
const ASK_MAX_QUESTIONS = 16
const ASK_MAX_OPTIONS = 16
const ASK_FAILED_MAX = 500
const ASK_FAILED_TTL_MS = 60000

function askNeedsTranslation(text) {
  return typeof text === 'string' && text.length <= ASK_MAX_ITEM_CHARS && text.trim() && /[A-Za-z]/.test(text)
}

function markAskFailed(ctx, text) {
  ctx.askFailed.delete(text)
  ctx.askFailed.set(text, Date.now())
  if (ctx.askFailed.size > ASK_FAILED_MAX) {
    const drop = ctx.askFailed.size - ASK_FAILED_MAX
    let removed = 0
    for (const key of ctx.askFailed.keys()) {
      ctx.askFailed.delete(key)
      if (++removed >= drop) break
    }
  }
}

function isAskFailed(ctx, text) {
  const at = ctx.askFailed.get(text)
  if (at === undefined) return false
  if (Date.now() - at >= ASK_FAILED_TTL_MS) {
    ctx.askFailed.delete(text)
    return false
  }
  return true
}

function askSourceTexts(questions) {
  const texts = []
  const seen = new Set()
  const add = (value) => {
    if (!askNeedsTranslation(value) || seen.has(value)) return
    seen.add(value)
    texts.push(value)
  }
  if (!Array.isArray(questions)) return texts
  const questionCount = Math.min(questions.length, ASK_MAX_QUESTIONS)
  for (let qi = 0; qi < questionCount; qi++) {
    const q = questions[qi]
    if (!q || typeof q !== 'object') continue
    add(q.title)
    add(q.question)
    add(q.header)
    add(q.description)
    add(q.placeholder)
    add(q.unit)
    if (Array.isArray(q.options)) {
      const optionCount = Math.min(q.options.length, ASK_MAX_OPTIONS)
      for (let oi = 0; oi < optionCount; oi++) {
        const option = q.options[oi]
        if (!option || typeof option !== 'object') continue
        add(option.label)
        add(option.description)
      }
    }
  }
  return texts
}

function applyAskTranslations(questions, cache) {
  if (!Array.isArray(questions)) return { questions, changed: false }
  let changed = false
  const tr = (value) => {
    if (typeof value === 'string' && cache.has(value)) {
      changed = true
      return cache.get(value)
    }
    return value
  }
  const out = questions.map((q) => {
    if (!q || typeof q !== 'object') return q
    const copyQ = { ...q }
    for (const key of ['title', 'question', 'header', 'description', 'placeholder', 'unit']) {
      if (typeof copyQ[key] === 'string') copyQ[key] = tr(copyQ[key])
    }
    if (Array.isArray(copyQ.options)) {
      copyQ.options = copyQ.options.map((option) => {
        if (!option || typeof option !== 'object') return option
        const copy = { ...option }
        if (typeof copy.label === 'string') copy.label = tr(copy.label)
        if (typeof copy.description === 'string') copy.description = tr(copy.description)
        return copy
      })
    }
    return copyQ
  })
  return { questions: out, changed }
}

function scheduleAskTranslation($, ctx, questions) {
  if (!ctx.cfg.enabled) return
  const sourceTexts = askSourceTexts(questions)
  const pending = sourceTexts.filter(text => !ctx.askCache.has(text) && !ctx.askInflight.has(text) && !isAskFailed(ctx, text))
  if (!pending.length) return
  const prepared = []
  let sourceChars = 0
  for (const text of pending) {
    const built = buildTemplate(text)
    if (!built.hasLatinProse
        || prepared.length >= ASK_MAX_FIELDS
        || sourceChars + text.length > ASK_MAX_SOURCE_CHARS) {
      markAskFailed(ctx, text)
      continue
    }
    prepared.push({ text, built })
    sourceChars += text.length
  }
  if (!prepared.length) return
  for (const item of prepared) ctx.askInflight.add(item.text)
  void (async () => {
    try {
      const loaded = await loadTranslationFileContext($)
      const s = ctx.currentSid ? ctx.sessions.get(ctx.currentSid) : null
      const context = recapContextFor(s, 'reply', prepared.map(item => item.text).join('\n'))
      for (let offset = 0; offset < prepared.length; offset += ASK_BATCH_SIZE) {
        const batch = prepared.slice(offset, offset + ASK_BATCH_SIZE)
        const segments = batch.map((item, index) => ({ id: 'a' + index, text: item.built.template }))
        let out = null
        try {
          out = await translateSegments($, ctx.cfg, {
            segments,
            target: 'zh-Hans',
            purpose: 'reply',
            timeoutMs: ASK_TRANSLATE_TIMEOUT_MS,
            context,
            instructions: loaded.instructions,
          })
        } catch (err) {
          const hasExtras = (context && context.length) || loaded.instructions
          if (hasExtras && err instanceof TranslateError && err.code === 'bad_response') {
            try {
              out = await translateSegments($, ctx.cfg, {
                segments,
                target: 'zh-Hans',
                purpose: 'reply',
                timeoutMs: ASK_TRANSLATE_TIMEOUT_MS,
              })
            } catch { out = null }
          }
        }
        const translatedByIndex = new Map()
        if (Array.isArray(out)) {
          for (const item of out) {
            const index = Number.parseInt(String(item.id || '').slice(1), 10)
            if (Number.isInteger(index) && index >= 0 && index < batch.length) translatedByIndex.set(index, item.text)
          }
        }
        let added = false
        for (let i = 0; i < batch.length; i++) {
          const entry = batch[i]
          const raw = translatedByIndex.get(i)
          try {
            if (typeof raw !== 'string') throw new Error('missing')
            const translated = restoreTemplate(raw, entry.built, { requireEnglish: false }).trim()
            if (!translated) throw new Error('empty')
            ctx.askCache.set(entry.text, translated)
            ctx.askFailed.delete(entry.text)
            added = true
          } catch {
            markAskFailed(ctx, entry.text)
          }
        }
        if (ctx.askCache.size > ASK_CACHE_MAX) {
          const drop = ctx.askCache.size - ASK_CACHE_MAX
          let removed = 0
          for (const key of ctx.askCache.keys()) {
            ctx.askCache.delete(key)
            if (++removed >= drop) break
          }
        }
        if (added) {
          try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
        }
      }
    } finally {
      for (const item of prepared) ctx.askInflight.delete(item.text)
    }
  })()
}

export function register(on, options = {}) {
  const ctx = {
    cfg: normalizeConfig(options),
    sessions: new Map(),
    currentSid: '',
    pendingInputs: [],
    activeTurn: null,
    replyInflight: new Set(),
    retryTimers: new Set(),
    turnTimers: new Set(),
    crossLoaded: false,
    crossLoading: null,
    crossInputs: new Map(),
    crossRows: new Map(),
    crossFallback: new Map(),
    backfillQueue: [],
    backfillRunning: false,
    backfillTried: new Set(),
    streamMappings: [],
    partialPreviews: new Map(),
    rewindUntil: 0,
    turnFinishing: 0,
    displayMode: 'translated',
    prefsLoaded: false,
    prefsLoading: null,
    askCache: new Map(),
    askInflight: new Set(),
    askFailed: new Map(),
    commandRegistered: false,
    btw: { history: [], index: -1, seq: 0, abort: null },
  }

  on('session.start', async ($, e, next) => {
    await ensureSession($, ctx)
    await loadDisplayPref($, ctx)
    await registerTranslateCommand($, ctx)
    return next(e)
  })

  on('command.run', { command: 'cca' }, async ($, e, next) => {
    const rawArgs = String(e.args || '').trim()
    const parts = rawArgs ? rawArgs.split(/\s+/) : []
    if (parts.length && parts[0].toLowerCase() === 'btw') {
      await runBtwCommand($, ctx, rawArgs.replace(/^\S+\s*/, ''))
      return { isTextDisplayOnly: true }
    }
    if (!parts.length || parts[0].toLowerCase() !== 'translate') return next(e)
    const arg = parts.slice(1).join(' ').trim().toLowerCase()
    if (!arg || arg === 'status') {
      return { text: commandStatusText(ctx), isTextDisplayOnly: true }
    }
    if (arg === 'on' || arg === 'enable' || arg === 'toggle') {
      const enabled = arg === 'toggle' ? !ctx.cfg.enabled : true
      const result = await setEnabledRuntime($, ctx, enabled)
      return {
        text: `翻译已${enabled ? '开启' : '关闭'}。${result.persisted ? '' : '配置未写入 settings，本次会话仍生效。'}${result.note ? ' ' + result.note : ''}`,
        isTextDisplayOnly: true,
      }
    }
    if (arg === 'off' || arg === 'disable') {
      const result = await setEnabledRuntime($, ctx, false)
      return {
        text: `翻译已关闭。${result.persisted ? '' : '配置未写入 settings，本次会话仍生效。'}${result.note ? ' ' + result.note : ''}`,
        isTextDisplayOnly: true,
      }
    }
    if (arg === 'original' || arg === 'source' || arg === 'raw' || arg === 'en') {
      await saveDisplayPref($, ctx, 'original')
      try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      return { text: '已切换为显示原文（原始英文对话）。', isTextDisplayOnly: true }
    }
    if (arg === 'translated' || arg === 'translation' || arg === 'zh') {
      await saveDisplayPref($, ctx, 'translated')
      try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      return { text: '已切换为显示译文（中文显示）。', isTextDisplayOnly: true }
    }
    if (arg === 'swap' || arg === 'switch' || arg === 'toggle' || arg === 'toggle-display' || arg === 'display' || arg === 'd') {
      const mode = ctx.displayMode === 'original' ? 'translated' : 'original'
      await saveDisplayPref($, ctx, mode)
      try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      return { text: `已切换为显示${mode === 'original' ? '原文（原始英文对话）' : '译文（中文显示）'}。`, isTextDisplayOnly: true }
    }
    if (arg === 'help' || arg === '?') {
      return { text: commandStatusText(ctx), isTextDisplayOnly: true }
    }
    return { text: `未知参数：${arg}。${commandStatusText(ctx)}`, isTextDisplayOnly: true }
  })

  on('session.load', async ($, e, next) => {
    ctx.currentSid = ''
    ctx.partialPreviews.clear()
    for (const sess of ctx.sessions.values()) sess.recentRecap = ''
    ctx.askFailed.clear()
    if (Array.isArray(e.messages)) ctx.rewindUntil = Date.now() + 10_000
    ctx.streamMappings = []
    ctx.crossLoaded = false
    ctx.crossInputs.clear()
    ctx.crossRows.clear()
    ctx.crossFallback.clear()
    const result = await next(e)
    try {
      ctx.activeTurn = null
      const s = await ensureSession($, ctx)
      if (s) {
        try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      }
      try {
        $.clock.after(0, () => { void maybeRestorePromptText($, ctx).catch(() => {}) })
        $.clock.after(150, () => { void maybeRestorePromptText($, ctx).catch(() => {}) })
      } catch { /* 无时钟/无界面时忽略 */ }
    } catch {
      // 恢复/rewind 已经完成，渲染失败时下一次 render 仍会按需加载 store
    }
    return result
  }).catch(($, e, next) => next.called ? next(e) : { skip: 'no' })

  on('prompt.change', async ($, e, next) => {
    const originKind = e.origin && e.origin.kind
    if (ctx.cfg.enabled && e.text && (!e.origin || originKind === 'engine' || originKind === 'history')) {
      try {
        const original = await findOriginalForTranslatedInput($, ctx, e.text)
        if (original && original !== e.text) {
          ctx.rewindUntil = 0
          try { await $.prompt.fill({ text: original, mode: 'replace' }) } catch { /* 无输入框时忽略 */ }
        }
      } catch {
        // 找不到或加载失败时保留原输入
      }
    }
    return next(e)
  })

  on('ui.key', { component: 'Prompt', key: 'f2' }, ($, _, next) => {
    if (!ctx.cfg.enabled) {
      try { $.ui.toast('翻译已关闭（F4 / Alt+X 开启）') } catch { /* 无界面时忽略 */ }
      return {}
    }
    const mode = ctx.displayMode === 'original' ? 'translated' : 'original'
    ctx.displayMode = mode
    ctx.prefsLoaded = true
    void $.store.set('pref:display', mode).catch(() => {})
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    try { $.ui.toast(mode === 'original' ? '显示：原文（原始英文）' : '显示：译文（中文）') } catch { /* 无界面时忽略 */ }
    return {}
  })

  on('ui.key', { component: 'Prompt', key: 'z', meta: true }, ($, _, next) => {
    if (!ctx.cfg.enabled) {
      try { $.ui.toast('翻译已关闭（F4 / Alt+X 开启）') } catch { /* 无界面时忽略 */ }
      return {}
    }
    const mode = ctx.displayMode === 'original' ? 'translated' : 'original'
    ctx.displayMode = mode
    ctx.prefsLoaded = true
    void $.store.set('pref:display', mode).catch(() => {})
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    try { $.ui.toast(mode === 'original' ? '显示：原文（原始英文）' : '显示：译文（中文）') } catch { /* 无界面时忽略 */ }
    return {}
  })

  on('ui.key', { component: 'Prompt', key: 'f4' }, ($, _, next) => {
    const enabled = !ctx.cfg.enabled
    ctx.cfg.enabled = enabled
    void $.config.set({ key: $.plugin.name + '.enabled', value: enabled }).catch(() => {})
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    try { $.ui.toast(enabled ? '翻译已开启' : '翻译已关闭') } catch { /* 无界面时忽略 */ }
    return {}
  })

  on('ui.key', { component: 'Prompt', key: 'x', meta: true }, ($, _, next) => {
    const enabled = !ctx.cfg.enabled
    ctx.cfg.enabled = enabled
    void $.config.set({ key: $.plugin.name + '.enabled', value: enabled }).catch(() => {})
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    try { $.ui.toast(enabled ? '翻译已开启' : '翻译已关闭') } catch { /* 无界面时忽略 */ }
    return {}
  })

  on('ui.key', { component: 'Pane', requestId: BTW_PANE_ID, key: 'f2' }, ($, _, next) => {
    if (ctx.displayMode === 'translated') {
      ctx.displayMode = 'original'
      ctx.prefsLoaded = true
      void $.store.set('pref:display', 'original').catch(() => {})
      try { $.ui.toast('显示：原文（原始英文）') } catch { /* 无界面时忽略 */ }
    } else {
      ctx.displayMode = 'translated'
      ctx.prefsLoaded = true
      void $.store.set('pref:display', 'translated').catch(() => {})
      try { $.ui.toast('显示：译文（中文）') } catch { /* 无界面时忽略 */ }
    }
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    return {}
  })

  on('ui.key', { component: 'Pane', requestId: BTW_PANE_ID, key: 'z', meta: true }, ($, _, next) => {
    if (ctx.displayMode === 'translated') {
      ctx.displayMode = 'original'
      ctx.prefsLoaded = true
      void $.store.set('pref:display', 'original').catch(() => {})
      try { $.ui.toast('显示：原文（原始英文）') } catch { /* 无界面时忽略 */ }
    } else {
      ctx.displayMode = 'translated'
      ctx.prefsLoaded = true
      void $.store.set('pref:display', 'translated').catch(() => {})
      try { $.ui.toast('显示：译文（中文）') } catch { /* 无界面时忽略 */ }
    }
    try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
    return {}
  })

  on('ui.render', { component: 'Pane', requestId: BTW_PANE_ID }, ($, e, next) => renderBtwPane($, e, next, ctx))

  on('prompt.submit', async ($, e, next) => {
    if (!ctx.cfg.enabled) return next(e)
    if (e.command || e.isMeta) return next(e)
    if (!isUserOrigin(e.origin)) return next(e)
    const text = typeof e.text === 'string' ? e.text : ''
    if (!text.trim() || isCommandLike(text)) return next(e)
    if (!hasScriptCjk(text)) return next(e)
    const preSession = await ensureSession($, ctx)
    let translated
    try {
      translated = await translateAll($, ctx, text, {
        target: 'en',
        purpose: 'prompt',
        requireEnglish: true,
        context: recapContextFor(preSession, 'prompt', text),
      })
    } catch (err) {
      if (err instanceof ProtectedCjkError) {
        return { drop: `受保护内容（${kindLabel(err.kinds)}）里有中文，已阻止发送` }
      }
      if (err instanceof TranslateError) {
        const suffix = '，已阻止发送（输入没有发给 Claude）'
        return { drop: err.code === 'validation' ? INPUT_INVALID : `${errorMessage(err.code, err.status, 'prompt')}${suffix}` }
      }
      if (err && err.code === 'validation') return { drop: INPUT_INVALID }
      return { drop: INPUT_FAILED }
    }
    const pending = {
      sessionId: preSession?.sid || ctx.currentSid,
      translated,
      original: text,
      at: Date.now(),
      expiresAt: Date.now() + PENDING_TTL_MS,
    }
    ctx.pendingInputs.push(pending)
    let result
    try {
      result = await next({ ...e, text: translated })
    } catch (err) {
      removePendingInput(ctx, pending)
      throw err
    }
    if (result && result.drop) removePendingInput(ctx, pending)
    return result
  }).catch(($, e, next) => {
    if (next.called) throw new Error('prompt submit failed after next')
    return { drop: INPUT_FAILED }
  })

  on('session.append', async ($, e, next) => {
    if (isRollingRecapNotice(e)) {
      try {
        const recapSession = await ensureSession($, ctx)
        const recapTexts = textBlocks(e.message.content).filter(t => t && t.trim())
        rememberRecapText(recapSession, recapTexts.join('\n'))
      } catch { /* 无 session 时忽略 */ }
    }
    const hasMappings = ctx.streamMappings.length > 0
    if (!ctx.cfg.enabled && !hasMappings) return next(e)
    let s = null
    try { s = await ensureSession($, ctx) } catch { s = null }
    if (!s && !hasMappings) return next(e)
    const mapped = applyStreamMappings(ctx, e)
    const ev = mapped.event
    if (!ctx.cfg.enabled) return next(ev)
    if (!s) return next(ev)
    if (isRecapNotice(ev)) {
      const rewritten = await translateRecapNotice($, ctx, ev)
      if (rewritten) return next(rewritten)
    }
    if (ev.door === 'compaction' && ev.message && ev.uuid && typeof ev.uuid === 'string') {
      const texts = textBlocks(ev.message.content).filter(t => t && t.trim())
      if (texts.length) {
        try { await ensureSession($, ctx) } catch { /* 忽略 */ }
        if (ctx.cfg.enabled) scheduleHistoricalTranslation($, ctx, s, { uuid: ev.uuid, text: texts.join('\n\n') })
      }
    }
    for (const item of mapped.previews || []) {
      const sourceHash = hashNorm(item.original)
      if (sourceHash) ctx.partialPreviews.set(sourceHash, item.translated)
    }
    if (ctx.partialPreviews.size > 100) {
      while (ctx.partialPreviews.size > 100) {
        const first = ctx.partialPreviews.keys().next().value
        ctx.partialPreviews.delete(first)
      }
    }
    if (ev.uuid && mapped.failedRows.length) {
      for (const item of mapped.failedRows) {
        void translateReplyBlock($, ctx, s, { uuid: ev.uuid, text: item.original }).catch(() => {})
      }
    }
    if (mapped.cacheRows.length) {
      const at = Date.now()
      if (ev.uuid) {
        let row = s.rows.get(ev.uuid)
        if (!row) {
          row = { blocks: [], at }
          s.rows.set(ev.uuid, row)
        }
        for (const item of mapped.cacheRows) {
          const sourceHash = hashNorm(item.original)
          const found = row.blocks.find(b => b.sourceHash === sourceHash)
          if (found) found.translation = item.translated
          else row.blocks.push({ sourceHash, translation: item.translated, at })
        }
        row.at = at
      } else {
        for (const item of mapped.cacheRows) {
          s.fallbackOutputs.set(hashNorm(item.original), { translation: item.translated, at })
        }
      }
      scheduleSave($, ctx, s)
      if (ctx.currentSid === s.sid) {
        try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      }
    }
    if (e.door === 'prompt' && e.message && e.message.type === 'user'
        && !e.message.isMeta && !e.isMeta && isUserOrigin(e.origin)
        && typeof e.uuid === 'string' && e.uuid) {
      cleanPendingInputs(ctx)
      const texts = textBlocks(e.message.content)
      const matches = findPendingMatches(ctx, s.sid, texts)
      const originals = new Set(matches.map(item => item.original))
      const at = Date.now()
      if (matches.length === 0) {
        s.inputs.set(e.uuid, {
          original: '', translatedKeyHash: '', passthrough: true, ambiguous: false, at,
        })
      } else if (originals.size > 1) {
        for (const item of matches) removePendingInput(ctx, item)
        s.inputs.set(e.uuid, {
          original: '',
          translatedKeyHash: hashNorm(matches[0].translated),
          passthrough: false,
          ambiguous: true,
          at,
        })
      } else {
        const item = matches[0]
        removePendingInput(ctx, item)
        s.inputs.set(e.uuid, {
          original: item.original,
          translatedKeyHash: hashNorm(item.translated),
          passthrough: false,
          ambiguous: false,
          at,
        })
      }
      scheduleSave($, ctx, s)
      if (ctx.currentSid === s.sid) {
        try { $.ui.invalidate('ui.render') } catch { /* 无界面时忽略 */ }
      }
    } else if (ev.door === 'response' && ev.message && ev.message.type === 'assistant'
               && (ev.agentId === undefined || ev.agentId === null) && ctx.activeTurn && ev.uuid) {
      const texts = textBlocks(ev.message.content).filter(t => t && t.trim())
      const hasTools = Array.isArray(ev.message.content)
        && ev.message.content.some(block => block && block.type === 'tool_use')
      const existing = ctx.activeTurn.rows.find(row => row.uuid === ev.uuid)
      if (existing) {
        existing.texts = [...new Set([...existing.texts, ...texts])]
        existing.hasTools = existing.hasTools || hasTools
      } else if (texts.length || hasTools) {
        ctx.activeTurn.rows.push({ uuid: ev.uuid, texts, hasTools })
      }
    }
    return next(ev)
  })

  on('turn.step', async function* ($, e, next) {
    if (!ctx.cfg.enabled || (e.agentId !== undefined && e.agentId !== null)) return yield* next(e)
    await loadDisplayPref($, ctx)
    if (!ctx.cfg.enabled || ctx.displayMode === 'original') return yield* next(e)
    const queue = createStreamQueue()
    const translator = createStreamTranslator($, ctx)
    const blocks = new Map()
    const heldEngine = []
    const stepKey = `${e.turnId || ''}:${e.index}`
    let blockSeq = 0
    let activeTextIndex = null
    let cancelled = false
    let streamClosed = false
    let completed = false
    const stream = next(e)
    let streamResult = null
    try {
      streamResult = Promise.resolve(stream.result)
      streamResult.catch(() => {})
    } catch { /* 无 result 的流 */ }
    const blockFor = (index) => {
      let block = blocks.get(index)
      if (!block) {
        block = { index, buf: '', mapping: null, emitted: false }
        blocks.set(index, block)
      }
      return block
    }
    const enqueueSegment = (block, text) => {
      if (!text) return
      block.emitted = true
      queue.push({
        kind: 'segment',
        index: block.index,
        original: text,
        promise: translator.translate(text),
        block,
      })
    }
    const flushBuffers = () => {
      for (const block of blocks.values()) {
        if (block.buf) {
          const text = block.buf
          block.buf = ''
          enqueueSegment(block, text)
        }
      }
    }
    const flushHeldEngine = () => {
      while (heldEngine.length) queue.push({ kind: 'chunk', chunk: heldEngine.shift() })
    }
    const anyBuffered = () => {
      for (const block of blocks.values()) if (block.buf) return true
      return false
    }
    let consumeError = null
    const consume = (async () => {
      try {
        for await (const chunk of stream) {
          if (cancelled) break
          if (chunk && chunk.kind === 'text') {
            if (typeof chunk.text !== 'string' || !chunk.text) {
              queue.push({ kind: 'chunk', chunk })
              continue
            }
            if (activeTextIndex !== null && chunk.index !== activeTextIndex) {
              flushBuffers()
              flushHeldEngine()
              activeTextIndex = null
            }
            activeTextIndex = chunk.index
            const block = blockFor(chunk.index)
            block.buf += chunk.text
            while (true) {
              const minChars = block.emitted ? STREAM_FOLLOWUP_MIN_SEGMENT_CHARS : STREAM_FIRST_MIN_SEGMENT_CHARS
              const cut = splitStableStreamSegment(block.buf, false, minChars)
              if (!cut) break
              block.buf = cut.rest
              enqueueSegment(block, cut.segment)
            }
            continue
          }
          if (chunk && chunk.kind === 'engine') {
            if (anyBuffered()) heldEngine.push(chunk)
            else queue.push({ kind: 'chunk', chunk })
            continue
          }
          flushBuffers()
          flushHeldEngine()
          activeTextIndex = null
          queue.push({ kind: 'chunk', chunk })
        }
        if (!cancelled) {
          flushBuffers()
          flushHeldEngine()
        }
      } catch (err) {
        consumeError = err
      } finally {
        queue.close()
      }
    })()
    const onAbort = () => {
      cancelled = true
      translator.cancel()
      queue.close()
      if (streamClosed) return
      streamClosed = true
      try {
        const r = stream.return?.()
        if (r && typeof r.catch === 'function') r.catch(() => {})
      } catch { /* 流已关闭 */ }
    }
    const signal = next.signal
    if (signal) {
      if (signal.aborted) onAbort()
      else signal.addEventListener('abort', onAbort, { once: true })
    }
    try {
      while (!cancelled) {
        const item = await queue.next()
        if (!item) break
        if (item.kind === 'chunk') {
          yield item.chunk
          continue
        }
        if (item.kind !== 'segment') continue
        const result = await item.promise
        if (cancelled) break
        let out = result && typeof result.text === 'string' && result.text ? result.text : item.original
        if (out && out !== item.original) out = out.replace(/([。！？；：，、])[ \t]+$/, '$1')
        const block = item.block
        if (!block.mapping) {
          blockSeq += 1
          block.mapping = {
            key: `${stepKey}:${block.index}:${blockSeq}`,
            original: '',
            translated: '',
            failed: false,
          }
          ctx.streamMappings.push(block.mapping)
          if (ctx.streamMappings.length > STREAM_MAX_MAPPINGS) {
            ctx.streamMappings.splice(0, ctx.streamMappings.length - STREAM_MAX_MAPPINGS)
          }
        }
        block.mapping.original += item.original
        block.mapping.translated += out
        if (result && result.failed) block.mapping.failed = true
        yield { kind: 'text', index: item.index, text: out }
      }
      if (cancelled) {
        return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: null, usage: null }
      }
      await consume
      if (consumeError) throw consumeError
      completed = true
      return streamResult ? await streamResult : await stream.result
    } finally {
      if (signal) signal.removeEventListener('abort', onAbort)
      if (!completed) {
        cancelled = true
        translator.cancel()
        queue.close()
        if (!streamClosed) {
          streamClosed = true
          try {
            const r = stream.return?.()
            if (r && typeof r.catch === 'function') r.catch(() => {})
          } catch { /* 流已关闭 */ }
        }
      }
    }
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId !== undefined && e.agentId !== null) return next(e)
    await ensureSession($, ctx)
    ctx.streamMappings = []
    ctx.activeTurn = { turnId: e.turnId, rows: [] }
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId !== undefined && e.agentId !== null) return next(e)
    const s = await ensureSession($, ctx)
    const turn = ctx.activeTurn && (!e.turnId || ctx.activeTurn.turnId === e.turnId)
      ? ctx.activeTurn : null
    if (turn) ctx.activeTurn = null
    const result = await next(e)
    if (!s || !ctx.cfg.enabled) return result
    if (e.reason === 'refusal' || e.reason === 'error') return result
    const answer = typeof e.answer === 'string' ? e.answer.trim() : ''
    const isAborted = e.isAborted === true || e.reason === 'aborted'
    if (!answer && !isAborted) return result
    let timer = null
    timer = $.clock.after(0, () => {
      ctx.turnTimers.delete(timer)
      void finishTurn($, ctx, s, turn, answer, isAborted)
    })
    ctx.turnTimers.add(timer)
    return result
  })

  on('tool.run', { tool: 'AskUserQuestion' }, async ($, e, next) => {
    const res = await next(e)
    await loadDisplayPref($, ctx)
    if (!ctx.cfg.enabled || ctx.displayMode === 'original') return res
    if (!res || res.deny || res.isError || !res.result || typeof res.result !== 'object') return res
    const reverse = new Map()
    for (const [src, dst] of ctx.askCache) {
      if (typeof dst === 'string' && dst && !reverse.has(dst)) reverse.set(dst, src)
    }
    const mapCachedText = (value) => {
      if (typeof value !== 'string' || !hasScriptCjk(value)) return value
      const exact = reverse.get(value)
      if (exact) return exact
      const parts = value.split(/,\s*/)
      if (parts.length > 1 && parts.every(part => reverse.has(part))) {
        return parts.map(part => reverse.get(part)).join(', ')
      }
      return value
    }
    const freeTexts = new Set()
    const mapValue = (value) => {
      if (typeof value === 'string') {
        const cached = mapCachedText(value)
        if (cached !== value) return cached
        if (hasScriptCjk(value)) freeTexts.add(value)
        return value
      }
      if (Array.isArray(value)) return value.map(mapValue)
      if (value && typeof value === 'object') {
        const out = {}
        for (const [key, item] of Object.entries(value)) out[key] = mapValue(item)
        return out
      }
      return value
    }
    const result = res.result
    const nextResult = { ...result }
    let changed = false
    if (Array.isArray(nextResult.questions)) {
      nextResult.questions = nextResult.questions.map((q) => {
        if (!q || typeof q !== 'object') return q
        const copyQ = { ...q }
        for (const key of ['title', 'question', 'header', 'description', 'placeholder', 'unit']) {
          if (typeof copyQ[key] === 'string') {
            const mapped = mapCachedText(copyQ[key])
            if (mapped !== copyQ[key]) { copyQ[key] = mapped; changed = true }
          }
        }
        if (Array.isArray(copyQ.options)) {
          copyQ.options = copyQ.options.map((option) => {
            if (!option || typeof option !== 'object') return option
            const copy = { ...option }
            for (const key of ['label', 'description']) {
              if (typeof copy[key] === 'string') {
                const mapped = mapCachedText(copy[key])
                if (mapped !== copy[key]) { copy[key] = mapped; changed = true }
              }
            }
            return copy
          })
        }
        return copyQ
      })
    }
    const mapAnswerMap = (obj) => {
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return obj
      const out = {}
      for (const [key, value] of Object.entries(obj)) {
        const mappedKey = mapCachedText(key)
        if (mappedKey !== key) changed = true
        const mappedValue = mapValue(value)
        if (mappedValue !== value) changed = true
        out[mappedKey] = mappedValue
      }
      return out
    }
    if (nextResult.answers) nextResult.answers = mapAnswerMap(nextResult.answers)
    if (nextResult.annotations) nextResult.annotations = mapAnswerMap(nextResult.annotations)
    if (typeof nextResult.response === 'string') {
      const mapped = mapValue(nextResult.response)
      if (mapped !== nextResult.response) { nextResult.response = mapped; changed = true }
    }
    if (freeTexts.size) {
      const s = ctx.currentSid ? ctx.sessions.get(ctx.currentSid) : null
      const translated = new Map()
      for (const text of freeTexts) {
        try {
          const out = await translateAll($, ctx, text, {
            target: 'en',
            purpose: 'prompt',
            requireEnglish: true,
            context: recapContextFor(s, 'prompt', text),
          })
          if (out && out.trim()) translated.set(text, out.trim())
        } catch { /* 翻译失败保留用户原文 */ }
      }
      if (translated.size) {
        const replaceValue = (value) => {
          if (typeof value === 'string') return translated.has(value) ? translated.get(value) : value
          if (Array.isArray(value)) return value.map(replaceValue)
          if (value && typeof value === 'object') {
            const out = {}
            for (const [key, item] of Object.entries(value)) out[key] = replaceValue(item)
            return out
          }
          return value
        }
        const replaceMap = (obj) => {
          if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return obj
          const out = {}
          for (const [key, value] of Object.entries(obj)) out[key] = replaceValue(value)
          return out
        }
        nextResult.answers = replaceMap(nextResult.answers)
        nextResult.annotations = replaceMap(nextResult.annotations)
        if (typeof nextResult.response === 'string') nextResult.response = replaceValue(nextResult.response)
        changed = true
      }
    }
    return changed ? { ...res, result: nextResult } : res
  })

  on('tool.call', { tool: 'AskUserQuestion' }, async ($, e, next) => {
    await loadDisplayPref($, ctx)
    if (!ctx.cfg.enabled || ctx.displayMode === 'original') return next(e)
    const questions = Array.isArray(e.questions) ? e.questions : e.input?.questions
    if (Array.isArray(questions)) scheduleAskTranslation($, ctx, questions)
    return next(e)
  })

  on('ui.render', { component: 'AskUserQuestion' }, async ($, e, next) => {
    await loadDisplayPref($, ctx)
    if (!ctx.cfg.enabled || ctx.displayMode === 'original') return next(e)
    if (e.props?.tool !== 'AskUserQuestion') return next(e)
    const questions = e.props?.questions
    if (!Array.isArray(questions)) return next(e)
    scheduleAskTranslation($, ctx, questions)
    const mapped = applyAskTranslations(questions, ctx.askCache)
    if (!mapped.changed) return next(e)
    return next({ ...e, props: { ...e.props, questions: mapped.questions } })
  })

  on('ui.render', { component: 'UserMessage' }, async ($, e, next) => {
    if (!ctx.cfg.enabled) return next(e)
    if (ctx.displayMode === 'original') return next(e)
    if (e.props?.isMeta) return next(e)
    const origin = e.props?.origin
    if (!isUserOrigin(origin, true)) return next(e)
    const text = typeof e.props?.text === 'string' ? e.props.text : ''
    if (!text || isCommandLike(text)) return next(e)
    const s = await renderSession($, ctx)
    if (!s || !s.loaded) return next(e)
    const keyHash = hashNorm(text)
    const record = lookupInputRecord(s, e.requestId, keyHash)
    if (record) {
      if (!record.passthrough && !record.ambiguous && record.original) {
        return next({ ...e, props: { ...e.props, text: record.original } })
      }
      return next(e)
    }
    if (hasInputIdentity(s, e.requestId)) return next(e)
    const summaryTranslation = lookupAssistantTranslation(s, e.requestId, keyHash)
      || (() => {
        const row = e.requestId ? s.rows.get(e.requestId) : null
        if (row && row.blocks.length === 1) return row.blocks[0].translation || ''
        return ''
      })()
    if (summaryTranslation) return next({ ...e, props: { ...e.props, text: summaryTranslation } })
    if (e.requestId && looksLikeCompactionSummary(text) && !ctx.activeTurn && !ctx.turnFinishing) {
      scheduleHistoricalTranslation($, ctx, s, { uuid: e.requestId, text })
    }
    await ensureCrossIndex($, ctx)
    const cross = lookupCrossInput(ctx, e.requestId, keyHash)
    if (cross) {
      if (!cross.passthrough && !cross.ambiguous && cross.original) {
        return next({ ...e, props: { ...e.props, text: cross.original } })
      }
      return next(e)
    }
    const pendingOriginal = lookupPendingOriginal(ctx, s, text)
    if (pendingOriginal) return next({ ...e, props: { ...e.props, text: pendingOriginal } })
    return next(e)
  })

  on('ui.render', { component: 'AssistantMessage' }, async ($, e, next) => {
    if (!ctx.cfg.enabled) return next(e)
    if (ctx.displayMode === 'original') return next(e)
    const text = typeof e.props?.text === 'string' ? e.props.text : ''
    if (!text.trim()) return next(e)
    const s = await renderSession($, ctx)
    if (!s || !s.loaded) return next(e)
    const sourceHash = hashNorm(text)
    let translation = lookupAssistantTranslation(s, e.requestId, sourceHash)
    if (!translation) translation = lookupStreamTranslation(ctx, text, sourceHash)
    if (!translation && !hasAssistantIdentity(s, e.requestId, sourceHash)) {
      await ensureCrossIndex($, ctx)
      translation = lookupCrossAssistant(ctx, e.requestId, sourceHash)
    }
    if (translation) return next({ ...e, props: { ...e.props, text: translation } })
    const isSummary = e.props?.isSummary === true
    if (e.props?.onScreen !== null && (isSummary
        || (!ctx.activeTurn && !ctx.turnFinishing && ctx.turnTimers.size === 0))) {
      scheduleHistoricalTranslation($, ctx, s, { uuid: e.requestId || '', text })
    }
    return next(e)
  })

  on('ui.render', { component: 'CommandOutput' }, async ($, e, next) => {
    if (!ctx.cfg.enabled) return next(e)
    if (e.props?.command !== 'recap') return next(e)
    const text = typeof e.props?.text === 'string' ? e.props.text : ''
    if (!text.trim()) return next(e)
    const s = await renderSession($, ctx)
    if (ctx.displayMode === 'original') return next(e)
    if (!s || !s.loaded) return next(e)
    const sourceHash = hashNorm(text)
    let translation = lookupAssistantTranslation(s, e.requestId, sourceHash)
    if (!translation && !hasAssistantIdentity(s, e.requestId, sourceHash)) {
      await ensureCrossIndex($, ctx)
      translation = lookupCrossAssistant(ctx, e.requestId, sourceHash)
    }
    if (translation) return next({ ...e, props: { ...e.props, text: translation } })
    if (e.requestId && e.props?.onScreen !== null) {
      scheduleHistoricalTranslation($, ctx, s, { uuid: e.requestId, text })
    }
    return next(e)
  })

  on('session.end', async ($, e, next) => {
    ctx.currentSid = ''
    ctx.partialPreviews.clear()
    for (const sess of ctx.sessions.values()) sess.recentRecap = ''
    ctx.askFailed.clear()
    ctx.streamMappings = []
    ctx.activeTurn = null
    ctx.pendingInputs = []
    for (const timer of [...ctx.retryTimers]) cancelTimer(timer)
    ctx.retryTimers.clear()
    for (const timer of [...ctx.turnTimers]) cancelTimer(timer)
    ctx.turnTimers.clear()
    const sessions = [...ctx.sessions.values()]
    for (const s of sessions) {
      if (s.saveTimer) {
        cancelTimer(s.saveTimer)
        s.saveTimer = null
      }
    }
    for (const s of sessions) {
      if (s.dirty) await flushSave($, ctx, s)
      else await s.saving
    }
    return next(e)
  })
}
