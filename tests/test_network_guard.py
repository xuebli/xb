"""防止升级或裁决把原来使用的局域网 HTTPS 入口改回回环地址，反向亦然。"""

from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from xb.commands import add, sync
from xb.utils.feature_adder import AddResult, _apply_actions, _write_merge_brief, auto_commit
from xb.utils.network_guard import network_snapshot, network_warning


@pytest.fixture()
def project(tmp_path):
    for directory in ("backend", "frontend", "configs"):
        (tmp_path / directory).mkdir()
    (tmp_path / "backend/main.py").write_text(
        'uvicorn.run(app, host="0.0.0.0", port=int(backend_port))\n'
    )
    (tmp_path / "frontend/vite.config.js").write_text("""
function getLocalIP() {
  return networkInterfaces().en0[0].address
}
export default defineConfig({
  plugins: [vue(), basicSsl()],
  server: {
    headers: {'Cross-Origin-Opener-Policy': 'same-origin'},
    host: '0.0.0.0', port: VITE_DEV_PORT,
    open: `https://${getLocalIP()}:${VITE_DEV_PORT}`,
    proxy: { '/api': { target: `http://127.0.0.1:${VITE_BACKEND_PORT}` } },
  },
})
""")
    (tmp_path / "frontend/package.json").write_text('{"scripts":{"dev":"vite"}}')
    (tmp_path / "dev.py").write_text('env = {"VITE_DEV_PORT": str(frontend_port)}\n')
    (tmp_path / "configs/global_config.yaml").write_text(
        "ports:\n  backend: 8866\n  frontend: 8867\n"
    )
    return tmp_path


def replace(path: Path, old, new):
    content = path.read_text(encoding="utf-8")
    assert old in content
    path.write_text(content.replace(old, new), encoding="utf-8")


@pytest.mark.parametrize(
    ("path", "old", "new", "label"),
    [
        ("backend/main.py", "0.0.0.0", "127.0.0.1", "uvicorn.run.host"),
        ("frontend/vite.config.js", "0.0.0.0", "127.0.0.1", "server.host"),
        ("frontend/vite.config.js", "https://", "http://", "server.open"),
        (
            "frontend/vite.config.js",
            "networkInterfaces().en0[0].address",
            '"127.0.0.1"',
            "getLocalIP",
        ),
        ("frontend/vite.config.js", ", basicSsl()", "", "basicSsl"),
        ("frontend/package.json", "vite", "vite --host localhost", "--host"),
        ("dev.py", "str(frontend_port)", '"5173"', "VITE_DEV_PORT"),
        ("configs/global_config.yaml", "8867", "5173", "ports.frontend"),
    ],
)
def test_network_changes_are_specific_and_bidirectional(project, path, old, new, label):
    original = network_snapshot(project)
    contents = (project / path).read_bytes()
    replace(project / path, old, new)
    warning = network_warning(original, project)
    assert label in warning and path in warning
    updated = network_snapshot(project)
    (project / path).write_bytes(contents)
    assert label in network_warning(updated, project)


def test_ordinary_route_merges_and_proxy_do_not_trigger(project):
    before = network_snapshot(project)
    replace(
        project / "backend/main.py", "uvicorn.run(", "app.include_router(router)\nuvicorn.run(\n  "
    )
    vite = project / "frontend/vite.config.js"
    replace(vite, "host: '0.0.0.0'", '// host: "localhost"\n    host: "0.0.0.0"')
    replace(vite, "127.0.0.1", "localhost")
    replace(vite, "target:", 'host: "other-proxy", target:')
    replace(project / "dev.py", "env =", "frontend_port = backend_port = None\nenv =")
    replace(project / "configs/global_config.yaml", "ports:", "auth: {required: true}\nports:")
    assert not network_warning(before, project)


@pytest.mark.parametrize("module", [sync, add])
@pytest.mark.parametrize("commit", [True, False])
def test_ai_rewrite_stops_before_verify_or_commit(project, monkeypatch, module, commit):
    """模拟 AI 为解决其他文件的冲突，顺带重写了未冲突的网络配置。"""
    result = AddResult(feature="sync", conflicts=["README.md"])
    _apply_actions(project, [], project, result)
    result.brief_path = _write_merge_brief(
        project, result, slug="sync", title="xb sync", description="sync"
    )
    brief = result.brief_path.read_text(encoding="utf-8")
    assert "HTTP/HTTPS" in brief and "监听地址" in brief and "浏览器" in brief
    assert "https://${getLocalIP()}:${VITE_DEV_PORT}" in brief and "0.0.0.0" in brief

    def resolve(root, result, *_):
        replace(root / "frontend/vite.config.js", "${getLocalIP()}", "127.0.0.1")
        replace(root / "backend/main.py", "0.0.0.0", "127.0.0.1")
        return True

    verify = Mock()
    submit = Mock()
    monkeypatch.setattr(module, "find_project_root", lambda *_: project)
    monkeypatch.setattr(module, "load_or_infer", lambda _: ({"features": []}, False))
    monkeypatch.setattr(
        module, "run_sync" if module is sync else "run_add", Mock(return_value=result)
    )
    monkeypatch.setattr(module, "auto_commit", submit)
    monkeypatch.setattr(add, "verify_startup", verify)
    monkeypatch.setattr(add, "_maybe_invoke_ai", resolve)
    cmd, args = (sync.sync, []) if module is sync else (add.add, ["logs"])
    reply = CliRunner().invoke(cmd, [*args, "--verify", "--commit" if commit else "--no-commit"])
    assert reply.exit_code == 1, reply.output
    assert "0.0.0.0 → 127.0.0.1" in reply.output and "server.open" in reply.output
    assert "暂停自动提交" in reply.output
    verify.assert_not_called()
    submit.assert_not_called()


def test_commit_guard_uses_original_workspace_not_template(project, monkeypatch):
    replace(project / "backend/main.py", "0.0.0.0", "127.0.0.1")
    result = AddResult(feature="sync")
    _apply_actions(project, [], project, result)
    replace(project / "backend/main.py", "127.0.0.1", "0.0.0.0")
    run = Mock()
    monkeypatch.setattr("xb.utils.feature_adder.subprocess.run", run)
    assert not auto_commit(project, result, "should not commit", console=None)
    run.assert_not_called()
