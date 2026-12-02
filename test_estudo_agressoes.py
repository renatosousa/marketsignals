"""Testes do estudo_agressoes.py. Uso: python test_estudo_agressoes.py"""
import numpy as np
import pandas as pd

import estudo_agressoes as e


def fita(linhas):
    return pd.DataFrame(linhas, columns=["hora", "qtd", "preco", "comprador", "vendedor", "agressor"])


def test_junta_como_a_tela():
    d = fita([("10:00:00.000", 60, 5600.0, "UBS", "BTG", "Comprador"), ("10:00:00.020", 5, 5600.0, "XP", "XP", "RLP"),
              ("10:00:00.080", 50, 5600.5, "UBS", "XP", "Comprador"), ("10:00:00.300", 10, 5600.5, "UBS", "XP", "Comprador"),
              ("10:00:00.310", 12, 5600.0, "UBS", "XP", "Vendedor")])
    x = e.medir(1, d)
    assert x[["corretora", "s", "qtd"]].values.tolist() == [["UBS", 1, 110.0], ["UBS", 1, 10.0], ["XP", -1, 12.0]]


def test_resultado_so_usa_preco_depois_da_entrada():
    d = fita([("09:59:59.000", 1, 5600.0, "A", "B", "Comprador"), ("10:00:00.000", 100, 5601.0, "B", "UBS", "Vendedor"),
              ("10:00:02.000", 1, 5500.0, "A", "B", "Comprador"),                # antes da entrada: nao conta
              ("10:00:06.000", 1, 5599.0, "A", "B", "Comprador"), ("10:00:10.000", 3, 5597.0, "A", "B", "Comprador"),
              ("10:01:06.000", 1, 5595.0, "A", "B", "Comprador"), ("10:05:20.000", 1, 5000.0, "A", "B", "Comprador")])
    x = e.medir(1, d)
    r = x[x.qtd == 100].iloc[0]
    assert r.impacto == 2.5 and r[1] == 2.5                                      # entrada 5597,5; venda que caiu = continua (+)
    assert np.isnan(r[5])                                                        # sem negocio na janela de 5 min: vazio


def test_holm():
    assert np.allclose(e.holm(np.array([0.01, 0.04, 0.03])), [0.03, 0.06, 0.06])


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok", nome)
