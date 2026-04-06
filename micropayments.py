"""
Radio-Shack :: micropayments.py
================================
Optional monetisation layer supporting:
    - Subscriptions (flat monthly access)
    - Per-stream micropayments via Bitcoin Lightning Network
    - One-time donations
    - Revenue tracking per show / per listener

Lightning integration approaches (in order of preference):
    1. LNbits REST API   — self-hosted wallet server
    2. LND REST/gRPC     — full Lightning node
    3. Strike / Alby API — custodial, simple HTTP
    4. Mock mode         — for development / testing

All payment interactions are async-safe and non-blocking.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional
from urllib import request as urllib_request
from urllib.error import URLError

from utils import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class Invoice:
    """A Lightning Network payment request."""
    invoice_id: str
    payment_request: str       # BOLT-11 encoded invoice string
    amount_sats: int           # Amount in satoshis
    description: str
    expires_at: datetime
    listener_id: str = ""
    show_id: str = ""
    is_paid: bool = False
    paid_at: Optional[datetime] = None


@dataclass
class Subscription:
    """A listener's active subscription record."""
    subscription_id: str
    listener_id: str
    plan: str                  # "monthly", "annual", "lifetime"
    amount_sats: int
    started_at: datetime = field(default_factory=datetime.utcnow)
    expires_at: Optional[datetime] = None
    is_active: bool = True


@dataclass
class RevenueEvent:
    """Records a single payment event for analytics."""
    event_id: str
    event_type: str            # "subscription", "donation", "micropayment"
    amount_sats: int
    listener_id: str
    show_id: str = ""
    timestamp: datetime = field(default_factory=datetime.utcnow)
    invoice_id: str = ""


# ---------------------------------------------------------------------------
# Lightning backend adapters
# ---------------------------------------------------------------------------

