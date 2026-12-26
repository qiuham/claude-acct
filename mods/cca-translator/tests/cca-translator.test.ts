import { expect, mock, test } from 'claude-code/testing'
import { buildTemplate, restoreTemplate, splitProtected, splitTextSegments, hashNorm, normalizeFullwidth, hasScriptCjk } from '../hooks/text.js'

type Body = {
  protocol?: number
  target: string
  purpose: string
  proxy?: string
  context?: string[]
  instructions?: string
  segments?: { id: string; text: string; previousOutput?: string; reason?: string }[]
}

function mockTranslate(on: any, calls: { argv: string[]; body: Body }[], answer: (body: Body, index: number) => { segments?: { id: string; text: string }[]; text?: string; code?: string; status?: number } | string) {
  let index = 0
  on('process.run', async (_$: any, e: any) => {
    const body = JSON.parse(String(e.init?.stdin || '{}')) as Body
    calls.push({ argv: [...e.argv], body })
    const got = answer(body, index++)
    if (typeof got === 'string') {
      if (body.segments) {
        return { value: { exitCode: 0, stdout: JSON.stringify({ protocol: 1, segments: body.segments.map(s => ({ id: s.id, text: got })) }), stderr: '' } }
      }
      return { value: { exitCode: 0, stdout: JSON.stringify({ text: got }), stderr: '' } }
    }
    if (got.code) {
      return { value: { exitCode: 1, stdout: '', stderr: JSON.stringify({ code: got.code, status: got.status || 0 }) } }
    }
    if (body.segments) {
      return { value: { exitCode: 0, stdout: JSON.stringify({ protocol: 1, segments: got.segments || [] }), stderr: '' } }
    }
    return { value: { exitCode: 0, stdout: JSON.stringify({ text: got.text || '' }), stderr: '' } }
  })
}

function capturePrompt(on: any, submitted: string[]) {
  on('prompt.submit', (_$: any, e: any) => {
    submitted.push(String(e.text || ''))
    return { text: e.text }
  })
}

function drawText(on: any) {
  on('ui.render', (_$: any, e: any) => ({
    type: 'Text',
    props: {},
    children: [String(e.props?.text ?? '')],
  }))
}

async function appendUser($: any, uuid: string, text: string, origin: any = { kind: 'composer' }) {
  return $.session.append({
    message: { type: 'user', content: [{ type: 'text', text }] },
    door: 'prompt',
    origin,
    uuid,
  })
}

async function appendAssistant($: any, uuid: string, text: string) {
  return $.session.append({
    message: { type: 'assistant', content: [{ type: 'text', text }] },
    door: 'response',
    origin: { kind: 'model', model: 'test' },
    uuid,
  })
}

test('中文输入翻译成英文并绑定 UUID，UserMessage 显示中文', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const submitted: string[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'Please check the file' })) }))
  capturePrompt(on, submitted)
  drawText(on)
  const result: any = await $.prompt.submit({ text: '请检查文件', origin: { kind: 'composer' }, asUser: true })
  expect(result.text).toBe('Please check the file')
  expect(submitted).toEqual(['Please check the file'])
  expect(calls.length).toBe(1)
  expect(calls[0].argv).not.toContain('--proxy')
  expect(calls[0].body.proxy).toBe('inherit')
  await appendUser($, 'u1', 'Please check the file')
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'Please check the file', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await ui.find({ type: 'Text', text: '请检查文件' })).toBeDefined()
})

test('proxy=none 显式直连，不继承环境代理', { options: { proxy: 'none' } }, async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'OK' })) }))
  capturePrompt(on, [])
  await $.prompt.submit({ text: '你好', origin: { kind: 'composer' }, asUser: true })
  expect(calls[0].body.proxy).toBe('none')
})

test('proxy 通过 stdin JSON 传递，不进 argv', { options: { proxy: 'http://user:pass@host:7897' } }, async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'OK' })) }))
  capturePrompt(on, [])
  await $.prompt.submit({ text: '你好', origin: { kind: 'composer' }, asUser: true })
  expect(calls[0].argv.join(' ')).not.toContain('user:pass')
  expect(calls[0].body.proxy).toBe('http://user:pass@host:7897')
})

test('同译文不同原文按 UUID 绑定，不串文', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'Continue' })) }))
  capturePrompt(on, [])
  drawText(on)
  await $.prompt.submit({ text: '继续', origin: { kind: 'composer' }, asUser: true })
  await appendUser($, 'u1', 'Continue')
  await $.prompt.submit({ text: '接着做', origin: { kind: 'composer' }, asUser: true })
  await appendUser($, 'u2', 'Continue')
  const ui1 = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'Continue', origin: { kind: 'composer' }, isExpanded: true },
  })
  const ui2 = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u2',
    props: { text: 'Continue', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await ui1.find({ type: 'Text', text: '继续' })).toBeDefined()
  expect(await ui2.find({ type: 'Text', text: '接着做' })).toBeDefined()
})

test('纯英文直通记录 passthrough，不被之后的中文译文劫持', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'Fix it.' })) }))
  capturePrompt(on, [])
  drawText(on)
  await $.prompt.submit({ text: 'Fix it.', origin: { kind: 'composer' }, asUser: true })
  await appendUser($, 'u-en', 'Fix it.')
  await $.prompt.submit({ text: '修一下', origin: { kind: 'composer' }, asUser: true })
  await appendUser($, 'u-zh', 'Fix it.')
  const en = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u-en',
    props: { text: 'Fix it.', origin: { kind: 'composer' }, isExpanded: true },
  })
  const zh = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u-zh',
    props: { text: 'Fix it.', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await en.find({ type: 'Text', text: 'Fix it.' })).toBeDefined()
  expect(await zh.find({ type: 'Text', text: '修一下' })).toBeDefined()
})

test('同译文并发 pending 不串绑（ambiguous 回退英文）', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'Go' })) }))
  capturePrompt(on, [])
  drawText(on)
  await $.prompt.submit({ text: '走', origin: { kind: 'composer' }, asUser: true })
  await $.prompt.submit({ text: '前进', origin: { kind: 'composer' }, asUser: true })
  await appendUser($, 'u1', 'Go')
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'Go', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await ui.find({ type: 'Text', text: 'Go' })).toBeDefined()
})

test('turn.complete 后翻译最终回复并显示中文，重绘 5 秒后仍中文', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: '你好世界' })) }))
  drawText(on)
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.turn.start({ text: 'hello', turnId: 't1' })
  await appendAssistant($, 'a1', 'Hello world')
  await $.turn.complete({ answer: 'Hello world', durationMs: 10, isAborted: false, turnId: 't1', reason: 'answer' })
  await clock.advance(0)
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a1',
    props: { text: 'Hello world', isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: '你好世界' })).toBeDefined()
  await clock.advance(10000)
  await ui.redraw({ text: 'Hello world', isFirstOfReply: true })
  expect(await ui.find({ type: 'Text', text: '你好世界' })).toBeDefined()
})

