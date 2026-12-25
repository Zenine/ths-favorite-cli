"""用本机假服务端走通 ths groups 的完整流程，不访问真实账号。"""
import base64
import io
import os
import threading
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import quoteattr

import openpyxl
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar, extract_cookies_to_jar

import groups as g

ACCOUNT, PASSWORD = "sample-account", "sample-password"
GROUP = "/optdata/selfgroup/open/api/group/v1/"
QUERY, NEW = GROUP + "query", GROUP + "add"
ADD = "/optdata/selfgroup/open/api/content/v1/add"
STOCKS = "/newcircle/group/getSelfStockWithMarket/"
STORAGE = "/multiStorage"
DETAIL = "/selfstock_detail"
NAMES = "/multimarketreal/"


def varint(value):
    out = bytearray()
    while value > 127:
        out.append(value & 127 | 128)
        value >>= 7
    return bytes([*out, value])


def field(tag, data):
    return varint(tag) + varint(len(data)) + data


def storage_packet(groups):
    """按 2026-12-25 真实响应的结构生成数据，声明数量大于记录数，并夹有非分组记录。"""
    def chunk(kind, data):
        return field(26, field(10, kind) + bytes([16, 28]) + field(26, data))

    def record(name, codes):
        content = "|".join(codes) + "," + "|".join("17" for _ in codes)
        return field(10, base64.b64encode(name.encode("gbk"))) + field(18, b"") + field(26, content.encode())

    chunks = [chunk(b"\x08\x00", field(10, b"not-group"))]
    chunks += [chunk(b"\x08" + varint(35 + n), record(*item)) for n, item in enumerate(groups.items())]
    chunks += [chunk(b"\x08" + varint(233 + n), record("", [])) for n in range(3)]
    chunks += [chunk(b"config", b"plain-text"), chunk(b"sixteen-byte-key", field(10, b"x") + field(26, b"0123456789"))]
    return b"\x08" + varint(200) + b"\x10" + varint(347) + b"".join(chunks)


