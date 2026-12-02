#!/usr/bin/env python3
"""Confere o filtro de saída carregado: valida uma tabela NOVA (mundo fechado) e vigia a tabela em uso (igualdade com um retrato). Sai com 1 se falhar.

    check-egress-filter.py [--enforce] [--uid 10001] [--env CREDENCIAL] [--resolv /etc/resolv.conf] [--write-snapshot ARQ]
    check-egress-filter.py --compare-snapshot ARQ [--state ARQ --failures-to-fail 2]

Só biblioteca padrão; roda com `python3 -I`. Na unit do bot: ExecStartPre=+/usr/local/sbin/check-egress-filter.py --enforce --uid N --env <credencial>
(o "+" roda com privilégios: o bot não tem CAP_NET_ADMIN).

CAMADA 1, validar uma tabela nova (instalação, reload, ExecStartPre do bot): MUNDO FECHADO sobre `nft -j list table inet empiremuse_egress`.
- Só existe a tabela inet empiremuse_egress, sem flags (uma tabela `dormant` não registra hooks e não filtra), com as 4 cadeias e os 5 conjuntos esperados, nenhum outro tipo de objeto; `output` é cadeia base (type filter, hook output, prioridade 0, policy accept)
  e as demais não têm hook.
- Cada classe de regra tem uma LISTA PERMITIDA de expressões e qualquer outra chave reprova (limit, quota, ct count, mark, nat... estreitam ou desviam a regra):
  despacho e negações só `match`, `counter`, `jump`; exceções só `match`, `counter`, `accept`; `deny_enforce` só `match`, `counter` e `reject`/`drop`, com a ÚLTIMA regra
  recusando sem condição; `deny_observe` só `accept`; regras de log só `match`, `limit`, `log` e `set` (add em seen4/seen6).
- Despacho positivo `meta skuid == uid` com jump para bot_out; cada classe de exceção UMA vez e com forma exata; as três negações (fib local, deny4, deny6) por DESTINO,
  UMA condição de igualdade cada e para a MESMA cadeia de veredito; todo `accept` antes da primeira negação.
- deny4/deny6 contêm TODAS as faixas da lista completa (REQUIRED_*, igual à do arquivo de regras; o teste compara as duas); allow_loopback_tcp só `127.0.0.1 . porta`.
- `--enforce`: o modo observação também reprova. `--write-snapshot ARQ`: se tudo passou, grava o retrato normalizado (sem handles, valores de counter e elementos dinâmicos
  de seen4/seen6) em ARQ, do root, 0600 e de forma atômica.
- `--env`: lê SÓ PORT, SERVER_PORT e RADIO_RELAY_PORT (JSON ou KEY=VALUE como o python-dotenv; nunca executa nem imprime o resto) e confere as portas do filtro, nos dois sentidos,
  com a MESMA lógica do bot (web = PORT, senão SERVER_PORT, senão 6000; Lavalink = SERVER_PORT, senão 8090). O arquivo e TODOS os diretórios do caminho real (até /) têm de ser do root e sem
  escrita para grupo e outros (um diretório sticky, como /var/tmp, é aceito porque só o dono mexe nas entradas dele). Use um subdiretório do root, nunca /var/tmp direto.

CAMADA 2, o vigia (`--compare-snapshot ARQ --enforce`): a tabela viva, normalizada, tem de ser IGUAL ao retrato gravado depois de uma validação aprovada E tem de passar de novo na validação em mundo fechado no modo que recusa (sem isso, um reload para o modo observação regravaria o retrato e o vigia o aprovaria). Qualquer diferença, retrato
ausente ou com dono/permissão errados é falha. Com `--state` o vigia só sai com 1 depois de `--failures-to-fail` falhas CONSECUTIVAS; se o estado não puder ser gravado, ele age.
- avisa (sem reprovar) se o resolv.conf não aponta para 127.0.0.53, o único DNS liberado.
"""

from __future__ import annotations

import argparse
import copy
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

