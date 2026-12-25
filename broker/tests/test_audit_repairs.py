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

@pytest.mark.asyncio
async def test_r5_replaced_player_cannot_revive_offline_wall(hub):
    old = await peer(hub, 'player', 'a')
    current = await peer(hub, 'player', 'a')
    await frame(hub, current, 'update_status', {'state': 'installed'})
    await hub._cleanup(current)
    await frame(hub, old, 'update_status', {'state': 'downloading'})
    wall = hub.build_wall_payload()['devices'][0]
    assert (wall['online'], wall['update_state']) == (False, 'installed')


@pytest.mark.asyncio
async def test_r5_replaced_controller_cannot_stop_new_session(hub):
    player = await peer(hub, 'player', 'a')
    old = await peer(hub, 'controller', 'c')
    current = await peer(hub, 'controller', 'c')
    await frame(hub, old, 'stop', {}, 'all')
    assert not messages(player, 'stop')
    await frame(hub, current, 'stop', {}, 'all')
    assert len(messages(player, 'stop')) == 1


@pytest.mark.asyncio
async def test_r5_replace_between_thumb_meta_and_binary(hub):
    old = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, old, 'thumb_meta', {'bytes': 3})
    await peer(hub, 'player', 'a')
    await hub._handle_binary(old, b'jpg')
    assert not messages(ctl, 'thumb_meta')


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['next', 'prev'])
async def test_r5_skip_retires_only_target_at_prefetch_barrier(hub, command):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    sid = await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl',
                      push_id='job', prefetch=True), 'group:g')
    ready = dict(ready=True, playlist_id='pl', prepare_id=sid, push_id='job')
    await frame(hub, a, 'ready', ready)
    await frame(hub, ctl, command, {'device_id': 'a'}, 'player:a')
    assert messages(a, command) and not messages(b, command)
    await frame(hub, b, 'ready', ready)
    assert len(messages(b, 'play_at')) == 1
    assert not messages(a, 'play_at')


@pytest.mark.asyncio
async def test_r5_cancel_inflight_upload_releases_partial_file(tmp_path):
    server = media_server.MediaServer(str(tmp_path))
    reader = GatedReader(b'body')
    sha = hashlib.sha256(b'body').hexdigest()
    task = asyncio.create_task(server._handle_put(
        reader, Writer(), {'content-length': '4'}, str(tmp_path / sha), sha, ''))
    await asyncio.wait_for(reader.entered.wait(), timeout=2)
    assert list(tmp_path.glob('*.part'))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.iterdir())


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

@pytest.mark.asyncio
async def test_B08_stop_cancels_pending_prepare(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    prepare_id = await frame(
        hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'), 'group:g')

    await frame(hub, ctl, 'stop', dict(group_id='g'), 'group:g')
    await frame(hub, a, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))
    await frame(hub, b, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))

    assert hub.sync.get(prepare_id) is None
    assert not messages(a, 'play_at')
    assert not messages(b, 'play_at')

@pytest.mark.asyncio
async def test_B08_reconnect_cancels_old_prepare_generation(hub):
    old_a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    prepare_id = await frame(
        hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'), 'group:g')

    new_a = await peer(hub, 'player', 'a')
    await frame(hub, old_a, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))
    await frame(hub, new_a, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))
    await frame(hub, b, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))

    assert hub.sync.get(prepare_id) is None
    assert hub.players['a'] is new_a
    assert not messages(new_a, 'play_at')
    assert len(messages(b, 'play_at')) == 1

    fresh = await frame(hub, ctl, 'prepare', dict(group_id='g', device_id='a', playlist_id='pl'))
    await frame(hub, old_a, 'ready', dict(playlist_id='pl'))
    assert not messages(new_a, 'play_at')
    await hub._cleanup(old_a)
    await frame(hub, new_a, 'ready', dict(playlist_id='pl'))
    assert messages(new_a, 'play_at')[0]['payload']['sync_session_id'] == fresh

