"""三环流水线：感知（每帧） / 理解（事件） / 表达（事件）。

慢环永远不反压快环：OCR 队列满就丢最旧的帧，翻译按批合并，
任何一环超时只降级自己。
"""
from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import QObject, Signal

from .log import get_logger
from .ocr import OcrEngine
from .overlay import OverlayItem, bgra_to_qimage
from .store import RegionStore
from .translate import TranslateService
from .vision import (
    Rect, TileDiffer, MotionTracker, group_lines, merge_paragraphs, should_translate,
    looks_like_code, _overlaps, _union,
)
from .win32 import ScreenCapturer, get_window_rect


@dataclass
class _FrameJob:
    rects: list[Rect]
    frame: np.ndarray
    epoch: int = 0   # 运动补偿/换代代数：滚动或重启后旧帧任务作废


@dataclass
class _TextJob:
    rid: int
    rev: int
    text: str


# 场景预设。游戏画面里粒子、光照、镜头晃动会让大量像素持续微变，
# 用桌面档的灵敏度会导致几乎每帧都判脏、白跑 OCR。
# game 档靠 confirm_frames=2 滤掉一闪而过的变化，代价是首检多约一帧（~83ms）。
SCENE_PRESETS = {
    "game": {"ham_th": 6, "mean_th": 6, "max_rois": 4, "confirm_frames": 2},
    "desktop": {"ham_th": 5, "mean_th": 4, "max_rois": 4, "confirm_frames": 1},
}