FAMILY = "inet"
TABLE = "empiremuse_egress"
DENY_CHAINS = ("deny_enforce", "deny_observe")
EXPECTED_CHAINS = frozenset({"output", "bot_out", "deny_enforce", "deny_observe"})
EXPECTED_SETS = frozenset({"deny4", "deny6", "allow_loopback_tcp", "seen4", "seen6"})
DYNAMIC_SETS = ("seen4", "seen6")
ITEM_KINDS = frozenset({"metainfo", "table", "chain", "rule", "set"})
# Listas COMPLETAS, iguais às de empiremuse-egress.nft (o teste do harness compara as duas, para não divergirem).
REQUIRED_DENY4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
REQUIRED_DENY6 = (
    "::/96",
    "::ffff:0:0/96",
    "64:ff9b::/96",
    "64:ff9b:1::/48",
    "100::/64",
    "2001::/32",
    "2002::/16",
    "fc00::/7",
    "fe80::/10",
    "fec0::/10",
    "ff00::/8",
)
# Mundo fechado: as expressões permitidas por classe de regra. Qualquer outra chave reprova.
ALLOWED_EXPRESSIONS = {
    "dispatch": frozenset({"match", "counter", "jump"}),
    "denial": frozenset({"match", "counter", "jump"}),
    "exception": frozenset({"match", "counter", "accept"}),
    "deny_enforce": frozenset({"match", "counter", "reject", "drop"}),
    "deny_observe": frozenset({"accept"}),
    "log": frozenset({"match", "limit", "log", "set"}),
}
ENV_PORT_NAMES = ("PORT", "SERVER_PORT", "RADIO_RELAY_PORT")
DEFAULT_WEB_PORT = 6000
DEFAULT_LAVALINK_PORT = 8090
VERDICTS = ("accept", "drop", "reject", "jump", "goto", "return", "queue", "continue")
SNAPSHOT_VERSION = 1


# Tuplas nomeadas de propósito: `except A, B:` (PEP 758, que o ruff format do projeto escreve) só existe no Python 3.14, e este script roda com o
# python3 do host e do runner. Não troque por `except (A, B)` inline.
_PARSE_ERRORS = (ValueError, KeyError, TypeError)
_NFT_ERRORS = (OSError, subprocess.SubprocessError)
_STATE_ERRORS = (OSError, ValueError)


class CheckError(Exception):
    """Falha de conferência: a mensagem vai para o stderr e o processo sai com 1."""


_CHECK_ERRORS = (CheckError, json.JSONDecodeError, KeyError, TypeError, OSError)


def _expr_key(expr: dict[str, Any]) -> str:
    return next(iter(expr))


def _verdict(rule: dict[str, Any]) -> str | None:
    for expr in reversed(rule.get("expr", [])):
        kind = _expr_key(expr)
        if kind in VERDICTS:
            return kind
    return None


def _jump_target(rule: dict[str, Any]) -> str | None:
    for expr in rule.get("expr", []):
        if _expr_key(expr) == "jump":
            return str(expr["jump"]["target"])
    return None


def _matches(rule: dict[str, Any]) -> list[dict[str, Any]]:
    return [expr["match"] for expr in rule.get("expr", []) if _expr_key(expr) == "match"]


def _require_keys(rule: dict[str, Any], kind: str, where: str) -> None:
    """Mundo fechado: toda expressão da regra tem de estar na lista permitida da classe; qualquer outra (limit, quota, mark, nat...) reprova."""
    extra = {_expr_key(expr) for expr in rule.get("expr", [])} - ALLOWED_EXPRESSIONS[kind]
    if extra:
        raise CheckError(f"expressão não permitida ({', '.join(sorted(extra))}) em {where}")


def _left_is(match: dict[str, Any], kind: str, **fields: str) -> bool:
    left = match.get("left", {})
    body = left.get(kind) if isinstance(left, dict) else None
    return isinstance(body, dict) and all(body.get(key) == value for key, value in fields.items())


def _right_values(match: dict[str, Any]) -> list[Any]:
    right = match.get("right")
    if isinstance(right, dict) and "set" in right:
        return list(right["set"])
    return right if isinstance(right, list) else [right]


def _nft_document(nft: str) -> dict[str, Any]:
    try:
        raw = subprocess.run(  # noqa: S603 (caminho do nft vem do próprio operador)
            [nft, "-j", "list", "table", FAMILY, TABLE], capture_output=True, text=True, check=True, timeout=20
        ).stdout
    except _NFT_ERRORS as error:
        raise CheckError(f"a tabela {FAMILY} {TABLE} não existe ou o nft falhou ({type(error).__name__})") from error
    document = json.loads(raw)
    if not isinstance(document, dict) or "nftables" not in document:
        raise CheckError("saída inesperada do nft -j")
    return document