test('ESC aborted 最终正文也会翻译并缓存', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: '部分中文' })) }))
  drawText(on)
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.turn.start({ text: 'hello', turnId: 't2' })
  await appendAssistant($, 'a2', 'Partial English')
  await $.turn.complete({ answer: 'Partial English', durationMs: 10, isAborted: true, turnId: 't2', reason: 'aborted' })
  await clock.advance(0)
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a2',
    props: { text: 'Partial English', isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: '部分中文' })).toBeDefined()
})

test('占位符乱序允许但未知 token 拒絕', async () => {
  const parts = splitProtected('把 `a.py` 移到 `b.py`')
  expect(parts.filter(p => p.protected).map(p => p.kind)).toEqual(['inline_code', 'inline_code'])
  const built = buildTemplate('把 `a.py` 移到 `b.py`', 'X')
  const [t0, t1] = built.slots.map(slot => slot.token)
  expect(restoreTemplate(`Move ${t1} before ${t0}`, built)).toBe('Move `b.py` before `a.py`')
  expect(() => restoreTemplate(`Move ${t1} before ${t0} [[CCA:v1:BAD:9]]`, built)).toThrow(/unknown placeholder/)
})

test('翻译结果校验失败只 repair 失败片段，最终成功', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  capturePrompt(on, [])
  mockTranslate(on, calls, (body, index) => {
    const seg = body.segments![0]
    const tokens = seg.text.match(/\[\[[^\]]+\]\]/g) || []
    if (index === 0) return { segments: [{ id: seg.id, text: 'Please check' }] }
    expect(seg.previousOutput).toBe('Please check')
    expect(seg.reason).toContain('placeholder')
    return { segments: [{ id: seg.id, text: `Please check ${tokens[0]}` }] }
  })
  const result: any = await $.prompt.submit({ text: '请检查 `a.py`', origin: { kind: 'composer' }, asUser: true })
  expect(result.text).toBe('Please check `a.py`')
  expect(calls.length).toBe(2)
})

test('受保护片段含中文固定阻止发送', async ($, on) => {
  const result: any = await $.prompt.submit({ text: '看 `中文.py`', origin: { kind: 'composer' }, asUser: true })
  expect(result.drop).toBeTruthy()
  expect(result.drop).toContain('行内代码')
})

test('全角标点归一化，英文门禁只拦真正 CJK', async ($, on) => {
  expect(normalizeFullwidth('Please check，done（ok）')).toBe('Please check,done(ok)')
  expect(hasScriptCjk('，。！？')).toBeFalsy()
  expect(hasScriptCjk('中文')).toBeTruthy()
  const built = buildTemplate('请检查', 'PUNCT')
  expect(restoreTemplate('Please check，done', built, { requireEnglish: true })).toBe('Please check,done')
  expect(() => restoreTemplate('Please check 中文', built, { requireEnglish: true })).toThrow(/CJK/)
})

test('长文本按段落分块，处理错误时回退英文', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  mockTranslate(on, [], (_body) => ({ code: 'timeout' }))
  drawText(on)
  const long = ('Long English paragraph. '.repeat(120)).trim()
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.turn.start({ text: 'hello', turnId: 't3' })
  await appendAssistant($, 'a3', long)
  await $.turn.complete({ answer: long, durationMs: 10, isAborted: false, turnId: 't3', reason: 'answer' })
  await clock.advance(0)
  await clock.advance(1500)
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a3',
    props: { text: long, isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: long })).toBeDefined()
})

test('持久化恢复：重新加载后按 UUID 显示中文且不请求翻译', async ($, on) => {
  let sid = ''
  try { sid = await (($ as any).session?.id?.() ?? '') } catch { sid = '' }
  const id = sid || 'default'
  const store = {
    [`session:${hashNorm(id)}`]: {
      version: 1, hashAlgo: 'sha256-norm-v1', lang: 'zh-Hans', sessionId: id, updatedAt: Date.now(),
      inputs: { u1: { original: '恢复中文', translatedKeyHash: hashNorm('Restore English'), passthrough: false, ambiguous: false, at: 1 } },
      rows: { a1: { blocks: [{ sourceHash: hashNorm('Restore reply'), translation: '恢复回复', at: 1 }], at: 1 } },
      fallbackOutputs: {},
    },
  }
  mock.store(on, store)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => ({ code: 'bad_response' }))
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'Restore English', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: '恢复中文' })).toBeDefined()
  const reply = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a1',
    props: { text: 'Restore reply', isFirstOfReply: true },
  })
  expect(await reply.find({ type: 'Text', text: '恢复回复' })).toBeDefined()
  expect(calls.length).toBe(0)
})

test('恢复会话未触发 session.start 时 render 等待 store 加载并直接显示中文', async ($, on) => {
  let sid = ''
  try { sid = await (($ as any).session?.id?.() ?? '') } catch { sid = '' }
  const id = sid || 'default'
  mock.store(on, {
    [`session:${hashNorm(id)}`]: {
      version: 1, hashAlgo: 'sha256-norm-v1', lang: 'zh-Hans', sessionId: id, updatedAt: Date.now(),
      inputs: { u1: { original: '恢复输入', translatedKeyHash: hashNorm('Restored input'), passthrough: false, ambiguous: false, at: Date.now() } },
      rows: { a1: { blocks: [{ sourceHash: hashNorm('Restored reply'), translation: '恢复回复', at: Date.now() }], at: Date.now() } },
      fallbackOutputs: {},
    },
  })
  drawText(on)
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'Restored input', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: '恢复输入' })).toBeDefined()
  const reply = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a1',
    props: { text: 'Restored reply', isFirstOfReply: true },
  })
  expect(await reply.find({ type: 'Text', text: '恢复回复' })).toBeDefined()
})

test('文本保护与边界：路径、Markdown 链接、分段保原文', async () => {
  const parts = splitProtected('看 [文档](https://example.com/a_(b)) 和 src/a.py、and/or、/etc/hosts')
  const protectedTexts = parts.filter(p => p.protected).map(p => p.text)
  expect(protectedTexts).toContain('https://example.com/a_(b)')
  expect(protectedTexts).toContain('src/a.py')
  expect(protectedTexts).toContain('/etc/hosts')
  expect(protectedTexts).not.toContain('and/or')
  const text = '段落一。\n\n段落二。\n\n```js\nconst x = 1\n```\n\n段落三。'
  expect(splitTextSegments(text, 10).join('')).toBe(text)
  expect(normalizeFullwidth('Please check。')).toBe('Please check.')
  const adjacent = splitProtected('请检查src/a.py和[链接](https://example.com/a_(b))以及[x](https://example.com]')
  expect(adjacent.filter(p => p.protected).map(p => p.text)).toEqual([
    'src/a.py', 'https://example.com/a_(b)', 'https://example.com',
  ])
})

