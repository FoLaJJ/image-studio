"""Authenticated encryption for secrets stored in the local database."""
import base64
import os
from pathlib import Path
import stat

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


PREFIX = 'enc:v1:'
KEY_SIZE = 32
NONCE_SIZE = 12


class SecretBox:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.key = self.path.read_bytes()
            if len(self.key) != KEY_SIZE:
                raise RuntimeError(f'Invalid secret key file: {self.path}')
            if os.name == 'posix' and stat.S_IMODE(self.path.stat().st_mode) & 0o027:
                raise RuntimeError(f'Secret key file is too permissive: {self.path}')
        else:
            self.key = os.urandom(KEY_SIZE)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
            fd = os.open(self.path, flags, 0o600)
            try:
                remaining = memoryview(self.key)
                while remaining:
                    written = os.write(fd, remaining)
                    remaining = remaining[written:]
            finally:
                os.close(fd)
            os.chmod(self.path, 0o600)
        self.cipher = AESGCM(self.key)

    def encrypt(self, value):
        if value is None:
            return None
        if value.startswith(PREFIX):
            self.decrypt(value)
            return value
        nonce = os.urandom(NONCE_SIZE)
        encrypted = self.cipher.encrypt(nonce, value.encode('utf-8'), None)
        encoded = base64.urlsafe_b64encode(nonce + encrypted).decode('ascii')
        return PREFIX + encoded

    def decrypt(self, value):
        if value is None or not value.startswith(PREFIX):
            return value
        try:
            raw = base64.urlsafe_b64decode(value[len(PREFIX):].encode('ascii'))
            nonce, encrypted = raw[:NONCE_SIZE], raw[NONCE_SIZE:]
            return self.cipher.decrypt(nonce, encrypted, None).decode('utf-8')
        except (InvalidTag, ValueError, UnicodeError) as exc:
            raise RuntimeError('Stored secret cannot be decrypted') from exc
