# Copyright 2026 Shekhar Maheshwari
# SPDX-License-Identifier: Apache-2.0
"""
Razorpay standard Payment Links (one hosted page: UPI, cards, netbanking, wallets) and their webhooks.

* The link's ``reference_id`` is the idempotency key (up to 40 characters; longer keys are hashed
  to 40). Razorpay refuses a reference it has seen before, so after a lost answer the retry gets
  that refusal: the adapter then fetches the link by reference and returns it only when it was made
  from the same request (a fingerprint kept in its notes, plus amount, currency, ids and callback).
  Anything else is ``OutcomeUnknown``.
* Partial payments are off. The charged amount is the line items plus fixed shipping, in paise;
  the breakdown is kept in the link's notes and reported as totals only when it adds up.
* Webhooks are verified on the raw body (``X-Razorpay-Signature``: hex HMAC-SHA256 with the webhook
  secret); the event id comes from ``X-Razorpay-Event-Id``. Payloads have no test/live flag: test and
  live webhooks are signed with different secrets, and when a payload names the key (the order's
  ``public_key``) it must be a key for the connection's mode. It isn't compared with the current key,
  which may have been rotated since. The event's ``account_id`` is in ``extra`` for applications that pin it.
* A failed payment attempt leaves the link payable, so it is ``ignored``; the link's own end arrives
  as ``payment_link.expired`` or ``payment_link.cancelled``.
* Refunds are read from ``refund.processed``: full when the payment's cumulative ``amount_refunded``
  reaches its amount. The cumulative figure is in ``extra`` so the application can keep the highest.
* ``close_checkout`` cancels the link, then reads its real state back.
* No tax is calculated and no shipping address is collected, so ``validate_config`` accepts tax
  included in prices (or none) and no shipping. The request still adds fixed shipping to the
  amount, for when an application collects addresses itself.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from checkout_adapters.base import (
    Closed, Connection, DefiniteFailure, InvalidEvent, OutcomeUnknown, ProviderEvent, SessionOpen, Snapshot,
)
from checkout_adapters.config import ProviderConfig
from checkout_adapters.totals import ProviderTotals

API = "https://api.razorpay.com/v1"
REFERENCE_MAX = 40          # Razorpay's limit for reference_id
LINK_MINUTES = 60           # used only when the snapshot has no expiry (Razorpay's default is six months)
CURRENCIES = ("INR",)


def reference_for(key: str) -> str:
    """The link's reference_id for an idempotency key: the key itself when it fits, else a stable hash."""
    if 0 < len(key) <= REFERENCE_MAX:
        return key
    return "ca-" + hashlib.sha256(key.encode()).hexdigest()[:REFERENCE_MAX - 3]


def link_request(s: Snapshot, conn: Connection, key: str, now: int | None = None) -> dict:
    """The Create Payment Link body. Deterministic for a snapshot and key when the snapshot sets its expiry."""
    cfg = conn.config
    items = sum(line.quantity * line.unit_price for line in s.lines)
    shipping = cfg.fixed_shipping if cfg.shipping_mode == "fixed" else 0
    notes = {"order_id": s.order_id, "attempt_id": s.attempt_id, "items_amount": str(items), "shipping": str(shipping)}
    if s.cart_id:
        notes["cart_id"] = s.cart_id
    body = {
        "amount": items + shipping, "currency": s.currency.upper(), "accept_partial": False,
        "reference_id": reference_for(key), "description": f"Order {s.order_id}",
        "expire_by": s.expires_at, "notes": notes,
        "notify": {"sms": False, "email": False}, "reminder_enable": False,
        "callback_url": s.success_url, "callback_method": "get",
    }
    # Fingerprint of everything the snapshot fixes, kept with the link, so a retry recovers a link only
    # when it was made from the same request. A default expiry (no snapshot expiry) isn't part of it.
    notes["request_hash"] = request_hash(body, s)
    if not s.expires_at:
        body["expire_by"] = int(now if now is not None else time.time()) + LINK_MINUTES * 60
    return body


