# Changelog

Todas as alterações notáveis neste projeto serão documentadas neste arquivo.

O formato é baseado em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/),
e este projeto adere ao [Semantic Versioning](https://semver.org/lang/pt-BR/).

## [Unreleased]

## [2.3.0] - 2026-12-23

A 2.3.0 traz as Rádios 24 h, a Jukebox (o antigo canal de pedidos), um player novo que mostra o disco girando, regras claras de quem controla a música, um autoplay que segue o que toca na call e o comando para apagar os próprios dados. Também abre uma API para um painel externo. Quem hospeda o bot precisa mexer na configuração **antes** de atualizar: leia a parte abaixo.

### Breaking

**Antes de atualizar**
- Tokens: agora é um por variável: `TOKEN` (principal), `TOKEN_RESERVE_<NOME>` e `TOKEN_RADIO_<NOME>` (só rádio). `TOKEN_BOT_*`, `TOKEN_1..n`, vários tokens em `TOKEN` e o `guild_bots.json` não são mais lidos. Sem um `TOKEN` válido o bot não sobe.
- O `/update` não migra o compose: mude o `.env` e o compose à mão antes.
- Crie a `EMPIREMUSE_DATA_KEY` (veja o `.example.env`) e guarde-a fora do banco e dos backups. Se o banco já tem tokens do Last.fm, do Rich Presence ou do YouTube, o bot não sobe sem ela nem com uma chave diferente da que os cifrou.
- Confira o `OWNER_IDS` (separador `||`): só quem está nele usa os comandos de dono. A equipe do aplicativo no Discord perde o acesso.
- Proxy na frente do painel: com `PANEL_TRUST_PROXY=true`, ponha o IP dele com `/32` em `PANEL_TRUSTED_PROXY_CIDRS`, nunca a rede inteira. Se o seu `.env` já tem a rede inteira, troque. Vazio, só vale um proxy no mesmo host. O compose da Hostinger com Traefik exige a variável.
- Quem constrói a própria imagem precisa do BuildKit.
- Instalação por git: o `uv` é obrigatório. Rode `uv cache clean tinydb-serialization` uma vez.

**O que muda ao subir**
- A skin padrão passa a ser a Jukebox, e a das rádios, a Rádio Texto. Quem nunca escolheu uma, ou só tinha salvo a `default` no `/skin` antigo, muda junto. Para outro padrão no player, defina `DEFAULT_SKIN` e `DEFAULT_STATIC_SKIN`.
- O canal de pedidos antigo e o painel dele não são migrados: configure a Jukebox de novo.
- As estações de gênero criadas no servidor são apagadas, sem backup. Entram 33 gêneros prontos.
- Lavalink local: a senha muda a cada subida. Outro programa que usava esse Lavalink precisa de um próprio.
- Rich Presence: o app só conecta com o token certo, e o relé precisa rodar no processo do bot (`RUN_RPC_SERVER=true`).
- Todos entram de novo no painel uma vez.
- Os comandos `fixfavs`, `radio bot` e `exportsource` saíram.

**Depois de atualizar**
- A imagem agora é `empirecommunity/empiremuse`. A 2.3.0 ainda sai em `or4cu1o/empiremuse`; as próximas, não. Troque as linhas `image:` do bot e do `updater-proxy`: o `/update` não faz isso.
- Quando o log mostrar o fim da migração dos tokens, use `EMPIREMUSE_DATA_LEGACY_PLAINTEXT=off`.
- Compose da Hostinger: o volume anônimo antigo do `updater-proxy` fica sem uso. Confira com `docker volume ls -f dangling=true` antes de remover.
- Com a Activity ligada, não volte a uma versão anterior. Se voltar e depois subir esta de novo, aumente antes a `PANEL_SESSION_EPOCH`.

### Adicionado

**Rádios 24 h**
- Cada servidor pode ter até 3 rádios, cada uma num bot, em canal de voz ou palco.
- A rádio pode tocar uma estação ao vivo ou uma programação própria, por gênero, artistas ou playlists.
- A estação ao vivo é escolhida por nome, por local ou nas favoritas, e pode ter uma reserva para quando cair.
- As rádios são configuradas no Discord (`/radio`) e na página Rádios do painel.
- Elas são Limitadas a Apoiadores: quem cuida do bot libera cada servidor à mão.
- Há favoritas de rádio pessoais e do servidor.
- `RADIO_RELAY_PORT` fixa a porta interna das rádios ao vivo. Vazia, nada muda.

**Jukebox**
- O canal de pedidos virou a Jukebox, com `/jukebox setup` e página própria no painel.
- O painel dela volta sozinho se alguém o apagar.
- A limpeza automática das mensagens do canal vem desligada.
- Em servidores de Apoiadores, a Jukebox também toca rádios ao vivo e estações na call, sem canal de rádio.

**Player e skins**
- A skin Jukebox mostra a capa num disco que gira. A animação pode ser desligada por servidor.
- A Jukebox Texto e a Rádio Texto são as versões em texto.
- O `/skins` substitui o `/skin`: mostra uma prévia e só grava ao Salvar.
- A capa da playlist pode virar ícone nos menus. Vem desligado (`PLAYLIST_COVER_EMOJI`).
- O DJ pode aprovar os pedidos de música antes de entrarem na fila. É uma opção por servidor e vem desligada.

**Seus dados**
- `/apagar_meus_dados` apaga os dados de quem pede, no Discord ou no painel.
- O dono pode enviar o pedido com `apagardados <id>`, mas só a própria pessoa confirma. Para usar esse comando, ligue `DM_MESSAGES_INTENT`.

**Para quem hospeda**
- O dono pode banir e desbanir pessoas do bot com `banuser` e `unbanuser`.
- As sessões do painel sobrevivem ao reinício, se houver um segredo fixo. Para desligar, use `PANEL_SESSION_PERSIST=false`.
- Os composes da Hostinger e o egg do Pterodactyl já trazem as variáveis do painel externo, do player, da Activity e das rádios. Tudo vem desligado.
- Há dois filtros opcionais de rede: o de saída do bot e o que deixa a porta 443 só para a Cloudflare.

**Painel externo (API)**
- A API `/api/v1` permite um painel separado do bot. Vem desligada e é ligada pelas variáveis `EXTERNAL_PANEL_*`.
- Uma configuração errada dessas variáveis impede a API e o painel de subir; o bot segue tocando.
- Ela cobre conta, servidores, Jukebox, rádios, favoritas, apagamento de dados e o estado do bot.
- O player ao vivo mostra a música, a fila e as votações da call, com busca, capas e controles.
- As últimas músicas da call e as mais tocadas em todos os servidores vêm desligadas (`PLAYER_DISCOVER`), assim como os mixes do dia e as músicas parecidas.
- As playlists de cada pessoa vêm desligadas (`USER_PLAYLISTS`).
- As contas ligadas do YouTube e do Spotify vêm desligadas (`LINKED_ACCOUNTS`).
- O player dentro do Discord (Activity) e o comando `/player` vêm desligados (`ACTIVITY_ENABLED` e `ACTIVITY_COMMAND_GUILDS`).
- Ligue as opções que guardam dados de pessoas só depois de a sua Política de Privacidade falar delas.

### Alterado

**Quem controla o player**
- Quem está na call pode pedir música, mesmo no modo restrito.
- Quem não é DJ pode ter até 5 músicas esperando na fila.
- O DJ pula direto, e quem pediu a música atual também. Os outros votam, e metade da call basta.
- Voltar também vai a votação para quem não é DJ.
- Parar também, mas quem pediu a música atual para direto se a fila não tem músicas de outras pessoas.
- Só o DJ usa "tocar agora", escolhe a posição, embaralha, limpa a fila ou mexe nas músicas dos outros.
- Cada pessoa pode tirar as próprias músicas da fila.
- Só a staff, quem pode mover membros e o cargo DJ nomeiam e tiram DJs.
- As regras são as mesmas nos comandos, nos botões e no painel.
- A fila tem no máximo 2.000 músicas, mesmo com `QUEUE_MAX_ENTRIES` em 0.
- `VOTE_SKIP_AMOUNT` agora vale só como teto das votações de rádio da Jukebox.

**Autoplay, estações e rádios**
- O autoplay escolhe músicas parecidas com as que tocaram na call e evita repetir músicas e artistas.
- Ele pode considerar também o que cada pessoa pediu. Vem desligado (`GROUP_TASTE`).
- Versões ao vivo, covers e karaokês só entram quando o pedido também é um.
- As rádios de gênero tocam os sucessos do gênero, não mais músicas sorteadas.
- As estações não precisam mais da `LASTFM_KEY`.
- Na primeira subida, a rádio de um gênero leva cerca de 20 a 25 segundos para começar.

**Painel e servidor**
- O painel do próprio bot tem visual neutro e usa o nome do seu bot.
- Com o painel externo ligado, `/painel` leva a ele.
- O limite de playlists do servidor passa de 25 para 100 por lista.
- O log em arquivo passa a ser guardado por dias, não por tamanho: 183 por padrão (`LOG_RETENTION_DAYS`).
- O token do YouTube só vai para o Lavalink local da própria máquina.
- Na imagem Docker, o Java passa para o Temurin 25.0.5.

### Corrigido

**Player**
- Pausar não mostra mais a posição errada.
- A música retomada depois de um reinício não fica mais parada em 0:00.
- Quando três músicas seguidas falham por conexão, o player pausa e guarda a fila.
- Se o bot não consegue entrar na call, as músicas do pedido não ficam presas na fila.
- A mensagem do player só é editada quando algo muda.
- A votação para pular não pede mais um voto além do necessário.

**Rádios e estações**
- Desligar uma rádio sempre a deixa desligada, mesmo com o banco ou o Discord fora do ar.
- Uma falha passageira de rede não conta mais contra a estação.
- Os comandos de música não mexem mais no player de uma rádio.
- Os nomes das estações não mostram mais barras invertidas.

**Links e buscas**
- Perfis do Spotify voltaram a abrir, com até 10 playlists públicas.
- Links do Spotify com pontuação em volta são reconhecidos.
- Músicas de playlists e álbuns do Deezer entram com o próprio título, artista e duração.
- A busca da capa de uma playlist do YouTube tem prazo. Se falhar, a playlist entra sem a capa.

**Comandos, dados e desligamento**
- Os comandos de barra recusados pelo Discord são enviados de novo na próxima subida.
- O apagamento de dados interrompido por um desligamento continua na subida seguinte.
- O banco local não se corrompe mais se o bot cair no meio de uma gravação.
- O bot desliga e reinicia mesmo com uma tarefa ou uma consulta de rede travada.

### Segurança

- Os tokens do Last.fm, do Rich Presence e do YouTube ficam cifrados no banco.
- Links de reprodução e endereços de rádio só são abertos quando levam a um endereço público.
- Em call privada, a música, a capa e quem pediu não aparecem fora do chat da própria call.
- Capas e logos são abertos num processo separado e isolado.
- O aviso de erro por webhook leva só o tipo do erro e um código, sem dados de pessoas ou servidores.
- O Java e o Python da imagem Docker confiam só na lista de certificados do `certifi`. Um site com certificado fora dela deixa de abrir.
- As dependências com alerta de segurança foram atualizadas, e a instalação confere a origem de cada pacote.

### Removido

- O modo 24/7 antigo: as Rádios ficam no lugar dele.
- As skins Retrato da rádio, que só existiram em versões de teste.
- A cópia de segurança automática ao redefinir uma rádio: a configuração é apagada de vez.

A lista completa, item por item, está em [docs/changelog/2.3.0.md](https://github.com/EmpireCommunity/EmpireMuse/blob/v2.3.0/docs/changelog/2.3.0.md).

## [2.3.0-rc.3] - 2026-11-04

### Corrigido
- Rádio personalizada recém-configurada abria no painel antigo, sem a lista de estações: agora usa sempre o visor, também em espera, e escolher uma estação grava e começa a tocar.
- A lista de bots (reservas do `/radio setup`, página de status) segue a ordem do `TOKEN`, sem repetidos.
- Modelos de compose: os tokens vão numa só variável `TOKEN`, na ordem; o primeiro é o principal. Com uma variável por token, o Docker embaralhava a ordem e nenhum bot era reconhecido como principal quando a variável não se chamava `TOKEN`.

## [2.3.0-rc.2] - 2026-11-04

### Corrigido
- Página de status: os bots aparecem na ordem dos tokens, com o principal sozinho na primeira linha e os demais em linhas de 3; a página ganhou o favicon da marca.

## [2.3.0-rc.1] - 2026-11-03

### Alterado
- Painel da rádio ao vivo agora é o visor aprovado (imagem gerada nas skins preta e branca, 2x5 botões só com emoji, selects de estação e de filtro); a rádio personalizada usa o mesmo visor, adaptado (filtro por tipo de estação e favoritas de cada membro). Emojis `volume_down` e `volume_mute` do kit media-player (mnauliady).
- **Textos do bot no idioma do servidor**: o gerenciador de favoritos e integrações, o editor de skins, o status do canal de voz, as views de fila/volume/paginação, os comandos de reprodução (volume, pausar, retomar, avançar, repetição, nightcore) e todas as skins do player deixaram de ter texto fixo em português: cada mensagem, botão, select e modal vem do catálogo (`en-US` e `pt-BR`) pelo tradutor do servidor. Um teste de guarda (`tests/i18n/test_no_hardcoded_pt.py`) falha se um texto em português voltar a ser fixado nesses módulos.
- **Jukebox no painel**: a categoria "Canal de pedidos" virou **Jukebox** (`/painel/servidores/<id>/jukebox`; a rota antiga `/canal` só redireciona). Configurar num canal que já existe sempre apaga as mensagens dele, com confirmação antes (fórum e canal novo não apagam nada); a chave "Jukebox estrita" deu lugar às opções **Apagar as mensagens enviadas no canal** (`settings.jukebox_auto_delete`, migrada da antiga) e **Toda mensagem é um pedido** (`settings.jukebox_text_requests`, ligada por padrão); e **Redefinir a Jukebox** (o `/jukebox reset`) apaga o painel, limpa a configuração e devolve as opções aos padrões, mantendo o canal e as mensagens de quem usa.

### Corrigido
- **Jukebox no painel sem Gerenciar Permissões**: configurar num canal existente onde o bot não tem Gerenciar Permissões não é mais recusado: o setup segue sem editar o canal e a tarefa termina avisando (en-US e pt-BR) quais permissões o bot ainda não tem nele, como o `/jukebox setup`.
- **Rádio depois de um reinício**: a retomada de sessões de música não ressuscita mais uma rádio desligada ou movida (a sessão antiga voltava no canal velho como um player fantasma e colidia com a rádio de verdade); rádio só volta do banco de rádios, ligada e no canal de agora. Estações com nome em IPv4 e IPv6 (como a SWR3, que ainda redireciona duas vezes) abriam devagar quando o IPv6 não tem rota: a conexão agora corre entre os endereços, e o primeiro que responde vence.
- **Rádio no palco**: numa rádio levada para um palco sem evento ao vivo o bot ficava suprimido ("sem permissão para falar no palco"), porque nada criava o evento de palco. Agora ele cria o evento (tópico com o nome da estação ou da playlist, só para o servidor) se tem Gerenciar Canais, Silenciar Membros e Mover Membros, e só então pede para falar; sem elas, avisa uma vez no chat do palco quais faltam. Ao desligar a rádio, encerra só o evento que ele mesmo criou.
- **Rádio: limpeza do chat da call de voz**: o padrão passa de 30 s para 60 s (ninguém perde uma mensagem); o do palco não mudou. Painéis antigos da própria rádio deixados no chat (quando o id do painel se perde) são apagados ao postar o novo e deixam de ser protegidos pela limpeza.
- **Rádio ao vivo: estado verdadeiro e partida concorrente**: a rádio só conta como tocando quando o primeiro áudio chegou ao Lavalink; sem ele no prazo, a tentativa falha e o recuo tenta de novo. O relay ganhou vagas separadas para o health check, crédito inicial para estações que despejam áudio ao conectar e registra o motivo (só o código) de cada encerramento. A reconexão do Lavalink no mesmo token passa a ser aceita (até 6 em 10 minutos, 1 s entre elas, só com a saída anterior fechada ou ociosa); recusada ou esgotada, a rádio pede um token novo pelo recuo, sem culpar a estação.
- **Rádio ao vivo**: o status do canal de voz mostrava "Tocando: Unknown title - Unknown artist"; agora mostra a estação e, quando o fluxo manda, o que está tocando (sempre sem menção, link nem formatação). O botão **Próxima** saiu do painel da rádio ao vivo: ele pedia uma faixa a um player sem fila e, com a fila vazia, o player buscava uma sugestão de música (autoplay) em outra fonte. Agora nenhuma rádio busca sugestão: com a fila vazia o player só para. A sessão de música também deixou de guardar o player de uma rádio, que voltaria como um player comum depois de um reinício.
- **Presença na call**: a checagem de ouvintes ao silenciar/ensurdecer alguém no mesmo canal sempre dava "tem gente" (um gerador é sempre verdadeiro), então o tempo de espera por call sem ouvintes não começava quando só restavam bots ou membros surdos.

### Adicionado
- Visor da rádio personalizada (mesmo desenho, badge WEB, tipo no botão lateral) e select de tipo (todas, gênero, artistas, playlists); ainda não ligado ao painel da personalizada.
- **Visor do painel de rádio (imagem gerada) com duas skins**: `empiremuse/utils/radio/visor.py` desenha o visor do player de rádio como PNG (Pillow, Inter SIL OFL em `assets/fonts/`), idêntico às referências do dono nas skins `black` e `white` (`empiremuse/utils/music/skins/radio_player/`), com os estados ao vivo, silenciada e fora do ar, a lista de favoritas, a qualidade da estação e textos pelo catálogo (`visor.*`). O painel ainda usa o embed de hoje: a troca vem com a aprovação final do dono. Desenho documentado em `docs/design/radio-player.md`.
- **Playlists por escopo no painel e no /fav_manager**: a categoria Playlists do painel mostra os escopos **Jukebox** e **Rádio** com um filtro; cada bloco lista, cria, edita, remove, importa e exporta só o seu escopo (nome único e limite por escopo), e o editor de estações de rádio só oferece playlists de rádio. O `/fav_manager` perdeu a seção de playlists do servidor (agora `/jukebox playlists` e `/radio playlists`) e passou a importar os favoritos do próprio membro por anexo `.json` ou texto colado, com as mesmas regras e mensagens do `/playlists import` e os limites por usuário de sempre; o alias de prefixo `spl` saiu.
- **Rádios configuráveis pelo painel**: a página Rádios cria uma rádio (tipo `ao vivo` ou `personalizada`, canal de voz ou palco e bot reserva fixo, entre os que o bot oferece), altera essas três coisas numa rádio desligada e redefine uma rádio em dois passos (confirmação com token de 60 s), pela mesma função que o Discord usa; as recusas do bot chegam ao campo certo. Criar e configurar pedem servidor liberado (premium) e Gerenciar Servidor; redefinir pede só Gerenciar Servidor, para um servidor que perdeu o premium apagar a própria configuração.
- **Rádio: logo da estação no painel**: o logo cadastrado no diretório aparece na página Rádios por um proxy do próprio painel (formatos raster, re-codificado), sem alterar a política de imagens da página. Entra a dependência `pillow>=13.0.0`. O painel da rádio ao vivo no Discord usa o logo (ou um ícone genérico de rádio internacional, `assets/radio/global.png`) como miniatura.
- **Rádio: painéis separados para a rádio ao vivo e a personalizada**: cada tipo tem o SEU painel no chat da call, no visual da Jukebox (embed com campo da estação ou da playlist, linhas miúdas, ícones da mnauliady, rodapé e, na ao vivo, o ícone da estação como miniatura quando ele é `https` e limpo). O da rádio ao vivo mostra a estação, o que está tocando agora e a reserva, e tem pausar, **Estações** (trocar de estação sem desligar), **Reserva** (só aparece se há reserva configurada) e desligar; o da personalizada tem pausar, pular e desligar. Nenhum dos dois tem pedido por busca, link ou fila (isso é da Jukebox). O painel que já estava no ar é redesenhado uma vez ao ligar.
- **Rádio: escolha da estação por local (R4)**: `/radio ligar` sem `playlist` nem `estacao`, e o botão **Estações** do painel, abrem um seletor só seu: ⭐ (o país do idioma do servidor) ou uma das 6 regiões → país → estado → cidade → estação, com até 24 opções por nível e 24 estações por página. A cidade traz as rádios num raio de 100 km, as do mesmo estado e as de nome parecido. A lista de locais é fixa (GeoNames, CC BY 4.0, créditos em `CREDITS.md`) e nada de localização é buscado em execução. Sem o arquivo de dados o seletor some e a busca por nome segue.
- **Rádio 24/7 (item 8, R1)**: servidores liberados pelo dono (premium) têm até 3 rádios por servidor, cada uma num bot reserva, em canal de voz ou palco, com `/radio ligar`, `/radio desligar` e `/radio status` (exigem Gerenciar Servidor, e Gerenciar Mensagens no canal, porque a rádio apaga mensagens antigas do chat da call). A rádio pausa 30 s depois de a call esvaziar, volta 5 s depois de alguém entrar na posição certa da programação, e reconecta sempre pelo recuo de 5 a 60 s, conferindo o premium a cada volta. Comandos só do dono (`OWNER_IDS`): `radio premium`, `radio pauseall`, `radio resumeall` e `radio bot` (prefixo `radio`) (bots só-rádio, que não atendem `/play`). O resumo periódico mostra `rádios: N ligadas (T tocando, P pausadas)`. A rádio manda um painel no chat da call com os botões pausar/retomar, próxima e desligar (pedem Gerenciar Servidor; o painel apagado volta sozinho), e o bot só-rádio avisa, no máximo uma vez por minuto por canal, que não aceita comandos. Texto vindo de fora (nome de estação, título) passa por uma função única que neutraliza menções e links.
- **Rádio ao vivo (item 8, R3)**: `/radio ligar canal estacao:` toca uma estação do Radio Browser (busca com autocomplete, só para servidores premium com Gerenciar Servidor) em vez de uma playlist. O Lavalink nunca recebe a URL da estação: ele toca um endereço local do bot (`127.0.0.1`, com token), e o bot abre a estação por conta própria, só em endereço público, seguindo no máximo 3 redirecionamentos, resolvendo playlists `.pls`/`.m3u` e conferindo tipo de áudio e assinatura antes do primeiro byte. O título da música vem do fluxo (no máximo um a cada 15 s, sem menções nem links) e os metadados saem do áudio. Se a estação cai, o bot tenta de novo após 2, 4, 8, 16 e 32 s; esgotado o ciclo, a estação é registrada e a rádio troca para a reserva; a estação com 3 ciclos esgotados em 1 h fica "indisponível" por 30 min (⛔ no autocomplete) e uma tarefa a cada 10 min a reabilita sem registrar cliques no diretório. Rádio ao vivo não tem HLS nem URL digitada pelo usuário.
- **Página Rádios no painel**: nova categoria Rádios por servidor, com o estado de cada rádio (bot, canal, tipo, tocando/pausada/pausada pelo dono/reserva no ar/fora do ar e o título ao vivo) e as regras do chat da call (apagar na voz depois de N segundos; no palco, máximo de mensagens e idade máxima). Só servidores liberados pelo dono do bot editam, e só quem tem Gerenciar Mensagens no canal da rádio; o formulário aceita apenas essas três regras.
- **Estação reserva no painel (item 8, R3)**: nas rádios ao vivo, a página Rádios mostra a estação principal e a reserva (com ⛔ quando o diretório as marca indisponíveis) e permite escolher ou remover a reserva por busca no Radio Browser; só quem pode editar a rádio busca, a URL do fluxo nunca aparece e a troca vale na próxima mudança de estação.
- **Estações por local no painel (item 8, R4)**: nas rádios ao vivo, a página Rádios ganha a escolha por local (região → país → estado → cidade, com o atalho ⭐ para o país do servidor; a lista traz as estações da cidade e de até 100 km ao redor, 24 por página) e a troca da estação principal (a rádio ligada troca na hora), além da reserva; a busca por nome continua. Cada estação mostra o logo via proxy do próprio painel (formatos raster, re-codificado; sem logo, o ícone padrão). O rodapé da página credita os dados de localização (GeoNames, CC BY 4.0).
- **Estações personalizadas no painel (item 8, R5)**: a página Rádios ganha a seção Estações personalizadas (até 10 por servidor): criar, editar e apagar estações com uma fonte cada (um dos 27 gêneros do catálogo, em dois grupos, até 10 artistas ou até 5 playlists do servidor), com o aviso ⚠️ de artista que o Last.fm não achou, a recusa de apagar uma estação em uso (com o canal que a usa) e o seletor de estação em cada rádio personalizada (a rádio ligada troca na hora). Gêneros e artistas vêm do Last.fm ("Powered by Last.fm").
- **Traduções da comunidade no `i18n.check`**: só `en-US` e `pt-BR` dão erro; nos outros idiomas arquivo recusado, entrada descartada e cobertura abaixo de 90% viram aviso, e valor vazio (chave ainda não traduzida) é ignorado e cai no inglês. Prepara a sincronização com o Crowdin.
- **Quadros de áudio no resumo periódico**: a linha do nó mostra `quadros enviados`, `anulados` e `déficit` do último minuto (`frameStats` do Lavalink), e `—` quando o nó não os envia (sem players). Serve para medir picotes de áudio antes de mexer no buffer.
- **Alarme de quadros de áudio e de CPU**: o resumo periódico agora avisa no mesmo log (nível WARNING) quando a CPU do processo fica em 90% ou mais, ou quando 5% ou mais dos quadros de áudio de um nó falham (anulados + déficit no último minuto, na pior sessão de bot do nó; sessão tocando sem `frameStats` não deixa as outras confirmarem a volta ao normal), por 2 resumos seguidos. Sai um único aviso de degradação e um único de volta ao normal (CPU abaixo de 70%, quadros abaixo de 2%, por 2 resumos), com 30 minutos de intervalo mínimo entre avisos de degradação da mesma fonte. O texto leva só números e o identificador do nó. Os limites são constantes em `empiremuse/logs/alarm.py`; `METRICS_INTERVAL=0` desliga o alarme junto com o resumo.
- **Jukebox estrita (item 8, J1)**: o painel do canal de pedidos volta sozinho se alguém o apagar (também em apagamento em massa e na subida do bot, no máximo um painel novo a cada 5 s por servidor). Com o modo estrito ligado (`settings.request_channel_strict`, padrão desligado; o botão fica no painel web), toda mensagem escrita no canal some na hora: o nome digitado ainda vale como pedido, e menções e mensagens de sistema são só apagadas; bots e comandos não são tocados. O painel com 2 ou mais players ganha volume, barra de progresso (redesenhada a cada 15 s), o campo "Última ação", o botão **Fila** (25 músicas por página, resposta só sua) e um select de **gênero** das playlists do servidor (também só seu).
- **Jukebox estrita no painel**: a página Canal de pedidos ganha a chave "Jukebox estrita" (`settings.request_channel_strict`, desligada por padrão): ligada, o bot apaga na hora qualquer mensagem do canal que não seja pedido nem comando (um nome digitado continua valendo como pedido e também é apagado). Vale para todos os bots do servidor.
- **Radios (item 8, R1)**: servidores liberados pelo dono (premium) têm até 3 rádios por servidor, cada uma num bot reserva, em canal de voz ou palco, com `/radio on`, `/radio off` e `/radio status` (`ligar` e `desligar` no Discord em pt-BR) (exigem Gerenciar Servidor, e Gerenciar Mensagens no canal, porque a rádio apaga mensagens antigas do chat da call). A rádio pausa 30 s depois de a call esvaziar, volta 5 s depois de alguém entrar na posição certa da programação, e reconecta sempre pelo recuo de 5 a 60 s, conferindo o premium a cada volta. Comandos só do dono (`OWNER_IDS`): `radio premium`, `radio-pause-all` (alias `radio pauseall`), `radio-resume-all` (alias `radio resumeall`) e `radio bot` (bots só-rádio, que não atendem `/play`). O resumo periódico mostra `rádios: N ligadas (T tocando, P pausadas)`. A rádio manda um painel no chat da call com os botões pausar/retomar, próxima e desligar (pedem Gerenciar Servidor; o painel apagado volta sozinho), e o bot só-rádio avisa, no máximo uma vez por minuto por canal, que não aceita comandos. Texto vindo de fora (nome de estação, título) passa por uma função única que neutraliza menções e links.
- **Radios ao vivo (item 8, R3)**: o tipo `live` toca uma estação do Radio Browser (busca com autocomplete, só para servidores premium com Gerenciar Servidor). O Lavalink nunca recebe a URL da estação: ele toca um endereço local do bot (`127.0.0.1`, com token), e o bot abre a estação por conta própria, só em endereço público, seguindo no máximo 3 redirecionamentos, resolvendo playlists `.pls`/`.m3u` e conferindo tipo de áudio e assinatura antes do primeiro byte. O título da música vem do fluxo (no máximo um a cada 15 s, sem menções nem links) e os metadados saem do áudio. Se a estação cai, o bot tenta de novo após 2, 4, 8, 16 e 32 s; esgotado o ciclo, a estação é registrada e a rádio troca para a reserva; a estação com 3 ciclos esgotados em 1 h fica "indisponível" por 30 min (⛔ no autocomplete) e uma tarefa a cada 10 min a reabilita sem registrar cliques no diretório. A rádio ao vivo não tem HLS nem URL digitada pelo usuário.
- **Jukebox (item 8, J1)**: o painel do canal da Jukebox volta sozinho se alguém o apagar (também em apagamento em massa e na subida do bot, no máximo um painel novo a cada 5 s por servidor). Com a limpeza automática ligada (`settings.jukebox_auto_delete`, padrão desligada; a chave fica no painel web), o texto que não é comando some em 60 s; a mensagem de comando e a resposta do bot ficam até o comando concluir. O painel nunca sai. O texto que não começa com o prefixo nem com `/` vira pedido, e a chave `settings.jukebox_text_requests` (padrão ligada) desliga isso: desligada, texto puro nunca é executado. O painel com 2 ou mais players ganha volume, barra de progresso (redesenhada a cada 15 s), o campo "Última ação", o botão **Fila** (25 músicas por página, resposta só sua) e um select de **gênero** das playlists do servidor (também só seu).
- **Jukebox no painel**: a página Jukebox ganha as chaves "Apagar mensagens" (`settings.jukebox_auto_delete`, desligada por padrão) e "Texto vira pedido" (`settings.jukebox_text_requests`, ligada por padrão). Valem para todos os bots do servidor.

### Alterado
- O canal de pedidos virou **Jukebox** (`/jukebox setup`, `/jukebox off` e `/jukebox thread`); o modo 24/7 saiu e as **Radios** o cobrem (`/radio setup`, `on`, `off` e `status`); `247` abre `radio`. A migração da subida passa a seção e as chaves de configuração de servidor para os nomes novos, uma vez e sem perder o original por 90 dias.

### Segurança
- **Filtro de IP nos links de reprodução**: todo link http(s) que chega ao Lavalink (`/play`, comando de prefixo, pedido digitado no canal da Jukebox, painel, favoritos e playlists importadas) agora é resolvido antes e recusado se QUALQUER endereço não for público (privado, loopback, link-local, CGNAT, multicast, reservado, IPv4 dentro de IPv6). Também são recusados, pela sintaxe, links com `usuário@`, barra invertida, caracteres de controle e host numérico fora da forma canônica. O usuário vê uma mensagem genérica e o log guarda só o host. Faixas guardadas (fila salva, sessão retomada) com fonte `http` também passam pelo filtro antes de tocar.

### Documentação
- Novo guia `docs/guides/radio.md` (Rádios): rádios personalizadas (estações por gênero do Last.fm, por artistas ou por playlists) e ao vivo (Radio Browser, com filtro de local), premium do dono, limite por servidor, regras do chat (60 s nos canais de voz), créditos do Last.fm e do GeoNames, leitura do resumo periódico e (a preencher) o custo por rádio.
- README, arquitetura, desenvolvimento e guias do painel passam a usar os nomes Jukebox e Radios.

### Documentação
- **`crowdin.yml` corrigido** (PR #194 do Crowdin vinha com texto de origem nos outros idiomas, plurais reordenados e `_many` do pt-BR perdidos): origem passa a ser `en-US` (decisão do dono, para facilitar a tradução da comunidade), `pt-BR` fica só no repo (escrito pelo time, fora do Crowdin), tipo `json` e `export_languages` só com os 30 locales do Discord, sem `en-US` nem `pt-BR`; os passos que só existem na interface do Crowdin estão em `docs/guides/i18n.md`.
- Badge do Crowdin (progresso das traduções) no README, ao lado dos outros.
- `crowdin.yml` na raiz: liga os catálogos `empiremuse/locales/en-US/{commands,bot,panel}.json` ao projeto público do Crowdin, com as traduções voltando para `empiremuse/locales/<locale>/`.

## [2.2.0] - 2026-11-01

Idiomas: o bot passa a falar o idioma do servidor (`en-US` e `pt-BR`), com o comando `/language` e o campo Idioma no painel; comandos e player traduzidos, e mais 27 ícones da Flaticon no player.

**Ao atualizar:**
- O `update` do Docker troca só a imagem do bot. A imagem do `updater-proxy` não muda nesta versão (`proxy.py` e o `Dockerfile` ficam como na 2.1.4), então, em quem já tem a 2.1.4 instalada, a linha do proxy no compose fica como está. Numa instalação nova, as duas linhas `image:` do compose usam a 2.2.0. Não há variável nova.
- **Idioma dos servidores:** na primeira subida o bot grava `settings.language = "pt-BR"` em todo servidor que já existia (migração única e idempotente, só esse campo); servidores novos nascem em automático. Cada servidor muda o idioma com `/language` ou no campo Idioma da categoria Geral do painel.
- **Comandos de barra:** o Discord sincroniza todos os comandos mais uma vez, com os nomes-base das opções em inglês (`query`, `position`, `play_now`...). Quem usa o Discord em pt-BR continua vendo os mesmos nomes de hoje. Pode levar alguns minutos para aparecer.
- **Emojis da aplicação:** o `sync_app_emojis` nunca sobrescreve e cria só os nomes que a aplicação ainda não tem, então os 27 novos aparecem sozinhos na próxima subida; nenhum nome existente mudou, não há nada para apagar no Discord Developer Portal.
- **Textos:** o player está traduzido; mensagens de erro, menus e configurações ainda estão em português (F2, parte 2).

### Adicionado
- **Idiomas (item 21, F1 e comandos/player da F2)**: o bot fala o idioma do servidor, com `en-US` como reserva. Os textos ficam em catálogos JSON (`empiremuse/locales/<locale>/{commands,bot,panel}.json`) que a comunidade traduz; um idioma novo com 90% ou mais de cobertura liga sozinho (`python -m empiremuse.i18n.check` valida). Cada texto é validado na subida (placeholders, menções, links, markdown, caracteres e limites do Discord); `en-US` ou `pt-BR` quebrado derruba a subida, outro idioma inválido só fica desligado. Novo `/language` (só em servidor, exige Gerenciar Servidor, 10 s de cooldown) e `settings.language` (`auto` = idioma do Discord do servidor). As descrições, os nomes das opções e as choices dos comandos de barra são localizados pelo provider do disnake (nomes de comando continuam em inglês); o player, as skins e o controller passam a usar `player.tr`. Dependência nova: `babel` 2.18.0 (BSD-3, com hash).
- **Idiomas no resto do player (item 21, F2)**: os blocos ANSI das skins, as dicas, o painel do canal de pedidos, o idle (o embed e o botão de pedir música), o status automático do canal, o log de ações do player e os botões de favoritos/last.fm do controller passam a sair no idioma do servidor, com as frases inteiras (plural por chave) no lugar dos pedaços. As dicas fixas são refeitas quando o idioma do servidor muda. O texto em pt-BR não mudou, com duas correções de passagem: o fim da lista de faixas deixa de sair "músicass" e o painel de pedidos fala "1 player ativo" no singular.
- **Nomes das opções dos comandos em inglês**: a base de cada opção agora é em inglês (`query`, `position`, `play_now`...) e o pt-BR continua vendo o nome de hoje (`busca`, `posição`, `tocar_agora`...). Quem usa o Discord em outro idioma passa a ver a base em inglês.
- **Idioma do servidor no painel**: a categoria Geral ganha o campo Idioma (automático ou um dos idiomas ligados); a troca vale em todos os bots do servidor. O painel passa a ler seus textos de `locales/<locale>/panel.json` (pt-BR até a F3).

### Alterado
- **CI recusa `{% raw %}` e `{% autoescape %}` nos templates do painel** (`empiremuse/panel/templates/`), para o escape automático nunca ser desligado (a diretiva dividida em duas linhas também é pega).
- **`.github/CODEOWNERS` cobre o i18n**: `empiremuse/locales/en-US/`, `empiremuse/locales/pt-BR/`, `empiremuse/rules/i18n.py` e `empiremuse/i18n/` passam a ter o dono do repositório como revisor (`.github/` já constava).
- **CI confere os catálogos de idioma**: novo passo `python -m empiremuse.i18n.check` no job `ci` quando o código muda (falha em arquivo recusado, entrada descartada, `en-US`/`pt-BR` abaixo de 100% ou chave de `tr(...)`/`localized(...)` ausente no `en-US`; a saída tem o resumo de cobertura por locale e, por problema, uma linha `ERRO` com chave e motivo, nunca o texto do catálogo).
- **Player com os ícones da Flaticon (mnauliady) no lugar dos emojis Unicode**: 27 emojis novos em `assets/emojis/` (kits `media-player-icons` e, na falta, `web-ui-icons`; PNG 128x128, `SHA256SUMS` atualizado, atribuição no `CREDITS.md` e no `README.md`). Valem na mensagem do player (Duração, Por/Uploader, Pedido por, Canal de voz, Álbum, Playlist, Adicionado via, repetição, Em pausa/Tocando agora), no select "Mais opções" e no do idle (favoritos, tocar do início, volume, misturar, readicionar, repetição, nightcore, reprodução automática, Last.fm, modo restrito, letra, status de voz, thread), na fila do embed e do `/fila` (relógio, quem pediu, recomendada, Mover, Rotacionar Fila, Recarregar, "As músicas acabam"), no `/nowplaying`, nos botões Pedir uma música e Favoritar e nas respostas do pedido por texto. O que fica Unicode: o rodapé da dica (`💡 Dica`, o Discord não mostra emoji personalizado no rodapé), qualquer emoji dentro de um trecho em crase, as respostas curtas de comando (`Última Interação`), os botões genéricos de paginação e os que não têm ícone parecido (24/7, 💤, ⚠️, ✅/❌ de confirmação). Sem sincronizar o bot, o lugar continua com o Unicode de antes.

### Corrigido
- **Falha ao reconectar o player não mostra mais o texto bruto da exceção**: o log do player e o controller trazem só a mensagem fixa ("Ocorreu uma falha ao reconectar o player no canal de voz."); o detalhe fica no log do servidor. Na skin `classic` estática, o aviso "E mais N músicas" passou a contar só as faixas que a lista não mostra (eram todas as da fila). Textos do pt-BR corrigidos (ortografia e concordância das dicas: "funciona"/"funcionam", "bot extra"/"bots extras").
- **Playlist do servidor escolhida no select de uma mensagem antiga dava "não foi encontrada"**: depois da migração dos ícones (2.1.4) o item `🔴 Red Line` passou a ser `Red Line` com o emoji no `icon`, mas a mensagem do canal de pedidos montada antes ainda guardava o nome antigo no valor da opção. A busca agora tenta o nome exato e, se nada casar, o nome sem o emoji do início. Além disso, ao subir, o painel do canal de pedidos dos servidores alterados pela migração é redesenhado (quando os bots ficam prontos) e passa a trazer o nome novo.

### Documentação
- `docs/guides/emojis.md`: o limite de emojis da aplicação é 64 (eram 25).
- Novo guia `docs/guides/i18n.md`: catálogos, regras de chave e plural, descartes do validador, como ligar um idioma e a checagem do CI.

## [2.1.4] - 2026-10-31

Ícone de playlist em emoji, ícones e emojis da aplicação da Flaticon (mnauliady), MongoDB em arquivo próprio com o bot sem container opcional, índice do `deploy/` e CI que valida o `deploy/`.

**Ao atualizar:**
- O `update` do Docker troca só a imagem do bot. A imagem do `updater-proxy` não muda nesta versão (`proxy.py` e o `Dockerfile` ficam como na 2.1.3), então, em quem já tem a 2.1.3 instalada, a linha do proxy no compose fica como está. Numa instalação nova, as duas linhas `image:` do compose usam a 2.1.4. Não há variável nova.
- **Ícones das playlists (migração na subida):** o bot migra, uma vez e sem perguntar, as playlists já gravadas de todos os servidores: o emoji do INÍCIO do nome (seguido de espaço) vai para o `icon` e sai do nome, só se o item ainda não tem ícone e o nome continua válido e sem repetir outro. Emoji no meio ou no fim do nome fica. A migração é idempotente (rodar de novo não muda nada), grava por servidor com a trava e a versão do documento, e o log traz só contagens (itens e servidores), nunca nomes.
- **Emojis da aplicação:** o `sync_app_emojis` nunca apaga nem sobrescreve, e reaproveita pelo nome o emoji que a aplicação do bot já tem; o `SHA256SUMS` só confere o arquivo antes de enviar um emoji novo. Por isso um bot que já criou os emojis continua com as imagens antigas depois de atualizar. Para ver os novos ícones, apague os emojis desejados em cada aplicação (Discord Developer Portal, em Emojis) e reinicie o bot: ele os recria a partir dos arquivos. Bots que nunca sincronizaram já nascem com os novos.
- **Quem usava o perfil `mongo`** (`deploy/docker-compose.yml`, que saiu do arquivo):
  1. `docker compose -f deploy/docker-compose.yml --profile mongo down` (sem `-v`: os dados ficam).
  2. `docker volume ls` deve mostrar `empiremuse_empiremuse-mongo`.
  3. Atualize o repositório.
  4. `docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.deps.yml --env-file .env up -d`.
  5. Confira que o bot conecta e que os servidores mantêm a configuração.

### Adicionado
- **Ícone de playlist: um emoji**: cada playlist pode ter um `icon` com UM emoji Unicode (validação estrita: um grafema, até 16 pontos de código, aceita ZWJ e VS16; sem emoji personalizado nem texto; inválido é descartado, nunca barra o item). Vale no arquivo do bot, na importação (arquivo, anexo, texto colado e link), no `/fav_manager` (um emoji no início do nome vira o ícone) e no painel (campo `icone`). No menu do `/play` o ícone é o emoji da opção (sem ele, o da plataforma), nas listas ele vem antes do nome e `/playlists exportar` grava o `icon`. Na lista oficial `playlists-empire.json` o emoji do início de cada nome foi para o `icon`.
- **Ícones no painel web**: o menu principal, as categorias de configuração do servidor, as seções de "Minha conta" e os botões "Configurar" e "Adicionar" dos servidores ganham os ícones coloridos de mnauliady (Flaticon, kits web-ui e media-player), servidos em 20 px e 40 px de `empiremuse/panel/static/icons/mnauliady/`. Atribuição obrigatória ("User interface icons created by mnauliady - Flaticon") no rodapé de todas as páginas do painel.
- **MongoDB opcional em arquivo próprio e bot sem container**: novo `deploy/docker-compose.deps.yml` com só o MongoDB (sempre com autenticação, porta só em `127.0.0.1`, usuário root só na criação do banco), que sobe junto do bot em container (`-f deploy/docker-compose.yml -f deploy/docker-compose.deps.yml`) ou sozinho. Novos `deploy/local/run.sh` e `deploy/local/run.bat` rodam o bot sem container (não recomendado), com `uv` (que instala o Python 3.14), dependências por hash sem `sudo`, sem ler nem mostrar o `.env` e sem outro download; recusam rodar como root ou Administrador.
- **Índice do `deploy/` e compose da Hostinger sem Traefik**: novo `deploy/README.md` diz qual arquivo usar em cada tipo de implantação (Docker, Traefik, VPS de arquivo único, Pterodactyl, Discloud e nós Lavalink externos) e se ele tem auto-update. O novo `deploy/docker-compose.hostinger-sem-traefik.yml` é o compose da Hostinger sem Traefik, com o painel só em `127.0.0.1:6000`, para quem expõe o painel por outro proxy com TLS. O `deploy/docker-compose.hostinger.yml` passa a refletir o limite de memória de 2048 MiB da produção.

### Alterado
- **O campo `icon` deixou de ser `icons/<slug>.png`**: o formato antigo (imagem) foi descartado e o valor gravado em servidores que não for um emoji é ignorado ao ler (os dados no banco não são migrados). O ícone como capa da playlist, recortada em círculo, fica para uma versão futura.
- **Emojis de aplicação com ícones da Flaticon (mnauliady)**: 21 dos 37 emojis de `assets/emojis/` (controles do player, setas, fila, busca, favorito, fixar, configurações, microfone do palco, volume, fones e outros) vieram do kit de ícones de mnauliady, em PNG 128x128 RGBA com os mesmos nomes de arquivo; `assets/SHA256SUMS` foi refeito. Os logotipos de plataformas e os emojis `bot`, `git`, `help`, `community_server` e `leftwards_arrow_with_hook` ficam como estavam. O `headset.gif` (animado) deu lugar ao `headset.png`. A atribuição consta no `CREDITS.md` e na seção de créditos do `README.md`.
- **O perfil `mongo` saiu do `deploy/docker-compose.yml`**: o MongoDB agora vem do `deploy/docker-compose.deps.yml`, que reaproveita o volume `empiremuse_empiremuse-mongo`, então os dados ficam.
- **CI valida o `deploy/`**: novo job `deploy-check` roda `docker compose config -q` em cada compose e no par base + Traefik, valida o egg do Pterodactyl, recusa valor literal em chave de segredo de `deploy/` e dos `*.example*`, recusa `docker.sock` fora dos dois compose da Hostinger e roda o `gitleaks` em `deploy/`.

### Documentação
- Os guias `docker.md`, `auto-update.md`, `release.md` e `pterodactyl.md` apontam para o índice `deploy/README.md` e para o compose sem Traefik.

## [2.1.3] - 2026-10-31

Playlists e configuração únicas por servidor, bot principal e reservas, canal de pedidos único, perfil da aplicação no Discord e registro de uso com banimento de servidores (só o dono).

**Ao atualizar:**
- O `update` do Docker troca só a imagem do bot. A imagem do `updater-proxy` não muda nesta versão (`proxy.py` e o `Dockerfile` ficam como na 2.1.2), então, em quem já tem a 2.1.2 instalada, a linha do proxy no compose fica como está. Numa instalação nova, as duas linhas `image:` do compose usam a 2.1.3.
- O bot do `TOKEN` passa a ser o principal, o único com comandos de barra; os demais viram reservas. Confira qual token está em `TOKEN` antes de atualizar.

### Adicionado
- **`/playlists importar` por link**: nova origem `link` para importar um `.json` de playlists de `raw.githubusercontent.com`, `gist.githubusercontent.com`, `cdn.discordapp.com` ou `media.discordapp.net` (https, porta 443). O bot resolve o nome, só conecta em endereço público, não segue redirecionamento, lê no máximo 64 KiB e desiste em 10 s; o link nunca aparece na resposta nem no log.
- **Uso do bot e banimento de servidores (só o dono)**: o bot registra onde (servidor e canais), como (comando, botão, canal de pedidos, painel web, faixa tocada) e quando foi usado, sem nada sobre quem usou, com retenção de `USAGE_RETENTION_DAYS` dias (30 por padrão). No comando `servers`, "Ver uso" mostra o resumo de 7 dias do servidor, "Banir" tira todos os bots do servidor e impede que o readicionem, e "Banidos" lista e desbane. A lista de banidos é única para todo o pool.
- **Perfil da aplicação no Discord**: ao iniciar, cada bot grava a descrição e as tags do próprio perfil (`APP_DESCRIPTION` e `APP_TAGS`) quando diferem do configurado: o que o bot é, o comando `/play`, o prefixo, o painel, o suporte e quantos bots há no pool. A descrição aceita `{prefix}`, `{bots}`, `{panel_url}` e `{support_url}`; valor vazio não mexe no campo. Falha ou limite de requisições vira aviso e o bot segue. O padrão de `CUSTOM_STATUS_PRESENCES` agora é a frase com `/play`, o painel e as calls em uso (vazio ainda desliga).
- **Configuração única por servidor**: volume padrão, modo restrito, cargos de DJ, `autoplay`, `check_other_bots_in_vc` e as skins passam a valer para o servidor inteiro, em um só documento (`servers`, banco global) em vez de um por bot. Mudar uma delas por comando ou pelo painel grava só o campo alterado, com trava por servidor, e vale para todos os bots do pool. Na primeira leitura de cada servidor a configuração é copiada do documento do bot principal (`TOKEN`); se ele não puder ser lido ou não tiver logado, nada é gravado e a chamada falha em vez de usar o padrão.
- **Bot principal e bots reserva**: o bot do `TOKEN` passa a ser o principal e o único com comandos de barra; os demais viram reservas, que entram na call quando o principal está ocupado e atendem os comandos de prefixo onde o principal não está. Com `AUTO_SYNC_COMMANDS` ligado e o principal logado, cada reserva apaga uma vez os comandos de barra da própria aplicação. Ao entrar num servidor sem o principal, uma reserva (a de menor identificador) avisa no canal de sistema, no máximo uma vez a cada 24 h. Os convites oferecem primeiro o principal e depois só as reservas que faltam. O perfil da reserva tem texto próprio (`APP_DESCRIPTION_RESERVE`, com `{main}` para o nome do principal) e a descrição do principal passa a citar as reservas.
- **Playlists do servidor**: os links fixos de cada servidor viram uma lista única de playlists (nome, descrição, gêneros e ordem), a mesma para todos os bots do pool e com no máximo 25 itens. O novo `/playlists importar` aceita um arquivo que acompanha o bot, um anexo `.json` ou um texto colado e só acrescenta (nunca altera nem remove; repetidas por nome ou link e as que passam do limite vão para o relatório), e `/playlists exportar` gera o arquivo no mesmo formato. Só o dono do servidor, Administrador ou quem tem Gerenciar Servidor pode importar, exportar ou alterar a lista, pelo comando, pelo `/fav_manager` ou pelo painel. O menu do `/play` ganhou um filtro por gênero. O que o bot principal já tinha em links do servidor é copiado na primeira leitura de cada servidor. A lista oficial da comunidade (`data/playlists/playlists-empire.json`, com a descrição do formato em `data/playlists/README.md`) vem com o bot.
- **Canal de pedidos único e painel multi-player**: o canal de pedidos passa a ser um por servidor, para todos os bots (a configuração do principal é copiada na primeira leitura). Só o bot do painel (o principal; sem ele, a primeira reserva presente) envia, edita e trata as mensagens do canal; quem toca o que foi pedido é o bot que já está na call de quem pediu, senão o primeiro livre. Com um player a mensagem continua sendo a skin dele; com dois ou mais vira uma lista (um bloco por player; call que `@everyone` não vê não mostra a faixa nem quem pediu), atualizada no máximo a cada 3 s. Os botões, o select de playlists e o pedido pelo modal agem sempre no player da call de quem apertou e avisam quem está fora de call. Se o bot do painel sai (ou o principal entra), o novo reenvia o painel. O painel web do canal usa a mesma configuração do servidor.

### Alterado
- **Painel e `/fav_manager`: playlists do servidor**: a categoria Links do painel passou a gerenciar as playlists do servidor (lista única para todos os bots, sem seletor de bot), com gêneros e ordem, erros por campo, importação só-acrescenta com relatório e exportação no formato novo; o formulário leva a versão da lista e uma alteração feita em outro lugar pede recarregar a página. O menu `/fav_manager` do servidor usa a mesma lista.
- **Testes do painel mais enxutos**: removidos 54 testes de baixo valor em `tests/panel` (texto de `.env.example`/CSS/templates, favicon, caracterização da página de status, micro-otimizações do cache de marca) e fundidas variantes repetidas, sem tirar nenhum teste de segurança. A cobertura do painel não muda.
- **Suíte de testes enxuta (pastas logs, updater, web, persistence, serialization, rules, config, runtime, deploy, brand e repo)**: saem testes obsoletos, de caracterização, de mutação, de estrutura, que liam o texto de docs/ativos e vários testes para o mesmo caminho; ficam segurança, persistência, contratos e regras puras. Sem mudança no bot.
- **Testes**: enxugadas as suítes de `tests/audio`, `tests/cogs` e `tests/pool` (caracterização em massa, testes de mutação e testes em volta de correções já feitas) e removidos os helpers de `tests/support` que nenhum teste usa mais; ficam os testes de segurança, contratos Discord/Lavalink e um por bug real.

### Corrigido
- **Link da importação de playlists fora do log**: o parâmetro `link` do `/playlists importar` (que pode trazer `?token=` ou a assinatura do CDN) agora aparece como `***` no contexto dos erros, inclusive em nível DEBUG ou em servidor de `LOG_DEBUG_GUILDS`.
- **`/play` lia o documento errado**: a configuração do servidor era buscada com o id de quem pediu a música, não com o do servidor; agora usa o id do servidor.

### Documentação
- **README e AGENTS.md**: badge do Docker Hub, bloco de links (convite do bot, Discord e página do projeto) e aviso de que não há compromisso de suporte à hospedagem própria; novo "Mapa de risco" no `AGENTS.md` ligando áreas do repositório aos níveis Baixo, Médio e Alto.

## [2.1.2] - 2026-10-28

Status automático do canal de voz ligado por padrão (com a opção permanente no painel › Geral), nova tentativa quando o YouTube falha e correções de log e de seletor de skin.

**Ao atualizar:**
- O status do canal de voz passa a ficar **ligado em todo servidor**, inclusive onde alguém o tinha desligado antes (o ajuste antigo não se distingue de "nunca configurou"). Quem não quer o status desliga de vez em `/setvoicestatus` › permanente (texto vazio) ou no painel › Geral (caixa permanente desmarcada). O bot precisa da permissão Definir o Status do Canal de Voz; sem ela o player mostra um único aviso.
- O `update` do Docker troca só a imagem do bot. A imagem do `updater-proxy` não muda nesta versão (`proxy.py` e o `Dockerfile` ficam como na 2.1.1), então, em quem já tem a 2.1.1 instalada, a linha do proxy no compose fica como está. Numa instalação nova, as duas linhas `image:` do compose usam a 2.1.2.
- Não há variável nova nem mudança de compose além do número da imagem.

### Adicionado
- **Status automático do canal de voz, ligado por padrão**: sempre que o bot entra num canal de voz, o status do canal passa a mostrar o emoji do provedor e `Tocando: Música - Artista`, e acompanha cada troca de faixa, sem ninguém rodar `/setvoicestatus` a cada sessão. O "permanente" é o modo automático: um valor por servidor, o mesmo para todos os bots do pool, ligado em todo servidor, **inclusive em quem tinha desligado antes** (o ajuste antigo não se distingue de "nunca configurou"). Para desligar de vez, use `/setvoicestatus` › permanente (texto vazio) ou o painel › Geral, onde a opção permanente é uma caixa de seleção mais o campo do modelo (vazio = modelo padrão). Modelos salvos continuam valendo; o modelo padrão é `{track.emoji} Tocando: {track.title} - {track.author}`. O modal permanente vem preenchido com o modelo em uso. O botão e o `/setvoicestatus <modelo>` mudam só a sessão atual, que volta ao permanente quando o bot sai, muda de canal ou reinicia. O palco continua só com o modo de sessão. O status é reaplicado a cada 5 minutos para desfazer edição manual do canal, e as trocas rápidas de faixa são coalescidas (no máximo um envio a cada 5 s por player e 2 por segundo por bot). Num canal sem a permissão Definir o Status do Canal de Voz o player mostra um único aviso.

### Alterado
- **Trava dos comandos com o status ligado**: em canal de voz, `skip`, `skipto`, `back`, `voteskip`, `seek` e o forceplay do embed passam a esperar 5 s depois do início da faixa (eram 30 s); no palco continuam 120 s. O dono do bot segue isento.

### Corrigido
- **Desligar o status limpa o canal**: ao desligar (modal, `/setvoicestatus` vazio, sair ou mudar de canal) o último status deixa de ficar preso no canal de voz; antes o envio de limpeza não saía porque o status já estava marcado como desligado. Quando o bot muda de canal por conta própria, o canal antigo também é limpo e a sessão volta ao permanente (o tratamento existia, mas nunca rodava para o próprio bot); se um moderador move o bot de canal, o canal antigo ainda pode ficar com o último status.
- **Emoji do provedor no status**: o `{track.emoji}` usa o emoji do provedor (`emojis.json` do dono, depois o emoji de aplicação do próprio bot, depois o Unicode); antes saía sempre o genérico.
- **Texto do status mais seguro**: título, artista, playlist e nome de quem pediu entram inertes (sem menções, emojis, links nem formatação), e um título como `{requester.id}` deixa de expor o ID de quem pediu; o corte em 500 unidades UTF-16 não parte mais um emoji personalizado.
- **Seletor de skin do `/change_skin`**: as listas "Modo Normal" e "Modo Fixo (Song-Request)" passam a mostrar cada skin como um link embutido em que só o nome clica (até 4 por linha), com títulos legíveis, também nas linhas de resumo depois da seleção. Antes a lista do Modo Normal aparecia como texto cru no Discord desktop.
- **Falha de reprodução do YouTube**: quando o YouTube falha ao carregar a faixa ("All clients failed" ou "Read timed out"), o bot tenta a mesma faixa mais uma vez, após 2 s e a partir da posição em que a faixa estava, antes de reportar o erro e pular; a nova tentativa e a troca de nó do YouTube acontecem uma só vez por faixa, e as tentativas gerais têm limite (6); esgotadas, o player reporta e pula a faixa em vez de ficar travado ou repetir sem fim. A recuperação pelo YouTube também vale para faixas espelhadas, mas só quando há outro nó com busca no YouTube; sem ele, o erro é reportado e a faixa é pulada.
- **ID do OAuth do painel no log**: o `PANEL_OAUTH_CLIENT_ID` (ID público do bot 1, um número de 17 a 20 dígitos) deixa de ser mascarado no log, nos relatórios de erro e no shell do dono. Nenhum segredo muda: `PANEL_OAUTH_CLIENT_SECRET`, os demais `*_CLIENT_ID` (como `SPOTIFY_CLIENT_ID`) e as chaves do Last.fm continuam mascarados.
- **Aviso de PyNaCl e dave.py no console**: o console deixa de mostrar, a cada subida, o aviso da biblioteca de que o suporte a voz não está instalado (`... not installed, voice will NOT be supported`). Os demais avisos da biblioteca continuam aparecendo.
- **Sessão de palco preservada com o status permanente**: salvar o permanente (modal ou painel › Geral) não derruba mais a sessão de palco ativa nem dá o modelo do servidor a um palco, e a retomada após reinício continua restaurando a sessão de palco salva, como na 2.1.1.

### Removido
- **Aviso periódico de servidores sem o dono ou a equipe**: o bot deixa de registrar, a cada atualização das informações da aplicação, o aviso de servidores onde o dono ou a equipe não está presente ou não tem a permissão Gerenciar Servidor (o bloco só calculava e registrava, sem sair do servidor nem avisar ninguém). A chave `SILENT_PUBLICBOT_WARNING` deixa de existir; se ainda estiver no seu `.env`, pode apagá-la.

## [2.1.1] - 2026-10-28

Log centralizado com redação de segredos, `assets/` em subpastas e arte nova da marca, emojis de aplicação, novas permissões do convite e correções do teste em produção.

**Ao atualizar:**
- Quem fixa `INVITE_PERMISSIONS` no compose ou no `.env` (como o compose de produção da VPS) deve trocar o valor para `2533601240804560` e recriar o container para o convite novo valer; sem isso, vale o valor antigo. Os servidores onde o bot já está só ganham as permissões novas (Ler o Histórico de Mensagens, Definir o Status do Canal de Voz, Fixar Mensagens) se um administrador as conceder ao cargo do bot ou o bot for convidado de novo.
- O `update` do Docker troca só a imagem do bot. A imagem do `updater-proxy` não muda nesta versão (`proxy.py` e o `Dockerfile` ficam como na 2.1.0), então, em quem já tem a 2.1.0 instalada, a linha do proxy no compose fica como está. Numa instalação nova, as duas linhas `image:` do compose usam a 2.1.1.
- O console passa a mostrar só problemas e um resumo periódico em `INFO`; as chaves novas de log têm padrão seguro e são opcionais (`docs/guides/logs.md`).

### Adicionado
- **Emojis de aplicação (ícones originais de volta em botões e menus)**: cada bot principal envia, ao ficar pronto, os emojis de `assets/emojis/` para a própria aplicação no Discord (só os que faltam; nunca apaga nem altera os existentes), e botões, menus e mensagens passam a usá-los. Sem o emoji, vale a reserva em Unicode; o `emojis.json` do dono continua tendo precedência. Chave nova `APP_EMOJIS_GUILD_BOTS` (padrão `false`): com `true`, os bots de servidor do `guild_bots.json` também enviam os emojis. Guia em `docs/guides/emojis.md`.
- **Log centralizado com a biblioteca padrão (item 7, fase P1)**: o pacote `empiremuse/logs/` configura o `logging` do processo num ponto só. Console com cor por severidade (nunca no arquivo), contexto de bot e servidor em cada linha e arquivo de log opcional. Chaves novas no `.example.env`:
  - `LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING` ou `ERROR`; padrão `INFO`).
  - `LOG_COLOR` (`on` ou `off`; padrão `on`, só no console).
  - `LOG_FILE` (`auto`, `on` ou `off`; padrão `auto`: grava arquivo fora da imagem Docker e não grava dentro dela). `ENABLE_LOGGER` continua valendo como sinônimo de `LOG_FILE=on` e nunca desliga nada.
  - `LOG_DEBUG_GUILDS` (IDs de servidores, separados por vírgula, que registram em `DEBUG` mesmo com o nível global mais alto).
  - `METRICS_INTERVAL` (segundos entre os resumos periódicos de métricas; padrão 300, mínimo 60; 0 desliga o resumo).
- **Agregação de erros repetidos**: avisos e erros iguais (mesmo logger, nível, modelo da mensagem e tipo de exceção) saem uma vez e viram um resumo por janela de 60 s, em vez de inundar o console e o arquivo.
- **Relatório de subida por etapas (item 7, fase P2)**: a subida do bot mostra, em etapas, a pasta de execução, o Python, a versão do bot, os cogs carregados e os que falharam, o MongoDB, o Java, os nós do Lavalink e se há uma versão estável nova disponível.
- **Eventos do player no log (item 7, fase P3)**: início e fim de faixa, pausa, troca de nó e erros saem no log com servidor, canal, duração e origem. O título da faixa só aparece em `DEBUG`. Em escala o `INFO` fica silencioso: início e fim de faixa vão para `DEBUG` e só os problemas sobem para `WARNING`.
- **Resumo periódico de métricas**: a cada `METRICS_INTERVAL` o log traz faixas tocadas, erros por tipo, players ativos, CPU e RAM do Python e do Java local, nós do Lavalink e latência do gateway e da voz.
- **Estado dos nós de áudio no log**: as transições de cada nó (conectado, caído) e o caso de todos indisponíveis são registradas.
- **Erros com contexto (item 7, fase P4)**: um erro inesperado de comando sai como `ERROR` com traceback, o código `ERR-XXXXXX` e o contexto do comando (nome, usuário, servidor e canal por ID, parâmetros resumidos por tipo; texto livre só como tamanho fora do `DEBUG`). Erros esperados do usuário (cooldown, permissão, argumento inválido) ficam em `DEBUG`.
- **Exceções não tratadas no log**: as exceções do loop de eventos, das threads e do `sys.excepthook` saem no log de erros, com redação, desde o início da subida.
- **Guia de logs**: novo `docs/guides/logs.md` (chaves, nível por servidor, arquivo e rotação, o que nunca é gravado, como investigar um `ERR-XXXXXX`) e o [ADR-0005](docs/adr/0005-logs-stdlib.md).

### Alterado
- **`assets/` em subpastas e arte nova da marca**: as imagens passam a ficar em `assets/brand/`, `providers/` (ícones das plataformas e do Last.fm), `player/`, `skins/`, `ui/` (interface e tutoriais), `docs/` (imagens do README) e `emojis/`, com `SHA256SUMS` de caminhos relativos. `asset_url(nome)` e as chamadas não mudam, e uma imagem Docker passa a buscar as imagens pela tag da própria versão (`.../v<versão>/assets`), então uma versão publicada nunca perde as suas, mesmo que a `main` mude. Os arquivos soltos na raiz de `assets/` ficam por ora como cópias para quem roda a 2.1.0, que ainda os busca na `main`; eles saem numa versão futura (a 2.2.0), e quem hospeda o bot por conta própria na 2.1.0 deve atualizar antes.
- **Arte nova em `assets/brand/`**: novos `avatar.png` (1326×1326), `banner.png` (2738×959) e `logo.svg`, os avatares alternativos em `assets/brand/avatares/` (`Avatar-EmpireMuse_1.png` e `_2` a `_5.jpg`), o `favicon.ico` e o `logo-256.png` (256×256, ~31 KB), que passa a ser o logo do `README.md`, do painel e da página pública de status no lugar do `logo.svg` de 6 MB (a página embutia o SVG em base64, cerca de 8,4 MB por visita); `logo.svg` e `avatar.png` ficam como arquivos-fonte. O `docs/identidade-visual.md` descreve os arquivos e os tamanhos.
- **Permissões do convite do bot**: o convite passa a pedir Ler o Histórico de Mensagens, Definir o Status do Canal de Voz (necessária ao `/setvoicestatus`) e Fixar Mensagens, e deixa de pedir Usar Comandos de Aplicativo e Pedir para Falar (sem uso). O padrão de `INVITE_PERMISSIONS` passa a `2533601240804560` no `.example.env`, no modelo da Hostinger e no egg do Pterodactyl. Quem já definiu `INVITE_PERMISSIONS` mantém o valor antigo até alterá-lo.
- **`print` e `traceback.print_exc()` migrados para o log (item 7, fases P2 a P4)**: os `print` (incluindo todo o caminho de subida do bot) e os `traceback.print_exc()` do código do bot passam a sair pelo log, com nível, cor, contexto e redação de segredos.
- **`COMMAND_LOG` só com IDs (item 7, fase P4)**: o registro de comandos deixa de gravar nome de usuário, apelido, nome do servidor, conteúdo da mensagem e URL de anexo; grava `user_id`, `guild_id`, o comando e as opções resumidas por tipo, no console e no arquivo. Continua opt-in.

### Corrigido
- **Autoplay a partir de uma faixa do Spotify**: deixa de falhar com `TypeError` e de esperar 15 s toda vez que a fila acaba.
- **Recomendações do Spotify por artista**: voltam a funcionar (a busca pede até 10 resultados, o máximo da API). Só erros transitórios são repetidos (falhas de conexão, timeouts e HTTP 5xx); 4xx, 429 e erros de código falham uma vez, sem espera. "Sem resultados" de um provedor deixa de imprimir um traceback.
- **Fixar a mensagem do player**: a checagem passa a exigir Fixar Mensagens, em vez de Gerenciar Mensagens.
- **Lista de artistas das faixas do Spotify**: os três montadores da lista de artistas com link passam a montar o link com escape, então um nome com caracteres especiais deixa de quebrar a exibição.
- **Ícone do Apple Music**: o arquivo `assets/provider_applemusic_icon.png` estava truncado e aparecia quebrado onde o bot o exibe; foi substituído pela imagem completa (500×500).
- **`!updatelog` na imagem Docker**: sem o `.git`, o comando deixa de dizer que o bot está em ambiente de desenvolvimento e mostra as novidades da versão em execução, com o link das notas da versão; se a consulta falhar, mostra só o link. Na imagem sem versão, informa que não há histórico de atualizações e aponta para as versões publicadas.
- **Exibição do `!nodeinfo` e do "sobre"**: a região do nó aparece como o dono a escreveu (o nó local mostra "Local", em vez de "Us_Central"), a memória sai com rótulos que dizem o que é (heap Java no `!nodeinfo`; RAM do bot, do Lavalink e total no "sobre"), em MiB e no formato brasileiro, os contadores usam ponto de milhar (1.035) e o "sobre" ganha a linha da versão do EmpireMuse.
- **Status do canal de voz sem a permissão**: `/setvoicestatus` e o status automático do player checam a permissão Definir Status do Canal de Voz no canal antes de ligar e avisam com uma mensagem clara quando ela falta, em vez de falhar com traceback. Se a permissão for retirada com o status já ligado, o bot o desliga e avisa uma vez no player.

### Segurança
- **Nomes externos com escape de markdown (S-31)**: nomes vindos de fontes externas (artistas, títulos, playlists, álbuns, Last.fm) e de skins personalizadas passam por escape de markdown antes de aparecer em embeds e mensagens; links montados pelo bot só aceitam `http` e `https`.
- **`ytoauth` só por mensagem direta (S-32)**: o comando envia a confirmação da conta do Google e o token só por mensagem direta ao dono, que se apaga em 10 minutos; o canal recebe só um aviso. Quem já teve um token exibido num canal deve revogá-lo e gerar outro (`docs/guides/youtube-oauth.md`).
- **Webhook de erro com redação (item 7, fase P4)**: o traceback enviado ao webhook de erros passa pelo mesmo saneamento e redator do log, em vez de mascarar só o token do próprio bot.
- **Menções do bot sem `@everyone` nem cargos**: o `allowed_mentions` padrão do bot deixa de permitir `@everyone` e menções a cargos; menções a usuários seguem funcionando.
- **Redator único de segredos no console e no arquivo de log (item 7, fase P1)**: tokens, senhas e demais segredos configurados passam por um só redator antes de chegar ao console e ao arquivo, e os caracteres de controle e o tamanho de cada registro são saneados. Segredos novos (por exemplo, senhas de nó) são registrados no redator quando surgem.
- **Saída de erro do Java e do Lavalink pelo log, com redação (item 7, fase P2)**: o `stderr` do Java e do Lavalink passa a sair pelo log do bot, com os segredos redigidos, em vez de ir direto ao console. O log de comandos (`COMMAND_LOG`) também passa pelo redator.
- **`exportsource` sem links simbólicos para fora do projeto (S-29)**: o `source.zip` deixa de incluir arquivos cujo caminho real fica fora do projeto e do diretório de execução (links simbólicos). Uma exportação interrompida também deixa de deixar arquivos temporários para trás.

### Removido
- **Aviso de bot público e licença GPL-2 no console**: o aviso herdado de bot público e o texto da licença GPL-2 deixam de aparecer no console; o aviso de servidores sem o dono ou a equipe continua.

## [2.1.0] - 2026-10-27

Atualização da stack (Python 3.14, Java 25, PyMongo Async), atualização automática do bot no Docker pelo comando `update` e correções de segurança.

### Adicionado
- **Atualização do bot por tag anotada e aviso pós-reinício (item 18, fase P2)**: o comando `update` (prefixo e botão "Atualizar Bot" do painel) volta a funcionar em checkouts git fora de container e ganha os modos `git`, `panel` (imagem Docker sem proxy: mostra a versão e manda atualizar pelo painel da hospedagem) e `manual`. Só o dono aciona e confirma (60 s), um `update` por vez. A confirmação mostra de → para, o "o que mudou" do `CHANGELOG.md` e o aviso de que o bot fica indisponível e reinicia ao fim; sem supervisor detectável (`INVOCATION_ID`, ou seja, sem systemd), avisa que o bot vai parar e precisa ser iniciado à mão. Nos modos `panel` e `manual`, se a consulta da versão disponível falhar, o bot responde "Não consegui consultar a versão disponível agora." com a ação do modo e o link das versões publicadas.
- **Reinício e aviso pós-boot**: ao aplicar, o bot sai com o código 75 e o supervisor (systemd com `Restart=on-failure` e `RestartForceExitStatus=75`) o reinicia. A subida só é dada como boa quando o pool inteiro está saudável (não só o bot que pediu). O aviso sai pelo bot que pediu ou, se ele não está mais no pool, pelo primeiro bot pronto, no canal de origem (ou por DM, sem menções): "Atualizado de A para B" com o "o que mudou", ou que a atualização falhou e voltou à versão anterior. Com uma atualização pendente, o pool é reavaliado a cada 5 s até ficar saudável; sem pendente, não há essa vigia.
- **Guarda de boot (`boot_guard`)**: roda antes de importar o bot e conta as subidas desde a atualização; se a versão nova não deixar o pool pronto em 2 subidas, na terceira volta ao commit anterior, reinstala o lock anterior e sai com 75.
- **Proxy de atualização do Docker (item 18, fase P3)**: `empiremuse/updater/proxy.py`, um arquivo único só com a biblioteca padrão, que escuta num socket Unix (0660) e fala com o `docker.sock` em nome do bot. Só aceita as rotas fixas do auxiliar de atualização (create com alvo `X.Y.Z@sha256:…`, start, inspect do `State`, logs com prefixo próprio e delete); o corpo do bot é descartado e o container do auxiliar é criado a partir de um template fixo (sem privilégios elevados do Docker, sistema de arquivos somente leitura, limites de memória e processos). O proxy não tem rede, só o socket; o auxiliar também não tem rede (`NetworkMode` `none`), só o `docker.sock` (equivalente a root por desenho), e quem puxa a imagem é o dockerd. Roda com `python -I -S` do interpretador base e recusa subir fora dessas condições (saída 2 para configuração inválida, 70 para ambiente de execução inseguro, 1 para falha do servidor). Configuração por `UPDATER_DOCKER_SOCKET`, `UPDATER_LISTEN_SOCKET`, `UPDATER_PROJECT_NAME`, `UPDATER_PROJECT_DIR`, `UPDATER_SERVICE`, `UPDATER_IMAGE_REPO` e, opcional, `UPDATER_PEER_UID`.
- **Script do auxiliar**: puxa a imagem por digest, exige que o `EMPIREMUSE_VERSION` dela seja o alvo, troca uma única linha `image:` do compose, sobe o serviço e, se falhar, restaura o compose anterior. Recusa downgrade. Códigos de saída: 0 sucesso, 64 alvo inválido, 65 validação ou atualização do compose (linha `image:` inválida, backup, arquivo temporário, troca do arquivo, ou pasta do projeto, compose e `.env` que não pertencem ao usuário do auxiliar, são link simbólico ou aceitam escrita de grupo/outros), 66 pull, 67 downgrade, 68 versão da imagem, 70 rollback feito, 71 rollback falhou.
- **`update` no Docker pelo proxy (item 18, fase P4)**: com `UPDATE_PROXY_SOCKET` configurado (caminho absoluto do socket do proxy), o modo `docker` passa a valer antes dos demais e o comando `update` atualiza o bot sozinho. O bot só fala com o proxy; quem troca a imagem do compose, com backup e rollback, é o auxiliar. Sem a variável, o comportamento não muda: o bot só informa a versão nova.
- **Releases imutáveis com digest**: o bot consulta as releases publicadas do GitHub e só considera as definitivas, imutáveis, com tag `vX.Y.Z` e o `image-digest.txt` da imagem. O alvo é a maior versão acima da instalada, sempre por digest. Qualquer falha na consulta vira uma mensagem genérica, sem URL nem detalhe.
- **Confirmação e acompanhamento do `update` Docker**: o dono confirma vendo de → para, o "o que mudou" do CHANGELOG da versão alvo e o aviso de indisponibilidade. O bot cria e inicia o auxiliar e acompanha o resultado (até 15 min), contando no canal e por DM; um `update` por vez. Se o compose não é o esperado (formato da linha `image:` sem suporte) ou as permissões do projeto não são seguras, a resposta diz isso com uma mensagem clara e nada muda.
- **Aviso pós-boot do fluxo Docker**: quando o pool fica saudável, o bot confere a versão que de fato subiu e o resultado do auxiliar e avisa uma vez, no canal de origem ou por DM: "Atualizado de A para B", ou que a atualização falhou e o bot voltou ou continua na versão anterior.
- **Modo `panel` pelas releases**: sem o proxy, a imagem gerenciada consulta as releases do GitHub e mostra a versão disponível com o "o que mudou", mandando atualizar pelo painel da hospedagem.
- **`.example.env`**: nova chave `UPDATE_PROXY_SOCKET` (vazia por padrão; caminho relativo é ignorado com um aviso).
- **Versão e saúde da imagem (item 18, fase P1)**: a imagem Docker passa a trazer `EMPIREMUSE_VERSION` (a versão da tag) e o `HEALTHCHECK` deixa de depender do RPC: o bot grava um heartbeat a cada 15 s só quando todos os bots estão prontos e há ao menos um nó de áudio (quando esperado), e `python -m empiremuse.health` falha se ele tiver mais de 60 s. O arquivo é apagado na subida.
- **Release assinada e com digest**: o `release.yml` assina a imagem com cosign (keyless, Sigstore), verifica a assinatura no mesmo digest e cria a GitHub Release com o `image-digest.txt` e as notas do `CHANGELOG.md`. A imagem vai ao Docker Hub antes da assinatura e da Release: se uma dessas etapas falhar, o job falha e a Release não é criada, então o bot não oferece a versão, mas a imagem já publicada não é desfeita. A tag precisa ter o formato `vX.Y.Z[-rc.N]`, checado antes de qualquer build. Só o job `docker` ganha `id-token: write` e só o `github-release` ganha `contents: write`. `docs/guides/release.md` descreve o fluxo e o `cosign verify` manual.
- **Configuração do CodeRabbit (`.coderabbit.yaml`)**:
  - Revisão em pt-BR, perfil `chill`, sem herdar da organização, com instruções por caminho e dizendo explicitamente que `AGENTS.md` e `.claude/rules/empiremuse/*` prevalecem sobre `.claude/rules/ecc/*` (sem meta de 80% de cobertura nem TDD obrigatório).
  - Ignora locks, `assets/`, estáticos vendorizados do painel e submódulos; ferramentas de lint e de segurança ativadas; checks de pré-merge para título (Conventional Commits), CHANGELOG e segredos.
- **Compose de produção da VPS (`deploy/docker-compose.hostinger.yml` e `deploy/env.example.hostinger`)**: o compose de arquivo único usado na VPS da Hostinger (atrás do Traefik + Cloudflare) e o modelo do `.env` só com os segredos (valores vazios); ao usar, são renomeados para `docker-compose.yml` e `.env`.
- **Auto-update no compose da Hostinger (item 18, fase P5)**: `deploy/docker-compose.hostinger.yml` ganha o serviço `updater-proxy` (único com o `docker.sock`, sem rede, somente leitura, sem capabilities, com limites de memória e processos), o `UPDATE_PROXY_SOCKET` e o volume `updater-sock` no bot (que nunca recebe o grupo do Docker). As duas imagens passam a usar `tag@sha256` com um marcador de zeros a trocar pelo `image-digest.txt` da release. `deploy/env.example.hostinger` ganha `DOCKER_GID` (obrigatório enquanto o proxy existir). O `Dockerfile` cria o diretório do socket com dono e modo restritos.
- **Documentação do auto-update (item 18, fase P5)**: novo `docs/guides/auto-update.md` (modos, funcionamento, implantação passo a passo, unit do systemd para o modo git, códigos de saída 64 a 71 e limitações: Lavalink fora do ar, modo git e painel da Hostinger) e `docs/adr/0004-auto-update-proxy.md`. `docker.md` (seção 7), `release.md` (digest para o compose, seção 5.4), `architecture.md` (componente atualizador) e o `README.md` apontam para eles.

### Alterado
- **Versão de teste reconhecida como versão atual (item 18, D13)**: a imagem Docker com versão `X.Y.Z-rc.N` passa a reconhecê-la como a sua versão atual, então um bot de teste pode usar o `update` para a próxima versão estável (por exemplo, `2.1.0-rc.2` → `2.1.0`). Os alvos continuam só estáveis (releases definitivas, tag `vX.Y.Z`): nunca um `rc`. Sem versão estável mais nova, o bot diz que está na versão de teste. `docs/guides/auto-update.md` descreve o caso.
- **Release: verificação da assinatura com nova tentativa**: o `cosign verify` do `release.yml` repete até 6 vezes, com 10 s entre as tentativas, porque o índice de referrers do Docker Hub demora a refletir a assinatura recém-publicada. A identidade exata e o emissor continuam exigidos e, esgotadas as tentativas, o job falha com `::error::` e a versão não é anunciada.
- **`update` do modo git: reversão robusta (item 18, fase P2)**: a reversão passa a limpar uma troca de versão interrompida no meio (arquivos novos e trava do git) e desiste com aviso depois de 3 tentativas; se o estado não puder ser gravado, o bot sobe sem tentar reverter. O update também é recusado de antemão quando um arquivo seu (ou um link) ocupa um caminho que a nova versão acrescenta, listando até 5 caminhos; e a reversão só apaga arquivos idênticos aos da nova versão, mantendo os seus.
- **`update` do modo git: estado gravado antes do checkout (item 18, fase P2)**: o estado da atualização passa a ser gravado antes do checkout; se o processo cair ou for interrompido no meio, a próxima subida tenta restaurar a versão anterior antes de carregar o bot. Se a reversão falhar, o estado permanece para nova tentativa.
- **`update` do modo git**: deixa de seguir a branch e o `origin` do clone e usa só o repositório oficial. Aceita apenas tags anotadas `vX.Y.Z` mais novas que a versão atual e contidas na `main`; roda `git` sem shell, com ambiente mínimo e configuração endurecida (hooks desligados, `fsckObjects`, sem herdar `~/.gitconfig`), instala as dependências com hashes, roda um smoke de importação e, se algo falhar, volta ao commit anterior e reinstala o lock anterior ("revertido"). `updatelog` e `exportsource` também passam a rodar sem shell.
- **Novo avatar da marca**: `assets/brand/avatar.png` (1024×1024) passa a ser a arte "EmpireMuse 1" (garota chibi com fones, coroa e asas sobre um campo de estrelas violeta), no lugar da arte da nebulosa. O `discloud.config` e o guia da Discloud seguem apontando para o mesmo caminho.
- **Cobertura crítica**: `empiremuse/updater/*`, `empiremuse/health.py` e `empiremuse/version.py` entram na lista de áreas com cobertura mínima de 90% no `ci.yml`.
- **Satélites (item 6, fase S4)**: `jishaku` passa para o fork `v2.6.6.post3` (`import_expression` 2; o `jsk py` com `module!.attr` volta a funcionar) e o `EmpireMuse-LL-binaries` para a release `0.0.5`, com o plugin de letras 2.7.1 compilado do commit `d0dfbb13` do mantenedor (a tag 2.7.1 não compilava). Docs (`README.md`, `CREDITS.md`, `docs/`) com as novas versões.
- **Driver do MongoDB: `motor` → PyMongo Async (item 6, fase S3)**: `MongoDatabase` passa a usar `pymongo.AsyncMongoClient` (API async GA do `pymongo>=4.13`); o contrato público (métodos, assinaturas e cache) não muda. `motor` sai do `requirements.txt` e dos locks. Documentação (`AGENTS.md`, `docs/architecture.md`) atualizada.
- **Dependências atualizadas (item 6, fase S3)**: os dois locks regerados com hashes e o corte único `--exclude-newer 2026-10-20T00:00:00Z` (exceções só para `yt-dlp`, `certifi`, `brotli` e `brotlicffi`; a de `setuptools` sai). Produção: `cachetools` 7.2.2 → 7.2.4, `portalocker` 4.4.0 → 4.4.1, `setuptools` 84.1.0 → 84.2.0, `websockets` 17.2 → 17.3 e `yt-dlp` 2026.10.21 → 2026.10.26; saem `motor`, `nodriver`, `deprecated`, `mss` e `wrapt` (57 → 52 pacotes). Desenvolvimento: `ast-serialize` 0.13.0 → 0.13.1. `disnake`, `pytest` e `pytest-cov` não mudaram. O comando de produção em `ci.yml` e `docs/development.md` é idêntico ao cabeçalho do lock.
- **Java 25 (item 6, fase S1)**: a imagem Docker passa para o JRE Temurin 25, e o JDK de reserva baixado fora do Docker para o Liberica 25 LTS no x64 (o i586 fica no último 21.0.x, porque o JDK 25 não tem build x86 32-bit); o mínimo continua Java 17. O Lavalink local escolhe o GC (Serial com `LAVALINK_CPU_CORES=1`, G1 nos demais) e só passa `--enable-native-access` e `--sun-misc-unsafe-memory-access` em Java 24 e 25. Guias `docker.md`, `pterodactyl.md` e `atualizar-lavalink.md` atualizados.
- **Python 3.14 passa a ser o mínimo (mudança incompatível)**: o `ruff format` com alvo `py314` reescreveu `except (A, B):` como `except A, B:` (PEP 758) em 32 arquivos, então o código não importa mais no Python 3.13. Quem roda fora do Docker precisa do Python 3.14.
- **Python 3.14 (item 6, fase S2)**: runtime e piso passam do 3.13 para o 3.14 na documentação (README, AGENTS.md, guias, templates do GitHub, descrição do egg) e no job `ci`; o `audioop-lts` segue condicionado ao 3.13+. Notas datadas nos ADR-0001 e ADR-0003.
- **CI**: o uv passa a ser instalado com `--require-hashes` a partir de `.github/ci-uv-requirements.txt` (0.13.5, a mesma versão do Dockerfile), o novo job `ci-py315` roda a suíte no Python 3.15 sem bloquear o merge (`continue-on-error`).
- **Composes em `deploy/`**: o `docker-compose.yml` base sai da raiz para `deploy/docker-compose.yml` (lê o `.env` e o `.env.mongo` da raiz; uso: `docker compose -f deploy/docker-compose.yml --env-file .env up -d`), ao lado do override do Traefik.
- **Documentação**: `release.md` descreve o fluxo de patch atual (sem release candidate, `verify-ci` no lugar de `test` e o passo de implantação na VPS) e quando publicar (uma release junta vários merges; merge não gera imagem); `docker.md` e `pterodactyl.md` sem o aviso de tags "a partir da 2.0.0"; LL-binaries 0.0.4 em `youtube-oauth.md`, `development.md` e `atualizar-lavalink.md`; título do ADR-0003 no índice dos ADRs.
- **`docs/known-issues.md` enxuto**: só itens abertos (nenhum) e aceitos por desenho (KI-35); o histórico dos KI-01 a KI-58 fica no CHANGELOG e no git.

### Segurança
- **Last.FM sobre HTTPS (S-30)**: as chamadas à API e o link de autorização passam a usar HTTPS, as credenciais vão no corpo do POST (que não segue redirecionamentos) e os erros de rede do Last.FM são registrados sem a URL.
- **Update git endurecido (item 18, fase P2)**: tag leve, tag fora da `main`, tag que mudou de SHA, árvore suja e `requires-python` incompatível são recusados antes do checkout; `SOURCE_REPO`/`origin` hostis são ignorados; nenhum subprocesso do update vê `TOKEN`, `MONGO` nem variáveis `GIT_*`.
- **Logs sem cabeçalhos de requisição (S-28)**: erros de conexão e de busca no Lavalink, Spotify e Deezer passam a registrar só o status HTTP ou o tipo do erro, sem os cabeçalhos da requisição (que incluíam a senha do Lavalink).
- **`pip` removido da imagem de runtime** (Dockerfile do EmpireMuse): menos superfície no contêiner final. Quem instala pacotes em runtime (como `jsk pip` com `ENABLE_JISHAKU=true`) deixa de poder fazê-lo; a produção roda com o jishaku desligado.
- **`.gitleaksignore`**: registra as impressões digitais de achados já auditados e sem segredo (cliente OAuth público do YouTube TV, senha publicada de um nó Lavalink público, fixture falso de teste e um modelo `.env-example` antigo), para `gitleaks git` e `gitleaks dir` ficarem limpos.
- **`MONGO_SSL_FIX` com valor booleano estrito (CWE-295)**: antes qualquer valor não vazio desligava a validação do certificado TLS do MongoDB; agora só `true`, `1`, `yes` e `on` (sem diferenciar maiúsculas) a desligam, e vazio, ausente, `false` ou `0` validam. Com a validação desligada, o startup registra um WARNING (sem a URI). Mudança de comportamento para quem usava valores como `false` esperando o efeito oposto.
- **Raízes emSign C1, ECC C3 e ECC G3 removidas do `cacerts` da JRE da imagem** (Temurin 25), como já são no ca-certificates do Debian. No JDK de reserva da Liberica elas continuam confiadas (risco residual aceito, só fora do Docker).
- **Imagem Docker em Python 3.14.10 e uv 0.13.5**: a base `python:3.14-slim-trixie` fixada por digest e o uv 0.13.5 (corrige GHSA-hq85-5cpj-mr62), escolhido por estar fora da quarentena de 7 dias.
- **Raízes emSign C1 e ECC C3 desconfiadas na imagem**: desativadas em `/etc/ca-certificates.conf` (a CA eMudhra foi removida do `certifi` 2026.10.23, mas o Debian ainda a confiava).

### Removido
- **`nodriver` e o código morto que o usava (item 6, fase S3)**: saem o `nodriver`, `empiremuse/utils/music/youtube_trusted_session_generator.py`, o import em `wavelink/node.py`, `Node.refresh_potoken` e os testes `test_refresh_potoken_*`. Motivo de licença: o `nodriver` é AGPL-3.0 (0.32 e 0.50.x), incompatível com a GPL-2.0-only do projeto, e o único uso era código sem chamador em `empiremuse/`.
- **Submódulos git** (`.gitmodules` e os links em `repos/`): `EmpireMuse-LL-binaries`, `EmpireMuse-RPC-app` e `EmpireMuse-jishaku` passam a ser clones irmãos na raiz do workspace; ignores, workspace do VS Code, cobertura, `.coderabbit.yaml`, `AGENTS.md`, `docs/development.md`, ADR-0003 e o teste do RPC atualizados.
- **Pesquisas da etapa P-0 do painel** (`docs/painel/pesquisa-backend.md`, `pesquisa-externa.md` e `pesquisa-frontend.md`), superadas pelo painel pronto e pelo ADR-0002.
- **Regra `governanca-de-regras.md`** e a instrução correspondente no `.coderabbit.yaml`.

## [2.0.2] - 2026-10-26

Esta versão de manutenção corrige o fallback de busca de faixas parciais (Spotify e Deezer), assegurando que o bot consulte os provedores subsequentes quando a primeira busca retornar apenas faixas inadequadas.

### Corrigido
- **Músicas do Spotify/Deezer podiam tocar a versão errada**: quando a primeira busca de uma música em outra plataforma só trazia resultados inadequados (transmissões ao vivo ou com duração muito diferente), as buscas seguintes nunca eram feitas e o bot tocava o primeiro resultado ruim. Agora cada busca é tentada em ordem até achar uma faixa adequada, e só o resultado escolhido fica no cache compartilhado entre servidores.

## [2.0.1] - 2026-10-26

Esta versão de manutenção restaura a reprodução de faixas do SoundCloud através da inclusão do plugin Soundy no Lavalink local, conclui a eliminação de dependências instaladas via VCS Git em favor de pacotes verificados por hash SHA-256 (PyPI e release wheel da organização), finaliza a refatoração modular do player (KI-29b) e corrige falhas pontuais de estabilidade na fila e recuperação de buscas.

### Corrigido
- **SoundCloud voltou a funcionar (`scsearch:` e URLs `soundcloud.com`)**:
  - A fonte nativa do lavaplayer retornava `loadType: error` ("Something went wrong while looking up the track") por falha no HLS fMP4 do SoundCloud (upstream lavaplayer#189 e #202 em aberto).
  - Imagem Docker e Lavalink local passam para a release `0.0.4` do `EmpireMuse-LL-binaries`, que inclui o plugin [Soundy](https://github.com/lowkwrs/soundy) 1.1.0 (MIT, compilado do commit `e2c5da8`; SHA-256 fixado em `Dockerfile` e `branding.LAVALINK_PLUGIN_SHA256`) e um `application.yml` com a fonte nativa do SoundCloud desligada e `logging.request.includePayload: false`. O `-Dlogging.request.includePayload=false` da imagem foi mantido (defesa em profundidade).
  - O `application.yml` da 0.0.3 passa a ser reconhecido como oficial e é atualizado sozinho; arquivos personalizados continuam intocados.
- **Player (bugs preexistentes achados na refatoração da KI-29b)**:
  - A busca no YouTube deixava de funcionar até reiniciar o bot depois de qualquer falha na busca de uma música; agora os provedores do YouTube só são desligados pelas falhas conhecidas (vídeo indisponível, WebM não suportado, vídeo diferente do pedido).
  - Quando a reprodução de uma música falhava e o bot não tinha mais acesso ao canal de texto, o player travava em vez de seguir para a próxima música.
  - O cancelamento do tratamento de eventos do player durante o salvamento da fila não se perde mais silenciosamente.
  - O cache compartilhado de músicas de outras plataformas (Spotify, Deezer) guardava candidatas duplicadas; agora guarda só o resultado da busca.
- **Preservação de Padrões da Imagem Docker no `.example.env`**:
  - Comentadas as variáveis `RUN_LOCAL_LAVALINK`, `LAVALINK_JAVA_PATH`, `LAVALINK_HOME` e `LAVALINK_OFFLINE` no `.example.env` para evitar que a cópia do arquivo de exemplo para `.env` sobrescreva os valores pré-configurados pela imagem oficial (`RUN_LOCAL_LAVALINK=true`, etc.) no Docker Compose.
  - Documentado no `.example.env` e em `docs/guides/docker.md` o comportamento das variáveis da imagem e a equivalência fora do Docker via `DEFAULT_CONFIG`.

### Alterado
- **Refatoração interna do player (KI-29b)**: `PlayerEventsMixin.hook_events` (323 linhas), `PlayerStateMixin.cleanup` (195) e `PlayerAutoqueueMixin.resolve_track` (159) viram orquestradores curtos que chamam etapas de módulo (`event_steps.py`, `state_steps.py` e `autoqueue_steps.py`), na mesma ordem de efeitos, sem mudança de comportamento.

### Segurança
- **Dependências sem VCS e proteção do jishaku (KI-30)**:
  - `disnake` passa do commit git `96ed4459` para a versão estável `2.12.2` do PyPI, com hashes no `requirements-lock.txt`. O changelog 2.12.0–2.12.2 foi revisado: nenhuma das quebras (`Emoji.guild_id`, `SKU.subscriptions`, remoção do Python 3.8/3.9) afeta o código do projeto.
  - `jishaku` passa do fork `zRitsu/jishaku` para o fork da organização `EmpireCommunity/EmpireMuse-jishaku` `v2.6.6.post2`, instalado pelo wheel da release por URL com hash SHA-256; novo submódulo `repos/EmpireMuse-jishaku`. `requirements-git.txt` e o passo correspondente do Dockerfile e do CI foram removidos.
  - Ao carregar o jishaku (`ENABLE_JISHAKU=true`), o bot define `JISHAKU_MASK_SECRETS`, `JISHAKU_DM_ONLY` e `JISHAKU_OWNER_IDS` (a partir de `OWNER_IDS`, com `||` convertido em `,`); com `OWNER_IDS` vazio o jishaku **não é carregado** (aviso no log), prevenindo liberação indevida para a equipe do aplicativo; `JISHAKU_NO_DM_TRACEBACK` foi removido, e os tracebacks voltam por DM.
  - ADR-0003, `security.md` §8, `docs/development.md` e KI-30 atualizados.

### Documentação
- **Guia de Docker para Gerenciadores de Arquivo Único (Hostinger e Similares)**:
  - Adicionada seção em `docs/guides/docker.md` apontando para a receita de arquivo único mantida no [docker-compose-cookbook (`composes/empiremuse`)](https://github.com/Or4cu1o/docker-compose-cookbook/tree/main/composes/empiremuse).
  - Documentadas as restrições de gerenciadores web (limite de 256 caracteres por variável no painel, ausência de suporte a múltiplos arquivos compose e a `env_file`) e o suporte nativo a múltiplos bots via variáveis independentes (`TOKEN`, `TOKEN_2`..`TOKEN_5`).

## [2.0.0] - 2026-10-25

Esta versão representa uma reformulação ampla do [MuseHeart-MusicBot](https://github.com/zRitsu/MuseHeart-MusicBot) (zRitsu, GPL-2.0), modernizando a arquitetura para Python 3.13, reestruturando módulos monolíticos em mixins coesos, saneando dependências e endurecendo as diretrizes de segurança da aplicação. As publicações 1.x de teste foram retiradas e a primeira versão oficial do projeto é a **2.0.0**, lançada e homologada em produção na VPS após a validação das release candidates `2.0.0-rc.1` a `2.0.0-rc.5`. Com o lançamento estável, estão disponíveis as imagens Docker multi-arquitetura `or4cu1o/empiremuse:2.0.0`, `2.0`, `2` e `latest`.

### Adicionado
- **Override do Docker Compose para Produção com Traefik e Cloudflare**:
  - Adicionado `deploy/docker-compose.traefik.yml` para implantação em produção atrás de proxy reverso Traefik v3 integrado à Cloudflare (mTLS, Origin CA e `cloudflare-only`), removendo mapeamento de portas do host (`ports: !reset []`), conectando o serviço à rede externa `proxy` e configurando labels de roteamento Traefik (`traefik.http.routers.empiremuse.rule=Host(...)`, `traefik.http.services.empiremuse.loadbalancer.server.port=6000` e `traefik.docker.network=proxy`).
  - Definição explícita de `name: empiremuse` e `container_name` (`empiremuse` e `empiremuse-mongo`) no `docker-compose.yml` da raiz.
  - Documentação completa no guia `docs/guides/docker.md` e novo bloco de variáveis de ambiente em `.example.env` (`EMPIREMUSE_DOMAIN`, `RUN_RPC_SERVER`, `WEB_BIND_ADDRESS`, `PANEL_BASE_URL`, `PANEL_TRUST_PROXY`, `RPC_SERVER`, `RPC_PUBLIC_URL` e callback OAuth).
- **Registro de Decisão Arquitetural (ADR-0003)**: formalização da justificativa do fork `zRitsu/jishaku` para Disnake, fixado por SHA e desativado por padrão (`docs/adr/0003-jishaku-fork.md`).
- **Submódulos Git para Ecossistemas Satélites (PR #53)**:
  - Adicionada configuração declarativa de submódulos Git via `.gitmodules` com URLs HTTPS públicas da organização `EmpireCommunity` para `repos/EmpireMuse-RPC-app` e `repos/EmpireMuse-LL-binaries`, fixados nos commits correspondentes da branch principal.
  - Preservadas as regras de isolamento em `.gitignore` e `.dockerignore`, com atualização da lista fechada de pastas permitidas na raiz do repositório (`tests/repo/test_layout_raiz.py`) e inclusão de instruções de clonagem recursiva (`git clone --recurse-submodules` ou `git submodule update --init`) em `AGENTS.md` e `docs/development.md`.
- **Código Curto de Erro para Suporte (Fase 3 / F3-6)**:
  - Criação do módulo `empiremuse/rules/error_code.py` com a função `new_error_code`, gerando identificador aleatório no formato `ERR-XXXXXX` com 6 caracteres hexadecimais via `secrets.token_hex` (sem timestamps, IDs de usuários ou tokens). A função `safe_error_code` assegura geração resiliente sem propagar exceções.
  - Exibição do código de erro ao usuário em falhas inesperadas no Discord (comandos de barra e prefixados, consultas de integrações no modal e editor de skin) e na página de erro 500 do painel web.
  - Registro do código `ERR-XXXXXX` no arquivo de log da aplicação (`.logs/disnake.log`) e no webhook de relatório de erros (envio automático via `AUTO_ERROR_REPORT_WEBHOOK` ou botão manual de reporte com `ERROR_REPORT_WEBHOOK`), com identificação no embed e no anexo do traceback para cruzamento com os registros do sistema. Erros de validação e regras de negócio esperadas não geram código.
- **Configuração do Servidor Web e Relé RPC (Fase 3 / F3-4)**:
  - Novas opções de configuração adicionadas ao `DEFAULT_CONFIG`, ao `.example.env` e ao template do Pterodactyl: `RPC_SERVER_SECRET`, `RPC_ALLOWED_ORIGINS` e `WEB_BIND_ADDRESS`.
  - `RPC_SERVER_SECRET`: segredo para registro de bots no servidor RPC via cabeçalho `X-RPC-Key` (quando vazio, gera automaticamente um segredo criptográfico efêmero por processo para comunicação interna).
  - `RPC_ALLOWED_ORIGINS`: lista de origens de navegador permitidas no WebSocket do RPC (vazio aceita apenas mesma origem e clientes nativos sem cabeçalho `Origin`).
  - `WEB_BIND_ADDRESS`: endereço de escuta configurável do servidor web e relé RPC (padrão `0.0.0.0`, com suporte a `127.0.0.1` para ambientes locais/proxy reverso e registro de alerta caso exposto publicamente sem autenticação).
- **Configuração de Implantação na Discloud (Bloco D6 / Fase D)**:
  - Adicionados arquivos `discloud.config` e `.discloudignore` padronizados para hospedagem na Discloud no plano pago (1 GB de RAM, 1 vCPU e `AUTORESTART=true`), com validação pendente na plataforma real.
  - Filtro defensivo no `.discloudignore` bloqueando o envio de arquivos auxiliares de ambiente (`.env.*`), chaves criptográficas, cookies, bancos de dados locais e caches.
  - Documentação completa no novo guia técnico `docs/guides/discloud.md` detalhando integração via GitHub (método preferido sem arquivo de credenciais), boas práticas para upload alternativo via zip (`chmod 600`, exclusão imediata do zip), otimização de memória (`RUN_RPC_SERVER=false`, `PANEL_ENABLED=false`), persistência obrigatória via MongoDB externo e Lavalink local com integridade SHA-256.
- **Egg Oficial para Pterodactyl (Bloco D5 / Fase D)**:
  - Adicionado egg em `deploy/pterodactyl/egg-empiremuse.json` para instalação e hospedagem do bot em painéis Pterodactyl e Pelican (não verificado num painel real, teste em homologação pendente).
  - Suporte às imagens Docker oficiais `or4cu1o/empiremuse:0.1` e `or4cu1o/empiremuse:latest`, script de instalação automática de diretórios de dados em Alpine, sinal de parada `^C` (SIGINT) e variáveis de configuração com segredos vazios por padrão.
  - Documentação completa no novo guia técnico `docs/guides/pterodactyl.md` cobrindo fluxo de importação, criação do servidor, dimensionamento de memória (mínimo de 768 MB e recomendado 1 GB com Lavalink local), alocação automática de porta e segurança com subusuários.
- **Workflow de Release Multi-Arquitetura e Verificação de Tags (Bloco D4 / Fase D)**:
  - Adicionado workflow automatizado no GitHub Actions (`.github/workflows/release.yml`) acionado no envio de tags semânticas (`v*.*.*`).
  - Verificação prévia de segurança (`verify-tag`) validando se o commit da tag pertence estritamente ao histórico da branch `origin/main` (`git merge-base --is-ancestor`) antes de disparar testes e compilação.
  - Compilação e publicação multi-arquitetura (`linux/amd64` e `linux/arm64`) no Docker Hub (`or4cu1o/empiremuse`) utilizando Docker Buildx e QEMU, com geração e anexação de atestados de segurança SBOM (`sbom: true`) e Provenance em nível máximo (`provenance: mode=max`).
  - Publicação de tags semânticas (`X.Y.Z`, `X.Y`, `latest`) para releases estáveis e isolamento de release candidates (`X.Y.Z-rc.N`) sem impactar a tag `latest`.
  - Guia técnico completo para o mantenedor em `docs/guides/release.md` cobrindo versionamento SemVer, fluxo de publicação, pré-requisitos de segredos e conferência de imagens.
- **Orquestração com Docker Compose e MongoDB Opcional (Bloco D3 / Fase D)**:
  - Adicionado arquivo `docker-compose.yml` para orquestração declarativa e endurecida da aplicação, com o contêiner do bot configurado com sistema de arquivos somente leitura (`read_only: true`), `/tmp` em memória (`tmpfs`), descarte total de capacidades Linux (`cap_drop: [ALL]`), proibição de novos privilégios (`no-new-privileges:true`) e publicação restrita apenas da porta HTTP 8080 (Lavalink nunca exposto).
  - Suporte a serviço opcional de MongoDB em contêiner (`mongo:8.0.34` com imagem fixada por digest imutável) gerenciado via perfil do Compose (`--profile mongo`), com isolamento de credenciais administrativas em arquivo de ambiente próprio obrigatório (`.env.mongo`), exigido apenas quando o perfil estiver ativo e com porta do banco não publicada no host.
  - Documentação da orquestração com Docker Compose e exemplos práticos de execução incluídos no guia `docs/guides/docker.md`.
- **Imagem Docker Oficial e Suporte a Lavalink Pré-instalado (Bloco D2 / Fase D)**:
  - Criação da imagem Docker multi-stage oficial baseada em `python:3.13-slim` e `eclipse-temurin:21-jre`, executando o bot e o Lavalink 4.2.2 no mesmo contêiner sob usuário não-root dedicado (`10001:10001`), com inicializador `tini` (PID 1), código da aplicação em `/app` estritamente somente leitura e persistência de dados isolada no volume `/data`.
  - Suporte completo a Lavalink pré-instalado configurável via variáveis de ambiente: `LAVALINK_JAVA_PATH` (caminho fixo do executável Java sem disparar download de JDK), `LAVALINK_HOME` (pasta com os binários validados do Lavalink) e `LAVALINK_OFFLINE` (modo estritamente offline que apenas verifica os hashes SHA-256 dos arquivos locais e recusa a inicialização se ausentes ou divergentes).
  - Vinculação estrita do Lavalink local ao endereço de loopback (`SERVER_ADDRESS=127.0.0.1`), garantindo que o servidor de áudio não fique acessível externamente fora do contêiner.
  - Implementação da rotina de vigia do processo Java (`watch_lavalink_process` no `BotPool`): monitoramento contínuo em thread dedicada que aciona encerramento ordenado (`shutdown(1)`) caso o processo Java termine inesperadamente, delegando o reinício automático da aplicação ao supervisor de contêineres (`--restart unless-stopped`).
  - Atualização dos comandos administrativos de suporte e reinicialização do Lavalink (`restartll`, `updatelavalink`) para permitir nova tentativa e reinício controlado do subprocesso de áudio sem derrubar o bot.
  - Novo guia prático de implantação em `docs/guides/docker.md` com instruções de build, execução com `docker run`, variáveis operacionais e dimensionamento de memória.
- **Workspace Multipasta e Repositórios Irmãos (Fase A)**:
  - Adicionado layout de workspace para VS Code/Cursor em `EmpireMuse.code-workspace` integrando a raiz do projeto e repositórios irmãos em `repos/` (`EmpireMuse-LL-binaries` e `EmpireMuse-RPC-app`).
  - Configuração de regras estritas de ignorar no `.gitignore` e `.dockerignore`, cobrindo `repos/`, `worktrees/`, `.arquivo/` e `.local/`.
  - Exclusão das pastas de workspace e dados locais da medição de cobertura no `pyproject.toml` (`tool.coverage.run.omit`).
  - Documentação completa em `docs/development.md` e regras de governança e precedência de agentes registradas em `AGENTS.md`.
- **Página de Status Principal (`web_app.py`)**:
  - Redesenho completo da página inicial `/` adotando a identidade visual "Nebulosa" (paleta de cores, tipografia, logo e responsividade harmonizados com o painel web).
  - Exibição em tempo real do estado de cada bot do pool (nome, avatar, latência, total de servidores e botão de convite), link direto para o painel web quando ativo, servidor de suporte oficial e créditos à licença GPL-2.0.
  - Escape defensivo de todas as saídas de texto e erros para prevenir injeções de conteúdo; cabeçalhos de segurança HTTP configurados (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`).
- **YouTube com Cliente TV e OAuth Opcional (Trilha A2 / Fase 2)**:
  - Suporte a autenticação OAuth para contornar o bloqueio anti-bot do YouTube ("Sign in to confirm you're not a bot" e exigência de login) através do cliente `TV` (único cliente que suporta OAuth no `youtube-plugin`).
  - Nova variável de configuração `YOUTUBE_OAUTH_REFRESH_TOKEN` no `.env` (vazia por padrão), permitindo vincular uma conta Google descartável.
  - Guia dedicado em `docs/guides/youtube-oauth.md` detalhando o bloqueio anti-bot desde ago/2026, aviso mandatório de uso exclusivo de conta descartável, fluxo de obtenção do token via comando `@teubot ytoauth` ou terminal temporário do Lavalink, injeção segura pelo ambiente do subprocesso e revogação de acessos.
- **Guia do Lavalink Local**:
  - Documentação completa em `docs/guides/atualizar-lavalink.md` detalhando a stack 0.0.3 (Lavalink 4.2.2 oficial e plugins homologados), regras de integridade SHA-256 (`LAVALINK_FILE_SHA256`), regras de download com `LAVALINK_FILE_URL` vazio por padrão, checklist de release do espelho `EmpireMuse-LL-binaries`, preservação de configurações personalizadas em `application.yml`, cifra remota e clientes suportados do YouTube.
- **Painel Web Integrado (Fase 2)**:
  - Sub-aplicação web embutida sob `/painel/` no servidor HTTP Tornado (`web_app.py`), controlada por `PANEL_ENABLED` e atrelada a `RUN_RPC_SERVER=true`, com zero dependências de runtime adicionais no `requirements.txt`.
  - Autenticação OAuth2 com Discord (`panel/oauth.py`) utilizando *Authorization Code Grant*, `state` criptográfico de uso único e PKCE S256, revogando o token de acesso imediatamente após leitura do perfil e servidores (sem retenção de tokens em banco, cookies ou logs).
  - Gerenciamento de sessões em memória (`panel/sessions.py`) protegidas por cookies assinados com prefixo de segurança `__Host-` em produção HTTPS (atributos `Secure`, `HttpOnly`, `SameSite=Lax`, `Path=/`) e suporte a desenvolvimento local via `PANEL_INSECURE_COOKIES`.
  - Autorização estrita e autoritativa no servidor (`panel/authz.py`) com base no estado do bot no `BotPool`, exigindo que o usuário seja dono do servidor ou tenha permissões de Administrador ou Gerenciar Servidor.
  - Interface orientada a hipertexto com templates Tornado, trocas parciais dinâmicas via **htmx 2.0.10** (0BSD) e estilos com **Pico CSS 2.1.1** (MIT) vendorizados localmente com hashes verificados em `SHA256SUMS`, customizados pela paleta Nebulosa (`panel/static/css/nebulosa.css`), sem build Node.js em produção e com Content Security Policy (CSP) rigorosa.
  - Painel de gerenciamento de servidores com 6 categorias: Player (volume padrão, autoplay, restrito), DJ (cargos), Aparência (skins locais e globais), Links fixos (CRUD, importação/exportação), Canal de pedidos (setup assistido, tarefas assíncronas com polling e reset seguro em duas etapas) e Geral (prefixo, status de voz, remoção de convites de ouvir junto).
  - Área pessoal do usuário (`/painel/conta`): configuração de prefixo próprio, gerenciamento de favoritos com importação/exportação, remoção de integrações vinculadas, ativação/desativação de scrobble Last.fm e emissão de token de uso único para o aplicativo desktop de RPC.
  - Controle otimista de concorrência com validação de versão via hash SHA-256 (`versao`) e bloqueio assíncrono granular (`asyncio.Lock`) para evitar colisões entre painel e comandos.
  - Registro de auditoria estruturado em logs com servidor, usuário, escopo e nomes de campos modificados, sem expor segredos.
- **Módulo Compartilhado de Canal de Pedidos**:
  - `utils/music/request_channel.py`: extração e centralização da lógica de configuração (`apply_request_channel`) e redefinição (`reset_request_channel`) de canais de texto e fóruns de pedidos, compartilhada entre os comandos do bot (`modules/music_settings.py`) e o painel web.
- **Ferramentas de Teste e Cobertura**:
  - Adição do `pytest-cov==7.1.0` em `requirements-dev.txt` e configuração de medição de cobertura em `pyproject.toml` (para `panel` e `utils.music.request_channel`), com meta ≥ 80% superada (97% na entrega da v1).
  - Criação de suíte de testes com mais de 800 testes dedicados em `tests/panel/` cobrindo configurações, autenticação, autorização, sessões, regras de negócio e resiliência.
- **Documentação de Arquitetura e Guias do Painel**:
  - `docs/adr/0002-painel-web.md`: Registro de Decisão de Arquitetura para o desenvolvimento do painel integrado com Tornado e htmx.
  - `docs/guides/painel-web.md`: Guia de configuração no Discord Developer Portal, tabela de variáveis de ambiente, modos HTTPS/localhost e permissões.
- **Identidade Visual e Ativos de Marca (Fase 1.1)**:
  - `assets/brand/`: arte original da marca EmpireMuse no estilo "Nebulosa", composta por `logo.svg` (emblema vetorial para o README), `avatar.png` (ícone circular de 1024×1024 px) e `banner.png` (banner de perfil de 1500×600 px).
  - `docs/identidade-visual.md`: especificação da paleta de cores Nebulosa (`#0B0A1F`, `#3B82F6`, `#8B5CF6`, `#C026D3`, `#E11D48`), diretrizes de arte e instruções passo a passo para configuração no Discord Developer Portal.
- **Governança e Segurança do Repositório (Fase 1.1)**:
  - `.github/CODEOWNERS`: atribuição de revisão obrigatória do mantenedor (`@Or4cu1o`) para caminhos sensíveis de infraestrutura, dependências, segurança e dados.
  - Proteção de branch na `main` (bloqueio de commits diretos para todos os colaboradores, obrigatoriedade de Pull Requests, proibição de force-push e resolução prévia de discussões).
  - Ativação das ferramentas nativas de segurança do GitHub: relato privado de vulnerabilidades (*Private vulnerability reporting*), varredura de segredos com proteção de push (*secret scanning with push protection*) e alertas/atualizações de dependências via Dependabot.
  - Contato de moderação no Código de Conduta direcionado para a equipe do servidor EmpireHUB no Discord.
- **Identidade EmpireMuse (Fase 1)**:
  - `utils/branding.py`: fonte única de identidade e URLs (nome, repositório, espelhos, upstream e `asset_url`).
  - `assets/`: 51 imagens re-hospedadas (com `SHA256SUMS`); origem no upstream e serviços de terceiros, com substituição por arte própria planejada.
  - `data/lavalink_servers.ini`: lista de servidores Lavalink (origem: gist do upstream, com crédito no cabeçalho).
  - `docs/guides/`: 9 arquivos (índice e 8 guias) adaptados da wiki/gist do MuseHeart-MusicBot, com nota de origem em cada página.
  - `CREDITS.md`: créditos ao MuseHeart-MusicBot (zRitsu, GPL-2.0) e lista de recursos espelhados.
  - `tests/test_branding.py`, `pyproject.toml` (mínimo, apenas pytest) e `requirements-dev.txt`: primeiros testes automatizados, que protegem a identidade e os créditos ao upstream.
- **Lista de servidores Lavalink**: `utils/music/lavalink_server_list.py` (validação da lista baixada, com fallback para `data/lavalink_servers.ini`); testes `tests/test_lavalink_server_list.py` e `tests/test_music_url_filter.py`.
- **Governança de Agentes e Instruções Centrais**:
  - `AGENTS.md`: Fonte única de instruções, mapa de arquitetura, protocolo de comunicação no Maestri, regras de precedência e definição de pronto (DoD) para todos os agentes autônomos.
  - `CLAUDE.md`: Configuração concisa para o Claude Code importando `@AGENTS.md`, integrando o plugin Everything Claude Code (`ecc@ecc`) com comandos e subagentes recomendados.
  - Regras modulares em `.claude/rules/`: regras do projeto (`.claude/rules/empiremuse/`) cobrindo Python/disnake e segurança estrita, além de regras herdadas do ECC (`.claude/rules/ecc/`).
- **Fundação de Governança e Contribuição**:
  - `CONTRIBUTING.md`: Guia de contribuição com fluxo de branches baseadas em `main`, padronização de commits via Conventional Commits, checklist de Pull Request com validação AppSec e integração com agentes.
  - `SECURITY.md`: Política de segurança formal, escopo de proteção, canal responsável para reporte de vulnerabilidades privadas e recomendações para hospedagem segura.
  - `CODE_OF_CONDUCT.md`: Código de Conduta adotando a tradução oficial do Contributor Covenant 2.1 em português com diretrizes claras de moderação.
- **Configurações e Padronização de Repositório**:
  - `.editorconfig`: Padronização de codificação UTF-8, identação (espaços e tabs para arquivos específicos) e quebras de linha em múltiplos editores.
  - `.gitattributes`: Normalização de fins de linha (LF para Linux/macOS, preservação de CRLF para scripts `.bat` do Windows).
  - `.gitignore`: Atualizado e ampliado para ignorar artefatos de build, caches locais de banco/pickle, binários temporários do Lavalink/JDK, relatórios e arquivos de ambiente (`.env`).
  - `.dockerignore`: Proteção de build isolando a imagem Docker contra inclusão acidental de segredos (`.env`, `config.json`), bancos de dados locais (`local_database/`), `.git` e caches temporários.
- **Templates de Colaboração no GitHub**:
  - `.github/PULL_REQUEST_TEMPLATE.md`: Modelo detalhado para abertura de Pull Requests com seções de resumo, tipo de alteração, testes executados e checklist de conformidade.
  - `.github/ISSUE_TEMPLATE/bug_report.yml`: Formulário estruturado para reporte de falhas e bugs técnicos.
  - `.github/ISSUE_TEMPLATE/feature_request.yml`: Formulário estruturado para solicitação e discussão de novas funcionalidades.
  - `.github/ISSUE_TEMPLATE/security_contact.yml`: Modelo formal para solicitação de canal de contato privado para reporte de vulnerabilidades, prevenindo vazamento de dados técnicos em issues públicas.
  - `.github/ISSUE_TEMPLATE/config.yml`: Configuração desabilitando issues em branco e direcionando vulnerabilidades para a política de segurança.
- **Registros de Decisão de Arquitetura (ADR)**:
  - `docs/adr/README.md`: Índice canônico dos Registros de Decisão de Arquitetura do projeto.
  - `docs/adr/0000-template.md`: Modelo padronizado curto para documentação de decisões arquiteturais.
  - `docs/adr/0001-manter-python.md`: Registro formal da decisão de manter Python 3.13 e a biblioteca `disnake`, estabelecendo o saneamento e modernização em vez de reescrita em Node/TypeScript.
- **Documentação Técnica do Sistema**:
  - `docs/architecture.md`: Mapeamento aprofundado dos módulos, ciclo de vida do `BotPool`, fluxo de áudio com Lavalink v3/v4 e persistência.
  - `docs/development.md`: Guia passo a passo de setup com `uv`, variáveis de ambiente, execução do bot e Lavalink local.
  - `docs/known-issues.md`: Catálogo de 31 problemas conhecidos, inconsistências de dependências e débitos técnicos para a fase de saneamento.
- **Padrão de Git Worktrees e Isolamento de Branches (Task B-01 / Fase B)**:
  - Documentação formal em `docs/development.md` (seção 9) e em `AGENTS.md` (seções 4 e 5) estabelecendo o padrão obrigatório de Git Worktrees para trabalho paralelo de agentes autônomos e desenvolvedores.
  - Fixação da árvore de trabalho principal permanentemente na branch `main` (proibindo trocas de branch no repositório raiz) e isolamento compulsório de branches (`feat/*`, `fix/*`, `refactor/*`) sob `worktrees/` com ciclo de vida e comandos de limpeza pós-merge (`git worktree remove`, `git branch -d` e `git worktree prune`).
- **Padronização de Código, Linting e CI Mínima (Bloco C1 / Saneamento)**:
  - Configuração do linter e formatador **Ruff** em `pyproject.toml` (target Python 3.13, limite de 120 colunas, conjunto conservador de regras `E4`, `E7`, `E9` e `F`) e inclusão no `requirements-dev.txt`.
  - Esteira de integração contínua (CI) mínima no GitHub Actions (`.github/workflows/ci.yml`), executando checagem de lint (`ruff check .`), conferência de formatação (`ruff format --check .`), compilação de bytecode (`compileall`) e suíte de testes (`pytest`) em pushes e Pull Requests para a branch `main`.
  - Criação do arquivo `.git-blame-ignore-revs` contendo o hash do commit de formatação em massa (`fc4b7f8f034071ccb08803c153511afbe5a2c9e9`), preservando o histórico de autoria original nas anotações de blame do Git.
  - Revisão e alinhamento dos arquivos `.editorconfig` e `.gitignore` para padronização de formatação e exclusão consistente de pastas locais, worktrees e repositórios satélites.
- **Testes de Caracterização Comportamental (Bloco C2 / Saneamento)**:
  - Adição de testes de caracterização comportamental em `tests/test_residuos_c2.py` assegurando a integridade da API pública do WaveLink, resolução de instâncias no listenalong e isolamento contra dependências expurgadas.
- **Testes de Caracterização de Mensagens e Branding (Bloco C3 / Task C-15)**:
  - Adição de teste automatizado em `tests/test_branding.py` garantindo a ausência de referências legadas à Repl.it na mensagem de token do bot.
- **Estruturação do Pacote Canônico e Resolução de Caminhos (Bloco C4 / Saneamento)**:
  - Criação do pacote canônico `empiremuse/` com ponto de entrada `empiremuse.__main__` (`python -m empiremuse`), mantendo `main.py` e `app.py` na raiz como atalhos diretos.
  - Adição do módulo `empiremuse.paths` com distinção explícita entre `PROJECT_DIR` (raiz do repositório para estáticos `data/` e `assets/`), `PACKAGE_DIR` (pacote Python para código e `templates/status.html`) e `RUNTIME_DIR` (diretório de execução configurável via variável de ambiente `EMPIREMUSE_HOME`).
  - Implementação de guardas defensivas de cache no `BotPool.load_cache` com captura explícita de `(ModuleNotFoundError, AttributeError, pickle.UnpicklingError, EOFError)`, descartando caches corrompidos ou com referências a classes órfãs via logging defensivo sem interromper a inicialização do bot.
  - Testes automatizados estruturais e de caracterização em `tests/test_caminhos_c22.py` cobrindo roteamento de caminhos, diretório de trabalho do subprocesso e guardas de cache.

### Alterado
- **Atualização e Homologação na Discloud (D-27)**: configuração testada e homologada em ambiente real da Discloud (plano Gold 1 GB: 335 MB parado, 383 MB tocando, Lavalink local v4 ok); adição de `APT=tools` para suporte a dependências git, documentação do Python 3.15 em `VERSION=latest`, preservação mandatória de `assets/` para runtime (`branding.asset_url`), restrição de `AUTORESTART` documentada para planos Platinum+ e orientação sobre YouTube OAuth em IPs de datacenter.
- **Atualização do Egg do Pterodactyl (D-25)**: egg validado pela especificação oficial PTDL_v2 com imagem `:2` recomendada (série maior 2.x), novas variáveis (`ENABLE_JISHAKU`, `PORT`, `DEFAULT_IDLING_SKIN`, `MAX_USER_INTEGRATIONS`, `USE_YTM_TRACKINFO_SCROBBLE`, `GUILDS_INTENT`, `MEMBERS_INTENT`), publicação da tag de série maior `:2` no workflow de release e guias alinhados.
- **Divisão dos métodos longos do player (KI-29b, PR 3, fecha a KI-29b)**: `LavalinkPlayer.invoke_np` (390 linhas), `get_autoqueue_tracks` (371) e `_process_next` (336) passam a orquestrar etapas (`_np_*`, `_aq_*`, `_pn_*`) em `empiremuse/utils/music/models/` (`np_steps.py`, `autoqueue_steps.py`, `playback_steps.py`), com o estado compartilhado em `step_state.py`. Só reorganização: mesmas mensagens, `custom_id`, ordem de efeitos e tratamento de erro; os três métodos ficam com 52, 60 e 57 linhas. A KI-29b passa a [Resolvido] em `docs/known-issues.md`.
- **Divisão de `queue_group.py`, `song_requests.py` e `player_controller.py` (KI-29b, PR 2)**: `/queue clear` (261 linhas), `/queue move` (276), `Music.song_requests` (309), `Music.parse_song_request` (194) e `Music.player_controller` (776) passam a orquestrar etapas (`_qc_*`, `_qm_*`, `_sr_*`, `_pr_*`, `_pc_*`) em `queue_clear_steps.py`, `queue_move_steps.py`, `song_request_steps.py`, `controller_embed.py` e `controller_buttons.py`, com o estado compartilhado em `queue_state.py`, `song_request_state.py` e `controller_state.py`. Só reorganização: mesmas mensagens, `custom_id`, opções e ordem de efeitos. Os três arquivos ficam abaixo de 800 linhas (649, 546 e 207), nenhum comando passa de 150 e os avisos de exceção saíram.
- **Divisão do comando `/play` (KI-29b, PR 1)**: `Music.play` (1.588 linhas) passa a orquestrar etapas `_play_*` em `empiremuse/music_cog/` (`play_command.py`, `play_menus.py`, `play_resolve.py`, `play_enqueue.py`) com o estado compartilhado em `play_state.py` (`PlayState`). Só reorganização: mesmas mensagens, `custom_id`, opções e ordem de efeitos. `play_command.py` cai de 1.710 para 560 linhas e deixa de ter o aviso de exceção; foi removida a string solta com código antigo comentado.
- **Documentação (KI-32, KI-35)**: reescrita dos passos de credenciais do Spotify em texto autossuficiente sem imagens externas (`docs/guides/spotify-keys.md`) e atualização do backlog técnico (`docs/known-issues.md`).
- **Saneamento da Suíte de Testes e Otimização do CI (Fase T, PRs #65, #67–#71)**:
  - Redução da suíte de testes de 8.422 para 2.190 testes por eliminação de duplicações e testes de caracterização mecânicos, mantendo o piso de cobertura de 56% (PRs #67 a #69).
  - Otimização da esteira de CI (`.github/workflows/ci.yml`), reduzindo o tempo de cerca de 6 min 23 s para 1 min 42 s: medição de durações (`--durations=30`), cancelamento de rodadas antigas de PR, passo rápido de smoke antes da suíte, pytest pulado em PR sem código e `mypy` restrito ao gatilho manual `workflow_dispatch` (PRs #65, #70).
  - Guarda de cobertura para áreas críticas (painel, RPC/web, regras, config, banco, serialização e leitor legado) exigindo ≥ 90% no CI.
  - Workflow de release (`.github/workflows/release.yml`) simplificado, eliminando a reexecução da suíte e reaproveitando a verificação do CI para o mesmo commit da tag (PR #70).
- **Política de Testes Enxuta e Governança de Regras (Fase T / T0)**:
  - Novas regras `.claude/rules/empiremuse/testing.md` (o que merece teste, o que é proibido, TDD só para bug e regra pura, piso global de 56% e ≥ 90% nas áreas críticas, validação no CI) e `.claude/rules/empiremuse/governanca-de-regras.md` (toda regra cita problema concreto, custo e data de revisão). Motivo: suíte de 8.422 testes e CI de 6–7 min para um bot comunitário.
  - Trechos de testes de `AGENTS.md`, `CLAUDE.md`, `docs/development.md`, `.github/CONTRIBUTING.md`, `.github/PULL_REQUEST_TEMPLATE.md` e da seção "Testes" de `python-disnake.md` alinhados à nova política (pronto = CI verde).
- **Divisão Modular de Arquivos Críticos em Pacotes e Mixins (KI-29, PRs #42, #44, #47, #49, #50, #51, #55, #57–#60, #62, #63)**:
  - **Decomposição estrutural sem alteração comportamental**: os três maiores arquivos legados foram desmembrados em módulos temáticos coesos preservando 100% da API pública e contratos funcionais:
    - `empiremuse/utils/music/interactions/` (PRs #44, #47, #49): `interactions.py` transformado em pacote com reexportação em `__init__.py` e submódulos dedicados (`common.py`, `view_modal.py`, `player_views.py`, `stage_title.py`, `favorites_texts.py`, `fav_modals.py`, `fav_menu.py` e `skin_editor.py`).
    - `empiremuse/utils/music/models/` (PRs #51, #55, #57): `models.py` transformado em pacote com reexportação em `__init__.py`, isolando auxiliares (`helpers.py`), faixas (`tracks.py`) e o modelo central `LavalinkPlayer` em `player.py` composto por mixins especializados (`player_filters.py`, `player_state.py`, `player_message.py`, `player_voice.py`, `player_events.py`, `player_autoqueue.py` e `player_playback.py`).
    - `empiremuse/music_cog/` (PRs #58, #59, #60, #62): a cog principal `cogs/music.py` teve sua lógica distribuída em 18 mixins temáticos sob `empiremuse/music_cog/` (mantidos fora de `cogs/` para evitar carregamento automático duplo pelo `load_modules`), com purga de `sys.modules` na carga para garantir isolamento estrito de cooldowns e concorrência por bot, compartilhamento de referências via `shared.py` e ordem de herança inversa à original para preservação exata da ordem dos comandos no Discord.
  - **Rede de guardas e testes de equivalência (PRs #42, #50)**: criação de suítes de validação estática de AST e testes de caracterização (`test_api_publica_e_custom_ids.py`, `test_snapshot_comandos_music.py`, `test_carga_dos_cogs.py`, `test_monkeypatch_em_reexportacao.py` e `test_guardas_complementares.py` com listas douradas em `tests/repo/golden/`), verificando ausência de ciclos de importação, preservação de `custom_id` literais, integridade de árvores sintáticas contra mutação e estabilidade de decoradores.
  - **Abertura do débito técnico residual KI-29b (PR #63)**: resolução formal do item KI-29 na documentação técnica (`docs/architecture.md`, `AGENTS.md` e `docs/known-issues.md`) e catálogo do débito **KI-29b**, mapeando os seis submódulos ainda com mais de 800 linhas (`play_command.py`, `queue_group.py`, `skin_editor.py`, `song_requests.py`, `player_controller.py`, `fav_menu.py`) e métodos complexos para saneamento futuro.
- **Divisão de `skin_editor.py` e `fav_menu.py` por responsabilidade (KI-29b, parte de interface)**:
  - `SkinEditorMenu` (938 linhas) passou a compor mixins em módulos irmãos de `empiremuse/utils/music/interactions/`: `skin_editor_components.py` (montagem dos componentes), `skin_editor_modals.py` (callbacks que abrem modais), `skin_editor_submit.py` (aplicação do que os modais enviam), `skin_editor_persist.py` (carregar, salvar e excluir skins), `skin_editor_preview.py` (pré-visualização) e `skin_editor_data.py` (`base_skin` e textos de recusa); `skin_editor.py` ficou com 184 linhas (antes 1.064).
  - `FavMenuView` perdeu `update_components` (196 linhas) e `build_txt` (135 linhas) para os mixins `fav_menu_components.py` e `fav_menu_text.py`; `fav_menu.py` ficou com 478 linhas (antes 804), e ambos os arquivos perderam o aviso de exceção do topo.
  - Refatoração sem mudança de comportamento: mesmas mensagens, `custom_id`s, ordem de efeitos e reexportações do `__init__.py`; nenhum import externo muda.
- **Migração da Organização GitHub para EmpireCommunity (PR #46)**:
  - Substituição da organização anterior `DiscordEmpireHub` pela organização definitiva `EmpireCommunity` (sem hífen) em todos os identificadores, arquivos de configuração, manifestos de deploy (`discloud.config`, `deploy/pterodactyl/egg-empiremuse.json`), Dockerfile, `.github/`, templates do painel web, documentação técnica e testes.
  - Preservação da compatibilidade retroativa: URLs anteriores de releases de binários do `EmpireMuse-LL-binaries` sob `DiscordEmpireHub` continuam registradas e aceitas no conjunto de URLs oficiais ao lado das novas URLs da `EmpireCommunity`.
- **Lockfiles Universais com Corte de Data e Sincronia na CI (PR #43, PR #46)**:
  - Lockfiles `requirements-lock.txt` e `requirements-dev-lock.txt` compilados com `--universal` via `uv==0.13.1`, preservando marcadores de ambiente como `uvloop; sys_platform != 'win32'` e viabilizando instalação nativa tanto em ambientes Linux quanto Windows.
  - Adoção de corte temporal de segurança (`--exclude-newer 2026-10-16T00:00:00Z`) contra riscos de supply chain e novo passo de verificação de integridade e sincronia na esteira de CI (`git diff --exit-code`).
  - Isenções pontuais com timestamps fixos no passado para evitar quebras por releases futuros: `yt-dlp` (2026.10.21, adaptação contínua contra anti-bot do YouTube), `certifi` (2026.10.23, PYSEC-2026-4320), `brotli` (1.2.1, PYSEC-2026-4322 e PYSEC-2026-4323) e `brotlicffi` (1.2.1.0).
- **Piso de Cobertura de Código e Validação na CI (KI-27, PRs #45, #48, #52)**:
  - Expansão da suíte com 747 testes novos de caracterização cobrindo módulos críticos (`utils/music/checks.py`, `track_encoder`, `errors.parse_error`, `utils/db.py`, `utils/others.py`, `check_pool_bots`, contrato das 15 skins e `wavelink`), elevando a cobertura geral de 48,5% para 56,95%.
  - Configuração do piso obrigatório `fail_under = 56` e escopo `source = ["empiremuse"]` no `pyproject.toml`, com medição ativa e bloqueante de cobertura integrada na esteira do GitHub Actions via `pytest-cov`.
  - Implementação de calibração dinâmica de tetos de tempo (`fator_de_lentidao()` e `teto_de_tempo()` em `tests/support/leitor_legado.py`), ajustando limites relativos sob tracing de cobertura para eliminar falsos positivos em testes do leitor legado.
- **Docker Compose de Produção e Porta Padrão 6000**:
  - `docker-compose.yml`: Atualizado para ambiente de produção utilizando imagem oficial do Docker Hub (`or4cu1o/empiremuse:latest`, recomendando fixar versão em prod), sem build local, `pull_policy: missing`, limites de memória (`1024m` sem swap), `pids_limit: 256`, `stop_grace_period: 30s` e rotação de logs estruturados (`json-file` 10 MB × 3) para bot e mongo.
  - Porta padrão do bot atualizada para `6000` (anteriormente `80` no carregador e `8080` no Dockerfile), vinculando a publicação por padrão estritamente ao loopback (`127.0.0.1:6000`) para integração com proxy reverso. Documentação e testes correspondentes atualizados.
- **Adoção gradual do mypy na integração contínua (PR #40)**: baseline gradual de tipagem estática no `pyproject.toml` (legado em `ignore_errors` e checagem ativa estrita em `empiremuse.rules.*`), executado na CI como etapa de verificação não bloqueante.
- **Healthcheck adaptativo do contêiner Docker (PR #40)**: o healthcheck no `Dockerfile` passa a testar a resposta HTTP apenas quando `RUN_RPC_SERVER=true` estiver configurado, sucedendo normalmente sem falhas quando o servidor web estiver desativado (padrão desde o PR #35).
- **Servidor RPC e painel desligados por padrão (PR #35)**: `RUN_RPC_SERVER` passa a ser `false` por padrão. **Mudança de comportamento**: quem utiliza o painel web ou aplicativo desktop de RPC precisa definir explicitamente `RUN_RPC_SERVER=true` no `.env`.
- **Rotação de logs em arquivo e carregamento sob demanda do painel (PR #36)**: o arquivo `.logs/disnake.log` passa a ser gravado em modo append com rotação automática via `RotatingFileHandler` (5 MB × 3 arquivos), preservando códigos `ERR-XXXXXX` entre reinicializações; o pacote `empiremuse.panel` passa a ser importado somente ao subir o servidor web, evitando carregar módulos do painel em importações utilitárias.
- **Eliminação de except nu e ativação da regra E722 no linter (PR #38, PR #39, KI-28)**: 335 ocorrências de `except:` nu foram substituídas por `except Exception:` ou tipos específicos em arquivos críticos e comuns, impedindo que `KeyboardInterrupt`, `SystemExit` e o cancelamento de tasks sejam engolidos; o linter `ruff` passa a acusar `except` nu como erro via regra `E722`.
- **Testes organizados por domínio (Fase 3 / F3-7)**: `tests/` ganhou 13 subpastas por domínio (`audio/`, `brand/`, `cogs/`, `config/`, `deploy/`, `persistence/`, `pool/`, `repo/`, `rules/`, `runtime/`, `serialization/`, `web/` e `support/`), ao lado de `panel/`, e os nomes de arquivo perderam o prefixo de fase. A raiz do projeto nos testes é calculada só em `tests/support/raiz.py`.
- **Descrição dos links do servidor até 100 caracteres**: `GUILD_LINK_DESCRIPTION_MAX` sobe de 50 para 100 (`empiremuse/rules/limits.py`), o limite que o Discord aceita na descrição de `SelectOption`, onde o texto aparece. Vale para o modal do bot (`guild_fav_description`), a importação, o painel web (campo, mensagem e validação) e os textos de erro.
- **Menu de links do servidor na ordem de gravação**: o menu "Músicas/Playlists do servidor" do player ocioso (`send_idle_embed` em `empiremuse/utils/others.py`) deixou de ordenar os links por ordem alfabética e passou a listá-los na ordem em que foram gravados.
- **Organização da Raiz e Pasta de Execução Local `.runtime/` (Fase 3 / F3-7)**:
  - Diretório de execução local opcional `.runtime/` na raiz do projeto: quando existente, passa a concentrar dados em tempo de execução, caches, logs, binários do Lavalink/JDK e arquivos de configuração (`.env` e `config.json`), mantendo a precedência de `EMPIREMUSE_HOME` quando definido e preservando o comportamento anterior (diretório atual) caso `.runtime/` não exista.
  - Reorganização de arquivos da raiz: transferência dos documentos de governança comunitária para `.github/` (`.github/CODE_OF_CONDUCT.md`, `.github/CONTRIBUTING.md` e `.github/SECURITY.md`) e do modelo de nós de áudio para `deploy/lavalink.ini.example`, com atualização das referências na documentação.
- **Migração de Serialização para JSON e Armazenamento Seguro (Fase 3 / F3-6b)**:
  - **Sessões, filas, skins e caches em JSON**: Todos os formatos de persistência local e remota migram da serialização binária para JSON delimitado e auditável, assegurando integridade e isolamento estrutural.
  - **Novas pastas e coleções**: Criação dos diretórios locais em disco `local_database/saved_queues_json/users/<id do usuário>.json` e `local_database/player_sessions_json/<id do bot>/<id do servidor>.json` (com a respectiva cópia `.json.bak`), ambos com permissão restrita `0600` e escrita atômica (`write_private_atomic`), além da nova coleção `player_sessions_json` no MongoDB.
  - **Migração automática (removida na etapa 7, ver "Removido")**: nas versões que a continham, ao inicializar o bot converteu automaticamente filas salvas de usuários (`saved_queues_v1/users/*.pkl` para `saved_queues_json/users/*.json` via `migrate_saved_queues` em `empiremuse/utils/music/saved_queue.py`), sessões ativas de players (no disco e MongoDB via `sessions_dir`, `migrate_disk`, `migrate_mongo` e `NEW_COLLECTION` em `empiremuse/utils/music/session_store.py`) e skins personalizadas nos documentos de servidor (`load_custom_skins` em `empiremuse/utils/music/skin_store.py`).
  - **Descarte de caches antigos na primeira inicialização**: Caches legados em formato binário (`playlist_cache.pkl`, `partial_track_cache.pkl`, `.lyric_cache_data` e `.lastfm_cache`) são descartados com segurança na inicialização (`discard_legacy_cache` em `empiremuse/utils/music/legacy_reader.py`), sem tentar ler seu conteúdo e recomeçando vazios em JSON via `save_json_cache` e `load_json_cache` em `empiremuse/utils/music/json_cache.py`.
  - **Preservação de dados ilegíveis ou divergentes**: Filas salvas, sessões ou skins personalizadas ilegíveis ou que não correspondam ao esquema são ignoradas e mantidas intactas em seus arquivos e coleções de origem, emitindo aviso nos logs com identificador e código de erro, sem derrubar a subida do bot ou interromper a reprodução.
  - **Janela de retenção de 48 horas para falhas de migração**: Arquivos legados de sessão (`.pkl`) que falharem na migração permanecem retidos no disco por 48 horas a partir da sua data de modificação, viabilizando diagnóstico operacional antes de serem descartados; falhas transitórias de I/O nunca removem o arquivo. No MongoDB, documentos com falha recebem registro temporal e permanecem retidos pela janela de 48 horas antes da remoção.
  - **Ajuste automático de limites em skins legadas**: Skins personalizadas antigas gravadas com mais de 25 entradas de fila têm o valor ajustado para o teto de 25 entradas durante a migração, garantindo que continuem disponíveis.
  - **Retomada estrita de sessões**: A retomada de players (`resume_player` em `empiremuse/cogs/player_resume.py`) só utiliza canais pertencentes ao servidor da própria sessão (canais de outro servidor são ignorados) e não grava nem restaura `voice_state` ou `extra_info`.
  - **Leitor legado transitório**: a migração leu o formato antigo por um leitor restrito, com lista fechada de tipos e limites de tamanho e custo; ele foi removido (ver "Removido").
- **Regras Únicas para Comandos e Painel (Fase 3 / F3-5b, parte 2)**:
  - Os modais de adicionar/editar favorito, link fixo e integração passam a exigir apenas a URL pura (aceita `<url>`, mas recusa texto ao redor, credenciais e caracteres de formatação/marcação como `[`, `]`, `<`, `>`, `)` e `\`).
  - O painel web passa a recusar URLs contendo texto extra ou prefixos residuais em vez de cortá-los silenciosamente.
  - Nomes de favoritos pessoais têm limite máximo de 25 caracteres e a verificação não diferencia maiúsculas de minúsculas (ex.: "Rock" e "rock" são considerados o mesmo favorito, sobrescrevendo a entrada sem ocupar nova vaga).
  - O prefixo do servidor, pessoal e do comando de dono exige de 1 a 5 caracteres sem espaços internos nem caracteres de controle; no painel web, enviar um prefixo apenas com espaços redefine a configuração para o padrão.
  - O comando `/add_dj_role` passa a validar o limite máximo de 25 cargos de DJ por servidor, recusando a tentativa de adicionar o 26º cargo.
  - O botão de favoritar faixas no player agora respeita o limite configurado (`MAX_USER_FAVS`), recusa links com caracteres fora do padrão e informa mensagens claras de erro.
  - Descrições de links fixos do servidor passam a ser aceitas vazias ou com tamanho entre 3 e 50 caracteres (descrições existentes de 1 a 2 caracteres são mantidas, mas novos cadastros ou reimportações exigem o intervalo válido).
  - Integrações passam a aceitar URLs de até 200 caracteres e são sempre persistidas estruturadas como objeto (`{"url": ...}` ou `{"url": ..., "avatar": ...}`).
  - A adição de integrações aplica um tempo de espera (cooldown) de 15 segundos por membro antes de efetuar consultas a serviços externos (Spotify, Deezer ou YouTube).
- **Regras de Negócio Compartilhadas (Fase 3 / F3-5b, parte 1)**:
  - Criação do pacote `empiremuse/rules/` centralizando constantes de limites (`limits`), funções de texto (`text`), validações de URLs (`urls`), cálculo de cota (`quota`) e configurações permitidas (`settings`).
  - O pacote utiliza exclusivamente a biblioteca padrão do Python, sem dependências de frameworks (`disnake`, `tornado`, `motor`) nem de outros módulos da aplicação.
  - Tanto o bot (`empiremuse/cogs/`, `empiremuse/utils/music/interactions.py`, `empiremuse/utils/music/converters.py`) quanto o painel web (`empiremuse/panel/services/`) passam a importar diretamente de `empiremuse/rules/`.
  - Estabelecida a regra de isolamento de dependências: módulos do bot (`utils` e `cogs`) não importam `empiremuse.panel`, assegurado por teste estático de arquitetura (`tests/test_f3_5b_arquitetura.py`).
  - O painel mantém reexportações transitórias dos nomes legados e não há nenhuma alteração de comportamento, limites ou mensagens nesta etapa (refatoração pura).
- **Regras de Nome e Substituição nos Importadores (Fase 3 / F3-5a)**:
  - O limite máximo para nomes de favoritos na importação de arquivo passa a ser de 25 caracteres (alinhado aos limites do modal e do painel web).
  - Reimportar um nome já existente substitui a entrada anterior sem consumir nova vaga na cota, com comparação sem diferenciação entre maiúsculas e minúsculas.
- **Atualização de Documentação e Referências por Símbolo (Fase 3 / F3-0)**:
  - As regras de desenvolvimento (`.claude/rules/empiremuse/python-disnake.md`) e o catálogo de problemas conhecidos (`docs/known-issues.md`) passam a apontar referências de código por símbolos canônicos (nomes de classes, funções e métodos) em vez de números fixos de linha, evitando desatualização conforme o código evolui.
  - Remoção da variável residual e não utilizada `PARTIALTRACK_FIRST` do arquivo `.example.env` e dos testes estáticos.
- **Entrada em Diretório de Dados e Resolução de Porta de Hospedagem (Bloco D5 / Tarefa D-23)**:
  - O bot passa a mudar o diretório de trabalho (`os.chdir`) para `EMPIREMUSE_HOME` ao iniciar (`enter_runtime_dir` em `empiremuse/__main__.py`), garantindo persistência e permissões adequadas em contêineres criados sem `WorkingDir` (como no Pterodactyl Wings), com mensagens de erro claras em caso de diretório inexistente ou inválido.
  - O carregador de configurações (`config_loader.resolve_port`) passa a utilizar a porta definida em `SERVER_PORT` quando a variável `PORT` não estiver definida, atendendo à alocação primária de portas do Pterodactyl para o servidor HTTP Tornado e o WebSocket do RPC.
- **Modernização da CI para Node 24 e Fixação de Versão do uv (Bloco D4 / Fase D)**:
  - Atualização das GitHub Actions na esteira de integração contínua (`.github/workflows/ci.yml`) para versões baseadas em Node 24 (`actions/checkout@v7.0.1` e `actions/setup-python@v7.0.0`).
  - Fixação determinística da versão do gerenciador de pacotes `uv` (`uv==0.13.1`), prevenindo quebras inesperadas por atualizações automáticas upstream.
- **Otimização de Inicialização do Lavalink sem Consulta Externa (Bloco D2 / Tarefa D-09)**:
  - O Lavalink local deixa de consultar o repositório remoto do Maven (`maven.lavalink.dev`) a cada partida: geração automática de arquivo de override (`plugins-override.yml` em `RUNTIME_DIR/.lavalink/`) passado via `-Dspring.config.additional-location` antes do jar, operando de forma imediata e compatível com ambientes offline e contêineres a partir dos plugins locais já verificados por SHA-256.
- **Encerramento Ordenado do Pool de Bots (Bloco D1 / Tarefa D-02)**:
  - Implementação do método `shutdown()` em `BotPool` (`empiremuse/utils/client.py`), realizando o encerramento gracioso e ordenado de todos os bots conectados, fechamento de sessões do Lavalink e registro do código de saída do processo, com captura de falhas individuais via logging defensivo sem interromper o loop de eventos.
  - Substituição de chamadas duras de término de processo (`kill 1` e `sys.exit`) por encerramento controlado e cooperativo.
- **Roteamento Seguro de Dados de Execução e Migração para Pacote empiremuse (Bloco C4 / Saneamento)**:
  - Migração de todos os módulos, cogs, templates e utilitários para o pacote canônico `empiremuse/` (`empiremuse.cogs`, `empiremuse.utils`, `empiremuse.wavelink`, `empiremuse.panel`).
  - Roteamento seguro de bancos de dados locais (`LocalDatabase` em `local_database/`), listas de servidores (`lavalink.ini`, `auto_lavalink.ini`), logs (`.logs/disnake.log`) e sincronização de comandos de barra (`.app_commands_sync_data/`) respeitando `RUNTIME_DIR` / `EMPIREMUSE_HOME`.
  - Passagem explícita de `cwd=RUNTIME_DIR` no `subprocess.Popen` do Lavalink local (`empiremuse/utils/music/local_lavalink.py`), garantindo que binários, plugins e arquivos temporários permaneçam confinados ao diretório de runtime configurado.
  - Atualização do script de teste local `.local/run-painel-local.py` para invocar o bot via `python -m empiremuse`.
- **Alinhamento e Coerência de Documentação Técnica (Bloco C3 / Task C-17)**:
  - `CONTRIBUTING.md`: checklist de Pull Requests atualizado para refletir os comandos reais e ativos da suíte `pytest`, checagem de lint e formatação com `ruff` e compilação de bytecode com `compileall`.
  - `AGENTS.md` e `docs/architecture.md`: inventários e tabelas alinhados aos 4 guias técnicos oficiais mantidos em `docs/guides/` (`atualizar-lavalink.md`, `youtube-oauth.md`, `painel-web.md` e `spotify-keys.md`).
  - `docs/architecture.md`: seção 11 (Implantação) atualizada registrando o expurgo dos tutoriais legados de hospedagem de terceiros no Bloco C3 e o mapeamento dos artefatos de deploy para a Fase D.
- **Neutralização da Mensagem de Ausência de Token (Bloco C3 / Task C-16)**:
  - Substituição da mensagem legada com menções à Repl.it por texto neutro e direto em `utils/client.py`, indicando a configuração da variável `TOKEN` (ou `TOKEN_BOT_*`) no `.env`.
- **Reestruturação do README com Escopo Oficial EmpireHub (Bloco C3 / Task C-13)**:
  - Redesenho completo do `README.md` apresentando o bot oficial da comunidade EmpireHUB, recursos centrais, visão geral de arquitetura e diretrizes de desenvolvimento/contribuição, removendo tutoriais legados de hospedagem de terceiros e preservando créditos GPL-2.0 a zRitsu e ao MuseHeart-MusicBot.
- **Tipagem de Re-exports no WaveLink (Bloco C2 / PEP 484)**:
  - Re-exports explícitos em `wavelink/__init__.py` utilizando aliases redundantes (`Client as Client`, `Node as Node`, `WebSocket as WebSocket`) em conformidade com a PEP 484, assegurando reconhecimento estático por linters e IDEs sem gerar avisos de import não utilizado (`F401`).
- **Formatação de Código em Massa com Ruff (Bloco C1)**:
  - Aplicação de formatação automatizada via `ruff format` em toda a base de código Python (`main.py`, `app.py`, `config_loader.py`, `web_app.py`, `modules/`, `utils/`, `wavelink/` e `tests/`), padronizando estilo, indentação e limite de 120 colunas sem alterações semânticas de comportamento.
- **Atualização da Stack de Áudio e Lavalink (Fase 2 / Release 0.0.3)**:
  - Servidor de áudio atualizado para o **Lavalink 4.2.2 oficial** (substituindo builds SNAPSHOT de desenvolvimento), com suporte a Java 17+ e protocolo de voz **DAVE (E2EE)**.
  - Artefatos e plugins espelhados na release `0.0.3` do repositório [DiscordEmpireHub/EmpireMuse-LL-binaries](https://github.com/DiscordEmpireHub/EmpireMuse-LL-binaries) (`youtube-plugin` snapshot `2be8e542`, `LavaSrc 4.8.3` e `lyrics 2.6.1`), baixados diretamente para `plugins/` com verificação de SHA-256 e dispensando requisições dinâmicas ao Maven em tempo de execução.
  - `application.yml` oficial atualizado para a release 0.0.3: inclui o cliente `TV` (único cliente com suporte a OAuth, necessário para contornar o bloqueio anti-bot do YouTube), mantém OAuth desligado por padrão e define o log de `dev.lavalink.youtube.http.YoutubeOauth2Handler` em `WARN` para evitar exposição de tokens nos logs.
  - Configuração de download do jar (`LAVALINK_FILE_URL`): valor vazio por padrão no `.example.env`, representando o espelho oficial correspondente à versão do código. Endereços próprios passam a exigir obrigatoriamente protocolo HTTPS (`https://`) e a definição de `LAVALINK_FILE_SHA256`.
  - Isolamento de credenciais e exportação segura: `YOUTUBE_OAUTH_REFRESH_TOKEN` é entregue ao Lavalink local apenas via variáveis de ambiente do subprocesso Java (`Popen`), sem gravação em arquivo, linha de comando ou logs; o comando de suporte `exportsource` mascara compulsoriamente a chave nos arquivos `.zip` exportados.
  - Preservação de configurações personalizadas: arquivos `application.yml` alterados pelo usuário são mantidos intactos sem sobrescrita, emitindo aviso explicativo no log (substituindo apenas versões oficiais conhecidas como 0.0.1 e 0.0.2).
  - Otimização da fonte YouTube: fluxo OAuth desativado por padrão (eliminando erros HTTP 400 em ciclos de polling contínuo e evitando riscos a contas Google); adoção de clientes recomendados (`MUSIC`, `TV`, `ANDROID_VR`, `WEB`, `WEBEMBEDDED`, `TVHTML5_SIMPLY`) e integração com serviço de cifra remota (`remoteCipher`).
  - Provedores de busca padrão: reordenação de `SEARCH_PROVIDERS` para `"ytsearch ytmsearch scsearch"` (priorizando YouTube e YouTube Music); o provedor `bcsearch` deixa de ser acrescentado compulsoriamente pelo bot.
  - Limitação documentada do SoundCloud: registrada falha de formato em streams HLS no lavaplayer upstream (`Did not detect any supported formats`), sem correção disponível no momento.
- **Canal de Pedidos no Painel Web (`panel/`)**: mensagem de validação orientada à interface web quando o bot não possui permissão de "Gerenciar permissões" (ou Administrador) no canal ("O EmpireMuse precisa da permissão Gerenciar permissões neste canal (ou de Administrador). Conceda a permissão ao cargo do bot ou escolha Criar um canal novo."), eliminando instruções de comandos de chat.
- **Servidor Web e Limite de Corpo**: `web_app.py` integra o roteador `make_router` para encaminhar requisições a `/painel/` mantendo `/` e `/ws` inalterados; define limite global de corpo de requisições de 64 KiB (`max_body_size = 65536`) no servidor HTTP Tornado; implementa encerramento gracioso de tarefas pendentes (`_shutdown_panel`).
- **Refatoração dos Comandos de Configuração**: `modules/music_settings.py` refatorado para delegar operações de configuração e redefinição de canal de pedidos ao módulo compartilhado `utils/music/request_channel.py`.
- **Servidor de Suporte e Comunidade**: inclusão do convite oficial permanente para o servidor [Discord EmpireHUB](https://discord.gg/KgtyNg9U6H) no `README.md`, `CODE_OF_CONDUCT.md`, `.github/ISSUE_TEMPLATE/config.yml` e na constante `SUPPORT_SERVER_URL` de `utils/branding.py`.
- **Configuração de Cores dos Embeds**: definição da cor padrão dos embeds para o violeta da paleta Nebulosa (`8B5CF6`); implementação de `parse_embed_color` em `config_loader.py` com suporte flexível a valores com ou sem `#` e fallback seguro para `'none'`.
- **Política de Segurança**: link direto para criação de advisories privados adicionado ao `SECURITY.md` e ao `.github/ISSUE_TEMPLATE/config.yml`.
- **Orientações para Instâncias Próprias**: documentado aviso em `.example.env`, `docs/development.md` e `docs/identidade-visual.md` para ajustar `SUPPORT_SERVER` (para o convite próprio ou vazio) e utilizar `EMBED_COLOR=none` para restaurar a cor do cargo do bot.
- **Identidade EmpireMuse no bot**: nome e links do projeto passam a vir de `utils/branding.py`; o `/about` aponta para o repositório do EmpireMuse e mantém a linha de crédito ao MuseHeart-MusicBot (zRitsu); o aviso de licença (GPL-2.0) e os links do app de RPC foram atualizados.
- **Atualização do código**: `SOURCE_REPO` e os scripts de atualização (`source_update.sh`, `source_quick_update.sh`) apontam para `DiscordEmpireHub/EmpireMuse`.
- **Lavalink**: `Lavalink.jar` e `application.yml` passam a ser baixados do espelho `DiscordEmpireHub/LL-binaries` (release `0.0.1`); a lista de servidores padrão é `data/lavalink_servers.ini`.
- **Documentação**: `README.md` reescrito para o EmpireMuse (imagens em `assets/`, guias em `docs/guides/`, créditos preservados); `docs/architecture.md`, `docs/development.md` e `AGENTS.md` atualizados (mapa do repositório, testes com pytest, roster e protocolo com o orquestrador `MAESTRO`).
- **Lista de servidores Lavalink**: `data/lavalink_servers.ini` revisada (1 servidor removido).
- **README e guias**: botões de deploy em 1 clique desativados até a fase de deploy.

### Removido
- **Leitor do formato antigo (`pickle`) e migração dos dados antigos (F3-6b, etapa 7, KI-57)**: o bot não lê mais nenhum dado do formato antigo. Saíram `empiremuse/serialization/legacy_pickle.py`, `empiremuse/utils/music/legacy_reader.py` e as migrações de sessões do disco e do Mongo, de filas salvas e de skins; o `pickle` não é mais usado em `empiremuse/`.
  - **O que acontece com o dado antigo**: nada é aberto, convertido nem apagado. Na subida, `empiremuse/utils/music/legacy_notice.py` só conta e nomeia os arquivos antigos (`local_database/player_sessions/`, `local_database/saved_queues_v1/` e os caches) em um aviso no log; eles podem ser apagados à mão. Quem ainda tem sessões, filas ou skins só no formato antigo deve atualizar primeiro para uma versão anterior (que fazia a migração) ou refazê-las: fila salva de usuário e sessão de player antigas não voltam, e uma skin personalizada antiga fica no documento do servidor, é ignorada (a skin padrão assume) e deixa um aviso com o servidor.
  - A coleção `player_sessions` do Mongo e as pastas antigas deixam de ser tocadas (a remoção de uma sessão apaga só o formato JSON); a fila salva que só existe como `.pkl` não conta mais como fila salva.
- **Remoção da configuração obsoleta `ADDITIONAL_BOT_IDS`**:
  - Removida a chave `ADDITIONAL_BOT_IDS` do `DEFAULT_CONFIG` (`config_loader.py`), `.example.env`, atributos não utilizados em `empiremuse/cogs/misc.py` e template do Pterodactyl (`egg-empiremuse.json`).
- **Opção legada de download via Jabba (PR #35)**: a opção `USE_JABBA` foi removida e passa a ser ignorada se presente no `.env`; binários do JDK são obtidos exclusivamente via espelho oficial homologado.
- **Código morto `ytdl_tools.py`**: `empiremuse/utils/music/ytdl_tools.py` (classe `YTDLTools`) foi removido; nenhum módulo o importava. A extração via yt-dlp continua em `CustomYTDL` (`empiremuse/utils/music/models.py`).
- **Expurgo de Artefatos Legados de Deploy e Plataformas Descontinuadas (Bloco D1 / Fase D)**:
  - Remoção de scripts legados de ciclo de vida e instalação rápida (`source_setup.sh`, `source_quick_setup.sh`, `source_update.sh`, `source_quick_update.sh`, `source_start.sh`, `source_start_windows.bat`, `source_cleanup.sh`, `source_cleanup_windows.bat`).
  - Remoção de modelos e configurações de deploy de terceiros descontinuados ou incompatíveis (`.Dockerfile`, `.gitpod.yml`, `.replit`, `replit.nix`, `deploy_handlers/`, `render.yaml`, `squarecloud.config.example`, `discloud.config.example`).
  - Remoção do atalho redundante `app.py` na raiz, consolidando `python -m empiremuse` como ponto canônico e `main.py` como atalho direto.
  - Desativação do comando legado de auto-atualização em tempo de execução via Git (`@bot update` / `source_update.sh`) e seus componentes interativos (`update_buttons`), eliminando execuções de comandos externos em tempo de execução.
- **Expurgo de Dependências Obsoletas e Superfície de Supply Chain (Bloco C2 / KI-05)**:
  - Remoção de 7 dependências obsoletas em `requirements.txt` (`aiosqlite`, `syncedlyrics`, `pylrc`, `undetected-chromedriver`, `nest_asyncio`, `emoji`, `regex`), reduzindo a superfície de dependências e supply chain (resolução de KI-05).
  - O `curl_cffi` passou a vir pelo extra `yt-dlp[default,curl-cffi]`.
- **Limpeza de Código Morto e Imports Não Utilizados (Bloco C2)**:
  - Remoção de código inalcançável em `wavelink/node.py` (instrução de log posterior ao `return`).
  - Remoção de imports órfãos e variáveis mortas em `modules/music.py`, `modules/music_settings.py`, `panel/handlers/auth.py`, `utils/music/models.py` e arquivos de testes (`tests/panel/`, `tests/test_audio_fase2a.py` e `tests/test_request_channel_characterization.py`).
- **Expurgo de Guias Obsoletos de Hospedagem de Terceiros (Bloco C3 / Task C-14)**:
  - Remoção de 6 tutoriais legados de hospedagem em `docs/guides/` (`heroku-hosting.md`, `mongodb.md`, `replit-atualizar.md`, `replit-hosting.md`, `replit-hosting-opcionais.md` e `replit-token.md`), reorganizando o índice em `docs/guides/README.md` exclusivamente em torno dos 4 guias técnicos oficiais do projeto (`atualizar-lavalink.md`, `youtube-oauth.md`, `painel-web.md` e `spotify-keys.md`).

### Corrigido
- **IP do visitante atrás da Cloudflare (painel e relé RPC)**: a Cloudflare não permite definir `X-Real-IP`/`X-Forwarded-For`, e o Traefik preenche esses cabeçalhos com o IP da borda dela, então com `PANEL_TRUST_PROXY=true` todos os visitantes apareciam com o mesmo IP (limite de tentativas do login e logs quebrados). Agora, com proxy confiável, o IP vem de `CF-Connecting-IP` quando é um IP válido (`client_ip_from_headers` em `empiremuse/rules/client_ip.py`, aplicado em um só ponto por `ClientIpRouter` em `empiremuse/web_app.py`, para o painel, a página de status e o `/ws`); sem o cabeçalho ou com valor inválido vale o comportamento de antes, e com `PANEL_TRUST_PROXY=false` o cabeçalho é ignorado. `PANEL_TRUST_PROXY` só deve ser ligado atrás de um proxy que aceite apenas a Cloudflare (`.example.env` e `docs/guides/painel-web.md`).
- **Conexões do relé RPC caíam atrás da Cloudflare**: o servidor WebSocket do relé RPC (`empiremuse/web_app.py`) passa a enviar ping a cada 30 s (`WEBSOCKET_PING_INTERVAL` em `empiremuse/rpc_protocol.py`), com limite de resposta de 30 s (o Tornado não aceita timeout maior que o intervalo), para que a Cloudflare e o Traefik não encerrem a conexão ociosa (~100 s) dos clientes do Rich Presence. O painel web não usa WebSocket.
- **Precisão na aferição do piso de cobertura de testes**: adição de `precision = 2` em `[tool.coverage.report]` do `pyproject.toml`, impedindo que arredondamentos de ponto flutuante considerem aprovadas coberturas ligeiramente abaixo do piso global de 56%.
- **Busca com Spotify desligado**: sem `SPOTIFY_CLIENT_ID` o `pool.spotify` é `None`, e a busca com o provedor `spsearch` (`get_lavalink_tracks`) chamava `.get_tracks` nele, registrando "Erro inesperado" a cada busca. Agora o provedor `spsearch` é pulado quando o Spotify não está configurado.
- **Validação de entrada do editor de skins**: a quantidade de músicas da fila com texto não numérico agora é recusada com mensagem clara, antes de alterar qualquer campo (antes estourava `ValueError` depois de trocar o formato), e a importação de skin recusa JSON cuja raiz não seja objeto ou com `embeds` nulo, não-lista ou com itens que não sejam objetos (antes quebrava a montagem da tela). `ViewModal` passou a mostrar ao usuário o texto de um `GenericError` levantado no modal.
- **Hardening dos comandos de owner**: o comando `shell` e os usos internos de `git` passam a rodar com ambiente mínimo (`PATH`, `HOME`, `LANG`, `GIT_DIR` e, no Windows, `SystemRoot`/`COMSPEC`), sem repassar o `.env` ao subprocesso; a saída do `shell` tem os segredos conhecidos mascarados (regra pura em `empiremuse/rules/owner_shell.py`) e vai só por DM, com aviso curto no canal se o DM estiver bloqueado; a execução de comandos de owner (`shell`, `exportsource`, `update` e `jishaku`) é registrada em log com autor e comando, sem a saída e sem segredos. O `jishaku` agora fica desligado por padrão e só é carregado com `ENABLE_JISHAKU=true` (nova opção, documentada em `.example.env` e `docs/development.md`).
- **Busca de faixas em nós Lavalink v3 (`Node.get_tracks`)**: o payload v3 não tem a chave `data` (traz `tracks`, `playlistInfo` e `exception` na raiz), então a busca virava `TrackNotFound` e `LOAD_FAILED` estourava `TypeError`; o payload v3 agora é lido da raiz, sem mudar o caminho v4.
- **Extração atômica no Windows e limpeza de staging órfão do JDK (PR #35)**: a extração do JDK no Windows passa a utilizar pasta temporária de staging com substituição atômica via `os.replace` em vez de remover a pasta `.java` inteira, e o executável `bin/java.exe` passa a ser reconhecido na checagem de viabilidade do JDK; pastas de staging órfãs deixadas por encerramentos abruptos são limpas automaticamente na inicialização quando inativas há mais de 1 hora.
- **Supressão de erro do Git na subida em modo .runtime (PR #36)**: chamadas internas a `git rev-parse` e `git remote -v` redirecionam `stderr` para `DEVNULL`, eliminando a mensagem espúria `fatal: not a git repository` no log ao inicializar fora de uma raiz de repositório git.
- **Resiliência a respostas malformadas de Deezer e Spotify (PR #36, N-9)**: o processamento de perfis externos no modal de integrações passa a tratar respostas inesperadas dentro do bloco protegido, convertendo falhas em mensagem genérica acompanhada do código `ERR-XXXXXX` e sem expor detalhes internos de exceções.
- **Regra única de correspondência de títulos de músicas (PR #36)**: centralização do casamento de títulos no módulo `empiremuse/rules/title_match.py`, exigindo o texto completo acima do limiar configurado e o título sozinho com pontuação `token_set_ratio` ≥ 60 em Spotify, Deezer, `Node.get_tracks` e scrobble Last.fm.
- **Carregamento de Playlists do Spotify via Fallback de Embed (`empiremuse/utils/music/audio_sources/spotify.py`, `empiremuse/cogs/music.py`, `empiremuse/utils/music/models.py`, KI-20)**:
  - Quando a Web API do Spotify omite o campo `"tracks"` em respostas `GET /v1/playlists/{id}` (comportamento da API para tokens `client_credentials` desde fev/2026) ou retorna HTTP 403/404 em playlists editoriais, `SpotifyClient.get_playlist_info` passa a consultar automaticamente a página pública de embed (`https://open.spotify.com/embed/playlist/{id}`) para extrair a lista de faixas e metadados sem levantar `KeyError: 'tracks'`.
  - `Music.get_lavalink_tracks` deixa de enviar URLs do Spotify diretamente a nós Lavalink que não possuem `"spotify"` em `sourceManagers` (evitando erro `Unknown file format` no `HttpAudioSourceManager`), `Music.node_ready` alinha os padrões `{title} - {author}` em `partial_providers` aos `sourceManagers` ativos de cada nó, e `LavalinkPlayer.invoke_np` trata `asyncio.CancelledError` sem despejar traceback espúrio no console ao trocar de faixa rapidamente.
- **Unificação de Regras e Correções de UI (Fase 3 / F3-5b, parte 2)**:
  - **Cota do Botão de Favoritar (`empiremuse/cogs/music.py`, KI-42)**: Correção no botão de favoritar faixas do player, que somava indevidamente a quantidade de favoritos consigo mesma, atingindo falsamente o limite antes da cota real.
  - **Formatação de Cargos no Comando de Remoção (`empiremuse/cogs/music_settings.py`, KI-42)**: O comando `remove_dj_role` passa a exibir a lista de cargos formatada corretamente com menções `<@&id>`.
  - **Ocultação de Detalhes Técnicos em Mensagens de Erro (`empiremuse/utils/music/interactions.py`, KI-48)**: As mensagens de erro exibidas ao usuário em modais e importadores deixam de apresentar a representação bruta de exceções (`repr(e)`), mantendo mensagens orientadas ao usuário e registrando detalhes técnicos exclusivamente nos logs.
- **Correções do Backlog e Resiliência (Fase 3 / F3-6)**:
  - **Preservação do Valor Zero Inteiro e Piso Mínimo em Configurações (`empiremuse/config_loader.py`, KI-55)**: A conversão de configurações em `load_config` passa a respeitar o valor inteiro `0` definido em `config.json` para chaves inteiras quando aplicável (como `MAX_USER_FAVS` e `MAX_USER_INTEGRATIONS`), recorrendo ao valor padrão de `DEFAULT_CONFIG` apenas quando ausente ou vazio. As configurações `VOTE_SKIP_AMOUNT`, `HINT_RATE`, `DBCACHE_SIZE`, `PLAYLIST_CACHE_SIZE` e `MONGO_TIMEOUT` passam a ter piso mínimo de `1`, elevando automaticamente para `1` qualquer valor igual a `0` ou negativo vindo de `config.json`, `.env` ou variáveis de ambiente. Valores com tipos incompatíveis (como coleções, listas ou infinitos) em chaves numéricas passam a emitir a mensagem de erro padronizada identificando a chave configurada.
  - **Pausa Temporária do Spotify em Limite de Taxa (`empiremuse/utils/music/audio_sources/spotify.py`, `empiremuse/rules/ratelimit.py`, KI-56)**: Respostas HTTP 429 da API do Spotify não desativam mais o suporte permanentemente até a reinicialização do bot. O cliente pausa as requisições temporariamente apenas pelo intervalo indicado no cabeçalho `Retry-After` (entre 1 segundo e 1 hora, ou 60 segundos por padrão caso ausente ou inválido via `retry_after_seconds`), retornando erro claro e amigável ao usuário sem requisições desnecessárias à API e retomando as operações automaticamente após o término do período.
  - **Parsing Estruturado e Validação da URL do Remote Git (`empiremuse/utils/client.py`, `empiremuse/rules/git_remote.py`, KI-33)**: Leitura da saída de `git remote -v` por campos via `parse_remote_web_url`, priorizando o remote `origin` (ou o primeiro remote de busca), com conversão de formatos SSH, SCP e `git://` para HTTPS e remoção de credenciais de usuário ou senha na URL do link de commit. O processamento adota extração direta de tokens sem expressões regulares não lineares, e endereços com caracteres de controle, espaços, quebras de link (`)`, `[`, `]`, `<`, `>`, `\`) ou comprimento superior a 512 caracteres são recusados, recorrendo com segurança ao `SOURCE_REPO` no `/about` e no painel web (com suporte a colchetes preservado em hosts IPv6).
  - **Isolamento de Estado do Pool de Bots (`empiremuse/utils/client.py`)**: Remoção das variáveis mutáveis `bots` e `guild_bots` declaradas no escopo de classe de `BotPool`, garantindo que cada instância crie e mantenha seus próprios contêineres exclusivamente durante sua inicialização.
  - **Resiliência a Perfis Incompletos do Spotify (`empiremuse/utils/music/interactions.py`)**: A resolução de perfis do Spotify no modal de adicionar integração (`FavModalAdd`, via função auxiliar `_spotify_profile`) passa a tratar com segurança retornos da API que não possuam nome de exibição (`display_name`), imagens ou links externos (`external_urls`), utilizando o identificador do usuário como nome padrão e salvando a integração sem avatar caso não haja imagem, sem disparar exceções nem impedir a gravação.
- **Comandos, painel e importadores (Fase 3 / F3-5a)**:
  - **Reset de Canal de Pedidos (`empiremuse/utils/music/request_channel.py`, KI-36)**: A operação de reset executa as alterações no Discord primeiro (edição da mensagem, exclusão do canal ou exclusão da thread/post de fórum) e só grava no banco de dados após o sucesso; em caso de falha no Discord, a configuração do banco é preservada e o usuário recebe uma mensagem genérica sem exposição de detalhes técnicos.
  - **Setup de Fórum (`empiremuse/utils/music/request_channel.py`, KI-37)**: Removida a chamada redundante a `post.edit()` sem argumentos na criação de canal de pedidos em fórum.
  - **Validação de Destino de Pedidos (`empiremuse/utils/music/request_channel.py`, KI-38)**: Removida verificação duplicada de permissão `view_channel` em `validate_request_target`.
  - **Limites e Cotas dos Modais (`empiremuse/utils/music/interactions.py`, KI-39, KI-54)**: Modais de adicionar e editar favoritos e integrações utilizam as cotas corretas (`MAX_USER_FAVS` e `MAX_USER_INTEGRATIONS`), respeitando cota ilimitada (`0`) e isenção de dono; a edição de favorito verifica a cota sempre que um novo nome for informado.
  - **Compatibilidade de Formato do Exportador (`empiremuse/utils/music/interactions.py`, KI-40)**: O importador de integrações passa a aceitar tanto o formato JSON de objetos gerado pelo exportador (`{"url": ..., "avatar": ...}`) quanto o formato legado em texto simples, gravando apenas os campos suportados.
  - **Validação Rigorosa de URLs e Nomes nos Importadores (`empiremuse/utils/music/interactions.py`, KI-41, KI-47, KI-49, KI-50)**: Os três importadores (favoritos, integrações e links do servidor) validam as URLs por completo (rejeitando espaços, quebras de linha, colchetes e menções em massa) sem ignorar prefixos como `> fav:` ou `> itg:`. Nomes importados são sanitizados com `clean_title` e respeitam os limites de tamanho por modo (2 a 25 caracteres para favoritos e links do servidor; 1 a 90 para integrações). No importador do servidor, itens malformados ou sem `url`/`description` são recusados com mensagem indicando o limite de 50 caracteres da descrição.
  - **Isolamento de Dados em Importações Recusadas (`empiremuse/utils/music/interactions.py`, KI-51)**: Os importadores e o modal de favoritos operam sobre uma cópia de trabalho local e só atualizam os dados da tela e do cache após validação completa de todos os itens, evitando alteração ou corrupção de dados em memória quando a importação for recusada.
  - **Mensagens de Erro Sucintas (`empiremuse/utils/music/interactions.py`, KI-46, KI-52, KI-53)**: Mensagens de recusa por erro de validação truncam trechos longos sem exibir o valor inteiro ou crases, respondem com `inter.send` antes do defer no importador de integrações, e a atualização da interface pós-importação bem-sucedida utiliza `build_txt` tanto para comandos slash quanto prefixados.
  - **Prefixo do Servidor no Comando Administrativo (`empiremuse/cogs/legacy_cmds.py`, KI-43, KI-45)**: `setguildprefix` atualiza e invalida o `guild_prefix_cache` utilizando o ID do servidor alvo (em vez da guilda de contexto); invocar o comando sem argumentos remove o prefixo customizado do servidor alvo sem disparar exceção.
  - **Remoção de Campo Órfão no Modelo do Servidor (`empiremuse/utils/db.py`, KI-43)**: O campo sem uso `enable_prefixed_commands` foi removido do modelo `db_models["guilds"]`, elevando a versão do esquema para 1.11, com suporte retrocompatível para leitura de documentos existentes.
- **Tratamento de Desconexão e Mensagens no Relé RPC (Fase 3 / F3-4)**:
  - **Tratamento de Desconexão de Conexões Não Registradas (`empiremuse/web_app.py`, KI-25)**: Em `WebSocketHandler.on_close`, conexões não registradas em `bots_ws` deixam de disparar tentativa de remoção da lista, eliminando ruído de log por exceção `ValueError` ao fechar conexões anônimas.
  - **Tratamento Seguro de Mensagens Malformadas (`empiremuse/web_app.py`, KI-26)**: Em `WebSocketHandler.on_message`, payloads com formato JSON inválido ou inesperado são capturados defensivamente e encerram a conexão de forma ordenada com o código de fechamento `4400` (`CLOSE_MALFORMED`), em vez de propagar exceções não tratadas.
- **Correção de Bugs de Spotify, Resolução de Faixas e Wavelink (Fase 3 / F3-3)**:
  - **Paginação de Playlists Grandes (`empiremuse/utils/music/audio_sources/spotify.py`, KI-16, KI-17)**: A segunda página de faixas de playlists agora inicia em `offset=100`, corrigindo a omissão da faixa de índice 100; o laço carrega no máximo `playlist_extra_page_limit` páginas extras (`for _ in range(...)`) e para quando não há próxima página.
  - **Busca com Acentos e Símbolos (`empiremuse/utils/music/audio_sources/spotify.py`, KI-18)**: Parâmetro de busca enviado diretamente via `params=` no aiohttp sem codificação redundante prévia com `quote()`, corrigindo pesquisas no Spotify contendo espaços, acentos e caracteres especiais.
  - **Mensagens Amigáveis para Respostas do Spotify (`empiremuse/utils/music/audio_sources/spotify.py`, KI-19, KI-20)**: Correção da chave de tipo no cache (`type` em vez do erro tipográfico `tyoe`) com suporte retrocompatível; respostas HTTP 403 e 404 agora geram mensagens claras em português na interface, sem expor URLs internas ou tokens.
  - **Filtros de Tags, Duração e Título na Resolução de Faixas (`empiremuse/utils/music/models.py`, KI-21, KI-22)**: Correção do filtro de tags com `any()` em `_process_next` e `get_autoqueue_tracks` para manter candidatas válidas sem tags descartáveis; a correspondência de títulos passou a adotar `token_set_ratio` com limiar explícito (`TITLE_MATCH_THRESHOLD = 75`) e tolerância de duração de 7 segundos (7000 ms), descartando resultados quando a duração está fora da tolerância ou o título não confere.
  - **Descarte de Candidatas sem Correspondência (`empiremuse/utils/music/models.py`, KI-44)**: Quando o filtro de título e duração descarta todas as candidatas do último provedor consultado, a faixa é pulada ordenadamente em vez de tocar a faixa incorreta descartada.
  - **Validação de Nó Inexistente (`empiremuse/wavelink/player.py`, KI-23)**: O método `Player.change_node` agora verifica se a instância do nó existe antes de consultar seu status de disponibilidade (`is_available`), exibindo mensagem amigável ao tentar trocar para um identificador de nó inexistente.
- **Correção de Bugs Médios e Baixos de Configuração, Banco Local, Pool e Lavalink (Fase 3 / F3-2)**:
  - **KI-06 (`empiremuse/config_loader.py`)**: Normalização de valores booleanos de variáveis de ambiente, `.env` e `config.json` para minúsculas antes da validação, aceitando qualquer combinação de maiúsculas/minúsculas (`True`, `TRUE`, `false`, `FALSE`, etc.) sem abortar a inicialização.
  - **KI-07 (`empiremuse/config_loader.py`, `empiremuse/cogs/music.py`)**: Correção na validação de `LAVALINK_RECONNECT_RETRIES`, respeitando intervalos configurados de 1 a 4 tentativas (que anteriormente eram convertidos para 0 / sem limite) e validando que valores negativos geram erro explicativo na inicialização.
  - **KI-08 (`empiremuse/config_loader.py`)**: Substituição de cláusula de exceção genérica na leitura do `.env` por captura restrita de `(OSError, UnicodeError)` acompanhada de aviso em log com o tipo do erro e caminho, sem expor segredos nem engolir falhas de sistema operacional ou codificação.
  - **KI-10 e Persistência de Novos Documentos (`empiremuse/utils/db.py`)**: `LocalDatabase.update_data` passa a propagar erros de gravação em vez de capturar genericamente e atualizar o cache com dados não persistidos; além disso, a operação no TinyMongo passa a utilizar `upsert=True`, garantindo que novos documentos sejam gravados em disco e não apenas mantidos em cache.
  - **KI-11 e Isolamento do Pool de Bots (`empiremuse/utils/client.py`)**: Correção no registro de servidores em `BotPool.setup` utilizando `setdefault` para preservar todos os servidores mapeados em `guild_bots.json` em vez de sobrescrever o dicionário inteiro; atributos `bots` e `guild_bots` movidos para o escopo de instância, evitando vazamento ou compartilhamento de listas entre instâncias distintas do pool.
  - **KI-12 (`empiremuse/utils/client.py`)**: O método `BotPool.reset_useragent` passa a retornar o novo user-agent gerado em vez de `None`, assegurando consistência na inicialização do pool.
  - **KI-13 (`empiremuse/utils/client.py`)**: Correção no tratamento de limites de taxa com `KILL_ON_429=false` em `BotPool.start_bot`, inspecionando corretamente o erro capturado e propagando a exceção original da API do Discord sem levantar `TypeError`.
  - **KI-14 e KI-24 (`empiremuse/utils/client.py`, `empiremuse/utils/music/local_lavalink.py`)**: Repasse correto de `LAVALINK_CPU_CORES` ao subprocesso do Lavalink local (`-XX:ActiveProcessorCount=`), utilização de `LAVALINK_INITIAL_RAM` para a flag `-Xms` (antes recebia indevidamente o limite `-Xmx`), e correção na detecção de `JAVA_HOME` utilizando `os.path.join` com separador adequado de diretórios. O parâmetro `-Dspring.config.additional-location` passa a utilizar formato URI, garantindo compatibilidade com caminhos contendo espaços ou vírgulas.
  - **KI-31 (`empiremuse/utils/client.py`, `empiremuse/cogs/music.py`, `empiremuse/cogs/lastfm.py`, `empiremuse/wavelink/node.py`)**: Substituição de chamadas obsoletas a `datetime.datetime.utcnow()` por `datetime.now(timezone.utc)` cientes de fuso horário em todo o projeto, alinhando comparações de timestamps no reconexão de nós, scrobble e logs.
  - **Isolamento de Caches de Runtime e Git (`empiremuse/config_loader.py`, `empiremuse/cogs/music.py`, `empiremuse/cogs/legacy_cmds.py`, `.gitignore`)**: Roteamento do diretório de cache do yt-dlp (`.ytdl_cache`) e caminho padrão de `.git` sob `RUNTIME_DIR`, com exclusão de `.lavalink/` no `.gitignore`.
- **Correção de Bugs Altos de Inicialização, Migração de Dados e Spotify (Fase 3 / F3-1)**:
  - **KI-01 (`requirements.txt`)**: Adição do extra `serialization` na dependência `tinymongo` (`tinymongo[serialization]`), eliminando falhas de importação do `tinydb_serialization` em instalações limpas do projeto.
  - **KI-09 (`empiremuse/utils/db.py`)**: Correção na função `update_values` para que migrações de versão do modelo de banco preservem listas e coleções salvas pelo usuário (como cargos de DJ e histórico de faixas), garantindo que dados persistidos não sejam substituídos pelo padrão vazio e preservando chaves legadas.
  - **KI-15 (`empiremuse/utils/music/audio_sources/spotify.py`)**: Tratamento de erro na autenticação com a API do Spotify em caso de credenciais inválidas ou recusadas, emitindo mensagem de erro clara em português e encerrando o fluxo sem entrar em espera concorrente infinita, com tratamento adequado de ausência de token e captura de falhas no carregamento do cliente no `BotPool`.
- **Atualização Automática de URLs Oficiais do Lavalink**:
  - Correção do defeito de atualização onde instalações com `LAVALINK_FILE_URL` preenchido com a URL oficial de versões anteriores do espelho (como `0.0.2` ou sob o nome antigo `LL-binaries`) falhavam ao verificar integridade após atualização do código do bot. O bot agora reconhece URLs oficiais anteriores em `LAVALINK_JAR_OFFICIAL_URLS` e atualiza automaticamente para a versão oficial atual com aviso no log.
  - O hash do `application.yml` da release `0.0.2` foi incluído em `LAVALINK_APPLICATION_YML_KNOWN_SHA256`, permitindo a atualização transparente do arquivo oficial enquanto preserva configurações personalizadas do usuário.
- **Isolamento da Suíte de Testes do `.env` Real**:
  - Ajuste nos testes automatizados (`tests/test_audio_fase2a2.py`, `tests/test_audio_fase2a3.py`, `tests/test_branding.py`, etc.) para isolamento completo em relação ao arquivo `.env` do ambiente real do desenvolvedor, prevenindo falhas decorrentes de variáveis locais preenchidas.
- **Mensagens de Erro em Buscas Musicais**: falhas no carregamento de faixas ou no mix do Last.fm não exibem mais representações de exceção (`repr(e)`) ou blocos de código brutos ao usuário, mantendo mensagens amigáveis na interface e detalhes técnicos restritos aos logs.
- **Notificação de Entrada em Novos Servidores (`modules/misc.py`)**: checagem prévia de permissões de envio e captura de exceções `Forbidden` do Discord no canal de boas-vindas sem emissão de traceback no terminal.
- **Rota de Decodificação de Faixas (`wavelink/node.py`)**: endpoint `decodetrack` atualizado para o padrão da API v4 do Lavalink (`/v4/decodetrack?encodedTrack=`), tratando o payload estruturado de retorno e erros de decodificação.
- **Repositório de Binários de Áudio**: renomeação definitiva do espelho de binários para `DiscordEmpireHub/EmpireMuse-LL-binaries` em `CREDITS.md`, `docs/architecture.md`, `docs/development.md` e configurações de runtime.
- **Arquivos de Deploy**: `render.yaml`, `discloud.config.example` e `squarecloud.config.example` atualizados com a identidade do EmpireMuse — o `render.yaml` apontava para o repositório original — e Python 3.13.5 no Render (item I-7 da Fase 1, anteriormente adiado).
- **Emojis de Plataformas de Áudio**: 25 emojis personalizados do projeto original (hospedados em servidores Discord do autor original, que não renderizavam nos bots do EmpireMuse) substituídos por emojis Unicode padronizados; o nome da plataforma aparece em texto onde antes havia apenas o ícone.
- **Canal de Pedidos (`utils/music/request_channel.py`)**: o reset de fórum (`/reset`) agora limpa os campos `channel` e `message_id` salvos no banco de dados; a verificação de permissões (`check_channel_perm`) passa a utilizar os nomes canônicos do Discord/disnake (`view_channel` e `create_forum_threads`), detectando corretamente a ausência de permissões necessárias.
- **Lista de servidores Lavalink**: o download agora valida a resposta (status e formato), usa timeout e recorre ao arquivo local em caso de falha.
- **Link do commit** no `/about` e no painel não inclui mais `.git`.
- **Bloqueio de links do Discord** (`ENABLE_DISCORD_URLS_PLAYBACK=false`): passa a cobrir `media.discordapp.net` e anexos efêmeros, e não gera erro com URLs malformadas.

### Segurança
- **Log do Lavalink local sem corpo de requisições (PR #91)**: o Lavalink local não grava mais o corpo das requisições no log (`-Dlogging.request.includePayload=false` na linha de comando do Java, em `empiremuse/utils/music/local_lavalink.py`); método, caminho e cliente continuam registrados.
- **Remediação de Vulnerabilidade no setuptools (PR #56, GHSA-xmj3-9gf7-h52w)**:
  - Elevação do piso de dependência de `setuptools` para `>=84.1.0` em `requirements.txt` e no lockfile de produção (`requirements-lock.txt`) com isenção pontual (`--exclude-newer-package setuptools=2026-10-19T20:20:00Z`), sanando a vulnerabilidade de severidade baixa sinalizada pelo Dependabot contra a falha GHSA-xmj3-9gf7-h52w.
- **Lock de dependências com hash e isolamento git (PR #40)**: adoção dos arquivos de lock `requirements-lock.txt` e `requirements-dev-lock.txt` gerados com hashes SHA-256 via `uv pip compile --generate-hashes`, instalados com `--require-hashes` na CI, Docker e release; dependências git (`disnake` e `jishaku`) foram isoladas em `requirements-git.txt`, fixadas por SHA completo de commit e instaladas com `--no-deps`, assegurando que nenhuma dependência transitiva entre sem hash.
- **Padrões seguros no servidor RPC e relé (PR #35)**: `ENABLE_RPC_AUTH=true` e `RUN_RPC_SERVER=false` passam a ser os valores padrão em `DEFAULT_CONFIG`, `.example.env` e no egg do Pterodactyl, ativando autenticação por padrão e desativando a exposição de rede do servidor RPC em novas instalações. Quem já define essas chaves no `.env` não é impactado.
- **Redação de segredos e permissões restritas em arquivos de log (PR #36)**: o token de webhook é mascarado preventivamente na gravação do arquivo de log, e o diretório `.logs` passa a ser criado com permissão estrita `0o700` (`0o600` para os arquivos de log).
- **Tratamento defensivo de booleanos no carregador de configurações (PR #37, PR #38)**: o `config.json` passa a reconhecer tipos booleanos nativos (`true`/`false`) do JSON em vez de substituí-los pelo padrão; a string `"none"` (em qualquer combinação de maiúsculas e minúsculas) em chaves booleanas passa a ser interpretada como ausente, assumindo o valor padrão em vez de desativar a opção.
- **Ocultação de Detalhes Técnicos e Tracebacks em Mensagens ao Usuário (Fase 3 / F3-6)**:
  - Substituição de representações de exceção (`repr(e)`), causas internas, respostas HTTP brutas e blocos de código em mensagens exibidas a usuários, donos ou na interface web por mensagens genéricas e neutras em português.
  - O detalhe técnico da exceção e o traceback completo são registrados exclusivamente nos logs do servidor (e no webhook de relatório de erros via `AUTO_ERROR_REPORT_WEBHOOK` ou botão manual com `ERROR_REPORT_WEBHOOK` quando configurado), acompanhados do código curto de suporte (`ERR-XXXXXX`) em erros inesperados.
  - Mensagens de recusa de autenticação na API do Spotify (`empiremuse/utils/music/audio_sources/spotify.py`) passam a exibir texto fixo e neutro na interface, mantendo a descrição de erro retornada pelo serviço restrita ao log do sistema.
  - O texto de erro retornado por nós Lavalink (`empiremuse/utils/music/models.py`) passa a ser exibido em formatação de código monoespaçado (`lavalink_text`), evitando que URLs externas e marcações sejam renderizadas como links ou menções ativas.
  - No log de renovação de credenciais do YouTube OAuth (`empiremuse/cogs/ll_yt_oauth.py`), o token de atualização é mascarado preventivamente antes do corte de comprimento do corpo da resposta.
  - No relatório de erros (`empiremuse/cogs/error_handler.py`), o campo "Canal de voz (bot)" passa a referenciar corretamente o canal conectado do bot com escape de caracteres de formatação e fechamento consistente do bloco de código.
  - Falhas inesperadas durante consultas de perfis e URLs de integrações (Spotify, Deezer e yt-dlp em `FavModalAdd`) e na atualização de mensagens do editor de skin (`SkinEditorMenu`) passam a registrar o traceback no log e exibir o código de erro `ERR-XXXXXX` ao usuário em `empiremuse/utils/music/interactions.py`.
  - Implementação dos auxiliares `plain_snippet` em `empiremuse/rules/text.py` (para higienização e truncamento seguro de mensagens externas, como erros do Lavalink, em uma linha sem formatação de código) e `log_unexpected_error`, `error_code_text` e `code_suffix` em `empiremuse/utils/music/errors.py`.
  - Cobertura aplicada no fluxo de autorização do YouTube (`empiremuse/cogs/ll_yt_oauth.py`), canal de pedidos por texto (`empiremuse/cogs/music.py`), consultas de integrações e editor de skin (`empiremuse/utils/music/interactions.py`), painel do dono (`empiremuse/utils/owner_panel.py`), inicialização de bots no pool (`empiremuse/utils/client.py`) e eventos de reprodução, autoplay, conexão e resolução de faixas parciais (`empiremuse/utils/music/models.py`). Instruções de configuração para o administrador (como Privileged Intents e token inválido) permanecem preservadas na página de status.
- **Endurecimento do Relé RPC e Validação Estrutural de Protocolo (Fase 3 / F3-4)**:
  - **Módulo de Protocolo Dedicado (`empiremuse/rpc_protocol.py`)**: Criação de módulo puro (sem I/O) para centralização de limites, sanitização de campos permitidos, validações de identificadores e controle de taxa.
  - **Autenticação no Registro de Bots**: Conexões de bots exigem autenticação prévia via cabeçalho `X-RPC-Key` validada em tempo constante (`hmac.compare_digest`) com base em `RPC_SERVER_SECRET` (ou segredo efêmero por processo quando não configurado). Mensagens e eventos só são repassados aos usuários a partir de bots autenticados e registrados com sucesso.
  - **Autenticação Estrita de Usuários**: Com `ENABLE_RPC_AUTH=true`, a entrega de dados ao usuário exige token não vazio e coincidente em ambas as pontas com comparação em tempo constante. Tokens vazios, nulos ou divergentes bloqueiam a sessão e emitem evento de exceção com orientação para emissão de novo token no bot.
  - **Controle de Origem, Capacidade e Taxa**: Conexões de navegadores têm origem restrita à mesma origem do servidor ou a origens listadas em `RPC_ALLOWED_ORIGINS`. Limite global de 1000 conexões simultâneas (código de recusa 1013), limite de taxa por janela deslizante para clientes (código 4429), cota de até 3 IDs por usuário e 250 por bot, e limite máximo de corpo e mensagem de 64 KiB.
  - **Sanitização de Dados Trafegados**: Filtragem estrita de campos permitidos entre bots e usuários (`pick_fields` com `USER_TO_BOT_FIELDS` e `BOT_TO_USER_FIELDS`), evitando tráfego de campos não autorizados ou tokens de autenticação.
- **Proteção e Armazenamento do Token do Spotify (Fase 3 / F3-3)**:
  - **Renovação Única do Token (`empiremuse/utils/music/audio_sources/spotify.py`)**: A renovação do token do Spotify foi limitada a uma tentativa por requisição, gerando mensagem clara caso a autenticação continue recusada e prevenindo tentativas recursivas desnecessárias.
  - **Cache do Token no Diretório de Execução (`empiremuse/utils/music/audio_sources/spotify.py`)**: O cache do token (`.spotify_cache.json`) foi transferido para o diretório de execução da aplicação (`RUNTIME_DIR` / `EMPIREMUSE_HOME`), gravado com permissão restrita (`0600`) e substituição atômica via arquivo temporário.
- **Verificação de Integridade e Download Fixo do JDK (Fase 2.1)**:
  - Download do JDK da BellSoft passa a exigir estritamente hash SHA-256 fixo em `utils/branding.py` (`JDK_DOWNLOADS`) cobrindo as 4 plataformas homologadas (`windows-amd64`, `windows-i586`, `linux-amd64` e `linux-i586`), com conferência de integridade prévia obrigatória (`download_verified`).
  - Arquivos compactados do JDK pré-existentes em disco não são reaproveitados sem validação completa do hash SHA-256.
  - Extração atômica e segura no Linux: membros do arquivo compactado contendo componentes de caminho relativo (`..`) ou caminhos absolutos são recusados previamente antes da extração (com aplicação do filtro seguro `data` do módulo `tarfile`). A extração é realizada em diretório temporário isolado e promovida para o diretório final por substituição atômica (`os.replace`) somente após conclusão integral com sucesso.
  - Instalações parciais ou corrompidas nunca são reaproveitadas; uma instalação existente só é considerada válida e utilizável se o binário `bin/java` existir e possuir permissão explícita de execução.
- **Isolamento de Ambiente do Lavalink Local via Allowlist (Fase 2.1)**:
  - O processo do Lavalink local deixa de herdar o ambiente completo do processo do bot (`os.environ`), recebendo exclusivamente uma lista restrita de variáveis essenciais do sistema operacional (*allowlist*): `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`, `TMPDIR`, `TEMP`, `TMP`, `JAVA_HOME` e `SERVER_PORT` (necessária para que o bot se comunique com o servidor local e lida pelo Spring via *relaxed binding*). No Windows, inclui também variáveis essenciais do sistema (`SYSTEMROOT`, `WINDIR`, `COMSPEC`, `PATHEXT`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `PROGRAMDATA`, tratadas sem diferenciação de maiúsculas/minúsculas).
  - O trio de propriedades de autenticação `PLUGINS_YOUTUBE_OAUTH_ENABLED`, `PLUGINS_YOUTUBE_OAUTH_REFRESH_TOKEN` e `PLUGINS_YOUTUBE_OAUTH_SKIP_INITIALIZATION` só é injetado no ambiente do subprocesso quando a variável `YOUTUBE_OAUTH_REFRESH_TOKEN` estiver preenchida com um token não vazio. Sem token, nenhuma dessas variáveis é repassada, mesmo que existam no ambiente hospedeiro do bot.
  - **Nota de mudança / Compatibilidade**: Variáveis de ambiente como `JAVA_TOOL_OPTIONS`, `_JAVA_OPTIONS`, configurações de proxy de rede (`HTTP_PROXY`, `HTTPS_PROXY`), `LAVALINK_SERVER_PASSWORD` ou prefixos genéricos `PLUGINS_*` definidos no ambiente do bot não são mais repassados ao processo do Lavalink local. Caso necessite configurar opções de inicialização da JVM, senhas ou configurações de plugins, declare-as explicitamente no arquivo `application.yml`.

### Interno
- **Cobertura de fallback sem Spotify, cancelamento no player e estabilização de testes (PR #34)**: adição de testes cobrindo `get_lavalink_tracks` ignorando nós sem Spotify (`tests/audio/test_busca_nos_sem_spotify.py`), silenciamento de `CancelledError` no `message.edit` do `invoke_np` (`tests/audio/test_invoke_np_cancelamento.py`) e estabilização de teste assíncrono em `tests/panel/test_channel_page.py` com drenagem de tarefas pendentes (`self.settle()`).
- **Varredura Estática de Marca Independente do Repositório Git (`tests/test_branding.py`, KI-34)**:
  - O teste automatizado de integridade de marca passa a carregar as regras do `.gitignore` da raiz e varrer a árvore de arquivos de forma autônoma quando o diretório `.git` não estiver presente (como em arquivos compactados ou imagens de contêiner), produzindo resultado equivalente ao de `git ls-files`.
  - A checagem de termos restritos passa a casar palavras ou hosts inteiros sem diferenciação entre maiúsculas e minúsculas, eliminando falsos positivos em substrings legítimas.

### Adiado
- **Deploy em 1 clique**: botões de deploy em 1 clique em plataformas de terceiros descontinuados definitivamente em favor de contêineres Docker oficiais e auto-hospedagem padronizada.

### Nota de Origem
O **EmpireMuse** é uma obra derivada e evolução contínua do projeto [MuseHeart-MusicBot](https://github.com/zRitsu/MuseHeart-MusicBot), originalmente desenvolvido por **zRitsu** e disponibilizado sob a licença **GPL-2.0**.

- **Ponto de partida do fork/bifurcação**: Commit upstream [`32f227e9`](https://github.com/zRitsu/MuseHeart-MusicBot/commit/32f227e96bca59d5e54f58f56f5fb7e804704b32) de 02/03/2026 (implementação do suporte ao protocolo DAVE com envio de `channelId` no payload de voz).
- **Histórico anterior**: O histórico completo de commits, versões e contribuições anteriores a esse ponto de partida permanece preservado no repositório original do upstream.

[Unreleased]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.3.0...HEAD
[2.3.0]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.2.0...v2.3.0
[2.3.0-rc.3]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.3.0-rc.2...v2.3.0-rc.3
[2.3.0-rc.2]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.3.0-rc.1...v2.3.0-rc.2
[2.3.0-rc.1]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.2.0...v2.3.0-rc.1
[2.2.0]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.1.4...v2.2.0
[2.1.4]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.1.3...v2.1.4
[2.1.3]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.1.2...v2.1.3
[2.1.2]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.1.1...v2.1.2
[2.1.1]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.0.2...v2.1.0
[2.0.2]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.0.1...v2.0.2
[2.0.1]: https://github.com/EmpireCommunity/EmpireMuse/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/EmpireCommunity/EmpireMuse/releases/tag/v2.0.0
