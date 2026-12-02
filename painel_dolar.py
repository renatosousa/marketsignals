"""Painel do dolar (/dolar, /api/dolar): junta o que o Tryd entrega do WDO por DDE numa tela so.

  fita      tryd_fita (coletor_tryd)          preco, agressao por minuto e por corretora, agressoes grandes
  book      snapshots + niveis (coletor_book_tryd, sessao '*_tryd')     profundidade e desequilibrio
  ofertas   tryd_ofertas (coletor_book_tryd)  quem esta parado no livro, nos 2 melhores niveis, e as ordens grandes
  saldo     tryd_saldo (coletor_tryd)         posicao do dia por corretora (fonte exata dos totais)
  absorcao  absorcao (absorcao.py)            corretora que segurou a agressao do mercado, e o que o preco fez depois

Limites que a tela precisa mostrar:
  - a fita e uma AMOSTRA: nas rajadas a janela do Tryd (250 linhas) gira mais rapido que a leitura. O `num` anda de 10 em 10 por
    negocio, entao a captura e medida (negocios lidos / esperados) e vai junto com os numeros de agressao;
  - minuto sem negocio lido vira lacuna (None) no grafico, nao linha reta;
  - ordem no livro pode ser cancelada, e corretora nao e tipo de investidor (players.py).

A fita do dia passa de 300 mil linhas: `Fita` guarda o agregado na memoria e le so o que chegou depois (por ts_ms da captura).
Quem chama garante uma execucao por vez (dashboard.App.v2 usa lock).
"""
import re
import sqlite3

import players
from coletor_tryd import ATIVOS
from relogio import local_br_ms

DIA_MS = 86_400_000
SIMBOLO = "WDO$"
JANELAS = (5, 15, 60)          # minutos
GRANDE = 50                    # contratos: menor ordem ou agressao que entra nas listas de grandes
JUNTA_MS = 100                 # negocios seguidos do mesmo agressor com ate isso entre eles = uma agressao
LACUNA_MIN = 3                 # minutos seguidos sem negocio
CORTES, MAX_GRANDES = (50, 100, 200), 60   # cada corte da tela tem as suas ultimas MAX_GRANDES
FOTO_ATUAL_MS = 20_000         # lado do livro sem foto conferida ha mais que isso nao e "agora"
LIMITES_S = {"Fita": (30, 120), "Book": (15, 60), "Ofertas": (30, 120), "Posição": (40, 180)}  # (atrasado, parado)
LADO = {"Comprador": "C", "Vendedor": "V"}


def contrato():
    return next(a for a in ATIVOS if a.startswith("WDO"))


def nome_corretora(s):
    """'003-XP' (janela Ofertas) -> 'XP' (nome da fita e do saldo)."""
    return re.sub(r"^\d+-", "", s or "?")


def hora_ms(h):
    """'11:51:22.591' -> ms do dia; None se nao der para ler."""
    try:
        hh, mm, ss = h.split(":")
        return (int(hh) * 3600 + int(mm) * 60) * 1000 + round(float(ss) * 1000)
    except (AttributeError, ValueError):
        return None


