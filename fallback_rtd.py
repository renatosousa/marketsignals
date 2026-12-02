"""Cotacoes pelo RTD do Profit quando o MT5 nao conecta (1/12/2026: Genial recusou a conta, "Invalid account").

Grava nas MESMAS tabelas do MT5, para o painel, o regime e o cockpit seguirem funcionando:
  macro_cotacoes  (coletor_macro.py)  bid, ask, last, mid de cambio, juros, exterior e acoes
  snapshots       (coletor_book.py)   so preco: bid, ask, mid, spread, last. Sem livro de ofertas, sem agressao
                                      (vol_*, imbalance_*, n_trades, delta e saldo_acum ficam NULL)

Diferencas em relacao ao MT5, que o consumidor precisa conhecer:
  - `last` do RTD e o ultimo negocio; bid/ask sao a melhor oferta (OCP/OVD). Fora do pregao o RTD devolve 0.
  - ts_ms vem do relogio do PC (Brasilia como epoch "UTC"), nao do tick: o RTD nao traz hora em ms.
  - Sem livro (profundidade): imbalance, paredes e eventos de livro nao existem nessas sessoes.
  - Simbolos B3: WIN$ -> WINFUT, WDO$ -> WDOFUT (o RTD ja aponta para o vencimento vigente: WDOF27 em dez/2026),
    IND$ -> WINFUT, DI1Fxx e DAPxxx -> <codigo>_F_0, acoes e ETFs -> <codigo>_B_0. BIT$ e IB:VIX nao tem fonte aqui.

Uso por dentro dos coletores: `reserva_disponivel()` diz se o Tryd esta aberto; `rodar_macro` e `rodar_snapshots`
rodam o laco e devolvem quando o MT5 voltar (o supervisor reinicia o coletor e ele conecta no MT5 de novo).
"""
import os
import sqlite3
import subprocess
import time
from datetime import datetime

import comtypes
import comtypes.client

import coletor_profit_rtd as cp
from relogio import local_br_ms

TOPICO_BASE = 8_000_000  # faixa propria: o servidor RTD e compartilhado e outros coletores numeram a partir de 1_000_000
JANELA_TOPICOS = 100_000  # cada processo usa a sua janela (pelo PID): o id do topico e global no servidor
TAXAS = ("DI1", "DAP")
SPREAD_MAX = 0.02
RETORNO_MT5_S = 60       # de quanto em quanto tempo o laco pergunta se o MT5 voltou
PARADO_S = 120           # sem nenhuma cotacao nova por tanto tempo em pregao: o RTD travou, sai para o supervisor reiniciar


def codigo_rtd(simbolo):
    """Simbolo do MT5 -> codigo do RTD do Profit; None se nao ha fonte."""
    if simbolo in ("WIN$", "IND$"):
        return "WINFUT_F_0"
    if simbolo == "WDO$":
        return "WDOFUT_F_0"
    if simbolo.startswith(TAXAS):
        return f"{simbolo}_F_0"
    if simbolo.startswith(("BIT", "IB:")) or "$" in simbolo:
        return None
    return f"{simbolo}_B_0"


def num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x else 0.0


def hoje():
    return datetime.now().strftime("%d/%m/%Y")


def cotacao(valores, codigo, dia=None):
    """(bid, ask, last, hora) a partir do dicionario do cliente RTD; None se o ativo nao negociou ainda.
    Com `dia` ("dd/mm/aaaa"), so vale se a data da cotacao for essa: antes da abertura o RTD devolve o ultimo
    negocio e o livro de ontem (acoes ate as 10:00), e eles nao podem entrar como se fossem de hoje."""
    if dia is not None and valores.get((codigo, "DAT")) != dia:
        return None
    bid, ask = num(valores.get((codigo, "OCP"))), num(valores.get((codigo, "OVD")))
    last = num(valores.get((codigo, "ULT")))
    if last <= 0 and bid <= 0 and ask <= 0:
        return None
    return bid, ask, last, valores.get((codigo, "HOR"))


def mid_de(simbolo, bid, ask, last):
    """Mesma regra do coletor_macro: oferta aberta demais (precos) nao e preco, usa o ultimo negocio."""
    mid = (bid + ask) / 2 if bid > 0 and ask > 0 else None
    if mid is None or (not simbolo.startswith(TAXAS) and ask - bid > SPREAD_MAX * mid):
        mid = last or None
    return mid


def em_pregao(agora=None):
    """Seg-sex, 09:10-17:50 (hora do PC = Brasilia): fora disso o ativo pode ficar sem negocio sem estar travado."""
    agora = agora or datetime.now()
    return agora.weekday() < 5 and (9, 10) <= (agora.hour, agora.minute) < (17, 50)


def travado(ultima_novidade, agora_s, pregao):
    """True se o laco passou PARADO_S sem gravar nada em pregao. 1/12/2026: o RTD congelou as 09:38 e o laco ficou
    vivo por seis horas sem gravar, sem ninguem saber."""
    return pregao and agora_s - ultima_novidade > PARADO_S


def lado_da_fita(agressor):
    return {"Comprador": "C", "Vendedor": "V"}.get(agressor)


