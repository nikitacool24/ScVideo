@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting Webdriver Torso ARG Bot in 24/7 mode...
echo First upload will occur after a 50-60 minute cooldown.
echo Logs are written to arg_bot.log
python main.py
pause
