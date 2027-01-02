"""O que cada ação faz no player, já decidida e sob ``control_lock``. Só o serviço chama estas funções.

``ui`` é opaco: só é repassado aos métodos do player que atualizam a mensagem do botão apertado; nunca decide nada.
"""

from __future__ import annotations

from typing import Any, Optional

from empiremuse.player.authority import EndAction
from empiremuse.rules.skip_vote import SongVotes
from empiremuse.utils.music.live_mark import is_live
from empiremuse.utils.music.models import playback_steps
from empiremuse.utils.music.models.event_steps import store_network_resume_position


def _radio_began(player: Any, epoch: int) -> bool:
    """Uma rádio ao vivo começou enquanto a música terminava (ela não espera o ``control_lock``): a próxima da fila não toca por cima."""
    return player.radio_mode is not None and player.radio_epoch != epoch


async def end_song(player: Any, ui: Any = None, *, start_paused: bool = False) -> None:
    """O efeito do ``/skip``: sem repetir a música nem as voltas dela. ``start_paused``: a próxima começa pausada."""
    if player.loop == "current":
        player.loop = False
    track = player.current or player.last_track
    if track is not None:
        track.info["extra"]["track_loops"] = 0
    epoch = player.radio_epoch
    await player.track_end(ignore_track_loop=True)
    if _radio_began(player, epoch):
        return
    player.ignore_np_once = True
    await player.process_next(inter=ui, start_paused=start_paused)


async def go_back(player: Any, ui: Any = None) -> None:
    """Volta para a música anterior; a atual vai para o começo da fila (a ao vivo nunca volta à fila)."""
    try:
        track = player.played.pop()
    except IndexError:
        track = player.queue.pop()
    if not track and player.autoplay and player.queue_autoplay:
        track = player.queue_autoplay.pop()
    current = player.current
    if current and not is_live(current) and (player.autoplay or not current.autoplay):
        player.queue.appendleft(
            current
        )  # a do autoplay também: a lista dele só guarda a próxima, e outra seria escolhida
    player.last_track = None
    player.queue.appendleft(track)
    if player.loop == "current":
        player.loop = False
    player.ignore_np_once = True
    if not player.current:
        await player.process_next(inter=ui)
        return
    player.is_previows_music = True
    epoch = player.radio_epoch
    await player.track_end()
    if _radio_began(player, epoch):
        return
    await player.process_next(inter=ui, force_np=True)


def reset_votes(player: Any) -> None:
    current = player.current
    player.votes = SongVotes(current.unique_id if current is not None else "")


async def restart(player: Any) -> None:
    """Recomeça a música atual: pedido de uma pessoa, então as três contagens zeram."""
    await player.seek(0)
    reset_votes(player)


async def end_current(player: Any, action: EndAction, ui: Any = None) -> None:
    """Termina a música ou o player. Só o ``_end_current`` do serviço chama (direto ou por votação)."""
    if action is EndAction.STOP:
        await player.destroy(inter=ui)
    elif action is EndAction.BACK:
        await go_back(player, ui)
    else:
        await end_song(player, ui)


async def play_next(player: Any) -> None:
    """Termina a música atual, sem ela se repetir, e toca a próxima da fila."""
    if player.loop == "current":
        player.loop = False
    player.current.info["extra"]["track_loops"] = 0
    epoch = player.radio_epoch
    await player.track_end(ignore_track_loop=True)
    if not _radio_began(player, epoch):
        await player.process_next()


async def rest(player: Any) -> None:
    """A rádio parou para uma música que não entrou: sem nada para tocar, o tempo ocioso começa."""
    if player.current is None and not player.queue and not player.locked:  # travado: outra música carrega
        await playback_steps.go_idle(player)


async def rest_if_forgotten(player: Any) -> None:
    """Um player que entrou na call sem música para tocar, só com um pedido que espera o DJ: o tempo ocioso começa, se ainda não corre."""
    busy = player.radio_mode is not None or player.station is not None
    if not busy and getattr(player, "idle_task", None) is None:
        await rest(player)


def find_in_queue(player: Any, track_id: str) -> Optional[tuple[Any, int, bool]]:
    """A música ``track_id`` na fila (ou nas sugestões do autoplay, se a fila está vazia): (música, posição, é do autoplay)."""
    source, autoplay = (player.queue, False) if player.queue else (player.queue_autoplay, True)
    for index, track in enumerate(source):
        if track.unique_id == track_id:
            return track, index, autoplay
    return None


async def jump(player: Any, found: tuple[Any, int, bool], play_only: bool, ui: Any = None) -> None:
    """Pula para a música escolhida: as que vinham antes vão para o fim da fila (ou, com ``play_only``, ficam onde estão). A sugestão do
    autoplay só existe com a fila vazia: ela passa para a fila e toca."""
    track, index, autoplay = found
    queue = player.queue
    previous = player.last_track or player.current
    if autoplay:
        player.drop_suggestion()
        queue.appendleft(track)
        player.last_track = None
        await end_song(player, ui)
        return
    queue.append(previous)
    player.last_track = None
    if play_only:
        del queue[index]
        queue.appendleft(track)
    elif index > 0:
        queue.rotate(0 - index)
    await end_song(player, ui)


async def seek_to(player: Any, position_ms: int) -> None:
    """Move a música; ir para o começo é recomeçar, então as três contagens zeram."""
    if not store_network_resume_position(player, position_ms):  # na pausa por rede não há faixa no nó
        await player.seek(position_ms)
    if player.paused:
        await player.set_pause(False)
    if position_ms == 0:
        reset_votes(player)
