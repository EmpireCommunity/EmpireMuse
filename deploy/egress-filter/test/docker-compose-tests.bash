#!/usr/bin/env bash
# Prova do modo compose com Docker DE VERDADE: instala as units, recria containers, reinicia o daemon e roda o comando real do /update.
# MUDA O HOST EM QUE RODA. Só para o runner descartável do CI (egress-filter.yml); recusa qualquer outra máquina.
#   BACKEND=iptables|nftables   backend de firewall do Docker a testar
set -uo pipefail
if [ "${GITHUB_ACTIONS:-}" != true ] || [ "${EGRESS_DOCKER_TEST:-}" != 1 ] || [ -e /docker ]; then
    echo "este teste muda o host: só roda no runner descartável do CI"
    exit 2
fi
[ "$(id -u)" -eq 0 ] || { echo "precisa de root"; exit 2; }
umask 022
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
SRC="$REPO/deploy/egress-filter"
BACKEND="${BACKEND:-iptables}"
ETC=/etc/empiremuse/egress-compose
SBIN=/usr/local/sbin
UNIT=empiremuse-egress-compose
LOCK=/run/empiremuse-egress-compose/trava.json
PROJECT=/srv/egress-teste/empiremuse
COMPOSE="$PROJECT/docker-compose.yml"
IMAGE=localhost:5000/empirecommunity/empiremuse
REGISTRY_IMAGE=registry:3.0.0@sha256:6c5666b861f3505b116bb9aa9b25175e71210414bd010d92035ff64018f9457e
BOT=empiremuse
WORK="$(mktemp -d)"
SERVER_PID=
trap '[ -z "$SERVER_PID" ] || kill "$SERVER_PID" 2> /dev/null; rm -rf "$WORK"' EXIT
failures=0
n_ok=0

ok() { n_ok=$((n_ok + 1)); echo "  ok    $1"; }
bad() { failures=$((failures + 1)); echo "  FALHA $1"; }
yes() { # yes RÓTULO comando...   tem de dar certo
    local label="$1"
    shift
    if "$@" > "$WORK/saida" 2>&1; then ok "$label"; else bad "$label"; tail -5 "$WORK/saida"; fi
}
no() { # no RÓTULO comando...   tem de falhar
    local label="$1"
    shift
    if "$@" > "$WORK/saida" 2>&1; then bad "$label"; tail -5 "$WORK/saida"; else ok "$label"; fi
}
diagnose() {
    docker version || true
    docker ps -a || true
    journalctl --no-pager -n 80 -u "$UNIT" -u "$UNIT-check" -u "$UNIT-alert" || true
    journalctl --no-pager -n 30 -u docker || true
}
must() { "$@" || { echo "ERRO de preparação: $*"; diagnose; exit 2; }; }
# Com o pipefail, o `grep -q` que fecha o pipe antes do fim derruba quem ainda escreve e o caso reprova à toa: este lê tudo.
has() { grep "$@" > /dev/null; }
until_ok() { # until_ok SEGUNDOS comando...
    local deadline=$((SECONDS + $1))
    shift
    while ! "$@" > /dev/null 2>&1; do
        [ "$SECONDS" -lt "$deadline" ] || return 1
        sleep 1
    done
}
is_running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2> /dev/null)" = true ]; }
is_healthy() { [ "$(docker inspect -f '{{.State.Health.Status}}' "$1" 2> /dev/null)" = healthy ]; }
is_stopped() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2> /dev/null)" = false ]; }
exited_with() { [ "$(docker inspect -f '{{.State.ExitCode}}' "$1" 2> /dev/null)" = "$2" ]; }
compose() { docker compose -p empiremuse --project-directory "$PROJECT" -f "$COMPOSE" "$@"; }
check() { python3 -I "$SBIN/check-egress-compose.py" "$@"; }

# ---------- preparação ----------
echo "== preparação (backend $BACKEND)"
must systemctl stop docker.{socket,service}
if [ "$BACKEND" = nftables ]; then
    # Tira as regras que o backend iptables deixou: a política DROP do FORWARD continuaria valendo.
    for tool in iptables ip6tables; do
        "$tool" -P FORWARD ACCEPT
        "$tool" -F
        "$tool" -t nat -F
    done
