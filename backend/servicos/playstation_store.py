"""
Consulta do catálogo e dos preços da PlayStation Store brasileira.

Usa a API GraphQL que o próprio site da loja (store.playstation.com) usa. Ela
não é documentada nem oficial: as consultas são "persisted queries",
identificadas por um hash. Quando a Sony atualiza o site, o hash pode mudar e
a consulta passa a responder "PersistedQueryNotFound". Para achar os novos:
abra uma página da loja no navegador, veja as requisições para
web.np.playstation.com/api/graphql/v1/op e copie o sha256Hash de cada
operationName usado abaixo.

- categoryGridRetrieve: lista os jogos ("conceitos") de uma categoria. A API
  para em 10.000 resultados por consulta, então a listagem é fatiada pelas
  faixas de preço que a própria categoria informa.
- metGetPricingDataByConceptId: devolve, em uma só requisição, todas as edições
  à venda de um jogo, com preço, desconto, fim da promoção, preço PS Plus,
  plataformas, gêneros e publicadora.

Não altera o banco de dados.
"""

import html
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal

import requests

URL_API = "https://web.np.playstation.com/api/graphql/v1/op"
URL_CONCEITO = "https://store.playstation.com/pt-br/concept/{}"
LOCALE = "pt-BR"

# Categoria "Todos os jogos" (PS4 e PS5) da loja.
CATEGORIA_TODOS_JOGOS = "28c9c2b2-cecc-415c-9a08-482a605cb104"

HASH_CATEGORIA = "4ce7d410a4db2c8b635a48c1dcec375906ff63b19dadd87e073f8fd0c0481d35"
HASH_PRECOS_CONCEITO = "abcb311ea830e679fe2b697a27f755764535d825b24510ab1239a4ca3092bd09"

LIMITE_CATEGORIA = 10_000
TAMANHO_PAGINA = 500
MAX_TENTATIVAS = 4

CABECALHOS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    # Sem um content-type JSON a API recusa a requisição como possível CSRF.
    "content-type": "application/json",
    "x-psn-store-locale-override": LOCALE,
}

_local = threading.local()


class ErroPlayStationStore(RuntimeError):
    pass


def _sessao():
    if not hasattr(_local, "sessao"):
        _local.sessao = requests.Session()
        _local.sessao.headers.update(CABECALHOS)
    return _local.sessao


def _consultar(operacao, variaveis, sha256):
    params = {
        "operationName": operacao,
        "variables": json.dumps(variaveis, separators=(",", ":")),
        "extensions": json.dumps(
            {"persistedQuery": {"version": 1, "sha256Hash": sha256}}, separators=(",", ":")
        ),
    }
    espera = 2.0
    for tentativa in range(1, MAX_TENTATIVAS + 1):
        try:
            resposta = _sessao().get(URL_API, params=params, timeout=45)
        except requests.RequestException:
            if tentativa == MAX_TENTATIVAS:
                raise
            time.sleep(espera)
            espera *= 2
            continue
        if resposta.status_code == 429 or resposta.status_code >= 500:
            if tentativa == MAX_TENTATIVAS:
                resposta.raise_for_status()
            time.sleep(espera)
            espera *= 2
            continue
        dados = resposta.json()
        erros = dados.get("errors") or []
        if any("PersistedQueryNotFound" in str(erro) for erro in erros):
            raise ErroPlayStationStore(
                f"A consulta {operacao} não existe mais na PS Store (hash mudou). "
                "Veja como atualizar no topo de backend/servicos/playstation_store.py."
            )
        if erros and not dados.get("data"):
            raise ErroPlayStationStore(f"{operacao}: {erros[0].get('message')}")
        return dados.get("data") or {}
    raise ErroPlayStationStore(f"{operacao}: tentativas esgotadas")


# ---------------------------------------------------------------------------
# Catálogo
# ---------------------------------------------------------------------------


def _grade(filtros, deslocamento, tamanho):
    dados = _consultar(
        "categoryGridRetrieve",
        {
            "id": CATEGORIA_TODOS_JOGOS,
            "pageArgs": {"size": tamanho, "offset": deslocamento},
            "sortBy": None,
            "filterBy": filtros,
            "facetOptions": [],
        },
        HASH_CATEGORIA,
    )
    grade = dados.get("categoryGridRetrieve")
    if not grade:
        raise ErroPlayStationStore("categoryGridRetrieve não devolveu a categoria.")
    return grade


