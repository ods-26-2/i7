"""
Envio opcional dos mosaicos do I7 ao A8 (relatório de acessos).

A cada quadro com placa publicada, o I7 manda o mosaico (JPEG) ao A8, que o guarda por 7 dias (até 2 GB; as
mais antigas saem primeiro) e o mostra no relatório de acessos, ligado à leitura pelo `message_id` do evento:

    POST {MOSAICO_ENVIO_URL}/api/mosaicos/<message_id>
    Authorization: Bearer <MOSAICO_TOKEN>
    Content-Type: image/jpeg
    (corpo: o JPEG)          201 ok | 401 token errado | 503 recebimento desligado | 413 grande demais

O envio é OPCIONAL e nunca atrasa nem impede a publicação da placa. `enviar()` só entrega o mosaico a
uma fila curta e volta na hora; duas threads em segundo plano fazem o resto:
  1. codificação: reduz a largura até MOSAICO_ENVIO_LARGURA_MAX e codifica o JPEG UMA vez por mosaico,
     colocando um item (message_id, bytes) por leitura na fila de envio (50 itens);
  2. envio: faz os POSTs (timeout de 5 s, sem novas tentativas).
Fila cheia ou A8 fora do ar: a imagem é descartada e contada, sem exceção. No fim, encerrar() espera até
5 s pela fila; o que não foi enviado nesse prazo entra como descartado.

Variáveis (lidas em criar_enviador, depois que o .env já foi carregado):
    MOSAICO_ENVIO_URL           endereço do A8 (ex.: http://34.95.227.33:3000); vazio = desligado
    MOSAICO_TOKEN               o mesmo MOSAICO_TOKEN do backend/.env do A8
    MOSAICO_ENVIO_LARGURA_MAX   largura máxima da imagem enviada, em pixels (padrão 960)
    MOSAICO_ENVIO_QUALIDADE     qualidade do JPEG, de 1 a 100 (padrão 75)
    SOURCE_ID                   precisa ter o CNPJ: <CNPJ>/cam-entrada ou <CNPJ>/cam-saida
Só funciona com PUBLICACAO_MODO=kafka (sem evento no Kafka, o A8 não tem a leitura para ligar à imagem) e com
SOURCE_ID com CNPJ (o A8 não mostra no relatório leituras sem CNPJ; o formato antigo, sem CNPJ, continua sendo
publicado no Kafka, mas sem envio de mosaicos).

Só usa a biblioteca padrão do Python, mais o OpenCV (já usado pelo pipeline).
"""
import os
import queue
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import cv2

TAMANHO_FILA = 50          # itens (message_id, JPEG) esperando o POST; com a fila cheia, os novos são descartados
TAMANHO_FILA_IMAGENS = 5   # mosaicos esperando a codificação (cada um ocupa alguns MB antes de virar JPEG)
TIMEOUT_S = 5              # tempo máximo de cada POST (conexão e resposta)
AVISAR_A_CADA = 50         # falhas e descartes: avisa no primeiro e depois a cada AVISAR_A_CADA
LARGURA_MAX_PADRAO = 960
QUALIDADE_PADRAO = 75
# Mesma regra do A8 (backend/src/cancela/camera.js), já sem espaços nas pontas e em minúsculas.
SOURCE_ID_COM_CNPJ = re.compile(r"[0-9]{14}/cam-(entrada|saida)")

MOTIVOS_HTTP = {
    401: "token recusado pelo A8 (confira MOSAICO_TOKEN)",
    404: "rota não encontrada no A8 (confira MOSAICO_ENVIO_URL)",
    413: "imagem grande demais para o A8 (reduza MOSAICO_ENVIO_LARGURA_MAX ou MOSAICO_ENVIO_QUALIDADE)",
    503: "recebimento de mosaicos desligado no A8",
}

_avisos_dados = set()   # avisos de configuração: cada um aparece uma vez só por execução


def _avisar_uma_vez(mensagem: str):
    if mensagem not in _avisos_dados:
        _avisos_dados.add(mensagem)
        print(mensagem)


def _hora_de_avisar(antes: int, depois: int) -> bool:
    """Na primeira ocorrência e depois a cada AVISAR_A_CADA."""
    return antes == 0 or depois // AVISAR_A_CADA > antes // AVISAR_A_CADA


def _env_inteiro(nome: str, padrao: int, minimo: int, maximo: int) -> int:
    """Inteiro do ambiente; vazio ou inválido usa o padrão (com aviso), sem interromper o I7."""
    texto = os.getenv(nome, "").strip()
    if not texto:
        return padrao
    try:
        valor = int(texto)
    except ValueError:
        valor = None
    if valor is None or not minimo <= valor <= maximo:
        _avisar_uma_vez(f"[MOSAICOS] {nome}='{texto}' inválido (use um inteiro de {minimo} a {maximo}); "
                        f"usando {padrao}")
        return padrao
    return valor


