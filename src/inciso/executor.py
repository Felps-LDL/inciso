"""Executor do recall@k: eval/perguntas.csv → busca no banco → results/*.json.

Antes de medir, confere que o banco é exatamente o índice que o arquivo de resultado vai
declarar (ADR 0002, adendo). Qualquer divergência recusa a execução em vez de produzir um
número que não corresponde ao corpus, ao gabarito ou à extração registrados.

Uso: uv run poe avaliar
"""

import csv
import hashlib
import json
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from inciso.avaliacao import (
    LIMIAR_PADRAO,
    Avaliacao,
    Trecho,
    acertou,
    caracteres_cobertos,
    localizar_trecho,
    media_caracteres_top_k,
    recall_at_k,
    recall_pergunta,
)
from inciso.avaliacao_validacao import ARQUIVO_PERGUNTAS, PASTA_CORPUS, validar_perguntas
from inciso.banco import buscar, conectar
from inciso.chunking import nome_estrategia
from inciso.embeddings import E5_BASE, Codificador, CodificadorST, ModeloEmbedding, embedar_consulta
from inciso.ingestao import versao_extracao

K = 5
PASTA_RESULTADOS = Path("results")


class ExecucaoRecusada(Exception):
    """O banco, o corpus ou o gabarito não permitem um número confiável."""


@dataclass(frozen=True)
class TrechoGabarito:
    trecho: Trecho
    referencia: str


@dataclass(frozen=True)
class Pergunta:
    id: str
    texto: str
    gabarito: tuple[TrechoGabarito, ...]


@dataclass(frozen=True)
class Preparacao:
    """Tudo o que foi conferido antes de medir; vai inteiro para o arquivo de resultado."""

    perguntas: tuple[Pergunta, ...]
    avisos: tuple[str, ...]
    sha256_perguntas: str
    sha256_controle: str
    documentos: int
    chunks: int


def preparar(
    conn: psycopg.Connection,
    modelo: ModeloEmbedding,
    estrategia: str,
    arquivo_perguntas: Path = ARQUIVO_PERGUNTAS,
    pasta_corpus: Path = PASTA_CORPUS,
) -> Preparacao:
    """Confere banco, corpus e gabarito e converte cada trecho em intervalo no texto do banco."""
    versao = versao_extracao()
    divergentes = _coluna(
        conn,
        "SELECT doc_id FROM documentos WHERE versao_extracao <> %s ORDER BY doc_id",
        (versao,),
    )
    if divergentes:
        raise ExecucaoRecusada(
            f"documentos extraídos com outra versão (a atual é {versao}): "
            f"{', '.join(divergentes)}. Rode uv run poe ingerir, chunkear e embedar"
        )

    _conferir_corpus(conn, pasta_corpus)
    documentos, chunks = _conferir_indice(conn, modelo, estrategia)

    textos = dict(conn.execute("SELECT doc_id, texto FROM documentos").fetchall())
    validacao = validar_perguntas(arquivo_perguntas, pasta_corpus, textos.__getitem__)
    if validacao.erros:
        raise ExecucaoRecusada(
            "eval/perguntas.csv não confere com o texto do banco:\n" + "\n".join(validacao.erros)
        )
    perguntas = _ler_perguntas(arquivo_perguntas, textos)
    if not perguntas:
        raise ExecucaoRecusada(f"nenhuma pergunta em {arquivo_perguntas}")

    return Preparacao(
        perguntas=perguntas,
        avisos=tuple(validacao.avisos),
        sha256_perguntas=_sha256(arquivo_perguntas),
        sha256_controle=_sha256(pasta_corpus / "controle.csv"),
        documentos=documentos,
        chunks=chunks,
    )


