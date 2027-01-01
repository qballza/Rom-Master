import json
import base64
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

from rom_catalog.catalog import (
    BASE, Fetcher, MetadataRedirects, canonical_url, connect, crawl, parse_consoles, parse_listing,
    save_consoles, save_page,
)
from rom_catalog.server import CrawlJob, make_handler
from rom_catalog.enrichment import DetailFetcher, Wikimedia, enrich, parse_details

INDEX = """
<a href="roms/gameboy-advance"><div><h2 class="emulator-title">GBA ROMs</h2>
<p class="emulator-download">2,044</p><p class="emulator-download">9000</p></div></a>
<a href="/roms/gameboy">Navigation only</a>
"""
CARD = """
<div class="single-rom">
 <span class="down-number">1,234</span><div class="list-rom-rating" data-rating="3.5"></div>
 <a href="/roms/gameboy-advance/example"><picture><source srcset="cover.webp">
 <img src="cover.webp"></picture></a>
 <div><a href="/roms/gameboy-advance/example"><h2 class="roms-title">Example &amp; Game</h2></a>
 <a href="/games/adventure" rel="tag">Adventure</a></div>
</div>
"""
LISTING = CARD + CARD + """
<a class="page-link" href="/roms/gameboy-advance/page/1">1</a>
<a class="page-link" href="/roms/gameboy-advance/page/2">2</a>
<a class="page-link" href="/roms/gameboy-advance/page/41">Last</a>
<a class="page-link" href="https://example.com/roms/gameboy-advance/page/3">Offsite</a>
<a class="page-link" href="/roms/gameboy/page/3">Wrong console</a>
"""
URL = BASE + "/roms/gameboy-advance"
DETAILS = """
<div class="view-emulator-detail"><div class="view-emulator-detail-name">File Name:</div>
<div class="view-emulator-detail-value">Example.zip</div></div>
<div class="view-emulator-detail"><div class="view-emulator-detail-name">Size:</div>
<div class="view-emulator-detail-value">1.75MB</div></div>
<div class="view-emulator-detail"><div class="view-emulator-detail-name">Region:</div>
<div class="view-emulator-detail-value">Europe</div></div>
<div class="view-emulator-detail"><div class="view-emulator-detail-name">Category:</div>
<div class="view-emulator-detail-value"><a>Action</a></div></div>
<p>Long description not imported.</p>
"""
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j8i8AAAAASUVORK5CYII=")


class CatalogFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rom-catalog-test-")
        self.path = Path(self.temp.name) / "data" / "catalog.sqlite3"
        self.db = connect(self.path)
        save_consoles(self.db, parse_consoles(INDEX))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()


