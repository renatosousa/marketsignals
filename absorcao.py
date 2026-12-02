"""Absorcao no WDO: o mercado agride forte para um lado, o preco nao anda e UMA corretora segura a maior parte com ordens paradas.

Regra, avaliada no fim de cada minuto, so com a fita do Tryd (tryd_fita traz as duas pontas de cada negocio):
  1. agressao liquida dos ultimos W=5 min de pelo menos FRAC=10% do volume agredido;
  2. preco no fim da janela igual ou contra essa agressao (quem agrediu nao moveu o preco);
  3. uma corretora ficou, do outro lado, com pelo menos PARTE=50% da agressao em ordens paradas E no liquido (parado + a mercado):
     quem compra parado e vende a mercado nao conta.
Um evento por corretora e lado a cada episodio (so conta de novo depois de W minutos sem a condicao). Nada depois das 18:00.

Resultado: preco medio do minuto seguinte (entrada) contra o preco medio 5, 15, 30 e 60 min depois, positivo = a favor de quem
absorveu. A regra foi fixada ANTES de olhar os resultados. Estudo de 4/11 a 1/12/2026 (18 pregoes, 337 eventos): NAO antecipa o
preco (48%, 45%, 50% e 52% a favor; media de -0,05, -0,24, +0,61 e +0,29 ponto, nada distinguivel de zero). Por isso a tela
mostra como informacao, com o placar junto, e nao como sinal. Abrindo por grupo, a XP se destacou (73 casos, 64% a favor em
30 min), mas foi 1 entre 6 grupos e 4 horizontes olhados: e hipotese para conferir com os eventos novos, nao resultado.

A fita e uma amostra (painel_dolar.py); a regra usa so proporcoes. Na comparacao com a tabela de posicao, o liquido por
corretora em 5 min tem o mesmo sinal em 96% dos casos. `pos_var` e a variacao da posicao no Tryd na mesma janela.

O evento gravado nao muda mais; so os resultados sao preenchidos quando o horario chega. visto_ms = hora em que foi detectado
(evento recuperado depois fica de fora da contagem "ao vivo").

Uso: python absorcao.py [GRUPO] [SEGUNDOS] [--db dados/book.db]     ao vivo, um ciclo por minuto (supervisor ABSORCAO)
     python absorcao.py --historico [--db dados/book.db]            grava os pregoes anteriores que estao na fita
"""
import argparse
import sqlite3
import time

import banco
from painel_dolar import DIA_MS, Fita, contrato, foto_saldo
from relogio import local_br_ms

W, FRAC, PARTE = 5, 0.10, 0.5
HORIZONTES = (5, 15, 30, 60)
ULTIMO_MIN = 18 * 60
ESPERA_S = 20          # segundos depois de fechar o minuto: a fita chega com atraso
AO_VIVO_MS = 120_000   # detectado ate isso depois do fechamento do minuto = ao vivo

SCHEMA = """
CREATE TABLE IF NOT EXISTS absorcao (
    dia INTEGER NOT NULL, ativo TEXT NOT NULL, minuto INTEGER NOT NULL, corretora TEXT NOT NULL, lado TEXT NOT NULL,
    passivo REAL, liquido REAL, agressao REAL, volume REAL, preco REAL, mov REAL, pos_var REAL, captura REAL, visto_ms INTEGER,
    entrada REAL, r5 REAL, r15 REAL, r30 REAL, r60 REAL,
    PRIMARY KEY (dia, ativo, minuto, corretora, lado)
) WITHOUT ROWID;
"""


def absorveu(minutos, m):
    """Evento da janela que termina no minuto m, ou None. `minutos` = Fita.minutos."""
    jan = [minutos.get(i) for i in range(m - W + 1, m + 1)]
    antes = minutos.get(m - W)
    if antes is None or antes["preco"] is None or any(x is None or x["preco"] is None for x in jan):
        return None
    compra, venda = sum(x["c"] for x in jan), sum(x["v"] for x in jan)
    saldo, volume = compra - venda, compra + venda
    if not saldo or abs(saldo) < FRAC * volume:
        return None
    s = -1 if saldo > 0 else 1                        # lado de quem absorve: +1 compra, -1 vende
    mov = -s * (jan[-1]["preco"] - antes["preco"])    # na direcao da agressao
    if mov > 0:
        return None
    parado, mercado = {}, {}
    for x in jan:
        for destino, origem in ((parado, "pas"), (mercado, "corr")):
            for c, (qc, qv) in x[origem].items():
                destino[c] = destino.get(c, 0.0) + s * (qc - qv)
    c = max(parado, key=parado.get)
    liquido = parado[c] + mercado.get(c, 0.0)
    if min(parado[c], liquido) < PARTE * abs(saldo):
        return None
    return {"minuto": m, "corretora": c, "lado": "C" if s > 0 else "V", "passivo": parado[c], "liquido": liquido,
            "agressao": abs(saldo), "volume": volume, "preco": jan[-1]["preco"], "mov": mov}


def eventos(minutos, ate):
    """Eventos do dia ate o minuto `ate` (ja fechado), um por episodio."""
    out, ult = [], {}
    for m in sorted(minutos):
        e = absorveu(minutos, m) if m <= min(ate, ULTIMO_MIN) else None
        if e is None:
            continue
        k = (e["corretora"], e["lado"])
        if m - ult.get(k, -999) > W:
            out.append(e)
        ult[k] = m
    return out


