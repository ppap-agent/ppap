"""Render the standalone Feishu Project UI as a ConfigMap for server-side apply."""

import argparse
import base64
import gzip
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("html", type=Path, help="single-file HTML build")
    args = parser.parse_args()
    html = args.html.read_bytes()
    if b"<html" not in html.lower() or b"</html>" not in html.lower():
        parser.error("expected a complete HTML document")
    compressed = gzip.compress(html, mtime=0)
    if len(compressed) > 1024 * 1024:
        parser.error("compressed UI exceeds the 1 MiB ConfigMap limit")
    manifest = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "ppap-meego-ui", "namespace": "ppap-test"},
        "binaryData": {"index.html.gz": base64.b64encode(compressed).decode("ascii")},
    }
    print(json.dumps(manifest))


if __name__ == "__main__":
    main()
