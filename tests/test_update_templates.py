import hashlib
import importlib.util
import io
import json
import runpy
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from xb.utils.template_engine import TemplateEngine

UPDATE_FILES = [
    "backend/services/updater.py",
    "backend/services/list_migration.py",
    "backend/services/feishu_client.py",
    "backend/api/update/__init__.py",
    "scripts/feishu_upload.py",
    "configs/config_changes.json",
    "frontend/src/components/version/UpdatePanel.vue",
    "frontend/src/composables/useUpdate.js",
]


@pytest.fixture()
def render_project(tmp_path):
    def _render(name: str, **kwargs) -> Path:
        target = tmp_path / name
        TemplateEngine().render_project(
            target_dir=target,
            package_name=name,
            **kwargs,
        )
        return target

    return _render


def _load_module(monkeypatch, name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _load_updater(monkeypatch, path: Path):
    """加载生成项目的实际配置读写和升级代码，只替换日志、飞书和系统权限接口。"""
    app_version = types.ModuleType("app_version")
    app_version.APP_VERSION = "1.0.0"
    managers = types.ModuleType("managers")
    managers.__path__ = []
    managers.get_logger = lambda _name: Mock()
    managers.privileged_manager = Mock()
    services = types.ModuleType("services")
    services.__path__ = []
    feishu = types.ModuleType("services.feishu_client")
    feishu.feishu_client = Mock()
    for name, module in {
        "app_version": app_version,
        "managers": managers,
        "services": services,
        "services.feishu_client": feishu,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    folder = path.parent.parent / "managers"
    _load_module(monkeypatch, "managers.yaml_comments", folder / "yaml_comments.py")
    managers.secret_obfuscator = _load_module(
        monkeypatch, "managers.secret_obfuscator", folder / "secret_obfuscator.py"
    )
    managers.path_manager = _load_module(
        monkeypatch, "managers.path_manager", folder / "path_manager.py"
    ).path_manager
    _load_module(monkeypatch, "services.list_migration", path.with_name("list_migration.py"))
    return _load_module(monkeypatch, "services.updater", path)


@pytest.mark.parametrize("old_updater", [True, False])
def test_list_migration_upgrade_and_restart(monkeypatch, render_project, tmp_path, old_updater):
    """跨版升级后首次启动补迁，现场改址、手工删除和旧清单都不能引起误删/回填。"""
    project = render_project("update_demo", enable_update=True)
    updater = _load_updater(monkeypatch, project / "backend/services/updater.py")
    service, paths = updater.update_service, updater.path_manager
    paths.bundled_configs_dir = project / "configs"
    paths.config_dir = tmp_path / "user"
    paths.config_dir.mkdir()
    paths.get_config_path("config_changes.json").write_text("{}", encoding="utf-8")
    config = paths.get_config_path("servers.yaml")
    config.write_text(
        "fleet:\n  nodes:\n  - id: old\n    host: original  # 已停用\n"
        "  - id: edited\n    host: custom  # 保留现场备注\n"
        "  - id: other\n    host: original  # 同地址其他条目\n",
        encoding="utf-8",
    )
    changes = {}
    for version, op, ids in [
        ("1.11.0", "append_items", ["future"]),
        ("1.10.0", "remove_items", ["old", "edited", "temporary"]),
        ("1.9.0", "append_items", ["edited", "temporary", "new"]),
    ]:
        entries = []
        for name in ids:
            row = {"id": name, "host": "original"}
            fields = {"match": row} if op == "remove_items" else {"value": row, "unique_by": "id"}
            entries.append({"key": "fleet.nodes", **fields})
        changes[version] = {"files": [{"filename": config.name, "action": "merge", op: entries}]}
    paths.get_config_manifest_path().write_text(json.dumps(changes), encoding="utf-8")
    if not old_updater:
        paths.sync_declared_appends()  # 1.0.0 启动，尚未跨过任何版本块
        selected = service.filter_config_changes(changes, "1.0.0", "1.11.0")
        results = service.apply_config_changes(selected)
        assert len(results) == 2 and all(r["success"] for r in results)
        assert "temporary" not in config.read_text(encoding="utf-8")

    paths.load_config(config.name)
    monkeypatch.setattr(updater, "APP_VERSION", "1.11.0")
    paths.sync_declared_appends()
    assert paths.load_config(config.name)["fleet"]["nodes"] == [
        {"id": "edited", "host": "custom"},
        {"id": "other", "host": "original"},
        {"id": "new", "host": "original"},
    ]
    assert config.with_suffix(".yaml.bak").exists()
    assert "host: custom  # 保留现场备注" in config.read_text(encoding="utf-8")
    assert "已停用" not in config.read_text(encoding="utf-8")
    config.write_text("fleet:\n  nodes: []\n", encoding="utf-8")
    assert paths.sync_declared_appends() == []
    monkeypatch.setattr(updater, "APP_VERSION", "1.12.0")
    paths.sync_declared_appends()
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["fleet"]["nodes"] == [
        {"id": "future", "host": "original"}
    ]


def test_failed_list_migration_retries_without_losing_original(monkeypatch, render_project):
    project = render_project("retry_demo", enable_update=True)
    updater = _load_updater(monkeypatch, project / "backend/services/updater.py")
    paths = updater.path_manager
    config = paths.get_config_path("devices.yaml")
    config.write_text("items: [{id: active}]\n", encoding="utf-8")
    original = config.read_bytes()
    rule = {"key": "items", "match": {}}
    entry = {"filename": config.name, "remove_items": [rule]}
    manifest = paths.get_config_manifest_path()
    marker = paths.get_data_path("config_lists.version")
    changes = {"0.9.0": {"files": [entry]}}
    manifest.write_text(json.dumps(changes), encoding="utf-8")
    with pytest.raises(ValueError, match="match"):
        paths.sync_declared_appends()
    assert config.read_bytes() == original and not marker.exists()

    rule["match"] = {"id": "active"}
    manifest.write_text(json.dumps(changes), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr("os.replace", Mock(side_effect=OSError("模拟写入失败")))
        with pytest.raises(OSError):
            paths.sync_declared_appends()
    assert config.read_bytes() == original and not marker.exists()
    paths.sync_declared_appends()
    assert yaml.safe_load(config.read_text(encoding="utf-8")) == {"items": []}
    assert config.with_suffix(".yaml.bak").read_bytes() == original
    assert marker.read_text(encoding="utf-8") == "1.0.0"


def test_update_hash_is_strict_sha256(monkeypatch, render_project, tmp_path):
    target = render_project("updatable_app", enable_update=True)
    updater = _load_updater(monkeypatch, target / "backend" / "services" / "updater.py")
    service = updater.UpdateService()
    package = tmp_path / "app.deb"
    payload = b"signed-package-content"
    package.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    assert service._verify_hash(package, f"sha256:{digest}")
    assert service._verify_hash(package, digest)  # 兼容早期纯十六进制发布信息
    for invalid in (None, "", "md5:" + digest, "sha1:" + digest, "sha256:abc", "invalid"):
        assert not service._verify_hash(package, invalid)
    assert not service._verify_hash(package, "sha256:" + "0" * 64)


def test_download_without_range_uses_single_stream(monkeypatch, render_project, tmp_path):
    managers = types.ModuleType("managers")
    managers.get_logger = lambda _name: Mock()
    managers.path_manager = Mock()
    monkeypatch.setitem(sys.modules, "managers", managers)
    target = render_project("updatable_app", enable_update=True)
    monkeypatch.syspath_prepend(str(target / "backend"))
    namespace = runpy.run_path(str(target / "backend" / "services" / "feishu_client.py"))

    class FakeResponse:
        def __init__(self, payload: bytes, status: int):
            self.status = status
            self.headers = {"Content-Length": str(len(payload))}
            self._stream = io.BytesIO(payload)
            self.closed = False

        def read(self, size=-1):
            return self._stream.read(size)

        def close(self):
            self.closed = True

    payload = b"x" * (4 * 1024 * 1024 + 123)
    initial = FakeResponse(b"", 200)
    initial.headers["Content-Length"] = str(len(payload))
    probe = FakeResponse(payload, 200)  # 不支持 Range：忽略请求头并返回全量内容
    client = namespace["FeishuClient"]()
    client._open_download = Mock(side_effect=[(initial, None), (probe, None)])
    save_path = tmp_path / "app.deb"
    progress = []

    result = client.download_file(
        "file-token",
        save_path,
        progress_cb=lambda downloaded, total: progress.append((downloaded, total)),
        workers=4,
        chunk_size=1024,
    )

    assert result == save_path
    assert save_path.read_bytes() == payload
    assert client._open_download.call_count == 2
    assert client._open_download.call_args_list[1].args == ("file-token", "bytes=0-1023")
    assert progress[-1] == (len(payload), len(payload))
    assert initial.closed and probe.closed
    assert not save_path.with_suffix(".deb.part").exists()


def test_startup_sync_reads_bundled_overwrite_declarations(monkeypatch, render_project, tmp_path):
    managers = types.ModuleType("managers")
    managers.__path__ = []
    yaml_comments = types.ModuleType("managers.yaml_comments")
    yaml_comments.dump_yaml_with_labels = Mock()
    yaml_comments.parse_yaml_labels = Mock()
    monkeypatch.setitem(sys.modules, "managers", managers)
    monkeypatch.setitem(sys.modules, "managers.yaml_comments", yaml_comments)
    target = render_project("updatable_app", enable_update=True)
    spec = importlib.util.spec_from_file_location(
        "managers.path_manager", target / "backend" / "managers" / "path_manager.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)

    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    bundled.mkdir()
    user.mkdir()
    (bundled / "config_changes.json").write_text(
        json.dumps({"1.0.0": {"files": [{"action": "overwrite", "filename": "test_plan.csv"}]}}),
        encoding="utf-8",
    )
    (bundled / "test_plan.csv").write_text("new-plan", encoding="utf-8")
    (user / "config_changes.json").write_text("{}", encoding="utf-8")
    (user / "test_plan.csv").write_text("old-plan", encoding="utf-8")
    manager = module.PathManager()
    manager.bundled_configs_dir = bundled
    manager.config_dir = user

    assert manager.sync_declared_overwrites() == ["test_plan.csv"]
    assert (user / "test_plan.csv").read_text(encoding="utf-8") == "new-plan"
    assert (user / "test_plan.csv.bak").read_text(encoding="utf-8") == "old-plan"


def _load_update_api(monkeypatch, path: Path, update_service):
    """加载更新路由并隔离 Web 框架，直接验证安装编排顺序。"""

    class StubHTTPExceptionError(Exception):
        def __init__(self, status_code, detail):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class Router:
        def _route(self, *_args, **_kwargs):
            return lambda function: function

        get = post = _route

    fastapi = types.ModuleType("fastapi")
    fastapi.APIRouter = Router
    fastapi.HTTPException = StubHTTPExceptionError
    pydantic = types.ModuleType("pydantic")
    pydantic.BaseModel = object
    managers = types.ModuleType("managers")
    managers.get_logger = lambda _name: Mock()
    managers.path_manager = types.SimpleNamespace(is_packaged=True)
    services = types.ModuleType("services")
    services.__path__ = []
    updater = types.ModuleType("services.updater")
    updater.compare_version = Mock()
    updater.release_notes_text = Mock()
    updater.update_service = update_service
    for name, module in {
        "fastapi": fastapi,
        "pydantic": pydantic,
        "managers": managers,
        "services": services,
        "services.updater": updater,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    spec = importlib.util.spec_from_file_location("rendered_update_api", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module, StubHTTPExceptionError


def test_update_migration_failure_blocks_install(monkeypatch, render_project):
    target = render_project("updatable_app", enable_update=True)
    api_source = (target / "backend" / "api" / "update" / "__init__.py").read_text(encoding="utf-8")
    # 路由内全部是同步 I/O，交给 FastAPI 线程池执行，不能占住事件循环。
    assert "async def" not in api_source
    service = Mock()
    service.get_download_state.return_value = {"status": "done", "path": "/tmp/app.deb"}
    service.get_current_version.return_value = "1.0.0"
    service.create_backup.return_value = Path("/tmp/config-backup")
    service.fetch_update_info.return_value = ({"version": "2.0.0"}, "remote")
    service.filter_config_changes.return_value = [{"filename": "global_config.yaml"}]
    service.apply_config_changes.return_value = [
        {"filename": "global_config.yaml", "success": False, "error": "invalid yaml"}
    ]
    api, http_exception = _load_update_api(
        monkeypatch, target / "backend" / "api" / "update" / "__init__.py", service
    )
    request = types.SimpleNamespace(apply_config=True)

    with pytest.raises(http_exception) as caught:
        api.install_update(request)
    assert caught.value.status_code == 500
    assert "已中止安装" in caught.value.detail
    assert "global_config.yaml" in caught.value.detail
    service.install.assert_not_called()

    service.apply_config_changes.return_value = [
        {"filename": "global_config.yaml", "success": True, "error": ""}
    ]
    service.install.return_value = {"success": True}
    result = api.install_update(request)
    assert result["success"] is True
    service.install.assert_called_once_with("/tmp/app.deb")


@pytest.mark.parametrize('failed_step', ['merge', 'launch'])
def test_update_restores_touched_files_on_error(monkeypatch, render_project, failed_step):
    project = render_project('rollback', enable_update=True)
    updater = _load_updater(monkeypatch, project / 'backend/services/updater.py')
    svc = updater.update_service
    config = project / 'configs/table.yaml'
    config.write_text('device: A  # original\n', encoding='utf-8')
    previous = config.with_suffix('.yaml.bak')
    previous.write_text('previous backup', encoding='utf-8')
    before = {p.name: p.read_bytes() for p in config.parent.iterdir() if p.is_file()}
    changes = [
        {'filename': config.name, 'action': 'merge', 'overwrite_items': [{'key': 'device', 'value': 'B'}]},
        {'filename': 'extra.yaml', 'action': 'create', 'content': {'flag': True}},
    ]
    if failed_step == 'merge':
        changes.append({'filename': 'missing.yaml', 'action': 'merge', 'add_items': [{'key': 'x', 'value': 1}]})
    svc.get_download_state = Mock(return_value={'status': 'done', 'path': 'fake.deb'})
    svc.fetch_update_info = Mock(return_value=({'version': '2.0.0'}, 'remote'))
    svc.filter_config_changes = Mock(return_value=changes)
    svc.install = Mock(side_effect=OSError('无法启动安装器'))
    api, error = _load_update_api(monkeypatch, project / 'backend/api/update/__init__.py', svc)
    with pytest.raises(error) as caught:
        api.install_update(types.SimpleNamespace(apply_config=True))
    assert '已恢复' in caught.value.detail
    assert {p.name: p.read_bytes() for p in config.parent.iterdir() if p.is_file()} == before
    assert svc.install.called == (failed_step == 'launch')


def test_update_progress_polling_is_serial_and_generation_safe(render_project):
    target = render_project("updatable_app", enable_update=True)
    source = (target / "frontend" / "src" / "composables" / "useUpdate.js").read_text(
        encoding="utf-8"
    )
    assert "progressTimer = setInterval" not in source
    assert "progressTimer = setTimeout(() => refreshProgress(generation)" in source
    assert "new AbortController()" in source
    assert "generation !== progressGeneration" in source
    assert "stopProgressPolling()\n    progressMark = null" in source
    assert "disposed = true" in source


def test_init_without_update_skips_update_files(render_project):
    target = render_project("plain_app")

    for rel in UPDATE_FILES:
        assert not (target / rel).exists(), f"不应生成 {rel}"
    assert "update_router" not in (target / "backend" / "main.py").read_text(encoding="utf-8")
    badge = (target / "frontend" / "src" / "components" / "GitVersionBadge.vue").read_text(
        encoding="utf-8"
    )
    assert "import CommitHistoryPanel from './version/CommitHistoryPanel.vue'" in badge
    assert (
        target / "frontend" / "src" / "components" / "version" / "CommitHistoryPanel.vue"
    ).exists()


@pytest.mark.parametrize('failure', ['package', 'metadata', 'wrong-platform', None])
def test_upload_only_publish_current_package(render_project, monkeypatch, capsys, failure):
    """在有旧版本文件的构建机上，失败必须中断，成功也只能发布本次构建的平台。"""
    root = render_project('publish', enable_update=True)
    pkg = root / 'electron/dist/demo.deb'
    pkg.parent.mkdir(exist_ok=True)
    pkg.write_bytes(b'demo')
    for platform in ('windows', 'ubuntu'):
        (root / f'datas/update_{platform}.json').write_text('{"version":"old"}')
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setattr(sys, 'argv', ['build.py', '--upload-only'])
    monkeypatch.setattr(sys, 'stdin', Mock(isatty=lambda: True))
    monkeypatch.setattr('builtins.input', lambda prompt: 'y' if '是否上传' in prompt else '')
    monkeypatch.setattr('atexit.register', Mock())
    monkeypatch.setattr(subprocess, 'check_output', Mock(return_value='release'))
    calls = []

    def fake_upload(cmd, **kwargs):
        args = cmd[2:-1]
        calls.append(args)
        if args[0] == 'upload':
            if failure == 'package':
                return subprocess.CompletedProcess(cmd, 1, stdout='{"results":[]}')
            entry = dict(name=pkg.name, token='file', hash='sha256:demo', url='demo', size=4)
        else:
            if failure == 'metadata':
                return subprocess.CompletedProcess(cmd, 1, stdout='{"results":[]}')
            name = 'update_windows.json' if failure == 'wrong-platform' else 'update_ubuntu.json'
            entry = dict(name=name, token='info')
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'results': [entry]}))

    monkeypatch.setattr(subprocess, 'run', fake_upload)
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(root / 'build.py'))
    assert (exited.value.code == 0) == (failure is None)
    assert ('上传完成！' in capsys.readouterr().out) == (failure is None)
    assert calls[0] == ['upload', str(pkg)]
    if failure == 'package':
        assert len(calls) == 1
        assert json.loads((root / 'datas/update_ubuntu.json').read_text())['version'] == 'old'
    else:
        assert calls[1:] == [['upload-info', 'ubuntu']]


def test_upload_script_filters_stale_platform(render_project, monkeypatch):
    root = render_project('publish', enable_update=True)
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    monkeypatch.setitem(sys.modules, 'feishu_http', types.SimpleNamespace(urlopen=Mock()))
    uploader = _load_module(monkeypatch, 'publish_script', root / 'scripts/feishu_upload.py')
    for platform in ('windows', 'ubuntu'):
        (root / f'datas/update_{platform}.json').write_text('{}')
    uploader.get_feishu_config = Mock(return_value=('id', 'example'))
    uploader.get_tenant_access_token = uploader.get_folder_token = Mock(return_value='mock')
    uploader.upload_file = Mock(return_value='test')
    uploader.rotate_token_record = Mock()
    monkeypatch.setattr(sys, 'argv', ['feishu_upload.py', 'upload-info', 'windows', '--json'])
    uploader.main()
    uploader.upload_file.assert_called_once_with('mock', root / 'datas/update_windows.json', 'mock')


def test_init_with_update_renders_update_files(render_project):
    target = render_project("updatable_app", enable_update=True)

    for rel in UPDATE_FILES:
        assert (target / rel).exists(), f"缺少 {rel}"

    # 配置迁移清单是合法 JSON
    json.loads((target / "configs" / "config_changes.json").read_text(encoding="utf-8"))

    # main.py 注册了更新路由
    assert "app.include_router(update_router" in (target / "backend" / "main.py").read_text(
        encoding="utf-8"
    )

    # secret_obfuscator 与 feishu_upload 的混淆密钥保持一致
    obf = (target / "backend" / "managers" / "secret_obfuscator.py").read_text(encoding="utf-8")
    upload = (target / "scripts" / "feishu_upload.py").read_text(encoding="utf-8")
    key_line = next(line for line in obf.splitlines() if line.startswith("_KEY ="))
    key = key_line.split("=", 1)[1].strip()
    assert key in upload

    # version_manager 会同步 app_version.py 与 package-lock.json
    vm = (target / "version" / "scripts" / "version_manager.py").read_text(encoding="utf-8")
    assert "update_backend_version" in vm
    assert "update_package_lock_version" in vm

    # build.py 具备发布编排
    build = (target / "build.py").read_text(encoding="utf-8")
    assert "--upload-only" in build
    assert "_upload_stage" in build

    # App.vue 挂载的 GitVersionBadge 集成了更新面板
    badge = (target / "frontend" / "src" / "components" / "GitVersionBadge.vue").read_text(
        encoding="utf-8"
    )
    assert "UpdatePanel" in badge
    assert "CommitHistoryPanel" in badge

    # 更新安装链安全基线：文件名白名单、严格 SHA256、安装不走 bash -c、配置迁移逐文件 reload。
    updater = (target / "backend" / "services" / "updater.py").read_text(encoding="utf-8")
    assert 'filename = Path(package.get("filename") or "").name' in updater
    assert 're.fullmatch(r"[A-Za-z0-9._ ()-]+", filename)' in updater
    assert 'algo != "sha256"' in updater
    assert "版本信息未提供 SHA256 哈希" in updater
    assert '"/bin/bash", "-c"' not in updater
    assert 'path_manager.reload_config(item["filename"])' in updater
    assert "safe_name = Path(filename).name" in updater

    update_api = (target / "backend" / "api" / "update" / "__init__.py").read_text(encoding="utf-8")
    assert "hit_blocks" in update_api
    assert 'config_changes.get("summary", "")' not in update_api
