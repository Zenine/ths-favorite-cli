"""用本机假服务端走通 ths groups 的完整流程，不访问真实账号。"""
import base64
import io
import os
import threading
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from json import dumps, loads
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
BATCH = "/optdata/selfgroup/open/api/content/v1/batch_modify"
REMOVE, DROP = "/optdata/selfgroup/open/api/content/v1/delete", GROUP + "delete"
PLATE = "/d/platform/dynamicplate/stocks/self/v2/select"
STOCKS = "/newcircle/group/getSelfStockWithMarket/"
STORAGE = "/multiStorage"
DETAIL = "/selfstock_detail"
NAMES = "/fuyao/common_hq_aggr/quote/v1/multi_last_snapshot"
LINE = "/fuyao/common_hq_aggr/quote/v1/single_kline"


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
        self.screened = [("600000", "17"), ("000001", "33"), ("HK0700", "177")]
        self.prices = {"600000": "10.857"}
        self.absent, self.extra = set(), {}
        self.exdates, self.lines = {}, {}
        self.conditions = {}
        self.log, self.faults, self.counts = [], {}, {}

    def paths(self):
        return [path for _, path, _ in self.log]

    def writes(self):
        return [path for path in self.paths() if path in (NEW, BATCH, REMOVE, DROP)]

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
        if path in (NAMES, LINE):
            assert not cookies, "行情查询不得携带登录会话"
            keys = [(c, part["market"]) for part in form["code_list"] for c in part["codes"]]
            assert len(keys) <= 100
            if {"16", "32"} & {market for _, market in keys}:
                return self.json(status_code=-2, data=None, status_msg="ip forbidden")
            fields = form["data_fields"][::-1]  # 真实接口不保证字段顺序
            if path == NAMES:
                data = {key: [{"55": self.name(key[0]), "10": self.prices.get(key[0]), **self.extra}] for key in keys
                        if key[0] not in self.absent and self.market(key[0]) == key[1]}
            else:
                data = {key: [{"1": self.stamp(day), "8": high, "9": low} for day, high, low in
                              self.lines.get(form["adjust_type"], [])
                              if form["begin_time"] <= self.stamp(day) <= form["end_time"]] for key in keys
                        if self.market(key[0]) == key[1]}
            rows = [{"code": c, "market": m, "data_fields": fields, "value": [[row.get(f) for f in fields] for row in v]}
                    for (c, m), v in data.items()]
            return self.json(status_code=0, data={"quote_data": rows})
        if path == PLATE:
            assert not cookies, "选股不得携带登录会话"
            if form["query"].startswith(("股票代码是", "基金代码是")):
                words = [c for c in form["query"][5:].split("、") if c not in self.absent]
                assert all((self.market(c) in ("20", "36")) == (form["query"][0] == "基") for c in words)
                return self.select([(c, self.market(c)) for c in reversed(words)], "代码 (1)")
            if form["query"].startswith("股票简称"):
                exact = form["query"].startswith("股票简称是")
                words = form["query"][5 if exact else 6:].split("或")
                found = [c for c in self.names if any(g.plain(w) in g.plain(self.name(c)) for w in words)]
                return self.select([(c, self.market(c)) for c in found], "股票简称 (1)")
            if form["query"].endswith("除权除息"):
                first, last = (datetime.strptime(x, "%Y年%m月%d日") for x in form["query"][:-4].split("至"))
                found = [c for c, days in self.exdates.items()
                         if any(first <= datetime.strptime(d, "%Y%m%d") <= last for d in days)]
                return self.select([(c, self.market(c)) for c in found], "除权除息日 (1)")
            if form["query"] == "无法理解":
                return self.json(status_code=-100, data=None)
            return self.select(self.screened, "条件甲 (3)")
        if "userid=42" not in cookies:
            return self.json(status_code=401, errorCode=-1)
        if path == STOCKS:
            return self.json(errorCode=0, result=[
                {"code": c, "marketid": int(self.market(c))} for c in self.stocks])
        if path == DETAIL:
            assert not {"userid", "sessionid"} & set(form)
            blob = base64.b64encode(dumps(self.joined).encode()).decode()
            return self.xml(version="3", selfstock_detail=blob)
        if path == QUERY:
            rows = [{"id": i, "name": n, "num": len(c), "attrs": {"question": self.conditions.get(n, "")}, "content":
                     "|".join(c) + "|," + "|".join(self.market(x) for x in c) + "|"}
                    for i, n, c in self.groups]
            return self.json(status_code=0, data={
                "version": self.version, "ids": ",".join(r["id"] for r in rows), "group_list": rows})
        if path not in (NEW, BATCH, REMOVE, DROP) or form["version"] != str(self.version):
            return self.json(status_code=1, status_msg="version outdated", data={"version": self.version})
        if path == NEW:
            self.groups.append([f"0_{len(self.groups) + 1}", form["name"], []])
        elif path == DROP:
            assert set(form) == {"ids", "version", "from"}
            self.groups = [group for group in self.groups if group[0] != form["ids"]]
        elif path == REMOVE:
            assert set(form) == {"id", "content", "num", "version", "from"} and form["num"] == "1"
            old = next(c for i, _, c in self.groups if i == form["id"])
            code, market = form["content"].split(",")
            assert market == self.market(code)
            old.remove(code)
        else:
            (info,) = form["info_list"]
            codes, markets = (part.rstrip("|").split("|") for part in info["add_content"].split(","))
            assert info["add_num"] == len(codes) == len(markets) and info["delete_content"] == ""
            assert markets == [self.market(code) for code in codes]
            old = next(c for i, _, c in self.groups if i == info["id"])
            if set(codes) & set(old):
                return self.json(status_code=-900, status_msg="no change")
            old[:0] = codes
        self.version += 1
        return self.json(status_code=0, data={})

    @staticmethod
    def stamp(day):
        return int(datetime.strptime(day + "+0800", "%Y%m%d%z").timestamp() * 1000)

    def name(self, code):
        return self.names.get(code, "样例" + code)

    def market(self, code):
        return self.markets.get(code) or ("22" if "ST" in self.name(code) and code[0] == "6" else g.market(code))

    def select(self, found, text):
        return self.json(status_code=0, data={"total": len(found), "chunks_info": [text],
                         "codes": [{"code": c, "market": m} for c, m in found]})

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
                if self.headers.get("Content-Type") == "application/json":
                    form = loads(raw)
                else:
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
            self.assertNotIn(secret, str([f for _, p, f in self.service.log if p in (QUERY, NEW, BATCH, STOCKS)]))
        return code

    def test_preflight_only_reads_public_key(self):
        self.assertEqual(self.run_cli("preflight", self.zip), 0)
        self.assertIn("新组 3 条", self.output)
        self.assertEqual([f["reqtype"] for _, p, f in self.service.log if p != PLATE], ["do_rsa"])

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
        self.assertFalse({DETAIL, PLATE} & set(self.service.paths()))

    def test_details_list_dynamic_members(self):
        self.service.conditions["动态组"] = "市盈率小于15"
        self.service.markets = {"HK0700": "177"}
        path = self.folder / "dynamic.xlsx"
        self.assertEqual(self.run_cli("list", "--details", "--xlsx", str(path)), 0)
        self.assertIn("'动态组' 3 动态组，条件：市盈率小于15", self.output)
        self.assertRegex(self.output, r"000001 +33 .*平安银行")
        self.assertEqual([f["query"] for _, p, f in self.service.log if p == PLATE], ["市盈率小于15"])
        book = openpyxl.load_workbook(path)
        self.addCleanup(book.close)
        self.assertEqual([row[1] for row in book.active.iter_rows(values_only=True) if row[0] == "动态组"],
                         ["600000", "000001", "HK0700"])
        self.service.screened = []
        self.assertEqual(self.run_cli("list", "--details"), 0)
        self.assertIn("'动态组' 0 动态组", self.output)
        self.assertFalse(self.service.writes())

    def test_details_mark_unavailable_dynamic_groups(self):
        self.service.groups.append(["1_8", "另一组", []])
        self.service.conditions = {"动态组": "无法理解", "另一组": "条件甲"}
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertRegex(self.output, r"'动态组' 动态组，未获取成员：.*无法理解")
        self.assertIn("'另一组' 3 动态组", self.output)
        self.service.screened = [(f"{n:06d}", "33") for n in range(1000)]
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertRegex(self.output, r"'另一组' 动态组，未获取成员：命中 1000 只")
        self.service.counts.clear()
        self.service.faults = {(PLATE, 1): 429}
        count = self.service.paths().count(PLATE)
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertEqual(self.service.paths().count(PLATE), count + 1)
        self.assertRegex(self.output, r"'另一组' 动态组，未获取成员：.*限流")
        self.assertEqual(self.run_cli("list", "--xlsx", str(self.folder / "part.xlsx")), 1)
        self.assertRegex(self.output, r"'动态组' 动态组，未获取成员")

    def test_details_retry_dynamic_group_once(self):
        self.service.conditions["动态组"] = "条件甲"
        self.service.screened.pop()
        for faults, code, count in (((1,), 0, 2), ((1, 2), 1, 2)):
            with self.subTest(faults):
                self.service.counts.clear()
                self.service.log.clear()
                self.service.faults = {(PLATE, n): 502 for n in faults}
                self.assertEqual(self.run_cli("list", "--details"), code)
                self.assertEqual(self.service.paths().count(PLATE), count)
        self.service.log.clear()
        self.service.conditions["动态组"] = "无法理解"
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertEqual(self.service.paths().count(PLATE), 1)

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

    def test_details_report_dynamic_group_without_condition(self):
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertIn("'动态组' 动态组，未获取成员：没有返回选股条件", self.output)
        self.assertNotIn(PLATE, self.service.paths())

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
        return [[(c, part["market"]) for part in form["code_list"] for c in part["codes"]]
                for _, path, form in self.service.log if path == NAMES]

    def test_names_queried_in_one_batch_and_retried_once(self):
        self.service.groups = [["0_1", "旧组", ["600000", "000001", "600001"]]]
        self.service.faults = {(NAMES, 1): 502}
        self.assertEqual(self.run_cli("list", "--details"), 0)
        self.assertEqual(self.name_requests(), [[("600000", "17"), ("600001", "17"), ("000001", "33")]] * 2)
        self.assertRegex(self.output, r"000001 .*平安银行")
        self.pause.assert_called_once()
        self.service.faults = {(NAMES, 3): 502, (NAMES, 4): 502}
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertIn("部分名称和现价未获取", self.output)

    def test_names_stop_when_rate_limited(self):
        for status in (403, 429):
            with self.subTest(status):
                self.service.faults = {(NAMES, self.service.counts.get(NAMES, 0) + 1): status}
                count = len(self.name_requests())
                self.assertEqual(self.run_cli("list", "--details"), 1)
                self.assertEqual(len(self.name_requests()), count + 1)

    def test_names_split_large_lists_and_skip_unsafe_codes(self):
        codes = [f"600{n:03d}" for n in range(101)]
        self.service.groups = [["0_1", "旧组", codes]]
        self.service.stocks, self.service.markets = ["600000", "../x"], {"../x": "17"}
        self.assertEqual(self.run_cli("list", "--details"), 0)
        self.assertEqual([len(keys) for keys in self.name_requests()], [100, 1])
        self.assertNotIn("..", str(self.name_requests()))

    def test_names_follow_risk_market_change(self):
        self.service.groups = [["0_1", "旧组", ["600365"]]]
        reply = self.service.reply

        def stale(path, form, cookies):
            code, body, headers = reply(path, form, cookies)
            return code, body.replace(b"600365|,22|", b"600365|,17|") if path == QUERY else body, headers

        self.service.reply = stale
        self.service.names["600365"] = "*ST样例"
        self.assertEqual(self.run_cli("list", "--details"), 0)
        self.assertRegex(self.output, r"600365 +17 .*\*ST样例")

    def test_names_keep_main_result_when_second_market_fails(self):
        self.service.stocks = ["600000", "600001"]
        self.service.absent = {"600001"}
        self.service.faults = {(NAMES, n): 500 for n in (2, 4)}
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertIn("浦发银行", self.output)

    def test_names_survive_forbidden_index(self):
        self.service.groups[0][2] = ["1A0001", "600000", "399001"]
        self.service.markets = {"1A0001": "16", "399001": "32"}
        self.assertEqual(self.run_cli("list", "--details"), 1)
        self.assertRegex(self.output, r"600000 .*10\.857 .*浦发银行")
        self.assertRegex(self.output, r"1A0001 +16 .* -")
        self.assertIn("部分名称和现价未获取", self.output)

    def test_damaged_name_is_not_shown(self):
        self.service.groups[0][2] = ["AAPL", "600000"]
        self.service.markets = {"AAPL": "185"}
        self.service.names["AAPL"] = "\u01bb\ufffd\ufffd"
        self.service.prices["AAPL"] = "345.67"
        self.run_cli("list", "--details")
        self.assertRegex(self.output, r"AAPL +185 .*345\.67 .* -\n")
        self.assertNotIn("\ufffd", self.output)
        self.assertEqual(self.run_cli("remove", self.text("苹果"), "--group", "旧组"), 2)
        self.assertIn("改用代码", self.output)

    def test_names_reject_unexpected_reply(self):
        good = {"code": "600000", "market": "17", "data_fields": ["10", "55"], "value": [[8.5, "甲"]]}
        reply = self.service.reply
        for data in (None, [], {}, {"quote_data": None}, {"quote_data": [{}]},
                     {"quote_data": [{**good, "value": [[8.5]]}]}, {"quote_data": [{**good, "value": None}]}):
            with self.subTest(data=data):
                self.service.reply = lambda path, form, cookies, data=data: (
                    self.service.json(status_code=0, data=data) if path == NAMES else reply(path, form, cookies))
                self.assertEqual(self.run_cli("list", "--details"), 1)
                self.assertIn("部分名称和现价未获取", self.output)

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
            ("分组", "股票代码", "股票名称", "加入自选价格", "加入自选日期", "现价", "加入以来涨跌幅（未复权）",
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
        for now, joined in [(None, "9.87"), (0, "9.87"), ("--", "9.87"), ("NaN", "9.87"), (9, "0")]:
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
        self.assertEqual(self.run_cli("preflight", path), 0)
        self.assertIn("1 只股票同时出现在多个分组", self.output)

    def test_diff_compares_market(self):
        reply = self.service.reply

        def other_market(path, form, cookies):
            code, body, headers = reply(path, form, cookies)
            return code, body.replace(b"600000|,17|", b"600000|,20|") if path == QUERY else body, headers

        self.service.reply = other_market
        code, lines = self.diff_lines(self.archive({"旧组.txt": "600000"}, "market.zip"))
        self.assertEqual([line[:3] for line in lines], [["+", "600000", "17"], ["-", "600000", "20"]])

    def test_diff_default_stocks(self):
        self.service.stocks = ["600000", "600001"]
        code, lines = self.diff_lines(self.text("600000\n000001"), "--group", "我的自选")
        self.assertEqual(code, 0)
        self.assertNotIn("没有此分组", self.output)
        self.assertIn("'我的自选' 清单 2 只，分组 2 只，新增 1，保留 1，移出 1", self.output)
        self.assertEqual([line[:2] for line in lines], [["+", "000001"], ["=", "600000"], ["-", "600001"]])
        self.assertFalse(self.service.writes())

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
        self.assertEqual(self.service.writes(), [NEW, BATCH])
        self.assertEqual(self.run_cli("verify", self.zip, "--anchor", "旧组"), 0)
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(len(self.service.writes()), 2)

    def test_lost_reply_stops_without_retry(self):
        self.service.faults[BATCH, 1] = "lost"
        apply = ("import", self.zip, "--anchor", "旧组", "--apply")
        self.assertEqual(self.run_cli(*apply), 2)
        self.assertIn("停在分组 '新组'", self.output)
        self.assertEqual(self.service.writes(), [NEW, BATCH])
        self.assertEqual(self.run_cli("verify", self.zip, "--anchor", "旧组"), 0)

    def test_interrupted_import_reports_progress_and_append_completes_it(self):
        path = self.archive({"甲.txt": "600001", "乙.txt": "600001\n000001"}, "two.zip")
        self.service.faults[BATCH, 2] = 500
        apply = ("import", path, "--anchor", "旧组", "--apply")
        self.assertEqual(self.run_cli(*apply), 2)
        self.assertRegex(self.output, r"停在分组 '乙'.*已完成：'甲'")
        self.assertEqual(self.run_cli(*apply), 2)
        self.assertIn("未覆盖", self.output)
        self.assertEqual(self.run_cli("append", path, "--apply"), 0)
        self.assertEqual(self.service.members("乙"), ["600001", "000001"])
        self.assertEqual(self.run_cli("verify", path, "--anchor", "旧组"), 0)

    def test_import_text_file(self):
        path = self.folder / "文本组.txt"
        path.write_text("600001\n", "utf-8")
        self.assertEqual(self.run_cli("import", str(path), "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("文本组"), ["600001"])
        self.assertEqual(self.run_cli("import", str(path), "--group", "我的自选", "--anchor", "旧组"), 2)
        self.assertEqual(self.run_cli("import", str(path), "--group", "a b", "--anchor", "旧组"), 2)

    def test_same_code_in_other_market_is_not_a_match(self):
        self.service.groups.append(["0_3", "新组", ["600001", "000001", "300001"]])
        self.service.markets = {"300001": "20"}
        self.assertEqual(self.run_cli("verify", self.zip, "--anchor", "旧组"), 2)

    def append(self, text, *args):
        path = self.folder / "追加.txt"
        path.write_text(text, "utf-8")
        return self.run_cli("append", str(path), "--group", "旧组", *args)

    def test_append(self):
        self.service.groups[0][2] = ["510300", "600000"]
        self.service.markets = {"510300": "20"}
        others = [list(x) for x in self.service.groups[1:]]
        text = "600001\n600000\n000001"
        self.assertEqual(self.append(text), 0)
        self.assertIn("'旧组' 现有 2 只，将追加 2 只：600001 000001", self.output)
        self.assertIn("预检通过，未写入", self.output)
        self.assertFalse(self.service.writes())
        self.assertEqual(self.append(text, "--apply"), 0)
        self.assertEqual(self.service.members("旧组"), ["600001", "000001", "510300", "600000"])
        self.assertEqual(self.service.groups[1:], others)
        self.assertEqual(self.append(text, "--apply"), 0)
        self.assertEqual(self.service.writes(), [BATCH])

    def test_append_splits_large_list_in_order(self):
        codes = [f"601{n:03d}" for n in range(101)]
        self.assertEqual(self.append("\n".join(codes), "--apply"), 0)
        self.assertEqual(self.service.members("旧组"), [*codes, "600000"])
        self.assertEqual(self.service.writes(), [BATCH, BATCH])

    def test_append_refuses_missing_or_dynamic_group(self):
        for name in ("不存在", "动态组"):
            path = self.archive({"旧组.txt": "600001", f"{name}.txt": "600001"}, f"{name}.zip")
            self.assertEqual(self.run_cli("append", path, "--apply"), 2)
            self.assertIn(repr(name), self.output)
        self.assertFalse(self.service.writes())

    def test_append_stops_when_other_group_changes(self):
        reply = self.service.reply

        def other_device(path, form, cookies):
            if path == BATCH:
                self.service.groups[1][1] = "改名"
            return reply(path, form, cookies)

        self.service.reply = other_device
        self.assertEqual(self.append("600001", "--apply"), 2)
        self.assertIn("其他分组发生变化", self.output)

    def screen(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = g.main(["screen", *args])
        self.output = out.getvalue() + err.getvalue()
        return code

    def test_screen(self):
        path = self.folder / "选股.txt"
        self.assertEqual(self.screen("条件甲", "--limit", "2", "--save", str(path)), 0)
        self.assertIn("条件甲 (3)", self.output)
        self.assertIn("命中 3 只，显示前 2 只", self.output)
        self.assertRegex(self.output, r"600000 +17 +10\.857 +浦发银行")
        self.assertNotRegex(self.output, r"(?m)^ +HK0700")
        self.assertIn("已保存 2 只，略过 1 只不支持导入的品种", self.output)
        self.assertEqual(path.read_text(), "600000\n000001\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("/verify2", self.service.paths())
        self.assertEqual(self.run_cli("diff", str(path), "--group", "旧组"), 0)

    def test_screen_failures(self):
        self.assertEqual(self.screen("无法理解"), 2)
        self.assertIn("无法理解", self.output)
        self.service.screened = [("HK0700", "177")]
        path = self.folder / "空.txt"
        self.assertEqual(self.screen("条件甲", "--save", str(path)), 2)
        self.assertFalse(path.exists())
        count = len(self.service.log)
        path.write_text("keep")
        for args in ([], [" "], ["条件", "--save", str(path)], ["条件", "--save", str(self.folder / "a.csv")],
                     ["条件", "--save", str(self.folder / "absent" / "a.txt")], ["条件", "--limit", "0"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.screen(*args)
        self.assertEqual((path.read_text(), len(self.service.log)), ("keep", count))

    def test_screen_limits(self):
        for code in (403, 429, 500):
            with self.subTest(code):
                self.service.counts.clear()
                self.service.faults = {(PLATE, 1): code}
                self.assertEqual(self.screen("条件甲"), 2)
                self.assertIn("限流" if code < 500 else "暂时不可用", self.output)
                self.assertNotIn("回读", self.output)
        self.service.faults = {}
        self.service.screened = [(str(n), "33") for n in range(10000)]
        self.assertEqual(self.screen("条件甲"), 2)
        self.assertIn("增加条件", self.output)

    def text(self, content, name="清单.txt"):
        path = self.folder / name
        path.write_text(content, "utf-8")
        return str(path)

    def test_risk_warning_market(self):
        self.service.names["600365"] = "*ST样例"
        path = self.text("600365\n600001")
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("旧组"), ["600365", "600001", "600000"])
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 0)
        self.assertEqual(self.service.writes(), [BATCH])
        code, lines = self.diff_lines(path, "--group", "旧组")
        self.assertEqual([line[:3] for line in lines],
                         [["=", "600365", "22"], ["=", "600001", "17"], ["-", "600000", "17"]])
        self.service.names["600365"] = "摘帽样例"  # 分组仍保存旧编号时也是同一只
        self.service.markets["600365"] = "22"
        self.assertEqual(self.diff_lines(path, "--group", "旧组")[1], [
            [*line[:-1], "摘帽样例"] if line[1] == "600365" else line for line in lines])

    def test_other_supported_kinds(self):
        text = "510300\n159915\n920002\n302132\n689009"
        self.assertEqual(self.run_cli("import", self.text(text, "混合.txt"), "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("混合"), text.split())
        content = next(f for _, p, f in self.service.log if p == BATCH)["info_list"][0]["add_content"]
        self.assertTrue(content.endswith(",20|36|151|33|17|"))

    def test_unknown_code_stops_before_login(self):
        self.service.absent = {"600009"}
        path = self.text("600001\n600009")
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 2)
        self.assertIn("没有查到：600009", self.output)
        self.service.absent.clear()
        self.service.faults = {(PLATE, 2): 500}
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 2)
        self.assertIn("无法核对清单", self.output)
        reply = self.service.reply
        self.service.reply = lambda path, form, cookies: (
            self.service.select([("600001", "17"), ("600009", "33")], "代码 (2)") if path == PLATE
            else reply(path, form, cookies))
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 2)
        self.assertIn("没有查到：600009", self.output)
        self.assertNotIn("/verify2", self.service.paths())

    def test_list_check_does_not_need_quotes(self):
        self.service.faults = {(NAMES, n): 403 for n in (1, 2, 3)}
        path = self.text("600001")
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("旧组"), ["600001", "600000"])
        self.assertFalse(self.name_requests())
        self.assertEqual(self.run_cli("append", self.text("平安银行"), "--group", "旧组"), 2)
        self.assertIn("改用代码", self.output)

    def test_stock_names_in_list(self):
        self.service.names |= {"600365": "*ST样例", "000002": "万  科Ａ", "689009": "九号公司-WD"}
        path = self.text("平安银行\n万科A\n*ST样例\n600001\n九号公司")
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("旧组"), ["000001", "000002", "600365", "600001", "689009", "600000"])
        self.assertIn("平安银行 = 000001", self.output)

    def test_list_accepts_full_width_and_spaces(self):
        path = self.text(" ６００００１ \n平安银行　\n")
        self.assertEqual(self.run_cli("append", path, "--group", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("旧组"), ["600001", "000001", "600000"])

    def test_name_lookup_ignores_unsupported_kinds(self):
        self.service.names["HK0700"] = "平安银行"
        self.service.markets = {"HK0700": "177"}
        self.assertEqual(self.run_cli("append", self.text("平安银行"), "--group", "旧组"), 0)
        self.assertIn("平安银行 = 000001", self.output)

    def test_similar_name_query_failure_keeps_reason(self):
        self.service.faults = {(PLATE, 2): 500}
        self.assertEqual(self.run_cli("append", self.text("没有这只"), "--group", "旧组"), 2)
        self.assertIn("无法确定名称对应的股票：没有这只", self.output)

    def test_shared_codes_counted_after_names_resolved(self):
        path = self.archive({"甲.txt": "平安银行", "乙.txt": "000001"}, "shared.zip")
        self.assertEqual(self.run_cli("import", path, "--anchor", "旧组"), 0)
        self.assertIn("1 只股票同时出现在多个分组", self.output)

    def test_ambiguous_or_missing_name_stops(self):
        self.service.names |= {"601318": "中国平安", "000002": "重名", "000003": "重名"}
        for text, expected in (("平安", "平安（相近：000001 平安银行、601318 中国平安）"), ("没有这只", "没有这只（没有相近"),
                               ("重名", "重名（相近：000002 重名、000003 重名）"), ("平安银行\n000001", "重复")):
            with self.subTest(text):
                self.assertEqual(self.run_cli("append", self.text(text), "--group", "旧组", "--apply"), 2)
                self.assertIn(expected, self.output)
        self.assertFalse(self.service.writes())

    def test_quote_columns(self):
        self.service.groups = [["0_1", "旧组", ["600000"]]]
        self.service.extra = {"199112": "-1.50", "19": "250000000", "1968584": "0.75", "2034120": "-3.2",
                              "3475914": 12300000000.0, "3541450": None}
        path = self.folder / "quotes.xlsx"
        self.assertEqual(self.run_cli("list", "--details", "--quotes", "--xlsx", str(path)), 0)
        self.assertRegex(self.output, r"600000 .* -1\.50% +2\.50 +0\.75% +-3\.20 +- +123\.00 +浦发银行")
        self.assertRegex(self.output, r"代码 +市场 .*换手率.*名称")
        book = openpyxl.load_workbook(path)
        self.addCleanup(book.close)
        head, row = list(book.active.iter_rows(values_only=True))[:2]
        self.assertEqual(dict(zip(head, row))["成交额（亿元）"], 2.5)
        self.assertEqual(row[7:13], (-0.015, 2.5, 0.0075, -3.2, None, 123))

    def adjust(self, *args):
        self.service.groups = [["0_1", "旧组", ["600000"]]]
        return self.run_cli("list", "--details", "--adjust", *args)

    def line(self, raw, qfq):
        self.service.lines = {"actual": raw, "forward": qfq}

    def lines(self):
        return [path for path in self.service.paths() if path == LINE]

    def test_adjust(self):
        self.service.exdates = {"600000": ["20260626"]}
        # 10 转 10 派 1 元：前复权价为（不复权价 - 0.1）/ 2
        self.line([("20260102", 10, 9.6)], [("20260102", 4.95, 4.75)])
        path = self.folder / "adjusted.xlsx"
        self.assertEqual(self.adjust("--xlsx", str(path)), 0)
        self.assertRegex(self.output, r"600000 +17 +9\.87 +2026-01-02 +10\.857 +\+122\.25% +浦发银行")
        self.assertEqual(len(self.lines()), 2)
        book = openpyxl.load_workbook(path)
        self.addCleanup(book.close)
        head, row = list(book.active.iter_rows(values_only=True))[:2]
        self.assertAlmostEqual(row[head.index("加入以来涨跌幅")], 1.222518)
        self.assertEqual(row[head.index("涨跌幅口径")], "前复权")

    def test_adjust_skips_stocks_without_events(self):
        self.service.exdates = {"600000": ["20251231", "20251226"]}
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+10\.00% +浦发银行")
        self.assertFalse(self.lines())

    def test_adjust_uses_previous_trading_day(self):
        self.service.joined[0]["T"] = "20260103"
        self.service.exdates = {"600000": ["20260105"]}
        self.line([("20260102", 10, 9.6), ("20260105", 9, 8.7)],
                  [("20260102", 9, 8.6), ("20260105", 9, 8.7)])
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")
        self.service.joined[0]["T"] = "20260101"
        self.line([("20251231", 10, 9.6)], [("20251231", 9, 8.6)])
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")

    def test_adjust_when_added_before_open_on_ex_date(self):
        self.service.joined[0]["T"] = "20260105"
        self.service.exdates = {"600000": ["20260105"]}
        self.line([("20260102", 10, 9.6), ("20260105", 9, 8.7)], [("20260102", 9, 8.6), ("20260105", 9, 8.7)])
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")

    def test_adjust_survives_unreadable_event_reply(self):
        reply = self.service.reply
        self.service.reply = lambda path, form, cookies: (
            (200, b"<html>", {}) if path == PLATE else reply(path, form, cookies))
        self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")

    def test_adjust_uses_china_date(self):
        self.service.exdates = {"600000": ["20260626"]}
        self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
        now = datetime(2026, 6, 25, 20, tzinfo=timezone.utc)  # 国内已是 6 月 26 日
        with patch.object(g, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone=None: now.astimezone(zone)
            self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")

    def test_adjust_checks_stock_added_today(self):
        self.service.joined[0]["T"] = "20260105"
        self.service.exdates = {"600000": ["20260105"]}
        self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
        now = datetime(2026, 1, 5, 1, tzinfo=timezone.utc)  # 除权日开盘前
        with patch.object(g, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone=None: now.astimezone(zone)
            self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")

    def test_adjust_refuses_ambiguous_day(self):
        self.service.joined[0]["T"] = "20260105"
        self.service.exdates = {"600000": ["20260105"]}
        self.line([("20260102", 10, 9.6), ("20260105", 9.9, 9.5)], [("20260102", 9.8, 9.4), ("20260105", 9.9, 9.5)])
        self.assertEqual(self.adjust(), 1)
        self.assertIn("1 只未能折算", self.output)
        # 两天的折算结果只差舍入误差时可以采用
        self.line([("20260102", 10, 9.6), ("20260105", 9.9, 9.5)], [("20260102", 9, 8.6), ("20260105", 8.91, 8.51)])
        self.assertEqual(self.adjust(), 0)

    def test_adjust_on_holiday_uses_only_last_trading_day(self):
        self.service.joined[0] |= {"T": "20260103", "P": "9.87"}
        self.service.exdates = {"600000": ["20260626"]}
        self.line([("20251231", 10, 9.6), ("20260102", 9, 8.7)], [("20251231", 9, 8.6), ("20260102", 9, 8.7)])
        self.assertEqual(self.adjust(), 1)

    def test_adjust_fund_uses_finer_tolerance(self):
        self.service.stocks = ["510300"]
        self.service.prices["510300"] = "1.1"
        self.service.joined = [{"C": "510300", "M": "20", "P": "1.003", "T": "20260102"}]
        self.line([("20260102", 1.0, 0.99)], [("20260102", 0.9, 0.89)])
        self.assertEqual(self.adjust(), 1)
        self.assertIn("1 只未能折算", self.output)

    def test_adjust_rejects_broken_range(self):
        self.service.exdates = {"600000": ["20260626"]}
        for high, low in ((9.6, 10), ("nan", 9), ("inf", 9), (10, -1)):
            with self.subTest(high=high, low=low):
                self.line([("20260102", 10, 9.6)], [("20260102", high, low)])
                self.assertEqual(self.adjust(), 1)

    def test_join_record_follows_risk_market_change(self):
        for old, new in (("17", "22"), ("22", "17")):
            with self.subTest(old=old):
                self.service.joined[0]["M"] = old
                self.service.markets["600000"] = new
                self.service.exdates = {"600000": ["20260626"]}
                self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
                self.assertEqual(self.adjust(), 0)
                self.assertRegex(self.output, r"9\.87 +2026-01-02 .*\+22\.40% +浦发银行")

    def test_daily_lines_follow_risk_market_change(self):
        self.service.exdates = {"600000": ["20260626"]}
        self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
        reply = self.service.reply
        self.service.reply = lambda path, form, cookies: (  # 分组中仍是旧编号
            (lambda r: (r[0], r[1].replace(b"|,17|", b"|,22|").replace(b'"marketid": 17', b'"marketid": 22'), r[2]))(
                reply(path, form, cookies)))
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"600000 +22 .*\+22\.40% +浦发银行")

    def test_adjust_stops_event_queries_when_rate_limited(self):
        self.service.joined.append({"C": "000001", "M": "33", "P": "9.87", "T": "20260103"})
        self.service.prices["000001"] = "9"
        self.service.stocks = ["600000", "000001"]
        self.service.faults = {(PLATE, n): 429 for n in (1, 2, 3)}
        self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
        self.assertEqual(self.adjust(), 0)
        self.assertEqual(self.service.paths().count(PLATE), 1)

    def test_adjust_marks_what_it_cannot_convert(self):
        self.service.exdates = {"600000": ["20260626"]}
        for label, raw, qfq in [
            ("没有日线", [], []), ("价格不在当日区间", [("20260102", 8.1, 7.9)], [("20260102", 7.1, 6.9)]),
            ("前复权为负", [("20260102", 10, 9.6)], [("20260102", 0, -0.4)]),
        ]:
            with self.subTest(label):
                self.line(raw, qfq)
                self.assertEqual(self.adjust(), 1)
                self.assertRegex(self.output, r"\+10\.00%\* +浦发银行")
                self.assertIn("1 只未能折算", self.output)

    def test_adjust_stops_when_rate_limited(self):
        self.service.exdates = {c: ["20260626"] for c in ("600000", "000001")}
        self.service.joined.append({"C": "000001", "M": "33", "P": "9.87", "T": "20260102"})
        self.service.prices["000001"] = "9"
        self.service.stocks = ["600000", "000001"]
        self.service.faults = {(LINE, 1): 403}
        self.assertEqual(self.adjust(), 1)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("2 只未能折算", self.output)

    def test_adjust_event_query_failure_checks_every_stock(self):
        self.service.faults = {(PLATE, 1): 500}
        self.line([("20260102", 10, 9.6)], [("20260102", 9, 8.6)])
        self.assertEqual(self.adjust(), 0)
        self.assertRegex(self.output, r"\+22\.40% +浦发银行")

    def test_screen_inside_group(self):
        self.service.groups[0][2] = ["600000", "600001"]
        path = self.folder / "组内.txt"
        with patch.dict(os.environ, {"THS_USERNAME": ACCOUNT, "THS_PASSWORD": PASSWORD}):
            self.assertEqual(self.screen("条件甲", "--group", "旧组", "--save", str(path)), 0)
            self.assertFalse({"THS_USERNAME", "THS_PASSWORD"} & set(os.environ))
        self.assertIn("'旧组' 共 2 只，命中 1 只", self.output)
        self.assertEqual(path.read_text(), "600000\n")
        self.assertFalse(self.service.writes())
        self.service.screened = [("HK0700", "177")]
        for args, code, text in ((["--group", "旧组"], 0, "命中 0 只"), (["--group", "我的自选"], 0, "'我的自选' 共 1 只"),
                                 (["--group", "动态组"], 2, "动态组"), (["--group", "没有"], 2, "没有分组")):
            with self.subTest(args=args), patch.dict(os.environ, {"THS_USERNAME": ACCOUNT, "THS_PASSWORD": PASSWORD}):
                self.assertEqual(self.screen("条件甲", *args), code)
                self.assertIn(text, self.output)

    def test_screen_inside_group_ignores_risk_market_change(self):
        self.service.screened = [("600000", "22")]
        with patch.dict(os.environ, {"THS_USERNAME": ACCOUNT, "THS_PASSWORD": PASSWORD}):
            self.assertEqual(self.screen("条件甲", "--group", "旧组"), 0)
        self.assertIn("命中 1 只", self.output)

    def test_snapshot_and_changes(self):
        old, new = self.folder / "旧.json", self.folder / "新.json"
        self.service.groups.append(["0_3", "待删", ["600001"]])
        self.assertEqual(self.run_cli("snapshot", str(old)), 0)
        self.assertEqual(old.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(ACCOUNT, old.read_text("utf-8"))
        self.assertEqual(self.run_cli("changes", str(old)), 0)
        self.assertIn("没有变化", self.output)
        self.service.groups = [["0_1", "改名组", ["000001"]], ["1_9", "动态组", []], ["0_4", "新建", ["600002"]]]
        self.service.stocks = ["600000", "000001"]
        self.assertEqual(self.run_cli("changes", str(old)), 0)
        text = self.output
        for expected in ("默认自选 新增 1，移出 0", "'旧组' 改名为 '改名组'", "'改名组' 新增 1，移出 1",
                         "'待删' 已删除，原有 1 只", "'新建' 新分组，共 1 只"):
            self.assertIn(expected, text)
        self.assertRegex(text, r"\+ 000001 +33 +平安银行")
        self.assertRegex(text, r"- 600000 +17 +浦发银行")
        self.assertEqual(self.run_cli("snapshot", str(new)), 0)
        count = self.service.paths().count("/verify2")
        self.assertEqual(self.run_cli("changes", str(old), "--to", str(new), account="", password=""), 0)
        self.assertIn("'旧组' 改名为 '改名组'", self.output)
        self.assertEqual(self.service.paths().count("/verify2"), count)
        self.assertFalse(self.service.writes())

    def test_snapshot_ignores_risk_market_change(self):
        path = self.folder / "旧.json"
        self.assertEqual(self.run_cli("snapshot", str(path)), 0)
        self.service.markets["600000"] = "22"
        self.assertEqual(self.run_cli("changes", str(path)), 0)
        self.assertIn("没有变化", self.output)

    def test_damaged_snapshot(self):
        path = self.folder / "坏.json"
        good = {"format": "ths-favorite-snapshot", "version": 1, "saved_at": "2026-01-01T00:00:00+00:00",
                "stocks": [["600000", "17"]], "groups": []}
        def group(ident="0_1", name="组", members=(("600000", "17"),)):
            return {"id": ident, "name": name, "members": members}

        broken = [{}, [group("1_1")], [group(members=None)], [group(), group("0_2")], [group(), group(name="乙")],
                  *([group(members=[pair])] for pair in (("a|b", "17"), ("a,b", "17"), ("a b", "17"), ("600000", "x")))]
        for raw in (*(dumps({**good, "groups": groups}) for groups in broken),
                    "", "{}", "[]", dumps({**good, "version": 2}), dumps({**good, "stocks": [["600000"]]}),
                    dumps({**good, "groups": [{"id": "0_1"}]}), dumps(good)[:-5]):
            with self.subTest(raw=raw):
                path.write_text(raw, "utf-8")
                self.assertEqual(self.run_cli("changes", str(path)), 2)
                self.assertIn("文件无效或已损坏", self.output)
        self.assertFalse(self.service.log)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            g.main(["groups", "snapshot", str(path)])

    def test_remove(self):
        self.service.groups[0][2] = ["600365", "600000", "HK0700", "000001", "600001"]
        self.service.markets = {"HK0700": "177"}
        self.service.names["600365"] = "*ST样例"
        others, stocks = [list(x) for x in self.service.groups[1:]], list(self.service.stocks)
        path, backup = self.text("600365\n平安银行\nHK0700\n600009"), self.folder / "备份.json"
        self.assertEqual(self.run_cli("remove", path, "--group", "旧组"), 0)
        self.assertIn("'旧组' 现有 5 只，将移除 3 只，剩余 2 只", self.output)
        self.assertRegex(self.output, r"- 600365 +22 +\*ST样例")
        self.assertIn("不在分组中，跳过：600009", self.output)
        self.assertIn("--expect 3", self.output)
        self.assertFalse(self.service.writes())
        self.assertEqual(self.run_cli("remove", path, "--group", "旧组", "--apply", "--backup", str(backup),
                                      "--expect", "3"), 0)
        self.assertEqual(self.service.members("旧组"), ["600000", "600001"])
        self.assertEqual((self.service.groups[1:], self.service.stocks), (others, stocks))
        self.assertEqual(self.service.writes(), [REMOVE] * 3)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_cli("append", str(backup), "--group", "旧组", "--apply"), 0)
        self.assertEqual(sorted(self.service.members("旧组")), ["000001", "600000", "600001", "600365", "HK0700"])

    def remove(self, text, *args, expect="1", backup="备份.json"):
        return self.run_cli("remove", self.text(text), "--group", "旧组", "--apply", "--backup",
                            str(self.folder / backup), "--expect", expect, *args)

    def test_remove_needs_matching_count(self):
        self.assertEqual(self.remove("600000", expect="2"), 2)
        self.assertIn("数量与预览不符", self.output)
        self.assertEqual(self.remove("600009"), 2)
        self.assertIn("数量与预览不符", self.output)
        self.assertEqual(self.remove("600009", expect="0"), 0)
        self.assertIn("没有需要移除的股票", self.output)
        self.assertFalse(self.service.writes())
        self.assertFalse((self.folder / "备份.json").exists())

    def test_remove_matches_loose_rows(self):
        self.service.groups[0][2] = ["600000", "689009", "HK0700", "000001"]
        self.service.markets = {"HK0700": "177"}
        self.service.names["689009"] = "九号公司-WD"
        self.assertEqual(self.remove("九号公司\nhk0700\n ６０００００ ", expect="3"), 0)
        self.assertEqual(self.service.members("旧组"), ["000001"])

    def test_remove_by_name_needs_every_member_name(self):
        self.service.groups[0][2] = ["600000", "600001"]
        self.service.absent = {"600001"}
        self.assertEqual(self.run_cli("remove", self.text("样例600001"), "--group", "旧组"), 2)
        self.assertIn("改用代码", self.output)
        self.assertEqual(self.run_cli("remove", self.text("浦发银行\n600001"), "--group", "旧组"), 0)
        self.assertIn("将移除 2 只", self.output)

    def test_remove_refuses_ambiguous_code(self):
        self.service.groups[0][2] = ["600000", "000001", "000001"]
        reply = self.service.reply

        def index(path, form, cookies):
            code, body, headers = reply(path, form, cookies)
            return code, body.replace(b"|,17|33|33|", b"|,17|33|48|") if path == QUERY else body, headers

        self.service.reply = index
        self.assertEqual(self.remove("000001"), 2)
        self.assertIn("对应多只", self.output)
        self.assertFalse(self.service.writes())

    def test_remove_stops_midway(self):
        self.service.groups[0][2] = ["600000", "600001", "600002"]
        self.service.faults[REMOVE, 2] = "lost"
        self.assertEqual(self.remove("600000\n600001\n600002", expect="3"), 2)
        self.assertRegex(self.output, r"停在分组 '旧组'.*已完成：'600000'")
        self.assertEqual(self.service.writes(), [REMOVE, REMOVE])
        self.assertTrue((self.folder / "备份.json").exists())
        self.assertEqual(self.remove("600000\n600001\n600002", backup="备份2.json"), 0)
        self.assertEqual(self.service.members("旧组"), [])

    def test_remove_checks_default_stocks_after_first_write(self):
        self.service.groups[0][2] = ["600000", "600001", "600002"]
        reply = self.service.reply

        def cascade(path, form, cookies):
            result = reply(path, form, cookies)
            if path == REMOVE:
                self.service.stocks.clear()
            return result

        self.service.reply = cascade
        self.assertEqual(self.remove("600000\n600001\n600002", expect="3"), 2)
        self.assertRegex(self.output, r"默认自选.*已完成：'600000'。")
        self.assertEqual(self.service.writes(), [REMOVE])

    def test_remove_stops_when_something_else_changes(self):
        reply = self.service.reply
        for label, change in (("其他分组发生变化", lambda: self.service.groups[1].__setitem__(1, "改名")),
                              ("默认自选", lambda: self.service.stocks.clear()),
                              ("回读核验", lambda: self.service.groups[0][2].clear())):
            with self.subTest(label):
                self.service.groups = [["0_1", "旧组", ["600000", "600001"]], ["1_9", "动态组", []]]
                self.service.stocks = ["600000"]

                def other_device(path, form, cookies, change=change):
                    result = reply(path, form, cookies)
                    if path == REMOVE:
                        change()
                    return result

                self.service.reply = other_device
                self.assertEqual(self.remove("600000", backup=label + ".json"), 2)
                self.assertIn(label, self.output)

    def delete(self, name, *args):
        return self.run_cli("delete", "--group", name, *args)

    def test_delete_group_and_restore(self):
        self.service.groups.insert(1, ["0_5", "待 删", ["600001", "000001", "HK0700"]])
        self.service.markets = {"HK0700": "177"}
        before, backup = [list(x) for x in self.service.groups], str(self.folder / "备份.json")
        self.assertEqual(self.delete("待 删"), 0)
        self.assertIn("将删除分组 '待 删'，内有 3 只", self.output)
        self.assertRegex(self.output, r"- 000001 +33 +平安银行")
        self.assertFalse(self.service.writes())
        self.assertEqual(self.delete("待 删", "--apply", "--backup", backup, "--expect", "2"), 2)
        self.assertFalse(self.service.writes() or Path(backup).exists())
        self.assertEqual(self.delete("待 删", "--apply", "--backup", backup, "--expect", "3"), 0)
        self.assertEqual(self.service.groups, [before[0], before[2]])
        self.assertEqual(self.service.writes(), [DROP])
        self.assertEqual(self.run_cli("import", backup, "--group", "待 删", "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("待 删"), before[1][2])

    def test_unusable_backup_blocks_delete(self):
        with patch.object(g, "write_new", lambda path, text: path.write_text(text[:-9], "utf-8")):
            self.assertEqual(self.delete("旧组", "--apply", "--backup", str(self.folder / "b.json"), "--expect", "1"), 2)
        self.assertIn("备份", self.output)
        self.assertFalse(self.service.writes())

    def test_preview_says_when_names_are_missing(self):
        self.service.faults = {(NAMES, 1): 403}
        self.assertEqual(self.delete("旧组"), 0)
        self.assertIn("部分名称未获取", self.output)

    def test_delete_empty_group(self):
        self.service.groups.append(["0_5", "空组", []])
        self.assertEqual(self.delete("空组", "--apply", "--backup", str(self.folder / "b.json"), "--expect", "0"), 0)
        self.assertIsNone(self.service.members("空组"))

    def test_delete_refuses_unsafe_target(self):
        args = ("--apply", "--backup", str(self.folder / "b.json"), "--expect", "0")
        for name in ("动态组", "不存在", "我的自选"):
            with self.subTest(name):
                self.assertEqual(self.delete(name, *args), 2)
        self.assertFalse(self.service.writes())

    def test_delete_verifies_result(self):
        backup = str(self.folder / "b.json")
        self.service.faults[DROP, 1] = "lost"
        self.assertEqual(self.delete("旧组", "--apply", "--backup", backup, "--expect", "1"), 2)
        self.assertIn("停在分组 '旧组'", self.output)
        self.service.groups = [["0_1", "旧组", ["600000"]], ["0_2", "别的", []]]
        reply = self.service.reply
        for label, change in (("仍然存在", lambda: self.service.groups.insert(0, ["0_1", "旧组", ["600000"]])),
                              ("其他分组发生变化", lambda: self.service.groups.clear())):
            with self.subTest(label):
                def broken(path, form, cookies, change=change):
                    result = reply(path, form, cookies)
                    if path == DROP:
                        change()
                    return result

                self.service.groups = [["0_1", "旧组", ["600000"]], ["0_2", "别的", []]]
                self.service.reply = broken
                self.assertEqual(self.delete("旧组", "--apply", "--backup", str(self.folder / (label + ".json")),
                                             "--expect", "1"), 2)
                self.assertIn(label, self.output)

    def test_restore_needs_group_in_snapshot(self):
        backup = str(self.folder / "b.json")
        self.assertEqual(self.run_cli("snapshot", backup), 0)
        for name in ("不存在", "动态组"):
            self.assertEqual(self.run_cli("append", backup, "--group", name, "--apply"), 2)
        self.assertEqual(self.run_cli("diff", backup, "--group", "旧组"), 0)
        self.assertFalse(self.service.writes())

    def test_restore_empty_group(self):
        self.service.groups.append(["0_5", "空组", []])
        backup = str(self.folder / "b.json")
        self.assertEqual(self.delete("空组", "--apply", "--backup", backup, "--expect", "0"), 0)
        self.assertEqual(self.run_cli("import", backup, "--group", "空组", "--anchor", "旧组", "--apply"), 0)
        self.assertEqual(self.service.members("空组"), [])

    def test_restore_refuses_default_name_and_duplicates(self):
        path = self.folder / "b.json"
        for name, members, text in (("我的自选", [["600001", "17"]], "默认自选"),
                                    ("新", [["600001", "17"], ["600001", "22"]], "重复")):
            path.write_text(dumps({**g.SNAPSHOT, "saved_at": "2026-01-01T00:00:00+00:00", "stocks": [],
                                   "groups": [{"id": "0_1", "name": name, "members": members}]}), "utf-8")
            with self.subTest(name):
                self.assertEqual(self.run_cli("import", str(path), "--group", name, "--anchor", "旧组", "--apply"), 2)
                self.assertIn(text, self.output)
        self.assertFalse(self.service.writes())

    def test_append_refuses_default_name(self):
        self.service.groups.append(["0_5", "我的自选", []])
        self.assertEqual(self.run_cli("append", self.text("600001"), "--group", "我的自选", "--apply"), 2)
        self.assertIn("默认自选", self.output)
        self.assertFalse(self.service.writes())

    def test_snapshot_checks_saved_file(self):
        with patch.object(g, "write_new", lambda path, text: path.write_text(text.replace("600000", "600001"), "utf-8")):
            self.assertEqual(self.run_cli("snapshot", str(self.folder / "a.json")), 2)
        self.assertIn("回读不一致", self.output)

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
            if path == BATCH:
                self.service.version += 1
            return reply(path, form, cookies)

        self.service.reply = other_device
        self.assertEqual(self.run_cli("import", self.zip, "--anchor", "旧组", "--apply"), 2)
        self.assertEqual(self.service.members("新组"), [])
        self.assertEqual(self.service.writes(), [NEW, BATCH])

    def test_redirect_not_followed(self):
        self.service.faults[QUERY, 1] = "redirect"
        self.assertEqual(self.run_cli("list"), 2)
        self.assertEqual(self.service.paths()[-1], QUERY)

    def test_bad_archives_stop_before_network(self):
        text = "600001"
        bad = [{}, {"新组.txt": ""}, {"a/b.txt": text}, {"新组.csv": text}, {"我的自选.txt": text},
               {"新组.txt": "600001.SH"}, {"新组.txt": "430047"}, {"新组.txt": "12345"}, {"新组.txt": "600001\n600001 "}, {"新组.txt": "501018"}, {"新组.txt": "甲,乙"}, {"新组.txt": "甲"}, {"新组.txt": "600001\n\n000001"}, {"新组.txt": "830001"},
               {"新组.txt": "600001\n600001"},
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

    def test_unreadable_local_files_are_explained(self):
        plain, gbk = self.folder / "plain.zip", self.folder / "gbk.txt"
        plain.write_text("not a zip")
        gbk.write_bytes("浦发银行".encode("gbk"))
        absent = str(self.folder / "absent.txt")
        for args, expected in ((["preflight", str(plain)], "压缩包"), (["preflight", str(gbk)], "UTF-8"),
                               (["preflight", absent], "找不到文件"), (["diff", absent], "找不到文件"),
                               (["remove", absent, "--group", "旧组"], "找不到文件"),
                               (["remove", str(gbk), "--group", "旧组"], "UTF-8")):
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args), 2)
                self.assertIn(expected, self.output)
                self.assertNotIn("原始错误已隐藏", self.output)
                self.assertNotIn(str(self.folder), self.output)
        self.assertFalse(self.service.log)

    def test_cancel_and_hidden_errors_after_login(self):
        for error, expected in ((KeyboardInterrupt(), "已取消"), (OSError("private-value"), "原始错误已隐藏")):
            with self.subTest(error=error), patch.object(g.Client, "groups", side_effect=error):
                self.assertEqual(self.run_cli("diff", self.text("600000"), "--group", "旧组"), 2)
                self.assertIn(expected, self.output)
                self.assertNotIn("private-value", self.output)

    def test_argument_hints_are_shown(self):
        for args, expected in ((["groups", "delete", "--group", "旧组", "--apply"], "--backup"),
                               (["groups", "list", self.zip], "list 不使用清单文件"),
                               (["groups", "preflight"], "preflight 需要清单文件"),
                               (["groups", "preflight", self.zip, "--anchor", "旧组"], "preflight 需要清单文件"),
                               (["screen", " "], "条件为空")):
            err = io.StringIO()
            with self.subTest(args=args), redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                g.main(args)
            self.assertEqual(stop.exception.code, 2)
            self.assertIn(expected, err.getvalue())
        self.assertFalse(self.service.log)

    def test_invalid_arguments(self):
        for args in (["list", "--apply"], ["import", self.zip], ["import", "--anchor", "旧组"],
                     ["verify", self.zip], ["delete"], ["delete", self.zip, "--group", "旧组"], ["delete", "--group", "旧组", "--apply"],
                     ["delete", "--group", "旧组", "--apply", "--backup", "b.json"],
                     ["delete", "--group", "旧组", "--apply", "--expect", "1"],
                     ["delete", "--group", "旧组", "--apply", "--expect", "1", "--backup", self.zip],
                     ["delete", "--group", "旧组", "--expect", "1"], ["delete", "--group", "旧组", "--anchor", "旧组"],
                     ["remove"], ["remove", "a.txt"], ["remove", self.zip, "--group", "旧组"],
                     ["remove", "a.txt", "--group", "旧组", "--apply"], ["append", "b.json"],
                     ["append", "a.txt", "--backup", "b.json"], ["snapshot"], ["changes"], ["list", "--quotes"], ["list", "--adjust"],
                     ["snapshot", "a.txt"], ["diff", self.zip, "--to", "b.json"], ["diff", self.zip, "--adjust"], ["diff"], ["diff", self.zip, "--group", "旧组"],
                     ["diff", self.zip, "--apply"], ["diff", self.zip, "--anchor", "旧组"],
                     ["diff", self.zip, "--xlsx", "out.xlsx"], ["list", "--group", "旧组"], ["append"], ["append", self.zip, "--anchor", "旧组"],
                     ["append", self.zip, "--group", "旧组"], ["verify", self.zip, "--anchor", "旧组", "--details"],
                     ["list", "--anchor", "旧组", "--xlsx", "out.xlsx"], ["preflight", self.zip, "--anonymous"],
                      ["verify", self.zip, "--anchor", "旧组", "--apply"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as stop:
                g.main(["groups", *args])
            self.assertEqual(stop.exception.code, 2)
        self.assertFalse(self.service.log)


if __name__ == "__main__":
    unittest.main()
