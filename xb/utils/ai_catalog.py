"""只读模型目录，供 xb 命令和生成项目共用。此模块不包含执行裁决的命令。"""

import json
import os
import re
from pathlib import Path

try:
    import tomllib
except ImportError:  # 生成项目也支持 Python 3.10，可直接用 Codex 自带模型目录。
    tomllib = None


def valid_model(value: object) -> bool:
    """只接受单个模型 ID；兼容多级 provider、版本号和 Claude 的 [1m] 后缀。"""
    return isinstance(value, str) and bool(re.fullmatch(r"[\w][\w./:@+\[\]-]{0,255}", value))


def _config(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
        data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _codex_models(cwd: Path, query):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if tomllib:
        yield _config(home / "config.toml").get("model")
    try:
        catalog = json.loads(query(cwd, "codex", "debug", "models"))
    except ValueError:
        catalog = None
    rows = catalog.get("models") if isinstance(catalog, dict) else catalog
    if not isinstance(rows, list):
        rows = _config(home / "models_cache.json").get("models")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("visibility", "list") == "list":
                yield row.get("slug") or row.get("id")


def _claude_models(cwd: Path, query):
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
    help_text = query(cwd, "claude", "--help")
    option = re.search(r"--model\s+<model>(.*?)(?=\n\s*-|\Z)", help_text, re.S)
    if option:
        yield from re.findall(r"['\"]([a-z][a-z0-9]*)['\"]", option[1])


def _claude_env(env):
    for key, value in env.items():
        if key in ("ANTHROPIC_MODEL", "ANTHROPIC_CUSTOM_MODEL_OPTION") or re.fullmatch(
            r"ANTHROPIC_DEFAULT_[A-Z0-9]+_MODEL", key
        ):
            yield value


def list_models(command_name: str, cwd: Path, query) -> list[str]:
    """按本机助手的原始顺序去重；旧版助手或查询超时时仍能手动指定模型。"""
    if command_name == "opencode":
        lines = query(cwd, "opencode", "models").splitlines()
        candidates = (name for line in lines if re.fullmatch(r"[^/]+/[^/].*", name := line.strip()))
    elif command_name == "codex":
        candidates = _codex_models(cwd, query)
    elif command_name == "claude":
        candidates = _claude_models(cwd, query)
    else:
        raise ValueError(f"不支持的助手：{command_name}")
    return list(dict.fromkeys(model for model in candidates if valid_model(model)))
