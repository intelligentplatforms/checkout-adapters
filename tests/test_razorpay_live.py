# Copyright 2026 Shekhar Maheshwari
# SPDX-License-Identifier: Apache-2.0
"""Real Razorpay test mode. Runs only with `-m live` and RAZORPAY_TEST_KEY_ID / RAZORPAY_TEST_KEY_SECRET set
to test-mode keys. Every link it makes is cancelled before the test ends. Razorpay allows about 30 test-mode
links per business, so this makes one."""
from __future__ import annotations

import os
import time
import uuid

import pytest

from checkout_adapters import Connection, ProviderConfig, RazorpayAdapter, Snapshot, SnapshotLine

pytestmark = pytest.mark.live


def _conn() -> Connection:
    return Connection(id="live-test", mode="test", config=ProviderConfig(tax_mode="included", shipping_mode="none"),
                      key_id=os.environ.get("RAZORPAY_TEST_KEY_ID", ""),
                      secret_key=os.environ.get("RAZORPAY_TEST_KEY_SECRET", ""), webhook_secret="unused")


async def test_razorpay_accepts_the_test_keys():
    assert await RazorpayAdapter().verify_keys(_conn()) == []


async def test_a_retry_with_the_same_key_returns_the_same_link_and_it_can_be_closed():
    rzp, conn = RazorpayAdapter(), _conn()
    order = f"LIVE-{uuid.uuid4().hex[:8]}"
    snap = Snapshot(order_id=order, attempt_id=f"{order}-a1", currency="INR", lines=[SnapshotLine("Live test item", 1, 100)],
                    success_url="https://example.com/ok", cancel_url="https://example.com/no",
                    expires_at=int(time.time()) + 40 * 60)
    key = f"live-{uuid.uuid4().hex[:30]}"
    first = await rzp.create_checkout(snap, conn, key)
    try:
        again = await rzp.create_checkout(snap, conn, key)        # reused reference: recovered, not a second link
        assert again.session_id == first.session_id and first.url.startswith("https://")
    finally:
        assert await rzp.close_checkout(first.session_id, conn) == "expired"