@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['stop', 'disconnect', 'delete_group', 'standby'])
async def test_B08_timeout_does_not_reuse_invalidated_ready(hub, change):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    await peer(hub, 'player', 'waiting')
    ctl = await peer(hub, 'controller', 'c')
    hub.sync.timeout_ms = 0
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'))
    for player in (a, b):
        await frame(hub, player, 'ready', dict(playlist_id='pl'))
    if change == 'stop':
        await frame(hub, ctl, 'stop', dict(device_id='a'))
    elif change == 'disconnect':
        await hub._cleanup(a)
        a = await peer(hub, 'player', 'a')
    elif change == 'delete_group':
        await frame(hub, ctl, 'delete_group', dict(group_id='g'))
    else:
        await frame(hub, a, 'status', dict(runtime_mode='standby'))
    await hub.check_sync_timeouts()
    assert not messages(a, 'play_at')
    assert len(messages(b, 'play_at')) == (0 if change == 'delete_group' else 1)

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['prepare', 'play_at'])
async def test_B08_stop_during_fanout_suppresses_later_send(hub, kind):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    other = await peer(hub, 'controller', 'other')
    send = a.ws.send

    async def interrupt(data):
        if json.loads(data)['type'] == kind:
            await frame(hub, other, 'stop', {}, 'player:b')
        await send(data)

    a.ws.send = interrupt
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'))
    for player in (a, b):
        await frame(hub, player, 'ready', dict(playlist_id='pl'))
    assert messages(b, 'stop')
    assert not messages(b, kind)
    assert not messages(b, 'play_at')
    assert len(messages(a, 'play_at')) == 1

@pytest.mark.asyncio
async def test_B08_ready_sibling_starts_when_last_waiter_stops(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl', prefetch=True))
    await frame(hub, b, 'ready', dict(playlist_id='pl'))
    assert not messages(b, 'play_at')
    await frame(hub, ctl, 'stop', {}, 'player:a')
    await hub.check_sync_timeouts()  # Next timer tick, well before the long barrier.
    assert len(messages(b, 'play_at')) == 1
    assert not messages(a, 'play_at')

@pytest.mark.asyncio
@pytest.mark.parametrize('finish', ['all', 'timeout', 'none', 'stop'])
async def test_independent_group_cache_barrier(hub, finish):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    job = dict(group_id='g', playlist_id='pl', push_id='push')
    await frame(hub, ctl, 'playlist', dict(job, sync=False, items=[{'item_id':'one'}]), 'group:g')
    sid = await frame(hub, ctl, 'prepare', dict(job, prefetch=True), 'group:g')
    for member in (a, b):
        assert not messages(member, 'play_at')
        prep, = messages(member, 'prepare')
        assert prep['payload']['prefetch'] is True
        assert prep['payload']['prepare_id'] == prep['payload']['sync_session_id'] == sid
    session = hub.sync.get(sid)
    assert session.timeout_ms == hub.cfg['prefetch_barrier_timeout_ms']
    ready = dict(job, prepare_id=sid, sync_session_id=sid, ready=True)
    if finish != 'none':
        await frame(hub, a, 'ready', ready)
    await frame(hub, b, 'ready', dict(ready, ready=False))
    assert all(not messages(m, 'play_at') for m in (a, b))
    if finish == 'stop':
        await frame(hub, ctl, 'stop', {}, 'group:g')
    if finish in ('timeout', 'none'):
        session.created_ms -= session.timeout_ms + 1
        await hub.check_sync_timeouts()
    await frame(hub, b, 'ready', ready)
    assert hub.sync.get(sid) is None
    for member in (a, b):
        starts = messages(member, 'play_at')
        if finish == 'all' or (member is a and finish == 'timeout'):
            start, = starts
            assert start['payload']['sync_session_id'] == sid
            assert not start['payload'].get('direct')
        else:
            assert not starts
    if finish == 'all':
        assert messages(a, 'play_at')[0]['payload'] == messages(b, 'play_at')[0]['payload']


@pytest.mark.asyncio
async def test_independent_group_direct_start_is_explicit(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    job = dict(group_id='g', playlist_id='pl', push_id='push')
    await frame(hub, ctl, 'playlist', dict(job, sync=False, items=[{'item_id':'one'}]), 'group:g')
    sid = await frame(hub, ctl, 'prepare', job, 'group:g')
    assert not messages(a, 'prepare') and hub.sync.get(sid) is None
    start, = messages(a, 'play_at')
    assert start['payload']['sync_session_id'] == sid
    assert start['payload']['direct'] is True


@pytest.mark.asyncio
async def test_B08_immediate_start_replaces_pending_barrier(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='old'))
    await frame(hub, a, 'ready', dict(playlist_id='old'))
    await frame(hub, ctl, 'update_group', dict(group_id='g', sync=False))
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='now'))
    await frame(hub, b, 'ready', dict(playlist_id='old'))
    for player in (a, b):
        assert [m['payload']['playlist_id'] for m in messages(player, 'play_at')] == ['now']

