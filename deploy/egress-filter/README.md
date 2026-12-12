# Filtro de saída do bot e do Lavalink (nftables)

Impede que o bot e o Lavalink (o Lavalink é processo filho do bot no host-run, mesmo uid) conectem a destinos internos ou ao próprio host:
redes privadas, CGNAT, link-local (metadados de nuvem), todo o loopback exceto as portas que o bot usa, os endereços locais do host
(IP público, gateways do Docker, IPv6 global) e os equivalentes IPv6. A decisão é do **kernel, por IP de destino na hora de conectar**, para
qualquer cliente (Python e Java) e para TCP e UDP. Redirecionamento e re-resolução de DNS caem na mesma regra, porque o destino final é o que
conta. Não depende de proxy: só a fonte `http` do Lavalink respeita `httpConfig`; YouTube, SoundCloud, Vimeo, Bandcamp e Twitch o ignoram.
A decisão e as alternativas descartadas estão no [ADR-0007](../../docs/adr/0007-filtro-de-saida-nftables.md).

> **Este documento é o do modo host** (bot como unit systemd). Para o bot **em container**, o modo mais comum entre quem hospeda sozinho, o filtro é outro
> conjunto de regras, com instalação própria: [`COMPOSE.md`](COMPOSE.md). Os dois são independentes e podem conviver no mesmo host.

Estas regras estão na **fase 1: só o repositório e a prova em CI**. Instalar no host é mudança de produção e precisa do OK do dono.

## Arquivos

| Arquivo | Para quê |
| :--- | :--- |
| `empiremuse-egress.nft` | As regras (tabela própria `inet empiremuse_egress`; não toca nas do Docker). |
| `egress-vars.nft.example` | Variáveis: uid do bot, portas locais permitidas, porta fixa do relay, exceções extras, modo (recusa ou observa). |
| `empiremuse-egress-filter.service` | Carrega e mantém a tabela antes do bot; `reload` troca as regras de forma atômica; `Conflicts=nftables.service`. |
| `check-egress-filter.py` | **Valida** uma tabela nova em *mundo fechado* (só as expressões permitidas por classe de regra) e (com `--env` e `--runtime-dir`) as portas que o bot vai usar, e grava o retrato aprovado; também **compara** a tabela viva com o retrato (o vigia). Usado no `ExecStartPre` do bot, na unit do filtro (instalação e reload) e no vigia. |
| `check-egress-env.py` | Usado pelo anterior com `--env`: junta o env do bot, o `config.json` e o `.env` do diretório de execução na mesma ordem do bot. |
| `empiremuse-egress-check.service` e `.timer` | O vigia: a cada minuto exige da tabela viva a **igualdade com o retrato** que a unit do filtro gravou depois de validá-la (contadores e os elementos dinâmicos de `seen4`/`seen6` não contam) **e** que ela passe de novo na validação em mundo fechado no modo que recusa; depois de **2 falhas consecutivas** (1 a 2 minutos), `empiremuse-egress-alert.service` registra o alerta e para o bot. |
| `test/` | A prova: `run-tests.bash` (netns descartáveis) e `mutation-tests.bash` (cada mutante das regras tem de ser pego). Os `*compose*` são do modo compose. |
| `*egress-compose*` e `COMPOSE.md` | O filtro do bot em container. |

## Regras (resumo)

1. **Despacho positivo:** `meta skuid <uid do bot> jump bot_out`. Quem não é o bot não entra na cadeia e segue a policy `accept`. Os pacotes gerados pelo kernel
   (NDP, MLD, IGMP) não têm dono, nunca casam `meta skuid` e portanto nunca são filtrados (o desenho anterior, com `!=`, derrubava o NDP IPv6 do host inteiro).
2. Em `bot_out`: `ct state established` e `ct state related` só de ICMP (respostas às conexões que **chegam**, Traefik na 6000 e painel na 6100; erros de destino). Só conexões **novas** do bot são filtradas.
3. Exceções exatas (IP:porta, TCP, só `127.0.0.1`): Lavalink e web do bot, o relay das rádios ao vivo, e as extras de `allow_loopback_tcp`; o DNS do resolved (`127.0.0.53:53`, TCP e UDP).
4. Negações: `fib daddr type local` (qualquer endereço do próprio host) e os conjuntos `deny4`/`deny6` (0.0.0.0/8, 127.0.0.0/8, 224.0.0.0/4, 240.0.0.0/4 com o broadcast,
   6to4, NAT64, Teredo, ULA, link-local, site-local, `::/96`, multicast). O IPv4 mapeado em IPv6 sai como IPv4 e cai nas mesmas regras.
