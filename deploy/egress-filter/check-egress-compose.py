#!/usr/bin/env python3
"""Confere o filtro de saída do bot em container (modo compose), publica a trava e para o bot quando a proteção falta.

    check-egress-compose.py publish                    valida as tabelas vivas; no modo que recusa grava a trava (a unit usa no start e no reload)
    check-egress-compose.py identity [--require-lock]  confere se o container em uso é mesmo o que o filtro reconhece (instalação)
    check-egress-compose.py watch --state ARQ          o vigia: tabelas iguais ao retrato e válidas, mais a identidade do container
    check-egress-compose.py stop-bot                   retira a trava e para o bot (chamado pelo alerta)
    check-egress-compose.py retire                     retira a trava, para o bot que a monta e só então remove as tabelas (parada da unit)

Só biblioteca padrão; roda com `python3 -I`. Precisa do check-egress-filter.py na mesma pasta (usa dele o retrato, o contador de falhas e as listas).

- `publish` fala só com o nft enquanto a validação passa: a unit roda ANTES do docker.service, e uma chamada ao Docker ali travaria o boot.
  Toda chamada ao Docker, em qualquer comando, só acontece com o docker.service ativo e tem limite de tempo.
- MUNDO FECHADO: cada cadeia tem de ter exatamente as regras esperadas, na ordem; só os elementos dos conjuntos de variáveis mudam.
- TRAVA: arquivo com os MACs lidos da tabela VIVA. Invariante: se a trava sai, o bot que a monta é parado, e as tabelas só saem depois disso.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import ipaddress
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from types import ModuleType
from typing import Any

sys.dont_write_bytecode = True  # não deixa __pycache__ ao lado do script


def _load_host_check() -> ModuleType:
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "check-egress-filter.py")
    spec = importlib.util.spec_from_file_location("check_egress_filter", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"não foi possível carregar {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


host = _load_host_check()
CheckError = host.CheckError

TABLE = "empiremuse_egress_compose"
FAMILIES = ("inet", "bridge")
DENY_CHAINS = ("deny_enforce", "deny_observe")
RUNTIME_DIR = "/run/empiremuse-egress-compose"
LOCK_NAME = "trava.json"
SNAPSHOT_NAME = "retrato.json"
LOCK_VERSION = 1
IDENTITY_READS = 5
LOCK_TARGET = "/run/empiremuse-egress/trava.json"  # o mesmo caminho de empiremuse/egress_lock.py
DOCKER_UNIT = "docker.service"
ENGINES = ("docker", "containerd", "podman")
RECOVERY = "systemctl reload-or-restart empiremuse-egress-compose && docker start {container}"

MIN_ENGINE = (25, 0, 3)  # antes dela o MAC por rede não existe ou se perde no restart do container
MIN_COMPOSE = (2, 24, 0)  # o primeiro que envia o mac_address por rede

NO_MAC = "00:00:00:00:00:00"
NO_DNS = "0.0.0.0"  # noqa: S104 (marcador de "nenhuma exceção", não um bind)
NO_UPLINK = "nenhuma"
_MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")
_DOCKER_BRIDGE = re.compile(r"docker\d*|br-[0-9a-f]{12}|docker_gwbridge")
_ENGINE_SOCKET = re.compile(rf"/(?:{'|'.join(ENGINES)})\.sock(?:\.[a-z]+)?$")
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

_ESTABLISHED = "ct state == established; accept"
_RELATED = "ct state == related; meta l4proto == icmp,ipv6-icmp; accept"
_ND = "icmpv6 type == nd-neighbor-advert,nd-neighbor-solicit; accept"
_DB_ACCEPT = "ether daddr == @mongo_mac; tcp dport == 27017; accept"
_DNS = "ip daddr == @dns4; meta l4proto == tcp,udp; th dport == 53; accept"
_ALLOWED = (_ESTABLISHED, _RELATED, _ND)
_SYN = "tcp flags & ack,syn == syn"
_BRIDGE_OUT = "meta oifkind == bridge; meta oifname != @uplink"
_DISPATCH = "ether saddr == @bot_mac; jump "

# As regras esperadas, na ordem. DENY é a cadeia de veredito ($deny_chain), a MESMA em todas as negações das duas tabelas.
EXPECTED_RULES: dict[str, dict[str, tuple[str, ...]]] = {
    "inet": {
        "forward": (f"{_DISPATCH}bot_forward",),
        "input": (f"{_DISPATCH}bot_input",),
        "bot_forward": (
            *_ALLOWED,
            _DB_ACCEPT,
            _DNS,
            "ip daddr . th dport != @seen4; ip daddr == @deny4; limit; log; add @seen4",
            "ip daddr == @deny4; counter; jump DENY",
            "ip6 daddr . th dport != @seen6; ip6 daddr == @deny6; limit; log; add @seen6",
            "ip6 daddr == @deny6; counter; jump DENY",
            f"{_BRIDGE_OUT}; limit; log",
            f"{_BRIDGE_OUT}; counter; jump DENY",
        ),
        "bot_input": (
            *_ALLOWED,
            _DNS,
            "ip daddr . th dport != @seen4; limit; log; add @seen4",
            "ip6 daddr . th dport != @seen6; limit; log; add @seen6",
            "counter; jump DENY",
        ),
        "deny_enforce": ("meta l4proto == tcp; reject tcp reset", "reject icmpx admin-prohibited"),
        "deny_observe": ("accept",),
    },
    "bridge": {
        "forward": (f"{_DISPATCH}bot_neighbor",),
        "bot_neighbor": (
            "ether type == arp; accept",
            _ND,
            _DB_ACCEPT,
            _DNS,
            f"ip daddr . th dport != @seen4; {_SYN}; limit; log; add @seen4",
            f"ip6 daddr . th dport != @seen6; {_SYN}; limit; log; add @seen6",
            f"{_SYN}; counter; jump DENY",
            "meta l4proto == tcp; accept",
            "limit; log",
            "counter; jump DENY",
        ),
        "deny_enforce": ("drop",),
        "deny_observe": ("accept",),
    },
}
# (tipo, gancho, prioridade, política) de cada cadeia base; as demais não podem ter gancho.
BASE_CHAINS: dict[str, dict[str, tuple[str, str, int, str]]] = {
    "inet": {"forward": ("filter", "forward", -10, "accept"), "input": ("filter", "input", -10, "accept")},
    "bridge": {"forward": ("filter", "forward", -200, "accept")},
}
_PLAIN: frozenset[str] = frozenset()
_INTERVAL = frozenset({"interval"})
_DYNAMIC = frozenset({"dynamic", "timeout"})
_SEEN_SETS = {"seen4": ("ipv4_addr . inet_service", _DYNAMIC), "seen6": ("ipv6_addr . inet_service", _DYNAMIC)}
# Iguais nas duas tabelas, inclusive nos elementos.
_MAC_SET = ("ether_addr", _PLAIN)
_SHARED_SETS = {"bot_mac": _MAC_SET, "mongo_mac": _MAC_SET, "dns4": ("ipv4_addr", _PLAIN)}
EXPECTED_SETS: dict[str, dict[str, tuple[str, frozenset[str]]]] = {
    "inet": {
        **_SHARED_SETS,
        **_SEEN_SETS,
        "uplink": ("ifname", _PLAIN),
        "deny4": ("ipv4_addr", _INTERVAL),
        "deny6": ("ipv6_addr", _INTERVAL),
    },
    "bridge": {**_SHARED_SETS, **_SEEN_SETS},
}

# Tuplas nomeadas de propósito (ver check-egress-filter.py): este script roda com o python3 do host, anterior ao 3.14.
_RUN_ERRORS = (OSError, subprocess.SubprocessError)
_JSON_ERRORS = (json.JSONDecodeError, KeyError, TypeError, AttributeError, IndexError)
_TABLE_ERRORS = (CheckError, OSError, *_JSON_ERRORS)

ByName = Mapping[str, Mapping[str, Any]]


class DaemonError(Exception):
    """O Docker (ou o systemctl) não respondeu como esperado."""


class IdentityError(Exception):
    """O container em uso não é o que o filtro reconhece."""


@dataclasses.dataclass(frozen=True)
class Approved:
    """O que as tabelas vivas, já validadas, aprovam."""

    enforcing: bool
    bot_macs: frozenset[str]
    db_macs: frozenset[str]
    dns4: frozenset[str]
    uplink: frozenset[str]


def _say(text: str, *, critical: bool = False) -> None:
    """Uma linha no stderr; `<2>` é o prefixo de prioridade que o journal entende (crítico)."""
    sys.stderr.write(f"{'<2>ALERTA: ' if critical else ''}filtro de saída (compose): {text}\n")


# --------------------------------------------------------------------------- tabelas: regras puras


def _operand(value: Any) -> str:
    """Um operando do JSON do nft em texto estável; qualquer forma desconhecida reprova."""
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        return ",".join(sorted(_operand(item) for item in value))
    if isinstance(value, dict) and len(value) == 1:
        kind, body = next(iter(value.items()))
        if kind in ("set", "|"):
            return _operand(body if isinstance(body, list) else [body])
        if kind == "&":
            return " & ".join(_operand(item) for item in body)
        if kind == "concat":
            return " . ".join(_operand(item) for item in body)
        if kind == "payload" and set(body) == {"protocol", "field"}:
            return f"{body['protocol']} {body['field']}"
        if kind in ("meta", "ct") and set(body) == {"key"}:
            return f"{kind} {body['key']}"
    raise CheckError("operando desconhecido numa regra")


def _statement(expression: dict[str, Any]) -> str:
    """Uma expressão de regra em texto estável. Só as que o arquivo de regras usa existem aqui; qualquer outra reprova."""
    if len(expression) != 1:
        raise CheckError("expressão de regra fora do formato")
    kind, body = next(iter(expression.items()))
    if kind == "match":
        operator = "==" if body["op"] == "in" else body["op"]
        return f"{_operand(body['left'])} {operator} {_operand(body['right'])}"
    if kind in ("accept", "drop", "counter", "limit", "log"):
        return str(kind)
    if kind == "jump" and set(body) == {"target"}:
        return f"jump {body['target']}"
    if kind == "reject" and isinstance(body, dict):
        return " ".join(["reject", str(body.get("type", "")), str(body.get("expr", ""))]).strip()
    if kind == "set" and body.get("op") == "add" and not {"stmt", "map"} & set(body):
        return f"add {body['set']}"
    raise CheckError(f"expressão não permitida ({kind})")


def render_rule(rule: Mapping[str, Any]) -> str:
    return "; ".join(_statement(expression) for expression in rule["expr"])


def _expected(family: str, target: str) -> dict[str, tuple[str, ...]]:
    return {
        chain: tuple(rule.replace("jump DENY", f"jump {target}") for rule in rules)
        for chain, rules in EXPECTED_RULES[family].items()
    }


def _split(family: str, document: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[str]]]:
    """(cadeias, conjuntos, regras em texto) de uma tabela, recusando objeto, flag ou propriedade fora do esperado."""
    tables: list[dict[str, Any]] = []
    chains: dict[str, Any] = {}
    sets: dict[str, Any] = {}
    rules: dict[str, list[str]] = {}
    for item in document["nftables"]:
        kind, body = next(iter(item.items()))
        if kind == "table":
            tables.append(body)
        elif kind == "chain":
            chains[body["name"]] = body
        elif kind == "set":
            sets[body["name"]] = body
        elif kind == "rule":
            rules.setdefault(body["chain"], []).append(render_rule(body))
        elif kind != "metainfo":
            raise CheckError(f"objeto não permitido na tabela {family} ({kind})")
    if len(tables) != 1 or (tables[0].get("family"), tables[0].get("name")) != (family, TABLE):
        raise CheckError(f"o documento não tem exatamente a tabela {family} {TABLE}")
    if tables[0].get("flags") or set(tables[0]) - {"family", "name", "handle", "flags"}:
        raise CheckError(f"a tabela {family} tem flags ou propriedades fora do esperado (ex.: dormant, que não filtra)")
    return chains, sets, rules


def _check_base_chains(family: str, chains: Mapping[str, Any]) -> None:
    if set(chains) != set(EXPECTED_RULES[family]):
        raise CheckError(f"as cadeias da tabela {family} não são exatamente as esperadas")
    for name, chain in chains.items():
        extra = set(chain) - {"family", "table", "name", "handle"}
        base = BASE_CHAINS[family].get(name)
        if base is None and extra:
            raise CheckError(f"a cadeia {family} {name} não pode ter gancho nem propriedade extra")
        if base is not None and (
            extra != {"type", "hook", "prio", "policy"}
            or (chain["type"], chain["hook"], chain["prio"], chain["policy"]) != base
        ):
            raise CheckError(f"a cadeia {family} {name} não tem o gancho, a prioridade e a política esperados")


def _check_sets(family: str, sets: Mapping[str, Any]) -> None:
    expected = EXPECTED_SETS[family]
    if set(sets) != set(expected):
        raise CheckError(f"os conjuntos da tabela {family} não são exatamente os esperados")
    for name, (kind, flags) in expected.items():
        body = sets[name]
        found = body.get("type")
        found_kind = " . ".join(found) if isinstance(found, list) else found
        allowed = {"family", "table", "name", "handle", "type", "flags", "elem"}
        if name in _SEEN_SETS:
            allowed |= {"size", "timeout", "gc-interval"}
        if found_kind != kind or frozenset(body.get("flags", [])) != flags or set(body) - allowed:
            raise CheckError(f"o conjunto {family} {name} não tem o tipo e as propriedades esperados")


def _elements(sets: Mapping[str, Any], name: str) -> list[str]:
    elements = sets[name].get("elem", [])
    if not elements or not all(isinstance(element, str) for element in elements):
        raise CheckError(f"o conjunto {name} está vazio ou tem um elemento que não é um valor exato")
    return [str(element).lower() if name.endswith("_mac") else str(element) for element in elements]


def _check_mac(mac: str, what: str) -> None:
    if not _MAC.fullmatch(mac) or int(mac[:2], 16) & 0b11 != 0b10 or mac.startswith("02:42:"):
        raise CheckError(f"{what}: {mac} não é um MAC local unicast fora do prefixo 02:42")


def _check_values(tables: ByName) -> tuple[frozenset[str], ...]:
    """(MACs do bot, MACs do mongo, DNS, pontes de uplink), sem os marcadores de "nenhuma exceção"."""
    shared = {name: {key: frozenset(_elements(sets, name)) for key, sets in tables.items()} for name in _SHARED_SETS}
    for name, found in shared.items():
        if found["inet"] != found["bridge"]:
            raise CheckError(f"o conjunto {name} difere entre as tabelas inet e bridge")
    bot, mongo = shared["bot_mac"]["inet"], shared["mongo_mac"]["inet"] - {NO_MAC}
    dns = shared["dns4"]["inet"] - {NO_DNS}
    for mac in bot:
        _check_mac(mac, "bot_macs")
    for mac in mongo:
        _check_mac(mac, "mongo_macs")
    if bot & mongo:
        raise CheckError("o mesmo MAC aparece como bot e como mongo")
    for address in dns:
        try:
            ipaddress.IPv4Address(address)
        except ValueError as error:
            raise CheckError("dns_servers4 só aceita endereços IPv4 exatos") from error
    uplink = frozenset(_elements(tables["inet"], "uplink")) - {NO_UPLINK}
    for name in uplink:
        if "*" in name or _DOCKER_BRIDGE.fullmatch(name):
            raise CheckError(f"uplink_bridges não pode ter um curinga nem uma ponte do Docker ({name})")
    return bot, mongo, dns, uplink


def validate(documents: ByName) -> Approved:
    """A validação em mundo fechado das duas tabelas vivas. Devolve o que elas aprovam ou levanta CheckError."""
    modes: set[str] = set()
    tables: dict[str, Mapping[str, Any]] = {}
    for family in FAMILIES:
        chains, sets, rules = _split(family, documents[family])
        _check_base_chains(family, chains)
        _check_sets(family, sets)
        found = {chain: tuple(rules.get(chain, ())) for chain in EXPECTED_RULES[family]}
        matching = [target for target in DENY_CHAINS if found == _expected(family, target)]
        if not matching:
            different = [
                chain
                for chain, expected in _expected(family, "deny_enforce").items()
                if found[chain] not in (expected, _expected(family, "deny_observe")[chain])
            ]
            detail = ", ".join(different) or "negações pulando para cadeias diferentes"
            raise CheckError(f"as regras da tabela {family} não são exatamente as esperadas ({detail})")
        modes.add(matching[0])
        tables[family] = sets
    if len(modes) != 1:
        raise CheckError("as tabelas inet e bridge estão em modos diferentes (recusa e observação)")
    host.check_cover(tables["inet"], "deny4", host.REQUIRED_DENY4)
    host.check_cover(tables["inet"], "deny6", host.REQUIRED_DENY6)
    return Approved("deny_enforce" in modes, *_check_values(tables))


# --------------------------------------------------------------------------- identidade: regras puras


def parse_version(text: object) -> tuple[int, int, int] | None:
    found = _VERSION.match(str(text or ""))
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


def _dotted(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def host_problems(engine: str, info: Mapping[str, Any]) -> list[str]:
    """O que impede ESTE Docker de sustentar o filtro."""
    problems: list[str] = []
    version = parse_version(engine)
    if version is None or version < MIN_ENGINE:
        problems.append(f"Docker Engine {engine or 'desconhecido'}: o mínimo é {_dotted(MIN_ENGINE)}")
    enabled = [str(option) for option in info.get("SecurityOptions") or []]
    if any("rootless" in option for option in enabled):
        problems.append("Docker rootless: as pontes ficam fora da rede do host")
    if not any("seccomp" in option and "unconfined" not in option for option in enabled):
        problems.append("o Docker está sem seccomp")
    if "docker desktop" in str(info.get("OperatingSystem", "")).lower():
        problems.append("Docker Desktop: as pontes ficam dentro de uma máquina virtual")
    if info.get("LiveRestoreEnabled"):
        problems.append("live-restore ligado: o bot continuaria no ar sem o Docker para pará-lo")
    return problems


def _reaches_engine_socket(source: str) -> bool:
    """A montagem é o socket do Docker, do containerd ou do Podman, ou uma pasta do host que o contém."""
    if not source.startswith("/"):
        return False
    real = os.path.realpath(source)
    inside = any(f"/run/{engine}/".startswith(real.rstrip("/") + "/") for engine in ENGINES)
    return inside or bool(_ENGINE_SOCKET.search(real))


def _hardening_problems(container: Mapping[str, Any], uid: int) -> list[str]:
    settings = container["HostConfig"]
    problems: list[str] = []
    if not {"ALL", "CAP_ALL"} & {str(name).upper() for name in settings.get("CapDrop") or []}:
        problems.append("falta cap_drop: ALL")
    if settings.get("CapAdd"):
        problems.append("o container tem cap_add")
    if settings.get("Privileged"):
        problems.append("o container é privileged")
    mode = str(settings.get("NetworkMode") or "")
    if mode in ("host", "none") or mode.startswith("container:"):
        problems.append(f"network_mode {mode.split(':')[0]} não é coberto pelo filtro")
    if str(container["Config"].get("User") or "").split(":")[0] != str(uid):
        problems.append(f"o usuário do container não é o {uid}")
    for option in settings.get("SecurityOpt") or []:
        if str(option).startswith("seccomp") and str(option) not in ("seccomp=builtin", "seccomp:builtin"):
            problems.append("o container troca ou desliga o perfil seccomp padrão")
    if any(_reaches_engine_socket(str(mount.get("Source") or "")) for mount in container.get("Mounts") or []):
        problems.append("o container monta o socket do Docker, do containerd ou do Podman")
    return problems


def _lock_problems(container: Mapping[str, Any], lock: str) -> list[str]:
    for mount in container.get("Mounts") or []:
        if mount.get("Destination") == LOCK_TARGET:
            if mount.get("Type") != "bind" or mount.get("Source") != lock or mount.get("RW"):
                return [f"a trava não é a montagem somente leitura de {lock}"]
            return []
    return ["a trava não está montada (bloco opt-in do compose comentado ou apagado)"]


def _network_problems(container: Mapping[str, Any], networks: ByName, approved: Approved) -> list[str]:
    endpoints = container["NetworkSettings"].get("Networks") or {}
    if not endpoints:
        return ["o container não está em nenhuma rede"]
    problems: list[str] = []
    used: set[str] = set()
    for name, endpoint in endpoints.items():
        mac = str(endpoint.get("MacAddress") or "").lower()
        if networks[name].get("Driver") != "bridge":
            problems.append(f"a rede {name} não é do tipo bridge")
        if mac not in approved.bot_macs:
            problems.append(f"o MAC do bot na rede {name} não está em bot_macs (falta o mac_address nesta rede?)")
        elif mac in used:
            problems.append(f"o MAC {mac} se repete em duas redes do bot")
        used.add(mac)
        others = networks[name].get("Containers") or {}
        if any(
            key != container["Id"] and str(peer.get("MacAddress") or "").lower() == mac for key, peer in others.items()
        ):
            problems.append(f"outro container da rede {name} usa o mesmo MAC do bot")
    return problems


def container_problems(
    container: Mapping[str, Any], networks: ByName, approved: Approved, *, uid: int, lock: str | None
) -> list[str]:
    """Tudo que impede ESTE container de ser o que o filtro reconhece. `lock` é o caminho da trava no host, ou None na observação."""
    labels = container["Config"].get("Labels") or {}
    version = parse_version(labels.get("com.docker.compose.version"))
    problems = _hardening_problems(container, uid)
    problems += [] if container["State"].get("Restarting") else _network_problems(container, networks, approved)
    if version is None or version < MIN_COMPOSE:
        problems.append(f"container criado por um Docker Compose anterior ao {_dotted(MIN_COMPOSE)}")
    if lock is not None:
        problems += _lock_problems(container, lock)
    return problems


def mongo_holders(networks: Iterable[Mapping[str, Any]], approved: Approved) -> set[str]:
    """Os ids dos containers que usam o MAC liberado para o mongo nas redes do bot."""
    return {
        key
        for network in networks
        for key, peer in (network.get("Containers") or {}).items()
        if str(peer.get("MacAddress") or "").lower() in approved.db_macs
    }


# --------------------------------------------------------------------------- Docker e systemd


def _run(command: Sequence[str], timeout: float, **options: Any) -> subprocess.CompletedProcess[str]:
    # Ambiente mínimo: um DOCKER_HOST ou um contexto do usuário não pode levar a conferência a outro daemon.
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
    env["DOCKER_CONFIG"] = "/nonexistent"
    return subprocess.run(  # noqa: S603 (comandos fixos; os caminhos vêm do operador)
        command, capture_output=True, text=True, timeout=timeout, env=env, check=False, **options
    )


class Docker:
    QUERY_TIMEOUT = 10
    STOP_TIMEOUT = 60  # cobre o stop_grace_period de 30 s do compose

    def __init__(self, binary: str, project: str, service: str) -> None:
        self._binary = binary
        self._project = project
        self._service = service

    def active(self) -> bool:
        """False só com o Docker parado de forma limpa (antes do boot dele, no desligamento): aí não há container."""
        try:
            result = _run(["systemctl", "show", "-p", "LoadState,ActiveState", DOCKER_UNIT], self.QUERY_TIMEOUT)
        except _RUN_ERRORS as error:
            raise DaemonError(f"systemctl não respondeu ({type(error).__name__})") from error
        state = dict(line.partition("=")[::2] for line in result.stdout.splitlines())
        active = {"active": True, "reloading": True, "inactive": False}.get(state.get("ActiveState", ""))
        if result.returncode != 0 or state.get("LoadState") != "loaded" or active is None:
            raise DaemonError(f"{DOCKER_UNIT} está em {state.get('ActiveState') or 'estado desconhecido'}")
        return active

    def _call(self, *args: str, timeout: float = QUERY_TIMEOUT) -> str:
        try:
            result = _run([self._binary, *args], timeout)
        except _RUN_ERRORS as error:
            raise DaemonError(f"docker {args[0]} não respondeu ({type(error).__name__})") from error
        if result.returncode != 0:
            raise DaemonError(f"docker {args[0]} falhou (código {result.returncode})")
        return result.stdout

    def _json(self, *args: str) -> Any:
        try:
            return json.loads(self._call(*args))
        except json.JSONDecodeError as error:
            raise DaemonError(f"resposta inesperada de docker {args[0]}") from error

    def running_bots(self) -> list[str]:
        label = "label=com.docker.compose"
        return self._call(
            "ps", "-q", "--no-trunc",
            "--filter", f"{label}.project={self._project}", "--filter", f"{label}.service={self._service}",
        ).split()  # fmt: skip

    def container(self, identifier: str) -> dict[str, Any] | None:
        """O container, ou None se ele sumiu ou parou entre a listagem e a consulta (uma recriação normal do /update)."""
        try:
            found = self._json("container", "inspect", identifier)[0]
        except DaemonError:
            if identifier in self.running_bots():
                raise
            return None
        return found if found["State"].get("Running") else None

    def networks(self, names: Iterable[str]) -> dict[str, Any]:
        found = self._json("network", "inspect", *names)
        return {network["Name"]: network for network in found}

    def host_problems(self) -> list[str]:
        engine = self._call("version", "--format", "{{.Server.Version}}").strip()
        return host_problems(engine, self._json("info", "--format", "{{json .}}"))

    def is_mongo(self, identifier: str) -> bool:
        labels = self._json("container", "inspect", identifier)[0]["Config"].get("Labels") or {}
        return [labels.get(f"com.docker.compose.{name}") for name in ("project", "service")] == [self._project, "mongo"]

    def stop(self, identifier: str) -> bool:
        """Para o container e confirma. True só se ele comprovadamente não está rodando."""
        for action, limit in (("stop", self.STOP_TIMEOUT), ("kill", self.QUERY_TIMEOUT)):
            try:
                self._call(action, identifier, timeout=limit)
            except DaemonError as error:
                _say(str(error))
            try:
                if identifier not in self.running_bots():
                    return True
            except DaemonError as error:
                _say(str(error))
        return False


def _read_identity(
    docker: Docker, approved: Approved, *, uid: int, lock: str | None, required: bool
) -> tuple[list[str], list[str]]:
    """Uma leitura: (ids dos bots em uso, problemas). Sem bot rodando não há o que proteger."""
    problems, live = list[str](), list[bool]()
    identifiers = docker.running_bots()
    for identifier in identifiers:
        container = docker.container(identifier)
        if container is None:
            continue
        # Entre dois reinícios o Docker apaga os MACs e mantém o resto. A próxima subida só confere a trava se o container a monta.
        restarting = bool(container["State"].get("Restarting"))
        try:
            networks = {} if restarting else docker.networks(container["NetworkSettings"].get("Networks") or {})
        except DaemonError:
            if docker.container(identifier) is None:
                continue
            raise
        live.append(not restarting)
        problems += container_problems(container, networks, approved, uid=uid, lock=lock)
        holders = mongo_holders(networks.values(), approved)
        if len(holders) > 1 or not all(docker.is_mongo(holder) for holder in holders):
            problems.append("o MAC liberado para o mongo não é só do serviço mongo deste projeto")
    if live:
        problems += docker.host_problems()
    if required and not any(live):
        problems.append("o bot não está rodando; suba-o e confira de novo")
    return identifiers, problems


def check_identity(docker: Docker, approved: Approved, *, uid: int, lock: str | None, required: bool) -> None:
    """Levanta IdentityError se algum bot em uso não é o que o filtro reconhece."""
    # As consultas são separadas, e um /update pode trocar um container no meio: um problema só vale se a leitura seguinte o repetir.
    previous = None
    for _ in range(IDENTITY_READS):
        current = _read_identity(docker, approved, uid=uid, lock=lock, required=required)
        if not current[1]:
            return
        if current == previous:
            raise IdentityError("; ".join(current[1]))
        previous = current
    raise DaemonError("o container do bot mudou a cada leitura da conferência")


# --------------------------------------------------------------------------- estado no disco e comandos


@dataclasses.dataclass(frozen=True)
class Context:
    docker: Docker
    nft: str
    directory: str
    uid: int
    container: str = "empiremuse"

    @property
    def recovery(self) -> str:
        return RECOVERY.format(container=self.container)

    @property
    def lock(self) -> str:
        return os.path.join(self.directory, LOCK_NAME)

    @property
    def snapshot(self) -> str:
        return os.path.join(self.directory, SNAPSHOT_NAME)


def read_tables(nft: str) -> dict[str, dict[str, Any]]:
    documents: dict[str, dict[str, Any]] = {}
    for family in FAMILIES:
        try:
            result = _run([nft, "-j", "list", "table", family, TABLE], 20)
        except _RUN_ERRORS as error:
            raise CheckError(f"o nft não respondeu ({type(error).__name__})") from error
        if result.returncode != 0:
            raise CheckError(f"a tabela {family} {TABLE} não existe ou o nft falhou")
        documents[family] = json.loads(result.stdout)
    return documents


def _joined(documents: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """As duas tabelas num documento só, para o retrato (o formato é o do check-egress-filter.py)."""
    return {"nftables": [item for family in FAMILIES for item in documents[family]["nftables"]]}


def _clear_lock(path: str) -> None:
    """Apaga a trava. Uma PASTA vazia no lugar dela é o que o Docker cria quando o volume é escrito na forma curta."""
    if os.path.isdir(path) and not os.path.islink(path):
        os.rmdir(path)
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def write_lock(path: str, macs: Iterable[str]) -> None:
    payload = json.dumps({"version": LOCK_VERSION, "macs": sorted(macs)})
    if os.path.isdir(path):
        _clear_lock(path)
    host.write_atomic(path, payload + "\n", 0o444)  # o uid do bot lê de dentro do container


def withdraw_lock(context: Context, *, every_bot: bool) -> bool:
    """Retira a trava e para o bot: todos (vigia) ou só os que a montam. True se nenhum deles continua rodando."""
    try:
        _clear_lock(context.lock)
    except OSError as error:
        _say(f"não foi possível apagar a trava ({type(error).__name__})", critical=True)
    try:
        if not context.docker.active():
            return True  # Docker parado de forma limpa: não há container (o live-restore é reprovado na identidade)
        stopped = True
        for identifier in context.docker.running_bots():
            container = context.docker.container(identifier)
            mounts = (container or {}).get("Mounts") or []
            if container and (every_bot or any(mount.get("Destination") == LOCK_TARGET for mount in mounts)):
                done = context.docker.stop(identifier)
                _say(f"bot {'parado' if done else 'AINDA RODANDO, pare-o à mão'}", critical=True)
                stopped = stopped and done
        return stopped
    except DaemonError as error:
        _say(f"não foi possível confirmar a parada do bot: {error}", critical=True)
        return False


def command_retire(context: Context) -> int:
    if not withdraw_lock(context, every_bot=False):
        _say("as tabelas ficam carregadas porque a parada do bot não foi confirmada", critical=True)
        return 1
    script = "".join(f"table {family} {TABLE}\ndelete table {family} {TABLE}\n" for family in FAMILIES)
    try:
        result = _run([context.nft, "-f", "-"], 20, input=script)
        if result.returncode != 0:
            raise CheckError("o nft não removeu as tabelas")
        if os.path.exists(context.snapshot):
            os.unlink(context.snapshot)
    except (*_RUN_ERRORS, CheckError) as error:
        _say(str(error))
        return 1
    return 0


def command_publish(context: Context) -> int:
    try:
        documents = read_tables(context.nft)
        approved = validate(documents)
        host.write_snapshot(context.snapshot, _joined(documents))
        if approved.enforcing:
            write_lock(context.lock, approved.bot_macs)
    except _TABLE_ERRORS as error:
        _say(f"{error}; a trava não foi publicada. Corrija e rode: {context.recovery}", critical=True)
        command_retire(context)
        return 1
    if not approved.enforcing and not withdraw_lock(context, every_bot=False):
        return 1
    found = {"mongo": approved.db_macs, "dns": approved.dns4, "uplink": approved.uplink}
    exceptions = [f"{name}={','.join(sorted(values))}" for name, values in found.items() if values]
    mode = "recusa, trava publicada" if approved.enforcing else "OBSERVAÇÃO (só conta e registra), sem trava"
    sys.stdout.write(f"filtro de saída (compose) ativo: {mode}; exceções: {' '.join(exceptions) or 'nenhuma'}\n")
    return 0


def command_identity(context: Context, *, require_lock: bool) -> int:
    try:
        if not context.docker.active():
            raise DaemonError(f"{DOCKER_UNIT} não está ativo")
        approved = validate(read_tables(context.nft))
        if require_lock and not approved.enforcing:
            raise CheckError("modo observação ativo, e --require-lock exige o modo que recusa")
        lock = context.lock if require_lock else None
        check_identity(context.docker, approved, uid=context.uid, lock=lock, required=True)
    except (*_TABLE_ERRORS, DaemonError, IdentityError) as error:
        _say(str(error))
        return 1
    sys.stdout.write("o container do bot é o que o filtro reconhece\n")
    return 0


def command_watch(context: Context, *, state: str, limit: int) -> int:
    """0 = nada a fazer; 1 = o bot tem de ser parado (o OnFailure= da unit chama o alerta)."""
    try:
        documents = read_tables(context.nft)
        host.compare_snapshot(_joined(documents), context.snapshot)
        approved = validate(documents)
        if not approved.enforcing:
            raise CheckError("modo observação ativo com o vigia ligado")
        if context.docker.active():
            check_identity(context.docker, approved, uid=context.uid, lock=context.lock, required=False)
        host.record_failures(state, failed=False, limit=limit)
    except IdentityError as error:
        _say(f"o container do bot não é o que o filtro reconhece: {error}")
        return 1
    except (*_TABLE_ERRORS, DaemonError) as error:
        count = host.record_failures(state, failed=True, limit=limit)
        _say(f"{error} (falha {count} de {limit})")
        return 1 if count >= limit else 0
    sys.stdout.write("filtro de saída (compose) íntegro\n")
    return 0


def command_stop_bot(context: Context) -> int:
    stopped = withdraw_lock(context, every_bot=True)
    _say(f"proteção ausente; o bot não volta sozinho. Corrija a causa e rode: {context.recovery}", critical=True)
    return 0 if stopped else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("command", choices=("publish", "identity", "watch", "stop-bot", "retire"))
    parser.add_argument("--require-lock", action="store_true", help="identity: exige a trava e o modo que recusa")
    parser.add_argument("--state", help="watch: arquivo com a contagem de falhas consecutivas")
    parser.add_argument("--failures-to-fail", type=int, default=2, help="watch: falhas de tabela ou daemon até agir")
    parser.add_argument("--project", default="empiremuse", help="projeto do Compose do bot")
    parser.add_argument("--service", default="bot", help="serviço do bot no Compose")
    parser.add_argument("--container", default="empiremuse", help="nome do container, no comando de recuperação")
    parser.add_argument("--uid", type=int, default=10001, help="uid do bot no container")
    parser.add_argument("--directory", default=RUNTIME_DIR, help="pasta da trava e do retrato")
    parser.add_argument("--nft", default="nft", help="caminho do nft")
    parser.add_argument("--docker", default="docker", help="caminho do docker")
    args = parser.parse_args(argv)
    docker = Docker(args.docker, args.project, args.service)
    context = Context(docker, args.nft, args.directory, args.uid, args.container)
    if args.command == "identity":
        return command_identity(context, require_lock=args.require_lock)
    if args.command == "watch":
        if not args.state:
            parser.error("watch precisa de --state")
        return command_watch(context, state=args.state, limit=args.failures_to_fail)
    return {"publish": command_publish, "stop-bot": command_stop_bot, "retire": command_retire}[args.command](context)


if __name__ == "__main__":
    sys.exit(main())
