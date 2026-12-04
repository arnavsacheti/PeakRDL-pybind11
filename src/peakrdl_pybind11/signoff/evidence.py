"""Compact results with closing coverage and streaming JSON/JUnit evidence."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import numpy as np

from .. import __version__
from .adapter import SignoffAdapter, database_totals

PENDING, PASSED, SKIPPED, UNCHECKED, FAILED = range(5)
STATUS_NAMES = ("pending", "passed", "skipped", "unchecked", "failed")


class AccountingError(RuntimeError):
    """Evidence omitted or misclassified the DB's register/field/memory population."""


@dataclass
class Check:
    statuses: np.ndarray
    reason: str = ""
    failures: dict[int, dict[str, object]] = field(default_factory=dict)
    reasons: dict[int, str] = field(default_factory=dict)

    def record(self, offset: int) -> dict[str, object]:
        status = int(self.statuses[offset])
        result: dict[str, object] = {"status": STATUS_NAMES[status]}
        if status != PASSED:
            result["reason"] = self.reasons.get(offset, self.reason)
        if offset in self.failures:
            result.update(self.failures[offset])
        return result


@dataclass
class GroupResult:
    reset: list[Check]
    access: list[Check]
    register_statuses: np.ndarray

    def field_statuses(self, index: int) -> np.ndarray:
        return np.maximum(self.reset[index].statuses, self.access[index].statuses)


@dataclass(frozen=True)
class Coverage:
    total: int
    passed: int
    failed: int
    skipped: int
    unchecked: int

    @property
    def closed(self) -> bool:
        return self.passed + self.failed + self.skipped + self.unchecked == self.total


def _coverage(counts: np.ndarray, total: int) -> Coverage:
    return Coverage(
        total, int(counts[PASSED]), int(counts[FAILED]), int(counts[SKIPPED]), int(counts[UNCHECKED])
    )


