"""Dashboard local do Jev-trader: le o book.db (somente leitura) e serve uma pagina com graficos.

  python dashboard.py [--db dados/book.db] [--porta 8050] [--host 127.0.0.1]
  abrir http://127.0.0.1:8050

GET /api/dados?janela=<segundos|pregao>  -> JSON com status das coletas, WIN/BOVA11, opcoes e macro
                                           (inclui a inflacao implicita intradiaria DI x DAP).
GET /api/inflacao                         -> curva de inflacao implicita ANBIMA (coletor_anbima.py) e NTN-B.
GET /api/tesouro-breakeven                -> inflacao implicita do Tesouro Direto (Prefixado x IPCA+) 
                                           com expectativas do Focus.
GET /api/liquidez-bc                     -> leiloes de compromissadas do BC (coletor_bcb.py): Tomador e 1047.
GET /api/wyckoff?ativo=WIN&tf=60min      -> fase/eventos Wyckoff objetivos (wyckoff.py) das ultimas barras fechadas.
GET /grafico                             -> pagina do grafico do WIN e do WDO com indicadores (grafico.html)
GET /players[?ativo=WDOZ26]              -> evolucao dos players por corretora/grupo (players.html; coletor_tryd.py)
GET /api/players[?dia=AAAA-MM-DD][&ativo=PETR4] -> saldo, agressao e RLP por grupo de corretoras (players.py); sem dia =
                                            ultimo; sem ativo = o WIN (a resposta lista os ativos do dia em `ativos`).
GET /leiloes                             -> resultados dos leiloes do Tesouro com metricas e alertas (leiloes.html; coletor_leiloes.py)
GET /api/leiloes[?dia=AAAA-MM-DD]        -> linhas, alertas, resumo e series dos leiloes (leiloes.py); sem dia = o ultimo leilao.
GET /api/grafico?tf=1|5|15[&ativo=WIN|WDO][&dia=AAAA-MM-DD] -> velas e indicadores do grafico (grafico_quant.py);
                                           sem dia = ultimo pregao com dados do ativo.
Painel novo (v2, painel_v2.py; ESPEC_DASHBOARD.md secao 10): as paginas ficam em v2_resumo.html,
v2_correlacoes.html e v2_fluxo.html (etapa D; enquanto nao existirem, a rota devolve 404).
GET /v2, /v2/correlacoes, /v2/fluxo      -> paginas do painel novo (lidas do disco a cada pedido).
Cockpit v3 (ESPEC_V3.md secoes 7 e 8.2): o estado consolidado e pre-calculado por
atualizador_cockpit.py e lido por painel_v3.py; as rotas nao recalculam nada.
GET /v3                                   -> cockpit v3 (v3_cockpit.html).
GET /api/v3/cockpit                       -> JSON de estado + idade_s/desatualizado (cache 2 s).
GET /api/v3/regioes?ativo=WIN$|WDO$|BOVA11&horizonte=DAYTRADE|SWING -> zonas e gatilho do ativo.
GET /api/v3/opcoes_estruturas?ativo=BOVA11 -> superficie e estruturas de opcoes.
GET /api/v3/saude                         -> monitor_saude.saude_api (mesmo payload do /api/saude, cache 15 s).
GET /estatico/<nome>                     -> estatico/comum.css, comum.js, v3.css e v3.js (lista fixa no codigo).
GET /api/resumo                          -> coleta, regime, decomposicao, pares principais, vol e alertas (cache 5 s).
GET /api/correlacoes?janela=3600|10800|pregao&alvo=WIN|WDO
                                          -> tabela com referencia, movel, matriz e decomposicao (cache 30 s).
GET /api/fluxo?dia=AAAA-MM-DD&ativo=X    -> placar do estrangeiro, mapa, quem acompanha o preco, cesta (cache 30 s).
GET /api/fechamento?dia=AAAA-MM-DD       -> fechamento do dia: precos, faixas, DI, acoes, vol, players (cache 60 s).
GET /api/saude                            -> saude dos coletores (saude_coletores) e ultimos alertas (cache 15 s).
Todos os ts sao hora do servidor MT5 (Brasilia) codificada como epoch "UTC", como no banco.
"""
import argparse
import json
import gzip
import math
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

import banco
import curvas
import desempenho
import grafico_quant as gq
import leiloes
import monitor_saude
import opcoes_manual as om
import painel_dolar
import painel_v2
import painel_v3
import players
import wyckoff

AQUI = Path(__file__).parent
PONTOS = 600            # pontos por serie temporal (define o tamanho do balde)
CACHE_S = 3.0
CACHE_PLAYERS_S = 10.0  # o saldo do Tryd muda a cada 10 s
CACHE_LEILOES_S = 30.0  # o resultado sai uma vez por dia; o calculo (pandas sobre 20 mil linhas) nao precisa rodar a cada pedido
CACHE_V2_S = {"resumo": 5.0, "correlacoes": 30.0, "fluxo": 30.0, "fechamento": 60.0, "saude": 15.0,
              "cockpit_v3": 2.0, "regioes_v3": 2.0, "opcoes_v3": 2.0, "dolar": 3.0}
INICIO_PREGAO_H = 9
ESTATICOS = {"comum.css": "text/css; charset=utf-8", "comum.js": "application/javascript; charset=utf-8",
             "v3.css": "text/css; charset=utf-8", "v3.js": "application/javascript; charset=utf-8"}

# macro: graficos de variacao % (no maximo 4 series cada) e ativos da tabela de correlacao
MACRO_GRAFICOS = {
    "brasil_exterior": ["IND$", "WDO$", "IVVB11", "BEWZ39"],
    "commodities": ["VALE3", "PETR4", "PRIO3", "SUZB3"],
    "domestico": ["ITUB4", "BBAS3", "SMAL11", "GOLD11"],
}
DI_VERTICES = ["DI1F27", "DI1F28", "DI1F29", "DI1F31", "DI1F33", "DI1F35"]
# inflacao implicita intradiaria: DAP (coletor_macro, grupo "inflacao") contra o DI1 interpolado no vencimento dele
DAP_SYMBOLS = ["DAPK27", "DAPQ28", "DAPK29", "DAPQ30", "DAPK31", "DAPK33", "DAPK35"]
BREAKEVEN_DAP = ["DAPK29", "DAPK33"]
CORREL = ["WDO$", "DI1F27", "DI1F29", "DI1F33", "IVVB11", "NASD11", "BEWZ39", "XINA11",
          "VALE3", "PETR4", "PRIO3", "ITUB4", "BBAS3", "SMAL11", "GOLD11", "BIT$"]


def agora_servidor_ms():
    """Relogio de parede de Brasilia (o do PC) codificado como epoch UTC, igual aos ts do banco."""
    return int(datetime.now().replace(tzinfo=timezone.utc).timestamp() * 1000)


def limpo(v):
    if v is None:
        return None
    if isinstance(v, (float, np.floating)):
        return None if math.isnan(v) or math.isinf(v) else round(float(v), 6)
    return v


