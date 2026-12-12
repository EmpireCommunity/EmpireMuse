"""Regras puras do check do filtro de saída em container (``deploy/egress-filter/check-egress-compose.py``).

Nada aqui chama nft, Docker nem systemd: as tabelas de verdade são provadas em ``deploy/egress-filter/test/run-compose-tests.bash`` e o Docker de
verdade no workflow ``egress-filter.yml``.
"""

import copy
import dataclasses
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.critical

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "egress-filter" / "check-egress-compose.py"
MAC_DEFAULT = "02:45:4d:00:00:01"
MAC_PROXY = "02:45:4d:00:00:02"
MAC_MONGO = "02:45:4d:00:00:03"
LOCK = "/run/empiremuse-egress-compose/trava.json"


def load_check() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_egress_compose", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    sys.modules[spec.name] = module  # o dataclasses procura o módulo aqui
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


check = load_check()
APPROVED = check.Approved(True, frozenset({MAC_DEFAULT, MAC_PROXY}), frozenset({MAC_MONGO}), frozenset(), frozenset())


def bot(**host_config) -> dict:
    return {
        "Id": "b" * 64,
        "State": {"Running": True},
        "Config": {
            "User": "10001:10001",
            "Labels": {
                "com.docker.compose.project": "empiremuse",
                "com.docker.compose.service": "bot",
                "com.docker.compose.version": "2.24.0",
            },
        },
        "HostConfig": {
            "CapDrop": ["ALL"],
            "CapAdd": None,
            "Privileged": False,
            "NetworkMode": "empiremuse_default",
            "SecurityOpt": ["no-new-privileges:true"],
            **host_config,
        },
        "Mounts": [
            {"Type": "volume", "Source": "/var/lib/docker/volumes/dados/_data", "Destination": "/data", "RW": True},
            {"Type": "bind", "Source": LOCK, "Destination": check.LOCK_TARGET, "RW": False},
        ],
        "NetworkSettings": {
            "Networks": {"empiremuse_default": {"MacAddress": MAC_DEFAULT}, "proxy": {"MacAddress": MAC_PROXY}}
        },
    }


def networks() -> dict:
    return {
        "empiremuse_default": {
            "Driver": "bridge",
            "Containers": {"b" * 64: {"MacAddress": MAC_DEFAULT}, "m" * 64: {"MacAddress": MAC_MONGO}},
        },
        "proxy": {
            "Driver": "bridge",
            "Containers": {"b" * 64: {"MacAddress": MAC_PROXY}, "t" * 64: {"MacAddress": "9a:77:1c:2c:aa:5e"}},
        },
    }


def problems(container: dict, nets: dict | None = None, lock: str | None = LOCK) -> list[str]:
    return check.container_problems(container, nets or networks(), APPROVED, uid=10001, lock=lock)


def test_the_expected_container_has_no_problem():
    assert problems(bot()) == []


@pytest.mark.parametrize(
    ("host_config", "text"),
    [
        ({"CapDrop": ["NET_RAW"]}, "cap_drop"),
        ({"CapAdd": ["NET_ADMIN"]}, "cap_add"),
        ({"Privileged": True}, "privileged"),
        ({"NetworkMode": "host"}, "network_mode host"),
        ({"NetworkMode": "container:abc"}, "network_mode container"),
        ({"SecurityOpt": ["seccomp=unconfined"]}, "seccomp"),
    ],
)
def test_a_weakened_container_is_refused(host_config, text):
    assert any(text in problem for problem in problems(bot(**host_config)))


@pytest.mark.parametrize(
    "source",
    [
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/run",
        "/",
        "/run/containerd",
        "/run/containerd/containerd.sock.ttrpc",
        "/run/podman/podman.sock",
    ],
)
def test_a_mount_that_reaches_the_socket_of_a_container_engine_is_refused(source):
    container = bot()
    container["Mounts"].append({"Type": "bind", "Source": source, "Destination": "/x", "RW": False})

    assert problems(container) == ["o container monta o socket do Docker, do containerd ou do Podman"]


def test_another_user_is_refused():
    container = bot()
    container["Config"]["User"] = ""

    assert any("usuário" in problem for problem in problems(container))


