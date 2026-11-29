"""原生窗口标题栏跟随应用内深浅主题。"""

import os
import sys
import unittest
import unittest.mock

from script_chainer.webui.server import ThemeRequest, create_app
from script_chainer.win_exe import titlebar


class TitlebarThemeTest(unittest.TestCase):

    def test_returns_false_without_window(self):
        with unittest.mock.patch.object(titlebar, 'find_webview_window', return_value=None):
            self.assertFalse(titlebar.apply_titlebar_theme('dark', retry=False))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows only')
    def test_find_window_skips_tray_hidden_and_explorer(self):
        fake_gui = unittest.mock.MagicMock()
        fake_gui.IsWindowVisible.return_value = True
        fake_gui.GetWindowText.side_effect = lambda hwnd: {
            1: 'OneDragon ScriptChainer Plus',
            2: 'OneDragon ScriptChainer Plus',
            3: 'Another Window',
            4: 'OneDragon ScriptChainer Plus - 文件资源管理器',
        }[hwnd]
        fake_gui.GetClassName.side_effect = lambda hwnd: {
            1: 'WindowsForms10.Window.8.app.0.fake',
            2: titlebar._TRAY_WINDOW_CLASS,
            3: 'WindowsForms10.Window.8.app.0.fake',
            4: titlebar._EXPLORER_WINDOW_CLASS,
        }[hwnd]
        fake_gui.EnumWindows.side_effect = (
            lambda callback, param: [callback(hwnd, param) for hwnd in (1, 2, 3, 4)]
        )
        fake_process = unittest.mock.MagicMock()
        fake_process.GetWindowThreadProcessId.side_effect = lambda hwnd: (
            (0, os.getpid() if hwnd == 1 else os.getpid() + 1000)
        )
        with unittest.mock.patch.dict(sys.modules, {
            'win32gui': fake_gui, 'win32process': fake_process,
        }):
            self.assertEqual(titlebar.find_webview_window(), 1)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows only')
    def test_apply_passes_dark_flag(self):
        for theme, expected in (('dark', True), ('light', False), ('other', True)):
            with self.subTest(theme=theme):
                with unittest.mock.patch.object(
                    titlebar, 'find_webview_window', return_value=123,
                ), unittest.mock.patch.object(
                    titlebar, 'set_dark_mode', return_value=True,
                ) as setter:
                    self.assertTrue(titlebar.apply_titlebar_theme(theme, retry=False))
                    setter.assert_called_once_with(123, expected)


class ThemeApiTest(unittest.TestCase):

    @staticmethod
    def _endpoint(app):
        return next(
            route.endpoint for route in app.routes
            if getattr(route, 'path', '') == '/api/theme' and hasattr(route, 'endpoint')
        )

    def test_endpoint_notifies_callback(self):
        seen = []
        endpoint = self._endpoint(create_app(on_theme_change=seen.append))
        self.assertEqual(endpoint(ThemeRequest(theme='light')), {'theme': 'light'})
        self.assertEqual(seen, ['light'])
        self.assertEqual(endpoint(ThemeRequest(theme='unknown')), {'theme': 'dark'})
        self.assertEqual(seen, ['light', 'dark'])

    def test_endpoint_without_callback(self):
        endpoint = self._endpoint(create_app())
        self.assertEqual(endpoint(ThemeRequest(theme='dark')), {'theme': 'dark'})


if __name__ == '__main__':
    unittest.main()
