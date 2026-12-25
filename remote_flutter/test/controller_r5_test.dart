import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:remote_flutter/net/broker_client.dart';
import 'package:remote_flutter/net/discovery.dart';
import 'package:remote_flutter/p2p/p2p_coordinator.dart';
import 'package:remote_flutter/protocol/auth_mode.dart';
import 'package:remote_flutter/protocol/envelope.dart';
import 'package:remote_flutter/protocol/messages.dart';
import 'package:remote_flutter/state/broker_migration.dart';
import 'package:remote_flutter/state/wall_state.dart';
import 'package:remote_flutter/ui/connection_status.dart';
import 'package:remote_flutter/ui/orchestration_pane.dart';
import 'package:remote_flutter/ui/settings_screen.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'controller_state_audit_test.dart' show RecordingBroker;
import 'p2p_coordinator_test.dart' show FakeWsLink;

const _clip = MediaItem(itemId: 'x', name: 'Clip', type: 'video',
    url: 'http://media.invalid/x');
const _peer = AnnounceInfo(deviceId: 'a', deviceName: 'Panel A',
    ip: 'ha', topology: 'p2p');
const _oldConfig = ConfigSnapshot(revision: 7, transportMode: 'broker',
    brokerHost: 'old.invalid', brokerPort: 8771, useWss: true);

