import 'dart:async';
import 'dart:typed_data';

import '../protocol/envelope.dart';
import '../protocol/messages.dart';
import '../protocol/thumb_pairing.dart';
import 'clock_master.dart';
import 'group_expander.dart';
import 'handshake.dart';
import 'wall_aggregator.dart';
import 'ws_link.dart';

/// 一条 p2p 直连的生命周期态（§14.5 可见性）：遥控端拨号 → 握手 → 就绪 / 失败。
/// 供 UI 把「连接中 / 已连接 / 失败(原因)」直接画在设备卡上，不再静默吞掉。
enum PeerLinkState { connecting, connected, failed }

/// 一个被控端的拨号目标。
class P2pPeer {
  const P2pPeer({
    required this.deviceId,
    required this.host,
    required this.port,
    this.deviceName,
    this.secure = false,
  });

  final String deviceId;
  final String host;
  final int port;
  final String? deviceName;
  final bool secure;

  Uri get uri => Uri.parse('${secure ? 'wss' : 'ws'}://$host:$port');
}

/// p2p 协调端（protocol_spec.md §14.3）：遥控端兼任 broker。
///
/// 职责（均为遥控端客户端侧本地完成）：
///  - **多连接管理**：对每台发现到的被控端各开一条 WS（被控端在 p2p 下跑 WS 服务端）。
///  - **主时钟**（[ClockMaster]）：回应各 player 的 `time_sync` → `time_sync_ack`。
///  - **三段握手编排**（[HandshakeOrchestrator]）：fan `prepare` → 收 `ready`/超时 → `play_at`。
///  - **组扇出**（[GroupExpander]）：`to:"group:<gid>"` 本地展开为逐成员发送。
///  - **状态墙聚合**（[WallAggregator]）：合并各 `status` 为本地设备墙快照。
///
/// 退化（§14.4）：WiFi 抖动、单遥控端、尽力而为同步（典型 ±100–200ms），适合 ≤8 台。
class P2pCoordinator {
  P2pCoordinator({
    required this.codec,
    required this.controllerId,
    WsLinkFactory? linkFactory,
    int Function()? nowFn,
    int readyTimeoutMs = 2000,
    int bufferMs = 2000,
  })  : _linkFactory = linkFactory ?? IoWsLink.connect,
        _now = nowFn ?? nowMs,
        _readyTimeoutMs = readyTimeoutMs,
        _bufferMs = bufferMs {
    clock = ClockMaster(nowFn: _now);
    aggregator = WallAggregator();
    handshake = HandshakeOrchestrator(
      nowFn: _now,
      onPlayAt: _onPlayAtReady,
      onLog: _log,
    );
  }

  /// 与全系统一致的信封编解码器（签名/验签，按 authMode）。
  EnvelopeCodec codec;

  /// 本遥控端 id。
  String controllerId;

  final WsLinkFactory _linkFactory;
  final int Function() _now;
  final int _readyTimeoutMs;
  final int _bufferMs;

  late final ClockMaster clock;
  late final WallAggregator aggregator;
  late final HandshakeOrchestrator handshake;

  /// 聚合后的设备墙快照变化回调（替代 broker 的 wall 帧）。
  void Function(WallSnapshot snapshot)? onWall;

  /// 连接的对端数量变化（用于 UI“已连 N 台”展示）。
  void Function(int connectedCount)? onPeers;

  /// 收到某台被控端的缩略图 JPEG（thumb_meta + 紧跟的二进制帧配对完成后）。
  /// 与 broker 路径 [BrokerClient.onThumb] 行为一致（复用 [ThumbPairing]）。
  void Function(ThumbMeta meta, Uint8List jpeg)? onThumb;

  /// 单台对端连接态变化（§14.5 可见性）：connecting/connected/failed，
  /// failed 时 [reason] 给出原因（超时/拒绝/握手失败）。UI 据此画每张卡的状态。
  void Function(String deviceId, PeerLinkState state, String? reason)? onPeerState;

  /// 身份归一回调（根因 A 修复）：当一条以占位 key（`host:port`，扫码/手动添加时
  /// 无真实 device_id）建立的直连,从对端 `welcome`/`status` 拿到**真实 device_id**
  /// 后,把连接从占位 key 重绑定到真实 id。UI 层据此把占位卡与真实卡收敛成一张
  /// （否则设备墙会同时出现「占位卡(恒连)」+「真实卡(随 status 时断)」两张）。
  void Function(String placeholderId, String realId)? onPeerIdentified;

  /// §debug: 被控端回传的调试快照（diagnostic_status）。与 broker 路径
  /// [BrokerClient.onDiagnostic] 语义一致，供上层喂给挂起的 completer。
  void Function(String deviceId, String detail)? onDiagnostic;

  /// §debug: 被控端回传的日志内容（download_logs_result）。与 broker 路径
  /// [BrokerClient.onLogDownload] 语义一致。p2p 模式若不接住这两类回帧，
  /// 控制端的挂起 completer 必然 30s 超时（与 broker dispatch 漏表同因）。
  void Function(String deviceId, String text, String fileName)? onLogDownload;

  /// 被控端回传的升级阶段（update_status）。
  void Function(String deviceId, String state, String detail, int versionCode)?
      onUpdateStatus;

  /// §27/§28 播放端回传的 cache_cleanup_result / cache_inventory_result 终态帧。
  /// 与 [BrokerClient.onCacheCleanupResult] 语义一致 —— 两传输汇入 WallState 的同一
  /// 归约器。P2P 显式处理这两种入站类型(protocol §27 兼容/转发)。
  void Function(Map<String, dynamic> payload)? onCacheCleanupResult;
  void Function(Map<String, dynamic> payload)? onCacheInventoryResult;

