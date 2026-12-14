"""
PeakRDL exporter integration
"""

from typing import TYPE_CHECKING

try:
    from peakrdl.config import schema as _peakrdl_schema  # pyrefly: ignore[missing-import]
except ImportError:
    _peakrdl_schema = None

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


def _add_boolean_pair(
    arg_group: "argparse._ActionsContainer",
    *,
    dest: str,
    enabled: str,
    disabled: str,
    noun: str,
) -> None:
    """Add symmetric opt-in/opt-out flags with an unspecified default."""
    arg_group.add_argument(
        enabled,
        dest=dest,
        action="store_true",
        default=None,
        help=f"Generate {noun}",
    )
    arg_group.add_argument(
        disabled,
        dest=dest,
        action="store_false",
        help=f"Do not generate {noun}",
    )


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

    # peakrdl-cli registers each definition as a *soft* UDP, which is only
    # usable once the RDL declares it. Users pass the shipped
    # ``pybind11_udps.rdl`` (see ``peakrdl_pybind11.UDP_RDL_PATH``) ahead of
    # their own sources. ``Pybind11Exporter.register_udps()`` registers hard.
    udp_definitions = _build_udp_definitions()

    # Native PeakRDL configuration, loaded from the ``[pybind11]`` table in
    # peakrdl.toml. Missing values remain None so profiles supply defaults.
    cfg_schema = (
        {
            "output_profile": _peakrdl_schema.Choice(["full", "compact", "minimal"]),
            "gen_pyi": _peakrdl_schema.Boolean(),
            "gen_schema": _peakrdl_schema.Boolean(),
            "gen_interrupts": _peakrdl_schema.Boolean(),
            "gen_aliases": _peakrdl_schema.Boolean(),
            "root_mirror": _peakrdl_schema.Boolean(),
        }
        if _peakrdl_schema is not None
        else {}
    )

    def add_exporter_arguments(self, arg_group: "argparse._ActionsContainer") -> None:
        """Add exporter-specific arguments to the command line"""
        arg_group.add_argument(
            "--backend",
            choices=("auto", "native", "data"),
            default="auto",
            help="auto selects data for large maps; native generates C++; data writes registers.npz",
        )
        arg_group.add_argument(
            "--auto-threshold",
            type=parse_auto_threshold,
            default=5000,
            metavar="COUNT",
            help="Use data in auto mode when distinct register paths exceed COUNT (default: 5000)",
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
            "--output-profile",
            choices=("full", "compact", "minimal"),
            default=None,
            help=(
                "Native optional-output profile: full preserves the historical manifest; compact omits "
                "schema/root mirrors; minimal omits all optional artifacts. Ignored by the data backend."
            ),
        )
        _add_boolean_pair(
            arg_group,
            dest="gen_pyi",
            enabled="--gen-pyi",
            disabled="--no-gen-pyi",
            noun=".pyi stub files (data backend: the typed loader module and its stub)",
        )
        _add_boolean_pair(
            arg_group,
            dest="gen_schema",
            enabled="--gen-schema",
            disabled="--no-gen-schema",
            noun="schema.json",
        )
        _add_boolean_pair(
            arg_group,
            dest="gen_interrupts",
            enabled="--gen-interrupts",
            disabled="--no-gen-interrupts",
            noun="interrupt metadata",
        )
        _add_boolean_pair(
            arg_group,
            dest="gen_aliases",
            enabled="--gen-aliases",
            disabled="--no-gen-aliases",
            noun="alias metadata",
        )
        _add_boolean_pair(
            arg_group,
            dest="root_mirror",
            enabled="--root-mirror",
            disabled="--no-root-mirror",
            noun="legacy root mirror copies",
        )
        arg_group.add_argument(
            "--split-bindings",
            dest="split_bindings",
            type=int,
            metavar="COUNT",
            default=100,
            help=(
                "Split bindings into multiple files for parallel compilation when the distinct "
                "structural register type count exceeds this threshold. Set to 0 to disable "
                "splitting. Ignored when --split-by-hierarchy is used. (default: 100)"
            ),
        )
        arg_group.add_argument(
            "--split-by-hierarchy",
            dest="split_by_hierarchy",
            action="store_true",
            default=False,
            help=(
                "Group bindings by addrmap/regfile hierarchy instead of by register type count. "
                "Each shared register type belongs to its first instance's hierarchy group."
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

            # Output profiles are native-only; the typed loader follows gen_pyi alone.
            gen_pyi = getattr(options, "gen_pyi", None)
            if gen_pyi is None:
                gen_pyi = (getattr(self, "cfg", {}) or {}).get("gen_pyi")
            export_datadriven(
                top_node,
                options.output,
                soc_name=getattr(options, "soc_name", None),
                gen_pyi=gen_pyi is not False,
            )
            return

        exporter = Pybind11Exporter()

        # Get soc_name from options or derive from input
        soc_name = getattr(options, "soc_name", None)
        if soc_name is None:
            soc_name = top_node.inst_name or "soc"

        soc_version = getattr(options, "soc_version", "0.1.0")
        cli_profile = getattr(options, "output_profile", None)
        cfg = getattr(self, "cfg", {}) or {}
        output_profile = cli_profile or cfg.get("output_profile") or "full"

        # An explicitly selected CLI profile supersedes the TOML artifact
        # selections as a unit. Explicit artifact flags then override either
        # source. Without a CLI profile, TOML artifact values refine its TOML
        # profile in the same way programmatic keyword overrides do.
        cfg_overrides = {} if cli_profile is not None else cfg

        def output_value(name: str) -> bool | None:
            cli_value = getattr(options, name, None)
            return cli_value if cli_value is not None else cfg_overrides.get(name)

        gen_pyi = output_value("gen_pyi")
        gen_schema = output_value("gen_schema")
        gen_interrupts = output_value("gen_interrupts")
        gen_aliases = output_value("gen_aliases")
        root_mirror = output_value("root_mirror")
        split_bindings = getattr(options, "split_bindings", 100)
        split_by_hierarchy = getattr(options, "split_by_hierarchy", False)
        interrupt_pattern = getattr(options, "interrupt_pattern", None)
        udp_config = getattr(options, "udp_config", None)
        strict_fields = getattr(options, "strict_fields", None)

        exporter.export(
            top_node,
            options.output,
            soc_name=soc_name,
            soc_version=soc_version,
            gen_pyi=gen_pyi,
            output_profile=output_profile,
            gen_schema=gen_schema,
            gen_interrupts=gen_interrupts,
            gen_aliases=gen_aliases,
            root_mirror=root_mirror,
            split_bindings=split_bindings,
            split_by_hierarchy=split_by_hierarchy,
            interrupt_pattern=interrupt_pattern,
            udp_config=udp_config,
            strict_fields=strict_fields,
        )

        # Run sibling-unit CLI handlers after the primary export. Order
        # matters for some siblings (e.g. ``--explore`` wants to drop
        # into a REPL only after generated files are on disk).
        from .cli import run_handlers

        run_handlers(options)
