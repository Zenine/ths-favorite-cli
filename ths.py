# SPDX-License-Identifier: GPL-3.0-or-later
"""同花顺自选股只读查询。"""
import argparse
import contextlib
import hashlib
import html
import json
import os
import re
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

HOME = "https://www.10jqka.com.cn/"
ROUTES = {
    "我的自选": "https://t.10jqka.com.cn/newcircle/group/getSelfStockWithMarket/",
    "分组": "https://ugc.10jqka.com.cn/optdata/selfgroup/open/api/group/v1/query",
    "动态分组": "https://apigate.10jqka.com.cn/d/platform/dynamicplate/stocks/self/v2/select",
}


class QueryError(Exception):
    pass


def parse_form(origin, expected, raw):
    if origin != expected:
        raise ValueError
    form = parse_qs(raw.decode("ascii"), strict_parsing=True, max_num_fields=1)
    data = json.loads(form.get("data", [""])[0])
    if not isinstance(data, dict):
        raise ValueError  # noqa: TRY004 表单内容不符合约定
    return data


def receive_json(key, url):
    """仅接收当前步骤的公开查询页面正文，不访问浏览器配置。"""
    received = []
    key = html.escape(key)
    page = f"""<!doctype html><meta charset="utf-8"><title>只读查询 · {key}</title>
    <main><h1>{key}</h1><p><a href="{html.escape(url or "")}" target="_blank"
    rel="noopener noreferrer">打开同花顺查询页</a></p>
    <p>在已登录的浏览器中复制查询页正文，粘贴到下方。不要输入密码、验证码或登录凭证。</p>
    <form action="/" method="post" autocomplete="off">
    <label>查询结果<br><textarea name="data" cols="72" rows="12" required
    spellcheck="false"></textarea></label><p><button>交给本机只读工具</button></p></form></main>"""

    path = "/"
    if url is None:
        path = "/ths-readonly"
        secret = secrets.token_bytes(16)
        page = """<!doctype html><meta charset="utf-8"><title>同花顺 · 本机只读接收</title>
        <h1>同花顺自选与分组</h1>
        <p>确认地址与终端一致。配对码只输入扩展弹窗，不要在网页填写。</p>
        <p>若扩展提示失败，请检查官网登录状态或重新运行命令。</p>"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, message):
            body = message.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            return self.path == path and self.headers.get("Host") == host

        def do_GET(self):
            if self.allowed():
                self.reply(200, page)
            else:
                self.reply(404, "")

        def do_POST(self):
            try:
                if not self.allowed() or self.headers.get("Origin") != origin:
                    raise ValueError
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4000000:
                    raise ValueError
                raw = self.rfile.read(length)
                if url is None:
                    if len(raw) < 28:
                        raise ValueError
                    plain = AESGCM(secret).decrypt(raw[:12], raw[12:], endpoint)
                    data = json.loads(plain)
                    if not isinstance(data, dict):
                        raise ValueError
                else:
                    data = parse_form(self.headers["Origin"], origin, raw)
                received.append(data)
            except (InvalidTag, ValueError, RecursionError):
                self.reply(400, "来源或格式无效，请返回重试。")
                return
            self.reply(200, "本机已收到，请回终端查看下一步。")

    class Receiver(HTTPServer):
        def get_request(self):
            sock, addr = super().get_request()
            sock.settimeout(5)
            return sock, addr

        def handle_error(self, request, client_address):
            pass

    with Receiver(("127.0.0.1", 0), Handler) as server:
        host = f"127.0.0.1:{server.server_port}"
        origin = "http://" + host
        message = f"{key} · 在 Chrome 打开 {origin}{path} ，五分钟内有效"
        if url is None:
            endpoint = (origin + path).encode("ascii")
            proof = hashlib.sha256(secret + endpoint).hexdigest()
            page = page.replace("<title>", f'<meta name="pairing" content="{proof}"><title>')
            message += f"。仅限扩展弹窗，配对码：{secret.hex()}"
        print(message, flush=True)
        server.timeout = 1
        deadline = time.monotonic() + 300
        while not received:
            if time.monotonic() >= deadline:
                raise QueryError("等待本机输入超时")
            server.handle_request()
    return received[0]


class Snapshot:
    def __init__(self, packet):
        self.packet = packet

    def get_json(self, key, name):
        if key == "动态分组":
            data = self.packet.get("dynamic", {}).get(name)
        else:
            data = self.packet.get({"我的自选": "stocks", "分组": "groups"}[key])
        if not isinstance(data, dict):
            raise QueryError(f"未收到{key}数据")
        return data


def condition(row):
    """动态组的原始选股条件保存在 attrs 的 question 中，扩展只回传该字段。"""
    value, attrs = row.get("question"), row.get("attrs")
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except ValueError:
            attrs = None
    if not (isinstance(value, str) and value.strip()) and isinstance(attrs, dict):
        value = attrs.get("question")
    return value.strip() if isinstance(value, str) else ""


def fetch(http, key, name="", query=""):
    if key not in ROUTES:
        raise ValueError("拒绝未授权接口")
    if isinstance(http, Snapshot):
        return http.get_json(key, name)
    params = {}
    if key == "分组":
        params = {"from": "sjcg_gphone", "types": "0,1"}
    elif key == "动态分组":
        params = {"query": query or name, "num": "1000"}
    if http is None:
        suffix = "?" + urlencode(params) if params else ""
        return receive_json(key, ROUTES[key] + suffix)
    try:
        res = http.get(ROUTES[key], params=params, max_redirects=0, timeout=15000)
        try:
            if res.status != 200:
                raise QueryError(f"{key}查询失败，HTTP {res.status}")
            data = res.json()
            if not isinstance(data, dict):
                raise TypeError
            return data
        finally:
            res.dispose()
    except QueryError:
        raise
    except Exception:  # noqa: BLE001 浏览器异常可能含会话信息
        raise QueryError(f"{key}请求失败或返回非预期数据") from None


def entries(rows, market):
    if not isinstance(rows, list):
        raise TypeError
    values = []
    for item in rows:
        if not item["code"] or item[market] is None:
            raise ValueError
        values.append((str(item["code"]), str(item[market])))
    return values


def read(http):
    stage = "我的自选"
    try:
        stocks = fetch(http, stage)
        if stocks["errorCode"] != 0:
            raise QueryError("自选股接口拒绝请求，请检查网页登录状态")
        output = [(stage, entries(stocks["result"], "marketid"))]
        stage = "分组"
        groups = fetch(http, stage)
        if groups["status_code"] != 0:
            raise QueryError("分组接口拒绝请求，请检查网页登录状态")
        rows = groups["data"]["group_list"]
        if not isinstance(rows, list):
            raise TypeError
        expected = groups["data"].get("ids")
        if expected:
            if isinstance(expected, str):
                expected = re.split(r"[,|]", expected)
            actual = {str(row["id"]) for row in rows}
            if not isinstance(expected, list) or any(
                str(item).strip() and str(item).strip() not in actual for item in expected
            ):
                raise QueryError("分组编号和返回明细不一致，无法确认分组")
        if any(len({str(row[key]) for row in rows}) != len(rows) for key in ("id", "name")):
            raise QueryError("分组名称或编号重复，无法确认分组")
        for row in rows:
            name = row["name"]
            if not isinstance(name, str) or not name:
                raise ValueError
            if str(row["id"]).startswith("1_"):
                query = condition(row)
                if not query:
                    print(f"动态组 {name!r} 没有返回选股条件，按组名查询，成员可能不准", file=sys.stderr)
                try:
                    data = fetch(http, "动态分组", name, query)
                    items = entries(data["data"]["codes"], "market")
                    if data.get("status_code", 0) != 0 or len(items) >= 1000:
                        items = None
                except (QueryError, TypeError, ValueError, KeyError):
                    items = None
            else:
                codes, _, markets = (row.get("content") or "").partition(",")
                codes, markets = ([x for x in part.split("|") if x] for part in (codes, markets))
                items = list(zip(codes, markets, strict=False))
                if len(codes) != len(markets) or row.get("num") is not None and int(row["num"]) != len(items):
                    items = None
            output.append((name, items))
        return output
    except (ValueError, KeyError, TypeError, AttributeError):
        raise QueryError(f"{stage}数据格式异常，无法确认清单") from None


def export(path, result, *, anonymous=False, columns=()):
    """columns 为附加列，每项是标题、数字格式和以代码与市场编号为键的取值。"""
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    book = Workbook()
    author = "" if anonymous else os.getenv("THS_EXPORT_AUTHOR", "").strip()
    book.properties.creator = book.properties.lastModifiedBy = author or "THS Favorite CLI"
    sheet = book.active
    sheet.title = "自选明细"
    sheet.append(["分组", "股票代码", *(title for title, _, _ in columns), "市场编号", "备注"])
    sheet.freeze_panes = "B2"
    for name, items in result:
        for code, market in items or [("", "")]:
            sheet.append([name, code, *(values.get((code, market)) for _, _, values in columns), market,
                          "未获取" if items is None else "空组" if not items else ""])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
            for number, (_, style, _) in enumerate(columns, 3):
                if style:
                    sheet.cell(sheet.max_row, number).number_format = style
    sheet.auto_filter.ref = sheet.dimensions
    for number in range(1, sheet.max_column + 1):
        sheet.column_dimensions[get_column_letter(number)].width = 24
    buf = BytesIO()
    book.save(buf)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(buf.getvalue())


def open_login(page):
    """只检查登录组件是否出现，不读取输入内容。"""
    from playwright.sync_api import Error
    button = page.get_by_role("button", name="登录", exact=True)
    button.click(timeout=8000)
    controls = ('input[type=password]:visible, input[type=tel]:visible, '
                'input[placeholder*=手机]:visible, input[placeholder*=账号]:visible, '
                'input[placeholder*=验证码]:visible, img[alt*=二维码]:visible')
    denied = re.compile(r"Nginx forbidden|403 Forbidden|拒绝访问", re.IGNORECASE)
    for attempt in range(40):
        # 首页脚本就绪前点击无效，仍停在首页时每隔两秒补点一次。
        if attempt and attempt % 8 == 0 and page.url == HOME and len(page.context.pages) == 1:
            with contextlib.suppress(Error):
                button.click(timeout=2000)
        ready = False
        for window in page.context.pages:
            for frame in window.frames:
                try:
                    if frame.get_by_text(denied).first.is_visible():
                        raise QueryError("点击登录后，登录页面拒绝访问，未发起自选查询。"
                                         "可能是当前网络受限，可换网络或改用 ths groups list")
                    if frame.url.startswith((HOME, "https://upass.10jqka.com.cn/",
                                             "https://passport.10jqka.com.cn/")):
                        ready |= frame.locator(controls).first.is_visible()
                except Error:
                    if not frame.is_detached():
                        raise
        if ready:
            return
        page.wait_for_timeout(250)
    raise QueryError("点击登录后未检测到可用的登录表单，未发起自选查询")


def login():
    from playwright.sync_api import Error, sync_playwright
    with sync_playwright() as p:
        browser_env = {k: v for k, v in os.environ.items()
                       if not k.upper().endswith("_PROXY") and not k.upper().startswith("THS_")}
        try:
            browser = p.chromium.launch(channel="chrome", headless=False, chromium_sandbox=True,
                                        env=browser_env)
        except Error as err:
            if "is not found" in str(err):
                raise QueryError("未找到 Chrome，请先安装，或改用 ths groups list") from None
            raise
        try:
            ctx = browser.new_context(accept_downloads=False)
            page = ctx.new_page()
            response = page.goto(HOME, wait_until="domcontentloaded", timeout=30000)
            if not page.url.startswith(HOME):
                raise QueryError("官网地址发生跳转，已停止")
            if response is None or response.status != 200:
                status = response.status if response else "无响应"
                raise QueryError(f"官网首页访问失败（HTTP {status}），未发起自选查询")
            try:
                page.get_by_role("button", name="登录", exact=True).wait_for(
                    state="visible", timeout=10000)
            except Exception:  # noqa: BLE001 浏览器异常可能含会话信息
                raise QueryError("未找到官网登录入口，已停止查询") from None
            open_login(page)
            input("请在新开的同花顺官网窗口登录，完成后在终端按回车查询。")
            return read(ctx.request)
        finally:
            browser.close()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.stop("参数无效，请使用 --help 查看说明。")  # 自带报错会回显输入内容，不显示

    def stop(self, message):
        self.exit(2, message + "\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--chrome-auto", action="store_true",
                       help="通过本机只读扩展一次接收自选与分组，需要先加载扩展")
    modes.add_argument("--chrome", action="store_true",
                        help="通过本机页面逐项接收已登录 Chrome 的查询结果")
    parser.add_argument("--details", action="store_true", help="在本地显示分组和股票代码")
    parser.add_argument("--anonymous", action="store_true", help="导出时忽略自定义作者，使用工具名")
    parser.add_argument("--xlsx", type=Path, help="导出到新的 Excel 文件")
    args = parser.parse_args()
    if args.xlsx and (args.xlsx.suffix.lower() != ".xlsx" or args.xlsx.exists()
                      or not args.xlsx.parent.is_dir()):
        parser.stop("请指定已有目录中不存在的 .xlsx 文件")
    for key in ("DEBUG", "PWDEBUG", "NODE_DEBUG", "NODE_OPTIONS", "SSLKEYLOGFILE",
                "PLAYWRIGHT_NODEJS_PATH", "NODE_TLS_REJECT_UNAUTHORIZED",
                "THS_USERNAME", "THS_PASSWORD"):  # 本命令用不到账号，不传给浏览器子进程
        os.environ.pop(key, None)
    try:
        if args.chrome_auto:
            result = read(Snapshot(receive_json("扩展读取", None)))
        else:
            result = read(None) if args.chrome else login()
        missing = sum(items is None for _, items in result)
        print(f"默认自选 {len(result[0][1])} 条。")
        if len(result) > 1:
            print(f"接口返回 {len(result)-1} 个分组，其中 {missing} 个分组未获取完整明细。")
        if len(result) == 1:
            print("分组未核实：接口未返回自定义分组，不能据此判断手机没有分组。")
        if args.details:
            for name, items in result:
                print(repr(name), repr(items) if items is not None else "未获取")
        if args.xlsx:
            export(args.xlsx, result, anonymous=args.anonymous)
        return int(bool(missing) or len(result) == 1)
    except QueryError as err:
        print(str(err), file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("已取消", file=sys.stderr)
    except Exception:  # noqa: BLE001 浏览器异常可能含会话信息
        print("浏览器启动、官网访问或导出失败，已隐藏原始异常。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