def test_a_network_without_the_fixed_mac_is_refused():
    container = bot()
    container["NetworkSettings"]["Networks"]["bot-panel"] = {"MacAddress": "9a:77:1c:2c:aa:5e"}

    found = problems(container, {**networks(), "bot-panel": {"Driver": "bridge", "Containers": {}}})

    assert len(found) == 1 and "bot-panel" in found[0]


def test_the_same_mac_in_two_networks_or_in_another_container_is_refused():
    repeated = bot()
    repeated["NetworkSettings"]["Networks"]["proxy"]["MacAddress"] = MAC_DEFAULT
    nets = networks()
    nets["proxy"]["Containers"]["t" * 64]["MacAddress"] = MAC_PROXY

    assert any("se repete" in problem for problem in problems(repeated))
    assert any("outro container" in problem for problem in problems(bot(), nets))


def test_a_network_that_is_not_a_bridge_is_refused():
    nets = networks()
    nets["proxy"]["Driver"] = "macvlan"

    assert problems(bot(), nets) == ["a rede proxy não é do tipo bridge"]


@pytest.mark.parametrize("version", ["2.23.3", "", None])
def test_a_compose_that_does_not_send_the_mac_is_refused(version):
    container = bot()
    container["Config"]["Labels"]["com.docker.compose.version"] = version

    assert any("Compose" in problem for problem in problems(container))


def test_the_lock_is_required_only_outside_the_observation():
    container = bot()
    del container["Mounts"][1]

    assert problems(container, lock=None) == []
    assert any("não está montada" in problem for problem in problems(container))


def test_a_writable_lock_is_refused():
    container = bot()
    container["Mounts"][1]["RW"] = True

    assert any("somente leitura" in problem for problem in problems(container))


@pytest.mark.parametrize(
    ("engine", "info", "text"),
    [
        ("25.0.2", {}, "Engine"),
        ("", {}, "Engine"),
        ("29.0.0", {"SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"]}, "rootless"),
        ("29.0.0", {"SecurityOptions": []}, "seccomp"),
        ("29.0.0", {"LiveRestoreEnabled": True}, "live-restore"),
        ("29.0.0", {"OperatingSystem": "Docker Desktop"}, "Desktop"),
    ],
)
def test_a_docker_that_cannot_hold_the_filter_is_refused(engine, info, text):
    base = {"SecurityOptions": ["name=apparmor", "name=seccomp,profile=builtin"], "LiveRestoreEnabled": False}

    assert check.host_problems("25.0.3", base) == []
    assert any(text in problem for problem in check.host_problems(engine, {**base, **info}))


# --------------------------------------------------------------------------- vigia, trava e parada, com um Docker de mentira


class FakeDocker:
    def __init__(self, containers=(), *, active=True, stops=True, broken=False):
        self.containers = {container["Id"]: container for container in containers}
        self.is_active = active
        self.stops = stops
        self.broken = broken
        self.calls: list[str] = []

    def active(self):
        return self.is_active

    def running_bots(self):
        self.calls.append("ps")
        if self.broken:
            raise check.DaemonError("docker ps não respondeu")
        return list(self.containers)

    def container(self, identifier):
        return self.containers.get(identifier)

    def networks(self, names):
        return {name: networks()[name] for name in names}

    def host_problems(self):
        return []

    def is_mongo(self, identifier):
        return identifier == "m" * 64

    def stop(self, identifier):
        self.calls.append(f"stop {identifier[0]}")
        if self.stops:
            del self.containers[identifier]
        return self.stops


@pytest.fixture
def context(tmp_path, monkeypatch):
    """Tabelas íntegras por padrão; os testes trocam o que precisam."""
    monkeypatch.setattr(check, "read_tables", lambda _nft: {family: {"nftables": []} for family in check.FAMILIES})
    monkeypatch.setattr(check, "validate", lambda _documents: APPROVED)
    monkeypatch.setattr(check.host, "compare_snapshot", lambda *_: None)
    check.write_lock(str(tmp_path / check.LOCK_NAME), APPROVED.bot_macs)

    def build(docker: FakeDocker) -> object:
        return check.Context(docker, "nft-que-nao-existe", str(tmp_path), 10001)

    return build


def with_lock(container: dict, context_: object) -> dict:
    container = copy.deepcopy(container)
    container["Mounts"][1]["Source"] = context_.lock
    return container


def watch(context_, tmp_path) -> int:
    return check.command_watch(context_, state=str(tmp_path / "falhas"), limit=2)


