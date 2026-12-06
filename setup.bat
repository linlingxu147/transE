@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem 一次性环境搭建：建 venv + 装锁定版本 + 补 conda venv 缺失的 python DLL
set "BASEPY=E:\anaconda\python.exe"
if not exist "%BASEPY%" (
    echo [错误] 找不到基础解释器 %BASEPY%
    echo 请编辑本文件，把 BASEPY 改成你机器上的 python.exe 路径
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 创建虚拟环境 ...
    "%BASEPY%" -m venv .venv || goto :fail
) else (
    echo [1/3] 虚拟环境已存在，跳过
)

echo [2/3] 安装依赖（清华源）...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt || goto :fail

echo [3/3] 补齐 python3.dll / python313.dll ...
rem 从 conda 建 venv 时不会复制这两个 DLL，abi3 扩展会找不到 python3.dll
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
pause
exit /b 0

:fail
echo.
echo [失败] 上面有报错，环境未就绪。
pause
exit /b 1
