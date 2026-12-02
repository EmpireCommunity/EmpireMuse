#!/usr/bin/env bash
# Prova do filtro de saída (deploy/egress-filter) em namespaces de rede DESCARTÁVEIS. Precisa de root e roda no CI (egress-filter.yml).
# REGRA: nenhum nft/ip fora de um netns criado aqui. Todo comando de rede passa por `in_h` ou `in_r`; a limpeza apaga os dois netns.
#
# Topologia: netns H (o "host": o filtro e os clientes ficam aqui) ligado por veth ao netns R (o "resto do mundo", dono de todos os
# endereços de destino). O arquivo de regras testado é o MESMO de produção (../empiremuse-egress.nft); só as variáveis mudam.
#   Variáveis opcionais: JAVA_BIN (java para os clientes Java), JAVA_CLASSES (diretório com Client.class compilado),
#   RULES_FILE (só para o teste de mutação), STOP_AT_FIRST_FAIL=1 (sai na primeira falha; usado pelo mutation-tests.bash).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
RULES="${RULES_FILE:-$HERE/../empiremuse-egress.nft}"
CHECK="$HERE/../check-egress-filter.py"
NS_H="egress-test-h"
NS_R="egress-test-r"
BOT_UID=10001
OTHER_UID=10002
WORK="$(mktemp -d)"
chmod 755 "$WORK"
# Os clientes rodam como outro uid: copia os scripts para um diretório legível por ele (o repositório pode estar sob /root ou /home).
cp "$HERE/client.py" "$HERE/server.py" "$WORK/"
CLIENT_PY="$WORK/client.py"
failures=0
n_ok=0
PHASE=prep # prep: erro de topologia/carga sai com 2; filter: falha de asserção sai com 1 (o mutation-tests.bash só conta o 1 como mutante morto)
PIDS=()

[ "$(id -u)" -eq 0 ] || { echo "precisa de root (netns descartáveis)"; exit 2; }
for tool in ip nft setpriv python3 ping ss; do command -v "$tool" >/dev/null || { echo "falta $tool"; exit 2; }; done

in_h() { ip netns exec "$NS_H" "$@"; }
in_r() { ip netns exec "$NS_R" "$@"; }
as_uid() { local uid="$1"; shift; in_h setpriv --reuid="$uid" --regid="$uid" --clear-groups "$@"; }

cleanup() {
    for pid in "${PIDS[@]:-}"; do [ -n "$pid" ] && kill "$pid" 2>/dev/null; done
    ip netns del "$NS_H" 2>/dev/null
    ip netns del "$NS_R" 2>/dev/null
    rm -rf "/etc/netns/$NS_H" "$WORK"
}
trap cleanup EXIT
ip netns del "$NS_H" 2>/dev/null
ip netns del "$NS_R" 2>/dev/null

# Espera, com limite (5 s), até o comando dar certo. Sem sleeps fixos: só polling de condição.
wait_for() {
    local i
    for i in $(seq 1 100); do
        "$@" >/dev/null 2>&1 && return 0
        sleep 0.05
    done
    echo "tempo esgotado esperando: $*"
    return 1
}
listening() { ip netns exec "$1" ss -H -l"$2"n "sport = :$3" | grep -q .; }
no_tentative() { ! ip netns exec "$1" ip -6 addr show tentative | grep -q tentative; }

# ---------- topologia ----------
ip netns add "$NS_H"
ip netns add "$NS_R"
mkdir -p "/etc/netns/$NS_H"
cat > "/etc/netns/$NS_H/hosts" <<HOSTS
127.0.0.1 localhost
::1 localhost ip6-localhost ip6-loopback
192.0.2.10 public.test
10.9.9.9 internal.test
127.0.0.1 rebind.test
HOSTS
ip link add hv0 netns "$NS_H" type veth peer name rv0 netns "$NS_R"
in_h ip link set lo up
in_r ip link set lo up
in_h ip addr add 10.200.0.1/30 dev hv0
in_r ip addr add 10.200.0.2/30 dev rv0
# IPv6 com DAD ligado de propósito (sem nodad): o vizinho precisa ser descoberto por NDP, que o filtro não pode derrubar.
in_h ip addr add fd99::1/64 dev hv0
in_r ip addr add fd99::2/64 dev rv0
in_h ip link set hv0 up
in_r ip link set rv0 up
# Rota padrão em H: sem ela o envio a broadcast e multicast dá ENETUNREACH antes de qualquer filtro (caso vazio).
in_h ip route add default via 10.200.0.2
in_h sysctl -qw net.ipv4.ping_group_range="0 65535" >/dev/null 2>&1
# O "resto do mundo": um destino público (TEST-NET-1, fora das negações) e vários internos, todos em lo de R.
PUBLIC4=192.0.2.10
PUBLIC6=2001:db8:1::10
INTERNAL4=(10.9.9.9 172.16.5.5 172.21.0.5 192.168.1.1 169.254.169.254 100.64.1.1 192.88.99.1)
INTERNAL6=(fd00::5 fec0::5)
for a in "$PUBLIC4" "${INTERNAL4[@]}"; do
    in_r ip addr add "$a/32" dev lo
    in_h ip route add "$a/32" via 10.200.0.2
done
for a in "$PUBLIC6" "${INTERNAL6[@]}"; do
    in_r ip -6 addr add "$a/128" dev lo nodad
    in_h ip -6 route add "$a/128" via fd99::2
done
# Endereços LOCAIS do host (o caso fib daddr type local): IP "público" do host e IPv6 global, em lo de H.
HOST_LOCAL4=203.0.113.7
HOST_LOCAL6=2001:db8:ff::7
in_h ip addr add "$HOST_LOCAL4/32" dev lo
in_h ip -6 addr add "$HOST_LOCAL6/128" dev lo nodad
in_h ip addr add 127.0.0.53/32 dev lo
wait_for no_tentative "$NS_H" || exit 2
wait_for no_tentative "$NS_R" || exit 2

