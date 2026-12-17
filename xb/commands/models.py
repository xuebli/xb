"""xb models 及 add/sync 共用的交互式模型选择器。"""

import json
import re
import sys
from functools import wraps
from pathlib import Path

import click
from rich.console import Console
from rich.live import Live
from rich.text import Text

from ..utils.ai_cli import AI_CLIS, detect_ai_clis, list_models, valid_model
from ..utils.click_helpers import HELP_CONTEXT, ChineseHelpCommand

console = Console()


def assistant_option(fn):
    return click.option(
        "--ai", type=click.Choice(tuple(AI_CLIS), case_sensitive=False),
        help="指定 AI 助手：opencode、claude 或 codex。",
    )(fn)


def ai_options(fn):
    """add/sync 共用参数，在写入项目之前检查显式选择。"""
    @assistant_option
    @click.option("--model", "-m", help="直接使用完整模型 ID；不传时可输入名字搜索。")
    @click.option("--no-ai", is_flag=True, help="不自动启动 AI 助手。")
    @wraps(fn)
    def checked(*args, **kwargs):
        ai, model = kwargs.get("ai"), kwargs.get("model")
        if kwargs.get("no_ai") and (ai or model is not None):
            raise click.UsageError("--no-ai 不能和 --ai 或 --model 一起使用。")
        if model is not None and not valid_model(model):
            raise click.BadParameter("请填写完整模型 ID，不要带空格或命令参数。", param_hint="--model")
        if ai and not kwargs.get("dry_run"):
            choose_assistant(ai)
        return fn(*args, **kwargs)

    return checked


def _preference_file() -> Path:
    return Path(click.get_app_dir("xb")) / "ai-models.json"


