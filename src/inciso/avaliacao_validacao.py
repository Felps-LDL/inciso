"""Validação do conjunto de avaliação: eval/perguntas.csv contra o corpus.

O guia do Emerson (eval/README.md) é o contrato: o validador não aceita nem recusa nada que
o guia não diga. As mensagens são o feedback que ele lê no CI, por isso dizem a linha, o
problema e o conserto.

Uso: uv run poe validar-perguntas
"""

import csv
import difflib
import re
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from inciso.avaliacao import localizar_trecho
from inciso.ingestao import extrair_paginas, normalizar

COLUNAS = ("id", "pergunta", "doc_id", "referencia", "trecho")
PADRAO_ID = re.compile(r"^p\d{3}$")
ARQUIVO_PERGUNTAS = Path("eval/perguntas.csv")
PASTA_CORPUS = Path("corpus")

# Ponto de partida, a calibrar com as 5 perguntas do piloto. Os exemplos do guia dão 1,0 (a
# pergunta ruim) e 0,17 (a boa). Depois da calibração, o aviso vira erro: aviso em log de CI
# que nunca reprova acaba ignorado (gatilho registrado em eval/README.md e docs/backlog.md).
LIMIAR_VOCABULARIO = 0.5

# Escrita à mão, sem acento, para não trazer uma dependência (NLTK, spaCy) por uma lista de
# cem palavras. Inclui os interrogativos, que o guia diz que não contam, e os verbos de ligação
# e auxiliares, que aparecem em quase todo dispositivo e inflariam a sobreposição.
_GRUPOS_DE_STOPWORDS = (
    # artigos, preposições e contrações
    "os as um uns uma umas de do dos da das no nos na nas ao aos em por pelo pelos pela pelas",
    "para pra com sem sob sobre entre ate desde apos contra perante num numa",
    # conjunções e advérbios de ligação
    "ou mas nem que se como quando porque pois porem entao tambem ja nao sim mais menos",
    # quantificadores, indefinidos e demonstrativos
    "muito muita muitos muitas pouco todo toda todos todas outro outra outros outras mesmo",
    "mesma algum alguma alguns algumas nenhum nenhuma qualquer quaisquer cada tal tais algo",
    "alguem ninguem nada isso isto aquilo esse essa esses essas este esta estes estas aquele",
    "aquela aqueles aquelas",
    # pronomes
    "ele ela eles elas eu voce voces lhe lhes me te seu sua seus suas meu minha dele dela",
    "deles delas",
    # interrogativos
    "onde qual quais quem quanto quanta quantos quantas",
    # verbos de ligação e auxiliares
    "ser sao era foi foram sera serao seja sejam sendo sido estar estao estava ter tem tinha",
    "tera tenha tenham haver ha havia houver pode podem poder deve devem dever precisa",
    "precisam fazer faz",
)
STOPWORDS = frozenset(palavra for grupo in _GRUPOS_DE_STOPWORDS for palavra in grupo.split())


@dataclass(frozen=True)
class Resultado:
    erros: list[str] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)


TextoDoDocumento = Callable[[str], str]


