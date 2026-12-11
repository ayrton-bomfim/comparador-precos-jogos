# -*- coding: utf-8 -*-
"""
Agendador de coleta diária de preços.

Fluxo diário:
1. Catálogo -> jogos novos da Steam e da Epic e reavaliação da disponibilidade
   no Brasil (não lançados, fora de venda), em backend/coletores/catalogo_diario.py.
2. Steam -> histórico via IStoreBrowseService/GetItems em lote.
3. Epic  -> histórico via ITAD em lote (EGDATA como reserva).
4. PlayStation -> catálogo e preços de PS4/PS5 para a área de console
   (tabelas console_*, separadas do PC), em backend/coletores/coleta_playstation.py.
5. Alertas de preço, limpeza de promoções encerradas e precos_atuais.

Cada loja informa a cobertura (fração do catálogo com preço obtido). Abaixo
de 90%, a etapa é marcada como falha, para que quebras de fonte não passem
despercebidas como "parcial".

Steam, Epic e PlayStation rodam ao mesmo tempo, depois do catálogo: são lojas
diferentes e uma não depende da outra. Cada linha que elas escrevem no log
começa com o nome da loja ("[Steam] ..."), para não se misturarem.

Quedas de conexão: se a internet ou o banco cair durante uma etapa, a coleta
espera a conexão voltar (até 2 h) e refaz só aquela etapa. Refazer não
duplica dados, porque as lojas só gravam o que mudou desde o último registro.
Se a conexão não voltar a tempo, a execução termina como "interrompida" e o
DESCTRL Manager oferece continuar com as etapas que faltaram.

Modos de execução:
- sem argumentos: mantém um agendador residente e executa no horário configurado.
- --agora: executa uma coleta imediatamente e encerra.
- --etapas steam,epic,...: com --agora, executa só as etapas escolhidas
  (catalogo, steam, epic, playstation, alertas, limpeza, precos_atuais), na ordem padrão.

No uso diário, quem dispara a coleta é o DESCTRL Manager
(backend/desctrl_manager/executor.py), que abre o túnel, evita execuções
simultâneas e guarda um log por execução.

O horário padrão é 03:00 e pode ser alterado pela variável
COLETA_HORARIO no arquivo .env.
"""

import argparse
import asyncio
import contextvars
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import schedule

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

from .coletar_historico import coletar_historico_precos
from .coletar_historico_epic import coletar_historico_epic


HORARIO_PADRAO = "03:00"
ARQUIVO_LOG_EXECUCOES = (
    Path(__file__).resolve().parents[2] / "logs" / "execucoes_coleta.jsonl"
)

# Ordem fixa das etapas: (chave, título exibido no log).
ETAPAS = (
    ("catalogo", "Catálogo: jogos novos e disponibilidade no Brasil"),
    ("steam", "Coleta histórica da Steam"),
    ("epic", "Coleta histórica da Epic (ITAD + EGDATA)"),
    ("playstation", "Área de console: catálogo e preços da PlayStation Store"),
    ("alertas", "Avaliação dos alertas de preço e envio de e-mails"),
    ("limpeza", "Limpeza de promoções encerradas (recomendações e vitrine)"),
    ("precos_atuais", "Atualização dos preços atuais usados no catálogo"),
)
CHAVES_ETAPAS = tuple(chave for chave, _ in ETAPAS)

# Chave da etapa -> nome usado no resumo e no registro de execuções.
NOME_RESULTADO = {
    "catalogo": "catalogo",
    "steam": "steam",
    "epic": "epic",
    "playstation": "playstation",
    "alertas": "alertas_preco",
    "limpeza": "recomendacoes_comunidade",
    "precos_atuais": "precos_atuais",
}


# Etapas que consultam lojas diferentes e não dependem uma da outra: rodam
# juntas, cada uma na sua thread. Antes, uma esperava a outra (~40 min no total).
ETAPAS_EM_PARALELO = ("steam", "epic", "playstation")
ROTULO_LOJA = {"steam": "Steam", "epic": "Epic", "playstation": "PlayStation"}

# Nome da loja da etapa que está escrevendo (vale para a etapa e para as
# threads que ela cria com asyncio.to_thread, que copiam o contexto).
_ETIQUETA = contextvars.ContextVar("etiqueta_saida", default=None)


