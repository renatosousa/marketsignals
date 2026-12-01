"""Coletor de cotacoes macro (cambio, juros, exterior, commodities) do MT5 -> SQLite.

Le bid/ask/ultimo de uma lista de ativos a cada --intervalo (1 s) e grava a linha de um ativo
so quando a cotacao muda. Sem livro e sem copy_ticks (so symbol_info_tick, que nao trava o MT5).

Tabela (ts_ms = hora do servidor MT5 em ms, mesma base dos outros coletores):
  macro_cotacoes  ts_ms, sessao, symbol, grupo, bid, ask, last, mid

DI1 e DAP: as cotacoes sao TAXAS (% a.a.; DAP = juro real sobre IPCA), nao precos.
IVVB11 e o S&P 500 em reais; S&P em dolar ~ IVVB11 / WDO$.

Uso: python coletor_macro.py [GRUPO] [SEGUNDOS] [--db dados/book.db] [--intervalo 1.0]
     (GRUPO e so um rotulo, para o supervisor; SEGUNDOS=0 roda ate Ctrl+C)
"""
import argparse
import sqlite3
import time
from datetime import datetime

import MetaTrader5 as mt5
import terminal_mt5

import banco
from relogio import Relogio

# grupo -> ativos. ISP$/WSP$/T10$ da B3 ficam parados (apontam p/ contrato vencido); VIX/US500 nao existem.
ATIVOS = {
    "cambio": ["WDO$"],
    "juros": ["DI1F27", "DI1F28", "DI1F29", "DI1F31", "DI1F33", "DI1F35"],
    # cupom de IPCA (DAP, taxa real % a.a., vence dia 15): os mais negociados dentro da faixa dos DI1 acima
    # (BDI 08/10/2026: K27 96 negocios, Q28 129, K29 111, Q30 136, K31 85, K33 108, K35 149). Se a corretora
    # nao tiver algum, o symbol_select falha e ele e ignorado com aviso.
    "inflacao": ["DAPK27", "DAPQ28", "DAPK29", "DAPQ30", "DAPK31", "DAPK33", "DAPK35"],
    "exterior": ["IVVB11", "NASD11", "XINA11", "BEWZ39", "GOLD11", "BIT$"],
    "commodities": ["VALE3", "PETR4", "PRIO3", "SUZB3"],
    "domestico": ["ITUB4", "BBAS3", "SMAL11", "IND$"],
}

# Precos (nao taxas) com spread acima de 2% do mid gravam o ultimo negocio como mid. Em 28/10/2026 o BEWZ39 ficou
# com ask 65,38 contra bid 59,89 apos o fechamento e o mid "subiu" 4%; o spread normal dos precos fica abaixo de 1%
# (p99,9 de 1,5% no BEWZ39). DI1/DAP ficam fora: sao taxas e o DAP tem spread relativo largo de rotina (mediana 0,7%).
TAXAS = ("DI1", "DAP")
SPREAD_MAX = 0.02

SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_cotacoes (
    ts_ms INTEGER NOT NULL, sessao TEXT NOT NULL, symbol TEXT NOT NULL, grupo TEXT,
    bid REAL, ask REAL, last REAL, mid REAL
);
CREATE INDEX IF NOT EXISTS ix_macro ON macro_cotacoes (symbol, ts_ms);
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("grupo", nargs="?", default="MACRO")
    ap.add_argument("segundos", nargs="?", type=float, default=60.0)
    ap.add_argument("--db", default="dados/book.db")
    ap.add_argument("--intervalo", type=float, default=1.0)
    args = ap.parse_args()

    db = banco.abrir(args.db, SCHEMA)

    if not terminal_mt5.iniciar(mt5):
        # MT5 sem login (1/12/2026): cotacoes pelo RTD do Profit enquanto o MT5 nao voltar (fallback_rtd.py)
        import fallback_rtd
        if fallback_rtd.reserva_disponivel():
            import coletor_tryd  # agressao do WIN pela fita do Tryd (negocios do contrato da janela)
            wini = next((a for a in coletor_tryd.ATIVOS if a.startswith("WIN")), None)
            n = fallback_rtd.rodar_macro(db, datetime.now().strftime("%Y%m%d_%H%M%S") + "_rtd", ATIVOS, mt5,
                                         terminal_mt5, args.intervalo, args.segundos,
                                         book={"WIN$": wini, "BOVA11": None})
            print(f"Linhas gravadas: {n}", flush=True)
            return
        raise SystemExit(f"initialize falhou: {mt5.last_error()}")
    grupo_de = {s: g for g, lista in ATIVOS.items() for s in lista}
    for s in list(grupo_de):
        if not mt5.symbol_select(s, True):
            print(f"aviso: {s} indisponivel, ignorado", flush=True)
            del grupo_de[s]

    sessao = datetime.now().strftime("%Y%m%d_%H%M%S")
    relogio = Relogio()
    anterior = {}
    pendentes = []
    n = 0
    fim = time.time() + args.segundos if args.segundos > 0 else float("inf")
    print(f"Coletando {len(grupo_de)} ativos macro -> {args.db} (sessao {sessao}). Ctrl+C para parar.", flush=True)

    try:
        while time.time() < fim:
            t_loop = time.time()
            ticks = {s: mt5.symbol_info_tick(s) for s in grupo_de}
            ticks = {s: tk for s, tk in ticks.items() if tk is not None and tk.time_msc}
            if not ticks:
                time.sleep(1)
                continue
            agora = relogio.agora(*(tk.time_msc for tk in ticks.values()))
            for s, tk in ticks.items():
                cot = (tk.bid, tk.ask, tk.last)
                if anterior.get(s) == cot:
                    continue
                anterior[s] = cot
                mid = (tk.bid + tk.ask) / 2 if tk.bid > 0 and tk.ask > 0 else None
                if mid is None or (not s.startswith(TAXAS) and tk.ask - tk.bid > SPREAD_MAX * mid):
                    mid = tk.last or None  # book vazio ou aberto demais (pos-fechamento): o mid nao e preco
                pendentes.append((agora, sessao, s, grupo_de[s], tk.bid, tk.ask, tk.last, mid))
            # transacao curta: segurar o lock de escrita entre ciclos travava os outros coletores
            if pendentes:
                try:
                    db.executemany("INSERT INTO macro_cotacoes VALUES (?,?,?,?,?,?,?,?)", pendentes)
                    db.commit()
                    n += len(pendentes)
                    pendentes = []
                except sqlite3.OperationalError as e:  # banco ocupado: tenta de novo no proximo ciclo
                    db.rollback()
                    print(f"aviso: gravacao adiada ({e}); {len(pendentes)} linhas pendentes", flush=True)
            time.sleep(max(0.0, args.intervalo - (time.time() - t_loop)))
    except KeyboardInterrupt:
        pass
    finally:
        mt5.shutdown()
        if pendentes:
            db.executemany("INSERT INTO macro_cotacoes VALUES (?,?,?,?,?,?,?,?)", pendentes)
            n += len(pendentes)
        db.commit()
        db.close()
    print(f"Linhas gravadas: {n}", flush=True)


if __name__ == "__main__":
    main()
