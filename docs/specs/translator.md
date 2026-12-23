# cca-translator：输入英文门禁 + 回复中文显示（及 cca 集成边界）

状态：插件原型 + 独立 DeepSeek 翻译桥已实现；cca Python 侧尚未接入。

## 目标

在尽量不改变现有使用方式的前提下：

1. 用户在 Claude Code 原输入框输入中文，实际进入模型上下文的是英文；
2. Claude 的正常回复正文在界面上显示中文，但 `session.append` / transcript 只保存英文；
3. 翻译失败时输入宁可不发送（fail-closed），回复翻译失败则保留英文原文显示（display-only）；
4. 翻译只用 DeepSeek，密钥与出网由独立服务管理，不混用 Claude 订阅号代理；
5. 插件与 cca 只做“可选搭配”，不做运行时强耦合。

明确不做（第一版）：

- 不翻译 thinking（不挂 `turn.step`，不碰 signed thinking）；
- 不翻译工具调用/工具结果、`CLAUDE.md`、Skills、附件；默认也不自动翻译历史/恢复的回复（`translate_history=true` 可开）；
- 不做完整“模型上下文绝无中文”的承诺——代码注释、工具输出、文件内容仍可能含中文；
- 不修改模型历史来塞中文译文。

## 分层与耦合边界

```text
┌────────────────────────────────────────────┐
│ Claude Code 会话（Mods API）                │
│  mods/cca-translator                       │
│   ├─ prompt.submit  → 中文输入门禁          │
│   ├─ ui.render UserMessage / AssistantMessage│
│   └─ session.end                            │
└──────────────────┬─────────────────────────┘
                   │ 通用 HTTP JSON 契约
                   │ POST /translate {text,target,purpose}
                   │ （127.0.0.1 TCP 或 Unix socket）
┌──────────────────▼─────────────────────────┐
│ 独立翻译服务（可换实现）                    │
│  mods/cca-translator/bridge/translator_bridge.py
│   ├─ 持有 DeepSeek key                      │
│   ├─ 调 DeepSeek OpenAI 兼容接口            │
│   └─ 独立出网/代理设置                      │
└────────────────────────────────────────────┘
```

### 插件侧（不依赖 cca）

- 不 import cca 模块，不读取 `~/.cca`、`~/.claude-accounts` 等路径；
- 只通过 `userConfig` 拿 `endpoint` / `socket_path` / `enabled` 等非敏感配置；
- 只调用一个通用的翻译 HTTP 契约；任何实现该契约的服务都能用；
- 不直接连 DeepSeek、不接触 API key。

### 翻译服务侧（可独立运行，也可由 cca 托管）

- 服务自己读 key、选模型、决定代理；key 不进入 Claude 会话环境，也进不了插件进程；
- 自带 `translator_bridge.py` 可用 `--key-file ~/.claude-accounts/ds/.api-key` 直接复用 cca 的 `ds` 号 key，但它本身不 import cca；
- 默认 `--proxy` 为空时直连 DeepSeek，不继承会话的 `HTTP(S)_PROXY`，避免把翻译请求混进订阅号出口；
- 若后续由 cca 托管，可以新增 `cca translator serve`，把 `--key-file` / 代理 / 监听 socket 统一在 cca 侧管理，插件不需要改。

### Claude Code 侧

官方 Mods API 已提供所需能力：

- `prompt.submit`：改写或 `{ drop }` 阻止提交；
- `ui.render`：`AssistantMessage`、`UserMessage` 只改绘制文本，不改存储；
- `$.http.fetch` 的 `socketPath`：走 Unix socket，明确不走 TCP 代理；
- `.catch`：失败时兜底阻断输入。

当前本机版本为 Claude Code `2.1.354`；Mods API 仍在演进，所以把“输入英文门禁”和“中文显示”解耦：显示 hook 失效最多回退英文，不影响出站门禁。

## 后续 cca 集成（建议按阶段做，不一次耦合）

阶段 1（已完成）：

- 插件作为独立目录放在 `mods/cca-translator/`，注册到 cca 的 `.claude-plugin/marketplace.json`；
- 提供独立 `translator_bridge.py`，可手动启动；
- 不改 cca Python 代码。

阶段 2（可选，运行时解耦）：

- cca 增加可选命令（例如 `cca translator serve`）管理翻译桥：读取本地 `ds` 号 key、提供 Unix socket（如 `~/.cca/translator/translator.sock`）、配置独立代理；
- 插件配置里填 `socket_path=~/.cca/translator/translator.sock` 即可；插件仍只认 `endpoint`/`socket_path`；
- 翻译桥进程可被 cca 的 watchdog 或 systemd 拉起，也可完全手动运行，不是 Claude 会话的一部分。

阶段 3（可选，安装/配置便利）：

- cca 在 `cca plugin install --all` 时增加显式开关，或提供 `cca translator install --all`，把 `cca-translator@mods` 写进各号 `enabledPlugins` 并以统一非敏感配置写入 `pluginConfigs`；
- 统一配置可放 `~/.cca/defaults/translator.json`，由 cca 生成各号 `settings.json` 的 `pluginConfigs`；插件仍只从 host 的 `register(on, options)` 读值；
- 不建议让插件直接读取 cca 状态目录或调用 `cca` CLI——那会让插件离开 cca 就不能用。

阶段 4（可选，持久显示缓存）：

- 当前用户原文映射和回复译文缓存在进程内存，会话恢复后用户行可能显示英文；
- 如需要跨重启/换号恢复中文显示，可由 cca 提供共享缓存目录或由插件新增通用 `cache_dir` 配置（不默认指向 cca 目录）；
- 缓存按会话/消息/内容 hash 存，不写入 transcript，不动 `session.append`。

## 失败与安全检查

- 输入翻译失败、超时、非 2xx、非法 JSON、空译文、占位符数量不符、去掉占位符后仍有 CJK：全部 `{ drop }`，中文不提交给 Claude。
- 只有 `composer`、`bridge`、以及以用户身份提交的插件输入会翻译；`/`、`!` 开头、slash command、`isMeta`、后台/peer/通知不翻译，避免影响 `claude -p`、sideagent、cca 探活。
- 回复翻译只改 `ui.render` 返回的文本，不调用 `session.append`，不写 transcript；默认只在当前轮次（`turn.start` 到 `turn.complete` 后短暂窗口）翻译新回复，恢复历史不自动外发；失败保留英文并提示一次。
- 代码块、行内代码、URL、路径用随机占位符保护；插件不把受保护内容发给翻译服务。
- 翻译服务不记录正文，只记录请求行/状态；key 在服务侧。

## 已知限制

- thinking 仍按原样显示，不翻译；如果以后要做，另开一个基于 `turn.step` 的独立模块，保留原始 signed block，仅实时显示翻译。
- 用户消息行原始中文只在当前进程内存映射；重启/恢复后用户行显示英文。历史回复默认不回译；`translate_history=true` 时会在渲染时重新请求翻译。
- 代码块里的中文注释不会翻译，因为它属于受保护片段；这仍可能成为模型上下文中的中文来源。
- 模型本身生成的中文、工具输出、Skills/CLAUDE.md 等不受该插件控制。
- 需要 Claude Code 支持 Mods API（当前验证版本 `2.1.354`）；`ui.render` 组件名和 hook 细节随版本变化时需要跟着升级。
