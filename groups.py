# SPDX-License-Identifier: GPL-3.0-or-later
"""同花顺自选分组的查询、对比、导入、追加、移除、删除和快照，协议参考 sunnysab/ths-favorite f81b294。"""

import argparse
import base64
import contextlib
import json
import math
import os
import re
import sys
import time
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException


CHINA = timezone(timedelta(hours=8))


class Stop(Exception):
    pass


def check(ok, reason="响应不完整，已停止"):
    if not ok:
        raise Stop(reason)


# 沪市主板和科创板、深市主板和创业板、沪市 ETF、深市 ETF、北交所
MARKETS = (
    ("17", r"60[0135]\d{3}|68[89]\d{3}"),
    ("33", r"00[0-3]\d{3}|30[0-2]\d{3}"),
    ("20", r"5[123568]\d{4}"),
    ("36", r"15[89]\d{3}"),
    ("151", r"920\d{3}"),
)


def market(code):
    """按代码推断市场编号。沪市风险警示股实际为 22，写入前由 resolve 查询确认。"""
    for market_id, pattern in MARKETS:
        if re.fullmatch(pattern, code, re.ASCII):
            return market_id
    raise Stop("只接受沪深北股票和场内 ETF 的六位代码，或股票名称")


def same(key):
    """沪市股票戴帽或摘帽时，市场编号在 17 和 22 之间变化，对比时视为同一只。"""
    return (key[0], "17") if key[1] == "22" else tuple(key)


def missing(keys, known):
    """返回 keys 中不在 known 里的股票，保持原顺序。"""
    known = set(map(same, known))
    return [key for key in keys if same(key) not in known]


GROUP_NAME = r"[\w-]{1,16}"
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


def parse_codes(raw, *, anything=False):
    """每行一个六位代码或股票名称，允许全角字符和首尾空格。anything 表示不限制品种，用于从分组中移除。"""
    rows = [unicodedata.normalize("NFKC", row).strip() for row in raw.decode("utf-8-sig").splitlines()]
    check(rows, "清单为空")
    for row in () if anything else filter(None, rows):
        if re.match(r"[0-9]{6}", row) or row.isdecimal() or not re.fullmatch(r"[*\w][\w *·&-]{1,19}", row) or "或" in row:
            market(row)
    check(all(rows), "清单中有空行")
    check(len(set(rows)) == len(rows), "有重复代码")
    return rows


def plain(name):
    """统一全角字符、空格和大小写，便于比较股票名称。"""
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", name)).upper()


def called(row, name):
    """清单中的名称与股票名称是否相同，忽略 -U、-W、-WD 等后缀。"""
    return plain(row) in (plain(name), re.sub(r"-[A-Z]+$", "", plain(name)))


def lookup(names):
    """按股票名称查代码，名称须完全一致。返回以名称为键的股票。"""
    result, problems = {}, []
    for start in range(0, len(names), 20):
        part = names[start : start + 20]
        found, _ = screen("股票简称是" + "或".join(map(plain, part)))
        quotes, complete = fetch_quotes(found)
        check(complete, "行情接口暂时不可用，无法核对名称，请过几分钟再试，或改用代码")
        for name in part:
            hits = [key for key, row in quotes.items() if importable(*key) and called(name, row[0])]
            if len(hits) == 1:
                result[name] = hits[0]
                print(name, "=", hits[0][0], flush=True)
                continue
            near = {key: quotes[key] for key in hits}
            if not hits and len(problems) < 5:
                with contextlib.suppress(Stop):  # 只用于提示，查不到不影响结论
                    near = fetch_quotes(screen("股票简称包含" + plain(name))[0][:5])[0]
            near = "、".join(f"{key[0]} {row[0]}" for key, row in sorted(near.items()))
            problems.append(f"{name}（{'相近：' + near if near else '没有相近的股票'}）")
    check(not problems, "无法确定名称对应的股票：" + "；".join(problems) + "。请改用代码，ETF 只能用代码")
    return result


def resolve(plan):
    """把清单中的代码和名称换成代码与市场编号，编号以接口返回为准，查不到就停止。"""
    if all(isinstance(row, tuple) for part in plan.values() for row in part):
        return plan  # 来自快照，已带市场编号
    rows = list(dict.fromkeys(row for part in plan.values() for row in part))
    names = [row for row in rows if not re.fullmatch(r"[0-9]{6}", row)]
    keys = lookup(names) if names else {}
    codes = [row for row in rows if row not in keys]
    for title, wanted in (("股票代码是", [code for code in codes if market(code) not in ("20", "36")]),
                          ("基金代码是", [code for code in codes if market(code) in ("20", "36")])):
        for start in range(0, len(wanted), 50):
            part = wanted[start : start + 50]
            try:
                found, _ = screen(title + "、".join(part))
            except Stop:
                raise Stop("查询接口暂时不可用，无法核对清单，请稍后再试") from None
            keys |= {key[0]: key for key in found if key[0] in part and same(key) == (key[0], market(key[0]))}
    lost = [code for code in codes if code not in keys]
    check(not lost, "没有查到：" + "、".join(lost[:20]))
    result = {name: tuple(keys[row] for row in part) for name, part in plan.items()}
    for name, pairs in result.items():
        check(len(set(pairs)) == len(pairs), f"{name!r} 有重复代码")
    return result


@contextlib.contextmanager
def reading():
    """把读取本地清单时的常见错误转成可读提示，此时尚未登录。"""
    try:
        yield
    except FileNotFoundError:
        raise Stop("找不到文件，请检查路径") from None
    except UnicodeDecodeError:
        raise Stop("清单不是 UTF-8 编码，请另存为 UTF-8 后再试") from None
    except zipfile.BadZipFile:
        raise Stop("压缩包无法打开，可能已损坏") from None
    except OSError:
        raise Stop("无法读取文件，请检查路径和权限") from None


