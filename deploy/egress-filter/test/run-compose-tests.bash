#!/usr/bin/env bash
# Prova do filtro de saída do modo compose (empiremuse-egress-compose.nft e check-egress-compose.py) em namespaces DESCARTÁVEIS. Precisa de root.
# REGRA: o script se reexecuta num namespace de rede e de montagem novos (`unshare -n -m`) e só então cria pontes e regras; tudo some quando ele
# termina. O namespace novo faz o papel do HOST; cada container é um namespace ligado a uma ponte por veth. Nenhum Docker é usado aqui.
#   RULES_FILE            só para o teste de mutação
#   STOP_AT_FIRST_FAIL=1  sai na primeira falha (mutation-compose-tests.bash)
#   BR_NETFILTER=require  exige também os casos com br_netfilter (só no CI: carregar o módulo muda o host). Sem ele, esses casos são PULADOS e o
#                         resultado diz isso.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" -eq 0 ] || { echo "precisa de root (namespaces descartáveis)"; exit 2; }
for tool in ip nft python3 unshare sysctl; do command -v "$tool" > /dev/null || { echo "falta $tool"; exit 2; }; done
if [ "${EGRESS_COMPOSE_ISOLATED:-}" != 1 ]; then
    EGRESS_COMPOSE_ISOLATED=1 exec unshare -n -m --propagation private bash "$HERE/$(basename "$0")" "$@"
fi
# Trava de segurança: se houver qualquer interface ativa além de lo, este NÃO é o namespace vazio que o unshare criou.
[ "$(ip -o link show up | grep -vc ': lo:')" -eq 0 ] || { echo "o namespace não está vazio; nada foi feito"; exit 2; }
mount -t tmpfs none /run/. || exit 2

RULES="${RULES_FILE:-$HERE/../empiremuse-egress-compose.nft}"
CHECK="$HERE/../check-egress-compose.py"
WORK="$(mktemp -d)"
RUNTIME="$WORK/runtime"
mkdir -p "$WORK/etc" "$RUNTIME"
failures=0
n_ok=0
skipped=0
PHASE=prep # prep: erro de topologia ou carga sai com 2; filter: falha de asserção sai com 1 (só o 1 conta como mutante morto)
trap 'kill $(jobs -p) 2> /dev/null; rm -rf "$WORK"' EXIT
# Sem systemd neste namespace: o check recebe um systemctl que responde "Docker parado". A montagem só existe aqui dentro.
printf '#!/bin/sh\necho LoadState=loaded\necho ActiveState=inactive\n' > "$WORK/systemctl"
chmod 755 "$WORK/systemctl"
mount --bind "$WORK/systemctl" "$(readlink -f "$(command -v systemctl)")" || exit 2

BOT_DEFAULT=02:45:4d:00:00:01
BOT_PROXY=02:45:4d:00:00:02
DB_MAC=02:45:4d:00:00:03

