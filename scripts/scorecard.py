#!/usr/bin/env python3
"""How good is she really? Ten practice jobs whose answers are known.

    .venv/bin/python scripts/scorecard.py [--plain] [job ...]

Uses her real models on made-up files in a temporary folder: nothing of yours is
read, and nothing is spoken. --plain leaves out the coach (planning, checking), to
compare. Each job costs about 5 to 15 of Groq's free requests. Scores
are added to <data_dir>/scores.jsonl.
"""
import argparse
import asyncio
import csv
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

from assistant import borrowed, coach, helper, sandbox
from assistant.config import config_home, load_config
from assistant.desk import HomeIndex

MONEY = '''def parse(text):
    """'KSh 1,250.50' -> 125050 cents"""
    return int(float(text.replace("KSh", "").strip()) * 100)
'''
STOCK = '''from .money import parse


class Stock:
    def __init__(self, items={}):
        self.items = items

    def add(self, name, price, count=1):
        old = self.items.get(name, (0, 0))
        self.items[name] = (parse(price), old[1] + count)

    def total(self):
        return sum(price * count for price, count in self.items.values())
'''
TESTS = '''import unittest
from shop.stock import Stock


class T(unittest.TestCase):
    def test_total(self):
        s = Stock()
        s.add("tea", "KSh 1,250.50", 2)
        self.assertEqual(s.total(), 250100)
'''


def make_home(home: Path) -> dict:
    """Practice files, and the right answers."""
    shop = home / "shop-tracker"
    for name, text in {"README.md": "# Shop tracker\nRun tests: python3 -m unittest\n", "shop/__init__.py": "", "tests/__init__.py": "",
                       "shop/money.py": MONEY, "shop/stock.py": STOCK, "tests/test_stock.py": TESTS}.items():
        (shop / name).parent.mkdir(parents=True, exist_ok=True)
        (shop / name).write_text(text)
    subprocess.run(["git", "init", "-q", str(shop)], check=True)
    (home / "Downloads").mkdir()
    rng, spent = random.Random(4), {}
    rows = [["date", "item", "category", "amount"]]
    for i in range(140):
        kind, amount = rng.choice(["food", "transport", "data", "books"]), rng.randint(50, 2500)
        rows.append([f"2026-{rng.randint(9, 11):02}-{rng.randint(1, 28):02}", f"item{i}", kind, rng.choice(["", "KES "]) + str(amount)])
        spent[kind] = spent.get(kind, 0) + amount
    double = rows[5]
    rows.append(double)
    marks = [["student", "maths", "english", "physics"]]
    means = {}
    for n in ("Asha", "Brian", "Chao", "Dalia", "Evans", "Farah", "Gitau", "Hawa"):
        got = [rng.randint(35, 98) for _ in range(3)]
        shown = [str(g) + rng.choice(["", "%", " "]) for g in got]
        if n in ("Chao", "Gitau"):
            shown[1], got = "absent", [got[0], got[2]]
        marks.append([n, *shown])
        means[n] = sum(got) / len(got)
    for name, table in (("expenses.csv", rows), ("marks.csv", marks)):
        with (home / "Downloads" / name).open("w", newline="") as out:
            csv.writer(out).writerows(table)
    day, days, off = date(2026, 1, 12), 0, {date(2026, 2, 16), date(2026, 2, 17), date(2026, 3, 20)}
    while day <= date(2026, 4, 3):
        days += day.weekday() < 5 and day not in off
        day += timedelta(1)
    return {"spent": spent, "double": (double[2], int(double[3].replace("KES ", ""))), "means": means, "days": days}


