# Emojis do Bot

Os botões, menus e mensagens do EmpireMuse usam ícones próprios (plataformas de música, controles do player, fila). Como o bot pode rodar em qualquer servidor, esses ícones são **emojis de aplicação**: imagens que ficam na aplicação do bot no Discord e valem em qualquer servidor, sem precisar de convite nem de permissão de emoji.

---

## 1. Como Funciona

1. Ao ficar pronto, **cada bot do pool**, incluindo os só-rádio, envia para a **própria aplicação** no Discord as imagens da pasta `assets/emojis/*.png` que ainda não existem lá.
2. Isso acontece uma vez por inicialização do processo e é seguro repetir: um emoji que já existe com o mesmo nome é usado como está, e o bot **só cria o que falta**. Ele nunca apaga nem altera nenhum emoji da aplicação, nem os que não são dele.
3. Cada mensagem usa os emojis do bot que a envia: um emoji de aplicação só aparece quando quem manda a mensagem é a própria aplicação.

Os arquivos precisam ser PNG (ou GIF animado) de 128×128 com até 256 KiB e constar no `assets/SHA256SUMS`; um arquivo ausente, inválido ou com hash diferente não é enviado, e o bot registra um aviso.

### Reserva em Unicode

Enquanto os emojis não terminam de subir, ou quando um deles não pôde ser criado (arquivo ausente, falta de permissão, limite de envio da API), o bot usa o **emoji Unicode** equivalente no lugar. Nada quebra: o ícone original aparece assim que o emoji de aplicação existir.

A aplicação do Discord comporta até 2000 emojis; o EmpireMuse usa no máximo 64.

---

## 2. Trocar um Ícone (`emojis.json`)

O dono pode trocar os ícones das plataformas de música por outros emojis com um arquivo `emojis.json` em `RUNTIME_DIR` (ou na raiz do projeto), por exemplo:

```json
{
  "music_sources": {
    "youtube": "<:meu_youtube:123456789012345678>",
    "spotify": "<:meu_spotify:123456789012345679>"
  }
}
```

As chaves são os nomes das fontes (`youtube`, `soundcloud`, `spotify`, `deezer`, `applemusic`, `twitch`, `jiosaavn`, `tidal`, `youtubemusic`, `last.fm`, `bandcamp`). O valor do `emojis.json` **vence** o emoji de aplicação e a reserva Unicode. Hoje só a chave `music_sources` é lida.

---

## 3. Capa da Playlist como Ícone (`plc_*`)

Nos selects de playlist da Jukebox (canal da Jukebox, painel com 2+ players, menu do `/play` e o filtro por gênero), cada playlist pode
mostrar a **capa** dela como ícone: um emoji de aplicação redondo, com aro violeta, de nome `plc_` + 20 caracteres hexadecimais.

- **O que são:** emojis de aplicação criados pelo próprio bot, um por capa e por aplicação do pool (a mesma capa em dois servidores é um
  emoji só). O nome sai da imagem, nunca de texto de usuário. Os emojis estáticos do bot (seção 1) nunca são tocados.
- **Ordem do ícone:** a capa deste bot, depois o ícone Unicode escolhido para a playlist e, por fim, o emoji da plataforma. Com
  `PLAYLIST_COVER_OVER_ICON=false`, o ícone da playlist vem antes da capa. A tela nunca espera a capa: na primeira vez sai a reserva, e a
  capa aparece ao reabrir o select depois de alguns minutos.
- **Plataformas:** YouTube e YouTube Music, Spotify, Deezer e SoundCloud (links de playlist completos; link curto não tem capa). No
  YouTube, a capa é a miniatura do primeiro vídeo (a consulta de playlist não é documentada pelo Google).
- **Spotify:** ligado por decisão do dono, que aceitou o risco. Os termos do Spotify não permitem recortar a capa nem pôr nada por cima
  dela, e pedem atribuição (link de volta e o logo); o ícone recorta a capa em círculo e põe o aro violeta, e o select não leva
  atribuição. A consulta de capa usada (o oEmbed do Spotify) não documenta playlist e pode parar de funcionar sem aviso: aí as playlists
  do Spotify ficam no ícone da playlist ou no da plataforma. A imagem só é baixada de `i.scdn.co`.
- **Ligar:** `PLAYLIST_COVER_EMOJI=true` (padrão: desligado) e, além disso, o servidor precisa estar na **lista do dono**. Com a chave
  desligada nada é buscado nem criado, os `plc_*` que existirem são apagados aos poucos, e o painel fixo da Jukebox dos servidores que
  tinham capa é redesenhado uma vez (volta ao ícone de reserva).
- **Comandos do dono** (prefixo, só `OWNER_IDS`):
  - `capas servidor liberar <id>` põe o servidor na lista; `capas servidor remover <id>` tira; `capas servidor bloquear <id>` bloqueia a
    função naquele servidor (as playlists dele voltam à reserva na hora, o painel da Jukebox é redesenhado e os emojis só dele saem
    pelo coletor, em 10 min a pouco mais de 1 h);
  - `capas bloquear <plc_… ou chave> [motivo]` apaga a capa em todas as aplicações do pool e impede que ela volte por qualquer servidor;
    `capas desbloquear <…>` desfaz;
  - `capas origem <plc_… ou chave>` envia no seu **privado** quais servidores usam a capa e qual foi o primeiro (a informação fica só
    no banco, nunca no log). Uma capa que perdeu o uso continua com o primeiro servidor e a data até o emoji sair de todas as
    aplicações, e por no mínimo 30 dias;
  - `capas` sozinho mostra a ajuda e o estado.
- **Limites:** até 1800 `plc_*` por aplicação (o resto da cota de 2000 fica para os estáticos), no máximo 60 criações por hora em
  rodízio entre servidores e 100 por servidor por dia; cada playlist busca a capa no máximo uma vez por hora (e de novo a cada 7 dias).
  No teto, sai primeiro a capa sem uso e depois a usada há mais tempo, nunca uma criada há menos de 1 hora.
- **Coletor:** a cada 5 minutos apaga as capas que ninguém usa há 10 minutos, no máximo 50 por ciclo; uma capa criada há menos de
  1 hora nunca é apagada, então a remoção leva de 10 minutos a pouco mais de 1 hora. Se o banco falhar ou não responder por inteiro, ou
  se algum bot do pool ainda estiver conectando, o ciclo não apaga nada (o log avisa uma vez quando o coletor pausa e outra quando
  volta; um bot já encerrado não segura o coletor). Antes de cada delete a origem é relida no banco, então uma capa que outro processo
  passou a usar fica. Um servidor de onde o bot saiu deixa de contar como uso. Uma playlist de plataforma sem capa (link curto, Bandcamp
  etc.) só é consultada de novo quando o link muda.
- **Mensagens fixas:** quando a capa que um servidor mostra muda (capa nova, emoji criado ou apagado, bloqueio, lista do dono), o painel
  da Jukebox daquele servidor é redesenhado.
- **Onde fica:** coleções próprias do banco global (`playlist_covers`, `cover_refs`, `cover_blocklist`, `cover_guilds` e
  `cover_usage`). A capa não entra na exportação nem na importação de playlists, e gravá-la não mexe no documento das playlists do servidor.
  A retenção dos servidores sem bots tira o servidor daqui; numa capa bloqueada o primeiro servidor fica, como registro de moderação.
- **Resposta a incidente:** bloquear a capa apaga o emoji e impede a volta, mas uma cópia já servida pela CDN do Discord pode continuar
  acessível por algum tempo.
