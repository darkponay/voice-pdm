"""Additional directories get random keys; in tests they get KEYS[0], KEYS[1]... in creation order,
so that tests can name them. tests/test_shared.py checks the real random keys."""

import itertools

import pytest
from ciscoapps_client import Settings

from ciscopdm import store as store_module

# Valid keys (12 characters of store.SHARED_ALPHABET, with a letter), in the order they are drawn.
KEYS = [f"sharedkey{a}{b}{c}" for a, b, c in itertools.product("abc", "defg", "23456789")]
K1, K2, K3 = KEYS[:3]

# CUCM as cisco-apps gives it to Cisco PDM, set up.
SHARED = Settings(version=1, publisher="cucm-pub.example.net", axl_version="15.0", api_user="cisco-apps-api",
                  password="Axl-Pa55word!")


@pytest.fixture(autouse=True)
def predictable_shared_keys(monkeypatch):
    drawn = iter(KEYS)
    monkeypatch.setattr(store_module, "new_shared_key", lambda: next(drawn))

