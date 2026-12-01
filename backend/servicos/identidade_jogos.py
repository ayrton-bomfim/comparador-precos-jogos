"""
Regras para reconhecer o mesmo jogo em lojas diferentes.

A evidência principal é o ID de jogo do IsThereAnyDeal (ITAD), que é o mesmo
para todas as lojas. Como o ITAD erra em títulos genéricos (ex.: ofertas
chamadas só "Deluxe Edition"), o vínculo só é aceito automaticamente quando
os nomes também são parecidos.
"""

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

from sqlalchemy import text

from .itad import SHOP_EPIC, SHOP_STEAM, ids_loja_por_itad, mapear_ids_loja

LIMIAR_NOME = 0.9


def chave_nome(nome):
    """Nome sem acentos, símbolos e pontuação, para comparação.

    ™/®/© são removidos antes da normalização (senão "™" vira "tm") e "&"
    equivale a "and" ("Bread & Fred" = "Bread and Fred").
    """
    texto = re.sub(r"[™®©]", "", nome or "").replace("&", " and ")
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", texto)


# Qualificadores que só dizem "é a edição padrão" e mudam de uma loja para outra: a Epic
# em português usa "Edição Standard de X" ou "X Edição Standard"; a Steam, quase sempre "X".
_EDICAO_PADRAO = re.compile(
    r"\bedicao (?:standard|padrao)(?: (?:de|do|da|dos|das))?\b"
    r"|\b(?:standard|base) (?:edition|game)\b"
    r"|\b(?:edition|edicao)\b"
)

# Palavras que indicam outro produto, com o termo em português apontando para o mesmo
# conceito do inglês. Se só um dos nomes tem alguma delas, não é o mesmo jogo
# ("Syndicate Gold Edition" x "Syndicate"), por mais parecidos que os nomes sejam.
_EDICOES = {
    "deluxe": "deluxe", "gold": "gold", "ultimate": "ultimate", "premium": "premium",
    "complete": "complete", "completa": "complete", "definitive": "definitive", "definitiva": "definitive",
    "goty": "goty", "game of the year": "goty", "jogo do ano": "goty",
    "collectors": "collectors", "colecionador": "collectors", "special": "special", "especial": "special",
    "anniversary": "anniversary", "aniversario": "anniversary", "legendary": "legendary", "lendaria": "legendary",
    "platinum": "platinum", "royal": "royal", "season pass": "season pass", "passe de temporada": "season pass",
    "bundle": "bundle", "pacote": "bundle", "pack": "bundle", "soundtrack": "soundtrack",
    "trilha sonora": "soundtrack", "expansion": "expansion", "expansao": "expansion", "upgrade": "upgrade",
    "vip": "vip", "founder": "founders", "founders": "founders", "fundador": "founders",
    "master": "master", "mestre": "master", "remastered": "remastered", "remasterizado": "remastered",
    "remake": "remake", "directors cut": "directors cut", "demo": "demo", "playtest": "playtest",
}
_EDICOES_DISTINTAS = re.compile(
    r"\b(?:" + "|".join(re.escape(termo) for termo in sorted(_EDICOES, key=len, reverse=True)) + r")\b"
)

# Numerais romanos de duas ou mais letras ("V" e "X" sozinhos são ambíguos, como em "X-COM").
_ROMANOS = {
    "ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "xi": "11",
    "xii": "12", "xiii": "13", "xiv": "14", "xv": "15", "xvi": "16", "xvii": "17", "xviii": "18",
    "xix": "19", "xx": "20",
}


def _palavras_titulo(nome):
    """Título em minúsculas, sem acentos, símbolos nem apóstrofos, com palavras separadas."""
    texto = re.sub(r"[™®©]", "", nome or "").replace("&", " and ")
    texto = re.sub(r"['’`´]", "", texto)  # "Assassin's" e "Assassin’s" viram "Assassins"
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


def chave_titulo(nome):
    """Chave para comparar o título do mesmo jogo em lojas diferentes.

    Além do que chave_nome faz, ignora os qualificadores de edição padrão
    ("Standard Edition", "Edição Standard de ..."), a palavra "edição/edition"
    sozinha e o artigo "the"; troca numerais romanos por algarismos ("Assassin's
    Creed II" = "Assassin's Creed 2") e escreve as edições num termo único
    ("Edição Jogo do Ano" = "Game of the Year Edition"). Edições de verdade
    (Deluxe, Gold...) continuam no texto.
    """
    texto = _EDICAO_PADRAO.sub(" ", _palavras_titulo(nome))
    texto = _EDICOES_DISTINTAS.sub(lambda achado: " " + _EDICOES[achado.group(0)].replace(" ", "") + " ", texto)
    return "".join(_ROMANOS.get(palavra, palavra) for palavra in texto.split() if palavra != "the")


