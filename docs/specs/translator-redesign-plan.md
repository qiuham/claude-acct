# cca-translator 稳定性与简化方案 v6（社区借鉴审查后，已实现）

## 目标

1. 中文自然语言输入 → 模型只收到英文；翻译/校验失败阻止发送（fail-closed）。
2. Claude 回复在界面显示中文，模型历史/transcript 保持英文（display-only）。
3. 退出/重启/恢复后，已翻译的用户输入和回复仍显示中文，不重复请求；ESC 中断的最终可见正文也翻译并持久化。
4. 配置与状态机尽量简单，默认安装即可用，不需要常驻服务。

非目标：不改写 `CLAUDE.md`/Skills/工具结果/文件内容/thinking；不翻译斜杠命令和 `!` 命令（产品例外）；只翻译主循环最终可见回复，工具调用前的中间文本可保持英文。

## 社区参考结论

- `againest1/bilingual-view` 的关键做法：用 `session.append` 的 `e.uuid` 绑定输入/回复，用 `ui.render` 的 `e.requestId` 查找显示记录（多 block 时用 `firstBlockRenderId` 处理尾部 block index）；输入提交先放 pending，等 `session.append` 拿到 UUID 后保存；`turn.complete` 通过 turn 收集到的 response rows/answer 找最终块；本地按 session 缓存并限制 4 MiB。
- `JrCx7scC/claude-code-fanyi`：`$.store` 持久译文、hash key、写入防抖、generation 丢弃旧结果；但使用插件自带 MCP server，架构比我们的一次性 bridge 重。
- `jhao0413/sermo`：fail-closed、分块校验思路值得借鉴，但固定日志/curl key/无 LICENSE 不适合直接用。
- `jacksonlin-infra/twinline`：默认会话 Haiku 会泄漏中文给 Anthropic，且 fail-open，不采用。
- 我们的优势：一次性 command bridge（无常驻服务、key 不进插件、显式 proxy）、输入 fail-closed、配置只有 3 项；借用 community 的 UUID/requestId 身份方案后可以删掉文本 hash 猜测逻辑，比 v4 更稳定优雅。

## Step 0 已确认（Claude Code 2.1.354 官方 Mods 类型声明）

1. `PromptSubmitInput/Result` 没有 messageId；但 `session.append` 有 `e.uuid`（transcript 行 ID）和 `e.door`（`prompt`/`response`/...），`ui.render` 有 `e.requestId`（消息 ID；多 block 时社区实测尾部可能为 block index，需要 `firstBlockRenderId` 归一化）。
2. `turn.start`/`turn.complete` 有 `turnId`；`turn.complete` 有 `answer`、`durationMs`、`isAborted`、`reason`、`agentId`；ESC 中断触发 `turn.complete(reason='aborted', isAborted=true)`。
3. `$.store`：插件私有持久 JSON KV，会话共享、带锁、`get(key,{isVersioned:true})`/`set(...,{ifVersion})`/`keys()`，总上限约 4 MiB。
4. `$.fs`：`read/write(ifVersion)/rename/list/stat(含isLink,realPath)/exists`；写入拒绝 symlink、自动建目录。
5. `$.session.id()` 存在；`$.session.messages()` 可返回带 `uuid` 的范围行。
6. `PromptOrigin.kind` 为封闭集合：用户来源为 `composer`/`bridge`，插件代用户输入为 `plugin && asUser===true`；其余（sdk/task-notification/peer/scheduled/plugin 非 asUser 等）不翻译。

**实现前仍需完成的运行时 Step 0 探针**：
- `$.store` 跨重启持久、跨 cca 号是否共享（plugins 符号链接）、条件写冲突行为；不存在 key 时 `{isVersioned:true}` 返回值及首次创建 `ifVersion`；`keys()` 是否只返回 key 列表（若只有字符串需维护轻量 index key 做 LRU）；
- `session.append` 在真实 prompt/response 时都能拿到 uuid、door 名称；
- `ui.render` requestId 与 `session.append.uuid` 的对应关系，多 block 时尾部 block index 格式（确认写/查两侧归一化规则）；
- `session.append` 的真实字段：`origin`/`isMeta`/`agentId`/door 在 prompt 与 response 事件上的取值；`turn.step` 的 `stopReason`/stepSeen 语义；
- `prompt.submit` 文本与 `session.append(door='prompt')` 文本在含 `@file`/多 text block/IDE 上下文标签时是否一致；
- **`turn.complete.answer` 与 `AssistantMessage.props.text` / `session.append` rows 的文本一致性**：普通单段、含工具调用的多段（文本1→工具→文本2）、ESC 中断三种场景分别实测；据此确定 finalBlocks 选择和 aborted fallback；
- ESC 后 `turn.complete.answer` 实际内容、`$.session.id()` 退出/`/resume` 稳定性；`ui.render` 内 async I/O 行为；
- 若 `$.store` 不可用/不共享，降级为 `$.fs` 每 session 文件（路径 `~/.claude/cca-translator/cache/<encoded session>.json`，`write` ifVersion + 临时文件 rename）或仅内存。