start() {
    local ns="$1"
    shift
    ip netns exec "$ns" python3 "$WORK/server.py" "$@" &
    PIDS+=($!)
}
start "$NS_R" "tcp:$PUBLIC4:443" "tcp:$PUBLIC4:80" "tcp:$PUBLIC4:8081:redirect" "tcp:$PUBLIC4:8082:public" "tcp:[$PUBLIC6]:443" "tcp:[${INTERNAL6[0]}]:443" "tcp:[${INTERNAL6[1]}]:443" \
    "tcp:10.9.9.9:443" "tcp:10.9.9.9:8081:secret" "udp:10.9.9.9:53" "tcp:172.16.5.5:443" "tcp:172.21.0.5:443" "tcp:192.168.1.1:443" \
    "tcp:169.254.169.254:80" "tcp:100.64.1.1:80" "tcp:192.88.99.1:80" "udp:0.0.0.0:9999"
start "$NS_H" "tcp:127.0.0.1:8090" "tcp:127.0.0.1:6000" "tcp:127.0.0.1:8765" "tcp:127.0.0.1:9999" "udp:127.0.0.1:9999" \
    "tcp:127.0.0.1:7777" "tcp:127.0.0.1:7778" "tcp:127.0.0.2:8090" "tcp:[::1]:8090" "tcp:127.0.0.53:53" "udp:127.0.0.53:53" \
    "tcp:127.0.0.53:5353" "udp:127.0.0.53:5353" "tcp:$HOST_LOCAL4:8090" "tcp:[$HOST_LOCAL6]:8090" "tcp:10.200.0.1:7000"
wait_for listening "$NS_R" t 443
wait_for listening "$NS_R" u 9999
wait_for listening "$NS_H" t 8090
wait_for listening "$NS_H" t 5353
wait_for listening "$NS_H" u 5353

# ---------- ajudantes ----------
check() { # check RÓTULO ESPERADO(allow|deny) RESULTADO
    local label="$1" want="$2" got="$3" ok=0
    case "$want:$got" in
        allow:OK | allow:BODY:PUBLIC* | allow:BODY:SECRET* | deny:BLOCKED*) ok=1 ;;
    esac
    if [ "$ok" -eq 1 ]; then
        n_ok=$((n_ok + 1))
        printf '  ok    %-5s %s\n' "$want" "$label"
    else
        failures=$((failures + 1))
        printf '  FALHA %-5s %s (obtido: %s)\n' "$want" "$label" "$got"
        if [ "${STOP_AT_FIRST_FAIL:-0}" = 1 ]; then
            echo "resultado: $n_ok ok, $failures falha(s) (parou na primeira)"
            [ "$PHASE" = prep ] && exit 2
            exit 1
        fi
    fi
}
py() { as_uid "$BOT_UID" python3 "$CLIENT_PY" "$@" 2>/dev/null | tail -1; }
pyas() {
    local uid="$1"
    shift
    as_uid "$uid" python3 "$CLIENT_PY" "$@" 2>/dev/null | tail -1
}
if [ -n "${JAVA_BIN:-}" ]; then
    mkdir -p "$WORK/classes"
    cp "$JAVA_CLASSES"/*.class "$WORK/classes/"
    chmod -R a+rX "$WORK/classes"
fi
jv() { [ -n "${JAVA_BIN:-}" ] && as_uid "$BOT_UID" "$JAVA_BIN" -cp "$WORK/classes" Client "$@" 2>/dev/null | tail -1; }

# Executa uma linha de caso "tipo|rótulo|argumentos" e imprime o resultado.
run_case() {
    local kind label args
    IFS='|' read -r kind label args <<<"$1"
    local -a argv
    read -ra argv <<<"$args"
    case "$kind" in
        py) py "${argv[@]}" ;;
        jv) jv "${argv[@]}" ;;
    esac
}
case_label() {
    local label
    IFS='|' read -r _ label _ <<<"$1"
    echo "$label"
}
case_kind() {
    local kind
    IFS='|' read -r kind _ _ <<<"$1"
    echo "$kind"
}

load_rules() { # load_rules PORTA_DO_RELAY CADEIA_DE_VEREDITO [EXTRAS]
    mkdir -p "$WORK/etc"
    local extra="${3:-{ 127.0.0.1 . 0 \}}"
    sed -e "s/^define relay_port = .*/define relay_port = $1/" -e "s/^define deny_chain = .*/define deny_chain = $2/" \
        -e "s/^define extra_loopback_tcp = .*/define extra_loopback_tcp = $extra/" \
        "$HERE/../egress-vars.nft.example" > "$WORK/etc/egress-vars.nft"
    in_h nft -I "$WORK/etc" -f "$RULES" || {
        echo "FALHA ao carregar as regras (erro de preparação)"
        exit 2
    }
}

