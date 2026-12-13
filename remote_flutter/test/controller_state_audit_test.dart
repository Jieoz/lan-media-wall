import 'package:flutter_test/flutter_test.dart';
import 'package:remote_flutter/net/broker_client.dart';
import 'package:remote_flutter/net/discovery.dart';
import 'package:remote_flutter/p2p/p2p_coordinator.dart';
import 'package:remote_flutter/protocol/auth_mode.dart';
import 'package:remote_flutter/protocol/envelope.dart';
import 'package:remote_flutter/protocol/messages.dart';
import 'package:remote_flutter/state/wall_state.dart';
import 'package:remote_flutter/ui/connection_status.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'p2p_coordinator_test.dart' show FakeWsLink;

class RecordingBroker extends BrokerClient {
  RecordingBroker(EnvelopeCodec codec) : super(codec: codec, controllerId: 'c1');
  int connects = 0;
  final List<({String type, String to, Map<String, dynamic> payload})> sent = [];
  @override
  void connect({required String host, required int port, bool secure = false}) {
    connects++;
  }
  @override
  bool send(String type, {required String to, Map<String, dynamic> payload = const {}}) {
    sent.add((type: type, to: to, payload: payload));
    return true;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late WallState state;
  late RecordingBroker broker;
  late P2pCoordinator p2p;
  late Map<String, FakeWsLink> links;
  setUp(() {
    SharedPreferences.setMockInitialValues({});
    final codec = EnvelopeCodec(psk: '', fromAddress: 'controller:c1', authMode: AuthMode.open);
    broker = RecordingBroker(codec);
    links = {};
    p2p = P2pCoordinator(codec: codec, controllerId: 'c1', linkFactory: (uri) {
      final link = FakeWsLink(uri);
      links[uri.host] = link;
      return link;
    });
    state = WallState()..debugAttachLinks(codec: codec, broker: broker,
        discovery: Discovery(codec: codec, controllerId: 'c1'), p2p: p2p);
  });
  tearDown(() => state.dispose());

  test('C02 manual reconnect redials same broker target', () async {
    await state.updateSettings(host: 'broker', connectionMode: ConnectionMode.broker);
    expect(broker.connects, 1);
    state.reconnect();
    expect(broker.connects, 2);
  });

  test('C04 restore waits for the target application session after durable readback', () async {
    await state.updateSettings(host: 'broker', connectionMode: ConnectionMode.broker);
    state.debugIngestDiscovered([
      const AnnounceInfo(deviceId: 'a', deviceName: 'A', ip: 'ha'),
    ]);
    state.debugIngestWall(WallSnapshot(devices: [DeviceStatus.fromMap({
      'device_id': 'a', 'online': true, 'config_snapshot': {'revision': 0},
    })]));
    Map<String, String>? finished;
    final restore = state.restoreDevicesToP2p(['a']).then((value) { finished = value; });
    final command = broker.sent.singleWhere((e) => e.type == 'transport_configure');
    expect(command.to, 'player:a');
    broker.onConfigPatchResult!({'device_id': 'a',
      'request_id': command.payload['request_id'], 'ok': true, 'revision': 1,
      'applied': {'broker_host': '', 'transport_mode': 'p2p'}});
    state.debugIngestWall(WallSnapshot(devices: [DeviceStatus.fromMap({
      'device_id': 'a', 'online': true, 'config_snapshot': {'revision': 1,
        'transport': {'broker_host': '', 'transport_mode': 'p2p'}},
    })]));
    await Future<void>.delayed(const Duration(milliseconds: 25));
    expect(links, contains('ha'));
    expect(finished, isNull, reason: 'pending ready must not complete restore');
    links['ha']!.completeReady();
    await Future<void>.delayed(const Duration(milliseconds: 300));
    expect(finished, isNull, reason: 'upgrade alone must not complete restore');
    links['ha']!.inject(EnvelopeCodec(psk: '', fromAddress: 'player:a', authMode: AuthMode.open)
        .build(type: 'status', to: 'controller:c1', payload: {'device_id': 'a', 'online': true}).toJson());
    await restore;
    expect(finished, {'a': 'P2P 已连接'});
  });

  test('C03 old Broker callback cannot populate P2P generation', () async {
    await state.updateSettings(host: 'broker', connectionMode: ConnectionMode.broker);
    final staleCallback = broker.onWall!;
    staleCallback(WallSnapshot(devices: List.generate(18,
        (i) => DeviceStatus.fromMap({'device_id': 'd$i', 'online': true}))));
    expect(state.wallDevices.where((d) => d.phase == LinkPhase.connected), hasLength(18));
    await state.updateSettings(connectionMode: ConnectionMode.autoP2p);
    staleCallback(WallSnapshot(devices: [DeviceStatus.fromMap({'device_id': 'stale', 'online': true})]));
    expect(state.wallDevices.where((d) => d.phase == LinkPhase.connected), isEmpty);
    expect(state.devices.any((d) => d.deviceId == 'stale'), isFalse);
  });

  test('C03 removed P2P session cannot retain a connected card phase', () async {
    state.debugIngestDiscovered([
      const AnnounceInfo(deviceId: 'a', deviceName: 'A', ip: 'ha'),
    ]);
    links['ha']!.completeReady();
    await Future<void>.delayed(Duration.zero);
    p2p.handleFrame('a', EnvelopeCodec(psk: '', fromAddress: 'player:a', authMode: AuthMode.open)
        .build(type: 'status', to: 'controller:c1', payload: {'device_id': 'a', 'online': true}).toJson());
    expect(state.wallDevices.single.phase, LinkPhase.connected);
    state.debugIngestDiscovered([]);
    expect(state.wallDevices.where((d) => d.phase == LinkPhase.connected), isEmpty);
  });

  test('C06 device configuration only reaches target A', () async {
    state.debugIngestDiscovered([
      const AnnounceInfo(deviceId: 'a', deviceName: 'A', ip: 'ha'),
      const AnnounceInfo(deviceId: 'b', deviceName: 'B', ip: 'hb'),
    ]);
    for (final link in links.values) { link.completeReady(); }
    await Future<void>.delayed(Duration.zero);
    for (final id in ['a', 'b']) {
      p2p.handleFrame(id, EnvelopeCodec(psk: '', fromAddress: 'player:$id', authMode: AuthMode.open)
          .build(type: 'status', to: 'controller:c1', payload: {'device_id': id, 'online': true}).toJson());
    }
    for (final link in links.values) { link.sent.clear(); }
    state.configureDevice(deviceId: 'a', volume: 30);
    state.configureTransport(deviceId: 'a', brokerHost: 'new-broker', transportMode: 'broker');
    state.rotateDeviceKey(deviceId: 'a', psk: 'new-key');
    expect(links['hb']!.sent, isEmpty);
    final commands = links['ha']!.sent.map(Envelope.fromJson).toList();
    expect(commands, hasLength(3));
    for (final env in commands) {
      expect(env.to, 'player:a');
      expect(env.payload['device_id'], 'a');
    }
  });
}
