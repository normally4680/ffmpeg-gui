import sys
import os
import subprocess
import shutil
import tempfile
import time
import threading
from PyQt5.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QListWidget,
    QListWidgetItem,
    QLabel,
    QLineEdit,
    QComboBox,
    QFileDialog,
    QMessageBox,
    QGroupBox,
    QProgressBar,
    QTextEdit,
    QCheckBox,
    QSplitter,
    QSizePolicy,
    QSpinBox,
    QDialog,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QMenu,
    QSystemTrayIcon,
    QShortcut,
    QFrame,
)
from string import Template
from PyQt5.QtCore import (
    Qt, QThread, QTimer, pyqtSignal, QPoint, QRegularExpression, QSize, QEvent,
)
from PyQt5.QtGui import (QIcon, QColor, QPainter, QPixmap, QPen, QPolygon,
                         QTextCursor, QRegularExpressionValidator, QKeySequence,
                         QTextCharFormat)
from ffmpeg_core import (
    CREATE_NO_WINDOW, app_dir, resource_path, norm_key, file_meta,
    hidden_startupinfo, run_capture, ffprobe_json,
    VIDEO_EXTS, AUDIO_EXTS, MEDIA_EXTS, SUB_EXTS,
    MODE_SPECS, MODE_KEY_BY_NAME, MODE_CRF_DEFAULTS, REENCODE_MODES,
    SUB_CODEC_BY_EXT, BITMAP_SUB_EXTS, CONTAINER_SUB_CODECS, subtitle_codec_allowed,
    SMART_BPP_SKIP, SMART_BPP_REVIEW, SMART_CODEC_FACTORS,
    MP4_COPY_AUDIO_CODECS, MP4_MP3_RATES, audio_stream_fits_mp4,
    parse_frame_rate, PROGRESS_LINE_RE, is_progress_line, normalize_progress_line,
    TIME_INPUT_RE, hms_to_seconds, seconds_to_hms, reveal_in_explorer, smart_thresholds,
    HDR_TRANSFERS, HDR_TRANSFER_LABEL, pix_fmt_depth, _side_num, parse_hdr,
    MOV_TEXT_SOURCE_CODECS, BITMAP_SUB_CODECS, _probe_frame_side_data,
    inspect_streams, probe_stream_info, even_pad_filter, build_hevc_params,
    is_dovi, dovi_label,
    SMART_VFR_TOLERANCE, SMART_TRIAL_SAVING, SMART_TRIAL_SECONDS, SMART_TRIAL_POINTS,
    _FPS_MODE_SUPPORT, is_vfr, supports_fps_mode, warm_up_fps_mode, build_ext_filter,
    NTSTATUS_HINTS, ERRNO_HINTS, describe_return_code,
    CRASH_RETRY_TIMES, CRASH_RETRY_DELAY, TASK_INTERVAL, is_crash_code,
    suppress_windows_error_dialogs,
)
from workers import (
    FFmpegWorker, DurationWorker, MediaInfoWorker, OverheadScannerWorker,
    TrackProbeWorker, TrackDialog, SmartScanWorker, KeyframeAlignWorker,
    HDRScanWorker, SmartTrialWorker, SmartScanDialog, HardwareDetectWorker,
    style_menu,
)

# ==========================================
# 日志落盘（ffmpeg-gui.log，单文件 10MB 上限）
# ==========================================
MAX_LOG_BYTES = 10 * 1024 * 1024
KEEP_LOG_BYTES = 5 * 1024 * 1024


class LogFileWriter:
    """把界面日志同步写入 ffmpeg-gui.log，超出 10MB 时丢弃最早内容"""

    def __init__(self):
        self.enabled = True
        self._size = 0
        self.path = os.path.join(app_dir(), "ffmpeg-gui.log")
        self._lock = threading.Lock()
        if not self._probe(self.path):
            # 程序目录不可写时（比如装在 Program Files）退到用户目录
            fallback_dir = os.path.join(
                os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ffmpeg-gui"
            )
            try:
                os.makedirs(fallback_dir, exist_ok=True)
            except OSError:
                pass
            self.path = os.path.join(fallback_dir, "ffmpeg-gui.log")
            self.enabled = self._probe(self.path)
        if self.enabled:
            try:
                self._size = os.path.getsize(self.path)
            except OSError:
                self._size = 0

    @staticmethod
    def _probe(path):
        try:
            with open(path, "a", encoding="utf-8"):
                pass
            return True
        except OSError:
            return False

    def write(self, text):
        if not self.enabled:
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        lines = []
        for line in str(text).split("\n"):
            if line.strip():
                lines.append("[{}] {}\n".format(stamp, line))
            else:
                lines.append("\n")
        payload = "".join(lines)
        try:
            with self._lock:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(payload)
                self._size += len(payload.encode("utf-8"))
                need_rotate = self._size > MAX_LOG_BYTES
        except OSError:
            self.enabled = False
            return

        if need_rotate:
            self._rotate_if_needed()

    def _rotate_if_needed(self):
        """超过 10MB 时只保留最后 5MB，避免日志无限增长"""
        with self._lock:
            if self._size <= MAX_LOG_BYTES:
                return
            try:
                actual_size = os.path.getsize(self.path)
                if actual_size <= MAX_LOG_BYTES:
                    self._size = actual_size
                    return
                with open(self.path, "rb") as f:
                    f.seek(-KEEP_LOG_BYTES, os.SEEK_END)
                    data = f.read()
                # 丢掉被截断的第一行
                cut = data.find(b"\n")
                if cut != -1:
                    data = data[cut + 1:]
                marker = "[{}] ===== 日志超过 10MB，已丢弃最早的内容 =====\n".format(
                    time.strftime("%Y-%m-%d %H:%M:%S")
                ).encode("utf-8")
                with open(self.path, "wb") as f:
                    f.write(marker)
                    f.write(data)
                self._size = len(marker) + len(data)
            except OSError:
                pass


def _search_bar_pixmap(kind, size=16):
    """内存里画搜索条小图标：search 放大镜 / up 上箭头 / down 下箭头"""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(COLOR_MUTED))
    pen.setWidthF(1.7)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    if kind == "search":
        p.drawEllipse(3, 3, 8, 8)
        p.drawLine(10, 10, 14, 14)
    elif kind == "up":
        p.drawPolyline(QPolygon([QPoint(4, 10), QPoint(8, 6), QPoint(12, 10)]))
    else:
        p.drawPolyline(QPolygon([QPoint(4, 6), QPoint(8, 10), QPoint(12, 6)]))
    p.end()
    return pm


def _jump_icon_pixmap(size=18):
    """回到底部按钮的空心粗箭头（参考图那样的描边块状下箭头）"""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor("#4B5563"))
    pen.setWidthF(2.0)
    pen.setJoinStyle(Qt.RoundJoin)
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    s = size / 18.0
    pts = [
        (6.1, 2.2), (11.9, 2.2),          # 箭杆顶边
        (11.9, 9.2), (15.8, 9.2),         # 右肩
        (9.0, 15.8),                      # 箭头尖
        (2.2, 9.2), (6.1, 9.2),           # 左肩
    ]
    p.drawPolygon(QPolygon([QPoint(round(x * s), round(y * s)) for x, y in pts]))
    p.end()
    return pm


class LogView(QTextEdit):
    """日志框：append 到界面的同时写入日志文件

    追加时判断滚动条是否停在底部：
    - 在底部（含几个像素误差）→ 追加后继续贴底，跟随最新日志
    - 已被用户向上翻阅 → 保持当前视图不动，不把人拽回底部
    滚回底部后自动恢复跟随，无需额外开关。

    两个浮动控件（都是 LogView 的子控件，不随日志内容滚动、不挤占布局）：
    - 右下方「回到底部」圆形按钮：仅在翻离底部时出现，点一下回底并恢复跟随
    - 右上方搜索条：日志框聚焦时 Ctrl+F 打开，Esc 关闭，搜索当前显示的日志
    """

    FOLLOW_TOLERANCE = 6    # 距底部多少像素内仍视为"在跟随"
    MAX_BLOCKS = 3000       # 界面里最多保留的日志行数
    TRIM_BATCH = 200        # 超出上限后再多攒 200 行一次性裁剪，避免每行都重建文档
    SEARCH_DEBOUNCE_MS = 150  # 日志追加时延迟刷新匹配，避免逐行全量扫描
    SEARCH_BAR_W = 300
    SEARCH_BAR_H = 34
    OVERLAY_MARGIN = 8

    def __init__(self, writer=None, parent=None):
        super().__init__(parent)
        self._writer = writer
        self.setFocusPolicy(Qt.StrongFocus)   # 只读也要能拿到键盘焦点，Ctrl+F 才生效

        self._matches = []        # 当前关键词的全部匹配 [(start, end), ...]
        self._match_index = -1    # 当前定位的匹配下标（0 起），无匹配为 -1
        self._search_text = ""    # 已应用搜索的关键词

        self._build_jump_button()
        self._build_search_bar()

        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._update_jump_button)
        bar.rangeChanged.connect(self._on_scroll_range_changed)
        self.document().contentsChanged.connect(self._on_contents_changed)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(self.SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._refresh_search_after_doc_change)

        self._find_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        self._find_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self._find_shortcut.activated.connect(self._open_search)

    # ---------- 浮动控件构建 ----------
    def _build_jump_button(self):
        btn = QPushButton(self)
        btn.setObjectName("logJumpBtn")
        btn.setFixedSize(36, 36)
        btn.setIcon(QIcon(_jump_icon_pixmap(18)))
        btn.setIconSize(QSize(18, 18))
        btn.setToolTip("回到底部")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFocusPolicy(Qt.NoFocus)   # 不抢日志框的键盘焦点
        btn.clicked.connect(self._scroll_to_bottom)
        btn.hide()
        self._btn_jump = btn

    def _build_search_bar(self):
        box = QFrame(self)
        box.setObjectName("logSearchBar")
        box.setFixedSize(self.SEARCH_BAR_W, self.SEARCH_BAR_H)
        box.hide()
        self._search_bar = box

        lay = QHBoxLayout(box)
        lay.setContentsMargins(10, 4, 6, 4)
        lay.setSpacing(2)

        icon = QLabel(box)
        icon.setPixmap(_search_bar_pixmap("search"))
        icon.setFixedSize(16, 16)
        lay.addWidget(icon)

        inp = QLineEdit(box)
        inp.setObjectName("logSearchInput")
        inp.setPlaceholderText("搜索日志")
        inp.setToolTip("仅搜索当前显示的日志\nEnter 下一个 / Shift+Enter 上一个 / Esc 关闭")
        inp.setFixedHeight(26)
        inp.setMinimumWidth(120)
        inp.textChanged.connect(self._on_search_text_changed)
        inp.installEventFilter(self)
        lay.addWidget(inp, 1)
        self._search_input = inp

        count = QLabel("0/0", box)
        count.setObjectName("logSearchCount")
        count.setAlignment(Qt.AlignCenter)
        count.setMinimumWidth(40)
        lay.addWidget(count)
        self._search_count = count

        self._btn_prev = self._make_nav_button(box, "up", "上一个（Shift+Enter）",
                                               lambda: self._step_match(-1))
        self._btn_next = self._make_nav_button(box, "down", "下一个（Enter）",
                                               lambda: self._step_match(1))
        lay.addWidget(self._btn_prev)
        lay.addWidget(self._btn_next)
        self._update_search_count()

    def _make_nav_button(self, parent, kind, tip, slot):
        btn = QPushButton(parent)
        btn.setObjectName("logSearchNav")
        btn.setFixedSize(26, 26)
        btn.setIcon(QIcon(_search_bar_pixmap(kind)))
        btn.setIconSize(QSize(16, 16))
        btn.setToolTip(tip)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFocusPolicy(Qt.NoFocus)   # 点完仍停留在输入框里继续打字
        btn.clicked.connect(slot)
        return btn

    # ---------- 浮动控件定位 ----------
    def _relayout_overlays(self):
        if not hasattr(self, "_btn_jump"):
            return
        # 右侧让开纵向滚动条，避免压住滚动条
        right = self.width() - self.verticalScrollBar().width() - self.OVERLAY_MARGIN
        btn = self._btn_jump
        btn.move(max(right - btn.width(), 0),
                 max(self.height() - btn.height() - self.OVERLAY_MARGIN - 2, 0))
        box = self._search_bar
        box.move(max(right - box.width(), 0), self.OVERLAY_MARGIN)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout_overlays()

    # ---------- 回到底部按钮 ----------
    def _on_scroll_range_changed(self, _minimum, _maximum):
        self._update_jump_button()
        self._relayout_overlays()

    def _update_jump_button(self):
        bar = self.verticalScrollBar()
        show = (bar.maximum() - bar.value()) > self.FOLLOW_TOLERANCE
        # isHidden 只反映显式隐藏状态，不受父窗口尚未显示影响
        if show == self._btn_jump.isHidden():
            self._btn_jump.setVisible(show)
        if show:
            self._relayout_overlays()
            self._btn_jump.raise_()

    def _scroll_to_bottom(self):
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())

    # ---------- 日志追加 / 裁剪 ----------
    def append(self, text):
        bar = self.verticalScrollBar()
        doc = self.document()
        following = bar.value() >= bar.maximum() - self.FOLLOW_TOLERANCE
        keep = bar.value()

        super().append(text)
        if self._writer:
            self._writer.write(text)

        # 清旧行前记一下文档高度，用于换算视图该往上挪多少
        height_before_trim = doc.size().height() if not following else 0
        trimmed = self._trim()

        if following:
            bar.setValue(bar.maximum())
        else:
            # 从文档开头删掉若干行后，同样的滚动值会往下偏，需要减去被删掉的高度
            removed = max(height_before_trim - doc.size().height(), 0)
            bar.setValue(max(int(keep - removed), 0))

        self._update_jump_button()
        if trimmed and self._search_text:
            # 裁剪后所有匹配位置前移，立即重算并保持当前序号，不等防抖
            self._run_search(self._search_text, keep_index=True, scroll=False)

    def _trim(self):
        doc = self.document()
        extra = doc.blockCount() - (self.MAX_BLOCKS + self.TRIM_BATCH)
        if extra < 0:
            return False
        # 一次裁掉攒下的全部超额 + 一个批次，裁剪后回到 MAX_BLOCKS
        remove_count = doc.blockCount() - self.MAX_BLOCKS
        cursor = QTextCursor(doc)      # 用独立游标，避免破坏用户正在拖选的文本
        cursor.movePosition(QTextCursor.Start)
        cursor.movePosition(QTextCursor.Down, QTextCursor.KeepAnchor, remove_count)
        cursor.removeSelectedText()
        return True

    def clear(self):
        super().clear()
        if self._search_text:
            self._run_search(self._search_text, keep_index=False, scroll=False)

    # ---------- 搜索 ----------
    def _open_search(self):
        self._search_bar.show()
        self._relayout_overlays()
        self._search_bar.raise_()
        # 关闭时保留了关键词：重新打开直接恢复高亮和计数
        if self._search_input.text():
            self._run_search(self._search_input.text())
        self._search_input.setFocus(Qt.ShortcutFocusReason)
        self._search_input.selectAll()

    def _close_search(self):
        self._search_timer.stop()
        self._search_bar.hide()
        self._search_text = ""
        self._matches = []
        self._match_index = -1
        self.setExtraSelections([])
        self.setFocus(Qt.OtherFocusReason)

    def _on_search_text_changed(self, text):
        self._search_timer.stop()
        self._run_search(text)

    def _on_contents_changed(self):
        # 搜索打开时日志仍在追加：只刷新匹配，不自动滚动
        if self._search_bar.isHidden() or not self._search_text:
            return
        if not self._search_timer.isActive():
            self._search_timer.start()

    def _refresh_search_after_doc_change(self):
        if self._search_text:
            self._run_search(self._search_text, keep_index=True, scroll=False)

    def _find_matches(self, keyword):
        matches = []
        if not keyword:
            return matches
        doc = self.document()
        pattern = QRegularExpression(QRegularExpression.escape(keyword),
                                     QRegularExpression.CaseInsensitiveOption)
        cursor = QTextCursor(doc)
        while True:
            cursor = doc.find(pattern, cursor)
            if cursor.isNull():
                break
            start, end = cursor.selectionStart(), cursor.selectionEnd()
            if end <= start:
                break
            matches.append((start, end))
        return matches

    def _run_search(self, keyword, keep_index=False, scroll=True):
        self._search_timer.stop()
        self._search_text = keyword
        matches = self._find_matches(keyword)
        self._matches = matches
        if matches:
            if keep_index and self._match_index >= 0:
                self._match_index = min(self._match_index, len(matches) - 1)
            else:
                self._match_index = 0
        else:
            self._match_index = -1
        self._paint_matches()
        self._update_search_count()
        if scroll and self._match_index >= 0:
            self._scroll_to_match()

    def _paint_matches(self):
        selections = []
        if self._matches:
            normal = QTextCharFormat()
            normal.setBackground(QColor("#FFF3B0"))
            current = QTextCharFormat()
            current.setBackground(QColor("#FFB84D"))
            current.setForeground(QColor(COLOR_TEXT))
            doc = self.document()
            limit = doc.characterCount() - 1
            for i, (start, end) in enumerate(self._matches):
                sel = QTextEdit.ExtraSelection()
                sel.cursor = QTextCursor(doc)
                sel.cursor.setPosition(min(start, limit))
                sel.cursor.setPosition(min(end, limit), QTextCursor.KeepAnchor)
                sel.format = current if i == self._match_index else normal
                selections.append(sel)
        self.setExtraSelections(selections)

    def _update_search_count(self):
        total = len(self._matches)
        if total and 0 <= self._match_index < total:
            self._search_count.setText(f"{self._match_index + 1}/{total}")
        else:
            self._search_count.setText("0/0")
        enabled = total > 0
        self._btn_prev.setEnabled(enabled)
        self._btn_next.setEnabled(enabled)

    def _scroll_to_match(self):
        if not (0 <= self._match_index < len(self._matches)):
            return
        start, _end = self._matches[self._match_index]
        doc = self.document()
        cursor = QTextCursor(doc)
        cursor.setPosition(min(start, doc.characterCount() - 1))
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _step_match(self, delta):
        if not self._matches:
            return
        self._match_index = (self._match_index + delta) % len(self._matches)
        self._paint_matches()
        self._update_search_count()
        self._scroll_to_match()

    # ---------- 键盘 ----------
    def eventFilter(self, obj, event):
        if obj is self._search_input and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self._close_search()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self._step_match(-1 if event.modifiers() & Qt.ShiftModifier else 1)
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        # 焦点落在日志正文上时 Esc 也关闭搜索条
        if event.key() == Qt.Key_Escape and not self._search_bar.isHidden():
            self._close_search()
            return
        super().keyPressEvent(event)


