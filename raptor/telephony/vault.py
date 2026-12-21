"""vault.py: the provider keys, encrypted. Own secret (TELEPHONY_KEY_ENCRYPTION_SECRET) so a leak of the email or WhatsApp key does not expose them.
Unlike the older vaults this does NOT stop the server from starting when the secret is missing: the phone provider feature simply reports that it is not set up."""
import hashlib
import hmac
import json
import os

from cryptography.fernet import Fernet, InvalidToken


def _secret() -> str:
    return os.environ.get('TELEPHONY_KEY_ENCRYPTION_SECRET', '').strip()


def configured() -> bool:
    try:
        Fernet(_secret().encode())
        return True
    except Exception:
        return False


def encrypt(credentials: dict) -> str:
    return Fernet(_secret().encode()).encrypt(json.dumps(credentials).encode()).decode()


def decrypt(token: str) -> dict:
    try:
        return json.loads(Fernet(_secret().encode()).decrypt(token.encode()).decode())
    except (InvalidToken, ValueError):
        raise ValueError("The stored provider keys could not be read. Save the connection again.")


def hook_token(connection_id: str) -> str:
    """The secret part of a connection's webhook address, derived from the server secret so the address can be shown again at any time
    and nothing needs to be stored to check it."""
    return hmac.new(_secret().encode(), f"hook:{connection_id}".encode(), hashlib.sha256).hexdigest()[:40]


def check_hook_token(connection_id: str, token: str) -> bool:
    return bool(token) and hmac.compare_digest(hook_token(connection_id), token)