def medir(
    conn: psycopg.Connection,
    preparacao: Preparacao,
    modelo: ModeloEmbedding,
    codificador: Codificador,
    estrategia: str,
    k: int = K,
    limiar: float = LIMIAR_PADRAO,
) -> dict[str, Any]:
    """Roda cada pergunta na busca e devolve o resultado completo, pronto para o JSON."""
    avaliacoes: list[Avaliacao] = []
    detalhes: list[dict[str, Any]] = []
    for pergunta in preparacao.perguntas:
        consulta = embedar_consulta(modelo, codificador, pergunta.texto)
        ranking = buscar(conn, consulta, modelo.repositorio, estrategia, k)
        avaliacao = Avaliacao([g.trecho for g in pergunta.gabarito], ranking)
        avaliacoes.append(avaliacao)
        detalhes.append(
            {
                "id": pergunta.id,
                "pergunta": pergunta.texto,
                "recall": recall_pergunta(avaliacao, k, limiar),
                "trechos": [_detalhe_trecho(g, ranking, limiar) for g in pergunta.gabarito],
                "top_k": [{"doc_id": t.doc_id, "inicio": t.inicio, "fim": t.fim} for t in ranking],
            }
        )

    return {
        "estrategia": estrategia,
        "modelo": modelo.repositorio,
        "k": k,
        "limiar_cobertura": limiar,
        "versao_extracao": versao_extracao(),
        "recall_at_k": recall_at_k(avaliacoes, k, limiar),
        "media_caracteres_top_k": media_caracteres_top_k(avaliacoes, k),
        "conjunto": {
            "arquivo": "eval/perguntas.csv",
            "sha256": preparacao.sha256_perguntas,
            "perguntas": len(preparacao.perguntas),
            "trechos": sum(len(p.gabarito) for p in preparacao.perguntas),
        },
        # O recall muda quando o corpus muda (mais ou menos distratores), mesmo com a mesma
        # estratégia. Sem o índice fixado aqui, comparar duas execuções não significa nada.
        "corpus": {
            "controle_sha256": preparacao.sha256_controle,
            "documentos": preparacao.documentos,
            "chunks": preparacao.chunks,
        },
        "perguntas": detalhes,
    }


