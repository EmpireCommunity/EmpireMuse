"""``send_idle_embed`` só fixa a mensagem do controle com a permissão FIXAR MENSAGENS (``pin_messages``), não com ``manage_messages``.

Em 2025 o Discord separou "fixar mensagens" de "gerenciar mensagens" (disnake 2.12 tem ``Permissions.pin_messages``). O convite agora pede a
nova permissão; a guarda do ``pin`` tem de olhar a mesma. Fakes com ``spec`` (os ``isinstance`` do código valem); nada de rede.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import disnake
import pytest

from empiremuse.i18n import get_i18n
from empiremuse.utils.others import send_idle_embed

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]

CANAL = 123456789012345678


def alvo(permissoes: disnake.Permissions, *, fixada: bool = False, tipo=disnake.TextChannel, do_servidor=None):
    """``permissoes`` é o que o bot tem NO CANAL (``channel.permissions_for``); ``do_servidor`` o que tem no servidor (``guild_permissions``)."""
    canal = MagicMock(spec=tipo)
    canal.id = CANAL
    canal.permissions_for.return_value = permissoes
    if tipo is disnake.Thread:
        canal.parent = MagicMock(spec=disnake.TextChannel)
    mensagem = MagicMock(spec=disnake.Message)
    mensagem.channel = canal
    mensagem.guild_id = 1
    mensagem.pinned = fixada
    mensagem.edit = AsyncMock()

    async def fixar(**_):
        # o Discord só aceita o pin se o bot pode fixar NO CANAL; sem isso responde 403
        if not permissoes.pin_messages:
            raise disnake.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")

    mensagem.pin = AsyncMock(side_effect=fixar)
    eu = MagicMock()
    eu.display_avatar.replace.return_value.url = "https://cdn.exemplo/avatar.png"
    eu.guild_permissions = do_servidor if do_servidor is not None else disnake.Permissions.all()
    mensagem.author = eu
    mensagem.guild = SimpleNamespace(me=eu, id=1)
    return mensagem


async def sem_playlists(gid, scope="jukebox"):
    return ()


async def sem_global(*_a, **_k):
    return {}


def bot_falso():
    return SimpleNamespace(
        get_global_data=sem_global,
        pool=SimpleNamespace(
            servers=SimpleNamespace(playlists=SimpleNamespace(list=sem_playlists)),
            i18n=get_i18n(),
            default_static_skin="muse_text",
        ),
        music=SimpleNamespace(nodes={}),
        get_color=lambda *a: 0,
        get_global_command_named=lambda *a, **k: None,
    )


async def rodar(permissoes, **kwargs):  # kwargs: fixada, tipo, do_servidor
    mensagem = alvo(permissoes, **kwargs)
    dados = {"player_controller": {"channel": str(CANAL), "fav_links": {}}}

    await send_idle_embed(mensagem, "", bot=bot_falso(), guild_data=dados)

    return mensagem


class TestFixarMensagens:
    async def test_with_pin_messages_and_without_manage_messages_the_message_is_pinned(self):
        mensagem = await rodar(disnake.Permissions(pin_messages=True, manage_messages=False))

        mensagem.pin.assert_awaited_once()

    async def test_with_manage_messages_but_without_pin_messages_the_message_is_not_pinned(self):
        mensagem = await rodar(disnake.Permissions(pin_messages=False, manage_messages=True))

        mensagem.pin.assert_not_awaited()


@pytest.mark.regression
async def test_the_idle_embed_edit_drops_any_old_card_attachment():
    mensagem = await rodar(disnake.Permissions(pin_messages=True))

    assert mensagem.edit.await_args.kwargs["attachments"] == []


@pytest.mark.regression
async def test_the_idle_embed_on_the_thread_start_message_drops_the_card_attachment():
    mensagem = alvo(disnake.Permissions(pin_messages=True))
    thread = MagicMock(spec=disnake.Thread)
    thread.id, thread.guild_id, thread.guild = CANAL, 1, mensagem.guild
    thread.parent = MagicMock(spec=disnake.TextChannel)
    thread.parent.fetch_message = AsyncMock(return_value=mensagem)
    bot = bot_falso()
    bot.get_channel = lambda _id: thread

    await send_idle_embed(
        thread, "", bot=bot, guild_data={"player_controller": {"channel": str(CANAL), "fav_links": {}}}
    )

    assert mensagem.edit.await_args.kwargs["attachments"] == []


@pytest.mark.regression
@pytest.mark.parametrize("default", ["muse_jukebox", "muse_expanded_black", "muse_radio_portrait_white"])
async def test_an_old_skin_id_as_the_configured_default_gets_the_v2_idle(default):
    canal = MagicMock(spec=disnake.TextChannel)
    canal.id = CANAL
    canal.guild = SimpleNamespace(me=MagicMock(), id=1)
    canal.guild.me.display_avatar.replace.return_value.url = "https://cdn.exemplo/avatar.png"
    canal.send = AsyncMock(return_value=MagicMock(spec=disnake.Message, pinned=True, channel=canal))
    bot = bot_falso()
    bot.get_channel = lambda _id: canal
    bot.pool.default_static_skin = default
    dados = {"player_controller": {"channel": str(CANAL), "fav_links": {}}}

    await send_idle_embed(canal, bot=bot, guild_data=dados)

    enviado = canal.send.await_args.kwargs
    assert "embed" not in enviado and isinstance(enviado["components"][0], disnake.ui.Container)


@pytest.mark.regression
@pytest.mark.parametrize(
    ("configured", "expected", "v2_idle"),
    [("muse_expanded_black", "muse_jukebox", True), ("skin_que_nao_existe", "default", False)],
)
async def test_reloading_the_config_refreshes_the_static_default_the_idle_reads(configured, expected, v2_idle):
    from empiremuse.cogs.legacy_cmds import Owner
    from empiremuse.utils.client import BotPool

    canal = MagicMock(spec=disnake.TextChannel)
    canal.id = CANAL
    canal.guild = SimpleNamespace(me=MagicMock(), id=1)
    canal.guild.me.display_avatar.replace.return_value.url = "https://cdn.exemplo/avatar.png"
    canal.send = AsyncMock(return_value=MagicMock(spec=disnake.Message, pinned=True, channel=canal))
    bot = bot_falso()
    bot.get_channel = lambda _id: canal
    pool = bot.pool
    pool.config = {"DEFAULT_STATIC_SKIN": "default"}
    pool.default_static_skin = "default"
    pool.player_static_skins = {"default": object(), "muse_jukebox": object()}
    pool.load_cfg = lambda: {"DEFAULT_STATIC_SKIN": configured}
    pool.refresh_default_static_skin = lambda: BotPool.refresh_default_static_skin(pool)
    cog = Owner.__new__(Owner)
    cog.bot = bot

    await Owner.reloadconfig.callback(
        cog, object()
    )  # pelo painel do dono (sem contexto de prefixo): só devolve o texto
    await send_idle_embed(canal, bot=bot, guild_data={"player_controller": {"channel": str(CANAL), "fav_links": {}}})

    assert pool.default_static_skin == expected
    enviado = canal.send.await_args.kwargs
    assert ("embed" not in enviado) is v2_idle


@pytest.mark.regression
async def test_the_idle_of_a_v2_jukebox_message_is_a_container_never_an_embed():
    mensagem = alvo(disnake.Permissions(pin_messages=True))
    mensagem.flags = SimpleNamespace(is_components_v2=True)
    dados = {"player_controller": {"channel": str(CANAL), "fav_links": {}}}

    await send_idle_embed(mensagem, "ultima", bot=bot_falso(), guild_data=dados)

    enviado = mensagem.edit.await_args.kwargs
    assert enviado["embeds"] == [] and enviado["content"] is None and "embed" not in enviado
    assert isinstance(enviado["components"][0], disnake.ui.Container)


@pytest.mark.regression
async def test_the_pin_notice_is_deleted_right_after_pinning():
    from empiremuse.utils.others import pin_quietly

    mensagem = alvo(disnake.Permissions.all())
    aviso = SimpleNamespace(
        type=disnake.MessageType.pins_add,
        author=SimpleNamespace(id=mensagem.guild.me.id),
        reference=SimpleNamespace(message_id=mensagem.id),
        delete=AsyncMock(),
    )
    outro = SimpleNamespace(type=disnake.MessageType.default, author=aviso.author, reference=None, delete=AsyncMock())

    async def historico(**_):
        for item in (outro, aviso):
            yield item

    mensagem.channel.history = historico

    await pin_quietly(mensagem, reason="x")

    mensagem.pin.assert_awaited_once()
    aviso.delete.assert_awaited_once()
    outro.delete.assert_not_awaited()


@pytest.mark.regression
@pytest.mark.parametrize("as_v2", [False, None])
async def test_a_player_swap_to_v1_asks_for_a_v1_idle_whatever_the_stored_skin_is(as_v2):
    canal = MagicMock(spec=disnake.TextChannel)
    canal.id = CANAL
    canal.guild = SimpleNamespace(me=MagicMock(), id=1)
    canal.guild.me.display_avatar.replace.return_value.url = "https://cdn.exemplo/avatar.png"
    canal.send = AsyncMock(return_value=MagicMock(spec=disnake.Message, pinned=True, channel=canal))
    bot = bot_falso()
    bot.get_channel = lambda _id: canal
    bot.pool.default_static_skin = "muse_jukebox"  # a skin gravada é a C
    dados = {"player_controller": {"channel": str(CANAL), "fav_links": {}}}

    await send_idle_embed(canal, bot=bot, guild_data=dados, as_v2=as_v2)

    enviado = canal.send.await_args.kwargs
    assert ("embed" in enviado) is (as_v2 is False)
    assert as_v2 is False or isinstance(enviado["components"][0], disnake.ui.Container)