5. Veredito: `deny_enforce` **recusa na hora** (RST no TCP, ICMP nos demais: o cliente vê o erro em vez de esperar o timeout; com `drop`, `localhost` → `::1` custava segundos de espera);
   `deny_observe` só deixa passar. Log com o prefixo `empiremuse-egress`, **uma vez por destino e porta** (conjuntos `seen4`/`seen6`, 1 h), só destino e porta, nunca URL.

`192.0.2.0/24` e `2001:db8::/32` (documentação) ficam fora das negações de propósito: a prova os usa como "destino público".

## Portas locais que o bot usa (medido, não suposto)

Medido no host-run (unit `empiremuse-host`, amostras de `ss -tnp` dos processos do cgroup da unit; **amostra curta de 2 minutos**, por isso a primeira instalação roda
em **modo observação**, abaixo):

| Destino | Quem disca | Por quê |
| :--- | :--- | :--- |
| `127.0.0.1:8090` | bot (Python) | REST e WebSocket do Lavalink local (`lavalink_port`; é o `SERVER_PORT`, padrão 8090). |
| `127.0.0.1:6000` | bot (Python) | o RPC do bot conecta ao próprio `/ws` (`RPC_SERVER=ws://localhost:$PORT/ws`) (`bot_web_port`; é o `PORT`). |
| `127.0.0.1:<RADIO_RELAY_PORT>` | Lavalink | o relay local das rádios ao vivo (`relay_port`; **0 = sem exceção**, a rádio ao vivo falha visivelmente). |
| `127.0.0.53:53` | bot e Lavalink | DNS do systemd-resolved (`/etc/resolv.conf`). |

Não precisam de exceção: Mongo Atlas, Discord, YouTube e demais fontes (destinos públicos); o painel (ele disca **para** o bot, na 6100; a resposta passa por `ct established`);
o socket do updater (Unix, fora do filtro). O bot **não** disca para a rede `172.21.0.0/24`.

### Como acrescentar uma porta

1. Descubra que o bot realmente precisa dela (modo observação por um dia; `journalctl -k | grep empiremuse-egress` e `nft list set inet empiremuse_egress seen4`).
2. Para um destino em `127.0.0.1`, acrescente **IP exato e porta** em `extra_loopback_tcp` no `/etc/empiremuse/egress/egress-vars.nft` (`{ 127.0.0.1 . 0, 127.0.0.1 . 27017 }`; o `127.0.0.1 . 0` é um marcador).
   **Só `allow_loopback_tcp` se estende sem código.** Para qualquer outro destino, protocolo ou resolvedor, uma regra exata nova em `empiremuse-egress.nft` (nunca uma faixa nem a rede inteira) **não basta**: o
   `check-egress-filter.py` reprova qualquer `accept` de uma classe que ele não conhece, e então o bot não sobe e o vigia o para. Uma regra nova precisa também da **classe dela no check** (forma exata, uma vez só) e
   do teste: o caso permitido **e** o vizinho negado em `test/run-tests.bash`, mais a mutação do check correspondente.
3. Aplique com **`systemctl reload empiremuse-egress-filter`** (atômico; não reinicia o bot).
4. Justifique no PR: tudo que o bot alcança, o Lavalink também alcança.

### Quem hospeda sozinho (host-run)

- **Mongo local** (`127.0.0.1:27017` ou o `MONGO_LOCAL_PORT`): não vem liberado. Acrescente `127.0.0.1 . 27017` em `extra_loopback_tcp` (acima).
- **DNS:** só `127.0.0.53:53` (systemd-resolved) é liberado entre os destinos locais. Com outro resolvedor local (`127.0.0.1:53`, dnsmasq, unbound), o bot não resolve nomes. Resolvedores públicos (ex.: `8.8.8.8:53`) **não** são bloqueados por este filtro (ele nega só destinos internos e locais; bloquear DNS público seria uma decisão de política à parte); o `check-egress-filter.py` **avisa** quando o `resolv.conf` não aponta para `127.0.0.53`. Para liberar o seu resolvedor é preciso uma regra exata **e** a classe dela no `check-egress-filter.py` com teste (veja "Como acrescentar uma porta": só `allow_loopback_tcp` se estende sem código); sem isso o check reprova a regra e o bot não sobe.
- **Bot em container:** use o [`COMPOSE.md`](COMPOSE.md).

## Instalação no host (produção: só com o OK explícito do dono)

