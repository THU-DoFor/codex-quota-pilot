"""Isolated coverage of filesystem discovery, quota rules, telemetry and live lifecycle."""

from datetime import date, datetime, time, timedelta
from dataclasses import replace
import base64
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time as clock
import unittest
from unittest.mock import Mock, patch

import cli
from pilot_core import accounts_vault as vault, installer, models, paths, telemetry, win_dock


class PilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pilot_unit_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.enterContext(patch.dict(os.environ, {
            "CODEX_PILOT_STATE_DIR": str(self.state),
            "CODEX_PILOT_CODEX_HOME": str(self.home),
            "CODEX_PILOT_INSTALL_ROOT": str(self.root / "install"),
            "CODEX_PILOT_CODEX_EXE": str(self.root / "absent.exe"),
            "LOCALAPPDATA": str(self.root / "Local"), "QT_QPA_PLATFORM": "offscreen"}))

    def test_executable_discovery_uses_file_time_and_explicit_override(self):
        os.environ.pop("CODEX_PILOT_CODEX_EXE")
        candidates = [paths.local_app_data() / "OpenAI/Codex/bin" / name / "codex.exe"
                      for name in ("zzz-old", "aaa-newest")]
        for i, path in enumerate(candidates):
            path.parent.mkdir(parents=True)
            path.touch()
            os.utime(path, (10000 + i, 10000 + i))
        self.assertEqual(paths.find_codex_exe(), candidates[1])
        os.environ["CODEX_PILOT_CODEX_EXE"] = str(candidates[0])
        self.assertEqual(paths.find_codex_exe(), candidates[0])

    def test_normalized_windows_score_credits_and_fallback(self):
        raw = {"result": {"ordinaryUsageAllowed": True, "rateLimitsByLimitId": {"codex": {
            "planType": "plus", "credits": {"balance": "9.50"},
            "primary": {"windowDurationMins": 300, "usedPercent": 40},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 60}}},
            "rateLimitResetCredits": {"availableCount": 2}}}
        snap = models.parse_rate_limits(raw)
        self.assertEqual((snap["window_5h"]["remaining_percent"], snap["window_7d"]["remaining_percent"]), (60, 40))
        self.assertEqual((snap["credits_balance"], snap["reset_credits_available"], snap["score"]), ("9.50", 2, 53.0))
        self.assertEqual(models.compute_account_score(dict(snap, ordinary_usage_allowed=False)), 0)
        for used, expected, score in ((-3, 100, 105.0), (103, 0, 0.0)):
            with self.subTest(used=used):
                pro = models.normalize_rate_limits({"rateLimits": {"planType": "pro", "primary": {
                    "windowDurationMins": 10080, "usedPercent": used}}})
                self.assertIsNone(pro["window_5h"])
                self.assertEqual((pro["window_7d"]["remaining_percent"], pro["score"]), (expected, score))
        self.assertEqual(models.resets_in_human(5 * 86400 + 12 * 3600, 0), "5天12小时")
        self.assertEqual(models.resets_in_human(2 * 3600 + 18 * 60, 0), "2小时18分")
        self.assertEqual(models.resets_in_human(-1, 0), "即将重置")

    def make_db(self):
        path = self.home / "state_5.sqlite"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE projects(id TEXT);
            INSERT INTO projects VALUES('p1'),('p2');
            CREATE TABLE threads(rollout_path TEXT, creator_account_id TEXT, source TEXT,
                                 model TEXT, reasoning_effort TEXT, tokens_used INTEGER, updated_at INTEGER);
        """)
        return db

    def test_telemetry_local_midnight_readonly_and_missing_database(self):
        self.assertFalse(telemetry.read_telemetry()["available"])
        self.assertFalse((self.home / "state_5.sqlite").exists())
        db = self.make_db()
        midnight = datetime.combine(date.today(), time())
        for dt, source, model, count in (
                (midnight - timedelta(days=7), "cli", "old", 1),
                (midnight - timedelta(seconds=1), "vscode", "yesterday", 20),
                (midnight, "cli", "today", 300),
                (midnight + timedelta(seconds=1), '{"subagent":{}}', "child", 4000)):
            db.execute("INSERT INTO threads VALUES(NULL,NULL,?,?, 'ultra',?,?)",
                       (source, model, count, int(dt.timestamp())))
        db.commit()
        before = (self.home / "state_5.sqlite").read_bytes()
        data = telemetry.read_telemetry()
        self.assertEqual((data["projects_count"], data["today_active_sessions"], data["tokens_used"]), (2, 1, 321))
        self.assertEqual(data["daily_counts_7d"], [0, 0, 0, 0, 0, 1, 1])
        self.assertEqual((data["model"], data["reasoning_effort"]), ("today", "ultra"))
        self.assertEqual((self.home / "state_5.sqlite").read_bytes(), before)

    def test_recorded_quota_requires_matching_account_and_session_path(self):
        db = self.make_db()
        directory = self.home / "sessions"
        directory.mkdir()
        rollout = directory / "rollout-test.jsonl"
        payload = {"type": "token_count", "rate_limits": {"limit_id": "codex", "plan_type": "pro",
                   "primary": {"used_percent": 64, "window_minutes": 10080, "resets_at": None}}}
        rollout.write_text(json.dumps({"timestamp": "2026-12-04T01:00:00Z", "type": "event_msg", "payload": payload}),
                           encoding="utf-8")
        db.execute("INSERT INTO threads VALUES(?, 'mine', 'cli', NULL,NULL,0,1)", (str(rollout),))
        db.commit()
        self.assertIsNone(telemetry.recorded_quota(self.home, "other"))
        snap = telemetry.recorded_quota(self.home, "mine")
        self.assertTrue(snap["stale"])
        self.assertEqual(snap["source"], "session_log")
        self.assertEqual(snap["window_7d"]["remaining_percent"], 36)
        db.execute("UPDATE threads SET rollout_path=?", (str(self.home.parent / "external-log"),))
        db.commit()
        self.assertIsNone(telemetry.recorded_quota(self.home, "mine"))

    def test_preview_emits_hidpi_png_without_mutating_original_vault(self):
        path = self.home / "auth.json"
        path.write_bytes(b'{"tokens":{"account_id":"a","access_token":"fixture-a"}}')
        vault.sync_current_auth()
        snapshot = models.normalize_rate_limits({"rateLimits": {"planType": "plus", "primary": {
            "usedPercent": 89, "windowDurationMins": 300}}})
        snapshot.update(stale=False, fetched_at=1000)
        vault.save_quota("a", snapshot)
        before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        result = cli._preview(self.root / "out.png")
        self.assertTrue(result["sources"][0]["stale"])
        data = Path(result["preview"]).read_bytes()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack(">II", data[16:24])
        self.assertGreaterEqual(width, 880)
        self.assertGreater(height, 800)
        self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})

    def test_live_lock_single_instance_and_cooperative_exit(self):
        with installer.live_instance() as stop_requested:
            self.assertFalse(stop_requested())
            with self.assertRaises(RuntimeError):
                with installer.live_instance():
                    self.fail("duplicate live instance")
            import time as clock
            errors = []
            def stop():
                try:
                    installer.stop_live(self.state)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=stop)
            thread.start()
            until = clock.monotonic() + 3
            while not stop_requested() and clock.monotonic() < until:
                clock.sleep(0.025)
            self.assertTrue(stop_requested())
        thread.join(4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        with installer.live_instance() as new_stop:
            self.assertFalse(new_stop())

    def test_dock_obstruction_at_touching_edges(self):
        pill = win_dock.Rect(500, 6, 790, 38)
        self.assertFalse(pill.intersects(win_dock.Rect(0, 38, 1600, 900)))
        self.assertTrue(pill.intersects(win_dock.Rect(505, 0, 520, 20)))

    def test_largest_packaged_main_window_and_only_windows_above_it(self):
        rect = win_dock.Rect
        main = rect(-1235, 0, 0, 2195)
        browser = rect(0, 0, 2560, 1440)
        covered = rect(-1000, 0, -150, 160)
        unrelated = r"C:\Program Files\Browser\browser.exe"
        packaged = r"C:\WindowsApps\OpenAI.Codex_1\app\ChatGPT.exe".casefold()
        windows = win_dock._Windows.__new__(win_dock._Windows)
        windows.visible_windows = Mock(return_value=[
            (10, 100, browser),                        # Right monitor, above Codex.
            (11, 200, rect(-400, 12, -18, 350)),       # Mini Codex window.
            (12, 200, rect(-1200, 400, -450, 900)),    # Smaller eligible Codex window.
            (13, 200, main),
            (14, 101, covered),                        # Covers title bar, below Codex.
        ])
        windows.process_path = Mock(side_effect={100: unrelated, 101: unrelated, 200: packaged}.get)
        windows.monitor = Mock(return_value=7)
        windows.window_dpi = Mock(return_value=144)

        def monitor_info(handle, pointer):
            info = pointer._obj
            info.monitor = win_dock.wt.RECT(-1235, 0, 0, 2195)
            info.work = win_dock.wt.RECT(-1235, 0, 0, 2135)
            info.name = r"\\.\DISPLAY2"
            return True

        windows.monitor_info = monitor_info
        target = windows.find()
        self.assertEqual(target.hwnd, 13)
        self.assertEqual(target.bounds, main)
        self.assertEqual((target.work.bottom, target.dpi), (2135, 144))
        self.assertIn(browser, target.occluders)
        self.assertNotIn(covered, target.occluders)
        stack = windows.visible_windows.return_value
        stack.insert(0, stack.pop())                  # Raise the same window.
        self.assertIn(covered, windows.find().occluders)

        # Paths and both minimum dimensions must match even when a window is huge.
        windows.visible_windows.return_value = [
            (15, 150, browser), (16, 160, main),
            (17, 200, rect(0, 0, 419, 1000)), (18, 200, rect(0, 0, 1200, 319)),
        ]
        windows.process_path.side_effect = {
            150: r"C:\WindowsApps\OpenAI.Codex_1\app\chrome.exe",
            160: r"C:\tools\codex.exe", 200: packaged,
        }.get
        self.assertIsNone(windows.find())
        windows.visible_windows.return_value.append((19, 200, rect(0, 0, 420, 320)))
        self.assertEqual(windows.find().hwnd, 19)

    def test_quota_colour_boundaries_and_throttle_precedence(self):
        from pilot_core.ui_widget import quota_colours
        for amount, weekly, allowed, colour in (
                (0, True, True, "#F87171"), (19, False, None, "#F87171"),
                (20, True, True, "#FBBF24"), (49, False, True, "#FBBF24"),
                (50, True, None, "#76E4BC"), (50, False, True, "#B5A1FD"),
                (36, True, False, "#F87171"), (100, False, False, "#F87171"),
                (None, True, False, "#F87171")):
            with self.subTest(remaining=amount, weekly=weekly, allowed=allowed):
                self.assertEqual(quota_colours(amount, weekly, allowed).foreground, colour)

    def test_rendered_pill_and_card_share_alert_gradient_and_percentage_colour(self):
        from PyQt5.QtGui import QColor, QPalette
        from PyQt5.QtWidgets import QLabel
        from pilot_core.ui_widget import application, account_card, Meter, QuotaPillWindow
        app = application()
        for allowed, expected in ((True, ("#F87171", "#FBBF24")), (False, ("#F87171", "#F87171"))):
            snap = models.normalize_rate_limits({"ordinaryUsageAllowed": allowed, "rateLimits": {"planType": "plus",
                "primary": {"usedPercent": 89, "windowDurationMins": 300},
                "secondary": {"usedPercent": 64, "windowDurationMins": 10080}}})
            row = {"account_key": "test", "is_current": True, "label": "测试",
                   "last_quota_snapshot": snap}
            pill = QuotaPillWindow(row)
            card = account_card(row, lambda key: None)
            card.setFixedWidth(400)
            for widget in (pill, card):
                widget.show()
                app.processEvents()
                try:
                    for meter, amount, colour in zip(widget.findChildren(Meter), (11, 36), expected, strict=True):
                        with self.subTest(widget=type(widget).__name__, amount=amount, allowed=allowed):
                            labels = [l for l in widget.findChildren(QLabel) if f"{amount}%" in l.text()]
                            self.assertEqual(len(labels), 1)
                            self.assertEqual(labels[0].palette().color(QPalette.WindowText), QColor(colour))
                            # Sample the actual fill of both the 3 px mini-meter and full card bar.
                            # Coral has a strong red channel; amber also has a strong green channel.
                            img = meter.grab().toImage()
                            pixel = img.pixelColor(int(img.width() * amount / 200), img.height() // 2)
                            self.assertGreater(pixel.red(), 195)
                            self.assertEqual(pixel.green() >= 135, colour == "#FBBF24")
                finally:
                    widget.close()

    def wait_for_ui(self, app, condition, timeout=4):
        deadline = clock.monotonic() + timeout
        while clock.monotonic() < deadline:
            app.processEvents()
            if condition():
                return
            clock.sleep(0.01)
        self.fail("Qt event did not arrive before the test deadline")

    def make_controller(self, should_summon=None):
        from pilot_core import ui_widget as ui
        app = ui.application()
        app.setQuitOnLastWindowClosed(False)
        self.enterContext(patch.object(ui.QSystemTrayIcon, "show"))
        controller = ui.LiveController(app, floating=True, should_stop=None, should_summon=should_summon)

        def close():
            controller.quit()
            controller.executor.shutdown(wait=True)
            app.processEvents()
            controller.deleteLater()

        self.addCleanup(close)
        self.wait_for_ui(app, lambda: not controller.busy)
        controller.popup.show()
        app.processEvents()
        return app, controller

    def test_login_button_copies_link_on_gui_thread_and_cancels_wait(self):
        from pilot_core import ui_widget as ui
        app, controller = self.make_controller()
        url = "https://auth.openai.com/oauth/authorize?state=local-fixture"
        browser_calls = []

        def browser(link):
            browser_calls.append((threading.get_ident(), link))
            return True

        def pending_login(*, cancel_event, on_auth_url):
            on_auth_url(url)
            if cancel_event.wait(3):
                raise vault.VaultError("已取消官方登录。")
            raise AssertionError("second click did not cancel the pending login")

        with patch.object(ui.webbrowser, "open", side_effect=browser), \
             patch.object(vault, "isolated_oauth_login", autospec=True, side_effect=pending_login) as login:
            controller.popup.login_button.click()
            self.wait_for_ui(app, lambda: "无痕窗口" in controller.popup.feedback.text())
            self.assertEqual(browser_calls, [(threading.get_ident(), url)])
            self.assertEqual(app.clipboard().text(), url)
            self.assertTrue(controller.popup.login_button.isEnabled())
            self.assertIn("取消等待登录", controller.popup.login_button.text())
            controller.popup.login_button.click()
            self.wait_for_ui(app, lambda: not controller.busy)
            self.assertEqual(controller.popup.feedback.text(), "已取消官方登录。")
            self.assertNotIn("取消", controller.popup.login_button.text())
            self.assertTrue(controller.popup.login_button.isEnabled())
            login.assert_called_once()

    def test_duplicate_login_hint_survives_automatic_refresh(self):
        app, controller = self.make_controller()
        with patch.object(vault, "isolated_oauth_login", autospec=True, return_value={"already_existed": True}):
            controller.popup.login_button.click()
            self.wait_for_ui(app, lambda: not controller.busy)
        self.assertIn("已更新现有账号凭据", controller.popup.feedback.text())
        self.assertIn("无痕窗口", controller.popup.feedback.text())

    def test_file_dialog_docking_poll_keeps_popup_visible_and_imports_selection(self):
        from pilot_core import ui_widget as ui
        app, controller = self.make_controller()
        imported = self.root / "new-account.json"
        imported.write_bytes(b'{"tokens":{"account_id":"imported","access_token":"test-only"}}')
        rect = win_dock.Rect(0, 0, 1920, 1080)
        obstacle = win_dock.DockTarget(1, rect, "", rect, occluders=(rect,), work=rect)
        controller.floating = False
        observed = []

        def dialog(*args):
            controller.position()  # A native dialog has taken the foreground.
            observed.append((controller.in_dialog, controller.popup.isVisible()))
            return str(imported), "JSON (*.json)"

        with patch.object(win_dock, "find_codex_window", return_value=obstacle), \
             patch.object(ui.QFileDialog, "getOpenFileName", side_effect=dialog):
            controller.popup.import_button.click()
        self.assertEqual(observed, [(True, True)])
        self.assertFalse(controller.in_dialog)
        self.wait_for_ui(app, lambda: not controller.busy)
        self.assertEqual([row["account_key"] for row in vault.list_accounts()], ["imported"])

    def test_left_monitor_mixed_dpi_position_occlusion_and_restore(self):
        from PyQt5.QtCore import QPoint, QRect
        app, controller = self.make_controller()
        controller.floating = False
        self.assertEqual(controller.dock_timer.interval(), 50)
        controller.dock_timer.stop()
        native = win_dock.Rect(-1235, 0, 0, 2195)
        work = win_dock.Rect(-1235, 0, 0, 2135)
        right_window = win_dock.Rect(0, 0, 2560, 1440)
        target = win_dock.DockTarget(1, native, r"\\.\DISPLAY2", native, (), work, dpi=144)
        left, right = Mock(), Mock()
        for screen, name, geo, dpr in (
                (right, "Landscape", QRect(0, 0, 2560, 1440), 1.0),
                (left, "Portrait", QRect(-1235, 0, 823, 1463), 1.5)):
            screen.name.return_value = name
            screen.geometry.return_value = screen.availableGeometry.return_value = geo
            screen.devicePixelRatio.return_value = dpr
        self.enterContext(patch.object(app, "screens", return_value=[right, left]))
        self.enterContext(patch.object(app, "primaryScreen", return_value=right))
        handles = []
        for widget in (controller.pill, controller.popup):
            handle = Mock()
            handle.screen.return_value = right
            handle.setScreen.side_effect = lambda screen, h=handle: setattr(h.screen, "return_value", screen)
            self.enterContext(patch.object(widget, "windowHandle", return_value=handle))
            handles.append(handle)
        find = self.enterContext(patch.object(win_dock, "find_codex_window", return_value=target))
        controller.position()
        pill, popup = controller.pill, controller.popup
        self.assertEqual(pill.pos(), QPoint(-1235 + 823 - 235 - pill.width(), 6))
        self.assertLess(popup.geometry().right(), 0)
        self.assertTrue(pill.isVisible() and popup.isVisible())
        for handle in handles:
            handle.setScreen.assert_called_once_with(left)
        with patch.object(pill, "move") as move_pill, patch.object(popup, "move") as move_popup:
            find.return_value = replace(target, occluders=(right_window,))
            controller.position()
            self.assertTrue(pill.isVisible() and popup.isVisible())
            move_pill.assert_not_called()
            move_popup.assert_not_called()

        # Cover one native pixel, then move it just outside the pill's right edge.
        right_edge = native.left + int((pill.x() - native.left) * 1.5 + .5) + int(pill.width() * 1.5 + .5)
        find.return_value = replace(target, occluders=(right_window, win_dock.Rect(right_edge - 1, 9, right_edge, 10)))
        controller.position()
        self.assertFalse(pill.isVisible() or popup.isVisible())
        find.return_value = replace(target, occluders=(win_dock.Rect(right_edge, 9, right_edge + 1, 10),))
        controller.position()
        self.assertTrue(pill.isVisible() and popup.isVisible())

        # An overlap below the title bar temporarily hides only the expanded panel.
        find.return_value = replace(target, occluders=(win_dock.Rect(-1235, 80, 0, 100),))
        controller.position()
        self.assertTrue(pill.isVisible())
        self.assertFalse(popup.isVisible())
        find.return_value = target
        controller.position()
        self.assertTrue(popup.isVisible())
        popup.collapse_button.click()
        controller.position()
        self.assertTrue(pill.isVisible())
        self.assertFalse(popup.isVisible())

        find.return_value = replace(target, bounds=win_dock.Rect(-1235, 0, -200, 1000))
        controller.position()
        self.assertEqual(pill.x(), -1235 + 245)

    def test_three_accounts_shrink_scroll_area_below_pill(self):
        app, controller = self.make_controller()
        controller.floating = False
        controller.dock_timer.stop()
        screen = app.primaryScreen()
        monitor = win_dock.Rect(0, 0, 1200, 1000)
        work = win_dock.Rect(0, 0, 1200, 720)
        target = win_dock.DockTarget(1, monitor, screen.name(), monitor, (), work)
        find = self.enterContext(patch.object(win_dock, "find_codex_window", return_value=target))
        snapshot = models.normalize_rate_limits({"rateLimits": {"planType": "pro", "primary": {
            "usedPercent": 20, "windowDurationMins": 10080}}})
        rows = [{"account_key": str(i), "label": f"账号 {i}", "last_quota_snapshot": snapshot}
                for i in range(3)]
        pill, popup = controller.pill, controller.popup
        popup.set_data(rows, {})
        controller.position()
        first_height = popup.scroll.height()
        find.return_value = replace(target, bounds=win_dock.Rect(0, 145, 1200, 900))
        controller.position()
        app.processEvents()
        self.assertEqual(popup.y(), pill.y() + pill.height() + 6)
        self.assertLessEqual(popup.y() + popup.height(), work.bottom - 12)
        self.assertLess(popup.scroll.height(), first_height)
        self.assertGreater(popup.scroll.height(), 0)
        self.assertGreater(popup.scroll.verticalScrollBar().maximum(), 0)
        self.assertEqual(popup.body_scroll.verticalScrollBar().maximum(), 0)

        # Even the fixed controls cannot fit in this gap. Keep the close button
        # accessible and allow the footer to be reached by scrolling the body.
        short_work = win_dock.Rect(0, 0, 1200, 460)
        find.return_value = replace(target, work=short_work, bounds=win_dock.Rect(0, 214, 1200, 800))
        controller.position()
        app.processEvents()
        self.assertEqual(popup.y(), pill.y() + pill.height() + 6)
        self.assertLessEqual(popup.y() + popup.height(), short_work.bottom - 12)
        self.assertGreater(popup.scroll.height(), 0)
        self.assertGreater(popup.body_scroll.verticalScrollBar().maximum(), 0)
        self.assertTrue(popup.collapse_button.isVisible())

        find.return_value = target
        controller.position()
        app.processEvents()
        self.assertEqual(popup.scroll.height(), first_height)
        self.assertEqual(popup.body_scroll.verticalScrollBar().maximum(), 0)

    def test_masked_emails_and_card_rename_update_vault_pill_and_panel(self):
        from PyQt5.QtWidgets import QLabel, QPushButton
        from pilot_core import ui_widget as ui
        for local, expected in (("devmain23", "dev•••23"), ("devmain88", "dev•••88"),
                                ("abcde", "abc•••de"), ("abcd", "ab•••d"), ("abc", "ab•••c")):
            self.assertEqual(ui.account_name({"email": local + "@example.com"}), expected + "@example.com")
        claims = base64.urlsafe_b64encode(b'{"email":"devmain23@example.com"}').decode().rstrip("=")
        auth = {"tokens": {"account_id": "primary", "access_token": "fixture",
                           "id_token": f"test.{claims}.sig"}, "workspace_name": "设计组"}
        (self.home / "auth.json").write_text(json.dumps(auth), encoding="utf-8")
        app, controller = self.make_controller()

        def edit():
            return next(b for b in controller.popup.scroll.widget().findChildren(QPushButton)
                        if b.accessibleName() == "修改备注")

        def input_label(parent, title, prompt, *, text):
            self.assertIs(parent, controller.popup)
            self.assertTrue(controller.in_dialog)
            controller.position()
            self.assertTrue(parent.isVisible())
            return "主力号 1", True

        with patch.object(ui.QInputDialog, "getText", side_effect=input_label):
            edit().click()
            self.wait_for_ui(app, lambda: not controller.busy)
        self.assertFalse(controller.in_dialog)
        self.assertEqual(vault.list_accounts()[0]["label"], "主力号 1")
        self.assertIn("主力号 1", [w.text() for w in controller.pill.findChildren(QLabel)])
        titles = [w.text() for w in controller.popup.scroll.widget().findChildren(QLabel)]
        self.assertIn("主力号 1", titles)
        self.assertIn("dev•••23@example.com · 设计组", titles)
        with patch.object(ui.QInputDialog, "getText", return_value=("取消输入", False)):
            edit().click()
        self.assertEqual(vault.list_accounts()[0]["label"], "主力号 1")

    def test_remove_card_confirms_named_snapshot_and_reloads_only_local_accounts(self):
        from PyQt5.QtWidgets import QFrame, QLabel, QPushButton
        from pilot_core import ui_widget as ui
        auth_path = self.home / "auth.json"
        for key, label in (("active", "主力号"), ("spare", "备用号"), ("keep", "工作号")):
            path = auth_path if key == "active" else self.root / (key + ".json")
            path.write_text(json.dumps({"tokens": {"account_id": key, "access_token": "fixture-" + key}}))
            vault.import_auth_file(path, label=label)
        active_bytes = auth_path.read_bytes()
        app, controller = self.make_controller()
        popup = controller.popup

        def card_labels(card):
            return [label.text() for label in card.findChildren(QLabel)]

        def cards():
            return popup.scroll.widget().findChildren(QFrame, "account")

        active, spare, keep = (next(c for c in cards() if label in card_labels(c))
                               for label in ("主力号", "备用号", "工作号"))
        self.assertNotIn("移除", [b.text() for b in active.findChildren(QPushButton)])
        self.assertIn("●  当前使用", card_labels(active))
        self.assertEqual(popup.width(), 440)
        for card in (spare, keep):
            actions = {b.text(): b for b in card.findChildren(QPushButton)}
            remove, switch = actions["移除"], actions["一键切换"]
            self.assertEqual(remove.toolTip(), "从本地保险箱移除此账号快照")
            self.assertLess(remove.geometry().right(), switch.x())
            self.assertLess(switch.geometry().right(), card.width())
            self.assertGreaterEqual(switch.width(), switch.minimumSizeHint().width())
        remove_button = next(b for b in spare.findChildren(QPushButton) if b.text() == "移除")

        with patch.object(ui, "RemoveAccountDialog") as dialog:
            popup.remove_requested.emit("active")
            for flag in ("busy", "closing", "in_dialog"):
                with patch.object(controller, flag, True):
                    popup.remove_requested.emit("spare")
            dialog.assert_not_called()

        choices = iter(("取消", "确认移除"))
        observed = []

        def choose(dialog):
            # Exercise the real buttons and their roles without blocking on a human click.
            dialog.show()
            controller.position()
            buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
            observed.append((dialog.findChild(QLabel).text(), buttons["取消"].isDefault(),
                             controller.in_dialog, popup.isVisible()))
            choice = next(choices)
            buttons[choice].click()
            return dialog.result()

        controller.floating = False
        controller.dock_timer.stop()
        rect = win_dock.Rect(0, 0, 1920, 1080)
        covered = win_dock.DockTarget(1, rect, "", rect, occluders=(rect,), work=rect)
        with patch.object(ui.RemoveAccountDialog, "exec_", choose), \
             patch.object(vault, "remove_account", wraps=vault.remove_account) as remove_snapshot, \
             patch.object(controller.client, "refresh_quotas") as refresh, \
             patch.object(popup, "activateWindow", wraps=popup.activateWindow) as activate:
            with patch.object(win_dock, "find_codex_window", return_value=covered) as find:
                remove_button.click()
                remove_snapshot.assert_not_called()
                self.assertFalse(controller.in_dialog)
                self.assertEqual(len(cards()), 3)
                self.assertEqual(len(vault.list_accounts()), 3)
                remove_button.click()
                find.assert_not_called()
            controller.floating = True
            self.wait_for_ui(app, lambda: not controller.busy)
            remove_snapshot.assert_called_once_with("spare")
            refresh.assert_not_called()
            self.assertEqual(activate.call_count, 2)

        prompt = "确定从本地保险箱移除账号「备用号」吗？（不会影响远端 OpenAI 账号）"
        self.assertEqual(observed, [(prompt, True, True, True)] * 2)
        self.assertFalse(controller.in_dialog)
        self.assertEqual({a["account_key"] for a in vault.list_accounts()}, {"active", "keep"})
        self.assertFalse((self.state / "profiles" / "spare.json").exists())
        self.assertEqual(auth_path.read_bytes(), active_bytes)
        self.assertEqual(len(cards()), 2)
        labels = [text for card in cards() for text in card_labels(card)]
        self.assertIn("主力号", labels)
        self.assertIn("工作号", labels)
        self.assertNotIn("备用号", labels)
        self.assertIn("主力号", [w.text() for w in controller.pill.findChildren(QLabel)])

    def test_native_health_compares_real_stack_style_and_physical_bounds(self):
        windows = win_dock._Windows.__new__(win_dock._Windows)
        widget, codex = 51, 72
        expected = win_dock.Rect(-940, 11, -432, 67)
        windows.callback = lambda visit: visit
        windows.owner_pid = Mock(return_value=os.getpid())
        windows.visible = Mock(return_value=True)
        windows.set_window_pos = Mock(return_value=True)
        for order, style, dx, dy, heal in (
                ([900, widget, codex], 8, 0, 0, False),
                ([900, codex, widget], 8, 0, 0, True),
                ([widget, codex], 0, 0, 0, True),
                ([widget, codex], 8, 3, -3, False),
                ([widget, codex], 8, 4, 0, True),
                ([widget, codex], 8, 0, -4, True)):
            with self.subTest(order=order, style=style, dx=dx, dy=dy):
                def enumerate_windows(visit, _):
                    for handle in order:
                        if not visit(handle, 0):
                            break

                def get_rect(handle, pointer):
                    r = pointer._obj
                    r.left, r.right = expected.left + dx, expected.right + dx
                    r.top, r.bottom = expected.top + dy, expected.bottom + dy
                    return True

                windows.enumerate = enumerate_windows
                windows.window_long = Mock(return_value=style)
                windows.rect = get_rect
                windows.set_window_pos.reset_mock()
                self.assertEqual(windows.check_and_heal(widget, codex, expected, False), heal)
                if heal:
                    windows.set_window_pos.assert_called_once_with(widget, -1, -940, 11, 508, 56, 0x0050)
                else:
                    windows.set_window_pos.assert_not_called()
        windows.owner_pid.return_value = os.getpid() + 1
        windows.set_window_pos.reset_mock()
        self.assertFalse(windows.check_and_heal(widget, codex, expected, True))
        windows.set_window_pos.assert_not_called()

    def test_native_heal_resyncs_qt_even_if_position_and_visibility_match(self):
        from PyQt5.QtCore import QPoint, QSize
        from pilot_core import ui_widget as ui
        widget, screen = Mock(), Mock()
        widget.isVisible.return_value = True
        widget.pos.return_value = pos = QPoint(-1110, 6)
        widget.size.return_value = size = QSize(290, 32)
        widget.winId.return_value = 22
        handle = widget.windowHandle.return_value
        handle.screen.return_value = screen
        rect = win_dock.Rect(-1010, 11, -502, 67)
        with patch.object(win_dock, "check_and_heal_window", side_effect=[True, False]) as check:
            for _ in range(2):
                ui._place_window(widget, screen, pos, True, native_rect=rect, target_hwnd=99)
            self.assertEqual(check.call_count, 2)
            check.assert_called_with(22, 99, rect, force=False)
            ui._place_window(widget, screen, pos, False, native_rect=rect, target_hwnd=99)
            self.assertEqual(check.call_count, 2)
        handle.setScreen.assert_called_once_with(screen)
        handle.resize.assert_called_once_with(size)
        widget.move.assert_called_once_with(pos)
        widget.activateWindow.assert_not_called()

    def test_second_cli_live_summons_locked_controller_and_tray_resets_position(self):
        from PyQt5.QtCore import QPoint
        from pilot_core import ui_widget as ui
        self.assertFalse(installer.summon_live(self.state))
        with installer.live_instance() as signals:
            app, controller = self.make_controller(should_summon=signals.should_summon)
            controller.dock_timer.stop()
            controller.floating = False
            controller.offset = QPoint(44, 80)
            controller.popup.hide()
            rect = win_dock.Rect(0, 0, 1200, 900)
            target = win_dock.DockTarget(1, rect, app.primaryScreen().name(), rect, (rect,), rect)
            with patch.object(win_dock, "find_codex_window", return_value=target):
                controller.position()
                self.assertFalse(controller.pill.isVisible())
                cli_run = subprocess.run([sys.executable, cli.__file__, "live"], capture_output=True,
                                         text=True, encoding="utf-8", timeout=5)
                self.assertEqual(cli_run.returncode, 0, cli_run.stderr)
                self.assertEqual(cli_run.stdout.strip(), "已唤醒正在运行的额度顶栏")
                self.assertTrue(signals.summon_file.is_file())
                controller.in_dialog = True
                controller.position()
                self.assertTrue(signals.summon_file.is_file())
                controller.in_dialog = False
                with patch.object(ui, "_place_window", side_effect=RuntimeError("screen removed mid-summon")):
                    controller.position()
                self.assertFalse(signals.summon_file.exists())
                self.assertTrue(controller.resume_popup)
                self.assertEqual(controller.offset, QPoint())
                for _ in range(2):
                    controller.position()
                    self.assertTrue(controller.pill.isVisible() and controller.popup.isVisible())
                controller.popup.collapse_button.click()
                controller.position()
                self.assertFalse(controller.pill.isVisible() or controller.popup.isVisible())
            controller.floating = True
            controller.offset = QPoint(-200, 80)
            next(a for a in controller.menu.actions() if a.text() == "重置顶栏位置").trigger()
            self.assertEqual(controller.offset, QPoint())
            self.assertFalse(controller.popup.isVisible())
            self.assertTrue(installer.summon_live(self.state))
        self.assertFalse(signals.summon_file.exists())
        self.assertFalse(installer.summon_live(self.state))

    def test_hotplug_slot_recovers_from_deleted_screen_and_caps_sanitized_log(self):
        from pilot_core import ui_widget as ui
        app, controller = self.make_controller()
        controller.dock_timer.stop()
        controller.floating = False
        health = self.state / "runtime-health.log"
        health.write_bytes(b"old record\n" * 6500)
        with patch.object(win_dock, "find_codex_window", side_effect=[RuntimeError("secret-path-token"), None]):
            app.primaryScreenChanged.emit(app.primaryScreen())
            self.assertTrue(controller._force_dock)
            self.wait_for_ui(app, lambda: health.stat().st_size <= 65536)
            self.assertTrue(controller._force_dock)
            controller.position()
        self.assertFalse(controller._force_dock)
        self.assertTrue(controller.pill.isVisible())
        contents = health.read_text(encoding="ascii")
        self.assertIn("position RuntimeError", contents)
        self.assertNotIn("secret", contents)
        with patch.object(ui, "_tray_icon", side_effect=OSError("secret")), \
             patch.object(controller, "run", side_effect=RuntimeError("secret")), \
             patch.object(controller.popup, "set_busy", side_effect=RuntimeError("secret")):
            controller.render_tray()
            controller.refresh()
            controller.finish(None, None, "test")
        contents = health.read_text(encoding="ascii")
        for entry in ("render_tray OSError", "refresh RuntimeError", "finish RuntimeError"):
            self.assertIn(entry, contents)
        self.assertNotIn("secret", contents)

    def test_watchdog_replaces_blocked_worker_and_ignores_its_late_result(self):
        app, controller = self.make_controller()
        old_started, new_started = threading.Event(), threading.Event()
        old_release, new_release = threading.Event(), threading.Event()
        self.addCleanup(old_release.set)
        self.addCleanup(new_release.set)
        delivered = []
        controller.completed.connect(lambda data, error, title, gen: delivered.append(title))

        def wait_for_release(started, release, marker):
            started.set()
            release.wait(5)
            return [], {"marker": marker}

        controller.run("old", lambda: wait_for_release(old_started, old_release, "old"))
        self.assertTrue(old_started.wait(1))
        controller.busy_since = clock.monotonic() - 46
        for protected in ("login_pending", "in_dialog"):
            with patch.object(controller, protected, True):
                controller.position()
                self.assertTrue(controller.busy)
        controller.position()
        self.assertFalse(controller.busy)
        with patch.object(controller, "refreshed_accounts",
                          side_effect=lambda: wait_for_release(new_started, new_release, "new")):
            controller.refresh_timer.timeout.emit()
            self.assertTrue(new_started.wait(1))
            old_release.set()
            self.wait_for_ui(app, lambda: "old" in delivered)
            self.assertTrue(controller.busy)
            self.assertNotEqual(controller.telemetry_data.get("marker"), "old")
            new_release.set()
            self.wait_for_ui(app, lambda: not controller.busy)
        self.assertEqual(controller.telemetry_data, {"marker": "new"})
        self.assertIn("worker TimeoutError", (self.state / "runtime-health.log").read_text())

    def test_timed_out_best_account_lookup_cannot_switch_after_recovery(self):
        app, controller = self.make_controller()
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        done = []
        controller.completed.connect(lambda *args: done.append(True))

        def delayed_lookup(**kwargs):
            started.set()
            release.wait(5)

        with patch.object(controller.client, "refresh_quotas", side_effect=delayed_lookup), \
             patch.object(vault, "switch_account") as switch:
            controller.switch("best")
            self.assertTrue(started.wait(1))
            controller.busy_since = clock.monotonic() - 46
            controller.position()
            release.set()
            self.wait_for_ui(app, lambda: done)
            self.assertFalse(controller.busy)
            switch.assert_not_called()
