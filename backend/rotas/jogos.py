"""
Módulo de rotas para consulta de jogos.

Este módulo define os endpoints da API para listar jogos
e obter detalhes de um jogo específico.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from datetime import datetime, timezone
import logging
import requests
import threading
import time
from types import SimpleNamespace
from sqlalchemy import case, func, or_, text
from sqlalchemy.orm import Session
from ..banco_dados import SessionLocal, get_db
from ..modelos import Jogo, HistoricoPreco, AuditoriaConteudo, Usuario, NotificacaoUsuario
from ..seguranca.autenticacao import obter_admin_atual, obter_usuario_atual
from ..coletores.steam_coletor import SteamColetor
from ..servicos.busca_jogos import filtro_nome, nome_busca_sql, palavras_busca
from ..servicos.promocoes import em_promocao, estado_promocao, estados_promocao, jogos_em_promocao
from ..servicos.precos_atuais import garantir_precos_recentes, precos_atuais

EGDATA_SEARCH_URL = "https://api.egdata.app/search/v2/search"
EGDATA_COUNTRY = "BR"
EGDATA_LOCALE = "pt-BR"


router = APIRouter(prefix="/api/jogos", tags=["jogos"])

# Quantidade máxima de jogos por seção da página inicial.
LIMITE_SECAO_INICIAL = 12

# Métricas simples de desempenho da listagem, expostas apenas a administradores.
_diagnostico_rotas_jogos = {
    "listar_jogos": {"chamadas": 0, "etapas": {}},
}



def _normalizar_plataforma(plataforma):
    """
    Normaliza os nomes das plataformas usados no histórico.

    O histórico da Epic pode estar gravado como "Epic",
    enquanto versões da API podem procurar "Epic Games".
    Todos esses formatos passam a ser tratados como a mesma plataforma.
    """
    valor = (plataforma or "").strip().lower()

    if valor == "steam":
        return "steam"

    if valor in {"epic", "epic games", "epic games store"}:
        return "epic"

    return valor


def _jogo_visivel_catalogo():
    """
    Define quais jogos podem aparecer nas rotas públicas do catálogo.

    Regra geral de preço:
    - O jogo precisa ter preco_base_steam OU preco_base_epic preenchido.
    - Zero é um valor válido (por exemplo, jogo gratuito); apenas NULL conta
      como ausência de valor-base.

    Para jogos exclusivamente Steam (sem Epic ou com o marcador
    EXCLUSIVO_STEAM), a disponibilidade regional da Steam também é respeitada:
    - NULL: ainda não processado, continua visível se houver valor-base;
    - DISPONIVEL / GRATUITO: visível se houver valor-base;
    - INDISPONIVEL / INDETERMINADO / EM_BREVE (não lançado): oculto.

    Jogos com Epic não dependem do status regional da Steam, mas ainda precisam
    ter valor-base em pelo menos uma das lojas.
    """
    jogo_somente_steam = (
        Jogo.epic_id.is_(None)
        | (Jogo.epic_id == "EXCLUSIVO_STEAM")
    )

    steam_status_valido = (
        Jogo.steam_disponibilidade_br.is_(None)
        | Jogo.steam_disponibilidade_br.in_(["DISPONIVEL", "GRATUITO"])
    )

    tem_preco_base = (
        Jogo.preco_base_steam.isnot(None)
        | Jogo.preco_base_epic.isnot(None)
    )

    return ((~jogo_somente_steam) | steam_status_valido) & tem_preco_base


@router.get("/sugestoes")
def sugerir_jogos_cabecalho(
    busca: str = "",
    db: Session = Depends(get_db),
):
    """
    Busca rápida e enxuta para o autocomplete do cabeçalho.

    Retorna no máximo seis jogos e somente os campos usados pelas sugestões.
    A pesquisa usa trigramas via índice PostgreSQL quando instalado; não faz
    COUNT, paginação do catálogo, consultas de histórico ou carregamento ORM
    de todos os campos do jogo.
    """
    termo = " ".join((busca or "").strip().lower().split())
    if len(termo) < 3:
        return []

    padrao = f"%{termo}%"
    prefixo = f"{termo}%"
    # Sem acentos, símbolos e pontuação ("far cry 6" acha "Far Cry® 6").
    condicao_nome = filtro_nome(termo)
    if condicao_nome is not None:
        comeca_com = nome_busca_sql().like(" ".join(palavras_busca(termo)) + "%")
    else:
        condicao_nome = func.lower(Jogo.nome).like(padrao)
        comeca_com = func.lower(Jogo.nome).like(prefixo)

    resultados = (
        db.query(
            Jogo.id,
            Jogo.nome,
            Jogo.url_imagem_steam,
            Jogo.url_imagem_epic,
            Jogo.steam_id,
        )
        .outerjoin(AuditoriaConteudo, AuditoriaConteudo.jogo_id == Jogo.id)
        .filter(
            ~AuditoriaConteudo.status.in_(["pendente", "excluido"])
            | AuditoriaConteudo.id.is_(None)
        )
        .filter(_jogo_visivel_catalogo())
        .filter(condicao_nome)
        .order_by(
            case((comeca_com, 0), else_=1),
            Jogo.nome.asc(),
            Jogo.id.asc(),
        )
        .limit(6)
        .all()
    )

    return [
        {
            "id": jogo.id,
            "nome": jogo.nome,
            "url_imagem_steam": jogo.url_imagem_steam,
            "url_imagem_epic": jogo.url_imagem_epic,
            "steam_id": jogo.steam_id,
        }
        for jogo in resultados
    ]


@router.get("/")
# Esta rota usa SQLAlchemy síncrono; deve ser função síncrona (def) para
# o FastAPI executá-la no thread pool, sem bloquear o event loop inteiro.
def listar_jogos(
    pagina: int = 1,
    por_pagina: int = 20,
    busca: str = "",
    filtro: str = "todos",
    ordenacao: str = "mais-vistos",
    origem: str = "",
    loja: str = "",
    preco: str = "",
    legado: bool = False,
    db: Session = Depends(get_db),
):
    """
    Lista o catálogo de forma paginada.

    Importante: para ordenações simples (nome, Steam, Epic e grátis), não
    montamos as subconsultas de histórico de todo o catálogo. Os históricos
    são consultados somente depois que os 20 jogos da página foram definidos.
    Isso evita que uma página simples tenha de varrer ~190 mil jogos/históricos.

    Filtros combináveis (usados pelo catálogo):
    - origem: todos | brasileiros
    - loja: todas | steam | epic | ambas
    - preco: qualquer | promocao | gratis | ate-20 | ate-50
    O parâmetro antigo `filtro` continua aceito e é convertido para eles.
    """
    inicio = time.perf_counter()

    pagina = max(1, pagina)
    por_pagina = min(max(1, por_pagina), 100)
    busca = (busca or "").strip()
    filtro = filtro if filtro in {"brasileiros", "todos", "steam", "epic", "desconto", "gratis"} else "todos"
    ordenacao = ordenacao if ordenacao in {"nome", "menor-preco", "maior-preco", "desconto", "mais-vistos"} else "mais-vistos"

    # Converte o filtro antigo (escolha única) para os filtros combináveis.
    origem = origem or ("brasileiros" if filtro == "brasileiros" else "todos")
    loja = loja or (filtro if filtro in {"steam", "epic"} else "todas")
    preco = preco or {"desconto": "promocao", "gratis": "gratis"}.get(filtro, "qualquer")
    origem = origem if origem in {"todos", "brasileiros"} else "todos"
    loja = loja if loja in {"todas", "steam", "epic", "ambas"} else "todas"
    preco = preco if preco in {"qualquer", "promocao", "gratis", "ate-20", "ate-50"} else "qualquer"

    # Regra de visibilidade atual da curadoria Epic.
    query_base = (
        db.query(Jogo)
        .outerjoin(AuditoriaConteudo, AuditoriaConteudo.jogo_id == Jogo.id)
        .filter(
            ~AuditoriaConteudo.status.in_(["pendente", "excluido"])
            | (AuditoriaConteudo.id.is_(None))
        )
        .filter(_jogo_visivel_catalogo())
    )

    if origem == "brasileiros":
        # A classificação é pré-calculada e mantida no banco.
        # Isso evita recalcular a correspondência com estudios_brasileiros
        # tanto na contagem quanto na consulta paginada.
        query_base = query_base.filter(Jogo.eh_brasileiro.is_(True))

    if busca:
        termo_busca = f"%{' '.join(busca.lower().split())}%"
        # Nome sem acentos, símbolos e pontuação; estúdio e publicadora por trecho, como antes.
        condicao_nome = filtro_nome(busca)
        if condicao_nome is None:
            condicao_nome = func.lower(Jogo.nome).like(termo_busca)
        query_base = query_base.filter(
            or_(
                condicao_nome,
                func.lower(Jogo.desenvolvedor).like(termo_busca),
                func.lower(Jogo.publicadora).like(termo_busca),
            )
        )

    tem_steam = Jogo.steam_id.isnot(None)
    tem_epic = Jogo.epic_id.isnot(None) & (Jogo.epic_id != "EXCLUSIVO_STEAM")
    if loja == "steam":
        query_base = query_base.filter(tem_steam)
    elif loja == "epic":
        query_base = query_base.filter(tem_epic)
    elif loja == "ambas":
        query_base = query_base.filter(tem_steam, tem_epic)

    if preco == "gratis":
        query_base = query_base.filter(
            or_(
                Jogo.steam_is_free.is_(True),
                func.lower(func.coalesce(Jogo.genero, "")).like("%grátis para jogar%"),
            )
        )
    elif preco == "promocao":
        # Mesma regra de promoção usada no restante do site.
        query_base = query_base.filter(Jogo.id.in_(list(jogos_em_promocao(db)) or [0]))

    # ------------------------------------------------------------------
    # Modo legado: somente páginas que realmente precisam do catálogo
    # inteiro (atualmente Ofertas). O endpoint paginado normal não passa
    # por este caminho.
    # ------------------------------------------------------------------
    if legado:
        jogos = query_base.order_by(Jogo.nome.asc()).all()
        jogo_ids = [jogo.id for jogo in jogos]

        ultimos_dados = {}
        if jogo_ids:
            ultima_data_legado = (
                db.query(
                    HistoricoPreco.jogo_id.label("jogo_id"),
                    HistoricoPreco.plataforma.label("plataforma"),
                    func.max(HistoricoPreco.data_coleta).label("ultima_data"),
                )
                .filter(HistoricoPreco.jogo_id.in_(jogo_ids))
                .group_by(HistoricoPreco.jogo_id, HistoricoPreco.plataforma)
                .subquery()
            )

            registros = (
                db.query(HistoricoPreco)
                .join(
                    ultima_data_legado,
                    (HistoricoPreco.jogo_id == ultima_data_legado.c.jogo_id)
                    & (HistoricoPreco.plataforma == ultima_data_legado.c.plataforma)
                    & (HistoricoPreco.data_coleta == ultima_data_legado.c.ultima_data),
                )
                .filter(HistoricoPreco.jogo_id.in_(jogo_ids))
                .all()
            )

            for registro in registros:
                chave = (registro.jogo_id, _normalizar_plataforma(registro.plataforma))
                ultimos_dados[chave] = {
                    "desconto": registro.desconto or 0,
                    "preco_atual": float(registro.preco_atual)
                    if registro.preco_atual is not None
                    else None,
                }

        return [
            {
                "id": jogo.id,
                "nome": jogo.nome,
                "jogo_base_id": jogo.jogo_base_id,
                "steam_id": jogo.steam_id,
                "epic_id": jogo.epic_id,
                "desenvolvedor": jogo.desenvolvedor,
                "publicadora": jogo.publicadora,
                "genero": jogo.genero,
                "preco_base_steam": float(jogo.preco_base_steam) if jogo.preco_base_steam is not None else None,
                "preco_base_epic": float(jogo.preco_base_epic) if jogo.preco_base_epic is not None else None,
                "url_steam": jogo.url_steam,
                "url_epic": jogo.url_epic,
                "url_imagem_steam": jogo.url_imagem_steam,
                "url_imagem_epic": jogo.url_imagem_epic,
                "preco_atual_steam": ultimos_dados.get((jogo.id, "steam"), {}).get("preco_atual"),
                "preco_atual_epic": ultimos_dados.get((jogo.id, "epic"), {}).get("preco_atual"),
                "desconto_steam": ultimos_dados.get((jogo.id, "steam"), {}).get("desconto", 0),
                "desconto_epic": ultimos_dados.get((jogo.id, "epic"), {}).get("desconto", 0),
                "visualizacoes": jogo.visualizacoes,
            }
            for jogo in jogos
        ]

    # ------------------------------------------------------------------
    # Paginação normal.
    # Só precisamos das subconsultas de preço quando o filtro/ordenação
    # realmente depende de preço/desconto.
    # ------------------------------------------------------------------
    precisa_preco = preco in {"ate-20", "ate-50"} or ordenacao in {
        "desconto",
        "menor-preco",
        "maior-preco",
    }

    steam_preco = None
    epic_preco = None

    if precisa_preco:
        # Preço atual por loja vem da visão materializada (ver servicos/precos_atuais.py).
        garantir_precos_recentes()
        query_base = query_base.outerjoin(precos_atuais, precos_atuais.c.jogo_id == Jogo.id)
        steam_preco = SimpleNamespace(c=SimpleNamespace(
            preco=precos_atuais.c.preco_steam, desconto=precos_atuais.c.desconto_steam))
        epic_preco = SimpleNamespace(c=SimpleNamespace(
            preco=precos_atuais.c.preco_epic, desconto=precos_atuais.c.desconto_epic))

        desconto_steam = func.coalesce(steam_preco.c.desconto, 0)
        desconto_epic = func.coalesce(epic_preco.c.desconto, 0)
        maior_desconto = func.greatest(desconto_steam, desconto_epic)

        if preco in {"ate-20", "ate-50"}:
            limite = 20 if preco == "ate-20" else 50
            menor_preco_atual = func.least(
                func.coalesce(steam_preco.c.preco, Jogo.preco_base_steam, 999999999),
                func.coalesce(epic_preco.c.preco, Jogo.preco_base_epic, 999999999),
            )
            query_base = query_base.filter(menor_preco_atual <= limite)

        if ordenacao == "desconto":
            query_base = query_base.order_by(
                maior_desconto.desc(), Jogo.nome.asc()
            )
        elif ordenacao == "menor-preco":
            menor_preco = func.least(
                func.coalesce(steam_preco.c.preco, 999999999),
                func.coalesce(epic_preco.c.preco, 999999999),
            )
            query_base = query_base.order_by(
                menor_preco.asc(), Jogo.nome.asc()
            )
        elif ordenacao == "maior-preco":
            maior_preco = func.greatest(
                func.coalesce(steam_preco.c.preco, -1),
                func.coalesce(epic_preco.c.preco, -1),
            )
            query_base = query_base.order_by(
                maior_preco.desc(), Jogo.nome.asc()
            )
        elif ordenacao == "mais-vistos":
            query_base = query_base.order_by(
                Jogo.visualizacoes.desc(), Jogo.id.asc()
            )
        else:
            query_base = query_base.order_by(Jogo.nome.asc())
    else:
        if ordenacao == "mais-vistos":
            query_base = query_base.order_by(
                Jogo.visualizacoes.desc(), Jogo.id.asc()
            )
        else:
            query_base = query_base.order_by(Jogo.nome.asc())

    total = query_base.count()
    total_paginas = max(1, (total + por_pagina - 1) // por_pagina)
    pagina = min(pagina, total_paginas)

    jogos = (
        query_base
        .offset((pagina - 1) * por_pagina)
        .limit(por_pagina)
        .all()
    )

    # Depois de escolher os 20 jogos, busca somente seus últimos históricos.
    jogo_ids = [jogo.id for jogo in jogos]
    ultimos_dados = {}

    if jogo_ids:
        ultima_data_pagina = (
            db.query(
                HistoricoPreco.jogo_id.label("jogo_id"),
                HistoricoPreco.plataforma.label("plataforma"),
                func.max(HistoricoPreco.data_coleta).label("ultima_data"),
            )
            .filter(HistoricoPreco.jogo_id.in_(jogo_ids))
            .group_by(HistoricoPreco.jogo_id, HistoricoPreco.plataforma)
            .subquery()
        )

        registros = (
            db.query(HistoricoPreco)
            .join(
                ultima_data_pagina,
                (HistoricoPreco.jogo_id == ultima_data_pagina.c.jogo_id)
                & (HistoricoPreco.plataforma == ultima_data_pagina.c.plataforma)
                & (HistoricoPreco.data_coleta == ultima_data_pagina.c.ultima_data),
            )
            .filter(HistoricoPreco.jogo_id.in_(jogo_ids))
            .all()
        )

        for registro in registros:
            chave = (registro.jogo_id, _normalizar_plataforma(registro.plataforma))
            ultimos_dados[chave] = {
                "desconto": registro.desconto or 0,
                "preco_atual": float(registro.preco_atual)
                if registro.preco_atual is not None
                else None,
            }

    resposta = [
        {
            "id": jogo.id,
            "nome": jogo.nome,
            "jogo_base_id": jogo.jogo_base_id,
            "steam_id": jogo.steam_id,
            "epic_id": jogo.epic_id,
            "desenvolvedor": jogo.desenvolvedor,
            "publicadora": jogo.publicadora,
            "genero": jogo.genero,
            "preco_base_steam": float(jogo.preco_base_steam) if jogo.preco_base_steam is not None else None,
            "preco_base_epic": float(jogo.preco_base_epic) if jogo.preco_base_epic is not None else None,
            "url_steam": jogo.url_steam,
            "url_epic": jogo.url_epic,
            "url_imagem_steam": jogo.url_imagem_steam,
            "url_imagem_epic": jogo.url_imagem_epic,
            "preco_atual_steam": ultimos_dados.get((jogo.id, "steam"), {}).get("preco_atual"),
            "preco_atual_epic": ultimos_dados.get((jogo.id, "epic"), {}).get("preco_atual"),
            "desconto_steam": ultimos_dados.get((jogo.id, "steam"), {}).get("desconto", 0),
            "desconto_epic": ultimos_dados.get((jogo.id, "epic"), {}).get("desconto", 0),
            "visualizacoes": jogo.visualizacoes,
            "eh_brasileiro": bool(jogo.eh_brasileiro),
        }
        for jogo in jogos
    ]

    _diagnostico_rotas_jogos["listar_jogos"]["chamadas"] += 1
    _diagnostico_rotas_jogos["listar_jogos"]["etapas"] = {
        "total": round((time.perf_counter() - inicio) * 1000, 2),
        "total_registros": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
    }

    return {
        "jogos": resposta,
        "total": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
        "total_paginas": total_paginas,
        "filtros": {"origem": origem, "loja": loja, "preco": preco, "ordenacao": ordenacao},
    }


@router.get("/diagnostico/performance")
async def diagnostico_performance(_admin: Usuario = Depends(obter_admin_atual)):
    """Métricas de tempo da listagem de jogos (somente administradores)."""
    return _diagnostico_rotas_jogos


@router.get("/{jogo_id}/historico")
def obter_historico_jogo(jogo_id: int, db: Session = Depends(get_db)):
    """
    Obtém o histórico de preços de um jogo.
    """
    jogo = (
        db.query(Jogo)
        .filter(Jogo.id == jogo_id)
        .filter(_jogo_visivel_catalogo())
        .first()
    )

    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado")

    historico = (
        db.query(HistoricoPreco)
        .filter(HistoricoPreco.jogo_id == jogo_id)
        .order_by(HistoricoPreco.data_coleta.asc())
        .all()
    )

    return [
        {
            "id": registro.id,
            "jogo_id": registro.jogo_id,
            "nome_jogo": registro.nome_jogo,
            "plataforma": registro.plataforma,
            "preco_atual": float(registro.preco_atual) if registro.preco_atual is not None else None,
            "preco_sem_desconto": float(registro.preco_sem_desconto) if registro.preco_sem_desconto is not None else None,
            "desconto": registro.desconto or 0,
            "data_coleta": registro.data_coleta.isoformat() if registro.data_coleta else None,

            # Dados da promoção
            "promocao_id": registro.promocao_id,
            "promocao_nome": registro.promocao_nome,
            "promocao_tipo": registro.promocao_tipo,
            "promocao_inicio": (
                registro.promocao_inicio.isoformat()
                if registro.promocao_inicio
                else None
            ),
            "promocao_fim": (
                registro.promocao_fim.isoformat()
                if registro.promocao_fim
                else None
            ),
        }
        for registro in historico
    ]


@router.get("/{jogo_id}/midia")
def obter_midia_jogo(jogo_id: int, db: Session = Depends(get_db)):
    """
    Obtém mídia das lojas diretamente, sem salvar imagens no banco.

    Quando o registro consultado não possui mídia própria, usa o
    jogo_base_id como fallback. Isso permite que edições como Deluxe,
    Gold etc. reutilizem a galeria do jogo-base quando a loja não
    disponibilizar uma galeria específica para a edição.
    """
    jogo = (
        db.query(Jogo)
        .filter(Jogo.id == jogo_id)
        .filter(_jogo_visivel_catalogo())
        .first()
    )

    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado")

    jogo_base = None
    if jogo.jogo_base_id:
        jogo_base = db.query(Jogo).filter(Jogo.id == jogo.jogo_base_id).first()

    screenshots = []
    videos = []
    epic_imagens = []

    def buscar_midia_steam(steam_id, identificador):
        """Busca screenshots e vídeos da Steam para um App ID."""
        if not steam_id:
            return [], []

        url_steam = (
            "https://store.steampowered.com/api/appdetails"
            f"?appids={steam_id}&l=portuguese&cc=br"
        )

        try:
            resposta = requests.get(url_steam, timeout=15)
            resposta.raise_for_status()
            dados = resposta.json()

            dados_brutos = next(iter(dados.values()), None)

            if not dados_brutos or not dados_brutos.get("success", False):
                return [], []

            dados_jogo = dados_brutos.get("data") or {}

            screenshots = [
                {
                    "id": imagem.get("id"),
                    "thumbnail": imagem.get("path_thumbnail"),
                    "url": imagem.get("path_full"),
                }
                for imagem in dados_jogo.get("screenshots", [])
                if imagem.get("path_full")
            ]

            videos = [
                {
                    "id": video.get("id"),
                    "nome": video.get("name"),
                    "thumbnail": video.get("thumbnail"),
                    "webm": video.get("webm", {}),
                    "mp4": video.get("mp4", {}),
                    "destaque": video.get("highlight", False),
                }
                for video in dados_jogo.get("movies", [])
                if video.get("thumbnail")
            ]

            return screenshots, videos

        except requests.exceptions.Timeout:
            print(f"Timeout ao buscar mídia da Steam para o jogo {identificador}")
        except requests.exceptions.RequestException as erro:
            print(
                f"Erro de conexão ao buscar mídia da Steam para o jogo "
                f"{identificador}: {erro}"
            )
        except Exception as erro:
            print(
                f"Erro inesperado ao buscar mídia da Steam para o jogo "
                f"{identificador}: {erro}"
            )

        return [], []

    def normalizar(valor):
        return " ".join(str(valor or "").strip().lower().split())

    def corresponde_epic_id(oferta, epic_id_normalizado):
        if not epic_id_normalizado:
            return False

        candidatos = [
            oferta.get("productSlug"),
            oferta.get("urlSlug"),
            oferta.get("slug"),
            oferta.get("url"),
        ]

        return any(
            epic_id_normalizado == normalizar(candidato)
            or epic_id_normalizado in normalizar(candidato)
            for candidato in candidatos
            if candidato
        )

    def buscar_midia_epic(jogo_consulta):
        """Busca a galeria Epic de um registro específico."""
        if not jogo_consulta or not (jogo_consulta.epic_id or jogo_consulta.nome):
            return []

        titulo_jogo = normalizar(jogo_consulta.nome)
        epic_id_normalizado = normalizar(jogo_consulta.epic_id)
        ofertas_encontradas = []

        try:
            # Uma página da Epic pode representar um BASE_GAME ou uma EDITION.
            for tipo_oferta in ("BASE_GAME", "EDITION"):
                # A EGDATA só aceita a busca por GET (o POST vira um 303 para o GET)
                # e, sem chave, no máximo 28 ofertas por página.
                resposta_epic = requests.get(
                    EGDATA_SEARCH_URL,
                    params={
                        "country": EGDATA_COUNTRY,
                        "locale": EGDATA_LOCALE,
                        "title": jogo_consulta.nome,
                        "offerType": tipo_oferta,
                        "page": 1,
                        "limit": 20,
                    },
                    timeout=15,
                )
                resposta_epic.raise_for_status()

                dados_epic = resposta_epic.json()
                ofertas_encontradas.extend(dados_epic.get("offers") or [])

            # Prioridade para o identificador persistido.
            oferta = next(
                (
                    item
                    for item in ofertas_encontradas
                    if corresponde_epic_id(item, epic_id_normalizado)
                ),
                None,
            )

            # Depois, título exato.
            if oferta is None:
                oferta = next(
                    (
                        item
                        for item in ofertas_encontradas
                        if normalizar(item.get("title")) == titulo_jogo
                    ),
                    None,
                )

            # Último recurso: título parcialmente correspondente.
            if oferta is None and titulo_jogo:
                oferta = next(
                    (
                        item
                        for item in ofertas_encontradas
                        if titulo_jogo in normalizar(item.get("title"))
                        or normalizar(item.get("title")) in titulo_jogo
                    ),
                    None,
                )

            if not oferta:
                return []

            imagens = oferta.get("keyImages") or []

            imagens_galeria = [
                imagem
                for imagem in imagens
                if isinstance(imagem, dict)
                and imagem.get("url")
                and imagem.get("type") == "featuredMedia"
            ]

            if not imagens_galeria:
                imagens_galeria = [
                    imagem
                    for imagem in imagens
                    if isinstance(imagem, dict)
                    and imagem.get("url")
                    and imagem.get("type") == "GalleryImage"
                ]

            resultado = [
                {
                    "id": f"epic-{indice}",
                    "thumbnail": imagem.get("url"),
                    "url": imagem.get("url"),
                    "type": imagem.get("type"),
                }
                for indice, imagem in enumerate(imagens_galeria)
            ]

            if resultado:
                print(
                    f"Mídia Epic encontrada para {jogo_consulta.nome}: "
                    f"{len(resultado)} imagens | "
                    f"tipo={oferta.get('offerType')} | "
                    f"oferta={oferta.get('title')}"
                )

            return resultado

        except requests.exceptions.Timeout:
            print(
                f"Timeout ao buscar mídia da Epic para o jogo "
                f"{jogo_consulta.id}"
            )
        except requests.exceptions.RequestException as erro:
            print(
                f"Erro de conexão ao buscar mídia da Epic para o jogo "
                f"{jogo_consulta.id}: {erro}"
            )
        except Exception as erro:
            print(
                f"Erro inesperado ao buscar mídia da Epic para o jogo "
                f"{jogo_consulta.id}: {erro}"
            )

        return []

    # ---------------------------------------------------------
    # STEAM
    # ---------------------------------------------------------
    screenshots, videos = buscar_midia_steam(
        jogo.steam_id,
        jogo_id,
    )

    # Fallback: se a edição não possui mídia Steam própria,
    # usa o jogo-base relacionado.
    if jogo_base and not screenshots and not videos:
        screenshots, videos = buscar_midia_steam(
            jogo_base.steam_id,
            jogo_base.id,
        )

        if screenshots or videos:
            print(
                f"Mídia Steam do jogo {jogo_id} obtida por fallback "
                f"do jogo-base {jogo_base.id}"
            )

    # ---------------------------------------------------------
    # EPIC / EGDATA
    # ---------------------------------------------------------
    epic_imagens = buscar_midia_epic(jogo)

    # Fallback: se a edição não possui galeria própria,
    # usa a galeria do jogo-base relacionado.
    if jogo_base and not epic_imagens:
        epic_imagens = buscar_midia_epic(jogo_base)

        if epic_imagens:
            print(
                f"Mídia Epic do jogo {jogo_id} obtida por fallback "
                f"do jogo-base {jogo_base.id}"
            )

    return {
        "screenshots": screenshots,
        "videos": videos,
        "epic_images": epic_imagens,
    }


# ---------------------------------------------------------------------------
# Vitrine inicial: uma única tabela de curadoria e uma escolha temporária
# por usuário. O ranking popular reaproveita Jogo.visualizacoes.
# ---------------------------------------------------------------------------
class RecomendacaoVitrinePayload(BaseModel):
    jogo_id: int


def _jogo_em_promocao(db: Session, jogo_id: int, agora=None) -> bool:
    """Atalho para a regra única de promoção (backend/servicos/promocoes.py)."""
    return em_promocao(db, jogo_id, agora)


def _vitrine_status_promocao(db: Session, jogo_id: int, agora=None) -> str:
    return estado_promocao(db, jogo_id, agora)


def _precos_atuais_vitrine(db: Session, jogos):
    """Busca em lote os preços mais recentes de cada loja para os jogos da vitrine."""
    jogo_ids = list({jogo.id for jogo in jogos})
    if not jogo_ids:
        return {}

    ultima_data = (
        db.query(
            HistoricoPreco.jogo_id.label("jogo_id"),
            HistoricoPreco.plataforma.label("plataforma"),
            func.max(HistoricoPreco.data_coleta).label("ultima_data"),
        )
        .filter(HistoricoPreco.jogo_id.in_(jogo_ids))
        .group_by(HistoricoPreco.jogo_id, HistoricoPreco.plataforma)
        .subquery()
    )
    registros = (
        db.query(HistoricoPreco)
        .join(
            ultima_data,
            (HistoricoPreco.jogo_id == ultima_data.c.jogo_id)
            & (HistoricoPreco.plataforma == ultima_data.c.plataforma)
            & (HistoricoPreco.data_coleta == ultima_data.c.ultima_data),
        )
        .filter(HistoricoPreco.jogo_id.in_(jogo_ids))
        .all()
    )

    resultado = {}
    for registro in registros:
        plataforma = _normalizar_plataforma(registro.plataforma)
        if plataforma not in {"steam", "epic"}:
            continue
        fim = registro.promocao_fim
        if fim is not None and fim.tzinfo is None:
            fim = fim.replace(tzinfo=timezone.utc)
        resultado.setdefault(registro.jogo_id, {})[plataforma] = {
            "preco_atual": float(registro.preco_atual)
            if registro.preco_atual is not None else None,
            "desconto": registro.desconto or 0,
            "promocao_fim": fim if fim and fim > datetime.now(timezone.utc) and (registro.desconto or 0) > 0 else None,
        }
    return resultado


def _formatar_preco_vitrine(preco):
    if preco is None:
        return "—"
    if float(preco) == 0:
        return "Grátis"
    return f"R$ {float(preco):.2f}".replace(".", ",")


def _serializar_jogo_vitrine(jogo, precos_historico=None):
    precos_historico = precos_historico or {}
    steam = precos_historico.get("steam", {})
    epic = precos_historico.get("epic", {})
    preco_steam = steam.get("preco_atual")
    preco_epic = epic.get("preco_atual")

    # Se o histórico não tiver preço atual, mantém o preço-base como fallback.
    if preco_steam is None:
        preco_steam = float(jogo.preco_base_steam) if jogo.preco_base_steam is not None else None
    if preco_epic is None:
        preco_epic = float(jogo.preco_base_epic) if jogo.preco_base_epic is not None else None

    return {
        "id": jogo.id,
        "nome": jogo.nome,
        "imagem": jogo.url_imagem_steam or jogo.url_imagem_epic or (
            f"https://cdn.akamai.steamstatic.com/steam/apps/{jogo.steam_id}/header.jpg"
            if jogo.steam_id else ""
        ),
        "steam": _formatar_preco_vitrine(preco_steam),
        "epic": _formatar_preco_vitrine(preco_epic),
        "desconto": max(int(steam.get("desconto", 0) or 0), int(epic.get("desconto", 0) or 0)),
        "desconto_steam": int(steam.get("desconto", 0) or 0),
        "desconto_epic": int(epic.get("desconto", 0) or 0),
        "preco_steam": preco_steam,
        "preco_epic": preco_epic,
        "promocao_fim": min(
            (fim for fim in (steam.get("promocao_fim"), epic.get("promocao_fim")) if fim),
            default=None,
        ),
        "visualizacoes": jogo.visualizacoes or 0,
        "desenvolvedor": (jogo.desenvolvedor or "").split(",")[0].strip() or None,
        "genero": (jogo.genero or "").split(",")[0].strip() or None,
        "metacritic": jogo.steam_metacritic_score,
    }


def _consulta_catalogo_visivel(db: Session):
    """Jogos que aparecem no catálogo público (sem fila de auditoria nem exclusão)."""
    return (
        db.query(Jogo)
        .outerjoin(AuditoriaConteudo, AuditoriaConteudo.jogo_id == Jogo.id)
        .filter(
            (AuditoriaConteudo.id.is_(None))
            | (~AuditoriaConteudo.status.in_(["pendente", "excluido"]))
        )
        .filter(_jogo_visivel_catalogo())
    )


# Publicadoras conhecidas do público; ajudam a escolher ofertas que as pessoas procuram.
PUBLICADORAS_RELEVANTES = (
    "ubisoft", "2k", "sega", "rockstar", "capcom", "square enix", "bandai namco",
    "electronic arts", "warner bros", "bethesda", "cd projekt", "devolver", "paradox",
    "koei tecmo", "team17", "annapurna", "focus entertainment", "xbox game studios",
    "playstation", "thq nordic", "deep silver", "konami", "activision", "raw fury",
    "hooded horse", "kepler", "tinybuild", "505 games", "frontier", "firaxis", "valve",
    "plaion", "nacon", "dotemu", "humble games", "curve", "private division", "the arcade crew",
)
LIMITE_DESTAQUES_TOPO = 8
# Ofertas guardadas no ranking: as do topo mais as que completam "Oportunidades de preço".
LIMITE_RANKING_OFERTAS = 40
# Desconto mínimo para uma oferta automática entrar em "Oportunidades de preço".
DESCONTO_MINIMO_OPORTUNIDADE = 30
_CACHE_DESTAQUES_SEGUNDOS = 600
_CACHE_RESUMO_SEGUNDOS = 3600
_CACHE_SECOES_SEGUNDOS = 120

logger = logging.getLogger(__name__)

# Caches da página inicial: nome -> (instante do cálculo, valor). Com o banco "frio"
# esses cálculos levam segundos; por isso, além da validade, uma rotina em segundo
# plano (aquecer_vitrine) os recalcula antes de vencerem, e a primeira visita do
# dia já encontra tudo pronto.
_caches_vitrine = {}
_lock_aquecimento = threading.Lock()


def _valor_em_cache(nome, validade, db, calcular):
    entrada = _caches_vitrine.get(nome)
    if entrada is not None and time.monotonic() - entrada[0] <= validade:
        return entrada[1]
    valor = calcular(db)
    _caches_vitrine[nome] = (time.monotonic(), valor)
    return valor


def invalidar_cache_vitrine(*nomes):
    """Descarta caches da vitrine (todos, se nenhum nome for informado) depois de
    uma alteração feita pela curadoria ou por um voto da comunidade."""
    for nome in nomes or list(_caches_vitrine):
        _caches_vitrine.pop(nome, None)


def _publicadora_relevante(jogo):
    texto = f"{jogo.publicadora or ''} {jogo.desenvolvedor or ''}".lower()
    return any(nome in texto for nome in PUBLICADORAS_RELEVANTES)


def _relevancia_oferta(jogo, desconto):
    """Pontuação simples: nota da crítica, publicadora conhecida, interesse no DESCTRL,
    presença nas duas lojas, tamanho do desconto e faixa de preço."""
    pontos = float(jogo.steam_metacritic_score or 0)
    if _publicadora_relevante(jogo):
        pontos += 40
    pontos += min(jogo.visualizacoes or 0, 2500) ** 0.5 * 2
    if jogo.epic_id and jogo.epic_id != "EXCLUSIVO_STEAM" and jogo.steam_id:
        pontos += 10
    pontos += (desconto or 0) / 4
    preco_base = max(float(jogo.preco_base_steam or 0), float(jogo.preco_base_epic or 0))
    if preco_base >= 50:
        pontos += 15
    return pontos


@router.get("/vitrine/destaques")
def obter_destaques_topo(db: Session = Depends(get_db)):
    """Ofertas que giram no topo da página inicial.

    Só entram jogos em promoção ativa com algum sinal de relevância (nota da crítica,
    publicadora conhecida ou procura no DESCTRL); no máximo um por publicadora.
    """
    return _valor_em_cache("destaques", _CACHE_DESTAQUES_SEGUNDOS, db, _calcular_destaques)


def _ranking_ofertas(db: Session):
    """Ids das ofertas relevantes, da melhor para a pior, no máximo uma por publicadora.

    Usado pelo carrossel do topo (as primeiras) e para completar a seção
    "Oportunidades de preço" quando a curadoria tem poucas promoções ativas.
    Fica em cache: varre todos os jogos em promoção.
    """
    return _valor_em_cache("ranking_ofertas", _CACHE_DESTAQUES_SEGUNDOS, db, _calcular_ranking_ofertas)


def _calcular_ranking_ofertas(db: Session):
    descontos = jogos_em_promocao(db)
    candidatos = []
    ids = list(descontos)
    for inicio in range(0, len(ids), 5000):
        candidatos += (
            _consulta_catalogo_visivel(db)
            .filter(Jogo.id.in_(ids[inicio:inicio + 5000]))
            .filter(Jogo.steam_conteudo_adulto.is_(False))
            .all()
        )
    relevantes = [
        jogo for jogo in candidatos
        if (jogo.steam_metacritic_score or 0) >= 70
        or _publicadora_relevante(jogo)
        or (jogo.visualizacoes or 0) >= 50
    ]
    relevantes.sort(key=lambda jogo: _relevancia_oferta(jogo, descontos.get(jogo.id)), reverse=True)

    escolhidos, publicadoras = [], set()
    for jogo in relevantes:
        chave = (jogo.publicadora or jogo.desenvolvedor or f"#{jogo.id}").split(",")[0].strip().lower()
        if chave in publicadoras:
            continue
        publicadoras.add(chave)
        escolhidos.append((jogo.id, int(descontos.get(jogo.id) or 0)))
        if len(escolhidos) >= LIMITE_RANKING_OFERTAS:
            break
    return escolhidos


def _jogos_por_id(db: Session, ids):
    por_id = {jogo.id: jogo for jogo in db.query(Jogo).filter(Jogo.id.in_(ids)).all()} if ids else {}
    return [por_id[jogo_id] for jogo_id in ids if jogo_id in por_id]


def _calcular_destaques(db: Session):
    ids = [jogo_id for jogo_id, _ in _ranking_ofertas(db)[:LIMITE_DESTAQUES_TOPO]]
    escolhidos = _jogos_por_id(db, ids)
    precos = _precos_atuais_vitrine(db, escolhidos)
    return [_serializar_jogo_vitrine(jogo, precos.get(jogo.id)) for jogo in escolhidos]


@router.get("/vitrine/brasil")
def obter_panorama_brasil(db: Session = Depends(get_db)):
    """Números e atalhos da seção Brasil em jogo: quantos jogos nacionais existem no
    catálogo, quais estão em promoção agora e os estúdios com mais jogos."""
    return _valor_em_cache("brasil", _CACHE_DESTAQUES_SEGUNDOS, db, _calcular_brasil)


def _calcular_brasil(db: Session):
    brasileiros = _consulta_catalogo_visivel(db).filter(Jogo.eh_brasileiro.is_(True))
    total = brasileiros.count()

    descontos = jogos_em_promocao(db)
    em_promocao = brasileiros.filter(Jogo.id.in_(list(descontos) or [0])).all()
    em_promocao.sort(key=lambda jogo: _relevancia_oferta(jogo, descontos.get(jogo.id)), reverse=True)
    vitrine_promocao = em_promocao[:LIMITE_DESTAQUES_TOPO]
    precos = _precos_atuais_vitrine(db, vitrine_promocao)

    # Estúdios em destaque: os de jogos mais bem avaliados e mais procurados,
    # não os que simplesmente lançaram mais títulos.
    estudios = (
        db.query(Jogo.desenvolvedor, func.count(Jogo.id).label("total"))
        .filter(Jogo.id.in_(brasileiros.with_entities(Jogo.id)))
        .filter(Jogo.desenvolvedor.isnot(None), Jogo.desenvolvedor != "")
        .group_by(Jogo.desenvolvedor)
        .order_by(
            func.coalesce(func.max(Jogo.steam_metacritic_score), 0).desc(),
            func.coalesce(func.sum(Jogo.visualizacoes), 0).desc(),
            func.count(Jogo.id).desc(),
        )
        .limit(8)
        .all()
    )
    total_estudios = (
        db.query(func.count(func.distinct(Jogo.desenvolvedor)))
        .filter(Jogo.id.in_(brasileiros.with_entities(Jogo.id)))
        .filter(Jogo.desenvolvedor.isnot(None), Jogo.desenvolvedor != "")
        .scalar()
    )
    return {
        "jogos_catalogo": total,
        "estudios_total": int(total_estudios or 0),
        "jogos_em_promocao": len(em_promocao),
        "estudios": [{"nome": nome, "jogos": int(qtd)} for nome, qtd in estudios],
        "em_promocao": [_serializar_jogo_vitrine(jogo, precos.get(jogo.id)) for jogo in vitrine_promocao],
    }


# Números públicos da página inicial; contar o catálogo é caro, então fica em cache.
@router.get("/vitrine/resumo")
def obter_resumo_catalogo(db: Session = Depends(get_db)):
    """Quantidade de jogos visíveis no catálogo e quantos estão em promoção."""
    return _valor_em_cache("resumo", _CACHE_RESUMO_SEGUNDOS, db, _calcular_resumo)


def _calcular_resumo(db: Session):
    visiveis = (
        db.query(Jogo.id)
        .outerjoin(AuditoriaConteudo, AuditoriaConteudo.jogo_id == Jogo.id)
        .filter(
            (AuditoriaConteudo.id.is_(None))
            | (~AuditoriaConteudo.status.in_(["pendente", "excluido"]))
        )
        .filter(_jogo_visivel_catalogo())
    )
    total = visiveis.count()
    ids_promocao = list(jogos_em_promocao(db))
    em_promocao_visiveis = 0
    for inicio in range(0, len(ids_promocao), 5000):
        em_promocao_visiveis += visiveis.filter(Jogo.id.in_(ids_promocao[inicio:inicio + 5000])).count()
    return {
        "jogos_catalogo": total,
        "jogos_em_promocao": em_promocao_visiveis,
        "lojas": ["Steam", "Epic Games Store"],
    }


@router.get("/vitrine/secoes")
def obter_vitrine_secoes(db: Session = Depends(get_db)):
    """Monta as seções da página inicial.

    Somente leitura: itens com promoção encerrada são ignorados aqui e
    removidos pela rotina diária (e ao abrir a vitrine na Curadoria).
    """
    return _valor_em_cache("secoes", _CACHE_SECOES_SEGUNDOS, db, _calcular_secoes)


def _calcular_secoes(db: Session):
    agora = datetime.now(timezone.utc)
    visiveis = (
        db.query(Jogo)
        .outerjoin(AuditoriaConteudo, AuditoriaConteudo.jogo_id == Jogo.id)
        .filter(
            (AuditoriaConteudo.id.is_(None))
            | (~AuditoriaConteudo.status.in_(["pendente", "excluido"]))
        )
        .filter(_jogo_visivel_catalogo())
    )

    def jogos_visiveis(ids):
        if not ids:
            return []
        por_id = {jogo.id: jogo for jogo in visiveis.filter(Jogo.id.in_(ids)).all()}
        return [por_id[jogo_id] for jogo_id in ids if jogo_id in por_id]

    def itens_da_vitrine(tipo):
        try:
            return [int(jogo_id) for jogo_id in db.execute(text("""
                SELECT vi.jogo_id
                FROM vitrine_itens vi
                WHERE vi.tipo = :tipo AND vi.ativo = TRUE AND vi.jogo_id IS NOT NULL
                  AND (vi.inicio_em IS NULL OR vi.inicio_em <= :agora)
                  AND (vi.fim_em IS NULL OR vi.fim_em > :agora)
                ORDER BY vi.prioridade DESC, vi.id DESC
                LIMIT 100
            """), {"tipo": tipo, "agora": agora}).scalars()]
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=503, detail="Não foi possível consultar a vitrine.") from exc

    em_alta = visiveis.order_by(Jogo.visualizacoes.desc(), Jogo.id.asc()).limit(LIMITE_SECAO_INICIAL).all()

    # Brasil em jogo: seleção editorial, sem depender de promoção.
    brasileiros = [
        jogo for jogo in jogos_visiveis(itens_da_vitrine("jogo_brasileiro")) if jogo.eh_brasileiro
    ][:LIMITE_SECAO_INICIAL]

    # Votos da comunidade (campo atual de cada usuário), do mais votado ao menos votado.
    votos = (
        db.query(Usuario.jogo_recomendado_id, func.count(Usuario.id).label("total"))
        .filter(Usuario.jogo_recomendado_id.isnot(None))
        .group_by(Usuario.jogo_recomendado_id)
        .order_by(func.count(Usuario.id).desc(), Usuario.jogo_recomendado_id.asc())
        .limit(100)
        .all()
    )
    totais_recomendacoes = {int(jogo_id): int(total) for jogo_id, total in votos}
    ids_oportunidades = itens_da_vitrine("oportunidade")
    ids_indicacoes = itens_da_vitrine("curadoria_comunidade")

    # Uma consulta só para saber o estado de promoção de todos os candidatos.
    estados = estados_promocao(
        db, list(totais_recomendacoes) + ids_oportunidades + ids_indicacoes, agora
    )

    def ativos(ids):
        return [jogo_id for jogo_id in ids if estados.get(jogo_id) == "ativa"]

    oportunidades = jogos_visiveis(ativos(ids_oportunidades))[:LIMITE_SECAO_INICIAL]
    # Poucas escolhas da curadoria com promoção ativa (elas acabam e a rotina diária
    # as remove): completa com as melhores ofertas automáticas, sem repetir as que
    # já giram no topo da página.
    if len(oportunidades) < LIMITE_SECAO_INICIAL:
        ranking = _ranking_ofertas(db)
        ja_usados = {jogo.id for jogo in oportunidades} | {
            jogo_id for jogo_id, _ in ranking[:LIMITE_DESTAQUES_TOPO]
        }
        complemento = [
            jogo_id for jogo_id, desconto in ranking[LIMITE_DESTAQUES_TOPO:]
            if desconto >= DESCONTO_MINIMO_OPORTUNIDADE and jogo_id not in ja_usados
        ]
        oportunidades += jogos_visiveis(complemento)[: LIMITE_SECAO_INICIAL - len(oportunidades)]

    # Comunidade: votos primeiro; indicações da curadoria completam a seção.
    comunidade = jogos_visiveis(ativos(list(totais_recomendacoes)))[:LIMITE_SECAO_INICIAL]
    ja_incluidos = {jogo.id for jogo in comunidade}
    indicacoes = [
        jogo for jogo in jogos_visiveis(ativos(ids_indicacoes)) if jogo.id not in ja_incluidos
    ][: max(0, LIMITE_SECAO_INICIAL - len(comunidade))]
    ids_indicados = {jogo.id for jogo in indicacoes}
    comunidade += indicacoes

    # Consulta os preços uma única vez para todas as seções.
    precos_por_jogo = _precos_atuais_vitrine(db, brasileiros + comunidade + em_alta + oportunidades)

    def serializar(jogo):
        return _serializar_jogo_vitrine(jogo, precos_por_jogo.get(jogo.id))

    def serializar_comunidade(jogo):
        item = serializar(jogo)
        item["total_recomendacoes"] = totais_recomendacoes.get(jogo.id, 0)
        item["origem"] = "curadoria" if jogo.id in ids_indicados else "comunidade"
        return item

    return {
        "brasileiros": [serializar(jogo) for jogo in brasileiros],
        "comunidade": [serializar_comunidade(jogo) for jogo in comunidade],
        "em_alta": [serializar(jogo) for jogo in em_alta],
        "oportunidades": [serializar(jogo) for jogo in oportunidades],
    }


_CALCULOS_VITRINE = (
    ("ranking_ofertas", _CACHE_DESTAQUES_SEGUNDOS, _calcular_ranking_ofertas),
    ("secoes", _CACHE_SECOES_SEGUNDOS, _calcular_secoes),
    ("destaques", _CACHE_DESTAQUES_SEGUNDOS, _calcular_destaques),
    ("brasil", _CACHE_DESTAQUES_SEGUNDOS, _calcular_brasil),
    ("resumo", _CACHE_RESUMO_SEGUNDOS, _calcular_resumo),
)


def aquecer_vitrine():
    """Recalcula os caches da página inicial que estão ausentes ou perto de vencer.

    Chamada na inicialização da API e periodicamente por uma thread em segundo
    plano (ver app.py). Uma falha num cálculo não impede os demais.
    """
    if not _lock_aquecimento.acquire(blocking=False):
        return
    try:
        for nome, validade, calcular in _CALCULOS_VITRINE:
            entrada = _caches_vitrine.get(nome)
            if entrada is not None and time.monotonic() - entrada[0] < validade * 0.75:
                continue
            db = SessionLocal()
            try:
                _caches_vitrine[nome] = (time.monotonic(), calcular(db))
            except Exception:
                logger.exception("Falha ao aquecer o cache da vitrine '%s'.", nome)
            finally:
                db.close()
    finally:
        _lock_aquecimento.release()


@router.put("/vitrine/recomendacao")
def definir_recomendacao_vitrine(
    payload: RecomendacaoVitrinePayload,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(obter_usuario_atual),
):
    jogo = (
        db.query(Jogo)
        .filter(Jogo.id == payload.jogo_id)
        .filter(_jogo_visivel_catalogo())
        .first()
    )
    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado ou indisponível.")
    if not _jogo_em_promocao(db, jogo.id):
        raise HTTPException(status_code=400, detail="Você só pode recomendar um jogo que esteja em promoção.")

    usuario.jogo_recomendado_id = jogo.id
    db.flush()
    total = db.query(func.count(Usuario.id)).filter(Usuario.jogo_recomendado_id == jogo.id).scalar() or 0
    db.add(NotificacaoUsuario(
        usuario_id=usuario.id,
        tipo="recomendacao",
        titulo="Recomendação registrada",
        mensagem=f"Você recomendou {jogo.nome} para a comunidade.",
        link=f"/jogos/{jogo.id}",
        jogo_id=jogo.id,
        dados={"acao": "registrada", "recomendacoes": int(total)},
    ))
    db.commit()
    invalidar_cache_vitrine("secoes")
    return {"mensagem": "Sua recomendação foi registrada.", "jogo_recomendado_id": jogo.id, "total_recomendacoes": int(total)}


@router.delete("/vitrine/recomendacao")
def limpar_recomendacao_vitrine(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(obter_usuario_atual),
):
    jogo_id_anterior = usuario.jogo_recomendado_id
    usuario.jogo_recomendado_id = None
    if jogo_id_anterior:
        jogo_anterior = db.query(Jogo).filter(Jogo.id == jogo_id_anterior).first()
        if jogo_anterior:
            db.add(NotificacaoUsuario(
                usuario_id=usuario.id,
                tipo="recomendacao",
                titulo="Recomendação removida",
                mensagem=f"Sua recomendação para {jogo_anterior.nome} foi removida.",
                link=f"/jogos/{jogo_anterior.id}",
                jogo_id=jogo_anterior.id,
                dados={"acao": "removida"},
            ))
    db.commit()
    invalidar_cache_vitrine("secoes")
    return {"mensagem": "Sua recomendação foi removida."}


@router.get("/vitrine/minha-recomendacao")
def obter_minhas_recomendacoes(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(obter_usuario_atual),
):
    jogo_id = usuario.jogo_recomendado_id
    if not jogo_id:
        return {"recomendacao": None}
    jogo = db.query(Jogo).filter(Jogo.id == jogo_id).first()
    if not jogo:
        return {"recomendacao": None}
    estado = _vitrine_status_promocao(db, jogo.id)
    if estado == "inativa":
        usuario.jogo_recomendado_id = None
        db.add(NotificacaoUsuario(
            usuario_id=usuario.id,
            tipo="recomendacao",
            titulo="Promoção encerrada",
            mensagem=f"A recomendação de {jogo.nome} foi encerrada porque não há mais promoção ativa confirmada.",
            link=f"/jogos/{jogo.id}",
            jogo_id=jogo.id,
            dados={"acao": "promocao_encerrada"},
        ))
        db.commit()
        return {"recomendacao": None}
    total = db.query(func.count(Usuario.id)).filter(Usuario.jogo_recomendado_id == jogo.id).scalar() or 0
    return {"recomendacao": {
        "jogo_id": jogo.id,
        "nome": jogo.nome,
        # Segue o critério de imagem hero da página de detalhes.
        "imagem": (
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{jogo.steam_id}/library_hero.jpg"
            if jogo.steam_id
            else jogo.url_imagem_epic or jogo.url_imagem_steam or ""
        ),
        # Alternativa usada pelo frontend se a imagem principal falhar.
        "imagem_fallback": (
            jogo.url_imagem_steam or jogo.url_imagem_epic or (
                f"https://cdn.akamai.steamstatic.com/steam/apps/{jogo.steam_id}/header.jpg"
                if jogo.steam_id else ""
            )
        ),
        "total_recomendacoes": int(total),
        "promocao_status": estado,
        "link": f"/jogos/{jogo.id}",
    }}


@router.get("/{jogo_id}")
def obter_jogo(jogo_id: int, db: Session = Depends(get_db)):
    """
    Obtém detalhes completos de um jogo específico.

    Args:
        jogo_id (int): Identificador interno do jogo.
        db (Session): Sessão do banco de dados (injetada automaticamente).

    Returns:
        dict: Dados completos do jogo.

    Raises:
        HTTPException: Se o jogo não for encontrado (status 404).
    """
    jogo = (
        db.query(Jogo)
        .filter(Jogo.id == jogo_id)
        .filter(_jogo_visivel_catalogo())
        .first()
    )

    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado")

    jogo.visualizacoes += 1
    db.commit()
    db.refresh(jogo)

    return {
        "id": jogo.id,
        "nome": jogo.nome,
        "jogo_base_id": jogo.jogo_base_id,
        "steam_id": jogo.steam_id,
        "epic_id": jogo.epic_id,
        "desenvolvedor": jogo.desenvolvedor,
        "publicadora": jogo.publicadora,
        "genero": jogo.genero,
        "data_lancamento": jogo.data_lancamento.isoformat() if jogo.data_lancamento else None,
        "descricao_steam": jogo.descricao_steam,
        "descricao_epic": jogo.descricao_epic,
        "url_imagem_steam": jogo.url_imagem_steam,
        "url_imagem_epic": jogo.url_imagem_epic,
        "url_steam": jogo.url_steam,
        "url_epic": jogo.url_epic,
        "preco_base_steam": float(jogo.preco_base_steam) if jogo.preco_base_steam is not None else None,
        "preco_base_epic": float(jogo.preco_base_epic) if jogo.preco_base_epic is not None else None,
        "visualizacoes": jogo.visualizacoes,
        "created_at": jogo.created_at.isoformat() if jogo.created_at else None,
        "updated_at": jogo.updated_at.isoformat() if jogo.updated_at else None,
    }


def _descricao_valida(descricao):
    if not descricao:
        return False

    valor = descricao.strip()
    return valor and valor.upper() not in {"N/A", "NÃO INFORMADO"}


# Descrições lidas da Steam: steam_id -> (vence_em, descrição ou None). Assim cada visita à
# página de um jogo não consulta a Steam de novo, e uma falha não se repete a cada visita.
_DESCRICAO_STEAM_SEGUNDOS = 12 * 3600
_DESCRICAO_STEAM_FALHA_SEGUNDOS = 600
_DESCRICAO_STEAM_MAXIMO = 2000
_cache_descricao_steam = {}
_lock_descricao_steam = threading.Lock()


def _descricao_steam_atual(steam_id):
    with _lock_descricao_steam:
        entrada = _cache_descricao_steam.get(steam_id)
    if entrada is not None and time.monotonic() < entrada[0]:
        return entrada[1]

    descricao = SteamColetor().buscar_descricao(steam_id)
    validade = _DESCRICAO_STEAM_SEGUNDOS if descricao else _DESCRICAO_STEAM_FALHA_SEGUNDOS
    with _lock_descricao_steam:
        _cache_descricao_steam.pop(steam_id, None)
        while len(_cache_descricao_steam) >= _DESCRICAO_STEAM_MAXIMO:
            # Descarta a entrada mais antiga (o dicionário mantém a ordem de inserção).
            _cache_descricao_steam.pop(next(iter(_cache_descricao_steam)))
        _cache_descricao_steam[steam_id] = (time.monotonic() + validade, descricao)
    return descricao


@router.get("/{jogo_id}/descricao")
def obter_descricao(jogo_id: int, db: Session = Depends(get_db)):
    """
    Obtém a descrição atual da Steam e usa o banco como fallback.

    É síncrona de propósito: o FastAPI a executa numa thread, e a espera pela
    Steam não segura as demais requisições.
    """
    jogo = (
        db.query(Jogo)
        .filter(Jogo.id == jogo_id)
        .filter(_jogo_visivel_catalogo())
        .first()
    )

    if not jogo:
        raise HTTPException(status_code=404, detail="Jogo não encontrado")

    # Fallback: descrição já armazenada no banco.
    if _descricao_valida(jogo.descricao_steam):
        descricao_fallback = jogo.descricao_steam
        fonte_fallback = "Steam (banco de dados)"
    elif _descricao_valida(jogo.descricao_epic):
        descricao_fallback = jogo.descricao_epic
        fonte_fallback = "Epic Games Store (banco de dados)"
    else:
        descricao_fallback = None
        fonte_fallback = None

    steam_id = str(jogo.steam_id) if jogo.steam_id else None
    # Encerra a leitura e devolve a conexão ao pool antes de esperar pela Steam.
    db.rollback()

    # Fonte principal: Steam (consulta curta, guardada em cache por algumas horas).
    if steam_id:
        try:
            descricao_steam = _descricao_steam_atual(steam_id)

            if _descricao_valida(descricao_steam):
                return {
                    "fonte": "Steam",
                    "descricao": descricao_steam,
                    "atualizada": True,
                }
        except Exception as erro:
            print(f"Não foi possível obter descrição atual da Steam para o jogo {jogo_id}: {erro}")

    # Se a Steam falhar, mantém a experiência usando o dado persistido.
    return {
        "fonte": fonte_fallback,
        "descricao": descricao_fallback,
        "atualizada": False,
    }


@router.get("/buscar/{termo}")
def buscar_jogos(termo: str, db: Session = Depends(get_db)):
    """
    Busca jogos pelo nome (busca parcial).

    Args:
        termo (str): Termo de busca.
        db (Session): Sessão do banco de dados (injetada automaticamente).

    Returns:
        list: Lista de jogos que correspondem ao termo.
    """
    condicao_nome = filtro_nome(termo)
    if condicao_nome is None:
        condicao_nome = Jogo.nome.ilike(f"%{termo}%")
    jogos = (
        db.query(Jogo)
        .filter(
            or_(
                condicao_nome,
                Jogo.desenvolvedor.ilike(f"%{termo}%"),
                Jogo.publicadora.ilike(f"%{termo}%"),
            )
        )
        .filter(_jogo_visivel_catalogo())
        .all()
    )

    return [
        {
            "id": jogo.id,
            "nome": jogo.nome,
            "jogo_base_id": jogo.jogo_base_id,
            "steam_id": jogo.steam_id,
            "epic_id": jogo.epic_id,
            "desenvolvedor": jogo.desenvolvedor,
            "publicadora": jogo.publicadora,
            "genero": jogo.genero,
            "preco_base_steam": float(jogo.preco_base_steam) if jogo.preco_base_steam is not None else None,
            "preco_base_epic": float(jogo.preco_base_epic) if jogo.preco_base_epic is not None else None,
            "url_imagem_steam": jogo.url_imagem_steam,
            "url_imagem_epic": jogo.url_imagem_epic,
        }
        for jogo in jogos
    ]
