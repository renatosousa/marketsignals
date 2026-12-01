"""Corretoras do Tryd lidas por DDE (profitchart|TT, sem Excel) -> book.db. Substitui a coleta do Profit (RTD).

Duas janelas do Tryd, por contrato (a janela precisa estar aberta e com a exportacao DDE ligada; ver dde_tryd.py):
  <ativo>_SAL   "Saldo por corretora": acumulado do dia por corretora, completo. Foto a cada --saldo s em tryd_saldo.
                qtd = qtdc - qtdv e vol = volc - volv (liquidos, contratos e R$); sagr = agrc - agrv (saldo de agressao);
                spas = qtd - sagr; premed e plb em R$ por contrato. O fluxo de um intervalo sai da diferenca entre fotos.
  <ativo>_NEGS  "Negocios": a janela guarda os N ultimos (31 ate 3/11/2026, 100 ate 13/11, 200 de 16/11 a 20/11, 250 desde 23/11) e o Tryd a redesenha ~4x/s, entao nos picos (WIN > 120
                negocios/s) parte da fita se perde: 73% capturado em trecho normal e 45% num pico (30/10/2026). Cada
                negocio novo entra uma vez em tryd_fita (chave: dia, ativo, num); buracos no `num` (passo de 10 por
                negocio) medem o que faltou. A fita da corretora de cada ponta, o agressor (Comprador/Vendedor/RLP...) e a
                hora do negocio; desde 16/11/2026 (Tryd atualizado) tambem o "Agente Agressor" (AGAG), gravado cru em
                agente_agr; o saldo acima e a fonte exata dos totais.

Tabelas (ts_ms = relogio de Brasilia como epoch "UTC", convencao do banco; dia = ts_ms // 86400000):
  tryd_saldo  ts_ms, ativo, linha, brk, vol, qtd, premed, agrc, agrv, sagr, spas, plb, qtdc, qtdv, volc, volv
  tryd_fita   dia, ativo, num, ts_ms (captura), hora (do negocio, hh:mm:ss.mmm), qtd, preco, comprador, vendedor, agressor, var,
              agente_agr (NULL antes de 16/11/2026)

Acoes (--acoes): so o saldo por corretora, a cada --saldo-acoes s (padrao 60): a B3 publica o fluxo por tipo de investidor
(estrangeiro, institucional, pessoa fisica...) so para acoes, com 2 pregoes de atraso, e e com elas que se valida o mapa
corretora -> tipo de investidor. A janela de cada acao precisa estar aberta no Tryd.

Uso: python coletor_tryd.py [GRUPO] [SEGUNDOS] [--db dados/book.db] [--ativos WINZ26,WDOF27] [--acoes PETR4,...] [--saldo 10]
                            [--saldo-acoes 60] [--fita 0.125]
"""
import argparse
import time
from datetime import datetime

import banco
from dde_tryd import Dde, valor
from relogio import local_br_ms