def validar_perguntas(
    arquivo: Path = ARQUIVO_PERGUNTAS,
    pasta_corpus: Path = PASTA_CORPUS,
    texto_do_documento: TextoDoDocumento | None = None,
    limiar_vocabulario: float = LIMIAR_VOCABULARIO,
) -> Resultado:
    """Confere perguntas.csv. Erros reprovam o CI; avisos só aparecem no log."""
    nome = arquivo.name
    if not arquivo.is_file():
        return Resultado(erros=[f"não encontrei o arquivo {arquivo}"])
    doc_ids = _doc_ids_do_controle(pasta_corpus / "controle.csv")
    if doc_ids is None:
        return Resultado(erros=[f"não encontrei o arquivo {pasta_corpus / 'controle.csv'}"])
    texto_do_documento = texto_do_documento or _extrator_com_cache(pasta_corpus)

    # utf-8-sig aceita o arquivo com ou sem BOM, que alguns editores no Windows acrescentam.
    with arquivo.open(encoding="utf-8-sig", newline="") as f:
        leitor = csv.DictReader(f)
        if tuple(leitor.fieldnames or ()) != COLUNAS:
            return Resultado(
                erros=[
                    f"{nome}: a primeira linha (cabeçalho) deve ser exatamente: "
                    + ",".join(COLUNAS)
                ]
            )
        linhas = list(enumerate(leitor, start=2))

    resultado = Resultado()
    # id → (linha onde apareceu primeiro, pergunta, trechos já usados como (doc_id, trecho))
    vistos: dict[str, tuple[int, str, set[tuple[str, str]]]] = {}
    id_anterior: str | None = None
    for numero_linha, linha in linhas:
        prefixo = f"{nome}, linha {numero_linha}"
        if None in linha:
            resultado.erros.append(
                f"{prefixo}: a linha tem mais colunas que o cabeçalho. Coloque pergunta, "
                'referencia e trecho entre aspas: "assim, com vírgula"'
            )
            id_anterior = None
            continue
        valores = {coluna: (linha.get(coluna) or "").strip() for coluna in COLUNAS}
        vazias = [coluna for coluna, valor in valores.items() if not valor]
        if vazias:
            resultado.erros.append(
                f"{prefixo}: coluna(s) vazia(s) ou faltando: {', '.join(vazias)}"
            )
            id_anterior = valores["id"] or None
            continue

        id_ = valores["id"]
        prefixo = f"{prefixo} ({id_})"
        if not PADRAO_ID.match(id_):
            resultado.erros.append(
                f"{prefixo}: o id deve ser p seguido de três algarismos, como p001 ou p012"
            )
        resultado.erros.extend(
            f"{prefixo}: {problema}"
            for problema in _conferir_id(id_, valores, numero_linha, vistos, id_anterior)
        )
        id_anterior = id_

        doc_id = valores["doc_id"]
        problema_doc = _conferir_doc_id(doc_id, doc_ids)
        if problema_doc:
            resultado.erros.append(f"{prefixo}: {problema_doc}")
        else:
            problema_trecho = _conferir_trecho(
                texto_do_documento(doc_id), valores["trecho"], doc_id
            )
            if problema_trecho:
                resultado.erros.append(f"{prefixo}: {problema_trecho}")

        fracao, comuns = sobreposicao_de_vocabulario(valores["pergunta"], valores["trecho"])
        if fracao >= limiar_vocabulario:
            resultado.avisos.append(
                f"{prefixo}: {fracao:.0%} das palavras da pergunta estão no trecho "
                f"({', '.join(comuns)}), no limite de {limiar_vocabulario:.0%} ou acima. "
                "Reescreva com as palavras de quem nunca leu a norma (eval/README.md, seção 4)"
            )
    return resultado


def sobreposicao_de_vocabulario(pergunta: str, trecho: str) -> tuple[float, list[str]]:
    """Fração das palavras de conteúdo da pergunta (sem stopwords, sem repetição) que estão no
    trecho, e quais são. Sem radical: "divulgação" e "divulgar" contam como palavras diferentes."""
    palavras = list(dict.fromkeys(p for p in _palavras(pergunta) if p not in STOPWORDS))
    if not palavras:
        return 0.0, []
    do_trecho = set(_palavras(trecho))
    comuns = [p for p in palavras if p in do_trecho]
    return len(comuns) / len(palavras), comuns


def _palavras(texto: str) -> list[str]:
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFD", texto.casefold()) if unicodedata.category(c) != "Mn"
    )
    # Uma letra sozinha é artigo, conjunção ou número de inciso, nunca palavra de conteúdo.
    return [p for p in re.findall(r"[a-z0-9]+", sem_acento) if len(p) > 1]


def _conferir_id(
    id_: str,
    valores: dict[str, str],
    numero_linha: int,
    vistos: dict[str, tuple[int, str, set[tuple[str, str]]]],
    id_anterior: str | None,
) -> list[str]:
    """Id repetido só vale como segundo trecho da mesma pergunta, na linha logo abaixo."""
    pergunta = " ".join(valores["pergunta"].split())
    trecho = (valores["doc_id"], "".join(valores["trecho"].split()))
    if id_ not in vistos:
        vistos[id_] = (numero_linha, pergunta, {trecho})
        return []

    primeira_linha, pergunta_original, trechos = vistos[id_]
    if id_ != id_anterior:
        return [
            f"o id {id_} já foi usado na linha {primeira_linha}. Se é outra pergunta, use o "
            "próximo id livre; se é um segundo trecho da mesma pergunta, coloque esta linha "
            "logo abaixo das outras linhas de mesmo id"
        ]
    if pergunta != pergunta_original:
        return [
            f"o id {id_} repete o da linha {primeira_linha}, mas a pergunta está diferente. "
            "Se é um segundo trecho da mesma pergunta, copie a pergunta idêntica; se é outra "
            "pergunta, use o próximo id livre"
        ]
    if trecho in trechos:
        return [f"este trecho já aparece para {id_} numa linha anterior. Apague a linha repetida"]
    trechos.add(trecho)
    return []


