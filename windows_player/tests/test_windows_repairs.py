"""Audit regressions: real entrypoints, inert network/OS seams only."""
import asyncio
import copy
import hashlib
import json
import threading
import time
from pathlib import Path
import pytest
import config as C
import main as M
import downloader as D
import envelope as E
from clock import ClockSync
from websocket_client import BrokerClient
from p2p_server import P2PServer

@pytest.fixture
def player(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'detect_ip', lambda *_: '127.0.0.1')
    def make(**over):
        raw=copy.deepcopy(C.DEFAULTS)
        raw.update(state_dir=str(tmp_path/'state'), cache_dir=str(tmp_path/'cache'))
        raw.update(over)
        return M.Player(C.Config(raw=raw))
    return make

class Wire:
    def __init__(self): self.sent=[]
    async def send(self,*a,**kw): self.sent.append((a,kw))

def test_win01_run_survives_rebuild(player):
    async def scenario():
        p=player(); transports=[]; shutdowns=[]
        class Transport:
            async def run(self): await asyncio.Event().wait()
            async def stop(self): pass
        def build(_):
            t=Transport(); transports.append(t); return t
        async def idle(): await asyncio.Event().wait()
        async def noop(*a): pass
        async def shutdown(): shutdowns.append(1)
        p._discover_decision=lambda: None
        p._build_transport=build
        p.start_os_subsystems=lambda: None
        p._restart_discovery_only=lambda: None
        p._resume_last=noop
        p.shutdown=shutdown
        p.status_loop=p.thumbnail_loop=p.kiosk_loop=p.eof_watch_loop=idle
        task=asyncio.create_task(p.run())
        while p._ws_task is None: await asyncio.sleep(0)
        try:
            await p._rebuild_transport(); await asyncio.sleep(.02)
            assert not task.done() and not shutdowns
            assert len(transports)==2 and not p._ws_task.done()
        finally:
            task.cancel(); await asyncio.gather(task,return_exceptions=True)
            if p._ws_task: p._ws_task.cancel(); await asyncio.gather(p._ws_task,return_exceptions=True)
    asyncio.run(scenario())

@pytest.mark.parametrize('iid,sha,name', [('../escaped',None,'x.mp4'), ('C:\\evil',None,'x'), ('a/b',None,'x'), ('safe','../bad','x'), ('safe','abcd','x'), ('safe',None,'x.mp4/evil'), ('CON',None,'x')])
def test_win02_rejects_unsafe_download_paths(tmp_path, iid, sha, name):
    d=D.Downloader(tmp_path/'cache')
    item=dict(item_id=iid, sha256=sha, name=name, url='http://unused.invalid')
    with pytest.raises(ValueError): d.local_path(item)


def test_win02_rejects_symlink_part(tmp_path, monkeypatch):
    d=D.Downloader(tmp_path/'cache',max_retry_attempts=0)
    item=dict(item_id='safe', name='x.mp4', url='http://unused.invalid')
    outside=tmp_path/'outside'; outside.write_bytes(b'original')
    d.local_path(item).with_suffix('.mp4.part').symlink_to(outside)
    class Response:
        status_code=200; headers={'Content-Length':'4'}
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def iter_content(self,*a): yield b'DATA'
    monkeypatch.setattr(D.requests,'get', lambda *a,**kw: Response())
    d._worker(item)
    assert outside.read_bytes()==b'original'
    assert not d.is_ready('safe')


def test_win03_bounded_workers_queue_and_priority(tmp_path, monkeypatch):
    """Bound execution, not playlist length: all 200 items must become ready."""
    d = D.Downloader(tmp_path/'cache', max_retry_attempts=0)
    release = threading.Event()
    two_started = threading.Event()
    guard = threading.Lock()
    started = []
    active = 0
    peak = 0

    class Response:
        status_code = 200
        headers = {'Content-Length': '4'}

        def __init__(self, url):
            self.item_id = url.rsplit('/', 1)[-1]

        def __enter__(self):
            nonlocal active, peak
            with guard:
                started.append(self.item_id)
                active += 1
                peak = max(peak, active)
                if len(started) == 2:
                    two_started.set()
            return self

        def __exit__(self, *args):
            nonlocal active
            with guard:
                active -= 1

        def iter_content(self, *args):
            assert release.wait(3)
            yield int(self.item_id[1:]).to_bytes(4, 'big')

    monkeypatch.setattr(D.requests, 'get', lambda url, **kw: Response(url))
    items = [dict(item_id=f'i{n}', name='x.bin', size=4,
                  sha256=hashlib.sha256(n.to_bytes(4, 'big')).hexdigest(),
                  url=f'http://unused.invalid/i{n}') for n in range(200)]
    try:
        d.prefetch(items[:2])
        assert two_started.wait(1)
        d.prefetch(items[2:])
        assert len(started) == 2
        assert len(d._pending) <= 64
        assert len(d.cache_status()) == 200
        assert not any(s.startswith('error:') for s in d.cache_status().values())
        d.prefetch([items[-1]], priority=True)
        # Both workers are held on the first two requests, so inspect admission
        # priority at the scheduler boundary, not unordered HTTP callbacks.
        with d._condition:
            assert d._pending[0]['item_id'] == 'i199'
        release.set()
        deadline = time.monotonic() + 5
        while (not all(d.is_ready(i['item_id']) for i in items)
               and time.monotonic() < deadline):
            time.sleep(.01)
        assert started.index('i199') >= 2
        assert d.cache_status() == {i['item_id']: 'ready' for i in items}
        assert len(started) == len(set(started)) == 200
        assert peak == 2
        assert all(d.ready_path(i['item_id']).read_bytes() == n.to_bytes(4, 'big')
                   for n, i in enumerate(items))
    finally:
        release.set()
        d.stop()
        for thread in list(d._threads.values()):
            thread.join(1)


