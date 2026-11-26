import csv
import io
import warnings
from pathlib import Path

import pytest

from inciso.avaliacao import localizar_trecho
from inciso.avaliacao_validacao import (
    COLUNAS,
    Resultado,
    sobreposicao_de_vocabulario,
    validar_perguntas,
)
from inciso.corpus import COLUNAS as COLUNAS_CONTROLE

RAIZ = Path(__file__).resolve().parents[1]
CVM = "cvm-resolucao-175-2022"
BACEN = "bacen-circular-3978-2020"

# Texto normalizado no formato que a ingestão grava: um dispositivo por linha.
TEXTOS = {
    CVM: (
        "Art. 64. O administrador é obrigado a divulgar qualquer fato relevante ocorrido ou\n"
        "relacionado ao funcionamento do fundo, assim que dele tiver conhecimento.\n"
        "Art. 65. O público-alvo da classe deve constar do regulamento.\n"
        "§ 1º (Revogado).\n"
        "§ 2º (Revogado).\n"
        "Art. 66. O instrumento financeiro deve ser registrado."
    ),
    BACEN: "Art. 28. As instituições devem coletar o nome completo e o CPF do cliente.",
}
TRECHO = "O administrador é obrigado a divulgar qualquer fato relevante ocorrido ou relacionado"
PERGUNTA = "Se acontecer algo grave com o fundo, quem tem que avisar os investidores?"

LINHA_VALIDA = {
    "id": "p001",
    "pergunta": PERGUNTA,
    "doc_id": CVM,
    "referencia": "art. 64, caput",
    "trecho": TRECHO,
}


def _csv(*linhas: dict[str, str], cabecalho: tuple[str, ...] = COLUNAS) -> str:
    saida = io.StringIO()
    escritor = csv.DictWriter(saida, fieldnames=cabecalho, lineterminator="\n")
    escritor.writeheader()
    escritor.writerows(linhas)
    return saida.getvalue()


def _montar(pasta: Path, conteudo_csv: str) -> Path:
    corpus = pasta / "corpus"
    corpus.mkdir()
    controle = [",".join(COLUNAS_CONTROLE)] + [f"{d}.pdf,,,,,,,," for d in TEXTOS]
    (corpus / "controle.csv").write_text("\n".join(controle) + "\n", encoding="utf-8")
    arquivo = pasta / "perguntas.csv"
    arquivo.write_text(conteudo_csv, encoding="utf-8")
    return arquivo


def _validar(arquivo: Path):
    return validar_perguntas(arquivo, arquivo.parent / "corpus", TEXTOS.__getitem__)


# --- localizar o trecho no texto normalizado ------------------------------------------------


def test_trecho_exato() -> None:
    texto = TEXTOS[BACEN]
    trecho = "o nome completo e o CPF"
    [(inicio, fim)] = localizar_trecho(texto, trecho)
    assert texto[inicio:fim] == trecho


def test_quebra_de_linha_do_texto_vira_espaco_do_trecho() -> None:
    # O texto tem "\n" entre "ou" e "relacionado"; o Emerson cola com espaço.
    [(inicio, fim)] = localizar_trecho(TEXTOS[CVM], "ocorrido ou relacionado ao")
    assert TEXTOS[CVM][inicio:fim] == "ocorrido ou\nrelacionado ao"


def test_intervalo_comeca_e_termina_no_trecho_sem_espacos_nas_pontas() -> None:
    [(inicio, fim)] = localizar_trecho(TEXTOS[BACEN], "   o CPF   \n")
    assert TEXTOS[BACEN][inicio:fim] == "o CPF"


def test_hifen_no_fim_de_linha_copiado_com_espaco() -> None:
    # O PDF quebra "público-" / "alvo"; a ingestão junta, quem copia escreve "público- alvo".
    assert len(localizar_trecho(TEXTOS[CVM], "O público- alvo da classe")) == 1


