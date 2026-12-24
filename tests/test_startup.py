"""Exercise the release entry points in clean interpreters, before any test imports."""

import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("entry", "excluded"),
    [
        ("import tomato.worker", "fastapi"),
        ("from tomato.api import create_app; create_app()", "google.genai"),
    ],
)
def test_cold_imports(entry: str, excluded: str) -> None:
    subprocess.run(
        [sys.executable, "-c", f"import sys; {entry}; assert {excluded!r} not in sys.modules"],
        check=True,
        timeout=30,
        env=os.environ | {"POSTGRES_PASSWORD": "unused", "GEMINI_API_KEY": ""},
    )