class Grade:
    """Grade de baldes de tempo [t0, t1] de largura b (ms)."""

    def __init__(self, t0, t1, b):
        self.t0, self.b = t0, b
        self.n = max(int((t1 - t0) // b) + 1, 1)

    def tempos(self):
        return [(self.t0 + i * self.b) / 1000 for i in range(self.n)]

    def ultimo(self, linhas, semente=None, ffill=True):
        """linhas: (ts_ms, valor) em ordem; ultimo valor de cada balde, com forward-fill."""
        out = [None] * self.n
        for ts, v in linhas:
            i = int((ts - self.t0) // self.b)
            if 0 <= i < self.n and v is not None:
                out[i] = v
        if ffill:
            atual = semente
            for i, v in enumerate(out):
                if v is None:
                    out[i] = atual
                else:
                    atual = v
        return out


def dados(con, janela):
    agora = agora_servidor_ms()
    ref = con.execute("SELECT max(ts_ms) FROM snapshots WHERE symbol='WIN$'").fetchone()[0] or agora
    t1 = min(agora, ref) if agora - ref < 3600_000 else ref   # fora do pregao: ultima coleta
    if janela == "pregao":
        d = datetime.fromtimestamp(t1 / 1000, tz=timezone.utc)
        t0 = int(d.replace(hour=INICIO_PREGAO_H, minute=0, second=0, microsecond=0).timestamp() * 1000)
    else:
        t0 = t1 - int(janela) * 1000
    b = max(1000, ((t1 - t0) // PONTOS) // 1000 * 1000)
    g = Grade(t0, t1, b)
    q = lambda sql, *p: con.execute(sql, p).fetchall()

    # ---------------- status das coletas
    fontes = [
        ("WIN (livro + agressão)", "SELECT max(ts_ms) FROM snapshots WHERE symbol='WIN$'"),
        ("BOVA11 (livro)", "SELECT max(ts_ms) FROM snapshots WHERE symbol='BOVA11'"),
        ("Opções BOVA11", "SELECT max(ts_ms) FROM opcoes_resumo WHERE subjacente='BOVA11'"),
        ("Macro", "SELECT max(ts_ms) FROM macro_cotacoes WHERE symbol='WDO$'"),
    ]
    status = []
    for nome, sql in fontes:
        try:
            ts = con.execute(sql).fetchone()[0]
        except sqlite3.OperationalError:
            ts = None
        item = dict(nome=nome, ts=ts / 1000 if ts else None, idade_s=(agora - ts) / 1000 if ts else None)
        if nome.startswith("WIN"):
            try:
                item["parado_s"] = parado_ha(con, "WIN$")
            except sqlite3.OperationalError:
                pass
        status.append(item)
    db_path = Path(con.execute("PRAGMA database_list").fetchone()[2])
    db_mb = sum(p.stat().st_size for p in (db_path, Path(f"{db_path}-wal")) if p.exists()) / 2**20

    # ---------------- WIN / BOVA11
    def livro(sym):
        rows = q("SELECT ts_ms, mid, imbalance_pond, delta FROM snapshots "
                 "WHERE symbol=? AND ts_ms BETWEEN ? AND ? AND spread > 0 ORDER BY ts_ms", sym, t0, t1)
        mid = g.ultimo([(r[0], r[1]) for r in rows])
        # imbalance: media do balde; saldo: soma acumulada do delta dentro da janela
        soma, cont, delta = [0.0] * g.n, [0] * g.n, [0.0] * g.n
        for ts, _, imb, dl in rows:
            i = int((ts - t0) // b)
            if 0 <= i < g.n:
                if imb is not None:
                    soma[i] += imb
                    cont[i] += 1
                delta[i] += dl or 0.0
        imb = [s / c if c else None for s, c in zip(soma, cont)]
        saldo = list(np.cumsum(delta)) if any(r[3] is not None for r in rows) else None
        return dict(mid=mid, imb=imb, saldo=saldo)

    win, bova = livro("WIN$"), livro("BOVA11")

    # ---------------- opcoes
    res = q("SELECT ts_ms, vencimento, atm_iv, rr25, neg_call_compra - neg_call_venda, "
            "neg_put_compra - neg_put_venda FROM opcoes_resumo WHERE subjacente='BOVA11' "
            "AND ts_ms BETWEEN ? AND ? ORDER BY ts_ms", t0, t1)
    vencs = sorted({r[1] for r in res})[:4]  # semanais (coletor_opcoes_rtd) + mensais (coletor_opcoes); 4 cores
    atm = {v: g.ultimo([(r[0], r[2]) for r in res if r[1] == v]) for v in vencs}
    rr = {v: g.ultimo([(r[0], r[3]) for r in res if r[1] == v]) for v in vencs}
    fc, fp = [0.0] * g.n, [0.0] * g.n
    for ts, _, _, _, c, p in res:
        i = int((ts - t0) // b)
        if 0 <= i < g.n:
            fc[i] += c or 0
            fp[i] += p or 0
    tiles = []
    for v in vencs:
        serie = [x for x in atm[v] if x is not None]
        rrs = [x for x in rr[v] if x is not None]
        tiles.append(dict(venc=v, atm=serie[-1] if serie else None, atm_ini=serie[0] if serie else None,
                          rr25=rrs[-1] if rrs else None))
    # smile: ultima cotacao de cada serie nos ultimos 10 min; OTM (put abaixo do forward, call acima)
    smile = {}
    for v in vencs:
        rows = q("SELECT symbol, tipo, strike, iv, spot FROM opcoes_cotacoes WHERE rowid IN ("
                 " SELECT max(rowid) FROM opcoes_cotacoes WHERE subjacente='BOVA11' AND vencimento=? "
                 " AND ts_ms BETWEEN ? AND ? GROUP BY symbol)", v, t1 - 600_000, t1)
        pts = {}
        for _, tipo, k, iv, s in rows:
            if iv is not None and ((tipo == "P" and k <= s) or (tipo == "C" and k > s)):
                pts[k] = iv
        smile[v] = sorted(pts.items())

    # ---------------- macro
    todos = sorted({s for l in MACRO_GRAFICOS.values() for s in l} | set(DI_VERTICES) | set(CORREL) | set(BREAKEVEN_DAP))
    marcadores = ",".join("?" * len(todos))
    semente = {s: m for s, m, _ in q(f"SELECT symbol, mid, max(ts_ms) FROM macro_cotacoes WHERE symbol IN "
                                     f"({marcadores}) AND ts_ms < ? AND ts_ms > ? GROUP BY symbol",
                                     *todos, t0, t0 - 86400_000)}
    rows = q(f"SELECT symbol, (ts_ms - ?) / ? AS i, mid, max(ts_ms) FROM macro_cotacoes WHERE symbol IN "
             f"({marcadores}) AND ts_ms BETWEEN ? AND ? GROUP BY symbol, i", t0, b, *todos, t0, t1)
    por_sym = {}
    for s, i, m, ts in rows:
        por_sym.setdefault(s, []).append((ts, m))
    macro_niv = {s: g.ultimo(por_sym.get(s, []), semente.get(s)) for s in todos}
    graficos = {}
    for nome, syms in MACRO_GRAFICOS.items():
        series = {}
        for s in syms:
            niv = macro_niv[s]
            base = next((x for x in niv if x), None)
            series[s] = [(x / base - 1) * 100 if x and base else None for x in niv]
        graficos[nome] = series
    di_ini = [next((x for x in macro_niv[s] if x is not None), None) for s in DI_VERTICES]
    di_fim = [next((x for x in reversed(macro_niv[s]) if x is not None), None) for s in DI_VERTICES]
    incl = [(a - c) * 100 if a is not None and c is not None else None
            for a, c in zip(macro_niv["DI1F33"], macro_niv["DI1F27"])]

    # correlacao de retornos de 1 min com o WIN (DI: variacao da taxa), contemporanea e com 1 min de antecedencia
    gm = Grade(t0, t1, 60_000)
    win_min = gm.ultimo(q("SELECT ts_ms, mid FROM snapshots WHERE symbol='WIN$' AND spread > 0 "
                          "AND ts_ms BETWEEN ? AND ? ORDER BY ts_ms", t0, t1))
    rw = np.diff(np.log(np.array([x or np.nan for x in win_min], dtype=float)))
    correl = []
    for s in CORREL:
        niv = gm.ultimo(por_sym.get(s, []) if b <= 60_000 else
                        q("SELECT ts_ms, mid FROM macro_cotacoes WHERE symbol=? AND ts_ms BETWEEN ? AND ? "
                          "ORDER BY ts_ms", s, t0, t1), semente.get(s))
        x = np.array([v if v else np.nan for v in niv], dtype=float)
        rx = np.diff(x) if s.startswith("DI1") else np.diff(np.log(x))
        ok = ~np.isnan(rw) & ~np.isnan(rx)
        cont = np.corrcoef(rw[ok], rx[ok])[0, 1] if ok.sum() >= 10 and np.std(rx[ok]) > 0 else None
        ok2 = ~np.isnan(rw[1:]) & ~np.isnan(rx[:-1])
        lead = (np.corrcoef(rw[1:][ok2], rx[:-1][ok2])[0, 1]
                if ok2.sum() >= 10 and np.std(rx[:-1][ok2]) > 0 else None)
        correl.append(dict(symbol=s, corr=limpo(cont), lead=limpo(lead), n=int(ok.sum())))

    be = breakeven_intradia(con, t1, macro_niv, g.n)

    return dict(
        agora=agora / 1000, t0=t0 / 1000, t1=t1 / 1000, bucket_s=b / 1000, tempos=g.tempos(),
        status=status, db_mb=db_mb, regime=regime(con, t1),
        win=win, bova=bova,
        opcoes=dict(vencs=vencs, atm=atm, rr25=rr, fluxo_call=list(np.cumsum(fc)), fluxo_put=list(np.cumsum(fp)),
                    tiles=tiles, smile=smile),
        macro=dict(graficos=graficos, di=dict(vertices=DI_VERTICES, inicio=di_ini, fim=di_fim),
                   inclinacao=incl, correl=correl, breakeven=be,
                   ultimo={s: next((x for x in reversed(macro_niv[s]) if x is not None), None) for s in todos}),
    )


def parado_ha(con, symbol, janela=900):
    """Segundos desde que o mid do ultimo snapshot de `symbol` esta igual (olhando as ultimas `janela` linhas).
    Preco do WIN parado em pregao = sem conexao com o servidor (conexao.py, lacunas.py). None se nao ha dados."""
    linhas = con.execute("SELECT ts_ms, mid FROM snapshots WHERE symbol=? ORDER BY ts_ms DESC LIMIT ?",
                         (symbol, janela)).fetchall()
    if not linhas:
        return None
    t_ult, mid_ult = linhas[0]
    for ts, mid in linhas:
        if mid != mid_ult:
            return (t_ult - ts) / 1000
    return (t_ult - linhas[-1][0]) / 1000


def breakeven_intradia(con, t1, macro_niv, n):
    """Inflacao implicita DI x DAP por balde da janela, para cada DAP de BREAKEVEN_DAP, mais a variacao
    no dia (contra o primeiro valor desde as 9h) e o fechamento ANBIMA anterior no mesmo prazo."""
    ref = datetime.fromtimestamp(t1 / 1000, tz=timezone.utc).date()
    t_dia = int(datetime(ref.year, ref.month, ref.day, INICIO_PREGAO_H, tzinfo=timezone.utc).timestamp() * 1000)
    abertura = {s: m for s, m, _ in con.execute(
        f"SELECT symbol, mid, min(ts_ms) FROM macro_cotacoes WHERE symbol IN ({','.join('?' * (len(DI_VERTICES) + len(BREAKEVEN_DAP)))}) "
        "AND ts_ms BETWEEN ? AND ? AND mid IS NOT NULL GROUP BY symbol", (*DI_VERTICES, *BREAKEVEN_DAP, t_dia, t1))}
    try:
        anb = con.execute("SELECT data FROM anbima_ettj WHERE data < ? ORDER BY data DESC LIMIT 1",
                          (ref.isoformat(),)).fetchone()
        curva_anb = con.execute("SELECT vertice_du, ettj_pre, ettj_ipca FROM anbima_ettj WHERE data=?",
                                (anb[0],)).fetchall() if anb else []
    except sqlite3.OperationalError:
        anb, curva_anb = None, []
    out = {}
    for dap in BREAKEVEN_DAP:
        serie = []
        for i in range(n):
            taxas = {s: macro_niv[s][i] for s in DI_VERTICES}
            serie.append(curvas.breakeven_dap(ref, taxas, dap, macro_niv[dap][i])[0])
        agora, di_agora, du = curvas.breakeven_dap(ref, {s: macro_niv[s][-1] for s in DI_VERTICES}, dap,
                                                   macro_niv[dap][-1])
        abre = curvas.breakeven_dap(ref, {s: abertura.get(s) for s in DI_VERTICES}, dap, abertura.get(dap))[0]
        anb_be = None
        if curva_anb and du:
            pre = curvas.interp_flat_forward([r[0] for r in curva_anb if r[1]], [r[1] for r in curva_anb if r[1]], du)
            ipca = curvas.interp_flat_forward([r[0] for r in curva_anb if r[2]], [r[2] for r in curva_anb if r[2]], du)
            anb_be = curvas.breakeven(pre, ipca)
        ini = next((x for x in serie if x is not None), None)
        out[dap] = dict(serie=serie, vencimento=str(curvas.vencimento(dap)), du=du, dap=macro_niv[dap][-1],
                        di=di_agora, agora=agora, inicio_janela=ini, abertura_dia=abre,
                        var_dia=(agora - abre) * 100 if agora is not None and abre is not None else None,
                        anbima=anb_be, anbima_data=anb[0] if anb else None)
    return out


def inflacao_anbima(db_path):
    """Curva de inflacao implicita da ANBIMA (coletor_anbima.py): ultimo dia, ~1 semana e ~1 mes antes;
    destaques em 1/2/5 anos e as NTN-B do ultimo dia (taxa indicativa e variacao no dia)."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='anbima_ettj'").fetchone():
            return None
        datas = [r[0] for r in con.execute("SELECT DISTINCT data FROM anbima_ettj ORDER BY data")]
        if not datas:
            return None
        d0 = date.fromisoformat(datas[-1])
        antes = lambda dias: max((x for x in datas if x <= (d0 - timedelta(days=dias)).isoformat()), default=None)
        refs = [("ultimo", datas[-1]), ("anterior", datas[-2] if len(datas) > 1 else None),
                ("semana", antes(7)), ("mes", antes(28) or (datas[0] if datas[0] != datas[-1] else None))]
        curvas_d = {}
        for nome, d in refs:
            if d:
                curvas_d[nome] = dict(data=d, pontos={du: ii for du, ii in con.execute(
                    "SELECT vertice_du, inflacao_implicita FROM anbima_ettj WHERE data=? "
                    "AND inflacao_implicita IS NOT NULL", (d,))})
        vertices = sorted(curvas_d["ultimo"]["pontos"])
        series = {k: dict(data=v["data"], valores=[v["pontos"].get(du) for du in vertices]) for k, v in curvas_d.items()}
        destaques = []
        for du, rot in ((252, "1 ano"), (504, "2 anos"), (1260, "5 anos")):
            val = lambda k: curvas_d.get(k, {}).get("pontos", {}).get(du)
            v = val("ultimo")
            destaques.append(dict(prazo=rot, du=du, valor=v,
                                  var_dia=(v - val("anterior")) * 100 if v is not None and val("anterior") is not None else None,
                                  var_semana=(v - val("semana")) * 100 if v is not None and val("semana") is not None else None))
        ntnb = []
        try:
            dt = con.execute("SELECT max(data) FROM anbima_titulos").fetchone()[0]
            dt_ant = con.execute("SELECT max(data) FROM anbima_titulos WHERE data < ?", (dt,)).fetchone()[0]
            ant = dict(con.execute("SELECT vencimento, tx_indicativa FROM anbima_titulos WHERE titulo='NTN-B' AND data=?",
                                   (dt_ant,)).fetchall())
            for venc, tx in con.execute("SELECT vencimento, tx_indicativa FROM anbima_titulos WHERE titulo='NTN-B' "
                                        "AND data=? ORDER BY vencimento", (dt,)):
                ntnb.append(dict(vencimento=venc, taxa=tx,
                                 var_dia=(tx - ant[venc]) * 100 if tx is not None and ant.get(venc) is not None else None))
        except sqlite3.OperationalError:
            dt = None
        return dict(data=datas[-1], vertices_du=vertices, anos=[round(du / 252, 2) for du in vertices],
                    series=series, destaques=destaques, ntnb=ntnb, ntnb_data=dt)
    finally:
        con.close()


def regime(con, t1):
    """Regime do WIN no dia de t1 (tabela regime_live, do coletor_regime.py): estado atual e a serie de
    oscilacao por hora em pontos - realizada, normal do horario e a que o modelo previu 1 hora antes."""
    try:
        inicio = t1 - t1 % 86400_000
        rows = con.execute("SELECT * FROM regime_live WHERE ts_ms BETWEEN ? AND ? ORDER BY ts_ms",
                           (inicio, t1)).fetchall()
        cols = [c[1] for c in con.execute("PRAGMA table_info(regime_live)")]
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    df = [dict(zip(cols, r)) for r in rows]
    atual = df[-1] | {"alertas": json.loads(df[-1]["alertas"] or "[]")}
    pts = lambda rv, p: rv / 100 * p if rv is not None and p else None
    prev_por_ts = {r["ts_ms"] + 3600_000: pts(r["rv_prev_1h"], r["preco"]) for r in df}
    return dict(
        atual=atual,
        t=[r["ts_ms"] / 1000 for r in df],
        realizada=[pts(r["rv_60"], r["preco"]) for r in df],
        normal=[pts(r["rv_norm"], r["preco"]) for r in df],
        prevista=[prev_por_ts.get(r["ts_ms"]) for r in df],
    )


def json_limpo(o):
    if isinstance(o, dict):
        return {k: json_limpo(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [json_limpo(v) for v in o]
    return limpo(o)


class App:
    def __init__(self, db):
        self.db = db
        self.cache = {}
        self.lock = threading.Lock()
        self.lock_players = threading.Lock()  # a consulta da fita e longa: nao pode segurar os outros endpoints
        self.lock_leiloes = threading.Lock()
        self.lock_v2 = threading.Lock()       # endpoints do painel novo (/api/resumo, /api/correlacoes, ...)
        self.graf = gq.Grafico()

    def v2(self, nome, chave, calculo, limpar=True):
        """JSON dos endpoints do painel novo (painel_v2.py), com cache proprio: `nome` decide o tempo
        (CACHE_V2_S) e `calculo` recebe a conexao somente leitura. `limpar=False` pula o json_limpo
        recursivo (o estado do cockpit v3 ja vem limpo do atualizador e o payload e maior)."""
        with self.lock_v2:
            hit = self.cache.get(chave)
            if hit and time.time() - hit[0] < CACHE_V2_S[nome]:
                return hit[1]
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
            try:
                corpo = json.dumps(json_limpo(calculo(con)) if limpar else calculo(con),
                                   ensure_ascii=False).encode()
            finally:
                con.close()
            self.cache[chave] = (time.time(), corpo)
            return corpo

    def grafico(self, tf, dia, ativo="WIN"):
        """JSON do /api/grafico; dia None = pregao do ultimo dado do ativo (snapshots do WIN, macro do WDO)."""
        with self.lock:
            chave = ("g", tf, dia, ativo)
            hit = self.cache.get(chave)
            if hit and time.time() - hit[0] < CACHE_S:
                return hit[1]
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
            try:
                agora = agora_servidor_ms()
                if dia is None:
                    cfg = gq.ATIVOS[ativo]
                    ref = con.execute(f"SELECT max(ts_ms) FROM {cfg['tabela']} WHERE symbol=?",
                                      (cfg["simbolo"],)).fetchone()[0] or agora
                    dia_ms = ref - ref % 86400_000
                else:
                    dia_ms = int(datetime.fromisoformat(dia).replace(tzinfo=timezone.utc).timestamp() * 1000)
                r = self.graf.montar(con, dia_ms, tf, agora - agora % 86400_000, ativo)
                corpo = json.dumps(json_limpo(r), ensure_ascii=False).encode()
            finally:
                con.close()
            self.cache[chave] = (time.time(), corpo)
            return corpo

    def players(self, dia, ativo=None):
        """JSON do /api/players (cache curto: o saldo do Tryd muda a cada 10 s)."""
        with self.lock_players:
            chave = ("p", dia, ativo)
            hit = self.cache.get(chave)
            if hit and time.time() - hit[0] < CACHE_PLAYERS_S:
                return hit[1]
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
            try:
                corpo = json.dumps(json_limpo(players.montar(con, dia, ativo)), ensure_ascii=False).encode()
            finally:
                con.close()
            self.cache[chave] = (time.time(), corpo)
            return corpo

    def leiloes(self, dia):
        """JSON do /api/leiloes (dia = 'AAAA-MM-DD' ou None para o ultimo leilao)."""
        with self.lock_leiloes:
            chave = ("l", dia)
            hit = self.cache.get(chave)
            if hit and time.time() - hit[0] < CACHE_LEILOES_S:
                return hit[1]
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
            try:
                corpo = json.dumps(json_limpo(leiloes.montar(con, dia)), ensure_ascii=False).encode()
            finally:
                con.close()
            self.cache[chave] = (time.time(), corpo)
            return corpo

    def obter(self, janela):
        with self.lock:
            hit = self.cache.get(janela)
            if hit and time.time() - hit[0] < CACHE_S:
                return hit[1]
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
            try:
                corpo = json.dumps(json_limpo(dados(con, janela)), ensure_ascii=False).encode()
            finally:
                con.close()
            self.cache[janela] = (time.time(), corpo)
            return corpo


def opcoes_manual_ultimo(db_path, subjacente="BOVA11"):
    """Ultima captura salva de opcoes_manual (colada no dashboard): resumo por vencimento + series."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        ts = con.execute("SELECT max(capturado_em) FROM opcoes_manual_resumo WHERE subjacente=?",
                         (subjacente,)).fetchone()[0]
        if not ts:
            return None
        resumo = [dict(vencimento=r[0], atm_iv=r[1], rr25=r[2], strike_ima=r[3], concentracao_ima=r[4],
                       suporte=r[5], resistencia=r[6])
                 for r in con.execute("SELECT vencimento, atm_iv, rr25, strike_ima, concentracao_ima, "
                                      "suporte, resistencia FROM opcoes_manual_resumo WHERE capturado_em=? "
                                      "AND subjacente=? ORDER BY vencimento", (ts, subjacente))]
        series = [dict(vencimento=r[0], tipo=r[1], strike=r[2], coberto=r[3], travado=r[4], descoberto=r[5])
                 for r in con.execute("SELECT vencimento, tipo, strike, coberto, travado, descoberto "
                                      "FROM opcoes_manual_series WHERE capturado_em=? AND subjacente=?",
                                      (ts, subjacente))]
    finally:
        con.close()
    return dict(capturado_em=ts, resumo=resumo, series=series, fonte="manual")


def resumo_da_faixa(series):
    """strike_ima, concentracao_ima, suporte e resistencia de um vencimento, so com `series` (dicts com tipo, strike,
    coberto, travado, descoberto). Imã = strike de maior posicao total (call + put); concentracao = imã / 2o maior;
    suporte/resistencia = strike de maior posicao a descoberto em put/call. Sem dado: None."""
    total, desc = {}, {"P": {}, "C": {}}
    for r in series:
        k = r["strike"]
        total[k] = total.get(k, 0.0) + sum(r.get(c) or 0.0 for c in ("coberto", "travado", "descoberto"))
        if r["tipo"] in desc and r.get("descoberto"):
            desc[r["tipo"]][k] = desc[r["tipo"]].get(k, 0.0) + r["descoberto"]
    ima = max(total, key=total.get) if total and max(total.values()) > 0 else None
    seg = max((v for k, v in total.items() if k != ima), default=0.0)
    return dict(strike_ima=ima, concentracao_ima=total[ima] / seg if ima is not None and seg else None,
                suporte=max(desc["P"], key=desc["P"].get) if desc["P"] else None,
                resistencia=max(desc["C"], key=desc["C"].get) if desc["C"] else None)


def posicoes_b3_ultimo(db_path, subjacente="BOVA11", n_venc=4, faixa=0.15, dias=70):
    """Ultima sessao baixada da B3 por posicoes_b3_csv.py, no mesmo formato de opcoes_manual_ultimo.
    A B3 traz todas as series (~30 vencimentos): devolve os n_venc vencimentos com mais posicao em
    aberto nos proximos `dias` dias e so strikes a +-faixa do spot. O imã, a concentracao e o suporte/resistencia
    sao recalculados so com os strikes da faixa (resumo_da_faixa): na B3 ha series longe do dinheiro com posicao
    absurda (3/11/2026: BOVAK205W4 e BOVAW205W4 com exatamente 11.000.000 a descoberto, sem negocio), que viravam
    o imã de um vencimento em que a posicao real nao passa de 25 mil contratos."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='b3_posicoes_resumo'").fetchone():
            return None
        r = con.execute("SELECT sessao, capturado_em, spot FROM b3_posicoes_resumo WHERE subjacente=? "
                        "ORDER BY sessao DESC LIMIT 1", (subjacente,)).fetchone()
        if not r:
            return None
        sessao, cap, spot = r
        limite = (date.fromisoformat(sessao) + timedelta(days=dias)).isoformat()
        resumo = [dict(vencimento=r[0], atm_iv=r[1], rr25=r[2], strike_ima=r[3], concentracao_ima=r[4],
                       suporte=r[5], resistencia=r[6])
                  for r in con.execute("SELECT vencimento, atm_iv, rr25, strike_ima, concentracao_ima, suporte, "
                                       "resistencia FROM b3_posicoes_resumo WHERE sessao=? AND subjacente=? "
                                       "AND vencimento>? AND vencimento<=? "
                                       "ORDER BY coalesce(oi_call,0)+coalesce(oi_put,0) DESC LIMIT ?",
                                       (sessao, subjacente, sessao, limite, n_venc))]
        resumo.sort(key=lambda x: x["vencimento"])
        vencs = [x["vencimento"] for x in resumo]
        k_min, k_max = (spot * (1 - faixa), spot * (1 + faixa)) if spot else (0, 1e18)
        series = [dict(vencimento=r[0], tipo=r[1], strike=r[2], coberto=r[3], travado=r[4], descoberto=r[5])
                  for r in con.execute("SELECT vencimento, tipo, strike, coberto, travado, descoberto "
                                       "FROM b3_posicoes_series WHERE sessao=? AND subjacente=? "
                                       f"AND vencimento IN ({','.join('?' * len(vencs))}) AND strike BETWEEN ? AND ?",
                                       (sessao, subjacente, *vencs, k_min, k_max))] if vencs else []
        for x in resumo:  # a maior serie FORA da faixa, para a pagina avisar o que foi deixado de lado
            f = con.execute("SELECT strike, tipo, symbol, coalesce(total_pos,0) FROM b3_posicoes_series WHERE sessao=? "
                            "AND subjacente=? AND vencimento=? AND (strike<? OR strike>?) ORDER BY 4 DESC LIMIT 1",
                            (sessao, subjacente, x["vencimento"], k_min, k_max)).fetchone()
            x["fora_faixa"] = dict(strike=f[0], tipo=f[1], symbol=f[2], total=f[3]) if f and f[3] else None
    finally:
        con.close()
    for x in resumo:
        x.update(resumo_da_faixa([r for r in series if r["vencimento"] == x["vencimento"]]))
    return dict(capturado_em=cap, sessao=sessao, spot=spot, faixa=faixa, resumo=resumo, series=series, fonte="b3")


def posicao_aberta(db_path, subjacente="BOVA11", fonte=None):
    """O mais recente (por capturado_em) entre a colagem manual e o download da B3; fonte forca um dos dois."""
    def seguro(f):
        try:
            return f(db_path, subjacente)
        except sqlite3.OperationalError:  # tabela ainda nao criada
            return None
    manual = seguro(opcoes_manual_ultimo) if fonte in (None, "manual") else None
    b3 = seguro(posicoes_b3_ultimo) if fonte in (None, "b3") else None
    cands = [x for x in (manual, b3) if x and x.get("resumo")]
    return max(cands, key=lambda x: x["capturado_em"]) if cands else (manual or b3)


def tesouro_breakeven(db_path):
    """Inflacao implicita do Tesouro Direto (Prefixado vs IPCA+) mais expectativas do Focus.
    
    Retorna:
        {
            "data_tesouro": "2026-10-25",
            "pares": [
                {
                    "safra": 2029,
                    "venc_pre": "2029-01-01",
                    "venc_ipca": "2029-05-15",
                    "taxa_pre": 12.64,
                    "taxa_ipca": 6.77,
                    "breakeven": 5.50,
                    "diferenca_dias": 134,
                    "focus_mediana": 4.32,  # média dos anos até vencimento quando disponível
                    "leitura": "Prefixado favorecido (Focus abaixo do breakeven)"
                },
                ...
            ],
            "focus": {
                "data": "2026-10-16",
                "anos": {2026: {"mediana": 5.22, "top5": 5.30}, 2027: {"mediana": 4.32, ...}, ...}
            },
            "metas": {"meta": 3.0, "teto": 4.5}
        }
    """
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        # Buscar ultimo dia com taxas do Tesouro
        ult_tesouro = con.execute("SELECT data FROM tesouro_taxas ORDER BY data DESC LIMIT 1").fetchone()
        if not ult_tesouro:
            return None
        
        data_tesouro = ult_tesouro[0]
        
        # Buscar titulos do ultimo dia
        titulos = [
            dict(tipo_titulo=r[0], vencimento=r[1], taxa_compra=r[2], taxa_venda=r[3])
            for r in con.execute(
                "SELECT tipo_titulo, vencimento, taxa_compra, taxa_venda FROM tesouro_taxas WHERE data=?",
                (data_tesouro,)
            )
        ]
        
        if not titulos:
            return None
        
        # Parear e calcular breakeven
        pares = curvas.parear_vencimentos_tesouro(titulos)
        
        # Buscar expectativas do Focus (ultima data disponivel)
        ult_focus = con.execute("SELECT data FROM focus_ipca ORDER BY data DESC LIMIT 1").fetchone()
        focus_data = None
        focus_anos = {}
        
        if ult_focus:
            focus_data = ult_focus[0]
            for r in con.execute(
                "SELECT data_ref, mediana, media, top5, minimo, maximo FROM focus_ipca WHERE data=? ORDER BY data_ref",
                (focus_data,)
            ):
                focus_anos[r[0]] = {
                    "mediana": r[1],
                    "media": r[2],
                    "top5": r[3],
                    "minimo": r[4],
                    "maximo": r[5],
                }
        
        # Enriquecer pares com dados do Focus
        from datetime import date as dt
        hj = dt.today()
        
        for par in pares:
            safra = par["safra"]
            anos_ate = list(range(hj.year, safra + 1))
            
            # Média dos anos até o vencimento quando houver projeção
            medianas = [focus_anos[a]["mediana"] for a in anos_ate if a in focus_anos and focus_anos[a]["mediana"] is not None]
            
            if medianas:
                par["focus_mediana"] = sum(medianas) / len(medianas)
                par["focus_anos"] = anos_ate
                
                # Leitura: Prefixado vence se IPCA médio ficar abaixo do breakeven; IPCA+ vence se ficar acima
                be = par["breakeven"]
                fm = par["focus_mediana"]
                if fm < be:
                    par["leitura"] = f"Prefixado favorecido (Focus {fm:.2f}% < breakeven {be:.2f}%)"
                elif fm > be:
                    par["leitura"] = f"IPCA+ favorecido (Focus {fm:.2f}% > breakeven {be:.2f}%)"
                else:
                    par["leitura"] = f"Neutro (Focus = breakeven {be:.2f}%)"
            else:
                par["focus_mediana"] = None
                par["focus_anos"] = None
                par["leitura"] = "Sem projeção do Focus disponível"
        
        return {
            "data_tesouro": data_tesouro,
            "pares": pares,
            "focus": {
                "data": focus_data,
                "anos": focus_anos,
            },
            "metas": {"meta": 3.0, "teto": 4.5}
        }
    
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


DI_LEILAO = ("DI1F27", "DI1F28", "DI1F29", "DI1F31", "DI1F33", "DI1F35")


def di_no_retorno(con, dia, retorno, over):
    """DI interpolado (flat-forward, curvas.py) na data de recompra de uma compromissada, com a curva das 12:30 do
    dia do leilao (ultima barra de 1 min ou cotacao ao vivo ate o fim das propostas) e a Selic over como vertice
    de 1 dia util. None se nao houver DI1 no dia (as barras de DI comecam em jan/2026)."""
    a = int(datetime.fromisoformat(f"{dia} 09:00").replace(tzinfo=timezone.utc).timestamp() * 1000)
    b = a + int(3.5 * 3600_000)  # 12:30
    prazos, taxas = [], []
    for sym in DI_LEILAO:
        r = (con.execute("SELECT close FROM barras_1m WHERE symbol=? AND ts_ms BETWEEN ? AND ? ORDER BY ts_ms DESC "
                         "LIMIT 1", (sym, a, b)).fetchone() or
             con.execute("SELECT mid FROM macro_cotacoes WHERE symbol=? AND ts_ms BETWEEN ? AND ? ORDER BY ts_ms DESC "
                         "LIMIT 1", (sym, a, b)).fetchone())
        if r and r[0]:
            prazos.append(curvas.du(date.fromisoformat(dia), curvas.vencimento(sym)))
            taxas.append(r[0])
    if not taxas:
        return None
    if over:
        prazos.append(1)
        taxas.append(over)
    return curvas.interp_flat_forward(prazos, taxas, curvas.du(date.fromisoformat(dia), date.fromisoformat(retorno)))


def liquidez_bc(db_path, n=120):
    """Leiloes de compromissadas do BC (coletor_bcb.py): volume absorvido no Tomador (overnight, so dealers), taxa
    do Tomador contra a meta - 0,10 e taxa de corte da compromissada 1047 (% da Selic) com a taxa efetiva."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='bcb_compromissadas'").fetchone():
            return {"vazio": True}
        selic = {d: (m, o) for d, m, o in con.execute("SELECT data, meta, over_aa FROM bcb_selic")}
        # Tomador: soma dos leiloes do dia (as vezes ha extras alem do das 09:00); taxa media ponderada
        tom = con.execute("SELECT data, sum(volume_mil) / 1e6, sum(taxa_corte * volume_mil) / sum(volume_mil), "
                          "count(*), max(prazo_dc) FROM bcb_compromissadas WHERE tipo='Tomador' AND volume_mil > 0 "
                          "GROUP BY data ORDER BY data").fetchall()
        c47 = con.execute("SELECT data, taxa_corte, volume_mil / 1e6, prazo_dc, percentual_corte, comunicado, "
                          "data_retorno FROM bcb_compromissadas WHERE tipo LIKE 'Compromissada%' AND volume_mil > 0 "
                          "AND taxa_corte > 0 ORDER BY data, hora").fetchall()
        over_em = lambda d: next((selic[x][1] for x in sorted(selic, reverse=True) if x <= d and selic[x][1]), None)
        # taxa efetiva da 1047 (% a.a.) = percentual aplicado ao fator diario da Selic over, anualizado
        efetiva = lambda pct, ov: ((1 + ((1 + ov / 100) ** (1 / 252) - 1) * pct / 100) ** 252 - 1) * 100 if ov else None
        rec = [dict(data=x[0], pct_selic=x[1], prazo_dc=x[3], retorno=x[6], over=over_em(x[0]),
                    efetiva=efetiva(x[1], over_em(x[0])), di=di_no_retorno(con, x[0], x[6], over_em(x[0])))
               for x in c47[-n:]]
    finally:
        con.close()
    if not tom:
        return {"vazio": True}
    out = {"vazio": False}

    vols = np.array([t[1] for t in tom])
    d, vol, taxa, nl, prazo = tom[-1]
    base = vols[-61:-1]  # 60 pregoes anteriores
    meta = selic.get(d, (None, None))[0]
    out["tomador"] = dict(
        data=d, volume_bi=vol, var_bi=vol - vols[-2] if len(vols) > 1 else None, n_leiloes=nl, prazo_dc=prazo,
        z60=float((vol - base.mean()) / base.std()) if len(base) >= 20 and base.std() > 0 else None,
        media60_bi=float(base.mean()) if len(base) else None, taxa=taxa, meta=meta,
        desvio_bps=round((taxa - (meta - 0.10)) * 100, 1) if meta is not None else None)
    out["serie_tomador"] = [dict(data=t[0], volume_bi=t[1]) for t in tom[-n:]]

    if c47:
        d, pct, vol, prazo, rateio, com, retorno = c47[-1]
        ult = rec[-1]
        over, ef, di = ult["over"], ult["efetiva"], ult["di"]
        lim = (date.fromisoformat(d) - timedelta(days=30)).isoformat()
        ant30 = [x[1] for x in c47[:-1] if x[0] >= lim and x[3] == prazo]
        hist = [x[1] for x in c47[-251:-1] if x[3] == prazo]
        out["c1047"] = dict(
            data=d, pct_selic=pct, volume_bi=vol, prazo_dc=prazo, rateio=rateio or None, comunicado=com,
            over=over, efetiva_aa=ef, spread_bps=(ef - over) * 100 if ef is not None else None, retorno=retorno,
            di_retorno=di, spread_di_bps=(ef - di) * 100 if ef is not None and di is not None else None,
            min30=min(ant30) if ant30 else None, max30=max(ant30) if ant30 else None,
            minima30=bool(ant30) and pct < min(ant30), maxima30=bool(ant30) and pct > max(ant30),
            pctil=float(np.mean(np.array(hist) < pct) * 100) if hist else None, n_hist=len(hist))
        out["serie_1047"] = [dict(r, spread_di_bps=(r["efetiva"] - r["di"]) * 100
                                  if r["efetiva"] is not None and r["di"] is not None else None) for r in rec]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(AQUI / "dados" / "book.db"))
    ap.add_argument("--porta", type=int, default=8050)
    ap.add_argument("--host", default="127.0.0.1", help="enderecos de escuta, separados por virgula; para acesso remoto inclua o IP do Tailscale (100.x.y.z), nunca 0.0.0.0: a pagina nao tem senha e o POST /api/opcoes-manual grava no banco")
    args = ap.parse_args()
    desempenho.sem_modo_eficiencia()  # o vigia sobe o dashboard sem janela: no modo de eficiencia ficava ~5x mais lento
    app = App(Path(args.db).resolve())

    class H(BaseHTTPRequestHandler):
        disable_nagle_algorithm = True   # sem isso o TCP segura o corpo ~15 ms (Nagle + ACK atrasado)

        def log_message(self, *a):
            pass

        def enviar(self, codigo, corpo, tipo):
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Accept-Encoding")
            # gzip: o JSON do /api/dados (~220 KB) e do /api/players (~120 KB) cai para ~10-20% pelo Tailscale/4G
            if len(corpo) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                corpo = gzip.compress(corpo, 5)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                self.enviar(200, (AQUI / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/grafico":
                self.enviar(200, (AQUI / "grafico.html").read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/grafico":
                q = parse_qs(u.query)
                tf, dia, ativo = q.get("tf", ["5"])[0], q.get("dia", [None])[0], q.get("ativo", ["WIN"])[0]
                if (tf not in ("1", "5", "15") or ativo not in gq.ATIVOS
                        or (dia is not None and not (len(dia) == 10 and dia[4] == dia[7] == "-"))):
                    return self.enviar(400, b'{"erro":"tf (1|5|15), ativo (WIN|WDO) ou dia (AAAA-MM-DD) invalido"}',
                                       "application/json")
                try:
                    self.enviar(200, app.grafico(int(tf), dia, ativo), "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/players":
                self.enviar(200, (AQUI / "players.html").read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/players":
                qs = parse_qs(u.query)
                dia, ativo = qs.get("dia", [None])[0], qs.get("ativo", [None])[0] or None
                try:
                    idx = None if dia is None else date.fromisoformat(dia).toordinal() - date(1970, 1, 1).toordinal()
                except ValueError:
                    return self.enviar(400, b'{"erro":"dia (AAAA-MM-DD) invalido"}', "application/json")
                if ativo is not None and not re.fullmatch(r"[A-Z0-9]{4,8}", ativo):
                    return self.enviar(400, b'{"erro":"ativo invalido (ex.: WINZ26, PETR4)"}', "application/json")
                try:
                    self.enviar(200, app.players(idx, ativo), "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/dolar":
                self.enviar(200, (AQUI / "dolar.html").read_bytes(), "text/html; charset=utf-8")
            elif u.path == "/api/dolar":
                janela = parse_qs(u.query).get("janela", ["5"])[0]
                if janela not in [str(j) for j in painel_dolar.JANELAS]:
                    return self.enviar(400, b'{"erro":"janela invalida (5|15|60)"}', "application/json")
                try:
                    self.enviar(200, app.v2("dolar", ("dolar", janela),
                                            lambda con: painel_dolar.dolar(con, int(janela))),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/leiloes":
                self.enviar(200, (AQUI / "leiloes.html").read_bytes(), "text/html; charset=utf-8")
            elif u.path in ("/v2", "/v2/correlacoes", "/v2/fluxo"):
                # painel novo (ESPEC secao 10): as paginas ficam prontas na etapa D; enquanto nao existirem, 404
                arq = {"/v2": "v2_resumo.html", "/v2/correlacoes": "v2_correlacoes.html",
                       "/v2/fluxo": "v2_fluxo.html"}[u.path]
                try:
                    self.enviar(200, (AQUI / arq).read_bytes(), "text/html; charset=utf-8")
                except FileNotFoundError:
                    self.enviar(404, b"nao encontrado", "text/plain")
            elif u.path == "/v3":
                try:
                    self.enviar(200, (AQUI / "v3_cockpit.html").read_bytes(), "text/html; charset=utf-8")
                except FileNotFoundError:
                    self.enviar(404, b"nao encontrado", "text/plain")
            elif u.path == "/api/v3/cockpit":
                try:
                    self.enviar(200, app.v2("cockpit_v3", ("v3", "cockpit"),
                                            lambda con: painel_v3.cockpit(con), limpar=False),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/v3/regioes":
                q = parse_qs(u.query)
                try:
                    ativo = painel_v3.normalizar_ativo(q.get("ativo", ["WIN$"])[0])
                    horizonte = painel_v3.normalizar_horizonte(q.get("horizonte", ["DAYTRADE"])[0])
                except ValueError:
                    return self.enviar(400, b'{"erro":"ativo (WIN$|WDO$|BOVA11) ou horizonte '
                                            b'(DAYTRADE|SWING) invalido"}', "application/json")
                try:
                    self.enviar(200, app.v2("regioes_v3", ("v3", "regioes", ativo, horizonte),
                                            lambda con: painel_v3.regioes(con, ativo, horizonte),
                                            limpar=False),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/v3/opcoes_estruturas":
                ativo = parse_qs(u.query).get("ativo", ["BOVA11"])[0]
                if str(ativo).upper() != "BOVA11":
                    return self.enviar(400, b'{"erro":"ativo invalido (BOVA11)"}', "application/json")
                try:
                    self.enviar(200, app.v2("opcoes_v3", ("v3", "opcoes", "BOVA11"),
                                            lambda con: painel_v3.opcoes_estruturas(con, "BOVA11"),
                                            limpar=False),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/v3/saude":
                try:
                    self.enviar(200, app.v2("saude", ("v2", "saude"),
                                            lambda con: monitor_saude.saude_api(con)),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path.startswith("/estatico/"):
                nome = u.path[len("/estatico/"):]
                if nome not in ESTATICOS:  # so os nomes da lista fixa: nada de caminho vindo do pedido
                    return self.enviar(404, b"nao encontrado", "text/plain")
                try:
                    self.enviar(200, (AQUI / "estatico" / nome).read_bytes(), ESTATICOS[nome])
                except FileNotFoundError:
                    self.enviar(404, b"nao encontrado", "text/plain")
            elif u.path == "/api/leiloes":
                dia = parse_qs(u.query).get("dia", [None])[0]
                try:
                    if dia is not None:
                        date.fromisoformat(dia)
                except ValueError:
                    return self.enviar(400, b'{"erro":"dia (AAAA-MM-DD) invalido"}', "application/json")
                try:
                    self.enviar(200, app.leiloes(dia), "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/resumo":
                try:
                    self.enviar(200, app.v2("resumo", ("v2", "resumo"),
                                            lambda con: painel_v2.resumo_api(con, agora_servidor_ms())),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/correlacoes":
                q = parse_qs(u.query)
                janela, alvo = q.get("janela", ["3600"])[0], q.get("alvo", ["WIN"])[0]
                if janela not in ("3600", "10800", "pregao") or alvo not in ("WIN", "WDO"):
                    return self.enviar(400, b'{"erro":"janela (3600|10800|pregao) ou alvo (WIN|WDO) invalido"}',
                                       "application/json")
                try:
                    self.enviar(200, app.v2("correlacoes", ("v2", "correlacoes", janela, alvo),
                                            lambda con: painel_v2.correlacoes_api(con, janela, alvo)),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/fluxo":
                qs = parse_qs(u.query)
                dia, ativo = qs.get("dia", [None])[0], qs.get("ativo", [None])[0] or None
                try:
                    idx = (None if dia is None else
                           date.fromisoformat(dia).toordinal() - date(1970, 1, 1).toordinal())
                except ValueError:
                    return self.enviar(400, b'{"erro":"dia (AAAA-MM-DD) invalido"}', "application/json")
                if ativo is not None and not re.fullmatch(r"[A-Z0-9]{4,8}", ativo):
                    return self.enviar(400, b'{"erro":"ativo invalido (ex.: WINZ26, PETR4)"}', "application/json")
                try:
                    self.enviar(200, app.v2("fluxo", ("v2", "fluxo", idx, ativo),
                                            lambda con: painel_v2.fluxo_api(con, idx, ativo)),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/fechamento":
                dia = parse_qs(u.query).get("dia", [None])[0]
                try:
                    idx = (None if dia is None else
                           date.fromisoformat(dia).toordinal() - date(1970, 1, 1).toordinal())
                except ValueError:
                    return self.enviar(400, b'{"erro":"dia (AAAA-MM-DD) invalido"}', "application/json")
                try:
                    self.enviar(200, app.v2("fechamento", ("v2", "fechamento", idx),
                                            lambda con: painel_v2.fechamento_api(con, idx)),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/saude":
                try:
                    self.enviar(200, app.v2("saude", ("v2", "saude"),
                                            lambda con: monitor_saude.saude_api(con)),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/dados":
                janela = parse_qs(u.query).get("janela", ["3600"])[0]
                if janela != "pregao" and not janela.isdigit():
                    return self.enviar(400, b'{"erro":"janela invalida"}', "application/json")
                try:
                    self.enviar(200, app.obter(janela), "application/json; charset=utf-8")
                except Exception as e:  # mostra o erro na pagina em vez de derrubar o servidor
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/inflacao":
                try:
                    self.enviar(200, json.dumps(json_limpo(inflacao_anbima(app.db)), ensure_ascii=False).encode(),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/wyckoff":
                q = parse_qs(u.query)
                ativo, tf = q.get("ativo", ["WIN"])[0], q.get("tf", ["60min"])[0]
                if ativo.upper() not in ("WIN", "WDO", "WIN$", "WDO$", "BOVA11") or tf not in ("15min", "30min", "60min", "D"):
                    return self.enviar(400, b'{"erro":"ativo ou tf invalido"}', "application/json")
                try:
                    # mesmo preset do CLI (WIN$ etc.): defaults < preset do ativo
                    cfg, _ = wyckoff.config_com_preset(ativo)
                    r = wyckoff.painel(app.db, ativo, tf, cfg=cfg)
                    self.enviar(200, json.dumps(json_limpo(r), ensure_ascii=False).encode(),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/opcoes-manual":
                try:
                    fonte = parse_qs(u.query).get("fonte", [None])[0]
                    if fonte not in (None, "manual", "b3"):
                        return self.enviar(400, b'{"erro":"fonte invalida (manual|b3)"}', "application/json")
                    r = posicao_aberta(app.db, fonte=fonte)
                    self.enviar(200, json.dumps(json_limpo(r), ensure_ascii=False).encode(),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/liquidez-bc":
                try:
                    r = liquidez_bc(app.db)
                    self.enviar(200, json.dumps(json_limpo(r), ensure_ascii=False).encode(),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            elif u.path == "/api/tesouro-breakeven":
                try:
                    r = tesouro_breakeven(app.db)
                    self.enviar(200, json.dumps(json_limpo(r), ensure_ascii=False).encode(),
                                "application/json; charset=utf-8")
                except Exception as e:
                    self.enviar(500, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}).encode(),
                                "application/json")
            else:
                self.enviar(404, b"nao encontrado", "text/plain")

        def do_POST(self):
            if self.path != "/api/opcoes-manual":
                return self.enviar(404, b"nao encontrado", "text/plain")
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n <= 0 or n > 2_000_000:
                    raise ValueError("corpo vazio ou grande demais (colou a tabela inteira?)")
                texto = self.rfile.read(n).decode("utf-8")
                df = om.parsear(texto)
                resumos = om.resumo(df)
                db = banco.abrir(app.db, om.SCHEMA)
                try:
                    ts = om.salvar(db, df, resumos)
                finally:
                    db.close()
                self.enviar(200, json.dumps(json_limpo({"capturado_em": ts, "linhas": len(df),
                                                        "resumo": resumos}), ensure_ascii=False).encode(),
                            "application/json; charset=utf-8")
            except Exception as e:
                self.enviar(400, json.dumps({"erro": f"{e.__class__.__name__}: {e}"}, ensure_ascii=False).encode(),
                            "application/json; charset=utf-8")

    srvs = []
    for host in [h.strip() for h in args.host.split(",") if h.strip()]:
        try:  # o IP do Tailscale so existe com ele conectado: sem ele, segue so nos outros enderecos
            srvs.append(ThreadingHTTPServer((host, args.porta), H))
            print(f"Dashboard em http://{host}:{args.porta}  (db {app.db})", flush=True)
        except OSError as e:
            print(f"aviso: nao consegui escutar em {host}:{args.porta} ({e})", flush=True)
    if not srvs:
        raise SystemExit("nenhum endereco de escuta disponivel")
    for srv in srvs[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    srvs[0].serve_forever()


if __name__ == "__main__":
    main()
