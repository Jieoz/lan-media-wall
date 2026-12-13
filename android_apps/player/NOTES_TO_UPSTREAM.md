# Notes to upstream — Android player

Observations from implementing the Android被控端 against `protocol_spec.md` v1.1
and the existing `broker/` + `windows_player/`. None block the Android player
(it is spec-compliant and degrades gracefully), but they affect cross-end v1.1
behavior and are worth a look on the broker side.

## 1. Session identity (`prepare` → `ready` → `play_at`)

R2 now receives the broker's explicit `prepare_id` and `sync_session_id`,
echoes both in `ready`, and rejects a late `play_at` unless its playlist,
push and current prepare session still match. P2P uses the same identity rule.
The legacy group/playlist fallback remains only for frames from older senders.

The broker's forwarded envelope can have a new transport `msg_id`; the payload
IDs identify the originating controller `prepare` session. This distinction is
intentional and is covered by the cross-end contract tests.

## 2. Connection and cancellation ownership

A transport rebuild retires the old prepare and binds asynchronous replies to
the originating link. Stop, clear, replacement, navigation and cancellation
also invalidate the pending start before persistence can be updated.

## 3. `time_sync_ack` omits `req_msg_id` (§8.1 v1.1)

§8.1 [v1.1] specifies the broker echo `req_msg_id` (the original `time_sync`
`msg_id`) in `time_sync_ack.payload` to disambiguate same-millisecond `t1`
collisions. `broker/clock.py::build_time_sync_ack_payload` returns only
`{t1,t2,t3}`.

- Android impact: none in practice — we correlate by `t1` (the documented
  backward-compatible fallback), same as `windows_player`. This remains a
  non-blocking additive follow-up if same-ms collisions become a concern.

---

The session-identity and cancellation items above are implemented and covered
by the Android, Controller, Broker and Windows R2 regression suites. The
remaining note is only the independent `time_sync_ack.req_msg_id` additive
field, not a playback correctness blocker.

## 4. §17 derived keys (v1.3) — downlink verification gap when end holds no PSK

**Context.** §17.4 (hard constraint) says ends no longer hold the PSK: the QR
carries only the end's own `dk` (= `HMAC(PSK, own_identity)`) + `id`. The broker
holds the PSK and verifies each end's *uplink* by deriving that end's key from
the frame's `from` — uplink leak-isolation works perfectly with a dk-only end.

**The gap.** For the *downlink* (broker → player) the player must verify frames
with `from="broker"`, i.e. against `HMAC(PSK,"broker")`. A dk-only player can
compute neither the PSK nor the broker's device_key. `broker/pairing.py`
`build_pairing_uri` emits only the end's own `dk`+`id`, never a broker key.

**What this player does (safe, reversible default).**
- Outbound: signs with its own device_key in derived mode — full uplink
  isolation, no PSK needed. ✓ Byte-for-byte equal to `broker/envelope.py`.
- Inbound under `key_mode=derived`:
  - PSK held (global/legacy/manual) → derive per-`from` key and verify
    (matches broker exactly). ✓
  - only a dk held, no key available for the frame's `from` (broker downlink)
    → **fail closed: drop** (accepting an unverifiable signed frame would
    re-open broker spoofing). A pure dk-only + `required` deployment can sign
    but cannot act on broker commands.
- Forward-compat: `PairUri` also parses an optional **`bk`** (broker device_key
  hex); when present the dk-only player verifies broker downlink against it.
  Absent in today's QR, so the fail-closed path applies.

**Ask.** To make dk-only + derived + required fully functional end-to-end, the
pairing URI should also carry the broker's device_key (proposed
`bk=<HMAC(PSK,"broker").hex()>`), or §17 should state ends keep a broker-verify
key. Implemented against the current contract; no change required on other ends.
