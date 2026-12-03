"""Check or restore the specialist sources saved by the Prime integration checkpoint."""
import argparse
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile


def restore(workspace, checkpoint, version, apply=False):
    workspace = workspace.resolve(strict=True)
    allowed = (workspace / "Agents").resolve(strict=True)
    if allowed != workspace / "Agents":
        raise ValueError("Expected an Agents directory inside the selected workspace")
    pending = []
    with ZipFile(checkpoint / "specialist-sources.zip") as before, ZipFile(checkpoint / "specialist-integration.zip") as after:
        for name in after.namelist():
            parts = Path(name).parts
            target = (workspace / name).resolve(strict=True)
            if len(parts) != 4 or parts[0] != "Agents" or target != workspace.joinpath(*parts) or not target.is_relative_to(allowed):
                raise ValueError(f"Unexpected source path {name}")
            original, integrated = before.read(name), after.read(name)
            desired = original if version == "baseline" else integrated
            current = target.read_bytes()
            if current not in (original, integrated):
                raise ValueError(f"Preserve and reconcile the independent edit in {name} before restoring")
            if current != desired:
                pending.append((target, current, desired))
    if apply:
        for target, expected, desired in pending:
            if target.read_bytes() != expected:
                raise ValueError(f"Source changed during recovery at {target}")
            staged = None
            try:
                with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
                    staged = Path(temp.name)
                    temp.write(desired)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(staged, target)
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
    return len(pending)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=("baseline", "integrated"))
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Write checked source files")
    args = parser.parse_args()
    count = restore(args.workspace, args.checkpoint, args.version, args.apply)
    print(f"{'Restored' if args.apply else 'Would update'} {count} specialist files for {args.version}.")
