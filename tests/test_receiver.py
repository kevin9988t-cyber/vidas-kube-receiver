import importlib.machinery
import importlib.util
import json
import queue
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch


SOURCE = next(Path(__file__).resolve().parents[1].glob("*/vidas_kube_receiver.pyw"))
loader = importlib.machinery.SourceFileLoader("vidas_kube_receiver", str(SOURCE))
spec = importlib.util.spec_from_loader(loader.name, loader)
app = importlib.util.module_from_spec(spec)
loader.exec_module(app)
REQUEST = next(SOURCE.parent.glob("*.xml")).read_bytes()
RESULT = b'''<aiMessage xmlns="urn:test">
  <specimenResult><specimen><specimenIdentifier>SAMPLE001</specimenIdentifier></specimen>
    <result><value>123</value><interpretation><name>example</name></interpretation></result>
  </specimenResult>
</aiMessage>'''


class FakeFTP:
    def __init__(self, results=None):
        self.results = results or {}
        self.downloads = []
        self.uploads = []
        self.after_upload = lambda: None

    def nlst(self, directory):
        assert directory == "/upload"
        return list(self.results)

    def retrbinary(self, command, write):
        name = command.removeprefix("RETR /upload/")
        self.downloads.append(name)
        write(self.results[name])

    def storbinary(self, command, stream):
        self.uploads.append((command, stream.read()))
        self.after_upload()

    def quit(self):
        pass


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        paths = {
            "DATA_DIR": root,
            "INBOX": root / "results",
            "PENDING": root / "pending",
            "SENT": root / "sent",
            "UNCONFIRMED": root / "unconfirmed",
            "CONFIRMED": root / "confirmed",
            "LOG_PATH": root / "ftp.log",
            "JSONL_PATH": root / "results.jsonl",
        }
        patcher = patch.multiple(app, **paths)
        patcher.start()
        self.addCleanup(patcher.stop)

    def receiver(self):
        settings = {
            "host": "instrument.invalid", "port": 21, "username": "fake", "password": "fake",
            "passive": True, "poll_seconds": 10,
        }
        return app.Receiver(settings, queue.Queue(), threading.Event())

    def records(self):
        return [json.loads(line) for line in app.JSONL_PATH.read_text(encoding="utf-8").splitlines()]

    def test_invalid_xml_does_not_block_later_result_or_outbound_poll(self):
        receiver = self.receiver()
        ftp = FakeFTP({"bad.xml": b"<truncated", "good.xml": RESULT})
        (app.PENDING / "request.xml").write_bytes(REQUEST)
        with patch.object(app, "ftp_connect", return_value=ftp), patch.object(receiver.stop, "wait", side_effect=lambda _: receiver.stop.set()):
            receiver.run()
        self.assertEqual(ftp.downloads, ["bad.xml", "good.xml"])
        self.assertEqual(ftp.uploads, [("STOR /download/request.xml", REQUEST)])
        self.assertEqual([record["filename"] for record in self.records()], ["good.xml"])
        self.assertFalse((app.INBOX / "bad.xml").exists())
        self.assertIn("bad.xml", app.LOG_PATH.read_text(encoding="utf-8"))

        ftp.results["bad.xml"] = RESULT
        receiver.retrieve_results(ftp)
        self.assertEqual([record["filename"] for record in self.records()], ["good.xml", "bad.xml"])

    def test_recovers_original_file_after_index_write_failure_and_restart(self):
        ftp = FakeFTP({"first.xml": RESULT})
        writer = app.write_atomically

        def fail_index(path, content):
            if path == app.JSONL_PATH:
                raise PermissionError("fake index lock")
            writer(path, content)

        with patch.object(app, "write_atomically", side_effect=fail_index):
            self.receiver().retrieve_results(ftp)
        self.assertEqual((app.INBOX / "first.xml").read_bytes(), RESULT)
        self.assertFalse(app.JSONL_PATH.exists())

        ftp.results.clear()
        restarted = self.receiver()
        restarted.retrieve_results(ftp)
        restarted.retrieve_results(ftp)
        self.assertEqual([record["filename"] for record in self.records()], ["first.xml"])
        self.assertEqual(ftp.downloads, ["first.xml"])

    def test_stop_during_result_download_never_starts_an_upload(self):
        receiver = self.receiver()
        ftp = FakeFTP({"result.xml": RESULT})
        queued = app.PENDING / "stopped.xml"
        queued.write_bytes(REQUEST)
        original_retrbinary = ftp.retrbinary

        def receive_and_stop(*args):
            original_retrbinary(*args)
            receiver.stop.set()

        with patch.object(ftp, "retrbinary", side_effect=receive_and_stop), patch.object(app, "ftp_connect", return_value=ftp):
            receiver.run()

        self.assertEqual(ftp.uploads, [])
        self.assertEqual(queued.read_bytes(), REQUEST)
        self.assertEqual((app.INBOX / "result.xml").read_bytes(), RESULT)

    def test_stop_after_staging_restores_the_unsent_request(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        queued = app.PENDING / "stopped.xml"
        queued.write_bytes(REQUEST)
        original_read = Path.read_bytes

        def read_and_stop(path):
            content = original_read(path)
            if path.parent.parent == app.UNCONFIRMED:
                receiver.stop.set()
            return content

        with patch.object(Path, "read_bytes", read_and_stop):
            receiver.send_requests(ftp)

        self.assertEqual(ftp.uploads, [])
        self.assertEqual(queued.read_bytes(), REQUEST)
        self.assertEqual(list(app.UNCONFIRMED.iterdir()), [])

    def test_stop_during_upload_finishes_inflight_job_only(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        ftp.after_upload = receiver.stop.set
        (app.PENDING / "first.xml").write_bytes(REQUEST)
        second = app.PENDING / "second.xml"
        second.write_bytes(REQUEST)

        receiver.send_requests(ftp)

        self.assertEqual(ftp.uploads, [("STOR /download/first.xml", REQUEST)])
        self.assertEqual((app.SENT / "first.xml").read_bytes(), REQUEST)
        self.assertEqual(second.read_bytes(), REQUEST)

    def test_stop_after_staging_does_not_overwrite_new_same_name_file(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        queued = app.PENDING / "stopped.xml"
        queued.write_bytes(REQUEST)
        original_read = Path.read_bytes

        def read_and_stop(path):
            content = original_read(path)
            if path.parent.parent == app.UNCONFIRMED:
                queued.write_bytes(b"new queued content")
                receiver.stop.set()
            return content

        with patch.object(Path, "read_bytes", read_and_stop):
            receiver.send_requests(ftp)

        self.assertEqual(ftp.uploads, [])
        self.assertEqual(queued.read_bytes(), b"new queued content")
        original, = app.UNCONFIRMED.glob("*/stopped.xml")
        self.assertEqual(original.read_bytes(), REQUEST)

    def test_local_index_recovers_on_start_even_if_ftp_is_unavailable(self):
        receiver = self.receiver()
        (app.INBOX / "local.xml").write_bytes(RESULT)
        with patch.object(app, "ftp_connect", side_effect=ConnectionError("fake offline")), patch.object(receiver.stop, "wait", side_effect=lambda _: receiver.stop.set()):
            receiver.run()
        self.assertEqual([record["filename"] for record in self.records()], ["local.xml"])

    def test_reused_result_filename_keeps_old_and_new_content(self):
        receiver = self.receiver()
        ftp = FakeFTP({"reused.xml": RESULT})
        receiver.retrieve_results(ftp)
        (app.INBOX / "reused.xml").unlink()
        ftp.results["reused.xml"] = RESULT.replace(b"123", b"456")
        restarted = self.receiver()
        restarted.retrieve_results(ftp)
        restarted.retrieve_results(ftp)
        recorded = [(record["filename"], record["specimens"][0]["tests"][0]["value"]) for record in self.records()]
        self.assertEqual(recorded, [("reused.xml", "123 | example"), ("reused.xml", "456 | example")])

    def test_idle_poll_skips_raw_reads_but_changed_files_and_failed_writes_retry(self):
        receiver = self.receiver()
        local = app.INBOX / "local.xml"
        local.write_bytes(RESULT)
        receiver.retrieve_results(FakeFTP())

        with patch.object(Path, "read_bytes", side_effect=AssertionError("idle poll read raw content")):
            receiver.retrieve_results(FakeFTP())

        local.write_bytes(RESULT.replace(b"123", b"4567"))
        with patch.object(app, "write_atomically", side_effect=PermissionError("fake index lock")) as write:
            receiver.retrieve_results(FakeFTP())
        write.assert_called_once()
        self.assertEqual(len(self.records()), 1)

        receiver.retrieve_results(FakeFTP())
        values = [record["specimens"][0]["tests"][0]["value"] for record in self.records()]
        self.assertEqual(values, ["123 | example", "4567 | example"])

        app.JSONL_PATH.unlink()
        receiver.retrieve_results(FakeFTP())
        self.assertEqual([record["filename"] for record in self.records()], ["local.xml"])
        self.assertEqual(self.records()[0]["specimens"][0]["tests"][0]["value"], "4567 | example")

    def test_next_poll_recovers_index_removed_immediately_after_commit(self):
        receiver = self.receiver()
        (app.INBOX / "local.xml").write_bytes(RESULT)
        replace = Path.replace

        def remove_after_write(path, target):
            published = replace(path, target)
            if target == app.JSONL_PATH:
                published.unlink()
            return published

        with patch.object(Path, "replace", new=remove_after_write):
            receiver.retrieve_results(FakeFTP())
        self.assertFalse(app.JSONL_PATH.exists())

        receiver.retrieve_results(FakeFTP())
        self.assertEqual([record["filename"] for record in self.records()], ["local.xml"])

    def test_torn_legacy_index_rebuild_keeps_good_rows_and_drops_replays(self):
        receiver = self.receiver()
        old = app.parse_result(RESULT, "old.xml")
        later = app.parse_result(RESULT, "later.xml")
        (app.INBOX / "missing.xml").write_bytes(RESULT)
        lines = [json.dumps(old), '{"filename":"missing.xml",', json.dumps(later), json.dumps(old)]
        app.JSONL_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

        receiver.retrieve_results(FakeFTP())
        self.receiver().retrieve_results(FakeFTP())
        self.assertEqual([record["filename"] for record in self.records()], ["old.xml", "later.xml", "missing.xml"])
        self.assertEqual(self.records()[:2], [old, later])
        self.assertEqual(self.records()[2]["specimens"][0]["tests"][0]["value"], "123 | example")

    def test_successful_stor_is_not_repeated_after_archive_failure(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        original = app.PENDING / "request.xml"
        original.write_bytes(REQUEST)
        previous = app.SENT / original.name
        previous.write_bytes(b"existing archive")
        rename = Path.rename

        def fail_archive(path, target):
            if target.parent == app.SENT:
                raise PermissionError("fake archive lock")
            return rename(path, target)

        with patch.object(Path, "rename", new=fail_archive):
            receiver.send_requests(ftp)
        self.assertFalse(original.exists())
        self.assertEqual([path.read_bytes() for path in app.CONFIRMED.glob("*/*.xml")], [REQUEST])

        self.receiver().send_requests(ftp)
        self.assertEqual(ftp.uploads, [("STOR /download/request.xml", REQUEST)])
        self.assertEqual(previous.read_bytes(), b"existing archive")
        self.assertEqual([p.read_bytes() for p in app.SENT.glob("request_*.xml")], [REQUEST])
        self.assertFalse(list(app.CONFIRMED.iterdir()))

    def test_lost_stor_reply_retains_original_and_blocks_same_name(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        queued = app.PENDING / "request.xml"
        queued.write_bytes(REQUEST)

        def lose_reply():
            raise ConnectionResetError("fake lost response after remote write")

        ftp.after_upload = lose_reply
        with self.assertRaises(ConnectionResetError):
            receiver.send_requests(ftp)
        self.assertEqual([path.read_bytes() for path in app.UNCONFIRMED.glob("*/*.xml")], [REQUEST])
        queued.write_bytes(REQUEST)
        restarted = self.receiver()
        restarted.send_requests(ftp)
        self.assertEqual(ftp.uploads, [("STOR /download/request.xml", REQUEST)])
        self.assertTrue(queued.exists())
        self.assertFalse(list(app.SENT.iterdir()))

    def test_acknowledged_stor_without_local_receipt_stays_pending_confirmation(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        (app.PENDING / "request.xml").write_bytes(REQUEST)
        rename = Path.rename

        def fail_receipt(path, target):
            if target.parent == app.CONFIRMED:
                raise PermissionError("fake receipt failure")
            return rename(path, target)

        with patch.object(Path, "rename", new=fail_receipt):
            receiver.send_requests(ftp)
        self.assertEqual([path.read_bytes() for path in app.UNCONFIRMED.glob("*/*.xml")], [REQUEST])
        self.receiver().send_requests(ftp)
        self.assertEqual(ftp.uploads, [("STOR /download/request.xml", REQUEST)])
        self.assertFalse(list(app.SENT.iterdir()))

    def test_request_changed_after_validation_is_not_sent(self):
        receiver = self.receiver()
        ftp = FakeFTP()
        queued = app.PENDING / "request.xml"
        queued.write_bytes(REQUEST)
        changed = b"<not-validated>"
        verify = app.validate_request

        def change_after_validation(content, name):
            verify(content, name)
            queued.write_bytes(changed)

        with patch.object(app, "validate_request", side_effect=change_after_validation):
            receiver.send_requests(ftp)
        self.assertEqual(ftp.uploads, [])
        self.assertEqual([path.read_bytes() for path in app.UNCONFIRMED.glob("*/*.xml")], [changed])

    def test_competing_workers_only_transfer_the_same_queued_file_once(self):
        workers = [self.receiver(), self.receiver()]
        (app.PENDING / "request.xml").write_bytes(REQUEST)
        verify = app.validate_request
        ready = threading.Barrier(2, timeout=5)
        ftp = FakeFTP()

        def validate_both(content, name):
            verify(content, name)
            ready.wait()

        with patch.object(app, "validate_request", side_effect=validate_both), ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(worker.send_requests, ftp) for worker in workers]
            for result in results:
                result.result(timeout=15)
        self.assertEqual(ftp.uploads, [("STOR /download/request.xml", REQUEST)])
        self.assertEqual((app.SENT / "request.xml").read_bytes(), REQUEST)


if __name__ == "__main__":
    unittest.main()
