# SPDX-License-Identifier: GPL-3.0-or-later
"""同花顺自选组增量导入，协议参考 sunnysab/ths-favorite f81b294。"""

import argparse
import base64
import json
import os
import re
import sys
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


def load(path):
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
            codes = raw.decode("utf-8-sig").splitlines()
            check(codes, "清单为空")
            for c in codes:
                market(c)
                check(c not in seen, "有重复代码")
                seen.add(c)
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

    def request(self, action, data):
        routes = {
            "groups": (
                "GET",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/query",
            ),
            "stocks": (
                "GET",
                "https://t.10jqka.com.cn/newcircle/group/getSelfStockWithMarket/",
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
        raw = bounded(r)
        obj = json.loads(raw)
        check(isinstance(obj, dict))
        if method == "POST":
            check(obj.get("status_code") == 0, "服务端未确认写入，请先回读")
        return obj

    def groups(self):
        return decode(self.request("groups", {"from": "sjcg_gphone", "types": "0,1"}))

    def stocks(self):
        obj = self.request("stocks", {})
        check(obj.get("errorCode") == 0 and isinstance(obj.get("result"), list))
        return {(str(s["code"]), str(s["marketid"])) for s in obj["result"]}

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
        chunks = packet.get(26, [])
        check(packet.get(8) == [len(chunks)] and len(packet.get(16, [])) == 1)
        for chunk in chunks:
            (inner,) = fields(chunk)[26]
            record = fields(inner)
            (encoded,) = record[10]
            name = base64.b64decode(encoded, validate=True).decode("gbk")
            check(name and name not in groups)
            (payload,) = record.get(26, [b","])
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
    parser.add_argument("command", choices=["preflight", "list", "import", "verify"])
    parser.add_argument("archive", nargs="?", type=Path)
    parser.add_argument("--anchor", help="已有的手机分组，导入时必填")
    parser.add_argument("--apply", action="store_true", help="仅允许向新建的分组追加")
    args = parser.parse_args(argv)
    if args.apply and args.command != "import":
        parser.error("仅 import 支持 --apply")
    if args.command in ("import", "verify") and not (args.archive and args.anchor):
        parser.error("请指定分组压缩包及 --anchor 旧组名称")
    os.environ.pop("SSLKEYLOGFILE", None)
    api = Client()
    try:
        plan = load(args.archive) if args.archive else {}
        for name, codes in plan.items():
            print(name, len(codes), "条", flush=True)
        key = api.key()
        if args.command == "preflight":
            print("登录公钥已验证格式，未登录，未写入")
            return 0
        account = os.environ.pop("THS_USERNAME", "")
        password = os.environ.pop("THS_PASSWORD", "")
        check(account and password, "缺少本机同花顺账号配置")
        api.login(key, account, password)
        del password, account
        if args.command == "list":
            _, groups = api.groups()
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
            print("默认自选", len(api.stocks()), "条")
            for name, (_, items) in groups.items():
                print(repr(name), len(items))
            return int(not groups)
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