def test_espacos_a_mais_e_nbsp() -> None:
    nbsp = chr(0xA0)
    assert len(localizar_trecho(TEXTOS[BACEN], f"o{nbsp}nome   completo")) == 1


def test_ligadura_e_acento_decomposto_no_trecho() -> None:
    assert len(localizar_trecho(TEXTOS[CVM], "O instrumento ﬁnanceiro")) == 1
    decomposto = "O público-alvo"  # "ú" como "u" + acento combinante, comum em cópia de PDF
    assert len(localizar_trecho(TEXTOS[CVM], decomposto)) == 1


def test_trecho_ausente() -> None:
    assert localizar_trecho(TEXTOS[CVM], "O gestor é obrigado") == []


def test_trecho_repetido_devolve_todas_as_ocorrencias() -> None:
    assert len(localizar_trecho(TEXTOS[CVM], "(Revogado).")) == 2


def test_trecho_vazio() -> None:
    with pytest.raises(ValueError, match="trecho vazio"):
        localizar_trecho(TEXTOS[CVM], " \n ")


# --- sobreposição de vocabulário --------------------------------------------------------------

TRECHO_DO_GUIA = (
    "O administrador é obrigado a divulgar qualquer fato relevante ocorrido ou relacionado ao "
    "funcionamento do fundo, da classe ou aos ativos integrantes da carteira, assim que dele "
    "tiver conhecimento"
)


def test_pergunta_ruim_do_guia_copia_tudo() -> None:
    pergunta = (
        "O administrador é obrigado a divulgar fato relevante relacionado ao funcionamento do "
        "fundo?"
    )
    fracao, comuns = sobreposicao_de_vocabulario(pergunta, TRECHO_DO_GUIA)
    assert fracao == 1.0
    assert comuns == [
        "administrador",
        "obrigado",
        "divulgar",
        "fato",
        "relevante",
        "relacionado",
        "funcionamento",
        "fundo",
    ]


def test_pergunta_boa_do_guia_so_repete_fundo() -> None:
    pergunta = (
        "Se acontecer algo grave com o fundo, quem tem que avisar os investidores, "
        "e em quanto tempo?"
    )
    # conteúdo: acontecer, grave, fundo, avisar, investidores, tempo → 1 de 6
    assert sobreposicao_de_vocabulario(pergunta, TRECHO_DO_GUIA) == (1 / 6, ["fundo"])


def test_acento_e_maiuscula_nao_escondem_a_copia() -> None:
    assert sobreposicao_de_vocabulario("NOTIFICACAO", "a notificação") == (1.0, ["notificacao"])


def test_palavra_repetida_na_pergunta_conta_uma_vez() -> None:
    assert sobreposicao_de_vocabulario("fundo fundo cotista", "o fundo") == (0.5, ["fundo"])


def test_pergunta_so_com_stopwords() -> None:
    assert sobreposicao_de_vocabulario("Quem é que pode?", "qualquer texto") == (0.0, [])


# --- validação do CSV -------------------------------------------------------------------------


def test_so_cabecalho_e_valido(tmp_path: Path) -> None:
    assert _validar(_montar(tmp_path, _csv())) == Resultado()


def test_linha_valida(tmp_path: Path) -> None:
    assert _validar(_montar(tmp_path, _csv(LINHA_VALIDA))) == Resultado()


def test_aceita_csv_com_bom(tmp_path: Path) -> None:
    arquivo = _montar(tmp_path, _csv(LINHA_VALIDA))
    arquivo.write_text(arquivo.read_text(encoding="utf-8"), encoding="utf-8-sig")
    assert _validar(arquivo) == Resultado()


def test_sem_arquivo(tmp_path: Path) -> None:
    [erro] = validar_perguntas(tmp_path / "perguntas.csv", tmp_path).erros
    assert "não encontrei" in erro


def test_sem_controle(tmp_path: Path) -> None:
    arquivo = tmp_path / "perguntas.csv"
    arquivo.write_text(_csv(), encoding="utf-8")
    [erro] = validar_perguntas(arquivo, tmp_path / "corpus", TEXTOS.__getitem__).erros
    assert "controle.csv" in erro


