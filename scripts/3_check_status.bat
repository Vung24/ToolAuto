@echo off
chcp 65001 >nul
cd /d d:\ToolsAuto
set PYTHONPATH=d:\ToolsAuto\src
python -m toolsauto.cli status
pause
