@echo off
setlocal enabledelayedexpansion

REM ============================================================================
REM Script pronto para o Windows Task Scheduler (ex: 08:00 e 20:00 diariamente)
REM Executa o Monitor de Passagens Aereas usando o ambiente virtual local.
REM ============================================================================

cd /d "%~dp0"

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

set "PYTHON_EXE=%~dp0venv\Scripts\python.exe"

if not exist "%PYTHON_EXE%" (
    echo [ERRO] Ambiente virtual nao encontrado em "%PYTHON_EXE%".
    echo Execute: python -m venv venv ^&^& venv\Scripts\pip install -r requirements.txt
    exit /b 1
)

"%PYTHON_EXE%" "%~dp0main.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

exit /b %EXIT_CODE%
