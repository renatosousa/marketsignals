"""Assinatura DDE (XTYP_ADVSTART) do Tryd/Profit: o servidor AVISA cada celula que muda, como o Excel faz com um link.

SEM USO: com 1.800 itens assinados o Tryd congelou o book e a fita em 1 a 5 min (2/12/2026). Ver coletor_book_tryd.py.

Para o book isso importa: ler 600 celulas uma a uma (dde_tryd.Dde.ler) leva 1 a 2 s e o WIN anda varios pontos nesse
tempo, entao a "foto" saia incoerente (compra >= venda). Aqui o espelho local se atualiza celula a celula, em tempo real
(~400 atualizacoes/s para 180 itens, medido em 2/12/2026), e ler o espelho e instantaneo.

O DDEML entrega as notificacoes por mensagens da propria thread: quem usa precisa chamar `bombear()` com frequencia (no lugar
de time.sleep) e na MESMA thread que criou o objeto.
"""
import ctypes
import time
from ctypes import wintypes as w

SERVICO = "profitchart"
XTYP_ADVSTART, XTYP_ADVDATA, XTYP_DISCONNECT = 0x1030, 0x4010, 0x80C0
CF_TEXT, CP_WINUNICODE, DDE_FACK = 1, 1200, 0x8000
PM_REMOVE = 1

_u = ctypes.WinDLL("user32")
_vp = ctypes.c_void_p
_CB = ctypes.WINFUNCTYPE(_vp, w.UINT, w.UINT, _vp, _vp, _vp, _vp, _vp, _vp)

_u.DdeInitializeW.argtypes, _u.DdeInitializeW.restype = [ctypes.POINTER(w.DWORD), _CB, w.DWORD, w.DWORD], w.UINT
_u.DdeCreateStringHandleW.argtypes, _u.DdeCreateStringHandleW.restype = [w.DWORD, w.LPCWSTR, ctypes.c_int], _vp
_u.DdeFreeStringHandle.argtypes = [w.DWORD, _vp]
_u.DdeConnect.argtypes, _u.DdeConnect.restype = [w.DWORD, _vp, _vp, _vp], _vp
_u.DdeClientTransaction.argtypes = [_vp, w.DWORD, _vp, _vp, w.UINT, w.UINT, w.DWORD, ctypes.POINTER(w.DWORD)]
_u.DdeClientTransaction.restype = _vp
_u.DdeGetData.argtypes, _u.DdeGetData.restype = [_vp, _vp, w.DWORD, w.DWORD], w.DWORD
_u.DdeQueryStringW.argtypes, _u.DdeQueryStringW.restype = [w.DWORD, _vp, ctypes.c_wchar_p, w.DWORD, ctypes.c_int], w.DWORD
_u.DdeDisconnect.argtypes = [_vp]
_u.DdeUninitialize.argtypes = [w.DWORD]
_u.PeekMessageW.argtypes = [ctypes.POINTER(w.MSG), _vp, w.UINT, w.UINT, w.UINT]
_u.DispatchMessageW.argtypes = [ctypes.POINTER(w.MSG)]
_u.TranslateMessage.argtypes = [ctypes.POINTER(w.MSG)]


def texto_para_valor(txt):
    """Texto do DDE (virgula decimal) -> int/float; o que nao for numero fica como texto sem as pontas."""
    from dde_tryd import valor
    return valor(txt)


class Assinatura:
    """Espelho local de itens DDE de um servico/topico, mantido por notificacao do servidor."""

    def __init__(self, topico, servico=SERVICO):
        self.topico, self.servico = topico, servico
        self.texto, self.atualizacoes, self.caiu = {}, 0, False
        self.inst, self.conv, self._hs, self._msg = w.DWORD(0), None, {}, w.MSG()
        self._cb = _CB(self._notificacao)
        r = _u.DdeInitializeW(ctypes.byref(self.inst), self._cb, 0x10, 0)  # APPCMD_CLIENTONLY
        if r:
            raise OSError(f"DdeInitialize falhou (erro {r})")
        self.conv = _u.DdeConnect(self.inst.value, self._hsz(servico), self._hsz(topico), None)
        if not self.conv:
            _u.DdeUninitialize(self.inst.value)
            raise OSError(f"DDE {servico}|{topico} indisponivel: Tryd/Profit fechado?")

    def _hsz(self, s):
        if s not in self._hs:
            self._hs[s] = _u.DdeCreateStringHandleW(self.inst.value, s, CP_WINUNICODE)
        return self._hs[s]

    def _notificacao(self, tipo, fmt, hconv, h1, h2, hdata, d1, d2):
        if tipo == XTYP_ADVDATA and hdata:
            n = _u.DdeGetData(hdata, None, 0, 0)
            buf = ctypes.create_string_buffer(n)
            _u.DdeGetData(hdata, buf, n, 0)
            nome = ctypes.create_unicode_buffer(256)
            _u.DdeQueryStringW(self.inst.value, h2, nome, 256, CP_WINUNICODE)
            self.texto[nome.value] = buf.value.decode("latin-1").strip("\x00\r\n\t ")
            self.atualizacoes += 1
            return DDE_FACK
        if tipo == XTYP_DISCONNECT:
            self.caiu = True
        return 0

    def assinar(self, itens, timeout_ms=3000):
        """Pede aviso de cada item; devolve quantos o servidor aceitou."""
        res, ok = w.DWORD(0), 0
        for item in itens:
            ok += bool(_u.DdeClientTransaction(None, 0, self.conv, self._hsz(item), CF_TEXT, XTYP_ADVSTART, timeout_ms,
                                               ctypes.byref(res)))
        return ok

    def bombear(self, segundos=0.0):
        """Processa as notificacoes pendentes por `segundos` (no lugar de time.sleep)."""
        fim = time.time() + segundos
        while True:
            while _u.PeekMessageW(ctypes.byref(self._msg), None, 0, 0, PM_REMOVE):
                _u.TranslateMessage(ctypes.byref(self._msg))
                _u.DispatchMessageW(ctypes.byref(self._msg))
            if time.time() >= fim:
                return
            time.sleep(0.002)

    def valor(self, item):
        t = self.texto.get(item)
        return None if t is None else texto_para_valor(t)

    def fechar(self):
        try:
            if self.conv:
                _u.DdeDisconnect(self.conv)
            _u.DdeUninitialize(self.inst.value)
        except Exception:
            pass
        self.conv = None