def _preferences() -> dict[str, str]:
    try:
        saved = json.loads(_preference_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    return {k: v for k, v in saved.items() if k in (*AI_CLIS, "last") and valid_model(v)}


def remember(assistant: str, model: str | None) -> bool:
    """只保存助手名及各自上次选中的 ID，选择默认模型则清除对应偏好。"""
    saved = _preferences()
    saved["last"] = assistant
    if model:
        saved[assistant] = model
    else:
        saved.pop(assistant, None)
    path = _preference_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with click.open_file(path, "w", encoding="utf-8", atomic=True) as stream:
            json.dump(saved, stream, ensure_ascii=False, indent=2)
    except OSError:
        return False
    return True


def choose_assistant(ai: str | None, interactive: bool = True) -> str:
    available = dict(detect_ai_clis())
    if ai:
        if ai not in available:
            raise click.ClickException(f"找不到 {ai}，请先安装它或改用其他助手。")
        return ai
    if not available:
        raise click.ClickException("本机未找到 OpenCode、Claude Code 或 Codex CLI。")
    commands = list(available)
    last = _preferences().get("last")
    if len(commands) == 1:
        return commands[0]
    if not interactive:
        if last in available:
            return last
        raise click.UsageError("本机有多个助手，请用 --ai 指定一个，例如 --ai opencode。")
    for idx, label in enumerate(available.values(), 1):
        console.print(f"  {idx}. {label}")
    choice = click.prompt(
        "选择 AI 助手", type=click.IntRange(1, len(commands)),
        default=commands.index(last) + 1 if last in commands else 1,
    )
    return commands[choice - 1]


def search_models(models: list[str], query: str) -> list[str]:
    """支持空格分词和忽略分隔符，例如 gpt54、openai mini。"""
    if not query.strip():
        return models

    def compact(text: str) -> str:
        return re.sub(r"[._:/\s-]", "", text.casefold()) or text.casefold()

    terms = [compact(word) for word in query.split()]
    exact = query.strip().casefold()
    matches = []
    for model in models:
        name = compact(model)
        if all(part in name for part in terms):
            matches.append(model)
    # 同时存在相似名称时优先完全匹配的 ID；同名的不同服务商保持原顺序。
    return sorted(matches, key=lambda m: (m.casefold() != exact, m.rsplit('/', 1)[-1].casefold() != exact))


def _choices(models: list[str], previous: str | None, query: str) -> list[str]:
    # 空串是助手默认模型；None 只表示用户取消。
    options = [""] if not query.strip() else []
    if previous:
        options.insert(0, previous)
    options.extend(models)
    matches = search_models(list(dict.fromkeys(options)), query)
    typed = query.strip()
    if valid_model(typed) and not any(m.casefold() == typed.casefold() for m in matches):
        matches.append(typed)
    return matches


def _menu(assistant, query, choices, index, previous, models) -> Text:
    height = min(9, max(1, console.height - 5))
    start = max(0, min(index - height // 2, len(choices) - height))
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(f"{AI_CLIS[assistant][0]} · 选择模型  ", style="bold cyan")
    text.append(f"{index + 1 if choices else 0}/{len(choices)}\n", style="dim")
    text.append("搜索  ", style="bold")
    text.append(query or "输入模型名或服务商", style="cyan" if query else "dim")
    text.append("▏\n", style="cyan")
    if not models:
        text.append("没读到模型列表。可使用默认模型，或直接输入完整 ID。\n", style="yellow")
    if not choices:
        text.append("未找到匹配项，请修改关键词或输入完整模型 ID。\n", style="yellow")
    for n, value in enumerate(choices[start:start + height], start):
        label = value or "使用助手默认模型"
        if value and value == previous:
            label += "  · 上次使用" if value in models else "  · 上次使用，本次未列出"
        elif value and value not in models:
            label = f"手动使用：{value}（列表外）"
        line = Text(("❯ " if n == index else "  ") + label)
        if query.strip():
            line.highlight_words(query.split(), "bold yellow", case_sensitive=False)
        if n == index:
            line.stylize_before("bold cyan")
        text.append(line).append("\n")
    text.append("↑↓ 选择  回车确认  Ctrl+U 清空  Esc 取消", style="dim")
    return text


def pick_model(assistant: str, cwd: Path, query: str = "") -> str | None:
    """从助手读取一次候选，之后所有按键只操作内存中的列表。"""
    previous = _preferences().get(assistant)
    with console.status(f"正在读取 {AI_CLIS[assistant][0]} 的模型列表…"):
        models = list_models(assistant, cwd)
    index = 0
    choices = _choices(models, previous, query)
    with Live(console=console, auto_refresh=False, transient=True) as live:
        while True:
            live.update(_menu(assistant, query, choices, index, previous, models), refresh=True)
            # Click 在 Unix 可能一次读到多个字符，在 Windows 方向键为双字符。
            keys = click.getchar()
            if not keys:
                return None
            for key in re.findall(r"\x1b(?:\[[0-9;]*|O)[A-Za-z~]|[\x00\xe0].|.", keys, re.S):
                if key in ("\x1b", "\x03", "\x04"):
                    return None
                if key in ("\r", "\n"):
                    if choices:
                        return choices[index]
                elif key in ("\x1b[A", "\x1bOA", "\x00H", "\xe0H", "\x10"):
                    index = (index - 1) % max(1, len(choices))
                elif key in ("\x1b[B", "\x1bOB", "\x00P", "\xe0P", "\x0e"):
                    index = (index + 1) % max(1, len(choices))
                else:
                    if key in ("\x7f", "\b"):
                        query = query[:-1]
                    elif key == "\x15":
                        query = ""
                    elif key.isprintable() and len(query) < 256:
                        query += key
                    else:
                        continue
                    index = 0
                    choices = _choices(models, previous, query)


@click.command(cls=ChineseHelpCommand, context_settings=HELP_CONTEXT)
@assistant_option
@click.argument("query", required=False, default="")
def models(ai: str | None, query: str):
    """搜索并预选合并冲突时使用的模型，不会启动 AI 裁决。

    示例：xb models --ai opencode gpt
    """
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    assistant = choose_assistant(ai, interactive)
    if not interactive:
        for model in search_models(list_models(assistant, Path.cwd()), query):
            click.echo(model)
        return
    selected = pick_model(assistant, Path.cwd(), query)
    if selected is not None:
        if not remember(assistant, selected):
            raise click.ClickException(f"没能保存模型选择，请检查 {_preference_file()} 的写入权限。")
        click.echo(f"已预选 {AI_CLIS[assistant][0]} · {selected or '使用助手默认模型'}")
