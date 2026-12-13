# Notes to upstream — broker implementation observations

These notes record protocol observations from the implementation. The R2 session
identity and cancellation items are now reflected in `protocol_spec.md`; only
explicitly marked additive follow-ups remain open.

## 1. Session identity (`prepare` → `ready` → `play_at`)

R2 closes the earlier ambiguity. For a new synchronized session, the broker sets
`prepare_id` and `sync_session_id` to the originating controller `prepare`
`msg_id`; P2P uses the `prepare` envelope `msg_id` for the same identity. The
forwarded broker envelope may have its own transport `msg_id`, but the payload
identity is preserved. Players echo both fields in `ready`, and the broker
matches the authenticated player connection plus the explicit session identity.
The old group/playlist fallback remains only for genuinely legacy frames.

## 2. Stale session handling

Stops, replacement/clear, navigation and transport rebuild retire the local
pending prepare and scheduled start. A late ready, timeout or play_at cannot
consume a newer prime or rewrite recovery state.

## 3. Device status fields

§5.2 says devices carry "a subset of the §5.1 status fields + last_seen" but
doesn't enumerate which. The broker currently forwards the full last `status`
payload plus `device_name`, `group_id`, `last_ip`, `online`, `last_seen`.
Controllers should treat unknown/missing fields defensively.

## 4. `welcome` payload — added `group_id` and `v` for players

§4.2 shows `welcome` with `assigned`, `server_time`, and (for controllers)
`snapshot`. The broker additionally returns `v` (protocol version, per §12
"broker returns v in welcome") and, for players, the authoritative `group_id`
the registry assigned (since §4.1 says "broker is authoritative and may
override"). These are additive optional fields and don't break the contract.

## 5. `time_sync` cadence is player-driven

§8.1 says time_sync runs "on connect + every 30s". The broker responds to every
`time_sync` it receives (stamping t2 at receive, t3 at send) but does not itself
poll players — the player owns the 30s cadence. `time_sync_interval_ms` exists
in config as documentation/forward-compat but the broker is purely reactive here.

---

# v1.2 additions (§13–§15) — ambiguities resolved

These were resolved with the safest backward-compatible default while
implementing the v1.2 broker side. None change the contract.

## 6. `announce` payload field names for topology/auth_mode (§7/§13/§14.5)

§13/§14 say the coordinator declares `auth_mode` and `topology` "in the UDP
`announce.payload`", and §7's announce example carries `broker_hint`, but the
exact key names/extra fields for a *broker-originated* announce aren't spelled
out (the §7 example is a *player* announce with `device_id`/`device_name`).

- **What I did:** the broker's `announce.payload` carries
  `{broker_hint, ws_port, auth_mode, topology}` using those literal key names
  (matching `welcome.payload.auth_mode`/`topology` from §13/§14). It omits the
  player-only `device_id`/`device_name`. Consumers should treat unknown fields
  defensively (already required by §5.1).
- **Suggestion:** add an explicit broker-announce example to §14.5 fixing these
  key names.

## 7. `welcome` gains `auth_mode`, `topology` (and `minor`) (§13/§14)

§4.2/§13/§14 say the coordinator declares `auth_mode` and `topology` in
`welcome.payload`. The broker adds both, plus `minor: 2` (the implemented v1.2
minor; `v` stays `1` per the v1.2 preamble) alongside the existing `v`. Also,
for players, `controllers_online` is included in the initial welcome (it was
already specced in v1.1 §4.2 but wasn't being sent on the first frame). All
additive/optional.

## 8. PSK requirement relaxed for `open`/`optional` (§13)

The v1 broker hard-exited at startup when no PSK was configured. §13 makes a PSK
unnecessary in `open`/`optional`. The broker now only requires a PSK in
`required` mode; otherwise it runs keyless and (per the §13 table) either never
verifies (`open`) or verifies only non-empty sigs (`optional`). This is the
zero-config default and is backward-compatible (an explicit `required` + PSK
reproduces the old strict behavior exactly).

## 9. Pairing URI fixed query params (§15.1)

§15.1 lists `host,port,group,mode,psk?,wss,name?`. Order isn't specified; I emit
them in that listed order, URL-encode every value, omit `psk` entirely in `open`
(and whenever no PSK is set), and encode `wss` as `0`/`1`. Unknown query params
are preserved on parse but should be ignored by consumers (§15.1).

---

# v1.3 additions (§17 derived keys) — ambiguities resolved

Resolved with the safest backward-compatible default; no contract changes.

## 10. `minor` bumped to 3; `welcome`/`announce` gain `key_mode` (§17.3)

`welcome.payload` and the broker `announce.payload` now carry
`key_mode` (`derived`|`global`) alongside the existing `auth_mode`/`topology`,
and `PROTOCOL_MINOR` is `3` (`v` stays `1` per the v1.3 additive preamble). A
peer that omits `key_mode` is read as `global` (§17.3) so pre-v1.3 endpoints
interoperate unchanged.

## 11. Broker *deployment* default is `derived`, but the wire default is `global` (§17.3)

§17.3 says a missing `key_mode` field on the wire → treat as `global`
(backward compat), while `derived` is the "v1.3 default". I split these: a fresh
broker *deployment* defaults `key_mode=derived` (DEFAULTS / `config.example.yaml`),
but the receive-side `normalize_key_mode(missing)` returns `global`. So a new
broker advertises `derived`, yet still reads a silent peer as `global`. This
matches the spec's intent (new deploys isolate; silence = old behaviour).

## 12. Derived-mode startup banner is discovery-only (no key) (§17.4)

The startup pairing QR is broker-wide, but a derived `dk` is per-identity, so a
single broker-wide QR can't carry one endpoint's key without picking an identity.

- **What I did:** in `derived`+signed modes the startup banner URI carries
  `key_mode` but **no key** (discovery-only), and prints a note. Concrete
  per-endpoint codes are minted on demand via
  `pairing.device_pairing_uri(cfg, "player:<id>")`, which embeds that endpoint's
  `dk` + `id` and never the PSK. `global` mode still prints the PSK-bearing QR
  exactly as in v1.2.
- **Suggestion:** §17.4 could note that derived-mode onboarding is inherently
  per-endpoint (one code per device id), unlike the single shared-PSK QR of
  `global`/v1.2 — i.e. the controller/admin UI picks the identity before
  rendering a code.

