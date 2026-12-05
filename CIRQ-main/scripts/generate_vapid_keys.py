#!/usr/bin/env python3
"""Make the key pair CIRQ needs for device notifications (Web Push).

Run once:   python scripts/generate_vapid_keys.py
Then add the three lines it prints as environment variables on your server (Render > Environment) and redeploy.
Keep the private key secret. Do NOT make a new pair later: every phone that turned notifications on would have to turn them on again.
"""
import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


key = ec.generate_private_key(ec.SECP256R1())
private = key.private_numbers().private_value.to_bytes(32, "big")
public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
print("VAPID_PUBLIC_KEY=" + b64url(public))
print("VAPID_PRIVATE_KEY=" + b64url(private))
print("VAPID_SUBJECT=mailto:you@yourdomain.com      # change to a real address you can receive mail at")
