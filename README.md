# checkout-adapters

[![CI](https://github.com/intelligentplatforms/checkout-adapters/actions/workflows/ci.yml/badge.svg)](https://github.com/intelligentplatforms/checkout-adapters/actions/workflows/ci.yml)

Provider-neutral hosted checkout for Python applications.

| Provider | `adapter(...)` | Hosted page | Notes |
|---|---|---|---|
| Stripe | `"stripe"` | Stripe Checkout | Tax and shipping by Stripe, or fixed shipping |
| Razorpay | `"razorpay"` | Standard Payment Link: UPI, cards, netbanking, wallets | INR only; tax included in prices or none; no shipping (no address is collected) |

The library does four things:

- **Opens a hosted payment page** from an order snapshot. The same snapshot and idempotency key always produce the same request, so retrying after a timeout never creates a second payable page.
- **Closes a payment page** and reports how it ended (`expired` or `complete`).
- **Verifies webhooks** on the raw body and checks that the event's test or live mode matches the connection.
- **Checks settings and keys**: `check_keys` (format and mode) and `validate_config` (settings the provider can't honour) are local; `verify_keys` asks the provider whether it accepts the keys.
- **Returns one common result**, `ProviderEvent`: `paid`, `authorized`, `failed`, `expired`, `refunded`, `partially_refunded` or `ignored`, with the charged totals where the provider reports them.

Provider errors fall into two classes:

- **`DefiniteFailure`:** the provider refused the request, so no session exists.
- **`OutcomeUnknown`:** timeout, network error or 5xx. A session may exist, so retry with the same key.

## What it does not do

The library stores nothing. Your application owns:

- carts, orders and its database
- where provider keys are kept (the library receives them in a `Connection`)
- business rules such as stock handling, default currency, discounts or review
- when to retry or reconcile
- checking reported totals against your order

## Install

```bash
pip install checkout-adapters
```

It needs Python 3.12+. Its only dependency is `httpx`.

## Quick start

```python
from checkout_adapters import Connection, ProviderConfig, Snapshot, SnapshotLine, adapter

conn = Connection(
    id="shop-1", mode="test",
    config=ProviderConfig(tax_mode="none", shipping_mode="fixed", fixed_shipping=500, shipping_countries=("US",)),
    secret_key=load_secret("stripe_secret_key"),        # from your own secret store
    webhook_secret=load_secret("stripe_webhook_secret"),
)
snapshot = Snapshot(order_id="ORD-1", attempt_id="ORD-1-a1", currency="USD",
                    lines=[SnapshotLine("Mug", 2, 1250)],
                    success_url="https://shop.example/paid", cancel_url="https://shop.example/cart")

stripe = adapter("stripe")
page = await stripe.create_checkout(snapshot, conn, idempotency_key="ORD-1-a1")   # redirect the shopper to page.url

# In your webhook route, pass the raw body and lower-cased headers:
event = stripe.parse_webhook(raw_body, headers, conn)   # raises InvalidEvent if it isn't genuine
if event.kind == "paid":
    ...
```

`ProviderConfig` is frozen and stores sequences as tuples. If you keep it with an order, every retry sends the same request, even if the store's settings change later.

[`examples/standalone_app/app.py`](examples/standalone_app/app.py) is a complete offline run: it uses a mocked Stripe API and a locally signed webhook.

## Writing an adapter

An adapter is one module with a class that implements `PaymentAdapter` (see `base.py`); register an instance with `register()`. What each method must guarantee:

| Method | Calls the provider | Must guarantee |
|---|---|---|
| `create_checkout(snapshot, conn, key)` | yes | The same snapshot and key never make a second payable page: a retry returns the first page, or raises `OutcomeUnknown` if it can't be found and confirmed as that snapshot's page. `DefiniteFailure` only when the provider refused and no page exists. |
| `close_checkout(session_id, conn)` | yes | Returns `expired` only when the page can't be paid any more, `complete` when it was paid. Anything else (still open, payment in progress, no answer) raises `OutcomeUnknown`, so the application doesn't open a replacement. |
| `parse_webhook(raw_body, headers, conn)` | no | Verifies the signature on the raw body and the event's test or live mode, or raises `InvalidEvent`. Maps the event to one `EventKind`. A failed payment attempt on a page that can still be paid is `ignored`, not `failed`. Refunds are `refunded` only when the total refunded so far equals the amount paid. |
| `check_keys(conn)` | no | Format and mode problems with the saved keys. |
| `validate_config(config, currency)` | no | Every setting or currency the provider can't honour, so the application can hide checkout instead of failing at payment time. |
| `verify_keys(conn)` | yes | `[]` when the provider accepts the keys; `OutcomeUnknown` when there is no clear answer. Creates nothing. |

Reported totals go in `ProviderTotals`. If the provider reports only the charged amount, fill the breakdown from the amounts the adapter sent when it made the page, and only when they add up to the charged amount.

Each adapter needs offline tests with mocked HTTP and signed webhook samples; live tests are marked `live` and read test keys from the environment.

## Tests

```bash
uv run --with pytest --with pytest-asyncio pytest -q          # offline: mocked HTTP and signed fixtures
STRIPE_TEST_SECRET_KEY=sk_test_... uv run --with pytest --with pytest-asyncio pytest -q -m live
```

Live tests are excluded by default. They run only when you select them with `-m live` and set that provider's test-mode keys; without them they are skipped:

- Stripe: `STRIPE_TEST_SECRET_KEY` (`sk_test_…` or `rk_test_…`)
- Razorpay: `RAZORPAY_TEST_KEY_ID` (`rzp_test_…`) and `RAZORPAY_TEST_KEY_SECRET`. Test mode allows about 30 Payment Links per business; each run makes one.

Every page they open is closed before the test ends.

### Razorpay specifics

- The idempotency key is the link's `reference_id` (40 characters at most; longer keys are hashed). Razorpay refuses a reused reference, so a retry after a lost answer looks the link up by reference and returns it only if it was made from the same request: a fingerprint of the request and the snapshot's lines is kept in the link's notes, and amount, currency, ids and callback URL must match too.
- Webhooks carry no test/live flag. Use separate webhook secrets for test and live; when a payload names the key, its mode must match. The key itself isn't compared with the connection's, so links made before a key rotation still confirm. The event's `account_id` is in `extra` if you want to pin the account.
- A failed payment attempt leaves the link payable, so it is `ignored`; the link ends with `payment_link.expired` or `payment_link.cancelled`.
- Refunds come from `refund.processed` and are `refunded` once the payment's cumulative `amount_refunded` reaches its amount. `extra["amount_refunded"]` carries that figure, so keep the highest you have seen.
- Subscribe the webhook to `payment_link.paid`, `payment_link.expired`, `payment_link.cancelled` and `refund.processed`.
- UPI-only Payment Links (`upi_link`) need live keys and are not used; the standard link offers UPI alongside other methods.

## History

This code started as the payment layer of the [Intelligent Search Platform](https://github.com/intelligentplatforms/intelligent-search-platform). Its earlier history is in that repository, under `backend/src/isp/services/infra/payments/`.

## Status

Pre-1.0. The adapter interface may change in minor releases until it has been tried with more than one provider; the next minor release adds one. 1.0 will follow once the public API and its behaviour are stable and documented.

Apache-2.0.
