"""Helpers for synthetic test data."""

import bcrypt


def hash_test_password(plain: str) -> str:
    """Use bcrypt with a low cost only for synthetic integration accounts."""
    from app.crypto import _truncate

    return bcrypt.hashpw(_truncate(plain), bcrypt.gensalt(rounds=4)).decode("ascii")
