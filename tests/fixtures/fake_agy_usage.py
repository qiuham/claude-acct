"""假的 `agy -p /usage --output-format json`：照 acp-verify-report.md 第 8 步的真实输出。

先查 HOME 里有没有刚写的 last_check.timestamp（防自动升级）：没有就退出码 3，不打印。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

STAMP = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "last_check.timestamp"
FRESH_SECONDS = 60

if not STAMP.exists() or time.time() - STAMP.stat().st_mtime > FRESH_SECONDS:
    sys.stderr.write("would auto-update: no fresh last_check.timestamp\n")
    sys.exit(3)
sys.stdout.write(json.dumps({"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.99876, "reset_time": "2026-12-04T06:56:51Z"},
        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.6, "reset_time": "2026-11-27T11:56:51Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"},
        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]}]}}}) + "\n")
