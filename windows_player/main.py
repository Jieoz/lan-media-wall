"""LAN Media Wall — Windows player entrypoint.

Wires every subsystem into one process:
  config/state → mpv watchdog → WS client → status/thumbnail loops → handlers.

Run:  python main.py --config config.yaml
The PSK is read from env LMW_PSK if set, else from the config file.

This file is the orchestrator: it owns protocol semantics (§4 hello, §5 status,
§6 cache/playlist, §6.4 thumbnails, §8 clock, §9 handshake + controls, §10
resume_last, §11 black-screen safety). Blocking mpv IPC calls are pushed to a
thread executor so the asyncio loop never stalls.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import config as config_mod
import auth as auth_mod
import envelope
import topology as topology_mod
import pairing as pairing_mod
import playlist_ops as playlist_ops
from playback_modes import (MusicPlaylist, MusicQueue, PlaybackMode,
                            PlaybackModeState)
from loop_mode import LoopMode, resolve_loop_mode
import loop_boundary_sync
from clock import ClockSync, now_ms
from downloader import Downloader
from versioning import APP_VERSION
from websocket_client import BrokerClient
import cache_cleanup
import cache_live
import cache_refs

log = logging.getLogger("lmw.main")

# Soft imports for the OS-coupled subsystems so this file imports on CI/Linux.
try:
    from watchdog import MpvWatchdog
except Exception:  # pragma: no cover
    MpvWatchdog = None  # type: ignore
try:
    from thumbnailer import Thumbnailer
except Exception:  # pragma: no cover
    Thumbnailer = None  # type: ignore
try:
    from kiosk_win import KioskGuard
except Exception:  # pragma: no cover
    KioskGuard = None  # type: ignore
try:
    from discovery import DiscoveryResponder
except Exception:  # pragma: no cover
    DiscoveryResponder = None  # type: ignore
# §14 transports — import-guarded (need `websockets`); pure decision logic in
# topology_mod is always available even if these aren't.
try:
    import discovery_probe as discovery_probe_mod
except Exception:  # pragma: no cover
    discovery_probe_mod = None  # type: ignore
try:
    from p2p_server import P2PServer
except Exception:  # pragma: no cover
    P2PServer = None  # type: ignore
try:
    import cohost as cohost_mod
except Exception:  # pragma: no cover
    cohost_mod = None  # type: ignore


VALID_STATES = {"playing", "paused", "idle", "buffering", "downloading"}

# §6.3: default per-image dwell when a playlist item omits duration_ms (kept in
# sync with the Android player's DEFAULT_IMAGE_DWELL_MS).
DEFAULT_IMAGE_DWELL_MS = 5000

# §6.3c eof poll cadence. Video parks on its last frame, so half a second of
# latency is invisible; between two audio tracks the same wait is heard as a
# gap, and the advance itself is cheap (mpv stays alive across loadfile).
VISUAL_EOF_POLL_S = 0.5
MUSIC_EOF_POLL_S = 0.1


@dataclass
class _Preparation:
    owner: Any
    session_id: Optional[str]
    index: int
    seek_ms: int
    path: Optional[str] = None
    controller: Any = None
    consumed: bool = False
    barrier: bool = False


class Player:
    def __init__(self, cfg: config_mod.Config, *, cohost: Optional[bool] = None):
        self.cfg = cfg
        self.state = config_mod.PersistentState.load(cfg.state_dir)
        self._baseline_broker = copy.deepcopy(cfg.raw.get("broker", {}))
        self._baseline_topology_auto = bool(
            cfg.raw.get("topology", {}).get("auto", True))
        # §19: remote broker overrides win over yaml defaults for next dial.
        self._apply_transport_state()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

        # Pairing is an explicit identity migration: dk is bound to this exact
        # player identity. Persist before constructing either transport.
        if cfg.key_mode == 'derived' and cfg.device_key is not None:
            ident = cfg.identity
            if (not ident or not ident.startswith('player:') or
                    not ident[7:] or any(c.isspace() for c in ident)):
                raise ValueError('derived pairing requires player identity')
            if self.state.device_id != ident[7:]:
                self.state.data['device_id'] = ident[7:]
                self.state.save()
        self.device_id = self.state.device_id
        self.device_name = self.state.device_name(
            cfg.get("device", "name"))
        self.group_id = self.state.group_id if self.state.group_id != "default" \
            else (cfg.get("device", "group_id") or "default")
        self.ip = config_mod.detect_ip(cfg.get("broker", "host", default="8.8.8.8"))

        # §13/§17: shared auth state — starts from configured mode + key mode,
        # adopts the coordinator's mode once welcome/announce reveals it. In
        # derived mode a PSK-less end signs with its paired device_key and
        # verifies broker frames via the paired broker_key (§17.4).
        identity = self.cfg.identity or f"player:{self.device_id}"
        broker_key = self.cfg.broker_key
        verify_keys = {"broker": broker_key} if broker_key else None
        self.auth = auth_mod.AuthState(
            cfg.auth_mode, cfg.psk,
            key_mode=cfg.key_mode, identity=identity,
            device_key=cfg.device_key, verify_keys=verify_keys)
        # §14: cohost flag (CLI overrides config).
        self.cohost = bool(cfg.get("topology", "cohost", default=False)
                           if cohost is None else cohost)
        self.cohost_broker = None  # set when we spawn an in-process broker

        self.clock = ClockSync()
        self.downloader = Downloader(
            cfg.cache_dir, on_change=self._on_cache_change)

        # playback state
        self.play_state = "idle"
        self.playlist: Optional[Dict[str, Any]] = None
        self._pending_prepare: Optional[Dict[str, Any]] = None
        self._preparation: Optional[_Preparation] = None
        self._visual_generation = 0
        self._play_at_blocked = False
        self._direct_owner = None
        self._direct_sessions = envelope.ReplayCache()
        self.index = 0
        current_mode = PlaybackMode.parse(self.state.runtime_mode) or PlaybackMode.VISUAL
        previous_mode = (PlaybackMode.parse(self.state.previous_active_mode)
                         or PlaybackMode.VISUAL)
        self.runtime_mode = PlaybackModeState(current_mode, previous_mode)
        self.mode_generation = 0
        self.thumb_session = f"{os.getpid()}-{time.monotonic_ns()}"
        self.music_playlist: Optional[Dict[str, Any]] = self.state.music_playlist
        self.music_queue = MusicQueue()
        # §6.3c restore the ordering the controller last chose; without this a
        # restart would silently fall back to shuffle.
        if self.music_playlist is not None:
            self.music_queue.set_shuffle(
                bool(self.music_playlist.get("shuffle", True)))
        self.music_failures: set[str] = set()
        self.music_play_count = 0
        self.music_started_monotonic = 0.0
        # §19: volume/muted are persisted config preferences — restore across
        # reboots (fall back to the shipped defaults on a fresh device).
        self.volume = self.state.volume if self.state.volume is not None else 80
        self.muted = self.state.muted if self.state.muted is not None else False
        self.audio_master = True
        self._cache_generation_lock = threading.RLock()
        self.controller_present = bool(
            cfg.get("thumbnail", "always_collect", default=False))
        self._errors: List[str] = []

        self._play_task: Optional[asyncio.Task] = None
        self._barrier_task: Optional[asyncio.Task] = None
        self._resume_task: Optional[asyncio.Task] = None
        self._restore_task: Optional[Any] = None
        # §6.3 carousel: pending "hold this image for duration_ms, then advance"
        # timer. Cancelled by any new prepare/play_at/advance/stop.
        self._dwell_task: Optional[asyncio.Task] = None
        self._dwell_deadline: Optional[float] = None
        self._paused_dwell: Optional[float] = None
        # §8.5 boundary_only loop resync (mirrors the Android fleet). mpv keeps
        # its own seamless loop; we sample once per master-clock lap and correct
        # only sustained drift, so a weak box never gets a seek storm. Any
        # command that invalidates the timeline cancels this.
        self._loop_sync_task: Optional[asyncio.Task] = None
        self._loop_sync: Optional[Dict[str, Any]] = None
        self._loop_boundary_count = 0
        self._loop_correction_count = 0
        self._loop_last_drift_ms: Optional[int] = None
        self._loop_last_expected_ms: Optional[int] = None
        self._cache_dirty = asyncio.Event()
        # §19: transport rebuild serializes against overlapping configure_device.
        self._transport_rebuild_lock = asyncio.Lock()
        self._ws_task: Optional[asyncio.Task] = None
        self._transport_generation = 0
        self._active_transport_generation = 0
        self._welcomed_transport_generation = 0

        # OS-coupled subsystems (created in start())
        self.watchdog = None
        self.mpv = None
        self.kiosk = None
        self.thumbnailer = None
        self.discovery = None

        # §14: transport is chosen at run() time from discovery (client vs p2p
        # server). decision/ws are filled by _setup_transport().
        self.decision: Optional[topology_mod.Decision] = None
        self.ws = None  # BrokerClient | P2PServer

    # --- mpv helper: run a blocking IPC call off the event loop -------
    async def _mpv(self, fn, *args, required=False, **kwargs):
        if required:
            return await asyncio.to_thread(getattr(self.mpv, fn), *args, **kwargs)
        if self.mpv is None:
            return None
        return await asyncio.to_thread(self._mpv_sync, fn, *args, **kwargs)

    def _mpv_sync(self, fn, *args, **kwargs):
        try:
            return getattr(self.mpv, fn)(*args, **kwargs)
        except Exception as exc:
            log.debug("mpv.%s failed: %s", fn, exc)
            return None

    # --- §14 transport selection -------------------------------------
    def _apply_transport_state(self) -> None:
        """Rebuild the runtime transport overlay from immutable config baseline."""
        self.cfg.raw["broker"] = copy.deepcopy(self._baseline_broker)
        self.cfg.raw.setdefault("topology", {})["auto"] = self._baseline_topology_auto
        config_mod.apply_state_transport(self.cfg, self.state)
        mode = self.state.data.get("transport_mode")
        if mode in ("auto", "broker", "p2p"):
            self.cfg.raw.setdefault("topology", {})["auto"] = mode == "auto"

    def _transport_intent(self) -> str:
        explicit = self.state.data.get("transport_mode")
        if explicit in ("auto", "broker", "p2p"):
            return explicit
        if self.state.broker_host:
            return "broker"
        return "auto" if bool(self.cfg.get("topology", "auto", default=True)) \
            else "broker"

    def _discover_decision(self) -> topology_mod.Decision:
        """Decide client vs p2p-server from a UDP discovery probe (§14.5).

        Blocking (socket + timeout) — call via to_thread. Falls back to the
        configured broker as a pseudo-discovery when auto-discovery is off or
        the probe module is unavailable, so behavior degrades gracefully."""
        cohost = self.cohost
        fallback_mode = self.auth.mode
        fallback_key_mode = self.auth.key_mode
        auto = bool(self.cfg.get("topology", "auto", default=True))
        intent = self._transport_intent()
        p2p_port = int(self.cfg.get("topology", "p2p_listen_port", default=8770))
        timeout = float(self.cfg.get("topology", "discover_timeout_s", default=3.0))

        if cohost:
            # operator intent wins; no probe needed (§14.2).
            return topology_mod.decide_topology(
                None, cohost=True, fallback_auth_mode=fallback_mode,
                fallback_key_mode=fallback_key_mode, p2p_listen_port=p2p_port)

        if intent == "p2p":
            return topology_mod.decide_topology(
                None, cohost=False, fallback_auth_mode=fallback_mode,
                fallback_key_mode=fallback_key_mode, p2p_listen_port=p2p_port)

        found = None
        if intent == "auto" and auto and discovery_probe_mod is not None:
            try:
                found = discovery_probe_mod.probe_for_broker(
                    psk=self.cfg.psk, auth_mode=self.auth.mode,
                    device_id=self.device_id, timeout_s=timeout,
                    key_mode=self.auth.key_mode,
                    device_key=self.auth.device_key,
                    verify_keys=self.auth.verify_keys)
            except Exception as exc:
                log.warning("discovery probe failed (%s); using configured broker",
                            exc)
        if found is None and intent == "broker":
            # auto off → trust the configured broker host/port (mode A).
            found = topology_mod.BrokerFound(
                host=self.cfg.get("broker", "host", default="127.0.0.1"),
                port=self.cfg.broker_port,
                auth_mode=self.auth.mode, key_mode=self.auth.key_mode)
        return topology_mod.decide_topology(
            found, cohost=False, fallback_auth_mode=fallback_mode,
            fallback_key_mode=fallback_key_mode, p2p_listen_port=p2p_port)

    def _build_transport(self, decision: topology_mod.Decision):
        """Construct the BrokerClient or P2PServer for `decision` (§14)."""
        self._transport_generation += 1
        generation = self._transport_generation
        self._active_transport_generation = generation

        async def on_message(type_, payload, env):
            if generation != self._active_transport_generation:
                return
            if type_ == "welcome":
                self._welcomed_transport_generation = generation
            await self._on_message(type_, payload, env)

        self.auth.adopt(decision.auth_mode)
        self.auth.adopt_key_mode(decision.key_mode)
        interval = float(self.cfg.get("time_sync_interval_s", default=30))

        if decision.role == topology_mod.ROLE_P2P_SERVER:
            if P2PServer is None:
                raise RuntimeError("p2p server unavailable (websockets missing)")
            log.info("topology=p2p → running as WS server on :%d (controller=clock)",
                     decision.listen_port)
            return P2PServer(
                psk=self.cfg.psk, device_id=self.device_id,
                group_id=self.group_id, clock=self.clock, auth_state=self.auth,
                on_connect=self._on_p2p_connect, on_message=on_message,
                listen_port=int(decision.listen_port or 8770),
                time_sync_interval_s=interval)

        # client role (mode A or B) ------------------------------------
        if decision.cohost_broker:
            self._spawn_cohost_broker()
        # discovered/cohost brokers are plain WS (the hint is host:ws_port);
        # WSS is only used for an explicitly-configured dedicated broker.
        if not decision.cohost_broker and self._transport_intent() == "broker":
            url = self.cfg.broker_url
        else:
            url = f"ws://{decision.host}:{decision.port}"
        log.info("topology=%s → connecting as client to %s (auth_mode=%s)",
                 decision.topology, url, self.auth.mode)
        return BrokerClient(
            url, psk=self.cfg.psk, device_id=self.device_id, clock=self.clock,
            on_connect=self._on_connect, on_message=on_message,
            time_sync_interval_s=interval, auth_state=self.auth)

    def _spawn_cohost_broker(self) -> None:
        """§14.2: start the broker in-process so we *are* the coordinator."""
        if cohost_mod is None:
            log.error("cohost requested but cohost module unavailable")
            self._errors.append("cohost-unavailable")
            return
        bcfg = cohost_mod.build_broker_config(
            self.cfg.psk, auth_mode=self.auth.mode, key_mode=self.auth.key_mode,
            ws_port=int(self.cfg.get("topology", "p2p_listen_port", default=8770)),
            discovery_port=int(self.cfg.get("discovery", "udp_port", default=8772)))
        storage = self.cfg.state_dir.resolve()
        bcfg.update(state_path=str(storage / 'broker.json'), media_dir=str(storage / 'media'))
        if self.cohost_broker is not None:
            current = self.cohost_broker
            if not current.error and all(current.cfg.get(k) == v for k, v in bcfg.items()):
                return
            current.stop()
        self.cohost_broker = cohost_mod.CohostBroker(bcfg)
        if not self.cohost_broker.start():
            self._errors.append("cohost-broker-failed")

    async def _on_p2p_connect(self) -> None:
        """When a controller connects to our p2p server, surface its presence so
        the thumbnail gate (§6.4) opens — the controller is now watching."""
        self._retire_start_context()
        self.controller_present = True

    # --- startup ------------------------------------------------------
    def start_os_subsystems(self) -> None:
        """Spawn mpv (via watchdog) + kiosk + discovery. No-ops degrade
        gracefully when a dependency is missing (e.g. on CI)."""
        if KioskGuard is not None:
            self.kiosk = KioskGuard(enabled=True)
            self.kiosk.engage()

        if MpvWatchdog is not None:
            mcfg = self.cfg.raw["mpv"]
            ipc = mcfg["ipc_pipe"] if sys.platform == "win32" else mcfg["ipc_socket"]
            wd = self.cfg.raw["watchdog"]
            self.watchdog = MpvWatchdog(
                mpv_path=mcfg.get("path", "mpv"), ipc_path=ipc,
                idle_image=self.cfg.get("idle_image"),
                hwdec=mcfg.get("hwdec", "auto-safe"),
                extra_args=mcfg.get("extra_args", []),
                check_interval_s=float(wd.get("check_interval_s", 1.0)),
                restart_grace_s=float(wd.get("restart_grace_s", 5.0)),
                on_restart=self._on_mpv_restart)
            try:
                self.mpv = self.watchdog.start()
                self._apply_idle_screen()
            except Exception as exc:
                log.error("mpv failed to start (running headless?): %s", exc)
                self._errors.append(f"mpv-start:{type(exc).__name__}")

        if Thumbnailer is not None and self.mpv is not None:
            tc = self.cfg.raw["thumbnail"]
            self.thumbnailer = Thumbnailer(
                self.mpv, max_width=int(tc.get("max_width", 320)),
                quality=int(tc.get("jpeg_quality", 70)))

        self._restart_discovery_only()

    def _apply_idle_screen(self) -> None:
        """Show placeholder image or black — never the desktop (§11)."""
        img = self.cfg.get("idle_image")
        if img and self.mpv is not None:
            self._mpv_sync("show_image", img)
        elif self.mpv is not None:
            self._mpv_sync("stop")  # mpv --idle/--force-window → black

    def _on_mpv_restart(self, ctl) -> None:
        """Watchdog handed us a fresh mpv — re-point and resume last task."""
        self.mpv = ctl
        if self.thumbnailer is not None:
            self.thumbnailer.controller = ctl
        log.warning("mpv restarted (#%s) — resuming last task",
                    getattr(self.watchdog, "restarts", "?"))
        if self.loop is not None:
            if self._restore_task and not self._restore_task.done():
                self._restore_task.cancel()
            self._restore_task = asyncio.run_coroutine_threadsafe(
                self._resume_last(), self.loop)
        else:
            self._apply_idle_screen()

    # --- §4 hello on (re)connect -------------------------------------
    async def _on_connect(self) -> None:
        self._retire_start_context()
        await self.ws.send("hello", {
            "role": "player",
            "device_id": self.device_id,
            "device_name": self.device_name,
            "platform": "windows" if sys.platform == "win32" else "linux",
            "app_version": APP_VERSION,
            "ip": self.ip,
            "screen": self._screen(),
            # cache_cleanup_v1 / cache_inventory_v1 advertised ONLY now that the
            # live handlers + terminal-result emission exist (capability truth,
            # E0001): a controller must never send and silently time out.
            "capabilities": ["video", "image", "audio", "thumbnail",
                             "cache_cleanup_v1", "cache_inventory_v1",
                             "runtime_modes_v1", "music_shuffle_v1",
                             "music_playlist_snapshot_v1", "music_transport_v1",
                             # §8.5 [v1.19.7] this screen now holds its loop
                             # phase against the shared master clock, so it can
                             # be mixed into an Android synced group.
                             "loop_boundary_sync_v1"],
            "group_id": self.group_id,
        })

    def _screen(self) -> Dict[str, int]:
        # mpv can report display geometry once a window exists; fall back to
        # 1080p when running headless / pre-window.
        if self.mpv is not None:
            w = self._mpv_sync("get_property_safe", "display-width")
            h = self._mpv_sync("get_property_safe", "display-height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                return {"w": w, "h": h}
        return {"w": 1920, "h": 1080}

    def _on_cache_change(self) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._cache_dirty.set)

    # --- §5 status loop ----------------------------------------------
    async def status_loop(self) -> None:
        interval = float(self.cfg.get("status_interval_s", default=1.5))
        while True:
            try:
                await self._send_status()
            except Exception:
                log.exception("status send failed")
            await asyncio.sleep(interval)

    async def _send_status(self) -> None:
        snap = await self._mpv("snapshot") or {}
        current = None
        item = self._current_item()
        if item is not None:
            current = {
                "item_id": item.get("item_id"),
                "name": item.get("name"),
                "position_ms": int(snap.get("position_ms", 0)),
                "duration_ms": int(snap.get("duration_ms",
                                    item.get("duration_ms", 0) or 0)),
            }
        await self.ws.send("status", {
            "device_id": self.device_id,
            # §5.1 / §5.2: identity field; without it the controller wall keeps
            # showing device_id after a remote configure_device rename.
            "device_name": self.device_name,
            "online": True,
            "group_id": self.group_id,
            "state": self._effective_state(snap),
            "runtime_mode": self.runtime_mode.current.value,
            "previous_active_mode": self.runtime_mode.previous_active.value,
            "mode_generation": self.mode_generation,
            "music_playlist_id": (self.music_playlist or {}).get("playlist_id"),
            "music_playlist_revision": (self.music_playlist or {}).get("revision"),
            "music_playlist_size": len((self.music_playlist or {}).get("items", [])),
            "active_music_playlist": self.music_playlist,
            "music_current_item_id": self.music_queue.current,
            "music_shuffle": self.music_queue.shuffle,
            "music_shuffle_cycle": self.music_queue.cycle,
            "music_history_depth": self.music_queue.history_depth,
            "music_play_count": self.music_play_count,
            "current": current,
            "active_playlist": self.playlist,
            "playlist_id": self.playlist.get("playlist_id") if self.playlist else None,
            # Per-replace identity; playlist_id itself may be reused.
            "push_id": self.playlist.get("push_id") if self.playlist else None,
            # §6.3a additive: position in the ordered active playlist + its
            # length (old controllers ignore unknown fields).
            "current_index": self.index if self.playlist else None,
            "playlist_count": len(self.playlist.get("items", [])) if self.playlist else 0,
            "loop_mode": resolve_loop_mode(self.playlist).value if self.playlist else None,
            "volume": int(snap.get("volume", self.volume) if snap else self.volume),
            "muted": bool(snap.get("muted", self.muted) if snap else self.muted),
            "audio_master": self.audio_master,
            "cache": self.downloader.cache_status(),
            # §26 lightweight summary (full per-item list is on-demand via §28).
            "cache_summary": self._cache_summary(),
            "capabilities": ["video", "image", "audio", "thumbnail",
                             "cache_cleanup_v1", "cache_inventory_v1",
                             "runtime_modes_v1", "music_shuffle_v1",
                             "music_playlist_snapshot_v1", "music_transport_v1",
                             "loop_boundary_sync_v1"],
            # §8.5 mirror of the Android loop_sync telemetry so one controller
            # view works for both fleets (absent when no loop epoch is armed).
            **({"loop_sync": {
                "session_id": self._loop_sync["session_id"],
                "item_id": self._loop_sync["item_id"],
                "play_at": self._loop_sync["play_at"],
                "boundary_count": self._loop_boundary_count,
                "correction_count": self._loop_correction_count,
                "tolerance_ms": loop_boundary_sync.LOOP_BOUNDARY_TOLERANCE_MS,
                "mode": "boundary_only",
                **({"drift_ms": self._loop_last_drift_ms}
                   if self._loop_last_drift_ms is not None else {}),
                **({"expected_position_ms": self._loop_last_expected_ms}
                   if self._loop_last_expected_ms is not None else {}),
            }} if self._loop_sync else {}),
            # §19 remote config: advertise what the safe patch can touch + the
            # current authoritative snapshot (revision for optimistic concurrency,
            # redacted values — never the psk). Old controllers ignore both.
            "config_capabilities": self._config_capabilities(),
            "config_snapshot": self._config_snapshot(),
            "clock_offset_ms": self.clock.offset_ms,
            "cpu": self._cpu_percent(),
            "errors": self._errors[-5:],
        })

    # --- §19 remote config: capabilities + redacted snapshot -----------
    def _config_capabilities(self) -> Dict[str, Any]:
        """What a controller may change and through which command. Lets the UI
        render the right editors and disable what a given player can't do."""
        return {
            "safe_fields": list(config_mod.SAFE_CONFIG_FIELDS),
            "transport_fields": list(config_mod.TRANSPORT_CONFIG_FIELDS),
            # high-risk paths use dedicated, separately-guarded commands rather
            # than the ordinary safe patch (§19.3/§19.5).
            "transport_configure": True,
            "rotate_device_key": True,
            "config_version": 2,
        }

    def _config_snapshot(self) -> Dict[str, Any]:
        """Authoritative view of this device's config for the controller.

        NEVER carries key material: the psk is reduced to a boolean
        `psk_configured` (redaction boundary, §19.5). `revision` is the
        optimistic-concurrency token controllers echo back as base_revision."""
        psk = self.cfg.psk
        psk_configured = bool(psk) and psk != config_mod.DEFAULT_PSK_PLACEHOLDER
        dedicated = self._transport_intent() == "broker"
        return {
            "revision": self.state.config_revision,
            "values": {
                "device_name": self.device_name,
                "group_id": self.group_id,
                "volume": self.volume,
                "muted": self.muted,
                # presence only — the value itself never leaves the device.
                "psk_configured": psk_configured,
            },
            # transport is a separate high-risk surface; expose non-secret
            # current wiring so the UI can show it without a rotate round-trip.
            "transport": {
                "broker_host": self.cfg.get("broker", "host") if dedicated else None,
                "broker_port": self.cfg.broker_port if dedicated else None,
                "use_wss": bool(self.cfg.get("broker", "use_wss")) if dedicated else None,
                "transport_mode": self._transport_intent(),
                "auto_discovery": self._transport_intent() == "auto",
            },
            "pending": {},
            "requires_restart": False,
        }

    def _effective_state(self, snap: Dict[str, Any]) -> str:
        # downloading takes visual priority only when nothing is playing
        if self.play_state in ("playing", "paused"):
            if snap.get("paused") and self.play_state == "playing":
                return "paused"
            return self.play_state
        if any(v.startswith("downloading") for v in
               self.downloader.cache_status().values()):
            return "downloading"
        return self.play_state if self.play_state in VALID_STATES else "idle"

    def _cpu_percent(self) -> int:
        try:
            import psutil  # optional
            return int(psutil.cpu_percent(interval=None))
        except Exception:
            return 0

    # --- inbound dispatch (§6, §9, §10) ------------------------------
    async def _on_message(self, type_: str, payload: Dict[str, Any],
                          env: Dict[str, Any]) -> None:
        handler = {
            "cache_prefetch": self._h_cache_prefetch,
            "playlist": self._h_playlist,
            "music_playlist": self._h_music_playlist,
            "set_runtime_mode": self._h_set_runtime_mode,
            "restore_runtime_mode": self._h_restore_runtime_mode,
            "prepare": self._h_prepare,
            "play_at": self._h_play_at,
            "pause": self._h_pause,
            "resume": self._h_resume,
            "stop": self._h_stop,
            "next": self._h_next,
            "prev": self._h_prev,
            "set_volume": self._h_set_volume,
            "set_mute": self._h_set_mute,
            "set_audio_master": self._h_set_audio_master,
            "assign_group": self._h_assign_group,
            "configure_device": self._h_configure_device,
            "transport_configure": self._h_transport_configure,
            "rotate_device_key": self._h_rotate_device_key,
            "debug_snapshot": self._h_debug_snapshot,
            "download_logs": self._h_download_logs,
            "cache_cleanup": self._h_cache_cleanup,
            "cache_inventory": self._h_cache_inventory,
            "resume_last": self._h_resume_last,
            "welcome": self._h_welcome,
        }.get(type_)
        if handler is None:
            return
        await handler(payload, env)
        # ack commands that carry a msg_id (§10)
        if type_ in ("prepare", "pause", "resume", "stop", "next", "prev",
                     "set_volume", "set_mute", "set_audio_master",
                     "assign_group", "configure_device", "cache_prefetch",
                     "playlist", "debug_snapshot", "download_logs"):
            await self._ack(env, True)

    async def _ack(self, env: Dict[str, Any], ok: bool, err: str = "") -> None:
        await self.ws.send("ack", {"ack_of": env.get("msg_id"), "ok": ok,
                                   "err": err})

    # --- §27/§28 cache cleanup + inventory (cache_cleanup_v1) ---------
    def _cleanup(self) -> "cache_cleanup.CacheCleanup":
        """Long-lived cleanup transaction (holds the idempotency journal)."""
        c = getattr(self, "_cleanup_obj", None)
        if c is None:
            backend = cache_live.LiveCacheBackend(self)
            c = cache_cleanup.CacheCleanup(backend, lock=self._cache_generation_lock)
            self._cleanup_obj = c  # type: ignore[attr-defined]
            self._cleanup_backend = backend  # type: ignore[attr-defined]
        return c

    async def _h_cache_cleanup(self, payload, env) -> None:
        """§27: async destructive op. NO optimistic generic ack — the player
        emits ONLY the terminal cache_cleanup_result (truthfulness, E0001)."""
        if not self._targets_me(payload):
            return
        request_id = payload.get("request_id")
        mode = payload.get("mode")
        dry_run = payload.get("dry_run", False)
        item_ids = payload.get("item_ids")
        selected_valid = (mode != "selected" or
                          isinstance(item_ids, list) and bool(item_ids) and
                          all(isinstance(i, str) and i for i in item_ids))
        expected_push_id = payload.get("expected_push_id")
        destructive_valid = (dry_run is True or
                             mode == "selected" and selected_valid and
                             isinstance(expected_push_id, str) and bool(expected_push_id))
        if (not isinstance(request_id, str) or not request_id or
                mode not in ("selected", "unreferenced") or
                not isinstance(dry_run, bool) or not selected_valid or
                not destructive_valid):
            return
        req = cache_cleanup.CleanupRequest(
            request_id=request_id,
            mode=mode,
            item_ids=item_ids,
            dry_run=dry_run,
            expected_push_id=expected_push_id,
            reason=str(payload.get("reason", "manual")),
            target=(f"device:{payload['device_id']}" if payload.get("device_id") else
                    f"group:{payload['group_id']}" if payload.get("group_id") else "all"),
        )
        # Scan/verify/delete off the event loop so the WS receive loop, heartbeat
        # and playback transitions never stall (design req. 10).
        result = await asyncio.to_thread(self._cleanup().run, req)
        result["device_id"] = self.device_id
        if not req.dry_run:
            self._last_cleanup = {  # type: ignore[attr-defined]
                "at": now_ms(),
                "error": "" if result.get("ok") else result.get("error", ""),
            }
            self._cache_dirty.set()  # commit changed the cache → refresh status
        await self.ws.send("cache_cleanup_result", result, to="controller")

    async def _h_cache_inventory(self, payload, env) -> None:
        """§28: on-demand full per-item inventory (not in periodic status)."""
        if not self._targets_me(payload):
            return
        items = await asyncio.to_thread(self._inventory_items)
        await self.ws.send("cache_inventory_result", {
            "request_id": str(payload.get("request_id", "")),
            "device_id": self.device_id,
            "items": items,
        }, to="controller")

    def _inventory_items(self) -> List[Dict[str, Any]]:
        backend = cache_live.LiveCacheBackend(self)
        snapshot = backend.build_snapshot()
        out: List[Dict[str, Any]] = []
        for it in backend.inventory():
            iid = it["item_id"]
            key = cache_live.content_key_of(it)
            reasons: List[str] = []
            kind, reason = snapshot.classify_item(iid)
            if reason is not None and reason != cache_refs.NOT_FOUND:
                reasons.append(reason)
            out.append({
                "item_id": iid,
                "content_key": key,
                "bytes": backend.size_of(key) if key else None,
                "state": "ready",
                "protection_reasons": reasons,
                "last_access_ms": 0,
            })
        return out

    def _cache_summary(self) -> Dict[str, Any]:
        """§26 lightweight summary for periodic status (no full item list)."""
        backend = cache_live.LiveCacheBackend(self)
        snapshot = backend.build_snapshot()
        ready_items = 0
        total_bytes = 0
        protected_items = 0
        reclaimable_items = 0
        reclaimable_bytes = 0
        for it in backend.inventory():
            iid = it["item_id"]
            key = cache_live.content_key_of(it)
            size = backend.size_of(key) if key else None
            ready_items += 1
            if size:
                total_bytes += size
            kind, reason = snapshot.classify_item(iid)
            if reason is not None and reason != cache_refs.NOT_FOUND:
                protected_items += 1
            else:
                reclaimable_items += 1
                if size:
                    reclaimable_bytes += size
        inflight = len(self.downloader.inflight_paths())
        last = getattr(self, "_last_cleanup", {"at": 0, "error": ""})
        return {
            "ready_items": ready_items,
            "total_bytes": total_bytes,
            "reclaimable_items": reclaimable_items,
            "reclaimable_bytes": reclaimable_bytes,
            "protected_items": protected_items,
            "inflight_items": inflight,
            "last_cleanup_at": last.get("at", 0),
            "last_cleanup_error": last.get("error", ""),
        }

    async def _h_welcome(self, payload, env) -> None:
        if payload.get("assigned") is False:
            self._errors.append("not-assigned")
            return
        # §4.2 includes group assignments made while this player was offline.
        if (env.get('from') == 'broker' and env.get('to') == f'player:{self.device_id}'
                and payload.get('assigned') is True):
            self._adopt_group(payload.get('group_id'))

    async def _diagnostic_text(self) -> str:
        snap = await self._mpv("snapshot") or {}
        cache = self.downloader.cache_status()
        playlist_id = self.playlist.get("playlist_id") if self.playlist else ""
        return "\n".join((
            f"device_id={self.device_id}",
            f"device_name={self.device_name}",
            f"group_id={self.group_id}",
            f"play_state={self._effective_state(snap)}",
            f"playlist_id={playlist_id}",
            f"playlist_index={self.index}",
            f"volume={self.volume}",
            f"muted={self.muted}",
            f"clock_offset_ms={self.clock.offset_ms}",
            f"cache={cache}",
            f"errors={self._errors[-20:]}",
        ))

    async def _h_debug_snapshot(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        await self.ws.send("diagnostic_status", {
            "device_id": self.device_id,
            "detail": await self._diagnostic_text(),
            "app_version": APP_VERSION,
        })

    async def _h_download_logs(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        text = await self._diagnostic_text()
        await self.ws.send("download_logs_result", {
            "device_id": self.device_id,
            "text": text[-65536:],
            "file_name": f"lan-media-wall-player-{self.device_id}.log",
        })

    # --- §6.2 cache_prefetch -----------------------------------------
    async def _h_cache_prefetch(self, payload, env) -> None:
        items = payload.get("items", [])
        if items:
            self.downloader.prefetch(items)

    # --- runtime modes / independent music playlist -------------------
    async def _send_music_playlist_result(self, request_id: str, ok: bool,
                                          error: str = "") -> None:
        await self.ws.send("music_playlist_result", {
            "request_id": request_id,
            "device_id": self.device_id,
            "ok": ok,
            "error": error,
            "playlist_id": (self.music_playlist or {}).get("playlist_id"),
            "revision": (self.music_playlist or {}).get("revision"),
        }, to="controller")

    async def _h_music_playlist(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        request_id = str(payload.get("request_id", ""))
        parsed = MusicPlaylist.from_payload(payload)
        if parsed is None:
            await self._send_music_playlist_result(request_id, False,
                                                   "invalid_music_playlist")
            return
        normalized = {
            "playlist_id": parsed.playlist_id,
            "revision": parsed.revision,
            "items": parsed.items,
            "shuffle": parsed.shuffle,
        }
        current = self.music_playlist
        if current is not None:
            current_revision = int(current.get("revision", -1))
            if parsed.revision < current_revision:
                await self._send_music_playlist_result(request_id, False,
                                                       "stale_revision")
                return
            if parsed.revision == current_revision and current != normalized:
                await self._send_music_playlist_result(request_id, False,
                                                       "revision_conflict")
                return
        # §6.3c the ordering flag rides along with the list, but a shuffle-only
        # change must NOT interrupt the track that is playing — re-ordering what
        # comes next is no reason to restart what you are hearing now.
        content_changed = (current or {}).get("items") != parsed.items
        self.music_playlist = normalized
        self.state.set_music_playlist(normalized)
        self.music_queue.set_shuffle(parsed.shuffle)
        if content_changed:
            self.music_queue.reset()  # keeps the shuffle setting
            self.music_failures.clear()
            self.downloader.prefetch(parsed.items)
            if self.runtime_mode.current is PlaybackMode.MUSIC:
                self.mode_generation += 1
                await self._mpv("stop")
                await self._play_next_music(self.mode_generation)
        await self._send_music_playlist_result(request_id, True)

    async def _send_runtime_mode_result(self, request_id: str, ok: bool,
                                        error: str = "") -> None:
        await self.ws.send("runtime_mode_result", {
            "request_id": request_id,
            "device_id": self.device_id,
            "ok": ok,
            "error": error,
            "runtime_mode": self.runtime_mode.current.value,
            "previous_active_mode": self.runtime_mode.previous_active.value,
        }, to="controller")

    async def _h_set_runtime_mode(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        request_id = str(payload.get("request_id", ""))
        mode = PlaybackMode.parse(payload.get("mode"))
        if mode is None:
            await self._send_runtime_mode_result(request_id, False,
                                                 "invalid_runtime_mode")
            return
        await self._apply_runtime_mode(mode)
        await self._send_runtime_mode_result(request_id, True)

    async def _h_restore_runtime_mode(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        request_id = str(payload.get("request_id", ""))
        if self.runtime_mode.current is not PlaybackMode.STANDBY:
            await self._send_runtime_mode_result(
                request_id, False, "not_in_standby")
            return
        target = self.runtime_mode.previous_active
        if target is PlaybackMode.STANDBY:
            target = PlaybackMode.VISUAL
        await self._apply_runtime_mode(target)
        await self._send_runtime_mode_result(request_id, True)

    async def _apply_runtime_mode(self, mode: PlaybackMode) -> None:
        self.mode_generation += 1
        generation = self.mode_generation
        self._cancel_session_tasks()
        await self._mpv("stop")
        self.play_state = "idle"
        # Keep history/laps across a mode bounce; only the "now playing" pointer
        # clears, so a later prev still has somewhere to go.
        self.music_queue.adopt(None)
        self.runtime_mode.set_mode(mode)
        self.state.set_runtime_mode(
            self.runtime_mode.current.value,
            self.runtime_mode.previous_active.value,
        )
        if mode is PlaybackMode.MUSIC:
            await self._play_next_music(generation)
        elif mode is PlaybackMode.VISUAL:
            await self._resume_last(generation)
        else:
            self._apply_idle_screen()

    async def _play_next_music(self, generation: int, delta: int = 1) -> None:
        """§6.3c advance the music terminal by one track.

        ``delta`` is the user's direction: ``+1`` = next, ``-1`` = prev (a real
        back-button walking ``MusicQueue``'s bounded history). Ordering —
        shuffled laps vs the controller's list order — belongs to ``MusicQueue``
        alone, so this stays a single code path either way.
        """
        if generation != self.mode_generation or \
                self.runtime_mode.current is not PlaybackMode.MUSIC:
            return
        items = (self.music_playlist or {}).get("items", [])
        by_id = {str(item.get("item_id")): item for item in items
                 if item.get("item_id")}
        candidates = [item_id for item_id in by_id
                      if item_id not in self.music_failures]
        if delta < 0:
            item_id = self.music_queue.prev(candidates)
        else:
            item_id = self.music_queue.next(candidates)
        if item_id is None:
            self.play_state = "idle" if not items else "error"
            error = "music_playlist_empty" if not items else "music_all_unavailable"
            if not self._errors or self._errors[-1] != error:
                self._errors.append(error)
            return
        item = by_id[item_id]
        path = self.downloader.ready_path(item_id) or item.get("url")
        if not path:
            self.music_failures.add(item_id)
            await self._play_next_music(generation, delta)
            return
        self.music_play_count += 1
        self.music_started_monotonic = time.monotonic()
        await self._mpv("loadfile", str(path), "replace")
        if generation != self.mode_generation:
            return
        await self._mpv("set_loop_file", False)
        if generation != self.mode_generation:
            return
        await self._mpv("set_pause", False)
        if generation == self.mode_generation and \
                self.runtime_mode.current is PlaybackMode.MUSIC:
            self.play_state = "playing"

    # --- §6.3 playlist -----------------------------------------------
    async def _h_playlist(self, payload, env) -> None:
        with self._cache_generation_lock:
            mode = playlist_ops.normalize_mode(payload.get("mode"))
            items = payload.get("items", []) or []
            if mode == playlist_ops.APPEND:
                # §6.3a merge onto the tail, de-duped by item_id; existing indices
                # never shift so current_index stays valid. Empty append = no-op.
                if not items:
                    return
                if not self.playlist:
                    # nothing active to append to → treat as a fresh replace
                    self.playlist = dict(payload)
                    self.index = 0
                else:
                    merged = playlist_ops.merge_append(
                        self.playlist.get("items", []), items)
                    self.playlist = {**self.playlist, "items": merged}
                self.state.store_playlist(self.playlist)
                self.downloader.prefetch(items)
                return
            # replace (default). An empty replace is the CLEAR signal (§6.3a):
            # clear active playlist + current state, enter idle/black, but never
            # delete cached media inventory.
            if not items:
                await self._clear_active_playlist(
                    str(payload.get("playlist_id") or ""), lock_held=True)
                return
            self._cancel_session_tasks()
            self._play_at_blocked = False
            self.playlist = dict(payload)
            if payload.get('sync') is False:
                self._direct_owner = self.ws
            self.index = 0
            self.state.store_playlist(self.playlist)
            self.downloader.prefetch(items)
            # sync=false → broker drives single-box play_at=now separately; we just
            # store. sync=true → wait for prepare/play_at.
            parked = self._pending_prepare
            if parked and parked.get("playlist_id") == self.playlist.get("playlist_id") \
                    and parked.get("push_id") == self.playlist.get("push_id"):
                self._pending_prepare = None
                logging.info(f"prepare_unpark pid={parked.get('playlist_id')} push={parked.get('push_id')}")
                await self._h_prepare(parked, env)
            elif payload.get("mode", "replace") != "append":
                self._pending_prepare = None

    async def _clear_active_playlist(self, playlist_id: str,
                                     *, lock_held: bool = False) -> None:
        """§6.3a empty-replace CLEAR: stop playback, drop the active playlist and
        current index/task, show the idle black/placeholder — cache inventory on
        disk is deliberately left intact."""
        active_playlist_id = (self.playlist or {}).get("playlist_id")
        self._pending_prepare = None
        self._cancel_session_tasks()
        if self.runtime_mode.current is PlaybackMode.VISUAL:
            await self._mpv("stop")
            self._apply_idle_screen()
            self.play_state = "idle"
        for pid in {active_playlist_id, playlist_id} - {None, ""}:
            self.state.delete_playlist(str(pid))
        with self._cache_generation_lock:
            self.playlist = None
            self.index = 0
            self._persist_last_task(None, 0, 0)

    # --- §9.1 prepare -------------------------------------------------
    async def _h_prepare(self, payload, env) -> None:
        if self.runtime_mode.current is not PlaybackMode.VISUAL:
            return
        pid = payload.get("playlist_id")
        push_id = payload.get("push_id")
        # §9.2 P2P may supply only prepare_id on prepare, then send that
        # exact value as sync_session_id on play_at. Never learn it at start.
        session = payload.get("sync_session_id", payload.get("prepare_id"))
        prepare_id = payload.get("prepare_id", session)
        if ("sync_session_id" in payload or "prepare_id" in payload) and (
                not isinstance(session, str) or not session.strip()):
            return
        group_id = payload.get("group_id")
        start_index = int(payload.get("start_index", 0))
        seek_ms = int(payload.get("seek_ms", 0))
        # §21 预缓存栅栏:控制端置 prefetch:true 表示"缓存好再回 ready"。此时若尚未缓存,
        # 不立刻回 ready:false,而是后台等下载+校验完成再回 ready:true,让全员统一从头起播。
        prefetch_barrier = bool(payload.get("prefetch", False))
        barrier_timeout_ms = int(payload.get("barrier_timeout_ms", 120000))
        pl = self._active_playlist(pid)
        if not push_id:
            return
        if not pl or pl.get("push_id") != push_id:
            # playlist/prepare race: park until matching playlist adopts push_id
            self._pending_prepare = dict(payload)
            logging.info(f"prepare_parked pid={pid} push={push_id}")
            return
        if session is None and (pl.get("sync") or self._play_at_blocked
                                or self._preparation is not None):
            return  # An anonymous prepare cannot supersede or revive a session.
        owner = self.ws
        if owner is None:
            return
        reply = {"device_id": self.device_id, "playlist_id": pid,
                 "prepare_id": prepare_id, "group_id": group_id, "ready": False}
        if session is not None:
            reply['sync_session_id'] = session
        items = pl.get("items", [])
        if not 0 <= start_index < len(items):
            await owner.send("ready", reply)
            return
        self._pending_prepare = None
        direct_owner = self._direct_owner
        self._cancel_session_tasks()
        self._play_at_blocked = False
        # Only the link that received the independent list may start it directly
        # after the barrier. Never acquire this right through a reconnect.
        if direct_owner is owner and pl.get('sync') is False:
            self._direct_owner = owner
        prep = _Preparation(owner, session, start_index, seek_ms, barrier=prefetch_barrier)
        self._preparation = prep
        with self._cache_generation_lock:
            self.playlist = pl
            self.index = start_index
        # §21 covers the entire playlist, even for a nonzero start index.
        missing = [i for i in items if not self.downloader.is_ready(i["item_id"])]
        if missing:
            self.downloader.prefetch(missing, priority=True)
            if not prefetch_barrier:
                await owner.send("ready", reply)
                return
            self._barrier_task = asyncio.create_task(self._await_cache_then_ready(
                items, reply, barrier_timeout_ms, prep))
            return
        await self._prime_and_reply(items[start_index], reply, prep)

    async def _await_cache_then_ready(
            self, items, reply, timeout_ms: int, prep: _Preparation) -> None:
        deadline = self._loop_time() + timeout_ms / 1000.0
        while prep.owner is self.ws and (remaining := deadline - self._loop_time()) > 0:
            if all(self.downloader.is_ready(i["item_id"]) for i in items):
                await self._prime_and_reply(items[prep.index], reply, prep)
                return
            await asyncio.sleep(min(0.5, remaining))
        if prep.owner is self.ws and prep is self._preparation:
            await prep.owner.send("ready", reply)

    async def _prime_and_reply(self, item, reply, prep: _Preparation) -> None:
        path = self.downloader.ready_path(item["item_id"])
        controller = self.mpv
        ready = path is not None and (item.get("type") == "image" or
                                      await self._prime_video(str(path), prep.seek_ms))
        if prep is not self._preparation or prep.owner is not self.ws:
            return
        if ready and controller is self.mpv:
            prep.path = str(path)
            prep.controller = controller
            self.play_state = "buffering"
            reply["ready"] = True
        await prep.owner.send("ready", reply)

    async def _prime_video(self, path: str, seek_ms: int) -> bool:
        try:
            await self._mpv("play_paused", path, seek_ms=seek_ms, required=True)
            return True
        except Exception as exc:
            self._errors.append(f"video_prime:{type(exc).__name__}")
            return False

    @staticmethod
    def _loop_time() -> float:
        return asyncio.get_event_loop().time()

    # --- §9.2 play_at (the sync-critical path) -----------------------
    async def _h_play_at(self, payload, env) -> None:
        if self.runtime_mode.current is not PlaybackMode.VISUAL:
            return
        pid = payload.get("playlist_id")
        push_id = payload.get("push_id")
        start_index = int(payload.get("start_index", self.index))
        seek_ms = int(payload.get("seek_ms", 0))
        play_at = int(payload.get("play_at", 0))
        pl = self._active_playlist(pid)
        if self._play_at_blocked or not pl or not push_id or pl.get("push_id") != push_id:
            return
        items = pl.get("items", [])
        if not (0 <= start_index < len(items)):
            return
        item = items[start_index]
        path = self.downloader.ready_path(item["item_id"])
        session = payload.get("sync_session_id")
        if ("sync_session_id" in payload or "prepare_id" in payload) and (
                not session or payload.get("prepare_id", session) != session):
            return
        prep = self._preparation
        direct = payload.get('direct') is True
        if direct and ('prepare_id' in payload or
                       not isinstance(session, str) or not session.strip() or
                       self._direct_owner is None or self._direct_owner is not self.ws or
                       env.get('from') != 'broker' or env.get('to') != f'player:{self.device_id}' or
                       payload.get('group_id') != self.group_id):
            return
        if direct and prep is not None:
            if (not prep.consumed or prep.owner is not self.ws or
                    self._play_task is None or not self._play_task.done()):
                return
            prep = None
        if prep is not None:
            if (prep.owner is not self.ws or prep.consumed or prep.path is None
                    or prep.controller is not self.mpv or prep.path != str(path)
                    or prep.index != start_index or prep.seek_ms != seek_ms
                    or prep.session_id != session):
                return
            prep.consumed = True
            if session:
                self._direct_sessions.seen(session)
        else:
            # A session ID alone never authorizes an unprepared start. Keep
            # sessionless legacy play_at on independent playlists only.
            if pl.get('sync') or (session is not None and not direct):
                return
            if direct and self._direct_sessions.seen(session):
                return
            if direct:
                self._preparation = None
            if path is None:
                path = item.get('url')
        if path is None:
            self._errors.append("play_at-no-source")
            return
        with self._cache_generation_lock:
            self.index = start_index
        # cancel any pending scheduled start / image dwell
        self._visual_generation += 1
        if self._play_task and not self._play_task.done():
            self._play_task.cancel()
        self._cancel_dwell()
        self._cancel_loop_boundary_sync("play_at")
        self.play_state = "buffering"
        self._play_task = asyncio.create_task(
            self._scheduled_start(str(path), seek_ms, play_at, item,
                                  str(session or push_id), prep is not None,
                                  self._visual_generation))

    async def _scheduled_start(self, path: str, seek_ms: int, play_at: int,
                               item: Dict[str, Any], session_id: str, primed: bool,
                               generation: int) -> None:
        """§8.2 fold play_at (master clock) → local target, then start. A video
        is primed paused and unpaused at the instant; an image is shown at the
        instant and its dwell armed so the carousel advances (§6.3)."""
        image = item.get("type") == "image"
        if not image:
            # Re-loading a prepared video discards the decoder state at the deadline.
            if not primed and not await self._prime_video(path, seek_ms):
                if generation == self._visual_generation:
                    self.play_state = "idle"
                return
            if generation != self._visual_generation or self.playlist is None:
                return
            await self._mpv("set_loop_file", resolve_loop_mode(self.playlist) is LoopMode.ONE)
        await self._await_local(self.clock.to_local(play_at))
        if (generation != self._visual_generation or
                self.runtime_mode.current is not PlaybackMode.VISUAL):
            return
        try:
            if image:
                await self._mpv("show_image", path, required=True)
            else:
                await self._mpv("set_pause", False, required=True)
        except Exception as exc:
            if generation == self._visual_generation:
                self.play_state = "idle"
                self._errors.append(f"play_at:{type(exc).__name__}")
            return
        if generation != self._visual_generation:
            return
        self.play_state = "playing"
        self._persist_last_task((self.playlist or {}).get("playlist_id"), self.index, seek_ms)
        if image:
            self._arm_dwell(item)
            return
        log.info("play_at fired: now=%d offset=%d", now_ms(), self.clock.offset_ms)
        # §8.5 a seamless single-video loop free-runs on the local clock; sample
        # each shared lap boundary so this screen stays with the Android boxes.
        if self.playlist and resolve_loop_mode(self.playlist) is LoopMode.ONE:
            self._arm_loop_boundary_sync(
                session_id=session_id,
                item_id=str(item.get("item_id") or ""),
                play_at_master_ms=int(play_at),
                base_seek_ms=int(seek_ms),
                duration_hint_ms=int(item.get("duration_ms") or 0),
            )

    # --- §8.5 boundary_only loop resync -------------------------------
    # 1:1 with the Android fleet (see loop_boundary_sync.py). Without this a
    # Windows screen in a synced group starts aligned and then free-runs: its
    # clock is not the broker's, so a long loop visibly separates from the
    # Android boxes even though every box thinks it is fine.

    def _arm_loop_boundary_sync(self, *, session_id: str, item_id: str,
                                play_at_master_ms: int, base_seek_ms: int,
                                duration_hint_ms: int) -> None:
        self._cancel_loop_boundary_sync("replace")
        self._loop_sync = {
            "session_id": session_id,
            "item_id": item_id,
            "play_at": int(play_at_master_ms),
            "base_seek_ms": int(base_seek_ms),
        }
        self._loop_boundary_count = 0
        self._loop_correction_count = 0
        self._loop_last_drift_ms = None
        self._loop_last_expected_ms = None
        epoch = self._loop_sync
        self._loop_sync_task = asyncio.create_task(
            self._loop_boundary_loop(epoch, int(duration_hint_ms)))

    def _cancel_loop_boundary_sync(self, reason: str) -> None:
        previous = self._loop_sync
        self._loop_sync = None
        task = self._loop_sync_task
        self._loop_sync_task = None
        if task and not task.done():
            task.cancel()
        if previous:
            log.info("loop_boundary_sync_cancel session=%s reason=%s",
                     previous.get("session_id"), reason)

    async def _loop_boundary_loop(self, epoch: Dict[str, Any],
                                  duration_hint_ms: int) -> None:
        """Sleep to each shared master-clock lap boundary and sample once."""
        try:
            duration_ms = duration_hint_ms if duration_hint_ms > 0 else 0
            # mpv may not know the duration until the file is loaded.
            while self._loop_sync is epoch and duration_ms <= 0:
                snap = await self._mpv("snapshot") or {}
                duration_ms = int(snap.get("duration_ms") or 0)
                if duration_ms <= 0:
                    await asyncio.sleep(0.25)
            while self._loop_sync is epoch and duration_ms > 0:
                boundary_master = loop_boundary_sync.next_boundary_master_ms(
                    play_at_master_ms=epoch["play_at"],
                    base_seek_ms=epoch["base_seek_ms"],
                    duration_ms=duration_ms,
                    master_now_ms=self.clock.master_now(),
                )
                if boundary_master is None:
                    return
                await self._await_local(self.clock.to_local(boundary_master))
                # Let the decoder publish its new loop phase before sampling.
                await asyncio.sleep(
                    loop_boundary_sync.LOOP_BOUNDARY_SAMPLE_SETTLE_MS / 1000.0)
                if self._loop_sync is not epoch:
                    return
                if (self.play_state != "playing"
                        or self.runtime_mode.current is not PlaybackMode.VISUAL):
                    continue
                snap = await self._mpv("snapshot") or {}
                if int(snap.get("duration_ms") or 0) > 0:
                    duration_ms = int(snap["duration_ms"])
                if snap.get("paused", snap.get("pause")) or snap.get("position_ms") is None:
                    continue
                decision = loop_boundary_sync.decide(
                    play_at_master_ms=epoch["play_at"],
                    base_seek_ms=epoch["base_seek_ms"],
                    master_now_ms=self.clock.master_now(),
                    duration_ms=duration_ms,
                    actual_position_ms=int(snap["position_ms"]),
                )
                self._loop_boundary_count += 1
                self._loop_last_drift_ms = decision.drift_ms
                self._loop_last_expected_ms = decision.expected_position_ms
                if decision.seek_to_ms is not None:
                    await self._mpv("seek_abs_ms", decision.seek_to_ms)
                    self._loop_correction_count += 1
                log.info(
                    "loop_boundary_sync session=%s item=%s boundary=%d "
                    "duration_ms=%d actual_ms=%s expected_ms=%d drift_ms=%d "
                    "corrected=%s",
                    epoch["session_id"], epoch["item_id"],
                    self._loop_boundary_count, duration_ms,
                    snap.get("position_ms"), decision.expected_position_ms,
                    decision.drift_ms, decision.seek_to_ms is not None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let resync kill playback
            log.warning("loop_boundary_sync aborted: %s", exc)

    async def _await_local(self, local_target: int) -> None:
        """Busy-wait the final stretch for sub-100ms accuracy; coarse-sleep
        first (§8.2)."""
        while True:
            remaining = local_target - now_ms()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining / 1000.0, 0.05) if remaining > 60
                                else 0.001)
            if remaining <= 8:
                # tight spin for the last few ms
                while local_target - now_ms() > 0:
                    pass
                break

    # --- §9.3 controls -----------------------------------------------
    async def _h_pause(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        self._cancel_pending_start()
        if self._dwell_deadline is not None:
            remaining = max(0.0, self._dwell_deadline - self._loop_time())
            self._cancel_dwell()
            self._paused_dwell = remaining
        await self._mpv("set_pause", True)
        self.play_state = "paused"
        # §8.5 pausing breaks the play_at→content projection (paused wall time is
        # not content time), so the epoch is void. Resume does NOT re-arm: only a
        # fresh play_at establishes a new shared timeline. Same as Android.
        self._cancel_loop_boundary_sync("pause")

    async def _h_resume(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        prep = self._preparation
        if prep is not None and prep.barrier and (
                not prep.consumed or (self._play_task and not self._play_task.done())):
            return  # A generic resume must not unpause a decoder ahead of play_at.
        self._cancel_pending_start()
        play_at = payload.get("play_at")
        if play_at:
            self._resume_task = asyncio.create_task(
                self._scheduled_resume(self.clock.to_local(int(play_at))))
            return
        await self._scheduled_resume(None)

    async def _scheduled_resume(self, local_target: Optional[int]) -> None:
        if local_target is not None:
            await self._await_local(local_target)
        await self._mpv("set_pause", False)
        self.play_state = "playing"
        if self._paused_dwell is not None:
            self._start_dwell(self._paused_dwell)

    def _retire_start_context(self) -> None:
        """Invalidate the old link/group without stopping ongoing playback."""
        self._pending_prepare = None
        if self.playlist or self._preparation is not None:
            self._play_at_blocked = True
            self._cancel_pending_start()

    def _cancel_pending_start(self) -> None:
        self._visual_generation += 1
        self._direct_owner = None
        # A cancelled start must not be replayed via the direct-start path.
        if self._preparation is not None or (self._play_task and not self._play_task.done()):
            self._play_at_blocked = True
        self._preparation = None
        current = asyncio.current_task()
        for task in (self._play_task, self._barrier_task, self._resume_task,
                     self._restore_task):
            if task is not None and task is not current and not task.done():
                task.cancel()

    def _cancel_session_tasks(self) -> None:
        self._cancel_pending_start()
        self._cancel_dwell()
        # §8.5 the resync epoch belongs to the timeline we are tearing down;
        # leaving it armed would seek the NEXT item to the old item's phase.
        self._cancel_loop_boundary_sync("session_tasks_cancelled")

    async def _h_stop(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        if self.runtime_mode.current is PlaybackMode.VISUAL:
            for key in ("playlist_id", "push_id"):
                if key in payload and payload[key] != (self.playlist or {}).get(key):
                    return
            if payload.get("sync_session_id") and (
                    self._preparation is None or
                    self._preparation.session_id != payload["sync_session_id"]):
                return
            self._play_at_blocked = True
            self._pending_prepare = None
        elif self.runtime_mode.current is PlaybackMode.MUSIC:
            # Retire in-flight snapshots before yielding to mpv. Keep queue
            # position and history for the next explicit navigation command.
            self.mode_generation += 1
            self.play_state = "idle"
        self._cancel_session_tasks()
        await self._mpv("stop")
        self._apply_idle_screen()
        self.play_state = "idle"
        self._persist_last_task(None, 0, 0)

    async def _h_next(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        await self._advance(+1, explicit=True)

    async def _h_prev(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        await self._advance(-1, explicit=True)

    async def _advance(self, delta: int, explicit: bool = False) -> None:
        """§6.3 progression. `explicit` distinguishes a user prev/next from an
        automatic EOF/dwell completion. LoopMode:
          - NONE: completion holds; explicit prev/next clamps at the ends.
          - ALL : both wrap around the whole list.
          - ONE : completion repeats the current item (seamless, no move);
                  explicit prev/next still navigates with wrap.
        """
        if self.runtime_mode.current is PlaybackMode.MUSIC:
            # §6.3c honour the user's direction: prev walks the music history
            # instead of just picking the next track (pre-v1.19.7 behaviour).
            await self._play_next_music(self.mode_generation, delta)
            return
        if self.runtime_mode.current is not PlaybackMode.VISUAL or not self.playlist:
            return
        items = self.playlist.get("items", [])
        if not items:
            return
        mode = resolve_loop_mode(self.playlist)
        # ONE, on automatic completion, re-shows the current item seamlessly.
        if mode is LoopMode.ONE and not explicit:
            new_index = self.index
        else:
            wrap = mode is LoopMode.ALL or (mode is LoopMode.ONE and explicit)
            new_index = self.index + delta
            if new_index < 0 or new_index >= len(items):
                if wrap:
                    new_index %= len(items)
                else:
                    return  # NONE clamps at the boundary
        item = items[new_index]
        self._cancel_session_tasks()
        generation = self._visual_generation
        path = self.downloader.ready_path(item["item_id"])
        if not path and item["item_id"] not in self.downloader.cache_status():
            # A process restart only reindexes the first item up front.
            await asyncio.to_thread(self.downloader.restore_cached, [item])
            path = self.downloader.ready_path(item["item_id"])
        path = path or item.get("url")
        if not path or generation != self._visual_generation:
            return
        with self._cache_generation_lock:
            self.index = new_index
        # §6.1: an image is shown + its dwell armed; a video is loaded and the
        # eof watch loop auto-advances it on end.
        if item.get("type") == "image":
            await self._mpv("show_image", str(path))
            if generation != self._visual_generation:
                return
            self.play_state = "playing"
            self._arm_dwell(item)
        else:
            await self._mpv("loadfile", str(path), "replace")
            if generation != self._visual_generation:
                return
            # §6.3 ONE: let mpv loop the file inside its own decoder (seamless,
            # no reload/seam, single decoder). Other modes advance on eof.
            await self._mpv("set_loop_file", mode is LoopMode.ONE)
            if generation != self._visual_generation:
                return
            await self._mpv("set_pause", False)
            if generation != self._visual_generation:
                return
            self.play_state = "playing"
        self._persist_last_task(self.playlist.get("playlist_id"),
                                new_index, 0)

    # --- §6.3 automatic progression (image dwell + video eof) --------
    def _cancel_dwell(self) -> None:
        task = self._dwell_task
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
        self._dwell_task = None
        self._dwell_deadline = self._paused_dwell = None

    def _arm_dwell(self, item: Dict[str, Any]) -> None:
        """Hold the current image for its duration_ms (default
        DEFAULT_IMAGE_DWELL_MS) then step forward (§6.3)."""
        dwell = item.get("duration_ms") or DEFAULT_IMAGE_DWELL_MS
        self._start_dwell(max(0, int(dwell)) / 1000.0)

    def _start_dwell(self, seconds: float) -> None:
        self._cancel_dwell()
        self._dwell_deadline = self._loop_time() + seconds
        self._dwell_task = asyncio.create_task(self._dwell_then_advance(seconds))

    async def _dwell_then_advance(self, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        if (self.runtime_mode.current is PlaybackMode.VISUAL and
                self.play_state == "playing" and self._dwell_task is asyncio.current_task()):
            await self._advance(+1)

    def _music_snapshot_failed(self, snap: Dict[str, Any],
                               now: Optional[float] = None) -> bool:
        """Classify MPV load failure without treating a normal track EOF as bad."""
        now = time.monotonic() if now is None else now
        duration = int(snap.get("duration_ms", 0) or 0)
        position = int(snap.get("position_ms", 0) or 0)
        immediate_eof = bool(snap.get("eof")) and duration <= 0 and position <= 500
        stalled_idle = not bool(snap.get("eof")) and bool(snap.get("idle")) and \
            duration <= 0 and position <= 500 and \
            now - self.music_started_monotonic >= 2.0
        return immediate_eof or stalled_idle

    async def eof_watch_loop(self) -> None:
        """§6.3: a non-looping video that reaches its end has no external nudge
        to advance — mpv holds the last frame (--keep-open=yes). Poll
        `eof-reached` while a video plays and step forward once when it flips.
        Images use --image-display-duration=inf and never reach eof, so they're
        driven solely by the dwell timer."""
        seen_eof = False
        while True:
            # §6.3c a finished VIDEO holding its last frame for <=500ms is
            # invisible; the same delay between two tracks is audible silence.
            # Poll tighter while the music terminal is the active mode.
            await asyncio.sleep(
                MUSIC_EOF_POLL_S
                if self.runtime_mode.current is PlaybackMode.MUSIC
                else VISUAL_EOF_POLL_S)
            if self.play_state != "playing" or self.mpv is None:
                seen_eof = False
                continue
            item = self._current_item()
            if item is None or item.get("type") == "image":
                seen_eof = False
                continue
            mode = self.runtime_mode.current
            generation = self.mode_generation
            visual_generation = self._visual_generation
            # Manual track changes do not change the runtime mode generation.
            music_play_count = self.music_play_count
            snap = await self._mpv("snapshot") or {}
            if (self.play_state != "playing" or self.runtime_mode.current is not mode
                    or generation != self.mode_generation
                    or (mode is PlaybackMode.MUSIC and music_play_count != self.music_play_count)
                    or (mode is PlaybackMode.VISUAL and visual_generation != self._visual_generation)):
                seen_eof = False
                continue
            if self.runtime_mode.current is PlaybackMode.MUSIC and \
                    self._music_snapshot_failed(snap):
                failed_id = self.music_queue.current
                if failed_id:
                    self.music_failures.add(failed_id)
                    error = f"music_load_failed:{failed_id}"
                    if not self._errors or self._errors[-1] != error:
                        self._errors.append(error)
                seen_eof = False
                await self._advance(+1)
                continue
            if snap.get("eof"):
                if not seen_eof:
                    seen_eof = True
                    await self._advance(+1)
            else:
                seen_eof = False

    async def _h_set_volume(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        self.volume = int(payload.get("volume", self.volume))
        await self._mpv("set_volume", self.volume)

    async def _h_set_mute(self, payload, env) -> None:
        if not self._targets_me(payload):
            return
        self.muted = bool(payload.get("muted", self.muted))
        await self._mpv("set_mute", self.muted)

    async def _h_set_audio_master(self, payload, env) -> None:
        # §9.3: device_ids lists who should output sound; others mute. Default
        # (no list / empty) = everyone outputs.
        ids = payload.get("device_ids")
        if ids is None:
            self.audio_master = True
        else:
            self.audio_master = self.device_id in ids
        self.muted = not self.audio_master
        await self._mpv("set_mute", self.muted)

    def _adopt_group(self, gid) -> bool:
        if not isinstance(gid, str) or not gid or gid == self.group_id:
            return False
        self._retire_start_context()
        self.group_id = gid
        if P2PServer is not None and isinstance(self.ws, P2PServer):
            self.ws.group_id = gid
        self.state.set_group_id(gid)
        return True

    async def _h_assign_group(self, payload, env) -> None:
        if payload.get("device_id") == self.device_id:
            self._adopt_group(payload.get('group_id'))

    # --- §19 configure_device ----------------------------------------
    async def _h_configure_device(self, payload, env) -> None:
        """盒子配置(§19):改显示名 / 设组 / 设音量 / 连接(broker)。仅对本机
        device_id 生效,缺省字段不动。改动持久化,重启后保留。连接字段变更后
        写盘并重建 transport;psk 要求入站帧已签名(sig 非空)。"""
        if payload.get("device_id") != self.device_id:
            return
        # §19: configure_device is always a safe patch. Transport and secret
        # fields are rejected regardless of whether an older caller supplies a
        # request_id; they must use their dedicated command paths below.
        request_id = payload.get("request_id")
        rejected: List[Dict[str, Any]] = []
        applied: Dict[str, Any] = {}
        base = payload.get("base_revision")
        if (request_id is not None and isinstance(base, (int, float)) and
                int(base) != self.state.config_revision):
            # stale base → lost-update conflict: apply nothing, return current rev.
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "conflict": True, "revision": self.state.config_revision,
                "applied": {}, "rejected": [{"field": "_revision",
                                             "reason": "conflict"}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        for key in payload:
            if key in ("device_id", "request_id", "base_revision"):
                continue
            kind = config_mod.classify_config_field(key)
            if kind != "safe":
                rejected.append({"field": key, "reason": {
                    "transport": config_mod.REJECT_HIGH_RISK_TRANSPORT,
                    "secret": config_mod.REJECT_HIGH_RISK_SECRET,
                    "unknown": config_mod.REJECT_UNKNOWN_FIELD}[kind]})
        name = payload.get("device_name")
        name_dirty = False
        if isinstance(name, str) and name.strip():
            next_name = name.strip()
            if next_name != self.device_name:
                self.device_name = next_name
                self.state.set_device_name(self.device_name)
                if self.discovery is not None:
                    self.discovery.update_name(self.device_name)
                name_dirty = True
                applied["device_name"] = self.device_name
        gid = payload.get("group_id")
        if self._adopt_group(gid):
            applied["group_id"] = gid
        vol = payload.get("volume")
        if isinstance(vol, (int, float)):
            next_volume = max(0, min(100, int(vol)))
            if next_volume != self.volume:
                self.volume = next_volume
                await self._mpv("set_volume", self.volume)
                self.state.set_volume(self.volume)
                applied["volume"] = self.volume
        muted = payload.get("muted")
        if isinstance(muted, bool) and muted != self.muted:
            self.muted = muted
            await self._mpv("set_mute", self.muted)
            self.state.set_muted(self.muted)
            applied["muted"] = self.muted

        # `configure_device` remains the safe, low-risk path for every caller.
        # Connection wiring and secrets are only accepted by the dedicated
        # transport_configure and rotate_device_key handlers below.
        if name_dirty:
            try:
                await self._send_status()
            except Exception:
                pass
            log.info("configure_device name=%s", self.device_name)
        if request_id is not None:
            # bump the monotonic revision only when a value actually changed; a
            # no-op patch leaves it untouched. ok=True means nothing was rejected
            # (a pure no-op with no rejections is still a success).
            revision = (self.state.bump_config_revision() if applied
                        else self.state.config_revision)
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": not rejected, "conflict": False, "revision": revision,
                "applied": applied, "rejected": rejected,
                "pending": {}, "requires_restart": False}, to="controller")

    # --- §19.3 transport_configure (high-risk broker wiring) ----------
    async def _h_transport_configure(self, payload, env) -> None:
        """Dedicated high-risk path for broker_host/port/use_wss (§19.3). Kept
        OUT of the safe configure_device patch: it writes state, re-overlays cfg
        and rebuilds the live transport. An empty broker_host clears the override
        and restores auto-discovery/P2P. Emits config_patch_result as its
        terminal ack (never a plain ok)."""
        if payload.get("device_id") != self.device_id:
            return
        request_id = payload.get("request_id")
        host = payload.get("broker_host")
        if not isinstance(host, str):
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "broker_host",
                              "reason": config_mod.REJECT_INVALID_VALUE}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        host_s = host.strip()
        old_mode = self._transport_intent()
        old_host = self.state.broker_host or (
            str(self.cfg.get("broker", "host", default=""))
            if old_mode == "broker" else "")
        old_port = self.cfg.broker_port
        old_wss = self.state.use_wss
        if old_wss is None:
            old_wss = bool(self.cfg.get("broker", "use_wss", default=False))
        mode = payload.get("transport_mode")
        if mode is None:
            # Legacy clear meant "resume discovery". Sticky P2P must be explicit.
            mode = "auto" if not host_s else "broker"
        if mode not in ("auto", "broker", "p2p") or \
                ((mode == "broker") != bool(host_s)):
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "transport_mode",
                              "reason": config_mod.REJECT_INVALID_VALUE}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        port = payload.get("broker_port")
        use_wss = payload.get("use_wss")
        rollback_timeout = payload.get("rollback_timeout_ms", 30_000)
        if ("broker_port" in payload and
                (not isinstance(port, int) or isinstance(port, bool) or
                 not 1 <= port <= 65535)) or \
                ("use_wss" in payload and not isinstance(use_wss, bool)):
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "broker_port" if "broker_port" in payload
                              else "use_wss",
                              "reason": config_mod.REJECT_INVALID_VALUE}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        if (not isinstance(rollback_timeout, int) or
                isinstance(rollback_timeout, bool)):
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "rollback_timeout_ms",
                              "reason": config_mod.REJECT_INVALID_VALUE}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        rollback_timeout = max(10_000, min(120_000, rollback_timeout))
        try:
            if not host_s:
                revision = self.state.commit_transport(mode=mode, host="")
                # apply_state_transport is also the canonical inverse overlay: it
                # restores the baseline topology rather than leaving a stale broker
                # config in memory after an explicit clear.
                self._apply_transport_state()
                self.cfg.raw.setdefault("topology", {})["auto"] = mode == "auto"
                applied = {"broker_host": "", "transport_mode": mode,
                           "auto_discovery": mode == "auto"}
            else:
                revision = self.state.commit_transport(
                    mode="broker", host=host_s, port=port, use_wss=use_wss)
                self._apply_transport_state()
                applied = {"broker_host": host_s, "broker_port": self.state.broker_port,
                           "use_wss": self.state.use_wss, "transport_mode": "broker",
                           "auto_discovery": False}
        except (OSError, ValueError):
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "transport_mode",
                              "reason": "persist_failed"}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        ws = self.ws
        try:
            if ws is None:
                raise RuntimeError("transport link unavailable")
            await ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": True, "revision": revision,
                "applied": applied, "rejected": [],
                "pending": {"transport": "reconnecting"}, "requires_restart": False},
                to="controller")
            # Phase-1 readback travels over the still-live old route. Only then is
            # the transport replaced with the newly committed intent.
            await self._send_status()
        except Exception as exc:
            if self.state.config_revision == revision:
                restore_host = old_host if old_mode == "broker" else ""
                self.state.commit_transport(
                    mode=old_mode, host=restore_host,
                    port=old_port if restore_host else None,
                    use_wss=old_wss if restore_host else None)
                self._apply_transport_state()
            log.error("transport phase-1 send failed; old link retained: %s", exc)
            return
        asyncio.create_task(self._rebuild_transport_with_rollback(
            revision=revision, new_mode=mode,
            old_mode=old_mode, old_host=old_host,
            old_port=old_port, old_wss=old_wss,
            rollback_timeout_ms=rollback_timeout,
        ))

    # --- §19.5 rotate_device_key (secret material, signed-frame only) --
    async def _h_rotate_device_key(self, payload, env) -> None:
        """Dedicated path for the pre-shared key (§19.5). Only a SIGNED inbound
        frame may rotate the secret; the result NEVER echoes key material back —
        only a psk_configured flag. Refreshes AuthState and rebuilds transport so
        the new key takes effect without a restart."""
        if payload.get("device_id") != self.device_id:
            return
        request_id = payload.get("request_id")
        trusted = self.auth.has_psk or bool(self.auth.verify_keys)
        verified, _ = envelope.verify(
            self.auth.psk, env, auth_mode='required',
            key_mode=self.auth.verify_key_mode(), key_resolver=self.auth.verify_resolver())
        if not trusted or not verified:
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "psk",
                              "reason": config_mod.REJECT_UNSIGNED_FRAME}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        psk = payload.get("psk")
        if not isinstance(psk, str) or not psk.strip():
            await self.ws.send("config_patch_result", {
                "request_id": request_id, "device_id": self.device_id,
                "ok": False, "revision": self.state.config_revision, "applied": {},
                "rejected": [{"field": "psk",
                              "reason": config_mod.REJECT_INVALID_VALUE}],
                "pending": {}, "requires_restart": False}, to="controller")
            return
        self.state.set_psk(psk.strip())
        self._apply_transport_state()
        revision = self.state.bump_config_revision()
        try:
            self.auth.psk = self.cfg.psk  # type: ignore[attr-defined]
        except Exception:
            pass
        asyncio.create_task(self._rebuild_transport())
        await self.ws.send("config_patch_result", {
            "request_id": request_id, "device_id": self.device_id,
            "ok": True, "revision": revision,
            "applied": {"psk_configured": True}, "rejected": [],
            "pending": {}, "requires_restart": False}, to="controller")

    async def _rebuild_transport(self) -> Optional[int]:
        """Stop the live WS/discovery link and re-bootstrap from current cfg.

        status/thumbnail/kiosk loops keep running; only the coordinator link
        is replaced so a remote broker_host change takes effect without a
        process restart.
        """
        async with self._transport_rebuild_lock:
            self._retire_start_context()
            old_ws = self.ws
            old_ws_task = self._ws_task
            try:
                if self.discovery is not None:
                    try:
                        self.discovery.stop()
                    except Exception:
                        pass
                    self.discovery = None
                if old_ws is not None:
                    try:
                        await old_ws.stop()
                    except Exception:
                        pass
                if old_ws_task is not None and not old_ws_task.done():
                    old_ws_task.cancel()
                    try:
                        await old_ws_task
                    except (asyncio.CancelledError, Exception):
                        pass
                self.ws = None
                self._ws_task = None
                self.controller_present = bool(
                    self.cfg.get("thumbnail", "always_collect", default=False))
                self.decision = await asyncio.to_thread(self._discover_decision)
                self.ws = self._build_transport(self.decision)
                self._ws_task = asyncio.create_task(self.ws.run(), name="ws")
                if P2PServer is not None and isinstance(self.ws, P2PServer):
                    await asyncio.wait_for(self.ws.bound.wait(), timeout=5)
                    if not self.ws.listening or self._ws_task.done():
                        raise ConnectionError('P2P listener did not start')
                self._restart_discovery_only()
                return self._active_transport_generation
            except Exception as exc:
                log.exception("transport rebuild failed: %s", exc)
                self._errors.append(f"transport_rebuild:{type(exc).__name__}")
                return None

    async def _rebuild_transport_with_rollback(
            self, *, revision: int, new_mode: str, old_mode: str,
            old_host: str, old_port: int, old_wss: bool,
            rollback_timeout_ms: int) -> None:
        """Rebuild a committed transport and restore the prior route on timeout."""
        if self.state.config_revision != revision:
            return
        expected_generation = await self._rebuild_transport()
        if new_mode != "broker" and expected_generation is not None:
            return
        deadline = time.monotonic() + rollback_timeout_ms / 1000.0
        while (expected_generation is not None and time.monotonic() < deadline and
               self.state.config_revision == revision):
            if self._welcomed_transport_generation == expected_generation:
                return
            await asyncio.sleep(0.25)
        if (self.state.config_revision != revision or
                (expected_generation is not None and
                 self._welcomed_transport_generation == expected_generation)):
            return
        restore_host = old_host if old_mode == "broker" else ""
        self.state.commit_transport(
            mode=old_mode, host=restore_host,
            port=old_port if restore_host else None,
            use_wss=old_wss if restore_host else None,
        )
        self._apply_transport_state()
        self.cfg.raw.setdefault("topology", {})["auto"] = old_mode == "auto"
        log.error("transport_configure rollback revision=%s mode=%s",
                  revision, old_mode)
        await self._rebuild_transport()

    def _restart_discovery_only(self) -> None:
        """Re-bind DiscoveryResponder after a transport rebuild (§14)."""
        if DiscoveryResponder is None:
            return
        if not self.cfg.get("discovery", "enabled", default=True):
            return
        decision = self.decision
        topo = decision.topology if decision else "dedicated"
        if decision is not None and (decision.cohost_broker or topo == topology_mod.P2P):
            port = decision.listen_port or decision.port or 8770
            bh = f"{self.ip}:{port}"
        else:
            host = decision.host if decision is not None else \
                self.cfg.get("broker", "host")
            port = decision.port if decision is not None else \
                self.cfg.get("broker", "port")
            bh = f"{host}:{port}"
        self.discovery = DiscoveryResponder(
            psk=self.cfg.psk, device_id=self.device_id,
            device_name=self.device_name, ip=self.ip, broker_hint=bh,
            port=int(self.cfg.get("discovery", "udp_port", default=8772)),
            auth_mode=self.auth.mode, topology=topo,
            key_mode=self.auth.key_mode, device_key=self.auth.device_key,
            verify_keys=self.auth.verify_keys)
        self.discovery.start()

    async def _h_resume_last(self, payload, env) -> None:
        if self.runtime_mode.current is PlaybackMode.VISUAL:
            self._cancel_session_tasks()
        await self._resume_last()

    # --- helpers ------------------------------------------------------
    def _targets_me(self, payload: Dict[str, Any]) -> bool:
        """A group/single command applies to us if it names our device_id, our
        group_id, or neither (broadcast handled by broker routing)."""
        dev = payload.get("device_id")
        grp = payload.get("group_id")
        if dev is not None:
            return dev == self.device_id
        if grp is not None:
            return grp == self.group_id
        return True

    def _active_playlist(self, pid: Optional[str]) -> Optional[Dict[str, Any]]:
        if self.playlist and self.playlist.get("playlist_id") == pid:
            return self.playlist
        return None

    def _resolve_playlist(self, pid: Optional[str]) -> Optional[Dict[str, Any]]:
        return self._active_playlist(pid) or self.state.playlists.get(pid)

    def _current_item(self) -> Optional[Dict[str, Any]]:
        if self.runtime_mode.current is PlaybackMode.STANDBY:
            return None
        if self.runtime_mode.current is PlaybackMode.MUSIC:
            for item in (self.music_playlist or {}).get("items", []):
                if item.get("item_id") == self.music_queue.current:
                    return item
            return None
        if not self.playlist:
            return None
        items = self.playlist.get("items", [])
        if 0 <= self.index < len(items):
            return items[self.index]
        return None

    def _persist_last_task(self, pid: Optional[str], index: int,
                           seek_ms: int) -> None:
        if pid is None:
            self.state.set_last_task(None)
        else:
            self.state.set_last_task({
                "playlist_id": pid, "index": index, "seek_ms": seek_ms,
                "push_id": (self.playlist or {}).get("push_id"),
                "volume": self.volume, "muted": self.muted})

    async def _resume_last(self, generation: Optional[int] = None) -> None:
        """§10/§11: after a crash/reboot, return to the persisted runtime mode."""
        generation = self.mode_generation if generation is None else generation
        if generation != self.mode_generation:
            return
        if self.runtime_mode.current is PlaybackMode.STANDBY:
            self.play_state = "idle"
            self._apply_idle_screen()
            return
        if self.runtime_mode.current is PlaybackMode.MUSIC:
            await asyncio.to_thread(self.downloader.restore_cached,
                                    (self.music_playlist or {}).get('items', []))
            await self._play_next_music(self.mode_generation)
            return
        task = self.state.last_task
        if not task:
            self._apply_idle_screen()
            return
        pl = self._resolve_playlist(task.get("playlist_id"))
        if ((self.playlist is not None and pl is not self.playlist) or
                (pl and task.get("push_id") and task["push_id"] != pl.get("push_id"))):
            return
        if pl is None:
            self._apply_idle_screen()
            return
        items = pl.get("items", [])
        idx = int(task.get("index", 0))
        if not (0 <= idx < len(items)):
            self._apply_idle_screen()
            return
        with self._cache_generation_lock:
            self.playlist = pl
            self.index = idx
        item = items[idx]
        epoch = self._visual_generation

        def current() -> bool:
            return (generation == self.mode_generation and epoch == self._visual_generation
                    and self.runtime_mode.current is PlaybackMode.VISUAL)

        await asyncio.to_thread(self.downloader.restore_cached, [item])
        if not current():
            return
        path = self.downloader.ready_path(item["item_id"]) or item.get("url")
        if not path:
            self._apply_idle_screen()
            return
        self._cancel_dwell()
        await self._mpv("set_volume", int(task.get("volume", self.volume)))
        if not current():
            return
        await self._mpv("set_mute", bool(task.get("muted", self.muted)))
        if not current():
            return
        if item.get("type") == "image":
            await self._mpv("show_image", str(path))
            if not current():
                return
            self.play_state = "playing"
            self._arm_dwell(item)
            return
        await self._mpv("loadfile", str(path), "replace")
        if not current():
            return
        await self._mpv("set_loop_file",
                        resolve_loop_mode(self.playlist) is LoopMode.ONE)
        if not current():
            return
        await self._mpv("seek_abs_ms", int(task.get("seek_ms", 0)))
        if not current():
            return
        await self._mpv("set_pause", False)
        if not current():
            return
        self.play_state = "playing"

    # --- §6.4 thumbnail loop -----------------------------------------
    async def thumbnail_loop(self) -> None:
        tc = self.cfg.raw["thumbnail"]
        if not tc.get("enabled", True) or self.thumbnailer is None:
            return
        interval = float(tc.get("interval_s", 5))
        always = bool(tc.get("always_collect", False))
        while True:
            await asyncio.sleep(interval)
            ws = self.ws
            if ws is None or not ws.connected:
                continue
            # bandwidth gate (§6.4): only when a controller is present, unless
            # configured to always collect.
            if not (always or self.controller_present):
                continue
            res = await asyncio.to_thread(self.thumbnailer.capture)
            if not res or ws is not self.ws or not ws.connected:
                continue
            seq, jpeg = res
            mid = await ws.send("thumb_meta", {
                "device_id": self.device_id,
                "item_id": (self._current_item() or {}).get("item_id", ""),
                "runtime_mode": self.runtime_mode.current.value,
                "mode_generation": self.mode_generation,
                "session_id": self.thumb_session,
                "seq": seq,
                "bytes": len(jpeg), "mime": "image/jpeg"})
            if mid and ws is self.ws and ws.connected:
                await ws.send_binary(jpeg)

    # --- run ----------------------------------------------------------
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        # §14: decide client vs p2p server from discovery (blocking probe off
        # the loop), build the transport, THEN bring up OS subsystems so the
        # discovery responder can advertise the chosen topology/broker_hint.
        self.decision = await asyncio.to_thread(self._discover_decision)
        self.ws = self._build_transport(self.decision)
        self.start_os_subsystems()
        # apply persisted volume/mute and runtime mode to mpv up front
        await self._mpv("set_volume", self.volume)
        await self._mpv("set_mute", self.muted)
        await self._resume_last()
        self._ws_task = asyncio.create_task(self.ws.run(), name="ws")
        tasks = [
            # The transport task is replaceable; it must not own run's lifetime.
            asyncio.create_task(self.status_loop(), name="status"),
            asyncio.create_task(self.thumbnail_loop(), name="thumb"),
            asyncio.create_task(self.kiosk_loop(), name="kiosk"),
            asyncio.create_task(self.eof_watch_loop(), name="eof"),
        ]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def kiosk_loop(self) -> None:
        """Periodically re-assert fullscreen/ontop + taskbar-hidden (§11)."""
        while True:
            await asyncio.sleep(5.0)
            if self.kiosk is not None:
                try:
                    self.kiosk.reassert()
                except Exception:
                    pass
            await self._mpv("ensure_kiosk")

    async def shutdown(self) -> None:
        try:
            if self.ws is not None:
                await self.ws.stop()
        except Exception:
            pass
        if self._ws_task is not None:
            self._ws_task.cancel()
            await asyncio.gather(self._ws_task, return_exceptions=True)
        if self.discovery is not None:
            self.discovery.stop()
        if self.cohost_broker is not None:
            self.cohost_broker.stop()
        self.downloader.stop()
        if self.watchdog is not None:
            self.watchdog.stop()
        if self.kiosk is not None:
            self.kiosk.release()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LAN Media Wall — Windows player")
    parser.add_argument("--config", "-c", default=None,
                        help="path to config.yaml (else env LMW_CONFIG/defaults)")
    parser.add_argument("--broker", action="store_true", default=None,
                        help="§14.2 cohosted: also run the broker in-process "
                             "(this machine becomes the coordinator)")
    parser.add_argument("--pair", default=None,
                        help="§15 paste an lmw://pair?... URI to fill "
                             "host/port/group/mode/psk before connecting")
    parser.add_argument("--mode", default=None,
                        choices=["open", "optional", "required"],
                        help="§13 override auth_mode (else config/env/default)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    cfg = config_mod.load_config(args.config)
    # §15: a pairing URI overrides broker/auth/group before anything connects.
    if args.pair:
        try:
            fields = pairing_mod.parse_pairing_uri(args.pair)
            overlay = pairing_mod.pairing_to_config_overlay(fields)
            config_mod.apply_pairing(cfg, overlay)
            log.info("applied pairing URI: %s", sorted(fields))
        except pairing_mod.PairingError as exc:
            log.error("ignoring bad --pair URI: %s", exc)
    # §13: explicit --mode wins over file/env.
    if args.mode:
        cfg.raw["auth_mode"] = args.mode

    log.info("LAN Media Wall player — protocol v%d (auth_mode=%s)",
             1, cfg.auth_mode)
    player = Player(cfg, cohost=args.broker)
    log.info("device_id=%s name=%s group=%s ip=%s cohost=%s",
             player.device_id, player.device_name, player.group_id,
             player.ip, player.cohost)
    try:
        asyncio.run(player.run())
    except KeyboardInterrupt:
        log.info("interrupted, shutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
