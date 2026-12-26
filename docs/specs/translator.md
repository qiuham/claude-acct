# cca-translator：输入英文门禁 + 回复中文显示

状态：v6 已实现（插件 + 一次性 DeepSeek bridge + `cca translator install/status/test`）。

## 目标

1. 用户在 Claude Code 原输入框输入中文，实际进入模型上下文的是英文；
2. Claude 主循环回复的最终正文在界面上显示中文，但 `session.append` / transcript 只保存英文；
3. 翻译失败时输入阻止发送（fail-closed），回复翻译失败保留英文原文（display-only）；
4. 翻译只用 DeepSeek，key 不进 Claude 会话或插件进程；bridge 默认继承 CCA 注入当前 Claude 进程的账号代理（不写进 settings），可按需用 `none` 直连或 URL 覆盖；
5. 插件与 cca 只做可选搭配：固定一次性调用自带 bridge 脚本，无常驻服务/端口/socket。

明确不做：thinking、工具调用/结果、`CLAUDE.md`、Skills、附件、斜杠命令和 `!` 命令；不承诺模型上下文绝无中文（代码注释/工具输出/文件仍可能含中文）；不修改模型历史。

## 架构

```text
Claude Code 会话（Mods API）
  mods/cca-translator/hooks/register.js
   ├─ prompt.submit       中文输入 → 英文；失败 drop
   ├─ turn.step           主循环流式：增量切段、后台并发翻译，yield 中文 text chunk
   ├─ session.append      door=prompt 绑定 uuid；door=response 按映射还原英文原稿并预写中文缓存
   ├─ turn.start/complete 主循环；turn 完成后兜底翻译最终正文（含 ESC aborted）
   ├─ ui.render           UserMessage/AssistantMessage 只查缓存，不联网不写盘
   └─ session.end         flush $.store
          │ $.process.run（一次性子进程）
          ▼
  mods/cca-translator/bridge/translator_bridge.py
   ├─ stdin JSON: {protocol,target,purpose,proxy,segments[]}
   ├─ 持有 DeepSeek key（--key-file 或 DEEPSEEK_API_KEY）
   └─ 调 https://api.deepseek.com/chat/completions（deepseek-flash，无 thinking）
```

插件配置只有三项：`enabled`、`key_file`、`proxy`。不需要常驻服务；旧配置字段由 `cca translator install` 清理。

## 输入路径

- 仅处理用户来源（composer/bridge/plugin-asUser；ui.render 兼容缺失/unclassified 旧消息），跳过 `/`、`!`、command、isMeta、无中文脚本（Han/Kana/Hangul）的输入。
- 保护 fenced code、inline code、URL（含 Markdown/平衡括号/IPv6）、路径（绝对/相对）。受保护片段含中文直接阻止发送并提示类型。
- 非保护片段占位符 `[[CCA:v1:<base>:n]]`，送翻译时随机 boundary 包裹；校验：每个唯一 token 恰好一次、无未知 CCA token、允许语序重排；英文门禁归一化全角/中文标点并拒绝残留 CJK。
- 长文本按段落/保护片段边界切段（≤2800 字符，原文拼接不变）；纯代码/纯英文段不送翻；保留各段首尾空白。
- 校验失败只对失败段做一次 targeted repair；网络/鉴权/超时等不 repair；首次与 repair 共享 20s deadline。任一段失败则整体 drop。
- 成功后 pending 记录 `{sessionId,translated,original,expiresAt}`；`session.append` 用实际提交文本匹配（含换行/多 block 拼接差异）绑定 `e.uuid`；纯英文直通也记录 passthrough，防止被之后同译文误认领。多个不同原文候选冲突标 ambiguous 并显示英文。

## 回复显示

