# Rom-Master user guide

Installation and a quick start are in the [README](../README.md).

## Start

From the project folder:

```shell
# Discover all consoles and collect a bounded first batch of listing pages.
# Run again to resume the saved queue, without duplicates.
python -m rom_catalog crawl --max-pages 20
# Start the web interface.
python -m rom_catalog serve
```

Open **http://127.0.0.1:8765**. Selections persist across filters, restarts, and
crawl updates. Refresh the UI after crawling in another terminal. `Ctrl+C` stops
either command.

### Find your way around

- **Browse**: pick a console in the sidebar (a dropdown on narrow screens), search
  (press `/`), choose a source and sort order, and switch between **Grid** and
  **List**. **Selected** and **In library** filter the results. Click a cover or
  title to open its details, links, local files and metadata.
- **Library**: scan the ROM folder, apply staged Batocera metadata and fetch artwork.
- **Sources**: browse or add catalog sources.

Selecting games shows a bar with **Download selected**, **Export JSON**, **CSV**
and **Clear**. A banner shows the current job's progress and has a **Stop** button.

### Choose a catalog source

The **Catalog source** selector keeps each provider's entries, console indexes,
selections, exports and download batches separate. Romspedia is the default.
Identical names from different sources are not automatically merged.

Select **All catalog sources** to search/filter the combined catalog, review
selections, and export across providers. Source badges and recorded origins
remain attached to every entry; identical titles are not collapsed. Individual
download buttons use that row's actual source. Console fetching and selected
download batches require choosing one provider, so downloads are never silently
mixed across sources.

**ROM download size** appears directly beneath each title. An indexed physical
file's size is preferred, then a completed transfer's byte count, then the
provider's listed size. Source-reported sizes are labeled **listed**; uncataloged
sizes remain **Unknown** until detail metadata is fetched. Archive sizes refer
to the downloadable archive/file, not an assumed extracted ROM size.

On the **Sources** tab, use **Add an Archive.org source** to register an Archive.org `/download/<item>`,
`/details/<item>`, or `/download/<item>/<folder>/` collection. Folder scopes
exclude unrelated tools and files outside the requested subtree. Registration
reads metadata, indexes supported direct game files, and lists console ZIP
collections; it does not download those ZIPs. Split/update ZIPs share a console
index, while their individual member URLs remain distinct. Select
the new source and a console, then **Fetch games from console archive** to
import individual entries from Archive.org's **View Contents** index. Download
fetches only the chosen member file, not the entire console collection.
Source registration/import runs in the shared background job.
Rescan the ROM folder after importing a console to match existing local files;
matching does not establish their download origin.

Only add collections you have the right to download from. Direct GameCube RVZ
files and recognized console folders are supported. Other provider formats need
an explicit adapter rather than guessing how their downloads work.

A **BIOS/core-system asset index** is not a game catalog. Its original file links
are shown separately; these packs
are not sent through game artwork matching, downloaded into ROM console folders,
or automatically extracted into Batocera's BIOS directory.

Restricted item/file flags are shown explicitly. The background downloader
is anonymous: **Google login in a browser does not authenticate Python requests**.
HTTP 401/403 produces a clear authentication error, without bypasses. Use an
accessible source, or download through your authenticated Archive.org browser
and index the resulting ROM folder here. Backend Archive.org login/session
integration is not implemented; no account passwords or cookies are stored.
Google API keys or Google OAuth tokens do not establish an Archive.org session.
Log in to Archive.org using its Google sign-in in your browser; a shared
authenticated Archive.org page can be used for browser interactions, but does
not automatically authenticate the app's separate background HTTP client.

Downloaded files retain their **recorded origin**, independently of catalog
matching. Files indexed before provenance was available remain **Unknown**
unless an existing successful download record identifies that exact path.
A filename match or manual link does not invent an origin. Per-source origin
counts appear beside the source controls and in the library summary.

All downloads still use shared Batocera console folders. If an existing
filename belongs to another source (or has unknown origin), a new download uses
a source-tagged filename rather than overwriting it or changing its provenance.
No existing ROM files are moved.

The first download in a browser session asks you to confirm authorization. That
confirmation is not treated as independently verified permission.

### Fetch all games for one console in the browser

1. Choose **SNES** (or any other console) in the sidebar or console dropdown.
2. Click **Fetch game list** (**Refresh game list** once it has games). The server
   follows every pagination link for that console only, resuming completed-page
   checkpoints rather than repeating them.
3. Watch the progress banner. **Stop** stops after the current page/request and
   preserves progress. Only one browser-initiated crawl runs at a time.
4. When the console reports **all listing pages fetched**, search its games and
   check the titles you want. The **Selected** filter reviews your saved shortlist.
5. Use **Download selected**, or export JSON/CSV for planning.

