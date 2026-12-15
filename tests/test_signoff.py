"""Derived signoff evidence and policy checks, without a compiler toolchain."""

from __future__ import annotations

import hashlib
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest
from systemrdl import RDLCompiler

from peakrdl_pybind11.datadriven import build_database, create, load_database
from peakrdl_pybind11.masters.base import AccessOp, MasterBase
from peakrdl_pybind11.runtime.side_effects import no_side_effects
from peakrdl_pybind11.signoff import (
    AccountingError,
    PolicySimulator,
    RunConfig,
    SignoffAdapter,
    register_udps,
    run,
)
from peakrdl_pybind11.signoff import evidence as evidence_module
from peakrdl_pybind11.signoff.__main__ import main
from peakrdl_pybind11.signoff.adapter import GroupSpec


REG = "reg r_t { field { sw=rw; hw=r; reset=0x5a; } lo[7:0]; field { sw=r; hw=w; reset=7; } hi[15:8]; };"


def compile_db(tmp_path: Path, text: str):
    source = tmp_path / "chip.rdl"
    source.write_text(text)
    compiler = RDLCompiler()
    register_udps(compiler)
    compiler.compile_file(str(source))
    return build_database(compiler.elaborate())


def fields(result):
    return {r["path"]: r for r in result.records() if r["kind"] == "field"}


@pytest.mark.parametrize(
    "instances,n",
    [
        ("r_t a; r_t b; r_t c;", 3),
        ("r_t regs[3][5];", 15),
        ("regfile block_t { r_t a; r_t b; }; block_t x; block_t y[4];", 10),
    ],
    ids=["flat", "arrayed", "replicated"],
)
def test_accounting_and_reports_cover_every_instance(tmp_path, instances, n):
    db = compile_db(tmp_path, REG + "addrmap top {" + instances + "};")
    result = run(db, PolicySimulator(db))
    assert result.successful
    assert result.coverage["registers"].total == n
    assert result.coverage["registers"].passed == n
    assert result.coverage["fields"].passed == 2 * n
    assert all(c.closed for c in result.coverage.values())
    json_path, xml_path = result.write_reports(tmp_path / "evidence")
    evidence = json.loads(json_path.read_text())
    records = evidence["results"]
    assert len({r["path"] for r in records}) == 3 * n
    assert evidence["accounting_closed"] is True
    junit = ET.parse(xml_path).getroot()
    assert int(junit.attrib["tests"]) == len(junit.findall("testcase")) == 3 * n
    assert junit.attrib["failures"] == "0"
    source = tmp_path / "chip.rdl"
    assert evidence["revision"]["sources"][str(source)] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert evidence["revision"]["tool_version"]
    assert len(evidence["revision"]["database_sha256"]) == 64
    if n == 15:
        assert fields(result)["top.regs[2][4].lo"]["address"] == 14 * 4


def test_wrong_reset_reports_exact_path_and_values(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t regs[4] @ 0x40; };")
    result = run(db, PolicySimulator(db, state={0x48: 0x712}))
    record = fields(result)["top.regs[2].lo"]
    assert record["status"] == "failed"
    assert record["address"] == 0x48
    assert record["checks"]["reset"]["expected"] == 0x5A
    assert record["checks"]["reset"]["observed"] == 0x12
    assert result.coverage["registers"].failed == result.coverage["fields"].failed == 1
    assert not result.successful


class IgnoredField(PolicySimulator):
    def _after_write(self, group, current, payload, already_written):
        updated = super()._after_write(group, current, payload, already_written)
        return (updated & 0xFFFFFF00) | (current & 0xFF)


def test_field_ignoring_writes_is_not_a_false_pass(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t ctrl @ 0x20; };")
    result = run(db, IgnoredField(db))
    assert fields(result)["top.ctrl.lo"]["status"] == "failed"
    assert fields(result)["top.ctrl.hi"]["status"] == "passed"
    assert "write pattern" in fields(result)["top.ctrl.lo"]["reason"]
    json_path, xml_path = result.write_reports(tmp_path / "evidence")
    assert not json.loads(json_path.read_text())["successful"]
    assert {e.attrib["name"] for e in ET.parse(xml_path).findall("testcase") if e.find("failure") is not None} == {
        "top.ctrl", "top.ctrl.lo"
    }


class BrokenClear(PolicySimulator):
    def _after_read(self, group, current):
        return current.copy()


