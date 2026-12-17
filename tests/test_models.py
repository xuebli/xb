"""模型选择、偏好和裁决入口。所有外部 AI 调用都用模拟对象。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from xb.commands import add, models, sync
from xb.utils.feature_adder import AddResult


@pytest.fixture(autouse=True)
def local_models(tmp_path, monkeypatch):
    monkeypatch.setattr(models, '_preference_file', lambda: tmp_path / 'user/ai-models.json')
    monkeypatch.setattr(models, 'detect_ai_clis', lambda: [('opencode', 'opencode'), ('claude', 'Claude Code')])
    catalog = Mock(return_value=['vendor/chat-mini', 'openai/gpt-5.4', 'openai/gpt-5.4-mini'])
    monkeypatch.setattr(models, 'list_models', catalog)
    return catalog


def test_search_supports_provider_and_compact_name_without_saving():
    result = CliRunner().invoke(models.models, ['--ai', 'opencode', 'MINI gpt54'])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == 'openai/gpt-5.4-mini'
    assert not models._preference_file().exists()


@pytest.mark.parametrize('keys,expected', [
    (['\r'], ''), (['GPT', '54', '\x1b[B', '\r'], 'openai/gpt-5.4-mini'),
    (['mini\x1b[B\x1b[A\r'], 'vendor/chat-mini'), (['GPT54x\x7f\r'], 'openai/gpt-5.4'),
    (['mini\x15\r'], ''), (['test/manual:1\r'], 'test/manual:1'), (['test', '\x1b'], None),
])
def test_keyboard_selection_and_cancel(keys, expected, tmp_path, monkeypatch, local_models):
    monkeypatch.setattr(models.click, 'getchar', Mock(side_effect=keys))
    assert models.pick_model('opencode', tmp_path) == expected
    local_models.assert_called_once_with('opencode', tmp_path)


def test_preselect_and_clear_per_assistant(tmp_path, monkeypatch):
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(models, 'sys', SimpleNamespace(stdin=tty, stdout=tty))
    monkeypatch.setattr(models.click, 'getchar', Mock(side_effect=['\r', '\r', '\x1b[B\r', '\r']))
    result = CliRunner().invoke(models.models, ['--ai', 'opencode', 'gpt54'])
    assert result.exit_code == 0, result.output
    models.remember('claude', 'sonnet')
    assert models.pick_model('opencode', tmp_path) == 'openai/gpt-5.4'
    assert CliRunner().invoke(models.models, ['--ai', 'claude']).exit_code == 0
    assert models.pick_model('claude', tmp_path) == ''
    assert models._preferences() == {'last': 'claude', 'opencode': 'openai/gpt-5.4'}


def test_empty_catalog_allows_manual_id_and_ignores_broken_preferences(tmp_path, monkeypatch, local_models):
    local_models.return_value = []
    path = models._preference_file()
    path.parent.mkdir()
    path.write_text('{')
    monkeypatch.setattr(models.click, 'getchar', Mock(return_value='opus[1m]\r'))
    assert models.pick_model('claude', tmp_path) == 'opus[1m]'


@pytest.fixture(params=['sync', 'add'])
def workflow(request, tmp_path, monkeypatch):
    module = sync if request.param == 'sync' else add
    result = AddResult(feature=request.param, conflicts=['main.py'], brief_path=tmp_path / 'task.md')
    run = Mock(return_value=result)
    invoke = Mock(return_value=0)
    commit = Mock()
    monkeypatch.setattr(module, 'find_project_root', lambda *_: tmp_path)
    monkeypatch.setattr(module, 'load_or_infer', lambda _: ({'features': []}, False))
    monkeypatch.setattr(module, 'run_' + request.param, run)
    monkeypatch.setattr(module, 'auto_commit', commit)
    monkeypatch.setattr(add, 'invoke_ai_cli', invoke)
    monkeypatch.setattr(add.Confirm, 'ask', Mock(return_value=True))
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(add, 'sys', SimpleNamespace(stdin=tty, stdout=tty))

    def command(*args):
        cmd, prefix = (sync.sync, []) if module is sync else (add.add, ['logs'])
        return CliRunner().invoke(cmd, [*prefix, *args])

    return SimpleNamespace(command=command, result=result, run=run, invoke=invoke, commit=commit)


def test_explicit_model_skips_listing_but_still_confirms(workflow, local_models):
    result = workflow.command('--ai', 'claude', '-m', 'opus[1m]')
    assert result.exit_code == 0, result.output
    local_models.assert_not_called()
    add.Confirm.ask.assert_called_once()
    assert workflow.invoke.call_args.args[0] == 'claude'
    assert workflow.invoke.call_args.kwargs['model'] == 'opus[1m]'
    assert models._preferences()['claude'] == 'opus[1m]'


def test_pick_model_for_merge(workflow, monkeypatch):
    monkeypatch.setattr(models.click, 'getchar', Mock(return_value='GPT54\r'))
    result = workflow.command('--ai', 'opencode')
    assert result.exit_code == 0, result.output
    assert workflow.invoke.call_args.kwargs['model'] == 'openai/gpt-5.4'
    assert 'task.md' in workflow.invoke.call_args.args[1]


@pytest.mark.parametrize('case', ['cancel', 'decline', 'noninteractive', 'no-ai', 'failed'])
def test_unresolved_keeps_task_and_never_saves_or_commits(workflow, monkeypatch, case):
    monkeypatch.setattr(add, 'pick_model', Mock(return_value=None if case == 'cancel' else 'demo/id'))
    if case == 'noninteractive':
        monkeypatch.setattr(add.sys.stdin, 'isatty', lambda: False)
    add.Confirm.ask.return_value = case != 'decline'
    workflow.invoke.return_value = 1
    result = workflow.command('--no-ai') if case == 'no-ai' else workflow.command('--ai', 'opencode')
    assert result.exit_code == int(case == 'failed'), result.output
    assert workflow.invoke.called is (case == 'failed')
    workflow.commit.assert_not_called()
    assert not models._preference_file().exists()


def test_clean_or_preview_skips_model_selection(workflow, local_models):
    workflow.result.dry_run = True
    assert workflow.command('--dry-run').exit_code == 0
    workflow.result.dry_run = False
    workflow.result.brief_path = None
    workflow.result.conflicts.clear()
    assert workflow.command().exit_code == 0
    local_models.assert_not_called()
    workflow.invoke.assert_not_called()
    workflow.commit.assert_called_once()


def test_invalid_options_fail_before_modifying_project(workflow):
    for args in [('--no-ai', '--model', 'abc'), ('--no-ai', '--ai', 'claude'),
                 ('--ai', 'codex'), ('--model', '--help'), ('--model', 'a b')]:
        result = workflow.command(*args)
        assert result.exit_code != 0, args
    workflow.run.assert_not_called()
