"""As instâncias da Activity (PT-13): uma consulta para muitos, o que serve por quanto tempo, e a reconferência das sessões abertas."""

import asyncio
import logging
from types import SimpleNamespace as NS

import disnake
import pytest

from empiremuse.api.activity_instances import (
    FRESH_S,
    KNOWN_S,
    MAX_LOOKUPS,
    RECHECK_AFTER_S,
    RECHECK_ON_SUBSCRIBE_S,
    ActivityInstances,
    InstanceUnavailable,
)
from empiremuse.panel.sessions import ACTIVITY_UNCONFIRMED_SECONDS, ActivityPlace, ActivitySessionStore, PanelUser
from tests.api.support import FakeClock
from tests.support.activity_discord import APP_ID, INSTANCE, FakeDiscord, http_error
from tests.support.live_panel import Panel
from tests.support.live_world import LiveWorld

pytestmark = [pytest.mark.critical, pytest.mark.asyncio]


class Bench:
    def __init__(self, **options):
        self.clock, self.discord, self.ended = FakeClock(), FakeDiscord(), []
        self.discord.people = {INSTANCE: ["1"]}
        self.store = ActivitySessionStore(self.clock)
        self.pool = NS(main_bot=self.discord.bot())
        self.instances = ActivityInstances(
            self.pool, self.store, self.clock, on_end=lambda: self.ended.append(1), **options
        )

    @property
    def lookups(self):
        return len(self.discord.routes)

    def open(self, uid="1", *, guild_id=1, instance_id=INSTANCE):
        """``(hash, sessão)`` de uma sessão aberta agora."""
        self.store.create(PanelUser(uid, "u", None, None), ActivityPlace(guild_id, instance_id), "k")
        return self.store.sessions()[-1]

    def alive(self, id_hash):
        return self.store.peek_api(id_hash, "k") is not None


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


async def test_cinquenta_pessoas_na_mesma_instancia_custam_uma_consulta():
    bench = Bench()
    bench.discord.people[INSTANCE] = [str(uid) for uid in range(50)]

    found = await asyncio.gather(*(bench.instances.find(INSTANCE, str(uid)) for uid in range(50)))

    assert all(instance.guild_id == 1 for instance in found)
    assert bench.lookups == 1


async def test_no_maximo_quatro_consultas_ao_mesmo_tempo():
    bench = Bench()
    names = [f"i-{number}" for number in range(10)]
    bench.discord.people = {name: ["1"] for name in names}
    bench.discord.gate = asyncio.Event()
    waiting = asyncio.gather(*map(bench.instances.exists, names))
    await settle()
    held = bench.lookups
    bench.discord.gate.set()

    assert await waiting == [True] * 10
    assert (held, bench.discord.most, bench.lookups) == (MAX_LOOKUPS, MAX_LOOKUPS, 10)


async def test_a_resposta_lenta_nao_e_cancelada_e_serve_a_proxima_tentativa():
    bench = Bench(wait_s=0)
    bench.discord.gate = asyncio.Event()

    with pytest.raises(InstanceUnavailable):
        await bench.instances.exists(INSTANCE)
    bench.discord.gate.set()
    await settle()

    assert await bench.instances.exists(INSTANCE)
    assert bench.lookups == 1


async def test_quem_desiste_na_espera_por_uma_vaga_nao_deixa_consulta_para_depois():
    bench = Bench(wait_s=0)
    bench.discord.gate = asyncio.Event()
    names = [f"i-{number}" for number in range(MAX_LOOKUPS + 3)]

    results = await asyncio.gather(*map(bench.instances.exists, names), return_exceptions=True)
    bench.discord.gate.set()
    await settle()

    assert all(isinstance(result, InstanceUnavailable) for result in results)
    assert bench.lookups == MAX_LOOKUPS


async def test_quem_espera_vaga_pela_mesma_instancia_divide_uma_consulta():
    bench = Bench()
    bench.discord.gate = asyncio.Event()
    busy = [f"i-{number}" for number in range(MAX_LOOKUPS)]
    waiting = asyncio.gather(*map(bench.instances.exists, [*busy, INSTANCE, INSTANCE, INSTANCE]))
    await settle()
    bench.discord.gate.set()

    assert await waiting == [False] * MAX_LOOKUPS + [True] * 3
    assert bench.lookups == MAX_LOOKUPS + 1