Proposta, a executar depois do merge da fase 1; cada passo com verificação e rollback. **O filtro só entra em um bot que já roda com `RADIO_RELAY_PORT` definida** (porta fixa do relay, mudança do bot) e o
`relay_port` do filtro igual a ela: o `check-egress-filter.py --env … --runtime-dir …` confere os dois lados e reprova a deriva.

1. **Preparar:** criar o diretório (`mkdir -p /etc/empiremuse/egress`), registrar o estado atual com `[ -s /etc/empiremuse/nftables.service.estado-anterior ] || systemctl is-enabled nftables.service > /etc/empiremuse/nftables.service.estado-anterior` (o rollback o restaura; o registro é um só para os dois modos do filtro e não é regravado, porque depois a resposta já seria `masked`) e então
   parar e mascarar o `nftables.service` com o bloco abaixo (o `/etc/nftables.conf` do Debian começa com `flush ruleset` e apagaria as tabelas do Docker e esta; a unit do filtro também tem `Conflicts=nftables.service`, que o
   pararia do jeito normal); `systemctl is-active nftables.service` tem de responder `inactive` antes do passo 2 (se responder `failed`, ele não está rodando: use `systemctl reset-failed nftables.service` e confira de novo);
   conferir que `/etc/resolv.conf` aponta para `127.0.0.53`. Copiar `empiremuse-egress.nft`, `egress-vars.nft` (de `egress-vars.nft.example`, com `relay_port` = `RADIO_RELAY_PORT` do bot e `deny_chain = deny_observe`), este README
   e as units para `/etc/empiremuse/egress/` e `/etc/systemd/system/`; `check-egress-filter.py` **e** `check-egress-env.py` para `/usr/local/sbin/` (root, 0755). Criar `/etc/empiremuse/egress/check.env` com
   `EGRESS_UID=10001` (igual ao `bot_uid` do `egress-vars.nft`) e `EGRESS_CHECK_ARGS=--env <caminho da credencial do bot> --runtime-dir <pasta>` (as units do filtro e do vigia leem este arquivo). A `<pasta>` é o `EMPIREMUSE_HOME` do bot, que a credencial tem de definir; se a unit do bot a monta
   em outro lugar com `BindPaths=`, use a mesma forma dele, `<pasta do host>:<pasta na unit>`. **A credencial e TODOS os diretórios do caminho dela (até `/`) têm de ser do root e sem escrita para grupo e outros**
   (o check recusa o contrário: quem edita o env decide o que ele aprova; um diretório sticky como `/var/tmp` é aceito como ancestral). **Não coloque a credencial diretamente em `/var/tmp`** (ele é 1777 e o arquivo precisa estar num subdiretório do root, com modo sem escrita para grupo e outros): use um subdiretório do root
   (exemplo: `/var/tmp/empiremuse/bot.env.json`, do root, modo 0600, com o diretório `empiremuse` do root, modo 0755). **Antes do passo 1 confira dono e modo** de cada componente do caminho: `namei -l <caminho da credencial>`.
   As units do filtro e do vigia não usam `PrivateTmp`, de propósito, para enxergar o mesmo `/var/tmp` do host. Verificar: `nft -c -I /etc/empiremuse/egress -f /etc/empiremuse/egress/empiremuse-egress.nft` e `systemctl daemon-reload`.

   > **O `nftables.service` deixa de carregar o `/etc/nftables.conf`.** As regras que você mantém ali seguem ativas só até o próximo boot. Se depende delas, carregue-as por
   > outra unit, sem o `flush ruleset`, antes de instalar. Um serviço com `PartOf=nftables.service` para junto com ele: liste-os antes com
   > `systemctl show -p ConsistsOf --value nftables.service` e religue-os depois.

   ```sh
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
   ```

2. **Modo observação (24 h ou mais):** `systemctl enable --now empiremuse-egress-filter` (o bot ainda sem o `Requires=`). As negações só contam e registram. Revisar `journalctl -k | grep empiremuse-egress` e
   `nft list set inet empiremuse_egress seen4` (cada destino aparece uma vez). Qualquer destino legítimo = acrescentar a porta (seção acima) antes de enforçar. **24 h podem não cobrir rotinas raras** (semanais, mensais: backups, atualizações, relatórios): estenda a observação se houver alguma.
