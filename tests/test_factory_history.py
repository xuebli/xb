"""验证生成项目在真实归档目录上的统计、导出与增量读取。"""
import asyncio
import csv
import importlib
import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from xb.utils.template_engine import TemplateEngine


@pytest.fixture()
def history(tmp_path):
    root = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=root, package_name='demo', enable_csv_test=True)
    reports = root / 'datas/reports'
    services = root / 'backend/services'
    pkg = ModuleType('services')
    pkg.__path__ = [str(services)]
    factory = ModuleType('services.factory_test')
    factory.__path__ = [str(services / 'factory_test')]
    class Model(SimpleNamespace):
        def model_dump(self):
            return vars(self).copy()

    schema = SimpleNamespace(**dict.fromkeys(('TestItem', 'TestDataDetail', 'TestDataFile', 'TestDataSession', 'TestPlan', 'TestGroup', 'TestCsvData',
                                              'TestSummary', 'TestSession'), Model))
    manager = SimpleNamespace(get_report_path=lambda s: reports / s,
                              get_config_path=lambda s: root / 'configs' / s,
                              get_result_view_asset=lambda s: root / 'frontend/src/components/factory_test' / s)
    plan = SimpleNamespace(items=[SimpleNamespace(category='测量', name='电压', command_key='read', hidden=False)])
    with patch.dict(sys.modules, {
        'services': pkg, 'services.factory_test': factory, 'schemas.factory_test': schema,
        'managers': SimpleNamespace(get_logger=lambda _: Mock(), path_manager=manager),
        'fastapi': SimpleNamespace(HTTPException=RuntimeError),
        'services.factory_test.definition': SimpleNamespace(TestDefinition=lambda: SimpleNamespace(get_plan=lambda: plan)),
    }):
        dashboard = importlib.import_module('services.factory_test.dashboard').dashboard_service
        data = importlib.import_module('services.factory_test.test_data').test_data_service
        ids = importlib.import_module('services.session_id')
        yield reports, dashboard, data, ids


def test_full_history_and_incremental_reads(history, monkeypatch):
    reports, dashboard, data, ids = history
    reports.rmdir()  # 没有归档目录时也返回完整的分页结构，CSV 只有表头
    assert data.list_records() == {'records': [], 'total': 0, 'page': 1, 'pages': 1}
    assert len(data.export_records_csv().splitlines()) == 1
    reports.mkdir()
    origin = datetime(2026, 1, 2)
    passed = {'sn': '工位,S1', 'status': 'passed', 'total_duration': 2,
              'summary': {'passed': 1, 'total': 1},
              'items': [{'category': '测量', 'name': '电压', 'status': 'passed'}]}
    payload = json.dumps(passed, ensure_ascii=False)
    for i in range(10_001):
        folder = reports / f'S1_{origin + timedelta(seconds=i):%Y%m%d_%H%M%S}'
        folder.mkdir()
        (folder / 'result.json').write_text(payload, encoding='utf-8')
    read = Path.read_text
    reads = 0

    def counted(self, *args, **kwargs):
        nonlocal reads
        if self.name == 'result.json':
            reads += 1
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', counted)
    view = dashboard.get_dashboard()
    assert len(view['trend']) == 30 and view['summary']['total_runs'] == 10_001
    assert view['item_stats'][0]['passed'] == 10_001  # 旧报告无指令键仍能匹配
    assert reads == 10_001
    listing = data.list_records(page_size=20, page=1000)
    assert listing['total'] == 10_001 and len(listing['records']) == 1 and listing['page'] == 501
    chunks = list(data.iter_records_csv(sn='s1', status='passed', start='2026-01-02', order='asc'))
    assert len(chunks) > 1 and max(map(len, chunks)) < 66000
    csv_text = ''.join(chunks)
    assert csv_text.startswith('\ufeff')
    rows = list(csv.reader(io.StringIO(csv_text.lstrip('\ufeff'))))
    assert len(rows) == 10_002 and rows[1][0] == '工位,S1' and rows[1][-1] == 'S1_20260102_000000'
    assert reads == 10_001  # 列表和导出没有再打开历史 JSON
    folder = reports / ids.new_session_id('S_2')
    folder.mkdir()
    (folder / 'result.json').write_text(json.dumps({**passed, 'status': 'stopped'}))
    assert data.list_records(status='stopped')['total'] == 1 and reads == 10_002
    idx = importlib.import_module('services.factory_test.history_index').history_index
    with patch('os.scandir', side_effect=AssertionError('不应重扫目录')):
        extra = reports / ids.new_session_id('S_3')
        extra.mkdir()
        (extra / 'result.json').write_text(payload, encoding='utf-8')
        idx.changed(extra.name)
        assert data.list_records()['total'] == 10003 and reads == 10003
    assert data.delete_sessions([folder.name, extra.name]) == 2
    with patch('os.scandir', side_effect=AssertionError('不应重扫目录')):
        assert dashboard.get_dashboard()['summary']['total_runs'] == 10_001
    assert reads == 10_003