def _percorrer(filtros, conceitos, total_esperado):
    deslocamento = 0
    while deslocamento < min(total_esperado, LIMITE_CATEGORIA):
        tamanho = min(TAMANHO_PAGINA, LIMITE_CATEGORIA - deslocamento)
        grade = _grade(filtros, deslocamento, tamanho)
        for conceito in grade.get("concepts") or []:
            conceitos.setdefault(str(conceito["id"]), conceito)
        info = grade.get("pageInfo") or {}
        if info.get("isLast") or not grade.get("concepts"):
            break
        deslocamento += tamanho


def listar_conceitos():
    """{id do conceito: {"nome", "imagens", "produtos", "posicao"}} de todos os jogos PS4/PS5.

    "posicao" é a ordem do jogo na listagem padrão da loja (a mesma do site, por
    relevância); só os 10.000 primeiros têm posição. Também devolve o total que
    a loja informa (soma das faixas de preço), para o chamador conferir a cobertura.
    """
    primeira = _grade([], 0, 1)
    faixas = next(
        (f["values"] for f in primeira.get("facetOptions") or [] if f.get("name") == "webBasePrice"),
        [],
    )
    total_loja = sum(faixa["count"] for faixa in faixas)

    conceitos = {}
    # Sem filtro pega também jogos ainda sem preço (anunciados), até o limite.
    _percorrer([], conceitos, (primeira.get("pageInfo") or {}).get("totalCount") or LIMITE_CATEGORIA)
    posicoes = {conceito_id: posicao for posicao, conceito_id in enumerate(conceitos, start=1)}
    for faixa in faixas:
        if faixa["count"] > LIMITE_CATEGORIA:
            print(f"  AVISO: faixa {faixa['key']} tem {faixa['count']} jogos; só os primeiros 10.000 vêm.")
        _percorrer([f"webBasePrice:{faixa['key']}"], conceitos, faixa["count"])

    return {
        "total_loja": max(total_loja, len(conceitos)),
        "conceitos": {
            conceito_id: {
                "nome": _texto(conceito.get("name")),
                "imagens": _imagens(conceito.get("media")),
                "produtos": [p["id"] for p in conceito.get("products") or [] if p.get("id")],
                "posicao": posicoes.get(conceito_id),
            }
            for conceito_id, conceito in conceitos.items()
        },
    }


# ---------------------------------------------------------------------------
# Detalhes e preços de um jogo
# ---------------------------------------------------------------------------


def _texto(valor):
    return (valor or "").replace(" ", " ").strip() or None


def _sem_html(valor):
    if not valor:
        return None
    texto = re.sub(r"<br\s*/?>", "\n", valor, flags=re.I)
    texto = html.unescape(re.sub(r"<[^>]+>", "", texto))
    return re.sub(r"\n{3,}", "\n\n", texto).strip() or None


def _imagens(midias):
    por_papel = {}
    for midia in midias or []:
        if midia.get("type") == "IMAGE" and midia.get("url"):
            por_papel.setdefault(midia.get("role"), midia["url"])
    capa = (
        por_papel.get("GAMEHUB_COVER_ART")
        or por_papel.get("SIXTEEN_BY_NINE_BANNER")
        or por_papel.get("FOUR_BY_THREE_BANNER")
        or por_papel.get("MASTER")
    )
    banner = por_papel.get("BACKGROUND_LAYER_ART") or por_papel.get("BACKGROUND") or capa
    return {"capa": capa, "banner": banner, "retrato": por_papel.get("PORTRAIT_BANNER")}


def _reais(centavos):
    if centavos is None:
        return None
    return (Decimal(int(centavos)) / 100).quantize(Decimal("0.01"))


def _data_ms(valor):
    try:
        return datetime.fromtimestamp(int(valor) / 1000, tz=timezone.utc) if valor else None
    except (TypeError, ValueError, OSError):
        return None


def _data_iso(valor):
    try:
        return datetime.fromisoformat(valor.replace("Z", "+00:00")).date() if valor else None
    except (TypeError, ValueError):
        return None


def _eh_assinatura(preco):
    return bool(preco.get("isTiedToSubscription")) or any(
        marca not in (None, "NONE") for marca in preco.get("serviceBranding") or []
    )


