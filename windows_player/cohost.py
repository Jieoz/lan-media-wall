"""Cohosted-broker launch (protocol_spec §14.2).

Mode B: this player *also* runs the broker, in-process, so no extra machine is
needed. To other endpoints it's just a broker that happens to share a host with
one player; the local player connects to it at 127.0.0.1:8770 like any client
(topology.decide_topology handles that wiring). We UDP-announce our broker_hint
(via the existing DiscoveryResponder) so other endpoints discover us (§7).

The broker has its own package namespace. A thread alone cannot isolate
Python's module cache from similarly named player modules.

`resolve_broker_entry` is **pure** (takes a module-like object, returns a
zero-arg coroutine factory) and is unit-tested with fakes. The thread spawn is
thin I/O around it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from typing import Any, Callable, Coroutine, Dict, Optional

log = logging.getLogger("lmw.cohost")

# repo-root-relative location of the broker package (sibling of windows_player).
BROKER_DIRNAME = "broker"


def resolve_broker_entry(
    broker_module: Any, cfg: Dict[str, Any]
) -> Callable[[], Coroutine[Any, Any, None]]:
    """Return a zero-arg coroutine factory that runs the broker with `cfg`.

    Accepts either documented shape, in priority order:
      1. `run_broker(config)` — the entry named in the brief.
      2. `run(cfg)`           — the broker's actual current entry.
    Both may be sync-returning-awaitable or async def; we wrap uniformly.

    Raises AttributeError if neither entry exists, so the caller can fall back
    to "broker started separately" instead of guessing."""
    entry = None
    for name in ("run_broker", "run"):
        cand = getattr(broker_module, name, None)
        if callable(cand):
            entry = cand
            break
    if entry is None:
        raise AttributeError(
            "broker module exposes neither run_broker(config) nor run(cfg)")

    async def _factory() -> None:
        result = entry(cfg)
        if asyncio.iscoroutine(result):
            await result

    return _factory


def _load_broker_module():
    """Keep both entry points independent of the current working directory."""
    if getattr(sys, 'frozen', False):
        from broker import broker
        return broker

    # A source launch from windows_player/ doesn't have the project root
    # on sys.path. Load the sibling entry as a package without changing it.
    import importlib.util
    name = '_lmw_embedded_broker'
    if name in sys.modules:
        return sys.modules[name]
    folder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          BROKER_DIRNAME)
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(folder, 'broker.py'), submodule_search_locations=[folder])
    if spec is None or spec.loader is None:
        raise ImportError('Cannot locate embedded broker')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def build_broker_config(psk: str, *, auth_mode: str, ws_port: int = 8770,
                        discovery_port: int = 8772,
                        key_mode: str = "global",
                        base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Assemble the cfg dict the broker's entry expects.

    Starts from the broker's own DEFAULTS (`base`, passed by start() so we
    never duplicate/maintain the broker's required keys like `state_path` /
    `buffer_ms`), then layers our cohost-specific overrides. Called in tests
    with base=None to assert just the override keys."""
    cfg: Dict[str, Any] = dict(base or {})
    cfg.update({
        "psk": psk,
        "ws_port": ws_port,
        "wss_port": ws_port + 1,
        "discovery_port": discovery_port,
        "enable_discovery": False,  # the player's DiscoveryResponder announces
        "auth_mode": auth_mode,
        "key_mode": key_mode,       # §17.3: the cohost broker is authoritative
        "topology": "cohosted",
    })
    return cfg


class CohostBroker:
    """Runs the broker on a dedicated daemon thread with its own event loop, so
    it lives alongside the player's asyncio loop without sharing it."""

    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop = threading.Event()
        self._task: Optional[asyncio.Task] = None
        self.started = False
        self.error: Optional[str] = None

    def start(self) -> bool:
        """Spawn the broker. Returns True if the thread launched (the import +
        run happen on that thread; a late failure is recorded in `self.error`
        and logged, never raised into the player)."""
        try:
            module = _load_broker_module()
            factory = resolve_broker_entry(module, self.cfg)
        except Exception as exc:  # collision / missing dep / no entry
            self.error = f"{type(exc).__name__}: {exc}"
            log.error("cohost broker unavailable in-process (%s); "
                      "start the broker separately and this player will "
                      "connect to 127.0.0.1:8770", self.error)
            return False

        # Layer the broker's own DEFAULTS *underneath* our overrides so required
        # keys (state_path, buffer_ms, …) are present without us hardcoding the
        # broker's schema. Our cohost overrides (psk/ports/auth) win.
        base = getattr(module, "DEFAULTS", None)
        if isinstance(base, dict):
            merged = dict(base)
            merged.update(self.cfg)
            self.cfg = merged
            factory = resolve_broker_entry(module, self.cfg)

        def _run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            try:
                self._task = loop.create_task(factory())
                if self._stop.is_set():
                    self._task.cancel()
                loop.run_until_complete(self._task)
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # pragma: no cover - runtime broker death
                self.error = f"{type(exc).__name__}: {exc}"
                log.error("cohost broker stopped: %s", self.error)
            finally:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

        self._thread = threading.Thread(target=_run, name="cohost-broker",
                                        daemon=True)
        self._thread.start()
        self.started = True
        log.info("cohost broker thread started (mode B); local player will "
                 "connect to 127.0.0.1:%s", self.cfg.get("ws_port", 8770))
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._loop is not None and self._task is not None:
            try:
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.started = bool(self._thread and self._thread.is_alive())