def test_broken_read_clear_detected_in_last_opt_in_stage(tmp_path):
    db = compile_db(
        tmp_path,
        REG + "addrmap top { r_t ctrl; reg { field { sw=r; hw=w; onread=rclr; reset=0xff; } alarm[7:0]; } status; };",
    )
    default_master = PolicySimulator(db)
    default = run(db, default_master)
    assert fields(default)["top.status.alarm"]["status"] == "skipped"
    assert "opt-in" in fields(default)["top.status.alarm"]["reason"]
    config = RunConfig(destructive_reads=True)
    assert run(db, PolicySimulator(db), config=config).coverage["fields"].passed == 3
    failed = run(db, BrokenClear(db), config=config)
    assert fields(failed)["top.status.alarm"]["status"] == "failed"
    assert fields(failed)["top.status.alarm"]["checks"]["access"]["expected"] == 0
    assert "read side effect" in fields(failed)["top.status.alarm"]["reason"]


@pytest.mark.parametrize(
    "effect,reset",
    [
        ("woclr", 255), ("wzc", 255), ("wclr", 255),
        ("woset", 0), ("wzs", 0), ("wset", 0),
        ("wot", 0x5A), ("wzt", 0xA5),
    ],
)
def test_standard_special_write_policies(tmp_path, effect, reset):
    db = compile_db(
        tmp_path,
        f"addrmap top {{ reg {{ field {{ sw=rw; hw=r; reset={reset}; onwrite={effect}; }} value[7:0]; }} ctrl[3]; }};",
    )
    result = run(db, PolicySimulator(db))
    assert result.coverage["fields"].passed == 3
    assert result.coverage["registers"].passed == 3


@pytest.mark.parametrize("effect,expected", [("wclr", 0), ("wset", 255)])
def test_simulator_any_write_effects_follow_systemrdl_not_legacy_aliases(tmp_path, effect, expected):
    db = compile_db(
        tmp_path,
        f"addrmap top {{ reg {{ field {{ sw=rw; hw=r; reset=0x5a; onwrite={effect}; }} value[7:0]; }} ctrl; }};",
    )
    master = PolicySimulator(db)
    master.write(0, 0, 4)
    assert master.read(0, 4) == expected


@pytest.mark.parametrize("effect,reset,expected", [("woclr", 0, "unchecked"), ("rclr", 0, "unchecked"), ("rset", 255, "unchecked")])
def test_unsensitized_read_or_write_policy_stays_unchecked(tmp_path, effect, reset, expected):
    on = "onread" if effect.startswith("r") else "onwrite"
    sw = "r" if effect.startswith("r") else "rw"
    db = compile_db(
        tmp_path,
        f"addrmap top {{ reg {{ field {{ sw={sw}; hw=rw; reset={reset}; {on}={effect}; }} value[7:0]; }} ctrl; }};",
    )
    result = run(db, PolicySimulator(db), config=RunConfig(destructive_reads=True))
    record = fields(result)["top.ctrl.value"]
    assert record["status"] == expected
    assert "precondition" in record["reason"]


def test_writable_read_clear_can_be_sensitized_after_zero_reset(tmp_path):
    db = compile_db(tmp_path, "addrmap top { reg { field { sw=rw; hw=rw; reset=0; onread=rclr; } value[7:0]; } ctrl; };")
    result = run(db, PolicySimulator(db), config=RunConfig(destructive_reads=True))
    assert fields(result)["top.ctrl.value"]["status"] == "passed"
    broken = run(db, BrokenClear(db), config=RunConfig(destructive_reads=True))
    assert fields(broken)["top.ctrl.value"]["status"] == "failed"


def test_missing_reset_and_write_only_are_explicitly_unchecked(tmp_path):
    db = compile_db(
        tmp_path,
        "addrmap top { reg { field { sw=rw; hw=r; } value[7:0]; } missing; "
        "reg { field { sw=w; hw=r; reset=3; } command[7:0]; } wo; };",
    )
    result = run(db, PolicySimulator(db))
    records = fields(result)
    assert records["top.missing.value"]["checks"]["access"]["status"] == "passed"
    assert records["top.missing.value"]["status"] == "unchecked"
    assert "no constant RDL reset" in records["top.missing.value"]["reason"]
    assert records["top.wo.command"]["status"] == "unchecked"
    assert "write-only" in records["top.wo.command"]["reason"]
    assert result.coverage["fields"].unchecked == 2
    assert result.successful


