# Copyright 2026 Shekhar Maheshwari
# SPDX-License-Identifier: Apache-2.0
"""Razorpay adapter: link requests, retry recovery by reference, closing, signed webhooks, refunds."""
from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from checkout_adapters import (
    Connection, DefiniteFailure, InvalidEvent, OutcomeUnknown, ProviderConfig, RazorpayAdapter, Snapshot, SnapshotLine,
)
from dataclasses import replace

from checkout_adapters.razorpay import link_request, reference_for

CFG = ProviderConfig(tax_mode="included", shipping_mode="fixed", fixed_shipping=4000)
CONN = Connection(id="c1", mode="test", config=CFG, key_id="rzp_test_abc", secret_key="sec_x", webhook_secret="whs")
KEY = "isp-0b5c2f3e-8d1a-4c7e-9f20-3a4b5c6d7e8f"
SNAP = Snapshot(order_id="ORD-1", attempt_id="a1", currency="INR", lines=[SnapshotLine("Tea", 2, 25000)],
                success_url="https://s/ok?a=a1", cancel_url="https://s/no?a=a1", cart_id="cart-9",
                expires_at=2_000_000_000)


def _adapter(handler) -> RazorpayAdapter:
    return RazorpayAdapter(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _link(**over) -> dict:
    body = link_request(SNAP, CONN, KEY)
    link = {"id": "plink_1", "short_url": "https://rzp.io/i/abc", "status": "created", "amount": body["amount"],
            "amount_paid": 0, "currency": "INR", "reference_id": body["reference_id"], "expire_by": body["expire_by"],
            "notes": dict(body["notes"])}
    link.update(over)
    return link


# --- the request -----------------------------------------------------------------------------

def test_link_request_is_deterministic_and_charges_items_plus_fixed_shipping():
    body = link_request(SNAP, CONN, KEY)
    assert body == link_request(SNAP, CONN, KEY)
    assert body["amount"] == 2 * 25000 + 4000 and body["currency"] == "INR" and body["accept_partial"] is False
    assert body["reference_id"] == KEY and body["expire_by"] == 2_000_000_000
    notes = dict(body["notes"])
    assert len(notes.pop("request_hash")) == 64
    assert notes == {"order_id": "ORD-1", "attempt_id": "a1", "items_amount": "50000", "shipping": "4000", "cart_id": "cart-9"}
    assert (body["callback_url"], body["callback_method"]) == ("https://s/ok?a=a1", "get")
    assert body["notify"] == {"sms": False, "email": False} and body["reminder_enable"] is False


def test_no_shipping_charges_items_only():
    conn = Connection(id="c1", mode="test", config=ProviderConfig(tax_mode="none", shipping_mode="none"),
                      key_id="rzp_test_abc", secret_key="s", webhook_secret="w")
    body = link_request(SNAP, conn, KEY)
    assert body["amount"] == 50000 and body["notes"]["shipping"] == "0"


def test_long_keys_become_a_stable_40_character_reference():
    long = "x" * 80
    assert len(reference_for(long)) == 40 and reference_for(long) == reference_for(long)
    assert reference_for(long) != reference_for("y" * 80) and reference_for(KEY) == KEY


def test_a_snapshot_without_expiry_gets_one_hour():
    s = Snapshot(order_id="O", attempt_id="a", currency="INR", lines=[SnapshotLine("T", 1, 100)],
                 success_url="u", cancel_url="c")
    assert link_request(s, CONN, KEY, now=1_000)["expire_by"] == 1_000 + 3600


async def test_link_is_made_with_basic_auth_and_returned():
    seen = {}
    def handler(req: httpx.Request):
        seen.update(method=req.method, path=req.url.path, auth=req.headers["Authorization"], body=json.loads(req.content))
        return httpx.Response(200, json=_link())
    opened = await _adapter(handler).create_checkout(SNAP, CONN, KEY)
    assert (opened.session_id, opened.url) == ("plink_1", "https://rzp.io/i/abc")
    assert (seen["method"], seen["path"]) == ("POST", "/v1/payment_links")
    assert seen["auth"].startswith("Basic ") and seen["body"] == link_request(SNAP, CONN, KEY)


@pytest.mark.parametrize("handler, error", [
    (lambda r: httpx.Response(400, json={"error": {"description": "amount should be minimum 100 for INR"}}), DefiniteFailure),
    (lambda r: httpx.Response(401, json={"error": {"description": "The api key provided is invalid"}}), DefiniteFailure),
    (lambda r: httpx.Response(400, json={"error": {"description": "an update is already in progress."}}), OutcomeUnknown),
    (lambda r: httpx.Response(500, json={}), OutcomeUnknown),
    (lambda r: httpx.Response(429, json={}), OutcomeUnknown),
    (lambda r: httpx.Response(200, content=b"<html>"), OutcomeUnknown),
    (lambda r: httpx.Response(200, json={"id": "plink_1"}), OutcomeUnknown),          # no short_url
    (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), OutcomeUnknown),
])
async def test_outcomes_are_classified(handler, error):
    with pytest.raises(error):
        await _adapter(handler).create_checkout(SNAP, CONN, KEY)


