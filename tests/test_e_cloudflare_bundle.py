"""The build folder holds everything the Worker imports, and nothing private."""
import ast
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "src/alive/cloudflare"
spec = importlib.util.spec_from_file_location("alive_bundle", HERE / "bundle.py")
made = importlib.util.module_from_spec(spec)
spec.loader.exec_module(made)


def test_every_import_the_worker_reaches_is_packed(tmp_path):
    code = made.bundle(tmp_path / "build") / "src"
    todo, seen = [code / "entry.py"], set()
    while todo:
        file = todo.pop()
        if file in seen:
            continue
        seen.add(file)
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, ast.ImportFrom):
                continue
            name = node.module or ""
            if node.level == 1:
                names = [name] if name else [a.name for a in node.names]
            elif name.startswith("alive."):
                names = [name.removeprefix("alive.")]
            else:
                continue
            for n in names:
                needed = code / "alive" / f"{n}.py"
                assert needed.exists(), f"{file.name} needs {n}"
                todo.append(needed)
    assert '"main": "src/entry.py"' in (tmp_path / "build/wrangler.jsonc").read_text()


def test_database_id_goes_in_and_rubbish_does_not(tmp_path):
    good = "12345678-1234-1234-1234-123456789abc"
    assert good in (made.bundle(tmp_path, good) / "wrangler.jsonc").read_text()
    with pytest.raises(ValueError):
        made.bundle(tmp_path, '"}, evil')
