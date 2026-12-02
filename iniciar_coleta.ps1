# Inicia um supervisor por coleta (chamado pela tarefa agendada "JevTrader-Coleta" no logon).
# Todos gravam em dados/book.db; cada coleta tem seu log em dados/supervisor_<nome>.log.
Set-Location $PSScriptRoot
New-Item -ItemType Directory -Force dados | Out-Null

# nome do log -> argumentos do rodar_coleta.py (ativo, --db, extras)
$coletas = [ordered]@{
    'WIN'           = @('WIN$', '--db', 'dados/book.db')
    # acoes nao tem historico de ticks na Genial (copy_ticks espera ~100 s e trava o MT5): agressao pelo tick ao vivo
    'BOVA11'        = @('BOVA11', '--db', 'dados/book.db', '--trades-tick')
    'BOVA11_opcoes' = @('BOVA11', '--db', 'dados/book.db', '--script', 'coletor_opcoes.py')
    # semanais do BOVA11 (W1/W2/W4/W5) pelo RTD do Profit: o MT5 da Genial deixou de listar as semanais em nov/2026.
    # Precisa do Profit aberto e logado (sem ele o coletor espera); grava nas mesmas tabelas de opcoes
    'BOVA11_semanais' = @('BOVA11', '--db', 'dados/book.db', '--script', 'coletor_opcoes_rtd.py')
    'MACRO'         = @('MACRO', '--db', 'dados/book.db', '--script', 'coletor_macro.py')
    # VIX (CBOE, atrasado ~15 min) pela cotacao publica da Cboe, sem login; substitui o coletor da IBKR
    'VIX'           = @('VIX', '--db', 'dados/book.db', '--script', 'coletor_vix.py')
    # DESATIVADO em 30/10/2026: saldo de agressao do Profit por RTD (coletor_profit_rtd.py segue no repo)
    # 'PROFIT'      = @('PROFIT', '--db', 'dados/book.db', '--script', 'coletor_profit_rtd.py')
    # corretoras do Tryd por DDE: saldo por corretora a cada 10 s + fita de negocios com corretora (coletor_tryd.py).
    # So grava com o Tryd aberto e as janelas "Saldo por corretora" e "Negocios" do WIN abertas com a exportacao DDE ligada
    'TRYD'          = @('TRYD', '--db', 'dados/book.db', '--script', 'coletor_tryd.py')
    # book do WDO pelo DDE do Tryd (janela Profundidade, 10 niveis, 1 leitura/s) enquanto nao ha MT5 (2/12/2026). Leve de
    # proposito: a versao que assinava 1.800 celulas congelava o book e a fita. Grava em sessao '*_tryd' (coletor_book_tryd.py)
    'BOOKTRYD'      = @('BOOKTRYD', '--db', 'dados/book.db', '--script', 'coletor_book_tryd.py')
    # absorcao no WDO (uma corretora segura a agressao e o preco nao anda), a cada minuto, so com a fita do Tryd; grava o
    # evento e o que o preco fez depois. Informacao do painel /dolar, nao sinal (absorcao.py)
    'ABSORCAO'      = @('ABSORCAO', '--db', 'dados/book.db', '--script', 'absorcao.py')
    # leiloes de compromissadas do BC (Tomador 09:00, 1047 12:00-12:30) e Selic: busca a cada 20 min
    'BCB'           = @('BCB', '--db', 'dados/book.db', '--script', 'coletor_bcb.py')
    # resultados dos leiloes do Tesouro (planilha do SISWEB): sobe as 08:00 (pega Extras do dia anterior), em terca/quinta
    # espera ate 12:00 e busca a cada 15 min ate a data aparecer; nos demais dias uteis, 1x por hora (coletor_leiloes.py)
    'LEILOES'       = @('LEILOES', '--db', 'dados/book.db', '--script', 'coletor_leiloes.py', '--inicio', '08:00', '--fim', '18:05')
    # desativado em 19/10/2026: so gravava o VIX e exigia o IB Gateway logado todo dia (coletor_ibkr.py segue no repo)
    # 'IBKR'        = @('IBKR', '--db', 'dados/book.db', '--script', 'coletor_ibkr.py')
    # agressao por minuto de 12 acoes + WDO (variaveis para estimar o fluxo estrangeiro; coletor_agressao.py)
    'AGRESSAO'      = @('AGRESSAO', '--db', 'dados/book.db', '--script', 'coletor_agressao.py')
    # regime do WIN a cada minuto; na partida treina o modelo do dia (modelo_regime.py)
    'REGIME'        = @('REGIME', '--db', 'dados/book.db', '--script', 'coletor_regime.py')
    # v3 (18/11/2026): Asia, Europa, futuros EUA, commodities e moedas EM pelo Yahoo, desde as 07:00; calendario macro na partida
    'GLOBAL'        = @('GLOBAL', '--db', 'dados/book.db', '--script', 'coletor_global.py', '--inicio', '07:00', '--fim', '18:30')
    # v3: watchdog das fontes (saude_coletores/saude_alertas, /api/saude); Telegram desligado (sem --telegram)
    'SAUDE'         = @('SAUDE', '--db', 'dados/book.db', '--script', 'monitor_saude.py', '--inicio', '08:50', '--fim', '18:35')
    # v3: manutencao diaria as 18:40 (fita por minuto, Parquet frio, backup do nucleo); NAO apaga nada sem --apagar
    'MANUT'         = @('MANUT', '--db', 'dados/book.db', '--script', 'manutencao_banco.py', '--inicio', '18:35', '--fim', '23:30')
    # noticias (RSS BR, BCB, Fed, Finnhub, GDELT) + sentimento FinBERT local; ver coletor_noticias.py
    # desativado de 20/10 a 18/11/2026 (faltavam feedparser/transformers/FinBERT); religado na v3 com torch CPU (2 threads)
    'NOTICIAS'      = @('NOTICIAS', '--db', 'dados/book.db', '--script', 'coletor_noticias.py', '--inicio', '06:00', '--fim', '23:30')
    # v3: estado consolidado do cockpit /v3 (estado_cockpit_v3, cenario_scores, regioes_operacionais); ciclo de 5 s no
    # pregao, 60 s no pre-mercado; valida o score do cenario na partida e depois das 18:00 (atualizador_cockpit.py)
    'COCKPIT'       = @('COCKPIT', '--db', 'dados/book.db', '--script', 'atualizador_cockpit.py', '--inicio', '07:00', '--fim', '18:40')
}

