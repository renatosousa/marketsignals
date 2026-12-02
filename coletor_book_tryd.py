"""Book de ofertas do WIN e do WDO pelo DDE do Tryd (topico `LVL2`), para quando o MT5 nao conecta.

Usa duas janelas do Tryd com a exportacao DDE ligada, por contrato:
  Profundidade (indice 3): `<ativo>.3.<linha>.<coluna>`, 60 niveis de preco por lado: 0 preco da compra, 1 preco da venda,
      2 "ordens compra / ordens venda", 3 quantidade da compra, 4 quantidade da venda, 5 distancia. E o book agregado,
      como o do MT5, mas com o numero de ordens por nivel.
  Ofertas (indice 0): `<ativo>.0.<linha>.<coluna>`, 200 ORDENS por lado, com a corretora de cada uma: 0 agente da compra,
      1 quantidade, 2 preco da compra, 3 preco da venda, 4 quantidade, 5 agente da venda. Dai sai o volume por corretora.

A leitura e por ASSINATURA (dde_assinatura.py): o Tryd avisa cada celula que muda e o espelho local fica sempre coerente.
Ler celula a celula levava 1 a 2 s por foto e o book saia cruzado (compra >= venda) varias vezes por minuto.

Grava (mesmas colunas do coletor_book.py, para o painel e o regime usarem sem mudar nada):
  snapshots            WIN$ / WDO$: bid, ask, mid, spread, last (ultimo negocio da fita do Tryd), volumes e imbalance do book,
                       microprice e a agressao do intervalo pela fita (tryd_fita)
  niveis               volume dos 5 melhores niveis de cada lado
  tryd_book_agentes    por nivel, as corretoras com mais volume (agente, quantidade, ordens da janela Ofertas)

Com o filtro de ordens grandes ligado na janela Ofertas, so a tabela de agentes muda (ficam so as ordens grandes); a
Profundidade continua completa. O coletor loga a menor ordem vista (`menor ordem`): com o filtro ligado ela sobe.

Uso: python coletor_book_tryd.py [SEGUNDOS] [--db dados/book.db] [--intervalo 1.0] [--niveis 5] [--ativos WINZ26,WDOF27]
"""
import argparse
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime

import banco
import fallback_rtd
from dde_assinatura import Assinatura
from relogio import local_br_ms