## 设计

### 1. 配置与 transport

配置只有 `enabled`、`key_file`、`proxy`。固定：`translate_input=true`、`translate_output=true`、`display_language=zh-Hans`、`transport=command`、插件 timeout 20s、bridge `--once --timeout 18`、输入保护片段含中文固定 `block`。

- 删除 HTTP/Unix socket 服务与 `transport/endpoint/socket_path/translate_history/protected_cjk/translate_input/output/timeout_ms` 配置；
- `cca translator install` 只写 `enabled/key_file/proxy` 并确保启用；旧 settings 字段忽略/清理；
- `cca translator status` 显示 enabled、key 是否存在、脱敏 proxy（`user:pass@` 打码）；
- bridge 保留 `--once` stdin/stdout JSON、随机 boundary、禁止重定向、`thinking=disabled`、`finish_reason` 校验；proxy 通过 stdin JSON 传入，不放在 argv；
- 第一版固定 DeepSeek bridge，不暴露 provider/model/endpoint 配置；内部保留薄 `TranslationRequest/Result` 结构与错误码，便于后续替换 bridge；
- `AskUserQuestion`、手填答案回译、thinking、工具结果、流式逐 token、manual/auto 模式、多 provider 配置均放第二版或不做；Step 0 仅记录一次 AskUserQuestion payload 形状供后续。

### 2. 输入路径

- `prompt.submit` 只处理 composer/bridge/plugin-asUser；跳过 `/`、`!`、command、isMeta、纯英文、无中文 prose。
- 保护 fenced code、inline code、URL、绝对/相对路径；受保护片段含中文固定 `block` 并提示类型。
  - URL 处理 Markdown 链接与成对括号；相对路径保护显式前缀/常见扩展名/≥3 段；保护 `^/` 两段绝对路径；字符类排除 CJK；不误伤 `and/or`、`input/output`、`yes/no`、日期。
  - 非保护片段全角标点归一化 ASCII 并写回最终译文；输入触发/残留检测的 CJK 只算 Han/Kana/Hangul。
  - 占位符改为校验：每个唯一 token 恰好出现 1 次、无伪造/未知 `[[CCA...]]` token、边界完整；**不再强制升序**（中英语序调换很常见），采用版本化占位符格式（如 `[[CCA:v1:<rand>:n]]`）；bridge 提示词要求保留 token，但允许合法语序重排；
  - 长文本按段落/代码块切分为 `segments[]`（短文本单段；单段/单批设硬上限，纯代码块不送翻，不拆开 fence/URL/路径/占位符）；bridge 协议返回每段 `{id,text}`，客户端校验 protocol/id 集合/顺序/无重复/占位符/结构/CJK；
  - 校验失败只对失败片段做 1 次 targeted repair（带具体 errors，不重试 auth/key/proxy/timeout/rate_limit）；插件总预算 20s、bridge 总预算 18s，两段请求共享 deadline；仍失败：输入 drop、输出保留英文；输入分块任一段失败整体 drop（原子性）。
