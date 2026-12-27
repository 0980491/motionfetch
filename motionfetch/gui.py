"""Qt interface: convert with a draggable crop box and a live preview,
then manage the library (play, link commands, export, delete).

Needs PySide6 (`pipx install 'motionfetch[gui]'`). Everything the GUI does
goes through the same modules as the CLI, so both stay in sync.

Niceties: dark/light theme (persisted), KDE file dialogs when kdialog is
around, and a desktop menu entry that installs itself on first launch.
"""

import io
import os
import shutil
import subprocess
import sys
import time

from PIL import Image, ImageDraw
from PySide6.QtCore import (
    QEventLoop, QLocale, QPoint, QProcess, QRect, QSettings, QSize, Qt, QThread,
    QTimer, Signal,
)
from PySide6.QtGui import (
    QColor, QIcon, QImage, QPainter, QPalette, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from . import (
    convert, dotscreen, export, generators, greet, library, links, player,
)
from .cutout import Cutout

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}

FILE_FILTER = (
    "Videos and images (*.mp4 *.mkv *.webm *.mov *.avi *.m4v "
    "*.gif *.png *.jpg *.jpeg *.webp)"
)

# ── theming ──

PALETTES = {
    "dark": dict(
        base="#1e1e2e", mantle="#181825", surface="#313244",
        surface2="#45475a", text="#cdd6f4", sub="#a6adc8",
        accent="#89b4fa", on_accent="#11111b",
    ),
    "light": dict(
        base="#eff1f5", mantle="#e6e9ef", surface="#ccd0da",
        surface2="#bcc0cc", text="#4c4f69", sub="#6c6f85",
        accent="#1e66f5", on_accent="#ffffff",
    ),
}

QSS = """
QWidget {{ font-size: 13px; }}
QTabWidget::pane {{ border: none; background: {base}; }}
QTabBar {{ qproperty-drawBase: 0; }}
QTabBar::tab {{
    background: transparent; color: {sub};
    padding: 8px 20px; border: none; margin-right: 4px;
}}
QTabBar::tab:selected {{
    color: {accent}; border-bottom: 2px solid {accent}; font-weight: 600;
}}
QPushButton {{
    background: {surface}; border: none; border-radius: 8px;
    padding: 8px 16px;
}}
QPushButton:hover {{ background: {surface2}; }}
QPushButton:disabled {{ color: {sub}; }}
QPushButton#accent {{
    background: {accent}; color: {on_accent}; font-weight: 600;
}}
QPushButton#accent:hover {{ background: {accent}; }}
QPushButton#ghost {{
    background: transparent; border: 1px solid {surface2};
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {mantle}; border: 1px solid {surface};
    border-radius: 8px; padding: 6px 10px;
    selection-background-color: {accent};
    selection-color: {on_accent};
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border: 1px solid {accent};
}}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {mantle}; border: 1px solid {surface};
    selection-background-color: {surface};
}}
QGroupBox {{
    border: 1px solid {surface}; border-radius: 10px;
    margin-top: 12px; padding: 10px 4px 4px 4px; color: {sub};
}}
QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; }}
QListWidget {{
    background: {mantle}; border: 1px solid {surface};
    border-radius: 10px; padding: 6px; outline: none;
}}
QListWidget::item {{ padding: 8px; border-radius: 6px; color: {text}; }}
QListWidget::item:hover {{ background: {surface}; }}
QListWidget::item:selected {{ background: {surface}; color: {accent}; }}
QProgressBar {{
    background: {mantle}; border: none; border-radius: 5px;
    max-height: 10px; text-align: center; color: transparent;
}}
QProgressBar::chunk {{ background: {accent}; border-radius: 5px; }}
QCheckBox::indicator {{
    width: 16px; height: 16px; border-radius: 4px;
    border: 1px solid {surface2}; background: {mantle};
}}
QCheckBox::indicator:checked {{ background: {accent}; }}
QListWidget::indicator {{
    width: 14px; height: 14px; border-radius: 4px;
    border: 1px solid {surface2}; background: {base};
}}
QListWidget::indicator:checked {{ background: {accent}; border-color: {accent}; }}
QLabel#sub {{ color: {sub}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; }}
QScrollBar::handle:vertical {{
    background: {surface2}; border-radius: 5px; min-height: 30px;
}}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
"""


def apply_theme(app, name):
    p = PALETTES[name]
    pal = QPalette()
    roles = {
        QPalette.Window: "base",
        QPalette.WindowText: "text",
        QPalette.Base: "mantle",
        QPalette.AlternateBase: "surface",
        QPalette.Text: "text",
        QPalette.Button: "surface",
        QPalette.ButtonText: "text",
        QPalette.Highlight: "accent",
        QPalette.HighlightedText: "on_accent",
        QPalette.ToolTipBase: "mantle",
        QPalette.ToolTipText: "text",
        QPalette.PlaceholderText: "sub",
    }
    for role, key in roles.items():
        pal.setColor(role, QColor(p[key]))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        pal.setColor(QPalette.Disabled, role, QColor(p["sub"]))
    app.setPalette(pal)
    app.setStyleSheet(QSS.format(**p))


# ── KDE-friendly file dialogs ──


_kdialog_open = False


def _kdialog(argv):
    """Run kdialog; '' means cancelled, None means kdialog unusable.

    Runs through QProcess with a local event loop, NOT subprocess.run:
    blocking the Qt event loop while the dialog sits open makes the
    compositor flag the app as not responding."""
    global _kdialog_open
    if _kdialog_open:
        return ""
    proc = QProcess()
    loop = QEventLoop()
    proc.finished.connect(loop.quit)
    proc.errorOccurred.connect(loop.quit)
    proc.start("kdialog", list(argv))
    if not proc.waitForStarted(3000):
        return None
    _kdialog_open = True
    try:
        loop.exec()
    finally:
        _kdialog_open = False
    if proc.exitCode() != 0 or proc.exitStatus() != QProcess.NormalExit:
        return ""
    return bytes(proc.readAllStandardOutput()).decode().strip()


def pick_open(parent):
    if shutil.which("kdialog"):
        res = _kdialog(
            ["--title", "Open video or image",
             "--getopenfilename", os.path.expanduser("~"), FILE_FILTER]
        )
        if res is not None:
            return res or None
    path, _ = QFileDialog.getOpenFileName(
        parent, "Open video or image", os.path.expanduser("~"),
        FILE_FILTER + ";;All files (*)",
    )
    return path or None


def pick_save(parent, suggested):
    if shutil.which("kdialog"):
        res = _kdialog(
            ["--title", "Export", "--getsavefilename", suggested,
             "GIF or PNG (*.gif *.png)"]
        )
        if res is not None:
            return res or None
    path, _ = QFileDialog.getSaveFileName(
        parent, "Export", suggested, "GIF (*.gif);;PNG (*.png)"
    )
    return path or None


# ── desktop menu entry ──


def _make_icon(path):
    art = generators.logo_art()
    rows, cols = len(art), max(len(line) for line in art)
    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((8, 8, 248, 248), radius=52, fill=(30, 30, 46, 255))
    font = export.find_font(13)
    step_x, step_y = 212 / cols, 200 / rows
    for y, line in enumerate(art):
        for x, ch in enumerate(line):
            if ch != " ":
                draw.text(
                    (24 + x * step_x, 30 + y * step_y), ch,
                    font=font, fill=(137, 180, 250, 255),
                )
    img.save(path)


