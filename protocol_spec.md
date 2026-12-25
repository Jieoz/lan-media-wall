# LAN Media Wall — 通信协议规范 (Protocol Spec) v1.19.17

> 这是 broker / Windows 被控端 / Android 被控端 / Flutter 遥控端 **共同遵守的合同**。
> 任何一端都不得擅自更改字段名或语义。兼容扩展可以新增 `type` 或在 `payload` 里加可选字段。
>
> 线协议主版本仍为 envelope 字段 `v:1`。本文档版本跟随产品 release；只有破坏兼容性的变更才提升 envelope `v`。

---

## 0. 角色与拓扑

```
  遥控端(controller, Flutter)
        │  WSS/WS  (Broker 模式)
        ▼
  ┌─────────────┐   WSS/WS    ┌──────────────────────┐
  │   broker    │ ◄────────► │ 被控端 player (N≈30) │
  │ (群晖 Docker)│            │ Windows10 / Android   │
  └─────────────┘            └──────────────────────┘
```

- **Broker 模式**：遥控端和被控端分别连接 Broker，由它维护设备注册表、分组、节目单下发、状态汇总、时钟基准和命令转发。Broker 可以独立运行，也可以由 Windows 播放端兼任。
- **P2P 模式**：遥控端直接连接各播放端的 WebSocket 服务，由遥控端协调起播（§14、§21.3）。发现记录不等于已建立控制连接。
- **controller(遥控端)**：发命令、看设备墙。可多个同时在线。
- **player(被控端)**：执行播放，周期上报状态。Windows(Python+mpv) 与 Android(Kotlin+Media3) 行为一致，仅内核不同。

---

## 1. 传输与连接

- 传输：WebSocket。默认端口 **broker 监听 `8770`**(WS) / `8771`(WSS，证书存在时启用)。
- UDP 发现端口：**`8772`**(见 §7)。
- 文本帧承载 JSON(UTF-8)。二进制帧仅用于缩略图(见 §6.4)。
- 心跳：传输层每 20s 一个 WS ping;应用层状态包见 §5。
- 重连:断线后指数退避重连(1s,2s,4s … 上限 30s),重连后必须重新 `hello` + 重新时钟握手。

---

## 2. 消息信封 (envelope)

**所有** JSON 消息统一外层结构：

```json
{
  "v": 1,
  "type": "<message_type>",
  "msg_id": "<uuid4>",
  "ts": 1750000000000,
  "from": "controller:<id> | player:<device_id> | broker",
  "to":   "broker | player:<device_id> | group:<group_id> | all",
  "sig":  "<hmac_sha256_hex>",
  "payload": { ... }
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `v` | int | 协议版本，当前 `1` |
| `type` | string | 消息类型，见 §4–§7 |
| `msg_id` | string | uuid4，去重 + ack 关联用 |
| `ts` | int | 发送方**本地** epoch 毫秒(注意：用于鉴权时效，不用于同步) |
| `from`/`to` | string | 路由地址 |
| `sig` | string | HMAC-SHA256 签名，见 §3 |
| `payload` | object | 消息体 |

---

## 3. 鉴权与防重放 (HMAC)

- 全系统共享一个**预置密钥** `PSK`(部署时配置，32+ 字节随机串)。
- 签名对象 = `f"{v}|{type}|{msg_id}|{ts}|{from}|{to}|{canonical_json(payload)}"`，
  其中 `canonical_json` = `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`。
- `sig = HMAC_SHA256(PSK, 上述字符串).hexdigest()`。
- 接收方校验：
  1. 重算 `sig` 比对，不符直接丢弃。
  2. `abs(now - ts) > 30000ms` → 丢弃(防重放，依赖各端时钟大致同步;首次连接放宽到 120s)。
  3. `msg_id` 在最近 5 分钟内见过 → 丢弃(LRU 去重缓存)。
- 鉴权失败的连接，broker 累计 5 次后断开并冷却 60s。

> 注：WSS 可选叠加。即使无 WSS，HMAC 也保证控制指令不可伪造、不可重放。

---

## 4. 接入与注册

### 4.1 `hello` (player→broker / controller→broker)
被控端 / 遥控端上线第一帧。
```json
// player
{"type":"hello","payload":{
  "role":"player","device_id":"win-lobby-01","device_name":"大厅左屏",
  "platform":"windows|android","app_version":"1.0.0",
  "ip":"192.168.1.50","screen":{"w":1920,"h":1080},
  "capabilities":["video","image","audio","thumbnail"],
  "group_id":"lobby"   // 上次持久化的分组，broker 以注册表为准可覆盖
}}
// controller
{"type":"hello","payload":{"role":"controller","controller_id":"phone-jay","app_version":"1.0.0"}}
```

### 4.2 `welcome` (broker→对端)
```json
{"type":"welcome","payload":{
  "assigned":true,
  "server_time":1750000000000,   // broker 主时钟，见 §8
  "snapshot": { /* controller 收到：完整设备墙快照，见 §5.2 */ }
}}
```

**[v1.1] `welcome` 补充字段：**
- `v`(int)：broker 实现的协议版本，端侧据此判断兼容。
- `group_id`(string，仅发给 player)：broker 注册表**权威**分配的分组(§4.1 说 broker 可覆盖 player 上报的 group_id)。player 收到后以此为准。
- `controllers_online`(int，仅发给 player)：当前在线 controller 数。player 据此决定是否采集/上报缩略图(§6.4 的门控信号)。broker 在该数值变化时应主动补发一帧 `welcome` 或 `controller_presence`(见下)。
- `assigned`(bool)语义明确：对 player 表示"broker 是否已接纳并完成注册";`assigned:false` 仅作软错误，player 继续播放但应稍后重发 hello。对 controller 无强制语义。

### 4.3 `controller_presence` (broker→player) **[v1.1 新增]**
broker 在 controller 上线/全部离线导致 `controllers_online` 变化时，主动推给各 player：
```json
{"type":"controller_presence","payload":{"controllers_online":1,"present":true}}
```
player 据此精确门控缩略图采集(§6.4)，无需轮询。`thumbnail.always_collect=true` 的设备忽略此门控、始终采集。

---

## 5. 状态上报与汇总

### 5.1 `status` (player→broker，每 1–2s 一次)
```json
{"type":"status","payload":{
  "device_id":"win-lobby-01",
  "online":true,
  "group_id":"lobby",
  "state":"playing|paused|idle|buffering|downloading",
  "current": {"item_id":"a1","name":"promo.mp4","position_ms":12000,"duration_ms":60000},
  "playlist_id":"pl-lobby-1",
  "volume":80,            // 0–100
  "muted":false,
  "audio_master":true,    // 该机是否为本组出声端，见 §9.3
  "cache":{"a1":"ready","b2":"downloading:45%"},
  "clock_offset_ms": -12, // 本机相对 broker 主时钟的偏移(见 §8)
  "cpu":18,"errors":[]
}}
```
> broker 把各 player 的 `status` 合并进设备墙快照，按 §5.2 推给所有 controller(聚合后 ~1s 一次，避免风暴)。

**[v1.1] `wall.devices[]` 字段集明确**：每个 device 条目 = §5.1 `status` 的**完整最后一帧** + 以下身份/存活字段:`device_name`、`group_id`、`last_ip`、`online`(bool)、`last_seen`(epoch ms)。controller 对未知/缺失字段必须**防御式**处理(忽略而非崩溃)，以兼容未来新增字段。

### 5.2 `wall` (broker→controller，设备墙快照)
```json
{"type":"wall","payload":{
  "server_time":1750000000000,
  "groups":[
    {"group_id":"lobby","name":"大厅","sync":true,
     "playlist_id":"pl-lobby-1",
     "members":["win-lobby-01","and-lobby-02"]}
  ],
  "devices":[ { /* 同 5.1 的 status 字段子集 + last_seen */ } ]
}}
```

---

## 6. 媒体与缓存

### 6.0 媒体推送进度语义 (media-push progress, [v1.15])

进度**不是独立的线协议帧**：它搭载在每台 player 的 `status.cache = {item_id: 值}` 上，
值形如 `"pending" | "downloading:NN%" | "verifying" | "retrying" | "ready" | "error[:原因]"`。`retrying` = 有界传输/429/503 退避中(Android + Windows)。
P2P 与 broker 两条链路都最终汇入 controller 的同一状态机(`MediaProgressMachine`),因此进度
消费/UI 与传输无关。该状态机强制以下**真实性不变量**:

- **单调 0..100**:同一 job(generation)内百分比只增不减;NaN/负数/越界一律夹到 0..100。
- **finalize 前永不 100**:`downloading`/`verifying` 一律封顶 **99**;只有 player 完成 sha256 校验 +
  原子落盘后回的 `ready` 才是 **100**。两端生产者(Android/Windows)也在源头把 `downloading` 的
  最后一块从 100 夹到 99——100 只随 `ready` 出现,controller 因此**绝不会在完成 ACK 前看到 100**。
- **按 job 复位**:每次 replace 推送为一个新 job,controller 递增该设备的 generation,状态机据此把
  相关 item 的进度重置为 0/pending。
- **新 job 陈旧 ready 屏障**:递增 generation 后,下一帧墙快照可能仍带**推送前**的旧 `ready`。状态机
  为「上一代已 ready/近终态」的 item 设 stale-guard。每次非空 `replace` 都生成不可复用的 `push_id`,
  player 采纳命令后在 `status.push_id` 原样回显；只有匹配本 job 的 `push_id`,或收到真正重新下载的
  `downloading:<100`,才释放屏障。`playlist_id` 可被同 ID 重推复用,不能作为采纳证明。这样可避免
  「新任务还没开始就先显示 100」。
- **预期条目隔离**:显式 push job 只聚合本次命令的 item 集合；player 上报的整机历史 cache inventory
  中无关的旧 ready/error 条目不会加入本次均值、完成数或错误数。
- **陈旧/乱序丢弃**:generation 早于当前记录的帧直接丢弃;同代内会导致回退的乱序帧忽略(保留已见最大值)。
- **失败/掉线不伪装成功**:设备中途 `error` 或 `online=false` 时,其在途 item 冻结为 interrupted(失败)
  终态,UI 呈现为失败而非停在高百分比的活动条。空 replace(清空)取消并丢弃该设备的进度记录。

**已记录的真实局限**:`status.cache` 线协议**不携带 per-item generation**,player 也不回显 job 令牌。
generation 由 controller 侧按推送 job 分配,状态机据此在**本地**复位/取代旧代并丢弃更早代的帧;它无法
区分被 player 合并成同一 cache 条目的两次 job。更新频率受 player 状态/墙快照节流(聚合后约 1s 一帧)约束,
不做逐 item 增量的额外节流(墙快照对象每帧都因 state/last_seen 等变化而必须发布,再加进度节流栅栏无意义)。

### 6.1 媒体单元 (media item)
```json
{"item_id":"a1","type":"video|image","name":"promo.mp4",
 "url":"http://nas.local/media/promo.mp4",   // WebDAV 或 HTTP GET，避开 SMB
 "size":10485760,"sha256":"…",               // 完整性校验
 "duration_ms":60000,   // image 必填(轮播停留时长);video 可选
 "loop":false}
