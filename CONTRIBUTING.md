# Contributing

## Setup and tests

```bash
uv run --with pytest --with pytest-asyncio pytest -q        # offline; live tests are excluded
```

Live tests call a real provider sandbox. They run only with `-m live` and `STRIPE_TEST_SECRET_KEY` set to a Stripe **test-mode** key. Never commit keys.

## Rules for changes

- The library depends only on `httpx` and the standard library. `tests/test_boundary.py` enforces this.
- It stores nothing and knows nothing about carts, orders or databases. Those belong to the application.
- A change to Stripe request building must keep `tests/test_request_golden.py` passing. If a request is meant to change, update the fixture in the same pull request and explain why.
- Add a line to `CHANGELOG.md` for anything users would notice.

## A new provider

Add a module next to `stripe.py` that implements `PaymentAdapter`, map its statuses onto `ProviderEvent` kinds, and classify its errors as `DefiniteFailure` or `OutcomeUnknown`. Check the provider's real sandbox flow first. Interface changes are expected before 1.0 and go in a minor release.