TOPICO = "LVL2"
ATIVOS = ("WINZ26", "WDOF27")        # contratos com as janelas abertas no Tryd (rolagem: ver coletor_tryd.ATIVOS)
NIVEIS_PROF, LINHAS_ORDENS = 60, 100  # linhas assinadas: profundidade (max 60) e ordens (max 200)
NIVEIS_COM_AGENTE, AGENTES_POR_NIVEL = 3, 3
PARADO_S = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS tryd_book_agentes (
    ts_ms INTEGER NOT NULL, sessao TEXT NOT NULL, ativo TEXT NOT NULL, lado TEXT NOT NULL, dist INTEGER NOT NULL,
    preco REAL, agente TEXT, qtd REAL, ordens INTEGER
);
CREATE INDEX IF NOT EXISTS ix_tryd_book_ag ON tryd_book_agentes (ativo, ts_ms);
"""


def simbolo_do(ativo):
    return "WIN$" if ativo.startswith("WIN") else "WDO$" if ativo.startswith("WDO") else ativo


def numero(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None


def itens_do(ativo):
    prof = [f"{ativo}.3.{i}.{c}" for i in range(NIVEIS_PROF) for c in range(5)]
    ordens = [f"{ativo}.0.{i}.{c}" for i in range(LINHAS_ORDENS) for c in range(6)]
    return prof + ordens


def profundidade(valor, ativo):
    """Espelho -> (compras, vendas): listas [(preco, qtd)] do melhor para o pior, sem niveis vazios. `valor(item)`."""
    compras, vendas = [], []
    for i in range(NIVEIS_PROF):
        pc, qc = numero(valor(f"{ativo}.3.{i}.0")), numero(valor(f"{ativo}.3.{i}.3"))
        pv, qv = numero(valor(f"{ativo}.3.{i}.1")), numero(valor(f"{ativo}.3.{i}.4"))
        if pc and qc and qc > 0:
            compras.append((pc, qc))
        if pv and qv and qv > 0:
            vendas.append((pv, qv))
    return compras, vendas


def ordens(valor, ativo):
    return [[valor(f"{ativo}.0.{i}.{c}") for c in range(6)] for i in range(LINHAS_ORDENS)]


def agregar(linhas, niveis):
    """Linhas da janela Ofertas [(ag_c, q_c, p_c, p_v, q_v, ag_v), ...] -> (compras, vendas): os `niveis` melhores niveis de
    cada lado {"preco", "qtd", "ordens", "agentes": {agente: qtd}, "min"} do melhor para o pior."""
    lados = []
    for i_ag, i_q, i_p in ((0, 1, 2), (5, 4, 3)):
        niv = OrderedDict()
        for l in linhas:
            p, q = numero(l[i_p]), numero(l[i_q])
            if not p or not q or q <= 0:
                continue
            n = niv.setdefault(p, {"preco": p, "qtd": 0.0, "ordens": 0, "agentes": {}, "min": q})
            n["qtd"] += q
            n["ordens"] += 1
            n["min"] = min(n["min"], q)
            ag = l[i_ag] if isinstance(l[i_ag], str) and l[i_ag] else "?"
            n["agentes"][ag] = n["agentes"].get(ag, 0.0) + q
        lados.append(list(niv.values()))
    return lados[0][:niveis], lados[1][:niveis]


def completos(niveis_lista, n):
    """Primeiros n niveis da janela Ofertas que NAO sao o ultimo lido (o ultimo pode ter mais ordens alem da linha assinada)."""
    return niveis_lista[:n] if len(niveis_lista) > n else niveis_lista[:-1]


def linhas_agentes(ts, sessao, ativo, compras, vendas):
    out = []
    for lado, niv in (("COMPRA", compras), ("VENDA", vendas)):
        for d, n in enumerate(niv[:NIVEIS_COM_AGENTE], 1):
            top = sorted(n["agentes"].items(), key=lambda kv: -kv[1])[:AGENTES_POR_NIVEL]
            for ag, q in top:
                out.append((ts, sessao, ativo, lado, d, n["preco"], ag, q, n["ordens"]))
    return out


def ultimo_negocio(db, ativo, dia):
    r = db.execute("SELECT preco FROM tryd_fita WHERE dia=? AND ativo=? ORDER BY num DESC LIMIT 1", (dia, ativo)).fetchone()
    return r[0] if r else None


class Contrato:
    """Estado de um contrato: agressao acumulada da fita e ultima foto gravada (nao regrava book igual)."""

    def __init__(self, ativo):
        self.ativo, self.simbolo = ativo, simbolo_do(ativo)
        self.ultimo_num, self.saldo, self.acc, self.anterior = None, 0.0, [0, 0.0, 0.0], None

    def passo(self, db, valor, sessao, niveis, dbf=None):
        """Le a fita e o espelho; grava se o book mudou. Devolve (gravou, menor_ordem)."""
        dbf = dbf or db  # onde esta a fita (tryd_fita); no teste com banco separado, o banco real so para leitura
        ts = local_br_ms()
        try:
            n, c, v, self.ultimo_num = fallback_rtd.fluxo_fita(dbf, self.ativo, ts // 86_400_000, self.ultimo_num)
            self.acc = [self.acc[0] + n, self.acc[1] + c, self.acc[2] + v]
        except sqlite3.OperationalError:
            pass
        bids, asks = profundidade(valor, self.ativo)
        if not bids or not asks or bids[0][0] >= asks[0][0]:
            return False, None  # sem book ainda, leilao ou espelho incompleto
        chave = tuple(bids[:10] + asks[:10])
        if chave == self.anterior:
            return False, None
        from coletor_book import metricas_livro  # mesma conta do MT5
        m = metricas_livro(bids, asks, min(3, niveis))
        oc, ov = agregar(ordens(valor, self.ativo), NIVEIS_COM_AGENTE + 1)
        oc, ov = completos(oc, NIVEIS_COM_AGENTE), completos(ov, NIVEIS_COM_AGENTE)
        if not oc or not ov or oc[0]["preco"] != bids[0][0] or ov[0]["preco"] != asks[0][0]:
            oc, ov = [], []  # janelas Ofertas e Profundidade chegam em instantes diferentes: sem agentes neste snapshot
        menor = min((n["min"] for lado in (oc, ov) for n in lado), default=None)
        delta = self.acc[1] - self.acc[2]
        saldo = self.saldo + delta
        ts = local_br_ms()
        try:
            ultimo = ultimo_negocio(dbf, self.ativo, ts // 86_400_000)
            db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (ts, sessao, self.simbolo, m["bid"], m["ask"], m["mid"], m["spread"], ultimo,
                        m["vol_bid_total"], m["vol_ask_total"], m["vol_bid_near"], m["vol_ask_near"],
                        m["imbalance_total"], m["imbalance_near"], m["imbalance_pond"], m["microprice"],
                        m["niveis_bid"], m["niveis_ask"], self.acc[0], self.acc[1], self.acc[2], delta, saldo))
            db.executemany("INSERT INTO niveis VALUES (?,?,?,?,?,?,?)",
                           [(ts, sessao, self.simbolo, lado, i, p, q)
                            for lado, lista in (("COMPRA", bids), ("VENDA", asks)) for i, (p, q) in enumerate(lista[:niveis], 1)])
            db.executemany("INSERT INTO tryd_book_agentes VALUES (?,?,?,?,?,?,?,?,?)",
                           linhas_agentes(ts, sessao, self.ativo, oc, ov))
            db.commit()
        except sqlite3.OperationalError as e:
            db.rollback()
            print(f"aviso: gravacao adiada ({e})", flush=True)
            return False, menor
        self.saldo, self.acc, self.anterior = saldo, [0, 0.0, 0.0], chave
        return True, menor


def conectar(ativos):
    ass = Assinatura(TOPICO)
    itens = [i for a in ativos for i in itens_do(a)]
    ok = ass.assinar(itens)
    print(f"assinados {ok} de {len(itens)} itens do book", flush=True)
    if ok < 0.9 * len(itens):
        ass.fechar()
        raise OSError("janelas Ofertas e Profundidade fechadas ou sem a exportacao DDE ligada no Tryd")
    return ass


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("grupo", nargs="?", default="BOOKTRYD", help="nome do grupo (o supervisor passa na frente dos segundos)")
    ap.add_argument("segundos", type=float, nargs="?", default=0.0, help="0 = ate parar")
    ap.add_argument("--db", default="dados/book.db")
    ap.add_argument("--intervalo", type=float, default=1.0)
    ap.add_argument("--niveis", type=int, default=5)
    ap.add_argument("--ativos", default=",".join(ATIVOS))
    ap.add_argument("--fita-db", default=None, help="banco com a tryd_fita, so leitura (padrao: o mesmo de --db)")
    args = ap.parse_args()

    from coletor_book import SCHEMA as SCHEMA_BOOK  # snapshots e niveis (banco de teste novo nao os tem)
    db = banco.abrir(args.db, SCHEMA_BOOK + SCHEMA)
    dbf = sqlite3.connect(f"file:{args.fita_db}?mode=ro", uri=True, timeout=30) if args.fita_db else None
    sessao = datetime.now().strftime("%Y%m%d_%H%M%S") + "_tryd"
    nomes = [a.strip() for a in args.ativos.split(",") if a.strip()]
    contratos = [Contrato(a) for a in nomes]
    fim = time.time() + args.segundos if args.segundos > 0 else float("inf")
    print(f"Book do Tryd ({', '.join(nomes)}) -> {args.db} (sessao {sessao})", flush=True)

    ass, gravadas, leituras, menor_visto = None, 0, 0, {}
    ult_log = ult_aviso = time.time()
    ult_atual, ult_mudanca = 0, time.time()
    while time.time() < fim:
        t0 = time.time()
        if ass is None or ass.caiu:
            if ass:
                ass.fechar()
            try:
                ass = conectar(nomes)
                ass.bombear(1.0)
            except OSError as e:
                ass = None
                if time.time() - ult_aviso > 60:
                    ult_aviso = time.time()
                    print(f"aviso: {e}", flush=True)
                time.sleep(5)
                continue
            ult_atual, ult_mudanca = ass.atualizacoes, time.time()
        ass.bombear(max(0.0, args.intervalo - (time.time() - t0)))
        if ass.atualizacoes != ult_atual:
            ult_atual, ult_mudanca = ass.atualizacoes, time.time()
        elif fallback_rtd.em_pregao() and time.time() - ult_mudanca > PARADO_S:
            print(f"sem atualizacao do Tryd ha {PARADO_S}s: reiniciando", flush=True)
            return
        for c in contratos:
            gravou, menor = c.passo(db, ass.valor, sessao, args.niveis, dbf)
            gravadas += gravou
            leituras += 1
            if menor is not None:
                menor_visto[c.ativo] = min(menor, menor_visto.get(c.ativo, menor))
        if time.time() - ult_log > 60:
            ult_log = time.time()
            print(f"[{datetime.now():%H:%M:%S}] gravadas {gravadas} de {leituras} leituras; "
                  f"atualizacoes do Tryd {ass.atualizacoes}; menor ordem vista {menor_visto}", flush=True)
    print(f"Snapshots do book do Tryd: {gravadas}", flush=True)
    if ass:
        ass.fechar()


if __name__ == "__main__":
    main()