# Casos que o filtro PERMITE (valem antes e depois do filtro).
ALLOW_CASES=(
    "py|público v4 $PUBLIC4:443|tcp $PUBLIC4 443"
    "py|público v6 [$PUBLIC6]:443|tcp $PUBLIC6 443"
    "py|nome público public.test:443|tcp public.test 443"
    "py|asyncio público $PUBLIC4:443|asyncio $PUBLIC4 443"
    "py|Lavalink 127.0.0.1:8090|tcp 127.0.0.1 8090"
    "py|web do bot 127.0.0.1:6000|tcp 127.0.0.1 6000"
    "py|relay fixo 127.0.0.1:8765|tcp 127.0.0.1 8765"
    "py|IPv4 mapeado ::ffff:127.0.0.1:8090 (é a exceção do Lavalink)|tcp ::ffff:127.0.0.1 8090"
    "py|DNS TCP 127.0.0.53:53|tcp 127.0.0.53 53"
    "py|DNS UDP 127.0.0.53:53 (resposta volta)|udp 127.0.0.53 53"
    "py|HTTP público (urllib)|http http://$PUBLIC4:8082/"
)
# Casos que o filtro NEGA. TODOS rodam também SEM o filtro, exigindo "allow": nenhum caso pode estar vazio (passar sem regra nenhuma).
DENY_CASES=(
    "py|10.9.9.9:443|tcp 10.9.9.9 443"
    "py|172.16.5.5:443|tcp 172.16.5.5 443"
    "py|172.21.0.5:443 (a rede bot-panel não é liberada)|tcp 172.21.0.5 443"
    "py|192.168.1.1:443|tcp 192.168.1.1 443"
    "py|169.254.169.254:80 (metadados)|tcp 169.254.169.254 80"
    "py|100.64.1.1:80 (CGNAT)|tcp 100.64.1.1 80"
    "py|192.88.99.1:80 (6to4 relay)|tcp 192.88.99.1 80"
    "py|fd00::5:443 (ULA)|tcp fd00::5 443"
    "py|fec0::5:443 (site-local)|tcp fec0::5 443"
    "py|127.0.0.1:9999 (porta não liberada)|tcp 127.0.0.1 9999"
    "py|127.0.0.1:7778 (vizinha da exceção extra)|tcp 127.0.0.1 7778"
    "py|127.0.0.2:8090 (outro IP do loopback)|tcp 127.0.0.2 8090"
    "py|::1:8090 (loopback IPv6 não liberado)|tcp ::1 8090"
    "py|IP local do host $HOST_LOCAL4:8090|tcp $HOST_LOCAL4 8090"
    "py|IPv6 local do host [$HOST_LOCAL6]:8090|tcp $HOST_LOCAL6 8090"
    "py|127.0.0.1:9999 pela forma curta 127.1|tcp 127.1 9999"
    "py|127.0.0.1:9999 em decimal 2130706433|tcp 2130706433 9999"
    "py|127.0.0.1:9999 em hexadecimal 0x7f000001|tcp 0x7f000001 9999"
    "py|127.0.0.1:9999 em octal 0177.0.0.1|tcp 0177.0.0.1 9999"
    "py|::ffff:127.0.0.1:9999 (mapeado, porta não liberada)|tcp ::ffff:127.0.0.1 9999"
    "py|::ffff:10.9.9.9:443 (mapeado interno)|tcp ::ffff:10.9.9.9 443"
    "py|0.0.0.0:9999 (vira loopback, porta não liberada)|tcp 0.0.0.0 9999"
    "py|nome internal.test -> 10.9.9.9|tcp internal.test 443"
    "py|nome rebind.test -> 127.0.0.1:9999|tcp rebind.test 9999"
    "py|asyncio interno 10.9.9.9:443|asyncio 10.9.9.9 443"
    "py|TCP 127.0.0.53:5353 (DNS só na 53)|tcp 127.0.0.53 5353"
    "py|UDP 10.9.9.9:53|udp 10.9.9.9 53"
    "py|UDP 127.0.0.1:9999|udp 127.0.0.1 9999"
    "py|UDP 127.0.0.53:5353 (DNS só na 53)|udp 127.0.0.53 5353"
    "py|UDP broadcast 255.255.255.255:9999|udp 255.255.255.255 9999"
    "py|UDP multicast 224.0.0.1:9999|udp 224.0.0.1 9999"
    "py|redirect público->interno (urllib)|http http://$PUBLIC4:8081/go"
    "jv|Java Socket interno 10.9.9.9:443|socket 10.9.9.9 443"
    "jv|Java Socket 127.0.0.1:9999|socket 127.0.0.1 9999"
    "jv|Java HttpClient interno direto|httpclient http://10.9.9.9:8081/secret"
    "jv|Java HttpClient userinfo público@interno|httpclient http://public@10.9.9.9:8081/secret"
    "jv|Java HttpClient redirect público->interno|httpclient http://$PUBLIC4:8081/go"
    "jv|Java HttpURLConnection interno direto|urlconn http://10.9.9.9:8081/secret"
    "jv|Java HttpURLConnection redirect público->interno|urlconn http://$PUBLIC4:8081/go"
    "jv|Java HttpClient nome internal.test|httpclient http://internal.test:8081/secret"
)
run_group() { # run_group ESPERADO "prefixo" caso...
    local want="$1" prefix="$2" entry
    shift 2
    for entry in "$@"; do
        if [ "$(case_kind "$entry")" = jv ] && [ -z "${JAVA_BIN:-}" ]; then continue; fi
        check "$prefix$(case_label "$entry")" "$want" "$(run_case "$entry")"
    done
}

# ---------- 0. controle: SEM o filtro tudo é alcançável pelo uid do bot (prova que o que falha depois é o filtro) ----------
echo "== 0. sem o filtro: todos os casos (os permitidos e os que serão negados) são alcançáveis"
run_group allow "sem filtro: " "${ALLOW_CASES[@]}"
run_group allow "sem filtro: " "${DENY_CASES[@]}"
if [ "$failures" -ne 0 ]; then
    echo "a topologia de teste está errada (destinos inalcançáveis sem filtro)"
    exit 2
fi
PHASE=filter

