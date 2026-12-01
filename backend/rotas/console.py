"""
Rotas da área de jogos de console (PlayStation 4 e 5).

A área é separada do catálogo de PC: usa as tabelas console_* e não mistura
preços de console com os da Steam e da Epic. A ligação interna com o jogo de
PC (console_jogos.jogo_pc_id) não é exposta aqui.
"""

import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from ..banco_dados import get_db
from ..modelos import ConsoleEdicao, ConsoleHistoricoPreco, ConsoleJogo

router = APIRouter(prefix="/api/console", tags=["console"])

PLATAFORMAS = {"ps4": "PS4", "ps5": "PS5"}
ORDENACOES = {"relevancia", "recentes", "desconto", "menor-preco", "maior-preco", "nome"}
PRECOS = {"qualquer", "promocao", "gratis", "ate-50", "ate-100", "ps-plus"}
POR_PAGINA_MAXIMO = 60

LIMITE_SECAO_VITRINE = 12
DIAS_LANCAMENTO_RECENTE = 120
HORAS_PROMOCAO_TERMINANDO = 72
_CACHE_VITRINE_SEGUNDOS = 300
_cache_vitrine = {"dados": None, "em": 0.0}
_trava_vitrine = threading.Lock()


def _numero(valor):
    return float(valor) if valor is not None else None


def _promocao_vigente(fim):
    return fim is None or fim > datetime.now(timezone.utc)


def _resumo_jogo(jogo):
    em_promocao = bool(jogo.desconto) and _promocao_vigente(jogo.promocao_fim)
    return {
        "id": jogo.id,
        "nome": jogo.nome,
        "plataformas": jogo.plataformas or [],
        "imagem": jogo.imagem_capa,
        "preco_atual": _numero(jogo.preco_atual if em_promocao or not jogo.desconto else jogo.preco_base),
        "preco_base": _numero(jogo.preco_base),
        "desconto": jogo.desconto if em_promocao else 0,
        "promocao_fim": jogo.promocao_fim.isoformat() if em_promocao and jogo.promocao_fim else None,
        "preco_assinante": _numero(jogo.preco_assinante),
        "incluso_assinatura": jogo.incluso_assinatura,
        "gratuito": jogo.gratuito,
        "data_lancamento": jogo.data_lancamento.isoformat() if jogo.data_lancamento else None,
        "publicadora": jogo.publicadora,
    }


def _consulta_base(db):
    """Jogos ativos e à venda (com preço)."""
    return db.query(ConsoleJogo).filter(ConsoleJogo.ativo.is_(True), ConsoleJogo.preco_atual.isnot(None))


def _filtro_promocao_vigente():
    agora = datetime.now(timezone.utc)
    return (ConsoleJogo.desconto > 0) & or_(ConsoleJogo.promocao_fim.is_(None), ConsoleJogo.promocao_fim > agora)


def _ordem_relevancia():
    # Ordem da própria loja; quem ficou sem posição vai para o fim.
    return [ConsoleJogo.posicao_loja.asc().nullslast(), ConsoleJogo.id.asc()]


