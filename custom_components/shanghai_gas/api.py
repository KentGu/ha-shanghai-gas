"""Shanghai Gas PC client. No automatic login retries or OCR."""

import asyncio
import base64
import binascii
import hashlib
import json
import re
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import aiohttp

BASE = "https://web-api.shgas.com.cn/v1/"
CAPTCHA = "thirdparty/common/img/getImgAuthCode"
LOGIN = "user/common/doLogin"
ACCOUNTS = "user/queryAccountListByUserCode"
BILLS = "accountingService/queryBills"


class BillError(Exception):
    reason = "invalid_response"

    def __init__(self, detail=""):
        # Only constants, protocol field names and coarse shapes go to the UI.
        super().__init__()
        self.detail = detail


def shape(value):
    if isinstance(value, str):
        text = value.strip()
        if text in ("-", "--", "—", "/", "null", "N/A"):
            return "placeholder"
        if re.fullmatch(r"[0-9]{4}年[0-9]{1,2}月", text):
            return "localized"
        if re.fullmatch(r"[0-9]{4}[-/]?[0-9]{2}[-/]?[0-9]{2}", text):
            return "date"
        if re.fullmatch(r"[-+0-9,. ]+", text):
            return "separated" if "," in text else "numeric_text"
        return "text" if text else "empty"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "number"


class Unauthorized(BillError):
    reason = "invalid_auth"


class NoBills(BillError):
    reason = "no_bills"


class Temporary(BillError):
    reason = "cannot_connect"


class RateLimited(Temporary):
    pass


def number(value):
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    if not re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,8})?", raw):
        raise BillError
    return Decimal(raw)


def day(value):
    if not value:
        return None
    try:
        local = datetime.fromisoformat(str(value).strip())
        if local.tzinfo:
            local = local.astimezone(ZoneInfo("Asia/Shanghai"))
        return local.date()
    except ValueError:
        return None


class Unbound(BillError):
    reason = "unbound"


NUMBERS = {
    "usage": "consumption",
    "annual": "yearConsumption",
    "meter": "currentReading",
    "previous": "lastReading",
    "amount": "money",
    "price": "price",
    **{
        f"tier{i}_{key}": prefix + suffix
        for i, prefix in enumerate(("first", "second", "third"), 1)
        for key, suffix in (("usage", "Count"), ("amount", "Money"))
    },
}
DATES = {
    "read_date": "readDate",
    "next_date": "nextReadDate",
    "issued": "billingDate",
    "due": "lastPayday",
}


def parse(rows):
    if not isinstance(rows, list):
        raise BillError("bills." + shape(rows))
    if not rows:
        raise NoBills
    bills = {}
    for row in rows:
        if not isinstance(row, dict):
            raise BillError("row." + shape(row))
        # Explicit ancillary fee, never a metered bill. Identity was checked first.
        if row.get("billingType") == "保险费":
            continue
        m = re.fullmatch(
            r"(20[0-9]{2})[-/]?(0?[1-9]|1[0-2])", str(row.get("billYM", "")).strip()
        )
        if not m:
            raise BillError(
                "billYM." + (shape(row["billYM"]) if "billYM" in row else "missing")
            )
        period = f"{m[1]}-{int(m[2]):02d}"
        bill = {}
        for key, field in NUMBERS.items():
            value = row.get(field)
            try:
                parsed = number(value)
            except BillError:
                raise BillError(field + "." + shape(value)) from None
            if parsed is not None and parsed < 0 and not key.endswith("amount"):
                raise BillError("negative." + field)
            bill[key] = parsed
        if all(bill[k] is None for k in ("amount", "usage", "meter")):
            raise BillError("missing.core")
        bill.update({k: day(row.get(v)) for k, v in DATES.items()})
        status = row.get("paymentStatus")
        bill.update(
            period=period,
            status=status
            if status
            in ("已缴费", "未缴费", "已缴", "未缴", "已支付", "未支付", "部分缴费")
            else None,
        )
        prior = bills.setdefault(period, bill)
        if prior != bill:
            fields = {**NUMBERS, **DATES, "status": "paymentStatus"}
            changed = [
                field for key, field in fields.items() if prior[key] != bill[key]
            ]
            raise BillError("conflict." + "+".join(changed))
    if not bills:
        raise NoBills
    return tuple(bills[p] for p in sorted(bills, reverse=True))


def bindings(rows):
    if not isinstance(rows, list):
        raise BillError
    result = {}
    for item in rows:
        if not isinstance(item, dict):
            raise BillError
        customer = item.get("customerId")
        if type(customer) not in (int, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,48}", str(customer)
        ):
            raise Unbound
        # Keep the binding key stable for existing HA entries.
        account = item.get("accountId", customer)
        company = item.get("companyCode")
        if type(account) not in (int, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,48}", str(account)
        ):
            raise BillError
        if not isinstance(company, str) or not re.fullmatch(
            r"[A-Za-z0-9]{1,12}", company
        ):
            raise BillError
        pair = (str(account), company)
        if result.setdefault(pair, customer) != customer:
            raise Unbound
    if not result:
        raise Unbound
    return result


