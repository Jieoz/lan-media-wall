"""Cloud Windows lane: real Win32 named pipe, not mpv/device execution.

Linux skips explicitly. No external server or credentials; pipe is per-test.
"""
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'windows_player'))
from mpv_controller import MpvController, MpvIPCError

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='requires native Win32 named pipe')


def test_native_pipe_stall_deadline_close_and_watchdog_recovery():
    import ctypes
    from ctypes import wintypes as W
    from watchdog import MpvWatchdog

    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateNamedPipeW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.LPVOID]
    k.CreateNamedPipeW.restype = W.HANDLE
    k.ConnectNamedPipe.argtypes = [W.HANDLE, W.LPVOID]
    k.ConnectNamedPipe.restype = W.BOOL
    k.DisconnectNamedPipe.argtypes = [W.HANDLE]
    k.CloseHandle.argtypes = [W.HANDLE]
    path = r'\\.\pipe\lmw-test-' + uuid.uuid4().hex
    handle = k.CreateNamedPipeW(path, 3, 0, 1, 65536, 65536, 0, None)
    assert handle != W.HANDLE(-1).value
    connected = threading.Event()

    def accept():
        ok = k.ConnectNamedPipe(handle, None)
        assert ok or ctypes.get_last_error() == 535
        connected.set()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    ctl = MpvController(path)
    try:
        ctl.connect()
        assert connected.wait(2)
        start = time.monotonic()
        with pytest.raises(MpvIPCError):
            ctl._command('get_property', 'idle-active', timeout=.05)
        assert time.monotonic() - start < .5
        wd = MpvWatchdog('unused-mpv', path)

        class Process:
            terminated = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout):
                return 0

        proc = Process()
        wd._ctl = ctl
        wd._proc = proc
        start = time.monotonic()
        assert not wd._alive()
        assert time.monotonic() - start < 4
        wd._spawn = lambda: None
        wd._restart()
        assert proc.terminated and wd.restarts == 1 and not ctl.connected
    finally:
        ctl.close()
        k.DisconnectNamedPipe(handle)
        k.CloseHandle(handle)
        thread.join(2)
