"""outrigger is the generic part: it imports nothing from the product that uses it, and names no product."""
import re
from pathlib import Path

import outrigger

PKG = Path(outrigger.__file__).resolve().parent
PRODUCT = "unb" + "xd"  # spelled apart so this file does not name it either


def test_outrigger_does_not_import_its_product():
    pattern = re.compile(rf"^\s*(from|import)\s+{PRODUCT}\w*\b", re.M)
    found = [str(p.relative_to(PKG)) for p in PKG.rglob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
    assert found == []


def test_outrigger_names_no_product():
    found = [str(p.relative_to(PKG)) for p in PKG.rglob("*.py") if PRODUCT in p.read_text(encoding="utf-8").lower()]
    assert found == []