test('多段翻译保留段落换行，不把空白 strip 掉', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const submitted: string[] = []
  capturePrompt(on, submitted)
  mockTranslate(on, calls, (body) => ({
    segments: (body.segments || []).map(s => ({ id: s.id, text: 'English ' + s.id })),
  }))
  const long = '请检查' + '甲'.repeat(1400) + '\n\n' + '请查看' + '乙'.repeat(1400)
  const result: any = await $.prompt.submit({ text: long, origin: { kind: 'composer' }, asUser: true })
  expect(calls.length).toBe(1)
  expect(calls[0].body.segments!.length).toBe(2)
  expect(result.text).toBe('English s0\n\nEnglish s1')
})

test('render 早于 session.append 时用唯一 pending 显示中文', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const submitted: string[] = []
  capturePrompt(on, submitted)
  mockTranslate(on, calls, () => 'Please wait')
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.prompt.submit({ text: '请稍等', origin: { kind: 'composer' }, asUser: true })
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'pending-id',
    props: { text: 'Please wait', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: '请稍等' })).toBeDefined()
})

test('UUID 精确命中但译文 hash 不匹配时不显示旧原文', async ($, on) => {
  let sid = ''
  try { sid = await (($ as any).session?.id?.() ?? '') } catch { sid = '' }
  const id = sid || 'default'
  mock.store(on, {
    [`session:${hashNorm(id)}`]: {
      version: 1, hashAlgo: 'sha256-norm-v1', lang: 'zh-Hans', sessionId: id, updatedAt: Date.now(),
      inputs: { u1: { original: '旧中文', translatedKeyHash: hashNorm('Old English'), passthrough: false, ambiguous: false, at: Date.now() } },
      rows: {}, fallbackOutputs: {},
    },
  })
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'New English', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: 'New English' })).toBeDefined()
  expect(await user.find({ type: 'Text', text: '旧中文' })).toBeUndefined()
})

test('优先使用已绑定 UUID：hash 不匹配时不跌落到 pending', async ($, on) => {
  let sid = ''
  try { sid = await (($ as any).session?.id?.() ?? '') } catch { sid = '' }
  const id = sid || 'default'
  mock.store(on, {
    [`session:${hashNorm(id)}`]: {
      version: 1, hashAlgo: 'sha256-norm-v1', lang: 'zh-Hans', sessionId: id, updatedAt: Date.now(),
      inputs: { u1: { original: '旧中文', translatedKeyHash: hashNorm('Old English'), passthrough: false, ambiguous: false, at: Date.now() } },
      rows: {}, fallbackOutputs: {},
    },
  })
  const calls: { argv: string[]; body: Body }[] = []
  capturePrompt(on, [])
  mockTranslate(on, calls, () => 'New English')
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.prompt.submit({ text: '新中文', origin: { kind: 'composer' }, asUser: true })
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u1',
    props: { text: 'New English', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: 'New English' })).toBeDefined()
  expect(await user.find({ type: 'Text', text: '新中文' })).toBeUndefined()
})

test('ESC aborted 且 answer 为空时回退最后可见 row', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: '中止中文' })) }))
  drawText(on)
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.turn.start({ text: 'hello', turnId: 't-empty' })
  await appendAssistant($, 'a-empty', 'Partial English')
  await $.turn.complete({ answer: '', durationMs: 10, isAborted: true, turnId: 't-empty', reason: 'aborted' })
  await clock.advance(0)
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a-empty',
    props: { text: 'Partial English', isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: '中止中文' })).toBeDefined()
})

test('同一回复中重复文本块各自缓存，不被 inflight 去重漏译', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: '重复中文' })) }))
  drawText(on)
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.turn.start({ text: 'hello', turnId: 't-dup' })
  await appendAssistant($, 'dup-1', 'Same English')
  await appendAssistant($, 'dup-2', 'Same English')
  await $.turn.complete({ answer: 'Same English', durationMs: 10, isAborted: false, turnId: 't-dup', reason: 'answer' })
  await clock.advance(0)
  expect(calls.length).toBe(2)
  for (const id of ['dup-1', 'dup-2']) {
    const ui = await $.ui.mount({
      plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: id,
      props: { text: 'Same English', isFirstOfReply: true },
    })
    expect(await ui.find({ type: 'Text', text: '重复中文' })).toBeDefined()
  }
})

test('跨 session 的 store 记录可用于预览/恢复中文', async ($, on) => {
  let sid = ''
  try { sid = await (($ as any).session?.id?.() ?? '') } catch { sid = '' }
  const id = sid || 'default'
  const other = 'other-session-for-preview'
  mock.store(on, {
    [`session:${hashNorm(other)}`]: {
      version: 1, hashAlgo: 'sha256-norm-v1', lang: 'zh-Hans', sessionId: other, updatedAt: Date.now(),
      inputs: { 'preview-uuid': { original: '预览中文', translatedKeyHash: hashNorm('Preview English'), passthrough: false, ambiguous: false, at: Date.now() } },
      rows: { 'preview-assistant': { blocks: [{ sourceHash: hashNorm('Preview reply'), translation: '预览回复', at: Date.now() }], at: Date.now() } },
      fallbackOutputs: {},
    },
  })
  drawText(on)
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'preview-uuid',
    props: { text: 'Preview English', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: '预览中文' })).toBeDefined()
  const reply = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'preview-assistant',
    props: { text: 'Preview reply', isFirstOfReply: true },
  })
  expect(await reply.find({ type: 'Text', text: '预览回复' })).toBeDefined()
})

test('可见历史回复后台补译并持久化中文', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => '历史中文')
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'old-assistant',
    props: { text: 'Old English reply', isFirstOfReply: true },
  })
  expect(calls.length).toBe(1)
  await clock.advance(0)
  await new Promise(resolve => setTimeout(resolve, 20))
  await clock.advance(10)
  expect(calls.length).toBe(1)
  expect(await ui.find({ type: 'Text', text: '历史中文' })).toBeDefined()
})

