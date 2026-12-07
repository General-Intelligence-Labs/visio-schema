"""A plain HTTP PUT receiver, to try recording_uploader without a bucket.

Each PUT lands under ``--dir`` at its URL path and is answered with the body's
MD5 as its ETag, as S3 answers a single PUT, so the plugin checks every part.

    python receiver.py --port 8000 --dir received
    visio-plugin configure --host <device> endpoint=http://<this machine>:8000

Leave the plugin's ``bucket`` setting empty: the plugin then sends each file
as an unsigned ``PUT http://<this machine>:8000/<prefix><session>/<file>``,
and this script writes it to ``received/<prefix><session>/<file>``. The
computer must be reachable from the device: on the same network, or on the
device's USB link or access point.

This is a test tool, not a server to expose: no authentication, plain http,
and anyone who can reach the port can write files under ``--dir``. Only the
standard library is used.
"""
from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

# The body is read and written in pieces of this size, so a large part never
# has to fit in memory.
CHUNK = 1 << 20


class Receiver(BaseHTTPRequestHandler):
    """The request handler: PUT only (http.server answers any other method 501)."""

    # The directory files are written under; main() sets it.
    root: Path

    def do_PUT(self) -> None:
        # The URL path, percent-decoded (the plugin percent-encodes the key),
        # made relative: "/session_00001/part_0000.mcap" becomes
        # "session_00001/part_0000.mcap".
        rel = Path(unquote(urlsplit(self.path).path).lstrip("/"))
        target = (self.root / rel).resolve()
        # Refuse anything that would land outside --dir, such as "../x".
        if self.root not in target.parents or ".." in rel.parts:
            self.send_error(400, "bad path")
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        # Copy exactly Content-Length bytes to the file, hashing as it goes:
        # the MD5 of what arrived is what the plugin compares with its own.
        left = int(self.headers.get("Content-Length", 0))
        md5 = hashlib.md5()
        with open(target, "wb") as f:
            while left:
                piece = self.rfile.read(min(left, CHUNK))
                if not piece:
                    break  # the connection closed early
                md5.update(piece)
                f.write(piece)
                left -= len(piece)
        if left:
            self.send_error(400, "body shorter than Content-Length")
            return
        # Success: 200 with the MD5 as a quoted ETag, the form the plugin
        # checks (main.c's checksum_matches), and an empty body.
        self.send_response(200)
        self.send_header("ETag", f'"{md5.hexdigest()}"')
        self.send_header("Content-Length", "0")
        self.end_headers()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--dir", type=Path, default=Path("received"))
    args = p.parse_args()
    Receiver.root = args.dir.resolve()
    Receiver.root.mkdir(parents=True, exist_ok=True)
    print(f"receiving into {Receiver.root} on :{args.port}")
    # One thread per connection, so parallel uploads (the plugin's
    # `parallel` setting) are received at once. Listens on every interface.
    ThreadingHTTPServer(("", args.port), Receiver).serve_forever()


if __name__ == "__main__":
    main()