def test_invalid_summary_and_transient_io(history):
    reports, dashboard, data, ids = history
    for record in ({}, {'status': 'running'}, {'status': 'passed', 'summary': {}},
                   {'status': 'failed', 'summary': {'passed': 2, 'total': 1}}, {'status': 'passed'}):
        folder = reports / ids.new_session_id('IO')
        folder.mkdir()
        (folder / 'result.json').write_text(json.dumps(record))
    read = Path.read_text

    def locked(path, *args, **kwargs):
        if path.parent == folder:
            raise PermissionError('临时读不到')
        return read(path, *args, **kwargs)

    with patch.object(Path, 'read_text', locked):
        assert dashboard.get_dashboard()['summary']['total_runs'] == 0
    view = dashboard.get_dashboard(refresh=True)
    assert view['summary']['total_runs'] == 1 and view['summary']['pass_rate'] == 100
    assert len(view['trend']) == 1 and data.list_records()['total'] == 5


def test_refresh_changed_legacy_and_unreadable_records(history):
    reports, dashboard, data, ids = history
    legacy = reports / 'board_A_20260102_123456'
    legacy.mkdir()
    (legacy / f'{legacy.name}.log').touch()
    broken = reports / ids.new_session_id('board_A')
    broken.mkdir()
    result = broken / 'result.json'
    result.write_bytes(b'\xff')
    assert data.list_records()['total'] == 2
    assert dashboard.get_dashboard()['summary']['total_runs'] == 0
    result.write_text('{"status":"passed"}')
    view = dashboard.get_dashboard(refresh=True)
    assert view['summary']['passed_runs'] == 1 and view['trend'][0]['time']
    assert data.list_records(sn='board_A', status='passed')['records'][0]['session_id'] == broken.name
    assert ids.session_datetime(legacy.name) == datetime(2026, 1, 2, 12, 34, 56)


def test_manual_repeat_and_stopped_report_keep_separate_archives(history, monkeypatch):
    reports, _, _, ids = history

    class Frozen(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 1, 2, 3, 4, 5)

    monkeypatch.setattr(ids, 'datetime', Frozen)
    registry = importlib.import_module('services.factory_test.command_executor').CommandRegistry()
    runner_cls = importlib.import_module('services.factory_test.runner').TestRunner
    control_cls = importlib.import_module('services.factory_test.test_control').TestControlService
    item = sys.modules['schemas.factory_test'].TestItem(id='1', name='电压', category='测量', method='',
        command_key='manual_confirm:read', status='pending', manual_stage='', standalone=False,
        actual_value='', result_message='', duration=0, pass_standard='')
    runner = runner_cls(SimpleNamespace(get_plan=lambda: SimpleNamespace(items=[item], source='test.csv')), registry)
    ready, busy, release, again = (Event() for _ in range(4))
    calls = []

    def read(**_):
        calls.append(1)
        if len(calls) == 2:
            busy.set()
            assert release.wait(5)
        return f'{len(calls)} V'

    def observe(session):
        if session.items[0].manual_stage == 'await_confirm':
            (again if session.items[0].actual_value == '2 V' else ready).set()

    registry.register('read', read)
    runner.on_progress = observe
    with ThreadPoolExecutor(max_workers=1) as worker:
        work = worker.submit(runner.run_once, 'SAME')
        try:
            assert ready.wait(5)
            runner.start_manual_current()
            assert busy.wait(5)
            with pytest.raises(RuntimeError):
                runner.start_manual_current()
            release.set()
            assert again.wait(5)
        finally:
            release.set()
            runner.stop_current()
        stopped = work.result(5)
    sid = stopped.session_id
    assert stopped.status == 'stopped' and stopped.items[0].actual_value == '2 V'
    assert '未测完 已停止' in (reports / sid / f'{sid}.html').read_text(encoding='utf-8')
    with pytest.raises(FileExistsError):
        runner.report_service.generate(stopped)
    item.command_key = 'read'
    control = control_cls(runner)
    try:
        preview = control.start('SAME')
        finished = control._future.result(5)
    finally:
        control._executor.shutdown(wait=True)
    assert finished.status == 'passed' and sid != preview.session_id == finished.session_id
    assert ids.session_datetime(sid) == ids.session_datetime(finished.session_id)
    assert len(list(reports.glob('*/result.json'))) == 2


