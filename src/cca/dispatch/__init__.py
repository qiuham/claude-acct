"""派活（sideagent）：MCP 工具 sideagent_*、各种后端（常驻 claude、挂上的原生会话、ACP 代理）、
任务记录、收件箱、面板插件。

和“号”那一块（cca.account、cca.api、cca.session 等）分开：这里只经过 cca.accounts_api 问号的事，
号那边只经过 cca.dispatch.api 碰这里。
"""
