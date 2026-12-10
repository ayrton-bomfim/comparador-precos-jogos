"""
Coleta diária da PlayStation Store (PS4 e PS5) para a área de console.

1. Lista todos os jogos da categoria "Todos os jogos" da loja brasileira
   (~13 mil) e cadastra os novos em console_jogos. Jogos que saíram da loja
   ficam inativos (só quando a listagem veio completa).
2. Consulta cada jogo (uma requisição traz todas as edições e preços) e grava
   console_edicoes, o resumo de preço em console_jogos e uma linha em
   console_historico_precos sempre que o preço de uma edição muda.
3. Liga os jogos novos ao mesmo jogo do catálogo de PC, quando possível
   (backend/servicos/ligacao_console.py).

Os jogos de console não entram em jogos/historico_precos: a área é separada do PC.

Execução avulsa, a partir da raiz do projeto:

    python -m backend.coletores.coleta_playstation             (banco do .env)
    set DESCTRL_ENV=dev && python -m backend.coletores.coleta_playstation
    python -m backend.coletores.coleta_playstation --limite 200   (teste rápido)
"""

import argparse
import json
import time
from datetime import datetime, timezone

from sqlalchemy import text

from ..banco_dados import SessionLocal
from ..servicos import playstation_store as ps
from ..servicos.ligacao_console import ligar_console_pc

LOJA = "playstation"
COBERTURA_MINIMA = 0.9
TAMANHO_BLOCO = 500
# Consultas simultâneas à loja. Teste de 10/12/2026: 12 dobrou a velocidade
# (28 jogos/s contra 14 com 6), sem nenhum 429.
PARALELOS = 12


def _json(linhas):
    return json.dumps(linhas, default=str, ensure_ascii=False)


def _blocos(linhas):
    for inicio in range(0, len(linhas), TAMANHO_BLOCO):
        yield linhas[inicio:inicio + TAMANHO_BLOCO]


def _cadastrar_catalogo(db, conceitos):
    linhas = [
        {
            "id_loja": cid,
            "nome": (dados["nome"] or cid)[:255],
            "imagem_capa": dados["imagens"]["capa"],
            "imagem_banner": dados["imagens"]["banner"],
            "url_loja": ps.url_conceito(cid),
            "posicao_loja": dados.get("posicao"),
        }
        for cid, dados in conceitos.items()
    ]
    novos = 0
    for bloco in _blocos(linhas):
        novos += db.execute(text("""
            INSERT INTO console_jogos (
                loja, id_loja, nome, imagem_capa, imagem_banner, url_loja, posicao_loja, ativo
            )
            SELECT :loja, v.id_loja, v.nome, v.imagem_capa, v.imagem_banner, v.url_loja, v.posicao_loja, TRUE
            FROM jsonb_to_recordset(CAST(:dados AS jsonb)) AS v(
                id_loja text, nome text, imagem_capa text, imagem_banner text, url_loja text,
                posicao_loja integer
            )
            ON CONFLICT (loja, id_loja) DO UPDATE SET
                nome = EXCLUDED.nome,
                posicao_loja = EXCLUDED.posicao_loja,
                imagem_capa = COALESCE(EXCLUDED.imagem_capa, console_jogos.imagem_capa),
                imagem_banner = COALESCE(EXCLUDED.imagem_banner, console_jogos.imagem_banner),
                url_loja = EXCLUDED.url_loja,
                ativo = TRUE,
                updated_at = now()
            RETURNING (xmax = 0) AS inserido
        """), {"loja": LOJA, "dados": _json(bloco)}).scalars().all().count(True)
    return novos


def _desativar_ausentes(db, ids_presentes):
    return db.execute(text("""
        UPDATE console_jogos SET ativo = FALSE, updated_at = now()
        WHERE loja = :loja AND ativo AND NOT (id_loja = ANY(:ids))
    """), {"loja": LOJA, "ids": list(ids_presentes)}).rowcount


