"""Browse and export isolated previews of Mochi's desktop surfaces."""

from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from .i18n import DEFAULT_LANGUAGE, LANGUAGES, set_language, tr

if TYPE_CHECKING:
    from PyQt6.QtGui import QImage
    from PyQt6.QtWidgets import QApplication, QWidget

    from .intro_scenes import IntroScene


SCALE = 2
PADDING = 16 * SCALE
GAP = 20 * SCALE
SHEET_ROW_WIDTH = 1320 * SCALE
INTRO_NAME = "Mochi Intro"


def _canvas(width: int, height: int) -> QImage:
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QImage

    image = QImage(width, height, QImage.Format.Format_RGBA8888_Premultiplied)
    if image.isNull():
        raise ValueError(f"Unable to allocate a {width} × {height} image")
    image.fill(Qt.GlobalColor.transparent)
    return image


def _capture(widget: QWidget) -> QImage:
    from PIL import Image
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtGui import QPainter, QRegion
    from PyQt6.QtWidgets import QDialog, QMenu, QWidget

    widget.ensurePolished()
    if not widget.testAttribute(Qt.WidgetAttribute.WA_Resized):
        widget.adjustSize()
    if widget.layout() is not None:
        widget.layout().activate()

    image = _canvas(widget.width() * SCALE, widget.height() * SCALE)
    image.setDevicePixelRatio(SCALE)
    flags = QWidget.RenderFlag.DrawChildren
    if widget.autoFillBackground() or isinstance(widget, (QDialog, QMenu)):
        flags |= QWidget.RenderFlag.DrawWindowBackground

    painter = QPainter(image)
    try:
        widget.render(painter, QPoint(), QRegion(), flags)
    finally:
        painter.end()

    # Trim the empty area of frameless windows while keeping faint shadow pixels.
    pixels = Image.frombytes("RGBA", (image.width(), image.height()), image.bits().asstring(image.sizeInBytes()))
    bounds = pixels.getchannel("A").getbbox()
    if bounds is None:
        raise ValueError(f"{type(widget).__name__} rendered an empty image")
    left, top, right, bottom = bounds
    cropped = image.copy(left, top, right - left, bottom - top)
    cropped.setDevicePixelRatio(1)
    return cropped


def _compose(rows: list[list[QImage]]) -> QImage:
    from PyQt6.QtGui import QPainter

    widths = [sum(image.width() for image in row) + GAP * (len(row) - 1) for row in rows]
    heights = [max(image.height() for image in row) for row in rows]
    result = _canvas(max(widths) + PADDING * 2, sum(heights) + GAP * (len(rows) - 1) + PADDING * 2)
    painter = QPainter(result)
    try:
        y = PADDING
        for row, height in zip(rows, heights):
            x = PADDING
            for image in row:
                painter.drawImage(x, y, image)
                x += image.width() + GAP
            y += height + GAP
    finally:
        painter.end()
    return result


def _render_scene(scene: IntroScene) -> QImage:
    from PyQt6.QtCore import QCoreApplication, QEvent

    widgets = ()
    try:
        built = scene.build()
        widgets = built if isinstance(built, tuple) else (built,)
        return _compose([[_capture(widget) for widget in widgets]])
    except Exception as exc:
        raise RuntimeError(f"{scene.id}: {exc}") from exc
    finally:
        for widget in widgets:
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _contact_sheet(scenes: list[IntroScene]) -> QImage:
    rows = [[]]
    width = 0
    for scene in scenes:
        image = _render_scene(scene)
        if width and width + GAP + image.width() > SHEET_ROW_WIDTH:
            rows.append([])
            width = 0
        width += image.width() + (GAP if width else 0)
        rows[-1].append(image)
    return _compose(rows)


