import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:remote_flutter/net/media_upload.dart';

class _LoopbackProxy extends HttpOverrides {
  _LoopbackProxy(this.port);
  final int port;
  @override
  HttpClient createHttpClient(SecurityContext? context) {
    final client = super.createHttpClient(context);
    client.findProxy = (_) => 'PROXY 127.0.0.1:$port';
    return client;
  }
}

void main() {
  test('C09 non-loopback HTTP upload must reject token before any request', () async {
    final temp = await Directory.systemTemp.createTemp('media-token-regression-');
    final file = await File('${temp.path}/x.mp4').writeAsBytes([1, 2, 3]);
    // Controlled proxy: even the defective baseline never contacts a real LAN
    // host. Only existing uploadToBroker API and Dart IO APIs are used.
    final proxy = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    var requests = 0;
    proxy.listen((request) async {
      requests++;
      await request.drain<void>();
      request.response.statusCode = HttpStatus.created;
      await request.response.close();
    });
    try {
      await HttpOverrides.runWithHttpOverrides(() async {
        await expectLater(MediaUpload.uploadToBroker(file: file,
            brokerHost: '192.0.2.1', type: 'video', name: 'x', uploadToken: 'test-token'),
            throwsA(isA<StateError>()));
      }, _LoopbackProxy(proxy.port));
      expect(requests, 0, reason: 'policy rejection must precede opening HTTP');
    } finally {
      await proxy.close(force: true);
      await temp.delete(recursive: true);
    }
  });
}