def _motivo(erro: Exception) -> str:
    """Texto curto para o log a partir do erro do POST."""
    if isinstance(erro, urllib.error.HTTPError):
        return f"HTTP {erro.code}, " + MOTIVOS_HTTP.get(erro.code, erro.reason or "resposta inesperada")
    if isinstance(erro, urllib.error.URLError):
        erro = erro.reason if isinstance(erro.reason, Exception) else erro
        if not isinstance(erro, (TimeoutError, socket.timeout)):
            return f"A8 inacessível ({erro})"
    if isinstance(erro, (TimeoutError, socket.timeout)):
        return f"o A8 não respondeu em {TIMEOUT_S} s"
    return f"{type(erro).__name__}: {erro}"


class EnviadorNulo:
    """Envio desligado: mesma interface, não faz nada."""
    ativo = False

    def enviar(self, img_bgr, message_ids):
        pass

    def encerrar(self, timeout: float = TIMEOUT_S):
        pass

    def resumo(self) -> str:
        return ""


class EnviadorMosaicos:
    """
    Envia os mosaicos ao A8 em segundo plano. `enviar()` nunca bloqueia nem lança exceção;
    `encerrar()` espera as filas esvaziarem (até o timeout) e para as threads.
    Contagem por message_id: ao fim, enviados + falhas + descartados = leituras entregues a enviar().
    """
    ativo = True

    def __init__(self, url: str, token: str, largura_max: int = LARGURA_MAX_PADRAO,
                 qualidade: int = QUALIDADE_PADRAO):
        self.url = url.rstrip("/")
        self._token = token
        self.largura_max = int(largura_max)
        self.qualidade = int(qualidade)
        self.enviados = 0
        self.falhas = 0
        self.descartados = 0
        self._recebidos = 0         # message_ids entregues a enviar()
        self._encerrado = False     # depois do encerrar(), os contadores não mudam mais
        self._trava = threading.Lock()
        self._fila_imagens = queue.Queue(maxsize=TAMANHO_FILA_IMAGENS)   # (mosaico, ids) a codificar
        self._fila = queue.Queue(maxsize=TAMANHO_FILA)                    # (message_id, JPEG) a enviar
        self._parar = threading.Event()
        self._threads = [threading.Thread(target=self._codificar_continuamente, name="mosaicos-jpeg", daemon=True),
                         threading.Thread(target=self._enviar_continuamente, name="mosaicos-post", daemon=True)]
        for thread in self._threads:
            thread.start()

    # ---------------------------- thread principal ----------------------------
    def enviar(self, img_bgr, message_ids):
        """
        Agenda o envio do mosaico, uma cópia por message_id não vazio. Volta na hora: a redução, o JPEG e
        o POST são feitos em segundo plano. Não altere a imagem depois (o pipeline monta um mosaico novo
        a cada quadro).
        """
        try:
            ids = [str(i) for i in (message_ids or ()) if i]
            if not ids or self._parar.is_set():
                return
            with self._trava:
                self._recebidos += len(ids)
            try:
                self._fila_imagens.put_nowait((img_bgr, ids))
            except queue.Full:
                self._contar_descarte(len(ids))
        except Exception:   # última proteção (ids em formato inesperado etc.): nunca derruba o pipeline
            pass

    def encerrar(self, timeout: float = TIMEOUT_S):
        """Espera as filas esvaziarem por até `timeout` segundos e para as threads. O que sobrar é descartado."""
        prazo = time.monotonic() + max(0.0, timeout)
        for fila in (self._fila_imagens, self._fila):   # primeiro a codificação, depois os POSTs
            with fila.all_tasks_done:
                while fila.unfinished_tasks:
                    restante = prazo - time.monotonic()
                    if restante <= 0:
                        break
                    fila.all_tasks_done.wait(restante)
        with self._trava:
            if self._encerrado:
                return
            self._encerrado = True
            pendentes = self._recebidos - self.enviados - self.falhas - self.descartados
            self.descartados += pendentes
        self._parar.set()
        for fila in (self._fila_imagens, self._fila):   # libera a memória do que não foi enviado
            while True:
                try:
                    fila.get_nowait()
                except queue.Empty:
                    break
                fila.task_done()
        if pendentes:
            print(f"[MOSAICOS] {pendentes} mosaico(s) não enviado(s) dentro do prazo de encerramento "
                  f"({timeout:g} s): descartado(s)")
        # As threads são daemon: um POST ainda em andamento não segura o fim do programa.
        fim_espera = time.monotonic() + 0.3
        for thread in self._threads:
            thread.join(timeout=max(0.0, fim_espera - time.monotonic()))

    def resumo(self) -> str:
        with self._trava:
            return (f"Mosaicos enviados ao A8: {self.enviados} "
                    f"(falhas: {self.falhas}, descartados: {self.descartados})")

    # ----------------------------- contadores -----------------------------
    def _contar_descarte(self, quantidade: int = 1):
        with self._trava:
            if self._encerrado:
                return
            antes = self.descartados
            self.descartados += quantidade
            depois = self.descartados
        if _hora_de_avisar(antes, depois):
            print(f"[MOSAICOS] fila de envio cheia: mosaico descartado ({depois} até agora). "
                  f"O A8 está lento ou fora do ar?")

    def _contar_falha(self, motivo: str, quantidade: int = 1):
        with self._trava:
            if self._encerrado:   # o resumo já foi mostrado: não conta nem escreve no terminal
                return
            antes = self.falhas
            self.falhas += quantidade
            depois = self.falhas
        if _hora_de_avisar(antes, depois):
            print(f"[MOSAICOS] falha ao enviar ao A8 ({depois} até agora): {motivo}")

    # ----------------------------- threads -----------------------------
    def _codificar_continuamente(self):
        while not self._parar.is_set():
            try:
                img_bgr, ids = self._fila_imagens.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                dados = self._codificar(img_bgr)
            except Exception as erro:
                self._contar_falha(f"não foi possível preparar o mosaico ({type(erro).__name__}: {erro})", len(ids))
            else:
                for message_id in ids:
                    try:
                        self._fila.put_nowait((message_id, dados))
                    except queue.Full:
                        self._contar_descarte()
            finally:
                self._fila_imagens.task_done()

    def _codificar(self, img_bgr) -> bytes:
        """Reduz a largura até `largura_max` (mantendo a proporção) e codifica em JPEG uma vez."""
        altura, largura = img_bgr.shape[:2]
        if largura > self.largura_max:
            nova_altura = max(1, round(altura * self.largura_max / largura))
            img_bgr = cv2.resize(img_bgr, (self.largura_max, nova_altura), interpolation=cv2.INTER_AREA)
        ok, buffer = cv2.imencode(".jpg", img_bgr, [cv2.IMWRITE_JPEG_QUALITY, self.qualidade])
        if not ok:
            raise ValueError("cv2.imencode falhou")
        return buffer.tobytes()

    def _enviar_continuamente(self):
        while not self._parar.is_set():
            try:
                message_id, dados = self._fila.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self._parar.is_set():
                    continue
                self._postar(message_id, dados)
            except Exception as erro:
                self._contar_falha(_motivo(erro))
            else:
                with self._trava:
                    if not self._encerrado:
                        self.enviados += 1
            finally:
                self._fila.task_done()

    def _postar(self, message_id: str, dados: bytes):
        destino = f"{self.url}/api/mosaicos/{urllib.parse.quote(message_id, safe='')}"
        pedido = urllib.request.Request(destino, data=dados, method="POST", headers={
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "image/jpeg",
        })
        try:
            with urllib.request.urlopen(pedido, timeout=TIMEOUT_S) as resposta:
                resposta.read()
        except urllib.error.HTTPError as erro:
            erro.close()
            raise


