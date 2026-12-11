"""Toda chave literal de ``tr(..., count=...)`` no código resolve em ``en-US`` e ``pt-BR``, para qualquer contagem (T-PZ-L2).

O tradutor só procurava ``<chave>_<categoria>``/``<chave>_other``; chaves que existem só sem sufixo apareciam cruas ao usuário e o boot
registrava "Texto sem tradução". A varredura pega a chamada pelo AST (``tr``, ``self.tr``, ``player.tr``…), então um novo uso entra sozinho.
"""

import ast
from pathlib import Path

import pytest

from empiremuse.i18n import get_i18n
from empiremuse.i18n.check import PACKAGE_DIR
from empiremuse.rules import i18n as rules

pytestmark = [pytest.mark.critical, pytest.mark.regression]

COUNTS = (0, 1, 2, 5, 21)


def count_call_sites(package_dir: Path = PACKAGE_DIR) -> dict[str, frozenset[str]]:
    """``{chave: nomes dos outros argumentos}`` de cada ``tr("…", count=…)`` com chave literal e sem ``**kwargs``."""
    found: dict[str, frozenset[str]] = {}
    for path in sorted(package_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            first = node.args[0]
            names = [kw.arg for kw in node.keywords]
            if name != "tr" or "count" not in names or None in names:
                continue
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found[first.value] = found.get(first.value, frozenset()) | frozenset(n for n in names if n != "count")
    return found


SITES = count_call_sites()


def test_the_scan_finds_the_call_sites_of_the_bug():
    assert {"radio.local.n_countries", "radio.station.list.title", "fav.import.log.many"} <= SITES.keys()


@pytest.mark.parametrize("locale", sorted(rules.REQUIRED_LOCALES))
def test_every_count_call_site_resolves(locale):
    misses: list[str] = []
    i18n = get_i18n()
    translator = rules.Translator(
        locale,
        i18n.entries(locale),
        i18n.reference,
        plural=i18n.for_locale(locale)._plural,
        on_missing=lambda _locale, key: misses.append(key),
    )

    unresolved = sorted(
        key
        for key, others in SITES.items()
        for count in COUNTS
        if translator(key, count=count, **dict.fromkeys(others, "x")) == key
    )

    assert unresolved == [] and misses == []
