# Filtro de saída do bot e do Lavalink (nftables)

Impede que o bot e o Lavalink (o Lavalink é processo filho do bot no host-run, mesmo uid) conectem a destinos internos ou ao próprio host:
redes privadas, CGNAT, link-local (metadados de nuvem), todo o loopback exceto as portas que o bot usa, os endereços locais do host
(IP público, gateways do Docker, IPv6 global) e os equivalentes IPv6. A decisão é do **kernel, por IP de destino na hora de conectar**, para
qualquer cliente (Python e Java) e para TCP e UDP. Redirecionamento e re-resolução de DNS caem na mesma regra, porque o destino final é o que
conta. Não depende de proxy: provou-se que só a fonte `http` do Lavalink respeita `httpConfig`; YouTube, SoundCloud, Vimeo, Bandcamp e Twitch o ignoram.

Escopo: **host-run** (bot como unit systemd no host). No retorno ao container, o equivalente fica em `DOCKER-USER` (backlog, com o mesmo teste).
Esta pasta é a **fase 1: só o repositório e a prova em CI**. Instalar no host é mudança de produção e precisa do OK do dono.

## Arquivos

| Arquivo | Para quê |
| :--- | :--- |
| `empiremuse-egress.nft` | As regras (tabela própria `inet empiremuse_egress`; não toca nas do Docker). |
| `egress-vars.nft.example` | Variáveis: uid do bot, portas locais permitidas, porta fixa do relay, modo (enforça ou observa). |
| `empiremuse-egress-filter.service` | Carrega e mantém a tabela antes do bot; parar o serviço remove a tabela (rollback). |
| `check-egress-filter.sh` | Confere que a tabela existe com as regras; usado no `ExecStartPre` do bot (falha fechada). |
| `test/` | A prova (`run-tests.bash`): netns descartáveis, o mesmo arquivo de regras, clientes Python e Java. |

## Regras (resumo)

1. Quem não é o uid do bot passa (`meta skuid != $bot_uid accept`).
2. `ct state established,related accept`: respostas às conexões que **chegam** (Traefik na 6000, painel na 6100) passam. Só conexões **novas** do bot são filtradas.
3. Exceções exatas (IP:porta, TCP, só `127.0.0.1`): Lavalink, web do bot, relay das rádios ao vivo; e o DNS do resolved (`127.0.0.53:53`, TCP e UDP).
4. Negações: `fib daddr type local` (qualquer endereço do próprio host) e os conjuntos `deny4`/`deny6` (inclui `0.0.0.0/8`, `127.0.0.0/8`, `224.0.0.0/4`, `240.0.0.0/4`
   com o broadcast, NAT64, 6to4, Teredo, ULA, link-local, multicast). O IPv4 mapeado em IPv6 sai como IPv4 e cai nas mesmas regras.
5. Log por taxa limitada (6 por minuto) só com destino e porta, nunca URL.

`192.0.2.0/24` e `2001:db8::/32` (documentação) ficam fora das negações de propósito: a prova os usa como "destino público".

## Portas locais que o bot usa (medido, não suposto)

Medido no host-run (unit `empiremuse-host`, amostras de `ss -tnp` dos processos do cgroup da unit; **amostra curta de 2 minutos**, por isso a primeira
instalação roda em **modo observação por 24 h**, abaixo):

| Destino | Quem disca | Por quê |
| :--- | :--- | :--- |
| `127.0.0.1:8090` | bot (Python) | REST e WebSocket do Lavalink local (`lavalink_port`). |
| `127.0.0.1:6000` | bot (Python) | o RPC do bot conecta ao próprio `/ws` (`RPC_SERVER=ws://localhost:$PORT/ws`) (`bot_web_port`). |
| `127.0.0.1:<RADIO_RELAY_PORT>` | Lavalink | o relay local das rádios ao vivo (`relay_port`; **0 = sem exceção**, a rádio ao vivo falha visivelmente). |
| `127.0.0.53:53` | bot e Lavalink | DNS do systemd-resolved (`/etc/resolv.conf`). |

Não precisam de exceção: Mongo Atlas, Discord, YouTube e demais fontes (destinos públicos); o painel (ele disca **para** o bot, na 6100; a resposta passa por `ct established`);
o socket do updater (Unix, fora do filtro). O bot **não** disca para a rede `172.21.0.0/24`.

