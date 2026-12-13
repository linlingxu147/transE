@echo off
setlocal EnableExtensions
chcp 936 >nul 2>&1
cd /d "%~dp0"

rem ============================================================
rem transE source-package setup (Windows 10/11 x64)
rem usage: double-click, or setup.bat --run to launch after setup
rem idempotent: keep existing .venv / deps / settings.json / data / models
rem ============================================================

set "RUN_AFTER="
if /I "%~1"=="--run" set "RUN_AFTER=1"
if /I "%~1"=="-r" set "RUN_AFTER=1"

set "PY_VERSION=3.13.9"
set "PY_URL=https://www.python.org/ftp/python/%PY_VERSION%/python-%PY_VERSION%-amd64.exe"
set "PY_TARGET=%LOCALAPPDATA%\Programs\Python\Python313"
set "PY_INSTALLER=%TEMP%\transe-python-%PY_VERSION%-amd64.exe"
set "PIP_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple"

rem base interpreter priority: BASEPY > py launcher 3.13 > python on PATH
rem if missing, not 3.13, or not 64-bit, install official Python 3.13.9
set "BASEPY=%BASEPY%"
if defined BASEPY set "BASEPY=%BASEPY:"=%"

if not defined BASEPY (
    py -3.13 -c "import sys;print(sys.executable)" >"%TEMP%\transe_basepy.txt" 2>nul
    if exist "%TEMP%\transe_basepy.txt" (
        for %%F in ("%TEMP%\transe_basepy.txt") do if %%~zF GTR 0 set /p BASEPY=<"%TEMP%\transe_basepy.txt"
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
if not defined BASEPY goto :install_python
if not exist "%BASEPY%" goto :install_python

rem project requires Python 3.13 x64 (PySide6 6.9.2 / rapidocr 1.2.3)
"%BASEPY%" -c "import sys" >nul 2>&1
if errorlevel 1 goto :bad_python
"%BASEPY%" -c "import sys;raise SystemExit(0 if sys.version_info[:2]==(3,13) and sys.maxsize>2**32 else 1)" >nul 2>&1
if errorlevel 1 goto :wrong_python
goto :have_python

:bad_python
echo.
echo [提示] 找到的 Python 不可用：%BASEPY%
set "BASEPY="
goto :install_python

:wrong_python
echo.
echo [提示] 找到的 Python 不是 3.13 64 位：%BASEPY%
echo        项目依赖锁定 Python 3.13 x64，将自动安装 3.13.9。
set "BASEPY="
goto :install_python

:install_python
echo.
echo 没有找到可用的 Python 3.13 x64，准备自动安装 Python %PY_VERSION% ...
echo 下载：%PY_URL%
echo 安装到：%PY_TARGET% （仅当前用户，不需要管理员权限）
if exist "%PY_INSTALLER%" (
    for %%F in ("%PY_INSTALLER%") do if %%~zF LSS 10000000 del "%PY_INSTALLER%" >nul 2>&1
)
if not exist "%PY_INSTALLER%" goto :download_python
goto :run_installer

:download_python
echo 正在下载，请稍候（约 28 MB）...
where curl >nul 2>&1
if errorlevel 1 goto :download_ps
curl.exe -L --fail --silent --show-error -o "%PY_INSTALLER%" "%PY_URL%"
if errorlevel 1 goto :download_fail
goto :check_installer

:download_ps
powershell -NoProfile -Command "Invoke-WebRequest -Uri '%PY_URL%' -OutFile '%PY_INSTALLER%'"
if errorlevel 1 goto :download_fail

:check_installer
if not exist "%PY_INSTALLER%" goto :download_fail
for %%F in ("%PY_INSTALLER%") do if %%~zF LSS 10000000 goto :download_fail

:run_installer
echo 正在静默安装 Python，请稍候 ...
"%PY_INSTALLER%" /quiet InstallAllUsers=0 PrependPath=0 Include_test=0 Include_launcher=0 TargetDir="%PY_TARGET%"
if errorlevel 1 goto :install_fail
del "%PY_INSTALLER%" >nul 2>&1
set "BASEPY=%PY_TARGET%\python.exe"
if not exist "%BASEPY%" goto :install_fail
"%BASEPY%" -c "import sys;raise SystemExit(0 if sys.version_info[:2]==(3,13) and sys.maxsize>2**32 else 1)" >nul 2>&1
if errorlevel 1 goto :install_fail
echo Python %PY_VERSION% 安装完成。

:have_python
echo.
echo 基础解释器：%BASEPY%

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys;raise SystemExit(0 if sys.version_info[:2]==(3,13) and sys.maxsize>2**32 else 1)" >nul 2>&1
    if errorlevel 1 (
        echo [错误] 现有 .venv 不是 Python 3.13 64 位。
        echo        为避免破坏已有环境，脚本不会自动删除它。
        echo        请先把 .venv 改名或删除，再重新运行 setup.bat。
        goto :fail
    )
    echo [1/6] 虚拟环境已存在，跳过创建
) else (
    echo [1/6] 创建虚拟环境 .venv ...
    "%BASEPY%" -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建 .venv 失败。请确认当前目录可写，且基础解释器完整。
        goto :fail
    )
)

