"""合并前后对照项目实际的启动配置。只读文件，不执行项目里的 Python 或 JS。"""

import ast
import json
import re
from pathlib import Path

import yaml

NETWORK_RULE = (
    "保留项目原有的网络启动行为：前后端监听地址、端口、HTTP/HTTPS、证书、"
    "网卡选择及浏览器自动打开的网址。以合并前的项目代码为准，不能因为模板或旧文档的"
    "默认值不同就切换局域网与仅本机访问。注意 /api 的回环代理地址不是监听地址。"
    "遇到矛盾请保留原行为并说明，不要自行提交或推送。"
)


def _python(source: str) -> dict[str, str]:
    """检查 uvicorn 的参数和 dev.py 传给 Vite 的启动参数，不把探活地址当成监听地址。"""
    fields = {}
    bindings = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            # 只追踪直接写死的地址和端口；不把读取配置失败时的 None 当作端口。
            if not isinstance(node.value.value, (int, str)):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = str(node.value.value)
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value in {
                    "VITE_DEV_PORT",
                    "VITE_BACKEND_PORT",
                }:
                    fields[key.value] = ast.unparse(value)
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if not isinstance(node.func.value, ast.Name):
            continue
        call = f"{node.func.value.id}.{node.func.attr}"
        if call in {"webbrowser.open", "webbrowser.open_new", "webbrowser.open_new_tab"}:
            fields[call] = ast.unparse(node.args[0]) if node.args else ""
        if call != "uvicorn.run":
            continue
        for arg in node.keywords:
            if arg.arg in {"host", "port"}:
                value = arg.value
                fields[f"uvicorn.run.{arg.arg}"] = (
                    str(value.value) if isinstance(value, ast.Constant) else ast.unparse(value)
                )
            elif arg.arg in {"ssl_keyfile", "ssl_certfile"}:
                fields["HTTPS"] = "启用"
    for name in ("host", "backend_host", "frontend_port", "backend_port"):
        if name in bindings and any(re.search(rf"\b{name}\b", arg) for arg in fields.values()):
            fields[name] = bindings[name]
    return fields


# Vite 常规配置的简单属性。先保留字符串（包括模板字符串），再滤去注释中的旧配置。
_STRING = r"""`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
_COMMENTS = re.compile(rf"({_STRING})|//[^\n]*|/\*[\s\S]*?\*/")
_BRACES = re.compile(rf"{_STRING}|[{{}}]")
_VITE_KEY = re.compile(
    rf"""(?:^|[{{,])\s*['"]?(host|port|open|https)['"]?\s*:\s*({_STRING}|[^,\n}}]+)""", re.M
)


def _block(source: str, start: int, *, top_level=False) -> str:
    """取一对大括号之间的内容，跳过 URL 模板字符串中的 ${...}。"""
    depth, offset = 0, start
    parts = []
    for token in _BRACES.finditer(source, start):
        if token[0] == "{":
            if top_level and depth == 0:
                parts.append(source[offset : token.start()] + "{}")
            depth += 1
        elif token[0] == "}":
            if not depth:
                return "".join(parts) + source[offset : token.start()]
            depth -= 1
            if top_level and depth == 0:
                offset = token.end()
    raise ValueError("配置中的大括号未配对")


def _vite(source: str) -> dict[str, str]:
    source = _COMMENTS.sub(lambda m: m[1] or "", source)
    server = re.search(r"""\bserver['"]?\s*:\s*\{""", source)
    if not server:
        return {}
    # 不比较 preview 配置及代理 target 等无关项。
    body = _block(source, server.end(), top_level=True)
    fields = {}
    for name, value in _VITE_KEY.findall(body):
        fields[f"server.{name}"] = value.strip().strip("'\"`")
    if re.search(r"\bbasicSsl\s*\(", source):
        fields["basicSsl"] = "启用"
    for name, value in re.findall(r"\bconst\s+(VITE_(?:DEV|BACKEND)_PORT)\s*=\s*([^;\n]+)", source):
        fields[name] = re.sub(r"\s+", "", value)
    if "getLocalIP(" in fields.get("server.open", ""):
        # open 字面量未变，选址函数本身也可能已被替换成固定回环地址。
        helper = re.search(r"\bfunction\s+getLocalIP\s*\(\s*\)\s*\{", source)
        if helper:
            fields["getLocalIP"] = re.sub(r"\s+", "", _block(source, helper.end()))
    return fields


def _ports(source: str) -> dict[str, str]:
    config = yaml.safe_load(source) or {}
    ports = config.get("ports") or {}
    return {f"ports.{k}": str(ports[k]) for k in ("backend", "frontend") if k in ports}


def _dev_flags(source: str) -> dict[str, str]:
    dev = json.loads(source).get("scripts", {}).get("dev", "")
    return dict(re.findall(r"(--(?:host|open|port|https))\b(?:[= ](?!-)(\S+))?", dev))


def network_snapshot(root: Path) -> dict[str, str]:
    fields = {}
    for path, parse in (
        ("backend/main.py", _python),
        ("dev.py", _python),
        ("configs/global_config.yaml", _ports),
        ("frontend/package.json", _dev_flags),
        ("frontend/vite.config.js", _vite),
        ("frontend/vite.config.ts", _vite),
    ):
        try:
            values = parse((root / path).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, SyntaxError, TypeError, AttributeError, yaml.YAMLError):
            values = {"配置": "无法解析"}
        fields.update({f"{path} · {name}": value for name, value in values.items()})
    return fields


def _display(value: str | None) -> str:
    if value is None:
        return "未设置"
    if not value:
        return "启用"
    # 不打印自定义代码、证书路径、带凭证或查询参数的 URL。
    if re.fullmatch(r"[\w.():-]{1,80}|https?://[\w${}.():-]+/?", value):
        return value
    return "自定义配置"


def network_reference(before: dict[str, str]) -> str:
    """只提供启动相关的可展示值，不把完整用户配置写入裁决文件。"""
    return "\n".join(
        f"- `{key}`：`{_display(value)}`"
        for key, value in sorted(before.items())
        if key.endswith((".host", ".port", ".open", "ports.frontend", "ports.backend", "basicSsl"))
    )


def network_warning(before: dict[str, str], root: Path) -> str:
    after = network_snapshot(root)
    changes = []
    for key in sorted(before.keys() | after.keys()):
        if before.get(key) == after.get(key):
            continue
        old, new = _display(before.get(key)), _display(after.get(key))
        changes.append(f"  {key}：{old} → {new}" if old != new else f"  {key}：配置已改变")
    if not changes:
        return ""
    return "\n".join(
        [
            "项目的网络启动配置发生变化，已暂停自动提交：",
            *changes,
            "改动已留在工作区。请用 git diff HEAD 核对上面的文件，确认访问地址和协议后再启动和提交。",
        ]
    )
