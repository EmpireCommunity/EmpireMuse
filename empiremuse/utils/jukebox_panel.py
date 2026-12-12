# -*- coding: utf-8 -*-
"""Painel da Jukebox única (item 11, P4): quem edita a mensagem, quantos players há e a edição agrupada por servidor.

O bot do painel é o AUTOR da mensagem e por isso o único que pode editá-la; os players dos outros bots a recebem já ligada ao bot do painel
(``fetch_panel_message``), então ``player.message.edit`` sai com o token certo. Com 0 players o painel é o embed ocioso; com 1 é a skin
estática desse player; com 2 ou mais é a lista (``interactions/jukebox_panel.render_panel``). Edição do painel: no máximo uma por servidor a
cada 3 s, agrupada (várias mudanças viram uma só). Toda falha vai para o log; o painel é enfeite sobre uma lista já gravada.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, Optional

import disnake

from empiremuse.utils.music import v2
from empiremuse.rules.jukebox_panel import (
    MAX_GENRE_OPTIONS,
    PANEL_TICK_MS,
    PLAYING,
    PanelEntry,
    handoff_retry_wait_ms,
    heal_wait_ms,
    last_action_of,
    make_entry,
    plain_mentions,
    refresh_wait_ms,
)

if TYPE_CHECKING:
    from empiremuse.utils.client import BotCore, BotPool
    from empiremuse.utils.music.models import LavalinkPlayer

logger = logging.getLogger(__name__)

NO_MENTIONS = disnake.AllowedMentions.none()
BOOT_STAGGER_S = (
    0.5  # na subida, entre um painel redesenhado (ou reenviado) e o próximo: sem rajada de edições ao Discord
)


def is_private(voice_channel: Any) -> bool:
    """A call é privada? ``@everyone`` não enxerga ou não entra: a faixa e quem pediu não aparecem no painel (S-V7)."""
    try:
        perms = voice_channel.permissions_for(voice_channel.guild.default_role)
    except AttributeError:
        return True
    return not (perms.view_channel and perms.connect)


def player_voice_channel(player: Any) -> Any:
    """A call em que o bot do player está agora; ``None`` se não há call conhecida."""
    return getattr(getattr(getattr(getattr(player, "guild", None), "me", None), "voice", None), "channel", None)


def player_call_is_private(player: Any) -> bool:
    """A call do player é privada? Sem call conhecida, conta como privada."""
    voice = player_voice_channel(player)
    return True if voice is None else is_private(voice)


def in_call_chat(channel: Any, voice: Any) -> bool:
    """O canal é o chat de texto da própria call? No Discord, esse chat tem o mesmo id do canal de voz."""
    channel_id = getattr(channel, "id", None)
    return channel_id is not None and channel_id == getattr(voice, "id", None)


def player_hides_details(player: Any, channel: Any = None) -> bool:
    """A skin esconde a faixa, a capa, quem pediu e a última ação? A regra de todas as skins (D10).

    Esconde numa call privada (ou sem call conhecida) quando a mensagem fica fora do chat da própria call, que só quem vê a
    call lê. ``channel`` é onde a mensagem vai; sem ele, o canal do player. Sem canal conhecido, esconde. O painel da
    Jukebox não usa esta regra: ele esconde em toda call privada (``is_private``).
    """
    voice = player_voice_channel(player)
    if voice is not None and not is_private(voice):
        return False
    if channel is None:
        channel = getattr(player, "text_channel", None)
    return not in_call_chat(channel, voice)


_RULE_FAILED_LOG_EVERY_S = 60.0
_RULE_FAILED_MAX_GUILDS = 256
_rule_failed_logged_at: dict[Any, float] = {}  # servidor -> último aviso, do mais antigo ao mais novo


def _guild_key(player: Any) -> Any:
    """O servidor do player; ``None`` (uma vaga só para todos) quando nem isso dá para ler."""
    try:
        return player.guild.id
    except Exception:  # noqa: BLE001 - o player que quebrou a regra pode quebrar aqui também
        return None


def warn_rule_failed(error: Exception, player: Any) -> None:
    """Avisa (no máximo 1 vez por minuto por servidor) que a regra falhou; só o tipo do erro, sem dado de call, faixa, servidor nem usuário."""
    key, now = _guild_key(player), time.monotonic()
    last = _rule_failed_logged_at.get(key)
    if last is not None and now - last < _RULE_FAILED_LOG_EVERY_S:
        return
    _rule_failed_logged_at.pop(key, None)  # volta ao fim da fila: o primeiro é sempre o mais antigo
    if len(_rule_failed_logged_at) >= _RULE_FAILED_MAX_GUILDS:
        del _rule_failed_logged_at[next(iter(_rule_failed_logged_at))]
    _rule_failed_logged_at[key] = now
    logger.warning("Regra de privacidade falhou (%s): escondendo", type(error).__name__)


def player_hides_or_unknown(player: Any, channel: Any = None) -> bool:
    """``player_hides_details`` que fecha quando a própria regra falha: privacidade desconhecida esconde."""
    try:
        return player_hides_details(player, channel)
    except Exception as error:  # noqa: BLE001 - sem saber, esconde
        warn_rule_failed(error, player)
        return True


def entry_for(bot: BotCore, player: LavalinkPlayer) -> Optional[PanelEntry]:
    """O bloco do painel para um player conectado; ``None`` se ele não está em call."""
    voice = getattr(getattr(player.guild.me, "voice", None), "channel", None)
    if voice is None:
        return None
    track = player.current
    requester = None
    if track is not None and getattr(track, "requester", None):
        member = player.guild.get_member(int(track.requester)) if str(track.requester).isdigit() else None
        requester = member.display_name if member else None
    live = track is not None and not getattr(track, "is_stream", False)
    try:
        position = player.position if live else None
    except Exception:  # noqa: BLE001 - sem posição o painel só não mostra a barra
        position = None
    return make_entry(
        bot_name=bot.user.display_name,
        bot_id=bot.user.id,
        voice_name=voice.name,
        private=is_private(voice),
        title=getattr(track, "title", None),
        url=getattr(track, "uri", None),
        paused=bool(getattr(player, "paused", False)),
        queue=len(player.queue),
        requester=requester,
        volume=getattr(player, "volume", None),
        position_ms=position,
        duration_ms=getattr(track, "duration", None) if live else None,
    )


async def fetch_panel_message(pool: BotPool, guild_id: int) -> Optional[disnake.Message]:
    """A mensagem do painel vista PELO BOT DO PAINEL (o autor): só ela pode ser editada. ``None`` se não há canal ou mensagem."""
    jukebox = pool.servers.jukebox
    config = await jukebox.get(guild_id)
    if not config.channel or not config.message_id:
        return None
    bot = await jukebox.panel_bot(guild_id)
    if bot is None:
        return None
    channel = bot.get_channel(config.channel) or await bot.fetch_channel(config.channel)
    if isinstance(channel, disnake.Thread) and not isinstance(channel.parent, disnake.ForumChannel):
        return await channel.parent.fetch_message(config.message_id)
    return await channel.fetch_message(config.message_id)


class JukeboxPanel:
    def __init__(self, pool: BotPool, *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.pool = pool
        self._sleep = sleep  # injetável: os testes não esperam o relógio
        self._last: dict[int, int] = {}
        self._pending: dict[int, asyncio.Task] = {}
        self._ticks: dict[int, asyncio.Task] = {}
        self._healed: dict[int, int] = {}
        self._healing: set[int] = set()
        self._tasks: set[asyncio.Task] = set()
        self._handoff_running: set[int] = set()
        self._handoff_pending: set[int] = (
            set()
        )  # passagem pedida e ainda não concluída (falhou, ou foi pedida de novo durante a anterior)
        self._handoff_failures: dict[
            int, tuple[int, int]
        ] = {}  # falhas seguidas e o instante (ms) da última, por servidor
        self._locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
        self._resend_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()

    # ------------------------------------------------------------------ quem está tocando

    def players(self, guild_id: int) -> list[tuple[BotCore, LavalinkPlayer]]:
        """Os players estáticos (da Jukebox) do servidor, de todos os bots, na ordem do ``identifier``."""
        found = []
        for bot in sorted(self.pool.get_all_bots(), key=lambda b: b.identifier):
            player = bot.music.players.get(guild_id) if bot.user else None
            if player is not None and player.static and not player.is_closing:
                found.append((bot, player))
        return found

    def takes_over(self, guild_id: int) -> bool:
        """O painel inteiro (lista) assume a mensagem? Com 2 ou mais players, ou com 1 numa call privada (S-V7: a skin mostraria a faixa).

        Com 1 player numa call aberta vale a skin estática dele, como sempre foi.
        """
        players = self.players(guild_id)
        if len(players) >= 2:
            return True
        if not players:
            return False
        voice = getattr(getattr(players[0][1].guild.me, "voice", None), "channel", None)
        return voice is not None and is_private(voice)

    # ------------------------------------------------------------------ edição agrupada

    async def refresh(self, guild_id: int, *, now: bool = False) -> None:
        """Redesenha o painel do servidor, no máximo 1 vez a cada 3 s: pedidos no meio da janela viram UMA edição no fim dela."""
        wait = 0 if now else refresh_wait_ms(self._last.get(guild_id), int(time.monotonic() * 1000))
        if wait <= 0:
            await self._render(guild_id)
            return
        task = self._pending.get(guild_id)
        if task is None or task.done():
            self._pending[guild_id] = self._spawn(self._later(guild_id, wait / 1000), guild_id)

    def _spawn(self, coro, guild_id: Optional[int] = None) -> asyncio.Task:
        """Tarefa de fundo COM referência (o laço só guarda referência fraca) e removida quando termina."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)

        def done(finished: asyncio.Task) -> None:
            self._tasks.discard(finished)
            if guild_id is not None and self._pending.get(guild_id) is finished:
                del self._pending[guild_id]

        task.add_done_callback(done)
        return task

    async def _later(self, guild_id: int, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._render(guild_id)

    def _lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = self._locks[guild_id] = asyncio.Lock()
        return lock

    async def _render(self, guild_id: int) -> None:
        async with self._lock(guild_id):
            self._last[guild_id] = int(time.monotonic() * 1000)
            try:
                await self._draw(guild_id)
            except Exception as exc:  # noqa: BLE001 - enfeite sobre dados já gravados
                logger.warning("Painel da Jukebox não atualizado [%s] (%s)", guild_id, type(exc).__name__)

    async def _draw(self, guild_id: int) -> None:
        from empiremuse.utils.others import send_idle_embed  # tarde: utils.others importa muita coisa
        from empiremuse.utils.music.interactions.jukebox_panel import render_panel
        from empiremuse.rules.playlists import genres_of
        from empiremuse.utils.server_playlists import safe_list
        from empiremuse.utils.music.guild_pin import radio_entries

        panel_bot = await self.pool.servers.jukebox.panel_bot(guild_id)
        message = await fetch_panel_message(self.pool, guild_id)
        if panel_bot is None or message is None:
            return
        players = self.players(guild_id)
        if not players:
            await send_idle_embed(message, bot=panel_bot, force=True)
        elif not self.takes_over(guild_id):
            await players[0][1].invoke_np(force=True, panel_render=True)  # a skin estática do player, como sempre foi
        else:
            for _, player in players:
                player.last_data = {}  # o painel vira lista: ao voltar à skin, ela precisa ser redesenhada
            pairs = [(e, player) for bot, player in players if (e := entry_for(bot, player)) is not None]
            entries = [e for e, _ in pairs]
            playlists = await safe_list(panel_bot, guild_id)
            tr = await self.pool.i18n.for_guild(message.guild)
            payload = render_panel(
                panel_bot,
                message.guild,
                entries,
                tr=tr,
                playlists=playlists,
                last_action=self._last_action(message.guild, pairs),
                genres=genres_of(playlists)[:MAX_GENRE_OPTIONS],
                fixed_entries=await radio_entries(panel_bot, tr, guild_id),
            )
            await v2.edit_message(
                message, where="painel", expected=True, allowed_mentions=NO_MENTIONS, attachments=[], **payload
            )  # o painel nunca leva anexo
            if any(e.state == PLAYING and e.duration_ms for e in entries):
                self._schedule_tick(
                    guild_id
                )  # a barra de progresso anda sozinha, no máximo uma edição a cada PANEL_TICK_MS

    @staticmethod
    def _last_action(guild: disnake.Guild, pairs: list[tuple[PanelEntry, Any]]) -> str:
        """O texto da última ação de um player de call aberta, sem menção viva (o rodapé do Discord não as renderiza)."""
        text = last_action_of([(entry.private, getattr(player, "command_log", "")) for entry, player in pairs])

        def name_of(member_id: int) -> Optional[str]:
            member = guild.get_member(member_id)
            return member.display_name if member else None

        return plain_mentions(text, name_of)

    def _schedule_tick(self, guild_id: int) -> None:
        task = self._ticks.get(guild_id)
        if task is None or task.done():
            self._ticks[guild_id] = self._spawn(self._tick(guild_id))

    async def _tick(self, guild_id: int) -> None:
        await asyncio.sleep(PANEL_TICK_MS / 1000)
        self._ticks.pop(guild_id, None)  # o redesenho agenda o próximo, se ainda houver música tocando
        await self.refresh(guild_id)

    # ------------------------------------------------------------------ painel apagado (autorrecuperação)

    async def on_messages_deleted(self, guild_id: int, message_ids: Iterable[int]) -> None:
        """Alguém apagou mensagens no servidor: se uma é o painel, manda um novo na hora (no máximo um a cada ``HEAL_MIN_INTERVAL_MS``).

        Várias fontes (um evento por bot, apagamento em massa) caem aqui: só uma recuperação por vez e por servidor. Uma mensagem apagada
        pelo próprio painel (a antiga numa passagem) já não é a gravada, então não conta.
        """
        ids = set(message_ids)
        if guild_id in self._healing:
            return
        stored = self.pool.servers.jukebox.peek_message_id(
            guild_id
        )  # sem cópia do documento: roda a cada mensagem apagada
        if stored is not None and stored not in ids:
            return
        try:
            config = await self.pool.servers.jukebox.get(guild_id)
        except Exception:  # noqa: BLE001 - servidor desconhecido ou store indisponível: nada a recuperar agora
            return
        if not config.message_id or config.message_id not in ids or guild_id in self._healing:
            return
        self._healing.add(guild_id)
        try:
            self._spawn(self._heal(guild_id, config.message_id))
        except RuntimeError:
            self._healing.discard(guild_id)

    async def _heal(self, guild_id: int, gone_id: int) -> None:
        try:
            wait = heal_wait_ms(self._healed.get(guild_id), int(time.monotonic() * 1000))
            if wait:
                await asyncio.sleep(wait / 1000)
            self._healed[guild_id] = int(time.monotonic() * 1000)
            config = await self.pool.servers.jukebox.get(guild_id)
            if config.message_id != gone_id:
                return  # outro caminho (passagem, /jukebox setup) já pôs um painel novo
            await self.handoff(guild_id)
        except Exception as exc:  # noqa: BLE001 - o painel é enfeite; a próxima chamada (ou a subida) tenta de novo
            logger.warning("Painel da Jukebox não recuperado [%s] (%s)", guild_id, type(exc).__name__)
        finally:
            self._healing.discard(guild_id)

    async def verify_on_boot(self, bot: BotCore) -> None:
        """Na subida do ``bot``: nos servidores em que ele é o bot do painel, confere que a mensagem do painel existe e é dele (senão,
        a passagem manda um painel novo) e, se existe, a redesenha uma vez. Falha de um servidor não impede os outros. Entre um painel
        tocado e o próximo espera ``BOOT_STAGGER_S`` (sem rajada de edições na subida de um bot em muitos servidores)."""
        touched = False
        for guild in list(bot.guilds):
            try:
                config = await self.pool.servers.jukebox.get(guild.id)
                if not config.channel or not await self.pool.servers.jukebox.is_panel_bot(guild.id, bot):
                    continue
                try:
                    message = await fetch_panel_message(self.pool, guild.id)
                except disnake.NotFound:
                    message = None  # só "não existe" conta; 403/5xx caem no aviso abaixo (reenviar sem poder apagar duplicaria o painel)
                if touched:
                    await self._sleep(BOOT_STAGGER_S)
                touched = True
                if message is None or message.author.id != bot.user.id:
                    await self.handoff(guild.id)
                else:
                    # a mensagem fixada antes de uma atualização guarda os componentes velhos: redesenhada já na subida, ela ganha os
                    # novos (as entradas de rádio do select) sem esperar o primeiro evento (T-JB-BUG, correção B)
                    await self.refresh(guild.id, now=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Conferência do painel na subida falhou [%s] (%s)", guild.id, type(exc).__name__)

    def schedule_boot_check(self, bot: BotCore) -> None:
        try:
            self._spawn(self.verify_on_boot(bot))
        except RuntimeError:
            return

    async def resend(
        self,
        guild_id: int,
        *,
        replace_message_id: Optional[int] = None,
        force: bool = False,
        as_v2: Optional[bool] = None,
    ) -> Optional[disnake.Message]:
        """O BOT DO PAINEL envia um painel novo no canal da Jukebox e grava o id (a mensagem anterior sumiu ou era de outro bot).

        ``replace_message_id``: a mensagem antiga (do bot que saiu); o novo painel tenta apagá-la, sem insistir se não puder.
        ``force``: manda um painel novo mesmo que o atual já seja do bot do painel (a skin trocou de V2 para V1, e a flag V2 não desliga).
        ``as_v2``: ``False`` = a mensagem nova nasce V1 qualquer que seja a skin gravada (a troca V2 para V1 é por causa do player).
        """
        from empiremuse.utils.others import send_idle_embed  # tarde: utils.others importa muita coisa

        lock = self._resend_locks.get(guild_id)
        if lock is None:
            lock = self._resend_locks[guild_id] = asyncio.Lock()
        async with lock:  # dois reenvios juntos mandariam dois painéis: o segundo encontra o do primeiro
            jukebox = self.pool.servers.jukebox
            config = await jukebox.get(guild_id)
            bot = await jukebox.panel_bot(guild_id)
            if not config.channel or bot is None:
                return None
            if replace_message_id is None:
                try:
                    existing = await fetch_panel_message(self.pool, guild_id)
                except disnake.NotFound:
                    existing = None
                except disnake.HTTPException:
                    existing = None
                    replace_message_id = (
                        config.message_id
                    )  # não deu para ver a mensagem: o painel novo tenta apagar a gravada
                if existing is not None:
                    if existing.author.id == bot.user.id and not force:
                        return existing  # já é do bot do painel: nada a reenviar
                    replace_message_id = existing.id  # é de outro bot (o painel anterior): o novo o substitui
            channel = bot.get_channel(config.channel) or await bot.fetch_channel(config.channel)
            message = await send_idle_embed(channel, bot=bot, force=True, **({} if as_v2 is None else {"as_v2": as_v2}))
            try:
                await jukebox.set(guild_id, config.channel, message.id, expected=config.current)
            except Exception:
                await message.delete()  # a configuração mudou no meio: não deixa painel órfão
                raise
        if replace_message_id and replace_message_id != message.id:
            try:
                await channel.get_partial_message(replace_message_id).delete()
            except disnake.HTTPException:
                pass
        return message

    async def on_roster_change(self, guild_id: int) -> None:
        """Um bot entrou ou saiu do servidor: reelege o bot do painel. Se a eleição mudou, ``elect`` já agenda a passagem do painel.
        Sem nenhum bot do pool no servidor a passagem para: o pedido pendente e as falhas dele saem (o registro não cresce sem fim)."""
        election = await self.pool.servers.jukebox.elect(guild_id)
        if election.bot is None:
            self.drop_handoff(guild_id)

    def drop_handoff(self, guild_id: int) -> None:
        """Esquece a passagem pendente do servidor e a contagem de falhas dela."""
        self._handoff_pending.discard(guild_id)
        self._handoff_failures.pop(guild_id, None)

    async def handoff(self, guild_id: int) -> None:
        """A passagem do painel: garante que a mensagem é do bot do painel atual (senão ele manda uma nova e a antiga sai), religa os
        players a ela e redesenha. É o ÚNICO caminho depois de uma troca de ``panel_bot_id``, venha ela do ``/jukebox setup``, da entrada ou
        saída de um bot ou de quem chamou ``panel_bot``/``is_panel_bot`` primeiro: idempotente (painel já do bot = só religar)."""
        jukebox = self.pool.servers.jukebox
        message = await self.resend(guild_id)
        if message is None or (await jukebox.get(guild_id)).message_id != message.id:
            return  # outro reenvio gravou uma mensagem mais nova durante este: religar à antiga deixaria os players numa apagada
        for _, player in self.players(guild_id):
            player.message = message  # a anterior foi apagada; os players passam a editar o painel novo
            player.last_data = {}
        await self.refresh(guild_id, now=True)

    def schedule_handoff(self, guild_id: int) -> None:
        """Agenda ``handoff`` em segundo plano (quem grava a eleição não espera o Discord). Pedido durante uma passagem em curso a repete."""
        self._handoff_pending.add(guild_id)
        if guild_id in self._handoff_running:
            return
        self._handoff_running.add(guild_id)
        try:
            self._spawn(self._handoff_quietly(guild_id))
        except RuntimeError:
            self._handoff_running.discard(guild_id)

    def retry_pending_handoff(self, guild_id: int) -> None:
        """Uma passagem que falhou fica pendente; quem passa pelo bot do painel (``panel_bot``/``is_panel_bot``) a retoma.

        Com recuo: cada falha seguida dobra a espera (``handoff_retry_wait_ms``), porque esse caminho roda a cada mensagem do canal.
        Uma eleição nova (``schedule_handoff``) não espera.
        """
        if guild_id not in self._handoff_pending or guild_id in self._handoff_running:
            return
        failures, last_ms = self._handoff_failures.get(guild_id, (0, 0))
        if handoff_retry_wait_ms(failures, last_ms, int(time.monotonic() * 1000)):
            return
        self.schedule_handoff(guild_id)

    async def _handoff_quietly(self, guild_id: int) -> None:
        try:
            while guild_id in self._handoff_pending:
                self._handoff_pending.discard(guild_id)
                try:
                    await self.handoff(guild_id)
                except Exception as exc:  # noqa: BLE001 - o painel é enfeite sobre uma configuração já gravada
                    self._handoff_pending.add(
                        guild_id
                    )  # fica pendente: a próxima chamada de panel_bot/is_panel_bot tenta de novo (depois do recuo)
                    failures = self._handoff_failures.get(guild_id, (0, 0))[0] + 1
                    self._handoff_failures[guild_id] = (failures, int(time.monotonic() * 1000))
                    logger.warning("Painel da Jukebox não passado ao novo bot [%s] (%s)", guild_id, type(exc).__name__)
                    return
                self._handoff_failures.pop(guild_id, None)
        finally:
            self._handoff_running.discard(guild_id)

    def forget(self, guild_id: int) -> None:
        """Um player acabou ou saiu da call: o painel se refaz (volta ao ocioso, ou à skin do que sobrou)."""
        try:
            self._spawn(self.refresh(guild_id))
        except RuntimeError:
            return

    def close(self) -> None:
        """Cancela as tarefas de fundo do painel (encerramento do pool)."""
        for task in list(self._tasks):
            task.cancel()
