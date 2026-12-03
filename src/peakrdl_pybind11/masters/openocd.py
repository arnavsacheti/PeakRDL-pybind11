"""
OpenOCD Master for JTAG/SWD debugging
"""

import socket
from collections.abc import Sequence

from ._batching import contiguous_runs
from .base import AccessOp, MasterBase


class OpenOCDMaster(MasterBase):
    """
    Master interface using OpenOCD TCL server

    Connects to OpenOCD's TCL interface for reading/writing memory
    """

    def __init__(self, host: str = "localhost", port: int = 6666, timeout: float = 5.0) -> None:
        """
        Initialize OpenOCD connection

        Args:
            host: OpenOCD server host
            port: OpenOCD TCL server port (default 6666)
            timeout: Socket timeout in seconds
        """
        self.host = host
        self.port = port
        self.timeout = timeout
        self.socket: socket.socket | None = None
        self._connect()

    def _connect(self) -> None:
        """Establish connection to OpenOCD"""
        try:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.settimeout(self.timeout)
            self.socket.connect((self.host, self.port))
        except Exception as e:
            raise RuntimeError(f"Failed to connect to OpenOCD at {self.host}:{self.port}: {e}") from e

    def _send(self, command: str) -> str:
        """Send a command to OpenOCD and return the response"""
        if self.socket is None:
            raise RuntimeError("Not connected to OpenOCD")

        try:
            # The Tcl RPC protocol uses SUB framing, not the telnet newline.
            self.socket.sendall((command + "\x1a").encode("utf-8"))
            return self._recv()
        except Exception as e:
            raise RuntimeError(f"OpenOCD command failed: {e}") from e

    def _recv(self) -> str:
        """Receive response from OpenOCD"""
        if self.socket is None:
            raise RuntimeError("Not connected to OpenOCD")

        data = bytearray()
        while True:
            chunk = self.socket.recv(4096)
            if not chunk:
                raise RuntimeError("OpenOCD disconnected before completing its response")
            data.extend(chunk)
            # OpenOCD ends responses with a specific marker
            if data.endswith(b"\x1a"):
                break

        return data.decode("utf-8", errors="ignore").rstrip("\x1a")

    def read(self, address: int, width: int) -> int:
        """
        Read memory via OpenOCD

        Args:
            address: Memory address to read
            width: Width in bytes

        Returns:
            Value read from memory
        """
        # Determine OpenOCD memory access command based on width
        if width == 1:
            cmd = f"mdb 0x{address:x}"
        elif width == 2:
            cmd = f"mdh 0x{address:x}"
        elif width == 4:
            cmd = f"mdw 0x{address:x}"
        elif width == 8:
            cmd = f"mdd 0x{address:x}"
        else:
            raise ValueError(f"Unsupported width: {width}")

        response = self._send(cmd)

        # Parse response (format: "0xADDRESS: VALUE")
        try:
            parts = response.split(":")
            if len(parts) < 2:
                raise ValueError("missing ':' separator")
            value_str = parts[1].strip().split()[0]
            return int(value_str, 16)
        except (ValueError, IndexError) as e:
            raise RuntimeError(f"Failed to parse OpenOCD response: {response!r}: {e}") from e

    def write(self, address: int, value: int, width: int) -> None:
        """
        Write memory via OpenOCD

        Args:
            address: Memory address to write
            value: Value to write
            width: Width in bytes
        """
        # Determine OpenOCD memory access command based on width
        if width == 1:
            cmd = f"mwb 0x{address:x} 0x{value:x}"
        elif width == 2:
            cmd = f"mwh 0x{address:x} 0x{value:x}"
        elif width == 4:
            cmd = f"mww 0x{address:x} 0x{value:x}"
        elif width == 8:
            cmd = f"mwd 0x{address:x} 0x{value:x}"
        else:
            raise ValueError(f"Unsupported width: {width}")

        self._send(cmd)

    @staticmethod
    def _validate_batch(ops: Sequence[AccessOp]) -> None:
        for op in ops:
            if op.width not in (1, 2, 4, 8):
                raise ValueError(f"Unsupported width: {op.width}")

    def read_many(self, ops: Sequence[AccessOp]) -> list[int]:
        """Read one Tcl RPC batch, coalescing adjacent, equal-width accesses.

        Input order (including repeated addresses) is preserved. OpenOCD's
        ``read_memory`` command returns a Tcl list without console formatting.
        """
        if len(ops) == 0:
            return []
        self._validate_batch(ops)
        commands = (
            f"[read_memory 0x{ops[first].address:x} {ops[first].width * 8} {last - first}]"
            for first, last in contiguous_runs(ops)
        )
        response = self._send("concat " + " ".join(commands))
        try:
            values = [int(value, 0) for value in response.split()]
            if len(values) != len(ops):
                raise ValueError(f"expected {len(ops)} values, received {len(values)}")
            return values
        except ValueError as e:
            raise RuntimeError(f"Failed to parse OpenOCD batch response: {response!r}: {e}") from e

    def write_many(self, ops: Sequence[AccessOp]) -> None:
        """Write one Tcl RPC batch using contiguous ``write_memory`` bursts."""
        if len(ops) == 0:
            return
        self._validate_batch(ops)
        commands = []
        for first, last in contiguous_runs(ops):
            op = ops[first]
            values = " ".join(f"0x{ops[i].value:x}" for i in range(first, last))
            commands.append(f"write_memory 0x{op.address:x} {op.width * 8} {{{values}}}")
        response = self._send("; ".join(commands))
        if response.strip():
            raise RuntimeError(f"OpenOCD batch write failed: {response}")

    def halt(self) -> None:
        """Halt the target"""
        self._send("halt")

    def resume(self) -> None:
        """Resume the target"""
        self._send("resume")

    def reset(self, halt: bool = False) -> None:
        """Reset the target"""
        if halt:
            self._send("reset halt")
        else:
            self._send("reset")

    def close(self) -> None:
        """Close the connection"""
        if self.socket:
            try:
                self._send("exit")
            except Exception:
                pass
            self.socket.close()
            self.socket = None

    def __del__(self) -> None:
        """Cleanup on deletion. Avoid issuing protocol commands during GC."""
        sock = getattr(self, "socket", None)
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
            self.socket = None