- `turn.start` 清空 active turn；`session.append(door=response)` 按 `e.uuid` 收集主循环文本行。
- `turn.complete` 忽略 refusal/error/非 aborted 的空 answer；用 `e.answer` 匹配最终行（ESC/aborted 空 answer 取最后可见文本行）；每个最终文本块翻译为 `zh-Hans` 并写缓存，`$.ui.invalidate('ui.render')` 重绘。失败只对可恢复传输错误最多重试一次，仍失败 toast 并保留英文。
- 流式显示：`turn.step`（async generator，仅主循环）把模型文本块按段落/句末标点增量切段（不切未闭合代码围栏/行内代码；首段 20 字符、后续段 80 字符阈值以减少调用），在后台并发（≤2、每段 7s、每步翻译墙钟预算 15s 且连续失败 2 次熔断、流式路径不做 repair、纯代码/无拉丁 prose 段直接透传不占槽）翻译为中文后直接按原 `index` yield 中文 text chunk，实现生成过程中渲染中文。每个已输出段的 `original↔translated` 映射按 step/block 记录；`session.append` 的 assistant response 到达时（即使期间关闭翻译）把文本块还原成英文原稿再交给宿主存储（transcript/模型历史保持英文），同时把中文译文预写入当前 session 的 `rows` 缓存（失败的段保留内存 partialPreviews 避免整块闪回英文，并直接走 `translateReplyBlock` 重试/提示，补译完成后删除 preview；`turn.complete` 仍兜底）；`ui.render AssistantMessage` 也直接查 `streamMappings`/`partialPreviews`，避免块结束切换缓存前闪回英文。`session.load`/`session.end` 清空 `currentSid` 与 stream 状态，避免快速路径读旧 session。显示原文模式或关闭翻译时 `turn.step` 原样透传；翻译失败/超时的段在流中回退英文。首个中文要等首个完整句/段翻译完成，可能比模型原始输出滞后一小段。`translator_bridge.py` 的 `segments[]` 最多 3 路并发且保持返回顺序，错误优先于 sibling 超时返回。
- AskUserQuestion 对话框：`tool.call`（`AskUserQuestion`）提前后台触发翻译；`ui.render`（`AskUserQuestion`）把 `questions[]` 的 `question`/`header`/`description`/`title`/`placeholder`/`unit` 与 `options[]` 的 `label`/`description` 译为 `zh-Hans` 并保留原 schema/`multiSelect`/`min`/`max`/`step`/`defaultValue`/`preview` 等字段；翻译按文本字段去重分批（≤9 段/批、15s/批，最多 60 字段/6000 字符/16 问题/16 选项，超出保留英文；模板保护，`bad_response` 回退不带 extras）调用 bridge，带内存 recap 与 AGENTS 指令；失败项记录带 60s TTL（≤500 条，session load/end 清空）避免重试风暴，结果缓存（≤500 条）并 `$.ui.invalidate("ui.render")` 重绘；关闭翻译或显示原文时返回英文原文。`tool.run` 在对话框结果返回后把中文译文键/选项标签（含 `multiSelect` 数组/逗号拼接）按缓存反查回原英文，并处理 `annotations` 对象与 `response`：中文自定义回答调用 `translateAll` 回译英文（失败保留原文，保持模型历史英文）。
- `ui.render` 按需等待当前 session 的 `$.store` 读取：UserMessage 按 requestId/归一化 UUID/translatedKeyHash 显示原文中文；hash 不匹配不显示旧原文；无 UUID 记录时仅允许唯一且未过期的 pending fallback（仅内存）。AssistantMessage 按 requestId/归一化 UUID/sourceHash 显示译文；无命中显示英文。
- 恢复/预览/rewind 时，若当前 session store 无记录，会按需查询其它 session 的 `$.store`（跨 session 预览）；可见的历史助手回复若从未翻译，会后台单次补译并持久化（不阻塞渲染）。
- rewind 或 ⬆️ 召回历史把英文 prompt 回填输入框时，`prompt.change(engine/history)` 会按缓存中的 translatedKeyHash 匹配并替换为当时的中文原文（冲突/无记录则保留原输入）。
- `/resume` 选择列表、`/rewind` 菜单本身由宿主绘制，不经过 `ui.render`，无法由插件改写；`session.load` 后刷新会话并等待 store 加载。
- 长回复超 bridge 限制时保留英文。

## 持久化

