"""Test-only credential encoder.

Uses the synthetic key from
``COSMOS_DIGIFAC_PASSWORD_KEY`` (set by conftest), never DigiFAC's real key.
"""
import base64
import os

from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives.ciphers import Cipher, modes
from cryptography.hazmat.primitives.padding import PKCS7


def encode(plain: str, key: str = None) -> str:
    key_bytes = (key if key is not None else os.environ["COSMOS_DIGIFAC_PASSWORD_KEY"]).encode("utf-8")
    if len(key_bytes) == 16:
        key_bytes += key_bytes[:8]  # two-key 3DES, same as .NET TripleDESCryptoServiceProvider
    padder = PKCS7(64).padder()
    data = padder.update(plain.encode("utf-8")) + padder.finalize()
    enc = Cipher(TripleDES(key_bytes), modes.ECB()).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode("ascii")