```

### 6.2 `cache_prefetch` (controller→broker→group/player)
```json
{"type":"cache_prefetch","payload":{"items":[ {/*media item*/} ]}}
```
被控端后台**断点续传**下载到本地缓存目录，下载完按 `sha256` 校验，结果反映在 `status.cache`。

**传输层重试(v1.19.13)**:HTTP `429/503` **与** 瞬时传输失败(`ConnectException` /
`ConnectionError` / 读到一半断流 / 声明了 `Content-Length` 却短读)共用同一套有界
退避预算(默认最多 5 次,指数 + jitter,尊重 `Retry-After`)。预算内保留 `.part` 并
用 `Range: bytes=N-` 续传,`status.cache` 投影为 `retrying`;预算耗尽才终态
`error:<真实异常名|http-N|truncated>`。真正的内容错误(长度足够但 sha256 不匹配)仍
**立即**终态 `error:sha256-mismatch` 并删除 `.part` —— 这是 B2 黑屏根因守卫,不因
传输重试而放宽。

### 6.3 `playlist` (controller→broker→group)

Player `status` includes `active_playlist` using this same structured playlist
shape. It is the device's current ordered list and is distinct from the `cache`
inventory map. Controllers may edit and unicast the revised playlist back to a
device; removing a playlist item does not delete its cached media file.
```json
{"type":"playlist","payload":{
  "playlist_id":"pl-lobby-1",
  "group_id":"lobby",
  "sync":true,                 // true=组内同步同一内容; false=各自独立(每台一组时即“各播各的”)
  "push_id":"e3b0c442…",       // §6.3b 每次非空 replace 生成的不可复用推送身份;player 采纳后在 status.push_id 原样回显。playlist_id 可复用,不能作采纳证明
  "loop":true,                 // §6.3b 兼容投影,= (loop_mode != "none"); 老 player 靠它决定是否循环
  "loop_mode":"all",           // §6.3b 规范字段 "none"|"all"|"one"; 存在且合法时始终优先,缺省/未知回退按 loop 折叠(true→all, false→none)
  "mode":"replace",            // §6.3a replace(默认)=整列替换并从头播; append=按 item_id 去重合并到当前有序列表尾部,保留当前播放位置。缺省/未知一律按 replace(向后兼容:老遥控端不带 mode)
  "items":[ {/*media item*/}, … ]   // 长度 1 即“单文件”;>1 即“轮播”
}}
```

#### 6.3a replace vs append(有序 active_playlist 与 cache inventory 的分离)

被控端把**有序 active_playlist**(实际播放的序列 + 当前位置 `current_index`)与
**cache inventory**(磁盘上已下载的文件集,`status.cache` 的按 item_id map)视为两个
独立概念。历史缺陷:每帧 `playlist` 都整列替换且 index 归零,单条推送会把序列坍缩到最后
一条,prev/next 都停在同一项。修正:

- `mode:"replace"`(默认,字节级等价旧行为):替换整列,从头(index 0)播。
- `mode:"append"`:按 `item_id` 去重合并到当前序列尾部(同 id 原地更新、不新增行),
  保留 `current_index` 指向的同一 item;被控端保留其现有 `playlist_id` 身份,合并后的序列
  按该身份持久化,重启后恢复顺序与索引(§11)。

`status` 额外上报(additive,老遥控端忽略未知字段):`current_index`(在有序
active_playlist 中的当前位置)、`playlist_count`(序列长度)。

#### 6.3b `push_id` 采纳身份 + `loop_mode` 三态循环 [v1.15]

两个 additive 字段,老端忽略未知字段即退化为旧行为。

**`push_id`(推送采纳身份)** —— 每次非空 `replace` 推送,发送端生成一个**不可复用**的
`push_id`(随机/内容无关),随 `playlist`、`prepare`、`play_at` 帧一起下发。语义:

- player **采纳**该命令后,在 `status.push_id` 原样回显,作为唯一的采纳 ACK;
- player 端 `prepare`/`play_at` 硬校验:`push_id` 缺失 → **整帧丢弃**;
  `push_id` 与当前 job 暂不符(常见:controller 同 tick 先发 prepare 后发 playlist)
  → **停放(park)**,等匹配的 `playlist` 采纳后再执行,不得静默永久丢弃;
  与当前 job 永久不符的旧代 `play_at` 仍丢弃,避免旧代/重复帧驱动新任务;
- controller 端进度状态机(§6.0)只有收到匹配的 `push_id` 回显、或看到真正重新下载的
  `downloading:<100`(仅限**完全不带** `push_id` 的老 player 兜底),才释放「新 job 陈旧
  ready 屏障」;
- `playlist_id` 可被同 ID 重推复用,因此**不能**作为采纳证明——采纳只认 `push_id`。

**`loop_mode`(三态循环)** —— 规范字段,取值 `"none" | "all" | "one"`:

- `none`:播完停/保持在末帧;显式 prev/next 在两端 clamp。
- `all`:播完与 prev/next 都在整列范围内**回绕**。
- `one`:当前项播完**无缝重复**;显式 prev/next 仍可导航(带回绕)。

兼容窗口内发送端**同时**发 `loop_mode`(规范)与 `loop = (loop_mode != "none")`(兼容投影)。
单一折叠点(三端一致):`loop_mode` 存在且合法时始终优先;缺失/未知字符串则回退按老布尔
`loop` 折叠(`true→all`,`false`/缺省`→none`)。未升级的老 player 只认 `loop`,故 `one`
在老端**收窄为 `all`**——是无害放宽,绝不比现状更差。

#### 6.3c 独立音乐列表与顶层运行模式 [v1.18.8]

Player 顶层运行状态固定为 `visual | music | standby`。`visual` 继续使用上述
`playlist`、组同步及 Broker 权威时间线；`music` 仅供单设备音乐终端，使用独立
`music_playlist`，不参与 `play_at` 或视觉墙同步；`standby` 停止输出与旧调度，
但不清除 transport、心跳、OTA、缓存、两套列表及恢复前态。

Player 在 `hello.capabilities` 广告 `runtime_modes_v1`、`music_shuffle_v1`，以及
(v1.19.7 起)`music_transport_v1`——见 §6.3c-1。Controller
只向具备对应能力的设备开放操作，并必须等待下列 Player result；命令送达或 Broker
路由成功不能显示为模式切换成功。

```json
{"type":"music_playlist","payload":{
  "request_id":"music-42","device_id":"and-lobby-02",
  "playlist_id":"music-and-lobby-02","revision":7,
  "shuffle":true,
  "items":[{"item_id":"m1","type":"audio","name":"song.mp3",
             "url":"https://…","sha256":"…","size":12345}]
}}
{"type":"music_playlist_result","payload":{
  "request_id":"music-42","device_id":"and-lobby-02","ok":true,
  "playlist_id":"music-and-lobby-02","revision":7,"error":""
}}
```

`music_playlist` 仅允许精确单设备目标和 `type:"audio"` 条目。`revision` 小于已持久化
revision 时 Player 返回 `ok:false,error:"stale_revision"`；相同 revision 且内容相同
为幂等成功，内容冲突返回 `revision_conflict`。空列表是合法整列替换并安全停止音乐。
视觉列表的更改不得停止当前音乐，缓存引用保护必须同时覆盖 visual 与 music 两套列表。

music 连播采用 shuffle-bag：每轮每首一次、新轮重洗、跨轮避免首尾立即重复；单曲连续
循环。列表替换、模式切换和重启安全重建/恢复 shuffle 状态。坏文件跳过并上报；空列表或
全坏列表停止忙循环，状态标明原因，不能无限快速重试。

##### 6.3c-1 播放顺序开关与音乐 transport [v1.19.7]

`music_playlist.payload` 新增可选布尔 `shuffle`：`true`(缺省)= 上述 shuffle-bag 随机；
`false` = 严格按 `items` 顺序播放，播完末首回到首首。**缺省即旧行为**，故老 Controller
不带该字段时语义不变。顺序开关是列表状态的一部分、随列表一起下发并持久化——不设独立
`set_music_shuffle` 命令，保证同一状态只有一个权威写入口和一条 revision 护栏。

仅 `shuffle` 变化(items 内容不变)时 Player **不得**打断当前曲目，只切换"下一首"的选法；
items 内容变化才重建队列。重启后必须从持久化列表恢复该开关，不得静默回退随机。

`music` 模式下 `next` / `prev` 作用于音乐队列(此前未定义，Android 静默吞命令、Windows
忽略方向，两端不一致)：

- `next`：随机模式下从 shuffle-bag 抽下一首；顺序模式下取列表下一首(末首回绕)。
- `prev`：走**有界播放历史栈**(上限 32 首)回到上一首实际播过的曲目——不是"再随机抽
  一首"。历史为空时：顺序模式取列表上一首；随机模式保持当前曲目(随机没有"上一首"这个
  well-defined 概念，重抽会让按钮显得是坏的)。历史中已不在当前列表的条目直接丢弃。

两端行为必须一致。Player 在 `hello.capabilities` 广告 `music_transport_v1` 表示同时具备
"可关闭随机"与"音乐模式 next/prev"；`music_shuffle_v1` 仅表示旧的内部随机播放，语义已被
本节扩展，故必须用新能力位区分。Controller 对未广告 `music_transport_v1` 的设备应禁用
相关入口，而不是发出命令后无反应。`status` 增补 `music_shuffle`(布尔)与
`music_history_depth`(整数)以便控制端回显真实播放端状态。

```json
{"type":"set_runtime_mode","payload":{
  "request_id":"mode-9","device_id":"and-lobby-02","mode":"standby"
}}
{"type":"restore_runtime_mode","payload":{
  "request_id":"restore-10","device_id":"and-lobby-02"
}}
{"type":"runtime_mode_result","payload":{
  "request_id":"mode-9","device_id":"and-lobby-02","ok":true,
  "runtime_mode":"standby","previous_active_mode":"music","error":""
}}
```

模式切换是 generation 边界：每次有效切换使 generation 递增并取消旧 prepare、completion、
图片 dwell、`play_at` 和同步边界任务；任何迟到回调发现 generation 或当前模式不匹配必须退出。
`standby` 重启后仍保持 standby；`restore_runtime_mode` 默认恢复持久化的
`previous_active_mode`，重复调用必须幂等。Controller 的 group/all 操作须为每台设备保留并
展示独立结果，包括离线、能力缺失、超时和 Player 拒绝。

`status` additive 字段为：`runtime_mode`、`previous_active_mode`、`mode_generation`、
`music_playlist_id`、`music_playlist_revision`、`music_playlist_size`、
`music_current_item_id`、`music_play_count`、`music_failed_item_ids`、
`music_shuffle_cycle`，以及 (v1.19.7 起) `music_shuffle` 与 `music_history_depth`
(见 §6.3c-1)。支持 `music_playlist_snapshot_v1` 的 Player 还必须返回
`active_music_playlist`（`playlist_id`,`revision`,`items[]`）供 Controller 重启后完整回读；
旧 Player 只给出非零 `music_playlist_count` 时，Controller 不得以空草稿覆盖设备清单。
`standby` 时 `current` 必须为 null；music 时 `current` 指向当前音频。

### 6.4 缩略图 (player→broker→controller，设备墙预览)
- player 对当前图片或视频生成受限尺寸 JPEG；提取失败最多重试三次，避免无限打开解码器。
- 先发 JSON `thumb_meta`（`device_id`,`item_id`,`runtime_mode`,`mode_generation`,
  `session_id`,`seq`,`bytes`,`mime`），紧跟一个**二进制帧**承载 JPEG。Broker 必须在同一
  发送锁内原子转发两帧并以已认证连接身份覆盖 `device_id`；Controller 必须严格校验
  身份、项目、模式、generation/session、序列和字节长度，模式/项目变化时清除旧预览。
- 带宽控制：仅当至少一个 controller 在线时才采集/上报。

---

## 7. 设备发现 (UDP 广播，同网段)

- 被控端后台监听 UDP `8772`。
- 遥控端(或 broker)广播 `discover` 包(UDP 广播地址)，被控端单播回 `announce`：
```json
// announce (UDP, 同样带 §3 的 sig 字段以防伪造)
{"v":1,"type":"announce","payload":{
  "device_id":"win-lobby-01","device_name":"大厅左屏",
  "ip":"192.168.1.50","broker_hint":"192.168.1.10:8770"}}
