"""T-PZ-L1: a call privada não vaza o canal de voz nas skins estáticas e a regra de privacidade falha fechada.

Risco coberto: (1) as Clássicas estáticas citavam a call pela menção do canal, que entrega onde o bot está; (2) um
chamador direto de ``player_hides_details`` que levanta deixava a faixa ou a última ação passarem. Só o Discord é dublê.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from empiremuse.utils import jukebox_panel
from empiremuse.utils.music.skins.static_player import default, default_progressbar, embed_link
from empiremuse.music_cog.player_lifecycle import PlayerLifecycleMixin
from empiremuse.utils.music.models import np_v2
from tests.audio.test_skins_caracterizacao import NORMAL, STATIC, _everything_shown, _secret_player
from tests.utils.test_card_facts import SETTINGS, Track
from tests.utils.test_card_facts import player as card_player

CALL_MENTION = "<#700-MENCAO-DA-CALL>"


def _with_mention(*, private: bool):
    player, view = _secret_player(private=private)
    player.guild.me.voice.channel.mention = CALL_MENTION
    return view


def _broken(*_args, **_kwargs):
    raise RuntimeError("regra quebrada")


@pytest.mark.regression
@pytest.mark.critical
@pytest.mark.parametrize("skin_cls", STATIC)
def test_no_static_classic_skin_names_the_voice_channel_in_a_private_call(skin_cls):
    shown = _everything_shown(skin_cls().load(_with_mention(private=True)))

    assert CALL_MENTION not in shown


@pytest.mark.parametrize("module", [default, default_progressbar, embed_link])
def test_a_static_skin_that_names_the_call_still_does_it_in_a_public_call(module):
    skin_cls = module.DefaultStaticSkin if hasattr(module, "DefaultStaticSkin") else None
    skin_cls = skin_cls or next(
        obj for obj in vars(module).values() if isinstance(obj, type) and obj.__module__ == module.__name__
    )

    assert CALL_MENTION in _everything_shown(skin_cls().load(_with_mention(private=False)))


@pytest.mark.regression
@pytest.mark.critical
def test_the_fail_closed_helper_hides_when_the_rule_raises(monkeypatch):
    monkeypatch.setattr(jukebox_panel, "player_hides_details", _broken)

    assert jukebox_panel.player_hides_or_unknown(object()) is True


@pytest.mark.regression
def test_the_rule_failure_is_a_rate_limited_warning_without_call_or_track_data(monkeypatch, caplog):
    monkeypatch.setattr(jukebox_panel, "player_hides_details", _broken)
    monkeypatch.setattr(jukebox_panel, "_rule_failed_logged_at", {})
    now = [1000.0]
    monkeypatch.setattr(jukebox_panel, "time", SimpleNamespace(monotonic=lambda: now[0]))  # sem relógio real
    caplog.set_level(logging.DEBUG, logger=jukebox_panel.logger.name)

    for _ in range(3):
        jukebox_panel.player_hides_or_unknown(object())
    now[0] += jukebox_panel._RULE_FAILED_LOG_EVERY_S - 1  # ainda dentro do minuto: nada novo
    jukebox_panel.player_hides_or_unknown(object())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None and "RuntimeError" in warnings[0].getMessage()
    assert "regra quebrada" not in warnings[0].getMessage()
    now[0] += 1  # o minuto passou: avisa de novo
    jukebox_panel.player_hides_or_unknown(object())
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


@pytest.mark.regression
def test_the_rule_failure_warning_is_limited_per_guild_with_bounded_memory(monkeypatch, caplog):
    monkeypatch.setattr(jukebox_panel, "player_hides_details", _broken)
    monkeypatch.setattr(jukebox_panel, "_rule_failed_logged_at", {})
    monkeypatch.setattr(jukebox_panel, "_RULE_FAILED_MAX_GUILDS", 2)
    monkeypatch.setattr(jukebox_panel, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    caplog.set_level(logging.WARNING, logger=jukebox_panel.logger.name)

    for guild_id in (101, 102, 101, 102, 103):  # a falha num servidor não cala a do outro; o 103 tira o mais antigo
        jukebox_panel.player_hides_or_unknown(SimpleNamespace(guild=SimpleNamespace(id=guild_id)))

    assert len(caplog.records) == 3
    assert list(jukebox_panel._rule_failed_logged_at) == [102, 103]
    assert not any(str(guild_id) in caplog.text for guild_id in (101, 102, 103))


@pytest.mark.regression
@pytest.mark.critical
def test_when_the_rule_raises_every_direct_caller_hides(monkeypatch, caplog):
    from empiremuse.utils.music import card_facts, private_call
    from empiremuse.utils.music.models import np_steps
    from empiremuse.utils.music.skins.muse import _text

    monkeypatch.setattr(jukebox_panel, "player_hides_details", _broken)
    player, _ = _secret_player(private=False, static=True, mini_queue_feature=False, has_thread=False)
    player.node.lyric_support = True
    player.command_log = "Bia pulou a faixa"

    # A visão mascarada em vez do player de verdade, e a última ação de encerramento vazia.
    assert isinstance(private_call.skin_view(player), private_call.PrivateCallView)
    assert private_call.closing_log(player) == ""
    # O contexto das skins do EmpireMuse e o cartão.
    assert _text.is_hidden(player) is True
    assert card_facts.build(card_player(current=Track()), SETTINGS).hidden is True
    # O menu extra do player: sem o select da fila nem a letra.
    menu = SimpleNamespace(options=[])
    req = SimpleNamespace(data={"components": [None] * 5 + [menu]})
    np_steps._np_buttons_extra(player, req)
    shown = _everything_shown({"components": req.data["components"][6:]}) + str([o.value for o in menu.options])
    assert "musicplayer_lyrics" not in shown and "musicplayer_queue_dropdown" not in shown
    # Uma Clássica que recebe o player de verdade (sem a visão mascarada): a última ação não sai em nenhuma.
    for skin_cls in (param.values[0] for param in NORMAL + STATIC):
        assert player.command_log not in _everything_shown(skin_cls().load(player)), skin_cls.__name__
    # O painel desenhado como público conta como virado: a regra que falha esconde, e o redesenho é agendado.
    player.details_hidden_rendered = False
    assert PlayerLifecycleMixin._privacy_flipped(player) is True
    # A montagem do Jukebox V2 também lê a regra pelo helper que falha fechado (e que avisa no log).
    monkeypatch.setattr(jukebox_panel, "_rule_failed_logged_at", {})
    caplog.set_level(logging.WARNING, logger=jukebox_panel.logger.name)
    caplog.clear()
    assert np_v2._hides_details(player) is True
    assert any("RuntimeError" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
