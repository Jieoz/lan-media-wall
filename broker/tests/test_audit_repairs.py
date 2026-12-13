"""Audit regressions through real text/HTTP handlers; synthetic peers only."""
import asyncio
import json
import hashlib
from pathlib import Path

import pytest
import broker
import envelope
import media_server
import registry

class WS:
    def __init__(self):
        self.sent = []
    async def send(self, data):
        self.sent.append(json.loads(data))
    async def close(self, **kwargs):
        pass

@pytest.fixture
def hub(tmp_path):
    return broker.Hub(dict(broker.DEFAULTS, state_path=str(tmp_path / 'state.json')))

async def frame(hub, conn, kind, payload, to='broker', sender=None):
    env = envelope.build_envelope(kind, payload, sender or conn.addr, to,
                                  hub.psk, key_mode=hub.key_mode,
                                  sign=hub.auth_mode != 'open')
    await hub._handle_text(conn, envelope.dumps(env), envelope.now_ms())
    return env['msg_id']

async def peer(hub, role, ident):
    c = broker.ClientConn(WS(), '127.0.0.1')
    await frame(hub, c, 'hello', dict(role=role, **{role + '_id' if role == 'controller' else 'device_id': ident}, group_id='g'), sender=f'{role}:{ident}')
    return c

def messages(conn, kind):
    return [x for x in conn.ws.sent if x['type'] == kind]

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['stop','playlist','cache_inventory','set_runtime_mode','prepare'])
@pytest.mark.parametrize('to', ['typo:missing','broker','player:','group:'])
async def test_B01_invalid_targets_never_expand(hub, kind, to):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, kind, {'request_id':'r', 'playlist_id':'pl'}, to)
    assert not messages(a, kind)
    assert not messages(a, 'play_at')

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['stop', 'prepare'])
async def test_B01_empty_explicit_device_cannot_fall_back_to_group(hub, kind):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, kind, dict(group_id='g', device_id='', playlist_id='pl'))
    assert not messages(a, kind)
    assert not messages(a, 'play_at')

@pytest.mark.asyncio
async def test_B01_prepare_envelope_group_cannot_expand_to_payload_group(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'), 'group:missing')
    assert not messages(a, 'prepare')
    assert not hub.sync._sessions

@pytest.mark.asyncio
async def test_B01_offline_prepare_never_starts_siblings(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'prepare', dict(group_id='g', device_id='offline', playlist_id='pl'))
    assert not messages(a, 'play_at')

@pytest.mark.asyncio
async def test_B01_explicit_all_and_legacy_target_work(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'stop', {}, 'all')
    await frame(hub, ctl, 'stop', {'device_id':'a'})
    assert len(messages(a, 'stop')) == 2

@pytest.mark.asyncio
async def test_B02_signed_player_cannot_claim_controller(hub):
    hub.auth_mode, hub.key_mode, hub.psk = 'required', 'derived', 'synthetic-audit-key'
    attacker = broker.ClientConn(WS(), '127.0.0.1')
    await frame(hub, attacker, 'hello', dict(role='controller', controller_id='claimed'), sender='player:known')
    assert attacker.role is None
    assert 'claimed' not in hub.controllers

@pytest.mark.asyncio
async def test_B02_registered_connection_cannot_switch_frame_sender(hub):
    hub.auth_mode, hub.key_mode, hub.psk = 'required', 'derived', 'synthetic-audit-key'
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'stop', {}, 'all', sender='player:known')
    assert not messages(a, 'stop')

@pytest.mark.asyncio
async def test_B07_repeat_hello_is_noop_and_cleanup_leaves_no_ghosts(hub):
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'hello', dict(role='controller', controller_id='c'))
    assert len(messages(ctl, 'welcome')) == 1
    await frame(hub, ctl, 'hello', dict(role='controller', controller_id='second'), sender='controller:second')
    await hub._cleanup(ctl)
    assert not hub.controllers

class Writer:
    def __init__(self):
        self.data = bytearray()
    def write(self, data):
        self.data.extend(data)
    async def drain(self):
        pass

class GatedReader:
    def __init__(self, data):
        self.data = data
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
    async def read(self, size):
        self.entered.set()
        await self.release.wait()
        data, self.data = self.data[:size], self.data[size:]
        return data

@pytest.mark.asyncio
@pytest.mark.parametrize('second_body', [b'BBBBBBBB', b'AAAAAAAA'])
async def test_B03_concurrent_uploads_cannot_modify_committed_inode(tmp_path, second_body):
    server = media_server.MediaServer(str(tmp_path))
    good = b'AAAAAAAA'
    sha = hashlib.sha256(good).hexdigest()
    path = str(tmp_path / sha)
    a, b = GatedReader(good), GatedReader(second_body)
    wa, wb = Writer(), Writer()
    tasks = [asyncio.create_task(server._handle_put(r, w, {'content-length':'8'}, path, sha, '')) for r,w in [(a,wa),(b,wb)]]
    await asyncio.gather(a.entered.wait(), b.entered.wait())
    a.release.set()
    await tasks[0]
    assert b'201' in wa.data
    b.release.set()
    await tasks[1]
    get = Writer()
    await server._handle_get(get, {}, path, '', head_only=False)
    assert bytes(get.data).split(b'\r\n\r\n', 1)[1] == good
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == sha
    assert set(tmp_path.iterdir()) == {Path(path)}

