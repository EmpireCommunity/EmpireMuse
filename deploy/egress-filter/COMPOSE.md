# Filtro de saída do bot em container (modo compose)

O mesmo objetivo do [modo host](README.md): o bot e o Lavalink só conectam à internet, nunca a destinos internos. Aqui os dois rodam **no container do
bot**, e o filtro nega, por destino na hora de conectar, os outros containers (da mesma rede do Docker ou de outra), o próprio host (gateways, IP
público, portas publicadas), a rede local, os metadados de nuvem e os equivalentes IPv6. A decisão e as alternativas descartadas estão no
[ADR-0008](../../docs/adr/0008-filtro-de-saida-compose.md).

É **opcional**: com os blocos do compose comentados, como vêm, nada muda. Instalar altera o firewall do host e recria o container do bot.

## Como funciona

1. **Regras** (`empiremuse-egress-compose.nft`): duas tabelas próprias, `inet` e `bridge`, as duas com o nome `empiremuse_egress_compose`. As do Docker
   não são tocadas, com o backend `iptables` ou `nftables`.
2. **Identidade:** o bot é reconhecido por um **MAC fixo em cada rede dele** (`mac_address` no compose). O MAC sobrevive à recriação e ao `/update` e
   vale para IPv4 e IPv6. Pacotes de outros containers nunca entram nas nossas cadeias.
3. **Trava:** `/run/empiremuse-egress-compose/trava.json`, com os MACs lidos das tabelas em uso. Só existe com o filtro validado **no modo que recusa**.
   O container a monta: sem o arquivo o Docker não o inicia, e o bot confere na subida se todas as interfaces ativas dele estão na lista (senão sai com o
   código 78 e o motivo no log).
4. **Vigia**, a cada minuto: as tabelas têm de ser iguais às aprovadas e o container tem de ser o que o filtro reconhece. Container errado: para o bot na
   hora. Tabela alterada, ou Docker sem resposta ou fora do ar sem ter sido parado de forma limpa: na segunda falha seguida. Container parado, ausente (o meio de um
   `/update`) ou entre dois reinícios não é falha.

A regra que amarra tudo: **trava retirada, bot parado; só então as tabelas saem.**

| Arquivo | Onde fica no host |
| :--- | :--- |
| `empiremuse-egress-compose.nft`, `egress-compose-vars.nft` (do `.example`), este `COMPOSE.md` | `/etc/empiremuse/egress-compose/` |
| `check-egress-compose.py` **e** `check-egress-filter.py` (o primeiro usa o segundo) | `/usr/local/sbin/` |
| `empiremuse-egress-compose.service`, `-check.service`, `-check.timer` e `-alert.service` | `/etc/systemd/system/` |

## Requisitos

- Linux com systemd, nftables e Python 3.12 ou mais novo no host.
- **Docker Engine 25.0.3** e **Docker Compose 2.24.0**, ou mais novos (os primeiros que enviam e preservam o MAC por rede). Um container criado no
  Engine 25.0.0 ou 25.0.1 tem de ser recriado.
- Redes do tipo `bridge`. **Fora do suporte:** `overlay`, `macvlan`, `ipvlan`, Docker *rootless*, `live-restore` ligado, Docker Desktop e Pterodactyl.
- O container como o compose do repositório o define: `cap_drop: ALL`, sem `cap_add`, sem `privileged`, usuário 10001, seccomp ligado.

O comando `check-egress-compose.py identity` confere o Docker, as redes e o container, e diz o que falta.

## O que descomentar em cada compose

| Arquivo | Redes do bot | MACs |
| :--- | :--- | :--- |
| `docker-compose.yml`; `docker-compose.hostinger-sem-traefik.yml` | `default` | `02:45:4d:00:00:01` |
| `docker-compose.yml` + `docker-compose.traefik.yml`; `docker-compose.hostinger.yml` | `default` e `proxy` | o anterior e `02:45:4d:00:00:02` |
| `docker-compose.yml` + `docker-compose.deps.yml` | `default`, com o Mongo | o primeiro, e `02:45:4d:00:00:03` **no Mongo** |

