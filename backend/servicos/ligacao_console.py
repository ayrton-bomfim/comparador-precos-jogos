"""
Ligação interna entre um jogo de console e o mesmo jogo no catálogo de PC.

As duas áreas do site continuam separadas: a ligação só fica registrada em
console_jogos.jogo_pc_id, para uso interno (e, se fizer sentido, um aviso de
"também disponível para PC" na página do jogo).

O IsThereAnyDeal não cobre lojas de console, então a única evidência é o nome,
com as mesmas regras usadas entre Steam e Epic (identidade_jogos.chave_titulo),
mais a remoção das menções à plataforma ("para PS4 e PS5", "PS5 Edition").
O ano de lançamento serve para desempatar e para medir a confiança.

Critérios gravados em ligacao_criterio:
- titulo_ano: mesmo título e lançamento com até 1 ano de diferença (confiança 1.0);
- titulo: mesmo título, sem data em um dos lados para conferir (0.9);
- titulo_ano_distante: mesmo título, anos distantes (0.6). Pode ser porte tardio
  ou outro jogo com o mesmo nome (ex.: remake); não deve ser mostrado ao público;
- titulo_parecido: título quase igual (similaridade >= 0.94) e mesmo ano (0.8);
- manual: definido por uma pessoa; nunca é refeito automaticamente.
"""

import json
import re
from collections import defaultdict
from difflib import SequenceMatcher

from sqlalchemy import text

from .identidade_jogos import chave_titulo, edicoes_distintas, nome_generico

CONFIANCA = {"titulo_ano": 1.0, "titulo": 0.9, "titulo_parecido": 0.8, "titulo_ano_distante": 0.6}
# A partir desta confiança a ligação é considerada certa o bastante para o público.
CONFIANCA_PUBLICA = 0.9

LIMIAR_PARECIDO = 0.94
TAMANHO_BLOCO = 1000

_PLATAFORMA = r"(?:ps ?[45]|playstation ?[45]|ps ?vr ?2?|playstation ?vr ?2?)"
_MENCAO_PLATAFORMA = re.compile(
    rf"\b(?:para |for |edi[cç][aã]o |edition )?{_PLATAFORMA}"
    rf"(?:\s*(?:e|and|&|/|\+|,)\s*{_PLATAFORMA})*(?: edition| edi[cç][aã]o)?\b",
    re.I,
)
_VR = re.compile(r"\b(?:ps ?vr|playstation ?vr|\bvr\b)", re.I)


def nome_sem_plataforma(nome):
    """Tira "para PS4 e PS5", "PS5 Edition", "(PS4)" etc. Jogos de VR mantêm o "VR"."""
    if not nome:
        return ""
    vr = bool(_VR.search(nome))
    limpo = _MENCAO_PLATAFORMA.sub(" ", re.sub(r"[™®©]", "", nome))
    limpo = re.sub(r"[\(\[]\s*[\)\]]", " ", limpo)
    limpo = re.sub(r"\s*[-–—:|]\s*$", "", re.sub(r"\s+", " ", limpo)).strip()
    return f"{limpo} VR" if vr and not _VR.search(limpo) else limpo


def _ano(data):
    return data.year if data else None


def _carregar_pc(db):
    """{chave do título: [jogos de PC]} e o mesmo agrupado por prefixo, para a busca aproximada."""
    por_chave = defaultdict(list)
    for jogo in db.execute(text("""
        SELECT id, nome, data_lancamento, steam_id
        FROM jogos
        WHERE jogo_base_id IS NULL AND status_auditoria <> 'excluido' AND nome IS NOT NULL
    """)).all():
        if nome_generico(jogo.nome):
            continue
        chave = chave_titulo(jogo.nome)
        if len(chave) >= 4:
            por_chave[chave].append(jogo)
    por_prefixo = defaultdict(list)
    for chave in por_chave:
        por_prefixo[chave[:5]].append(chave)
    return por_chave, por_prefixo