  /// §19 config patch results converge with [BrokerClient] in WallState.
  void Function(Map<String, dynamic> payload)? onConfigPatchResult;
  void Function(Map<String, dynamic> payload)? onRuntimeModeResult;
  void Function(Map<String, dynamic> payload)? onMusicPlaylistResult;

  /// 诊断日志。
  void Function(String line)? onLog;

  final Map<String, WsLink> _links = {};
  final Set<WsLink> _upgraded = {};
  final Set<WsLink> _verified = {};
  final Map<String, _GroupDeletion> _groupDeletions = {};
  final Map<String, _PeerSubs> _subs = {};
  final Map<String, P2pPeer> _peers = {};
  bool _disposed = false;

  // ---- 断线主动重连（任务 C，与 broker 指数退避对齐）----
  /// 每个仍被期望连接的 key 的待重连定时器。断线后按退避重拨，重连成功即清。
  final Map<String, Timer> _reconnectTimers = {};

  /// 每个 key 的当前退避（ms）。首次 1s，翻倍到上限 30s；会话可用后归零。
  final Map<String, int> _reconnectBackoff = {};

  /// 连续握手失败次数（endpoint 键）。重复全量发现不解禁；需移除/手动重试。
  /// 曾经连上又掉线的不计入：那是网络闪断，仍按退避重连。
  final Map<String, int> _handshakeFailures = {};

  /// 退避下限/上限（ms）——与 [BrokerClient] 一致，避免无限狂拨。
  static const int _reconnectMinMs = 1000;
  static const int _reconnectMaxMs = 30000;
  static const int _handshakeFailStop = 6;

  /// 当前已建立直连的 device_id 集合。
  Set<String> get connectedIds => {
    for (final entry in _links.entries)
      if (_verified.contains(entry.value)) entry.key,
  };
  int get connectedCount => connectedIds.length;

  /// Controller-side forget/remove: drop the live P2P connection, pending
  /// reconnect, and locally aggregated status. This is not a remote uninstall;
  /// discovery/QR can add the player back later.
  void forgetDevice(String deviceId) {
    if (deviceId.isEmpty) return;
    _disconnect(deviceId, removeStatus: true);
    aggregator.remove(deviceId);
    _emitWall();
    _emitPeers();
  }

  // ---- 连接管理 ----

  /// 用一组发现到的对端刷新连接：新增的拨号，消失的断开。
  ///
  /// **按连接端点(host:port)对账,而非按 deviceId**(根因 A 修复的关键):一条连接一旦
  /// 从占位 key(`host:port`)重绑定到真实 device_id,后续发现仍可能只知道占位 id
  /// (扫码 URI 无真实 id)。若仍按 deviceId 对账,会把「已重绑定到真实 id 的活连接」
  /// 误判为「已消失」而断开,再以占位 key 重拨 → 抖动 + 回到双命名空间。以端点对账则
  /// 天然幂等:同一 host:port 的连接不论当前挂在哪个 key 下,都视为「已存在,不动」。
  void setPeers(Iterable<P2pPeer> peers) {
    if (_disposed) return;
    final nextByEndpoint = {for (final p in peers) _endpoint(p): p};
    final removed = <String>{};
    // 断开端点不再出现的对端(用当前实际 key 断,兼容已重绑定的连接)。
    for (final key in _links.keys.toList()) {
      final peer = _peers[key];
      final ep = peer == null ? null : _endpoint(peer);
      if (ep == null || !nextByEndpoint.containsKey(ep)) {
        removed.add(key);
      }
    }
    if (removed.isNotEmpty) {
      // Prune the whole batch before any single removal can release a
      // barrier to another link that is also being torn down.
      cancelSyncForTargets(removed);
      for (final key in removed) {
        _disconnect(key);
      }
      _emitWall();
    }
    // 端点不再出现、但仍挂着待重连的对端（断线后正退避重拨中，已不在 _links）：
    // 一并清掉，避免对「发现列表已移除的设备」孤儿式无限重连。
    for (final key in _peers.keys.toList()) {
      if (_links.containsKey(key)) continue;
      final peer = _peers[key];
      final ep = peer == null ? null : _endpoint(peer);
      if (ep == null || !nextByEndpoint.containsKey(ep)) {
        _cancelReconnect(key);
        if (ep != null) _handshakeFailures.remove(ep);
        _peers.remove(key);
      }
    }
    // 已连端点集合(当前挂在任意 key 下的连接)。
    final knownEndpoints = _peers.values.map(_endpoint).toSet();
    // Identical cache refreshes neither cancel backoff nor release a stopped
    // endpoint. Only removal/reappearance, endpoint change or explicit retry do.
    for (final entry in nextByEndpoint.entries) {
      if (knownEndpoints.contains(entry.key)) continue;
      final p = entry.value;
      _peers[p.deviceId] = p;
      _handshakeFailures.remove(entry.key);
      if (!_links.containsKey(p.deviceId)) _dial(p);
    }
    _emitPeers();
  }

  /// 一台对端的连接端点标识（host:port，归一小写去空格）。身份对账的稳定键。
  static String _endpoint(P2pPeer p) =>
      '${p.secure}:${p.host.trim().toLowerCase()}:${p.port}';

