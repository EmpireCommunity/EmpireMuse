"""Chaves de mentira e leitura crua dos arquivos cifrados do disco (filas salvas e sessões do player)."""

from pathlib import Path

from empiremuse.utils import sealed_files
from empiremuse.utils.data_cipher import DataCipher
from empiremuse.utils.music import session_store

KEY, OLD_KEY, LOST_KEY = b"k" * 32, b"o" * 32, b"l" * 32  # inventadas


def use_key(current: bytes | None = KEY, old: bytes | None = None) -> DataCipher:
    cipher = DataCipher(current, old)
    sealed_files.install(cipher)
    return cipher


def session_at(path: Path, bot_id: int, guild_id: int) -> dict:
    """A sessão gravada em ``path`` (o JSON ou a ``.bak``), em texto puro ou cifrada."""
    raw = session_store.read_stored(path, session_store.MAX_BYTES, session_store.session_aad(bot_id, guild_id))
    return session_store.decode_session(raw, expected_id=guild_id)