class _SaidaEtiquetada:
    """Saída que junta cada linha inteira e põe "[Loja] " na frente.

    Com as lojas rodando juntas, os pedaços de linha de uma (print com end="")
    se misturariam com os das outras. Aqui cada thread acumula o próprio texto
    até o fim da linha, e só linhas completas são escritas, uma de cada vez.
    """

    def __init__(self, destino):
        self.destino = destino
        self.encoding = getattr(destino, "encoding", "utf-8")
        self._trava = threading.Lock()
        self._pendente = {}

    def write(self, texto):
        etiqueta = _ETIQUETA.get()
        chave = (threading.get_ident(), etiqueta)
        with self._trava:
            *linhas, resto = (self._pendente.pop(chave, "") + texto).split("\n")
            if resto:
                self._pendente[chave] = resto
            if linhas:
                self.destino.write("".join(self._formatar(etiqueta, linha) for linha in linhas))
        return len(texto)

    @staticmethod
    def _formatar(etiqueta, linha):
        return f"[{etiqueta}] {linha}\n" if etiqueta and linha.strip() else f"{linha}\n"

    def descarregar(self):
        """Escreve o que ficou sem quebra de linha no fim."""
        with self._trava:
            pendentes, self._pendente = self._pendente, {}
            for (_, etiqueta), resto in pendentes.items():
                self.destino.write(self._formatar(etiqueta, resto))

    def flush(self):
        try:
            self.destino.flush()
        except Exception:
            pass

    def isatty(self):
        return False


def _agrupar_etapas(etapas):
    """[[catalogo], [steam, epic, playstation], [alertas], ...]: as lojas seguidas viram um grupo."""
    grupos = []
    for chave in etapas:
        if chave in ETAPAS_EM_PARALELO and grupos and grupos[-1][0] in ETAPAS_EM_PARALELO:
            grupos[-1].append(chave)
        else:
            grupos.append([chave])
    return grupos


def _juntar_nomes(nomes):
    return nomes[0] if len(nomes) == 1 else ", ".join(nomes[:-1]) + " e " + nomes[-1]


TENTATIVAS_POR_ETAPA = 3
ESPERA_MAXIMA_CONEXAO = 2 * 60 * 60
INTERVALO_TESTE_BANCO = 30

# Exceções de rede e de conexão com o banco (requests, urllib3, psycopg2,
# SQLAlchemy), comparadas pelo nome para não importar cada biblioteca aqui.
NOMES_ERROS_CONEXAO = {
    "OperationalError", "InterfaceError", "DisconnectionError",
    "ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout",
    "ChunkedEncodingError", "ProtocolError", "NewConnectionError",
    "MaxRetryError", "gaierror",
}


class ColetaInterrompida(RuntimeError):
    """A conexão não voltou a tempo: as etapas que faltam ficam para depois."""


def erro_de_conexao(erro):
    """Diz se o erro, ou algum erro que o causou, é de rede ou do banco."""
    vistos = set()
    while erro is not None and id(erro) not in vistos:
        vistos.add(id(erro))
        if isinstance(erro, (ConnectionError, TimeoutError)):
            return True
        if any(classe.__name__ in NOMES_ERROS_CONEXAO for classe in type(erro).__mro__):
            return True
        erro = erro.__cause__ or erro.__context__
    return False


def _banco_responde():
    try:
        from sqlalchemy import text
        from backend.banco_dados import engine

        engine.dispose()
        with engine.connect() as conexao:
            conexao.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def _descartar_conexoes():
    """Fecha as conexões guardadas no pool: as abertas antes da queda morreram."""
    try:
        from backend.banco_dados import engine

        engine.dispose()
    except Exception:
        pass


def normalizar_etapas(etapas):
    """Valida a lista de etapas e devolve na ordem padrão (todas se vazia)."""
    if not etapas:
        return list(CHAVES_ETAPAS)
    desconhecidas = [e for e in etapas if e not in CHAVES_ETAPAS]
    if desconhecidas:
        raise ValueError(
            f"Etapa(s) desconhecida(s): {', '.join(desconhecidas)}. "
            f"Use: {', '.join(CHAVES_ETAPAS)}."
        )
    return [chave for chave in CHAVES_ETAPAS if chave in etapas]


def _registrar_execucao(registro):
    """Registra uma linha JSON por execução sem mascarar falhas da coleta."""
    try:
        ARQUIVO_LOG_EXECUCOES.parent.mkdir(parents=True, exist_ok=True)
        with ARQUIVO_LOG_EXECUCOES.open("a", encoding="utf-8") as arquivo:
            arquivo.write(json.dumps(registro, ensure_ascii=False, default=str) + "\n")
    except Exception as erro:
        print(f"AVISO: não foi possível gravar o log da coleta: {erro}")