class Fita:
    """Agregado do dia: minutos {min: {...}} e agressoes grandes. `atualizar` le so o que foi capturado depois da ultima vez."""

    def __init__(self, dia, ativo):
        self.dia, self.ativo = dia, ativo
        self.ult_ts, self.ult_num, self.num_min = -1, 0, None
        self.n, self.ultimo, self.ultimo_ms = 0, None, None
        self.minutos, self.grandes, self._corrida = {}, [], None

    def atualizar(self, con):
        for num, ts, hora, qtd, preco, comp, vend, agr in con.execute(
                "SELECT num, ts_ms, hora, qtd, preco, comprador, vendedor, agressor FROM tryd_fita "
                "WHERE dia=? AND ativo=? AND ts_ms>? ORDER BY num", (self.dia, self.ativo, self.ult_ts)).fetchall():
            self.ult_ts = max(self.ult_ts, ts)
            ms = hora_ms(hora)
            if ms is None or not preco or not qtd:
                continue
            self._negocio(num, ms, qtd, preco, comp, vend, agr)
        return self

    def _negocio(self, num, ms, qtd, preco, comp, vend, agr):
        self.n += 1
        self.num_min = num if self.num_min is None else min(self.num_min, num)
        m = self.minutos.setdefault(ms // 60_000, {"n": 0, "c": 0.0, "v": 0.0, "corr": {}, "pas": {}, "fin": 0.0, "vol": 0.0,
                                                   "num": -1, "num_min": num, "num_max": num, "preco": None, "alta": None, "baixa": None, "abre": None})
        m["n"] += 1
        m["num_min"], m["num_max"] = min(m["num_min"], num), max(m["num_max"], num)
        if agr == "Direto":  # negocio combinado fora do livro: conta na captura, nao no preco nem na agressao
            if qtd >= GRANDE:
                self.grandes.append({"ms": ms, "fim": ms, "lado": "D", "corretora": comp, "contra": vend, "qtd": qtd, "n": 1,
                                     "de": preco, "ate": preco})
            return
        if num > m["num"]:
            m["num"], m["preco"] = num, preco
        m["fin"], m["vol"] = m["fin"] + qtd * preco, m["vol"] + qtd
        m["abre"] = preco if m["abre"] is None else m["abre"]
        m["alta"] = preco if m["alta"] is None else max(m["alta"], preco)
        m["baixa"] = preco if m["baixa"] is None else min(m["baixa"], preco)
        if num > self.ult_num:
            self.ult_num, self.ultimo, self.ultimo_ms = num, preco, ms
        lado = LADO.get(agr)
        if lado is None:  # RLP e leilao nao tem agressor
            return
        corr = (comp if lado == "C" else vend) or "?"
        m[lado.lower()] += qtd
        m["corr"].setdefault(corr, [0.0, 0.0])[lado == "V"] += qtd
        m["pas"].setdefault((vend if lado == "C" else comp) or "?", [0.0, 0.0])[lado == "C"] += qtd  # [comprou, vendeu] parado
        r = self._corrida
        if r and r["lado"] == lado and r["corretora"] == corr and 0 <= ms - r["fim"] <= JUNTA_MS:
            r["fim"], r["ate"], r["qtd"], r["n"] = ms, preco, r["qtd"] + qtd, r["n"] + 1
        else:
            if r and r["qtd"] < GRANDE:
                self.grandes.remove(r) if self.grandes[-1] is not r else self.grandes.pop()
            self._corrida = {"ms": ms, "fim": ms, "lado": lado, "corretora": corr, "contra": None, "qtd": qtd, "n": 1,
                             "de": preco, "ate": preco}
            self.grandes.append(self._corrida)

    def captura(self, minutos=None):
        """Fracao dos negocios que a fita leu: no dia, ou so nos minutos dados (cada um medido pelo proprio `num`)."""
        ms = [self.minutos[m] for m in (self.minutos if minutos is None else minutos) if m in self.minutos]
        if not ms:
            return None
        esperado = (max(m["num_max"] for m in ms) - min(m["num_min"] for m in ms)) / 10 + 1
        return min(1.0, sum(m["n"] for m in ms) / esperado)


_FITAS = {}


def fita_do(con, dia, ativo):
    f = _FITAS.get(ativo)
    if f is None or f.dia != dia:
        f = _FITAS[ativo] = Fita(dia, ativo)
    return f.atualizar(con)


def dia_com_dados(con, hoje, ativo):
    for d in range(hoje, hoje - 8, -1):
        if con.execute("SELECT 1 FROM tryd_fita WHERE dia=? AND ativo=? LIMIT 1", (d, ativo)).fetchone():
            return d
    return None


def fechamento_anterior(con, dia, ativo):
    """(preco, dia) do ultimo negocio lido no pregao anterior (nao e o ajuste da B3)."""
    for d in range(dia - 1, dia - 8, -1):
        r = con.execute("SELECT preco FROM tryd_fita WHERE dia=? AND ativo=? AND agressor<>'Direto' ORDER BY num DESC LIMIT 1",
                        (d, ativo)).fetchone()
        if r:
            return r[0], d
    return None, None