class CatalogTests(CatalogFixture):
    def test_index_relative_links_and_metadata(self):
        self.assertEqual(parse_consoles(INDEX), [{
            "slug": "gameboy-advance", "name": "GBA",
            "url": URL, "advertised_count": 2044,
        }])
        self.assertIsNone(canonical_url("https://example.com/roms/gameboy", URL))
        self.assertIsNone(canonical_url("/download/123", URL))
        self.assertIsNone(canonical_url("/roms/gameboy?download=1", URL))

    def test_nested_cards_deduplicate_and_pagination_stays_on_console(self):
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["title"], "Example & Game")
        self.assertEqual(records[0]["downloads"], 1234)
        self.assertEqual(records[0]["rating"], 3.5)
        self.assertEqual(records[0]["tags"], ["Adventure"])
        self.assertEqual(pages, [URL, URL + "/page/2", URL + "/page/41"])

    def test_upsert_preserves_selection_and_first_seen(self):
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
        first_seen = self.db.execute("SELECT first_seen FROM roms").fetchone()[0]
        records[0]["title"] = "Updated title"
        save_page(self.db, URL, "gameboy-advance", records, pages)
        row = self.db.execute("SELECT * FROM roms").fetchone()
        self.assertEqual(row["selected"], 1)
        self.assertEqual(row["first_seen"], first_seen)
        self.assertEqual(row["title"], "Updated title")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM roms").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM pages").fetchone()[0], 3)

    def test_resume_and_failed_page_not_checkpointed(self):
        class FakeFetcher:
            def get(self, url):
                if url == BASE + "/roms":
                    return INDEX
                return LISTING

        with patch("rom_catalog.catalog.Fetcher", FakeFetcher):
            crawl(self.db, max_pages=1)
            crawl(self.db, max_pages=1)
        done = self.db.execute("SELECT url FROM pages WHERE completed_at IS NOT NULL").fetchall()
        self.assertEqual({row["url"] for row in done}, {URL, URL + "/page/2"})
        with patch("rom_catalog.catalog.Fetcher") as fetcher:
            fetcher.return_value.get.side_effect = [INDEX, "<html>Access challenge</html>"]
            with self.assertRaisesRegex(ValueError, "No ROM cards"):
                crawl(self.db, max_pages=1)
        self.assertIsNone(self.db.execute(
            "SELECT completed_at FROM pages WHERE url=?", (URL + "/page/41",)).fetchone()[0])

    def test_partial_card_fails_instead_of_losing_data(self):
        with self.assertRaisesRegex(ValueError, "missing title"):
            parse_listing(CARD + '<div class="single-rom"></div>', URL, "gameboy-advance")
        with self.assertRaisesRegex(ValueError, "No console cards"):
            parse_consoles("<p>Blocked</p>")

    def test_fetcher_obeys_robots_and_never_fetches_detail_pages(self):
        fetcher = object.__new__(Fetcher)
        fetcher.robots = RobotFileParser()
        fetcher.robots.parse(["User-agent: *", "Disallow: /roms/gameboy-advance"])
        for url in (URL, URL + "/page/2", BASE + "/roms/gameboy/example"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "forbidden"):
                fetcher.get(url)

    def test_redirect_rechecks_access_and_rejects_downloads(self):
        checked = []
        handler = MetadataRedirects(lambda url, **kwargs: checked.append(url))
        request = Request(URL)
        handler.redirect_request(request, None, 302, "Found", {}, URL + "/page/2")
        self.assertEqual(checked, [URL + "/page/2"])
        for url in (URL + "/example", BASE + "/download/123", "https://example.com/roms/gameboy"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "outside metadata"):
                handler.redirect_request(request, None, 302, "Found", {}, url)


class ServerFixture(CatalogFixture):
    def setUp(self):
        super().setUp()
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        self.jobs = CrawlJob(self.path)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.path, self.jobs))
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.jobs.close()
        super().tearDown()

    def request(self, path, body=None, headers=None):
        request = Request(self.base + path, headers=headers or {},
                          data=json.dumps(body).encode() if body is not None else None)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        return urlopen(request, timeout=5)


