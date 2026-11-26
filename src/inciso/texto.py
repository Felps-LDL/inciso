"""Normalização de caracteres compartilhada pela ingestão e pela busca do gabarito.

O trecho copiado do navegador precisa passar pela mesma troca de caracteres que o texto do
documento. Sem isso, "ﬁnanceiro" (com ligadura) nunca casa com "financeiro".
"""

import unicodedata

# Ligaduras tipográficas (ﬁ, ﬂ...) fazem "ﬁnanceiro" virar outra palavra para o tokenizador
# e para quem compara com texto copiado do navegador.
LIGADURAS = {cp: unicodedata.normalize("NFKC", chr(cp)) for cp in range(0xFB00, 0xFB07)}


def normalizar_caracteres(texto: str) -> str:
    texto = unicodedata.normalize("NFC", texto).translate(LIGADURAS)
    # Caracteres de uso privado são glifos de fonte sem significado (U+E5CE na CMN 4.966).
    return "".join(c for c in texto if unicodedata.category(c) != "Co")
