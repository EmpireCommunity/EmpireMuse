"""``scripts/check_ca_trust.py``: a regra que impede o Debian e a JRE da imagem de confiar em raiz que o certifi não tem."""

import importlib.util
import re
from pathlib import Path

import certifi
import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_ca_trust.py"
spec = importlib.util.spec_from_file_location("check_ca_trust", SCRIPT)
assert spec and spec.loader
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

CERTIFI_PEM = Path(certifi.where()).read_text(encoding="ascii")
BLOCKS = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", CERTIFI_PEM, flags=re.S)


def test_raiz_que_a_referencia_nao_tem_e_apontada_e_o_subconjunto_passa() -> None:
    referencia = "\n".join(BLOCKS[1:])  # certifi sem a primeira raiz

    assert check.extra_roots("\n".join(BLOCKS), referencia) == sorted(check.fingerprints(BLOCKS[0]))
    assert check.extra_roots("\n".join(BLOCKS[1:5]), referencia) == []


def test_poda_desativa_so_o_que_a_referencia_nao_tem(tmp_path: Path) -> None:
    (tmp_path / "mozilla").mkdir()
    (tmp_path / "mozilla" / "dentro.crt").write_text(BLOCKS[1])
    (tmp_path / "mozilla" / "fora.crt").write_text(BLOCKS[0])
    conf = "# comentário\nmozilla/dentro.crt\nmozilla/fora.crt\nmozilla/sem_arquivo.crt\n!mozilla/ja_off.crt\n"

    novo, desativadas = check.prune_conf(conf, tmp_path, "\n".join(BLOCKS[1:]))

    assert desativadas == ["mozilla/fora.crt", "mozilla/sem_arquivo.crt"]  # sem arquivo: não dá para provar, desativa
    assert novo.splitlines() == [
        "# comentário",
        "mozilla/dentro.crt",
        "!mozilla/fora.crt",
        "!mozilla/sem_arquivo.crt",
        "!mozilla/ja_off.crt",
    ]


@pytest.mark.parametrize("conteudo", ["", "lixo sem certificado"])
def test_repositorio_vazio_ou_ilegivel_falha_fechado(tmp_path: Path, conteudo: str) -> None:
    store = tmp_path / "store.pem"
    store.write_text(conteudo)

    assert check.main(["--reference", certifi.where(), "--store", f"jre={store}"]) == 2