# ==========================================
# 视觉样式：全局统一圆角 + 统一配色
# ==========================================
# 所有控件共用同一套圆角与边框取值，避免"有的圆有的方"
RADIUS = 8            # 按钮 / 输入框 / 列表框 / 日志框 / 进度条
RADIUS_CARD = 10      # 分组卡片（QGroupBox）
RADIUS_SMALL = 5      # 复选框、列表项等小元素

COLOR_BG = "#F3F5F9"        # 窗口底色
COLOR_CARD = "#FFFFFF"      # 卡片 / 输入类背景
COLOR_BORDER = "#DCE2EC"    # 常规边框
COLOR_BORDER_HOVER = "#B9C4D6"
COLOR_TEXT = "#1F2430"
COLOR_MUTED = "#6B7280"
COLOR_ACCENT = "#0078D4"       # 主题色：焦点、选中、主操作、进度条、勾选框
COLOR_ACCENT_DARK = "#006CBE"
COLOR_ACCENT_HOVER = "#1F8ADF"
COLOR_DANGER = "#E5484D"       # 停止
COLOR_DANGER_DARK = "#CE3F44"


def _ui_icon_dir():
    """QSS 的 image 只认文件路径，这里把勾选/箭头图标画成 PNG 放到临时目录"""
    path = os.path.join(tempfile.gettempdir(), "ffmpeg-gui-ui")
    os.makedirs(path, exist_ok=True)
    return path