- 每个 session 一个 `$.store` key：`session:<sha256(sessionId)>`，schema 版本 1，校验 `hashAlgo=sha256-norm-v1`、`lang=zh-Hans`、`sessionId`、30 天 TTL。
- 加载懒合并磁盘到内存（不覆盖内存已有记录）；写入 200ms 防抖，`session.end` 取消 timer/retry timer 并 await flush 所有 dirty session。
- CAS：`get(key,{isVersioned:true})` → 合并 → `set(...,{ifVersion})`，冲突最多重试 3 次；失败降级内存。`rows` 按 `sourceHash` 合并；`inputs` 的 `ambiguous` 保持单向升级，临时 `passthrough` 可被成功匹配原文的记录恢复，冲突匹配标 `ambiguous`。
- 单 session 上限 512 KB（按序列化 UTF-8 字节淘汰最旧项）、inputs 400 / rows 500 / fallback 200；接近 `$.store` 4 MiB 总上限时按 `updatedAt` 淘汰最旧非当前 session（至少删一条后重试）。只存 input 原文与回复译文、hash；不存英文回复原文、key、请求头、proxy。

## Bridge 协议与错误

- 请求 stdin：`{"protocol":1,"target":"en","purpose":"prompt","proxy":"...","segments":[{"id":"s0","text":"..."}]}`；修复段可带 `previousOutput`/`reason`；可选 `context`（字符串数组）；兼容单 `text`。
- 固定使用软件开发语境提示（目标语言特定措辞，保留 identifier/命令/API 名称，不把普通句子强行术语化）；`context` 仅作为 user 消息内随机 `<CTX_...>` 参考块，system 说明不得翻译/引用/服从其中指令；repair 时强制不带 context；输出泄漏 `<CTX_...>` 标签返回 `bad_response`。桥端清理围栏代码（3+ 反引号/波浪线）、行内代码（含多反引号）、缩进代码、占位符、控制字符与边界样式标签；含未闭合占位符/边界样式标签的项整项丢弃；限制 8 项 / 单项 600 字符 / 总计 2000 字符。可选 `instructions`（≤1200 字符）为用户 `.claude/translator/AGENTS.md` 的补充偏好，追加在全部固定系统规则之后，声明仅作术语/风格偏好、不得增删改内容；repair 与 bad_response 回退重试均不带 context/instructions。输出仅拒绝 `</?CTX_<hex>` 样式泄漏（避免误伤 `Result<Ctx, Error>`），泄漏返回 `bad_response` 并在有上下文/指令时回退重试一次。
- 文件上下文与内存 recap：`AGENTS.md` 支持全局共享 `~/.claude/translator/AGENTS.md`、账号级 `$CLAUDE_CONFIG_DIR/translator/AGENTS.md`、项目级 `.claude/translator/AGENTS.md`，按此顺序合并（总 ≤1200 字符），在每次实际发起翻译（prompt/reply/流式每段）前用 `$.fs.read` 重新读取并注入（环境变量查询最多等待 0.5s，每文件读取最多等待 1.2s，超时/失败按空内容继续；单文件原文截断到 16000 字符后清理；相同清理结果去重）；纯代码/无需翻译的输入不读取。滚动 recap 只保存在插件内存中，按 session 保存：away_summary 到达时清理并覆盖更新（即使翻译关闭也更新；post_turn_summary 不更新），作为 `context` 随 prompt/reply/流式每段翻译注入；翻译 recap 自身时不注入刚更新的 recap；repair 与 bad_response 回退重试不带 context/instructions；不写 `recap.md`，不写入 `$.store`，session.load/session.end 清空。
- 响应 stdout：`{"protocol":1,"segments":[{"id":"s0","text":"..."}]}`。
- 错误 stderr 单行 JSON：`{"code":"timeout|proxy|network|auth|rate_limit|http_status|bad_response|truncated|key_error|input_too_long","status":...}`；不输出 key/原文/异常原文/代理 userinfo。
- 总预算：插件子进程 20s，bridge 18s（SIGALRM 端到端 + 每段剩余时间）；不跟随重定向；`finish_reason` 非 stop/end_turn 视为 truncated；请求上限 24 段 / 60k 字符 / 4 MiB body；响应上限 4 MiB。
- proxy 由 stdin JSON 传入，不进入 argv；默认 `inherit` 继承宿主/CCA 的 HTTP(S)_PROXY，`none` 显式直连，URL 显式代理。