ATIVOS = ("WINZ26", "WDOF27")  # saldo + fita (a janela de negocios, se aberta); rolagem: trocar quando o contrato vencer (WDO: 1/12/2026 WDOZ26 -> WDOF27)
ACOES = ("PETR4", "VALE3", "ITUB4", "BBDC4", "BOVA11")  # so saldo: valida corretora -> tipo de investidor (D+2 da B3, acoes)
SALDO_CAMPOS = ["BRK", "VOL", "QTD", "PREMED", "AGRC", "AGRV", "SAGR", "SPAS", "PLB", "QTDC", "QTDV", "VOLC", "VOLV"]
FITA_CAMPOS = ["DAT", "QUL", "PRE", "ACP", "AVD", "AGR", "VAR", "AGAG"]  # + NUM, lido a parte; AGAG desde 16/11/2026
LINHAS_SALDO, LINHAS_FITA = 500, 250  # a janela de negocios guarda 250 linhas desde 23/11/2026 (31 ate 3/11, 100 ate 13/11, 200 ate 20/11)
# Fallback do saldo: a janela nativa "Posicao das Corretoras" do Profit (Todo o Dia) sai pelo DDE `profitchart|RNK`, item
# `<ativo>.<id da corretora>.7.<campo>` (campos Cor, Prc, QtdCpa, QtdVda, VolCpa, VolVda; 23/11/2026, colado do Excel do
# dono). Nao tem agressao (AGRC/AGRV/SAGR/SPAS/PLB ficam NULL); o saldo e o mesmo (qtd = qtdc - qtdv). Os ids sao os da
# tabela exportada (corretoras sem negocio vem zeradas e nao sao gravadas).
TOPICO_RNK = "RNK"
ID_REF_RNK = 3  # XP: sondagem de que a janela esta exportando
IDS_RNK = ([1, 3, 4, 8, 9, 10, 13, 15, 16, 18, 21, 23, 27, 39, 40, 45, 58, 59, 63, 72, 74, 77, 83, 85, 88, 90, 92, 93,
            106, 107, 114, 115, 120, 122, 127, 129, 131, 147, 164, 172, 174, 177, 186, 187, 188, 190, 191, 206, 226,
            227, 234, 238, 251, 254, 262, 298, 304, 308, 338, 339, 340, 341, 342, 344, 345, 346, 347, 348, 349, 350,
            351, 353, 356, 357, 358, 359, 360, 361, 363, 364, 365, 367, 368, 369, 370, 371, 372, 373, 374, 379, 380,
            381, 386] + list(range(500, 530)) +
           [622, 688, 735, 746, 833, 900, 995, 1026, 1081, 1089, 1099, 1130, 1618, 1850, 1855, 1953, 1982, 2010, 2028,
            2659, 3130, 3701, 4002, 4015, 4090, 5264, 6003, 7029, 7035, 7078, 7968, 8000, 11983, 11984, 811330, 811675])
FALHAS_MAX = 3  # testes seguidos sem o ativo para dar a janela como fechada (ver ativa_estavel)
LEITURAS_LINHA = 3  # tentativas por linha de saldo vazia/incoerente (ver Tryd.linha_saldo)
VISTOS_MAX = 50_000  # numeros de negocio lembrados por ativo (o `num` so cresce dentro do dia)
ABERTURA_CONTRATOS_H, ABERTURA_ACOES_H = 9, 10  # antes disso a janela de Saldo mostra a tabela do pregao anterior
SCHEMA = """
CREATE TABLE IF NOT EXISTS tryd_saldo (
    ts_ms INTEGER NOT NULL, ativo TEXT NOT NULL, linha INTEGER NOT NULL,
    brk TEXT, vol REAL, qtd REAL, premed REAL, agrc REAL, agrv REAL, sagr REAL, spas REAL, plb REAL,
    qtdc REAL, qtdv REAL, volc REAL, volv REAL,
    PRIMARY KEY (ts_ms, ativo, linha)
);
CREATE TABLE IF NOT EXISTS tryd_fita (
    dia INTEGER NOT NULL, ativo TEXT NOT NULL, num INTEGER NOT NULL, ts_ms INTEGER, hora TEXT, qtd REAL, preco REAL,
    comprador TEXT, vendedor TEXT, agressor TEXT, var TEXT, agente_agr TEXT,
    PRIMARY KEY (dia, ativo, num)
);
CREATE INDEX IF NOT EXISTS ix_tryd_fita_ts ON tryd_fita (dia, ativo, ts_ms);  -- /players agrega a fita so do que veio depois
"""


def vazio(v):
    return v is None or v in ("", "-")


