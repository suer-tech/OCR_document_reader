@echo off
setlocal
pushd "%~dp0..\..\tools\scenario_map" || exit /b 1
set "ATLAS_PY=%CD%\.venv\Scripts\python.exe"
set "PYTHONUTF8=1"

where git.exe >nul 2>nul || goto need_git
where node.exe >nul 2>nul || goto need_node
where npm.cmd >nul 2>nul || goto need_node
if exist "%ATLAS_PY%" goto check_python
py -3.11 -c "import sys; sys.exit(sys.version_info[:2] != (3, 11))" >nul 2>nul
if errorlevel 1 goto try_python
py -3.11 -m venv .venv || goto failed
goto check_python

:try_python
python -c "import sys; sys.exit(sys.version_info[:2] != (3, 11))" >nul 2>nul || goto need_python
python -m venv .venv || goto failed

:check_python
"%ATLAS_PY%" -c "import sys; sys.exit(sys.version_info[:2] != (3, 11))" || goto wrong_venv
"%ATLAS_PY%" -c "import markdown, yaml; from importlib.metadata import version; assert version('Markdown') == '3.8.2' and version('PyYAML') == '6.0.3'" >nul 2>nul
if errorlevel 1 (
  "%ATLAS_PY%" -m pip install --disable-pip-version-check Markdown==3.8.2 PyYAML==6.0.3
  if errorlevel 1 goto failed
)
node -e "require('@viz-js/viz'); if (require('./node_modules/@viz-js/viz/package.json').version !== require('./package.json').dependencies['@viz-js/viz']) process.exit(1)" >nul 2>nul
if errorlevel 1 (
  call npm.cmd ci --ignore-scripts --no-audit --no-fund
  if errorlevel 1 goto failed
)
cd ..\..
"%ATLAS_PY%" tools\scenario_map\serve.py %*
if errorlevel 1 goto failed
popd
exit /b 0

:need_git
echo Install Git for Windows and reopen this launcher.
goto failed
:need_node
echo Install Node.js with npm and reopen this launcher.
goto failed
:need_python
echo Install Python 3.11 with the Python launcher or add Python 3.11 to PATH.
goto failed
:wrong_venv
echo Recreate tools\scenario_map\.venv using Python 3.11.
:failed
echo You can open DOCUMENT_PROCESSING_SCENARIOS.html directly in docs\wiki.
popd
if "%~1"=="" pause
exit /b 1