def ensure_desktop_entry():
    """Install a menu launcher (and icon) on first run; refresh if stale."""
    try:
        apps = os.path.expanduser("~/.local/share/applications")
        icons = os.path.expanduser("~/.local/share/icons/hicolor/256x256/apps")
        os.makedirs(apps, exist_ok=True)
        os.makedirs(icons, exist_ok=True)
        icon_path = os.path.join(icons, "motionfetch.png")
        _make_icon(icon_path)  # cheap; keeps the icon current across updates

        exe = shutil.which("motionfetch-gui")
        if exe:
            exec_line = exe
        else:
            exe = shutil.which("motionfetch")
            exec_line = f"{exe} gui" if exe else \
                f"{sys.executable} -m motionfetch gui"
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=motionfetch\n"
            "Comment=Turn videos and images into terminal animations\n"
            f"Exec={exec_line}\n"
            f"Icon={icon_path}\n"
            "Terminal=false\n"
            "Categories=AudioVideo;Graphics;Utility;\n"
        )
        entry = os.path.join(apps, "motionfetch.desktop")
        try:
            with open(entry) as f:
                if f.read() == content:
                    return icon_path
        except OSError:
            pass
        with open(entry, "w") as f:
            f.write(content)
        return icon_path
    except OSError:
        return None


# ── shared helpers ──


def pil_to_pixmap(img):
    img = img.convert("RGB")
    data = img.tobytes()
    qimg = QImage(
        data, img.width, img.height, img.width * 3, QImage.Format_RGB888
    ).copy()
    return QPixmap.fromImage(qimg)


def grab_source_frame(path):
    """First look at the source: a PIL image to crop against."""
    if os.path.splitext(path)[1].lower() in VIDEO_EXTS:
        for seek in (["-ss", "1"], []):
            out = subprocess.run(
                ["ffmpeg", "-v", "error", *seek, "-i", path, "-frames:v", "1",
                 "-f", "image2pipe", "-c:v", "png", "pipe:1"],
                capture_output=True,
            ).stdout
            if out:
                return Image.open(io.BytesIO(out)).convert("RGB")
        raise convert.ConvertError(f"could not read a frame from {path!r}")
    return Image.open(path).convert("RGB")


def build_meta(frames, params):
    style = params["style"]
    if style == "dot-screen":
        return dotscreen.build_meta(
            frames, params["fps"], params["ppi"],
            os.path.basename(params["path"]), unlit=params["unlit"],
        )
    if style == "image":
        first = frames[0]
        return {
            "mode": "image", "style": style, "fps": params["fps"],
            "width": params["width"],
            "height": max(
                1, round(params["width"] * first.height / first.width * 0.5)
            ),
            "source": os.path.basename(params["path"]),
        }
    return {
        "mode": "color"
        if style in ("blocks", "ascii-color", "dots") else "mono",
        "style": style,
        "fps": params["fps"],
        "width": params["width"],
        "height": len(frames[0]),
        "source": os.path.basename(params["path"]),
    }


