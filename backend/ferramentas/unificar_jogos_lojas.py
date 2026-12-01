"""
Reconhece o mesmo jogo na Steam e na Epic e une as linhas duplicadas.

Problema: o cadastro da Epic criava um jogo novo sempre que não encontrava o
epic_id, sem tentar casar com o jogo já cadastrado pela Steam. Assim, o mesmo
jogo podia aparecer duas vezes (uma linha só-Steam e outra só-Epic), cada uma
com metade dos preços.

Como o par é encontrado:
1. Cada oferta Epic é convertida no ID de jogo do IsThereAnyDeal (ITAD).
2. O ITAD devolve os AppIDs Steam desse mesmo jogo (só "app/", não pacotes).
3. Se existe um jogo só-Steam com esse AppID e os nomes são compatíveis
   (identidade_jogos.nomes_compativeis: similaridade >= LIMIAR_NOME depois de
   ignorar "Edição Standard", ™/® e numerais romanos, e nenhuma edição como
   Deluxe ou Gold em só um dos lados), o par é unido automaticamente. O nome é
   conferido porque o ITAD erra em títulos genéricos (ex.: ofertas chamadas só
   "Deluxe Edition" associadas à Deluxe de outro jogo).
4. Pares com nome divergente, edições diferentes, conflitos e coincidências só
   de nome vão para um CSV de revisão manual; nada é unido sem as duas evidências.
   Nomes genéricos ("Base Game", "Deluxe Edition") e os que quase somem na
   normalização para ASCII (só em japonês, chinês etc.) não entram nas
   coincidências só de nome.

Revisão manual: as decisões ficam em dados/unificacao_decisoes.json (ou no
arquivo de --decisoes), uma por card só-Epic (epic_id). "mesmo" une o card ao
jogo da Steam indicado (steam_id) quando os dois ainda estão separados;
"diferente" (outro jogo) e "edicao" (o mesmo jogo, mas outra edição, como
Deluxe x padrão, que continua em card próprio) tiram o par dos automáticos e
da revisão; "duvida" continua na revisão. Decisões que não dá para aplicar (o
jogo da Steam já tem outra oferta da Epic, por exemplo) são listadas para
resolver à mão.

Na união, o jogo da Steam é mantido e recebe os dados, ofertas, histórico
Epic, favoritos, alertas, auditorias e itens de vitrine do jogo da Epic, que
é removido. Cada união é registrada em mesclagens_jogos.

Da auditoria de conteúdo, o jogo unido fica com a mais restritiva das duas
(escolher_auditoria), exceto a pendência automática "Fora do catálogo", que
não esconde um jogo visível pela outra linha, e a exclusão por duplicidade.
A simulação lista os jogos que vão ficar ocultos e grava todos os pares em
logs/unificacao_jogos_pares.csv.

Também grava jogos.itad_id em todos os jogos com Epic resolvidos.

SEGURANÇA: por padrão apenas SIMULA. Para gravar, use --executar.

    python -m backend.ferramentas.unificar_jogos_lojas
    python -m backend.ferramentas.unificar_jogos_lojas --executar
    python -m backend.ferramentas.unificar_jogos_lojas --decisoes outro_arquivo.json

Requer a migração de 2026-11-23 (python -m backend.ferramentas.migrar_banco).
"""

import argparse
import csv
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import text

from ..banco_dados import engine
from ..servicos.identidade_jogos import LIMIAR_NOME, chave_titulo, edicoes_distintas, nome_generico, similaridade
from ..servicos.itad import SHOP_EPIC, SHOP_STEAM, ids_loja_por_itad, mapear_ids_loja

ARQUIVO_REVISAO = Path(__file__).resolve().parents[2] / "logs" / "unificacao_jogos_revisar.csv"
ARQUIVO_PARES = Path(__file__).resolve().parents[2] / "logs" / "unificacao_jogos_pares.csv"
ARQUIVO_DECISOES = Path(__file__).resolve().parent / "dados" / "unificacao_decisoes.json"
CAMPOS_CSV = ["motivo", "similaridade", "epic_jogo_id", "epic_nome", "epic_id",
              "steam_jogo_id", "steam_nome", "steam_id", "itad_id", "auditoria"]


