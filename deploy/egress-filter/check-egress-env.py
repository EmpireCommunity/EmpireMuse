"""As portas que o bot do modo host VAI usar, para o check-egress-filter.py (`--env` e `--runtime-dir`) comparar com as do filtro.

O bot junta três fontes, e a última vence (`config_loader.load_config`): o ambiente do processo (o arquivo do `--env`), o `config.json` e o `.env` do
diretório de execução. Olhar só a primeira aprovaria um filtro que não corresponde ao bot em execução.

- web = PORT (das três fontes), senão PORT do ambiente, senão SERVER_PORT do ambiente, senão 6000;
- Lavalink = SERVER_PORT do ambiente, senão 8090 (nos dois arquivos do diretório de execução ela não tem efeito);
- relay = RADIO_RELAY_PORT (das três fontes); vazia ou 0 = sem porta fixa.

O bot pode escrever no diretório de execução, então os arquivos dele são lidos sem seguir links, sem bloquear e com limite de tamanho. Só biblioteca
padrão. Tudo que este arquivo não entende com certeza reprova, e nenhuma mensagem mostra um valor.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from typing import Any

WEB = "PORT"
LAVALINK = "SERVER_PORT"
RELAY = "RADIO_RELAY_PORT"
HOME = "EMPIREMUSE_HOME"
PORT_NAMES = (WEB, LAVALINK, RELAY)
DEFAULT_WEB_PORT = 6000
DEFAULT_LAVALINK_PORT = 8090
MIN_RELAY_PORT = 1024
MAX_PORT = 65535
MAX_FILE_BYTES = 64 * 1024
MAX_LINE = 4096

_JSON_ERRORS = (ValueError, RecursionError)
# Caracteres que o python-dotenv trata como espaço ou quebra de modo próprio, e os de controle: num .env legítimo não aparecem.
_ODD_CHARACTERS = frozenset(map(chr, (*range(0x20), 0x7F, 0x85, 0x2028, 0x2029, 0xFEFF))) - {"\t", "\n", "\r"}
_LINE = re.compile(r"\s*(?:export[^\S\n]+)?(?:'([^'\n]+)'|([^=#\s'][^=#\s]*))[^\S\n]*(?:(=[^\S\n]*)(.*)|#.*)?")
_QUOTED = re.compile(r"""(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)")[^\S\n]*(?:#.*)?""")
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class EnvError(Exception):
    """A configuração do bot não pôde ser lida com certeza."""


def parse_port(name: str, value: object) -> int:
    """Só dígitos ASCII, como o bot exige do relay: o ``int`` aceitaria "+8765", "8_765" e dígitos de outros alfabetos."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise EnvError(f"{name} não é um número de porta")
    text = str(value).strip()
    if not (text.isascii() and text.isdigit() and len(text) <= len(str(MAX_PORT)) and int(text) <= MAX_PORT):
        raise EnvError(f"{name} não é um número de porta")
    return int(text)


def _is_empty(value: object) -> bool:
    return value is None or str(value).strip() == ""


def _without_comment(text: str) -> str:
    """O valor sem aspas até o primeiro ``#`` que vem depois de um espaço."""
    mark = text.find("#", 1)
    while mark > 0 and not text[mark - 1].isspace():
        mark = text.find("#", mark + 1)
    return (text[:mark] if mark > 0 else text).rstrip()


def _split_value(name: str, operator: str, rest: str, number: int) -> str:
    """O valor de uma linha ``NOME=resto`` como o python-dotenv o lê, antes de expandir as referências."""
    if len(operator) > 1 and rest.startswith("#"):
        return ""
    if rest[:1] not in ("'", '"'):
        return _without_comment(rest)
    quoted = _QUOTED.fullmatch(rest)
    if quoted is None:
        raise EnvError(f"linha {number}: aspas sem fechar, valor em várias linhas ou texto depois das aspas")
    value = quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
    if name in (*PORT_NAMES, HOME) and "\\" in value:
        raise EnvError(f"linha {number}: {name} com escape (barra invertida)")
    return value


def _expand(name: str, value: str, known: Mapping[str, str | None]) -> str:
    """``${NOME}`` ou ``${NOME:-padrão}`` como o python-dotenv: o padrão só vale se o nome não existe (vazio não conta).

    A referência tem de ser o valor inteiro: uma porta montada por partes não é um caso real.
    """
    if "$" not in value:
        return value
    reference = _REFERENCE.fullmatch(value)
    if reference is None or reference.group(1) not in PORT_NAMES:
        raise EnvError(f"{name} só pode ter um número ou uma referência a {', '.join(PORT_NAMES)}")
    target = reference.group(1)
    return (known[target] if target in known else reference.group(2)) or ""


