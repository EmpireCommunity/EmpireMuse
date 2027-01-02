"""A fila salva do usuário em JSON: esquema, gravação atômica e leitura.

* ``empiremuse/serialization/queue.py``: ``encode_saved_queue`` e ``decode_saved_queue``
  (documento ``{"v": 1, "tracks": [...], "created_at": ISO com offset, "guild_id": int}`` de até 4 MiB e 5 000 faixas);
* ``Music.save_queue`` grava ``local_database/saved_queues_json/users/<id>.json`` (0600, escrita atômica); ``Music.play`` lê o JSON;
* fila ilegível vira ``GenericError`` com "incompatível" e o arquivo FICA;
* o ``.pkl`` do formato antigo não é lido, apagado nem conta como fila salva.
"""

import copy
import importlib
import json
import logging
import pickle
import zlib
from datetime import datetime, timezone
from pathlib import Path

import disnake
import pytest

from empiremuse.utils.music.errors import GenericError
from tests.support.formatos_reais import DONO, INSTANTE, SERVIDOR, faixa_youtube
from tests.support.serializacao_nucleo import SEGREDO
from tests.support.serializacao_nucleo import LENGTH, MISSING, RANGE, TYPE, falha, vazamentos
from tests.support.formato_fila_salva import (
    caminho_da_fila,
    montar_leitura,
    salvar,
    tres_faixas,
)

pytestmark = [pytest.mark.critical, pytest.mark.usefixtures("disk_key")]

UTC = timezone.utc


class _Modulo:
    """Importa sob demanda: sem o módulo cada teste falha no corpo, nunca na coleta."""

    def __init__(self, nome):
        self._nome = nome

    def __getattr__(self, atributo):
        return getattr(importlib.import_module(self._nome), atributo)


queue = _Modulo("empiremuse.serialization.queue")
files = _Modulo("empiremuse.serialization.files")
saved_queue = _Modulo("empiremuse.utils.music.saved_queue")


@pytest.fixture(autouse=True)
def _ambiente(tmp_path, monkeypatch):
    monkeypatch.setenv("EMPIREMUSE_HOME", str(tmp_path))
    monkeypatch.setattr(disnake.utils, "utcnow", lambda: INSTANTE)


def caminho_json(tmp_path, usuario=DONO) -> Path:
    return tmp_path / "local_database" / "saved_queues_json" / "users" / f"{usuario}.json"


def faixas_validas(quantas=3) -> list[dict]:
    resultado = []
    for n in range(quantas):
        faixa = faixa_youtube(n)
        faixa.info["id"] = faixa.id
        resultado.append(copy.deepcopy(faixa.info))
    return resultado


def codificar(faixas=None, criada=INSTANTE, servidor=SERVIDOR) -> bytes:
    return queue.encode_saved_queue(faixas_validas() if faixas is None else faixas, criada, servidor)


def documento(**mudancas) -> bytes:
    """JSON de uma fila com ``mudancas`` aplicadas por cima de um documento válido (para os casos ruins)."""
    base = json.loads(codificar())
    base.update(mudancas)
    return json.dumps(base, ensure_ascii=False).encode()


def lendo(raw: bytes):
    return queue.decode_saved_queue(raw)


# ============================================================================ o esquema


class TestCodificar:
    def test_data_sem_fuso_e_recusada(self):
        assert falha(codificar, criada=datetime(2026, 1, 1)).path == "created_at"

    def test_o_erro_leva_o_caminho_e_nao_o_valor(self):
        faixas = faixas_validas()
        faixas[1]["title"] = SEGREDO.encode()
        erro = falha(codificar, faixas)
        assert erro.path == "tracks[1].title" and erro.code == TYPE and not vazamentos(erro)