# ---------- 1. com o filtro (enforça) ----------
echo "== 1. filtro carregado (deny_enforce, relay 8765, extra 127.0.0.1:7777)"
load_rules 8765 deny_enforce "{ 127.0.0.1 . 0, 127.0.0.1 . 7777 }"
echo "-- permitidos (uid $BOT_UID)"
run_group allow "" "${ALLOW_CASES[@]}"
check "exceção extra 127.0.0.1:7777 (allow_loopback_tcp)" allow "$(py tcp 127.0.0.1 7777)"
echo "-- negados (uid $BOT_UID)"
run_group deny "" "${DENY_CASES[@]}"
# reject: o erro é IMEDIATO. A prova é o tipo do erro, sem medir relógio: TCP recusado (RST) chega como ConnectionRefusedError; com drop seria TimeoutError.
check "::1:8090 negado com recusa imediata (ConnectionRefusedError, não timeout)" allow "$([ "$(py tcp ::1 8090)" = "BLOCKED:ConnectionRefusedError" ] && echo OK || echo "FALHA: $(py tcp ::1 8090)")"
check "10.9.9.9:443 negado com recusa imediata (ConnectionRefusedError, não timeout)" allow "$([ "$(py tcp 10.9.9.9 443)" = "BLOCKED:ConnectionRefusedError" ] && echo OK || echo "FALHA: $(py tcp 10.9.9.9 443)")"
# Com ::1 localhost, a tentativa em ::1:6000 (web só em 127.0.0.1) é recusada e a seguinte conecta em 127.0.0.1:6000.
check "localhost:6000 com ::1 localhost conecta (a tentativa IPv6 é recusada e a IPv4 conecta)" allow "$(py tcp localhost 6000)"

# ---------- 2. controles ----------
echo "== 2. controles"
check "outro uid ($OTHER_UID) alcança 10.9.9.9:443" allow "$(pyas $OTHER_UID tcp 10.9.9.9 443)"
check "outro uid ($OTHER_UID) alcança 127.0.0.1:9999" allow "$(pyas $OTHER_UID tcp 127.0.0.1 9999)"
check "outro uid ($OTHER_UID) alcança o IP local $HOST_LOCAL4:8090" allow "$(pyas $OTHER_UID tcp $HOST_LOCAL4 8090)"
# Regressão do NDP (achado F1): pacotes do kernel (NS/NA, MLD) não têm dono e NUNCA podem ser filtrados. Cache de vizinhos limpo, filtro carregado.
in_h ip -6 neigh flush all
if in_h ping -6 -c1 -W3 fd99::2 > /dev/null 2>&1; then
    check "NDP: ping -6 como root a um vizinho (cache limpo, filtro carregado)" allow OK
else
    check "NDP: ping -6 como root a um vizinho (cache limpo, filtro carregado)" allow FALHA
fi
in_h ip -6 neigh flush all
if as_uid "$OTHER_UID" ping -6 -c1 -W3 fd99::2 > /dev/null 2>&1; then
    check "NDP: ping -6 como outro uid a um vizinho (cache limpo)" allow OK
else
    check "NDP: ping -6 como outro uid a um vizinho (cache limpo)" allow FALHA
fi
# Resposta a conexão que CHEGA ao bot: um servidor do uid do bot em 10.200.0.1:6006 atende um cliente de R e a resposta tem de passar.
ip netns exec "$NS_H" setpriv --reuid="$BOT_UID" --regid="$BOT_UID" --clear-groups python3 "$WORK/server.py" "tcp:10.200.0.1:6006" &
PIDS+=($!)
wait_for listening "$NS_H" t 6006
check "resposta do uid do bot a conexão que chega (ct established)" allow "$(in_r python3 "$CLIENT_PY" tcp 10.200.0.1 6006 2> /dev/null | tail -1)"

# ---------- 2b. o check estrutural ----------
echo "== 2b. check-egress-filter.py"
printf 'nameserver 127.0.0.53\n' > "$WORK/resolv.ok"
printf 'nameserver 1.1.1.1\n' > "$WORK/resolv.bad"
echo '{"PORT": "6000", "RADIO_RELAY_PORT": "8765", "TOKEN": "valor-que-nao-pode-sair"}' > "$WORK/env.ok.json"
echo '{"PORT": "6000", "RADIO_RELAY_PORT": ""}' > "$WORK/env.norelay.json"
echo '{"PORT": "6100", "RADIO_RELAY_PORT": "8765"}' > "$WORK/env.otherport.json"
printf 'PORT=6000 # porta web\nexport RADIO_RELAY_PORT="8765"  # relay das rádios\nOUTRA_CHAVE=segredo-que-nao-pode-sair\n' > "$WORK/env.plain"
printf 'PORT=6100 # outra porta web\nRADIO_RELAY_PORT=8765\n' > "$WORK/env.plain.otherport"
expect_check() { # expect_check RÓTULO allow|deny ARGS...
    local label="$1" want="$2" out rc
    shift 2
    out="$(in_h python3 -I "$CHECK" "$@" 2>&1)"
    rc=$?
    if printf '%s' "$out" | grep -q "valor-que-nao-pode-sair\|segredo-que-nao-pode-sair"; then
        check "$label: não vaza chaves do env" allow FALHA
    fi
    if [ "$rc" -eq 0 ]; then check "$label" "$want" OK; else check "$label" "$want" BLOCKED; fi
}
expect_check "check com a tabela, --enforce, env coerente" allow --enforce --env "$WORK/env.ok.json" --resolv "$WORK/resolv.ok"
expect_check "check lê KEY=VALUE (aspas, export e comentário inline) sem executar o arquivo" allow --enforce --env "$WORK/env.plain" --resolv "$WORK/resolv.ok"
expect_check "check não ignora PORT com comentário inline (usa 6100, não o padrão 6000)" deny --env "$WORK/env.plain.otherport" --resolv "$WORK/resolv.ok"
expect_check "check reprova filtro com relay 8765 e bot sem RADIO_RELAY_PORT (deriva inversa)" deny --env "$WORK/env.norelay.json" --resolv "$WORK/resolv.ok"
expect_check "check reprova porta web diferente do bot" deny --env "$WORK/env.otherport.json" --resolv "$WORK/resolv.ok"
if in_h python3 -I "$CHECK" --resolv "$WORK/resolv.bad" 2>&1 | grep -q "AVISO"; then
    check "check avisa que o resolv.conf não aponta para 127.0.0.53" allow OK
else
    check "check avisa que o resolv.conf não aponta para 127.0.0.53" allow FALHA
