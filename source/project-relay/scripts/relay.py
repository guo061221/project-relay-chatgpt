"""Build or verify a self-contained project handoff. Requires Python 3.9+."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unicodedata
import zipfile

FORMAT = "project-relay/v1"
SKILL_FILES = ("SKILL.md", "scripts/relay.py", "assets/handoff-template.md")
OPTIONAL_UI = "agents/openai.yaml"
MANIFEST = "MANIFEST.json"
RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"}
RESERVED.update(prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³")
BLOCK = 1024 * 1024

def check_name(name):
    for part in name.split("/"):
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or part.split(".")[0].rstrip(" ").upper() in RESERVED
                or any(ord(c) < 32 or c in '<>:"\\|?*' for c in part)):
            raise ValueError(f"Unsafe archive path: {name!r}")

def file_kind(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"A link cannot be staged: {path}")
    if stat.S_ISDIR(info.st_mode): return "dir"
    if stat.S_ISREG(info.st_mode): return "file"
    raise ValueError(f"Not a regular file or directory: {path}")

def stage_items(stage):
    if file_kind(stage) != "dir": raise ValueError("STAGE must be a directory")
    entries = {p.name: p for p in stage.iterdir()}
    extra = set(entries) - {"HANDOFF.md", "files"}
    if extra: raise ValueError(f"Unexpected files at STAGE root; place intended assets in files/: {sorted(extra)}")
    handoff = stage / "HANDOFF.md"
    if file_kind(handoff) != "file" or handoff.stat().st_size == 0: raise ValueError("HANDOFF.md must be a non-empty regular file")
    yield handoff, "HANDOFF.md"
    def walk(directory):
        yield directory, directory.relative_to(stage).as_posix() + "/"
        for child in sorted(directory.iterdir()):
            if file_kind(child) == "dir": yield from walk(child)
            else: yield child, child.relative_to(stage).as_posix()
    if "files" in entries:
        if file_kind(entries["files"]) != "dir": raise ValueError("files/ must be a directory")
        yield from walk(entries["files"])
    skill = Path(__file__).resolve().parent.parent
    for relative in (*SKILL_FILES, OPTIONAL_UI):
        source = skill / relative
        if relative == OPTIONAL_UI and not os.path.lexists(source): continue
        if file_kind(source) != "file": raise ValueError(f"Missing skill file: {source}")
        yield source, "project-relay/" + relative

def fingerprint(reader, writer=None):
    h = hashlib.sha256(); size = 0
    while True:
        chunk = reader.read(BLOCK)
        if not chunk: break
        if writer is not None: writer.write(chunk)
        h.update(chunk); size += len(chunk)
    return {"size": size, "sha256": h.hexdigest()}

def force_unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result: raise ValueError(f"Duplicate key in manifest: {key}")
        result[key] = value
    return result

def index_members(archive):
    members, spelling, kinds = {}, {}, {}
    for obj in archive.infolist():
        name = obj.filename
        if obj.orig_filename != name: raise ValueError(f"Ambiguous ZIP member: {obj.orig_filename!r}")
        path = name[:-1] if obj.is_dir() else name
        check_name(path)
        if path in members: raise ValueError(f"Duplicate ZIP member: {name}")
        mode = stat.S_IFMT(obj.external_attr >> 16)
        if mode not in (0, stat.S_IFDIR if obj.is_dir() else stat.S_IFREG): raise ValueError(f"Unexpected ZIP entry type: {name}")
        if obj.create_system == 0 and obj.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT: raise ValueError(f"ZIP contains a reparse point: {name}")
        if obj.is_dir() and obj.file_size: raise ValueError(f"Non-empty ZIP directory entry: {name}")
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i]); norm = unicodedata.normalize("NFC", prefix).casefold()
            kind = "dir" if i < len(parts) or obj.is_dir() else "file"
            if spelling.setdefault(norm, prefix) != prefix or kinds.setdefault(norm, kind) != kind: raise ValueError(f"Conflicting archive paths: {name}")
        members[path] = obj
    return members

def verify(package):
    with zipfile.ZipFile(package, "r") as z:
        entries = index_members(z)
        required = {MANIFEST, "HANDOFF.md", *("project-relay/" + name for name in SKILL_FILES)}
        files = {name for name, obj in entries.items() if not obj.is_dir()}
        if not required.issubset(files): raise ValueError(f"Missing required files: {sorted(required - files)}")
        if not entries["HANDOFF.md"].file_size: raise ValueError("Empty HANDOFF.md")
        permitted = required | {"project-relay/" + OPTIONAL_UI}
        for name in files - permitted:
            if not name.startswith("files/"): raise ValueError(f"Unexpected file outside files/: {name}")
        with z.open(MANIFEST) as source: manifest = json.load(source, object_pairs_hook=force_unique)
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT: raise ValueError("Unknown manifest format")
        records = manifest.get("files")
        if not isinstance(records, dict) or set(records) != files - {MANIFEST}: raise ValueError("Manifest and archived files do not match")
        directories = sorted(n for n, obj in entries.items() if obj.is_dir())
        if manifest.get("directories") != directories: raise ValueError("Manifest and archived directories do not match")
        if any(n != "files" and not n.startswith("files/") for n in directories): raise ValueError("Unexpected directory outside files/")
        for name, record in records.items():
            with z.open(entries[name]) as reader:
                if fingerprint(reader) != record: raise ValueError(f"File verification failed: {name}")
        return len(records)

def pack(stage, target):
    if target.resolve().is_relative_to(stage.resolve()): raise ValueError("Write the new ZIP outside STAGE")
    if os.path.lexists(target): raise FileExistsError(f"Choose a new output filename: {target}")
    temp = tempfile.NamedTemporaryFile(dir=target.parent, suffix=".partial", delete=False); temp.close()
    partial = Path(temp.name)
    try:
        records, directories = {}, []
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
            for path, name in stage_items(stage):
                check_name(name.rstrip("/"))
                info = zipfile.ZipInfo.from_file(path, arcname=name, strict_timestamps=False)
                if name.endswith("/"):
                    directories.append(name[:-1]); z.writestr(info, b""); continue
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as reader, z.open(info, "w", force_zip64=True) as writer: records[name] = fingerprint(reader, writer)
            manifest = {"format": FORMAT, "files": records, "directories": sorted(directories)}
            z.writestr(MANIFEST, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        count = verify(partial)
        if os.name == "nt": os.rename(partial, target)
        else: os.link(partial, target)
        return count
    finally: partial.unlink(missing_ok=True)

def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    make = actions.add_parser("pack", help="Build a new ZIP from the selected handoff files")
    make.add_argument("stage", type=Path); make.add_argument("package", type=Path)
    check = actions.add_parser("verify", help="Validate structure, file sizes and SHA-256 checksums")
    check.add_argument("package", type=Path)
    args = cli.parse_args()
    try: count = pack(args.stage, args.package) if args.action == "pack" else verify(args.package)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr); return 1
    print(f"Verified {count} files: {args.package}"); return 0

if __name__ == "__main__": sys.exit(main())
