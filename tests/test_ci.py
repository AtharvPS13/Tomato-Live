"""Exercise pytest's real exit codes without connecting to a database."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("enabled", "case", "message"),
    [
        ("0", "disabled", "RUN_INTEGRATION=1"),
        ("1", "unit", "No required integration tests selected"),
        ("1", "collection", "Skipped test collection"),
        ("1", "xfail", "Required integration test skipped during call"),
        ("1", "setup", "Required integration test skipped during setup"),
        ("1", "call", "Required integration test skipped during call"),
        ("1", "pass", "1 passed"),
    ],
)
def test_integration_gate(tmp_path: Path, enabled: str, case: str, message: str) -> None:
    if case == "collection":
        (tmp_path / "test_also.py").write_text(
            "import pytest\n@pytest.mark.integration\ndef test_present(): pass\n"
        )
    sample = tmp_path / "test_sample.py"
    sample.write_text(
        f"""
import pytest

if {case!r} == 'collection':
    pytest.skip('module unavailable', allow_module_level=True)

@pytest.fixture
def check():
    if {case!r} == 'setup':
        pytest.skip('fixture unavailable')

{"@pytest.mark.integration" if case != "unit" else ""}
def test_sample(check):
    if {case!r} == 'call':
        pytest.skip('missing coverage')
    if {case!r} == 'xfail':
        pytest.xfail('not run')
"""
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.require_integration", str(tmp_path)],
        env=os.environ | {"RUN_INTEGRATION": enabled, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    output = result.stdout + result.stderr
    assert (result.returncode == 0) == (case == "pass"), output
    assert message in output, output
