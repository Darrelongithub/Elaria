"""Lay the Worker out the way Cloudflare's bundler needs it, in a build folder.

    python3 src/alive/cloudflare/bundle.py ~/.cache/elaria-cf/build [--d1 <database id>] [--guests-only]

The bundler only packs what sits beside the entry file, so this copies
`entry.py` and the `alive` package together. It copies nothing else, contacts
nothing, and never deploys; run `pywrangler dev` or `deploy` in the folder.
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
#: Laptop-side modules; the Worker imports none of them.
_LAPTOP_ONLY = {"__main__.py", "serve.py", "worker.py", "provision.py"}
_NO_DATABASE = "00000000-0000-0000-0000-000000000000"


def bundle(out: Path, database: str = "", guests_only: bool = False) -> Path:
    if database and not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", database):
        raise ValueError("that is not a D1 database id")
    code = out / "src"
    if code.exists():
        shutil.rmtree(code)
    (code / "alive").mkdir(parents=True)
    shutil.copy2(HERE / "entry.py", code)
    for file in sorted(HERE.parent.glob("*.py")):
        if file.name not in _LAPTOP_ONLY:
            shutil.copy2(file, code / "alive")
    shutil.copytree(HERE / "migrations", out / "migrations", dirs_exist_ok=True)
    shutil.copy2(HERE / "pyproject.toml", out)
    settings = (HERE / "wrangler.jsonc").read_text().replace('"main": "entry.py"', '"main": "src/entry.py"')
    if guests_only:         # nobody who texts is treated as the owner
        settings = settings.replace('"ALIVE_OWNER_TEXTS": "true"', '"ALIVE_OWNER_TEXTS": "false"')
    (out / "wrangler.jsonc").write_text(settings.replace(_NO_DATABASE, database or _NO_DATABASE))
    return out


if __name__ == "__main__":
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument("out", type=Path)
    ask.add_argument("--d1", default="")
    ask.add_argument("--guests-only", action="store_true")
    given = ask.parse_args()
    print(f"Ready in {bundle(given.out.expanduser(), given.d1, given.guests_only)}")
