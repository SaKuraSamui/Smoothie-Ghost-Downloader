"""Zero-drift full-window flattening scroll engine: subpixel (fx,fy) phase lock, multi-OS VSync & direct TaskCard tiles."""
from __future__ import annotations

import math, sys, threading, time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from typing import Any

from PySide6.QtCore import (
    QAbstractAnimation, QCoreApplication, QEasingCurve, QEvent, QFileInfo,
    QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer,
)
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QIcon, QImage,
    QPainter, QPen, QPixmap, QRegion, QWindow,
)
from PySide6.QtWidgets import (
    QApplication, QFileIconProvider, QListWidget, QScrollArea, QSizePolicy, QStackedWidget, QStyle, QWidget,
)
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

_IS_WIN32, _IS_DARWIN, _IS_LINUX = sys.platform == "win32", sys.platform == "darwin", sys.platform.startswith("linux")
if not _IS_WIN32 and not _IS_DARWIN:
    from PySide6.QtCore import QMimeDatabase
    from PySide6.QtGui import QGuiApplication, QInputDevice

TaskCard = _tc.TaskCard
_VSYNC_EVENT = QEvent.Type(QEvent.registerEventType())
_EVT_SHOW, _EVT_HIDE, _EVT_RESIZE, _EVT_WHEEL = QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.Resize, QEvent.Type.Wheel
_EVT_MOUSE_PRESS, _EVT_UPDATE_REQ, _EVT_EXPOSE, _EVT_LAYOUT_REQ = (
    QEvent.Type.MouseButtonPress, QEvent.Type.UpdateRequest, QEvent.Type.Expose, QEvent.Type.LayoutRequest,
)
_DPR_CHANGE_EVENT = getattr(QEvent.Type, "DevicePixelRatioChange", None)
_RESIZE_OR_DPR = (_EVT_RESIZE, _DPR_CHANGE_EVENT) if _DPR_CHANGE_EVENT is not None else (_EVT_RESIZE,)
_TRANS_STOP_EVTS, _LIST_STOP_EVTS = (*_RESIZE_OR_DPR, _EVT_HIDE), (_EVT_HIDE, _EVT_MOUSE_PRESS)
_POPUP_WIN_TYPES = (Qt.WindowType.ToolTip, Qt.WindowType.Popup)
_ATTACH_WIDGET_TYPES = (ScrollArea, QListWidget, PopUpAniStackedWidget)
_USE_SYNC_REPAINT = _IS_WIN32
_DWM_FLUSH = None
if sys.platform == "win32":
    import ctypes
    try:
        _DWM_FLUSH = ctypes.WinDLL("dwmapi").DwmFlush
        _DWM_FLUSH.restype = ctypes.c_long
    except OSError:
        _DWM_FLUSH = None

_PER_FILE_EXTS = (
    frozenset(("exe", "lnk", "ico")) if _IS_WIN32 else
    frozenset(("app", "icns", "webloc", "pkg")) if _IS_DARWIN else
    frozenset(("desktop", "appimage")) if _IS_LINUX else frozenset()
)
_PIXMAP_CACHE: dict[tuple[Any, float], QPixmap] = {}
_FLUENT_CACHE: dict[tuple[str, bool, float], QPixmap] = {}
_BTN_CACHE: dict[tuple[type, str, bool, bool, str, float], QPixmap] = {}
_EXISTS_CACHE: dict[str, tuple[float, bool]] = {}
_CARD_SPEC_CACHE: dict[type, tuple[tuple[Any, ...], tuple[Any, ...]]] = {}
_SHARED_PROVIDER: QFileIconProvider | None = None
_PIXMAP_THEME: bool | None = None
_BTN_THEME: tuple[bool, str] | None = None
if not _IS_WIN32 and not _IS_DARWIN:
    _SHARED_MIME_DB: Any = None
    _LINUX_MIME_KEY_CACHE: dict[str, str] = {}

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


def _bgEffect() -> str:
    item = getattr(cfg, "backgroundEffect", None)
    return item.value if item is not None else "None"


if _IS_WIN32:
    def _canUseOpaque(widget: QWidget, bg: QColor | None) -> bool:
        return bg is not None
else:
    def _canUseOpaque(widget: QWidget, bg: QColor | None) -> bool:
        return bg is not None and bg.alpha() == 255 and not widget.window().testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)