def parse_dotenv(text: str, environment: Mapping[str, str | None]) -> dict[str, str | None]:
    """As portas e o EMPIREMUSE_HOME de um ``.env``, na ordem do arquivo (o último vale). Chave sem ``=`` vale None."""
    if not _ODD_CHARACTERS.isdisjoint(text):
        raise EnvError("caractere de controle ou marca de ordem de bytes")
    values: dict[str, str | None] = {}
    for number, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), start=1):
        if len(line) > MAX_LINE:
            raise EnvError(f"linha {number}: mais de {MAX_LINE} caracteres")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE.fullmatch(line)
        if match is None:
            raise EnvError(f"linha {number}: fora do formato CHAVE=valor")
        name, operator, rest = match.group(1) or match.group(2), match.group(3), match.group(4)
        # O valor é separado em TODA linha: aspas abertas em qualquer chave fariam o bot juntar as linhas seguintes.
        value = None if operator is None else _split_value(name, operator, rest, number)
        if name in PORT_NAMES:
            values[name] = None if value is None else _expand(name, value, {**environment, **values})
        elif name == HOME:
            values[name] = value
    return values


def _parse_json(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except _JSON_ERRORS:
        raise EnvError("não é um JSON válido") from None
    if not isinstance(data, dict):
        raise EnvError("o JSON não é um objeto")
    return {name: data[name] for name in (*PORT_NAMES, HOME) if name in data}


def read_environment(text: str) -> dict[str, Any]:
    """O arquivo do ``--env``: um objeto JSON (valores literais) ou linhas ``CHAVE=valor``."""
    return _parse_json(text) if text.lstrip().startswith(("{", "[")) else parse_dotenv(text, {})


def _same_path(one: str, other: str) -> bool:
    return os.path.realpath(one) == os.path.realpath(other)


def _runtime_source(spec: str, home: object) -> str:
    """A pasta do host que é o diretório de execução do bot, conferida com o EMPIREMUSE_HOME dele.

    ``spec`` segue o BindPaths= do systemd: ``PASTA`` ou ``PASTA_DO_HOST:PASTA_NA_UNIT``, quando a unit do bot a monta em outro lugar.
    """
    source, _, target = spec.partition(":")
    if not isinstance(home, str) or not os.path.isabs(home):
        raise EnvError(f"o env do bot precisa definir {HOME} com um caminho absoluto, para conferir o --runtime-dir")
    if not os.path.isabs(source) or (target and not os.path.isabs(target)):
        raise EnvError("--runtime-dir pede caminhos absolutos")
    same = os.path.normpath(target) == os.path.normpath(home) if target else _same_path(source, home)
    if not same:
        raise EnvError(f"--runtime-dir não é o {HOME} do bot")
    return os.path.realpath(source)


def _read_runtime_file(directory: int, name: str) -> str | None:
    """O texto do arquivo, ou None se ele não existe. Link, FIFO, arquivo grande demais ou ilegível reprova."""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise EnvError(f"não foi possível abrir ({type(error).__name__}; links não são seguidos)") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise EnvError("não é um arquivo comum")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError as error:
        raise EnvError(f"não foi possível ler ({type(error).__name__})") from None
    finally:
        os.close(descriptor)
    if len(data) > MAX_FILE_BYTES:
        raise EnvError("arquivo grande demais")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise EnvError("não é UTF-8") from None


def _runtime_values(source: str, environment: Mapping[str, Any]) -> dict[str, Any]:
    """As portas do ``config.json`` e, por cima, as do ``.env`` do diretório de execução."""
    try:
        directory = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise EnvError(f"não foi possível abrir o --runtime-dir ({type(error).__name__})") from None
    known = {name: None if value is None else str(value) for name, value in environment.items()}
    values: dict[str, Any] = {}
    try:
        for name, parse in (("config.json", _parse_json), (".env", lambda text: parse_dotenv(text, known))):
            try:
                text = _read_runtime_file(directory, name)
                values.update({} if text is None else parse(text))
            except EnvError as error:
                raise EnvError(f"{name} do diretório de execução: {error}") from None
    finally:
        os.close(directory)
    return values


def resolve_ports(text: str, runtime_dir: str) -> tuple[int, int, int]:
    """(porta web, porta do Lavalink, RADIO_RELAY_PORT ou 0) como o bot as resolve."""
    try:
        environment = read_environment(text)
    except EnvError as error:
        raise EnvError(f"arquivo do --env: {error}") from None
    config = {**environment, **_runtime_values(_runtime_source(runtime_dir, environment.get(HOME)), environment)}

    web = DEFAULT_WEB_PORT
    for name, value in ((WEB, config.get(WEB)), (WEB, environment.get(WEB)), (LAVALINK, environment.get(LAVALINK))):
        if not _is_empty(value):
            web = parse_port(name, value)
            break
    lavalink = DEFAULT_LAVALINK_PORT
    if environment.get(LAVALINK) not in (None, ""):
        lavalink = parse_port(LAVALINK, environment[LAVALINK])
    relay = 0 if _is_empty(config.get(RELAY)) else parse_port(RELAY, config[RELAY])
    if relay and (relay < MIN_RELAY_PORT or relay == web):
        raise EnvError(f"{RELAY} tem de ser de {MIN_RELAY_PORT} a {MAX_PORT} e diferente da porta web")
    return web, lavalink, relay