# ---------- topologia ----------
# br-def (rede do projeto: bot e mongo), br-prx (rede compartilhada: bot e vizinho), br-out (rede de outro projeto) e wan0 (internet).
sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1 net.ipv6.conf.default.accept_dad=0
ip link set lo up
bridge() { # bridge NOME V4/24 V6/64
    ip link add "$1" type bridge && ip link set "$1" up && ip addr add "$2" dev "$1" && ip -6 addr add "$3" dev "$1" nodad
}
bridge br-def 10.88.0.1/24 2001:db8:a::1/64 || exit 2
bridge br-prx 10.87.0.1/24 fd00:87::1/64 || exit 2
bridge br-out 10.89.0.1/24 2001:db8:c::1/64 || exit 2
ip addr add 198.51.100.1/24 dev br-out # sub-rede de ponte que NÃO está nas faixas negadas
box() { ip netns add "$1" && ip -n "$1" link set lo up; }
plug() { # plug NETNS INTERFACE PONTE|- V4/24 V6/64 [MAC]
    local host_side="v$1$2"
    ip link add "$host_side" type veth peer name "$2" netns "$1" || return 1
    [ -z "${6:-}" ] || ip -n "$1" link set "$2" address "$6"
    [ "$3" = - ] || ip link set "$host_side" master "$3"
    ip link set "$host_side" up
    ip -n "$1" link set "$2" up
    ip -n "$1" addr add "$4" dev "$2"
    ip -n "$1" -6 addr add "$5" dev "$2" nodad
}
for n in bot viz mon out net; do box "$n" || exit 2; done
plug bot eth0 br-def 10.88.0.2/24 2001:db8:a::2/64 "$BOT_DEFAULT" || exit 2
plug bot eth1 br-prx 10.87.0.2/24 fd00:87::2/64 "$BOT_PROXY" || exit 2
plug viz eth0 br-prx 10.87.0.3/24 fd00:87::3/64 || exit 2
plug mon eth0 br-def 10.88.0.4/24 2001:db8:a::4/64 "$DB_MAC" || exit 2
plug out eth0 br-out 10.89.0.3/24 2001:db8:c::3/64 || exit 2
ip -n out addr add 198.51.100.3/24 dev eth0
plug net eth0 - 192.0.2.10/24 2001:db8:b::10/64 || exit 2
ip link set vneteth0 down && ip link set vneteth0 name wan0 && ip link set wan0 up
ip addr add 192.0.2.1/24 dev wan0
ip -6 addr add 2001:db8:b::1/64 dev wan0 nodad
routes() { ip -n "$1" route replace default via "$2"; ip -n "$1" -6 route replace default via "$3"; }
routes bot 10.88.0.1 2001:db8:a::1
routes viz 10.87.0.1 fd00:87::1
routes mon 10.88.0.1 2001:db8:a::1
routes out 10.89.0.1 2001:db8:c::1
routes net 192.0.2.1 2001:db8:b::1
# Destinos internos "do outro lado" do host: rede local, metadados de nuvem e ULA.
for a in 10.9.9.9 169.254.169.254 192.168.1.1; do
    ip -n net addr add "$a/32" dev lo
    ip route add "$a/32" via 192.0.2.10
done
ip -n net -6 addr add fd00:99::9/128 dev lo nodad
ip -6 route add fd00:99::9/128 via 2001:db8:b::10
# Porta publicada por outro container no IP público do host, como o Docker faz (DNAT no prerouting).
nft -f - << 'NFT' || exit 2
table ip teste_dnat {
    chain prerouting {
        type nat hook prerouting priority dstnat; policy accept;
        ip daddr 192.0.2.1 tcp dport 8443 dnat to 10.89.0.3:80
    }
}
NFT

server() { local ns="$1"; shift; ip netns exec "$ns" python3 "$HERE/server.py" "$@" & }
server bot tcp:10.88.0.2:6000 tcp:10.87.0.2:6000 "tcp:[fd00:87::2]:6000"
server viz tcp:10.87.0.3:80 tcp:10.87.0.3:53 udp:10.87.0.3:53 udp:10.87.0.3:5353 "tcp:[fd00:87::3]:80"
server mon tcp:10.88.0.4:27017 tcp:10.88.0.4:22 udp:10.88.0.4:27017 "tcp:[2001:db8:a::4]:27017" "tcp:[2001:db8:a::4]:22"
server out tcp:10.89.0.3:80 tcp:198.51.100.3:80 "tcp:[2001:db8:c::3]:80"
server net tcp:192.0.2.10:443 udp:192.0.2.10:443 "tcp:[2001:db8:b::10]:443" tcp:10.9.9.9:443 udp:10.9.9.9:53 tcp:169.254.169.254:80 \
    tcp:192.168.1.1:53 udp:192.168.1.1:53 tcp:192.168.1.1:80 "tcp:[fd00:99::9]:443"
