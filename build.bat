@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 1/3 Instalando dependencias ===
python -m pip install --upgrade pip
python -m pip install -r requirements.txt || goto :erro
echo.
echo === 2/3 Gerando o executavel (PyInstaller) ===
python -m PyInstaller app.spec --noconfirm --clean || goto :erro
echo.
echo === 3/3 Gerando o instalador (Inno Setup) ===
set "ISCC="
for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%P set "ISCC=%%~P"
if not defined ISCC (
  echo.
  echo Inno Setup nao encontrado. O programa ja funciona em: dist\CofreContabil\CofreContabil.exe
  echo Para gerar o instalador, instale o Inno Setup 6 ^(gratis: https://jrsoftware.org/isdl.php^) e rode este arquivo de novo.
  pause & exit /b 0
)
"%ISCC%" installer.iss || goto :erro
echo.
echo PRONTO! Instalador em: installer\CofreContabil-Setup.exe
pause & exit /b 0
:erro
echo.
echo FALHOU. Veja a mensagem de erro acima.
pause & exit /b 1
