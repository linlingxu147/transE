@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

rem 一次性环境搭建：建 venv + 装锁定版本 + 补 conda venv 缺失的 python DLL
rem 基础解释器优先级：环境变量 BASEPY > py 启动器(3.13) > PATH 里的 python

set "BASEPY=%BASEPY%"
if not defined BASEPY (
    py -3.13 -c "import sys;print(sys.executable)" >"%TEMP%\transe_basepy.txt" 2>nul
    if exist "%TEMP%\transe_basepy.txt" (
        set /p BASEPY=<"%TEMP%\transe_basepy.txt"
        del "%TEMP%\transe_basepy.txt" >nul 2>&1
    )
)
if not defined BASEPY (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        set "BASEPY=%%P"
        goto :got_basepy
    )
)
:got_basepy
if not defined BASEPY (
    echo [错误] 没有找到 Python。
    echo 请先安装 Python 3.13 64 位（https://www.python.org/downloads/windows/），
    echo 安装时勾选 "Add Python to PATH"；若装在别处，可先执行：
    echo     set BASEPY=C:\path\to\python.exe
    echo 再运行本脚本。
    pause
    exit /b 1
)
echo 基础解释器：%BASEPY%

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 创建虚拟环境 ...
    "%BASEPY%" -m venv .venv || goto :fail
) else (
    echo [1/3] 虚拟环境已存在，跳过
)

echo [2/3] 安装依赖（清华源）...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt || goto :fail

echo [3/3] 补齐 python3.dll / python313.dll ...
rem conda 建 venv 时不会复制这两个 DLL，abi3 扩展会找不到 python3.dll
for %%D in (python3.dll python313.dll) do (
    if not exist ".venv\Scripts\%%D" (
        for %%P in ("%BASEPY%") do copy /y "%%~dpP%%D" ".venv\Scripts\" >nul 2>&1
    )
)

echo.
echo 验证 PySide6 ...
".venv\Scripts\python.exe" -c "from PySide6.QtWidgets import QApplication; import PySide6; print('PySide6 OK', PySide6.__version__)" || goto :fail
echo.
echo 环境就绪，双击 run.bat 启动。
echo 首次使用请到「模型」页下载一个翻译模型（推荐 OPUS-MT int8，123 MB）。
pause
exit /b 0

:fail
echo.
echo [失败] 上面有报错，环境未就绪。
pause
exit /b 1
