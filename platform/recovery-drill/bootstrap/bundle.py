"""Transfer one reviewed HEAD and index plus the working files used by guards.checkout_digest."""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import stat
import re
import subprocess
import tarfile


def need(ok, message):
    if not ok:
        raise ValueError(message)


def git(root, *args, data=None):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", str(root), *args], input=data)


def safe_path(name):
    path = PurePosixPath(name)
    need(name == str(path) and name not in ("", ".") and not path.is_absolute()
         and not ({"..", ".git"} & set(path.parts)) and not any(ord(c) < 32 for c in name),
         "unsafe source path")
    return path


def index_objects(index):
    for record in filter(None, index.split(b"\0")):
        meta, name = record.split(b"\t", 1)
        mode, oid, stage = meta.split()
        need(mode in (b"100644", b"100755", b"120000") and stage == b"0", "unmerged index or gitlink")
        safe_path(name.decode())
        need(re.fullmatch(b"[a-f0-9]{40}", oid), "invalid index object")
        yield oid


def make_bundle(root, contract, output):
    # install.sh also extracts this module alone for restore(), before the checkout exists.
    from experiment.assets import runner_assets
    assets = runner_assets(root)
    head = git(root, "rev-parse", "HEAD").strip()
    index = git(root, "ls-files", "--stage", "-z")
    objects = set(git(root, "rev-list", "--objects", "--no-object-names",
                      head.decode() + "^{tree}").splitlines()) | {head}
    objects.update(index_objects(index))
    # Commit parents are shallow boundaries. No previous commits, reflogs, hooks,
    # remote credentials, ignored evidence, or absolute worktree paths travel.
    source_names = set(filter(None, git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split(b"\0")))
    need(not source_names.intersection(assets), "generated runner assets must be Git-ignored and untracked")
    names = sorted(source_names | assets.keys())
    digest = hashlib.sha256(head)
    def member(tar, name, value, mode=0o600, link=None):
        info = tarfile.TarInfo(name)
        info.mode = mode
        if link is not None:
            info.type, info.linkname = tarfile.SYMTYPE, link
        else:
            info.size = len(value)
        tar.addfile(info, io.BytesIO(value) if link is None else None)
    with output.open("xb") as dest, gzip.GzipFile(fileobj=dest, filename="", mode="wb", mtime=0) as gz, tarfile.open(fileobj=gz, mode="w|") as tar:
        member(tar, "head", head)
        member(tar, "index", index)
        member(tar, "objects.pack", git(root, "pack-objects", "--stdout", "--threads=1", data=b"\n".join(sorted(objects))+b"\n"))
        member(tar, "contract.json", json.dumps(contract, sort_keys=True).encode())
        for raw in names:
            rel = safe_path(raw.decode())
            path = root / rel
            need(path.parent.resolve() == root.resolve() / rel.parent, "source path through symlink")
            if raw in assets:
                content = assets[raw]
                member(tar, "tree/" + str(rel), content)
                value = b"-" + hashlib.sha256(content).digest()
            elif path.is_symlink():
                target = os.readlink(path)
                need(not os.path.isabs(target) and path.resolve().is_relative_to(root.resolve())
                     and ".git" not in (path.resolve().relative_to(root.resolve())).parts, "external source link")
                value = b"link:" + os.fsencode(target)
                member(tar, "tree/" + str(rel), b"", link=target)
            else:
                st = path.lstat()
                need(stat.S_ISREG(st.st_mode), "missing or non-regular source file")
                content = path.read_bytes()
                executable = bool(st.st_mode & 0o111)
                member(tar, "tree/" + str(rel), content, 0o700 if executable else 0o600)
                value = (b"x" if executable else b"-") + hashlib.sha256(content).digest()
            digest.update(raw + b"\0" + value + b"\0")
    need(digest.hexdigest() == contract["checkout_sha256"], "working files differ from approved checkout digest")
    need(git(root, "rev-parse", "HEAD").strip() == head and index == git(root, "ls-files", "--stage", "-z"),
         "HEAD or index changed during packaging")


def restore(archive, checkout):
    checkout.mkdir(mode=0o700)
    with tarfile.open(archive) as tar:
        entries = tar.getmembers()
        names = {m.name for m in entries}
        need(len(names) == len(entries) and {"head","index","objects.pack","contract.json"} <= names, "invalid bundle members")
        for m in entries:
            safe_path(m.name)
            need(m.isfile() or m.issym(), "unsupported bundle member")
            if not m.name.startswith("tree/"):
                need(m.isfile() and m.name in {"head","index","objects.pack","contract.json"}, "invalid bundle metadata")
                continue
            rel = safe_path(m.name[5:])
            need(all("tree/"+str(p) not in names for p in rel.parents), "source path aliases a file or symlink")
            path = checkout / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if m.issym():
                target = path.parent / m.linkname
                need(not os.path.isabs(m.linkname) and target.resolve().is_relative_to(checkout.resolve())
                     and ".git" not in target.resolve().relative_to(checkout.resolve()).parts, "unsafe link target")
                path.symlink_to(m.linkname)
            else:
                path.write_bytes(tar.extractfile(m).read())
                path.chmod(0o700 if m.mode & 0o111 else 0o600)
        head = tar.extractfile("head").read()
        for m in entries:
            if m.issym():
                target = (checkout / m.name[5:]).resolve()
                need(target.is_relative_to(checkout.resolve()) and
                     ".git" not in target.relative_to(checkout.resolve()).parts, "unsafe chained link")
        index = tar.extractfile("index").read()
        list(index_objects(index))
        need(re.fullmatch(b"[a-f0-9]{40}", head), "invalid HEAD")
        git(checkout, "init", "-q", "--template=")
        git(checkout, "index-pack", "--stdin", data=tar.extractfile("objects.pack").read())
        (checkout / ".git/shallow").write_bytes(head + b"\n")
        git(checkout, "update-ref", "HEAD", head.decode())
        git(checkout, "update-index", "-z", "--index-info", data=index)
        return json.load(tar.extractfile("contract.json"))
