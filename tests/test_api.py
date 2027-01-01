import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.shanghai_gas import api

ROWS = [
    dict(billYM="202612", consumption=0, currentReading=999),
    dict(
        billYM="2027-1",
        consumption="3.5",
        currentReading=2,
        lastReading="999",
        money="12.20",
        firstCount=2,
        firstMoney="6.0",
        readDate="2026-12-29",
        paymentStatus="未缴",
        address="private",
    ),
]


def session(status=200, **data):
    mock = MagicMock()

    async def chunks(size):
        yield json.dumps(data).encode()

    resp = mock.request.return_value.__aenter__.return_value
    resp.status = status
    resp.content.iter_chunked = chunks
    return mock


def test_bills():
    new, old = api.parse(ROWS + ROWS[::-1])
    assert old["usage"] == 0 and new["meter"] == 2 and new["previous"] == 999
    assert new["usage"] == Decimal("3.5") and new["amount"] == Decimal("12.20")
    assert new["tier1_usage"] == 2 and new["tier2_usage"] is None
    assert new["period"] == "2027-01" and new["read_date"].year == 2026
    assert "private" not in str(new) and new["status"] == "未缴"


@pytest.mark.parametrize(
    "rows",
    [
        [],
        None,
        {},
        [1],
        [{}],
        [dict(billYM="202701")],
        ROWS + [dict(ROWS[0], money=999)],
    ]
    + [
        [dict(ROWS[0], **{k: v})]
        for k, v in [
            ("billYM", "202613"),
            ("consumption", -1),
            ("money", "inf"),
            ("money", True),
            ("currentReading", "bad"),
        ]
    ],
)
def test_reject(rows):
    with pytest.raises(api.BillError):
        api.parse(rows)


@pytest.mark.parametrize("v", [None, "", "   "])
def test_missing(v):
    (row,) = api.parse([dict(ROWS[1], money=v, price=v, paymentStatus="1")])
    assert row["amount"] is row["status"] is row["price"] is None


@pytest.mark.parametrize(
    "rows",
    [
        None,
        [],
        [{}],
        [dict(accountId="FICTIVE")],
        [dict(accountId=None, companyCode="PD")],
    ],
)
def test_bind(rows):
    with pytest.raises(api.BillError):
        api.bindings(rows)


@pytest.mark.parametrize(
    "status,err,count",
    [
        (302, api.BillError, 1),
        (401, api.Unauthorized, 1),
        (403, api.Unauthorized, 1),
        (429, api.RateLimited, 1),
        (500, api.Temporary, 2),
    ],
)
async def test_fail(monkeypatch, status, err, count):
    monkeypatch.setattr(api.asyncio, "sleep", AsyncMock())
    mock = session(status)
    with pytest.raises(err):
        await api.Client(mock, "fake", "PD", "fixture").fetch()
    assert mock.request.call_count == count
    assert not mock.request.call_args.kwargs["allow_redirects"]


async def test_mismatch():
    mock = session(resultCode="0000", bills=[dict(ROWS[0], companyCode="DZ")])
    with pytest.raises(api.Unbound):
        await api.Client(mock, "fixture", "PD", "test").fetch()


@pytest.mark.parametrize(
    "image", ["invalid", "data:image/svg+xml;base64,PHN2Zz4=", "", None]
)
async def test_image(image):
    with pytest.raises(api.BillError):
        await api.Client(
            session(resultCode="0000", imgid="fixture", base64Image=image)
        ).captcha()


async def test_login():
    mock = session(
        resultCode="0000",
        token="fixture",
        accountList=[dict(accountId="example", companyCode="PD")],
    )
    c = api.Client(mock)
    assert await c.login("fake", "sample", "fixture", "code") == [("example", "PD")]
    assert "sample" not in str(mock.request.call_args)
    assert "token" not in mock.request.call_args.kwargs["headers"]


async def test_no_login_retry():
    mock = session(503)
    with pytest.raises(api.Temporary):
        await api.Client(mock).login("fake", "sample", "fixture", "code")
    assert mock.request.call_count == 1