def test_domains_and_skip_reasons_survive_npz_and_dedup(tmp_path):
    db = compile_db(
        tmp_path,
        REG + "regfile block_t { r_t ctrl; }; addrmap top { "
        "block_t always; block_t gated[2]; gated->power_domain=\"gpu\"; "
        "block_t secret; secret->security_domain=\"secure\"; "
        "r_t dma; dma->signoff_skip=\"starts DMA & changes <state>\"; };",
    )
    assert db.register_count == 5
    saved = db.save(tmp_path / "export")
    db = load_database(saved)
    result = run(db, PolicySimulator(db))
    assert result.coverage["registers"].passed == 1
    assert result.coverage["registers"].skipped == 4
    records = fields(result)
    assert "gpu" in records["top.gated[1].ctrl.lo"]["reason"]
    assert "secure" in records["top.secret.ctrl.hi"]["reason"]
    assert "starts DMA" in records["top.dma.lo"]["reason"]
    enabled = run(db, PolicySimulator(db), config=RunConfig(power_domains=frozenset({"gpu"}), security_domains=frozenset({"secure"})))
    assert enabled.coverage["registers"].passed == 4
    assert enabled.coverage["registers"].skipped == 1
    _, xml = result.write_reports(tmp_path / "evidence")
    ET.parse(xml)


def test_nested_and_field_domains_are_cumulative_and_gate_bus_access(tmp_path):
    db = compile_db(
        tmp_path,
        "regfile inner_t { power_domain=\"inner\"; reg { field { sw=rw; hw=r; reset=1; "
        "security_domain=\"key\"; } secret; field { sw=rw; hw=r; reset=0; } ordinary; } ctrl; }; "
        "addrmap top { power_domain=\"outer\"; inner_t block[2]; };",
    )
    master = PolicySimulator(db)
    result = run(db, master, config=RunConfig(power_domains=frozenset({"outer"})))
    assert master.read_batches == master.write_batches == 0
    assert result.coverage["fields"].skipped == 4
    assert "inner" in fields(result)["top.block[0].ctrl.ordinary"]["reason"]
    assert "key" in fields(result)["top.block[0].ctrl.ordinary"]["reason"]
    allowed = run(db, PolicySimulator(db), config=RunConfig(power_domains=frozenset({"outer", "inner"}), security_domains=frozenset({"key"})))
    assert allowed.coverage["fields"].passed == 4


class LoggingSimulator(PolicySimulator):
    def __init__(self, db):
        super().__init__(db)
        self.events = []

    def read_many_numpy(self, addresses, widths):
        self.events.append(("read", tuple(int(a) for a in addresses)))
        return super().read_many_numpy(addresses, widths)

    def write_many_numpy(self, addresses, values, widths):
        self.events.append(("write", tuple(int(a) for a in addresses)))
        return super().write_many_numpy(addresses, values, widths)


def test_hardware_permissions_no_side_effects_and_ordering(tmp_path):
    db = compile_db(
        tmp_path,
        REG + "addrmap top { r_t ctrl @ 0x10; reg { field { sw=r; hw=w; reset=255; onread=rclr; } alarm[7:0]; } status @ 0x20; };",
    )
    master = LoggingSimulator(db)
    result = run(db, master, config=RunConfig(hardware=True))
    assert master.write_batches == 0
    assert all(0x20 not in addresses for _, addresses in master.events)
    assert fields(result)["top.ctrl.lo"]["checks"]["reset"]["status"] == "passed"
    assert fields(result)["top.ctrl.lo"]["checks"]["access"]["status"] == "unchecked"
    master = LoggingSimulator(db)
    result = run(db, master, config=RunConfig(hardware=True, allow_writes=True, destructive_reads=True))
    assert result.successful
    last_safe_write = max(i for i, (op, addresses) in enumerate(master.events) if op == "write" and 0x10 in addresses)
    first_destructive = min(i for i, (_, addresses) in enumerate(master.events) if 0x20 in addresses)
    assert last_safe_write < first_destructive
    master = LoggingSimulator(db)
    safe = run(db, master, config=RunConfig(allow_writes=True, destructive_reads=True, no_side_effects=True))
    assert master.write_batches == 0
    assert fields(safe)["top.status.alarm"]["status"] == "skipped"
    with no_side_effects():
        guarded = run(db, PolicySimulator(db), config=RunConfig(destructive_reads=True))
    assert fields(guarded)["top.status.alarm"]["status"] == "skipped"
    assert "active no_side_effects" in fields(guarded)["top.status.alarm"]["reason"]


def test_user_effect_and_singlepulse_not_silently_assumed_correct(tmp_path):
    db = compile_db(
        tmp_path,
        "addrmap top { external reg { field { sw=rw; hw=rw; reset=0; onread=ruser; } f; } user_read; "
        "external reg { field { sw=rw; hw=rw; reset=0; onwrite=wuser; } f; } user_write; "
        "reg { field { sw=rw; hw=r; reset=0; singlepulse; } f; } pulse; };",
    )
    master = PolicySimulator(db)
    result = run(db, master)
    assert result.coverage["fields"].unchecked == 3
    assert master.write_batches == 0