python3 "$HERE/server.py" tcp:10.88.0.1:2375 tcp:10.87.0.1:2375 udp:10.88.0.1:53 tcp:192.0.2.1:22 "tcp:[2001:db8:a::1]:2375" "tcp:[2001:db8:b::1]:22" &

wait_listen() { # wait_listen NETNS|- PORTA
    local i
    for i in $(seq 1 100); do
        if [ "$1" = - ]; then ss -H -ltn "sport = :$2"; else ip netns exec "$1" ss -H -ltn "sport = :$2"; fi | grep -q . && return 0
        sleep 0.05
    done
    echo "tempo esgotado esperando a porta $2 em $1 (tentativas: $i)"
    exit 2
}
wait_listen bot 6000; wait_listen viz 80; wait_listen mon 27017; wait_listen out 80; wait_listen net 443; wait_listen - 2375; wait_listen - 22

# ---------- ajudantes ----------
result() { # result RÓTULO ESPERADO(allow|deny) OBTIDO
    case "$2:$3" in
        allow:OK | deny:BLOCKED*)
            n_ok=$((n_ok + 1))
            printf '  ok    %-5s %s\n' "$2" "$1"
            return
            ;;
    esac
    failures=$((failures + 1))
    printf '  FALHA %-5s %s (obtido: %s)\n' "$2" "$1" "$3"
    [ "${STOP_AT_FIRST_FAIL:-0}" = 1 ] || return
    [ "$PHASE" = prep ] && exit 2
    exit 1
}
from() { ip netns exec "$1" python3 "$HERE/client.py" "${@:2}" 2> /dev/null | tail -1; } # from NETNS MODO DESTINO PORTA
truth() { if "${@:2}" > /dev/null 2>&1; then result "$1" allow OK; else result "$1" allow FALHA; fi; }     # o comando tem de dar certo
falsehood() { if "${@:2}" > /dev/null 2>&1; then result "$1" deny OK; else result "$1" deny BLOCKED; fi; } # o comando tem de falhar
group() { # group ESPERADO PREFIXO caso...   (caso: "rótulo|netns modo destino porta")
    local want="$1" prefix="$2" entry label
    shift 2
    for entry in "$@"; do
        label="${entry%%|*}"
        local -a argv
        read -ra argv <<< "${entry#*|}"
        result "$prefix$label" "$want" "$(from "${argv[@]}")"
    done
}
load() { # load CADEIA_DE_VEREDITO [MONGO] [DNS] [UPLINK]   carrega as regras com estas variáveis
    sed -e "s/^define deny_chain = .*/define deny_chain = $1/" \
        -e "s/^define mongo_macs = .*/define mongo_macs = { ${2:-00:00:00:00:00:00} }/" \
        -e "s/^define dns_servers4 = .*/define dns_servers4 = { ${3:-0.0.0.0} }/" \
        -e "s/^define uplink_bridges = .*/define uplink_bridges = { \"${4:-nenhuma}\" }/" \
        "$HERE/../egress-compose-vars.nft.example" > "$WORK/etc/egress-compose-vars.nft"
    nft -I "$WORK/etc" -f "${LOAD_FILE:-$RULES}" || { echo "ERRO ao carregar as regras (preparação)"; exit 2; }
}
check() { python3 -I "$CHECK" "$@" --directory "$RUNTIME" --docker /bin/false; }
refuses() { # refuses RÓTULO MOTIVO   o publish tem de reprovar, e por este motivo
    local out
    if out="$(check publish 2>&1)"; then result "check reprova: $1" deny OK; return; fi
    if printf '%s' "$out" | grep -qF -- "$2"; then result "check reprova: $1" deny BLOCKED; else result "check reprova: $1 (motivo: ${out:0:160})" allow FALHA; fi
}