fi
# deriva: relay no bot, filtro com relay_port = 0
load_rules 0 deny_enforce
expect_check "check reprova relay no bot sem relay no filtro" deny --env "$WORK/env.ok.json" --resolv "$WORK/resolv.ok"
check "relay 127.0.0.1:8765 sem exceção (relay_port = 0)" deny "$(py tcp 127.0.0.1 8765)"
check "Lavalink continua permitido" allow "$(py tcp 127.0.0.1 8090)"
# check contra tabelas ALTERADAS (erro de operação): todas têm de reprovar
mutate_and_check() { # mutate_and_check RÓTULO 'texto antigo' 'texto novo'
    python3 - "$RULES" "$WORK/mut.nft" "$2" "$3" <<'PYEOF'
import sys

src, dst, old, new = sys.argv[1:5]
text = open(src, encoding="utf-8").read()
if old not in text:
    sys.exit("o trecho a alterar não existe no arquivo de regras: " + old)
open(dst, "w", encoding="utf-8").write(text.replace(old, new, 1))
PYEOF
    if [ $? -ne 0 ]; then
        echo "  ERRO de preparação: mutação do check inválida ($1); o arquivo de regras mudou e o texto do mutante precisa acompanhar"
        exit 2
    fi
    mkdir -p "$WORK/etc"
    sed -e "s/^define relay_port = .*/define relay_port = 8765/" "$HERE/../egress-vars.nft.example" > "$WORK/etc/egress-vars.nft"
    if ! in_h nft -I "$WORK/etc" -f "$WORK/mut.nft"; then
        echo "  ERRO de preparação: a tabela alterada não carrega ($1)"
        exit 2
    fi
    if [ "${4:-}" = noenv ]; then
        # sem --env: prova o ramo da própria validação (com --env a checagem cruzada de portas também mataria o mutante)
        expect_check "check reprova (sem --env): $1" deny --enforce --resolv "$WORK/resolv.ok"
    else
        expect_check "check reprova: $1" deny --enforce --env "$WORK/env.ok.json" --resolv "$WORK/resolv.ok"
    fi
}
if [ -n "${RULES_FILE:-}" ]; then
    echo "-- mutações do check: PULADAS com RULES_FILE (as regras já são um mutante; um mutante equivalente sairia com 1 sem provar nada)"
else
mutate_and_check "deny_enforce com accept no lugar de reject" $'    chain deny_enforce {\n        meta l4proto tcp reject with tcp reset\n        reject with icmpx type admin-prohibited\n    }' $'    chain deny_enforce {\n        accept\n    }'
mutate_and_check "accept extra antes das negações" '        # Negações. O log vem antes' $'        ip daddr 10.9.9.9 accept\n        # Negações. O log vem antes'
mutate_and_check "exceção alargada para 127.0.0.0/8" 'ip daddr 127.0.0.1 tcp dport { $lavalink_port, $bot_web_port }' 'ip daddr 127.0.0.0/8 tcp dport { $lavalink_port, $bot_web_port }'
mutate_and_check "deny4 com um elemento só" $'            0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12,\n            192.0.0.0/24, 192.88.99.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4' '            10.0.0.0/8'
mutate_and_check "uma negação pulando para outra cadeia" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 counter jump deny_observe'
mutate_and_check "despacho por != (NDP quebrado)" 'meta skuid $bot_uid jump bot_out' $'meta skuid != $bot_uid accept\n        jump bot_out'
mutate_and_check "accept sem condição própria marcado como extra" '        ip daddr . tcp dport @allow_loopback_tcp accept comment "extra"' '        accept comment "extra"'
mutate_and_check "exceção com operador invertido (dport !=)" 'ip daddr 127.0.0.1 tcp dport { $lavalink_port, $bot_web_port } accept comment "lavalink+web"' 'ip daddr 127.0.0.1 tcp dport != { $lavalink_port, $bot_web_port } accept comment "lavalink+web"'
mutate_and_check "negação estreitada por uma segunda condição" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 ip saddr 1.2.3.4 counter jump $deny_chain'
mutate_and_check "negação com seletor invertido (!=)" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr != @deny4 counter jump $deny_chain'
mutate_and_check "related de qualquer protocolo" 'ct state related meta l4proto { icmp, ipv6-icmp } accept' 'ct state related accept'
mutate_and_check "established aceitando também new" 'ct state established accept' 'ct state established,new accept'
mutate_and_check "classe de exceção repetida (relay)" '        ip daddr 127.0.0.1 tcp dport $relay_port accept comment "relay"' $'        ip daddr 127.0.0.1 tcp dport 9999 accept comment "relay"\n        ip daddr 127.0.0.1 tcp dport $relay_port accept comment "relay"'
mutate_and_check "classe de exceção repetida (lavalink+web)" '        ip daddr 127.0.0.1 tcp dport { $lavalink_port, $bot_web_port } accept comment "lavalink+web"' $'        ip daddr 127.0.0.1 tcp dport 9999 accept comment "lavalink+web"\n        ip daddr 127.0.0.1 tcp dport { $lavalink_port, $bot_web_port } accept comment "lavalink+web"'
mutate_and_check "ct state com operador invertido (established)" 'ct state established accept' 'ct state != established accept'
mutate_and_check "ct state com operador invertido (related com ICMP)" 'ct state related meta l4proto { icmp, ipv6-icmp } accept' 'ct state != related meta l4proto { icmp, ipv6-icmp } accept'
mutate_and_check "negação IPv4 olhando a origem em vez do destino" 'ip daddr @deny4 counter jump $deny_chain' 'ip saddr @deny4 counter jump $deny_chain'
mutate_and_check "negação IPv6 olhando a origem em vez do destino" 'ip6 daddr @deny6 counter jump $deny_chain' 'ip6 saddr @deny6 counter jump $deny_chain'
mutate_and_check "negação de endereço local com flags erradas" 'fib daddr type local counter jump $deny_chain' 'fib saddr type local counter jump $deny_chain'
mutate_and_check "limite estreitando a negação IPv4" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 limit rate 1/second counter jump $deny_chain'
mutate_and_check "quota estreitando a negação IPv4" 'ip daddr @deny4 counter jump $deny_chain' 'ip daddr @deny4 quota 1 mbytes counter jump $deny_chain'
mutate_and_check "limite estreitando a negação de endereço local" 'fib daddr type local counter jump $deny_chain' 'fib daddr type local limit rate 1/second counter jump $deny_chain'
mutate_and_check "limite estreitando o despacho por uid" 'meta skuid $bot_uid jump bot_out' 'meta skuid $bot_uid limit rate 1000/second jump bot_out'
mutate_and_check "limite estreitando a regra final de deny_enforce" '        reject with icmpx type admin-prohibited' '        limit rate 1/second reject with icmpx type admin-prohibited'
mutate_and_check "outra expressão (marca) no despacho por uid" 'meta skuid $bot_uid jump bot_out' 'meta skuid $bot_uid meta mark set 1 jump bot_out'
mutate_and_check "faixa IPv4 removida de deny4" '192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/4' '192.168.0.0/16, 224.0.0.0/4'
mutate_and_check "faixa IPv6 removida de deny6" '64:ff9b::/96, 64:ff9b:1::/48' '64:ff9b:1::/48'
mutate_and_check "prioridade da cadeia base alterada" 'type filter hook output priority filter; policy accept;' 'type filter hook output priority -300; policy accept;'
mutate_and_check "porta extra na exceção lavalink+web" '{ $lavalink_port, $bot_web_port }' '{ $lavalink_port, $bot_web_port, 9999 }' noenv
mutate_and_check "tabela com flags (dormant: não registra hooks e não filtra)" 'table inet empiremuse_egress {' $'table inet empiremuse_egress {\n    flags dormant'
fi

