# Changelog

All notable changes are listed here. Before 1.0, a minor release (0.x) may change the public interface.

## [0.1.0] - 2027-01-01

First release, extracted from the [Intelligent Search Platform](https://github.com/intelligentplatforms/intelligent-search-platform), where this code ran as ISP's payment layer.

- Adapter contract: `PaymentAdapter` with `create_checkout`, `close_checkout`, `parse_webhook` and `check_keys`.
- `ProviderConfig`: frozen, tuple-based tax and shipping settings.
- `ProviderEvent` with a fixed set of kinds; `ProviderTotals`; `DefiniteFailure`, `OutcomeUnknown` and `InvalidEvent`.
- Stripe Checkout: idempotent sessions, expiry, webhook signature checks with a 5-minute tolerance, and a mode (test or live) check.
- Provider registry: `adapter()` and `register()`.
