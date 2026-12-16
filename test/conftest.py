"""Synthetic configuration only; never load development/production credentials."""
import os
from unittest.mock import patch

import pytest


_environment = patch.dict(os.environ, {
    "PYTHON_DOTENV_DISABLED": "1",
    "DATABASE_URL": os.getenv("TEST_DATABASE_URL") or "postgresql+psycopg://synthetic@127.0.0.1:1/nwas_test_offline",
    "DB_SSLMODE": "disable",
    "DRY_RUN": "true",
    "AUTOCAB_API_KEY": "SYNTHETIC", "HERE_API_KEY": "SYNTHETIC",
    "NWAS_USERNAME": "SYNTHETIC", "NWAS_PASSWORD": "SYNTHETIC",
    "CUSTOMER_ID": "1", "COMPANY_ID": "1", "EMAIL_PASSWORD": "",
})
_environment.start()


def pytest_unconfigure(config):
    _environment.stop()


@pytest.fixture(autouse=True)
def no_external_services(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Tests must mock external HTTP and email")
    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    monkeypatch.setattr("smtplib.SMTP_SSL", blocked)