test('/cca translate 支持 on/off 与 original/translated 切换', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const submitted: string[] = []
  capturePrompt(on, submitted)
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'Please check' })) }))
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })

  const off: any = await $.command.run({ command: 'cca', args: 'translate off' })
  expect(off.text).toContain('关闭')
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(submitted[0]).toBe('请检查')
  expect(calls.length).toBe(0)

  const onRes: any = await $.command.run({ command: 'cca', args: 'translate on' })
  expect(onRes.text).toContain('开启')
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(submitted[1]).toBe('Please check')
  expect(calls.length).toBe(1)
  await appendUser($, 'u-cmd', 'Please check')
  const user = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'u-cmd',
    props: { text: 'Please check', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await user.find({ type: 'Text', text: '请检查' })).toBeDefined()

  await $.turn.start({ text: 'hi', turnId: 't-cmd' })
  await appendAssistant($, 'a-cmd', 'Original English reply')
  await $.turn.complete({ answer: 'Original English reply', durationMs: 1, isAborted: false, turnId: 't-cmd', reason: 'answer' })
  await clock.advance(0)
  const reply = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a-cmd',
    props: { text: 'Original English reply', isFirstOfReply: true },
  })
  expect(await reply.find({ type: 'Text', text: 'Please check' })).toBeDefined()

  await $.command.run({ command: 'cca', args: 'translate en' })
  await reply.redraw({ text: 'Original English reply', isFirstOfReply: true })
  expect(await reply.find({ type: 'Text', text: 'Original English reply' })).toBeDefined()
  await user.redraw({ text: 'Please check', origin: { kind: 'composer' }, isExpanded: true })
  expect(await user.find({ type: 'Text', text: 'Please check' })).toBeDefined()
  expect(await user.find({ type: 'Text', text: '请检查' })).toBeUndefined()

  await $.command.run({ command: 'cca', args: 'translate zh' })
  await reply.redraw({ text: 'Original English reply', isFirstOfReply: true })
  expect(await reply.find({ type: 'Text', text: 'Please check' })).toBeDefined()
  await user.redraw({ text: 'Please check', origin: { kind: 'composer' }, isExpanded: true })
  expect(await user.find({ type: 'Text', text: '请检查' })).toBeDefined()
})

test('compaction summary 也会翻译并显示中文', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  capturePrompt(on, [])
  mockTranslate(on, calls, () => '摘要中文')
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const summary = 'This session is being continued from a previous conversation. Summary of earlier work.'
  await $.session.append({
    door: 'compaction',
    origin: { kind: 'unclassified' },
    uuid: 'sum-1',
    message: { type: 'user', content: [{ type: 'text', text: summary }] },
  })
  await clock.advance(0)
  await new Promise(resolve => setTimeout(resolve, 20))
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'UserMessage', requestId: 'sum-1',
    props: { text: summary, origin: { kind: 'unclassified' }, isExpanded: true },
  })
  expect(await ui.find({ type: 'Text', text: '摘要中文' })).toBeDefined()
  expect(calls.length).toBe(1)
})

test('/recap 命令输出翻译为中文并支持原文/译文切换', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => '回顾中文')
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const original = 'The task was to reply with ok. Nothing is pending.'
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'CommandOutput', requestId: 'recap-1',
    props: { command: 'recap', args: '', text: original, isErrored: false },
  } as any)
  await clock.advance(0)
  await new Promise(resolve => setTimeout(resolve, 20))
  await clock.advance(10)
  expect(await ui.find({ type: 'Text', text: '回顾中文' })).toBeDefined()
  await $.command.run({ command: 'cca', args: 'translate en' })
  await ui.redraw({ command: 'recap', args: '', text: original, isErrored: false } as any)
  expect(await ui.find({ type: 'Text', text: original })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '回顾中文' })).toBeUndefined()
  await $.command.run({ command: 'cca', args: 'translate zh' })
  await ui.redraw({ command: 'recap', args: '', text: original, isErrored: false } as any)
  expect(await ui.find({ type: 'Text', text: '回顾中文' })).toBeDefined()
})

test('away_summary recap 写入时翻译为中文，原文模式保留英文', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => '上次工作中文摘要')
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const original = 'You were working on the parser and stopped before tests.'
  const zh: any = await $.session.append({
    door: 'notice',
    origin: { kind: 'engine' },
    uuid: 'recap-zh',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: original }] },
  })
  expect(zh.message.content[0].text).toBe('上次工作中文摘要')
  await $.command.run({ command: 'cca', args: 'translate en' })
  const en: any = await $.session.append({
    door: 'notice',
    origin: { kind: 'engine' },
    uuid: 'recap-en',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: original }] },
  })
  expect(en.message.content[0].text).toBe(original)
  expect(calls.length).toBe(1)
})

test('turn.step 流式翻译中文输出，同时 transcript 恢复英文', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({
      id: s.id,
      text: s.text.includes('Second') ? '第二句。' : '你好世界。 ',
    })),
  }))
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  on('turn.step', async function* ($: any, e: any) {
    yield { kind: 'text', index: 0, text: 'Hello' }
    yield { kind: 'text', index: 0, text: ' world, this is a long enough first sentence. ' }
    yield { kind: 'text', index: 0, text: 'Second sentence.' }
    return { turnId: e.turnId, index: e.index, answer: 'Hello world, this is a long enough first sentence. Second sentence.', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'hi', turnId: 't-stream' })
  const stream = $.turn.step({ turnId: 't-stream', index: 0, model: 'test', messageCount: 1 })
  const chunks: any[] = []
  for await (const chunk of stream) chunks.push(chunk)
  const translated = chunks.filter(c => c && c.kind === 'text').map(c => c.text).join('')
  expect(translated).toBe('你好世界。第二句。')
  const preview = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a-stream',
    props: { text: 'Hello world, this is a long enough first sentence. Second sentence.', isFirstOfReply: true },
  })
  expect(await preview.find({ type: 'Text', text: '你好世界。第二句。' })).toBeDefined()
  await preview.unmount()
  const appended: any = await $.session.append({
    door: 'response',
    origin: { kind: 'model', model: 'test' },
    uuid: 'a-stream',
    message: { type: 'assistant', content: [{ type: 'text', text: translated }] },
  })
  expect(appended.message.content[0].text).toBe('Hello world, this is a long enough first sentence. Second sentence.')
  const countAfterStream = calls.length
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a-stream',
    props: { text: 'Hello world, this is a long enough first sentence. Second sentence.', isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: '你好世界。第二句。' })).toBeDefined()
  expect(calls.length).toBe(countAfterStream)
})

test('流式后关闭翻译，session.append 仍还原英文原稿', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => '中文译文')
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.step', async function* ($: any, e: any) {
    yield { kind: 'text', index: 0, text: 'Original English sentence for restoration.' }
    return { turnId: e.turnId, index: e.index, answer: 'Original English sentence for restoration.', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'hi', turnId: 't-off' })
  const stream = $.turn.step({ turnId: 't-off', index: 0, model: 'test', messageCount: 1 })
  let translated = ''
  for await (const chunk of stream) if (chunk && chunk.kind === 'text') translated += chunk.text
  expect(translated).toBe('中文译文')
  await $.command.run({ command: 'cca', args: 'translate off' })
  const appended: any = await $.session.append({
    door: 'response',
    origin: { kind: 'model', model: 'test' },
    uuid: 'a-off',
    message: { type: 'assistant', content: [{ type: 'text', text: translated }] },
  })
  expect(appended.message.content[0].text).toBe('Original English sentence for restoration.')
})

