# Changelog

All notable changes are listed here. Before 1.0, a minor release (0.x) may change the public interface.

## [Unreleased]

Contract changes for a second provider. Not released until that provider's adapter uses them.

- `PaymentAdapter.validate_config(config, currency)`: settings a provider can't honour, checked locally. Stripe supports them all.
- `PaymentAdapter.verify_keys(conn)`: the only network key check (async). `check_keys` stays local (format and mode). Stripe lists one Checkout Session and creates nothing.
- `Connection.key_id`: optional public key or account id, for providers that pair it with the secret key. Defaults to empty.
- `ProviderTotals` documents how adapters fill the breakdown when a provider reports only the charged amount.
- README: "Writing an adapter".

## [0.1.0] - 2027-01-01

First release, extracted from the [Intelligent Search Platform](https://github.com/intelligentplatforms/intelligent-search-platform), where this code ran as ISP's payment layer.

- Adapter contract: `PaymentAdapter` with `create_checkout`, `close_checkout`, `parse_webhook` and `check_keys`.
- `ProviderConfig`: frozen, tuple-based tax and shipping settings.
- `ProviderEvent` with a fixed set of kinds; `ProviderTotals`; `DefiniteFailure`, `OutcomeUnknown` and `InvalidEvent`.
- Stripe Checkout: idempotent sessions, expiry, webhook signature checks with a 5-minute tolerance, and a mode (test or live) check.
- Provider registry: `adapter()` and `register()`.
