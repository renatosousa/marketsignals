"""Book de ofertas pelo DDE do Tryd (topico `LVL2`, janela Profundidade), para quando o MT5 nao conecta. Versao LEVE.

Profundidade (indice 3): `<ativo>.3.<linha>.<coluna>`, um nivel de preco por linha: 0 preco da compra, 1 preco da venda,
2 "ordens compra / ordens venda", 3 quantidade da compra, 4 quantidade da venda, 5 distancia.
Ofertas (indice 0): `<ativo>.0.<linha>.<coluna>`, uma ORDEM por linha e lado (200 linhas), da melhor para a pior: 0 corretora da
compra, 1 quantidade, 2 preco da compra, 3 preco da venda, 4 quantidade, 5 corretora da venda. 200 linhas cobrem 2 a 3 niveis.

CUIDADO COM A CARGA (2/12/2026): a primeira versao assinava 1.800 celulas (XTYP_ADVSTART, dde_assinatura.py) e o Tryd
congelava o book E A FITA em 1 a 5 min, sem voltar ate ser reiniciado. A fita perdida nao se recupera. Por isso aqui:
  - so pedidos avulsos (XTYP_REQUEST): NIVEIS_PROF niveis x 4 colunas por segundo, e as Ofertas a cada OFERTAS_S, em blocos
    de BLOCO linhas ate fechar NIVEIS_OFERTAS niveis de cada lado;
  - a fita e o vigia: sem negocio novo do contrato em tryd_fita ha FITA_PARADA_S, o coletor nao toca no DDE.
O primeiro pedido de cada celula depois de conectar volta vazio; o valor vem a partir do segundo.

Grava (colunas do coletor_book.py, sessao '*_tryd'):
  snapshots   WIN$ / WDO$: bid, ask, mid, spread, last (fita), volumes, imbalance, microprice e a agressao do intervalo pela
              fita. Os volumes "total" somam so os niveis lidos: nao comparar com os do MT5.
  niveis      volume dos melhores niveis de cada lado
  tryd_ofertas  por nivel e corretora: quantidade, numero de ordens e maior ordem. So entra nivel completo e cuja soma bate com a
              Profundidade lida logo depois (TOLERANCIA). Por isso a janela Ofertas tem de ficar SEM filtro de ordens grandes: com
              filtro a soma nunca bate. Para ver so as grandes, filtre pela coluna `maior`.
              (tryd_book_agentes e da primeira versao, so a manha de 2/12/2026.)

Uso: python coletor_book_tryd.py [GRUPO] [SEGUNDOS] [--db dados/book.db] [--intervalo 1.0] [--niveis 5] [--ativos WDOF27]
"""
import argparse
import sqlite3
import time
from datetime import datetime

import banco
import fallback_rtd
from dde_tryd import Dde, valor
from relogio import local_br_ms

TOPICO = "LVL2"
ATIVOS = ("WDOF27",)     # contratos com a Profundidade exportando (rolagem: ver coletor_tryd.ATIVOS)
NIVEIS_PROF = 10         # 60 disponiveis; cada nivel custa 4 pedidos DDE
COLUNAS = (0, 1, 3, 4)
TENTATIVAS = 2
FITA_PARADA_S = 30
OFERTAS_S, BLOCO, LINHAS_MAX, NIVEIS_OFERTAS = 5, 50, 200, 2
TOLERANCIA = 0.05        # diferenca aceita entre a soma das ordens e a quantidade do nivel na Profundidade
VAZIOS_MAX = 5           # leituras vazias seguidas antes de reabrir a conversa

SCHEMA = """
CREATE TABLE IF NOT EXISTS tryd_ofertas (
    ts_ms INTEGER NOT NULL, ativo TEXT NOT NULL, lado TEXT NOT NULL, dist INTEGER NOT NULL, preco REAL NOT NULL,
    corretora TEXT NOT NULL, qtd REAL NOT NULL, ordens INTEGER NOT NULL, maior REAL NOT NULL,
    PRIMARY KEY (ativo, ts_ms, lado, dist, corretora)
) WITHOUT ROWID;
"""


def simbolo_do(ativo):
    return "WIN$" if ativo.startswith("WIN") else "WDO$" if ativo.startswith("WDO") else ativo