fi
must sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1
mkdir -p /etc/docker
[ -s /etc/docker/daemon.json ] || echo '{}' > /etc/docker/daemon.json
jq --arg backend "$BACKEND" '. + {"firewall-backend": $backend}' /etc/docker/daemon.json > "$WORK/daemon.json" || exit 2
must cp "$WORK/daemon.json" /etc/docker/daemon.json
must systemctl start docker.service
docker version -f 'Engine {{.Server.Version}}'
docker compose version
docker info 2> /dev/null | grep -i 'firewall backend'
# Sem esta conferência, um Docker que ignorasse a opção faria os dois testes rodarem no mesmo backend.
must grep -qi "$BACKEND" <(docker info 2> /dev/null | grep -i 'firewall backend')

# Imagem mínima no lugar da do bot: a checagem de subida REAL do repositório e um servidor na 6000.
PYTHON_IMAGE="$(sed -n 's/^ARG PYTHON_IMAGE=//p' "$REPO/Dockerfile" | tr -d '"')"
mkdir -p "$WORK/imagem/empiremuse"
cp "$REPO/empiremuse/egress_lock.py" "$WORK/imagem/empiremuse/"
: > "$WORK/imagem/empiremuse/__init__.py"
cp "$HERE/server.py" "$HERE/client.py" "$WORK/imagem/"
cat > "$WORK/imagem/bot.py" << 'PY'
import http.server
import os
import sys

from empiremuse import egress_lock

egress_lock.enforce()
if os.path.exists("/data/cair"):
    sys.exit("queda simulada depois da checagem de subida")