class CropView(QWidget):
    """Shows the source (videos play live); drag to draw a crop box, drag
    inside to move it, drag a corner to resize. A one-shot eyedropper mode
    picks the background color to key out."""

    changed = Signal()
    color_picked = Signal(tuple)

    HANDLE = 12

    def __init__(self):
        super().__init__()
        self.setMinimumSize(420, 320)
        self._pix = None
        self._pil = None           # full-res first frame, for the eyedropper
        self._src = QSize(1, 1)
        self._rect = None          # QRect in source pixels, or None = all
        self._mode = None
        self._anchor = QPoint()
        self._picking = False
        self._play = []            # scaled frames of the source, playing
        self._play_i = 0
        self._play_timer = QTimer(self)
        self._play_timer.setTimerType(Qt.PreciseTimer)
        self._play_timer.timeout.connect(self._play_tick)
        self.setCursor(Qt.CrossCursor)

    def set_image(self, pil_img):
        self._src = QSize(pil_img.width, pil_img.height)
        self._pil = pil_img
        self._pix = pil_to_pixmap(pil_img)
        self._rect = None
        self._play = []
        self._play_timer.stop()
        self.update()
        self.changed.emit()

    # ── live source playback ──

    def add_play_frame(self, image, fps):
        self._play.append(QPixmap.fromImage(image))
        if len(self._play) == 1:
            self._play_i = 0
            self._play_timer.start(round(1000 / max(fps, 1)))

    def _play_tick(self):
        if self._play:
            self._play_i = (self._play_i + 1) % len(self._play)
            self.update()

    # ── eyedropper ──

    def start_picking(self):
        if self._pil is not None:
            self._picking = True
            self.setCursor(Qt.PointingHandCursor)

    def clear_crop(self):
        self._rect = None
        self.update()
        self.changed.emit()

    def crop_dict(self):
        if self._rect is None:
            return {}
        r = self._rect
        return {
            "top": str(r.top()),
            "left": str(r.left()),
            "bottom": str(self._src.height() - r.bottom() - 1),
            "right": str(self._src.width() - r.right() - 1),
        }

    def describe(self):
        if self._rect is None:
            return "no crop — drag on the image to select an area"
        r = self._rect
        return f"crop: {r.width()}x{r.height()} at ({r.left()}, {r.top()})"

    # geometry between widget and source coordinates
    def _view(self):
        if not self._pix:
            return 1.0, 0, 0
        scale = min(
            self.width() / self._src.width(), self.height() / self._src.height()
        )
        ox = (self.width() - self._src.width() * scale) / 2
        oy = (self.height() - self._src.height() * scale) / 2
        return scale, ox, oy

    def _to_src(self, pos):
        scale, ox, oy = self._view()
        x = round((pos.x() - ox) / scale)
        y = round((pos.y() - oy) / scale)
        return QPoint(
            max(0, min(x, self._src.width() - 1)),
            max(0, min(y, self._src.height() - 1)),
        )

    def _to_widget(self, rect):
        scale, ox, oy = self._view()
        return QRect(
            int(rect.left() * scale + ox),
            int(rect.top() * scale + oy),
            int(rect.width() * scale),
            int(rect.height() * scale),
        )

    def _corner_at(self, pos):
        if self._rect is None:
            return None
        wr = self._to_widget(self._rect)
        corners = {
            "tl": wr.topLeft(), "tr": wr.topRight(),
            "bl": wr.bottomLeft(), "br": wr.bottomRight(),
        }
        for name, pt in corners.items():
            if (pos - pt).manhattanLength() <= self.HANDLE:
                return name
        return None

    def mousePressEvent(self, ev):
        if not self._pix:
            return
        if self._picking:
            src = self._to_src(ev.position().toPoint())
            self._picking = False
            self.setCursor(Qt.CrossCursor)
            self.color_picked.emit(
                tuple(self._pil.getpixel((src.x(), src.y()))[:3])
            )
            return
        corner = self._corner_at(ev.position().toPoint())
        src = self._to_src(ev.position().toPoint())
        if corner:
            self._mode = corner
        elif self._rect and self._rect.contains(src):
            self._mode = "move"
            self._anchor = src - self._rect.topLeft()
        else:
            self._mode = "new"
            self._rect = QRect(src, src)
        self.update()

    def mouseMoveEvent(self, ev):
        if not self._pix or self._mode is None:
            return
        src = self._to_src(ev.position().toPoint())
        r = self._rect
        if self._mode == "new":
            self._rect = QRect(r.topLeft(), src)
        elif self._mode == "move":
            tl = src - self._anchor
            tl.setX(max(0, min(tl.x(), self._src.width() - r.width())))
            tl.setY(max(0, min(tl.y(), self._src.height() - r.height())))
            self._rect = QRect(tl, r.size())
        elif self._mode == "tl":
            self._rect = QRect(src, r.bottomRight())
        elif self._mode == "tr":
            self._rect = QRect(
                QPoint(r.left(), src.y()), QPoint(src.x(), r.bottom())
            )
        elif self._mode == "bl":
            self._rect = QRect(
                QPoint(src.x(), r.top()), QPoint(r.right(), src.y())
            )
        elif self._mode == "br":
            self._rect = QRect(r.topLeft(), src)
        self.update()
        self.changed.emit()

    def mouseReleaseEvent(self, _ev):
        if self._rect is not None:
            self._rect = self._rect.normalized()
            if self._rect.width() < 8 or self._rect.height() < 8:
                self._rect = None
        self._mode = None
        self.update()
        self.changed.emit()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(17, 17, 27))
        p.drawRoundedRect(self.rect(), 10, 10)
        if not self._pix:
            p.setPen(QColor(140, 140, 160))
            p.drawText(
                self.rect(), Qt.AlignCenter,
                "open a video or image — or drop one here",
            )
            return
        scale, ox, oy = self._view()
        target = QRect(
            int(ox), int(oy),
            int(self._src.width() * scale), int(self._src.height() * scale),
        )
        current = self._play[self._play_i] if self._play else self._pix
        p.drawPixmap(target, current)
        if self._rect is not None:
            wr = self._to_widget(self._rect)
            shade = QColor(0, 0, 0, 140)
            p.setPen(Qt.NoPen)
            p.setBrush(shade)
            for outside in (
                QRect(target.left(), target.top(), target.width(),
                      wr.top() - target.top()),
                QRect(target.left(), wr.bottom(), target.width(),
                      target.bottom() - wr.bottom()),
                QRect(target.left(), wr.top(), wr.left() - target.left(),
                      wr.height()),
                QRect(wr.right(), wr.top(), target.right() - wr.right(),
                      wr.height()),
            ):
                p.drawRect(outside)
            p.setPen(QPen(QColor(137, 180, 250), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(wr)
            p.setBrush(QColor(137, 180, 250))
            for pt in (wr.topLeft(), wr.topRight(), wr.bottomLeft(),
                       wr.bottomRight()):
                p.drawRect(QRect(pt - QPoint(4, 4), QSize(8, 8)))


class SourceLoader(QThread):
    """Streams a low-res copy of the source video so the crop view can
    play the original while you set things up."""

    SECONDS = 7.5  # of loop: plenty for a backdrop
    MAX_FPS = 30   # and this is smooth enough for one

    frame_ready = Signal(QImage, float)

    def __init__(self, path, fps):
        super().__init__()
        self.path = path
        self.fps = min(fps, self.MAX_FPS)
        self.stopped = False

    def run(self):
        try:
            src_w, src_h = convert.probe_video(self.path)
        except convert.ConvertError:
            return
        w = min(src_w, 560)
        h = max(2, round(src_h * w / src_w / 2) * 2)
        cmd = [
            "ffmpeg", "-v", "error", "-i", self.path,
            "-vf", f"fps={self.fps},scale={w}:{h}",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ]
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        try:
            for _ in range(round(self.SECONDS * self.fps)):
                if self.stopped:
                    break
                buf = proc.stdout.read(w * h * 3)
                if len(buf) < w * h * 3:
                    break
                qimg = QImage(buf, w, h, w * 3, QImage.Format_RGB888).copy()
                self.frame_ready.emit(qimg, self.fps)
                time.sleep(0.002)
        finally:
            proc.stdout.close()
            proc.terminate()
            proc.wait()


class ConvertWorker(QThread):
    def _on_frame(self, count):
        self.progress.emit(count)
        time.sleep(0.002)  # keep the UI responsive (GIL)
        return not self.stopped

    progress = Signal(int)
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, params):
        super().__init__()
        self.p = params
        self.stopped = False

    def run(self):
        p = self.p
        try:
            if p["is_video"]:
                frames = []
                gen = convert.video_frames(
                    p["path"], p["width"], p["style"], p["fps"], p["crop"],
                    start=p["start"], duration=p["duration"],
                    max_frames=p["max_frames"], gamma=p["gamma"],
                    invert=p["invert"], key=p["key"], speed=p["speed"],
                )
                for frame in gen:
                    if self.stopped:
                        return
                    frames.append(frame)
                    self.progress.emit(len(frames))
                    time.sleep(0.002)  # keep the UI responsive (GIL)
            else:
                frames = convert.image_frames(
                    p["path"], p["width"], p["style"], p["crop"],
                    gamma=p["gamma"], invert=p["invert"], key=p["key"],
                    fps=p["fps"], speed=p["speed"],
                    max_frames=p["max_frames"], on_frame=self._on_frame,
                )
            if self.stopped:
                return
            if not frames:
                raise convert.ConvertError("conversion produced no frames")
            convert.pad_frames(frames, p["width"])
            self.done.emit(frames)
        except Exception as e:  # surfaced in the UI
            self.failed.emit(str(e))


class RenderWorker(QThread):
    """Renders preview frames to QImages off the UI thread — drawing a few
    dozen frames glyph by glyph is exactly the kind of work that used to
    freeze the window. QImage is thread-safe to build; only the QPixmap
    conversion happens back on the UI side."""

    frame_ready = Signal(int, QImage)

    def __init__(self, token, meta, frames, tint, font_size):
        super().__init__()
        self.token = token
        self.meta = meta
        self.frames = frames
        self.tint = tint
        self.font_size = font_size
        self.stopped = False

    def run(self):
        meta = self.meta
        try:
            if meta.get("mode") == dotscreen.MODE:
                # at its real size, so the density can be judged; only a
                # screen too big for the preview is scaled down
                meta = dotscreen.layout(meta)
                for f in self.frames:
                    if self.stopped:
                        return
                    pic = dotscreen.draw(f, meta)
                    qimg = QImage(
                        pic.tobytes(), pic.width, pic.height,
                        pic.width * 4, QImage.Format_RGBA8888,
                    ).copy()
                    if qimg.width() > 560 or qimg.height() > 380:
                        qimg = qimg.scaled(560, 380, Qt.KeepAspectRatio,
                                           Qt.SmoothTransformation)
                    self.frame_ready.emit(self.token, qimg)
                    time.sleep(0.001)
            elif meta.get("mode") == "image":
                for f in self.frames:
                    if self.stopped:
                        return
                    qimg = QImage()
                    if isinstance(f, (bytes, bytearray)):
                        qimg.loadFromData(bytes(f))
                    else:
                        pic = f.convert("RGBA")  # a removed bg stays removed
                        qimg = QImage(
                            pic.tobytes(), pic.width, pic.height,
                            pic.width * 4, QImage.Format_RGBA8888,
                        ).copy()
                    self.frame_ready.emit(
                        self.token,
                        qimg.scaled(560, 380, Qt.KeepAspectRatio,
                                    Qt.SmoothTransformation),
                    )
                    time.sleep(0.001)  # let the UI breathe (GIL)
            else:
                font = export.find_font(
                    self.font_size,
                    braille=meta.get("style") in ("braille", "dots"),
                )
                cw = max(round(font.getlength("█")), 1)
                ch = max(font.getbbox("█")[3], 1)
                for f in self.frames:
                    if self.stopped:
                        return
                    pil = export.render_frame_image(
                        f, meta, font, cw, ch, self.tint, chrome=False
                    ).convert("RGB")
                    self.frame_ready.emit(
                        self.token,
                        QImage(
                            pil.tobytes(), pil.width, pil.height,
                            pil.width * 3, QImage.Format_RGB888,
                        ).copy(),
                    )
                    time.sleep(0.001)
        except Exception:
            pass  # a broken preview should never take the window down


def preview_frames(fps):
    """About 3 seconds, whatever the rate."""
    return min(max(48, round(3.2 * fps)), 192)


class AnimationView(QLabel):
    """Plays a converted animation. Rendering happens in a worker thread;
    while it runs the label just says so instead of blocking the window."""

    def __init__(self):
        super().__init__()
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumHeight(240)
        self._pixmaps = []
        self._i = 0
        self._fps = 15
        self._token = 0
        self._workers = []
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)

    def show_frames(self, meta, frames, tint=None, font_size=12, limit=None):
        self._token += 1
        self._timer.stop()
        self._pixmaps = []
        self._fps = max(meta.get("fps", 15), 1)
        limit = limit or preview_frames(self._fps)
        self.setText("rendering preview…")
        # superseded workers would otherwise keep rendering frames nobody
        # will show; prune the finished ones here rather than from their own
        # finished signal, where the C++ side may still be winding down
        for old in self._workers:
            old.stopped = True
        self._workers = [w for w in self._workers if not w.isFinished()]
        worker = RenderWorker(
            self._token, meta, frames[:limit], tint, font_size
        )
        worker.frame_ready.connect(self._on_frame)
        self._workers.append(worker)
        worker.start()

    def _on_frame(self, token, image):
        # frames stream in as they render; the loop starts on the first one
        if token != self._token:
            return
        self._pixmaps.append(QPixmap.fromImage(image))
        if len(self._pixmaps) == 1:
            self._i = 0
            self.setPixmap(self._pixmaps[0])
            self._timer.start(round(1000 / self._fps))

    def stop(self):
        self._token += 1
        self._timer.stop()
        self._pixmaps = []
        for worker in self._workers:
            worker.stopped = True
        self.clear()

    def shutdown(self):
        """Ask render workers to stop and block until they do (called on
        window close — destroying a QThread mid-run aborts the process)."""
        self._token += 1
        self._timer.stop()
        for worker in list(self._workers):
            worker.stopped = True
            worker.wait(5000)

    def _tick(self):
        if not self._pixmaps:
            return
        self._i = (self._i + 1) % len(self._pixmaps)
        self.setPixmap(self._pixmaps[self._i])