def test_write_once_policy_does_not_expect_second_write_to_take_effect(tmp_path):
    db = compile_db(tmp_path, "addrmap top { reg { field { sw=rw1; hw=r; reset=0x5a; } value[7:0]; } ctrl; };")
    result = run(db, PolicySimulator(db))
    assert fields(result)["top.ctrl.value"]["status"] == "passed"


class IgnoredWrites(PolicySimulator):
    def _after_write(self, group, current, payload, already_written):
        return current.copy()


@pytest.mark.parametrize(
    "effect,reset,status,ignored_status",
    [("woclr", 255, "unchecked", "unchecked"), ("wot", 255, "unchecked", "unchecked"),
     ("woset", 0, "passed", "failed"), (None, 0x5A, "passed", "failed")],
)
def test_write_once_probe_proves_only_bits_its_effective_write_changes(tmp_path, effect, reset, status, ignored_status):
    # Only the first write takes effect. From reset=255 it writes zeros, which
    # neither clears nor toggles a bit, so ignoring every write is indistinguishable.
    onwrite = f" onwrite={effect};" if effect else ""
    db = compile_db(tmp_path, f"addrmap top {{ reg {{ field {{ sw=rw1; hw=r; reset={reset};{onwrite} }} value[7:0]; }} ctrl; }};")
    record = fields(run(db, PolicySimulator(db)))["top.ctrl.value"]
    assert record["status"] == status
    assert fields(run(db, IgnoredWrites(db)))["top.ctrl.value"]["status"] == ignored_status
    if status == "unchecked":
        assert "precondition" in record["reason"]


class RawTransport(MasterBase):
    """Only the shared raw master contract, like a native module callback."""

    def __init__(self, simulated):
        self.simulated = simulated
        self.read_round_trips = self.write_round_trips = 0

    def read(self, address, width):
        return self.simulated.read(address, width)

    def write(self, address, value, width):
        self.simulated.write(address, value, width)

    def read_many(self, ops):
        self.read_round_trips += 1
        return self.simulated.read_many(ops)

    def write_many(self, ops):
        self.write_round_trips += 1
        self.simulated.write_many(ops)


def test_raw_master_adapter_batches_and_data_soc_share_the_same_transport(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t regs[129]; };")
    transport = RawTransport(PolicySimulator(db))
    adapter = SignoffAdapter(db, transport, batch_size=32)
    result = run(adapter)
    assert result.coverage["fields"].passed == 258
    batches = math.ceil(129 / 32)
    assert transport.read_round_trips == 5 * batches
    assert transport.write_round_trips == 4 * batches
    soc = create(db, master=transport)
    assert soc.regs[7].lo.read(raw=True) == 0x55


def test_100k_register_run_uses_bounded_vector_batches(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t regs[100000]; };")
    master = PolicySimulator(db)
    result = run(db, master)
    assert result.coverage["registers"].passed == 100000
    assert result.coverage["fields"].passed == 200000
    assert master.read_batches == 10
    assert master.write_batches == 8


def test_duplicate_address_batches_preserve_sequential_read_and_write_effects(tmp_path):
    db = compile_db(tmp_path, "addrmap top { reg { field { sw=rw; hw=rw; reset=255; onread=rclr; } f[7:0]; } ctrl; };")
    master = PolicySimulator(db)
    assert master.read_many([AccessOp(0), AccessOp(0)]) == [255, 0]
    master.write_many([AccessOp(0, 12), AccessOp(0, 13)])
    assert master.read(0, 4) == 13


def test_transport_error_is_failed_evidence_not_a_missing_population(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t regs[3]; };")

    class BrokenTransport(RawTransport):
        def read_many(self, ops):
            raise OSError("link disconnected")

    result = run(db, BrokenTransport(PolicySimulator(db)))
    assert not result.successful
    assert result.coverage["registers"].failed == 3
    assert result.coverage["fields"].failed == 6
    assert all("link disconnected" in r["reason"] for r in result.records())


def test_coverage_refuses_missing_results_and_reasonless_unchecked(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t ctrl; };")
    result = run(db, PolicySimulator(db))
    result.groups[0].reset[0].statuses = np.empty(0, dtype=np.uint8)
    with pytest.raises(AccountingError):
        result.write_reports(tmp_path / "bad")
    result = run(db, PolicySimulator(db))
    result.groups[0].access[0].statuses.fill(3)
    result.groups[0].access[0].reason = ""
    result.groups[0].access[0].reasons.clear()
    with pytest.raises(AccountingError):
        result.assert_accounting()


