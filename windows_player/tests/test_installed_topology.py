"""Exercise real Windows player startup decisions without LAN or device IO."""
import asyncio
import json
from pathlib import Path
import socket
import sys

import pytest

import config
import cohost
import discovery_probe
import main
import topology


def test_cohost_module_isolation(tmp_path):
    import clock, discovery, envelope, pairing
    before = sys.path[:]
    b = cohost._load_broker_module()
    assert sys.path == before
    assert b.envelope is not envelope and b.clock is not clock
    assert b.discovery_mod is not discovery and b.pairing is not pairing
    assert b.discovery_mod.envelope is b.pairing.envelope is b.envelope
    assert b.registry_mod.validation is b.envelope.validation is b.validation
    assert sys.modules['envelope'] is envelope
    cfg = cohost.build_broker_config('', auth_mode='open', base=b.DEFAULTS)
    cfg.update(state_path=str(tmp_path / 'broker.json'))
    assert b.Hub(cfg).topology == 'cohosted'


def test_p2p_hint_does_not_advertise_broker():
    def announce(mode, port):
        peer = main.DiscoveryResponder(psk='', device_id='screen', device_name='screen',
            ip='127.0.0.1', broker_hint=f'127.0.0.1:{port}', topology=mode)
        return json.loads(peer._make_announce())
    p2p = announce('p2p', 9900)
    assert discovery_probe.parse_announce(p2p) is None
    assert topology.decide_topology(discovery_probe.pick_broker([p2p])).role == topology.ROLE_P2P_SERVER
    assert discovery_probe.pick_broker([p2p, announce('cohosted', 9901)]).port == 9901
    assert topology.decide_topology(topology.BrokerFound('127.0.0.1', 9900, topology='p2p')).role == topology.ROLE_P2P_SERVER


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'player.exe'))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'Profile Data'))
    monkeypatch.delenv('LMW_CONFIG', raising=False)
    monkeypatch.setattr(config, 'detect_ip', lambda *_: '127.0.0.1')
    return tmp_path / 'Profile Data' / 'LAN Media Wall Player'


def test_first_boot_uses_profile_and_retains_identity(installed, tmp_path):
    cfg = config.load_config()
    p = main.Player(cfg)
    try:
        assert cfg.state_dir == installed / 'state' and cfg.cache_dir == installed / 'cache'
        assert p.state.path.is_file() and not (tmp_path / 'state').exists()
        assert config.PersistentState.load(config.load_config().state_dir).device_id == p.device_id
        custom = tmp_path / 'custom.yaml'
        custom.write_text('state_dir: custom-state\ncache_dir: custom-cache\n', encoding='utf-8')
        explicit = config.load_config(str(custom))
        assert (explicit.state_dir, explicit.cache_dir) == (Path('custom-state'), Path('custom-cache'))
    finally:
        p.downloader.stop()


def test_installed_preserves_old_identity(installed, tmp_path, monkeypatch):
    old = config.PersistentState.load(tmp_path / 'state')
    old.set_group_id('prior')
    (tmp_path / 'elsewhere').mkdir()
    monkeypatch.chdir(tmp_path / 'elsewhere')
    chosen = config.PersistentState.load(config.load_config().state_dir)
    assert chosen.device_id == old.device_id and chosen.group_id == 'prior'
    assert old.path.is_file()


def test_cohost_port_and_storage_survive_reconnect(installed, monkeypatch):
    cfg = config.load_config()
    cfg.raw['topology'].update(cohost=True, p2p_listen_port=9760)
    p = main.Player(cfg)
    monkeypatch.setattr(cohost.CohostBroker, 'start', lambda self: True)
    try:
        first = p._build_transport(p._discover_decision())
        broker = p.cohost_broker
        assert first.url == 'ws://127.0.0.1:9760' and broker.cfg['ws_port'] == 9760
        assert Path(broker.cfg['state_path']).parent == cfg.state_dir
        assert Path(broker.cfg['state_path']) != p.state.path
        assert Path(broker.cfg['media_dir']).is_absolute()
        p._build_transport(p._discover_decision())
        assert p.cohost_broker is broker
    finally:
        p.downloader.stop()


def test_p2p_constructor_failure_restores_broker(installed, monkeypatch):
    async def scenario():
        cfg = config.load_config()
        cfg.raw['discovery']['enabled'] = False
        p = main.Player(cfg)
        monkeypatch.setattr(main, 'P2PServer', None)
        async def hold(self):
            await asyncio.Event().wait()
        monkeypatch.setattr(main.BrokerClient, 'run', hold)
        rev = p.state.commit_transport(mode='p2p', host='')
        p._apply_transport_state()
        try:
            await p._rebuild_transport_with_rollback(revision=rev, new_mode='p2p', old_mode='broker',
                old_host='127.0.0.1', old_port=9888, old_wss=False, rollback_timeout_ms=1500)
            assert config.PersistentState.load(cfg.state_dir).transport_mode == 'broker'
            assert p.ws is not None and p.ws.url == 'ws://127.0.0.1:9888'
        finally:
            await p.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize('occupied', [True, False])
def test_p2p_migration_checks_listener(installed, monkeypatch, occupied):
    async def scenario():
        cfg = config.load_config()
        cfg.raw['discovery']['enabled'] = False
        p = main.Player(cfg)
        with socket.socket() as guard:
            guard.bind(('127.0.0.1', 0))
            guard.listen()
            port = guard.getsockname()[1]
            cfg.raw['topology']['p2p_listen_port'] = port
            old = p._build_transport
            builds = []
            def build(decision):
                builds.append(decision.role)
                ws = old(decision)
                if isinstance(ws, main.P2PServer):
                    ws.listen_host = '127.0.0.1'
                else:
                    async def hold():
                        await asyncio.Event().wait()
                    ws.run = hold
                return ws
            monkeypatch.setattr(p, '_build_transport', build)
            p.state.commit_transport(mode='broker', host='127.0.0.1', port=9888, use_wss=False)
            rev = p.state.commit_transport(mode='p2p', host='')
            p._apply_transport_state()
            if not occupied:
                guard.close()
            try:
                await p._rebuild_transport_with_rollback(revision=rev, new_mode='p2p', old_mode='broker',
                    old_host='127.0.0.1', old_port=9888, old_wss=False, rollback_timeout_ms=1500)
                await asyncio.sleep(0)
                if occupied:
                    assert builds == ['p2p_server', 'client']
                    assert p.ws.url == 'ws://127.0.0.1:9888'
                    assert config.PersistentState.load(cfg.state_dir).transport_mode == 'broker'
                else:
                    assert builds == ['p2p_server'] and p.state.transport_mode == 'p2p'
                    assert p.ws._server is not None and not p._ws_task.done()
            finally:
                await p.shutdown()
    asyncio.run(scenario())