def _carregar(conexao):
    jogos_epic = conexao.execute(text("""
        SELECT j.id, j.nome, j.epic_id, j.steam_id, o.offer_id
        FROM jogos j
        JOIN epic_ofertas o ON o.jogo_id = j.id
        WHERE j.epic_id IS NOT NULL
        ORDER BY j.id, o.id
    """)).all()
    return jogos_epic


def encontrar_pares(conexao):
    """Retorna (pares_automaticos, revisao, itad_por_jogo)."""
    linhas = _carregar(conexao)
    offers = [linha.offer_id for linha in linhas]
    print(f"Ofertas Epic: {len(offers)}")

    offer_para_itad = mapear_ids_loja(offers, SHOP_EPIC)
    itad_por_jogo = {}
    for linha in linhas:
        itad_id = offer_para_itad.get(linha.offer_id)
        if itad_id and linha.id not in itad_por_jogo:
            itad_por_jogo[linha.id] = itad_id
    print(f"Jogos com Epic resolvidos no ITAD: {len(itad_por_jogo)}")

    # Só jogos sem Steam são candidatos a duplicata.
    so_epic = {}
    for linha in linhas:
        if linha.steam_id is None and linha.id in itad_por_jogo and linha.id not in so_epic:
            so_epic[linha.id] = linha
    print(f"Jogos só-Epic resolvidos: {len(so_epic)}")

    itad_ids = sorted({itad_por_jogo[jogo_id] for jogo_id in so_epic})
    steam_por_itad = ids_loja_por_itad(itad_ids, SHOP_STEAM)
    appids = {
        item.split("/", 1)[1]
        for lista in steam_por_itad.values()
        for item in lista
        if item.startswith("app/")
    }
    jogos_steam = {
        linha.steam_id: linha
        for linha in conexao.execute(
            text("SELECT id, nome, steam_id, epic_id FROM jogos WHERE steam_id = ANY(:ids)"),
            {"ids": sorted(appids)},
        ).all()
    }

    pares, revisao = [], []
    steam_ja_usado = set()
    for jogo_id, epic in so_epic.items():
        itad_id = itad_por_jogo[jogo_id]
        apps = [i.split("/", 1)[1] for i in steam_por_itad.get(itad_id, []) if i.startswith("app/")]
        candidatos = [jogos_steam[a] for a in apps if a in jogos_steam]
        if not candidatos:
            continue

        base = {
            "itad_id": itad_id,
            "epic_jogo_id": epic.id,
            "epic_nome": epic.nome,
            "epic_id": epic.epic_id,
        }
        if len(candidatos) > 1:
            revisao.append({**base, "motivo": "ITAD aponta mais de um AppID Steam",
                            "steam_jogo_id": ";".join(str(c.id) for c in candidatos),
                            "steam_nome": " | ".join(c.nome for c in candidatos),
                            "steam_id": ";".join(c.steam_id for c in candidatos), "similaridade": ""})
            continue

        steam = candidatos[0]
        nota = similaridade(epic.nome, steam.nome)
        item = {**base, "steam_jogo_id": steam.id, "steam_nome": steam.nome,
                "steam_id": steam.steam_id, "similaridade": round(nota, 3)}

        if steam.epic_id:
            revisao.append({**item, "motivo": f"Jogo Steam já tem outra Epic ({steam.epic_id})"})
        elif steam.id in steam_ja_usado:
            revisao.append({**item, "motivo": "Outra linha Epic já foi unida a este jogo Steam"})
        elif edicoes := edicoes_distintas(epic.nome, steam.nome):
            revisao.append({**item, "motivo": f"Edições diferentes ({', '.join(sorted(edicoes))})"})
        elif nota < LIMIAR_NOME:
            revisao.append({**item, "motivo": "Nome diverge (possível tradução ou mapeamento errado do ITAD)"})
        else:
            steam_ja_usado.add(steam.id)
            pares.append(item)

    return pares, revisao, itad_por_jogo


def prever_visibilidade(conexao, pares):
    """Preenche par["auditoria"]: como o jogo unido vai ficar no catálogo."""
    auditorias = _auditorias(conexao, {p["steam_jogo_id"] for p in pares} | {p["epic_jogo_id"] for p in pares})
    for par in pares:
        mantida, removida = auditorias.get(par["steam_jogo_id"]), auditorias.get(par["epic_jogo_id"])
        escolha = escolher_auditoria(mantida, removida)
        par["auditoria"] = descrever_auditoria({"mantido": mantida, "removido": removida}.get(escolha))


