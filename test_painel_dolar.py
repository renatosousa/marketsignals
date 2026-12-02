"""Testes do painel_dolar.py (banco em memoria). Uso: python test_painel_dolar.py"""
import sqlite3

import coletor_book
import coletor_book_tryd
import coletor_tryd
import painel_dolar as p

DIA = 20789
INI = DIA * p.DIA_MS
A = "WDOF27"


def banco():
    p._FITAS.clear()
    con = sqlite3.connect(":memory:")
    for esquema in (coletor_book.SCHEMA, coletor_book_tryd.SCHEMA, coletor_tryd.SCHEMA):
        con.executescript(esquema)
    return con


def ms(h):
    return p.hora_ms(h)


def negocio(con, num, hora, qtd, preco, comp, vend, agr, dia=DIA, atraso=200):
    con.execute("INSERT INTO tryd_fita (dia, ativo, num, ts_ms, hora, qtd, preco, comprador, vendedor, agressor) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", (dia, A, num, dia * p.DIA_MS + ms(hora) + atraso, hora, qtd, preco, comp, vend, agr))


def oferta(con, hora, lado, dist, preco, corr, qtd, ordens, maior):
    con.execute("INSERT INTO tryd_ofertas VALUES (?,?,?,?,?,?,?,?,?)", (INI + ms(hora), A, lado, dist, preco, corr, qtd, ordens, maior))


def saldo(con, hora, linha, brk, qc, qv, qtd=None):
    con.execute("INSERT INTO tryd_saldo (ts_ms, ativo, linha, brk, qtd, premed, qtdc, qtdv) VALUES (?,?,?,?,?,?,?,?)",
                (INI + ms(hora), A, linha, brk, qc - qv if qtd is None else qtd, 5600.0, qc, qv))


def test_sem_dados():
    assert p.dolar(banco(), agora=INI + ms("10:00:00"))["vazio"]


def test_agressao_captura_e_lacuna():
    con = banco()
    negocio(con, 5, "17:00:00.000", 1, 5580.0, "XP", "BTG", "Comprador", dia=DIA - 1)
    negocio(con, 10, "10:00:01.000", 5, 5600.0, "XP", "BTG", "Comprador")
    negocio(con, 20, "10:00:02.000", 3, 5599.5, "XP", "BTG", "Vendedor")
    negocio(con, 30, "10:00:03.000", 9, 5600.0, "XP", "XP", "RLP")
    negocio(con, 40, "10:00:04.000", 900, 5000.0, "UBS", "BTG", "Direto")        # nao mexe no preco nem na agressao
    negocio(con, 80, "10:05:00.000", 2, 5601.0, "UBS", "BTG", "Comprador")       # 50, 60 e 70 nao foram lidos
    r = p.dolar(con, 15, agora=INI + ms("10:05:30"))
    assert (r["agressao"]["compra"], r["agressao"]["venda"]) == (7.0, 3.0)
    assert r["agressao"]["captura"] == r["agressao"]["captura_dia"] == 5 / 8
    assert r["lacunas"] == [[601, 604]]
    assert r["preco"]["ultimo"] == 5601.0 and r["preco"]["min"] == 5599.5 and r["preco"]["var"] == 21.0
    assert r["series"]["preco"] == [5600.0, None, None, None, None, 5601.0]
    assert r["series"]["agressao"] == [2.0, None, None, None, None, 4.0]
    assert [g["lado"] for g in r["grandes"]] == ["D"]
    r = p.dolar(con, 5, agora=INI + ms("10:05:30"))                              # janela de 5 min: so o ultimo negocio
    assert (r["agressao"]["compra"], r["agressao"]["venda"], r["agressao"]["captura"]) == (2.0, 0.0, 1.0)


