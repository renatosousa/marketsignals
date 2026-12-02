import terminal_mt5 as t


class Falso:
    """MT5 de mentira: registra se alguem tentou abrir o terminal."""
    def __init__(self):
        self.chamadas = []

    def initialize(self, **kw):
        self.chamadas.append(kw)
        return False


def test_nao_abre_terminal_fechado():
    antigo = (t.CAMINHO, t.AUTOINICIAR)
    try:
        t.CAMINHO, t.AUTOINICIAR = r"C:\Windows\System32\notepad.exe", False   # existe, mas nao e um terminal64 rodando
        m = Falso()
        assert t.iniciar(m) is False and m.chamadas == []                      # nao chamou initialize (que lancaria o MT5)
        t.AUTOINICIAR = True
        m = Falso()
        assert t.iniciar(m) is False and len(m.chamadas) == 1                  # modo antigo: tenta abrir
    finally:
        t.CAMINHO, t.AUTOINICIAR = antigo


def test_terminal_de_outro_caminho_nao_conta():
    assert t.terminal_aberto(r"C:\nao\existe\terminal64.exe") is False


if __name__ == "__main__":
    test_nao_abre_terminal_fechado()
    test_terminal_de_outro_caminho_nao_conta()
    print("ok")
