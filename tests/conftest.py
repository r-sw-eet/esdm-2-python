"""Fixtures shared by the test files, and the clean-up of the per-run databases."""

import support

pytest_plugins = ["support_b"]


def pytest_sessionfinish(session, exitstatus) -> None:
    support.drop_created()
