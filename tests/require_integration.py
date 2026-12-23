"""Load with -p tests.require_integration for mandatory PostGIS coverage."""

import os
from collections.abc import Generator

import pytest


def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get("RUN_INTEGRATION") != "1":
        raise pytest.UsageError("Required integration tests need RUN_INTEGRATION=1")


def pytest_collectreport(report: pytest.CollectReport) -> None:
    # A module-level skip hides its marks and could leave other integration tests green.
    if report.skipped:
        pytest.exit(f"Skipped test collection: {report.nodeid}", returncode=1)


def pytest_collection_finish(session: pytest.Session) -> None:
    if not any(item.get_closest_marker("integration") for item in session.items):
        raise pytest.UsageError("No required integration tests selected")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.skipped and item.get_closest_marker("integration"):
        if hasattr(report, "wasxfail"):
            del report.wasxfail
        report.outcome = "failed"
        report.longrepr = (
            f"Required integration test skipped during {report.when}: {report.longrepr}"
        )
    return report
