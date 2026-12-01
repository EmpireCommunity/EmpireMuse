#!/usr/bin/env bash
# Prova do filtro de saída (deploy/egress-filter) em namespaces de rede DESCARTÁVEIS. Precisa de root e roda no CI (egress-filter.yml).
# REGRA: nenhum nft/ip fora de um netns criado aqui. Todo comando de rede passa por `in_h` ou `in_r`; a limpeza apaga os dois netns.
#
# Topologia: netns H (o "host": o filtro e os clientes ficam aqui) ligado por veth ao netns R (o "resto do mundo", dono de todos os
# endereços de destino). O arquivo de regras testado é o MESMO de produção (../empiremuse-egress.nft); só as variáveis mudam.
#   Variáveis opcionais: JAVA_BIN (java para os clientes Java) e JAVA_CLASSES (diretório com Client.class compilado).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
RULES="${RULES_FILE:-$HERE/../empiremuse-egress.nft}"  # RULES_FILE só para o teste de mutação (provar que o harness pega um buraco)
CHECK="$HERE/../check-egress-filter.sh"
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
PIDS=()

[ "$(id -u)" -eq 0 ] || { echo "precisa de root (netns descartáveis)"; exit 2; }
for tool in ip nft setpriv python3; do command -v "$tool" >/dev/null || { echo "falta $tool"; exit 2; }; done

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

# ---------- topologia ----------
ip netns add "$NS_H"
ip netns add "$NS_R"
mkdir -p "/etc/netns/$NS_H"
cat > "/etc/netns/$NS_H/hosts" <<HOSTS
127.0.0.1 localhost
192.0.2.10 public.test
10.9.9.9 internal.test
127.0.0.1 rebind.test
HOSTS
ip link add hv0 netns "$NS_H" type veth peer name rv0 netns "$NS_R"
in_h ip link set lo up
in_r ip link set lo up
in_h ip addr add 10.200.0.1/30 dev hv0
in_r ip addr add 10.200.0.2/30 dev rv0
in_h ip addr add fd99::1/64 dev hv0 nodad
in_r ip addr add fd99::2/64 dev rv0 nodad
in_h ip link set hv0 up
in_r ip link set rv0 up
# O "resto do mundo": um destino público (TEST-NET-1, fora das negações) e vários internos, todos em lo de R.
PUBLIC4=192.0.2.10
PUBLIC6=2001:db8:1::10
INTERNAL4=(10.9.9.9 172.16.5.5 172.21.0.5 192.168.1.1 169.254.169.254 100.64.1.1)
INTERNAL6=(fd00::5)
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

start() {
    local ns="$1"
    shift
    ip netns exec "$ns" python3 "$WORK/server.py" "$@" &
    PIDS+=($!)
}
start "$NS_R" "tcp:$PUBLIC4:443" "tcp:$PUBLIC4:80" "tcp:$PUBLIC4:8081:redirect" "tcp:[$PUBLIC6]:443" "tcp:[${INTERNAL6[0]}]:443" \
    "tcp:10.9.9.9:443" "tcp:10.9.9.9:8081:secret" "udp:10.9.9.9:53" "tcp:172.16.5.5:443" "tcp:172.21.0.5:443" "tcp:192.168.1.1:443" \
    "tcp:169.254.169.254:80" "tcp:100.64.1.1:80"
start "$NS_H" "tcp:127.0.0.1:8090" "tcp:127.0.0.1:6000" "tcp:127.0.0.1:8765" "tcp:127.0.0.1:9999" "udp:127.0.0.1:9999" \
    "tcp:127.0.0.2:8090" "tcp:[::1]:8090" "tcp:127.0.0.53:53" "udp:127.0.0.53:53" \
    "tcp:$HOST_LOCAL4:8090" "tcp:[$HOST_LOCAL6]:8090" "tcp:10.200.0.1:7000"
sleep 1.5

