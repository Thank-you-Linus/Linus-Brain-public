"""
The cloud target embedded in the integration (TK-194).

The project address and its publishable key ship with the integration: nothing
is typed at install. The key is public by design (Supabase "publishable" key,
or legacy "anon" JWT): it opens nothing by itself, row level security and the
anonymous session of each home do. A secret key (`sb_secret_...`, or a JWT
whose role is service_role) must never be embedded: it bypasses row level
security for every home.

test_public_key_is_set fails while SUPABASE_PUBLIC_KEY is empty: an empty key
makes every anonymous signup fail, so a release without it must not pass CI.
"""

import base64
import json

from ..const import SUPABASE_PUBLIC_KEY, SUPABASE_URL


def _jwt_role(token: str) -> str | None:
    """Return the `role` claim of a JWT, or None if it is not a JWT."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload)).get("role")
    except (ValueError, AttributeError):
        return None


def test_project_url_is_the_production_project():
    assert SUPABASE_URL == "https://jbagujmkoyprneyevgqh.supabase.co"


def test_public_key_is_set():
    """Paste the publishable key of jbagujmkoyprneyevgqh in const.py."""
    assert SUPABASE_PUBLIC_KEY, "const.SUPABASE_PUBLIC_KEY is empty"


def test_public_key_is_never_a_secret_key():
    key = SUPABASE_PUBLIC_KEY
    assert not key.startswith("sb_secret_")
    if key.startswith("eyJ"):
        assert _jwt_role(key) == "anon"
    elif key:
        assert key.startswith("sb_publishable_")


def test_role_reader_spots_a_service_role_jwt():
    """The guard above reads the role it must refuse (negative case)."""

    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    token = f"{part({'alg': 'HS256'})}.{part({'role': 'service_role'})}.sig"
    assert _jwt_role(token) == "service_role"
    assert _jwt_role("sb_publishable_abc") is None