def coincidencias_so_de_nome(conexao, ja_tratados):
    """Pares com o mesmo nome normalizado que o ITAD não confirmou (só revisão).

    Nomes genéricos ficam de fora: sem isso, uma oferta chamada só "Base Game"
    (chave vazia) casava com milhares de jogos de nome japonês ou chinês.
    """
    linhas = [
        linha for linha in conexao.execute(text("""
            SELECT id, nome, steam_id, epic_id FROM jogos
            WHERE (steam_id IS NULL) <> (epic_id IS NULL)
        """)).all()
        if not nome_generico(linha.nome)
    ]
    so_steam = {}
    for linha in linhas:
        if linha.steam_id:
            so_steam.setdefault(chave_titulo(linha.nome), []).append(linha)
    revisao = []
    for linha in linhas:
        if linha.epic_id and linha.id not in ja_tratados:
            iguais = so_steam.get(chave_titulo(linha.nome), [])
            if iguais:
                revisao.append({
                    "itad_id": "", "epic_jogo_id": linha.id, "epic_nome": linha.nome, "epic_id": linha.epic_id,
                    "steam_jogo_id": ";".join(str(s.id) for s in iguais),
                    "steam_nome": " | ".join(s.nome for s in iguais), "steam_id": ";".join(s.steam_id for s in iguais),
                    "similaridade": 1.0,
                    "motivo": "Mesmo nome, sem confirmação do ITAD" + (" (homônimos)" if len(iguais) > 1 else ""),
                })
    return revisao


def carregar_decisoes(caminho):
    """Decisões da revisão manual, por epic_id do card só-Epic. Sem arquivo, nenhuma."""
    caminho = Path(caminho)
    if not caminho.exists():
        return {}
    decisoes = {}
    for decisao in json.loads(caminho.read_text(encoding="utf-8")).get("decisoes", []):
        if decisao.get("decisao") not in ("mesmo", "diferente", "edicao", "duvida"):
            raise ValueError(f"Decisão inválida em {caminho}: {decisao}")
        decisoes[str(decisao["epic_id"])] = {
            **decisao,
            "steam_id": str(decisao["steam_id"]) if decisao.get("steam_id") else None,
            "candidatos": {str(appid) for appid in decisao.get("candidatos") or []},
        }
    return decisoes