- **Outra rede** (por exemplo, a de um painel): dê a ela um `mac_address` próprio e acrescente-o em `bot_macs`. Uma rede sem MAC aprovado impede a subida.
- **Dois bots no mesmo host:** MACs diferentes para cada um; repetido na mesma rede, os dois perdem conexão. As units atendem um projeto só (`EGRESS_BOT_ARGS`,
  abaixo).
- Use endereços locais unicast (`02:...`), fora do prefixo `02:42`, que é o do próprio Docker.

## Exceções (`egress-compose-vars.nft`)

Vazias por padrão. Aplique com `systemctl reload empiremuse-egress-compose`.

- **Mongo do `docker-compose.deps.yml`:** descomente o `mac_address` dele e use `define mongo_macs = { 02:45:4d:00:00:03 }`. Libera só a porta TCP 27017 daquele
  container. Um Mongo em outro projeto, no host ou na rede local não tem exceção.
- **DNS em endereço privado** (o roteador, por exemplo): só é preciso se `docker exec empiremuse cat /etc/resolv.conf` mostrar, na linha `ExtServers`, um
  endereço privado **sem** `host(...)`. Com `host(...)` é o Docker que consulta, fora do filtro. Use `define dns_servers4 = { 192.168.1.1 }`. Se o servidor for um container da mesma rede, dê a ele um
  `ipv4_address` fixo: o endereço pode mudar na recriação, e a exceção passaria a valer para outro container.
- **Host que sai para a internet por uma ponte** (`br0`, `vmbr0`, comum em virtualização): `define uplink_bridges = { "br0" }`. Nunca uma ponte do Docker.

Outro projeto, serviço, uid ou nome de container: crie `/etc/empiremuse/egress-compose/check.env` com
`EGRESS_BOT_ARGS=--project nome --service bot --uid 10001 --container nome`. O comando de recuperação do alerta usa o nome do `--container`; nos exemplos abaixo ele é
`empiremuse`.

## Instalar

Como root, com todos os comandos **na raiz do repositório**. Guarde uma cópia do compose antes de editar. Os `docker compose` abaixo são os do compose base: troque o
`-f deploy/docker-compose.yml --env-file .env` pelo que você já usa (todos os `-f`, na mesma ordem, ou nenhum, na pasta do projeto de um gerenciador de VPS).

### 1. Preparar

> **O `nftables.service` deixa de carregar o `/etc/nftables.conf`.** As regras que você mantém ali seguem ativas só até o próximo boot. Se depende delas, carregue-as por
> outra unit, sem o `flush ruleset`, antes de instalar. Um serviço com `PartOf=nftables.service` para junto com ele: liste-os antes com
> `systemctl show -p ConsistsOf --value nftables.service` e religue-os depois.

```sh
mkdir -p /etc/empiremuse/egress-compose
# Registro único dos dois modos do filtro, gravado só na primeira vez: depois disso a resposta já seria "masked".
[ -s /etc/empiremuse/nftables.service.estado-anterior ] || systemctl is-enabled nftables.service > /etc/empiremuse/nftables.service.estado-anterior
if systemctl is-active --quiet nftables.service; then
    # A parada normal dele no Debian é `nft flush ruleset`, que apaga também as regras do Docker. Este ajuste temporário a troca por uma que não apaga nada.
    mkdir -p /run/systemd/system/nftables.service.d
    printf '[Service]\nExecStop=\n' > /run/systemd/system/nftables.service.d/sem-flush.conf
    systemctl daemon-reload
    [ -z "$(systemctl show -p ExecStop --value nftables.service)" ] && systemctl stop nftables.service
    # Já parado, o ajuste sai: senão ficaria valendo até o próximo boot, mesmo depois do rollback.
    systemctl is-active --quiet nftables.service || { rm -f /run/systemd/system/nftables.service.d/sem-flush.conf; systemctl daemon-reload; }
fi
systemctl mask nftables.service
systemctl is-active nftables.service   # tem de responder "inactive"; senão, pare aqui: iniciar o filtro o pararia do jeito normal
# Se responder "failed", ele não está rodando: use `systemctl reset-failed nftables.service` e confira de novo.
install -m 0644 deploy/egress-filter/empiremuse-egress-compose.nft deploy/egress-filter/COMPOSE.md /etc/empiremuse/egress-compose/
install -m 0644 deploy/egress-filter/egress-compose-vars.nft.example /etc/empiremuse/egress-compose/egress-compose-vars.nft
install -m 0755 deploy/egress-filter/check-egress-filter.py deploy/egress-filter/check-egress-compose.py /usr/local/sbin/
install -m 0644 deploy/egress-filter/empiremuse-egress-compose*.service deploy/egress-filter/empiremuse-egress-compose-check.timer /etc/systemd/system/
systemctl daemon-reload
```

