import pytest


@pytest.fixture(autouse=True)
def explicit_demo_mode(monkeypatch):
    """Legacy demo API test fixtures opt in to the server's demo workflow."""
    monkeypatch.setenv("OPERATING_MODE", "DEMO")