def aplicar_decisoes(conexao, pares, revisao, decisoes, itad_por_jogo):
    """Aplica a revisão manual. Retorna (pares, revisao, resumo).

    "mesmo" vira par a unir (critério "revisao_manual") se o card só-Epic e o
    jogo só-Steam ainda existem separados; "diferente" e "edicao" (mesmo jogo,
    outra edição, que fica em card próprio) tiram o par dos automáticos e da
    revisão (se surgir um candidato novo, o card volta à revisão); "duvida"
    continua na revisão.
    """
    resumo = {"confirmados": [], "vetados": [], "diferentes": 0, "edicoes": 0, "duvidas": 0, "sem_acao": []}
    if not decisoes:
        return pares, revisao, resumo

    def descartado(epic_id, appids):
        decisao = decisoes.get(epic_id)
        return (decisao is not None and decisao["decisao"] in ("diferente", "edicao")
                and set(appids) <= decisao["candidatos"])

    confirmadas = {e: d for e, d in decisoes.items() if d["decisao"] == "mesmo" and d["steam_id"]}
    mantidos = []
    for par in pares:
        if descartado(par["epic_id"], {par["steam_id"]}):
            resumo["vetados"].append(par)
        elif confirmadas.get(par["epic_id"], {}).get("steam_id", par["steam_id"]) == par["steam_id"]:
            mantidos.append(par)
        # Senão a revisão escolheu outro jogo da Steam para este card: o par sai e entra o confirmado.
    pares = mantidos

    epics_em_pares = {par["epic_id"] for par in pares}
    steams_em_pares = {par["steam_jogo_id"] for par in pares}
    pendentes = {e: d for e, d in confirmadas.items() if e not in epics_em_pares}
    jogos_epic = {linha.epic_id: linha for linha in conexao.execute(
        text("SELECT id, nome, steam_id, epic_id FROM jogos WHERE epic_id = ANY(:ids)"),
        {"ids": sorted(pendentes)}).all()}
    jogos_steam = {linha.steam_id: linha for linha in conexao.execute(
        text("SELECT id, nome, steam_id, epic_id FROM jogos WHERE steam_id = ANY(:ids)"),
        {"ids": sorted({d["steam_id"] for d in pendentes.values()})}).all()}
    for epic_id, decisao in pendentes.items():
        epic, steam = jogos_epic.get(epic_id), jogos_steam.get(decisao["steam_id"])
        if epic is not None and steam is not None and epic.id == steam.id:
            continue  # já unidos numa execução anterior
        descricao = (f"Epic '{epic.nome if epic else decisao.get('epic_nome') or epic_id}' -> "
                     f"Steam '{steam.nome if steam else decisao.get('steam_nome') or decisao['steam_id']}'")
        if epic is None or steam is None:
            problema = "um dos dois jogos não existe mais no banco"
        elif epic.steam_id:
            problema = "o card da Epic já foi unido a outro jogo da Steam"
        elif steam.epic_id:
            problema = f"o jogo da Steam já tem outra oferta da Epic ({steam.epic_id})"
        elif steam.id in steams_em_pares:
            problema = "outro card da Epic já vai ser unido a este jogo da Steam"
        else:
            par = {
                "motivo": "Confirmado na revisão manual", "criterio": "revisao_manual",
                "similaridade": round(similaridade(epic.nome, steam.nome), 3),
                "itad_id": itad_por_jogo.get(epic.id, ""),
                "epic_jogo_id": epic.id, "epic_nome": epic.nome, "epic_id": epic.epic_id,
                "steam_jogo_id": steam.id, "steam_nome": steam.nome, "steam_id": steam.steam_id,
            }
            pares.append(par)
            resumo["confirmados"].append(par)
            epics_em_pares.add(epic_id)
            steams_em_pares.add(steam.id)
            continue
        resumo["sem_acao"].append(f"{descricao}: {problema}")

    restante = []
    for item in revisao:
        decisao = decisoes.get(item["epic_id"])
        if item["epic_id"] in epics_em_pares:
            continue
        if descartado(item["epic_id"], [a for a in str(item.get("steam_id") or "").split(";") if a]):
            resumo["edicoes" if decisao["decisao"] == "edicao" else "diferentes"] += 1
            continue
        if decisao is not None and decisao["decisao"] == "duvida":
            resumo["duvidas"] += 1
            item = {**item, "motivo": f"{item['motivo']} [dúvida na revisão manual]"}
        restante.append(item)
    return pares, restante, resumo


# Tabelas com chave única (usuario_id, jogo_id): move o que não conflita e
# descarta o restante (o usuário já tem o item no jogo mantido).
TABELAS_USUARIO_JOGO = ("favoritos", "historico_favoritos", "alertas_preco")

# Auditoria de conteúdo (uma por jogo; "pendente" e "excluido" escondem o jogo do catálogo).
MOTIVO_FORA_DO_CATALOGO = "Fora do catálogo"
MOTIVO_DUPLICADO = "Duplicado ou redundante"
PESO_STATUS = {"aprovado": 1, "restrito": 1, "pendente": 2, "excluido": 3}


def _sinal_fraco(auditoria):
    """Pendência automática "Fora do catálogo": a Curadoria a cria para jogos da mesma
    desenvolvedora/publicadora de um jogo excluído. É só um aviso para revisão."""
    return (auditoria is not None and auditoria["status"] == "pendente"
            and auditoria["origem"] == "automatico" and auditoria["motivo"] == MOTIVO_FORA_DO_CATALOGO)


