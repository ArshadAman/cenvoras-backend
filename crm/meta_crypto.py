import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def _build_cipher() -> MultiFernet:
    """Build a MultiFernet cipher from META_TOKEN_ENCRYPTION_KEY (supports comma-separated rotation keys)."""
    raw_keys = os.environ.get('META_TOKEN_ENCRYPTION_KEY', '').strip()
    if raw_keys:
        keys = [k.strip().encode('utf-8') for k in raw_keys.split(',') if k.strip()]
        return MultiFernet([Fernet(k) for k in keys])

    # Allow deterministic fallback only in local dev / automated test environments.
    if getattr(settings, 'DEBUG', False) or getattr(settings, 'TESTING', False):
        derived = hashlib.sha256(settings.SECRET_KEY.encode('utf-8')).digest()
        return MultiFernet([Fernet(base64.urlsafe_b64encode(derived))])

    raise ImproperlyConfigured(
        'META_TOKEN_ENCRYPTION_KEY must be set in production to encrypt Meta access tokens.'
    )


def encrypt_meta_token(plaintext: str) -> str:
    """Encrypt a Meta access token for storage at rest."""
    if not plaintext:
        return ''
    return _build_cipher().encrypt(plaintext.encode('utf-8')).decode('utf-8')


def decrypt_meta_token(ciphertext: str) -> str:
    """Decrypt a stored Meta access token; raises ValueError if invalid/corrupted."""
    if not ciphertext:
        return ''
    try:
        return _build_cipher().decrypt(ciphertext.encode('utf-8')).decode('utf-8')
    except InvalidToken as exc:
        raise ValueError('Stored Meta access token could not be decrypted.') from exc
