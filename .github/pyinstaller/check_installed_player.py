"""Launch the installed player twice without a checkout on its import path."""
from pathlib import Path
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid

import psutil


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, PermissionError, ValueError):
        return {}


def boot(exe, root, cwd, version):
    cwd.mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    config = cwd / 'config.yaml'
    config.write_text(json.dumps({
        'topology': {'p2p_listen_port': port}, 'discovery': {'enabled': False},
        'mpv': {'ipc_pipe': r'\\.\pipe\wall-smoke-' + uuid.uuid4().hex,
                'extra_args': ['--no-config', '--no-terminal', '--ao=null', '--vo=null', '--force-window=no']},
    }), encoding='utf-8')
    env = dict(os.environ, LOCALAPPDATA=str(root))
    env.pop('PYTHONPATH', None)
    state = root / 'LAN Media Wall Player' / 'state'
    registry = state / 'broker.json'
    # Require fresh registration on each boot, even when identity persists.
    registry.unlink(missing_ok=True)
    proc = subprocess.Popen([str(exe), '--broker', '--config', str(config)], cwd=cwd,
                            stdin=subprocess.DEVNULL, env=env)
    try:
        player = psutil.Process(proc.pid)
        deadline = time.monotonic() + 40
        while True:
            assert proc.poll() is None, f'Installed player exited early ({proc.returncode})'
            device = read_json(state / 'state.json').get('device_id')
            screens = read_json(registry).get('devices', [])
            mpv = any(Path(p.exe()) == exe.parent / '_internal' / 'mpv.exe'
                      for p in player.children() if p.is_running())
            if device and mpv and any(d.get('device_id') == device and d.get('app_version') == version
                                     for d in screens):
                with socket.create_connection(('127.0.0.1', port), timeout=3):
                    pass
                assert not (cwd / 'state').exists() and not (cwd / 'cache').exists()
                return device
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Installed cohost missing registration: profile={bool(device)}, '
                                   f'legacy={bool(read_json(cwd / "state/state.json"))}, '
                                   f'mpv={mpv}, registered={len(screens)}')
            time.sleep(.2)
    finally:
        if proc.poll() is None:
            subprocess.run(['taskkill.exe', '/PID', str(proc.pid), '/T', '/F'], check=True)
        proc.wait(timeout=10)


if __name__ == '__main__':
    assert sys.platform == 'win32'
    exe = Path(sys.argv[1]).resolve(strict=True)
    version = os.environ['PLAYER_VERSION'].split('+')[0]
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as folder:
        root = Path(folder)
        first = boot(exe, root, root / 'launch one', version)
        second = boot(exe, root, root / 'launch two', version)
        assert first and first == second, 'Player identity changed on second startup'
    print('Verified installed cohost, bundled mpv and stable identity', version)