class Client:
    def __init__(self, session, account=None, company=None, token=None):
        self.customers = {}
        self.session = session
        self.account = account
        self.company = company
        self.token = token

    async def request(self, path, **data):
        headers = {
            "Origin": "https://www.shgas.com.cn",
            "Referer": "https://www.shgas.com.cn/",
        }
        if path in (ACCOUNTS, BILLS):
            if not self.token:
                raise Unauthorized
            headers["token"] = self.token
        data["timestamp"] = int(time.time() * 1000)
        get = path == CAPTCHA
        try:
            async with self.session.request(
                "GET" if get else "POST",
                BASE + path,
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15, connect=5),
                **({"params": data} if get else {"json": data}),
            ) as resp:
                if resp.status == 429:
                    raise RateLimited
                if resp.status in (401, 403):
                    raise Unauthorized
                if resp.status >= 500:
                    raise Temporary
                if resp.status != 200:
                    raise BillError(
                        "http.redirect"
                        if 300 <= resp.status < 400
                        else f"http.{resp.status}"
                    )
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(16384):
                    if len(raw) + len(chunk) > 1024 * 1024:
                        raise BillError("body.too_large")
                    raw.extend(chunk)
                obj = json.loads(raw, parse_float=Decimal)
        except TimeoutError, aiohttp.ClientError:
            raise Temporary from None
        except ValueError, RecursionError:
            raise BillError(
                "body.html" if raw.lstrip().startswith(b"<") else "body.invalid_json"
            ) from None
        if not isinstance(obj, dict):
            raise BillError("response." + shape(obj))
        if obj.get("resultCode") != "0000":
            if (
                path == LOGIN
                or str(obj.get("resultCode")) in ("401", "403")
                or obj.get("resultMsg") in ("登录已过期", "请重新登录", "登录已失效")
            ):
                raise Unauthorized
            if "resultCode" not in obj:
                raise BillError("resultCode.missing")
            if not isinstance(obj["resultCode"], str):
                raise BillError("resultCode." + shape(obj["resultCode"]))
            raise BillError("resultCode.rejected")
        return obj

    async def captcha(self):
        obj = await self.request(CAPTCHA)
        ident = obj.get("imgid")
        image = obj.get("base64Image")
        if (
            not isinstance(ident, str)
            or not ident
            or not isinstance(image, str)
            or len(image) > 200000
        ):
            raise BillError
        try:
            raw = base64.b64decode(image.split(",")[-1], validate=True)
        except ValueError, binascii.Error:
            raise BillError from None
        for magic, mime in (
            (b"\x89PNG\r\n\x1a\n", "png"),
            (b"\xff\xd8\xff", "jpeg"),
            (b"GIF8", "gif"),
        ):
            if raw.startswith(magic):
                return ident, f"data:image/{mime};base64," + base64.b64encode(
                    raw
                ).decode()
        raise BillError

    async def login(self, mobile, password, ident, answer):
        self.token = None
        self.customers = {}
        obj = await self.request(
            LOGIN,
            mobile=mobile,
            method="PWD",
            origin="PC",
            imgid=ident,
            imgAuthCode=answer,
            qrCode="",
            smsAuthCode="",
            pwd=hashlib.md5(password.encode()).hexdigest(),
        )
        token = obj.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token):
            raise Unauthorized
        self.token = token
        await self.refresh_bindings()
        return list(self.customers)

    async def refresh_bindings(self):
        self.customers = {}
        self.customers = bindings((await self.request(ACCOUNTS)).get("accountList"))

    async def fetch(self):
        # Re-read the official binding list on setup and every scheduled refresh.
        if not self.customers:
            await self.refresh_bindings()
        customer = self.customers.get((self.account, self.company))
        self.customers = {}
        if customer is None:
            raise Unbound
        for attempt in range(2):
            try:
                obj = await self.request(
                    BILLS,
                    customerId=customer,
                    companyCode=self.company,
                    origin="PC",
                )
                if "bills" not in obj:
                    raise BillError("bills.missing")
                rows = obj["bills"]
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, dict) and (
                            str(row.get("customerId", customer)) != str(customer)
                            or row.get("companyCode", self.company) != self.company
                        ):
                            raise Unbound
                return parse(rows)
            except RateLimited:
                raise
            except Temporary:
                if attempt:
                    raise
                await asyncio.sleep(2)
        raise Temporary