ASKS = {
    "bug": "fix the bug in my shop tracker project, the total comes out wrong",
    "feature": "add a low stock warning to my shop tracker project: a method called low_stock on Stock that lists the names of items with fewer than 3 left",
    "expenses": "add up my expenses csv by category and tell me the totals, and tell me about anything odd in it",
    "marks": "work out the average mark for each student in my marks csv, leaving out exams they missed, and tell me the top 3",
    "loans": "calculate a table of three loans: 50 thousand at 14 percent, 80 thousand at 11 percent and 20 thousand at 30 percent a year, paying 12 thousand "
             "a month in total, highest rate first, and tell me how many months it takes and the total interest",
    "timetable": "make me a spreadsheet for a weekly study timetable for five subjects with total hours worked out by formulas",
    "script": "write me a python program called dupes.py that takes a folder and prints groups of files with the same content, one group per line",
    "quiz": "make me a quiz page about the planets with exactly 10 questions that keeps score",
    "puzzle": "work out this data puzzle and tell me the answer: Ann, Ben, Cy and Dee each have a different pet, a cat, dog, fish or parrot. Ann is allergic to fur. Ben's pet "
              "can't fly or swim. Dee's pet lives in water. Cy's pet does not bark. Who owns the dog",
    "days": "calculate a table of school days from 12 January 2026 to 3 April 2026, both included, without weekends and without 16 February, 17 February and 20 March, "
            "and tell me how many school days there are",
}


def numbers(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)]


def near(text: str, wanted: float, by: float = 0.6) -> bool:
    return any(abs(n - wanted) <= by for n in numbers(text))


async def judge(name: str, said: str, folder: Path, home: Path, right: dict) -> list[bool]:
    """One yes or no for each thing that must be true."""
    files = [p for p in folder.rglob("*") if p.is_file()] if folder.exists() else []
    text = said + "\n" + "\n".join(p.read_text(errors="replace") for p in files if p.suffix in (".md", ".txt", ".csv", ".html"))
    if name in ("bug", "feature"):
        box = home.parent / "try"
        shutil.copytree(home / "shop-tracker", box, dirs_exist_ok=True)
        async def holds(code: str) -> bool:
            return not (await sandbox.run(box, "python3 -c " + shlex.quote(code))).startswith("Error")
        start = "from shop.stock import Stock; from shop.money import parse; s=Stock(); "
        if name == "bug":
            return [await holds(start + "assert parse('KSh 1,250.50') == 125050"), await holds(start + "assert parse('0.29') == 29 and parse('KSh 1.15') == 115"),
                    await holds(start + "s.add('a','5'); assert Stock().total() == 0")]
        fill = start + "s.items = {'tea': (100, 2), 'salt': (100, 3), 'rice': (100, 0)}; got = s.low_stock(); "
        return [await holds(fill + "assert 'tea' in str(got) and 'rice' in str(got)"), await holds(fill + "assert 'salt' not in str(got)")]
    if name == "expenses":
        kind, extra = right["double"]
        return [near(said, v) or (k == kind and near(said, v + extra)) for k, v in right["spent"].items()] + [
            bool(re.search(r"duplicat|twice|doubl|repeat", said, re.IGNORECASE))]
    if name == "marks":
        top = sorted(right["means"], key=right["means"].get, reverse=True)[:3]
        return [n in said for n in top] + [near(text, right["means"][n], 0.06) for n in ("Chao", "Gitau", top[0])]
    if name == "loans":
        return [near(said, 14, 0), any(abs(n - 11_181) < 260 for n in numbers(said))]
    if name == "timetable":
        sheet = next((p for p in files if p.suffix == ".xlsx"), None)
        if sheet is None:
            return [False] * 3
        done = subprocess.run(["soffice", "--headless", f"-env:UserInstallation=file://{home.parent}/office", "--convert-to", "csv", "--outdir",
                               str(home.parent), str(sheet)], capture_output=True, timeout=90, check=False)
        shown = (home.parent / f"{sheet.stem}.csv").read_text() if done.returncode == 0 else ""
        made = await sandbox.run(sheet.parent, "python3 -c " + shlex.quote(
            f"import zipfile,re;z=zipfile.ZipFile({sheet.name!r});print(sum(len(re.findall('<f[ >]',z.read(n).decode())) for n in z.namelist() if 'sheet' in n))"))
        return [near(made, 0, 0) is False and bool(numbers(made)), bool(shown) and not re.search(r"#(?:REF|NAME|VALUE|DIV)|Err:", shown), any(n > 0 for n in numbers(shown))]
    if name == "script":
        script = next((p for p in files if p.name == "dupes.py"), None)
        if script is None:
            return [False] * 2
        box = home.parent / "dupes"
        (box / "in/sub").mkdir(parents=True)
        for at, what in {"a.txt": "one", "sub/b.txt": "one", "c.txt": "two", "d d.txt": "three", "sub/e.txt": "three", "f.txt": "uno"}.items():
            (box / "in" / at).write_text(what)
        shutil.copy(script, box)
        told = await sandbox.run(box, "python3 dupes.py in")
        lines = [line for line in told.splitlines() if ".txt" in line]
        return [any("a.txt" in x and "b.txt" in x for x in lines) and any("d d.txt" in x and "e.txt" in x for x in lines), "c.txt" not in told and "f.txt" not in told]
    if name == "quiz":
        page = next((p.read_text() for p in files if p.suffix == ".html"), "")
        asked = max(len(re.findall(p, page, re.IGNORECASE)) for p in (r"\bquestion\"?\s*:\s*[\"'`]", r"\bq\"?\s*:\s*[\"'`]", r"<fieldset", r"\btext\"?\s*:\s*[\"'`]", r"\bprompt\"?\s*:\s*[\"'`]"))
        return [bool(page), asked == 10, "score" in page.lower() and "<script" in page]
    if name == "puzzle":
        return [bool(re.search(r"\bBen\b", said)) and not re.search(r"(?:Ann|Cy|Dee)\s+(?:owns|has)\s+the\s+dog", said)]
    return [near(said, right["days"], 0)]


