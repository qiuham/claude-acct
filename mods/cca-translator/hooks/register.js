// cca-translator：输入中文先翻成英文再提交；Claude 回复只改界面显示为中文。
// 模型历史和 transcript 只保留英文；翻译后端是独立的 HTTP 服务，不依赖 cca 内部模块。

import { normalizeConfig, translateText } from './client.js'
import { buildTemplate, restoreTemplate } from './text.js'

const INPUT_FAILED = '翻译失败或不可用，已阻止发送（输入没有发给 Claude）'
const INPUT_INVALID = '英文译文校验失败，已阻止发送'
const PROTECTED_CJK_BLOCKED = '受保护内容（代码/路径/URL）里有中文，已阻止发送'
const PROTECTED_CJK_WARN = '代码/路径/URL 里的中文不会翻译，仍会发给 Claude'
const OUTPUT_FAILED = '回复翻译失败，显示英文原文'
const DEBOUNCE_MS = 700
const MAX_CACHE = 256
const MAX_CACHE_CHARS = 2_000_000

function isUserPrompt(origin) {
  // 旧宿主/测试环境可能不带 origin；正常交互提交都是 composer
  if (!origin || typeof origin !== 'object') return true
  if (origin.kind === 'composer' || origin.kind === 'bridge') return true
  // 另一个插件以“用户自己的话”提交的输入；普通插件/通知不算
  return origin.kind === 'plugin' && origin.asUser === true
}

function isCommandLike(text) {
  const trimmed = String(text || '').trimStart()
  return trimmed.startsWith('/') || trimmed.startsWith('!')
}

function dropInputMap(ctx, key) {
  const old = ctx.inputOriginals.get(key)
  if (typeof old === 'string') ctx.inputChars -= key.length + old.length
  else if (old === null) ctx.inputChars -= key.length
  ctx.inputOriginals.delete(key)
}

function rememberInput(ctx, original, translated) {
  const previous = ctx.inputOriginals.get(translated)
  if (previous !== undefined) dropInputMap(ctx, translated)
  if (previous !== undefined && previous !== original) {
    ctx.inputOriginals.set(translated, null)
    ctx.inputChars += translated.length
  } else {
    ctx.inputOriginals.set(translated, original)
    ctx.inputChars += original.length + translated.length
  }
  while (ctx.inputOriginals.size > MAX_CACHE || ctx.inputChars > MAX_CACHE_CHARS) {
    const oldest = ctx.inputOriginals.keys().next().value
    if (oldest === undefined) break
    dropInputMap(ctx, oldest)
  }
}

function dropOutput(ctx, key) {
  const old = ctx.outputCache.get(key)
  if (old) ctx.outputChars -= key.length + (old.text?.length || 0)
  ctx.outputCache.delete(key)
}

function putOutput(ctx, key, entry) {
  if (ctx.outputCache.has(key)) dropOutput(ctx, key)
  ctx.outputCache.set(key, entry)
  ctx.outputChars += key.length + (entry.text?.length || 0)
  while (ctx.outputCache.size > MAX_CACHE || ctx.outputChars > MAX_CACHE_CHARS) {
    const oldest = ctx.outputCache.keys().next().value
    if (oldest === undefined || oldest === key) break
    const timer = ctx.outputTimers.get(oldest)
    if (timer) {
      timer.cancel()
      ctx.outputTimers.delete(oldest)
    }
    dropOutput(ctx, oldest)
  }
}

function cancelOutputTimers(ctx) {
  for (const timer of ctx.outputTimers.values()) timer.cancel()
  ctx.outputTimers.clear()
}

async function finishOutput(ctx, $, text, built) {
  const { cfg } = ctx
  if (!cfg.enabled || !cfg.translateOutput) return
  try {
    const raw = await translateText($, cfg, {
      text: built.template,
      target: cfg.displayLanguage,
      purpose: 'reply',
    })
    const translated = restoreTemplate(raw, built)
    const current = ctx.outputCache.get(text)
    if (!current || current.state !== 'pending') return
    putOutput(ctx, text, { state: 'done', text: translated, built })
    ctx.outputWarned = false
    try {
      $.ui.invalidate('ui.render')
    } catch {
      // 会话已经关闭/界面重载时忽略
    }
  } catch {
    const current = ctx.outputCache.get(text)
    if (current && current.state === 'pending') {
      putOutput(ctx, text, { state: 'error', built })
    }
    if (!ctx.outputWarned) {
      ctx.outputWarned = true
      try {
        $.ui.toast(OUTPUT_FAILED)
      } catch {
        // 没有界面时忽略
      }
    }
  }
}