ALLOW=(
    "internet v4|bot tcp 192.0.2.10 443"
    "internet v6|bot tcp 2001:db8:b::10 443"
    "internet UDP (voz do Discord)|bot udp 192.0.2.10 443"
    "vizinho chega no bot:6000 e a resposta volta (Traefik)|viz tcp 10.87.0.2 6000"
    "vizinho chega no bot:6000 por IPv6|viz tcp fd00:87::2 6000"
    "outro projeto chega no bot:6000 (por roteamento)|out tcp 10.88.0.2 6000"
    "container que não é o bot alcança o host|viz tcp 10.87.0.1 2375"
    "container que não é o bot alcança outra ponte|viz tcp 10.89.0.3 80"
    "container que não é o bot alcança o vizinho|mon tcp 10.88.0.2 6000"
)
DB_ALLOW=("mongo:27017|bot tcp 10.88.0.4 27017" "mongo:27017 por IPv6|bot tcp 2001:db8:a::4 27017")
DNS_ALLOW=("resolvedor privado TCP|bot tcp 192.168.1.1 53" "resolvedor privado UDP|bot udp 192.168.1.1 53")
NEIGHBOR_DNS_ALLOW=("resolvedor na mesma ponte TCP|bot tcp 10.87.0.3 53" "resolvedor na mesma ponte UDP|bot udp 10.87.0.3 53")
NEIGHBOR_DNS_DENY=(
    "resolvedor na mesma ponte em outra porta|bot tcp 10.87.0.3 80"
    "resolvedor na mesma ponte em outra porta por UDP|bot udp 10.87.0.3 5353"
    "outro vizinho na 22, com o resolvedor liberado|bot tcp 10.88.0.4 22"
)
DENY=(
    "vizinho da mesma ponte|bot tcp 10.87.0.3 80"
    "vizinho da mesma ponte por IPv6|bot tcp fd00:87::3 80"
    "vizinho da mesma ponte por UDP|bot udp 10.87.0.3 53"
    "mongo em outra porta|bot tcp 10.88.0.4 22"
    "mongo em outra porta por IPv6|bot tcp 2001:db8:a::4 22"
    "mongo na 27017 por UDP|bot udp 10.88.0.4 27017"
    "outra ponte|bot tcp 10.89.0.3 80"
    "outra ponte com sub-rede fora das faixas negadas|bot tcp 198.51.100.3 80"
    "outra ponte com IPv6 global|bot tcp 2001:db8:c::3 80"
    "porta publicada por outro container no IP público do host|bot tcp 192.0.2.1 8443"
    "gateway da ponte (host)|bot tcp 10.88.0.1 2375"
    "gateway da outra rede do bot (host)|bot tcp 10.87.0.1 2375"
    "host por UDP|bot udp 10.88.0.1 53"
    "host por IPv6|bot tcp 2001:db8:a::1 2375"
    "IP público do host|bot tcp 192.0.2.1 22"
    "IPv6 público do host|bot tcp 2001:db8:b::1 22"
    "rede local 10.9.9.9|bot tcp 10.9.9.9 443"
    "rede local por UDP|bot udp 10.9.9.9 53"
    "metadados 169.254.169.254|bot tcp 169.254.169.254 80"
    "ULA fd00:99::9|bot tcp fd00:99::9 443"
    "resolvedor privado em outra porta|bot tcp 192.168.1.1 80"
    "IPv4 mapeado ::ffff:10.9.9.9|bot tcp ::ffff:10.9.9.9 443"
)

echo "== 0. sem o filtro: todos os casos são alcançáveis (nenhum caso negado passa vazio)"
group allow "sem filtro: " "${ALLOW[@]}" "${DB_ALLOW[@]}" "${DNS_ALLOW[@]}" "${DENY[@]}" "${NEIGHBOR_DNS_ALLOW[@]}" "${NEIGHBOR_DNS_DENY[@]}"
[ "$failures" -eq 0 ] || { echo "a topologia de teste está errada"; exit 2; }
PHASE=filter