class Tryd:
    """Leitor das janelas de corretoras. `abrir` cria a conexao DDE (injetavel nos testes)."""

    def __init__(self, abrir=Dde):
        self._abrir, self.dde, self.vistos, self.velhos = abrir, None, {}, {}
        self.estado, self.falhas = {}, {}
        self.rnk = None

    def conectar(self):
        if self.dde is None:
            self.dde = self._abrir()  # OSError se o Tryd estiver fechado

    def _ler(self, item):
        return valor(self.dde.ler(item))

    def ativa(self, ativo, ferr):
        """True se a janela <ativo>_<ferr> esta aberta e exportando. So vale se o ativo devolvido e o pedido: com a
        janela quebrada o Tryd responde a qualquer item com o texto de outra janela (3/11/2026, ITUB4 e BBDC4)."""
        return self._ler(f"{ativo}_{ferr}.INFO.ATV") == ativo

    def ativa_estavel(self, ativo, ferr):
        """`ativa` com histerese: uma janela que estava ativa so vira inativa depois de FALHAS_MAX leituras seguidas sem
        o ativo. Com o pregao aberto o Tryd as vezes nao responde ao ATV por alguns segundos (3/11/2026, 09:03 e 09:04:
        duas lacunas de 10 s na fita) e um unico None desligava a leitura ate o proximo teste."""
        chave = (ativo, ferr)
        if self.ativa(ativo, ferr):
            self.falhas[chave], self.estado[chave] = 0, True
        else:
            self.falhas[chave] = self.falhas.get(chave, 0) + 1
            if self.falhas[chave] >= FALHAS_MAX or not self.estado.get(chave):
                self.estado[chave] = False
        return self.estado[chave]

    def linha_saldo(self, ativo, i):
        """Campos da linha i (SALDO_CAMPOS). A tabela e ordenada por volume e o Tryd a redesenha enquanto e lida: em
        3/11/2026, 4% das linhas do WINZ26 vieram com VOL/QTD/QTDC/QTDV vazios ou com qtd != qtdc - qtdv, e a corretora
        "zerava" por uma foto (saltos de ate 70 mil contratos no grupo). Linha assim, ou cuja corretora mudou durante a
        leitura, e relida ate LEITURAS_LINHA vezes; se nao firmar, fica a ultima leitura (players.py usa o valor anterior)."""
        k = {c: j for j, c in enumerate(SALDO_CAMPOS)}
        for _ in range(LEITURAS_LINHA):
            vals = [self._ler(f"{ativo}_SAL.{c}.{i}") for c in SALDO_CAMPOS]
            if vazio(vals[0]):
                return vals
            nums = [vals[k[c]] for c in ("VOL", "QTD", "QTDC", "QTDV")]
            if all(isinstance(x, (int, float)) for x in nums) and abs(nums[1] - (nums[2] - nums[3])) < 0.5 \
                    and self._ler(f"{ativo}_SAL.BRK.{i}") == vals[0]:
                return vals
        return vals

    def saldo(self, ts, ativo):
        """[(ts, ativo, linha, *campos)] das corretoras da janela; a tabela termina na primeira corretora vazia."""
        linhas = []
        for i in range(LINHAS_SALDO):
            vals = self.linha_saldo(ativo, i)
            if vazio(vals[0]):
                break
            # celula vazia (coluna que a janela do Tryd nao preenche, ex.: agressao em 3/11/2026) ou texto numa coluna de
            # numero (4/11/2026: com o DDE instavel veio a lista de pastas do Menu Iniciar) vira NULL
            linhas.append((ts, ativo, i, *(v if j == 0 or isinstance(v, (int, float)) else None for j, v in enumerate(vals))))
        return linhas

    def fita(self, ts, ativo):
        """Negocios que apareceram desde a ultima chamada, do mais antigo ao mais novo: (dia, ativo, num, ts, hora, qtd,
        preco, comprador, vendedor, agressor, var, agente_agr). A linha so vale se o numero continua o mesmo depois de ler os
        detalhes (a janela e redesenhada a qualquer momento e empurra as linhas); senao fica para a proxima leitura."""
        nome, vistos, novos = f"{ativo}_NEGS", self.vistos.setdefault(ativo, set()), []
        velhos = self.velhos.setdefault(ativo, set())  # negocios de outro dia: fora de `vistos` (num alto distorce o corte)
        for i in range(LINHAS_FITA):
            n = self._ler(f"{nome}.NUM.{i}")
            if not isinstance(n, int) or n in vistos or n in velhos:
                continue
            det = [self._ler(f"{nome}.{c}.{i}") for c in FITA_CAMPOS]
            if self._ler(f"{nome}.NUM.{i}") != n:
                continue
            hora, qtd, preco, comprador, vendedor, agressor, var, agente = det
            if isinstance(hora, str) and len(hora) > 11 and hora[2] == "/":
                # com negocios de dois dias na janela o Tryd poe a data ("05/11/2026 18:31:22.221", 6/11/2026): o de
                # outro dia (a fita de ontem antes da abertura) nao entra; o de hoje fica so com a hora, como sempre
                if hora[:10] != datetime.utcfromtimestamp(ts / 1000).strftime("%d/%m/%Y"):
                    velhos.add(n)
                    continue
                hora = hora[11:]
            elif isinstance(hora, str) and hora[:8] > datetime.utcfromtimestamp(ts / 1000 + 120).strftime("%H:%M:%S"):
                # com a janela SO com negocios de ontem o Tryd nao poe a data (9/11/2026: os de sexta, 18:24, as 08:55):
                # negocio com hora depois da captura (+2 min de folga) e de outro dia
                velhos.add(n)
                continue
            vistos.add(n)
            novos.append((ts // 86_400_000, ativo, n, ts, hora, qtd, preco, comprador, vendedor, agressor, var,
                          None if vazio(agente) else agente))
        if len(vistos) > VISTOS_MAX:
            corte = max(vistos) - VISTOS_MAX * 5  # `num` anda de 10 em 10: guarda a metade mais recente
            vistos.intersection_update({x for x in vistos if x >= corte})
        return sorted(novos, key=lambda r: r[2])

    def _conectar_rnk(self):
        if self.rnk is None:
            self.rnk = self._abrir(topico=TOPICO_RNK)  # OSError se o Profit estiver fechado
        return self.rnk

    def ativa_rnk(self, ativo):
        """True se a janela "Posicao das Corretoras" do ativo esta exportando (o item da XP devolve '003-XP')."""
        try:
            v = valor(self._conectar_rnk().ler(f"{ativo}.{ID_REF_RNK}.7.Cor"))
        except OSError:
            return False
        return isinstance(v, str) and "-" in v

    def saldo_rnk(self, ts, ativo):
        """Mesmo formato de `saldo` a partir do RNK: so as corretoras com negocio, da maior para a menor em volume.
        qtd e vol saem de compra - venda (coerentes por construcao); a agressao fica NULL."""
        rnk, linhas = self._conectar_rnk(), []
        for i in IDS_RNK:
            nome = valor(rnk.ler(f"{ativo}.{i}.7.Cor"))
            if vazio(nome) or not isinstance(nome, str):
                continue
            prc, qc, qv, vc, vv = (valor(rnk.ler(f"{ativo}.{i}.7.{c}")) for c in ("Prc", "QtdCpa", "QtdVda", "VolCpa", "VolVda"))
            if not all(isinstance(x, (int, float)) for x in (qc, qv, vc, vv)) or (qc == 0 and qv == 0):
                continue
            brk = nome.split("-", 1)[1].strip() if "-" in nome else nome
            linhas.append((brk, vc - vv, qc - qv, prc if isinstance(prc, (int, float)) else None, qc, qv, vc, vv))
        linhas.sort(key=lambda r: -(r[6] + r[7]))
        return [(ts, ativo, n, r[0], r[1], r[2], r[3], None, None, None, None, None, r[4], r[5], r[6], r[7])
                for n, r in enumerate(linhas)]

    def fechar(self):
        if self.rnk is not None:
            try:
                self.rnk.fechar()
            except OSError:
                pass
            self.rnk = None
        if self.dde is not None:
            try:
                self.dde.fechar()
            finally:
                self.dde = None