def _source_git_revision(sources: dict[str, str]) -> str | None:
    # Git discovery belongs to evidence collection, not every DB export.
    # Exported source hashes remain authoritative if the checkout later moves.
    parents = {str(Path(filename).parent) for filename in sources}
    for parent in sorted(parents):
        try:
            result = subprocess.run(
                ["git", "-C", parent, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
            )
        except FileNotFoundError:
            return None
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def _require_explained(
    statuses: np.ndarray,
    expected_count: int,
    reason: str,
    reasons: dict[int, str],
    *,
    missing: str,
    invalid: str,
    unexplained: str,
) -> None:
    """Statuses must cover ``expected_count`` items, be final, and explain every non-pass."""
    if len(statuses) != expected_count or np.any(statuses == PENDING):
        raise AccountingError(missing)
    if np.any(statuses > FAILED):
        raise AccountingError(invalid)
    needs_reason = np.isin(statuses, (SKIPPED, UNCHECKED, FAILED))
    if np.any(needs_reason) and not reason:
        if any(int(j) not in reasons for j in np.flatnonzero(needs_reason)):
            raise AccountingError(unexplained)


class SignoffResult:
    def __init__(self, adapter: SignoffAdapter, groups: list[GroupResult], config: dict[str, object]) -> None:
        self.adapter, self.groups, self.config = adapter, groups, config
        self.created = datetime.now(timezone.utc).isoformat()
        database = adapter.database
        self.memories = Check(
            np.full(database.memory_count, UNCHECKED, dtype=np.uint8),
            "Memory contents not exercised: no RDL reset value or derived memory-pattern oracle",
        )
        digest = hashlib.sha256()
        for table in (database.types, database.edges, database.dims):
            digest.update(table)
        digest.update(json.dumps(database.metadata, sort_keys=True, separators=(",", ":")).encode())
        sources = database.metadata.get("sources", {})
        recorded_revision = database.metadata.get("git_revision")
        revision = recorded_revision or _source_git_revision(sources)
        self.revision = {
            "sources": sources,
            "git_revision": revision,
            "git_revision_basis": "database" if recorded_revision else "run" if revision else "unavailable",
            "tool_version": __version__,
            "database_sha256": digest.hexdigest(),
        }
        self.assert_accounting()

    def assert_accounting(self) -> dict[str, Coverage]:
        """Fail unless every register, field and memory window has exactly one explained status."""
        expected_registers, expected_fields = database_totals(self.adapter.database)
        register_counts, field_counts = np.zeros(5, dtype=np.int64), np.zeros(5, dtype=np.int64)
        if len(self.groups) != len(self.adapter.groups):
            raise AccountingError("Result group count differs from the database")
        for spec, indices, result in zip(self.adapter.groups, self.adapter.indices, self.groups, strict=True):
            if len(result.register_statuses) != len(indices):
                raise AccountingError("Register result count differs from the database")
            if len(result.reset) != len(spec.fields) or len(result.access) != len(spec.fields):
                raise AccountingError("Field result count differs from the database")
            if np.any(result.register_statuses == PENDING):
                raise AccountingError("Pending register results remain")
            if np.any(result.register_statuses > FAILED):
                raise AccountingError("Invalid register result status")
            register_counts += np.bincount(result.register_statuses, minlength=5)
            for i in range(len(spec.fields)):
                for check in (result.reset[i], result.access[i]):
                    _require_explained(
                        check.statuses,
                        len(indices),
                        check.reason,
                        check.reasons,
                        missing="Missing or pending field checks remain",
                        invalid="Invalid field result status",
                        unexplained="A non-passed field check has no reason",
                    )
                field_counts += np.bincount(result.field_statuses(i), minlength=5)
        expected_memories = self.adapter.database.memory_count
        _require_explained(
            self.memories.statuses,
            expected_memories,
            self.memories.reason,
            self.memories.reasons,
            missing="Missing or pending memory results remain",
            invalid="Invalid memory result status",
            unexplained="A non-passed memory result has no reason",
        )
        coverage = {
            "registers": _coverage(register_counts, expected_registers),
            "fields": _coverage(field_counts, expected_fields),
            "memories": _coverage(np.bincount(self.memories.statuses, minlength=5), expected_memories),
        }
        if not all(c.closed for c in coverage.values()):
            raise AccountingError("passed + failed + skipped + unchecked does not equal database totals")
        return coverage

    @property
    def coverage(self) -> dict[str, Coverage]:
        return self.assert_accounting()

    @property
    def successful(self) -> bool:
        return not any(c.failed for c in self.coverage.values())

    def records(self) -> Iterator[dict[str, object]]:
        """One record per register, field and memory window, never per memory word."""
        count = 0
        for index, (path, address) in enumerate(self.adapter.iter_paths()):
            if index >= len(self.adapter.addresses) or address != int(self.adapter.addresses[index]):
                raise AccountingError("Evidence paths do not match the database address layout")
            group_id = int(self.adapter.group_ids[index])
            spec, result = self.adapter.groups[group_id], self.groups[group_id]
            offset = int(self.adapter.group_offsets[index])
            fields: list[dict[str, object]] = []
            for f, field_spec in enumerate(spec.fields):
                reset, access = result.reset[f].record(offset), result.access[f].record(offset)
                status = STATUS_NAMES[
                    max(int(result.reset[f].statuses[offset]), int(result.access[f].statuses[offset]))
                ]
                reasons = [str(c["reason"]) for c in (reset, access) if "reason" in c]
                fields.append(
                    {
                        "kind": "field",
                        "path": f"{path}.{field_spec.name}",
                        "address": address,
                        "lsb": field_spec.lsb,
                        "width": field_spec.width,
                        "status": status,
                        "reason": "; ".join(dict.fromkeys(reasons)),
                        "checks": {"reset": reset, "access": access},
                    }
                )
            reasons = [str(f["reason"]) for f in fields if f["status"] != "passed"]
            yield {
                "kind": "register",
                "path": path,
                "address": address,
                "status": STATUS_NAMES[int(result.register_statuses[offset])],
                "reason": "; ".join(dict.fromkeys(reasons)) if fields else "register has no fields",
            }
            yield from fields
            count += 1
        if count != len(self.adapter.addresses):
            raise AccountingError("Evidence path enumeration omitted registers")
        count = 0
        for index, (path, address, type_id) in enumerate(self.adapter.iter_memory_paths()):
            if index >= len(self.memories.statuses):
                raise AccountingError("Evidence contains more memory windows than database totals")
            row = self.adapter.database.types[type_id]
            meta = self.adapter.database.type_metadata[type_id]
            yield {
                "kind": "memory",
                "path": path,
                "address": address,
                "size_bytes": int(row["size"]),
                "width": int(row["width"]),
                "entries": meta.get("entries"),
                "access": meta.get("sw", "unknown"),
                **self.memories.record(index),
            }
            count += 1
        if count != len(self.memories.statuses):
            raise AccountingError("Evidence path enumeration omitted memory windows")

    def write_reports(self, directory: str | Path) -> tuple[Path, Path]:
        """Write both reports in one streaming pass, with bounded record memory."""
        coverage = {name: asdict(value) for name, value in self.coverage.items()}
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        json_path, xml_path = directory / "signoff.json", directory / "signoff.xml"
        total = sum(c["total"] for c in coverage.values())
        failed = sum(c["failed"] for c in coverage.values())
        skipped = sum(c["skipped"] + c["unchecked"] for c in coverage.values())
        header = {
            "schema_version": 1,
            "created": self.created,
            "revision": self.revision,
            "config": self.config,
            "coverage": coverage,
            "accounting_closed": True,
            "successful": failed == 0,
        }
        with json_path.open("w", encoding="utf-8") as js, xml_path.open("w", encoding="utf-8") as xml:
            js.write(json.dumps(header, separators=(",", ":"))[:-1] + ',"results":[')
            xml.write('<?xml version="1.0" encoding="utf-8"?>\n')
            xml.write(
                f'<testsuite name="SystemRDL signoff" tests="{total}" failures="{failed}" skipped="{skipped}">'
            )
            xml.write("<properties>")
            for name, value in self.revision.items():
                xml.write(f"<property name={quoteattr(name)} value={quoteattr(json.dumps(value))}/>")
            xml.write("</properties>")
            seen = 0
            for record in self.records():
                if seen:
                    js.write(",")
                js.write(json.dumps(record, separators=(",", ":")))
                xml.write(
                    f"<testcase classname={quoteattr(str(record['kind']))} "
                    f"name={quoteattr(str(record['path']))}>"
                    f'<properties><property name="absolute_address" value="{record["address"]:#x}"/>'
                    f'<property name="status" value={quoteattr(str(record["status"]))}/></properties>'
                )
                status, reason = record["status"], str(record["reason"])
                if status == "failed":
                    xml.write(f"<failure message={quoteattr(reason)}>{escape(json.dumps(record))}</failure>")
                elif status in ("skipped", "unchecked"):
                    xml.write(f"<skipped type={quoteattr(str(status))} message={quoteattr(reason)}/>")
                xml.write("</testcase>")
                seen += 1
            if seen != total:
                raise AccountingError("Serialized evidence count differs from database totals")
            js.write("]}\n")
            xml.write("</testsuite>\n")
        return json_path, xml_path
