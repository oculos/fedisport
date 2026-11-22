"""`fedisport` command line: instance administration.

Keeps the command-map shape of the 2025 prototype's coach.py.
"""

import argparse
import json
import sys
from pathlib import Path

from fedisport.crypto import generate_secret
from fedisport.domain import format as fmt
from fedisport.ingest.metrics import summarize
from fedisport.ingest.parsers import parse


def cmd_gen_secret(args: argparse.Namespace) -> None:
    print(generate_secret())


def cmd_inspect(args: argparse.Namespace) -> None:
    """Parse a workout file locally and print what Fedisport would make of it."""
    path = Path(args.file)
    activity = parse(path.name, path.read_bytes())
    s = summarize(activity.samples, device=activity.device)
    out = {
        "format": activity.source_format,
        "sport": activity.sport,
        "indoor": activity.indoor,
        "totals_from": s.source,
        "timer": fmt.duration(s.timer_s) if s.timer_s else None,
        "samples": len(activity.samples),
        "start": s.start_time.isoformat(),
        "headline": fmt.headline(activity.sport, s.distance_m, s.moving_s),
        "distance_m": round(s.distance_m, 1),
        "elapsed": fmt.duration(s.elapsed_s),
        "moving": fmt.duration(s.moving_s),
        "elevation_gain_m": round(s.elevation_gain_m),
        "avg_hr": s.avg_hr,
        "max_hr": s.max_hr,
        "splits": [fmt.duration(x.elapsed_s) for x in s.splits],
    }
    print(json.dumps(out, indent=2))


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fedisport", description="Fedisport instance tools")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("gen-secret", help="print a new key-encryption key").set_defaults(
        func=cmd_gen_secret)
    i = sub.add_parser("inspect", help="parse a .fit/.gpx/.tcx file and print the summary")
    i.add_argument("file")
    i.set_defaults(func=cmd_inspect)
    return p


def main(argv: list[str] | None = None) -> None:
    args = make_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main(sys.argv[1:])
