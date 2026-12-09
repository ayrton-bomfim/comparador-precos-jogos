"""
Executor da coleta diária neste computador.

Chamado pelo DESCTRL Manager (botão) e pela tarefa agendada do Windows:

    venv\\Scripts\\python.exe -m backend.desctrl_manager.executor [--etapas steam,epic] [--origem manual]
    venv\\Scripts\\python.exe -m backend.desctrl_manager.executor --continuar

O que ele faz, nesta ordem:
1. recusa começar se já houver outra coleta rodando (trava com o PID);
2. abre o túnel SSH até o PostgreSQL da AWS, se ele ainda não estiver aberto
   (sem internet na largada, espera ela voltar por até 2 h);
3. liga o vigia da conexão: numa queda, a coleta espera a internet voltar,
   reabre o túnel e refaz a etapa atrapalhada;
4. roda as etapas do agendador, grava tudo em logs/coleta/coleta_AAAAMMDD_HHMMSS.log
   e guarda em logs/coleta/progresso.json as etapas já concluídas;
5. fecha o túnel, solta a trava e apaga logs além dos 60 mais recentes.

Com --continuar, roda só as etapas que faltaram na última coleta interrompida.
Sempre usa o banco de produção (.env), a menos que receba --ambiente dev.
"""

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime

from . import infra


class _Duplicador:
    """Escreve no arquivo de log e, se houver, também no console."""

    def __init__(self, arquivo, console):
        self.arquivo = arquivo
        self.console = console
        self.encoding = "utf-8"

    def write(self, texto):
        self.arquivo.write(texto)
        self.arquivo.flush()
        if self.console:
            try:
                self.console.write(texto)
            except Exception:
                pass
        return len(texto)

    def flush(self):
        self.arquivo.flush()

    def isatty(self):
        return False


def _preparar_ambiente(ambiente):
    if ambiente == "dev":
        os.environ["DESCTRL_ENV"] = "dev"
    else:
        os.environ.pop("DESCTRL_ENV", None)
    os.environ["PYTHONIOENCODING"] = "utf-8"


def _garantir_tunel(ambiente):
    """Abre o túnel se o banco é o da AWS via localhost e a porta está fechada."""
    if ambiente == "dev":
        return None
    host, porta, banco = infra.destino_banco()
    if host not in {"localhost", "127.0.0.1"}:
        return None
    if infra.porta_aberta("127.0.0.1", porta):
        print(f"Túnel até o banco já aberto (127.0.0.1:{porta} -> {banco}).")
        return None
    print(f"Abrindo túnel SSH 127.0.0.1:{porta} -> {infra.ler_config()['ssh_host']}:5432 ...")
    processo = infra.abrir_tunel(infra.ler_config(), porta)
    print("Túnel aberto.")
    return processo


TRECHOS_FALHA_DE_REDE = (
    "timed out", "could not resolve", "unreachable", "no route", "connection refused",
    "connection reset", "connection closed", "não respondeu", "kex_exchange", "temporary failure",
)


def _falha_de_rede(erro):
    texto = str(erro).lower()
    return any(trecho in texto for trecho in TRECHOS_FALHA_DE_REDE)


def _abrir_tunel_inicial(ambiente):
    """(processo, porta) do túnel até o banco; porta None se o banco não usa túnel.

    Se a conexão estiver fora do ar na largada, espera ela voltar por até 2 h.
    """
    if ambiente == "dev":
        return None, None
    host, porta, banco = infra.destino_banco()
    if host not in {"localhost", "127.0.0.1"}:
        return None, None
    if infra.porta_aberta("127.0.0.1", porta):
        print(f"Túnel até o banco já aberto (127.0.0.1:{porta} -> {banco}).")
        return None, porta
    config = infra.ler_config()
    print(f"Abrindo túnel SSH 127.0.0.1:{porta} -> {config['ssh_host']}:5432 ...")
    prazo = time.monotonic() + infra.ESPERA_MAXIMA_CONEXAO
    avisado = False
    while True:
        try:
            processo = infra.abrir_tunel(config, porta)
        except Exception as erro:
            if not _falha_de_rede(erro) or time.monotonic() > prazo:
                raise
            if not avisado:
                resumo = (str(erro).strip().splitlines() or [type(erro).__name__])[0]
                print(f"[CONEXÃO] Sem conexão para abrir o túnel ({resumo}). A coleta começa assim que "
                      "a conexão voltar (nova tentativa a cada 60 s, por até 2 h).", flush=True)
                avisado = True
            time.sleep(60)
            continue
        print("Túnel aberto.")
        return processo, porta


def _fechar_progresso(progresso, ambiente, erro):
    """Apaga o progresso se tudo terminou; senão, deixa pronto para continuar."""
    if not infra.etapas_pendentes(progresso):
        infra.apagar_progresso(ambiente)
        return
    progresso.update(situacao="interrompida", erro=erro,
                     interrompida_em=datetime.now().isoformat(timespec="seconds"))
    infra.salvar_progresso(progresso, ambiente)


def testar_banco(ambiente):
    _preparar_ambiente(ambiente)
    tunel = None
    try:
        tunel = _garantir_tunel(ambiente)
        from sqlalchemy import text
        from backend.banco_dados import engine

        with engine.connect() as conexao:
            banco = conexao.execute(text("SELECT current_database()")).scalar()
            usuario = conexao.execute(text("SELECT current_user")).scalar()
            jogos = conexao.execute(text("SELECT count(*) FROM jogos")).scalar()
        engine.dispose()
        total = f"{jogos:,}".replace(",", ".")
        print(f"Conexão OK: banco={banco}, usuário={usuario}, jogos={total}")
        return 0
    except Exception as erro:
        print(f"Falha na conexão: {type(erro).__name__}: {erro}")
        return 1
    finally:
        if tunel:
            tunel.terminate()


