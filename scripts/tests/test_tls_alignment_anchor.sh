#!/usr/bin/env bash
# Build genuine ARM32 ET_EXEC fixtures with the same NDK compiler/linker as the daemon.
# The anchor must pass the real ship gate; an otherwise identical align=1 PT_TLS must fail it.
set -euo pipefail
trap 'echo "TLS fixture check failed on line $LINENO (exit $?)" >&2' ERR
if [ "$#" -ne 2 ]; then
  echo "usage: $0 <armv7a-android-clang> <llvm-readelf>" >&2
  exit 2
fi
CC=$1
READELF=$2
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
GATE="$ROOT/scripts/check_daemon_elf.sh"
ANCHOR="$ROOT/scripts/lmw_tls_alignment_anchor.S"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cat > "$TMP/start.S" <<'ASM'
.syntax unified
.text
.global _start
.type _start, %function
_start:
  mov r7, #1
  mov r0, #0
  svc #0
ASM
cat > "$TMP/underaligned.S" <<'ASM'
.section .tdata,"awT",%progbits
.balign 1
.global deliberately_underaligned_tls
.type deliberately_underaligned_tls,%object
deliberately_underaligned_tls:
  .word 0
.size deliberately_underaligned_tls, .-deliberately_underaligned_tls
ASM

"$CC" -nostdlib -static -fno-PIE -Wl,-e,_start -Wl,-u,lmw_tls_alignment_anchor \
  -o "$TMP/anchor-positive" "$TMP/start.S" "$ANCHOR"
"$CC" -nostdlib -static -fno-PIE -Wl,-e,_start \
  -o "$TMP/anchor-negative" "$TMP/start.S" "$TMP/underaligned.S"

for fixture in anchor-positive anchor-negative; do
  # Read to EOF before matching. An early grep -q exit can close LLVM's stdout.
  "$READELF" -W -h "$TMP/$fixture" > "$TMP/$fixture.header"
  grep -Eq 'Class:[[:space:]]+ELF32' "$TMP/$fixture.header"
  grep -Eq 'Machine:[[:space:]]+ARM$' "$TMP/$fixture.header"
  grep -Eq 'Type:[[:space:]]+EXEC ' "$TMP/$fixture.header"
done
positive_tls="$("$READELF" -W -l "$TMP/anchor-positive" | awk '$1=="TLS"{print $NF}')"
negative_tls="$("$READELF" -W -l "$TMP/anchor-negative" | awk '$1=="TLS"{print $NF}')"
[ "$positive_tls" = 0x40 ] || { echo "anchor PT_TLS expected align 0x40, got $positive_tls" >&2; exit 1; }
[ "$negative_tls" = 0x1 ] || { echo "negative PT_TLS expected align 0x1, got $negative_tls" >&2; exit 1; }
bash "$GATE" "$TMP/anchor-positive"
if bash "$GATE" "$TMP/anchor-negative" >"$TMP/negative.log" 2>&1; then
  echo "ELF gate accepted deliberately underaligned ARM32 PT_TLS" >&2
  exit 1
fi
grep -Fq 'FAIL[tls]: PT_TLS segment aligned 0x1 (=1) < 32' "$TMP/negative.log" || {
  cat "$TMP/negative.log" >&2
  echo "negative fixture failed for a reason other than TLS underalignment" >&2
  exit 1
}
echo "test_tls_alignment_anchor: ARM32 positive align=$positive_tls accepted; negative align=$negative_tls rejected"
