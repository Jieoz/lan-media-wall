import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:remote_flutter/net/broker_client.dart';
import 'package:remote_flutter/net/discovery.dart';
import 'package:remote_flutter/p2p/p2p_coordinator.dart';
import 'package:remote_flutter/protocol/auth_mode.dart';
import 'package:remote_flutter/protocol/envelope.dart';
import 'package:remote_flutter/protocol/messages.dart';
import 'package:remote_flutter/state/wall_state.dart';
import 'package:remote_flutter/ui/cache_management.dart';
import 'package:remote_flutter/ui/connection_status.dart';
import 'package:remote_flutter/ui/orchestration_pane.dart';
import 'package:remote_flutter/ui/settings_screen.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'controller_state_audit_test.dart' show RecordingBroker;
import 'p2p_coordinator_test.dart' show FakeWsLink;

// Unlike a passive recorder, keep the same connection intent as BrokerClient.
class _LiveBroker extends RecordingBroker {
  _LiveBroker(super.codec);

  @override
  bool wantsConnection = false;

  @override
  void connect({required String host, required int port, bool secure = false}) {
    super.connect(host: host, port: port, secure: secure);
    wantsConnection = true;
  }

  @override
  void disconnect() {
    wantsConnection = false;
    super.disconnect();
  }
}

const clip = MediaItem(itemId: 'clip', type: 'video', name: 'Clip', url: 'http://media.invalid/clip');