@router.get("/jogos")
def listar_jogos_console(
    pagina: int = Query(1, ge=1),
    por_pagina: int = Query(24, ge=1, le=POR_PAGINA_MAXIMO),
    busca: str | None = Query(None, max_length=120),
    plataforma: str | None = None,
    preco: str = "qualquer",
    ordenacao: str = "relevancia",
    db: Session = Depends(get_db),
):
    """Jogos de console à venda, com filtros de plataforma, preço e busca por nome."""
    plataforma = (plataforma or "").lower()
    if plataforma and plataforma not in PLATAFORMAS:
        raise HTTPException(status_code=400, detail="Plataforma inválida. Use ps4 ou ps5.")
    preco = preco if preco in PRECOS else "qualquer"
    ordenacao = ordenacao if ordenacao in ORDENACOES else "relevancia"

    consulta = _consulta_base(db)
    totais_plataforma = {
        chave: consulta.filter(ConsoleJogo.plataformas.contains([valor])).count()
        for chave, valor in PLATAFORMAS.items()
    }

    if plataforma:
        consulta = consulta.filter(ConsoleJogo.plataformas.contains([PLATAFORMAS[plataforma]]))

    termo = (busca or "").strip()
    if termo:
        padrao = f"%{termo}%"
        consulta = consulta.filter(or_(
            func.translate(ConsoleJogo.nome, "™®©", "").ilike(padrao),
            ConsoleJogo.publicadora.ilike(padrao),
        ))

    promocao_vigente = _filtro_promocao_vigente()
    if preco == "promocao":
        consulta = consulta.filter(promocao_vigente)
    elif preco == "gratis":
        consulta = consulta.filter(ConsoleJogo.preco_atual == 0)
    elif preco == "ate-50":
        consulta = consulta.filter(ConsoleJogo.preco_atual > 0, ConsoleJogo.preco_atual <= 50)
    elif preco == "ate-100":
        consulta = consulta.filter(ConsoleJogo.preco_atual > 0, ConsoleJogo.preco_atual <= 100)
    elif preco == "ps-plus":
        consulta = consulta.filter(or_(
            ConsoleJogo.preco_assinante.isnot(None), ConsoleJogo.incluso_assinatura.is_(True)
        ))

    ordem = {
        "relevancia": _ordem_relevancia(),
        "recentes": [ConsoleJogo.data_lancamento.desc().nullslast(), ConsoleJogo.id.desc()],
        "desconto": [ConsoleJogo.desconto.desc(), *_ordem_relevancia()],
        "menor-preco": [ConsoleJogo.preco_atual.asc(), ConsoleJogo.nome.asc()],
        "maior-preco": [ConsoleJogo.preco_atual.desc(), ConsoleJogo.nome.asc()],
        "nome": [func.lower(ConsoleJogo.nome).asc()],
    }[ordenacao]
    if ordenacao == "desconto":
        consulta = consulta.filter(promocao_vigente)
    if ordenacao == "recentes":
        # Só o que já saiu: pré-vendas com data futura não são "lançamentos".
        consulta = consulta.filter(ConsoleJogo.data_lancamento <= datetime.now(timezone.utc).date())

    total = consulta.count()
    jogos = consulta.order_by(*ordem).offset((pagina - 1) * por_pagina).limit(por_pagina).all()

    return {
        "total": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
        "total_paginas": max(1, -(-total // por_pagina)),
        "totais_plataforma": totais_plataforma,
        "jogos": [_resumo_jogo(jogo) for jogo in jogos],
    }


def _montar_vitrine(db):
    agora = datetime.now(timezone.utc)
    hoje = agora.date()
    promocao_vigente = _filtro_promocao_vigente()

    def secao(*filtros, ordem=None):
        jogos = (
            _consulta_base(db)
            .filter(*filtros)
            .order_by(*(ordem or _ordem_relevancia()))
            .limit(LIMITE_SECAO_VITRINE)
            .all()
        )
        return [_resumo_jogo(jogo) for jogo in jogos]

    return {
        # Promoções dos jogos mais relevantes da loja (não só os maiores descontos,
        # que costumam ser de jogos pouco conhecidos).
        "promocoes": secao(promocao_vigente, ConsoleJogo.posicao_loja.isnot(None)),
        "lancamentos": secao(
            ConsoleJogo.data_lancamento <= hoje,
            ConsoleJogo.data_lancamento >= hoje - timedelta(days=DIAS_LANCAMENTO_RECENTE),
        ),
        "assinantes": secao(
            or_(ConsoleJogo.preco_assinante.isnot(None), ConsoleJogo.incluso_assinatura.is_(True)),
            ConsoleJogo.posicao_loja.isnot(None),
        ),
        "terminando": secao(
            promocao_vigente,
            ConsoleJogo.promocao_fim <= agora + timedelta(hours=HORAS_PROMOCAO_TERMINANDO),
            ordem=[ConsoleJogo.promocao_fim.asc(), *_ordem_relevancia()],
        ),
    }


@router.get("/vitrine")
def vitrine_console(db: Session = Depends(get_db)):
    """Seções de console da página inicial e sugestões da página de previsões."""
    with _trava_vitrine:
        if _cache_vitrine["dados"] is not None and time.monotonic() - _cache_vitrine["em"] < _CACHE_VITRINE_SEGUNDOS:
            return _cache_vitrine["dados"]
    dados = _montar_vitrine(db)
    with _trava_vitrine:
        _cache_vitrine.update(dados=dados, em=time.monotonic())
    return dados


@router.get("/jogos/{jogo_id}")
def detalhar_jogo_console(jogo_id: int, db: Session = Depends(get_db)):
    jogo = db.query(ConsoleJogo).filter(ConsoleJogo.id == jogo_id, ConsoleJogo.ativo.is_(True)).first()
    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado.")

    edicoes = (
        db.query(ConsoleEdicao)
        .filter(ConsoleEdicao.console_jogo_id == jogo.id, ConsoleEdicao.ativo.is_(True))
        .order_by(ConsoleEdicao.preco_atual.asc().nullslast(), ConsoleEdicao.nome.asc())
        .all()
    )

    db.execute(text("UPDATE console_jogos SET visualizacoes = visualizacoes + 1 WHERE id = :id"), {"id": jogo.id})
    db.commit()

    def edicao_json(edicao):
        em_promocao = bool(edicao.desconto) and _promocao_vigente(edicao.promocao_fim)
        return {
            "id": edicao.id,
            "nome": edicao.nome,
            "tipo": edicao.tipo,
            "plataformas": edicao.plataformas or [],
            "principal": edicao.id_loja == jogo.edicao_principal_id,
            "preco_atual": _numero(edicao.preco_atual if em_promocao or not edicao.desconto else edicao.preco_base),
            "preco_base": _numero(edicao.preco_base),
            "desconto": edicao.desconto if em_promocao else 0,
            "promocao_fim": edicao.promocao_fim.isoformat() if em_promocao and edicao.promocao_fim else None,
            "preco_assinante": _numero(edicao.preco_assinante),
            "incluso_assinatura": edicao.incluso_assinatura,
            "gratuito": edicao.gratuito,
        }

    return {
        **_resumo_jogo(jogo),
        "loja": "PlayStation Store",
        "url_loja": jogo.url_loja,
        "imagem_banner": jogo.imagem_banner,
        "generos": jogo.generos or [],
        "classificacao_indicativa": jogo.classificacao_indicativa,
        "descricao": jogo.descricao,
        "preco_atualizado_em": jogo.preco_atualizado_em.isoformat() if jogo.preco_atualizado_em else None,
        "edicoes": [edicao_json(edicao) for edicao in edicoes],
    }


@router.get("/jogos/{jogo_id}/historico")
def historico_jogo_console(jogo_id: int, edicao_id: int | None = None, db: Session = Depends(get_db)):
    """Histórico de preço de uma edição (a principal, se nenhuma for informada).

    Os registros seguem o formato do histórico de PC (/api/jogos/{id}/historico),
    para que a análise da página de previsões funcione igual nas duas áreas.
    Cada registro marca uma mudança de preço ou de promoção; o preço vale até o
    registro seguinte.
    """
    jogo = db.query(ConsoleJogo).filter(ConsoleJogo.id == jogo_id).first()
    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado.")

    edicoes = db.query(ConsoleEdicao).filter(ConsoleEdicao.console_jogo_id == jogo.id)
    edicao = (
        edicoes.filter(ConsoleEdicao.id == edicao_id).first()
        if edicao_id
        else edicoes.filter(ConsoleEdicao.id_loja == jogo.edicao_principal_id).first()
    )
    if not edicao:
        return {"edicao_id": None, "edicao_nome": None, "registros": []}

    registros = (
        db.query(ConsoleHistoricoPreco)
        .filter(ConsoleHistoricoPreco.edicao_id == edicao.id)
        .order_by(ConsoleHistoricoPreco.data_coleta.asc(), ConsoleHistoricoPreco.id.asc())
        .all()
    )
    return {
        "edicao_id": edicao.id,
        "edicao_nome": edicao.nome,
        "registros": [
            {
                "plataforma": "PlayStation",
                "data_coleta": registro.data_coleta.isoformat(),
                "preco_atual": _numero(registro.preco_atual),
                "preco_sem_desconto": _numero(registro.preco_base),
                "desconto": registro.desconto or 0,
                "preco_assinante": _numero(registro.preco_assinante),
                "promocao_inicio": None,
                "promocao_fim": registro.promocao_fim.isoformat() if registro.promocao_fim else None,
            }
            for registro in registros
        ],
    }
