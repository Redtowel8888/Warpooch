@echo off
cd /d "%~dp0"
title War Dogs Discord Bot Server
if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Creating .venv and installing dependencies...
    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt
)
if not exist ".env" (
    echo.
    echo [Setup] No .env file found. Creating .env from .env.example...
    copy /Y ".env.example" ".env" >nul
    echo Please open .env, paste your DISCORD_BOT_TOKEN ^(and optional DEV_GUILD_ID^), save, and run run_bot.bat again.
    echo.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" bot_server.py
pause