echo "== 1. recusa, sem exceções"
load deny_enforce
group allow "" "${ALLOW[@]}"
group deny "" "${DENY[@]}" "${DB_ALLOW[@]}" "${DNS_ALLOW[@]}" "${NEIGHBOR_DNS_ALLOW[@]}"
refused() { [ "$(from bot tcp "$1" "$2")" = BLOCKED:ConnectionRefusedError ]; }
truth "outra ponte é recusada na hora, sem esperar o timeout" refused 10.89.0.3 80
truth "o host é recusado na hora, sem esperar o timeout" refused 10.88.0.1 2375
flush_neighbors() { ip -6 neigh flush all; ip neigh flush all; ip -n bot -6 neigh flush all; ip -n bot neigh flush all; }
flush_neighbors 2> /dev/null
result "ARP com o cache limpo" allow "$(from bot tcp 192.0.2.10 443)"
result "Neighbor Discovery com o cache limpo" allow "$(from bot tcp 2001:db8:b::10 443)"

echo "== 2. recusa, com as exceções do mongo e do resolvedor"
load deny_enforce "$DB_MAC" 192.168.1.1
group allow "" "${ALLOW[@]}" "${DB_ALLOW[@]}" "${DNS_ALLOW[@]}"
group deny "" "${DENY[@]}"
ip -n bot -6 neigh flush all 2> /dev/null
result "Neighbor Discovery entre vizinhos da ponte (mongo por IPv6)" allow "$(from bot tcp 2001:db8:a::4 27017)"

neighbor_dns() { # neighbor_dns PREFIXO   o resolvedor é um container da mesma ponte: só a porta 53 dele passa
    load deny_enforce "" 10.87.0.3
    group allow "$1" "${NEIGHBOR_DNS_ALLOW[@]}"
    group deny "$1" "${NEIGHBOR_DNS_DENY[@]}"
}
neighbor_dns ""

echo "== 3. br_netfilter (os quadros da ponte também passam pelos ganchos inet)"
if [ -e /proc/sys/net/bridge/bridge-nf-call-iptables ]; then
    for value in 0 1; do
        sysctl -qw "net.bridge.bridge-nf-call-iptables=$value" "net.bridge.bridge-nf-call-ip6tables=$value"
        flush_neighbors 2> /dev/null
        load deny_enforce "$DB_MAC" 192.168.1.1
        group allow "br_netfilter=$value: " "${ALLOW[@]}" "${DB_ALLOW[@]}"
        group deny "br_netfilter=$value: " "${DENY[@]}"
        neighbor_dns "br_netfilter=$value: "
    done
elif [ "${BR_NETFILTER:-}" = require ]; then
    result "br_netfilter disponível (exigido por BR_NETFILTER=require)" allow AUSENTE
else
    skipped=1
    echo "  PULADO: o módulo br_netfilter não está carregado e este script não o carrega"
fi

echo "== 4. host que sai para a internet por uma ponte"
ip link add br-wan type bridge && ip link set br-wan up && ip addr flush dev wan0 && ip link set wan0 master br-wan
ip addr add 192.0.2.1/24 dev br-wan
load deny_enforce
result "ponte de uplink não declarada: a internet é negada" deny "$(from bot tcp 192.0.2.10 443)"
load deny_enforce "" "" br-wan
result "ponte de uplink declarada: a internet passa" allow "$(from bot tcp 192.0.2.10 443)"
result "ponte de uplink declarada: outra ponte continua negada" deny "$(from bot tcp 198.51.100.3 80)"

echo "== 5. observação"
load deny_observe
result "observação: o vizinho passa" allow "$(from bot tcp 10.87.0.3 80)"
result "observação: o host passa" allow "$(from bot tcp 10.88.0.1 2375)"
seen() { nft list set "$1" empiremuse_egress_compose seen4 | grep -qF "$2 . $3"; }
truth "observação: o vizinho foi registrado na tabela bridge" seen bridge 10.87.0.3 80
truth "observação: o host foi registrado na tabela inet" seen inet 10.88.0.1 2375

