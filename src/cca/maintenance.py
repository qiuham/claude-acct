"""维护清理：`cca clean`。

账号根目录里的原子写临时文件（Claude Code 的 `policy-limits.json.stamp.json.tmp.*` 等，以及 cca
缓存写盘的 `<cache>.json.<pid>.tmp`）异常退出后会永久留下；这些目录被所有会话的文件 watcher 反复扫描，
堆积后会把共享文件系统上的 statx 放大到打满 CPU。清理只处理白名单内、超过年龄阈值、类型是普通文件的
残留；锁文件、符号链接、目录、最近还在写的临时文件都不碰。不放进看门狗/quota-hint 的热路径，
需要时显式运行：

    cca clean --dry-run    # 只看会清什么
    cca clean              # 清一次（每轮最多 DELETE_LIMIT 个，剩下的再运行一次）
"""

from __future__ import annotations

import re
import stat
import time
from typing import TYPE_CHECKING

from cca.account.model import discover_profiles
from cca.errors import die, say, warn
from cca.paths import accounts_root, profile_dir

if TYPE_CHECKING:
    from pathlib import Path

DELETE_LIMIT = 500
CCA_TMP_MIN_AGE = 3600          # cca 自己缓存原子写的 tmp 正常毫秒级；超过 1 小时就是孤儿
PROFILE_TMP_MIN_AGE = 24 * 3600  # Claude Code 的 tmp 留 24 小时，避开任何慢刷新握手

# Claude Code 写在各号配置根目录的原子写临时文件（严格前缀 + .tmp. 后缀，不泛删任意 *.tmp.*）
_PROFILE_TMP_PATTERNS = (
    re.compile(r"^policy-limits\.json(?:\.stamp\.json)?\.tmp\.[A-Za-z0-9._-]+$"),
    re.compile(r"^\.oauth_refresh\.lock\.owner\.tmp\.[A-Za-z0-9._-]+$"),
    re.compile(r"^\.claude\.json\.tmp\.[A-Za-z0-9._-]+$"),
    re.compile(r"^\.credentials\.json\.tmp\.[A-Za-z0-9._-]+$"),
    re.compile(r"^\.last-update-result\.json\.tmp\.[A-Za-z0-9._-]+$"),
)
_CCA_CACHE_NAMES = ("_usage-cache.json", "_subscription-cache.json", "_reset-cache.json", "_renew-cache.json")
_CCA_TMP_PATTERNS = tuple(re.compile(rf"^{re.escape(name)}\.\d+\.tmp$") for name in _CCA_CACHE_NAMES)


def _is_profile_temp(name: str) -> bool:
    return any(pattern.match(name) for pattern in _PROFILE_TMP_PATTERNS)


def _is_cca_temp(name: str) -> bool:
    return any(pattern.match(name) for pattern in _CCA_TMP_PATTERNS)


def _collect(folder: Path, matcher, cutoff: float) -> tuple[list, int]:
    """返回 ([(path, size)], errors)；只看目录第一层，普通文件 + mtime 早于 cutoff。"""
    candidates, errors = [], 0
    try:
        entries = list(folder.iterdir())
    except OSError:
        return [], 1
    for entry in entries:
        if not matcher(entry.name):
            continue
        try:
            info = entry.lstat()
        except OSError:
            errors += 1
            continue
        # 不跟符号链接，不删目录，只清普通文件
        if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
            continue
        candidates.append((entry, info.st_size))
    return candidates, errors


def sweep(*, dry_run: bool = False, now: float | None = None, limit: int = DELETE_LIMIT,
          root: Path | None = None, account_dirs: list[Path] | None = None) -> dict:
    """扫描并按白名单删除旧临时文件；返回 {eligible, deleted, bytes, errors, remaining, paths}。"""
    now = time.time() if now is None else now
    accounts = accounts_root() if root is None else root
    profiles = ([profile_dir(name) for name in discover_profiles()]
                if account_dirs is None else list(account_dirs))
    candidates, errors = [], 0
    found, bad = _collect(accounts, _is_cca_temp, now - CCA_TMP_MIN_AGE)
    candidates += found
    errors += bad
    for folder in profiles:
        if not folder.is_dir():
            continue
        found, bad = _collect(folder, _is_profile_temp, now - PROFILE_TMP_MIN_AGE)
        candidates += found
        errors += bad
    eligible = len(candidates)
    take = candidates[:max(0, limit)]
    selected_paths = [str(path) for path, _size in take]
    deleted = freed = 0
    if not dry_run:
        for path, size in take:
            try:
                path.unlink()
            except OSError:
                errors += 1
                continue
            deleted += 1
            freed += size
    return {
        "eligible": eligible,
        "deleted": deleted,
        "bytes": freed,
        "errors": errors,
        "remaining": max(0, eligible - len(take)),
        "paths": selected_paths,
        "dry_run": dry_run,
    }


def _human_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024:.0f} KB"


def cmd_clean(args: list) -> int:
    """`cca clean [--dry-run]`。"""
    from cca.cli import parse_flags  # noqa: PLC0415 - cli 顶部用惰性导入，避免循环

    usage = "cca clean [--dry-run]"
    rest, flags = parse_flags(args, bool_flags=("--dry-run",), usage=usage)
    if rest:
        die(f"多余参数 {' '.join(rest)}；用法: {usage}")
    dry_run = bool(flags.get("--dry-run"))
    result = sweep(dry_run=dry_run)
    if not result["eligible"]:
        say("没有需要清理的遗留临时文件")
        return 0
    if dry_run:
        say(f"可清理 {len(result['paths'])} 个遗留临时文件（每轮最多 {DELETE_LIMIT} 个）"
            + (f"，另有 {result['remaining']} 个留到下一轮" if result["remaining"] else ""))
        for path in result["paths"][:20]:
            say(f"  {path}")
        if len(result["paths"]) > 20:  # noqa: PLR2004
            say(f"  … 还有 {len(result['paths']) - 20} 个")
    else:
        say(f"已清理 {result['deleted']} 个遗留临时文件（{_human_size(result['bytes'])}）"
            + (f"；还有 {result['remaining']} 个，再运行一次 cca clean" if result["remaining"] else ""))
    if result["errors"]:
        warn(f"清理中有 {result['errors']} 项失败（已跳过）")
    return 1 if result["errors"] else 0