- 翻译/校验放独立 try/catch；成功 push pending `{sessionId, translated, original, at}` 后 `next({...e,text: translated})`；`.catch` 绝不在 next 之后拿中文再调用 next；失败且 `!next.called` 返回 `{drop}`。`next` 抛错或返回 `{drop}` 立即移除对应 pending；pending 保留短 TTL（30–60s）自动清理，避免后续纯英文同文误认领。
- `session.append`（door='prompt'，message.type='user'，用户来源且 !isMeta）：用译文匹配 pending（考虑 text block join(''、'\n'、'\n\n') 的差异），取 `e.uuid`，写入输入记录 `uuid -> {translatedKeyHash, original, ambiguous:false}`，并从 pending 移除；**纯英文/未翻译的直通用户输入也必须写 `uuid -> {passthrough:true}`**（不存英文正文），防止之后中文译文同文时旧消息被误显示成中文；持久化失败只降级内存，不影响发送。
- 同译文并发 pending 安全规则：若同一 session 的 pending 中有多个候选（译文相同、原文不同）或无法证明提交/append 顺序，**不猜**：所有候选标 ambiguous、放弃中文绑定并显示英文；只有唯一候选或可证明的 session 内严格 FIFO 才绑定。补并发交错测试。
- `ui.render UserMessage`：
  - 身份归一化两侧对称：保存时同时可建 `renderId 归一化索引`（UUID 尾 12 位替换为 0）-> 原始 uuid 列表；查询先精确，再归一化匹配；若多个 uuid 共享前缀，按 `translatedKeyHash`/sourceHash 二次匹配，仍不唯一显示英文；
  - `e.requestId` 先精确、再 `firstBlockRenderId`（UUID 尾部 12 位替换为 0）查记录；
  - 记录中的 `translatedKeyHash` 与当前渲染 text 的 `sha256-norm-v1` 匹配则显示中文；
  - 无 uuid 记录时只允许本会话内存 pending fallback（规范文本唯一命中且未碰撞）；命中 passthrough/ambiguous 或无法确认身份则显示英文；不落盘文本 key 映射，绝不把不同原文串用；
  - 来源过滤：composer/bridge/plugin-asUser 或缺失/unclassified（旧消息）可查；peer/notification/scheduled/plugin 非 asUser/isMeta 跳过。
- 记录写入 `$.store`（见持久化）；若 store 写失败，内存仍可显示当前会话。

### 3. 回复显示

- `turn.start`（主循环）：记录 activeTurnId、清空本 turn rows。
- `session.append`（door='response'，message.type='assistant'，主循环）：按 `e.uuid` 收集/更新 row `{uuid, texts, hasTools}` 到当前 turn（观察，不改内容）。
- `turn.complete`（主循环，判定用 `e.agentId == null` 兼容 undefined/null）：取 `e.answer`、`isAborted`/`reason`；清理 active。
  - 若 answer 为空或 reason='refusal'/'error'：跳过（aborted 允许翻译最终可见文本）。
  - 最终块选择默认只用已验证事实：用 `e.answer` 在 turn rows 中匹配最终 row（若多行/工具段，按 Step 0 实测规则）；**不依赖未经验证的 `turn.stepSeen`/`stopReason`**（若 Step 0 证实其稳定语义再作为优化分支）。多段含工具 turn 若 answer 只有最后段，中间段是否翻译按实测结果明确并写入文档；aborted 时取 rows 中与 answer 匹配或最后一个可见文本 row；无法识别 row 时用 answer 作为 textHash fallback 记录。
  - 每个 rows 的 block 计算 `sourceHash=sha256-norm-v1(source)`；先查内存/持久缓存，命中 done 跳过；否则翻译一次（同 sourceHash inflight 复用，支持分段/1 次 targeted repair）；成功写 `{uuid, blocks:[{sourceHash, translation, status:'done'}]}` 并 `invalidate('ui.render')`；失败保留内存 error，并通过 `$.clock.after` 调度一次重试（总计最多 2 次请求，`session.end` 取消 timer；不落盘 pending/error）。
  - 回复过滤：保持 `hasProse && hasLatinProse`（纯代码块/主要为中文的回复不白调 API）；`protected_cjk=block` 仅约束输入，输出侧受保护片段中的中文原样保留（只校验占位符）。
- `ui.render AssistantMessage`：规范化 `e.props.text` 计算 hash → 用 `e.requestId` 对称归一化查 row record，按 hash 找 block translation；命中 done 无条件显示中文；未命中查 fallback textHash 表；否则显示英文。**render 严格只查内存缓存 + 触发后台懒加载，不发起网络、不写盘**（删除 pendingOutputs/孤儿补翻，接受极端强退时最后未翻完的回复显示英文）。
- `ui.render UserMessage` 额外跳过 `/`、`!` 开头文本。
- 删除 `turnGrace`、`activeTurns`、`translate_history`；不再通过 5 秒窗口判断 live；`ui.render` 不允许网络/写盘副作用。
- 写入防抖与换代：持久化写入按 session 200ms 防抖合并，`session.end` 立即 flush；`sessionGen`/sessionId 变化时旧 load/旧翻译回调只能写回对应 session 的持久记录，不污染当前内存或 invalidate。
- 翻译是单文本、无上下文（temperature=0 只减少随机性，不承诺字节级同译）；复用同 sourceHash 缓存不会产生消息串文，因为译文只依赖该 source 文本；主身份仍优先 UUID，fallback textHash 只用于无法关联 row 的 answer/退出重试。
- `session.end` 清理内存 timer/inflight；不删除持久 done。