# --- retry after a lost answer: recovery by reference ----------------------------------------

REUSED = httpx.Response(400, json={"error": {"code": "BAD_REQUEST_ERROR",
                                             "description": "payment link creation with reference ID already attempted"}})


def _replay(found: list | dict, status: int = 200):
    calls = []
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.method == "POST":
            return httpx.Response(400, json=REUSED.json())
        return httpx.Response(status, json=found if isinstance(found, dict) else {"payment_links": found})
    return handler, calls


async def test_a_retry_returns_the_first_link_for_the_same_snapshot():
    handler, calls = _replay([_link()])
    opened = await _adapter(handler).create_checkout(SNAP, CONN, KEY)
    assert opened.session_id == "plink_1"
    assert calls[1] == ("GET", "/v1/payment_links", {"reference_id": KEY})


async def test_a_paid_first_link_is_returned_so_the_application_reconciles_it():
    handler, _ = _replay([_link(status="paid", amount_paid=54000)])
    assert (await _adapter(handler).create_checkout(SNAP, CONN, KEY)).session_id == "plink_1"


@pytest.mark.parametrize("found", [
    [_link(amount=1)],                                                       # another amount
    [_link(currency="USD")],                                                 # another currency
    [_link(notes={**_link()["notes"], "attempt_id": "a2"})],                 # another attempt
    [_link(notes={**_link()["notes"], "order_id": "ORD-2"})],                # another order
    [],                                                                      # not found
    [_link(), _link(id="plink_2")],                                          # ambiguous
    [_link(reference_id="other")],                                           # filter ignored by the API
    [_link(status="partially_paid")],
])
async def test_recovery_never_returns_a_link_it_cant_confirm(found):
    handler, _ = _replay(found)
    with pytest.raises(OutcomeUnknown):
        await _adapter(handler).create_checkout(SNAP, CONN, KEY)


async def test_recovery_lookup_without_a_clear_answer_is_unknown():
    for handler in (_replay({"error": {"description": "x"}}, 400)[0], _replay({"unexpected": True})[0]):
        with pytest.raises(OutcomeUnknown):
            await _adapter(handler).create_checkout(SNAP, CONN, KEY)


def _link_from(snap: Snapshot, **over) -> dict:
    """A link as Razorpay would hold it for another request made with the same key."""
    body = link_request(snap, CONN, KEY, now=1_000)
    link = _link(notes=dict(body["notes"]), callback_url=body["callback_url"], amount=body["amount"])
    link.update(over)
    return link


@pytest.mark.parametrize("other", [
    replace(SNAP, cart_id="cart-OTHER"),
    replace(SNAP, success_url="https://elsewhere/ok"),
    replace(SNAP, cart_id="cart-OTHER", success_url="https://elsewhere/ok"),
    replace(SNAP, expires_at=2_000_000_600),
    replace(SNAP, lines=[SnapshotLine("Coffee", 2, 25000)]),                 # same amount, other item
])
async def test_recovery_rejects_a_link_made_from_another_request(other):
    handler, _ = _replay([_link_from(other)])
    with pytest.raises(OutcomeUnknown):
        await _adapter(handler).create_checkout(SNAP, CONN, KEY)


async def test_recovery_rejects_a_link_without_the_fingerprint_or_with_another_callback():
    notes = {k: v for k, v in _link()["notes"].items() if k != "request_hash"}
    for link in (_link(notes=notes), _link(callback_url="https://elsewhere/ok")):
        handler, _ = _replay([link])
        with pytest.raises(OutcomeUnknown):
            await _adapter(handler).create_checkout(SNAP, CONN, KEY)


