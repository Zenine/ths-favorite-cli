# SPDX-License-Identifier: GPL-3.0-or-later
"""同花顺自选组增量导入，协议参考 sunnysab/ths-favorite f81b294。"""

import argparse
import base64
import json
import math
import os
import re
import sys
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException


class Stop(Exception):
    pass


def check(ok, reason="响应不完整，已停止"):
    if not ok:
        raise Stop(reason)


def market(code):
    check(
        re.fullmatch(r"(?:600|601|603|605|688|000|001|002|003|300|301)[0-9]{3}", code),
        "只接受沪深普通股票代码",
    )
    return "17" if code.startswith("6") else "33"


MAX_ARCHIVE = 2 * 1024 * 1024
MAX_FILES = 100
MAX_TOTAL = 1024 * 1024


def bounded(response, limit=4_000_000):
    body = bytearray()
    try:
        check(response.status_code == 200, "服务端未确认请求，请先回读")
        for chunk in response.iter_content(16384):
            check(len(body) + len(chunk) <= limit, "响应超过上限")
            body.extend(chunk)
        return bytes(body)
    finally:
        response.close()


def parse_codes(raw):
    codes = raw.decode("utf-8-sig").splitlines()
    check(codes, "清单为空")
    for code in codes:
        market(code)
    check(len(set(codes)) == len(codes), "有重复代码")
    return codes


def load_lists(path, group):
    """读取对比用的清单。压缩包中不同分组可以包含同一只股票。"""
    if path.suffix.lower() != ".txt":
        return load(path, shared=True)
    check(path.stat().st_size < 65536, "清单超过 64 KiB")
    return {group or path.stem: parse_codes(path.read_bytes())}


def load(path, *, shared=False):
    check(Path(path).stat().st_size <= MAX_ARCHIVE, "压缩包超过 2 MiB")
    remaining = MAX_TOTAL
    result, seen = {}, set()
    with zipfile.ZipFile(path) as z:
        check(len(z.infolist()) <= MAX_FILES, "分组超过 100 个")
        for entry in z.infolist():
            check(
                entry.file_size <= remaining
                and entry.file_size < 65536
                and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                and entry.orig_filename == entry.filename
                and re.fullmatch(r"[\w-]{1,16}\.txt", entry.filename),
                "压缩包中有无效文件",
            )
            name = entry.filename[:-4]
            check(name not in result and name != "我的自选", "分组名称冲突")
            with z.open(entry) as src:
                raw = src.read(min(65536, remaining + 1))
                check(len(raw) == entry.file_size and not src.read(1), "清单大小异常")
            remaining -= len(raw)
            codes = parse_codes(raw)
            check(shared or seen.isdisjoint(codes), "有重复代码")
            seen.update(codes)
            result[name] = codes
    check(result, "没有可导入的清单")
    return result


def decode(obj):
    check(obj.get("status_code") == 0, "分组接口拒绝请求")
    body = obj.get("data") or {}
    check(
        str(body.get("version")).isdigit() and isinstance(body.get("group_list"), list)
    )
    groups, ids = {}, set()
    for row in body["group_list"]:
        ident, name = str(row["id"]), row["name"]
        check(
            name and ident and name not in groups and ident not in ids,
            "分组名称或编号重复",
        )
        ids.add(ident)
        codes = tuple(
            filter(None, (row.get("content") or "").partition(",")[0].split("|"))
        )
        if not ident.startswith("1_") and row.get("num") is not None:
            check(len(codes) == int(row["num"]), "分组成员数量与接口声明不一致")
        groups[name] = ident, codes
    expected = body.get("ids")
    if expected:
        keys = re.split("[,|]", expected) if isinstance(expected, str) else expected
        check({str(k) for k in keys if k} == ids, "分组编号不完整")
    return str(body["version"]), groups


