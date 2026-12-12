"""Rádios no banco (item 8, R1): leitura, criação, regras do chat e as transições de ligar/desligar com o contador do servidor.

Coleção ``radios`` do banco ``global``, um documento por bot e servidor (``_id = '<bot_id>:<guild_id>'``). Tudo que muda passa por
compare-and-set em ``rev``. O teto de 3 por servidor (R-2) vale para TODO caminho porque o contador (``PremiumStore.active``) só muda na
TRANSIÇÃO de ``enabled`` que este módulo confirmou: ligar (false → true) e só se casou reserva a vaga (sem vaga ou sem premium, desfaz
a transição); desligar (true → false) e só se casou devolve a vaga. Ligar de novo uma rádio ligada ou desligar duas vezes não mexe no
contador. Na subida ``reconcile`` recalcula o contador a partir das rádios realmente ligadas e desliga o que passa do teto ou do premium.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from empiremuse.rules.errors import RuleError
from empiremuse.rules.radio import (
    KIND_CUSTOM,
    KIND_LIVE,
    LOOK_INVALID,
    MAX_PER_GUILD,
    SKIN_INVALID,
    SKINS,
    SOURCE_INVALID,
    Radio,
    check_chat,
    check_radio,
    source_chosen,
    to_document,
)
from empiremuse.rules.radio_station import from_document as from_station_document
from empiremuse.rules.radio_station import is_genre, valid_station_id
from empiremuse.rules.radio_stations import valid_uuid
from empiremuse.rules.skins import legacy_radio_skin, valid_radio_look
from empiremuse.utils.radio.premium import CAS_ATTEMPTS, GLOBAL_DB, PremiumStore, RadioUnavailable

if TYPE_CHECKING:
    from empiremuse.utils.client import BotPool

logger = logging.getLogger(__name__)

RADIOS_DB = "radios"  # nome da coleção
STATIONS_COLLECTION = "radio_stations"  # as estações do servidor (``utils/radio/stations.py``)
KEEP: object = object()  # "não mexa" em ``set_station(station_list=...)``


class RadioConflict(Exception):
    """O ``rev`` mudou (ou a rádio já existe): quem editava leu uma versão velha."""


class RadioInvalid(Exception):
    """``check_radio``/``check_chat`` recusou o valor; ``error`` leva o ``RuleError`` (código estável e o campo)."""

    def __init__(self, error: RuleError) -> None:
        super().__init__(error.code)
        self.error = error


class RadioNotFound(Exception):
    pass


class NoPremium(Exception):
    """O servidor não é premium (ou foi revogado no meio da operação)."""


class NoRoom(Exception):
    """O servidor já tem ``MAX_PER_GUILD`` rádios ligadas."""


@dataclass(frozen=True)
class ReconcileReport:
    without_premium: int = 0  # desligadas por falta de premium
    over_cap: int = 0  # desligadas por passar do teto
    counters_fixed: int = 0  # contadores que estavam errados


_NO_GUILD_CHECK = (
    object()
)  # ``_set_field`` sem dono por servidor; nunca ``None``, que viria de uma interação fora de servidor


def _is_guild_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _log_late_failure(task: asyncio.Task[bool]) -> None:
    """A falha de um desligamento que já não tem quem a receba: só o tipo vai ao log (R-12)."""
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning("Desligamento da rádio não concluído depois do corte (%s)", type(error).__name__)


class RadioStore:
    def __init__(self, pool: BotPool, premium: PremiumStore) -> None:
        self.pool = pool
        self.premium = premium
        self._station_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )  # só as em uso
        # Referência forte: um desligamento segue mesmo sem quem o pediu.
        self._disabling: set[asyncio.Task[bool]] = set()

    def station_lock(self, guild_id: int) -> asyncio.Lock:
        """A trava das estações do servidor, a MESMA do ``StationStore``: apagar uma estação e pô-la numa rádio nunca se cruzam.

        O invariante "rádio aponta para estação que existe" vale só DENTRO de um processo (a trava é em memória). A trava é FOLHA: quem a segura
        não toma outra trava, e NÃO é reentrante (``asyncio.Lock``): quem a segura nunca chama outro caminho que a tome de novo.
        """
        return self._station_locks.setdefault(int(guild_id), asyncio.Lock())

    # ------------------------------------------------------------------ banco

    @property
    def _database(self) -> Any:
        return self.pool.database

    async def _find(self, radio_id: str) -> Optional[dict[str, Any]]:
        try:
            return await self._database.find_doc(radio_id, db_name=RADIOS_DB, collection=GLOBAL_DB)
        except Exception as error:  # noqa: BLE001 - só o tipo vai ao log (R-12)
            logger.warning("Rádio não lida (%s)", type(error).__name__)
            raise RadioUnavailable from error

    async def _save(self, radio_id: str, doc: dict[str, Any], expected_rev: Optional[int]) -> bool:
        try:
            return bool(
                await self._database.save_doc_cas(
                    radio_id, doc, expected_rev=expected_rev, db_name=RADIOS_DB, collection=GLOBAL_DB
                )
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("Rádio não gravada (%s)", type(error).__name__)
            raise RadioUnavailable from error

    async def _documents(self, flt: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        try:
            return [doc async for doc in self._database.iter_data(RADIOS_DB, GLOBAL_DB, flt)]
        except Exception as error:  # noqa: BLE001
            logger.warning("Rádios não listadas (%s)", type(error).__name__)
            raise RadioUnavailable from error

    @staticmethod
    def _radio(doc: Optional[Mapping[str, Any]]) -> Optional[Radio]:
        """O ``Radio`` de um documento; documento que não passa em ``check_radio`` é ignorado (e avisado, sem o conteúdo)."""
        if not doc:
            return None
        radio = check_radio(doc)
        if isinstance(radio, RuleError):
            logger.warning("Rádio com documento inválido ignorada (%s)", radio.code)
            return None
        return radio

    # ------------------------------------------------------------------ leitura

    async def get(self, radio_id: str) -> Optional[Radio]:
        return self._radio(await self._find(radio_id))

    async def list_for_guild(self, guild_id: int) -> list[Radio]:
        """Todas as rádios do servidor (de todos os bots), por id."""
        docs = await self._documents({"guild_id": str(int(guild_id))})
        return sorted((r for d in docs if (r := self._radio(d)) is not None), key=lambda r: r.id)

    async def list_all(self) -> list[Radio]:
        """Todas as rádios de todos os servidores, ligadas ou não (a migração da subida)."""
        return sorted((r for d in await self._documents() if (r := self._radio(d)) is not None), key=lambda r: r.id)

    async def list_enabled(self) -> list[Radio]:
        docs = await self._documents({"enabled": True})
        return sorted((r for d in docs if (r := self._radio(d)) is not None), key=lambda r: r.id)

    # ------------------------------------------------------------------ escrita

    async def create(self, radio: Radio, *, updated_by: str = "") -> Radio:
        """Grava uma rádio NOVA (desligada, ``rev`` 0). Já existir é ``RadioConflict``; ligar é ``set_enabled``."""
        checked = check_radio(to_document(dataclasses.replace(radio, enabled=False, rev=0)))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(checked.id, to_document(checked, updated_by=updated_by), None):
            raise RadioConflict
        return checked

    async def update_chat(
        self, radio_id: str, chat: Mapping[str, Any], *, expected_rev: int, updated_by: str = ""
    ) -> Radio:
        """Muda só as regras do chat (R-6: o painel web só consegue isto). ``RadioConflict`` se o ``rev`` já não é ``expected_rev``."""
        doc = await self._find(radio_id)
        current = self._radio(doc)
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        merged = check_chat(chat, base=current.chat)
        if isinstance(merged, RuleError):
            raise RadioInvalid(merged)
        updated = dataclasses.replace(current, chat=merged, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def set_reserve(
        self, radio_id: str, reserve: Optional[str], *, expected_rev: int, updated_by: str = ""
    ) -> Radio:
        """Muda só a estação reserva de uma rádio AO VIVO (R3; o seletor da página Rádios). ``None`` tira a reserva. Mesmas regras do ``update_chat``:
        ``RadioConflict`` se o ``rev`` mudou, ``RadioInvalid`` se não é rádio ao vivo, se o uuid não é válido ou se a reserva é a própria principal.
        A rádio ligada pega a mudança na próxima troca de fonte (o runner relê o documento)."""
        current = self._radio(await self._find(radio_id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        if current.kind != KIND_LIVE or reserve == current.source.get("station"):
            raise RadioInvalid(RuleError(SOURCE_INVALID, "reserve"))
        updated = dataclasses.replace(current, source={**current.source, "reserve": reserve}, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def migrate_playlist_source(self, radio_id: str, station_id: str, *, expected_rev: int) -> Radio:
        """Migração da R5: a rádio personalizada com ``{playlist}`` passa a ``{station}`` (ligada ou não, o resto do documento fica). ``RadioConflict`` se o
        ``rev`` mudou; ``RadioInvalid`` se a rádio já não é de playlist."""
        current = self._radio(await self._find(radio_id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        if current.kind != KIND_CUSTOM or "playlist" not in current.source:
            raise RadioInvalid(RuleError(SOURCE_INVALID, "source"))
        updated = dataclasses.replace(current, source={"station": station_id}, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by="migration"), expected_rev):
            raise RadioConflict
        return checked

    async def replace_station_ref(self, radio_id: str, new_ref: str, expected_rev: int) -> Radio:
        """Migração dos gêneros: CAS; preserva todos os campos além da ref e de rev."""
        doc = await self._find(radio_id)
        current = self._radio(doc)
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        from empiremuse.utils.radio.stations import StationStore

        if current.kind != KIND_CUSTOM or StationStore.builtin(current.guild_id, new_ref) is None:
            raise RadioInvalid(RuleError(SOURCE_INVALID, "station"))
        updated = {**doc, "source": {**doc["source"], "station": new_ref}, "rev": expected_rev + 1}
        if not await self._save(radio_id, updated, expected_rev):
            raise RadioConflict
        return self._radio(updated)

    async def set_custom_station(
        self, radio_id: str, station_id: object, *, expected_rev: int, updated_by: str = ""
    ) -> Radio:
        """Põe uma estação do SERVIDOR (R5) numa rádio PERSONALIZADA. ``RadioInvalid`` se a rádio não é personalizada ou a estação não existe NESTE servidor,
        ``RadioConflict`` se o ``rev`` mudou. Quem muda a estação de uma rádio ligada chama depois ``RadioManager.change_station``."""
        current = self._radio(await self._find(radio_id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        async with self.station_lock(current.guild_id):  # a estação lida aqui não é apagada antes de a rádio gravar
            return await self._assign_custom_station(current, station_id, expected_rev, updated_by)

    async def _assign_custom_station(
        self, current: Radio, station_id: object, expected_rev: int, updated_by: str
    ) -> Radio:
        from empiremuse.utils.radio.stations import StationStore

        found = StationStore.builtin(current.guild_id, station_id)
        if found is None and valid_station_id(station_id) and not is_genre(station_id):
            stored = await self._database.find_doc(station_id, db_name=STATIONS_COLLECTION, collection=GLOBAL_DB)
            found = from_station_document(stored) if stored else None
        if is_genre(station_id):
            if await self.premium.fresh(current.guild_id) is None:
                raise NoPremium
        if (
            current.kind != KIND_CUSTOM
            or isinstance(found, RuleError)
            or found is None
            or found.guild_id != current.guild_id
        ):
            raise RadioInvalid(RuleError(SOURCE_INVALID, "station"))
        updated = dataclasses.replace(current, source={"station": found.id}, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(current.id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def set_station(
        self,
        radio_id: str,
        uuid: object,
        *,
        expected_rev: int,
        updated_by: str = "",
        station_list: Sequence[str] | None | object = KEEP,
    ) -> Radio:
        """Muda a estação PRINCIPAL de uma rádio AO VIVO (o seletor de local do painel da call e da página Rádios, e o anterior/próxima). Mesmas regras do
        ``set_reserve``: ``RadioConflict`` se o ``rev`` mudou, ``RadioInvalid`` se não é rádio ao vivo ou o uuid não é válido. A reserva igual à nova
        principal é tirada. ``station_list`` é a lista de onde a estação foi escolhida (a região ou os favoritos): ``KEEP`` mantém a de antes, ``None`` ou
        uma lista curta a tira. Quem muda a estação de uma rádio ligada chama depois ``RadioManager.change_station`` (o runner guarda a principal que leu)."""
        current = self._radio(await self._find(radio_id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        if current.kind != KIND_LIVE or not valid_uuid(uuid):
            raise RadioInvalid(RuleError(SOURCE_INVALID, "station"))
        source = {**current.source, "station": uuid}
        if source.get("reserve") == uuid:
            source["reserve"] = None
        if station_list is not KEEP:
            source.pop("list", None)
            if station_list:
                source["list"] = list(station_list)  # type: ignore[arg-type]
        updated = dataclasses.replace(current, source=source, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def set_volume(self, radio_id: str, volume: object, *, expected_rev: int, updated_by: str = "") -> Radio:
        """Muda o volume de uma rádio AO VIVO (10 a 150; o padrão, 100, não fica gravado). Mesmas regras do ``set_reserve``."""
        current = self._radio(await self._find(radio_id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        if current.kind != KIND_LIVE or isinstance(volume, bool) or not isinstance(volume, int):
            raise RadioInvalid(RuleError(SOURCE_INVALID, "volume"))
        source = {**current.source, "volume": volume}
        updated = dataclasses.replace(current, source=source, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def _set_field(
        self,
        radio_id: str,
        field_name: str,
        value: object,
        *,
        expected_rev: int,
        updated_by: str,
        guild_id: object = _NO_GUILD_CHECK,
        **also: object,
    ) -> Radio:
        """Muda UM campo de cabeçalho (``look``, ``filter``) com compare-and-set no ``rev``; o valor passa pela mesma validação do documento.

        Com ``guild_id`` (qualquer valor, inclusive ``None``), a rádio relida tem que ser desse servidor; senão ``RadioNotFound``,
        sem escrever. Só quem não passa ``guild_id`` (os campos sem dono por servidor) pula a conferência."""
        if guild_id is not _NO_GUILD_CHECK and not _is_guild_id(guild_id):
            raise RadioNotFound
        current = self._radio(await self._find(radio_id))
        if current is None or (guild_id is not _NO_GUILD_CHECK and current.guild_id != guild_id):
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        updated = dataclasses.replace(current, **{field_name: value}, **also, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def set_list(self, radio_id: str, uuids: Sequence[str], *, expected_rev: int, updated_by: str = "") -> Radio:
        """Troca só a LISTA de onde a estação anda (o filtro aplicado) numa rádio AO VIVO, sem mudar a estação no ar. Lista vazia a tira; com uma estação só ela vale para o seletor (anterior e próxima pedem 2)."""
        current = self._radio(await self._find(radio_id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        if current.kind != KIND_LIVE or not current.source:
            raise RadioInvalid(RuleError(SOURCE_INVALID, "list"))
        source = {k: v for k, v in current.source.items() if k != "list"}
        if uuids:
            source["list"] = list(uuids)
        updated = dataclasses.replace(current, source=source, rev=current.rev + 1)
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio_id, to_document(checked, updated_by=updated_by), expected_rev):
            raise RadioConflict
        return checked

    async def set_look(
        self, guild_id: object, radio_id: str, look: object, *, expected_rev: int, updated_by: str = ""
    ) -> Radio:
        """A skin própria da rádio (``rules/skins.RADIO_LOOKS``); ``None`` = usar a de todas as rádios do servidor.

        Relê o documento e confere o servidor: ``guild_id`` que não é um id inteiro (``None``, texto, booleano) ou rádio de
        outro servidor = ``RadioNotFound``, sem escrever; valor fora da lista = ``RadioInvalid``. O campo antigo ``skin`` acompanha o tema (``white`` só para skin clara), para o rc anterior."""
        if not _is_guild_id(guild_id):
            raise RadioNotFound
        if look is not None and not valid_radio_look(look):
            raise RadioInvalid(RuleError(LOOK_INVALID, "look"))
        return await self._set_field(
            radio_id,
            "look",
            look,
            expected_rev=expected_rev,
            updated_by=updated_by,
            guild_id=guild_id,
            skin=legacy_radio_skin(look),
        )

    async def set_skin(
        self, guild_id: object, radio_id: str, skin: object, *, expected_rev: int, updated_by: str = ""
    ) -> Radio:
        """O visual de antes do 2.3 (``black`` ou ``white``), gravado como a skin própria da rádio. ``RadioInvalid`` para
        qualquer outro valor; rádio de outro servidor = ``RadioNotFound``."""
        if skin not in SKINS:
            raise RadioInvalid(RuleError(SKIN_INVALID, "skin"))
        return await self.set_look(guild_id, radio_id, skin, expected_rev=expected_rev, updated_by=updated_by)

    async def set_filter(self, radio_id: str, node_id: object, *, expected_rev: int, updated_by: str = "") -> Radio:
        """Lembra o último filtro de local aplicado (id do nó da árvore; ``None`` o esquece). Vale para as duas espécies de rádio."""
        return await self._set_field(radio_id, "filter", node_id, expected_rev=expected_rev, updated_by=updated_by)

    async def save_config(self, radio: Radio, *, expected_rev: int, updated_by: str = "") -> Radio:
        """Grava canal, tipo e fonte de uma rádio já configurada (``/radio setup`` e a página Rádios). Chat, ``enabled`` e ``rev`` são os do banco:
        quem pede só leva o que o compare-and-set em ``expected_rev`` confirma. ``RadioConflict`` se o ``rev`` mudou; ligada e com outro canal ou
        tipo, ``RadioConflict`` também (o desligar vem antes)."""
        current = self._radio(await self._find(radio.id))
        if current is None:
            raise RadioNotFound
        if current.rev != expected_rev:
            raise RadioConflict
        if current.enabled and (current.channel_id, current.kind) != (radio.channel_id, radio.kind):
            raise RadioConflict
        updated = dataclasses.replace(
            current,
            channel_id=radio.channel_id,
            kind=radio.kind,
            source=dict(radio.source),
            panel_message_id=radio.panel_message_id,
            clock_started_at=radio.clock_started_at,
            rev=current.rev + 1,
        )
        checked = check_radio(to_document(updated))
        if isinstance(checked, RuleError):
            raise RadioInvalid(checked)
        if not await self._save(radio.id, to_document(checked, updated_by=updated_by), current.rev):
            raise RadioConflict
        return checked

    async def ensure_clock(self, radio: Radio) -> Radio:
        """A rádio ligada com o relógio virtual gravado: documento antigo (sem ``clock_started_at``) ganha a época de agora, uma vez."""
        if radio.clock_started_at is not None:
            return radio
        for _ in range(CAS_ATTEMPTS):
            current = self._radio(await self._find(radio.id))
            if current is None:
                raise RadioNotFound
            if current.clock_started_at is not None:
                return current
            stamped = dataclasses.replace(current, clock_started_at=time.time(), rev=current.rev + 1)
            if await self._save(radio.id, to_document(stamped), current.rev):
                return stamped
        raise RadioConflict

    async def set_panel_message(self, radio_id: str, message_id: Optional[int]) -> None:
        """Guarda o id da mensagem do painel da rádio (sem conflito para quem chama: relê e tenta de novo)."""
        for _ in range(CAS_ATTEMPTS):
            current = self._radio(await self._find(radio_id))
            if current is None:
                raise RadioNotFound
            updated = dataclasses.replace(current, panel_message_id=message_id, rev=current.rev + 1)
            if await self._save(radio_id, to_document(updated), current.rev):
                return
        raise RadioConflict

    async def delete(self, radio_id: str) -> None:
        """Apaga a rádio; se estava ligada, devolve a vaga (uma transição como outra qualquer).

        Apaga com o ``rev`` do desligamento: um ``/radio on`` entre desligar e apagar faz o apagar perder e a volta desliga de novo (a vaga volta)
        antes de tentar outra vez. ``RadioConflict`` só se perder ``CAS_ATTEMPTS`` vezes seguidas."""
        for _ in range(CAS_ATTEMPTS):
            disabled = await self.set_enabled(radio_id, False, updated_by="delete")
            try:
                deleted = await self._database.delete_doc_cas(
                    radio_id, expected_rev=disabled.rev, db_name=RADIOS_DB, collection=GLOBAL_DB
                )
            except Exception as error:  # noqa: BLE001
                logger.warning("Rádio não apagada (%s)", type(error).__name__)
                raise RadioUnavailable from error
            if deleted:
                return
        raise RadioConflict

    # ------------------------------------------------------------------ transições (R-2)

    async def set_enabled(
        self, radio_id: str, enabled: bool, *, updated_by: str = "", allow_no_source: bool = False
    ) -> Radio:
        """Liga ou desliga. Idempotente: pedir o estado em que já está não muda nada, nem o contador.

        **Ligar reserva a vaga ANTES de gravar ``enabled``**, então o contador nunca fica abaixo do número de rádios ligadas (um desligamento
        concorrente não consegue devolver uma vaga que ainda não foi reservada). Se a gravação perde a disputa ou falha, a vaga volta. Depois de
        ligar, o premium é conferido de novo: uma revogação que passou entre a reserva e a gravação não deixa rádio ligada. **Desligar grava
        primeiro e devolve a vaga depois**, só quem ganhou a transição, e as duas escritas terminam mesmo que quem pediu seja cortado no
        meio (``_disable``). ``NoPremium``/``NoRoom`` deixam a rádio como estava.
        """
        for _ in range(CAS_ATTEMPTS):
            current = self._radio(await self._find(radio_id))
            if current is None:
                raise RadioNotFound
            if current.enabled == enabled:
                return current
            if enabled and not allow_no_source and not source_chosen(current):
                raise RadioInvalid(RuleError(SOURCE_INVALID, "source"))  # configurada, mas sem estação: não liga
            changed = dataclasses.replace(current, enabled=enabled, rev=current.rev + 1)
            if enabled:  # ligar de verdade começa a programação virtual agora; o reinício do bot a continua dessa época
                changed = dataclasses.replace(changed, clock_started_at=time.time())
            if not enabled:
                if not await self._disable(changed, current.rev, updated_by):
                    continue  # outro escritor passou na frente: relê (a transição pode já ter sido feita por ele)
                return changed
            if not await self.premium.reserve(current.guild_id):
                if await self.premium.fresh(current.guild_id) is None:
                    raise NoPremium
                raise NoRoom
            try:
                won = await self._save(radio_id, to_document(changed, updated_by=updated_by), current.rev)
            except BaseException:
                await self._give_back(current.guild_id)
                raise
            if not won:
                await self._give_back(current.guild_id)
                continue
            if await self.premium.fresh(current.guild_id) is None:  # revogada entre a reserva e a gravação
                await self._force_disable(changed, updated_by)
                raise NoPremium
            return changed
        raise RadioConflict

    async def _disable(self, off: Radio, expected_rev: int, updated_by: str) -> bool:
        """Grava a rádio desligada e devolve a vaga numa tarefa própria: um corte (prazo ou cancelamento) só encerra a ESPERA. Sem isso, um
        corte entre as duas escritas deixaria a vaga presa, porque repetir o pedido já encontra a rádio desligada. O CAS em ``rev`` dá a
        transição a um só, então a vaga volta uma vez só. Um processo que morre no meio fica para o ``reconcile`` da subida."""
        task = asyncio.create_task(self._save_off_and_release(off, expected_rev, updated_by))
        self._disabling.add(task)
        task.add_done_callback(self._disabling.discard)
        try:
            await asyncio.wait({task})  # não cancela a tarefa quando quem espera é cancelado
        except asyncio.CancelledError:
            task.add_done_callback(_log_late_failure)
            raise
        return task.result()

    async def _save_off_and_release(self, off: Radio, expected_rev: int, updated_by: str) -> bool:
        if not await self._save(off.id, to_document(off, updated_by=updated_by), expected_rev):
            return False
        await self.premium.release(off.guild_id)
        return True

    async def _give_back(self, guild_id: int) -> None:
        """Devolve a vaga reservada de uma ligação que não aconteceu (falha aqui só deixa o contador alto até a próxima subida)."""
        try:
            await self.premium.release(guild_id)
        except RadioUnavailable:
            logger.warning("Vaga de rádio não devolvida; o recálculo da subida corrige")

    async def _force_disable(self, radio: Radio, updated_by: str) -> bool:
        """Desliga SEM devolver vaga (o contador é recalculado/zerado por quem chama). ``True`` se a transição foi nossa."""
        for _ in range(CAS_ATTEMPTS):
            current = self._radio(await self._find(radio.id))
            if current is None or not current.enabled:
                return False
            off = dataclasses.replace(current, enabled=False, rev=current.rev + 1)
            if await self._save(radio.id, to_document(off, updated_by=updated_by), current.rev):
                return True
        raise RadioConflict

    async def disable_all_in_guild(self, guild_id: int, *, updated_by: str = "system") -> list[Radio]:
        """Desliga as rádios ligadas do servidor, em todos os bots (revogação do premium, R-1). Devolve as que desligou.

        Cada desligamento é uma transição (devolve a vaga, se o documento do premium ainda existe). Quem chama para o runner e o player
        de cada uma: sem isso a rádio segue tocando mesmo desligada no banco.
        """
        off: list[Radio] = []
        for radio in await self.list_for_guild(guild_id):
            if radio.enabled:
                try:
                    result = await self.set_enabled(radio.id, False, updated_by=updated_by)
                except RadioNotFound:
                    continue
                if not result.enabled:
                    off.append(result)
        return off

    async def revoke_premium(self, guild_id: int, *, updated_by: str = "owner") -> list[Radio]:
        """A revogação inteira (R-1): 1) apaga o premium, 2) desliga as rádios do servidor em todos os bots. Devolve as desligadas."""
        await self.premium.revoke(guild_id)
        return await self.disable_all_in_guild(guild_id, updated_by=updated_by)

    # ------------------------------------------------------------------ subida

    async def reconcile(self) -> ReconcileReport:
        """Recalcula o contador de cada servidor a partir das rádios realmente ligadas e desliga o que passa do teto ou do premium."""
        without = over = fixed = 0
        by_guild: dict[int, list[Radio]] = {}
        for radio in await self.list_enabled():
            by_guild.setdefault(radio.guild_id, []).append(radio)
        for guild_id, radios in by_guild.items():
            premium = await self.premium.fresh(guild_id)
            if premium is None:
                for radio in radios:
                    without += int(await self._force_disable(radio, "boot"))
                continue
            kept = radios[:MAX_PER_GUILD]
            for radio in radios[MAX_PER_GUILD:]:
                over += int(await self._force_disable(radio, "boot"))
            if premium.active != len(kept):
                fixed += 1
                await self.premium.set_active(guild_id, len(kept))
        for premium in await self.premium.all():
            if premium.guild_id not in by_guild and premium.active != 0:
                fixed += 1
                await self.premium.set_active(premium.guild_id, 0)  # contador sobrando sem nenhuma rádio ligada
        return ReconcileReport(without_premium=without, over_cap=over, counters_fixed=fixed)
