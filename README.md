# Rom-Master

A local web app for cataloging games, managing downloads and keeping a
[Batocera](https://batocera.org/) ROM library organised. Python and plain
JavaScript, with no third-party packages.

> Rom-Master is an independent community project. It is **not affiliated with or
> endorsed by** Batocera, Romspedia, the Internet Archive or ScreenScraper.
> It ships no games, BIOS files or artwork. You are responsible for only
> downloading content you have the legal right to obtain where you live.

## Why I built this

I wanted to better organise and handle downloads for the retro gaming platform
Batocera, so I created this. Comments and improvements are encouraged:
[open an issue](https://github.com/qballza/Rom-Master/issues) or send a pull
request.

## Features

- Browse, search and sort game catalogs per console, in a grid or list
- Keep each source separate, or search all of them together
- Select games and download them in the background, straight into Batocera's
  console folders, without overwriting existing files
- Scan your ROM share (read-only) to see what you already have
- Record where each downloaded file came from
- Fetch details and openly licensed artwork, then add them to Batocera's
  `gamelist.xml` without replacing your own metadata
- Export your selections as JSON or CSV

## Screenshots

Shown with made-up demo titles.

![Browse view with a grid of games and two selected](docs/images/browse.png)

![Library view with ROM folder scanning and metadata controls](docs/images/library.png)

## Requirements

- [Python 3.12 or newer](https://www.python.org/downloads/)
- A ROM folder: local, or your Batocera network share
- Developed on Windows. Automated tests run on Windows and Ubuntu; macOS is
  untested. Reports from other systems are welcome.

## Quick start

```shell
git clone https://github.com/qballza/Rom-Master.git
cd Rom-Master
python -m rom_catalog crawl --max-pages 20
python -m rom_catalog serve
```

No Git? Use **Code > Download ZIP** on GitHub and run the last two commands in
the extracted folder.

Open <http://127.0.0.1:8765>.

## Use it with Batocera

1. Switch Batocera on and check that Windows can open `\\BATOCERA\share\roms`.
2. In Rom-Master, open **Library**, enter that path and click **Scan folder**.
3. Open **Browse**, pick a console and click **Fetch game list**.
4. Select games and click **Download selected**.
5. To add artwork and details: stop the Batocera frontend, then use
   **Apply staged metadata** on the Library tab and restart the frontend.

Rom-Master runs on your computer and writes to the share. It is not a Batocera
add-on and does not need to be installed on the device.

## Security

The web server listens only on `127.0.0.1`. It has no user accounts, so do not
expose it to a network through a proxy or port forwarding. Your catalog,
selections and downloaded metadata stay in the local `data` folder, which Git
ignores.

## Documentation

- [User guide](docs/GUIDE.md): sources, downloads, scanning, metadata and limits
- [Contributing](CONTRIBUTING.md): report problems or submit changes
- [Changelog](CHANGELOG.md): what changed in each version

## License

[MIT](LICENSE)
