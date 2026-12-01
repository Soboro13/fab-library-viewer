@echo off
setlocal DisableDelayedExpansion
"%SystemRoot%\System32\chcp.com" 65001 >nul
title Fab Library Viewer
echo 이 창을 닫으면 뷰어가 종료됩니다.

python -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 (
    set "fab_viewer_python=python"
    goto launch
)
py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 (
    set "fab_viewer_python=py -3"
    goto launch
)

echo Python 3.9 이상이 필요합니다. Python을 설치한 뒤 다시 실행하세요.
pause <con
exit /b 1

:launch
pushd "%~dp0"
if errorlevel 1 goto directory_error
%fab_viewer_python% -m fab_library_viewer view %*
set "fab_viewer_exit=%errorlevel%"
popd
if "%fab_viewer_exit%"=="0" exit /b 0
echo.
echo 뷰어를 시작하지 못했습니다. 위의 오류를 확인하세요.
pause <con
exit /b %fab_viewer_exit%

:directory_error
echo 뷰어 폴더를 열지 못했습니다.
pause <con
exit /b 1