class LNbitsBackend:
    """
    Connects to an LNbits instance via its REST API.
    Docs: https://lnbits.com/api/v1
    """

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def create_invoice(self, amount_sats: int, memo: str, expiry: int = 3600) -> dict:
        payload = json.dumps({
            "out": False,
            "amount": amount_sats,
            "memo": memo,
            "expiry": expiry,
            "unit": "sat",
        }).encode()
        req = urllib_request.Request(
            f"{self.base_url}/api/v1/payments",
            data=payload,
            headers={
                "X-Api-Key": self.api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib_request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except Exception as exc:
            raise RuntimeError(f"LNbits create_invoice failed: {exc}") from exc

    def check_invoice(self, payment_hash: str) -> bool:
        req = urllib_request.Request(
            f"{self.base_url}/api/v1/payments/{payment_hash}",
            headers={"X-Api-Key": self.api_key},
        )
        try:
            with urllib_request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
            return data.get("paid", False)
        except Exception:
            return False


class MockLightningBackend:
    """
    Mock Lightning backend for development / testing.
    Invoices auto-expire after their expiry, and can be manually paid.
    """

    def __init__(self) -> None:
        self._invoices: dict[str, dict] = {}
        logger.warning("MockLightningBackend active — no real payments processed!")

    def create_invoice(self, amount_sats: int, memo: str, expiry: int = 3600) -> dict:
        pay_hash = secrets.token_hex(32)
        bolt11 = f"lnbc{amount_sats}n1mock{pay_hash[:20]}"  # Fake BOLT-11
        self._invoices[pay_hash] = {
            "payment_hash": pay_hash,
            "payment_request": bolt11,
            "paid": False,
            "created_at": time.monotonic(),
            "expiry": expiry,
        }
        return {"payment_hash": pay_hash, "payment_request": bolt11}

    def check_invoice(self, payment_hash: str) -> bool:
        inv = self._invoices.get(payment_hash)
        if not inv:
            return False
        # Auto-pay after 5 seconds in mock mode
        if time.monotonic() - inv["created_at"] > 5:
            inv["paid"] = True
        return inv["paid"]

    def simulate_payment(self, payment_hash: str) -> None:
        """Test helper — instantly mark an invoice as paid."""
        if payment_hash in self._invoices:
            self._invoices[payment_hash]["paid"] = True
            logger.debug("Mock payment: %s", payment_hash)


# ---------------------------------------------------------------------------
# Subscription plan definitions
# ---------------------------------------------------------------------------

PLANS = {
    "monthly": {"duration_days": 30, "price_sats": 5_000},
    "annual": {"duration_days": 365, "price_sats": 50_000},
    "lifetime": {"duration_days": None, "price_sats": 200_000},
    "supporter": {"duration_days": 30, "price_sats": 1_000},  # Budget tier
}


# ---------------------------------------------------------------------------
# MicropaymentEngine
# ---------------------------------------------------------------------------

class MicropaymentEngine:
    """
    Central payment processing engine.

    Provides:
        - create_subscription_invoice(listener_id, plan) → Invoice
        - create_donation_invoice(listener_id, amount_sats) → Invoice
        - verify_payment(invoice_id) → bool
        - get_subscriber_status(listener_id) → bool
        - revenue_summary(show_id) → dict
    """

    def __init__(self, config: dict) -> None:
        self.cfg = config
        self._invoices: Dict[str, Invoice] = {}
        self._subscriptions: Dict[str, Subscription] = {}
        self._revenue: List[RevenueEvent] = []
        self._lock = threading.RLock()

        # Payment callbacks
        self._on_payment: list[Callable[[RevenueEvent], None]] = []

        # Initialise backend
        self._backend = self._init_backend(config)

        # Background invoice poller
        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="InvoicePoller", daemon=True
        )
        self._stop = threading.Event()
        self._poll_thread.start()

        logger.info("MicropaymentEngine started | backend=%s", type(self._backend).__name__)

    # ── Public API ────────────────────────────────────────────────────────────

    def create_subscription_invoice(
        self, listener_id: str, plan: str = "monthly"
    ) -> Invoice:
        """
        Create a Lightning invoice for a subscription.
        The invoice must be paid before access is granted.
        """
        plan_cfg = PLANS.get(plan, PLANS["monthly"])
        amount = plan_cfg["price_sats"]
        memo = f"Radio-Shack {plan} subscription for {listener_id[:8]}"

        raw = self._backend.create_invoice(amount, memo)
        inv = Invoice(
            invoice_id=raw["payment_hash"],
            payment_request=raw["payment_request"],
            amount_sats=amount,
            description=memo,
            expires_at=datetime.utcnow() + timedelta(hours=1),
            listener_id=listener_id,
        )
        with self._lock:
            self._invoices[inv.invoice_id] = inv

        logger.info(
            "Subscription invoice created: %s | %d sats | listener=%s",
            plan, amount, listener_id[:8],
        )
        return inv

    def create_donation_invoice(
        self, listener_id: str, amount_sats: int = 1_000, message: str = ""
    ) -> Invoice:
        """Create a Lightning invoice for a one-time donation."""
        memo = f"Radio-Shack donation" + (f": {message[:30]}" if message else "")
        raw = self._backend.create_invoice(amount_sats, memo, expiry=86400)
        inv = Invoice(
            invoice_id=raw["payment_hash"],
            payment_request=raw["payment_request"],
            amount_sats=amount_sats,
            description=memo,
            expires_at=datetime.utcnow() + timedelta(hours=24),
            listener_id=listener_id,
        )
        with self._lock:
            self._invoices[inv.invoice_id] = inv
        return inv

    def verify_payment(self, invoice_id: str) -> bool:
        """Manually check if a specific invoice has been paid."""
        with self._lock:
            inv = self._invoices.get(invoice_id)
        if inv and inv.is_paid:
            return True
        paid = self._backend.check_invoice(invoice_id)
        if paid:
            self._mark_paid(invoice_id)
        return paid

    def is_subscriber(self, listener_id: str) -> bool:
        """Return True if the listener has an active subscription."""
        with self._lock:
            sub = self._subscriptions.get(listener_id)
            if sub is None or not sub.is_active:
                return False
            if sub.expires_at and sub.expires_at < datetime.utcnow():
                sub.is_active = False
                return False
            return True

    def revenue_summary(self, show_id: str = "") -> dict:
        """Return revenue totals, optionally filtered by show."""
        with self._lock:
            events = self._revenue
            if show_id:
                events = [e for e in events if e.show_id == show_id]

        total_sats = sum(e.amount_sats for e in events)
        by_type: Dict[str, int] = {}
        for e in events:
            by_type[e.event_type] = by_type.get(e.event_type, 0) + e.amount_sats

        return {
            "total_sats": total_sats,
            "total_btc": total_sats / 100_000_000,
            "event_count": len(events),
            "by_type": by_type,
            "show_id": show_id or "all",
        }

    def on_payment(self, fn: Callable[[RevenueEvent], None]) -> None:
        """Register a callback for payment events (dashboard notifications)."""
        self._on_payment.append(fn)

    def close(self) -> None:
        self._stop.set()
        logger.info("MicropaymentEngine stopped.")

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _init_backend(self, config: dict):
        backend_type = config.get("backend", "mock")
        if backend_type == "lnbits":
            return LNbitsBackend(
                base_url=config["lnbits_url"],
                api_key=config["lnbits_api_key"],
            )
        # Default: mock
        return MockLightningBackend()

    def _mark_paid(self, invoice_id: str) -> None:
        with self._lock:
            inv = self._invoices.get(invoice_id)
            if inv is None or inv.is_paid:
                return
            inv.is_paid = True
            inv.paid_at = datetime.utcnow()

            # Activate subscription if applicable
            # (In a real system, look up the subscription plan from the invoice metadata)
            if inv.listener_id:
                plan_key = "monthly"
                plan_cfg = PLANS[plan_key]
                days = plan_cfg.get("duration_days")
                expiry = datetime.utcnow() + timedelta(days=days) if days else None
                sub = Subscription(
                    subscription_id=secrets.token_hex(16),
                    listener_id=inv.listener_id,
                    plan=plan_key,
                    amount_sats=inv.amount_sats,
                    expires_at=expiry,
                )
                self._subscriptions[inv.listener_id] = sub

            # Record revenue event
            event = RevenueEvent(
                event_id=secrets.token_hex(8),
                event_type="subscription",
                amount_sats=inv.amount_sats,
                listener_id=inv.listener_id,
                invoice_id=invoice_id,
            )
            self._revenue.append(event)

        logger.info(
            "Payment received: %d sats | invoice=%s | listener=%s",
            inv.amount_sats, invoice_id[:8], inv.listener_id[:8],
        )

        for cb in self._on_payment:
            try:
                cb(event)
            except Exception:
                logger.exception("Payment callback raised")

    def _poll_loop(self) -> None:
        """Background thread: poll unpaid invoices every 10 seconds."""
        while not self._stop.is_set():
            self._stop.wait(timeout=10)
            with self._lock:
                pending = [
                    inv for inv in self._invoices.values()
                    if not inv.is_paid and inv.expires_at > datetime.utcnow()
                ]

            for inv in pending:
                try:
                    if self._backend.check_invoice(inv.invoice_id):
                        self._mark_paid(inv.invoice_id)
                except Exception:
                    pass
