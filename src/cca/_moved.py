"""挪了位置的模块的旧名字 → 新名字（12-03 MR 190 把派活相关的模块从 cca.session / cca 挪进了 cca.dispatch）。

为什么要留旧名字：12-03 之前起的会话，它们的 sideagent MCP 服务是常驻进程，内存里还是旧代码，
派活时会按旧名字从磁盘导入——起守护进程用 `python -c "from cca.session.sideagent import serve; serve()"`，
函数里再临时导入 `cca.session.roster`、`cca.session.inbox`。代码一更新，这些名字在磁盘上没了，
那些会话就派不出活（报 No module named 'cca.session.sideagent'），只能等会话重启或 /mcp 重连。

做法：导入旧名字时直接给出新模块本身（同一个模块对象，不会有两份状态）。只做名字映射，不保证
旧代码和新模块的接口完全一致；那批旧会话都重启过以后（12-10 以后），这个文件和 cca/__init__.py
里那一行可以删掉。
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

MOVED = {
    **{f"cca.session.{name}": f"cca.dispatch.{name}" for name in (
        "backends", "inbox", "jobs", "permission", "roster", "sideagent", "sideagent_cli",
        "sideagent_records", "sideagent_server", "summary")},
    "cca.mcp_sideagent": "cca.dispatch.mcp_server",
    "cca.plugin": "cca.dispatch.plugin",
}


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path, target=None):  # noqa: ARG002 - 导入系统的固定签名
        return importlib.util.spec_from_loader(fullname, self) if fullname in MOVED else None

    def create_module(self, spec):
        return importlib.import_module(MOVED[spec.name])

    def exec_module(self, module):
        """新模块已经执行过了，什么都不用做。"""


def install() -> None:
    if not any(isinstance(finder, _Alias) for finder in sys.meta_path):
        sys.meta_path.append(_Alias())
