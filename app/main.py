"""Entry point: python3 -m app.main [--host H] [--port P] [--state FILE]"""
from __future__ import annotations

import argparse
import os
import sys

from .server import serve

DEFAULT_STATE = os.environ.get("WORKSHOP_STATE", os.path.join(os.path.dirname(__file__), "..", "data", "workshop.json"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Workshop practical-qualification service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state", default=DEFAULT_STATE,
                        help="JSON state file (created on first write)")
    args = parser.parse_args(argv)
    serve(args.host, args.port, os.path.abspath(args.state))
    return 0


if __name__ == "__main__":
    sys.exit(main())
