import os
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