def numero(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None


def ler_prof(ler, ativo, niveis=NIVEIS_PROF):
    """Celulas da Profundidade {item: valor}; None se o topo mudou durante a leitura (foto incoerente) em TENTATIVAS."""
    topo = [f"{ativo}.3.0.{c}" for c in (0, 1)]
    for _ in range(TENTATIVAS):
        d = {i: valor(ler(i)) for i in (f"{ativo}.3.{n}.{c}" for n in range(niveis) for c in COLUNAS)}
        if [valor(ler(i)) for i in topo] == [d[i] for i in topo]:
            return d
    return None


def profundidade(d, ativo, niveis=NIVEIS_PROF):
    """Celulas lidas -> (compras, vendas): listas [(preco, qtd)] do melhor para o pior, sem niveis vazios."""
    compras, vendas = [], []
    for i in range(niveis):
        pc, pv, qc, qv = (numero(d.get(f"{ativo}.3.{i}.{c}")) for c in COLUNAS)
        if pc and qc and qc > 0:
            compras.append((pc, qc))
        if pv and qv and qv > 0:
            vendas.append((pv, qv))
    return compras, vendas


def agregar(linhas, i_corretora, i_qtd, i_preco):
    """Ordens de um lado -> [(preco, {corretora: [qtd, ordens, maior]})] so dos niveis COMPLETOS: o ultimo preco lido fica de fora,
    porque pode continuar depois da ultima linha."""
    niv = {}
    for l in linhas:
        p, q = numero(l[i_preco]), numero(l[i_qtd])
        if not p or not q or q <= 0:
            break
        a = niv.setdefault(p, {}).setdefault(str(l[i_corretora] or "?"), [0.0, 0, 0.0])
        a[0], a[1], a[2] = a[0] + q, a[1] + 1, max(a[2], q)
    return list(niv.items())[:-1]


def ler_ofertas(ler, ativo):
    """(compras, vendas) por nivel completo, lendo so os blocos de linhas necessarios para NIVEIS_OFERTAS niveis por lado."""
    linhas, compras, vendas = [], [], []
    while len(linhas) < LINHAS_MAX:
        n = len(linhas)
        linhas += [[valor(ler(f"{ativo}.0.{i}.{c}")) for c in range(6)] for i in range(n, n + BLOCO)]
        compras, vendas = agregar(linhas, 0, 1, 2), agregar(linhas, 5, 4, 3)
        if min(len(compras), len(vendas)) >= NIVEIS_OFERTAS or not numero(linhas[-1][2]) or not numero(linhas[-1][3]):
            break
    return compras[:NIVEIS_OFERTAS], vendas[:NIVEIS_OFERTAS]


def confere(niveis, prof):
    """Niveis das Ofertas que batem com a Profundidade [(preco, qtd)]: [(dist, preco, corretoras)]."""
    out = []
    for d, ((p, corr), (pp, qp)) in enumerate(zip(niveis, prof), 1):
        if p == pp and abs(sum(a[0] for a in corr.values()) - qp) <= TOLERANCIA * qp:
            out.append((d, p, corr))
    return out


def passo_ofertas(db, ler, ativo):
    """Le e grava as ofertas por corretora; devolve quantos niveis (dos 2 lados) entraram."""
    compras, vendas = ler_ofertas(ler, ativo)
    ts = int(local_br_ms())
    d = ler_prof(ler, ativo, NIVEIS_OFERTAS + 1)
    if d is None:
        return 0
    bids, asks = profundidade(d, ativo, NIVEIS_OFERTAS + 1)
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return 0
    lados = [("COMPRA", confere(compras, bids)), ("VENDA", confere(vendas, asks))]
    linhas = [(ts, ativo, lado, dist, p, corr, *a) for lado, niv in lados for dist, p, cs in niv for corr, a in cs.items()]
    if not linhas:
        return 0
    try:
        db.executemany("INSERT OR REPLACE INTO tryd_ofertas VALUES (?,?,?,?,?,?,?,?,?)", linhas)
        db.commit()
    except sqlite3.OperationalError as e:
        db.rollback()
        print(f"aviso: gravacao das ofertas adiada ({e})", flush=True)
        return 0
    return sum(len(niv) for _, niv in lados)


def ultimo_negocio(db, ativo, dia):
    """(preco, ts da captura) do ultimo negocio da fita no dia; (None, 0) se nao ha."""
    r = db.execute("SELECT preco, ts_ms FROM tryd_fita WHERE dia=? AND ativo=? ORDER BY num DESC LIMIT 1", (dia, ativo)).fetchone()
    return r if r else (None, 0)


class Contrato:
    """Estado de um contrato: agressao acumulada da fita e ultima foto gravada (nao regrava book igual)."""

    def __init__(self, ativo):
        self.ativo, self.simbolo = ativo, simbolo_do(ativo)
        self.ultimo_num, self.saldo, self.acc, self.anterior = None, 0.0, [0, 0.0, 0.0], None

    def passo(self, db, ler, sessao, niveis, dbf=None):
        """Uma leitura: "fita" (fita parada, nao tocou no DDE), "sem book", "incoerente", "igual", "banco" ou "gravou"."""
        dbf = dbf or db  # onde esta a fita (tryd_fita); no teste com banco separado, o banco real so para leitura
        ts = int(local_br_ms())
        dia = ts // 86_400_000
        try:
            ultimo, ts_fita = ultimo_negocio(dbf, self.ativo, dia)
            if ts - ts_fita > FITA_PARADA_S * 1000:
                self.ultimo_num, self.acc = None, [0, 0.0, 0.0]  # ao voltar, a agressao recomeca do ponto atual
                return "fita"
            n, c, v, self.ultimo_num = fallback_rtd.fluxo_fita(dbf, self.ativo, dia, self.ultimo_num)
            self.acc = [self.acc[0] + n, self.acc[1] + c, self.acc[2] + v]
        except sqlite3.OperationalError:
            return "banco"
        d = ler_prof(ler, self.ativo)
        if d is None:
            return "incoerente"
        bids, asks = profundidade(d, self.ativo)
        if not bids or not asks:
            return "sem book"
        if bids[0][0] >= asks[0][0]:
            return "incoerente"  # leilao ou foto no meio de um redesenho
        chave = tuple(bids), tuple(asks)
        if chave == self.anterior:
            return "igual"
        from coletor_book import metricas_livro  # mesma conta do MT5
        m = metricas_livro(bids, asks, min(3, niveis))
        delta = self.acc[1] - self.acc[2]
        saldo = self.saldo + delta
        try:
            db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (ts, sessao, self.simbolo, m["bid"], m["ask"], m["mid"], m["spread"], ultimo,
                        m["vol_bid_total"], m["vol_ask_total"], m["vol_bid_near"], m["vol_ask_near"],
                        m["imbalance_total"], m["imbalance_near"], m["imbalance_pond"], m["microprice"],
                        m["niveis_bid"], m["niveis_ask"], self.acc[0], self.acc[1], self.acc[2], delta, saldo))
            db.executemany("INSERT INTO niveis VALUES (?,?,?,?,?,?,?)",
                           [(ts, sessao, self.simbolo, lado, i, p, q)
                            for lado, lista in (("COMPRA", bids), ("VENDA", asks)) for i, (p, q) in enumerate(lista[:niveis], 1)])
            db.commit()
        except sqlite3.OperationalError as e:
            db.rollback()
            print(f"aviso: gravacao adiada ({e})", flush=True)
            return "banco"
        self.saldo, self.acc, self.anterior = saldo, [0, 0.0, 0.0], chave
        return "gravou"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("grupo", nargs="?", default="BOOKTRYD", help="nome do grupo (o supervisor passa na frente dos segundos)")
    ap.add_argument("segundos", type=float, nargs="?", default=0.0, help="0 = ate parar")
    ap.add_argument("--db", default="dados/book.db")
    ap.add_argument("--intervalo", type=float, default=1.0)
    ap.add_argument("--niveis", type=int, default=5, help="niveis gravados na tabela niveis")
    ap.add_argument("--ativos", default=",".join(ATIVOS))
    ap.add_argument("--fita-db", default=None, help="banco com a tryd_fita, so leitura (padrao: o mesmo de --db)")
    args = ap.parse_args()

    from coletor_book import SCHEMA as SCHEMA_BOOK  # snapshots e niveis (banco de teste novo nao os tem)
    db = banco.abrir(args.db, SCHEMA_BOOK + SCHEMA)
    dbf = sqlite3.connect(f"file:{args.fita_db}?mode=ro", uri=True, timeout=30) if args.fita_db else None
    sessao = datetime.now().strftime("%Y%m%d_%H%M%S") + "_tryd"
    contratos = [Contrato(a.strip()) for a in args.ativos.split(",") if a.strip()]
    fim = time.time() + args.segundos if args.segundos > 0 else float("inf")
    print(f"Book do Tryd ({args.ativos}), {NIVEIS_PROF} niveis -> {args.db} (sessao {sessao})", flush=True)

    dde, conta, vazios, ms_max, ult_log = None, {}, 0, 0.0, time.time()
    prox_ofertas, fotos, niveis_of = 0.0, 0, 0
    try:
        while time.time() < fim:
            t0 = time.time()
            try:
                if dde is None:
                    dde = Dde(topico=TOPICO, timeout_ms=1000)
                for c in contratos:
                    t = time.time()
                    r = c.passo(db, dde.ler, sessao, args.niveis, dbf)
                    conta[r] = conta.get(r, 0) + 1
                    ms_max = max(ms_max, (time.time() - t) * 1000)
                    vazios = vazios + 1 if r == "sem book" else 0
                    if t0 >= prox_ofertas and r in ("gravou", "igual"):
                        fotos += 1
                        niveis_of += passo_ofertas(db, dde.ler, c.ativo)
                if t0 >= prox_ofertas:
                    prox_ofertas = t0 + OFERTAS_S
                if vazios >= VAZIOS_MAX * len(contratos):  # conversa morta ou janela sem exportar: reabre sem insistir
                    print("aviso: Profundidade vazia (janela fechada ou sem exportacao DDE?)", flush=True)
                    dde.fechar()
                    dde, vazios = None, 0
                    time.sleep(30)
            except OSError as e:
                print(f"aviso: {e}", flush=True)
                dde = None
                time.sleep(30)
            if time.time() - ult_log > 60:
                print(f"[{datetime.now():%H:%M:%S}] {conta}; volta mais lenta {ms_max:.0f} ms; ofertas: "
                      f"{niveis_of} de {fotos * 2 * NIVEIS_OFERTAS} niveis", flush=True)
                conta, ms_max, ult_log, fotos, niveis_of = {}, 0.0, time.time(), 0, 0
            time.sleep(max(0.0, args.intervalo - (time.time() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        if dde is not None:
            dde.fechar()
        db.close()
    print(f"fim: {conta}; volta mais lenta {ms_max:.0f} ms", flush=True)


if __name__ == "__main__":
    main()