def fluxo_fita(db, ativo, dia, ultimo_num):
    """Agressao do intervalo pela fita do Tryd (tryd_fita, gravada pelo coletor_tryd): (n, comprado, vendido, ultimo_num).
    Na primeira chamada (ultimo_num None) so marca o ponto de partida. RLP e leilao nao tem lado."""
    if ultimo_num is None:
        r = db.execute("SELECT MAX(num) FROM tryd_fita WHERE dia=? AND ativo=?", (dia, ativo)).fetchone()
        return 0, 0.0, 0.0, (r[0] if r and r[0] is not None else 0)
    n, comp, vend = 0, 0.0, 0.0
    for num, qtd, agressor in db.execute(
            "SELECT num, qtd, agressor FROM tryd_fita WHERE dia=? AND ativo=? AND num>? ORDER BY num",
            (dia, ativo, ultimo_num)):
        ultimo_num = max(ultimo_num, num)
        n += 1
        lado = lado_da_fita(agressor)
        if lado == "C":
            comp += qtd or 0
        elif lado == "V":
            vend += qtd or 0
    return n, comp, vend, ultimo_num


def reserva_disponivel():
    """O servidor RTD (RTDTrading.RTDServer) e o tryd.exe, nao o profitchart.exe. Com o Tryd fechado nao conecta: o COM o abriria."""
    r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq tryd.exe", "/NH"], capture_output=True, text=True)
    return "tryd.exe" in r.stdout.lower()


class Leitor:
    """Le o RTD do Profit conectando e desconectando cada topico a cada leitura: o valor inicial do ConnectData e o
    atual. Nao usa RefreshData, que e do servidor inteiro: com varios clientes (este, opcoes_rtd) cada um que chama
    consome as atualizacoes dos outros e os valores ficam parados (1/12/2026, 09:32). 20 topicos levam ~25 ms.

    ATENCAO: o servidor RTD so atende UM processo. O ServerStart de um novo processo invalida os anteriores, que passam
    a receber "Comando Invalido" em tudo (1/12/2026: macro, WIN e BOVA11 gravavam uma linha e paravam). Por isso so o
    coletor de macro le o RTD, e grava tambem os snapshots do WIN$ e do BOVA11 (`rodar_macro(..., book=...)`)."""

    CAMPOS = ("ULT", "OCP", "OVD", "HOR", "DAT")

    def __init__(self):
        comtypes.CoInitialize()
        self.rtd = cp.Rtd([], [])
        # janela de ids de topico propria por PID, reaproveitada em ciclo (o id e global no servidor)
        self.base = TOPICO_BASE + (os.getpid() % 2000) * JANELA_TOPICOS
        self.usados = 0

    def ler(self, codigos):
        valores, srv = {}, self.rtd.srv
        for c in codigos:
            for campo in self.CAMPOS:
                tid, self.usados = self.base + self.usados % JANELA_TOPICOS, self.usados + 1
                try:
                    valores[(c, campo)] = srv.ConnectData(tid, [c, campo], True)[1]
                finally:
                    try:
                        srv.DisconnectData(tid)
                    except Exception:
                        pass
        return valores


def _mt5_voltou(mt5, terminal_mt5):
    try:
        if terminal_mt5.iniciar(mt5):
            mt5.shutdown()
            return True
    except SystemExit:
        pass
    return False