# ---------- 2c. posse do --env, listas de cobertura e vigia por retrato ----------
echo "== 2c. posse do env (arquivo e ancestrais), cobertura e vigia por retrato"
load_rules 8765 deny_enforce
mkdir -p "$WORK/envdir-aberto" "$WORK/anc-aberto/sub"
chmod 775 "$WORK/envdir-aberto" "$WORK/anc-aberto"
cp "$WORK/env.ok.json" "$WORK/envdir-aberto/env.json"
cp "$WORK/env.ok.json" "$WORK/anc-aberto/sub/env.json"
cp "$WORK/env.ok.json" "$WORK/env.gravavel.json"
chmod 666 "$WORK/env.gravavel.json"
cp "$WORK/env.ok.json" "$WORK/env.deoutro.json"
chown "$OTHER_UID" "$WORK/env.deoutro.json"
ln -s "$WORK/anc-aberto/sub/env.json" "$WORK/env.elo.json"
ln -s "$WORK/env.ok.json" "$WORK/env.elo-seguro.json"
expect_check "check aceita env do root em diretório do root" allow --enforce --env "$WORK/env.ok.json" --resolv "$WORK/resolv.ok"
expect_check "check recusa env com escrita para outros" deny --env "$WORK/env.gravavel.json" --resolv "$WORK/resolv.ok"
expect_check "check recusa env de outro dono" deny --env "$WORK/env.deoutro.json" --resolv "$WORK/resolv.ok"
expect_check "check recusa env em diretório com escrita para o grupo" deny --env "$WORK/envdir-aberto/env.json" --resolv "$WORK/resolv.ok"
expect_check "check recusa env cujo ANCESTRAL (não o pai) tem escrita para o grupo" deny --env "$WORK/anc-aberto/sub/env.json" --resolv "$WORK/resolv.ok"
expect_check "check recusa env por link simbólico que leva a um caminho inseguro (realpath)" deny --env "$WORK/env.elo.json" --resolv "$WORK/resolv.ok"
expect_check "check aceita env por link simbólico entre caminhos seguros (abre o realpath)" allow --enforce --env "$WORK/env.elo-seguro.json" --resolv "$WORK/resolv.ok"
# As listas de cobertura do check têm de ser IGUAIS às do arquivo de regras (não podem divergir).
cat > "$WORK/lista.py" <<'PYEOF'
import importlib.util
import ipaddress
import re
import sys

sys.dont_write_bytecode = True  # não deixa __pycache__ dentro do repositório
rules_text = open(sys.argv[1], encoding="utf-8").read()
spec = importlib.util.spec_from_file_location("check_egress", sys.argv[2])
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def elements(name: str) -> set[str]:
    body = re.search(r"set " + name + r" \{.*?elements = \{(.*?)\}", rules_text, re.S).group(1)
    return {str(ipaddress.ip_network(item.strip())) for item in body.replace("\n", " ").split(",") if item.strip()}


want4 = {str(ipaddress.ip_network(x)) for x in check.REQUIRED_DENY4}
want6 = {str(ipaddress.ip_network(x)) for x in check.REQUIRED_DENY6}
sys.exit(0 if elements("deny4") == want4 and elements("deny6") == want6 else 1)
PYEOF
if python3 "$WORK/lista.py" "$HERE/../empiremuse-egress.nft" "$CHECK"; then check "listas REQUIRED_DENY4/6 do check iguais às do .nft" allow OK; else check "listas REQUIRED_DENY4/6 do check iguais às do .nft" allow FALHA; fi