### 2. Observar (24 h ou mais)

O `.example` já vem em `deny_observe`: conta e registra, sem negar. Ajuste as exceções, descomente **só** os `mac_address` e recrie o bot:

```sh
systemctl enable --now empiremuse-egress-compose
docker compose -f deploy/docker-compose.yml --env-file .env up -d
/usr/local/sbin/check-egress-compose.py identity            # tem de aprovar o container
journalctl -k | grep empiremuse-egress-compose              # o que seria negado, uma vez por destino e hora
```

Todo destino legítimo que aparecer precisa de uma exceção acima antes do próximo passo. Rotinas semanais ou mensais pedem uma observação mais longa.

### 3. Enforçar

Arme antes um desfazer automático, para o caso de o filtro cortar algo essencial (o bot ainda não monta a trava, então ele não é parado):

```sh
systemd-run --unit=egress-compose-undo --on-active=10m /usr/bin/systemctl stop empiremuse-egress-compose
sed -i 's/^define deny_chain = .*/define deny_chain = deny_enforce/' /etc/empiremuse/egress-compose/egress-compose-vars.nft
systemctl reload empiremuse-egress-compose
```

Confira a música, o painel e o banco. Depois desarme e confirme que o filtro continua ativo (o desfazer pode ter disparado nesse meio tempo):

```sh
systemctl stop egress-compose-undo.timer
systemctl is-active empiremuse-egress-compose && test -f /run/empiremuse-egress-compose/trava.json && echo ativo
```

Só então descomente as 6 linhas da **trava** em `volumes` e recrie o bot. A recriação também encerra as conexões abertas durante a observação.

```sh
docker compose -f deploy/docker-compose.yml --env-file .env up -d
/usr/local/sbin/check-egress-compose.py identity --require-lock
systemctl enable --now empiremuse-egress-compose-check.timer
```

Mantenha a forma longa do volume, com `create_host_path: false`: na forma curta o Docker criaria uma pasta no lugar da trava que falta.

## Recuperar

**Nada religa o bot sozinho.** Depois de um boot sem a trava, de uma parada pelo vigia ou de um `stop` da unit, o bot fica parado até alguém corrigir a causa e
rodar o comando que o alerta mostra no journal:

```sh
systemctl reload-or-restart empiremuse-egress-compose && docker start empiremuse
```

Ele valida as tabelas, recria a trava e só então inicia o bot. Para achar a causa:

```sh
journalctl -u empiremuse-egress-compose -u empiremuse-egress-compose-check -u empiremuse-egress-compose-alert -n 50
docker logs --tail 20 empiremuse
```

| Sintoma | Causa provável |
| :--- | :--- |
| `docker start` diz que o caminho da trava não existe | o filtro não está ativo no modo que recusa |
| o container sai com o código 78 | uma rede do bot sem `mac_address`, ou com um que não está em `bot_macs` |
| o vigia parou o bot | o motivo está em `empiremuse-egress-compose-check`: rede nova, bloco apagado do compose, tabela alterada por fora |

## No dia a dia

