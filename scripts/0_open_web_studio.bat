@echo off
chcp 65001 >nul
cd /d d:\ToolsAuto
set PYTHONPATH=d:\ToolsAuto\src
python -m toolsauto.cli web --host 127.0.0.1 --port 8787
pause
