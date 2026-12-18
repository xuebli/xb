"""在生成的独立项目里验证问答范围、只读调用与免费安装，不需要 AI 账号。"""

import asyncio
import base64
import hashlib
import importlib
import io
import json
import sys
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from xb.utils.template_engine import TemplateEngine


@pytest.fixture()
def project(tmp_path):
    app = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=app, package_name='demo', display_name='设备 "A"')
    with patch.dict(sys.modules), patch.object(sys, 'path', [str(app / 'backend'), *sys.path]):
        for key in list(sys.modules):
            if key == 'services' or key.startswith('services.'):
                del sys.modules[key]
        runtime = importlib.import_module('services.assistant.runtime')
        yield app, runtime


def test_development_sources_and_frozen_guide_are_distinct(project, tmp_path, monkeypatch):
    app, runtime = project
    knowledge = runtime.knowledge
    (app / 'docs/电机说明.md').write_text('校准电机前先断电。\napi_key="hide-example"', encoding='utf-8')
    (app / 'backend/api/calibration.py').write_text('''
@router.post('/calibrate')
def calibrate_motor():
    """执行电机校准。"""
    password = 'hidden-password'
    unique_implementation = read_sensor('source-only-marker')
    return update_offset(unique_implementation)
''', encoding='utf-8')
    for case in ('configs/token.txt', 'datas/logs/log.md', '.git/local.md', 'backend/secret.py'):
        path = app / case
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text('private-marker')
    if sys.platform != 'win32':
        (app / 'docs/link.md').symlink_to(app / 'configs/token.txt')
        (app / 'docs/alias').symlink_to(app / 'configs', target_is_directory=True)

    dev = knowledge.project_files()
    text = json.dumps(dev, ensure_ascii=False)
    assert 'source-only-marker' in text
    for value in ('private-marker', 'hidden-password', 'hide-example'):
        assert value not in text
    hits = knowledge.search(dev, 'calibrate_motor 如何校准电机？')
    assert any(row['kind'] == '后端源码' and row['path'].endswith('calibration.py') for row in hits)
    assert any(row['path'] == 'docs/电机说明.md' for row in hits)
    path = tmp_path / 'bundled' / knowledge.SNAPSHOT
    knowledge.build_snapshot(app, path)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, '_MEIPASS', str(path.parent), raising=False)
    with patch.object(knowledge, 'collect', side_effect=AssertionError('安装版不能回读工作区')):
        docs = knowledge.project_files()
        assert not any(row['kind'] == '后端源码' for row in docs)
        summary = next(row['text'] for row in docs if row['path'].endswith('calibration.py'))
        assert 'POST /calibrate' in summary and '执行电机校准' in summary
        assert 'read_sensor' in summary and 'update_offset' in summary
        assert 'unique_implementation' not in summary and 'source-only-marker' not in path.read_text(encoding='utf-8')
        path.unlink()
        with pytest.raises(FileNotFoundError):
            knowledge.project_files()


def test_offline_search_and_grounded_question(project, monkeypatch):
    app, runtime = project
    (app / 'docs/custom.md').write_text('特定设备的月光灯在电池充满后亮起。', encoding='utf-8')
    inventory = Mock(return_value=('/bin/assistant', 1, ('example/chat',)))
    execute = AsyncMock(return_value=(b'{"type":"text","part":{"id":"a","text":"ok [1]"}}', 0))
    monkeypatch.setattr(runtime, 'inventory', inventory)
    monkeypatch.setattr(runtime, '_execute', execute)
    params = ('月光灯什么时候亮？', [], '工作台', AsyncMock(return_value=False))
    local = asyncio.run(runtime.ask('search', '', *params))
    inventory.assert_not_called()
    execute.assert_not_called()
    assert local['sources'][0]['path'] == 'docs/custom.md'
    result = asyncio.run(runtime.ask('opencode', 'example/chat', *params))
    assert result['answer'] == 'ok [1]'
    args, cwd, env, prompt, _ = execute.call_args.args
    assert not cwd.is_relative_to(app) and not cwd.exists()
    assert '电池充满' in prompt and '月光灯' not in str(args)
    assert 'example/chat' in args and '--auto' not in args
    assert json.loads(env['OPENCODE_PERMISSION']) == {'*': 'deny'}
    execute.return_value = (b'{"type":"error","error":{"status":429}}', 1)
    failure = asyncio.run(runtime.ask('opencode', 'example/chat', *params))
    assert '上限' in failure['error'] and failure['sources'] and not failure['answer']


