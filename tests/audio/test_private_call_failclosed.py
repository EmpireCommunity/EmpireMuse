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
from tests.audio.test_skins_caracterizacao import STATIC, _everything_shown, _secret_player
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
    monkeypatch.setattr(jukebox_panel, "_rule_failed_logged_at", None)
    caplog.set_level(logging.DEBUG, logger=jukebox_panel.logger.name)

    for _ in range(3):
        jukebox_panel.player_hides_or_unknown(object())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None and "RuntimeError" in warnings[0].getMessage()
    assert "regra quebrada" not in warnings[0].getMessage()


@pytest.mark.regression
@pytest.mark.critical
def test_when_the_rule_raises_every_direct_caller_hides(monkeypatch):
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
