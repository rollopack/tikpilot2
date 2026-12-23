"""Ensure synthetic integration credentials remain usable without production cost."""

import bcrypt

from tests.support import hash_test_password


def test_synthetic_password_hash_uses_bcrypt_and_rejects_wrong_password():
    hashed = hash_test_password("test-only-password")

    assert hashed.split("$")[2] == "04"
    assert bcrypt.checkpw(b"test-only-password", hashed.encode("ascii"))
    assert not bcrypt.checkpw(b"wrong-password", hashed.encode("ascii"))