def test_win03_cached_prefetch_callback_can_read_cache_status(tmp_path):
    item = dict(item_id='cached-callback', name='x.bin', size=4)
    callback_status = []
    done = threading.Event()
    d = D.Downloader(tmp_path/'cache', on_change=lambda: callback_status.append(d.cache_status()))
    d.local_path(item).write_bytes(b'DATA')

    def prefetch():
        d.prefetch([item])
        done.set()

    # Daemon only bounds the old deadlock in RED; no worker/network/OS service.
    thread = threading.Thread(target=prefetch, daemon=True)
    thread.start()
    assert done.wait(.5), 'cached prefetch deadlocked in a cache_status callback'
    thread.join(1)
    assert callback_status == [{'cached-callback': 'ready'}]
    d.stop()


def test_win04_content_alias_single_flight(tmp_path, monkeypatch):
    d=D.Downloader(tmp_path/'cache', max_retry_attempts=0)
    release=threading.Event(); entered=threading.Event(); calls=[]
    class Response:
        status_code=200; headers={'Content-Length':'4'}
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def iter_content(self,*a):
            entered.set(); release.wait(2); yield b'DATA'
    def get(*a,**kw): calls.append(1); return Response()
    monkeypatch.setattr(D.requests,'get',get)
    sha=hashlib.sha256(b'DATA').hexdigest()
    items=[dict(item_id=i,name='x.mp4',sha256=sha,size=4,url='http://unused.invalid') for i in ('alias-a','alias-b')]
    try:
        d.prefetch([items[0]]); assert entered.wait(1)
        d.prefetch([items[1]]); time.sleep(.03)
        release.set()
        deadline=time.monotonic()+2
        while not all(d.is_ready(i['item_id']) for i in items) and time.monotonic()<deadline: time.sleep(.01)
        assert calls==[1]
        assert all(d.is_ready(i['item_id']) for i in items), d.cache_status()
        with d._condition:
            assert d._condition.wait_for(lambda: not d._active, timeout=2)
        target = d.ready_path('alias-a')
        assert target is not None and d.delete_ready_path_if_idle(target)
        d.prune_entries(['alias-a', 'alias-b'])
        d.prefetch(items[:1])
        with d._condition:
            assert d._condition.wait_for(lambda: not d._active and not d._pending, timeout=2)
        assert d.cache_status() == {'alias-a': 'ready'}
        assert d.ready_path('alias-a') == target and target.read_bytes() == b'DATA'
        assert calls == [1, 1]
    finally: release.set(); d.stop()


def test_win04_alias_retains_its_own_size_contract(tmp_path,monkeypatch):
    d=D.Downloader(tmp_path/'cache',max_retry_attempts=0)
    release=threading.Event(); entered=threading.Event()
    class Response:
        status_code=200; headers={'Content-Length':'4'}
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def iter_content(self,*a): entered.set(); release.wait(1); yield b'DATA'
    monkeypatch.setattr(D.requests,'get',lambda *a,**kw:Response())
    sha=hashlib.sha256(b'DATA').hexdigest()
    a=dict(item_id='a',name='x.mp4',url='http://unused.invalid',sha256=sha,size=4)
    b=dict(a,item_id='b',size=8)
    try:
        d.prefetch([a]); assert entered.wait(1); d.prefetch([b]); release.set()
        deadline=time.monotonic()+1
        while not d.is_ready('a') and time.monotonic()<deadline: time.sleep(.01)
        assert d.is_ready('a') and not d.is_ready('b')
    finally: release.set(); d.stop()



def test_win05_paired_identity_matches_wire_and_persisted_id(player):
    async def scenario():
        ident='player:paired-audit'; psk='test-key'
        p=player(psk='',auth_mode='required',key_mode='derived',derived_key={'identity':ident,'device_key':E.derive_device_key(psk,ident).hex()})
        client=BrokerClient('ws://unused.invalid',psk='',device_id=p.device_id,clock=p.clock,auth_state=p.auth)
        client._ws=Wire(); client._connected.set()
        await client.send('hello',{'device_id':p.device_id})
        env=json.loads(client._ws.sent[0][0][0])
        assert env['from']==ident
        assert p.device_id==p.state.device_id==C.PersistentState.load(p.cfg.state_dir).device_id=='paired-audit'
        assert E.verify(psk,env,key_mode='derived')[0]
    asyncio.run(scenario())


def test_win06_unsigned_welcome_cannot_downgrade(player):
    async def scenario():
        p=player(psk='test-key',auth_mode='required'); received=[]
        async def handler(t,*a): received.append(t)
        b=BrokerClient('ws://unused.invalid',psk=p.cfg.psk,device_id=p.device_id,clock=p.clock,auth_state=p.auth,on_message=handler)
        for typ,payload in [('welcome',{'auth_mode':'open','key_mode':'global'}),('set_volume',{'volume':1})]:
            await b._handle_text(json.dumps(E.build_envelope('',typ,'broker','all',payload,sign_frame=False)))
        assert p.auth.mode=='required' and received==[]
        await b._handle_text(json.dumps(E.build_envelope('test-key','welcome','broker','all',{'auth_mode':'open'})))
        assert p.auth.mode=='required'
    asyncio.run(scenario())


def test_win07_forged_sig_cannot_rotate_via_p2p(player):
    async def scenario():
        p=player(psk='',auth_mode='open'); p.ws=Wire(); rebuilt=[]
        async def rebuild(): rebuilt.append(1)
        p._rebuild_transport=rebuild
        server=P2PServer(psk='',device_id=p.device_id,group_id=p.group_id,clock=p.clock,auth_state=p.auth,on_message=p._on_message)
        env=E.build_envelope('','rotate_device_key','controller:test','all',{'device_id':p.device_id,'psk':'forged-replacement'},sign_frame=False)
        env['sig']='not-a-valid-hmac'
        await server._handle_text(json.dumps(env)); await asyncio.sleep(0)
        assert p.state.psk_override is None and not rebuilt
    asyncio.run(scenario())


