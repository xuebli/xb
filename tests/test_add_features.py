"""xb add 扩展能力测试：YAML 顶层键追加、工作台合并、全特性矩阵、verify 探测。"""

import http.server
import io
import json
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.test_add import _add, _git, _make_project
from xb.utils.feature_adder import (
    FEATURE_REGISTRY,
    AddError,
    _poll_status,
    run_add,
    verify_startup,
    yaml_merge_missing_keys,
)
from xb.utils.manifest import load_or_infer


@pytest.fixture(autouse=True)
def _fake_ai_cli(monkeypatch):
    """默认本机有 AI CLI（无 AI 拒绝执行的场景自行覆盖）。"""
    monkeypatch.setattr("xb.utils.feature_adder.detect_ai_clis", lambda: [("opencode", "opencode")])


# ---------------------------------------------------------------- YAML 顶层键追加

OURS_YAML = """\
ports:
  backend: 8866  # 后端端口
  frontend: 8867  # 前端端口
"""

THEIRS_YAML = """\
ports:
  backend: 8866  # 后端端口
  frontend: 8867  # 前端端口

auth:
  required: true  # 全员强制登录（false = 不拦截接口）
  feishu_base_url: https://open.feishu.cn  # 飞书开放平台域名
"""


def test_yaml_append_adds_missing_top_key():
    merged, keys = yaml_merge_missing_keys(OURS_YAML, THEIRS_YAML)
    assert keys == ["auth"]
    assert "auth:" in merged
    assert "required: true" in merged and "全员强制登录" in merged  # 行尾注释保留
    # 用户既有内容原样
    assert merged.startswith(OURS_YAML.rstrip())
    import yaml

    data = yaml.safe_load(merged)
    assert data["ports"]["backend"] == 8866
    assert data["auth"]["required"] is True


def test_yaml_append_idempotent_when_key_exists():
    merged, keys = yaml_merge_missing_keys(THEIRS_YAML, THEIRS_YAML)
    assert keys == [] and merged == THEIRS_YAML


def test_yaml_append_nested_keys_user_values_preserved():
    """feishu 段已存在（如先加了 feishu-auth）→ 只补缺失子键，用户已填的值不动。"""
    ours = 'feishu:\n  app_id: "cli_real_id"  # 应用 ID\n  app_secret: "real_secret"\n'
    theirs = (
        'feishu:\n  app_id: ""  # 应用 ID\n  app_secret: ""  # 应用密钥\n'
        '  receive_id: ""  # 群聊 chat_id\n  notify_webhook: ""  # 群机器人 webhook\n'
    )
    merged, keys = yaml_merge_missing_keys(ours, theirs)
    assert keys == ["feishu.receive_id", "feishu.notify_webhook"]
    assert "cli_real_id" in merged and "real_secret" in merged  # 用户值零改动
    assert 'receive_id: ""' in merged and "群机器人 webhook" in merged
    import yaml

    data = yaml.safe_load(merged)
    assert data["feishu"]["app_id"] == "cli_real_id"
    assert "receive_id" in data["feishu"]


# ---------------------------------------------------------------- 工作台合并


@pytest.mark.parametrize('terminal', [False, True])
def test_csv_test_keeps_workspace_and_adds_shortcuts(tmp_path, terminal):
    project = _make_project(tmp_path, enable_terminal=terminal)
    result = _add(project, 'csv-test')
    assert not result.conflicts
    home = (project / 'frontend/src/components/DashboardHome.vue').read_text(encoding='utf-8')
    assert '进入产测' in home and '查看看板' in home
    routes = (project / 'frontend/src/router/index.js').read_text(encoding='utf-8')
    assert routes.count('DashboardHome.vue') == 1
    assert ("path: '/terminal'" in routes) == terminal
    assert (project / 'backend/services/factory_test/runner.py').exists()


def test_adding_a_page_on_old_template_points_to_sync_before_writing(tmp_path):
    project = _make_project(tmp_path)
    (project / 'frontend/src/router/index.js').unlink()
    _git(project, 'add', '.')
    _git(project, 'commit', '-q', '-m', 'old app shell')
    with pytest.raises(AddError, match='xb sync'):
        _add(project, 'logs')
    assert not (project / 'backend/api/logs.py').exists()


