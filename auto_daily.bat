@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

cd /d %~dp0
if not exist "logs" mkdir "logs"

rem Log file path passed in from the outer wrapper
set LOG_FILE=%~1
if "%LOG_FILE%"=="" set LOG_FILE=logs\pipeline_fallback.log

rem ============================================================
rem API KEYS CONFIGURATION - no spaces around the equals sign
rem ============================================================
set CMC_API_KEY=466867b52993493bac0d01d380ac0def
set EIA_API_KEY=FJKjmCFbkjTfMFThqHQLTFrW8WgKnQ L8KfWnGJw8
set EULERPOOL_API_KEY=eu_prod_1795440110977_uj3ftzpb00d

echo ========================================================
echo   GMRE 4.1 Daily Pipeline Engine
echo ========================================================
echo ======================================================== >> "%LOG_FILE%"
echo   GMRE 4.1 Daily Pipeline Engine >> "%LOG_FILE%"
echo ======================================================== >> "%LOG_FILE%"

call :run "1/16" "Data correction FRED/WTI/GOLD" "engines_v3\data_correction.py"
if %errorlevel% neq 0 goto :fail

call :run "1.5/16" "Realtime market data SP500/VIX" "collectors\realtime_market.py"

call :run "2/16" "Enhanced liquidity data" "collectors\enhanced_data.py"

echo.
echo [2.1/16] Multi-source redundancy collectors...
call :run "2.1/16" "CoinGecko" "collectors\coingecko_collector.py"
call :run "2.1/16" "BIS" "collectors\bis_collector.py"
call :run "2.1/16" "NYFed EFFR" "collectors\nyfed_effr_collector.py"
call :run "2.1/16" "TwelveData" "collectors\twelvedata_collector.py"

rem New data sources
call :run "2.1/16" "CoinMarketCap" "collectors\cmc_collector.py"
call :run "2.1/16" "EIA Energy" "collectors\eia_collector.py"
call :run "2.1/16" "Eulerpool" "collectors\eulerpool_collector.py"

call :run "2.5/16" "Global data sanitizer" "tools\data_sanitizer.py"
if %errorlevel% neq 0 goto :fail

call :run "3/16" "Smart gap check for market history" "tools\check_and_backfill.py"

echo.
echo [4/16] Sync feishu snapshot [DISABLED]

call :run "5/16" "Compute percentiles" "tools\compute_percentile.py"
if %errorlevel% neq 0 goto :fail

call :run "6/16" "Contagion engine" "engines_v3\contagion_engine.py"

call :run "7/16" "CAPS commodity collection" "collectors\caps_collector.py"
call :run "7/16" "Sync commodity github" "tools\sync_commodity_github.py"

call :run "8/16" "LTI engine" "engines_v3\lti_engine.py"

call :run "8.1/16" "Deribit skew collection" "collectors\deribit_skew.py"
call :run "8.2/16" "Hyperliquid depth collection" "collectors\hyperliquid_depth.py"
call :run "8.3/16" "Extra macro Gas/Rebar/VXV" "collectors\extra_macro.py"
call :run "8.5/16" "Copper spread engine" "engines_v3\spread_engine.py"

call :run "8.9/16" "DXY proxy top-up" "tools\backfill_dxy_proxy.py" --apply

call :run "9/16" "GMRE V4 main engine" "engines_v3\run_v4.py"
rem run_v4 exit codes: 0=normal; 4=archive failed but decision still produced.
rem Do not abort here; record it and decide final exit code after report and push,
rem so that an archive failure is not reported as success.
set "V4_RC=%errorlevel%"
if not "%V4_RC%"=="0" echo [WARN] GMRE V4 exit code = %V4_RC% ，继续跑报告与推送，最终以非零码退出

call :run "10/16" "Daily report" "engines_v3\generate_report.py"
call :run "11/16" "Brier calibration" "engines_v3\calibration_tracker.py"
call :run "12/16" "Data freshness check" "tools\check_freshness.py"
call :run "13/16" "Push to Feishu" "tools\send_local_feishu.py"

echo ========================================================
if not "%V4_RC%"=="0" goto :partial

echo   Pipeline completed successfully
echo ========================================================
echo ======================================================== >> "%LOG_FILE%"
echo   Pipeline completed successfully >> "%LOG_FILE%"
echo ======================================================== >> "%LOG_FILE%"
exit /b 0

:partial
echo   Pipeline FINISHED WITH ERRORS (GMRE V4 exit code %V4_RC%)
echo ========================================================
echo ======================================================== >> "%LOG_FILE%"
echo   Pipeline FINISHED WITH ERRORS (GMRE V4 exit code %V4_RC%) >> "%LOG_FILE%"
echo ======================================================== >> "%LOG_FILE%"
exit /b %V4_RC%

rem ============================================================
rem Subroutine for execution (tee via temporary file)
rem ============================================================
:run
if not exist "%~3" exit /b 0
echo.
echo [%~1] %~2
echo [%~1] %~2 >> "%LOG_FILE%"

rem Have Python write its log into a temp file first
.venv\Scripts\python.exe -u -X utf8 "%~3" %~4 > logs\temp_run.log 2>&1

rem IMPORTANT: keep this errorlevel capture OUTSIDE any parenthesized block.
rem Inside a block the child exit code is lost because errorlevel expands at
rem parse time, which would turn an archive failure into a false success.
set "ERR_LVL=%errorlevel%"
echo   exit_code=%ERR_LVL% >> "%LOG_FILE%"

rem Copy the temp log to screen and to the final log, both in UTF-8,
rem so that UTF-16 mixing does not hide keywords in the log file.
powershell -NoProfile -Command "Get-Content -Path logs\temp_run.log -Encoding utf8 | Out-File -FilePath '%LOG_FILE%' -Append -Encoding utf8"

del logs\temp_run.log
exit /b %ERR_LVL%

:fail
echo.
echo FATAL: Execution failed, pipeline aborted!
echo FATAL: Execution failed, pipeline aborted! >> "%LOG_FILE%"
exit /b 1