```
- 用途：自动刷新设备列表、回填 IP。**控制仍走 broker WS**;UDP 仅做发现/兜底。
- 遥控端持久化“上次成功设备清单(IP+名)”，重启先按缓存直连发现，连不上再广播。

---

## 8. 时钟同步 (同步播放的命门)

**不依赖系统 NTP。** 复用 WS 长连接做 SNTP 式握手：

### 8.1 `time_sync` 往返 (player↔broker，连接后 + 每 30s)
```json
// player→broker
{"type":"time_sync","payload":{"t1": <player_send_ms>}}
// broker→player (回包带 broker 收发时刻)
{"type":"time_sync_ack","payload":{"t1":<echo>,"t2":<broker_recv_ms>,"t3":<broker_send_ms>,"req_msg_id":"<echo player msg_id>"}}
```
- **[v1.1]** broker 在 `time_sync_ack.payload` 里回 `req_msg_id`(原 time_sync 的 `msg_id`)，player 优先用它关联请求，避免同毫秒 `t1` 撞车;无 `req_msg_id` 时回退用 `t1`(向后兼容)。
- player 收到时记 `t4`。按 NTP 公式：
  - `offset = ((t2 - t1) + (t3 - t4)) / 2`
  - `rtt = (t4 - t1) - (t3 - t2)`
- 取最近若干次中 **rtt 最小** 的 offset 为准，写入 `status.clock_offset_ms`。
- **broker 主时钟**(`server_time`)是全系统唯一权威时间轴。

### 8.2 起播折算
- 同步指令携带 `play_at`(**broker 主时钟**毫秒)。
- 各 player 起播本地目标时刻 = `play_at - clock_offset_ms`(把主时钟时刻折回本地时钟)。
- 目标精度 **±50–100ms**。长时间播放靠 §8.1 周期握手持续校正漂移。
- `v1.18.7+` 的循环视频把 `play_at` 作为公共内容时间轴原点；每轮理论边界为
  `play_at + n × duration_ms`。Player 在边界按最新 broker 时钟计算理论位置，绝对漂移
  `≤80ms` 不动作，超阈值才 `seek`。这是低风险边界校正，不做持续倍速闭环。
- `v1.19.12+` **多条目** `loop_mode=all` 且 `playlist.sync=true` 时,Player 在本地 EOF/图片 dwell
  后不再各播各的接力,而是用同一 `play_at` 原点推算下一项的 master `play_at =
  play_at + duration_ms`,再走与 §9.2 相同的本地等待起播。单条目 `one` 仍用上面的
  `loop_boundary_sync_v1`。`sync=false` 或显式 prev/next 仍走本机 advance。
- broker 在 ready 超时且 **零成员 ready** 时**不得** fanout `play_at`(空 targets 曾被
  误当成整组广播,导致组推中途“有的起有的不起”)。

---

## 9. 同步播放控制 (三段握手)

### 9.1 `prepare` (controller→broker→group)
```json
{"type":"prepare","payload":{
  "playlist_id":"pl-lobby-1","group_id":"lobby",
  "start_index":0,"seek_ms":0}}