def test_win08_pipe_timeout_releases_command_and_close(tmp_path, monkeypatch):
    import mpv_controller as IPC
    release=threading.Event(); outcomes=[]
    class Pipe:
        nonblocking=False
        def fileno(self): return 7
        def write(self,data): return len(data)
        def flush(self): pass
        def read(self,n):
            if not self.nonblocking: release.wait(.25)
            return b''
        def close(self): pass
    pipe=Pipe()
    monkeypatch.setattr('builtins.open',lambda *a,**kw: pipe)
    # OS seam marks the synchronous file handle PIPE_NOWAIT; no native claim.
    monkeypatch.setattr(IPC,'_set_pipe_nonblocking',lambda p: setattr(p,'nonblocking',True),raising=False)
    monkeypatch.setattr(IPC,'_read_pipe',lambda p: p.read(65536))
    c=IPC.MpvController('unused'); c._connect_pipe()
    def command():
        try: c._command('get_property','idle-active',timeout=.02)
        except IPC.MpvIPCError as exc: outcomes.append(str(exc))
    t=threading.Thread(target=command); t.start(); t.join(.1)
    try:
        assert not t.is_alive() and outcomes==['ipc read timeout']
        started=time.monotonic(); c.close(); assert time.monotonic()-started < .05
    finally: release.set(); t.join(1)


def test_win08_close_does_not_wait_for_command_lock():
    from mpv_controller import MpvController
    c=MpvController('unused')
    c._lock.acquire(); done=threading.Event()
    t=threading.Thread(target=lambda:(c.close(),done.set()))
    t.start()
    try: assert done.wait(.2)
    finally: c._lock.release(); t.join(1)


def test_win09_resume_reuses_verified_disk_cache(player):
    async def scenario():
        p=player(); data=b'DATA'
        item=dict(item_id='offline',name='offline.mp4',type='video',sha256=hashlib.sha256(data).hexdigest(),size=4,url='http://unused.invalid/expired')
        target=p.downloader.local_path(item); target.write_bytes(data)
        p.state.store_playlist({'playlist_id':'offline','items':[item]})
        p.state.set_last_task({'playlist_id':'offline','index':0})
        calls=[]
        async def mpv(fn,*a): calls.append((fn,a))
        p._mpv=mpv
        await p._resume_last()
        assert ('loadfile',(str(target),'replace')) in calls
        assert p.downloader.is_ready('offline')
    asyncio.run(scenario())


@pytest.mark.parametrize('size',[2,8])
def test_win10_declared_size_exact_before_ready(tmp_path,monkeypatch,size):
    d=D.Downloader(tmp_path/'cache',max_retry_attempts=0)
    class Response:
        status_code=200; headers={'Content-Length':'4'}
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def iter_content(self,*a): yield b'DATA'
    monkeypatch.setattr(D.requests,'get',lambda *a,**kw:Response())
    item=dict(item_id='size',name='x.mp4',url='http://unused.invalid',size=size)
    d._worker(item)
    assert not d.is_ready('size')
    assert not d.local_path(item).exists()


@pytest.mark.parametrize('handler', ['_h_assign_group','_h_configure_device'])
def test_win11_regroup_reconnect_welcome_matches_status(player, handler):
    async def scenario():
        p=player(); server=P2PServer(psk='',device_id=p.device_id,group_id=p.group_id,clock=p.clock,auth_state=p.auth)
        p.ws=server
        await getattr(p,handler)({'device_id':p.device_id,'group_id':'new-group'}, {})
        wire=Wire()
        async def recv(): pass
        server._recv_loop=recv
        await server._handle_controller(wire)
        welcomes=[json.loads(a[0]) for a,kw in wire.sent if isinstance(a[0],str) and json.loads(a[0])['type']=='welcome']
        assert welcomes[-1]['payload']['group_id']==p.group_id==p.state.group_id=='new-group'
    asyncio.run(scenario())


async def _visual(p, *types, **options):
    from unittest.mock import Mock
    p.ws = Wire()
    p.mpv = Mock()
    p.downloader.prefetch = Mock()
    p.downloader.ready_path = lambda iid: f"cache-{iid}"
    p.downloader.is_ready = lambda iid: p.downloader.ready_path(iid) is not None
    job = dict(playlist_id="wall", push_id="push")
    items = [dict(item_id=str(i), type=t, duration_ms=5000)
             for i, t in enumerate(types)]
    await p._on_message("playlist", dict(job, items=items, **options), {})
    return job


def _timers(monkeypatch):
    timers = asyncio.Queue()

    async def hold(delay):
        release = asyncio.Event()
        timers.put_nowait((delay, release))
        await release.wait()

    monkeypatch.setattr(M.asyncio, "sleep", hold)
    return timers


@pytest.mark.parametrize("resume", [None, {}, {"play_at": 1}],
                         ids=["natural", "pause", "scheduled-resume"])
