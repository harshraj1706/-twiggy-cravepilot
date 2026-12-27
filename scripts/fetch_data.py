"""Fetch the official archive at image build time and verify it before reading."""
import argparse
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

URL = "https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip"
DIGEST = "c05d33d4d9099778d618b759b38c6c995690047e83b50cb12ba56ad35ce5c68f"


def fetch(directory: Path, archive: Path | None = None, include_intents: bool = False):
    if archive:
        raw = archive.read_bytes()
    else:
        with urlopen(URL, timeout=35) as response:
            raw = response.read(2_000_000)
    if sha256(raw).hexdigest() != DIGEST:
        raise ValueError("Unexpected archive. Check the official Twiggy v1 dataset.")
    directory.mkdir(exist_ok=True, parents=True)
    names = ["restaurants.json", "dishes.json"]
    if include_intents:
        names.append("intents.json")
    with ZipFile(BytesIO(raw)) as z:
        for name in names:
            (directory / name).write_bytes(z.read("twiggy_genie_v1/" + name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--include-intents", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("twiggy_genie_v1"))
    args = parser.parse_args()
    fetch(args.out, args.archive, args.include_intents)
