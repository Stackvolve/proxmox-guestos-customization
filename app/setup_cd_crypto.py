"""Encrypt setup-CD files and carry the one-time key in SMBIOS sku.

The ISO then holds ciphertext. Windows reads the key from the SMBIOS SKU
(BIOS registry SystemSKU, then WMI SKUNumber), so the key never sits on the CD.
"""
from __future__ import annotations

import base64
import hmac
import secrets

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC = b'GOS1'
_IV = 16
_MAC = 32
SKU_MAX = 64


def new_key():
    """32-byte key as unpadded Base64, short enough for the SMBIOS SKU field."""
    text = base64.b64encode(secrets.token_bytes(32)).decode('ascii').rstrip('=')
    if len(text) > SKU_MAX:
        raise ValueError('setup CD key does not fit in the SMBIOS SKU field')
    return text


def key_bytes(text):
    raw = base64.b64decode(text + '=' * (-len(text) % 4))
    if len(raw) != 32:
        raise ValueError('setup CD key is not 32 bytes')
    return raw


def encrypt(key_text, raw):
    """``GOS1 || iv || ciphertext || hmac``."""
    key = key_bytes(key_text)
    iv = secrets.token_bytes(_IV)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    mac = hmac.digest(key, iv + ciphertext, 'sha256')
    return MAGIC + iv + ciphertext + mac


def decrypt(key_text, blob):
    key = key_bytes(key_text)
    if len(blob) < len(MAGIC) + _IV + _MAC or not blob.startswith(MAGIC):
        raise ValueError('setup CD file is not encrypted')
    iv = blob[len(MAGIC):len(MAGIC) + _IV]
    mac = blob[-_MAC:]
    ciphertext = blob[len(MAGIC) + _IV:-_MAC]
    expect = hmac.digest(key, iv + ciphertext, 'sha256')
    if not hmac.compare_digest(mac, expect):
        raise ValueError('setup CD file MAC check failed')
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def parse_smbios1(raw):
    """Parse a Proxmox ``smbios1`` option into a dict."""
    fields = {}
    for part in str(raw or '').split(','):
        if not part or '=' not in part:
            continue
        name, value = part.split('=', 1)
        fields[name.strip()] = value.strip()
    return fields


def format_smbios1(fields):
    order = ('uuid', 'base64', 'manufacturer', 'product', 'version', 'serial', 'sku', 'family')
    parts = [f'{name}={fields[name]}' for name in order if fields.get(name)]
    extra = [f'{name}={value}' for name, value in fields.items() if name not in order and value]
    return ','.join(parts + extra)


def smbios1_with_sku(current, sku_text):
    """Keep every existing field, including uuid, and set sku to ``sku_text``."""
    fields = parse_smbios1(current)
    stored = sku_text
    if str(fields.get('base64') or '') in ('1', 'true', 'True'):
        stored = base64.b64encode(sku_text.encode('ascii')).decode('ascii')
    fields['sku'] = stored
    return format_smbios1(fields)


def smbios1_without_sku(current):
    fields = parse_smbios1(current)
    fields.pop('sku', None)
    return format_smbios1(fields)