def test_win12_image_dwell_advances_without_canceling_itself(player, monkeypatch, resume):
    async def scenario():
        p = player()
        job = await _visual(p, "image", "image", loop_mode="all")
        timers = _timers(monkeypatch)
        now = 10.0
        p._loop_time = lambda: now
        await p._on_message("play_at", job, {})
        await p._play_task
        _, release = await timers.get()
        dwell = p._dwell_task
        if resume is not None:
            now += 2
            await p._on_message("pause", {}, {})
            release.set()
            await asyncio.gather(dwell, return_exceptions=True)
            assert p.index == 0 and p.play_state == "paused"
            assert p.mpv.show_image.call_count == 1
            now += 100
            await p._on_message("resume", resume, {})
            if resume:
                await p._resume_task
            delay, release = await timers.get()
            assert delay == pytest.approx(3)
            dwell = p._dwell_task
        release.set()
        assert await asyncio.gather(dwell, return_exceptions=True) == [None]
        assert p.index == p.state.last_task["index"] == 1
        p.mpv.show_image.assert_called_with("cache-1")
        assert p._dwell_task is not dwell and not p._dwell_task.done()
        await p._on_message("stop", {}, {})
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("phase", ["discovery", "after-meta"])
def test_win13_run_owns_thumbnail_loop_across_rebuild(player, monkeypatch, phase):
    async def scenario():
        p = player(thumbnail=dict(enabled=True, always_collect=True))
        timers = _timers(monkeypatch)
        probing = asyncio.Event()
        release = threading.Event()
        meta = asyncio.Event()
        sent = asyncio.Event()
        links = []

        class Link:
            connected = True

            async def run(self):
                await asyncio.Event().wait()

            async def stop(self):
                self.connected = False

            async def send(self, kind, payload):
                if kind == "thumb_meta" and self is links[0]:
                    meta.set()
                    await probing.wait()
                return "sent"

            async def send_binary(self, jpeg):
                assert self is links[1] and jpeg == b"jpeg"
                sent.set()

        def discover():
            if links:
                p.loop.call_soon_threadsafe(probing.set)
                assert release.wait(3)

        def build(_):
            links.append(Link())
            return links[-1]

        async def idle():
            await asyncio.Event().wait()

        p.start_os_subsystems = p._restart_discovery_only = lambda: None
        p.status_loop = p.kiosk_loop = p.eof_watch_loop = idle
        p.thumbnailer = type("Thumb", (), {"capture": lambda self: (1, b"jpeg")})()
        p._discover_decision = discover
        p._build_transport = build
        owner = asyncio.create_task(p.run())
        try:
            _, tick = await timers.get()
            if phase == "after-meta":
                tick.set()
                await meta.wait()
            rebuilding = asyncio.create_task(p._rebuild_transport())
            await probing.wait()
            assert p.ws is None
            tick.set()
            next_tick = asyncio.create_task(timers.get())
            await asyncio.wait([owner, next_tick], return_when=asyncio.FIRST_COMPLETED)
            assert not owner.done(), owner.exception()
            release.set()
            await rebuilding
            (await next_tick)[1].set()
            await sent.wait()
            assert not owner.done()
        finally:
            release.set()
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        assert p._ws_task is None or p._ws_task.done()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def _ready(p):
    return [a[1]["ready"] for a, _ in p.ws.sent if a[0] == "ready"]


@pytest.mark.parametrize("barrier", [True, False])
def test_win14_ready_requires_every_playlist_item(player, barrier):
    async def scenario():
        p = player()
        job = await _visual(p, "image", "video", "image")
        missing = {"0", "2"}
        p.downloader.ready_path = lambda iid: None if iid in missing else "cache-" + iid
        p.downloader.prefetch.reset_mock()
        await p._on_message("prepare", dict(job, start_index=1, prefetch=barrier,
                                            prepare_id="id", seek_ms=800), {})
        assert _ready(p) == ([] if barrier else [False])
        p.mpv.play_paused.assert_not_called()
        assert {i["item_id"] for c in p.downloader.prefetch.call_args_list
                for i in c.args[0]} == missing
        if barrier:
            missing.clear()
            await asyncio.wait_for(p._barrier_task, 2)
            assert _ready(p) == [True]
            p.mpv.play_paused.assert_called_once_with("cache-1", seek_ms=800)
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["missing", "load", "wrong-file", "unseekable",
                                  "seek", "seeking", "wrong-position", "ok"])
def test_win15_ready_follows_mpv_load_and_seek(player, monkeypatch, fault):
    import mpv_controller as ipc
    from types import SimpleNamespace

    async def scenario():
        p = player()
        job = await _visual(p, "video")
        p.mpv = None if fault == "missing" else ipc.MpvController("unused")
        clock = iter(range(1000))
        monkeypatch.setattr(ipc, "time", SimpleNamespace(
            monotonic=lambda: next(clock), time=lambda: next(clock), sleep=lambda _: None))
        calls = []

        def command(*args, **kwargs):
            calls.append(args)
            if (args[0] == "loadfile" and fault == "load" or
                    args[0] == "seek" and fault == "seek"):
                raise ipc.MpvIPCError("decoder error")
            if args[0] == "get_property":
                return {"seekable": fault != "unseekable", "pause": True,
                        "path": "old" if fault == "wrong-file" else "cache-0",
                        "duration": 12, "seeking": fault == "seeking",
                        "time-pos": 0 if fault == "wrong-position" else 2.5}[args[1]]

        if p.mpv is not None:
            p.mpv._command = command
        await p._on_message("prepare", dict(job, seek_ms=2500), {})
        assert _ready(p) == [fault == "ok"]
        if fault == "ok":
            assert ("seek", 2.5, "absolute", "exact") in calls
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["old-play", "old-prepare", "stopped", "stale-stop",
                                 "parked-stop", "stale-barrier", "reconnect"])
def test_win16_only_active_push_owns_playback(player, case):
    async def scenario():
        p = player()
        old = await _visual(p, "image")
        job = dict(playlist_id="current", push_id="new")
        replacement = dict(job, items=[dict(item_id="new-image", type="image")])
        if case == "parked-stop":
            await p._on_message("prepare", job, {})
            await p._on_message("stop", {}, {})
        await p._on_message("playlist", replacement, {})
        if case == "parked-stop":
            assert _ready(p) == []
        elif case == "stale-stop":
            await p._on_message("play_at", job, {})
            await p._play_task
            await p._on_message("stop", old, {})
            assert p.play_state == "playing"
            p.mpv.stop.assert_not_called()
        elif case in ("stale-barrier", "reconnect"):
            cached = p.downloader.ready_path
            p.downloader.ready_path = lambda _: None
            await p._on_message("prepare", dict(job, prefetch=True), {})
            barrier = p._barrier_task
            if case == "stale-barrier":
                await p._on_message("prepare", dict(job, push_id="other"), {})
            else:
                p.ws = Wire()
            p.downloader.ready_path = cached
            await asyncio.gather(barrier, return_exceptions=True)
            assert _ready(p) == ([True] if case == "stale-barrier" else [])
        else:
            if case == "stopped":
                await p._on_message("stop", {}, {})
            kind = "prepare" if case == "old-prepare" else "play_at"
            await p._on_message(kind, job if case == "stopped" else old, {})
            if p._play_task:
                await p._play_task
            assert p.playlist == replacement and _ready(p) == []
            assert p.state.last_task is None
            p.mpv.show_image.assert_not_called()
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("case", ["stale-play", "stale-stop", "epoch", "reprime",
                                 "failed", "next", "duplicate", "early"])
