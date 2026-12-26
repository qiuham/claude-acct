# cca-translator

Claude Code Mod：**输入的中文先翻成英文再提交；Claude 的回复在生成过程中流式显示中文，模型历史与 transcript 保持英文。**

当前做「输入门禁 + 回复正文流式显示 + 完成后兜底翻译」，不翻译 thinking、工具调用/结果、`CLAUDE.md`、Skills、文件内容。仍在原输入框输入回车，不需要额外界面。

## 安装（cca 一键开启）

```bash
cca translator install --all
# 或只给一个号开：
cca translator install --profile ds --key-file ~/.claude-accounts/ds/.api-key
cca translator status --all
cca translator test --profile ds   # 用当前配置实际翻译一句，验证 key/代理/桥
```

`install` 会按号安装 `cca-translator@mods`，并把插件配置精简为三项（也可手动执行 `claude plugin install cca-translator@mods`）：

```text
enabled=true
key_file=<ds/.api-key 绝对路径>
proxy=<留空=跟随 CCA/Claude 环境代理；none=强制直连；URL=显式覆盖>
```

默认 `proxy` 留空，bridge 从 Claude 进程继承 CCA 已注入的账号代理（账号代理变化时自动跟随）；`--proxy none` 写 `none` 强制直连，`--proxy URL` 显式覆盖。含用户名/密码的 URL 会被拒绝写入 settings.json。旧版遗留选项会被清理；新开或重启该号会话后生效。**不需要常驻服务、端口或 Unix socket**：插件在需要翻译时通过 `$.process.run` 运行一次自带 `bridge/translator_bridge.py --once`，文本与代理配置走 stdin/stdout JSON，key 只由子进程读取。

## 行为

- **输入（fail-closed）**：用户提交的中文先分块翻译成英文；若输入失败、返回异常或占位符校验失败，**阻止发送**，中文不会进入模型。纯英文/代码/路径等保持原样通过。
- **保护内容**：代码块、行内代码、URL、路径会被占位符替换，翻译后校验每个占位符恰好一次、无未知占位符；代码块/路径/URL 中发现中文会直接阻止发送，避免中文被带入模型。
- **显式标记**：模板中要求全角标点规范化（英文回复里不出现全角标点），并校验英文结果不含 CJK 字符。
- **回复**：主循环的 `turn.complete` 到达后按最终正文逐块翻译（`zh-Hans`）；**ESC 中止的 turn 也会翻译最终正文**。失败/超时/超长时界面保留英文原文，不阻塞对话。
- **流式中文显示**：`turn.step` 在模型输出过程中按段落/句末标点增量切段并后台翻译（首段阈值 20 字符、后续 80 字符；纯代码段直通；每步墙钟预算 15s），直接把中文 text chunk 流式送给界面；`session.append` 写入前把消息文本还原成英文原稿（transcript/模型历史仍为英文）并预写中文缓存，`ui.render` 同时查流式映射避免闪回英文。首个中文会等首个完整句/段翻译完成；失败段回退英文，并在 turn 完成后全量补译。
- **翻译语境**：bridge 固定提示文本可能来自软件开发对话，使用对应语言的工程术语并保留 identifier/命令/API 名称；`AGENTS.md` 支持全局共享 `~/.claude/translator/AGENTS.md`、账号级 `$CLAUDE_CONFIG_DIR/translator/AGENTS.md` 和项目级 `.claude/translator/AGENTS.md`，按此顺序合并（总 ≤1200 字符，仅作术语/风格偏好，不能覆盖固定规则；请只放可信内容），每次实际翻译前重新读取并注入（读取超时 1.2s 则按无上下文继续）。滚动 recap 仅保存在插件内存中（away_summary 到达时更新，即使翻译关闭也更新；不落盘），作为有界 ≤600 字符、prompt ≤400 的 user 消息参考块注入每次翻译；翻译 recap 自身时不注入刚更新的 recap；repair 与 bad_response 回退重试不带 context/instructions；输出若回显 `<CTX_...>` 标签则拒绝。
- **身份绑定**：输入通过 `session.append` 的 `e.uuid`（`door=prompt`）绑定到实际提交消息；回复通过 `requestId` / `firstBlockRenderId` / 文本 hash 匹配。并发 pending 输入按 FIFO 匹配，歧义时保留英文，不猜。
- **持久化**：翻译结果按会话写入插件私有 `$.store`（版本化 CAS + 短暂防抖合并），完全退出重开后可恢复中文显示（包括 ESC 后的消息，只要在退出前已完成翻译）。超大历史按上限裁剪。
- **显示切换**：`original` 显示原始 transcript 英文对话（用户消息=实际发送的英文译文，助手消息=英文原文）；`translated` 显示中文界面（用户消息=中文原文，助手消息=中文译文）。
- **可见范围**：仅处理主循环（`agentId == null`）的 `UserMessage` / `AssistantMessage` 正文、compaction summary、`/recap` 输出与自动 recap 行；thinking、工具结果、子代理消息、`/btw` 内置 overlay 不翻译（`/btw` 不走 hooks/ui.render）。
- **recap**：`/recap` 命令的 `CommandOutput` 支持翻译并按 `F2/Alt+Z` 切换原文/译文；自动 `away_summary` recap 行在写入时翻译为中文（没有宿主渲染 hook，已生成的行不能再动态切回英文，切换显示模式后对后续 recap 生效）。
- **AskUserQuestion 对话框**：Claude 提问时通过 `ui.render`（`AskUserQuestion`）把 `question`、`header`、`description`、选项 `label`/`description`、`placeholder`/`unit` 译为中文并保留原 schema/`multiSelect`/数值范围等字段；`tool.call` 时提前后台翻译，完成后 `$.ui.invalidate` 重绘；相同文本缓存复用；显示原文模式或关闭翻译时保持英文；`preview` 不翻译。`tool.run` 会把结果中由译文产生的键/选项标签还原为原英文，并对用户输入的中文自定义回答回译为英文（翻译失败保留原文）。
- **历史补译**：恢复会话或 rewind 后，尚未翻译的旧助手回复与历史 `/recap` 输出在可见时后台补译并写入缓存；已缓存的直接显示中文。
- **流式限制**：按句/段翻译粒度不如整段上下文连贯，首个中文要等句界 + 翻译延迟；关闭翻译或显示原文模式时 `turn.step` 原样透传。
- **输入回填**：rewind 或按 ⬆️ 召回历史时，若回填的是之前翻译后的英文 prompt，插件按缓存映射恢复当时的中文原文。
- **宿主限制**：`/resume` 选择列表和 /rewind 菜单本身由 Claude Code 直接绘制，不走 Mods 的 `ui.render`，插件无法改写这些列表文字；只处理进入会话后的消息与回填输入。自动 `away_summary` recap 行也没有 `ui.render` 组件（参见 anthropics/claude-code #102794、#115144）。

