@echo off
setlocal
set "ATLAS_PY=%LOCALAPPDATA%\OCRScenarioAtlas\venv\Scripts\python.exe"
if not exist "%ATLAS_PY%" (
  python -m venv "%LOCALAPPDATA%\OCRScenarioAtlas\venv"
  if errorlevel 1 goto failed
)
"%ATLAS_PY%" -c "import markdown, yaml" >nul 2>nul
if errorlevel 1 (
  "%ATLAS_PY%" -m pip install --disable-pip-version-check Markdown==3.8.2 PyYAML==6.0.3
  if errorlevel 1 goto failed
)
set PYTHONUTF8=1
"%ATLAS_PY%" "%~dp0..\..\tools\scenario_map\serve.py"
if errorlevel 1 goto failed
exit /b 0
:failed
echo Could not start the OCR atlas. The offline HTML is available in this folder.
pause
exit /b 1