  void _dial(P2pPeer peer) {
    if (_disposed) return;
    // 去重（任务 C）：同一端点已有活连接（或正被另一条 _dial 建立）时不重复拨号——
    // 断线重连定时器与 discover 驱动的 setPeers 可能同时想拨同一台，防双连接。
    if (_hasLinkForEndpoint(_endpoint(peer))) {
      _log('拨号 ${peer.deviceId}(${peer.uri}) 跳过：该端点已有活连接');
      return;
    }
    // 本次要（重新）建连 → 清掉该 key 的待重连定时器，避免重复触发。
    _cancelReconnectTimer(peer.deviceId);
    // §14.5 可见性：拨号即上报 connecting，UI 立刻显示「连接中」。
    _emitPeerState(peer.deviceId, PeerLinkState.connecting, null);
    final WsLink link;
    try {
      link = _linkFactory(peer.uri);
    } catch (e) {
      _log('拨号 ${peer.deviceId}(${peer.uri}) 失败: $e');
      _emitPeerState(peer.deviceId, PeerLinkState.failed, '拨号失败: $e');
      final ep = _endpoint(peer);
      _handshakeFailures[ep] = (_handshakeFailures[ep] ?? 0) + 1;
      _scheduleReconnect(peer.deviceId);
      return;
    }
    _links[peer.deviceId] = link;
    // 缩略图两帧配对：与 broker 路径复用同一 [ThumbPairing]。thumb_meta 文本帧在
    // _onText 里喂给它，紧跟的二进制帧在 binaryStream listener 里喂给它。
    final thumbs = ThumbPairing(
      onThumb: (meta, jpeg) {
        final actualId = _keyForLink(link);
        if (actualId == null || meta.deviceId != actualId) {
          _log('缩略图设备身份不符(meta=${meta.deviceId}, link=$actualId)，丢弃');
          return;
        }
        onThumb?.call(meta, jpeg);
      },
      onLog: _log,
    );
    // 所有回调都用 [_keyForLink] 解析「这条 link **当前**挂在哪个 key 下」,而非闭包
    // 捕获拨号时的占位 key——身份归一(重绑定)后这条 link 已挂到真实 device_id,
    // 若仍按占位 key 清理会漏删/错删,留下孤儿连接(设备墙恒显已连的幽灵卡)。
    final textSub = link.textStream.listen(
      (text) {
        final key = _keyForLink(link);
        if (key != null) _onText(key, text);
      },
      onError: (Object e) {
        final key = _keyForLink(link);
        if (key != null) _onLinkError(key, e);
      },
      onDone: () => _onLinkDone(
        _keyForLink(link) ?? peer.deviceId,
        link: link,
      ),
      cancelOnError: false,
    );
    // 二进制帧只承载缩略图 JPEG；交给该连接的 [ThumbPairing] 与前一帧 thumb_meta
    // 配对（onError/onDone 由 text 订阅统一处理连接生命周期，这里不重复上报）。
    final binarySub = link.binaryStream.listen(
      (bytes) {
        final key = _keyForLink(link);
        if (key != null) _thumbsFor(key)?.onBinary(bytes);
      },
      cancelOnError: false,
    );
    _subs[peer.deviceId] =
        _PeerSubs(link: link, text: textSub, binary: binarySub, thumbs: thumbs);
    link.ready.then((_) {
      final key = _keyForLink(link);
      if (key == null) return; // 已被替换/断开
      _upgraded.add(link);
      _log('已连接被控端 ${peer.deviceName ?? peer.deviceId}(${peer.uri})');
      // HTTP upgrade only proves the socket opened. Keep accumulated backoff
      // until a verified application frame proves a stable session.
      _sendHello(key);
      _emitPeers();
    }).catchError((Object e) {
      final key = _keyForLink(link) ?? peer.deviceId;
      if (!identical(_links[key], link)) return;
      _log('握手失败 $key: $e');
      _emitPeerState(key, PeerLinkState.failed, '握手失败: $e');
      _onLinkDone(key, link: link);
    });
  }

  /// 反查一条 link 当前挂在哪个 key 下（身份归一后 key 可能已从占位迁到真实 id）。
  String? _keyForLink(WsLink link) {
    for (final e in _links.entries) {
      if (identical(e.value, link)) return e.key;
    }
    return null;
  }

  /// 从一帧里取该对端的**真实 device_id**（身份权威）：
  ///  - status/ready 等:优先 `payload.device_id`(与 [WallAggregator] 聚合键一致)。
  ///  - welcome 等无 payload.device_id:从 `from`(如 `player:and-b87bfc8e49`)剥前缀。
  /// 取不到(空/无前缀)→ null,不触发归一(维持占位 key)。
  static String? _realIdOf(Envelope env) {
    // Only identity-bearing handshake/status frames may rename a live link.
    // Application payloads such as thumb_meta also contain device_id, but that
    // value must be checked against the established link identity, never used
    // to rewrite it (otherwise a spoofed thumbnail renames its own connection).
    if (env.type == 'welcome' || env.type == 'status' || env.type == 'ready') {
      final pid = env.payload['device_id'];
      if (pid is String && pid.isNotEmpty) return pid;
    }
    if (env.type != 'welcome') return null;
    final from = env.from;
    final i = from.indexOf(':');
    if (i >= 0 && i + 1 < from.length) return from.substring(i + 1);
    return from.isNotEmpty ? from : null;
  }

  /// 若 [arrivalKey] 仍是占位 key 且本帧带出了真实 device_id,则把连接从占位 key
  /// 重绑定到真实 id。返回**归一后应使用的 key**（真实 id;无需归一时原样返回）。
  String _maybeRebind(String arrivalKey, Envelope env) {
    final realId = _realIdOf(env);
    if (realId == null || realId == arrivalKey) return arrivalKey;
    // arrivalKey 已不是活连接(可能上一帧已归一) → 直接用当前应归属的 key。
    if (!_links.containsKey(arrivalKey)) {
      return _links.containsKey(realId) ? realId : arrivalKey;
    }
    _rebind(arrivalKey, realId);
    return realId;
  }

