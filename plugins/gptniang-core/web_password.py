"""Persistent local Web password verifier; never store the plaintext password."""
import hashlib
import json
import secrets
from pathlib import Path
from web_service_state import descriptor_path

ITERATIONS = 240_000


def password_path():
    return descriptor_path().with_name('password.json')


def set_password(password, path=None):
    if not isinstance(password, str) or not 1 <= len(password.encode('utf-8')) <= 128:
        raise ValueError('invalid_password')
    target = Path(path) if path is not None else password_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise ValueError('invalid_password_path')
    salt = secrets.token_bytes(32)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, ITERATIONS)
    data = {'version': 1, 'salt': salt.hex(), 'iterations': ITERATIONS, 'digest': digest.hex()}
    temporary = target.with_name(target.name + '.' + secrets.token_hex(8) + '.tmp')
    temporary.write_text(json.dumps(data), encoding='utf-8')
    temporary.replace(target)


def verify_password(password, path=None):
    if not isinstance(password, str):
        return False
    try:
        encoded = password.encode('utf-8')
    except UnicodeError:
        return False
    if not 1 <= len(encoded) <= 128:
        return False
    target = Path(path) if path is not None else password_path()
    try:
        if target.is_symlink() or target.stat().st_size > 1024:
            return False
        data = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return False
        if data.get('version') != 1 or data.get('iterations') != ITERATIONS:
            return False
        salt = bytes.fromhex(data['salt'])
        expected = bytes.fromhex(data['digest'])
        if len(salt) != 32 or len(expected) != 32:
            return False
        actual = hashlib.pbkdf2_hmac('sha256', encoded, salt, ITERATIONS)
        return secrets.compare_digest(actual, expected)
    except (OSError, ValueError, TypeError, KeyError):
        return False
