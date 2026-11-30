"""Offline boundaries for the provision format and its installed generation pins."""
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
DRILL = ROOT / "platform/recovery-drill"
sys.path[:0] = [str(ROOT / "scripts"), str(DRILL / "bootstrap"), str(DRILL)]
from coordinator import fresh_bundle as verifier
import control
import verify_recovery_bundle as gate


def archive(change=lambda entries: entries):
    template = b"example bootstrap document"
    head = b"a" * 40
    tree = sorted([(verifier.TEMPLATE, template), ("example/" + "long-name-" * 16, b"payload")])
    checkout = hashlib.sha256(head)
    for name, data in tree:
        checkout.update(name.encode() + b"\0-" + hashlib.sha256(data).digest() + b"\0")
    contract = {"checkout_sha256": checkout.hexdigest()}
    entries = [("head", head), ("index", b"index"), ("objects.pack", b"pack"),
               ("contract.json", json.dumps(contract, sort_keys=True).encode()),
               *(("tree/" + name, data) for name, data in tree)]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in change(entries):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return buf.getvalue(), contract, template


def verify(raw, contract, template):
    verifier.verify(io.BytesIO(raw), len(raw), hashlib.sha256(raw).hexdigest(), contract, template)


class Verification(unittest.TestCase):
    def test_each_missing_or_replaced_pin_fails_watchdog(self):
        c = gate.campaign(control)
        row = gate.registration(control, c)
        sdk = gate.timer_services(control, c, row)
        with patch.object(control.time, "time", return_value=c["start_epoch"] + 60):
            control.verify_cloud_timer(c, sdk)
            for pin in gate.PINS:
                missing = c.copy()
                del missing[pin]
                for wrong in (missing, dict(c, **{pin: "another-generation"})):
                    with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, "generation is unbound"):
                        control.verify_cloud_timer(wrong, sdk)

    def test_compressed_limit_and_bounded_short_reads(self):
        raw, contract, template = archive()
        class ShortReads(io.BytesIO):
            def read(stream, n=-1):
                self.assertGreater(n, 0)
                self.assertLessEqual(n, verifier.CHUNK)
                return super().read(min(n, 13))
        with patch.object(verifier, "MAX_COMPRESSED", len(raw)):
            verifier.verify(ShortReads(raw), len(raw), hashlib.sha256(raw).hexdigest(), contract, template)
            with self.assertRaisesRegex(ValueError, "compressed provision size"):
                verify(raw + b"x", contract, template)
        with patch.object(verifier.gzip, "GzipFile", side_effect=AssertionError("decoded unverified input")):
            for body, digest in ((raw[:-1], hashlib.sha256(raw).hexdigest()),
                                 (raw + b"x", hashlib.sha256(raw).hexdigest()), (raw, "0" * 64)):
                with self.assertRaises(ValueError):
                    verifier.verify(ShortReads(body), len(raw), digest, contract, template)

    def test_entire_expanded_stream_is_bounded_through_gzip_eof(self):
        raw, contract, template = archive()
        decoded = gzip.decompress(raw)
        with patch.object(verifier, "MAX_EXPANDED", len(decoded)):
            verify(raw, contract, template)
            with self.assertRaisesRegex(ValueError, "expanded tar exceeds limit"):
                verify(gzip.compress(decoded + b"\0"), contract, template)
        for invalid in (raw[:-3], gzip.compress(decoded + b"x"), gzip.compress(decoded[:600])):
            with self.assertRaises((ValueError, OSError, EOFError, tarfile.TarError)):
                verify(invalid, contract, template)

    def test_archive_layout_content_and_projection(self):
        raw, contract, template = archive()
        with self.assertRaisesRegex(ValueError, "installed bundle contract differs"):
            verify(raw, dict(contract, control_id="other"), template)
        with self.assertRaisesRegex(ValueError, "bootstrap document differs"):
            verify(raw, contract, template + b"x")
        for change in (lambda entries: entries + [entries[-1]],
                       lambda entries: entries + [("tree/z/../other", b"x")],
                       lambda entries: entries[:-1],
                       lambda entries: entries[:4] + list(reversed(entries[4:]))):
            with self.assertRaises(ValueError):
                verify(*archive(change))
        with patch.object(verifier, "MAX_MEMBERS", 4), self.assertRaisesRegex(ValueError, "too many archive members"):
            verify(raw, contract, template)


if __name__ == "__main__":
    unittest.main()