```
- Broker sets `prepare_id` and `sync_session_id` to the originating controller `prepare.msg_id`; the P2P coordinator sets both to its prepare envelope `msg_id`. The forwarded broker envelope may have a separate transport `msg_id`, while the payload session identity remains stable.
- player 收到后：确认本次准备仍属于当前节目单和会话，目标 item 已缓存并校验，预加载/seek 到位，**回 `ready`**。
```json
{"type":"ready","payload":{"device_id":"win-lobby-01","playlist_id":"pl-lobby-1","group_id":"lobby","prepare_id":"<prepare.msg_id>","sync_session_id":"<prepare.msg_id>","ready":true}}
```
- broker 按 `prepare_id` 精确匹配会话(不再靠"每组至多一个在途 prepare"的假设)，支持同组并发会话。玩家不得用迟到的不同会话 `ready` 满足新会话。

### 9.2 `play_at` (broker→group，收齐 ready 后)
- broker 收齐组内所有(在线)成员的 `ready`(或超时 2s 后对已就绪者)广播：
```json
{"type":"play_at","payload":{
  "playlist_id":"pl-lobby-1","group_id":"lobby",
  "start_index":0,"seek_ms":0,
  "sync_session_id":"prepare-msg-id-or-session-id",
  "play_at": 1750000003000   // broker 主时钟毫秒
}}
```
- 各 player 按 §8.2 折算，在本地目标时刻起播；只有仍与当前已接受会话、push 和节目单匹配的 `play_at` 才能消费预加载或写入恢复状态。
- Broker sets `sync_session_id = prepare_id` to the originating controller `prepare` identity and carries it through the corresponding `play_at`; P2P uses the prepare envelope identity. The outgoing broker fanout envelope may have its own transport `msg_id`. P2P `ready` echoes the same payload identity, and `play_at` preserves it while using a fresh envelope `msg_id`.
- 仅在整组 `sync=false` 且未请求 `prefetch:true` 时，Broker 可跳过播放器端 `prepare`，对每个目标单发 `play_at`，包含 `direct:true` 和本次请求的 `sync_session_id`。有会话 ID 却缺少直接起播标记的帧不得在 Windows 上作为未准备的直接起播。停止、替换、清空或连接重建后旧的指令失效。
- Player 可在 `status.loop_sync` 回报 `session_id`、`item_id`、`play_at`、
  `boundary_count`、`correction_count`、`drift_ms`、`expected_position_ms`、
  `tolerance_ms` 和 `mode`。该诊断不能代替真实画面验收。

### 9.3 其它控制 (controller→broker→group/player)
| type | payload 关键字段 | 语义 |
|---|---|---|
| `pause` | `group_id`/`device_id` | 暂停 |
| `resume` | + `play_at` | 同步恢复 |
| `stop` | | 停止，回到黑屏/占位图 |
| `next`/`prev` | | 切 playlist 项(同步组走三段握手) |
| `set_volume` | `volume`(0–100),`device_id?` | 全组或单机音量 |
| `set_mute` | `muted`,`device_id?` | 静音开关 |
| `set_audio_master` | `device_ids:[…]` | 指定本组哪几台出声(其余静音)。**默认组内全部出声**;此命令用于按需指定子集 |
| `assign_group` | `device_id`,`group_id` | 改设备分组 |
| `restart` | `device_id?`,`group_id?` | **只重启播放 App**(v1.14.2 起,§restart-semantics):经 root 守护进程 `lmw_root_daemon`(抽象套接字 `@lmw_root_daemon` 上发 `RESTART_APP`)只 force-stop+拉起播放 App,**保住 Wi-Fi 与整机 uptime,绝不整机 reboot**。守护进程是独立 root 进程,force-stop 掉调用方后仍能把它重新拉起(旧 AlarmManager 自拉起不可靠)。无 `su`/setuid 回退(目标机 `no_new_privs` 下均无效);守护进程不可达即上报错误,**不回退整机重启** |
| `reboot` | `device_id?`,`group_id?` | **整机重启——单独的高危动作**(v1.14.2,§10):上发 `REBOOT`。⚠️ QZX_C1 warm reboot 会导致 SDIO Wi-Fi 卡初始化超时(-110)、wlan0 消失且只有冷启动能恢复,故与 app-only 的 `restart` 严格区分,控制端二次强确认后才下发。日常重启用 `restart` |
| `set_schedule` | `schedule:[{cron,playlist_id}]` | 定时编排(几点切哪个 playlist) |

> 普通整组播放在 `playlist.sync=true` 时走 §9.1–9.2 的握手流程，在 `sync=false` 时由 Broker 对各台发送 `play_at=now`。单台定向播放和 §21 缓存后播放始终先收集就绪回执。

---

## 10. 运维类 (Phase 2 预留，先占位 type)

| type | 方向 | 语义 |
|---|---|---|
| `ota_check`/`ota_apply` | controller→broker→player | 远程更新被控端 |
| `reboot` | controller→broker→player | 整机重启(v1.14.2 起为**实装的高危动作**,见 §9.3;经守护进程 `REBOOT`)。⚠️ QZX_C1 warm reboot 会丢 Wi-Fi,需冷启动恢复——日常重启请用 app-only 的 `restart` |
| `resume_last` | broker→player | 断电恢复后自动回到上次任务(player 本地也持久化 last task) |
| `ack` | 任意 | 对带 `msg_id` 命令的确认:`payload:{ack_of:"<msg_id>",ok:true,err:""}` |
| `error` | player→broker→controller | 异常上报 |

---

## 11. 黑屏防呆 (被控端硬约束)

- `idle`/`stop` 状态：被控端必须显示**纯黑或指定占位图**，全屏置顶，**严禁露出操作系统桌面/任务栏**。
- Windows：mpv 无边框全屏置顶 + 隐藏任务栏 + 看门狗;Android:kiosk/锁定任务 + 开机自启。
- 崩溃/假死：看门狗在 5s 内重启播放进程并 `resume_last`。

---

## 12. 版本与兼容

- 本文件即 v1 合同。破坏性变更必须升 `v` 并在 broker 做双版本兼容窗口。
- 各端启动时打印自己实现的协议版本;broker 在 `welcome` 里回 `v`，端侧不匹配时告警但尽量降级兼容。

---

# v1.2 增补 — 易用性三件套(可选鉴权 / 拓扑模式 / 零配置配对)

> **v1.2 仍是向后兼容的加法**,`v` 保持声明为 `1`,实现可声明 minor=2。
> 三大目标:**默认零配置能跑**、**安卓端免手输**、**broker 形态可选(含彻底无 broker)**。
> 所有现有字段语义不变;v1.1 及更早实现与 v1.2 broker 互通(详见各节兼容说明)。

## 13. 鉴权模式 (auth_mode) — §3 的可选化

§3 的 HMAC 仍是**唯一**鉴权机制,但是否强制由部署侧的 `auth_mode` 决定。引入三档:

| auth_mode | 发送方 `sig` | 接收方校验 | ts 时效 + msg_id 去重 | 适用 |
|---|---|---|---|---|
| `open`(**默认**) | 允许为 `""`(空串) | **不验签** | **仍执行**(防重放卫生,不需密钥) | 家庭/展厅/可信局域网,零配置 |
| `optional` | 有 PSK 就签,没有填 `""` | `sig` 非空才验,空则放行 | 仍执行 | 迁移过渡期 |
| `required` | 必填合法 `sig` | **强制验签**,失败丢弃 | 仍执行 | 不可信网络,可叠加 WSS |

- **协调端(broker / cohost / P2P controller)的 `auth_mode` 是该拓扑的权威**,在 `welcome.payload.auth_mode`(string)与 UDP `announce.payload.auth_mode` 中声明。
- 被控端/遥控端**自适应**:连上后读 `auth_mode`,据此决定是否在出站帧填 `sig`。无 PSK 的端遇到 `required` → 软错误(继续重试,UI 提示需要密钥),不崩。
- `open` 模式下 `sig` 字段**仍存在**(填 `""`),信封结构 §2 不变,`parse` 不报错。
- 鉴权失败计数/冷却(§3 末)**仅在 `required` 生效**。
- **兼容**:老的 `required`-only 实现收到 `sig:""` 会判失败丢弃——这是预期的(两端模式不一致时本就不该互通);同模式间完全兼容。

## 14. 拓扑模式 (topology) — broker 形态可选

同一套消息(§2–§12)在三种拓扑下都成立,**消息格式不变**,只是"谁扮演协调者"不同。协调端在 `welcome.payload.topology` 与 `announce.payload.topology` 中声明,供端侧诊断展示。

```
A. dedicated   遥控端 → broker(独立机/Docker) → 被控端 ×N        ← 现状,30 屏正式部署
B. cohosted    遥控端 → broker(寄生在某台被控端进程内) → 被控端 ×N ← 零额外机器,推荐兜底
C. p2p         遥控端 ⇄ 被控端 ×N(无 broker,遥控端兼任协调)     ← 彻底无 broker,接受退化
```

### 14.1 模式 A `dedicated`(现状)
broker 独立进程/容器,被控端与遥控端都**作为 WS 客户端**拨向 broker。即 §0–§12 原样。

### 14.2 模式 B `cohosted`(被控端兼职 broker)
- **同一份 broker 实现**寄生在某台被控端进程内(被控端启动参数 `--broker` 或设置项"我来当协调中心")。对**其它端完全透明**:它就是一个恰好和某台 player 同机的 broker,监听 8770。
- 该机的 player 子模块作为**本机 WS 客户端**连 `127.0.0.1:8770`,与其它被控端无差别。
- 通过 §7 UDP `announce` 把自己的 `broker_hint` 广播出去,其它端自动发现并连接。
- **无任何协议改动**——纯部署形态。

### 14.3 模式 C `p2p`(彻底无 broker,纯直连)
无 broker 进程。**遥控端兼任协调者**,直接连每台被控端。明确的退化代价见 §14.4。

角色翻转(这是模式 C 唯一的实质性新增):
- **被控端在 p2p 模式下运行一个 WS 服务端**(监听 8770),而非拨向 broker。其余行为(播放/缓存/状态/三段握手响应)完全照旧。
- **遥控端作为 WS 客户端**,通过 §7 UDP 发现各被控端后,对每台**各开一条 WS**。
- **遥控端 = 主时钟**。被控端的 §8 `time_sync` 直接发给遥控端,遥控端回 `time_sync_ack`(扮演原 broker 的时钟角色)。`server_time` = 遥控端本地时钟。
- **三段握手由遥控端直接编排**(§9):遥控端把 `prepare` 分发给目标各被控端 → 收齐 `ready`(或 `ready_timeout_ms` 超时)→ 算 `play_at = controller_now + buffer_ms` → 发给各被控端。即遥控端在客户端侧本地完成原 broker 的扇出与收齐逻辑。
- **路由**:`to:"player:<id>"` 走对应那条直连 socket;`to:"group:<gid>"` 由遥控端**客户端侧展开**为对组内每个成员逐条发送(无 broker 代为扇出)。
- **状态墙**:遥控端直接聚合各被控端的 `status`,本地渲染设备墙(无 broker 的 `wall` 聚合帧;遥控端自己合并)。
- **welcome**:被控端 WS 服务端在遥控端连入时回 `welcome`(扮演 broker),带 `topology:"p2p"`。

> **长期无人值守边界：**P2P 的权威时钟和同步会话依赖遥控端在线。遥控端离线时，
> 已起播 Player 只能按最后锚点短时续播，不能承担长期重启恢复和持续公共时钟校准。
> 因此控制端不稳定在线的生产部署必须使用常在线 Broker 作为主时钟；P2P 仅作兼容、
> 临时控制或 Broker 短时故障时的本地续播降级。

### 14.4 模式 C 的明确退化(实现与文档都要写清)
- **同步精度**:协调者(遥控端)通常在 WiFi 上,抖动比有线 broker 大;主时钟随遥控端走,遥控端断开则同步会话中断。目标精度从 ±50–100ms 放宽到**尽力而为(典型 ±100–200ms)**。
- **规模**:遥控端要同时维持 N 条连接并本地扇出,**适合小规模(经验值 ≤8 台)**;30 屏仍应用模式 A/B。P2P 媒体传输采用两级有界背压:控制端本地 HTTP 服务最多同时流式发送 6 条、等待队列最多 64；每台 Android 播放端最多同时下载 2 项、pending 最多 64。v1.14.12 起 `prepare` 当前项使用前台 lane 并可提升已排队同 item，整表预取留在后台 FIFO；HTTP `429/503` **与** 瞬时传输失败(拒连/超时/短读)按受限 `Retry-After`/指数退避恢复，保留 `.part` 并 Range 续传(v1.19.13 起两端对齐)。控制端超限返回空体 `503 Retry-After: 1`；严格 Range 对 malformed、multi-range 及重复物理 `Range` headers 均返回空体 `416 Content-Range: bytes */total`。stop/close 解除 waiter 和下载任务。sha256 校验和本地缓存播放合同不变；该边界防止 `设备数 × 列表项数` 放大为无界线程/连接，但不把 P2P 扩展为大墙分发架构。
- **多遥控端**:p2p 下不建议多个遥控端同时控同一批被控端(无 broker 做单一真相源,时钟主可能打架)。如需多控,用模式 A/B。
- **单控制连接租约**:被控端同一时刻只接受一个活跃 controller。任何入站 WS 帧（含 ping/pong）续租；服务端以 monotonic clock、5s read tick/ping 和 15s inactivity lease 检测半开连接。租约内的第二 controller 在 upgrade 后收到 close `1013`;租约到期后新连接可原子接管并关闭旧 socket，旧接收线程的 finally 以 generation 校验，不能清掉新 owner。
- **关闭可观测与重连**:controller 必须记录/上报 WS close code 与 reason。HTTP upgrade 不代表稳定连接，不能据此清空重连退避；只有收到并验过 `welcome`/首个有效协议帧后才重置。连续 `1013` 按 1s→2s→4s…指数退避（上限 30s），避免固定 1s 风暴。
- **持久化**:无 broker 的 `state.json` 注册表;遥控端在本地持久化"上次设备清单"作为兜底(§7 已有)。

### 14.5 模式选择与发现(零配置默认)
- 端侧默认**自动**:被控端启动先 UDP 广播找协调者(§7)。
  - 收到 `announce`(模式 A/B 的 broker)→ 作为客户端连过去。
  - **超时无 broker** → 被控端自动进入 **p2p 服务端模式**(监听 8770),等遥控端直连。
- 遥控端启动先 UDP 发现:
  - 发现 broker → 模式 A/B,连 broker。
  - 只发现一堆 p2p 被控端、无 broker → 模式 C,逐台直连。
- 三种模式下用户**都不必手填 IP**——能发现就自动连。手填/扫码仅作发现失败的兜底。

## 15. 二维码配对与 `lmw://` 配对 URI(免手输)

