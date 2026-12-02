"""Estudo: depois de uma agressao grande no WDO, o preco continua ou volta? Por tamanho e por corretora.

Regra fixada antes de olhar os resultados:
  agressao   a mesma da tela /dolar (painel_dolar.Fita): negocios seguidos da mesma corretora, do mesmo lado, com ate 100 ms entre
             eles. Direto, RLP e leilao ficam de fora (nao tem agressor). Faixas: 10-49 (controle), 50-99, 100-199 e 200+.
  entrada    preco medio de 5 a 15 s depois do FIM da agressao: quem olha a tela so consegue agir depois
  resultado  preco medio de 10 s a partir de cada horizonte (1, 5, 15, 30, 60 min) menos a entrada; + continua, - volta
  impacto    entrada menos o ultimo preco antes da agressao (ja aconteceu: nao da para capturar)
  horario    agressoes das 09:05 as 17:55; sem negocio lido em alguma das janelas, o resultado fica vazio
Erro padrao agrupado por pregao (agressoes do mesmo dia nao sao independentes). Por corretora: so com MIN_N casos, p ajustado por
Holm para TODAS as corretoras e horizontes testados, e o sinal precisa ser o mesmo nas duas metades do periodo.
A fita e uma amostra (le 73% a 95% dos negocios por dia): parte das agressoes aparece menor do que foi.

Resultado de 4/11 a 1/12/2026 (18 pregoes; 56.426 agressoes de 100-199 e 33.790 de 200+): nem continua nem volta. De 49% a 50% dos
casos a favor em todos os horizontes e media de no maximo 0,11 ponto (o tick e 0,5), igual as pequenas. O impacto (+0,24 e +0,41)
ja aconteceu quando da para ver. Por corretora, nenhuma passa no ajuste por multiplos testes (0 de 125 em 100+, 0 de 105 em 200+). A
mais perto e a Tullett, em que o preco volta ~0,8 ponto em 15 min nas duas metades (p ajustado 0,34 e 0,21): so hipotese.

Uso: python estudo_agressoes.py [--db dados/book.db] [--ate AAAA-MM-DD] [--pausa 8]     (so le o banco; dia de hoje fora)
"""
import argparse
import math
import sqlite3
import time
from datetime import date

import numpy as np
import pandas as pd

from painel_dolar import JUNTA_MS, hora_ms

HORIZONTES = (1, 5, 15, 30, 60)
FAIXAS = ((10, 49), (50, 99), (100, 199), (200, 10**9))
ENTRADA_MS, MEDIA_MS = 5_000, 10_000
INICIO, FIM = hora_ms("09:05:00"), hora_ms("17:55:00")
MIN_N = 100


def agressoes(ms, qtd, preco, comp, vend, agr):
    """Junta os negocios (em ordem de num) em agressoes: lista de (inicio, fim, sinal, corretora, qtd, primeiro preco, indice)."""
    out, r = [], None
    for i in range(len(ms)):
        s = 1 if agr[i] == "Comprador" else -1 if agr[i] == "Vendedor" else 0
        if not s:
            continue
        c = (comp[i] if s > 0 else vend[i]) or "?"
        if r and r[2] == s and r[3] == c and 0 <= ms[i] - r[1] <= JUNTA_MS:
            r[1], r[4] = ms[i], r[4] + qtd[i]
        else:
            r = [ms[i], ms[i], s, c, qtd[i], preco[i], i]
            out.append(r)
    return out


def medir(dia, df):
    """Uma linha por agressao de FAIXAS[0][0] ou mais, com impacto e resultado por horizonte."""
    df = df[df.agressor != "Direto"].reset_index(drop=True)
    ms = df.hora.map(hora_ms)
    df, ms = df[ms.notna()], ms[ms.notna()].astype("int64").to_numpy()
    q, p = df.qtd.to_numpy(float), df.preco.to_numpy(float)
    o = np.argsort(ms, kind="stable")
    t, cq, cf = ms[o], np.r_[0.0, np.cumsum(q[o])], np.r_[0.0, np.cumsum(q[o] * p[o])]

    def medio(a):
        i, j = np.searchsorted(t, a), np.searchsorted(t, a + MEDIA_MS)
        return np.where(j > i, (cf[j] - cf[i]) / np.where(j > i, cq[j] - cq[i], 1), np.nan)

    ev = [e for e in agressoes(ms.tolist(), q.tolist(), p.tolist(), df.comprador.tolist(), df.vendedor.tolist(), df.agressor.tolist())
          if e[4] >= FAIXAS[0][0] and INICIO <= e[0] <= FIM]
    x = pd.DataFrame(ev, columns=["ini", "fim", "s", "corretora", "qtd", "primeiro", "i"])
    x["dia"] = dia
    antes = np.where(x.i > 0, p[np.maximum(x.i - 1, 0)], np.nan)
    fim = x.fim.to_numpy("int64")
    e0 = medio(fim + ENTRADA_MS)
    x["impacto"] = x.s * (e0 - antes)
    for h in HORIZONTES:
        x[h] = x.s * (medio(fim + ENTRADA_MS + h * 60_000) - e0)
    return x.drop(columns=["i", "primeiro"])