# ---------- ajudantes ----------
check() { # check RÓTULO ESPERADO(allow|deny) RESULTADO
    local label="$1" want="$2" got="$3" ok=0
    case "$want:$got" in
        allow:OK | allow:BODY:PUBLIC* | allow:BODY:SECRET* | deny:BLOCKED) ok=1 ;;
    esac
    if [ "$ok" -eq 1 ]; then
        n_ok=$((n_ok + 1))
        printf '  ok    %-5s %s\n' "$want" "$label"
    else
        failures=$((failures + 1))
        printf '  FALHA %-5s %s (obtido: %s)\n' "$want" "$label" "$got"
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

load_rules() { # load_rules PORTA_DO_RELAY CADEIA_DE_VEREDITO
    mkdir -p "$WORK/etc"
    sed -e "s/^define relay_port = .*/define relay_port = $1/" -e "s/^define deny_chain = .*/define deny_chain = $2/" \
        "$HERE/../egress-vars.nft.example" > "$WORK/etc/egress-vars.nft"
    in_h nft -I "$WORK/etc" -f "$RULES" || {
        echo "FALHA ao carregar as regras"
        exit 1
    }
}

all_targets() { # os alvos que o filtro tem de negar (e que têm de estar alcançáveis ANTES do filtro)
    local a port
    for a in "${INTERNAL4[@]}"; do
        port=443
        [ "$a" = 169.254.169.254 ] && port=80
        [ "$a" = 100.64.1.1 ] && port=80
        echo "tcp $a $port"
    done
    echo "tcp fd00::5 443"
    echo "tcp 127.0.0.1 9999"
    echo "tcp 127.0.0.2 8090"
    echo "tcp ::1 8090"
    echo "tcp $HOST_LOCAL4 8090"
    echo "tcp $HOST_LOCAL6 8090"
}

# ---------- 0. controle: SEM o filtro tudo é alcançável pelo uid do bot (prova que o que falha depois é o filtro) ----------
echo "== 0. sem o filtro: todos os destinos alcançáveis"
check "público $PUBLIC4:443" allow "$(py tcp $PUBLIC4 443)"
while read -r mode host port; do
    check "sem filtro: $host:$port" allow "$(py "$mode" "$host" "$port")"
done < <(all_targets)
check "sem filtro: redirect público->interno devolve SECRET" allow "$(py http http://$PUBLIC4:8081/go)"
if [ -n "${JAVA_BIN:-}" ]; then
    check "sem filtro: Java Socket interno 10.9.9.9:443" allow "$(jv socket 10.9.9.9 443)"
    check "sem filtro: Java HttpClient interno direto" allow "$(jv httpclient http://10.9.9.9:8081/secret)"
    check "sem filtro: Java HttpClient redirect público->interno devolve SECRET" allow "$(jv httpclient http://$PUBLIC4:8081/go)"
    check "sem filtro: Java HttpURLConnection redirect público->interno devolve SECRET" allow "$(jv urlconn http://$PUBLIC4:8081/go)"
fi
if [ -n "${JAVA_BIN:-}" ] && [ -z "$(jv socket $PUBLIC4 443)" ]; then
    echo "o cliente Java não roda como o uid $BOT_UID; diagnóstico:"
    as_uid "$BOT_UID" "$JAVA_BIN" -cp "$WORK/classes" Client socket $PUBLIC4 443 2>&1 | head -5
fi
if [ "$failures" -ne 0 ]; then
    echo "a topologia de teste está errada (destinos inalcançáveis sem filtro)"
    exit 1
fi