def test_the_lock_is_readable_by_the_bot_and_lists_the_macs(context):
    lock = Path(context(FakeDocker()).lock)

    assert lock.stat().st_mode & 0o777 == 0o444
    assert json.loads(lock.read_text()) == {"version": 1, "macs": [MAC_DEFAULT, MAC_PROXY]}


@pytest.mark.regression
def test_a_lock_write_survives_a_leftover_temp_file_and_leaves_none_behind(tmp_path, monkeypatch):
    lock = tmp_path / check.LOCK_NAME
    leftover = tmp_path / f"{check.LOCK_NAME}.tmp"
    leftover.write_text("pela metade")
    leftover.chmod(0o444)

    check.write_lock(str(lock), [MAC_DEFAULT])
    assert json.loads(lock.read_text())["macs"] == [MAC_DEFAULT]

    def full_disk(*_args):
        raise OSError("disco cheio")

    monkeypatch.setattr(check.os, "replace", full_disk)
    for write in (
        lambda: check.write_lock(str(lock), []),
        lambda: check.host.write_snapshot(str(lock), {"nftables": []}),
    ):
        with pytest.raises(OSError, match="disco cheio"):
            write()
        assert not leftover.exists()
    assert json.loads(lock.read_text())["macs"] == [MAC_DEFAULT]


def test_the_watch_acts_on_the_first_identity_failure(context, tmp_path):
    docker = FakeDocker()
    ctx = context(docker)
    good = with_lock(bot(), ctx)
    docker.containers = {good["Id"]: good}
    assert watch(ctx, tmp_path) == 0

    good["NetworkSettings"]["Networks"]["proxy"]["MacAddress"] = "9a:77:1c:2c:aa:5e"
    assert watch(ctx, tmp_path) == 1


class ReplacedBots(FakeDocker):
    """A cada consulta às redes o bot já foi trocado por outro, com os mesmos MACs, como num /update. `swaps` limita as trocas."""

    def __init__(self, container, swaps):
        super().__init__([container])
        self.swaps = swaps

    def networks(self, names):
        (current,) = self.containers.values()
        if self.swaps:
            self.swaps -= 1
            current = {**current, "Id": f"{self.swaps:064d}"}
            self.containers = {current["Id"]: current}
        found = networks()
        for name in names:
            peers = found[name]["Containers"]
            peers[current["Id"]] = peers.pop("b" * 64)
        return {name: found[name] for name in names}


@pytest.mark.regression
def test_a_bot_replaced_during_the_check_is_read_again(context, tmp_path):
    docker = ReplacedBots(bot(), swaps=1)
    ctx = context(docker)
    docker.containers = {"b" * 64: with_lock(bot(), ctx)}

    assert watch(ctx, tmp_path) == 0
    assert docker.swaps == 0


def test_a_bot_that_never_settles_counts_as_a_failure_and_the_second_one_acts(context, tmp_path):
    docker = ReplacedBots(bot(), swaps=1000)
    ctx = context(docker)
    docker.containers = {"b" * 64: with_lock(bot(), ctx)}

    assert [watch(ctx, tmp_path), watch(ctx, tmp_path)] == [0, 1]


@pytest.mark.regression
def test_a_mongo_replaced_during_the_check_is_read_again_but_a_second_holder_is_refused(context, tmp_path, monkeypatch):
    docker = FakeDocker()
    ctx = context(docker)
    docker.containers = {"b" * 64: with_lock(bot(), ctx)}
    two_holders = networks()
    two_holders["proxy"]["Containers"]["n" * 64] = {"MacAddress": MAC_MONGO}
    readings = iter([two_holders])
    monkeypatch.setattr(docker, "networks", lambda _names: next(readings, networks()))
    assert watch(ctx, tmp_path) == 0

    monkeypatch.setattr(docker, "networks", lambda _names: two_holders)
    assert watch(ctx, tmp_path) == 1


def test_two_containers_with_the_same_mac_are_refused_at_once(context, tmp_path, monkeypatch, capsys):
    docker = FakeDocker()
    ctx = context(docker)
    docker.containers = {"b" * 64: with_lock(bot(), ctx)}
    shared = networks()
    shared["proxy"]["Containers"]["x" * 64] = {"MacAddress": MAC_PROXY}
    monkeypatch.setattr(docker, "networks", lambda _names: shared)

    assert watch(ctx, tmp_path) == 1
    assert "outro container da rede proxy usa o mesmo MAC do bot" in capsys.readouterr().err


