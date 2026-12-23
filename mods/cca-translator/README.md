# cca-translator

Claude Code Mod：**用户输入的中文先翻成英文再提交；Claude 的回复只在界面显示中文，模型历史和 transcript 保持英文。**

当前版本只做「输入门禁 + 回复正文显示」，不翻译 thinking、工具结果、`CLAUDE.md`、Skills 和文件内容。用户仍在原来的输入框打字回车，不需要额外界面或输入框。

## 安装（cca 一键开启）

```bash
cca translator install --all
# 或只给一个号开（在号会话里）：
cca translator install --profile 002 --key-file ~/.claude-accounts/ds/.api-key
```

它会按号装上 `cca-translator@mods`，并把插件配置写成：

```text
transport=command
key_file=<该账号的 ds/.api-key 绝对路径>
```

新开或重启这个号的会话后生效。**默认不需要启动任何服务、端口或 Unix socket**：插件每次翻译时通过 `$.process.run` 运行一次插件自带的 `bridge/translator_bridge.py --once`，文本用 stdin/stdout 的 JSON 传递，key 只由子进程读取。

也可以在 Claude Code 里查看/修改选项：

```text
/plugin configure cca-translator@mods
```

主要选项（完整说明在 `.claude-plugin/plugin.json`）：

```text
enabled=true
translate_input=true
translate_output=true
transport=command          # command=一次性子进程（默认）；http=连下面的常驻服务
key_file=                  # cca install 会写成 ds 号的 key 路径
endpoint=http://127.0.0.1:18765/translate
socket_path=
display_language=zh-Hans
timeout_ms=20000
protected_cjk=warn
translate_history=false
```

不用 cca 时也可以自己手动装：

```bash
claude plugin install cca-translator@mods
```

## 翻译调用

插件本身不保存 DeepSeek key，也不直接连 DeepSeek；它默认调用自带的 `bridge/translator_bridge.py`：

```text
python3 <plugin-root>/bridge/translator_bridge.py --once [--key-file <路径>]
stdin:  {"text":"...", "target":"en", "purpose":"prompt"}
stdout: {"text": "..."}
```

- `target`：输入门禁固定是 `en`；回复显示是 `display_language`（默认 `zh-Hans`）。
- `purpose`：`prompt` 或 `reply`。
- 非 0 退出、空文本、非法 JSON、占位符损坏都会按失败处理：
  - 输入失败：**阻止发送**，中文不会进模型；
  - 回复失败：界面保留英文原文，并提示一次。

### 自带的 DeepSeek 翻译桥

`bridge/translator_bridge.py` 是独立的标准库脚本，不 import cca：

```bash
# 默认的一次性调用（插件就是这么用它的，不监听端口）
printf '%s' '{"text":"请检查文件","target":"en"}' | \
  python3 mods/cca-translator/bridge/translator_bridge.py \
  --once --key-file "$HOME/.claude-accounts/ds/.api-key"
```

- 默认调用 `https://api.deepseek.com/chat/completions`，模型 `deepseek-flash`，`temperature=0`，显式关闭 thinking（`thinking.type=disabled`），并检查 `finish_reason`；
- 默认**直连**（不继承启动环境里的 `HTTP(S)_PROXY`），避免混用订阅号出口；需要代理时显式加 `--proxy`；
- 也支持 `DEEPSEEK_API_KEY` 环境变量、`--upstream`、`--model`、端口模式的 `--port`/`--socket`。

### 可选的常驻 HTTP 服务

只有把插件选项 `transport` 改为 `http` 时才需要：

```bash
python3 mods/cca-translator/bridge/translator_bridge.py \
  --key-file "$HOME/.claude-accounts/ds/.api-key" \
  --port 18765
```

```http
POST <endpoint>
content-type: application/json

{"text":"...", "target":"en", "purpose":"prompt"}
```

`socket_path` 非空时，插件用 Unix domain socket 连这个服务，绕过会话进程的代理；留空时走 `endpoint` 的 TCP 地址（默认 `127.0.0.1`）。常驻方式避免每次翻译的 Python 启动开销，适合频繁使用或共享给多个本地程序；普通单机使用默认的一次性方式就够了。

> 注意：使用 DeepSeek 翻译意味着被翻译的文本会发给 DeepSeek，不是匿名化；代码块、路径、URL 已由插件保护，不送给翻译服务。

## 行为边界

- 只处理交互式用户输入（`composer`，以及 `bridge` / 以用户身份提交的插件输入）；斜杠命令、`!` shell 命令、`isMeta` 和后台/peer/通知消息不翻译，避免破坏 `claude -p`、sideagent 和 cca 探活。
- 识别到的 fenced code block、行内代码、URL 和路径替换成占位符，不送翻译；翻译后要求每个占位符恰好出现一次且顺序不变，去掉占位符后的译文不能残留 CJK 字符（含全角中文标点）。简单分隔器不能保证识别出所有敏感内容，敏感项目请改用本机翻译服务。
- 受保护片段里含中文时由 `protected_cjk` 控制：`warn`（默认，提示一次后放行）、`allow`（静默放行）、`block`（直接阻止发送）。
- 回复只通过 `ui.render AssistantMessage` 改显示，不调用 `session.append`，不写 transcript。
- 默认只翻译当前轮次实时产生的回复；打开/恢复旧会话时不把历史回复再次发给翻译服务。需要旧回复也显示中文可设 `translate_history=true`。
- 流式回复有 700ms 防抖；新文本是旧文本的延续时取消旧翻译。
- 用户消息行显示中文原文的映射只在当前进程内存中；重开/恢复会话后已保存的模型历史是英文，用户消息可能显示英文。
- thinking 不翻译，仍按原样显示。

## 测试

```bash
claude plugin validate mods/cca-translator
claude plugin test mods/cca-translator
```

与 cca 的集成边界和后续方案见 `docs/specs/translator.md`。