  /// 把 [from] 键上的连接(link/sub/peer)迁移到 [to] 键（真实 device_id）。
  void _rebind(String from, String to) {
    final link = _links.remove(from);
    if (link == null) return;
    final sub = _subs.remove(from);
    final peer = _peers.remove(from);
    final previousBackoff = _reconnectBackoff.remove(from);
    _cancelReconnectTimer(from);
    if (previousBackoff != null) _reconnectBackoff[to] = previousBackoff;
    // 去重:真实 id 已有另一条连接(重复拨号/重连窗口) → 关掉旧的,新连接接管该 id。
    if (_links.containsKey(to)) {
      _log('身份归一去重: $to 已有连接,关闭旧连接保留新连接($from)');
      cancelSyncForTargets({to});
      _subs.remove(to)?.cancel();
      final replaced = _links.remove(to);
      _upgraded.remove(replaced);
      _verified.remove(replaced);
      replaced?.close();
      _cancelReconnect(to);
    }
    _links[to] = link;
    if (sub != null) _subs[to] = sub;
    // peer 元数据用真实 id 重登记(host/port/name 不变,仅键归一)。
    _peers[to] = peer == null
        ? P2pPeer(deviceId: to, host: '', port: 0)
        : P2pPeer(
            deviceId: to,
            host: peer.host,
            port: peer.port,
            deviceName: peer.deviceName,
            secure: peer.secure,
          );
    _log('身份归一: 占位 key "$from" → 真实 device_id "$to"');
    // UI 层据此把占位卡与真实卡收敛成一张,并迁移接入态。
    onPeerIdentified?.call(from, to);
    _emitPeers();
  }

  void _sendHello(String deviceId) {
    // §17.3：p2p 下遥控端是协调端，其 key_mode 是该拓扑的权威，随 hello 声明给各 player，
    // player 据此决定验本端帧用 device_key（derived）还是 PSK（global）。
    _sendTo(deviceId, 'hello', to: 'player:$deviceId', payload: {
      'role': 'controller',
      'controller_id': controllerId,
      'app_version': '1.0.0',
      'topology': 'p2p',
      'auth_mode': codec.authMode.wire,
      'key_mode': codec.keyMode.wire,
    });
  }

  /// 主动断开（对端从发现列表消失）：这是「不再期望连接」，因此清 peer + 退避 +
  /// 待重连定时器，绝不重连（否则会和 setPeers 的意图打架、拨一台已被移除的设备）。
  void _disconnect(String deviceId, {bool removeStatus = false}) {
    cancelSyncForTargets({deviceId});
    _subs.remove(deviceId)?.cancel();
    final link = _links.remove(deviceId);
    _upgraded.remove(link);
    _verified.remove(link);
    link?.close();
    final peer = _peers.remove(deviceId);
    if (peer != null) _handshakeFailures.remove(_endpoint(peer));
    _cancelReconnect(deviceId);
    if (removeStatus) {
      aggregator.remove(deviceId);
    } else {
      aggregator.markOffline(deviceId);
    }
  }

  /// 某端点当前是否已有一条活连接（按 host:port 归一，与 setPeers 对账口径一致）。
  bool _hasLinkForEndpoint(String endpoint) {
    for (final key in _links.keys) {
      final p = _peers[key];
      if (p != null && _endpoint(p) == endpoint) return true;
    }
    return false;
  }

  /// 断线后按退避安排一次主动重连（任务 C）。仅当该 key 仍被期望连接（[_peers] 里
  /// 还在）且尚无待重连定时器时才排；重连前 [_dial] 会再按端点去重，防双连接。
  void _scheduleReconnect(String deviceId) {
    if (_disposed) return;
    final peer = _peers[deviceId];
    if (peer == null) return;
    final fails = _handshakeFailures[_endpoint(peer)] ?? 0;
    if (fails >= _handshakeFailStop) {
      _log('停止重连 $deviceId：连续会话失败 $fails 次，需移除后重新发现或手动重连');
      _cancelReconnect(deviceId);
      return;
    }
    if (_reconnectTimers.containsKey(deviceId)) return; // 已在排队
    if (_hasLinkForEndpoint(_endpoint(peer))) return; // 端点已另有活连接
    final delay = _reconnectBackoff[deviceId] ?? _reconnectMinMs;
    _reconnectBackoff[deviceId] =
        (delay * 2).clamp(_reconnectMinMs, _reconnectMaxMs);
    _log('${delay}ms 后重连 $deviceId(${peer.uri})');
    _reconnectTimers[deviceId] = Timer(Duration(milliseconds: delay), () {
      _reconnectTimers.remove(deviceId);
      if (_disposed) return;
      final p = _peers[deviceId];
      if (p == null) return; // 排队期间被移除
      if (_hasLinkForEndpoint(_endpoint(p))) return; // 排队期间已由别处连上
      _dial(p);
    });
  }

  /// 取消并清掉某 key 的待重连定时器 + 退避状态。
  void _cancelReconnect(String deviceId) {
    _cancelReconnectTimer(deviceId);
    _reconnectBackoff.remove(deviceId);
  }

  void _cancelReconnectTimer(String deviceId) {
    _reconnectTimers.remove(deviceId)?.cancel();
  }

  void _onLinkError(String deviceId, Object e) {
    _log('连接错误 $deviceId: $e');
    _emitPeerState(deviceId, PeerLinkState.failed, '连接错误: $e');
  }