def members(obj):
    """按接口顺序返回组名和成员，动态组成员不在此接口中，记为 None。"""
    decode(obj)
    result = []
    for row in obj["data"]["group_list"]:
        if str(row["id"]).startswith("1_"):
            result.append((row["name"], None))
            continue
        codes, _, markets = (row.get("content") or "").partition(",")
        codes, markets = ([x for x in part.split("|") if x] for part in (codes, markets))
        check(len(codes) == len(markets), "分组成员与市场编号数量不一致")
        result.append((row["name"], list(zip(codes, markets, strict=True))))
    return result


def parse_joined(raw):
    """解析加入默认自选时的价格和日期，缺失的单项记为 None。"""
    try:
        text = xml_item(raw, "查询加入记录")["selfstock_detail"]
        rows = json.loads(base64.b64decode(text, validate=True)) if text else []
        check(isinstance(rows, list))
        result = {}
        for row in rows:
            price = float(row["P"]) if row["P"] else None
            check(price is None or math.isfinite(price))
            day = datetime.strptime(row["T"], "%Y%m%d").date() if row["T"] else None  # noqa: DTZ007
            result[str(row["C"]), str(row["M"])] = price, day
        return result
    except (ValueError, KeyError, TypeError):
        raise Stop("加入记录格式异常") from None


