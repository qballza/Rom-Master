import argparse
import sqlite3
import subprocess
import sys
from urllib.error import HTTPError, URLError

from .catalog import DEFAULT_DB, connect, crawl
from .enrichment import enrich
from .server import serve


def main():
    parser = argparse.ArgumentParser(description="Local ROM catalog with user-confirmed background downloads")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    sub = parser.add_subparsers(dest="command", required=True)
    scraper = sub.add_parser("crawl", help="Discover consoles and resume metadata listings")
    scraper.add_argument("--max-pages", type=int, default=20, help="Listing pages per run; 0 for all")
    scraper.add_argument("--console", action="append", help="Console slug; repeat to select multiple")
    scraper.add_argument("--refresh", action="store_true", help="Revisit saved pages, preserving selections")
    enrichment = sub.add_parser("enrich", help="Fetch factual details and find licensed Commons artwork")
    enrichment.add_argument("--max-games", type=int, default=20, help="Games per run; 0 for all")
    enrichment.add_argument("--refresh", action="store_true", help="Revisit previously enriched games")
    web = sub.add_parser("serve", help="Start loopback-only catalog UI")
    web.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command == "crawl" and args.max_pages < 0:
        parser.error("--max-pages must be >= 0")
    if args.command == "enrich" and args.max_games < 0:
        parser.error("--max-games must be >= 0")
    try:
        if args.command in ("crawl", "enrich"):
            db = connect(args.db)
            try:
                if args.command == "crawl":
                    crawl(db, args.max_pages, args.console, args.refresh)
                else:
                    enrich(db, args.db, args.max_games, refresh=args.refresh)
            finally:
                db.close()
        else:
            serve(args.db, args.port)
    except KeyboardInterrupt:
        print("\nStopped. Completed-page checkpoints and selections are preserved.", file=sys.stderr)
    except (HTTPError, URLError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"ERROR: {error}. Crawl stops rather than bypassing access controls; rerun to resume.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
