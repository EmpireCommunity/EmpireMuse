#!/usr/bin/env python3
"""Falha se um repositório de CAs confiar em alguma raiz que o certifi travado não tem.

Roda no build da imagem (Dockerfile) para o ca-certificates do Debian e para o cacerts da JRE: o certifi do lock é a referência de
confiança do projeto (Mozilla, com as remoções que ele faz), e qualquer raiz a mais num dos repositórios é uma confiança que ninguém
revisou. Compara impressões digitais SHA-256 do DER, não nomes. Só biblioteca padrão.

    python check_ca_trust.py --reference REF.pem --store debian=/etc/ssl/certs/ca-certificates.crt --store jre=-
    python check_ca_trust.py --reference REF.pem --prune-conf /etc/ca-certificates.conf --certs-dir /usr/share/ca-certificates

``--prune-conf`` desativa (prefixo ``!``) no ``ca-certificates.conf`` do Debian toda raiz que a referência não tem; depois rode
``update-ca-certificates --fresh`` e a conferência ``--store`` (que falha fechado se sobrar alguma).

``-`` lê o PEM da entrada padrão (ex.: ``keytool -list -cacerts -storepass changeit -rfc | ... --store jre=-``).
Saída: raízes a mais -> 1, listando as impressões digitais; repositório ou referência vazio -> 2 (falha fechado).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import re
import sys
from collections.abc import Sequence
from pathlib import Path

_PEM_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----([A-Za-z0-9+/=\s]+?)-----END CERTIFICATE-----")


def fingerprints(pem_text: str) -> frozenset[str]:
    """As impressões digitais SHA-256 (hex maiúsculo) de todos os certificados de um texto PEM."""
    return frozenset(
        hashlib.sha256(base64.b64decode("".join(match.split()))).hexdigest().upper()
        for match in _PEM_BLOCK.findall(pem_text)
    )


def extra_roots(store_pem: str, reference_pem: str) -> list[str]:
    """As raízes do repositório que a referência não tem, ordenadas (vazio = o repositório é subconjunto da referência)."""
    return sorted(fingerprints(store_pem) - fingerprints(reference_pem))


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
        found = fingerprints(cert.read_text(encoding="ascii", errors="replace")) if cert.is_file() else frozenset()
        if found and found <= reference:
            lines.append(line)
        else:
            lines.append(f"!{entry}")
            disabled.append(entry)
    return "\n".join(lines) + "\n", disabled


def _read(source: str) -> str:
    return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="ascii", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--reference", required=True, help="bundle PEM de referência (o cacert.pem do certifi)")
    parser.add_argument("--store", action="append", default=[], metavar="NOME=ARQUIVO", help="repositório a conferir")
    parser.add_argument("--prune-conf", metavar="CONF", help="ca-certificates.conf a podar (precisa de --certs-dir)")
    parser.add_argument("--certs-dir", metavar="DIR", help="diretório dos .crt do Debian (/usr/share/ca-certificates)")
    args = parser.parse_args(argv)
    if bool(args.prune_conf) != bool(args.certs_dir) or not (args.store or args.prune_conf):
        parser.error("use --store e/ou o par --prune-conf com --certs-dir")

    reference_pem = _read(args.reference)
    if not fingerprints(reference_pem):
        sys.stderr.write("Referência sem nenhum certificado: nada a comparar." + "\n")
        return 2
    if args.prune_conf:
        conf = Path(args.prune_conf)
        new_conf, disabled = prune_conf(conf.read_text(encoding="utf-8"), Path(args.certs_dir), reference_pem)
        conf.write_text(new_conf, encoding="utf-8")
        sys.stdout.write(f"{conf}: {len(disabled)} raiz(es) fora do certifi desativada(s)." + "\n")
    failed = False
    for spec in args.store:
        name, _, source = spec.partition("=")
        store_pem = _read(source)
        total = len(fingerprints(store_pem))
        if not total:
            sys.stderr.write(f"{name}: nenhum certificado lido de {source!r}; a listagem não é confiável." + "\n")
            return 2
        extras = extra_roots(store_pem, reference_pem)
        if extras:
            failed = True
            sys.stderr.write(f"{name}: {len(extras)} raiz(es) confiada(s) que o certifi não tem (SHA-256):" + "\n")
            for digest in extras:
                sys.stderr.write(f"  {digest}" + "\n")
        else:
            sys.stdout.write(f"{name}: {total} raízes, todas no certifi." + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