def test_cabecalho_errado(tmp_path: Path) -> None:
    assert _validar(_montar(tmp_path, _csv(cabecalho=COLUNAS[:-1]))).erros == [
        "perguntas.csv: a primeira linha (cabeçalho) deve ser exatamente: " + ",".join(COLUNAS)
    ]


def test_virgula_sem_aspas_gera_coluna_a_mais(tmp_path: Path) -> None:
    linha = ",".join(LINHA_VALIDA.values())  # a pergunta tem vírgula e aqui vai sem aspas
    [erro] = _validar(_montar(tmp_path, ",".join(COLUNAS) + "\n" + linha + "\n")).erros
    assert erro.startswith("perguntas.csv, linha 2: a linha tem mais colunas")


@pytest.mark.parametrize(
    ("alteracao", "trecho_do_erro"),
    [
        ({"referencia": ""}, "linha 2: coluna(s) vazia(s) ou faltando: referencia"),
        ({"trecho": "  "}, "linha 2: coluna(s) vazia(s) ou faltando: trecho"),
        ({"id": "1"}, "linha 2 (1): o id deve ser p seguido de três algarismos"),
        ({"id": "P001"}, "o id deve ser p seguido de três algarismos"),
        ({"doc_id": f"{CVM}.pdf"}, f"escreva o doc_id sem o .pdf: {CVM}"),
        (
            {"doc_id": "cvm-resolucao-157-2022"},
            f"não está no corpus/controle.csv. Use o nome do "
            f"arquivo do corpus, sem o .pdf. Você quis dizer {CVM}?",
        ),
        ({"doc_id": "susep-portaria-1-2000"}, "não está no corpus/controle.csv"),
        ({"doc_id": BACEN}, f"o trecho não foi encontrado em {BACEN}"),
        ({"trecho": "(Revogado)."}, f"o trecho aparece 2 vezes em {CVM}"),
    ],
)
def test_erros_de_linha(tmp_path: Path, alteracao: dict[str, str], trecho_do_erro: str) -> None:
    [erro] = _validar(_montar(tmp_path, _csv(LINHA_VALIDA | alteracao))).erros
    assert trecho_do_erro in erro, erro
    assert erro.startswith("perguntas.csv, linha 2")


def test_trecho_nao_encontrado_aponta_onde_diverge(tmp_path: Path) -> None:
    # Erro comum: o Emerson "corrige" uma palavra da norma.
    trecho = "O administrador é obrigado a publicar qualquer fato relevante"
    [erro] = _validar(_montar(tmp_path, _csv(LINHA_VALIDA | {"trecho": trecho}))).erros
    assert 'casa até "administrador é obrigado a"' in erro
    assert 'logo depois, em "publicar qualquer fato relevante"' in erro
    assert "riscado (redação antiga)" in erro


def test_trecho_que_nao_casa_nem_na_primeira_palavra(tmp_path: Path) -> None:
    trecho = "RESOLUÇÃO CVM Nº 175 O administrador"  # cabeçalho de página copiado junto
    [erro] = _validar(_montar(tmp_path, _csv(LINHA_VALIDA | {"trecho": trecho}))).erros
    assert "já a primeira palavra não casa" in erro


def test_cada_linha_aponta_a_propria_linha(tmp_path: Path) -> None:
    linhas = [LINHA_VALIDA, LINHA_VALIDA | {"id": "p002", "doc_id": "x"}]
    [erro] = _validar(_montar(tmp_path, _csv(*linhas))).erros
    assert erro.startswith("perguntas.csv, linha 3 (p002): o doc_id 'x'")


# --- id repetido: só como segundo trecho da mesma pergunta (eval/README.md, seção 2) ---------

SEGUNDO_TRECHO = LINHA_VALIDA | {"referencia": "art. 65, caput", "trecho": "O público-alvo"}