def test_the_watch_waits_for_the_second_daemon_failure_and_ignores_an_absent_bot(context, tmp_path):
    ctx = context(FakeDocker(broken=True))
    assert [watch(ctx, tmp_path), watch(ctx, tmp_path)] == [0, 1]

    assert watch(context(FakeDocker()), tmp_path) == 0  # no meio de um /update não há container rodando
    assert watch(ctx, tmp_path) == 0  # a contagem recomeçou


def test_the_watch_does_not_ask_a_stopped_docker(context, tmp_path):
    docker = FakeDocker(active=False, broken=True)

    assert watch(context(docker), tmp_path) == 0
    assert docker.calls == []


def test_the_watch_counts_table_failures(context, tmp_path, monkeypatch):
    def altered(*_):
        raise check.CheckError("a tabela em uso difere do retrato aprovado")

    ctx = context(FakeDocker())
    monkeypatch.setattr(check.host, "compare_snapshot", altered)

    assert [watch(ctx, tmp_path), watch(ctx, tmp_path)] == [0, 1]


def test_stop_bot_withdraws_the_lock_stops_every_bot_and_tells_the_recovery(context, capsys):
    unlocked = bot()
    unlocked["Mounts"] = []
    docker = FakeDocker([unlocked])
    ctx = context(docker)

    assert check.command_stop_bot(ctx) == 0

    assert not Path(ctx.lock).exists()
    assert docker.containers == {}
    assert "&& docker start empiremuse\n" in capsys.readouterr().err


def test_the_recovery_command_uses_the_configured_container(context, capsys):
    ctx = dataclasses.replace(context(FakeDocker()), container="meu-bot")

    check.command_stop_bot(ctx)

    assert "&& docker start meu-bot\n" in capsys.readouterr().err


def test_retire_keeps_the_tables_while_the_bot_is_not_confirmed_stopped(context, monkeypatch):
    removed: list[str] = []
    monkeypatch.setattr(check, "_run", lambda command, *_args, **_kwargs: removed.append(command[0]))

    for docker in (FakeDocker([bot()], stops=False), FakeDocker(broken=True)):
        ctx = context(docker)
        assert check.command_retire(ctx) == 1
        assert not Path(ctx.lock).exists()
    assert removed == []


def test_retire_does_not_stop_a_bot_that_does_not_mount_the_lock(context, monkeypatch):
    unlocked = bot()
    unlocked["Mounts"] = []
    docker = FakeDocker([unlocked])
    result = type("Result", (), {"returncode": 0})()
    monkeypatch.setattr(check, "_run", lambda *_args, **_kwargs: result)

    assert check.command_retire(context(docker)) == 0
    assert list(docker.containers) == [unlocked["Id"]]


def test_publish_at_boot_does_not_talk_to_docker(context, monkeypatch):
    monkeypatch.setattr(check.host, "write_snapshot", lambda *_: None)
    docker = FakeDocker(active=False, broken=True)
    monkeypatch.setattr(docker, "active", lambda: pytest.fail("a unit roda antes do docker.service"))
    ctx = context(docker)
    Path(ctx.lock).unlink()

    assert check.command_publish(ctx) == 0
    assert Path(ctx.lock).exists()


def test_publish_that_fails_withdraws_the_lock_and_stops_the_locked_bot(context, monkeypatch):
    def refused(_documents):
        raise check.CheckError("as regras não são as esperadas")

    monkeypatch.setattr(check, "validate", refused)
    docker = FakeDocker([bot()])
    ctx = context(docker)

    assert check.command_publish(ctx) == 1
    assert not Path(ctx.lock).exists()
    assert docker.containers == {}


# --------------------------------------------------------------------------- a classe Docker de verdade, com as respostas dos comandos


