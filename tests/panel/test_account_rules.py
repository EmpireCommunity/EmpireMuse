"""E5 — caracterização (VERDE desde já) das regras da conta, medidas no COMPORTAMENTO dos comandos e modais.

Cada teste chama o callback real (comando, modal, view ou botão) com dublês de disnake; nenhum lê o texto do
código-fonte, então a extração das regras (F3-5b) não os quebra. Se um comando mudar, estes testes avisam que o painel
(panel/services/account*.py) precisa acompanhar, e o contrário.
"""

from types import SimpleNamespace

import pytest

from empiremuse.utils.music.audio_sources.spotify_profile import Profile, ProfilePlaylist, Status
from empiremuse.utils.music.interactions import ViewMode, fav_modals
from tests.support.modais import URL_BASE, ModalBot, adicionar_integracao
from tests.panel.helpers import ROOT

FAVORITOS, INTEGRACOES = ViewMode.fav_manager, ViewMode.integrations_manager


class TestIntegrationsRules:
    @pytest.mark.asyncio
    async def test_stored_shape_of_added_integrations_is_an_object_with_url_and_optional_avatar(self, monkeypatch):
        deezer = ModalBot()
        await adicionar_integracao(deezer, url="https://www.deezer.com/br/profile/123456")
        assert deezer.salvos_usuario[-1]["integration_links"]["【DZ】: Ana"] == {
            "url": "https://www.deezer.com/br/profile/123456",
            "avatar": f"{URL_BASE}/ana.png",
        }
        spotify = ModalBot()

        async def perfil_do_spotify(user_id, person):
            return Profile(Status.LISTED, "Bia", f"{URL_BASE}/bia.png", (ProfilePlaylist("p" * 22, "Uma"),))

        spotify.spotify = object()
        monkeypatch.setattr(fav_modals, "profile_reader", lambda hosts: SimpleNamespace(read=perfil_do_spotify))
        await adicionar_integracao(spotify, url="https://open.spotify.com/intl-pt/user/abc123?si=x")
        assert spotify.salvos_usuario[-1]["integration_links"]["【SP】: Bia"] == {
            "url": "https://open.spotify.com/user/abc123",
            "avatar": f"{URL_BASE}/bia.png",
        }
