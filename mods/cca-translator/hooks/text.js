// 文本保护与校验：代码/路径/URL 不送去翻译，翻译后用占位符完整性校验兜底。

const CJK_RE = /[\u3000-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF]/
const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})/
const URL_RE = /^(?:https?|ftp):\/\/[^\s<>"'`，。；：、！？（）【】《》「」\u3000-\u303F\u4E00-\u9FFF]+/
const PATH_RE = /^(?:(?:~|\.{1,2})?\/[A-Za-z0-9._@%+-]+(?:\/[A-Za-z0-9._@%+-]+)*|[A-Za-z]:\\[^\s<>"'`]+)/
const BOUNDARY_BEFORE_RE = /[\s([{"'：:，,。；;、]/

export function hasCjk(text) {
  return CJK_RE.test(String(text || ''))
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
        out.push({ protected: true, text: fenceBuf })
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
  if (fence) out.push({ protected: true, text: fenceBuf })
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
        out.push({ protected: true, text: text.slice(i, end) })
        i = end
        continue
      }
      buf += text.slice(i, i + n)
      i += n
      continue
    }
    const rest = text.slice(i)
    const url = URL_RE.exec(rest)
    if (url) {
      flush()
      out.push({ protected: true, text: url[0] })
      i += url[0].length
      continue
    }
    const boundary = i === 0 || BOUNDARY_BEFORE_RE.test(text[i - 1])
    if (boundary) {
      const path = PATH_RE.exec(rest)
      if (path && path[0].length > 1) {
        flush()
        out.push({ protected: true, text: path[0] })
        i += path[0].length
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
    if (prev && prev.protected === part.protected) prev.text += part.text
    else merged.push({ ...part })
  }
  return merged
}

/**
 * 生成送往翻译服务的模板：受保护片段替换成随机占位符。
 * 返回 { template, slots, prose, hasCjkProse }；prose 是拼接后的非保护文本。
 */
export function buildTemplate(text, tag = '') {
  const source = String(text || '')
  let base = tag
  if (!base) {
    base = 'CCA' + Math.random().toString(36).slice(2, 8) + Date.now().toString(36).slice(-4)
  }
  while (source.includes(`[[${base}_`)) base += 'X'
  const segments = splitProtected(source)
  const slots = []
  let template = ''
  let prose = ''
  let protectedCjk = false
  for (const part of segments) {
    if (part.protected) {
      if (hasCjk(part.text)) protectedCjk = true
      const token = `[[${base}_${slots.length}]]`
      slots.push({ token, text: part.text })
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
    protectedCjk,
    hasProse: prose.trim().length > 0,
    hasLatinProse: /[A-Za-z]/.test(prose),
    hasCjkProse: hasCjk(prose),
  }
}

/**
 * 校验翻译结果并还原受保护片段。
 * requireEnglish=true 时，去掉占位符后的译文不允许再出现 CJK 字符（输入门禁用）。
 */
export function restoreTemplate(translated, built, { requireEnglish = false } = {}) {
  if (typeof translated !== 'string' || !translated.trim()) {
    throw new Error('empty translation')
  }
  let stripped = translated
  let lastIndex = -1
  for (const slot of built.slots) {
    const count = translated.split(slot.token).length - 1
    if (count !== 1) throw new Error(`placeholder ${slot.token} count ${count}`)
    const index = translated.indexOf(slot.token)
    if (index <= lastIndex) throw new Error(`placeholder ${slot.token} reordered`)
    lastIndex = index
    stripped = stripped.replace(slot.token, '')
  }
  if (built.hasProse && !stripped.trim()) {
    throw new Error('translation lost prose')
  }
  if (requireEnglish && hasCjk(stripped)) {
    throw new Error('translation still contains CJK')
  }
  let out = translated
  for (const slot of built.slots) {
    out = out.replace(slot.token, () => slot.text)
  }
  if (!out.trim()) throw new Error('empty restored text')
  return out
}
