"""No test uses the channels, keys or settings of the shell it was started in: a faked failure
sends an alert, and unless the test replaces the sender a real channel would get it. Nor does
any start with the reads another test counted."""

import os

import pytest
from endgame import read_sizes
from fieldkit import testing

offline = pytest.fixture(autouse=True)(testing.offline)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    read_sizes.reset()
    for name in [
        n for n in os.environ if n.startswith(("ENDGAME_", "APPRISE_", "APNS_", "APP_VERSION"))
    ]:
        if name != "ENDGAME_WRITE_FIXTURES":  # how test_phone.py is told to write its fixtures
            monkeypatch.delenv(name)