async def test_recovery_works_for_a_snapshot_without_expiry():
    """The default expiry differs on every retry, so it isn't part of the fingerprint."""
    snap = replace(SNAP, expires_at=0)
    first = link_request(snap, CONN, KEY, now=1_000)
    handler, _ = _replay([_link(notes=dict(first["notes"]), expire_by=first["expire_by"])])
    assert link_request(snap, CONN, KEY, now=9_999)["notes"]["request_hash"] == first["notes"]["request_hash"]
    assert (await _adapter(handler).create_checkout(snap, CONN, KEY)).session_id == "plink_1"


@pytest.mark.parametrize("state", ["cancelled", "expired"])
async def test_a_closed_first_link_means_start_a_new_attempt(state):
    handler, _ = _replay([_link(status=state)])
    with pytest.raises(DefiniteFailure):
        await _adapter(handler).create_checkout(SNAP, CONN, KEY)


# --- closing ---------------------------------------------------------------------------------

def _close(cancel: httpx.Response, read: httpx.Response | None = None):
    def handler(req: httpx.Request):
        if req.url.path.endswith("/cancel"):
            return cancel
        assert read is not None, "read back without a reason"
        return read
    return _adapter(handler)


async def test_close_cancels_the_link():
    assert await _close(httpx.Response(200, json=_link(status="cancelled"))).close_checkout("plink_1", CONN) == "expired"


@pytest.mark.parametrize("message, state, closed", [
    ("cannot cancel or expire an already paid/partially paid link", "paid", "complete"),
    ("cannot cancel or expire an expired link", "expired", "expired"),
    ("cannot cancel or expire an expired link", "cancelled", "expired"),
])
async def test_close_reads_the_state_when_razorpay_wont_cancel(message, state, closed):
    a = _close(httpx.Response(400, json={"error": {"description": message}}), httpx.Response(200, json=_link(status=state)))
    assert await a.close_checkout("plink_1", CONN) == closed


@pytest.mark.parametrize("cancel, read", [
    (httpx.Response(400, json={"error": {"description": "an update is already in progress."}}),
     httpx.Response(200, json=_link(status="created"))),
    (httpx.Response(400, json={"error": {"description": "x"}}), httpx.Response(200, json=_link(status="partially_paid"))),
    (httpx.Response(400, json={"error": {"description": "x"}}), httpx.Response(404, json={"error": {"description": "The id provided does not exist"}})),
    (httpx.Response(200, json=_link(status="created")), httpx.Response(200, json=_link(status="created"))),
])
async def test_close_is_unknown_unless_the_link_cant_take_payment(cancel, read):
    with pytest.raises(OutcomeUnknown):
        await _close(cancel, read).close_checkout("plink_1", CONN)


async def test_close_without_an_answer_is_unknown():
    with pytest.raises(OutcomeUnknown):
        await _close(httpx.Response(503, json={})).close_checkout("plink_1", CONN)


# --- webhooks --------------------------------------------------------------------------------

def _signed(event: dict, secret: str = "whs", event_id: str | None = "evt_1") -> tuple[bytes, dict]:
    raw = json.dumps(event).encode()
    headers = {"x-razorpay-signature": hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()}
    if event_id:
        headers["x-razorpay-event-id"] = event_id
    return raw, headers


def _paid_event(link: dict | None = None, public_key: str = "rzp_test_abc") -> dict:
    link = link or _link(status="paid", amount_paid=54000, order_id="order_1")
    return {"entity": "event", "account_id": "acc_1", "event": "payment_link.paid",
            "contains": ["payment_link", "order", "payment"], "created_at": 1_900_000_000,
            "payload": {"payment_link": {"entity": link},
                        "order": {"entity": {"id": "order_1", "amount": 54000, "status": "paid", "public_key": public_key}},
                        "payment": {"entity": {"id": "pay_1", "amount": 54000, "currency": "INR", "status": "captured",
                                               "method": "upi", "amount_refunded": 0, "refund_status": None}}}}


def _parse(event: dict, **signed):
    raw, headers = _signed(event, **signed)
    return RazorpayAdapter().parse_webhook(raw, headers, CONN)


