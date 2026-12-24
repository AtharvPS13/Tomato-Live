"""Trusted operator only. Send one signed payment to a local test API."""

import argparse
import hashlib
import hmac
import json
import os
import ssl
import time
from uuid import UUID, uuid4

import httpx


def pay(order: UUID, amount: int, origin: str, ca: str | None = None) -> None:
    if amount <= 0:
        raise ValueError("Use a positive amount in paise")
    api = httpx.URL(origin)
    if (
        api.host not in {"localhost", "127.0.0.1", "::1"}
        or api.scheme not in {"http", "https"}
        or api.netloc.decode() != origin.removeprefix(f"{api.scheme}://")
        or api.userinfo
    ):
        raise ValueError("Use a loopback API origin")
    body = json.dumps(
        {
            "id": f"test_{uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": str(order), "amount": amount},
        },
        separators=(",", ":"),
    ).encode()
    stamp = str(int(time.time()))
    secret = os.environ["WEBHOOK_SECRET"].encode()
    if not secret.strip():
        raise ValueError("Supply the private test webhook key")
    mac = hmac.new(secret, stamp.encode() + b"." + body, hashlib.sha256)
    with httpx.Client(trust_env=False, verify=ssl.create_default_context(cafile=ca)) as client:
        result = client.post(
            f"{origin}/api/payments/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": f"t={stamp},v1={mac.hexdigest()}",
            },
        )
        if result.status_code != 200:
            raise SystemExit(f"Payment HTTP {result.status_code}. Check the order before retrying.")
        row = result.json()
        if row["id"] != str(order) or row["payment_status"] != "PAID" or row["total"] != amount:
            raise SystemExit("Unexpected receipt")
    print("Verified PAID")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("order", type=UUID)
    parser.add_argument("--amount", type=int, default=12900)
    parser.add_argument("--origin", default="http://localhost:8080")
    parser.add_argument("--ca")
    args = parser.parse_args()
    pay(args.order, args.amount, args.origin, args.ca)
