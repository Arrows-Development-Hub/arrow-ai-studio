@echo off
cd /d "%~dp0"
title Arrow AI Studio
python -u chat_server.py --open
if errorlevel 1 pause
