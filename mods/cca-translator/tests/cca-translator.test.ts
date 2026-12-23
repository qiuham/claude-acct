import { expect, mock, test } from 'claude-code/testing'
import { buildTemplate, restoreTemplate, splitProtected } from '../hooks/text.js'

type Body = { text: string; target: string; purpose: string }
type Reply = { status: number; text: string; ok?: boolean }

function mockHttp(on: any, calls: Body[], answer: (body: Body) => Reply | string) {
  on('http.fetch', async (_$: any, e: any) => {
    const body = JSON.parse(String(e.init?.body || '{}')) as Body
    calls.push(body)
    const got = answer(body)
    const reply = typeof got === 'string'
      ? { status: 200, ok: true, headers: {}, text: JSON.stringify({ text: got }) }
      : { status: got.status, ok: got.ok ?? (got.status >= 200 && got.status < 300), headers: {}, text: got.text }
    return { value: reply }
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

test('中文输入先翻成英文再提交，模型只收到英文', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => 'Please check the file')
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: '请检查文件', asUser: true })
  expect(result.text).toBe('Please check the file')
  expect(submitted).toEqual(['Please check the file'])
  expect(calls).toEqual([{ text: '请检查文件', target: 'en', purpose: 'prompt' }])
})

test('已经是英文的输入不调用翻译，也不改文本', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => 'should not be called')
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: 'hello world', asUser: true })
  expect(result.text).toBe('hello world')
  expect(submitted).toEqual(['hello world'])
  expect(calls.length).toBe(0)
})

test('代码、行内代码、路径和 URL 受保护，翻译后原样还原', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, (body) => {
    const tokens = body.text.match(/\[\[CCA[^\]]+\]\]/g) || []
    return `Please check ${tokens[0]} and ${tokens[1]} ${tokens[2]} ${tokens[3]}`
  })
  capturePrompt(on, submitted)
  const source = '请检查 `foo.py`、/tmp/demo 和 https://example.com/a\n```js\nconsole.log(1)\n```\n谢谢'
  const result: any = await $.prompt.submit({ text: source, asUser: true })
  expect(calls.length).toBe(1)
  const sent = calls[0].text
  expect(sent).not.toContain('foo.py')
  expect(sent).not.toContain('/tmp/demo')
  expect(sent).not.toContain('example.com')
  expect(sent).not.toContain('console.log')
  expect((sent.match(/\[\[CCA[^\]]+\]\]/g) || []).length).toBe(4)
  expect(result.text).toContain('`foo.py`')
  expect(result.text).toContain('/tmp/demo')
  expect(result.text).toContain('https://example.com/a')
  expect(result.text).toContain('```js\nconsole.log(1)\n```')
  expect(submitted).toEqual([result.text])
})

test('翻译服务失败时阻止发送，中文不会进模型', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => ({ status: 503, text: '{"error":"down"}' }))
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: '请检查文件', asUser: true })
  expect(result.drop).toBeTruthy()
  expect(result.text).toBeUndefined()
  expect(submitted.length).toBe(0)
})

test('译文里仍残留中文时阻止发送', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => '请检查 the file')
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: '请检查文件', asUser: true })
  expect(result.drop).toBeTruthy()
  expect(submitted.length).toBe(0)
})

test('占位符被翻译模型损坏时阻止发送', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => 'Please check `broken`')
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: '请检查 `foo.py`', asUser: true })
  expect(result.drop).toBeTruthy()
  expect(submitted.length).toBe(0)
})

test('用户消息行按英文译文映射回中文原文显示', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => 'Please check the file')
  capturePrompt(on, submitted)
  drawText(on)
  await $.prompt.submit({ text: '请检查文件', asUser: true })
  const ui = await $.ui.mount({
    plugin: 'cca-translator',
    surface: 'terminal',
    component: 'UserMessage',
    props: { text: 'Please check the file', origin: { kind: 'composer' }, isExpanded: true },
  })
  expect(await ui.find({ type: 'Text', text: '请检查文件' })).toBeDefined()
})

