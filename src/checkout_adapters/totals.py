# Copyright 2026 Shekhar Maheshwari
# SPDX-License-Identifier: Apache-2.0
"""What a verified provider event says was charged. Checking it against an order is the application's job."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderTotals:
    """What a verified provider event says was charged, for one session (minor units).

    ``total`` is the amount charged. ``items_amount``, ``discount``, ``tax`` and ``shipping`` are the
    breakdown as the provider reports it. A provider that reports only the charged amount has its
    adapter fill the breakdown from the amounts it sent when it made the page, and only when they
    add up to the charged amount; otherwise the event carries no totals.
    """
    session_id: str
    currency: str
    items_amount: int
    discount: int
    tax: int
    shipping: int
    total: int