def resultados(minutos, e, ate):
    """{entrada, r5, ...} a favor de quem absorveu; None enquanto o minuto nao fechou ou nao foi lido."""
    def medio(m):
        x = minutos.get(m) if m <= ate else None
        return x["fin"] / x["vol"] if x and x["vol"] else None
    entrada, s = medio(e["minuto"] + 1), 1 if e["lado"] == "C" else -1
    r = {"entrada": entrada}
    for h in HORIZONTES:
        p = medio(e["minuto"] + 1 + h)
        r[f"r{h}"] = None if p is None or entrada is None else s * (p - entrada)
    return r


def gravar(db, fita, ate, visto_ms):
    """Grava os eventos novos e preenche os resultados que faltam. Evento ja gravado nao muda. -> eventos novos."""
    chave, novos = (fita.dia, fita.ativo), []
    ja = db.execute("SELECT minuto, corretora, lado FROM absorcao WHERE dia=? AND ativo=?", chave).fetchall()
    for e in eventos(fita.minutos, ate):
        # negocio que chegou atrasado pode deslocar o inicio do mesmo episodio
        if any(c == e["corretora"] and l == e["lado"] and abs(m - e["minuto"]) <= W for m, c, l in ja):
            continue
        fim = fita.dia * DIA_MS + (e["minuto"] + 1) * 60_000
        _, depois = foto_saldo(db, fita.ativo, fim - 60_000, fim)
        _, antes = foto_saldo(db, fita.ativo, fim - (W + 1) * 60_000, fim - W * 60_000)
        e["pos_var"] = depois[e["corretora"]][0] - antes[e["corretora"]][0] if e["corretora"] in depois and e["corretora"] in antes else None
        e["captura"] = fita.captura(range(e["minuto"] - W + 1, e["minuto"] + 1))
        e.update(dia=fita.dia, ativo=fita.ativo, visto_ms=visto_ms)
        novos.append(e)
    if novos:
        db.executemany(f"INSERT OR IGNORE INTO absorcao ({','.join(novos[0])}) VALUES ({','.join('?' * len(novos[0]))})",
                       [list(e.values()) for e in novos])
    for m, c, l in db.execute("SELECT minuto, corretora, lado FROM absorcao WHERE dia=? AND ativo=? AND (entrada IS NULL "
                              f"OR {' OR '.join(f'r{h} IS NULL' for h in HORIZONTES)})", chave).fetchall():
        r = resultados(fita.minutos, {"minuto": m, "lado": l}, ate)
        db.execute(f"UPDATE absorcao SET {', '.join(f'{k}=coalesce({k},?)' for k in r)} "
                   "WHERE dia=? AND ativo=? AND minuto=? AND corretora=? AND lado=?", [*r.values(), *chave, m, c, l])
    db.commit()
    return novos


def historico(db, hoje):
    """Pregoes anteriores da fita, cada um com o vencimento mais negociado."""
    for (dia,) in db.execute("SELECT DISTINCT dia FROM tryd_fita WHERE dia<? ORDER BY dia", (hoje,)).fetchall():
        r = db.execute("SELECT ativo, count(*) n FROM tryd_fita WHERE dia=? AND ativo LIKE 'WDO%' GROUP BY ativo ORDER BY n DESC LIMIT 1",
                       (dia,)).fetchone()
        if not r or r[1] < 1000 or db.execute("SELECT 1 FROM absorcao WHERE dia=? LIMIT 1", (dia,)).fetchone():
            continue
        f = Fita(dia, r[0]).atualizar(db)
        print(f"dia {dia} {r[0]}: {len(gravar(db, f, 24 * 60, int(local_br_ms())))} absorcoes", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("grupo", nargs="?", default="ABSORCAO", help="nome do grupo (o supervisor passa na frente dos segundos)")
    ap.add_argument("segundos", nargs="?", type=float, default=60.0)
    ap.add_argument("--db", default="dados/book.db")
    ap.add_argument("--historico", action="store_true")
    args = ap.parse_args()
    db = banco.abrir(args.db, SCHEMA)
    if args.historico:
        historico(db, int(local_br_ms()) // DIA_MS)
        return
    fim, f = time.time() + args.segundos if args.segundos > 0 else float("inf"), None
    while time.time() < fim:
        agora = int(local_br_ms())
        dia, ate = agora // DIA_MS, (agora - ESPERA_S * 1000) % DIA_MS // 60_000 - 1   # ultimo minuto fechado e ja lido
        try:
            if f is None or f.dia != dia or f.ativo != contrato():
                f = Fita(dia, contrato())
            for e in gravar(db, f.atualizar(db), ate, agora):
                print(f"[{e['minuto'] // 60:02d}:{e['minuto'] % 60:02d}] {e['corretora']} {'comprou' if e['lado'] == 'C' else 'vendeu'} "
                      f"{e['passivo']:.0f} de {e['agressao']:.0f} agredidos, preco {e['preco']}", flush=True)
        except sqlite3.OperationalError as ex:  # banco ocupado: tenta no proximo minuto
            db.rollback()
            print(f"aviso: {ex}", flush=True)
        time.sleep(max(1.0, 60 - (time.time() - ESPERA_S - 1) % 60))
    db.close()


if __name__ == "__main__":
    main()