test('助手回复只改显示为中文，不写回会话历史', { options: { transport: 'http',  translate_history: true } }, async ($, on) => {
  const clock = mock.clock(on)
  const session = mock.session(on)
  const calls: Body[] = []
  mockHttp(on, calls, () => '你好世界')
  drawText(on)
  const ui = await $.ui.mount({
    plugin: 'cca-translator',
    surface: 'terminal',
    component: 'AssistantMessage',
    props: { text: 'Hello world', isFirstOfReply: true },
  })
  expect(await ui.find({ type: 'Text', text: 'Hello world' })).toBeDefined()
  await clock.advance(700)
  expect(await ui.find({ type: 'Text', text: '你好世界' })).toBeDefined()
  expect(calls).toEqual([{ text: 'Hello world', target: 'zh-Hans', purpose: 'reply' }])
  expect(session.appended()).toEqual([])
})

test('助手回复翻译失败时保留英文原文显示', { options: { transport: 'http',  translate_history: true } }, async ($, on) => {
  const clock = mock.clock(on)
  const calls: Body[] = []
  mockHttp(on, calls, () => ({ status: 500, text: '{"error":"down"}' }))
  drawText(on)
  const ui = await $.ui.mount({
    plugin: 'cca-translator',
    surface: 'terminal',
    component: 'AssistantMessage',
    props: { text: 'Hello world', isFirstOfReply: true },
  })
  await clock.advance(700)
  expect(await ui.find({ type: 'Text', text: 'Hello world' })).toBeDefined()
})

test('配置 socket_path 时请求走 Unix socket', { options: { transport: 'http',  socket_path: '/tmp/cca-translator-test.sock' } }, async ($, on) => {
  const seen: any[] = []
  on('http.fetch', async (_$: any, e: any) => {
    seen.push(e)
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ text: 'Translated' }) } }
  })
  on('prompt.submit', (_$: any, e: any) => ({ text: e.text }))
  const result: any = await $.prompt.submit({ text: '你好', asUser: true })
  expect(result.text).toBe('Translated')
  expect(seen.length).toBe(1)
  expect(seen[0].init.socketPath).toBe('/tmp/cca-translator-test.sock')
})

test('受保护代码里的 $ 和 $& 不会被 replace 展开', async () => {
  const parts = splitProtected('代码 `echo $$ $&` 结束')
  expect(parts.map((p: any) => p.text).join('')).toBe('代码 `echo $$ $&` 结束')
  const built = buildTemplate('看 `echo $$ $&` 中文', 'DOLLAR')
  expect(restoreTemplate('See [[DOLLAR_0]] English', built, { requireEnglish: true })).toBe('See `echo $$ $&` English')
})

test('译文残留全角中文标点时按 CJK 拦住', async () => {
  const built = buildTemplate('请检查', 'PUNCT')
  expect(() => restoreTemplate('Please check，done', built, { requireEnglish: true })).toThrow(/CJK/)
})

test('受保护内容有中文时默认只提示放行，可配 block 阻止发送', { options: { transport: 'http' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => 'Please check')
  capturePrompt(on, submitted)
  await $.prompt.submit({ text: 'check\n```py\n# 中文注释\nprint(1)\n```', asUser: true })
  expect(submitted.length).toBe(1)
  expect(calls.length).toBe(0)
})

test('protected_cjk=block 时受保护内容里有中文就阻止发送', { options: { transport: 'http',  protected_cjk: 'block' } }, async ($, on) => {
  const calls: Body[] = []
  const submitted: string[] = []
  mockHttp(on, calls, () => 'x')
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: '看 `/tmp/中文路径`', asUser: true })
  expect(result.drop).toBeTruthy()
  expect(submitted.length).toBe(0)
  expect(calls.length).toBe(0)
})

test('占位符顺序被调换时按校验失败拦住', async () => {
  const built = buildTemplate('先 `a` 再 `b` 中文', 'ORDER')
  expect(() => restoreTemplate('First [[ORDER_1]] then [[ORDER_0]] English', built)).toThrow(/reordered/)
})