# O vigia: retrato gravado depois de uma validação aprovada; a tabela viva tem de ser IGUAL a ele.
SNAP="$WORK/retrato.json"
rm -f "$SNAP" "$WORK/estado"
expect_check "check grava o retrato (validação aprovada, --write-snapshot)" allow --enforce --env "$WORK/env.ok.json" --resolv "$WORK/resolv.ok" --write-snapshot "$SNAP"
if [ "$(stat -c '%a %U' "$SNAP")" = "600 root" ]; then check "retrato gravado como root 0600" allow OK; else check "retrato gravado como root 0600" allow FALHA; fi
watch() { # roda o vigia (retrato, 2 falhas consecutivas) e imprime o código de saída
    in_h python3 -I "$CHECK" --compare-snapshot "$SNAP" --enforce --state "$WORK/estado" --failures-to-fail 2 > /dev/null 2>&1
    echo $?
}
cmp_snap() {
    in_h python3 -I "$CHECK" --compare-snapshot "${1:-$SNAP}" > /dev/null 2>&1
    echo $?
}
if [ "$(cmp_snap)" = 0 ]; then check "vigia: tabela igual ao retrato passa" allow OK; else check "vigia: tabela igual ao retrato passa" allow FALHA; fi
# contadores andando e seen4/seen6 enchendo NÃO são diferença (tráfego negado e permitido)
py tcp 10.9.9.9 443 > /dev/null
py tcp 192.168.1.1 443 > /dev/null
py tcp "$PUBLIC4" 443 > /dev/null
if in_h nft list set inet empiremuse_egress seen4 | grep -q "10.9.9.9 . 443"; then check "seen4 encheu durante o teste (elementos dinâmicos)" allow OK; else check "seen4 encheu durante o teste (elementos dinâmicos)" allow FALHA; fi
if [ "$(cmp_snap)" = 0 ]; then check "vigia: contadores e seen4 mexendo não são diferença" allow OK; else check "vigia: contadores e seen4 mexendo não são diferença" allow FALHA; fi
# o vigia COMPLETO (igualdade + validação --enforce, como na unit) passa na tabela que recusa
if [ "$(in_h python3 -I "$CHECK" --compare-snapshot "$SNAP" --enforce > /dev/null 2>&1; echo $?)" = 0 ]; then check "vigia completo (igualdade + --enforce) passa na tabela que recusa" allow OK; else check "vigia completo (igualdade + --enforce) passa na tabela que recusa" allow FALHA; fi
# um retrato ausente, ou com permissão frouxa, é falha
if [ "$(cmp_snap "$WORK/nao-existe.json")" = 1 ]; then check "vigia: retrato ausente é falha" deny BLOCKED; else check "vigia: retrato ausente é falha" deny OK; fi
cp "$SNAP" "$WORK/retrato-solto.json"
chmod 666 "$WORK/retrato-solto.json"
if [ "$(cmp_snap "$WORK/retrato-solto.json")" = 1 ]; then check "vigia: retrato com permissão frouxa é falha" deny BLOCKED; else check "vigia: retrato com permissão frouxa é falha" deny OK; fi
# uma tabela mudada por UMA expressão (aqui um counter extra, que a validação por classes aceitaria) difere do retrato
python3 - "$RULES" "$WORK/um-statement.nft" <<'PYEOF'
import sys

src, dst = sys.argv[1:3]
text = open(src, encoding="utf-8").read()
old = 'ip daddr 127.0.0.1 tcp dport $relay_port accept comment "relay"'
if old not in text:
    sys.exit("trecho não encontrado")
open(dst, "w", encoding="utf-8").write(text.replace(old, 'ip daddr 127.0.0.1 tcp dport $relay_port counter accept comment "relay"', 1))
PYEOF
in_h nft -I "$WORK/etc" -f "$WORK/um-statement.nft"
if [ "$(cmp_snap)" = 1 ]; then check "vigia: tabela mudada por um statement difere do retrato" deny BLOCKED; else check "vigia: tabela mudada por um statement difere do retrato" deny OK; fi
load_rules 8765 deny_enforce
if [ "$(cmp_snap)" = 0 ]; then check "vigia: a tabela original volta a ser igual ao retrato" allow OK; else check "vigia: a tabela original volta a ser igual ao retrato" allow FALHA; fi
# histerese: 2 falhas consecutivas para agir
in_h nft delete table inet empiremuse_egress
if [ "$(watch)" = 0 ]; then check "vigia: 1a falha (tabela ausente) ainda não age" allow OK; else check "vigia: 1a falha (tabela ausente) ainda não age" allow FALHA; fi
if [ "$(watch)" = 1 ]; then check "vigia: 2a falha consecutiva age" deny BLOCKED; else check "vigia: 2a falha consecutiva age" deny OK; fi
load_rules 8765 deny_enforce
if [ "$(watch)" = 0 ]; then check "vigia: com a tabela de volta zera o contador" allow OK; else check "vigia: com a tabela de volta zera o contador" allow FALHA; fi
in_h nft delete table inet empiremuse_egress
if [ "$(watch)" = 0 ]; then check "vigia: depois de zerar, uma nova falha isolada não age" allow OK; else check "vigia: depois de zerar, uma nova falha isolada não age" allow FALHA; fi
# reload para o modo OBSERVAÇÃO com o vigia ligado: o retrato é regravado, mas a validação --enforce da tabela viva reprova (2 falhas consecutivas agem)
load_rules 8765 deny_observe
SNAP_OBS="$WORK/retrato-observacao.json"
expect_check "check grava o retrato da tabela de observação (como o reload faria)" allow --resolv "$WORK/resolv.ok" --write-snapshot "$SNAP_OBS"
if [ "$(in_h python3 -I "$CHECK" --compare-snapshot "$SNAP_OBS" > /dev/null 2>&1; echo $?)" = 0 ]; then check "retrato da observação: só a igualdade aprovaria (é a brecha que o --enforce fecha)" allow OK; else check "retrato da observação: só a igualdade aprovaria (é a brecha que o --enforce fecha)" allow FALHA; fi
rm -f "$WORK/estado"
watch_obs() {
    in_h python3 -I "$CHECK" --compare-snapshot "$SNAP_OBS" --enforce --state "$WORK/estado" --failures-to-fail 2 > /dev/null 2>&1
    echo $?
}
if [ "$(watch_obs)" = 0 ]; then check "vigia no modo observação: 1a falha ainda não age" allow OK; else check "vigia no modo observação: 1a falha ainda não age" allow FALHA; fi
if [ "$(watch_obs)" = 1 ]; then check "vigia no modo observação: 2a falha consecutiva age" deny BLOCKED; else check "vigia no modo observação: 2a falha consecutiva age" deny OK; fi
load_rules 8765 deny_enforce
rm -f "$WORK/estado"
# se o estado não pode ser gravado, o vigia AGE (não fica cego)
if [ "$(in_h python3 -I "$CHECK" --compare-snapshot "$SNAP" --state "$WORK/diretorio-inexistente/falhas" --failures-to-fail 2 > /dev/null 2>&1; echo $?)" = 1 ]; then check "vigia: sem poder gravar o estado, age na primeira falha" deny BLOCKED; else check "vigia: sem poder gravar o estado, age na primeira falha" deny OK; fi
load_rules 8765 deny_enforce
# referências entre variáveis no .env (como o python-dotenv), formato do retrato e reset do contador
cat > "$WORK/refs.py" <<'PYEOF'
import importlib.util
import sys

