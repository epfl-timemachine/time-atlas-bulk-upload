"""Failure cases of ta_upload.py against an in-memory API. Run with: uv run --with httpx python -m unittest discover tests"""

from __future__ import annotations

import functools
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import uuid
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ta_upload

TEAM = "11111111-1111-1111-1111-111111111111"


class FakeApi:
    """Stores uploads in memory. Each test sets the failures it needs."""

    def __init__(self):
        self.files: list[dict] = []
        self.posts = 0
        self.lose_post_responses = 0
        self.lost_response_error = httpx.ReadError
        self.fail_listings = False
        self.malformed_listings = False
        self.malformed_entries = False
        self.bad_success_json = set()
        self.errors_before_store: list[Exception] = []
        self.statuses_after_store: list[int] = []
        self.commit_late = False
        self.late: list[dict] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return self.list(request)
        return self.store(request)

    def list(self, request: httpx.Request) -> httpx.Response:
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode(), keep_blank_values=True).items()}
        if self.fail_listings and "folder" in query:
            return httpx.Response(503, json={"message": "unavailable"})
        if self.malformed_listings and "folder" in query:
            return httpx.Response(200, json={"message": "listing unavailable"})
        if self.malformed_entries and "folder" in query:
            rows = [{k: v for k, v in f.items() if k != "original_filename"} for f in self.files]
            return httpx.Response(200, json={"data": rows, "meta": {"last_page": 1}})
        rows_before = list(self.files)
        self.files.extend(self.late)
        self.late.clear()
        folder = query.get("folder") or None
        rows = [f for f in rows_before if f["virtual_folder_path"] == folder] if "folder" in query else rows_before
        per_page, page = int(query.get("per_page", 50)), int(query.get("page", 1))
        last = max(1, -(-len(rows) // per_page))
        return httpx.Response(
            200, json={"data": rows[(page - 1) * per_page : page * per_page], "meta": {"last_page": last}}
        )

    def store(self, request: httpx.Request) -> httpx.Response:
        self.posts += 1
        if self.errors_before_store:
            raise self.errors_before_store.pop(0)
        body = request.read()
        message = BytesParser(policy=HTTP).parsebytes(
            b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + body
        )
        fields = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        content = fields["file"].get_payload(decode=True)
        folder_part = fields.get("virtual_folder_path")
        entry = {
            "uuid": str(uuid.uuid4()),
            "original_filename": fields["file"].get_filename(),
            "virtual_folder_path": folder_part.get_payload(decode=True).decode() if folder_part else None,
            "size_bytes": len(content),
            "checksum_sha256": hashlib.sha256(content).hexdigest(),
        }
        (self.late if self.commit_late else self.files).append(entry)
        if self.statuses_after_store:
            return httpx.Response(self.statuses_after_store.pop(0), json={"message": "bad gateway"})
        if self.lose_post_responses:
            self.lose_post_responses -= 1
            raise self.lost_response_error("connection lost after the server stored the file")
        if entry["original_filename"] in self.bad_success_json:
            return httpx.Response(201, content=b"<html>not json</html>")
        return httpx.Response(201, json={"data": entry})


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.logs = self.root / "logs"
        self.api = FakeApi()
        transport = httpx.MockTransport(self.api.handle)
        for patch in (
            mock.patch.object(ta_upload, "Api", functools.partial(ta_upload.Api, transport=transport)),
            mock.patch.object(ta_upload, "RETRY_CHECK_DELAY", 0),
            mock.patch.object(ta_upload, "retry_delay", lambda failures: 0),
            mock.patch.object(ta_upload.time, "sleep", lambda seconds: None),
            mock.patch.dict(os.environ, {"TIME_ATLAS_TOKEN": "secret"}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, relative: str, content: bytes) -> Path:
        path = self.source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def run_upload(self, *extra: str) -> tuple[int, list[dict]]:
        argv = [str(self.source), "--api", "http://api.test/v1", "--team", TEAM, "--quiet", "--log-folder", str(self.logs)]
        with mock.patch("sys.stdout"):
            code = ta_upload.main([*argv, *extra])
        (log,) = self.logs.iterdir()
        records = [json.loads(line) for line in log.read_text().splitlines()]
        log.unlink()
        return code, records

    @staticmethod
    def statuses(records: list[dict]) -> dict:
        return records[-1]["statuses"]

    def test_lost_response_finds_the_stored_file_without_sending_it_again(self):
        self.write("a.jpg", b"a" * 100)
        self.api.lose_post_responses = 1
        code, records = self.run_upload()
        self.assertEqual(code, 0)
        self.assertTrue(records[-2]["recovered"])
        self.assertEqual(self.api.posts, 1)
        self.assertEqual(self.statuses(records), {"uploaded": 1})

    def test_failed_check_after_lost_response_does_not_send_the_file_again(self):
        self.write("a.jpg", b"a" * 100)
        self.api.lose_post_responses = 1
        self.api.fail_listings = True
        code, records = self.run_upload("--no-skip")
        self.assertEqual(code, 1)
        self.assertEqual(self.api.posts, 1)
        self.assertEqual(self.statuses(records), {"failed": 1})
        self.assertIn("The next run will check", records[-2]["error"])

    def test_file_stored_after_the_check_is_not_sent_again(self):
        self.write("a.jpg", b"a" * 100)
        self.api.lose_post_responses = 1
        self.api.commit_late = True
        code, records = self.run_upload()
        self.assertEqual((code, self.api.posts), (1, 1))
        self.assertIn("not sent again", records[-2]["error"])
        self.api.commit_late = False
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records), self.api.posts), (0, {"exists": 1}, 1))

    def test_malformed_listing_is_not_taken_for_a_missing_file(self):
        self.write("a.jpg", b"a" * 100)
        self.api.lose_post_responses = 1
        self.api.malformed_listings = True
        code, records = self.run_upload("--no-skip")
        self.assertEqual((code, self.statuses(records), self.api.posts), (1, {"failed": 1}, 1))
        self.assertIn("unexpected listing", records[-2]["error"])

    def test_gateway_error_is_checked_and_not_sent_again(self):
        self.write("a.jpg", b"a" * 100)
        self.api.statuses_after_store = [502]
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records), self.api.posts), (0, {"uploaded": 1}, 1))

    def test_unavailable_after_store_is_checked_and_not_sent_again(self):
        self.write("a.jpg", b"a" * 100)
        self.api.statuses_after_store = [503]
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records), self.api.posts), (0, {"uploaded": 1}, 1))

    def test_listing_with_malformed_entries_stops_the_run(self):
        self.write("a.jpg", b"a" * 100)
        self.run_upload()
        self.api.malformed_entries = True
        with mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            code = ta_upload.main([str(self.source), "--api", "http://api.test/v1", "--team", TEAM, "--log-folder", str(self.logs)])
        self.assertEqual((code, self.api.posts), (2, 1))

    def test_write_error_after_store_is_found_without_sending_again(self):
        self.write("a.jpg", b"a" * 100)
        self.api.lose_post_responses = 1
        self.api.lost_response_error = httpx.WriteError
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records), self.api.posts), (0, {"uploaded": 1}, 1))

    def test_write_error_before_store_is_retried(self):
        self.write("a.jpg", b"a" * 100)
        self.api.errors_before_store = [httpx.WriteError("connection reset while sending")]
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records), self.api.posts), (0, {"uploaded": 1}, 2))
        self.assertEqual(len(self.api.files), 1)

    def test_connection_error_before_sending_is_retried(self):
        self.write("a.jpg", b"a" * 100)
        self.api.errors_before_store = [httpx.ConnectError("refused")]
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records), self.api.posts), (0, {"uploaded": 1}, 2))
        self.assertEqual(len(self.api.files), 1)

    def test_resume_skips_identical_files(self):
        self.write("maps/a.jpg", b"a" * 100)
        self.run_upload()
        code, records = self.run_upload("--verify")
        self.assertEqual(code, 0)
        self.assertEqual(self.statuses(records), {"exists": 1})

    def test_verify_reports_a_changed_file_of_the_same_size(self):
        path = self.write("maps/a.jpg", b"a" * 100)
        self.run_upload()
        path.write_bytes(b"b" * 100)
        code, records = self.run_upload()
        self.assertEqual((code, self.statuses(records)), (0, {"exists": 1}))
        code, records = self.run_upload("--verify")
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(records), {"conflict": 1})
        self.assertEqual(self.api.posts, 1)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read any folder")
    def test_unreadable_folder_makes_the_run_fail(self):
        self.write("ok/a.jpg", b"a" * 100)
        self.write("locked/b.jpg", b"b" * 100)
        locked = self.source / "locked"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        code, records = self.run_upload()
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(records), {"unreadable": 1, "uploaded": 1})

    def test_unexpected_error_in_one_upload_is_logged_and_the_others_go_on(self):
        for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
            self.write(name, name.encode() * 50)
        self.api.bad_success_json = {"b.jpg"}
        code, records = self.run_upload()
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(records), {"uploaded": 3, "failed": 1})
        failed = [r for r in records if r.get("status") == "failed"]
        self.assertEqual(failed[0]["name"], "b.jpg")
        self.assertIn("unexpected error", failed[0]["error"])


    def test_interrupt_during_verify_stops_without_reading_every_file(self):
        for index in range(20):
            self.write(f"f{index}.jpg", bytes([index]) * 100)
        self.run_upload()
        reads = []

        def interrupted_read(path):
            reads.append(path)
            if len(reads) == 3:
                raise KeyboardInterrupt
            return hashlib.sha256(path.read_bytes()).hexdigest()

        with mock.patch.object(ta_upload, "file_sha256", interrupted_read), mock.patch("sys.stderr"):
            code = ta_upload.main(
                [str(self.source), "--api", "http://api.test/v1", "--team", TEAM, "--verify", "--quiet", "--concurrency", "1",
                 "--log-folder", str(self.logs)]
            )
        self.assertEqual(code, 130)
        self.assertLess(len(reads), 20)

    def test_verify_reports_copies_of_the_same_file(self):
        self.write("a.jpg", b"a" * 100)
        self.run_upload()
        self.api.files.append({**self.api.files[0], "uuid": "extra-copy"})
        code, records = self.run_upload("--verify")
        self.assertEqual((code, self.statuses(records)), (1, {"duplicate": 1}))
        self.assertIn("extra-copy (identical copy)", records[-2]["error"])

    def test_verify_reports_an_older_version_next_to_the_current_file(self):
        path = self.write("a.jpg", b"a" * 100)
        self.run_upload()
        old_uuid = self.api.files[0]["uuid"]
        path.write_bytes(b"b" * 100)
        self.run_upload("--no-skip")
        code, records = self.run_upload("--verify")
        self.assertEqual((code, self.statuses(records)), (1, {"duplicate": 1}))
        self.assertIn(f"{old_uuid} (other content)", records[-2]["error"])


