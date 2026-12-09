@echo off
chcp 65001 >nul
cd /d d:\ToolsAuto
set PYTHONPATH=d:\ToolsAuto\src

echo =======================================================================
echo   ToolsAuto — Tool chuyen Link Sub My (EN) -> Sub Viet + Voice AI
echo =======================================================================
echo.
set /p YT_URL=Dan link YouTube (hoac bam Enter de mo giao dien Web Studio): 

if "%YT_URL%"=="" (
    echo Dang mo giao dien Web Studio tai http://127.0.0.1:8787/#dub ...
    start "" "http://127.0.0.1:8787/#dub"
    python -m toolsauto.cli web --host 127.0.0.1 --port 8787 --no-browser
    goto :eof
)

echo.
echo Dang kiem tra & chuyen Sub My sang Sub Viet + giong doc AI tieng Viet...
python -m toolsauto.cli dub "%YT_URL%" --mode auto_en
echo.
echo Thanh pham (MP4 + .vi.srt + .vi.mp3) luu trong: d:\ToolsAuto\output\dubbed\
pause