@pytest.mark.parametrize('flag', ['是否测试', '是否隐藏', '是否单独测试'])
def test_invalid_switch_rejects_save_and_prevents_partial_run(history, flag):
    del sys.modules['services.factory_test.definition']
    definition = importlib.import_module('services.factory_test.definition').TestDefinition()
    rows = [{'测试功能': name, '指令键': 'delay:0'} for name in ('红灯', '绿灯')]
    original = definition.save_csv_rows(rows)
    rows[1][flag] = 'Y'
    with pytest.raises(ValueError, match=f'第 2 行.*{flag}.*Y'):
        definition.save_csv_rows(rows)
    assert definition.get_csv_data().revision == original.revision
    path = history[0].parents[1] / 'configs/test_plan.csv'
    with path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=original.headers)
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(ValueError, match=flag):
        definition.get_plan()
    # 仍能在编辑器中加载旧清单并修正，不能要求操作员手改文件。
    invalid = definition.get_csv_data()
    definition.save_csv_rows(original.rows, revision=invalid.revision)
    assert definition.get_plan().total_items == 2


def test_reordered_plan_and_delayed_manual_actions(history):
    del sys.modules['services.factory_test.definition']
    definition = importlib.import_module('services.factory_test.definition').TestDefinition()
    rows = [{'分组': '外观', '测试功能': k, '指令键': 'manual_confirm'} for k in ('红灯', '绿灯')]
    definition.save_csv_rows(rows)
    old = definition.get_plan()
    definition.save_csv_rows(rows[::-1], revision=old.revision)
    new = definition.get_plan()
    assert old.items[0].id == new.items[1].id
    with pytest.raises(RuntimeError):
        definition.update_item_standalone(old.items[0].id, True, revision=old.revision)
    assert not any(item.standalone for item in definition.get_plan().items)
    with pytest.raises(RuntimeError):
        definition.save_csv_rows(rows, revision=old.revision)
    for item in new.items:
        item.status = 'pending'
        item.duration = 0
        item.manual_stage = item.actual_value = item.result_message = ''
    runner = importlib.import_module('services.factory_test.runner').TestRunner(
        SimpleNamespace(get_plan=lambda: new), Mock())
    control = importlib.import_module('services.factory_test.test_control').TestControlService(runner)

    def action(index):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            session = control.get_current()
            item = session.items[index]
            if session.status == 'failed':
                pytest.fail(str(session.logs))
            if session.status == 'paused' and item.manual_stage == 'await_confirm':
                return SimpleNamespace(session_id=session.session_id, item_id=item.id, manual_token=item.manual_token)
            time.sleep(0.01)
        pytest.fail('没有进入人工确认')

    try:
        with pytest.raises(RuntimeError):
            control.start('D', revision=old.revision)
        control.start('D', revision=new.revision)
        first = action(0)
        control.control('resume', first)
        second = action(1)
        with pytest.raises(RuntimeError):
            control.control('resume', first)
        with pytest.raises(RuntimeError):
            control.control('stop', SimpleNamespace(session_id='another-run'))
        assert control.get_current().status == 'paused'
        control.control('fail', second)
        result = control._future.result(3)
        assert [item.status for item in result.items] == ['passed', 'failed']
    finally:
        if not runner._finishing:
            runner.stop_current()
        control._executor.shutdown()


def test_stop_inside_last_command(history):
    _, dashboard, records, _ = history
    item = sys.modules['schemas.factory_test'].TestItem(id='1', name='电压', category='测量', method='',
        command_key='read', status='pending', manual_stage='', standalone=False, pass_standard='OK')
    registry = importlib.import_module('services.factory_test.command_executor').CommandRegistry()
    plan = SimpleNamespace(items=[item], source='test.csv')
    runner = importlib.import_module('services.factory_test.runner').TestRunner(SimpleNamespace(get_plan=lambda: plan), registry)
    registry.register('read', lambda **_: runner.stop_current() or 'OK')
    result = runner.run_once('S')
    assert result.status == 'stopped' and result.summary.skipped == 1
    assert records.list_records()['records'][0]['status'] == 'stopped'
    assert dashboard.get_dashboard()['summary']['passed_runs'] == 0


def _runner_with_two_items():
    model = sys.modules['schemas.factory_test'].TestItem
    items = [model(id=str(i), name=name, category='测量', method='', command_key='read', status='pending',
                   manual_stage='', standalone=i == 0, pass_standard='OK') for i, name in enumerate(['电压', '电流'])]
    registry = importlib.import_module('services.factory_test.command_executor').CommandRegistry()
    registry.register('read', lambda item_id, **_: 'OK' if item_id == '0' else 'NOK')
    definition = SimpleNamespace(get_plan=lambda: SimpleNamespace(items=items, source='test.csv'))
    return importlib.import_module('services.factory_test.runner').TestRunner(definition, registry)