test('流式多 text block 按 index 顺序输出', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: s.text.includes('Beta') ? '乙' : '甲' })),
  }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.step', async function* ($: any, e: any) {
    yield { kind: 'text', index: 0, text: 'Alpha' }
    yield { kind: 'text', index: 1, text: 'Beta' }
    return { turnId: e.turnId, index: e.index, answer: 'AlphaBeta', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'hi', turnId: 't-multi' })
  const stream = $.turn.step({ turnId: 't-multi', index: 0, model: 'test', messageCount: 1 })
  const out: { index: number; text: string }[] = []
  for await (const chunk of stream) {
    if (chunk && chunk.kind === 'text') out.push({ index: chunk.index, text: chunk.text })
  }
  expect(out).toEqual([{ index: 0, text: '甲' }, { index: 1, text: '乙' }])
})

test('流式翻译不因代码里的 ** / __ 卡住', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({
      id: s.id,
      text: s.text.includes('After') ? '第二段中文。' : '第一句中文。',
    })),
  }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.step', async function* ($: any, e: any) {
    yield { kind: 'text', index: 0, text: 'First long sentence that should be translated without getting stuck because of later code. ' }
    yield { kind: 'text', index: 0, text: '```python\n' }
    yield { kind: 'text', index: 0, text: 'def f(**kwargs):\n    return foo__bar\n```\n\n' }
    yield { kind: 'text', index: 0, text: 'After the code block this final paragraph should also be translated.\n\n' }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'hi', turnId: 't-code' })
  const stream = $.turn.step({ turnId: 't-code', index: 0, model: 'test', messageCount: 1 })
  let out = ''
  for await (const chunk of stream) if (chunk && chunk.kind === 'text') out += chunk.text
  expect(out).toContain('第一句中文。')
  expect(out).toContain('第二段中文。')
  expect(out).toContain('**kwargs')
  expect(out).toContain('foo__bar')
  expect(calls.length).toBe(2)
})

test('流式部分失败块在重试期间保留中文预览', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body, index) => {
    if (index === 0) {
      return { segments: body.segments?.map(s => ({ id: s.id, text: '第一句中文。' })) }
    }
    return { code: 'auth' }
  })
  drawText(on)
  on('ui.toast', () => ({ value: undefined }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.step', async function* ($: any, e: any) {
    yield { kind: 'text', index: 0, text: 'First long sentence that should translate successfully. ' }
    yield { kind: 'text', index: 0, text: 'Second sentence that will fail translation.' }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'hi', turnId: 't-partial' })
  const stream = $.turn.step({ turnId: 't-partial', index: 0, model: 'test', messageCount: 1 })
  let translated = ''
  for await (const chunk of stream) if (chunk && chunk.kind === 'text') translated += chunk.text
  expect(translated).toContain('第一句中文。')
  expect(translated).toContain('Second sentence that will fail translation.')
  const original = 'First long sentence that should translate successfully. Second sentence that will fail translation.'
  const appended: any = await $.session.append({
    door: 'response',
    origin: { kind: 'model', model: 'test' },
    uuid: 'a-partial',
    message: { type: 'assistant', content: [{ type: 'text', text: translated }] },
  })
  expect(appended.message.content[0].text).toBe(original)
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a-partial',
    props: { text: original, isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: translated })).toBeDefined()
})

test('summary 行也会补译中文（isSummary 且无 requestId）', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => '摘要中文')
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'hi', turnId: 't-summary' })
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage',
    props: { text: 'All tests pass now and I will commit next.', isFirstOfReply: true, isSummary: true },
  } as any)
  await clock.advance(0)
  await new Promise(resolve => setTimeout(resolve, 20))
  await clock.advance(10)
  expect(await ui.find({ type: 'Text', text: '摘要中文' })).toBeDefined()
})

test('session.end 后 renderSession 重新读取新 session id', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  let sid = 'session-one'
  let idCalls = 0
  on('session.id', () => {
    idCalls += 1
    return { value: sid }
  })
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('session.end', () => ({ sessionId: sid }))
  mockTranslate(on, [], () => '译文')
  drawText(on)
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const ui1 = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'r1',
    props: { text: 'First session text', isFirstOfReply: true },
  })
  expect(idCalls).toBeGreaterThan(0)
  const before = idCalls
  sid = 'session-two'
  await $.session.end({} as any)
  const ui2 = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'r2',
    props: { text: 'Second session text', isFirstOfReply: true },
  })
  expect(idCalls).toBeGreaterThan(before)
  await ui1.unmount()
  await ui2.unmount()
})

test('recap 内存滚动上下文每次翻译注入，repair 不携带 context', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const files = new Map<string, string>()
  const readPaths: string[] = []
  const writePaths: string[] = []
  mockTranslate(on, calls, (body) => {
    const text = body.segments?.[0]?.text || ''
    if (text.includes('Project uses')) return '项目摘要'
    if (body.segments?.[0]?.previousOutput !== undefined) {
      const token = (text.match(/\[\[CCA:v1:[^\]]+\]\]/) || [])[0] || ''
      return `Please check ${token}`
    }
    return '检查'
  })
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('session.end', () => ({ sessionId: 's-ctx' }))
  on('session.id', () => ({ value: 's-ctx' }))
  const normPath = (p: any) => {
    const text = String(p || '')
    const index = text.lastIndexOf('.claude/translator/')
    return index >= 0 ? text.slice(index) : text
  }
  on('fs.read', (_$: any, e: any) => {
    const key = normPath(e.path)
    readPaths.push(key)
    return { value: files.get(key) || '' }
  })
  on('fs.write', (_$: any, e: any) => {
    writePaths.push(normPath(e.path))
    files.set(normPath(e.path), e.text)
    return { value: undefined }
  })
  capturePrompt(on, [])
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  files.set('.claude/translator/AGENTS.md', 'Use concise engineering terminology.')
  await $.session.append({
    door: 'notice',
    origin: { kind: 'engine' },
    uuid: 'recap-ctx',
    message: {
      type: 'system',
      name: 'away_summary',
      content: [{ type: 'text', text: 'Project uses the streaming hook in register.js. ```js\nsecret()\n``` [[CCA:v1:abc:0]]' }],
    },
  })
  expect(writePaths).toEqual([])
  expect(calls.length).toBeGreaterThanOrEqual(1)
  expect(calls[0].body.context).toBeUndefined()
  expect(calls[0].body.instructions).toBe('Use concise engineering terminology.')
  calls.length = 0
  readPaths.length = 0
  const submitted: any = await $.prompt.submit({
    text: '请检查 /tmp/a.py',
    origin: { kind: 'composer' },
    asUser: true,
  })
  expect(submitted.text).toBe('Please check /tmp/a.py')
  expect(calls.length).toBe(2)
  expect(calls[0].body.context).toEqual(['Project uses the streaming hook in register.js.'])
  expect(calls[0].body.instructions).toBe('Use concise engineering terminology.')
  expect(readPaths.filter(p => p === '.claude/translator/AGENTS.md').length).toBeGreaterThanOrEqual(1)
  expect(readPaths).not.toContain('.claude/translator/recap.md')
  expect(calls[1].body.segments?.[0]?.previousOutput).toBeDefined()
  expect(calls[1].body.context).toBeUndefined()
  expect(calls[1].body.instructions).toBeUndefined()
  await $.session.end({} as any)
  calls.length = 0
  readPaths.length = 0
  await $.prompt.submit({ text: '再检查', origin: { kind: 'composer' }, asUser: true })
  expect(calls.length).toBeGreaterThan(0)
  expect(calls[0].body.context).toBeUndefined()
  expect(calls[0].body.instructions).toBe('Use concise engineering terminology.')
  expect(readPaths).toContain('.claude/translator/AGENTS.md')
})

