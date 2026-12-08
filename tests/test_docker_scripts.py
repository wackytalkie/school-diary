"""The production image must contain every scripts/ module that the demo seed imports."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_seed_demo_imports_are_in_the_image():
    seed = (ROOT / "scripts" / "seed_demo.py").read_text()
    needed = {"seed_demo"} | set(re.findall(r"^from scripts\.(\w+) import", seed, re.M))
    dockerfile = (ROOT / "Dockerfile").read_text()
    ignore = (ROOT / ".dockerignore").read_text().splitlines()
    for name in needed:
        assert f"scripts/{name}.py" in dockerfile, f"Dockerfile does not COPY scripts/{name}.py"
        assert f"!scripts/{name}.py" in ignore, f".dockerignore excludes scripts/{name}.py"