def test_standalone_is_separate_from_full_and_legacy(history):
    reports, dashboard, data, _ = history
    runner = _runner_with_two_items()
    partial = runner.run_once('AB/01:23')
    assert partial.status == 'passed' and partial.mode == 'standalone' and partial.plan_total == 2
    assert dashboard.get_dashboard()['summary']['total_runs'] == 0
    detail = data.get_session(partial.session_id)
    assert detail.sn == data.list_sessions()[0].sn == 'AB/01:23'
    assert detail.mode == 'standalone'
    assert '整机合格' in detail.report_html and 'PASS 通过' not in detail.report_html
    assert '单独测试' in detail.log_text
    runner.definition.get_plan().items[0].standalone = False
    runner.reset_control()
    full = runner.run_once('S2')
    assert full.mode == 'full' and full.status == 'failed'
    legacy = reports / 'OLD_20260102_123456'
    legacy.mkdir()
    (legacy / 'result.json').write_text('{"status":"passed"}')
    whole = dashboard.get_dashboard(refresh=True)
    assert whole['mode_counts'] == {'full': 1, 'standalone': 1, 'legacy': 1}
    assert whole['summary']['pass_rate'] == 0
    assert whole['item_stats'][0]['total'] == 1
    assert [p['session_id'] for p in whole['trend']] == [full.session_id]
    assert dashboard.get_dashboard(mode='standalone')['summary']['pass_rate'] == 100
    assert data.list_records(mode='full')['total'] == 1
    assert data.list_records()['total'] == 3
    csv_text = data.export_records_csv(mode='standalone')
    assert '单独测试' in csv_text and 'AB/01:23' in csv_text and 'S2' not in csv_text
    assert data.get_session(full.session_id).mode == 'full'


def test_retry_archive_after_partial_write_preserves_measurement(history):
    reports, dashboard, records, _ = history
    runner = _runner_with_two_items()
    control = importlib.import_module('services.factory_test.test_control').TestControlService(runner)
    read = Mock(return_value='OK')
    runner.registry.register('read', read)
    original = Path.write_text

    def fail_last_file(path, *args, **kwargs):
        if path.name == 'result.json':
            assert records.list_records()['total'] == 0
            raise OSError('模拟磁盘空间不足')
        return original(path, *args, **kwargs)

    try:
        with patch.object(Path, 'write_text', fail_last_file):
            sid = control.start('SN01').session_id
            result = control._future.result(5)
            assert result.status == 'passed' and result.archive_status == 'failed'
            assert '磁盘空间不足' in control.get_current().archive_error
            with pytest.raises(RuntimeError, match='重新保存'):
                control.start('SN02')
            with pytest.raises(RuntimeError):
                control.retry_report('other')
            assert control.retry_report(sid).archive_status == 'failed'
        assert not list(reports.iterdir())
        with ThreadPoolExecutor(max_workers=2) as pool:
            saved = list(pool.map(control.retry_report, [sid, sid]))
        assert all(s.archive_status == 'saved' and not s.archive_error for s in saved)
        assert control.get_current().archive_status == 'saved'
        assert read.call_count == 1 and len(list((reports / sid).iterdir())) == 3
        assert records.list_records()['total'] == 1
        assert dashboard.get_dashboard(mode='standalone')['summary']['passed_runs'] == 1
        control.start('SN02')
        assert control._future.result(5).archive_status == 'saved'
    finally:
        control._executor.shutdown()


def test_progress_watchers_receive_latest_state_and_disconnect(history):
    runner = _runner_with_two_items()
    control = importlib.import_module('services.factory_test.test_control').TestControlService(runner)
    block = Event()
    runner.registry.register('read', lambda **_: block.wait(4) and 'OK')

    async def check():
        with control.watch_progress() as first, control.watch_progress() as other:
            assert first.is_set() and other.is_set()
            first.clear()
            other.clear()
            preview = control.start('UNIT')
            await asyncio.wait_for(asyncio.gather(first.wait(), other.wait()), 2)
            assert control.get_current().status == 'running'
            first.clear()
            block.set()
            final = await asyncio.wrap_future(control._future)
            await asyncio.wait_for(first.wait(), 2)
            assert final.progress_seq > preview.progress_seq and final.status == 'passed'
        assert not control._listeners
        with control.watch_progress() as reconnected:
            assert reconnected.is_set() and control.get_current().session_id == final.session_id
            reconnected.clear()
            control.plan_changed()
            await asyncio.wait_for(reconnected.wait(), 2)
            assert control.get_current().status == 'ready'
        assert not control._listeners

    try:
        asyncio.run(check())
    finally:
        block.set()
        control._executor.shutdown()
