import os
import sys
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QPoint, QRect, Qt

from deskpet.c_ui import macos_desktops as desktops
from deskpet.c_ui import refine
from deskpet.c_ui.refine_delivery import Prompt, RefineDeliveryMixin


@pytest.mark.parametrize("platform, expected", [("darwin", "1"), ("linux", "")])
def test_daily_pet_configures_qt_activation_before_creating_application(monkeypatch, platform, expected):
    option = "QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM"
    monkeypatch.setenv(option, "")
    monkeypatch.setattr(refine.sys, "platform", platform)
    monkeypatch.setattr(refine, "set_dpi_awareness", lambda: None)

    class StopAtApplicationConstruction(Exception):
        pass

    class Application:
        @staticmethod
        def instance():
            return None

        def __init__(self, argv):
            assert os.environ[option] == expected
            raise StopAtApplicationConstruction

    monkeypatch.setattr(refine, "QApplication", Application)
    with pytest.raises(StopAtApplicationConstruction):
        refine.run_desktop()


def test_follow_display_changes_and_disconnect(monkeypatch):
    class Screen:
        def __init__(self, bounds):
            self.bounds = bounds

        def availableGeometry(self):
            return self.bounds

    left = Screen(QRect(-1000, -300, 1000, 800))
    main = Screen(QRect(0, 0, 1920, 1080))
    screens = [left, main]
    active = [main]
    pointer = [QPoint(1700, 30)]
    monkeypatch.setattr(desktops, "QGuiApplication", SimpleNamespace(
        screens=lambda: screens, screenAt=lambda p: next((s for s in screens if s.bounds.contains(p)), None)))
    monkeypatch.setattr(desktops, "QCursor", SimpleNamespace(pos=lambda: pointer[0]))
    monkeypatch.setattr(desktops, "QApplication", SimpleNamespace(
        mouseButtons=lambda: Qt.MouseButton.NoButton, activeModalWidget=lambda: None, activePopupWidget=lambda: None))
    positions = []
    pet = SimpleNamespace(_press=None, _home_anchor=QPoint(900, 300), end_temporary_motion=lambda: None,
                          _layout_pet=lambda: None, home_moved=SimpleNamespace(emit=positions.append))
    follower = desktops.MacDesktopFollower.__new__(desktops.MacDesktopFollower)
    follower.pet, follower.width, follower.height = pet, 292, 64
    follower.pointer_screen = follower.focus_screen = main
    follower.home_area = main.bounds
    follower._focused_screen = lambda: active[0]
    pointer[0] = QPoint(-500, 80)
    follower.update()
    assert positions and left.bounds.contains(positions[-1])
    active[0] = left
    follower.update()
    active[0] = main   # keyboard switches the focused window while the pointer stays put
    follower.update()
    assert main.bounds.contains(positions[-1])
    pointer[0] = QPoint(30, 50)
    follower.update()
    pointer[0] = QPoint(-400, 90)
    follower.update()
    assert left.bounds.contains(positions[-1])
    screens.remove(left)
    follower.update()
    assert main.bounds.contains(positions[-1])


@pytest.mark.parametrize("direct_focus", [True, False])
def test_only_direct_focus_proposals_request_a_nonactivating_bubble(direct_focus):
    shown = []
    answers = []
    session = SimpleNamespace(
        production=True,
        pet=SimpleNamespace(show_bubble=lambda text, **options: shown.append((text, options))),
        answer_prompt=answers.append,
    )
    item = Prompt("proposal", "Start focusing?", on_answer=answers.append, direct_focus=direct_focus)

    RefineDeliveryMixin._show_prompt(session, item)

    text, options = shown[0]
    assert text == item.text
    assert options["preserve_foreground"] is direct_focus
    options["on_answer"](True)
    assert answers == [True]


@pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("QT_QPA_PLATFORM") != "cocoa",
                    reason="requires an explicitly selected native Cocoa GUI session")
def test_focus_bubble_button_geometry_matches_cocoa_embedding(monkeypatch):
    import objc
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QPushButton

    from deskpet.c_ui.refine_window import RefinePet

    monkeypatch.setenv("QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM", "1")
    app = QApplication.instance() or QApplication(["Mochi"])
    pet = RefinePet(diagnostics=False)
    pet.show()
    try:
        pet_view = objc.objc_object(c_void_p=int(pet.winId()))
        for text in ("Start focusing?", "Start focusing?\nContinue working for 15 minutes."):
            pet.show_bubble(text, on_answer=lambda _yes: None, preserve_foreground=True)
            QTest.qWait(30)
            bubble = pet.bubble
            button = bubble.findChild(QPushButton, "refine-bubble-yes")
            center = button.rect().center()
            local = button.mapTo(bubble, center)
            bubble_view = objc.objc_object(c_void_p=int(bubble.winId()))
            in_bubble_window = bubble_view.convertPoint_toView_((local.x(), local.y()), None)
            on_screen = bubble_view.window().convertPointToScreen_(in_bubble_window)
            in_pet_window = pet_view.window().convertPointFromScreen_(on_screen)
            on_pet_view = pet_view.convertPoint_fromView_(in_pet_window, None)
            expected = pet.mapToGlobal(QPoint(round(on_pet_view.x), round(on_pet_view.y)))
            assert button.mapToGlobal(center) == expected
    finally:
        pet.close()
        app.processEvents()