def _precos_produto(produto):
    """Preço de compra avulsa, preço PS Plus e se está incluso na assinatura."""
    ctas = [cta for cta in produto.get("mobilectas") or produto.get("webctas") or [] if cta.get("price")]
    avulsos = [cta["price"] for cta in ctas if not _eh_assinatura(cta["price"])]
    preco = avulsos[0] if avulsos else produto.get("price")

    resultado = {
        "preco_atual": None, "preco_base": None, "desconto": 0, "promocao_fim": None,
        "gratuito": False, "preco_assinante": None, "incluso_assinatura": False,
    }
    if preco and not _eh_assinatura(preco):
        base, atual = preco.get("basePriceValue"), preco.get("discountedValue")
        if preco.get("isFree"):
            resultado.update(preco_atual=Decimal("0.00"), preco_base=Decimal("0.00"), gratuito=True)
        elif atual:
            resultado["preco_atual"] = _reais(atual)
            resultado["preco_base"] = _reais(base or atual)
            if base and atual < base:
                resultado["desconto"] = round((1 - atual / base) * 100)
                resultado["promocao_fim"] = _data_ms(preco.get("endTime"))

    for cta in ctas:
        preco_plus = cta["price"]
        if "PS_PLUS" not in (preco_plus.get("serviceBranding") or []):
            continue
        valor = preco_plus.get("discountedValue")
        if preco_plus.get("isFree") or valor == 0:
            resultado["incluso_assinatura"] = True
        elif valor:
            valor = _reais(valor)
            mais_barato = resultado["preco_atual"] is None or valor < resultado["preco_atual"]
            if mais_barato and (resultado["preco_assinante"] is None or valor < resultado["preco_assinante"]):
                resultado["preco_assinante"] = valor
    return resultado


def detalhar_conceito(conceito_id):
    """Dados e preços de todas as edições à venda de um jogo, ou None se não há nenhuma."""
    dados = _consultar(
        "metGetPricingDataByConceptId", {"conceptId": str(conceito_id)}, HASH_PRECOS_CONCEITO
    )
    conceito = dados.get("conceptRetrieve")
    if not conceito:
        return None
    produtos = (conceito.get("selectableProducts") or {}).get("purchasableProducts") or []

    edicoes = []
    for produto in produtos:
        if not produto.get("id"):
            continue
        edicoes.append({
            "id_loja": produto["id"],
            "nome": _texto(produto.get("name")) or _texto(produto.get("invariantName")) or produto["id"],
            "tipo": produto.get("storeDisplayClassification"),
            "plataformas": produto.get("platforms") or [],
            **_precos_produto(produto),
        })
    if not edicoes:
        return None

    principal_id = (conceito.get("defaultProduct") or {}).get("id")
    principal_bruto = next((p for p in produtos if p.get("id") == principal_id), None)
    if principal_bruto is None:
        com_preco = [p for p, e in zip(produtos, edicoes) if e["preco_atual"] is not None]
        principal_bruto = min(
            com_preco or produtos,
            key=lambda p: _precos_produto(p)["preco_atual"] or Decimal("999999"),
        )
        principal_id = principal_bruto["id"]

    descricoes = {d.get("type"): d.get("value") for d in principal_bruto.get("descriptions") or []}
    plataformas = sorted({p for e in edicoes for p in e["plataformas"]})
    return {
        "id_loja": str(conceito_id),
        "plataformas": plataformas,
        "generos": [g["value"] for g in principal_bruto.get("combinedLocalizedGenres") or [] if g.get("value")],
        "publicadora": _texto(principal_bruto.get("publisherName")),
        # A edição mais antiga: a principal às vezes é um pacote lançado anos depois do jogo.
        "data_lancamento": min(
            (d for d in (_data_iso(p.get("releaseDate")) for p in produtos) if d), default=None
        ),
        "classificacao_indicativa": _texto((principal_bruto.get("contentRating") or {}).get("description")),
        "descricao": _sem_html(descricoes.get("LONG") or descricoes.get("SHORT")),
        "imagens": _imagens(principal_bruto.get("media")),
        "edicao_principal_id": principal_id,
        "edicoes": edicoes,
    }


def detalhar_varios(conceito_ids, paralelos=6, ao_progredir=None):
    """Executa detalhar_conceito em paralelo. Devolve ({id: dados ou None}, {id: erro})."""
    resultados, falhas = {}, {}
    with ThreadPoolExecutor(max_workers=paralelos) as executor:
        futuros = {executor.submit(detalhar_conceito, cid): cid for cid in conceito_ids}
        for indice, futuro in enumerate(as_completed(futuros), start=1):
            cid = futuros[futuro]
            try:
                resultados[cid] = futuro.result()
            except ErroPlayStationStore:
                raise
            except Exception as erro:  # um jogo com problema não derruba a coleta
                falhas[cid] = f"{type(erro).__name__}: {erro}"
            if ao_progredir:
                ao_progredir(indice, len(futuros))
    return resultados, falhas


def url_conceito(conceito_id):
    return URL_CONCEITO.format(conceito_id)