def gravar(resultado: dict[str, Any], pasta: Path, commit: str, arvore_limpa: bool) -> Path:
    """Grava results/<data>-<estrategia>-<modelo>-<commit>.json e devolve o caminho."""
    agora = datetime.now(UTC)
    registro = {
        "data": agora.isoformat(timespec="seconds"),
        "commit": commit,
        # Commit com mudanças não commitadas não reproduz o número: fica registrado.
        "arvore_limpa": arvore_limpa,
        **resultado,
    }
    modelo = resultado["modelo"].split("/")[-1]
    sufixo = "" if arvore_limpa else "-sujo"
    nome = f"{agora:%Y-%m-%d}-{resultado['estrategia']}-{modelo}-{commit[:7]}{sufixo}.json"
    pasta.mkdir(parents=True, exist_ok=True)
    caminho = pasta / nome
    caminho.write_text(
        json.dumps(registro, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return caminho


def _detalhe_trecho(g: TrechoGabarito, ranking: Sequence[Trecho], limiar: float) -> dict[str, Any]:
    alvo = g.trecho
    # Posição do primeiro chunk que toca o trecho: separa "não veio" de "veio, mas cobriu
    # pouco" e de "veio em 4º", que são falhas diferentes.
    posicao = next(
        (
            i
            for i, r in enumerate(ranking, start=1)
            if r.doc_id == alvo.doc_id and r.inicio < alvo.fim and r.fim > alvo.inicio
        ),
        None,
    )
    return {
        "doc_id": alvo.doc_id,
        "referencia": g.referencia,
        "inicio": alvo.inicio,
        "fim": alvo.fim,
        "cobertura": caracteres_cobertos(alvo, ranking) / len(alvo),
        "acertou": acertou(alvo, ranking, limiar),
        "primeira_posicao": posicao,
    }


def _conferir_corpus(conn: psycopg.Connection, pasta_corpus: Path) -> None:
    """O banco precisa ter exatamente os PDFs do controle.csv, nas mesmas versões."""
    with (pasta_corpus / "controle.csv").open(encoding="utf-8-sig", newline="") as f:
        arquivos = [linha["arquivo"].strip() for linha in csv.DictReader(f)]
    no_disco = {Path(a).stem: _sha256(pasta_corpus / a) for a in arquivos}
    no_banco = dict(conn.execute("SELECT doc_id, sha256 FROM documentos").fetchall())

    problemas = []
    if faltando := sorted(no_disco.keys() - no_banco.keys()):
        problemas.append(f"no controle.csv e fora do banco: {', '.join(faltando)}")
    if sobrando := sorted(no_banco.keys() - no_disco.keys()):
        problemas.append(f"no banco e fora do controle.csv: {', '.join(sobrando)}")
    if mudados := sorted(
        d for d in no_disco.keys() & no_banco.keys() if no_disco[d] != no_banco[d]
    ):
        problemas.append(f"PDF diferente do ingerido: {', '.join(mudados)}")
    if problemas:
        raise ExecucaoRecusada(
            "o banco não reflete o corpus ("
            + "; ".join(problemas)
            + "). Rode uv run poe ingerir, chunkear e embedar"
        )


def _conferir_indice(
    conn: psycopg.Connection, modelo: ModeloEmbedding, estrategia: str
) -> tuple[int, int]:
    """Todo documento tem chunks da estratégia, e todo chunk tem vetor do modelo."""
    sem_chunks = _coluna(
        conn,
        """
        SELECT d.doc_id FROM documentos d
        WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id = d.doc_id AND c.estrategia = %s)
        ORDER BY d.doc_id
        """,
        (estrategia,),
    )
    if sem_chunks:
        raise ExecucaoRecusada(
            f"documentos sem chunks {estrategia}: {', '.join(sem_chunks)}. Rode uv run poe chunkear"
        )
    linha = conn.execute(
        """
        SELECT count(*), count(*) FILTER (WHERE e.chunk_id IS NULL)
        FROM chunks c
        LEFT JOIN embeddings e ON e.chunk_id = c.id AND e.modelo = %s
        WHERE c.estrategia = %s
        """,
        (modelo.repositorio, estrategia),
    ).fetchone()
    assert linha is not None
    chunks, sem_vetor = linha
    if sem_vetor:
        raise ExecucaoRecusada(
            f"{sem_vetor} de {chunks} chunks {estrategia} sem embedding de {modelo.repositorio}. "
            "Rode uv run poe embedar"
        )
    documentos = conn.execute("SELECT count(*) FROM documentos").fetchone()
    assert documentos is not None
    return documentos[0], chunks


def _ler_perguntas(arquivo: Path, textos: dict[str, str]) -> tuple[Pergunta, ...]:
    """Agrupa as linhas por id (o validador já garantiu que as de mesmo id são vizinhas)."""
    grupos: dict[str, tuple[str, list[TrechoGabarito]]] = {}
    with arquivo.open(encoding="utf-8-sig", newline="") as f:
        for linha in csv.DictReader(f):
            valores = {k: v.strip() for k, v in linha.items()}
            doc_id = valores["doc_id"]
            [(inicio, fim)] = localizar_trecho(textos[doc_id], valores["trecho"])
            trecho = TrechoGabarito(Trecho(doc_id, inicio, fim), valores["referencia"])
            grupos.setdefault(valores["id"], (valores["pergunta"], []))[1].append(trecho)
    return tuple(Pergunta(id_, texto, tuple(g)) for id_, (texto, g) in grupos.items())


def _coluna(conn: psycopg.Connection, sql: str, parametros: tuple[Any, ...]) -> list[Any]:
    return [linha[0] for linha in conn.execute(sql, parametros).fetchall()]


def _sha256(caminho: Path) -> str:
    return hashlib.sha256(caminho.read_bytes()).hexdigest()


def _estado_git() -> tuple[str, bool]:
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    status = subprocess.run(
        ["git", "status", "--porcelain"], capture_output=True, text=True, check=True
    ).stdout
    return commit, not status.strip()


def main() -> None:
    modelo, estrategia = E5_BASE, nome_estrategia()
    with conectar() as conn:
        try:
            preparacao = preparar(conn, modelo, estrategia)
        except ExecucaoRecusada as erro:
            print(f"RECUSADO: {erro}")
            sys.exit(1)
        for aviso in preparacao.avisos:
            print(f"AVISO {aviso}")
        # O modelo só carrega depois dos guardas: leva segundos e não serve para nada se recusar.
        resultado = medir(conn, preparacao, modelo, CodificadorST(modelo), estrategia)

    for p in resultado["perguntas"]:
        for t in p["trechos"]:
            posicao = f"{t['primeira_posicao']}º" if t["primeira_posicao"] else "fora do top-k"
            print(
                f"{p['id']}  {'acerto' if t['acertou'] else 'ERRO  '}  "
                f"cobertura {t['cobertura']:4.0%}  1º chunk que toca: {posicao:13}  "
                f"{t['doc_id']}, {t['referencia']}"
            )
    commit, limpa = _estado_git()
    caminho = gravar(resultado, PASTA_RESULTADOS, commit, limpa)
    conjunto, corpus = resultado["conjunto"], resultado["corpus"]
    print(
        f"\nrecall@{resultado['k']} = {resultado['recall_at_k']:.3f}  "
        f"({conjunto['perguntas']} perguntas, {conjunto['trechos']} trechos)"
    )
    print(f"caracteres recuperados por pergunta (média): {resultado['media_caracteres_top_k']:.0f}")
    print(f"corpus: {corpus['documentos']} documentos, {corpus['chunks']} chunks {estrategia}")
    print(f"gravado em {caminho}")
    if not limpa:
        print("AVISO há mudanças não commitadas: este número não é reproduzível pelo commit")


if __name__ == "__main__":
    main()