### 4. 持久化

- 优先 `$.store`，每个 session 一个 key：`session:<sha256(sessionId)>`；`$.store` 总上限 4 MiB，加载/写入时用 `$.store.keys()` 按 mtime/大小淘汰旧 session（保留当前）。
- 写入使用 `get(key,{isVersioned:true})` + 合并 + `set(key,value,{ifVersion})`；version 冲突/`ELOCKED` 重读重试最多 3 次；失败仅内存，不影响当前功能。合并规则：`inputs` 的 `ambiguous`/passthrough 只能单向升级，并发旧写不得清掉；`rows` 新 done 覆盖旧；同 uuid 多 block 按 sourceHash 合并。
- 若运行时确认 `$.store` 不适合，使用 `$.fs` 每 session 文件（路径用 encodeURIComponent(sessionId)，目录 `~/.claude/cca-translator/cache`，`write` 自动建目录且拒绝 symlink，串行写；单进程使用 session 内写队列；多进程依赖 `ifVersion` 重试）。
- schema：

```json
{
  "version": 1,
  "hashAlgo": "sha256-norm-v1",
  "lang": "zh-Hans",
  "sessionId": "...",
  "inputs": {
    "<uuid>": {"translatedKeyHash": "...", "original": "...", "passthrough": false, "ambiguous": false, "at": 0}
  },
  "rows": {
    "<uuid>": {"kind": "assistant", "blocks": [{"sourceHash": "...", "translation": "...", "status": "done"}], "at": 0}
  },
  "fallbackOutputs": {
    "<sourceHash>": {"translation": "...", "at": 0}
  },
  "updatedAt": 0
}
```

- `sha256-norm-v1`：`\r\n -> \n`、首尾 trim 后 UTF-8 SHA-256。`inputs` 不存英文译文全文，`rows` 不存英文 source 全文；只存 hash+译文；`ambiguous` 清空 `original`；不存 API key/请求头/proxy。
- 第一版只实现 `$.store` 单后端（Step 0 证明不可用才改用内存，不在代码里同时维护 fs 双实现）；不维护独立全局 index；每次写入 CAS 合并并用 200ms 防抖；`set()` 遇 4 MiB 配额错或首次加载发现 keys 过多时扫描 keys 读取 `updatedAt`，删除最旧的非当前 session 后重试一次。单 session 超 512 KB/1000 条先淘汰本 session 最老 entries；TTL 30 天（加载/清理时按 updatedAt）；`enabled=false` 不读写缓存；加载校验 version/lang/hashAlgo/sessionId，不匹配丢弃。
- 异步加载：按 sessionId 维护单一 `loadPromise` 懒加载，并带 session generation token；解析后把磁盘数据**合并**到内存（只补齐内存不存在的记录，内存已有新写入优先，绝不覆盖加载期间 session.append/turn.complete 写入）；若加载完成后已切换 session/清空，丢弃结果不写回当前状态。`ui.render` 固定“同步读内存 + 后台懒加载完成后 invalidate”，避免在渲染路径 await I/O；内存 cache 按 sessionId 隔离，`/resume`/`/clear` 切换会话不串缓存。
- 同 uuid 多 block 写回 `rows[uuid].blocks` 时按 `sourceHash` 合并，不整组覆盖；`inputs[uuid].ambiguous` 在某 pending 存在同译文不同原文冲突时置 true 并清空 original；`index` key 更新做节流/best-effort CAS，写入遇 4MiB 配额错时执行 LRU 淘汰并重试。
- 若 `keys()` 只有字符串列表，维护轻量 `index` key 记录 `{sessionKey: mtime,size}` 做全局 LRU（不依赖 keys 返回 metadata；也可按各 value 的 `at`/序列化字节数淘汰）；写入时 CAS 更新 index。
- 文档说明本地明文（用户原文/中文译文）存储位置、清理方式。

### 5. Bridge 错误与诊断

