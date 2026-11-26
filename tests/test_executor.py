"""Executor do recall@k contra o banco de teste, com um codificador falso.

O falso faz a busca previsível: o vetor é a contagem de 'a', 'b' e 'c' do texto. A pergunta
"aaa" acha o chunk dos "aaaa"; a pergunta "ccc" acha o dos "cccc", e não o dos "bbbb".
"""

import csv
import hashlib
import io
import json
import math
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import psycopg
import pytest

from inciso.avaliacao_validacao import COLUNAS as COLUNAS_PERGUNTAS
from inciso.banco import Chunk, Documento, inserir_chunks, inserir_documento, inserir_embeddings
from inciso.corpus import COLUNAS as COLUNAS_CONTROLE
from inciso.embeddings import ModeloEmbedding
from inciso.executor import ExecucaoRecusada, gravar, medir, preparar
from inciso.ingestao import versao_extracao

MODELO = ModeloEmbedding("teste/falso", "query: ", "passage: ")
ESTRATEGIA = "fixo-teste"
DOC = "cvm-resolucao-999-2099"
OUTRO = "bacen-circular-9999-2099"
LINHAS = ["Art. 1º aaaa aaaa.", "Art. 2º bbbb bbbb.", "Art. 3º cccc cccc."]
PDF = b"%PDF-1.7\nfalso"


class Falso:
    limite_tokens = 1000

    def codificar(self, textos: Sequence[str]) -> list[list[float]]:
        vetores = []
        for t in textos:
            v = [t.count("a") + 1e-9, t.count("b"), t.count("c")]
            norma = math.sqrt(sum(x * x for x in v))
            vetores.append([x / norma for x in v])
        return vetores

    def contar_tokens(self, textos: Sequence[str]) -> list[int]:
        return [len(t) for t in textos]


def _pergunta(id_: str, pergunta: str, trecho: str, doc_id: str = DOC) -> dict[str, str]:
    return {
        "id": id_,
        "pergunta": pergunta,
        "doc_id": doc_id,
        "referencia": "art. x",
        "trecho": trecho,
    }


P_ACERTA = _pergunta("p001", "aaa", "aaaa aaaa.")
P_ERRA = _pergunta("p002", "ccc", "bbbb bbbb.")


def _montar(
    pasta: Path,
    conn: psycopg.Connection,
    *perguntas: dict[str, str],
    versao: str | None = None,
    com_embeddings: bool = True,
) -> tuple[Path, Path]:
    """Corpus de um documento em disco e no banco, já chunkado (uma linha por chunk)."""
    corpus = pasta / "corpus"
    corpus.mkdir()
    (corpus / f"{DOC}.pdf").write_bytes(PDF)
    vazias = "," * (len(COLUNAS_CONTROLE) - 1)
    (corpus / "controle.csv").write_text(
        ",".join(COLUNAS_CONTROLE) + f"\n{DOC}.pdf{vazias}\n", encoding="utf-8"
    )
    texto = "\n".join(LINHAS)
    inserir_documento(
        conn,
        Documento(
            DOC, "cvm", "resolucao", 999, date(2099, 1, 1), "fundos", "teste",
            "https://exemplo.invalid", hashlib.sha256(PDF).hexdigest(), texto,
            versao or versao_extracao(),
        ),
    )  # fmt: skip
    chunks, inicio = [], 0
    for linha in LINHAS:
        chunks.append(Chunk(DOC, ESTRATEGIA, inicio, inicio + len(linha), linha))
        inicio += len(linha) + 1
    ids = inserir_chunks(conn, chunks)
    if com_embeddings:
        vetores = Falso().codificar([MODELO.prefixo_trecho + c.texto for c in chunks])
        inserir_embeddings(conn, MODELO.repositorio, list(zip(ids, vetores, strict=True)))

    saida = io.StringIO()
    escritor = csv.DictWriter(saida, fieldnames=COLUNAS_PERGUNTAS, lineterminator="\n")
    escritor.writeheader()
    escritor.writerows(perguntas)
    arquivo = pasta / "perguntas.csv"
    arquivo.write_text(saida.getvalue(), encoding="utf-8")
    return arquivo, corpus


def _preparar(conn: psycopg.Connection, arquivo: Path, corpus: Path):
    return preparar(conn, MODELO, ESTRATEGIA, arquivo, corpus)


# --- medição ----------------------------------------------------------------------------------


def test_mede_acerto_e_erro(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA, P_ERRA)
    resultado = medir(conn, _preparar(conn, arquivo, corpus), MODELO, Falso(), ESTRATEGIA, k=1)

    # p001 acerta (1,0), p002 erra (0,0): média 0,5
    assert resultado["recall_at_k"] == 0.5
    # top-1 de cada pergunta: um chunk de 18 caracteres
    assert resultado["media_caracteres_top_k"] == 18
    acerto, erro = (p["trechos"][0] for p in resultado["perguntas"])
    # o trecho "aaaa aaaa." é [8, 18) e o chunk 1 é [0, 18): cobertura total, 1ª posição
    assert acerto == {
        "doc_id": DOC, "referencia": "art. x", "inicio": 8, "fim": 18,
        "cobertura": 1.0, "acertou": True, "primeira_posicao": 1,
    }  # fmt: skip
    # o top-1 de "ccc" é o chunk 3; o trecho está no chunk 2: não veio
    assert (erro["cobertura"], erro["acertou"], erro["primeira_posicao"]) == (0.0, False, None)
    assert resultado["perguntas"][1]["top_k"] == [{"doc_id": DOC, "inicio": 38, "fim": 56}]


