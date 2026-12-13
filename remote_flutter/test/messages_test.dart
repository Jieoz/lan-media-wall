import 'package:flutter_test/flutter_test.dart';
import 'package:remote_flutter/protocol/messages.dart';

void main() {
  group('MediaItem 序列化往返 (§6.1)', () {
    test('toMap 仅含非空可选字段', () {
      const item = MediaItem(
        itemId: 'a1',
        type: 'image',
        name: 'logo.png',
        url: 'http://nas.local/logo.png',
        durationMs: 8000,
      );
      final m = item.toMap();
      expect(m['item_id'], 'a1');
      expect(m['type'], 'image');
      expect(m['duration_ms'], 8000);
      expect(m['loop'], false);
      expect(m.containsKey('size'), isFalse);
      expect(m.containsKey('sha256'), isFalse);
    });

    test('fromMap(toMap) 往返一致', () {
      const item = MediaItem(
        itemId: 'v1',
        type: 'video',
        name: 'promo.mp4',
        url: 'http://nas.local/promo.mp4',
        size: 1024,
        sha256: 'abc',
        durationMs: 60000,
        loop: true,
      );
      final back = MediaItem.fromMap(item.toMap());
      expect(back.itemId, item.itemId);
      expect(back.type, item.type);
      expect(back.url, item.url);
      expect(back.size, 1024);
      expect(back.sha256, 'abc');
      expect(back.durationMs, 60000);
      expect(back.loop, isTrue);
    });

    test('isImage 判定', () {
      const img = MediaItem(itemId: 'i', type: 'image', name: 'n', url: 'u');
      const vid = MediaItem(itemId: 'v', type: 'video', name: 'n', url: 'u');
      expect(img.isImage, isTrue);
      expect(vid.isImage, isFalse);
    });
  });

  group('DeviceStatus.fromMap (§5.1)', () {
    test('完整字段解析', () {
      final m = {
        'device_id': 'win-01',
        'device_name': '大厅左屏',
        'online': true,
        'group_id': 'lobby',
        'state': 'playing',
        'current': {
          'item_id': 'a1',
          'name': 'promo.mp4',
          'position_ms': 12000,
          'duration_ms': 60000,
        },
        'playlist_id': 'pl-1',
        'active_playlist': {
          'playlist_id': 'pl-1',
          'group_id': 'lobby',
          'sync': true,
          'loop': false,
          'items': [
            {'item_id': 'a1', 'type': 'video', 'name': 'promo.mp4', 'url': 'u'}
          ],
        },
        'volume': 80,
        'muted': false,
        'audio_master': true,
        'cache': {'a1': 'ready', 'b2': 'downloading:45%'},
        'clock_offset_ms': -12,
        'cpu': 18,
        'errors': <String>[],
        'last_seen': 1750000000000,
        'update_state': 'installing',
        'update_detail': 'verified',
        'update_version_code': 40,
      };
      final d = DeviceStatus.fromMap(m);
      expect(d.deviceId, 'win-01');
      expect(d.deviceName, '大厅左屏');
      expect(d.online, isTrue);
      expect(d.state, 'playing');
      expect(d.current?.name, 'promo.mp4');
      expect(d.current?.positionMs, 12000);
      expect(d.volume, 80);
      expect(d.audioMaster, isTrue);
      expect(d.cache['a1'], 'ready');
      expect(d.cache['b2'], 'downloading:45%');
      expect(d.clockOffsetMs, -12);
      expect(d.lastSeen, 1750000000000);
      expect(d.updateState, 'installing');
      expect(d.updateDetail, 'verified');
      expect(d.updateVersionCode, 40);
      expect(d.activePlaylist?.playlistId, 'pl-1');
      expect(d.activePlaylist?.items.single.itemId, 'a1');
      expect(d.activePlaylist?.loop, isFalse);
    });

    test('§19 config snapshot parses only redacted values', () {
      final d = DeviceStatus.fromMap({
        'device_id': 'and-01',
        'config_capabilities': {
          'safe_fields': ['device_name', 'group_id', 'volume', 'muted'],
          'transport_fields': ['transport_mode', 'broker_host', 'broker_port', 'use_wss'],
          'transport_configure': true,
          'rotate_device_key': true,
          'config_version': 2,
        },
        'config_snapshot': {
          'revision': 7,
          'values': {
            'device_name': 'Hall display',
            'group_id': 'hall',
            'volume': 70,
            'muted': false,
            'psk_configured': true,
          },
          'transport': {
            'broker_host': '10.0.0.8',
            'broker_port': 8771,
            'use_wss': true,
            'auto_discovery': false,
            'transport_mode': 'broker',
          },
        },
      });
      expect(d.configCapabilities?.safeFields, contains('muted'));
      expect(d.configCapabilities?.supportsTransportConfigure, isTrue);
      expect(d.configSnapshot?.revision, 7);
      expect(d.configSnapshot?.brokerHost, '10.0.0.8');
      expect(d.configSnapshot?.transportMode, 'broker');
      expect(d.configSnapshot?.pskConfigured, isTrue);
    });

    test('§19 commands keep safe patch, transport, and key rotation separate', () {
      final patch = Commands.configureDevice(
        deviceId: 'and-01', deviceName: 'Hall display', muted: true,
        requestId: 'cfg-7', baseRevision: 7,
      );
      expect(patch['request_id'], 'cfg-7');
      expect(patch['base_revision'], 7);
      expect(patch.containsKey('broker_host'), isFalse);
      expect(patch.containsKey('psk'), isFalse);

      expect(
        () => Commands.configPatch(
          deviceId: 'and-01',
          patch: {'broker_host': '10.0.0.8'},
        ),
        throwsArgumentError,
      );
      expect(
        () => Commands.configPatch(
          deviceId: 'and-01',
          patch: {'psk': 'replacement-key'},
        ),
        throwsArgumentError,
      );

      final transport = Commands.transportConfigure(
        deviceId: 'and-01', brokerHost: '', brokerPort: 8770,
        useWss: false, transportMode: 'p2p', requestId: 'transport-8',
      );
      expect(transport['broker_host'], '');
      expect(transport['transport_mode'], 'p2p');
      expect(transport['request_id'], 'transport-8');

      final key = Commands.rotateDeviceKey(
        deviceId: 'and-01', psk: 'replacement-key', requestId: 'key-9',
      );
      expect(key.keys, containsAll(['device_id', 'psk', 'request_id']));
    });

    test('缺省/缺失字段走默认值', () {
      final d = DeviceStatus.fromMap({'device_id': 'x'});
      expect(d.online, isFalse);
      expect(d.state, 'idle');
      expect(d.current, isNull);
      expect(d.volume, 0);
      expect(d.cache, isEmpty);
      expect(d.errors, isEmpty);
      expect(d.lastSeen, isNull);
    });

    test('AND10 Android error fields override idle projection and expose cause', () {
      final d = DeviceStatus.fromMap({
        'device_id': 'and-10',
        'state': 'idle',
        'playback_state': 'error',
        'playback_error': true,
        'errors': ['player:decode-failed'],
      });

      expect(d.state, 'idle'); // v1 state remains unchanged
      expect(d.effectivePlaybackState, 'error');
      expect(d.hasPlaybackError, isTrue);
      expect(d.playbackErrorDetail, 'player:decode-failed');
      expect(d.visibleErrors, isEmpty); // surfaced in the active playback row
    });

    test('AND10 legacy status keeps old state and error rendering semantics', () {
      final d = DeviceStatus.fromMap({
        'device_id': 'old-player',
        'state': 'idle',
        'errors': ['player:legacy-error'],
      });

      expect(d.effectivePlaybackState, 'idle');
      expect(d.hasPlaybackError, isFalse);
      expect(d.playbackErrorDetail, isNull);
      expect(d.visibleErrors, ['player:legacy-error']);
    });

    test('AND10 copyWith accepts recovery and clears active playback cause', () {
      final failed = DeviceStatus.fromMap({
        'device_id': 'and-10',
        'state': 'idle',
        'playback_state': 'error',
        'playback_error': true,
        'errors': ['player:decode-failed', 'update:old-failure'],
      });

      final recovered = failed.copyWith(
        state: 'playing',
        playbackState: 'playing',
        playbackError: false,
      );

      expect(recovered.effectivePlaybackState, 'playing');
      expect(recovered.hasPlaybackError, isFalse);
      expect(recovered.playbackErrorDetail, isNull);
      expect(recovered.visibleErrors, ['update:old-failure']);
    });
  });

  group('WallSnapshot.fromMap (§5.2)', () {
    test('groups + devices 嵌套解析', () {
      final m = {
        'server_time': 1750000000000,
        'groups': [
          {
            'group_id': 'lobby',
            'name': '大厅',
            'sync': true,
            'playlist_id': 'pl-1',
            'members': ['win-01', 'and-02'],
          },
        ],
        'devices': [
          {'device_id': 'win-01', 'group_id': 'lobby', 'online': true},
        ],
      };
      final w = WallSnapshot.fromMap(m);
      expect(w.serverTime, 1750000000000);
      expect(w.groups.length, 1);
      expect(w.groups.first.members, ['win-01', 'and-02']);
      expect(w.groups.first.sync, isTrue);
      expect(w.devices.length, 1);
      expect(w.devices.first.deviceId, 'win-01');
    });

    test('空快照', () {
      final w = WallSnapshot.fromMap(const {});
      expect(w.groups, isEmpty);
      expect(w.devices, isEmpty);
    });
  });

  group('ThumbMeta.fromMap (§6.4)', () {
    test('解析 + mime 默认', () {
      final t = ThumbMeta.fromMap({
        'device_id': 'win-01',
        'item_id': 'image-01',
        'runtime_mode': 'visual',
        'mode_generation': 7,
        'session_id': 'boot-2',
        'seq': 3,
        'bytes': 4096,
      });
      expect(t, isNotNull);
      final parsed = t!;
      expect(parsed.deviceId, 'win-01');
      expect(parsed.itemId, 'image-01');
      expect(parsed.runtimeMode, 'visual');
      expect(parsed.modeGeneration, 7);
      expect(parsed.sessionId, 'boot-2');
      expect(parsed.seq, 3);
      expect(parsed.bytes, 4096);
      expect(parsed.mime, 'image/jpeg');
    });

    test('身份字段不完整时拒绝解析', () {
      expect(ThumbMeta.fromMap({'device_id': 'win-01', 'bytes': 3}), isNull);
    });
  });

  group('AnnounceInfo 往返 (§7)', () {
    test('toMap/fromMap 一致，broker_hint 可空', () {
      const a = AnnounceInfo(
        deviceId: 'win-01',
        deviceName: '大厅左屏',
        ip: '192.168.1.50',
        brokerHint: '192.168.1.10:8770',
      );
      final back = AnnounceInfo.fromMap(a.toMap());
      expect(back.deviceId, 'win-01');
      expect(back.ip, '192.168.1.50');
      expect(back.brokerHint, '192.168.1.10:8770');

      const noHint =
          AnnounceInfo(deviceId: 'd', deviceName: 'n', ip: '1.2.3.4');
      expect(noHint.toMap().containsKey('broker_hint'), isFalse);
    });

    test('真实故障样本：通配 broker_hint 不覆盖 P2P 直连', () {
      const invalid = AnnounceInfo(
        deviceId: 'and-be5e93c9f0',
        deviceName: 'and-be5e93c9f0',
        ip: '10.10.8.149',
        brokerHint: '0.0.0.0:8770',
        topology: 'p2p',
      );

      expect(invalid.brokerEndpoint, isNull);
    });

    test('真实故障样本：声明 p2p 的设备不把普通 broker_hint 当协调端', () {
      const announcedP2p = AnnounceInfo(
        deviceId: 'and-e2d7c5b16f',
        deviceName: 'and-e2d7c5b16f',
        ip: '10.10.8.160',
        brokerHint: '10.10.8.160:8770',
        topology: 'p2p',
      );

      expect(announcedP2p.brokerEndpoint, isNull);
    });
  });

  group('Commands payload (§6/§9)', () {
    test('hello controller', () {
      final p = Commands.hello(controllerId: 'phone-jay');
      expect(p['role'], 'controller');
      expect(p['controller_id'], 'phone-jay');
      expect(p['app_version'], '1.0.0');
    });

    test('playlist 含全部字段', () {
      final p = Commands.playlist(
        playlistId: 'pl-1',
        groupId: 'lobby',
        sync: true,
        loopMode: LoopMode.one,
        items: const [
          MediaItem(itemId: 'a', type: 'video', name: 'n', url: 'u'),
        ],
      );
      expect(p['playlist_id'], 'pl-1');
      expect(p['group_id'], 'lobby');
      expect(p['sync'], isTrue);
      // §6.3 canonical + legacy-compat projection both emitted
      expect(p['loop_mode'], 'one');
      expect(p['loop'], isTrue);
      expect((p['items'] as List).length, 1);
    });

    test('playlist/status round-trip per-replace push_id', () {
      final p = Commands.playlist(
        playlistId: 'same-id',
        groupId: 'lobby',
        sync: true,
        loopMode: LoopMode.all,
        items: const [],
        mode: 'replace',
        pushId: 'push-2',
      );
      expect(p['push_id'], 'push-2');
      final d = DeviceStatus.fromMap({
        'device_id': 'd1',
        'playlist_id': 'same-id',
        'push_id': 'push-2',
      });
      expect(d.pushId, 'push-2');
      expect(d.copyWith(online: false).pushId, 'push-2');
    });

    test('prepare 默认 start_index/seek_ms', () {
      final p = Commands.prepare(playlistId: 'pl-1', groupId: 'g');
      expect(p['start_index'], 0);
      expect(p['seek_ms'], 0);
      expect(p.containsKey('prefetch'), isFalse);
      expect(p.containsKey('barrier_timeout_ms'), isFalse);
    });

    test('prepare/play_at carry the replace push_id', () {
      final prepare = Commands.prepare(
          playlistId: 'pl-1', groupId: 'g', pushId: 'push-7');
      final playAt = Commands.playAt(
          playlistId: 'pl-1', groupId: 'g', playAtMs: 42, pushId: 'push-7');
      expect(prepare['push_id'], 'push-7');
      expect(playAt['push_id'], 'push-7');
    });

    test('prepare 可携带预缓存栅栏参数', () {
      final p = Commands.prepare(
        playlistId: 'pl-1',
        groupId: 'g',
        prefetch: true,
        barrierTimeoutMs: 120000,
      );
      expect(p['prefetch'], isTrue);
      expect(p['barrier_timeout_ms'], 120000);
    });

    test('set_volume clamp 到 0..100', () {
      final hi = Commands.setVolume(volume: 150, groupId: 'g');
      final lo = Commands.setVolume(volume: -5, deviceId: 'd');
      expect(hi['volume'], 100);
      expect(lo['volume'], 0);
      expect(hi['group_id'], 'g');
      expect(lo['device_id'], 'd');
    });

    test('_target 只填非空目标', () {
      final g = Commands.pause(groupId: 'lobby');
      expect(g['group_id'], 'lobby');
      expect(g.containsKey('device_id'), isFalse);

      final d = Commands.stop(deviceId: 'win-01');
      expect(d['device_id'], 'win-01');
      expect(d.containsKey('group_id'), isFalse);
    });

    test('set_audio_master / assign_group', () {
      final am = Commands.setAudioMaster(
          groupId: 'lobby', deviceIds: ['win-01', 'and-02']);
      expect(am['group_id'], 'lobby');
      expect(am['device_ids'], ['win-01', 'and-02']);

      final ag = Commands.assignGroup(deviceId: 'win-01', groupId: 'hall');
      expect(ag['device_id'], 'win-01');
      expect(ag['group_id'], 'hall');
    });
  });

  group('Playlist editing pure logic', () {
    const a = MediaItem(itemId: 'a', type: 'video', name: 'A', url: 'a');
    const b = MediaItem(itemId: 'b', type: 'video', name: 'B', url: 'b');
    const c = MediaItem(itemId: 'c', type: 'video', name: 'C', url: 'c');

    test('move preserves all items and order', () {
      expect(PlaylistEditing.move(const [a, b, c], 2, 0).map((e) => e.itemId),
          ['c', 'a', 'b']);
    });
    test('delete removes only selected item', () {
      expect(PlaylistEditing.removeAt(const [a, b, c], 1).map((e) => e.itemId),
          ['a', 'c']);
    });
    test('invalid edits leave list unchanged', () {
      expect(PlaylistEditing.move(const [a, b], -1, 0), [a, b]);
      expect(PlaylistEditing.removeAt(const [a, b], 4), [a, b]);
    });
  });

  group('fmtMs', () {
    test('毫秒 → mm:ss', () {
      expect(fmtMs(0), '00:00');
      expect(fmtMs(12000), '00:12');
      expect(fmtMs(65000), '01:05');
      expect(fmtMs(-100), '00:00');
    });
  });
}
