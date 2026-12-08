"""Run with ``python -m peakrdl_pybind11.signoff``; no C++ build is required."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import cast

from ..datadriven import build_database, load_database
from .adapter import Master
from .evidence import DETAILS
from .simulator import PolicySimulator
from .suite import RunConfig, run
from .udps import register_udps


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Derived SystemRDL reset/access signoff with closing evidence"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--rdl", type=Path, nargs="+", help="SystemRDL source files (compiled in order)")
    source.add_argument("--db", type=Path, help="Build-free NPZ database or export directory")
    parser.add_argument("-I", "--include-dir", type=Path, action="append", default=[])
    parser.add_argument("-t", "--top", help="Top-level addrmap definition to elaborate")
    parser.add_argument(
        "--declared-udps",
        action="store_true",
        help="Use signoff UDP declarations in the RDL instead of registering built-ins",
    )
    parser.add_argument("-o", "--output-dir", type=Path, required=True)
    parser.add_argument(
        "--master", default="sim", help="sim, or module:factory (a zero-argument Python factory)"
    )
    parser.add_argument("--hardware", action="store_true", help="Use an explicitly selected user master")
    parser.add_argument(
        "--allow-writes", action="store_true", help="Permit destructive hardware write probes"
    )
    parser.add_argument(
        "--destructive-reads", action="store_true", help="Opt in to rclr/rset tests, run last"
    )
    parser.add_argument("--no-side-effects", action="store_true", help="Forbid writes and destructive reads")
    parser.add_argument(
        "--power-domain", action="append", default=[], help="Enable this power domain (repeatable)"
    )
    parser.add_argument("--security-domain", action="append", default=[], help="Enable this security domain")
    parser.add_argument("--batch-size", type=int, default=65536)
    parser.add_argument(
        "--evidence-detail",
        choices=DETAILS,
        default="full",
        help="full: every record (default); failures: non-passed records in full, passed as ranges; "
        "summary: only failed records in full, all others as ranges",
    )
    parser.add_argument(
        "--compress", action="store_true", help="Write gzip reports (signoff.json.gz/.xml.gz)"
    )
    args = parser.parse_args(argv)
    if args.hardware and args.master == "sim":
        parser.error("--hardware requires --master module:factory, not the simulator")
    if not args.hardware and args.master != "sim":
        parser.error("A user master requires --hardware; it is never silently treated as simulation")
    if args.batch_size <= 0:
        parser.error("--batch-size must be positive")
    if args.rdl:
        from systemrdl import RDLCompiler

        compiler = RDLCompiler()
        if not args.declared_udps:
            register_udps(compiler)
        for path in args.rdl:
            compiler.compile_file(str(path), incl_search_paths=[str(p) for p in args.include_dir])
        database = build_database(compiler.elaborate(top_def_name=args.top))
    else:
        database = load_database(args.db)
    if args.master == "sim":
        master: Master = PolicySimulator(database)
    else:
        module, separator, name = args.master.partition(":")
        if not separator or not module or not name:
            parser.error("--master must be sim or module:factory")
        factory = getattr(importlib.import_module(module), name)
        master = cast(Master, factory())
    result = run(
        database,
        master,
        config=RunConfig(
            power_domains=frozenset(args.power_domain),
            security_domains=frozenset(args.security_domain),
            hardware=args.hardware,
            allow_writes=args.allow_writes,
            destructive_reads=args.destructive_reads,
            no_side_effects=args.no_side_effects,
            batch_size=args.batch_size,
        ),
    )
    result.write_reports(args.output_dir, detail=args.evidence_detail, compress=args.compress)
    print(
        json.dumps(
            {"coverage": {k: asdict(v) for k, v in result.coverage.items()}, "successful": result.successful}
        )
    )
    return 0 if result.successful else 1


if __name__ == "__main__":
    sys.exit(main())