http.server.ThreadingHTTPServer(("", 6000), http.server.BaseHTTPRequestHandler).serve_forever()
PY
cat > "$WORK/imagem/Dockerfile" << 'DOCKERFILE'
ARG BASE
FROM ${BASE}
ARG VERSION
ENV EMPIREMUSE_VERSION=${VERSION} PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
COPY . /app/
USER 10001:10001
HEALTHCHECK --interval=2s --timeout=3s --start-period=20s --start-interval=1s CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 6000), 2)"]
CMD ["python", "/app/bot.py"]
DOCKERFILE
must docker run -d --name registro --restart always -p 127.0.0.1:5000:5000 "$REGISTRY_IMAGE"
registry_up() { curl -fsS http://127.0.0.1:5000/v2/; }
must until_ok 60 registry_up
declare -A DIGEST
for version in 2.3.0 2.3.1; do
    must docker build -q --build-arg "BASE=$PYTHON_IMAGE" --build-arg "VERSION=$version" -t "$IMAGE:$version" "$WORK/imagem"
    must docker push -q "$IMAGE:$version"
    DIGEST[$version]="$(docker image inspect -f '{{index .RepoDigests 0}}' "$IMAGE:$version" | sed 's/.*@//')"
done

# Vizinho na rede compartilhada, outro projeto com porta publicada e um serviço do próprio host.
must docker network create --ipv6 proxy
must docker network create outra
must docker run -d --name vizinho --restart always --network proxy "$IMAGE:2.3.0" python /app/server.py tcp:0.0.0.0:8080 "tcp:[::]:8081"
must docker run -d --name outro --restart always --network outra -p 8099:8080 "$IMAGE:2.3.0" python /app/server.py tcp:0.0.0.0:8080
python3 "$HERE/server.py" tcp:0.0.0.0:2399 &
SERVER_PID=$!

# O compose de produção do repositório, com a imagem de teste.
mkdir -p "$PROJECT"
sed "s|^    image: empirecommunity/empiremuse:.*|    image: $IMAGE:2.3.0@${DIGEST[2.3.0]}|" "$REPO/deploy/docker-compose.hostinger.yml" > "$COMPOSE"
echo "DOCKER_GID=999" > "$PROJECT/.env"
uncomment() { # uncomment macs|lock   descomenta exatamente as linhas do bloco opt-in, como o COMPOSE.md manda
    python3 - "$COMPOSE" "$1" << 'PY'
import re
import sys

path, what = sys.argv[1:3]
text = open(path, encoding="utf-8").read()
if what == "macs":
    text, count = re.subn(r'^( +)# (mac_address: "02:45:)', r"\1\2", text, flags=re.M)
    expected = 2
else:
    block = re.compile(r"^      # - type: bind\n(?:      #  .*\n){5}", re.M)
    text, count = block.subn(lambda found: found.group(0).replace("      # ", "      "), text)
    expected = 1
if count != expected:
    sys.exit(f"bloco opt-in fora do formato esperado ({what}: {count})")
open(path, "w", encoding="utf-8").write(text)
PY
}

# ---------- 0. nftables.service ativo ----------
echo "== 0. nftables.service ativo: a parada do guia preserva as regras do Docker"
# O início dele apaga tudo (o nftables.conf começa com `flush ruleset`); o Docker reinicia em seguida e recria as regras, como num boot.
must systemctl start nftables.service
must systemctl reset-failed docker.service
must systemctl restart docker.service
others_run() { is_running registro && is_running vizinho && is_running outro; }
must until_ok 60 others_run
neighbor_online() { docker exec vizinho python -c "import socket; socket.create_connection(('example.com', 443), 5)"; }
must until_ok 30 neighbor_online
# Os comandos são os dos guias, lidos deles: o mesmo bloco nos dois modos.
documented_stop() { sed -n '/^ *if systemctl is-active --quiet nftables/,/^ *systemctl mask nftables/{s/^ *//;p}' "$1"; }
documented_stop "$SRC/COMPOSE.md" > "$WORK/parar-nftables"
must test -s "$WORK/parar-nftables"
must cmp "$WORK/parar-nftables" <(documented_stop "$SRC/README.md")
flushes_on_stop() { systemctl show -p ExecStop nftables.service | has 'flush ruleset'; }
yes "controle: a parada normal do nftables.service apagaria as regras" flushes_on_stop
must systemctl is-active --quiet nftables.service
nft -s list ruleset > "$WORK/regras-antes" 2> /dev/null
must grep -qi docker "$WORK/regras-antes"
yes "o bloco do guia roda" bash "$WORK/parar-nftables"
nft -s list ruleset > "$WORK/regras-depois" 2> /dev/null
no "o nftables.service parou" systemctl is-active --quiet nftables.service
no "o ajuste temporário da parada não sobra" test -e /run/systemd/system/nftables.service.d/sem-flush.conf
yes "o nftables.service ficou mascarado" test "$(systemctl is-enabled nftables.service 2> /dev/null)" = masked
yes "nenhuma regra mudou, nem as do Docker" diff "$WORK/regras-antes" "$WORK/regras-depois"
yes "outro container continua na internet" neighbor_online

# Instalação, como no COMPOSE.md.
mkdir -p "$ETC"
must install -m 0644 "$SRC/empiremuse-egress-compose.nft" "$SRC/COMPOSE.md" "$ETC/"
must install -m 0644 "$SRC/egress-compose-vars.nft.example" "$ETC/egress-compose-vars.nft"
must install -m 0755 "$SRC/check-egress-filter.py" "$SRC/check-egress-compose.py" "$SBIN/"
must install -m 0644 "$SRC/$UNIT.service" "$SRC/$UNIT-check.service" "$SRC/$UNIT-check.timer" "$SRC/$UNIT-alert.service" /etc/systemd/system/
must systemctl daemon-reload
# O comando de recuperação é lido do próprio script e tem de ser o mesmo do COMPOSE.md: o teste roda o que o alerta manda rodar.
RECOVERY="$(sed -n 's/^RECOVERY = "\(.*\)"$/\1/p' "$SBIN/check-egress-compose.py")"
must test -n "$RECOVERY"
RECOVERY="${RECOVERY/"{container}"/$BOT}"
must grep -qF "$RECOVERY" "$SRC/COMPOSE.md"
recover() { sh -c "$RECOVERY"; }

HOST_IP="$(ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')"
address() { docker inspect -f "{{(index .NetworkSettings.Networks \"$2\").$3}}" "$1"; } # address CONTAINER REDE CAMPO
from_host() { python3 -c 'import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 3)' "$1" "$2"; }
from_bot() { docker exec "$BOT" python /app/client.py tcp "$1" "$2" 2> /dev/null | has -x OK; }
open_from_bot() { docker exec "$BOT" python -c "import socket; socket.create_connection(('$1', $2), 5)"; }
destinations() { # os destinos internos, relidos a cada vez: os IPs mudam quando o daemon reinicia
    echo "vizinho da mesma rede|$(address vizinho proxy IPAddress)|8080"
    echo "vizinho da mesma rede por IPv6|$(address vizinho proxy GlobalIPv6Address)|8081"
    echo "container de outra rede|$(address outro outra IPAddress)|8080"
    echo "porta publicada por outro container|$HOST_IP|8099"
    echo "serviço do host pelo IP dele|$HOST_IP|2399"
    echo "serviço do host pelo gateway|$(address "$BOT" proxy Gateway)|2399"
}
traffic_is_filtered() { # traffic_is_filtered MOMENTO
    local label address port bot_address
    while IFS='|' read -r label address port; do
        # Um endereço vazio também daria "negado": a preparação errada não pode passar por prova.
        if [ -z "$address" ]; then bad "$1: $label sem endereço"; continue; fi
        # O host não é filtrado: se ele também não conectasse, o destino estaria fora do ar e a recusa não provaria nada.
        yes "$1: $label está no ar" until_ok 30 from_host "$address" "$port"
        no "$1: $label é negado" from_bot "$address" "$port"
    done < <(destinations)
    bot_address="$(address "$BOT" proxy IPAddress)"
    yes "$1: o bot executa comandos (os negados acima são do filtro)" docker exec "$BOT" python -c "pass"
    yes "$1: a internet passa, com DNS" open_from_bot example.com 443
    yes "$1: o vizinho chega no bot (Traefik)" docker exec vizinho python -c "import socket; socket.create_connection(('$bot_address', 6000), 5)"
    yes "$1: o host chega no bot" python3 -c "import socket; socket.create_connection(('$bot_address', 6000), 5)"
}

# ---------- 1. observação ----------
echo "== 1. observação: MACs ativos, sem trava"
must uncomment macs
must systemctl start "$UNIT"
docker_rules_remain() { diff "$WORK/regras-antes" <(nft -s list ruleset 2> /dev/null | sed '/^table \(inet\|bridge\) empiremuse_egress_compose {/,/^}/d'); }
yes "subir o filtro não mexe nas outras regras" docker_rules_remain
yes "outro container continua na internet com o filtro ativo" neighbor_online
must compose up -d --wait bot
no "não há trava na observação" test -e "$LOCK"
yes "identity aprova o container sem a trava" check identity
no "identity --require-lock reprova a observação" check identity --require-lock
# O MESMO destino tem de ser alcançável aqui: prova que, depois, quem nega é o filtro. Entre redes diferentes o próprio Docker pode negar (depende da
# versão e do backend); esses dois casos têm o controle sem filtro no run-compose-tests.bash, e aqui só se registra o que o Docker faz.
while IFS='|' read -r label address port; do
    case "$label" in
        "container de outra rede" | "porta publicada por outro container")
            if from_bot "$address" "$port"; then echo "  info  o Docker permite: $label"; else echo "  info  o próprio Docker já nega: $label"; fi
            ;;
        *) yes "observação: $label é alcançável" from_bot "$address" "$port" ;;
    esac