class FakeService:
    """按已知协议保存分组状态，并记录每个请求。faults 指定某路径第几次请求如何失败。"""

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def __init__(self):
        self.version = 7
        self.groups = [["0_1", "旧组", ["600000"]], ["1_9", "动态组", []]]
        self.stocks = ["600000"]
        self.stored = {"旧组": ["600000"]}
        self.markets = {}
        self.joined = [{"C": "600000", "M": "17", "P": "9.87", "T": "20260102"}]
        self.names = {"600000": "浦发银行", "000001": "平安银行", "510300": "沪深300ETF"}
        self.prices = {"600000": "10.857"}
        self.log, self.faults, self.counts = [], {}, {}

    def paths(self):
        return [path for _, path, _ in self.log]

    def writes(self):
        return [path for path in self.paths() if path in (NEW, ADD)]

    def members(self, name):
        return next((codes for _, n, codes in self.groups if n == name), None)

    def open(self, value):
        return self.key.decrypt(base64.b64decode(value), padding.PKCS1v15()).decode()

    def xml(self, code="0", **attrs):
        items = " ".join(f"{k}={quoteattr(v, {chr(10): '&#10;'})}" for k, v in attrs.items())
        return 200, f'<root><ret code="{code}"/><item {items}/></root>'.encode(), {}

    def handle(self, method, path, form, cookies):
        self.log.append((method, path, form))
        self.counts[path] = self.counts.get(path, 0) + 1
        fault = self.faults.get((path, self.counts[path]))
        if isinstance(fault, int):
            return fault, b"", {}
        if fault == "redirect":
            return 302, b"", {"Location": "https://www.10jqka.com.cn/elsewhere"}
        result = self.reply(path, form, cookies)
        return (500, b"", {}) if fault == "lost" else result

    def reply(self, path, form, cookies):
        if path == "/verify2":
            kind = form["reqtype"]
            if kind == "do_rsa":
                pem = self.key.public_key().public_bytes(
                    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
                return self.xml(pubkey=pem.decode(), rsa_version="v")
            if kind == "unified_login":
                if (self.open(form["account"]), self.open(form["passwd"])) != (ACCOUNT, PASSWORD):
                    return self.xml("1")
                return self.xml(userid="42", sessionid="session")
            return self.xml(passport="x=1|signvalid=signed")
        if path == "/docookie2.php":
            ok = form == {"userid": "42", "sessionid": "session", "signvalid": "signed"}
            return 200, b"", {"Set-Cookie": "userid=42; Domain=.10jqka.com.cn; Path=/"} if ok else {}
        if path == STORAGE:
            return 200, storage_packet(self.stored), {}
        if path.startswith(NAMES):
            assert not cookies, "名称查询不得携带登录会话"
            market, codes = path.removeprefix(NAMES).removesuffix("/10").split("/")
            found = {c: {"10": self.prices.get(c, ""), "name": self.names[c]} for c in codes.split("_") if c in self.names}
            return 200, f"multimarketreal({dumps({market: found})})".encode(), {}
        if "userid=42" not in cookies:
            return self.json(status_code=401, errorCode=-1)
        if path == STOCKS:
            return self.json(errorCode=0, result=[
                {"code": c, "marketid": int(self.markets.get(c) or g.market(c))} for c in self.stocks])
        if path == DETAIL:
            assert not {"userid", "sessionid"} & set(form)
            blob = base64.b64encode(dumps(self.joined).encode()).decode()
            return self.xml(version="3", selfstock_detail=blob)
        if path == QUERY:
            rows = [{"id": i, "name": n, "num": len(c),
                     "content": "|".join(c) + "|," + "|".join(g.market(x) for x in c) + "|"}
                    for i, n, c in self.groups]
            return self.json(status_code=0, data={
                "version": self.version, "ids": ",".join(r["id"] for r in rows), "group_list": rows})
        if path not in (NEW, ADD) or form["version"] != str(self.version):
            return self.json(status_code=409)
        if path == NEW:
            self.groups.append([f"0_{len(self.groups) + 1}", form["name"], []])
        else:
            code, market = form["content"].split(",")
            assert market == g.market(code)
            next(c for i, _, c in self.groups if i == form["id"]).insert(0, code)
            if code not in self.stocks:
                self.stocks.append(code)
        self.version += 1
        return self.json(status_code=0, data={})

    @staticmethod
    def json(**data):
        return 200, dumps(data).encode(), {}


class Loopback(HTTPAdapter):
    """把 https 请求转到本机假服务端，保留原网址用于 Cookie 域名判断。"""

    def __init__(self, port):
        super().__init__()
        self.port = port

    def send(self, request, **kwargs):
        local = request.copy()
        url = urlsplit(request.url)
        assert url.scheme == "https" and url.hostname.endswith(".10jqka.com.cn")
        local.url = url._replace(scheme="http", netloc=f"127.0.0.1:{self.port}").geturl()
        response = super().send(local, **kwargs)
        response.cookies = RequestsCookieJar()
        extract_cookies_to_jar(response.cookies, request, response.raw)
        return response


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.service = service = FakeService()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                url = urlsplit(self.path)
                form = dict(parse_qsl((raw or url.query.encode()).decode(), keep_blank_values=True))
                code, body, headers = service.handle(
                    self.command, url.path, form, self.headers.get("Cookie", ""))
                self.send_response(code)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = respond

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        real = requests.Session

        def session():
            http = real()
            http.mount("https://", Loopback(server.server_port))
            return http

        patcher = patch.object(g.requests, "Session", session)
        patcher.start()
        self.addCleanup(patcher.stop)
        pause = patch.object(g.time, "sleep", create=True)
        self.pause = pause.start()
        self.addCleanup(pause.stop)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.zip = self.archive({"新组.txt": "600001\n000001\n300001\n"})

    def archive(self, files, name="plan.zip"):
        path = self.folder / name
        with zipfile.ZipFile(path, "w") as z:
            for key, value in files.items():
                z.writestr(key, value)
        return str(path)

    def run_cli(self, *args, account=ACCOUNT, password=PASSWORD):
        out, err = io.StringIO(), io.StringIO()
        env = {"THS_USERNAME": account, "THS_PASSWORD": password}
        with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            code = g.main(["groups", *args])
            self.assertFalse({"THS_USERNAME", "THS_PASSWORD"} & set(os.environ))
        self.output = out.getvalue() + err.getvalue()
        for secret in (ACCOUNT, PASSWORD, "session", "signed"):
            self.assertNotIn(secret, self.output)
            self.assertNotIn(secret, str([f for _, p, f in self.service.log if p in (QUERY, NEW, ADD, STOCKS)]))
        return code

    def test_preflight_only_reads_public_key(self):
        self.assertEqual(self.run_cli("preflight", self.zip), 0)
        self.assertIn("新组 3 条", self.output)
        self.assertEqual([f["reqtype"] for _, _, f in self.service.log], ["do_rsa"])

    def test_list(self):
        self.assertEqual(self.run_cli("list"), 0)
        self.assertIn("分组接口返回 2 组", self.output)
        self.assertIn("默认自选 1 条", self.output)
        self.assertIn("'旧组' 1", self.output)
        self.assertNotIn(PASSWORD, str(self.service.log))
        self.assertFalse(self.service.writes())

    def test_list_marks_dynamic_group(self):
        self.assertEqual(self.run_cli("list"), 0)
        self.assertIn("'动态组' 动态组，未查询成员", self.output)
        self.assertNotIn(DETAIL, self.service.paths())

    def test_details(self):
        self.service.groups = [["0_1", "旧组", ["600000", "000001"]], ["0_2", "空组", []]]
        self.service.stocks, self.service.markets = ["510300", "600000"], {"510300": "20"}
        self.service.joined += [{"C": "510300", "M": "20", "P": "", "T": ""}]
        self.assertEqual(self.run_cli("list", "--details"), 0)
        lines = [line.split() for line in self.output.splitlines()]
        start = lines.index(["'我的自选'", "2"])
        self.assertEqual(lines[start:], [
            ["'我的自选'", "2"], ["510300", "20", "-", "-", "-", "-", "沪深300ETF"],
            ["600000", "17", "9.87", "2026-01-02", "10.857", "+10.00%", "浦发银行"],
            ["'旧组'", "2"], ["600000", "17", "9.87", "2026-01-02", "10.857", "+10.00%", "浦发银行"],
            ["000001", "33", "-", "-", "-", "-", "平安银行"],
            ["'空组'", "0"]])
        self.assertFalse(self.service.writes())

    def test_details_report_dynamic_group_as_incomplete(self):
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertIn("'动态组' 动态组，未查询成员", self.output)

    def test_details_survive_missing_join_data(self):
        self.service.groups.pop()
        good = self.service.joined
        for label, change in [
            ("请求失败", lambda: self.service.faults.update({(DETAIL, 1): "lost"})),
            ("日期无效", lambda: setattr(self.service, "joined", [{**good[0], "T": "20261340"}])),
            ("价格无效", lambda: setattr(self.service, "joined", [{**good[0], "P": "NaN"}])),
            ("缺少字段", lambda: setattr(self.service, "joined", [{"C": "600000"}])),
            ("不是列表", lambda: setattr(self.service, "joined", {"C": "600000"})),
        ]:
            with self.subTest(label):
                change()
                self.assertEqual(self.run_cli("list", "--details"), 1)
                self.assertIn("未获取加入价格和日期", self.output)
                self.assertRegex(self.output, r"600000 +17 +- +-")

    def test_member_market_mismatch_stops(self):
        reply = self.service.reply

        def broken(path, form, cookies):
            code, body, headers = reply(path, form, cookies)
            return code, body.replace(b"|,17|", b"|,|") if path == QUERY else body, headers

        self.service.reply = broken
        self.assertEqual(self.run_cli("list", "--details"), 2)

    def name_requests(self):
        return [path for path in self.service.paths() if path.startswith(NAMES)]

    def test_names_grouped_by_market_and_retried_once(self):
        self.service.groups = [["0_1", "旧组", ["600000", "000001", "600001"]]]
        first, second = NAMES + "17/600000_600001/10", NAMES + "33/000001/10"
        self.service.faults = {(second, 1): 502}
        self.assertEqual(self.run_cli("list", "--details"), 0)
        self.assertEqual(self.name_requests(), [first, second, second])
        self.assertRegex(self.output, r"000001 .*平安银行")
        self.pause.assert_called_once()
        self.service.faults = {(second, 3): 502, (second, 4): 502}
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertIn("部分名称和现价未获取", self.output)
        self.assertRegex(self.output, r"600000 .*浦发银行")

    def test_names_stop_when_rate_limited(self):
        self.service.groups = [["0_1", "旧组", ["600000", "000001"]]]
        self.service.faults = {(NAMES + "17/600000/10", 1): 403}
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertEqual(len(self.name_requests()), 1)

    def test_names_split_large_lists_and_skip_unsafe_codes(self):
        codes = [f"600{n:03d}" for n in range(101)]
        self.service.groups = [["0_1", "旧组", codes]]
        self.service.stocks, self.service.markets = ["600000", "../x"], {"../x": "17"}
        self.assertEqual(self.run_cli("list", "--details"), 0)
        self.assertEqual([path.count("_") for path in self.name_requests()], [99, 0])
        self.assertNotIn("..", "".join(self.name_requests()))

    def test_names_reject_unexpected_reply(self):
        for raw in (b"", b"<html>", b"multimarketreal([])", b'multimarketreal({"17":[]})', b"multimarketreal({)"):
            with self.subTest(raw=raw), self.assertRaises(g.Stop):
                g.parse_quotes(raw, "17")
        raw = b'multimarketreal({"17":{"1":{"name":" A B "},"2":{"name":""},"3":{},"4":null,"5":{"name":"C","10":"8.50"}}})'
        self.assertEqual(g.parse_quotes(raw, "17"), {("1", "17"): ("A B", None), ("5", "17"): ("C", 8.5)})

    def test_plain_list_does_not_query_names(self):
        self.run_cli("list")
        self.assertFalse(self.name_requests())

    def test_export(self):
        path = self.folder / "out.xlsx"
        self.service.groups += [["0_3", "空组", []], ["0_4", "=1+1", ["000001"]]]
        self.service.names["000001"] = "=名称"
        with patch.dict(os.environ, {"THS_EXPORT_AUTHOR": "Personal"}):
            self.assertEqual(self.run_cli("list", "--xlsx", str(path), "--anonymous"), 1)
        self.assertNotIn("600000", self.output)
        book = openpyxl.load_workbook(path)
        self.addCleanup(book.close)
        rows = list(book.active.iter_rows(values_only=True))
        day = datetime(2026, 1, 2)
        self.assertEqual(rows, [
            ("分组", "股票代码", "股票名称", "加入自选价格", "加入自选日期", "现价", "加入以来涨跌幅",
             "市场编号", "备注"),
            ("我的自选", "600000", "浦发银行", 9.87, day, 10.857, 0.1, "17", None),
            ("旧组", "600000", "浦发银行", 9.87, day, 10.857, 0.1, "17", None),
            ("动态组", *[None] * 7, "未获取"), ("空组", *[None] * 7, "空组"),
            ("=1+1", "000001", "=名称", None, None, None, None, "33", None)])
        self.assertEqual((book.active["A6"].data_type, book.active["C6"].data_type), ("s", "s"))
        self.assertEqual([book.active[c + "2"].number_format for c in "DEFG"],
                         ["0.00#", "yyyy-mm-dd", "0.00#", "0.00%"])
        self.assertEqual(book.active.column_dimensions["I"].width, 24)
        self.assertEqual(book.properties.creator, "THS Favorite CLI")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_export_path_checked_before_login(self):
        used = self.folder / "used.xlsx"
        used.write_bytes(b"keep")
        for path in (used, self.folder / "out.csv", self.folder / "absent" / "out.xlsx"):
            with self.subTest(path=path), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                g.main(["groups", "list", "--xlsx", str(path)])
        self.assertEqual(used.read_bytes(), b"keep")
        self.assertFalse(self.service.log)

    def test_unusable_prices_leave_gain_empty(self):
        self.service.groups.pop()
        for now, joined in [("", "9.87"), ("0.00", "9.87"), ("--", "9.87"), ("NaN", "9.87"), ("9.00", "0")]:
            with self.subTest(now=now, joined=joined):
                self.service.prices["600000"] = now
                self.service.joined[0]["P"] = joined
                self.assertEqual(self.run_cli("list", "--details"), 0)
                self.assertRegex(self.output, r"600000 .* - +浦发银行")

    def diff_lines(self, *args):
        code = self.run_cli("diff", *args)
        lines = [line.split() for line in self.output.splitlines()]
        return code, [line for line in lines if line and line[0] in "+=-"]

    def test_diff_text_file(self):
        self.service.groups[0][2] = ["600001", "600000"]
        path = self.folder / "旧组.txt"
        path.write_text("000001\n600000\n", "utf-8")
        code, lines = self.diff_lines(str(path))
        self.assertEqual(code, 0)
        self.assertIn("'旧组' 清单 2 只，分组 2 只，新增 1，保留 1，移出 1", self.output)
        self.assertEqual([line[:3] for line in lines],
                         [["+", "000001", "33"], ["=", "600000", "17"], ["-", "600001", "17"]])
        self.assertEqual(lines[1][3:], ["9.87", "2026-01-02", "10.857", "+10.00%", "浦发银行"])
        self.assertFalse(self.service.writes())
        path = path.rename(self.folder / "任意 名称.TXT")
        self.assertEqual(self.diff_lines(str(path), "--group", "旧组"), (0, lines))

    def test_diff_archive_allows_shared_codes(self):
        path = self.archive({"旧组.txt": "600000", "没有的组.txt": "600000\n000001"}, "shared.zip")
        code, lines = self.diff_lines(path)
        self.assertEqual(code, 0)
        self.assertIn("'没有的组' 手机上没有此分组，清单 2 只", self.output)
        self.assertEqual([line[:2] for line in lines],
                         [["=", "600000"], ["+", "600000"], ["+", "000001"]])
        self.assertEqual(self.run_cli("preflight", path), 2)

    def test_diff_compares_market(self):
        reply = self.service.reply

        def other_market(path, form, cookies):
            code, body, headers = reply(path, form, cookies)
            return code, body.replace(b"600000|,17|", b"600000|,20|") if path == QUERY else body, headers

        self.service.reply = other_market
        code, lines = self.diff_lines(self.archive({"旧组.txt": "600000"}, "market.zip"))
        self.assertEqual([line[:3] for line in lines], [["+", "600000", "17"], ["-", "600000", "20"]])

    def test_diff_dynamic_group_is_incomplete(self):
        code, lines = self.diff_lines(self.archive({"动态组.txt": "600000"}, "dynamic.zip"))
        self.assertEqual((code, lines), (1, []))
        self.assertIn("'动态组' 动态组，无法对比", self.output)

    def test_diff_rejects_bad_text_before_network(self):
        for number, raw in enumerate((b"", b"600000\n600000", b"600000.SH", "代码".encode("gbk"),
                                      b"600000\n" * 10000)):
            with self.subTest(raw=raw[:20]):
                path = self.folder / f"bad{number}.txt"
                path.write_bytes(raw)
                self.assertEqual(self.run_cli("diff", str(path)), 2)
        self.assertEqual(self.run_cli("diff", str(self.folder / "absent.txt")), 2)
        self.assertFalse(self.service.log)

    def test_list_empty_groups(self):
        self.service.groups = []
        self.assertEqual(self.run_cli("list"), 1)

    def test_list_anchor(self):
        self.assertEqual(self.run_cli("list", "--anchor", "旧组"), 0)
        self.assertNotIn(STORAGE, self.service.paths())

    def test_list_missing_anchor_uses_download_as_diagnosis(self):
        self.service.stored = {"仅下载可见": ["600000"]}
        self.assertEqual(self.run_cli("list", "--anchor", "仅下载可见"), 1)
        self.assertIn("下载接口返回 1 组，旧组匹配 True", self.output)

    def test_download_matches_real_response_shape(self):
        packet = storage_packet({"甲": ["600000", "600001"], "空组": []})
        self.assertEqual(g.parse_storage(packet), {"甲": ("600000", "600001"), "空组": ()})
        for broken in (packet[:-1], storage_packet({"甲": ["600000"]}).replace(b"600000,17", b"600000,||"),
                       packet + storage_packet({"甲": []})):
            with self.assertRaises(g.Stop):
                g.parse_storage(broken)

    def test_credentials(self):
        self.assertEqual(self.run_cli("list", account="", password=""), 2)
        self.assertIn("缺少本机同花顺账号配置", self.output)
        self.assertEqual(self.run_cli("list", password="wrong"), 2)
        self.assertIn("同花顺账号登录未通过，未重试", self.output)
        self.assertEqual(set(self.service.paths()), {"/verify2"})

    def test_import_defaults_to_dry_run(self):
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组"), 0)
        self.assertIn("预检通过，未写入", self.output)
        self.assertFalse(self.service.writes())

    def test_apply_verify_and_repeat(self):
        before = [list(x) for x in self.service.groups]
        self.assertEqual(self.run_cli("verify", self.zip, "--anchor", "旧组"), 2)
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("新组"), ["600001", "000001", "300001"])
        self.assertEqual(self.service.groups[:2], before)
        self.assertEqual(self.service.writes(), [NEW, ADD, ADD, ADD])
        self.assertEqual(self.run_cli("verify", self.zip, "--anchor", "旧组"), 0)
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(len(self.service.writes()), 4)

    def test_lost_reply_stops_without_retry_or_overwrite(self):
        self.service.faults[ADD, 2] = "lost"
        apply = ("import", self.zip, "--anchor", "旧组", "--apply")
        self.assertEqual(self.run_cli(*apply), 2)
        self.assertEqual(self.service.members("新组"), ["000001", "300001"])
        self.assertEqual(self.service.writes(), [NEW, ADD, ADD])
        self.assertEqual(self.run_cli("verify", self.zip, "--anchor", "旧组"), 2)
        self.assertEqual(self.run_cli(*apply), 2)
        self.assertIn("未覆盖", self.output)
        self.assertEqual(len(self.service.writes()), 3)

    def test_unsafe_state_never_writes(self):
        cases = [("不存在", self.zip), ("旧组", self.archive({"旧组.txt": "600000"}, "same.zip")),
                 ("旧组", self.archive({"动态组.txt": "600000"}, "dynamic.zip"))]
        for anchor, path in cases:
            with self.subTest(anchor=anchor, path=path):
                self.assertEqual(self.run_cli("import", path, "--anchor", anchor, "--apply"), 2)
        self.service.stocks = []
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组", "--apply"), 2)
        self.assertFalse(self.service.writes())

    def test_version_conflict(self):
        reply = self.service.reply

        def other_device(path, form, cookies):
            if path == ADD:
                self.service.version += 1
            return reply(path, form, cookies)

        self.service.reply = other_device
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组", "--apply"), 2)
        self.assertEqual(self.service.members("新组"), [])
        self.assertEqual(self.service.writes(), [NEW, ADD])

    def test_redirect_not_followed(self):
        self.service.faults[QUERY, 1] = "redirect"
        self.assertEqual(self.run_cli("list"), 2)
        self.assertEqual(self.service.paths()[-1], QUERY)

    def test_bad_archives_stop_before_network(self):
        text = "600001"
        bad = [{}, {"新组.txt": ""}, {"a/b.txt": text}, {"新组.csv": text}, {"我的自选.txt": text},
               {"新组.txt": "600001.SH"}, {"新组.txt": "600001\n\n000001"}, {"新组.txt": "830001"},
               {"新组.txt": "600001\n600001"}, {"a.txt": text, "b.txt": text},
               {"新组.txt": "代码".encode("gbk")}, {"x" * 17 + ".txt": text}]
        for number, files in enumerate(bad):
            with self.subTest(files=files):
                path = self.archive(files, f"bad{number}.zip")
                self.assertEqual(self.run_cli("preflight", path), 2)
        plain = self.folder / "plain.zip"
        plain.write_text("not a zip")
        self.assertEqual(self.run_cli("preflight", str(plain)), 2)
        self.assertEqual(self.run_cli("preflight", str(self.folder / "absent.zip")), 2)
        self.assertFalse(self.service.log)

    def test_invalid_arguments(self):
        for args in (["list", "--apply"], ["import", self.zip], ["import", "--anchor", "旧组"],
                     ["verify", self.zip], ["delete"], ["diff"], ["diff", self.zip, "--group", "旧组"],
                     ["diff", self.zip, "--apply"], ["diff", self.zip, "--anchor", "旧组"],
                     ["diff", self.zip, "--xlsx", "out.xlsx"], ["list", "--group", "旧组"], ["verify", self.zip, "--anchor", "旧组", "--details"],
                     ["list", "--anchor", "旧组", "--xlsx", "out.xlsx"], ["preflight", self.zip, "--anonymous"],
                      ["verify", self.zip, "--anchor", "旧组", "--apply"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as stop:
                g.main(["groups", *args])
            self.assertEqual(stop.exception.code, 2)
        self.assertFalse(self.service.log)


if __name__ == "__main__":
    unittest.main()