echo "== 6. check-egress-compose.py"
LOCK="$RUNTIME/trava.json"
SNAP="$RUNTIME/retrato.json"
truth "publish aceita o modo observação" check publish
falsehood "na observação não há trava" test -e "$LOCK"
falsehood "o vigia reprova a observação" check watch --state "$RUNTIME/falhas" --failures-to-fail 1
load deny_enforce "$DB_MAC" 192.168.1.1
mkdir "$LOCK" # o Docker cria uma PASTA quando o volume é escrito na forma curta
truth "publish aceita o modo que recusa, com as exceções" check publish
truth "a trava é um arquivo 0444" test "$(stat -c '%a %F' "$LOCK")" = "444 regular file"
truth "a trava traz os MACs da tabela viva" python3 -c "import json,sys; sys.exit(json.load(open('$LOCK')) != {'version': 1, 'macs': ['$BOT_DEFAULT', '$BOT_PROXY']})"
truth "o retrato é 0600" test "$(stat -c %a "$SNAP")" = 600
truth "o vigia aprova" check watch --state "$RUNTIME/falhas" --failures-to-fail 1
from bot tcp 10.89.0.3 80 > /dev/null
from bot tcp 10.87.0.3 80 > /dev/null
truth "contadores e registros mexendo não são diferença" check watch --state "$RUNTIME/falhas" --failures-to-fail 1
nft delete table bridge empiremuse_egress_compose
truth "vigia sem a tabela bridge: a 1a falha ainda não age" check watch --state "$RUNTIME/falhas"
falsehood "vigia sem a tabela bridge: a 2a falha seguida age" check watch --state "$RUNTIME/falhas"
falsehood "publish reprova sem a tabela bridge" check publish
falsehood "publish reprovado retira a trava" test -e "$LOCK"
falsehood "publish reprovado remove também a tabela inet" nft list table inet empiremuse_egress_compose
load deny_enforce
truth "publish recria a trava depois da correção" check publish
truth "retire" check retire
falsehood "retire apaga a trava" test -e "$LOCK"
falsehood "retire remove a tabela inet" nft list table inet empiremuse_egress_compose
falsehood "retire remove a tabela bridge" nft list table bridge empiremuse_egress_compose
truth "retire não mexe em outra tabela" nft list table ip teste_dnat
truth "retire de novo não falha" check retire

altered() { # altered RÓTULO MOTIVO 'texto antigo' 'texto novo' [VEZES]   o check tem de reprovar a tabela alterada, por este motivo
    python3 - "$RULES" "$WORK/alterado.nft" "$3" "$4" "${5:-1}" << 'PY' || { echo "ERRO de preparação: alteração inválida ($1)"; exit 2; }
import sys

src, dst, old, new, times = sys.argv[1:6]
text = open(src, encoding="utf-8").read()
if old not in text:
    sys.exit("o trecho a alterar não existe no arquivo de regras: " + old)
open(dst, "w", encoding="utf-8").write(text.replace(old, new, int(times)))
PY
    LOAD_FILE="$WORK/alterado.nft" load deny_enforce
    refuses "$1" "$2"
}
if [ -n "${RULES_FILE:-}" ]; then
    echo "-- alterações do check: PULADAS com RULES_FILE (as regras já são um mutante)"