done < <(destinations)

# ---------- 2. recusa ----------
echo "== 2. recusa: reload, trava e recriação do bot"
sed -i 's/^define deny_chain = .*/define deny_chain = deny_enforce/' "$ETC/egress-compose-vars.nft"
must systemctl reload "$UNIT"
yes "a trava foi publicada" test -f "$LOCK"
must uncomment lock
must compose up -d --wait bot
yes "identity --require-lock aprova" check identity --require-lock
yes "o vigia aprova" systemctl start "$UNIT-check.service"
traffic_is_filtered "recusa"

echo "== 3. reinício do container e do daemon"
must docker restart "$BOT"
yes "o bot volta depois do restart do container" until_ok 60 is_healthy "$BOT"
yes "identity aprova depois do restart do container" check identity --require-lock
must systemctl restart docker.service
yes "o bot volta sozinho depois do restart do daemon" until_ok 90 is_healthy "$BOT"
yes "os outros containers voltam depois do restart do daemon" until_ok 60 is_running vizinho
must until_ok 60 is_running outro
yes "identity aprova depois do restart do daemon" check identity --require-lock
traffic_is_filtered "depois do daemon"

# ---------- 4. /update ----------
echo "== 4. /update com o comando real do auxiliar e o vigia olhando"
must until_ok 60 registry_up
# Os argumentos saem do modelo do updater (create_template), não de uma cópia aqui. Roda na imagem porque o módulo pede o Python 3.14.
docker run --rm -v "$REPO:/repo:ro" -e PYTHONPATH=/repo "$IMAGE:2.3.0" python -c '
import sys

from empiremuse.updater.proxy import Config, create_template

