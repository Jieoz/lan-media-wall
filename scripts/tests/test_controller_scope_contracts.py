"""Offline wiring checks. Flutter CI exercises the same paths via widgets and frames."""
from pathlib import Path
import re

LIB = Path(__file__).resolve().parents[2] / 'remote_flutter' / 'lib'
WALL = 'state/wall_state.dart'


def method(path, signature):
    source = (LIB / path).read_text(encoding='utf-8')
    body = source.split('\n  ' + signature, 1)[1]
    body = re.split(r'\n  (?=[^\s}])', body, maxsplit=1)[0]
    return re.sub(r'//[^\n]*', '', body)


def test_clear_confirmation_never_reads_a_nullable_selection_as_dispatch_target():
    body = method('ui/orchestration_pane.dart', 'Future<void> _doClearRemote(')
    before, after = body.split('await showDialog<bool>')
    guard, send = after.split('state.sendPlaylist(')
    assert 'deviceId: _deviceId' not in send, 'an offline rebuild resets _deviceId to group scope'
    assert 'final deviceId = _deviceId;' in before and 'deviceId: deviceId' in send
    assert 'mounted' in guard and 'online' in guard and 'return;' in guard


def test_cleanup_retry_uses_original_operation_instead_of_current_dry_run():
    ui = method('ui/cache_management.dart', 'void _retryCleanup(')
    assert '_dryRunCandidates' not in ui and '_reviewedPushId' not in ui
    assert '_cleanupOp' in ui and 'cacheCleanupRetry(' in ui
    retry = method(WALL, 'CacheOperation cacheCleanupRetry(')
    for field in ['deviceId', 'mode', 'dryRun', 'itemIds', 'expectedPushId', 'reason']:
        assert f'{field}: previous.{field}' in retry
    copy = method('state/cache_ops.dart', 'CacheOperation _copy(')
    assert 'itemIds: itemIds' in copy and 'expectedPushId: expectedPushId' in copy


def test_destructive_cleanup_validates_scope_before_registration():
    before = method(WALL, 'CacheOperation cacheCleanup(').split('_cacheOps.beginCleanup(')[0]
    assert 'throw ArgumentError' in before, 'unsafe input can register a sendable operation'
    assert '!dryRun' in before and "mode != 'selected'" in before
    assert 'expectedPushId.trim().isEmpty' in before and 'itemIds.isEmpty' in before
    assert 'List<String>.unmodifiable' in before


def test_prepare_and_replace_use_the_same_online_recipients():
    for signature in ('void prepare(', 'void prepareWithBarrier(', 'void sendPlaylist('):
        body = method(WALL, signature)
        assert '_onlineTargets(' in body, f'{signature} can include offline inventory'
    targets = method(WALL, 'Set<String> _onlineTargets(')
    assert 'd.online' in targets and '_p2p.resolveTargets(' in targets
    p2p = 'p2p/p2p_coordinator.dart'
    for signature in ('Set<String> sendTargets(', 'String startSync('):
        assert 'resolveTargets(' in method(p2p, signature)
    resolve = method(p2p, 'Set<String> resolveTargets(')
    assert 'connectedIds' in resolve and 'd.online' in resolve


def test_prepare_does_not_discard_missing_generations():
    identity = method(WALL, 'String? _pushIdForDeviceIds(')
    assert '.whereType<String>()' not in identity, 'null push IDs disappear before uniqueness check'
    assert 'isEmpty' in identity and 'return null' in identity


def test_empty_explicit_device_id_cannot_fall_back_to_broader_scope():
    route = method(WALL, 'String _to(')
    assert 'deviceId.trim().isEmpty' in route and 'throw ArgumentError' in route


def test_stop_requires_an_explicit_address():
    stop = method(WALL, 'void stop(')
    assert 'Commands.stop(' in stop and 'deviceId == null' in stop and 'throw ArgumentError' in stop


def test_p2p_stop_cancels_delivered_targets():
    send = method('p2p/p2p_coordinator.dart', 'Set<String> sendTargets(')
    assert "type == 'stop'" in send and 'cancelSyncForTargets(delivered)' in send


def test_cancel_preserves_siblings_and_removes_ready_votes():
    cancel = method('p2p/handshake.dart', 'void cancelForTargets(')
    assert '.any(targets.contains)' not in cancel, 'one unicast would cancel the entire group'
    assert 'removeTargets(targets)' in cancel and 'cancel(' in cancel
    prune = method('p2p/handshake.dart', 'void _removeTargets(')
    assert '_targets.removeAll(' in prune and '_ready.removeAll(' in prune


def test_explicit_save_reconnects_while_discovery_remains_idempotent():
    save = method('ui/settings_screen.dart', 'Future<void> _save(')
    assert 'forceReconnect: true' in save, 'save is treated as an ordinary discovery refresh'
    settings = method(WALL, 'Future<void> updateSettings(')
    assert 'forceReconnect' in settings and 'reconnect();' in settings
    assert '_broker.wantsConnection' in method(WALL, 'void _enterBroker(')
    assert 'reconnect();' not in method(WALL, 'void _onDiscovered(')


def test_broker_disconnect_retires_only_the_active_broker_snapshot():
    conn = method(WALL, 'void _onConn(')
    assert '!isP2p' in conn and 'ConnState.disconnected' in conn and '_resetSnapshotOwnership();' in conn


def test_removed_links_publish_offline_state_and_retire_pending_sessions():
    path = 'p2p/p2p_coordinator.dart'
    assert '_emitWall();' in method(path, 'void setPeers('), 'removed link leaves the last wall online'
    for signature in ('void _disconnect(', 'void _onLinkDone('):
        assert 'cancelSyncForTargets({deviceId})' in method(path, signature)
    reconnect = method(WALL, 'void reconnect(')
    assert '_resetSnapshotOwnership();' in reconnect.split('_p2p.setPeers')[0]


def test_direct_cache_results_belong_to_verified_sender_and_link():
    body = method('p2p/p2p_coordinator.dart', 'void _onText(')
    guard = body.split('switch (env.type)')[0]
    assert "'cache_cleanup_result'" in guard and "'cache_inventory_result'" in guard
    assert "env.payload['device_id'] != deviceId" in guard and "env.from != 'player:$deviceId'" in guard
    assert '!_verified.contains(link)' in guard


def test_cleanup_result_requires_explicit_dry_run_before_reduction():
    callback = method(WALL, 'void _onCacheCleanupResult(')
    guard = callback.split('CacheCleanupResult.fromMap(')[0]
    assert "payload['dry_run'] is! bool" in guard and 'return;' in guard


def test_checked_subset_cannot_be_overridden_by_a_larger_dry_run():
    body = method('ui/cache_management.dart', 'Future<void> _commitCleanup(')
    before, after = body.split('await showDialog<bool>')
    assert 'fromSelection || selected.isNotEmpty' in before
    assert 'fromSelect ? selected : _dryRunCandidates' in before
    assert 'generation.trim().isEmpty' in before and '_reviewedPushId' in before
    assert 'itemIds: candidates' in after and 'expectedPushId: generation' in after


def test_single_player_media_dispatch_requires_online_status_before_p2p_lookup():
    body = method(WALL, 'void sendPlaylist(')
    assert '_onlineTargets(' in body and 'affected.isEmpty' in body
    targets = method(WALL, 'Set<String> _onlineTargets(')
    before = targets.split('_p2p.resolveTargets(')[0]
    assert 'deviceById(deviceId)?.online != true' in before
