"""Derived reset and access-policy checks over a compact register database."""

from __future__ import annotations

from dataclasses import dataclass, fields

import numpy as np

from ..datadriven.database import READ, WRITE, RegisterDatabase
from ..errors import SideEffectError
from ..runtime.side_effects import check_read_allowed
from .adapter import FieldSpec, GroupSpec, Master, SignoffAdapter
from .evidence import FAILED, PASSED, PENDING, SKIPPED, UNCHECKED, Check, GroupResult, SignoffResult


@dataclass(frozen=True)
class RunConfig:
    """Hardware mutations require explicit permission, independently of transport.

    Domain names are allowlists: every annotated ancestor must be enabled.
    A skipped/disabled field gates its entire register to avoid collateral bus
    side effects. ``no_side_effects`` forbids writes as well as destructive reads.
    """

    power_domains: frozenset[str] = frozenset()
    security_domains: frozenset[str] = frozenset()
    hardware: bool = False
    allow_writes: bool = False
    destructive_reads: bool = False
    no_side_effects: bool = False
    batch_size: int = 65536


@dataclass
class _ReadProbe:
    on_read: str
    path: str = "signoff"

    @property
    def info(self) -> _ReadProbe:
        return self


def _gated(group: GroupSpec, config: RunConfig) -> str:
    reasons = [f"signoff_skip: {reason or 'explicitly excluded'}" for reason in group.skip_reasons]
    for domain in group.power_domains:
        if domain not in config.power_domains:
            reasons.append(f"power domain not enabled: {domain}")
    for domain in group.security_domains:
        if domain not in config.security_domains:
            reasons.append(f"security domain not enabled: {domain}")
    return "; ".join(reasons)


def _fill(result: GroupResult, status: int, reason: str) -> None:
    for check in (*result.reset, *result.access):
        check.statuses.fill(status)
        check.reason = reason
    result.register_statuses.fill(status)


def _compare(check: Check, observed: np.ndarray, expected: np.ndarray | int, phase: str) -> None:
    failed = np.flatnonzero(observed != expected)
    if not len(failed):
        return
    check.statuses[failed] = FAILED
    for offset in failed:
        index = int(offset)
        if index not in check.failures:
            check.failures[index] = {
                "expected": int(expected[index]) if isinstance(expected, np.ndarray) else int(expected),
                "observed": int(observed[index]),
                "phase": phase,
            }
            check.reasons[index] = f"{phase}: value differs from the RDL policy"


def _after_read(group: GroupSpec, values: np.ndarray) -> np.ndarray:
    clear, set_bits = 0, 0
    for field in group.fields:
        if field.access & READ:
            if field.on_read == "rclr":
                clear |= field.mask
            elif field.on_read == "rset":
                set_bits |= field.mask
    if not (clear or set_bits):
        return values
    return (values & (((1 << (group.width * 8)) - 1) ^ clear)) | set_bits


def _expected_write(group: GroupSpec, current: np.ndarray, payload: np.ndarray, phase: int) -> np.ndarray:
    """Reference equations, independent of the simulator implementation."""
    expected = current.copy()
    full_mask = (1 << (group.width * 8)) - 1
    for field in group.fields:
        if not field.access & WRITE or (field.sw in ("rw1", "w1") and phase > 0):
            continue
        limit = (1 << field.width) - 1
        old = (current >> field.lsb) & limit
        written = (payload >> field.lsb) & limit
        token = field.on_write
        if token in ("woclr", "wzc"):
            value = old & (limit ^ written if token == "woclr" else written)
        elif token in ("woset", "wzs"):
            value = old | (written if token == "woset" else limit ^ written)
        elif token in ("wot", "wzt"):
            value = old ^ (written if token == "wot" else limit ^ written)
        elif token == "wclr":
            value = np.zeros_like(old)
        elif token == "wset":
            value = np.full_like(old, limit)
        else:
            value = written
        expected = (expected & (full_mask ^ field.mask)) | (value << field.lsb)
    return expected