def test_paid_webhook_is_read_with_totals_and_ids():
    e = _parse(_paid_event())
    assert (e.kind, e.event_id, e.session_id, e.payment_ref) == ("paid", "evt_1", "plink_1", "pay_1")
    assert e.extra == {"order_id": "ORD-1", "attempt_id": "a1", "cart_id": "cart-9", "account_id": "acc_1"}
    t = e.totals
    assert (t.session_id, t.currency, t.items_amount, t.discount, t.tax, t.shipping, t.total) == \
           ("plink_1", "INR", 50000, 0, 0, 4000, 54000)


def test_totals_are_left_out_when_the_breakdown_doesnt_add_up():
    link = _link(status="paid", amount_paid=54001)
    assert _parse(_paid_event(link)).totals is None
    link = _link(status="paid", amount_paid=54000, notes={"order_id": "ORD-1", "attempt_id": "a1"})
    assert _parse(_paid_event(link)).totals is None


@pytest.mark.parametrize("etype", ["payment_link.expired", "payment_link.cancelled"])
def test_link_end_is_expired(etype):
    event = {"event": etype, "payload": {"payment_link": {"entity": _link(status=etype.split(".")[1])}}}
    e = _parse(event)
    assert (e.kind, e.session_id, e.extra["attempt_id"]) == ("expired", "plink_1", "a1")


@pytest.mark.parametrize("etype", ["payment.failed", "payment_link.partially_paid", "refund.created", "refund.failed",
                                   "refund.speed_changed", "order.paid"])
def test_events_that_dont_end_or_pay_a_link_are_ignored(etype):
    event = {"event": etype, "payload": {"payment": {"entity": {"id": "pay_1", "status": "failed"}}}}
    assert _parse(event).kind == "ignored"


def test_event_id_comes_from_the_header_or_a_stable_body_hash():
    event = _paid_event()
    first, again = _parse(event, event_id=None), _parse(event, event_id=None)
    assert first.event_id == again.event_id and first.event_id.startswith("rzp-")


@pytest.mark.parametrize("make", [
    lambda: (_signed(_paid_event())[0] + b" ", _signed(_paid_event())[1]),                 # body changed
    lambda: _signed(_paid_event(), secret="other"),                                        # another secret
    lambda: (_signed(_paid_event())[0], {}),                                               # no signature
    lambda: (b"not json", {"x-razorpay-signature": hmac.new(b"whs", b"not json", hashlib.sha256).hexdigest()}),
    lambda: _signed(_paid_event(public_key="rzp_live_abc")),                               # live event, test connection
    lambda: _signed(["not", "an", "event"]),
])
def test_bad_webhooks_are_rejected(make):
    raw, headers = make()
    with pytest.raises(InvalidEvent):
        RazorpayAdapter().parse_webhook(raw, headers, CONN)


def test_an_event_for_a_link_made_before_the_keys_were_rotated_is_accepted():
    """The order names the key it was made with; after rotation that differs from the connection's key."""
    e = _parse(_paid_event(public_key="rzp_test_old_rotated_key"))
    assert (e.kind, e.extra["account_id"]) == ("paid", "acc_1")


def test_a_live_connection_rejects_test_events_even_with_its_secret():
    live = Connection(id="c1", mode="live", config=CFG, key_id="rzp_live_abc", secret_key="s", webhook_secret="whs")
    raw, headers = _signed(_paid_event(public_key="rzp_test_abc"))
    with pytest.raises(InvalidEvent):
        RazorpayAdapter().parse_webhook(raw, headers, live)


def test_no_webhook_secret_rejects_everything():
    conn = Connection(id="c1", mode="test", config=CFG, key_id="rzp_test_abc", secret_key="s", webhook_secret="")
    raw, headers = _signed(_paid_event(), secret="")
    with pytest.raises(InvalidEvent):
        RazorpayAdapter().parse_webhook(raw, headers, conn)


# --- refunds: cumulative amounts decide full vs partial -----------------------------------------

def _refund(refunded: int, refund_amount: int, refund_id: str, paid: int = 54000) -> dict:
    return {"event": "refund.processed", "contains": ["refund", "payment"],
            "payload": {"refund": {"entity": {"id": refund_id, "amount": refund_amount, "payment_id": "pay_1",
                                              "status": "processed"}},
                        "payment": {"entity": {"id": "pay_1", "amount": paid, "amount_refunded": refunded,
                                               "refund_status": "full" if refunded >= paid else "partial"}}}}