test('AGENTS.md 每次翻译重新读取，recap 随 away_summary 更新', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const files = new Map<string, string>([
    ['.claude/translator/AGENTS.md', 'First instruction.'],
  ])
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: body.target === 'en' ? 'Please check.' : '摘要中文。' })),
  }))
  capturePrompt(on, [])
  const normPath = (p: any) => {
    const text = String(p || '')
    const index = text.lastIndexOf('.claude/translator/')
    return index >= 0 ? text.slice(index) : text
  }
  on('fs.read', (_$: any, e: any) => ({ value: files.get(normPath(e.path)) || '' }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const recap = (text: string) => $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: `recap-${text}`,
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text }] },
  })
  await recap('First recap.')
  calls.length = 0
  await $.prompt.submit({ text: '请检查一', origin: { kind: 'composer' }, asUser: true })
  const firstPrompts = calls.filter(call => call.body.target === 'en')
  expect(firstPrompts.length).toBe(1)
  expect(firstPrompts[0].body.instructions).toBe('First instruction.')
  expect(firstPrompts[0].body.context).toEqual(['First recap.'])
  files.set('.claude/translator/AGENTS.md', 'Second instruction.')
  await recap('Second recap.')
  calls.length = 0
  await $.prompt.submit({ text: '请检查二', origin: { kind: 'composer' }, asUser: true })
  const prompts = calls.filter(call => call.body.target === 'en')
  expect(prompts.length).toBe(1)
  expect(prompts[0].body.instructions).toBe('Second instruction.')
  expect(prompts[0].body.context).toEqual(['Second recap.'])
})

test('上下文导致 bad_response 时去掉 context 和 instructions 重试一次', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const files = new Map<string, string>([
    ['.claude/translator/AGENTS.md', 'Use concise terms.'],
  ])
  let enCalls = 0
  mockTranslate(on, calls, (body) => {
    if (body.target === 'en' && enCalls++ === 0) return { code: 'bad_response' }
    return { segments: body.segments?.map(s => ({ id: s.id, text: body.target === 'en' ? 'Please check.' : '摘要。' })) }
  })
  capturePrompt(on, [])
  const normPath = (p: any) => {
    const text = String(p || '')
    const index = text.lastIndexOf('.claude/translator/')
    return index >= 0 ? text.slice(index) : text
  }
  on('fs.read', (_$: any, e: any) => ({ value: files.get(normPath(e.path)) || '' }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-retry',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'Rolling recap.' }] },
  })
  calls.length = 0
  const result: any = await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(result.text).toBe('Please check.')
  const attempts = calls.filter(call => call.body.target === 'en')
  expect(attempts.length).toBe(2)
  expect(attempts[0].body.context).toEqual(['Rolling recap.'])
  expect(attempts[0].body.instructions).toBe('Use concise terms.')
  expect(attempts[1].body.context).toBeUndefined()
  expect(attempts[1].body.instructions).toBeUndefined()
})

test('翻译关闭时 away_summary 仍更新内存 recap，重新开启后注入', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({ segments: body.segments?.map(s => ({ id: s.id, text: 'Please check.' })) }))
  capturePrompt(on, [])
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.command.run({ command: 'cca', args: 'translate off' })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-off',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'Recap updated while translation is disabled.' }] },
  })
  expect(calls.length).toBe(0)
  await $.command.run({ command: 'cca', args: 'translate on' })
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(calls.length).toBe(1)
  expect(calls[0].body.context).toEqual(['Recap updated while translation is disabled.'])
})

test('翻译关闭期间收到 away_summary 后开启仍能加载已持久化缓存', { options: { enabled: false } }, async ($, on) => {
  let sid = ''
  try { sid = await (($ as any).session?.id?.() ?? '') } catch { sid = '' }
  const id = sid || 'default'
  const store = {
    [`session:${hashNorm(id)}`]: {
      version: 1, hashAlgo: 'sha256-norm-v1', lang: 'zh-Hans', sessionId: id, updatedAt: Date.now(),
      inputs: {},
      rows: { a1: { blocks: [{ sourceHash: hashNorm('Restore reply'), translation: '恢复回复', at: 1 }], at: 1 } },
      fallbackOutputs: {},
    },
  }
  mock.store(on, store)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => ({ code: 'bad_response' }))
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-disabled',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'Disabled recap.' }] },
  })
  await $.command.run({ command: 'cca', args: 'translate on' })
  const reply = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AssistantMessage', requestId: 'a1',
    props: { text: 'Restore reply', isFirstOfReply: true },
  })
  expect(await reply.find({ type: 'Text', text: '恢复回复' })).toBeDefined()
  expect(calls.length).toBe(0)
})

test('away_summary 清理后为空时清空旧内存 recap', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: body.target === 'en' ? 'Please check.' : '摘要。' })),
  }))
  capturePrompt(on, [])
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const recap = (text: string) => $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: `recap-${text}`,
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text }] },
  })
  await recap('old recap')
  await recap('```js\nonlyCode()\n``` [[CCA:v1:abc:0]]')
  calls.length = 0
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(calls.length).toBe(1)
  expect(calls[0].body.context).toBeUndefined()
})

test('post_turn_summary 不覆盖内存回顾上下文', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: body.target === 'en' ? 'Please check.' : '摘要。' })),
  }))
  capturePrompt(on, [])
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-away',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'away summary recap' }] },
  })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-post',
    message: { type: 'system', name: 'post_turn_summary', content: [{ type: 'text', text: 'Per-turn summary should not replace recap.' }] },
  })
  calls.length = 0
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(calls.length).toBe(1)
  expect(calls[0].body.context).toEqual(['away summary recap'])
})

