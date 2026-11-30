# -*- coding: utf-8 -*-
"""Avalia os alertas de preço depois da coleta e avisa no site e por e-mail.

Regras:
- O preço de cada loja vem da regra única de promoções (servicos/promocoes.py):
  promoção com data de fim no passado não conta como ativa, e um registro em
  que não dá para confiar (loja com coleta atrasada) não dispara aviso.
- Cada canal (site e e-mail) guarda seu próprio "já avisado", para que a falha
  de um não bloqueie nem duplique o outro.
- Depois de avisar, só avisa de novo quando a condição deixa de valer e volta,
  ou quando o preço cai pelo menos 5% abaixo do último preço avisado.
- Só entram alertas de jogos que continuam nos favoritos do usuário.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import exists, func, or_, update

from ..banco_dados import SessionLocal
from ..modelos import AlertaPreco, Favorito, Jogo, NotificacaoUsuario, Usuario
from .email_alertas import enviar_alerta_preco
from .email_service import RESEND_FROM_EMAIL
from .promocoes import precos_vigentes

NOMES_LOJAS = {"steam": "Steam", "epic": "Epic Games Store"}

# Para avisar outra vez durante a mesma condição, o preço precisa cair ao menos
# 5% em relação ao último preço avisado (evita avisos por variações mínimas).
FATOR_NOVA_QUEDA = Decimal("0.95")

# Remetente de testes do Resend: só entrega para o dono da conta Resend.
REMETENTE_TESTE_RESEND = "onboarding@resend.dev"

TAMANHO_TITULO_NOTIFICACAO = 180


def _dinheiro(valor) -> str:
    numero = Decimal(str(valor or 0)).quantize(Decimal("0.01"))
    inteiro, centavos = f"{numero:.2f}".split(".")
    grupos = []
    while inteiro:
        grupos.append(inteiro[-3:])
        inteiro = inteiro[:-3]
    return "R$ " + ".".join(reversed(grupos)) + "," + centavos


def _decimal(valor) -> Decimal | None:
    return None if valor is None else Decimal(str(valor))


def _url_loja(jogo, loja: str) -> str | None:
    if loja == "steam":
        return jogo.url_steam or (
            f"https://store.steampowered.com/app/{jogo.steam_id}/"
            if jogo.steam_id
            else None
        )
    return jogo.url_epic


def _imagem(jogo, loja: str) -> str:
    if loja == "steam" and jogo.url_imagem_steam:
        return jogo.url_imagem_steam
    if loja == "epic" and jogo.url_imagem_epic:
        return jogo.url_imagem_epic
    if jogo.steam_id:
        return (
            "https://shared.akamai.steamstatic.com/store_item_assets/"
            f"steam/apps/{jogo.steam_id}/header.jpg"
        )
    return "https://desctrl.com.br/favicon.ico"


def _avaliar_condicao(alerta, situacao_jogo: dict):
    """Confere o alerta contra o preço vigente de cada loja escolhida.

    Retorna (melhor, desconhecidas):
    - melhor: (loja, dados) da loja que atende ao alerta pelo menor preço, ou None;
    - desconhecidas: lojas cujo registro não permite saber se o alerta vale agora.
    Lojas sem nenhum histórico são ignoradas.
    """
    candidatas, desconhecidas = [], set()
    alvo = _decimal(alerta.preco_alvo)
    for loja in alerta.lojas or []:
        dados = situacao_jogo.get(loja)
        if dados is None:
            continue
        if alerta.condicao == "promocao":
            if dados["estado"] == "ativa":
                candidatas.append((loja, dados))
            elif dados["estado"] == "desconhecida":
                desconhecidas.add(loja)
        elif dados["preco"] is None:
            desconhecidas.add(loja)
        elif alvo is not None and _decimal(dados["preco"]) <= alvo:
            candidatas.append((loja, dados))

    melhor = min(candidatas, key=lambda item: _decimal(item[1]["preco"])) if candidatas else None
    return melhor, desconhecidas


def _textos_aviso(*, nome, condicao, loja, preco, desconto, preco_alvo, preco_avisado_antes):
    """Título e mensagem do aviso no site e o texto de prévia do e-mail."""
    loja_nome = NOMES_LOJAS[loja]
    preco_txt = _dinheiro(preco)
    if preco_avisado_antes is not None:
        antes_txt = _dinheiro(preco_avisado_antes)
        return (
            f"Caiu ainda mais: {nome}",
            f"{nome} baixou para {preco_txt} na {loja_nome}. No último aviso, estava por {antes_txt}.",
            f"{nome} caiu ainda mais: agora {preco_txt} na {loja_nome} (antes {antes_txt}).",
        )
    if condicao == "preco_alvo":
        alvo_txt = _dinheiro(preco_alvo)
        return (
            f"Preço-alvo atingido: {nome}",
            f"{nome} está por {preco_txt} na {loja_nome}, dentro do seu preço-alvo de {alvo_txt}.",
            f"{nome} atingiu seu preço-alvo de {alvo_txt}: agora {preco_txt} na {loja_nome}.",
        )
    return (
        f"Promoção encontrada: {nome}",
        f"{nome} está com {desconto}% de desconto na {loja_nome}: agora {preco_txt}.",
        f"{nome} está com {desconto}% de desconto na {loja_nome}: agora {preco_txt}.",
    )


def _rearmar(alerta) -> bool:
    """Volta os dois canais ao estado "ainda não avisado". Diz se algo mudou."""
    if not (alerta.ultima_condicao_ativa or alerta.ultima_condicao_site_ativa):
        return False
    alerta.ultima_condicao_ativa = False
    alerta.ultima_condicao_site_ativa = False
    return True


def _registrar_aviso(alerta, preco, loja):
    alerta.ultima_notificacao_em = datetime.now()
    alerta.ultima_notificacao_preco = preco
    alerta.ultima_notificacao_loja = loja


def _carregar_usuarios(db, ids):
    linhas = db.query(
        Usuario.id, Usuario.email, Usuario.email_verificado,
        Usuario.notificacao_email, Usuario.notificacao_site,
    ).filter(Usuario.id.in_(ids)).all()
    return {linha.id: SimpleNamespace(**linha._asdict()) for linha in linhas}


def _carregar_jogos(db, ids):
    linhas = db.query(
        Jogo.id, Jogo.nome, Jogo.steam_id, Jogo.url_steam, Jogo.url_epic,
        Jogo.url_imagem_steam, Jogo.url_imagem_epic,
        Jogo.preco_base_steam, Jogo.preco_base_epic,
    ).filter(Jogo.id.in_(ids)).all()
    return {linha.id: SimpleNamespace(**linha._asdict()) for linha in linhas}


def avaliar_alertas_preco(agora: datetime | None = None) -> dict:
    """Avalia os alertas ativos e avisa pelos canais que cada usuário ligou.

    `agora` permite simular outro instante em testes; por padrão, o atual.
    Nunca levanta exceção: uma falha geral volta como status "falha", para não
    interromper as etapas seguintes da coleta.
    """
    agora = agora or datetime.now(timezone.utc)
    resultado = {
        "status": "concluida",
        "avaliados": 0,
        "condicoes_atendidas": 0,
        "enviados": 0,
        "notificacoes_site": 0,
        "novas_quedas": 0,
        "falhas": 0,
        "sem_historico": 0,
        "indeterminados": 0,
        "ignorados_sem_favorito": 0,
    }
    if (RESEND_FROM_EMAIL or "").strip().lower() == REMETENTE_TESTE_RESEND:
        resultado["remetente_teste"] = True
        print(
            "[ALERTA] Aviso: RESEND_FROM_EMAIL é o remetente de testes do Resend "
            f"({REMETENTE_TESTE_RESEND}); os e-mails só chegam ao dono da conta Resend. "
            "Configure um remetente de domínio verificado."
        )

    db = SessionLocal()
    try:
        # Alertas pausados voltam ao estado inicial, para avisar quando forem reativados.
        db.execute(
            update(AlertaPreco)
            .where(
                AlertaPreco.ativo.is_(False),
                or_(AlertaPreco.ultima_condicao_ativa, AlertaPreco.ultima_condicao_site_ativa),
            )
            .values(ultima_condicao_ativa=False, ultima_condicao_site_ativa=False)
        )
        db.commit()

        # Alerta de jogo que saiu dos favoritos não aparece mais para o usuário:
        # não é avaliado (a remoção do favorito também apaga o alerta).
        nos_favoritos = exists().where(
            Favorito.usuario_id == AlertaPreco.usuario_id,
            Favorito.jogo_id == AlertaPreco.jogo_id,
        )
        resultado["ignorados_sem_favorito"] = int(
            db.query(func.count(AlertaPreco.id))
            .filter(AlertaPreco.ativo.is_(True), ~nos_favoritos)
            .scalar() or 0
        )
        alvos = (
            db.query(AlertaPreco.id, AlertaPreco.usuario_id, AlertaPreco.jogo_id)
            .filter(AlertaPreco.ativo.is_(True), nos_favoritos)
            .order_by(AlertaPreco.id)
            .all()
        )
        if not alvos:
            return resultado

        usuarios = _carregar_usuarios(db, {alvo.usuario_id for alvo in alvos})
        jogos = _carregar_jogos(db, {alvo.jogo_id for alvo in alvos})
        situacao = precos_vigentes(db, [alvo.jogo_id for alvo in alvos], agora)
        db.rollback()  # encerra a transação de leitura antes do laço

        for alvo in alvos:
            usuario = usuarios.get(alvo.usuario_id)
            jogo = jogos.get(alvo.jogo_id)
            if usuario is None or jogo is None:
                continue
            try:
                _processar_alerta(db, alvo.id, usuario, jogo, situacao.get(alvo.jogo_id, {}), resultado)
            except Exception as erro:
                db.rollback()
                resultado["falhas"] += 1
                print(f"[ALERTA] Falha ao processar o alerta {alvo.id} (jogo {jogo.id}): {erro}")

        if resultado["falhas"]:
            resultado["status"] = "concluida_com_avisos"
        return resultado
    except Exception as erro:
        db.rollback()
        print(f"[ALERTA] Falha geral na avaliação dos alertas: {erro}")
        return {**resultado, "status": "falha", "erro": str(erro)}
    finally:
        db.close()


def _processar_alerta(db, alerta_id, usuario, jogo, situacao_jogo, resultado):
    """Avalia um alerta numa transação própria, com a linha travada.

    O e-mail é enviado antes do commit para que o "já avisado" só seja gravado
    junto com a confirmação do envio. Uma falha no e-mail não desfaz o aviso
    no site.
    """
    alerta = (
        db.query(AlertaPreco)
        .filter(AlertaPreco.id == alerta_id, AlertaPreco.ativo.is_(True))
        .with_for_update(skip_locked=True)
        .first()
    )
    if alerta is None:  # desativado no meio do caminho ou em uso por outra execução
        db.rollback()
        return

    resultado["avaliados"] += 1
    if not situacao_jogo:
        resultado["sem_historico"] += 1
        db.rollback()
        return

    melhor, desconhecidas = _avaliar_condicao(alerta, situacao_jogo)
    ja_avisado = alerta.ultima_condicao_ativa or alerta.ultima_condicao_site_ativa

    if melhor is None:
        if ja_avisado and alerta.ultima_notificacao_loja in desconhecidas:
            # A loja que gerou o último aviso está sem dados confiáveis: não
            # dá para dizer que a condição acabou, então nada muda.
            resultado["indeterminados"] += 1
            db.rollback()
            return
        # Condição deixou de valer: o próximo aviso volta a ser possível.
        if _rearmar(alerta):
            db.commit()
        else:
            db.rollback()
        return

    resultado["condicoes_atendidas"] += 1
    loja, dados = melhor
    preco = _decimal(dados["preco"])
    ultimo_preco = _decimal(alerta.ultima_notificacao_preco)

    preco_avisado_antes = None
    if ja_avisado and ultimo_preco is not None and preco <= ultimo_preco * FATOR_NOVA_QUEDA:
        # Mesma condição, mas o preço caiu bem mais: vale um novo aviso nos dois canais.
        preco_avisado_antes = ultimo_preco
        _rearmar(alerta)
        resultado["novas_quedas"] += 1

    titulo, mensagem, previa = _textos_aviso(
        nome=jogo.nome,
        condicao=alerta.condicao,
        loja=loja,
        preco=preco,
        desconto=dados["desconto"],
        preco_alvo=alerta.preco_alvo,
        preco_avisado_antes=preco_avisado_antes,
    )

    if usuario.notificacao_site and not alerta.ultima_condicao_site_ativa:
        db.add(NotificacaoUsuario(
            usuario_id=usuario.id,
            tipo="preco",
            titulo=titulo[:TAMANHO_TITULO_NOTIFICACAO],
            mensagem=mensagem,
            link=f"/jogos/{jogo.id}",
            jogo_id=jogo.id,
            dados={
                "loja": loja,
                "loja_nome": NOMES_LOJAS[loja],
                "preco_atual": str(preco),
                "preco_alvo": str(alerta.preco_alvo) if alerta.preco_alvo is not None else None,
                "condicao": alerta.condicao,
                "desconto": dados["desconto"],
                "nova_queda": preco_avisado_antes is not None,
                "preco_anterior_avisado": str(preco_avisado_antes) if preco_avisado_antes is not None else None,
            },
        ))
        alerta.ultima_condicao_site_ativa = True
        _registrar_aviso(alerta, preco, loja)
        resultado["notificacoes_site"] += 1

    email_liberado = usuario.notificacao_email and usuario.email_verificado and usuario.email
    if email_liberado and not alerta.ultima_condicao_ativa:
        url = _url_loja(jogo, loja)
        if not url:
            print(f"[ALERTA] Sem link da loja para {jogo.nome} ({loja}); e-mail não enviado.")
        else:
            preco_base = (
                dados["preco_base"]
                or (jogo.preco_base_steam if loja == "steam" else jogo.preco_base_epic)
                or preco
            )
            data_coleta = dados["data_coleta"]
            try:
                enviar_alerta_preco(
                    destinatario=usuario.email,
                    nome_jogo=jogo.nome,
                    imagem_jogo_url=_imagem(jogo, loja),
                    loja_nome=NOMES_LOJAS[loja],
                    desconto_percentual=dados["desconto"],
                    preco_anterior=_dinheiro(preco_base),
                    preco_atual=_dinheiro(preco),
                    oferta_url=url,
                    data_consulta=data_coleta.strftime("%d/%m/%Y às %H:%M") if data_coleta else None,
                    preheader=previa,
                )
            except Exception as erro:
                resultado["falhas"] += 1
                print(f"[ALERTA] Falha ao enviar e-mail ao usuário {usuario.id}, jogo {jogo.id}: {erro}")
            else:
                alerta.ultima_condicao_ativa = True
                _registrar_aviso(alerta, preco, loja)
                resultado["enviados"] += 1
                print(f"[ALERTA] E-mail enviado: usuário {usuario.id} | {jogo.nome} | {NOMES_LOJAS[loja]} | {_dinheiro(preco)}")

    db.commit()
