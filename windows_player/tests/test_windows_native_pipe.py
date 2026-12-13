"""Cloud Windows lane: real Win32 named pipe and bundled mpv IPC.

Linux skips explicitly. No external server or credentials; pipe is per-test.
"""
import os
import json
import threading
import time
import uuid
import pytest
from mpv_controller import MpvController, MpvIPCError

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='requires native Win32 named pipe')


def test_native_pipe_stall_deadline_close_and_watchdog_recovery():
    import ctypes
    from ctypes import wintypes as W
    from watchdog import MpvWatchdog
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateNamedPipeW.argtypes = [W.LPCWSTR,W.DWORD,W.DWORD,W.DWORD,W.DWORD,W.DWORD,W.DWORD,W.LPVOID]
    k.CreateNamedPipeW.restype = W.HANDLE
    k.ConnectNamedPipe.argtypes = [W.HANDLE,W.LPVOID]
    k.ConnectNamedPipe.restype = W.BOOL
    k.DisconnectNamedPipe.argtypes = [W.HANDLE]
    k.CloseHandle.argtypes = [W.HANDLE]
    path = r'\\.\pipe\lmw-test-' + uuid.uuid4().hex
    handle = k.CreateNamedPipeW(path, 3, 0, 1, 65536, 65536, 0, None)
    assert handle != W.HANDLE(-1).value
    connected = threading.Event()
    def accept():
        ok=k.ConnectNamedPipe(handle,None)
        assert ok or ctypes.get_last_error()==535  # connected before accept
        connected.set()
    thread=threading.Thread(target=accept,daemon=True); thread.start()
    ctl=MpvController(path)
    try:
        ctl.connect(); assert connected.wait(2)
        start=time.monotonic()
        with pytest.raises(MpvIPCError): ctl._command('get_property','idle-active',timeout=.05)
        assert time.monotonic()-start < .5
        # Native stalled pipe must not monopolize the IPC lock for the watchdog.
        wd=MpvWatchdog('unused-mpv',path)
        class Process:
            terminated=False
            def poll(self): return None
            def terminate(self): self.terminated=True
            def wait(self,timeout): return 0
        proc=Process(); wd._ctl=ctl; wd._proc=proc
        start=time.monotonic(); assert not wd._alive()
        assert time.monotonic()-start < 4
        # Exercise recovery plumbing without launching/terminating any OS process.
        wd._spawn=lambda: None
        wd._restart()
        assert proc.terminated and wd.restarts==1 and not ctl.connected
    finally:
        ctl.close(); k.DisconnectNamedPipe(handle); k.CloseHandle(handle)
        thread.join(2)


def test_bundled_mpv_prime_seek_play_stop(tmp_path):
    """Use the same executable that the Windows workflow packages."""
    from pathlib import Path
    import subprocess
    import wave

    exe = Path(__file__).resolve().parents[2] / 'mpv_runtime' / 'mpv.exe'
    if not exe.is_file() and not os.getenv('GITHUB_ACTIONS'):
        pytest.skip('needs the Windows build runtime')
    assert exe.is_file()
    clip = tmp_path / 'sample.wav'
    with wave.open(str(clip), 'wb') as wav:
        wav.setparams((1, 2, 44100, 0, 'NONE', ''))
        wav.writeframes(b'\x00\x00' * (44100 * 8))
    pipe = r'\\.\pipe\lmw-mpv-test-' + uuid.uuid4().hex
    ctl = MpvController(pipe)
    from mpv_controller import mpv_launch_args
    import hashlib
    print('runtime',hashlib.sha256(exe.read_bytes()).hexdigest())
    def probe(label,args):
        log = tmp_path / (label+'.log')
        out = tmp_path / (label+'.txt')
        ctl2 = MpvController(pipe, connect_timeout=3)
        with out.open('wb') as stream:
            child = subprocess.Popen([str(exe),*args,'--log-file='+str(log)],cwd=tmp_path,stdin=subprocess.DEVNULL,stdout=stream,stderr=stream)
            try:
                ctl2.connect()
                print(label, 'connected', ctl2.get_property('mpv-version'))
            except Exception as exc:
                print(label, 'status',child.poll(),str(exc))
            finally:
                ctl2.close()
                if child.poll() is None:child.terminate()
                child.wait(timeout=5)
        for path in [out,log]:
            if path.is_file():
                txt=path.read_text(errors='replace')
                print(label,path.suffix,len(txt),txt[-1300:])
    ipc='--input-ipc-server='+pipe
    original=['--no-config','--idle=yes','--no-terminal','--ao=null','--vo=null',ipc]
    probe('original',original)
    probe('player',mpv_launch_args(pipe))
    probe('minimal',['--no-config','--idle=yes',ipc])
    probe('short',[*original[:-1],'--input-ipc-server='+pipe.split('\\')[-1]])
    probe('player-null',mpv_launch_args(pipe,extra=['--vo=null','--ao=null','--force-window=no']))
    modern = [a for a in mpv_launch_args(pipe) if not a.startswith('--background=')]
    modern.extend(['--background=color', '--background-color=#000000'])
    probe('updated',modern)
    probe('updated-null',modern+['--vo=null','--ao=null','--force-window=no'])
    proc = subprocess.Popen([str(exe),*original],cwd=tmp_path, stdin=subprocess.DEVNULL)
    try:
        ctl.connect()
        ctl.play_paused(str(clip), seek_ms=1000)
        assert ctl.get_property('pause') is True
        pos = ctl.get_property('time-pos')
        assert abs(pos - 1.0) <= 0.1
        ctl.set_pause(False)
        deadline = time.monotonic() + 4
        while ctl.get_property('time-pos') <= pos:
            assert time.monotonic() < deadline, 'unpause did not advance playback'
            time.sleep(0.025)
        ctl.stop()
        deadline = time.monotonic() + 4
        while not ctl.get_property('idle-active'):
            assert time.monotonic() < deadline, 'stop did not return to idle'
            time.sleep(0.025)
    finally:
        ctl.close()
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