def test_source_provenance_is_export_time_and_old_npz_remains_loadable(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t ctrl; };")
    original = db.metadata["sources"].copy()
    (tmp_path / "chip.rdl").write_text("// changed after export")
    loaded = load_database(db.save(tmp_path / "saved"))
    assert run(loaded, PolicySimulator(loaded)).revision["sources"] == original
    del loaded.metadata["sources"]
    old = load_database(loaded.save(tmp_path / "old"))
    assert run(old, PolicySimulator(old)).revision["sources"] == {}


def test_cli_rdl_and_db_inputs_and_hardware_safety(tmp_path, capsys):
    db = compile_db(tmp_path, REG + "addrmap top { r_t ctrl; };")
    assert main(["--rdl", str(tmp_path / "chip.rdl"), "-o", str(tmp_path / "rdl_reports")]) == 0
    assert main(["--db", str(db.save(tmp_path / "db")), "-o", str(tmp_path / "db_reports")]) == 0
    assert json.loads((tmp_path / "db_reports" / "signoff.json").read_text())["coverage"]["fields"]["passed"] == 2
    with pytest.raises(SystemExit, match="2"):
        main(["--db", str(tmp_path / "db"), "-o", str(tmp_path / "unsafe"), "--hardware"])
    with pytest.raises(SystemExit, match="2"):
        main(["--db", str(tmp_path / "db"), "-o", str(tmp_path / "unsafe"), "--master", "lab:connect"])


@pytest.mark.parametrize(
    "effect,expected",
    [("woclr", 2), ("wzc", 8), ("woset", 14), ("wzs", 11), ("wot", 6), ("wzt", 9)],
)
def test_simulator_special_write_truth_table(tmp_path, effect, expected):
    db = compile_db(
        tmp_path,
        f"addrmap top {{ reg {{ field {{ sw=rw; hw=r; reset=10; onwrite={effect}; }} f[3:0]; }} ctrl; }};",
    )
    master = PolicySimulator(db)
    master.write(0, 12, 4)
    assert master.read(0, 4) == expected


def test_read_set_policy_is_observed_not_assumed(tmp_path):
    db = compile_db(tmp_path, "addrmap top { reg { field { sw=r; hw=w; reset=0; onread=rset; } f[7:0]; } ctrl; };")
    assert fields(run(db, PolicySimulator(db), config=RunConfig(destructive_reads=True)))["top.ctrl.f"]["status"] == "passed"
    result = run(db, BrokenClear(db), config=RunConfig(destructive_reads=True))
    assert fields(result)["top.ctrl.f"]["checks"]["access"]["expected"] == 255
    assert fields(result)["top.ctrl.f"]["status"] == "failed"


def test_read_only_write_protection_failure_is_detected(tmp_path):
    db = compile_db(tmp_path, "addrmap top { reg { field { sw=r; hw=w; reset=10; } f[3:0]; } ctrl; };")

    class BrokenProtection(PolicySimulator):
        def _after_write(self, group, current, payload, already_written):
            return payload.copy()

    result = run(db, BrokenProtection(db))
    assert fields(result)["top.ctrl.f"]["status"] == "failed"
    assert fields(result)["top.ctrl.f"]["checks"]["reset"]["status"] == "passed"


def test_wide_registers_keep_arbitrary_precision_in_results_and_reports(tmp_path):
    reset = (1 << 100) | 3
    db = compile_db(
        tmp_path,
        f"addrmap top {{ reg {{ regwidth=128; accesswidth=64; field {{ sw=rw; hw=r; reset=128'h{reset:x}; }} value[127:0]; }} ctrl; }};",
    )
    result = run(db, PolicySimulator(db))
    assert result.coverage["fields"].passed == 1
    bad = run(db, PolicySimulator(db, state={0: reset ^ 1}))
    json_path, xml_path = bad.write_reports(tmp_path / "wide")
    record = next(r for r in json.loads(json_path.read_text())["results"] if r["kind"] == "field")
    assert record["checks"]["reset"]["expected"] == reset
    assert record["checks"]["reset"]["observed"] == reset ^ 1
    ET.parse(xml_path)


def test_register_children_of_memories_are_in_db_coverage(tmp_path):
    db = compile_db(
        tmp_path,
        REG + "addrmap top { external mem { mementries=16; memwidth=32; r_t regs[2]; } bank; r_t ordinary @ 0x100; };",
    )
    result = run(db, PolicySimulator(db))
    assert result.coverage["registers"].total == db.register_count == 3
    assert result.coverage["fields"].passed == 6
    assert fields(result)["top.bank.regs[1].lo"]["address"] == 4
    assert result.coverage["memories"].total == result.coverage["memories"].unchecked == 1


