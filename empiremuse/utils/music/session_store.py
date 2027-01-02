"""Armazenamento das sessões do player: disco e Mongo em JSON.

Formatos (ver ``empiremuse.serialization.session``):

* disco: ``local_database/player_sessions_json/<bot>/<servidor>.json`` (atômico, 0600) e a cópia ``<servidor>.json.bak``,
  cifrados quando há chave (``empiremuse.utils.sealed_files``);
* Mongo: coleção ``player_sessions_json`` do banco do bot, um documento ``{_id, v, data}`` por servidor, com ``data`` =
  ``base64(zlib(JSON))``.

A leitura só devolve dicionários do JSON validado e confere o ``_id`` do conteúdo contra o do nome/documento. O que falhar fica
onde está, com um aviso só com o servidor e o motivo (nunca o conteúdo). As sessões do formato antigo (``player_sessions/``
e a coleção ``player_sessions``) não são lidas nem apagadas aqui; o aviso da subida está em ``legacy_notice``.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
from collections.abc import Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any

from empiremuse import paths
from empiremuse.serialization.codec import pack, unpack
from empiremuse.serialization import session as session_codec
from empiremuse.serialization.schema import DEPTH, PATTERN, VERSION, SchemaError
from empiremuse.serialization.session import MAX_BYTES, decode_session
from empiremuse.utils.data_cipher import DecryptFailed, associated_data
from empiremuse.utils.sealed_files import read_stored, write_stored

logger = logging.getLogger(__name__)

NEW_COLLECTION = "player_sessions_json"
DOCUMENT_VERSION = 1
MAX_PACKED = 12 * 1024 * 1024  # texto base64 do Mongo (8 MiB de JSON comprimido e em base64 cabem folgados)

GUILD_ID = re.compile(r"[0-9]{1,20}")
JSON_NAME = re.compile(r"[0-9]{1,20}\.json")
STORED_NAME = re.compile(r"([0-9]{1,20})\.json(?:\.bak)?")  # o JSON ou a cópia


def sessions_root() -> Path:
    return paths.RUNTIME_DIR / "local_database" / "player_sessions_json"


def sessions_dir(bot_id: int | str) -> Path:
    return sessions_root() / str(bot_id)


def session_aad(bot_id: int | str, guild_id: int | str) -> bytes:
    """O mesmo para o JSON e a cópia ``.bak``."""
    return associated_data("session", int(bot_id), str(int(guild_id)))


def _names(folder: Path, *, dirs: bool) -> list[str]:
    """Os nomes das pastas (ou dos arquivos) de ``folder``, sem seguir links; pasta ausente é vazia, outra falha de E/S levanta."""
    try:
        with os.scandir(folder) as scanner:
            return sorted(
                entry.name for entry in scanner if (entry.is_dir if dirs else entry.is_file)(follow_symlinks=False)
            )
    except FileNotFoundError:
        return []


def stored_bot_ids() -> list[int]:
    """Os bots com pasta de sessões no disco, também os que não estão no pool (falharam ao subir ou saíram da configuração)."""
    return [int(name) for name in _names(sessions_root(), dirs=True) if GUILD_ID.fullmatch(name)]


def stored_guild_ids(bot_id: int | str) -> list[int]:
    """Os servidores com JSON ou só a cópia ``.bak`` gravados para o bot."""
    found = (STORED_NAME.fullmatch(name) for name in _names(sessions_dir(bot_id), dirs=False))
    return sorted({int(match.group(1)) for match in found if match})


def _reason(error: Exception) -> str:
    """O motivo que vai ao log: o da cifra, o código do esquema ou o tipo da falha, nunca a mensagem (pode ter dado de fora)."""
    if isinstance(error, DecryptFailed):
        return error.reason
    return getattr(error, "code", type(error).__name__)


# ============================================================================ cópia e codificação (fora do laço)


def snapshot(data: dict) -> dict:
    """Cópia dos dados do player, tirada NO laço antes de a codificação ir para a thread.

    O player continua mudando o ``info`` das faixas e as filas; a thread só lê a cópia. Custa ~0,1 s no teto (a validação
    e a codificação, que custam ~0,9 s, é que saem do laço).
    """
    try:
        return copy.deepcopy(data)
    except RecursionError:
        raise SchemaError("", DEPTH) from None


def encode_for_mongo(copy_of_data: dict) -> dict:
    """O documento da coleção nova a partir da cópia dos dados (tudo numa thread)."""
    return new_document(session_codec.encode_session(copy_of_data))


def encode_for_disk(bot_id: int | str, guild_id: int | str, copy_of_data: dict) -> bool:
    """Codifica e grava o arquivo da sessão (tudo numa thread) e devolve ``True``; ``SchemaError`` se os dados não valem, ``OSError`` se não
    gravou."""
    write_session_file(bot_id, guild_id, session_codec.encode_session(copy_of_data))
    return True


# ============================================================================ disco


def write_session_file(bot_id: int | str, guild_id: int | str, raw: bytes) -> None:
    """Grava o JSON da sessão e a cópia ``.bak``; falha ao gravar o JSON levanta ``OSError`` e deixa o antigo."""
    path = sessions_dir(bot_id) / f"{int(guild_id)}.json"
    aad = session_aad(bot_id, guild_id)
    write_stored(path, raw, aad)
    try:
        write_stored(path.with_name(f"{path.name}.bak"), raw, aad)
    except OSError as error:
        logger.warning("Cópia da sessão não gravada: servidor %s, motivo %s", guild_id, _reason(error))


def read_local_sessions(bot_id: int | str) -> list[dict]:
    """As sessões válidas de ``player_sessions_json/<bot>/``; arquivo ruim é pulado e mantido."""
    try:
        with os.scandir(sessions_dir(bot_id)) as scanner:
            entries = sorted(scanner, key=lambda entry: entry.name)
    except OSError:
        return []
    sessions = []
    for entry in entries:
        try:
            if not JSON_NAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                continue
            guild_id = int(entry.name[:-5])
            raw = read_stored(Path(entry.path), MAX_BYTES, session_aad(bot_id, guild_id))
            sessions.append(decode_session(raw, expected_id=guild_id))
        except (OSError, SchemaError, DecryptFailed) as error:
            logger.warning("Sessão do player ignorada: arquivo %s, motivo %s", entry.name[:25], _reason(error))
    return sessions


def mark_local_session(bot_id: int | str, guild_id: int | str, change: Callable[[dict], bool]) -> int:
    """Aplica ``change`` ao JSON da sessão e à cópia ``.bak``, cada um lido de novo; grava (atômico) os que mudaram e devolve quantos.

    Quem chama segura a vez da sessão. Arquivo ausente é pulado; arquivo que o esquema recusa também (a retomada não o lê), com aviso.
    Arquivo cifrado que não abre pode ter faixas da pessoa: fica como está, o outro é marcado e ``DecryptFailed`` levanta no fim. Falha de
    E/S levanta ``OSError`` e deixa o arquivo como estava."""
    guild = int(guild_id)
    aad = session_aad(bot_id, guild)
    unopened: DecryptFailed | None = None
    path = sessions_dir(bot_id) / f"{guild}.json"
    changed = 0
    for target in (path, path.with_name(f"{path.name}.bak")):
        try:
            data = decode_session(read_stored(target, MAX_BYTES, aad), expected_id=guild)
        except FileNotFoundError:
            continue
        except SchemaError as error:
            logger.warning("Sessão do player não marcada: servidor %s, motivo %s", guild, error.code)
            continue
        except DecryptFailed as error:
            logger.warning("Sessão do player não marcada: servidor %s, motivo %s", guild, error.reason)
            unopened = error
            continue
        if change(data):
            write_stored(target, session_codec.encode_session(data), aad)
            changed += 1
    if unopened is not None:
        raise unopened
    return changed


def delete_local_session(bot_id: int | str, guild_id: int | str) -> None:
    """Remove o JSON e a cópia do servidor; o que não existe é ignorado."""
    guild = int(guild_id)
    targets = (
        sessions_dir(bot_id) / f"{guild}.json",
        sessions_dir(bot_id) / f"{guild}.json.bak",
    )
    for path in targets:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            logger.warning("Sessão do player não removida: servidor %s, motivo %s", guild, _reason(error))


# ============================================================================ Mongo


def _document_guild(document: dict) -> int:
    identifier = document.get("_id")
    if type(identifier) is not str or not GUILD_ID.fullmatch(identifier):
        raise SchemaError("_id", PATTERN)
    return int(identifier)


def _label(document: dict) -> str:
    """O ``_id`` do documento para o log, só se parecer um servidor (o resto pode ser qualquer texto)."""
    identifier = document.get("_id")
    return identifier if type(identifier) is str and GUILD_ID.fullmatch(identifier) else "inválido"


def new_document(raw: bytes) -> dict:
    return {"v": DOCUMENT_VERSION, "data": pack(raw)}


def decode_document(document: dict) -> dict:
    """A sessão de um documento da coleção nova (versão, tamanho, envelope, esquema e ``_id``) ou ``SchemaError``."""
    guild_id = _document_guild(document)
    version = document.get("v")
    if type(version) is not int or version != DOCUMENT_VERSION:
        raise SchemaError("v", VERSION)
    raw = unpack(document.get("data"), max_packed=MAX_PACKED, max_unpacked=MAX_BYTES)
    return decode_session(raw, expected_id=guild_id)


async def read_mongo_sessions(database: Any, db_name: str) -> list[dict]:
    """As sessões válidas da coleção nova, lidas por cursor; documento ruim é pulado e mantido."""
    loop = asyncio.get_running_loop()
    sessions = []
    async with aclosing(database.iter_data(db_name=db_name, collection=NEW_COLLECTION)) as cursor:
        async for document in cursor:
            try:
                sessions.append(await loop.run_in_executor(None, decode_document, document))
            except SchemaError as error:
                logger.warning("Sessão do player ignorada: servidor %s, motivo %s", _label(document), error.code)
    return sessions


async def mark_mongo_session(database: Any, db_name: str, guild_id: int | str, change: Callable[[dict], bool]) -> int:
    """Aplica ``change`` ao documento do servidor, lido de novo; grava se mudou e devolve 1 (0 sem documento ou sem mudança).

    Quem chama segura a vez da sessão. Documento que o esquema recusa é pulado com aviso; falha do banco levanta."""
    loop = asyncio.get_running_loop()
    guild = str(int(guild_id))
    async with aclosing(
        database.iter_data(db_name=db_name, collection=NEW_COLLECTION, filter={"_id": guild})
    ) as cursor:
        documents = [document async for document in cursor]
    changed = 0
    for document in documents:
        try:
            data = await loop.run_in_executor(None, decode_document, document)
        except SchemaError as error:
            logger.warning("Sessão do player não marcada: servidor %s, motivo %s", guild, error.code)
            continue
        if change(data):
            new = await loop.run_in_executor(None, encode_for_mongo, data)
            await database.update_data(id_=guild, data=new, collection=NEW_COLLECTION, db_name=db_name)
            changed += 1
    return changed


async def delete_mongo_session(database: Any, db_name: str, guild_id: int | str) -> None:
    """Remove o documento do servidor."""
    await database.delete_data(id_=str(guild_id), db_name=db_name, collection=NEW_COLLECTION)
