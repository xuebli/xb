"""旧 PID 和复用的 PID 都不能用来停止别人的进程。"""
import json
import os
import runpy
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

from xb.utils.feature_adder import verify_startup
from xb.utils.template_engine import TemplateEngine


def test_pid_record_belongs_to_one_project_and_process(tmp_path):
    root = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=root, package_name='demo')
    helpers = runpy.run_path(str(root / 'dev_process.py'))
    record = tmp_path / 'backend.pid'
    pid = os.getpid()
    record.write_text(str(pid))
    assert helpers['owned_pid'](record) is None
    helpers['record_started'](record, pid)
    assert helpers['owned_pid'](record) == pid
    moved = tmp_path / 'frontend.pid'
    moved.write_bytes(record.read_bytes())
    assert helpers['owned_pid'](moved) is None
    saved = json.loads(record.read_text())
    record.write_text(json.dumps({**saved, 'birth': 'previous process'}))
    assert helpers['owned_pid'](record) is None


def test_stop_leaves_other_projects_listener_running(tmp_path):
    root = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=root, package_name='demo')
    helpers = runpy.run_path(str(root / 'dev_process.py'))
    with ExitStack() as children:
        def launch(code):
            proc = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True,
                                    start_new_session=os.name != 'nt')
            children.enter_context(proc)
            children.callback(lambda: proc.kill() if proc.poll() is None else None)
            return proc

        other = launch("import socket,time; s=socket.socket(); s.bind(('127.0.0.1',0)); "
                       "s.listen(); print(s.getsockname()[1], flush=True); time.sleep(60)")
        port = int(other.stdout.readline())
        own = launch('import time; time.sleep(60)')
        pid_dir = root / 'datas/pids'
        pid_dir.mkdir(exist_ok=True)
        helpers['record_started'](pid_dir / 'backend.pid', own.pid)
        (pid_dir / 'frontend.pid').write_text(str(other.pid))  # 旧记录不能证明归属
        # 后端端口已占用时，验证器不应停止原有后台进程或删除原来的 PID 记录。
        (root / 'configs/global_config.yaml').write_text(f'ports:\n  backend: {port}\n  frontend: {port - 1}\n')
        passed, note = verify_startup(root, None, None)
        assert not passed and str(port) in note
        assert own.poll() is None and helpers['owned_pid'](pid_dir / 'backend.pid') == own.pid
        assert (pid_dir / 'frontend.pid').read_text() == str(other.pid)
        (root / 'configs/global_config.yaml').write_text(f'ports:\n  backend: {port}\n  frontend: {port}\n')
        subprocess.run([sys.executable, str(root / 'dev.py'), 'stop'], cwd=root, check=True, timeout=20)
        assert own.wait(timeout=3) is not None and other.poll() is None


def test_dev_without_system_yaml_reads_custom_ports_and_rejects_conflict(tmp_path):
    root = tmp_path / 'demo'
    TemplateEngine().render_project(target_dir=root, package_name='demo', backend_port=9010)
    # 入口 Python 不加载第三方包；项目环境仍能读取 YAML。
    if os.name == 'nt':
        import shutil

        (root / '.venv/Scripts').mkdir(parents=True)
        shutil.copy2(sys.executable, root / '.venv/Scripts/python.exe')
        shutil.copy2(Path(sys.prefix) / 'pyvenv.cfg', root / '.venv/pyvenv.cfg')
    else:
        (root / '.venv').symlink_to(sys.prefix, target_is_directory=True)

    def run(action):
        return subprocess.run([sys.executable, '-S', 'dev.py', action], cwd=root, capture_output=True,
                              encoding='utf-8', timeout=20)

    status = run('status')
    assert status.returncode == 0 and '9010' in status.stdout and '9011' in status.stdout
    config = root / 'configs/global_config.yaml'
    config.write_text('ports:\n  backend: 9010\n  frontend: 9010\n')
    failed = run('start')
    assert failed.returncode != 0 and '都用了端口 9010' in failed.stderr
    assert not list((root / 'datas/pids').glob('*.pid'))
    config.write_text('ports: [\n')
    assert run('stop').returncode == 0
