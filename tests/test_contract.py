# Copyright 2026 Shekhar Maheshwari
# SPDX-License-Identifier: Apache-2.0
"""The adapter contract: every registered adapter has the whole interface, local checks stay local,
and Stripe's key check over the network is classified like its other calls."""
from __future__ import annotations

import inspect

import httpx
import pytest

import checkout_adapters
from checkout_adapters import Connection, OutcomeUnknown, PaymentAdapter, ProviderConfig, StripeAdapter

CFG = ProviderConfig(tax_mode="none", shipping_mode="none")
CONN = Connection(id="c1", mode="test", config=CFG, secret_key="sk_test_x", webhook_secret="whsec_abc")

SYNC = ("check_keys", "validate_config", "parse_webhook")
ASYNC = ("create_checkout", "close_checkout", "verify_keys")


def test_contract_lists_every_method():
    declared = {n for n, v in vars(PaymentAdapter).items() if inspect.isfunction(v) and not n.startswith("_")}
    assert declared == set(SYNC + ASYNC)


@pytest.mark.parametrize("name", sorted(checkout_adapters._ADAPTERS))
def test_every_registered_adapter_has_the_whole_interface(name):
    a = checkout_adapters.adapter(name)
    assert a.name == name
    for m in SYNC:
        assert callable(getattr(a, m)) and not inspect.iscoroutinefunction(getattr(a, m)), m
    for m in ASYNC:
        assert inspect.iscoroutinefunction(getattr(a, m)), m


def test_key_id_is_optional_and_existing_connections_still_work():
    assert CONN.key_id == ""
    positional = Connection("c1", "test", CFG, "sk_test_x", "whsec_abc")
    assert positional == CONN
    assert Connection(id="c1", mode="test", config=CFG, secret_key="s", webhook_secret="w", key_id="k").key_id == "k"


def _no_network(req: httpx.Request):
    raise AssertionError(f"local check called the provider: {req.method} {req.url}")


@pytest.mark.parametrize("tax", ["provider", "included", "none"])
@pytest.mark.parametrize("shipping", ["provider", "fixed", "none"])
def test_stripe_supports_every_mode_without_calling_stripe(tax, shipping):
    stripe = StripeAdapter(http=httpx.AsyncClient(transport=httpx.MockTransport(_no_network)))
    cfg = ProviderConfig(tax_mode=tax, shipping_mode=shipping, fixed_shipping=500 if shipping == "fixed" else 0)
    assert stripe.validate_config(cfg, "USD") == []
    assert stripe.check_keys(CONN) == []


def _stripe(handler) -> StripeAdapter:
    return StripeAdapter(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_verify_keys_reads_without_creating_anything():
    seen = []
    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.url.params.get("limit"), req.headers["Authorization"], req.content))
        return httpx.Response(200, json={"object": "list", "data": []})
    assert await _stripe(handler).verify_keys(CONN) == []
    assert seen == [("GET", "/v1/checkout/sessions", "1", "Bearer sk_test_x", b"")]


@pytest.mark.parametrize("status, body, says", [
    (401, {"error": {"message": "Invalid API Key provided"}}, "didn't accept the secret key"),
    (403, {"error": {"message": "This key lacks the checkout_session_read permission"}}, "checkout_session_read"),
    (400, {"error": {"message": "Something else"}}, "Something else"),
    (400, [], "refused the key check (400)"),
    (400, {"error": "not an object"}, "refused the key check (400)"),
])
async def test_verify_keys_reports_refusals(status, body, says):
    problems = await _stripe(lambda r: httpx.Response(status, json=body)).verify_keys(CONN)
    assert len(problems) == 1 and says in problems[0]


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(200, json={}),
    lambda r: httpx.Response(200, json=[]),
    lambda r: httpx.Response(200, json={"error": {"message": "Invalid API Key provided"}}),
    lambda r: httpx.Response(200, json={"object": "list"}),
    lambda r: httpx.Response(200, json={"object": "list", "data": {}}),
    lambda r: httpx.Response(200, json={"object": "checkout.session", "data": []}),
    lambda r: httpx.Response(302, headers={"Location": "https://example.com"}, json={}),
    lambda r: httpx.Response(500, json={}),
    lambda r: httpx.Response(429, json={}),
    lambda r: httpx.Response(200, content=b"<html>"),
    lambda r: (_ for _ in ()).throw(httpx.ConnectTimeout("slow")),
])
async def test_verify_keys_without_a_clear_answer_is_unknown(handler):
    with pytest.raises(OutcomeUnknown):
        await _stripe(handler).verify_keys(CONN)
