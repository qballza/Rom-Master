import io
import json
import threading
import unittest
import zipfile
from email.message import Message
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request

from rom_catalog.catalog import parse_listing, save_page
from rom_catalog.downloads import (
    DownloadClient, DownloadRedirects, download_batch, filename_for, parse_countdown, remote_url,
)
from rom_catalog.library import attach_downloads
from test_catalog import CatalogFixture, ServerFixture, LISTING, URL

DIRECT = "https://downloads.romspedia.com/roms/Example%20%26%20Game.zip"
COUNTDOWN = f'<span id="odbrojuvaj">6</span><a href="{DIRECT}">click here</a><script>var timeLeft = 6;</script>'


def zip_bytes():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(zipfile.ZipInfo("synthetic.gba"), b"synthetic test bytes")
    return output.getvalue()


class Response(io.BytesIO):
    def __init__(self, body, length=None, content_type="application/zip"):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(length if length is not None else len(body))


class DownloadFixture(CatalogFixture):
    def setUp(self):
        super().setUp()
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        self.root = self.path.parent / "roms"
        self.root.mkdir()
        self.url = URL + "/example"
        self.event = threading.Event()
        self.progress = Mock()

    def run_download(self, response=None):
        with patch("rom_catalog.downloads.DownloadClient") as client:
            client.return_value.resolve.return_value = (DIRECT, self.url + "/download?speed=fast")
            client.return_value.open.return_value = response or Response(zip_bytes())
            download_batch(self.db, [self.url], str(self.root), self.event, self.progress)
            return client


