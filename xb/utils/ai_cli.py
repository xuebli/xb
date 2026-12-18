"""xb 合并冲突时使用的 AI 助手。生成项目只共享 ai_catalog，不分发裁决权限。"""

import os
import re
import shutil
import subprocess
from pathlib import Path

from . import ai_catalog
from .ai_catalog import valid_model

AI_CLIS = {
    "opencode": ("opencode", ("run", "--auto")),
    "claude": ("Claude Code", ("-p", "--dangerously-skip-permissions")),
    "codex": ("Codex CLI", ("exec", "--dangerously-bypass-approvals-and-sandbox")),
}


def detect_ai_clis() -> list[tuple[str, str]]:
    """探测本机可用的 AI CLI，返回 [(命令名, 显示名)]，按优先级排序。"""
    return [(cmd, display) for cmd, (display, _) in AI_CLIS.items() if shutil.which(cmd)]


def _query(cwd: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            list(args), cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=10, env={**os.environ, "NO_COLOR": "1"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return re.sub(r"\x1b\[[0-9;]*m", "", result.stdout) if result.returncode == 0 else ""


def list_models(command_name: str, cwd: Path) -> list[str]:
    return ai_catalog.list_models(command_name, cwd, _query)


def invoke_ai_cli(command_name: str, prompt: str, cwd: Path, model: str | None = None) -> int:
    """前台唤起 AI CLI（继承 stdio，用户可看到裁决过程），返回退出码。"""
    _, flags = AI_CLIS[command_name]
    args = [command_name, *flags]
    if model is not None:
        if not valid_model(model):
            raise ValueError("请填写有效的模型 ID。")
        args.extend(["--model", model])
    return subprocess.run([*args, prompt], cwd=cwd).returncode