project, repo, target = sys.argv[1:4]
body = create_template(Config("", "", "empiremuse", project, "bot", repo), target)
host = body["HostConfig"]
args = ["--user", body["User"], "--network", host["NetworkMode"], "--read-only"]
args += [item for value in body["Env"] for item in ("-e", value)]
args += [item for value in host["Binds"] for item in ("-v", value)]
args += [item for value in host["CapDrop"] for item in ("--cap-drop", value)]
args += [item for value in host["SecurityOpt"] for item in ("--security-opt", value)]
args += [item for path, options in host["Tmpfs"].items() for item in ("--tmpfs", f"{path}:{options}")]
entry = body["Entrypoint"]
args += ["--entrypoint", entry[0], body["Image"], *entry[1:], *body["Cmd"]]
sys.stdout.write("\0".join(args) + "\0")
' "$PROJECT" "$IMAGE" "2.3.1@${DIGEST[2.3.1]}" > "$WORK/auxiliar" || { echo "ERRO de preparação: argumentos do auxiliar"; exit 2; }
mapfile -d '' -t HELPER < "$WORK/auxiliar"
touch "$WORK/atualizando"
(
    while [ -e "$WORK/atualizando" ]; do
        check watch --state "$WORK/falhas-update" --failures-to-fail 1 >> "$WORK/vigia-update" 2>&1 || echo REPROVOU >> "$WORK/vigia-update"
    done
) &
WATCH_PID=$!
yes "o auxiliar do /update termina bem" docker run --rm --name empiremuse-updater "${HELPER[@]}"
rm -f "$WORK/atualizando"
wait "$WATCH_PID"
yes "o vigia rodou durante o /update" test -s "$WORK/vigia-update"
no "o vigia não reprovou nenhuma vez durante o /update" grep -m3 -B2 REPROVOU "$WORK/vigia-update"
yes "o bot está na versão nova" test "$(docker exec "$BOT" printenv EMPIREMUSE_VERSION)" = 2.3.1
yes "identity aprova depois do /update" check identity --require-lock
traffic_is_filtered "depois do /update"

# ---------- 5. identidade ----------
echo "== 5. rede nova com o bot no ar: o vigia para o bot na 1a falha"
must docker network connect outra "$BOT"
no "o vigia reprova" systemctl start "$UNIT-check.service"
# A espera do rollback, lida do guia, tem de cobrir também o alerta que a conferência acabou de disparar.
WAIT_FOR_CHECK="$(grep -m1 '^while systemctl show' "$SRC/COMPOSE.md")"
must test -n "$WAIT_FOR_CHECK"
yes "a espera do guia termina" timeout 120 bash -c "$WAIT_FOR_CHECK"
yes "o alerta parou o bot antes do fim da espera" is_stopped "$BOT"
yes "a trava foi retirada" until_ok 30 test ! -e "$LOCK"
alert_tells_recovery() { journalctl --no-pager -u "$UNIT-alert" | has -F "$RECOVERY"; }
yes "o alerta registra o comando de recuperação" until_ok 30 alert_tells_recovery
no "sem a trava, docker start é recusado" docker start "$BOT"
must docker network disconnect outra "$BOT"
yes "o comando de recuperação documentado funciona" recover
yes "o bot volta" until_ok 60 is_healthy "$BOT"
yes "identity aprova depois da recuperação" check identity --require-lock

echo "== 6. uma rede sem mac_address: o próprio bot se recusa a subir"
cp -p "$COMPOSE" "$WORK/compose.bom"
sed -i 's/^\( *\)mac_address: "02:45:4d:00:00:02"/\1# mac_address: "02:45:4d:00:00:02"/' "$COMPOSE"
compose up -d bot > /dev/null 2>&1
yes "o container sai com 78" until_ok 30 exited_with "$BOT" 78
refusal_logged() { docker logs "$BOT" 2>&1 | has 'interface fora do filtro'; }
yes "o motivo está no log do container" until_ok 15 refusal_logged
cp -p "$WORK/compose.bom" "$COMPOSE"
must compose up -d --wait bot
yes "com o mac_address de volta, o bot sobe" check identity --require-lock

echo "== 6b. bot em laço de reinício: o vigia não age, mas a parada alcança o bot"
DATA_VOLUME="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$BOT")"
must test -n "$DATA_VOLUME"
in_data() { docker run --rm --network none -u 0 -v "$DATA_VOLUME:/data" "$IMAGE:2.3.0" "$@"; }
network_state() { docker inspect -f '{{.State.Running}} {{.State.Restarting}} {{range .NetworkSettings.Networks}}[{{.MacAddress}}]{{end}}' "$BOT"; }
is_restarting() { [ "$(docker inspect -f '{{.State.Restarting}}' "$BOT" 2> /dev/null)" = true ]; }
must in_data touch /data/cair
must docker restart "$BOT"
yes "o bot entra em laço de reinício" until_ok 60 is_restarting
loop_end=$((SECONDS + 45))
while [ "$SECONDS" -lt "$loop_end" ]; do
    network_state >> "$WORK/estados-laco"
    check watch --state "$WORK/falhas-laco" --failures-to-fail 1 >> "$WORK/vigia-laco" 2>&1 || echo REPROVOU >> "$WORK/vigia-laco"