def resumo(x, col):
    """(n, media, t agrupado por pregao, fracao > 0) ou None."""
    y = x[["dia", col]].dropna()
    if len(y) < 20 or y.dia.nunique() < 5:
        return None
    m, g = y[col].mean(), y.dia.nunique()
    se = math.sqrt(((y[col] - m).groupby(y.dia).sum() ** 2).sum() * g / (g - 1)) / len(y)
    return len(y), m, m / se if se else 0.0, (y[col] > 0).mean()


def p_valor(t, gl):
    from scipy.stats import t as dist
    return 2 * dist.sf(abs(t), gl)


def holm(ps):
    ordem, out, maior = np.argsort(ps), np.empty(len(ps)), 0.0
    for k, i in enumerate(ordem):
        maior = max(maior, min(1.0, ps[i] * (len(ps) - k)))
        out[i] = maior
    return out


def relatorio(x):
    dias = sorted(x.dia.unique())
    metade = dias[:len(dias) // 2]
    txt = lambda r: "      poucos casos     " if r is None else f"{r[1]:+5.2f} (t {r[2]:+4.1f}) {100 * r[3]:3.0f}%"
    print(f"{len(dias)} pregoes, {len(x)} agressoes de {FAIXAS[0][0]}+ contratos. Pontos: + continua, - volta")
    for a, b in FAIXAS:
        f = x[x.qtd.between(a, b)]
        nome = f"{a}+" if b > 10**6 else f"{a}-{b}"
        print(f"\n{nome}: {len(f)} casos ({len(f) / len(dias):.0f}/dia), impacto ate a entrada {f.impacto.mean():+.2f}")
        for rot, y in (("tudo", f), ("1a metade", f[f.dia.isin(metade)]), ("2a metade", f[~f.dia.isin(metade)])):
            print(f"  {rot:10s}" + " | ".join(f"{h:2d}m {txt(resumo(y, h))}" for h in HORIZONTES))
    for corte in (100, 200):
        g, testes = x[x.qtd >= corte], []
        for c, y in g.groupby("corretora"):
            if len(y) < MIN_N:
                continue
            for h in HORIZONTES:
                r = resumo(y, h)
                if r:
                    r1, r2 = y[y.dia.isin(metade)][h].mean(), y[~y.dia.isin(metade)][h].mean()
                    testes.append((c, h, *r, r1, r2, p_valor(r[2], y.dia.nunique() - 1)))
        if not testes:
            continue
        z = pd.DataFrame(testes, columns=["corretora", "min", "n", "media", "t", "favor", "metade1", "metade2", "p"])
        z["p_holm"] = holm(z.p.to_numpy())
        print(f"\nPor corretora, {corte}+ contratos ({z.corretora.nunique()} corretoras com {MIN_N}+ casos, {len(z)} testes); "
              f"{(z.p < 0.05).sum()} com p<5% sem ajuste (por acaso se esperam ~{0.05 * len(z):.0f}), {(z.p_holm < 0.05).sum()} com ajuste")
        print(z.pivot(index="corretora", columns="min", values="media").round(2).assign(n=z.groupby("corretora").n.max())
              .sort_values("n", ascending=False).to_string())
        print(z.sort_values("p").head(10).round(3).to_string(index=False))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="dados/book.db")
    ap.add_argument("--ate", default=None, help="ultimo pregao (AAAA-MM-DD); padrao: ontem")
    ap.add_argument("--pausa", type=float, default=8.0, help="segundos entre os dias, para nao atrasar os coletores no pregao")
    ap.add_argument("--salvar", default=None, help="grava as agressoes num .pkl")
    args = ap.parse_args()
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=30)
    num = lambda d: (d - date(1970, 1, 1)).days
    ate = num(date.fromisoformat(args.ate)) if args.ate else num(date.today()) - 1
    partes = []
    for dia in range(con.execute("SELECT min(dia) FROM tryd_fita").fetchone()[0], ate + 1):
        r = con.execute("SELECT ativo, count(*) n FROM tryd_fita WHERE dia=? AND ativo LIKE 'WDO%' GROUP BY ativo ORDER BY n DESC LIMIT 1",
                        (dia,)).fetchone()
        if not r or r[1] < 1000:
            continue
        df = pd.read_sql_query("SELECT hora, qtd, preco, comprador, vendedor, agressor FROM tryd_fita "
                               "WHERE dia=? AND ativo=? AND preco>0 AND qtd>0 ORDER BY num", con, params=(dia, r[0]))
        partes.append(medir(dia, df))
        print(f"dia {dia} {r[0]}: {len(partes[-1])} agressoes", flush=True)
        time.sleep(args.pausa)
    x = pd.concat(partes, ignore_index=True)
    if args.salvar:
        x.to_pickle(args.salvar)
    relatorio(x)


if __name__ == "__main__":
    main()
