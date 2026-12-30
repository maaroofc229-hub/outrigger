"""outrigger is the generic part: it imports nothing from unbxdtools and names nothing Unbxd."""
import re
from pathlib import Path

import outrigger

PKG = Path(outrigger.__file__).resolve().parent


def test_outrigger_does_not_import_unbxdtools():
    pattern = re.compile(r"^\s*(from|import)\s+unbxdtools\b", re.M)
    found = [str(p.relative_to(PKG)) for p in PKG.rglob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
    assert found == []


def test_outrigger_names_nothing_unbxd():
    found = [str(p.relative_to(PKG)) for p in PKG.rglob("*.py") if "unbxd" in p.read_text(encoding="utf-8").lower()]
    assert found == []