The console shows both the site's advertised count and the catalog's unique-title
count: duplicate source URLs are intentionally merged, so these counts can differ.
Page completion means all discovered listing pages have been fetched, not that the
site's advertised total has been independently verified. Server restarts preserve
catalog/checkpoints and selections; the live job status itself is not persisted.
Use the CLI `--refresh` option to revisit an already completed console.
Do not run the CLI crawler concurrently with a browser crawl.

### Add download sources to games

Open a Romspedia game's details and choose **Set custom URL**.
Enter an absolute HTTPS download/source URL,
a license or permission reference, and confirm that you have permission to obtain
that ROM from that source. **Save source** adds an **Open download source** link.
**Edit custom URL** updates it; **Remove** in the same dialog removes it without
changing the game or your selection.

These are user-supplied, user-confirmed sources, **not independently verified**
licenses or tested download links. Do not enter credentials or confidential
information. A public link alone does not establish permission. External source links still open in a new tab. The separate background downloader
supports saved Romspedia download-page/direct-file URLs or discovers the actual
fast button on the chosen game's listing. It does not guess binary URLs.

Sources persist independently of scraped metadata, so crawl refreshes retain them.
Selection JSON (schema version 4) and CSV include `download_url`,
`permission_reference`, and `rights_status`. Games without a source have null/empty
source fields and `rights_status: "unverified"`; saved sources are marked
`"user_confirmed"`, not `"verified"`. Exports still describe metadata only, not
ROM binaries.

### Track your Batocera collection

Enter an absolute local ROM folder or `\\BATOCERA\share\roms` in the **Library**
tab and click **Scan folder**. Batocera must be online and its share
accessible from Windows. The scanner is read-only: it never changes ROMs,
gamelists, or files on the Pi.

- CRC32 and SHA-1 are enabled by default. They hash physical file bytes (the
  archive itself for ZIP/7z), not extracted ROM contents. Unchanged size/mtime
  reuse saved hashes. Large collections can take a long time over the network.
- Filename and console matching is conservative and preserves region differences.
  Unknown/ambiguous files remain for review; hashes are not used for identity
  matching without a reference database. Use **Link local file** or **Unlink**
  to correct associations. These decisions persist across rescans.
- **In library** is separate from your **Selected** shortlist. Present linked
  files set it automatically; otherwise you can set a manual marker in the game's
  details. The **In library** filter narrows the catalog. Linking does not
  move/delete files.
- Successful scans atomically replace that folder's snapshot; removed files
  remain in history as absent. Stopped/failed scans retain the previous snapshot,
  which may be stale. Rescan after copying files or reconnecting the share.
- Existing system `gamelist.xml` files supply factual title, genre, region,
  language, publisher, developer, release date, and supplied CRC32. Imports do
  not fetch descriptions or artwork. Run Batocera's built-in **ScreenScraper**
  scraper, then rescan here to import its metadata. Keep account credentials
  in Batocera; this app does not store or use them.
- Direct ScreenScraper API support is not implemented. It would require approved
  application credentials in addition to member credentials. Actual quotas
  depend on the account; a 20,000/day allowance has not been verified.
- JSON schema 4 includes downloaded flags, local file records and imported
  metadata. CSV adds local paths, CRC32 and SHA-1. Exports contain metadata only.

The browser serializes indexing, crawling, enrichment and downloading; stop or finish the
current job before starting another.

### Download games in the background

The ROM folder on the **Library** tab is the destination. Click a game's
**Download** button or **Download selected**, and confirm authorization the first
time in a browser session.

- Downloads run serially on the local server, not in the browser. Closing the
  browser tab does not stop them; shutting down the server does.
- For Romspedia, the downloader reads the actual listing button and download page, waits for
  the site's entire countdown (including the final redirect tick), then streams
  the offered file. No JavaScript, advertisements or downloaded files are executed.
- Only the selected source's Romspedia or Archive.org HTTPS hosts are supported, including all
  redirects. Captchas, unexpected markup, HTTP errors and rate limits stop the
  job visibly; no bypasses or automatic retry loops are used.
- Files are placed in the Batocera console subfolder (`snes`, `gba`, etc.); other
  consoles use their catalog slug. Existing linked files are skipped. Existing
  destination files are validated and indexed rather than overwritten.
- Transfers use uniquely named `.part` files, a 30-second network timeout and
  a 16 GiB limit. Content-Length is checked when available. ZIP entries are
  CRC-validated without extraction; ZIP validation also limits entry count and
  total uncompressed size. Stop/failure removes only that transfer's partial file.
- Completed files are CRC32/SHA-1 hashed and immediately linked to the chosen
  catalog game. This updates **Downloaded** without rescanning the entire share
  or changing your shortlist. Existing ROM files are untouched; metadata is
  staged separately as described below.