class FakeCommands:
    """Responde no lugar de systemctl e docker, como o check os chama."""

    def __init__(self, container: dict | None = None, *, unit: str = "LoadState=loaded\nActiveState=active\n"):
        self.container = container
        self.unit = unit

    def __call__(self, command, _timeout, **_options):
        tool, *args = command
        if tool == "systemctl":
            output = self.unit
        elif args[0] == "ps":
            output = self.container["Id"] if self.container["State"]["Running"] else ""
        elif args[:2] == ["container", "inspect"]:
            output = json.dumps([self.container])
        elif args[:2] == ["network", "inspect"]:
            output = json.dumps([{"Name": name, **networks()[name]} for name in args[2:]])
        elif args[0] == "version":
            output = "29.0.0"
        elif args[0] == "info":
            output = json.dumps({"SecurityOptions": ["name=seccomp,profile=builtin"]})
        elif args[0] == "stop":
            self.container["State"] = {"Running": False, "Restarting": False}
            output = ""
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")


def between_restarts(container: dict) -> dict:
    """Como o Docker mostra o container entre dois reinícios: ainda Running, mas sem os MACs."""
    container = copy.deepcopy(container)
    container["State"] = {"Running": True, "Restarting": True}
    for endpoint in container["NetworkSettings"]["Networks"].values():
        endpoint["MacAddress"] = ""
    return container


@pytest.mark.regression
def test_a_bot_between_two_restarts_passes_without_its_macs_but_is_still_stopped(context, tmp_path, monkeypatch):
    ctx = context(check.Docker("docker", "empiremuse", "bot"))
    restarting = between_restarts(with_lock(bot(), ctx))
    monkeypatch.setattr(check, "_run", FakeCommands(restarting))

    assert watch(ctx, tmp_path) == 0
    assert Path(ctx.lock).exists()
    assert check.command_identity(ctx, require_lock=True) == 1  # sem MAC não dá para aprovar

    assert check.command_stop_bot(ctx) == 0
    assert restarting["State"]["Running"] is False
    assert not Path(ctx.lock).exists()


@pytest.mark.regression
def test_a_bot_between_two_restarts_still_needs_the_lock_and_the_hardening(context, tmp_path, monkeypatch, capsys):
    ctx = context(check.Docker("docker", "empiremuse", "bot"))
    restarting = between_restarts(with_lock(bot(), ctx))
    restarting["Mounts"] = [mount for mount in restarting["Mounts"] if mount["Destination"] != check.LOCK_TARGET]
    restarting["HostConfig"]["Privileged"] = True
    monkeypatch.setattr(check, "_run", FakeCommands(restarting))

    assert watch(ctx, tmp_path) == 1

    message = capsys.readouterr().err
    assert "a trava não está montada" in message
    assert "o container é privileged" in message


@pytest.mark.parametrize(("state", "active"), [("active", True), ("reloading", True), ("inactive", False)])
def test_the_docker_unit_state_that_is_certain(monkeypatch, state, active):
    monkeypatch.setattr(check, "_run", FakeCommands(unit=f"LoadState=loaded\nActiveState={state}\n"))

    assert check.Docker("docker", "empiremuse", "bot").active() is active


@pytest.mark.parametrize(
    "unit",
    [
        "LoadState=loaded\nActiveState=failed\n",
        "LoadState=loaded\nActiveState=activating\n",
        "LoadState=loaded\nActiveState=deactivating\n",
        "LoadState=loaded\nActiveState=outro\n",
        "LoadState=not-found\nActiveState=inactive\n",
        "",
    ],
)
def test_any_other_docker_unit_state_keeps_the_tables_and_counts_as_a_failure(context, tmp_path, monkeypatch, unit):
    commands = FakeCommands(unit=unit)  # um nft chamado aqui levantaria AssertionError
    monkeypatch.setattr(check, "_run", commands)
    ctx = context(check.Docker("docker", "empiremuse", "bot"))

    with pytest.raises(check.DaemonError):
        ctx.docker.active()
    assert [watch(ctx, tmp_path), watch(ctx, tmp_path)] == [0, 1]
    assert check.command_retire(ctx) == 1


def test_a_clean_stop_of_docker_lets_the_tables_go(context, monkeypatch):
    commands = FakeCommands(unit="LoadState=loaded\nActiveState=inactive\n")
    called: list[str] = []

    def run(command, timeout, **options):
        called.append(command[0])
        if command[0] == "nft-que-nao-existe":
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return commands(command, timeout, **options)

    monkeypatch.setattr(check, "_run", run)

    assert check.command_retire(context(check.Docker("docker", "empiremuse", "bot"))) == 0
    assert called == ["systemctl", "nft-que-nao-existe"]
