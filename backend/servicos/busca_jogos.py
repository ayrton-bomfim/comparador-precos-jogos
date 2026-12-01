"""
Busca de jogos pelo nome sem depender de acentos, símbolos e pontuação.

"far cry 6" encontra "Far Cry® 6"; "assassins creed" encontra "Assassin's Creed" e
"Assassin’s Creed"; "spider man" encontra "Spider-Man"; "god of war ragnarok"
encontra "God of War Ragnarök".

O nome passa pela mesma normalização no PostgreSQL (expressão indexada por
trigramas: migração 2026-12-01, índice ix_jogos_nome_busca_trgm) e no Python (termo
digitado): minúsculas, acentos trocados pela letra sem acento, apóstrofos e ™/®/©
removidos e o resto da pontuação virando espaço. Cada palavra do termo precisa
aparecer no nome normalizado, em qualquer ordem.
"""

import re

from sqlalchemy import and_, literal_column

# Mudar estes caracteres muda a expressão: é preciso recriar o índice
# (DROP INDEX ix_jogos_nome_busca_trgm e rodar migrar_banco de novo).
# "İ" está aqui porque o lower() do PostgreSQL o mantém ou vira "i" conforme o locale.
_ACENTOS_DE = "áàâãäåāéèêëēíìîïīİıóòôõöøōúùûüūçñýÿ"
_ACENTOS_PARA = "aaaaaaaeeeeeiiiiiiiooooooouuuuucnyy"
_REMOVIDOS = "'’‘`´ʼ™®©"
assert len(_ACENTOS_DE) == len(_ACENTOS_PARA)
_TABELA = str.maketrans(_ACENTOS_DE, _ACENTOS_PARA, _REMOVIDOS)


def _minusculas_como_postgres(texto):
    """lower() caractere a caractere, como o do PostgreSQL ("İ".lower() no Python vira duas letras)."""
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in texto)


def _literal(texto):
    return "'" + texto.replace("'", "''") + "'"


def expressao_nome_busca(coluna="nome"):
    """SQL da forma normalizada do nome. Tem de ser idêntica à do índice ix_jogos_nome_busca_trgm."""
    return (
        f"regexp_replace(translate(lower({coluna}), {_literal(_ACENTOS_DE + _REMOVIDOS)}, "
        f"{_literal(_ACENTOS_PARA)}), '[^a-z0-9]+', ' ', 'g')"
    )


def palavras_busca(texto):
    """Palavras do termo digitado, normalizadas como o nome no banco (só letras latinas e números)."""
    return re.sub(r"[^a-z0-9]+", " ", _minusculas_como_postgres(texto or "").translate(_TABELA)).split()


def nome_busca_sql(coluna="jogos.nome"):
    return literal_column(expressao_nome_busca(coluna))


def filtro_nome(texto, coluna="jogos.nome"):
    """Condição em que cada palavra do termo aparece no nome normalizado.

    None quando o termo não tem letras latinas nem números (ex.: só caracteres
    chineses): aí quem chama mantém a comparação simples por trecho do nome.
    """
    palavras = palavras_busca(texto)
    if not palavras:
        return None
    nome = nome_busca_sql(coluna)
    return and_(*[nome.like(f"%{palavra}%") for palavra in palavras])