def load_lists(path, group=None, *, existing=False):
    """读取压缩包、文本清单或快照中的一个分组。existing 表示分组已在手机上，不限制文本清单对应的组名。"""
    if path.suffix.lower() == ".json":
        found = [saved["members"] for saved in load_snapshot(path)["groups"] if saved["name"] == group]
        check(found and found[0] is not None, f"快照中没有普通分组 {group!r}")
        check(existing or group != "我的自选", "不能新建与默认自选同名的分组")
        check(len(set(map(same, found[0]))) == len(found[0]), f"快照的分组 {group!r} 中有重复代码")
        return {group: found[0]}
    if path.suffix.lower() != ".txt":
        return load(path)
    check(path.stat().st_size < 65536, "清单超过 64 KiB")
    name = group or path.stem
    check(
        existing or (re.fullmatch(GROUP_NAME, name) and name != "我的自选"),
        "分组名称不符合要求",
    )
    return {name: parse_codes(path.read_bytes())}


def load(path):
    check(Path(path).stat().st_size <= MAX_ARCHIVE, "压缩包超过 2 MiB")
    remaining = MAX_TOTAL
    result = {}
    with zipfile.ZipFile(path) as z:
        check(len(z.infolist()) <= MAX_FILES, "分组超过 100 个")
        for entry in z.infolist():
            check(
                entry.file_size <= remaining
                and entry.file_size < 65536
                and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                and entry.orig_filename == entry.filename
                and re.fullmatch(GROUP_NAME + r"\.txt", entry.filename),
                "压缩包中有无效文件",
            )
            name = entry.filename[:-4]
            check(name not in result and name != "我的自选", "分组名称冲突")
            with z.open(entry) as src:
                raw = src.read(min(65536, remaining + 1))
                check(len(raw) == entry.file_size and not src.read(1), "清单大小异常")
            remaining -= len(raw)
            result[name] = parse_codes(raw)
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
        codes, _, markets = (row.get("content") or "").partition(",")
        codes, markets = ([x for x in part.split("|") if x] for part in (codes, markets))
        if is_dynamic(ident):
            codes = markets = ()
        else:
            check(len(codes) == len(markets), "分组成员与市场编号数量不一致")
            check(
                row.get("num") is None or len(codes) == int(row["num"]),
                "分组成员数量与接口声明不一致",
            )
        groups[name] = ident, tuple(zip(codes, markets, strict=True))
    expected = body.get("ids")
    if expected:
        keys = re.split("[,|]", expected) if isinstance(expected, str) else expected
        check(isinstance(keys, list), "分组编号格式异常")
        check({str(k) for k in keys if k} == ids, "分组编号不完整")
    return str(body["version"]), groups


def is_dynamic(ident):
    return ident.startswith("1_")


def members(groups):
    """动态组成员不在分组接口中，记为 None。"""
    return [(name, None if is_dynamic(ident) else items) for name, (ident, items) in groups.items()]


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