def _slice(values: np.ndarray, field: FieldSpec) -> np.ndarray:
    return (values >> field.lsb) & ((1 << field.width) - 1)


def _transport_failure(result: GroupResult, error: Exception, operation: str) -> None:
    # A report boundary, not a retry/fallback: all checks in this transport
    # batch are failed, and no more accesses to this register group are made.
    _fill(result, FAILED, f"{operation} raised {type(error).__name__}: {error}")


_READ_PROVEN_EFFECTS = ("rclr", "rset")
_WRITE_PROVEN_EFFECTS = ("woclr", "wzc", "wclr", "woset", "wzs", "wset")
_WRITE_CLEARS = ("woclr", "wzc", "wclr")


def _new_group_result(spec: GroupSpec, count: int) -> GroupResult:
    def pending() -> np.ndarray:
        return np.full(count, PENDING, dtype=np.uint8)

    return GroupResult(
        [Check(pending()) for _ in spec.fields],
        [Check(pending()) for _ in spec.fields],
        pending(),
    )


def _compare_access(
    group: GroupSpec, result: GroupResult, observed: np.ndarray, reference: np.ndarray, phase: str
) -> None:
    for field, check in zip(group.fields, result.access, strict=True):
        if field.access & READ:
            _compare(check, _slice(observed, field), _slice(reference, field), phase)


def _write_probe_blocker(group: GroupSpec, config: RunConfig) -> str | None:
    """Why write probes must not run on this register, or ``None`` if they may."""
    writes_allowed = not config.no_side_effects and (not config.hardware or config.allow_writes)
    blockers = [
        "user-defined write side effect" if f.on_write == "wuser" else "singlepulse hardware timing"
        for f in group.fields
        if f.access & WRITE and (f.on_write == "wuser" or f.singlepulse)
    ]
    if config.hardware and any(f.access & WRITE and not f.access & READ for f in group.fields):
        blockers.append("unobservable write-only sibling cannot be safely preserved")
    if writes_allowed and not blockers:
        return None
    if config.no_side_effects:
        return "no_side_effects forbids write probes"
    if blockers:
        return "; ".join(blockers)
    return "hardware write probes require allow_writes"