def test_win17_sync_rotation_within_push(player, case):
    async def scenario():
        p = player()
        job = await _visual(p, "video", "image", loop_mode="one", sync=True)
        old = dict(job, sync_session_id="s1")
        current = dict(job, sync_session_id="s2")
        await p._on_message("prepare", dict(old, prepare_id="prep1"), {})
        if case == "failed":
            p.mpv.play_paused.side_effect = OSError()
        if case == "early":
            p.downloader.ready_path = lambda iid: "video" if iid == "0" else None
        await p._on_message("prepare", dict(current, prepare_id="prep2", prefetch=True), {})
        p.mpv.reset_mock()
        await p._on_message("play_at", old if case == "stale-play" else current, {})
        if p._play_task:
            await p._play_task
        if case in ("stale-play", "failed", "early"):
            p.mpv.set_pause.assert_not_called()
            assert p.state.last_task is None
            return
        assert p.play_state == "playing"
        if case == "epoch":
            assert p._loop_sync["session_id"] == "s2"
        elif case == "reprime":
            p.mpv.play_paused.assert_not_called()
        elif case == "duplicate":
            await p._on_message("play_at", current, {})
            await p._play_task
            p.mpv.set_pause.assert_called_once_with(False)
        elif case == "stale-stop":
            await p._on_message("stop", old, {})
            assert p.play_state == "playing"
        elif case == "next":
            await p._on_message("next", {}, {})
            assert p.index == 1 and p._loop_sync is None
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("mode", ["ws", "wss", "persisted", "yaml"])
def test_win18_explicit_broker_endpoint_and_snapshot(player, monkeypatch, mode):
    from unittest.mock import Mock
    cfg = player().cfg
    args = []
    if mode == "persisted":
        C.PersistentState.load(cfg.state_dir).commit_transport(
            mode="broker", host="wall.invalid", port=9443, use_wss=True)
    elif mode == "yaml":
        cfg.raw["topology"]["auto"] = False
        cfg.raw["broker"].update(host="wall.invalid", wss_port=9443, use_wss=True)
    else:
        args = ["--pair", f"lmw://pair?host=wall.invalid&port=9443&wss={int(mode == 'wss')}"]
    probe = Mock(return_value=None)
    monkeypatch.setattr(M.discovery_probe_mod, "probe_for_broker", probe)
    monkeypatch.setattr(C, "load_config", lambda _: cfg)
    async def inspect(p):
        decision = p._discover_decision()
        probe.assert_not_called()
        client = p._build_transport(decision)
        expected = "ws" if mode == "ws" else "wss"
        assert client.url == f"{expected}://wall.invalid:9443" == p.cfg.broker_url
        assert p._config_snapshot()["transport"] == dict(
            transport_mode="broker", auto_discovery=False, broker_host="wall.invalid",
            broker_port=9443, use_wss=mode != "ws")

    monkeypatch.setattr(M.Player, "run", inspect)
    assert M.main(args) == 0