async def test_fallback():
    mock = session()
    mock.request.side_effect = [
        session(resultCode="0000", token="fixture").request.return_value,
        session(
            resultCode="0000",
            accountList=[dict(accountId="fictitious", companyCode="PD")],
        ).request.return_value,
    ]
    client = api.Client(mock)
    assert await client.login("fake", "sample", "fixture", "code") == [
        ("fictitious", "PD")
    ]
    assert mock.request.call_args.args[1] == api.BASE + api.ACCOUNTS
    assert mock.request.call_args.kwargs["headers"]["token"] == "fixture"


async def test_expired():
    with pytest.raises(api.Unauthorized):
        await api.Client(session(resultCode="401"), "fake", "PD", "fixture").fetch()


async def test_captcha():
    mock = session(
        resultCode="0000",
        imgid="example",
        base64Image="data:image/png;base64,iVBORw0KGgo=",
    )
    assert await api.Client(mock).captcha() == (
        "example",
        "data:image/png;base64,iVBORw0KGgo=",
    )
    assert mock.request.call_args.args == ("GET", api.BASE + api.CAPTCHA)


def test_language():
    from pathlib import Path

    from custom_components.shanghai_gas.sensor import FIELDS

    root = Path(api.__file__).parent
    for name in ["strings.json", "translations/zh-Hans.json", "translations/en.json"]:
        data = json.loads((root / name).read_text(encoding="utf-8"))
        assert data["entity"]["sensor"].keys() == FIELDS.keys()
        assert "{image}" in data["config"]["step"]["login"]["description"]


def test_insurance_is_not_gas():
    fee = dict(billYM="202701", billingType="保险费", money="55.12")
    assert api.parse([fee, *ROWS]) == api.parse(ROWS)
    assert api.parse([*ROWS, fee]) == api.parse(ROWS)
    with pytest.raises(api.NoBills):
        api.parse([fee])


def test_unknown_extra_fields_and_credit():
    new, old = api.parse([dict(ROWS[1], money="-1.20", unknown="secret"), ROWS[0]])
    assert new["amount"] == Decimal("-1.20") and old["amount"] is None
    assert "secret" not in str(new)


@pytest.mark.parametrize(
    ("rows", "detail"),
    [
        (None, "bills.null"),
        ({}, "bills.object"),
        (["private"], "row.text"),
        ([dict(ROWS[1], billYM="2027年01月")], "billYM.localized"),
        ([dict(ROWS[1], consumption="-1")], "negative.consumption"),
        ([dict(ROWS[1], firstMoney="--")], "firstMoney.placeholder"),
        ([dict(ROWS[1], currentReading="1,123")], "currentReading.separated"),
        ([dict(ROWS[1], money="secret")], "money.text"),
        ([dict(billYM="202701")], "missing.core"),
        ([*ROWS, dict(ROWS[1], money=1, billingType="正常")], "conflict.money"),
    ],
)
def test_safe_reason(rows, detail):
    with pytest.raises(api.BillError) as exc:
        api.parse(rows)
    assert exc.value.detail == detail


@pytest.mark.parametrize("field", ["companyCode", "customerId"])
async def test_other_identity_even_on_insurance(field):
    row = dict(billingType="保险费", **{field: "OTHER"})
    mock = session(resultCode="0000", bills=[*ROWS, row])
    with pytest.raises(api.Unbound):
        await api.Client(mock, "fake", "PD", "fixture").fetch()


@pytest.mark.parametrize(
    ("status", "payload", "reason"),
    [
        (400, {}, "http.400"),
        (302, {}, "http.redirect"),
        (200, {}, "resultCode.missing"),
        (200, dict(resultCode="private", resultMsg="unknown"), "resultCode.rejected"),
        (200, dict(resultCode="0000"), "bills.missing"),
    ],
)
async def test_service_reasons(status, payload, reason):
    mock = session(status, **payload)
    with pytest.raises(api.BillError) as err:
        await api.Client(mock, "fake", "PD", "fixture").fetch()
    assert err.value.detail == reason
    assert mock.request.call_args.kwargs["json"]["origin"] == "PC"
    assert mock.request.call_count == 1
