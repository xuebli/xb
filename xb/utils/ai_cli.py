"""本机 AI 编码助手 CLI 探测与唤起。

xb 不直接调用模型 API。用户确认后，由所选助手使用自己的账号和模型配置处理任务。
"""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

# 只有确认裁决后才使用这些运行参数。查询模型使用独立的只读命令。
AI_CLIS = {
    "opencode": ("opencode", ("run", "--auto")),
    "claude": ("Claude Code", ("-p", "--dangerously-skip-permissions")),
    "codex": ("Codex CLI", ("exec", "--dangerously-bypass-approvals-and-sandbox")),
}


def detect_ai_clis() -> list[tuple[str, str]]:
    """探测本机可用的 AI CLI，返回 [(命令名, 显示名)]，按优先级排序。"""
    return [(cmd, display) for cmd, (display, _) in AI_CLIS.items() if shutil.which(cmd)]


def valid_model(value: object) -> bool:
    """只接受单个模型 ID；兼容多级 provider、版本号和 Claude 的 [1m] 后缀。"""
    return isinstance(value, str) and bool(re.fullmatch(r"[\w][\w./:@+\[\]-]{0,255}", value))


def _query(cwd: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            list(args), cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=10, env={**os.environ, "NO_COLOR": "1"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    # 不把助手的诊断日志或错误输出当模型名显示。
    return re.sub(r"\x1b\[[0-9;]*m", "", result.stdout) if result.returncode == 0 else ""


def _config(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _codex_models(cwd: Path):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    yield _config(home / "config.toml").get("model")
    try:
        catalog = json.loads(_query(cwd, "codex", "debug", "models"))
    except ValueError:
        catalog = None
    rows = catalog.get("models") if isinstance(catalog, dict) else catalog
    if not isinstance(rows, list):
        rows = _config(home / "models_cache.json").get("models")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("visibility", "list") == "list":
                yield row.get("slug") or row.get("id")


def _claude_models(cwd: Path):
    # Claude Code 没有列模型的子命令。只取模型字段，不回显整份配置或环境。
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    for path in (cwd / ".claude/settings.local.json", cwd / ".claude/settings.json", home / "settings.json"):
        config = _config(path)
        yield config.get("model")
        if isinstance(config.get("availableModels"), list):
            yield from config["availableModels"]
        if isinstance(config.get("env"), dict):
            yield from _claude_env(config["env"])
    yield from _claude_env(os.environ)
    # 从本机版本的帮助中提取别名，避免写死版本或把示例里的完整型号当作可用列表。
    help_text = _query(cwd, "claude", "--help")
    option = re.search(r"--model\s+<model>(.*?)(?=\n\s*-|\Z)", help_text, re.S)
    if option:
        yield from re.findall(r"['\"]([a-z][a-z0-9]*)['\"]", option[1])


def _claude_env(env):
    for key, value in env.items():
        if key in ("ANTHROPIC_MODEL", "ANTHROPIC_CUSTOM_MODEL_OPTION") or re.fullmatch(
            r"ANTHROPIC_DEFAULT_[A-Z0-9]+_MODEL", key
        ):
            yield value


def list_models(command_name: str, cwd: Path) -> list[str]:
    """按本机助手的原始顺序去重；旧版助手或查询超时时仍能手动指定模型。"""
    if command_name == "opencode":
        lines = _query(cwd, "opencode", "models").splitlines()
        candidates = (name for line in lines if re.fullmatch(r"[^/]+/[^/].*", name := line.strip()))
    elif command_name == "codex":
        candidates = _codex_models(cwd)
    elif command_name == "claude":
        candidates = _claude_models(cwd)
    else:
        raise ValueError(f"不支持的助手：{command_name}")
    return list(dict.fromkeys(model for model in candidates if valid_model(model)))


def invoke_ai_cli(command_name: str, prompt: str, cwd: Path, model: str | None = None) -> int:
    """前台唤起 AI CLI（继承 stdio，用户可看到裁决过程），返回退出码。"""
    _, flags = AI_CLIS[command_name]
    args = [command_name, *flags]
    if model is not None:
        if not valid_model(model):
            raise ValueError("请填写有效的模型 ID。")
        args.extend(["--model", model])
    return subprocess.run([*args, prompt], cwd=cwd).returncode
