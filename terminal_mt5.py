"""Conexao com o MT5 da Genial (a unica corretora com os dados da B3 que o projeto usa).

Ha mais de um MT5 instalado no PC (Genial, MetaTrader 5 generico com conta demo da MetaQuotes, ActivTrades). Sem `path`,
`mt5.initialize()` abre ou se liga ao terminal registrado no Windows: em 5/11/2026 o MT5 generico se atualizou as 09:05,
virou o padrao e os coletores abriram a conta demo (initialize: "Authorization failed"). Aqui o caminho e fixo (JEV_MT5
sobrepoe) e a conexao a outra corretora e recusada, para nunca gravar cotacao de outra fonte no banco.

Inicio automatico DESLIGADO (2/12/2026: a Genial recusou a conta, "Invalid account", e cada coletor que reiniciava
reabria o terminal sozinho, pois mt5.initialize(path=...) lanca o terminal se ele nao estiver rodando). Agora so se
liga a um terminal da Genial que JA esteja aberto; sem ele, `iniciar` devolve False e os coletores seguem para o
fallback (fallback_rtd.py). Para voltar ao comportamento antigo: variavel de ambiente JEV_MT5_AUTOINICIAR=1.
"""
import ctypes
import os
from ctypes import wintypes as w

CAMINHO = os.environ.get("JEV_MT5", r"C:\Program Files\Genial Investimentos MetaTrader 5\terminal64.exe")
SERVIDOR = "Genial"  # parte do nome do servidor da conta (GenialInvestimentos-PRD)
AUTOINICIAR = os.environ.get("JEV_MT5_AUTOINICIAR", "0") == "1"


def _norm(caminho):
    return os.path.normcase(os.path.abspath(caminho))


def terminal_aberto(caminho=None):
    """True se ha um processo terminal64.exe rodando a partir de `caminho` (o MT5 da Genial). Nao abre nada."""
    alvo = _norm(caminho or CAMINHO)
    k = ctypes.WinDLL("kernel32", use_last_error=True)

    class PROC(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k.OpenProcess.restype = ctypes.c_void_p
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return False
    try:
        p = PROC()
        p.dwSize = ctypes.sizeof(PROC)
        ok = k.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(p))
        while ok:
            if p.szExeFile.lower() == "terminal64.exe":
                h = k.OpenProcess(0x1000, False, p.th32ProcessID)  # PROCESS_QUERY_LIMITED_INFORMATION
                if h:
                    buf, n = ctypes.create_unicode_buffer(1024), w.DWORD(1024)
                    achou = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) and _norm(buf.value) == alvo
                    k.CloseHandle(h)
                    if achou:
                        return True
            ok = k.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(p))
    finally:
        k.CloseHandle(ctypes.c_void_p(snap))
    return False


def iniciar(mt5):
    """Como mt5.initialize(): True se conectou (ver mt5.last_error() se False). Sai (SystemExit) se o terminal estiver
    logado em outra corretora. Nao abre o terminal da Genial: sem ele aberto devolve False (ver AUTOINICIAR)."""
    existe = os.path.exists(CAMINHO)
    if existe and not AUTOINICIAR and not terminal_aberto():
        return False
    if not (mt5.initialize(path=CAMINHO) if existe else mt5.initialize()):
        return False
    conta = mt5.account_info()
    if conta is not None and SERVIDOR.lower() not in (conta.server or "").lower():
        mt5.shutdown()
        raise SystemExit(f"MT5 conectado a {conta.server} (conta {conta.login}), nao a {SERVIDOR}: abra o MT5 da Genial "
                         f"({CAMINHO})")
    return True