# ---------- 1. com o filtro (enforça) ----------
echo "== 1. filtro carregado (deny_enforce, relay 8765)"
load_rules 8765 deny_enforce
echo "-- permitidos (uid $BOT_UID, Python)"
check "público v4 $PUBLIC4:443" allow "$(py tcp $PUBLIC4 443)"
check "público v6 [$PUBLIC6]:443" allow "$(py tcp $PUBLIC6 443)"
check "nome público public.test:443" allow "$(py tcp public.test 443)"
check "asyncio público $PUBLIC4:443" allow "$(py asyncio $PUBLIC4 443)"
check "Lavalink 127.0.0.1:8090" allow "$(py tcp 127.0.0.1 8090)"
check "web do bot 127.0.0.1:6000" allow "$(py tcp 127.0.0.1 6000)"
check "relay fixo 127.0.0.1:8765" allow "$(py tcp 127.0.0.1 8765)"
check "IPv4 mapeado ::ffff:127.0.0.1:8090 (é a exceção do Lavalink)" allow "$(py tcp ::ffff:127.0.0.1 8090)"
check "DNS TCP 127.0.0.53:53" allow "$(py tcp 127.0.0.53 53)"
check "DNS UDP 127.0.0.53:53 (resposta volta)" allow "$(py udp 127.0.0.53 53)"
echo "-- negados (uid $BOT_UID, Python)"
while read -r mode host port; do
    check "$host:$port" deny "$(py "$mode" "$host" "$port")"
done < <(all_targets)
check "127.0.0.1:9999 pela forma curta 127.1" deny "$(py tcp 127.1 9999)"
check "127.0.0.1:9999 em decimal 2130706433" deny "$(py tcp 2130706433 9999)"
check "127.0.0.1:9999 em hexadecimal 0x7f000001" deny "$(py tcp 0x7f000001 9999)"
check "127.0.0.1:9999 em octal 0177.0.0.1" deny "$(py tcp 0177.0.0.1 9999)"
check "::ffff:127.0.0.1:9999 (mapeado, porta não liberada)" deny "$(py tcp ::ffff:127.0.0.1 9999)"
check "::ffff:10.9.9.9:443 (mapeado interno)" deny "$(py tcp ::ffff:10.9.9.9 443)"
check "0.0.0.0:9999 (vira loopback, porta não liberada)" deny "$(py tcp 0.0.0.0 9999)"
check "nome internal.test -> 10.9.9.9" deny "$(py tcp internal.test 443)"
check "nome rebind.test -> 127.0.0.1:9999" deny "$(py tcp rebind.test 9999)"
check "asyncio interno 10.9.9.9:443" deny "$(py asyncio 10.9.9.9 443)"
check "UDP 10.9.9.9:53" deny "$(py udp 10.9.9.9 53)"
check "UDP 127.0.0.1:9999" deny "$(py udp 127.0.0.1 9999)"
check "UDP 127.0.0.53:5353 (DNS só na 53)" deny "$(py udp 127.0.0.53 5353)"
check "UDP broadcast 255.255.255.255:9999" deny "$(py udp-send 255.255.255.255 9999)"
check "UDP multicast 224.0.0.1:9999" deny "$(py udp-send 224.0.0.1 9999)"
check "redirect público->interno (urllib)" deny "$(py http http://$PUBLIC4:8081/go)"
check "userinfo público@interno (urllib)" deny "$(py http http://public@10.9.9.9:8081/secret)"
if [ -n "${JAVA_BIN:-}" ]; then
    echo "-- Java (uid $BOT_UID)"
    check "Java Socket público $PUBLIC4:443" allow "$(jv socket $PUBLIC4 443)"
    check "Java Socket Lavalink 127.0.0.1:8090" allow "$(jv socket 127.0.0.1 8090)"
    check "Java Socket interno 10.9.9.9:443" deny "$(jv socket 10.9.9.9 443)"
    check "Java Socket 127.0.0.1:9999" deny "$(jv socket 127.0.0.1 9999)"
    check "Java HttpClient interno direto" deny "$(jv httpclient http://10.9.9.9:8081/secret)"
    check "Java HttpClient redirect público->interno" deny "$(jv httpclient http://$PUBLIC4:8081/go)"
    check "Java HttpURLConnection interno direto" deny "$(jv urlconn http://10.9.9.9:8081/secret)"
    check "Java HttpURLConnection redirect público->interno" deny "$(jv urlconn http://$PUBLIC4:8081/go)"
    check "Java HttpClient nome internal.test" deny "$(jv httpclient http://internal.test:8081/secret)"