test('当前轮次进行中的回复会翻译显示', { options: { transport: 'http' } }, async ($, on) => {
  const clock = mock.clock(on)
  const calls: Body[] = []
  mockHttp(on, calls, () => '当前译文')
  drawText(on)
  on('turn.start', (_$: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', (_$: any, e: any) => ({ text: e.answer }))
  await $.turn.start({ text: 'hello', turnId: 'turn-1' })
  const ui = await $.ui.mount({
    plugin: 'cca-translator',
    surface: 'terminal',
    component: 'AssistantMessage',
    props: { text: 'Live answer', isFirstOfReply: true },
  })
  await clock.advance(700)
  expect(calls.length).toBe(1)
  expect(await ui.find({ type: 'Text', text: '当前译文' })).toBeDefined()
})

test('默认不把历史/恢复的回复再次发给翻译服务', { options: { transport: 'http' } }, async ($, on) => {
  const clock = mock.clock(on)
  const calls: Body[] = []
  mockHttp(on, calls, () => '历史译文')
  drawText(on)
  const ui = await $.ui.mount({
    plugin: 'cca-translator',
    surface: 'terminal',
    component: 'AssistantMessage',
    props: { text: 'Old answer', isFirstOfReply: true },
  })
  await clock.advance(700)
  expect(calls.length).toBe(0)
  expect(await ui.find({ type: 'Text', text: 'Old answer' })).toBeDefined()
})

test('受保护片段拆分和模板校验的边界', async () => {
  const parts = splitProtected('看 `/a/b` 和 https://x.test/p，再跑 docker 命令')
  expect(parts.filter((p: any) => p.protected).map((p: any) => p.text)).toEqual(['`/a/b`', 'https://x.test/p'])
  const built = buildTemplate('看 `/a/b` 和中文', 'TEST')
  expect(built.slots.map((s: any) => s.token)).toEqual(['[[TEST_0]]'])
  expect(restoreTemplate('See [[TEST_0]] and English', built, { requireEnglish: true })).toBe('See `/a/b` and English')
  expect(() => restoreTemplate('See [[TEST_0]] 中文', built, { requireEnglish: true })).toThrow(/CJK/)
  expect(() => restoreTemplate('See no placeholder', built, { requireEnglish: true })).toThrow(/placeholder/)
})


test('默认通过一次性命令调用插件自带的 bridge，不需要常驻服务', { options: { key_file: '/tmp/ds.key' } }, async ($, on) => {
  const runs: any[] = []
  on('process.run', async (_$: any, e: any) => {
    runs.push(e)
    return { value: { exitCode: 0, stdout: JSON.stringify({ text: 'Please check the file' }), stderr: '' } }
  })
  on('prompt.submit', (_$: any, e: any) => ({ text: e.text }))
  const result: any = await $.prompt.submit({ text: '请检查文件', asUser: true })
  expect(result.text).toBe('Please check the file')
  expect(runs.length).toBe(1)
  expect(runs[0].argv[0]).toBe('python3')
  expect(runs[0].argv[1]).toMatch(/bridge\/translator_bridge\.py$/)
  expect(runs[0].argv).toContain('--once')
  expect(runs[0].argv).toContain('--key-file')
  expect(runs[0].argv).toContain('/tmp/ds.key')
  expect(JSON.parse(runs[0].init.stdin)).toEqual({ text: '请检查文件', target: 'en', purpose: 'prompt' })
})

test('一次性命令失败时阻止发送，中文不会进模型', { options: { key_file: '/tmp/ds.key' } }, async ($, on) => {
  const submitted: string[] = []
  on('process.run', async () => ({ value: { exitCode: 1, stdout: '', stderr: 'translator: failed' } }))
  capturePrompt(on, submitted)
  const result: any = await $.prompt.submit({ text: '请检查文件', asUser: true })
  expect(result.drop).toBeTruthy()
  expect(submitted.length).toBe(0)
})
