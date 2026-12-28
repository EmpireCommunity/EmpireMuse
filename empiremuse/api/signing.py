"""Reexporta as subchaves de assinatura, que moram em ``rules/signing.py`` (regra pura, só biblioteca padrão): a API e o painel
as importam sem o painel depender da camada da API."""

from __future__ import annotations

from empiremuse.rules.signing import (
    PURPOSE_ERASURE,
    PURPOSE_JUKEBOX,
    PURPOSE_RADIO_RESET,
    PURPOSE_SERVER_PLAYLISTS,
    derive_key,
)

__all__ = ["PURPOSE_ERASURE", "PURPOSE_JUKEBOX", "PURPOSE_RADIO_RESET", "PURPOSE_SERVER_PLAYLISTS", "derive_key"]