@pytest.mark.parametrize("case", ["stop", "replace", "reused-id", "offline-tail", "restart"])
def test_win19_restore_only_current_verified_workload(player, case):
    from unittest.mock import Mock

    async def scenario():
        p = player()
        p.ws = Wire()
        p.mpv = Mock()
        p.downloader.prefetch = Mock()
        items = []
        for iid in ("first", "second"):
            data = iid.encode()
            item = dict(item_id=iid, name=iid + ".jpg", type="image", size=len(data),
                        sha256=hashlib.sha256(data).hexdigest())
            p.downloader.local_path(item).write_bytes(data)
            items.append(item)
        job = dict(playlist_id="wall", push_id="original")
        p.state.store_playlist(dict(job, items=items))
        p.state.set_last_task(dict(job, index=0))
        replacement = dict(job, push_id="replacement", items=items[::-1])
        if case == "restart":
            await p._on_message("playlist", dict(job, items=items), {})
            p.downloader.restore_cached(items)
            await p._on_message("play_at", job, {})
            await p._play_task
            await p._on_message("playlist", replacement, {})
            p = player()
            p.mpv = Mock()
            await p._resume_last()
        elif case == "reused-id":
            await p._on_message("playlist", replacement, {})
            await p._on_message("resume_last", {}, {})
        elif case == "offline-tail":
            await p._on_message("resume_last", {}, {})
            await p._on_message("next", {}, {})
            p.mpv.show_image.assert_called_with(str(p.downloader.local_path(items[1])))
            return
        else:
            entered = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()
            restore = p.downloader.restore_cached

            def held_restore(batch):
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(3)
                restore(batch)

            p.downloader.restore_cached = held_restore
            restoring = asyncio.create_task(p._on_message("resume_last", {}, {}))
            try:
                await entered.wait()
                if case == "stop":
                    await p._on_message("stop", {}, {})
                else:
                    await p._on_message("playlist", replacement, {})
            finally:
                release.set()
            await restoring
        p.mpv.show_image.assert_not_called()
        assert p.play_state == "idle" and p._dwell_task is None

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("source", ["eof", "dwell"])
def test_win20_stop_wins_inflight_progression(player, monkeypatch, source):
    async def scenario():
        p = player()
        job = await _visual(p, "video" if source == "eof" else "image", "image")
        timers = _timers(monkeypatch)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = p._mpv

        async def held(fn, *args, **kwargs):
            if fn == "snapshot" or (fn == "show_image" and args == ("cache-1",)):
                entered.set()
                await release.wait()
                return {"eof": True}
            return await original(fn, *args, **kwargs)

        p._mpv = held
        await p._on_message("play_at", job, {})
        await p._play_task
        worker = asyncio.create_task(p.eof_watch_loop()) if source == "eof" else p._dwell_task
        (await timers.get())[1].set()
        await entered.wait()
        await p._on_message("stop", {}, {})
        release.set()
        if source == "eof":
            await timers.get()
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        assert p.play_state == "idle" and p.state.last_task is None
        assert p._dwell_task is None
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("stage", ["waiting", "play_paused", "set_pause", "show_image"])
def test_win21_recovery_follows_successful_start(player, stage):
    async def scenario():
        p = player()
        job = await _visual(p, "image", "image" if stage == "show_image" else "video")
        await p._on_message("play_at", job, {})
        await p._play_task
        saved = dict(p.state.last_task)
        assert saved["index"] == 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def wait_for_start(_):
            entered.set()
            await release.wait()

        if stage == "waiting":
            p._await_local = wait_for_start
        else:
            getattr(p.mpv, stage).side_effect = OSError("no IPC reply")
        await p._on_message("play_at", dict(job, start_index=1), {})
        if stage == "waiting":
            await entered.wait()
            assert p.state.last_task == saved
            release.set()
        await p._play_task
        if stage == "waiting":
            assert p.state.last_task["index"] == 1 and p.play_state == "playing"
        else:
            assert p.state.last_task == saved
            assert p.play_state != "playing" and p._dwell_task is None
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("action", ["next", "prev"])
@pytest.mark.parametrize("identified", [True, False], ids=["session", "legacy"])
def test_win22_navigation_retires_prepared_start(player, action, identified):
    async def scenario():
        p = player()
        job = await _visual(p, "video", "video", loop_mode="all", sync=identified)
        first = {**job, "start_index": 0, "seek_ms": 850}
        if identified:
            first["sync_session_id"] = "A"
        await p._on_message("prepare", first, {})
        assert _ready(p) == [True]
        await p._on_message(action, {}, {})
        p.mpv.loadfile.assert_called_once_with("cache-1", "replace")
        saved = dict(p.state.last_task)
        assert saved["index"] == 1 and saved["seek_ms"] == 0
        p.mpv.reset_mock()

        await p._on_message("play_at", first, {})
        if p._play_task:
            await p._play_task
        assert p.index == 1 and p.play_state == "playing"
        assert C.PersistentState.load(p.cfg.state_dir).last_task == saved
        assert p.mpv.mock_calls == []

        # A fresh handshake for this same push must still work.
        fresh = dict(first, sync_session_id="C")
        await p._on_message("prepare", fresh, {})
        await p._on_message("play_at", fresh, {})
        await p._play_task
        assert p.index == p.state.last_task["index"] == 0
        p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("action", ["pause", "resume", "resume_last", "mode"])
def test_win23_control_retires_prepared_start(player, action):
    async def scenario():
        p = player()
        job = await _visual(p, "video", "video", sync=False)
        await p._on_message("next", {}, {})
        saved = dict(p.state.last_task)
        first = dict(job, start_index=0, sync_session_id="A")
        await p._on_message("prepare", first, {})
        assert _ready(p) == [True]
        if action == "mode":
            await p._on_message("set_runtime_mode", {"mode": "standby"}, {})
            await p._on_message("restore_runtime_mode", {}, {})
        else:
            await p._on_message(action, {}, {})
        p.mpv.reset_mock()
        await p._on_message("play_at", first, {})
        if p._play_task:
            await p._play_task
        assert p.mpv.mock_calls == []
        assert p.state.last_task == saved
        assert p.play_state == ("paused" if action == "pause" else "playing")
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("bad", [{"sync_session_id": "old"}, {}, {"sync_session_id": ""}],
                         ids=["stale", "missing", "empty"])
def test_win24_p2p_only_matching_session_consumes_prime(player, bad):
    async def scenario():
        p = player()
        job = await _visual(p, "video", sync=True, loop_mode="one")
        # P2P prepare carries prepare_id. The coordinator echoes its value
        # as sync_session_id on play_at, even for the very same media/seek.
        for sid in ("old", "new"):
            await p._on_message("prepare", dict(job, prepare_id=sid), {})
        assert _ready(p) == [True, True]
        assert [a[1]["prepare_id"] for a, _ in p.ws.sent if a[0] == "ready"] == ["old", "new"]
        p.mpv.reset_mock()
        await p._on_message("play_at", {**job, **bad}, {})
        if p._play_task:
            await p._play_task
        assert p.mpv.mock_calls == [] and p.state.last_task is None

        current = dict(job, sync_session_id="new")
        await p._on_message("play_at", current, {})
        await p._play_task
        p.mpv.play_paused.assert_not_called()
        p.mpv.set_pause.assert_called_once_with(False)
        assert p._loop_sync["session_id"] == "new"
        assert p.state.last_task["index"] == 0
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("case", ["orphan", "sync-direct", "sync-anonymous", "after-stop",
                                  "downgrade", "empty-id"])
def test_win25_no_session_downgrade(player, case):
    async def scenario():
        p = player()
        job = await _visual(p, "video", sync=case.startswith("sync-"))
        current = dict(job, prepare_id="new", sync_session_id="new")
        if case in ("after-stop", "downgrade"):
            await p._on_message("prepare", current, {})
            assert _ready(p) == [True]
            if case == "after-stop":
                await p._on_message("stop", {}, {})
        if case in ("sync-anonymous", "after-stop", "downgrade"):
            await p._on_message("prepare", job, {})
        invalid = job
        if case == "orphan":
            invalid = dict(job, sync_session_id="old")
        if case == "empty-id":
            invalid = dict(job, sync_session_id="", prepare_id="new")
            await p._on_message("prepare", invalid, {})
        p.mpv.reset_mock()
        await p._on_message("play_at", invalid, {})
        if p._play_task:
            await p._play_task
        assert p.mpv.mock_calls == [] and p.state.last_task is None
        if case == "downgrade":
            await p._on_message("play_at", dict(job, sync_session_id="new"), {})
            await p._play_task
            p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("action", ["next", "prev"])
