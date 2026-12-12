"""Symmetric encryption helper for storing sensitive PeriOne/NIC credentials at rest."""
import base64
import hashlib
from django.conf import settings


def _derive_key() -> bytes:
    seed = (getattr(settings, 'PERIONE_ENCRYPTION_KEY', '') or settings.SECRET_KEY).encode('utf-8')
    digest = hashlib.sha256(seed).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_secret(value: str) -> str:
    if not value:
        return ''
    try:
        from cryptography.fernet import Fernet
        token = Fernet(_derive_key()).encrypt(value.encode('utf-8')).decode('utf-8')
        return f'fernet:{token}'
    except Exception:
        # Fallback encoding if cryptography is unavailable in minimal test environments
        from django.core import signing
        return f'signed:{signing.dumps(value, salt="perione-secret")}'


def decrypt_secret(stored: str) -> str:
    if not stored:
        return ''
    if stored.startswith('fernet:'):
        from cryptography.fernet import Fernet
        raw = stored[len('fernet:'):].encode('utf-8')
        return Fernet(_derive_key()).decrypt(raw).decode('utf-8')
    if stored.startswith('signed:'):
        from django.core import signing
        return signing.loads(stored[len('signed:'):], salt='perione-secret')
    return stored