为安卓被控端等"输入不便"的场景提供免手输配对。

### 15.1 配对 URI 格式
```
lmw://pair?host=<ip>&port=<8770>&group=<gid>&mode=<open|optional|required>&psk=<hex?>&wss=<0|1>&name=<可选预设名>
```
- `open` 模式下**不含 `psk`**(纯"扫一下进组")。
- `required`/`optional` 模式下 `psk` 为 §3 的 32+ 字节 hex;二维码即"带密钥的入场券"。
- 字段做标准 URL 编码;未知 query 参数接收方**忽略**(向前兼容)。

### 15.2 谁生成、谁消费
- **生成**:遥控端"添加设备/邀请"页,或 broker 启动日志/管理页,生成上述 URI 并渲染成二维码。
- **消费**:被控端首启设置页提供"扫码配对",扫码后自动填好 host/port/group/mode/psk,免手输直接连。也支持遥控端扫码导入 broker 连接信息。
- 纯客户端能力,不上 WS;不改 §2–§12 任何帧。

### 15.3 默认值哲学
- 出厂默认 `auth_mode=open` + 自动发现 → **理想情况零输入零扫码即可联通**。
- 想要安全 → 协调端切 `required`,把带 PSK 的二维码发给各端扫一下即可。
- 安全是**可选叠加项**,不是上手前置门槛。

## 16. 关联 id 澄清(v1.2 — 三端实现反馈固化)

实现 broker / players / controller 时发现早期文字把 fallback 描述得过宽。本节更新为当前合同：新端同步播放强制使用显式会话身份；没有身份的旧帧只按旧端兼容规则处理，不可满足或复活新端已撤销的会话。

### 16.1 `prepare` ↔ `ready` ↔ `play_at` 会话关联
- **Current contract**: `prepare_id` and `sync_session_id` identify the originating `prepare` (`prepare.msg_id` from the controller, or the P2P prepare envelope `msg_id`); `ready` echoes them and the corresponding `play_at` preserves `sync_session_id`.
- 玩家停止、清空、替换节目单、前进/后退或重建 transport 时撤销本地未消费的准备和计划起播。被撤销的会话不得通过迟到 READY、超时、重连或历史节目单重新触发。
- `sync=false` 的普通整组即时起播遵循 §9.2 的 `direct` 规则。显式 `prefetch:true` 优先，仍须按 §21 收齐就绪回执或等到超时。

### 16.2 `time_sync_ack` 关联(同毫秒 `t1` 碰撞)
- **正式契约(fallback)**:`time_sync_ack.payload = {t1(echo), t2, t3}`,客户端按回显的 `t1` 关联请求。
- **可选推荐**:broker 在 `time_sync_ack.payload` 附带 `req_msg_id`(原 `time_sync` 的 `msg_id`)。客户端携带时优先按 `req_msg_id` 关联,消除同毫秒 `t1` 碰撞的歧义;缺失时回落到 `t1`。

### 16.3 `wall.devices[]` 状态子集字段
§5.2 的「§5.1 状态子集 + last_seen」**正式约定**为:至少含 `device_name`、`group_id`、`last_ip`、`online`、`last_seen`,外加最近一次 `status` 的全部字段。controllers 必须对未知/缺失字段做防御式处理(向前兼容)。

### 16.4 `controller_present` 缩略图门控(§6.4)
§6.4 的「仅当 ≥1 controller 在线时采集缩略图」**正式约定**:在 broker 提供 presence 信号前,players 用本地配置 `thumbnail.always_collect`(默认 `false`)门控;需常态供墙的设备置 `true`。**可选推荐**:broker 在 `welcome` 加 `controllers_online:int`,或周期性推 `controller_presence{present:bool}`,使 players 精确门控。

---

## 17. 派生密钥 (key derivation) — §3 密钥的泄露隔离 (v1.3)

> **v1.3 变更(向后兼容的加法)**:§3 的签名**字符串布局、canonical JSON、ts 时效、msg_id 去重**全部不变;唯一变化是 HMAC 使用的**密钥**从"全系统单一 PSK"升级为"按端身份派生的 device_key",使任一被控端泄露不再污染全局。仅影响 `auth_mode=optional/required`(签名生效)的场景;`open` 模式不涉及密钥,行为完全不变。

### 17.1 动机
v1.2 全系统共享单一 PSK:任一墙机(常年裸放展厅/大厅)被物理接触导出 PSK,即可伪造**任意端**(含 broker)的指令。派生密钥让每端只持有自己那把 key,broker 持 PSK 现场派生验签,攻破一台只暴露该台。

### 17.2 派生函数
```
device_key = HMAC_SHA256(PSK, identity).digest()        # 32 bytes
```
- `identity` = 该端 envelope 的 `from` 字段**完整字符串**,逐字节参与派生:
  - player:    `"player:<device_id>"`   (如 `"player:win-lobby-01"`)
  - controller:`"controller:<id>"`
  - broker:    `"broker"`
- 签名:`sig = HMAC_SHA256(device_key, signing_string(§3)).hexdigest()`,其中 `device_key` 是**发送方自己 identity** 派生的 key。
- 验签:接收方从被验帧的 `from` 字段取 identity → 用 PSK 派生该 identity 的 device_key → 重算 `sig` 比对。**broker 持 PSK,可对任意 `from` 现场派生,无需保存每端 key(无状态)。**

### 17.3 key_mode 协商(向后兼容)
| key_mode | 签名 key | 适用 |
|---|---|---|
| `derived`(**v1.3 默认**) | 按 §17.2 派生的 device_key | 新部署;泄露隔离 |
| `global`(v1.2 兼容) | 直接用 PSK(= 旧行为) | 与未升级的老端互通 |

- **协调端(broker / cohost / P2P controller)的 `key_mode` 是该拓扑的权威**,在 `welcome.payload.key_mode`(string)与 UDP `announce.payload.key_mode` 中声明。缺省/缺失字段 → 接收端按 `global` 处理(= v1.2 行为,向后兼容)。
- 被控端/遥控端连上后读 `key_mode`,据此决定**出站帧用 device_key 还是 PSK 签名**,并用同样口径验入站帧。
- `open` 模式下不签不验,`key_mode` 无意义(可省略)。

### 17.4 密钥分发与零感知约束(**硬约束**)
**部署体验与 v1.2 完全一致,不得新增任何 per-device 配置。**
- broker 仍只在部署时配置**一个 PSK**(`auth_mode=required/optional` 时);`open` 模式连 PSK 都不需要。
- 各被控端/遥控端**不再持有 PSK**,而是通过**已有的 §15 配对 URI / QR** 获得自己那把 `device_key` + 自身 `identity`:
  - 配对 URI 在 `required/derived` 下携带的字段从 `psk` 改为 `dk`(device_key 的 hex/base64)+ `id`(identity),不再下发 PSK 给端。
  - 用户操作不变:broker 出码、端扫码,仍是一步。
  - 派生 device_key 由 broker 在出码时用 PSK 现场算出嵌入 QR;端只存 device_key,**永不接触 PSK**。
- 兼容回退:若配对 URI 仍下发 `psk`(老 broker / `key_mode=global`),端按 v1.2 全局 PSK 行事。

### 17.5 实现一致性红线(四端必须逐字一致)
- 派生输入 `identity` = `from` 字段完整字符串,**不做任何归一化/小写化/裁剪**。
- `device_key` 是 32 字节**二进制** HMAC 输出,作为下一层 HMAC 的 key 直接使用(不要 hexencode 后再当 key)。
- broker 扇出/下行帧 `from="broker"`,用 `HMAC(PSK,"broker")` 派生的 key 签名;各端验 broker 帧时按 `from="broker"` 派生验签。
- **泄露隔离的契约符合性证据(每端必须有此负向测试)**:用 identity-A 派生的 key 去签一个 `from=identity-B` 的帧,接收方验签**必须失败丢弃**。

---

# v1.4 增补 — 分组管理 / 设备配置 / 本地媒体上传 / 预缓存栅栏

