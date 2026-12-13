# 运行时：内存与子进程

两件事都不是界面问题，但都会让程序「窗口一闪就没了」。记在这里，省得下次再从
OpenBLAS 的报错开始倒推。

---

## 1. 提交内存不够时，原生库会直接 abort

Windows 的「提交」上限 = 物理内存 + 页面文件。`Win32_OperatingSystem` 里的
`FreePhysicalMemory` 只说明还有多少**物理页空闲**，不代表还能提交——
这台机器出现过「物理空闲 14 GB、提交只剩 1.9 GB」的状态。

这时 onnxruntime / OpenBLAS 的分配失败不会抛 Python 异常，而是 `abort()`：

```
OpenBLAS error: Memory allocation still failed after 10 retries, giving up.
memory allocation of 8388608 bytes failed
```

进程直接死，`try/except` 拦不住，faulthandler 也只来得及打一行。

处理：

- `app/meminfo.py` 读 `ullAvailPageFile`（真正的提交余量）。
- 启动时量一次：< 1000 MB 跳过声纹预热，< 1800 MB 跳过本地模型自动加载，
  在「实时」页写一行说明，不硬上。
- `app/__init__.py` 把 BLAS 线程数封到 8：24 逻辑核时 OpenBLAS 会按核数
  每线程铺一份工作缓存，一次性要，分配器直接失败。`run.bat` 里也设了一遍。

## 2. llama-server 是 2.2 GB 的子进程，崩一次留一份

引擎每次 `_boot` 起一个 `llama-server.exe`（常驻约 2.2 GB 私有内存）。
主进程若是正常退出，`EngineManager.shutdown()` 会关掉它；但崩溃、被任务管理器
结束、或者调试时直接 kill 掉 Python，子进程会留下来，而且不报错。

一晚上崩十几次就是二十几个孤儿、四十几 GB——然后触发第 1 条，进入
「越崩越起不来」的死循环。

处理（`app/models/llama_server.py`）：

- **Job Object + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`**：子进程一出生就挂进作业对象，
  主进程无论怎么死，句柄一关子进程跟着死。注意 `CreateJobObjectW` /
  `AssignProcessToJobObject` 的句柄是 64 位，必须显式声明 `restype/argtypes`，
  否则按 `c_int` 截断，赋值静默失败、孤儿照留。
- **启动扫尸** `reap_orphans()`：按 Toolhelp 快照比对「可执行文件在 `tools/llama` 下
  ＋父进程已不存在」，只清孤儿，不动另一个正在跑的实例。
- 语境监督环的 qwen server（`app/supervisor.py`）走同一个 `adopt()`，别各写一份。

自检：

```powershell
# 起一次再硬杀，残留应为 0
Start-Process .\.venv\Scripts\python.exe -ArgumentList "-m","app" -PassThru
Stop-Process -Id <pid> -Force
Get-Process llama-server
```

## 3. `.bat` 文件只能是 ASCII

`run.bat` 里写中文注释会炸：

```
'◆子进程' is not recognized as an internal or external command
'◆是受限的。' is not recognized as an internal or external command
```

原因是编码对不上——文件存成 UTF-8，而 `cmd.exe` 按当前代码页（这里是 936）
逐行解析，`rem` 后面那串中文的字节被解成别的字符，整行被撕开，残片就当命令执行了。
`chcp 65001` 写在文件里也救不了：它生效于**执行到那一行之后**，而解析一直在继续。

规则：

- `run.bat` 保持纯 ASCII + CRLF（中文说明写在 `app/` 的注释和 `docs/` 里）。
- `setup.bat` 是 GBK 编码且没有 `chcp 65001`，在 936 控制台下本来就正常，别跟着改。
- 改完用「把启动行换成 `echo` 再执行」的方式验一遍解析，不要靠肉眼。