3. **Enforçar:** *antes*, armar o desfazer automático, no padrão do `deploy/host/cf-firewall.sh`: `systemd-run --unit=egress-undo --on-active=10m /usr/sbin/nft delete table inet empiremuse_egress`.
   Trocar para `deny_chain = deny_enforce` e `systemctl reload empiremuse-egress-filter`. **Reiniciar o bot** (`restart.sh`): as conexões abertas durante a observação a destinos negados continuam passando por `ct established` até o reinício.
   Verificar como o uid do bot (`setpriv --reuid=10001 --regid=10001 --clear-groups curl -m 3 http://169.254.169.254/` falha na hora; um destino público funciona) e no Discord (YouTube, mp3 direto, rádio ao vivo, SoundCloud e um link interno recusado).
   *Antes de desarmar*, confirme os dois estados: `nft list table inet empiremuse_egress` (a tabela tem de existir) e `systemctl is-active egress-undo.timer` (se o desfazer já disparou, a tabela foi removida:
   o filtro está inativo, reaplique-o com `systemctl reload empiremuse-egress-filter` e refaça as verificações). Só então desarmar: `systemctl stop egress-undo.timer`. *Depois de desarmar*, confirme de novo `nft list table inet empiremuse_egress`: o timer pode ter disparado entre a checagem e o `stop`; se a tabela não existir, reaplique o filtro com `systemctl reload empiremuse-egress-filter` e refaça as verificações.
4. **Falha fechada:** a unit transient do bot (`restart.sh`) ganha `-p Requires=empiremuse-egress-filter.service -p After=empiremuse-egress-filter.service` e
   `-p ExecStartPre=+/usr/bin/python3 -I /usr/local/sbin/check-egress-filter.py --enforce --uid 10001 --env <credencial> --runtime-dir <pasta>`. Sem a tabela, o bot não sobe. O `ExecStartPre` confere também o env do bot (deriva de `PORT`, `SERVER_PORT` ou `RADIO_RELAY_PORT` barra o início); o vigia **não** (ele só vê a tabela). Ligar o vigia: `systemctl enable --now empiremuse-egress-check.timer`.

**Atenção ao `Requires=`:** com o passo 4, `systemctl stop` do filtro **para o bot** e `systemctl restart` do filtro **reinicia o bot**. Para trocar as regras ou acrescentar uma porta use sempre `systemctl reload empiremuse-egress-filter`. Se a unit do filtro estiver **failed** (por exemplo, o check do início reprovou), conserte a causa e use **`systemctl start empiremuse-egress-filter`**: `reload` responde "is not active" numa unit que falhou. Um início que falha remove a tabela (`ExecStopPost`), então depois de uma falha o filtro está inativo até o `start`.

### Rollback (nesta ordem)

1. `systemctl disable --now empiremuse-egress-check.timer` (senão o vigia pararia o bot depois de 1 a 2 minutos sem a tabela) e apague o contador de falhas: `rm -f /run/empiremuse-egress-watch/falhas` (ele sobrevive ao `disable` até o reboot).
2. Retirar as três propriedades da unit do bot (`restart.sh`) e reiniciá-lo.
3. Só então `systemctl disable --now empiremuse-egress-filter` (remove a tabela `inet empiremuse_egress`; nada mais). Parar o filtro com o `Requires=` ainda no bot pararia o bot, e subir o bot com as propriedades antigas puxaria o filtro de volta.
4. **O filtro do modo compose também está instalado neste servidor?** Os dois dividem a máscara do `nftables.service` e o `check-egress-filter.py`: pule este passo enquanto o outro estiver em uso e não apague o script.
   Senão, restaurar o `nftables.service` **só se estava ativo antes** (`cat /etc/empiremuse/nftables.service.estado-anterior`): `systemctl unmask nftables.service` e, se o estado anterior era `enabled`, `systemctl enable nftables.service`. Se já estava mascarado, deixe como está. Por fim, apague o registro (`rm -f /etc/empiremuse/nftables.service.estado-anterior`). (Num host em que o `/etc/nftables.conf` começa com `flush ruleset`, reabilitá-lo apagaria as tabelas do Docker no próximo boot: só reative com isso resolvido.)
5. Emergência (o filtro bloqueia algo essencial agora): `nft delete table inet empiremuse_egress` desfaz na hora (desative o timer antes, ou o vigia para o bot em 1 a 2 minutos).

## A prova (`test/`)