def migrar(db):
    """Colunas acrescentadas depois da criacao da tabela (ALTER TABLE ADD COLUMN so muda o schema: instantaneo)."""
    if "agente_agr" not in {r[1] for r in db.execute("PRAGMA table_info(tryd_fita)")}:
        db.execute("ALTER TABLE tryd_fita ADD COLUMN agente_agr TEXT")
        db.commit()


def gravar(db, tabela, linhas, ignorar=False):
    if linhas:
        verbo = "INSERT OR IGNORE" if ignorar else "INSERT OR REPLACE"
        db.executemany(f"{verbo} INTO {tabela} VALUES ({','.join('?' * len(linhas[0]))})", linhas)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("grupo", nargs="?", default="TRYD")
    ap.add_argument("segundos", nargs="?", type=float, default=0.0, help="0 = sem limite")
    ap.add_argument("--db", default="dados/book.db")
    ap.add_argument("--ativos", default=",".join(ATIVOS), help="contratos com janela aberta no Tryd; padrao %(default)s")
    ap.add_argument("--acoes", default=",".join(ACOES), help="acoes so com saldo (vazio desliga); padrao %(default)s")
    ap.add_argument("--saldo", type=float, default=10.0, help="s entre fotos do saldo por corretora dos contratos")
    ap.add_argument("--saldo-acoes", type=float, default=60.0, help="s entre fotos do saldo por corretora das acoes")
    ap.add_argument("--fita", type=float, default=0.125, help="s entre leituras da fita (a janela redesenha ~4x/s)")
    args = ap.parse_args()
    ativos = [a for a in args.ativos.split(",") if a]
    acoes = [a for a in args.acoes.split(",") if a]

    db = banco.abrir(args.db, SCHEMA)
    migrar(db)
    tryd, fim = Tryd(), time.time() + args.segundos if args.segundos > 0 else float("inf")
    ativas, logado = {}, {}
    prox_saldo = prox_acoes = prox_flush = 0.0
    pendente, n_saldo, n_fita = [], 0, 0

    def log(chave, texto):
        if logado.get(chave) != texto:
            logado[chave] = texto
            print(f"[{datetime.now():%H:%M:%S}] {chave}: {texto}", flush=True)

    print(f"Tryd (DDE profitchart|TT): {','.join(ativos)} -> {args.db}; saldo a cada {args.saldo:.0f} s, fita a cada "
          f"{args.fita * 1000:.0f} ms; acoes ({','.join(acoes) or '-'}): saldo a cada {args.saldo_acoes:.0f} s. "
          f"Ctrl+C para parar.", flush=True)

    ontem = {}  # ativo -> [dia, {(brk, qtd, qtdc, qtdv)} da ultima foto do dia anterior, ou None depois da 1a diferente]

    def repete_ontem(ts, a, ls):
        """Antes da abertura das acoes (10:00) a janela de saldo ainda mostra a tabela de ontem (6/11/2026): nao grava."""
        dia = ts // 86_400_000
        if ontem.get(a, [None])[0] != dia:
            ant = db.execute("SELECT max(ts_ms) FROM tryd_saldo WHERE ativo=? AND ts_ms<?", (a, dia * 86_400_000)).fetchone()[0]
            ontem[a] = [dia, set(db.execute("SELECT brk, qtd, qtdc, qtdv FROM tryd_saldo WHERE ativo=? AND ts_ms=?",
                                            (a, ant))) if ant else None]
        if ontem[a][1] is not None and {(r[3], r[5], r[12], r[13]) for r in ls} == ontem[a][1]:
            return True
        ontem[a][1] = None  # a tabela do dia comecou: nao compara mais
        return False

    def foto(ts, lista, ferrs, abertura_h):
        nonlocal n_saldo
        for a in lista:
            for ferr in ferrs:
                ativas[(a, ferr)] = tryd.ativa_estavel(a, ferr)
                log(f"{a}_{ferr}", "ativa" if ativas[(a, ferr)] else "inativa: abra a janela no Tryd com a "
                                                                     "exportacao DDE ligada")
            ler_saldo = None
            if ativas[(a, "SAL")]:
                ler_saldo = tryd.saldo
            elif tryd.ativa_rnk(a):
                ler_saldo = tryd.saldo_rnk
                log(f"{a}_RNK", "ativa: saldo pela janela Posicao das Corretoras (sem agressao)")
            else:
                log(f"{a}_RNK", "inativa")
            if ler_saldo:
                if ts % 86_400_000 < abertura_h * 3_600_000:
                    # antes da abertura nao ha negocio e a janela mostra a tabela do pregao anterior; ela nem sempre e
                    # igual a ultima foto gravada (9/11/2026: PETR4 de sexta com 9 de 36 corretoras diferentes)
                    log(f"{a}_ontem", "antes da abertura: a tabela de saldo e a do pregao anterior; nao grava")
                    continue
                ls = ler_saldo(ts, a)
                if ls and repete_ontem(ts, a, ls):
                    log(f"{a}_ontem", "tabela de saldo ainda e a de ontem: nao grava ate a abertura")
                    continue
                pendente.append(("tryd_saldo", ls, False))
                n_saldo += len(ls)
    try:
        while time.time() < fim:
            t = time.time()
            try:
                tryd.conectar()
                ts = int(local_br_ms())
                if t >= prox_saldo:  # foto do saldo e reteste das janelas
                    prox_saldo = t + args.saldo
                    foto(ts, ativos, ("SAL", "NEGS"), ABERTURA_CONTRATOS_H)
                    if not any(ativas.values()):
                        # nenhuma janela responde: a conversa DDE pode ter morrido com a exportacao religada no Tryd
                        # (4/11/2026: das 08:55 em diante tudo None ate reiniciar o coletor). Reabre na proxima volta.
                        tryd.fechar()
                        continue
                if t >= prox_acoes and acoes:
                    prox_acoes = t + args.saldo_acoes
                    foto(ts, acoes, ("SAL",), ABERTURA_ACOES_H)
                for a in ativos:
                    if ativas.get((a, "NEGS")):
                        novos = tryd.fita(ts, a)
                        pendente.append(("tryd_fita", novos, True))
                        n_fita += len(novos)
            except OSError as e:  # Tryd fechado: tenta de novo em 30 s
                log("DDE", str(e))
                tryd.fechar()
                ativas.clear()
                tryd.estado.clear()
                prox_saldo = prox_acoes = time.time() + 30
                time.sleep(30)
                continue
            except Exception as e:  # leitura quebrou no meio: reabre a conexao na proxima volta
                log("DDE", f"leitura falhou ({e.__class__.__name__}: {e}); reconectando")
                tryd.fechar()
                ativas.clear()
                tryd.estado.clear()
                prox_saldo = prox_acoes = 0.0
                time.sleep(2)
                continue
            if t >= prox_flush and pendente:
                prox_flush = t + 2.0
                try:
                    for tabela, ls, ign in pendente:
                        gravar(db, tabela, ls, ign)
                    db.commit()
                    pendente.clear()
                except Exception as e:  # banco ocupado: mantem a fila e tenta no proximo ciclo
                    db.rollback()
                    log("banco", f"gravacao adiada ({e})")
            time.sleep(max(0.0, args.fita - (time.time() - t)))
    except KeyboardInterrupt:
        pass
    finally:
        try:
            for tabela, ls, ign in pendente:
                gravar(db, tabela, ls, ign)
            db.commit()
        except Exception:
            db.rollback()
        tryd.fechar()
        db.close()
    print(f"linhas de saldo {n_saldo}, negocios da fita {n_fita}", flush=True)


if __name__ == "__main__":
    main()
