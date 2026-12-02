import coletor_book_tryd as c


def linha(ac, qc, pc, pv, qv, av):
    return [ac, qc, pc, pv, qv, av]


def espelho(d):
    return lambda item: d.get(item)


def test_agrega_niveis_e_agentes():
    L = [linha("XP", 3, 100.0, 100.5, 2, "BTG"), linha("UBS", 5, 100.0, 100.5, 1, "XP"),
         linha("XP", 4, 99.5, 101.0, 7, "XP"), linha("BTG", 1, 99.0, 101.5, 1, "XP")]
    compras, vendas = c.agregar(L, 3)
    assert [(n["preco"], n["qtd"], n["ordens"]) for n in compras] == [(100.0, 8, 2), (99.5, 4, 1), (99.0, 1, 1)]
    assert [(n["preco"], n["qtd"]) for n in vendas] == [(100.5, 3), (101.0, 7), (101.5, 1)]
    assert compras[0]["agentes"] == {"XP": 3, "UBS": 5} and compras[0]["min"] == 3


def test_linhas_vazias_e_ultimo_nivel():
    L = [linha("XP", 1, 10.0, 10.5, 1, "XP"), linha(None, None, None, None, None, None), linha("", 0, 0, 0, 0, "")]
    compras, vendas = c.agregar(L, 5)
    assert len(compras) == 1 and len(vendas) == 1
    assert c.completos([1, 2, 3, 4], 3) == [1, 2, 3] and c.completos([1, 2, 3], 3) == [1, 2]   # o ultimo pode estar cortado


def test_profundidade_do_espelho():
    d = {}
    for i, (pc, pv, qc, qv) in enumerate([(100.0, 100.5, 10, 4), (99.5, 101.0, 0, 6), (99.0, 101.5, 7, 0)]):
        d[f"X.3.{i}.0"], d[f"X.3.{i}.1"], d[f"X.3.{i}.3"], d[f"X.3.{i}.4"] = pc, pv, qc, qv
    compras, vendas = c.profundidade(espelho(d), "X")
    assert compras == [(100.0, 10.0), (99.0, 7.0)] and vendas == [(100.5, 4.0), (101.0, 6.0)]   # nivel sem quantidade nao conta


def test_agentes_e_simbolos():
    L = [linha("XP", 3, 100.0, 100.5, 2, "BTG")] * 2 + [linha("UBS", 1, 99.0, 101.0, 1, "XP")]
    comp, vend = c.agregar(L, 2)
    ts = c.linhas_agentes(1, "s", "WINZ26", comp, vend)
    assert ts[0][2:8] == ("WINZ26", "COMPRA", 1, 100.0, "XP", 6.0) and ts[0][8] == 2
    assert c.simbolo_do("WINZ26") == "WIN$" and c.simbolo_do("WDOF27") == "WDO$"
    assert len(c.itens_do("WINZ26")) == c.NIVEIS_PROF * 5 + c.LINHAS_ORDENS * 6


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
    print("ok")