def ler_book(con, ini, fim):
    r = con.execute("SELECT ts_ms, sessao, bid, ask, spread, vol_bid_near, vol_ask_near, imbalance_near FROM snapshots "
                    "WHERE symbol=? AND ts_ms>=? AND ts_ms<? AND vol_bid_near IS NOT NULL ORDER BY ts_ms DESC LIMIT 1",
                    (SIMBOLO, ini, fim)).fetchone()
    if not r:
        return None
    lados = {"COMPRA": {}, "VENDA": {}}
    for lado, dist, preco, vol in con.execute("SELECT lado, dist, preco, volume FROM niveis WHERE sessao=? AND symbol=? AND ts_ms=?",
                                              (r[1], SIMBOLO, r[0])):
        lados[lado][dist] = [preco, vol]
    n = max([0, *lados["COMPRA"], *lados["VENDA"]])
    return {"ts_ms": int(r[0]), "bid": r[2], "ask": r[3], "spread": r[4], "vol_c": r[5], "vol_v": r[6], "imbalance": r[7],
            "niveis": [{"c": lados["COMPRA"].get(i), "v": lados["VENDA"].get(i)} for i in range(1, n + 1)]}


def ler_ofertas(con, ativo, ini, fim):
    """(media por corretora, ordens grandes paradas agora, ts da ultima foto, numero de fotos).
    A media de cada nivel usa so as fotos em que aquele nivel foi conferido pelo coletor: nivel descartado nao conta como zero."""
    linhas = con.execute("SELECT ts_ms, lado, dist, preco, corretora, qtd, ordens, maior FROM tryd_ofertas "
                         "WHERE ativo=? AND ts_ms>=? AND ts_ms<? ORDER BY ts_ms", (ativo, ini, fim)).fetchall()
    fotos, soma, grandes = {}, {}, {}
    for ts, lado, dist, preco, corr, qtd, ordens, maior in linhas:
        corr = nome_corretora(corr)
        fotos.setdefault((lado, dist), set()).add(ts)
        s = soma.setdefault(corr, {})
        s[(lado, dist)] = s.get((lado, dist), 0.0) + qtd
        if maior >= GRANDE:
            grandes.setdefault((lado, preco, corr), []).append((ts, maior, qtd, ordens))
    media = {c: {lado: sum(q / len(fotos[k]) for k, q in s.items() if k[0] == lado) for lado in ("COMPRA", "VENDA")}
             for c, s in soma.items()}
    ult = {}  # ultima foto de cada lado
    por_lado = {}
    for ts, lado, *_ in linhas:
        ult[lado] = ts
        por_lado.setdefault(lado, set()).add(ts)
    ultima = max(ult.values(), default=None)
    paredes = []
    for (lado, preco, corr), vistas in grandes.items():
        ts, maior, qtd, ordens = vistas[-1]
        if ts != ult[lado] or ultima - ts > FOTO_ATUAL_MS:
            continue
        vistos, desde = {v[0] for v in vistas}, ts
        for t in sorted(por_lado[lado], reverse=True):  # ha quanto tempo aparece sem falhar nas fotos desse lado
            if t not in vistos:
                break
            desde = t
        paredes.append({"lado": lado[0], "preco": preco, "corretora": corr, "maior": maior, "qtd": qtd, "ordens": ordens,
                        "ha_s": round((ts - desde) / 1000)})
    paredes.sort(key=lambda p: -p["maior"])
    return media, paredes, ultima, len({l[0] for l in linhas})


def foto_saldo(con, ativo, ini, fim):
    """Ultima foto da posicao das corretoras em [ini, fim): (ts, {corretora: (saldo, preco medio)})."""
    r = con.execute("SELECT ts_ms FROM tryd_saldo WHERE ts_ms>=? AND ts_ms<? AND ativo=? ORDER BY ts_ms DESC LIMIT 1",
                    (ini, fim, ativo)).fetchone()
    if not r:
        return None, {}
    return r[0], {brk: (qtd, pm) for brk, qtd, pm, qc, qv in con.execute(
        "SELECT brk, qtd, premed, qtdc, qtdv FROM tryd_saldo WHERE ts_ms=? AND ativo=?", (r[0], ativo))
        if brk and all(isinstance(x, (int, float)) for x in (qtd, qc, qv)) and qtd == qc - qv}


