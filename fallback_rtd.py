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

Uso por dentro dos coletores: `reserva_disponivel()` diz se o Profit esta aberto; `rodar_macro` e `rodar_snapshots`
rodam o laco e devolvem quando o MT5 voltar (o supervisor reinicia o coletor e ele conecta no MT5 de novo).
"""
import sqlite3
import time
from datetime import datetime

import comtypes
import comtypes.client

import coletor_profit_rtd as cp
from relogio import local_br_ms

TOPICO_BASE = 8_000_000  # faixa propria: o servidor RTD e compartilhado e outros coletores numeram a partir de 1_000_000
TAXAS = ("DI1", "DAP")
SPREAD_MAX = 0.02
RETORNO_MT5_S = 60       # de quanto em quanto tempo o laco pergunta se o MT5 voltou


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


def reserva_disponivel():
    return cp.profit_aberto()


class Leitor:
    """Le o RTD do Profit conectando e desconectando cada topico a cada leitura: o valor inicial do ConnectData e o
    atual. Nao usa RefreshData, que e do servidor inteiro: com varios clientes (este, opcoes_rtd) cada um que chama
    consome as atualizacoes dos outros e os valores ficam parados (1/12/2026, 09:32). 20 topicos levam ~25 ms."""

    CAMPOS = ("ULT", "OCP", "OVD", "HOR", "DAT")

    def __init__(self):
        comtypes.CoInitialize()
        self.rtd = cp.Rtd([], [])
        self.proximo = TOPICO_BASE

    def ler(self, codigos):
        valores, srv = {}, self.rtd.srv
        for c in codigos:
            for campo in self.CAMPOS:
                tid, self.proximo = self.proximo, self.proximo + 1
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


def rodar_macro(db, sessao, simbolos_por_grupo, mt5, terminal_mt5, intervalo=1.0, segundos=0.0):
    """Laco de macro_cotacoes pelo RTD. Devolve quando o tempo acaba ou o MT5 volta."""
    grupo_de = {s: g for g, lista in simbolos_por_grupo.items() for s in lista if codigo_rtd(s)}
    codigos = {s: codigo_rtd(s) for s in grupo_de}
    print(f"MT5 indisponivel: macro pelo RTD do Profit ({len(grupo_de)} ativos)", flush=True)
    leitor, lista = Leitor(), sorted(set(codigos.values()))
    anterior, gravadas = {}, 0
    fim = time.time() + segundos if segundos > 0 else float("inf")
    proxima_checagem = time.time() + RETORNO_MT5_S
    try:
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
                except sqlite3.OperationalError as e:
                    db.rollback()
                    print(f"aviso: gravacao adiada ({e})", flush=True)
            if time.time() >= proxima_checagem:
                proxima_checagem = time.time() + RETORNO_MT5_S
                if _mt5_voltou(mt5, terminal_mt5):
                    print("MT5 voltou: reiniciando o coletor para usar o MT5", flush=True)
                    return gravadas
            time.sleep(max(0.0, intervalo - (time.time() - t0)))
    finally:
        pass  # sem ServerTerminate: o servidor RTD e compartilhado com os outros coletores
    return gravadas


def rodar_snapshots(db, sessao, simbolo, mt5, terminal_mt5, intervalo=1.0, segundos=0.0):
    """Laco de snapshots (so preco) pelo RTD. Devolve quando o tempo acaba ou o MT5 volta."""
    codigo = codigo_rtd(simbolo)
    if codigo is None:
        raise SystemExit(f"sem fonte RTD para {simbolo}")
    print(f"MT5 indisponivel: {simbolo} pelo RTD do Profit (so preco, sem livro nem agressao)", flush=True)
    leitor = Leitor()
    anterior, gravadas = None, 0
    fim = time.time() + segundos if segundos > 0 else float("inf")
    proxima_checagem = time.time() + RETORNO_MT5_S
    try:
        while time.time() < fim:
            t0 = time.time()
            q = cotacao(leitor.ler([codigo]), codigo, hoje())
            if q is not None and q[:3] != anterior:
                anterior = q[:3]
                bid, ask, last, _ = q
                mid = mid_de(simbolo, bid, ask, last)
                spread = ask - bid if bid > 0 and ask > 0 else None
                linha = (local_br_ms(), sessao, simbolo, bid or None, ask or None, mid, spread, last or None) + (None,) * 15
                try:
                    db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               linha)
                    db.commit()
                    gravadas += 1
                except sqlite3.OperationalError as e:
                    db.rollback()
                    print(f"aviso: gravacao adiada ({e})", flush=True)
            if time.time() >= proxima_checagem:
                proxima_checagem = time.time() + RETORNO_MT5_S
                if _mt5_voltou(mt5, terminal_mt5):
                    print("MT5 voltou: reiniciando o coletor para usar o MT5", flush=True)
                    return gravadas
            time.sleep(max(0.0, intervalo - (time.time() - t0)))
    finally:
        pass  # sem ServerTerminate: o servidor RTD e compartilhado com os outros coletores
    return gravadas