  void _onLinkDone(String deviceId, {required WsLink link}) {
    final code = link.closeCode;
    final reason = link.closeReason;
    final detail =
        'code=${code ?? "unknown"} reason=${reason?.isNotEmpty == true ? reason : "none"}';
    _log('连接关闭 $deviceId ($detail)');
    if (!identical(_links[deviceId], link)) {
      final stale = _subs[deviceId];
      if (stale != null && identical(stale.link, link)) {
        _subs.remove(deviceId)?.cancel();
      }
      _log('忽略旧连接关闭 $deviceId：replacement 仍为当前连接');
      return;
    }
    cancelSyncForTargets({deviceId});
    final wasConnected = _verified.remove(link);
    _upgraded.remove(link);
    final peer = _peers[deviceId];
    if (!wasConnected && peer != null) {
      final ep = _endpoint(peer);
      _handshakeFailures[ep] = (_handshakeFailures[ep] ?? 0) + 1;
    }
    final currentSubs = _subs[deviceId];
    if (currentSubs != null && identical(currentSubs.link, link)) {
      _subs.remove(deviceId)?.cancel();
    }
    _links.remove(deviceId);
    link.close();
    aggregator.markOffline(deviceId);
    // 曾连上又断开 → 失败态（掉线）；从未连上的（拨号即失败）已在 _dial 上报。
    _emitPeerState(deviceId, PeerLinkState.failed,
        '${wasConnected ? "连接断开" : "应用会话未验证"} ($detail)');
    // 任务 C：断线主动重连（带退避）。仅当该端点仍被期望连接（未被 _disconnect
    // 移除）时才排——靠 UDperiodic discover 才重连有状态空档，这里补上主动重连。
    _scheduleReconnect(deviceId);
    _emitWall();
    _emitPeers();
  }

  // ---- 入站分发 ----

  /// 处理一条来自 [deviceId] 直连的文本帧。包级可见以便单测直接驱动。
  void handleFrame(String deviceId, String text) => _onText(deviceId, text);

  void _onText(String arrivalKey, String text) {
    final link = _links[arrivalKey];
    if (link == null || _disposed || !_upgraded.contains(link)) return;
    final Envelope env;
    try {
      env = Envelope.fromJson(text);
    } catch (e) {
      _log('JSON 解析失败($arrivalKey): $e');
      return;
    }
    final vr = codec.verify(env);
    if (vr != VerifyError.ok) {
      _log('入站验签失败($arrivalKey ${env.type}): $vr');
      return;
    }
    final realId = _realIdOf(env);
    final peer = _peers[arrivalKey];
    // A READY belongs to the verified socket that received prepare. It
    // cannot identify a placeholder or take over a different live link.
    if (env.type == 'ready' && (!_verified.contains(link) ||
        env.from != 'player:$arrivalKey' || realId != arrivalKey)) return;
    if (realId != null && env.from != 'player:$realId') {
      _log('丢弃发送者与设备身份不符的应用帧($arrivalKey)');
      return;
    }
    final placeholder = peer != null && arrivalKey.endsWith(':${peer.port}');
    if (realId != null && realId != arrivalKey && !placeholder) {
      _log('丢弃设备身份不符的应用帧($arrivalKey/$realId)');
      return;
    }
    // 根因 A 修复:身份归一。占位 key(host:port)承载的连接,一旦帧里带出真实
    // device_id(status/ready 的 payload.device_id,或 welcome 的 from=player:<id>),
    // 就把连接从占位 key 重绑定到真实 id,使 connectedIds 与 WallAggregator/
    // GroupExpander 用的 device_id 归一到同一命名空间。归一后:组扇出求交集正常命中、
    // 握手会话目标集用真实 id → ready 匹配成功 → play_at 正常下发(不再黑屏)。
    final deviceId = _maybeRebind(arrivalKey, env);
    if ((env.type == 'cache_cleanup_result' || env.type == 'cache_inventory_result') &&
        (!_verified.contains(link) || env.from != 'player:$deviceId' ||
            env.payload['device_id'] != deviceId ||
            (env.to != 'controller' && env.to != codec.fromAddress))) {
      _log('丢弃目标或设备身份不符的缓存结果($deviceId)');
      return;
    }
    if ((env.type == 'welcome' || env.type == 'status') && realId != null) {
      _verified.add(link);
      _reconnectBackoff.remove(arrivalKey);
      if (peer != null) _handshakeFailures.remove(_endpoint(peer));
      _emitPeerState(deviceId, PeerLinkState.connected, null);
      _emitPeers();
    }
    switch (env.type) {
      case 'welcome':
        _log('被控端 $deviceId welcome(topology=${env.payload['topology']})');
        final snap = (env.payload['snapshot'] as Map?)?.cast<String, dynamic>();
        if (snap != null) {
          for (final d in WallSnapshot.fromMap(snap).devices) {
            if (d.deviceId == deviceId) _mergeStatus(d);
          }
          _emitWall();
        }
        break;
      case 'status':
        // A direct status is itself a live observation for older players that
        // omit online. An explicit false must still exclude a group recipient.
        _mergeStatus(DeviceStatus.fromMap({'online': true, ...env.payload}));
        _confirmGroupDeletion(deviceId, env.payload['group_id'], link);
        _emitWall();
        break;
      case 'time_sync':
        _answerTimeSync(deviceId, env);
        break;
      case 'ready':
        _acceptReady(deviceId, env.payload);
        break;
      case 'thumb_meta':
        // §6.4：缩略图元信息，紧跟一个二进制帧。交给该连接的配对状态机暂存，
        // 二进制帧由 binaryStream listener 喂入完成配对（与 broker 路径一致）。
        _thumbsFor(deviceId)?.onMeta(env.payload);
        break;
      case 'ack':
        _log('ack($deviceId): ${env.payload}');
        break;
      case 'error':
        _log('error($deviceId): ${env.payload}');
        break;
      case 'diagnostic_status':
        // §debug: 被控端回传调试快照。带回帧自己的 device_id（缺省回落到连接归一
        // 后的 deviceId），供上层匹配挂起的 requestDebugSnapshot completer。
        onDiagnostic?.call(
          _asStr(env.payload['device_id'], deviceId),
          _asStr(env.payload['detail']),
        );
        break;
      case 'download_logs_result':
        // §debug: 被控端回传日志文本，供上层落盘完成 downloadPlayerLogs。
        onLogDownload?.call(
          _asStr(env.payload['device_id'], deviceId),
          _asStr(env.payload['text']),
          _asStr(env.payload['file_name'], 'player.log'),
        );
        break;
      case 'update_status':
        onUpdateStatus?.call(
          _asStr(env.payload['device_id'], deviceId),
          _asStr(env.payload['state']),
          _asStr(env.payload['detail']),
          (env.payload['version_code'] as num?)?.toInt() ?? 0,
        );
        break;
      case 'cache_cleanup_result':
        onCacheCleanupResult?.call(env.payload);
        break;
      case 'cache_inventory_result':
        onCacheInventoryResult?.call(env.payload);
        break;
      case 'config_patch_result':
        onConfigPatchResult?.call(_withDevice(env.payload, deviceId));
        break;
      case 'runtime_mode_result':
        onRuntimeModeResult?.call(_withDevice(env.payload, deviceId));
        break;
      case 'music_playlist_result':
        onMusicPlaylistResult?.call(_withDevice(env.payload, deviceId));
        break;
      default:
        _log('忽略入站类型($deviceId): ${env.type}');
    }
  }