def fontes(idades, aberto):
    out = []
    for nome, idade in idades.items():
        atraso, parado = LIMITES_S[nome]
        st = "sem" if idade is None else "fechado" if not aberto else "parado" if idade > parado else "atrasado" if idade > atraso else "ok"
        out.append({"nome": nome, "idade_s": None if idade is None else round(max(0, idade)), "status": st})
    return out


def lacunas(minutos, ultimo):
    """Faixas de LACUNA_MIN ou mais minutos sem negocio entre o primeiro e o ultimo: [[inicio, fim]] em minutos do dia."""
    out, ant = [], min(minutos, default=0)
    for m in sorted(minutos) + [ultimo + 1]:
        if m - ant - 1 >= LACUNA_MIN:
            out.append([ant + 1, m - 1])
        ant = m
    return out


def ultimas_grandes(grandes):
    """As ultimas MAX_GRANDES agressoes de cada corte, sem repetir, da mais nova para a mais velha."""
    ordem = sorted((g for g in grandes if g["qtd"] >= GRANDE), key=lambda g: -g["ms"])
    ficam = {id(g) for corte in CORTES for g in [g for g in ordem if g["qtd"] >= corte][:MAX_GRANDES]}
    return [{k: g[k] for k in ("ms", "lado", "corretora", "contra", "qtd", "n", "de", "ate")} for g in ordem if id(g) in ficam]


def ler_absorcao(con, ativo, dia):
    """(absorcoes do dia, placar de todos os pregoes gravados). Placar: resultado a favor de quem absorveu, por horizonte."""
    import absorcao
    hs = absorcao.HORIZONTES
    cols = ", ".join(f"r{h}" for h in hs)
    hoje = [dict(zip(("minuto", "corretora", "lado", "passivo", "agressao", "pos_var", "preco", *(f"r{h}" for h in hs)), r))
            for r in con.execute(f"SELECT minuto, corretora, lado, passivo, agressao, pos_var, preco, {cols} FROM absorcao "
                                 "WHERE dia=? AND ativo=? ORDER BY minuto DESC", (dia, ativo))]
    n, dias, vivo = con.execute("SELECT count(*), count(DISTINCT dia), coalesce(sum(visto_ms-(dia*?+(minuto+1)*60000)<?), 0) "
                                "FROM absorcao", (DIA_MS, absorcao.AO_VIVO_MS)).fetchone()
    placar = {"n": n, "dias": dias, "ao_vivo": vivo, "janela": absorcao.W, "horizontes": []}
    for h in hs:
        k, media, favor = con.execute(f"SELECT count(r{h}), avg(r{h}), avg(r{h}>0) FROM absorcao WHERE r{h} IS NOT NULL").fetchone()
        placar["horizontes"].append({"min": h, "n": k, "media": media, "favor": favor})
    return hoje, placar