> **v1.4 仍是向后兼容的加法**,`v` 保持声明为 `1`,实现可声明 minor=4。
> 面向控制端(遥控端)重做(见 `docs/controller-ux-redesign.md`)补齐四类能力:
> **① 显式分组管理(新建/删/改)**、**② 设备配置(改名/设组)**、
> **③ 本地媒体上传(A 手机临时 HTTP / B broker 媒体库)**、**④ 预缓存栅栏(全员就绪才起播)**。
> 旧端(v1.1–1.3)无需改动;不认识新 `type` 的端按 §10 "unknown type 忽略" 处理。

## 18. 分组管理 (group management) — 补齐"不能新建组"

v1.3 及之前只有 `assign_group`(改设备的组),组只能被动地随成员出现;**无法从零新建一个空组**。
v1.4 引入显式分组管理命令(controller→broker),broker 侧落到注册表 group meta 并持久化,
随后在 §5.2 `wall` 快照的 `groups[]` 中反映。

### 18.1 `create_group` (controller→broker)
```json
{"type":"create_group","payload":{"group_id":"hall-2","name":"二号厅","sync":true}}
```
- `group_id`(必填):稳定标识,建议 ASCII slug;已存在则视为 no-op(幂等)或按 `update_group` 语义更新 meta。
- `name`(可选):显示名,缺省用 `group_id`。
- `sync`(可选,默认 `true`):组内同步模式,见 §6.3 / §9。
- broker 处理:`registry.set_group_meta(group_id, name=, sync=)` → 标记 wall dirty → 下一帧 `wall` 含该空组(`members:[]`)。

### 18.2 `update_group` (controller→broker)
```json
{"type":"update_group","payload":{"group_id":"hall-2","name":"二号大厅","sync":false}}
```
- 只更新给出的字段(`name`/`sync`);未给的保持不变。`group_id` 不可改(改名走 `name`,换 id 请新建+迁移成员)。

### 18.3 `delete_group` (controller→broker)
```json
{"type":"delete_group","payload":{"group_id":"hall-2","reassign_to":"default"}}
```
- 删除组 meta;组内成员**回落**到 `reassign_to`(缺省 `default`,即 §4 的 `DEFAULT_GROUP`)。
- `default` 组不可删除(broker 忽略对 `default` 的删除请求)。
- broker 处理:把成员 `assign_group` 到 `reassign_to` → 删 meta → 通知受影响 players 新组 → wall dirty。

## 19. 远程设备配置 (safe patch + transport + key rotation)

所有拓扑使用同一组命令和回执：controller→(broker/P2P)→player，回执 player→(broker/P2P)→controller。`configure_device` 只允许安全热更新字段；连接与密钥从该命令移出，避免一次普通设置同时切断控制链路或泄露认证材料。

### 19.1 能力与实际快照

播放端在 `hello` / `status` 中可选携带：

```json
{"config_capabilities":{"safe_fields":["device_name","group_id","volume","muted"],"transport_fields":["transport_mode","broker_host","broker_port","use_wss"],"transport_configure":true,"rotate_device_key":true,"config_version":2},"config_snapshot":{"revision":7,"values":{"device_name":"二号厅右屏","group_id":"hall-2","volume":70,"muted":false,"psk_configured":true},"transport":{"transport_mode":"broker","broker_host":"192.168.1.10","broker_port":8770,"use_wss":false,"auto_discovery":false},"pending":{},"requires_restart":false}}
```

支持循环边界同步的 Player 在 `hello.capabilities` 与 `status.capabilities` **两处**
增加 `loop_boundary_sync_v1`；仅广告能力且 `status.loop_sync` 可回读的设备才能计入
新同步链路验收。

> **[v1.19.7] 两端已对齐。** 此前仅 Android 实现，Windows 端最高只广告
> `music_playlist_snapshot_v1`：混入 Windows 屏时该台**起播对齐后即自由漂移**，且
> 双方都认为自己同步正常。现 Windows 端 (`windows_player/loop_boundary_sync.py`)
> 为 Android `sync/ContentClock.kt` + `sync/LoopBoundarySync.kt` 的 1:1 移植，
> 常量 (容差 80ms / 采样静置 40ms / 迟起阈值 40ms) 与判定向量由两端测试共同锁定
> (`tests/test_loop_boundary_sync.py::test_android_kotlin_vectors_reproduce_exactly`
> 直接复用 Kotlin 测试的数字)。同时修正 Android `hello` 漏报该能力的缺陷——
> 只读 hello 的控制端会误判 Android 盒子不具备保持循环相位的能力。

语义 (`mode: "boundary_only"`)：**不是逐帧锁相**。播放端保留解码器自身的无缝循环，
仅在每个由主时钟推导的循环边界后静置 40ms 采样一次；相位误差按**环形最短路径**
计算 (贴近 EOS 的一台与已回绕的墙面相差 20ms，而非一整轮)，仅当 `|drift| > 80ms`
才 seek 到主时钟投影位置。因此单条长视频播到中途出现的漂移，要等到下一个循环边界
才纠正；容差内的抖动一律不动，避免每轮循环都为校正付出一次可见跳帧。

失效即弃：`pause`、`stop`、`playlist` 替换/清空、任何新的 `prepare`/`play_at` 都会
**作废当前 epoch**（暂停后的墙钟时间不再等于内容时间，`resume` 不重新武装，只有新的
`play_at` 才建立新的共享时间轴）。未武装时 `status` 不带 `loop_sync` 字段，避免控制端
显示上一轮的陈旧 drift。

快照不得包含 PSK、device key、broker key 或任何可复用凭据。控制端仅对 `safe_fields` 中声明的字段显示普通编辑器。

### 19.2 安全 patch：`configure_device`

```json
{"type":"configure_device","payload":{"device_id":"and-hall-03","request_id":"cfg-...","base_revision":7,"device_name":"二号厅右屏","group_id":"hall-2","volume":70,"muted":false}}
```

- 只处理出现的安全字段；未知字段、transport 字段与 `psk` 必须逐字段拒绝。
- `base_revision` 是可选乐观锁。若不匹配，播放器不得修改任何安全字段，并回 `conflict:true`。
- 成功的持久化变更递增 `revision`。broker 仅对 `configure_device` 的 `device_name` / `group_id` 更新注册表，然后原样转发给播放器。

### 19.3 高风险连接：`transport_configure`

```json
{"type":"transport_configure","payload":{"device_id":"and-hall-03","request_id":"transport-...","transport_mode":"broker","broker_host":"192.168.1.10","broker_port":8770,"use_wss":false,"rollback_timeout_ms":30000}}
```

- `transport_mode` 有且仅有三种：`broker` 使用非空 endpoint；`auto` 清空 endpoint 并允许
  Broker discovery；`p2p` 清空 endpoint、禁止 Broker discovery 并启动本地 WebSocket Server。
- 播放器必须将 mode、endpoint 和递增 revision 原子写盘，再**先经旧链路**回报
  `pending.transport:"reconnecting"` 和匹配的 status 快照，最后重建 transport。Controller
  收到回执、revision 和状态回读三者一致前不得离开旧 Broker。
- 旧版未携带 `transport_mode` 的命令按兼容规则解释：非空 endpoint 为 `broker`，空 endpoint
  为 `auto`（沿用“清空并恢复自动发现”）；只有新版发送方明确写 `p2p` 才进入粘性直连。
- 旧持久化配置迁移时，非空 endpoint 保持 `broker`；无 endpoint 且启用自动发现保持 `auto`。
  只有明确的还原命令可以写入 `p2p`。broker 不修改自身监听配置。
- `rollback_timeout_ms` 为 additive 可选字段，Player 可限制到安全区间。`v1.18.7+`
  若在期限内未收到新 Broker 的 `welcome`，必须恢复命令前的完整 transport 配置并重建
  旧链路；新 revision 可取消旧回滚所有权，防止陈旧任务覆盖较新的人工修复。
- 批量迁移必须先探测 Broker 可达，限并发逐台等待持久化结果；任一设备写入失败时控制端
  留在旧链路并只重试失败项。全部写入后才能切控制端，最终成功还必须满足目标 Broker
  已看到设备上线且 `config_snapshot.transport` 精确回显 host/port/WSS。
- 控制端必须在用户明确确认后发出，并在回执前显示“等待播放端确认”，不得声称已生效。

### 19.4 密钥轮换：`rotate_device_key`

```json
{"type":"rotate_device_key","payload":{"device_id":"and-hall-03","request_id":"key-...","psk":"[REDACTED]"}}
```

- 必须在已经验签的入站帧中执行；open/未签名帧一律拒绝。
- 密钥不得进入 `status`、`config_snapshot`、回执或日志。回执最多出现 `psk_configured:true`。
- 轮换后播放器重建 transport；若连接因错误密钥无法恢复，必须通过本地设置或物理现场恢复，不能将密钥作为普通配置字段广播。

### 19.5 回执：`config_patch_result`

```json
{"type":"config_patch_result","payload":{"device_id":"and-hall-03","request_id":"cfg-...","ok":true,"conflict":false,"revision":8,"applied":{"volume":70},"rejected":[],"pending":{},"requires_restart":false}}
```

`rejected` 元素为 `{field,reason}`，常见 reason 为 `conflict`、`unknown_field`、`high_risk_transport`、`high_risk_secret`、`invalid_value`、`unsigned_frame`。Broker 和 P2P 均必须把该帧交给控制端；不允许只日志记录后丢弃。带 `request_id` 的结果按请求键绑定原控制端；旧版无 ID 的安全配置仍可转发和应用，但不建立伪造的回执关联，也不把无 ID 的晚到结果归给另一条现代请求。无法得到可靠回执时控制端不得显示已确认。

## 20. 本地媒体上传 (A + B) — 补齐"图片视频不能上传本地"

**播放模型不变**:被控端始终从**本地缓存**播放(§6.2 `cache_prefetch` 下载+`sha256`校验+断点续传)。
"上传"= 让控制端本地文件在**分发窗口**变成被控端可 GET 的 URL,下载完控制端即可离线。
两条路,由控制端按当前拓扑自动择一(§14.5):