test('文件读取卡住时超时跳过上下文', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => ({ segments: [{ id: 's0', text: 'Please check.' }] }))
  capturePrompt(on, [])
  on('fs.read', () => new Promise(() => {}))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const pending: Promise<any> = $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  await clock.advance(0)
  await clock.advance(1300)
  const result = await pending
  expect(result.text).toBe('Please check.')
  expect(calls.length).toBe(1)
  expect(calls[0].body.context).toBeUndefined()
  expect(calls[0].body.instructions).toBeUndefined()
})

test('每轮回复翻译也读取最新 recap 与 AGENTS', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const files = new Map<string, string>([
    ['.claude/translator/AGENTS.md', 'Prompt instruction.'],
  ])
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: body.target === 'en' ? 'Please check.' : '请检查。' })),
  }))
  capturePrompt(on, [])
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  const normPath = (p: any) => {
    const text = String(p || '')
    const index = text.lastIndexOf('.claude/translator/')
    return index >= 0 ? text.slice(index) : text
  }
  on('fs.read', (_$: any, e: any) => ({ value: files.get(normPath(e.path)) || '' }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-r1',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'Round one recap.' }] },
  })
  calls.length = 0
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(calls[0].body.context).toEqual(['Round one recap.'])
  expect(calls[0].body.instructions).toBe('Prompt instruction.')
  files.set('.claude/translator/AGENTS.md', 'Reply instruction.')
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-r2',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'Round two recap.' }] },
  })
  calls.length = 0
  await $.turn.start({ text: 'hi', turnId: 't-reply' })
  await appendAssistant($, 'a-reply', 'Reply text')
  await $.turn.complete({ answer: 'Reply text', durationMs: 10, isAborted: false, turnId: 't-reply', reason: 'answer' })
  await clock.advance(0)
  await new Promise(resolve => setTimeout(resolve, 30))
  const replyCall = calls.find(call => call.body.target === 'zh-Hans')
  expect(replyCall).toBeDefined()
  expect(replyCall?.body.context).toEqual(['Round two recap.'])
  expect(replyCall?.body.instructions).toBe('Reply instruction.')
})

test('AGENTS.md 支持全局共享、账号级与项目级并合并注入', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u', CLAUDE_CONFIG_DIR: '/home/u/.claude-accounts/ds' })
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => ({ segments: [{ id: 's0', text: 'Please check.' }] }))
  capturePrompt(on, [])
  on('fs.read', (_$: any, e: any) => {
    const path = String(e.path || '')
    if (path === '/home/u/.claude/translator/AGENTS.md') return { value: 'Global shared instruction.' }
    if (path === '/home/u/.claude-accounts/ds/translator/AGENTS.md') return { value: 'Account instruction.' }
    if (path.endsWith('.claude/translator/AGENTS.md')) return { value: 'Project instruction.' }
    return { value: '' }
  })
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  expect(calls.length).toBe(1)
  expect(calls[0].body.instructions).toBe('Global shared instruction.\n\nAccount instruction.\n\nProject instruction.')
})

test('AskUserQuestion 问题与选项翻译为中文并保留结构', async ($, on) => {
  mock.clock(on)
  mock.store(on)
  mock.env(on, { HOME: '/home/u', CLAUDE_CONFIG_DIR: '/home/u/.claude-accounts/ds' })
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: `中文:${s.text}` })),
  }))
  on('fs.read', () => ({ value: '' }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  const questions = [{
    question: 'Which library should we use?',
    header: 'Library',
    options: [
      { label: 'React', description: 'UI library' },
      { label: 'Vue', description: 'Progressive framework' },
    ],
    multiSelect: false,
  }]
  const seenQuestions: any[] = []
  on('ui.render', { component: 'AskUserQuestion' }, async ($: any, e: any, next: any) => {
    seenQuestions.push(e.props?.questions)
    return next(e)
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AskUserQuestion',
    props: { tool: 'AskUserQuestion', questions },
  } as any)
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(calls.length).toBe(1)
  expect(calls[0].body.segments?.map(s => s.text)).toEqual([
    'Which library should we use?', 'Library', 'React', 'UI library', 'Vue', 'Progressive framework',
  ])
  await ui.redraw({ tool: 'AskUserQuestion', questions } as any)
  const last = seenQuestions[seenQuestions.length - 1]
  expect(last[0].question).toBe('中文:Which library should we use?')
  expect(last[0].header).toBe('中文:Library')
  expect(last[0].options[0].label).toBe('中文:React')
  expect(last[0].options[0].description).toBe('中文:UI library')
  expect(last[0].options[1].label).toBe('中文:Vue')
  expect(last[0].multiSelect).toBe(false)
})

test('AGENTS.md 合并时优先保留项目级指令', async ($, on) => {
  mock.store(on)
  mock.env(on, { HOME: '/home/u', CLAUDE_CONFIG_DIR: '/home/u/.claude-accounts/ds' })
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => ({ segments: [{ id: 's0', text: 'Please check.' }] }))
  capturePrompt(on, [])
  on('fs.read', (_$: any, e: any) => {
    const path = String(e.path || '')
    if (path === '/home/u/.claude/translator/AGENTS.md') return { value: 'G'.repeat(1200) }
    if (path.endsWith('.claude/translator/AGENTS.md')) return { value: 'Project rule.' }
    return { value: '' }
  })
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.prompt.submit({ text: '请检查', origin: { kind: 'composer' }, asUser: true })
  const instructions = calls[0].body.instructions || ''
  expect(instructions.endsWith('Project rule.')).toBe(true)
  expect(instructions.length).toBeLessThanOrEqual(1200)
})

test('AskUserQuestion 翻译失败不会在重绘时无限重试', async ($, on) => {
  mock.clock(on)
  mock.store(on)
  mock.env(on, { HOME: '/home/u', CLAUDE_CONFIG_DIR: '/home/u/.claude-accounts/ds' })
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, () => ({ code: 'bad_response' }))
  on('fs.read', () => ({ value: '' }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  const questions = [{
    question: 'Which library should we use?',
    header: 'Library',
    options: [
      { label: 'React', description: 'UI library' },
      { label: 'Vue', description: 'Progressive framework' },
    ],
    multiSelect: false,
  }]
  on('ui.render', { component: 'AskUserQuestion' }, async ($: any, e: any, next: any) => next(e))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AskUserQuestion',
    props: { tool: 'AskUserQuestion', questions },
  } as any)
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(calls.length).toBe(1)
  await ui.redraw({ tool: 'AskUserQuestion', questions } as any)
  await ui.redraw({ tool: 'AskUserQuestion', questions } as any)
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(calls.length).toBe(1)
})