def test_csv_test_preserves_custom_workspace(tmp_path):
    """合并产测入口时保留用户对首页的独立修改。"""
    project = _make_project(tmp_path)
    home = project / "frontend/src/components/DashboardHome.vue"
    home.write_text(home.read_text(encoding="utf-8") + "\n<!-- 我的改动 -->\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "用户改了首页")

    result = _add(project, "csv-test")

    assert not result.conflicts
    merged = home.read_text(encoding='utf-8')
    assert '我的改动' in merged and '进入产测' in merged and '查看看板' in merged


# ---------------------------------------------------------------- 全特性纯净项目矩阵


@pytest.mark.parametrize("feature", list(FEATURE_REGISTRY))
def test_every_feature_adds_clean_on_pristine_project(tmp_path, feature):
    """纯净项目（用户零改动）上加任何特性都不应产生冲突。"""
    project = _make_project(tmp_path)
    result = _add(project, feature)
    assert not result.conflicts, f"{feature} 冲突: {result.conflicts}"
    assert not result.missing_infra, f"{feature} 基建缺失: {result.missing_infra}"
    manifest, _ = load_or_infer(project)
    assert feature in manifest["features"]


def test_feishu_auth_appends_global_config(tmp_path):
    """feishu-auth 给 global_config.yaml 追加 auth: 段，用户端口不动。"""
    project = _make_project(tmp_path)
    config = project / "configs/global_config.yaml"
    before = config.read_text(encoding="utf-8")

    result = _add(project, "feishu-auth")

    assert "configs/global_config.yaml" in result.yaml_appended
    text = config.read_text(encoding="utf-8")
    assert "auth:" in text and "feishu_base_url" in text
    assert "backend: 8000" in text  # 用户值保留
    assert text.startswith(before.rstrip())
    # secrets.yaml 与 example 都补了 feishu 密钥声明
    assert "configs/secrets.yaml" in result.yaml_appended
    assert "app_id" in (project / "configs/secrets.yaml").read_text(encoding="utf-8")


def test_all_features_stack_without_conflict(tmp_path):
    """7 个特性全部叠加到同一项目，全程无冲突（模拟老项目逐步补齐）。"""
    project = _make_project(tmp_path)
    for feature in FEATURE_REGISTRY:
        result = _add(project, feature)
        assert not result.conflicts, f"{feature} 冲突: {result.conflicts}"
        _git(project, "add", ".")
        _git(project, "commit", "-q", "-m", f"add {feature}")
    main_py = (project / "backend/main.py").read_text(encoding="utf-8")
    compile(main_py, "main.py", "exec")
    for needle in ("logs_router", "terminal_router", "update_router", "auth_router"):
        assert needle in main_py


# ---------------------------------------------------------------- verify 探测


@pytest.mark.parametrize('health,feature,ok', [(500, 200, False), (200, 500, False), (200, 404, False),
                                            (200, 200, True), (401, 401, True)])
def test_verify_detects_server_errors(tmp_path, monkeypatch, health, feature, ok):
    process = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr('xb.utils.feature_adder.subprocess.run', process)
    _mock_schema(monkeypatch, {"/api/factory-test/plan": {"get": {}}})
    monkeypatch.setattr('xb.utils.feature_adder._poll_status', Mock(side_effect=[health, feature]))
    passed, _ = verify_startup(tmp_path, '/api/factory-test/plan', Mock())
    assert passed is ok
    assert process.call_args.args[0][-1] == 'stop'


def _mock_schema(monkeypatch, routes):
    paths = {"/api/health": {"get": {}}, **routes}
    response = io.BytesIO(json.dumps({"paths": paths}).encode())
    monkeypatch.setattr("xb.utils.feature_adder.urllib.request.urlopen", Mock(return_value=response))


@pytest.mark.parametrize("status", [200, 401])
def test_verify_rejects_missing_feature_despite_fallback(tmp_path, monkeypatch, status):
    _mock_schema(monkeypatch, {"/{full_path}": {"get": {}}})
    monkeypatch.setattr("xb.utils.feature_adder.subprocess.run", Mock(return_value=Mock(returncode=0)))
    monkeypatch.setattr("xb.utils.feature_adder._poll_status", Mock(return_value=status))
    passed, note = verify_startup(tmp_path, "/api/factory-test/plan", Mock())
    assert not passed and "/api/factory-test/plan" in note


def test_notify_verification_does_not_send_anything(tmp_path, monkeypatch):
    _mock_schema(monkeypatch, {"/api/notify/test": {"post": {}}})
    monkeypatch.setattr("xb.utils.feature_adder.subprocess.run", Mock(return_value=Mock(returncode=0)))
    poll = Mock(return_value=200)
    monkeypatch.setattr("xb.utils.feature_adder._poll_status", poll)
    assert verify_startup(tmp_path, "/api/notify/test", Mock())[0]
    poll.assert_called_once_with("http://127.0.0.1:8000/api/health", timeout_s=60)


def test_verify_partial_start_only_cleans_its_own_pid_files(tmp_path, monkeypatch):
    ordinary = tmp_path / 'datas/pids/backend.pid'
    ordinary.parent.mkdir(parents=True)
    ordinary.write_text('existing')

    def launch(command, *, env, **kwargs):
        pid = Path(env['XB_VERIFY_PID_DIR']) / 'backend.pid'
        if command[-1] == 'start':
            pid.write_text('new')
            return Mock(returncode=1, stderr='前端依赖缺失', stdout='')
        assert pid.read_text() == 'new'
        pid.unlink()
        return Mock(returncode=0)

    run = Mock(side_effect=launch)
    monkeypatch.setattr('xb.utils.feature_adder.subprocess.run', run)
    passed, note = verify_startup(tmp_path, None, Mock())
    assert not passed and '前端依赖缺失' in note
    assert run.call_count == 2 and ordinary.read_text() == 'existing'


def test_poll_status_live_and_404():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/ok":
                self.send_response(200)
            else:
                self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        assert _poll_status(f"http://127.0.0.1:{port}/ok", timeout_s=3) == 200
        assert _poll_status(f"http://127.0.0.1:{port}/nope", timeout_s=3) == 404
        assert _poll_status("http://127.0.0.1:1/dead", timeout_s=2) is None
    finally:
        server.shutdown()


def test_verify_skipped_when_conflicts(tmp_path):
    """有冲突时 --verify 不执行（带标记的代码起不来）。"""
    project = _make_project(tmp_path)
    readme = project / "README.md"
    readme.write_text("# 完全重写\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "重写 README")
    manifest, _ = load_or_infer(project)
    result = run_add(project, "logs", manifest, install=False, verify=True)
    assert result.verified is None