class DownloadTests(DownloadFixture):
    def test_metadata_warnings_do_not_stop_downloads_or_replace_transfer_success(self):
        second = self.url + "-second"
        with self.db:
            self.db.execute("""INSERT INTO roms(url,title,console,tags,first_seen,last_seen)
                VALUES (?,'Second','gameboy-advance','[]','now','now')""", (second,))
        with patch("rom_catalog.downloads.DownloadClient") as client, patch(
                "rom_catalog.metadata.stage_game", side_effect=["Artwork offline", None]) as metadata:
            client.return_value.resolve.side_effect = [(DIRECT, DIRECT),
                (DIRECT.replace("Example%20%26%20Game", "Second"), DIRECT)]
            client.return_value.open.side_effect = [Response(zip_bytes()), Response(zip_bytes())]
            download_batch(self.db, [self.url, second], str(self.root), self.event, self.progress, metadata_path=self.path)
        self.assertEqual(metadata.call_count, 2)
        self.assertEqual({row["status"] for row in self.db.execute("SELECT status FROM downloads")}, {"completed"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_files").fetchone()[0], 2)
        self.assertEqual(self.progress.call_args.kwargs["metadata_warnings"], 1)

    def test_cancelled_metadata_keeps_successful_rom_transfer_status(self):
        with patch("rom_catalog.downloads.DownloadClient") as client, patch(
                "rom_catalog.metadata.stage_game", side_effect=InterruptedError("Metadata stopped")):
            client.return_value.resolve.return_value = (DIRECT, DIRECT)
            client.return_value.open.return_value = Response(zip_bytes())
            with self.assertRaises(InterruptedError):
                download_batch(self.db, [self.url], str(self.root), self.event, self.progress, metadata_path=self.path)
        self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "completed")
        self.assertTrue((self.root / "gba" / "Example & Game.zip").exists())

    def test_archive_access_errors_explain_backend_authentication_requirement(self):
        client = DownloadClient(self.event, self.progress, kind="archive")
        client.opener = Mock()
        client.opener.open.side_effect = HTTPError("https://archive.org/download/test/file.zip", 403, "Restricted", {}, io.BytesIO())
        with self.assertRaisesRegex(ValueError, "Browser Google login"):
            client.open("https://archive.org/download/test/file.zip")

    def test_countdown_is_fully_respected_and_stoppable(self):
        client = DownloadClient(self.event, self.progress)
        with patch.object(client, "html", return_value=COUNTDOWN), patch.object(client, "wait") as wait:
            direct, _ = client.resolve(self.url, self.url + "/download?speed=fast")
        self.assertEqual(direct, DIRECT)
        wait.assert_called_once_with(7)
        self.event.set()
        with self.assertRaises(InterruptedError):
            client.wait(7)
        for html in ("<p>Blocked</p>", COUNTDOWN.replace("timeLeft = 6", "timeLeft = 1"),
                     COUNTDOWN + f'<a href="{DIRECT}?different">another</a>'):
            with self.subTest(html=html), self.assertRaises(ValueError):
                parse_countdown(html)

    def test_actual_fast_button_is_required(self):
        client = DownloadClient(self.event, self.progress)
        listing = f'<a href="{self.url}/download?speed=fast">Download Example (fast)</a>'
        with patch.object(client, "html", side_effect=[listing, COUNTDOWN]), patch.object(client, "wait"):
            self.assertEqual(client.resolve(self.url)[0], DIRECT)
        with patch.object(client, "html", return_value="<p>No fast button</p>"), self.assertRaises(ValueError):
            client.resolve(self.url)

    def test_safe_urls_filenames_and_redirects(self):
        self.assertEqual(filename_for(DIRECT), "Example & Game.zip")
        for url in ("http://downloads.romspedia.com/roms/Game.zip",
                    "https://localhost/roms/Game.zip",
                    "https://user:secret@downloads.romspedia.com/roms/Game.zip",
                    "https://downloads.romspedia.com:80/roms/Game.zip"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                remote_url(url)
        for name in ("%2Fescape.zip", "%5Cescape.zip", "CON.zip", "game.exe:stream.zip"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                filename_for("https://downloads.romspedia.com/roms/" + name)
        with self.assertRaises(ValueError):
            DownloadRedirects().redirect_request(Request(DIRECT), None, 302, "", {},
                                                  "https://example.org/redirect.zip")

    def test_success_is_persisted_hashed_indexed_and_duplicate_skipped(self):
        self.run_download()
        path = self.root / "gba" / "Example & Game.zip"
        self.assertEqual(path.read_bytes(), zip_bytes())
        row = self.db.execute("SELECT * FROM downloads").fetchone()
        self.assertEqual(row["status"], "completed")
        record = attach_downloads(self.db, [{"url": self.url, "selected": False}])[0]
        self.assertTrue(record["downloaded"])
        self.assertFalse(record["selected"])
        self.assertEqual(len(record["local_files"][0]["sha1"]), 40)
        self.assertEqual(record["local_files"][0]["manual_match"], 1)
        with patch("rom_catalog.downloads.DownloadClient") as client:
            download_batch(self.db, [self.url], str(self.root), self.event, self.progress)
            client.return_value.resolve.assert_not_called()
        self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "skipped")
        self.assertFalse(list(path.parent.glob("*.part")))

    def test_existing_destination_is_indexed_without_overwriting(self):
        system = self.root / "gba"
        system.mkdir()
        path = system / "Example & Game.zip"
        original = zip_bytes()
        path.write_bytes(original)
        client = self.run_download()
        client.return_value.open.assert_not_called()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "skipped")

    def test_failures_never_mark_downloaded_and_clean_only_partial_file(self):
        for response in (
            Response(b"truncated", length=100),
            Response(b"<html>Blocked</html>", content_type="text/html"),
            Response(b"not a zip"),
        ):
            with self.subTest(body=response.getvalue()), self.assertRaises((ValueError, zipfile.BadZipFile)):
                self.run_download(response)
            self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "failed")
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_files").fetchone()[0], 0)
            self.assertFalse(list(self.root.rglob("*.part")))
            self.assertFalse((self.root / "gba" / "Example & Game.zip").exists())

    def test_index_failure_keeps_completed_file_and_retry_indexes_it(self):
        with patch("rom_catalog.downloads.index_file", side_effect=ValueError("Invalid gamelist")):
            with self.assertRaisesRegex(ValueError, "Invalid gamelist"):
                self.run_download()
        self.assertTrue((self.root / "gba" / "Example & Game.zip").is_file())
        self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "failed")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_files").fetchone()[0], 0)
        client = self.run_download()
        client.return_value.open.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_files").fetchone()[0], 1)

    def test_cancelled_transfer_is_not_committed(self):
        response = Response(zip_bytes())
        original_read = response.read
        def read(size):
            self.event.set()
            return original_read(size)
        response.read = read
        with self.assertRaises(InterruptedError):
            self.run_download(response)
        self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "stopped")
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_files").fetchone()[0], 0)


class DownloadServerTests(ServerFixture):
    def test_downloads_run_in_shared_job_and_selected_queue(self):
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
        with patch("rom_catalog.server.download_batch") as worker:
            with self.request("/api/downloads", {
                "selected": True, "folder": str(self.path.parent), "confirmed": True,
            }) as response:
                self.assertEqual(response.status, 202)
            self.jobs.thread.join(timeout=5)
            self.assertEqual(worker.call_args.args[1], [URL + "/example"])
        self.assertEqual(self.jobs.snapshot()["kind"], "download")
        self.assertEqual(self.jobs.snapshot()["status"], "completed")

    def test_invalid_unconfirmed_and_unknown_downloads_are_rejected(self):
        valid = {"urls": [URL + "/example"], "folder": str(self.path.parent), "confirmed": True}
        for changes, status in [
            ({"confirmed": False}, 400),
            ({"folder": "relative"}, 400),
            ({"urls": []}, 400),
            ({"urls": [True]}, 400),
            ({"urls": [URL + "/unknown"]}, 404),
            ({"selected": True}, 400),
        ]:
            with self.subTest(changes=changes), self.assertRaises(HTTPError) as error:
                self.request("/api/downloads", {**valid, **changes})
            self.assertEqual(error.exception.code, status)
            error.exception.close()


if __name__ == "__main__":
    unittest.main()
