"""A lista de músicas bloqueadas pelo dono (``global.track_blocklist``), um serviço por processo (``pool.track_blocklist``).

O banco só é lido na subida e escrito pelos comandos do dono; quem toca lê a cópia em memória. Sem a lista (banco fora na subida) tudo toca,
com um aviso no log, e a carga é tentada de novo. O log leva só ids. A rádio ao vivo (ICY) fica fora: não há id de música nela.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, NamedTuple, Optional

from cachetools import LRUCache

from empiremuse.rules.erasure import GLOBAL_DB
from empiremuse.rules.track_block import Blocked, blocked_from_doc, keys_of, log_id
from empiremuse.utils.music.live_mark import is_live

logger = logging.getLogger(__name__)

BLOCKLIST_DB = "track_blocklist"
BOOT_WAIT_S = 10.0
RETRY_S = 60.0
DECODE_WAIT_S = 5.0
LOCK_WAIT_S = 10.0


class BlocklistUnavailable(Exception):
    """O banco não respondeu: nada mudou."""


class Skipped(NamedTuple):
    done: int
    missed: int  # tocavam a música e não responderam: podem ainda estar tocando


class TrackBlocklist:
    def __init__(self, pool: Any, *, clock: Callable[[], float] = time.time) -> None:
        self._pool, self._clock = pool, clock
        self._records: dict[str, Blocked] = {}
        self._keys: frozenset[str] = frozenset()
        self._sent: LRUCache[str, frozenset[str]] = LRUCache(maxsize=2048)  # o áudio já decodificado
        self._lock = asyncio.Lock()
        self._loading: Optional[asyncio.Task[None]] = None
        self.loaded = False

    # ------------------------------------------------------------------ a lista

    async def boot(self, *, wait_s: float = BOOT_WAIT_S) -> None:
        """Antes do gateway: espera a carga até ``wait_s``. Sem banco o bot sobe assim mesmo e a carga continua em segundo plano."""
        self._loading = asyncio.get_running_loop().create_task(self._load_until_done())
        await asyncio.wait({self._loading}, timeout=wait_s)
        if not self.loaded:
            logger.warning("Músicas bloqueadas: a lista ainda não foi lida; até lá nenhuma é recusada")

    def stop(self) -> None:
        if self._loading is not None:
            self._loading.cancel()

    async def _load_until_done(self) -> None:
        failed = False
        while not await self._load():
            failed = True
            await asyncio.sleep(RETRY_S)
        if failed:  # o que começou a tocar sem a lista
            await self.skip_playing()

    async def _load(self) -> bool:
        async with self._lock:
            try:
                documents = await self._pool.database.query_data(db_name=BLOCKLIST_DB, collection=GLOBAL_DB)
                records = [blocked_from_doc(document) for document in documents]
            except Exception as error:  # noqa: BLE001 - sem a lista o bot toca; só o tipo vai ao log
                logger.warning("Músicas bloqueadas: lista não lida (%s)", type(error).__name__)
                return False
            self._keep({record.key: record for record in records if record is not None})
            self.loaded = True
        if bad := records.count(None):
            logger.warning("Músicas bloqueadas: %d documento(s) ilegível(is)", bad)
        return True

    def _keep(self, records: dict[str, Blocked]) -> None:
        self._records = records
        self._keys = frozenset(key for record in records.values() for key in record.keys)

    def listed(self) -> list[Blocked]:
        """Da mais recente para a mais antiga."""
        return sorted(self._records.values(), key=lambda record: (record.at, record.key), reverse=True)

    async def add(self, key: str, isrc: str, reason: str) -> None:
        """Banco primeiro, memória depois."""
        record = Blocked(key, isrc, reason, int(self._clock() * 1000))
        document = {"reason": reason, "at": record.at} | ({"isrc": isrc} if isrc else {})
        async with self._lock:
            try:
                await self._pool.database.update_data(
                    key, document, db_name=BLOCKLIST_DB, collection=GLOBAL_DB, cached=False
                )
            except Exception as error:  # noqa: BLE001 - o dono precisa saber que não valeu
                logger.warning("Músicas bloqueadas: inclusão não gravada (%s)", type(error).__name__)
                raise BlocklistUnavailable from None
            self._keep({**self._records, key: record})
        logger.info("Música bloqueada (%s, %s)", log_id(key), reason)

    async def remove(self, key: str) -> bool:
        """``False`` se a música não estava na lista."""
        async with self._lock:
            try:
                removed = await self._pool.database.delete_many([key], db_name=BLOCKLIST_DB, collection=GLOBAL_DB)
            except Exception as error:  # noqa: BLE001 - o dono precisa saber que não valeu
                logger.warning("Músicas bloqueadas: retirada não gravada (%s)", type(error).__name__)
                raise BlocklistUnavailable from None
            known = key in self._records
            self._keep({name: record for name, record in self._records.items() if name != key})
        if removed or known:
            logger.info("Música desbloqueada (%s)", log_id(key))
        return bool(removed or known)

    # ------------------------------------------------------------------ a conferência

    def refuses(self, track: Any) -> bool:
        """A faixa, como foi pedida, está na lista. Sem espera."""
        return bool(self._keys) and not is_live(track) and not self._keys.isdisjoint(keys_of(track.info))

    async def refuses_sent(self, node: Any, track: Any, encoded: object) -> bool:
        """O mesmo, e também o áudio que vai ao nó: uma faixa do Spotify pode tocar um vídeo bloqueado do YouTube. Quem diz o que o áudio é
        é o nó. Se ele não responde a faixa toca: a lista nunca para o player. Num nó com a fonte do Spotify (LavaSrc) o vídeo é escolhido lá dentro
        e aqui só se vê o id do Spotify: a faixa de lá precisa do próprio bloqueio."""
        if not self._keys or is_live(track):
            return False
        if self.refuses(track):
            return True
        if not isinstance(encoded, str) or not encoded or _is_own_audio(track, encoded):
            return False
        if (keys := self._sent.get(encoded)) is None:
            try:
                async with asyncio.timeout(DECODE_WAIT_S):
                    keys = keys_of((await node.build_track(encoded)).info)
            except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
                logger.warning("Músicas bloqueadas: áudio não conferido (%s)", type(error).__name__)
                return False
            self._sent[encoded] = keys
        return not self._keys.isdisjoint(keys)

    def only_allowed(self, tracks: list[Any]) -> list[Any]:
        return [track for track in tracks if not self.refuses(track)]

    # ------------------------------------------------------------------ o que já toca

    async def skip_playing(self) -> Skipped:
        """Pula a música bloqueada em cada player que a toca agora."""
        players = [player for bot in self._pool.get_all_bots() for player in list(bot.music.players.values())]
        done = await asyncio.gather(*(self._skip(player) for player in players), return_exceptions=True)
        for error in done:
            if isinstance(error, Exception):
                logger.warning("Músicas bloqueadas: um player não pulou (%s)", type(error).__name__)
        return Skipped(sum(result is True for result in done), sum(isinstance(result, Exception) for result in done))

    async def _plays_blocked(self, player: Any) -> bool:
        track = player.current
        # travado ou pausado por rede: a faixa ainda volta pelo ``process_next``, que a recusa
        if track is None or player.is_closing or player.locked or getattr(player, "network_paused", False):
            return False
        return await self.refuses_sent(player.node, track, player.current_encoded) and player.current is track

    async def _skip(self, player: Any) -> bool:
        from empiremuse.player import effects  # os passos do player importam este módulo

        if not await self._plays_blocked(player):  # quem toca outra coisa não espera a vez nem conta como falha
            return False
        async with player.control_lock.hold(LOCK_WAIT_S):
            if not await self._plays_blocked(player):
                return False
            if getattr(player, "radio_id", None) is not None:  # a rádio 24 h não tem histórico nem repetição
                await player.process_next(start_paused=player.paused)
            else:
                await effects.end_song(player, start_paused=player.paused)
            return True


def _is_own_audio(track: Any, encoded: str) -> bool:
    """O que vai ao nó é a própria faixa, e não outra achada pelo nome dela."""
    return encoded == track.id and not track.info.get("is_partial") and "sourceNameOrig" not in track.info


def blocklist_of(pool: Any) -> TrackBlocklist:
    """A lista do pool; num pool sem ela (dublês de teste), uma vazia."""
    found = getattr(pool, "track_blocklist", None)
    return found if isinstance(found, TrackBlocklist) else _EMPTY


_EMPTY = TrackBlocklist(None)