- **Trocar regras ou variáveis:** sempre `systemctl reload empiremuse-egress-compose`. Um erro de sintaxe deixa tudo como estava; uma validação reprovada para o
  bot. `stop` e `restart` da unit **param o bot**. Um `nft -f` manual faz o vigia parar o bot.
- **`/update`, "Update project" e `docker compose up`:** nada a fazer, porque o bloco está no próprio compose. Ao trocar o compose pelo do repositório, descomente
  tudo de novo: sem o bloco, o vigia para o bot em até um minuto.
- **Voltar à observação:** desligue o vigia e espere o que estiver em andamento (passo 1 do rollback), comente a trava e recrie o bot; só depois troque para
  `deny_observe` e faça o `reload`.

## Rollback (nesta ordem)

> **O modo host também está instalado neste servidor?** Os dois dividem a máscara do `nftables.service` e o `check-egress-filter.py`: pule o passo 4 enquanto o outro
> estiver em uso, não apague o script e, ao atualizar, copie os scripts dos dois juntos.

1. Desligue o vigia e espere terminar a conferência ou o alerta que já estiver em andamento: desligar o timer não os encerra, e eles parariam o bot recriado sem a trava.
   Não use `systemctl stop` neles, que pode contar como falha e disparar o alerta.

```sh
systemctl disable --now empiremuse-egress-compose-check.timer
while systemctl show -p ActiveState,Job empiremuse-egress-compose-check.service empiremuse-egress-compose-alert.service | grep -qE 'activating|^Job=[1-9]'; do sleep 1; done
rm -f /run/empiremuse-egress-compose-watch/falhas
```

2. Comente a trava no compose (os `mac_address` podem ficar) e recrie o bot com o `docker compose … up -d` da instalação.
3. `systemctl disable --now empiremuse-egress-compose`: remove só as duas tabelas.
4. Se o `/etc/empiremuse/nftables.service.estado-anterior` diz `enabled` ou `disabled`: `systemctl unmask nftables.service` e, se era `enabled`, `systemctl enable nftables.service`. Antes,
   confira se o `/etc/nftables.conf` começa com `flush ruleset`: ele apagaria as tabelas do Docker no próximo boot.
   Por fim, apague o registro: `rm -f /etc/empiremuse/nftables.service.estado-anterior`.

## Limites

- Filtra por IP e porta de destino, não por nome nem por conteúdo. DNS e destinos públicos seguem livres.
- O loopback do container e o próprio IP dele não passam pelo host: as portas do próprio bot (web, painel, Lavalink e relay) ficam fora do filtro e contam com a
  autenticação de cada uma.
- **Um vizinho da mesma rede do Docker dá timeout**, não recusa imediata: o gancho `forward` da tabela `bridge` só aceita `drop`. Nos demais destinos a recusa é na hora.
- Se alguém com root apagar as tabelas com o bot no ar, o vigia age em até 2 minutos.
- O filtro protege os outros a partir do bot; não substitui a autenticação do banco nem limita quem conecta **no** bot.

## A prova (`test/`)

- `run-compose-tests.bash`: rede de verdade em namespaces descartáveis, IPv4 e IPv6. Todo destino negado é testado antes **sem** o filtro e tem de ser alcançável. Com
  o módulo `br_netfilter` carregado, repete os casos com ele ligado e desligado (sem o módulo, avisa que pulou; `BR_NETFILTER=require` torna a falta um erro).
- `mutation-compose-tests.bash`: cada alteração das regras tem de ser pega pela prova.
- `docker-compose-tests.bash`: Docker de verdade, **só no runner do CI** (recusa qualquer outra máquina), com os backends `iptables` e `nftables`: `nftables.service` ativo, instalação,
  reinício do daemon, `/update` com o comando real do auxiliar, rede nova com o bot no ar, laço de reinício, ordem de boot e recuperação. Antes de cada destino
  negado, o host confirma que ele está no ar.
- `tests/deploy/test_egress_compose_check.py` e `tests/runtime/test_egress_lock.py`: as regras puras do check e da checagem de subida.