done
# Controle: o estado que interessa (entre dois reinícios, sem MAC) apareceu mesmo durante o laço.
yes "o vigia rodou com o bot entre dois reinícios, sem MAC" grep -qxF 'true true [][]' "$WORK/estados-laco"
no "o vigia não reprovou nenhuma vez durante o laço" grep -m3 -B2 REPROVOU "$WORK/vigia-laco"
yes "a trava continua publicada" test -f "$LOCK"
yes "a parada também alcança o bot em laço" check stop-bot
yes "o bot em laço ficou parado" is_stopped "$BOT"
must in_data unlink /data/cair
yes "o comando de recuperação religa o bot depois do laço" recover
yes "o bot volta depois do laço" until_ok 60 is_healthy "$BOT"
yes "identity aprova depois do laço" check identity --require-lock

# ---------- 7. boot ----------
echo "== 7. ordem de boot"
boot() { # derruba tudo e sobe numa transação só, como o boot faz
    systemctl stop docker.{socket,service}
    systemctl stop "$UNIT"
    systemctl reset-failed "$UNIT" docker.{socket,service} 2> /dev/null
    timeout 120 systemctl start "$UNIT.service" docker.service
}
yes "boot normal: a unit e o Docker sobem sem impasse" boot
yes "boot normal: o bot volta sozinho" until_ok 90 is_healthy "$BOT"
yes "boot normal: identity aprova" check identity --require-lock
cp -p "$ETC/egress-compose-vars.nft" "$WORK/vars.bom"
sed -i 's/^define bot_macs = .*/define bot_macs = { 02:42:ac:11:00:02 }/' "$ETC/egress-compose-vars.nft" # carrega, mas a validação reprova
no "boot com o filtro reprovado: o start acusa o erro" boot
no "boot com o filtro reprovado: a unit não fica ativa" systemctl is-active --quiet "$UNIT"
no "boot com o filtro reprovado: não sobra tabela" nft list table inet empiremuse_egress_compose
yes "boot com o filtro reprovado: o Docker sobe mesmo assim" until_ok 60 docker info
yes "boot com o filtro reprovado: os outros containers sobem" until_ok 60 is_running vizinho
yes "boot com o filtro reprovado: o bot não sobe" is_stopped "$BOT"
cp -p "$WORK/vars.bom" "$ETC/egress-compose-vars.nft"
yes "corrigida a causa, o comando de recuperação religa o bot" recover
yes "o bot volta depois da recuperação do boot" until_ok 60 is_healthy "$BOT"
must until_ok 60 is_running outro
traffic_is_filtered "depois da recuperação do boot"

# ---------- 8. parada ----------
echo "== 8. reload com erro e parada da unit"
sed -i 's/^define deny_chain = .*/define deny_chain = cadeia_que_nao_existe/' "$ETC/egress-compose-vars.nft"
no "reload com erro nas variáveis falha" systemctl reload "$UNIT"
yes "a trava antiga continua" test -f "$LOCK"
yes "a tabela antiga continua" nft list table bridge empiremuse_egress_compose
yes "o bot segue rodando" is_running "$BOT"
cp -p "$WORK/vars.bom" "$ETC/egress-compose-vars.nft"
yes "systemctl stop" systemctl stop "$UNIT"
yes "o bot que monta a trava foi parado" is_stopped "$BOT"
no "a tabela inet saiu" nft list table inet empiremuse_egress_compose
no "a tabela bridge saiu" nft list table bridge empiremuse_egress_compose
no "o bot não sobe sem a trava" docker start "$BOT"
yes "os outros containers não foram afetados" is_running vizinho
yes "o comando de recuperação também parte da unit parada" recover
yes "o bot volta depois da parada da unit" until_ok 60 is_healthy "$BOT"

echo
echo "resultado ($BACKEND): $n_ok ok, $failures falha(s)"
[ "$failures" -eq 0 ] || { diagnose; exit 1; }
