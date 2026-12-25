import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import ths


def response(data, status=200):
    obj = Mock(status=status)
    obj.json.return_value = data
    return obj


class ReadOnly(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.groups = [
            {"id": "0_2", "name": "=1+1", "content": "000001|600000|,33|17|"},
            {"id": "1_2", "name": "行业", "content": ""},
        ]
        self.http.get.side_effect = [
            response({"errorCode": 0, "result": [{"code": "000001", "marketid": 33}]}),
            response({"status_code": 0, "data": {"group_list": self.groups}}),
            response({"data": {"codes": [{"code": "600000", "market": 17}]}}),
        ]

    def test_lists(self):
        result = ths.read(self.http)
        self.assertEqual(result, [("我的自选", [("000001", "33")]),
                                  ("=1+1", [("000001", "33"), ("600000", "17")]),
                                  ("行业", [("600000", "17")])])
        self.assertEqual(len(self.http.method_calls), 3)
        for name, args, kw in self.http.method_calls:
            self.assertEqual(name, "get")
            self.assertEqual(kw["max_redirects"], 0)
            self.assertTrue(args[0].startswith("https://"))
            self.assertNotIn("headers", kw)

    def test_deny_other_routes(self):
        for key in ["upload", "share", "delete", "https://example.com/"]:
            with self.assertRaises(ValueError):
                ths.fetch(self.http, key)
        self.http.get.assert_not_called()

    def test_errors(self):
        for item in [response({}, 302), response({"errorCode": 1}), response({}),
                     RuntimeError("private-value")]:
            self.http.get.side_effect = [item]
            with self.assertRaises(ths.QueryError) as err:
                ths.read(self.http)
            self.assertNotIn("private-value", str(err.exception))

    def test_partial(self):
        self.http.get.side_effect = [response({"errorCode": 0,"result": []}),
                                     response({"status_code": 0,"data": {"group_list": self.groups}}),
                                     response({"data": None})]
        self.assertIsNone(ths.read(self.http)[2][1])

    def test_export(self):
        import openpyxl
        with tempfile.TemporaryDirectory() as d:
            f = Path(d)/"out.xlsx"
            result = ths.read(self.http)
            ths.export(f, result)
            with self.assertRaises(FileExistsError):
                ths.export(f, result)
            book = openpyxl.load_workbook(f)
            self.assertEqual(book.active["A3"].data_type, "s")
            self.assertEqual(book.active["B3"].value, "000001")
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            book.close()

    def test_unknown_options_redacted(self):
        import io
        from unittest.mock import patch
        with patch("sys.argv", ["ths", "--password", "private-value"]), \
                patch("sys.stderr", new_callable=io.StringIO) as err, \
                self.assertRaises(SystemExit):
            ths.main()
        self.assertNotIn("private-value", err.getvalue())

    def test_group_truncation(self):
        self.groups[0]["num"] = 3
        self.assertIsNone(ths.read(self.http)[1][1])

    def test_browser_closes_on_error(self):
        from unittest.mock import patch
        with patch("playwright.sync_api.sync_playwright") as runner, \
                patch("ths.open_login"), patch("builtins.input", side_effect=EOFError), self.assertRaises(EOFError):
            browser = runner.return_value.__enter__.return_value.chromium.launch.return_value
            page = browser.new_context.return_value.new_page.return_value
            page.url = ths.HOME
            page.goto.return_value.status = 200
            ths.login()
        browser.close.assert_called_once()

    def test_failed_home_never_prompts(self):
        from unittest.mock import patch
        with patch("playwright.sync_api.sync_playwright") as runner, patch("builtins.input") as prompt:
            ctx = runner.return_value.__enter__.return_value.chromium.launch.return_value.new_context.return_value
            page = ctx.new_page.return_value
            page.url = ths.HOME
            for code in (403, 200):
                page.goto.return_value.status = code
                page.get_by_role.return_value.wait_for.side_effect = TimeoutError
                with self.assertRaises(ths.QueryError):
                    ths.login()
                prompt.assert_not_called()
                ctx.request.get.assert_not_called()

    def test_login_dialog(self):
        page = Mock(url=ths.HOME)
        page.context.pages = [page]
        frame = Mock(url="https://upass.10jqka.com.cn/login")
        page.frames = [page, frame]
        page.get_by_text.return_value.first.is_visible.return_value = False
        page.locator.return_value.first.is_visible.return_value = False
        frame.get_by_text.return_value.first.is_visible.return_value = True
        with self.assertRaisesRegex(ths.QueryError, "拒绝"):
            ths.open_login(page)
        page.get_by_role.return_value.click.assert_called_once()
        frame.get_by_text.return_value.first.is_visible.return_value = False
        frame.locator.return_value.first.is_visible.return_value = True
        ths.open_login(page)

    def test_replaced_login_frame(self):
        from playwright.sync_api import Error
        page = Mock(url=ths.HOME)
        page.context.pages = [page]
        page.frames = [page]
        page.get_by_text.return_value.first.is_visible.side_effect = [Error("detached"), False]
        page.is_detached.return_value = True
        page.locator.return_value.first.is_visible.return_value = True
        ths.open_login(page)

    def test_browser_source_unpaged(self):
        from unittest.mock import patch
        data = [{"code": str(i), "marketid": 17} for i in range(102)]
        with patch("ths.receive_json", side_effect=[
            {"errorCode": 0, "result": data},
            {"status_code": 0, "data": {"ids": "0_2,1_2", "group_list": self.groups}},
            {"data": {"codes": [{"code": "C", "market": "33"}]}}
        ]) as receive:
            result = ths.read(None)
        self.assertEqual(len(result[0][1]), 102)
        self.assertEqual(result[2][1], [("C", "33")])
        self.assertIn("types=0%2C1", receive.call_args_list[1].args[1])

    def test_inconsistent_groups(self):
        self.http.get.side_effect = [response({"errorCode": 0,"result": []}),
                                     response({"status_code": 0,"data": {"ids": "2","group_list": []}})]
        with self.assertRaises(ths.QueryError):
            ths.read(self.http)

    def test_local_input(self):
        url = "http://127.0.0.1:3000"
        for origin in ("https://example.org", "null", ""):
            with self.assertRaises(ValueError):
                ths.parse_form(origin, url, b"data=%7B%7D")
        self.assertEqual(ths.parse_form(url, url, b"data=%7B%7D"), {})
        with self.assertRaises(ValueError):
            ths.parse_form(url, url, b"data=not-json")

    def test_missing_group_id(self):
        self.http.get.side_effect = [response({"errorCode": 0, "result": []}),
                                     response({"status_code": 0, "data": {
                                         "ids": "0_2,0_3", "group_list": self.groups[:1]}})]
        with self.assertRaises(ths.QueryError):
            ths.read(self.http)

    def test_dynamic_limit(self):
        self.http.get.side_effect = [response({"errorCode": 0, "result": []}),
                                     response({"status_code": 0, "data": {
                                         "group_list": self.groups[1:]}}),
                                     response({"data": {"codes": [
                                         {"code": str(i), "market": 33} for i in range(1000)]}})]
        self.assertIsNone(ths.read(self.http)[1][1])

    def read_groups(self, rows, plate=None):
        self.http.get.side_effect = [response({"errorCode": 0, "result": []}),
                                     response({"status_code": 0, "data": {"group_list": rows}}), response(plate)]
        return ths.read(self.http)[1:]

    def test_refused_dynamic_query_is_incomplete(self):
        plate = {"status_code": -100, "data": {"codes": []}}
        self.assertEqual(self.read_groups(self.groups[1:], plate), [("行业", None)])

    def test_blank_question_falls_back_to_attrs(self):
        self.assertEqual(ths.condition({"question": " ", "attrs": '{"question":"条件"}'}), "条件")

    def test_mismatched_markets_are_incomplete(self):
        for content in ("600000|000001|,17|", "600000|,17|33|", "600000"):
            with self.subTest(content):
                self.assertEqual(self.read_groups([{"id": "0_1", "name": "甲", "content": content}]), [("甲", None)])

    def test_duplicate_groups_stop(self):
        for other in ({"id": "0_1", "name": "乙"}, {"id": "0_2", "name": "甲"}):
            with self.subTest(other), self.assertRaises(ths.QueryError):
                self.read_groups([{"id": "0_1", "name": "甲"}, other])

    def test_credentials_removed_before_browser_starts(self):
        import os
        from unittest.mock import patch

        left = []

        def login():
            left.append({"THS_USERNAME", "THS_PASSWORD"} & set(os.environ))
            raise ths.QueryError("停止")

        with patch("sys.argv", ["ths"]), patch("ths.login", login), \
                patch.dict("os.environ", {"THS_USERNAME": "sample", "THS_PASSWORD": "sample"}):
            self.assertEqual(ths.main(), 2)
        self.assertEqual(left, [set()])

    def test_zero_groups(self):
        self.http.get.side_effect = [response({"errorCode": 0, "result": [{"code": "001", "marketid": 33}]}),
                                     response({"status_code": 0, "data": {"ids": "", "group_list": []}})]
        self.assertEqual(ths.read(self.http), [("我的自选", [("001", "33")])])

    def test_extension_snapshot(self):
        packet = {"stocks": {"errorCode": 0, "result": [{"code": "ABC", "marketid": 17}]},
                      "groups": {"status_code": 0, "data": {"group_list": self.groups}},
                      "dynamic": {"行业": {"data": {"codes": [{"code": "C", "market": "33"}]}}}}
        result = ths.read(ths.Snapshot(packet))
        self.assertEqual(result[0], ("我的自选", [("ABC", "17")]))
        self.assertEqual(result[2], ("行业", [("C", "33")]))
        packet["dynamic"] = {}
        self.assertIsNone(ths.read(ths.Snapshot(packet))[2][1])
        with self.assertRaises(ths.QueryError):
            ths.read(ths.Snapshot({}))

    def test_known_groups_empty_is_incomplete(self):
        from unittest.mock import patch
        with patch("sys.argv", ["ths", "--chrome-auto"]), \
                patch("ths.receive_json", return_value={
                    "stocks": {"errorCode": 0, "result": []},
                    "groups": {"status_code": 0, "data": {"group_list": []}}}):
            self.assertEqual(ths.main(), 1)

class ReleaseTests(unittest.TestCase):
    def test_portable_export_author(self):
        from unittest.mock import patch

        import openpyxl
        with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", {"THS_EXPORT_AUTHOR":"Example User"}):
            f = Path(d)/"out.xlsx"
            ths.export(f, [("样例", [("000001","33")])])
            book = openpyxl.load_workbook(f)
            self.assertEqual(book.properties.creator, "Example User")
            self.assertEqual(book.properties.lastModifiedBy, "Example User")
            book.close()

    def test_public_commands(self):
        import tomllib
        config = tomllib.loads(Path("pyproject.toml").read_text())
        self.assertEqual(config["project"]["scripts"],{"ths":"groups:main","ths-readonly":"ths:main"})

    def test_neutral_export_and_anonymous_override(self):
        from unittest.mock import patch

        import openpyxl
        for author,anonymous in [("",False),("Personal",True)]:
            with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", {"THS_EXPORT_AUTHOR":author}):
                f = Path(d)/"out.xlsx"
                ths.export(f, [("样例", [])], anonymous=anonymous)
                book = openpyxl.load_workbook(f)
                self.assertEqual(book.properties.creator,"THS Favorite CLI")
                self.assertEqual(book.properties.lastModifiedBy,"THS Favorite CLI")
                book.close()

    def test_browser_environment(self):
        from unittest.mock import patch
        with (
            patch.dict("os.environ", {"THS_PASSWORD":"test","https_proxy":"test","THS_USERNAME":"test"}),
            patch("playwright.sync_api.sync_playwright") as pw,
        ):
            manager = pw.return_value.__enter__.return_value
            manager.chromium.launch.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                ths.login()
            env = manager.chromium.launch.call_args.kwargs["env"]
            self.assertFalse({"THS_PASSWORD","https_proxy","THS_USERNAME"} & env.keys())
