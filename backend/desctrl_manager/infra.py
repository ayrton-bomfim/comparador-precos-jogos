"""
Infraestrutura comum do DESCTRL Manager e do executor da coleta.

Só usa a biblioteca padrão: o Manager (EXE) importa este módulo sem levar
SQLAlchemy, Playwright etc. Quem fala com o banco é o executor, rodando no
Python do projeto (venv).
"""

import ctypes
import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

NOME_TAREFA = "DESCTRL - Coleta diaria"
HORARIO_PADRAO = "14:05"
SSH_HOST_PADRAO = "ec2-user@56.125.98.189"
API_URL_PADRAO = "https://api.desctrl.com.br/health"
PORTA_BANCO_REMOTA = 5432
AWS_REGIAO_PADRAO = "sa-east-1"
AWS_SECURITY_GROUP_PADRAO = "sg-060cadc59d73062d2"
DESCRICAO_REGRA_SSH = "DESCTRL Manager - IP de casa (atualizado sozinho)"
LOGS_MANTIDOS = 60
TAMANHO_MAXIMO_LOG_MANAGER = 2 * 1024 * 1024

SEM_JANELA = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DESANEXADO = SEM_JANELA | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


# ---------------------------------------------------------------- caminhos

def _encontrar_raiz():
    """Pasta do projeto, inclusive quando o Manager roda como EXE."""
    if getattr(sys, "frozen", False):
        inicio = Path(sys.executable).resolve().parent
    else:
        inicio = Path(__file__).resolve().parent
    for pasta in (inicio, *inicio.parents):
        if (pasta / "backend" / "coletores" / "agendador.py").is_file():
            return pasta
    raise RuntimeError(
        f"Não encontrei a pasta do projeto a partir de {inicio}. "
        "O Manager precisa ficar dentro da pasta do projeto."
    )


RAIZ = _encontrar_raiz()
PASTA_LOGS = RAIZ / "logs"
PASTA_LOGS_COLETA = PASTA_LOGS / "coleta"
ARQUIVO_TRAVA = PASTA_LOGS_COLETA / "em_execucao.json"
ARQUIVO_PROGRESSO = PASTA_LOGS_COLETA / "progresso.json"
PROGRESSO_VALIDO_HORAS = 24
ARQUIVO_HISTORICO = PASTA_LOGS / "execucoes_coleta.jsonl"
PASTA_MANAGER = RAIZ / "backend" / "desctrl_manager"
ARQUIVO_LOG_MANAGER = PASTA_MANAGER / "logs" / "manager.log"
ARQUIVO_CONFIG = PASTA_MANAGER / "logs" / "config.json"
CHAVE_SSH_PADRAO = str(RAIZ.parent / "desctrl-aws.pem")

ETAPAS = (
    ("catalogo", "Catálogo"),
    ("steam", "Steam"),
    ("epic", "Epic"),
    ("playstation", "PlayStation (console)"),
    ("alertas", "Alertas de preço"),
    ("limpeza", "Limpeza de promoções"),
    ("precos_atuais", "Preços atuais do catálogo"),
)


# ------------------------------------------------------------ configuração

