@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Creating .venv and installing dependencies...
    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt
)

".venv\Scripts\python.exe" -c "import PyInstaller" 2>nul
if errorlevel 1 (
    echo Installing PyInstaller into .venv...
    ".venv\Scripts\pip.exe" install pyinstaller
)

echo.
echo Building standalone Windows executable...
".venv\Scripts\pyinstaller.exe" ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --windowed ^
    --name "WarDogsVCSwitcher" ^
    --hidden-import "pynput.keyboard._win32" ^
    --hidden-import "pynput.mouse._win32" ^
    app.py

if errorlevel 1 (
    echo.
    echo Build failed. See errors above.
    pause
    exit /b 1
)

echo.
echo Build complete! Share this single file with your squadmates:
echo   %cd%\dist\WarDogsVCSwitcher.exe
echo.
pause
