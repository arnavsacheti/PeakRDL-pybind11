"""Batched transport behavior without SSH servers, OpenOCD, or hardware."""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Iterator, Sequence

import pytest

from peakrdl_pybind11.masters import AccessOp, CallbackMaster, OpenOCDMaster, SSHMaster


class TclSocket:
    """Small memory-backed Tcl RPC transport, including fragmented framing."""

    def __init__(self) -> None:
        self.memory: dict[int, int] = {}
        self.packets: list[bytes] = []
        self.bursts: list[tuple[str, int, int, int]] = []
        self.pending = b""
        self.forced_response: str | None = None
        self.closed = False

    def settimeout(self, timeout: float) -> None:
        pass

    def connect(self, address: tuple[str, int]) -> None:
        pass

    def sendall(self, packet: bytes) -> None:
        assert packet.endswith(b"\x1a")
        self.packets.append(packet)
        command = packet[:-1].decode()
        if self.forced_response is not None:
            response = self.forced_response
        elif command.startswith("concat "):
            values = []
            for address, bits, count in re.findall(r"\[read_memory (0x[0-9a-f]+) (\d+) (\d+)\]", command):
                address, bits, count = int(address, 16), int(bits), int(count)
                self.bursts.append(("read", address, bits, count))
                values.extend(self.memory.get(address + i * (bits // 8), 0) for i in range(count))
            response = " ".join(hex(value) for value in values)
        elif command.startswith("write_memory "):
            for address, bits, words in re.findall(r"write_memory (0x[0-9a-f]+) (\d+) \{([^}]+)\}", command):
                address, bits = int(address, 16), int(bits)
                values = [int(value, 16) for value in words.split()]
                self.bursts.append(("write", address, bits, len(values)))
                for i, value in enumerate(values):
                    self.memory[address + i * (bits // 8)] = value & ((1 << bits) - 1)
            response = ""
        elif command.startswith(("mdb ", "mdh ", "mdw ", "mdd ")):
            address = int(command.split()[1], 16)
            response = f"0x{address:x}: {self.memory.get(address, 0):x}"
        elif command.startswith(("mwb ", "mwh ", "mww ", "mwd ")):
            _, address, value = command.split()
            self.memory[int(address, 16)] = int(value, 16)
            response = ""
        elif command == "exit":
            response = ""
        else:
            raise AssertionError(command)
        self.pending = response.encode() + b"\x1a"

    def recv(self, size: int) -> bytes:
        assert self.pending, "Tcl RPC does not send a connection greeting"
        chunk, self.pending = self.pending[:7], self.pending[7:]
        return chunk

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def openocd(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[OpenOCDMaster, TclSocket]]:
    sock = TclSocket()
    monkeypatch.setattr("peakrdl_pybind11.masters.openocd.socket.socket", lambda *args: sock)
    master = OpenOCDMaster()
    yield master, sock
    master.close()


def test_openocd_batch_coalesces_and_preserves_order(openocd: tuple[OpenOCDMaster, TclSocket]) -> None:
    master, sock = openocd
    writes = [
        AccessOp(0x100, 0x12, 4),
        AccessOp(0x104, 0x34, 4),
        AccessOp(0x120, 0x56, 2),
        AccessOp(0x122, 0x78, 2),
        AccessOp(0x100, 0x9A, 4),
        AccessOp(0x200, 0x123456789ABCDEF0, 8),
    ]
    master.write_many(writes)
    assert len(sock.packets) == 1
    assert sock.bursts == [
        ("write", 0x100, 32, 2),
        ("write", 0x120, 16, 2),
        ("write", 0x100, 32, 1),
        ("write", 0x200, 64, 1),
    ]
    assert master.read_many(writes) == [0x9A, 0x34, 0x56, 0x78, 0x9A, 0x123456789ABCDEF0]
    assert len(sock.packets) == 2
    assert sock.bursts[4:] == [
        ("read", 0x100, 32, 2),
        ("read", 0x120, 16, 2),
        ("read", 0x100, 32, 1),
        ("read", 0x200, 64, 1),
    ]


def test_openocd_unaligned_width_changes_and_singles(openocd: tuple[OpenOCDMaster, TclSocket]) -> None:
    master, sock = openocd
    writes = [AccessOp(1, 7, 2), AccessOp(3, 8, 2), AccessOp(5, 9, 1), AccessOp(6, 10, 2)]
    master.write_many(writes)
    assert [burst[3] for burst in sock.bursts] == [1, 1, 1, 1]
    assert master.read_many(writes) == [7, 8, 9, 10]
    master.write(0x40, 0x55, 4)
    assert master.read(0x40, 4) == 0x55
    assert len(sock.packets) == 4
    assert master.read_many([]) == []
    master.write_many([])
    assert len(sock.packets) == 4


@pytest.mark.parametrize("method", ["read_many", "write_many"])
def test_openocd_rejects_invalid_width_before_io(
    openocd: tuple[OpenOCDMaster, TclSocket], method: str
) -> None:
    master, sock = openocd
    with pytest.raises(ValueError, match="Unsupported width"):
        getattr(master, method)([AccessOp(0), AccessOp(8, width=3)])
    assert sock.packets == []


@pytest.mark.parametrize("response", ["0x1", "error reading target", "0x1 0x2 0x3"])
def test_openocd_batch_read_errors_are_not_values(
    openocd: tuple[OpenOCDMaster, TclSocket], response: str
) -> None:
    master, sock = openocd
    sock.forced_response = response
    with pytest.raises(RuntimeError, match="batch response"):
        master.read_many([AccessOp(0), AccessOp(4)])
    sock.forced_response = None


def test_openocd_batch_write_errors_propagate(openocd: tuple[OpenOCDMaster, TclSocket]) -> None:
    master, sock = openocd
    sock.forced_response = "target not halted"
    with pytest.raises(RuntimeError, match="target not halted"):
        master.write_many([AccessOp(0, 1)])
    sock.forced_response = None


class RemoteShell:
    def __init__(self) -> None:
        self.memory: dict[int, int] = {}
        self.calls: list[tuple[list[str], str | None]] = []
        self.fail_at: int | None = None
        self.output_override: str | None = None

    def run(
        self, command: list[str], *, input: str | None = None, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, input))
        if command[-2:] == ["echo", "test"]:
            return subprocess.CompletedProcess(command, 0, "test\n", "")
        if input is not None:
            assert command[-1] == "sh -s"
            assert input.startswith("set -e\n")
            lines = input.splitlines()[1:]
        else:
            lines = [command[-1]]
        output = []
        for line in lines:
            words = shlex.split(line)
            if words[0] == "devmem":
                address = int(words[1], 16)
                width = int(words[2]) // 8 if len(words) > 2 else 4
                value = int(words[3], 16) if len(words) == 4 else None
            else:
                _, action, address, *rest = words
                address = int(address, 16)
                value = int(rest[0], 16) if action == "write" else None
                width = int(rest[-1])
            if address == self.fail_at:
                return subprocess.CompletedProcess(command, 1, "\n".join(output), "bus fault")
            if value is None:
                output.append(hex(self.memory.get(address, 0)))
            else:
                self.memory[address] = value & ((1 << (width * 8)) - 1)
        return subprocess.CompletedProcess(command, 0, self.output_override or "\n".join(output), "")


@pytest.mark.parametrize("tool", ["devmem", "register-tool"])
def test_ssh_batch_uses_one_session_and_keeps_order(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    remote = RemoteShell()
    monkeypatch.setattr("peakrdl_pybind11.masters.ssh.subprocess.run", remote.run)
    master = SSHMaster("target", username="tester", key_file="key", tool=tool)
    remote.calls.clear()
    ops = [
        AccessOp(0x100, 3, 4),
        AccessOp(0x104, 5, 4),
        AccessOp(0x200, 0x123456789ABC, 8),
        AccessOp(0x100, 7, 4),
    ]
    master.write_many(ops)
    assert len(remote.calls) == 1
    assert master.read_many(ops) == [7, 5, 0x123456789ABC, 7]
    assert len(remote.calls) == 2
    assert remote.calls[0][0] == ["ssh", "-i", "key", "tester@target", "sh -s"]
    master.write(0x302, 9, 2)
    assert master.read(0x302, 2) == 9
    master.write(0x304, 0x12345678, 4)
    assert master.read(0x304, 4) == 0x12345678
    assert len(remote.calls) == 6
    assert master.read_many([]) == []
    master.write_many([])
    assert len(remote.calls) == 6


def test_ssh_failure_stops_the_remote_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = RemoteShell()
    monkeypatch.setattr("peakrdl_pybind11.masters.ssh.subprocess.run", remote.run)
    master = SSHMaster("target")
    remote.fail_at = 4
    with pytest.raises(RuntimeError, match="bus fault"):
        master.write_many([AccessOp(0, 3), AccessOp(4, 5), AccessOp(8, 7)])
    assert remote.memory == {0: 3}
    with pytest.raises(RuntimeError, match="bus fault"):
        master.read_many([AccessOp(0), AccessOp(4)])
    remote.fail_at = None
    remote.output_override = "0x3"
    with pytest.raises(RuntimeError, match="expected 2 values"):
        master.read_many([AccessOp(0), AccessOp(8)])


def test_callback_batch_amortizes_dispatch_and_retains_singles() -> None:
    memory = {}
    reads, writes = [], []

    def read_batch(ops: Sequence[AccessOp]) -> list[int]:
        reads.append(ops)
        return [memory.get(op.address, 0) for op in ops]

    def write_batch(ops: Sequence[AccessOp]) -> None:
        writes.append(ops)
        for op in ops:
            memory[op.address] = op.value

    master = CallbackMaster(
        lambda address, width: memory.get(address, 0),
        lambda address, value, width: memory.__setitem__(address, value),
        read_batch,
        write_batch,
    )
    ops = [AccessOp(4 * i, i + 1) for i in range(1024)]
    master.write_many(ops)
    assert master.read_many(ops) == list(range(1, 1025))
    assert len(reads) == len(writes) == 1
    master.write(0, 31, 4)
    assert master.read(0, 4) == 31
    assert master.read_many([]) == []
    master.write_many([])
    assert len(reads) == len(writes) == 1
    master.read_many_callback = lambda ops: [0]
    with pytest.raises(ValueError, match="values for 2 ops"):
        master.read_many(ops[:2])


def test_callback_falls_back_when_only_single_callbacks_exist() -> None:
    memory = {}
    master = CallbackMaster(
        lambda address, width: memory.get(address, 0),
        lambda address, value, width: memory.__setitem__(address, value),
    )
    ops = [AccessOp(0, 3), AccessOp(4, 5)]
    master.write_many(ops)
    assert master.read_many(ops) == [3, 5]
