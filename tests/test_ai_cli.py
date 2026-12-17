"""AI CLI 探测、模型来源与唤起测试。不会实际发送模型请求。"""

import json
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import Mock, patch

import pytest

import xb.utils.ai_cli as ai_cli
from xb.utils.ai_cli import detect_ai_clis, invoke_ai_cli


def test_detect_none(monkeypatch):
    monkeypatch.setattr(ai_cli.shutil, "which", lambda _cmd: None)
    assert detect_ai_clis() == []


def test_detect_priority_order(monkeypatch):
    # 同时装了多个时按 opencode → claude → codex 优先级排序
    monkeypatch.setattr(
        ai_cli.shutil, "which", lambda cmd: f"/usr/bin/{cmd}" if cmd != "codex" else None
    )
    assert detect_ai_clis() == [("opencode", "opencode"), ("claude", "Claude Code")]


def test_invoke_command_shapes(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, cwd):
        calls.append((cmd, cwd))
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(ai_cli.subprocess, "run", fake_run)

    assert invoke_ai_cli("opencode", "干活", tmp_path) == 0
    assert calls[-1] == (["opencode", "run", "--auto", "干活"], tmp_path)

    invoke_ai_cli("claude", "干活", tmp_path)
    assert calls[-1][0] == ["claude", "-p", "--dangerously-skip-permissions", "干活"]

    invoke_ai_cli("codex", "干活", tmp_path)
    assert calls[-1][0] == [
        "codex",
        "exec",
        "--dangerously-bypass-approvals-and-sandbox",
        "干活",
    ]


@pytest.mark.parametrize('assistant,model', [
    ('opencode', 'provider/namespace/name:latest'), ('claude', 'opus[1m]'), ('codex', 'custom-5.1'),
])
def test_model_reaches_only_the_requested_cli(assistant, model, tmp_path, monkeypatch):
    run = Mock(return_value=CompletedProcess([], 0))
    monkeypatch.setattr(ai_cli.subprocess, 'run', run)
    invoke_ai_cli(assistant, '合并', tmp_path, model=model)
    args = run.call_args.args[0]
    assert args[0] == assistant and args[-3:] == ['--model', model, '合并']
    assert run.call_args.kwargs == {'cwd': tmp_path}


def test_opencode_models_only_accept_ids(tmp_path, monkeypatch):
    output = '启动中...\n\x1b[35mone/chat\x1b[0m\none/chat\ntwo/lab/new:v2\n/tmp/error\nWARN: a/b\n--bad/id'
    run = Mock(return_value=CompletedProcess([], 0, stdout=output))
    monkeypatch.setattr(ai_cli.subprocess, 'run', run)
    assert ai_cli.list_models('opencode', tmp_path) == ['one/chat', 'two/lab/new:v2']
    assert run.call_args.args[0] == ['opencode', 'models']
    assert run.call_args.kwargs['cwd'] == tmp_path
    run.side_effect = TimeoutExpired('opencode models', 10)
    assert ai_cli.list_models('opencode', tmp_path) == []


def test_codex_fallback_for_old_cli_and_hidden_models(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    (tmp_path / 'config.toml').write_text('model = "custom"\n')
    (tmp_path / 'models_cache.json').write_text(json.dumps({'models': [{'slug': 'cached'}]}))
    raw = {'models': [{'slug': 'custom'}, {'slug': 'shown', 'visibility': 'list'},
                      {'slug': 'hidden', 'visibility': 'hide'}]}
    run = Mock(side_effect=[CompletedProcess([], 0, stdout=json.dumps(raw)), CompletedProcess([], 1)])
    monkeypatch.setattr(ai_cli.subprocess, 'run', run)
    assert ai_cli.list_models('codex', tmp_path) == ['custom', 'shown']
    assert ai_cli.list_models('codex', tmp_path) == ['custom', 'cached']


def test_claude_only_lists_model_fields_and_aliases(tmp_path, monkeypatch):
    config = {'env': {'ANTHROPIC_DEFAULT_FOO_MODEL': 'custom:xyz', 'API_TOKEN': 'do-not-print'},
              'model': 'local', 'availableModels': ['foo', 'local']}
    with patch.dict(ai_cli.os.environ, {'CLAUDE_CONFIG_DIR': str(tmp_path)}, clear=True):
        (tmp_path / 'settings.json').write_text(json.dumps(config))
        (tmp_path / '.claude').mkdir()
        (tmp_path / '.claude/settings.local.json').write_text('{malformed')
        help_text = "--model <model>  Model alias (e.g. 'foo' or 'bar')\n  --other  'nope'"
        monkeypatch.setattr(ai_cli, '_query', Mock(return_value=help_text))
        assert ai_cli.list_models('claude', tmp_path) == ['local', 'foo', 'custom:xyz', 'bar']
