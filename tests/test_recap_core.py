import tempfile
from pathlib import Path
import unittest
from uuid import UUID, uuid4

from app.recap_bridge.core import Bridge, Gate, MAX_BYTES, Principal, Receipt, Rejected, Report


class FakeMinutes:
    def __init__(self):
        self.uploads, self.jobs, self.reads = [], {}, []
        self.lose_reply = False
        self.next_report = Report("queued", "must not appear")

    def upload(self, request):
        self.uploads.append(request)
        if request.import_session in self.jobs:
            old, mid = self.jobs[request.import_session]
            assert old == request
        else:
            mid = str(uuid4())
            self.jobs[request.import_session] = (request, mid)
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError("synthetic secret that must not surface")
        return Receipt(mid, "queued")

    def report(self, mid, report_type):
        assert mid in [x[1] for x in self.jobs.values()]
        assert report_type == "tldr"
        self.reads.append(mid)
        return self.next_report


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = FakeMinutes()
        self.gate = Gate(True, True, True, True)
        self.audiences = {
            "good": Principal("recap", "owner_1", True, True),
            "other": Principal("recap", "owner_2", True, True),
            "group": Principal("recap", "owner_1", False, True),
            "first": Principal("minutes", "owner_1", True, True),
            "unverified": Principal("recap", "owner_1", True, False),
        }
        self.build()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self):
        self.bridge = Bridge(Path(self.tmp.name), UUID(int=17), "owner_1", "tldr",
                             self.audiences.__getitem__, lambda: self.gate, self.backend)

    def submit(self, key="fake_1", suffix=".wav", data=b"SYNTHETIC", principal="good"):
        return self.bridge.submit(principal, key, suffix, data)

    def test_only_owner_second_bot_private_verified(self):
        for credential in ("other", "group", "first", "unverified", "unknown"):
            with self.subTest(credential=credential):
                with self.assertRaisesRegex(Rejected, "^not_allowed$"):
                    self.submit(principal=credential)
                with self.assertRaisesRegex(Rejected, "^not_allowed$"):
                    self.bridge.result(credential, "fake_1")
        self.assertEqual(self.backend.uploads, [])
        self.assertEqual(self.backend.reads, [])

    def test_first_bot_cannot_read_even_real_owned_job(self):
        self.submit()
        self.backend.next_report = Report("ready", "synthetic private report")
        for c in ("first", "other", "group"):
            with self.assertRaisesRegex(Rejected, "^not_allowed$"):
                self.bridge.result(c, "fake_1")
        self.assertEqual(self.backend.reads, [])
        self.assertEqual(self.bridge.result("good", "fake_1").content, "synthetic private report")

    def test_exact_contract_and_known_duplicate_without_new_submit(self):
        first = self.submit()
        self.gate = None
        self.assertEqual(first, self.submit())
        self.assertEqual(len(self.backend.uploads), 1)
        upload = self.backend.uploads[0]
        self.assertEqual(str(UUID(upload.import_session)), upload.import_session)
        self.assertEqual(upload.fields()["analysis_types"], '["tldr"]')
        self.assertEqual(upload.fields()["recording_complete"], "true")
        self.assertEqual(first.status, "accepted")

    def test_changed_content_or_metadata_conflicts(self):
        self.submit()
        for data, suffix in ((b"changed", ".wav"), (b"SYNTHETIC", ".mp3")):
            with self.assertRaisesRegex(Rejected, "^payload_conflict$"):
                self.submit(suffix=suffix, data=data)
        self.assertEqual(len(self.backend.uploads), 1)

    def test_timeout_restart_and_idempotent_retry_after_server_accepts(self):
        self.backend.lose_reply = True
        with self.assertRaisesRegex(Rejected, "^submission_uncertain$"):
            self.submit()
        self.assertEqual(len(self.backend.jobs), 1)
        self.build()
        self.assertEqual(self.bridge.result("good", "fake_1").status, "submission_uncertain")
        with self.assertRaisesRegex(Rejected, "^in_flight$"):
            self.submit(key="different")
        with self.assertRaisesRegex(Rejected, "^payload_conflict$"):
            self.submit(data=b"changed")
        self.gate = Gate(False, True, True, True)
        with self.assertRaisesRegex(Rejected, "^admission_not_proven$"):
            self.submit()
        self.gate = Gate(True, True, True, True)
        self.assertEqual(self.submit().meeting_id, list(self.backend.jobs.values())[0][1])
        self.assertEqual(len(self.backend.jobs), 1)
        self.assertEqual(len(self.backend.uploads), 2)
        self.assertEqual(self.backend.uploads[0].import_session, self.backend.uploads[1].import_session)

    def test_all_gate_dimensions_positive_or_no_side_effect(self):
        for idx in range(4):
            flags = [True] * 4
            flags[idx] = False
            self.gate = Gate(*flags)
            with self.assertRaisesRegex(Rejected, "^admission_not_proven$"):
                self.submit()
        self.gate = None
        with self.assertRaisesRegex(Rejected, "^admission_not_proven$"):
            self.submit()
        self.assertEqual(self.backend.uploads, [])

    def test_media_cap_formats_empty_and_malformed_id(self):
        for data, suffix in ((b"", ".wav"), (b"x", ".exe"), (b"\0" * (MAX_BYTES + 1), ".wav"), (b"x", None)):
            with self.assertRaisesRegex(Rejected, "^invalid_media$"):
                self.submit(data=data, suffix=suffix)
        with self.assertRaisesRegex(Rejected, "^invalid_media_key$"):
            self.submit(key="../other")
        self.assertEqual(self.backend.uploads, [])

    def test_one_inflight_and_report_requires_nonempty_result(self):
        self.submit()
        self.assertEqual(self.bridge.result("good", "fake_1"), Report("queued"))
        with self.assertRaisesRegex(Rejected, "^in_flight$"):
            self.submit(key="second")
        self.backend.next_report = Report("ready", " ")
        with self.assertRaisesRegex(Rejected, "^empty_report$"):
            self.bridge.result("good", "fake_1")
        with self.assertRaisesRegex(Rejected, "^in_flight$"):
            self.submit(key="second")
        self.backend.next_report = Report("ready", "synthetic report")
        self.assertEqual(self.bridge.result("good", "fake_1").content, "synthetic report")
        self.assertEqual(self.submit(key="second").status, "accepted")

    def test_registry_persists_no_audio_or_report_content(self):
        media = b"synthetic media marker abc"
        report = "synthetic content marker def"
        self.submit(data=media)
        self.backend.next_report = Report("ready", report)
        self.bridge.result("good", "fake_1")
        registry = Path(self.tmp.name) / "registry.sqlite"
        self.assertEqual(registry.stat().st_mode & 0o777, 0o600)
        storage = registry.read_bytes()
        self.assertNotIn(media, storage)
        self.assertNotIn(report.encode(), storage)

    def test_failed_report_never_returns_partial_payload(self):
        self.submit()
        self.backend.next_report = Report("failed", "partial unwanted")
        self.assertEqual(self.bridge.result("good", "fake_1"), Report("failed"))
        self.assertEqual(self.submit(key="second").status, "accepted")


if __name__ == "__main__":
    unittest.main()
