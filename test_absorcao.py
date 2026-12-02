"""Testes do absorcao.py (banco em memoria). Uso: python test_absorcao.py"""
import absorcao as a
import painel_dolar as p
from test_painel_dolar import A, DIA, INI, banco, ms, negocio, saldo


def base(extra=()):
    """10:00 a 10:30: 1 lote comprado e 1 vendido a mercado por minuto, a 5600 ate 10:11; de 10:06 a 10:10 a UBS vende 100/min a mercado e a XP segura 80."""
    con = banco()
    con.executescript(a.SCHEMA)
    num = 0
    for i in range(0, 31):
        h = f"10:{i:02d}"
        px = 5600.0 + max(0, i - 11)
        lista = [(1, px, "BTG", "Genial", "Comprador"), (1, px, "Genial", "BTG", "Vendedor")]   # fundo equilibrado
        if 6 <= i <= 10:
            lista = [(80, 5600.0, "XP", "UBS", "Vendedor"), (20, 5600.0, "BTG", "UBS", "Vendedor")] + lista
        for qtd, preco, c, v, agr in lista + [x[1:] for x in extra if x[0] == i]:
            num += 10
            negocio(con, num, f"{h}:30.000", qtd, preco, c, v, agr)
    return con


def ver(con, ate):
    return a.gravar(con, p.Fita(DIA, A).atualizar(con), ate, INI + (ate + 1) * 60_000 + 20_000)


def test_um_evento_por_episodio():
    con = base()
    saldo(con, "10:01:30", 0, "XP", 10, 0)
    saldo(con, "10:06:30", 0, "XP", 95, 0)
    ev = ver(con, 620)
    assert [(e["minuto"], e["corretora"], e["lado"], e["passivo"], e["agressao"]) for e in ev] == [(606, "XP", "C", 80.0, 100.0)]
    assert ev[0]["pos_var"] == 85.0 and ev[0]["mov"] == 0 and ev[0]["captura"] == 1.0
    assert ver(con, 620) == []                                                   # rodar de novo nao duplica


def test_preco_que_andou_nao_e_absorcao():
    con = base([(i, 1, 5599.0, "BTG", "UBS", "Vendedor") for i in range(6, 16)])
    assert ver(con, 610) == []    # em 10:11 a referencia ja e o preco novo


def test_quem_compra_parado_e_vende_a_mercado_nao_conta():
    con = base([(i, 70, 5600.0, "Genial", "XP", "Vendedor") for i in range(6, 11)])   # a XP so repassa
    assert "XP" not in [e["corretora"] for e in ver(con, 611)]


def test_minuto_sem_leitura_nao_gera_evento():
    con = base()
    con.execute("DELETE FROM tryd_fita WHERE hora LIKE '10:04%' OR hora LIKE '10:09%'")
    assert ver(con, 608) == []


def test_resultado_preenchido_so_quando_o_minuto_fecha():
    con = base()
    ver(con, 606)
    q = "SELECT entrada, r5, r15, r30 FROM absorcao"
    assert con.execute(q).fetchone() == (None, None, None, None)
    ver(con, 611)
    assert con.execute(q).fetchone() == (5600.0, None, None, None)
    ver(con, 622)
    assert con.execute(q).fetchone() == (5600.0, 1.0, 11.0, None)                # entrada 10:07, +5 = 10:12, +15 = 10:22


def test_painel_mostra_absorcao_e_placar():
    con = base()
    ver(con, 606)
    ver(con, 622)
    r = p.dolar(con, 5, agora=INI + ms("10:23:30"))
    assert [(x["minuto"], x["corretora"], x["r15"], x["r30"]) for x in r["absorcoes"]] == [(606, "XP", 11.0, None)]
    pl = r["placar_absorcao"]
    assert (pl["n"], pl["dias"], pl["ao_vivo"]) == (1, 1, 1)
    assert pl["horizontes"][1] == {"min": 15, "n": 1, "media": 11.0, "favor": 1.0} and pl["horizontes"][3]["n"] == 0


if __name__ == "__main__":
    for nome, fn in list(globals().items()):
        if nome.startswith("test_"):
            fn()
            print("ok", nome)
