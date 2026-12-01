#!/bin/sh
# Confere que o filtro de saída está carregado e com as regras esperadas. Sai com 1 se não estiver (o bot não deve subir sem ele).
# Uso: check-egress-filter.sh [--enforce] [uid-do-bot]      (--enforce: o modo observação também reprova)
# Na unit do bot: ExecStartPre=+/usr/local/sbin/check-egress-filter.sh --enforce 10001   (o "+" roda com privilégios; o bot não tem CAP_NET_ADMIN).
set -eu
enforce=0
if [ "${1:-}" = "--enforce" ]; then enforce=1; shift; fi
uid="${1:-10001}"
family="inet"
table="empiremuse_egress"

fail() { echo "filtro de saída: $1" >&2; exit 1; }

chain="$(nft list chain "$family" "$table" output 2>/dev/null)" || fail "a tabela $family $table não existe; o bot não sobe sem ela"
for pattern in "meta skuid != $uid accept" "ct state established,related accept" "fib daddr type local" "ip daddr @deny4" "ip6 daddr @deny6"; do
    printf '%s\n' "$chain" | grep -qF -- "$pattern" || fail "regra ausente: $pattern"
done
for set in deny4 deny6; do
    nft list set "$family" "$table" "$set" 2>/dev/null | grep -q "elements" || fail "o conjunto $set está vazio ou ausente"
done
if printf '%s\n' "$chain" | grep -qF "jump deny_observe"; then
    [ "$enforce" -eq 0 ] || fail "MODO OBSERVAÇÃO (deny_observe) ativo, e o início exige o modo que derruba"
    echo "filtro de saída ativo em MODO OBSERVAÇÃO (só conta e registra)"
elif printf '%s\n' "$chain" | grep -qF "jump deny_enforce"; then
    echo "filtro de saída ativo (derruba)"
else
    fail "as regras de negação não saltam para deny_enforce nem deny_observe"
fi