def edicoes_distintas(nome_a, nome_b):
    """Edições (já no termo único) que aparecem em só um dos dois nomes."""
    a = {_EDICOES[termo] for termo in _EDICOES_DISTINTAS.findall(_palavras_titulo(nome_a))}
    b = {_EDICOES[termo] for termo in _EDICOES_DISTINTAS.findall(_palavras_titulo(nome_b))}
    return a ^ b


def nome_generico(nome):
    """Nome que não identifica um jogo sozinho, e por isso não serve para casar só pelo nome.

    É o que sobra com menos de 3 letras depois de tirar os qualificadores de edição:
    ofertas da Epic chamadas só "Base Game", "Deluxe Edition" ou "Edição Especial", e
    nomes em outros alfabetos, que a normalização para ASCII apaga
    ("魔法少女クリティカル DELUXE" vira só "deluxe"; "ドラゴン 2", só "2").
    Nomes bilíngues como "暖雪 Warm Snow" continuam valendo pela parte latina.
    """
    texto = _EDICOES_DISTINTAS.sub(" ", _EDICAO_PADRAO.sub(" ", _palavras_titulo(nome)))
    return len("".join(palavra for palavra in texto.split() if palavra != "the")) < 3


def similaridade(nome_a, nome_b):
    a, b = chave_titulo(nome_a), chave_titulo(nome_b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def nomes_compativeis(nome_a, nome_b):
    return not edicoes_distintas(nome_a, nome_b) and similaridade(nome_a, nome_b) >= LIMIAR_NOME


def appids_steam_das_ofertas_epic(offer_ids):
    """{offer_id Epic: (itad_id, [AppIDs Steam])} pelo ITAD.

    Ofertas que o ITAD não reconhece ficam de fora. Só AppIDs de jogo
    ("app/"), nunca pacotes ("sub/").
    """
    offer_para_itad = {o: i for o, i in mapear_ids_loja(offer_ids, SHOP_EPIC).items() if i}
    steam_por_itad = ids_loja_por_itad(sorted(set(offer_para_itad.values())), SHOP_STEAM)
    return {
        offer_id: (
            itad_id,
            [i.split("/", 1)[1] for i in steam_por_itad.get(itad_id, []) if i.startswith("app/")],
        )
        for offer_id, itad_id in offer_para_itad.items()
    }


def cards_epic_para_apps_steam(db, apps):
    """Cards só-Epic que são o mesmo jogo de apps da Steam que ainda não têm jogo.

    Caminho inverso do cadastro da Epic: AppID -> jogo no ITAD -> card com o mesmo
    jogos.itad_id, com epic_id e sem steam_id (o cadastro da Epic e a unificação
    gravam o itad_id). Só liga quando o par é único dos dois lados e o nome
    confere (nomes_compativeis: Deluxe x padrão não liga) e não é genérico.

    `apps`: {AppID: nome na Steam}. Retorna (ligacoes {AppID: jogo_id}, duvidas),
    em que duvidas lista, em texto, os apps com card só-Epic no mesmo jogo do ITAD
    que não foram ligados. Falha do ITAD sobe para quem chamou.
    """
    nomes = {str(appid): nome.strip() for appid, nome in apps.items()
             if str(appid).isdigit() and nome and nome.strip()}
    if not nomes:
        return {}, []
    mapa = mapear_ids_loja([f"app/{appid}" for appid in nomes], SHOP_STEAM)
    itad_por_app = {appid: mapa[f"app/{appid}"] for appid in nomes if mapa.get(f"app/{appid}")}
    if not itad_por_app:
        return {}, []

    cards_por_itad = {}
    for card in db.execute(text("""
        SELECT id, nome, itad_id FROM jogos
        WHERE itad_id = ANY(:itads) AND steam_id IS NULL AND epic_id IS NOT NULL
    """), {"itads": sorted(set(itad_por_app.values()))}).all():
        cards_por_itad.setdefault(card.itad_id, []).append(card)

    pares = [
        (appid, card)
        for appid, itad_id in itad_por_app.items()
        for card in cards_por_itad.get(itad_id, [])
        if not nome_generico(card.nome) and not nome_generico(nomes[appid])
        and nomes_compativeis(card.nome, nomes[appid])
    ]
    por_app = Counter(appid for appid, _ in pares)
    por_card = Counter(card.id for _, card in pares)
    ligacoes = {appid: card.id for appid, card in pares if por_app[appid] == 1 and por_card[card.id] == 1}

    duvidas = [
        f"Steam {appid} '{nomes[appid]}' x Epic "
        + " / ".join(f"{card.id} '{card.nome}'" for card in cards_por_itad[itad_id])
        for appid, itad_id in itad_por_app.items()
        if appid not in ligacoes and cards_por_itad.get(itad_id)
    ]
    return ligacoes, duvidas
