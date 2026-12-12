"""Confere, na subida em container, se as interfaces de rede do bot são as que o filtro de saída do host reconhece.

Vale para quem ativou o filtro do modo compose (``deploy/egress-filter/COMPOSE.md``): o host publica a *trava*, um arquivo com os MACs
aprovados, e o compose a monta em ``LOCK_PATH``. Sem a trava montada nada acontece (o filtro é opcional). Com ela, uma trava ilegível ou uma
interface ativa fora da lista encerra o processo antes de qualquer rede: rodar sem o filtro por engano seria silencioso.

Roda no começo do ``main``; só stdlib.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

LOCK_PATH = Path("/run/empiremuse-egress/trava.json")  # o mesmo caminho de deploy/egress-filter/check-egress-compose.py
NET_DIR = Path("/sys/class/net")
LOCK_VERSION = 1
MAX_LOCK_BYTES = 64 * 1024
EXIT_CONFIG = 78  # EX_CONFIG: configuração errada; não é o 75 que o atualizador usa para pedir o reinício

IFF_UP = 0x1
IFF_LOOPBACK = 0x8
_MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}")


class EgressLockError(Exception):
    """A trava está montada e o container não confere com ela."""


def read_approved_macs(path: Path) -> frozenset[str]:
    """Os MACs aprovados pelo host; qualquer coisa fora do formato levanta ``EgressLockError``."""
    try:
        if not path.is_file():
            raise EgressLockError("a trava montada não é um arquivo (use a forma longa do volume, como no compose)")
        with path.open("rb") as handle:
            data = json.loads(handle.read(MAX_LOCK_BYTES))
    except (OSError, ValueError) as e:
        raise EgressLockError(f"não foi possível ler a trava ({type(e).__name__})") from None
    macs = data.get("macs") if isinstance(data, dict) and data.get("version") == LOCK_VERSION else None
    if not isinstance(macs, list) or not macs or not all(isinstance(mac, str) and _MAC.fullmatch(mac) for mac in macs):
        raise EgressLockError("a trava não tem o formato esperado")
    return frozenset(macs)


def active_interfaces(net_dir: Path) -> dict[str, str]:
    """``{interface: MAC}`` das interfaces LIGADAS, menos o loopback.

    As desligadas ficam de fora: em alguns hosts todo container mostra túneis inativos do kernel (``tunl0``, ``sit0``), e o bot não tem a
    capability para ligar uma interface.
    """
    found: dict[str, str] = {}
    try:
        for entry in sorted(net_dir.iterdir()):
            if not entry.is_dir():  # ex.: o arquivo bonding_masters
                continue
            flags = int((entry / "flags").read_text(encoding="ascii").strip(), 16)
            if flags & IFF_UP and not flags & IFF_LOOPBACK:
                found[entry.name] = (entry / "address").read_text(encoding="ascii").strip().lower()
    except (OSError, ValueError) as e:
        raise EgressLockError(f"não foi possível ler as interfaces de rede ({type(e).__name__})") from None
    return found


def check(lock_path: Path, net_dir: Path) -> bool:
    """``False`` sem a trava montada; ``True`` se tudo confere; senão levanta ``EgressLockError``."""
    try:
        lock_path.lstat()  # e não exists(), que devolve False também para um erro de permissão
    except FileNotFoundError:
        return False
    except OSError as e:
        raise EgressLockError(f"não foi possível ler a trava ({type(e).__name__})") from None
    approved = read_approved_macs(lock_path)
    interfaces = active_interfaces(net_dir)
    if not interfaces:
        raise EgressLockError("nenhuma interface de rede ativa para conferir")
    unknown = [name for name, mac in interfaces.items() if mac not in approved]
    if unknown:
        raise EgressLockError(
            f"interface fora do filtro: {', '.join(unknown)}. Confira o mac_address de cada rede do bot no compose e em bot_macs"
        )
    return True


def enforce(lock_path: Path = LOCK_PATH, net_dir: Path = NET_DIR) -> None:
    """Encerra o processo com ``EXIT_CONFIG`` se a trava está montada e o container não confere com ela."""
    try:
        check(lock_path, net_dir)
    except EgressLockError as e:
        sys.stderr.write(f"[boot] filtro de saída: {e}. O bot não sobe sem ele (deploy/egress-filter/COMPOSE.md).\n")
        sys.exit(EXIT_CONFIG)