def test_property_include_files_are_hashed_in_export_manifest(tmp_path):
    included = tmp_path / "reset.rdl"
    included.write_text("reset=0x5a;")
    db = compile_db(
        tmp_path,
        'addrmap top { reg { field { sw=rw; hw=r;\n`include "reset.rdl"\n } f[7:0]; } ctrl; };',
    )
    assert db.metadata["sources"][str(included)] == hashlib.sha256(included.read_bytes()).hexdigest()


def test_cli_accepts_explicit_rdl_udp_declarations(tmp_path):
    source = tmp_path / "declared.rdl"
    source.write_text(
        'property power_domain { type=string; component=addrmap|regfile|reg|field|mem; };'
        + REG + 'addrmap top { power_domain="core"; r_t ctrl; };'
    )
    output = tmp_path / "declared_evidence"
    assert main(["--rdl", str(source), "--declared-udps", "--power-domain", "core", "-o", str(output)]) == 0
    assert json.loads((output / "signoff.json").read_text())["coverage"]["registers"]["passed"] == 1


def test_cli_user_master_reset_failure_exits_nonzero(tmp_path, monkeypatch):
    import sys
    import types

    db = compile_db(tmp_path, REG + "addrmap top { r_t ctrl; };")
    module = types.ModuleType("signoff_test_transport")
    module.connect = lambda: PolicySimulator(db, state={0: 0x755})
    monkeypatch.setitem(sys.modules, module.__name__, module)
    output = tmp_path / "failure_evidence"
    assert main([
        "--db", str(db.save(tmp_path / "db")), "--hardware",
        "--master", f"{module.__name__}:connect", "-o", str(output),
    ]) == 1
    evidence = json.loads((output / "signoff.json").read_text())
    assert not evidence["successful"]
    assert any(r["path"] == "top.ctrl.lo" and r["status"] == "failed" for r in evidence["results"])


def test_memories_are_explicit_unchecked_windows_in_reports(tmp_path: Path) -> None:
    db = compile_db(tmp_path, REG + """
        mem m_t {memwidth=32;mementries=1048576;sw=rw;};
        addrmap top {r_t ctrl;external m_t banks[2][3] @ 0x1000;};
    """)
    result = run(db, PolicySimulator(db))
    coverage = result.coverage["memories"]
    assert coverage.total == coverage.unchecked == db.memory_count == 6
    assert coverage.closed and result.successful
    records = [record for record in result.records() if record["kind"] == "memory"]
    assert len(records) == 6
    assert records[-1]["path"] == "top.banks[1][2]"
    assert all(record["status"] == "unchecked" and "not exercised" in record["reason"] for record in records)
    assert all(record["entries"] == 1048576 and record["width"] == 32 for record in records)
    js, xml = result.write_reports(tmp_path / "evidence")
    evidence = json.loads(js.read_text())
    assert evidence["coverage"]["memories"]["unchecked"] == 6
    assert len(evidence["results"]) == 9  # one register, two fields, six windows (not 6M words).
    report = ET.parse(xml).getroot()
    assert int(report.attrib["tests"]) == 9
    assert len(report.findall("testcase/skipped")) == 6
    result.memories.reason = ""
    with pytest.raises(AccountingError, match="memory.*reason"):
        result.assert_accounting()
    result = run(db, PolicySimulator(db))
    result.memories.statuses = np.empty(0, dtype=np.uint8)
    with pytest.raises(AccountingError, match="memory"):
        result.assert_accounting()


GOLDEN = Path(__file__).parent / "data" / "signoff_golden"
GOLDEN_RDL = REG + """
regfile block_t { r_t a; r_t b; };
mem m_t { memwidth=32; mementries=16; sw=rw; };
addrmap top {
    block_t blk[2][2] @ 0x0;
    r_t regs[4] @ 0x40;
    r_t dma @ 0x60; dma->signoff_skip = "starts DMA & changes <state> \\"now\\"";
    reg { field { sw=r; hw=w; onread=rclr; reset=0xff; } alarm[7:0]; field { sw=rw; hw=r; } nores[15:8]; } status @ 0x64;
    reg { field { sw=w; hw=r; reset=0; } cmd[7:0]; field { sw=rw; hw=r; } nores[15:8]; } loose[2] @ 0x68;
    external m_t ram @ 0x1000;
};
"""


def golden_result(tmp_path):
    """Passed, failed (2-D array and 1-D array), skipped, unchecked and memory evidence."""
    db = compile_db(tmp_path, GOLDEN_RDL)
    result = run(db, PolicySimulator(db, state={0x48: 0x712, 0xC: 0x75B}))
    result.created = "2026-01-01T00:00:00+00:00"
    result.revision = {
        "sources": {"chip.rdl": "0" * 64},
        "git_revision": None,
        "git_revision_basis": "unavailable",
        "tool_version": "golden",
        "database_sha256": "1" * 64,
    }
    return result