def escolher_auditoria(mantida, removida):
    """Qual auditoria o jogo unido herda: "mantido", "removido" ou None (fica sem auditoria).

    Vale a mais restritiva, porque é o mesmo jogo (conteúdo sensível, por exemplo, vale
    nas duas lojas). Duas exceções: a exclusão por duplicidade perde o sentido com a
    união, e o sinal fraco não esconde um jogo que estava visível pela outra linha.
    Em empate fica a do jogo mantido.
    """
    def peso(auditoria):
        if auditoria is None or auditoria["motivo"] == MOTIVO_DUPLICADO:
            return 0
        return PESO_STATUS.get(auditoria["status"], 2)

    pesos = {"mantido": peso(mantida), "removido": peso(removida)}
    if _sinal_fraco(mantida) and pesos["removido"] <= 1:
        pesos["mantido"] = 0
    if _sinal_fraco(removida) and pesos["mantido"] <= 1:
        pesos["removido"] = 0
    escolha = max(("mantido", "removido"), key=pesos.get)
    return escolha if pesos[escolha] else None


def descrever_auditoria(auditoria):
    if auditoria is None or auditoria["status"] not in ("pendente", "excluido"):
        return "visível"
    return f"oculto: {auditoria['status']} ({auditoria['origem']}, {auditoria['motivo'] or 'sem motivo'})"


def _auditorias(conexao, jogo_ids):
    linhas = conexao.execute(text("""
        SELECT id, jogo_id, status, origem, motivo FROM auditorias_conteudo WHERE jogo_id = ANY(:ids)
    """), {"ids": list(jogo_ids)}).mappings().all()
    return {linha["jogo_id"]: dict(linha) for linha in linhas}


def _unir_auditorias(conexao, p, nome_mantido):
    """Deixa no jogo mantido só a auditoria escolhida; o histórico da outra é religado a ela."""
    auditorias = _auditorias(conexao, (p["manter"], p["remover"]))
    mantida, removida = auditorias.get(p["manter"]), auditorias.get(p["remover"])
    escolha = escolher_auditoria(mantida, removida)
    fica = {"mantido": mantida, "removido": removida}.get(escolha)
    descartadas = [a for a in (mantida, removida) if a is not None and a is not fica]
    for auditoria in descartadas:
        if fica is not None:
            # Senão o ON DELETE CASCADE apagaria o histórico junto com a auditoria descartada.
            conexao.execute(text("UPDATE auditorias_conteudo_historico SET auditoria_id = :fica WHERE auditoria_id = :sai"),
                            {"fica": fica["id"], "sai": auditoria["id"]})
        conexao.execute(text("DELETE FROM auditorias_conteudo WHERE id = :id"), {"id": auditoria["id"]})
    if escolha == "removido":
        conexao.execute(text("UPDATE auditorias_conteudo SET jogo_id = :manter, nome_jogo = :nome WHERE id = :id"),
                        {"manter": p["manter"], "nome": nome_mantido[:255], "id": fica["id"]})
    conexao.execute(text("UPDATE jogos SET status_auditoria = :status WHERE id = :manter"),
                    {"status": fica["status"] if fica else "nao_avaliado", "manter": p["manter"]})
    return {
        "herdada_de": escolha,
        "resultado": descrever_auditoria(fica),
        "descartadas": [{k: a[k] for k in ("status", "origem", "motivo")} for a in descartadas],
    }