class ServerTests(ServerFixture):
    def test_filter_selection_export_and_restart(self):
        with self.request("/api/catalog?q=adventure&console=gameboy-advance") as response:
            self.assertEqual(json.load(response)["total"], 1)
        with self.request("/api/catalog?q=%25") as response:
            self.assertEqual(json.load(response)["total"], 0)
        with self.request("/api/selection", {"url": URL + "/example", "selected": True}) as response:
            self.assertTrue(json.load(response)["saved"])
        with self.request("/api/export?format=json") as response:
            exported = json.load(response)
        self.assertEqual(len(exported["items"]), 1)
        self.assertEqual(exported["items"][0]["rights_status"], "unverified")
        self.assertIsNone(exported["items"][0]["download_url"])
        with self.request("/api/export?format=csv") as response:
            self.assertIn("Example & Game", response.read().decode())
        reopened = connect(self.path)
        try:
            self.assertEqual(reopened.execute("SELECT selected FROM roms").fetchone()[0], 1)
        finally:
            reopened.close()

    def test_sort_order_and_clear_selection(self):
        with self.db:
            self.db.execute("UPDATE roms SET downloads=1, rating=5")
            self.db.execute("""INSERT INTO roms (url,title,console,tags,downloads,rating,selected,first_seen,
                last_seen,source_id) SELECT url||'-2','Zzz',console,tags,99,1,1,first_seen,last_seen,source_id
                FROM roms LIMIT 1""")
        for sort, first in (("title", False), ("popular", True), ("rating", False)):
            with self.subTest(sort=sort), self.request(f"/api/catalog?sort={sort}") as response:
                self.assertEqual(json.load(response)["items"][0]["title"] == "Zzz", first)
        with self.request("/api/selection", {"clear": True, "source": "other"}):
            pass
        with self.request("/api/catalog") as response:
            self.assertEqual(json.load(response)["selected_total"], 1)
        with self.request("/api/selection", {"clear": True, "source": "romspedia"}):
            pass
        with self.request("/api/catalog") as response:
            self.assertEqual(json.load(response)["selected_total"], 0)

    def test_rejects_invalid_selection_origin_and_page(self):
        for path, body, headers, status in [
            ("/api/catalog?page=-1", None, {}, 400),
            ("/api/selection", {"url": URL + "/example", "selected": "yes"}, {}, 400),
            ("/api/selection", {"url": URL + "/missing", "selected": True}, {}, 404),
            ("/api/crawl", {"console": {}}, {}, 400),
            ("/api/crawl", {"console": "unknown"}, {}, 400),
            ("/api/catalog", None, {"Host": "evil.example"}, 403),
            ("/api/selection", {"url": URL + "/example", "selected": True},
             {"Origin": "https://evil.example"}, 403),
        ]:
            with self.subTest(path=path, body=body, headers=headers):
                with self.assertRaises(HTTPError) as error:
                    self.request(path, body, headers)
                self.assertEqual(error.exception.code, status)
                error.exception.close()

    def test_csv_formula_is_neutralized(self):
        with self.db:
            self.db.execute("UPDATE roms SET title=?,selected=1", ("=HYPERLINK(\"evil\")",))
        with self.request("/api/export?format=csv") as response:
            self.assertIn("'=HYPERLINK", response.read().decode())

    def test_download_source_persists_updates_exports_and_removes(self):
        payload = {"url": URL + "/example", "download_url": "https://example.org/homebrew.zip",
                   "permission_reference": " https://example.org/license ", "confirmed": True}
        with self.request("/api/source", payload) as response:
            self.assertTrue(json.load(response)["saved"])
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        with self.request("/api/catalog") as response:
            record = json.load(response)["items"][0]
        self.assertEqual(record["download_url"], payload["download_url"])
        self.assertEqual(record["permission_reference"], payload["permission_reference"].strip())
        self.assertEqual(record["rights_status"], "user_confirmed")
        reopened = connect(self.path)
        try:
            self.assertEqual(reopened.execute("SELECT source_url FROM download_sources").fetchone()[0],
                             payload["download_url"])
        finally:
            reopened.close()
        payload["download_url"] = "https://example.org/updated.zip"
        with self.request("/api/source", payload):
            pass
        with self.request("/api/export?format=json") as response:
            exported = json.load(response)
        self.assertEqual(exported["schema_version"], 4)
        self.assertEqual(exported["items"][0]["download_url"], payload["download_url"])
        self.assertEqual(exported["items"][0]["rights_status"], "user_confirmed")
        with self.request("/api/export?format=csv") as response:
            csv = response.read().decode()
        self.assertIn(payload["download_url"], csv)
        self.assertIn("https://example.org/license", csv)
        with self.request("/api/source", {"url": payload["url"], "remove": True}):
            pass
        with self.request("/api/catalog") as response:
            catalog = json.load(response)
        self.assertIsNone(catalog["items"][0]["download_url"])
        self.assertEqual(catalog["items"][0]["rights_status"], "unverified")
        self.assertEqual(catalog["selected_total"], 1)

    def test_download_source_rejects_unsafe_incomplete_and_unknown_records(self):
        valid = {"url": URL + "/example", "download_url": "https://example.org/homebrew.zip",
                 "permission_reference": "Public-domain test fixture", "confirmed": True}
        for change, status in [
            ({"download_url": "javascript:alert(1)"}, 400),
            ({"download_url": "http://example.org/game"}, 400),
            ({"download_url": "https://user:password@example.org/game"}, 400),
            ({"download_url": "https://example.org/game\n"}, 400),
            ({"download_url": "https://example.org:99999/game"}, 400),
            ({"download_url": "https:///game"}, 400),
            ({"permission_reference": " "}, 400),
            ({"confirmed": False}, 400),
            ({"confirmed": "true"}, 400),
            ({"url": URL + "/missing"}, 404),
        ]:
            with self.subTest(change=change):
                with self.assertRaises(HTTPError) as error:
                    self.request("/api/source", {**valid, **change})
                self.assertEqual(error.exception.code, status)
                error.exception.close()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM download_sources").fetchone()[0], 0)

    def test_console_crawl_fetches_all_pages_without_fetching_other_consoles(self):
        snes_index = INDEX + INDEX.replace("gameboy-advance", "super-nintendo").replace("GBA", "SNES")
        save_consoles(self.db, parse_consoles(snes_index))
        snes_url = BASE + "/roms/super-nintendo"
        fetched = []

        class FakeFetcher:
            def get(self, url):
                fetched.append(url)
                if url == BASE + "/roms":
                    return snes_index
                if url == snes_url:
                    return CARD.replace("gameboy-advance", "super-nintendo") + (
                        f'<a class="page-link" href="{snes_url}/page/2">2</a>')
                if url == snes_url + "/page/2":
                    return CARD.replace("gameboy-advance", "super-nintendo").replace(
                        "/example", "/second").replace("Example &amp; Game", "Second Game")
                raise AssertionError(f"Fetched an unexpected console page: {url}")

        with patch("rom_catalog.catalog.Fetcher", FakeFetcher):
            with self.request("/api/crawl", {"console": "super-nintendo"}) as response:
                self.assertEqual(response.status, 202)
            self.jobs.thread.join(timeout=5)
            self.assertFalse(self.jobs.thread.is_alive())
        with self.request("/api/catalog?console=super-nintendo") as response:
            catalog = json.load(response)
        self.assertEqual(catalog["total"], 2)
        self.assertTrue(all(r["console"] == "super-nintendo" for r in catalog["items"]))
        self.assertEqual(catalog["crawl"]["status"], "completed")
        snes = next(c for c in catalog["consoles"] if c["slug"] == "super-nintendo")
        self.assertEqual((snes["completed_pages"], snes["discovered_pages"]), (2, 2))
        self.assertEqual(fetched, [BASE + "/roms", snes_url, snes_url + "/page/2"])

    def test_console_crawl_rejects_overlap_and_can_stop(self):
        entered = threading.Event()

        def wait_for_stop(db, max_pages, consoles, stop_event):
            self.assertEqual(max_pages, 0)
            self.assertEqual(consoles, ["gameboy-advance"])
            entered.set()
            if not stop_event.wait(timeout=5):
                raise ValueError("Test crawl did not receive stop")

        with patch("rom_catalog.server.crawl", side_effect=wait_for_stop):
            with self.request("/api/crawl", {"console": "gameboy-advance"}) as response:
                self.assertEqual(response.status, 202)
            self.assertTrue(entered.wait(timeout=2))
            with self.assertRaises(HTTPError) as error:
                self.request("/api/crawl", {"console": "gameboy-advance"})
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            with self.request("/api/crawl/stop", {}) as response:
                self.assertIn(json.load(response)["status"], ("stopping", "stopped"))
            self.jobs.thread.join(timeout=5)
        self.assertEqual(self.jobs.snapshot()["status"], "stopped")

    def test_console_crawl_failure_is_reported_without_losing_selections(self):
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
        with patch("rom_catalog.server.crawl", side_effect=ValueError("Blocked listing")):
            with self.request("/api/crawl", {"console": "gameboy-advance"}) as response:
                self.assertEqual(response.status, 202)
            self.jobs.thread.join(timeout=5)
        with self.request("/api/catalog") as response:
            catalog = json.load(response)
        self.assertEqual(catalog["crawl"]["status"], "failed")
        self.assertEqual(catalog["crawl"]["error"], "Blocked listing")
        self.assertEqual(catalog["selected_total"], 1)

    def test_enriched_metadata_artwork_serving_and_export(self):
        artwork = {"local_file": "a" * 64 + ".png", "local_url": "/artwork/" + "a" * 64 + ".png",
                   "source_page": "https://commons.wikimedia.org/wiki/File:Example.png",
                   "license": "CC BY 3.0", "license_url": "https://creativecommons.org/licenses/by/3.0",
                   "artist": "Example artist", "attribution": "Example attribution"}
        directory = self.path.parent / "artwork"
        directory.mkdir()
        (directory / artwork["local_file"]).write_bytes(PNG)
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
            self.db.execute("""INSERT INTO enrichments VALUES (?,?,?,'cached',?,?)""",
                            (URL + "/example", json.dumps(parse_details(DETAILS)), "now",
                             json.dumps(artwork), "now"))
        with self.request("/api/catalog") as response:
            catalog = json.load(response)
        self.assertEqual(catalog["enrichment"], {"metadata_count": 1, "completed_count": 1, "artwork_count": 1})
        self.assertEqual(catalog["items"][0]["metadata"]["region"], "Europe")
        self.assertEqual(catalog["items"][0]["artwork"]["status"], "cached")
        with self.request(artwork["local_url"]) as response:
            self.assertEqual(response.headers.get_content_type(), "image/png")
            self.assertEqual(response.read(), PNG)
        with self.assertRaises(HTTPError) as error:
            self.request("/artwork/..%2Fcatalog.sqlite3")
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        with self.request("/api/export?format=json") as response:
            exported = json.load(response)["items"][0]
        self.assertEqual(exported["artwork"]["attribution"], "Example attribution")
        self.assertEqual(exported["metadata"]["file_size"], "1.75MB")
        with self.request("/api/export?format=csv") as response:
            csv = response.read().decode()
        self.assertIn("Europe", csv)
        self.assertIn("Example attribution", csv)

    def test_all_catalog_enrichment_job_and_overlap(self):
        entered = threading.Event()

        def wait_for_stop(db, path, max_games, stop_event):
            self.assertEqual(max_games, 0)
            self.assertEqual(path, self.path)
            entered.set()
            if not stop_event.wait(timeout=5):
                raise ValueError("Enrichment did not receive stop")

        with patch("rom_catalog.server.enrich", side_effect=wait_for_stop):
            with self.request("/api/enrich", {}) as response:
                self.assertEqual(response.status, 202)
            self.assertTrue(entered.wait(timeout=2))
            with self.assertRaises(HTTPError) as error:
                self.request("/api/crawl", {"console": "gameboy-advance"})
            self.assertEqual(error.exception.code, 409)
            error.exception.close()
            with self.request("/api/crawl/stop", {}):
                pass
            self.jobs.thread.join(timeout=5)
        self.assertEqual(self.jobs.snapshot()["kind"], "enrich")
        self.assertEqual(self.jobs.snapshot()["status"], "stopped")