@pytest.mark.asyncio
async def test_B08_group_change_cancels_only_moved_player_from_prepare(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    prepare_id = await frame(
        hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'), 'group:g')
    await frame(hub, a, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))

    await frame(hub, ctl, 'assign_group', dict(device_id='a', group_id='other'))
    await frame(hub, b, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))

    assert hub.reg.get('a').group_id == 'other'
    assert not messages(a, 'play_at')
    assert len(messages(b, 'play_at')) == 1

@pytest.mark.asyncio
async def test_B08_matching_playlist_unparks_pending_prepare(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    job = dict(group_id='g', playlist_id='pl', push_id='same-push')
    sid = await frame(hub, ctl, 'prepare', job, 'player:a')
    await frame(hub, ctl, 'playlist', dict(job, items=[{'item_id': 'one'}]), 'player:a')
    await frame(hub, a, 'ready', dict(job, ready=True))
    assert [m['payload']['sync_session_id'] for m in messages(a, 'play_at')] == [sid]

@pytest.mark.asyncio
async def test_B08_single_player_replace_preserves_other_group_members(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    prepare_id = await frame(
        hub, ctl, 'prepare', dict(group_id='g', playlist_id='old'), 'group:g')

    await frame(hub, ctl, 'playlist', {
        'group_id': 'g', 'playlist_id': 'new', 'mode': 'replace', 'items': []
    }, 'player:a')
    await frame(hub, b, 'ready', dict(playlist_id='old', prepare_id=prepare_id))

    assert hub.sync.get(prepare_id) is None
    assert not messages(a, 'play_at')
    assert len(messages(b, 'play_at')) == 1
    assert hub.reg.groups_snapshot()[0]['playlist_id'] is None

@pytest.mark.asyncio
async def test_B09_conflicting_config_does_not_persist_unapplied_fields(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    dev = hub.reg.get('a')
    original_name, original_group = dev.device_name, dev.group_id

    await frame(hub, ctl, 'configure_device', {
        'request_id': 'conflict', 'device_id': 'a', 'base_revision': 7,
        'device_name': 'Unapplied name', 'group_id': 'other',
    }, 'player:a')
    await frame(hub, a, 'config_patch_result', {
        'request_id': 'conflict', 'device_id': 'a', 'ok': False,
        'conflict': True, 'revision': 8, 'applied': {},
    })

    assert dev.device_name == original_name
    assert dev.group_id == original_group
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None
    assert (saved.device_name, saved.group_id) == (original_name, original_group)
    assert messages(ctl, 'config_patch_result')[0]['payload']['conflict'] is True

@pytest.mark.asyncio
async def test_B09_partial_config_commits_only_confirmed_fields(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'configure_device', dict(
        request_id='patch', device_id='a', group_id='other', device_name=' Name '))
    assert messages(a, 'configure_device')
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None and saved.group_id == 'g'
    await hub._cleanup(ctl)
    await frame(hub, a, 'config_patch_result', dict(
        request_id='patch', ok=False, conflict=False, applied={'device_name': 'Name'},
        rejected=[{'field': 'group_id', 'reason': 'invalid_value'}]))
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None
    assert (saved.device_name, saved.group_id) == ('Name', 'g')

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['transport_configure', 'rotate_device_key'])
async def test_B09_only_safe_patch_can_change_registry(hub, kind):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, kind, dict(request_id='other', device_id='a', group_id='other'))
    assert messages(a, kind)
    await frame(hub, a, 'config_patch_result', dict(
        request_id='other', ok=True, applied={'group_id': 'other'}))
    assert hub.reg.get('a').group_id == 'g'
    assert messages(ctl, 'config_patch_result')

@pytest.mark.asyncio
async def test_B09_late_config_result_cannot_reverse_assign_group(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'configure_device', dict(
        request_id='move', device_id='a', group_id='other'))
    await frame(hub, ctl, 'assign_group', dict(device_id='a', group_id='newer'))
    await frame(hub, a, 'config_patch_result', dict(
        request_id='move', ok=True, applied={'group_id': 'other'}))
    assert hub.reg.get('a').group_id == 'newer'
    assert messages(ctl, 'config_patch_result')

@pytest.mark.asyncio
async def test_B09_older_applied_result_cannot_revert_newer_revision(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    for group in ('first', 'second'):
        await frame(hub, ctl, 'configure_device', dict(
            request_id=group, device_id='a', group_id=group))
    for group, revision in [('second', 2), ('first', 1)]:
        await frame(hub, a, 'config_patch_result', dict(
            request_id=group, ok=True, revision=revision, applied={'group_id': group}))
    assert hub.reg.get('a').group_id == 'second'
    assert len(messages(ctl, 'config_patch_result')) == 2

@pytest.mark.asyncio
async def test_B09_replaced_socket_cannot_consume_config_result(hub):
    old = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    current = await peer(hub, 'player', 'a')
    await frame(hub, ctl, 'configure_device', dict(
        request_id='move', device_id='a', group_id='other'))
    assert messages(current, 'configure_device')
    assert not messages(old, 'configure_device')

    await frame(hub, old, 'config_patch_result', dict(
        request_id='move', ok=False, conflict=True, applied={}))
    assert not messages(ctl, 'config_patch_result')
    assert 'move' in hub._config_req_origin
    assert hub.reg.get('a').group_id == 'g'

    await frame(hub, current, 'config_patch_result', dict(
        request_id='move', ok=True, revision=2, applied={'group_id': 'other'}))
    assert [msg['payload']['ok'] for msg in messages(ctl, 'config_patch_result')] == [True]
    assert 'move' not in hub._config_req_origin
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None and saved.group_id == 'other'

@pytest.mark.asyncio
async def test_B09_legacy_no_id_keeps_registry_update(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'configure_device', dict(device_id='a', group_id='other'))
    assert messages(a, 'configure_device')[0]['payload'] == dict(device_id='a', group_id='other')
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None and saved.group_id == 'other'

@pytest.mark.asyncio
async def test_B09_legacy_safe_patches_do_not_wait_for_a_result(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    patches = [dict(device_id='a', device_name='First', group_id='one', volume=40),
               dict(device_id='a', device_name='Second', group_id='two', muted=False)]
    for patch in patches:
        await frame(hub, ctl, 'configure_device', patch)

    assert [msg['payload'] for msg in messages(a, 'configure_device')] == patches
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None
    assert (saved.device_name, saved.group_id) == ('Second', 'two')
    assert not hub._config_req_origin
    await frame(hub, a, 'config_patch_result', dict(device_id='a', ok=True))
    assert not messages(ctl, 'config_patch_result')

@pytest.mark.asyncio
async def test_B09_no_id_result_cannot_complete_modern_request(hub):
    a = await peer(hub, 'player', 'a')
    ctl = await peer(hub, 'controller', 'c')
    legacy = await peer(hub, 'controller', 'old')
    # Request IDs are opaque strings, including the old internal lookup key.
    request_id = 'legacy-device:a'
    await frame(hub, ctl, 'configure_device', dict(
        device_id='a', request_id=request_id, group_id='unconfirmed'))
    await frame(hub, legacy, 'configure_device', dict(device_id='a', group_id='legacy'))
    await frame(hub, a, 'config_patch_result', dict(ok=True, applied={'group_id': 'legacy'}))
    assert not messages(ctl, 'config_patch_result')
    assert not messages(legacy, 'config_patch_result')

    await frame(hub, a, 'config_patch_result', dict(
        request_id=request_id, ok=False, conflict=True, applied={'group_id': 'unconfirmed'}))
    assert [msg['payload']['request_id'] for msg in messages(ctl, 'config_patch_result')] == [request_id]
    assert not messages(legacy, 'config_patch_result')
    assert hub.reg.get('a').group_id == 'legacy'

@pytest.mark.asyncio
async def test_B09_applied_group_change_retires_old_ready(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'))
    await frame(hub, a, 'ready', dict(playlist_id='pl'))
    await frame(hub, ctl, 'configure_device', dict(
        request_id='move', device_id='a', group_id='other'))
    await frame(hub, a, 'config_patch_result', dict(
        request_id='move', ok=True, applied={'group_id': 'other'}))
    await frame(hub, b, 'ready', dict(playlist_id='pl'))
    saved = registry.Registry(hub.reg.state_path).get('a')
    assert saved is not None and saved.group_id == 'other'
    assert not messages(a, 'play_at')
    assert len(messages(b, 'play_at')) == 1

@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['music', 'standby'])
async def test_B10_prepare_targets_only_visual_members(hub, mode):
    visual = await peer(hub, 'player', 'visual')
    nonvisual = await peer(hub, 'player', 'nonvisual')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, nonvisual, 'status', {
        'device_id': 'nonvisual', 'online': True, 'runtime_mode': mode,
    })
    prepare_id = await frame(
        hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'), 'group:g')

    assert hub.sync.get(prepare_id).expected == {'visual'}
    assert len(messages(visual, 'prepare')) == 1
    assert not messages(nonvisual, 'prepare')
    await frame(hub, visual, 'ready', dict(playlist_id='pl', prepare_id=prepare_id))
    assert len(messages(visual, 'play_at')) == 1
    assert not messages(nonvisual, 'play_at')

@pytest.mark.asyncio
async def test_B10_immediate_and_unicast_skip_nonvisual_players(hub):
    a = await peer(hub, 'player', 'a')
    b = await peer(hub, 'player', 'b')
    ctl = await peer(hub, 'controller', 'c')
    await frame(hub, a, 'status', dict(runtime_mode='music'))
    await frame(hub, ctl, 'update_group', dict(group_id='g', sync=False))
    await frame(hub, ctl, 'prepare', dict(group_id='g', playlist_id='pl'))
    await frame(hub, ctl, 'prepare', dict(group_id='g', device_id='a', playlist_id='single'))
    assert not messages(a, 'play_at')
    assert not messages(a, 'prepare')
    assert len(messages(b, 'play_at')) == 1

@pytest.mark.asyncio
async def test_B11_controller_send_failure_does_not_unregister_player(hub):
    ctl = await peer(hub, 'controller', 'c')
    attempts = []

    async def broken_send(data):
        attempts.append(json.loads(data)['type'])
        raise ConnectionError('synthetic controller send failure')

    ctl.ws.send = broken_send

    class IncomingWS(WS):
        async def __aiter__(self):
            def wire(kind, **payload):
                return envelope.dumps(envelope.build_envelope(
                    kind, payload, 'player:a', 'broker', hub.psk, sign=False))

            yield wire('hello', role='player', device_id='a', group_id='g')
            await frame(hub, ctl, 'set_runtime_mode', dict(
                request_id='mode-1', device_id='a', mode='visual'))
            yield wire('runtime_mode_result', request_id='mode-1', device_id='a',
                       ok=True, runtime_mode='visual')
            yield wire('status', state='playing')
            self.still_online = hub.players['a'].ws is self and hub.reg.get('a').online

    ws = IncomingWS()
    ws.still_online = False
    await hub.handle_connection(ws)
    assert attempts == ['runtime_mode_result']
    assert ws.still_online
    assert hub.reg.get('a').last_status['state'] == 'playing'
    assert not hub.reg.get('a').online  # Normal EOF still cleans up.
