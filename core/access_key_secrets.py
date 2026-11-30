"""Recoverable client credentials encrypted with a separate, local key file."""

import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from core import storage


def _cipher(*, create: bool = False) -> Fernet:
    key_file = storage.DATA_DIR / "access_keys.key"
    try:
        key = key_file.read_bytes()
    except FileNotFoundError:
        if not create or any(item.get("encrypted_key") for item in storage.load_access_keys()):
            # Never replace a missing key while the database still contains ciphertext.
            raise
        storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=".access-keys-", dir=storage.DATA_DIR)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(Fernet.generate_key())
                output.flush()
                os.fsync(output.fileno())
            try:
                # Publish only a complete file, without replacing another worker's key.
                os.link(temporary, key_file)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
        key = key_file.read_bytes()
    return Fernet(key)


def encrypt_access_key(value: str) -> str:
    return _cipher(create=True).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_access_key(value: str) -> str:
    return _cipher().decrypt(value.encode("ascii")).decode("utf-8")
