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

EnvelopeCodec _open() => EnvelopeCodec(psk: '', fromAddress: 'player:a', authMode: AuthMode.open);
String _status(String id, String group) => _open().build(type: 'status',
    from: 'player:$id', to: 'controller:c1',
    payload: {'device_id': id, 'group_id': group, 'online': true}).toJson();

Future<void> _welcomeTest(Envelope frame, void Function(EnvelopeCodec) check,
    {bool untrusted = false}) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  final sent = Completer<void>();
  WebSocket? socket;
  server.listen((request) async {
    socket = await WebSocketTransformer.upgrade(request);
    socket!.listen((_) {});
    socket!.add(frame.toJson());
    sent.complete();
  });
  final codec = EnvelopeCodec(psk: untrusted ? '' : 'trusted-key',
      fromAddress: 'controller:c1', authMode: untrusted ? AuthMode.open : AuthMode.required);
  final client = BrokerClient(codec: codec, controllerId: 'c1');
  try {
    client.connect(host: '127.0.0.1', port: server.port);
    await sent.future;
    await Future<void>.delayed(const Duration(milliseconds: 100));
    check(codec);
  } finally {
    client.dispose();
    await socket?.close();
    await server.close(force: true);
  }
}

void main() {
  test('C02 same endpoint reconnect retains automatic redial after disconnect', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final sockets = <WebSocket>[];
    final first = Completer<void>();
    final second = Completer<void>();
    final third = Completer<void>();
    server.listen((request) async {
      final socket = await WebSocketTransformer.upgrade(request);
      sockets.add(socket);
      socket.listen((_) {});
      if (sockets.length == 1) first.complete();
      if (sockets.length == 2) second.complete();
      if (sockets.length == 3) third.complete();
    });
    final client = BrokerClient(codec: _open(), controllerId: 'c1');
    try {
      client.connect(host: '127.0.0.1', port: server.port);
      await first.future.timeout(const Duration(seconds: 5));
      client.disconnect();
      client.connect(host: '127.0.0.1', port: server.port);
      await second.future.timeout(const Duration(seconds: 5));
      await sockets.last.close();
      await third.future.timeout(const Duration(seconds: 5));
      expect(client.wantsConnection, isTrue);
    } finally {
      client.dispose();
      for (final socket in sockets) { await socket.close(); }
      await server.close(force: true);
    }
  });

  for (final scenario in ['expired', 'bad signature', 'wrong sender', 'wrong recipient']) {
    test('C01 $scenario welcome cannot mutate modes', () async {
      final signer = EnvelopeCodec(psk: scenario == 'bad signature' ? 'wrong' : 'trusted-key',
          fromAddress: scenario == 'wrong sender' ? 'player:evil' : 'broker',
          keyMode: KeyMode.derived);
      final env = signer.build(type: 'welcome',
          to: scenario == 'wrong recipient' ? 'controller:other' : 'controller:c1',
          ts: scenario == 'expired' ? nowMs() - 3600000 : null,
          payload: {'auth_mode': 'optional', 'key_mode': 'derived'});
      await _welcomeTest(env, (codec) {
        expect(codec.authMode, AuthMode.required);
        expect(codec.keyMode, KeyMode.global);
      });
    });
  }
  test('C01 authenticated derived welcome commits both modes', () async {
    final signer = EnvelopeCodec(psk: 'trusted-key', fromAddress: 'broker', keyMode: KeyMode.derived);
    await _welcomeTest(signer.build(type: 'welcome', to: 'controller:c1',
        payload: {'auth_mode': 'optional', 'key_mode': 'derived'}), (codec) {
      expect(codec.authMode, AuthMode.optional);
      expect(codec.keyMode, KeyMode.derived);
    });
  });
  test('C01 tokenless v1 open welcome remains compatible', () async {
    await _welcomeTest(_open().build(type: 'welcome', from: 'broker',
        to: 'controller:c1'), (codec) {
      expect(codec.authMode, AuthMode.open);
      expect(codec.keyMode, KeyMode.global);
    }, untrusted: true);
  });

  test('C04 bad application frames and stale ready cannot verify replacement', () {
    fakeAsync((async) {
      final links = <FakeWsLink>[];
      final codec = EnvelopeCodec(psk: 'trusted-key', fromAddress: 'controller:c1');
      final coord = P2pCoordinator(codec: codec, controllerId: 'c1', linkFactory: (uri) {
        final link = FakeWsLink(uri); links.add(link); return link;
      });
      const peer = P2pPeer(deviceId: 'a', host: 'h', port: 8770);
      coord.setPeers([peer]);
      final old = links.single;
      old.completeReady(); async.flushMicrotasks();
      old.inject(_status('a', 'g')); async.flushMicrotasks();
      expect(coord.connectedIds, isEmpty, reason: 'unsigned status is not authenticated');
      old.drop(); async.flushMicrotasks();
      async.elapse(const Duration(seconds: 1));
      links.last.completeReady(); async.flushMicrotasks();
      expect(coord.connectedIds, isEmpty);
      final signer = EnvelopeCodec(psk: 'trusted-key', fromAddress: 'player:a');
      links.last.inject(signer.build(type: 'status', to: 'controller:c1',
          payload: {'device_id': 'a', 'group_id': 'g'}).toJson());
      async.flushMicrotasks();
      expect(coord.connectedIds, {'a'});
      coord.dispose();
    });
  });


  test('C06 broad or mismatched configuration routes are rejected', () {
    final coord = P2pCoordinator(codec: _open(), controllerId: 'c1');
    addTearDown(coord.dispose);
    for (final type in ['configure_device', 'transport_configure', 'rotate_device_key']) {
      for (final target in ['broker', 'group:g', 'all', 'player:b']) {
        expect(() => coord.sendTargets(type, to: target, payload: {'device_id': 'a'}),
            throwsArgumentError);
      }
    }
  });

  test('C07 offline member and timeout retain group metadata', () {
    fakeAsync((async) {
      late FakeWsLink link;
      final coord = P2pCoordinator(codec: _open(), controllerId: 'c1',
          linkFactory: (uri) => link = FakeWsLink(uri));
      coord.setPeers([const P2pPeer(deviceId: 'a', host: 'h', port: 8770)]);
      link.completeReady(); async.flushMicrotasks();
      link.inject(_status('a', 'old')); async.flushMicrotasks();
      Object? failure;
      coord.deleteGroup('old').catchError((Object e) { failure = e; });
      async.elapse(const Duration(seconds: 8));
      expect(failure, isA<StateError>());
      expect(coord.aggregator.buildGroups().any((g) => g.groupId == 'old'), isTrue);
      link.drop(); async.flushMicrotasks();
      failure = null;
      coord.deleteGroup('old').catchError((Object e) { failure = e; });
      async.flushMicrotasks();
      expect(failure, isA<StateError>());
      expect(coord.aggregator.buildGroups().any((g) => g.groupId == 'old'), isTrue);
      coord.dispose();
    });
  });

  test('C08 stream onDone before ready error counts once under full cache refresh', () {
    fakeAsync((async) {
      final links = <FakeWsLink>[];
      final coord = P2pCoordinator(codec: _open(), controllerId: 'c1', linkFactory: (uri) {
        final link = FakeWsLink(uri); links.add(link); return link;
      });
      const peer = P2pPeer(deviceId: 'a', host: 'h', port: 8770);
      coord.setPeers([peer]);
      for (var i = 0; i < 6; i++) {
        final current = links.last;
        current.drop(); async.flushMicrotasks();
        current.failReady(StateError('late')); async.flushMicrotasks();
        for (var s = 0; s < (i < 5 ? 1 << i : 120); s++) {
          coord.setPeers([peer]);
          async.elapse(const Duration(seconds: 1));
        }
      }
      expect(links, hasLength(6));
      coord.dispose();
    });
  });

  test('C08 rebind and unrelated announces do not bypass endpoint backoff', () {
    fakeAsync((async) {
      final links = <FakeWsLink>[];
      final coord = P2pCoordinator(codec: _open(), controllerId: 'c1', linkFactory: (uri) {
        final link = FakeWsLink(uri); links.add(link); return link;
      });
      const placeholder = P2pPeer(deviceId: 'h:8770', host: 'h', port: 8770);
      const other = P2pPeer(deviceId: 'b', host: 'hb', port: 8770);
      coord.setPeers([placeholder]);
      links.single.completeReady(); async.flushMicrotasks();
      links.single.inject(_status('a', 'g')); async.flushMicrotasks();
      expect(coord.connectedIds, {'a'});
      links.single.drop(); async.flushMicrotasks();
      for (var i = 0; i < 4; i++) {
        coord.setPeers([placeholder, other]);
        async.elapse(const Duration(milliseconds: 200));
      }
      expect(links.where((l) => l.uri.host == 'h'), hasLength(1));
      async.elapse(const Duration(milliseconds: 200));
      expect(links.where((l) => l.uri.host == 'h'), hasLength(2));
      coord.dispose();
    });
  });

  test('C05 start after interleaved stop owns a fresh working generation', () async {
    final server = LocalMediaServer();
    final temp = await Directory.systemTemp.createTemp('media-generation-');
    final file = await File('${temp.path}/x').writeAsBytes([4, 5]);
    final client = HttpClient();
    addTearDown(() async {
      client.close(force: true); await server.stop(); await temp.delete(recursive: true);
    });
    final first = server.start(bindHost: '127.0.0.1');
    final stop = server.stop();
    final restart = server.start(bindHost: '127.0.0.1');
    await Future.wait([first, stop, restart]);
    final url = server.register(itemId: 'x', file: file);
    final response = await (await client.getUrl(Uri.parse(url))).close();
    expect(await response.fold<List<int>>([], (out, bytes) => out..addAll(bytes)), [4, 5]);
    final oldPort = server.port;
    await server.stop();
    await expectLater(Socket.connect('127.0.0.1', oldPort), throwsA(isA<SocketException>()));
  });
}
