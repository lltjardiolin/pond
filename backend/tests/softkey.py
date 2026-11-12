"""A software WebAuthn authenticator (P-256) producing real assertions, so step-up checks run unmodified."""
import hashlib
import json
import secrets

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url


class SoftKey:
    def __init__(self, rp_id: str, origin: str):
        self.rp_id, self.origin = rp_id, origin
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(16)
        self.count = 0
        nums = self.private.public_key().public_numbers()
        self.cose_public_key = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"),
                                            -3: nums.y.to_bytes(32, "big")})

    def assert_(self, options_json: str, *, user_verified: bool = True) -> dict:
        challenge = base64url_to_bytes(json.loads(options_json)["challenge"])
        self.count += 1
        flags = 0x01 | (0x04 if user_verified else 0)
        auth_data = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")
        client_data = json.dumps({"type": "webauthn.get", "challenge": bytes_to_base64url(challenge),
                                  "origin": self.origin, "crossOrigin": False}).encode()
        sig = self.private.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        cid = bytes_to_base64url(self.credential_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": bytes_to_base64url(client_data),
                             "authenticatorData": bytes_to_base64url(auth_data),
                             "signature": bytes_to_base64url(sig), "userHandle": None}}

    def register(self, options_json: str, *, user_verified: bool = True) -> dict:
        """A 'none'-attestation registration response for this key (what a phone's passkey sends on sign-up)."""
        challenge = base64url_to_bytes(json.loads(options_json)["challenge"])
        flags = 0x01 | (0x04 if user_verified else 0) | 0x40  # user present, verified, attested credential data
        attested = bytes(16) + len(self.credential_id).to_bytes(2, "big") + self.credential_id + self.cose_public_key
        auth_data = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big") + attested
        client_data = json.dumps({"type": "webauthn.create", "challenge": bytes_to_base64url(challenge),
                                  "origin": self.origin, "crossOrigin": False}).encode()
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        cid = bytes_to_base64url(self.credential_id)
        return {"id": cid, "rawId": cid, "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": bytes_to_base64url(client_data),
                             "attestationObject": bytes_to_base64url(attestation), "transports": ["internal"]}}
