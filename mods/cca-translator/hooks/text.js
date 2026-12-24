// 文本保护、分段、校验与 hash：代码/路径/URL 不送翻译，翻译后校验占位符完整性。

const SCRIPT_CJK_RE = /[\u1100-\u11FF\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF]/
const FULLWIDTH_PUNCT_RE = /[\u2018-\u201D\u3000-\u303F\uFF00-\uFFEF]/
const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})/
const BOUNDARY_BEFORE_RE = /[\s([{"'：:，,。；;、]/
const UNKNOWN_TOKEN_RE = /\[\[CCA[^\]]*\]\]/g
const CN_PUNCT_MAP = new Map([
  [0x3001, ','], [0x3002, '.'], [0x3008, '<'], [0x3009, '>'],
  [0x300A, '"'], [0x300B, '"'], [0x300C, '"'], [0x300D, '"'],
  [0x300E, '"'], [0x300F, '"'], [0x3010, '['], [0x3011, ']'],
  [0x3014, '('], [0x3015, ')'], [0x3016, '['], [0x3017, ']'],
  [0x2018, "'"], [0x2019, "'"], [0x201C, '"'], [0x201D, '"'],
])
const UUID_RE = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i

export function hasScriptCjk(text) {
  return SCRIPT_CJK_RE.test(String(text || ''))
}

// 兼容旧调用名：CJK 判定只看 Han/Kana/Hangul，全角标点不当作中文内容。
export function hasCjk(text) {
  return hasScriptCjk(text)
}

export function hasFullwidthPunct(text) {
  return FULLWIDTH_PUNCT_RE.test(String(text || ''))
}

// 只在英文目标 / 输入门禁使用：把全角标点与全角 ASCII 归一化，不碰汉字、假名、韩文。
export function normalizeFullwidth(text) {
  const source = String(text || '')
  let out = ''
  for (const ch of source) {
    const code = ch.codePointAt(0)
    if (code === 0x3000) {
      out += ' '
    } else if (code >= 0xFF01 && code <= 0xFF5E) {
      out += String.fromCodePoint(code - 0xFEE0)
    } else if (CN_PUNCT_MAP.has(code)) {
      out += CN_PUNCT_MAP.get(code)
    } else {
      out += ch
    }
  }
  return out
}

function isAsciiPathChar(ch) {
  if (!ch) return false
  const code = ch.codePointAt(0)
  if (code > 0x7F) return false
  return /[A-Za-z0-9._@%+~\-]/.test(ch)
}

function isLikelyPath(raw) {
  if (!raw || raw.length < 2) return false
  const leadingSlash = raw.startsWith('/')
  const explicitRelative = raw.startsWith('./') || raw.startsWith('../') || raw.startsWith('~/')
  const body = explicitRelative ? raw.slice(raw.indexOf('/') + 1) : (leadingSlash ? raw.slice(1) : raw)
  const segments = body.split('/').filter(Boolean)
  if (explicitRelative) return segments.length >= 1
  if (segments.length < 2) return false
  if (segments.every(seg => /^\d+$/.test(seg))) return false // 日期 2026/12/23、10/20
  if (!leadingSlash && segments.length === 2 && segments.every(seg => /^[A-Za-z]+$/.test(seg))) {
    return false // and/or、input/output、HTTP/HTTPS、yes/no
  }
  if (leadingSlash) return true // /etc/hosts、/tmp/foo
  return segments.length >= 3 || segments[segments.length - 1].includes('.') // src/a.py、a/b/c
}

function matchPath(text, start) {
  const first = text[start]
  if (!isAsciiPathChar(first) && first !== '/' && first !== '~') return ''
  let end = start + 1
  while (end < text.length && (isAsciiPathChar(text[end]) || text[end] === '/')) end++
  let raw = text.slice(start, end)
  // 去掉末尾句号/逗号等英文标点（保留有意义的 . 只有内部）
  while (raw.length && /[.,;:!?]/.test(raw[raw.length - 1])) raw = raw.slice(0, -1)
  // 去掉末尾斜杠（保留 /a/b/c 形式）
  while (raw.length > 1 && raw.endsWith('/')) raw = raw.slice(0, -1)
  return isLikelyPath(raw) ? raw : ''
}

function matchUrl(text, start) {
  const head = text.slice(start)
  if (!/^(?:https?|ftp):\/\//i.test(head)) return ''
  let i = start
  let depth = 0
  let brackets = 0
  while (i < text.length) {
    const ch = text[i]
    if (/\s/.test(ch) || ch === '<' || ch === '>' || ch === '"' || ch === "'" || ch === '`') break
    if (hasScriptCjk(ch) || hasFullwidthPunct(ch)) break
    if (ch === '(') depth++
    if (ch === ')') {
      if (depth === 0) break
      depth--
    }
    if (ch === '[') brackets++
    if (ch === ']') {
      if (brackets === 0) break
      brackets--
    }
    i++
  }
  let raw = text.slice(start, i)
  while (raw.length && /[.,;:!?]$/.test(raw)) raw = raw.slice(0, -1)
  return raw
}

function splitFenced(text) {
  const out = []
  let buffer = ''
  let fence = null
  let fenceBuf = ''
  const lines = text.match(/[^\n]*\n|[^\n]+$/g) || []
  for (const line of lines) {
    const body = line.replace(/\r?\n$/, '')
    if (fence) {
      fenceBuf += line
      const close = new RegExp(`^ {0,3}${fence.ch === '`' ? '`' : '~'}{${fence.len},}[ \\t]*$`)
      if (close.test(body)) {
        out.push({ protected: true, kind: 'fenced_code', text: fenceBuf })
        fenceBuf = ''
        fence = null
      }
      continue
    }
    const open = FENCE_OPEN_RE.exec(body)
    if (open) {
      if (buffer) {
        out.push({ protected: false, text: buffer })
        buffer = ''
      }
      fence = { ch: open[1][0], len: open[1].length }
      fenceBuf = line
      continue
    }
    buffer += line
  }
  if (fence) out.push({ protected: true, kind: 'fenced_code', text: fenceBuf })
  else if (buffer) out.push({ protected: false, text: buffer })
  return out
}

function splitInline(text) {
  const out = []
  let buf = ''
  let i = 0
  const flush = () => {
    if (!buf) return
    out.push({ protected: false, text: buf })
    buf = ''
  }
  while (i < text.length) {
    const ch = text[i]
    if (ch === '`') {
      let n = 1
      while (text[i + n] === '`') n++
      const fence = '`'.repeat(n)
      const close = text.indexOf(fence, i + n)
      if (close >= 0) {
        const end = close + n
        flush()
        out.push({ protected: true, kind: 'inline_code', text: text.slice(i, end) })
        i = end
        continue
      }
      buf += text.slice(i, i + n)
      i += n
      continue
    }
    const url = matchUrl(text, i)
    if (url) {
      flush()
      out.push({ protected: true, kind: 'url', text: url })
      i += url.length
      continue
    }
    const boundary = i === 0 || BOUNDARY_BEFORE_RE.test(text[i - 1])
      || text.charCodeAt(i - 1) > 0x7F
    if (boundary) {
      const path = matchPath(text, i)
      if (path) {
        flush()
        out.push({ protected: true, kind: 'path', text: path })
        i += path.length
        continue
      }
    }
    buf += ch
    i++
  }
  flush()
  return out
}

/** 把文本拆成受保护片段（代码/路径/URL）和自然语言片段，保留原始顺序与空白。 */
export function splitProtected(text) {
  const raw = []
  for (const part of splitFenced(String(text || ''))) {
    if (part.protected) raw.push(part)
    else raw.push(...splitInline(part.text))
  }
  const merged = []
  for (const part of raw) {
    if (!part.text) continue
    const prev = merged[merged.length - 1]
    // 只有当相邻片段同为普通文本，或同为同类型保护片段时才合并，保留保护类型信息
    if (prev && prev.protected === part.protected && (!part.protected || prev.kind === part.kind)) {
      prev.text += part.text
    } else {
      merged.push({ ...part })
    }
  }
  return merged
}

/**
 * 生成送往翻译服务的模板：受保护片段替换成随机占位符。
 * 返回 { template, slots, prose, base, protectedCjkKinds, hasProse, hasLatinProse, hasCjkProse }。
 */
export function buildTemplate(text, tag = '') {
  const source = String(text || '')
  let base = tag
  if (!base) {
    base = 'CCA' + Math.random().toString(36).slice(2, 8) + Date.now().toString(36).slice(-4)
  }
  base = String(base).replace(/[^A-Za-z0-9]/g, '') || ('CCA' + Math.random().toString(36).slice(2, 8))
  while (source.includes(`[[CCA:v1:${base}:`)) base += 'X'
  const segments = splitProtected(source)
  const slots = []
  const protectedCjkKinds = []
  let template = ''
  let prose = ''
  for (const part of segments) {
    if (part.protected) {
      if (hasScriptCjk(part.text) && !protectedCjkKinds.includes(part.kind || 'protected')) {
        protectedCjkKinds.push(part.kind || 'protected')
      }
      const token = `[[CCA:v1:${base}:${slots.length}]]`
      slots.push({ token, text: part.text, kind: part.kind || 'protected' })
      template += token
    } else {
      template += part.text
      prose += part.text
    }
  }
  return {
    template,
    slots,
    prose,
    base,
    protectedCjkKinds,
    hasProse: prose.trim().length > 0,
    hasLatinProse: /[A-Za-z]/.test(prose),
    hasCjkProse: hasScriptCjk(prose),
  }
}

export function validationError(message, detail = {}) {
  const err = new Error(message)
  err.code = 'validation'
  err.detail = detail
  return err
}

/**
 * 校验翻译结果并还原受保护片段。
 * requireEnglish=true 时先归一化全角标点，并拒绝残留 Han/Kana/Hangul。
 * 占位符要求每个唯一 token 恰好出现一次、无未知/伪造 token，但不再要求升序。
 */
export function restoreTemplate(translated, built, { requireEnglish = false } = {}) {
  if (typeof translated !== 'string' || !translated.trim()) {
    throw validationError('empty translation')
  }
  let text = translated
  if (requireEnglish) text = normalizeFullwidth(text)

  const allowed = new Set(built.slots.map(slot => slot.token))
  for (const match of text.match(UNKNOWN_TOKEN_RE) || []) {
    if (!allowed.has(match)) throw validationError(`unknown placeholder: ${match}`)
  }

  let stripped = text
  for (const slot of built.slots) {
    const count = text.split(slot.token).length - 1
    if (count !== 1) throw validationError(`placeholder ${slot.token} count ${count}`, { token: slot.token, count })
    stripped = stripped.replace(slot.token, '')
  }
  // 去掉已知占位符后再扫一次，防止伪造同类 token
  for (const match of stripped.match(UNKNOWN_TOKEN_RE) || []) {
    if (!allowed.has(match)) throw validationError(`unknown placeholder: ${match}`)
  }
  if (built.hasProse && !stripped.trim()) {
    throw validationError('translation lost prose')
  }
  if (requireEnglish && hasScriptCjk(stripped)) {
    throw validationError('translation still contains CJK', { reason: 'contains_cjk_after_restore' })
  }
  let out = text
  for (const slot of built.slots) {
    out = out.replace(slot.token, () => slot.text)
  }
  if (!out.trim()) throw validationError('empty restored text')
  return out
}

/**
 * 按段落/保护片段边界切分长文本；返回的字符串按顺序拼接严格等于原文。
 * 不切开受保护片段；短文本返回单个元素。
 */
export function splitTextSegments(text, maxChars = 2800) {
  const source = String(text || '')
  if (!source) return []
  if (source.length <= maxChars) return [source]
  const parts = splitProtected(source)
  const segments = []
  let current = ''
  const flush = () => {
    if (current) {
      segments.push(current)
      current = ''
    }
  }
  for (const part of parts) {
    if (part.protected) {
      if (current && current.length + part.text.length > maxChars) flush()
      current += part.text
      if (current.length >= maxChars) flush()
      continue
    }
    let rest = part.text
    while (rest) {
      const room = maxChars - current.length
      if (room <= 0) {
        flush()
        continue
      }
      if (rest.length <= room) {
        current += rest
        break
      }
      let cut = rest.lastIndexOf('\n', room - 1)
      if (cut < Math.floor(room / 2)) {
        const blank = rest.lastIndexOf('\n\n', room - 1)
        cut = blank >= 0 ? blank + 2 : (() => {
          const space = rest.lastIndexOf(' ', room - 1)
          return space >= Math.floor(room / 2) ? space + 1 : room
        })()
      } else {
        cut += 1
      }
      if (cut <= 0) cut = room
      current += rest.slice(0, cut)
      rest = rest.slice(cut)
      flush()
    }
  }
  flush()
  return segments
}

export function normalizeForHash(text) {
  return String(text || '').replace(/\r\n?/g, '\n').trim()
}

// 纯 JS SHA-256，避免依赖插件环境是否暴露 crypto.subtle。
export function sha256Hex(text) {
  const bytes = new TextEncoder().encode(String(text || ''))
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ])
  const H = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ])
  const bitLen = bytes.length * 8
  const withPad = new Uint8Array(((bytes.length + 9 + 63) >> 6) << 6)
  withPad.set(bytes)
  withPad[bytes.length] = 0x80
  const view = new DataView(withPad.buffer)
  view.setUint32(withPad.length - 8, Math.floor(bitLen / 0x100000000))
  view.setUint32(withPad.length - 4, bitLen >>> 0)
  const w = new Uint32Array(64)
  const rotr = (x, n) => (x >>> n) | (x << (32 - n))
  for (let off = 0; off < withPad.length; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4)
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3)
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10)
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0
    }
    let [a, b, c, d, e, f, g, h] = H
    for (let i = 0; i < 64; i++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
      const ch = (e & f) ^ (~e & g)
      const temp1 = (h + S1 + ch + K[i] + w[i]) >>> 0
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
      const maj = (a & b) ^ (a & c) ^ (b & c)
      const temp2 = (S0 + maj) >>> 0
      h = g; g = f; f = e; e = (d + temp1) >>> 0
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0
    }
    H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0; H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0
    H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0; H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0
  }
  return Array.from(H, v => v.toString(16).padStart(8, '0')).join('')
}

export function hashNorm(text) {
  return sha256Hex(normalizeForHash(text))
}

export function firstBlockRenderId(id) {
  const text = String(id || '')
  if (UUID_RE.test(text)) return text.slice(0, -12) + '000000000000'
  return text
}