  /// 取某 key 当前连接的缩略图配对状态机（无连接/已断开 → null）。
  ThumbPairing? _thumbsFor(String deviceId) => _subs[deviceId]?.thumbs;

  /// 主时钟：回应 player 的 time_sync（§8.1 / §14.3）。
  void _answerTimeSync(String deviceId, Envelope req) {
    final payload = clock.ackPayload(
      req.payload,
      reqMsgId: req.msgId,
      recvMs: _now(),
    );
    _sendTo(deviceId, 'time_sync_ack', to: 'player:$deviceId', payload: payload);
  }

  void _mergeStatus(DeviceStatus status) {
    aggregator.mergeStatus(status, seenAt: _now());
    handshake.cancelForTargets({status.deviceId}, keepGroup:
        status.online && status.runtimeMode == RuntimeMode.visual ? status.groupId : null);
  }

  void _acceptReady(String deviceId, Map<String, dynamic> payload) {
    // Both players echo prepare_id. A sync_session_id echo is equivalent,
    // but no supplied field may contradict this particular generation.
    final id = payload['prepare_id'] ?? payload['sync_session_id'];
    if (id is! String || id.isEmpty) return;
    final session = handshake.session(id);
    if (session == null || !session.targets.contains(deviceId)) return;
    final expected = {
      'prepare_id': id,
      'sync_session_id': id,
      'playlist_id': session.playlistId,
      'group_id': session.groupId,
      'push_id': session.pushId,
    };
    for (final field in expected.entries) {
      if (payload.containsKey(field.key) && payload[field.key] != field.value) return;
    }
    handshake.onReady(deviceId: deviceId, prepareId: id,
        ready: !payload.containsKey('ready') || payload['ready'] == true);
  }

  void _onPlayAtReady(Set<String> targets, Map<String, dynamic> payload) {
    for (final id in targets) {
      _sendTo(id, 'play_at', to: 'player:$id', payload: payload);
    }
  }

  // ---- 出站（客户端侧扇出，§14.3 路由）----

  Set<String> resolveTargets(String to, {bool visualOnly = false}) {
    final devices = aggregator.snapshot(serverTime: clock.serverTime()).devices;
    final connected = connectedIds;
    // GroupExpander resolves player:<id> directly from connected, so apply
    // the visual filter there as well as to group enumeration.
    if (visualOnly) {
      connected.retainAll(devices.where((d) => d.online &&
          d.runtimeMode == RuntimeMode.visual).map((d) => d.deviceId));
    }
    return GroupExpander.expand(to, devices: devices.where((d) => d.online),
        connected: connected).toSet();
  }

  /// 把一条命令按 `to` 地址在客户端侧扇出（group→逐成员；player→单条；all→全体）。
  /// payload 由调用方按 §6/§9 构造（与 broker 模式同一套 [Commands]）。
  /// 返回成功写入活连接的精确设备集合；不是设备执行 ACK。
  Set<String> sendTargets(String type,
      {required String to, Map<String, dynamic> payload = const {}}) {
    if (const {'configure_device', 'transport_configure', 'rotate_device_key'}
        .contains(type)) {
      final id = payload['device_id'];
      if (id is! String || id.isEmpty || to != 'player:$id') {
        throw ArgumentError('设备配置必须使用与 payload 一致的单播目标');
      }
    }
    if (_handleLocalGroupCommand(type, payload)) return const {'broker'};
    final targets = resolveTargets(to);
    if (targets.isEmpty) {
      final devices = aggregator.snapshot(serverTime: clock.serverTime()).devices;
      _log('send($type) 无目标（to=$to, connected=${connectedIds.toList()}, '
          'devices=${devices.map((d) => "${d.deviceId}@grp=\"${d.groupId}\"").toList()}）');
      return const {};
    }
    final delivered = <String>{};
    try {
      for (final id in targets) {
        if (_sendTo(id, type, to: 'player:$id', payload: payload)) delivered.add(id);
      }
    } finally {
      // A later write failure must not re-arm a player already stopped or replaced.
      if (type == 'stop' || (type == 'playlist' && payload['mode'] != 'append')) {
        cancelSyncForTargets(delivered);
      }
    }
    // 扇出结果汇总:delivered 是「写入活连接」的目标数,不是设备执行 ACK。若
    // delivered<targets,说明部分目标连接已断 —— 和「推送成功但黑屏」是两回事,日志里区分开。
    _log('send($type) 扇出 delivered=${delivered.length}/${targets.length} '
        '${_payloadDigest(type, payload)}');
    return delivered;
  }