def _draw_polyline_icon(path, size, points, color, width):
    """画一条圆头折线图标（勾选、下拉箭头都用它）"""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidth(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    painter.drawPolyline(QPolygon([QPoint(x, y) for x, y in points]))
    painter.end()
    pm.save(path, "PNG")


def _draw_triangle_icon(path, size, points, color):
    """画一个实心小三角，用于数字框的加减按钮"""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    painter.drawPolygon(QPolygon([QPoint(x, y) for x, y in points]))
    painter.end()
    pm.save(path, "PNG")


def build_stylesheet():
    """生成全局 QSS（图标路径在运行时确定，方便单文件打包）"""
    icon_dir = _ui_icon_dir()
    icons = {
        "check": ("check.png", lambda p: _draw_polyline_icon(
            p, 32, [(7, 17), (13, 23), (25, 9)], "#FFFFFF", 5)),
        "chevron": ("chevron.png", lambda p: _draw_polyline_icon(
            p, 24, [(6, 9), (12, 15), (18, 9)], COLOR_MUTED, 3)),
        "up": ("arrow-up.png", lambda p: _draw_triangle_icon(
            p, 12, [(2, 8), (10, 8), (6, 3)], "#374151")),
        "down": ("arrow-down.png", lambda p: _draw_triangle_icon(
            p, 12, [(2, 4), (10, 4), (6, 9)], "#374151")),
    }
    values = {
        "bg": COLOR_BG, "card": COLOR_CARD, "border": COLOR_BORDER,
        "border_hover": COLOR_BORDER_HOVER, "text": COLOR_TEXT,
        "muted": COLOR_MUTED, "accent": COLOR_ACCENT,
        "accent_hover": COLOR_ACCENT_HOVER, "accent_dark": COLOR_ACCENT_DARK,
        "danger": COLOR_DANGER, "danger_dark": COLOR_DANGER_DARK,
        "r": f"{RADIUS}px", "rc": f"{RADIUS_CARD}px", "rs": f"{RADIUS_SMALL}px",
        "r_inner": f"{max(RADIUS - 2, 2)}px",
    }
    for key, (filename, painter) in icons.items():
        path = os.path.join(icon_dir, filename)
        # 每次都重画：成本极低（4 张小图），可避免旧版本残留的图标被复用
        try:
            painter(path)
        except Exception:
            pass
        values[key] = path.replace("\\", "/")
    return Template(QSS_TEMPLATE).substitute(values)


QSS_TEMPLATE = """
QWidget {
    font-family: "Microsoft YaHei", "微软雅黑", sans-serif;
    font-size: 14px;
    color: $text;
}
QMainWindow, QDialog, QMessageBox {
    background-color: $bg;
}
QToolTip {
    background-color: #2B3243;
    color: #FFFFFF;
    border: none;
    border-radius: $rs;
    padding: 6px 9px;
}

/* ---------- 分组卡片 ---------- */
QGroupBox {
    background-color: $card;
    border: 1px solid $border;
    border-radius: $rc;
    margin-top: 0px;
    padding: 24px 10px 8px 10px;
    font-size: 14px;
    font-weight: bold;
    color: $text;
}
QGroupBox::title {
    subcontrol-origin: padding;
    subcontrol-position: top left;
    left: 12px;
    top: 6px;
    padding: 0px;
    background-color: transparent;
    color: $text;
}

/* ---------- 输入类控件 ---------- */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QAbstractSpinBox {
    background-color: $card;
    border: 1px solid $border;
    border-radius: $r;
    padding: 4px 8px;
    min-height: 20px;
    color: $text;
    selection-background-color: $accent;
    selection-color: #FFFFFF;
}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {
    border-color: $border_hover;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border: 1px solid $accent;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {
    background-color: #F2F4F8;
    border-color: #E4E9F1;
    color: #9AA3B2;
}
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: center right;
    width: 24px;
    border: none;
    background: transparent;
}
QComboBox::down-arrow {
    image: url($chevron);
    width: 11px;
    height: 11px;
}
QComboBox QAbstractItemView {
    background-color: $card;
    border: 1px solid $border;
    border-radius: $r;
    padding: 4px;
    outline: none;
    selection-background-color: #E5F2FB;
    selection-color: $text;
}
QSpinBox::up-button, QDoubleSpinBox::up-button {
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 20px;
    margin: 3px 3px 0px 0px;
    border: none;
    border-top-right-radius: $r_inner;
    background: transparent;
}
QSpinBox::down-button, QDoubleSpinBox::down-button {
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 20px;
    margin: 0px 3px 3px 0px;
    border: none;
    border-bottom-right-radius: $r_inner;
    background: transparent;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {
    background-color: #EAF3FC;
}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
    image: url($up);
    width: 10px;
    height: 7px;
}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
    image: url($down);
    width: 10px;
    height: 7px;
}
/* ---------- 按钮 ---------- */
QPushButton {
    background-color: $card;
    border: 1px solid $border;
    border-radius: $r;
    padding: 5px 14px;
    min-height: 20px;
    color: $text;
}
QPushButton:hover {
    background-color: #F3F9FE;
    border-color: $border_hover;
}
QPushButton:pressed {
    background-color: #E1F1FB;
}
QPushButton:disabled {
    background-color: #F2F4F8;
    border-color: #E6EAF2;
    color: #A8B0BE;
}
QPushButton#primaryButton {
    background-color: $accent;
    border: 1px solid $accent_dark;
    color: #FFFFFF;
    font-weight: bold;
}
QPushButton#primaryButton:hover {
    background-color: $accent_hover;
    border-color: $accent_dark;
}
QPushButton#primaryButton:pressed {
    background-color: $accent_dark;
}
QPushButton#primaryButton:disabled {
    background-color: #E8EDF4;
    border-color: #E1E7F0;
    color: #A8B0BE;
}
QPushButton#dangerButton {
    background-color: $danger;
    border: 1px solid $danger_dark;
    color: #FFFFFF;
    font-weight: bold;
}
QPushButton#dangerButton:hover {
    background-color: #EB5A5F;
    border-color: $danger_dark;
}
QPushButton#dangerButton:pressed {
    background-color: $danger_dark;
}
QPushButton#dangerButton:disabled {
    background-color: #E8EDF4;
    border-color: #E1E7F0;
    color: #A8B0BE;
}

/* ---------- 日志框浮动控件 ---------- */
QPushButton#logJumpBtn {
    background-color: $card;
    border: 1px solid $border;
    border-radius: 18px;
    padding: 0px;
    min-width: 0px;
    min-height: 0px;
}
QPushButton#logJumpBtn:hover {
    background-color: #F3F9FE;
    border-color: $border_hover;
}
QPushButton#logJumpBtn:pressed {
    background-color: #E1F1FB;
    border-color: $accent;
}
QFrame#logSearchBar {
    background-color: $card;
    border: 1px solid $border;
    border-radius: 10px;
}
QLineEdit#logSearchInput {
    background: transparent;
    border: none;
    border-radius: 0px;
    padding: 0px 2px;
    min-height: 20px;
}
QLineEdit#logSearchInput:focus {
    border: none;
}
QLabel#logSearchCount {
    color: $muted;
    font-size: 12px;
}
QPushButton#logSearchNav {
    background: transparent;
    border: none;
    border-radius: $rs;
    padding: 0px;
    min-width: 0px;
    min-height: 0px;
}
QPushButton#logSearchNav:hover {
    background-color: #EAF3FC;
    border: none;
}
QPushButton#logSearchNav:pressed {
    background-color: #DCEBFA;
}
QPushButton#logSearchNav:disabled {
    background: transparent;
}

/* ---------- 列表 / 文本 / 表格 ---------- */
QListWidget, QTextEdit, QPlainTextEdit, QTableWidget, QScrollArea {
    background-color: $card;
    border: 1px solid $border;
    border-radius: $r;
}
QListWidget {
    padding: 4px;
    outline: none;
}
QTextEdit, QPlainTextEdit {
    padding: 6px;
    font-size: 13px;
}
QListWidget::item {
    padding: 4px 6px;
    border-radius: $rs;
}
QListWidget::item:hover {
    background-color: #F3F9FE;
}
QListWidget::item:selected {
    background-color: #E5F2FB;
    color: $text;
}
QScrollArea > QWidget > QWidget {
    background: transparent;
}
QTableWidget {
    gridline-color: #EDF1F7;
    selection-background-color: #E5F2FB;
    selection-color: $text;
}
QTableWidget::item {
    /* 只设 padding：同时设 border 会让 Qt 把单元格文本按单行截断（换行失效） */
    padding: 4px 6px;
}
QHeaderView::section {
    background-color: #F7F9FC;
    color: $muted;
    border: none;
    border-bottom: 1px solid #E4E9F1;
    padding: 6px 8px;
    font-weight: bold;
}
QTableCornerButton::section {
    background-color: #F7F9FC;
    border: none;
}

/* ---------- 复选框 ---------- */
QCheckBox {
    spacing: 7px;
    background: transparent;
}
QCheckBox:disabled {
    color: #A8B0BE;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid #C6D0DF;
    border-radius: $rs;
    background-color: $card;
}
QCheckBox::indicator:hover {
    border-color: $accent;
}
QCheckBox::indicator:checked {
    background-color: $accent;
    border-color: $accent;
    image: url($check);
}
QCheckBox::indicator:checked:hover {
    background-color: $accent_hover;
    border-color: $accent_hover;
}
QCheckBox::indicator:disabled {
    background-color: #F2F4F8;
    border-color: #E4E9F1;
}
QCheckBox::indicator:checked:disabled {
    background-color: #A9CBEA;
    border-color: #A9CBEA;
}

/* ---------- 进度条 ---------- */
QProgressBar {
    background-color: #EDF1F7;
    border: 1px solid $border;
    border-radius: $r;
    min-height: 22px;
    text-align: center;
    color: $text;
    font-size: 12px;
}
QProgressBar::chunk {
    background-color: $accent;
    border-radius: $r_inner;
    margin: 1px;
}

/* ---------- 滚动条 ---------- */
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px 2px 2px 0px;
}
QScrollBar::handle:vertical {
    background-color: #C9D2E0;
    border-radius: 4px;
    min-height: 30px;
}
QScrollBar::handle:vertical:hover {
    background-color: #AEBACD;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
    margin: 0px 2px 2px 2px;
}
QScrollBar::handle:horizontal {
    background-color: #C9D2E0;
    border-radius: 4px;
    min-width: 30px;
}
QScrollBar::handle:horizontal:hover {
    background-color: #AEBACD;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
    background: transparent;
}

/* ---------- 右键 / 托盘菜单 ---------- */
QMenu {
    background-color: $card;
    border: 1px solid $border;
    border-radius: $rc;
    padding: 5px;
}
QMenu::item {
    padding: 7px 26px 7px 12px;
    border-radius: $rs;
    background: transparent;
    color: $text;
}
QMenu::item:selected {
    background-color: #E5F2FB;
    color: $text;
}
QMenu::item:disabled {
    color: #A8B0BE;
    background: transparent;
}
QMenu::separator {
    height: 1px;
    background-color: #E4E9F1;
    margin: 4px 8px;
}

/* ---------- 其余容器 ---------- */
QLabel {
    background: transparent;
}
QSplitter::handle {
    background-color: transparent;
}
"""

# ==========================================
# 支持拖拽的控件
# ==========================================
class DropListWidget(QListWidget):
    """支持拖入文件/文件夹的列表控件"""
    files_dropped = pyqtSignal(list)   # 拖入后收集到的文件路径列表

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.drop_allowed = True   # 主流程忙碌时置 False，挡住拖入

    def dragEnterEvent(self, event):
        if not self.drop_allowed:
            event.ignore()
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self.drop_allowed:
            event.ignore()
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if not self.drop_allowed or not event.mimeData().hasUrls():
            event.ignore()
            return

        paths = []
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if not path:
                continue
            if os.path.isdir(path):
                for root, _, names in os.walk(path):
                    for name in names:
                        if os.path.splitext(name)[1].lower() in MEDIA_EXTS:
                            paths.append(os.path.join(root, name))
            elif os.path.isfile(path):
                if os.path.splitext(path)[1].lower() in MEDIA_EXTS:
                    paths.append(path)

        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class DropSubtitleEdit(QLineEdit):
    """支持拖入字幕文件的输入框"""
    file_dropped = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        if not self.isEnabled():
            event.ignore()
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self.isEnabled():
            event.ignore()
            return
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if not self.isEnabled() or not event.mimeData().hasUrls():
            event.ignore()
            return
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if os.path.isfile(path) and os.path.splitext(path)[1].lower() in SUB_EXTS:
                self.setText(path)
                self.file_dropped.emit(path)
                event.acceptProposedAction()
                return
        event.ignore()


# ==========================================
# 主界面
# ==========================================
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("FFmpeg GUI 批量处理工具")
        self.resize(1196, 899)

        # 检查 FFmpeg 环境
        self.ffmpeg_path = shutil.which("ffmpeg")
        self.ffprobe_path = shutil.which("ffprobe")
        self._duration_token = 0
        self._duration_workers = set()
        self._pending_duration_path = ""
        self._track_plans = {}        # 轨道管理：norm_key -> 各文件保留方案（支持多文件批量）
        self._closing = False         # 关闭流程中，避免收尾弹窗打断退出
        self._quit_requested = False  # 托盘「退出」才真正结束进程，其它关闭一律最小化
        self._system_shutdown = False # 系统关机 / 注销，放行退出，不做拦截
        self._smart_scanned = False   # 智能压缩：当前列表是否已完成 bpp 筛选
        self._smart_vfr = set()       # 这批文件里哪些是 VFR（压缩时保留原始时间戳）
        self._audio_compat = {}       # 源文件 -> (能否直拷进 MP4, 不兼容音轨描述)
        self._container_notes = []    # 本轮因音频兼容改输出 MKV 的提示
        self._planned_outputs = {}    # 源文件 -> 本轮实际输出路径（含同名改名结果）
        self._run_notes = []          # 本轮需要写进日志的命名/覆盖提示
        self._kf_align = {}           # 源文件 -> 关键帧对齐结果（按请求时间缓存）
        self._output_notes = {}       # 输出文件 -> 处理成功后要打印的补充信息
        self._hdr_info = {}           # 源文件 -> 动态范围信息（重编码前逐文件探测）
        self._dims = {}               # 源文件 -> (宽, 高)，奇数尺寸补边判断
        self._sub_info = {}           # 源文件 -> 字幕流列表，压缩时决定字幕策略
        self._cache_meta = {}         # 源文件 -> (size, mtime)，校验缓存对应的源文件是否被替换
        self._concat_temp_files = set()  # 合并模式的临时列表文件，结束后清理
        self._hdr_hw_files = []       # 本轮 HDR 且硬编的文件（跑完在日志里提示一次）
        self._skip_notes = []         # 本轮跳过说明（杜比视界、轨道配置失效等），写进日志
        self._crf_by_mode = {}        # 各模式上次使用的 CRF 值
        self._crf_mode_key = None
        self.kf_worker = None
        self.hdr_worker = None
        self._hw_worker = None
        self._kf_just_scanned = False
        self._hdr_just_scanned = False
        self.scan_worker = None
        # 界面可用性统一由 _refresh_ui_state 计算，这里只存原始状态
        self._busy = False                # 主流程（扫描/编码）进行中，锁住列表与参数区
        self._has_nvenc = False           # 硬件编码能力，检测到才允许勾选
        self._has_qsv = False
        self._media_info_running = False  # 独立后台任务：媒体信息查询
        self._overhead_running = False    # 独立后台任务：冗余度扫描
        self.log_writer = LogFileWriter()

        self._duration_timer = QTimer(self)
        self._duration_timer.setSingleShot(True)
        self._duration_timer.setInterval(180)   # 快速切换选中项时只探测最后停下的那个
        self._duration_timer.timeout.connect(self._start_duration_probe)

        self.init_ui()
        self._init_tray()
        self.log_text.append("=" * 28 + " 启动 FFmpeg GUI " + "=" * 28)
        self.check_env()
        # 环境日志之后再检测硬件，保证启动日志顺序清晰
        self.detect_hardware_accel()

    def init_ui(self):
        # 主部件和布局
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)

        # --- 1. 文件选择区（列表在左，按钮竖排在右） ---
        file_group = QGroupBox("1. 选择媒体文件（支持批量）")
        file_layout = QHBoxLayout()
        file_layout.setContentsMargins(10, 15, 10, 10)

        self.file_list = DropListWidget()
        self.file_list.setSelectionMode(QListWidget.ExtendedSelection)

        # 右侧按钮竖排
        BUTTON_HEIGHT = 32
        BUTTON_GAP = 8
        file_btn_layout = QVBoxLayout()
        file_btn_layout.setSpacing(BUTTON_GAP)
        file_btn_layout.setContentsMargins(0, 0, 0, 0)

        self.btn_add_files = QPushButton("添加文件")
        self.btn_add_folder = QPushButton("添加文件夹")
        self.btn_remove_selected = QPushButton("移除选中")
        self.btn_clear_files = QPushButton("清空列表")
        self.btn_media_info = QPushButton("📽️ 查看媒体信息")
        self.btn_scan_overhead = QPushButton("🔍 扫描冗余度")

        for btn in [self.btn_add_files, self.btn_add_folder,
                    self.btn_remove_selected, self.btn_clear_files,
                    self.btn_media_info, self.btn_scan_overhead]:
            btn.setFixedHeight(BUTTON_HEIGHT)
            file_btn_layout.addWidget(btn)

        # 核心：计算 6 个按钮的总高度
        list_height = BUTTON_HEIGHT * 6 + BUTTON_GAP * 5
        
        # 核心：将列表框的高度严格固定为和按钮组一样高
        self.file_list.setFixedHeight(list_height)
        
        # 将列表和按钮组加入水平布局
        file_layout.addWidget(self.file_list)
        file_layout.addLayout(file_btn_layout)
        
        # 关键修复：移除 addLayout 的 alignment 参数，直接设置布局本身的对齐
        # 让内部的控件保持顶部对齐
        file_layout.setAlignment(Qt.AlignTop)
        
        file_group.setLayout(file_layout)

        # 关键：强制 QGroupBox 的高度只适应内容，不随窗口纵向拉伸
        file_group.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

        # --- 2. 操作模式与参数区（全部水平排一行） ---
        param_group = QGroupBox("2. 操作模式与参数")
        param_layout = QHBoxLayout()
        param_layout.setSpacing(10)

        PARAM_H = 32   # 参数区所有控件统一高度

        param_layout.addWidget(QLabel("处理模式:"))
        self.combo_mode = QComboBox()
        self.combo_mode.addItems([name for _key, name in MODE_SPECS])
        self.combo_mode.setFixedHeight(PARAM_H)
        param_layout.addWidget(self.combo_mode)

        # 轨道管理按钮：仅在该模式下出现，且需要列表里只选中一个文件
        self.btn_track = QPushButton("轨道管理…")
        self.btn_track.setFixedHeight(PARAM_H)
        self.btn_track.setVisible(False)
        self.btn_track.setEnabled(False)
        param_layout.addWidget(self.btn_track)

        # 截取参数
        self.check_start = QCheckBox("从")
        self.check_start.setFixedHeight(PARAM_H)
        self.edit_start = QLineEdit()
        self.edit_start.setPlaceholderText("00:00:00.000")
        self.edit_start.setText("00:00:00.000")
        self._apply_time_validator(self.edit_start)
        self.edit_start.setFixedWidth(132)
        self.edit_start.setFixedHeight(PARAM_H)
        self.check_end = QCheckBox("到")
        self.check_end.setFixedHeight(PARAM_H)
        self.edit_end = QLineEdit()
        self.edit_end.setPlaceholderText("00:00:00.000")
        self.edit_end.setText("00:00:00.000")
        self._apply_time_validator(self.edit_end)
        self.edit_end.setFixedWidth(132)
        self.edit_end.setFixedHeight(PARAM_H)
        # 关键帧对齐（仅在无编码截取中显示）
        self.check_keyframe = QCheckBox("对齐关键帧")
        self.check_keyframe.setChecked(True)
        self.check_keyframe.setFixedHeight(PARAM_H)
        self.check_keyframe.setToolTip(
            "截取起点自动对齐到不超过该时间的前一个关键帧，避免从中间帧起播导致卡顿。\n"
            "实际使用的关键帧时间会写进日志，方便分片后重新拼接。"
        )

        # 智能音频控制开关（仅在极简压缩中显示）
        self.check_smart_audio = QCheckBox("智能音频控制 (源>192k则重编码)")
        self.check_smart_audio.setFixedHeight(PARAM_H)

        # 视频旋转 / 镜像（仅在旋转模式显示）
        self.lbl_rotate = QLabel("旋转:")
        self.lbl_rotate.setFixedHeight(PARAM_H)
        self.combo_rotate = QComboBox()
        self.combo_rotate.addItems(
            ["不旋转", "向左 90°", "向右 90°", "旋转 180°"]
        )
        self.combo_rotate.setFixedHeight(PARAM_H)
        self.combo_rotate.setToolTip(
            "按你在播放器里看到的画面来转：\n"
            "· 画面躺倒、需要逆时针摆正 → 向左 90°\n"
            "· 画面躺倒、需要顺时针摆正 → 向右 90°\n"
            "· 画面整个倒过来 → 旋转 180°\n"
            "角度作用于原始画面（程序会关掉 ffmpeg 的自动旋转），所见即所得。"
        )
        self.check_hflip = QCheckBox("水平镜像")
        self.check_hflip.setFixedHeight(PARAM_H)
        self.check_hflip.setToolTip("左右翻转，画面里的文字会变成镜像")
        self.check_vflip = QCheckBox("垂直镜像")
        self.check_vflip.setFixedHeight(PARAM_H)
        self.check_vflip.setToolTip("上下翻转，配合「不旋转」可修正倒装的摄像头画面")

        # --- 新增：CRF 质量输入框 ---
        self.lbl_crf = QLabel("CRF:")
        self.lbl_crf.setFixedHeight(PARAM_H)
        self.spin_crf = QSpinBox()
        self.spin_crf.setRange(18, 35)       # 常用的 CRF 范围
        self.spin_crf.setValue(23)           # 默认 23
        self.spin_crf.setFixedHeight(PARAM_H)
        self.spin_crf.setFixedWidth(60)

        # --- 新增：硬件加速复选框 ---
        self.check_nvenc = QCheckBox("Nvidia 硬编")
        self.check_nvenc.setFixedHeight(PARAM_H)
        self.check_nvenc.setEnabled(False)   # 初始禁用，检测到才启用

        self.check_qsv = QCheckBox("Intel 硬编")
        self.check_qsv.setFixedHeight(PARAM_H)
        self.check_qsv.setEnabled(False)     # 初始禁用，检测到才启用

        # 字幕参数
        self.lbl_sub = QLabel("字幕文件:")
        self.lbl_sub.setFixedHeight(PARAM_H)
        self.edit_sub = DropSubtitleEdit()
        self.edit_sub.setReadOnly(True)
        self.edit_sub.setMinimumWidth(200)
        self.edit_sub.setFixedHeight(PARAM_H)
        self.btn_select_sub = QPushButton("选择字幕...")
        self.btn_select_sub.setFixedHeight(PARAM_H)

        # 全部加入同一行
        param_layout.addWidget(self.check_start)
        param_layout.addWidget(self.edit_start)
        param_layout.addWidget(self.check_end)
        param_layout.addWidget(self.edit_end)
        param_layout.addWidget(self.check_keyframe)
        param_layout.addWidget(self.lbl_sub)
        param_layout.addWidget(self.edit_sub, stretch=1)
        param_layout.addWidget(self.btn_select_sub)
        param_layout.addWidget(self.check_smart_audio)
        param_layout.addWidget(self.lbl_rotate)
        param_layout.addWidget(self.combo_rotate)
        param_layout.addWidget(self.check_hflip)
        param_layout.addWidget(self.check_vflip)
        param_layout.addWidget(self.lbl_crf)
        param_layout.addWidget(self.spin_crf)
        param_layout.addWidget(self.check_nvenc)
        param_layout.addWidget(self.check_qsv)

        param_layout.addStretch()

        param_group.setLayout(param_layout)

        # --- 3. 输出设置区 ---
        out_group = QGroupBox("3. 输出设置")
        out_layout = QVBoxLayout()

        dir_layout = QHBoxLayout()
        self.check_same_dir = QCheckBox("输出到源文件所在目录")
        self.check_same_dir.setChecked(True)
        self.edit_out_dir = QLineEdit()
        self.edit_out_dir.setPlaceholderText("选择输出目录...")
        self.edit_out_dir.setEnabled(False)
        self.btn_select_out_dir = QPushButton("浏览...")
        self.btn_select_out_dir.setEnabled(False)

        dir_layout.addWidget(self.check_same_dir)
        dir_layout.addWidget(self.edit_out_dir, stretch=1)
        dir_layout.addWidget(self.btn_select_out_dir)
        out_layout.addLayout(dir_layout)

        name_layout = QHBoxLayout()
        name_layout.addWidget(QLabel("输出文件名后缀:"))
        self.edit_suffix = QLineEdit("_processed")
        self.edit_suffix.setMaximumWidth(200)
        name_layout.addWidget(self.edit_suffix)
        name_layout.addStretch()
        out_layout.addLayout(name_layout)

        out_group.setLayout(out_layout)

        # --- 4. 执行与日志区（两个按钮同行各半） ---
        run_group = QGroupBox("4. 执行与日志")
        run_layout = QVBoxLayout()

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)

        self.btn_run = QPushButton("开始批量处理")
        self.btn_run.setObjectName("primaryButton")
        self.btn_run.setFixedHeight(40)

        # --- 新增：暂停和停止按钮 ---
        self.btn_pause = QPushButton("⏸ 暂停")
        self.btn_pause.setFixedHeight(40)
        self.btn_pause.setEnabled(False)  # 初始禁用

        self.btn_stop = QPushButton("⏹ 停止")
        self.btn_stop.setFixedHeight(40)
        self.btn_stop.setObjectName("dangerButton")   # 红色警示
        self.btn_stop.setEnabled(False)
        # ---------------------------

        self.btn_open_out = QPushButton("📂 打开输出文件夹")
        self.btn_open_out.setFixedHeight(40)

        # 四个按钮同一行
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.btn_run, stretch=2)
        btn_row.addWidget(self.btn_pause, stretch=1)
        btn_row.addWidget(self.btn_stop, stretch=1)
        btn_row.addWidget(self.btn_open_out, stretch=2)

        self.log_text = LogView(self.log_writer)
        self.log_text.setReadOnly(True)
        self.log_text.setPlaceholderText("执行日志将显示在这里...")
        self.log_text.setMinimumHeight(224)

        # 任务完成后自动关机：空闲时也能勾选（可提前勾好再开始），本轮结束即自动取消
        self.check_auto_shutdown = QCheckBox("任务完成后自动关机（60 秒倒计时，可取消）")
        self.check_auto_shutdown.setToolTip(
            "勾选后，这一轮任务跑完会执行 shutdown /s /t 60：\n"
            "· Windows 会先弹出系统提示，60 秒后才真正关机\n"
            "· 期间可在收尾弹窗点「取消关机」，或命令行执行 shutdown /a 撤销\n"
            "· 手动停止、关闭程序、或一个任务都没跑时不会关机\n"
            "· 任务若一直暂停着，不会触发（恢复并跑完才会计时）\n"
            "· 只对当前这一轮有效，跑完自动取消勾选"
        )

        run_layout.addWidget(self.progress_bar)
        run_layout.addLayout(btn_row)
        run_layout.addWidget(self.log_text)
        run_layout.addWidget(self.check_auto_shutdown)
        run_group.setLayout(run_layout)

        # 添加到主布局
        main_layout.addWidget(file_group, stretch=0)
        main_layout.addWidget(param_group, stretch=0)
        main_layout.addWidget(out_group, stretch=0)
        main_layout.addWidget(run_group, stretch=1)

        # --- 信号连接 ---
        self.btn_add_files.clicked.connect(self.add_files)
        self.btn_remove_selected.clicked.connect(self.remove_selected)
        self.btn_clear_files.clicked.connect(self.clear_files)
        self.btn_media_info.clicked.connect(self.show_media_info)
        self.combo_mode.currentIndexChanged.connect(self.update_mode_params)
        self.btn_select_sub.clicked.connect(self.select_subtitle)
        self.check_same_dir.stateChanged.connect(self.toggle_out_dir)
        self.btn_select_out_dir.clicked.connect(self.select_out_dir)
        self.file_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.file_list.customContextMenuRequested.connect(self._show_file_menu)
        self.btn_run.clicked.connect(self.start_processing)
        self.btn_open_out.clicked.connect(self.open_output_folder)
        self.file_list.itemSelectionChanged.connect(self.on_file_selection_changed)
        self.btn_add_folder.clicked.connect(self.add_folder)
        self.file_list.files_dropped.connect(self._on_files_dropped)
        self.edit_sub.file_dropped.connect(self._on_subtitle_dropped)
        self.btn_scan_overhead.clicked.connect(self.scan_overhead)
        self.btn_pause.clicked.connect(self.toggle_pause)
        self.btn_stop.clicked.connect(self.stop_processing)
        self.btn_track.clicked.connect(self.open_track_dialog)
        # 硬件加速互斥逻辑
        self.check_nvenc.stateChanged.connect(self.on_nvenc_toggled)
        self.check_qsv.stateChanged.connect(self.on_qsv_toggled)

        # 初始更新参数显示
        self.update_mode_params(0)

    def _init_tray(self):
        """托盘图标：关闭窗口只是最小化到托盘，右键「退出」才真正结束进程

        任务完成后的提示优先走这里的系统气泡（Win10 以上按通知样式呈现），
        比模态弹窗更适合「挂机跑完后回来看一眼」的场景。
        """
        icon = QIcon(resource_path("app.ico"))
        self.setWindowIcon(icon)
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("FFmpeg GUI 批量处理工具")

        menu = QMenu(self)
        style_menu(menu)
        menu.addAction("显示主窗口").triggered.connect(self._show_window)
        menu.addAction("打开输出文件夹").triggered.connect(self.open_output_folder)
        menu.addSeparator()
        menu.addAction("退出").triggered.connect(self._quit_from_tray)
        self.tray.setContextMenu(menu)

        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(self._show_window)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        else:
            self.tray = None

        # 系统关机 / 注销时放行，避免「关闭即最小化」把系统卡在关机界面
        app = QApplication.instance()
        if app is not None:
            app.commitDataRequest.connect(self._on_session_ending)

    def _on_session_ending(self, manager):
        self._system_shutdown = True
        self._quit_requested = True

    def _show_window(self):
        """从托盘恢复窗口（最小化状态下也要能拉回前台）"""
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_window()

    def _quit_from_tray(self):
        """托盘菜单的「退出」：走真正的关闭流程（处理中会二次确认）"""
        self._quit_requested = True
        self.close()

    def _notify(self, title, body, level=None, msecs=8000):
        """弹一条系统托盘气泡；托盘不可用时返回 False，由调用方回退到弹窗"""
        if self.tray is None or not self.tray.isVisible():
            return False
        if not QSystemTrayIcon.supportsMessages():
            return False
        self.tray.showMessage(
            title, body, level or QSystemTrayIcon.Information, msecs
        )
        return True

    def check_env(self):
        """检查 FFmpeg 环境"""
        if not self.ffmpeg_path:
            self.log_text.append("❌ 未检测到 ffmpeg：系统 PATH 中找不到 ffmpeg.exe")
            self.log_text.append("   请安装 FFmpeg，并把 bin 目录加入系统环境变量 PATH，然后重启本程序。")
            self.log_text.append("   验证方法：命令行执行 ffmpeg -version\n")
        else:
            self.log_text.append(f"✅ 已检测到 FFmpeg: {self.ffmpeg_path}")
            if self.ffprobe_path:
                self.log_text.append(f"✅ 已检测到 ffprobe: {self.ffprobe_path}")
            else:
                self.log_text.append(
                    "⚠️ 未检测到 ffprobe：媒体信息、时长读取、冗余度扫描将不可用。"
                )
            self.log_text.append(
                "提示：无编码模式（截取、封装、提取）速度极快；压缩与旋转需要重编码，较慢。\n"
            )
            self.log_text.append(
                "提示：可以直接把媒体文件/文件夹拖入列表，把字幕文件拖入字幕框。\n"
            )
            # -fps_mode 支持情况在后台查好，避免点「开始批量处理」时现起子进程卡界面
            threading.Thread(
                target=warm_up_fps_mode, args=(self.ffmpeg_path,), daemon=True
            ).start()

    def on_nvenc_toggled(self, state):
        """勾选 N卡 时，取消勾选 Intel"""
        if state == Qt.Checked:
            self.check_qsv.setChecked(False)

    def on_qsv_toggled(self, state):
        """勾选 Intel 时，取消勾选 N卡"""
        if state == Qt.Checked:
            self.check_nvenc.setChecked(False)

    def detect_hardware_accel(self):
        """启动时后台检测硬件加速支持情况，检测结果通过信号回主线程更新界面"""
        if not self.ffmpeg_path:
            return
        self._hw_worker = HardwareDetectWorker(self.ffmpeg_path)
        self._hw_worker.result_signal.connect(self._on_hw_detected)
        self._hw_worker.start()

    def _on_hw_detected(self, has_nvenc, has_qsv, error):
        if error:
            self.log_text.append(f"⚠️ 硬件加速检测失败: {error}")
            return
        self._has_nvenc = bool(has_nvenc)
        self._has_qsv = bool(has_qsv)
        self._refresh_ui_state()   # 检测回来时若正在跑任务，保持禁用

        msg = "🔍 硬件加速检测: "
        if has_nvenc:
            msg += "[Nvidia NVENC 支持] "
        if has_qsv:
            msg += "[Intel QSV 支持] "
        if not has_nvenc and not has_qsv:
            msg += "未检测到支持的硬编硬件，将默认使用 CPU 软编。"
        self.log_text.append(msg)

    def _mode_key(self, mode_text=None):
        """当前处理模式的稳定内部 key（避免依赖中文显示名做子串判断）"""
        if mode_text is None:
            mode_text = self.combo_mode.currentText()
        return MODE_KEY_BY_NAME.get(mode_text, "")

    def update_mode_params(self, index):
        mode_key = self._mode_key()
        # 每个模式独立记忆 CRF：离开时保存当前值，进入时恢复上次值 / 模式默认值
        old_key = self._crf_mode_key
        if old_key in MODE_CRF_DEFAULTS:
            self._crf_by_mode[old_key] = self.spin_crf.value()
        self._crf_mode_key = mode_key
        if mode_key in MODE_CRF_DEFAULTS:
            value = self._crf_by_mode.setdefault(
                mode_key, MODE_CRF_DEFAULTS[mode_key]
            )
            if self.spin_crf.value() != value:
                self.spin_crf.setValue(value)

        # 切换模式后，之前的 bpp 筛选结果不再适用
        self._reset_smart_state()

        # 隐藏所有动态参数 (加入新增的控件)
        for w in [
            self.check_start, self.edit_start, self.check_end, self.edit_end,
            self.lbl_sub, self.edit_sub, self.btn_select_sub,
            self.check_smart_audio, self.lbl_crf, self.spin_crf,
            self.check_nvenc, self.check_qsv, self.btn_track, self.check_keyframe,
            self.lbl_rotate, self.combo_rotate, self.check_hflip, self.check_vflip,
        ]:
            w.hide()

        if mode_key == "cut":
            self.check_start.show()
            self.edit_start.show()
            self.check_end.show()
            self.edit_end.show()
            self.check_keyframe.show()
        elif mode_key == "subtitle":
            self.lbl_sub.show()
            self.edit_sub.show()
            self.btn_select_sub.show()
        elif mode_key == "track":
            self._update_track_button_state()
        elif mode_key in ("compress", "smart"):
            self.check_smart_audio.show()
            self.lbl_crf.show()
            self.spin_crf.show()
            self.check_nvenc.show()
            self.check_qsv.show()
        elif mode_key == "rotate":
            self.lbl_rotate.show()
            self.combo_rotate.show()
            self.check_hflip.show()
            self.check_vflip.show()
            self.lbl_crf.show()
            self.spin_crf.show()
            self.check_nvenc.show()
            self.check_qsv.show()

        # 显示/隐藏不改变可用性，但控件重排后统一再刷一遍（初始化也走这里）
        self._refresh_ui_state()

    def _refresh_ui_state(self):
        """按当前状态统一刷新控件可用性（唯一的 setEnabled 入口）

        - 主流程（关键帧查询 / HDR 扫描 / bpp 扫描 / 编码）进行中：锁改动类操作、
          模式与参数区；列表本身保持可浏览，仅禁止拖入
        - 独立后台任务（媒体信息、冗余度扫描）只锁各自按钮，不阻塞其它操作
        - 列表为空 / 没有选中时，对应的列表操作直接灰掉
        - 自动关机勾选不锁：运行中也可以随时改
        """
        idle = not self._busy
        count = self.file_list.count()
        has_sel = bool(self.file_list.selectedItems())

        # 列表本身不禁用：编码期间仍可滚动、查看、右键打开源文件；
        # 只禁掉会改动列表的操作，拖入另由 drop_allowed 挡住
        self.file_list.drop_allowed = idle
        self.btn_add_files.setEnabled(idle)
        self.btn_add_folder.setEnabled(idle)
        self.btn_remove_selected.setEnabled(idle and has_sel)
        self.btn_clear_files.setEnabled(idle and count > 0)
        self.btn_media_info.setEnabled(
            idle and count > 0 and not self._media_info_running
        )
        self.btn_scan_overhead.setEnabled(
            idle and count > 0 and not self._overhead_running
        )

        self.combo_mode.setEnabled(idle)
        for w in (
            self.check_start, self.edit_start, self.check_end, self.edit_end,
            self.check_keyframe, self.edit_sub, self.btn_select_sub,
            self.check_smart_audio, self.spin_crf,
            self.combo_rotate, self.check_hflip, self.check_vflip,
            self.check_same_dir, self.edit_suffix,
        ):
            w.setEnabled(idle)
        # 硬编选项还要看硬件是否支持；运行中即使支持也不给改
        self.check_nvenc.setEnabled(idle and self._has_nvenc)
        self.check_qsv.setEnabled(idle and self._has_qsv)
        # 输出目录：勾了「同源目录」就不需要手填
        manual_out = idle and not self.check_same_dir.isChecked()
        self.edit_out_dir.setEnabled(manual_out)
        self.btn_select_out_dir.setEnabled(manual_out)

        self._update_track_button_state()

    def _update_track_button_state(self):
        """轨道管理按钮：只在该模式下显示，且列表里只选中一个文件时才可点击"""
        if self._mode_key() != "track":
            self.btn_track.setVisible(False)
            return

        self.btn_track.setVisible(True)
        selected = self.file_list.selectedItems()
        has_one = len(selected) == 1 and not self._busy
        self.btn_track.setEnabled(has_one)

        if len(selected) != 1:
            self.btn_track.setText("轨道管理…")
            self.btn_track.setToolTip("请先在列表里只选中一个文件")
            return

        key = norm_key(selected[0].text())
        configured = len(self._track_plans)
        if key in self._track_plans:
            self.btn_track.setText("轨道管理…（已配置）")
            tip = "已配置保留方案，改完记得点「开始批量处理」"
        else:
            self.btn_track.setText("轨道管理…")
            tip = "选择要保留的音轨 / 字幕轨"
        if configured:
            tip += "\n本列表已配置 {} 个文件，点「开始批量处理」会一起执行".format(configured)
        self.btn_track.setToolTip(tip)

    def _file_item(self, path):
        """按路径在文件列表里找到对应条目（找不到返回 None）"""
        key = norm_key(path)
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if norm_key(item.text()) == key:
                return item
        return None

    def _mark_track_item(self, item):
        """刷新列表项的轨道配置标记（不改 item.text()，列表文本就是文件路径）"""
        if item is None:
            return
        path = item.text()
        plan = self._track_plans.get(norm_key(path))
        if not plan:
            item.setData(Qt.UserRole, None)
            item.setData(Qt.BackgroundRole, None)
            item.setToolTip("")
            return
        summary = "已配置轨道管理：保留 {} 条轨道（音频 {} / 字幕 {}）".format(
            len(plan.get("keep") or []),
            len(plan.get("keep_audio") or []),
            len(plan.get("keep_sub") or []),
        )
        item.setData(Qt.UserRole, summary)
        item.setData(Qt.BackgroundRole, QColor("#E6F2FB"))
        item.setToolTip(path + "\n" + summary)

    def open_track_dialog(self):
        selected = self.file_list.selectedItems()
        if len(selected) != 1:
            QMessageBox.information(self, "提示", "请先在列表里只选中一个文件。")
            return

        file_path = selected[0].text()
        dlg = TrackDialog(self, file_path, self.ffprobe_path)
        if dlg.exec_() == QDialog.Accepted and dlg.plan:
            key = norm_key(file_path)
            self._track_plans[key] = dlg.plan
            item = self._file_item(file_path)
            self._mark_track_item(item)
            self.log_text.append(
                f"🎛 轨道管理：{os.path.basename(file_path)} 已配置保留 "
                f"{len(dlg.plan['keep'])} 条轨道（本列表共 {len(self._track_plans)} 个已配置），"
                "点击「开始批量处理」执行无编码重封装。"
            )
            self._update_track_button_state()

    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择媒体文件", "",
            f"{build_ext_filter('媒体文件', MEDIA_EXTS)};;所有文件 (*)",
        )
        if files:
            self._add_files_to_list(files)

    def _on_files_dropped(self, files):
        """处理从外部拖入到列表的媒体文件"""
        # 列表虽已被禁用，拖拽仍可能绕过状态锁，这里兜底
        if self._busy:
            self.log_text.append("⏳ 正在处理任务，暂时不能往列表里添加文件")
            return
        added = self._add_files_to_list(files)
        if added > 0:
            self.log_text.append(f"📥 拖入添加了 {added} 个文件")
        else:
            self.log_text.append("📥 拖入的文件已在列表中")

    def _on_subtitle_dropped(self, path):
        """处理从外部拖入的字幕文件"""
        if self._busy:
            return
        self.log_text.append(f"📥 已选择字幕: {os.path.basename(path)}")

    def add_folder(self):
        """选择文件夹，递归扫描其中所有媒体文件并加入列表"""
        folder = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if not folder:
            return

        # 直接复用模块级 MEDIA_EXTS：字幕文件不属于媒体，不进列表
        found = []
        for root, dirs, names in os.walk(folder):
            dirs.sort()
            for name in sorted(names):
                if os.path.splitext(name)[1].lower() in MEDIA_EXTS:
                    found.append(os.path.join(root, name))

        if not found:
            QMessageBox.information(self, "提示", "所选文件夹中没有找到媒体文件")
            return

        added = self._add_files_to_list(found)
        self.log_text.append(f"📂 从文件夹「{os.path.basename(folder)}」中添加了 {added} 个文件")

    def _add_files_to_list(self, files):
        """把文件去重后加入 file_list，返回实际新增数量"""
        existing = {
            norm_key(self.file_list.item(i).text())
            for i in range(self.file_list.count())
        }
        added = 0
        self.file_list.setUpdatesEnabled(False)
        try:
            for f in files:
                f = os.path.normpath(f)
                key = norm_key(f)
                if key not in existing:
                    self.file_list.addItem(f)
                    existing.add(key)
                    added += 1
        finally:
            self.file_list.setUpdatesEnabled(True)

        if added > 0:
            self._reset_smart_state()
            if not self.file_list.selectedItems():
                self.file_list.setCurrentRow(0)

        self._refresh_ui_state()
        return added

    def show_media_info(self):
        """用 ffprobe 展示媒体信息（后台线程，避免卡 UI）"""
        if self._busy:
            return
        # 优先处理选中项；若无选中，只查最后一个文件（避免扫描整个列表）
        selected = self.file_list.selectedItems()
        if selected:
            files = [item.text() for item in selected]
        elif self.file_list.count() > 0:
            files = [self.file_list.item(self.file_list.count() - 1).text()]
        else:
            QMessageBox.warning(self, "提示", "请先添加媒体文件")
            return

        # 防止重复点击
        if hasattr(self, "_media_info_worker") and self._media_info_worker is not None:
            if self._media_info_worker.isRunning():
                QMessageBox.information(self, "提示", "媒体信息查询正在进行中，请稍候...")
                return

        self._media_info_running = True
        self._refresh_ui_state()
        self.log_text.append("\n⏳ 正在读取媒体信息，请稍候...")

        self._media_info_worker = MediaInfoWorker(self.ffprobe_path, files)
        self._media_info_worker.info_signal.connect(self.append_log)
        self._media_info_worker.finished_signal.connect(self._on_media_info_finished)
        self._media_info_worker.start()

    def _on_media_info_finished(self):
        # 不直接 setEnabled(True)：查询期间可能进入了主流程或列表被清空，
        # 统一走 _refresh_ui_state 按当前状态决定
        self._media_info_running = False
        self._refresh_ui_state()

    def _cancel_duration_probe(self):
        self._duration_timer.stop()
        self._pending_duration_path = ""
        self._duration_token += 1

    def _show_file_menu(self, pos):
        """列表文件右键菜单：打开源文件 / 在资源管理器中定位"""
        item = self.file_list.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.file_list.setCurrentItem(item)

        path = item.text()
        exists = os.path.isfile(path)
        folder = os.path.dirname(path)

        menu = QMenu(self.file_list)
        style_menu(menu)
        act_open = menu.addAction("打开文件")
        act_dir = menu.addAction("打开文件所在文件夹")
        act_open.setEnabled(exists)
        act_dir.setEnabled(bool(folder) and os.path.isdir(folder))
        if not exists:
            menu.addSeparator()
            menu.addAction("源文件不存在").setEnabled(False)

        chosen = menu.exec_(self.file_list.viewport().mapToGlobal(pos))
        if chosen is act_open:
            try:
                os.startfile(path)
            except OSError as e:
                QMessageBox.warning(self, "无法打开文件", "{}".format(e))
        elif chosen is act_dir:
            reveal_in_explorer(path)

    def on_file_selection_changed(self):
        self._refresh_ui_state()
        self._cancel_duration_probe()
        # 编码期间浏览列表不查时长，避免平白多起 ffprobe 子进程
        if self._busy:
            return

        selected = self.file_list.selectedItems()
        if len(selected) != 1:
            return

        self._pending_duration_path = selected[0].text()
        self._duration_timer.start()

    def _start_duration_probe(self):
        path = self._pending_duration_path
        if not path:
            return
        token = self._duration_token
        worker = DurationWorker(self.ffprobe_path, path)
        self._duration_workers.add(worker)
        worker.result_signal.connect(
            lambda fp, dur, size, t=token: self._on_duration_ready(fp, dur, size, t)
        )
        worker.finished.connect(lambda w=worker: self._duration_workers.discard(w))
        worker.start()

    def _on_duration_ready(self, file_path, duration, size_mb, token):
        # 过期结果直接丢弃
        if token != self._duration_token:
            return
        duration_str = seconds_to_hms(duration, with_ms=False)
        self.log_text.append(
            f"📽️ 已读取时长: {duration_str}（{duration:.2f} 秒），"
            f"文件大小: {size_mb:.2f} MB"
        )

    def _mark_cache_fresh(self, path):
        """记录文件签名；若该路径的源文件已被替换，先作废旧的各类探测缓存"""
        key = norm_key(path)
        meta = file_meta(path)
        if meta is None:
            return
        old = self._cache_meta.get(key)
        if old is not None and old != meta:
            for cache in (
                self._hdr_info, self._audio_compat, self._dims, self._sub_info,
                self._kf_align,
            ):
                cache.pop(key, None)
            self._smart_vfr.discard(key)
            self._track_plans.pop(key, None)
            planned = self._planned_outputs.pop(key, None)
            if planned:
                self._output_notes.pop(norm_key(planned), None)
        self._cache_meta[key] = meta

    def _invalidate_paths(self, paths):
        """移除源文件时清掉按路径缓存的信息，避免同路径换成别的文件后沿用旧结果"""
        for path in paths:
            key = norm_key(path)
            planned = self._planned_outputs.pop(key, None)
            if planned:
                self._output_notes.pop(norm_key(planned), None)
            for cache in (
                self._audio_compat, self._hdr_info, self._dims, self._sub_info,
                self._cache_meta, self._kf_align,
            ):
                cache.pop(key, None)
            self._smart_vfr.discard(key)
            self._track_plans.pop(key, None)

    def remove_selected(self):
        items = list(self.file_list.selectedItems())
        if not items:
            return
        paths = [item.text() for item in items]
        self._cancel_duration_probe()
        for item in items:
            self.file_list.takeItem(self.file_list.row(item))
        self._invalidate_paths(paths)
        self._reset_smart_state()
        self._update_track_button_state()
        self._refresh_ui_state()

    def clear_files(self):
        paths = [
            self.file_list.item(i).text() for i in range(self.file_list.count())
        ]
        self._cancel_duration_probe()
        self.file_list.clear()
        self._invalidate_paths(paths)
        # 清空列表时连同一轮探测的其它缓存一起清掉
        self._audio_compat.clear()
        self._hdr_info.clear()
        self._dims.clear()
        self._sub_info.clear()
        self._cache_meta.clear()
        self._kf_align.clear()
        self._planned_outputs.clear()
        self._output_notes.clear()
        self._track_plans.clear()
        self._reset_smart_state()
        self._update_track_button_state()
        self._refresh_ui_state()

    def select_subtitle(self):
        file, _ = QFileDialog.getOpenFileName(
            self, "选择字幕文件", "", "字幕文件 (*.srt *.ass *.vtt);;所有文件 (*)"
        )
        if file:
            self.edit_sub.setText(file)

    def toggle_out_dir(self, state):
        """切换输出目录方式（可用性统一由 _refresh_ui_state 重新计算）"""
        self._refresh_ui_state()

    def select_out_dir(self):
        dir_path = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if dir_path:
            self.edit_out_dir.setText(dir_path)

    def _build_track_tasks(self, suffix):
        """轨道管理：为列表里所有已配置保留方案的文件生成无编码重封装命令"""
        if not self._track_plans:
            QMessageBox.warning(self, "提示", "请先点击「轨道管理…」选择要保留的轨道。")
            return []

        manual_out = self.edit_out_dir.text().strip()
        if not self.check_same_dir.isChecked() and not manual_out:
            QMessageBox.warning(self, "错误", "请选择输出目录！")
            return []

        tasks = []
        unconfigured = []
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            input_file = item.text()
            key = norm_key(input_file)
            plan = self._track_plans.get(key)
            if not plan:
                unconfigured.append(os.path.basename(input_file))
                continue

            # 配置后源文件被替换/改动时流索引可能已经变了：只跳过这一个，不拖累其它文件
            try:
                if (os.path.getsize(input_file) != plan["size"]
                        or os.path.getmtime(input_file) != plan["mtime"]):
                    self._track_plans.pop(key, None)
                    self._mark_track_item(item)
                    self._skip_notes.append(
                        "⚠️ {}：源文件在配置轨道后被修改，配置已失效，已跳过（请重新配置）".format(
                            os.path.basename(input_file))
                    )
                    continue
            except OSError:
                self._skip_notes.append(
                    "⚠️ {}：源文件无法访问，已跳过".format(os.path.basename(input_file))
                )
                continue

            base_name, ext = os.path.splitext(os.path.basename(input_file))
            if self.check_same_dir.isChecked():
                out_dir = os.path.dirname(input_file)
            else:
                out_dir = manual_out
            output_file = os.path.normpath(os.path.join(out_dir, f"{base_name}{suffix}{ext}"))

            cmd = [self.ffmpeg_path, "-y", "-i", input_file]
            for idx in plan["keep"]:
                cmd.extend(["-map", f"0:{idx}"])
            # MKV 的字体等附件（ASS 字幕依赖）跟着一起保留
            if ext.lower() == ".mkv":
                cmd.extend(["-map", "0:t?"])
            cmd.extend(["-c", "copy", "-map_chapters", "0", "-map_metadata", "0"])
            if plan.get("fix_default_audio"):
                cmd.extend(["-disposition:a:0", "default"])
            if plan.get("fix_default_sub"):
                cmd.extend(["-disposition:s:0", "default"])
            if ext.lower() in (".mp4", ".m4v", ".mov"):
                cmd.extend(["-movflags", "+faststart"])
            cmd.append(output_file)
            tasks.append((cmd, output_file))

        if unconfigured:
            names = "、".join(unconfigured[:5])
            if len(unconfigured) > 5:
                names += " 等 {} 个".format(len(unconfigured))
            self._skip_notes.append("ℹ️ 未配置轨道方案，未参与本次处理：{}".format(names))
        return tasks

    # ---------- 时间输入 ----------
    def _apply_time_validator(self, edit):
        """时间框允许 HH:MM:SS 或 HH:MM:SS.mmm，方便直接粘关键帧时间"""
        edit.setValidator(
            QRegularExpressionValidator(QRegularExpression(TIME_INPUT_RE), edit)
        )
        edit.setToolTip(
            "格式 HH:MM:SS 或 HH:MM:SS.mmm（毫秒可选）\n"
            "例如 00:01:30 或 00:01:27.000；日志里的关键帧时间可直接复制粘贴"
        )
        edit.editingFinished.connect(lambda: self._normalize_time_edit(edit))

    @staticmethod
    def _normalize_time_edit(edit):
        """失焦时把输入整理成统一格式：有毫秒保留，没有就不补"""
        seconds = hms_to_seconds(edit.text())
        if seconds is None:
            return
        edit.setText(seconds_to_hms(seconds, with_ms="." in edit.text()))

    # ---------- 关键帧对齐 ----------
    def _kf_request(self):
        """需要对齐时返回截取起点（秒），否则 None"""
        if self._mode_key() != "cut":
            return None
        if not (self.check_keyframe.isChecked() and self.check_start.isChecked()):
            return None
        text = self.edit_start.text().strip()
        if not text or "_" in text:
            return None
        seconds = hms_to_seconds(text)
        if seconds is None or seconds <= 0:
            return None      # 起点为 0 时本身就是关键帧，不必查询
        return seconds

    def _kf_pending(self, request):
        """还没查过（或请求时间 / 源文件已变化）的文件"""
        pending = []
        for i in range(self.file_list.count()):
            path = self.file_list.item(i).text()
            key = norm_key(path)
            cached = self._kf_align.get(key)
            meta = file_meta(path)
            cached_meta = self._cache_meta.get(key)
            stale = meta is not None and cached_meta != meta
            if (not cached or abs(cached.get("requested", -1) - request) > 0.0005
                    or stale):
                pending.append(path)
        return pending

    def _start_keyframe_scan(self, files, request):
        self._set_list_busy(True)
        self.btn_run.setEnabled(False)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.progress_bar.setRange(0, max(len(files), 1))
        self.progress_bar.setValue(0)
        self.log_text.append("\n🎯 正在查询关键帧：{} 个文件…".format(len(files)))

        worker = KeyframeAlignWorker(self.ffprobe_path, files, request)
        worker.progress_signal.connect(self._on_keyframe_progress)
        worker.finished_signal.connect(self._on_keyframe_scan_finished)
        self.kf_worker = worker
        self.worker = worker        # 复用暂停/停止/关闭确认
        worker.start()

    def _on_keyframe_progress(self, done, total):
        self.progress_bar.setRange(0, max(total, 1))
        self.progress_bar.setValue(done)

    def _on_keyframe_scan_finished(self, results):
        stopped = bool(self.kf_worker and self.kf_worker.is_stopped)
        self._set_list_busy(False)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.btn_run.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        for path, info in results.items():
            key = norm_key(path)
            self._mark_cache_fresh(path)
            self._kf_align[key] = info
            name = os.path.basename(path)
            if info.get("ok"):
                ahead = max(info["requested"] - info["actual"], 0.0)
                self.log_text.append(
                    "   • {}：{} → {}（对齐关键帧，提前 {:.2f} 秒）".format(
                        name, seconds_to_hms(info["requested"]),
                        seconds_to_hms(info["actual"], with_ms=True), ahead,
                    )
                )
            else:
                self.log_text.append(
                    "   • {}：{}，按原始时间截取".format(
                        name, info.get("reason") or "无法对齐"
                    )
                )

        if stopped:
            self.log_text.append("⏹ 关键帧查询已停止，任务未开始。")
            return
        # 查完自动继续生成任务并开跑；保留这段查询日志，不要被清屏冲掉
        self._kf_just_scanned = True
        self.start_processing()

    def _needs_hdr_scan(self):
        """只有重编码模式才需要探动态范围；-c copy 的元数据原样带走，不用管"""
        return self._mode_key() in REENCODE_MODES

    def _start_hdr_scan(self, files):
        """重编码前探一遍动态范围

        HDR 与 SDR 的位深、色彩标记、x265 参数都不同，一批文件里可能混着两种，
        所以逐文件判断，不能整批套一套参数。
        """
        self._set_list_busy(True)
        self.btn_run.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("⏸ 暂停")
        self.btn_stop.setEnabled(True)
        self.progress_bar.setRange(0, len(files))
        self.progress_bar.setValue(0)
        self.log_text.append(f"\n🎨 检测动态范围：{len(files)} 个文件…")

        self.hdr_worker = HDRScanWorker(self.ffprobe_path, files)
        self.hdr_worker.progress_signal.connect(self._on_hdr_scan_progress)
        self.hdr_worker.finished_signal.connect(self._on_hdr_scan_finished)
        self.hdr_worker.log_signal.connect(self.append_log)
        self.worker = self.hdr_worker      # 复用暂停 / 停止 / 关闭确认
        self.hdr_worker.start()

    def _on_hdr_scan_progress(self, done, total):
        self.progress_bar.setValue(done)

    def _on_hdr_scan_finished(self, results):
        self._set_list_busy(False)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setText("⏸ 暂停")
        self.btn_stop.setEnabled(False)
        self.btn_run.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        stopped = self.hdr_worker is not None and self.hdr_worker.is_stopped
        self._hdr_info.update(results)
        if self.hdr_worker is not None:
            # 源文件被替换时旧的关键帧对齐结果作废
            for key, meta in self.hdr_worker.meta.items():
                old_meta = self._cache_meta.get(key)
                if old_meta is not None and old_meta != meta:
                    self._kf_align.pop(key, None)
                    self._smart_vfr.discard(key)
                    planned = self._planned_outputs.pop(key, None)
                    if planned:
                        self._output_notes.pop(norm_key(planned), None)
            # 同一次 ffprobe 得出的音轨兼容性与字幕流，压缩时据此决定 MP4 / MKV 与字幕策略
            self._audio_compat.update(self.hdr_worker.audio_compat)
            self._dims.update(self.hdr_worker.dims)
            self._sub_info.update(self.hdr_worker.sub_info)
            self._cache_meta.update(self.hdr_worker.meta)
        if stopped:
            self.log_text.append("⏹ 动态范围检测已停止，任务未开始。")
            return

        hdr_count = sum(1 for v in results.values() if v.get("hdr"))
        if hdr_count:
            self.log_text.append(
                "🎨 检测完成：{} 个 HDR、{} 个 SDR，输出位深按各自结果处理".format(
                    hdr_count, len(results) - hdr_count)
            )
        else:
            self.log_text.append("🎨 检测完成：全部为 SDR，按常规 8bit 输出")

        # 杜比视界重编码会丢失杜比效果：这里先汇总提示，生成任务时再逐个跳过
        dovi_names = []
        if self.hdr_worker is not None:
            for path in self.hdr_worker.files:
                if is_dovi(results.get(norm_key(path))):
                    dovi_names.append(os.path.basename(path))
        if dovi_names:
            self.log_text.append(
                "🚫 检测到 {} 个杜比视界文件，重编码会丢失杜比效果，已跳过：".format(len(dovi_names))
            )
            for name in dovi_names[:8]:
                self.log_text.append("   • " + name)
            if len(dovi_names) > 8:
                self.log_text.append("   … 另有 {} 个".format(len(dovi_names) - 8))

        # 探完自动继续生成任务并开跑；保留这段探测日志，不要被清屏冲掉
        self._hdr_just_scanned = True
        self.start_processing()

    def _hw_kind(self):
        """当前选择的硬件编码器，没勾任何一项就是 CPU"""
        if self.check_nvenc.isChecked():
            return "nvenc"
        if self.check_qsv.isChecked():
            return "qsv"
        return "cpu"

    def _hdr_of(self, path):
        """取某个文件的动态范围信息，没探测过就按 SDR 处理"""
        return self._hdr_info.get(norm_key(path)) or parse_hdr({})

    def _note_hdr_hw(self, path, hdr):
        """HDR 源配硬编时记一笔，跑起前在日志里统一提示

        master-display / max-cll 是 x265 私有参数，NVENC / QSV 分支传不进去：
        颜色能保留，亮度映射信息会缺，所以只提示、不拦截。
        """
        if not hdr.get("hdr") or self._hw_kind() == "cpu":
            return
        name = os.path.basename(path)
        if name not in self._hdr_hw_files:
            self._hdr_hw_files.append(name)

    def _hevc_video_params(self, crf_val, hdr=None, apple_tag=True):
        """H.265 编码参数：极简压缩、智能压缩、旋转三条路径共用

        hdr 决定位深与色彩标记；apple_tag 只在输出 MP4 时为 True。
        """
        return build_hevc_params(crf_val, hdr, self._hw_kind(), apple_tag)

    def _even_pad(self, path):
        """该文件需要的偶数补齐滤镜；偶数尺寸返回 None，没探测过按需补处理"""
        w, h = self._dims.get(norm_key(path), (0, 0))
        return even_pad_filter(w, h)

    def _rotate_filters(self, path):
        """旋转 / 镜像的滤镜链：先转，再翻转，最后给奇数尺寸补 1px 黑边

        H.265 yuv420p 要求宽高都是偶数。pad 放在最后，补在右侧/底部；
        源尺寸已经是偶数时不挂 pad。
        """
        filters = []
        choice = self.combo_rotate.currentIndex()
        if choice == 1:
            filters.append("transpose=2")                    # 向左 90°（逆时针）
        elif choice == 2:
            filters.append("transpose=1")                    # 向右 90°（顺时针）
        elif choice == 3:
            filters.append("transpose=2,transpose=2")        # 180°
        if self.check_hflip.isChecked():
            filters.append("hflip")
        if self.check_vflip.isChecked():
            filters.append("vflip")
        pad = self._even_pad(path)
        if pad:
            filters.append(pad)
        return filters

    @staticmethod
    def _containers_for_rotate(src_ext):
        """旋转模式的输出容器：跟随源，保证字幕能原样复制

        MP4 装不进 ass / PGS，但 MP4 源里能存在的字幕本来就是 MP4 容得下的格式，
        所以 -c:s copy 不会失败；MKV 源则什么字幕都能装。
        """
        ext = (src_ext or "").lower()
        if ext in (".mp4", ".m4v", ".mov"):
            return ext
        return ".mkv"

    def _encoder_label(self):
        """当前实际使用的编码器名称，写日志用"""
        if self.check_nvenc.isChecked():
            return "Nvidia NVENC (hevc_nvenc)"
        if self.check_qsv.isChecked():
            return "Intel QSV (hevc_qsv)"
        return "CPU (libx265)"

    def _reset_smart_state(self):
        """列表或处理模式变化后，bpp 筛选结果与 VFR 名单都作废"""
        self._smart_scanned = False
        self._smart_vfr = set()

    def _compression_stream_args(self, input_file, out_ext):
        """压缩模式的显式流映射与字幕策略，返回 (参数列表, 需要写日志的提示)

        - 视频只取第一条正片轨（排除封面图那种 attached_pic）
        - 音频全部保留
        - MKV：全部字幕原样 copy
        - MP4：只保留可转 mov_text 的文本字幕并显式转 mov_text；位图 / 不支持的跳过并提示
        """
        key = norm_key(input_file)
        subs = self._sub_info.get(key, []) or []
        name = os.path.basename(input_file)
        if out_ext == ".mkv":
            return (
                ["-map", "0:V:0", "-map", "0:a?", "-map", "0:s?", "-c:s", "copy"],
                [],
            )

        text_subs = []
        skipped = []
        for sub in subs:
            codec = (sub.get("codec") or "").lower()
            idx = sub.get("index")
            if idx is not None and codec in MOV_TEXT_SOURCE_CODECS:
                text_subs.append(sub)
            else:
                skipped.append(sub)

        args = ["-map", "0:V:0", "-map", "0:a?"]
        for sub in text_subs:
            args.extend(["-map", "0:{}".format(sub["index"])])
        if text_subs:
            args.extend(["-c:s", "mov_text"])

        notes = []
        if skipped:
            notes.append(
                "ℹ️ {}：{} 条位图/不支持的字幕无法装入 MP4，已跳过"
                "（如需保留请先将源文件转为 MKV）".format(name, len(skipped))
            )
        if any((s.get("codec") or "").lower() in ("ass", "ssa") for s in text_subs):
            notes.append(
                "ℹ️ {}：ASS/SSA 字幕在 MP4 中转为 mov_text，特效样式会丢失".format(name)
            )
        return args, notes

    def _build_smart_tasks(self, suffix, crf_val):
        """智能压缩：按极简压缩的 CPU 参数生成任务（列表已由 bpp 筛选）"""
        if not self._smart_scanned:
            QMessageBox.warning(
                self, "提示", "请先点击「开始批量处理」完成 bpp 检测与筛选。"
            )
            return []
        if self.file_list.count() == 0:
            QMessageBox.warning(self, "提示", "列表中没有文件，请先检测并选择要压缩的项目。")
            return []

        tasks = []
        for i in range(self.file_list.count()):
            input_file = self.file_list.item(i).text()
            base_name, _ = os.path.splitext(os.path.basename(input_file))
            out_dir = self._output_dir_for(input_file)
            if not out_dir:
                QMessageBox.warning(self, "错误", "请选择输出目录！")
                return []

            # 音频只能原样复制：装不进 MP4 就改输出 MKV 兜底，不去重编音频
            audio_ok, audio_bad = self._audio_compat.get(
                norm_key(input_file), (True, [])
            )
            out_ext = ".mp4" if audio_ok else ".mkv"
            if not audio_ok:
                note = "ℹ️ {}：音轨 {} 不符合 MP4 规范，改输出 MKV（音频原样保留）".format(
                    os.path.basename(input_file), "、".join(audio_bad)
                )
                if note not in self._container_notes:
                    self._container_notes.append(note)
            output_file = os.path.normpath(
                os.path.join(out_dir, f"{base_name}{suffix}{out_ext}")
            )
            hdr = self._hdr_of(input_file)
            if is_dovi(hdr):
                # 防御：bpp 检测已排除杜比视界，万一列表被改动也不让它进压缩
                self._skip_notes.append(
                    "🚫 {}：{}，重编码会丢失杜比效果，已跳过".format(
                        os.path.basename(input_file), dovi_label(hdr)
                    )
                )
                continue
            self._note_hdr_hw(input_file, hdr)
            cmd = [self.ffmpeg_path, "-y", "-i", input_file]
            stream_args, sub_notes = self._compression_stream_args(input_file, out_ext)
            cmd.extend(stream_args)
            for note in sub_notes:
                if note not in self._container_notes:
                    self._container_notes.append(note)
            pad = self._even_pad(input_file)
            if pad:
                cmd.extend(["-vf", pad])
            cmd.extend(self._hevc_video_params(
                crf_val, hdr, apple_tag=(out_ext == ".mp4")
            ))
            # VFR 源：保留原始时间戳，不补帧也不丢帧（只改编码，不动时间轴）
            # 只读启动时缓存的结果，这里绝不能现起子进程，否则界面会卡住
            if (norm_key(input_file) in self._smart_vfr
                    and _FPS_MODE_SUPPORT.get(self.ffmpeg_path) is True):
                cmd.extend(["-fps_mode", "passthrough"])
            if self.check_smart_audio.isChecked():
                cmd.append("__SMART_AUDIO__")
            else:
                cmd.extend(["-c:a", "copy"])
            if out_ext == ".mp4":
                cmd.extend(["-movflags", "+faststart"])
            cmd.append(output_file)
            tasks.append((cmd, output_file))

        return tasks

    def generate_tasks(self):
        """生成所有执行任务（统一做同名输出去重，并记下实际输出路径）"""
        self._cleanup_temp_files()
        self._output_notes = {}
        self._hdr_hw_files = []
        self._container_notes = []
        self._skip_notes = []
        tasks = self._build_tasks()
        if not tasks:
            self._cleanup_temp_files()
            return tasks
        return self._dedupe_outputs(tasks)

    def _cleanup_temp_files(self):
        """删除合并模式生成的临时 concat 列表文件"""
        for path in list(self._concat_temp_files):
            try:
                os.remove(path)
            except OSError:
                pass
            finally:
                self._concat_temp_files.discard(path)

    def _dedupe_outputs(self, tasks):
        """同一批任务里输出路径重复时，插入源扩展名区分，避免 -y 互相覆盖"""
        self._run_notes = []
        self._planned_outputs = {}

        def key(path):
            return norm_key(path)

        groups = {}
        for idx, (_cmd, out) in enumerate(tasks):
            groups.setdefault(key(out), []).append(idx)

        used = set(groups)          # 已被占用的输出路径（含未改名的）
        for idxs in groups.values():
            if len(idxs) < 2:
                continue
            for idx in idxs:
                cmd, out = tasks[idx]
                src = FFmpegWorker._input_from_cmd(cmd)
                src_ext = os.path.splitext(src)[1].lstrip(".").lower() or "src"
                base, ext = os.path.splitext(out)
                candidate = "{}_{}{}".format(base, src_ext, ext)
                n = 2
                while key(candidate) in used:
                    candidate = "{}_{}({}){}".format(base, src_ext, n, ext)
                    n += 1
                used.add(key(candidate))
                note = self._output_notes.pop(norm_key(out), None)
                cmd[-1] = candidate
                if note:
                    self._output_notes[norm_key(candidate)] = note
                tasks[idx] = (cmd, candidate)
                self._run_notes.append(
                    "⚠️ {} 与其它文件输出同名，已改名：{}".format(
                        os.path.basename(src), os.path.basename(candidate)
                    )
                )

        for cmd, out in tasks:
            src = FFmpegWorker._input_from_cmd(cmd)
            if src:
                self._planned_outputs[norm_key(src)] = out
        return tasks

    def _build_tasks(self):
        """按当前模式生成任务列表"""
        tasks = []
        mode_key = self._mode_key()
        suffix = self.edit_suffix.text().strip()

        # 提前获取用户设置的 CRF 值
        crf_val = str(self.spin_crf.value())

        # ============ 特例：轨道管理（单文件，删除指定音轨/字幕轨） ============
        if mode_key == "track":
            return self._build_track_tasks(suffix)

        # ============ 智能压缩：列表已由 bpp 筛选，CPU H.265 ============
        if mode_key == "smart":
            return self._build_smart_tasks(suffix, crf_val)

        # ============ 特例：无编码合并视频 ============
        if mode_key == "merge":
            if self.file_list.count() < 2:
                QMessageBox.warning(self, "错误", "合并视频至少需要两个文件！")
                return []

            first_file = self.file_list.item(0).text()
            base_name, ext = os.path.splitext(os.path.basename(first_file))

            if self.check_same_dir.isChecked():
                out_dir = os.path.dirname(first_file)
            else:
                out_dir = self.edit_out_dir.text().strip()
                if not out_dir:
                    QMessageBox.warning(self, "错误", "请选择输出目录！")
                    return []

            out_name = f"{base_name}{suffix}{ext}"
            output_file = os.path.normpath(os.path.join(out_dir, out_name))

            try:
                tmp = tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix="ffmpeg_concat_",
                    suffix=".txt", delete=False,
                )
                with tmp:
                    for i in range(self.file_list.count()):
                        file_path = self.file_list.item(i).text()
                        escaped = file_path.replace("'", "'\\''")
                        tmp.write(f"file '{escaped}'\n")
                list_file = tmp.name
            except OSError as e:
                QMessageBox.warning(
                    self, "错误", "无法创建合并用的临时列表文件：{}".format(e)
                )
                return []
            self._concat_temp_files.add(list_file)

            cmd = [
                self.ffmpeg_path, "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", list_file,
                "-c", "copy",
                output_file
            ]
            tasks.append((cmd, output_file))
            return tasks

        # ============ 常规模式：逐个文件处理 ============
        for i in range(self.file_list.count()):
            input_file = self.file_list.item(i).text()

            # 杜比视界：重编码会丢失 DOVI 配置与动态元数据，直接跳过不生成任务
            if mode_key in ("compress", "rotate"):
                hdr = self._hdr_of(input_file)
                if is_dovi(hdr):
                    self._skip_notes.append(
                        "🚫 {}：{}，重编码会丢失杜比效果，已跳过".format(
                            os.path.basename(input_file), dovi_label(hdr)
                        )
                    )
                    continue

            base_name, ext = os.path.splitext(os.path.basename(input_file))

            # 确定输出目录
            if self.check_same_dir.isChecked():
                out_dir = os.path.dirname(input_file)
            else:
                out_dir = self.edit_out_dir.text().strip()
                if not out_dir:
                    QMessageBox.warning(self, "错误", "请选择输出目录！")
                    return []

            # 确定输出文件名
            if mode_key == "extract":
                out_name = f"{base_name}{suffix}.mka"  # 提取音频，默认使用 .mka
            elif mode_key == "rotate":
                # 容器跟随源：MKV 能装任何字幕，MP4 源里的字幕本来就适合 MP4
                out_name = f"{base_name}{suffix}{self._containers_for_rotate(ext)}"
            elif mode_key == "compress":
                # 极简压缩：默认 MP4，音轨装不进 MP4 就改 MKV（音频仍原样复制）
                audio_ok, _bad = self._audio_compat.get(
                    norm_key(input_file), (True, [])
                )
                out_name = f"{base_name}{suffix}{'.mp4' if audio_ok else '.mkv'}"
            else:
                out_name = f"{base_name}{suffix}{ext}"

            output_file = os.path.normpath(os.path.join(out_dir, out_name))

            # 构建命令
            cmd = [self.ffmpeg_path, "-y"]

            if mode_key == "cut":
                start_text = self.edit_start.text().strip()
                end_text = self.edit_end.text().strip()
                start_s = hms_to_seconds(start_text) if self.check_start.isChecked() else None
                end_s = hms_to_seconds(end_text) if self.check_end.isChecked() else None

                info = self._kf_align.get(norm_key(input_file)) if start_s is not None else None
                aligned = info["actual"] if (info and info.get("ok")) else None

                if aligned is None:
                    # 没有对齐结果：沿用输出定位（-i 必须在 -ss 前）
                    cmd = [self.ffmpeg_path, "-y", "-i", input_file]
                    if start_s is not None:
                        cmd.extend(["-ss", "{:.3f}".format(start_s)])
                    if end_s is not None:
                        cmd.extend(["-to", "{:.3f}".format(end_s)])
                else:
                    # 已对齐：用输入定位，-ss 放在 -i 前，从关键帧起播
                    cmd = [self.ffmpeg_path, "-y",
                           "-ss", "{:.3f}".format(aligned), "-i", input_file]
                    if end_s is not None:
                        duration = end_s - aligned
                        if duration <= 0.05:      # 起止填反或几乎相等时兜底
                            duration = max(start_s - aligned, 0.5)
                        cmd.extend(["-t", "{:.3f}".format(duration)])
                    self._output_notes[norm_key(output_file)] = (
                        "请求 {} → 使用 {}（提前 {:.2f} 秒）".format(
                            seconds_to_hms(start_s),
                            seconds_to_hms(aligned, with_ms=True),
                            max(start_s - aligned, 0.0),
                        )
                    )

                cmd.extend(["-c", "copy", "-avoid_negative_ts", "make_zero", output_file])

            elif mode_key == "subtitle":
                sub_file = self.edit_sub.text().strip()
                if not sub_file:
                    QMessageBox.warning(self, "错误", "请选择字幕文件！")
                    return []

                ext_lower = ext.lower()
                sub_codec = SUB_CODEC_BY_EXT.get(ext_lower)

                # 容器不支持字幕：直接拦下，避免 ffmpeg 报难懂的错误
                if not sub_codec:
                    QMessageBox.warning(
                        self, "容器不支持字幕封装",
                        f"「{ext_lower}」容器无法封装文字字幕。\n\n"
                        f"文件：{os.path.basename(input_file)}\n\n"
                        "请使用 MP4 / MKV 格式的源文件；"
                        "可先用「极简压缩 (H.265)」统一格式后再处理。",
                    )
                    return []

                # 位图字幕只能原样复制进 MKV，转不成 MP4 的文字字幕
                sub_ext = os.path.splitext(sub_file)[1].lower()
                if sub_ext in BITMAP_SUB_EXTS and sub_codec != "copy":
                    QMessageBox.warning(
                        self, "位图字幕不支持",
                        "位图字幕（.sub / .sup / .idx）只能原样封装进 MKV，"
                        "无法转换为 MP4 的文字字幕。\n\n"
                        "请改用 MKV 源文件，或换一份文字字幕（.srt / .ass / .vtt）。",
                    )
                    return []

                # 保留源文件原有字幕轨；新字幕作为第一条字幕轨插入并设为默认
                cmd.extend([
                    "-i", input_file, "-i", sub_file,
                    "-map", "0:v:0", "-map", "0:a?",
                    "-map", "1:s:0", "-map", "0:s?",
                    "-c:v", "copy", "-c:a", "copy", "-c:s", "copy",
                ])
                if sub_codec != "copy":
                    cmd.extend(["-c:s:0", sub_codec])
                cmd.extend(["-disposition:s:0", "default"])

                if ext_lower in (".mp4", ".m4v", ".mov"):
                    cmd.extend(["-movflags", "+faststart"])
                cmd.append(output_file)

            elif mode_key == "extract":
                cmd.extend(["-i", input_file, "-vn", "-c:a", "copy", output_file])

            elif mode_key == "repair":
                cmd.extend(["-i", input_file, "-c", "copy"])
                # 只有输出是 mp4 时，faststart 才有意义（把 moov 移到文件头）
                if ext.lower() == ".mp4":
                    cmd.extend(["-movflags", "+faststart"])
                cmd.append(output_file)

            elif mode_key == "compress":
                hdr = self._hdr_of(input_file)
                self._note_hdr_hw(input_file, hdr)
                # 音频只能原样复制：装不进 MP4 就改输出 MKV 兜底，不去重编音频
                audio_ok, audio_bad = self._audio_compat.get(
                    norm_key(input_file), (True, [])
                )
                out_ext = ".mp4" if audio_ok else ".mkv"
                if not audio_ok:
                    note = "ℹ️ {}：音轨 {} 不符合 MP4 规范，改输出 MKV（音频原样保留）".format(
                        os.path.basename(input_file), "、".join(audio_bad)
                    )
                    if note not in self._container_notes:
                        self._container_notes.append(note)
                cmd.extend(["-i", input_file])
                stream_args, sub_notes = self._compression_stream_args(input_file, out_ext)
                cmd.extend(stream_args)
                for note in sub_notes:
                    if note not in self._container_notes:
                        self._container_notes.append(note)

                pad = self._even_pad(input_file)
                if pad:
                    cmd.extend(["-vf", pad])

                # 视频编码器与参数（与智能压缩共用同一套）
                cmd.extend(self._hevc_video_params(
                    crf_val, hdr, apple_tag=(out_ext == ".mp4")
                ))

                # 智能音频控制（按每条音轨的码率分别决定 copy / AAC 192k）
                if self.check_smart_audio.isChecked():
                    cmd.append("__SMART_AUDIO__")
                else:
                    cmd.extend(["-c:a", "copy"])

                # 添加 faststart 加快移动端/网页加载（MKV 不适用）
                if out_ext == ".mp4":
                    cmd.extend(["-movflags", "+faststart"])
                cmd.append(output_file)

            elif mode_key == "rotate":
                hdr = self._hdr_of(input_file)
                self._note_hdr_hw(input_file, hdr)
                out_ext = self._containers_for_rotate(ext)

                # -noautorotate 是这套参数的地基：用户选的角度必须作用在他看到的
                # 那一帧上。ffmpeg 默认会先按源文件的旋转矩阵自转一次，不关掉的话
                # 源 90° + 手动 90° 会变成 180°，白白转过头。
                cmd = [self.ffmpeg_path, "-y", "-noautorotate", "-i", input_file]

                # 只处理主视频轨（0:V 避开封面图那种 attached_pic 轨），音频 / 字幕全留
                cmd.extend(["-map", "0:V:0", "-map", "0:a?", "-map", "0:s?"])
                if out_ext == ".mkv":
                    # MKV 的字体附件是 ASS 字幕的依赖，不带过去字幕会换字体、错位
                    cmd.extend(["-map", "0:t?"])

                filters = self._rotate_filters(input_file)
                if filters:
                    cmd.extend(["-vf", ",".join(filters)])
                cmd.extend(self._hevc_video_params(
                    crf_val, hdr, apple_tag=(out_ext != ".mkv")
                ))
                # 旋转不动音频，直接复制；字幕原样复制，不做格式转换
                cmd.extend(["-c:a", "copy", "-c:s", "copy"])
                if out_ext == ".mp4":
                    cmd.extend(["-movflags", "+faststart"])
                cmd.append(output_file)

            tasks.append((cmd, output_file))

        return tasks

    def start_processing(self):
        # 环境检查：没有 ffmpeg 直接拦住，不进入任务生成
        if not self.ffmpeg_path:
            self.log_text.append("❌ 未检测到 ffmpeg，任务已取消。")
            QMessageBox.critical(
                self, "找不到 FFmpeg",
                "未在系统 PATH 中检测到 ffmpeg.exe，无法执行任务。\n\n"
                "请先安装 FFmpeg，并把 bin 目录加入系统环境变量 PATH，"
                "然后重新启动本程序。\n\n"
                "验证方法：在命令行执行 ffmpeg -version",
            )
            return

        if self.file_list.count() == 0:
            QMessageBox.warning(self, "提示", "请先添加需要处理的文件！")
            return

        # 后缀检查：后缀留空会导致输出文件与源文件同名，-y 会直接覆盖源文件
        if not self.edit_suffix.text().strip():
            QMessageBox.warning(
                self, "后缀不能为空",
                "输出文件名后缀不能为空！\n\n"
                "后缀用于区分输出文件和源文件，留空时输出文件会与源文件同名，"
                "处理过程将直接覆盖源文件（且不可恢复）。\n\n"
                "请填写后缀后再开始处理，例如：_processed",
            )
            self.edit_suffix.setFocus()
            self.edit_suffix.selectAll()
            return

        # 无编码截取 + 对齐关键帧：先把起点对齐到前一个关键帧再生成任务
        kf_request = self._kf_request()
        if kf_request is not None:
            if self.kf_worker is not None and self.kf_worker.isRunning():
                self.log_text.append("🎯 关键帧查询正在进行中，请稍候…")
                return
            pending = self._kf_pending(kf_request)
            if pending:
                self._start_keyframe_scan(pending, kf_request)
                return

        # 智能压缩：第一次点击先做 bpp 检测（同一次 ffprobe 顺带读出动态范围、
        # 音轨兼容性），筛选完成后再次点击才真正压缩。放在 HDR 检测前面，
        # 避免同一批文件先跑一遍 HDR 扫描、再跑一遍 bpp 扫描。
        if self._mode_key() == "smart" and not self._smart_scanned:
            self.start_smart_scan()
            return

        # 重编码模式：HDR 与 SDR 的参数不同，先逐文件探一遍动态范围
        if self._needs_hdr_scan():
            if self.hdr_worker is not None and self.hdr_worker.isRunning():
                self.log_text.append("🎨 HDR 检测正在进行中，请稍候…")
                return
            pending = []
            for i in range(self.file_list.count()):
                p = self.file_list.item(i).text()
                key = norm_key(p)
                meta = file_meta(p)
                stale = meta is not None and self._cache_meta.get(key) != meta
                if (key not in self._hdr_info
                        or key not in self._audio_compat
                        or key not in self._sub_info
                        or stale):
                    pending.append(p)
            if pending:
                self._start_hdr_scan(pending)
                return

        tasks = self.generate_tasks()
        if not tasks:
            # 全部被跳过（例如都是杜比视界）时把原因写进日志，不让界面无声结束
            for note in self._skip_notes:
                self.log_text.append(note)
            return

        # 输出文件已存在时先确认：-y 会直接覆盖，不提示容易把上一批成品吃掉
        existing = [out for _cmd, out in tasks if os.path.exists(out)]
        if existing:
            preview = "\n".join("  • " + os.path.basename(p) for p in existing[:6])
            if len(existing) > 6:
                preview += "\n  … 另有 {} 个".format(len(existing) - 6)
            box = QMessageBox(self)
            box.setWindowTitle("输出文件已存在")
            box.setIcon(QMessageBox.Warning)
            box.setText("有 {} 个输出文件已经存在。".format(len(existing)))
            box.setInformativeText(
                preview + "\n\n继续处理会覆盖这些文件（原有内容不可恢复）。是否继续？"
            )
            btn_overwrite = box.addButton("覆盖并继续", QMessageBox.DestructiveRole)
            box.addButton("取消", QMessageBox.RejectRole)
            box.exec_()
            if box.clickedButton() is not btn_overwrite:
                self.log_text.append("已取消：输出文件已存在，未做任何修改。")
                self._cleanup_temp_files()
                return
            self._run_notes.append(
                "⚠️ 已确认覆盖 {} 个已存在的输出文件。".format(len(existing))
            )

        self._set_list_busy(True)
        self.btn_run.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("⏸ 暂停")
        self.btn_stop.setEnabled(True)
        
        self.progress_bar.setValue(0)
        if self._kf_just_scanned or self._hdr_just_scanned:
            # 关键帧查询 / 动态范围检测刚跑过，保留那段日志
            self._kf_just_scanned = False
            self._hdr_just_scanned = False
            self.log_text.append("")
        else:
            self.log_text.clear()
        self.log_text.append(f"准备处理 {len(tasks)} 个文件...\n")
        for note in self._run_notes:
            self.log_text.append(note)
        for note in self._container_notes:
            self.log_text.append(note)
        for note in self._skip_notes:
            self.log_text.append(note)
        if self._hdr_hw_files:
            self.log_text.append(
                "⚠️ 源为 HDR，硬编不写入亮度映射信息（master-display），建议优先 CPU："
            )
            for name in self._hdr_hw_files[:8]:
                self.log_text.append("   • " + name)
            if len(self._hdr_hw_files) > 8:
                self.log_text.append(
                    "   … 另有 {} 个".format(len(self._hdr_hw_files) - 8)
                )
        self.log_subtitle_hint()

        self.worker = FFmpegWorker(tasks, self._output_notes)
        self.worker.progress_signal.connect(self.update_progress)
        self.worker.log_signal.connect(self.append_log)
        self.worker.finished_signal.connect(self.processing_finished)
        self.worker.start()

    def start_smart_scan(self):
        """智能压缩第一步：后台检测 bpp"""
        files = [self.file_list.item(i).text() for i in range(self.file_list.count())]
        if not files:
            return

        self._set_list_busy(True)
        self.btn_run.setEnabled(False)
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("⏸ 暂停")
        self.btn_stop.setEnabled(True)
        self.progress_bar.setRange(0, len(files))
        self.progress_bar.setValue(0)
        self.log_text.append(f"\n🔍 开始 bpp 检测：{len(files)} 个文件…")

        self.scan_worker = SmartScanWorker(self.ffprobe_path, files)
        self.scan_worker.progress_signal.connect(self._on_scan_progress)
        self.scan_worker.finished_signal.connect(self._on_scan_finished)
        self.worker = self.scan_worker   # 复用暂停 / 停止 / 关闭确认
        self.scan_worker.start()

    def _set_list_busy(self, busy):
        """主流程（扫描/编码）进行中：锁住列表、模式与参数区，避免边跑边改导致状态错位

        只改状态标志，具体控件可用性统一由 _refresh_ui_state 计算。
        """
        self._busy = bool(busy)
        self._refresh_ui_state()

    def _on_scan_progress(self, done, total):
        self.progress_bar.setValue(done)

    def _on_scan_finished(self, results, cancelled):
        self._set_list_busy(False)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setText("⏸ 暂停")
        self.btn_stop.setEnabled(False)
        self.btn_run.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        if cancelled:
            self.log_text.append("⏹ bpp 检测已取消，列表保持不变。")
            return
        if not results:
            self.log_text.append("⚠️ 没有可用的检测结果。")
            return

        self._log_scan_report(results)

        # 检测时已经读过色彩 / 尺寸 / 字幕信息，存下来给压缩用，避免再跑一遍 ffprobe
        for r in results:
            key = norm_key(r["path"])
            meta = file_meta(r["path"])
            old_meta = self._cache_meta.get(key)
            if meta is not None and old_meta is not None and old_meta != meta:
                self._kf_align.pop(key, None)
                self._smart_vfr.discard(key)
                planned = self._planned_outputs.pop(key, None)
                if planned:
                    self._output_notes.pop(norm_key(planned), None)
            self._hdr_info[key] = r.get("hdr") or parse_hdr({})
            self._dims[key] = (r.get("width", 0), r.get("height", 0))
            self._sub_info[key] = list(r.get("subs") or [])
            if meta is not None:
                self._cache_meta[key] = meta

        crf_now = self.spin_crf.value()
        dlg = SmartScanDialog(
            results, self,
            ffmpeg_path=self.ffmpeg_path,
            ffprobe_path=self.ffprobe_path,
            crf=crf_now,
            log_sink=self.append_log,
            video_params=self._hevc_video_params(crf_now),
            encoder_label=self._encoder_label(),
            # 试压必须和正式压缩同参数；HDR 文件位深不同，按文件现算
            params_factory=lambda hdr, c=crf_now: self._hevc_video_params(c, hdr),
        )
        if dlg.exec_() != QDialog.Accepted:
            self.log_text.append("已取消筛选，列表保持不变。")
            return

        chosen = dlg.selected_files()
        if not chosen:
            return

        skipped = sum(1 for r in results if r["verdict"] == "skip")
        dovi_n = sum(1 for r in results if r["verdict"] == "dovi")
        trialed = sum(1 for r in results if r.get("trial") and r["trial"].get("ok"))

        # 记下哪些文件是 VFR，压缩时对它们保留原始时间戳
        vfr_paths = {norm_key(r["path"]) for r in results if r.get("vfr")}

        self.file_list.clear()
        self._add_files_to_list(chosen)
        # 列表已被筛选结果替换，不在新列表里的轨道配置一并清掉
        chosen_keys = {norm_key(path) for path in chosen}
        for key in list(self._track_plans):
            if key not in chosen_keys:
                self._track_plans.pop(key, None)
        self._smart_scanned = True
        self._smart_vfr = vfr_paths
        # 音轨兼容结果同样来自刚才那次 ffprobe，压缩时直接据此决定 MP4 / MKV
        self._audio_compat.update({
            norm_key(r["path"]): (
                r.get("audio_ok", True), list(r.get("audio_bad") or [])
            )
            for r in results
        })
        dovi_part = "，杜比视界 {} 个".format(dovi_n) if dovi_n else ""
        self.log_text.append(
            "✅ 已用 {} 个文件替换列表（跳过 {} 个{}，源文件保持原位），"
            "点击「开始批量处理」开始压缩。".format(len(chosen), skipped, dovi_part)
        )
        if trialed:
            self.log_text.append("🧪 其中 {} 个文件做过抽样试压，结果见上方清单。".format(trialed))

    def _log_scan_report(self, results):
        ok = [r for r in results if r["verdict"] == "ok"]
        review = [r for r in results if r["verdict"] == "review"]
        vfr = [r for r in results if r["verdict"] == "vfr"]
        dovi = [r for r in results if r["verdict"] == "dovi"]
        skip = [r for r in results if r["verdict"] == "skip"]
        error = [r for r in results if r["verdict"] == "error"]

        self.log_text.append(
            "\n📋 bpp 检测完成：共 {} 个 ｜ 可压 {} ｜ 边缘 {} ｜ 待试压 {} ｜ 跳过 {} ｜ 杜比视界 {} ｜ 失败 {}".format(
                len(results), len(ok), len(review), len(vfr), len(skip),
                len(dovi), len(error)
            )
        )

        def fmt(r):
            if r["ok"]:
                tag = "  [VFR]" if r.get("vfr") else ""
                if r["verdict"] == "dovi":
                    tag += "  [{} → 跳过]".format(dovi_label(r.get("hdr") or {}))
                elif (r.get("hdr") or {}).get("hdr"):
                    tag += "  [{}]".format(r["hdr"].get("label", "HDR"))
                if r.get("audio_bad"):
                    tag += "  [音轨 {} → 改输出 MKV]".format("、".join(r["audio_bad"]))
                return (
                    "  • {}  bpp {:.4f}  {} {}×{} {:.2f}fps{}  {:.2f} Mbps".format(
                        r["path"], r["bpp"], r["codec"], r["width"],
                        r["height"], r["fps"], tag, r["bitrate"] / 1e6,
                    )
                )
            return "  • {}  检测失败：{}".format(r["path"], r["reason"])

        for title, group in (
            ("✅ 可压", ok), ("⚠️ 边缘", review),
            ("🔬 待试压（VFR，bpp 仅供参考）", vfr),
            ("🚫 杜比视界（重编码会丢失杜比效果，已跳过）", dovi),
            ("⏭ 跳过", skip), ("❌ 失败", error),
        ):
            if not group:
                continue
            self.log_text.append(title + "：")
            for r in group:
                self.log_text.append(fmt(r))

    def log_subtitle_hint(self):
        """字幕封装到 MP4 时提示样式丢失（只写日志，不打断批量任务）"""
        if self._mode_key() != "subtitle":
            return

        sub_ext = os.path.splitext(self.edit_sub.text().strip())[1].lower()
        if sub_ext not in (".ass", ".ssa"):
            return

        exts = set()
        for i in range(self.file_list.count()):
            exts.add(os.path.splitext(self.file_list.item(i).text())[1].lower())

        if exts & {".mp4", ".m4v", ".mov"}:
            self.log_text.append(
                "⚠️ 提示：MP4 容器使用 mov_text 封装字幕，ASS/SSA 的字体、位置、颜色等"
                "特效样式会丢失；如需保留特效，请将源文件转为 MKV 后再封装。\n"
            )

    def update_progress(self, current, total):
        percentage = int((current / total) * 100)
        self.progress_bar.setValue(percentage)

    def append_log(self, text):
        # 贴底跟随 / 原地不动、以及 3000 行截断，都由 LogView.append 统一处理
        self.log_text.append(text)

    def schedule_shutdown(self, seconds=60):
        """安排关机（延迟 seconds 秒，期间可用 shutdown /a 撤销）"""
        try:
            result = subprocess.run(
                ["shutdown", "/s", "/t", str(int(seconds))],
                creationflags=0x08000000,   # CREATE_NO_WINDOW：打包成无控制台版时不闪黑框
                check=False,
            )
        except Exception as e:
            self.log_text.append(f"❌ 无法安排自动关机：{e}")
            return False
        if result.returncode != 0:
            self.log_text.append(f"❌ 自动关机未能安排（shutdown 返回码 {result.returncode}）")
            return False
        return True

    def cancel_shutdown(self):
        """撤销已安排的关机"""
        try:
            result = subprocess.run(
                ["shutdown", "/a"], creationflags=0x08000000, check=False
            )
        except Exception as e:
            self.log_text.append(f"❌ 取消关机失败：{e}")
            return False
        # 1116 = 当前没有待处理的关机，属于正常情况
        if result.returncode not in (0, 1116):
            self.log_text.append(f"❌ 取消关机失败（返回码 {result.returncode}）")
            return False
        self.log_text.append("✅ 已取消自动关机。")
        return True

    def processing_finished(self, results=None):
        self._cleanup_temp_files()
        # 解锁与按钮恢复必须放在 _closing 早退之前，否则关闭流程会漏掉解锁
        self._set_list_busy(False)
        self.btn_run.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setText("⏸ 暂停")
        self.btn_stop.setEnabled(False)
        if self._closing:
            # 关闭流程中不再弹收尾对话框
            return
        results = results or []
        ok_items = [r for r in results if r.get("ok")]
        retried_items = [r for r in ok_items if r.get("retried")]
        stopped_items = [r for r in results if r.get("stopped")]
        failed = [r for r in results if not r.get("ok") and not r.get("stopped")]
        planned = len(getattr(getattr(self, "worker", None), "tasks", []) or [])
        not_run = max(planned - len(results), 0)

        # ---- 处理汇总 ----
        self.log_text.append("\n" + "=" * 52)
        self.log_text.append("📊 处理汇总")
        self.log_text.append("=" * 52)
        summary = (
            f"计划 {planned} 个 ｜ ✅ 成功 {len(ok_items)} 个 ｜ ❌ 失败 {len(failed)} 个"
        )
        if retried_items:
            summary += f" ｜ 🔁 重试成功 {len(retried_items)} 个"
        if stopped_items:
            summary += f" ｜ ⏹ 中止 {len(stopped_items)} 个"
        if not_run:
            summary += f" ｜ 未执行 {not_run} 个"
        self.log_text.append(summary)

        if failed:
            self.log_text.append("\n失败清单：")
            for r in failed:
                name = os.path.basename(r["output"])
                attempts = r.get("attempts") or 1
                if r.get("error"):
                    detail = r["error"]
                else:
                    detail = f"返回码 {describe_return_code(r.get('code'))}"
                if attempts > 1:
                    detail += f"，已自动重试 {attempts - 1} 次"
                self.log_text.append(f"  • {name}：{detail}")

        if stopped_items:
            self.log_text.append("\n已中止：")
            for r in stopped_items:
                self.log_text.append(f"  • {os.path.basename(r['output'])}")

        # 关键帧对齐明细：把视频剪成多段再拼接时，需要这些实际切点
        kf_lines = []
        for r in ok_items:
            note = self._output_notes.get(norm_key(r.get("output", "")))
            if note:
                kf_lines.append("  • {}：🎯 {}".format(os.path.basename(r["output"]), note))
        if kf_lines:
            self.log_text.append("\n🎯 关键帧对齐明细：")
            for line in kf_lines:
                self.log_text.append(line)

        if failed:
            self.log_text.append("\n⚠️ 批量处理结束（存在失败的任务，详见上方清单）。")
        elif stopped_items or not_run:
            self.log_text.append("\n⏹ 批量处理已中止，剩余任务未执行。")
        else:
            self.log_text.append("\n🎉 全部任务处理完成！")

        # ---- 自动关机：只在本轮真跑过任务、且没被手动中止时执行；一次性 ----
        armed = self.check_auto_shutdown.isChecked()
        shutdown_scheduled = False
        if armed:
            self.check_auto_shutdown.setChecked(False)   # 不把状态带到下一轮
            if not results:
                self.log_text.append("⏻ 本轮没有执行任何任务，自动关机未触发。")
            elif stopped_items or not_run:
                self.log_text.append("⏹ 任务被中止，自动关机未触发。")
            elif self.schedule_shutdown(60):
                shutdown_scheduled = True
                self.log_text.append(
                    "⏻ 已安排 60 秒后自动关机"
                    "（取消：点下方「取消关机」按钮，或命令行执行 shutdown /a）"
                )

        # ---- 结束提示：没排关机时用托盘通知替代弹窗，排了关机则弹窗 + 通知 ----
        retry_note = (
            f"其中 {len(retried_items)} 个文件经自动重试后成功。" if retried_items else ""
        )

        if failed:
            note_title = "处理结束（有失败）"
            note_level = QSystemTrayIcon.Warning
            note_body = "成功 {} 个，失败 {} 个，详情见日志".format(
                len(ok_items), len(failed)
            )
            dlg_title, dlg_icon = "处理结束（有失败）", QMessageBox.Warning
            dlg_text = "批量处理结束：成功 {} 个，失败 {} 个。".format(
                len(ok_items), len(failed)
            )
            dlg_info = (
                retry_note + "失败原因见日志，失败产生的半成品已自动清理。"
                "是否打开输出文件夹？"
            )
        elif stopped_items or not_run:
            note_title = "处理已中止"
            note_level = QSystemTrayIcon.Information
            note_body = "完成 {} 个，中止 {} 个，未执行 {} 个".format(
                len(ok_items), len(stopped_items), not_run
            )
            dlg_title, dlg_icon = "已中止", QMessageBox.Information
            dlg_text = "批量处理已中止：完成 {} 个，中止 {} 个，未执行 {} 个。".format(
                len(ok_items), len(stopped_items), not_run
            )
            dlg_info = retry_note + "是否打开输出文件夹？"
        else:
            note_title = "处理完成"
            note_level = QSystemTrayIcon.Information
            note_body = "共完成 {} 个任务".format(len(ok_items))
            dlg_title, dlg_icon = "完成", QMessageBox.Information
            dlg_text = "批量处理已结束！"
            dlg_info = retry_note + "共完成 {} 个任务。是否打开输出文件夹？".format(
                len(ok_items)
            )

        if shutdown_scheduled:
            note_body += " ｜ 60 秒后自动关机，点此打开窗口可取消"
            note_level = QSystemTrayIcon.Warning
            dlg_info += "\n\n60 秒后自动关机；还需继续用电脑的话，点「取消关机」。"
            # 用户可能正看着别的窗口，先把主窗口带出来，弹窗才有依附对象
            self._show_window()

        # 排了关机时弹窗必须留（否则取消不了），通知只作补充；
        # 没排关机时通知发得出去就不再弹窗，发不出去才回退到弹窗
        delivered = self._notify(note_title, note_body, note_level, 10000)
        if delivered and not shutdown_scheduled:
            return

        msg = QMessageBox(self)
        msg.setWindowTitle(dlg_title)
        msg.setIcon(dlg_icon)
        msg.setText(dlg_text)
        msg.setInformativeText(dlg_info)
        btn_open = msg.addButton("📂 打开输出文件夹", QMessageBox.AcceptRole)
        msg.addButton("关闭", QMessageBox.RejectRole)
        btn_cancel_shutdown = None
        if shutdown_scheduled:
            btn_cancel_shutdown = msg.addButton("🛑 取消关机", QMessageBox.DestructiveRole)
        msg.exec_()
        clicked = msg.clickedButton()
        if clicked == btn_open:
            self.open_output_folder()
        elif btn_cancel_shutdown is not None and clicked == btn_cancel_shutdown:
            self.cancel_shutdown()

    def toggle_pause(self):
        worker = getattr(self, "worker", None)
        if worker is None or not worker.isRunning():
            return
        if getattr(worker, "is_paused", False):
            if worker.resume_process():
                self.btn_pause.setText("⏸ 暂停")
                self.log_text.append("▶️ 任务已继续")
            return
        if worker.pause_process():
            self.btn_pause.setText("▶️ 继续")
            self.log_text.append("⏸ 任务已暂停")
        else:
            self.log_text.append("⚠️ 当前没有正在运行的编码进程可暂停（任务间隔或正在启动）")

    def stop_processing(self):
        if hasattr(self, "worker") and self.worker.isRunning():
            self.worker.stop_process()
            self.btn_pause.setEnabled(False)
            self.btn_stop.setEnabled(False)
            if isinstance(self.worker, SmartScanWorker):
                self.log_text.append("⏹ 正在取消 bpp 检测...")
            elif isinstance(self.worker, HDRScanWorker):
                self.log_text.append("⏹ 正在取消动态范围检测...")
            elif isinstance(self.worker, KeyframeAlignWorker):
                self.log_text.append("⏹ 正在停止关键帧查询...")
            else:
                self.log_text.append("⏹ 正在停止当前任务并清理半成品...")

    def closeEvent(self, event):
        """关闭窗口 = 最小化到托盘；只有托盘菜单的「退出」才真正结束进程"""
        if self._system_shutdown:
            # 系统正在关机 / 注销，直接放行，不要拦着
            event.accept()
            return

        if not self._quit_requested:
            if self.tray is not None:
                # 有托盘：关闭窗口只是最小化，任务继续在后台跑
                event.ignore()
                self.hide()
                worker = getattr(self, "worker", None)
                if worker is not None and worker.isRunning():
                    self._notify(
                        "任务仍在后台继续",
                        "窗口已最小化到托盘，任务不受影响。右键托盘图标可退出。",
                    )
                else:
                    self._notify(
                        "已最小化到托盘",
                        "右键托盘图标可退出程序，双击图标可恢复窗口。",
                    )
                return
            # 无托盘环境：收进托盘会变成找不到入口的后台进程，按正常退出处理
            self._quit_requested = True

        worker = getattr(self, "worker", None)
        if worker is not None and worker.isRunning():
            self._show_window()          # 确认框需要依附一个可见的父窗口
            box = QMessageBox(self)
            box.setWindowTitle("正在处理")
            box.setIcon(QMessageBox.Warning)
            box.setText("当前还有任务正在处理。")
            if isinstance(worker, (SmartScanWorker, HDRScanWorker)):
                tip = "退出会中止正在进行的扫描检测。\n\n确定要退出吗？"
            elif isinstance(worker, KeyframeAlignWorker):
                tip = "退出会中止正在进行的关键帧查询。\n\n确定要退出吗？"
            else:
                tip = "退出会立即终止 ffmpeg 进程，并清理未完成的半成品文件。\n\n确定要退出吗？"
            box.setInformativeText(tip)
            btn_quit = box.addButton("确认退出", QMessageBox.DestructiveRole)
            box.addButton("取消", QMessageBox.RejectRole)
            box.exec_()
            if box.clickedButton() is not btn_quit:
                self._quit_requested = False
                event.ignore()
                return

            self._closing = True
            self.log_text.append("⏹ 用户关闭程序，正在终止当前任务…")
            worker.stop_process()
            if not worker.wait(5000):
                self.log_text.append("⚠️ 等待 ffmpeg 退出超时，强制结束工作线程。")
                worker.terminate()
                worker.wait(1000)

        # 退出前收尾其它后台线程，避免 QThread 在运行中被析构
        self._shutdown_background_threads()
        self._cleanup_temp_files()

        if self.tray is not None:
            self.tray.hide()
        self.log_text.append("=" * 28 + " 退出 FFmpeg GUI " + "=" * 28)
        event.accept()

    def _shutdown_background_threads(self):
        """退出前等待/终止其它短任务线程（时长读取、硬件检测、媒体信息等）"""
        workers = list(self._duration_workers)
        for attr in ("_hw_worker", "_media_info_worker", "_overhead_worker"):
            w = getattr(self, attr, None)
            if w is not None:
                workers.append(w)
        for w in workers:
            if not w.isRunning():
                continue
            if hasattr(w, "stop_process"):
                w.stop_process()
            if not w.wait(1000):
                w.terminate()
                w.wait(500)
        self._duration_workers.clear()

    def _output_dir_for(self, input_file):
        """按当前输出设置，返回该文件应该输出到哪个目录"""
        if self.check_same_dir.isChecked():
            return os.path.dirname(input_file)
        return self.edit_out_dir.text().strip()

    def _expected_output_path(self, input_file):
        """按当前模式推算该文件处理后应生成的文件路径（仅用于判断是否已处理）"""
        planned = self._planned_outputs.get(norm_key(input_file))
        if planned:
            return planned

        mode_key = self._mode_key()
        suffix = self.edit_suffix.text().strip()

        if mode_key == "merge":
            if self.file_list.count() == 0:
                return ""
            first_file = self.file_list.item(0).text()
            base_name, ext = os.path.splitext(os.path.basename(first_file))
            out_dir = self._output_dir_for(first_file)
        else:
            base_name, ext = os.path.splitext(os.path.basename(input_file))
            out_dir = self._output_dir_for(input_file)
            if mode_key == "extract":
                ext = ".mka"
            elif mode_key == "rotate":
                ext = self._containers_for_rotate(ext)
            elif mode_key in ("compress", "smart"):
                audio_ok, _bad = self._audio_compat.get(
                    norm_key(input_file), (True, [])
                )
                ext = ".mp4" if audio_ok else ".mkv"

        if not out_dir:
            return ""
        return os.path.normpath(os.path.join(out_dir, f"{base_name}{suffix}{ext}"))

    def open_output_folder(self):
        """定位文件：处理过的打开输出目录并选中成品，没处理过的选中源文件"""
        if self.file_list.count() == 0:
            QMessageBox.warning(self, "提示", "列表中没有文件，请先添加媒体文件。")
            return

        selected = self.file_list.selectedItems()
        target = ""
        if selected:
            current = self.file_list.currentItem()
            target = current.text() if current in selected else selected[0].text()

        if target:
            expected = self._expected_output_path(target)

            # 1) 有成品：打开输出目录并选中它
            if expected and os.path.isfile(expected):
                reveal_in_explorer(expected)
                return

            # 2) 还没处理（或成品已删）：定位到源文件本身
            if os.path.isfile(target):
                reveal_in_explorer(target)
                return

            # 3) 源文件和成品都找不到才报错
            QMessageBox.warning(
                self, "文件不存在",
                "源文件和输出文件都不在原位置了。\n\n"
                f"源文件：{target}\n"
                f"输出文件：{expected or '（尚未生成）'}\n\n"
                "可能已被移动、重命名或删除。",
            )
            return

        # 没有选中项时退回"当前输出位置"，只打开目录
        if not self.check_same_dir.isChecked():
            out_dir = self.edit_out_dir.text().strip()
        else:
            out_dir = os.path.dirname(self.file_list.item(0).text())

        if out_dir and os.path.isdir(out_dir):
            os.startfile(out_dir)
        else:
            QMessageBox.warning(self, "提示", "请先添加文件或指定输出目录")

    def scan_overhead(self):
        """扫描列表文件的冗余度"""
        if self._busy:
            return
        if self.file_list.count() == 0:
            QMessageBox.warning(self, "提示", "列表中没有文件，请先添加")
            return

        if hasattr(self, "_overhead_worker") and self._overhead_worker is not None:
            if self._overhead_worker.isRunning():
                QMessageBox.information(self, "提示", "扫描正在进行中，请稍候...")
                return

        # 如果有选中项则只扫选中项，否则扫描整个列表
        selected = self.file_list.selectedItems()
        if selected:
            files = [item.text() for item in selected]
        else:
            files = [self.file_list.item(i).text() for i in range(self.file_list.count())]

        self._overhead_running = True
        self._refresh_ui_state()
        self.log_text.append("\n⏳ 正在扫描文件冗余度，请稍候...")

        self._overhead_worker = OverheadScannerWorker(self.ffprobe_path, files)
        self._overhead_worker.log_signal.connect(self.append_log)
        self._overhead_worker.finished_signal.connect(self._on_overhead_finished)
        self._overhead_worker.start()

    def _on_overhead_finished(self):
        self._overhead_running = False
        self._refresh_ui_state()

if __name__ == "__main__":
    # 先关掉 WER 崩溃弹窗，再启动界面：否则 ffmpeg 崩溃会弹框并卡住整个队列
    suppress_windows_error_dialogs()
    # 必须在创建 QApplication 之前设置，否则高分屏下会被系统拉伸模糊
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)

    # 使用 resource_path 获取正确路径，并且给主窗口也设置一次图标
    icon_path = resource_path("app.ico")
    app.setWindowIcon(QIcon(icon_path))
    
    app.setStyleSheet(build_stylesheet())
    window = MainWindow()
    window.setWindowIcon(QIcon(icon_path))  # 给窗口单独设置一次
    window.show()
    sys.exit(app.exec_())
