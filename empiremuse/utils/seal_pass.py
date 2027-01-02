"""A passada da subida que cifra as filas salvas e as sessões do player deixadas em texto puro no disco, ou com a chave antiga.

Roda em segundo plano, um dono por vez, na mesma vez das gravações e dos apagamentos dele: relê o arquivo ali e pula o que já saiu, então nunca
recria um arquivo apagado. O que não abre fica como está. Sem chave, só remove os temporários que uma queda deixou. Só totais e motivos no log.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from empiremuse.serialization import queue as queue_codec
from empiremuse.serialization import session as session_codec
from empiremuse.serialization.schema import SchemaError
from empiremuse.utils.data_cipher import DecryptFailed
from empiremuse.utils.music import session_store
from empiremuse.utils.sealed_files import finish_in_thread, needs_sealing, reseal

logger = logging.getLogger(__name__)

PAUSE_S = 0.05  # depois de cada dono com trabalho, para não disputar o disco e a CPU com a subida
_ID = r"(?P<id>0|[1-9][0-9]{0,19})\.json"
_TMP = r"(?P<tmp>\.[a-z0-9_]{8}\.tmp)?"  # o sufixo aleatório é o do ``mkstemp``
QUEUE_NAME = re.compile(_ID + _TMP)
SESSION_NAME = re.compile(_ID + r"(?:\.bak)?" + _TMP)


@dataclass(frozen=True)
class _Folder:
    path: Path
    name: re.Pattern[str]
    max_bytes: int
    aad: Callable[[int], bytes]
    lock: Callable[[int], asyncio.Lock]


async def _folders(pool: Any) -> list[_Folder]:
    # importação tardia: os dois importam o cliente do bot. No laço, nunca na thread: a carga do cog executa o módulo no laço
    from empiremuse.cogs.player_resume import session_lock
    from empiremuse.utils.music import saved_queue

    queues = _Folder(
        saved_queue.queues_dir(), QUEUE_NAME, queue_codec.MAX_BYTES, saved_queue.queue_aad, pool.user_locks.lock
    )
    return [queues] + [
        _Folder(
            session_store.sessions_dir(bot_id),
            SESSION_NAME,
            session_codec.MAX_BYTES,
            partial(session_store.session_aad, bot_id),
            partial(session_lock, pool, bot_id),
        )
        for bot_id in await asyncio.to_thread(session_store.stored_bot_ids)
    ]


def _has_work(path: Path) -> bool:
    try:
        return needs_sealing(path)
    except OSError:
        return True  # quem conta a falha é a vez do dono


def _pending(folder: _Folder) -> dict[int, list[str]]:
    """Os arquivos por cifrar e os temporários órfãos, por dono; só o cabeçalho de cada um é lido."""
    found: dict[int, list[str]] = {}
    try:
        with os.scandir(folder.path) as entries:
            for entry in entries:
                match = folder.name.fullmatch(entry.name)
                if match is None or not entry.is_file(follow_symlinks=False):
                    continue
                if match["tmp"] or _has_work(Path(entry.path)):
                    found.setdefault(int(match["id"]), []).append(entry.name)
    except FileNotFoundError:
        pass
    return found


def _seal_files(folder: _Folder, owner: int, names: list[str]) -> Counter[str]:
    """Os arquivos de um dono, com a vez dele: ninguém mais grava ali, então um temporário é sobra de uma queda."""
    totals: Counter[str] = Counter()
    for name in names:
        path = folder.path / name
        try:
            if name.endswith(".tmp"):
                path.unlink()
                totals["orphans"] += 1
            elif needs_sealing(path):  # uma gravação depois da listagem já o deixou na chave atual
                totals["resealed" if reseal(path, folder.max_bytes, folder.aad(owner)) else "sealed"] += 1
        except FileNotFoundError:
            continue  # apagado (ou terminado) depois da listagem
        except (DecryptFailed, SchemaError) as error:
            totals[f"unreadable:{error.reason if isinstance(error, DecryptFailed) else error.code}"] += 1
        except OSError:
            totals["failed"] += 1
    return totals


async def seal_files(pool: Any, *, sleep: Callable[[float], Awaitable[object]] = asyncio.sleep) -> Counter[str]:
    totals: Counter[str] = Counter()
    for folder in await _folders(pool):
        try:
            pending = await asyncio.to_thread(_pending, folder)
        except OSError:
            totals["failed"] += 1
            continue
        for owner, names in pending.items():
            async with folder.lock(owner):
                totals += await finish_in_thread(_seal_files, folder, owner, names)
            await sleep(PAUSE_S)
    return totals


def _log_totals(totals: Counter[str]) -> None:
    reasons = {key.partition(":")[2]: count for key, count in sorted(totals.items()) if key.startswith("unreadable:")}
    logger.log(
        logging.WARNING if reasons or totals["failed"] else logging.INFO,
        "Filas salvas e sessões no disco: %d cifrado(s), %d recifrado(s) com a chave atual, %d ilegível(is)%s, %d com falha de leitura ou "
        "gravação, %d temporário(s) removido(s).",
        totals["sealed"],
        totals["resealed"],
        sum(reasons.values()),
        f" ({', '.join(f'{reason}: {count}' for reason, count in reasons.items())})" if reasons else "",
        totals["failed"],
        totals["orphans"],
    )


async def run_seal_pass(pool: Any) -> None:
    """A tarefa da subida: nunca derruba o bot; o que faltar fica para a próxima."""
    try:
        _log_totals(await seal_files(pool))
    except Exception as error:  # noqa: BLE001 - só o tipo vai ao log
        logger.error(
            "Cifra das filas salvas e sessões falhou (%s); tenta de novo na próxima subida.", type(error).__name__
        )
