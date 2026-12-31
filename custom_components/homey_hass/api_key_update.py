"""Keep an existing Homey install working when the API key is updated."""
from __future__ import annotations


def resolve_api_key_update(
    current_token: str,
    submitted_token: str,
    submitted_valid: bool,
) -> tuple[str, bool]:
    """Return the token to keep and whether the submitted key was accepted.

    A blank field keeps the current key. An invalid new key also keeps the
    current key, so a typo cannot break the existing install.
    """
    submitted = (submitted_token or "").strip()
    if not submitted:
        return current_token, True
    if not submitted_valid:
        return current_token, False
    return submitted, True
