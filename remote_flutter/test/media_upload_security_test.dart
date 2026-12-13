import 'dart:io';
import 'package:flutter_test/flutter_test.dart';
import 'package:remote_flutter/net/media_upload.dart';

void main() {
  for (final token in ['', 'test-token']) {
    test('C09 real loopback upload preserves v1 payload and token=$token', () async {
      final temp = await Directory.systemTemp.createTemp('media-upload-');
      final file = await File('${temp.path}/x.mp4').writeAsBytes([1, 2, 3]);
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      String? authorization;
      List<int>? body;
      server.listen((request) async {
        authorization = request.headers.value(HttpHeaders.authorizationHeader);
        body = await request.fold<List<int>>([], (out, bytes) => out..addAll(bytes));
        request.response.statusCode = HttpStatus.created;
        await request.response.close();
      });
      try {
        final item = await MediaUpload.uploadToBroker(file: file,
            brokerHost: '127.0.0.1', port: server.port, type: 'video', name: 'x', uploadToken: token);
        expect(body, [1, 2, 3]);
        expect(authorization, token.isEmpty ? isNull : 'Bearer $token');
        expect(Uri.parse(item.url).port, server.port);
      } finally {
        await server.close(force: true);
        await temp.delete(recursive: true);
      }
    });
  }

  test('C09 secure media origin is independent of control endpoint', () {
    final uri = MediaUpload.brokerMediaUri(brokerHost: 'lan-broker',
        mediaEndpoint: 'https://media.example:9443', path: '/media/hash.mp4',
        uploadToken: 'secret');
    expect(uri.toString(), 'https://media.example:9443/media/hash.mp4');
  });
  test('C09 bearer token cannot leave over LAN HTTP without explicit permission', () {
    expect(() => MediaUpload.brokerMediaUri(brokerHost: '192.168.1.5',
        path: '/media/hash', uploadToken: 'secret'), throwsA(isA<StateError>()));
  });
  test('C09 tokenless LAN v1 and explicitly allowed HTTP remain supported', () {
    expect(MediaUpload.brokerMediaUri(brokerHost: '192.168.1.5', path: '/media/hash').scheme, 'http');
    expect(MediaUpload.brokerMediaUri(brokerHost: '192.168.1.5', path: '/media/hash',
        uploadToken: 'secret', allowInsecureToken: true).scheme, 'http');
  });
  test('C09 invalid origins and URL credentials are rejected', () {
    for (final endpoint in ['ftp://media.example', 'https://user:pass@media.example',
      'https://media.example/base', 'https://media.example?token=secret']) {
      expect(() => MediaUpload.brokerMediaUri(brokerHost: 'broker',
          path: '/media/hash', mediaEndpoint: endpoint), throwsFormatException);
    }
  });
  test('C09 rejected token policy never attempts HTTP upload', () async {
    final temp = await Directory.systemTemp.createTemp('media-policy-');
    final file = await File('${temp.path}/x.mp4').writeAsBytes([1, 2, 3]);
    addTearDown(() => temp.delete(recursive: true));
    await expectLater(MediaUpload.uploadToBroker(file: file,
        brokerHost: '192.0.2.1', type: 'video', name: 'x', uploadToken: 'secret'),
        throwsA(isA<StateError>()));
  });
}
