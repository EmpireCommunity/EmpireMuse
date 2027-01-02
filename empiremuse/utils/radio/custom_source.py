"""A fonte da rádio personalizada (item 8, R5, contrato §3 e §4): o pool de faixas de uma estação e o sorteio sem repetir faixa nem artista por perto.

- **Pool:** os hits de um gênero vêm do Deezer (``hub.deezer``) e os de cada artista do Last.fm ou do Deezer (``hub.artists``), já por popularidade; playlists vêm do
  ``playlist_tracks`` que as portas fornecem (a mesma leitura da R1), deduplicadas e cortadas em 300 faixas com até 30 por artista (``build_pool``).
- **Sorteio:** ``next_pick`` com o histórico só na memória; em gênero e artistas a música mais popular pesa mais (``popularity_weights``). A faixa que NÃO resolve (nenhum stream tocável) entra no cache negativo de 24 h
  (``global.radio_resolved``) e sai do sorteio; falha da BUSCA (nó fora, 429, ``TransientResolve``) só conta na sequência; a que resolve é guardada ali por 7 dias; cinco falhas seguidas pausam a estação ("sem faixas tocáveis") e a nova tentativa fica por conta de quem chama.
- Nada aqui toca o Discord nem o Lavalink: a resolução da faixa chega como função (``resolve``).
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from datetime import datetime, timezone
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from empiremuse.rules.radio_genres import find_genre, shipped_catalog
from empiremuse.rules.radio_hits import popularity_weights
from empiremuse.rules.radio_shuffle import Track, build_pool, next_pick, remember, track_key
from empiremuse.rules.radio_station import KIND_ARTISTS, KIND_GENRE, KIND_PLAYLISTS, CustomStation
from empiremuse.utils.db import IndexDefinitionConflict
from empiremuse.utils.radio.premium import GLOBAL_DB

if TYPE_CHECKING:
    from empiremuse.utils.radio import RadioHub

logger = logging.getLogger(__name__)

RESOLVED_DB = "radio_resolved"  # nome da coleção do cache negativo
FAIL_TTL_S = 24 * 3600
RESOLVED_TTL_S = 7 * 24 * 3600  # a faixa resolvida vale 7 dias
EXPIRE_FIELD = "expire_at"  # a data do índice TTL de ``radio_resolved``
ABSENT_TTL_S = (
    300  # "não há nada guardado para esta faixa" é lembrado por 5 min (sem uma consulta por faixa a cada sorteio)
)
STOCK_SLOTS = 2  # adiantados ao mesmo tempo em todas as rádios do processo
FAIL_STREAK_MAX = 5  # falhas seguidas (de resolução ou de reprodução) que fazem o recuo e a reconstrução do pool
RETRY_AFTER_S = (
    600  # a nova tentativa de uma estação de fonte quebrada (pool vazio, Deezer ou Last.fm fora sem lista velha)
)
REBUILD_BACKOFF_S = (
    20  # o recuo depois de ``FAIL_STREAK_MAX`` falhas seguidas, antes de reconstruir o pool (a rádio não pausa)
)
PLAYLIST_NAMES_MAX = 5

PlaylistTracks = Callable[[Sequence[str]], Awaitable[list[Track]]]
Resolve = Callable[[Track], Awaitable[Any | None]]


class EmptyStation(Exception):
    """A estação não tem nenhuma faixa (gênero ou artistas sem resultado, playlists vazias ou sumidas)."""


class NoPlayableTracks(Exception):
    """A FONTE está quebrada (pool vazio depois de reconstruído, ou Deezer ou Last.fm fora sem lista velha): a estação para de tocar, continua ligada e tenta de
    novo em ``RETRY_AFTER_S``. Falha de faixa nunca é isto (regra do dono: a rádio não para, pula para a próxima)."""


class TransientResolve(Exception):
    """A busca da faixa falhou (nó fora, limite 429, rede): o defeito não é DELA, então não entra no cache negativo global."""


class BlockedByOwner(Exception):
    """A faixa achada está na lista de bloqueadas do dono: sai do sorteio desta rádio, sem ir ao cache negativo (ela pode ser desbloqueada)."""


class BlockedStreak(Exception):
    """``FAIL_STREAK_MAX`` bloqueadas seguidas, com músicas ainda no pool: quem chama recua ``REBUILD_BACKOFF_S`` e segue do mesmo pool, sem reler a fonte."""


class StreakLimit(Exception):
    """``FAIL_STREAK_MAX`` falhas seguidas (ou nada mais para sortear): quem chama recua ``REBUILD_BACKOFF_S``, reconstrói o pool e segue."""


@dataclass
class Loaded:
    pool: list[Track]
    unknown: tuple[str, ...] = ()
    weights: Mapping[tuple[str, str], float] = field(default_factory=dict)  # vazio = chance igual (playlists)
    complete: bool = True  # falso = a fonte não entregou tudo: vale reler antes das 24 h


async def load_pool(
    hub: RadioHub, station: CustomStation, playlist_tracks: PlaylistTracks, rng: random.Random | None = None
) -> Loaded:
    """O pool da estação. ``EmptyStation`` sem faixas; ``FeedUnavailable`` sobe para quem chama mostrar (gênero e artistas)."""
    if station.kind == KIND_PLAYLISTS:
        names = list(station.source.get("playlists", ()))[:PLAYLIST_NAMES_MAX]
        loaded = Loaded(build_pool(await playlist_tracks(names), rng or random.Random()))
    elif station.kind == KIND_GENRE:
        genre = find_genre(shipped_catalog(), station.source.get("genre"))
        if genre is None:
            raise EmptyStation
        fed = await hub.deezer.genre_tracks(genre)
        loaded = Loaded(fed.tracks, weights=popularity_weights(fed.tracks), complete=fed.complete)
    elif station.kind == KIND_ARTISTS:
        fed = await hub.artists.artists_tracks(list(station.source.get("artists", ())))
        loaded = Loaded(fed.tracks, fed.unknown, popularity_weights(fed.tracks), fed.complete)
    else:
        raise EmptyStation
    if not loaded.pool:
        raise EmptyStation
    return loaded


def failure_id(track: Track) -> str:
    artist, title = track_key(track)
    return hashlib.sha1(f"{artist}\x1f{title}".encode()).hexdigest()  # noqa: S324 - só uma chave de cache, sem papel de segurança


class ResolvedTracks:
    """O cache de faixas resolvidas, em memória e em ``global.radio_resolved`` (vale para todos os servidores e reinícios; ``_id`` = ``failure_id``).

    Um documento por faixa, de um de dois tipos: **resolvida** ``{encoded, uri, source, length_ms, at}`` (7 dias) ou **falha** ``{fail: true, at}`` (24 h).
    A leitura do banco é feita no máximo uma vez por faixa (a AUSÊNCIA também é lembrada por ``ABSENT_TTL_S``): o sorteio olha o pool inteiro e não pode
    custar uma consulta por faixa a cada sorteio.
    """

    def __init__(
        self,
        database: Any = None,
        *,
        database_of: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._database_of = (
            database_of if database_of is not None else (lambda: database)
        )  # o banco do pool nasce DEPOIS do hub: lido a cada uso
        self._clock = clock
        self._memory: dict[str, tuple[dict[str, Any] | None, float]] = {}  # chave: (documento ou None, quando foi lido)

    @property
    def _database(self) -> Any:
        return self._database_of()

    async def _entry(self, track: Track) -> dict[str, Any] | None:
        key, now = failure_id(track), self._clock()
        known = self._memory.get(key)
        if known is not None and (known[0] is not None or now - known[1] <= ABSENT_TTL_S):
            return known[0]
        try:
            doc = await self._database.find_doc(key, db_name=RESOLVED_DB, collection=GLOBAL_DB)
        except Exception as error:  # noqa: BLE001 - o cache é conveniência: só o tipo vai ao log (R-12)
            logger.warning("Cache de faixas resolvidas não lido (%s)", type(error).__name__)
            return None
        entry = doc if isinstance(doc, dict) and isinstance(doc.get("at"), int | float) else None
        self._memory[key] = (entry, now)
        return entry

    async def failed(self, track: Track) -> bool:
        entry = await self._entry(track)
        return bool(entry and entry.get("fail") and self._clock() - entry["at"] <= FAIL_TTL_S)

    async def get(self, track: Track) -> dict[str, Any] | None:
        """A faixa já resolvida (``encoded``, ``uri``, ``source``, ``length_ms``) com menos de 7 dias, ou ``None``."""
        entry = await self._entry(track)
        if not entry or entry.get("fail") or self._clock() - entry["at"] > RESOLVED_TTL_S:
            return None
        encoded = entry.get("encoded")
        return entry if isinstance(encoded, str) and encoded else None

    async def ensure_indexes(self) -> bool:
        """O índice TTL em ``expire_at`` e, uma vez, a limpeza das entradas antigas sem o campo (é só cache: a faixa volta a ser resolvida quando
        sortear). ``False`` = falha passageira, vale tentar de novo; nunca levanta. O log leva só o tipo do erro e a contagem."""
        try:
            await self._database.ensure_ttl_index(EXPIRE_FIELD, db_name=RESOLVED_DB, collection=GLOBAL_DB)
            removed = await self._database.delete_matching(
                {EXPIRE_FIELD: {"$exists": False}}, db_name=RESOLVED_DB, collection=GLOBAL_DB
            )
        except IndexDefinitionConflict as error:  # TTL mexido à mão com outro prazo: final, tentar de novo não resolve
            logger.warning("Índice TTL do cache de faixas resolvidas não criado (%s)", type(error).__name__)
            return True
        except Exception as error:  # noqa: BLE001 - sem o TTL o cache segue; só o tipo vai ao log
            logger.warning("Índice TTL do cache de faixas resolvidas não criado (%s)", type(error).__name__)
            return False
        if removed:
            logger.info("Cache de faixas resolvidas: %d entradas antigas sem validade apagadas", removed)
        return True

    async def _write(self, track: Track, body: dict[str, Any]) -> None:
        key, now = failure_id(track), self._clock()
        ttl = FAIL_TTL_S if body.get("fail") else RESOLVED_TTL_S
        # ``at`` (época) é o que o código confere; ``expire_at`` (data) é o que o TTL do MongoDB apaga, no mesmo prazo
        document = {**body, "at": now, EXPIRE_FIELD: datetime.fromtimestamp(now + ttl, tz=timezone.utc)}
        self._memory[key] = (document, now)
        try:
            stored = await self._database.find_doc(key, db_name=RESOLVED_DB, collection=GLOBAL_DB)
            rev = stored.get("rev") if isinstance(stored, dict) else None
            await self._database.save_doc_cas(
                key,
                {**document, "rev": (rev if isinstance(rev, int) else 0) + 1},
                expected_rev=rev if isinstance(rev, int) else None,
                db_name=RESOLVED_DB,
                collection=GLOBAL_DB,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("Cache de faixas resolvidas não gravado (%s)", type(error).__name__)

    async def mark(self, track: Track) -> None:
        """A faixa não resolveu: fora do sorteio por 24 h."""
        await self._write(track, {"fail": True})

    async def store(self, track: Track, partial: Any) -> None:
        """A faixa resolvida pelo nó: o próximo sorteio dela (inclusive depois de um reinício) não busca no Lavalink."""
        encoded = getattr(partial, "id", None)
        if not isinstance(encoded, str) or not encoded:
            return
        info = getattr(partial, "info", {}) or {}
        await self._write(
            track,
            {
                "fail": False,  # o ``$set`` mescla campos: sem isto uma falha antiga continuaria valendo por cima da faixa resolvida
                "encoded": encoded,
                "uri": str(info.get("uri") or "")[:2000],
                "source": str(info.get("sourceName") or "")[:60],
                "length_ms": int(info.get("length") or 0),
            },
        )

    async def forget(self, track: Track) -> None:
        """O ``encoded`` guardado não decodifica mais: a entrada é apagada e a faixa volta a ser buscada."""
        key = failure_id(track)
        self._memory[key] = (None, self._clock())
        try:
            await self._database.delete_data(key, RESOLVED_DB, GLOBAL_DB)
        except Exception as error:  # noqa: BLE001
            logger.warning("Cache de faixas resolvidas não apagado (%s)", type(error).__name__)


@dataclass
class CustomSession:
    """O sorteio de UMA rádio: o pool, o histórico (só em memória) e a sequência de falhas (resolução ou reprodução; zera quando uma faixa da rádio começa)."""

    pool: list[Track]
    failed: ResolvedTracks
    rng: random.Random = field(default_factory=random.Random)
    history: list[Track] = field(default_factory=list)
    streak: int = 0
    rebuilt: bool = False  # o pool já foi reconstruído: se TODAS as faixas estão no cache negativo, a estação o ignora e tenta assim mesmo
    weights: Mapping[tuple[str, str], float] = field(
        default_factory=dict
    )  # o peso de cada faixa no sorteio; vazio = chance igual

    async def next_playable(self, resolve: Resolve) -> tuple[Track, Any]:
        """Sorteia e resolve até achar uma faixa tocável. ``StreakLimit`` quando a sequência de falhas chega a ``FAIL_STREAK_MAX`` ou não há o que sortear;
        ``BlockedStreak`` quando o mesmo número de sorteadas está bloqueado; ``NoPlayableTracks`` quando a última do pool também está."""
        skipped: set[tuple[str, str]] = set()  # sorteadas nesta chamada que estavam no cache negativo
        blocked = 0
        while True:
            if self.streak >= FAIL_STREAK_MAX:
                raise StreakLimit
            pick = await self._draw(skipped)
            if pick is None:
                raise StreakLimit
            try:
                resolved = await resolve(pick)
            except BlockedByOwner:
                blocked += 1
                self.pool = [t for t in self.pool if track_key(t) != track_key(pick)]
                if not self.pool:
                    raise NoPlayableTracks from None
                if blocked >= FAIL_STREAK_MAX:
                    raise BlockedStreak from None
                continue
            except TransientResolve:
                self.streak += 1  # conta na sequência (no limite o runner recua), sem marcar a faixa por 24 h para todos os servidores
                continue
            if resolved is None:
                await self.failure(pick)
                continue
            self.history = remember(self.history, pick)
            return pick, resolved

    async def _draw(self, skipped: set[tuple[str, str]]) -> Track | None:
        """Uma faixa fora do cache negativo, conferindo SÓ a sorteada (nunca o pool inteiro a cada sorteio). Se todas estão nele e o pool já foi
        reconstruído, a estação o ignora e tenta assim mesmo; sem isso, ``None``."""
        while True:
            pick = next_pick(
                [t for t in self.pool if track_key(t) not in skipped], self.history, self.rng, self.weights
            )
            if pick is None:
                return next_pick(self.pool, self.history, self.rng, self.weights) if self.rebuilt and skipped else None
            if not await self.failed.failed(pick):
                return pick
            skipped.add(track_key(pick))

    async def failure(self, track: Track) -> None:
        """A faixa falhou (não resolveu, não carregou, travou): cache negativo pela chave dela e mais uma na sequência."""
        self.streak += 1
        await self.failed.mark(track)
        self.pool = [t for t in self.pool if track_key(t) != track_key(track)] or self.pool