def expand_ranges(results):
    """Rebuild the full-detail record list from listed records and register ranges."""
    records = []
    for entry in results:
        if entry["kind"] != "register_range":
            records.append(entry)
            continue
        parts = entry["path"].split("[*]")
        for linear in range(entry["start"], entry["stop"]):
            indices = [int(i) for i in np.unravel_index(linear, entry["dimensions"])] if entry["dimensions"] else []
            path = parts[0] + "".join(f"[{i}]{part}" for i, part in zip(indices, parts[1:]))
            address = entry["address"] + sum(i * s for i, s in zip(indices, entry["strides"]))
            records.append({"kind": "register", "path": path, "address": address, "status": entry["status"], "reason": entry["reason"]})
            for field in entry["fields"]:
                records.append({
                    "kind": "field", "path": f"{path}.{field['name']}", "address": address,
                    **{key: field[key] for key in ("lsb", "width", "status", "reason", "checks")},
                })
    return records


def test_default_reports_are_byte_identical_to_the_established_format(tmp_path):
    json_path, xml_path = golden_result(tmp_path).write_reports(tmp_path / "evidence")
    assert json_path.read_text(encoding="utf-8") == (GOLDEN / "signoff.json").read_text(encoding="utf-8")
    assert xml_path.read_text(encoding="utf-8") == (GOLDEN / "signoff.xml").read_text(encoding="utf-8")


@pytest.mark.parametrize("detail,listed", [("failures", {"failed", "skipped", "unchecked"}), ("summary", {"failed"})])
def test_compact_reports_account_for_every_instance_exactly_once(tmp_path, detail, listed):
    result = golden_result(tmp_path)
    full = json.loads(result.write_reports(tmp_path / "full")[0].read_text())
    json_path, xml_path = result.write_reports(tmp_path / detail, detail=detail)
    evidence = json.loads(json_path.read_text())
    assert evidence["evidence_detail"] == detail
    assert evidence["coverage"] == full["coverage"]
    ranges = [r for r in evidence["results"] if r["kind"] == "register_range"]
    assert ranges and all(r["status"] not in listed for r in ranges)
    listed_registers = [r for r in evidence["results"] if r["kind"] == "register"]
    assert {r["status"] for r in listed_registers} <= listed
    # Failure details (expected/observed/phase) are never folded into a range.
    failed = [r for r in evidence["results"] if r["kind"] == "field" and r["status"] == "failed"]
    assert {r["path"] for r in failed} == {"top.regs[2].lo", "top.blk[0][1].b.lo"}
    assert all("observed" in r["checks"]["reset"] for r in failed)
    for kind in ("registers", "fields"):
        accounting = evidence["accounting"][kind]
        assert accounting["listed"] + accounting["ranged"] == accounting["total"] == full["coverage"][kind]["total"]
    assert evidence["accounting"]["registers"]["ranged"] == sum(r["count"] for r in ranges)
    expanded = expand_ranges(evidence["results"])
    assert sorted(map(json.dumps, expanded)) == sorted(map(json.dumps, full["results"]))
    assert len({r["path"] for r in expanded}) == len(expanded)
    junit = ET.parse(xml_path).getroot()
    assert junit.attrib["tests"] == str(sum(c["total"] for c in full["coverage"].values()))
    cases = junit.findall("testcase")
    assert len(cases) == len(evidence["results"])
    xml_ranges = [
        json.loads(case.find("properties/property[@name='range']").attrib["value"])
        for case in cases if case.attrib["classname"] == "register_range"
    ]
    assert xml_ranges == ranges


def test_compressed_reports_hold_the_same_evidence(tmp_path):
    import gzip

    result = golden_result(tmp_path)
    for detail in ("full", "summary"):
        plain = result.write_reports(tmp_path / detail, detail=detail)
        packed = result.write_reports(tmp_path / f"{detail}_gz", detail=detail, compress=True)
        assert [p.name for p in packed] == ["signoff.json.gz", "signoff.xml.gz"]
        for p, z in zip(plain, packed):
            assert gzip.decompress(z.read_bytes()).decode() == p.read_text(encoding="utf-8")


def test_reports_escape_names_outside_rdl_identifiers(tmp_path):
    db = compile_db(tmp_path, REG + "addrmap top { r_t odd_name[2]; r_t plain; };")
    db.strings[db.strings.index("odd_name")] = "odd\"&<'%name"
    result = run(db, PolicySimulator(db, state={0x4: 0x755}))
    expected = {r["path"] for r in result.records()}
    assert 'top.odd"&<\'%name[1].lo' in expected
    for detail in ("full", "summary"):
        json_path, xml_path = result.write_reports(tmp_path / detail, detail=detail)
        evidence = json.loads(json_path.read_text())
        assert {r["path"] for r in expand_ranges(evidence["results"])} == expected
        names = {case.attrib["name"] for case in ET.parse(xml_path).getroot().findall("testcase")}
        assert 'top.odd"&<\'%name[1].lo' in names