def dolar(con, janela=5, agora=None, ativo=None):
    ativo = ativo or contrato()
    agora = int(agora or local_br_ms())
    hoje = agora // DIA_MS
    dia = dia_com_dados(con, hoje, ativo)
    if dia is None:
        return {"ativo": ativo, "vazio": True}
    ini = dia * DIA_MS
    f = fita_do(con, dia, ativo)
    aberto = dia == hoje and 9 * 60 <= (agora - ini) // 60_000 < 18 * 60 + 25
    # fora do pregao a janela termina no ultimo negocio do dia, nao no relogio
    fim = agora if aberto or f.ultimo_ms is None else min(agora, ini + f.ultimo_ms + 60_000)
    min_fim = (fim - ini) // 60_000
    jan = [m for m in range(min_fim - janela + 1, min_fim + 1) if m in f.minutos]

    # --- fita
    compra, venda = sum(f.minutos[m]["c"] for m in jan), sum(f.minutos[m]["v"] for m in jan)
    agr = {}
    for m in jan:
        for c, (qc, qv) in f.minutos[m]["corr"].items():
            a = agr.setdefault(c, [0.0, 0.0])
            a[0] += qc
            a[1] += qv
    com_preco = [f.minutos[m] for m in sorted(f.minutos) if f.minutos[m]["preco"] is not None]
    antes = [m for m in jan if f.minutos[m]["abre"] is not None]
    anterior, dia_ant = fechamento_anterior(con, dia, ativo)

    # --- livro e posicao
    try:
        book = ler_book(con, ini, ini + DIA_MS)
    except sqlite3.OperationalError:
        book = None
    try:
        livro, paredes, ts_of, fotos = ler_ofertas(con, ativo, fim - janela * 60_000, fim + 1)
    except sqlite3.OperationalError:
        livro, paredes, ts_of, fotos = {}, [], None, 0
    try:
        absorcoes, placar = ler_absorcao(con, ativo, dia)
    except sqlite3.OperationalError:  # tabela ainda nao criada (absorcao.py)
        absorcoes, placar = [], None
    ts_s, saldo = foto_saldo(con, ativo, ini, ini + DIA_MS)
    ts_s0, saldo0 = foto_saldo(con, ativo, ini, ts_s - janela * 60_000 + 1) if ts_s else (None, {})

    corretoras = []
    for c in set(livro) | set(agr) | set(saldo):
        l, a, s = livro.get(c, {}), agr.get(c, [0.0, 0.0]), saldo.get(c)
        # quem so apareceu na tabela depois da foto inicial partiu de zero
        var = None if s is None or not saldo0 else s[0] - saldo0.get(c, (0.0,))[0]
        corretoras.append({"nome": c, "grupo": players.grupo(c), "livro_c": l.get("COMPRA", 0.0), "livro_v": l.get("VENDA", 0.0),
                           "agr_c": a[0], "agr_v": a[1], "pos_var": var, "pos": s and s[0], "pm": s and s[1]})
    corretoras.sort(key=lambda x: -(x["livro_c"] + x["livro_v"] + x["agr_c"] + x["agr_v"]))

    # --- series por minuto, com lacuna onde nao houve leitura
    imb = {}
    try:
        for m, v in con.execute("SELECT CAST((ts_ms-?)/60000 AS INTEGER), avg(imbalance_near) FROM snapshots "
                                "WHERE symbol=? AND ts_ms>=? AND ts_ms<? AND imbalance_near IS NOT NULL GROUP BY 1",
                                (ini, SIMBOLO, ini, ini + DIA_MS)):
            imb[m] = v
    except sqlite3.OperationalError:
        pass
    t, preco, acum, desq, s = [], [], [], [], 0.0
    for m in range(min(f.minutos, default=0), min_fim + 1) if f.minutos else ():
        x = f.minutos.get(m)
        s += x["c"] - x["v"] if x else 0.0
        t.append((ini + m * 60_000) // 1000)
        preco.append(x["preco"] if x else None)
        acum.append(s if x else None)
        desq.append(imb.get(m))

    idade = {"Fita": None if f.ult_ts < 0 else (agora - f.ult_ts) / 1000, "Book": book and (agora - book["ts_ms"]) / 1000,
             "Ofertas": None if ts_of is None else (agora - ts_of) / 1000, "Posição": ts_s and (agora - ts_s) / 1000}
    return {
        "ativo": ativo, "dia": dia * 86_400, "aberto": aberto, "agora": fim // 1000, "janela": janela, "grande": GRANDE,
        "fontes": fontes(idade, aberto),
        "preco": {"ultimo": f.ultimo, "hora_ms": f.ultimo_ms, "anterior": anterior, "dia_anterior": dia_ant and dia_ant * 86_400,
                  "var": f.ultimo - anterior if f.ultimo and anterior else None,
                  "max": max((m["alta"] for m in com_preco), default=None), "min": min((m["baixa"] for m in com_preco), default=None),
                  "var_janela": f.ultimo - f.minutos[antes[0]]["abre"] if antes and f.ultimo else None},
        "agressao": {"compra": compra, "venda": venda, "captura": f.captura(jan), "captura_dia": f.captura()},
        "lacunas": lacunas(f.minutos, min_fim), "book": book, "fotos_ofertas": fotos,
        "corretoras": corretoras, "paredes": paredes,
        "grandes": ultimas_grandes(f.grandes), "absorcoes": absorcoes, "placar_absorcao": placar,
        "series": {"t": t, "preco": preco, "agressao": acum, "desequilibrio": desq},
    }
