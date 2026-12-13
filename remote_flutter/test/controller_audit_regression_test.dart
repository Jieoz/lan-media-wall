import 'dart:async';
import 'dart:io';

import 'package:fake_async/fake_async.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:remote_flutter/net/broker_client.dart';
import 'package:remote_flutter/net/media_upload.dart';
import 'package:remote_flutter/p2p/p2p_coordinator.dart';
import 'package:remote_flutter/protocol/auth_mode.dart';
import 'package:remote_flutter/protocol/envelope.dart';

import 'p2p_coordinator_test.dart' show FakeWsLink;

EnvelopeCodec openCodec() => EnvelopeCodec(
    psk: '', fromAddress: 'controller:c1', authMode: AuthMode.open);
String status(String id, String group) => openCodec().build(
    type: 'status', from: 'player:$id', to: 'controller:c1',
    payload: {'device_id': id, 'group_id': group, 'online': true}).toJson();

void main() {
  test('C01 unsigned welcome cannot downgrade required policy', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    WebSocket? socket;
    final delivered = Completer<void>();
    server.listen((request) async {
      socket = await WebSocketTransformer.upgrade(request);
      socket!.listen((_) {});
      socket!.add(openCodec().build(type: 'welcome', from: 'broker',
          to: 'controller:c1', payload: {'auth_mode': 'open', 'key_mode': 'derived'}).toJson());
      delivered.complete();
    });
    final codec = EnvelopeCodec(psk: 'trusted-key', fromAddress: 'controller:c1');
    final client = BrokerClient(codec: codec, controllerId: 'c1');
    addTearDown(() async {
      client.dispose();
      await socket?.close();
      await server.close(force: true);
    });
    client.connect(host: '127.0.0.1', port: server.port);
    await delivered.future;
    await Future<void>.delayed(const Duration(milliseconds: 100));
    expect(codec.authMode, AuthMode.required);
    expect(codec.keyMode, KeyMode.global);
  });

  test('C04 dialing and HTTP upgrade are not verified application sessions', () {
    fakeAsync((async) {
      late FakeWsLink link;
      final coord = P2pCoordinator(codec: openCodec(), controllerId: 'c1',
          linkFactory: (uri) => link = FakeWsLink(uri));
      coord.setPeers([const P2pPeer(deviceId: 'a', host: 'h', port: 8770)]);
      expect(coord.connectedIds, isEmpty, reason: 'pending ready is not connected');
      link.completeReady();
      async.flushMicrotasks();
      expect(coord.connectedIds, isEmpty, reason: 'HTTP upgrade is not application authentication');
      link.inject(status('a', 'old'));
      async.flushMicrotasks();
      expect(coord.connectedIds, {'a'});
      coord.dispose();
    });
  });

  test('C05 concurrent local media starts own exactly one listener', () async {
    final server = LocalMediaServer();
    addTearDown(server.stop);
    final ports = await Future.wait(List.generate(4, (_) async {
      await server.start(bindHost: '127.0.0.1');
      return server.port;
    }));
    expect(ports.toSet(), hasLength(1));
  });

  test('C05 stop during pending start leaves no listener', () async {
    final server = LocalMediaServer();
    addTearDown(server.stop);
    final start = server.start(bindHost: '127.0.0.1');
    final stopped = server.stop();
    await start;
    await stopped;
    expect(server.running, isFalse);
  });

  test('C07 delete group sends assign and waits for remote status', () {
    fakeAsync((async) {
      late FakeWsLink link;
      final coord = P2pCoordinator(codec: openCodec(), controllerId: 'c1',
          linkFactory: (uri) => link = FakeWsLink(uri));
      coord.setPeers([const P2pPeer(deviceId: 'a', host: 'h', port: 8770)]);
      link.completeReady();
      async.flushMicrotasks();
      link.inject(status('a', 'old'));
      async.flushMicrotasks();
      coord.send('create_group', to: 'broker', payload: {'group_id': 'old'});
      link.sent.clear();
      coord.send('delete_group', to: 'broker',
          payload: {'group_id': 'old', 'reassign_to': 'default'});
      expect(link.sent.map(Envelope.fromJson).where((e) => e.type == 'assign_group'), hasLength(1));
      expect(coord.aggregator.buildGroups().any((g) => g.groupId == 'old'), isTrue);
      link.inject(status('a', 'old'));
      async.flushMicrotasks();
      expect(coord.aggregator.buildGroups().any((g) => g.groupId == 'old'), isTrue);
      link.inject(status('a', 'default'));
      async.flushMicrotasks();
      expect(coord.aggregator.buildGroups().any((g) => g.groupId == 'old'), isFalse);
      link.inject(status('a', 'default'));
      async.flushMicrotasks();
      expect(coord.aggregator.buildGroups().any((g) => g.groupId == 'old'), isFalse);
      coord.dispose();
    });
  });

  test('C08 repeated discovery does not reset failure budget or backoff', () {
    fakeAsync((async) {
      final links = <FakeWsLink>[];
      final coord = P2pCoordinator(codec: openCodec(), controllerId: 'c1',
          linkFactory: (uri) {
            final link = FakeWsLink(uri);
            links.add(link);
            return link;
          });
      const peer = P2pPeer(deviceId: 'a', host: 'h', port: 8770);
      coord.setPeers([peer]);
      for (var i = 0; i < 6; i++) {
        links.last.failReady(StateError('refused'));
        async.flushMicrotasks();
        coord.setPeers([peer]);
        expect(links, hasLength(i + 1), reason: 'refresh must not bypass backoff');
        if (i < 5) async.elapse(Duration(milliseconds: 1000 * (1 << i)));
      }
      for (var i = 0; i < 120; i++) {
        coord.setPeers([peer]);
        async.elapse(const Duration(seconds: 1));
      }
      expect(links, hasLength(6));
      coord.dispose();
    });
  });
}