test('AskUserQuestion 自定义中文回答回译为英文', async ($, on) => {
  mock.clock(on)
  mock.store(on)
  mock.env(on, { HOME: '/home/u', CLAUDE_CONFIG_DIR: '/home/u/.claude-accounts/ds' })
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({
      id: s.id,
      text: body.target === 'en' ? 'English custom answer' : `中文:${s.text}`,
    })),
  }))
  on('fs.read', () => ({ value: '' }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  const questions = [{
    question: 'Which option?', header: 'Choice',
    options: [{ label: 'A', description: 'First' }, { label: 'B', description: 'Second' }],
    multiSelect: false,
  }]
  on('tool.run', { tool: 'AskUserQuestion' }, () => ({
    result: { questions, answers: { 'Which option?': '中文自定义回答' }, response: '中文自定义回答' },
  }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const res: any = await $.tool.call({ tool: 'AskUserQuestion', questions })
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(res.result.answers['Which option?']).toBe('English custom answer')
  expect(res.result.response).toBe('English custom answer')
  expect(calls.some(c => c.body.target === 'en')).toBe(true)
})

test('AskUserQuestion 多选数组答案与 annotations 对象也还原/回译', async ($, on) => {
  mock.clock(on)
  mock.store(on)
  mock.env(on, { HOME: '/home/u', CLAUDE_CONFIG_DIR: '/home/u/.claude-accounts/ds' })
  const calls: { argv: string[]; body: Body }[] = []
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({
      id: s.id,
      text: body.target === 'en' ? 'English free text' : `中文:${s.text}`,
    })),
  }))
  on('fs.read', () => ({ value: '' }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  const questions = [{
    question: 'Which library should we use?', header: 'Library',
    options: [
      { label: 'React', description: 'UI library' },
      { label: 'Vue', description: 'Framework' },
    ],
    multiSelect: true,
  }]
  on('tool.run', { tool: 'AskUserQuestion' }, () => ({
    result: {
      questions,
      answers: { '中文:Which library should we use?': ['中文:React', '中文:Vue'] },
      annotations: { '中文:Which library should we use?': { notes: '手写备注' } },
      response: '手写备注',
    },
  }))
  on('ui.render', { component: 'AskUserQuestion' }, async ($: any, e: any, next: any) => next(e))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'AskUserQuestion',
    props: { tool: 'AskUserQuestion', questions },
  } as any)
  await new Promise(resolve => setTimeout(resolve, 30))
  calls.length = 0
  const res: any = await $.tool.call({ tool: 'AskUserQuestion', questions })
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(res.result.answers['Which library should we use?']).toEqual(['React', 'Vue'])
  expect(res.result.annotations['Which library should we use?'].notes).toBe('English free text')
  expect(res.result.response).toBe('English free text')
})

test('每次流式翻译都重新读取 AGENTS.md 并带上内存 recap', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const readPaths: string[] = []
  let agentsReads = 0
  mockTranslate(on, calls, (body) => ({
    segments: body.segments?.map(s => ({ id: s.id, text: s.text.includes('Second') ? '第二句。' : '第一句中文。' })),
  }))
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  const normPath = (p: any) => {
    const text = String(p || '')
    const index = text.lastIndexOf('.claude/translator/')
    return index >= 0 ? text.slice(index) : text
  }
  on('fs.read', (_$: any, e: any) => {
    const key = normPath(e.path)
    readPaths.push(key)
    if (key === '.claude/translator/AGENTS.md') {
      agentsReads += 1
      return { value: `Instruction version ${agentsReads}.` }
    }
    return { value: '' }
  })
  on('turn.step', async function* ($: any, e: any) {
    yield { kind: 'text', index: 0, text: 'First long sentence that should be translated on its own. ' }
    yield { kind: 'text', index: 0, text: 'Second sentence that should also be translated. ' }
    yield { kind: 'text', index: 0, text: 'Third final sentence for the stream test.' }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  await $.session.append({
    door: 'notice', origin: { kind: 'engine' }, uuid: 'recap-stream',
    message: { type: 'system', name: 'away_summary', content: [{ type: 'text', text: 'Streaming recap.' }] },
  })
  calls.length = 0
  readPaths.length = 0
  await $.turn.start({ text: 'hi', turnId: 't-file' })
  const stream = $.turn.step({ turnId: 't-file', index: 0, model: 'test', messageCount: 1 })
  for await (const _chunk of stream) { /* drain */ }
  expect(calls.length).toBeGreaterThanOrEqual(2)
  for (const call of calls) {
    expect(call.body.instructions).toMatch(/^Instruction version \d+\.$/)
    expect(call.body.context).toEqual(['Streaming recap.'])
  }
  expect(new Set(calls.map(c => c.body.instructions)).size).toBeGreaterThan(1)
  expect(readPaths.filter(p => p === '.claude/translator/AGENTS.md').length).toBeGreaterThanOrEqual(calls.length)
  expect(readPaths).not.toContain('.claude/translator/recap.md')
})

test('/cca btw 在 Pane 中翻译显示，不返回 transcript 文本', async ($, on) => {
  const clock = mock.clock(on)
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  capturePrompt(on, [])
  mockTranslate(on, calls, (body) => body.target === 'en' ? 'What is this?' : '这是答案')
  const modelCalls: any[] = []
  on('model.complete', (_$: any, e: any) => {
    modelCalls.push(e)
    return { value: { isAnswered: true, text: 'This is answer', usage: {} } }
  })
  drawText(on)
  on('session.start', (_$: any, e: any) => ({ cwd: e.cwd }))
  await $.session.start({ cwd: '/tmp', surface: 'terminal', isInteractive: true })
  const result: any = await $.command.run({ command: 'cca', args: 'btw 这是什么' })
  expect(result?.text).toBeUndefined()
  await clock.advance(0)
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(modelCalls.length).toBe(1)
  expect(modelCalls[0].prompt).toContain('What is this?')
  const ui = await $.ui.mount({
    plugin: 'cca-translator', surface: 'terminal', component: 'Pane', requestId: 'cca-btw',
    props: { bodyColumns: 80, placement: 'inline', isFocused: true, title: 'btw' },
  } as any)
  expect(await ui.find({ type: 'Text', text: '这是答案' })).toBeDefined()
  await $.command.run({ command: 'cca', args: 'translate en' })
  await ui.redraw({ bodyColumns: 80, placement: 'inline', isFocused: true, title: 'btw' } as any)
  expect(await ui.find({ type: 'Text', text: 'This is answer' })).toBeDefined()
  await $.command.run({ command: 'cca', args: 'translate zh' })
  await ui.redraw({ bodyColumns: 80, placement: 'inline', isFocused: true, title: 'btw' } as any)
  expect(await ui.find({ type: 'Text', text: '这是答案' })).toBeDefined()
})

test('缺少 origin 的 prompt 不翻译不拦截', async ($, on) => {
  mock.store(on)
  const calls: { argv: string[]; body: Body }[] = []
  const submitted: string[] = []
  capturePrompt(on, submitted)
  mockTranslate(on, calls, () => 'Should not run')
  const result: any = await $.prompt.submit({ text: '请检查' })
  expect(result.text).toBe('请检查')
  expect(calls.length).toBe(0)
})
