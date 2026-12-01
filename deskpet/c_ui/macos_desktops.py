"""Native macOS placement for the pet and its companion panels."""
from __future__ import annotations

from functools import cache

from PyQt6.QtCore import QPoint, QTimer, Qt
from PyQt6.QtGui import QCursor, QGuiApplication, QWindow
from PyQt6.QtWidgets import QApplication


def relative_anchor(point, source, target, width, height):
    def offset(value, prior, extent):
        return round(min(1, max(0, value / max(1, prior))) * max(0, extent))

    return target.topLeft() + QPoint(
        offset(point.x() - source.left(), source.width() - width, target.width() - width),
        offset(point.y() - source.top(), source.height() - height, target.height() - height),
    )


@cache
def _focus_bubble_view_class():
    from AppKit import NSView

    class MochiFocusBubbleContentView(NSView):
        def isFlipped(self):
            return True

    return MochiFocusBubbleContentView


@cache
def _no_key_panel_class():
    from AppKit import NSPanel

    class MochiReadOnlyPanel(NSPanel):
        def canBecomeKeyWindow(self):
            return False

    return MochiReadOnlyPanel


class MacFocusBubblePanel:
    """Host Qt controls in a Cocoa panel configured for inactive clicks."""

    def __init__(self, bubble, *, allow_key=True, title=None, over_pet=False):
        import AppKit
        import objc

        self._pet_view = objc.objc_object(c_void_p=int(bubble.parentWidget().winId()))
        pet_window = self._pet_view.window()
        # AppKit registers the nonactivation style with WindowServer at creation.
        self._allow_key = allow_key
        self._level_offset = int(over_pet)
        panel_class = AppKit.NSPanel if allow_key else _no_key_panel_class()
        self._panel = panel_class.alloc().initWithContentRect_styleMask_backing_defer_(
            AppKit.NSMakeRect(0, 0, 1, 1),
            AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered, False,
        )
        self._panel.setReleasedWhenClosed_(False)
        self._panel.setOpaque_(False)
        self._panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        self._panel.setHasShadow_(False)
        self._panel.setHidesOnDeactivate_(False)
        self._panel.setBecomesKeyOnlyIfNeeded_(True)
        self._panel.setCollectionBehavior_(pet_window.collectionBehavior())
        self._panel.setLevel_(pet_window.level() + self._level_offset)
        if title:
            self._panel.setTitle_(title)

        # Qt uses the foreign view's origin for screen coordinates, including AX frames.
        # A flipped view keeps that origin at the top-left corner.
        content_view = _focus_bubble_view_class().alloc().initWithFrame_(self._panel.contentView().bounds())
        self._panel.setContentView_(content_view)
        self._host = QWindow.fromWinId(objc.pyobjc_id(content_view))
        bubble.winId()
        bubble.windowHandle().setParent(self._host)
        bubble.move(0, 0)
        # QWidget emits destroyed before it tears down its own QWindow.
        bubble.destroyed.connect(lambda: QTimer.singleShot(0, self._close))

    def _close(self):
        self._host.destroy()
        self._panel.close()

    def place(self, rect):
        pet_window = self._pet_view.window()
        if not self._allow_key:
            # The desktop follower can configure Spaces after the toolbar is created.
            if self._panel.collectionBehavior() != pet_window.collectionBehavior():
                self._panel.setCollectionBehavior_(pet_window.collectionBehavior())
            level = pet_window.level() + self._level_offset
            if self._panel.level() != level:
                self._panel.setLevel_(level)
        local = self._pet_view.convertRect_toView_(
            ((rect.x(), rect.y()), (rect.width(), rect.height())), None,
        )
        frame = pet_window.convertRectToScreen_(local)
        if self._panel.frame() != frame:
            self._panel.setFrame_display_(frame, True)

    def set_visible(self, visible):
        if visible and not self._panel.isVisible():
            self._panel.orderFrontRegardless()
        elif not visible and self._panel.isVisible():
            self._panel.orderOut_(None)

    def is_exposed(self):
        return self._panel.isVisible() and self._panel.isOnActiveSpace()


class MacDesktopFollower:
    def __init__(self, pet, width, height):
        import AppKit
        import objc
        import Quartz

        self.pet = pet
        self.width, self.height = width, height
        self.quartz = Quartz
        self.workspace = AppKit.NSWorkspace.sharedWorkspace()
        # A desktop companion must be eligible to overlay another app's full-screen Space.
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        window = objc.objc_object(c_void_p=int(pet.winId())).window()
        window.setHidesOnDeactivate_(False)
        behavior = window.collectionBehavior()
        incompatible = (AppKit.NSWindowCollectionBehaviorMoveToActiveSpace
                        | AppKit.NSWindowCollectionBehaviorFullScreenPrimary
                        | AppKit.NSWindowCollectionBehaviorFullScreenNone
                        | AppKit.NSWindowCollectionBehaviorPrimary
                        | AppKit.NSWindowCollectionBehaviorAuxiliary)
        window.setCollectionBehavior_((behavior & ~incompatible)
                                      | AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                      | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                                      | AppKit.NSWindowCollectionBehaviorCanJoinAllApplications)
        self.pointer_screen = self.focus_screen = None
        self.home_area = pet.screen().availableGeometry()
        self.timer = QTimer(pet)
        self.timer.setInterval(750)
        self.timer.timeout.connect(self.update)
        self.timer.start()
        self.update()
        pet._layout_pet()

    def _focused_screen(self):
        app = self.workspace.frontmostApplication()
        if app is None:
            return None
        q = self.quartz
        options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
        for window in q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or ():
            if window.get(q.kCGWindowOwnerPID) != app.processIdentifier() or window.get(q.kCGWindowLayer) != 0:
                continue
            rect = window[q.kCGWindowBounds]
            if rect['Width'] < 2 or rect['Height'] < 2:
                continue
            return QGuiApplication.screenAt(QPoint(round(rect['X'] + rect['Width'] / 2),
                                                   round(rect['Y'] + rect['Height'] / 2)))
        return None

    def update(self):
        pet = self.pet
        if (pet._press is not None or QApplication.mouseButtons() != Qt.MouseButton.NoButton
                or QApplication.activeModalWidget() or QApplication.activePopupWidget()):
            return
        screens = QGuiApplication.screens()
        if not screens:
            return
        pointer = QGuiApplication.screenAt(QCursor.pos())
        focused = self._focused_screen() if len(screens) > 1 else None
        target = None
        if focused and focused != self.focus_screen:
            target = focused
        elif pointer and pointer != self.pointer_screen:
            target = pointer
        self.focus_screen, self.pointer_screen = focused, pointer
        here = QGuiApplication.screenAt(pet._home_anchor + QPoint(self.width // 2, self.height // 2))
        if here:
            self.home_area = here.availableGeometry()
        target = target or here or pointer or screens[0]
        if here == target:
            return
        pet._home_anchor = relative_anchor(pet._home_anchor, self.home_area, target.availableGeometry(),
                                           self.width, self.height)
        self.home_area = target.availableGeometry()
        pet.end_temporary_motion()
        pet._layout_pet()
        pet.home_moved.emit(QPoint(pet._home_anchor))
