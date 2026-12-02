import sqlite3

import coletor_book_tryd as c
from coletor_book import SCHEMA

BOOK = [("100,0", "100,5", "10", "4"), ("99,5", "101,0", "0", "6"), ("99,0", "101,5", "7", "0")]


def celulas(niveis):
    return {f"WDOF27.3.{i}.{col}": v for i, n in enumerate(niveis) for col, v in zip(c.COLUNAS, n)}


def ler_de(niveis):
    d = celulas(niveis)
    return lambda item: d.get(item, "")


def banco_teste(ts_fita):
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    db.execute("CREATE TABLE tryd_fita (dia INTEGER, ativo TEXT, num INTEGER, ts_ms INTEGER, qtd REAL, preco REAL, agressor TEXT)")
    negocio(db, ts_fita, 1, 5, "Comprador")
    return db


def negocio(db, ts, num, qtd, agressor):
    db.execute("INSERT INTO tryd_fita VALUES (?,'WDOF27',?,?,?,100.5,?)", (ts // 86_400_000, num, ts, qtd, agressor))


def test_profundidade_ignora_nivel_vazio():
    d = c.ler_prof(ler_de(BOOK), "WDOF27")
    assert c.profundidade(d, "WDOF27") == ([(100.0, 10.0), (99.0, 7.0)], [(100.5, 4.0), (101.0, 6.0)])


def test_topo_que_muda_durante_a_leitura():
    n = [0]

    def ler(item):
        n[0] += 1
        return str(n[0])
    assert c.ler_prof(ler, "WDOF27", 2) is None
    assert n[0] == c.TENTATIVAS * (2 * len(c.COLUNAS) + 2)      # numero de pedidos DDE limitado


def test_fita_parada_nao_toca_no_dde():
    pedidos = []
    k = c.Contrato("WDOF27")
    db = banco_teste(int(c.local_br_ms()) - 60_000)
    assert k.passo(db, lambda i: pedidos.append(i), "s", 3) == "fita" and not pedidos


def test_passo_grava_e_nao_repete():
    agora = int(c.local_br_ms())
    db, k = banco_teste(agora), c.Contrato("WDOF27")
    assert k.passo(db, ler_de(BOOK), "s_tryd", 3) == "gravou"
    assert db.execute("SELECT symbol, bid, ask, last, vol_bid_total, n_trades FROM snapshots").fetchall() == \
        [("WDO$", 100.0, 100.5, 100.5, 17.0, 0)]
    negocio(db, agora, 2, 3, "Vendedor")
    assert k.passo(db, ler_de(BOOK), "s_tryd", 3) == "igual"
    assert k.acc == [1, 0.0, 3.0]                               # agressao acumula ate a proxima gravacao
    assert k.passo(db, ler_de([("101,0", "100,5", "1", "1")]), "s_tryd", 3) == "incoerente"
    assert k.passo(db, lambda i: "", "s_tryd", 3) == "sem book"


def ofertas(compras, vendas):
    """[(corretora, qtd, preco)] de cada lado -> celulas das duas janelas, coerentes entre si."""
    d = {}
    for lado, (ci, qi, pi), (cp, cq) in ((compras, (0, 1, 2), (0, 3)), (vendas, (5, 4, 3), (1, 4))):
        soma = {}
        for i, (corr, q, p) in enumerate(lado):
            d[f"WDOF27.0.{i}.{ci}"], d[f"WDOF27.0.{i}.{qi}"], d[f"WDOF27.0.{i}.{pi}"] = corr, str(q), str(p).replace(".", ",")
            soma[p] = soma.get(p, 0) + q
        for i, (p, q) in enumerate(soma.items()):
            d[f"WDOF27.3.{i}.{cp}"], d[f"WDOF27.3.{i}.{cq}"] = str(p).replace(".", ","), str(q)
    return d


COMPRAS = [("003-XP", 5, 100.0), ("008-UBS", 20, 100.0), ("003-XP", 7, 100.0), ("085-BTG", 3, 99.5), ("003-XP", 1, 99.0)]
VENDAS = [("008-UBS", 4, 100.5), ("085-BTG", 6, 101.0), ("085-BTG", 2, 101.0), ("003-XP", 9, 101.5)]


def test_ofertas_por_corretora():
    db = sqlite3.connect(":memory:")
    db.executescript(c.SCHEMA)
    d, pedidos = ofertas(COMPRAS, VENDAS), []

    def ler(item):
        pedidos.append(item)
        return d.get(item, "")
    assert c.passo_ofertas(db, ler, "WDOF27") == 4
    assert sum(i.startswith("WDOF27.0.") for i in pedidos) == c.BLOCO * 6       # um bloco bastou
    assert db.execute("SELECT dist, preco, corretora, qtd, ordens, maior FROM tryd_ofertas WHERE lado='COMPRA' "
                      "ORDER BY dist, corretora").fetchall() == \
        [(1, 100.0, "003-XP", 12.0, 2, 7.0), (1, 100.0, "008-UBS", 20.0, 1, 20.0), (2, 99.5, "085-BTG", 3.0, 1, 3.0)]


def test_ofertas_que_nao_batem_com_a_profundidade():
    db = sqlite3.connect(":memory:")
    db.executescript(c.SCHEMA)
    d = ofertas(COMPRAS, VENDAS)
    d["WDOF27.3.0.3"] = d["WDOF27.3.1.3"] = "90"                # janela filtrada ou fotos de instantes diferentes
    assert c.passo_ofertas(db, lambda i: d.get(i, ""), "WDOF27") == 2
    assert db.execute("SELECT DISTINCT lado FROM tryd_ofertas").fetchall() == [("VENDA",)]


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
    print("ok")
