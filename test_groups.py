import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import groups as g


def keyed(codes):
    return tuple((code, g.market(code)) for code in codes)


class Demo:
    def __init__(self):
        self.data = {"anchor": ("0_1", [("600000", "17")])}
        self.changes = []

    def groups(self):
        return str(len(self.changes)), {
            n: (i, tuple(v)) for n, (i, v) in self.data.items()
        }

    def stocks(self):
        return {("600000", "17")}

    def create(self, name, version):
        assert version == str(len(self.changes))
        self.data[name] = ("0_" + str(len(self.data) + 1), [])
        self.changes.append(name)

    def append(self, gid, pairs, version):
        assert version == str(len(self.changes))
        next(v for i, v in self.data.values() if i == gid)[:0] = pairs
        self.changes.append(pairs)


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.api = Demo()
        self.plan = {"新组": keyed(["600001", "000001"])}

    def test_plan(self):
        with TemporaryDirectory() as t:
            p = Path(t) / "demo.zip"
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("新组.txt", "600001\r\n000001\r\n")
            self.assertEqual(g.load(p), {"新组": ["600001", "000001"]})
            with zipfile.ZipFile(p, "a") as z:
                z.writestr("其他.txt", "000001\n000001")
            with self.assertRaises(g.Stop):
                g.load(p)

    def test_create_add_verify_repeat(self):
        g.sync(self.api, self.plan, "anchor", True)
        self.assertEqual(self.api.data["新组"][1], [("600001", "17"), ("000001", "33")])
        self.assertEqual(self.api.data["anchor"][1], [("600000", "17")])
        g.sync(self.api, self.plan, "anchor", True)
        self.assertEqual(len(self.api.changes), 2)

    def test_dry_run(self):
        g.sync(self.api, self.plan, "anchor", False)
        self.assertFalse(self.api.changes)

    def test_missing_anchor(self):
        with self.assertRaises(g.Stop):
            g.sync(self.api, self.plan, "absent", True)
        self.assertFalse(self.api.changes)

    def test_conflict(self):
        self.api.data["新组"] = ("0_3", [("600009", "17")])
        with self.assertRaises(g.Stop):
            g.sync(self.api, self.plan, "anchor", True)
        self.assertFalse(self.api.changes)

    def test_no_retry_after_lost_write(self):
        self.api.append = Mock()
        with self.assertRaises(g.Stop):
            g.sync(self.api, self.plan, "anchor", True)
        self.api.append.assert_called_once()

    def test_safe_response(self):
        for obj in (
            {"status_code": 401},
            {"status_code": 0, "data": {"group_list": []}},
            {"status_code": 0, "data": {"version": 3, "ids": "0_1", "group_list": []}},
        ):
            with self.assertRaises(g.Stop):
                g.decode(obj)

    def test_network(self):
        api = g.Client()
        api.http = Mock()
        api.http.request.return_value.status_code = 302
        with self.assertRaises(g.Stop):
            api.create("示例", "4")
        self.assertFalse(api.http.request.call_args.kwargs["allow_redirects"])
        with self.assertRaises(g.Stop):
            api.request("share", {})
        api.http.request.assert_called_once()

    def test_market(self):
        self.assertEqual(
            [g.market(c) for c in ("600001", "688001", "689009", "000001", "300001", "302132", "510300", "159915", "920002")],
            ["17", "17", "17", "33", "33", "33", "20", "36", "151"],
        )
        for code in ("not-a-stock", "430047", "501018", "900901", "200002", "６００００1"):
            with self.subTest(code), self.assertRaises(g.Stop):
                g.market(code)

    def test_login_redirect(self):
        client = g.Client()
        client.http = Mock()
        client.http.post.return_value.status_code = 302
        with self.assertRaises(g.Stop):
            client.key()
        self.assertFalse(client.http.post.call_args.kwargs["allow_redirects"])

    def test_login_failure_no_secret(self):
        client = g.Client()
        client.http = Mock()
        client.http.post.return_value.status_code = 200
        client.http.post.return_value.iter_content.return_value = [
            b'<root><ret code="1" msg="private"/></root>'
        ]
        with self.assertRaises(g.Stop) as error:
            client.key()
        self.assertNotIn("private", str(error.exception))

    def test_credential_flow(self):
        from unittest.mock import patch

        client = g.Client()
        client.http = Mock()

        def xml(attrs):
            r = Mock(status_code=200)
            r.iter_content.return_value = [
                f'<root><ret code="0"/><item {attrs}/></root>'.encode()
            ]
            return r

        client.http.post.side_effect = [
            xml('userid="123" sessionid="dummy" account="sample"'),
            xml('passport="signvalid=test"'),
            Mock(
                status_code=200,
                cookies={"userid": "123"},
                iter_content=Mock(return_value=[]),
            ),
        ]
        with patch("groups.seal", return_value="encrypted"):
            client.login((None, "v"), "example", "private")
        client.http.get.assert_not_called()
        self.assertEqual(client.http.post.call_count, 3)
        for call in client.http.post.call_args_list:
            self.assertNotIn("params", call.kwargs)
            self.assertIn("data", call.kwargs)
            self.assertNotIn("?", call.args[0])
        for call in client.http.post.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertNotIn("private", str(call))


