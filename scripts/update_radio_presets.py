"""Opt-in migration of an existing radio.yaml; preview unless --apply is passed."""

import argparse
from copy import deepcopy
from pathlib import Path
import os
import stat
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]


def merge_presets(local, example):
    """Add missing artwork for matching streams and append missing NTS presets."""
    stations = local["stations"]
    if not isinstance(stations, dict) or not all(isinstance(s, dict) for s in stations.values()):
        raise ValueError("Expected a stations mapping of preset mappings")
    changes = []
    for key, preset in example["stations"].items():
        if key in stations:
            current = stations[key]
            # A reused ID may now represent a different station. Never
            # override an existing image_url, including an explicit null.
            if (current.get("url") == preset["url"] and "image_url" not in current
                    and preset.get("image_url")):
                current["image_url"] = preset["image_url"]
                changes.append(f"Add artwork: {key}")
        elif key in ("nts1", "nts2"):
            stations[key] = deepcopy(preset)
            changes.append(f"Add preset: {key}")
    return changes


def migrate(path, apply=False, example_path=ROOT / "config.example/radio.yaml"):
    path = Path(path).resolve()
    original = path.read_bytes()
    local = yaml.safe_load(original)
    example = yaml.safe_load(Path(example_path).read_bytes())
    changes = merge_presets(local, example)
    if not changes or not apply:
        return changes, None

    # Write a byte-for-byte backup without ever replacing an existing backup.
    mode = stat.S_IMODE(path.stat().st_mode)
    suffix = 0
    while True:
        backup = path.with_name(path.name + ".bak" + (f".{suffix}" if suffix else ""))
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        except FileExistsError:
            suffix += 1
            continue
        with os.fdopen(fd, "wb") as file:
            file.write(original)
        break

    # Write beside the original so replacement is atomic; keep permission bits.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as file:
        temp = Path(file.name)
        try:
            yaml.safe_dump(local, file, sort_keys=False, allow_unicode=True)
            file.flush()
            os.fchmod(file.fileno(), mode)
            if path.read_bytes() != original:
                raise RuntimeError("Configuration changed during migration; refusing to overwrite")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return changes, backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, nargs="?", default=ROOT / "config/radio.yaml")
    parser.add_argument("--apply", action="store_true", help="Write changes and create a backup")
    args = parser.parse_args()
    try:
        changes, backup = migrate(args.path, args.apply)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        parser.exit(1, f"Migration failed: {exc}\n")
    print("\n".join(changes) if changes else "No changes needed.")
    if backup:
        print(f"Updated configuration; original saved to {backup}")
    elif changes:
        print("Preview only; rerun with --apply to update.")


if __name__ == "__main__":
    main()