def test_agressao_grande_junta_negocios_e_le_so_o_novo():
    con = banco()
    negocio(con, 10, "10:00:00.000", 30, 5600.0, "UBS", "BTG", "Comprador")
    negocio(con, 20, "10:00:00.050", 25, 5600.5, "UBS", "XP", "Comprador")
    negocio(con, 30, "10:00:00.060", 5, 5600.5, "XP", "BTG", "Comprador")
    a = p.dolar(con, 5, agora=INI + ms("10:00:30"))["grandes"]
    assert [(g["corretora"], g["qtd"], g["n"], g["de"], g["ate"]) for g in a] == [("UBS", 55.0, 2, 5600.0, 5600.5)]
    negocio(con, 40, "10:00:00.100", 60, 5601.0, "XP", "BTG", "Comprador", atraso=900)   # continua a corrida da XP que ficou aberta
    negocio(con, 50, "10:00:05.000", 1, 5601.0, "BTG", "XP", "Vendedor")
    r = p.dolar(con, 5, agora=INI + ms("10:00:30"))
    assert [(g["corretora"], g["qtd"]) for g in r["grandes"]] == [("XP", 65.0), ("UBS", 55.0)]
    assert r["agressao"]["compra"] == 120.0                                      # nada contado duas vezes
    assert len(p._FITAS[A].grandes) == 3                                         # as 2 grandes e a corrida aberta


def test_ofertas_media_e_ordem_parada():
    con = banco()
    negocio(con, 10, "10:00:00.000", 1, 5600.0, "XP", "BTG", "Comprador")
    oferta(con, "10:00:05", "COMPRA", 1, 5599.5, "003-XP", 10, 3, 5)
    oferta(con, "10:00:10", "COMPRA", 1, 5599.5, "003-XP", 80, 2, 60)
    oferta(con, "10:00:15", "COMPRA", 1, 5599.5, "003-XP", 90, 3, 60)
    oferta(con, "10:00:05", "COMPRA", 2, 5599.0, "003-XP", 30, 1, 30)            # nivel 2 conferido em uma foto so
    oferta(con, "10:00:05", "VENDA", 1, 5600.5, "008-UBS", 200, 1, 200)          # sumiu das fotos seguintes da venda
    oferta(con, "10:00:15", "VENDA", 1, 5600.5, "003-XP", 4, 1, 4)
    r = p.dolar(con, 5, agora=INI + ms("10:00:20"))
    xp = next(c for c in r["corretoras"] if c["nome"] == "XP")
    assert xp["livro_c"] == 60 + 30 and xp["livro_v"] == 2.0 and r["fotos_ofertas"] == 3
    assert [(w["lado"], w["corretora"], w["maior"], w["ha_s"]) for w in r["paredes"]] == [("C", "XP", 60.0, 5)]


def test_posicao_e_variacao():
    con = banco()
    negocio(con, 10, "10:10:00.000", 1, 5600.0, "XP", "BTG", "Comprador")
    saldo(con, "10:00:00", 0, "XP", 100, 40)
    saldo(con, "10:10:00", 0, "XP", 150, 60)
    saldo(con, "10:10:00", 1, "UBS", 0, 30)
    saldo(con, "10:10:00", 2, "BTG", 10, 5, qtd=99)                              # linha incoerente do DDE: fora
    r = {c["nome"]: c for c in p.dolar(con, 5, agora=INI + ms("10:10:10"))["corretoras"]}
    assert (r["XP"]["pos"], r["XP"]["pos_var"]) == (90.0, 30.0)
    assert (r["UBS"]["pos"], r["UBS"]["pos_var"], r["UBS"]["grupo"]) == (-30.0, -30.0, "Estrangeiro")
    assert r["BTG"]["pos"] is None if "BTG" in r else True


def test_fontes_e_fim_de_semana():
    con = banco()
    negocio(con, 10, "10:00:00.000", 1, 5600.0, "XP", "BTG", "Comprador")
    st = {f["nome"]: f["status"] for f in p.dolar(con, 5, agora=INI + ms("10:01:00"))["fontes"]}
    assert st == {"Fita": "atrasado", "Book": "sem", "Ofertas": "sem", "Posição": "sem"}
    r = p.dolar(con, 5, agora=INI + 2 * p.DIA_MS)                                # sem pregao: mostra o ultimo, janela no fim dele
    assert r["aberto"] is False and r["agressao"]["compra"] == 1.0 and r["fontes"][0]["status"] == "fechado"


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok", nome)