def _organize(
    document: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    rules: dict[str, list[dict[str, Any]]] = {}
    chains: dict[str, dict[str, Any]] = {}
    sets: dict[str, dict[str, Any]] = {}
    tables: list[dict[str, Any]] = []
    for item in document["nftables"]:
        kind = _expr_key(item)
        if kind not in ITEM_KINDS:
            raise CheckError(f"objeto não permitido na tabela ({kind})")
        body = item[kind]
        if kind == "table":
            tables.append(body)
        elif kind == "chain":
            chains[body["name"]] = body
        elif kind == "set":
            sets[body["name"]] = body
        elif kind == "rule":
            rules.setdefault(body["chain"], []).append(body)
    # O objeto table também é inspecionado: uma tabela `dormant` (flags) não registra nenhum hook e não filtra nada, mas o resto dela pareceria perfeito.
    if len(tables) != 1 or tables[0].get("family") != FAMILY or tables[0].get("name") != TABLE:
        raise CheckError("o documento não tem exatamente a tabela inet empiremuse_egress esperada")
    if tables[0].get("flags") or set(tables[0]) - {"family", "name", "handle", "flags"}:
        raise CheckError(
            "a tabela tem flags ou propriedades fora do esperado (ex.: dormant: não registra hooks e não filtra)"
        )
    if set(chains) != EXPECTED_CHAINS:
        raise CheckError("as cadeias da tabela não são exatamente as esperadas")
    if set(sets) != EXPECTED_SETS:
        raise CheckError("os conjuntos da tabela não são exatamente os esperados")
    return rules, chains, sets


def _element_range(element: Any) -> tuple[int, int] | None:
    """O intervalo (inicio, fim) de um elemento de conjunto de endereços, ou None se não for endereço/prefixo/faixa."""
    try:
        if isinstance(element, str):
            address = ipaddress.ip_address(element)
            return int(address), int(address)
        if "prefix" in element:
            network = ipaddress.ip_network(f"{element['prefix']['addr']}/{element['prefix']['len']}", strict=False)
            return int(network.network_address), int(network.broadcast_address)
        if "range" in element:
            return int(ipaddress.ip_address(element["range"][0])), int(ipaddress.ip_address(element["range"][1]))
    except _PARSE_ERRORS:
        return None
    return None


def _check_cover(sets: dict[str, dict[str, Any]], name: str, required: Sequence[str]) -> None:
    if name not in sets or not sets[name].get("elem"):
        raise CheckError(f"o conjunto {name} está vazio ou ausente")
    ranges = [r for r in (_element_range(e) for e in sets[name]["elem"]) if r is not None]
    for text in required:
        network = ipaddress.ip_network(text)
        low, high = int(network.network_address), int(network.broadcast_address)
        if not any(start <= low and high <= end for start, end in ranges):
            raise CheckError(f"o conjunto {name} não cobre {text}")


def _check_chains(chains: dict[str, dict[str, Any]]) -> None:
    base = chains["output"]
    if (
        base.get("type") != "filter"
        or base.get("hook") != "output"
        or base.get("prio") != 0
        or base.get("policy") != "accept"
    ):
        raise CheckError("a cadeia output não é base `type filter hook output priority 0; policy accept`")
    for name in ("bot_out", *DENY_CHAINS):
        if "hook" in chains[name] or "type" in chains[name]:
            raise CheckError(f"a cadeia {name} não pode ser uma cadeia base (sem hook)")


def _check_output(rules: dict[str, list[dict[str, Any]]], uid: int) -> None:
    own = rules.get("output", [])
    if len(own) != 1:
        raise CheckError(f"a cadeia output deve ter UMA regra (despacho por uid), tem {len(own)}")
    _require_keys(own[0], "dispatch", "output (despacho)")
    matches = _matches(own[0])
    skuid_ok = (
        len(matches) == 1
        and _left_is(matches[0], "meta", key="skuid")
        and matches[0].get("op") == "=="
        and matches[0].get("right") == uid
    )
    if not (skuid_ok and _jump_target(own[0]) == "bot_out" and _verdict(own[0]) == "jump"):
        raise CheckError(f"a regra de output não é `meta skuid == {uid}` com jump para bot_out")


def _check_deny_chains(rules: dict[str, list[dict[str, Any]]]) -> None:
    enforce = rules.get("deny_enforce", [])
    if not enforce:
        raise CheckError("deny_enforce está vazia")
    for rule in enforce:
        _require_keys(rule, "deny_enforce", "deny_enforce")
        if _verdict(rule) not in ("reject", "drop"):
            raise CheckError("deny_enforce deve ter só vereditos que recusam (reject ou drop)")
    last = enforce[-1]
    if _matches(last) or {_expr_key(expr) for expr in last["expr"]} - {"counter", "reject", "drop"}:
        raise CheckError("a última regra de deny_enforce deve recusar sem condição nem outra expressão")
    observe = rules.get("deny_observe", [])
    if len(observe) != 1 or [_expr_key(expr) for expr in observe[0].get("expr", [])] != ["accept"]:
        raise CheckError("deny_observe deve ter só `accept`")


def _is_exact_daddr(match: dict[str, Any], value: str) -> bool:
    return (
        _left_is(match, "payload", protocol="ip", field="daddr")
        and match.get("op") == "=="
        and match.get("right") == value
    )


def _exact_dports(match: dict[str, Any], protocol: str) -> list[int] | None:
    """As portas (inteiros exatos) de um `<protocolo> dport == ...`; None se não for igualdade exata de inteiros."""
    if not _left_is(match, "payload", protocol=protocol, field="dport") or match.get("op") != "==":
        return None
    values = _right_values(match)
    return (
        [v for v in values if isinstance(v, int) and not isinstance(v, bool)]
        if all(isinstance(v, int) for v in values)
        else None
    )


def _only_right(match: dict[str, Any], allowed: set[str]) -> bool:
    values = _right_values(match)
    return (
        bool(values)
        and all(isinstance(v, str) for v in values)
        and set(values) <= allowed
        and match.get("op") in ("==", "in")
    )


def _classify_accept(rule: dict[str, Any], sets: dict[str, dict[str, Any]]) -> tuple[str, list[int]]:
    """Classifica um `accept` de bot_out. Cada classe tem uma FORMA exata (condições, operador e valores); o comentário só nomeia a classe."""
    _require_keys(rule, "exception", "uma exceção de bot_out")
    matches = _matches(rule)
    comment = rule.get("comment")
    if comment is None:
        if (
            len(matches) == 1
            and _left_is(matches[0], "ct", key="state")
            and matches[0].get("op") in ("==", "in")
            and set(_right_values(matches[0])) == {"established"}
        ):
            return "established", []
        if (
            len(matches) == 2
            and _left_is(matches[0], "ct", key="state")
            and matches[0].get("op") in ("==", "in")
            and set(_right_values(matches[0])) == {"related"}
        ):
            if _left_is(matches[1], "meta", key="l4proto") and _only_right(matches[1], {"icmp", "ipv6-icmp"}):
                return "related-icmp", []
        raise CheckError("`accept` inesperado em bot_out (sem classe conhecida)")
    if comment in ("lavalink+web", "relay"):
        ports = _exact_dports(matches[1], "tcp") if len(matches) == 2 else None
        if len(matches) != 2 or not _is_exact_daddr(matches[0], "127.0.0.1") or not ports:
            raise CheckError(f"a exceção {comment} não é `127.0.0.1` exato com portas TCP exatas")
        if len(set(ports)) > (2 if comment == "lavalink+web" else 1):
            raise CheckError(f"a exceção {comment} libera portas demais")
        return comment, ports
    if comment == "dns":
        ports = _exact_dports(matches[2], "th") if len(matches) == 3 else None
        if len(matches) != 3 or not _is_exact_daddr(matches[0], "127.0.0.53") or ports != [53]:
            raise CheckError("a exceção de DNS não é 127.0.0.53:53 exato")
        if not (_left_is(matches[1], "meta", key="l4proto") and _only_right(matches[1], {"tcp", "udp"})):
            raise CheckError("a exceção de DNS não é só TCP e UDP")
        return "dns", []
    if comment == "extra":
        concat = matches[0].get("left", {}).get("concat") if len(matches) == 1 else None
        shape_ok = (
            isinstance(concat, list)
            and len(concat) == 2
            and _left_is({"left": concat[0]}, "payload", protocol="ip", field="daddr")
            and _left_is({"left": concat[1]}, "payload", protocol="tcp", field="dport")
            and matches[0].get("op") == "=="
            and matches[0].get("right") == "@allow_loopback_tcp"
        )
        if not shape_ok:
            raise CheckError("a regra `extra` não é só `ip daddr . tcp dport @allow_loopback_tcp`")
        for element in sets.get("allow_loopback_tcp", {}).get("elem", []):
            pair = element.get("concat") if isinstance(element, dict) else None
            if not (pair and pair[0] == "127.0.0.1" and isinstance(pair[1], int)):
                raise CheckError("allow_loopback_tcp só pode ter `127.0.0.1 . porta` exata")
        return "extra", []
    raise CheckError(f"`accept` com comentário desconhecido ({comment}) em bot_out")


def _classify_denial(rule: dict[str, Any]) -> tuple[str, str]:
    """(seletor, cadeia de veredito) de uma negação de bot_out: UMA condição de igualdade sobre o endereço de DESTINO."""
    _require_keys(rule, "denial", "uma negação de bot_out")
    target = _jump_target(rule)
    if target not in DENY_CHAINS:
        raise CheckError(f"jump inesperado em bot_out (para {target})")
    matches = _matches(rule)
    if len(matches) != 1 or matches[0].get("op") != "==":
        raise CheckError(
            "a regra de negação deve ter UMA condição de igualdade (o seletor), nada que a estreite ou inverta"
        )
    fib = matches[0].get("left", {}).get("fib", {})
    if (
        _left_is(matches[0], "fib", result="type")
        and fib.get("flags") == ["daddr"]
        and matches[0].get("right") == "local"
    ):
        return "local", str(target)
    if matches[0].get("right") == "@deny4" and _left_is(matches[0], "payload", protocol="ip", field="daddr"):
        return "@deny4", str(target)
    if matches[0].get("right") == "@deny6" and _left_is(matches[0], "payload", protocol="ip6", field="daddr"):
        return "@deny6", str(target)
    raise CheckError("negação com seletor desconhecido (o seletor tem de olhar o endereço de DESTINO, daddr)")


def _check_log_rule(rule: dict[str, Any]) -> None:
    _require_keys(rule, "log", "uma regra de log de bot_out")
    if not any(_expr_key(expr) == "log" for expr in rule.get("expr", [])):
        raise CheckError("regra sem veredito e sem log em bot_out")
    for expr in rule["expr"]:
        if _expr_key(expr) == "set":
            statement = expr["set"]
            if statement.get("op") != "add" or statement.get("set") not in ("@seen4", "@seen6"):
                raise CheckError("a regra de log só pode registrar em seen4/seen6 (add)")


def _check_bot_out(
    rules: dict[str, list[dict[str, Any]]], sets: dict[str, dict[str, Any]]
) -> tuple[str, dict[str, list[int]]]:
    ports: dict[str, list[int]] = {}
    seen_classes: list[str] = []
    first_denial: int | None = None
    last_accept = -1
    denial_targets: dict[str, str] = {}
    for index, rule in enumerate(rules.get("bot_out", [])):
        verdict = _verdict(rule)
        if verdict == "accept":
            kind, found = _classify_accept(rule, sets)
            if kind in seen_classes:
                raise CheckError(
                    f"a regra {kind} aparece mais de uma vez em bot_out (cada classe de exceção existe UMA vez)"
                )
            seen_classes.append(kind)
            ports[kind] = found
            last_accept = index
        elif verdict == "jump":
            selector, target = _classify_denial(rule)
            if selector in denial_targets:
                raise CheckError(f"negação {selector} repetida em bot_out")
            denial_targets[selector] = target
            first_denial = index if first_denial is None else first_denial
        elif verdict is None:
            _check_log_rule(rule)
        else:
            raise CheckError(f"veredito inesperado ({verdict}) em bot_out")
    for needed in ("established", "related-icmp", "lavalink+web", "relay", "extra", "dns"):
        if needed not in seen_classes:
            raise CheckError(f"falta a regra {needed} em bot_out")
    if set(denial_targets) != {"local", "@deny4", "@deny6"}:
        raise CheckError("faltam negações (fib local, deny4 e deny6 precisam pular para um veredito)")
    if len(set(denial_targets.values())) != 1:
        raise CheckError("as três negações não pulam para a MESMA cadeia de veredito")
    if first_denial is None or last_accept > first_denial:
        raise CheckError("há `accept` depois da primeira negação")
    return next(iter(denial_targets.values())), ports


def _require_root_owned_path(path: str, what: str) -> None:
    """O arquivo e TODOS os diretórios do caminho real (até /) têm de ser do root e sem escrita para grupo e outros.

    Um diretório com o bit sticky (como /var/tmp, 1777) é aceito: só o dono mexe nas entradas dele. Quem edita o arquivo decide o que o check aprova.
    """
    real = os.path.realpath(path)
    current = real
    while True:
        info = os.stat(current)
        sticky = bool(info.st_mode & stat.S_ISVTX) and stat.S_ISDIR(info.st_mode) and current != real
        if info.st_uid != 0 or (info.st_mode & 0o022 and not sticky):
            raise CheckError(
                f"{what} e cada diretório do caminho precisam ser do root e sem escrita para grupo e outros"
            )
        parent = os.path.dirname(current)
        if parent == current:
            return
        current = parent


_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_references(values: dict[str, str]) -> dict[str, str]:
    """Expande `${NOME}` e `${NOME:-padrão}` entre as três variáveis, como o python-dotenv. Referência a QUALQUER outra variável reprova:
    o check não lê o resto do arquivo, então não consegue saber o valor e não adivinha."""

    def resolve(name: str, depth: int) -> str:
        if depth > 4:
            raise CheckError("referências circulares entre PORT, SERVER_PORT e RADIO_RELAY_PORT")
        return _REFERENCE.sub(lambda match: lookup(match, depth + 1), values.get(name, ""))

    def lookup(match: re.Match[str], depth: int) -> str:
        target, default = match.group(1), match.group(2)
        if target not in ENV_PORT_NAMES:
            raise CheckError(
                "o env do bot referencia uma variável que o check não lê (só PORT, SERVER_PORT e RADIO_RELAY_PORT)"
            )
        return resolve(target, depth) or (default or "")

    return {name: resolve(name, 0) for name in values}


def _read_root_owned(path: str, what: str) -> str:
    """Lê o arquivo SÓ depois de conferir a cadeia de diretórios do caminho real e o próprio descritor aberto.

    Abre o realpath com O_NOFOLLOW e confere dono e modo no descritor (fstat): um link trocado entre a checagem e a abertura não leva a outro arquivo.
    """
    real = os.path.realpath(path)
    _require_root_owned_path(real, what)
    descriptor = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise CheckError(f"{what} precisa ser um arquivo comum do root e sem escrita para grupo e outros")
        return handle.read()


def _read_env_ports(path: str) -> tuple[int, int, int]:
    """(porta web, porta do Lavalink, RADIO_RELAY_PORT) como o BOT as resolve; só PORT, SERVER_PORT e RADIO_RELAY_PORT são lidas.

    Igual ao bot (`config_loader.resolve_port`): a web é PORT, senão SERVER_PORT (Pterodactyl), senão 6000; o Lavalink local usa SERVER_PORT, senão 8090.
    Nada além dessas chaves é guardado nem impresso.
    """
    text = _read_root_owned(path, "o arquivo do --env")
    values: dict[str, str] = {}
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            values = {name: str(data[name]) for name in ENV_PORT_NAMES if data.get(name) not in (None, "")}
    except json.JSONDecodeError:
        for name in ENV_PORT_NAMES:
            # Formato .env como o python-dotenv: `export` opcional, aspas opcionais, comentário inline (` # ...`) em valor sem aspas, o último vale.
            found = re.findall(rf"^\s*(?:export\s+)?{name}\s*=(.*)$", text, re.MULTILINE)
            if not found:
                continue
            raw = found[-1].strip()
            quoted = re.match(r"""^(['"])(.*?)\1\s*(?:#.*)?$""", raw)
            value = quoted.group(2) if quoted else re.sub(r"\s+#.*$", "", raw).strip()
            if value:
                values[name] = value
    values = _expand_references(values)
    try:
        web = int(values.get("PORT") or values.get("SERVER_PORT") or DEFAULT_WEB_PORT)
        return web, int(values.get("SERVER_PORT") or DEFAULT_LAVALINK_PORT), int(values.get("RADIO_RELAY_PORT") or 0)
    except ValueError as error:
        raise CheckError("PORT, SERVER_PORT ou RADIO_RELAY_PORT do env do bot não é número") from error


def _check_env(path: str, ports: dict[str, list[int]]) -> None:
    web, lavalink, relay_env = _read_env_ports(path)
    if set(ports["lavalink+web"]) != {web, lavalink}:
        raise CheckError(
            f"portas do filtro {sorted(set(ports['lavalink+web']))} diferem das do bot (web {web}, Lavalink {lavalink})"
        )
    relay_filter = ports["relay"][0] if ports["relay"] else 0
    if relay_env and not relay_filter:
        raise CheckError(f"o bot usa RADIO_RELAY_PORT={relay_env} e o filtro não a libera (a rádio ao vivo falharia)")
    if relay_filter and not relay_env:
        raise CheckError(
            f"o filtro libera o relay {relay_filter} mas o bot não define RADIO_RELAY_PORT (porta aberta sem dono)"
        )
    if relay_filter and relay_filter != relay_env:
        raise CheckError(f"o filtro libera o relay {relay_filter} e o bot usa {relay_env}")


def _warn_resolv(path: str) -> None:
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        text = ""
    if not re.search(r"^\s*nameserver\s+127\.0\.0\.53\s*$", text, re.MULTILINE):
        sys.stderr.write(
            "AVISO: o resolv.conf não aponta para 127.0.0.53, o único DNS que o filtro libera; a resolução de nomes do bot vai falhar.\n"
        )


def _scrub(value: Any) -> Any:
    """Remove o que muda sozinho: handles e os valores dos counters. O resto, inclusive comentários e ordem das regras, fica."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, inner in value.items():
            if key == "handle":
                continue
            if key == "counter" and isinstance(inner, dict) and set(inner) <= {"packets", "bytes"}:
                cleaned[key] = None
            else:
                cleaned[key] = _scrub(inner)
        return cleaned
    if isinstance(value, list):
        return [_scrub(inner) for inner in value]
    return value


def normalize(document: dict[str, Any]) -> list[dict[str, Any]]:
    """A tabela em forma estável: sem metainfo, handles, valores de counter nem elementos dinâmicos de seen4/seen6; elementos dos demais conjuntos ordenados."""
    items: list[dict[str, Any]] = []
    for item in document["nftables"]:
        kind = _expr_key(item)
        if kind == "metainfo":
            continue
        body = _scrub(copy.deepcopy(item[kind]))
        if kind == "set":
            if body.get("name") in DYNAMIC_SETS:
                body.pop("elem", None)
            elif "elem" in body:
                body["elem"] = sorted(body["elem"], key=lambda element: json.dumps(element, sort_keys=True))
        items.append({kind: body})
    return items


def _write_snapshot(path: str, document: dict[str, Any]) -> None:
    payload = json.dumps({"version": SNAPSHOT_VERSION, "table": normalize(document)}, sort_keys=True)
    temp = f"{path}.tmp"
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def _compare_snapshot(document: dict[str, Any], path: str) -> None:
    """A tabela viva, normalizada, tem de ser IGUAL ao retrato aprovado; retrato ausente, adulterado ou de outro dono é falha."""
    try:
        info = os.stat(path)
    except OSError as error:
        raise CheckError("o retrato da tabela não existe (o filtro não foi validado e carregado pela unit)") from error
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise CheckError("o retrato da tabela precisa ser um arquivo do root com modo 0600")
    _require_root_owned_path(path, "o retrato da tabela")
    with open(path, encoding="utf-8") as handle:
        stored = json.load(handle)
    if not isinstance(stored, dict):
        raise CheckError("o retrato da tabela não tem o formato esperado")
    if stored.get("version") != SNAPSHOT_VERSION:
        raise CheckError("versão do retrato desconhecida")
    if stored.get("table") != normalize(document):
        raise CheckError("a tabela em uso difere do retrato aprovado")


def _validate_table(
    document: dict[str, Any], uid: int, *, enforce: bool, env: str | None
) -> tuple[str, dict[str, list[int]]]:
    """A validação em mundo fechado de uma tabela. Devolve (modo, portas) ou levanta CheckError."""
    rules, chains, sets = _organize(document)
    _check_chains(chains)
    _check_output(rules, uid)
    _check_deny_chains(rules)
    _check_cover(sets, "deny4", REQUIRED_DENY4)
    _check_cover(sets, "deny6", REQUIRED_DENY6)
    target, ports = _check_bot_out(rules, sets)
    if env:
        _check_env(env, ports)
    mode = "recusa" if target == "deny_enforce" else "OBSERVAÇÃO (só conta e registra)"
    if target != "deny_enforce" and enforce:
        raise CheckError("MODO OBSERVAÇÃO (deny_observe) ativo, e esta conferência exige o modo que recusa")
    return mode, ports


def _record_failures(path: str, *, failed: bool, limit: int) -> int:
    """Falhas CONSECUTIVAS do vigia, no arquivo de estado (no diretório de runtime da unit, gravado de forma atômica); sucesso zera.

    Se o estado não puder ser gravado, o vigia AGE (devolve o limite): sem contador não há como esperar a segunda falha.
    """
    count = 0
    if failed:
        try:
            with open(path, encoding="utf-8") as handle:
                count = int(handle.read().strip() or 0)
        except _STATE_ERRORS:
            count = 0
        count += 1
    try:
        temp = f"{path}.tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(f"{count}\n")
        os.replace(temp, path)
    except OSError as error:
        if not failed:
            # Zerar o contador falhou: o valor antigo continua no disco. Não anuncie sucesso; o chamador trata como estado indisponível.
            raise CheckError("não foi possível zerar o contador de falhas do vigia") from error
        return limit
    return count


def _failure_exit(args: argparse.Namespace, error: Exception) -> int:
    sys.stderr.write(f"filtro de saída: {error}\n")
    if not args.state:
        return 1
    count = _record_failures(args.state, failed=True, limit=args.failures_to_fail)
    if count < args.failures_to_fail:
        sys.stderr.write(
            f"filtro de saída: falha {count} de {args.failures_to_fail}; aguardando a confirmação antes de agir\n"
        )
        return 0
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--enforce", action="store_true", help="o modo observação também reprova")
    parser.add_argument("--uid", type=int, default=10001, help="uid do bot (padrão 10001)")
    parser.add_argument(
        "--env", help="arquivo de env/credencial do bot (só PORT, SERVER_PORT e RADIO_RELAY_PORT são lidas)"
    )
    parser.add_argument("--resolv", default="/etc/resolv.conf", help="resolv.conf a conferir")
    parser.add_argument(
        "--write-snapshot", help="com a validação aprovada, grava o retrato normalizado da tabela neste arquivo"
    )
    parser.add_argument(
        "--compare-snapshot",
        help="vigia: a tabela viva tem de ser igual a este retrato; com --enforce também passa na validação em mundo fechado (modo que recusa)",
    )
    parser.add_argument("--state", help="arquivo de estado (vigia): conta falhas consecutivas entre execuções")
    parser.add_argument(
        "--failures-to-fail",
        type=int,
        default=1,
        help="com --state: só sai com 1 depois de N falhas CONSECUTIVAS (padrão 1)",
    )
    parser.add_argument("--nft", default="nft", help="caminho do nft")
    args = parser.parse_args(argv)

    if args.compare_snapshot:
        try:
            document = _nft_document(args.nft)
            _compare_snapshot(document, args.compare_snapshot)
            if args.enforce:
                # O vigia exige AS DUAS coisas: igualdade com o retrato E a validação em mundo fechado da tabela viva no modo que recusa. Só a igualdade
                # aprovaria um reload para o modo observação (o retrato seria regravado) enquanto o bot roda sem filtro.
                _validate_table(document, args.uid, enforce=True, env=None)
            if args.state:
                _record_failures(args.state, failed=False, limit=args.failures_to_fail)
        except _CHECK_ERRORS as error:
            return _failure_exit(args, error)
        sys.stdout.write("filtro de saída igual ao retrato aprovado\n")
        return 0

    try:
        document = _nft_document(args.nft)
        mode, _ = _validate_table(document, args.uid, enforce=args.enforce, env=args.env)
        if args.write_snapshot:
            _write_snapshot(args.write_snapshot, document)
        if args.state:
            _record_failures(args.state, failed=False, limit=args.failures_to_fail)
    except _CHECK_ERRORS as error:
        return _failure_exit(args, error)
    _warn_resolv(args.resolv)
    sys.stdout.write(f"filtro de saída ativo ({mode})\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
