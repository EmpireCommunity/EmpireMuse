# -*- coding: utf-8 -*-
import itertools
from os.path import basename

import disnake

from empiremuse.utils.music.jukebox_ui import autoplay_label
from empiremuse.rules.i18n import fit
from empiremuse.utils.branding import asset_url
from empiremuse.utils.music.converters import (
    fix_characters,
    time_format,
    get_button_style,
    music_source_image,
    md_link,
    md_code,
)
from empiremuse.utils.music.models import LavalinkPlayer
from empiremuse.utils.others import PlayerControls
from empiremuse.utils.music.app_emojis import emoji as app_emoji
from empiremuse.utils.jukebox_panel import player_hides_or_unknown
from empiremuse.utils.music.private_call import details_shown


class ClassicStaticSkin:
    __slots__ = ("name", "preview")

    def __init__(self):
        self.name = basename(__file__)[:-3] + "_static"
        self.preview = asset_url("skin_static_classic_preview.png")

    def setup_features(self, player: LavalinkPlayer):
        player.mini_queue_feature = False
        player.controller_mode = True
        player.auto_update = 0
        player.hint_rate = player.bot.config["HINT_RATE"]
        player.static = True

    def load(self, player: LavalinkPlayer) -> dict:
        data = {"content": None, "embeds": []}

        embed = disnake.Embed(color=player.bot.get_color(player.guild.me), description="")

        queue_txt = ""

        embed.description = (
            f"**{md_link(player.current.title, player.current.uri or player.current.search_uri, code=False)}**\n\n"
        )
        embed.set_image(url=player.current.thumb)
        embed_top = None

        if not player.paused:
            (embed_top or embed).set_author(
                name=player.tr("player.now_playing"), icon_url=music_source_image(player.current.info["sourceName"])
            )
        else:
            (embed_top or embed).set_author(
                name=player.tr("player.paused"), icon_url=asset_url("player_pause_icon.png")
            )

        if player.current.is_stream:
            duration = f"{app_emoji(player.bot, 'record')} **⠂Livestream**"
        else:
            duration = player.tr(
                "player.duration_3",
                app_emoji=str(app_emoji(player.bot, "history")),
                time_format=str(time_format(player.current.duration)),
            )

        txt = f"{duration}\n{app_emoji(player.bot, 'microphone')} **⠂Uploader:** {md_code(player.current.author)}\n"

        if not player.current.autoplay:
            if details_shown(player):  # call privada: sem quem pediu
                txt += player.tr(
                    "player.requested_by_2",
                    app_emoji=str(app_emoji(player.bot, "user")),
                    requester=str(player.current.requester),
                )
        else:
            try:
                mode = f" {md_link(player.tr('player.recommendation_name'), player.current.info['extra']['related']['uri'])}"
            except Exception:
                mode = player.tr("player.recommendation")
            txt += player.tr("player.added_via_2", app_emoji=str(app_emoji(player.bot, "like")), mode=str(mode))

        if player.current.playlist_name:
            txt += f"{app_emoji(player.bot, 'playlists')} **⠂{player.tr('player.playlist_prefix')}** {md_link(player.current.playlist_name, player.current.playlist_url, limit=20)}\n"

        if qsize := len(player.queue):
            data["content"] = player.tr("player.songs_in_the_queue_ansi") + "\n".join(
                f"[0;33m{(n + 1):02}[0m [0;34m[{time_format(t.duration) if not t.is_stream else '🔴 stream'}][0m [0;36m{fix_characters(t.title, 45)}[0m"
                for n, t in enumerate(itertools.islice(player.queue, 15))
            )

            if qsize > 15:
                data["content"] += player.tr(
                    "player.queue.and_more_ansi",
                    count=qsize - 15,  # só as que a lista de cima não mostra
                    ansi_0_37="\x1b[0;37m",
                    ansi_0="\x1b[0m",
                    ansi_0_35="\x1b[0;35m",
                )

            data["content"] += "```"

        elif len(player.queue_autoplay):
            data["content"] = (
                player.tr("player.next_recommended_songs_ansi")
                + "\n".join(
                    f"[0;33m{(n + 1):02}[0m [0;34m[{time_format(t.duration) if not t.is_stream else '🔴 stream'}][0m [0;36m{fix_characters(t.title, 45)}[0m"
                    for n, t in enumerate(itertools.islice(player.queue_autoplay, 15))
                )
                + "```"
            )

        if player.command_log and not player_hides_or_unknown(
            player
        ):  # call privada, fora do chat dela: sem a última ação
            txt += player.tr(
                "player.last_interaction",
                command_log_emoji=str(player.command_log_emoji),
                command_log=str(player.command_log),
            )

        embed.description += txt + queue_txt

        if player.current_hint:
            embed.set_footer(text=player.tr("player.tip", current_hint=str(player.current_hint)))
        else:
            embed.set_footer(text=str(player), icon_url=asset_url("player_loading_neon_circle.gif"))

        data["embeds"] = [embed_top, embed] if embed_top else [embed]

        data["components"] = [
            disnake.ui.Button(
                emoji=app_emoji(player.bot, "playpause"),
                custom_id=PlayerControls.pause_resume,
                style=get_button_style(player.paused),
            ),
            disnake.ui.Button(emoji=app_emoji(player.bot, "backward"), custom_id=PlayerControls.back),
            disnake.ui.Button(emoji=app_emoji(player.bot, "stop"), custom_id=PlayerControls.stop),
            disnake.ui.Button(emoji=app_emoji(player.bot, "skip"), custom_id=PlayerControls.skip),
            disnake.ui.Button(
                emoji=app_emoji(player.bot, "music_queue"),
                custom_id=PlayerControls.queue,
                disabled=not (player.queue or player.queue_autoplay),
            ),
            disnake.ui.Select(
                placeholder=fit(player.tr("player.more_options.placeholder"), 150),
                custom_id="musicplayer_dropdown_inter",
                min_values=0,
                max_values=1,
                required=False,
                options=[
                    disnake.SelectOption(
                        label=fit(player.tr("player.add_song.label"), 100),
                        emoji=app_emoji(player.bot, "add_music"),
                        value=PlayerControls.add_song,
                        description=fit(player.tr("player.add_a_song_playlist_to.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=fit(player.tr("player.add_to_your_favorites.label"), 100),
                        emoji=app_emoji(player.bot, "loved"),
                        value=PlayerControls.add_favorite,
                        description=fit(player.tr("player.add_the_current_song_to.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=fit(player.tr("player.play_from_the_start.label"), 100),
                        emoji=app_emoji(player.bot, "fast_backward"),
                        value=PlayerControls.seek_to_start,
                        description=fit(player.tr("player.go_back_to_the_start.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=fit(player.tr("player.volume.label", volume=str(player.volume)), 100),
                        emoji=app_emoji(player.bot, "volume"),
                        value=PlayerControls.volume,
                        description=fit(player.tr("player.adjust_the_volume.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=fit(player.tr("player.shuffle.label"), 100),
                        emoji=app_emoji(player.bot, "shuffle"),
                        value=PlayerControls.shuffle,
                        description=fit(player.tr("player.shuffle_the_queue_songs.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=fit(player.tr("player.readd.label"), 100),
                        emoji=app_emoji(player.bot, "playlist_add"),
                        value=PlayerControls.readd,
                        description=fit(player.tr("player.add_the_played_songs_back.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=fit(player.tr("player.repeat.label"), 100),
                        emoji=app_emoji(player.bot, "repeat_all"),
                        value=PlayerControls.loop_mode,
                        description=fit(player.tr("player.enable_disable_repeating_the_song.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=(
                            fit(
                                player.tr("player.disable_the_nightcore_effect.label")
                                if player.nightcore
                                else player.tr("player.enable_the_nightcore_effect.label"),
                                100,
                            )
                        ),
                        emoji=app_emoji(player.bot, "sound_spectrum"),
                        value=PlayerControls.nightcore,
                        description=fit(player.tr("player.effect_that_raises_the_speed.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=(
                            fit(
                                autoplay_label(player),
                                100,
                            )
                        ),
                        emoji=app_emoji(player.bot, "refresh"),
                        value=PlayerControls.autoplay,
                        description=fit(player.tr("player.automatic_song_adding_system_when.description"), 100),
                    ),
                    disnake.SelectOption(
                        label="Last.fm scrobble",
                        emoji=app_emoji(player.bot, "lastfm"),
                        value=PlayerControls.lastfm_scrobble,
                        description=fit(player.tr("player.enable_disable_scrobbling_logging_of.description"), 100),
                    ),
                    disnake.SelectOption(
                        label=(
                            fit(
                                player.tr("player.disable_restricted_mode.label")
                                if player.restrict_mode
                                else player.tr("player.enable_restricted_mode.label"),
                                100,
                            )
                        ),
                        emoji=app_emoji(player.bot, "lock"),
                        value=PlayerControls.restrict_mode,
                        description=fit(player.tr("player.restrict_mode.description"), 100),
                    ),
                ],
            ),
        ]

        if details_shown(player) and (
            queue := player.queue or player.queue_autoplay
        ):  # call privada: sem o select da fila
            data["components"].append(
                disnake.ui.Select(
                    placeholder=fit(player.tr("player.next_songs.placeholder"), 150),
                    custom_id="musicplayer_queue_dropdown",
                    min_values=0,
                    max_values=1,
                    required=False,
                    options=[
                        disnake.SelectOption(
                            label=fix_characters(f"{n + 1}. {t.single_title}", 47),
                            description=fix_characters(
                                f"[{time_format(t.duration) if not t.is_stream else '🔴 Live'}]. {t.authors_string}", 47
                            ),
                            value=f"{n:02d}.{t.title[:96]}",
                        )
                        for n, t in enumerate(itertools.islice(queue, 25))
                    ],
                )
            )

        if player.current.ytid and player.node.lyric_support:
            data["components"][5].options.append(
                disnake.SelectOption(
                    label="Visualizar letras",
                    emoji=app_emoji(player.bot, "lyrics"),
                    value=PlayerControls.lyrics,
                    description=fit(player.tr("player.get_the_lyrics_of_the.description"), 100),
                )
            )

        if isinstance(player.last_channel, disnake.VoiceChannel):
            data["components"][5].options.append(
                disnake.SelectOption(
                    label=fit(player.tr("player.automatic_status.label"), 100),
                    emoji=app_emoji(player.bot, "speaker"),
                    value=PlayerControls.set_voice_status,
                    description=fit(player.tr("player.set_up_the_voice_channel.description"), 100),
                )
            )

        return data


def load():
    return ClassicStaticSkin()