def ler_config():
    config = {
        "ssh_host": SSH_HOST_PADRAO,
        "ssh_chave": CHAVE_SSH_PADRAO,
        "api_url": API_URL_PADRAO,
        "horario": HORARIO_PADRAO,
        "aws_regiao": AWS_REGIAO_PADRAO,
        "aws_security_group": AWS_SECURITY_GROUP_PADRAO,
        "aws_access_key_id": "",
        "aws_secret_access_key": "",
    }
    try:
        config.update(json.loads(ARQUIVO_CONFIG.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return config


def salvar_config(config):
    ARQUIVO_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    ARQUIVO_CONFIG.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


def _valor_env(nome):
    """Lê uma variável do .env da raiz (formato simples CHAVE=valor)."""
    for arquivo in (RAIZ / ".env", RAIZ / "backend" / ".env"):
        try:
            linhas = arquivo.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for linha in linhas:
            linha = linha.strip()
            if linha.startswith(f"{nome}="):
                return linha.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def destino_banco():
    """(host, porta, banco) do DATABASE_URL de produção, sem a senha."""
    url = _valor_env("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL não está definida no .env da raiz do projeto.")
    partes = urlsplit(url)
    return partes.hostname or "localhost", partes.port or 5432, partes.path.lstrip("/")


# ------------------------------------------------------------------ python

def python_do_projeto(sem_janela=False):
    """Python do venv do projeto (pythonw.exe quando não deve abrir janela)."""
    nome = "pythonw.exe" if sem_janela else "python.exe"
    for pasta in ("venv", ".venv", "backend/venv", "backend/.venv"):
        candidato = RAIZ / pasta / "Scripts" / nome
        if candidato.is_file():
            return str(candidato)
    encontrado = shutil.which("pythonw" if sem_janela else "python")
    if encontrado:
        return encontrado
    raise RuntimeError("Não encontrei o Python do projeto (pasta venv) nem um Python no PATH.")


# ------------------------------------------------------------------- túnel

def porta_aberta(host, porta, timeout=1.0):
    try:
        with socket.create_connection((host, porta), timeout=timeout):
            return True
    except OSError:
        return False


def ip_publico():
    try:
        with urlopen("https://api.ipify.org", timeout=8) as resposta:
            return resposta.read().decode("ascii").strip()
    except Exception:
        return None


def _dica_ssh_bloqueado():
    """Timeout na porta 22 costuma ser o Security Group da EC2 com um IP antigo."""
    ip = ip_publico()
    alvo = f"{ip}/32" if ip else "o seu IP atual (My IP)"
    return (
        "\n\nProvável causa: o Security Group da EC2 só libera SSH (porta 22) para um IP "
        "antigo, e o IP público desta internet mudou. No console da AWS: EC2 > Instâncias > "
        "Segurança > Security Group > Editar regras de entrada > regra SSH (22) com origem "
        f"{alvo}. Depois rode a coleta de novo. Para o Manager fazer isso sozinho, preencha "
        "a chave da AWS em Configurações."
    )


# ------------------------------------------------- regra SSH na AWS (EC2)
#
# O IP de casa muda a cada reinício do roteador e o Security Group da EC2 só
# libera a porta 22 para um IP. Com uma chave IAM restrita a esse grupo, o
# Manager troca a origem da regra para o IP atual. A chamada à API da EC2 é
# assinada à mão (AWS Signature V4) para não depender do boto3 no EXE.

class SshBloqueado(RuntimeError):
    """A porta 22 da EC2 não respondeu (timeout de conexão)."""


def aws_configurada(config):
    return bool(config.get("aws_access_key_id") and config.get("aws_secret_access_key"))


def _assinar_v4(segredo, dia, regiao, servico, texto):
    chave = ("AWS4" + segredo).encode()
    for parte in (dia, regiao, servico, "aws4_request"):
        chave = hmac.new(chave, parte.encode(), hashlib.sha256).digest()
    return hmac.new(chave, texto.encode(), hashlib.sha256).hexdigest()


def _cabecalhos_ec2(config, corpo, agora=None):
    """Cabeçalhos assinados (SigV4) de um POST na API de consulta da EC2."""
    regiao = config.get("aws_regiao") or AWS_REGIAO_PADRAO
    host = f"ec2.{regiao}.amazonaws.com"
    agora = agora or datetime.now(timezone.utc)
    amz_data = agora.strftime("%Y%m%dT%H%M%SZ")
    dia = amz_data[:8]
    tipo = "application/x-www-form-urlencoded; charset=utf-8"
    assinados = "content-type;host;x-amz-date"
    canonica = "\n".join([
        "POST", "/", "",
        f"content-type:{tipo}\nhost:{host}\nx-amz-date:{amz_data}\n",
        assinados,
        hashlib.sha256(corpo).hexdigest(),
    ])
    escopo = f"{dia}/{regiao}/ec2/aws4_request"
    texto = "\n".join(["AWS4-HMAC-SHA256", amz_data, escopo, hashlib.sha256(canonica.encode()).hexdigest()])
    assinatura = _assinar_v4(config["aws_secret_access_key"].strip(), dia, regiao, "ec2", texto)
    return host, {
        "Content-Type": tipo,
        "X-Amz-Date": amz_data,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={config['aws_access_key_id'].strip()}/{escopo}, "
            f"SignedHeaders={assinados}, Signature={assinatura}"
        ),
    }


def _xml_sem_namespace(conteudo):
    raiz = ElementTree.fromstring(conteudo)
    for elemento in raiz.iter():
        elemento.tag = elemento.tag.rsplit("}", 1)[-1]
    return raiz


def _ec2(config, acao, parametros):
    corpo = urlencode({"Action": acao, "Version": "2016-11-15", **parametros}).encode()
    host, cabecalhos = _cabecalhos_ec2(config, corpo)
    pedido = Request(f"https://{host}/", data=corpo, headers=cabecalhos, method="POST")
    try:
        with urlopen(pedido, timeout=20) as resposta:
            return _xml_sem_namespace(resposta.read())
    except HTTPError as erro:
        conteudo = erro.read()
        try:
            raiz = _xml_sem_namespace(conteudo)
            codigo, mensagem = raiz.findtext(".//Code"), raiz.findtext(".//Message")
        except ElementTree.ParseError:
            codigo, mensagem = f"HTTP {erro.code}", conteudo.decode("utf-8", "replace")[:300]
        raise RuntimeError(f"AWS recusou {acao}: {codigo}: {mensagem}") from None


def liberar_ip_ssh(config):
    """Deixa a regra SSH (22) do Security Group apontando para o IP atual.

    Devolve (ip, mudou). Se já existe uma regra 22 para o IP, não mexe em nada.
    """
    if not aws_configurada(config):
        raise RuntimeError("A chave da AWS não está preenchida em Configurações.")
    ip = ip_publico()
    if not ip:
        raise RuntimeError("Não consegui descobrir o IP público desta internet (api.ipify.org).")
    cidr = f"{ip}/32"
    grupo = config.get("aws_security_group") or AWS_SECURITY_GROUP_PADRAO
    raiz = _ec2(config, "DescribeSecurityGroupRules", {"Filter.1.Name": "group-id", "Filter.1.Value.1": grupo})
    regras = [
        item for item in raiz.findall("./securityGroupRuleSet/item")
        if item.findtext("isEgress") == "false"
        and item.findtext("ipProtocol") == "tcp"
        and item.findtext("fromPort") == "22"
        and item.findtext("toPort") == "22"
        and item.findtext("cidrIpv4")
    ]
    if any(item.findtext("cidrIpv4") == cidr for item in regras):
        return ip, False
    if regras:
        _ec2(config, "ModifySecurityGroupRules", {
            "GroupId": grupo,
            "SecurityGroupRule.1.SecurityGroupRuleId": regras[0].findtext("securityGroupRuleId"),
            "SecurityGroupRule.1.SecurityGroupRule.IpProtocol": "tcp",
            "SecurityGroupRule.1.SecurityGroupRule.FromPort": "22",
            "SecurityGroupRule.1.SecurityGroupRule.ToPort": "22",
            "SecurityGroupRule.1.SecurityGroupRule.CidrIpv4": cidr,
            "SecurityGroupRule.1.SecurityGroupRule.Description": DESCRICAO_REGRA_SSH,
        })
    else:
        _ec2(config, "AuthorizeSecurityGroupIngress", {
            "GroupId": grupo,
            "IpPermissions.1.IpProtocol": "tcp",
            "IpPermissions.1.FromPort": "22",
            "IpPermissions.1.ToPort": "22",
            "IpPermissions.1.IpRanges.1.CidrIp": cidr,
            "IpPermissions.1.IpRanges.1.Description": DESCRICAO_REGRA_SSH,
        })
    registrar_manager(f"[INFO] Regra SSH do {grupo} atualizada para {cidr}.")
    return ip, True


def abrir_tunel(config, porta_local):
    """Abre o túnel até o banco; se a porta 22 estiver bloqueada, libera o IP na AWS e tenta de novo."""
    if not shutil.which("ssh"):
        raise RuntimeError("O executável ssh não foi encontrado no PATH do Windows.")
    chave = config["ssh_chave"]
    if not os.path.isfile(chave):
        raise RuntimeError(f"Chave SSH não encontrada: {chave}")
    try:
        return _abrir_tunel_uma_vez(config, porta_local)
    except SshBloqueado as erro:
        if not aws_configurada(config):
            raise RuntimeError(f"{erro}{_dica_ssh_bloqueado()}") from None
        print("A porta 22 da EC2 não respondeu. Liberando o IP atual no Security Group ...", flush=True)
        try:
            ip, mudou = liberar_ip_ssh(config)
        except Exception as falha:
            raise RuntimeError(f"{erro}\n\nTentei liberar o IP atual na AWS e não deu: {falha}") from None
        if not mudou:
            raise RuntimeError(
                f"{erro}\n\nA regra SSH já libera o IP {ip}; o bloqueio é outro "
                "(instância parada, firewall local ou rede)."
            ) from None
        print(f"Regra SSH atualizada para {ip}/32. Tentando o túnel de novo ...", flush=True)
        time.sleep(5)
        return _abrir_tunel_uma_vez(config, porta_local)


def _abrir_tunel_uma_vez(config, porta_local):
    """Abre `ssh -N -L porta_local:127.0.0.1:5432` e espera a porta responder."""
    chave = config["ssh_chave"]
    processo = subprocess.Popen(
        [
            "ssh", "-N", "-i", chave,
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=4",
            "-o", "ConnectTimeout=15",
            "-L", f"{porta_local}:127.0.0.1:{PORTA_BANCO_REMOTA}",
            config["ssh_host"],
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=SEM_JANELA,
    )
    limite = time.monotonic() + 25
    while time.monotonic() < limite:
        if processo.poll() is not None:
            erro = (processo.stderr.read() or b"").decode("utf-8", "replace").strip()
            mensagem = f"O túnel SSH não abriu: {erro or f'código {processo.returncode}'}"
            if "timed out" in erro.lower():
                raise SshBloqueado(mensagem)
            raise RuntimeError(mensagem)
        if porta_aberta("127.0.0.1", porta_local):
            return processo
        time.sleep(0.5)
    processo.kill()
    raise RuntimeError("O túnel SSH não respondeu em 25 segundos.")


# -------------------------------------------------------- vigia da conexão
#
# A coleta leva uns 40 minutos e depende da internet de casa. Durante a
# execução, o vigia confere a cada 10 s se a internet e o túnel até o banco
# estão de pé. Numa queda, avisa no log, espera a conexão voltar e reabre o
# túnel se preciso (com o roteador reiniciado o IP muda, e abrir_tunel libera
# o IP novo na AWS). O agendador pergunta ao vigia se houve queda durante uma
# etapa para refazê-la.

INTERVALO_VIGIA = 10
FALHAS_PARA_QUEDA = 2
ESPERA_MAXIMA_CONEXAO = 2 * 60 * 60
# 1.1.1.1 e 8.8.8.8 não respondem na porta 443 nesta rede; nomes, sim.
HOSTS_TESTE_INTERNET = ("api.steampowered.com", "www.google.com")


def _host_ssh(config):
    return config["ssh_host"].rsplit("@", 1)[-1].split(":")[0]


def _encerrar_processo(processo):
    if processo is None or processo.poll() is not None:
        return
    processo.terminate()
    try:
        processo.wait(timeout=5)
    except subprocess.TimeoutExpired:
        processo.kill()


def _formatar_tempo(segundos):
    minutos = int(segundos // 60)
    return f"{minutos} min" if minutos else f"{int(segundos)} s"


def _banco_responde(timeout=8):
    """SELECT 1 no banco do .env. Só roda no executor (Python do projeto)."""
    url = _valor_env("DATABASE_URL")
    if not url:
        return False
    try:
        import psycopg2
    except ImportError:  # sem como testar daqui: confia no túnel
        return True
    try:
        conexao = psycopg2.connect(url.replace("postgresql+psycopg2://", "postgresql://", 1),
                                   connect_timeout=timeout)
    except Exception:
        return False
    try:
        with conexao.cursor() as cursor:
            cursor.execute("SELECT 1")
        return True
    except Exception:
        return False
    finally:
        conexao.close()


class VigiaConexao:
    """Acompanha a internet e o túnel durante a coleta (ver o comentário acima)."""

    def __init__(self, porta_local=None, tunel=None, config=None):
        self.porta_local = porta_local  # None: o banco não passa por túnel (ambiente dev)
        self.tunel = tunel              # processo ssh em uso
        self.config = config or ler_config()
        self.hosts_teste = ((_host_ssh(self.config),) if porta_local else ()) + HOSTS_TESTE_INTERNET
        self.quedas = 0
        self._inicio_queda = None
        self._online = threading.Event()
        self._online.set()
        self._acordar = threading.Event()
        self._parar = threading.Event()
        self._trava = threading.Lock()
        self._thread = threading.Thread(target=self._vigiar, name="vigia-conexao", daemon=True)

    def iniciar(self):
        self._thread.start()
        return self

    def parar(self):
        """Para de vigiar e fecha o túnel em uso. Diz se havia um túnel aberto."""
        self._parar.set()
        self._acordar.set()
        if self._thread.is_alive():
            self._thread.join(timeout=90)  # pode estar no meio de abrir_tunel
        with self._trava:
            tunel, self.tunel = self.tunel, None
        _encerrar_processo(tunel)
        return tunel is not None

    @property
    def fora_do_ar(self):
        return not self._online.is_set()

    def aguardar_conexao(self, limite=ESPERA_MAXIMA_CONEXAO):
        """Bloqueia até a conexão estar de pé (True) ou o limite acabar (False)."""
        if self._online.is_set():
            ok, motivo, _ = self._verificar(testar_banco=True)
            if ok:
                return True
            self._marcar_queda(motivo)
        self._acordar.set()
        return self._online.wait(limite)

    # ------------------------------------------------------------ internos

    def _vigiar(self):
        falhas = 0
        while not self._parar.is_set():
            if not self._online.is_set():
                self._recuperar()
                falhas = 0
                continue
            self._acordar.wait(INTERVALO_VIGIA)
            self._acordar.clear()
            if self._parar.is_set() or not self._online.is_set():
                continue
            ok, motivo, grave = self._verificar()
            if ok:
                falhas = 0
                continue
            falhas += 1
            if grave or falhas >= FALHAS_PARA_QUEDA:
                self._marcar_queda(motivo)

    def _verificar(self, testar_banco=False):
        """(ok, motivo, grave). Grave: não precisa de segunda confirmação."""
        with self._trava:
            tunel = self.tunel
        if self.porta_local:
            if tunel is not None and tunel.poll() is not None:
                return False, "o túnel SSH até o banco fechou", True
            if not porta_aberta("127.0.0.1", self.porta_local, 3):
                return False, "o túnel SSH até o banco não está aberto", True
        if not self._internet_ok():
            return False, "sem internet", False
        if testar_banco and self.porta_local and not _banco_responde():
            return False, "o banco não respondeu pelo túnel", True
        return True, "", False

    def _internet_ok(self):
        return any(porta_aberta(host, 443, 5) for host in self.hosts_teste)

    def _marcar_queda(self, motivo):
        with self._trava:
            if not self._online.is_set():
                return
            self._online.clear()
            self.quedas += 1
            self._inicio_queda = time.monotonic()
        print(
            f"\n[CONEXÃO] Conexão perdida às {datetime.now():%H:%M:%S} ({motivo}). "
            "A coleta espera a conexão voltar e continua sozinha.",
            flush=True,
        )

    def _recuperar(self):
        """Espera a internet voltar e deixa o túnel funcionando de novo."""
        aviso_anterior = None
        while not self._parar.is_set():
            if not self._internet_ok():
                self._parar.wait(INTERVALO_VIGIA)
                continue
            if self.porta_local and not self._tunel_funciona():
                try:
                    self._reabrir_tunel()
                except Exception as erro:
                    aviso = (str(erro).strip().splitlines() or [type(erro).__name__])[0]
                    if aviso != aviso_anterior:
                        print(f"[CONEXÃO] A internet voltou, mas o túnel ainda não abriu ({aviso}). "
                              "Nova tentativa a cada 30 s.", flush=True)
                        aviso_anterior = aviso
                    self._parar.wait(30)
                    continue
                if self._parar.is_set():
                    return
                if not _banco_responde():
                    self._parar.wait(INTERVALO_VIGIA)
                    continue
            break
        if self._parar.is_set():
            return
        fora = time.monotonic() - (self._inicio_queda or time.monotonic())
        print(f"[CONEXÃO] Conexão de volta às {datetime.now():%H:%M:%S} "
              f"(ficou fora por {_formatar_tempo(fora)}).", flush=True)
        self._online.set()

    def _tunel_funciona(self):
        with self._trava:
            tunel = self.tunel
        if tunel is not None and tunel.poll() is not None:
            return False
        return porta_aberta("127.0.0.1", self.porta_local, 3) and _banco_responde()

    def _reabrir_tunel(self):
        with self._trava:
            antigo, self.tunel = self.tunel, None
        _encerrar_processo(antigo)  # pode ter ficado preso à conexão que caiu
        novo = abrir_tunel(self.config, self.porta_local)
        with self._trava:
            parado = self._parar.is_set()
            if not parado:
                self.tunel = novo
        if parado:
            _encerrar_processo(novo)
            return
        print("[CONEXÃO] Túnel SSH reaberto.", flush=True)


# ---------------------------------------------------------------- processos

def processo_ativo(pid):
    """Verdadeiro se o PID existe e não terminou (Windows)."""
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        codigo = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(codigo)):
            return False
        return codigo.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def execucao_atual():
    """Dados da coleta em andamento (de qualquer origem) ou None."""
    try:
        dados = json.loads(ARQUIVO_TRAVA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dados if processo_ativo(dados.get("pid")) else None


def iniciar_coleta(etapas=None, origem="manual", continuar=False):
    """Dispara o executor em segundo plano, independente do Manager.

    Com continuar=True, roda só as etapas que faltaram na coleta interrompida.
    """
    if execucao_atual():
        raise RuntimeError("Já existe uma coleta em andamento.")
    comando = [python_do_projeto(sem_janela=True), "-m", "backend.desctrl_manager.executor",
               "--origem", origem]
    if continuar:
        comando.append("--continuar")
    elif etapas:
        comando += ["--etapas", ",".join(etapas)]
    return subprocess.Popen(
        comando, cwd=str(RAIZ), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=DESANEXADO, close_fds=True,
    )


def parar_coleta():
    """Encerra a coleta em andamento e o túnel aberto por ela."""
    atual = execucao_atual()
    if not atual:
        return False
    subprocess.run(["taskkill", "/PID", str(atual["pid"]), "/T", "/F"],
                   capture_output=True, creationflags=SEM_JANELA)
    try:
        ARQUIVO_TRAVA.unlink()
    except OSError:
        pass
    return True


def testar_banco():
    """Roda o teste de conexão no Python do projeto. Retorna (ok, mensagem)."""
    processo = subprocess.run(
        [python_do_projeto(), "-X", "utf8", "-m", "backend.desctrl_manager.executor", "--testar-banco"],
        cwd=str(RAIZ), capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=90, creationflags=SEM_JANELA, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    saida = (processo.stdout or "").strip().splitlines()
    mensagem = saida[-1] if saida else (processo.stderr or "").strip()[-500:]
    return processo.returncode == 0, mensagem


# --------------------------------------------------------------- progresso
#
# Quais etapas da coleta já terminaram. Se a coleta parar no meio (internet
# fora por mais de 2 h, PC desligado, botão Parar), o Manager oferece
# continuar só com as etapas que faltaram. As etapas podem ser refeitas sem
# duplicar dados: as lojas só gravam o que mudou desde o último registro.

def _arquivo_progresso(ambiente="producao"):
    if ambiente == "dev":
        return ARQUIVO_PROGRESSO.with_name("progresso_dev.json")
    return ARQUIVO_PROGRESSO


def ler_progresso(ambiente="producao"):
    try:
        return json.loads(_arquivo_progresso(ambiente).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def salvar_progresso(progresso, ambiente="producao"):
    arquivo = _arquivo_progresso(ambiente)
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    temporario = arquivo.with_suffix(".tmp")
    temporario.write_text(json.dumps(progresso, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(temporario, arquivo)


def apagar_progresso(ambiente="producao"):
    try:
        _arquivo_progresso(ambiente).unlink()
    except OSError:
        pass


def etapas_pendentes(progresso):
    concluidas = set(progresso.get("concluidas") or [])
    return [chave for chave in (progresso.get("etapas") or []) if chave not in concluidas]


def progresso_pendente(ambiente="producao"):
    """Coleta interrompida nas últimas 24 h que dá para continuar, ou None."""
    progresso = ler_progresso(ambiente)
    if not progresso or execucao_atual():
        return None
    pendentes = etapas_pendentes(progresso)
    try:
        inicio = datetime.fromisoformat(progresso["inicio"])
    except (KeyError, TypeError, ValueError):
        return None
    if not pendentes or datetime.now() - inicio > timedelta(hours=PROGRESSO_VALIDO_HORAS):
        return None
    return {**progresso, "pendentes": pendentes}


# --------------------------------------------------------------- histórico

def historico(limite=100):
    """Execuções registradas, da mais recente para a mais antiga."""
    try:
        linhas = ARQUIVO_HISTORICO.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    execucoes = []
    for linha in reversed(linhas):
        try:
            registro = json.loads(linha)
        except ValueError:
            continue
        if (registro.get("ambiente") or "producao") != "producao":
            continue
        execucoes.append(registro)
        if len(execucoes) >= limite:
            break
    return execucoes


def ultimas_linhas(arquivo, quantidade=200):
    try:
        with open(arquivo, "rb") as f:
            f.seek(0, os.SEEK_END)
            tamanho = f.tell()
            f.seek(max(0, tamanho - 256 * 1024))
            texto = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return texto.splitlines()[-quantidade:]


def limpar_logs_antigos():
    arquivos = sorted(PASTA_LOGS_COLETA.glob("coleta_*.log"))
    for arquivo in arquivos[:-LOGS_MANTIDOS]:
        try:
            arquivo.unlink()
        except OSError:
            pass


def registrar_manager(mensagem):
    """Log do próprio Manager, com rotação simples (2 MB, 1 arquivo antigo)."""
    linha = f"{datetime.now():%Y-%m-%d %H:%M:%S} {mensagem}\n"
    try:
        ARQUIVO_LOG_MANAGER.parent.mkdir(parents=True, exist_ok=True)
        if ARQUIVO_LOG_MANAGER.exists() and ARQUIVO_LOG_MANAGER.stat().st_size > TAMANHO_MAXIMO_LOG_MANAGER:
            antigo = ARQUIVO_LOG_MANAGER.with_suffix(".log.1")
            if antigo.exists():
                antigo.unlink()
            ARQUIVO_LOG_MANAGER.rename(antigo)
        with ARQUIVO_LOG_MANAGER.open("a", encoding="utf-8") as f:
            f.write(linha)
    except OSError:
        pass
    return linha.rstrip()


# ----------------------------------------------------- tarefa do Windows

def _powershell(script, timeout=30):
    processo = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=SEM_JANELA,
    )
    if processo.returncode:
        raise RuntimeError((processo.stderr or processo.stdout).strip()[-800:])
    return processo.stdout.strip()


def _ps_texto(valor):
    return "'" + str(valor).replace("'", "''") + "'"


def agendar_coleta_diaria(horario):
    """Cria/atualiza a tarefa do Agendador de Tarefas do Windows."""
    datetime.strptime(horario, "%H:%M")
    script = f"""
$acao = New-ScheduledTaskAction -Execute {_ps_texto(python_do_projeto(sem_janela=True))} `
    -Argument '-m backend.desctrl_manager.executor --origem agendada' `
    -WorkingDirectory {_ps_texto(RAIZ)}
$gatilho = New-ScheduledTaskTrigger -Daily -At {_ps_texto(horario)}
$config = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3)
Register-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)} -Action $acao -Trigger $gatilho `
    -Settings $config -Description 'Coleta diária de preços do DESCTRL (criada pelo DESCTRL Manager).' `
    -Force | Out-Null
"""
    _powershell(script)


def remover_agendamento():
    _powershell(f"Unregister-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)} -Confirm:$false")


def estado_agendamento():
    """{'existe', 'ativa', 'horario', 'proxima', 'ultima', 'ultimo_resultado'}."""
    script = f"""
$t = Get-ScheduledTask -TaskName {_ps_texto(NOME_TAREFA)} -ErrorAction SilentlyContinue
if (-not $t) {{ '{{"existe": false}}'; exit 0 }}
$i = $t | Get-ScheduledTaskInfo
[pscustomobject]@{{
  existe = $true
  ativa = ($t.State -ne 'Disabled')
  estado = [string]$t.State
  horario = ([datetime]$t.Triggers[0].StartBoundary).ToString('HH:mm')
  proxima = if ($i.NextRunTime) {{ $i.NextRunTime.ToString('dd/MM/yyyy HH:mm') }} else {{ '' }}
  ultima = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) {{ $i.LastRunTime.ToString('dd/MM/yyyy HH:mm') }} else {{ '' }}
  ultimo_resultado = $i.LastTaskResult
}} | ConvertTo-Json -Compress
"""
    return json.loads(_powershell(script) or '{"existe": false}')