## 会话内命令

安装并与面板插件一起使用时，命令挂在现有 `/cca` 下：

```text
/cca translate                 查看当前状态
/cca translate on              开启翻译（写回插件 enabled）
/cca translate off             关闭翻译
/cca translate original        显示原始英文对话（用户英文译文 + 助手英文原文）
/cca translate translated      显示中文界面（用户中文原文 + 助手中文译文）
/cca translate status          查看状态
/cca translate toggle          切换开关
/cca translate display         切换原文/译文显示
```

没装面板插件时 translator 会兜底注册 `/cca`；装了面板则由面板统一分发 `translate` 子命令。

## 旁路提问 `/cca btw`

```text
/cca btw <问题>     读取当前会话上下文做一次无工具单轮回答，显示在 Pane 浮层中
/cca btw            重开最近一次旁问
/cca btw clear      清空旁问历史
```

- 中文问题先翻成英文再调 `$.model.complete({ from: {} })`，回答再翻成中文；
- 只显示在临时 Pane 里，不写入 transcript、不返回 command 输出、不进入后续模型上下文；
- `[` / `]` 翻看最近 20 条旁问记录，`Esc` 关闭 Pane；Pane 内 `F2/Alt+Z` 也可切换原文/译文显示；
- 问题翻译失败会取消请求（不会把中文发给模型）；回答翻译失败时显示英文原文并提示。

## 翻译桥

`bridge/translator_bridge.py` 是独立标准库脚本，不 import cca，只做一次性调用：

```bash
printf '%s' '{"segments":[{"id":"s0","text":"请检查文件"}],"target":"en","purpose":"prompt","proxy":"http://..."}' | \
  python3 mods/cca-translator/bridge/translator_bridge.py \
  --once --key-file "$HOME/.claude-accounts/ds/.api-key" --timeout 18
```

- 请求：stdin JSON，字段 `segments[]`（每项 `text`，可带定向修复字段 `previousOutput`/`reason`）、可选 `context[]`、`target`（`en`/`zh-Hans`）、`purpose`、`proxy`；也兼容旧的单 `text`。
- 响应：stdout `{"protocol":1,"segments":[...]}`；失败时非 0 退出，stderr 输出结构化错误 JSON（`timeout/proxy/network/auth/rate_limit/http_status/bad_response/truncated/key_error/input_too_long`），不泄露 key 或代理凭据。
- 上游：DeepSeek `https://api.deepseek.com/chat/completions`，模型 `deepseek-flash`，`temperature=0`，显式关闭 thinking，检查 `finish_reason`；不跟随重定向。
- 代理：由 stdin JSON 的 `proxy` 指定（也支持 `--proxy`）；不继承启动环境代理，避免混用订阅号出口。
- 限制：单次最多 24 段、总长 60k 字符；整体 deadline 通过信号控制。

## 测试

```bash
claude plugin test mods/cca-translator
python3 -m unittest tests.test_translator   # 在仓库根目录
```
