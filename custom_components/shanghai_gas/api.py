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
        raise BillError
    if not rows:
        raise NoBills
    bills = {}
    for row in rows:
        if not isinstance(row, dict):
            raise BillError
        m = re.fullmatch(
            r"(20[0-9]{2})[-/]?(0?[1-9]|1[0-2])", str(row.get("billYM", "")).strip()
        )
        if not m:
            raise BillError
        period = f"{m[1]}-{int(m[2]):02d}"
        bill = {k: number(row.get(v)) for k, v in NUMBERS.items()}
        if all(bill[k] is None for k in ("amount", "usage", "meter")):
            raise BillError
        if any(
            v is not None and v < 0 and not k.endswith("amount")
            for k, v in bill.items()
        ):
            raise BillError
        bill.update({k: day(row.get(v)) for k, v in DATES.items()})
        status = row.get("paymentStatus")
        bill.update(
            period=period,
            status=status
            if status
            in ("已缴费", "未缴费", "已缴", "未缴", "已支付", "未支付", "部分缴费")
            else None,
        )
        if bills.setdefault(period, bill) != bill:
            raise BillError
    return tuple(bills[p] for p in sorted(bills, reverse=True))


def bindings(rows):
    if not isinstance(rows, list):
        raise BillError
    result = []
    for item in rows:
        if not isinstance(item, dict):
            raise BillError
        account = item.get("accountId")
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
        if pair not in result:
            result.append(pair)
    if not result:
        raise Unbound
    return result


class Client:
    def __init__(self, session, account=None, company=None, token=None):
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
                    raise BillError
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(16384):
                    if len(raw) + len(chunk) > 1024 * 1024:
                        raise BillError
                    raw.extend(chunk)
                obj = json.loads(raw, parse_float=Decimal)
        except TimeoutError, aiohttp.ClientError:
            raise Temporary from None
        except ValueError, RecursionError:
            raise BillError from None
        if not isinstance(obj, dict):
            raise BillError
        if obj.get("resultCode") != "0000":
            if (
                path == LOGIN
                or str(obj.get("resultCode")) in ("401", "403")
                or obj.get("resultMsg") in ("登录已过期", "请重新登录", "登录已失效")
            ):
                raise Unauthorized
            raise BillError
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
        rows = obj.get("accountList")
        if rows is None:
            rows = (await self.request(ACCOUNTS)).get("accountList")
        return bindings(rows)

    async def fetch(self):
        for attempt in range(2):
            try:
                obj = await self.request(
                    BILLS,
                    customerId=self.account,
                    companyCode=self.company,
                    origin="PC",
                )
                rows = obj.get("bills")
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, dict) and (
                            str(row.get("customerId", self.account)) != self.account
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
