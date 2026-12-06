# SPDX-License-Identifier: GPL-2.0-or-later
"""OpenHPSDR Protocol 1 receive-only server for Raspberry Pi 5 BCM43455c0 continuous I/Q streams.

Reads IQFR v1 frames (see tools/frame_protocol.py for the format) from a saved
recording, stdin or an upstream TCP stream, and presents them to OpenHPSDR
Protocol 1 clients (piHPSDR, Thetis, SparkSDR, linHPSDR) as a single-ADC
Hermes-class radio.

Limits, by design:
  - Receive-only. Transmit, PTT and TX audio sent by the client are ignored.
  - Fixed LO. Client frequency commands are ignored; use a transverter (XVTR)
    band whose LO offset equals the stream's LO (2,412 or 5,200 MHz).
  - Protocol 1 tops out at 384 kS/s, so clients see the central ~46% (2.4 GHz)
    or ~50% (5.2 GHz) of the 833.33 / 769.23 kS/s stream.
  - Resampling is a windowed-sinc low-pass followed by linear interpolation.
    It suits display and demodulation; it is not a calibrated measurement path.
  - Sequence gaps in the IQFR stream are counted and logged, then bridged
    without filling. Payload checksums are verified only with --check-hash.

Profiles (fixed upstream configurations):
  2g4: 20 MHz / 24 = 833,333.33 S/s at 2,412 MHz
  5g2: 20 MHz / 26 = 769,230.77 S/s at 5,200 MHz
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from typing import BinaryIO, Iterator

import numpy as np

# IQFR v1 framing (tools/frame_protocol.py): 80-byte header, 1024 CS16 samples.
IQFR_FRAME_BYTES = 4176
IQFR_HEADER_BYTES = 80
IQFR_MAGIC = 0x49514652
IQFR_HEADER = struct.Struct("<8I")

PROFILES = {
    "2g4": (24, 2_412_000_000),
    "5g2": (26, 5_200_000_000),
}

HPSDR_PORT = 1024
BOARD_ID_HERMES = 0x01
FIRMWARE_VERSION = 32  # Reported as Hermes firmware 3.2 in discovery and status.
MAC_ADDRESS = bytes((0x02, 0x50, 0x69, 0x35, 0x00, 0x01))  # Locally administered.
SPEEDS_HZ = (48_000, 96_000, 192_000, 384_000)
SYNC = b"\x7f\x7f\x7f"
OZY_BYTES = 512


def word_hash(payload: bytes) -> int:
    """Word-wise FNV recurrence used by the IQFR publisher (see tools/frame_protocol.py)."""
    h = 2166136261
    for (word,) in struct.iter_unpack("<I", payload):
        h = ((h ^ word) * 16777619) & 0xFFFFFFFF
    return h


class FrameReader:
    """Yield CS16 payloads from an IQFR v1 stream, counting sequence gaps."""

    def __init__(self, stream: BinaryIO, *, check_hash: bool = False, log=print):
        self.stream = stream
        self.check_hash = check_hash
        self.log = log
        self.last_sequence: int | None = None
        self.gaps = 0
        self.lost_frames = 0
        self.hash_errors = 0

    def __iter__(self) -> Iterator[bytes]:
        while True:
            frame = self._read_exact(IQFR_FRAME_BYTES)
            if frame is None:
                return
            magic, version, size, kind, sequence, _first, _words, checksum = IQFR_HEADER.unpack_from(frame)
            if (magic, version, size, kind) != (IQFR_MAGIC, 1, IQFR_FRAME_BYTES, 1):
                raise ValueError(f"not an IQFR v1 data frame (magic {magic:#010x})")
            payload = frame[IQFR_HEADER_BYTES:]
            if self.last_sequence is not None and sequence != self.last_sequence + 1:
                self.gaps += 1
                self.lost_frames += max(0, sequence - self.last_sequence - 1)
                self.log(f"sequence gap: {self.last_sequence} -> {sequence} (gaps so far: {self.gaps})")
            self.last_sequence = sequence
            if self.check_hash and word_hash(payload) != checksum:
                self.hash_errors += 1
                self.log(f"checksum mismatch in frame {sequence}; frame dropped")
                continue
            yield payload

    def _read_exact(self, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.stream.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)


class Resampler:
    """Stateful complex resampler: windowed-sinc low-pass, then linear interpolation."""

    def __init__(self, rate_in: float, rate_out: float):
        self.step = rate_in / rate_out
        ntaps = 16 * math.ceil(self.step) + 1
        cutoff = 0.45 * rate_out / rate_in  # cycles per input sample
        n = np.arange(ntaps) - (ntaps - 1) / 2
        taps = 2 * cutoff * np.sinc(2 * cutoff * n) * np.kaiser(ntaps, 8.0)
        self.taps = (taps / taps.sum()).astype(np.float32)
        self.history = np.zeros(ntaps - 1, dtype=np.complex64)
        self.prev = np.complex64(0)
        self.t = 0.0  # Position of the next output, in samples after self.prev.

    def process(self, x: np.ndarray) -> np.ndarray:
        buf = np.concatenate((self.history, x))
        self.history = buf[len(x):]
        # Filtered sample m (m >= 1) is window m-1 dotted with the taps; m = 0 is the
        # last filtered sample of the previous block. Only the samples either side
        # of each output position are computed.
        # For small ratios, filtering every sample is cheaper.
        last = len(x)
        count = max(0, math.floor((last - self.t) / self.step) + 1)
        pos = self.t + self.step * np.arange(count)
        k = np.minimum(np.floor(pos).astype(np.int64), last - 1)
        frac = (pos - k).astype(np.float32)
        if self.step < 4:
            y = np.concatenate(([self.prev], np.convolve(buf, self.taps, mode="valid")))
            out = y[k] * (1 - frac) + y[k + 1] * frac
            self.prev = y[-1]
        else:
            windows = np.lib.stride_tricks.sliding_window_view(buf, len(self.taps))

            def filtered(m: np.ndarray) -> np.ndarray:
                vals = windows[np.maximum(m - 1, 0)] @ self.taps
                return np.where(m == 0, self.prev, vals)

            out = filtered(k) * (1 - frac) + filtered(k + 1) * frac
            self.prev = np.complex64(windows[-1] @ self.taps)
        self.t = (self.t + self.step * count) - last
        return out.astype(np.complex64)


class HermesServer:
    """Answers Protocol 1 discovery and start/stop, and streams I/Q to one client."""

    def __init__(self, *, profile: str = "2g4", bind: str = "127.0.0.1", port: int = HPSDR_PORT,
                 conjugate: bool = True, dc_block: bool = False, verbose: bool = True):
        divisor, self.lo_hz = PROFILES[profile]
        self.rate_in = 20_000_000 / divisor
        self.conjugate = conjugate
        self.dc_block = dc_block
        self.verbose = verbose
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind, port))
        self.port = self.sock.getsockname()[1]
        self._lock = threading.Lock()
        self._client: tuple[str, int] | None = None
        self._running = False
        self._speed = 0
        self._receivers = 1
        self._resampler: Resampler | None = None
        self._resampler_speed = -1
        self._pending = np.zeros(0, dtype=np.complex64)
        self._sequence = 0
        self._status_addr = 0
        self._dc = 0j
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._control_loop, daemon=True)
        self._thread.start()

    def log(self, msg: str) -> None:
        if self.verbose:
            print(f"[pi5-hpsdr] {msg}", flush=True)

    # Host to radio ------------------------------------------------------

    def _control_loop(self) -> None:
        self.sock.settimeout(0.5)
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 4 or data[0] != 0xEF or data[1] != 0xFE:
                continue
            if data[2] == 0x02:
                self._reply_discovery(addr)
            elif data[2] == 0x04:
                self._start_stop(data[3], addr)
            elif data[2] == 0x01 and data[3] == 0x02 and len(data) == 1032:
                self._parse_control(data[8:8 + OZY_BYTES])
                self._parse_control(data[520:520 + OZY_BYTES])

    def _reply_discovery(self, addr: tuple[str, int]) -> None:
        with self._lock:
            status = 0x03 if self._running else 0x02
        reply = bytes((0xEF, 0xFE, status)) + MAC_ADDRESS + bytes((FIRMWARE_VERSION, BOARD_ID_HERMES))
        self.sock.sendto(reply.ljust(60, b"\x00"), addr)
        self.log(f"discovery from {addr[0]}:{addr[1]}")

    def _start_stop(self, command: int, addr: tuple[str, int]) -> None:
        with self._lock:
            self._running = bool(command & 0x01)
            self._client = addr if self._running else None
            self._sequence = 0
            self._pending = np.zeros(0, dtype=np.complex64)
        self.log(f"{'start' if command & 0x01 else 'stop'} from {addr[0]}:{addr[1]}")

    def _parse_control(self, ozy: bytes) -> None:
        if ozy[:3] != SYNC or ozy[3] & 0xFE != 0x00:
            return  # Only address 0 matters: speed and receiver count. Frequencies are ignored.
        speed = ozy[4] & 0x03
        receivers = ((ozy[7] >> 3) & 0x07) + 1
        with self._lock:
            if (speed, receivers) != (self._speed, self._receivers):
                self.log(f"client set {SPEEDS_HZ[speed]} S/s, {receivers} receiver(s)")
            self._speed, self._receivers = speed, receivers

    # Radio to host ------------------------------------------------------

    def push(self, payload: bytes) -> int:
        """Convert one CS16 payload and send any complete packets. Returns packets sent."""
        with self._lock:
            client, running, speed, receivers = self._client, self._running, self._speed, self._receivers
        if not running or client is None:
            return 0
        iq = np.frombuffer(payload, dtype="<i2").astype(np.float32).reshape(-1, 2)
        x = (iq[:, 0] + 1j * iq[:, 1]).astype(np.complex64)
        if self.conjugate:
            x = np.conj(x)
        if self.dc_block:
            self._dc = 0.85 * self._dc + 0.15 * complex(x.mean())
            x = x - np.complex64(self._dc)
        if self._resampler is None or self._resampler_speed != speed:
            self._resampler = Resampler(self.rate_in, SPEEDS_HZ[speed])
            self._resampler_speed = speed
        with self._lock:
            pending = np.concatenate((self._pending, self._resampler.process(x)))
        per_ozy = (OZY_BYTES - 8) // (6 * receivers + 2)
        count = len(pending) // (2 * per_ozy)
        sent = 0
        if count:
            packets = self._packets(pending[:count * 2 * per_ozy], count, per_ozy, receivers)
            pending = pending[count * 2 * per_ozy:]
            for row in packets:
                try:
                    self.sock.sendto(row, client)
                except OSError as exc:
                    self.log(f"send failed: {exc}")
                    break
                sent += 1
        with self._lock:
            self._pending = pending
        return sent

    def _packets(self, samples: np.ndarray, count: int, per_ozy: int, receivers: int) -> np.ndarray:
        """Build `count` 1032-byte EP6 packets in one pass."""
        buf = np.zeros((count, 1032), dtype=np.uint8)
        buf[:, :4] = (0xEF, 0xFE, 0x01, 0x06)
        seqs = (self._sequence + np.arange(count, dtype=np.uint64)) & 0xFFFFFFFF
        buf[:, 4:8] = seqs.astype(">u4").view(np.uint8).reshape(count, 4)
        self._sequence = int((self._sequence + count) & 0xFFFFFFFF)
        s = samples.reshape(count, 2, per_ozy)
        i24 = np.clip(np.rint(s.real * 256.0), -8_388_608, 8_388_607).astype(np.int32)
        q24 = np.clip(np.rint(s.imag * 256.0), -8_388_608, 8_388_607).astype(np.int32)
        one = np.stack([i24 >> 16, i24 >> 8, i24, q24 >> 16, q24 >> 8, q24], axis=3).astype(np.uint8)
        mic = np.zeros((count, 2, per_ozy, 2), dtype=np.uint8)
        body = np.concatenate([one] * receivers + [mic], axis=3).reshape(count, 2, -1)
        # Status addresses cycle 0..4 across consecutive 512-byte frames.
        addrs = (self._status_addr + np.arange(2 * count)).reshape(count, 2) % 5
        self._status_addr = int((self._status_addr + 2 * count) % 5)
        for h in (0, 1):
            base = 8 + OZY_BYTES * h
            buf[:, base:base + 3] = 0x7F
            buf[:, base + 3] = addrs[:, h] << 3
            buf[:, base + 7] = np.where(addrs[:, h] == 0, FIRMWARE_VERSION, 0)
            buf[:, base + 8:base + 8 + body.shape[2]] = body[:, h]
        return buf

    def run(self, payloads: Iterator[bytes], *, pace_realtime: bool) -> int:
        """Stream payloads, optionally paced to the upstream sample rate. Returns frames read."""
        frames = 0
        t0 = time.monotonic()
        for payload in payloads:
            if self._stop.is_set():
                break
            self.push(payload)
            frames += 1
            if pace_realtime:
                dt = t0 + frames * (len(payload) // 4) / self.rate_in - time.monotonic()
                if dt > 0.001:
                    time.sleep(dt)
        return frames

    def close(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def _file_frames(path: Path, loop: bool, check_hash: bool, log) -> Iterator[bytes]:
    while True:
        with path.open("rb") as f:
            yield from FrameReader(f, check_hash=check_hash, log=log)
        if not loop:
            return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--input-file", type=Path, help="Replay a saved IQFR v1 recording")
    src.add_argument("--upstream-tcp", help="Connect to a live IQFR v1 TCP stream (host:port)")
    src.add_argument("--stdin", action="store_true", help="Read IQFR v1 frames from stdin")
    parser.add_argument("--profile", choices=sorted(PROFILES), required=True, help="Upstream LO and sample rate")
    parser.add_argument("--bind", default="127.0.0.1", help="Address to serve on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=HPSDR_PORT, help="UDP port (default: 1024)")
    parser.add_argument("--loop", action="store_true", help="Loop --input-file indefinitely")
    parser.add_argument("--no-pace", action="store_true", help="Do not pace --input-file replay in real time")
    parser.add_argument("--check-hash", action="store_true", help="Verify each frame's publisher checksum")
    parser.add_argument("--no-conjugate", action="store_true", help="Disable the conj(iq) orientation fix")
    parser.add_argument("--dc-block", action="store_true", help="Subtract a smoothed DC offset")
    args = parser.parse_args()

    srv = HermesServer(profile=args.profile, bind=args.bind, port=args.port,
                       conjugate=not args.no_conjugate, dc_block=args.dc_block)
    srv.log(f"Hermes (P1) on {args.bind}:{srv.port} | profile {args.profile} | "
            f"LO {srv.lo_hz / 1e6:.3f} MHz | input {srv.rate_in:.2f} S/s | receive-only")
    srv.log(f"Set the client's XVTR LO offset to {srv.lo_hz / 1e6:.3f} MHz; frequency commands are ignored")
    try:
        if args.input_file is not None:
            srv.run(_file_frames(args.input_file, args.loop, args.check_hash, srv.log),
                    pace_realtime=not args.no_pace)
        elif args.stdin:
            srv.run(iter(FrameReader(sys.stdin.buffer, check_hash=args.check_hash, log=srv.log)),
                    pace_realtime=False)
        else:
            host, port = args.upstream_tcp.rsplit(":", 1)
            with socket.create_connection((host, int(port)), timeout=10) as up:
                up.settimeout(None)
                with up.makefile("rb") as f:
                    srv.run(iter(FrameReader(f, check_hash=args.check_hash, log=srv.log)), pace_realtime=False)
    except KeyboardInterrupt:
        pass
    finally:
        srv.log("shutting down")
        srv.close()


if __name__ == "__main__":
    main()
