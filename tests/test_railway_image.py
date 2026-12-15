"""Guard: the Railway image must ship everything the Vultr image does, and rebuild when it changes."""
import fnmatch
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _copies(name):
    out = []
    for line in (ROOT / name).read_text().splitlines():
        parts = line.split()
        if parts and parts[0].upper() == "COPY":
            out.extend(parts[1:-1])
    return out


def test_railway_image_ships_every_vultr_source_and_the_data():
    railway = _copies("Dockerfile.railway")
    assert not set(_copies("Dockerfile")) - set(railway)
    assert "etf-dashboard/public/data/" in railway


def test_every_railway_copy_source_triggers_a_build():
    patterns = json.loads((ROOT / "railway.json").read_text())["build"]["watchPatterns"]
    for src in _copies("Dockerfile.railway"):
        probe = src + "x" if src.endswith("/") else src
        assert any(fnmatch.fnmatch(probe, p) for p in patterns), src
