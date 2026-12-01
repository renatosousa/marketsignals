import fallback_rtd as f


def test_codigos():
    assert f.codigo_rtd("WIN$") == "WINFUT_F_0" and f.codigo_rtd("IND$") == "WINFUT_F_0"
    assert f.codigo_rtd("WDO$") == "WDOFUT_F_0"
    assert f.codigo_rtd("DI1F29") == "DI1F29_F_0"
    assert f.codigo_rtd("PETR4") == "PETR4_B_0" and f.codigo_rtd("BOVA11") == "BOVA11_B_0"
    assert f.codigo_rtd("BIT$") is None and f.codigo_rtd("IB:VIX") is None


def test_cotacao_filtra_dia_e_zeros():
    v = {("X", "OCP"): 10.0, ("X", "OVD"): 10.1, ("X", "ULT"): 10.05, ("X", "HOR"): "09:30:00", ("X", "DAT"): "01/12/2026"}
    assert f.cotacao(v, "X", "01/12/2026") == (10.0, 10.1, 10.05, "09:30:00")
    assert f.cotacao(v, "X", "02/12/2026") is None          # cotacao de outro dia
    assert f.cotacao({("Y", "ULT"): 0.0}, "Y") is None      # nao negociou
    assert f.cotacao({("Z", "ULT"): None, ("Z", "OCP"): "x"}, "Z") is None


def test_mid():
    assert f.mid_de("PETR4", 41.72, 41.9, 41.83) == (41.72 + 41.9) / 2
    assert f.mid_de("PETR4", 59.89, 65.38, 60.0) == 60.0     # oferta aberta demais: ultimo negocio
    assert f.mid_de("DI1F29", 13.5, 13.6, 13.55) == 13.55    # taxa: spread nao conta
    assert f.mid_de("ITUB4", 0.0, 0.0, 43.8) == 43.8


def test_travado_so_em_pregao():
    from datetime import datetime
    assert f.travado(0, 200, True) and not f.travado(0, 100, True) and not f.travado(0, 200, False)
    assert f.em_pregao(datetime(2026, 12, 1, 10, 0)) and not f.em_pregao(datetime(2026, 12, 1, 18, 5))
    assert not f.em_pregao(datetime(2026, 11, 28, 10, 0))   # sabado


def test_fluxo_da_fita():
    import sqlite3
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE tryd_fita (dia INTEGER, ativo TEXT, num INTEGER, ts_ms INTEGER, hora TEXT, qtd REAL, "
               "preco REAL, comprador TEXT, vendedor TEXT, agressor TEXT, var TEXT, agente_agr TEXT)")
    ins = "INSERT INTO tryd_fita VALUES (1,'WINZ26',?,0,'',?,0,'','',?,'','')"
    db.execute(ins, (1, 5, "Comprador"))
    assert f.fluxo_fita(db, "WINZ26", 1, None) == (0, 0.0, 0.0, 1)       # primeira volta: so marca o ponto
    for num, qtd, ag in ((2, 3, "Comprador"), (3, 2, "Vendedor"), (4, 7, "RLP"), (5, 1, "Direto")):
        db.execute(ins, (num, qtd, ag))
    assert f.fluxo_fita(db, "WINZ26", 1, 1) == (4, 3.0, 2.0, 5)         # RLP e Direto contam negocio, sem lado
    assert f.fluxo_fita(db, "WINZ26", 1, 5) == (0, 0.0, 0.0, 5)



if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
    print("ok")