@pytest.mark.parametrize('packaged', [False, True])
def test_definition_wins_over_example_in_manual(project, packaged):
    app, runtime = project
    files = list(runtime.knowledge.collect(app, packaged=packaged))
    best = runtime.knowledge.search(files, 'parse_ports 如何检查端口冲突？')[0]
    assert best['path'] == 'backend/port_config.py'
    if packaged:
        assert 'backend 等于 frontend时报告错误' in best['text']
        assert 'def parse_ports(' not in best['text']
    else:
        assert 'def parse_ports(' in best['text']


def test_assistant_flags_and_free_identity(project, tmp_path, monkeypatch):
    _, runtime = project
    monkeypatch.setenv('OPENAI_API_KEY', 'local-only')
    monkeypatch.setenv('OPENCODE_API_KEY', 'local-only')
    monkeypatch.setenv('FEISHU_APP_SECRET', 'not-for-child')
    for tool in ('opencode', 'codex', 'claude', 'free'):
        name = 'opencode/example-free' if tool == 'free' else 'example/chat'
        entry = ('/fake/cli', 2, (name, 'paid/chat'))
        args, env = runtime.command(tool, name, entry, tmp_path)
        assert name in args and '--auto' not in args and 'dangerously' not in str(args)
        assert 'FEISHU_APP_SECRET' not in env
        if tool == 'codex':
            assert 'read-only' in args and 'features.shell_tool=false' in args
        if tool == 'claude':
            assert args[args.index('--tools') + 1] == ''
        if tool == 'free':
            assert 'local-only' not in env.values()
            assert env['HOME'] == str(tmp_path)
            for bad in ('', 'paid/chat', '--auto', 'opencode/other-free'):
                with pytest.raises(runtime.AssistantError):
                    runtime.command(tool, bad, entry, tmp_path)


def test_free_catalog_excludes_missing_paid_disabled_and_non_chat(project, monkeypatch):
    _, runtime = project
    def model(name, price=0):
        return {'id': name, 'type': 'chat', 'cost': {'text': {'input': {'price': 0}, 'output': {'price': price}}}}
    rows = [model('yes-free'), model('paid-free', 1), model('other'), model('unknown-free'),
            dict(model('off-free'), disabled=True), dict(model('classifier-free'), type='decision')]
    response = io.BytesIO(json.dumps({'data': rows}).encode())
    response.geturl = lambda: 'https://opencode.ai/inference/v1/models'
    monkeypatch.setattr(runtime.urllib.request, 'urlopen', Mock(return_value=response))
    names = ['opencode/' + row['id'] for row in rows if row['id'] != 'unknown-free']
    assert runtime._free_models(names) == ['opencode/yes-free']


def test_verified_installer_and_partial_download_cleanup(project, monkeypatch, tmp_path):
    _, runtime = project
    install = runtime.installer
    binary = tmp_path / 'bin/opencode'
    monkeypatch.setattr(install, 'executable', lambda: binary)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode='w:gz') as tar:
        for name in ('package/bin/opencode', '../../outside'):
            file = tarfile.TarInfo(name)
            file.size = 4
            tar.addfile(file, io.BytesIO(b'demo'))
    raw = archive.getvalue()
    digest = base64.b64encode(hashlib.sha512(raw).digest()).decode()
    monkeypatch.setattr(install, 'package', lambda: ('cli-example', digest))
    def response(body):
        out = io.BytesIO(body)
        out.headers = {'Content-Length': str(len(body))}
        out.geturl = lambda: 'https://example.org'
        return out
    get = Mock(side_effect=[response(b'broken'), response(b'broken'), response(raw)])
    check = Mock(return_value=SimpleNamespace(stdout=b'opencode v2.3.0'))
    monkeypatch.setattr(install.urllib.request, 'urlopen', get)
    monkeypatch.setattr(install.subprocess, 'run', check)
    with pytest.raises(RuntimeError, match='校验'):
        install.install()
    assert not binary.exists() and not list(binary.parent.iterdir())
    check.assert_not_called()
    install.install()
    install.install()
    assert get.call_count == 3 and binary.read_bytes() == b'demo'
    assert not (tmp_path / 'outside').exists()
    check.assert_called_once()


def test_question_command_cancellation(project, tmp_path):
    _, runtime = project
    with pytest.raises(runtime.AssistantError, match='已停止'):
        asyncio.run(runtime._execute([sys.executable, '-c', 'import time; time.sleep(15)'], tmp_path,
                                    None, 'hello', AsyncMock(return_value=True)))