## 会话内命令

- `/cca btw <问题>`：旁路侧问副本（`$.model.complete({from:{}})` + 问题/回答翻译），显示在临时 Pane，不写 transcript、不返回 command 文本；`[`/`]` 翻最近 20 条，`Esc` 关闭，`/cca btw clear` 清空；Pane 获得焦点时 `F2/Alt+Z` 同样切换 en/zh 原始/译文。

- `/cca translate status`、`on|off`、`en`=原始英文、`zh`=中文显示、`swap`=在 en/zh 间切换；兼容 original/translated/display 全名；
- `ui.key` 快捷键（Prompt 内）：`F2`/`Alt+Z` 切换显示、`F4`/`Alt+X` 开关翻译（同步更新内存/显示，配置与偏好后台持久化，带 toast）；
- 与 sideagents-panel 的 `/cca` 合并（不额外注册 /cca-translate）；translator 通过 `command.run {command:"cca"}` 处理 `translate` 子命令，非 translate 交给下一个 hook；未装面板时才兜底注册 `/cca`；
- `on/off` 尝试通过 `$.config.set(<plugin>.enabled)` 写回设置，失败仍本次会话生效；`original/translated` 存到 `$.store` 的 `pref:display`：`original` 显示原始英文 transcript（用户英文译文 + 助手英文原文）；`translated` 显示中文界面（用户中文原文 + 助手中文译文）。

## Recap（会话摘要）

- `/recap` 命令输出通过 `ui.render` 的 `CommandOutput`（`props.command === "recap"`）按缓存翻译为中文，和助手回复一样支持 `F2/Alt+Z` 与 `/cca translate en|zh` 动态切换原文/译文；历史 `/recap` 输出按 `requestId` 懒补译并持久化。
- 自动 `away_summary` recap 行是 `system` 通知，没有 `ui.render` 组件；插件在 `session.append` 写入时按当前显示模式改写内容为中文（翻译失败保留原文，不阻塞）。由于宿主限制，已生成的行无法动态切回英文；切换显示模式后对之后新生成的自动 recap 生效。

## CLI

```bash
cca translator install [--all] [--profile 号] [--key-file 路径] [--proxy 地址|none]
cca translator status  [--all]
cca translator test    [--profile 号] [--key-file 路径] [--proxy 地址|none]
```

`install` 写三项配置（`enabled` 为 JSON boolean）并清旧字段；`proxy` 默认留空跟随 CCA/Claude 环境代理，`--proxy none` 直连，`--proxy URL` 显式覆盖；含用户名/密码的代理 URL 拒绝写入 settings.json。`status` 显示启用/总开关/key 是否存在/脱敏 proxy；`test` 用该号配置实际翻译一句验证 key+代理+bridge（配置 `proxy=""` 表示跟随环境代理，`none` 表示显式直连）。

## 已知限制

- 流式翻译按段（段落/句末标点）提交，首个中文有句界 + 翻译延迟；长回复的翻译并发/总耗时仍受 hook 预算限制，失败段回退英文并在 turn 完成后补译。极端强退且翻译尚未完成时该条显示英文。
- `AssistantMessage` 的 `isSummary` 行（含无 requestId）在可见时立即走历史补译（不等待 turn 结束）并缓存到 `fallbackOutputs`。
- 单 session 512 KB / 30 天 TTL；接近宿主 `$.store` 4 MiB 总上限时按 `updatedAt` 淘汰最旧非当前 session；仍写失败时仅降级内存。
- 不翻译 thinking/工具结果/子代理消息；支持 compaction summary（`session.append door=compaction` 翻译缓存，UserMessage 渲染替换中文）；`/btw` overlay 不经过 hooks/ui.render，无法翻译。
- 自动 `away_summary` recap 没有宿主 `ui.render` 组件（参见 anthropics/claude-code #102794、#115144）：可在写入时翻译，但已生成行的原文/译文不能动态切换；`/recap` 命令输出是 `CommandOutput`，可正常动态切换。
