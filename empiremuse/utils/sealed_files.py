"""As filas salvas e as sessões do player no disco, cifradas com a chave dos dados (ADR-0009, "Arquivos no disco").

O arquivo inteiro é um valor ``enc:v1:<kid>:...``; o dado associado diz o tipo e o dono, então um arquivo copiado para outro nome não abre.
A leitura aceita também o JSON em texto puro de antes. Sem chave, grava em texto puro, mas nunca por cima de um arquivo cifrado.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from empiremuse.serialization.files import read_capped, write_private_atomic
from empiremuse.serialization.schema import ENCODING, TOO_BIG, SchemaError
from empiremuse.utils.data_cipher import ENCRYPTED_PREFIX, NONCE_BYTES, TAG_BYTES, DataCipher, DecryptFailed

_PREFIX = ENCRYPTED_PREFIX.encode()
_HEADER_BYTES = 16  # ``enc:v1:<kid>:``
_cipher = DataCipher(None)


class SealedFileKept(OSError):
    """Sem chave, a gravação em texto puro por cima de um arquivo cifrado é recusada: o arquivo fica como está."""


def install(cipher: DataCipher) -> None:
    """A cifra do processo, posta pela subida antes de qualquer leitura."""
    global _cipher
    _cipher = cipher


def sealed_limit(max_bytes: int) -> int:
    """O tamanho no disco de um conteúdo de ``max_bytes`` bytes cifrado."""
    return _HEADER_BYTES + 4 * -(-(max_bytes + NONCE_BYTES + TAG_BYTES) // 3)


def _header(path: Path) -> bytes:
    with open(path, "rb") as file:
        return file.read(_HEADER_BYTES)


def needs_sealing(path: Path) -> bool:
    """Há chave e o arquivo ainda não está cifrado com ela? Lê só o cabeçalho."""
    return _cipher.available and not _cipher.is_current(_header(path).decode("ascii", "replace"))


def _is_sealed(path: Path) -> bool:
    try:
        return _header(path).startswith(_PREFIX)
    except FileNotFoundError:
        return False


def read_stored(path: Path, max_bytes: int, aad: bytes) -> bytes:
    """O conteúdo em texto puro. ``DecryptFailed`` se está cifrado e não abre; ``SchemaError`` se passa do teto; ``OSError`` da leitura."""
    try:
        raw = read_capped(path, sealed_limit(max_bytes))
    except SchemaError:
        if _is_sealed(path):
            raise DecryptFailed(TOO_BIG) from None
        raise
    if raw.startswith(_PREFIX):
        return _cipher.decrypt(raw.decode("ascii", "replace"), aad).encode()
    if len(raw) > max_bytes:
        raise SchemaError("", TOO_BIG)
    return raw


def write_stored(path: Path, raw: bytes, aad: bytes) -> None:
    """Grava (atômico, 0600) já cifrado: o temporário também nunca tem texto puro quando há chave."""
    if _cipher.available:
        try:
            raw = _cipher.encrypt(raw.decode(), aad).encode()
        except UnicodeDecodeError:
            raise SchemaError("", ENCODING) from None
    elif _is_sealed(path):
        raise SealedFileKept("arquivo cifrado mantido: sem chave")
    write_private_atomic(path, raw)


def reseal(path: Path, max_bytes: int, aad: bytes) -> bool:
    """Regrava o arquivo com a chave atual; verdadeiro se ele já estava cifrado (chave antiga). Quem chama segura a vez do dono."""
    was_sealed = _is_sealed(path)
    write_stored(path, read_stored(path, max_bytes, aad), aad)
    return was_sealed


async def finish_in_thread(function: Callable[..., Any], *args: Any) -> Any:
    """``function`` numa thread. Cancelar quem espera não devolve a vez antes de a escrita terminar: a thread não para no meio."""
    work = asyncio.get_running_loop().run_in_executor(None, function, *args)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait([work])
        raise