class Pipeline(QObject):
    items_ready = Signal(object)      # list[OverlayItem]
    stats_ready = Signal(dict)
    status = Signal(str)
    fatal = Signal(str)
    # 异常必须与进度分开：以前三处异常都走 status，而 status 在主窗口接的是
    # _show_hint(msg, "ok")，于是"捕获异常/OCR 异常/翻译异常"全都以正常样式
    # 显示——用户看到绿灯，实际上这一环已经哑了。
    warn = Signal(str)
    geometry_changed = Signal(int, int, int, int, float)  # 物理 x,y,w,h, dpr

    def __init__(self, cache, target_lang: str = "zh", primary=None, service=None,
                 scene: str = "game"):
        super().__init__()
        self.store = RegionStore()
        self.scene = scene if scene in SCENE_PRESETS else "game"
        self.differ = TileDiffer(**SCENE_PRESETS[self.scene])
        self.motion = MotionTracker()
        self._scrolling = False
        self._last_motion = 0.0
        self._epoch = 0
        self.service = service if service is not None else TranslateService(cache, primary=primary)
        self.target_lang = target_lang

        self._ocr_q: queue.Queue = queue.Queue(maxsize=2)
        self._tx_q: queue.Queue = queue.Queue(maxsize=128)
        self._running = threading.Event()
        self._paused = threading.Event()
        self._trigger_mode = False
        self._trigger_evt = threading.Event()   # 按键触发：收到一次触发才抓一帧
        self._threads: list[threading.Thread] = []

        self._hwnd: int | None = None
        self._region: tuple[int, int, int, int] | None = None
        self._pending_region: tuple[int, int, int, int] | None = None
        self._region_lock = threading.Lock()
        self._dpr = 1.0
        self._session = 0           # 每轮 start 递增：没退干净的旧线程据此退出
        self._frame_count = 0
        self._ocr_count = 0
        self._frame_stamps: deque[float] = deque(maxlen=240)
        self._t_start = 0.0
        self._last_geom: tuple[int, int, int, int] | None = None
        self._stats_lock = threading.Lock()

    # ---------------- 控制 ----------------
    def start(self, hwnd: int | None = None, dpr: float = 1.0,
              region: tuple[int, int, int, int] | None = None,
              trigger_mode: bool = False) -> None:
        """启动三环。

        region 是屏幕物理像素矩形：给了它就不再跟窗口走，抓取固定的一块屏幕。
        两种模式共用同一套差分/区域/覆盖坐标，只是抓帧来源不同。
        trigger_mode=True 时捕获线程不轮询画面，等待 trigger_once() 才抓一帧
        并整帧重读（不做差分，不做滚动补偿）。
        """
        if self._running.is_set():
            return
        self._hwnd = hwnd
        self._region = tuple(int(v) for v in region) if region else None
        self._dpr = dpr
        self._trigger_mode = bool(trigger_mode)
        self._trigger_evt.clear()
        self._last_geom = None
        self._running.set()
        self._paused.clear()
        self._t_start = time.perf_counter()
        self._frame_count = 0
        self._ocr_count = 0
        with self._stats_lock:
            self._frame_stamps.clear()
        self.differ.reset()
        self.motion.reset()
        self._scrolling = False
        # 不把 epoch 归零：上一轮残留的 OCR 任务若还是 0，会在新一轮
        # store.clear() 之后把旧画面识别成新译文。递增代号让它们直接作废。
        self._epoch += 1
        self._session += 1
        self.store.clear()
        for q in (self._ocr_q, self._tx_q):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

        # 上一轮 stop() 没退干净的线程必须留在表里：句柄一丢就再也没人 join，
        # 而抓屏器归捕获线程所有（见 stop() 的注释）。旧线程靠 _session/_epoch
        # 换代自己退出，新的 4 条照起。
        self._threads = [t for t in self._threads if t.is_alive()]
        fresh = [
            threading.Thread(target=self._capture_loop, name="capture", daemon=True),
            threading.Thread(target=self._ocr_loop, name="ocr", daemon=True),
            threading.Thread(target=self._translate_loop, name="translate", daemon=True),
            threading.Thread(target=self._stats_loop, name="stats", daemon=True),
        ]
        self._threads.extend(fresh)
        for t in fresh:
            t.start()
        self.status.emit("已启动")

    def stop(self) -> None:
        self._running.clear()
        self._trigger_evt.set()
        for t in self._threads:
            t.join(timeout=1.5)
        # 没退干净的线程留着，下次 stop 还能再 join。抓屏器归捕获线程所有：
        # 它可能正卡在 PrintWindow 里，这时候删 DIB 就是 use-after-free。
        self._threads = [t for t in self._threads if t.is_alive()]
        self.status.emit("已停止")

    def trigger_once(self) -> None:
        """按键触发模式：请求读取并翻译当前画面一次。"""
        if self._running.is_set() and self._trigger_mode:
            self._trigger_evt.set()

    def set_paused(self, flag: bool) -> None:
        if flag:
            self._paused.set()
            self.status.emit("已暂停")
        else:
            self._paused.clear()
            self.differ.reset()
            self.motion.reset()
            self._scrolling = False
            self.status.emit("已恢复")

    @property
    def running(self) -> bool:
        return self._running.is_set()

    def set_target_lang(self, lang: str) -> None:
        self.target_lang = lang

    def set_dpr(self, dpr: float) -> None:
        """目标窗口移到缩放不同的显示器时由主窗更新（几何信号驱动）。"""
        if dpr > 0:
            self._dpr = dpr

    def set_region(self, region: tuple[int, int, int, int] | None) -> None:
        """运行中换区域：捕获线程下一帧生效，三条线程都不重启。

        只用于「区域 → 区域」。区域 ↔ 窗口换模式走 stop/start：窗口模式要
        hwnd，而区域模式下 start() 收到的 hwnd 本来就是 None。
        """
        new = tuple(int(v) for v in region) if region else None
        with self._region_lock:
            self._pending_region = new

    def _apply_pending_region(self) -> bool:
        """捕获线程调用：坐标原点变了，旧译文和旧差分基线全部作废。"""
        with self._region_lock:
            new = self._pending_region
            self._pending_region = None
        if new is None or new == self._region:
            return False
        self._region = new
        self._epoch += 1          # 队列里在途的 OCR 任务按旧原点算，直接作废
        self.differ.reset()       # 分块差分基线绑在旧尺寸上
        self.motion.reset()
        self._scrolling = False
        self._last_geom = None    # 逼出一次 geometry_changed，覆盖层跟着挪
        self.store.clear()
        self.items_ready.emit([])  # 不清屏的话旧译文会挂在新区域上
        return True

    def set_primary(self, primary) -> None:
        self.service.primary = primary

    def set_scene(self, scene: str) -> None:
        if scene not in SCENE_PRESETS or scene == self.scene:
            return
        self.scene = scene
        self.differ = TileDiffer(**SCENE_PRESETS[scene])
        self.status.emit(f"场景切换：{'游戏' if scene == 'game' else '通用桌面'}")

    # ---------------- 感知环 ----------------
    def _capture_loop(self) -> None:
        interval = 1.0 / 12.0
        session = self._session
        # 抓屏器归本线程所有：stop() 只发停止信号，删除 DIB 由线程退出时自己
        # 做——它可能正卡在 PrintWindow 里，外部抢着关就是 use-after-free。
        cap: ScreenCapturer | None = None
        try:
            while self._running.is_set() and session == self._session:
                try:
                    if self._trigger_mode:
                        # 按键触发：不轮询画面，静默等待下一次触发（每 0.1s 看一眼退出信号）
                        if not self._trigger_evt.wait(0.1):
                            continue
                        self._trigger_evt.clear()
                        if not self._running.is_set() or session != self._session:
                            break
                    t0 = time.perf_counter()
                    self._apply_pending_region()
                    if self._paused.is_set():
                        time.sleep(0.05)
                        continue
                    if self._region is not None:
                        # 区域固定钉在屏幕上：不读窗口几何，被别的窗口挡住也照抓
                        # （挡住的像素就是用户此刻看到的东西）。
                        rect = self._region
                    else:
                        if self._hwnd is None:
                            time.sleep(0.1)
                            continue
                        rect = get_window_rect(self._hwnd)
                        if not rect:
                            time.sleep(0.2)
                            continue
                    x, y, w, h = rect
                    # 区域常常是一条字幕带（高 40–60px），64px 的下限会把它挡在
                    # 门外；窗口模式保留 64px，挡掉刚创建/正在关闭的空壳窗口。
                    min_side = 16 if self._region is not None else 64
                    if w < min_side or h < min_side:
                        time.sleep(0.2)
                        continue

                    if cap is None or (cap.width, cap.height) != (w, h):
                        if cap is not None:
                            cap.close()
                        cap = ScreenCapturer(
                            w, h,
                            hwnd=None if self._region is not None else self._hwnd)
                        # 尺寸变了：队列里在途 OCR 任务带的是旧尺寸帧上的
                        # 坐标，写回新 store 会画出幽灵区域，递增 epoch 作废。
                        self._epoch += 1
                        self.differ.reset()
                        self.motion.reset()
                        self._scrolling = False
                        self.store.clear()

                    if rect != self._last_geom:
                        self._last_geom = rect
                        self.geometry_changed.emit(x, y, w, h, self._dpr)

                    frame = cap.grab(x, y)
                    with self._stats_lock:
                        self._frame_count += 1
                        self._frame_stamps.append(time.perf_counter())

                    if self._trigger_mode:
                        # 每次触发都整帧重新读取：递增 epoch 作废旧任务、丢掉上一轮
                        # 残留队列与译文，不做差分复用，也不走滚动运动补偿。
                        self._epoch += 1
                        self._scrolling = False
                        self._last_motion = 0.0
                        self.differ.reset()
                        self.motion.reset()
                        self.store.clear()
                        for q in (self._ocr_q, self._tx_q):
                            while True:
                                try:
                                    q.get_nowait()
                                except queue.Empty:
                                    break
                        self._enqueue_frame(_FrameJob([(0, 0, w, h)], frame, self._epoch))
                        continue

                    # —— 滚动运动补偿 ——
                    # 检测到整帧位移：区域随内容平移并立即上屏（译文跟着滚），
                    # 本轮不做 OCR——滚动中的半行碎片只会产出横纹和幽灵区域。
                    shift = self.motion.update(frame)
                    now = time.perf_counter()
                    if shift is not None:
                        if not self._scrolling:
                            self._scrolling = True
                            # 滚动开始立即收起覆盖层：开环位移积分必有测量偏差，
                            # 跟手显示会让底衬压到邻行/露出原文字顶（横纹、压字）。
                            # 收起后停稳再干净显示，观感远好于错位的译文。
                            self.items_ready.emit([])
                        self._last_motion = now
                        self._epoch += 1   # 作废队列里滚动前的旧帧任务
                        # 内部仍随内容平移，停稳后 IoU 能对上、复用已有译文
                        self.store.shift_all(shift[0], shift[1], (w, h))
                        # 滚动中提高采样率，停稳判定更跟手
                        time.sleep(max(0.0, 1.0 / 20.0 - (time.perf_counter() - t0)))
                        continue
                    if self._scrolling:
                        if now - self._last_motion < 0.18:
                            time.sleep(max(0.0, interval - (time.perf_counter() - t0)))
                            continue
                        # 停稳：先按平移后的坐标恢复显示，再全帧重读吸附修正
                        self._scrolling = False
                        self.differ.reset()
                        self.motion.reset()
                        self._emit_items()

                    rois = self.differ.compute(frame)
                    if rois:
                        self._enqueue_frame(_FrameJob(rois, frame, self._epoch))

                    dt = time.perf_counter() - t0
                    time.sleep(max(0.0, interval - dt))
                except Exception as exc:
                    get_logger("pipeline.capture").warning("捕获异常", exc_info=True)
                    self.warn.emit(f"捕获异常：{exc}")
                    time.sleep(0.3)
        finally:
            if cap is not None:
                cap.close()

    def _enqueue_frame(self, job: _FrameJob) -> None:
        try:
            self._ocr_q.put_nowait(job)
            return
        except queue.Full:
            pass
        # 队列满：丢最旧的帧，绝不阻塞捕获
        try:
            self._ocr_q.get_nowait()
        except queue.Empty:
            pass
        try:
            self._ocr_q.put_nowait(job)
        except queue.Full:
            pass

    # ---------------- 理解环 ----------------
    def _expand_to_regions(self, rect: Rect, frame: np.ndarray) -> Rect:
        """把脏区扩到与之相交的已有区域的完整 bbox，避免重识别只看到半行。

        迭代到不再增长：扩进一个段落后，该段落可能又碰到相邻行，需要继续扩。
        最后夹回帧边界。区域为空（首帧）时原样返回。
        """
        H, W = frame.shape[:2]
        cur = rect
        for _ in range(6):
            grown = cur
            for r in self.store.snapshot():
                if _overlaps(grown, r.rect):
                    grown = _union(grown, r.rect)
            x0 = max(0, grown[0])
            y0 = max(0, grown[1])
            x1 = min(W, grown[0] + grown[2])
            y1 = min(H, grown[1] + grown[3])
            grown = (x0, y0, max(1, x1 - x0), max(1, y1 - y0))
            if grown == cur:
                break
            cur = grown
        return cur

    def _ocr_loop(self) -> None:
        session = self._session
        try:
            engine = OcrEngine()
        except Exception as exc:
            self.fatal.emit(f"OCR 引擎初始化失败：{exc}")
            return
        self.status.emit("OCR 引擎就绪")

        while self._running.is_set() and session == self._session:
            try:
                job: _FrameJob = self._ocr_q.get(timeout=0.25)
            except queue.Empty:
                continue
            if job.epoch != self._epoch:
                continue   # 滚动前的旧帧：区域已平移，坐标作废
            try:
                for rect in job.rects:
                    # 每块 OCR 前先看代号：stop/start 或窗口缩放会换 session/epoch，
                    # 旧帧的坐标已经作废，不能再往新一轮的 store 里写。
                    if session != self._session or job.epoch != self._epoch:
                        break
                    if not self._running.is_set():
                        break
                    # 脏区可能只切到半行/半段。若直接拿它去 OCR，识别出的子块
                    # 会顶掉整行区域，而行里落在脏区外的部分就没人盖了（原文露出）。
                    # 先把脏区扩到"与它相交的已有区域"的完整范围，保证整行重识别。
                    rect = self._expand_to_regions(rect, job.frame)
                    x, y, w, h = rect
                    crop = job.frame[y:y + h, x:x + w, :3]
                    blocks = engine.run(np.ascontiguousarray(crop), offset=(x, y))
                    # engine.run 耗时可达数百毫秒：期间 stop/start、窗口缩放、
                    # 区域切换都会换代。代号不匹配就丢弃结果，绝不写进新 store。
                    if session != self._session or job.epoch != self._epoch:
                        break
                    if not self._running.is_set():
                        break
                    blocks = group_lines(blocks)
                    blocks = merge_paragraphs(blocks)
                    blocks = [b for b in blocks
                              if should_translate(b.text, self.target_lang)
                              and not looks_like_code(b.text)]
                    with self._stats_lock:
                        self._ocr_count += 1
                    fh, fw = job.frame.shape[:2]
                    full = rect[2] * rect[3] >= 0.9 * fw * fh
                    pending = self.store.replace_rect(rect, blocks, job.frame,
                                                      full_frame=full)
                    for r in pending:
                        if not r.src.strip():
                            continue
                        try:
                            self._tx_q.put_nowait(_TextJob(r.rid, r.rev, r.src))
                        except queue.Full:
                            pass
                # 每轮 OCR 后同步一次上屏：carry/停稳吸附/清理只改几何不产生
                # 待翻译时，翻译环不会触发 emit，覆盖层会停在旧坐标。
                # set_items 内部按差异判脏，无变化时是空操作。
                if session == self._session and self._running.is_set():
                    self._emit_items()
            except Exception as exc:
                get_logger("pipeline.ocr").warning("OCR 异常", exc_info=True)
                self.warn.emit(f"OCR 异常：{exc}")

    # ---------------- 表达环 ----------------
    def _translate_loop(self) -> None:
        session = self._session
        while self._running.is_set() and session == self._session:
            batch: list[_TextJob] = []
            deadline = time.perf_counter() + 0.05
            while len(batch) < 16 and time.perf_counter() < deadline:
                try:
                    batch.append(self._tx_q.get(timeout=0.01))
                except queue.Empty:
                    if batch:
                        break
            if not batch:
                continue
            try:
                texts = [b.text for b in batch]

                # 流式逐行上屏：哪行先就绪（缓存/词表/模型流式）就先贴哪行，
                # 首行延迟不再被整批耗时绑架。apply_translation 内部有 rev
                # 校验且带锁，过期结果自动丢弃，工作线程调用也安全。
                def on_line(i: int, out: str) -> None:
                    job = batch[i]
                    self.store.apply_translation(job.rid, job.rev, out)
                    self._emit_items()

                outs = self.service.translate(texts, self.target_lang,
                                              on_line=on_line)
                # 最终一致化：全量再贴一遍（幂等），覆盖没走流式回调的行
                # （例如模型不编号时按位置对齐，只有批末结果）
                for job, out in zip(batch, outs):
                    self.store.apply_translation(job.rid, job.rev, out)
                self._emit_items()
            except Exception as exc:
                get_logger("pipeline.translate").warning("翻译异常", exc_info=True)
                self.warn.emit(f"翻译异常：{exc}")
                time.sleep(0.1)

    def _emit_items(self) -> None:
        dpr = self._dpr or 1.0
        items: list[OverlayItem] = []
        for r in self.store.snapshot():
            if not r.tgt:
                continue
            # stale = 这块位置已经有新内容、只是新译文还没到。旧译文对应的
            # 是已经不在画面上的文字，继续画只会压在新内容上（表格滚动时
            # 表现为旧单元格译文盖在新段落上，两层字叠在一起）。宁可短暂
            # 露出原文，也不要叠字。
            if r.meta.get("stale"):
                continue
            x, y, w, h = r.rect
            items.append(OverlayItem(
                rid=r.rid,
                rect=(int(x / dpr), int(y / dpr),
                      max(2, int(w / dpr) + 2), max(2, int(h / dpr) + 1)),
                text=r.tgt,
                fg=r.fg,
                bg=r.bg,
                rev=r.rev,
                patch=bgra_to_qimage(r.patch),
                src_px=r.src_px,
                style_rev=r.style_rev,
            ))
        self.items_ready.emit(items)

    # ---------------- 统计 ----------------
    def _stats_loop(self) -> None:
        session = self._session
        while self._running.is_set() and session == self._session:
            time.sleep(0.5)
            now = time.perf_counter()
            with self._stats_lock:
                ocr_calls = self._ocr_count
                stamps = [t for t in self._frame_stamps if now - t <= 1.0]
            # 最近 1 秒的瞬时帧率：以前用"累计帧数/累计时长"，跑久后
            # 画面变化/暂停对读数几乎没有影响，数字永远停在旧均值上。
            if len(stamps) >= 2:
                span = max(0.25, min(1.0, now - stamps[0]))
                fps = len(stamps) / span
            else:
                fps = 0.0
            self.stats_ready.emit({
                "fps": round(fps, 1),
                "diff_ms": round(self.differ.last_cost_ms, 2),
                "ocr_calls": ocr_calls,
                "regions": len(self.store),
                "cache_hit": round(self.service.cache.hit_rate * 100, 1),
                "tx_ms": round(self.service.last_ms, 1),
                "engine": self.service.last_engine,
                "queue": self._ocr_q.qsize(),
            })