### 20.1 模式 B — broker 媒体库 (broker/cohosted 模式主路径)
- broker 额外监听一个 **HTTP 媒体端口**(默认 `8773`,与 WS `8770`/WSS `8771`/UDP `8772` 并列),提供:
  - **上传**:`PUT /media/<sha256>.<ext>`(或 `POST /media` 带 sha256 query),body = 文件二进制。
    - broker 校验落盘内容的 `sha256` 与文件名/参数一致,不一致 `400` 拒绝。
    - 幂等:同 `sha256` 已存在则直接 `200`(秒传,不重复写)。
    - 大小上限默认 **500MB**(可配 `media_max_bytes`),超限 `413`。
  - **下载(静态服务)**:`GET /media/<sha256>.<ext>`,支持 `Range`(断点续传,被控端 §6.2 依赖)。
- 上传成功后,该文件的可 GET URL = `http://<broker_host>:<media_port>/media/<sha256>.<ext>`,
  写进 media item 的 `url`,随 `playlist`/`cache_prefetch` 下发。被控端零改动复用现有下载链路。
- 媒体端点**不承载控制语义**,不参与 §2 信封/§3 签名。下载默认开放供被控端缓存;上传默认兼容开放,但 broker 可配置 `media_upload_token` 要求 `Authorization` 头携带 bearer token 才允许 `PUT/POST`。需要收窄暴露面时可把 `media_bind_host` 设为 `127.0.0.1` 并放在反代后。

### 20.2 模式 A — 控制端临时 HTTP (p2p / 无 broker 兜底)
- 无 broker 时,控制端本机起一个**临时 HTTP 服务**(仅分发窗口存活),对选中的本地文件提供:
  - `GET /m/<item_id>`(或 `/media/<sha256>`),支持 `Range`。
- media item 的 `url` 指向控制端 LAN IP:`http://<controller_ip>:<ephemeral_port>/m/<item_id>`。
- 被控端从控制端 GET 到本地缓存 + `sha256` 校验(链路与模式 B 完全一致,只是源是手机)。
- **全员 `cache=ready` 后**(§21 栅栏)才广播 `play_at`;起播后控制端可关服务/离线,被控端放本地缓存。

### 20.3 media item 的 url 回填 (§6.1 扩展)
- §6.1 的 `url` 语义扩展:除 `http://nas.local/...` 外,现也可为**上传回填**的 broker 媒体库 URL(模式 B)
  或控制端临时 HTTP URL(模式 A)。`sha256`/`size`/`duration_ms` 语义不变,仍用于完整性校验与图片停留。
- 控制端**必须**为本地上传的 item 计算并填 `sha256` 与 `size`(被控端据此校验缓存完整)。

## 21. 预缓存栅栏 (prefetch barrier) — "等所有设备下载完成再统一从头起播"

保证一组设备**全部缓存就绪后同一时刻从头起播**,而不是各自下载完各自乱起播。

### 21.1 就绪定义强化 (§9.1 `ready` 的语义收紧)
- §9.1 `prepare`→`ready` 中,player 回 `ready:true` 的**前置条件收紧**为:
  目标 playlist 的**所有 item** `cache=ready`(下载完 + `sha256` 校验通过)且预加载/seek 到位。
- 未就绪(仍在 `downloading`/校验中)→ player **不回 `ready`**(或回 `ready:false` 带 `reason:"caching"`),
  待缓存完成后再回 `ready:true`。broker/协调端据此收齐。

### 21.2 栅栏与超时 (broker 模式)
- `prepare.prefetch=true` 对本次起播生效，与节目单的 `sync` 开关无关。等待期间不发送直接起播指令，也不改变节目单后续的轮播策略。
- broker 收齐组内所有(在线)成员的 `ready:true` → 广播 `play_at`(§9.2),全员同一 `play_at` 从 `start_index=0` 起播。
- 超时:等待上限默认 **120s**(可配 `prefetch_barrier_timeout_ms`,区别于 §9 的短 `ready_timeout_ms`)。
  到时对**已就绪者**起播,并在设备墙/日志**明确标出未就绪台**(不静默)。
- 控制端 UI 在栅栏期间显示每台下载进度(来自 §5.1 `status.cache`)与就绪计数(如 "3/5 已就绪")。

### 21.3 栅栏与 p2p 模式
- p2p 下由控制端(兼任协调端,§14.3)本地编排同一栅栏:fan `prepare` → 收齐各直连被控端 `ready:true`
  (或 120s 超时)→ 算 `play_at = controller_now + buffer_ms` → 发给各被控端。逻辑与 broker 模式一致,只是执行方是控制端。

## 22. §9.3 命令表增补 (v1.4)
| type | payload 关键字段 | 语义 |
|---|---|---|
| `create_group` | `group_id`,`name?`,`sync?` | 新建空分组 (§18.1) |
| `update_group` | `group_id`,`name?`,`sync?` | 改组名/同步模式 (§18.2) |
| `delete_group` | `group_id`,`reassign_to?` | 删组,成员回落 (§18.3) |
| `configure_device` | `device_id`,`request_id?`,`base_revision?`,`device_name?`,`group_id?`,`volume?`,`muted?` | 仅安全热更新；以 §19.5 回执确认 |
| `transport_configure` | `device_id`,`request_id`,`transport_mode`,`broker_host`,`broker_port?`,`use_wss?` | 高风险连接重建，独立确认/回执 |
| `rotate_device_key` | `device_id`,`request_id`,`psk` | 已鉴权链路密钥轮换，回执不含明文 |
| `config_patch_result` | `device_id`,`request_id?`,`ok`,`revision`,`applied`,`rejected` | 播放端→控制端结构化配置结果 |

> 以上 group 管理与 configure_device 均为 controller→broker(configure_device 再转发 player)；
> 带 `request_id` 的 `config_patch_result` 必须由 Broker 绑定原控制端与目标 Player 后单播；
> 旧版无 ID 配置仅转发安全字段，不承诺结构化终态回执。两者均不得广播，也不得接受其他
> Player 或已替换连接伪造、消费终态回执；
> 媒体上传走 §20 的 HTTP 媒体端口,不经 WS 信封。

# v1.5 增补 — 远程自更新 (update_app)

## 23. 远程自更新 (update_app) — 免逐台 adb 刷机

补齐"换新版要一台台连 adb"的痛点:控制端下发一条命令,被控端**自己拉取新 APK 并 root 安装**。
针对 4.4 外贸盒——这些盒子默认 `su`/`adb root`(实际经 root 守护进程 `lmw_root_daemon`,
非 `su`,见 §root-daemon)。**v1.14.2 起改为 PackageManager 原子激活,不再整机 reboot**
(§restart-semantics):守护进程把已校验的 APK 复制到世界可读暂存区 `/data/local/tmp/lmw_update_staged.apk`
(0644,因 App 私有 `cache/update` 为 0700,system_server/installd 读不到)→ 执行
`pm install -r <暂存>`(平台祝福的原子安装:重新 dexopt、原子切换、**刷新记录的 versionCode**、
force-stop App)→ 仅在 pm 回 `Success` 时 `RESTART_APP` 重新拉起 App。**全程不整机 reboot**
(warm reboot 会丢 QZX_C1 的 Wi-Fi);pm 失败即上报 `failed:pm_failed:<detail>`,**绝不回退整机重启**。

> 旧版(≤v1.14.1)直接把 APK 覆盖进 `/data/app/<pkg>-1.apk` 再 reboot 由开机包扫描采纳。已废弃:
> (a) warm reboot 使 QZX_C1 丢 Wi-Fi;(b) 绕过 PackageManager 覆盖文件会让平台记录的 versionCode
> 滞后到下次扫描——运行的 dex 可能是新的但平台仍报旧版本,**不是可验证的升级契约**。
>
> ⚠️ 真机验收:`pm install -r` 在 YunOS 4.4.2 无头环境(BOOTCLASSPATH/installd 可用性)下的行为
> **无法在容器内证明**,需用 `scripts/qzx_verify_update.sh`(见下)在真机上确认「versionCode 变更 且
> uptime 不变」。若某盒 `pm` 环境异常,只会 `failed`,不会整机重启,可安全人工介入。

### 23.1 消息
| type | 方向 | payload 关键字段 | 语义 |
|---|---|---|---|
| `update_app` | controller→(broker→)player | `device_id`/`group_id`,`version_code`,`url`,`sha256`,`version_name?` | 令目标被控端自更新到 `url` 指向的 APK |
| `update_status` | player→coordinator | `device_id`,`state`,`detail?`,`version_code` | 回报进度:`downloading`/`installing`/`rejected`/`failed`;broker 将其并入设备墙状态(`update_state/update_detail/update_version_code`) |

- `url` 指向 broker 媒体库(§20 HTTP 端口)上的 APK,支持 Range 断点续传;若 broker 配置了 `media_upload_token`,控制端设置页需填写同一 token 供 APK 上传使用(下载仍按 URL 开放给被控端拉取)。
- `version_code` 为**目标 APK 的 Android versionCode**(整数,单调递增)。

### 23.2 四条安全护栏(被控端**必须**全部满足才安装)
1. **授权来源**:满足下列任一条件才可进入下载阶段：① §3 签名验签通过(`authed`)；② 来自已接入本机 P2P 控制链路(`p2pLocal`)；③ 在 `auth_mode=open` 的现场部署中，来自**操作员明确持久化配置为 BROKER**后创建的当前活动 BrokerClient(`brokerLocal`)。`AUTO` 自动发现、历史/stale endpoint 相同或 envelope 自报 Broker 身份都不能产生 `brokerLocal`。三者均不成立则拒绝(`rejected:unauthorized`)。
2. **版本单调**:`version_code` **必须严格大于**当前运行版本,否则拒(`rejected:not-newer`),防降级/重放旧指令。
3. **完整性**:`url` + 64 位十六进制 `sha256` 必填;下载完成后**重算 sha256 比对**,不符则删除文件、拒装
   (`failed:sha256-mismatch`),绝不半装。