def _escolher(candidatos, ano_console):
    """Um candidato só, ou None se não der para decidir."""
    if len(candidatos) > 1 and ano_console:
        proximos = [c for c in candidatos if c.data_lancamento and abs(c.data_lancamento.year - ano_console) <= 1]
        candidatos = proximos or candidatos
    if len(candidatos) > 1:
        # Duplicatas Steam/Epic ainda não unificadas: fica com o card da Steam, se for só um.
        com_steam = [c for c in candidatos if c.steam_id]
        candidatos = com_steam if len(com_steam) == 1 else candidatos
    return candidatos[0] if len(candidatos) == 1 else None


def avaliar(nome_console, ano_console, por_chave, por_prefixo):
    """(jogo de PC, critério) para um jogo de console, ou (None, None)."""
    nome = nome_sem_plataforma(nome_console)
    if not nome or nome_generico(nome):
        return None, None
    chave = chave_titulo(nome)
    if len(chave) < 4:
        return None, None

    exatos = [c for c in por_chave.get(chave, []) if not edicoes_distintas(nome, c.nome)]
    if exatos:
        escolhido = _escolher(exatos, ano_console)
        if not escolhido:
            return None, None
        ano_pc = _ano(escolhido.data_lancamento)
        if not ano_console or not ano_pc:
            return escolhido, "titulo"
        return escolhido, "titulo_ano" if abs(ano_pc - ano_console) <= 1 else "titulo_ano_distante"

    # Quase igual (pontuação, subtítulo levemente diferente): exige o mesmo ano.
    if not ano_console:
        return None, None
    parecidos = []
    for outra in por_prefixo.get(chave[:5], []):
        if abs(len(outra) - len(chave)) > 4:
            continue
        if SequenceMatcher(None, chave, outra).ratio() < LIMIAR_PARECIDO:
            continue
        parecidos.extend(
            c for c in por_chave[outra]
            if c.data_lancamento and abs(c.data_lancamento.year - ano_console) <= 1
            and not edicoes_distintas(nome, c.nome)
        )
    if len(parecidos) == 1:
        return parecidos[0], "titulo_parecido"
    return None, None


def ligar_console_pc(db, refazer=False):
    """Preenche console_jogos.jogo_pc_id. Faz commit.

    Por padrão só avalia os jogos de console ainda sem ligação; com refazer=True,
    reavalia todos (exceto os definidos à mão).
    """
    por_chave, por_prefixo = _carregar_pc(db)
    filtro = "ligacao_criterio IS DISTINCT FROM 'manual'" if refazer else "ligacao_criterio IS NULL"
    consoles = db.execute(text(f"""
        SELECT id, nome, data_lancamento FROM console_jogos WHERE {filtro}
    """)).all()

    ligacoes = []
    contagem = defaultdict(int)
    for jogo in consoles:
        pc, criterio = avaliar(jogo.nome, _ano(jogo.data_lancamento), por_chave, por_prefixo)
        contagem[criterio or "sem_ligacao"] += 1
        ligacoes.append({
            "id": jogo.id,
            "jogo_pc_id": pc.id if pc else None,
            "criterio": criterio,
            "confianca": CONFIANCA.get(criterio),
        })

    for inicio in range(0, len(ligacoes), TAMANHO_BLOCO):
        db.execute(text("""
            UPDATE console_jogos AS c
            SET jogo_pc_id = v.jogo_pc_id, ligacao_criterio = v.criterio, ligacao_confianca = v.confianca
            FROM jsonb_to_recordset(CAST(:dados AS jsonb))
                AS v(id integer, jogo_pc_id integer, criterio text, confianca numeric)
            WHERE c.id = v.id
        """), {"dados": json.dumps(ligacoes[inicio:inicio + TAMANHO_BLOCO])})
    db.commit()
    return {"avaliados": len(consoles), **dict(contagem)}