def number(value):
    """转成有限数值，停牌、退市或无数据时返回 None。"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


class Limited(Stop):
    """接口限流，不再继续查询。"""


class Unavailable(Stop):
    """接口临时出错，可以稍后重试一次。"""


def quota(http, action, codes, **body):
    """查询同花顺网页行情接口，不携带登录会话。返回以代码和市场编号为键的数据行。"""
    markets = {}
    for code, market_id in codes:
        markets.setdefault(market_id, []).append(code)
    try:
        response = http.post(
            "https://quota-h.10jqka.com.cn/fuyao/common_hq_aggr/quote/v1/" + action,
            json={"code_list": [{"codes": v, "market": m} for m, v in markets.items()],
                  "trade_class": "intraday", **body},
            headers={"User-Agent": "Mozilla/5.0"},
            allow_redirects=False,
            timeout=10,
            stream=True,
        )
        if response.status_code in (403, 429):
            response.close()
            raise Limited("行情接口限流")
        obj = json.loads(bounded(response))
    except (requests.RequestException, ValueError):
        raise Stop("行情接口连接失败") from None
    try:
        check(obj["status_code"] == 0, "行情接口拒绝请求")
        return {(str(row["code"]), str(row["market"])): [dict(zip(row["data_fields"], values, strict=True))
                                                         for values in row["value"]]
                for row in obj["data"]["quote_data"]}
    except (KeyError, TypeError, ValueError):
        raise Stop("行情响应格式异常") from None


def fetch_quotes(pairs, fields=()):
    """分批查询名称、现价和附加字段。返回结果和是否全部查询成功，查不到的股票不在结果中。"""
    wanted = [key for key in dict.fromkeys(map(tuple, pairs))
              if re.fullmatch(r"[0-9A-Za-z.]*[0-9A-Za-z]", key[0]) and key[1].isdigit()]
    # 部分网络出口查询沪深指数会被拒绝，并连累整批，因此单独成批
    parts = [[key for key in wanted if (key[1] in ("16", "32")) == index] for index in (False, True)]
    batches = [part[i : i + 100] for part in parts for i in range(0, len(part), 100)]
    result = {}

    def store(found):
        for key, rows in found.items():
            row = rows[-1] if rows else {}
            name, now = str(row.get("55") or "").strip(), number(row.get("10"))
            if name:
                name = "-" if "\ufffd" in name else name  # 美股中文名在接口返回时已损坏
                result[key] = name, now if now and now > 0 else None, *(number(row.get(f)) for f in fields)

    with requests.Session() as http:
        http.trust_env = False
        for attempt in range(2):  # 失败的批次只重试一轮
            if attempt:
                time.sleep(1)
            failed = []
            for batch in batches:
                try:
                    store(quota(http, "multi_last_snapshot", batch, data_fields=["55", "10", *fields]))
                    # 沪市股票戴帽或摘帽后，分组里可能仍是旧编号，换另一个编号再查
                    twins = {(code, "17" if m == "22" else "22"): (code, m)
                             for code, m in batch if m in ("17", "22") and (code, m) not in result}
                    if twins:
                        other = quota(http, "multi_last_snapshot", twins, data_fields=["55", "10", *fields])
                        store({twins[key]: rows for key, rows in other.items() if key in twins})
                except Limited:
                    return result, False
                except Stop:
                    failed.append(batch)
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


def daily(http, key, day, kind):
    """读取截至某日的日线最高价和最低价，kind 为 actual 不复权或 forward 前复权。"""
    midnight = datetime(day.year, day.month, day.day, tzinfo=CHINA)
    twin = {"17": "22", "22": "17"}.get(key[1])
    for each in (key, (key[0], twin)) if twin else (key,):  # 戴帽或摘帽后，旧编号查不到日线
        rows = quota(http, "single_kline", [each], time_period="day_1", trade_date=-1, adjust_type=kind,
                     begin_time=int((midnight - timedelta(days=40)).timestamp() * 1000),
                     end_time=int((midnight + timedelta(days=1)).timestamp() * 1000) - 1,
                     data_fields=["1", "8", "9"]).get(tuple(each), [])
        if rows:
            break
    try:
        result = {datetime.fromtimestamp(row["1"] / 1000, CHINA).date(): (number(row["8"]), number(row["9"]))
                  for row in rows}
        return {day: (high, low) for day, (high, low) in result.items() if high and low and high >= low > 0}
    except (KeyError, TypeError, ValueError):
        raise Stop("日线响应格式异常") from None


def adjusted_price(http, key, price, day):
    """把加入当日的不复权价格折算为前复权价格，无法确认时返回 None。"""
    unit = 0.001 if key[1] in ("20", "36") else 0.01  # 基金价格有三位小数
    raw = daily(http, key, day, "actual")
    # 交易日开盘前加入时，价格属于前一个交易日
    days = sorted((x for x in raw if x <= day), reverse=True)[: 2 if day in raw else 1]
    days = [x for x in days if raw[x][1] - unit / 2 <= price <= raw[x][0] + unit / 2]
    if not days:
        return None
    forward = daily(http, key, day, "forward")
    values = []
    for found in days:
        if found not in forward:
            return None
        (high, low), (top, bottom) = raw[found], forward[found]
        # 同一天内前复权价与不复权价呈线性关系，按价格在当日区间中的位置换算
        share = min(1, max(0, (price - low) / (high - low))) if high > low else 0
        values.append(bottom + share * (top - bottom))
    # 价格同时落在除权前后两天的区间内时，无法判断属于哪一天
    return values[0] if max(values) - min(values) < unit * 1.1 else None


def adjust(joined, keys):
    """折算加入后发生过除权的股票。返回前复权加入价格和未能折算的股票。"""
    today = datetime.now(CHINA).date()
    result, pending = {}, {}
    for key in dict.fromkeys(keys):
        price, day = joined.get(same(key), (None, None))
        if price and price > 0 and day and key[1] in {"17", "22", "33", "151", "20", "36"}:
            pending[key] = price, day
    days = sorted({day for key, (_, day) in pending.items() if key[1] not in ("20", "36")})
    size = max(1, math.ceil(len(days) / 12))  # 按加入日期分段，最多查询 12 次除权记录
    for start in range(0, len(days), size):
        part = days[start : start + size]
        first = part[0]  # 含加入当日，除权日开盘前加入时价格属于前一个交易日
        try:
            found, conditions = screen(f"{first.year}年{first.month}月{first.day}日至"
                                       f"{today.year}年{today.month}月{today.day}日除权除息")
            check(any("除权除息日" in text for text in conditions))
        except Limited:
            break
        except Stop:
            continue  # 查不到除权记录时，逐只核对
        changed = set(map(same, found))
        for key, (price, day) in list(pending.items()):
            if day in part and key[1] not in ("20", "36") and same(key) not in changed:
                result[key] = price
                del pending[key]
    if pending:
        print(f"正在逐只折算 {len(pending)} 只", file=sys.stderr, flush=True)
    missed = []
    with requests.Session() as http:
        http.trust_env = False
        for done, (key, (price, day)) in enumerate(pending.items()):
            try:
                value = adjusted_price(http, key, price, day)
            except Limited:  # 继续查询只会延长限制
                missed.extend(list(pending)[done:])
                break
            except Stop:
                value = None
            if value is None:
                missed.append(key)
            else:
                result[key] = value
    return result, missed


# 标题、接口字段、倍数、终端格式、表格格式
QUOTES = (
    ("今日涨跌幅", "199112", 0.01, "+.2%", "0.00%"),
    ("成交额（亿元）", "19", 1e-8, ".2f", "0.00"),
    ("换手率", "1968584", 0.01, ".2%", "0.00%"),
    ("市盈率", "2034120", 1, ".2f", "0.00"),
    ("总市值（亿元）", "3541450", 1e-8, ".2f", "0.00"),
    ("流通市值（亿元）", "3475914", 1e-8, ".2f", "0.00"),
)


def padded(text, width):
    """按终端显示宽度补空格，汉字占两格。"""
    return text + " " * (width - sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text))


class Facts:
    """按代码和市场编号汇总名称、行情和加入默认自选的记录。"""

    def __init__(self, api, pairs, *, quotes=False, adjusted=False):
        self.complete = True
        try:
            self.joined = {same(key): row for key, row in api.joined().items()}
        except Stop:
            self.joined, self.complete = {}, False
            print("未获取加入价格和日期", file=sys.stderr)
        self.extra = QUOTES if quotes else ()
        self.quotes, quoted = fetch_quotes(pairs, [field for _, field, *_ in self.extra])
        if not quoted:
            self.complete = False
            print("部分名称和现价未获取，请稍后重试", file=sys.stderr)
        self.adjusted = None
        if adjusted:
            priced = [key for key in pairs if self.quotes.get(key, (None, None))[1]]
            self.adjusted, missed = adjust(self.joined, priced)
            if missed:
                self.complete = False
                print(f"{len(missed)} 只未能折算，涨跌幅仍为未复权", file=sys.stderr)
        self.columns_info = [
            ("加入自选价格", 13, "", "0.00#"), ("加入自选日期", 13, "", "yyyy-mm-dd"), ("现价", 10, "", "0.00#"),
            ("加入以来涨跌幅" if adjusted else "加入以来涨跌幅（未复权）", 15 if adjusted else 25, "+.2%", "0.00%"),
            *((title, 17, text, style) for title, _, _, text, style in self.extra),
        ]

    def get(self, key):
        """返回名称、各列数值和涨跌幅是否已折算。"""
        name, now, *extra = self.quotes.get(key, (None, None, *(None for _ in self.extra)))
        price, day = self.joined.get(same(key), (None, None))
        done = self.adjusted is not None and key in self.adjusted
        base = self.adjusted[key] if done else price
        gain = round(now / base - 1, 6) if now and base and base > 0 else None
        values = [None if value is None else round(value * scale, 6)
                  for value, (_, _, scale, *_) in zip(extra, self.extra, strict=True)]
        return name, [price, day, now, gain, *values], done

    def header(self):
        titles = "".join(padded(title, width) + " " for title, width, *_ in self.columns_info)
        return f"{padded('代码', 8)} {padded('市场', 4)} {titles}名称"

    def line(self, key):
        name, values, done = self.get(key)
        cells = []
        for number, (value, (_, width, style, _)) in enumerate(zip(values, self.columns_info, strict=True)):
            text = "-" if value is None else format(value, style) if style else str(value)
            if number == 3 and value is not None and self.adjusted is not None and not done:
                text += "*"
            cells.append(f"{text:<{width}}")
        return f"{key[0]:<8} {key[1]:<4} {' '.join(cells)} {name or '-'}"

    def columns(self, keys):
        rows = {key: self.get(key) for key in keys}
        result = [("股票名称", None, {key: row[0] for key, row in rows.items()})]
        for number, (title, _, _, style) in enumerate(self.columns_info):
            result.append((title, style, {key: row[1][number] for key, row in rows.items()}))
            if number == 3 and self.adjusted is not None:
                result.append(("涨跌幅口径", None, {
                    key: None if row[1][3] is None else "前复权" if row[2] else "未复权"
                    for key, row in rows.items()}))
        return result


def dynamic_members(conditions):
    """按分组自带的选股条件查询动态组。返回各组成员和说明，未取得时成员为 None。"""
    result, notes = dict.fromkeys(conditions), {}
    limited, again = None, []

    def query(name):
        nonlocal limited
        question = conditions[name]
        try:
            check(question, "没有返回选股条件")
            if limited:
                raise limited
            found, _ = screen(question)
            check(len(found) < 1000, f"命中 {len(found)} 只，超过 1000 只的上限")
            result[name], notes[name] = tuple(found), f"动态组，条件：{question}"
            return False
        except Stop as exc:
            limited = exc if isinstance(exc, Limited) else limited
            notes[name] = f"动态组，未获取成员：{exc}"
            return isinstance(exc, Unavailable)

    for name in conditions:
        if query(name):
            again.append(name)
    if again:
        time.sleep(1)
    for name in again:  # 临时出错的只重试一轮
        query(name)
    return result, notes


def show(result, facts, notes):
    print(" ", facts.header())
    for name, items in result:
        print(repr(name), *(() if items is None else (len(items),)), *((notes[name],) if name in notes else ()))
        if items is None:
            continue
        for key in items:
            print(" ", facts.line(key))


def diff(api, plan):
    """只读对比清单和手机分组。返回是否全部对比完成。"""
    groups = dict(members(api.groups()[1]))
    if "我的自选" in plan:
        groups["我的自选"] = api.stock_list()
    facts = Facts(api, [key for name in plan if groups.get(name, ()) is not None
                        for key in (*plan[name], *groups.get(name, ()))])
    complete = facts.complete
    print("   ", facts.header())
    for name, new in plan.items():
        old = groups.get(name, [])
        if old is None:
            print(repr(name), "动态组，无法对比")
            complete = False
            continue
        added, removed = missing(new, old), missing(old, new)
        kept = [key for key in old if key not in removed]
        if name in groups:
            print(repr(name), f"清单 {len(new)} 只，分组 {len(old)} 只，"
                  f"新增 {len(added)}，保留 {len(kept)}，移出 {len(removed)}")
        else:
            print(repr(name), f"手机上没有此分组，清单 {len(new)} 只")
        for sign, keys in ("+", added), ("=", kept), ("-", removed):
            for key in keys:
                print(f"  {sign}", facts.line(key))
    return complete


@contextlib.contextmanager
def progress(name, done):
    """写入中断时说明停在哪个分组，不隐藏已完成的部分。"""
    try:
        yield
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 网络异常可能包含会话信息
        reason = str(exc) if isinstance(exc, Stop) else "请求中断，服务端可能已写入"
        finished = "、".join(map(repr, done)) or "无"
        raise Stop(f"停在分组 {name!r}，{reason}。已完成：{finished}。请先用 list 或 diff 核对") from None


def fill(api, name, pairs, version, state):
    """分批追加并逐批回读。新成员排在前面，因此从清单末尾开始。"""
    others = {k: v for k, v in state.items() if k != name}
    ident, expected = state[name]
    for start in reversed(range(0, len(pairs), 100)):
        part = tuple(pairs[start : start + 100])
        expected = part + tuple(expected)
        api.append(ident, part, version)
        version, state = api.groups()
        check(
            state.get(name, (None,))[0] == ident
            and Counter(map(same, state[name][1])) == Counter(map(same, expected)),
            "追加未通过回读核验，不自动重试",
        )
        check({k: v for k, v in state.items() if k != name} == others, "其他分组发生变化，已停止")
    return version, state


def matches(state, plan):
    return all(n in state and Counter(map(same, state[n][1])) == Counter(map(same, pairs))
               for n, pairs in plan.items())


def sync(api, plan, anchor, apply):
    version, state = api.groups()
    check(
        anchor in state and anchor not in plan,
        "未读到指定旧组或目标与旧组重名，禁止写入",
    )
    initial = api.stocks()
    check(initial, "未确认原自选清单")
    for name, pairs in plan.items():
        if name in state:
            check(
                not is_dynamic(state[name][0]) and matches(state, {name: pairs}),
                "存在同名但内容不同的分组，未覆盖",
            )
    if not apply:
        return state
    done = []
    for name, pairs in plan.items():
        if name in state:
            continue
        with progress(name, done):
            before = state
            api.create(name, version)
            version, state = api.groups()
            check(
                name in state and not state[name][1] and not is_dynamic(state[name][0]),
                "新组回读异常，已停止",
            )
            check(
                {k: v for k, v in state.items() if k != name} == before,
                "旧组发生变化，已停止",
            )
            version, state = fill(api, name, pairs, version, state)
            check(initial <= api.stocks(), "默认自选与原清单不符，已停止")
        done.append(name)
        print(name, len(state[name][1]), "条已核对", flush=True)
    check(matches(state, plan))
    return state


def append(api, plan, apply):
    """只向已有普通组追加缺少的股票，不新建、不移除。"""
    version, state = api.groups()
    todo = {}
    for name, pairs in plan.items():
        check(name in state, f"手机上没有分组 {name!r}，请用 import 新建")
        _, old = ordinary(state, name)
        todo[name] = missing(pairs, old)
        print(repr(name), f"现有 {len(old)} 只，将追加 {len(todo[name])} 只：" +
              " ".join(code for code, _ in todo[name]), flush=True)
    if not apply:
        print("预检通过，未写入")
        return
    initial, done = api.stocks(), []
    for name, pairs in todo.items():
        if pairs:
            with progress(name, done):
                version, state = fill(api, name, pairs, version, state)
                check(initial <= api.stocks(), "默认自选与原清单不符，已停止")
        done.append(name)
        print(repr(name), len(state[name][1]), "只，已核对", flush=True)


def ordinary(state, name):
    """返回可以改动的普通分组。"""
    check(name != "我的自选", "不能改动默认自选")
    check(name in state, f"手机上没有分组 {name!r}")
    check(not is_dynamic(state[name][0]), f"{name!r} 是动态组，不能改动")
    return state[name]


def preview(keys):
    quotes, complete = fetch_quotes(keys)
    for key in keys:
        print(f"  - {key[0]:<8} {key[1]:<4} {quotes.get(key, ('-',))[0]}")
    if not complete:
        print("部分名称未获取，请核对代码", file=sys.stderr)


def back_up(api, state, path, count, expect):
    """数量与预览一致时，先保存快照再允许删除。返回默认自选。"""
    check(count == expect, f"数量与预览不符，现为 {count}，未写入。请重新预览")
    data = save(api, path, state)
    print("已备份", flush=True)
    return set(data["stocks"])


def pick(items, rows):
    """按代码或名称在分组成员中找股票。返回找到的成员和不在分组中的行。"""
    names, found, absent = None, [], []
    for row in rows:
        hits = [key for key in items if key[0].upper() == row.upper()]
        if not hits and not re.fullmatch(r"[0-9]{6}", row):
            if names is None:
                quotes, complete = fetch_quotes(items)
                check(complete, "行情接口暂时不可用，无法核对名称，请过几分钟再试，或改用代码")
                names = {key: value[0] for key, value in quotes.items() if value[0] != "-"}
            hits = [key for key, name in names.items() if called(row, name)]
            check(hits or len(names) == len(set(items)), f"部分成员查不到名称，无法确认 {row}，请改用代码")
        check(len(hits) < 2, f"{row} 对应多只成员，已停止")
        (found if hits else absent).append(hits[0] if hits else row)
    check(len(set(found)) == len(found), "有重复代码")
    return found, absent


def remove(api, name, rows, apply, backup, expect):
    """从普通分组移除清单中的股票，逐只写入并回读。"""
    version, state = api.groups()
    ident, items = ordinary(state, name)
    found, absent = pick(items, rows)
    if absent:
        print("不在分组中，跳过：" + "、".join(absent))
    if not found:
        check(not apply or expect == 0, "数量与预览不符，现为 0，未写入。请重新预览")
        print("没有需要移除的股票，未写入")
        return
    print(repr(name), f"现有 {len(items)} 只，将移除 {len(found)} 只，剩余 {len(items) - len(found)} 只")
    preview(found)
    if not apply:
        print(f"预检通过，未写入。确认后加 --apply --backup 新文件.json --expect {len(found)}")
        return
    initial = back_up(api, state, backup, len(found), expect)
    others, left, done = {k: v for k, v in state.items() if k != name}, list(items), []
    with progress(name, done):
        for key in found:
            api.remove(ident, key, version)
            left.remove(key)
            version, state = api.groups()
            check(state.get(name, (None,))[0] == ident and Counter(state[name][1]) == Counter(left),
                  "移除未通过回读核验，不自动重试")
            check({k: v for k, v in state.items() if k != name} == others, "其他分组发生变化，已停止")
            done.append(key[0])
            if len(done) in (1, len(found)):  # 移除第一只后先核对，避免整批移完才发现默认自选被改动
                check(initial <= api.stocks(), "默认自选与原清单不符，已停止")
    print(repr(name), f"已移除 {len(done)} 只，剩余 {len(left)} 只，已核对")


def delete(api, name, apply, backup, expect):
    """删除一个普通分组。"""
    version, state = api.groups()
    ident, items = ordinary(state, name)
    print(f"将删除分组 {name!r}，内有 {len(items)} 只")
    preview(items)
    if not apply:
        print(f"预检通过，未写入。确认后加 --apply --backup 新文件.json --expect {len(items)}")
        return
    initial = back_up(api, state, backup, len(items), expect)
    others = {k: v for k, v in state.items() if k != name}
    with progress(name, []):
        api.delete(ident, version)
        _, state = api.groups()
        check(name not in state and ident not in {i for i, _ in state.values()}, "分组仍然存在，不自动重试")
        check(state == others, "其他分组发生变化，已停止")
        check(initial <= api.stocks(), "默认自选与原清单不符，已停止")
    print(repr(name), "已删除，其他分组和默认自选已核对")


def screen(question):
    """用同花顺动态板块接口按自然语言选股，不携带登录会话。返回股票和条件理解结果。"""
    with requests.Session() as http:
        http.trust_env = False
        try:
            response = http.get(
                "https://apigate.10jqka.com.cn/d/platform/dynamicplate/stocks/self/v2/select",
                params={"query": question, "num": "10000"},
                headers=DATA_HEADERS,
                allow_redirects=False,
                timeout=20,
                stream=True,
            )
            if response.status_code != 200:
                response.close()
                if response.status_code in (403, 429):
                    raise Limited("选股接口限流，请过一段时间再试")
                raise Unavailable("选股接口暂时不可用，请稍后再试")
            obj = json.loads(bounded(response))
        except (requests.RequestException, ValueError):
            raise Unavailable("选股接口连接失败") from None
    try:
        check(obj["status_code"] == 0, "接口无法理解该条件，请换一种说法")
        found = [(str(row["code"]), str(row["market"])) for row in obj["data"]["codes"]]
        check(len(found) < 10000, "命中达到 10000 只的上限，结果可能不完整，请增加条件")
        return list(dict.fromkeys(found)), [str(x) for x in obj["data"].get("chunks_info") or []]
    except (KeyError, TypeError):
        raise Stop("选股结果格式异常") from None


def screen_main(argv):
    parser = Parser(prog="ths screen", description="按自然语言条件选股，指定分组时需要登录", allow_abbrev=False)
    parser.add_argument("question", help="条件，例如：市盈率小于15 近5日涨幅大于5%% 非ST")
    parser.add_argument("--group", help="只看这个手机分组中的股票，默认自选填「我的自选」")
    parser.add_argument("--limit", type=int, default=50, help="最多显示多少只，默认 50")
    parser.add_argument("--save", type=Path, help="把支持导入的股票保存为新的 .txt 清单")
    args = parser.parse_args(argv)
    if not args.question.strip() or args.limit < 1:
        parser.stop("条件为空或数量无效")
    if args.save and not new_file(args.save, ".txt"):
        parser.stop("请指定已有目录中不存在的 .txt 文件")
    account, password = credentials()
    api = Client()
    try:
        found, conditions = screen(args.question)
        print("条件理解：")
        for text in conditions:
            print(" ", text)
        if args.group:
            sign_in(api, account, password)
            found = inside(api, args.group, found)
            print(f"显示前 {min(len(found), args.limit)} 只")
        else:
            print(f"命中 {len(found)} 只，显示前 {min(len(found), args.limit)} 只")
        shown = found[: args.limit]
        quotes, quoted = fetch_quotes(shown)
        for key in shown:
            name, now = quotes.get(key, (None, None))
            print(f"  {key[0]:<8} {key[1]:<4} {'-' if now is None else now!s:<10} {name or '-'}")
        if not quoted:
            print("部分名称和现价未获取，请稍后重试", file=sys.stderr)
        if args.save:
            codes = [code for code, market_id in found if importable(code, market_id)]
            check(codes, "没有可保存的股票")
            write_new(args.save, "\n".join(codes) + "\n")
            print(f"已保存 {len(codes)} 只，略过 {len(found) - len(codes)} 只不支持导入的品种")
        return int(not quoted)
    except Stop as exc:
        print(str(exc), file=sys.stderr)
    except (KeyboardInterrupt, Exception):  # noqa: BLE001 认证异常可能包含会话信息
        print("已停止，选股或保存未完成", file=sys.stderr)
    finally:
        api.http.close()
    return 2


def inside(api, name, found):
    """只保留分组中的股票，顺序与分组一致。"""
    if name == "我的自选":
        items = api.stock_list()
    else:
        groups = dict(members(api.groups()[1]))
        check(name in groups, f"手机上没有分组 {name!r}")
        items = groups[name]
        check(items is not None, f"{name!r} 是动态组，未查询成员")
    hits = set(map(same, found))
    result = [key for key in items if same(key) in hits]
    print(repr(name), f"共 {len(items)} 只，命中 {len(result)} 只")
    return result


def importable(code, market_id):
    try:
        return (code, market(code)) == same((code, market_id))
    except Stop:
        return False


def new_file(path, suffix):
    return path.suffix.lower() == suffix and not path.exists() and path.parent.is_dir()


def write_new(path, text):
    """只写新文件，仅本人可读写。"""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)


SNAPSHOT = {"format": "ths-favorite-snapshot", "version": 1}


def capture(api, groups=None):
    """读取默认自选和全部分组，动态组不含成员。"""
    groups = api.groups()[1] if groups is None else groups
    return {
        **SNAPSHOT,
        "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "stocks": api.stock_list(),
        "groups": [{"id": ident, "name": name, "members": None if is_dynamic(ident) else items}
                   for name, (ident, items) in groups.items()],
    }


def save(api, path, groups=None):
    """保存快照并读回核对，返回快照内容。"""
    data = capture(api, groups)
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    write_new(path, text)
    check(json.loads(json.dumps(load_snapshot(path))) == json.loads(text), "快照或备份回读不一致，已停止")
    return data


def load_snapshot(path):
    def pairs(rows):
        check(isinstance(rows, list))
        for row in rows:
            check(isinstance(row, list) and len(row) == 2 and all(isinstance(x, str) for x in row)
                  and re.fullmatch(r"[^|,\s]+", row[0]) and re.fullmatch(r"[0-9]+", row[1]))
        return [tuple(row) for row in rows]

    try:
        check(path.stat().st_size <= 4_000_000)
        data = json.loads(path.read_text("utf-8"))
        check({key: data[key] for key in SNAPSHOT} == SNAPSHOT)
        datetime.fromisoformat(data["saved_at"])
        data["stocks"] = pairs(data["stocks"])
        check(isinstance(data["groups"], list))
        for group in data["groups"]:
            check(group["id"] and group["name"] and all(isinstance(group[k], str) for k in ("id", "name")))
            check(is_dynamic(group["id"]) == (group["members"] is None))
            group["members"] = None if group["members"] is None else pairs(group["members"])
        for key in ("id", "name"):
            check(len({group[key] for group in data["groups"]}) == len(data["groups"]))
        return data
    except (Stop, OSError, ValueError, KeyError, TypeError):
        raise Stop("快照或备份文件无效或已损坏") from None


def changes(old, new):
    """比较两份快照的默认自选和分组。分组按编号对应，改名不算新建。返回名称是否全部取得。"""
    print("旧", old["saved_at"], "新", new["saved_at"])
    before, after = ({group["id"]: group for group in data["groups"]} for data in (old, new))
    parts = [("默认自选", old["stocks"], new["stocks"])]
    notes = []
    for ident, group in after.items():
        past = before.get(ident)
        if past is None:
            count = "动态组" if group["members"] is None else f"共 {len(group['members'])} 只"
            notes.append(f"{group['name']!r} 新分组，{count}")
            past = {"name": group["name"], "members": []}
        elif past["name"] != group["name"]:
            notes.append(f"{past['name']!r} 改名为 {group['name']!r}")
        if group["members"] is not None and past["members"] is not None:
            parts.append((repr(group["name"]), past["members"], group["members"]))
    for ident, group in before.items():
        if ident not in after:
            count = "动态组" if group["members"] is None else f"原有 {len(group['members'])} 只"
            notes.append(f"{group['name']!r} 已删除，{count}")
            parts.append((repr(group["name"]), group["members"] or [], []))
    parts = [(name, missing(right, left), missing(left, right)) for name, left, right in parts]
    parts = [part for part in parts if part[1] or part[2]]
    for note in notes:
        print(note)
    if not notes and not parts:
        print("没有变化")
    quotes, complete = fetch_quotes([key for _, added, removed in parts for key in (*added, *removed)])
    for name, added, removed in parts:
        print(name, f"新增 {len(added)}，移出 {len(removed)}")
        for sign, keys in ("+", added), ("-", removed):
            for key in keys:
                print(f"  {sign} {key[0]:<8} {key[1]:<4} {quotes.get(key, ('-',))[0]}")
    if not complete:
        print("部分名称未获取，请稍后重试", file=sys.stderr)
    return complete


def credentials():
    """取出账号并立即从环境变量中清除。"""
    os.environ.pop("SSLKEYLOGFILE", None)
    return os.environ.pop("THS_USERNAME", ""), os.environ.pop("THS_PASSWORD", "")


def sign_in(api, account, password):
    check(account and password, "缺少本机同花顺账号配置")
    api.login(api.key(), account, password)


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
            "append": (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/content/v1/batch_modify",
            ),
            "remove": (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/content/v1/delete",
            ),
            "delete": (
                "POST",
                "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/delete",
            ),
        }
        check(action in routes, "拒绝未授权操作")
        method, url = routes[action]
        kwargs = {"params" if method == "GET" else "json" if action == "append" else "data": data}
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
        if action in ("new", "append", "remove", "delete"):
            check(obj.get("status_code") == 0, "服务端未确认写入，请先回读")
        return obj

    def groups(self):
        return self.group_list()[0]

    def group_list(self):
        """返回分组，以及各动态组的选股条件。"""
        from ths import condition

        obj = self.request("groups", {"from": "sjcg_gphone", "types": "0,1"})
        groups = decode(obj)
        return groups, {row["name"]: condition(row) for row in obj["data"]["group_list"] if is_dynamic(str(row["id"]))}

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

    def append(self, ident, pairs, version):
        codes, markets = ("|".join(part) + "|" for part in zip(*pairs, strict=True))
        self.request(
            "append",
            {
                "from": "sjcg_gphone",
                "version": version,
                "info_list": [
                    {
                        "id": ident,
                        "add_num": len(pairs),
                        "add_content": f"{codes},{markets}",
                        "delete_content": "",
                    }
                ],
            },
        )

    def remove(self, ident, key, version):
        self.request(
            "remove",
            {"id": ident, "content": ",".join(key), "num": "1", "version": version, "from": "sjcg_gphone"},
        )

    def delete(self, ident, version):
        self.request("delete", {"ids": ident, "version": version, "from": "sjcg_gphone"})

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
        self.stop("参数无效，请使用 --help 查看说明。")  # 自带报错会回显输入内容，不显示

    def stop(self, message):
        self.exit(2, message + "\n")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["screen"]:
        return screen_main(argv[1:])
    parser = Parser(description=__doc__, allow_abbrev=False,
                    epilog="另有 ths screen 条件，按自然语言选股，详见 ths screen --help")
    parser.add_argument("module", choices=["groups"])
    parser.add_argument("command", choices=["preflight", "list", "diff", "append", "import", "verify",
                                            "snapshot", "changes", "remove", "delete"])
    parser.add_argument("archive", nargs="?", type=Path)
    parser.add_argument("--anchor", help="已有的手机分组，导入时必填")
    parser.add_argument("--apply", action="store_true", help="实际写入或删除，默认只预检")
    parser.add_argument("--backup", type=Path, help="remove 和 delete 写入前保存快照的新文件")
    parser.add_argument("--expect", type=int, help="remove 和 delete 预览中显示的数量，不一致时停止")
    parser.add_argument(
        "--details", action="store_true", help="list 显示成员、名称、现价和加入自选的记录"
    )
    parser.add_argument("--xlsx", type=Path, help="list 导出到新的 Excel 文件")
    parser.add_argument("--quotes", action="store_true", help="明细和导出增加今日涨跌幅、成交额、市值等")
    parser.add_argument("--adjust", action="store_true", help="明细和导出按前复权计算涨跌幅，查询较慢")
    parser.add_argument("--to", type=Path, help="changes 与另一份快照比较，默认与当前账号比较")
    parser.add_argument("--anonymous", action="store_true", help="导出时忽略自定义作者")
    parser.add_argument("--group", help="分组名。文本清单默认用文件名，快照和删除时必填")
    args = parser.parse_args(argv)
    full = args.details or args.xlsx
    if (full or args.anonymous) and (args.command != "list" or args.anchor):
        parser.stop("明细和导出仅用于不带 --anchor 的 list")
    if (args.quotes or args.adjust) and not full:
        parser.stop("--quotes 和 --adjust 需要与 --details 或 --xlsx 合用")
    if args.command in ("snapshot", "changes") and (not args.archive or args.anchor or args.group):
        parser.stop("请指定快照文件")
    if args.command == "snapshot" and not new_file(args.archive, ".json"):
        parser.stop("请指定已有目录中不存在的 .json 文件")
    if args.to and args.command != "changes":
        parser.stop("--to 仅用于 changes")
    if args.xlsx and not new_file(args.xlsx, ".xlsx"):
        parser.stop("请指定已有目录中不存在的 .xlsx 文件")
    existing = args.command in ("diff", "append")
    if existing and (not args.archive or args.anchor):
        parser.stop("diff 和 append 需要清单文件，不使用 --anchor")
    removing = args.command in ("remove", "delete")
    suffix = args.archive.suffix.lower() if args.archive else ""
    if removing and (not args.group or args.anchor or suffix != (".txt" if args.command == "remove" else "")):
        parser.stop("remove 需要 .txt 清单和 --group，delete 只需要 --group")
    if args.command == "delete" and args.archive:
        parser.stop("delete 不使用清单文件")
    if (args.backup or args.expect is not None) and not (removing and args.apply):
        parser.stop("--backup 和 --expect 仅用于 remove 和 delete 的 --apply")
    if removing and args.apply and (args.expect is None or not args.backup or not new_file(args.backup, ".json")):
        parser.stop("删除前请用 --backup 指定新的 .json 文件，并用 --expect 填写预览中的数量")
    if args.group and not removing and (args.command == "list" or suffix not in (".txt", ".json")):
        parser.stop("--group 仅用于文本清单、快照和删除")
    if suffix == ".json" and args.command not in ("snapshot", "changes") and not args.group:
        parser.stop("使用快照时请用 --group 指定分组")
    if args.apply and args.command not in ("import", "append", "remove", "delete"):
        parser.stop("该命令不支持 --apply")
    if args.command in ("import", "verify") and not (args.archive and args.anchor):
        parser.stop("请指定分组压缩包及 --anchor 旧组名称")
    if args.command == "list" and args.archive:
        parser.stop("list 不使用清单文件")
    if args.command == "preflight" and (not args.archive or args.anchor):
        parser.stop("preflight 需要清单文件，不使用 --anchor")
    account, password = credentials()
    api = Client()
    try:
        if args.command == "changes":
            old = load_snapshot(args.archive)
            if args.to:
                return int(not changes(old, load_snapshot(args.to)))
            sign_in(api, account, password)
            return int(not changes(old, capture(api)))
        if args.command == "snapshot":
            sign_in(api, account, password)
            data = save(api, args.archive)
            print(f"已保存默认自选 {len(data['stocks'])} 只、分组 {len(data['groups'])} 个")
            return 0
        if removing:
            rows = []
            if args.command == "remove":
                with reading():
                    check(args.archive.stat().st_size < 65536, "清单超过 64 KiB")
                    rows = parse_codes(args.archive.read_bytes(), anything=True)
            sign_in(api, account, password)
            if args.command == "remove":
                remove(api, args.group, rows, args.apply, args.backup, args.expect)
            else:
                delete(api, args.group, args.apply, args.backup, args.expect)
            return 0
        with reading():
            plan = load_lists(args.archive, args.group, existing=existing) if args.archive else {}
        if not existing:
            for name, codes in plan.items():
                print(name, len(codes), "条", flush=True)
        plan = resolve(plan)
        if not existing:
            repeated = Counter(same(key) for keys in plan.values() for key in keys)
            shared = sum(count > 1 for count in repeated.values())
            if shared:
                print(f"提示：{shared} 只股票同时出现在多个分组", flush=True)
        if args.command == "preflight":
            api.key()
            print("登录公钥已验证格式，未登录，未写入")
            return 0
        sign_in(api, account, password)
        del password, account
        if args.command == "diff":
            return int(not diff(api, plan))
        if args.command == "append":
            append(api, plan, args.apply)
            return 0
        if args.command == "list":
            (_, groups), conditions = api.group_list()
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
                    print(repr(name), "动态组，未查询成员" if is_dynamic(ident) else len(items))
                return int(not groups)
            found, notes = dynamic_members(conditions)
            result = [("我的自选", stocks), *((name, found.get(name, items)) for name, items in members(groups))]
            keys = [key for _, items in result for key in items or []]
            facts = Facts(api, keys, quotes=args.quotes, adjusted=args.adjust)
            if args.details:
                show(result, facts, notes)
            else:
                for name, items in found.items():
                    if items is None:
                        print(repr(name), notes[name], file=sys.stderr)
            if args.xlsx:
                from ths import export

                export(args.xlsx, result, anonymous=args.anonymous, columns=facts.columns(keys))
                print("已导出 Excel")
            complete = groups and all(items is not None for _, items in result)
            return int(not (complete and facts.complete))
        state = sync(api, plan, args.anchor, args.apply)
        if args.command == "verify" or args.apply:
            check(matches(state, plan), "尚有分组未完成")
            print("全部目标组成员核对通过")
            return 0
        print("预检通过，未写入")
        return 0
    except Stop as exc:
        print(str(exc), file=sys.stderr)
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
    except Exception:  # noqa: BLE001 认证异常可能包含会话信息
        print("已停止，请先只读核对。原始错误已隐藏。", file=sys.stderr)
    finally:
        api.http.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
