# Guia de desenvolvimento local

Como preparar o ambiente para desenvolver e testar o EmpireMuse. Para entender o código, leia antes
[`architecture.md`](architecture.md); para bugs conhecidos, [`known-issues.md`](known-issues.md).

## 1. Requisitos

| Item | Versão | Observação |
|---|---|---|
| Python | **3.14** | Runtime e **mínimo** do projeto (item 6): o código usa `except A, B:` (PEP 758) e não importa no 3.13. A CI também roda o 3.15 sem bloquear. `audioop-lts` (`requirements.txt`) cobre o módulo que saiu da biblioteca padrão. |
| [uv](https://docs.astral.sh/uv/) | recente | Gerenciador de venv/pacotes recomendado. Instale-o como na seção 4.1. |
| Git | qualquer | Só para clonar o repositório e os submódulos; nenhuma dependência Python é instalada via Git. |
| Java | **17+** | **Só** se for rodar o Lavalink local. Sem Java 17+, o bot tenta baixar um JDK sozinho (`validate_java` e `run_lavalink` em `empiremuse/utils/music/local_lavalink.py`). |
| Aplicação no Discord | — | Token do bot em <https://discord.com/developers/applications>, com as *Privileged Intents* ativadas (a falta delas é detectada e explicada na inicialização, `BotPool.start_bot` em `empiremuse/utils/client.py`). |

## 2. Ambiente virtual e instalação

```bash
git clone https://github.com/EmpireCommunity/EmpireMuse.git
cd EmpireMuse

uv venv --python 3.14
source .venv/bin/activate          # Windows: .venv\Scripts\activate

uv pip install --require-hashes --build-constraint build-constraints.txt -r requirements-lock.txt
```

Observações:

- `disnake` vem do PyPI (`disnake==2.12.2`) e o `jishaku` é o fork `empiremuse-jishaku` (release `v2.6.6.post3` de [EmpireCommunity/EmpireMuse-jishaku](https://github.com/EmpireCommunity/EmpireMuse-jishaku)), instalado pelo wheel da release por URL. Ambos estão no `requirements-lock.txt` com hash SHA-256; não há dependência VCS.
- As dependências do PyPI são travadas com hashes SHA-256 no arquivo de lock universal `requirements-lock.txt` (compilado via `uv pip compile --generate-hashes --universal --exclude-newer <corte>`), garantindo integridade criptográfica da cadeia de suprimentos (conforme `.claude/rules/empiremuse/security.md` §8).
- **Suporte universal multiplataforma (Windows/Linux)**: os lockfiles utilizam resolução universal (`--universal`), preservando marcadores de ambiente como `uvloop==... ; sys_platform != 'win32'`. Isso viabiliza a instalação nativa tanto em ambientes Linux/Docker quanto no Windows (onde `uvloop` é automaticamente ignorado sem quebrar o processo).
- **Janela de corte temporal (`--exclude-newer`)**: a compilação dos lockfiles adota corte temporal de segurança de aproximadamente 7 dias para mitigar riscos de supply chain de pacotes recém-publicados.
- O arquivo `requirements.txt` permanece como especificação de alto nível do projeto e ponto de entrada para plataformas gerenciadas (como a Discloud).
- Dependências obsoletas expurgadas (Bloco C2): 8 bibliotecas declaradas sem nenhum uso no código (`aiosqlite`, `syncedlyrics`, `pylrc`, `undetected-chromedriver`, `nest_asyncio`, `curl_cffi`, `emoji`, `regex`) foram removidas de `requirements.txt`, saneando a superfície de dependências e resolvendo o item KI-05 (ver [`known-issues.md`](known-issues.md)).

## 3. Configuração

```bash
cp .example.env .env
```

Se usar a pasta `.runtime/` (seção 4, "Pasta de execução local"), o bot lê `.runtime/.env`: copie para lá (`cp .example.env .runtime/.env`).

Edite o `.env` (se um valor tiver espaço, use aspas). **Nunca** versione o `.env`, o `config.json` nem
qualquer token (`.env` e `config.json` já são ignorados pelo git; nunca use `git add -f` neles).

### Precedência (`load_config` em `empiremuse/config_loader.py`)

Do menor para o maior peso — o último vence:

1. `DEFAULT_CONFIG` em `empiremuse/config_loader.py`;
2. variáveis de ambiente — **somente** as chaves de `DEFAULT_CONFIG`, `TOKEN`, `MONGO` e as que começam
   com `TOKEN_RESERVE_`, `TOKEN_RADIO_`, `TEST_GUILDS_` e `LAVALINK_NODE_`;
3. `config.json` na raiz (JSON simples `{"CHAVE": "valor"}`);
4. `.env` — **sobrescreve** todos os anteriores.

Depois da mescla, números e booleanos são convertidos. Os booleanos são convertidos via `bools` em
`empiremuse/config_loader.py` e aceitam `true`/`false`/`none` em qualquer caixa (`True`, `FALSE`, etc.);
apenas valores fora de `true`/`false`/`none` geram erro na inicialização citando a chave configurada.
As configurações numéricas `VOTE_SKIP_AMOUNT`, `HINT_RATE`, `DBCACHE_SIZE`, `PLAYLIST_CACHE_SIZE` e `MONGO_TIMEOUT`
possuem piso mínimo de `1`: valores informados iguais a `0` ou negativos são automaticamente elevados para `1`.
Valores de tipo incompatível em chaves inteiras geram erro explicativo na inicialização indicando a chave configurada.

### Variáveis essenciais

| Variável | Para quê |
|---|---|
| `TOKEN` | Um token do principal, obrigatório. Bots extras usam `TOKEN_RESERVE_<NOME>` ou `TOKEN_RADIO_<NOME>`, um token por variável (`rules/bot_tokens.py`). |
| `DEFAULT_PREFIX` | Prefixo dos comandos de texto (padrão `!!`). |
| `OWNER_IDS` | IDs dos donos, separados por `\|\|` (`BotCore.__init__` em `empiremuse/utils/client.py`). Os comandos de administração (`shell`, `hardreset`, `ytoauth`, `update`, `servers`, painel do dono, entre outros) valem só para estes IDs (`empiremuse/utils/owner_gate.py`); a equipe do aplicativo no Discord não passa. Preenchido sem nenhum ID válido (separador errado, como vírgula): nega todos e registra um ERROR na subida. Vazio: só o dono da aplicação de cada bot (aviso na subida). |
| `MONGO` | URL do MongoDB. **Vazio = TinyMongo local** em `local_database` sob o diretório de dados/runtime (configurável via `EMPIREMUSE_HOME`; `./local_database` por padrão em desenvolvimento). |
| `EMPIREMUSE_DATA_KEY` | Chave que cifra os tokens de terceiros guardados no banco (sessão do Last.fm, token do RPC, refresh token do YouTube), em AES-256-GCM ([ADR-0009](adr/0009-tokens-cifrados-no-banco.md)). Base64 de 32 bytes aleatórios: `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`. Mal formada, ou diferente da que cifrou o banco: o bot não sobe. Ausente: com qualquer token no banco o bot não sobe; sem nenhum (instalação nova), sobe com um ERROR e não guarda tokens. Um token que o bot não decifra nunca é apagado por uma gravação sem relação. Cifra também as filas salvas e as sessões do player no disco; sem ela, esses arquivos ficam em texto puro, com um WARNING na subida. As sessões no MongoDB, `saved_queues_v1` e o `player_sessions` antigo nunca são cifrados. **Antes de voltar a uma versão sem essa cifra, copie `saved_queues_json/` e `player_sessions_json/`**: ela não lê os arquivos cifrados e pode gravar por cima. Guarde a chave fora do banco e dos backups dele. |
| `EMPIREMUSE_DATA_KEY_OLD` | Só na troca de chave: a anterior, usada apenas para decifrar. A migração da subida recifra tudo com a atual e conta no log o que recifrou; com zero recifrados e zero ilegíveis nela e zero recifrados, ilegíveis e falhas na linha "Filas salvas e sessões no disco", apague a variável. |
| `EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE` | Só para recuperação ([ADR-0009](adr/0009-tokens-cifrados-no-banco.md), "Valor ilegível que trava a subida"). Com `1` (ou `true`), o bot sobe mesmo com tokens que nenhuma chave lê (chave perdida, valor corrompido): o ERROR da etapa "Chave dos dados" conta os valores por campo (`token`, `lastfm.sessionkey`, `refresh_tokens`), eles ficam no banco como estão e valem como ausentes. Sem ela, a subida recusa e diz o campo; a outra saída é esvaziar de propósito só o campo contado. Depois de recuperar de uma chave perdida, apague o documento `data_secrets_migrated` de `global.global` para a marca de migração ser regravada com a chave nova (seguro: com valor cifrado no banco e sem marca, texto puro continua sem valer). Padrão: desligada. |
| `EMPIREMUSE_DATA_LEGACY_PLAINTEXT` | Texto puro legado nos campos de token ([ADR-0009](adr/0009-tokens-cifrados-no-banco.md)): `auto` (padrão; a marca de migração cifrada decide se o banco ainda é legado) ou `off` (texto puro nunca vale e a migração nunca o cifra). Roteiro: suba com `auto` até o log da migração terminar sem "parou no teto", depois configure `off`. A troca para `off` é sem volta na prática: o texto puro que ainda restar deixa de valer e nunca é cifrado, então só troque depois desse log. Com `auto` fica o risco residual de quem escreve no banco repor uma marca "migrando" antiga. A subida loga o modo. |
| `MONGO_SSL_FIX` | Só para depuração: com `true` (também `1`, `yes`, `on`, sem diferenciar maiúsculas) desliga a validação do certificado TLS do `MONGO` (CWE-295) e registra um WARNING no startup, sem a URI. Vazio, ausente, `false` ou `0` mantêm a validação. Qualquer outro valor deixou de desligá-la. |
| `PLAYER_SESSIONS_MONGODB` | Guardar sessões de players no Mongo (exige `MONGO`). |
| `RUN_RPC_SERVER` / `PORT` | Liga a página de status e o WebSocket do RPC (tornado). O padrão é `false` (`DEFAULT_CONFIG` em `empiremuse/config_loader.py` e `.example.env`). Ligue `RUN_RPC_SERVER=true` só se for testar o RPC (com `PORT=6000`; a porta padrão é 6000); `ENABLE_RPC_AUTH` já vem `true` por padrão; mantenha-o assim e não exponha a porta publicamente (em ambientes compartilhados, mantenha a porta privada). |
| `RPC_SERVER_SECRET` | Segredo que o bot usa para se registrar no servidor RPC (cabeçalho X-RPC-Key). Vazio: o bot e o servidor RPC do mesmo processo usam um segredo gerado automaticamente a cada inicialização. Defina o MESMO valor nos dois lados quando o servidor RPC rodar em outra instância. Trate como senha e use wss://. |
| `RPC_ALLOWED_ORIGINS` | Origens de navegador autorizadas a abrir o WebSocket do RPC, separadas por vírgula (ex.: https://painel.exemplo.com). Vazio: só clientes sem cabeçalho Origin (app, bot) e a mesma origem do servidor são aceitos. |
| `WEB_BIND_ADDRESS` | Endereço de escuta do servidor web/RPC. 0.0.0.0 aceita conexões de qualquer interface (necessário em Docker e Pterodactyl); use 127.0.0.1 para aceitar apenas conexões locais ou um proxy reverso no mesmo host. Com 0.0.0.0 e ENABLE_RPC_AUTH=false, um aviso é registrado na inicialização. |
| `RUN_LOCAL_LAVALINK` | Inicia um Lavalink local (ver seção 5). |
| `AUTO_DOWNLOAD_LAVALINK_SERVERLIST` | Baixa a lista pública de Lavalink (ver seção 5). |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | Credenciais do app Spotify (*client credentials*). Sem elas, o suporte interno ao Spotify fica desativado (`BotPool.setup` em `empiremuse/utils/client.py`). |
| `LASTFM_KEY` / `LASTFM_SECRET` | Integração com o Last.fm (opcional). |
| `TEST_GUILDS_<NOME_DO_BOT>` | IDs de servidores de teste (separados por `\|\|`) para registrar comandos só neles (`BotPool.setup` em `empiremuse/utils/client.py`). |
| `SUPPORT_SERVER` | Convite do servidor de suporte exibido no `/about` e em mensagens de erro (padrão aponta para o EmpireHUB). Em instâncias próprias, altere para o seu servidor ou deixe vazio (`SUPPORT_SERVER=''`) para não exibir o link. |
| `REPORT_PROBLEM_URL` | Link do botão "Reportar um problema" no `/about` e nos erros inesperados (padrão: o contato dos Termos do EmpireMuse). Só `https`; em instâncias próprias, troque pela sua página ou deixe vazio para não exibir o botão. |
| `APP_DESCRIPTION` / `APP_TAGS` / `APP_DESCRIPTION_RESERVE` | Perfil da aplicação no Discord (descrição e até 5 tags de 20 caracteres, separadas por vírgula): cada bot grava o próprio ao iniciar, só se diferir. `APP_DESCRIPTION` vale para o bot principal (o do `TOKEN`) e `APP_DESCRIPTION_RESERVE` para todos os outros. Os dois textos aceitam `{prefix}`, `{bots}`, `{panel_url}`, `{support_url}` e `{main}` (nome do bot principal); a linha cujo marcador fica vazio sai e `\n` vale como quebra de linha; passou de 400 caracteres, é encurtada com um aviso. Vazio = não mexer no campo. |
| `ENABLE_JISHAKU` | Carrega o jishaku (execução de código e de shell pelo Discord, só para donos). Desligado por padrão (`false`); ligue só se precisar e confie em quem está em `OWNER_IDS`. O `shell` do owner roda com ambiente mínimo e devolve a saída mascarada só por DM. |
| `EMBED_COLOR` | Cor dos embeds (hex de 6 dígitos; padrão `8B5CF6`). Defina `EMBED_COLOR=none` para restaurar e utilizar a cor do cargo mais alto do bot no servidor. |
| `*_INTENT`, `MESSAGE_CONTENT_INTENT` etc. | Intents; os padrões estão em `DEFAULT_CONFIG` (`empiremuse/config_loader.py`). |

A lista completa, comentada, está em `.example.env`. O log (`LOG_LEVEL`, `LOG_COLOR`, `LOG_FILE`, `LOG_DEBUG_GUILDS`, `METRICS_INTERVAL`) é descrito no
[guia de logs](guides/logs.md): fora do Docker o arquivo diário `./.logs/disnake-AAAA-MM-DD.log` (UTC, podado por `LOG_RETENTION_DAYS`) vem ligado (`LOG_FILE=auto`).
`COMMAND_LOG=true` registra os comandos de usuários que não são donos, só com IDs e opções resumidas. Em instâncias
próprias (self-hosting), certifique-se de configurar `SUPPORT_SERVER` (com seu convite ou vazio) e `EMBED_COLOR`
conforme a identidade desejada.

### Retenção dos dados de um servidor (`GUILD_DATA_RETENTION_DAYS`, `GUILD_DATA_ERASE`)

Uma vez por dia, com todos os bots do pool prontos, o bot procura servidores com dados guardados e nenhum bot do pool (`utils/guild_retention.py`, regras em `rules/guild_retention.py`). Na primeira vez que vê a ausência ele grava uma marca em `global.guild_departures` (só a data e os ids dos bots do pool); um bot que entra de novo a tira. Trocar parte dos bots não mexe na contagem; ela só recomeça quando nenhum dos bots da marca está mais no pool. Um bot fora do ar nunca conta como ausência: enquanto um deles não sobe não há volta, e um aviso sai a cada 24 h sem nenhuma completa. A decisão está na [ADR-0010](adr/0010-retencao-dos-dados-de-servidor.md).

| Variável | Para quê |
|---|---|
| `GUILD_DATA_RETENTION_DAYS` | Dias sem nenhum bot até os dados vencerem: 90 por padrão, de 30 a 365. |
| `GUILD_DATA_ERASE` | `false` (padrão): só conta, com uma linha de totais no log, sem ids. `true`: apaga os vencidos, no máximo 20 por volta. Não dá para desfazer. Só uma instância por banco pode ter `true`: outra que divide um bot com ela apagaria servidores onde só os bots da primeira estão. |

Antes de apagar, cada bot pergunta ao Discord pelo servidor: só "não existe" ou "sem acesso" de todos vale. Mais de 20 vencidos que sejam mais da metade dos servidores com dados parece engano: nada é apagado e sai um `ERROR`. O que falhar fica com a marca, e a volta seguinte retoma. O teto de 20 é por volta, não por dia: cada reinício faz outra volta uns 10 minutos depois da subida. Cada servidor apagado deixa uma linha `guild_erasure` com o id dele, as contagens e `status=OK` ou `PENDING` (o que faltou fica para a próxima volta). Uma coleção do banco global que não está em nenhuma lista do código sai num aviso, só pelo nome.

- **Sai:** `servers`, `guilds` (global e de cada bot do pool), `radios`, `radio_stations`, `radio_favorites`, `radio_custom_favorites`, `playlist_covers`, o servidor em `cover_refs`, `cover_blocklist` e `cover_guilds`, e as sessões do player (MongoDB e disco).
- **Fica, e a Política de Privacidade precisa dizer:** `banned_guilds`, `premium`, o servidor bloqueado em `cover_guilds` e o primeiro servidor de uma capa bloqueada (registros de moderação e de apoio); o registro de uso e os logs têm prazo próprio.

**Antes de ligar `GUILD_DATA_ERASE`, leia os totais no log** de pelo menos uma volta (quantos servidores sem nenhum bot, quantos vencidos e quantos documentos) e confira se fazem sentido. **E limpe à mão o que a volta não alcança:**

1. As sessões do formato antigo, que nenhuma versão atual lê: o banco `player_sessions` do MongoDB (uma coleção por bot; não confunda com `player_sessions_json`, o atual) e os arquivos de `local_database/player_sessions/<id do bot>/`.
2. De um bot que saiu da configuração, que o pool não conhece mais: o banco `<id do bot>` (coleção `guilds`) e a coleção `<id do bot>` do banco `player_sessions_json`.
3. Com MongoDB, o que ficou em `local_database/` de quando o bot rodava sem ele: os documentos dos servidores. As sessões do player no disco a volta alcança.
4. De instalações antigas, as coleções `migration_backup` e `config_backup` do banco `global`.

### Músicas bloqueadas (aviso de direitos autorais)

O comando `bloqueio` (só prefixo, só dono, responde o bot principal) tira uma música do bot inteiro:

- `bloqueio adicionar LINK [copyright|illegal|other]`: mostra título, artista, ID e ISRC e pede confirmação. Ao confirmar, a música é pulada onde estiver tocando (um player pausado continua pausado, na próxima). A resposta diz quantos players pularam e quantos não responderam; para estes, use o comando de novo.
- `bloqueio remover LINK` ou `bloqueio remover ID`: o ID é o da lista. Use-o quando o site já tirou a música do ar. Se outro registro tem o mesmo ISRC, a resposta diz que a música continua bloqueada.
- `bloqueio lista`: as 20 mais recentes e o total.

**O que é bloqueado:** só o ID exato (fonte e identificador) e, quando a faixa traz um, o ISRC. Título e artista nunca contam. O ISRC só entra na lista quando vem do Spotify, Deezer, TIDAL ou Apple Music; no SoundCloud quem envia a faixa o escreve, e um falso bloquearia a música de outra pessoa. O YouTube não o informa: bloqueie o link de cada site citado no aviso. No SoundCloud o ID é `soundcloud:<perfil>/<faixa>`, do link público: se a faixa mudar de endereço, bloqueie o novo. Um link direto para um arquivo de áudio é recusado, porque o endereço pode trazer uma assinatura e outro parâmetro o mudaria.

**Onde vale:** pedidos, playlists, filas salvas, autoplay, estações, repetição, "voltar" e a retomada depois de um reinício. Quando o bot escolhe o áudio de uma música do Spotify ou do Last.fm e ele é um vídeo bloqueado, ela também é pulada. **Num nó com a fonte do Spotify (LavaSrc)** quem escolhe o vídeo é o nó, e o bot só vê o ID do Spotify: bloqueie também o link do Spotify (a resposta do comando lembra). Quem pede recebe "Esta música não está disponível no EmpireMuse.", sem o motivo.

**Fora do alcance:** a rádio ao vivo (ICY). O fluxo não diz o ID da música que toca; para ela, bloqueie ou troque a estação.

**Sem o banco na subida** o bot toca tudo, avisa no log (`Músicas bloqueadas: a lista ainda não foi lida`) e tenta de novo a cada minuto; quando a lista chega, as bloqueadas que tocam são puladas. Se o nó de áudio não responde qual é o áudio de uma faixa, ela toca e sai um aviso. O log leva só IDs; do SoundCloud e do Bandcamp, em que o ID tem o nome da música, só o nome do site. O `hardreset` e a retenção de servidores não apagam a lista.

### Suporte e Códigos de Erro (`ERR-XXXXXX`)

Em caso de exceções inesperadas em comandos de barra ou prefixados, mensagens da Jukebox (`on_jukebox_message`), eventos de reprodução (`LavalinkPlayer`), painel do dono e na página de erro 500 do painel web, o bot gera um código de identificação único de 6 caracteres hexadecimais no padrão `ERR-XXXXXX` (via `new_error_code` em `empiremuse/rules/error_code.py` usando `secrets.token_hex`, com geração segura garantida por `safe_error_code`). O detalhe técnico da exceção e o traceback completo são registrados unicamente no log do servidor (o webhook de erros, se configurado, recebe só o tipo da exceção e o código); o usuário recebe apenas uma mensagem genérica neutra com o código para informar ao suporte.

Para investigar uma falha reportada cruzando o código:
- **Log em arquivo**: O log em arquivo vem ligado fora do Docker (`LOG_FILE=auto`); `ENABLE_LOGGER=true` é só o sinônimo legado de `LOG_FILE=on`, e no Docker é preciso `LOG_FILE=on` e um volume. Fica em `RUNTIME_DIR/.logs/disnake-AAAA-MM-DD.log` (sob `EMPIREMUSE_HOME` ou diretório atual), um arquivo por dia em UTC. É gravado em append (`DailyRetentionFileHandler` em `empiremuse/utils/file_log.py`) e arquivos com mais de `LOG_RETENTION_DAYS` (183 por padrão) são podados pelo nome; `LOG_RETENTION_HOLD=true` suspende a poda (ver o [guia de logs](guides/logs.md)), então os códigos `ERR-XXXXXX` sobrevivem a uma reinicialização. O log redige o token das URLs de webhook (`/api/webhooks/<id>/***`) na mensagem e no traceback; a pasta `.logs` é criada com modo `0o700` e o arquivo com `0o600` (ignorado onde o SO não suporta, como no Windows). Mesmo assim, não compartilhe o arquivo sem revisá-lo.
- **Webhook de erros (recomendado para histórico)**: Para reter o histórico persistente entre reinicializações, recomenda-se configurar `AUTO_ERROR_REPORT_WEBHOOK` para o envio automático de relatórios mínimos (só o tipo da exceção e o código `ERR-XXXXXX`, de todo remetente: comandos, jukebox e reprodução; sem traceback, nomes, IDs nem conteúdo de pedido), ou `ERROR_REPORT_WEBHOOK` para exibir o botão manual "Reporte esse erro" aos usuários (o texto livre do próprio membro vai sem autor, ícone nem servidor).

## 4. Como rodar

```bash
source .venv/bin/activate
python -m empiremuse
```

O comando canônico de execução é `python -m empiremuse` (via módulo `empiremuse.__main__`). O arquivo `main.py` na raiz do repositório funciona como atalho direto (`python main.py`).

### Diretório de execução e dados (`EMPIREMUSE_HOME`)

Por padrão, o diretório de dados em tempo de execução (`RUNTIME_DIR` em `empiremuse/paths.py`) corresponde a `.runtime/` na raiz do projeto quando essa pasta existir, ou ao diretório atual de trabalho (`Path.cwd()`) caso contrário. Para isolar ou direcionar os arquivos de estado do processo (banco de dados local `local_database/`, binários e arquivos do Lavalink local `Lavalink.jar`, `application.yml`, diretório `plugins/`, arquivos de log `.logs/`, `lavalink.ini` e `auto_lavalink.ini`) para outro caminho arbitrário, defina a variável de ambiente `EMPIREMUSE_HOME`:

```bash
export EMPIREMUSE_HOME=/caminho/para/dados
python -m empiremuse
```

### Pasta de execução local (`.runtime/`)

Para manter a raiz do repositório limpa durante o desenvolvimento local sem precisar definir variáveis de ambiente a cada sessão:

- Crie a pasta `.runtime/` na raiz do repositório e restrinja as permissões (`mkdir .runtime && chmod 700 .runtime`).
- Com `.runtime/` presente, o bot passa a gravar ali todos os dados de execução, bancos locais (`local_database/`), caches, logs (`.logs/`), sincronização de comandos e binários do Lavalink e do Java (`.java/`, `plugins/`, `Lavalink.jar`, `application.yml`). Na subida, o bot registra no log qual pasta de execução escolheu.
- Os arquivos `.env` e `config.json` também ficam em `.runtime/` (ex.: `.runtime/.env` e `.runtime/config.json`). Os composes de `deploy/` são de deploy e continuam lendo o `.env` da raiz, enquanto o bot em desenvolvimento lê `.runtime/.env`.
- No modo `.runtime`, os comandos do bot que atualizam ou exportam o código pelo Git não funcionam; use o `git` direto no terminal.
- A pasta `.runtime/` nunca vai para a Discloud nem para a imagem Docker, pois está incluída nos arquivos de ignorar (`.gitignore`, `.dockerignore` e `.discloudignore`).
- A variável `EMPIREMUSE_HOME`, se definida, tem precedência sobre `.runtime/`.
- Sem a pasta `.runtime/` (e sem `EMPIREMUSE_HOME`), o comportamento antigo continua valendo: o bot utiliza a pasta atual de trabalho.

Na primeira execução:

- os comandos de barra são sincronizados com o Discord (`AUTO_SYNC_COMMANDS`, padrão `true`) e o estado
  fica em `.app_commands_sync_data/` sob o diretório de dados — o bot compara com o que está publicado e só envia se algo mudou; o comando de entrada da Activity (tipo 4) é sempre preservado e a marca só é gravada depois de o Discord confirmar (`empiremuse/utils/command_sync.py`). Com Activities ligado, não volte para uma versão sem esse módulo, que não conhece o comando de entrada; se for inevitável, defina antes `AUTO_SYNC_COMMANDS=false` e não use o `recarregar` do dono nela, porque ele sincroniza mesmo com a opção desligada;
- sem `MONGO`, a pasta `local_database/` é criada no diretório de dados (`empiremuse/utils/db.py`);
- com `RUN_RPC_SERVER=true`, a página de status responde em `http://localhost:<PORT>/`.

Pare com `Ctrl+C`. O `jishaku` só é carregado com `ENABLE_JISHAKU=true` (`load_jishaku_if_enabled` em `empiremuse/utils/client.py`, desligado por padrão) e serve para depuração interativa por donos. Ao carregá-lo, o bot define `JISHAKU_MASK_SECRETS=true`, `JISHAKU_DM_ONLY=true` e `JISHAKU_OWNER_IDS` com os IDs de `OWNER_IDS` (o dono do aplicativo precisa estar na lista). Com `OWNER_IDS` vazio o jishaku não é carregado (aviso no log). O operador pode sobrescrever `JISHAKU_MASK_SECRETS` e `JISHAKU_DM_ONLY` pelo ambiente. Os tracebacks voltam por DM.

### 4.1 Instalar o `uv`

Instale o `uv` pelo gerenciador de pacotes do sistema, pelo `pipx` (`pipx install uv`) ou baixando o binário da [página de releases do uv](https://github.com/astral-sh/uv/releases) e conferindo o checksum publicado ao lado dele. Evite os instaladores que baixam e executam um script de uma vez só (por pipe): eles rodam código remoto sem você conferir.

### 4.2 Rodar sem container (não recomendado)

O modo recomendado é o Docker ([`deploy/README.md`](../deploy/README.md)). Para quem não pode ou não quer usar container, os scripts de [`deploy/local/`](../deploy/local/) fazem o mesmo caminho da seção 2 num só passo:

```bash
sh deploy/local/run.sh        # Linux e macOS
deploy\local\run.bat         # Windows
```

O script confere que não está rodando como root (no Windows, como Administrador) e que o `uv` existe, instala o Python 3.14 pelo `uv`, cria o `.venv`, instala as dependências do `requirements-lock.txt` com verificação de hash e inicia o bot pela raiz do repositório. Ele não instala o `uv`, não baixa nada além do Python 3.14 (instalado pelo próprio `uv`), não pede privilégio elevado e nunca lê, mostra nem copia o `.runtime/.env`; só avisa se o arquivo não existir ou se grupo e outros puderem lê-lo (`chmod 600 .runtime/.env`). Se já existir `.env`, `config.json` ou `local_database/` na raiz, o script não cria `.runtime/` e segue usando a raiz, para não trocar os dados de uma instalação antiga. Um `.venv` com Python diferente de 3.14 faz o script parar pedindo para apagá-lo (ele nunca apaga sozinho). O Java e o Lavalink são baixados pelo próprio bot, com SHA-256 fixo (seção 5).

Com banco MongoDB, suba só o banco com `docker compose -f deploy/docker-compose.deps.yml up -d` ([`docker.md`](guides/docker.md), seção 3.2) e use o host `127.0.0.1` no `MONGO`. Sem `MONGO`, o bot usa o banco local. O `update` usa o modo `git` quando o código vem de um clone comum (a pasta `.git` é um diretório; numa git worktree ela é um arquivo e o modo cai em `manual`); fora disso, o bot só informa a versão nova.

## 5. Lavalink (servidor de áudio)

O bot **não toca áudio sozinho**: precisa de pelo menos um node Lavalink (v3 ou v4) ou NodeLink. As fontes
de nodes são somadas (`BotPool.setup` em `empiremuse/utils/client.py`):

| Opção | Como usar |
|---|---|
| **`lavalink.ini`** | Copie [`deploy/lavalink.ini.example`](../deploy/lavalink.ini.example) para `lavalink.ini` na pasta de execução (`.runtime/lavalink.ini` ou raiz, ignorado pelo Git). Cada seção é um node (`host`, `port`, `password`, `secure`, `region`, `search_providers`, …). Use `%%` para escrever `%` em valores. Só é lido quando `AUTO_DOWNLOAD_LAVALINK_SERVERLIST` é falso (`BotPool.setup` em `empiremuse/utils/client.py`). |
| **`LAVALINK_NODE_<N>`** | Variável (ou chave do `.env`) com um JSON por node, p.ex. `LAVALINK_NODE_1='{"identifier": "meu", "host": "...", "port": 443, "password": "...", "secure": true}'`. O JSON é usado como está, sem valores padrão: informe `identifier`, `host`, `port` e `password` (`BotPool.setup` e `BotPool.check_node` em `empiremuse/utils/client.py`). |
| **Lavalink local** | `RUN_LOCAL_LAVALINK=true`, ou nenhum node configurado (`BotPool.setup` em `empiremuse/utils/client.py`). Baixa `Lavalink.jar`, `application.yml` e plugins com verificação rigorosa de integridade via SHA-256 no download. Por padrão, `LAVALINK_FILE_URL` fica vazio no `.env`, o que seleciona automaticamente o espelho oficial correspondente à versão do código ([EmpireCommunity/EmpireMuse-LL-binaries](https://github.com/EmpireCommunity/EmpireMuse-LL-binaries) release `0.0.5` com Lavalink oficial 4.2.2, plugins espelhados e o plugin Soundy (SoundCloud); constantes em `empiremuse/utils/branding.py`; o `application.yml` traz o cliente TV, OAuth desligado por padrão e log de `YoutubeOauth2Handler` em WARN). Se `LAVALINK_FILE_URL` contiver uma URL oficial de versão anterior do espelho, o bot atualiza sozinho para a versão atual com aviso no log. Para usar um jar próprio ou hospedagem customizada, o endereço exige obrigatoriamente HTTPS (`https://`) e a definição de `LAVALINK_FILE_SHA256`. Preserva `application.yml` personalizado existente (substituindo apenas versões oficiais conhecidas como 0.0.1 e 0.0.2). Baixa o JDK se não houver Java 17+. Requer rede e a RAM definida em `LAVALINK_RAM_LIMIT` (MB). O node se chama `LOCAL` e escuta em `127.0.0.1:${SERVER_PORT:-8090}`. |
| **Lista pública** | `AUTO_DOWNLOAD_LAVALINK_SERVERLIST=true` baixa a lista de nodes públicos (`get_lavalink_servers`, com `LAVALINK_SERVER_LIST` como alternativa; o padrão é `data/lavalink_servers.ini` do repositório, `LAVALINK_SERVER_LIST_URL` em `empiremuse/utils/branding.py`). Nodes públicos são instáveis e não devem ser usados com dados sensíveis. |

A lista baixada é validada (status 200 e formato INI com `host`, `port` e `password` em cada seção; `empiremuse/utils/music/lavalink_server_list.py`). Se o download falhar ou a resposta for inválida, o bot usa o arquivo local `data/lavalink_servers.ini`.

Dica: em máquinas de desenvolvimento, `RUN_LOCAL_LAVALINK=true` é o caminho mais previsível; os arquivos
baixados (`Lavalink.jar`, `application.yml`, `plugins/`, `.tempjar/`, `.java/`) ficam no diretório de dados em execução (`RUNTIME_DIR`) e não devem
ser commitados.

## 6. Testes e ferramentas

Os testes automatizados ficam em `tests/` e cobrem identidade de marca (`tests/brand/test_branding.py`, `tests/brand/test_identidade_visual.py`), validação de listas de servidores Lavalink, filtros de URLs, a suíte completa do painel web (`tests/panel/`) e caracterização de canais de pedidos (`tests/cogs/test_canal_de_pedidos_*.py`). O `pyproject.toml` define a configuração do pytest, da medição de cobertura (`pytest-cov`) e do linter/formatador `ruff`.

As subpastas são organizadas por domínio: `audio/` (Lavalink, JDK, YouTube, Spotify), `brand/`, `cogs/`, `config/`, `deploy/`, `panel/`, `persistence/` (sessões, fila salva, skins, caches, db.py), `pool/`, `repo/` (layout da raiz e ignores), `rules/`, `runtime/` (paths e .runtime/), `serialization/`, `web/` (RPC/WebSocket) e `support/` (helpers compartilhados e raiz.py). O arquivo vai para a pasta do módulo de produção que ele testa e o nome de arquivo não leva fase nem etapa.

Política: lint, smoke e a suíte completa rodam no CI e não se repetem localmente; "pronto" é CI verde. Rode localmente só o que o CI/CD e o bot ECC Tools não cobrem. Os comandos abaixo servem para diagnóstico pontual.

```bash
uv pip install --require-hashes -r requirements-dev-lock.txt # pytest, pytest-asyncio, pytest-cov, ruff, mypy e jsonschema (valida as respostas da API contra docs/api/openapi.yaml)
.venv/bin/python -m pytest               # executa a suíte de testes (Windows: .venv\Scripts\python -m pytest)
.venv/bin/python -m pytest --cov         # executa testes medindo a cobertura de código
.venv/bin/ruff check .                   # verificação estática de linting
.venv/bin/ruff format --check .          # verificação de conformidade de formatação
.venv/bin/ruff format .                  # formatação automática de arquivos
.venv/bin/mypy                           # verificação estática de tipos
```

#### Testes de integração do Mongo (`-m integration`)

`tests/persistence/test_mongo_integracao.py` roda o `MongoDatabase` contra um `mongod` real e descartável (round trip, apagar dados, retenção dos servidores, lista de banidos e registro de uso). Sem `MONGO_TEST_URI` o módulo é pulado; o CI sobe um serviço `mongo:8.0.38` e falha se algum desses testes não passar. Para rodar localmente:

```bash
cid=$(docker run --rm -d -p 127.0.0.1:27018:27017 mongo:8.0.38@sha256:d97fea17ccb8d004cd137be8dab54d70d0df11be69c9f422aefe4484c8414ab7) && {
  timeout 60 sh -c "until docker exec $cid mongosh --quiet --eval 'db.adminCommand({ping: 1})' >/dev/null 2>&1; do sleep 1; done" \
    && MONGO_TEST_URI=mongodb://127.0.0.1:27018 .venv/bin/python -m pytest -m integration -rA
  docker stop "$cid"
}
```

O contêiner não tem nome fixo e usa a porta 27018: se o `docker run` falhar (porta ocupada, por exemplo), nada mais roda e nenhum Mongo existente é usado nem parado. O `timeout 60` espera o `mongod` responder ao `ping` antes do pytest, como o health check do CI.

`MONGO_TEST_URI` só vale com `mongodb://` e todos os hosts locais (`localhost`, `127.0.0.1`, `::1`); qualquer outro host faz o teste falhar. Nunca aponte para o `MONGO` do `.env`: o banco `global` de produção guarda refresh tokens. Cada teste usa um banco de nome único e o apaga no fim.

### Status das ferramentas no projeto:

| Ferramenta | Status | Uso |
|---|---|---|
| `ruff` | **Ativo** | Linter e formatador configurado em `pyproject.toml` (target Python 3.14, line-length 120, regras `E4`, `E7`, `E9`, `F`). |
| `pytest` + `pytest-asyncio` + `pytest-cov` | **Ativo** | Testes por risco (ver `.claude/rules/empiremuse/testing.md`); piso de cobertura no `pyproject.toml` (`fail_under`, nunca cai) e meta de 70%. |
| `compileall` | **Ativo** | Validação sintática e compilação de bytecode (`python -m compileall -q main.py empiremuse`). |
| `mypy` | **Ativo** | Checagem estática de tipos configurada em `pyproject.toml` (target Python 3.14, baseline gradual com checagem ativa em `empiremuse.rules.*`). |
| `uv` | **Ativo** | Gerenciamento de dependências e arquivos de lock universais com integridade estrita via hash (`requirements-lock.txt` e `requirements-dev-lock.txt`). |

### Regeneração e sincronia dos lockfiles

Caso dependências sejam alteradas em `requirements.txt` ou `requirements-dev.txt`, os lockfiles devem ser regerados a partir da raiz com resolução universal e corte temporal de segurança utilizando `uv==0.13.5`:

```bash
# Fixa o uv na versão da CI (0.13.5, com hashes)
python -m pip install --require-hashes -r .github/ci-uv-requirements.txt
uv --version  # deve imprimir uv 0.13.5

# Lock universal de produção
uv pip compile --generate-hashes --universal --exclude-newer 2026-10-20T00:00:00Z --exclude-newer-package yt-dlp=2026-10-26T22:30:00Z --exclude-newer-package certifi=2026-10-23T12:00:00Z --exclude-newer-package brotli=2026-10-22T15:00:00Z --exclude-newer-package brotlicffi=2026-10-22T17:00:00Z --exclude-newer-package tornado=2026-11-09T21:10:00Z --exclude-newer-package dnspython=2026-11-03T23:57:00Z requirements.txt -o requirements-lock.txt

# Constraints do backend de build (setuptools, por versão e hash; vale para os sdists do lock)
uv pip compile --generate-hashes --universal --exclude-newer 2026-10-20T00:00:00Z build-constraints.in -o build-constraints.txt

# Lock universal de desenvolvimento
uv pip compile --generate-hashes --universal --exclude-newer 2026-10-20T00:00:00Z --exclude-newer-package pytest-asyncio=2026-11-01T18:27:00Z requirements-dev.txt -o requirements-dev-lock.txt
```

> O pin do `build-constraints.txt` vale no momento em que a roda do sdist é construída. O uv reaproveita do cache uma roda já construída sem olhar o constraint; por isso o Docker constrói com `--no-cache`, e numa máquina que já construiu o `tinydb-serialization` antes desta mudança é preciso limpar uma vez (`uv cache clean tinydb-serialization`; `--refresh` não resolve). O CI não persiste o cache do uv entre execuções, e o passo que adultera o hash usa `--no-cache` de propósito.
>
> Se o lock de produção usar `--exclude-newer-package setuptools=...`, repita a mesma isenção no `uv pip compile` de `build-constraints.in`; senão o `build-constraints.txt` fica com uma versão diferente da que o lock resolve. Um pacote sdist novo em qualquer dos dois locks (sem wheel) só entra depois de o backend dele ser pinado em `build-constraints.in` e de o pacote entrar na lista permitida do passo "Locks só têm sdist na lista permitida" do `ci.yml`.

#### Justificativa das isenções pontuais de corte temporal

A regra padrão de corte temporal (`--exclude-newer 2026-10-20T00:00:00Z`, o mesmo nos dois locks) previne ataques de supply chain exigindo que pacotes tenham pelo menos 7 dias de maturação pública no PyPI. Sete exceções temporárias, seis no lock de produção e uma no de desenvolvimento, com datas fixas no passado, foram homologadas:
- **`yt-dlp` (2026.10.26, corte `2026-10-26T22:30:00Z`)**: exceção temporária necessária para acompanhar atualizações contínuas de cifragem e contorno anti-bot do YouTube;
- **`certifi` (2026.10.23, corte `2026-10-23T12:00:00Z`)**: versão atualizada exigida como requisito estrito de dependência do `yt-dlp` (remove as raízes emSign da CA eMudhra);
  O `certifi` do lock é também a **referência de confiança TLS da imagem Docker** (o Debian e a JRE só podem confiar em raízes que ele tem; `scripts/check_ca_trust.py` no build). Por isso ele precisa andar: **suba o certifi a cada release dele** (respeitando os 7 dias de maturação, com uma exceção pontual de corte como esta) quem estiver preparando o próximo release do bot, e confira o log do passo de CAs do build. Um certifi velho não gera sinal sozinho: quando um servidor (Discord, YouTube, Mongo Atlas) migrar para uma raiz que o Mozilla adicionou depois, a validação passa a falhar. Se uma raiz usada por eles **sumir** do certifi, o Python deixa de validar e o smoke TLS do CI (`scripts/TlsCheck.java`) acusa o lado Java; suba o certifi se a raiz voltou, ou migre o servidor, e nunca reabilite a raiz no Debian à mão.
- **`brotli` (1.2.1, corte `2026-10-22T15:00:00Z`)**: versões anteriores continham vulnerabilidades conhecidas em rotinas de descompressão (PYSEC-2026-4322 e PYSEC-2026-4323); a versão 1.2.1 corrige falhas de segurança prévias;
- **`brotlicffi` (1.2.1.0, corte `2026-10-22T17:00:00Z`)**: bindings CFFI correspondentes à biblioteca brotli atualizada;
- **`pytest-asyncio` (1.4.1.post1, corte `2026-11-01T18:27:00Z`, só no lock de desenvolvimento)**: versão publicada em 2026-11-01, já com mais de 7 dias; o corte fica logo após o último arquivo do release; sem dependências novas, e a post1 retira o limite superior `pytest<10` (agora `pytest>=8.4`), sem efeito no lock (pytest 9.1.1);
- **`tornado` (6.6.1, corte `2026-11-09T21:10:00Z`)**: correção do alerta #6 do Dependabot (versões `<= 6.6.0`, severidade baixa); o release saiu em 2026-11-09, depois do corte geral, e o corte fica logo após o último arquivo dele. Substitui a isenção anterior da 6.6 (alertas #2, #3 e #4);
- **`dnspython` (2.9.2, corte `2026-11-03T23:57:00Z`)**: correção do alerta #5 do Dependabot (versões `< 2.9.2`, severidade alta, dependência de runtime); o release saiu em 2026-11-03, depois do corte geral, e o corte fica logo após o último arquivo dele;
- **Timestamps fixos no passado**: cada isenção é fixada em um instante passado, logo após o último arquivo do release travado, evitando o risco de que datas futuras quebrem a sincronia da CI caso novos releases saiam antes da virada do corte;
- **Isenção dispensa a maturação de 7 dias**: uma isenção pontual libera uma versão mais nova que o corte geral sem esperar os 7 dias de maturação, como no `tornado` 6.6.1; por isso só entra com justificativa (alerta de segurança ou requisito estrito de outro pacote) e registrada aqui;
- **Validade da isenção**: quando o `--exclude-newer` geral passar da data de uma isenção, a isenção não faz mais efeito; remova-a do `uv pip compile`, desta lista e do passo de CI que regera os locks, e regere o lock;
- **Diretriz para alertas e releases**: alerta do Dependabot → regerar o lock com isenção pontual (`--exclude-newer-package`) do pacote corrigido; a cada novo release do bot → mover o `--exclude-newer` geral para ~7 dias antes da data de release;
- **Versão do `uv`**: os lockfiles são regerados compulsoriamente com `uv==0.13.5` (versão fixada na esteira de CI), garantindo estabilidade e determinação dos hashes em qualquer plataforma.

A esteira de integração contínua (CI) em `.github/workflows/ci.yml` executa automaticamente em todos os pushes e PRs para a branch `main`:
1. `Verificar integridade e sincronia dos lockfiles` (regera os locks e valida com `git diff --exit-code`);
2. `ruff check .` (linting);
3. `ruff format --check .` (formatação);
4. `python -m compileall -q main.py empiremuse` (validação de compilação de bytecode);
5. `mypy` (verificação estática de tipos, não-bloqueante via `continue-on-error`);
6. `pytest -q --cov --cov-report=term-missing:skip-covered` (execução da suíte de testes com validação de cobertura mínima configurada no `pyproject.toml`).

Convenções de código adicionais: `.claude/rules/empiremuse/python-disnake.md`.

## 7. Regenerar o pacote ECC dos agentes Antigravity

O pacote ECC (regras, workflows, skills e agentes) usado pelos agentes Antigravity fica em `./.agents/`
e é gerado pelo instalador do plugin ECC. Para atualizá-lo, a partir da **raiz do repositório**:

```bash
ls ~/.claude/plugins/cache/ecc/ecc/                  # descubra a versão instalada
node ~/.claude/plugins/cache/ecc/ecc/<versão>/scripts/install-apply.js --target antigravity python
```

- Use `--dry-run` antes para ver o plano sem copiar arquivos.
- O argumento final (`python`) escolhe a linguagem; o alvo `antigravity` grava em `./.agents/`
  (`node …/install-apply.js --help` lista os alvos).
- Regras do Claude Code ficam em `.claude/rules/ecc/` (alvo `claude-project`). Revise o diff antes de
  commitar e não misture a atualização do ECC com mudanças de código.

## 8. Workspace multipasta e repositórios irmãos

Os ecossistemas satélites do bot **não são submódulos**: são clones independentes, **irmãos** do repositório principal, na raiz do workspace:

```text
<raiz-do-workspace>/
├── EmpireMuse/              # este repositório
├── EmpireMuse-LL-binaries/  # binários e plugins do Lavalink
├── EmpireMuse-RPC-app/      # aplicativo de presença rica (RPC) para desktop
└── EmpireMuse-jishaku/      # fork do jishaku para o disnake
```

- **Clonar os irmãos** (a partir da raiz do workspace, ao lado de `EmpireMuse/`). Para abrir o `EmpireMuse.code-workspace` os três precisam estar clonados; sem o workspace, clone só os que for usar:
  ```bash
  git clone https://github.com/EmpireCommunity/EmpireMuse-LL-binaries.git
  git clone https://github.com/EmpireCommunity/EmpireMuse-RPC-app.git
  git clone https://github.com/EmpireCommunity/EmpireMuse-jishaku.git
  ```
  A CI não baixa os irmãos e os testes que dependem deles são pulados automaticamente (hoje, só os que leem o `rpc_client.py` do app desktop).
- `EmpireMuse.code-workspace`: arquivo na raiz do repositório que mapeia `.` (o EmpireMuse) e `../EmpireMuse-LL-binaries`, `../EmpireMuse-RPC-app` e `../EmpireMuse-jishaku`.
- **Isolamento e ignorados**: `worktrees/`, `.arquivo/` e `.local/` são ignorados no `.gitignore`, excluídos de builds no `.dockerignore` e omitidos das métricas de cobertura no `pyproject.toml`.
- **Desempenho da IDE**: o workspace configura exclusões de indexação e busca (`search.exclude`) para pastas pesadas ou locais como `.venv`, `.java`, `local_database`, `worktrees`, `.arquivo` e `.local`.

## 9. Padrão de Git Worktrees e Isolamento de Branches

Para permitir o trabalho paralelo e simultâneo de múltiplos agentes autônomos e desenvolvedores sem colisão de estado ou sujeira no ambiente, o projeto adota compulsoriamente o padrão de **Git Worktrees**:

### Diretrizes de Isolamento
- **Árvore principal intocável**: A árvore de trabalho principal (a pasta do clone principal) permanece **permanentemente na branch `main`**. Desenvolvedores e agentes **NUNCA** devem trocar de branch na raiz da árvore principal (`git checkout <branch>` ou `git switch <branch>`).
- **Diretório `worktrees/`**: Todas as branches de novas funcionalidades (`feat/*`), correções (`fix/*`), refatorações (`refactor/*`) ou tarefas paralelas devem ser desenvolvidas em worktrees dedicadas criadas dentro de `worktrees/` (exemplo: `worktrees/fix-nome-da-tarefa`). Esse diretório é estritamente ignorado no `.gitignore`, no `.dockerignore` e nas métricas de cobertura.

### Ciclo Operacional

1. **Criar a worktree a partir da `main` atualizada**:
   ```bash
   git fetch origin main
   git worktree add worktrees/<nome-da-branch> -b <nome-da-branch> origin/main
   ```

2. **Desenvolvimento e testes**:
   Navegue até a worktree correspondente (`cd worktrees/<nome-da-branch>`). Todo o desenvolvimento, execução de testes e commits acontecem exclusivamente dentro da pasta da worktree. O ambiente virtual `.venv` da raiz pode ser utilizado diretamente (`../../.venv/bin/python -m pytest`).

3. **Limpeza pós-merge**:
   Após o término da demanda, abertura do Pull Request e conclusão do merge na `main` pelo MAESTRO, remova a worktree e sincronize o repositório a partir da raiz:
   ```bash
   git worktree remove worktrees/<nome-da-branch>
   git branch -d <nome-da-branch>
   git worktree prune
   ```