class ProgressTest(unittest.TestCase):
    def test_progress_counts_bytes_of_uploads_still_running(self):
        stats = ta_upload.Stats(total_files=2, total_bytes=20_000_000)
        reader = ta_upload.HashingReader(io.BytesIO(b"x" * 10_000_000))
        with stats.sending(reader):
            reader.read(10_000_000)
            line = stats.progress()
        self.assertIn("0/2 files | 0.01 GB/0.02 GB", line)
        self.assertNotIn("ETA unknown", line)
        self.assertNotIn(" 0.0 MB/s average", line)


    def test_failed_attempts_do_not_count_as_progress(self):
        stats = ta_upload.Stats(total_files=1, total_bytes=20_000_000)
        for _ in range(3):
            reader = ta_upload.HashingReader(io.BytesIO(b"x" * 20_000_000))
            with stats.sending(reader):
                reader.read(20_000_000)
            stats.retried()
        line = stats.progress()
        self.assertIn("0/1 files | 0.00 GB/0.02 GB | 0.0 MB/s average, 0.0 MB/s last 5 min | ETA unknown", line)
        self.assertIn("3 retries", line)

    def test_recovered_upload_counts_as_progress_without_a_retry(self):
        stats = ta_upload.Stats(total_files=1, total_bytes=20_000_000)
        reader = ta_upload.HashingReader(io.BytesIO(b"x" * 20_000_000))
        item = ta_upload.Item(Path("a.jpg"), None, 20_000_000)
        with stats.sending(reader):
            reader.read(20_000_000)
        stats.add(item, {"status": "uploaded", "seconds": 2.0, "recovered": True})
        line = stats.progress()
        self.assertIn("1/1 files | 0.02 GB/0.02 GB", line)
        self.assertNotIn(" 0.0 MB/s average", line)
        self.assertNotIn("retries", line)

    def test_successful_uploads_after_a_failed_attempt_show_their_rate(self):
        clock = [0.0]
        with mock.patch.object(ta_upload.time, "monotonic", lambda: clock[0]):
            stats = ta_upload.Stats(total_files=10, total_bytes=200_000_000)
            failed = ta_upload.HashingReader(io.BytesIO(b"x" * 50_000_000))
            with stats.sending(failed):
                failed.read(50_000_000)
                clock[0] = 60.0
                stats.progress()
            for _ in range(3):
                reader = ta_upload.HashingReader(io.BytesIO(b"y" * 10_000_000))
                with stats.sending(reader) as attempt:
                    reader.read(10_000_000)
                    attempt.stored = True
                clock[0] += 10.0
            line = stats.progress()
        self.assertIn("1.0 MB/s last 5 min", line)
        self.assertNotIn("ETA unknown", line)

    def test_rate_limit_pause_is_shown(self):
        stats = ta_upload.Stats(total_files=1, total_bytes=1)
        stats.throttle = ta_upload.Throttle(threading.Event())
        stats.throttle.pause(120)
        self.assertRegex(stats.progress(), r"paused for the rate limit, (1m5\d|2m00)s left")


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env_file = Path(self.tmp.name) / "upload.env"
        patch = mock.patch.dict(os.environ, {}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def parse(self, content: str, *argv: str):
        self.env_file.write_text(content)
        return ta_upload.parse_args(["--env-file", str(self.env_file), *argv])

    def test_env_file_gives_all_settings(self):
        args = self.parse(
            "# upload settings\n"
            "TIME_ATLAS_LOCAL_FOLDER=/data/images\n"
            "export TIME_ATLAS_API='https://api.test/v1'\n"
            'TIME_ATLAS_TEAM="team-uuid"\n'
            "TIME_ATLAS_TEAM_FOLDER=collections/maps\n"
            "TIME_ATLAS_TOKEN=secret\n"
        )
        self.assertEqual(
            (args.source, args.api, args.team, args.team_folder, ta_upload.read_token(args), args.log_folder),
            (Path("/data/images"), "https://api.test/v1", "team-uuid", "collections/maps", "secret", Path("logs")),
        )

    def test_command_line_wins_over_environment_which_wins_over_the_file(self):
        os.environ["TIME_ATLAS_TEAM_FOLDER"] = "from/environment"
        os.environ["TIME_ATLAS_TEAM"] = "environment-team"
        args = self.parse(
            "TIME_ATLAS_LOCAL_FOLDER=/data\nTIME_ATLAS_API=https://api.test/v1\nTIME_ATLAS_TEAM=file-team\n"
            "TIME_ATLAS_TEAM_FOLDER=from/file\n",
            "--team-folder",
            "from/command-line",
        )
        self.assertEqual((args.team_folder, args.team), ("from/command-line", "environment-team"))

    def test_settings_line_says_where_each_setting_came_from(self):
        os.environ["TIME_ATLAS_TEAM"] = "environment-team"
        args = self.parse(
            "TIME_ATLAS_LOCAL_FOLDER=/data\nTIME_ATLAS_API=https://api.test/v1\nTIME_ATLAS_TEAM=file-team\n"
            "TIME_ATLAS_TOKEN=secret\n",
            "--team-folder",
            "maps",
        )
        settings = ta_upload.describe_settings(args, Path("/data"))
        self.assertEqual(settings["team"], {"value": "environment-team", "from": "environment"})
        self.assertEqual(settings["team folder"], {"value": "maps", "from": "command line"})
        self.assertEqual(settings["local folder"], {"value": "/data", "from": self.env_file.name})
        self.assertEqual(settings["token"], {"value": None, "from": self.env_file.name})
        self.assertNotIn("secret", json.dumps(settings))

    def test_log_folder_comes_from_the_settings(self):
        args = self.parse(
            "TIME_ATLAS_LOCAL_FOLDER=/data\nTIME_ATLAS_API=https://api.test/v1\nTIME_ATLAS_TEAM=team\n"
            "TIME_ATLAS_LOG_FOLDER=/var/log/uploads\n"
        )
        self.assertEqual(args.log_folder, Path("/var/log/uploads"))

    def test_runs_in_the_same_second_get_their_own_log(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = ta_upload.new_log(Path(folder) / "logs"), ta_upload.new_log(Path(folder) / "logs")
        self.assertNotEqual(first, second)

    def test_readme_lists_every_option(self):
        readme = (Path(ta_upload.__file__).parent / "README.md").read_text()
        parser_options = [
            option
            for action in ta_upload.build_parser()._actions
            for option in action.option_strings
            if option.startswith("--") and option != "--help"
        ]
        self.assertEqual([option for option in parser_options if f"`{option}" not in readme], [])
        self.assertEqual([key for key in ta_upload.SETTINGS if f"`{key}`" not in readme], [])

    def test_unknown_setting_is_refused(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self.parse("TIME_ATLAS_FODLER=typo\n")

    def test_missing_required_setting_is_refused(self):
        with mock.patch("sys.stderr") as stderr, self.assertRaises(SystemExit):
            self.parse("TIME_ATLAS_LOCAL_FOLDER=/data\nTIME_ATLAS_API=https://api.test/v1\n")
        written = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("TIME_ATLAS_TEAM", written)


if __name__ == "__main__":
    unittest.main()