function scheduleOutput(ctx, $, text, built) {
  const { cfg } = ctx
  if (!cfg.enabled || !cfg.translateOutput) return
  if (ctx.outputCache.has(text)) return
  // 流式回复不断变长：新文本是旧文本的延续时，取消旧文本的防抖任务，只翻最后的完整稿
  for (const [old, timer] of [...ctx.outputTimers]) {
    if (old !== text && (text.startsWith(old) || old.startsWith(text))) {
      timer.cancel()
      ctx.outputTimers.delete(old)
      dropOutput(ctx, old)
    }
  }
  putOutput(ctx, text, { state: 'pending', built })
  const timer = $.clock.after(DEBOUNCE_MS, () => {
    ctx.outputTimers.delete(text)
    const entry = ctx.outputCache.get(text)
    if (!entry || entry.state !== 'pending') return
    void finishOutput(ctx, $, text, entry.built)
  })
  ctx.outputTimers.set(text, timer)
}

function checkProtectedCjk(ctx, $, built) {
  if (!built.protectedCjk || ctx.cfg.protectedCjk === 'allow') return null
  if (ctx.cfg.protectedCjk === 'block') return { drop: PROTECTED_CJK_BLOCKED }
  if (!ctx.protectedWarned) {
    ctx.protectedWarned = true
    try {
      $.ui.toast(PROTECTED_CJK_WARN)
    } catch {
      // 没有界面时忽略
    }
  }
  return null
}

export function register(on, options = {}) {
  const cfg = normalizeConfig(options)
  const ctx = {
    cfg,
    outputCache: new Map(),
    outputTimers: new Map(),
    inputOriginals: new Map(),
    inputChars: 0,
    outputChars: 0,
    outputWarned: false,
    protectedWarned: false,
    activeTurns: new Set(),
    turnGrace: false,
    turnGraceTimer: null,
  }


  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) ctx.activeTurns.add(e.turnId)
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) {
      ctx.activeTurns.delete(e.turnId)
      if (e.answer) {
        ctx.turnGrace = true
        if (ctx.turnGraceTimer) ctx.turnGraceTimer.cancel()
        ctx.turnGraceTimer = $.clock.after(5000, () => {
          ctx.turnGrace = false
          ctx.turnGraceTimer = null
        })
      }
    }
    return next(e)
  })

  // 用户输入：成功译成英文并通过校验才进入会话；失败或残留中文一律阻止发送
  on('prompt.submit', async ($, e, next) => {
    if (!cfg.enabled || !cfg.translateInput) return next(e)
    if (!isUserPrompt(e.origin)) return next(e)
    if (e.command || e.isMeta) return next(e)
    const text = typeof e.text === 'string' ? e.text : ''
    if (!text.trim() || isCommandLike(text)) return next(e)
    const built = buildTemplate(text)
    const blocked = checkProtectedCjk(ctx, $, built)
    if (blocked) return blocked
    if (!built.hasCjkProse) return next(e)

    let raw
    try {
      raw = await translateText($, cfg, { text: built.template, target: 'en', purpose: 'prompt' })
    } catch {
      return { drop: INPUT_FAILED }
    }
    let translated
    try {
      translated = restoreTemplate(raw, built, { requireEnglish: true })
    } catch {
      return { drop: INPUT_INVALID }
    }
    rememberInput(ctx, text, translated)
    return next({ ...e, text: translated })
  }).catch(($, e, next) => (next.called ? next(e) : { drop: INPUT_FAILED }))

  // 用户消息行：实时会话里显示回原来的中文，模型历史和存储仍是英文
  on('ui.render', { component: 'UserMessage' }, async ($, e, next) => {
    if (!cfg.enabled || !cfg.translateInput) return next(e)
    const origin = e.props?.origin
    if (!isUserPrompt(origin)) return next(e)
    const text = typeof e.props?.text === 'string' ? e.props.text : ''
    const original = ctx.inputOriginals.get(text)
    if (typeof original !== 'string') return next(e)
    return next({ ...e, props: { ...e.props, text: original } })
  })

  // 助手回复正文：只改显示，不碰 session.append / transcript；英文原文写缓存，成功后刷新 UI
  on('ui.render', { component: 'AssistantMessage' }, async ($, e, next) => {
    if (!cfg.enabled || !cfg.translateOutput) return next(e)
    const text = typeof e.props?.text === 'string' ? e.props.text : ''
    if (!text.trim()) return next(e)
    const built = buildTemplate(text)
    if (!built.hasProse || !built.hasLatinProse) return next(e)
    if (!cfg.translateHistory && ctx.activeTurns.size === 0 && !ctx.turnGrace) return next(e)

    if (!ctx.outputCache.has(text)) scheduleOutput(ctx, $, text, built)
    const entry = ctx.outputCache.get(text)
    if (!entry || entry.state !== 'done') return next(e)
    return next({ ...e, props: { ...e.props, text: entry.text } })
  })

  on('session.end', async ($, e, next) => {
    cancelOutputTimers(ctx)
    if (ctx.turnGraceTimer) {
      ctx.turnGraceTimer.cancel()
      ctx.turnGraceTimer = null
    }
    ctx.activeTurns.clear()
    return next(e)
  })
}
