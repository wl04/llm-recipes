"""Build the offline design review in dist/ui-preview/."""

import argparse
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from . import generate
from .review import ROOT


def main(destination: Path = ROOT / "dist/ui-preview") -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true", help="Render overview.png with Chrome")
    args = parser.parse_args()
    generate(destination)
    if args.export:
        with TemporaryDirectory() as profile:
            subprocess.run(
                [
                    "google-chrome",
                    "--headless",
                    f"--user-data-dir={profile}",
                    "--no-first-run",
                    "--disable-background-networking",
                    "--disable-extensions",
                    "--window-size=1800,2000",
                    "--hide-scrollbars",
                    f"--screenshot={destination / 'overview.png'}",
                    (destination / "overview.html").as_uri(),
                ],
                check=True,
                timeout=60,
            )
    print((destination / "index.html").as_uri())


if __name__ == "__main__":
    main()