def _gravar_detalhes(db, detalhes, agora):
    """Grava edições, histórico e o resumo de preço dos jogos consultados."""
    jogos, edicoes = [], []
    for cid, dados in detalhes.items():
        if dados is None:
            # Nenhuma edição à venda (anunciado, retirado de venda...).
            jogos.append({"id_loja": cid, "sem_venda": True})
            continue
        principal = next(e for e in dados["edicoes"] if e["id_loja"] == dados["edicao_principal_id"])
        jogos.append({
            "id_loja": cid,
            "sem_venda": False,
            "plataformas": dados["plataformas"],
            "generos": dados["generos"],
            "publicadora": (dados["publicadora"] or "")[:255] or None,
            "data_lancamento": dados["data_lancamento"],
            "classificacao_indicativa": (dados["classificacao_indicativa"] or "")[:60] or None,
            "descricao": dados["descricao"],
            "imagem_capa": dados["imagens"]["capa"],
            "imagem_banner": dados["imagens"]["banner"],
            "edicao_principal_id": principal["id_loja"],
            "preco_atual": principal["preco_atual"],
            "preco_base": principal["preco_base"],
            "desconto": principal["desconto"],
            "preco_assinante": principal["preco_assinante"],
            "incluso_assinatura": any(e["incluso_assinatura"] for e in dados["edicoes"]),
            "gratuito": principal["gratuito"],
            "promocao_fim": principal["promocao_fim"],
        })
        for edicao in dados["edicoes"]:
            edicoes.append({**edicao, "conceito": cid, "nome": edicao["nome"][:255]})

    for bloco in _blocos(jogos):
        db.execute(text("""
            UPDATE console_jogos AS c SET
                plataformas = CASE WHEN v.sem_venda THEN c.plataformas ELSE v.plataformas END,
                generos = CASE WHEN v.sem_venda THEN c.generos ELSE v.generos END,
                publicadora = CASE WHEN v.sem_venda THEN c.publicadora ELSE v.publicadora END,
                data_lancamento = CASE WHEN v.sem_venda THEN c.data_lancamento ELSE v.data_lancamento END,
                classificacao_indicativa = CASE WHEN v.sem_venda THEN c.classificacao_indicativa
                                                ELSE v.classificacao_indicativa END,
                descricao = CASE WHEN v.sem_venda THEN c.descricao ELSE v.descricao END,
                imagem_capa = COALESCE(c.imagem_capa, v.imagem_capa),
                imagem_banner = COALESCE(c.imagem_banner, v.imagem_banner),
                edicao_principal_id = v.edicao_principal_id,
                preco_atual = v.preco_atual,
                preco_base = v.preco_base,
                desconto = COALESCE(v.desconto, 0),
                preco_assinante = v.preco_assinante,
                incluso_assinatura = COALESCE(v.incluso_assinatura, FALSE),
                gratuito = COALESCE(v.gratuito, FALSE),
                promocao_fim = v.promocao_fim,
                preco_atualizado_em = :agora,
                updated_at = now()
            FROM jsonb_to_recordset(CAST(:dados AS jsonb)) AS v(
                id_loja text, sem_venda boolean, plataformas jsonb, generos jsonb, publicadora text,
                data_lancamento date, classificacao_indicativa text, descricao text,
                imagem_capa text, imagem_banner text, edicao_principal_id text,
                preco_atual numeric, preco_base numeric, desconto integer, preco_assinante numeric,
                incluso_assinatura boolean, gratuito boolean, promocao_fim timestamptz
            )
            WHERE c.loja = :loja AND c.id_loja = v.id_loja
        """), {"loja": LOJA, "dados": _json(bloco), "agora": agora})

    colunas = """
        conceito text, id_loja text, nome text, tipo text, plataformas jsonb,
        preco_atual numeric, preco_base numeric, desconto integer, preco_assinante numeric,
        incluso_assinatura boolean, gratuito boolean, promocao_fim timestamptz
    """
    mudancas = 0
    for bloco in _blocos(edicoes):
        parametros = {"loja": LOJA, "dados": _json(bloco), "agora": agora}
        db.execute(text(f"""
            INSERT INTO console_edicoes (
                console_jogo_id, id_loja, nome, tipo, plataformas, preco_atual, preco_base, desconto,
                preco_assinante, incluso_assinatura, gratuito, promocao_fim, ativo, atualizado_em
            )
            SELECT c.id, v.id_loja, v.nome, v.tipo, v.plataformas, v.preco_atual, v.preco_base,
                   COALESCE(v.desconto, 0), v.preco_assinante, COALESCE(v.incluso_assinatura, FALSE),
                   COALESCE(v.gratuito, FALSE), v.promocao_fim, TRUE, :agora
            FROM jsonb_to_recordset(CAST(:dados AS jsonb)) AS v({colunas})
            JOIN console_jogos c ON c.loja = :loja AND c.id_loja = v.conceito
            ON CONFLICT (id_loja) DO UPDATE SET
                console_jogo_id = EXCLUDED.console_jogo_id,
                nome = EXCLUDED.nome,
                tipo = EXCLUDED.tipo,
                plataformas = EXCLUDED.plataformas,
                preco_atual = EXCLUDED.preco_atual,
                preco_base = EXCLUDED.preco_base,
                desconto = EXCLUDED.desconto,
                preco_assinante = EXCLUDED.preco_assinante,
                incluso_assinatura = EXCLUDED.incluso_assinatura,
                gratuito = EXCLUDED.gratuito,
                promocao_fim = EXCLUDED.promocao_fim,
                ativo = TRUE,
                atualizado_em = EXCLUDED.atualizado_em
        """), parametros)
        # Histórico: só quando o preço ou a promoção difere do último registro da edição
        # (mesmo critério do histórico de PC: a simples passagem do dia não gera linha).
        mudancas += db.execute(text(f"""
            INSERT INTO console_historico_precos (
                edicao_id, preco_atual, preco_base, desconto, preco_assinante, promocao_fim, data_coleta
            )
            SELECT e.id, v.preco_atual, v.preco_base, COALESCE(v.desconto, 0), v.preco_assinante,
                   v.promocao_fim, :agora
            FROM jsonb_to_recordset(CAST(:dados AS jsonb)) AS v({colunas})
            JOIN console_edicoes e ON e.id_loja = v.id_loja
            LEFT JOIN LATERAL (
                SELECT h.preco_atual, h.preco_base, h.preco_assinante, h.promocao_fim
                FROM console_historico_precos h
                WHERE h.edicao_id = e.id
                ORDER BY h.data_coleta DESC, h.id DESC
                LIMIT 1
            ) u ON TRUE
            WHERE v.preco_atual IS NOT NULL
              AND (u.preco_atual IS NULL
                   OR u.preco_atual IS DISTINCT FROM v.preco_atual
                   OR u.preco_base IS DISTINCT FROM v.preco_base
                   OR u.preco_assinante IS DISTINCT FROM v.preco_assinante
                   OR u.promocao_fim IS DISTINCT FROM v.promocao_fim)
        """), parametros).rowcount

    # Edições que sumiram dos jogos consultados.
    consultados = list(detalhes)
    vistas = [e["id_loja"] for e in edicoes]
    for inicio in range(0, len(consultados), 2000):
        db.execute(text("""
            UPDATE console_edicoes e SET ativo = FALSE
            FROM console_jogos c
            WHERE e.console_jogo_id = c.id AND c.loja = :loja AND c.id_loja = ANY(:conceitos)
              AND e.ativo AND NOT (e.id_loja = ANY(:vistas))
        """), {"loja": LOJA, "conceitos": consultados[inicio:inicio + 2000], "vistas": vistas})
    return len(edicoes), mudancas