@pytest.mark.asyncio
async def test_B03_corrupt_existing_file_is_repaired(tmp_path):
    server = media_server.MediaServer(str(tmp_path))
    sha = hashlib.sha256(b'good').hexdigest()
    path = tmp_path / sha
    path.write_bytes(b'evil')
    r = asyncio.StreamReader()
    r.feed_data(b'good')
    r.feed_eof()
    w = Writer()
    await server._handle_put(r, w, {'content-length':'4'}, str(path), sha, '')
    assert path.read_bytes() == b'good'

@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
async def test_B04_old_ready_never_completes_new_generation(hub, legacy):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    old = await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='old'))
    new = await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='new'))
    payload = dict(playlist_id='old', ready=True)
    if not legacy:
        payload['prepare_id'] = old
    await frame(hub, a, 'ready', payload)
    assert not messages(a, 'play_at')
    assert hub.sync.get(old) is None
    await frame(hub, a, 'ready', dict(playlist_id='new', prepare_id=new))
    assert len(messages(a, 'play_at')) == 1

@pytest.mark.asyncio
async def test_B04_group_and_unicast_keep_independent_member_sessions(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    group = await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='group'))
    single = await frame(hub, ctl, 'prepare', dict(group_id='g', device_id='a', playlist_id='single'))
    await frame(hub, b, 'ready', dict(playlist_id='group', prepare_id=group))
    assert [m['payload']['playlist_id'] for m in messages(b, 'play_at')] == ['group']
    assert not messages(a, 'play_at')
    await frame(hub, a, 'ready', dict(playlist_id='single', prepare_id=single))
    assert [m['payload']['playlist_id'] for m in messages(a, 'play_at')] == ['single']

@pytest.mark.asyncio
async def test_B04_reused_playlist_requires_generation_id(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='same'))
    new = await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='same'))
    await frame(hub, a, 'ready', dict(playlist_id='same'))
    assert not messages(a, 'play_at')
    await frame(hub, a, 'ready', dict(playlist_id='same', prepare_id=new))
    assert len(messages(a, 'play_at')) == 1

@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('group_id', {}), ('device_id', []), ('device_name', {}), ('capabilities', {}), ('screen', []), ('group_id', 'x'*257)])
async def test_B05_bad_hello_cannot_poison_wall(hub, field, value):
    ctl = await peer(hub, 'controller', 'c')
    c = broker.ClientConn(WS(), '127.0.0.1')
    p = dict(role='player', device_id='bad', group_id='g')
    p[field] = value
    await frame(hub, c, 'hello', p, sender='player:bad')
    assert c.role is None
    assert hub.reg.get('bad') is None
    assert hub.build_wall_payload()['devices'] == []
    await frame(hub, ctl, 'create_group', dict(group_id={'bad':'group'}))
    assert hub.build_wall_payload()['groups'] == []

@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('msg_id', []), ('from', {}), ('type', []), ('to', {}), ('ts', True), ('sig', '\u2603')])
async def test_B05_malformed_envelope_is_dropped_not_raised(hub, field, value):
    c = broker.ClientConn(WS(), '127.0.0.1')
    env = envelope.build_envelope('hello', dict(role='player',device_id='bad'), 'player:bad', 'broker', '', sign=False)
    env[field] = value
    await hub._handle_text(c, json.dumps(env), envelope.now_ms())
    assert c.role is None

def test_B05_registry_validates_before_mutation(hub):
    with pytest.raises(ValueError):
        hub.reg.register('bad', group_id={})
    hub.reg.register('good', group_id='g')
    with pytest.raises(ValueError):
        hub.reg.assign_group('good', {'bad':1})
    with pytest.raises(ValueError):
        hub.reg.create_group('bad', name=[])
    assert hub.reg.get('good').group_id == 'g'
    assert hub.reg.get('bad') is None

@pytest.mark.parametrize('data', [[], {'devices':[None, {}, {'device_id':[]}, {'device_id':'bad','group_id':{}}, {'device_id':'good','group_id':'g'}], 'groups':{'bad':[], 'also_bad':{'sync':[]}, 'ok':{'sync':True}}}])
def test_B05_load_isolates_corrupt_records(tmp_path, data):
    path = tmp_path / 'state.json'
    path.write_text(json.dumps(data))
    reg = registry.Registry(str(path))
    snap = reg.groups_snapshot()
    assert all(isinstance(g['group_id'], str) for g in snap)
    if isinstance(data, dict):
        assert [d.device_id for d in reg.all_devices()] == ['good']
        assert {g['group_id'] for g in snap} == {'g','ok'}

@pytest.mark.asyncio
async def test_B05_wall_loop_reports_error_and_retries(hub, monkeypatch, caplog):
    ctl = await peer(hub, 'controller', 'c')
    hub.cfg['wall_interval_ms'] = 1
    original = hub.build_wall_payload
    calls = 0
    def once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError('synthetic snapshot failure')
        return original()
    monkeypatch.setattr(hub, 'build_wall_payload', once)
    task = asyncio.create_task(hub.wall_loop())
    try:
        for _ in range(30):
            if messages(ctl, 'wall') or task.done():
                break
            await asyncio.sleep(.002)
        assert not task.done()
        assert messages(ctl, 'wall')
        assert 'synthetic snapshot failure' in caplog.text
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

@pytest.mark.asyncio
async def test_B06_update_and_diagnostic_status_owned_by_connection(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, a, 'update_status', dict(device_id='b', state='installing'))
    assert 'update_state' not in hub.reg.get('b').last_status
    assert hub.reg.get('a').last_status['device_id'] == 'a'
    for kind in ('diagnostic_status','download_logs_result','ack','error'):
        await frame(hub, a, kind, dict(device_id='b', status='synthetic'))
        assert messages(ctl, kind)[-1]['payload']['device_id'] == 'a'