async def test_quem_acabou_de_entrar_ganha_uma_consulta_nova_so_se_a_resposta_e_velha():
    bench = Bench()
    assert await bench.instances.find(INSTANCE, "2") is None
    bench.discord.people[INSTANCE] = ["1", "2"]
    bench.clock.advance(FRESH_S)
    assert await bench.instances.find(INSTANCE, "2") is None
    assert bench.lookups == 1
    bench.clock.advance(1)

    assert await bench.instances.find(INSTANCE, "2") is not None
    assert bench.lookups == 2


async def test_a_resposta_serve_por_trinta_segundos_e_a_de_que_nao_existe_nunca():
    bench = Bench()
    await bench.instances.exists(INSTANCE)
    bench.clock.advance(KNOWN_S)
    known = bench.instances.is_known(INSTANCE)
    bench.clock.advance(1)
    assert (known, bench.instances.is_known(INSTANCE)) == (True, False)
    before = bench.lookups

    assert [await bench.instances.exists("i-outra") for _ in range(2)] == [False, False]
    assert bench.lookups == before + 2


@pytest.mark.parametrize("answer", [[], {"users": "1"}, {"application_id": APP_ID}])
async def test_uma_resposta_ilegivel_conta_como_discord_fora(answer, monkeypatch):
    bench = Bench()

    async def request(route):
        return answer

    monkeypatch.setattr(bench.discord, "request", request)

    with pytest.raises(InstanceUnavailable):
        await bench.instances.exists(INSTANCE)


# ------------------------------------------------------------------ reconferência


async def test_antes_de_cinco_minutos_ninguem_e_reconferido():
    bench = Bench()
    bench.open()
    bench.clock.advance(RECHECK_AFTER_S - 1)
    await bench.instances.recheck_due()
    assert bench.lookups == 0
    bench.clock.advance(1)
    await bench.instances.recheck_due()

    assert bench.lookups == 1


LEFT = {
    "404": lambda discord: discord.people.clear(),
    "saiu": lambda discord: discord.people.update({INSTANCE: ["2"]}),
    "outro servidor": lambda discord: discord.location.update(guild_id="7"),
}


@pytest.mark.parametrize("cause", LEFT)
async def test_quem_nao_esta_mais_na_instancia_perde_a_sessao(cause):
    bench = Bench()
    id_hash, _ = bench.open()
    LEFT[cause](bench.discord)
    bench.clock.advance(RECHECK_AFTER_S)

    await bench.instances.recheck_due()

    assert not bench.alive(id_hash)
    assert bench.ended == [1]


async def test_quem_segue_na_instancia_fica_e_a_reconferencia_nao_conta_como_uso():
    bench = Bench()
    bench.discord.people[INSTANCE] = ["1", "2"]
    (first, session), (second, _) = bench.open("1"), bench.open("2")
    seen = session.last_seen
    for _ in range(4):
        bench.clock.advance(RECHECK_AFTER_S)
        await bench.instances.recheck_due()

    assert bench.alive(first) and bench.alive(second)
    assert (session.last_seen, bench.ended, bench.lookups) == (seen, [], 4)


async def test_com_o_discord_fora_a_sessao_fica_dez_minutos_e_acaba():
    bench = Bench()
    bench.discord.error = http_error(disnake.DiscordServerError, 500)
    id_hash, _ = bench.open()
    alive = {}
    for second in range(30, ACTIVITY_UNCONFIRMED_SECONDS + 31, 30):
        bench.clock.advance(30)
        await bench.instances.round()
        alive[second] = bench.alive(id_hash)

    assert alive.pop(ACTIVITY_UNCONFIRMED_SECONDS + 30) is False
    assert all(alive.values())


async def test_o_discord_que_volta_antes_do_prazo_mantem_a_sessao():
    bench = Bench()
    bench.discord.error = http_error(disnake.DiscordServerError, 500)
    id_hash, _ = bench.open()
    bench.clock.advance(ACTIVITY_UNCONFIRMED_SECONDS - 1)
    await bench.instances.round()
    bench.discord.error = None
    await bench.instances.round()
    bench.clock.advance(RECHECK_AFTER_S - 1)

    assert bench.alive(id_hash)