def unir(conexao, manter_id, remover_id, criterio, detalhes):
    """Une o jogo `remover_id` (só-Epic) ao `manter_id` (só-Steam)."""
    p = {"manter": manter_id, "remover": remover_id}
    removido = conexao.execute(text("SELECT * FROM jogos WHERE id = :remover FOR UPDATE"), p).mappings().one()
    mantido = conexao.execute(text("SELECT * FROM jogos WHERE id = :manter FOR UPDATE"), p).mappings().one()
    if mantido["epic_id"] or removido["steam_id"]:
        raise RuntimeError("Par deixou de ser só-Steam + só-Epic; nada foi alterado.")

    # epic_id é único: libera no removido antes de gravar no mantido.
    conexao.execute(text("UPDATE jogos SET epic_id = NULL WHERE id = :remover"), p)
    conexao.execute(text("""
        UPDATE jogos m SET
            epic_id = r.epic_id_original,
            url_epic = COALESCE(m.url_epic, r.url_epic),
            descricao_epic = COALESCE(m.descricao_epic, r.descricao_epic),
            url_imagem_epic = COALESCE(m.url_imagem_epic, r.url_imagem_epic),
            preco_base_epic = COALESCE(m.preco_base_epic, r.preco_base_epic),
            itad_id = COALESCE(m.itad_id, :itad_id),
            visualizacoes = m.visualizacoes + r.visualizacoes,
            eh_brasileiro = m.eh_brasileiro OR r.eh_brasileiro,
            updated_at = now()
        FROM (SELECT j.*, CAST(:epic_id AS VARCHAR) AS epic_id_original FROM jogos j WHERE j.id = :remover) r
        WHERE m.id = :manter
    """), {**p, "epic_id": removido["epic_id"], "itad_id": detalhes.get("itad_id")})

    movidos = {}
    for tabela in ("epic_ofertas", "historico_precos", "auditorias_conteudo_historico",
                   "notificacoes_usuario", "vitrine_itens"):
        movidos[tabela] = conexao.execute(
            text(f"UPDATE {tabela} SET jogo_id = :manter WHERE jogo_id = :remover"), p
        ).rowcount
    movidos["edicoes"] = conexao.execute(
        text("UPDATE jogos SET jogo_base_id = :manter WHERE jogo_base_id = :remover"), p).rowcount
    movidos["usuarios_recomendacao"] = conexao.execute(
        text("UPDATE usuarios SET jogo_recomendado_id = :manter WHERE jogo_recomendado_id = :remover"), p).rowcount

    # Um registro por jogo: o do mantido prevalece se já tiver.
    movidos["epic_catalogo"] = conexao.execute(text("""
        UPDATE epic_catalogo SET jogo_id = :manter
        WHERE jogo_id = :remover
          AND NOT EXISTS (SELECT 1 FROM epic_catalogo WHERE jogo_id = :manter)
    """), p).rowcount
    movidos["auditoria"] = _unir_auditorias(conexao, p, mantido["nome"])

    for tabela in TABELAS_USUARIO_JOGO:
        movidos[tabela] = conexao.execute(text(f"""
            UPDATE {tabela} t SET jogo_id = :manter
            WHERE t.jogo_id = :remover
              AND NOT EXISTS (SELECT 1 FROM {tabela} o WHERE o.jogo_id = :manter AND o.usuario_id = t.usuario_id)
        """), p).rowcount

    # O que sobrou (duplicado no mantido) cai pelo ON DELETE CASCADE.
    conexao.execute(text("DELETE FROM jogos WHERE id = :remover"), p)

    conexao.execute(text("""
        INSERT INTO mesclagens_jogos
            (jogo_mantido_id, jogo_removido_id, nome_mantido, nome_removido,
             steam_id, epic_id, itad_id, criterio, detalhes)
        VALUES (:manter, :remover, :nome_mantido, :nome_removido,
                :steam_id, :epic_id, :itad_id, :criterio, CAST(:detalhes AS JSONB))
    """), {
        **p,
        "nome_mantido": mantido["nome"], "nome_removido": removido["nome"],
        "steam_id": mantido["steam_id"], "epic_id": removido["epic_id"],
        "itad_id": detalhes.get("itad_id"), "criterio": criterio,
        "detalhes": json.dumps({**detalhes, "movidos": movidos}, ensure_ascii=False, default=str),
    })
    return movidos