$rodando = Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -like '*rodar_coleta.py*' } | ForEach-Object { $_.CommandLine.TrimEnd() }

# dashboard (http://127.0.0.1:8050): vigia proprio, fora do horario dos coletores, reinicia se cair
$vigia = Get-CimInstance Win32_Process -Filter "Name like 'powershell%'" | Where-Object { $_.CommandLine -like '*vigiar_dashboard.ps1*' }
if (-not $vigia) {
    Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "$PSScriptRoot\vigiar_dashboard.ps1") `
        -WorkingDirectory $PSScriptRoot -WindowStyle Hidden `
        -RedirectStandardOutput 'dados\vigia_dashboard.log' -RedirectStandardError 'dados\vigia_dashboard.log.err'
}

foreach ($nome in $coletas.Keys) {
    $args_coleta = $coletas[$nome]
    # nao inicia uma segunda copia do mesmo supervisor (mesmos argumentos)
    if ($rodando | Where-Object { $_.EndsWith("rodar_coleta.py $($args_coleta -join ' ')") }) { continue }
    $log = "dados\supervisor_$nome.log"
    Start-Process -FilePath "$PSScriptRoot\.venv\Scripts\python.exe" -ArgumentList (@('-u', 'rodar_coleta.py') + $args_coleta) `
        -WorkingDirectory $PSScriptRoot -WindowStyle Hidden `
        -RedirectStandardOutput $log -RedirectStandardError "$log.err"
}