class Snapshots:
    """Estado de um simbolo do livro (WIN$, BOVA11) no fallback: so preco, mais a agressao da fita do Tryd quando ha
    `ativo_fita` (n_trades, vol_compra_agr, vol_venda_agr, delta, saldo_acum). Sem livro de ofertas."""

    def __init__(self, simbolo, ativo_fita=None):
        self.simbolo, self.ativo_fita = simbolo, ativo_fita
        self.codigo = codigo_rtd(simbolo)
        self.anterior, self.saldo, self.ultimo_num, self.acc = None, 0.0, None, [0, 0.0, 0.0]

    def passo(self, db, sessao, q):
        """Le a fita e grava uma linha se o preco mudou. Devolve True se gravou."""
        if self.ativo_fita:
            try:
                n, c, v, self.ultimo_num = fluxo_fita(db, self.ativo_fita, local_br_ms() // 86_400_000, self.ultimo_num)
                self.acc = [self.acc[0] + n, self.acc[1] + c, self.acc[2] + v]
            except sqlite3.OperationalError:
                pass  # banco ocupado: a fita fica para a proxima volta (ultimo_num nao avancou)
        if q is None or q[:3] == self.anterior:
            return False
        bid, ask, last, _ = q
        mid = mid_de(self.simbolo, bid, ask, last)
        spread = ask - bid if bid > 0 and ask > 0 else None
        if self.ativo_fita:
            delta = self.acc[1] - self.acc[2]
            fluxo = (self.acc[0], self.acc[1], self.acc[2], delta, self.saldo + delta)
        else:
            fluxo = (None,) * 5
        linha = (local_br_ms(), sessao, self.simbolo, bid or None, ask or None, mid, spread, last or None) \
            + (None,) * 10 + fluxo
        try:
            db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", linha)
            db.commit()
        except sqlite3.OperationalError as e:
            db.rollback()
            print(f"aviso: gravacao adiada ({e})", flush=True)
            return False
        if self.ativo_fita:
            self.saldo, self.acc = fluxo[4], [0, 0.0, 0.0]
        self.anterior = q[:3]
        return True


_CEDE = {}  # simbolo -> (quando checou, resultado): a consulta roda no maximo a cada 3 s


def book_do_tryd_ativo(db, simbolo, janela_s=5):
    """True se o coletor_book_tryd.py gravou snapshots deste simbolo nos ultimos `janela_s` s (sessao '*_tryd'): ele traz
    book de 60 niveis e agressao, e o fallback so de preco nao deve misturar linhas no mesmo simbolo."""
    agora = time.time()
    ant = _CEDE.get(simbolo)
    if ant and agora - ant[0] < 3:
        return ant[1]
    try:
        r = db.execute("SELECT 1 FROM snapshots WHERE symbol=? AND ts_ms>? AND sessao LIKE '%\\_tryd' ESCAPE '\\' LIMIT 1",
                       (simbolo, local_br_ms() - janela_s * 1000)).fetchone()
        res = r is not None
    except sqlite3.OperationalError:
        res = ant[1] if ant else False
    _CEDE[simbolo] = (agora, res)
    return res


def rodar_macro(db, sessao, simbolos_por_grupo, mt5, terminal_mt5, intervalo=1.0, segundos=0.0, book=None):
    """Laco unico do fallback: macro_cotacoes e, com `book` ({simbolo: ativo_da_fita ou None}), os snapshots desses
    simbolos. Devolve quando o tempo acaba, o RTD trava ou o MT5 volta."""
    grupo_de = {s: g for g, lista in simbolos_por_grupo.items() for s in lista if codigo_rtd(s)}
    codigos = {s: codigo_rtd(s) for s in grupo_de}
    livros = [Snapshots(s, fita) for s, fita in (book or {}).items() if codigo_rtd(s)]
    print(f"MT5 indisponivel: macro pelo RTD do Profit ({len(grupo_de)} ativos); snapshots de "
          + (", ".join(f"{b.simbolo}" + (f" (agressao pela fita {b.ativo_fita})" if b.ativo_fita else "") for b in livros)
             or "nenhum"), flush=True)
    leitor = Leitor()
    lista = sorted(set(codigos.values()) | {b.codigo for b in livros})
    anterior, gravadas = {}, 0
    fim = time.time() + segundos if segundos > 0 else float("inf")
    ultima_novidade = time.time()
    proxima_checagem = ultima_novidade + RETORNO_MT5_S
    while time.time() < fim:
        t0 = time.time()
        valores = leitor.ler(lista)
        agora, linhas = local_br_ms(), []
        for s, c in codigos.items():
            q = cotacao(valores, c, hoje())
            if q is None or anterior.get(s) == q[:3]:
                continue
            anterior[s] = q[:3]
            bid, ask, last, _ = q
            linhas.append((agora, sessao, s, grupo_de[s], bid, ask, last, mid_de(s, bid, ask, last)))
        if linhas:
            try:
                db.executemany("INSERT INTO macro_cotacoes VALUES (?,?,?,?,?,?,?,?)", linhas)
                db.commit()
                gravadas += len(linhas)
                ultima_novidade = time.time()
            except sqlite3.OperationalError as e:
                db.rollback()
                print(f"aviso: gravacao adiada ({e})", flush=True)
        for b in livros:
            if book_do_tryd_ativo(db, b.simbolo):
                b.ultimo_num, b.acc = None, [0, 0.0, 0.0]  # ao voltar, a fita recomeca do ponto atual
                continue
            if b.passo(db, sessao, cotacao(valores, b.codigo, hoje())):
                gravadas += 1
                ultima_novidade = time.time()
        if travado(ultima_novidade, time.time(), em_pregao()):
            print(f"RTD sem cotacao nova ha {PARADO_S}s: reiniciando o coletor", flush=True)
            return gravadas
        if time.time() >= proxima_checagem:
            proxima_checagem = time.time() + RETORNO_MT5_S
            if _mt5_voltou(mt5, terminal_mt5):
                print("MT5 voltou: reiniciando o coletor para usar o MT5", flush=True)
                return gravadas
        time.sleep(max(0.0, intervalo - (time.time() - t0)))
    return gravadas  # sem ServerTerminate: o servidor RTD e compartilhado com os outros coletores


def aguardar_mt5(mt5, terminal_mt5, segundos=0.0):
    """Coletores de livro no fallback: nao tocam no RTD (so o de macro le, ver Leitor). Esperam o MT5 voltar."""
    print("MT5 indisponivel: o preco deste simbolo vem do coletor de macro pelo RTD; aguardando o MT5", flush=True)
    fim = time.time() + segundos if segundos > 0 else float("inf")
    while time.time() < fim:
        time.sleep(RETORNO_MT5_S)
        if _mt5_voltou(mt5, terminal_mt5):
            print("MT5 voltou: reiniciando o coletor para usar o MT5", flush=True)
            return
