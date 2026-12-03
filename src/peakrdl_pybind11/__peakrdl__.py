"""
PeakRDL exporter integration
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse

    from peakrdl.plugins.exporter import ExporterSubcommandPlugin
    from systemrdl.node import AddrmapNode
else:
    try:
        from peakrdl.plugins.exporter import ExporterSubcommandPlugin  # pyrefly: ignore[missing-import]
    except ImportError:
        # peakrdl is an optional dependency
        ExporterSubcommandPlugin = object  # type: ignore[misc]

from . import cli as _cli
from .cli._backend import parse_auto_threshold, select_backend
from .exporter import _KNOWN_UDPS, Pybind11Exporter


def _build_udp_definitions() -> list[type]:
    """Build UDP definition classes for peakrdl-cli auto-registration."""
    from systemrdl import component as _comp
    from systemrdl.udp import UDPDefinition

    component_cls_map = {"reg": _comp.Reg, "field": _comp.Field}
    udps: list[type] = []
    for prop_name, component, prop_type in _KNOWN_UDPS:
        udps.append(
            type(
                f"_UDPDef_{prop_name}",
                (UDPDefinition,),
                {
                    "name": prop_name,
                    "valid_components": {component_cls_map[component]},
                    "valid_type": prop_type,
                },
            )
        )
    return udps


class Exporter(ExporterSubcommandPlugin):
    """Entry point for PeakRDL exporter plugin"""

    name = "pybind11"
    short_desc = "Export SystemRDL to PyBind11 modules for Python-based hardware testing"
    long_desc = (
        "Generate PyBind11 C++ bindings and Python modules from SystemRDL register descriptions. "
        "This exporter creates a complete Python API for hardware register access with pluggable "
        "master backends (Mock, OpenOCD, SSH, or custom)."
    )

    # peakrdl-cli inspects this and pre-registers each UDP definition with
    # the compiler before parsing the user's RDL, so users do not need to
    # declare `property is_flag {...};` etc. themselves.
    udp_definitions = _build_udp_definitions()

    def add_exporter_arguments(self, arg_group: "argparse._ActionsContainer") -> None:
        """Add exporter-specific arguments to the command line"""
        arg_group.add_argument(
            "--backend",
            choices=("auto", "native", "data"),
            default="auto",
            help="auto selects data for large mem-free maps; native generates C++; data writes registers.npz",
        )
        arg_group.add_argument(
            "--auto-threshold",
            type=parse_auto_threshold,
            default=5000,
            metavar="COUNT",
            help="Use data in auto mode when distinct register paths exceed COUNT and the design has no mem (default: 5000)",
        )
        arg_group.add_argument(
            "--soc-name",
            dest="soc_name",
            metavar="NAME",
            help="Name of the generated SoC module (default: derived from input file)",
        )
        arg_group.add_argument(
            "--soc-version",
            dest="soc_version",
            metavar="VERSION",
            default="0.1.0",
            help="Version string for the generated SoC module (default: 0.1.0)",
        )
        arg_group.add_argument(
            "--gen-pyi",
            dest="gen_pyi",
            action="store_true",
            default=True,
            help="Generate .pyi stub files for type hints (default: enabled)",
        )
        arg_group.add_argument(
            "--no-gen-pyi", dest="gen_pyi", action="store_false", help="Disable generation of .pyi stub files"
        )
        arg_group.add_argument(
            "--split-bindings",
            dest="split_bindings",
            type=int,
            metavar="COUNT",
            default=100,
            help=(
                "Split bindings into multiple files for parallel compilation when register count "
                "exceeds this threshold. This significantly speeds up compilation for large "
                "register maps. Set to 0 to disable splitting. Ignored when --split-by-hierarchy "
                "is used. (default: 100)"
            ),
        )
        arg_group.add_argument(
            "--split-by-hierarchy",
            dest="split_by_hierarchy",
            action="store_true",
            default=False,
            help=(
                "Split bindings by addrmap/regfile hierarchy instead of by register count. "
                "This keeps related registers together in the same compilation unit, providing "
                "more logical grouping and better organization. Recommended for large designs "
                "with clear hierarchical structure."
            ),
        )
        arg_group.add_argument(
            "--interrupt-pattern",
            dest="interrupt_pattern",
            metavar="REGEX",
            default=None,
            help=(
                "Override the regex used by the feature_detection plugin to identify "
                "interrupt state registers (default matches INTR_STATE / intr_status / "
                "*_INT_STATUS). The pattern is matched against the register's inst_name "
                "with re.fullmatch."
            ),
        )
        arg_group.add_argument(
            "--udp-config",
            dest="udp_config",
            metavar="PATH",
            default=None,
            help=(
                "Path to a TOML file declaring typed wrappers for user-defined "
                "properties (UDPs), per sketch §8.2 / §18. The file maps UDP names "
                "to one of {int, bool, str, float}; declared types replace the "
                "default Any on info.tags.<udp_name> for type-checkers. Undeclared "
                "UDPs fall back to the permissive TagsNamespace. Requires Python "
                "3.11+ (uses stdlib tomllib)."
            ),
        )

        # Sibling-unit CLI extensions (Unit 24 and friends) discover
        # themselves under :mod:`peakrdl_pybind11.cli`. Each registers
        # its own flags directly on this argparse group. These are *not*
        # new top-level subcommands of ``peakrdl``; they extend the
        # existing ``peakrdl pybind11`` invocation.
        _cli.discover_subcommands(arg_group)

    def do_export(self, top_node: "AddrmapNode", options: "argparse.Namespace") -> None:
        """Execute the export"""
        # Sibling-unit subcommands (--diff / --replay / --watch) may
        # claim the run before any export work happens; if any of them
        # returns truthy we are done here. ``--explore`` is post-export
        # and goes through ``run_post_handlers`` below.
        if _cli.try_handle(options):
            return

        backend = getattr(options, "backend", "auto")
        if backend == "auto":
            backend = select_backend(top_node, getattr(options, "auto_threshold", 5000))
            import sys

            print(f"peakrdl pybind11: --backend auto selected '{backend}'", file=sys.stderr)
        if backend == "data":
            from .datadriven import export_datadriven

            export_datadriven(top_node, options.output)
            return

        exporter = Pybind11Exporter()

        # Get soc_name from options or derive from input
        soc_name = getattr(options, "soc_name", None)
        if soc_name is None:
            soc_name = top_node.inst_name or "soc"

        soc_version = getattr(options, "soc_version", "0.1.0")
        gen_pyi = getattr(options, "gen_pyi", True)
        split_bindings = getattr(options, "split_bindings", 100)
        split_by_hierarchy = getattr(options, "split_by_hierarchy", False)
        interrupt_pattern = getattr(options, "interrupt_pattern", None)
        udp_config = getattr(options, "udp_config", None)

        exporter.export(
            top_node,
            options.output,
            soc_name=soc_name,
            soc_version=soc_version,
            gen_pyi=gen_pyi,
            split_bindings=split_bindings,
            split_by_hierarchy=split_by_hierarchy,
            interrupt_pattern=interrupt_pattern,
            udp_config=udp_config,
        )

        # Run sibling-unit CLI handlers after the primary export. Order
        # matters for some siblings (e.g. ``--explore`` wants to drop
        # into a REPL only after generated files are on disk).
        from .cli import run_handlers

        run_handlers(options)
