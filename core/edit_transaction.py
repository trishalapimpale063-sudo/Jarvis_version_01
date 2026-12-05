"""Recoverable UTF-8 workspace edits. Journal content and receipts precede publication."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from core.tool_result import ErrorKind, Status, ToolResult
import re
import shutil
import tempfile
import time
import uuid

STORE = ".jarvis_backups"


def target(root, name):
    path = Path(name)
    if (not name or not path.parts or path.anchor or ":" in name or ".." in path.parts
            or any(p.casefold() in {STORE, ".git"} or p.endswith((" ", ".")) or
                   (os.name == "nt" and os.path.isreserved(p)) for p in path.parts)):
        raise ValueError(f"'{name}' is outside the editable project.")
    item = root / path
    if item.resolve() != item or item == root:
        raise ValueError(f"'{name}' is outside the editable project.")
    return item


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def current(path):
    return path.read_bytes() if path.exists() else None


def atomic(path, data, metadata=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".jarvis-write-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if metadata is not None:
            shutil.copystat(metadata, tmp)
        elif path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def locked(root):
    base = root / STORE
    if base.resolve() != base:
        raise ValueError("Workspace journal is redirected.")
    base.mkdir(exist_ok=True)
    path = base / "lock"
    if path.resolve() != path:
        raise ValueError("Workspace lock is redirected.")
    with path.open("a+b") as stream:
        stream.seek(0, 2)
        if not stream.tell():
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield base


def mark(run, receipt, phase):
    receipt["phase"] = phase
    atomic(run / "manifest.json", json.dumps(receipt, ensure_ascii=True, indent=2).encode())


def runs(base):
    for run in sorted(base.iterdir(), reverse=True):
        if run.resolve() != run:
            raise ValueError("Workspace journal contains a redirected path.")
        manifest = run / "manifest.json"
        if manifest.resolve() != manifest:
            raise ValueError("Transaction manifest is redirected.")
        if manifest.is_file():
            yield run, json.loads(manifest.read_text(encoding="utf-8"))


def restore(root, run, receipt):
    # Check every member before restoring any. Unknown content belongs to another writer.
    changes = []
    for row in receipt["files"]:
        path = target(root, row["path"])
        original = target(run / "original", row["path"])
        if original.resolve() != original or digest(current(original)) != row["before"]:
            raise ValueError(f"Damaged backup for {row['path']}.")
        observed = digest(current(path))
        if observed not in (row["before"], row["after"]):
            raise ValueError(f"Concurrent modification of {row['path']}. Recovery requires review.")
        if observed != row["before"]:
            changes.append((path, original, row))
    mark(run, receipt, "restoring")
    for path, original, row in changes:
        if digest(current(path)) != row["after"]:
            raise ValueError(f"Concurrent modification of {path.name}.")
        if row["before"] is None:
            path.unlink()
        else:
            atomic(path, original.read_bytes(), original)
    for name in sorted(receipt["new_directories"], key=lambda p: len(Path(p).parts), reverse=True):
        directory = target(root, name)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    mark(run, receipt, "rolled_back")


def rollback(root):
    try:
        with locked(root) as base:
            for run, receipt in runs(base):
                if receipt["phase"] in {"committed", "applying", "restoring"}:
                    restore(root, run, receipt)
                    message = "Restored " + ", ".join(row["path"] for row in receipt["files"]) + "."
                    return ToolResult("code_workspace", Status.SUCCESS, message, verification_status="verified",
                                      changed_state=True, data={"transaction": run.name, "phase":"rolled_back"}).as_text()
            legacy = sorted((p for p in base.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}-\d{6}(?:_\d+)?",p.name)),
                            key=lambda p:p.stat().st_mtime_ns)
            if legacy:
                snapshot = legacy[-1]
                before, after = {}, {}
                for src in snapshot.rglob("*"):
                    if src.resolve() != src:
                        raise ValueError("Redirected legacy backup member.")
                    if src.is_file():
                        path = target(root, src.relative_to(snapshot).as_posix())
                        before[path], after[path] = current(path), src.read_bytes()
                if after:
                    result = publish(root,base,before,after,False,lambda: {},lambda: False)
                    receipt = ToolResult.from_output("code_workspace",result)
                    if receipt.data.get("phase") == "committed":
                        receipt.status, receipt.error_kind = Status.PARTIAL, ErrorKind.UNVERIFIED
                        receipt.output = ("Restored the files present in legacy backup " + snapshot.name
                                          + ". This backup has no record of newly created files.")
                        return receipt.as_text()
                    return result
            return "There is no journaled change to restore in this project."
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"Could not restore workspace: {exc}"


def edit(root, edits, verify, check, cancelled):
    if not isinstance(edits, list) or not 1 <= len(edits) <= 128:
        return "Refused: supply between 1 and 128 edits."
    try:
        with locked(root) as base:
            for run, receipt in runs(base):
                if receipt["phase"] in {"applying", "restoring"}:
                    restore(root, run, receipt)
            before, after = {}, {}
            for entry in edits:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    raise ValueError("Each edit needs a relative path.")
                path = target(root, entry["path"])
                if path not in before:
                    if path.exists() and (not path.is_file() or path.stat().st_size > 1_500_000):
                        raise ValueError(f"{path.name} is too large or is not a file.")
                    before[path] = after[path] = current(path)
                data = after[path]
                old, new = entry.get("old"), entry.get("new", "")
                if not isinstance(new, str) or old is not None and not isinstance(old, str):
                    raise ValueError("Edit content must be text.")
                if not old:
                    if data is not None:
                        raise ValueError(f"{path.name} already exists.")
                    data = new.encode()
                else:
                    if data is None:
                        raise ValueError(f"{path.name} not found.")
                    text = data.decode("utf-8")
                    # UI edit blocks normally use LF. Preserve CRLF in a CRLF document.
                    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
                        old, new = (v.replace("\r\n", "\n").replace("\n", "\r\n") for v in (old, new))
                    count = text.count(old)
                    if count != 1:
                        raise ValueError(f"Replacement text appears {count} times in {path.name}.")
                    data = text.replace(old, new, 1).encode()
                if len(data) > 1_500_000:
                    raise ValueError("Edited file exceeds the size limit.")
                after[path] = data

            baseline = check() if verify else {}
            if verify and not baseline.get("ok") and baseline.get("code") != 1:
                raise ValueError("Baseline verification did not complete. " + baseline["text"])
            if cancelled():
                return "Cancelled before publishing edits."
            return publish(root, base, before, after, verify, check, cancelled)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return f"Refused: {exc}"


def publish(root, base, before, after, verify, check, cancelled):
    run = base / f"{time.time_ns():020}-{uuid.uuid4().hex}"
    run.mkdir()
    rows, directories = [], set()
    for path, data in before.items():
        name = path.relative_to(root).as_posix()
        if current(path) != data:
            raise ValueError(f"Concurrent modification of {name}.")
        if data is not None:
            atomic(run / "original" / name, data, path)
        for parent in path.parents:
            if parent == root or parent.exists():
                break
            directories.add(parent.relative_to(root).as_posix())
        rows.append({"path": name, "before": digest(data), "after": digest(after[path])})
    receipt = {"version": 1, "files": rows, "new_directories": sorted(directories)}
    mark(run, receipt, "applying")
    try:
        for path, data in after.items():
            if cancelled() or current(path) != before[path]:
                raise ValueError("Edit cancelled or a concurrent modification was detected.")
            atomic(path, data)
        names = ", ".join(row["path"] for row in rows)
        result = check() if verify else {}
        if verify and not result.get("ok"):
            raise ValueError("Verification failed or did not finish. " + result.get("text", "")[-800:])
        if cancelled() or any(current(path) != data for path, data in after.items()):
            raise ValueError("Edit cancelled or a concurrent modification was detected.")
        mark(run, receipt, "committed")
        message = (f"Changed {names}. All tests pass." if verify else f"NOT VERIFIED: changed {names} without running tests.")
        return ToolResult("code_workspace", Status.SUCCESS if verify else Status.VERIFICATION_REQUIRED,
                          message, ErrorKind.NONE if verify else ErrorKind.UNVERIFIED, changed_state=True,
                          verification_status="verified" if verify else "unverified",
                          data={"transaction":run.name, "phase":"committed", "test_exit_code":result.get("code")}).as_text()
    except Exception as exc:
        restore(root, run, receipt)
        return ToolResult.failure("code_workspace", f"Could not keep the change. Original files were put back. {exc}",
                                  ErrorKind.UNVERIFIED, changed_state=False, data={"transaction":run.name,"phase":"rolled_back"}).as_text()