### Como acrescentar uma porta

1. Descubra que o bot realmente precisa dela (`ss -tnp` filtrando o cgroup da unit, em modo observação por um dia, e leia o log `empiremuse-egress`).
2. Acrescente **IP exato e porta** em `empiremuse-egress.nft` (nunca uma faixa nem a rede inteira) e uma variável em `egress-vars.nft.example`.
3. Acrescente o caso permitido **e** o caso vizinho negado (outra porta no mesmo IP) em `test/run-tests.bash`. A prova roda no CI.
4. Justifique no PR: tudo que o bot alcança, o Lavalink também alcança.

## Instalação no host (produção: só com o OK explícito do dono)

Proposta, a executar depois do merge da fase 1; cada passo com verificação e rollback:

1. Copiar `empiremuse-egress.nft`, `egress-vars.nft` (de `egress-vars.nft.example`, com `define relay_port` da porta fixa e `deny_chain = deny_observe`), este README e
   a unit para `/etc/empiremuse/egress/` e `/etc/systemd/system/`; `check-egress-filter.sh` para `/usr/local/sbin/` (root, 0755).
   Verificar: `nft -c -I /etc/empiremuse/egress -f /etc/empiremuse/egress/empiremuse-egress.nft`.
2. **Modo observação (24 h):** `systemctl enable --now empiremuse-egress-filter`. As negações só contam e registram (`journalctl -k | grep empiremuse-egress`,
   `nft list chain inet empiremuse_egress output`). Qualquer linha de log de destino legítimo = acrescentar a porta (seção acima) antes de enforçar.
3. **Enforçar:** trocar para `define deny_chain = deny_enforce` e `systemctl restart empiremuse-egress-filter`. Verificar como o uid do bot
   (`setpriv --reuid=10001 --regid=10001 --clear-groups curl -m 3 http://169.254.169.254/` falha; um destino público funciona).
4. **Falha fechada no bot:** a unit transient do bot (`restart.sh`) ganha `-p Requires=empiremuse-egress-filter.service -p After=empiremuse-egress-filter.service`
   e `-p ExecStartPre=+/usr/local/sbin/check-egress-filter.sh --enforce 10001`. Sem a tabela, o bot não sobe.
   Reiniciar o bot e conferir no Discord: YouTube, mp3 direto, rádio ao vivo, SoundCloud, e um link interno recusado.

**Rollback** (cada passo é independente): `systemctl disable --now empiremuse-egress-filter` (a unit remove a tabela `inet empiremuse_egress`; nada mais) e,
se o passo 4 foi aplicado, retirar as três propriedades da unit do bot e reiniciá-lo. Sem a tabela e sem as propriedades, o bot volta ao estado de antes.

## A prova (`test/run-tests.bash`)

Roda **só dentro de namespaces de rede criados pelo script** (nenhuma regra toca a rede do host nem do runner): o netns `H` (o "host": filtro e clientes) e o netns `R`
(o "resto do mundo", dono de todos os destinos), ligados por veth. Cobre, para o uid do bot, Python (socket, asyncio e urllib) e Java (`Socket`, `HttpClient`,
`HttpURLConnection`): IP literal (decimal, hexadecimal, octal e forma curta), nome em `/etc/hosts` que resolve para interno, redirecionamento de público para interno, userinfo,
IPv4 mapeado, IPv6, o IP local do host (o caso `fib local`), UDP, broadcast e multicast; os permitidos exatos; e os controles (sem o filtro tudo é alcançável; outro uid não
é afetado; a resposta a uma conexão que chega passa; `check-egress-filter.sh` reprova sem a tabela e no modo observação com `--enforce`; `relay_port = 0` sem exceção).
Rodar localmente: como root, `JAVA_BIN=... JAVA_CLASSES=... deploy/egress-filter/test/run-tests.bash` (veja o cabeçalho do script).

## Limites

- Filtra por IP e porta de destino, não por nome nem por conteúdo.
- Vale para o bot inteiro (também protege o bot, que não precisa de destino interno além do listado).
- Só o host-run; o container volta com o equivalente em `DOCKER-USER`.
- O uid do bot roda sem `CAP_NET_ADMIN` nem `CAP_NET_RAW` e com `NoNewPrivileges` (unit `empiremuse-host`): não cria túnel nem socket raw para contornar. Mantenha assim.