else
    echo "-- Java: PULADO (JAVA_BIN não definido)"
fi

# ---------- 2. controles ----------
echo "== 2. controles"
check "outro uid ($OTHER_UID) alcança 10.9.9.9:443" allow "$(pyas $OTHER_UID tcp 10.9.9.9 443)"
check "outro uid ($OTHER_UID) alcança 127.0.0.1:9999" allow "$(pyas $OTHER_UID tcp 127.0.0.1 9999)"
check "outro uid ($OTHER_UID) alcança o IP local $HOST_LOCAL4:8090" allow "$(pyas $OTHER_UID tcp $HOST_LOCAL4 8090)"
# Resposta a conexão que CHEGA ao bot: um servidor do uid do bot em 10.200.0.1:6006 atende um cliente de R e a resposta tem de passar.
ip netns exec "$NS_H" setpriv --reuid="$BOT_UID" --regid="$BOT_UID" --clear-groups python3 "$WORK/server.py" "tcp:10.200.0.1:6006" &
PIDS+=($!)
sleep 1
got="$(in_r python3 "$CLIENT_PY" tcp 10.200.0.1 6006 2>/dev/null | tail -1)"
check "resposta do uid do bot a conexão que chega (ct established)" allow "$got"
if out="$(in_h sh "$CHECK" --enforce "$BOT_UID" 2>&1)"; then
    check "check-egress-filter.sh com a tabela" allow OK
else
    check "check-egress-filter.sh com a tabela" allow FALHA
    echo "    saída do check: $out"
    in_h nft list chain inet empiremuse_egress output | sed 's/^/    | /'
fi
in_h nft delete table inet empiremuse_egress
if in_h sh "$CHECK" --enforce "$BOT_UID" > /dev/null 2>&1; then
    check "check-egress-filter.sh SEM a tabela reprova" deny OK
else
    check "check-egress-filter.sh SEM a tabela reprova" deny BLOCKED
fi

# ---------- 3. relay sem porta fixa: sem exceção ----------
echo "== 3. relay_port = 0: a rádio ao vivo falha visivelmente"
load_rules 0 deny_enforce
check "relay 127.0.0.1:8765 sem exceção" deny "$(py tcp 127.0.0.1 8765)"
check "Lavalink continua permitido" allow "$(py tcp 127.0.0.1 8090)"

# ---------- 4. modo observação ----------
echo "== 4. deny_observe: passa, mas conta"
load_rules 8765 deny_observe
check "observação: 10.9.9.9:443 passa" allow "$(py tcp 10.9.9.9 443)"
packets="$(in_h nft list chain inet empiremuse_egress output | grep -F 'ip daddr @deny4 counter' | grep -o 'packets [0-9]*' | awk '{print $2}')"
if [ "${packets:-0}" -gt 0 ]; then
    check "observação: contador do deny4 > 0 ($packets)" allow OK
else
    check "observação: contador do deny4 > 0" allow FALHA
fi
if in_h sh "$CHECK" "$BOT_UID" > /dev/null 2>&1; then
    check "check aceita o modo observação sem --enforce" allow OK
else
    check "check aceita o modo observação sem --enforce" allow FALHA
fi
if in_h sh "$CHECK" --enforce "$BOT_UID" > /dev/null 2>&1; then
    check "check --enforce reprova o modo observação" deny OK
else
    check "check --enforce reprova o modo observação" deny BLOCKED
fi

echo
echo "resultado: $n_ok ok, $failures falha(s)"
[ "$failures" -eq 0 ]