  int send(String type, {required String to, Map<String, dynamic> payload = const {}}) =>
      sendTargets(type, to: to, payload: payload).length;

  bool _handleLocalGroupCommand(String type, Map<String, dynamic> payload) {
    switch (type) {
      case 'create_group':
        final groupId = _asStr(payload['group_id']).trim();
        if (groupId.isEmpty) return true;
        aggregator.createGroup(
          groupId,
          name: payload['name'] as String?,
          sync: payload['sync'] is bool ? payload['sync'] as bool : null,
        );
        _emitWall();
        _log('p2p 本地新建分组 $groupId');
        return true;
      case 'update_group':
        final groupId = _asStr(payload['group_id']).trim();
        if (groupId.isEmpty) return true;
        aggregator.updateGroup(
          groupId,
          name: payload['name'] as String?,
          sync: payload['sync'] is bool ? payload['sync'] as bool : null,
        );
        _emitWall();
        _log('p2p 本地更新分组 $groupId');
        return true;
      case 'delete_group':
        final groupId = _asStr(payload['group_id']).trim();
        if (groupId.isEmpty) return true;
        deleteGroup(groupId,
            reassignTo: _asStr(payload['reassign_to'], 'default'))
            .catchError((Object e) { _log('删除分组失败: $e'); });
        return true;
      default:
        return false;
    }
  }

  /// v1 assign_group has no correlated ACK. A later status on the exact live
  /// member link is the readback; no optimistic local group rewrite is allowed.
  Future<void> deleteGroup(String groupId, {String reassignTo = 'default'}) {
    if (groupId.isEmpty || groupId == 'default' || reassignTo.isEmpty ||
        reassignTo == groupId) {
      return Future.error(ArgumentError('不能删除默认组或迁移到原组'));
    }
    final existing = _groupDeletions[groupId];
    if (existing != null) return existing.done.future;
    final members = aggregator.snapshot(serverTime: clock.serverTime()).devices
        .where((d) => d.groupId == groupId).toList();
    if (members.any((d) => !d.online || !connectedIds.contains(d.deviceId))) {
      return Future.error(StateError('分组有离线/未验证成员，不能确认删除'));
    }
    if (members.isEmpty) {
      aggregator.deleteGroup(groupId, reassignTo: reassignTo);
      _emitWall();
      return Future.value();
    }
    // Keep metadata visible until EVERY member's authoritative status moves.
    aggregator.createGroup(groupId);
    final pending = _GroupDeletion(reassignTo,
        {for (final d in members) d.deviceId: _links[d.deviceId]!});
    _groupDeletions[groupId] = pending;
    pending.timer = Timer(const Duration(seconds: 8), () {
      _groupDeletions.remove(groupId);
      pending.done.completeError(StateError('成员分组回读超时：${pending.links.keys.join(", ")}；原分组保留'));
    });
    try {
      for (final d in members) {
        if (!_sendTo(d.deviceId, 'assign_group', to: 'player:${d.deviceId}',
            payload: Commands.assignGroup(deviceId: d.deviceId, groupId: reassignTo))) {
          throw StateError('成员 ${d.deviceId} 未投递，原分组保留');
        }
      }
    } catch (e, stack) {
      pending.timer?.cancel();
      _groupDeletions.remove(groupId);
      pending.done.completeError(e, stack);
    }
    return pending.done.future;
  }

  void _confirmGroupDeletion(String id, Object? group, WsLink link) {
    for (final entry in _groupDeletions.entries.toList()) {
      final pending = entry.value;
      if (!identical(pending.links[id], link) || group != pending.target) continue;
      pending.links.remove(id);
      if (pending.links.isNotEmpty) continue;
      final remaining = aggregator.snapshot(serverTime: clock.serverTime()).devices
          .any((d) => d.groupId == entry.key);
      pending.timer?.cancel();
      _groupDeletions.remove(entry.key);
      if (remaining) {
        pending.done.completeError(StateError('分组成员已变化，原分组保留'));
      } else {
        aggregator.deleteGroup(entry.key, reassignTo: pending.target);
        pending.done.complete();
      }
    }
  }

  /// 一台直连的定向发送（已连接才发）。
  bool _sendTo(String deviceId, String type,
      {required String to, Map<String, dynamic> payload = const {}, String? msgId}) {
    final link = _links[deviceId];
    if (link == null) {
      _log('sendTo($deviceId,$type) 丢弃：未连接');
      return false;
    }
    final env = codec.build(type: type, to: to, payload: payload, msgId: msgId);
    // 诊断:成功写入活连接时记一条,带 msgId + payload 摘要。过去只在「未连接/无目标」
    // 失败分支记日志,推送成功但播放黑屏时控制端日志一片空白 —— 无法比对「控制端以为
    // 发了什么」vs「播放端实际收到/播了什么」。这里把出站内容落到可复制的 logLines。
    _log('sendTo($deviceId,$type) → msgId=${env.msgId} ${_payloadDigest(type, payload)}');
    link.sendText(env.toJson());
    return true;
  }

  /// 出站 payload 的紧凑摘要,只提取和「推了什么内容」相关的字段,避免整包刷屏。
  /// playlist/play 类命令最关键:播放黑屏时要能一眼看出推的是哪个 playlist、几个 item、
  /// 起播 index —— 这些正是和播放端 player.log 对账的锚点。
  String _payloadDigest(String type, Map<String, dynamic> payload) {
    if (payload.isEmpty) return '(no payload)';
    final parts = <String>[];
    for (final key in const [
      'playlist_id', 'prepare_id', 'start_index', 'seek_ms', 'index', 'group_id'
    ]) {
      final v = payload[key];
      if (v != null) parts.add('$key=$v');
    }
    final items = payload['items'];
    if (items is List) parts.add('items=${items.length}');
    return parts.isEmpty ? '(payload keys=${payload.keys.toList()})' : parts.join(' ');
  }

