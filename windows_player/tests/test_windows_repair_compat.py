"""Positive/negative protocol compatibility probes for audit repairs."""
import asyncio
import json
import socket
import pytest
import discovery_probe as probe
import downloader as D
import envelope as E
from p2p_server import P2PServer
from .test_windows_repairs import player, Wire


def test_win07_valid_signature_rotates_and_open_controls_work(player):
    async def scenario():
        p=player(psk='trusted-test-key',auth_mode='open'); p.ws=Wire(); rebuilt=[]
        async def rebuild(): rebuilt.append(1)
        p._rebuild_transport=rebuild
        server=P2PServer(psk=p.cfg.psk,device_id=p.device_id,group_id=p.group_id,clock=p.clock,auth_state=p.auth,on_message=p._on_message)
        env=E.build_envelope(p.cfg.psk,'rotate_device_key','controller:test','all',{'device_id':p.device_id,'psk':'next-test-key'})
        await server._handle_text(json.dumps(env)); await asyncio.sleep(0)
        assert p.state.psk_override=='next-test-key' and rebuilt==[1]
        env=E.build_envelope('','set_volume','controller:test','all',{'volume':17},sign_frame=False)
        await server._handle_text(json.dumps(env))
        assert p.volume==17
    asyncio.run(scenario())


def test_win06_discovery_authenticates_announces(monkeypatch):
    packets=[E.build_envelope('','announce','broker','all',{'broker_hint':'bad.invalid:8770','auth_mode':'open'},sign_frame=False),
             E.build_envelope('test-key','announce','broker','all',{'broker_hint':'good.invalid:8770','auth_mode':'required'})]
    class Socket:
        def setsockopt(self,*a): pass
        def bind(self,*a): pass
        def settimeout(self,*a): pass
        def sendto(self,*a): pass
        def recvfrom(self,*a):
            if not packets: raise socket.timeout()
            return json.dumps(packets.pop(0)).encode(),('127.0.0.1',8772)
        def close(self): pass
    monkeypatch.setattr(probe.socket,'socket',lambda *a:Socket())
    found=probe.probe_for_broker(psk='test-key',auth_mode='required',device_id='test',timeout_s=.1)
    assert found.host=='good.invalid'


@pytest.mark.parametrize('header',['bytes 0-3/8','bytes 4-99/8','nonsense'])
def test_win10_bad_content_range_never_publishes(tmp_path,monkeypatch,header):
    d=D.Downloader(tmp_path/'cache',max_retry_attempts=0)
    item=dict(item_id='range',name='x.mp4',url='http://unused.invalid',size=8)
    part=d.local_path(item).with_suffix('.mp4.part'); part.write_bytes(b'DATA')
    class Response:
        status_code=206; headers={'Content-Length':'4','Content-Range':header}
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def iter_content(self,*a): yield b'DATA'
    monkeypatch.setattr(D.requests,'get',lambda *a,**kw:Response())
    d._worker(item)
    assert not d.is_ready('range') and not d.local_path(item).exists()
