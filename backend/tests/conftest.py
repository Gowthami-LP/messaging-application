from collections.abc import Mapping

import pytest


@pytest.fixture
def auth_headers():
    """Build the same bearer header from either a token or a token response."""

    def build(token: str | Mapping[str, str]) -> dict[str, str]:
        access_token = token["access_token"] if isinstance(token, Mapping) else token
        return {"Authorization": f"Bearer {access_token}"}

    return build