def _conferir_doc_id(doc_id: str, doc_ids: set[str]) -> str | None:
    if doc_id in doc_ids:
        return None
    if doc_id.removesuffix(".pdf") in doc_ids:
        return f"escreva o doc_id sem o .pdf: {doc_id.removesuffix('.pdf')}"
    parecidos = difflib.get_close_matches(doc_id, sorted(doc_ids), n=1)
    sugestao = f" Você quis dizer {parecidos[0]}?" if parecidos else ""
    return (
        f"o doc_id '{doc_id}' não está no corpus/controle.csv. Use o nome do arquivo do "
        f"corpus, sem o .pdf.{sugestao}"
    )


def _conferir_trecho(texto: str, trecho: str, doc_id: str) -> str | None:
    ocorrencias = localizar_trecho(texto, trecho)
    if len(ocorrencias) == 1:
        return None
    if ocorrencias:
        return (
            f"o trecho aparece {len(ocorrencias)} vezes em {doc_id}, e a avaliação precisa "
            "saber qual delas é a resposta. Aumente o trecho com uma frase vizinha até ele "
            "aparecer uma vez só"
        )
    palavras = trecho.split()
    casam = _maior_comeco_encontrado(texto, palavras)
    onde = (
        "já a primeira palavra não casa"
        if casam == 0
        else f'o começo casa até "{" ".join(palavras[max(0, casam - 4) : casam])}", '
        f'e a diferença está logo depois, em "{" ".join(palavras[casam : casam + 4])}"'
    )
    return (
        f"o trecho não foi encontrado em {doc_id} ({onde}). Confira no PDF: uma letra "
        "diferente do documento; o cabeçalho ou o número da página copiados junto; ou texto "
        'riscado (redação antiga) e notas como "(Redação dada...)", que o programa descarta. '
        "Copie só a redação em vigor, a que não está riscada"
    )


def _maior_comeco_encontrado(texto: str, palavras: list[str]) -> int:
    """Quantas palavras do começo do trecho aparecem no texto. Se as n primeiras aparecem,
    as n - 1 primeiras também; por isso a busca binária vale."""
    baixo, alto = 0, len(palavras)
    while baixo < alto:
        meio = (baixo + alto + 1) // 2
        if localizar_trecho(texto, " ".join(palavras[:meio])):
            baixo = meio
        else:
            alto = meio - 1
    return baixo


def _doc_ids_do_controle(controle: Path) -> set[str] | None:
    if not controle.is_file():
        return None
    with controle.open(encoding="utf-8-sig", newline="") as f:
        return {
            Path(arquivo).stem
            for linha in csv.DictReader(f)
            if (arquivo := (linha.get("arquivo") or "").strip())
        }


def _extrator_com_cache(pasta_corpus: Path) -> TextoDoDocumento:
    # O mesmo texto que a ingestão grava no banco, extraído na hora. Só os documentos citados
    # no CSV são extraídos, e cada um uma vez: a CVM 175 sozinha leva ~25 s.
    cache: dict[str, str] = {}

    def texto(doc_id: str) -> str:
        if doc_id not in cache:
            cache[doc_id] = normalizar(extrair_paginas(pasta_corpus / f"{doc_id}.pdf"))
        return cache[doc_id]

    return texto


def main() -> None:
    resultado = validar_perguntas()
    for aviso in resultado.avisos:
        print(f"AVISO {aviso}")
    for erro in resultado.erros:
        print(f"ERRO {erro}")
    print(f"{len(resultado.erros)} erro(s), {len(resultado.avisos)} aviso(s)")
    sys.exit(1 if resultado.erros else 0)


if __name__ == "__main__":
    main()