def make_ppi_spin():
    lo, hi, default = dotscreen.PPI
    spin = QSpinBox(minimum=lo, maximum=hi, value=default, singleStep=4)
    spin.setSuffix(" dots per inch")
    spin.setToolTip("High = many tiny dots packed together, low = big dots")
    return spin


class FpsSpin(QDoubleSpinBox):
    """29.97 is written 29.97, and 30 just 30."""

    def __init__(self):
        super().__init__(minimum=1, maximum=convert.MAX_FPS, decimals=3,
                         value=convert.DEFAULT_FPS)
        self.setLocale(QLocale.c())

    def textFromValue(self, value):
        return f"{round(value, 3):.7g}"


def parse_seconds(text):
    """"12", "0:30" or "1:02:03" -> seconds; None when empty or unfinished."""
    try:
        total = 0.0
        for part in text.strip().split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        return None


def make_unlit_check():
    box = QCheckBox("show the unlit dots")
    box.setChecked(True)
    box.setToolTip(
        "Off = only what lights up, without the rectangle around it.\n"
        "If the background of the video is not black, remove it by color too."
    )
    return box


class ConvertTab(QWidget):
    saved = Signal(str)

    def __init__(self):
        super().__init__()
        self.path = None
        self.worker = None
        self.loader = None

        open_btn = QPushButton("Open video or image…")
        open_btn.setObjectName("accent")
        open_btn.clicked.connect(self.open_file)
        self.path_label = QLabel("nothing open yet")

        self.crop_view = CropView()
        self.crop_label = QLabel()
        clear_crop = QPushButton("Clear crop")
        clear_crop.setObjectName("ghost")
        clear_crop.clicked.connect(self.crop_view.clear_crop)
        self.crop_view.changed.connect(
            lambda: self.crop_label.setText(self.crop_view.describe())
        )
        self.crop_label.setText(self.crop_view.describe())

        self.name_edit = QLineEdit()
        self.style_box = QComboBox()
        self.style_box.addItems(convert.STYLES)
        self.style_box.setToolTip(
            "blocks: color pixels from characters\n"
            "dots: dense colored dot-matrix, like a small OLED screen\n"
            "ascii / braille: text, tinted with your theme\n"
            "image: the real untouched pixels (kitty terminal)\n"
            "dot-screen: a screen made of round dots (kitty terminal)"
        )
        self.width_spin = QSpinBox(minimum=16, maximum=200, value=48)
        lo, hi, default = dotscreen.RESOLUTION
        self.res_spin = QSpinBox(
            minimum=lo, maximum=hi, value=default, singleStep=8
        )
        self.res_spin.setSuffix(" dots across")
        self.res_spin.setToolTip("How many dots the picture is made of")
        self.ppi_spin = make_ppi_spin()
        self.unlit_check = make_unlit_check()
        self.size_note = QLabel()
        self.size_note.setObjectName("sub")
        self.fps_spin = FpsSpin()
        self.base_fps = None  # the open file's own rate; None for a still
        self.seconds = 0.0
        self.base_btn = QPushButton("Base")
        self.base_btn.setObjectName("ghost")
        self.base_btn.setToolTip("Use the same fps as the video")
        self.base_btn.clicked.connect(self.use_base_fps)
        fps_row = QHBoxLayout()
        fps_row.addWidget(self.fps_spin, 1)
        fps_row.addWidget(self.base_btn)
        self.fps_note = QLabel()
        self.fps_note.setObjectName("sub")
        self.fps_note.setWordWrap(True)
        self.speed_spin = QDoubleSpinBox(
            minimum=0.25, maximum=4.0, value=1.0, singleStep=0.25
        )
        self.speed_spin.setToolTip("2 = twice as fast, 0.5 = half speed")
        self.start_edit = QLineEdit(placeholderText="e.g. 12 or 0:30")
        self.dur_edit = QLineEdit(placeholderText="whole video")
        self.frames_spin = QSpinBox(minimum=1, maximum=2000, value=400)
        self.gamma_spin = QDoubleSpinBox(
            minimum=0.2, maximum=3.0, value=1.0, singleStep=0.1
        )
        self.invert_check = QCheckBox("invert (text and dot styles)")
        # line edits accept drops by default and would paste the path as
        # text; let every drop reach the window's handler instead
        for edit in (self.name_edit, self.start_edit, self.dur_edit):
            edit.setAcceptDrops(False)

        # background keying: eyedrop a color, tune how far it reaches
        self._bg_rgb = None
        self.bg_swatch = QLabel(" none ")
        self.bg_swatch.setAlignment(Qt.AlignCenter)
        pick_bg = QPushButton("Pick…")
        pick_bg.setObjectName("ghost")
        pick_bg.setToolTip("then click the background color on the image")
        pick_bg.clicked.connect(self.crop_view.start_picking)
        clear_bg = QPushButton("✕")
        clear_bg.setObjectName("ghost")
        clear_bg.setFixedWidth(34)
        clear_bg.clicked.connect(lambda: self.set_bg_color(None))
        self.crop_view.color_picked.connect(self.set_bg_color)
        self.tol_spin = QSpinBox(minimum=1, maximum=60, value=15)
        self.tol_spin.setSuffix(" %")
        bg_row = QHBoxLayout()
        bg_row.addWidget(self.bg_swatch, 1)
        bg_row.addWidget(pick_bg)
        bg_row.addWidget(clear_bg)

        # the image style: only the background around the content
        self.cut_check = QCheckBox("remove the background")
        self.cut_check.setToolTip(
            "Cuts out the plain background around the content and leaves\n"
            "the content whole. The color is found by itself; use Pick if\n"
            "it takes the wrong one."
        )
        self.inside_check = QCheckBox("also inside closed shapes")
        self.inside_check.setToolTip(
            "Off = a white character on white stays white inside.\n"
            "On = that color goes everywhere."
        )
        self.cut_check.toggled.connect(self.on_cut)

        form_box = QGroupBox("Conversion")
        form = QFormLayout(form_box)
        form.addRow("name", self.name_edit)
        form.addRow("style", self.style_box)
        form.addRow("width (cols)", self.width_spin)
        form.addRow("resolution", self.res_spin)
        form.addRow("PPI", self.ppi_spin)
        form.addRow("", self.size_note)
        form.addRow("", self.unlit_check)
        self.form = form
        self.style_box.currentTextChanged.connect(self.on_style)
        self.res_spin.valueChanged.connect(self.update_size_note)
        self.ppi_spin.valueChanged.connect(self.update_size_note)
        self.crop_view.changed.connect(self.update_size_note)
        form.addRow("fps", fps_row)
        form.addRow("", self.fps_note)
        form.addRow("speed", self.speed_spin)
        form.addRow("start (s)", self.start_edit)
        form.addRow("duration (s)", self.dur_edit)
        form.addRow("max frames", self.frames_spin)
        form.addRow("gamma", self.gamma_spin)
        form.addRow("", self.cut_check)
        form.addRow("", self.inside_check)
        form.addRow("bg color", bg_row)
        form.addRow("bg tolerance", self.tol_spin)
        form.addRow("", self.invert_check)

        self.on_style(self.style_box.currentText())
        for signal in (
            self.fps_spin.valueChanged, self.speed_spin.valueChanged,
            self.frames_spin.valueChanged, self.start_edit.textChanged,
            self.dur_edit.textChanged,
        ):
            signal.connect(self.update_fps_note)
        self.update_fps_note()

        self.preview_btn = QPushButton("Preview")
        self.preview_btn.clicked.connect(lambda: self.convert(preview=True))
        self.save_btn = QPushButton("Convert && save")
        self.save_btn.setObjectName("accent")
        self.save_btn.clicked.connect(lambda: self.convert(preview=False))
        self.progress = QProgressBar()
        self.progress.hide()
        self.anim_view = AnimationView()

        left = QVBoxLayout()
        row = QHBoxLayout()
        row.addWidget(open_btn)
        row.addWidget(self.path_label, 1)
        left.addLayout(row)
        left.addWidget(self.crop_view, 1)
        crop_row = QHBoxLayout()
        crop_row.addWidget(self.crop_label, 1)
        crop_row.addWidget(clear_crop)
        left.addLayout(crop_row)

        right = QVBoxLayout()
        right.addWidget(form_box)
        btns = QHBoxLayout()
        btns.addWidget(self.preview_btn)
        btns.addWidget(self.save_btn)
        right.addLayout(btns)
        right.addWidget(self.progress)
        right.addWidget(self.anim_view, 1)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(14)
        lay.addLayout(left, 3)
        lay.addLayout(right, 2)

        self.show_logo_intro()

    def on_style(self, style):
        """A dot-screen is measured in dots, everything else in columns."""
        screen = style == "dot-screen"
        self.form.setRowVisible(self.width_spin, not screen)
        for w in (self.res_spin, self.ppi_spin, self.size_note,
                  self.unlit_check):
            self.form.setRowVisible(w, screen)
        self.form.setRowVisible(self.cut_check, style == "image")
        if style == "image" and self._bg_rgb:
            self.cut_check.setChecked(True)  # a color was already picked
        self.on_cut()
        self.update_size_note()

    def cutting(self):
        return self.style_box.currentText() == "image" \
            and self.cut_check.isChecked()

    def on_cut(self, *_):
        self.form.setRowVisible(self.inside_check, self.cutting())
        if self._bg_rgb and self.style_box.currentText() == "image" \
                and not self.cut_check.isChecked():
            self._bg_rgb = None  # unticked = nothing is removed
        self.show_bg_color()

    def update_size_note(self):
        nx, ny = self.res_spin.value(), None
        if self.path:
            src = self.crop_view._src
            try:
                _, _, w, h = convert.crop_box(
                    src.width(), src.height(), self.crop_view.crop_dict()
                )
                ny = convert.grid_size(w, h, nx, "dot-screen")[3]
            except convert.ConvertError:
                pass
        meta = {"resolution": (nx, ny or 1), "ppi": self.ppi_spin.value()}
        p = dotscreen.pitch(meta)
        text = f"a dot every {p} px: {nx * p} px wide"
        if ny:
            text = f"{nx}x{ny} dots, one every {p} px: {nx * p}x{ny * p} px"
        self.size_note.setText(text)

    def use_base_fps(self):
        if self.base_fps:
            self.fps_spin.setValue(self.base_fps)

    def update_fps_note(self):
        """The button is only there to press when the fps is not the video's
        own; the line below says when "max frames" would cut the end off."""
        base, fps = self.base_fps, self.fps_spin.value()
        self.base_btn.setText(f"Base: {base:g}" if base else "Base")
        self.base_btn.setEnabled(bool(base) and abs(fps - base) > 0.0005)
        text = ""
        if base and self.seconds:
            total = self.seconds
            if os.path.splitext(self.path)[1].lower() in VIDEO_EXTS:
                total -= parse_seconds(self.start_edit.text()) or 0
                total = min(total, parse_seconds(self.dur_edit.text()) or total)
            total /= self.speed_spin.value()
            kept = self.frames_spin.value() / fps
            if total - kept > 0.05:
                text = (f"only the first {kept:.1f} s of {total:.1f}: "
                        "raise max frames for the rest")
        self.fps_note.setText(text)
        self.form.setRowVisible(self.fps_note, bool(text))

    def show_logo_intro(self):
        """The M drawing itself in ascii, until a real preview replaces it."""
        try:
            frames, meta = generators.make("logo", frames=72)
        except OSError:
            return
        meta = dict(meta, fps=30, style="ascii", mode="mono")
        self.anim_view.show_frames(meta, frames, font_size=11, limit=100)

    def set_bg_color(self, rgb):
        self._bg_rgb = tuple(rgb) if rgb else None
        if self._bg_rgb and self.style_box.currentText() == "image":
            self.cut_check.setChecked(True)
        self.show_bg_color()

    def show_bg_color(self):
        if self._bg_rgb:
            r, g, b = self._bg_rgb
            self.bg_swatch.setText(f"#{r:02x}{g:02x}{b:02x}")
            self.bg_swatch.setStyleSheet(
                f"background: rgb({r},{g},{b}); border-radius: 6px;"
                f" color: {'#000' if r + g + b > 380 else '#fff'};"
                " padding: 4px;"
            )
        else:
            self.bg_swatch.setText(" auto " if self.cutting() else " none ")
            self.bg_swatch.setStyleSheet("")

    def open_file(self):
        path = pick_open(self)
        if path:
            self.load_path(path)

    def load_path(self, path):
        """Open a source file — from the dialog or a drag-and-drop."""
        video = os.path.splitext(path)[1].lower() in VIDEO_EXTS
        try:
            frame = grab_source_frame(path)
            base_fps, seconds = convert.source_timing(path, video)
        except Exception as e:
            QMessageBox.warning(self, "motionfetch", str(e))
            return
        self.path = path
        self.path_label.setText(os.path.basename(path))
        # every file starts at its own rate, whatever the last one was set to
        self.base_fps, self.seconds = base_fps, seconds
        self.fps_spin.setValue(base_fps or convert.DEFAULT_FPS)
        self.update_fps_note()
        self.crop_view.set_image(frame)
        self.update_size_note()
        self.set_bg_color(None)
        base = os.path.splitext(os.path.basename(path))[0]
        self.name_edit.setText(
            "".join(c if c.isalnum() or c in "-_" else "-" for c in base)
        )
        # play the original in the crop view while options are tweaked
        if self.loader:
            # wait for it: dropping a QThread mid-run aborts the process
            self.loader.stopped = True
            self.loader.wait()
        if video or os.path.splitext(path)[1].lower() == ".gif":
            self.loader = SourceLoader(path, base_fps or convert.DEFAULT_FPS)
            self.loader.frame_ready.connect(self.on_source_frame)
            self.loader.start()

    def on_source_frame(self, image, fps):
        # frames of the previous file may still be in the queue
        if self.sender() is self.loader:
            self.crop_view.add_play_frame(image, fps)

    def params(self, preview):
        ext = os.path.splitext(self.path)[1].lower()
        key = None
        if self.cutting():
            key = Cutout(self._bg_rgb, self.tol_spin.value(),
                         self.inside_check.isChecked())
        elif self._bg_rgb:
            key = (self._bg_rgb, self.tol_spin.value())
        fps = round(self.fps_spin.value(), 3)
        fps = int(fps) if fps == int(fps) else fps
        return {
            "path": self.path,
            "is_video": ext in VIDEO_EXTS,
            "width": self.res_spin.value()
            if self.style_box.currentText() == "dot-screen"
            else self.width_spin.value(),
            "ppi": self.ppi_spin.value(),
            "unlit": self.unlit_check.isChecked(),
            "style": self.style_box.currentText(),
            "fps": fps,
            "speed": self.speed_spin.value(),
            "crop": self.crop_view.crop_dict(),
            "key": key,
            "start": self.start_edit.text().strip() or None,
            "duration": self.dur_edit.text().strip() or None,
            "max_frames": min(preview_frames(fps), self.frames_spin.value())
            if preview else self.frames_spin.value(),
            "gamma": self.gamma_spin.value(),
            "invert": self.invert_check.isChecked(),
        }

    def convert(self, preview):
        if not self.path:
            QMessageBox.information(
                self, "motionfetch", "Open a video or image first."
            )
            return
        if self.worker and self.worker.isRunning():
            return
        params = self.params(preview)
        self.progress.setRange(0, params["max_frames"])
        self.progress.setValue(0)
        self.progress.show()
        self.preview_btn.setEnabled(False)
        self.save_btn.setEnabled(False)
        self.worker = ConvertWorker(params)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.failed.connect(self.on_failed)
        self.worker.done.connect(
            self.on_preview if preview else self.on_save_ready
        )
        self.worker.start()

    def finish_worker(self):
        self.progress.hide()
        self.preview_btn.setEnabled(True)
        self.save_btn.setEnabled(True)

    def on_failed(self, msg):
        self.finish_worker()
        QMessageBox.warning(self, "motionfetch", msg)

    def warn_no_background(self):
        key = self.worker.p["key"]
        if isinstance(key, Cutout) and not key.found:
            QMessageBox.information(
                self, "motionfetch",
                "This has no plain background to remove, so it was left as "
                "it is. If you do see one, press Pick… and click on it."
            )

    def on_preview(self, frames):
        self.finish_worker()
        self.warn_no_background()
        self.anim_view.show_frames(build_meta(frames, self.worker.p), frames)

    def on_save_ready(self, frames):
        self.finish_worker()
        self.warn_no_background()
        params = self.worker.p
        name = self.name_edit.text().strip()
        try:
            library.check_name(name)
        except library.LibraryError as e:
            QMessageBox.warning(self, "motionfetch", str(e))
            return
        if library.exists(name):
            answer = QMessageBox.question(
                self, "motionfetch", f"'{name}' already exists — overwrite?"
            )
            if answer != QMessageBox.Yes:
                return
        meta = build_meta(frames, params)
        library.save(name, frames, meta, overwrite=True)
        self.anim_view.show_frames(meta, frames)
        self.saved.emit(name)