WallSnapshot _wall({bool aOnline = true, bool bOnline = true, String? generation = 'initial'}) =>
    WallSnapshot(groups: const [WallGroup(groupId: 'g', members: ['a', 'b'])], devices: [
      DeviceStatus(deviceId: 'a', deviceName: 'Panel A', groupId: 'g', online: aOnline,
          pushId: generation, capabilities: const ['cache_inventory_v1', 'cache_cleanup_v1'],
          activePlaylist: const ActivePlaylist(playlistId: 'pl', groupId: 'g',
              sync: true, loopMode: LoopMode.all, items: [clip])),
      DeviceStatus(deviceId: 'b', deviceName: 'Panel B', groupId: 'g', online: bOnline),
    ]);

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late WallState state;
  late RecordingBroker broker;
  late P2pCoordinator p2p;
  late Map<String, FakeWsLink> links;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    final codec = EnvelopeCodec(psk: '', fromAddress: 'controller:c1', authMode: AuthMode.open);
    broker = _LiveBroker(codec);
    links = {};
    p2p = P2pCoordinator(codec: codec, controllerId: 'c1',
        linkFactory: (uri) => links[uri.host] = FakeWsLink(uri));
    state = WallState()..controllerId = 'c1'
      ..debugAttachLinks(codec: codec, broker: broker,
          discovery: Discovery(codec: codec, controllerId: 'c1'), p2p: p2p);
  });
  tearDown(() => state.dispose());

  Future<void> useBroker() async {
    await state.updateSettings(host: 'broker.invalid', connectionMode: ConnectionMode.broker);
    broker.onWall!(_wall());
  }

  Future<void> showPane(WidgetTester t, Widget pane) async {
    await t.binding.setSurfaceSize(const Size(1100, 1600));
    addTearDown(() => t.binding.setSurfaceSize(null));
    await t.pumpWidget(ChangeNotifierProvider.value(value: state,
        child: MaterialApp(home: Scaffold(body: pane))));
  }

  void replace({String? deviceId}) => state.sendPlaylist(playlistId: 'pl',
      groupId: 'g', sync: true, loopMode: LoopMode.all, items: const [clip],
      mode: 'replace', deviceId: deviceId);

  void playerFrame(String id, String type, Map<String, dynamic> payload) {
    final sender = EnvelopeCodec(psk: '', fromAddress: 'player:$id', authMode: AuthMode.open);
    p2p.handleFrame(id, sender.build(type: type, to: 'controller:c1',
        payload: {'device_id': id, 'group_id': 'g', ...payload}).toJson());
  }

  const peers = [AnnounceInfo(deviceId: 'a', deviceName: 'A', ip: 'ha'),
      AnnounceInfo(deviceId: 'b', deviceName: 'B', ip: 'hb')];
  Future<void> usePeers(WidgetTester t) async {
    state.debugIngestDiscovered(peers);
    for (final link in links.values) {
      link.completeReady();
    }
    await t.pump();
    for (final id in ['a', 'b']) {
      playerFrame(id, 'status', {'online': true});
      links['h$id']!.sent.clear();
    }
  }

  test('broker disconnect drops online status until a fresh wall arrives', () async {
    await useBroker();
    final oldWall = broker.onWall!;
    expect(broker.onState, isNotNull, reason: 'debugAttachLinks must wire the real connection handler');
    broker.onState!(ConnState.disconnected);
    oldWall(_wall());
    expect(state.deviceById('a')?.online, isFalse);
    broker.onState!(ConnState.connected);
    expect(state.deviceById('a')?.online, isFalse);
    broker.onWall!(_wall());
    expect(state.deviceById('a')?.online, isTrue);
  });

  testWidgets('save and reconnect redials the same broker once and retires old wall', (t) async {
    await useBroker();
    final oldWall = broker.onWall!;
    state.debugIngestDiscovered(peers);
    expect(broker.connects, 1, reason: 'a discovery refresh preserves the live session');
    expect(state.devices.every((d) => d.online), isTrue);
    await showPane(t, const SettingsScreen());
    await t.tap(find.text('保存并重连'));
    await t.pumpAndSettle();
    expect(broker.connects, 2);
    expect(broker.wantsConnection, isTrue);
    oldWall(_wall());
    expect(state.devices, hasLength(2));
    expect(state.devices.any((d) => d.online), isFalse);
    broker.onWall!(_wall(bOnline: false));
    expect(state.devices.where((d) => d.online).single.deviceId, 'a');
  });

  testWidgets('save and reconnect replaces P2P links without adopting the old session', (t) async {
    await usePeers(t);
    final previous = links['ha'];
    final oldWall = p2p.onWall!;
    state.debugIngestDiscovered(peers);
    expect(links['ha'], same(previous));
    replace();
    state.prepare(playlistId: 'pl', groupId: 'g');
    await showPane(t, const SettingsScreen());
    await t.tap(find.text('保存并重连'));
    await t.pumpAndSettle();
    expect(links['ha'], isNot(same(previous)));
    oldWall(_wall());
    expect(state.devices.any((d) => d.online), isFalse);
    expect(p2p.handshake.pending, 0);
    links['ha']!.completeReady();
    await t.pump();
    expect(state.connected, isFalse);
    playerFrame('a', 'status', {'online': true});
    expect(state.devices.where((d) => d.online).single.deviceId, 'a');
  });

  testWidgets('P2P removal clears raw online only for the removed player', (t) async {
    await usePeers(t);
    state.debugIngestDiscovered([peers.last]);
    expect(state.deviceById('a')?.online, isFalse);
    expect(state.deviceById('b')?.online, isTrue);
    expect(state.p2pPeers, 1);
    expect(p2p.connectedIds, {'b'});
  });

  for (final barrier in [true, false]) {
    void prepare() {
      if (barrier) {
        state.prepareWithBarrier(playlistId: 'pl', groupId: 'g');
      } else {
        state.prepare(playlistId: 'pl', groupId: 'g');
      }
    }

    test('group ignores offline old job, barrier=$barrier', () async {
      await useBroker();
      replace(deviceId: 'b');
      broker.onWall!(_wall(bOnline: false));
      replace();
      final current = broker.sent.last.payload['push_id'];
      expect(current, isNotEmpty);
      expect(current, isNot(broker.sent.first.payload['push_id']));
      prepare();
      expect(broker.sent.last.type, 'prepare');
      expect(broker.sent.last.to, 'group:g');
      expect(broker.sent.last.payload['push_id'], current);
      broker.onWall!(_wall());
      expect(prepare, throwsStateError, reason: 'online members have conflicting jobs');
    });

    test('unassigned online member blocks group prepare, barrier=$barrier', () async {
      await useBroker();
      replace(deviceId: 'a');
      expect(prepare, throwsStateError);
      expect(broker.sent, hasLength(1));
    });

    testWidgets('P2P uses the same live group for playlist and prepare, barrier=$barrier', (t) async {
      await usePeers(t);
      replace(deviceId: 'b');
      playerFrame('b', 'status', {'online': false});
      links['hb']!.sent.clear();
      replace();
      prepare();
      final frames = links['ha']!.sent.map(Envelope.fromJson).toList();
      expect(frames.map((e) => e.type), ['playlist', 'prepare']);
      expect(frames.last.payload['push_id'], frames.first.payload['push_id']);
      expect(links['hb']!.sent, isEmpty);
      playerFrame('a', 'ready', {'prepare_id': frames.last.payload['prepare_id']});
      expect(Envelope.fromJson(links['ha']!.sent.last).type, 'play_at');
    });
  }

  testWidgets('P2P unicast cannot use stale job on a verified but offline player', (t) async {
    await usePeers(t);
    replace(deviceId: 'b');
    playerFrame('b', 'status', {'online': false});
    links['hb']!.sent.clear();
    expect(() => state.prepareWithBarrier(playlistId: 'pl', groupId: 'g', deviceId: 'b'),
        throwsStateError);
    expect(() => replace(deviceId: 'b'), throwsStateError);
    expect(links['hb']!.sent, isEmpty);
    expect(links['ha']!.sent, isEmpty);
    expect(p2p.handshake.pending, 0);
  });

  test('blank device ID cannot turn playlist, barrier or stop into group dispatch', () async {
    await useBroker();
    replace();
    broker.sent.clear();
    for (final id in ['', '  ']) {
      expect(() => replace(deviceId: id), throwsArgumentError);
      expect(() => state.prepareWithBarrier(playlistId: 'pl', groupId: 'g', deviceId: id),
          throwsArgumentError);
      expect(() => state.stop(groupId: 'g', deviceId: id), throwsArgumentError);
    }
    expect(broker.sent, isEmpty);
  });

  test('broker stop has one explicit scope and never uses a broadcast fallback', () async {
    await useBroker();
    replace();
    state.prepareWithBarrier(playlistId: 'pl', groupId: 'g');
    state.stop(deviceId: 'a', groupId: 'g');
    expect(broker.sent.last.type, 'stop');
    expect(broker.sent.last.to, 'player:a');
    expect(broker.sent.last.payload, {'device_id': 'a'});
    state.stop(groupId: 'g');
    expect(broker.sent.last.to, 'group:g');
    expect(broker.sent.last.payload, {'group_id': 'g'});
    expect(() => state.stop(), throwsArgumentError);
    expect(broker.sent, hasLength(4));
  });

  for (final group in [true, false]) {
    testWidgets('stop removes only its ready targets from the pending barrier, group=$group', (t) async {
      await usePeers(t);
      replace();
      state.prepareWithBarrier(playlistId: 'pl', groupId: 'g');
      final a = links['ha']!;
      final b = links['hb']!;
      final id = Envelope.fromJson(a.sent.last).payload['prepare_id'];
      expect(id, isNotEmpty);
      playerFrame('a', 'ready', {'prepare_id': id});
      expect(p2p.handshake.pending, 1);
      a.sent.clear();
      b.sent.clear();
      if (group) {
        state.stop(groupId: 'g');
      } else {
        state.stop(deviceId: 'a');
      }
      playerFrame('a', 'ready', {'prepare_id': id});
      playerFrame('b', 'ready', {'prepare_id': id});
      await t.pump(const Duration(seconds: 121));
      expect(a.sent.map(Envelope.fromJson).map((e) => e.type), ['stop']);
      expect(b.sent.map(Envelope.fromJson).map((e) => e.type), [group ? 'stop' : 'play_at']);
      expect(p2p.handshake.pending, 0);
    });
  }

  testWidgets('stop withdraws ready A before timeout', (t) async {
    await usePeers(t);
    replace();
    state.prepare(playlistId: 'pl', groupId: 'g');
    final id = Envelope.fromJson(links['ha']!.sent.last).payload['prepare_id'];
    playerFrame('a', 'ready', {'prepare_id': id});
    state.stop(deviceId: 'a');
    await t.pump(const Duration(seconds: 3));
    expect(Envelope.fromJson(links['ha']!.sent.last).type, 'stop');
    expect(p2p.handshake.pending, 0);
  });

  testWidgets('P2P cache replies must come from the addressed live player', (t) async {
    await usePeers(t);
    playerFrame('a', 'status', {
      'online': true, 'push_id': 'initial',
      'capabilities': ['cache_cleanup_v1', 'cache_inventory_v1'],
    });
    p2p.onCacheCleanupResult = state.debugIngestCacheCleanupResult;
    p2p.onCacheInventoryResult = state.debugIngestCacheInventoryResult;
    for (final inventory in [false, true]) {
      final op = inventory ? state.cacheInventory(deviceId: 'a') :
          state.cacheCleanup(deviceId: 'a', dryRun: true);
      final frame = Envelope.fromJson(links['ha']!.sent.last);
      expect(frame.to, 'player:a');
      expect(frame.payload['device_id'], 'a');
      expect(links['hb']!.sent, isEmpty);
      final payload = {'device_id': 'a', 'request_id': op.requestId, 'ok': true,
        'dry_run': true, 'operation_fingerprint': op.operationFingerprint,
        'observed_push_id': 'initial'};
      playerFrame('b', '${frame.type}_result', payload);
      expect(state.cacheHasPending('a'), isTrue);
      playerFrame('a', '${frame.type}_result', payload);
      expect(state.cacheHasPending('a'), isFalse);
    }
  });

  test('malformed dry_run cannot settle an actual deletion', () async {
    await useBroker();
    final op = state.cacheCleanup(deviceId: 'a', mode: 'selected',
        itemIds: ['x'], expectedPushId: 'initial');
    final result = {'device_id': 'a', 'request_id': op.requestId, 'ok': true,
        'operation_fingerprint': op.operationFingerprint};
    state.debugIngestCacheCleanupResult(result);
    expect(state.cacheHasPending('a'), isTrue);
    state.debugIngestCacheCleanupResult({...result, 'dry_run': 'false'});
    expect(state.cacheHasPending('a'), isTrue);
    state.debugIngestCacheCleanupResult({...result, 'dry_run': false});
    expect(state.cacheHasPending('a'), isFalse);
  });

  for (final priorDryRun in [false, true]) {
    testWidgets('retry replays confirmed IDs and generation, prior dry run=$priorDryRun', (t) async {
      await useBroker();
      await showPane(t, CacheManagementView(state: state, deviceId: 'a', deviceName: 'A'));
      if (priorDryRun) {
        await t.tap(find.text('演练(不删除)'));
        await t.pump();
        final dry = state.cacheOperations.single;
        state.debugIngestCacheCleanupResult({
          'request_id': dry.requestId, 'device_id': 'a', 'dry_run': true, 'ok': true,
          'operation_fingerprint': dry.operationFingerprint, 'observed_push_id': 'old',
          'deleted': [for (final id in ['x', 'y', 'z']) {'item_id': id}],
        });
        await t.pumpAndSettle();
        expect(find.text('清理演练 3 项'), findsOneWidget);
      }
      await t.tap(find.text('刷新清单'));
      await t.pump();
      state.debugIngestCacheInventoryResult({
        'request_id': broker.sent.last.payload['request_id'], 'device_id': 'a',
        'items': [for (final id in ['x', 'y', 'z']) {'item_id': id}],
      });
      await t.pumpAndSettle();
      await t.tap(find.text('z'));
      await t.pump();
      await t.tap(find.text('x'));
      await t.pump();
      // The existing UI gives an explicit selection priority over a dry run.
      await t.tap(find.byKey(Key(priorDryRun ? 'cache-commit-cleanup' : 'cache-commit-selected')));
      await t.pumpAndSettle();
      await t.tap(find.text('确认清理'));
      await t.pump();
      final original = broker.sent.last;
      expect(original.payload['item_ids'], ['z', 'x']);
      expect(original.payload['expected_push_id'], 'initial');
      final op = state.cacheOperations.last;
      state.debugIngestCacheCleanupResult({
        'request_id': op.requestId, 'device_id': 'a', 'dry_run': false, 'ok': false,
        'operation_fingerprint': op.operationFingerprint, 'error': 'delete_failed',
      });
      broker.onWall!(_wall(generation: 'changed'));
      await t.pumpAndSettle();
      await t.tap(find.text('y'));
      await t.pump();
      await t.tap(find.text('重试'));
      await t.pump();
      final retry = broker.sent.last;
      expect(retry.type, 'cache_cleanup');
      expect(retry.to, 'player:a');
      expect(retry.payload['request_id'], isNot(op.requestId));
      expect(retry.payload, {...original.payload, 'request_id': state.cacheOperations.last.requestId});
      expect(state.cacheOperations.last.operationFingerprint, op.operationFingerprint);
      await t.pumpWidget(const SizedBox.shrink());
    });
  }

  testWidgets('dry-run deletion requires the exact observed generation even when wall is newer', (t) async {
    await useBroker();
    await showPane(t, CacheManagementView(state: state, deviceId: 'a', deviceName: 'A'));
    for (final observed in <Object?>[null, '  ', 7, 'reviewed']) {
      await t.tap(find.text('演练(不删除)'));
      await t.pump();
      final op = state.cacheOperations.last;
      state.debugIngestCacheCleanupResult({
        'request_id': op.requestId, 'device_id': 'a', 'dry_run': true, 'ok': true,
        'operation_fingerprint': op.operationFingerprint, 'observed_push_id': observed,
        'deleted': [{'item_id': 'candidate'}],
      });
      await t.pumpAndSettle();
      await t.tap(find.byKey(const Key('cache-commit-cleanup')));
      await t.pumpAndSettle();
      if (observed != 'reviewed') {
        expect(find.text('确认清理'), findsNothing);
        expect(broker.sent.last.payload['dry_run'], isTrue);
        continue;
      }
      broker.onWall!(_wall(generation: 'latest'));
      await t.tap(find.text('确认清理'));
      await t.pump();
      expect(broker.sent.last.payload['item_ids'], ['candidate']);
      expect(broker.sent.last.payload['expected_push_id'], observed);
      expect(broker.sent.last.payload['dry_run'], isFalse);
    }
    await t.pumpWidget(const SizedBox.shrink());
  });

  test('cleanup rejects missing scope or generation before queuing or sending', () async {
    await useBroker();
    for (final token in <String?>[null, '', '  ']) {
      expect(() => state.cacheCleanup(deviceId: 'a', mode: 'selected',
          itemIds: ['x'], expectedPushId: token), throwsArgumentError);
    }
    expect(() => state.cacheCleanup(deviceId: 'a'), throwsArgumentError);
    for (final ids in <List<String>>[[], ['x', ' ']]) {
      expect(() => state.cacheCleanup(deviceId: 'a', mode: 'selected',
          itemIds: ids, expectedPushId: 'initial'), throwsArgumentError);
    }
    expect(broker.sent, isEmpty);
    expect(state.cacheOperations, isEmpty);
  });

  for (final disconnect in [true, false]) {
    testWidgets('clear binds the dialog to A, disconnect=$disconnect', (t) async {
      await useBroker();
      await showPane(t, const OrchestrationPane());
      await t.tap(find.text('选择已连接设备'));
      await t.pumpAndSettle();
      await t.tap(find.descendant(of: find.byType(DropdownMenuItem<String>),
          matching: find.text('Panel A')).last);
      await t.pumpAndSettle();
      await t.tap(find.text('停止播放并清空设备列表'));
      await t.pumpAndSettle();
      final confirm = find.text('停止并清空该设备「Panel A」');
      expect(confirm, findsOneWidget);
      broker.onWall!(_wall(aOnline: !disconnect));
      await t.pump();
      await t.tap(confirm);
      await t.pumpAndSettle();
      if (disconnect) {
        expect(broker.sent, isEmpty, reason: 'B is still online in group g');
      } else {
        expect(broker.sent.single.to, 'player:a');
        expect(broker.sent.single.type, 'playlist');
        expect(broker.sent.single.payload['mode'], 'replace');
        expect(broker.sent.single.payload['items'], isEmpty);
      }
    });
  }
}