def test_two_partial_refunds_that_together_refund_the_whole_payment():
    first = _parse(_refund(20000, 20000, "rfnd_1"), event_id="evt_r1")
    second = _parse(_refund(54000, 34000, "rfnd_2"), event_id="evt_r2")
    assert (first.kind, first.payment_ref, first.extra["amount_refunded"]) == ("partially_refunded", "pay_1", 20000)
    assert (second.kind, second.extra["amount_refunded"], second.extra["refund_amount"]) == ("refunded", 54000, 34000)


def test_a_duplicate_refund_event_reads_the_same():
    event = _refund(20000, 20000, "rfnd_1")
    assert _parse(event, event_id="evt_r1") == _parse(event, event_id="evt_r1")


def test_an_out_of_order_refund_event_keeps_its_own_cumulative_amount():
    """The adapter is stateless: a late partial event still says partial, with the lower cumulative amount,
    so the application (which never moves refunded back) can keep the highest."""
    full = _parse(_refund(54000, 34000, "rfnd_2"), event_id="evt_r2")
    late = _parse(_refund(20000, 20000, "rfnd_1"), event_id="evt_r1")
    assert full.kind == "refunded" and late.kind == "partially_refunded"
    assert late.extra["amount_refunded"] < full.extra["amount_refunded"]


def test_a_refund_event_without_amounts_is_ignored_not_guessed():
    event = _refund(0, 100, "rfnd_1")
    assert _parse(event).kind == "ignored"


# --- keys and settings -------------------------------------------------------------------------

def _no_network(req: httpx.Request):
    raise AssertionError(f"local check called Razorpay: {req.method} {req.url}")


def test_key_checks_follow_the_mode_and_stay_local():
    a = _adapter(_no_network)
    assert a.check_keys(CONN) == []
    live = Connection(id="c1", mode="live", config=CFG, key_id="rzp_test_abc", secret_key="s", webhook_secret="w")
    assert any("live key" in p for p in a.check_keys(live))
    swapped = Connection(id="c1", mode="test", config=CFG, key_id="rzp_test_abc", secret_key="rzp_test_abc", webhook_secret="w")
    assert any("isn't the key id" in p for p in a.check_keys(swapped))
    later = Connection(id="c1", mode="test", config=CFG, key_id="rzp_test_abc", secret_key="s", webhook_secret="")
    assert a.check_keys(later, for_checkout=False) == [] and a.check_keys(later) == ["Add the webhook secret"]


@pytest.mark.parametrize("tax, shipping, currency, problems", [
    ("included", "none", "INR", 0), ("none", "none", "inr", 0), ("included", "fixed", "INR", 1),
    ("provider", "none", "INR", 1), ("none", "provider", "INR", 1), ("none", "none", "USD", 1),
    ("provider", "provider", "USD", 3),
])
def test_validate_config_lists_what_razorpay_cant_honour(tax, shipping, currency, problems):
    cfg = ProviderConfig(tax_mode=tax, shipping_mode=shipping, fixed_shipping=100 if shipping == "fixed" else 0)
    assert len(_adapter(_no_network).validate_config(cfg, currency)) == problems


async def test_verify_keys_reads_without_creating_anything():
    seen = []
    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.content))
        return httpx.Response(200, json={"payment_links": []})
    assert await _adapter(handler).verify_keys(CONN) == []
    assert seen == [("GET", "/v1/payment_links", b"")]


@pytest.mark.parametrize("handler, expect", [
    (lambda r: httpx.Response(401, json={"error": {"description": "The api key provided is invalid"}}), "didn't accept"),
    (lambda r: httpx.Response(400, json={"error": {"description": "Something else"}}), "Something else"),
    (lambda r: httpx.Response(400, json=[]), "refused the key check (400)"),
])
async def test_verify_keys_reports_refusals(handler, expect):
    problems = await _adapter(handler).verify_keys(CONN)
    assert len(problems) == 1 and expect in problems[0]


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(200, json={}),
    lambda r: httpx.Response(200, json=[]),
    lambda r: httpx.Response(200, json={"payment_links": {}}),
    lambda r: httpx.Response(500, json={}),
    lambda r: (_ for _ in ()).throw(httpx.ConnectTimeout("slow")),
])
async def test_verify_keys_without_a_clear_answer_is_unknown(handler):
    with pytest.raises(OutcomeUnknown):
        await _adapter(handler).verify_keys(CONN)
