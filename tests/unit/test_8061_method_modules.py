"""Pylon reads `.Method` from every non-underscore file in methods/ and logs an error if absent."""
import ast
from pathlib import Path

import pytest

METHODS_DIR = Path(__file__).resolve().parents[2] / "methods"


@pytest.mark.unit
def test_every_loaded_method_module_defines_method_class():
    missing = [
        path.name for path in sorted(METHODS_DIR.glob("*.py"))
        if not path.name.startswith("_")
        and not any(
            isinstance(node, ast.ClassDef) and node.name == "Method"
            for node in ast.parse(path.read_text()).body
        )
    ]
    assert not missing, f"Prefix helper modules with '_' or add class Method: {missing}"