def parse_price(text):
    """停牌、退市或无报价时返回 None。"""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def parse_quotes(raw, market_id):
    """返回名称和现价，现价缺失时为 None。"""
    try:
        text = re.fullmatch(r"multimarketreal\((.*)\)\s*", raw.decode("utf-8"), re.DOTALL)[1]
        rows = json.loads(text)[market_id].items()
        return {
            (code, market_id): (row["name"].strip(), parse_price(row.get("10")))
            for code, row in rows
            if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"].strip()
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop("行情响应格式异常") from None


def fetch_quotes(pairs):
    """从公开行情接口按市场分批查询名称和现价，不携带登录会话。返回结果和是否全部查询成功。"""
    wanted = {}
    for code, market_id in pairs:
        if re.fullmatch(r"[0-9A-Za-z.]*[0-9A-Za-z]", code) and market_id.isdigit():
            wanted.setdefault(market_id, {})[code] = None
    batches = [
        (market_id, list(codes)[i : i + 100])
        for market_id, codes in wanted.items()
        for i in range(0, len(codes), 100)
    ]
    result = {}
    with requests.Session() as http:
        http.trust_env = False
        for attempt in range(2):  # 接口偶发 502，失败的批次只重试一轮
            if attempt:
                time.sleep(1)
            failed = []
            for market_id, codes in batches:
                try:
                    response = http.get(
                        f"https://d.10jqka.com.cn/multimarketreal/{market_id}/{'_'.join(codes)}/10",
                        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.10jqka.com.cn/"},
                        allow_redirects=False,
                        timeout=5,
                        stream=True,
                    )
                    if response.status_code == 403:  # 请求过多，继续查询只会延长限制
                        response.close()
                        return result, False
                    result.update(parse_quotes(bounded(response), market_id))
                except (Stop, requests.RequestException):
                    failed.append((market_id, codes))
            batches = failed
            if not batches:
                break
    return result, not batches


def xml_item(raw, step):
    try:
        if re.match(
            rb"""<\?xml[^>]*encoding=["']gb(?:2312|k|18030)["']""",
            raw,
            re.IGNORECASE,
        ):
            raw = raw.decode("gb18030")
        root = ET.fromstring(raw, forbid_dtd=True)
    except (DefusedXmlException, ET.ParseError, ValueError):
        raise Stop("认证响应格式异常") from None
    ret = root.find("ret")
    item = root.find("item")
    check(
        ret is not None and ret.get("code") == "0" and item is not None,
        step + "未通过，未重试",
    )
    return item.attrib


class Facts:
    """按代码和市场编号汇总名称、现价和加入默认自选的记录。"""

    def __init__(self, api, pairs):
        self.complete = True
        try:
            self.joined = api.joined()
        except Stop:
            self.joined, self.complete = {}, False
            print("未获取加入价格和日期", file=sys.stderr)
        self.quotes, quoted = fetch_quotes(pairs)
        if not quoted:
            self.complete = False
            print("部分名称和现价未获取，请稍后重试", file=sys.stderr)

    def get(self, key):
        name, now = self.quotes.get(key, (None, None))
        price, day = self.joined.get(key, (None, None))
        gain = round(now / price - 1, 6) if now and price and price > 0 else None
        return name, price, day, now, gain

    def line(self, key):
        name, price, day, now, gain = self.get(key)
        cells = (key[0], 8), (key[1], 4), (price, 10), (day, 10), (now, 10)
        text = " ".join(f"{'-' if value is None else str(value):<{width}}" for value, width in cells)
        return f"{text} {'-' if gain is None else format(gain, '+.2%'):<9} {name or '-'}"

    def columns(self, keys):
        titles = [("股票名称", None), ("加入自选价格", "0.00#"), ("加入自选日期", "yyyy-mm-dd"),
                  ("现价", "0.00#"), ("加入以来涨跌幅", "0.00%")]
        rows = {key: self.get(key) for key in keys}
        return [(title, style, {key: row[i] for key, row in rows.items()})
                for i, (title, style) in enumerate(titles)]


def show(result, facts):
    for name, items in result:
        if items is None:
            print(repr(name), "动态组，未查询成员")
            continue
        print(repr(name), len(items))
        for key in items:
            print(" ", facts.line(key))


def diff(api, plan):
    """只读对比清单和手机分组，代码与市场编号都相同才算同一只。返回是否全部对比完成。"""
    groups = dict(members(api.raw_groups()))
    wanted = {name: [(code, market(code)) for code in codes] for name, codes in plan.items()}
    facts = Facts(api, [key for name in plan if groups.get(name, ()) is not None
                        for key in (*wanted[name], *groups.get(name, ()))])
    complete = facts.complete
    for name, new in wanted.items():
        old = groups.get(name, [])
        if old is None:
            print(repr(name), "动态组，无法对比")
            complete = False
            continue
        added = [key for key in new if key not in old]
        kept = [key for key in old if key in new]
        removed = [key for key in old if key not in new]
        if name in groups:
            print(repr(name), f"清单 {len(new)} 只，分组 {len(old)} 只，"
                  f"新增 {len(added)}，保留 {len(kept)}，移出 {len(removed)}")
        else:
            print(repr(name), f"手机上没有此分组，清单 {len(new)} 只")
        for sign, keys in ("+", added), ("=", kept), ("-", removed):
            for key in keys:
                print(f"  {sign}", facts.line(key))
    return complete


def sync(api, plan, anchor, apply):
    version, state = api.groups()
    check(
        anchor in state and anchor not in plan,
        "未读到指定旧组或目标与旧组重名，禁止写入",
    )
    initial = api.stocks()
    check(initial, "未确认原自选清单")
    for name, codes in plan.items():
        if name in state:
            ident, old = state[name]
            check(
                not ident.startswith("1_") and Counter(old) == Counter(codes),
                "存在同名但内容不同的分组，未覆盖",
            )
    if not apply:
        return state
    for name, codes in plan.items():
        if name in state:
            continue
        before = state
        api.create(name, version)
        version, state = api.groups()
        check(
            name in state
            and not state[name][1]
            and not state[name][0].startswith("1_"),
            "新组回读异常，已停止",
        )
        ident = state[name][0]
        check(
            {k: v for k, v in state.items() if k != name} == before,
            "旧组发生变化，已停止",
        )
        for code in reversed(codes):
            expected = Counter(state[name][1]) + Counter([code])
            api.add(ident, code, version)
            version, state = api.groups()
            check(
                state.get(name, (None,))[0] == ident
                and Counter(state[name][1]) == expected,
                "追加未通过回读核验，不自动重试",
            )
            check(
                {k: v for k, v in state.items() if k != name} == before,
                "其他分组发生变化，已停止",
            )
        check(initial <= api.stocks(), "默认自选与原清单不符，已停止")
        print(name, len(state[name][1]), "条已核对", flush=True)
    check(all(Counter(state[n][1]) == Counter(cs) for n, cs in plan.items()))
    return state


# 与上游 config.py 的自选数据协议保持一致。认证请求单独处理。
DATA_HEADERS = {
    "User-Agent": (
        "Hexin_Gphone/11.28.03 (Royal Flush) hxtheme/0 innerversion/G037.09.028.1.32 "
        "followPhoneSystemTheme/0 userid/000000000 getHXAPPAccessibilityMode/0 "
        "hxNewFont/1 isVip/0 getHXAPPFontSetting/normal getHXAPPAdaptOldSetting/0 okhttp/3.14.9"
    ),
}


class Client:
    def __init__(self):
        self.http = requests.Session()
        self.http.trust_env = False

    def send(self, action, data):
        routes = {
            "groups": (
                "GET",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/query",
            ),
            "stocks": (
                "GET",
                "https://t.10jqka.com.cn/newcircle/group/getSelfStockWithMarket/",
            ),
            "joined": (
                "GET",
                "https://ugc.10jqka.com.cn/selfstock_detail",
            ),
            "new": (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/add",
            ),
            "add": (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/content/v1/add",
            ),
        }
        check(action in routes, "拒绝未授权操作")
        method, url = routes[action]
        kwargs = {"params" if method == "GET" else "data": data}
        r = self.http.request(
            method,
            url,
            headers=DATA_HEADERS,
            allow_redirects=False,
            timeout=12,
            stream=True,
            **kwargs,
        )
        return bounded(r)

    def request(self, action, data):
        obj = json.loads(self.send(action, data))
        check(isinstance(obj, dict))
        if action in ("new", "add"):
            check(obj.get("status_code") == 0, "服务端未确认写入，请先回读")
        return obj

    def raw_groups(self):
        return self.request("groups", {"from": "sjcg_gphone", "types": "0,1"})

    def groups(self):
        return decode(self.raw_groups())

    def stock_list(self):
        obj = self.request("stocks", {})
        check(obj.get("errorCode") == 0 and isinstance(obj.get("result"), list))
        return [(str(s["code"]), str(s["marketid"])) for s in obj["result"]]

    def stocks(self):
        return set(self.stock_list())

    def joined(self):
        try:
            return parse_joined(self.send("joined", {"reqtype": "download", "app_flag": "0E"}))
        except requests.RequestException:
            raise Stop("查询加入记录连接失败") from None

    def create(self, name, version):
        self.request(
            "new",
            {"name": name, "type": "0", "version": version, "from": "sjcg_gphone"},
        )

    def add(self, ident, code, version):
        self.request(
            "add",
            {
                "id": ident,
                "content": code + "," + market(code),
                "num": "1",
                "version": version,
                "from": "sjcg_gphone",
            },
        )

    def _post_login(self, url, params, step):
        try:
            response = self.http.post(
                url, data=params, allow_redirects=False, timeout=12, stream=True
            )
            raw = bounded(response, 131072)
        except requests.RequestException:
            raise Stop(step + "连接失败，未重试") from None
        return response.cookies, raw

    def auth(self, step, params):
        _, raw = self._post_login("https://auth.10jqka.com.cn/verify2", params, step)
        return xml_item(raw, step)

    def key(self):
        data = self.auth("获取登录公钥", {"reqtype": "do_rsa", "type": "get_pubkey"})
        pub = serialization.load_pem_public_key(data["pubkey"].encode("ascii"))
        check(isinstance(pub, rsa.RSAPublicKey), "登录公钥格式异常")
        check(pub.key_size >= 1024, "登录公钥不符合接口最低要求")
        if pub.key_size < 2048:
            print(
                "提示：服务端仍使用旧规格登录公钥，传输依赖 HTTPS 保护。",
                file=sys.stderr,
            )
        return pub, data.get("rsa_version") or "default_5"

    def login(self, key, account, password):
        pub, version = key
        info = self.auth(
            "同花顺账号登录",
            {
                "account": seal(pub, account),
                "passwd": seal(pub, password),
                "reqtype": "unified_login",
                "msg": "1",
                "rsa_version": version,
                "ta_appid": "2022021114090152",
            },
        )
        uid, sid = info["userid"], info["sessionid"]
        check(uid and sid)
        result = self.auth(
            "登录确认",
            {
                "reqtype": "mainverify",
                "userid": uid,
                "sessionid": sid,
                "qsid": "8003",
                "product": "S01",
                "version": "11.4.1.3",
                "imei": "ZjI6MDY6NGE6NzI6MjQ6NTA=",
                "sdsn": "",
                "rsa_version": info.get("rsa_version") or version,
                "nohqlist": "0",
                "securities": "%E5%90%8C%E8%8A%B1%E9%A1%BA%E8%BF%9C%E8%88%AA%E7%89%88",
            },
        )
        sig = next(
            (
                x.partition("=")[2]
                for x in result["passport"].split("|")
                if x.startswith("signvalid=")
            ),
            None,
        )
        check(sig, "登录确认信息不完整")
        cookies, _ = self._post_login(
            "https://upass.10jqka.com.cn/docookie2.php",
            {"userid": uid, "sessionid": sid, "signvalid": sig},
            "会话确认",
        )
        check(
            cookies.get("userid") == uid,
            "未能确认登录会话与账号一致",
        )
        self.identity = (uid, sid)

    def storage(self):
        uid, sid = self.identity
        data = {
            "userid": uid,
            "sessionid": sid,
            "reqtype": "download",
            "appname": "blockstock",
            "storepath": "/",
            "storetype": "2",
            "version": "0",
            "clienttype": "hevo_pc",
            "expires": (datetime.now().astimezone() + timedelta(days=1)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
        }
        r = self.http.post(
            "https://cs.10jqka.com.cn/multiStorage",
            data=data,
            headers=DATA_HEADERS,
            timeout=12,
            allow_redirects=False,
            stream=True,
        )
        raw = bounded(r)
        return parse_storage(raw)


def fields(raw):
    pos = 0

    def number():
        nonlocal pos
        v = 0
        for shift in range(0, 70, 7):
            check(pos < len(raw))
            n = raw[pos]
            pos += 1
            v |= (n & 127) << shift
            if n < 128:
                return v
        raise Stop("分组格式异常")

    out = {}
    while pos < len(raw):
        tag = number()
        check(tag >> 3 and tag % 8 in (0, 2))
        value = number()
        if tag % 8 == 2:
            end = pos + value
            check(end <= len(raw))
            value = raw[pos:end]
            pos = end
        out.setdefault(tag, []).append(value)
    return out


def parse_storage(raw):
    check(0 < len(raw) <= 4000000)
    groups = {}
    try:
        packet = fields(raw)
        check(len(packet.get(8, [])) == 1 and len(packet.get(16, [])) == 1)
        for chunk in packet.get(26, []):
            entry = fields(chunk)
            (kind,), (inner,) = entry[10], entry[26]
            # 类型不是 08 开头的单个编号时，是客户端的其他配置。
            if not re.fullmatch(rb"\x08[\x80-\xff]*[\x00-\x7f]", kind):
                continue
            record = fields(inner)
            if 26 not in record:
                continue  # 没有成员字段的记录不是分组
            (encoded,), (payload,) = record[10], record[26]
            if not encoded and payload == b",":
                continue  # 已删除的分组只留下空记录
            name = base64.b64decode(encoded, validate=True).decode("gbk")
            check(name and name not in groups)
            codes, markets = payload.decode("ascii").rsplit(",", 1)
            values = tuple(filter(None, codes.split("|")))
            check(len(values) == len(list(filter(None, markets.split("|")))))
            groups[name] = values
    except (ValueError, KeyError, TypeError):
        raise Stop("下载结果格式无法核实") from None
    return groups


def seal(pub, value):
    return base64.b64encode(
        pub.encrypt(value.encode("utf-8"), padding.PKCS1v15())
    ).decode("ascii")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "参数无效，请使用 --help 查看说明。\n")


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("module", choices=["groups"])
    parser.add_argument("command", choices=["preflight", "list", "diff", "import", "verify"])
    parser.add_argument("archive", nargs="?", type=Path)
    parser.add_argument("--anchor", help="已有的手机分组，导入时必填")
    parser.add_argument("--apply", action="store_true", help="仅允许向新建的分组追加")
    parser.add_argument(
        "--details", action="store_true", help="list 显示成员、名称、现价和加入自选的记录"
    )
    parser.add_argument("--xlsx", type=Path, help="list 导出到新的 Excel 文件")
    parser.add_argument("--anonymous", action="store_true", help="导出时忽略自定义作者")
    parser.add_argument("--group", help="diff 使用文本清单时指定手机分组名，默认用文件名")
    args = parser.parse_args(argv)
    full = args.details or args.xlsx
    if (full or args.anonymous) and (args.command != "list" or args.anchor):
        parser.error("明细和导出仅用于不带 --anchor 的 list")
    if args.xlsx and (
        args.xlsx.suffix.lower() != ".xlsx" or args.xlsx.exists() or not args.xlsx.parent.is_dir()
    ):
        parser.error("请指定已有目录中不存在的 .xlsx 文件")
    if args.command == "diff" and (not args.archive or args.anchor):
        parser.error("diff 需要清单文件，不使用 --anchor")
    if args.group and (args.command != "diff" or args.archive.suffix.lower() != ".txt"):
        parser.error("--group 仅用于 diff 的文本清单")
    if args.apply and args.command != "import":
        parser.error("仅 import 支持 --apply")
    if args.command in ("import", "verify") and not (args.archive and args.anchor):
        parser.error("请指定分组压缩包及 --anchor 旧组名称")
    os.environ.pop("SSLKEYLOGFILE", None)
    account = os.environ.pop("THS_USERNAME", "")
    password = os.environ.pop("THS_PASSWORD", "")
    api = Client()
    try:
        if args.command == "diff":
            plan = load_lists(args.archive, args.group)
        else:
            plan = load(args.archive) if args.archive else {}
            for name, codes in plan.items():
                print(name, len(codes), "条", flush=True)
        key = api.key()
        if args.command == "preflight":
            print("登录公钥已验证格式，未登录，未写入")
            return 0
        check(account and password, "缺少本机同花顺账号配置")
        api.login(key, account, password)
        del password, account
        if args.command == "diff":
            return int(not diff(api, plan))
        if args.command == "list":
            raw = api.raw_groups()
            _, groups = decode(raw)
            print("分组接口返回", len(groups), "组")
            if args.anchor:
                print("旧组匹配", args.anchor in groups)
                if args.anchor not in groups:
                    storage = api.storage()
                    print(
                        "下载接口返回",
                        len(storage),
                        "组，旧组匹配",
                        args.anchor in storage,
                    )
                    return 1
                print("默认自选", len(api.stocks()), "条")
                return 0
            stocks = api.stock_list()
            print("默认自选", len(stocks), "条")
            if not full:
                for name, (ident, items) in groups.items():
                    dynamic = ident.startswith("1_")
                    print(repr(name), "动态组，未查询成员" if dynamic else len(items))
                return int(not groups)
            result = [("我的自选", stocks), *members(raw)]
            keys = [key for _, items in result for key in items or []]
            facts = Facts(api, keys)
            if args.details:
                show(result, facts)
            if args.xlsx:
                from ths import export

                export(args.xlsx, result, anonymous=args.anonymous, columns=facts.columns(keys))
                print("已导出 Excel")
            complete = groups and all(items is not None for _, items in result)
            return int(not (complete and facts.complete))
        state = sync(api, plan, args.anchor, args.apply)
        if args.command == "verify" or args.apply:
            check(
                all(
                    n in state and Counter(state[n][1]) == Counter(cs)
                    for n, cs in plan.items()
                ),
                "尚有分组未完成",
            )
            print("全部目标组成员核对通过")
            return 0
        print("预检通过，未写入")
        return 0
    except Stop as exc:
        print(str(exc), file=sys.stderr)
    except (KeyboardInterrupt, Exception):  # noqa: BLE001 认证异常可能包含会话信息
        print("已停止，请先只读核对。原始错误已隐藏。", file=sys.stderr)
    finally:
        api.http.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