class TestDecodificar:
    def test_o_limite_de_5000_faixas(self):
        base = faixas_validas(1)[0]
        assert len(lendo(codificar([copy.deepcopy(base) for _ in range(5000)]))["tracks"]) == 5000
        assert falha(codificar, [copy.deepcopy(base) for _ in range(5001)]).code == LENGTH

    @pytest.mark.parametrize(
        ("campo", "valor", "codigo"),
        [
            ("guild_id", -1, RANGE),
            ("tracks", [], LENGTH),
        ],
    )
    def test_campos_ruins_da_raiz(self, campo, valor, codigo):
        erro = falha(lendo, documento(**{campo: valor}))
        assert erro.path == campo and erro.code == codigo

    def test_faixa_sem_titulo_ou_sem_fonte_e_recusada(self):
        for campo in ("title", "sourceName"):
            bruto = json.loads(codificar())
            del bruto["tracks"][0][campo]
            erro = falha(lendo, json.dumps(bruto).encode())
            assert erro.code == MISSING and erro.path == f"tracks[0].{campo}"

    def test_nada_do_conteudo_vaza_no_erro(self):
        bruto = json.loads(codificar())
        bruto["tracks"][0]["title"] = SEGREDO + "\ud800"
        assert not vazamentos(falha(lendo, json.dumps(bruto).encode()))


# ============================================================================ gravação atômica e privada


def negar(*args, **kwargs):
    raise OSError("negado")


# ============================================================================ Music.save_queue


class TestSalvar:
    @pytest.mark.asyncio
    async def test_menos_de_3_faixas_continua_sem_gravar(self, tmp_path):
        with pytest.raises(GenericError, match="mínimo 3"):
            await salvar(tres_faixas()[1:2], atual=tres_faixas()[0])
        assert not caminho_json(tmp_path).exists()

    @pytest.mark.asyncio
    async def test_fila_que_o_esquema_recusa_vira_erro_claro_e_nao_grava(self, tmp_path, caplog):
        faixas = tres_faixas()
        faixas[1].info["title"] = SEGREDO.encode()
        with caplog.at_level(logging.DEBUG), pytest.raises(GenericError, match="(?i)não foi possível") as erro:
            await salvar(faixas[1:], atual=faixas[0])
        assert SEGREDO not in erro.value.text and not caminho_json(tmp_path).exists()
        assert all(SEGREDO not in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_falha_ao_gravar_deixa_o_json_anterior_e_diz_o_erro(self, tmp_path, monkeypatch):
        faixas = tres_faixas()
        await salvar(faixas[1:], atual=faixas[0])
        antes = caminho_json(tmp_path).read_bytes()
        monkeypatch.setattr(files.os, "replace", negar)
        with pytest.raises(GenericError, match="(?i)não foi possível"):
            await salvar(faixas[1:], atual=faixas[0])
        assert caminho_json(tmp_path).read_bytes() == antes


# ============================================================================ Music.play


def escrever_pkl(tmp_path, usuario=DONO):
    """Um ``.pkl`` do formato antigo: o bot não o abre."""
    alvo = caminho_da_fila(tmp_path, usuario)
    alvo.parent.mkdir(parents=True, exist_ok=True)
    conteudo = {"tracks": faixas_validas(), "created_at": INSTANTE, "guild_id": SERVIDOR}
    alvo.write_bytes(zlib.compress(pickle.dumps(conteudo, protocol=4)))
    return alvo


class TestLer:
    @pytest.mark.asyncio
    async def test_le_o_json(self, tmp_path, monkeypatch):
        faixas = tres_faixas()
        await salvar(faixas[1:], atual=faixas[0])
        lidas = await montar_leitura(monkeypatch, None)()
        assert [f.info["title"] for f in lidas] == [f.info["title"] for f in faixas]

    @pytest.mark.asyncio
    async def test_so_o_pkl_antigo_diz_que_a_fila_nao_existe_e_o_arquivo_fica_intacto(self, tmp_path, monkeypatch):
        pkl = escrever_pkl(tmp_path)
        antes = pkl.read_bytes()

        def nunca(*args, **kwargs):
            raise AssertionError("o arquivo antigo foi aberto")

        monkeypatch.setattr(pickle, "loads", nunca)
        monkeypatch.setattr(pickle, "load", nunca)
        monkeypatch.setattr(pickle, "Unpickler", nunca)
        with pytest.raises(GenericError, match="(?i)excluída"):
            await montar_leitura(monkeypatch, None).rodar()
        assert pkl.read_bytes() == antes and not caminho_json(tmp_path).exists()


# ============================================================================ onde a existência da fila é testada