4. **同签名**:Android 平台在 `pm install -r` 升级时**强制同签名者**,签名不符的 APK 被 PackageManager 拒——平台层免费保证,无需额外代码。

### 23.3 边界
- 仅内网。broker 模式建议使用 §13 `auth_mode`≠`open` + PSK；P2P 直连更新依赖物理在场/同网段控制端临时 HTTP URL,不要暴露到公网。
- **旧版启动边界**:v1.19.1 及更早版本没有 `brokerLocal` 判定，目标 APK 中的新代码不能授权自身下载。无 PSK 的开放 Broker 不得伪造 `authed` 或放宽旧 Guard；应先用已受信的 P2P 本地路径把指定设备升级到 v1.19.2，再以 `v1.19.2 → 更高版本` 验证配置 Broker OTA。
- 无 root(守护进程不可达)→ 回 `failed:install-failed`,不影响其他功能。
- `pm install` 失败(如 `INSTALL_FAILED_*`)→ 回 `failed:pm_failed:<detail>`;暂存 APK 立即删除,**不整机重启**。

---

# v1.13.4 增补 — 单台远程日志下载与调试快照

## 24. 远程诊断消息

这些消息只面向**单台设备**诊断,用于遥控端单设备详情弹窗。它们在 broker 与 P2P 两种拓扑下语义一致:请求从 controller 发往目标 player,回包从 player 回到 controller。

| type | 方向 | payload 关键字段 | 语义 |
|---|---|---|---|
| `download_logs` | controller→(broker/P2P)→player | `device_id` 或 envelope `to=player:<id>` | 请求目标被控端导出最近持久化日志 |
| `download_logs_result` | player→(broker/P2P)→controller | `device_id`,`text`,`file_name` | 回传排障日志包文本;播放端包含 player/logcat/helper/cache/update 等诊断,控制端保存前追加 controller_summary/controller_log;单帧上限由端实现控制,超限需在文本头标记 TRUNCATED |
| `debug_snapshot` | controller→(broker/P2P)→player | `device_id` 或 envelope `to=player:<id>` | 请求目标被控端生成当前诊断快照 |
| `diagnostic_status` | player→(broker/P2P)→controller | `device_id`,`detail`,`app_version?` | 回传版本、播放态、缓存、最近错误、helper/root/update 探针等诊断信息;控制端必须以可复制文本展示 |

### 24.1 转发要求

- broker 必须把 `download_logs` / `debug_snapshot` 转发给目标 player,并把 `download_logs_result` / `diagnostic_status` 广播给 controller;回包只接受 `role == "player"` 的连接,防止控制端伪造另一台设备的诊断结果。
- P2P 协调端没有 broker 聚合层,但仍必须显式处理 `download_logs_result` / `diagnostic_status` 入站类型并调用控制端状态层回调;落入 unknown/default 等同丢包。
- controller 必须按 `device_id` 维护 pending 请求并设置超时释放;player 必须在失败时也回 `ok:false,error:<reason>` 或写入本地日志,避免永久挂起。
> 当前状态：legacy 更新激活与单解码器循环边界遮罩的机制实现已完成；云编译和 QZX 真机验证待完成。不得据此声称视觉故障已在真机解决。

---

# v1.15.3 增补 — 缓存生命周期契约(cache cleanup / inventory / canonical hash / structured health)

> **纯加法。** `v` 仍声明为 `1`,实现可声明 minor=15、patch=3。所有字段可选;
> 老控制端忽略未知字段,老播放端不支持时控制端**禁用清理并提示升级**,绝不用
> 「发了没回应」冒充成功。新增能力经 `hello.capabilities` 声明:
> `cache_cleanup_v1`、`cache_inventory_v1`、`group_playlist_hash_v1`、`structured_health_v1`。
>
> **删除权威**:只有播放端能决定物理删除。控制端**永不**传任意远程路径;删除按
> **内容身份**(`content_key`)去重,由播放端本地把 item 身份解析为物理内容。

## 25. canonical 语义节目单哈希 (`group_playlist_hash_v1`)

`playlist_content_hash` = `sha256(canonical_playlist_string)`,canonical 输入**只含
播放语义**、跨语言逐字节一致(Python `cache_hash.py` / Kotlin `CacheHash.kt` 同一实现,
Dart 控制端对缺失 hash 的老设备用同一规则本地计算):

```
lmw-playlist-hash-v1\n
loop_mode=<none|all|one>\n           # §6.3 单一折叠点:canonical loop_mode 优先,否则 legacy loop→all/none
sync=<true|false>\n
count=<N>\n
item\turl=<url>\tsha256=<lowerhex|>\tdur=<ms|>\tloop=<true|false>\n   # 每 item 一行,保持有序
...
```

- **排除** `playlist_id`(可复用)与 `push_id`(每次 replace 的代次身份)——因此控制端可
  区分「同内容/异代次」与「分叉」。
- sha256 大小写不敏感(规范化为小写);缺失 sha/duration 规范化为空串,不报错。
- item 顺序参与哈希(顺序不同即分叉)。空列表也产生稳定哈希。

冻结夹具 `windows_player/tests/fixtures/playlist_canonical.json` 的钉死值为
`9a5fe39de03984139f34a1127fb7ba9edfbdd6fce582d3417e3e550a1ffec072`;Python 与 Kotlin
两套测试断言同一值。规则变更即协议变更,两端夹具必须同步改。

## 26. `status.cache_summary` (轻量缓存摘要,可选)

`status.cache`(§5.1 的 `item_id→字符串` 进度 map)保持不变。额外可选加轻量摘要,
供设备墙展示总量/可回收/受保护,不承载完整清单:

```json
"cache_summary": {
  "ready_items": 5, "total_bytes": 734003200,
  "reclaimable_items": 3, "reclaimable_bytes": 524288000,
  "protected_items": 2, "inflight_items": 0,
  "last_cleanup_at": 0, "last_cleanup_error": ""
}
```

完整逐项清单不进周期性 status,按需用 §28 `cache_inventory` 拉取。

## 27. `cache_cleanup` / `cache_cleanup_result` (`cache_cleanup_v1`)

**方向**:`cache_cleanup` controller→(broker/P2P)→player;`cache_cleanup_result`
player→(broker/P2P)→controller。这是**异步 I/O 命令**——播放端**不发**乐观通用 `ack`,
完成后只回专用结构化结果(避免把「路由接受」冒充「文件已删」)。

请求 `cache_cleanup.payload`:

| 字段 | 类型 | 语义 |
|---|---|---|
| `request_id` | string | **幂等键**。已完成的销毁性 request_id 重复请求返回原终态结果,绝不二次删除。 |
| `mode` | `"unreferenced"` \| `"selected"` | 全部未引用 / 指定若干。 |
| `item_ids` | string[] | 仅 `selected`。**只接受 item ID,不接受路径。** |
| `dry_run` | bool | true=仅规划,回候选,**不动磁盘/索引**。 |
| `expected_push_id` | string | 可选;应用后清理时必填。与当前采纳代次不符→整单 `generation_mismatch`,不删任何文件。 |
| `reason` | `manual`\|`after_playlist_replace`\|`quota` | 触发来源。 |

结果 `cache_cleanup_result.payload`:

```json
{
  "request_id":"...", "device_id":"...", "ok":true, "error":"",
  "dry_run":false, "mode":"unreferenced",
  "expected_push_id":"...", "observed_push_id":"...",
  "deleted":[ {"item_id":"x","content_key":"sha256:...","bytes":1234} ],
  "skipped":[ {"item_id":"y","reason":"active|prepared|playing|last_task|inflight|shared_content|not_found|pinned"} ],
  "failed":[ {"item_id":"z","reason":"delete_failed"} ],
  "freed_bytes":1234,
  "summary_after":{"ready_items":2,"total_bytes":1000,"reclaimable_bytes":0}
}
```

**保护并集(硬约束,两端等价)**:当前播放源、active 节目单、已 prepare 未切换代次、
有效 `last_task`/恢复态、下载/校验中/`.part`、显式 pin,以及**被另一受保护 item 引用的
共享物理内容**都不可删。历史节目单元数据**单独**不再永久固定媒体(根因修复:解耦
playlist 元数据保留与媒体硬引用)。

**代次失败关闭(fail-closed)**:`expected_push_id` 在**规划前**校验(不符→`generation_mismatch`);
提交阶段在清理同步边界内**再次**读取当前代次,若已变化→`generation_changed`,**不删任何陈旧文件**。
plan/dry-run 与 commit 用**同一候选规划器**。

**幂等 + 有界日志**:`request_id` 的终态结果记入有界日志(FIFO 上限,实现内定,当前 128 条),
重复请求原样返回、`idempotent_replay:true`;dry-run 非销毁、不记账。

**错误区分**:`not_found`(文件已不在)、`delete_failed`(删除失败)、各保护原因彼此独立,
不混为一类。`freed_bytes` 按物理 `content_key` 只计一次(多 item 共享同一 blob 不重复计)。

**兼容 / 转发(Phase B 落地)**:broker 只允许 `cache_cleanup` controller→player、
`cache_cleanup_result` player→controller,并做反伪造角色校验;P2P 显式处理两种入站类型。
未支持 `cache_cleanup_v1` 的老播放端:控制端禁用清理按钮并提示升级。

## 28. `cache_inventory` / `cache_inventory_result` (`cache_inventory_v1`,可选详情)

用户打开设备缓存详情时才请求;回包每项含
`item_id / content_key / bytes / state / protection_reasons / last_access_ms`。
避免每 1–2s 状态帧传完整清单。方向与角色校验同 §27。

## 29. 结构化健康 (`structured_health_v1`,可选)

`status.health` 结构化上报,替代让控制端解析诊断文本:

```json
"health": {
  "root_daemon": {"state":"ready|uid_missing|unreachable|not_supported","detail":"..."},
  "transport": {"application_ready": true, "last_close_code": 1002, "last_close_reason":"..."}
}
```

老设备无该字段时控制端降级为 legacy/incomplete,**不误判为一致或健康**。
