import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:remote_flutter/protocol/messages.dart';
import 'package:remote_flutter/state/wall_state.dart';
import 'package:remote_flutter/ui/device_wall_pane.dart';

void main() {
  testWidgets('AND10 device details show Android playback failure and clear on recovery',
      (tester) async {
    final state = WallState();
    addTearDown(state.dispose);

    DeviceStatus status({required bool failed}) => DeviceStatus.fromMap({
          'device_id': 'and-10',
          'device_name': 'AND10 Device',
          'group_id': 'lobby',
          'online': true,
          // Android keeps the v1 projection idle when its decoder errors.
          'state': failed ? 'idle' : 'playing',
          'playback_state': failed ? 'error' : 'playing',
          'playback_error': failed,
          // The player retains this diagnostic in its bounded error history.
          'errors': ['player:decode-failed'],
        });

    state.debugIngestWall(WallSnapshot(devices: [status(failed: true)]));
    await tester.pumpWidget(ChangeNotifierProvider<WallState>.value(
      value: state,
      child: const MaterialApp(
        home: Scaffold(
          body: SizedBox(height: 900, child: DeviceWallPane()),
        ),
      ),
    ));
    await tester.pumpAndSettle();

    await tester.tap(find.text('AND10 Device').first);
    await tester.pumpAndSettle();
    expect(find.text('播放错误'), findsOneWidget);
    expect(find.text('player:decode-failed'), findsOneWidget);

    state.debugIngestWall(WallSnapshot(devices: [status(failed: false)]));
    await tester.pumpAndSettle();
    expect(find.text('播放中'), findsOneWidget);
    expect(find.text('播放错误'), findsNothing);
    expect(find.text('player:decode-failed'), findsNothing);
  });
}
