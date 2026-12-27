"""Zero-drift full-window flattening scroll engine: subpixel (fx,fy) phase lock, DwmFlush VSync & direct TaskCard tiles."""
from __future__ import annotations

import ctypes, math, sys, threading, time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import Any

from PySide6.QtCore import (
    QAbstractAnimation, QCoreApplication, QEasingCurve, QEvent, QFileInfo,
    QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QImage, QPainter, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QApplication, QFileIconProvider, QListWidget, QScrollArea, QStackedWidget, QWidget
from shiboken6 import isValid
from qfluentwidgets import (
    FluentIcon, PrimaryToolButton, Theme, ToolButton, TransparentToolButton,
    getFont, isDarkTheme, themeColor,
)
from qfluentwidgets.components.widgets.stacked_widget import PopUpAniStackedWidget

import app.view.cards.task_cards as _tc
from app.config.cfg import cfg
from app.i18n import toLocalizedError
from app.models.pack import FeaturePack, PackServices
from app.models.task import TaskStatus
from app.platform.filesystem import isExisting
from app.view.components.scroll_area import FastScrollArea, PAGE_MARGIN, ScrollArea

TaskCard = _tc.TaskCard
_VSYNC_EVENT = QEvent.Type(QEvent.registerEventType())
_DWM_FLUSH = None
if sys.platform == "win32":
    _DWM_FLUSH = ctypes.WinDLL("dwmapi").DwmFlush
    _DWM_FLUSH.restype = ctypes.c_long

_PER_FILE_EXTS = frozenset(("exe", "lnk", "ico"))
_PIXMAP_CACHE: dict[tuple[Any, float], QPixmap] = {}
_FLUENT_CACHE: dict[tuple[str, bool, float], QPixmap] = {}
_BTN_CACHE: dict[tuple[type, str, bool, bool, str, float], QPixmap] = {}
_EXISTS_CACHE: dict[str, tuple[float, bool]] = {}
_CARD_SPEC_CACHE: dict[type, tuple[tuple[Any, ...], tuple[Any, ...]]] = {}
_SHARED_PROVIDER: QFileIconProvider | None = None
_BTN_THEME: tuple[bool, str] | None = None

_ALIGN_VL = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
_ELIDE_R, _TEXT_SINGLE = Qt.TextElideMode.ElideRight, Qt.TextFlag.TextSingleLine
_NO_PEN, _NO_BRUSH = Qt.PenStyle.NoPen, Qt.BrushStyle.NoBrush
_AA_HINT, _SRC_MODE = QPainter.RenderHint.Antialiasing, QPainter.CompositionMode.CompositionMode_Source
_DRAW_CHILDREN, _TRANSPARENT = QWidget.RenderFlag.DrawChildren, Qt.GlobalColor.transparent
_UNCHECKED_PEN = QPen(QColor(160, 160, 165), 1.5)
_BAR_FAILED, _BAR_PAUSED = QColor(255, 153, 164), QColor(150, 150, 155, 160)
_ICON_SIZE, _FLUENT_SIZE = QSize(48, 48), QSize(16, 16)
_STATIC_STATUS = {TaskStatus.PAUSED: "任务已经暂停", TaskStatus.WAITING: "任务正在等待"}
_CARD_PALETTE = {
    (True, True): (QColor(30, 32, 38), QColor(226, 226, 233)),
    (True, False): (QColor(243, 245, 250), QColor(25, 28, 32)),
    (False, True): (QColor(255, 255, 255, 13), QColor(255, 255, 255)),
    (False, False): (QColor(255, 255, 255, 170), QColor(0, 0, 0)),
}


def _cachePut(cache: dict[Any, Any], key: Any, val: Any, cap: int) -> Any:
    if len(cache) >= cap:
        cache.clear()
    cache[key] = val
    return val


def _provider() -> QFileIconProvider:
    global _SHARED_PROVIDER
    if _SHARED_PROVIDER is None:
        _SHARED_PROVIDER = QFileIconProvider()
    return _SHARED_PROVIDER


def _pixmapHasAlpha(pm: QPixmap) -> bool:
    if pm.isNull():
        return False
    img = pm.toImage()
    w, h = img.width(), img.height()
    return any(img.pixelColor(x, y).alpha() > 8 for y in range(0, h, max(1, h // 12)) for x in range(0, w, max(1, w // 12)))


def _pathIconKey(path: str, isDir: bool) -> str:
    if isDir:
        return "dir"
    base = path[max(path.rfind("\\"), path.rfind("/")) + 1:]
    dot = base.rfind(".")
    ext = base[dot + 1:].lower() if dot > 0 else ""
    return path.replace("\\", "/") if ext in _PER_FILE_EXTS else ext


def _cachedTaskIconPixmap(path: str, isDir: bool, dpr: float, info: QFileInfo | None = None) -> QPixmap:
    key = (_pathIconKey(path, isDir), dpr)
    if (pm := _PIXMAP_CACHE.get(key)) is not None:
        return pm
    prov, fi = _provider(), info if info is not None else QFileInfo(path)
    candidates: list[Any] = [QFileIconProvider.IconType.Folder if (isDir and not fi.isDir()) else fi]
    if not isDir and (ext := fi.suffix().lower()):
        candidates.append(QFileInfo(f"__gd_ext__.{ext}"))  # forces Win32 SHGFI_USEFILEATTRIBUTES registry icon
    candidates.append(QFileIconProvider.IconType.Folder if isDir else QFileIconProvider.IconType.File)
    for src in candidates:
        pm = prov.icon(src).pixmap(_ICON_SIZE, dpr)
        if _pixmapHasAlpha(pm):
            return _cachePut(_PIXMAP_CACHE, key, pm, 256)
    return pm


class _CachedIconProvider(QFileIconProvider):
    """Caches validated 48x48 icons in _PIXMAP_CACHE via Qt COW QIcon(pm), never caching blank icons."""

    def icon(self, arg: Any) -> QIcon:  # type: ignore[override]
        if isinstance(arg, QFileInfo):
            return QIcon(_cachedTaskIconPixmap(arg.filePath(), arg.isDir(), float(QApplication.instance().devicePixelRatio()), info=arg))
        return _provider().icon(arg)


def _qRound(x: float) -> int:
    """Matches Qt C++ qRound() (round-half-away-from-zero) instead of Python banker's round()."""
    return int(math.floor(x + 0.5)) if x >= 0.0 else int(math.ceil(x - 0.5))


def _dpiStep(dpr: float) -> int:
    return next((n for n in (1, 2, 4) if (n * dpr).is_integer()), 1)


def _alignPhysicalScroll(val: float, mx: int, dpr: float) -> int:
    y = max(0, min(_qRound(val), mx))
    if 0 < y < mx and (step := _dpiStep(dpr)) > 1:
        y = min(_qRound(y / step) * step, mx)
    return y


def _widgetPhase(widget: QWidget, dpr: float) -> tuple[float, float]:
    pos = widget.mapTo(widget.window(), QPoint(0, 0))
    return ((pos.x() * dpr) % 1.0, (pos.y() * dpr) % 1.0)


def _fluentPixmap(name: str, dark: bool, dpr: float) -> QPixmap:
    key = (name, dark, dpr)
    if (pm := _FLUENT_CACHE.get(key)) is not None:
        return pm
    return _cachePut(_FLUENT_CACHE, key, getattr(FluentIcon, name).icon(Theme.DARK if dark else Theme.LIGHT).pixmap(_FLUENT_SIZE, dpr), 128)


def _buttonMeta(buttonType: type) -> tuple[type, int, int]:
    if issubclass(buttonType, PrimaryToolButton):
        return PrimaryToolButton, 38, 32
    if issubclass(buttonType, TransparentToolButton):
        return TransparentToolButton, 36, 30
    return ToolButton, 38, 32


def _cardSpecs(cardCls: type[TaskCard]) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    if (specs := _CARD_SPEC_CACHE.get(cardCls)) is not None:
        return specs
    btnSpecs = tuple((s.states, s.default, *_buttonMeta(s.buttonType), getattr(s.icon, "name", "PLAY")) for s in cardCls.buttons)
    infoSpecs = tuple((f.formats, getattr(f.icon, "name", "LIBRARY")) for f in cardCls.infoFields)
    return _cachePut(_CARD_SPEC_CACHE, cardCls, (btnSpecs, infoSpecs), 32)


def _buttonPixmap(
    cls: type, w: int, h: int, iconName: str, enabled: bool, dark: bool, accentName: str, dpr: float
) -> QPixmap:
    """Grabs native qfluentwidgets button once using ceil(dim*dpr) & translucent corners -> 0 RGBA diff."""
    global _BTN_THEME
    if (theme := (dark, accentName)) != _BTN_THEME:
        _BTN_CACHE.clear()
        _BTN_THEME = theme
    key = (cls, iconName, enabled, dark, accentName, dpr)
    if (pm := _BTN_CACHE.get(key)) is not None:
        return pm
    btn = cls(getattr(FluentIcon, iconName))
    btn.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    btn.setEnabled(enabled)
    btn.resize(w, h)
    btn.ensurePolished()
    pm = QPixmap(math.ceil(w * dpr), math.ceil(h * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(_TRANSPARENT)
    with QPainter(pm) as p:
        btn.render(p, QPoint(0, 0), QRegion(0, 0, w, h), _DRAW_CHILDREN)
    btn.deleteLater()
    return _cachePut(_BTN_CACHE, key, pm, 128)


def _resolveCardClass(featSvc: Any, task: Any) -> type[TaskCard]:
    pack = featSvc.packById(task.packId) if featSvc is not None else None
    return (pack.taskCardClass(task) if pack is not None else None) or TaskCard


def _existsCached(path: str, now: float | None = None) -> bool:
    t = time.monotonic() if now is None else now
    if (hit := _EXISTS_CACHE.get(path)) is not None and t - hit[0] < 5.0:
        return hit[1]
    return _cachePut(_EXISTS_CACHE, path, (t, isExisting(path)), 4096)[1]


def _renderAncestors(widget: QWidget, painter: QPainter, origin: QPoint, w: int, h: int) -> bool:
    ancs: list[QWidget] = []
    cur = widget.parentWidget()
    while cur is not None:
        ancs.append(cur)
        cur = cur.parentWidget()
    if not ancs:
        return False
    for anc in reversed(ancs):
        pt = widget.mapTo(anc, origin)
        flags = QWidget.RenderFlag.DrawWindowBackground if anc.isWindow() else QWidget.RenderFlag(0)
        anc.render(painter, QPoint(0, 0), QRegion(pt.x(), pt.y(), w, h), flags)
    return True


def _surfaceBgKey(widget: QWidget, dpr: float, phase: tuple[float, float], dark: bool, effect: Any) -> tuple[Any, ...]:
    return (
        widget.width() >= 44 and widget.height() >= 44, dpr, phase, dark, effect,
        bool(widget.property("md3Surface")), widget.window().styleSheet(),
    )


def _sampleSurfaceBg(widget: QWidget) -> QColor | None:
    """Samples exact composited ancestor surface RGBA; returns QColor if uniform else None."""
    w, h = widget.width(), widget.height()
    if w < 44 or h < 44:
        return None
    cols: list[QColor] = []
    for samplePt in (QPoint(20, 20), QPoint(w // 2, h // 2)):
        img = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(_TRANSPARENT)
        with QPainter(img) as p:
            if not _renderAncestors(widget, p, samplePt, 4, 4):
                return None
        cols.append(img.pixelColor(2, 2))
    return cols[0] if cols[0] == cols[1] else None


def _captureCornerOverlay(view: QWidget, bg: QColor, dpr: float, phase: tuple[float, float]) -> tuple[QPixmap, QRegion] | None:
    """Captures StackedWidget's 12x12 top-left rounded corner so WA_OpaquePaintEvent keeps 0px border diff."""
    fx, fy = phase
    pw = math.ceil(12 * dpr + max(fx, fy))
    pm = QPixmap(pw, pw)
    pm.setDevicePixelRatio(dpr)
    pm.fill(_TRANSPARENT)
    with QPainter(pm) as p:
        if fx or fy:
            p.translate(fx / dpr, fy / dpr)
        if not _renderAncestors(view, p, QPoint(0, 0), 12, 12):
            return None
    img = pm.toImage().convertToFormat(QImage.Format.Format_ARGB32)
    raw, bgPx = bytes(img.constBits()), bg.rgba().to_bytes(4, sys.byteorder)
    bgRow, stride, rowBytes = bgPx * pw, img.bytesPerLine(), pw << 2
    region = QRegion()
    for y in range(pw):
        if (row := raw[y * stride : y * stride + rowBytes]) != bgRow:
            for x in range(pw):
                if row[x << 2 : (x << 2) + 4] != bgPx:
                    region |= QRect(x, y, 1, 1)
    return (pm, region) if not region.isEmpty() else None


def _syncScrollWidth(area: QScrollArea) -> None:
    cw = area.widget()
    if cw is not None and area.widgetResizable() and cw.width() != (vpW := area.viewport().width()):
        cw.resize(vpW, cw.height())
        if cw.layout() is not None:
            cw.layout().invalidate()
            cw.layout().activate()


def _syncWidgetLayout(root: QWidget, w: int, h: int) -> None:
    """Synchronously flushes nested layouts & scroll areas after a hidden page is resized."""
    root.setGeometry(0, 0, w, h)
    if root.layout() is not None:
        root.layout().activate()
    QCoreApplication.sendPostedEvents(root, QEvent.Type.LayoutRequest)
    for child in root.findChildren(QWidget):
        if not child.isHidden() and child.layout() is not None:
            child.layout().activate()
    for sa in root.findChildren(QScrollArea):
        _syncScrollWidth(sa)
    if hasattr(root, "_refreshViewport"):
        root._refreshViewport()


def _wheelDeltaTarget(cur: float, mx: float, dy: int, active: bool) -> tuple[bool, float | None]:
    if dy == 0 or mx <= 0.0:
        return False, None
    if (dy > 0 and cur <= 0.0) or (dy < 0 and cur >= mx):
        return active, None
    return True, max(0.0, min(mx, cur - dy * 1.15))


def _expStep(y: float, target: float, k: float, lastNow: float, now: float) -> float:
    return y + (target - y) * (1.0 - math.exp(-k * min(0.032, max(0.001, now - lastNow))))


def _taskStatusText(task: Any, st: TaskStatus, isDone: bool, isMissing: bool) -> str | None:
    if st == TaskStatus.RUNNING:
        return None
    if isMissing:
        return "文件缺失"
    if st in (TaskStatus.WAITING, TaskStatus.COMPLETED) and (files := task.files) and len(files) > 1:
        if getattr(task, "hasManyVideos", False) and hasattr(task, "videoCounts"):
            selV, totV = task.videoCounts()
            return f"已选 {selV}/{totV}"
        return f"{sum(1 for fl in files if fl.selected)}/{len(files)} 个文件"
    if isDone:
        return f"完成于 {datetime.fromtimestamp(task.completedAt).strftime('%Y-%m-%d %H:%M:%S')}" if task.completedAt else "任务已经完成"
    if st == TaskStatus.FAILED:
        return " ".join(toLocalizedError(task.lastError).splitlines()) if task.lastError else "下载过程中发生错误，请稍后重试"
    return _STATIC_STATUS.get(st, "任务正在等待")


class _VsyncHub(QObject):
    """Adaptive DwmFlush VSync pacer with hybrid-GPU/VRR busy-spin guard & live screen refresh tracking."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._callbacks: set[Callable[[float], None]] = set()
        self._wake, self._stop = threading.Event(), threading.Event()
        self._pending, self._hz = False, 60.0
        if (screen := QApplication.primaryScreen()) is not None:
            self.setRefreshRate(screen.refreshRate())
        self._thread = threading.Thread(target=self._loop, name="gd-vsync-flatten", daemon=True)
        self._thread.start()

    @property
    def frameBudgetMs(self) -> float:
        return 1000.0 / self._hz

    def setRefreshRate(self, hz: float) -> None:
        if hz and hz > 1.0:
            self._hz = min(240.0, max(60.0, float(hz)))

    def register(self, cb: Callable[[float], None]) -> None:
        with self._lock:
            self._callbacks.add(cb)
            self._wake.set()

    def unregister(self, cb: Callable[[float], None]) -> None:
        with self._lock:
            self._callbacks.discard(cb)
            if not self._callbacks:
                self._wake.clear()

    def shutdown(self) -> None:
        self._stop.set()
        with self._lock:
            self._callbacks.clear()
        self._wake.set()
        self._thread.join(timeout=0.1)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait()
            if self._stop.is_set():
                return
            interval, t0 = 1.0 / self._hz, time.perf_counter()
            if _DWM_FLUSH is None or _DWM_FLUSH() != 0:
                time.sleep(interval)
            elif (elapsed := time.perf_counter() - t0) < 0.0015:
                # Guard against instant-return DwmFlush on Optimus/hybrid-GPU/RDP/VRR drivers
                time.sleep(max(0.001, interval - elapsed))
            if self._stop.is_set():
                return
            with self._lock:
                if not self._callbacks or self._pending:
                    continue
                self._pending = True
            QCoreApplication.postEvent(self, QEvent(_VSYNC_EVENT))

    def event(self, ev: QEvent) -> bool:
        if ev.type() == _VSYNC_EVENT:
            with self._lock:
                self._pending, cbs = False, list(self._callbacks)
            now = time.perf_counter()
            for cb in cbs:
                cb(now)
            return True
        return super().event(ev)


class _VsyncOverlay(QWidget):
    """Shared VSync flattened overlay base: end-to-end repaint/DWM-flush timing & subpixel phase setup."""

    def __init__(self, parent: QWidget, hub: _VsyncHub) -> None:
        super().__init__(parent)
        self._hub = hub
        self._active = self._paintProbed = self._inRepaint = self._hadMiss = False
        self._bg: QColor | None = None
        self._bgKey: tuple[Any, ...] = ()
        self._paintMs, self._flushMs, self._lastPaintMs = 2.0, 0.0, 0.0
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.hide()

    def _resetPaintTiming(self) -> None:
        self._paintMs, self._flushMs, self._paintProbed = 2.0, 0.0, False

    def _schedulePaint(self) -> None:
        if self._paintMs >= self._hub.frameBudgetMs * 0.65:
            self.update()
            return
        self._hadMiss, self._inRepaint, self._lastPaintMs = False, True, -1.0
        t0 = time.perf_counter()
        try:
            self.repaint()
        finally:
            self._inRepaint = False
        if not self._hadMiss and self._lastPaintMs >= 0.0:
            totalMs = (time.perf_counter() - t0) * 1000.0
            flush = max(0.0, totalMs - self._lastPaintMs)
            if not self._paintProbed:
                self._flushMs, self._paintMs, self._paintProbed = flush, totalMs, True
            else:
                self._flushMs = self._flushMs * 0.7 + flush * 0.3
                self._paintMs = self._paintMs * 0.7 + totalMs * 0.3

    def _recordInteriorPaint(self, t0: float) -> float:
        ms = (time.perf_counter() - t0) * 1000.0
        self._lastPaintMs = ms
        if not self._inRepaint and not self._hadMiss:
            self._flushMs *= 0.995
            self._paintMs = self._paintMs * 0.7 + (ms + self._flushMs) * 0.3
        return ms

    def _updateSurfaceBg(
        self, widget: QWidget, dpr: float, phase: tuple[float, float], dark: bool, effect: Any
    ) -> QColor | None:
        if (bgKey := _surfaceBgKey(widget, dpr, phase, dark, effect)) != self._bgKey:
            self._bg = _sampleSurfaceBg(widget)
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, self._bg is not None)
            self._bgKey = bgKey
        return self._bg

    def _beginPhasePainter(self, p: QPainter, dpr: float, phase: tuple[float, float]) -> None:
        if self._bg is not None:
            p.setCompositionMode(_SRC_MODE)
        p.scale(1.0 / dpr, 1.0 / dpr)
        if phase[0] or phase[1]:
            p.translate(-phase[0], -phase[1])


class _FlattenScrollLayer(_VsyncOverlay):
    """Subpixel-phase-locked flattening layer: eliminates fractional-DPI (fx,fy) drift & tile-seam tears."""

    def __init__(self, area: ScrollArea, hub: _VsyncHub) -> None:
        super().__init__(area, hub)
        self._area, self._viewport = area, area.viewport()
        self._bar, self._native = area._smoothBar, area.verticalScrollBar()
        self._tiles: OrderedDict[int, QPixmap] = OrderedDict()
        self._tileSigs: dict[int, tuple[Any, ...]] = {}
        self._elideCache: dict[tuple[bool, str, int], str] = {}
        self._taskMetrics: tuple[Any, ...] | None = None
        self._metricsFromSample = self._dark = self._navChecked = self._dragging = False
        self._cacheKey: tuple[Any, ...] = ()
        self._accentName = ""
        self._isTaskPage = hasattr(area.parent(), "_displayOrder")
        self._tileH = 256 if self._isTaskPage else 128
        self._nav: Any = None
        self._y = self._target = self._lastNow = self._dragV0 = 0.0
        self._dragY0, self._dir = 0, 1
        self._prebakeIdx: int | None = None
        self._idleClear = QTimer(self, singleShot=True, timeout=self._clearCache)

        self._origAni = self._bar.ani
        self._origAni.stop()
        self._bar.ani = self
        self._origPress, self._origMove, self._origRelease = (
            self._bar.mousePressEvent, self._bar.mouseMoveEvent, self._bar.mouseReleaseEvent,
        )
        self._bar.mousePressEvent, self._bar.mouseMoveEvent, self._bar.mouseReleaseEvent = (
            self._onBarPress, self._onBarMove, self._onBarRelease,
        )

        self._hadFastSlot = sys.platform == "win32" and isinstance(area, FastScrollArea)
        if self._hadFastSlot:
            self._bar.valueChanged.disconnect(area._onScrollValueChanged)
            self._bar.valueChanged.connect(self._native.setValue)
            self._origScrollContentsBy = area.scrollContentsBy
            # Disable FastScrollArea WA_OpaquePaintEvent BitBlt so live window resizes never smear Mica trails
            area.scrollContentsBy = lambda dx, dy: ScrollArea.scrollContentsBy(area, dx, dy)  # type: ignore[method-assign]

        self._viewport.installEventFilter(self)
        area.installEventFilter(self)
        self._bar.destroyed.connect(self._onDestroyed)
        self._native.destroyed.connect(self._onDestroyed)

    def _clearCache(self) -> None:
        self._tiles.clear()
        self._tileSigs.clear()
        self._elideCache.clear()
        self._taskMetrics, self._metricsFromSample = None, False

    def _onDestroyed(self, *_args: Any) -> None:
        self._active = self._dragging = False
        self._hub.unregister(self._tick)
        self._clearCache()

    # ── SmoothScrollBar.ani drop-in protocol ──

    def state(self) -> QAbstractAnimation.State:
        return QAbstractAnimation.State.Running if self._active else QAbstractAnimation.State.Stopped

    def endValue(self) -> int: return _qRound(self._target)
    def setDuration(self, _msecs: int) -> None: pass
    def setEasingCurve(self, _curve: Any) -> None: pass
    def setStartValue(self, value: int) -> None:
        if not self._active:
            self._y = float(value)
    def setEndValue(self, value: int) -> None: self._target = float(value)
    def start(self) -> None: self.engage(self._target)

    def stop(self, *_args: Any) -> None:
        if not self._active:
            return
        if not isValid(self._area):
            self._onDestroyed()
            return
        self._dragging = False
        self._settle(_alignPhysicalScroll(self._y, self._native.maximum(), self._area.devicePixelRatioF()))

    # ── Cache validation, dirty-signature check & subpixel-exact tile rasterizer ──

    def _maxTiles(self) -> int:
        return max(4 if self._isTaskPage else 6, math.ceil(self._viewport.height() / self._tileH) + 2)

    def _visibleTileRange(self, y: float, dpr: float, fy: float, maxTile: int) -> tuple[int, int, int]:
        py, ph = _qRound(y * dpr), math.ceil(self.height() * dpr)
        if ph <= 0:
            return py, 0, -1
        tilePh = self._tileH * dpr
        first, last = max(0, int(py // tilePh)), min(maxTile, int((py + ph - 1) // tilePh))
        if last < maxTile and _qRound(last * tilePh) + math.ceil(tilePh + fy) - fy < py + ph:
            last += 1
        return py, first, last

    def _validateCache(self, content: QWidget, dpr: float) -> tuple[int, tuple[float, float]]:
        w, h, phase = max(1, content.width()), content.height(), _widgetPhase(self._viewport, dpr)
        dark, accentName, effect = isDarkTheme(), themeColor().name(), cfg.backgroundEffect.value
        self._dark, self._accentName = dark, accentName
        self._updateSurfaceBg(self._area, dpr, phase, dark, effect)
        key: tuple[Any, ...] = (w, h, self.width(), dpr, phase, dark, accentName, effect, bool(self._area.property("md3Surface")))
        if self._isTaskPage:
            owner = self._area.parent()
            order = owner._displayOrder
            key += (
                len(order), order[0] if order else "", order[-1] if order else "",
                owner._isSelectionMode, cfg.isCategoryEnabled.value, TaskCard.ROW_HEIGHT, owner.ROW_SPACING,
            )
        if key != self._cacheKey:
            self._clearCache()
            self._cacheKey = key
        return w, phase

    def _taskTileSig(self, idx: int, contentH: int) -> tuple[Any, ...]:
        owner = self._area.parent()
        if not (order := owner._displayOrder):
            return ()
        stride, y0 = TaskCard.ROW_HEIGHT + owner.ROW_SPACING, idx * self._tileH
        first, last = max(0, y0 // stride), min(len(order) - 1, (y0 + min(self._tileH, max(1, contentH - y0))) // stride)
        taskSvc, liveCards = owner._taskService, owner._liveCards
        selectedIds = owner._selectedIds if owner._isSelectionMode else ()
        rows: list[Any] = []
        for row in range(first, last + 1):
            tid = order[row]
            if (task := taskSvc.taskById(tid)) is None:
                rows.append((tid, None))
                continue
            lc = liveCards.get(tid)
            rows.append((
                tid, task.status, task.name, task.category, task.fileSize, task.isSeeding, task.completedAt,
                tid in selectedIds, task.currentSnapshot() if task.status == TaskStatus.RUNNING else None,
                (not lc.statusLabel.isHidden(), lc.statusLabel.text(), lc._isFileMissing) if lc is not None else None,
            ))
        return tuple(rows)

    def _getTaskMetrics(
        self, liveCards: dict[str, TaskCard], isMd3: bool, selMode: bool, rowH: int, dark: bool, dpr: float
    ) -> tuple[Any, ...]:
        if self._taskMetrics is not None and (self._metricsFromSample or not liveCards):
            return self._taskMetrics
        sample = next((c for c in liveCards.values() if isValid(c) and c.width() > 0), None)
        btnSizes: dict[type, tuple[int, int, int]] = {}
        if sample is not None:
            m = sample.hBoxLayout.contentsMargins()
            hMargin, rMargin, hSpace = m.left(), m.right(), sample.hBoxLayout.spacing()
            iconX, iconY = PAGE_MARGIN + sample.iconLabel.x(), sample.iconLabel.y()
            nl, contentLayout = sample.nameLabel, sample.hBoxLayout.itemAt(2).layout()
            textX, nameY, nameH, titleFont = PAGE_MARGIN + nl.x(), nl.y(), max(16, nl.height()), nl.font()
            infoSpace = contentLayout.itemAt(1).layout().spacing()
            infoSample = next(
                (lbl for lbl in (*(getattr(sample, f"{f.name}Label") for f in sample.infoFields), sample.statusLabel)
                 if not lbl.isHidden() and lbl.width() > 0),
                None,
            )
            infoY, infoH, bodyFont = (
                (infoSample.y(), max(16, infoSample.height()), infoSample.font())
                if infoSample is not None
                else (nameY + nameH + contentLayout.spacing(), nameH, sample.statusLabel.font())
            )
            for c in liveCards.values():
                if isValid(c) and c.width() > 0:
                    for spec in c.buttons:
                        bcls = _buttonMeta(spec.buttonType)[0]
                        if bcls not in btnSizes and (b := getattr(c, f"{spec.name}Button", None)) is not None and not b.isHidden() and b.width() > 0:
                            btnSizes[bcls] = (b.width(), b.height(), b.y())
                    if len(btnSizes) >= 3:
                        break
            self._metricsFromSample = True
        else:
            titleFont = getFont(14, QFont.Weight.Medium if isMd3 else QFont.Weight.DemiBold)
            bodyFont = getFont(14, QFont.Weight.Normal)
            hMargin = rMargin = 16 if isMd3 else 12
            hSpace = infoSpace = 10 if isMd3 else 6
            iconX, iconY = PAGE_MARGIN + hMargin + ((23 + hSpace) if selMode else 0), (rowH - 48) // 2
            textX = iconX + 48 + hSpace + (4 if isMd3 else 2)
            nameY, nameH, infoY, infoH = (12, 19, 40, 19) if isMd3 else (8, 19, 33, 19)
            self._metricsFromSample = False

        accent = themeColor()
        self._taskMetrics = (
            hMargin, rMargin, hSpace, infoSpace, iconX, iconY, textX, nameY, nameH, infoY, infoH,
            (nameH - 16) // 2, (infoH - 16) // 2, titleFont, bodyFont, QFontMetrics(titleFont), QFontMetrics(bodyFont),
            btnSizes, accent, QPen(QColor(0, 0, 0, 20 if dark else 15), 1.0),
            QColor(200, 170, 100) if dark else QColor(200, 160, 80),
            QPen(accent, 2.0) if selMode else None,
            QColor(accent.red(), accent.green(), accent.blue(), 28) if selMode else None,
            _fluentPixmap("INFO", dark, dpr),
        )
        return self._taskMetrics

    def _elide(self, fm: QFontMetrics, isBody: bool, text: str, maxW: int) -> str:
        key = (isBody, text, maxW)
        if (res := self._elideCache.get(key)) is not None:
            return res
        return _cachePut(self._elideCache, key, fm.elidedText(text, _ELIDE_R, maxW), 512)

    def _renderTaskTile(self, p: QPainter, y0: int, h: int, w: int, dpr: float) -> None:
        """Exact-metric direct QPainter TaskCard renderer driven by native CardClass specs."""
        owner = self._area.parent()
        if not (order := owner._displayOrder):
            return
        taskSvc, featSvc, catSvc = owner._taskService, owner._featureService, owner._categoryService
        liveCards, catEnabled = owner._liveCards, cfg.isCategoryEnabled.value and catSvc is not None
        selMode, selectedIds = owner._isSelectionMode, owner._selectedIds if owner._isSelectionMode else ()
        rowH, stride = TaskCard.ROW_HEIGHT, TaskCard.ROW_HEIGHT + owner.ROW_SPACING
        cardW = max(1, w - PAGE_MARGIN - max(0, PAGE_MARGIN - self._area.viewportMargins().right()))
        dark, accentName, isMd3 = self._dark, self._accentName, bool(self._area.property("md3Surface"))
        cardBg, textCol = _CARD_PALETTE[(isMd3, dark)]
        radius, extraPad = (20.0, 4) if isMd3 else (5.0, 2)
        (
            hMargin, rMargin, hSpace, infoSpace, iconX, iconY, textX, nameY, nameH, infoY, infoH,
            nameIconDy, infoIconDy, titleFont, bodyFont, titleFm, bodyFm, btnSizes,
            accent, borderPen, warnCol, checkedPen, checkedBg, icInfo,
        ) = self._getTaskMetrics(liveCards, isMd3, selMode, rowH, dark, dpr)

        p.setRenderHint(_AA_HINT, True)
        first, last = max(0, (y0 - 1) // stride), min(len(order) - 1, (y0 + h) // stride)
        now, origIsExisting = time.monotonic(), _tc.isExisting
        _tc.isExisting = _existsCached
        try:
            for row in range(first, last + 1):
                tid = order[row]
                if (task := taskSvc.taskById(tid)) is None:
                    continue
                cy, st, isChecked = row * stride - y0, task.status, tid in selectedIds
                cardCls = _resolveCardClass(featSvc, task)
                btnSpecs, infoSpecs = _cardSpecs(cardCls)

                visBtns: list[tuple[type, int, int, int, str, bool]] = []
                btnsW = 0
                for states, default, cls, bw, bh, defIcon in btnSpecs:
                    fn = (states.get(st) or states.get(None)) if states else None
                    bstate = fn(task) if fn else default
                    if not bstate.visible:
                        continue
                    bw, bh, by = btnSizes[cls] if cls in btnSizes else (bw, bh, (rowH - bh) // 2)
                    icName = getattr(bstate.icon, "name", defIcon) if bstate.icon is not None else defIcon
                    visBtns.append((cls, bw, bh, by, icName, bool(bstate.enabled)))
                    btnsW += bw
                btnsX = PAGE_MARGIN + cardW - rMargin - btnsW - max(0, len(visBtns) - 1) * hSpace
                infoRight = btnsX - hSpace
                textW = max(60, infoRight - textX - extraPad)

                # Card surface & border (exact 2-pass match to CardWidget.paintEvent / MD3 surface)
                if isChecked:
                    p.setPen(checkedPen)
                    p.setBrush(checkedBg)
                    p.drawRoundedRect(QRectF(PAGE_MARGIN + 2.0, cy + 2.0, cardW - 4.0, rowH - 4.0), radius, radius)
                else:
                    cardRect = QRectF(PAGE_MARGIN + 1.0, cy + 1.0, cardW - 2.0, rowH - 2.0)
                    if not isMd3:
                        p.setPen(borderPen)
                        p.setBrush(_NO_BRUSH)
                        p.drawRoundedRect(cardRect, radius, radius)
                    p.setPen(_NO_PEN)
                    p.setBrush(cardBg)
                    p.drawRoundedRect(cardRect, radius, radius)

                if selMode:
                    p.setPen(_NO_PEN if isChecked else _UNCHECKED_PEN)
                    p.setBrush(accent if isChecked else _NO_BRUSH)
                    p.drawRoundedRect(QRectF(PAGE_MARGIN + hMargin, cy + (rowH - 20) // 2, 20.0, 20.0), 4.0, 4.0)

                outPath = task.outputPath
                p.drawPixmap(iconX, cy + iconY, 48, 48, _cachedTaskIconPixmap(outPath, task.isOutputFolder, dpr))
                progress, speed, received = task.currentSnapshot()
                isDone = st == TaskStatus.COMPLETED
                isMissing = isDone and task.hasOutputFile and not _existsCached(outPath, now)

                tX, tW = textX, textW
                if catEnabled and task.category and (cat := catSvc.categoryById(task.category)) is not None:
                    p.drawPixmap(tX, cy + nameY + nameIconDy, 16, 16, _fluentPixmap(cat.icon if hasattr(FluentIcon, cat.icon) else "TAG", dark, dpr))
                    tX, tW = tX + 20, max(40, tW - 20)
                rawTitle = (nameFmt(task, speed, received) if (nameFmt := cardCls.nameFormats.get(st)) else None) or task.name
                p.setFont(titleFont)
                p.setPen(textCol)
                p.drawText(tX, cy + nameY, tW, nameH, _ALIGN_VL, self._elide(titleFm, False, rawTitle, tW))

                p.setFont(bodyFont)
                ix, iy = textX, cy + infoY
                for formats, fIcon in infoSpecs:
                    if ix + 24 >= infoRight:
                        break
                    if (formatter := formats.get(st) or formats.get(None)) is None or (valText := formatter(task, speed, received)) is None:
                        continue
                    p.drawPixmap(ix, iy + infoIconDy, 16, 16, _fluentPixmap(fIcon, dark, dpr))
                    ix += 20
                    p.drawText(ix, iy, max(10, infoRight - ix), infoH, _ALIGN_VL, valText)
                    ix += bodyFm.size(_TEXT_SINGLE, valText).width() + infoSpace

                if (liveCard := liveCards.get(tid)) is not None:
                    stText = None if liveCard.statusLabel.isHidden() else liveCard.statusLabel.text()
                    stWarn = bool(liveCard._isFileMissing)
                else:
                    stText, stWarn = _taskStatusText(task, st, isDone, isMissing), isMissing

                if stText and ix + 24 < infoRight:
                    p.drawPixmap(ix, iy + infoIconDy, 16, 16, icInfo)
                    ix += 20
                    if stWarn:
                        p.setPen(warnCol)
                    remW = max(10, infoRight - ix)
                    p.drawText(ix, iy, remW, infoH, _ALIGN_VL, self._elide(bodyFm, True, stText, remW))

                bx = btnsX
                for cls, bw, bh, by, icName, enabled in visBtns:
                    p.drawPixmap(bx, cy + by, _buttonPixmap(cls, bw, bh, icName, enabled, dark, accentName, dpr))
                    bx += bw + hSpace

                if st in (TaskStatus.RUNNING, TaskStatus.PAUSED, TaskStatus.FAILED) and progress > 0:
                    barW = max(2.0, (cardW - 8.0) * min(100.0, progress) / 100.0)
                    p.setPen(_NO_PEN)
                    p.setBrush(accent if st == TaskStatus.RUNNING else (_BAR_FAILED if st == TaskStatus.FAILED else _BAR_PAUSED))
                    p.drawRoundedRect(QRectF(PAGE_MARGIN + 4.0, cy + rowH - 4.0, barW, 4.0), 2.0, 2.0)
        finally:
            _tc.isExisting = origIsExisting

    def _ensureTile(
        self, idx: int, content: QWidget, w: int, dpr: float, phase: tuple[float, float], recycled: list[QPixmap] | None = None
    ) -> QPixmap:
        if (pm := self._tiles.get(idx)) is not None:
            self._tiles.move_to_end(idx)
            return pm
        fx, fy = phase
        tileH, y0, contentH = self._tileH, idx * self._tileH, content.height()
        h = min(tileH, max(1, contentH - y0))
        # Disjoint physical height [py0, py1) prevents 1px semi-transparent double-alpha seam lines at fy > 0!
        pw = math.ceil((max(w, self.width()) * dpr) + fx) + 1
        ph = math.ceil((h * dpr) + fy) if (y0 + tileH >= contentH) else max(1, _qRound((idx + 1) * tileH * dpr) - _qRound(idx * tileH * dpr))

        pm = None
        if recycled:
            for i in range(len(recycled) - 1, -1, -1):
                if (recycled[i].width(), recycled[i].height()) == (pw, ph):
                    pm = recycled.pop(i)
                    break
        while len(self._tiles) >= self._maxTiles():
            oldIdx, oldPm = self._tiles.popitem(last=False)
            self._tileSigs.pop(oldIdx, None)
            if pm is None and (oldPm.width(), oldPm.height()) == (pw, ph):
                pm = oldPm
        if pm is None:
            pm = QPixmap(pw, ph)
            pm.setDevicePixelRatio(dpr)

        pm.fill(self._bg if self._bg is not None else _TRANSPARENT)
        with QPainter(pm) as p:
            if fx or fy:
                p.translate(fx / dpr, fy / dpr)
            if self._isTaskPage:
                self._renderTaskTile(p, y0, h, w, dpr)
            else:
                padTop = 1 if (y0 > 0 and fy > 0.0) else 0
                content.render(p, QPoint(0, -padTop), QRegion(0, y0 - padTop, w, h + padTop), _DRAW_CHILDREN)
        self._tiles[idx] = pm
        if self._isTaskPage:
            self._tileSigs[idx] = self._taskTileSig(idx, contentH)
        return pm

    # ── Scroll & drag engagement ──

    def engage(self, target: float) -> None:
        content, mx = self._area.widget(), self._native.maximum()
        if content is None or mx <= 0:
            return
        dpr = self._area.devicePixelRatioF()
        self._target = max(0.0, min(target, float(mx))) if self._dragging else float(_alignPhysicalScroll(target, mx, dpr))
        self._bar.resetValue(_qRound(self._target))
        self._idleClear.stop()
        if self._active:
            return
        self._y = float(self._native.value())
        if abs(self._y - self._target) < 0.08 and not self._dragging:
            return
        self._lastNow, self._active = time.perf_counter(), True
        self.setGeometry(self._viewport.geometry())
        _syncScrollWidth(self._area)
        w, phase = self._validateCache(content, dpr)
        contentH = content.height()
        _, first, last = self._visibleTileRange(self._y, dpr, phase[1], max(0, (contentH - 1) // self._tileH))
        recycled: list[QPixmap] = []
        if self._isTaskPage and self._tiles:
            for idx in list(self._tiles):
                if self._tileSigs.get(idx) != self._taskTileSig(idx, contentH):
                    recycled.append(self._tiles.pop(idx))
                    self._tileSigs.pop(idx, None)
        for idx in range(first, last + 1):
            self._ensureTile(idx, content, w, dpr, phase, recycled)
        if (focused := QApplication.focusWidget()) is not None and (focused is content or content.isAncestorOf(focused)):
            focused.clearFocus()
        self._area.setUpdatesEnabled(False)
        content.hide()
        self.show()
        self.raise_()
        self._bar.raise_()
        self._area.setUpdatesEnabled(True)
        self.update()
        self._hub.register(self._tick)

    def _settle(self, finalY: int) -> None:
        self._active = False
        self._hub.unregister(self._tick)
        finalY, oldY, content = max(0, min(finalY, self._native.maximum())), self._native.value(), self._area.widget()
        self._area.setUpdatesEnabled(False)
        try:
            self._bar._value = finalY
            self._native.setValue(finalY)
            self._bar.resetValue(finalY)
            self._bar._adjustHandlePos()
            if self._isTaskPage and finalY == oldY:
                self._area.parent()._refreshViewport()
            if content is not None:
                content.show()
                if not self._isTaskPage and content.layout() is not None:
                    content.layout().invalidate()
                    content.layout().activate()
            self.hide()
        finally:
            self._area.setUpdatesEnabled(True)
        self._viewport.update()
        self._idleClear.start(4000)

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        et = ev.type()
        if et == QEvent.Type.Wheel and obj is self._viewport:
            cur = self._target if self._active else float(self._native.value())
            handled, newTarget = _wheelDeltaTarget(cur, float(self._native.maximum()), ev.angleDelta().y(), self._active)
            if not handled:
                return False
            if newTarget is not None:
                self.engage(newTarget)
            ev.accept()
            return True
        if et == QEvent.Type.Resize or (et == QEvent.Type.Hide and obj is self._area):
            self.stop()
            self._clearCache()
            if et == QEvent.Type.Resize:
                self._resetPaintTiming()
        return False

    def _onBarPress(self, e: Any) -> None:
        pt = e.position().toPoint()
        if self._bar.childAt(pt) is self._bar.handle:
            self._bar._isPressed = self._dragging = True
            self._dragY0, self._dragV0 = pt.y(), self._y if self._active else float(self._native.value())
            self.engage(self._dragV0)
            self._bar.sliderPressed.emit()
            return
        self._dragging = False
        if self._bar._isSlideResion(pt):
            pos = max(0, pt.y() - self._bar._padding - self._bar.handle.height() // 2)
            self.engage(pos / max(self._bar._slideLength(), 1) * self._native.maximum())
            return
        self._origPress(e)

    def _onBarMove(self, e: Any) -> None:
        if self._dragging:
            self.engage(self._dragV0 + (e.position().toPoint().y() - self._dragY0) / max(self._bar._slideLength(), 1) * self._native.maximum())

    def _onBarRelease(self, e: Any) -> None:
        self._dragging = False
        if self._active:
            self._target = float(_alignPhysicalScroll(self._target, self._native.maximum(), self._area.devicePixelRatioF()))
        self._origRelease(e)

    def _tick(self, now: float) -> None:
        if not self._active:
            return
        if not isValid(self._area):
            self._onDestroyed()
            return
        if (delta := self._target - self._y) != 0.0:
            self._dir = 1 if delta > 0.0 else -1
        self._y = _expStep(self._y, self._target, 42.0 if self._dragging else 11.0, self._lastNow, now)
        self._lastNow = now
        self._bar._value = max(0, min(_qRound(self._y), self._bar.maximum()))
        self._bar._adjustHandlePos()
        if not self._isTaskPage:
            self._syncNav(self._bar._value)
        if not self._dragging and abs(self._y - self._target) < 0.08:
            self._settle(_qRound(self._target))
            return
        self._schedulePaint()

    def _prebakeNext(self) -> None:
        idx, self._prebakeIdx = self._prebakeIdx, None
        if not self._active or idx is None or idx in self._tiles or not isValid(self._area):
            return
        if (content := self._area.widget()) is None:
            return
        dpr = self.devicePixelRatioF()
        w, phase = self._validateCache(content, dpr)
        if 0 <= idx <= max(0, (content.height() - 1) // self._tileH):
            self._ensureTile(idx, content, w, dpr, phase)

    def _syncNav(self, y: int) -> None:
        if not self._navChecked:
            self._navChecked = True
            if (parent := self._area.parent()) is not None:
                from app.view.components.setting_card_group import SettingGroupNav
                self._nav = next((n for n in parent.findChildren(SettingGroupNav) if n._targetArea is self._area), None)
        nav = self._nav
        if nav is None or not isValid(nav):
            return
        if nav._jumpGroup is not None and abs(self._area.scrollTarget() - nav._scrollValueOf(nav._jumpGroup)) > _dpiStep(self._area.devicePixelRatioF()):
            nav._jumpGroup = None
        visible = [(i, g) for i in range(nav.count()) if not (g := nav.item(i).data(Qt.ItemDataRole.UserRole)).isHidden()]
        if not visible:
            return
        if nav._jumpGroup is not None and (jumpRow := next((r for r, g in visible if g is nav._jumpGroup), None)) is not None:
            nav._selectRow(jumpRow)
            return
        anchorY, chosenRow = y + PAGE_MARGIN + 24, visible[0][0]
        if y > 0:
            for row, g in visible:
                if g.y() <= anchorY:
                    chosenRow = row
                else:
                    break
        nav._selectRow(chosenRow)

    def paintEvent(self, _ev: Any) -> None:
        if (content := self._area.widget()) is None:
            return
        t0, dpr = time.perf_counter(), self.devicePixelRatioF()
        w, phase = self._validateCache(content, dpr)
        maxTile = max(0, (content.height() - 1) // self._tileH)
        py, first, last = self._visibleTileRange(self._y, dpr, phase[1], maxTile)
        if first > last:
            return
        fx, fy, bg, hadMiss = phase[0], phase[1], self._bg, False
        with QPainter(self) as p:
            self._beginPhasePainter(p, dpr, phase)
            bottomY = 0
            for idx in range(first, last + 1):
                destY = _qRound(idx * self._tileH * dpr) - py
                hadMiss |= idx not in self._tiles
                pm = self._ensureTile(idx, content, w, dpr, phase)
                p.drawPixmap(QRect(0, destY, pm.width(), pm.height()), pm)
                bottomY = destY + pm.height()
            if bg is not None and bottomY < (hPx := math.ceil(self.height() * dpr + fy) + 1):
                p.fillRect(0, bottomY, math.ceil(self.width() * dpr + fx) + 1, hPx - bottomY, bg)
        self._hadMiss = hadMiss
        ms = self._recordInteriorPaint(t0)
        if not hadMiss and self._prebakeIdx is None and ms < self._hub.frameBudgetMs * 0.55:
            nxt = (last + 1) if self._dir > 0 else (first - 1)
            if 0 <= nxt <= maxTile and nxt not in self._tiles:
                self._prebakeIdx = nxt
                QTimer.singleShot(0, self._prebakeNext)

    def restore(self) -> None:
        self.stop()
        self._idleClear.stop()
        self._clearCache()
        self._viewport.removeEventFilter(self)
        self._area.removeEventFilter(self)
        self._bar.ani = self._origAni
        self._bar.mousePressEvent, self._bar.mouseMoveEvent, self._bar.mouseReleaseEvent = (
            self._origPress, self._origMove, self._origRelease,
        )
        if self._hadFastSlot:
            self._bar.valueChanged.disconnect(self._native.setValue)
            self._bar.valueChanged.connect(self._area._onScrollValueChanged)
            self._area.scrollContentsBy = self._origScrollContentsBy  # type: ignore[method-assign]
        self.deleteLater()


class _PageTransitionLayer(_VsyncOverlay):
    """DwmFlush VSync flattened page transition: exact PopUpAniStackedWidget OutQuad slide at 160 Hz, 0 MiB idle RAM."""

    def __init__(self, view: PopUpAniStackedWidget, hub: _VsyncHub) -> None:
        super().__init__(view, hub)
        self._view = view
        self._snap: QPixmap | None = None
        self._corner: tuple[QPixmap, QRegion] | None = None
        self._cornerCache: dict[tuple[Any, ...], tuple[QPixmap, QRegion] | None] = {}
        self._targetWidget: QWidget | None = None
        self._phase = self._delta = self._cur = (0.0, 0.0)
        self._lastSize, self._t0, self._duration = (0, 0), 0.0, 0.3
        self._curve = QEasingCurve(QEasingCurve.Type.OutQuad)
        self._origSetCurrentIndex = view.setCurrentIndex
        view.setCurrentIndex = self._onSetCurrentIndex  # type: ignore[method-assign]
        view.installEventFilter(self)
        view.destroyed.connect(self._onDestroyed)

    def _clearState(self) -> None:
        self._active = False
        self._hub.unregister(self._tick)
        self._snap = self._corner = self._targetWidget = None

    def _onDestroyed(self, *_args: Any) -> None:
        self._clearState()
        self._bg, self._bgKey = None, ()
        self._cornerCache.clear()

    def _onSetCurrentIndex(
        self, index: int, needPopOut: bool = False, showNextWidgetDirectly: bool = True,
        duration: int = 250, easingCurve: Any = QEasingCurve.Type.OutQuad,
    ) -> None:
        view = self._view
        if (
            index < 0 or index >= view.count() or index == view.currentIndex()
            or not view.isAnimationEnabled or needPopOut or duration <= 0 or not view.isVisible()
            or getattr((nextInfo := view.aniInfos[index]).widget, "_loadingView", None) is not None
        ):
            self._origSetCurrentIndex(index, needPopOut, showNextWidgetDirectly, duration, easingCurve)
            return

        if self._active:
            self.finish(emitFinished=False)
        if view._ani is not None and view._ani.state() == QAbstractAnimation.State.Running:
            view._ani.stop()
            try:
                view._ani.finished.disconnect()
            except RuntimeError:
                pass

        w, h = view.width(), view.height()
        if w <= 0 or h <= 0:
            QStackedWidget.setCurrentIndex(view, index)
            return
        if (w, h) != self._lastSize:
            self._lastSize = (w, h)
            self._resetPaintTiming()

        nextWidget, dpr = nextInfo.widget, view.devicePixelRatioF()
        phase = _widgetPhase(view, dpr)
        fx, fy = phase
        wasResized = nextWidget.width() != w or nextWidget.height() != h
        QStackedWidget.setCurrentIndex(view, index)
        if wasResized:
            _syncWidgetLayout(nextWidget, w, h)
        else:
            nextWidget.setGeometry(0, 0, w, h)
            if nextWidget.layout() is not None:
                nextWidget.layout().activate()

        dark, effect = isDarkTheme(), cfg.backgroundEffect.value
        bg = self._updateSurfaceBg(view, dpr, phase, dark, effect)
        corner = None
        if bg is not None:
            ckey = (bg.rgba(), dpr, phase, dark, effect, view.window().styleSheet())
            corner = self._cornerCache[ckey] if ckey in self._cornerCache else _cachePut(
                self._cornerCache, ckey, _captureCornerOverlay(view, bg, dpr, phase), 8
            )
        snap = QPixmap(math.ceil(w * dpr + fx) + 1, math.ceil(h * dpr + fy) + 1)
        snap.setDevicePixelRatio(dpr)
        snap.fill(bg if bg is not None else _TRANSPARENT)
        with QPainter(snap) as p:
            if fx or fy:
                p.translate(fx / dpr, fy / dpr)
            nextWidget.render(p, QPoint(0, 0), QRegion(0, 0, w, h), _DRAW_CHILDREN)

        view.setUpdatesEnabled(False)
        try:
            nextWidget.hide()
            self._snap, self._corner, self._targetWidget, self._phase = snap, corner, nextWidget, phase
            self._delta = self._cur = (float(nextInfo.deltaX), float(nextInfo.deltaY))
            self._duration = duration / 1000.0
            self._curve = easingCurve if isinstance(easingCurve, QEasingCurve) else QEasingCurve(easingCurve)
            self._active = True
            self.setGeometry(0, 0, w, h)
            self.show()
            self.raise_()
        finally:
            view.setUpdatesEnabled(True)

        self._t0 = time.perf_counter()
        self._hub.register(self._tick)
        self.update()
        view.aniStart.emit()

    def finish(self, *, emitFinished: bool = True) -> None:
        if not self._active:
            return
        target = self._targetWidget
        self._clearState()
        if not isValid(self):
            return
        view = self._view
        view.setUpdatesEnabled(False)
        try:
            if target is not None and isValid(target):
                if target.size() != view.size() or target.pos() != QPoint(0, 0):
                    _syncWidgetLayout(target, view.width(), view.height())
                if view.currentWidget() is target:
                    target.show()
            self.hide()
        finally:
            view.setUpdatesEnabled(True)
        view.update()
        if emitFinished:
            view.aniFinished.emit()

    def _tick(self, now: float) -> None:
        if not self._active:
            return
        if not isValid(self):
            self._onDestroyed()
            return
        if (progress := min(1.0, max(0.0, (now - self._t0) / self._duration))) >= 1.0:
            self.finish()
            return
        rem = 1.0 - self._curve.valueForProgress(progress)
        self._cur = (self._delta[0] * rem, self._delta[1] * rem)
        self._schedulePaint()

    def paintEvent(self, _ev: Any) -> None:
        if (snap := self._snap) is None:
            return
        t0, dpr = time.perf_counter(), self.devicePixelRatioF()
        fx, fy, bg = self._phase[0], self._phase[1], self._bg
        dx, dy = _qRound(self._cur[0] * dpr), _qRound(self._cur[1] * dpr)
        wPx, hPx = math.ceil(self.width() * dpr + fx) + 1, math.ceil(self.height() * dpr + fy) + 1
        with QPainter(self) as p:
            self._beginPhasePainter(p, dpr, self._phase)
            if bg is not None:
                if dy > 0:
                    p.fillRect(0, 0, wPx, min(dy, hPx), bg)
                if dx > 0:
                    p.fillRect(0, 0, min(dx, wPx), hPx, bg)
                if (snapRight := dx + snap.width()) < wPx:
                    p.fillRect(max(0, snapRight), 0, wPx - max(0, snapRight), hPx, bg)
                if (snapBottom := dy + snap.height()) < hPx:
                    p.fillRect(0, max(0, snapBottom), wPx, hPx - max(0, snapBottom), bg)
            sx, sy, tx, ty = max(0, -dx), max(0, -dy), max(0, dx), max(0, dy)
            visW, visH = min(snap.width() - sx, wPx - tx), min(snap.height() - sy, hPx - ty)
            if visW > 0 and visH > 0:
                p.drawPixmap(QRect(tx, ty, visW, visH), snap, QRect(sx, sy, visW, visH))
            if self._corner is not None:
                cpm, creg = self._corner
                p.setClipRegion(creg)
                p.drawPixmap(QRect(0, 0, cpm.width(), cpm.height()), cpm)
        self._recordInteriorPaint(t0)

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        et = ev.type()
        if et == QEvent.Type.Resize:
            self._resetPaintTiming()
        if self._active and et in (QEvent.Type.Resize, QEvent.Type.Hide):
            self.finish()
        return False

    def restore(self) -> None:
        self.finish(emitFinished=False)
        self._onDestroyed()
        if isValid(self._view):
            self._view.removeEventFilter(self)
            self._view.setCurrentIndex = self._origSetCurrentIndex  # type: ignore[method-assign]
        self.deleteLater()


class _VsyncListScroll(QObject):
    """Lightweight DwmFlush VSync wheel scroller for ListWidget (e.g. SettingGroupNav when window is compact)."""

    def __init__(self, view: QListWidget, hub: _VsyncHub) -> None:
        super().__init__(view)
        self._view, self._viewport, self._bar, self._hub = view, view.viewport(), view.verticalScrollBar(), hub
        self._y = self._target = self._lastNow = 0.0
        self._active = False
        self._viewport.installEventFilter(self)
        view.installEventFilter(self)
        view.destroyed.connect(self._stop)

    def _stop(self, *_args: Any) -> None:
        if self._active:
            self._active = False
            self._hub.unregister(self._tick)

    def _tick(self, now: float) -> None:
        if not self._active:
            return
        if not isValid(self._view):
            self._stop()
            return
        self._y, self._lastNow = _expStep(self._y, self._target, 11.0, self._lastNow, now), now
        val = max(0, min(_qRound(self._y), self._bar.maximum()))
        if abs(self._y - self._target) < 0.15:
            self._stop()
            val = max(0, min(_qRound(self._target), self._bar.maximum()))
        if self._bar.value() != val:
            self._bar.setValue(val)

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        et = ev.type()
        if et == QEvent.Type.Wheel and obj is self._viewport:
            cur = self._target if self._active else float(self._bar.value())
            handled, newTarget = _wheelDeltaTarget(cur, float(self._bar.maximum()), ev.angleDelta().y(), self._active)
            if not handled:
                return False
            if newTarget is not None:
                self._target = newTarget
                if not self._active:
                    self._y, self._lastNow, self._active = float(self._bar.value()), time.perf_counter(), True
                    self._hub.register(self._tick)
            ev.accept()
            return True
        if et in (QEvent.Type.Hide, QEvent.Type.MouseButtonPress) and self._active:
            self._stop()
        return False

    def restore(self) -> None:
        self._stop()
        if isValid(self._view):
            self._viewport.removeEventFilter(self)
            self._view.removeEventFilter(self)
        self.deleteLater()


class _ScrollHook(QObject):
    """Attaches scroll & page-transition flattening layers, icon cache, and multi-monitor refresh sync."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._hub = _VsyncHub(self)
        self._layers: dict[int, _FlattenScrollLayer] = {}
        self._lists: dict[int, _VsyncListScroll] = {}
        self._transitions: dict[int, _PageTransitionLayer] = {}
        self._specs: tuple[tuple[type[QWidget], dict[int, Any], type], ...] = (
            (ScrollArea, self._layers, _FlattenScrollLayer),
            (QListWidget, self._lists, _VsyncListScroll),
            (PopUpAniStackedWidget, self._transitions, _PageTransitionLayer),
        )
        self._boundWindows: dict[int, Any] = {}
        self._origTaskCardIconProvider: Any = None

    def install(self) -> None:
        self._origTaskCardIconProvider = _tc.QFileIconProvider
        _tc.QFileIconProvider = _CachedIconProvider
        app = QApplication.instance()
        app.installEventFilter(self)
        app.aboutToQuit.connect(self._hub.shutdown)
        for win in app.topLevelWidgets():
            self._attachWidgetTree(win)

    def uninstall(self) -> None:
        global _BTN_THEME
        if self._origTaskCardIconProvider is not None:
            _tc.QFileIconProvider, self._origTaskCardIconProvider = self._origTaskCardIconProvider, None
        for cache in (_PIXMAP_CACHE, _FLUENT_CACHE, _BTN_CACHE, _EXISTS_CACHE, _CARD_SPEC_CACHE):
            cache.clear()
        _BTN_THEME = None
        app = QApplication.instance()
        app.removeEventFilter(self)
        app.aboutToQuit.disconnect(self._hub.shutdown)
        self._hub.shutdown()
        for handle, slot in list(self._boundWindows.values()):
            if isValid(handle):
                handle.screenChanged.disconnect(slot)
        self._boundWindows.clear()
        for _, store, _ in self._specs:
            for ctrl in list(store.values()):
                if isValid(ctrl):
                    ctrl.restore()
            store.clear()

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        et = ev.type()
        if et == QEvent.Type.Show and isinstance(obj, QWidget):
            if obj.isWindow() or isinstance(obj, (ScrollArea, QListWidget, PopUpAniStackedWidget)):
                self._attachWidgetTree(obj)
        elif et == QEvent.Type.MouseButtonPress and isinstance(obj, QWidget):
            for trans in list(self._transitions.values()):
                if trans._active and (obj is trans._view or trans._view.isAncestorOf(obj)):
                    trans.finish()
            for layer in list(self._layers.values()):
                if obj is layer._bar or layer._bar.isAncestorOf(obj):
                    continue
                if layer._active and not layer._dragging:
                    layer.stop()
                if not layer._isTaskPage and (obj is layer._area or layer._area.isAncestorOf(obj)):
                    layer._clearCache()
        return False

    def _attach(self, store: dict[int, Any], widget: QWidget, cls: type) -> None:
        wid = id(widget)
        if wid in store or (cls is _VsyncListScroll and not hasattr(widget, "scrollDelegate")):
            return
        store[wid] = cls(widget, self._hub)
        widget.destroyed.connect(lambda *_, s=store, k=wid: s.pop(k, None))

    def _attachWidgetTree(self, widget: QWidget) -> None:
        if widget.isWindow():
            self._bindScreenSync(widget)
        for wtype, store, cls in self._specs:
            if isinstance(widget, wtype):
                self._attach(store, widget, cls)
            for child in widget.findChildren(wtype):
                self._attach(store, child, cls)

    def _bindScreenSync(self, window: QWidget) -> None:
        handle = window.windowHandle()
        if handle is None or (hid := id(handle)) in self._boundWindows:
            return

        def _onScreen(screen: Any) -> None:
            if screen is None:
                return
            hz = screen.refreshRate()
            if sys.platform == "win32":
                from app.platform.windows import setAnimationFrameRate
                setAnimationFrameRate(hz)
            self._hub.setRefreshRate(hz)

        self._boundWindows[hid] = (handle, _onScreen)
        _onScreen(handle.screen())
        handle.screenChanged.connect(_onScreen)
        handle.destroyed.connect(lambda *_, h=hid: self._boundWindows.pop(h, None))


class VsyncScrollPack(FeaturePack):
    packId = "vsync_scroll_pack"

    def __init__(self, services: PackServices | None = None) -> None:
        super().__init__(services)
        self._hook: _ScrollHook | None = None

    def _install(self) -> None:
        if self._hook is None:
            self._hook = _ScrollHook()
            self._hook.install()

    def _uninstall(self) -> None:
        if self._hook is not None:
            self._hook.uninstall()
            self._hook.deleteLater()
            self._hook = None

    async def activate(self) -> None:
        self._services.coroutineRunner.post(self._install)

    async def deactivate(self) -> None:
        if self._hook is not None:
            self._hook._hub.shutdown()
        self._services.coroutineRunner.post(self._uninstall)
