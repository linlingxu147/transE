"""浏览器扩展的本地桥接：把 TranslateService 暴露成 127.0.0.1 的 HTTP 接口。

扩展在浏览器里直接拿 DOM 文本，不需要 OCR，翻译决策链与桌面版完全同一条：
缓存 → 术语词表 → 本地 NMT / Hy-MT3 → 云端（可选）→ 逐词兜底。

两种运行形态：
  嵌入   桌面版启动时顺带拉起桥接线程（main.py），共享同一份缓存与引擎，
         界面里切模型，扩展立即跟着变。
  独立   python -m app.bridge（或双击 run_bridge.bat），不开桌面界面，
         按 settings.json 自己加载引擎。端口被占说明桌面版已在跑，
         直接退出——绝不允许两份 Hy-MT3 同时常驻（一份 1.5GB）。

安全边界（与"模型来源白名单"同一思路，能收多紧收多紧）：
  - 只绑 127.0.0.1，局域网不可达；
  - 不回任何 CORS 头：只有扩展后台（持 host_permissions）读得到响应，
    普通网页即使发出请求也拿不到数据；
  - POST 必须带**固定扩展 ID** 的 Origin（manifest.json 里的公钥锁定），
    其他扩展、普通网页、无 Origin / null 一律 403；Firefox 的 moz-extension
    Origin 每配置文件随机，只能由用户显式追加完整 Origin；
  - 请求体封顶 1MB、单批 48 条、单条 2000 字符，超限即拒。

接口：
  GET  /health     引擎/模型/后端/加载状态/缓存条数，扩展弹窗轮询用
  POST /translate  {"texts": [...], "target": "zh"} → {"results": [...]}
"""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .log import get_logger, setup_logging
from .translate import (LLMTranslator, TranslateService,
                       TranslationCache, translate_with_stats)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CONFIG_PATH = ROOT / "settings.json"

DEFAULT_PORT = 18765    # 避开本机 Hyper-V/WSL2 保留段（8732–8831 等，8765 会绑定被拒）
PROTOCOL = 1
MAX_TEXTS = 48          # 与扩展侧批量上限一致
MAX_TEXT_LEN = 2000
MAX_BODY = 1 << 20      # 1MB
TARGETS = {"zh", "zh-hant", "en", "ja", "ko", "ru"}

# extension/manifest.json 的 "key" 是这段公钥，Chrome/Edge 由它算出下面这个
# 固定 ID。改 manifest 的 key 必须同步改这里（test_review 有断言防漂移）。
PINNED_EXTENSION_ID = "pofjhkjcbbglkkjkkakcpjlhnpcmbaml"
PINNED_EXTENSION_ORIGIN = f"chrome-extension://{PINNED_EXTENSION_ID}"

# 只认扩展协议；http/https 永不接受，避免把整个网页放进来。
_EXT_SCHEMES = ("chrome-extension://", "moz-extension://",
                "safari-web-extension://", "extension://")


def load_cfg() -> dict:
    """与 main.load_config 同源读 settings.json；独立形态不引 Qt，就地读。"""
    cfg = {
        "target_lang": "zh", "source_lang": "en", "local_model": "",
        "glossary_first": True, "auto_lang": True, "llm_enabled": False,
        "base_url": "", "api_key": "", "model": "",
        "bridge_enabled": True, "bridge_port": DEFAULT_PORT,
        "bridge_extension_origins": "",
    }
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text("utf-8")))
        except Exception:
            pass
    return cfg


def _valid_port(value) -> int | None:
    """配置/环境变量里的端口必须是 1..65535，否则回退默认端口。"""
    s = str(value or "")
    if not s.isdigit():
        return None
    n = int(s)
    return n if 1 <= n <= 65535 else None


