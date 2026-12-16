import asyncio
import importlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import yaml

from xb.utils.template_engine import TemplateEngine


class HttpError(Exception):
    def __init__(self, status_code, detail):
        self.code = status_code
        super().__init__(detail)


@pytest.fixture()
def rendered(tmp_path):
    root = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=root, package_name='demo', enable_feishu_auth=True)
    managers = ModuleType('managers')
    managers.__path__ = [str(root / 'backend/managers')]
    managers.get_logger = lambda _: Mock()
    router = Mock()
    router.get = router.put = router.post = lambda *args, **kw: lambda fn: fn
    with patch.dict(sys.modules, {
        'managers': managers,
        'fastapi': SimpleNamespace(APIRouter=lambda **kw: router, HTTPException=HttpError, Request=object),
        'fastapi.responses': SimpleNamespace(RedirectResponse=Mock, JSONResponse=lambda content, status_code=200:
                                             SimpleNamespace(content=content, status_code=status_code)),
    }), patch.object(sys, 'path', [str(root / 'backend'), *sys.path]):
        managers.path_manager = importlib.import_module('managers.path_manager').path_manager
        api = importlib.import_module('api')
        api._local_addresses = lambda: {'localhost', '127.0.0.1'}
        yield importlib.import_module('api.auth.routes'), importlib.import_module('api.settings'), root


def test_only_host_can_configure_first_login(rendered):
    auth, _, root = rendered
    path = root / 'configs/secrets.yaml'
    before = path.read_bytes()
    local = SimpleNamespace(client=SimpleNamespace(host='127.0.0.1'), cookies={},
                            headers={'origin': 'http://127.0.0.1:8000'})
    remote = SimpleNamespace(client=local.client, cookies={},
                             headers={**local.headers, 'x-forwarded-for': '192.168.1.3'})
    payload = {'app_id': 'demo-id', 'app_secret': 'example-only'}
    assert asyncio.run(auth.me(local))['can_setup']
    assert not asyncio.run(auth.me(remote))['can_setup']
    auth.feishu_auth._post = Mock(return_value={})
    with pytest.raises(HttpError) as denied:
        auth.setup_login(remote, payload)
    assert denied.value.code == 403
    auth.feishu_auth._post.assert_not_called()
    with pytest.raises(HttpError):
        auth.setup_login(local, payload)
    assert path.read_bytes() == before
    auth.feishu_auth._post.return_value = {'app_access_token': 'mocked'}
    assert auth.setup_login(local, payload) == {'ok': True}
    assert auth.feishu_auth.app_secret == payload['app_secret']
    assert yaml.safe_load(path.read_text(encoding='utf-8'))['feishu']['app_secret'].startswith('obf1:')
    assert asyncio.run(auth.me(local))['required']
    with pytest.raises(HttpError) as configured:
        auth.setup_login(local, payload)
    assert configured.value.code == 409


def test_only_modified_ports_need_restart(rendered):
    _, settings, root = rendered
    config = root / 'configs/global_config.yaml'
    before = config.read_bytes()
    values = asyncio.run(settings.get_app_settings())['values']
    for changes, expected in [({}, []), ({'auth.required': False}, []),
                              ({'ports.backend': '9030'}, ['ports.backend']), ({}, [])]:
        result = asyncio.run(settings.put_app_settings({'values': {**values, **changes}}))
        assert result['restart_required'] == expected
        assert result['changed'] == list(changes)
        if not changes and values['auth.required']:
            assert config.read_bytes() == before
        values = result['values']


def test_port_conflict_rejects_entire_settings_change(rendered):
    _, settings, root = rendered
    config = root / 'configs/global_config.yaml'
    before = config.read_bytes()
    for values in ({'ports.backend': '5173', 'auth.required': False}, {'ports.frontend': 8000},
                   {'ports.backend': 9000, 'ports.frontend': '9000'}):
        error = asyncio.run(settings.put_app_settings({'values': values}))
        assert error.status_code == 422 and '端口' in error.content['error']
        assert config.read_bytes() == before
    result = asyncio.run(settings.put_app_settings({'values': {'ports.backend': 5173, 'ports.frontend': 8000}}))
    assert result['restart_required'] == ['ports.backend', 'ports.frontend']
