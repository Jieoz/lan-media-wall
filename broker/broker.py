"""Broker entry point: asyncio WebSocket server tying together envelope auth,
registry, routing, clock sync and the three-phase handshake.

Implements the broker-side responsibilities of protocol_spec.md (§2–§10).
Listens WS on 8770; WSS on 8771 when certs/ holds cert+key.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import ssl
import sys
import time
from collections import OrderedDict
from typing import Dict, List, Optional, Set

import websockets

if __package__:  # Embedded with a player that has its own clock, envelope, etc.
    from . import clock, envelope, pairing, router, validation
    from . import discovery as discovery_mod, media_server as media_mod
    from . import registry as registry_mod, sync as sync_mod
else:  # Standalone broker.py and standalone PyInstaller entry point
    import clock
    import discovery as discovery_mod
    import envelope
    import media_server as media_mod
    import pairing
    import registry as registry_mod
    import router
    import sync as sync_mod
    import validation

try:
    import yaml
except ImportError:  # pyyaml optional; env-var config still works.
    yaml = None

log = logging.getLogger("broker")

# ---- defaults (overridable by config.yaml / env) ------------------------
DEFAULTS = {
    "ws_port": 8770,
    "wss_port": 8771,
    "discovery_port": 8772,
    # §20.1 media library (local-upload mode B). 0 disables the HTTP endpoint.
    "media_port": 8773,
    "media_bind_host": "0.0.0.0",
    "media_upload_token": "",
    "media_dir": "media",
    "media_max_bytes": 500 * 1024 * 1024,  # 500 MB (contract §4.9)
    # §21.2 prefetch barrier: how long to wait for all members to cache+ready
    # before starting whoever is ready. Distinct from the short ready_timeout.
    "prefetch_barrier_timeout_ms": 120000,
    "state_path": "state.json",
    "certs_dir": "certs",
    "buffer_ms": sync_mod.DEFAULT_BUFFER_MS,
    "ready_timeout_ms": sync_mod.DEFAULT_READY_TIMEOUT_MS,
    "wall_interval_ms": 1000,
    "time_sync_interval_ms": 30000,
    "auth_fail_limit": 5,
    "auth_cooldown_s": 60,
    # §13 auth_mode: open (default, zero-config) | optional | required.
    "auth_mode": envelope.AUTH_OPEN,
    # §17 key_mode: derived (v1.3 default, leak isolation) | global (v1.2 compat).
    # Only meaningful when signing is active (auth_mode optional/required).
    "key_mode": envelope.KEY_DERIVED,
    # §14 topology this broker advertises: dedicated (default) | cohosted.
    "topology": "dedicated",
    # §14.5: discovery on by default so endpoints can auto-find the broker.
    "enable_discovery": True,
    # How often (ms) the broker self-announces over UDP (§14.5). 0 disables.
    "announce_interval_ms": 5000,
    # LAN IP advertised in announce/pairing. Empty -> auto-detect.
    "advertise_host": "",
}

TOPOLOGIES = ("dedicated", "cohosted")


def normalize_topology(mode) -> str:
    m = str(mode).strip().lower() if mode is not None else "dedicated"
    return m if m in TOPOLOGIES else "dedicated"


def load_config(path: Optional[str] = None) -> dict:
    """Merge defaults <- config.yaml <- env.

    PSK comes from LMW_PSK or config.yaml (env wins). auth_mode comes from
    LMW_AUTH_MODE or config.yaml (env wins). topology from LMW_TOPOLOGY.

    A PSK is **only required in `required` mode** (§13). In `open`/`optional`
    the broker runs with no key (zero-config) — `open` never verifies and
    `optional` simply lets unsigned frames through.
    """
    cfg = dict(DEFAULTS)
    cfg_path = path or os.environ.get("LMW_CONFIG", "config.yaml")
    if yaml is not None and os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                loaded = yaml.safe_load(fh) or {}
            for k, v in loaded.items():
                cfg[k] = v
        except (OSError, ValueError) as exc:
            log.warning("could not read config %s: %s", cfg_path, exc)
    env_psk = os.environ.get("LMW_PSK")
    if env_psk:
        cfg["psk"] = env_psk
    env_mode = os.environ.get("LMW_AUTH_MODE")
    if env_mode:
        cfg["auth_mode"] = env_mode
    env_topo = os.environ.get("LMW_TOPOLOGY")
    if env_topo:
        cfg["topology"] = env_topo
    env_key_mode = os.environ.get("LMW_KEY_MODE")
    if env_key_mode:
        cfg["key_mode"] = env_key_mode
    env_media_bind = os.environ.get("LMW_MEDIA_BIND_HOST")
    if env_media_bind:
        cfg["media_bind_host"] = env_media_bind
    env_media_token = os.environ.get("LMW_MEDIA_UPLOAD_TOKEN")
    if env_media_token:
        cfg["media_upload_token"] = env_media_token
    cfg["auth_mode"] = envelope.normalize_auth_mode(cfg.get("auth_mode"))
    cfg["topology"] = normalize_topology(cfg.get("topology"))
    cfg["key_mode"] = envelope.normalize_key_mode(cfg.get("key_mode"))
    if not cfg.get("psk"):
        cfg["psk"] = ""
        if cfg["auth_mode"] == envelope.AUTH_REQUIRED:
            raise SystemExit(
                "auth_mode=required but no PSK configured. Set LMW_PSK or "
                "'psk:' in config.yaml, or use auth_mode=open/optional.")
    return cfg


class ClientConn:
    """One connected endpoint (player or controller)."""

    def __init__(self, ws, ip: str):
        self.ws = ws
        self.ip = ip
        self.role: Optional[str] = None        # "player" | "controller"
        self.ident: Optional[str] = None       # device_id or controller_id
        self.addr: Optional[str] = None         # "player:<id>" / "controller:<id>"
        self.dedup = envelope.MsgIdCache()
        self.first_msg = True
        self.auth_fails = 0
        # When a thumb_meta arrives, the next binary frame is its payload.
        self.pending_thumb: Optional[dict] = None
        self.sync_session_id: Optional[str] = None
        self.group_epoch = object()
        self.config_revisions: Dict[str, int] = {}
        self._send_lock = asyncio.Lock()

    async def send_env(self, env: dict) -> None:
        async with self._send_lock:
            # A stop, reconnect or newer prepare can win while this send is
            # queued, even after the ready barrier has already been retired.
            if (env['type'] in ('prepare', 'play_at') and
                    env['payload'].get('sync_session_id') != self.sync_session_id):
                return
            await self.ws.send(envelope.dumps(env))

    async def send_raw(self, data) -> None:
        async with self._send_lock:
            await self.ws.send(data)

    async def send_thumb(self, env: dict, jpeg: bytes) -> None:
        """Send thumb_meta + JPEG as one indivisible two-frame pair."""
        async with self._send_lock:
            await self.ws.send(envelope.dumps(env))
            await self.ws.send(jpeg)

    def __repr__(self):
        return f"<ClientConn {self.addr or self.ip}>"


class Hub:
    """Holds live connections and orchestrates message handling."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.psk = cfg.get("psk", "")
        self.auth_mode = envelope.normalize_auth_mode(cfg.get("auth_mode"))
        self.key_mode = envelope.normalize_key_mode(cfg.get("key_mode"))
        self.topology = cfg.get("topology", "dedicated")
        self.reg = registry_mod.Registry(cfg["state_path"])
        self.sync = sync_mod.SyncManager(
            buffer_ms=cfg["buffer_ms"],
            timeout_ms=cfg["ready_timeout_ms"],
        )
        self.players: Dict[str, ClientConn] = {}       # device_id -> conn
        self.controllers: Dict[str, ClientConn] = {}   # controller_id -> conn
        self._wall_dirty = True
        self._cooldowns: Dict[str, float] = {}          # ip -> until epoch s
        # §27/§28 role-security req #6: results are UNICAST to the controller
        # that initiated the request, never broadcast. Bounded FIFO map keyed by
        # request_id -> (controller_id, request_type, allowed device ids). Results
        # are accepted only from the authenticated player that was targeted.
        self._cache_req_origin: "OrderedDict[str, tuple]" = OrderedDict()
        # Runtime mode/music operations use the same role-safe correlation
        # invariant as cache operations, but keep an independent namespace so
        # unrelated request types cannot complete each other.
        self._runtime_req_origin: "OrderedDict[str, tuple]" = OrderedDict()
        # Legacy per-player keys must never collide with a wire request_id.
        self._config_req_origin: "OrderedDict[str | tuple[str, str], tuple]" = OrderedDict()
        self.discovery: Optional[discovery_mod.Discovery] = None
        self.media: Optional[media_mod.MediaServer] = None

    # ---- controller presence (gates thumbnail collection, §6.4) ----------
    def controllers_online(self) -> bool:
        return len(self.controllers) > 0

    # ---- broadcast helpers ----------------------------------------------
    async def broadcast_controllers(self, env: dict) -> None:
        for conn in list(self.controllers.values()):
            try:
                await conn.send_env(env)
            except Exception:
                pass

    async def broadcast_controller_presence(self) -> None:
        count = len(self.controllers)
        env = self.make_env("controller_presence", {
            "present": count > 0,
            "controllers_online": count,
        }, "all")
        for conn in list(self.players.values()):
            try:
                await conn.send_env(env)
            except Exception:
                pass

    async def fanout_players(self, to: str, env: dict) -> int:
        targets = router.resolve_player_targets(to, self.reg, self.players)
        targets = router.dedup_conns(targets)
        sent = 0
        for conn in targets:
            try:
                await conn.send_env(env)
                sent += 1
            except Exception:
                pass
        return sent

    def mark_wall_dirty(self) -> None:
        self._wall_dirty = True

    # ---- wall snapshot (§5.2) -------------------------------------------
    def build_wall_payload(self) -> dict:
        return {
            "server_time": clock.server_time_ms(),
            "groups": self.reg.groups_snapshot(),
            "devices": [d.wall_dict() for d in self.reg.all_devices()],
        }

    def make_env(self, type_: str, payload: dict, to: str) -> dict:
        # §13: sign only when the active auth_mode calls for it; otherwise the
        # frame goes out with sig:"" (structure unchanged, parse still works).
        # §17: when signing, the broker's own frames are from="broker" and are
        # signed with the key for key_mode (derived -> HMAC(PSK,"broker")).
        sign = envelope.should_sign(self.auth_mode, self.psk)
        return envelope.build_envelope(
            type_, payload, "broker", to, self.psk, sign=sign,
            key_mode=self.key_mode)

    def auth_meta(self) -> dict:
        """Fields advertised in welcome + announce so endpoints self-adapt
        (§13 auth_mode authority, §14 topology declaration, §17 key_mode)."""
        return {
            "auth_mode": self.auth_mode,
            "topology": self.topology,
            "key_mode": self.key_mode,
        }

    def broker_hint(self) -> str:
        host = self.cfg.get("advertise_host") or pairing.local_ip()
        return f"{host}:{self.cfg['ws_port']}"

    def build_announce_payload(self) -> dict:
        """UDP announce payload (§7 + §13/§14.5): carries topology, auth_mode,
        broker_hint so endpoints can auto-find and self-adapt to this broker."""
        p = {
            "broker_hint": self.broker_hint(),
            "ws_port": self.cfg["ws_port"],
        }
        p.update(self.auth_meta())
        return p

    # ---- connection lifecycle -------------------------------------------
    def _client_ip(self, ws) -> str:
        try:
            peer = ws.remote_address
            return peer[0] if peer else ""
        except Exception:
            return ""

    async def handle_connection(self, ws) -> None:
        ip = self._client_ip(ws)
        # Reject during cooldown (§3: 5 auth fails -> 60s cooldown).
        until = self._cooldowns.get(ip)
        if until and time.time() < until:
            await ws.close(code=1008, reason="cooldown")
            return
        conn = ClientConn(ws, ip)
        try:
            async for raw in ws:
                t2 = clock.server_time_ms()  # capture receive time ASAP (§8)
                if isinstance(raw, (bytes, bytearray)):
                    await self._handle_binary(conn, bytes(raw))
                    continue
                await self._handle_text(conn, raw, t2)
        except websockets.ConnectionClosed:
            pass
        except Exception as exc:  # one bad connection must not kill broker
            log.warning("connection error from %s: %s", conn.addr or ip, exc)
        finally:
            await self._cleanup(conn)

    def _register_auth_fail(self, conn: ClientConn) -> bool:
        """Return True if the connection should be dropped + cooled down."""
        conn.auth_fails += 1
        if conn.auth_fails >= self.cfg["auth_fail_limit"]:
            self._cooldowns[conn.ip] = time.time() + self.cfg["auth_cooldown_s"]
            return True
        return False

    async def _handle_text(self, conn: ClientConn, raw: str, t2: int) -> None:
        # An old socket can still drain buffered frames after a new hello.
        if conn.role == "player" and self.players.get(conn.ident) is not conn:
            return
        if conn.role == "controller" and self.controllers.get(conn.ident) is not conn:
            return
        try:
            env = envelope.parse(raw)
        except envelope.MalformedEnvelope as exc:
            log.debug("malformed envelope from %s: %s", conn.addr or conn.ip, exc)
            return
        # §13 verification pipeline. The sig gate depends on auth_mode; the
        # ts-window + msg_id dedup checks run in EVERY mode (replay hygiene).
        # §17: in derived key_mode the broker derives the device_key for THIS
        # frame's `from` identity (stateless — it holds the PSK and derives on
        # the fly), so a frame signed for a different identity fails to verify.
        if not envelope.verify_inbound(env, self.psk, self.auth_mode,
                                       self.key_mode):
            # Auth-fail counter + cooldown apply ONLY in `required` (§13).
            if self.auth_mode == envelope.AUTH_REQUIRED:
                if self._register_auth_fail(conn):
                    await conn.ws.close(code=1008, reason="auth")
            return
        if not envelope.check_ts(env["ts"], first=conn.first_msg):
            return
        if conn.addr is not None and env["from"] != conn.addr:
            return
        if conn.dedup.seen(env["msg_id"]):
            return
        conn.first_msg = False
        conn.auth_fails = 0
        await self._dispatch(conn, env, t2)

    async def _cleanup(self, conn: ClientConn) -> None:
        if conn.role == "player" and conn.ident:
            if self.players.get(conn.ident) is conn:
                conn.sync_session_id = None
                self.sync.disconnect(conn.ident)
                self.players.pop(conn.ident, None)
                self.reg.set_offline(conn.ident)
                self.mark_wall_dirty()
        elif conn.role == "controller" and conn.ident:
            if self.controllers.get(conn.ident) is conn:
                self.controllers.pop(conn.ident, None)
                await self.broadcast_controller_presence()

    # ---- dispatch --------------------------------------------------------
    async def _dispatch(self, conn: ClientConn, env: dict, t2: int) -> None:
        mtype = env["type"]
        payload = env["payload"]
        if mtype == "hello":
            await self._on_hello(conn, env)
            return
        # Must say hello before anything else.
        if conn.role is None:
            return
        handler = {
            "status": self._on_status,
            "time_sync": self._on_time_sync,
            "prepare": self._on_prepare,
            "ready": self._on_ready,
            "thumb_meta": self._on_thumb_meta,
            "cache_prefetch": self._on_route_to_players,
            "playlist": self._on_playlist,
            "pause": self._on_route_to_players,
            "resume": self._on_route_to_players,
            "stop": self._on_route_to_players,
            "next": self._on_route_to_players,
            "prev": self._on_route_to_players,
            # §restart-semantics: app-only restart (single player/group); the player
            # dispatches RESTART_APP to its root daemon and preserves device uptime.
            "restart": self._on_route_to_players,
            "set_volume": self._on_route_to_players,
            "set_mute": self._on_route_to_players,
            "set_audio_master": self._on_route_to_players,
            "assign_group": self._on_assign_group,
            "configure_device": self._on_configure_device,
            # §19.3/§19.5 dedicated high-risk config paths: forward the full
            # payload to the target player exactly like configure_device (broker
            # never rewrites its own listen endpoint from player transport fields).
            "transport_configure": self._on_configure_device,
            "rotate_device_key": self._on_configure_device,
            "create_group": self._on_create_group,
            "update_group": self._on_update_group,
            "delete_group": self._on_delete_group,
            "set_schedule": self._on_route_to_players,
            "ota_check": self._on_route_to_players,
            "ota_apply": self._on_route_to_players,
            "reboot": self._on_route_to_players,
            "update_app": self._on_route_to_players,
            "update_status": self._on_update_status,
            "resume_last": self._on_route_to_players,
            # §debug: remote log download + debug snapshot. Controller->player
            # requests fan out to the addressed players; player->controller
            # results relay back to controllers (else broker mode drops them
            # and the controller's pending completer always hits its timeout).
            "debug_snapshot": self._on_route_to_players,
            "download_logs": self._on_route_to_players,
            "diagnostic_status": self._on_relay_to_controllers,
            "download_logs_result": self._on_relay_to_controllers,
            # §19 config patch outcome (safe patch / transport_configure /
            # rotate_device_key) relays player->controllers, else broker mode
            # would drop it and the controller's pending request would time out.
            "config_patch_result": self._on_config_result,
            # §27/§28 cache lifecycle: requests fan controller->player; results
            # unicast player->initiating controller (role-safe, no broadcast).
            "cache_cleanup": self._on_cache_request,
            "cache_inventory": self._on_cache_request,
            "cache_cleanup_result": self._on_cache_result,
            "cache_inventory_result": self._on_cache_result,
            "music_playlist": self._on_runtime_request,
            "set_runtime_mode": self._on_runtime_request,
            "restore_runtime_mode": self._on_runtime_request,
            "music_playlist_result": self._on_runtime_result,
            "runtime_mode_result": self._on_runtime_result,
            "ack": self._on_ack,
            "error": self._on_error,
        }.get(mtype)
        if handler is None:
            log.debug("unknown type %s from %s", mtype, conn.addr)
            return
        if mtype == "time_sync":
            await handler(conn, env, t2)
        else:
            await handler(conn, env)

    async def _on_hello(self, conn: ClientConn, env: dict) -> None:
        # A connection has exactly one registration for its entire lifetime.
        if conn.role is not None:
            return
        p = env["payload"]
        if not validation.metadata(p):
            return
        role = p.get("role")
        ident = p.get("device_id" if role == "player" else "controller_id")
        if role not in ("player", "controller") or not validation.text(ident, empty=False):
            return
        if env.get("from") != f"{role}:{ident}":
            return
        if role == "player":
            device_id = p.get("device_id")
            if not device_id:
                return
            dev = self.reg.register(
                device_id,
                device_name=p.get("device_name", ""),
                platform=p.get("platform", ""),
                app_version=p.get("app_version", ""),
                ip=p.get("ip", "") or conn.ip,
                screen=p.get("screen"),
                capabilities=p.get("capabilities"),
                group_id=p.get("group_id"),
            )
            conn.role = "player"
            conn.ident = device_id
            conn.addr = f"player:{device_id}"
            previous = self.players.get(device_id)
            if previous is not None:
                previous.sync_session_id = None
                previous.pending_thumb = None
                self.sync.disconnect(device_id)
            self.players[device_id] = conn
            welcome = self.make_env("welcome", {
                "assigned": True,
                "server_time": clock.server_time_ms(),
                "v": envelope.PROTOCOL_VERSION,
                "minor": envelope.PROTOCOL_MINOR,
                "group_id": dev.group_id,
                "controllers_online": len(self.controllers),
                **self.auth_meta(),
            }, conn.addr)
            await conn.send_env(welcome)
            self.mark_wall_dirty()
        elif role == "controller":
            controller_id = p.get("controller_id")
            if not controller_id:
                return
            conn.role = "controller"
            conn.ident = controller_id
            conn.addr = f"controller:{controller_id}"
            self.controllers[controller_id] = conn
            welcome = self.make_env("welcome", {
                "assigned": True,
                "server_time": clock.server_time_ms(),
                "v": envelope.PROTOCOL_VERSION,
                "minor": envelope.PROTOCOL_MINOR,
                "snapshot": self.build_wall_payload(),
                **self.auth_meta(),
            }, conn.addr)
            await conn.send_env(welcome)
            await self.broadcast_controller_presence()
        # unknown role: ignore.

    async def _on_status(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "player" or not conn.ident or self.players.get(conn.ident) is not conn:
            return
        self.reg.update_status(conn.ident, env["payload"])
        if not self._visual_member(conn.ident):
            self._cancel_sync({conn.ident})
        self.mark_wall_dirty()

    async def _on_update_status(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "player":
            return
        p = env["payload"]
        device_id = conn.ident
        if not device_id:
            return
        dev = self.reg.get(device_id)
        status = dict(dev.last_status) if dev is not None else {}
        status.update({
            "device_id": device_id,
            "update_state": p.get("state", ""),
            "update_detail": p.get("detail", ""),
            "update_version_code": p.get("version_code"),
            "online": True,
        })
        self.reg.update_status(device_id, status)
        self.mark_wall_dirty()

    async def _on_time_sync(self, conn: ClientConn, env: dict, t2: int) -> None:
        t1 = env["payload"].get("t1")
        if t1 is None:
            return
        # t3 stamped as late as possible, right before building the reply.
        ack_payload = clock.build_time_sync_ack_payload(t1, t2)
        ack = self.make_env("time_sync_ack", ack_payload, conn.addr or "broker")
        await conn.send_env(ack)

    # ---- three-phase handshake (§9) -------------------------------------
    def _visual_member(self, device_id: str) -> bool:
        dev = self.reg.get(device_id)
        # Legacy status has no runtime_mode (§6.3c).
        return (dev is not None and dev.online and
                dev.last_status.get('runtime_mode') not in ('music', 'standby'))

    def _cancel_sync(self, members: Set[str]) -> None:
        self.sync.cancel_members(members)
        for device_id in members:
            player = self.players.get(device_id)
            if player is not None:
                player.sync_session_id = None

    def _cancel_target_sync(self, to: str, playlist: Optional[dict] = None) -> None:
        targets = router.resolve_player_targets(to, self.reg, self.players)
        members = {player.ident for player in targets if player.ident}
        # §6.3b: prepare can arrive before its own nonempty replacement.
        if playlist and playlist.get('items') and playlist.get('push_id'):
            for player in targets:
                session_id = getattr(player, 'sync_session_id', None)
                session = self.sync.get(session_id) if session_id else None
                if (session and session.push_id == playlist['push_id'] and
                        session.group_id == playlist.get('group_id') and
                        session.playlist_id == playlist.get('playlist_id')):
                    members.discard(player.ident)
        self._cancel_sync(members)

    async def _on_prepare(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "controller":
            return
        p = env["payload"]
        group_id = p.get("group_id")
        playlist_id = p.get("playlist_id")
        to = self._player_address(env)
        if not group_id or to is None:
            return
        # §9.4b 单台推送起播：prepare 带 device_id 时，只把这一台纳入 ready 会话、
        # 只给它发 play_at（不牵动整组）。ready 帧靠 dev.group_id 回落到本会话，
        # play_at 只发 sorted(session.ready)=[这一台]。仍复用同一套栅栏/超时机制。
        kind, ident = router.parse_addr(to)
        if kind == "group" and ident != group_id:
            return
        target_device = ident if kind == "player" else p.get("device_id")
        members = {device for device in self.reg.members(group_id, online_only=True)
                   if (not target_device or device == target_device)
                   and device in self.players and self._visual_member(device)}
        if not members:
            return
        for device in members:
            self.players[device].sync_session_id = env['msg_id']
        # group sync mode: default true unless explicitly false in meta.
        meta = next((g for g in self.reg.groups_snapshot()
                     if g["group_id"] == group_id), None)
        # 单台推送等价于"只有这一台的同步组"，强制走 handshake 收 ready 再 play_at。
        sync_flag = True if target_device else (meta["sync"] if meta else True)
        start_index = p.get("start_index", 0)
        seek_ms = p.get("seek_ms", 0)
        push_id = p.get("push_id", "")

        # A cache barrier gates this start even when subsequent playback is
        # independent. Only an ordinary independent start may skip prepare.
        barrier = bool(p.get("prefetch"))
        if not sync_flag and not barrier:
            self.sync.cancel_members(members)
            await self._emit_play_at(group_id, playlist_id, start_index,
                                     seek_ms, clock.server_time_ms(),
                                     list(members), push_id,
                                     sync_session_id=env["msg_id"], direct=True)
            return

        # §21.2 prefetch barrier: when the controller flags this prepare as a
        # cache-gated start (`prefetch:true`), use the long barrier timeout so
        # members have time to finish downloading before we start whoever's
        # ready. Otherwise the short §9 ready timeout applies.
        timeout_ms = (self.cfg.get("prefetch_barrier_timeout_ms")
                      if barrier else None)
        # Fan the prepare out to members and open a ready-collection session.
        session = self.sync.start(
            env["msg_id"], group_id, playlist_id, members, push_id=push_id,
            start_index=start_index, seek_ms=seek_ms, timeout_ms=timeout_ms)
        # §9.4b 单台推送：只 fan 给这一台（player:<id>），不广播整组。
        to = f"player:{target_device}" if target_device else f"group:{group_id}"
        # Session identity is broker-owned and optional for old Players. New
        # Players carry it through every loop-boundary diagnostic so the
        # controller can distinguish a stale timeline after reconnect/restart.
        prepare_payload = dict(p)
        prepare_payload["prepare_id"] = env["msg_id"]
        prepare_payload["sync_session_id"] = env["msg_id"]
        fwd = self.make_env("prepare", prepare_payload, to)
        for device in sorted(members):
            if session.done or device not in session.expected:
                continue
            try:
                await self.players[device].send_env(fwd)
            except Exception:
                pass

    async def _on_ready(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "player":
            return
        p = env["payload"]
        # The authenticated envelope identity, not a player-controlled payload
        # field, owns the source device. This prevents a valid player from
        # claiming another player's registry/group when reporting readiness.
        device_id = conn.ident
        if not device_id or self.players.get(device_id) is not conn:
            return
        dev = self.reg.get(device_id)
        group_id = dev.group_id if dev else None
        if group_id is None:
            return
        if not p.get("ready", True):
            return
        session = self.sync.on_ready(group_id, device_id, payload=p)
        if session is not None:
            play_at = self.sync.complete(session)
            await self._emit_play_at(session.group_id, session.playlist_id,
                                     session.start_index, session.seek_ms,
                                     play_at, sorted(session.ready), session.push_id,
                                     sync_session_id=session.session_id)

    async def _emit_play_at(self, group_id: str, playlist_id, start_index: int,
                            seek_ms: int, play_at: int,
                            targets: List[str], push_id: str = "",
                            sync_session_id: str = "", *, direct: bool = False) -> None:
        payload = {
            "playlist_id": playlist_id,
            "group_id": group_id,
            "start_index": start_index,
            "seek_ms": seek_ms,
            "play_at": play_at,
            "push_id": push_id,
        }
        if sync_session_id:
            payload["sync_session_id"] = sync_session_id
        if direct:
            payload["direct"] = True
        # Empty means zero delivery, never an implicit whole-group start.
        if targets:
            for device_id in targets:
                conn = self.players.get(device_id)
                dev = self.reg.get(device_id)
                if (conn is None or conn.sync_session_id != sync_session_id or
                        dev is None or dev.group_id != group_id or not self._visual_member(device_id)):
                    continue
                env = self.make_env("play_at", payload, f"player:{device_id}")
                try:
                    await conn.send_env(env)
                except Exception:
                    pass


    async def check_sync_timeouts(self) -> None:
        """Start the ready subset at timeout, or earlier if removing a
        participant left all remaining members ready (§9.2).

        Zero-ready is a hard no-op, including sessions nobody prepared.
        """
        for session in self.sync.expired_sessions():
            # Fan-out for an earlier session may have yielded to a ready or stop.
            if session.done or self.sync.get(session.session_id) is not session:
                continue
            ready = session.ready_members()
            play_at = self.sync.complete(session)
            if not ready:
                # Nobody primed. Drop the session; do not invent a group start.
                continue
            await self._emit_play_at(session.group_id, session.playlist_id,
                                     session.start_index, session.seek_ms,
                                     play_at, ready, session.push_id,
                                     sync_session_id=session.session_id)

    def _player_address(self, env: dict) -> Optional[str]:
        """Only the legacy broker entry may derive a bounded payload target."""
        to = env.get("to")
        kind, ident = router.parse_addr(to or "")
        if kind == "all" or (kind in ("player", "group") and ident):
            return to
        if to not in (None, "", "broker"):
            return None
        p = env["payload"]
        for field, prefix in (("device_id", "player"), ("group_id", "group")):
            value = p.get(field)
            if field in p and value is not None and not value:
                return None
            if isinstance(value, str) and value:
                return f"{prefix}:{value}"
        return None

    # ---- media / routing -------------------------------------------------
    async def _on_playlist(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "controller":
            return
        p = env["payload"]
        to = self._player_address(env)
        if to is None:
            return
        kind, ident = router.parse_addr(to)
        group_id = p.get("group_id")
        if kind == 'group' and group_id and ident != group_id:
            return
        if p.get("mode") != "append":
            self._cancel_target_sync(to, p)
        if group_id and kind != 'player':
            self.reg.set_group_meta(
                group_id,
                playlist_id=p.get("playlist_id"),
                sync=p.get("sync"),
            )
            self.mark_wall_dirty()
        fwd = self.make_env("playlist", p, to)
        await self.fanout_players(to, fwd)

    async def _on_route_to_players(self, conn: ClientConn, env: dict) -> None:
        """Generic controller->players fan-out preserving payload (§9.3/§10)."""
        if conn.role != "controller":
            return
        to = self._player_address(env)
        if to is None:
            return
        if env['type'] in ('stop', 'next', 'prev'):
            self._cancel_target_sync(to)
        fwd = self.make_env(env["type"], env["payload"], to)
        await self.fanout_players(to, fwd)

    async def _on_assign_group(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "controller":
            return
        p = env["payload"]
        device_id = p.get("device_id")
        group_id = p.get("group_id")
        if device_id and group_id:
            dev = self.reg.get(device_id)
            if dev and dev.group_id != group_id:
                self._cancel_sync({device_id})
            self.reg.assign_group(device_id, group_id)
            self.mark_wall_dirty()
            # Inform the player of its new group.
            target = self.players.get(device_id)
            if target is not None:
                target.group_epoch = object()
                fwd = self.make_env("assign_group", p, f"player:{device_id}")
                try:
                    await target.send_env(fwd)
                except Exception:
                    pass

    # ---- device config + group management (§18/§19) ---------------------
    def _apply_registry_fields(self, device_id: str, fields: dict) -> None:
        dev = self.reg.get(device_id)
        if dev is None:
            return
        name, group = fields.get('device_name'), fields.get('group_id')
        renamed = bool(name and name != dev.device_name)
        if renamed:
            dev.device_name = name
        if group and group != dev.group_id:
            self._cancel_sync({device_id})
            self.reg.assign_group(device_id, group)
        elif renamed:
            self.reg.save()
        else:
            return
        self.mark_wall_dirty()

    async def _on_configure_device(self, conn: ClientConn, env: dict) -> None:
        """Forward §19 commands intact. Only a safe patch can change registry fields."""
        if conn.role != "controller":
            return
        p = env["payload"]
        device_id = p.get("device_id")
        if not device_id:
            return
        target = self.players.get(device_id)
        request_id = str(p.get("request_id") or "")
        safe_patch = env['type'] == 'configure_device'
        target_identity = target.ident if target is not None else None
        if target is not None and not target_identity:
            return
        if safe_patch and not request_id:
            # Players do not acknowledge legacy safe patches. A reservation
            # would block the next patch indefinitely.
            self._apply_registry_fields(device_id, p)
        elif target_identity:
            # Legacy transport and key commands still return a terminal result.
            # Serialize them per authenticated player, even when routed by alias.
            correlation_key = request_id or ("legacy-device", target_identity)
            fingerprint = json.dumps(
                {"type": env["type"], "payload": p}, sort_keys=True,
                separators=(",", ":"), ensure_ascii=False)
            fields = {k: p[k] for k in ('device_name', 'group_id') if safe_patch and p.get(k)}
            proposed = (conn.ident or "", target_identity, fingerprint, fields,
                        getattr(target, 'group_epoch', None))
            existing = self._config_req_origin.get(correlation_key)
            if existing is not None and existing != proposed:
                return
            self._config_req_origin[correlation_key] = proposed
            self._config_req_origin.move_to_end(correlation_key)
            while len(self._config_req_origin) > self._CONFIG_REQ_ORIGIN_MAX:
                self._config_req_origin.popitem(last=False)
        # Forward full payload to the player, preserving the original type so
        # transport_configure / rotate_device_key reach their dedicated player
        # handlers (registry side-effects above only apply to configure_device
        # name/group fields — the other two carry none).
        if target is not None:
            fwd = self.make_env(env["type"], p, f"player:{device_id}")
            try:
                await target.send_env(fwd)
            except Exception:
                pass

    async def _on_config_result(self, conn: ClientConn, env: dict) -> None:
        """Unicast a config terminal result to its initiating controller."""
        if conn.role != "player" or not conn.ident:
            return
        payload = dict(env["payload"])
        request_id = str(payload.get("request_id") or "")
        correlation_key = request_id or ("legacy-device", conn.ident)
        origin = self._config_req_origin.get(correlation_key)
        if origin is None:
            return
        controller_id, expected_device, _fingerprint, fields, group_epoch = origin
        if conn.ident != expected_device:
            return
        if self.players.get(conn.ident) is not conn:
            return
        self._config_req_origin.pop(correlation_key)
        applied = payload.get('applied')
        if (request_id and fields and not payload.get('conflict') and
                isinstance(applied, dict)):
            # Both players report per-field changes, even on partial rejection.
            # A later explicit assignment wins over an outstanding patch.
            confirmed = {k: applied[k] for k, value in fields.items()
                         if applied.get(k) in (value, value.strip())}
            if group_epoch is not getattr(conn, 'group_epoch', None):
                confirmed.pop('group_id', None)
            revision = payload.get('revision')
            if type(revision) is int:
                for key in list(confirmed):
                    if revision <= conn.config_revisions.get(key, -1):
                        confirmed.pop(key)
                    else:
                        conn.config_revisions[key] = revision
            self._apply_registry_fields(conn.ident, confirmed)
        controller = self.controllers.get(controller_id)
        if controller is None:
            return
        payload["device_id"] = conn.ident
        try:
            await controller.send_env(self.make_env(
                "config_patch_result", payload,
                f"controller:{controller_id}"))
        except Exception:
            return

    async def _on_create_group(self, conn: ClientConn, env: dict) -> None:
        """§18.1: create an empty group (idempotent)."""
        if conn.role != "controller":
            return
        p = env["payload"]
        group_id = p.get("group_id")
        if not group_id:
            return
        self.reg.create_group(group_id, name=p.get("name"), sync=p.get("sync"))
        self.mark_wall_dirty()

    async def _on_update_group(self, conn: ClientConn, env: dict) -> None:
        """§18.2: update an existing group's name/sync."""
        if conn.role != "controller":
            return
        p = env["payload"]
        group_id = p.get("group_id")
        if not group_id:
            return
        if self.reg.update_group(group_id, name=p.get("name"),
                                 sync=p.get("sync")):
            self.mark_wall_dirty()

    async def _on_delete_group(self, conn: ClientConn, env: dict) -> None:
        """§18.3: delete a group; members fall back to reassign_to."""
        if conn.role != "controller":
            return
        p = env["payload"]
        group_id = p.get("group_id")
        if not group_id or group_id == registry_mod.DEFAULT_GROUP:
            return
        reassign_to = p.get("reassign_to") or registry_mod.DEFAULT_GROUP
        reassigned = self.reg.delete_group(group_id, reassign_to=reassign_to)
        self._cancel_sync(set(reassigned))
        for device_id in reassigned:
            if device_id in self.players:
                self.players[device_id].group_epoch = object()
        # Notify each affected player of its new group.
        for device_id in reassigned:
            target = self.players.get(device_id)
            if target is None:
                continue
            fwd = self.make_env(
                "assign_group",
                {"device_id": device_id, "group_id": reassign_to},
                f"player:{device_id}")
            try:
                await target.send_env(fwd)
            except Exception:
                pass
        self.mark_wall_dirty()

    # ---- thumbnails (§6.4) ----------------------------------------------
    async def _on_thumb_meta(self, conn: ClientConn, env: dict) -> None:
        if conn.role != "player":
            return
        # A second metadata frame before the first binary payload is a protocol
        # violation. Clear the slot and drop the following orphan binary rather
        # than pairing it with the wrong metadata.
        if conn.pending_thumb is not None:
            conn.pending_thumb = None
            return
        # Keep meta on the producing connection until its JPEG arrives. Only then
        # forward both frames under each controller connection's one send lock.
        conn.pending_thumb = env

    async def _handle_binary(self, conn: ClientConn, data: bytes) -> None:
        # A binary frame is only meaningful right after a thumb_meta (§6.4).
        if conn.role != "player" or conn.pending_thumb is None:
            return
        pending = conn.pending_thumb
        conn.pending_thumb = None
        payload = dict(pending.get("payload", {}))
        # Connection identity is authoritative; never let a player attach a
        # thumbnail to another device card by spoofing payload.device_id.
        payload["device_id"] = conn.ident or ""
        expected = payload.get("bytes")
        if isinstance(expected, int) and expected > 0 and expected != len(data):
            return
        if self.controllers_online():
            fwd = self.make_env("thumb_meta", payload, "all")
            for c in list(self.controllers.values()):
                try:
                    await c.send_thumb(fwd, data)
                except Exception:
                    pass

    # ---- ack / error (§10) ----------------------------------------------
    async def _on_ack(self, conn: ClientConn, env: dict) -> None:
        # Relay player acks to controllers so UIs can confirm commands.
        if conn.role == "player":
            payload = dict(env["payload"], device_id=conn.ident)
            fwd = self.make_env("ack", payload, "all")
            await self.broadcast_controllers(fwd)

    async def _on_error(self, conn: ClientConn, env: dict) -> None:
        if conn.role == "player":
            payload = dict(env["payload"], device_id=conn.ident)
            fwd = self.make_env("error", payload, "all")
            await self.broadcast_controllers(fwd)

    async def _on_relay_to_controllers(self, conn: ClientConn, env: dict) -> None:
        """§debug: relay a player->controller result (diagnostic_status /
        download_logs_result) to all connected controllers, preserving the
        original type + payload. Without this the broker would drop the reply
        and the controller's pending completer would always hit its timeout."""
        if conn.role != "player":
            return
        payload = dict(env["payload"], device_id=conn.ident)
        fwd = self.make_env(env["type"], payload, "all")
        await self.broadcast_controllers(fwd)

    # ---- §27/§28 cache cleanup / inventory (role-safe, unicast result) ---
    _CACHE_REQ_ORIGIN_MAX = 512  # bounded FIFO (idempotency/correlation req #5)
    _RUNTIME_REQ_ORIGIN_MAX = 512
    _CONFIG_REQ_ORIGIN_MAX = 512

    async def _on_runtime_request(self, conn: ClientConn, env: dict) -> None:
        """Route controller mode/music operations and remember their initiator."""
        if conn.role != "controller":
            return
        payload = env["payload"]
        request_id = str(payload.get("request_id") or "")
        if not request_id:
            return
        to = self._player_address(env)
        if to is None:
            return
        targets = router.dedup_conns(
            router.resolve_player_targets(to, self.reg, self.players))
        target_ids = [c.ident for c in targets if c.ident]
        # Music lists are device-local by contract; all/group fan-out could
        # accidentally overwrite multiple independent terminals.
        if env["type"] == "music_playlist" and len(target_ids) != 1:
            return
        fingerprint = json.dumps(
            {"type": env["type"], "payload": payload}, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False)
        proposed = (conn.ident or "", env["type"], frozenset(target_ids), fingerprint)
        existing = self._runtime_req_origin.get(request_id)
        if not target_ids or (existing is not None and existing != proposed):
            return
        self._runtime_req_origin[request_id] = proposed
        self._runtime_req_origin.move_to_end(request_id)
        while len(self._runtime_req_origin) > self._RUNTIME_REQ_ORIGIN_MAX:
            self._runtime_req_origin.popitem(last=False)
        await self.fanout_players(to, self.make_env(env["type"], payload, to))

    async def _on_runtime_result(self, conn: ClientConn, env: dict) -> None:
        """Unicast a terminal mode/music result to its initiating controller."""
        if conn.role != "player" or not conn.ident:
            return
        payload = env["payload"]
        request_id = str(payload.get("request_id") or "")
        origin = self._runtime_req_origin.get(request_id)
        if origin is None:
            return
        controller_id, request_type, allowed_devices, _fingerprint = origin
        expected_result = ("music_playlist_result" if request_type == "music_playlist"
                           else "runtime_mode_result")
        if env["type"] != expected_result:
            return
        if conn.ident not in allowed_devices or payload.get("device_id") != conn.ident:
            return
        controller = self.controllers.get(controller_id)
        if controller is None:
            return
        fwd = self.make_env(env["type"], payload, f"controller:{controller_id}")
        try:
            await controller.send_env(fwd)
        except Exception:
            # Controller delivery failure must not end the player's read loop.
            return

    @staticmethod
    def _cleanup_fingerprint(payload: dict) -> str:
        # Byte-identical to windows_player.cache_cleanup.operation_fingerprint
        # and Android CacheCleanup.operationFingerprint:
        # - reason: only missing/None falls back to "manual"; explicit "" is kept
        # - item_ids: None/missing → empty sequence (never explode on null)
        target = (f"device:{payload['device_id']}" if payload.get("device_id") else
                  f"group:{payload['group_id']}" if payload.get("group_id") else "all")
        reason = payload.get("reason")
        if reason is None:
            reason = "manual"
        item_ids = payload.get("item_ids") or []
        if not isinstance(item_ids, (list, tuple)):
            item_ids = []
        fields = ["cache_cleanup", target, str(payload.get("mode", "")),
                  "true" if payload.get("dry_run") is True else "false",
                  *item_ids,
                  str(payload.get("expected_push_id") or ""),
                  str(reason)]
        canonical = "".join(
            f"{len(str(value).encode('utf-8'))}:{value}" for value in fields)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _remember_cache_origin(self, request_id: str, controller_id: str,
                               request_type: str, device_ids,
                               operation_fingerprint: str) -> bool:
        if not request_id or not controller_id or not device_ids or not operation_fingerprint:
            return False
        existing = self._cache_req_origin.get(request_id)
        proposed = (controller_id, request_type, frozenset(device_ids),
                    operation_fingerprint)
        if existing is not None and existing != proposed:
            return False
        self._cache_req_origin[request_id] = proposed
        self._cache_req_origin.move_to_end(request_id)
        while len(self._cache_req_origin) > self._CACHE_REQ_ORIGIN_MAX:
            self._cache_req_origin.popitem(last=False)
        return True

    async def _on_cache_request(self, conn: ClientConn, env: dict) -> None:
        """controller->player cache_cleanup / cache_inventory. Records the
        initiating controller so the terminal result can be unicast back to it,
        then fans out to the addressed player(s). Player-forged requests are
        rejected by the role guard."""
        if conn.role != "controller":
            return
        p = env["payload"]
        request_id = p.get("request_id")
        to = self._player_address(env)
        if to is None:
            return
        targets = router.dedup_conns(
            router.resolve_player_targets(to, self.reg, self.players))
        if request_id:
            operation_fingerprint = (self._cleanup_fingerprint(p)
                                     if env["type"] == "cache_cleanup" else
                                     json.dumps(p, sort_keys=True, separators=(",", ":"),
                                                ensure_ascii=False))
            accepted = self._remember_cache_origin(
                str(request_id), conn.ident or "", env["type"],
                [c.ident for c in targets if c.ident], operation_fingerprint)
            if not accepted:
                return
        else:
            return
        fwd = self.make_env(env["type"], p, to)
        await self.fanout_players(to, fwd)

    async def _on_cache_result(self, conn: ClientConn, env: dict) -> None:
        """player->controller cache_cleanup_result / cache_inventory_result.
        UNICAST to the controller that initiated request_id (role-security
        req #6 — direct results only to the initiator, never broadcast).
        Controller-forged results are rejected; a result whose request_id has no
        recorded origin (unknown/expired/late old session) is dropped."""
        if conn.role != "player":
            return
        request_id = env["payload"].get("request_id")
        origin = self._cache_req_origin.get(str(request_id)) \
            if request_id else None
        if origin is None:
            return  # no known initiator → drop, do not broadcast
        controller_id, request_type, allowed_devices, operation_fingerprint = origin
        expected_result = request_type + "_result"
        payload_device = env["payload"].get("device_id")
        if (env["type"] != expected_result or conn.ident not in allowed_devices or
                payload_device != conn.ident or
                (request_type == "cache_cleanup" and
                 env["payload"].get("operation_fingerprint") != operation_fingerprint)):
            return
        target = self.controllers.get(controller_id)
        if target is None:
            return  # initiating controller gone; nothing to deliver
        fwd = self.make_env(env["type"], env["payload"], f"controller:{controller_id}")
        try:
            await target.send_env(fwd)
        except Exception:
            pass

    # ---- background loops ------------------------------------------------
    async def wall_loop(self) -> None:
        interval = self.cfg["wall_interval_ms"] / 1000.0
        while True:
            await asyncio.sleep(interval)
            if self._wall_dirty and self.controllers_online():
                try:
                    env = self.make_env("wall", self.build_wall_payload(), "all")
                    self._wall_dirty = False
                    await self.broadcast_controllers(env)
                except Exception:
                    self._wall_dirty = True
                    log.exception("wall snapshot failed; will retry")

    async def sync_timeout_loop(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            try:
                await self.check_sync_timeouts()
            except Exception as exc:
                log.warning("sync timeout loop error: %s", exc)

    async def announce_loop(self) -> None:
        """Periodically self-announce over UDP so endpoints auto-find this
        broker (§14.5). Disabled when announce_interval_ms <= 0."""
        interval_ms = self.cfg.get("announce_interval_ms", 0)
        if not interval_ms or interval_ms <= 0:
            return
        interval = interval_ms / 1000.0
        while True:
            await asyncio.sleep(interval)
            if self.discovery is None:
                continue
            try:
                env = self.make_env("announce", self.build_announce_payload(),
                                     "all")
                self.discovery.broadcast(env)
            except Exception as exc:
                log.debug("announce broadcast failed: %s", exc)

    def on_discover(self, env: dict, addr) -> None:
        """A discover packet arrived -> unicast our announce back (§7/§14.5)."""
        if self.discovery is None:
            return
        try:
            reply = self.make_env("announce", self.build_announce_payload(),
                                   "all")
            self.discovery.send_to(reply, addr)
        except Exception as exc:
            log.debug("discover reply failed: %s", exc)

    def on_announce(self, env: dict, addr) -> None:
        """UDP announce -> refresh last_ip in the registry (§7)."""
        p = env.get("payload", {})
        device_id = p.get("device_id")
        ip = p.get("ip") or (addr[0] if addr else "")
        if device_id:
            dev = self.reg.get(device_id)
            if dev is not None and ip:
                dev.last_ip = ip
                self.reg.save()


def build_ssl_context(certs_dir: str) -> Optional[ssl.SSLContext]:
    """Return an SSLContext if certs_dir holds cert.pem + key.pem, else None."""
    cert = os.path.join(certs_dir, "cert.pem")
    key = os.path.join(certs_dir, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        return ctx
    return None


async def run(cfg: dict, *, hub: Optional["Hub"] = None,
              ready_event: Optional[asyncio.Event] = None) -> "Hub":
    """Start the broker servers + background loops and run until cancelled.

    Returns the live `Hub` (useful when embedded). When `hub` is provided it is
    used as-is (the caller may inspect it); otherwise one is built from `cfg`.
    `ready_event`, if given, is set once all servers are listening — a cohost
    player process can await it before connecting its local client (§14.2).
    """
    hub = hub or Hub(cfg)
    servers = []

    ws_server = await websockets.serve(
        hub.handle_connection, "0.0.0.0", cfg["ws_port"],
        ping_interval=20, ping_timeout=20, max_size=4 * 1024 * 1024,
    )
    servers.append(ws_server)
    log.info("broker WS listening on :%d (auth_mode=%s key_mode=%s topology=%s)",
             cfg["ws_port"], hub.auth_mode, hub.key_mode, hub.topology)

    ssl_ctx = build_ssl_context(cfg["certs_dir"])
    wss_enabled = ssl_ctx is not None
    if wss_enabled:
        wss_server = await websockets.serve(
            hub.handle_connection, "0.0.0.0", cfg["wss_port"],
            ssl=ssl_ctx, ping_interval=20, ping_timeout=20,
            max_size=4 * 1024 * 1024,
        )
        servers.append(wss_server)
        log.info("broker WSS listening on :%d", cfg["wss_port"])
    else:
        log.info("no certs in %s -> WSS disabled", cfg["certs_dir"])

    # §20.1 media library HTTP endpoint (local-upload mode B). 0 disables.
    media_port = cfg.get("media_port", 0)
    if media_port and media_port > 0:
        hub.media = media_mod.MediaServer(
            cfg.get("media_dir", "media"),
            port=media_port,
            max_bytes=cfg.get("media_max_bytes", media_mod.DEFAULT_MAX_BYTES),
            bind_host=cfg.get("media_bind_host", "0.0.0.0"),
            upload_token=cfg.get("media_upload_token", ""),
        )
        try:
            await hub.media.start()
        except OSError as exc:
            hub.media = None
            log.warning("media library disabled: %s", exc)

    if cfg.get("enable_discovery"):
        hub.discovery = discovery_mod.Discovery(
            hub.psk, hub.on_announce, cfg["discovery_port"],
            auth_mode=hub.auth_mode, on_discover=hub.on_discover,
            key_mode=hub.key_mode)
        try:
            await hub.discovery.start()
            log.info("UDP discovery on :%d", cfg["discovery_port"])
        except OSError as exc:
            hub.discovery = None
            log.warning("discovery disabled: %s", exc)

    tasks = [
        asyncio.create_task(hub.wall_loop()),
        asyncio.create_task(hub.sync_timeout_loop()),
    ]
    if hub.discovery is not None:
        tasks.append(asyncio.create_task(hub.announce_loop()))

    # Emit the pairing block so an operator can scan to onboard endpoints (§15).
    try:
        pairing.print_pairing(cfg, wss=wss_enabled)
    except Exception as exc:  # never let cosmetics break startup
        log.debug("pairing print skipped: %s", exc)

    if ready_event is not None:
        ready_event.set()

    try:
        await asyncio.Future()  # run forever
    finally:
        for t in tasks:
            t.cancel()
        for s in servers:
            s.close()
            await s.wait_closed()
        if hub.discovery:
            hub.discovery.stop()
        if hub.media:
            hub.media.stop()
            await hub.media.wait_closed()
    return hub


async def run_broker(cfg: Optional[dict] = None, *,
                     ready_event: Optional[asyncio.Event] = None) -> "Hub":
    """Embeddable entry point (§14.2 cohosted).

    A player process can `import broker` and `await broker.run_broker(cfg)` to
    launch the broker in-process — no separate machine or CLI needed. When
    `cfg` is None the standard config (defaults <- config.yaml <- env) is used.
    From the wire side this is identical to a dedicated broker; only `topology`
    advertised in welcome/announce differs.
    """
    if cfg is None:
        cfg = load_config()
    return await run(cfg, ready_event=ready_event)


def main(argv=None) -> int:
    logging.basicConfig(
        level=os.environ.get("LMW_LOG", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config()
    try:
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        log.info("shutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