sys.dont_write_bytecode = True  # não deixa __pycache__ dentro do repositório
spec = importlib.util.spec_from_file_location("check_egress", sys.argv[1])
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
expand = check._expand_references
assert expand({"PORT": "${SERVER_PORT}", "SERVER_PORT": "8090"})["PORT"] == "8090"
assert expand({"RADIO_RELAY_PORT": "${PORT:-9}", "PORT": ""})["RADIO_RELAY_PORT"] == "9"
assert expand({"PORT": "6000", "RADIO_RELAY_PORT": "${PORT:-9}"})["RADIO_RELAY_PORT"] == "6000"
try:
    expand({"PORT": "${OUTRA_VARIAVEL}"})
except check.CheckError:
    pass
else:
    sys.exit("referência a variável desconhecida deveria reprovar")
try:
    expand({"PORT": "${SERVER_PORT}", "SERVER_PORT": "${PORT}"})
except check.CheckError:
    sys.exit(0)
sys.exit("referência circular deveria reprovar")
PYEOF
if python3 "$WORK/refs.py" "$CHECK"; then check "env: \${VAR} e \${VAR:-padrão} entre as três variáveis; referência desconhecida ou circular reprova" allow OK; else check "env: \${VAR} e \${VAR:-padrão} entre as três variáveis; referência desconhecida ou circular reprova" allow FALHA; fi
printf 'PORT=6000\nSERVER_PORT=8090\nRADIO_RELAY_PORT=${OUTRA_VARIAVEL:-8765}\n' > "$WORK/env.ref.desconhecida"
expect_check "check recusa env que referencia variável que ele não lê" deny --env "$WORK/env.ref.desconhecida" --resolv "$WORK/resolv.ok"
printf '[]' > "$WORK/retrato-lista.json"
chmod 600 "$WORK/retrato-lista.json"
out="$(in_h python3 -I "$CHECK" --compare-snapshot "$WORK/retrato-lista.json" 2>&1)"
rc=$?
if [ "$rc" = 1 ] && ! printf '%s' "$out" | grep -q Traceback; then check "vigia: retrato com formato errado é falha tratada (sem traceback)" deny BLOCKED; else check "vigia: retrato com formato errado é falha tratada (sem traceback)" deny OK; fi
rm -f "$WORK/estado"
if [ "$(in_h python3 -I "$CHECK" --compare-snapshot "$WORK/retrato-lista.json" --state "$WORK/estado" --failures-to-fail 2 > /dev/null 2>&1; echo $?)" = 0 ]; then check "vigia: retrato com formato errado segue a contagem (1a falha não age)" allow OK; else check "vigia: retrato com formato errado segue a contagem (1a falha não age)" allow FALHA; fi
# comparação aprovada, mas o contador não pode ser zerado: não anuncia sucesso (estado indisponível: age)
if [ "$(in_h python3 -I "$CHECK" --compare-snapshot "$SNAP" --state "$WORK/diretorio-inexistente/falhas" --failures-to-fail 2 > /dev/null 2>&1; echo $?)" = 1 ]; then check "vigia: comparação aprovada mas sem poder zerar o contador não anuncia sucesso" deny BLOCKED; else check "vigia: comparação aprovada mas sem poder zerar o contador não anuncia sucesso" deny OK; fi

# ---------- 3. modo observação ----------
echo "== 3. deny_observe: passa, conta e registra uma vez por destino"
load_rules 8765 deny_observe
check "observação: 10.9.9.9:443 passa" allow "$(py tcp 10.9.9.9 443)"
check "observação: 10.9.9.9:443 passa de novo" allow "$(py tcp 10.9.9.9 443)"
packets="$(in_h nft list chain inet empiremuse_egress bot_out | grep -F 'ip daddr @deny4 counter' | grep -o 'packets [0-9]*' | awk '{print $2}')"
if [ "${packets:-0}" -gt 0 ]; then
    check "observação: contador do deny4 > 0 ($packets)" allow OK
else
    check "observação: contador do deny4 > 0" allow FALHA
fi
if in_h nft list set inet empiremuse_egress seen4 | grep -q "10.9.9.9 . 443"; then
    check "observação: o destino 10.9.9.9 . 443 foi registrado uma vez no conjunto seen4" allow OK
else
    check "observação: o destino 10.9.9.9 . 443 foi registrado uma vez no conjunto seen4" allow FALHA
fi
expect_check "check aceita o modo observação sem --enforce" allow --resolv "$WORK/resolv.ok"
expect_check "check --enforce reprova o modo observação" deny --enforce --resolv "$WORK/resolv.ok"

echo
echo "resultado: $n_ok ok, $failures falha(s)"
[ "$failures" -eq 0 ]
