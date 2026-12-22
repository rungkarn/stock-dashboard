@echo off
REM Refresh closing prices (Yahoo) and dividend / XR / XW / fundamentals (set.or.th),
REM then push to GitHub. The two parts are independent; exit code is non-zero if any fails.
REM Must run on a PC in Thailand (set.or.th blocks cloud IPs). Safe to run any time:
REM today's price bar is skipped until 17:15 Thai time. GitHub Actions is the backup for
REM prices and redeploys the page after the push. Log: logs\set_refresh.log
REM Override the interpreter with:  set PY=C:\path\to\python.exe
setlocal
cd /d "%~dp0.."
if not defined PY set "PY=%LOCALAPPDATA%\miniforge3\envs\stock\python.exe"
if not exist "%PY%" set "PY=python"
if not exist logs mkdir logs
set "PYTHONIOENCODING=utf-8"
call :main >> "logs\set_refresh.log" 2>&1
exit /b %ERRORLEVEL%

:main
echo ==== %DATE% %TIME% ====
REM If an earlier push failed, the Actions bot may have committed the same files since.
REM Only when every unpushed commit is a "data:" one, let the local data win on a clash.
set "OURS="
git log --format=%%s origin/main..HEAD | findstr /v /b "data:" >nul || set "OURS=-X theirs"
git pull --rebase --autostash %OURS% origin main
if errorlevel 1 (
  echo ABORT: git pull failed
  exit /b 1
)
set "FAIL=0"
set "MADE=0"
call :prices
if errorlevel 1 set "FAIL=1"
call :setinfo
if errorlevel 1 set "FAIL=1"
if "%MADE%"=="0" goto done
call :push
if errorlevel 1 set "FAIL=1"
:done
echo Done, exit code %FAIL%.
exit /b %FAIL%

REM "||" also catches the negative exit codes of a crash, "if errorlevel 1" does not.
:prices
set "GEN=data/prices data/summary.json data/backtest.json data/weekly.json data/weekly.md"
"%PY%" scripts\fetch_prices.py --closes-only || goto prices_fail
"%PY%" scripts\backtest.py || goto prices_fail
"%PY%" scripts\weekly_summary.py || goto prices_fail
"%PY%" scripts\check_data.py || goto prices_fail
git add %GEN% || goto prices_fail
REM summary/backtest/weekly get a new timestamp on every run: only new price data counts
git diff --cached --quiet -- data/prices
if not errorlevel 1 goto prices_none
git commit -m "data: prices (PC) %DATE%" -- %GEN% || goto prices_fail
set "MADE=1"
exit /b 0

:prices_none
echo No new prices.
call :restore
exit /b 0

:prices_fail
echo FAILED: price step
call :restore
exit /b 1

:restore
REM generated files only - never touch anything else in the working tree
git reset -q -- %GEN%
git checkout -q -- %GEN%
git clean -fq -- data/prices
exit /b 0

:setinfo
"%PY%" scripts\fetch_set_info.py || goto setinfo_fail
git add data/set_info.json data/set_info || goto setinfo_fail
git diff --cached --quiet -- data/set_info.json data/set_info
if not errorlevel 1 (
  echo No SET changes.
  exit /b 0
)
git commit -m "data: SET dividends/corporate actions %DATE%" -- data/set_info.json data/set_info || goto setinfo_fail
set "MADE=1"
exit /b 0

:setinfo_fail
echo FAILED: SET step
exit /b 1

:push
git push origin main && goto pushed
REM the Actions bot may have pushed prices meanwhile - rebase once and retry.
REM -X theirs: on a clash in a generated file, the commit made here wins.
git pull --rebase --autostash -X theirs origin main || goto push_undo
git push origin main && goto pushed
goto push_fail
:push_undo
git rebase --abort
:push_fail
echo ABORT: git push failed
exit /b 1
:pushed
echo OK pushed.
exit /b 0