def test_trecho_que_vem_tarde_no_ranking(conn: psycopg.Connection, tmp_path: Path) -> None:
    # "ccc": chunk 3 primeiro; chunks 1 e 2 empatam (ortogonais) e o desempate é pelo id
    arquivo, corpus = _montar(tmp_path, conn, P_ERRA)
    resultado = medir(conn, _preparar(conn, arquivo, corpus), MODELO, Falso(), ESTRATEGIA, k=3)
    [trecho] = resultado["perguntas"][0]["trechos"]
    assert (trecho["acertou"], trecho["primeira_posicao"]) == (True, 3)


def test_pergunta_com_dois_trechos_vale_a_fracao(conn: psycopg.Connection, tmp_path: Path) -> None:
    segundo = P_ACERTA | {"trecho": "bbbb bbbb."}
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA, segundo)
    preparacao = _preparar(conn, arquivo, corpus)
    [pergunta] = preparacao.perguntas
    assert len(pergunta.gabarito) == 2
    resultado = medir(conn, preparacao, MODELO, Falso(), ESTRATEGIA, k=1)
    # 1 de 2 trechos coberto no top-1
    assert resultado["recall_at_k"] == 0.5
    assert resultado["conjunto"]["perguntas"] == 1
    assert resultado["conjunto"]["trechos"] == 2


def test_registra_o_indice_e_o_gabarito(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA)
    resultado = medir(conn, _preparar(conn, arquivo, corpus), MODELO, Falso(), ESTRATEGIA)
    assert resultado["corpus"] == {
        "controle_sha256": hashlib.sha256((corpus / "controle.csv").read_bytes()).hexdigest(),
        "documentos": 1,
        "chunks": 3,
    }
    assert resultado["conjunto"]["sha256"] == hashlib.sha256(arquivo.read_bytes()).hexdigest()
    assert (resultado["estrategia"], resultado["modelo"], resultado["k"]) == (
        ESTRATEGIA,
        MODELO.repositorio,
        5,
    )
    assert resultado["limiar_cobertura"] == 0.5
    assert resultado["versao_extracao"] == versao_extracao()


# --- guardas: recusar em vez de medir errado -------------------------------------------------


def test_recusa_versao_de_extracao_divergente(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA, versao="pypdf-0.0.0/norm-1")
    with pytest.raises(ExecucaoRecusada, match=r"outra versão .*poe ingerir"):
        _preparar(conn, arquivo, corpus)


def test_recusa_pdf_trocado_depois_da_ingestao(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA)
    (corpus / f"{DOC}.pdf").write_bytes(PDF + b"v2")
    with pytest.raises(ExecucaoRecusada, match=f"PDF diferente do ingerido: {DOC}"):
        _preparar(conn, arquivo, corpus)


def test_recusa_documento_do_controle_fora_do_banco(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA)
    (corpus / f"{OUTRO}.pdf").write_bytes(PDF)
    with (corpus / "controle.csv").open("a", encoding="utf-8") as f:
        f.write(f"{OUTRO}.pdf" + "," * (len(COLUNAS_CONTROLE) - 1) + "\n")
    with pytest.raises(ExecucaoRecusada, match=f"no controle.csv e fora do banco: {OUTRO}"):
        _preparar(conn, arquivo, corpus)


def test_recusa_documento_sem_chunks(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA)
    with pytest.raises(ExecucaoRecusada, match=f"sem chunks outra-estrategia: {DOC}"):
        preparar(conn, MODELO, "outra-estrategia", arquivo, corpus)


def test_recusa_chunk_sem_embedding(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA, com_embeddings=False)
    with pytest.raises(ExecucaoRecusada, match="3 de 3 chunks fixo-teste sem embedding"):
        _preparar(conn, arquivo, corpus)


@pytest.mark.parametrize(
    ("trecho", "problema"),
    [("dddd", "não foi encontrado"), ("Art.", "aparece 3 vezes")],
)
def test_recusa_trecho_que_nao_casa_uma_vez_no_banco(
    conn: psycopg.Connection, tmp_path: Path, trecho: str, problema: str
) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA | {"trecho": trecho})
    with pytest.raises(ExecucaoRecusada, match=problema):
        _preparar(conn, arquivo, corpus)


def test_recusa_conjunto_vazio(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn)
    with pytest.raises(ExecucaoRecusada, match="nenhuma pergunta"):
        _preparar(conn, arquivo, corpus)


def test_aviso_de_vocabulario_passa_adiante(conn: psycopg.Connection, tmp_path: Path) -> None:
    arquivo, corpus = _montar(tmp_path, conn, P_ACERTA | {"pergunta": "aaaa?"})
    [aviso] = _preparar(conn, arquivo, corpus).avisos
    assert "100% das palavras da pergunta" in aviso


# --- arquivo de resultado ---------------------------------------------------------------------


def test_grava_o_resultado_com_commit_e_estado_da_arvore(tmp_path: Path) -> None:
    resultado = {"estrategia": "fixo-800-100", "modelo": "intfloat/multilingual-e5-base"}
    caminho = gravar(resultado, tmp_path / "results", "a" * 40, arvore_limpa=False)
    assert caminho.name.endswith("-fixo-800-100-multilingual-e5-base-aaaaaaa-sujo.json")
    registro = json.loads(caminho.read_text(encoding="utf-8"))
    assert (registro["commit"], registro["arvore_limpa"]) == ("a" * 40, False)
    assert registro["modelo"] == "intfloat/multilingual-e5-base"

    limpo = gravar(resultado, tmp_path / "results", "b" * 40, arvore_limpa=True)
    assert limpo.name.endswith("-bbbbbbb.json")
