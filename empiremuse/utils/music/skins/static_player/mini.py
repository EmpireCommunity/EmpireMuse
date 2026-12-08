# -*- coding: utf-8 -*-
import datetime
import itertools
from os.path import basename

import disnake

from empiremuse.utils.music.jukebox_ui import autoplay_label
from empiremuse.rules.i18n import fit
from empiremuse.utils.branding import asset_url
from empiremuse.utils.music.converters import (
    time_format,
    fix_characters,
    get_button_style,
    music_source_image,
    md_bracketed,
    md_link,
)
from empiremuse.utils.music.models import LavalinkPlayer
from empiremuse.utils.others import PlayerControls
from empiremuse.utils.music.app_emojis import emoji as app_emoji
from empiremuse.utils.jukebox_panel import player_hides_or_unknown
from empiremuse.utils.music.private_call import details_shown


class MiniStaticSkin:
    __slots__ = ("name", "preview")

    def __init__(self):
        self.name = basename(__file__)[:-3] + "_static"
        self.preview = asset_url("skin_static_mini_preview.png")

    def setup_features(self, player: LavalinkPlayer):
        player.mini_queue_feature = False
        player.controller_mode = True
        player.auto_update = 0
        player.hint_rate = player.bot.config["HINT_RATE"]
        player.static = True

    def load(self, player: LavalinkPlayer) -> dict:
        data = {
            "content": None,
            "embeds": [],
        }

        embed_color = player.bot.get_color(player.guild.me)

        embed = disnake.Embed(
            color=embed_color,
            description=f"-# {md_link(player.current.single_title, player.current.uri or player.current.search_uri)}",
        )
        embed_queue = None
        queue_size = len(player.queue)

        if not player.paused:
            embed.set_author(
                name=player.tr("player.now_playing"),
                icon_url=music_source_image(player.current.info["sourceName"]),
            )

        else:
            embed.set_author(name=player.tr("player.paused"), icon_url=asset_url("player_pause_icon.png"))

        if player.current.track_loops:
            embed.description += f" `[🔂 {player.current.track_loops}]`"

        elif player.loop:
            if player.loop == "current":
                embed.description += player.tr("player.current_song_2")
            else:
                embed.description += player.tr("player.queue_2")

        if not player.current.autoplay:
            if details_shown(player):  # call privada: sem quem pediu
                embed.description += f" {md_bracketed(f'<@{player.current.requester}>')}"
        else:
            try:
                embed.description += f" {md_bracketed(md_link(player.tr('player.recommended'), player.current.info['extra']['related']['uri']))}"
            except Exception:
                embed.description += f"` [{player.tr('player.recommended')}]`"

        duration = "🔴 Livestream" if player.current.is_stream else time_format(player.current.duration)

        embed.add_field(
            name=player.tr("player.duration_2", app_emoji=str(app_emoji(player.bot, "history"))),
            value=f"```ansi\n[34;1m{duration}[0m\n```",
        )
        embed.add_field(
            name=player.tr("player.uploader_artist", app_emoji=str(app_emoji(player.bot, "microphone"))),
            value=f"```ansi\n[34;1m{fix_characters(player.current.author, 18)}[0m\n```",
        )

        if player.command_log and not player_hides_or_unknown(
            player
        ):  # call privada, fora do chat dela: sem a última ação
            embed.add_field(
                name=player.tr("player.last_interaction_5", command_log_emoji=str(player.command_log_emoji)),
                value=f"{player.command_log}",
                inline=False,
            )

        embed.set_image(url=player.current.thumb or asset_url("player_equalizer_2.gif"))

        if queue_size:
            queue_txt = ""

            has_stream = False

            current_time = (
                disnake.utils.utcnow()
                - datetime.timedelta(milliseconds=player.position)
                + datetime.timedelta(milliseconds=player.current.duration)
            )

            queue_duration = 0

            for n, t in enumerate(player.queue):
                if t.is_stream:
                    has_stream = True

                elif n != 0:
                    queue_duration += t.duration

                if n > 7:
                    if has_stream:
                        break
                    continue

                if has_stream:
                    duration = time_format(t.duration) if not t.is_stream else player.tr("player.live_badge")

                    queue_txt += (
                        f"`┌ {n + 1})` {md_link(t.title, t.uri, limit=34)}\n"
                        f"`└` {app_emoji(player.bot, 'history')} `{duration}`"
                        + (player.tr("player.repeats", track_loops=str(t.track_loops)) if t.track_loops else "")
                        + (f" **|** {app_emoji(player.bot, 'user')} <@{t.requester}>" if details_shown(player) else "")
                        + "\n"
                    )

                else:
                    duration = (
                        f"<t:{int((current_time + datetime.timedelta(milliseconds=queue_duration)).timestamp())}:R>"
                    )

                    queue_txt += (
                        f"-# `┌ {n + 1})` {md_link(t.title, t.uri, limit=34)}\n"
                        f"-# `└` {app_emoji(player.bot, 'history')} {duration}"
                        + (player.tr("player.repeats", track_loops=str(t.track_loops)) if t.track_loops else "")
                        + (f" **|** {app_emoji(player.bot, 'user')} <@{t.requester}>" if details_shown(player) else "")
                        + "\n"
                    )

            embed_queue = disnake.Embed(
                title=player.tr("player.songs_in_the_queue_2", queue_size=str(queue_size)),
                color=player.bot.get_color(player.guild.me),
                description=f"\n{queue_txt}",
            )

            if (
                not has_stream
                and not player.loop
                and not player.keep_connected
                and not player.paused
                and not player.current.is_stream
            ):
                embed_queue.description += player.tr(
                    "player.the_songs_end_t_r_4",
                    app_emoji=str(app_emoji(player.bot, "history")),
                    timestamp=str(
                        int(
                            (
                                current_time + datetime.timedelta(milliseconds=queue_duration + player.current.duration)
                            ).timestamp()
                        )
                    ),
                )

        elif player.queue_autoplay:
            queue_txt = ""

            has_stream = False

            current_time = (
                disnake.utils.utcnow()
                - datetime.timedelta(milliseconds=player.position)
                + datetime.timedelta(milliseconds=player.current.duration)
            )

            queue_duration = 0

            for n, t in enumerate(player.queue_autoplay):
                if t.is_stream:
                    has_stream = True

                elif n != 0:
                    queue_duration += t.duration

                if n > 7:
                    if has_stream:
                        break
                    continue

                if has_stream:
                    duration = time_format(t.duration) if not t.is_stream else player.tr("player.live_badge")

                    queue_txt += (
                        f"`┌ {n + 1})` {md_link(t.title, t.uri, limit=34)}\n"
                        f"`└` {app_emoji(player.bot, 'history')} `{duration}`"
                        + (player.tr("player.repeats", track_loops=str(t.track_loops)) if t.track_loops else "")
                        + f" **|** {app_emoji(player.bot, 'like')} `{player.tr('player.recommended')}`\n"
                    )

                else:
                    duration = (
                        f"<t:{int((current_time + datetime.timedelta(milliseconds=queue_duration)).timestamp())}:R>"
                    )

                    queue_txt += (
                        f"-# `┌ {n + 1})` {md_link(t.title, t.uri, limit=34)}\n"
                        f"-# `└` {app_emoji(player.bot, 'history')} {duration}"
                        + (player.tr("player.repeats", track_loops=str(t.track_loops)) if t.track_loops else "")
                        + f" **|** {app_emoji(player.bot, 'like')} `{player.tr('player.recommended')}`\n"
                    )

            embed_queue = disnake.Embed(
                title=player.tr("player.next_recommended_songs"),
                color=player.bot.get_color(player.guild.me),
                description=f"\n{queue_txt}",
            )

        if player.current_hint:
            embed.set_footer(text=player.tr("player.tip", current_hint=str(player.current_hint)))

        data["embeds"] = [embed_queue, embed] if embed_queue else [embed]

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
    return MiniStaticSkin()