def test_win28_navigation_rejects_retired_session_stop(player, action):
    async def scenario():
        p = player()
        job = await _visual(p, "video", "video", loop_mode="all", sync=True)
        old = dict(job, sync_session_id="old")
        await p._on_message("prepare", dict(old, prepare_id="old"), {})
        assert _ready(p) == [True]
        await p._on_message(action, {}, {})
        await p._on_message("stop", old, {})
        assert p.play_state == "playing" and p.state.last_task["index"] == 1
        p.mpv.stop.assert_not_called()
        await p._on_message("stop", job, {})
        assert p.play_state == "idle" and p.state.last_task is None
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("stage", ["direct", "cache"])
def test_win29_navigation_cancels_waiting_start(player, monkeypatch, stage):
    async def scenario():
        p = player()
        job = await _visual(p, "video", "video", sync=False)
        first = dict(job, start_index=0)
        timers = _timers(monkeypatch)
        cached = p.downloader.ready_path
        if stage == "cache":
            p.downloader.ready_path = lambda iid: None if iid == "0" else cached(iid)
            await p._on_message("prepare", dict(first, prefetch=True, prepare_id="A"), {})
            waiting = p._barrier_task
        else:
            monkeypatch.setattr(M, "now_ms", lambda: 0)
            await p._on_message("play_at", dict(first, play_at=1000), {})
            waiting = p._play_task
        _, release = await timers.get()
        await p._on_message("next", {}, {})
        monkeypatch.setattr(M, "now_ms", lambda: 1000)
        p.downloader.ready_path = cached
        p.mpv.reset_mock()
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await p._on_message("play_at", first, {})
        if p._play_task is not None and p._play_task is not waiting:
            await p._play_task
        assert p.mpv.mock_calls == [] and _ready(p) == []
        assert p.index == p.state.last_task["index"] == 1
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("bad", [{"prepare_id": "other"}, {"sync_session_id": None},
                                 {"sync_session_id": "new", "prepare_id": "other"}],
                         ids=["unexpected-id", "null", "conflict"])
def test_win30_play_at_rejects_ambiguous_identity(player, bad):
    async def scenario():
        p = player()
        job = await _visual(p, "video", sync=False)
        current = dict(job, sync_session_id="new") if bad.get("sync_session_id") else job
        await p._on_message("prepare", current, {})
        assert _ready(p) == [True]
        p.mpv.reset_mock()
        await p._on_message("play_at", {**job, **bad}, {})
        if p._play_task:
            await p._play_task
        assert p.mpv.mock_calls == [] and p.state.last_task is None
        await p._on_message("play_at", current, {})
        await p._play_task
        p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_broker_welcome_restores_authoritative_group_before_direct_play(player):
    async def scenario():
        p = player()
        p.ws = Wire()
        env = {'from': 'broker', 'to': f'player:{p.device_id}'}
        await p._on_message('welcome', dict(assigned=True, group_id='lobby'), env)
        assert p.state.group_id == p.group_id == 'lobby'
        await p._on_message('welcome', dict(assigned=False, group_id='wrong'), env)
        assert p.group_id == 'lobby'
        job = await _visual(p, 'video', group_id='lobby', sync=False)
        await p._on_message('play_at', dict(job, group_id='lobby', direct=True,
                                            sync_session_id='D'), env)
        await p._play_task
        assert p.play_state == 'playing'
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_independent_barrier_then_direct_uses_fresh_session_only(player):
    async def scenario():
        p = player()
        job = await _visual(p, 'video', 'video', sync=False)
        env = {'from': 'broker', 'to': f'player:{p.device_id}'}
        start = dict(job, group_id=p.group_id, sync_session_id='B', play_at=1)
        await p._on_message('prepare', dict(start, prepare_id='B', prefetch=True), env)
        assert _ready(p) == [True]
        await p._on_message('play_at', start, env)
        await p._play_task
        assert p.index == 0 and p.play_state == 'playing'
        p.mpv.reset_mock()
        direct = dict(start, direct=True, start_index=1)
        await p._on_message('play_at', direct, env)
        assert p.index == 0 and not p.mpv.mock_calls
        fresh = dict(direct, sync_session_id='D')
        await p._on_message('play_at', fresh, env)
        await p._play_task
        assert p.index == 1 and p.play_state == 'playing'
        await p._on_message('play_at', fresh, env)
        await p._play_task
        p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_independent_barrier_ignores_resume_before_play_at(player):
    async def scenario():
        p = player()
        job = await _visual(p, 'video', sync=False)
        start = dict(job, group_id=p.group_id, sync_session_id='B', play_at=1)
        await p._on_message('prepare', dict(start, prepare_id='B', prefetch=True), {})
        assert _ready(p) == [True]
        p.mpv.reset_mock()
        await p._on_message('resume', {'group_id': p.group_id}, {})
        p.mpv.set_pause.assert_not_called()
        await p._on_message('play_at', start, {})
        await p._play_task
        assert p.play_state == 'playing'
        p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_independent_broker_direct_start_once(player):
    async def scenario():
        p = player()
        job = await _visual(p, 'video', sync=False)
        direct = dict(job, group_id=p.group_id, direct=True, sync_session_id='D1', play_at=1)
        env = {'from': 'broker', 'to': f'player:{p.device_id}'}
        await p._on_message('play_at', direct, env)
        assert p._play_task is not None
        await p._play_task
        assert p.play_state == 'playing' and p.state.last_task['index'] == 0
        await p._on_message('play_at', direct, env)
        await p._play_task
        p.mpv.set_pause.assert_called_once_with(False)
        await p._on_message('stop', {}, {})
        await p._on_message('play_at', dict(direct, sync_session_id='D2'), env)
        assert p.play_state == 'idle' and p.state.last_task is None
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize('case', ['group', 'owner', 'sync', 'missing-id', 'prepared', 'navigate'])
def test_direct_start_cannot_bypass_current_scope(player, case):
    async def scenario():
        p = player()
        job = await _visual(p, 'video', 'video', sync=case == 'sync')
        direct = dict(job, group_id=p.group_id, direct=True, sync_session_id='D1', play_at=1)
        if case == 'group':
            direct['group_id'] = 'other'
        if case == 'owner':
            p.ws = Wire()
        if case == 'missing-id':
            del direct['sync_session_id']
        if case == 'prepared':
            await p._on_message('prepare', dict(job, prepare_id='D1', sync_session_id='D1'), {})
        if case == 'navigate':
            await p._on_message('next', {}, {})
        p.mpv.reset_mock()
        await p._on_message('play_at', direct, {'from':'broker', 'to':f'player:{p.device_id}'})
        if p._play_task:
            await p._play_task
        assert not p.mpv.mock_calls
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize('action', ['reconnect', 'p2p', 'assign', 'configure'])
def test_new_link_or_group_retires_primed_video(player, action):
    async def scenario():
        p = player()
        job = await _visual(p, 'video', sync=False)
        current = dict(job, sync_session_id='S')
        await p._on_message('prepare', dict(current, prepare_id='S'), {})
        assert _ready(p) == [True]
        if action == 'reconnect':
            await p._on_connect()
        elif action == 'p2p':
            await p._on_p2p_connect()
        else:
            cmd = 'assign_group' if action == 'assign' else 'configure_device'
            await p._on_message(cmd, dict(device_id=p.device_id, group_id='other'), {})
            assert p.group_id == 'other'
        p.mpv.reset_mock()
        await p._on_message('play_at', current, {})
        if p._play_task:
            await p._play_task
        assert not p.mpv.mock_calls and p.state.last_task is None
        fresh = dict(job, sync_session_id='new')
        await p._on_message('prepare', dict(fresh, prepare_id='new'), {})
        await p._on_message('play_at', fresh, {})
        await p._play_task
        p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_cache_barrier_echoes_both_session_ids_when_sync_is_off(player):
    async def scenario():
        p = player()
        job = await _visual(p, 'video', sync=False)
        await p._on_message('prepare', dict(job, prefetch=True, prepare_id='S', sync_session_id='S'), {})
        reply, = [a[1] for a, _ in p.ws.sent if a[0] == 'ready']
        assert reply['ready'] and reply['prepare_id'] == reply.get('sync_session_id') == 'S'
        await p._on_message('play_at', dict(job, sync_session_id='S'), {})
        await p._play_task
        p.mpv.set_pause.assert_called_once_with(False)
    asyncio.run(asyncio.wait_for(scenario(), 3))