  /// 编排一次同步起播（§9，p2p 本地版）：
  ///  1. 自分配 prepare_id，向组内目标 fan `prepare`；
  ///  2. [HandshakeOrchestrator] 收齐 `ready`（或 readyTimeoutMs 超时）；
  ///  3. 算 play_at = controllerNow + bufferMs，发给（收齐:全部 / 超时:已就绪）。
  ///
  /// 返回本次会话的 prepare_id。
  ///
  /// [readyTimeoutMsOverride] 供 §21 预缓存栅栏用:传入长超时(如 120s),让各被控端
  /// 有时间下载+校验完成再回 ready,而非用默认 2s 短超时。缺省沿用构造时的短超时。
  String startSync({
    required String playlistId,
    required String groupId,
    int startIndex = 0,
    int seekMs = 0,
    int? readyTimeoutMsOverride,
    bool prefetchBarrier = false,
    int barrierTimeoutMs = 120000,
    String? deviceId,
    String pushId = '',
  }) {
    final prepareId = uuid4();
    final devices =
        aggregator.snapshot(serverTime: clock.serverTime()).devices;
    // §9.4b 单台推送:targets 锁到这一台(仍要求它已直连),不走 group 展开,
    // 单设备目标只允许精确命中这一台，无法命中时返回零投递。
    final targets = resolveTargets(deviceId == null ? 'group:$groupId' : 'player:$deviceId',
        visualOnly: true);
    // §诊断:targets 为空是"点了推送盒子没反应"的头号原因。把决定 targets 的三个
    // 值原样打出来,一眼看出到底是 groupId 对不上、还是 connected 不含它。
    _log('startSync gid="$groupId" '
        'connected=${connectedIds.toList()} '
        'devices=${devices.map((d) => "${d.deviceId}@grp=\"${d.groupId}\"").toList()} '
        '→ targets=${targets.toList()}');
    if (targets.isEmpty) {
      throw StateError('没有可同步起播的已连接设备（组: $groupId）');
    }
    handshake.begin(
      prepareId: prepareId,
      groupId: groupId,
      playlistId: playlistId,
      pushId: pushId,
      targets: targets,
      startIndex: startIndex,
      seekMs: seekMs,
      bufferMs: _bufferMs,
      readyTimeoutMs: readyTimeoutMsOverride ?? _readyTimeoutMs,
    );
    final payload = Commands.prepare(
      playlistId: playlistId,
      groupId: groupId,
      startIndex: startIndex,
      seekMs: seekMs,
      prepareId: prepareId,
      pushId: pushId,
      prefetch: prefetchBarrier,
      barrierTimeoutMs: prefetchBarrier ? barrierTimeoutMs : null,
    );
    for (final id in targets) {
      _sendTo(id, 'prepare', to: 'player:$id', payload: payload, msgId: prepareId);
    }
    _log('p2p prepare $prepareId → ${targets.length} 台');
    return prepareId;
  }

  void cancelSyncForTargets(Set<String> targets) => handshake.cancelForTargets(targets);

  void _emitWall() {
    onWall?.call(aggregator.snapshot(serverTime: clock.serverTime()));
  }

  void _emitPeers() => onPeers?.call(connectedCount);

  void _emitPeerState(String deviceId, PeerLinkState state, String? reason) =>
      onPeerState?.call(deviceId, state, reason);

  void _log(String line) => onLog?.call(line);

  void dispose() {
    _disposed = true;
    for (final deletion in _groupDeletions.values) {
      deletion.timer?.cancel();
      if (!deletion.done.isCompleted) {
        deletion.done.completeError(StateError('控制端已关闭，删除分组未确认'));
      }
    }
    _groupDeletions.clear();
    _upgraded.clear();
    _verified.clear();
    for (final t in _reconnectTimers.values) {
      t.cancel();
    }
    _reconnectTimers.clear();
    _reconnectBackoff.clear();
    _handshakeFailures.clear();
    for (final s in _subs.values) {
      s.cancel();
    }
    _subs.clear();
    for (final l in _links.values) {
      l.close();
    }
    _links.clear();
    handshake.dispose();
  }

  static String _asStr(Object? v, [String def = '']) =>
      v is String && v.isNotEmpty ? v : def;

  /// 回帧缺省 device_id 时回落到连接归一后的 [deviceId](与 diagnostic/log 回帧
  /// 一致),这样归约器的 request_id+device_id 键在 P2P 直连下也能正确匹配。
  static Map<String, dynamic> _withDevice(
      Map<String, dynamic> payload, String deviceId) {
    if (_asStr(payload['device_id']).isNotEmpty) return payload;
    return {...payload, 'device_id': deviceId};
  }
}

/// 一条 p2p 直连的订阅集合：文本帧 + 二进制帧（缩略图）两条订阅，加上该连接的
/// 缩略图两帧配对状态机 [ThumbPairing]。随 link 一起建立/迁移（身份归一）/关闭。
class _GroupDeletion {
  _GroupDeletion(this.target, this.links);
  final String target;
  final Map<String, WsLink> links;
  final Completer<void> done = Completer<void>();
  Timer? timer;
}

class _PeerSubs {
  _PeerSubs({required this.link, required this.text, required this.binary, required this.thumbs});

  final WsLink link;
  final StreamSubscription<String> text;
  final StreamSubscription<Uint8List> binary;
  final ThumbPairing thumbs;

  void cancel() {
    text.cancel();
    binary.cancel();
    thumbs.reset();
  }
}