class StorageTests(unittest.TestCase):
    def test_download_only(self):
        api = g.Client()
        api.http = Mock()
        api.identity = ("example", "example")

        def field(tag, data):
            return bytes([tag, len(data)]) + data

        content = field(10, b"5rWL6K+V") + field(26, b"000001,33")
        raw = bytes([8, 1, 16, 3]) + field(26, field(10, b"\x08\x24") + field(26, content))
        api.http.post.return_value = Mock(
            status_code=200, iter_content=Mock(return_value=[raw])
        )
        self.assertEqual(list(api.storage().values()), [("000001",)])
        args = api.http.post.call_args.kwargs
        self.assertFalse(args["allow_redirects"])
        self.assertEqual(args["data"]["reqtype"], "download")
        self.assertNotIn("files", args)

    def test_invalid_storage(self):
        for data in (
            b"",
            b"Forbidden",
            b"{}",
            b"\x08\x01",
            b"\x08\x00\x10\x01\x1a\x80",
        ):
            with self.assertRaises(g.Stop):
                g.parse_storage(data)


class ImportChecks(unittest.TestCase):
    def test_original_stocks_not_removed(self):
        api = Demo()
        api.stocks = Mock(side_effect=[{"000001"}, set()])
        with self.assertRaises(g.Stop):
            g.sync(api, {"test": keyed(["000001"])}, "anchor", True)

    def test_exact_replay(self):
        api = Demo()
        plan = {"a": keyed(["000001"]), "b": keyed(["000002", "600003"])}
        g.sync(api, plan, "anchor", True)
        g.sync(api, plan, "anchor", True)
        self.assertEqual(len(api.changes), 4)

    def test_write_allowlist(self):
        api = g.Client()
        api.http = Mock()
        r = api.http.request.return_value
        r.status_code = 200
        r.iter_content.return_value = [b'{"status_code": 0}']
        api.create("test", "3")
        api.append("0_4", [("600001", "17"), ("000001", "33")], "4")
        a, b = api.http.request.call_args_list
        self.assertEqual(
            a.args,
            (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/add",
            ),
        )
        self.assertEqual(
            b.args,
            (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/content/v1/batch_modify",
            ),
        )
        self.assertEqual(
            b.kwargs["json"],
            {
                "from": "sjcg_gphone",
                "version": "4",
                "info_list": [
                    {
                        "id": "0_4",
                        "add_num": 2,
                        "add_content": "600001|000001|,17|33|",
                        "delete_content": "",
                    }
                ],
            },
        )

    def test_upstream_protocol_headers(self):
        api = g.Client()
        api.http = Mock()
        api.identity = ("dummy", "dummy")
        api.http.request.return_value.status_code = 403
        api.http.post.return_value.status_code = 403
        for call in (api.stocks, api.storage):
            with self.assertRaises(g.Stop):
                call()
        for req in (api.http.request, api.http.post):
            self.assertIn("Hexin_Gphone", req.call_args.kwargs["headers"]["User-Agent"])


class SafetyTests(unittest.TestCase):
    def test_zip_limits(self):
        from unittest.mock import patch

        with TemporaryDirectory() as t:
            p = Path(t) / "demo.zip"
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("a.txt", "600001")
                z.writestr("b.txt", "000001")
            for name, limit in [
                ("MAX_FILES", 1),
                ("MAX_TOTAL", 11),
                ("MAX_ARCHIVE", 4),
            ]:
                with (
                    self.subTest(name=name),
                    patch.object(g, name, limit, create=True),
                    self.assertRaises(g.Stop),
                ):
                    g.load(p)

    def test_stream_limit(self):
        r = Mock(status_code=200)
        r.iter_content.return_value = [b"123", b"456"]
        with self.assertRaises(g.Stop):
            g.bounded(r, 5)
        r.close.assert_called_once()

    def test_reject_dtd(self):
        client = g.Client()
        client.http = Mock()
        r = client.http.post.return_value
        r.status_code = 200
        r.iter_content.return_value = [
            b'<!DOCTYPE root><root><ret code="0"/><item/></root>'
        ]
        with self.assertRaises(g.Stop):
            client.auth("test", {})

    def test_group_ids_must_be_list_or_text(self):
        body = {"version": 1, "ids": 5, "group_list": [{"id": "0_1", "name": "a", "content": "", "num": 0}]}
        with self.assertRaises(g.Stop):
            g.decode({"status_code": 0, "data": body})

    def test_no_retry_or_transport_details(self):
        client = g.Client()
        client.http = Mock()
        client.http.post.side_effect = g.requests.RequestException("private")
        with self.assertRaises(g.Stop) as error:
            client.auth("test", {})
        self.assertNotIn("private", str(error.exception))
        client.http.get.assert_not_called()
        client.http.post.assert_called_once()

    def test_public_key_response_encoding(self):
        client = g.Client()
        client.http = Mock()
        r = client.http.post.return_value
        r.status_code = 200
        xml = '<?xml version="1.0" encoding="GB2312"?><root><ret code="0"/><item note="测试"/></root>'
        r.iter_content.return_value = [xml.encode("gb2312")]
        self.assertEqual(client.auth("test", {})["note"], "测试")

    def test_invalid_argument_redacted(self):
        from contextlib import redirect_stderr
        from io import StringIO

        output = StringIO()
        with redirect_stderr(output), self.assertRaises(SystemExit):
            g.main(["groups", "private-value"])
        self.assertNotIn("private-value", output.getvalue())