Roda **só dentro de namespaces de rede criados pelo script** (nenhuma regra toca a rede do host nem do runner): o netns `H` (o "host": filtro e clientes) e o netns `R`
(o "resto do mundo", dono de todos os destinos), ligados por veth, com IPv6 e DAD ligados e `::1 localhost` no `/etc/hosts`. Cobre, para o uid do bot, Python (socket, asyncio e urllib) e Java (`Socket`, `HttpClient`,
`HttpURLConnection`): IP literal (decimal, hexadecimal, octal e forma curta), nome em `/etc/hosts` que resolve para interno, redirecionamento de público para interno, userinfo,
IPv4 mapeado, IPv6, o IP local do host (o caso `fib local`), UDP, broadcast e multicast (com servidor e rota, para que o envio de fato chegue sem o filtro). **Todo caso negado roda também sem o filtro, exigindo "permitido"**,
então nenhum caso passa vazio. Controles: outro uid não é afetado; **NDP** (`ping -6` a um vizinho com o cache limpo, como root e como outro uid, com o filtro carregado); a resposta a uma conexão que chega passa;
recusa imediata (sem espera de timeout); o check estrutural contra tabelas alteradas (`accept` extra, exceção alargada, conjunto de um elemento, negação para outra cadeia, despacho por `!=`); a deriva do relay nos dois sentidos; o modo observação.
`mutation-tests.bash` aplica 12 mutações às regras e exige que o harness pegue cada uma. Versões de nftables em que a prova passa: 1.0.9, 1.1.3 e 1.1.6. O workflow roda em todo PR que toca o filtro e uma vez por semana.
Rodar localmente: como root, `JAVA_BIN=... JAVA_CLASSES=... deploy/egress-filter/test/run-tests.bash` (veja o cabeçalho do script).

## Limites

- Filtra por IP e porta de destino, não por nome nem por conteúdo.
- Vale para o bot inteiro (também protege o bot, que não precisa de destino interno além do listado).
- Só o bot que roda direto no host; em container, o [`COMPOSE.md`](COMPOSE.md).
- O uid do bot roda sem `CAP_NET_ADMIN` nem `CAP_NET_RAW` e com `NoNewPrivileges` (unit `empiremuse-host`): não cria túnel nem socket raw para contornar. Mantenha assim.
- **Ao escrever a unit do bot**, acrescente `RestrictNamespaces=yes` (o bot não usa namespaces) e dê a ele um **uid que nenhum outro serviço ou container do host use**: a regra vale para o uid, então
  quem o compartilha fica sob o mesmo filtro. No modo compose o seccomp padrão do Docker e o MAC por rede cumprem esses dois papéis.
- **Como o vigia decide:** na instalação e em cada `reload`, a unit do filtro valida a tabela nova (mundo fechado) e só então grava o **retrato normalizado** (sem handles, valores de counter nem os elementos dinâmicos de `seen4`/`seen6`) em um diretório de runtime do root (0700). O vigia, a cada minuto, exige **a igualdade da tabela viva com esse retrato E a validação em mundo fechado no modo que recusa** (`--enforce`) e age depois de **2 falhas consecutivas** (1 a 2 minutos): qualquer diferença, tabela fora da validação, modo observação ou retrato ausente é falha. Por isso **trocar as regras só por `systemctl reload`**: um `nft -f` manual altera a tabela sem atualizar o retrato e o vigia vai parar o bot. Um `reload` cuja validação falha deixa a **tabela nova ativa** e o retrato antigo: o reload falha e, se nada for corrigido, o vigia para o bot em 1 a 2 minutos (falha fechada). O vigia não vê deriva de configuração (isso é do check do início do bot) e não substitui o `Requires=`. **Para voltar ao modo observação, desligue o timer antes** (`systemctl disable --now empiremuse-egress-check.timer`): o vigia exige o modo que recusa e pararia o bot. Faça o `reload` para `deny_observe` e religue o timer só depois de enforçar de novo. Com o passo 4 aplicado, o `ExecStartPre --enforce` do bot também reprova o modo observação: **o bot em execução continua rodando, mas não reinicia** enquanto o modo que recusa não voltar (fail-closed, o esperado); ou retire as propriedades do bot, como no rollback, durante a observação.
- As portas que o check espera seguem a lógica do bot (`config_loader.resolve_port`): web = `PORT`, senão `SERVER_PORT` (Pterodactyl), senão 6000; Lavalink local = `SERVER_PORT`, senão 8090. `SERVER_PORT` tem os dois papéis: com `PORT` definido ela é só a porta do Lavalink.
- **O `config.json` e o `.env` do diretório de execução vencem o env do bot**, nessa ordem, e o check os lê. Ele reprova o que não consegue ler com certeza: link, aspas sem fechar, valor em várias linhas,
  escape numa porta, referência `${NOME}` a outra variável que não as três portas e porta com algo além dos dígitos 0 a 9. O bot pode mudar esses arquivos depois; o próximo início confere de novo.
