"""Verify the canonical provision format emitted by bootstrap.bundle.make_bundle."""
import gzip
import hashlib
import json
import re
import tarfile
import tempfile

from bundle import safe_path

MAX_COMPRESSED = 48 * 1024 * 1024
MAX_EXPANDED = 160 * 1024 * 1024  # Includes all headers, file padding and the gzip tail's decoded bytes.
CHUNK = 64 * 1024
MAX_MEMBERS = 4096
BLOCK = tarfile.BLOCKSIZE
TEMPLATE = "platform/recovery-drill/bootstrap/transport.yaml"


def require(ok, message):
    if not ok:
        raise ValueError(message)


class ExpandedTar:
    def __init__(self, stream):
        self.stream = stream
        self.count = 0

    def read(self, size, *, exact=True):
        require(0 <= size <= CHUNK, "unbounded tar read")
        data = self.stream.read(min(size, MAX_EXPANDED - self.count + 1))
        self.count += len(data)
        require(self.count <= MAX_EXPANDED, "expanded tar exceeds limit")
        require(not exact or len(data) == size, "truncated tar")
        return data

    def padding(self, size):
        require(not any(self.read(-size % BLOCK)), "invalid tar padding")

    def header(self, raw):
        member = tarfile.TarInfo.frombuf(raw, "utf-8", "strict")
        # Python's PAX writer uses per-file path/linkpath records for long or non-ASCII paths.
        # Read only those two bounded keys. Global, chained and sparse extensions are outside this format.
        if member.type == tarfile.XHDTYPE:
            require(0 < member.size <= 8192, "oversized PAX header")
            payload = self.read(member.size)
            self.padding(member.size)
            fields = {}
            for line in payload.splitlines(keepends=True):
                length, _, body = line.partition(b" ")
                key, sep, value = body[:-1].partition(b"=")
                require(line.endswith(b"\n") and length == str(len(line)).encode() and sep and
                        key in (b"path", b"linkpath") and key not in fields, "invalid PAX field")
                fields[key] = value.decode("utf-8")
            member = tarfile.TarInfo.frombuf(self.read(BLOCK), "utf-8", "strict")
            member.name = fields.get(b"path", member.name)
            member.linkname = fields.get(b"linkpath", member.linkname)
        require(member.type in (tarfile.REGTYPE, tarfile.SYMTYPE) and
                0 <= member.size <= MAX_EXPANDED - self.count, "invalid member type or expanded size")
        require(member.isfile() or member.size == 0, "symlink contains data")
        return member

    def hash_member(self, size):
        checksum = hashlib.sha256()
        remaining = size
        while remaining:
            block = self.read(min(CHUNK, remaining))
            checksum.update(block)
            remaining -= len(block)
        return checksum.digest()


def verify_tar(stream, installed, template):
    tar = ExpandedTar(stream)
    metadata = ("head", "index", "objects.pack", "contract.json")
    contract = json.dumps(installed, sort_keys=True).encode()
    require(len(contract) <= CHUNK, "oversized installed contract")
    template_hash = hashlib.sha256(template).digest()
    found_template = False
    previous = b""
    count = 0
    while True:
        raw = tar.read(BLOCK)
        if raw == bytes(BLOCK):
            break
        require(count < MAX_MEMBERS, "too many archive members")
        member = tar.header(raw)
        if count < len(metadata):
            require(member.isfile() and member.name == metadata[count], "unexpected provision metadata")
            if member.name == "head":
                require(member.size == 40, "invalid Git head length")
                head = tar.read(40)
                require(re.fullmatch(b"[0-9a-f]{40}", head), "invalid Git head")
                checksum = hashlib.sha256(head)
            elif member.name == "contract.json":
                require(member.size == len(contract) and tar.read(member.size) == contract,
                        "installed bundle contract differs")
            else:
                # Immutable object SHA authenticates the index and pack.
                tar.hash_member(member.size)
        else:
            require(member.name.startswith("tree/"), "unexpected provision member")
            path = member.name[5:]
            safe_path(path)
            key = path.encode()
            require(previous < key, "duplicate or unordered checkout path")
            previous = key
            if member.issym():
                value = b"link:" + member.linkname.encode()
            else:
                content = tar.hash_member(member.size)
                value = (b"x" if member.mode & 0o111 else b"-") + content
                if path == TEMPLATE:
                    require(content == template_hash, "bootstrap document differs")
                    found_template = True
            checksum.update(key + b"\0" + value + b"\0")
        tar.padding(member.size)
        count += 1
    require(count > len(metadata) and found_template and checksum.hexdigest() == installed["checkout_sha256"],
            "missing bootstrap document or installed source tree differs")
    require(tar.read(BLOCK) == bytes(BLOCK), "missing tar terminator")
    # Consume through gzip EOF to validate its trailer and count all decoded bytes.
    while block := tar.read(CHUNK, exact=False):
        require(not any(block), "unexpected trailing tar data")


def verify(stream, size, digest, installed, template):
    require(type(size) is int and 0 < size <= MAX_COMPRESSED, "invalid compressed provision size")
    checksum = hashlib.sha256()
    with tempfile.TemporaryFile() as compressed:
        remaining = size
        while remaining:
            requested = min(CHUNK, remaining)
            data = stream.read(requested)
            require(0 < len(data) <= requested, "invalid provision body length")
            checksum.update(data)
            compressed.write(data)
            remaining -= len(data)
        require(not stream.read(1) and checksum.hexdigest() == digest, "provision length or SHA-256 differs")
        compressed.seek(0)
        with gzip.GzipFile(fileobj=compressed, mode="rb") as decoded:
            verify_tar(decoded, installed, template)