def request_hash(body: dict, s: Snapshot) -> str:
    """Hash of the request and the snapshot's lines (which Razorpay isn't sent, but the order is made of)."""
    fixed = {k: v for k, v in body.items() if k != "notes"}
    fixed["notes"] = {k: v for k, v in body["notes"].items() if k != "request_hash"}
    fixed["lines"] = [[line.title, line.quantity, line.unit_price, line.tax_code] for line in s.lines]
    return hashlib.sha256(json.dumps(fixed, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_signature(raw: bytes, header: str, secret: str) -> None:
    if not secret or not header:
        raise InvalidEvent("Missing X-Razorpay-Signature or webhook secret")
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, header.strip()):
        raise InvalidEvent("X-Razorpay-Signature doesn't match")


def _error(body) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    return str(err.get("description") or "").strip() if isinstance(err, dict) else ""


def _is_reused_reference(message: str) -> bool:
    m = message.lower()
    return "reference" in m and ("already" in m or "exist" in m)


def _int(value) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _entity(payload: dict, name: str) -> dict:
    e = (payload.get(name) or {}).get("entity") if isinstance(payload.get(name), dict) else None
    return e if isinstance(e, dict) else {}


def _ids(link: dict) -> dict:
    notes = link.get("notes") if isinstance(link.get("notes"), dict) else {}
    return {"order_id": str(notes.get("order_id") or ""), "attempt_id": str(notes.get("attempt_id") or ""),
            "cart_id": str(notes.get("cart_id") or "")}


def _totals(link: dict, payment: dict) -> ProviderTotals | None:
    """The breakdown from the amounts this adapter put in the link's notes, only when it adds up."""
    notes = link.get("notes") if isinstance(link.get("notes"), dict) else {}
    items, shipping = _int(notes.get("items_amount")), _int(notes.get("shipping"))
    charged = _int(link.get("amount_paid")) or _int(payment.get("amount"))
    currency = str(link.get("currency") or payment.get("currency") or "")
    if items is None or shipping is None or charged is None or not currency or items + shipping != charged:
        return None
    return ProviderTotals(session_id=str(link.get("id", "")), currency=currency, items_amount=items,
                          discount=0, tax=0, shipping=shipping, total=charged)


class RazorpayAdapter:
    name = "razorpay"

    def __init__(self, http: httpx.AsyncClient | None = None, timeout: float = 15.0):
        self._http, self._timeout = http, timeout

    def check_keys(self, conn: Connection, *, for_checkout: bool = True) -> list[str]:
        """Key problems, checked locally. The key id says the mode (rzp_test_ / rzp_live_)."""
        want = "rzp_live_" if conn.mode == "live" else "rzp_test_"
        problems = []
        if not conn.key_id.startswith(want):
            problems.append(f"The key id must be a {conn.mode} key ({want}…)")
        if not conn.secret_key:
            problems.append("Add the key secret")
        elif conn.secret_key.startswith("rzp_"):
            problems.append("The key secret isn't the key id: copy the secret shown next to it")
        if not conn.webhook_secret and for_checkout:
            problems.append("Add the webhook secret")
        return problems

    def validate_config(self, config: ProviderConfig, currency: str) -> list[str]:
        problems = []
        if currency.upper() not in CURRENCIES:
            problems.append(f"Razorpay checkout here takes {', '.join(CURRENCIES)} only, not {currency.upper()}")
        if config.tax_mode == "provider":
            problems.append("Razorpay doesn't calculate tax: use tax included in prices, or no tax")
        if config.shipping_mode != "none":
            problems.append("Razorpay Payment Links don't collect a shipping address: use no shipping "
                            "(digital goods or pickup) until the application collects addresses itself")
        return problems

    async def verify_keys(self, conn: Connection) -> list[str]:
        """Look up links by a reference no link has: a read that creates nothing."""
        status, body = await self._call("GET", "/payment_links?reference_id=ca-key-check", conn)
        if status < 400:
            if isinstance(body, dict) and isinstance(body.get("payment_links"), list):
                return []
            raise OutcomeUnknown(f"Razorpay's answer to the key check wasn't a link list ({status})")
        if status == 401:
            return ["Razorpay didn't accept the key id and secret"]
        return [_error(body) or f"Razorpay refused the key check ({status})"]

    async def create_checkout(self, snapshot: Snapshot, conn: Connection, idempotency_key: str) -> SessionOpen:
        body = link_request(snapshot, conn, idempotency_key)
        status, data = await self._call("POST", "/payment_links", conn, body)
        if status < 300:
            return self._opened(data, body)
        message = _error(data)
        if status == 400 and _is_reused_reference(message):
            return await self._recover(body, conn)
        if "in progress" in message.lower():
            raise OutcomeUnknown(f"Razorpay is busy with this link: {message}")
        if status == 401:
            raise DefiniteFailure("Razorpay didn't accept the key id and secret")
        raise DefiniteFailure(message or f"Razorpay refused the request ({status})")

    async def _recover(self, body: dict, conn: Connection) -> SessionOpen:
        """The reference was used: return that link only if it is this snapshot's link."""
        ref = body["reference_id"]
        status, data = await self._call("GET", f"/payment_links?reference_id={quote(ref, safe='')}", conn)
        links = data.get("payment_links") if status < 400 and isinstance(data, dict) else None
        if not isinstance(links, list):
            raise OutcomeUnknown(f"Couldn't look up the link for this reference ({status})")
        found = [link for link in links if isinstance(link, dict) and link.get("reference_id") == ref]
        if len(found) != 1:
            raise OutcomeUnknown(f"Expected one link for this reference, found {len(found)}")
        link = found[0]
        notes = link.get("notes") if isinstance(link.get("notes"), dict) else {}
        want = body["notes"]
        same = (_int(link.get("amount")) == body["amount"]
                and str(link.get("currency", "")).upper() == body["currency"]
                and notes.get("request_hash") == want["request_hash"]
                and all(str(notes.get(k) or "") == str(want.get(k) or "")
                        for k in ("order_id", "attempt_id", "cart_id", "items_amount", "shipping"))
                and link.get("callback_url") in (None, body["callback_url"]))
        if not same:
            raise OutcomeUnknown("A link with this reference exists but wasn't made from this request")
        state = link.get("status")
        if state in ("cancelled", "expired"):
            raise DefiniteFailure(f"This attempt's payment link is {state}; start a new attempt")
        if state not in ("created", "paid"):
            raise OutcomeUnknown(f"This attempt's payment link is {state or 'in an unknown state'}")
        return self._opened(link, body)

    def _opened(self, data, body: dict) -> SessionOpen:
        if not isinstance(data, dict) or not data.get("id") or not data.get("short_url"):
            raise OutcomeUnknown("Razorpay's answer had no payment link")
        if data.get("reference_id") not in (None, body["reference_id"]):
            raise OutcomeUnknown("Razorpay answered with another reference's link")
        when = _int(data.get("expire_by")) or body["expire_by"]
        return SessionOpen(session_id=str(data["id"]), url=str(data["short_url"]),
                           expires_at=datetime.fromtimestamp(when, timezone.utc))

    async def close_checkout(self, session_id: str, conn: Connection) -> Closed:
        """Cancel the link; when Razorpay won't (paid, expired, busy), read its state."""
        path = f"/payment_links/{quote(session_id, safe='')}"
        status, data = await self._call("POST", f"{path}/cancel", conn, {})
        if status < 300 and isinstance(data, dict) and data.get("status") == "cancelled":
            return "expired"
        status, data = await self._call("GET", path, conn)
        if status >= 400 or not isinstance(data, dict):
            raise OutcomeUnknown(f"Razorpay couldn't read the payment link ({status})")
        state = data.get("status")
        if state == "paid":
            return "complete"
        if state in ("cancelled", "expired"):
            return "expired"
        raise OutcomeUnknown(f"The payment link is still {state or 'in an unknown state'}")

    async def _call(self, method: str, path: str, conn: Connection, json_body: dict | None = None):
        """One API call; no answer, 5xx, 429 or a body that isn't JSON is OutcomeUnknown."""
        try:
            client = self._http or httpx.AsyncClient(timeout=self._timeout)
            try:
                res = await client.request(method, f"{API}{path}", auth=(conn.key_id, conn.secret_key),
                                           json=json_body)
            finally:
                if self._http is None:
                    await client.aclose()
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise OutcomeUnknown(f"No answer from Razorpay ({type(exc).__name__})") from None
        if res.status_code >= 500 or res.status_code == 429:
            raise OutcomeUnknown(f"Razorpay answered {res.status_code}")
        try:
            return res.status_code, res.json()
        except ValueError:
            raise OutcomeUnknown("Razorpay's answer wasn't JSON") from None

    def parse_webhook(self, raw_body: bytes, headers: dict[str, str], conn: Connection) -> ProviderEvent:
        verify_signature(raw_body, headers.get("x-razorpay-signature", ""), conn.webhook_secret)
        try:
            event = json.loads(raw_body)
        except ValueError:
            raise InvalidEvent("Not JSON") from None
        if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
            raise InvalidEvent("Not a Razorpay event")
        payload, etype = event["payload"], str(event.get("event", ""))
        # The signature ties the event to this account's webhook. The key the order was made with shows
        # its mode; it may be an older key of the same account (keys rotate), so only its mode is checked.
        key = str(_entity(payload, "order").get("public_key") or "")
        if key and not key.startswith("rzp_live_" if conn.mode == "live" else "rzp_test_"):
            raise InvalidEvent("The event is for the other mode (test or live) than this connection")
        account = str(event.get("account_id") or "")
        eid = headers.get("x-razorpay-event-id") or "rzp-" + hashlib.sha256(raw_body).hexdigest()[:32]
        link, payment = _entity(payload, "payment_link"), _entity(payload, "payment")
        if etype == "payment_link.paid":
            return ProviderEvent(event_id=eid, kind="paid", session_id=str(link.get("id", "")),
                                 payment_ref=str(payment.get("id", "")), totals=_totals(link, payment),
                                 raw_type=etype, extra={**_ids(link), "account_id": account})
        if etype in ("payment_link.expired", "payment_link.cancelled"):
            return ProviderEvent(event_id=eid, kind="expired", session_id=str(link.get("id", "")),
                                 raw_type=etype, extra={**_ids(link), "account_id": account})
        if etype == "refund.processed":
            refund = _entity(payload, "refund")
            paid, refunded = _int(payment.get("amount")) or 0, _int(payment.get("amount_refunded")) or 0
            if paid <= 0 or refunded <= 0:      # can't tell full from partial: record it, change nothing
                return ProviderEvent(event_id=eid, kind="ignored", raw_type=etype,
                                     extra={"reason": "refund event without the payment's amounts"})
            return ProviderEvent(event_id=eid, kind="refunded" if refunded >= paid else "partially_refunded",
                                 payment_ref=str(payment.get("id") or refund.get("payment_id") or ""), raw_type=etype,
                                 extra={"account_id": account, "amount_refunded": refunded, "payment_amount": paid,
                                        "refund_id": str(refund.get("id", "")),
                                        "refund_amount": _int(refund.get("amount")) or 0})
        # payment.failed (the link stays payable), payment_link.partially_paid (partial payments are off),
        # refund.created / refund.failed and anything else: recorded, no state change.
        return ProviderEvent(event_id=eid, kind="ignored", raw_type=etype)