async def _music(p):
    from unittest.mock import Mock
    p.ws = Wire()
    p.mpv = Mock()
    p.downloader.prefetch = Mock()
    items = [dict(item_id=i, type="audio", name=i, url=f"https://media.invalid/{i}.mp3")
             for i in ("a", "b", "c")]
    await p._on_message("music_playlist", dict(playlist_id="music", revision=1,
                                                shuffle=False, items=items), {})
    await p._on_message("set_runtime_mode", {"mode": "music"}, {})
    await p._on_message("next", {}, {})
    assert p.music_queue.current == "b" and p.music_queue.history_depth == 1
    assert p.play_state == "playing"


@pytest.mark.parametrize("case", ["eof", "load-failed", "stop-then-next"])
def test_win26_stop_retires_music_snapshot(player, monkeypatch, case):
    from unittest.mock import AsyncMock

    async def scenario():
        p = player()
        await _music(p)
        generation = p.mode_generation
        timers = _timers(monkeypatch)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = p._mpv

        async def held(fn, *args, **kwargs):
            if fn == "snapshot":
                entered.set()
                await release.wait()
                return {"eof": True, "duration_ms": 0 if case == "load-failed" else 5000}
            return await original(fn, *args, **kwargs)

        p._mpv = held
        worker = asyncio.create_task(p.eof_watch_loop())
        try:
            (await timers.get())[1].set()
            await entered.wait()
            await p._on_message("stop", {}, {})
            assert p.play_state == "idle" and p.music_queue.current == "b"
            assert p.music_queue.history_depth == 1
            if case == "stop-then-next":
                await p._on_message("next", {}, {})
                assert p.music_queue.current == "c"
            p.mpv.reset_mock()
            advance = AsyncMock(wraps=p._advance)
            monkeypatch.setattr(p, "_advance", advance)
            release.set()
            await timers.get()  # snapshot processed and watch loop polling again
            advance.assert_not_awaited()
            assert p.mpv.mock_calls == [] and not p.music_failures
            assert p.mode_generation > generation
            assert p.state.music_playlist == p.music_playlist
            if case == "stop-then-next":
                assert p.play_state == "playing" and p.music_queue.current == "c"
            else:
                assert p.play_state == "idle" and p.music_queue.current == "b"
                assert p.music_queue.history_depth == 1
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("stage", ["loadfile", "set_loop_file"])
def test_win27_stop_retires_music_eof_load(player, monkeypatch, stage):
    async def scenario():
        p = player()
        await _music(p)
        timers = _timers(monkeypatch)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = p._mpv

        async def held(fn, *args, **kwargs):
            if fn == "snapshot":
                return {"eof": True, "duration_ms": 5000}
            result = await original(fn, *args, **kwargs)
            if fn == stage:
                entered.set()
                await release.wait()
            return result

        p._mpv = held
        worker = asyncio.create_task(p.eof_watch_loop())
        try:
            (await timers.get())[1].set()
            await entered.wait()
            assert p.music_queue.current == "c"
            await p._on_message("stop", {}, {})
            p.mpv.reset_mock()
            release.set()
            await timers.get()
            assert p.mpv.mock_calls == []
            assert p.play_state == "idle" and p.music_queue.current == "c"
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    asyncio.run(asyncio.wait_for(scenario(), 3))