def obter_horario_coleta():
    """Obtém o horário da coleta a partir do .env ou usa 03:00."""
    if load_dotenv:
        load_dotenv()

    horario = os.getenv("COLETA_HORARIO", HORARIO_PADRAO).strip()

    try:
        datetime.strptime(horario, "%H:%M")
    except ValueError:
        print(
            f"Horário inválido em COLETA_HORARIO={horario!r}. "
            f"Usando {HORARIO_PADRAO}."
        )
        horario = HORARIO_PADRAO

    return horario


class AgendadorColeta:
    """Coordena a coleta diária de histórico das duas plataformas."""

    def __init__(self, horario=None, vigia=None, ao_concluir_etapa=None):
        self.horario = horario or obter_horario_coleta()
        self._coleta_em_execucao = False
        # vigia: objeto com `quedas` (contador de quedas) e `aguardar_conexao(limite)`.
        # O DESCTRL Manager passa o dele, que também reabre o túnel até o banco.
        self.vigia = vigia
        # Chamado com (chave, resultado) ao fim de cada etapa, para guardar o progresso.
        self.ao_concluir_etapa = ao_concluir_etapa
        self._resultados = {}

    def iniciar(self):
        """Mantém o processo ativo e executa a coleta diariamente."""
        print("=" * 60)
        print("AGENDADOR DE COLETA DIÁRIA")
        print("=" * 60)
        print(f"Horário configurado: {self.horario}")
        print("Steam: IStoreBrowseService/GetItems em lote")
        print("Epic: ITAD em lote (EGDATA como reserva)")
        print("Pressione Ctrl+C para encerrar o agendador.")
        print("=" * 60)

        schedule.clear("coleta_diaria")
        schedule.every().day.at(self.horario).do(
            self._executar_coleta,
        ).tag("coleta_diaria")

        try:
            while True:
                schedule.run_pending()
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nAgendador encerrado pelo usuário.")

    def executar_agora(self, etapas=None, origem="manual", arquivo_log=None, retomada_de=None):
        """Executa a coleta (ou só as etapas pedidas) e retorna o status geral.

        retomada_de: início da coleta interrompida que esta execução continua.
        """
        return self._executar_coleta(etapas, origem, arquivo_log, retomada_de)

    def _executar_coleta(self, etapas=None, origem="agendador", arquivo_log=None, retomada_de=None):
        """Executa a rotina assíncrona uma única vez."""
        etapas = normalizar_etapas(etapas)
        if self._coleta_em_execucao:
            print("Já existe uma coleta em execução. Ignorando nova chamada.")
            return

        self._coleta_em_execucao = True
        inicio = datetime.now()

        print("\n" + "=" * 60)
        print("INÍCIO DA COLETA")
        print(f"Data/hora: {inicio.strftime('%d/%m/%Y %H:%M:%S')}")
        print(f"Etapas: {', '.join(etapas)} | origem: {origem}")
        if retomada_de:
            print(f"Continuação da coleta iniciada em {retomada_de}")
        print("=" * 60)

        resultado = None
        erro_execucao = None
        status_geral = "falha"
        self._resultados = {}

        try:
            resultado = asyncio.run(self._executar_etapas(etapas))
            status_etapas = [
                valor.get("status")
                for valor in resultado.values()
                if isinstance(valor, dict) and valor.get("status")
            ]
            if "falha" in status_etapas:
                status_geral = "falha"
            elif "parcial" in status_etapas:
                status_geral = "parcial"
            elif any(
                status in {"sem_ofertas", "sem_itens", "concluida_com_avisos"}
                for status in status_etapas
            ):
                status_geral = "concluida_com_avisos"
            else:
                status_geral = "concluida"

            print("\nResumo por etapa:")
            for nome, valor in resultado.items():
                if not isinstance(valor, dict):
                    continue
                detalhes = [f"status={valor.get('status', '-')}"]
                if "cobertura" in valor:
                    detalhes.append(f"cobertura={valor['cobertura']:.1%}")
                if "novos_registros" in valor:
                    detalhes.append(f"novos={valor['novos_registros']}")
                if "duracao_segundos" in valor:
                    detalhes.append(f"{valor['duracao_segundos']:.0f}s")
                print(f"  {nome}: " + ", ".join(detalhes))
            print(f"Status geral da execução: {status_geral}")
        except Exception as erro:
            erro_execucao = f"{type(erro).__name__}: {erro}"
            if isinstance(erro, ColetaInterrompida):
                status_geral = "interrompida"
            print(f"ERRO GERAL NA COLETA: {erro}")
            raise
        finally:
            fim = datetime.now()
            duracao = fim - inicio
            registro = {
                "ambiente": os.getenv("DESCTRL_ENV") or "producao",
                "inicio": inicio.isoformat(timespec="seconds"),
                "fim": fim.isoformat(timespec="seconds"),
                "duracao_segundos": round(duracao.total_seconds(), 2),
                "status": status_geral,
                "erro": erro_execucao,
                "origem": origem,
                "etapas_solicitadas": etapas,
                "log": str(arquivo_log) if arquivo_log else None,
                # Se a execução parou no meio, guarda o resultado das etapas que terminaram.
                "etapas": resultado if resultado is not None else (self._resultados or None),
            }
            if retomada_de:
                registro["retomada_de"] = retomada_de
            _registrar_execucao(registro)
            print("=" * 60)
            print(
                f"FIM DA COLETA: {fim.strftime('%d/%m/%Y %H:%M:%S')}"
            )
            print(f"Duração: {duracao}")
            print(f"Log: {ARQUIVO_LOG_EXECUCOES}")
            print("=" * 60)
            self._coleta_em_execucao = False

        return status_geral

    async def _executar_etapas(self, etapas):
        """Executa as etapas pedidas, na ordem padrão, e devolve os resultados.

        Steam, Epic e PlayStation rodam juntas; as demais, uma de cada vez.
        """
        titulos = dict(ETAPAS)
        total = len(etapas)
        indice = 1
        for grupo in _agrupar_etapas(etapas):
            if len(grupo) == 1:
                chave = grupo[0]
                print(f"\n[{indice}/{total}] {titulos[chave]}")
                resultado = await self._executar_etapa_com_retomada(chave, indice, total)
                self._concluir_etapa(chave, resultado)
            else:
                await self._executar_em_paralelo(grupo, indice, total)
            indice += len(grupo)
        # Resumo na ordem padrão, não na ordem em que as lojas terminaram.
        nomes = [NOME_RESULTADO[chave] for chave in etapas]
        return {nome: self._resultados[nome] for nome in nomes if nome in self._resultados}

    def _concluir_etapa(self, chave, resultado):
        self._resultados[NOME_RESULTADO[chave]] = resultado
        if self.ao_concluir_etapa:
            self.ao_concluir_etapa(chave, resultado)

    async def _executar_em_paralelo(self, grupo, indice, total):
        """Roda as lojas do grupo ao mesmo tempo e espera todas terminarem.

        Se uma parar (por exemplo, a conexão não voltou), as outras terminam
        normalmente e ficam registradas como concluídas; só a que parou fica
        para o "Continuar de onde parou".
        """
        titulos = dict(ETAPAS)
        nomes = [ROTULO_LOJA[chave] for chave in grupo]
        print(f"\n[{indice}-{indice + len(grupo) - 1}/{total}] {_juntar_nomes(nomes)} ao mesmo tempo")
        print("Cada linha das lojas começa com o nome dela, por exemplo [Steam].")

        async def rodar(chave, posicao):
            _ETIQUETA.set(ROTULO_LOJA[chave])
            inicio = time.monotonic()
            print(titulos[chave])
            try:
                resultado = await self._executar_etapa_com_retomada(chave, posicao, total)
            except Exception as erro:
                print(f"Etapa parou: {type(erro).__name__}: {erro}")
                raise
            self._concluir_etapa(chave, resultado)
            status = resultado.get("status", "-") if isinstance(resultado, dict) else "-"
            print(f"Etapa terminada em {(time.monotonic() - inicio) / 60:.1f} min (status={status})")
            return resultado

        saida, erros_saida = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = _SaidaEtiquetada(saida), _SaidaEtiquetada(erros_saida)
        try:
            retornos = await asyncio.gather(
                *(rodar(chave, indice + i) for i, chave in enumerate(grupo)),
                return_exceptions=True,
            )
        finally:
            sys.stdout.descarregar()
            sys.stderr.descarregar()
            sys.stdout, sys.stderr = saida, erros_saida

        falhas = [r for r in retornos if isinstance(r, BaseException)]
        if falhas:
            raise next((f for f in falhas if isinstance(f, ColetaInterrompida)), falhas[0])

    async def _executar_etapa_com_retomada(self, chave, indice, total):
        """Roda a etapa; se uma queda de conexão a atrapalhou, espera e refaz."""
        titulo = dict(ETAPAS)[chave]
        for tentativa in range(1, TENTATIVAS_POR_ETAPA + 1):
            if tentativa > 1:
                print(f"\n[{indice}/{total}] {titulo} (refeita: tentativa {tentativa} de {TENTATIVAS_POR_ETAPA})")
            quedas_antes = self._quedas()
            erro = None
            try:
                resultado = await self._executar_etapa(chave)
            except Exception as excecao:
                erro, resultado = excecao, None

            houve_queda = self._quedas() > quedas_antes or (erro is not None and erro_de_conexao(erro))
            status = resultado.get("status") if isinstance(resultado, dict) else None
            atrapalhada = erro is not None or status != "concluida"
            if not (houve_queda and atrapalhada):
                if erro is not None:
                    raise erro
                return resultado

            if tentativa == TENTATIVAS_POR_ETAPA:
                if erro is not None:
                    raise ColetaInterrompida(
                        f"A etapa \"{titulo}\" caiu por falta de conexão {TENTATIVAS_POR_ETAPA} vezes."
                    ) from erro
                return resultado

            motivo = f"{type(erro).__name__}" if erro is not None else f"terminou com status {status}"
            print(
                f"\n[CONEXÃO] A etapa \"{titulo}\" foi atrapalhada por uma queda de conexão ({motivo}). "
                "Ela será refeita quando a conexão voltar; refazer não duplica dados."
            )
            if not await asyncio.to_thread(self._aguardar_conexao):
                raise ColetaInterrompida(
                    f"A conexão não voltou em {ESPERA_MAXIMA_CONEXAO // 3600} h, durante a etapa \"{titulo}\"."
                ) from erro
            _descartar_conexoes()

    def _quedas(self):
        return getattr(self.vigia, "quedas", 0) if self.vigia is not None else 0

    def _aguardar_conexao(self):
        """Espera a conexão voltar. Diz se voltou antes do limite."""
        if self.vigia is not None:
            return self.vigia.aguardar_conexao(ESPERA_MAXIMA_CONEXAO)
        # Sem vigia (por exemplo, coleta rodando no próprio servidor): espera o banco responder.
        prazo = time.monotonic() + ESPERA_MAXIMA_CONEXAO
        while time.monotonic() < prazo:
            if _banco_responde():
                return True
            print(f"[CONEXÃO] Banco sem resposta; nova tentativa em {INTERVALO_TESTE_BANCO} s.")
            time.sleep(INTERVALO_TESTE_BANCO)
        return False

    async def _executar_etapa(self, chave):
        if chave == "catalogo":
            from .catalogo_diario import atualizar_catalogo
            return await asyncio.to_thread(atualizar_catalogo)

        # Steam e Epic são async, mas fazem chamadas que bloqueiam (requests,
        # banco): cada uma ganha a própria thread e o próprio loop, para não
        # travar as outras lojas que rodam ao mesmo tempo.
        if chave == "steam":
            resultado = await asyncio.to_thread(asyncio.run, coletar_historico_precos())
            print(f"Resultado Steam: {resultado}")
            return resultado or {"status": "sem_resumo", "fonte": "Steam"}

        if chave == "epic":
            resultado = await asyncio.to_thread(asyncio.run, coletar_historico_epic())
            return resultado or {"status": "sem_resumo", "fonte": "ITAD+EGDATA"}

        if chave == "playstation":
            from .coleta_playstation import coletar_playstation
            return await asyncio.to_thread(coletar_playstation)

        if chave == "alertas":
            from backend.servicos.avaliador_alertas_preco import avaliar_alertas_preco
            resultado = await asyncio.to_thread(avaliar_alertas_preco)
            print(f"Alertas avaliados: {resultado}")
            return resultado

        if chave == "limpeza":
            from backend.servicos.expirar_recomendacoes_comunidade import expirar_recomendacoes
            resultado = await asyncio.to_thread(expirar_recomendacoes)
            print(f"Limpeza de promoções: {resultado}")
            return resultado

        from backend.servicos.precos_atuais import atualizar_precos_atuais
        try:
            resultado = await asyncio.to_thread(atualizar_precos_atuais)
        except Exception as erro:
            resultado = {"status": "falha", "erro": str(erro)}
        print(f"Preços atuais: {resultado}")
        return resultado


def main():
    parser = argparse.ArgumentParser(
        description="Agendador da coleta diária de preços."
    )
    parser.add_argument(
        "--agora",
        action="store_true",
        help="executa a coleta imediatamente e encerra.",
    )

    parser.add_argument(
        "--etapas",
        default="",
        help=f"com --agora, executa só estas etapas (separadas por vírgula): {', '.join(CHAVES_ETAPAS)}",
    )

    args = parser.parse_args()
    agendador = AgendadorColeta()

    if args.agora:
        etapas = [e.strip() for e in args.etapas.split(",") if e.strip()]
        status = agendador.executar_agora(etapas)
        raise SystemExit(0 if status in {"concluida", "concluida_com_avisos"} else 1)
    else:
        agendador.iniciar()


if __name__ == "__main__":
    main()