echo [2/6] 升级 pip ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input --upgrade pip -i "%PIP_MIRROR%"
if errorlevel 1 (
    echo [提示] 镜像源升级 pip 失败，改用官方源重试 ...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input --upgrade pip
    if errorlevel 1 (
        echo [错误] pip 升级失败。请检查网络或代理后重新运行 setup.bat。
        goto :fail
    )
)

if not exist "requirements.txt" (
    echo [错误] 缺少 requirements.txt，请确认源码包解压完整。
    goto :fail
)
echo [3/6] 安装依赖（首次约需数分钟）...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input -i "%PIP_MIRROR%" -r requirements.txt
if errorlevel 1 (
    echo [提示] 镜像源安装失败，改用官方源重试 ...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-input -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败。请检查网络、代理和磁盘空间后重新运行 setup.bat。
        goto :fail
    )
)

echo [4/6] 补齐 python3.dll / python313.dll ...
rem conda venv does not copy these DLLs; abi3 extensions need python3.dll
set "DLL_COPIED="
for %%D in (python3.dll python313.dll) do (
    if not exist ".venv\Scripts\%%D" (
        for %%P in ("%BASEPY%") do copy /y "%%~dpP%%D" ".venv\Scripts\" >nul 2>&1
        if exist ".venv\Scripts\%%D" set "DLL_COPIED=1"
    )
)
if defined DLL_COPIED (
    echo   已从基础解释器补齐缺失 DLL
) else (
    echo   无需补齐
)
if not exist ".venv\Scripts\python3.dll" (
    echo [警告] 未能补齐 python3.dll；若校验报 PySide6 导入失败，请换用官方 CPython 3.13 后重试。
)

echo [5/6] 初始化 data/、models/ 与默认配置 ...
if not exist "data" (
    mkdir "data"
    if errorlevel 1 (
        echo [错误] 创建 data/ 失败，请确认当前目录可写。
        goto :fail
    )
)
if not exist "models" (
    mkdir "models"
    if errorlevel 1 (
        echo [错误] 创建 models/ 失败，请确认当前目录可写。
        goto :fail
    )
)
if exist "settings.json" (
    echo   settings.json 已存在，保留现有配置
) else (
    if exist "settings.example.json" (
        copy /y "settings.example.json" "settings.json" >nul
        if errorlevel 1 (
            echo [错误] 生成 settings.json 失败，请确认当前目录可写。
            goto :fail
        )
        echo   已生成 settings.json（默认配置，可在界面里修改）
    ) else (
        echo [错误] 缺少 settings.example.json，无法生成默认配置。
        goto :fail
    )
)

echo [6/6] 校验关键依赖 ...
if exist "tools\check_env.py" (
    ".venv\Scripts\python.exe" "tools\check_env.py"
    if errorlevel 1 goto :fail
) else (
    echo [警告] 缺少 tools\check_env.py，只校验 PySide6 ...
    ".venv\Scripts\python.exe" -c "import PySide6; from PySide6.QtWidgets import QApplication; print('PySide6 OK', PySide6.__version__)"
    if errorlevel 1 goto :fail
)

echo.
echo ============================================================
echo 环境就绪。
echo   Python  : %BASEPY%
echo   虚拟环境: %CD%\.venv
echo   配置    : %CD%\settings.json
echo.
echo 模型不会随源码包自动下载：
echo   1) 启动后在「模型」页选择并下载（推荐 OPUS-MT int8，约 123 MB）
echo   2) 或手动放到 %LOCALAPPDATA%\transE\models\ 下（按类型/模型 ID 建目录）
echo      也可以用环境变量 TRANSE_MODELS_DIR 指向自定义模型目录
echo ============================================================

if defined RUN_AFTER (
    echo.
    echo 启动 transE ...
    start "" "%~dp0.venv\Scripts\pythonw.exe" -m app
    exit /b 0
)

echo.
echo 日常启动：双击 run.bat；或者运行 setup.bat --run
pause
exit /b 0

:download_fail
echo [错误] Python 下载失败。请检查网络后重试，或手动安装 Python 3.13 64 位。
echo        也可先执行 set BASEPY=C:\path\to\python.exe 指定已有解释器。
del "%PY_INSTALLER%" >nul 2>&1
goto :fail

:install_fail
echo [错误] Python 静默安装失败。请手动安装 Python 3.13 64 位后重跑本脚本。
goto :fail

:fail
echo.
echo [失败] 环境未就绪。请根据上面的报错处理后重新运行 setup.bat。
pause
exit /b 1