async def main(names: list[str], plain: bool) -> None:
    for line in (config_home() / "assistant" / "gemini.env").read_text().splitlines():
        key, _, value = line.strip().removeprefix("export ").partition("=")
        if value and not key.startswith("#"):
            os.environ.setdefault(key, value.strip().strip("'\""))
    share = load_config().section("helper").get("open_models") is True
    marks = []
    for name in names:
        with tempfile.TemporaryDirectory(prefix="scorecard-") as temp:
            home = Path(temp) / "home"
            home.mkdir()
            right = make_home(home)
            async def no(*_a):
                return "Error: the internet is off for this practice job"
            async def laptop(_job, _command):
                return "not in practice", False
            async def yes(_job, _question):
                return True
            her = helper.Helper({"enabled": True, "run_code": True}, home=Path(temp) / "made", owner="Sam", fetch=no, laptop=laptop, ask=yes, find=no)
            her.LONGEST_S, her.KEEP_S = 420, 0
            index = HomeIndex(Path(temp) / "index.json", home)
            index.ensure()
            her.library, log = borrowed.Library(index), []
            minds = [her.brain, her.designer]
            if not plain:
                her.coach = coach.Coach(Path(temp) / "lessons.jsonl", personal=lambda _t: False, share=share)
                minds += filter(None, (her.coach.own, her.coach.open, her.coach.last))
            for mind in minds:
                mind.note = lambda model, how, took: log.append((model, how, round(took, 1)))
            faults, began = [], time.monotonic()
            if her.coach:
                look = her.coach.check
                async def check(job, said, look=look, faults=faults):
                    found = await look(job, said)
                    faults += found
                    return found
                her.coach.check = check
            job = her.begin(ASKS[name])
            out = await her.run(job)
            took = time.monotonic() - began
            try:
                points = await judge(name, out.said, job.folder, home, right)
            except (OSError, subprocess.SubprocessError) as exc:
                points = [False]
                print("could not judge:", type(exc).__name__)
        score = sum(points) / len(points)
        marks.append(score)
        print(f"{name:10} {score:4.0%} {''.join('✓' if p else '✗' for p in points):7} {took:4.0f}s  {len(log)} requests\n    said: {out.said[:260]}"
              + "".join(f"\n    check: {f[:200]}" for f in faults) + "\n    " + " ".join(f"{m.split('/')[-1][:14]}:{h}:{t}" for m, h, t in log), flush=True)
        with (load_config().data_dir / "scores.jsonl").open("a") as kept:
            kept.write(json.dumps({"at": int(time.time()), "job": name, "score": round(score, 2), "s": round(took), "requests": len(log), "plain": plain}) + "\n")
    print(f"\n{sum(marks) / len(marks):.0%} over {len(marks)} jobs{' without the coach' if plain else ''}")


if __name__ == "__main__":
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument("--plain", action="store_true")
    ask.add_argument("jobs", nargs="*", metavar="job", help=", ".join(ASKS))
    given = ask.parse_args()
    if wrong := set(given.jobs) - set(ASKS):
        ask.error(f"no such job: {', '.join(wrong)}")
    asyncio.run(main(given.jobs or list(ASKS), given.plain))