- The latest outcome per game (completed, skipped, failed, stopped or interrupted)
  persists in SQLite and appears beside its download button and in JSON exports.
  A failed batch stops at that game; retry skips already completed files.
  Interrupted transfers restart from scratch; byte-range resume is not implemented.
- If transfer succeeds but indexing fails, the file remains in place and the
  job reports failure explicitly. Retry validates/indexes it without overwriting.
  Only a full folder scan updates the folder's last-complete-scan timestamp.

Authorization is recorded as **user-confirmed**, not independently verified.

### Automatically accompany ROMs with Batocera metadata

Every successful or skipped download initiated through the app enriches **that
exact game**, including Archive.org entries. Existing facts and licensed Commons
artwork are reused; failed provider requests remain retryable. Available images
are copied atomically, without overwriting existing files, into the console's
`images` folder as `rom-catalog-<content-hash>.<extension>`, with a
`.license.json` attribution sidecar.

Native `<gameList><game>` XML is staged in `data\metadata`, using portable
`./...` ROM and image paths. Staging does **not** modify live `gamelist.xml`.
Provider/artwork/staging failures retain the downloaded ROM, continue the queue,
and show per-game warnings independently of the successful transfer outcome.
Use **Fetch / retry metadata** beside an indexed game to retry without fetching
its ROM again. Not all games have reusable images or factual detail fields.
Descriptions/videos and direct ScreenScraper API integration are not added.

To apply staged entries:

1. Stop Batocera's EmulationStation frontend; do not merely close this app tab.
2. Confirm **I have stopped the Batocera frontend** on the **Library** tab.
3. Click **Apply staged metadata** for the displayed ROM folder.
4. Restart the Batocera frontend afterward to reload its gamelists.

The merge adds entries or fills empty/missing fields only. Existing custom
names, artwork, favorites, statistics, comments, folders, and unrelated games
are preserved. Original XML is backed up beside each gamelist, with a
content-hash filename. Invalid/oversized XML, unsafe paths, duplicate ROM
entries, or concurrent changes stop the merge explicitly. Writes use temporary
files and atomic replacement. The stopped-frontend confirmation is essential:
optimistic change checks cannot prevent later writes from a running frontend.