class StockWorker(QThread):
    done = Signal()

    def run(self):
        try:
            generators.ensure_stock()
        except Exception:
            pass
        self.done.emit()


class LibraryTab(QWidget):
    def __init__(self):
        super().__init__()
        self.list = QListWidget()
        self.list.currentItemChanged.connect(self.on_select)
        self.meta_label = QLabel()
        self.meta_label.setWordWrap(True)
        self.anim_view = AnimationView()

        gen_btn = QPushButton("Generate built-in…")
        gen_btn.clicked.connect(self.generate)
        link_btn = QPushButton("Create command")
        link_btn.setObjectName("accent")
        link_btn.clicked.connect(self.make_link)
        self.copy_btn = QPushButton("Copy command")
        self.copy_btn.clicked.connect(self.copy_command)
        export_btn = QPushButton("Export GIF/PNG")
        export_btn.clicked.connect(self.export_anim)
        del_btn = QPushButton("Delete")
        del_btn.setObjectName("ghost")
        del_btn.clicked.connect(self.delete)

        # The rotation for new terminals is the list's checkboxes: whatever
        # is ticked plays in turn, one per new terminal, in list order (one ticked =
        # always that one, none = the whole library). Saved on every click.
        self.greet_cfg = greet.load_config()
        self.list.itemChanged.connect(self.on_check)
        # Several of those: the ticks shown are the ones of the list in use
        self.lists_box = QComboBox()
        self.lists_box.setToolTip(
            "The list in use: new terminals take turns with its animations.\n"
            "The ticks below are the ones of this list."
        )
        self.lists_box.activated.connect(self.on_list)
        lists_row = QHBoxLayout()
        lists_row.addWidget(self.lists_box, 1)
        for label, tip, slot in (
            ("New", "A new, empty list", self.new_list),
            ("Rename", "Rename this list", self.rename_list),
            ("Delete", "Delete this list (not its animations)",
             self.delete_list),
        ):
            btn = QPushButton(label)
            btn.setObjectName("ghost")
            btn.setToolTip(tip)
            btn.clicked.connect(slot)
            lists_row.addWidget(btn)
        self.greet_box = QGroupBox("New terminals")
        self.greet_on = QCheckBox("Play an animation when a terminal opens")
        self.greet_on.setChecked(self.greet_cfg["enabled"])
        self.greet_on.toggled.connect(lambda v: self.save_greet(enabled=v))
        self.greet_fetch = QCheckBox("fastfetch beside it")
        self.greet_fetch.setChecked(self.greet_cfg["fetch"])
        self.greet_fetch.toggled.connect(lambda v: self.save_greet(fetch=v))
        self.greet_note = QLabel()
        self.greet_note.setWordWrap(True)
        self.greet_note.setObjectName("sub")
        # a wrapped QLabel inside a QGroupBox under-reports its height and
        # the second line gets cut; reserve two lines up front
        self.greet_note.setMinimumHeight(
            self.greet_note.fontMetrics().lineSpacing() * 2 + 4
        )
        try_btn = QPushButton("Open a terminal")
        try_btn.setToolTip("Opens kitty, which greets with the rotation")
        try_btn.clicked.connect(self.try_terminal)
        gl = QVBoxLayout(self.greet_box)
        gl.addWidget(self.greet_on)
        gl.addWidget(self.greet_fetch)
        gl.addWidget(self.greet_note)
        gl.addWidget(try_btn)

        left = QVBoxLayout()
        left.addWidget(QLabel("List in use"))
        left.addLayout(lists_row)
        left.addWidget(self.list, 1)
        left.addWidget(self.greet_box)
        left.addWidget(gen_btn)

        right = QVBoxLayout()
        right.addWidget(self.anim_view, 1)
        right.addWidget(self.meta_label)
        # only for a dot-screen: its dots are drawn when it plays, so their
        # density and the unlit ones can change without converting again
        self.ppi_row = QWidget()
        ppi_lay = QHBoxLayout(self.ppi_row)
        ppi_lay.setContentsMargins(0, 0, 0, 0)
        self.ppi_spin = make_ppi_spin()
        self.ppi_spin.setKeyboardTracking(False)
        self.ppi_spin.valueChanged.connect(self.on_ppi)
        ppi_lay.addWidget(QLabel("PPI"))
        ppi_lay.addWidget(self.ppi_spin)
        self.unlit_check = make_unlit_check()
        self.unlit_check.toggled.connect(self.on_unlit)
        ppi_lay.addWidget(self.unlit_check)
        ppi_lay.addStretch(1)
        self.ppi_row.hide()
        right.addWidget(self.ppi_row)
        btns = QHBoxLayout()
        for b in (link_btn, self.copy_btn, export_btn, del_btn):
            btns.addWidget(b)
        right.addLayout(btns)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(14)
        lay.addLayout(left, 1)
        lay.addLayout(right, 2)

        self._stock_worker = None
        if not library.list_all():
            # first run: create the stock pair (donut + logo) off-thread
            self.list.addItem("creating the stock animations…")
            self._stock_worker = StockWorker()
            self._stock_worker.done.connect(lambda: self.refresh())
            self._stock_worker.start()
        else:
            self.refresh()

    def current_name(self):
        item = self.list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def refresh(self, select=None):
        self.list.blockSignals(True)
        self.list.clear()
        installed = links.installed()
        pool = set(self.greet_cfg["pool"])
        for meta in library.list_all():
            name = meta["name"]
            label = f"{name}   {meta['width']}x{meta['height']}, " \
                    f"{meta['frames']} frames"
            if name in installed:
                label += f"   → {installed[name]}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if name in pool else Qt.Unchecked)
            item.setToolTip("Ticked = in the rotation for new terminals")
            self.list.addItem(item)
            if name == select:
                self.list.setCurrentItem(item)
        self.list.blockSignals(False)
        if select is None and self.list.count() and not self.list.currentItem():
            self.list.setCurrentRow(0)
        elif select is not None:
            # selected with the signals blocked: show it now
            self.on_select(self.list.currentItem())
        self.update_greet_note()

    # ── lists ──

    def on_list(self, index):
        self.edit_lists(greet.use_list, self.greet_cfg["lists"][index]["name"])

    def edit_lists(self, action, *args):
        try:
            action(self.greet_cfg, *args)
        except greet.ListError as e:
            QMessageBox.warning(self, "motionfetch", str(e))
            return
        self.save_greet()
        pool = set(self.greet_cfg["pool"])
        self.list.blockSignals(True)
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setCheckState(
                Qt.Checked if item.data(Qt.UserRole) in pool else Qt.Unchecked
            )
        self.list.blockSignals(False)

    def new_list(self):
        name, ok = QInputDialog.getText(self, "New list", "Name of the list:")
        if ok:
            self.edit_lists(greet.new_list, name)

    def rename_list(self):
        old = self.greet_cfg["list"]
        name, ok = QInputDialog.getText(
            self, "Rename list", "New name:", text=old
        )
        if ok:
            self.edit_lists(greet.rename_list, old, name)

    def delete_list(self):
        name = self.greet_cfg["list"]
        answer = QMessageBox.question(
            self, "motionfetch",
            f"Delete the list '{name}'? Its animations stay in the library."
        )
        if answer == QMessageBox.Yes:
            self.edit_lists(greet.delete_list, name)

    def show_lists(self):
        names = {m["name"] for m in library.list_all()}
        self.lists_box.clear()
        for item in self.greet_cfg["lists"]:
            count = len([n for n in item["pool"] if n in names])
            self.lists_box.addItem(f"{item['name']}   ({count or 'empty'})")
            if item["name"] == self.greet_cfg["list"]:
                self.lists_box.setCurrentIndex(self.lists_box.count() - 1)

    def on_check(self, _item):
        pool = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.checkState() == Qt.Checked:
                pool.append(it.data(Qt.UserRole))
        self.save_greet(pool=pool)

    def save_greet(self, **changes):
        self.greet_cfg.update(changes)
        try:
            greet.save_config(self.greet_cfg)
        except OSError as e:
            QMessageBox.warning(self, "motionfetch", str(e))
        self.update_greet_note()

    def update_greet_note(self):
        self.show_lists()
        cfg = self.greet_cfg
        names = {m["name"] for m in library.list_all()}
        pool = [n for n in cfg["pool"] if n in names]
        if not cfg["enabled"]:
            text = "Off: new terminals open with a bare prompt."
        elif not pool:
            text = "Nothing ticked: the whole library, one after another."
        elif len(pool) == 1:
            text = f"Always <b>{pool[0]}</b>. Tick more to take turns."
        else:
            text = f"The {len(pool)} ticked take turns, in list order: " \
                   "each new terminal gets the next one."
        self.greet_note.setText(text)
        self.greet_fetch.setEnabled(cfg["enabled"])

    def try_terminal(self):
        if not shutil.which("kitty"):
            QMessageBox.information(
                self, "motionfetch",
                "The greeting needs kitty: it is the terminal that can play "
                "an animation by itself while you type.",
            )
            return
        env = {k: v for k, v in os.environ.items()
               if k not in ("MOTIONFETCH_GREETED", "KITTY_WINDOW_ID",
                            "KITTY_PID")}
        subprocess.Popen(["kitty"], env=env, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def on_select(self, item, _prev=None):
        if not item:
            self.anim_view.stop()
            self.meta_label.clear()
            self.ppi_row.hide()
            return
        name = item.data(Qt.UserRole)
        try:
            meta, frames = library.load(name)
        except library.LibraryError as e:
            self.meta_label.setText(str(e))
            return
        self.anim_view.show_frames(meta, frames, font_size=10)
        note = dots = ""
        screen = meta.get("mode") == dotscreen.MODE
        if screen or meta.get("mode") == "image":
            note = " (needs a kitty-protocol terminal)"
        self.ppi_row.setVisible(screen)
        if screen:
            nx, ny = meta["resolution"]
            dots = f"{nx}x{ny} dots at {meta['ppi']} ppi, "
            self.ppi_spin.blockSignals(True)
            self.ppi_spin.setValue(meta["ppi"])
            self.ppi_spin.blockSignals(False)
            self.unlit_check.blockSignals(True)
            self.unlit_check.setChecked(meta.get("unlit", True))
            self.unlit_check.blockSignals(False)
        self.meta_label.setText(
            f"<b>{name}</b> — {meta.get('style')}, {meta['frames']} frames, "
            f"{dots}{meta['width']}x{meta['height']} cells, "
            f"{meta['fps']} fps, "
            f"from {meta.get('source')}<br>"
            f"terminal: <code>motionfetch fetch {name}</code>{note}"
        )

    def on_ppi(self, ppi):
        self.change_screen(ppi=ppi)

    def on_unlit(self, unlit):
        self.change_screen(unlit=unlit)

    def change_screen(self, **changes):
        name = self.current_name()
        if not name:
            return
        try:
            meta, _ = library.load(name)
            size = dotscreen.layout(dict(meta, **changes))
            library.update_meta(name, **changes, width=size["width"],
                                height=size["height"], pitch=size["pitch"])
        except (library.LibraryError, OSError) as e:
            QMessageBox.warning(self, "motionfetch", str(e))
            return
        self.refresh(select=name)

    def generate(self):
        kinds = sorted(generators.GENERATORS)
        kind, ok = QInputDialog.getItem(
            self, "motionfetch", "animation:", kinds, editable=False
        )
        if not ok:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            frames, meta = generators.make(kind)
            convert.pad_frames(frames, meta["width"])
            library.save(kind, frames, meta, overwrite=True)
        finally:
            QApplication.restoreOverrideCursor()
        self.refresh(select=kind)

    def make_link(self):
        name = self.current_name()
        if not name:
            return
        command, ok = QInputDialog.getText(
            self, "motionfetch",
            "command name (installed in ~/.local/bin):",
            text=f"fastfetch-{name}",
        )
        if not ok or not command.strip():
            return
        try:
            path = links.create(name, command.strip(), force=True)
        except links.LinkError as e:
            QMessageBox.warning(self, "motionfetch", str(e))
            return
        QMessageBox.information(
            self, "motionfetch",
            f"Created {command.strip()} — run it from any terminal.\n({path})",
        )
        self.refresh(select=name)

    def copy_command(self):
        name = self.current_name()
        if not name:
            return
        installed = links.installed()
        cmd = installed.get(name, f"motionfetch fetch {name}")
        QApplication.clipboard().setText(cmd)
        self.copy_btn.setText("Copied!")
        QTimer.singleShot(
            1500, lambda: self.copy_btn.setText("Copy command")
        )

    def export_anim(self):
        name = self.current_name()
        if not name:
            return
        out = pick_save(self, os.path.expanduser(f"~/{name}.gif"))
        if not out:
            return
        meta, frames = library.load(name)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            export.export(meta, frames, out)
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "motionfetch", str(e))
            return
        QApplication.restoreOverrideCursor()
        QMessageBox.information(self, "motionfetch", f"Wrote {out}")

    def delete(self):
        name = self.current_name()
        if not name:
            return
        answer = QMessageBox.question(
            self, "motionfetch", f"Delete '{name}'?"
        )
        if answer != QMessageBox.Yes:
            return
        self.anim_view.stop()
        library.remove(name)
        self.refresh()


