#!/usr/bin/env bash
# Teste de mutação do filtro de saída: cada mutante do arquivo de regras DEVE fazer o harness (run-tests.bash) falhar. Se um sobreviver, a
# prova tem um buraco. Roda só em netns descartáveis (via run-tests.bash), como root. Sem Java: o Python já cobre as mutações.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
RULES="$HERE/../empiremuse-egress.nft"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
survivors=0
killed=0
errors=0

mutant() { # mutant NOME 'texto antigo' 'texto novo'
    local name="$1" out rc
    python3 - "$RULES" "$WORK/$name.nft" "$2" "$3" <<'PYEOF'
import sys

src, dst, old, new = sys.argv[1:5]
text = open(src, encoding="utf-8").read()
if old not in text:
    sys.exit("o trecho a alterar não existe no arquivo de regras: " + old)
open(dst, "w", encoding="utf-8").write(text.replace(old, new, 1))
PYEOF
    if [ $? -ne 0 ]; then
        echo "  ERRO  $name: mutação inválida (viraria um no-op)"
        errors=$((errors + 1))
        return
    fi
    out="$(RULES_FILE="$WORK/$name.nft" STOP_AT_FIRST_FAIL=1 bash "$HERE/run-tests.bash" 2>&1)"
    rc=$?
    if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -q "FALHA"; then
        killed=$((killed + 1))
        echo "  morto $name ($(printf '%s' "$out" | grep -m1 FALHA | sed 's/^ *//' | cut -c1-110))"
    elif [ "$rc" -eq 2 ]; then
        # 2 = erro de preparação (topologia, ferramenta, regras que nem carregam): NÃO é um mutante morto e reprova a suíte.
        errors=$((errors + 1))
        echo "  ERRO DE PREPARAÇÃO $name: $(printf '%s' "$out" | tail -3 | tr '\n' ' ' | cut -c1-160)"
    else
        survivors=$((survivors + 1))
        echo "  SOBREVIVEU $name (código $rc)"
    fi
}

echo "== mutantes das regras (cada um tem de ser morto)"
mutant m1-sem-fib-local '        fib daddr type local counter jump $deny_chain' '        # removido'
mutant m2-sem-deny6 '        ip6 daddr @deny6 counter jump $deny_chain' '        # removido'
mutant m3-enforce-aceita $'        meta l4proto tcp reject with tcp reset\n        reject with icmpx type admin-prohibited' '        accept'
mutant m4-dns-todas-as-portas 'th dport 53 accept comment "dns"' 'accept comment "dns"'
mutant m5-sem-multicast '198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4' '198.18.0.0/15, 240.0.0.0/4'
mutant m6-despacho-por-diferente 'meta skuid $bot_uid jump bot_out' $'meta skuid != $bot_uid accept\n        jump bot_out'
mutant m7-enforce-drop $'        meta l4proto tcp reject with tcp reset\n        reject with icmpx type admin-prohibited' '        drop'
mutant m8-sem-cgnat '100.64.0.0/10, 127.0.0.0/8' '127.0.0.0/8'
mutant m9-sem-site-local '2001::/32, 2002::/16, fc00::/7, fe80::/10, fec0::/10, ff00::/8' '2001::/32, 2002::/16, fc00::/7, fe80::/10, ff00::/8'
mutant m10-sem-6to4-anycast '192.0.0.0/24, 192.88.99.0/24, 192.168.0.0/16' '192.0.0.0/24, 192.168.0.0/16'
mutant m11-loopback-inteiro 'ip daddr 127.0.0.1 tcp dport { $lavalink_port, $bot_web_port }' 'ip daddr 127.0.0.0/8 tcp dport { $lavalink_port, $bot_web_port }'
mutant m13-tabela-dormant 'table inet empiremuse_egress {' $'table inet empiremuse_egress {\n    flags dormant'
mutant m12-sem-extra-no-conjunto '        ip daddr . tcp dport @allow_loopback_tcp accept comment "extra"' '        # removido'

echo
echo "resultado: $killed morto(s), $survivors sobrevivente(s), $errors erro(s) de preparação"
[ "$survivors" -eq 0 ] && [ "$errors" -eq 0 ]