def test_segundo_trecho_logo_abaixo_e_valido(tmp_path: Path) -> None:
    assert _validar(_montar(tmp_path, _csv(LINHA_VALIDA, SEGUNDO_TRECHO))) == Resultado()


def test_segundo_trecho_em_outro_documento_e_valido(tmp_path: Path) -> None:
    outro = LINHA_VALIDA | {"doc_id": BACEN, "trecho": "o nome completo e o CPF"}
    assert _validar(_montar(tmp_path, _csv(LINHA_VALIDA, outro))).erros == []


def test_id_repetido_longe_da_primeira_linha(tmp_path: Path) -> None:
    meio = LINHA_VALIDA | {"id": "p002", "trecho": "O instrumento financeiro"}
    [erro] = _validar(_montar(tmp_path, _csv(LINHA_VALIDA, meio, SEGUNDO_TRECHO))).erros
    assert erro.startswith("perguntas.csv, linha 4 (p001): o id p001 já foi usado na linha 2")


def test_id_repetido_com_outra_pergunta(tmp_path: Path) -> None:
    outra = SEGUNDO_TRECHO | {"pergunta": "Quem pode investir na classe?"}
    [erro] = _validar(_montar(tmp_path, _csv(LINHA_VALIDA, outra))).erros
    assert "repete o da linha 2, mas a pergunta está diferente" in erro


def test_pergunta_com_espacos_diferentes_ainda_e_a_mesma(tmp_path: Path) -> None:
    igual = SEGUNDO_TRECHO | {"pergunta": PERGUNTA.replace(" ", "  ")}
    assert _validar(_montar(tmp_path, _csv(LINHA_VALIDA, igual))).erros == []


def test_mesmo_trecho_duas_vezes(tmp_path: Path) -> None:
    [erro] = _validar(_montar(tmp_path, _csv(LINHA_VALIDA, LINHA_VALIDA))).erros
    assert erro == (
        "perguntas.csv, linha 3 (p001): este trecho já aparece para p001 numa linha anterior. "
        "Apague a linha repetida"
    )


# --- aviso de vocabulário ---------------------------------------------------------------------


def test_pergunta_que_copia_o_trecho_gera_aviso_e_nao_erro(tmp_path: Path) -> None:
    copiada = LINHA_VALIDA | {"pergunta": "O administrador deve divulgar fato relevante?"}
    resultado = _validar(_montar(tmp_path, _csv(copiada)))
    assert resultado.erros == []
    assert resultado.avisos == [
        "perguntas.csv, linha 2 (p001): 100% das palavras da pergunta estão no trecho "
        "(administrador, divulgar, fato, relevante), no limite de 50% ou acima. Reescreva com "
        "as palavras de quem nunca leu a norma (eval/README.md, seção 4)"
    ]


def test_limiar_de_vocabulario_e_inclusivo(tmp_path: Path) -> None:
    # conteúdo: administrador, avisa, investidores; só "administrador" está no trecho → 1 de 3
    um_terco = LINHA_VALIDA | {"pergunta": "Qual administrador avisa investidores?"}
    arquivo = _montar(tmp_path, _csv(um_terco))
    assert _validar(arquivo).avisos == []
    resultado = validar_perguntas(
        arquivo, tmp_path / "corpus", TEXTOS.__getitem__, limiar_vocabulario=1 / 3
    )
    assert len(resultado.avisos) == 1


def test_pergunta_boa_nao_gera_aviso(tmp_path: Path) -> None:
    assert _validar(_montar(tmp_path, _csv(LINHA_VALIDA))).avisos == []


# --- dados reais ------------------------------------------------------------------------------


def test_perguntas_reais_estao_validas() -> None:
    resultado = validar_perguntas(RAIZ / "eval" / "perguntas.csv", RAIZ / "corpus")
    for aviso in resultado.avisos:
        warnings.warn(aviso, stacklevel=1)
    assert not resultado.erros, "Problemas em eval/perguntas.csv:\n" + "\n".join(resultado.erros)