class EnrichmentTests(CatalogFixture):
    def test_wikimedia_transient_errors_retry_with_bounded_backoff(self):
        provider = Wikimedia(Path(self.temp.name) / "artwork")
        busy = {"error": {"code": "cirrussearch-too-busy-error", "info": "Search busy"}}
        with patch.object(provider, "_read", side_effect=[
                json.dumps(busy).encode(), json.dumps(busy).encode(), b'{"search": []}']) as read, \
                patch.object(provider, "_wait") as wait, self.assertLogs(level="WARNING"):
            self.assertEqual(provider.api("www.wikidata.org", action="wbsearchentities"), {"search": []})
        self.assertEqual(read.call_count, 3)
        self.assertEqual([c.args[0] for c in wait.call_args_list], [10, 20])
        with patch.object(provider, "_read", return_value=json.dumps(busy).encode()) as read, \
                patch.object(provider, "_wait"), self.assertLogs(level="WARNING"):
            with self.assertRaisesRegex(ValueError, "Search busy"):
                provider.api("www.wikidata.org", action="wbsearchentities")
        self.assertEqual(read.call_count, 3)
        stop = threading.Event()
        stop.set()
        provider.stop_event = stop
        with self.assertRaises(InterruptedError):
            provider._wait(20)

    def test_factual_fields_and_unknown_language_and_contained_format(self):
        details = parse_details(DETAILS)
        self.assertEqual(details["region"], "Europe")
        self.assertIsNone(details["language"])
        self.assertEqual(details["genre"], "Action")
        self.assertEqual(details["file_size"], "1.75MB")
        self.assertIn("archive", details["file_format"])
        self.assertNotIn("description", details)
        with self.assertRaisesRegex(ValueError, "No factual"):
            parse_details("<html>Access challenge</html>")

    def test_detail_requests_never_reach_downloads_or_offsite_routes(self):
        self.assertTrue(DetailFetcher.allowed_url(URL + "/example"))
        for url in (URL + "/example/download", URL + "/example/download?speed=fast",
                    URL + "/page/2", "https://example.org/roms/gameboy-advance/example"):
            self.assertFalse(DetailFetcher.allowed_url(url))

    def test_artwork_requires_exact_title_video_game_and_console(self):
        provider = Wikimedia(Path(self.temp.name) / "artwork")
        game = {
            "id": "Q1", "labels": {"mul": {"value": "Example"}},
            "claims": {
                "P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q7889"}}}}],
                "P400": [{"mainsnak": {"datavalue": {"value": {"id": "Q188642"}}}}],
                "P18": [{"mainsnak": {"datavalue": {"value": "Example.png"}}}],
            },
        }
        wrong = {**game, "id": "Q2", "labels": {"en": {"value": "Example 2"}}}
        with patch.object(provider, "api", side_effect=[
                {"search": [{"id": "Q1"}, {"id": "Q2"}]}, {"entities": {"Q1": game, "Q2": wrong}}]), \
                patch.object(provider, "image", return_value={"local_file": "example.png"}) as image:
            result = provider.find("Example (EU)", "gameboy-advance")
        self.assertEqual(result["status"], "cached")
        image.assert_called_once_with("Example.png")
        with patch.object(provider, "api", side_effect=[
                {"search": [{"id": "Q1"}]}, {"entities": {"Q1": game}}]), \
                patch.object(provider, "image") as image:
            result = provider.find("Example", "super-nintendo")
        self.assertEqual(result["status"], "no_match")
        image.assert_not_called()
        provider.cache.clear()
        with patch.object(provider, "api", side_effect=[
                {"search": [{"id": "Q1"}, {"id": "Q2"}]}, {"entities": {"Q1": game, "Q2": {**game, "id": "Q2"}}}]):
            result = provider.find("Example", "gameboy-advance")
        self.assertEqual(result["status"], "ambiguous")

    def test_explicit_license_downloads_thumbnail_and_preserves_attribution(self):
        provider = Wikimedia(Path(self.temp.name) / "artwork")
        info = {"thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/example.png",
                "thumbwidth": 320, "thumbheight": 200,
                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Example.png",
                "extmetadata": {"LicenseUrl": {"value": "https://creativecommons.org/licenses/by/3.0"},
                                "LicenseShortName": {"value": "CC BY 3.0"},
                                "Artist": {"value": "<b>Example artist</b>"},
                                "Attribution": {"value": "Example attribution"}}}
        with patch.object(provider, "api", return_value={"query": {"pages": {"1": {"imageinfo": [info]}}}}), \
                patch.object(provider, "_read", return_value=PNG):
            result = provider.image("Example.png")
        self.assertEqual(result["artist"], "Example artist")
        self.assertEqual(result["attribution"], "Example attribution")
        self.assertEqual((provider.directory / result["local_file"]).read_bytes(), PNG)
        info["extmetadata"]["LicenseUrl"]["value"] = "https://creativecommons.org/licenses/by-nc/3.0"
        with patch.object(provider, "api", return_value={"query": {"pages": {"1": {"imageinfo": [info]}}}}), \
                patch.object(provider, "_read") as read:
            self.assertIsNone(provider.image("Example.png"))
        read.assert_not_called()

    def test_failed_artwork_resumes_without_refetching_metadata(self):
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        with patch("rom_catalog.enrichment.DetailFetcher") as fetcher, \
                patch("rom_catalog.enrichment.Wikimedia") as provider:
            fetcher.return_value.get.return_value = DETAILS
            provider.return_value.find.side_effect = [ValueError("Provider failed"),
                                                     {"status": "no_image", "reason": "No reusable artwork"}]
            with self.assertRaisesRegex(ValueError, "Provider failed"):
                enrich(self.db, self.path, max_games=1)
            row = self.db.execute("SELECT * FROM enrichments").fetchone()
            self.assertIsNotNone(row["metadata_at"])
            self.assertIsNone(row["artwork_at"])
            self.assertEqual(row["artwork_status"], "failed")
            enrich(self.db, self.path, max_games=1)
            fetcher.return_value.get.assert_called_once_with(URL + "/example")
        row = self.db.execute("SELECT * FROM enrichments").fetchone()
        self.assertEqual(row["artwork_status"], "no_image")
        self.assertIsNotNone(row["artwork_at"])


if __name__ == "__main__":
    unittest.main()