def _clean_extension_origin(value) -> str | None:
    """只接受 ``扩展协议://ID`` 这种完整 Origin，绝不放行 http(s)。

    拒绝带路径、端口、userinfo、查询串的写法，避免配置里一个手滑把
    白名单撑成任意扩展页面；Firefox 用户填自己的 moz-extension UUID 即可。
    """
    v = str(value or "").strip().rstrip("/").lower()
    for scheme in _EXT_SCHEMES:
        if v.startswith(scheme):
            host = v[len(scheme):]
            if host and len(host) <= 128 and not any(
                    ch in host for ch in "/@:?#\\"):
                return v
            return None
    return None


def extension_origins(cfg: dict | None = None) -> frozenset[str]:
    """固定 ID + 配置/环境变量里显式追加的扩展 Origin。"""
    raw = os.environ.get("TRANSE_BRIDGE_EXTENSION_ORIGINS")
    if raw is None and cfg:
        raw = cfg.get("bridge_extension_origins")
    extra = {o for item in str(raw or "").split(",")
             if (o := _clean_extension_origin(item)) is not None}
    return frozenset({PINNED_EXTENSION_ORIGIN}) | extra


def bridge_port(cfg: dict | None = None) -> int:
    env = os.environ.get("TRANSE_BRIDGE_PORT")
    port = _valid_port(env)
    if port is not None:
        return port
    if cfg:
        port = _valid_port(cfg.get("bridge_port"))
        if port is not None:
            return port
    return DEFAULT_PORT


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------------- 基础 ----------------
    def log_message(self, fmt, *args):  # noqa: A003
        pass                            # 静默：翻译请求高频，不刷屏

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        # 刻意不发 Access-Control-Allow-*：见模块 docstring 的安全边界
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin", "")
        # 无 Origin（curl/表单/本地进程）与 "null" 都不算扩展，POST 一律拒绝。
        cleaned = _clean_extension_origin(origin)
        return cleaned is not None and cleaned in self.server.service.allowed_origins

    def _host_ok(self) -> bool:
        """Host 必须是本机回环地址。

        浏览器按 URL 填 Host；DNS 重绑定能让攻击者页面把 127.0.0.1 当成自己
        的源，这时"不发 CORS 头"拦不住它读响应。端口也必须是我们监听的这个。
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        name, sep, port = host.rpartition(":")
        if not sep:
            name, port = host, ""
        if name not in ("127.0.0.1", "localhost"):
            return False
        return not port or port == str(self.server.server_address[1])

    def _reject(self, code: int, error: str) -> None:
        """拒绝时关掉连接：body 尚未读完，keep-alive 复用会把残留字节
        当成下一条请求解析，表现为浏览器莫名其妙收到 400。"""
        # 能安全读完的小 body 先读掉，避免 Windows 上未读缓冲区导致 RST，
        # 客户端连错误响应都收不到。超大 body 不读，直接关闭连接。
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if 0 < n <= MAX_BODY * 2:
            try:
                self.rfile.read(n)
            except Exception:
                pass
        self.close_connection = True
        self._send(code, {"ok": False, "error": error})

    # ---------------- 路由 ----------------
    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            self._reject(403, "host not allowed")
            return
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/"):
            bs: BridgeServer = self.server.service
            info = {"ok": True, "app": "transE-bridge", "protocol": PROTOCOL,
                    "mode": bs.mode, "target_lang": bs.target_lang,
                    "uptime_s": round(time.time() - bs.started_at, 1)}
            try:
                info.update(bs.engine_info())
            except Exception:
                pass
            try:
                info["cache_entries"] = bs.service.cache.size()
            except Exception:
                pass
            self._send(200, info)
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_OPTIONS(self):  # noqa: N802
        # 不给 CORS 预检放行：普通网页的跨域 POST 到此为止
        self._reject(403, "cross-origin not allowed")

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/translate":
            self._reject(404, "not found")
            return
        if not self._host_ok():
            self._reject(403, "host not allowed")
            return
        if not self._origin_ok():
            self._reject(403, "origin not allowed")
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            self._reject(413, "body size out of range")
            return
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("body 必须是 JSON 对象")
            texts = req["texts"]
            # 校验必须显式写：assert 在 python -O / PYTHONOPTIMIZE 下整条消失，
            # 超限批次会原样喂给翻译引擎。
            if not (isinstance(texts, list) and 1 <= len(texts) <= MAX_TEXTS):
                raise ValueError("texts 条数越界")
            if not all(isinstance(t, str) and 0 < len(t) <= MAX_TEXT_LEN
                       for t in texts):
                raise ValueError("texts 元素非法")
            target = req.get("target") or self.server.service.target_lang
            if target not in TARGETS:
                raise ValueError("target 不支持")
        except Exception:
            self._send(400, {"ok": False,
                             "error": f"expect texts: 1..{MAX_TEXTS} strings"
                                      f" (<= {MAX_TEXT_LEN} chars), target in {sorted(TARGETS)}"})
            return
        bs: BridgeServer = self.server.service
        # 按需会话：首次请求才加载当前选中的本地引擎；加载失败/无模型时由调用方回退
        ensure = getattr(bs, "ensure_engine", None)
        if callable(ensure):
            try:
                ensure()
            except Exception:
                get_logger("bridge").warning("按需加载引擎失败", exc_info=True)
        t0 = time.perf_counter()
        try:
            # 引擎内部自带锁（Marian._lock / llama RLock），缓存线程安全，
            # 这里可与桌面流水线并发调用，不必再串行化。
            results, info = translate_with_stats(bs.service, texts, target)
        except Exception as exc:
            get_logger("bridge").warning("翻译请求失败", exc_info=True)
            self._send(500, {"ok": False,
                             "error": f"{type(exc).__name__}: {exc}"})
            return
        bs.requests += 1
        self._send(200, {
            "ok": True, "results": results,
            "engine": info.get("engine", "-"),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        })


class _HTTPServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 允许"抢绑"已监听端口，必须关掉，
    # 否则独立形态探测不到桌面版已占端口，会叠出第二份引擎。
    # 这是个类属性：TCPServer 构造时就要读，实例化后再改就晚了。
    allow_reuse_address = False
    daemon_threads = True


class BridgeServer:
    """ThreadingHTTPServer + 守护线程。start() 失败抛 OSError（端口被占）。"""

    def __init__(self, service: TranslateService, engine_info,
                 port: int = DEFAULT_PORT, mode: str = "embedded",
                 target_lang: str = "zh", cfg: dict | None = None,
                 allowed_origins: frozenset[str] | None = None,
                 ensure_engine=None):
        self.service = service
        self.allowed_origins = (frozenset(allowed_origins) if allowed_origins is not None
                                else extension_origins(cfg))
        self.engine_info = engine_info      # callable → dict，随引擎切换实时变
        self.ensure_engine = ensure_engine  # callable | None，请求时按需加载本地引擎
        self.mode = mode
        self.target_lang = target_lang
        self.started_at = time.time()
        self.requests = 0
        self.port = port
        self._httpd = _HTTPServer(("127.0.0.1", port), _Handler)
        self._httpd.service = self      # handler 经 self.server.service 取上下文
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2}, daemon=True, name="transe-bridge")
        self._thread.start()

    def stop(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------- 独立形态
def _build_cloud(cfg: dict):
    if not cfg.get("llm_enabled"):
        return None
    if not (cfg.get("base_url") and cfg.get("api_key") and cfg.get("model")):
        return None
    return LLMTranslator(
        cfg["base_url"], cfg["api_key"], cfg["model"],
        target_lang="zh-CN" if cfg.get("target_lang", "zh") == "zh" else "en")


def _best_installed(src: str, tgt: str):
    """与 EngineManager.best_for 同规则：先速度后质量，实时链路不吃慢模型。"""
    from .models.registry import for_pair
    avail = [m for m in for_pair(src, tgt) if m.installed and not m.builtin]
    avail.sort(key=lambda m: (m.speed, m.quality), reverse=True)
    return avail[0] if avail else None


def main() -> int:
    # 独立形态（python -m app.bridge / run_bridge.bat）不经过 app.main，
    # 这里自己初始化一次；嵌入形态已初始化过，setup_logging 是幂等的。
    setup_logging()
    cfg = load_cfg()
    port = bridge_port(cfg)
    DATA.mkdir(exist_ok=True)
    cache = TranslationCache(DATA / "cache.db")
    service = TranslateService(cache,
                               use_glossary=bool(cfg.get("glossary_first", True)),
                               auto_lang=bool(cfg.get("auto_lang", True)))
    state = {"loading": False, "spec": None, "error": ""}

    def engine_info() -> dict:
        eng = service.primary
        spec = state["spec"]
        return {
            "engine": getattr(eng, "name", None) or "dict",
            "model": spec.id if spec is not None else "",
            "backend": getattr(eng, "backend", ""),
            "loading": state["loading"],
            "error": state["error"],
        }

    try:
        srv = BridgeServer(service, engine_info, port, mode="standalone",
                           target_lang=cfg.get("target_lang", "zh"), cfg=cfg)
    except PermissionError:
        print(f"端口 {port} 绑定被拒：多半落在 Windows 保留端口段（Hyper-V/WSL2 会随机圈占）。")
        print("查看：netsh interface ipv4 show excludedportrange protocol=tcp")
        print("换端口：settings.json 里改 bridge_port，或设环境变量 TRANSE_BRIDGE_PORT，")
        print("扩展弹窗「高级」里填同一地址。")
        return 1
    except OSError:
        print(f"端口 {port} 已被占用：桌面版 transE（内置桥接）应该正在运行，")
        print("扩展直接连它即可，本进程退出，不再加载第二份引擎。")
        return 2    # 非 0：让 run_bridge.bat 停下来 pause，用户看得到这段话
    srv.start()

    def load_engine():
        from .models.registry import by_id
        mid = cfg.get("local_model") or ""
        spec = by_id(mid) if mid else None
        if spec is None or not spec.installed:
            spec = _best_installed(cfg.get("source_lang", "en"),
                                   cfg.get("target_lang", "zh"))
        if spec is None:
            service.primary = _build_cloud(cfg)
            state["error"] = "没有已安装的本地模型，仅术语词表/云端兜底"
            return
        state["loading"] = True
        state["spec"] = spec
        try:
            t0 = time.perf_counter()
            if spec.runtime == "llama_server":
                from .models.llama_server import load_local
            else:
                from .models.nmt_onnx import load_local
            eng = load_local(spec)
            service.primary = eng
            state["error"] = ""
            print(f"引擎就绪：{spec.name}  {(time.perf_counter()-t0)*1000:.0f}ms"
                  f"  backend={getattr(eng, 'backend', 'onnx')}")
        except Exception as exc:
            state["error"] = f"{type(exc).__name__}: {exc}"
            service.primary = _build_cloud(cfg)
            get_logger("bridge").warning("引擎加载失败，退回词表/云端兜底", exc_info=True)
            print(f"引擎加载失败（{state['error']}），退回词表/云端兜底")
        finally:
            state["loading"] = False

    threading.Thread(target=load_engine, daemon=True, name="transe-load").start()
    print(f"transE 桥接已监听 http://127.0.0.1:{port}  （Ctrl+C 退出）")
    print("允许的扩展 Origin：" + ", ".join(sorted(srv.allowed_origins)))
    print("浏览器扩展弹窗里填同一地址即可；桌面版开着时无需本进程。")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        eng = service.primary
        if hasattr(eng, "close"):
            try:
                eng.close()      # llama-server 子进程必须收掉，不留孤儿
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())