def test_cli_evidence_detail_and_compression(tmp_path, capsys):
    import gzip

    db = compile_db(tmp_path, REG + "addrmap top { r_t regs[64]; };")
    output = tmp_path / "compact"
    assert main(["--db", str(db.save(tmp_path / "db")), "-o", str(output), "--evidence-detail", "summary", "--compress"]) == 0
    evidence = json.loads(gzip.decompress((output / "signoff.json.gz").read_bytes()))
    assert [r["kind"] for r in evidence["results"]] == ["register_range"]
    assert evidence["results"][0]["count"] == 64
    assert evidence["accounting"]["fields"] == {"listed": 0, "ranged": 128, "total": 128}
    ET.fromstring(gzip.decompress((output / "signoff.xml.gz").read_bytes()))


def per_record_reports(result):
    """The 0.9.2 writer: serialize every records() entry on its own."""
    from xml.sax.saxutils import escape, quoteattr

    js = [json.dumps(record, separators=(",", ":")) for record in result.records()]
    xml = []
    for record in result.records():
        status, reason = record["status"], str(record["reason"])
        text = (
            f"<testcase classname={quoteattr(str(record['kind']))} name={quoteattr(str(record['path']))}>"
            f'<properties><property name="absolute_address" value="{record["address"]:#x}"/>'
            f'<property name="status" value={quoteattr(str(status))}/></properties>'
        )
        if status == "failed":
            text += f"<failure message={quoteattr(reason)}>{escape(json.dumps(record))}</failure>"
        elif status in ("skipped", "unchecked"):
            text += f"<skipped type={quoteattr(str(status))} message={quoteattr(reason)}/>"
        xml.append(text + "</testcase>")
    return ",".join(js), "".join(xml)


def test_shared_record_serialization_matches_per_record_output(tmp_path):
    db = compile_db(tmp_path, REG + "regfile pair_t { r_t a; r_t b; }; addrmap top { pair_t p[3][2]; r_t one; };")

    class BrokenTransport(RawTransport):
        def read_many(self, ops):
            raise OSError('link 100% <down> & "gone"')

    for result in (run(db, BrokenTransport(PolicySimulator(db))), golden_result(tmp_path)):
        json_path, xml_path = result.write_reports(tmp_path / "evidence")
        records, cases = per_record_reports(result)
        assert json_path.read_text().split(',"results":[', 1)[1] == records + "]}\n"
        assert xml_path.read_text().split("</properties>", 1)[1] == cases + "</testsuite>\n"


@pytest.mark.parametrize("detail", ["full", "failures", "summary"])
def test_reports_of_a_memory_only_map(tmp_path, detail):
    db = compile_db(tmp_path, "mem m_t { memwidth=32; mementries=16; sw=rw; }; addrmap top { external m_t ram; };")
    result = run(db, PolicySimulator(db))
    assert result.coverage["registers"].total == 0 and db.memory_count == 1
    json_path, xml_path = result.write_reports(tmp_path / detail, detail=detail)
    evidence = json.loads(json_path.read_text())
    assert [record["kind"] for record in evidence["results"]] == ["memory"]
    assert int(ET.parse(xml_path).getroot().attrib["tests"]) == 1


def test_serialization_templates_are_bounded_without_changing_output(tmp_path, monkeypatch):
    result = golden_result(tmp_path)
    outcomes = result._outcomes()
    assert len(outcomes.representatives) > 2
    reports = {}
    for limit in (evidence_module._TEMPLATE_LIMIT, 1):
        monkeypatch.setattr(evidence_module, "_TEMPLATE_LIMIT", limit)
        templates = result._templates(outcomes)
        for t in range(len(outcomes.representatives)):
            templates[t]
        assert len(templates) == min(limit, len(outcomes.representatives))
        for detail in ("full", "failures", "summary"):
            json_path, xml_path = result.write_reports(tmp_path / f"{detail}_{limit}", detail=detail)
            reports.setdefault(detail, set()).add((json_path.read_text(), xml_path.read_text()))
    assert all(len(texts) == 1 for texts in reports.values())
    records, cases = per_record_reports(result)
    full_json, full_xml = next(iter(reports["full"]))
    assert full_json.split(',"results":[', 1)[1] == records + "]}\n"
    assert full_xml.split("</properties>", 1)[1] == cases + "</testsuite>\n"