def coletar_playstation(paralelos=PARALELOS, limite=None):
    inicio = time.monotonic()
    agora = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        print("PlayStation Store: listando o catálogo...")
        catalogo = ps.listar_conceitos()
        conceitos = catalogo["conceitos"]
        cobertura_catalogo = len(conceitos) / max(catalogo["total_loja"], 1)
        print(f"  {len(conceitos)} jogos listados (loja informa {catalogo['total_loja']}).")

        novos = _cadastrar_catalogo(db, conceitos)
        desativados = 0
        if limite is None and cobertura_catalogo >= COBERTURA_MINIMA:
            desativados = _desativar_ausentes(db, conceitos)
        db.commit()
        print(f"  {novos} jogos novos, {desativados} saíram da loja.")

        ids = sorted(conceitos)[:limite] if limite else sorted(conceitos)
        print(f"PlayStation Store: consultando preços de {len(ids)} jogos ({paralelos} em paralelo)...")

        def progresso(feitos, total):
            if feitos % 1000 == 0 or feitos == total:
                print(f"  {feitos}/{total} ({time.monotonic() - inicio:.0f}s)")

        detalhes, falhas = ps.detalhar_varios(ids, paralelos=paralelos, ao_progredir=progresso)
        total_edicoes, mudancas = _gravar_detalhes(db, detalhes, agora)
        db.commit()

        # Reavalia todas as ligações automáticas: o catálogo de PC e as datas mudam.
        ligacao = ligar_console_pc(db, refazer=True)
        print(f"  Ligação com o PC: {ligacao}")

        cobertura = len(detalhes) / max(len(ids), 1)
        com_preco = sum(1 for d in detalhes.values() if d)
        if falhas:
            exemplos = list(falhas.items())[:3]
            print(f"  {len(falhas)} jogos falharam. Exemplos: {exemplos}")
        status = "concluida" if cobertura >= COBERTURA_MINIMA and cobertura_catalogo >= COBERTURA_MINIMA else "falha"
        return {
            "status": status,
            "fonte": "PlayStation Store (GraphQL)",
            "cobertura": cobertura,
            "cobertura_catalogo": round(cobertura_catalogo, 4),
            "jogos_listados": len(conceitos),
            "jogos_novos": novos,
            "jogos_desativados": desativados,
            "jogos_com_preco": com_preco,
            "edicoes": total_edicoes,
            "novos_registros": mudancas,
            "falhas": len(falhas),
            "ligacao_pc": ligacao,
            "duracao_segundos": round(time.monotonic() - inicio, 1),
        }
    except ps.ErroPlayStationStore as erro:
        db.rollback()
        print(f"ERRO PlayStation Store: {erro}")
        return {"status": "falha", "fonte": "PlayStation Store (GraphQL)", "erro": str(erro)}
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description="Coleta da PlayStation Store para a área de console.")
    parser.add_argument("--limite", type=int, default=None, help="consulta só os N primeiros jogos (teste).")
    parser.add_argument("--paralelos", type=int, default=PARALELOS)
    args = parser.parse_args()
    resultado = coletar_playstation(paralelos=args.paralelos, limite=args.limite)
    print(json.dumps(resultado, ensure_ascii=False, indent=2, default=str))
    raise SystemExit(0 if resultado["status"] == "concluida" else 1)


if __name__ == "__main__":
    main()