def _available(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError(tr("导出文件已存在", "Export already exists") + f" {path}")


def _save_png(image: QImage, path: Path) -> None:
    from PyQt6.QtCore import QBuffer, QIODevice

    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, "PNG"):
        raise OSError(tr("无法编码 PNG", "Could not encode PNG") + f" {path}")
    output = path.open("xb")
    try:
        with output:
            output.write(bytes(buffer.data()))
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _export(scenes: list[IntroScene], destination: Path) -> int:
    if destination.suffix.lower() == ".png" and not destination.is_dir():
        _available(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        image = _render_scene(scenes[0]) if len(scenes) == 1 else _contact_sheet(scenes)
        _save_png(image, destination)
        return 1

    destination.mkdir(parents=True, exist_ok=True)
    outputs = [destination / f"{scene.id}.png" for scene in scenes]
    for path in outputs:
        _available(path)
    saved = []
    try:
        for scene, path in zip(scenes, outputs):
            _save_png(_render_scene(scene), path)
            saved.append(path)
    except BaseException:
        for path in saved:
            path.unlink(missing_ok=True)
        raise
    return len(saved)


def _gallery(app: QApplication, scenes: list[IntroScene]) -> int:
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QBrush, QKeySequence, QPainter, QPalette, QPixmap
    from PyQt6.QtWidgets import (
        QFileDialog, QHBoxLayout, QLabel, QMainWindow, QPushButton, QScrollArea,
        QSplitter, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
    )

    window = QMainWindow()
    window.setWindowTitle(INTRO_NAME)
    window.resize(1030, 720)
    window.setMinimumSize(610, 430)
    split = QSplitter(Qt.Orientation.Horizontal)
    window.setCentralWidget(split)

    tree = QTreeWidget()
    tree.setHeaderHidden(True)
    tree.setUniformRowHeights(True)
    tree.setMinimumWidth(155)
    tree.setAccessibleName(tr("选择界面", "Choose a scene"))
    split.addWidget(tree)

    content = QWidget()
    column = QVBoxLayout(content)
    column.setContentsMargins(14, 12, 14, 12)
    column.setSpacing(9)
    split.addWidget(content)
    split.setSizes([240, 790])
    split.setStretchFactor(1, 1)
    split.setChildrenCollapsible(False)

    title = QLabel()
    title.setTextFormat(Qt.TextFormat.PlainText)
    title_font = title.font()
    title_font.setPointSize(title_font.pointSize() + 6)
    title_font.setBold(True)
    title.setFont(title_font)
    column.addWidget(title)

    description = QLabel()
    description.setTextFormat(Qt.TextFormat.PlainText)
    description.setWordWrap(True)
    column.addWidget(description)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    preview = QLabel()
    preview.setTextFormat(Qt.TextFormat.PlainText)
    preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
    scroll.setWidget(preview)
    preview.setAutoFillBackground(False)
    column.addWidget(scroll, 1)

    # The checkerboard belongs to the preview area, outside the exported pixels.
    viewport = scroll.viewport()
    palette = viewport.palette()
    base = palette.color(QPalette.ColorRole.Base)
    tile = QPixmap(24, 24)
    tile.fill(base)
    alternate = base.darker(106) if base.lightness() > 128 else base.lighter(120)
    painter = QPainter(tile)
    painter.fillRect(0, 0, 12, 12, alternate)
    painter.fillRect(12, 12, 12, 12, alternate)
    painter.end()
    palette.setBrush(viewport.backgroundRole(), QBrush(tile))
    viewport.setPalette(palette)
    viewport.setAutoFillBackground(True)

    buttons = QHBoxLayout()
    buttons.addStretch()
    save = QPushButton(tr("保存 PNG…", "Save PNG…"))
    save.setShortcut(QKeySequence(QKeySequence.StandardKey.Save))
    save.setEnabled(False)
    buttons.addWidget(save)
    export = QPushButton(tr("导出全部…", "Export all…"))
    buttons.addWidget(export)
    column.addLayout(buttons)

    by_id = {scene.id: scene for scene in scenes}
    sections = {}
    for scene in scenes:
        if scene.section not in sections:
            section = QTreeWidgetItem(tree, [scene.section])
            section.setFlags(section.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            sections[scene.section] = section
        item = QTreeWidgetItem(sections[scene.section], [scene.title])
        item.setData(0, Qt.ItemDataRole.UserRole, scene.id)
    tree.expandAll()

    current = None

    def show_scene(item, _previous):
        nonlocal current
        if item is None or (scene_id := item.data(0, Qt.ItemDataRole.UserRole)) is None:
            return
        current = None
        save.setEnabled(False)
        scene = by_id[scene_id]
        title.setText(scene.title)
        description.setVisible(bool(scene.description))
        description.setText(scene.description)
        preview.clear()
        preview.setMinimumSize(0, 0)
        try:
            image = _render_scene(scene)
        except RuntimeError as exc:
            preview.setText(str(exc))
            return
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(SCALE)
        preview.setPixmap(pixmap)
        preview.setMinimumSize(pixmap.deviceIndependentSize().toSize())
        preview.setAccessibleName(scene.title)
        current = scene_id, image
        save.setEnabled(True)

    def save_current():
        if current is None:
            return
        scene_id, image = current
        filename, _ = QFileDialog.getSaveFileName(
            window, save.text(), f"{scene_id}.png", "PNG (*.png)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not filename:
            return
        path = Path(filename)
        if path.suffix.lower() != ".png":
            path = path.with_name(path.name + ".png")
        try:
            _available(path)
            _save_png(image, path)
        except OSError as exc:
            window.statusBar().showMessage(str(exc), 7000)
        else:
            window.statusBar().showMessage(tr("已保存", "Saved") + f" {path.name}", 4000)

    def export_all():
        directory = QFileDialog.getExistingDirectory(window, export.text())
        if not directory:
            return
        try:
            count = _export(scenes, Path(directory))
        except (OSError, RuntimeError) as exc:
            window.statusBar().showMessage(str(exc), 7000)
        else:
            window.statusBar().showMessage(tr("已导出 {count} 张 PNG", "Exported {count} PNG files").format(count=count), 4000)

    tree.currentItemChanged.connect(show_scene)
    save.clicked.connect(save_current)
    export.clicked.connect(export_all)
    window.statusBar()
    tree.setCurrentItem(tree.topLevelItem(0).child(0))
    window.show()
    return app.exec()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Browse or export Mochi desktop demo scenes")
    parser.add_argument("--language", choices=LANGUAGES, default=DEFAULT_LANGUAGE, help="language of the demo UI")
    parser.add_argument("--export", type=Path, metavar="PATH", help="save a PNG sheet or individual PNGs in a directory")
    parser.add_argument("--scene", action="append", metavar="ID", help="select a scene by ID (repeatable)")
    args = parser.parse_args(argv)

    from PyQt6.QtWidgets import QApplication

    from .intro_scenes import get_scenes
    from .perception.dpi import set_dpi_awareness

    set_language(args.language)
    set_dpi_awareness()
    app = QApplication.instance() or QApplication([INTRO_NAME])
    app.setOrganizationName(INTRO_NAME)
    app.setApplicationName(INTRO_NAME)
    app.setApplicationDisplayName(INTRO_NAME)

    with TemporaryDirectory(prefix="mochi-intro-") as directory:
        scenes = get_scenes(args.language, Path(directory))
        if args.scene:
            by_id = {scene.id: scene for scene in scenes}
            unknown = sorted(set(args.scene) - by_id.keys())
            if unknown:
                parser.error(f"unknown scene {', '.join(unknown)}. Available scenes: {', '.join(by_id)}")
            scenes = [by_id[scene_id] for scene_id in dict.fromkeys(args.scene)]
        if not scenes:
            parser.error("no intro scenes available")
        if args.export is None:
            return _gallery(app, scenes)
        try:
            count = _export(scenes, args.export)
        except (OSError, RuntimeError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        print(tr("已导出 {count} 张 PNG 至 {path}", "Exported {count} PNG file(s) to {path}").format(
            count=count, path=args.export,
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