DROP_EXTS = VIDEO_EXTS | {".gif", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}


class MainWindow(QMainWindow):
    def __init__(self, app, settings):
        super().__init__()
        self.app = app
        self.settings = settings
        self.setWindowTitle("motionfetch")
        self.resize(1100, 660)
        self.setAcceptDrops(True)

        tabs = QTabWidget()
        self.convert_tab = ConvertTab()
        self.library_tab = LibraryTab()
        tabs.addTab(self.convert_tab, "Convert")
        tabs.addTab(self.library_tab, "Library")
        tabs.setDocumentMode(True)
        self.setCentralWidget(tabs)
        self.convert_tab.saved.connect(self.on_saved)
        self.tabs = tabs

        self.theme = settings.value("theme", "dark")
        self.theme_btn = QPushButton()
        self.theme_btn.setObjectName("ghost")
        self.theme_btn.setFixedWidth(44)
        self.theme_btn.setToolTip("dark / light")
        self.theme_btn.clicked.connect(self.toggle_theme)
        tabs.setCornerWidget(self.theme_btn, Qt.TopRightCorner)
        self._set_theme(self.theme)

    def _set_theme(self, name):
        self.theme = name
        apply_theme(self.app, name)
        self.theme_btn.setText("☀" if name == "dark" else "☾")
        self.settings.setValue("theme", name)

    def toggle_theme(self):
        self._set_theme("light" if self.theme == "dark" else "dark")

    def on_saved(self, name):
        self.library_tab.refresh(select=name)
        self.tabs.setCurrentWidget(self.library_tab)

    # drag a video or image in from the file manager
    def _dropped_path(self, mime):
        for url in mime.urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                if os.path.splitext(path)[1].lower() in DROP_EXTS:
                    return path
        return None

    def dragEnterEvent(self, event):
        if self._dropped_path(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        path = self._dropped_path(event.mimeData())
        if path:
            event.acceptProposedAction()
            self.tabs.setCurrentWidget(self.convert_tab)
            self.convert_tab.load_path(path)

    def closeEvent(self, event):
        self.convert_tab.anim_view.shutdown()
        self.library_tab.anim_view.shutdown()
        for worker in (self.convert_tab.worker,
                       self.convert_tab.loader,
                       self.library_tab._stock_worker):
            if worker and worker.isRunning():
                worker.stopped = True
                worker.wait(8000)
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("motionfetch")
    app.setStyle("Fusion")
    settings = QSettings("motionfetch", "motionfetch")
    icon_path = ensure_desktop_entry()
    if icon_path:
        app.setWindowIcon(QIcon(icon_path))
    win = MainWindow(app, settings)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
