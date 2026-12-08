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


# ----- leitura estrita, main() e o diretório (CApath) -----


def _store(tmp_path: Path, text: str, name: str = "store.pem") -> Path:
    arquivo = tmp_path / name
    arquivo.write_text(text)
    return arquivo


def _run(*args: str) -> int:
    return check.main(["--reference", certifi.where(), *args])


@pytest.mark.parametrize(
    "texto",
    [
        BLOCKS[1].replace("CERTIFICATE", "TRUSTED CERTIFICATE"),  # o OpenSSL aceita; esta conferência não o veria
        BLOCKS[1] + "\n-----BEGIN X509 CRL-----\nAAAA\n-----END X509 CRL-----\n",
        BLOCKS[1] + "\n-----BEGIN CERTIFICATE-----\nAAAA\n",  # BEGIN sem END
        BLOCKS[1].replace("\n", "\n$", 1),  # base64 inválido
    ],
    ids=["trusted", "crl", "begin-sem-end", "base64-invalido"],
)
def test_leitura_ambigua_sai_com_2(tmp_path: Path, texto: str) -> None:
    assert _run("--store", f"x={_store(tmp_path, texto)}") == 2


def test_main_sai_com_1_com_raiz_a_mais_e_0_sem_ela(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    referencia = _store(tmp_path, "\n".join(BLOCKS[1:]), "ref.pem")
    com_extra = _store(tmp_path, "\n".join(BLOCKS[:3]))
    sem_extra = _store(tmp_path, "\n".join(BLOCKS[1:3]), "ok.pem")

    assert check.main(["--reference", str(referencia), "--store", f"x={com_extra}"]) == 1
    assert sorted(check.fingerprints(BLOCKS[0]))[0] in capsys.readouterr().err
    assert check.main(["--reference", str(referencia), "--store", f"x={sem_extra}"]) == 0


def test_referencia_vazia_sai_com_2(tmp_path: Path) -> None:
    vazia = _store(tmp_path, "", "ref.pem")

    assert check.main(["--reference", str(vazia), "--store", f"x={_store(tmp_path, BLOCKS[1])}"]) == 2


def test_prune_conf_reescreve_o_arquivo(tmp_path: Path) -> None:
    (tmp_path / "mozilla").mkdir()
    (tmp_path / "mozilla" / "dentro.crt").write_text(BLOCKS[1])
    (tmp_path / "mozilla" / "fora.crt").write_text(BLOCKS[0])
    conf = _store(tmp_path, "mozilla/dentro.crt\nmozilla/fora.crt\n", "ca-certificates.conf")
    referencia = _store(tmp_path, "\n".join(BLOCKS[1:]), "ref.pem")

    codigo = check.main(["--reference", str(referencia), "--prune-conf", str(conf), "--certs-dir", str(tmp_path)])

    assert codigo == 0 and conf.read_text().splitlines() == ["mozilla/dentro.crt", "!mozilla/fora.crt"]


def test_diretorio_com_arquivo_extra_sai_com_1_e_so_o_bundle_pulado_passa(tmp_path: Path) -> None:
    referencia = _store(tmp_path, "\n".join(BLOCKS[1:]), "ref.pem")  # certifi sem a primeira raiz
    capath = tmp_path / "certs"
    capath.mkdir()
    (capath / "ca-certificates.crt").write_text(BLOCKS[0])  # o bundle, conferido à parte
    (capath / "legitima.pem").write_text(BLOCKS[1])
    (capath / "LEIAME").write_text("sem certificado")
    argumentos = ["--reference", str(referencia), "--store-dir", f"capath={capath}", "--skip", "ca-certificates.crt"]

    assert check.main(argumentos) == 0
    (capath / "extra.0").write_text(BLOCKS[0])  # uma raiz fora da referência plantada no diretório
    assert check.main(argumentos) == 1


def test_alias_da_listagem_do_keytool_sai_no_resultado() -> None:
    texto = f"Alias name: raiz-de-teste\nCreation date: x\n{BLOCKS[0]}\n"

    assert check.extra_roots_described(texto, "\n".join(BLOCKS[1:])) == [
        (sorted(check.fingerprints(BLOCKS[0]))[0], "raiz-de-teste")
    ]


def test_arquivo_ilegivel_no_diretorio_falha_fechado_e_link_quebrado_nao(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    referencia = _store(tmp_path, "\n".join(BLOCKS[1:]), "ref.pem")
    capath = tmp_path / "certs"
    capath.mkdir()
    (capath / "legitima.pem").write_text(BLOCKS[1])
    (capath / "quebrado.0").symlink_to(tmp_path / "nao-existe")  # link quebrado: o OpenSSL também ignora
    argumentos = ["--reference", str(referencia), "--store-dir", f"capath={capath}"]

    assert check.main(argumentos) == 0

    original = Path.read_text

    def negado(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "legitima.pem":
            raise PermissionError(13, "negado")
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", negado)
    assert check.main(argumentos) == 2


@pytest.mark.parametrize("quem", ["referencia", "repositorio"])
def test_arquivo_inexistente_sai_com_2_e_nao_com_1(tmp_path: Path, quem: str) -> None:
    inexistente = tmp_path / "nao-existe.pem"
    if quem == "referencia":
        argumentos = ["--reference", str(inexistente), "--store", f"x={_store(tmp_path, BLOCKS[1])}"]
    else:
        argumentos = ["--reference", certifi.where(), "--store", f"x={inexistente}"]

    assert check.main(argumentos) == 2
