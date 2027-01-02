# Copyright 2026 Shekhar Maheshwari
# SPDX-License-Identifier: Apache-2.0
"""Live tests need two things: explicit selection (`-m live`; the default run excludes them) and
that provider's test-mode keys in the environment. Without the keys they are skipped, never failed.

  Stripe:   STRIPE_TEST_SECRET_KEY (sk_test_… or rk_test_…)
  Razorpay: RAZORPAY_TEST_KEY_ID (rzp_test_…) and RAZORPAY_TEST_KEY_SECRET
"""
from __future__ import annotations

import os

import pytest


def _stripe_ready() -> str:
    key = os.environ.get("STRIPE_TEST_SECRET_KEY", "")
    return "" if key.startswith(("sk_test_", "rk_test_")) else "needs STRIPE_TEST_SECRET_KEY (a Stripe test-mode key)"


def _razorpay_ready() -> str:
    key_id, secret = os.environ.get("RAZORPAY_TEST_KEY_ID", ""), os.environ.get("RAZORPAY_TEST_KEY_SECRET", "")
    if key_id.startswith("rzp_test_") and secret:
        return ""
    return "needs RAZORPAY_TEST_KEY_ID (rzp_test_…) and RAZORPAY_TEST_KEY_SECRET"


_READY = {"test_stripe_live.py": _stripe_ready, "test_standalone_app.py": _stripe_ready,
          "test_razorpay_live.py": _razorpay_ready}


def pytest_collection_modifyitems(config, items):
    for item in items:
        if "live" not in item.keywords:
            continue
        check = _READY.get(item.path.name)
        reason = check() if check else "live test for an unknown provider"
        if reason:
            item.add_marker(pytest.mark.skip(reason=reason))
