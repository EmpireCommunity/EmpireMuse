#!/usr/bin/env python3
"""Falha se um repositório de CAs confiar em alguma raiz que o certifi travado não tem.

Roda no build da imagem (Dockerfile) para o ca-certificates do Debian e para o cacerts da JRE: o certifi do lock é a referência de
confiança do projeto (Mozilla, com as remoções que ele faz), e qualquer raiz a mais num dos repositórios é uma confiança que ninguém
revisou. Compara impressões digitais SHA-256 do DER, não nomes. Só biblioteca padrão.

    python3 -I check_ca_trust.py --reference REF.pem --store debian=/etc/ssl/certs/ca-certificates.crt --store jre=-
    python3 -I check_ca_trust.py --reference REF.pem --store-dir capath=/etc/ssl/certs --skip ca-certificates.crt
    python3 -I check_ca_trust.py --reference REF.pem --prune-conf /etc/ca-certificates.conf --certs-dir /usr/share/ca-certificates

``--prune-conf`` desativa (prefixo ``!``) no ``ca-certificates.conf`` do Debian toda raiz que a referência não tem; depois rode
``update-ca-certificates --fresh`` e a conferência (que falha fechado se sobrar alguma). ``--store-dir`` confere cada arquivo e link
de um diretório (o CApath que o OpenSSL carrega), exceto os de ``--skip``. ``-`` lê o PEM da entrada padrão (ex.: a saída de
``keytool -list -cacerts -storepass changeit -rfc``, que traz ``Alias name:`` antes de cada certificado; o alias sai no erro).

Leitura estrita: qualquer rótulo PEM que não seja CERTIFICATE (TRUSTED CERTIFICATE, X509 CRL...), blocos BEGIN/END desencontrados ou base64
inválido saem com 2, porque o OpenSSL aceitaria blocos que esta conferência não veria.
Saída: raízes a mais -> 1, listando as impressões digitais (e o alias, quando há); leitura inválida, repositório ou referência vazio -> 2.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

_MARKER = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----")
_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", re.DOTALL)
_ALIAS = re.compile(r"^Alias name: (.+)$", re.MULTILINE)
ALIAS_MAX = 80


class PemError(ValueError):
    """Texto PEM que a conferência não consegue ler com certeza (rótulo estranho, bloco desencontrado, base64 inválido)."""


def parse_pem(text: str) -> list[tuple[str, str]]:
    """``(impressão digital SHA-256 em hex maiúsculo, alias ou "")`` de cada certificado do texto, na ordem; ``PemError`` se for ambíguo."""
    labels = _MARKER.findall(text)
    unexpected = sorted({label for label in labels if label != "CERTIFICATE"})
    if unexpected:
        raise PemError(f"rótulo PEM inesperado: {', '.join(unexpected)}")
    blocks = list(_BLOCK.finditer(text))
    if len(blocks) != len(labels):
        raise PemError(f"{len(labels)} BEGIN CERTIFICATE e {len(blocks)} blocos completos")
    found: list[tuple[str, str]] = []
    previous_end = 0
    for block in blocks:
        try:
            der = base64.b64decode("".join(block.group(1).split()), validate=True)
        except binascii.Error as error:
            raise PemError("base64 inválido num certificado") from error
        if not der:
            raise PemError("certificado vazio")
        aliases = _ALIAS.findall(text[previous_end : block.start()])
        found.append((hashlib.sha256(der).hexdigest().upper(), aliases[-1].strip()[:ALIAS_MAX] if aliases else ""))
        previous_end = block.end()
    return found


def fingerprints(pem_text: str) -> frozenset[str]:
    """As impressões digitais SHA-256 (hex maiúsculo) de todos os certificados de um texto PEM."""
    return frozenset(digest for digest, _ in parse_pem(pem_text))


def extra_roots_described(store_pem: str, reference_pem: str) -> list[tuple[str, str]]:
    """``(impressão digital, alias)`` das raízes do repositório que a referência não tem, ordenadas pela impressão digital."""
    reference = fingerprints(reference_pem)
    return sorted({(digest, alias) for digest, alias in parse_pem(store_pem) if digest not in reference})


def extra_roots(store_pem: str, reference_pem: str) -> list[str]:
    """As raízes do repositório que a referência não tem, ordenadas (vazio = o repositório é subconjunto da referência)."""
    return sorted({digest for digest, _ in extra_roots_described(store_pem, reference_pem)})


def prune_conf(conf_text: str, certs_dir: Path, reference_pem: str) -> tuple[str, list[str]]:
    """O ``ca-certificates.conf`` com ``!`` nas entradas cujo certificado a referência não tem, e os nomes desativados.

    Entrada sem arquivo em ``certs_dir`` ou sem certificado legível também é desativada (não dá para provar que está na referência).
    """
    reference = fingerprints(reference_pem)
    lines: list[str] = []
    disabled: list[str] = []
    for line in conf_text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith(("#", "!")):
            lines.append(line)
            continue
        cert = certs_dir / entry
        try:
            found = fingerprints(cert.read_text(encoding="ascii", errors="replace")) if cert.is_file() else frozenset()
        except PemError:
            found = frozenset()
        if found and found <= reference:
            lines.append(line)
        else:
            lines.append(f"!{entry}")
            disabled.append(entry)
    return "\n".join(lines) + "\n", disabled


def _read(source: str) -> str:
    return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="ascii", errors="replace")


def _directory_extras(directory: Path, skip: set[str], reference_pem: str) -> tuple[int, list[tuple[str, str, str]]]:
    """``(arquivos com certificado, [(arquivo, impressão digital, alias)])`` do diretório; arquivo sem nenhum BEGIN é ignorado."""
    checked = 0
    extras: list[tuple[str, str, str]] = []
    for entry in sorted(os.scandir(directory), key=lambda item: item.name):
        if entry.name in skip or entry.is_dir():
            continue
        try:
            text = Path(entry.path).read_text(encoding="ascii", errors="replace")
        except FileNotFoundError:
            continue  # link quebrado ou arquivo que sumiu: o OpenSSL também não carrega nada dele
        except OSError as error:  # permissão, I/O, laço de links...: não dá para provar o conteúdo, então falha fechado
            raise PemError(f"{entry.name}: não foi possível ler ({type(error).__name__})") from error
        if "-----BEGIN " not in text:
            continue
        checked += 1
        try:
            extras.extend((entry.name, digest, alias) for digest, alias in extra_roots_described(text, reference_pem))
        except PemError as error:
            raise PemError(f"{entry.name}: {error}") from error
    return checked, extras


def _report(name: str, extras: Sequence[tuple[str, ...]]) -> None:
    sys.stderr.write(f"{name}: {len(extras)} raiz(es) confiada(s) que o certifi não tem (SHA-256):\n")
    for parts in extras:
        sys.stderr.write("  " + "  ".join(part for part in parts if part) + "\n")


def _check_stores(args: argparse.Namespace, reference_pem: str) -> int:
    failed = False
    for spec in args.store:
        name, _, source = spec.partition("=")
        store_pem = _read(source)
        total = len(fingerprints(store_pem))
        if not total:
            sys.stderr.write(f"{name}: nenhum certificado lido de {source!r}; a listagem não é confiável.\n")
            return 2
        extras = extra_roots_described(store_pem, reference_pem)
        if extras:
            failed = True
            _report(name, extras)
        else:
            sys.stdout.write(f"{name}: {total} raízes, todas no certifi.\n")
    for spec in args.store_dir:
        name, _, source = spec.partition("=")
        checked, dir_extras = _directory_extras(Path(source), set(args.skip), reference_pem)
        if dir_extras:
            failed = True
            _report(name, dir_extras)
        else:
            sys.stdout.write(f"{name}: {checked} arquivo(s) com certificado, todos no certifi.\n")
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--reference", required=True, help="bundle PEM de referência (o cacert.pem do certifi)")
    parser.add_argument("--store", action="append", default=[], metavar="NOME=ARQUIVO", help="repositório a conferir")
    parser.add_argument("--store-dir", action="append", default=[], metavar="NOME=DIR", help="diretório a conferir")
    parser.add_argument("--skip", action="append", default=[], metavar="ARQUIVO", help="nome a pular em --store-dir")
    parser.add_argument("--prune-conf", metavar="CONF", help="ca-certificates.conf a podar (precisa de --certs-dir)")
    parser.add_argument("--certs-dir", metavar="DIR", help="diretório dos .crt do Debian (/usr/share/ca-certificates)")
    args = parser.parse_args(argv)
    if bool(args.prune_conf) != bool(args.certs_dir) or not (args.store or args.store_dir or args.prune_conf):
        parser.error("use --store, --store-dir e/ou o par --prune-conf com --certs-dir")

    try:
        reference_pem = _read(args.reference)
        if not fingerprints(reference_pem):
            sys.stderr.write("Referência sem nenhum certificado: nada a comparar.\n")
            return 2
        if args.prune_conf:
            conf = Path(args.prune_conf)
            new_conf, disabled = prune_conf(conf.read_text(encoding="utf-8"), Path(args.certs_dir), reference_pem)
            conf.write_text(new_conf, encoding="utf-8")
            sys.stdout.write(f"{conf}: {len(disabled)} raiz(es) fora do certifi desativada(s).\n")
        return _check_stores(args, reference_pem)
    except PemError as error:
        sys.stderr.write(f"Leitura PEM recusada: {error}\n")
        return 2
    except OSError as error:  # arquivo inexistente ou ilegível (referência, repositório, conf): não é "raiz a mais", é falha de leitura
        sys.stderr.write(f"Falha de leitura de {error.filename or '?'}: {type(error).__name__}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