async def test_assinar_de_novo_reconfere_uma_vez_e_so_depois_de_trinta_segundos():
    bench = Bench()
    entry = bench.open()
    bench.clock.advance(RECHECK_ON_SUBSCRIBE_S)
    bench.instances.recheck_soon(*entry)
    await settle()
    assert bench.lookups == 0
    bench.clock.advance(1)
    for _ in range(3):
        bench.instances.recheck_soon(*entry)
    await settle()

    assert bench.lookups == 1


async def test_a_aba_de_quem_saiu_da_instancia_abre_e_e_fechada_pela_reconferencia():
    bench, world = Bench(), LiveWorld((1,), guild_id=1)
    panel = Panel(world.pool)
    panel.pool = world.pool
    world.pool.main_bot = bench.discord.bot()
    panel.ctx.activity = ActivityInstances(world.pool, panel.activity, panel.clock, on_end=panel.link.wake.set)
    bench.discord.people, bench.discord.gate = {}, asyncio.Event()
    token = panel.login(1, guild_id=1)
    panel.wall.now += RECHECK_ON_SUBSCRIBE_S + 1

    sub = panel.open(token)
    await panel.tick()
    opened = panel.kinds(sub)
    bench.discord.gate.set()
    await panel.settle()
    await panel.settle()
    await panel.tick()

    assert opened == ["snapshot"]
    assert panel.got(sub) == [{"type": "detached", "reason": "session_ended"}]


# ------------------------------------------------------------------ tarefa de fundo


async def test_a_rodada_diz_quantas_aberturas_foram_recusadas_por_motivo(caplog):
    bench = Bench()
    for reason in ("code", "instance", "code"):
        bench.instances.note_refusal(reason)

    with caplog.at_level(logging.INFO):
        await bench.instances.round()
        await bench.instances.round()

    assert [record.getMessage() for record in caplog.records] == ["Activity: aberturas recusadas: code=2, instance=1"]


async def test_a_tarefa_de_fundo_para_com_o_bot(monkeypatch):
    bench = Bench()
    rounds = []

    async def no_wait(seconds):
        await settle()

    async def failing():
        rounds.append(1)
        raise RuntimeError

    monkeypatch.setattr("empiremuse.api.activity_instances.asyncio", NS(**{**vars(asyncio), "sleep": no_wait}))
    monkeypatch.setattr(bench.instances, "round", failing)
    bench.instances.start(asyncio.get_running_loop())
    task = bench.instances._task
    while len(rounds) < 2:
        await asyncio.sleep(0)
    bench.instances.stop()
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()  # a rodada que falhou não a tinha parado


@pytest.mark.regression
async def test_confirmation_must_arrive_while_the_session_is_active():
    bench = Bench()
    bench.open(instance_id="earlier")
    bench.clock.advance(2)
    active, _ = bench.open()
    bench.clock.advance(ACTIVITY_UNCONFIRMED_SECONDS - 1)
    bench.discord.gate = asyncio.Event()
    checking = asyncio.create_task(bench.instances.recheck_due())
    await settle()
    bench.clock.advance(2)
    bench.discord.gate.set()
    await checking

    assert not bench.alive(active)
    assert bench.lookups == 1


async def test_the_activity_is_open_while_discord_says_the_person_is_there():
    """A sessão dura minutos depois de a tela fechar: quem entra numa call nesse meio não traz o bot."""
    bench = Bench()
    bench.open("1")
    assert bench.instances.has_session(1, 1) and not bench.instances.has_session(2, 1)
    assert await bench.instances.is_open(1, 1)

    bench.discord.people[INSTANCE] = []
    bench.clock.advance(KNOWN_S + 1)
    assert not await bench.instances.is_open(1, 1) and bench.instances.has_session(1, 1)

    bench.discord.error = OSError()
    bench.clock.advance(KNOWN_S + 1)
    assert await bench.instances.is_open(1, 1)  # sem resposta do Discord vale a sessão
    assert not await bench.instances.is_open(1, 2)