def _pixmapHasAlpha(pm: QPixmap) -> bool:
    if pm.isNull():
        return False
    img = pm.toImage()
    w, h = img.width(), img.height()
    return any(img.pixelColor(x, y).alpha() > 8 for y in range(0, h, max(1, h // 12)) for x in range(0, w, max(1, w // 12)))


def _pathIconKey(path: str, isDir: bool) -> str:
    base = path[max(path.rfind("\\"), path.rfind("/")) + 1:]
    dot = base.rfind(".")
    ext = base[dot + 1:].lower() if dot > 0 else ""
    if _IS_DARWIN and ext == "app":
        return path.replace("\\", "/")
    if isDir:
        return "dir"
    if ext in _PER_FILE_EXTS:
        return path.replace("\\", "/")
    if _IS_LINUX and ext:
        prev = base.rfind(".", 0, dot)
        extKey = base[prev + 1:].lower() if (prev > 0 and dot - prev <= 5) else ext
        if (mkey := _LINUX_MIME_KEY_CACHE.get(extKey)) is None:
            mname = _mimeDb().mimeTypeForFile(f"f.{extKey}", QMimeDatabase.MatchMode.MatchExtension).name()
            mkey = _cachePut(_LINUX_MIME_KEY_CACHE, extKey, mname if (mname and mname != "application/octet-stream") else ext, 512)
        return mkey
    return ext


if _IS_WIN32:
    def _resolveOsIcon(path: str, isDir: bool, dpr: float, prov: QFileIconProvider, fi: QFileInfo, ext: str) -> QPixmap | None:
        candidates: list[Any] = [QFileIconProvider.IconType.Folder if (isDir and not fi.isDir()) else fi]
        if not isDir and ext:
            candidates.append(QFileInfo(f"__gd_ext__.{ext}"))  # forces Win32 SHGFI_USEFILEATTRIBUTES registry icon
        candidates.append(QFileIconProvider.IconType.Folder if isDir else QFileIconProvider.IconType.File)
        return next((pm for src in candidates if _pixmapHasAlpha(pm := prov.icon(src).pixmap(_ICON_SIZE, dpr))), None)
elif _IS_DARWIN:
    def _resolveOsIcon(path: str, isDir: bool, dpr: float, prov: QFileIconProvider, fi: QFileInfo, ext: str) -> QPixmap | None:
        isBundle = ext == "app"
        if fi.exists() and _pixmapHasAlpha(pm := prov.icon(fi).pixmap(_ICON_SIZE, dpr)):
            return pm
        if not isDir and ext and (macPm := _macExtIconPixmap(ext, dpr)) is not None and _pixmapHasAlpha(macPm):
            return macPm
        pm = prov.icon(QFileIconProvider.IconType.Folder if (isDir and not isBundle) else QFileIconProvider.IconType.File).pixmap(_ICON_SIZE, dpr)
        return pm if _pixmapHasAlpha(pm) else None
else:
    def _mimeDb() -> QMimeDatabase:
        global _SHARED_MIME_DB
        if _SHARED_MIME_DB is None:
            _SHARED_MIME_DB = QMimeDatabase()
        return _SHARED_MIME_DB

    def _resolveOsIcon(path: str, isDir: bool, dpr: float, prov: QFileIconProvider, fi: QFileInfo, ext: str) -> QPixmap | None:
        if isDir:
            icons = (QIcon.fromTheme("folder"), prov.icon(QFileIconProvider.IconType.Folder))
        else:
            mime = _mimeDb().mimeTypeForFile(path, QMimeDatabase.MatchMode.MatchExtension)
            names = [n for n in (mime.iconName(), mime.genericIconName(), "text-x-generic") if n]
            icons = (
                *((prov.icon(fi),) if fi.exists() and ext in _PER_FILE_EXTS else ()),
                *(QIcon.fromTheme(n) for n in names),
                prov.icon(fi if fi.exists() else QFileIconProvider.IconType.File),
            )
        return next((pm for ic in icons if not ic.isNull() and _pixmapHasAlpha(pm := ic.pixmap(_ICON_SIZE, dpr))), None)


def _cachedTaskIconPixmap(
    path: str, isDir: bool, dpr: float, info: QFileInfo | None = None, dark: bool | None = None
) -> QPixmap:
    global _PIXMAP_THEME
    curDark = isDarkTheme() if dark is None else dark
    if curDark != _PIXMAP_THEME:
        _PIXMAP_CACHE.clear()
        _PIXMAP_THEME = curDark
    key = (_pathIconKey(path, isDir), dpr)
    if (pm := _PIXMAP_CACHE.get(key)) is not None:
        return pm
    prov, fi = _provider(), info if info is not None else QFileInfo(path)
    pm = _resolveOsIcon(path, isDir, dpr, prov, fi, fi.suffix().lower())
    if pm is None:
        pm = (FluentIcon.FOLDER if isDir else FluentIcon.DOCUMENT).icon(
            Theme.DARK if curDark else Theme.LIGHT
        ).pixmap(_ICON_SIZE, dpr)
    return _cachePut(_PIXMAP_CACHE, key, pm, 256)


class _CachedIconProvider(QFileIconProvider):
    """Caches validated 48x48 icons in _PIXMAP_CACHE via Qt COW QIcon(pm), never caching blank icons."""

    def icon(self, arg: Any) -> QIcon:  # type: ignore[override]
        if isinstance(arg, QFileInfo):
            app = QApplication.instance()
            win = app.activeWindow() if app is not None else None
            dpr = float(win.devicePixelRatioF()) if win is not None else (float(app.devicePixelRatio()) if app is not None else 1.0)
            return QIcon(_cachedTaskIconPixmap(arg.filePath(), arg.isDir(), dpr, info=arg))
        return _provider().icon(arg)


def _qRound(x: float) -> int:
    """Matches Qt C++ qRound() (round-half-away-from-zero) instead of Python banker's round()."""
    return int(math.floor(x + 0.5)) if x >= 0.0 else int(math.ceil(x - 0.5))


def _dpiStep(dpr: float) -> int:
    return next((n for n in (1, 2, 3, 4, 5) if abs(n * dpr - round(n * dpr)) < 1e-4), 1)


def _alignPhysicalScroll(val: float, mx: int, dpr: float) -> int:
    y = max(0, min(_qRound(val), mx))
    if 0 < y < mx and (step := _dpiStep(dpr)) > 1:
        y = min(_qRound(y / step) * step, mx)
    return y


def _snapFrac(v: float) -> float:
    f = v % 1.0
    return 0.0 if (f < 1e-4 or f > 1.0 - 1e-4) else f


def _widgetPhase(widget: QWidget, dpr: float) -> tuple[float, float]:
    pos = widget.mapTo(widget.window(), QPoint(0, 0))
    return (_snapFrac(pos.x() * dpr), _snapFrac(pos.y() * dpr))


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


def _resolveLayoutSpacing(
    layout: Any,
    widget: QWidget,
    ct1: QSizePolicy.ControlType,
    ct2: QSizePolicy.ControlType,
    orientation: Qt.Orientation,
    fallback: int,
) -> int:
    """Resolves effective QBoxLayout spacing when layout.spacing() == -1 (e.g. macOS QMacStyle)."""
    if layout is not None and (s := layout.spacing()) >= 0:
        return s
    if (style := widget.style()) is not None:
        if (s := style.layoutSpacing(ct1, ct2, orientation, None, widget)) >= 0:
            return s
        pm = (
            QStyle.PixelMetric.PM_LayoutHorizontalSpacing
            if orientation == Qt.Orientation.Horizontal
            else QStyle.PixelMetric.PM_LayoutVerticalSpacing
        )
        if (s := style.pixelMetric(pm, None, widget)) >= 0:
            return s
    return fallback


def _measureSpacing(
    layout: Any, widget: QWidget, items: list[QWidget], ct: QSizePolicy.ControlType, fallback: int
) -> int:
    if (s := layout.spacing()) >= 0:
        return s
    if len(items) >= 2:
        return max(0, items[1].x() - (items[0].x() + items[0].width()))
    return _resolveLayoutSpacing(layout, widget, ct, ct, Qt.Orientation.Horizontal, fallback)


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
    win = widget.window()
    return (
        widget.width() >= 44 and widget.height() >= 44, dpr, phase, dark, effect,
        bool(widget.property("md3Surface")),
        win.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground), win.styleSheet(),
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
    QCoreApplication.sendPostedEvents(root, _EVT_LAYOUT_REQ)
    for child in root.findChildren(QWidget):
        if not child.isHidden() and child.layout() is not None:
            child.layout().activate()
    for sa in root.findChildren(QScrollArea):
        _syncScrollWidth(sa)
    if hasattr(root, "_refreshViewport"):
        root._refreshViewport()


if _IS_LINUX:
    def _isTouchpadEvent(ev: Any) -> bool:
        if ev.phase() != Qt.ScrollPhase.NoScrollPhase or not ev.pixelDelta().isNull():
            return True
        dev = ev.device() if hasattr(ev, "device") else None
        return dev is not None and dev.type() == QInputDevice.DeviceType.TouchPad
else:
    def _isTouchpadEvent(ev: Any) -> bool:
        return ev.phase() != Qt.ScrollPhase.NoScrollPhase or not ev.pixelDelta().isNull()


def _classifyWheel(ev: Any) -> tuple[str, int]:
    """Classifies QWheelEvent into ('direct' | 'spring' | 'ignore', dy)."""
    if _isTouchpadEvent(ev):
        phase = ev.phase()
        if phase == Qt.ScrollPhase.ScrollEnd:
            return "direct", 0
        if (pdy := ev.pixelDelta().y()) != 0:
            return "direct", pdy
        if (ady := ev.angleDelta().y()) != 0:
            return "direct", _qRound(ady * 0.5)
        if phase == Qt.ScrollPhase.ScrollBegin:
            return "direct", 0
        return "ignore", 0
    ady = ev.angleDelta().y()
    return ("spring", ady) if ady != 0 else ("ignore", 0)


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


def _clampHz(hz: float, lo: float = 24.0) -> float:
    return min(360.0, max(lo, float(hz))) if hz and hz > 1.0 else 60.0


def _resolveWindow(window: QWidget | QWindow | None) -> tuple[QWidget | None, QWindow | None]:
    if window is None:
        return None, None
    if isinstance(window, QWindow):
        return None, window
    tlw = window.window()
    return tlw, tlw.windowHandle() if tlw is not None else None


_MAC_OBJC: Any = None
_MAC_OBJC_PROBED = False
_MAC_DISPATCH: dict[int, Callable[[int], None]] = {}
_MAC_NOTIFY_CB: list[Callable[[], None]] = []
_MAC_NOTIFY_LOCK = threading.Lock()


class _VsyncDriverBase(QObject):
    """Shared per-window refresh-rate, frame-budget, callback-registry & QWindow lifecycle base."""

    _MIN_HZ = 24.0

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._windowHz: dict[int, float] = {}
        self._cbs: dict[int, set[Callable[[float], None]]] = {}
        self._cbWin: dict[Callable[[float], None], int] = {}
        self._tlws: dict[int, QWidget] = {}
        self._watchedHandles: dict[int, tuple[QWindow, Callable[..., None]]] = {}
        self._hz = 60.0
        if (screen := QApplication.primaryScreen()) is not None and (hz := screen.refreshRate()) and hz > 1.0:
            self._hz = _clampHz(hz, self._MIN_HZ)

    def frameBudgetMsForId(self, hid: int) -> float:
        return 1000.0 / (self._windowHz.get(hid, self._hz) if hid else self._hz)

    def frameBudgetMsFor(self, window: QWidget | QWindow | None = None) -> float:
        _, handle = _resolveWindow(window)
        return self.frameBudgetMsForId(id(handle) if handle is not None else 0)

    def setWindowRefreshRate(self, handle: QWindow | None, hz: float) -> None:
        if hz and hz > 1.0:
            clamped = _clampHz(hz, self._MIN_HZ)
            if handle is not None:
                self._windowHz[id(handle)] = clamped
            else:
                self._hz = clamped

    def removeWindow(self, handle: QWindow | int) -> None:
        self._windowHz.pop(handle if isinstance(handle, int) else id(handle), None)

    def requestStop(self) -> None: pass

    def _bindCb(self, cb: Callable[[float], None], wk: int) -> int | None:
        emptied: int | None = None
        if (old := self._cbWin.get(cb)) is not None and old != wk and (s := self._cbs.get(old)) is not None:
            s.discard(cb)
            if not s:
                self._cbs.pop(old, None)
                emptied = old
        self._cbWin[cb] = wk
        self._cbs.setdefault(wk, set()).add(cb)
        return emptied

    def _unbindCb(self, cb: Callable[[float], None]) -> int | None:
        if (wk := self._cbWin.pop(cb, None)) is not None and (s := self._cbs.get(wk)) is not None:
            s.discard(cb)
            if not s:
                self._cbs.pop(wk, None)
                return wk
        return None

    def _dropWindowCbs(self, hid: int) -> None:
        for cb in self._cbs.pop(hid, ()):
            self._cbWin.pop(cb, None)
        self._tlws.pop(hid, None)
        self._windowHz.pop(hid, None)

    def _flushWindowUpdate(self, hid: int) -> None:
        if (tlw := self._tlws.get(hid)) is not None and isValid(tlw):
            QCoreApplication.sendPostedEvents(tlw, _EVT_UPDATE_REQ)

    def _watchWindow(self, hid: int, handle: QWindow) -> None:
        if hid in self._watchedHandles:
            return
        def _onDestroyed(*_args: Any, _h: int = hid) -> None:
            self._watchedHandles.pop(_h, None)
            self.removeWindow(_h)
        self._watchedHandles[hid] = (handle, _onDestroyed)
        handle.destroyed.connect(_onDestroyed)

    def _unwatchWindow(self, hid: int) -> None:
        if (entry := self._watchedHandles.pop(hid, None)) is not None and isValid(entry[0]):
            with suppress(RuntimeError):
                entry[0].destroyed.disconnect(entry[1])

    def _allWindowIds(self) -> set[int]:
        return {*self._cbs, *self._tlws, *self._watchedHandles, *self._windowHz}


def _loadWin32Backend() -> type[_VsyncDriverBase]:
    if (cls := globals().get("_Win32DwmDriver")) is not None:
        return cls

    class _Win32DwmDriver(_VsyncDriverBase):
        """Win32 DwmFlush VSync pacer with 1.5 ms hybrid-GPU/VRR busy-spin guard & per-window refresh tracking."""

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._lock = threading.Lock()
            self._callbacks: dict[Callable[[float], None], int] = {}
            self._cachedActiveHz = self._hz
            self._wake, self._stop, self._pending = threading.Event(), threading.Event(), False
            self._thread = threading.Thread(target=self._loop, name="gd-vsync-flatten", daemon=True)
            self._thread.start()

        def _recomputeActiveHz(self) -> None:
            self._cachedActiveHz = max((self._windowHz.get(h, self._hz) for h in self._callbacks.values()), default=self._hz)

        def setWindowRefreshRate(self, handle: QWindow | None, hz: float) -> None:
            with self._lock:
                super().setWindowRefreshRate(handle, hz)
                self._recomputeActiveHz()

        def removeWindow(self, handle: QWindow | int) -> None:
            with self._lock:
                super().removeWindow(handle)
                self._recomputeActiveHz()

        def register(self, cb: Callable[[float], None], window: QWidget | QWindow | None = None) -> None:
            _, handle = _resolveWindow(window)
            with self._lock:
                self._callbacks[cb] = id(handle) if handle is not None else 0
                self._recomputeActiveHz()
                self._wake.set()

        def unregister(self, cb: Callable[[float], None]) -> None:
            with self._lock:
                self._callbacks.pop(cb, None)
                self._recomputeActiveHz()
                if not self._callbacks:
                    self._wake.clear()

        def requestStop(self) -> None:
            self._stop.set()
            self._wake.set()

        def shutdown(self) -> None:
            self._stop.set()
            with self._lock:
                self._callbacks.clear()
                self._cachedActiveHz = self._hz
            self._wake.set()
            if self._thread.is_alive():
                self._thread.join(timeout=0.1)

        def _loop(self) -> None:
            while not self._stop.is_set():
                self._wake.wait()
                if self._stop.is_set():
                    return
                interval, t0 = 1.0 / self._cachedActiveHz, time.perf_counter()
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

    globals()["_Win32DwmDriver"] = _Win32DwmDriver
    return _Win32DwmDriver


def _loadXcbBackend() -> type[_VsyncDriverBase]:
    if (cls := globals().get("_XcbDeadlineDriver")) is not None:
        return cls

    class _XcbTickEvent(QEvent):
        def __init__(self, wk: int) -> None:
            super().__init__(_VSYNC_EVENT)
            self.wk = wk

    class _XcbDeadlineDriver(_VsyncDriverBase):
        """Linux X11 / generic fallback: per-window drift-free monotonic deadline pacer (next_t += 1/hz)."""

        _MIN_HZ = 30.0

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._cond, self._pending, self._stop, self._gen = threading.Condition(), set(), False, 0
            self._thread = threading.Thread(target=self._loop, name="gd-vsync-xcb", daemon=True)
            self._thread.start()

        def _signalLocked(self) -> None:
            self._gen += 1
            self._cond.notify_all()

        def setWindowRefreshRate(self, handle: QWindow | None, hz: float) -> None:
            with self._cond:
                super().setWindowRefreshRate(handle, hz)
                self._signalLocked()

        def removeWindow(self, handle: QWindow | int) -> None:
            hid = handle if isinstance(handle, int) else id(handle)
            with self._cond:
                self._dropWindowCbs(hid)
                self._pending.discard(hid)
                self._signalLocked()

        def register(self, cb: Callable[[float], None], window: QWidget | QWindow | None = None) -> None:
            _, handle = _resolveWindow(window)
            with self._cond:
                if (emptied := self._bindCb(cb, id(handle) if handle is not None else 0)) is not None:
                    self._pending.discard(emptied)
                self._signalLocked()

        def unregister(self, cb: Callable[[float], None]) -> None:
            with self._cond:
                if (emptied := self._unbindCb(cb)) is not None:
                    self._pending.discard(emptied)

        def requestStop(self) -> None:
            with self._cond:
                self._stop = True
                self._signalLocked()

        def shutdown(self) -> None:
            with self._cond:
                self._stop = True
                self._cbs.clear()
                self._cbWin.clear()
                self._pending.clear()
                self._signalLocked()
            if self._thread.is_alive():
                self._thread.join(timeout=0.1)

        def _loop(self) -> None:
            nextDue: dict[int, float] = {}
            while True:
                with self._cond:
                    while not self._stop and not self._cbs:
                        nextDue.clear()
                        self._cond.wait()
                    if self._stop:
                        return
                    rates = {wk: self._windowHz.get(wk, self._hz) for wk, cbs in self._cbs.items() if cbs}
                    gen = self._gen
                if not rates:
                    continue
                now = time.perf_counter()
                for wk in list(nextDue):
                    if wk not in rates:
                        nextDue.pop(wk, None)
                for wk, hz in rates.items():
                    nextDue.setdefault(wk, now + 1.0 / hz)
                if (rem := min(nextDue.values()) - now) > 0.0002:
                    with self._cond:
                        if not self._stop and self._gen == gen:
                            self._cond.wait(timeout=rem)
                        if self._stop:
                            return
                    now = time.perf_counter()
                for wk, hz in rates.items():
                    if (due := nextDue.get(wk)) is not None and due <= now + 0.0003:
                        interval = 1.0 / hz
                        nxt = due + interval
                        nextDue[wk] = nxt if nxt > now else (now + interval)
                        with self._cond:
                            if self._stop:
                                return
                            if not self._cbs.get(wk) or wk in self._pending:
                                continue
                            self._pending.add(wk)
                        QCoreApplication.postEvent(self, _XcbTickEvent(wk))

        def event(self, ev: QEvent) -> bool:
            if ev.type() == _VSYNC_EVENT and isinstance(ev, _XcbTickEvent):
                with self._cond:
                    self._pending.discard(ev.wk)
                    cbs = list(self._cbs.get(ev.wk, ()))
                now = time.perf_counter()
                for cb in cbs:
                    cb(now)
                return True
            return super().event(ev)

    globals().update(_XcbTickEvent=_XcbTickEvent, _XcbDeadlineDriver=_XcbDeadlineDriver)
    return _XcbDeadlineDriver


def _loadUpdateRequestBackend() -> type[_VsyncDriverBase]:
    if (cls := globals().get("_UpdateRequestDriver")) is not None:
        return cls

    class _UpdateRequestDriver(_VsyncDriverBase):
        """Compositor-driven QWindow.requestUpdate() pacer (Linux Wayland & macOS <14 fallback)."""

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._handles: dict[int, QWindow] = {}
            self._pendingUpdate: set[int] = set()
            self._deferred: set[int] = set()
            self._lastTick: dict[int, float] = {}
            self._closed = False

        def _arm(self, hid: int, handle: QWindow) -> None:
            if not self._closed and hid not in self._pendingUpdate and isValid(handle):
                self._pendingUpdate.add(hid)
                handle.requestUpdate()

        def _deferArm(self, hid: int, handle: QWindow) -> None:
            if self._closed or hid in self._deferred:
                return
            self._deferred.add(hid)
            ms = max(4, round(1000.0 / self._windowHz.get(hid, self._hz)))
            QTimer.singleShot(ms, lambda h=hid, w=handle: self._onDeferredArm(h, w))

        def _onDeferredArm(self, hid: int, handle: QWindow) -> None:
            if not isValid(self) or self._closed:
                return
            self._deferred.discard(hid)
            if self._cbs.get(hid) and hid not in self._pendingUpdate and isValid(handle):
                self._arm(hid, handle)

        def register(self, cb: Callable[[float], None], window: QWidget | QWindow | None = None) -> None:
            tlw, handle = _resolveWindow(window)
            if handle is None or self._closed:
                return
            hid = id(handle)
            if hid not in self._handles:
                self._handles[hid] = handle
                handle.installEventFilter(self)
                self._watchWindow(hid, handle)
            if tlw is not None:
                self._tlws[hid] = tlw
            if (emptied := self._bindCb(cb, hid)) is not None:
                self._lastTick.pop(emptied, None)
            if hid not in self._pendingUpdate and hid not in self._deferred:
                self._arm(hid, handle)

        def unregister(self, cb: Callable[[float], None]) -> None:
            if (emptied := self._unbindCb(cb)) is not None:
                self._lastTick.pop(emptied, None)

        def removeWindow(self, handle: QWindow | int) -> None:
            hid = handle if isinstance(handle, int) else id(handle)
            self._unwatchWindow(hid)
            if (h := self._handles.pop(hid, None)) is not None and isValid(h):
                h.removeEventFilter(self)
            self._dropWindowCbs(hid)
            self._pendingUpdate.discard(hid)
            self._deferred.discard(hid)
            self._lastTick.pop(hid, None)

        def shutdown(self) -> None:
            self._closed = True
            for hid in {*self._handles, *self._allWindowIds()}:
                self.removeWindow(hid)

        def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
            if not self._pendingUpdate and not self._cbs:
                return False
            et = ev.type()
            if et == _EVT_UPDATE_REQ:
                hid = id(obj)
                if hid not in self._pendingUpdate:
                    return False
                self._pendingUpdate.discard(hid)
                now, prev = time.perf_counter(), self._lastTick.get(hid, 0.0)
                self._lastTick[hid] = now
                for cb in list(self._cbs.get(hid, ())):
                    cb(now)
                self._flushWindowUpdate(hid)
                if self._cbs.get(hid) and isValid(obj):
                    (self._deferArm if (prev > 0.0 and (now - prev) < 0.001) else self._arm)(hid, obj)  # type: ignore[arg-type]
                return False
            if et == _EVT_EXPOSE:
                hid = id(obj)
                if self._cbs.get(hid) and hid not in self._pendingUpdate and isValid(obj) and obj.isExposed():
                    self._arm(hid, obj)  # type: ignore[arg-type]
            return False

    globals()["_UpdateRequestDriver"] = _UpdateRequestDriver
    return _UpdateRequestDriver


def _loadMacBackend() -> type[_VsyncDriverBase]:
    if (cls := globals().get("_MacDisplayLinkDriver")) is not None:
        return cls
    import ctypes

    _MAC_NOTIFY_EVENT = QEvent.Type(QEvent.registerEventType())

    class _CAFrameRateRange(ctypes.Structure):
        _fields_ = [("minimum", ctypes.c_float), ("maximum", ctypes.c_float), ("preferred", ctypes.c_float)]

    class _CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class _CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class _CGRect(ctypes.Structure):
        _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

    def _macSelectFrameRateRange(
        isBuiltin: bool, maxFps: float, isVrr: bool, lowPower: bool
    ) -> tuple[float, float, float]:
        if lowPower:
            hi = min(60.0, max(30.0, maxFps))
            return (30.0, hi, hi)
        if isBuiltin and maxFps >= 120.0 and isVrr:
            return (80.0, 120.0, 120.0)
        if not isBuiltin and isVrr:
            return (min(60.0, maxFps), maxFps, maxFps)
        fps = _clampHz(maxFps)
        return (fps, fps, fps)

    class _MacObjC:
        """Lazy ARM64/x86_64 ABI-safe ctypes ObjC bridge for macOS 14+ CADisplayLink & UTType PNG icons."""

        def __init__(self) -> None:
            c_vp, c_b, c_d = ctypes.c_void_p, ctypes.c_bool, ctypes.c_double
            c_l, c_ul, c_u32 = ctypes.c_long, ctypes.c_ulong, ctypes.c_uint32
            self._objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            self._foundation = ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
            self._appkit = ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
            self._cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            try:
                self._ut = ctypes.CDLL("/System/Library/Frameworks/UniformTypeIdentifiers.framework/UniformTypeIdentifiers")
            except OSError:
                self._ut = None

            self._objc.objc_getClass.argtypes, self._objc.objc_getClass.restype = [ctypes.c_char_p], c_vp
            self._objc.sel_registerName.argtypes, self._objc.sel_registerName.restype = [ctypes.c_char_p], c_vp
            self._objc.objc_allocateClassPair.argtypes, self._objc.objc_allocateClassPair.restype = [c_vp, ctypes.c_char_p, ctypes.c_size_t], c_vp
            self._objc.class_addMethod.argtypes, self._objc.class_addMethod.restype = [c_vp, c_vp, c_vp, ctypes.c_char_p], c_b
            self._objc.class_replaceMethod.argtypes, self._objc.class_replaceMethod.restype = [c_vp, c_vp, c_vp, ctypes.c_char_p], c_vp
            self._objc.objc_registerClassPair.argtypes, self._objc.objc_registerClassPair.restype = [c_vp], None

            self._cg.CGDisplayIsBuiltin.argtypes, self._cg.CGDisplayIsBuiltin.restype = [c_u32], c_u32
            self._cg.CGDisplayCopyDisplayMode.argtypes, self._cg.CGDisplayCopyDisplayMode.restype = [c_u32], c_vp
            self._cg.CGDisplayModeGetRefreshRate.argtypes, self._cg.CGDisplayModeGetRefreshRate.restype = [c_vp], c_d
            self._cg.CGDisplayModeRelease.argtypes, self._cg.CGDisplayModeRelease.restype = [c_vp], None

            addr = ctypes.cast(self._objc.objc_msgSend, c_vp).value
            self.msg_id = ctypes.CFUNCTYPE(c_vp, c_vp, c_vp)(addr)
            self.msg_id_id = ctypes.CFUNCTYPE(c_vp, c_vp, c_vp, c_vp)(addr)
            self.msg_id_id_id = ctypes.CFUNCTYPE(c_vp, c_vp, c_vp, c_vp, c_vp)(addr)
            self.msg_id_cstr = ctypes.CFUNCTYPE(c_vp, c_vp, c_vp, ctypes.c_char_p)(addr)
            self.msg_id_ul_id = ctypes.CFUNCTYPE(c_vp, c_vp, c_vp, c_ul, c_vp)(addr)
            self.msg_id_rect_id_id = ctypes.CFUNCTYPE(c_vp, c_vp, c_vp, ctypes.POINTER(_CGRect), c_vp, c_vp)(addr)
            self.msg_bool = ctypes.CFUNCTYPE(c_b, c_vp, c_vp)(addr)
            self.msg_bool_sel = ctypes.CFUNCTYPE(c_b, c_vp, c_vp, c_vp)(addr)
            self.msg_void = ctypes.CFUNCTYPE(None, c_vp, c_vp)(addr)
            self.msg_void_bool = ctypes.CFUNCTYPE(None, c_vp, c_vp, c_b)(addr)
            self.msg_void_id = ctypes.CFUNCTYPE(None, c_vp, c_vp, c_vp)(addr)
            self.msg_void_id_id = ctypes.CFUNCTYPE(None, c_vp, c_vp, c_vp, c_vp)(addr)
            self.msg_void_obs = ctypes.CFUNCTYPE(None, c_vp, c_vp, c_vp, c_vp, c_vp, c_vp)(addr)
            self.msg_void_range = ctypes.CFUNCTYPE(None, c_vp, c_vp, _CAFrameRateRange)(addr)
            self.msg_dbl = ctypes.CFUNCTYPE(c_d, c_vp, c_vp)(addr)
            self.msg_long = ctypes.CFUNCTYPE(c_l, c_vp, c_vp)(addr)
            self.msg_ulong = ctypes.CFUNCTYPE(c_ul, c_vp, c_vp)(addr)
            self.msg_u32 = ctypes.CFUNCTYPE(c_u32, c_vp, c_vp)(addr)

            self._sels: dict[bytes, int] = {}
            self.commonModes = c_vp.in_dll(self._foundation, "NSRunLoopCommonModes").value
            self.powerNotif = c_vp.in_dll(self._foundation, "NSProcessInfoPowerStateDidChangeNotification").value
            self.screenNotif = c_vp.in_dll(self._appkit, "NSApplicationDidChangeScreenParametersNotification").value
            self._targetCls = self._registerTargetClass()
            self.target = self.msg_id(self.msg_id(self._targetCls, self.sel(b"alloc")), self.sel(b"init"))
            pool = self.msg_id(self.msg_id(self.cls(b"NSAutoreleasePool"), self.sel(b"alloc")), self.sel(b"init"))
            try:
                self._screenNumKey = self.msg_id(self.nsstr("NSScreenNumber"), self.sel(b"retain"))
            finally:
                if pool:
                    self.msg_void(pool, self.sel(b"drain"))

        def cls(self, name: bytes) -> int:
            return self._objc.objc_getClass(name) or 0

        def sel(self, name: bytes) -> int:
            if (s := self._sels.get(name)) is None:
                s = self._objc.sel_registerName(name)
                self._sels[name] = s
            return s

        def nsstr(self, text: str) -> int:
            return self.msg_id_cstr(self.cls(b"NSString"), self.sel(b"stringWithUTF8String:"), text.encode("utf-8"))

        def _registerTargetClass(self) -> int:
            impType = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

            @impType
            def _onTick(_self: int, _cmd: int, link: int) -> None:
                if (cb := _MAC_DISPATCH.get(int(link))) is not None:
                    cb(int(link))

            @impType
            def _onNotify(_self: int, _cmd: int, _note: int) -> None:
                with _MAC_NOTIFY_LOCK:
                    for cb in _MAC_NOTIFY_CB:
                        cb()

            self._imps = (_onTick, _onNotify)
            tickPtr = ctypes.cast(_onTick, ctypes.c_void_p).value
            notePtr = ctypes.cast(_onNotify, ctypes.c_void_p).value
            name = b"GDVsyncDisplayLinkTarget"
            if (targetCls := self.cls(name)):
                self._objc.class_replaceMethod(targetCls, self.sel(b"onTick:"), tickPtr, b"v@:@")
                self._objc.class_replaceMethod(targetCls, self.sel(b"onNotify:"), notePtr, b"v@:@")
                return targetCls
            targetCls = self._objc.objc_allocateClassPair(self.cls(b"NSObject"), name, 0)
            self._objc.class_addMethod(targetCls, self.sel(b"onTick:"), tickPtr, b"v@:@")
            self._objc.class_addMethod(targetCls, self.sel(b"onNotify:"), notePtr, b"v@:@")
            self._objc.objc_registerClassPair(targetCls)
            return targetCls

        def supportsWindowDisplayLink(self) -> bool:
            nsWinCls = self.cls(b"NSWindow")
            return bool(nsWinCls and self.msg_bool_sel(
                nsWinCls, self.sel(b"instancesRespondToSelector:"), self.sel(b"displayLinkWithTarget:selector:")
            ))

        def isLowPowerMode(self) -> bool:
            procInfo = self.msg_id(self.cls(b"NSProcessInfo"), self.sel(b"processInfo"))
            return bool(procInfo and self.msg_bool(procInfo, self.sel(b"isLowPowerModeEnabled")))

        def nsWindowForWidget(self, tlw: QWidget) -> int:
            nsView = int(tlw.winId())
            return int(self.msg_id(nsView, self.sel(b"window")) or 0) if nsView else 0

        def probeWindowDisplay(self, nsWin: int, fallbackHz: float) -> tuple[bool, float, bool, float]:
            """Returns (isBuiltin, maxFps, isVrr, exactHz) for nsWin's current NSScreen."""
            screen = self.msg_id(nsWin, self.sel(b"screen"))
            if not screen:
                return False, fallbackHz, False, fallbackHz
            isBuiltin, modeHz = False, 0.0
            if (desc := self.msg_id(screen, self.sel(b"deviceDescription"))) and (num := self.msg_id_id(desc, self.sel(b"objectForKey:"), self._screenNumKey)):
                did = int(self.msg_u32(num, self.sel(b"unsignedIntValue")))
                isBuiltin = bool(self._cg.CGDisplayIsBuiltin(did))
                if (mode := self._cg.CGDisplayCopyDisplayMode(did)):
                    try:
                        modeHz = float(self._cg.CGDisplayModeGetRefreshRate(mode))
                    finally:
                        self._cg.CGDisplayModeRelease(mode)
            maxFps = float(self.msg_long(screen, self.sel(b"maximumFramesPerSecond")))
            minInt = float(self.msg_dbl(screen, self.sel(b"minimumRefreshInterval")))
            maxInt = float(self.msg_dbl(screen, self.sel(b"maximumRefreshInterval")))
            isVrr = minInt > 0.0 and maxInt > minInt + 1e-4
            exactHz = modeHz if modeHz > 1.0 else (1.0 / minInt if minInt > 0.0 else (maxFps if maxFps > 1.0 else fallbackHz))
            return isBuiltin, maxFps if maxFps > 1.0 else exactHz, isVrr, _clampHz(exactHz)

        def createDisplayLink(self, nsWin: int) -> int:
            link = self.msg_id_id_id(nsWin, self.sel(b"displayLinkWithTarget:selector:"), self.target, self.sel(b"onTick:"))
            if not link:
                return 0
            self.msg_id(link, self.sel(b"retain"))
            self.msg_void_bool(link, self.sel(b"setPaused:"), True)
            runLoop = self.msg_id(self.cls(b"NSRunLoop"), self.sel(b"mainRunLoop"))
            self.msg_void_id_id(link, self.sel(b"addToRunLoop:forMode:"), runLoop, self.commonModes)
            return int(link)

        def setLinkPaused(self, link: int, paused: bool) -> None:
            self.msg_void_bool(link, self.sel(b"setPaused:"), paused)

        def setLinkRange(self, link: int, lo: float, hi: float, pref: float) -> None:
            self.msg_void_range(link, self.sel(b"setPreferredFrameRateRange:"), _CAFrameRateRange(lo, hi, pref))

        def linkDuration(self, link: int) -> float:
            ts, targetTs = float(self.msg_dbl(link, self.sel(b"timestamp"))), float(self.msg_dbl(link, self.sel(b"targetTimestamp")))
            return targetTs - ts if targetTs > ts else 0.0

        def invalidateLink(self, link: int) -> None:
            self.msg_void(link, self.sel(b"invalidate"))
            self.msg_void(link, self.sel(b"release"))

        def registerObservers(self) -> None:
            if (center := self.msg_id(self.cls(b"NSNotificationCenter"), self.sel(b"defaultCenter"))):
                for name in (self.powerNotif, self.screenNotif):
                    if name:
                        self.msg_void_obs(center, self.sel(b"addObserver:selector:name:object:"), self.target, self.sel(b"onNotify:"), name, None)

        def removeObservers(self) -> None:
            if (center := self.msg_id(self.cls(b"NSNotificationCenter"), self.sel(b"defaultCenter"))):
                self.msg_void_id(center, self.sel(b"removeObserver:"), self.target)

        def extIconPng(self, ext: str, px: int) -> bytes | None:
            utCls, wsCls, repCls = self.cls(b"UTType"), self.cls(b"NSWorkspace"), self.cls(b"NSBitmapImageRep")
            if not (utCls and wsCls and repCls):
                return None
            pool = self.msg_id(self.msg_id(self.cls(b"NSAutoreleasePool"), self.sel(b"alloc")), self.sel(b"init"))
            try:
                if not (ut := self.msg_id_id(utCls, self.sel(b"typeWithFilenameExtension:"), self.nsstr(ext))):
                    return None
                if not (nsImg := self.msg_id_id(self.msg_id(wsCls, self.sel(b"sharedWorkspace")), self.sel(b"iconForContentType:"), ut)):
                    return None
                rect = _CGRect(_CGPoint(0.0, 0.0), _CGSize(float(px), float(px)))
                if not (cgImg := self.msg_id_rect_id_id(nsImg, self.sel(b"CGImageForProposedRect:context:hints:"), ctypes.byref(rect), None, None)):
                    return None
                if not (rep := self.msg_id_id(self.msg_id(repCls, self.sel(b"alloc")), self.sel(b"initWithCGImage:"), cgImg)):
                    return None
                try:
                    emptyDict = self.msg_id(self.cls(b"NSDictionary"), self.sel(b"dictionary"))
                    if not (data := self.msg_id_ul_id(rep, self.sel(b"representationUsingType:properties:"), 4, emptyDict)):
                        return None
                    length, ptr = int(self.msg_ulong(data, self.sel(b"length"))), self.msg_id(data, self.sel(b"bytes"))
                    return ctypes.string_at(ptr, length) if (ptr and length > 0) else None
                finally:
                    self.msg_void(rep, self.sel(b"release"))
            finally:
                if pool:
                    self.msg_void(pool, self.sel(b"drain"))

    def _getMacObjC() -> _MacObjC | None:
        global _MAC_OBJC, _MAC_OBJC_PROBED
        if _MAC_OBJC_PROBED:
            return _MAC_OBJC
        _MAC_OBJC_PROBED = True
        if _IS_DARWIN:
            with suppress(OSError, AttributeError, ValueError):
                _MAC_OBJC = _MacObjC()
        return _MAC_OBJC

    def _macExtIconPixmapImpl(ext: str, dpr: float) -> QPixmap | None:
        if (objc := _getMacObjC()) is None:
            return None
        px = max(1, _qRound(48 * dpr))
        try:
            raw = objc.extIconPng(ext, px)
        except Exception:
            return None
        pm = QPixmap()
        if not raw or not pm.loadFromData(raw, "PNG") or pm.isNull():
            return None
        if pm.width() != px or pm.height() != px:
            pm = pm.scaled(px, px, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        pm.setDevicePixelRatio(dpr)
        return pm

    class _MacDisplayLinkDriver(_VsyncDriverBase):
        """macOS 14+ per-NSWindow CADisplayLink pacer with ProMotion, Low Power Mode & external display tuning."""

        @classmethod
        def isAvailable(cls) -> bool:
            objc = _getMacObjC()
            return objc is not None and objc.supportsWindowDisplayLink()

        def __init__(self, parent: QObject | None = None, *, objc: Any = None) -> None:
            super().__init__(parent)
            self._objc = objc if objc is not None else _getMacObjC()
            self._links: dict[int, int] = {}
            self._nsWins: dict[int, int] = {}
            self._budgetMs: dict[int, float] = {}
            self._lastRange: dict[int, tuple[float, float, float]] = {}
            self._closed, self._notifySlot = False, self._postNotify
            if self._objc is not None:
                with _MAC_NOTIFY_LOCK:
                    wasEmpty = not _MAC_NOTIFY_CB
                    _MAC_NOTIFY_CB.append(self._notifySlot)
                if wasEmpty:
                    self._objc.registerObservers()

        def _postNotify(self) -> None:
            if not self._closed and QCoreApplication.instance() is not None:
                with suppress(RuntimeError):
                    QCoreApplication.postEvent(self, QEvent(_MAC_NOTIFY_EVENT))

        def event(self, ev: QEvent) -> bool:
            if ev.type() == _MAC_NOTIFY_EVENT:
                if not self._closed:
                    self._refreshAllTuning()
                return True
            return super().event(ev)

        def frameBudgetMsForId(self, hid: int) -> float:
            return self._budgetMs[hid] if (hid and hid in self._budgetMs) else super().frameBudgetMsForId(hid)

        def setWindowRefreshRate(self, handle: QWindow | None, hz: float) -> None:
            super().setWindowRefreshRate(handle, hz)
            if handle is not None:
                self._applyDisplayTuning(id(handle))

        def _applyDisplayTuning(self, hid: int) -> None:
            link, nsWin = self._links.get(hid), self._nsWins.get(hid)
            if not (self._objc and link and nsWin):
                return
            isBuiltin, maxFps, isVrr, exactHz = self._objc.probeWindowDisplay(nsWin, self._windowHz.get(hid, self._hz))
            lowPower = self._objc.isLowPowerMode()
            rng = _macSelectFrameRateRange(isBuiltin, maxFps, isVrr, lowPower)
            effHz = min(exactHz, rng[1]) if lowPower else exactHz
            self._windowHz[hid] = effHz
            if self._lastRange.get(hid) != rng or hid not in self._budgetMs:
                self._lastRange[hid], self._budgetMs[hid] = rng, 1000.0 / effHz
            self._objc.setLinkRange(link, *rng)

        def _refreshAllTuning(self) -> None:
            for hid in list(self._links):
                self._applyDisplayTuning(hid)

        def _ensureLink(self, hid: int, tlw: QWidget) -> int:
            if (link := self._links.get(hid)):
                return link
            if self._objc is None or not isValid(tlw) or not (nsWin := self._objc.nsWindowForWidget(tlw)):
                return 0
            if not (link := self._objc.createDisplayLink(nsWin)):
                return 0
            self._links[hid], self._nsWins[hid] = link, nsWin
            _MAC_DISPATCH[link] = lambda lp, h=hid: self._onLinkTick(h, lp)
            self._applyDisplayTuning(hid)
            return link

        def _onLinkTick(self, hid: int, link: int) -> None:
            if not (cbs := list(self._cbs.get(hid, ()))):
                if self._objc is not None:
                    self._objc.setLinkPaused(link, True)
                return
            if self._objc is not None and 0.002 <= (dt := self._objc.linkDuration(link)) <= 0.1:
                ms = dt * 1000.0
                self._budgetMs[hid] = self._budgetMs.get(hid, ms) * 0.7 + ms * 0.3
            now = time.perf_counter()
            for cb in cbs:
                cb(now)
            self._flushWindowUpdate(hid)

        def register(self, cb: Callable[[float], None], window: QWidget | QWindow | None = None) -> None:
            tlw, handle = _resolveWindow(window)
            if tlw is None or handle is None or self._closed:
                return
            hid = id(handle)
            self._tlws[hid] = tlw
            self._watchWindow(hid, handle)
            if (emptied := self._bindCb(cb, hid)) is not None and (oldLink := self._links.get(emptied)) and self._objc is not None:
                self._objc.setLinkPaused(oldLink, True)
            if (link := self._ensureLink(hid, tlw)) and self._objc is not None:
                self._objc.setLinkPaused(link, False)

        def unregister(self, cb: Callable[[float], None]) -> None:
            if (emptied := self._unbindCb(cb)) is not None and (link := self._links.get(emptied)) and self._objc is not None:
                self._objc.setLinkPaused(link, True)

        def removeWindow(self, handle: QWindow | int) -> None:
            hid = handle if isinstance(handle, int) else id(handle)
            self._unwatchWindow(hid)
            if (link := self._links.pop(hid, 0)):
                _MAC_DISPATCH.pop(link, None)
                if self._objc is not None:
                    self._objc.invalidateLink(link)
            self._dropWindowCbs(hid)
            self._nsWins.pop(hid, None)
            self._budgetMs.pop(hid, None)
            self._lastRange.pop(hid, None)

        def shutdown(self) -> None:
            self._closed = True
            with _MAC_NOTIFY_LOCK:
                removeObs = self._notifySlot in _MAC_NOTIFY_CB and (_MAC_NOTIFY_CB.remove(self._notifySlot) is None) and not _MAC_NOTIFY_CB
            if removeObs and self._objc is not None:
                self._objc.removeObservers()
            for hid in {*self._links, *self._allWindowIds()}:
                self.removeWindow(hid)

    globals().update(
        _CAFrameRateRange=_CAFrameRateRange, _CGPoint=_CGPoint, _CGSize=_CGSize, _CGRect=_CGRect,
        _MAC_NOTIFY_EVENT=_MAC_NOTIFY_EVENT, _macSelectFrameRateRange=_macSelectFrameRateRange,
        _MacObjC=_MacObjC, _getMacObjC=_getMacObjC, _macExtIconPixmapImpl=_macExtIconPixmapImpl,
        _MacDisplayLinkDriver=_MacDisplayLinkDriver,
    )
    return _MacDisplayLinkDriver


def _macExtIconPixmap(ext: str, dpr: float) -> QPixmap | None:
    if (fn := globals().get("_macExtIconPixmapImpl")) is None:
        _loadMacBackend()
        fn = globals()["_macExtIconPixmapImpl"]
    return fn(ext, dpr)


def _createVsyncHub(parent: QObject | None = None) -> _VsyncDriverBase:
    if sys.platform == "win32":
        return _loadWin32Backend()(parent)
    if sys.platform == "darwin":
        drvCls = _loadMacBackend()
        return drvCls(parent) if drvCls.isAvailable() else _loadUpdateRequestBackend()(parent)
    if QGuiApplication.platformName().startswith("wayland"):
        return _loadUpdateRequestBackend()(parent)
    return _loadXcbBackend()(parent)


def __getattr__(name: str) -> Any:
    for keys, loader in (
        (("_Win32DwmDriver",), _loadWin32Backend),
        (("_XcbTickEvent", "_XcbDeadlineDriver"), _loadXcbBackend),
        (("_UpdateRequestDriver",), _loadUpdateRequestBackend),
        (("_CAFrameRateRange", "_CGPoint", "_CGSize", "_CGRect", "_MAC_NOTIFY_EVENT",
          "_macSelectFrameRateRange", "_MacObjC", "_getMacObjC", "_MacDisplayLinkDriver"), _loadMacBackend),
    ):
        if name in keys:
            loader()
            return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _VsyncOverlay(QWidget):
    """Shared VSync flattened overlay base: end-to-end repaint/flush timing & subpixel phase setup."""

    def __init__(self, parent: QWidget, hub: _VsyncDriverBase) -> None:
        super().__init__(parent)
        self._hub = hub
        self._active = self._paintProbed = self._inRepaint = self._hadMiss = False
        self._bg: QColor | None = None
        self._bgKey: tuple[Any, ...] = ()
        self._winId = 0
        self._paintMs, self._flushMs, self._lastPaintMs = 2.0, 0.0, 0.0
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.hide()

    def _resetPaintTiming(self) -> None:
        self._paintMs, self._flushMs, self._paintProbed, self._winId = 2.0, 0.0, False, 0

    def _refreshWinId(self) -> int:
        tlw = self.window()
        handle = tlw.windowHandle() if tlw is not None else None
        self._winId = id(handle) if handle is not None else 0
        return self._winId

    def _schedulePaint(self) -> None:
        if not _USE_SYNC_REPAINT or self._paintMs >= self._hub.frameBudgetMsForId(self._winId) * 0.65:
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
            sampled = _sampleSurfaceBg(widget)
            self._bg = sampled if _canUseOpaque(widget, sampled) else None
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

    def __init__(self, area: ScrollArea, hub: _VsyncDriverBase) -> None:
        super().__init__(area, hub)
        self._area, self._viewport = area, area.viewport()
        self._bar, self._native = area._smoothBar, area.verticalScrollBar()
        self._tiles: OrderedDict[int, QPixmap] = OrderedDict()
        self._tileSigs: dict[int, tuple[Any, ...]] = {}
        self._elideCache: dict[tuple[bool, str, int], str] = {}
        self._taskMetrics: tuple[Any, ...] | None = None
        self._metricsFromSample = self._dark = self._navChecked = self._dragging = self._directMode = False
        self._cacheKey: tuple[Any, ...] = ()
        self._accentName = ""
        self._isTaskPage = hasattr(area.parent(), "_displayOrder")
        self._tileH = 256 if self._isTaskPage else 128
        self._nav: Any = None
        self._y = self._target = self._lastNow = self._dragV0 = 0.0
        self._dragY0, self._dir = 0, 1
        self._prebakeIdx: int | None = None
        self._idleClear = QTimer(self, singleShot=True, timeout=self._clearCache)
        self._phaseSettle = QTimer(self, singleShot=True, timeout=self._onPhaseSettle)

        self._origAni = self._bar.ani
        self._origAni.stop()
        self._bar.ani = self
        self._origPress, self._origMove, self._origRelease = (
            self._bar.mousePressEvent, self._bar.mouseMoveEvent, self._bar.mouseReleaseEvent,
        )
        self._bar.mousePressEvent, self._bar.mouseMoveEvent, self._bar.mouseReleaseEvent = (
            self._onBarPress, self._onBarMove, self._onBarRelease,
        )

        self._hadFastSlot = _IS_WIN32 and isinstance(area, FastScrollArea)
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
        self._active = self._dragging = self._directMode = False
        self._phaseSettle.stop()
        self._hub.unregister(self._tick)
        self._clearCache()

    def _onPhaseSettle(self) -> None:
        if self._active and self._directMode:
            self.stop()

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
        dark, accentName, effect = isDarkTheme(), themeColor().name(), _bgEffect()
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
        ct = QSizePolicy.ControlType
        hor, ver = Qt.Orientation.Horizontal, Qt.Orientation.Vertical
        if sample is not None:
            m = sample.hBoxLayout.contentsMargins()
            hMargin, rMargin = m.left(), m.right()
            iconX, iconY = PAGE_MARGIN + sample.iconLabel.x(), sample.iconLabel.y()
            nl, contentLayout = sample.nameLabel, sample.hBoxLayout.itemAt(2).layout()
            textX, nameY, nameH, titleFont = PAGE_MARGIN + nl.x(), nl.y(), max(16, nl.height()), nl.font()
            infoLayout = contentLayout.itemAt(1).layout()
            visInfoLbls = [
                lbl for lbl in (*(getattr(sample, f"{f.name}Label") for f in sample.infoFields), sample.statusLabel)
                if not lbl.isHidden() and lbl.width() > 0
            ]
            visSampleBtns: list[QWidget] = []
            for spec in sample.buttons:
                if (b := getattr(sample, f"{spec.name}Button", None)) is not None and not b.isHidden() and b.width() > 0:
                    visSampleBtns.append(b)
                    bcls = _buttonMeta(spec.buttonType)[0]
                    if bcls not in btnSizes:
                        btnSizes[bcls] = (b.width(), b.height(), b.y())
            hSpace = _measureSpacing(sample.hBoxLayout, sample, visSampleBtns, ct.ToolButton, 10 if isMd3 else 6)
            infoSpace = _measureSpacing(infoLayout, sample, visInfoLbls, ct.Label, 10 if isMd3 else 6)
            if visSampleBtns and nl.width() > 0:
                contentRightGap = max(0, visSampleBtns[0].x() - (nl.x() + nl.width()))
            else:
                contentRightGap = (
                    _resolveLayoutSpacing(sample.hBoxLayout, sample, ct.DefaultType, ct.ToolButton, hor, hSpace)
                    + contentLayout.contentsMargins().right()
                )
            infoSample = visInfoLbls[0] if visInfoLbls else None
            infoY, infoH, bodyFont = (
                (infoSample.y(), max(16, infoSample.height()), infoSample.font())
                if infoSample is not None
                else (
                    nameY + nameH + _resolveLayoutSpacing(contentLayout, sample, ct.DefaultType, ct.Label, ver, 4),
                    nameH,
                    sample.statusLabel.font(),
                )
            )
            if len(btnSizes) < 3:
                for c in liveCards.values():
                    if c is not sample and isValid(c) and c.width() > 0:
                        for spec in c.buttons:
                            bcls = _buttonMeta(spec.buttonType)[0]
                            if bcls not in btnSizes and (b := getattr(c, f"{spec.name}Button", None)) is not None and not b.isHidden() and b.width() > 0:
                                btnSizes[bcls] = (b.width(), b.height(), b.y())
                        if len(btnSizes) >= 3:
                            break
            titleFm, bodyFm = QFontMetrics(titleFont), QFontMetrics(bodyFont)
            self._metricsFromSample = True
        else:
            titleFont = getFont(14, QFont.Weight.Medium if isMd3 else QFont.Weight.DemiBold)
            bodyFont = getFont(14, QFont.Weight.Normal)
            titleFm, bodyFm = QFontMetrics(titleFont), QFontMetrics(bodyFont)
            hMargin = rMargin = 16 if isMd3 else 12
            hSpace = 10 if isMd3 else _resolveLayoutSpacing(None, self._area, ct.ToolButton, ct.ToolButton, hor, 6)
            infoSpace = 10 if isMd3 else _resolveLayoutSpacing(None, self._area, ct.Label, ct.Label, hor, 6)
            contentRightGap = (10 if isMd3 else _resolveLayoutSpacing(None, self._area, ct.DefaultType, ct.ToolButton, hor, hSpace)) + (4 if isMd3 else 2)
            iconX, iconY = PAGE_MARGIN + hMargin + ((23 + hSpace) if selMode else 0), (rowH - 48) // 2
            textX = iconX + 48 + hSpace + (4 if isMd3 else 2)
            nameY, infoY = (12, 40) if isMd3 else (8, 33)
            nameH, infoH = max(19, titleFm.height()), max(19, bodyFm.height())
            self._metricsFromSample = False

        accent = themeColor()
        self._taskMetrics = (
            hMargin, rMargin, hSpace, infoSpace, contentRightGap, iconX, iconY, textX, nameY, nameH, infoY, infoH,
            (nameH - 16) // 2, (infoH - 16) // 2, titleFont, bodyFont,
            titleFm, bodyFm,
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
        radius = 20.0 if isMd3 else 5.0
        (
            hMargin, rMargin, hSpace, infoSpace, contentRightGap, iconX, iconY, textX, nameY, nameH, infoY, infoH,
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
                infoRight = btnsX - contentRightGap
                textW = max(60, infoRight - textX)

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
                p.drawPixmap(iconX, cy + iconY, 48, 48, _cachedTaskIconPixmap(outPath, task.isOutputFolder, dpr, dark=dark))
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

    def engage(self, target: float, *, direct: bool = False) -> None:
        content, mx = self._area.widget(), self._native.maximum()
        if content is None or mx <= 0:
            return
        dpr = self._area.devicePixelRatioF()
        self._directMode = direct
        self._target = max(0.0, min(target, float(mx))) if (self._dragging or direct) else float(_alignPhysicalScroll(target, mx, dpr))
        self._bar.resetValue(_qRound(self._target))
        self._idleClear.stop()
        if self._active:
            return
        self._y = float(self._native.value())
        if abs(self._y - self._target) < 0.08 and not self._dragging and not direct:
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
        self._refreshWinId()
        self._hub.register(self._tick, self._area)

    def _settle(self, finalY: int) -> None:
        self._active = self._directMode = False
        self._phaseSettle.stop()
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
        if et == _EVT_WHEEL and obj is self._viewport:
            mode, dy = _classifyWheel(ev)
            if mode == "ignore":
                if _IS_DARWIN and self._active:
                    ev.accept()
                    return True
                return False
            mx = float(self._native.maximum())
            if mode == "direct":
                phase = ev.phase()
                if phase == Qt.ScrollPhase.ScrollEnd:
                    if self._active:
                        if _IS_DARWIN:
                            self._phaseSettle.start(60)
                        else:
                            self.stop()
                        ev.accept()
                        return True
                    return False
                if dy == 0:
                    if phase == Qt.ScrollPhase.ScrollBegin:
                        if self._active:
                            self._directMode, self._target = True, self._y
                            self._phaseSettle.start(500)
                            ev.accept()
                            return True
                        self._phaseSettle.stop()
                    return False
                if mx <= 0.0:
                    return False
                cur = self._target if self._active else float(self._native.value())
                if (dy > 0 and cur <= 0.0) or (dy < 0 and cur >= mx):
                    if self._active:
                        self._phaseSettle.start(80 if phase == Qt.ScrollPhase.NoScrollPhase else (120 if phase == Qt.ScrollPhase.ScrollMomentum else 500))
                        ev.accept()
                        return True
                    return False
                self._phaseSettle.stop()
                self.engage(max(0.0, min(mx, cur - dy)), direct=True)
                if phase == Qt.ScrollPhase.NoScrollPhase:
                    self._phaseSettle.start(80)
                elif phase == Qt.ScrollPhase.ScrollMomentum:
                    self._phaseSettle.start(120)
                ev.accept()
                return True
            self._phaseSettle.stop()
            cur = self._target if self._active else float(self._native.value())
            handled, newTarget = _wheelDeltaTarget(cur, mx, dy, self._active)
            if not handled:
                return False
            if newTarget is not None:
                self.engage(newTarget, direct=False)
            ev.accept()
            return True
        if obj is self._area:
            if et in _RESIZE_OR_DPR:
                self.stop()
                self._clearCache()
                self._bgKey = ()
                self._resetPaintTiming()
            elif et == _EVT_HIDE:
                self.stop()
                self._clearCache()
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
        if self._directMode:
            self._lastNow = now
            if delta == 0.0:
                return
            self._y = self._target
        else:
            self._y = _expStep(self._y, self._target, 42.0 if self._dragging else 11.0, self._lastNow, now)
            self._lastNow = now
        self._bar._value = max(0, min(_qRound(self._y), self._bar.maximum()))
        self._bar._adjustHandlePos()
        if not self._isTaskPage:
            self._syncNav(self._bar._value)
        if not self._dragging and not self._directMode and abs(self._y - self._target) < 0.08:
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
        if not hadMiss and self._prebakeIdx is None and ms < self._hub.frameBudgetMsForId(self._winId) * 0.55:
            nxt = (last + 1) if self._dir > 0 else (first - 1)
            if 0 <= nxt <= maxTile and nxt not in self._tiles:
                self._prebakeIdx = nxt
                QTimer.singleShot(0, self._prebakeNext)

    def restore(self) -> None:
        self.stop()
        self._idleClear.stop()
        self._phaseSettle.stop()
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
    """VSync-paced flattened page transition: exact PopUpAniStackedWidget OutQuad slide, 0 MiB idle RAM."""

    def __init__(self, view: PopUpAniStackedWidget, hub: _VsyncDriverBase) -> None:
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

        dark, effect = isDarkTheme(), _bgEffect()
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
        self._refreshWinId()
        self._hub.register(self._tick, view)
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
        if et in _RESIZE_OR_DPR:
            self._resetPaintTiming()
            if et == _DPR_CHANGE_EVENT:
                self._bgKey = ()
                self._cornerCache.clear()
        if self._active and et in _TRANS_STOP_EVTS:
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
    """Lightweight VSync wheel scroller for ListWidget (e.g. SettingGroupNav when window is compact)."""

    def __init__(self, view: QListWidget, hub: _VsyncDriverBase) -> None:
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
        if et == _EVT_WHEEL and obj is self._viewport:
            mode, dy = _classifyWheel(ev)
            if mode == "ignore":
                return False
            mx = float(self._bar.maximum())
            if mode == "direct":
                if self._active:
                    self._stop()
                if dy == 0 or mx <= 0.0:
                    return False
                cur = self._bar.value()
                if (dy > 0 and cur <= 0) or (dy < 0 and cur >= mx):
                    return False
                self._bar.setValue(max(0, min(int(mx), cur - dy)))
                ev.accept()
                return True
            cur = self._target if self._active else float(self._bar.value())
            handled, newTarget = _wheelDeltaTarget(cur, mx, dy, self._active)
            if not handled:
                return False
            if newTarget is not None:
                self._target = newTarget
                if not self._active:
                    self._y, self._lastNow, self._active = float(self._bar.value()), time.perf_counter(), True
                    self._hub.register(self._tick, self._view)
            ev.accept()
            return True
        if self._active and et in _LIST_STOP_EVTS:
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
        self._hub = _createVsyncHub(self)
        self._layers: dict[int, _FlattenScrollLayer] = {}
        self._lists: dict[int, _VsyncListScroll] = {}
        self._transitions: dict[int, _PageTransitionLayer] = {}
        self._specs: tuple[tuple[type[QWidget], dict[int, Any], type], ...] = (
            (ScrollArea, self._layers, _FlattenScrollLayer),
            (QListWidget, self._lists, _VsyncListScroll),
            (PopUpAniStackedWidget, self._transitions, _PageTransitionLayer),
        )
        self._boundWindows: dict[int, Any] = {}
        self._attachedWatch: dict[int, tuple[QWidget, Callable[..., None]]] = {}
        self._origTaskCardIconProvider: Any = None

    def install(self) -> None:
        self._origTaskCardIconProvider = _tc.QFileIconProvider
        _tc.QFileIconProvider = _CachedIconProvider
        app = QApplication.instance()
        app.installEventFilter(self)
        app.aboutToQuit.connect(self._hub.shutdown)
        for win in app.topLevelWidgets():
            if win.windowType() not in _POPUP_WIN_TYPES:
                self._attachWidgetTree(win)

    def uninstall(self) -> None:
        global _BTN_THEME, _PIXMAP_THEME
        if self._origTaskCardIconProvider is not None:
            _tc.QFileIconProvider, self._origTaskCardIconProvider = self._origTaskCardIconProvider, None
        for cache in (_PIXMAP_CACHE, _FLUENT_CACHE, _BTN_CACHE, _EXISTS_CACHE, _CARD_SPEC_CACHE):
            cache.clear()
        if not _IS_WIN32 and not _IS_DARWIN:
            _LINUX_MIME_KEY_CACHE.clear()
        _BTN_THEME = _PIXMAP_THEME = None
        app = QApplication.instance()
        app.removeEventFilter(self)
        with suppress(RuntimeError):
            app.aboutToQuit.disconnect(self._hub.shutdown)
        self._hub.shutdown()
        for handle, slot, boundScreen, rateSlot, destroySlot in list(self._boundWindows.values()):
            if isValid(handle):
                with suppress(RuntimeError):
                    handle.screenChanged.disconnect(slot)
                with suppress(RuntimeError):
                    handle.destroyed.disconnect(destroySlot)
            if boundScreen[0] is not None and isValid(boundScreen[0]):
                with suppress(RuntimeError):
                    boundScreen[0].refreshRateChanged.disconnect(rateSlot)
        self._boundWindows.clear()
        for widget, destroySlot in list(self._attachedWatch.values()):
            if isValid(widget):
                with suppress(RuntimeError):
                    widget.destroyed.disconnect(destroySlot)
        self._attachedWatch.clear()
        for _, store, _ in self._specs:
            for ctrl in list(store.values()):
                if isValid(ctrl):
                    ctrl.restore()
            store.clear()

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
        et = ev.type()
        if (et != _EVT_SHOW and et != _EVT_MOUSE_PRESS) or not isinstance(obj, QWidget):
            return False
        if et == _EVT_SHOW:
            if obj.isWindow():
                if obj.windowType() not in _POPUP_WIN_TYPES:
                    self._attachWidgetTree(obj)
            elif isinstance(obj, _ATTACH_WIDGET_TYPES):
                wid = id(obj)
                if wid not in self._layers and wid not in self._lists and wid not in self._transitions:
                    self._attachWidgetTree(obj)
            return False
        if self._transitions:
            for trans in tuple(self._transitions.values()):
                if trans._active and (obj is trans._view or trans._view.isAncestorOf(obj)):
                    trans.finish()
        if self._layers:
            for layer in tuple(self._layers.values()):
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

        def _onDestroyed(*_args: Any, _s: dict[int, Any] = store, _k: int = wid) -> None:
            self._attachedWatch.pop(_k, None)
            _s.pop(_k, None)

        self._attachedWatch[wid] = (widget, _onDestroyed)
        widget.destroyed.connect(_onDestroyed)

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
        boundScreen: list[Any] = [None]

        def _onRate(hz: float) -> None:
            if not hz or hz <= 1.0:
                return
            if _IS_WIN32:
                from app.platform.windows import setAnimationFrameRate
                setAnimationFrameRate(hz)
            self._hub.setWindowRefreshRate(handle, hz)

        def _onScreen(screen: Any) -> None:
            if (old := boundScreen[0]) is not None and old is not screen and isValid(old):
                with suppress(RuntimeError):
                    old.refreshRateChanged.disconnect(_onRate)
            boundScreen[0] = screen
            if screen is None:
                return
            with suppress(RuntimeError):
                screen.refreshRateChanged.connect(_onRate)
            _onRate(screen.refreshRate())

        def _onDestroyed(*_args: Any) -> None:
            self._boundWindows.pop(hid, None)
            if (old := boundScreen[0]) is not None and isValid(old):
                with suppress(RuntimeError):
                    old.refreshRateChanged.disconnect(_onRate)
            boundScreen[0] = None
            self._hub.removeWindow(hid)

        self._boundWindows[hid] = (handle, _onScreen, boundScreen, _onRate, _onDestroyed)
        _onScreen(handle.screen())
        handle.screenChanged.connect(_onScreen)
        handle.destroyed.connect(_onDestroyed)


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
            self._hook._hub.requestStop()
        self._services.coroutineRunner.post(self._uninstall)
