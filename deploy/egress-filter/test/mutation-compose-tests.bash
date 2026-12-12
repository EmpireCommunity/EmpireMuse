#!/usr/bin/env bash
# Teste de mutação do filtro do modo compose: cada mutante das regras DEVE fazer o run-compose-tests.bash falhar; se um sobreviver, a prova tem um
# buraco. Roda só em namespaces descartáveis (via run-compose-tests.bash), como root.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
RULES="$HERE/../empiremuse-egress-compose.nft"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
survivors=0
killed=0
errors=0

mutant() { # mutant NOME 'texto antigo' 'texto novo'
    local name="$1" out rc
    python3 - "$RULES" "$WORK/$name.nft" "$2" "$3" << 'PY' || { errors=$((errors + 1)); echo "  ERRO  $name: mutação inválida"; return; }
import sys

src, dst, old, new = sys.argv[1:5]
text = open(src, encoding="utf-8").read()
if old not in text:
    sys.exit("o trecho a alterar não existe no arquivo de regras: " + old)
open(dst, "w", encoding="utf-8").write(text.replace(old, new, 1))
PY
    out="$(RULES_FILE="$WORK/$name.nft" STOP_AT_FIRST_FAIL=1 bash "$HERE/run-compose-tests.bash" 2>&1)"
    rc=$?
    if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -q "FALHA"; then
        killed=$((killed + 1))
        echo "  morto $name ($(printf '%s' "$out" | grep -m1 FALHA | sed 's/^ *//' | cut -c1-110))"
    elif [ "$rc" -eq 2 ]; then
        errors=$((errors + 1)) # erro de preparação não é mutante morto
        echo "  ERRO DE PREPARAÇÃO $name: $(printf '%s' "$out" | tail -3 | tr '\n' ' ' | cut -c1-160)"
    else
        survivors=$((survivors + 1))
        echo "  SOBREVIVEU $name (código $rc)"
    fi
}

echo "== mutantes das regras (cada um tem de ser morto)"
mutant sem-tabela-bridge '        ether saddr @bot_mac jump bot_neighbor' ''
mutant sem-gancho-input '        ether saddr @bot_mac jump bot_input' ''
mutant sem-gancho-forward '        ether saddr @bot_mac jump bot_forward' ''
mutant mac-trocado $'        type ether_addr\n        elements = $bot_macs' $'        type ether_addr\n        elements = { 02:45:4d:00:00:09 }'
mutant sem-nd-no-host $'    chain bot_input {\n        ct state established accept\n        ct state related meta l4proto { icmp, ipv6-icmp } accept\n        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept' $'    chain bot_input {\n        ct state established accept\n        ct state related meta l4proto { icmp, ipv6-icmp } accept'
mutant sem-nd-na-ponte $'        ether type arp accept\n        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept' '        ether type arp accept'
mutant sem-arp '        ether type arp accept' ''
mutant outra-ponte-publica '        meta oifkind "bridge" oifname != @uplink counter jump $deny_chain' ''
mutant sem-deny6 '        ip6 daddr @deny6 counter jump $deny_chain' ''
mutant syn-invertido '        tcp flags & (syn | ack) == syn counter jump $deny_chain' '        tcp flags & (syn | ack) == ack counter jump $deny_chain'
mutant sem-drop-final-na-ponte $'limit rate 30/minute burst 30 packets log prefix "empiremuse-egress-compose vizinho: " level info\n        counter jump $deny_chain' $'limit rate 30/minute burst 30 packets log prefix "empiremuse-egress-compose vizinho: " level info'
mutant dns-sem-porta 'ip daddr @dns4 meta l4proto { tcp, udp } th dport 53 accept' 'ip daddr @dns4 accept'
mutant mongo-so-no-inet $'        ether type arp accept\n        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept\n        ether daddr @mongo_mac tcp dport 27017 accept' $'        ether type arp accept\n        icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } accept'
mutant mongo-so-na-ponte '        ether daddr @mongo_mac tcp dport 27017 accept' ''
mutant dns-so-no-inet $'27017 accept\n        ip daddr @dns4 meta l4proto { tcp, udp } th dport 53 accept\n        ip daddr . th' $'27017 accept\n        ip daddr . th'
mutant dns-sem-porta-na-ponte $'27017 accept\n        ip daddr @dns4 meta l4proto { tcp, udp } th dport 53 accept\n        ip daddr . th' $'27017 accept\n        ip daddr @dns4 accept\n        ip daddr . th'
mutant tabela-dormant 'table inet empiremuse_egress_compose {' $'table inet empiremuse_egress_compose {\n    flags dormant'

echo
echo "resultado: $killed morto(s), $survivors sobrevivente(s), $errors erro(s) de preparação"
[ "$survivors" -eq 0 ] && [ "$errors" -eq 0 ]