- `--once` 失败 stderr 输出单行 JSON：`{"code":"timeout|proxy|network|auth|rate_limit|http_status|bad_response|truncated|key_error|input_too_long","status":401}`；不包含原文/key/异常原始消息/URL userinfo（清洗 `user:pass@`）。
- `--timeout` 与插件 20s 对齐（bridge 18s 为端到端总预算，需覆盖连接+发送+读取+解析，不是单次 socket read 超时，确保在插件强杀前输出结构化 stderr JSON）；插件按 code 生成提示。
- proxy 优先通过 stdin JSON 字段传给 bridge，避免 argv/ps 暴露；status/toast/日志脱敏。

### 6. CLI 与文档

- `cca translator install` 写 `enabled/key_file/proxy`、确保启用；兼容/清理旧字段。
- `cca translator status` 显示 enabled/key 存在/脱敏 proxy。
- 可选 `cca translator test`。
- 更新 README/spec，说明中间流式文本可能保持英文、turn 完成后中文、ESC 最终可见正文翻译并持久化、历史 UUID 缓存命中直接中文、未命中英文、受保护中文 block、斜杠命令例外。

## 测试计划

Step 0 运行时探针测试（真实 2.1.354）：`$.store` 读写/条件写冲突/跨重启跨号共享；`session.append` uuid/door；`ui.render.requestId` 与 uuid、多 block 尾部格式；ESC `turn.complete.answer`；`$.session.id()` 退出/resume；store 不可用时 fs/内存降级。

插件测试：
1. 输入 pending 匹配与 session.append uuid 绑定；同译文不同原文（不同 UUID 不串）；相同原文重复；空白/换行/多 text block；无 uuid fallback 唯一/碰撞；store 写失败不影响发送；纯英文 passthrough 占用 key。
2. 来源过滤：composer/bridge/plugin-asUser/缺失/unclassified；peer/notification/scheduled/plugin 非 asUser/isMeta 不误改。
3. Reply：`session.append` rows 收集；`turn.complete` answer/end_turn/工具多块/aborted/空/refusal/error/子代理；same uuid render 命中中文；重绘晚于 5s 仍中文；慢翻译后 invalidate；失败冷却最多 2 次请求。
4. ESC/退出：aborted answer 翻译；退出前未完成写 pending；重开 render 补翻一次并持久化；再次重开直接中文不请求。
5. 持久化：$.store versioned CAS/冲突重试/4MiB 淘汰/TTL/损坏/`enabled=false`；无 source/key/proxy 明文；uuid 覆盖与多 block。
6. 失败：bridge 超时/非零/非法 JSON/空/截断→drop；catch 不二次 next；输出失败英文保留。
7. 文本保护：相对/绝对路径、and/or/日期误伤、Markdown/Wikipedia 括号、全角标点、占位符缺失/重复/乱序/伪造、受保护中文 block。
8. 配置：3 项生效、旧字段兼容清理、单轨 command。
9. 安全：stdout/stderr/日志/status/toast 无 key/proxy 密码，异常脱敏。
10. 社区借鉴补测：分段协议 seg id/顺序/未知 placeholder/伪造 token；占位符乱序通过；校验错仅触发 1 次 repair（网络/鉴权/超时不触发），总 deadline/最多 2 次；长文分块/纯代码块跳过/输入任一块失败整体 drop；render 严格无网络无写盘；200ms 写防抖与 sessionGen 隔离；proxy 不在 argv、status 脱敏；`cca translator test`。
11. 并发补测：同译文多个 pending（不同原文）必须 ambiguous/不串绑；store load 期间新 input/row 写入不被旧快照覆盖；clock retry 与 ui.render orphan retry 同时发生最多一个 inflight/最多 2 次请求；requestId 归一化 resolver 精确/前缀/多 block 匹配；非拉丁回复过滤限制的 block 级测试。

Python 测试：bridge `--once` 成功/超时/代理/结构化错误/无密钥泄漏；`cca translator install/status` 幂等/旧配置/proxy 脱敏。

真实会话验证：`cca translator install --profile ds` → 中文输入 transcript 英文 → 完成后中文 → 滑动重绘不退回 → ESC 后中文 → 完全退出重进仍中文且不再请求 → 清缓存后回退英文。

## 实施循环

1. v5 方案交 agy + openai 复审；
2. 确认后执行 Step 0 运行时探针并记录；
3. 实现并跑测试；
4. 代码交 agy + openai 复审；
5. 修复并重复直到确认；
6. 同步 GitLab/GitHub 并更新本机安装。
