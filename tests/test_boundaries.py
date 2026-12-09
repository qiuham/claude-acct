"""cca 分成两块，只经过各自的接口模块互相用：

- 派活（cca.dispatch.*）问号的事，只许 import cca.accounts_api；
- 号这边（cca 里别的模块）碰派活，只许 import cca.dispatch.api。
- 两边都能用的：cca.errors、cca.config、cca.paths、cca.proc（常量、路径、报错、进程在不在，没有业务）。
  但派活不碰号目录里面：从 cca.paths 只拿白名单里的几个，对话记录、登记表、settings.json、
  .claude.json 放在哪都经 cca.accounts_api 问（布局只写在 cca.session.native）。

按源码里的 import 语句查（函数里的延迟导入也算），不导入模块本身。
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401 - 本测试不导入 cca；照规矩先 import isolate

SRC = Path(__file__).resolve().parents[1] / "src"
NEUTRAL = {"cca", "cca.errors", "cca.config", "cca.paths", "cca.proc"}
ACCOUNTS_FACE = "cca.accounts_api"
DISPATCH_FACE = "cca.dispatch.api"


def module_name(path: Path) -> str:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _is_module(name: str) -> bool:
    base = SRC.joinpath(*name.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def imported(module: str, source: str) -> list:
    """这段源码 import 的 cca 模块（`from cca.x import y` 里 y 是子模块就算 cca.x.y）：[(行号, 模块)]。"""
    package = module if (SRC / module.replace(".", "/")).is_dir() else module.rpartition(".")[0]
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                head = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*head, base] if base else head)
            for alias in node.names:
                full = f"{base}.{alias.name}"
                found.append((node.lineno, full if _is_module(full) else base))
    return [(line, name) for line, name in found if name == "cca" or name.startswith("cca.")]


def violations(module: str, source: str) -> list:
    """这个模块越界的 import：[(行号, 模块, 原因)]。"""
    in_dispatch = module == "cca.dispatch" or module.startswith("cca.dispatch.")
    out = []
    for line, name in imported(module, source):
        target_dispatch = name == "cca.dispatch" or name.startswith("cca.dispatch.")
        if name in NEUTRAL or name == module:
            continue
        if in_dispatch and not target_dispatch and name != ACCOUNTS_FACE:
            out.append((line, name, "派活只许经过 cca.accounts_api 问号的事"))
        if not in_dispatch and target_dispatch and name != DISPATCH_FACE:
            out.append((line, name, "号这边只许经过 cca.dispatch.api 碰派活"))
    return out


# 派活从 cca.paths 只许拿这几个（仓库位置、派活自己的排查文件）；号目录里的路径都经 cca.accounts_api 问
DISPATCH_PATHS_ALLOWED = {"repo_root", "mcp_stack_file"}


def forbidden_names(module: str, source: str) -> list:
    """派活模块从 cca.paths 拿了不在白名单里的名字，或整个导入了 cca.paths：[(行号, 写法)]。"""
    if not (module == "cca.dispatch" or module.startswith("cca.dispatch.")):
        return []
    package = module if (SRC / module.replace(".", "/")).is_dir() else module.rpartition(".")[0]
    found = []
    for node in ast.walk(ast.parse(source)):
        base = (node.module or "") if isinstance(node, ast.ImportFrom) else ""
        if isinstance(node, ast.ImportFrom) and node.level:      # from ..paths import x、from .. import paths
            head = package.split(".")[: len(package.split(".")) - node.level + 1]
            base = ".".join([*head, base] if base else head)
        if isinstance(node, ast.ImportFrom) and base == "cca.paths":
            found += [(node.lineno, f"cca.paths.{alias.name}") for alias in node.names
                      if alias.name not in DISPATCH_PATHS_ALLOWED]
        elif isinstance(node, ast.ImportFrom) and base == "cca":
            found += [(node.lineno, "cca.paths") for alias in node.names if alias.name == "paths"]
        elif isinstance(node, ast.Import):
            found += [(node.lineno, "cca.paths") for alias in node.names if alias.name == "cca.paths"]
    return found


class BoundaryTest(unittest.TestCase):
    def test_source_tree_respects_boundaries(self):
        found = []
        for path in sorted((SRC / "cca").rglob("*.py")):
            for line, name, why in violations(module_name(path), path.read_text(encoding="utf-8")):
                found.append(f"{path.relative_to(SRC)}:{line} import {name}：{why}")
        self.assertEqual(found, [])

    def test_dispatch_does_not_reach_into_account_dirs(self):
        found = [f"{path.relative_to(SRC)}:{line} import {name}"
                 for path in sorted((SRC / "cca" / "dispatch").rglob("*.py"))
                 for line, name in forbidden_names(module_name(path), path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [])

    def test_forbidden_name_is_caught(self):
        self.assertEqual(forbidden_names("cca.dispatch.x", "from cca.paths import global_config_file, repo_root\n"),
                         [(1, "cca.paths.global_config_file")])
        self.assertEqual(forbidden_names("cca.dispatch.x", "from cca import paths\nimport cca.paths\n"),
                         [(1, "cca.paths"), (2, "cca.paths")])
        self.assertEqual(forbidden_names("cca.dispatch.x", "from ..paths import profile_dir\nfrom .. import paths\n"),
                         [(1, "cca.paths.profile_dir"), (2, "cca.paths")])
        self.assertEqual(forbidden_names("cca.session.native", "from cca.paths import profile_dir\n"), [])

    def test_both_faces_exist(self):
        self.assertTrue(_is_module(ACCOUNTS_FACE))
        self.assertTrue(_is_module(DISPATCH_FACE))


class BoundaryCounterExampleTest(unittest.TestCase):
    """反例：越界的写法必须被查出来，否则上面那条测试什么也没证明。"""

    def test_dispatch_importing_account_internals_is_caught(self):
        for source in ("from cca.report import _fetch_list_rows\n",
                       "def f():\n    from cca.account.model import discover_profiles\n",
                       "import cca.env\n",
                       "from cca.session import native\n"):
            with self.subTest(source=source):
                self.assertTrue(violations("cca.dispatch.mcp_server", source))

    def test_account_side_importing_dispatch_internals_is_caught(self):
        for source in ("from cca.dispatch import sideagent\n",
                       "def f():\n    from cca.dispatch.roster import read\n",
                       "import cca.dispatch.inbox\n",
                       "from cca.dispatch.mcp_server import register\n"):
            with self.subTest(source=source):
                self.assertTrue(violations("cca.account.lifecycle", source))

    def test_relative_import_is_resolved(self):
        self.assertTrue(violations("cca.dispatch.attach", "from ..session import native\n"))

    def test_faces_and_neutral_modules_are_allowed(self):
        self.assertEqual(violations("cca.dispatch.attach",
                                    "from cca import accounts_api\nfrom cca.paths import profile_dir\n"
                                    "from cca.dispatch import roster\n"), [])
        self.assertEqual(violations("cca.account.lifecycle",
                                    "from cca.dispatch import api\nfrom cca.dispatch.api import cmd_mcp\n"), [])


if __name__ == "__main__":
    unittest.main()
