"""Encrypted setup-CD files and the SMBIOS sku key."""
import pytest

from app.setup_cd_crypto import (
    decrypt,
    encrypt,
    key_bytes,
    new_key,
    smbios1_with_sku,
    smbios1_without_sku,
)


def test_round_trip_and_wrong_key():
    key = new_key()
    blob = encrypt(key, b'Administrator password')
    assert b'Administrator password' not in blob
    assert decrypt(key, blob) == b'Administrator password'
    with pytest.raises(ValueError, match='MAC'):
        decrypt(new_key(), blob)


def test_key_fits_in_the_sku_field():
    key = new_key()
    assert len(key) <= 64
    assert len(key_bytes(key)) == 32


def test_smbios_keeps_uuid_and_clears_only_sku():
    current = 'uuid=11111111-1111-1111-1111-111111111111,serial=abc'
    armed = smbios1_with_sku(current, 'abc123')
    assert 'uuid=11111111-1111-1111-1111-111111111111' in armed
    assert 'serial=abc' in armed
    assert 'sku=abc123' in armed
    cleared = smbios1_without_sku(armed)
    assert 'sku=' not in cleared
    assert 'uuid=11111111-1111-1111-1111-111111111111' in cleared


def test_smbios_base64_mode_encodes_sku():
    armed = smbios1_with_sku('uuid=11111111-1111-1111-1111-111111111111,base64=1', 'abcd')
    assert 'base64=1' in armed
    assert 'sku=YWJjZA==' in armed