def _write_patterns(group: GroupSpec, initial: np.ndarray) -> tuple[np.ndarray, ...]:
    """Payloads that flip every declared bit, hold reserved bits, and mix both."""
    full_mask = (1 << (group.width * 8)) - 1
    declared = sum(f.mask for f in group.fields)
    reserved = initial & (full_mask ^ declared)
    return (
        initial ^ declared,
        reserved,
        reserved | declared,
        reserved | (declared & (full_mask // 3)),
    )


class _Run:
    """One signoff run: classify register groups, observe resets, probe access policy.

    Order matters on real hardware: non-destructive registers are read before any
    write, and registers with read side effects are processed last.
    """

    def __init__(self, adapter: SignoffAdapter, config: RunConfig) -> None:
        self.adapter = adapter
        self.config = config
        self.results = [
            _new_group_result(spec, len(indices))
            for spec, indices in zip(adapter.groups, adapter.indices, strict=True)
        ]
        self.baselines: dict[int, np.ndarray] = {}

    # -- classification ---------------------------------------------------------

    def classify(self) -> tuple[list[int], list[int]]:
        """Split groups into (safe, destructive); gated or unobservable ones are recorded as skipped/unchecked."""
        safe: list[int] = []
        destructive: list[int] = []
        for group_id, (group, result) in enumerate(zip(self.adapter.groups, self.results, strict=True)):
            verdict = self._classify_group(group, result)
            if verdict == "safe":
                safe.append(group_id)
            elif verdict == "destructive":
                destructive.append(group_id)
        # Read-only registers first: no write may precede any reset observation.
        safe.sort(key=lambda i: any(f.access & WRITE for f in self.adapter.groups[i].fields))
        return safe, destructive

    def _classify_group(self, group: GroupSpec, result: GroupResult) -> str | None:
        reason = _gated(group, self.config)
        if reason:
            _fill(result, SKIPPED, reason)
            return None
        if not group.fields:
            _fill(result, UNCHECKED, "register has no fields")
            return None
        effects = {f.on_read for f in group.fields if f.access & READ and f.on_read}
        if "ruser" in effects:
            _fill(result, UNCHECKED, "user-defined read side effect has no derived oracle")
            return None
        if not effects:
            return "safe"
        reason = self._destructive_read_blocker(effects)
        if reason:
            _fill(result, SKIPPED, reason)
            return None
        return "destructive"

    def _destructive_read_blocker(self, effects: set[str]) -> str:
        if self.config.no_side_effects:
            return "no_side_effects forbids destructive register reads"
        if not self.config.destructive_reads:
            return "destructive reads require explicit opt-in"
        try:
            check_read_allowed(_ReadProbe(next(iter(effects))))
        except SideEffectError:
            return "active no_side_effects context forbids destructive register reads"
        return ""

    # -- phase 1: reset values --------------------------------------------------

    def initial_read(self, group_id: int) -> None:
        group, result, indices = (
            self.adapter.groups[group_id],
            self.results[group_id],
            self.adapter.indices[group_id],
        )
        if not any(f.access & READ for f in group.fields):
            _fill(result, UNCHECKED, "write-only register cannot be observed through a master")
            return
        try:
            observed = self.adapter.read_many(indices)
        except Exception as error:
            _transport_failure(result, error, "initial read_many")
            return
        self.baselines[group_id] = observed
        for field, reset, access in zip(group.fields, result.reset, result.access, strict=True):
            access.statuses.fill(UNCHECKED)
            access.reason = "access-policy write probes were not enabled"
            if not field.access & READ:
                reset.statuses.fill(UNCHECKED)
                reset.reason = "field is not software-readable"
            elif field.reset is None:
                reset.statuses.fill(UNCHECKED)
                reset.reason = "field has no constant RDL reset; reset value is unchecked"
            else:
                reset.statuses.fill(PASSED)
                _compare(reset, _slice(observed, field), field.reset, "reset")

    # -- phase 2: access policy -------------------------------------------------

    def access_checks(self, group_id: int) -> None:
        if group_id not in self.baselines:
            return
        group, result, indices = (
            self.adapter.groups[group_id],
            self.results[group_id],
            self.adapter.indices[group_id],
        )
        initial = self.baselines.pop(group_id)
        expected = _after_read(group, initial)
        has_read_effects = any(f.on_read for f in group.fields if f.access & READ)
        # Per-field, per-register "the precondition was actually exercised" masks.
        read_proven = {
            i: np.zeros(len(indices), dtype=bool)
            for i, field in enumerate(group.fields)
            if field.on_read in _READ_PROVEN_EFFECTS and field.access & READ
        }
        write_proven = {
            i: np.zeros(len(indices), dtype=bool)
            for i, field in enumerate(group.fields)
            if field.on_write in _WRITE_PROVEN_EFFECTS and field.access & READ and field.access & WRITE
        }

        if has_read_effects:
            self._prove_reads(group, read_proven, initial)
            try:
                observed = self.adapter.read_many(indices)
            except Exception as error:
                _transport_failure(result, error, "destructive read_many")
                return
            _compare_access(group, result, observed, expected, "read side effect")
            self._prove_reads(group, read_proven, expected)
            expected = _after_read(group, expected)

        blocker = _write_probe_blocker(group, self.config)
        if blocker:
            for check in result.access:
                check.reason = blocker
            return

        for field, check in zip(group.fields, result.access, strict=True):
            if field.access & READ:
                check.statuses[check.statuses != FAILED] = PASSED
            else:
                check.reason = "write-only field behavior cannot be observed through a master"

        for phase, payload in enumerate(_write_patterns(group, initial)):
            for i, proven in write_proven.items():
                field = group.fields[i]
                target = (1 << field.width) - 1 if field.on_write in _WRITE_CLEARS else 0
                proven |= _slice(expected, field) == target
            reference = _expected_write(group, expected, payload, phase)
            try:
                self.adapter.write_many(indices, payload)
                observed = self.adapter.read_many(indices)
            except Exception as error:
                _transport_failure(result, error, "access-policy batch")
                return
            _compare_access(group, result, observed, reference, f"write pattern {phase}")
            self._prove_reads(group, read_proven, reference)
            expected = _after_read(group, reference)
            if has_read_effects:
                try:
                    observed = self.adapter.read_many(indices)
                except Exception as error:
                    _transport_failure(result, error, "read-side-effect verification")
                    return
                _compare_access(
                    group, result, observed, expected, f"read side effect after write pattern {phase}"
                )
                expected = _after_read(group, expected)

        self._demote_unproven(
            result,
            (
                (read_proven, "read-side-effect precondition not sensitized for every field bit"),
                (write_proven, "write-side-effect precondition not sensitized for every field bit"),
            ),
        )

    @staticmethod
    def _prove_reads(group: GroupSpec, read_proven: dict[int, np.ndarray], before: np.ndarray) -> None:
        """Mark registers whose rclr/rset field held a value the read could actually change."""
        for i, proven in read_proven.items():
            field = group.fields[i]
            target = (1 << field.width) - 1 if field.on_read == "rclr" else 0
            proven |= _slice(before, field) == target

    @staticmethod
    def _demote_unproven(
        result: GroupResult, proven_sets: tuple[tuple[dict[int, np.ndarray], str], ...]
    ) -> None:
        """A pass that never sensitized its side effect is 'unchecked', not 'passed'."""
        for proven_set, reason in proven_sets:
            for i, proven in proven_set.items():
                check = result.access[i]
                unproven = ~proven & (check.statuses != FAILED)
                check.statuses[unproven] = UNCHECKED
                if np.any(unproven):
                    check.reason = reason

    def finalize(self) -> None:
        for group, result in zip(self.adapter.groups, self.results, strict=True):
            if group.fields:
                result.register_statuses = np.maximum.reduce(
                    [result.field_statuses(i) for i in range(len(group.fields))]
                )


def _resolve_adapter(
    database: RegisterDatabase | SignoffAdapter, master: Master | None, config: RunConfig
) -> SignoffAdapter:
    if isinstance(database, SignoffAdapter):
        if master is not None:
            raise ValueError("Pass a master either to the adapter or run(), not both")
        return database
    if master is None:
        raise ValueError("A master is required; use PolicySimulator(database) for simulation")
    existing = getattr(master, "layout", None)
    if (
        isinstance(existing, SignoffAdapter)
        and existing.database is database
        and existing.master is master
        and existing.batch_size == config.batch_size
    ):
        return existing
    return SignoffAdapter(database, master, batch_size=config.batch_size)


def run(
    database: RegisterDatabase | SignoffAdapter,
    master: Master | None = None,
    *,
    config: RunConfig | None = None,
) -> SignoffResult:
    """Run derived checks. No reset command, hardware event, or implicit retry.

    The caller must reset/quiesce hardware beforehand. Every field receives one
    final result containing separate reset/access evidence. Write-only and
    unsensitized policies are honestly unchecked, never assumed to pass.
    """
    config = config or RunConfig()
    adapter = _resolve_adapter(database, master, config)
    runner = _Run(adapter, config)
    safe, destructive = runner.classify()
    for group_id in safe:
        runner.initial_read(group_id)
    for group_id in safe:
        runner.access_checks(group_id)
    for group_id in destructive:
        runner.initial_read(group_id)
        runner.access_checks(group_id)
    runner.finalize()
    serialized_config: dict[str, object] = {
        field.name: getattr(config, field.name) for field in fields(config)
    }
    serialized_config["power_domains"] = sorted(config.power_domains)
    serialized_config["security_domains"] = sorted(config.security_domains)
    return SignoffResult(adapter, runner.results, serialized_config)