def executar(etapas, origem, ambiente, continuar=False):
    _preparar_ambiente(ambiente)
    infra.PASTA_LOGS_COLETA.mkdir(parents=True, exist_ok=True)

    atual = infra.execucao_atual()
    if atual:
        print(f"Já existe uma coleta em andamento (PID {atual['pid']}, desde {atual['inicio']}).")
        return 2

    retomada = None
    if continuar:
        retomada = infra.progresso_pendente(ambiente)
        if not retomada:
            print("Não há coleta interrompida para continuar.")
            return 3
        etapas = retomada["pendentes"]

    inicio = datetime.now()
    arquivo_log = infra.PASTA_LOGS_COLETA / f"coleta_{inicio:%Y%m%d_%H%M%S}.log"
    todas = [chave for chave, _ in infra.ETAPAS]
    infra.ARQUIVO_TRAVA.write_text(json.dumps({
        "pid": os.getpid(),
        "inicio": inicio.isoformat(timespec="seconds"),
        "etapas": etapas or todas,
        "origem": origem,
        "ambiente": ambiente,
        "log": str(arquivo_log),
        "retomada_de": retomada["inicio"] if retomada else None,
    }, ensure_ascii=False), encoding="utf-8")

    if retomada:
        progresso = {chave: valor for chave, valor in retomada.items() if chave != "pendentes"}
        progresso["continuacoes"] = [*progresso.get("continuacoes", []), inicio.isoformat(timespec="seconds")]
    else:
        progresso = {"inicio": inicio.isoformat(timespec="seconds"), "origem": origem,
                     "etapas": etapas or todas, "concluidas": []}
    progresso.update(situacao="rodando", log=str(arquivo_log), atualizado_em=inicio.isoformat(timespec="seconds"))
    progresso.pop("erro", None)
    progresso.pop("interrompida_em", None)
    infra.salvar_progresso(progresso, ambiente)

    def ao_concluir_etapa(chave, _resultado):
        progresso["concluidas"].append(chave)
        progresso["atualizado_em"] = datetime.now().isoformat(timespec="seconds")
        infra.salvar_progresso(progresso, ambiente)

    stdout_original, stderr_original = sys.stdout, sys.stderr
    tunel = vigia = erro_final = None
    codigo = 1
    with open(arquivo_log, "w", encoding="utf-8", buffering=1) as log:
        sys.stdout = _Duplicador(log, stdout_original)
        sys.stderr = _Duplicador(log, stderr_original)
        try:
            print(f"DESCTRL - coleta {origem} iniciada em {inicio:%d/%m/%Y %H:%M:%S}")
            if retomada:
                nomes = dict(infra.ETAPAS)
                print(f"Continuando a coleta de {datetime.fromisoformat(retomada['inicio']):%d/%m às %H:%M}: "
                      f"faltavam {len(etapas)} etapa(s): {', '.join(nomes[e] for e in etapas)}.")
            tunel, porta = _abrir_tunel_inicial(ambiente)
            vigia = infra.VigiaConexao(porta_local=porta, tunel=tunel).iniciar()
            from backend.coletores.agendador import AgendadorColeta

            status = AgendadorColeta(vigia=vigia, ao_concluir_etapa=ao_concluir_etapa).executar_agora(
                etapas, origem=origem, arquivo_log=arquivo_log,
                retomada_de=retomada["inicio"] if retomada else None,
            )
            codigo = 0 if status in {"concluida", "concluida_com_avisos"} else 1
        except BaseException as erro:
            erro_final = f"{type(erro).__name__}: {erro}"
            print(f"\nFALHA NA EXECUÇÃO: {erro_final}")
            traceback.print_exc()
            if not isinstance(erro, Exception):
                raise
        finally:
            if vigia is not None:
                if vigia.parar():
                    print("Túnel SSH fechado.")
            elif tunel:
                tunel.terminate()
                print("Túnel SSH fechado.")
            _fechar_progresso(progresso, ambiente, erro_final)
            if infra.etapas_pendentes(progresso):
                print("A coleta parou antes de terminar. No DESCTRL Manager, use "
                      "\"Continuar de onde parou\" para rodar só as etapas que faltaram.")
            sys.stdout, sys.stderr = stdout_original, stderr_original
            try:
                infra.ARQUIVO_TRAVA.unlink()
            except OSError:
                pass
            infra.limpar_logs_antigos()
    return codigo


def main():
    parser = argparse.ArgumentParser(description="Executa a coleta do DESCTRL neste computador.")
    parser.add_argument("--etapas", default="", help="etapas separadas por vírgula (padrão: todas)")
    parser.add_argument("--origem", default="manual", choices=["manual", "agendada"])
    parser.add_argument("--ambiente", default="producao", choices=["producao", "dev"])
    parser.add_argument("--testar-banco", action="store_true", help="só testa a conexão e sai")
    parser.add_argument("--continuar", action="store_true",
                        help="roda só as etapas que faltaram na última coleta interrompida")
    args = parser.parse_args()

    if args.testar_banco:
        raise SystemExit(testar_banco(args.ambiente))

    etapas = [e.strip() for e in args.etapas.split(",") if e.strip()]
    if args.continuar and etapas:
        parser.error("use --continuar sem --etapas: ele roda as etapas que faltaram")
    validas = {chave for chave, _ in infra.ETAPAS}
    invalidas = [e for e in etapas if e not in validas]
    if invalidas:
        parser.error(f"etapa(s) desconhecida(s): {', '.join(invalidas)}")
    raise SystemExit(executar(etapas, args.origem, args.ambiente, continuar=args.continuar))


if __name__ == "__main__":
    main()