def criar_enviador(modo_publicacao: str):
    """
    EnviadorMosaicos se MOSAICO_ENVIO_URL estiver preenchida (com PUBLICACAO_MODO=kafka, MOSAICO_TOKEN e
    SOURCE_ID com CNPJ); senão EnviadorNulo. Configuração incompleta gera um aviso (uma vez) e desliga o envio,
    sem parar o I7.
    """
    url = os.getenv("MOSAICO_ENVIO_URL", "").strip().rstrip("/")
    if not url:
        return EnviadorNulo()
    if (modo_publicacao or "").strip().lower() != "kafka":
        _avisar_uma_vez("[MOSAICOS] envio de mosaicos desligado: só faz sentido com PUBLICACAO_MODO=kafka")
        return EnviadorNulo()
    token = os.getenv("MOSAICO_TOKEN", "").strip()
    if not token:
        _avisar_uma_vez("[MOSAICOS] envio de mosaicos desligado: MOSAICO_TOKEN está vazio "
                        "(use o mesmo MOSAICO_TOKEN do backend/.env do A8)")
        return EnviadorNulo()
    if not url.lower().startswith(("http://", "https://")):
        _avisar_uma_vez(f"[MOSAICOS] envio de mosaicos desligado: MOSAICO_ENVIO_URL deve começar com "
                        f"http:// ou https:// (recebi '{url}')")
        return EnviadorNulo()
    source_id = os.getenv("SOURCE_ID", "cam-entrada")   # o mesmo padrão do script principal
    if not SOURCE_ID_COM_CNPJ.fullmatch(source_id.strip().lower()):
        _avisar_uma_vez(f"[MOSAICOS] envio de mosaicos desligado: SOURCE_ID '{source_id}' sem CNPJ "
                        f"(use <CNPJ>/cam-entrada); o A8 não mostra no relatório leituras sem CNPJ")
        return EnviadorNulo()
    largura_max = _env_inteiro("MOSAICO_ENVIO_LARGURA_MAX", LARGURA_MAX_PADRAO, 160, 7680)
    qualidade = _env_inteiro("MOSAICO_ENVIO_QUALIDADE", QUALIDADE_PADRAO, 1, 100)
    _avisar_uma_vez(f"[MOSAICOS] envio ao A8 ligado: {url}/api/mosaicos/<message_id> "
                    f"(largura máx. {largura_max} px, qualidade {qualidade})")
    return EnviadorMosaicos(url, token, largura_max, qualidade)