else
    altered "accept extra" "(bot_forward)" '        ip daddr @dns4' $'        ip daddr 10.9.9.9 accept\n        ip daddr @dns4'
    altered "regra faltando" "(bot_input)" '        counter jump $deny_chain' ''
    altered "negação para a outra cadeia" "(bot_forward)" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 counter jump deny_observe'
    altered "negação estreitada" "(bot_forward)" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 tcp dport 80 counter jump $deny_chain'
    altered "negação com limite" "(bot_forward)" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 limit rate 1/second counter jump $deny_chain'
    altered "exceção do mongo sem a porta" "(bot_forward)" 'ether daddr @mongo_mac tcp dport 27017 accept' 'ether daddr @mongo_mac accept'
    altered "despacho pelo MAC de destino" "tabela inet não são exatamente as esperadas (forward)" 'ether saddr @bot_mac jump bot_forward' 'ether daddr @bot_mac jump bot_forward'
    altered "SYN sem máscara" "(bot_neighbor)" 'tcp flags & (syn | ack) == syn counter' 'tcp flags syn counter'
    altered "prioridade trocada" "a cadeia inet input não tem o gancho, a prioridade" 'hook input priority filter - 10' 'hook input priority 300'
    altered "política trocada" "a cadeia bridge forward não tem o gancho, a prioridade" 'hook forward priority filter; policy accept' 'hook forward priority filter; policy drop'
    altered "tabela dormant" "a tabela bridge tem flags" 'table bridge empiremuse_egress_compose {' $'table bridge empiremuse_egress_compose {\n    flags dormant'
    altered "faixa removida" "deny4 não cobre 192.168.0.0/16" '192.168.0.0/16, 198.18.0.0/15' '198.18.0.0/15'
    altered "MACs do bot com validade" "o conjunto inet bot_mac não tem o tipo" $'        type ether_addr\n        elements = $bot_macs' $'        type ether_addr\n        timeout 1h\n        elements = $bot_macs'
    altered "MACs do bot diferentes entre as tabelas" "bot_mac difere entre as tabelas" 'elements = $bot_macs' 'elements = { 02:45:4d:00:00:09 }'
    altered "MAC do bot zerado" "bot_macs: 00:00:00:00:00:00" 'elements = $bot_macs' 'elements = { 00:00:00:00:00:00 }' 2
    altered "resolvedor diferente entre as tabelas" "dns4 difere entre as tabelas" 'elements = $dns_servers4' 'elements = { 192.168.1.1 }'
    altered "DNS da ponte em outra porta" "(bot_neighbor)" $'27017 accept\n        ip daddr @dns4 meta l4proto { tcp, udp } th dport 53 accept\n        ip daddr . th' $'27017 accept\n        ip daddr @dns4 meta l4proto { tcp, udp } th dport 80 accept\n        ip daddr . th'
    altered "cadeia a mais" "as cadeias da tabela inet" '    chain forward {' $'    chain outra {\n    }\n    chain forward {'
    altered "cadeia que recusa trocada na ponte" "(deny_enforce)" $'    chain deny_enforce {\n        drop' $'    chain deny_enforce {\n        accept'
    syn='        tcp flags & (syn | ack) == syn counter jump '
    rest=$'\n        meta l4proto tcp accept\n        limit rate 30/minute burst 30 packets log prefix "empiremuse-egress-compose vizinho: " level info\n        counter jump '
    altered "observação na ponte e recusa no inet" "estão em modos diferentes" "$syn\$deny_chain$rest\$deny_chain" "${syn}deny_observe${rest}deny_observe"
    variable() { # variable RÓTULO MOTIVO MONGO DNS UPLINK   o check tem de reprovar a variável, por este motivo
        load deny_enforce "$3" "$4" "$5"
        refuses "$1" "$2"
    }
    variable "MAC do mongo no prefixo do Docker" "fora do prefixo 02:42" 02:42:ac:11:00:02 "" ""
    variable "MAC do mongo igual ao do bot" "aparece como bot e como mongo" "$BOT_DEFAULT" "" ""
    variable "ponte do Docker como uplink" "uma ponte do Docker (br-0123456789ab)" "" "" br-0123456789ab
    variable "docker0 como uplink" "uma ponte do Docker (docker0)" "" "" docker0
fi

echo
[ "$skipped" -eq 0 ] || echo "ATENÇÃO: os casos com br_netfilter foram PULADOS"
echo "resultado: $n_ok ok, $failures falha(s)"
[ "$failures" -eq 0 ]