def gravar_csv(caminho, linhas):
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with caminho.open("w", newline="", encoding="utf-8-sig") as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=CAMPOS_CSV, extrasaction="ignore")
        escritor.writeheader()
        escritor.writerows(linhas)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--executar", action="store_true", help="grava as uniões (sem isto, só simula)")
    parser.add_argument("--limite", type=int, default=None, help="une no máximo N pares")
    parser.add_argument("--decisoes", type=Path, default=ARQUIVO_DECISOES,
                        help=f"decisões da revisão manual (padrão: {ARQUIVO_DECISOES.name}, se existir)")
    args = parser.parse_args()

    inicio = datetime.now()
    decisoes = carregar_decisoes(args.decisoes)
    with engine.connect() as conexao:
        banco = conexao.execute(text("SELECT current_database()")).scalar()
        print(f"Banco: {banco} | modo: {'EXECUÇÃO' if args.executar else 'SIMULAÇÃO'}")
        pares, revisao, itad_por_jogo = encontrar_pares(conexao)
        tratados = {p["epic_jogo_id"] for p in pares} | {r["epic_jogo_id"] for r in revisao}
        revisao += coincidencias_so_de_nome(conexao, tratados)
        pares, revisao, resumo = aplicar_decisoes(conexao, pares, revisao, decisoes, itad_por_jogo)
        prever_visibilidade(conexao, pares)

    if decisoes:
        print(f"\nRevisão manual ({args.decisoes}): {len(decisoes)} decisões")
        print(f"  Confirmados como o mesmo jogo (entram na união): {len(resumo['confirmados'])}")
        print(f"  Vetados entre os automáticos: {len(resumo['vetados'])}")
        for par in resumo["vetados"]:
            motivo = "edição diferente" if decisoes[par["epic_id"]]["decisao"] == "edicao" else "jogos diferentes"
            print(f"    Epic '{par['epic_nome']}' -> Steam '{par['steam_nome']}' ({motivo})")
        print(f"  Decididos como jogos diferentes (saem da revisão): {resumo['diferentes']}")
        print(f"  Decididos como outra edição do mesmo jogo (ficam em cards separados): {resumo['edicoes']}")
        print(f"  Marcados como dúvida (continuam na revisão): {resumo['duvidas']}")
        if resumo["sem_acao"]:
            print(f"  Sem como aplicar, resolver à mão: {len(resumo['sem_acao'])}")
            for linha in resumo["sem_acao"]:
                print(f"    {linha}")

    if args.limite is not None:
        pares = pares[:args.limite]

    manuais = sum(par.get("criterio") == "revisao_manual" for par in pares)
    print(f"\nPares a unir: {len(pares)} ({len(pares) - manuais} por ITAD + nome, {manuais} pela revisão manual)")
    for par in pares[:20]:
        print(f"  [{par['similaridade']:.2f}] Epic {par['epic_jogo_id']} '{par['epic_nome']}' "
              f"-> Steam {par['steam_jogo_id']} '{par['steam_nome']}' ({par['steam_id']})")
    if len(pares) > 20:
        print(f"  ... e mais {len(pares) - 20}")
    ocultos = [par for par in pares if par["auditoria"] != "visível"]
    print(f"Depois da união, {len(pares) - len(ocultos)} ficam visíveis e {len(ocultos)} ficam ocultos "
          "até a Curadoria revisar:")
    for par in ocultos:
        print(f"  Steam {par['steam_jogo_id']} '{par['steam_nome']}' -> {par['auditoria']}")
    gravar_csv(ARQUIVO_PARES, [{**par, "motivo": par.get("motivo", "Unir (ITAD + nome)")} for par in pares])
    print(f"Lista completa dos pares: {ARQUIVO_PARES}")

    gravar_csv(ARQUIVO_REVISAO, revisao)
    motivos = {}
    for item in revisao:
        chave = item["motivo"].split(" (")[0]
        motivos[chave] = motivos.get(chave, 0) + 1
    print(f"\nPara revisão manual: {len(revisao)} -> {ARQUIVO_REVISAO}")
    for motivo, quantidade in sorted(motivos.items(), key=lambda x: -x[1]):
        print(f"  {motivo}: {quantidade}")

    if not args.executar:
        print("\nSIMULAÇÃO: nada foi gravado. Use --executar para aplicar.")
        return

    with engine.begin() as conexao:
        atualizados = 0
        for jogo_id, itad_id in itad_por_jogo.items():
            atualizados += conexao.execute(
                text("UPDATE jogos SET itad_id = :itad WHERE id = :id AND itad_id IS DISTINCT FROM :itad"),
                {"itad": itad_id, "id": jogo_id},
            ).rowcount
    print(f"\nitad_id gravado/atualizado em {atualizados} jogos.")

    unidos = falhas = 0
    for par in pares:
        try:
            with engine.begin() as conexao:
                unir(conexao, par["steam_jogo_id"], par["epic_jogo_id"], par.get("criterio", "itad+nome"), par)
            unidos += 1
        except Exception as erro:
            falhas += 1
            print(f"  Falha ao unir Epic {par['epic_jogo_id']} -> Steam {par['steam_jogo_id']}: {erro}")

    with engine.begin() as conexao:
        conexao.execute(text("REFRESH MATERIALIZED VIEW CONCURRENTLY precos_atuais"))

    print(f"\nUnidos: {unidos} | falhas: {falhas} | duração: {datetime.now() - inicio}")


if __name__ == "__main__":
    main()