// A moved player retains the original playlist, including its old group_id.
WallSnapshot _wall({String playlistGroup = 'left', bool online = true,
    RuntimeMode mode = RuntimeMode.visual}) => WallSnapshot(
  groups: const [
    WallGroup(groupId: 'left', name: 'Left', members: ['a']),
    WallGroup(groupId: 'right', name: 'Right', members: ['b']),
  ],
  devices: [
    DeviceStatus(deviceId: 'a', deviceName: 'Panel A', groupId: 'left',
        online: online, audioMaster: true, runtimeMode: mode,
        playlistId: 'original', pushId: 'current',
        configCapabilities: const ConfigCapabilities(supportsTransportConfigure: true),
        configSnapshot: _oldConfig,
        activePlaylist: ActivePlaylist(playlistId: 'original', groupId: playlistGroup,
            pushId: 'current', sync: true, loopMode: LoopMode.all, items: const [_clip])),
    const DeviceStatus(deviceId: 'b', deviceName: 'Panel B', groupId: 'right',
        online: true, audioMaster: true),
  ],
);

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late WallState state;
  late RecordingBroker broker;
  late Discovery discovery;
  late P2pCoordinator p2p;
  late Map<String, FakeWsLink> links;

  setUp(() {
    SharedPreferences.setMockInitialValues({});
    final codec = EnvelopeCodec(psk: '', fromAddress: 'controller:c1', authMode: AuthMode.open);
    broker = RecordingBroker(codec);
    discovery = Discovery(codec: codec, controllerId: 'c1');
    links = {};
    p2p = P2pCoordinator(codec: codec, controllerId: 'c1',
        linkFactory: (uri) => links[uri.host] = FakeWsLink(uri));
    state = WallState()..controllerId = 'c1'
      ..debugAttachLinks(codec: codec, broker: broker, discovery: discovery, p2p: p2p);
  });
  tearDown(() => state.dispose());

  Future<void> useBroker([WallSnapshot? snapshot]) async {
    await state.updateSettings(host: 'old.invalid', port: 8771, secure: true,
        connectionMode: ConnectionMode.broker);
    broker.onState!(ConnState.connected);
    broker.onWall!(snapshot ?? _wall());
  }

  Future<void> showPane(WidgetTester t, [Widget pane = const OrchestrationPane()]) async {
    await t.binding.setSurfaceSize(const Size(1100, 2200));
    addTearDown(() => t.binding.setSurfaceSize(null));
    await t.pumpWidget(ChangeNotifierProvider.value(value: state,
        child: MaterialApp(home: Scaffold(body: pane))));
  }

  Future<void> tap(WidgetTester t, String label) async {
    await t.tap(find.text(label));
    await t.pumpAndSettle();
  }

  Future<void> chooseA(WidgetTester t) async {
    await tap(t, '选择已连接设备');
    await t.tap(find.descendant(of: find.byType(DropdownMenuItem<String>),
        matching: find.text('Panel A')).last);
    await t.pumpAndSettle();
  }

  test('F01 fleet OTA has an explicit Broker player scope', () async {
    await useBroker();
    void update({String? device, String? group}) => state.updateApp(
        url: 'http://media.invalid/player.apk', versionCode: 2000,
        sha256: 'a' * 64, groupId: group, deviceId: device);
    update(device: 'a');
    update(group: 'left');
    expect(() => update(device: ' '), throwsArgumentError);
    update();
    expect(broker.sent.map((e) => e.type), everyElement('update_app'));
    expect(broker.sent.map((e) => e.to), ['player:a', 'group:left', 'all']);
  });

  testWidgets('F02 group load cannot redirect a replace to the former group', (t) async {
    await useBroker(_wall(playlistGroup: 'right'));
    await showPane(t);
    await tap(t, '载入分组当前清单');
    await tap(t, '只缓存不播');
    expect(broker.sent.map((e) => e.type), ['playlist', 'cache_prefetch']);
    expect(broker.sent.map((e) => e.to), everyElement('group:left'));
    expect(broker.sent.first.payload['group_id'], 'left');
  });

  testWidgets('F03 device readback cannot redirect group playback to the former group', (t) async {
    await useBroker(_wall(playlistGroup: 'right'));
    await showPane(t);
    await chooseA(t);
    await tap(t, '替换并播放');
    expect(broker.sent.map((e) => e.type), ['playlist', 'cache_prefetch', 'prepare']);
    expect(broker.sent.map((e) => e.to), everyElement('group:left'));
    expect(broker.sent.last.payload['group_id'], 'left');
  });

  testWidgets('F04 offline device selection cannot silently widen append to siblings', (t) async {
    WallSnapshot together(bool online) {
      final devices = _wall(online: online).devices;
      return WallSnapshot(groups: const [WallGroup(groupId: 'left', members: ['a', 'b'])],
          devices: [devices.first, devices.last.copyWith(groupId: 'left')]);
    }
    await useBroker(together(true));
    await showPane(t);
    await chooseA(t);
    await tap(t, '追加到当前列表');
    expect(broker.sent.map((e) => e.to), ['player:a', 'player:a']);
    broker.sent.clear();
    broker.onWall!(together(false));
    await t.pumpAndSettle();
    await tap(t, '追加到当前列表');
    expect(broker.sent, isEmpty, reason: 'B is online but the operator chose A');
  });

  testWidgets('F05 replace and play preflights the last visual member before writing', (t) async {
    await useBroker();
    await showPane(t);
    await tap(t, '载入分组当前清单');
    broker.onWall!(_wall(mode: RuntimeMode.music));
    await t.pumpAndSettle();
    await tap(t, '替换并播放');
    expect(broker.sent, isEmpty, reason: 'No visual target; do not replace the saved visual list');
    expect(state.deviceProgress('a'), isNull);
  });

  testWidgets('F06 audio master selection follows the newly selected group', (t) async {
    await useBroker();
    await showPane(t);
    await tap(t, '应用出声台');
    expect(broker.sent.single.payload['device_ids'], ['a']);
    await tap(t, 'Left · 1台 · 同步');
    await t.tap(find.descendant(of: find.byType(DropdownMenuItem<String>),
        matching: find.text('Right · 1台 · 同步')).last);
    await t.pumpAndSettle();
    await tap(t, '应用出声台');
    expect(broker.sent.last.type, 'set_audio_master');
    expect(broker.sent.last.to, 'group:right');
    expect(broker.sent.last.payload['device_ids'], ['b']);
  });

  DeviceStatus cached(String id, Map<String, String> cache, {String push = 'job'}) =>
      DeviceStatus(deviceId: id, online: true, groupId: 'left', pushId: push, cache: cache);

  test('F07 device progress cannot round up to 100 before the last ready', () {
    state.debugBeginPushJob(['a'], ['x', 'y'], pushId: 'job');
    void report(String phase) => state.debugIngestWall(WallSnapshot(devices: [
      cached('a', {'x': 'ready', 'y': phase}),
    ]));
    report('verifying');
    expect(state.deviceProgress('a')!.readyItems, 1);
    expect(state.deviceProgress('a')!.percent, 99);
    report('ready');
    expect(state.deviceProgress('a')!.percent, 100);
  });

  test('F08 batch progress cannot round up to 100 before the last device', () {
    const ids = ['a', 'b'];
    state.debugBeginPushJob(ids, ['x'], pushId: 'job');
    void report(String phase) => state.debugIngestWall(WallSnapshot(devices: [
      cached('a', {'x': 'ready'}), cached('b', {'x': phase}),
    ]));
    report('downloading:99%');
    expect(state.batchProgress(ids).completeDevices, 1);
    expect(state.batchProgress(ids).percent, 99);
    report('ready');
    expect(state.batchProgress(ids).percent, 100);
  });

  test('F09 Broker disconnect interrupts in-flight progress before a late ready', () async {
    await useBroker();
    state.sendPlaylist(playlistId: 'pl', groupId: 'left', mode: 'replace',
        sync: true, loopMode: LoopMode.all, items: const [_clip]);
    final push = broker.sent.single.payload['push_id'] as String;
    void report(String phase) => broker.onWall!(WallSnapshot(devices: [
      cached('a', {'x': phase}, push: push),
    ]));
    report('downloading:84%');
    expect(state.deviceProgress('a')!.percent, 84);
    broker.onState!(ConnState.disconnected);
    expect(state.deviceById('a')!.online, isFalse);
    final interrupted = state.deviceProgress('a')!.hasError;
    broker.onState!(ConnState.connected);
    report('ready');
    final after = state.deviceProgress('a')!;
    expect([interrupted, after.hasError, after.percent, after.isComplete],
        [true, true, 84, false]);
  });

  String switchA() => state.configureTransport(deviceId: 'a',
      brokerHost: 'new.invalid', brokerPort: 8770, useWss: false, transportMode: 'broker');
  LinkPhase phase(String id) => state.wallDevices.singleWhere((d) => d.deviceId == id).phase;

  test('F10 stale Broker snapshot cannot acknowledge a pending endpoint change', () async {
    await useBroker();
    expect(phase('a'), LinkPhase.connected);
    switchA();
    expect(phase('a'), isNot(LinkPhase.connected));
    broker.onWall!(_wall()); // Same old host and revision, before any result.
    expect(phase('b'), LinkPhase.connected);
    expect(phase('a'), isNot(LinkPhase.connected));
  });

  test('F11 unrelated patch failure cannot settle a transport request', () async {
    await useBroker();
    final patch = state.configureDevice(deviceId: 'a', volume: 40, baseRevision: 6);
    final transport = switchA();
    void reject(String id) => broker.onConfigPatchResult!({
      'request_id': id, 'device_id': 'a', 'ok': false, 'conflict': true, 'revision': 7,
    });
    reject(patch);
    expect(phase('a'), isNot(LinkPhase.connected));
    reject(transport);
    expect(phase('a'), LinkPhase.connected);
  });

  test('F12 migration needs a single poll with all players online together', () async {
    final batch = BrokerMigrationBatch(
        target: const BrokerTarget(host: 'new.invalid', port: 8770, secure: false),
        deviceIds: ['a', 'b']);
    final applies = <String>[];
    var poll = 0;
    final runner = BrokerMigrationRunner(
      probe: (_) async {},
      apply: (id, _) async { applies.add(id); },
      switchController: (_) async {},
      isConnected: (id, _) => poll >= 2 || (poll == 0 ? id == 'a' : id == 'b'),
      delay: (_) async {
        if (++poll > 2) throw StateError('both players were already online');
      },
    );
    await runner.run(batch: batch);
    expect(applies, ['a', 'b']);
    expect(batch.allConnected, isTrue);
    expect(poll, 2, reason: 'A was gone when B first connected');
  });

  void identify(String key) {
    final player = EnvelopeCodec(psk: '', fromAddress: 'player:a', authMode: AuthMode.open);
    p2p.handleFrame(key, player.build(type: 'status', to: 'controller:c1', payload: {
      'device_id': 'a', 'online': true, 'group_id': 'left',
      'config_snapshot': {'revision': 8, 'transport': {'transport_mode': 'p2p', 'broker_host': ''}},
    }).toJson());
  }

  test('F13 automatic P2P does not inherit the old Broker WSS setting', () async {
    await useBroker();
    state.debugIngestDiscovered(const [_peer]);
    expect(links, isEmpty);
    await state.updateSettings(connectionMode: ConnectionMode.autoP2p);
    expect(links['ha']!.uri, Uri.parse('ws://ha:8770'));
  });

  test('F14 direct discovery uses the Windows player advertised listener port', () {
    final info = AnnounceInfo.fromMap({
      'device_id': 'a', 'device_name': 'Panel A', 'ip': '192.0.2.5',
      'topology': 'p2p', 'broker_hint': '192.0.2.5:9080',
    });
    expect(info.brokerEndpoint, isNull);
    state.debugIngestDiscovered([info]);
    expect(state.isP2p, isTrue);
    expect(broker.connects, 0);
    expect(links.values.single.uri, Uri.parse('ws://192.0.2.5:9080'));
  });

  test('F15 manual pairing dials and identifies the specified nondefault port', () async {
    expect(state.addDeviceFromPairUri('lmw://pair?host=ha&port=9080&mode=open'), isNotNull);
    final link = links['ha']!;
    link.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('ha:9080');
    expect(link.uri.port, 9080);
    expect(p2p.connectedIds, {'a'});
    expect(state.wallDevices.single.deviceId, 'a');
  });

  test('F16 a fresh announcement restores a forgotten player to the visible wall', () async {
    state.debugIngestDiscovered(const [_peer]);
    links['ha']!.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('a');
    expect(phase('a'), LinkPhase.connected);
    await state.forgetDevice('a');
    expect(state.wallDevices, isEmpty);
    expect(p2p.connectedIds, isEmpty);
    state.debugIngestDiscovered(const [_peer]);
    links['ha']!.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('a');
    expect(p2p.connectedIds, {'a'});
    expect(state.wallDevices.map((d) => d.deviceId), ['a']);
    expect(phase('a'), LinkPhase.connected);
  });

  test('F17 forgetting a rebound player clears the original discovery key', () async {
    state.addDeviceFromPairUri('lmw://pair?host=ha&port=8770&mode=open');
    links['ha']!.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('ha:8770');
    expect(state.wallDevices.single.deviceId, 'a');
    await state.forgetDevice('a');
    expect(p2p.connectedIds, isEmpty);
    expect(discovery.devices, isEmpty, reason: 'manual placeholder must not be persisted');
    discovery.addManual(const AnnounceInfo(deviceId: 'b', deviceName: 'Panel B', ip: 'hb'));
    await Future<void>.delayed(Duration.zero);
    expect(state.discovered.map((d) => d.deviceId), ['b']);
  });

  // The caller handles both dispatch errors. A leftover, never-returned
  // completer would emit a second, unhandled error on the next attempt.
  Future<void> retryOffline(Future<Object> Function() request) async {
    final escaped = <Object>[];
    final caught = <Object>[];
    await runZonedGuarded<Future<void>>(() async {
      for (var i = 0; i < 2; i++) {
        try {
          await request();
        } catch (e) {
          caught.add(e);
        }
      }
      await Future<void>.delayed(Duration.zero);
    }, (e, _) { escaped.add(e); });
    expect(caught, hasLength(2));
    expect(caught, everyElement(isA<StateError>()));
    expect(escaped, isEmpty);
  }

  test('F18 retrying an undelivered debug request emits no orphan error', () async {
    await retryOffline(() => state.requestDebugSnapshot(deviceId: 'a'));
  });

  test('F19 retrying an undelivered log request emits no orphan error', () async {
    await retryOffline(() => state.downloadPlayerLogs(deviceId: 'a'));
  });

  test('F21 restored manual peer follows its new address without losing WSS or port', () async {
    state.addDeviceFromPairUri('lmw://pair?host=192.0.2.5&port=9080&wss=1&mode=open');
    final old = links['192.0.2.5']!;
    expect(old.uri, Uri.parse('wss://192.0.2.5:9080'));
    old.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('192.0.2.5:9080');
    expect(p2p.connectedIds, {'a'});
    await useBroker();
    final peers = [
      ...discovery.devices,
      const AnnounceInfo(deviceId: 'a', deviceName: 'Panel A', ip: '192.0.2.6', topology: 'p2p'),
    ];
    state.debugIngestDiscovered(peers);
    await state.updateSettings(connectionMode: ConnectionMode.autoP2p);
    expect(links['192.0.2.6']?.uri, Uri.parse('wss://192.0.2.6:9080'));
    expect(links['192.0.2.5'], same(old));
    final fresh = links['192.0.2.6']!;
    fresh.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('a');
    state.debugIngestDiscovered(peers.reversed.toList());
    expect(p2p.connectedIds, {'a'});
    expect(links['192.0.2.6'], same(fresh));
    expect(links['192.0.2.5'], same(old));
  });

  test('F22 pairing a verified address again updates its transport in place', () async {
    const pair = 'lmw://pair?host=192.0.2.5&port=9080&mode=open';
    state.addDeviceFromPairUri(pair);
    final old = links['192.0.2.5']!;
    expect(old.uri.scheme, 'ws');
    old.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('192.0.2.5:9080');
    expect(p2p.connectedIds, {'a'});
    state.addDeviceFromPairUri('$pair&wss=1');
    final fresh = links['192.0.2.5']!;
    expect(fresh.uri, Uri.parse('wss://192.0.2.5:9080'));
    expect(discovery.devices.single.deviceId, 'a');
    fresh.completeReady();
    await Future<void>.delayed(Duration.zero);
    identify('a');
    state.addDeviceFromPairUri('$pair&wss=1');
    expect(links['192.0.2.5'], same(fresh));
    expect(p2p.connectedIds, {'a'});
  });

  testWidgets('F20 saving after successful P2P restore cannot switch back to Broker', (t) async {
    await useBroker();
    state.debugIngestDiscovered(const [_peer]);
    // RecordingBroker does not retain a connection intent during rediscovery.
    broker.onWall!(_wall());
    await showPane(t, const SettingsScreen());
    await tap(t, '清除播放端 Broker 并还原 P2P');
    await tap(t, 'Panel A');
    await tap(t, '清除并还原');
    await t.tap(find.text('开始还原'));
    await t.pump();
    final clear = broker.sent.single;
    expect(clear.to, 'player:a');
    expect(clear.payload['transport_mode'], 'p2p');
    broker.onConfigPatchResult!({
      'request_id': clear.payload['request_id'], 'device_id': 'a', 'ok': true,
      'revision': 8, 'applied': {'broker_host': '', 'transport_mode': 'p2p'},
    });
    broker.onWall!(const WallSnapshot(devices: [
      DeviceStatus(deviceId: 'a', online: true, groupId: 'left',
          configSnapshot: ConfigSnapshot(revision: 8, transportMode: 'p2p', brokerHost: '')),
    ]));
    await t.pump();
    links['ha']!.completeReady();
    await t.pump();
    identify('a');
    await t.pump(const Duration(milliseconds: 300));
    await t.pumpAndSettle();
    expect(find.text('a：P2P 已连接'), findsOneWidget);
    await tap(t, '完成');
    expect(state.connectionMode, ConnectionMode.autoP2p);
    await tap(t, '保存并重连');
    expect(state.connectionMode, ConnectionMode.autoP2p);
    expect(state.isP2p, isTrue);
  });
}
