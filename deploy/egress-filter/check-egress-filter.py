#!/usr/bin/env python3
"""Confere a ESTRUTURA do filtro de saída carregado (não só que há texto parecido) e, opcionalmente, o env do bot. Sai com 1 se algo falhar.

    check-egress-filter.py [--enforce] [--uid 10001] [--env /var/tmp/.../bot.env.json] [--resolv /etc/resolv.conf]

Na unit do bot: ExecStartPre=+/usr/local/sbin/check-egress-filter.py --enforce --env <credencial> (o "+" roda com privilégios: o bot não tem
CAP_NET_ADMIN). Só biblioteca padrão; roda com `python3 -I`.

O que é conferido (via `nft -j list table inet empiremuse_egress`):
- a cadeia `output` (hook output, policy accept) tem UMA regra: `meta skuid == uid` e jump para `bot_out` (despacho positivo);
- `deny_enforce` só tem vereditos que recusam (reject/drop) e `deny_observe` só `accept`;
- em `bot_out` o único `accept` possível é o conhecido (conntrack established, related só de ICMP, e as exceções exatas 127.0.0.1/127.0.0.53),
  todos antes da primeira negação; as TRÊS negações (fib local, deny4, deny6) pulam para a MESMA cadeia de veredito;
- os conjuntos deny4/deny6 cobrem as faixas obrigatórias; o conjunto de exceções extras só tem 127.0.0.1 . porta exata.
- `--enforce`: o modo observação também reprova.
- `--env`: lê SÓ as chaves PORT, SERVER_PORT e RADIO_RELAY_PORT (JSON ou KEY=VALUE como o python-dotenv: aspas, `export`, comentário inline; nunca executa nem
  imprime o resto) e confere as portas do filtro contra elas, nos dois sentidos (relay no bot sem relay no filtro e o inverso). Chave ausente ou vazia usa o padrão
  (6000 e 8090; relay sem exceção); valor que não é número é erro. O arquivo precisa ser legível pela unit que roda o check: as units do filtro e do vigia não usam
  PrivateTmp, então o `/var/tmp` do host serve; prefira mesmo um caminho persistente fora de /tmp e /var/tmp.
- avisa (sem reprovar) se o /etc/resolv.conf não aponta para 127.0.0.53, o único DNS liberado.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

FAMILY = "inet"
TABLE = "empiremuse_egress"
DENY_CHAINS = ("deny_enforce", "deny_observe")
REQUIRED_DENY4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
REQUIRED_DENY6 = ("::1/128", "::ffff:0:0/96", "fc00::/7", "fe80::/10", "ff00::/8")
ENV_PORT_NAMES = ("PORT", "SERVER_PORT", "RADIO_RELAY_PORT")
DEFAULT_WEB_PORT = 6000
DEFAULT_LAVALINK_PORT = 8090
VERDICTS = ("accept", "drop", "reject", "jump", "goto", "return", "queue", "continue")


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


def _left_is(match: dict[str, Any], kind: str, **fields: str) -> bool:
    left = match.get("left", {})
    body = left.get(kind) if isinstance(left, dict) else None
    return isinstance(body, dict) and all(body.get(key) == value for key, value in fields.items())


def _right_values(match: dict[str, Any]) -> list[Any]:
    right = match.get("right")
    if isinstance(right, dict) and "set" in right:
        return list(right["set"])
    return right if isinstance(right, list) else [right]


def _load_table(
    nft: str,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    try:
        raw = subprocess.run(  # noqa: S603 (caminho do nft vem do próprio operador)
            [nft, "-j", "list", "table", FAMILY, TABLE], capture_output=True, text=True, check=True, timeout=20
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise CheckError(
            f"a tabela {FAMILY} {TABLE} não existe ou o nft falhou; o bot não sobe sem ela ({type(error).__name__})"
        ) from error
    rules: dict[str, list[dict[str, Any]]] = {}
    chains: dict[str, dict[str, Any]] = {}
    sets: dict[str, dict[str, Any]] = {}
    for item in json.loads(raw)["nftables"]:
        kind = _expr_key(item)
        body = item[kind]
        if kind == "chain":
            chains[body["name"]] = body
        elif kind == "set":
            sets[body["name"]] = body
        elif kind == "rule":
            rules.setdefault(body["chain"], []).append(body)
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


def _check_output(rules: dict[str, list[dict[str, Any]]], chains: dict[str, dict[str, Any]], uid: int) -> None:
    chain = chains.get("output")
    if not chain or chain.get("hook") != "output" or chain.get("policy") != "accept":
        raise CheckError("a cadeia output não está no hook output com policy accept")
    own = rules.get("output", [])
    if len(own) != 1:
        raise CheckError(f"a cadeia output deve ter UMA regra (despacho por uid), tem {len(own)}")
    matches = _matches(own[0])
    skuid_ok = (
        len(matches) == 1
        and _left_is(matches[0], "meta", key="skuid")
        and matches[0].get("op") == "=="
        and matches[0].get("right") == uid
    )
    if not (skuid_ok and _jump_target(own[0]) == "bot_out" and _verdict(own[0]) == "jump"):
        raise CheckError(f"a regra de output não é `meta skuid == {uid}` com jump para bot_out")


def _check_deny_chains(rules: dict[str, list[dict[str, Any]]], chains: dict[str, dict[str, Any]]) -> None:
    for name in DENY_CHAINS:
        if name not in chains:
            raise CheckError(f"falta a cadeia {name}")
    enforce = rules.get("deny_enforce", [])
    if not enforce or any(_verdict(rule) not in ("reject", "drop") for rule in enforce):
        raise CheckError("deny_enforce deve ter só vereditos que recusam (reject ou drop)")
    if _verdict(enforce[-1]) not in ("reject", "drop") or len(_matches(enforce[-1])) != 0:
        raise CheckError("a última regra de deny_enforce deve recusar sem condição")
    observe = rules.get("deny_observe", [])
    if len(observe) != 1 or _verdict(observe[0]) != "accept":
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
                selector = "local"
            elif matches[0].get("right") == "@deny4" and _left_is(matches[0], "payload", protocol="ip", field="daddr"):
                selector = "@deny4"
            elif matches[0].get("right") == "@deny6" and _left_is(matches[0], "payload", protocol="ip6", field="daddr"):
                selector = "@deny6"
            else:
                raise CheckError(
                    "jump de negação com seletor desconhecido (o seletor tem de olhar o endereço de DESTINO, daddr)"
                )
            if selector in denial_targets:
                raise CheckError(f"negação {selector} repetida em bot_out")
            denial_targets[selector] = str(target)
            first_denial = index if first_denial is None else first_denial
        elif verdict is None:
            if not any(_expr_key(expr) == "log" for expr in rule.get("expr", [])):
                raise CheckError("regra sem veredito e sem log em bot_out")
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


def _require_root_owned(path: str) -> None:
    """O arquivo e o diretório dele têm de ser do root e sem escrita para grupo e outros: quem edita o env decide o que o check aprova."""
    for target, label in ((path, "o arquivo"), (os.path.dirname(os.path.abspath(path)), "o diretório do arquivo")):
        info = os.stat(target)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise CheckError(f"{label} do --env precisa ser do root e sem escrita para grupo e outros")


def _read_env_ports(path: str) -> tuple[int, int, int]:
    """(porta web, porta do Lavalink, RADIO_RELAY_PORT) como o BOT as resolve; só PORT, SERVER_PORT e RADIO_RELAY_PORT são lidas.

    Igual ao bot (`config_loader.resolve_port`): a web é PORT, senão SERVER_PORT (Pterodactyl), senão 6000; o Lavalink local usa SERVER_PORT, senão 8090.
    Nada além dessas chaves é guardado nem impresso.
    """
    _require_root_owned(path)
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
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


def _record_failures(path: str, *, failed: bool) -> int:
    """Falhas CONSECUTIVAS do vigia, no arquivo de estado (no diretório de runtime da unit, gravado de forma atômica); sucesso zera. Erro de E/S conta como falha."""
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
    except OSError:
        return 1 if failed else 0
    return count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--enforce", action="store_true", help="o modo observação também reprova")
    parser.add_argument("--uid", type=int, default=10001, help="uid do bot (padrão 10001)")
    parser.add_argument(
        "--env", help="arquivo de env/credencial do bot (só PORT, SERVER_PORT e RADIO_RELAY_PORT são lidas)"
    )
    parser.add_argument("--resolv", default="/etc/resolv.conf", help="resolv.conf a conferir")
    parser.add_argument("--state", help="arquivo de estado (vigia): conta falhas consecutivas entre execuções")
    parser.add_argument(
        "--failures-to-fail",
        type=int,
        default=1,
        help="com --state: só sai com 1 depois de N falhas CONSECUTIVAS (padrão 1)",
    )
    parser.add_argument("--nft", default="nft", help="caminho do nft")
    args = parser.parse_args(argv)
    try:
        rules, chains, sets = _load_table(args.nft)
        _check_output(rules, chains, args.uid)
        _check_deny_chains(rules, chains)
        _check_cover(sets, "deny4", REQUIRED_DENY4)
        _check_cover(sets, "deny6", REQUIRED_DENY6)
        target, ports = _check_bot_out(rules, sets)
        if args.env:
            _check_env(args.env, ports)
        mode = "recusa" if target == "deny_enforce" else "OBSERVAÇÃO (só conta e registra)"
        if target != "deny_enforce" and args.enforce:
            raise CheckError("MODO OBSERVAÇÃO (deny_observe) ativo, e o início exige o modo que recusa")
    except (CheckError, json.JSONDecodeError, KeyError, TypeError, OSError) as error:
        sys.stderr.write(f"filtro de saída: {error}\n")
        if not args.state:
            return 1
        count = _record_failures(args.state, failed=True)
        if count < args.failures_to_fail:
            sys.stderr.write(
                f"filtro de saída: falha {count} de {args.failures_to_fail}; aguardando a confirmação antes de agir\n"
            )
            return 0
        return 1
    if args.state:
        _record_failures(args.state, failed=False)
    _warn_resolv(args.resolv)
    sys.stdout.write(f"filtro de saída ativo ({mode})\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
