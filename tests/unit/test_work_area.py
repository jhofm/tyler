"""Unit tests for the Windows work-area helper (docs/tyler-spec.md §10.1).

The fallback path cannot depend on the host's taskbar state, so it is exercised
with a stub `user32` object that records the calls tyler must make.
"""
import ctypes
from ctypes import wintypes
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))          # tests/unit
ROOT = os.path.dirname(os.path.dirname(HERE))              # repo root
sys.path.insert(0, ROOT)

from src.mode_run import MONITORINFO, RECT, _configure_user32, _fallback_work_area, work_area


def fake_user32(hwnd=0x100000000, bar=None, monitor=0, work=None):
    fake = types.SimpleNamespace()

    def find_window(class_name, window_name):
        fake.find_calls.append((class_name, window_name))
        return hwnd

    def get_window_rect(pointer, rect_ref):
        fake.rect_calls.append(pointer.value if hasattr(pointer, "value") else pointer)
        if bar is None:
            return False
        rect = ctypes.cast(rect_ref, ctypes.POINTER(RECT))[0]
        rect.left, rect.top, rect.right, rect.bottom = bar
        return True

    def monitor_from_point(pt, flags):
        fake.monitor_calls.append((pt, flags))
        return monitor

    def get_monitor_info_w(handle, info_ref):
        if work is None:
            return False
        info = ctypes.cast(info_ref, ctypes.POINTER(MONITORINFO))[0]
        info.cbSize = ctypes.sizeof(MONITORINFO)
        info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom = work
        return True

    fake.find_calls = []
    fake.rect_calls = []
    fake.monitor_calls = []
    fake.MonitorFromPoint = monitor_from_point
    fake.GetMonitorInfoW = get_monitor_info_w
    fake.GetSystemMetrics = lambda index: 0
    fake.FindWindowW = find_window
    fake.GetWindowRect = get_window_rect
    return fake


class User32SignatureTests(unittest.TestCase):
    def test_find_window_and_get_window_rect_signatures_are_declared(self):
        fake = fake_user32()
        _configure_user32(fake)
        self.assertEqual(fake.FindWindowW.argtypes, [ctypes.c_wchar_p, ctypes.c_wchar_p])
        self.assertIs(fake.FindWindowW.restype, ctypes.c_void_p)
        self.assertEqual(fake.GetWindowRect.argtypes, [ctypes.c_void_p, ctypes.c_void_p])
        self.assertIs(fake.GetWindowRect.restype, ctypes.c_bool)

    def test_monitor_from_point_signature_is_declared(self):
        fake = fake_user32()
        _configure_user32(fake)
        self.assertEqual(fake.MonitorFromPoint.argtypes, [wintypes.POINT, wintypes.DWORD])
        self.assertIs(fake.MonitorFromPoint.restype, ctypes.c_void_p)


class WorkAreaFallbackTests(unittest.TestCase):
    def test_find_window_passes_none_window_name(self):
        fake = fake_user32(bar=(0, 64, 100, 80))
        _fallback_work_area(fake, 100, 80)
        self.assertEqual(fake.find_calls, [("Shell_TrayWnd", None)])

    def test_get_window_rect_receives_the_full_handle(self):
        fake = fake_user32(hwnd=0x100000000, bar=(0, 64, 100, 80))
        _fallback_work_area(fake, 100, 80)
        self.assertEqual(fake.rect_calls, [0x100000000])

    def test_bottom_taskbar_reduces_height(self):
        fake = fake_user32(bar=(0, 64, 100, 80))
        self.assertEqual(_fallback_work_area(fake, 100, 80), (100, 64, 0, 0))

    def test_top_taskbar_shifts_origin_and_reduces_height(self):
        fake = fake_user32(bar=(0, 0, 100, 16))
        self.assertEqual(_fallback_work_area(fake, 100, 80), (100, 64, 0, 16))

    def test_left_taskbar_shifts_origin_and_reduces_width(self):
        fake = fake_user32(bar=(0, 0, 20, 80))
        self.assertEqual(_fallback_work_area(fake, 100, 80), (80, 80, 20, 0))

    def test_right_taskbar_reduces_width(self):
        fake = fake_user32(bar=(80, 0, 100, 80))
        self.assertEqual(_fallback_work_area(fake, 100, 80), (80, 80, 0, 0))

    def test_missing_taskbar_uses_screen_size(self):
        fake = fake_user32(hwnd=None)
        self.assertEqual(_fallback_work_area(fake, 100, 80), (100, 80, 0, 0))

    def test_work_area_uses_the_fallback_when_monitor_info_is_empty(self):
        fake = fake_user32(bar=(0, 64, 100, 80), monitor=0x200000000,
                           work=(0, 0, 0, 0))
        fake.GetSystemMetrics = lambda index: (100, 80)[index]
        original = ctypes.windll.user32
        ctypes.windll.user32 = fake
        try:
            self.assertEqual(work_area(), (100, 64, 0, 0))
        finally:
            ctypes.windll.user32 = original

    def test_off_monitor_point_still_uses_the_primary_monitor_work_area(self):
        # (0, 0) can fall outside every monitor; the call must pass
        # MONITOR_DEFAULTTOPRIMARY (1) so the primary is returned anyway.
        fake = fake_user32(monitor=0x200000000, work=(0, 40, 1920, 1080))
        original = ctypes.windll.user32
        ctypes.windll.user32 = fake
        try:
            self.assertEqual(work_area(), (1920, 1040, 0, 40))
        finally:
            ctypes.windll.user32 = original
        self.assertEqual(len(fake.monitor_calls), 1)
        pt, flags = fake.monitor_calls[0]
        self.assertEqual((pt.x, pt.y), (0, 0))
        self.assertEqual(flags, 1)  # MONITOR_DEFAULTTOPRIMARY, not 0 = DEFAULTTONULL


if __name__ == "__main__":
    unittest.main()