Format reference: [Batocera EmulationStation gamelists](https://github.com/batocera-linux/batocera-emulationstation/blob/master/GAMELISTS.md).

### Fetch artwork and richer metadata

Click **Fetch for all Romspedia games** on the **Library** tab to enrich them.
The job is serial, resumable, shows live progress, and shares the stop button
with console crawling. Only one browser fetch job runs at a time.

- Romspedia detail pages supply factual **region, language (when listed), genre,
  filename, listed size, and listed file format**. Missing values stay unknown.
  A `.zip` filename establishes an archive format, not the contained ROM format.
  Facts are source-reported, not independently checked. No long descriptions,
  cheats, or ROM download endpoints are collected.
- Artwork discovery uses **Wikidata exact title/alias plus console and video-game
  identity**, then Commons image/logo properties. It does not choose the first
  loosely related search image. Supported platform mappings currently cover the
  initial PSP, PS2, GBA, NDS, 3DS and SNES platforms, plus Game Boy, Game Boy Color,
  NES, Nintendo 64, GameCube, Wii, Genesis and PlayStation.
- Images require explicit Commons CC BY, CC BY-SA, CC0, or public-domain metadata.
  The app caches small PNG/JPEG/WebP thumbnails in `data\artwork`, preserving and
  displaying author, requested attribution, source page, and license link.
  Game-related artwork can be a logo or image, not necessarily a box cover.
  Commons license claims are not a guarantee of legal accuracy; review the
  source page before redistribution, including trademark/design restrictions.
- Missing, ambiguous, unsupported-platform, and no-reusable-image outcomes are
  recorded explicitly. Not every game has suitable artwork. API/network errors
  stop the job with a visible error, preserving already saved metadata; retry
  resumes unfinished artwork checks rather than fetching those details again.
- Wikimedia search-overload, maxlag, and API rate-limit errors get at most three
  attempts, with logged 10/20-second backoff. Stop interrupts the backoff.
  Persistent provider errors still stop explicitly rather than being labeled
  missing artwork. HTTP/access/TLS errors are not bypassed or silently ignored.
- Artwork and metadata are included in selection JSON and CSV. JSON uses nested
  `metadata` and `artwork` objects; cached file paths are relative to the app's
  artwork directory, not embedded image bytes.

Python HTTPS works for Romspedia in this environment, but its Wikimedia requests
encountered an expired certificate chain. Wikimedia requests use native `curl`
with certificate verification still enabled and the native trust store; there is
no insecure TLS bypass. Python 3.12+ and `curl` are required; no packages are added.
The inspected Commons Doom cover was marked CC BY 3.0:
https://commons.wikimedia.org/wiki/File:Doom_classic_box_art.png.

```powershell
# A bounded enrichment batch, or all games (potentially hours).
python -m rom_catalog enrich --max-games 20
python -m rom_catalog enrich --max-games 0
# Refresh metadata/artwork checks, retaining selections and manual sources.
python -m rom_catalog enrich --refresh --max-games 20
```

```powershell
# Complete every console's paginated listings. This can take hours.
python -m rom_catalog crawl --max-pages 0
# Focus on console slugs from the console index.
python -m rom_catalog crawl --console gameboy-advance --max-pages 5
# Complete the SNES console only (the site's slug is super-nintendo).
python -m rom_catalog crawl --console super-nintendo --max-pages 0
# Revisit the focused console's pages, preserving selections.
python -m rom_catalog crawl --console gameboy-advance --refresh --max-pages 20
# Alternate UI port.
python -m rom_catalog serve --port 8766
```

The default is 20 listing pages per run, not the entire site. All consoles are
discovered first, then listing pages are processed in discovery order, spreading
the first batch across consoles. Pagination links extend a persistent queue.
An incomplete crawl is explicitly shown as partial in the UI. Pending-page counts
only include discovered pages, not unseen pagination.

## Data and crawl boundaries

- SQLite database: `data\catalog.sqlite3`. Back up this file while commands are
  stopped. An alternate path can be passed before the subcommand:
  `python -m rom_catalog --db 'D:\Catalog\catalog.sqlite3' serve`.
- Fields: title, console, source-page URL, site download count, site rating,
  category tags, first/last seen timestamps, selection state, and optional
  user-supplied download source and permission reference.
- Console crawling fetches only listing metadata. Optional enrichment fetches
  factual game detail fields and licensed Commons artwork; neither fetches ROM
  files, automatic download URLs, or long descriptions. Optional library indexing
  computes checksums of your existing local/shared files, not source ROMs.
- Source URLs are preserved for attribution. Keep exports local; review the
  site's terms before publishing or redistributing any catalog.
- `robots.txt` is checked each run. Requests are serial, spaced by at least three
  seconds and increased for published crawl delays/rate limits. Requests have a
  30-second timeout and a 5 MiB response limit.
- Access errors, rate limiting, unexpected markup, and invalid records stop the
  crawler explicitly. It does not solve CAPTCHAs, bypass controls, or silently
  mark failed pages complete. Fix the cause and rerun to resume.
- Each successfully parsed page and its discovered queue entries commit together.
  Refreshing updates metadata but retains historical titles; disappeared listings
  are not deleted or incorrectly labeled current. Use `last_seen` to assess age.
- The server binds only to loopback and checks Host/Origin. Do not expose it through
  a proxy or to the internet. No network-accessible deployment or authentication
  system is included.

## Additional download automation recommendations

The site's public catalog and permissive robots file do **not** establish a right
to download games. Only automate obtaining homebrew, public-domain, or otherwise
authorized ROMs. Owning a cartridge alone does not necessarily authorize downloading
someone else's copy; applicable law and licensing vary.

Recommended workflow:

1. **Select:** search/filter and check titles, then export `selection.json`.
   Original `url` fields remain metadata pages, not downloader inputs.
   Optional `download_url` fields are user-supplied sources; `rights_status` is
   `"user_confirmed"` only after your source/permission confirmation.
2. **Verify:** for each selected title, record a license/permission reference and
   an authorized download source. Prefer official developer sources for homebrew.
   Keep unverified items out of the download queue.
3. **Plan:** show an approval preview with filenames, expected sizes where known,
   destination directories, duplicates, and estimated disk use. Organize files as
   `downloads\<console>\<title>` with safe Windows filenames.
4. **Queue:** use a separate downloader such as aria2 for approved direct URLs
   whose source permits automation. Start with one active download; honor host
   limits, Retry-After, and bounded retry/backoff. Resume only when the source
   supports range requests and its validators still match.
5. **Validate:** write to partial files, check size and published checksums when
   available, compute SHA-256 for local deduplication, and rename only on success.
   Record pending/running/completed/failed states. Never execute downloaded files
   or automatically extract untrusted archives.
6. **Schedule later:** use Windows Task Scheduler to run an approved queue or
   incremental metadata crawl. Prevent overlapping runs, log failures, and keep
   manual approval for newly selected items. No scheduled tasks are created here.

JSON is the machine-readable selection manifest and CSV is convenient for
spreadsheet review. A next version could add independent rights verification,
region/language metadata from permitted sources, saved selection rules, and
the approval/queue view without coupling downloads to the scraper.

## Tests

```powershell
python -m unittest discover -s tests -v
node --check .\rom_catalog\static\app.js
```
