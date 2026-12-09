import hashlib
import hmac
import os
import time

from config import SECRET, SESSION_DAYS

ITERATIONS = 200_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return "pbkdf2${}${}${}".format(ITERATIONS, salt.hex(), digest.hex())


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt, digest = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calc.hex(), digest)


def make_session(user_id: int) -> str:
    expires = int(time.time()) + SESSION_DAYS * 86400
    payload = "{}.{}".format(user_id, expires)
    signature = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return "{}.{}".format(payload, signature)


def read_session(value: str):
    if not value:
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return None
    user_id, expires, signature = parts
    payload = "{}.{}".format(user_id, expires)
    expected = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        if int(expires) < time.time():
            return None
        return int(user_id)
    except ValueError:
        return None
