"""走通 ths-readonly 的三种入口、本机接收页和导出，不访问真实账号。"""
import contextlib
import http.client
import io
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import openpyxl

import ths

STOCKS = {"errorCode": 0, "result": [{"code": "000001", "marketid": 33}]}
GROUPS = {"status_code": 0, "data": {"ids": "0_1,1_2", "group_list": [
    {"id": "0_1", "name": "普通", "content": "600000|,17|", "num": 1}, {"id": "1_2", "name": "动态", "attrs": '{"question":"市盈率小于15"}'}]}}
PLATE = {"data": {"codes": [{"code": "300001", "market": "33"}]}}


class Lines(io.StringIO):
    """收集输出，并在本机地址出现时通知测试线程。"""

    def __init__(self):
        super().__init__()
        self.ready = threading.Semaphore(0)

    def write(self, text):
        size = super().write(text)
        for _ in re.findall(r"http://127\.0\.0\.1:\d+", text):
            self.ready.release()
        return size


def run_main(*args):
    out, err = io.StringIO(), io.StringIO()
    with patch("sys.argv", ["ths-readonly", *args]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ths.main()
    return code, out.getvalue(), err.getvalue()


class ManualPages(unittest.TestCase):
    def start(self, target):
        self.out, self.result = Lines(), []
        patcher = patch("sys.stdout", self.out)
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = threading.Thread(target=lambda: self.result.append(target()), daemon=True)
        thread.start()
        return thread

    def port(self):
        self.assertTrue(self.out.ready.acquire(timeout=5), "没有显示本机地址")
        return int(re.findall(r"http://127\.0\.0\.1:(\d+)", self.out.getvalue())[-1])

    def send(self, port, method="POST", path="/", body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body, headers)
            res = conn.getresponse()
            return res.status, res.read().decode(), res.headers
        finally:
            conn.close()

    def test_manual_mode_reads_every_step(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out.xlsx"
            with patch("sys.argv", ["ths-readonly", "--chrome", "--details", "--xlsx", str(path)]):
                thread = self.start(ths.main)
                for title, data in [("我的自选", STOCKS), ("分组", GROUPS), ("动态分组", PLATE)]:
                    port = self.port()
                    status, page, headers = self.send(port, "GET")
                    self.assertEqual(status, 200)
                    self.assertIn(f"<h1>{title}</h1>", page)
                    self.assertIn("https://", page)
                    if title == "动态分组":
                        self.assertIn(urlencode({"query": "市盈率小于15"}), page)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                    self.assertEqual(self.send(port, body=urlencode({"data": json.dumps(data)}),
                                               Origin=f"http://127.0.0.1:{port}")[0], 200)
                thread.join(5)
            self.assertEqual(self.result, [0])
            self.assertIn("接口返回 2 个分组，其中 0 个分组未获取完整明细", self.out.getvalue())
            book = openpyxl.load_workbook(path)
            rows = [row[:3] for row in book.active.iter_rows(min_row=2, values_only=True)]
            book.close()
            self.assertEqual(rows, [("我的自选", "000001", "33"), ("普通", "600000", "17"),
                                    ("动态", "300001", "33")])

    def test_receiver_rejects_foreign_or_invalid_input(self):
        thread = self.start(lambda: ths.receive_json("我的自选", ths.ROUTES["我的自选"]))
        port = self.port()
        origin = f"http://127.0.0.1:{port}"
        good = urlencode({"data": "{}"})
        self.assertEqual(self.send(port, "GET", "/other")[0], 404)
        self.assertEqual(self.send(port, "GET", Host="evil.test")[0], 404)
        for label, body, headers in [
            ("其他来源", good, {"Origin": "https://evil.test"}), ("缺少来源", good, {}),
            ("其他主机", good, {"Origin": origin, "Host": "evil.test"}),
            ("空内容", "", {"Origin": origin}), ("非 JSON", "data=x", {"Origin": origin}),
            ("非对象", "data=%5B%5D", {"Origin": origin}),
            ("嵌套过深", "data=" + "[" * 200000, {"Origin": origin}),
            ("声明长度过大", "x", {"Origin": origin, "Content-Length": "4000001"}),
        ]:
            with self.subTest(label):
                self.assertEqual(self.send(port, body=body, **headers)[0], 400)
        self.assertTrue(thread.is_alive())
        self.assertEqual(self.send(port, body=good, Origin=origin)[0], 200)
        thread.join(5)
        self.assertEqual(self.result, [{}])

    def test_receiver_timeout(self):
        with patch("ths.time.monotonic", side_effect=[0, 301]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ths.QueryError, "超时"):
            ths.receive_json("我的自选", ths.ROUTES["我的自选"])


class MainTests(unittest.TestCase):
    def test_default_mode_and_exit_codes(self):
        cases = [([("我的自选", [("1", "33")]), ("组", [])], 0),
                 ([("我的自选", []), ("组", None)], 1), ([("我的自选", [])], 1)]
        for result, expected in cases:
            with self.subTest(result=result), patch("ths.login", return_value=result):
                self.assertEqual(run_main("--details")[0], expected)

    def test_failures_hide_details(self):
        for error in (RuntimeError("private-value"), KeyboardInterrupt(), EOFError(),
                      ths.QueryError("可读原因")):
            with self.subTest(error=error), patch("ths.login", side_effect=error):
                code, out, err = run_main()
                self.assertEqual((code, out), (2, ""))
                self.assertNotIn("private-value", err)
        self.assertIn("可读原因", err)

    def test_export_path_checked_before_login(self):
        with tempfile.TemporaryDirectory() as folder, patch("ths.login") as login:
            used = Path(folder) / "used.xlsx"
            used.touch()
            for path in (used, Path(folder) / "out.csv", Path(folder) / "absent" / "out.xlsx"):
                err = io.StringIO()
                with self.subTest(path=path), patch("sys.argv", ["ths-readonly", "--xlsx", str(path)]), \
                        contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                    ths.main()
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("不存在的 .xlsx 文件", err.getvalue())
            login.assert_not_called()

    def test_modes_are_exclusive(self):
        with self.assertRaises(SystemExit):
            run_main("--chrome", "--chrome-auto")

    def test_export_marks_empty_and_missing_groups(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "out.xlsx"
            result = [("我的自选", [("000001", "33")]), ("空", []), ("缺", None)]
            with patch("ths.login", return_value=result):
                self.assertEqual(run_main("--anonymous", "--xlsx", str(path))[0], 1)
            book = openpyxl.load_workbook(path)
            notes = [row[3] or "" for row in book.active.iter_rows(min_row=2, values_only=True)]
            book.close()
            self.assertEqual(notes, ["", "空组", "未获取"])


class DynamicTests(unittest.TestCase):
    def query(self, **fields):
        group = {"id": "1_2", "name": "组名", **fields}
        http, err = Mock(), io.StringIO()
        packets = STOCKS, {"status_code": 0, "data": {"group_list": [group]}}, PLATE
        http.get.side_effect = [Mock(status=200, json=Mock(return_value=x)) for x in packets]
        with contextlib.redirect_stderr(err):
            result = ths.read(http)
        self.assertEqual(result[1], ("组名", [("300001", "33")]))
        return http.get.call_args.kwargs["params"]["query"], err.getvalue()

    def test_uses_original_condition(self):
        for fields in ({"attrs": '{"question":"原始条件"}'}, {"attrs": {"question": "原始条件"}},
                       {"question": "原始条件"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.query(**fields), ("原始条件", ""))

    def test_warns_when_condition_missing(self):
        for fields in ({}, {"attrs": '{"question":""}'}, {"attrs": "not-json"}, {"attrs": "[]"}):
            with self.subTest(fields=fields):
                query, warning = self.query(**fields)
                self.assertEqual(query, "组名")
                self.assertIn("成员可能不准", warning)


class LoginTests(unittest.TestCase):
    def test_missing_chrome_is_explained(self):
        from playwright.sync_api import Error
        with patch("playwright.sync_api.sync_playwright") as runner:
            launch = runner.return_value.__enter__.return_value.chromium.launch
            launch.side_effect = Error("Chromium distribution 'chrome' is not found at /opt/x")
            code, _, err = run_main()
        self.assertEqual(code, 2)
        self.assertIn("未找到 Chrome", err)
        self.assertNotIn("/opt/x", err)

    def test_login_reads_with_browser_session(self):
        replies = [Mock(status=200, json=Mock(return_value=x)) for x in (STOCKS, GROUPS, PLATE)]
        with patch("playwright.sync_api.sync_playwright") as runner, patch("ths.open_login"), \
                patch("builtins.input") as prompt:
            browser = runner.return_value.__enter__.return_value.chromium.launch.return_value
            context = browser.new_context.return_value
            context.new_page.return_value.url = ths.HOME
            context.new_page.return_value.goto.return_value.status = 200
            context.request.get.side_effect = replies
            result = ths.login()
        prompt.assert_called_once()
        self.assertEqual([name for name, _ in result], ["我的自选", "普通", "动态"])
        for reply in replies:
            reply.dispose.assert_called_once()
        browser.close.assert_called_once()

    def test_home_redirect_stops(self):
        with patch("playwright.sync_api.sync_playwright") as runner:
            browser = runner.return_value.__enter__.return_value.chromium.launch.return_value
            browser.new_context.return_value.new_page.return_value.url = "https://evil.test/"
            with self.assertRaisesRegex(ths.QueryError, "跳转"):
                ths.login()
        browser.close.assert_called_once()

    def page(self, needed_clicks):
        """模拟首页脚本加载完之前，前几次点击没有反应。"""
        page = Mock(url=ths.HOME)
        page.context.pages, page.frames = [page], [page]
        click = page.get_by_role.return_value.click
        page.get_by_text.return_value.first.is_visible.return_value = False
        page.locator.return_value.first.is_visible.side_effect = lambda: click.call_count >= needed_clicks
        return page, click

    def test_click_before_page_script_ready_is_repeated(self):
        page, click = self.page(2)
        ths.open_login(page)
        self.assertEqual(click.call_count, 2)

    def test_login_form_never_appears(self):
        page, click = self.page(1000)
        with self.assertRaisesRegex(ths.QueryError, "未检测到"):
            ths.open_login(page)
        self.assertLess(click.call_count, 10)

    def test_no_second_click_after_leaving_home(self):
        page, click = self.page(1000)
        click.side_effect = lambda **_: setattr(page, "url", "https://upass.10jqka.com.cn/login")
        with self.assertRaises(ths.QueryError):
            ths.open_login(page)
        click.assert_called_once()


if __name__ == "__main__":
    unittest.main()
