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
import 'package:remote_flutter/ui/push_workflow.dart';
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

  WallSnapshot restoreWall({bool firstOnline = true}) => WallSnapshot(devices: [
    for (var i = 0; i < 18; i++)
      DeviceStatus(deviceId: 'screen-$i', deviceName: 'Panel $i',
          online: i == 0 ? firstOnline : i != 2,
          configCapabilities: i == 1 ? null : ConfigCapabilities(supportsTransportConfigure: i != 3)),
  ]);

  Future<void> openRestore(WidgetTester t) async {
    await useBroker();
    broker.onWall!(restoreWall());
    await showPane(t, const SettingsScreen());
    await t.tap(find.text('清除播放端 Broker 并还原 P2P'));
    await t.pumpAndSettle();
    expect(find.text('清除并还原'), findsOneWidget);
  }

  testWidgets('restore picker explains excluded players without allowing selection', (t) async {
    await openRestore(t);
    expect(find.text('可还原 15/18 · 每次一台'), findsOneWidget);
    for (final reason in ['未上报配置能力', '设备离线', '不支持切换连接方式']) {
      final tile = find.widgetWithText(CheckboxListTile, reason);
      expect(t.widget<CheckboxListTile>(tile).onChanged, isNull);
    }
    await t.tap(find.text('Panel 0'));
    await t.pump();
    await t.tap(find.text('Panel 4'));
    await t.pump();
    expect(t.widget<CheckboxListTile>(find.widgetWithText(CheckboxListTile, 'Panel 0')).value, isFalse);
    expect(t.widget<CheckboxListTile>(find.widgetWithText(CheckboxListTile, 'Panel 4')).value, isTrue);
    await t.tap(find.text('取消'));
    await t.pumpAndSettle();
  });

  testWidgets('restore picker checks the latest wall again after confirmation', (t) async {
    await openRestore(t);
    await t.tap(find.text('Panel 0'));
    await t.pump();
    await t.tap(find.text('清除并还原'));
    await t.pumpAndSettle();
    broker.onWall!(restoreWall(firstOnline: false));
    await t.pump();
    await t.tap(find.text('开始还原'));
    await t.pump();
    await t.pump(const Duration(milliseconds: 500));
    expect(broker.sent.where((e) => e.type == 'transport_configure'), isEmpty);
    expect(find.textContaining('设备离线'), findsOneWidget);
  });

  testWidgets('restore picker drops a selection when its player goes offline', (t) async {
    await openRestore(t);
    await t.tap(find.text('Panel 0'));
    await t.pump();
    expect(t.widget<FilledButton>(find.widgetWithText(FilledButton, '清除并还原')).onPressed, isNotNull);
    broker.onWall!(restoreWall(firstOnline: false));
    await t.pumpAndSettle();
    expect(t.widget<FilledButton>(find.widgetWithText(FilledButton, '清除并还原')).onPressed, isNull);
    expect(find.text('可还原 14/18 · 每次一台'), findsOneWidget);
    expect(broker.sent.where((e) => e.type == 'transport_configure'), isEmpty);
    await t.tap(find.text('取消'));
    await t.pumpAndSettle();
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

  group('R2 P2P', () {
    List<Envelope> frames(String id, [String? type]) => links['h$id']!.sent
        .map(Envelope.fromJson)
        .where((e) => type == null || e.type == type)
        .toList();

    Envelope barrier({String? deviceId}) {
      state.prepareWithBarrier(playlistId: 'pl', groupId: 'g', deviceId: deviceId);
      return frames(deviceId ?? 'a', 'prepare').last;
    }

    void ready(String id, Envelope prep, [Map<String, dynamic> extra = const {}]) {
      playerFrame(id, 'ready', {
        'prepare_id': prep.payload['prepare_id'],
        'group_id': prep.payload['group_id'],
        'playlist_id': prep.payload['playlist_id'],
        'ready': true,
        ...extra,
      });
    }

    List<Object?> plays(String id) => [
      for (final e in frames(id, 'play_at')) e.payload['sync_session_id'],
    ];

    testWidgets('C01 prepare envelope and play_at share one generation', (t) async {
      await usePeers(t);
      replace();
      final prep = barrier();
      ready('a', prep);
      ready('b', prep);
      for (final id in ['a', 'b']) {
        final sent = frames(id, 'prepare').single;
        expect(sent.to, 'player:$id');
        expect(sent.payload['sync_session_id'], prep.payload['prepare_id']);
        expect(sent.payload['prepare_id'], prep.msgId);
        expect(sent.msgId, prep.msgId);
        final play = frames(id, 'play_at').single;
        expect(play.msgId, isNot(prep.msgId));
        expect(play.payload['sync_session_id'], prep.msgId);
        expect(play.payload['push_id'], frames(id, 'playlist').single.payload['push_id']);
      }
    });

    testWidgets('C02 newer unicast retires only the overlapping ready vote', (t) async {
      await usePeers(t);
      replace();
      final old = barrier();
      ready('a', old);
      final newer = barrier(deviceId: 'a');
      ready('a', old);
      ready('b', old);
      ready('a', newer);
      await t.pump(const Duration(seconds: 121));
      expect(plays('a'), [newer.payload['prepare_id']]);
      expect(plays('b'), [old.payload['prepare_id']]);
      expect(frames('b', 'prepare'), hasLength(1));
      expect(p2p.handshake.pending, 0);
    });

    testWidgets('C02b old timeout cannot replay a superseded ready vote', (t) async {
      await usePeers(t);
      replace();
      state.prepare(playlistId: 'pl', groupId: 'g');
      final old = frames('a', 'prepare').single;
      ready('a', old);
      final current = barrier(deviceId: 'a');
      // B never replies. Only the short, older session reaches its deadline.
      await t.pump(const Duration(seconds: 3));
      final premature = plays('a');
      ready('a', current);
      await t.pump(const Duration(seconds: 121));
      expect(premature, isEmpty);
      expect(plays('a'), [current.payload['prepare_id']]);
      expect(plays('b'), isEmpty);
      expect(p2p.handshake.pending, 0);
    });

    testWidgets('C03 same job replay cannot complete a newer group barrier', (t) async {
      await usePeers(t);
      replace();
      final old = barrier();
      ready('a', old);
      final current = barrier();
      ready('b', old);
      ready('b', current);
      playerFrame('a', 'ready', {
        'playlist_id': 'pl', 'push_id': current.payload['push_id'], 'ready': true,
      });
      final premature = plays('a');
      ready('a', current);
      await t.pump(const Duration(seconds: 121));
      expect(premature, isEmpty);
      for (final id in ['a', 'b']) {
        expect(plays(id), [current.payload['prepare_id']]);
      }
    });

    for (final field in ['sync_session_id', 'push_id', 'playlist_id', 'group_id']) {
      testWidgets('C04 READY rejects conflicting $field', (t) async {
        await usePeers(t);
        replace(deviceId: 'a');
        final prep = barrier(deviceId: 'a');
        ready('a', prep, {field: 'retired'});
        final premature = plays('a');
        ready('a', prep, {'sync_session_id': prep.payload['prepare_id']});
        expect(premature, isEmpty);
        expect(plays('a'), [prep.payload['prepare_id']]);
        expect(frames('b'), isEmpty);
      });
    }

    testWidgets('C05 stop then reprepare rejects delayed READY and old timeout', (t) async {
      await usePeers(t);
      replace(deviceId: 'a');
      final old = barrier(deviceId: 'a');
      state.stop(deviceId: 'a');
      ready('a', old);
      final current = barrier(deviceId: 'a');
      ready('a', old);
      playerFrame('a', 'ready', {
        'sync_session_id': old.payload['prepare_id'], 'playlist_id': 'pl', 'ready': true,
      });
      final premature = plays('a');
      ready('a', current);
      await t.pump(const Duration(seconds: 121));
      expect(premature, isEmpty);
      expect(frames('a').map((e) => e.type),
          ['playlist', 'prepare', 'stop', 'prepare', 'play_at']);
      expect(plays('a'), [current.payload['prepare_id']]);
      expect(frames('b'), isEmpty);
    });

    for (final reason in ['stop', 'disconnect', 'offline', 'music', 'standby', 'regroup', 'supersede', 'replace']) {
      testWidgets('C06 ready sibling starts immediately on $reason', (t) async {
        await usePeers(t);
        replace();
        final old = barrier();
        ready('a', old);
        expect(plays('a'), isEmpty);
        switch (reason) {
          case 'stop':
            state.stop(deviceId: 'b');
            break;
          case 'disconnect':
            state.debugIngestDiscovered([peers.first]);
            break;
          case 'supersede':
            barrier(deviceId: 'b');
            break;
          case 'replace':
            replace(deviceId: 'b');
            break;
          default:
            playerFrame('b', 'status', {
              'online': reason != 'offline',
              if (reason == 'regroup') 'group_id': 'elsewhere',
              if (reason == 'music' || reason == 'standby') 'runtime_mode': reason,
            });
        }
        await t.pump();
        final immediate = plays('a');
        ready('b', old);
        await t.pump(const Duration(seconds: 121));
        expect(immediate, [old.payload['prepare_id']], reason: 'before late READY or timeout');
        expect(plays('a'), immediate);
        expect(plays('b'), isEmpty);
        expect(p2p.handshake.pending, 0);
      });
    }

    testWidgets('C07 removing all links together cannot fire an intermediate survivor', (t) async {
      await usePeers(t);
      replace();
      final prep = barrier();
      // Discovery lists A first. Removing only A would release ready B.
      ready('b', prep);
      state.debugIngestDiscovered(const []);
      await t.pump(const Duration(seconds: 121));
      expect(plays('a'), isEmpty);
      expect(plays('b'), isEmpty);
      expect(p2p.handshake.pending, 0);
    });

    for (final mode in ['music', 'standby']) {
      testWidgets('C08 $mode excluded from visual group and unicast prepare', (t) async {
        await usePeers(t);
        replace();
        playerFrame('b', 'status', {'online': true, 'runtime_mode': mode});
        final prep = barrier();
        ready('a', prep);
        final immediate = plays('a');
        await t.pump(const Duration(seconds: 121));
        expect(immediate, [prep.payload['prepare_id']]);
        expect(() => barrier(deviceId: 'b'), throwsStateError);
        expect(frames('b', 'prepare'), isEmpty);
        expect(plays('b'), isEmpty);
        state.stop(deviceId: 'b');
        expect(frames('b', 'stop').single.to, 'player:b');
      });
    }

    testWidgets('C09 nonvisual peer without a job cannot block ordinary prepare', (t) async {
      await usePeers(t);
      replace(deviceId: 'a');
      playerFrame('b', 'status', {'online': true, 'runtime_mode': 'music'});
      expect(() => state.prepare(playlistId: 'pl', groupId: 'g'), returnsNormally);
      final prep = frames('a', 'prepare').single;
      ready('a', prep);
      expect(plays('a'), [prep.payload['prepare_id']]);
      expect(frames('b'), isEmpty);
    });

    testWidgets('C09b leaving visual mode invalidates an already collected vote', (t) async {
      await usePeers(t);
      replace();
      final prep = barrier();
      ready('a', prep);
      playerFrame('a', 'status', {'online': true, 'runtime_mode': 'standby'});
      ready('b', prep);
      await t.pump(const Duration(seconds: 121));
      expect(plays('a'), isEmpty);
      expect(plays('b'), [prep.payload['prepare_id']]);
    });

    const extraClip = MediaItem(itemId: 'new', type: 'video', name: 'New',
        url: 'http://media.invalid/new');
    void adopted({String? pushId = 'adopted', String group = 'g',
        String? playlistId = 'existing', String? activeId = 'existing',
        String? activePush, bool online = true, String mode = 'visual'}) {
      playerFrame('a', 'status', {
        'online': online, 'group_id': group, 'device_name': 'Panel A',
        'playlist_id': playlistId, 'push_id': pushId, 'playlist_count': 1,
        'runtime_mode': mode,
        if (activeId != null) 'active_playlist': {
          'playlist_id': activeId, 'group_id': 'former', 'push_id': activePush ?? pushId,
          'items': [clip.toMap()],
        },
      });
    }

    Future<void> openPush(WidgetTester t, {bool append = false, bool play = true}) async {
      await showPane(t, Builder(builder: (context) => TextButton(
        onPressed: () => showPushToDeviceDialog(context, state,
            state.wallDevices.singleWhere((d) => d.deviceId == 'a'),
            seedItems: append ? const [extraClip] : null),
        child: const Text('Open A'),
      )));
      await t.tap(find.text('Open A'));
      await t.pumpAndSettle();
      if (append) {
        await t.tap(find.text('追加合并'));
        await t.pumpAndSettle();
      }
      await t.tap(find.text(play ? '缓存完成后播放' : '仅下发并缓存'));
      await t.pumpAndSettle();
      expect(find.text('确认推送到「Panel A」？'), findsOneWidget);
    }

    Future<void> confirmPush(WidgetTester t, {bool play = true}) async {
      await t.tap(find.text(play ? '缓存完成后播放' : '仅下发并缓存').last);
      await t.pumpAndSettle();
    }

    testWidgets('C10 unicast reads the current group again after confirmation', (t) async {
      await usePeers(t);
      adopted(group: 'opening');
      await openPush(t);
      adopted(group: 'g'); // B also belongs to g. The loaded playlist still says former.
      await confirmPush(t);
      final prep = frames('a', 'prepare').single;
      ready('a', prep);
      final sent = frames('a');
      expect(sent.map((e) => e.type), ['playlist', 'cache_prefetch', 'prepare', 'play_at']);
      expect(sent.map((e) => e.to), everyElement('player:a'));
      for (final e in sent.where((e) => e.type != 'cache_prefetch')) {
        expect(e.payload['group_id'], 'g', reason: e.type);
      }
      expect(frames('b'), isEmpty);
      await t.pumpWidget(const SizedBox.shrink());
    });

    for (final snapshot in [true, false]) {
      testWidgets('C11 cold append and play keeps adopted identity, active_playlist=$snapshot', (t) async {
        await usePeers(t);
        adopted(activeId: snapshot ? 'existing' : null);
        expect(state.pushGenerationOf('a'), 0);
        await openPush(t, append: true);
        await confirmPush(t);
        expect(frames('a').map((e) => e.type), ['playlist', 'cache_prefetch', 'prepare']);
        final prep = frames('a', 'prepare').single;
        ready('a', prep);
        final sent = frames('a');
        expect(sent.map((e) => e.type), ['playlist', 'cache_prefetch', 'prepare', 'play_at']);
        expect(sent.map((e) => e.to), everyElement('player:a'));
        expect(sent.first.payload['mode'], 'append');
        expect(sent.first.payload['items'], [extraClip.toMap()]);
        for (final e in sent.where((e) => e.type != 'cache_prefetch')) {
          expect(e.payload['playlist_id'], 'existing', reason: e.type);
          expect(e.payload['push_id'], 'adopted', reason: e.type);
          expect(e.payload['group_id'], 'g', reason: e.type);
        }
        expect(plays('a'), [prep.payload['prepare_id']]);
        expect(state.pushGenerationOf('a'), 0, reason: 'append did not start a replace job');
        expect(frames('b'), isEmpty);
        expect(find.textContaining('推送失败'), findsNothing);
        await t.pumpWidget(const SizedBox.shrink());
      });
    }

    for (final fault in ['missing', 'blank', 'conflict', 'otherPush', 'noPlaylist', 'offline', 'music']) {
      testWidgets('C12 append and play sends nothing on $fault at confirmation', (t) async {
        await usePeers(t);
        adopted();
        await openPush(t, append: true);
        adopted(
          pushId: fault == 'missing' ? null : fault == 'blank' ? '  ' : 'adopted',
          playlistId: fault == 'noPlaylist' ? null : 'existing',
          activeId: fault == 'noPlaylist' ? null : fault == 'conflict' ? 'other' : 'existing',
          activePush: fault == 'otherPush' ? 'different' : null,
          online: fault != 'offline',
          mode: fault == 'music' ? 'music' : 'visual',
        );
        await confirmPush(t);
        expect(frames('a'), isEmpty, reason: 'no partial append or prefetch');
        expect(frames('b'), isEmpty);
        expect(p2p.handshake.pending, 0);
        final detail = switch (fault) {
          'offline' => '离线',
          'music' => '模式',
          'conflict' || 'noPlaylist' => '播放列表',
          _ => 'push_id',
        };
        expect(find.textContaining('未追加'), findsOneWidget);
        final refusal = t.widget<Text>(find.textContaining('未追加'));
        expect(refusal.data, contains(detail));
        await t.pumpWidget(const SizedBox.shrink());
      });
    }

    testWidgets('C13 cache-only append needs no adopted play identity', (t) async {
      await usePeers(t);
      adopted(pushId: null);
      await openPush(t, append: true, play: false);
      await confirmPush(t, play: false);
      expect(frames('a').map((e) => e.type), ['playlist', 'cache_prefetch']);
      expect(frames('a').first.payload['mode'], 'append');
      expect(frames('a').first.payload['group_id'], 'g');
      expect(frames('a').map((e) => e.to), everyElement('player:a'));
      expect(frames('b'), isEmpty);
      expect(p2p.handshake.pending, 0);
      await t.pumpWidget(const SizedBox.shrink());
    });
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
