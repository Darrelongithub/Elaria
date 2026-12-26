"""Executor (§3.7/§4) — the ONLY module allowed to move user files.

Phase 4. Every write passes the full safety spine, in this order:
  1. Root must be mode=live in config — the owner's explicit flip after
     shadow logs they agreed with (§4.3). Shadow roots are refused here,
     in code, not by convention.
  2. Halt flag checked BEFORE every single op (§4.4: one keypress,
     honoured within one file operation).
  3. File identity re-verified against the index (sha256/size/mtime):
     changed since indexing → refuse + report, never act (§4.1).
  4. Policy check (protected paths, never-overwrite, recent-guard §4.1).
  5. Blast-radius caps: max ops per run / per hour (§4.4).
  6. Write-ahead intent row → syscall → sha256 verify → commit (§4.2).
     A crash between intent and commit is recoverable: daemon startup
     already reports outstanding intents.

There is no `rm` in this module and no overwrite. Deletes (there are
none in filing) would be trash-with-manifest. Collisions with different
content route the incoming file to `_Conflicts/` — journaled, visible,
reversible. Undo (below) reverses committed ops in reverse order and
is itself journaled, so undo is undoable.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import threading

try:                                  # Linux/Fedora target; tests may run anywhere
    import fcntl
except ImportError:                   # pragma: no cover - non-Unix developer box
    fcntl = None
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .cost import iso_now
from .safety import (
    Journal,
    assert_within_sandbox,
    check_blast_radius,
    check_operation,
    expand,
    is_halted,
    is_protected,
    is_safe_filename,
    sha256_file,
    try_sha256_file,
)


@dataclass
class ApplyReport:
    plan_id: int
    applied: int = 0
    conflicts: int = 0
    skipped: int = 0
    refused: list[dict] = field(default_factory=list)
    halted: bool = False
    capped: bool = False
    op_ids: list[int] = field(default_factory=list)


# BH-K15: mutation gate. One organise operation at a time — across
# threads (this lock) and across processes (an flock next to the DB).
# The refuses are NON-blocking: a second runner gets a clear refusal,
# never a silent queue or a raced journal.
_PROCESS_GATE = threading.Lock()
_GATE_STATE = threading.local()


class Executor:
    def __init__(self, config, store):
        self.config = config
        self.store = store
        self.journal = Journal(store)
        self._lock_path = store.db_path.with_name(
            store.db_path.name + ".executor.lock")
        organise = config.section("organise")
        policy = config.section("policy")
        self.protected = policy.get("protected") or []
        self.recent_guard = int(policy.get("recently_modified_guard_minutes", 15))
        self.max_per_run = int(organise.get("max_ops_per_run", 200))
        self.max_per_hour = int(organise.get("max_ops_per_hour", 500))
        self.tripwire_pct = int(organise.get("tree_tripwire_pct", 25))
        self.trash_dir = config.data_dir / "trash"
        self.runtime = config.socket_path.parent

    @contextlib.contextmanager
    def _operation_gate(self):
        """Serialise apply/undo/trash across threads AND processes (BH-K15).

        The daemon applies in a thread; the CLI can run the same plan in
        its own process. Both read the hourly budget (ops_since) before
        journaling, so without this gate they double-spend the cap and
        race the same files. Re-entrant on the holding thread (undo
        retires duplicates via trash).
        """
        depth = getattr(_GATE_STATE, "depth", 0)
        if depth:
            _GATE_STATE.depth = depth + 1
            try:
                yield
            finally:
                _GATE_STATE.depth = depth
            return
        if not _PROCESS_GATE.acquire(blocking=False):
            raise RuntimeError(
                "another organise operation is already running in this "
                "process — refusing to race it")
        handle = None
        try:
            if fcntl is not None:
                self._lock_path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(self._lock_path, "a+", encoding="utf-8")  # noqa: SIM115
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    handle.close()
                    handle = None
                    raise RuntimeError(
                        "another organise operation is in progress (daemon "
                        "or CLI) — refusing to race it; retry when it "
                        "finishes") from None
            _GATE_STATE.depth = 1
            try:
                yield
            finally:
                _GATE_STATE.depth = 0
        finally:
            if handle is not None:
                handle.close()  # closing the fd releases the flock
            _PROCESS_GATE.release()

    # -- public -----------------------------------------------------------------
    def apply_plan(self, plan_id: int, root_spec: dict, *,
                   include_review: bool = False,
                   allow_tripwire: bool = False,
                   sandbox_root: Path | None = None,
                   attribution: str = "owner-cli-ipc",
                   trusted: bool = True) -> ApplyReport:
        with self._operation_gate():
            return self._apply_plan_gated(
                plan_id, root_spec, include_review=include_review,
                allow_tripwire=allow_tripwire, sandbox_root=sandbox_root,
                attribution=attribution, trusted=trusted)

    def _apply_plan_gated(self, plan_id: int, root_spec: dict, *,
                          include_review: bool = False,
                          allow_tripwire: bool = False,
                          sandbox_root: Path | None = None,
                          attribution: str = "owner-cli-ipc",
                          trusted: bool = True) -> ApplyReport:
        """Apply a ready plan's auto items (+ approved review items).

        `allow_tripwire` is the owner's explicit 'yes, move >25% of my
        tree' — the structural pause-and-ask (§4.4) made a parameter.

        Wave-1 C (build order 2): before the first read of a plan item this
        call passes the AUTONOMY GATE — consent (this live root, which the
        owner flipped deliberately), attribution (who asked; never a guest, a
        message or a page — IF-6), and a journal row. The gate can only ever
        REFUSE more than this method already did; `attribution`/`trusted`
        default to the owner-issued CLI/IPC path every existing caller uses.
        """
        if root_spec.get("mode") != "live":
            raise PermissionError(
                f"root {root_spec['path']} is mode={root_spec.get('mode')!r}, not "
                "'live'. Shadow first (§4.3): read the shadow logs, then flip "
                "the root to live in config.toml yourself — deliberately.")
        from .intents import Intent, authorise

        gate = authorise(
            Intent(kind="apply", raw=f"apply plan {plan_id}",
                   source=attribution, trusted=trusted),
            principal=attribution,
            consent={"granted": True, "scope": f"root {root_spec['path']} mode=live"},
            journal=self._authorisation_journal())
        if not gate["allowed"]:
            raise PermissionError(
                "refused by the autonomy gate — " + gate["reason"]
                + ". Nothing moved; the refusal is in the journal.")
        plan = self.store.get_plan(plan_id)
        if plan is None or plan["status"] != "ready":
            raise ValueError(f"plan {plan_id} is not ready to apply")
        root = expand(root_spec["path"]).resolve()
        plan_root = expand(plan["root"]).resolve()
        if plan_root != root:
            raise ValueError(
                f"plan {plan_id} was built for root {plan['root']!r}, not {root_spec['path']!r}"
            )
        if sandbox_root is not None:
            # Show-off mode: the demo may only ever act inside its own folder,
            # checked here (before any read of plan items) and again per op.
            assert_within_sandbox(root, sandbox_root)
        allowed_taxonomy = set(root_spec.get("taxonomy") or []) | {"_Unsorted", "_Conflicts"}
        items = [i for i in self.store.plan_items(plan_id)
                 if i["decision"] == "auto"
                 or (include_review and i["decision"] == "review")]
        items = [i for i in items if i["dest"]]
        report = ApplyReport(plan_id=plan_id)

        total_indexed = len(self.store.documents_in_root(str(root_spec["path"])))
        blast = check_blast_radius(len(items), total_indexed,
                                   max_ops_per_run=self.max_per_run,
                                   tripwire_pct=self.tripwire_pct)
        if not blast.allowed and not allow_tripwire:
            report.refused.append({"reason": blast.reason,
                                   "hint": "pass allow_tripwire after reading the plan"})
            report.capped = True
            return report
        hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        hourly_budget = self.max_per_hour - self.store.ops_since(hour_ago)

        for item in items:
            if is_halted(self.runtime):
                report.halted = True
                break
            if report.applied + report.conflicts >= self.max_per_run or hourly_budget <= 0:
                report.capped = True
                break
            outcome = self._apply_item(
                item,
                Path(root_spec["path"]),
                plan_id,
                sandbox_root=sandbox_root,
                allowed_taxonomy=allowed_taxonomy,
                report=report,
            )
            if outcome == "applied":
                report.applied += 1
                hourly_budget -= 1
            elif outcome == "conflict":
                report.conflicts += 1
                hourly_budget -= 1
            elif isinstance(outcome, dict):
                report.refused.append(outcome)
            else:
                report.skipped += 1
        if report.applied or report.conflicts:
            self.store.set_plan_status(plan_id, "applied")
        return report

    # -- one op, fully journaled --------------------------------------------------
    def _authorisation_journal(self):
        """The autonomy gate's journal sink: one §4.8 schema line.

        Deliberately a schema line, not a persona event: the undo-review pilot
        pins "exactly one persona line for a No", and an authorisation record
        belongs in the journal (journald) where every other gate decision is.
        """
        def sink(row: dict) -> None:
            from .journal_log import log_event

            log_event("mutation.gate",
                      level="info" if row.get("allowed") else "warn",
                      verdict="authorised" if row.get("allowed") else "refused",
                      detail=(f"intent={row.get('intent')}; "
                              f"principal={row.get('attribution') or row.get('principal')}; "
                              f"mutating={int(bool(row.get('mutating')))}; "
                              f"consent={row.get('consent') or 'none'}; "
                              f"reasons={'; '.join(row.get('reasons') or []) or 'none'}"))
        return sink

    @staticmethod
    def _copy_file_no_overwrite(src: Path, dst: Path) -> None:
        """Exclusive-create copy for the cross-device path. `xb` makes a
        destination that raced us a hard failure, never an overwrite."""
        try:
            with src.open("rb") as source, dst.open("xb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            shutil.copystat(src, dst)
        except BaseException:
            # BH-B2: if disk fills mid-copy, clean up the partial destination
            # so no truncated file is left behind.
            dst.unlink(missing_ok=True)
            raise

    @classmethod
    def _create_destination_no_overwrite(cls, src: Path, dst: Path) -> str:
        """Create dst without clobbering anything; DO NOT unlink src here.

        Returns the placement kind (`link`, `symlink`, or `copy`). Keeping
        creation separate lets `_journaled_move` hash-verify the new
        destination before the explicitly journaled source-unlink step.
        Same-filesystem regular files use link(2), which is atomic and
        fails if dst appeared after the policy check (BH-A1) — safer than
        rename(2), whose POSIX semantics silently replace an existing dst.
        """
        if os.path.lexists(dst):
            raise FileExistsError(f"destination appeared after policy check: {dst}")
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
            return "symlink"
        if not src.is_file():
            raise OSError(f"refusing to move non-regular file: {src}")
        try:
            os.link(src, dst)
            return "link"
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK,
                                 errno.EOPNOTSUPP):
                raise
        cls._copy_file_no_overwrite(src, dst)
        return "copy"

    def _apply_item(self, item: dict, root: Path, plan_id: int,
                    *, sandbox_root: Path | None = None,
                    allowed_taxonomy: set[str] | None = None,
                    report: ApplyReport | None = None):
        src = Path(item["src"])
        new_name = item["new_name"] or src.name
        # Defence in depth: the executor is the last line before a syscall,
        # so it re-validates plan data even if a planner/verifier was fooled.
        # new_name must be a bare filename and dest a relative taxonomy path;
        # the resolved destination must stay inside the resolved root.
        if not is_safe_filename(new_name):
            return {"src": str(src),
                    "reason": f"unsafe new_name {new_name!r} — not a bare filename"}
        dest_value = item["dest"]
        dest_parts = Path(dest_value).parts if isinstance(dest_value, str) else ()
        if (not isinstance(dest_value, str) or Path(dest_value).is_absolute()
                or not dest_parts
                or any(part in ("", ".", "..") or "\\" in part for part in dest_parts)):
            return {"src": str(src),
                    "reason": f"unsafe destination folder {dest_value!r}"}
        if allowed_taxonomy is not None and dest_value not in allowed_taxonomy:
            return {"src": str(src),
                    "reason": f"destination {dest_value!r} is outside configured taxonomy"}
        dest_dir = root / dest_value
        dst = dest_dir / new_name
        if sandbox_root is not None:
            assert_within_sandbox(src, sandbox_root)
            assert_within_sandbox(dst, sandbox_root)
        root_resolved = root.resolve()
        src_resolved = src.resolve()
        if root_resolved != src_resolved and root_resolved not in src_resolved.parents:
            return {"src": str(src),
                    "reason": f"source is outside the root: {src_resolved}"}
        dst_resolved = dst.resolve()
        if root_resolved != dst_resolved and root_resolved not in dst_resolved.parents:
            return {"src": str(src),
                    "reason": f"destination escapes the root: {dst_resolved}"}

        # Already in place (verify-only proposal or already nested inside dest_dir):
        # nothing to do, honestly (BH-A8).
        if (src_resolved == dst_resolved
                or item.get("rule") == "already-filed"
                or (dest_dir.resolve() in src_resolved.parents and new_name == src.name)):
            return "skipped"
        if not src.exists():
            return {"src": str(src), "reason": "source vanished since planning — re-index"}

        # Identity: never act on a changed/unindexed file (§4.1).
        doc = self.store.document_by_path(str(src))
        if doc is None or doc["status"] != "indexed":
            return {"src": str(src), "reason": "unindexed or stale — refused, re-index first"}
        current_hash = try_sha256_file(src)
        if current_hash != doc["sha256"] or src.stat().st_size != doc["size"]:
            return {"src": str(src),
                    "reason": "file changed since indexing (sha256/size) — refused (§4.1)"}

        decision = check_operation("move", src, dst, protected=self.protected,
                                   recent_guard_minutes=self.recent_guard)
        if is_halted(self.runtime):
            if report is not None:
                report.halted = True
            return {"src": str(src), "reason": "halted before move"}
        if decision.action == "conflict":
            return self._to_conflicts(item, src, root, plan_id, current_hash, report=report)
        if not decision.allowed:
            return {"src": str(src), "reason": decision.reason}

        return self._journaled_move(src, dst, plan_id, current_hash, report=report)

    def _journaled_move(self, src: Path, dst: Path, plan_id: int | None,
                        sha_before: str, *, op: str = "move",
                        report: ApplyReport | None = None) -> str | dict:
        if is_halted(self.runtime):
            return {"src": str(src), "reason": "halted before syscall"}
        dst.parent.mkdir(parents=True, exist_ok=True)
        # lstat (not stat) so a symlink journals its own size, not its target's.
        op_id = self.journal.begin(op, str(src), str(dst), plan_id=plan_id,
                                   sha_before=sha_before, nbytes=src.lstat().st_size)
        try:
            placement = self._create_destination_no_overwrite(src, dst)
            sha_after = sha256_file(dst)
            if sha_after != sha_before:
                self.journal.fail(
                    op_id,
                    "sha256 mismatch after destination creation — source kept; "
                    "destination left for inspection, NOT deleted")
                return {"src": str(src),
                        "reason": "destination hash mismatch before source unlink "
                                  f"(journal op {op_id}); inspect {dst}"}
            if placement == "copy":
                # Explicit phase boundary (§4.2): copied + verified, source
                # still present. A crash here is an outstanding intent with
                # two complete copies — never zero.
                self.journal.mark_copied(op_id, sha_after)
            src.unlink()
            self.journal.commit(op_id, sha_after=sha_after)
            if report is not None:
                report.op_ids.append(op_id)
            return "applied"
        except Exception as exc:
            self.journal.fail(op_id, f"{type(exc).__name__}: {exc}")
            return {"src": str(src), "reason": str(exc)}

    def _to_conflicts(self, item, src: Path, root: Path, plan_id: int, sha: str,
                      *, report: ApplyReport | None = None) -> str | dict:
        conflicts = root / "_Conflicts"
        candidate = conflicts / src.name
        counter = 2
        while os.path.lexists(candidate):  # never overwrite, even in _Conflicts
            candidate = conflicts / f"{src.stem} ({counter}){src.suffix}"
            counter += 1
        # A _Conflicts symlink must not become a second escape hatch.
        if root.resolve() not in candidate.resolve().parents:
            return {"src": str(src),
                    "reason": "_Conflicts route refused: destination escapes the root: "
                              f"{candidate.resolve()}"}
        # The conflicts route is still a write: it passes the same policy
        # spine as the original destination (protected + recent-guard),
        # rather than inheriting the earlier check on a different path.
        decision = check_operation(
            "move", src, candidate, protected=self.protected,
            recent_guard_minutes=self.recent_guard)
        if not decision.allowed:
            return {"src": str(src),
                    "reason": f"_Conflicts route refused: {decision.reason}"}
        result = self._journaled_move(src, candidate, plan_id, sha, report=report)
        return "conflict" if result == "applied" else result

    # -- trash (the only 'delete' shape allowed) ----------------------------------
    def trash(self, path: Path, *, plan_id: int | None = None) -> dict:
        """Move to assistant trash with a manifest. Nothing is ever rm'd."""
        with self._operation_gate():
            return self._trash_gated(path, plan_id=plan_id)

    def _trash_gated(self, path: Path, *, plan_id: int | None = None) -> dict:
        path = Path(path)
        if is_halted(self.runtime):
            return {"trashed_as": None, "result": {"src": str(path), "reason": "halted"},
                    "manifest": None}
        if is_protected(path, self.protected):
            return {"trashed_as": None,
                    "result": {"src": str(path), "reason": f"protected path: {path}"},
                    "manifest": None}
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        dest = self.trash_dir / f"{stamp}-{path.name}"
        counter = 2
        while os.path.lexists(dest):
            # BH-K16: the stamp is second-resolution; two same-name
            # files in one second used to collide and FAIL the move while
            # the manifest/return still claimed the trashed_as path.
            dest = self.trash_dir / f"{stamp}-{path.stem} ({counter}){path.suffix}"
            counter += 1
        sha = try_sha256_file(path)
        if sha is None:
            return {"trashed_as": None,
                    "result": {"src": str(path),
                               "reason": "unreadable (dangling symlink or not a "
                                         "regular file) — refused"},
                    "manifest": None}
        result = self._journaled_move(path, dest, plan_id, sha, op="trash")
        applied = result == "applied"
        manifest = self.trash_dir / "manifest.jsonl"
        with manifest.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": iso_now(), "original": str(path),
                                     "trashed_as": str(dest) if applied else None,
                                     "sha256": sha,
                                     "result": result}) + "\n")
        return {"trashed_as": str(dest) if applied else None,
                "result": result, "manifest": str(manifest)}

    # -- undo: journaled reversal, itself undoable (§4.2) ----------------------------
    def rename(self, path: Path, new_name: str) -> str | None:
        """Give one ordinary file a new name in its own folder, or say why not."""
        if not is_safe_filename(new_name):
            return "that isn't a name a file can have"
        return self.place(path, Path(path).with_name(new_name), op="rename")

    def place(self, path: Path, target: Path, *, op: str = "move") -> str | None:
        """Move one ordinary file to `target`, in a folder that exists, or say why not.

        The same journalled move the organiser uses: nothing is overwritten, and
        the old one goes only once the new one is checked. What is in the trash
        may come out of it, though the trash lives in a protected folder.
        """
        with self._operation_gate():
            path, target = Path(path), Path(target)
            in_trash = path.parent.resolve() == self.trash_dir.resolve()
            if (not in_trash and is_protected(path, self.protected)) or is_protected(target, self.protected):
                return "that is on your protected list"
            if path.is_symlink() or not path.is_file():
                return "it isn't an ordinary file"
            if not target.parent.is_dir():
                return "that folder isn't there"
            if os.path.lexists(target):
                return f"there's already a file called {target.name} there"
            if self.store.ops_since((datetime.now(UTC) - timedelta(hours=1)).isoformat()) >= self.max_per_hour:
                return "I've changed too many files this hour"
            made = self._journaled_move(path, target, None, sha256_file(path), op=op)
            return None if made == "applied" else str(made["reason"])

    def undo(self, *, op_id: int | None = None, plan_id: int | None = None,
             since_iso: str | None = None) -> dict:
        with self._operation_gate():
            return self._undo_gated(op_id=op_id, plan_id=plan_id,
                                    since_iso=since_iso)

    def _undo_gated(self, *, op_id: int | None = None, plan_id: int | None = None,
                    since_iso: str | None = None) -> dict:
        if op_id is None and plan_id is None and since_iso is None:
            raise ValueError(
                "undo requires an explicit scope (op_id, plan_id, or since_iso)"
            )
        if op_id is not None:
            op = self.store.get_operation(op_id)
            operations = [op] if op and op["status"] in ("committed", "copied", "intent") else []
        else:
            operations = self.store.undoable_operations(
                plan_id=plan_id, since_iso=since_iso)
        undone, problems = 0, []
        for op in reversed(operations):  # reverse order, like unwinding a stack
            if is_halted(self.runtime):
                problems.append({"reason": "halted mid-undo — remaining ops untouched"})
                break
            src, dst = Path(op["dst"]), Path(op["src"])  # swap: dst is current home
            expected_sha = op["sha256_after"] or op["sha256_before"]
            if not src.exists():
                problems.append({"op": op["id"], "reason": f"{src} no longer exists"})
                continue
            if expected_sha and try_sha256_file(src) != expected_sha:
                problems.append({"op": op["id"],
                                 "reason": "content changed since the op — undo "
                                           "refused rather than clobber your edits"})
                continue
            if dst.exists() and try_sha256_file(dst) != (expected_sha or ""):
                problems.append({"op": op["id"],
                                 "reason": f"original location {dst} now occupied "
                                           "by different content — refused"})
                continue
            if dst.exists():
                # BH-K17: identical content at BOTH locations — the
                # signature of a crash between copy-verify and source
                # unlink (status 'copied'), or the owner copying the file
                # back by hand. _journaled_move cannot proceed (its
                # no-overwrite rule correctly refuses), which used to
                # surface as a misleading FileExists problem. The undo
                # goal — bytes living at the original location — already
                # holds, so reconcile explicitly: retire the duplicate
                # through the journaled trash path (recoverable, never a
                # bare unlink) and roll the op back.
                retired = self.trash(src, plan_id=op["plan_id"])
                if retired.get("result") == "applied":
                    self.store.mark_rolled_back(op["id"])
                    undone += 1
                else:
                    reason = retired.get("result")
                    problems.append({
                        "op": op["id"],
                        "reason": (reason.get("reason") if isinstance(reason, dict)
                                   else f"duplicate retirement failed: {reason}")})
                continue
            # Reuse the one journaled move path: create + verify destination
            # first, only then unlink the current home (cross-device safe).
            result = self._journaled_move(
                src, dst, op["plan_id"], expected_sha or try_sha256_file(src) or "",
                op=op["op"])
            if result == "applied":
                self.store.mark_rolled_back(op["id"])
                undone += 1
                if src.parent.name in ("_Conflicts", "_Unsorted"):
                    try:
                        if src.parent.is_dir() and not any(src.parent.iterdir()):
                            src.parent.rmdir()
                    except OSError:
                        pass
            else:
                problems.append({
                    "op": op["id"],
                    "reason": result["reason"] if isinstance(result, dict) else str(result)})
        return {"undone": undone, "problems": problems,
                "note": "undo is itself journaled — undoing the undo is possible"}

    def verify(self, *, since_iso: str | None = None) -> dict:
        """Re-walk committed destinations; hashes must match the journal."""
        ok, bad = 0, []
        for op in self.store.committed_operations(since_iso=since_iso):
            dst = Path(op["dst"])
            if not dst.exists():
                bad.append({"op": op["id"], "path": str(dst), "reason": "missing"})
            elif op["sha256_after"] and try_sha256_file(dst) != op["sha256_after"]:
                bad.append({"op": op["id"], "path": str(dst), "reason": "hash drift"})
            else:
                ok += 1
        return {"verified_ok": ok, "problems": bad}


def parse_since(spec: str) -> str:
    """'2h' / '24h' / '7d' / ISO-8601 → ISO-8601 UTC (for undo --since)."""
    spec = spec.strip()
    now = datetime.now(UTC)
    if spec.endswith("h") and spec[:-1].isdigit():
        return (now - timedelta(hours=int(spec[:-1]))).isoformat()
    if spec.endswith("d") and spec[:-1].isdigit():
        return (now - timedelta(days=int(spec[:-1]))).isoformat()
    if spec.endswith("m") and spec[:-1].isdigit():
        return (now - timedelta(minutes=int(spec[:-1]))).isoformat()
    return datetime.fromisoformat(spec).isoformat()
