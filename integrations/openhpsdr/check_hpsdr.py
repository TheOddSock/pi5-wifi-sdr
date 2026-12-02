# SPDX-License-Identifier: GPL-2.0-or-later
"""Offline checks for pi5_hpsdr.py: discovery, packet layout, spectral orientation, gaps.

Run from the repository root:  python integrations/openhpsdr/check_hpsdr.py
Named check_*.py so that test runners do not collect it automatically.
"""

from __future__ import annotations

import io
from pathlib import Path
import socket
import struct
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]


def iqfr_frame(sequence: int, iq: "np.ndarray") -> bytes:
    """Build one synthetic IQFR v1 data frame around 1024 complex samples."""
    from pi5_hpsdr import IQFR_FRAME_BYTES, IQFR_MAGIC, word_hash
    cs16 = np.empty((1024, 2), dtype="<i2")
    cs16[:, 0] = np.round(iq.real * 32767)
    cs16[:, 1] = np.round(iq.imag * 32767)
    payload = cs16.tobytes()
    h = word_hash(payload)
    first = (sequence - 1) * 1024
    start = sequence * 1_000_000
    header = struct.pack("<8I2Q", IQFR_MAGIC, 1, IQFR_FRAME_BYTES, 1, sequence, first, 1024, h, start, start + 1)
    meta = struct.pack("<8I", sequence, first, 1024, h, 0, 0, 0, 0)
    return header + meta + payload


def tone_frames(rate: float, tone_hz: float, count: int) -> list[bytes]:
    t = np.arange(count * 1024) / rate
    iq = 0.25 * np.exp(2j * np.pi * tone_hz * t)
    return [iqfr_frame(n + 1, iq[n * 1024:(n + 1) * 1024]) for n in range(count)]


def decode(packet: bytes, receivers: int) -> list["np.ndarray"]:
    """Decode one EP6 packet into a complex array per receiver."""
    per_ozy = 504 // (6 * receivers + 2)
    out: list[list[complex]] = [[] for _ in range(receivers)]
    for base in (8, 520):
        ozy = packet[base:base + 512]
        assert ozy[:3] == b"\x7f\x7f\x7f"
        body = ozy[8:]
        for s in range(per_ozy):
            rec = body[s * (6 * receivers + 2):(s + 1) * (6 * receivers + 2)]
            for r in range(receivers):
                i = int.from_bytes(rec[r * 6:r * 6 + 3], "big", signed=True)
                q = int.from_bytes(rec[r * 6 + 3:r * 6 + 6], "big", signed=True)
                out[r].append(complex(i, q))
    return [np.array(x) for x in out]


@unittest.skipIf(np is None, "numpy not installed")
class HermesChecks(unittest.TestCase):
    def setUp(self) -> None:
        from pi5_hpsdr import HermesServer
        self.HermesServer = HermesServer
        self.servers: list = []
        self.client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.client.bind(("127.0.0.1", 0))
        self.client.settimeout(2)

    def tearDown(self) -> None:
        for srv in self.servers:
            srv.close()
        self.client.close()

    def server(self, profile: str):
        srv = self.HermesServer(profile=profile, bind="127.0.0.1", port=0, verbose=False)
        self.servers.append(srv)
        return srv

    def control(self, srv, speed: int, receivers: int) -> None:
        ozy = b"\x7f\x7f\x7f" + bytes((0x00, speed, 0, 0, (receivers - 1) << 3))
        ozy = ozy.ljust(512, b"\x00")
        self.client.sendto(b"\xef\xfe\x01\x02" + struct.pack(">I", 0) + ozy + ozy, ("127.0.0.1", srv.port))
        self.client.sendto(b"\xef\xfe\x04\x01".ljust(64, b"\x00"), ("127.0.0.1", srv.port))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with srv._lock:
                if srv._running and srv._receivers == receivers and srv._speed == speed:
                    return
            time.sleep(0.01)
        self.fail("server did not take the control packet")

    def collect(self, count: int) -> list[bytes]:
        packets = []
        for _ in range(count):
            packets.append(self.client.recv(2048))
        return packets

    def test_discovery_reply(self) -> None:
        srv = self.server("2g4")
        self.client.sendto(b"\xef\xfe\x02".ljust(63, b"\x00"), ("127.0.0.1", srv.port))
        reply = self.client.recv(2048)
        self.assertEqual(reply[:3], b"\xef\xfe\x02")
        self.assertEqual(reply[9], 32)       # firmware version
        self.assertEqual(reply[10], 0x01)    # Hermes board ID
        self.assertEqual(len(reply), 60)

    def check_tone(self, profile: str, rate: float, speed: int, receivers: int, raw_hz: float) -> None:
        srv = self.server(profile)
        self.control(srv, speed, receivers)
        frames = tone_frames(rate, raw_hz, 40)
        srv.run(iter(f[80:] for f in frames), pace_realtime=False)
        packets = self.collect(20)
        seqs = [struct.unpack(">I", p[4:8])[0] for p in packets]
        self.assertEqual(seqs, list(range(20)))
        for p in packets:
            self.assertEqual(len(p), 1032)
            self.assertEqual(p[:4], b"\xef\xfe\x01\x06")
        per_rx = [np.concatenate(parts) for parts in zip(*(decode(p, receivers) for p in packets))]
        for other in per_rx[1:]:
            np.testing.assert_array_equal(other, per_rx[0])
        iq = per_rx[0][len(per_rx[0]) // 4:]  # skip filter start-up
        fs = 48_000 * (1 << speed)
        spec = np.fft.fftshift(np.fft.fft(iq * np.hanning(len(iq))))
        freqs = np.fft.fftshift(np.fft.fftfreq(len(iq), d=1 / fs))
        peak = float(freqs[int(np.argmax(np.abs(spec)))])
        # conj(iq) moves the raw -f tone to +f.
        self.assertAlmostEqual(peak, -raw_hz, delta=fs / len(iq) * 2)
        # 0.25 full scale in CS16 becomes 0.25 full scale in 24 bits.
        self.assertAlmostEqual(float(np.abs(iq).mean()) / 8_388_608, 0.25, delta=0.02)

    def test_2g4_384k_one_receiver(self) -> None:
        self.check_tone("2g4", 20e6 / 24, 3, 1, -50_000.0)

    def test_5g2_384k_one_receiver(self) -> None:
        self.check_tone("5g2", 20e6 / 26, 3, 1, 120_000.0)

    def test_2g4_48k_two_receivers(self) -> None:
        self.check_tone("2g4", 20e6 / 24, 0, 2, -10_000.0)

    def test_sequence_gap_and_hash(self) -> None:
        from pi5_hpsdr import FrameReader
        frames = tone_frames(20e6 / 24, 1000.0, 4)
        bad = bytearray(frames[3])
        bad[100] ^= 0xFF
        stream = io.BytesIO(frames[0] + frames[1] + bytes(bad))  # sequences 1, 2, 4
        reader = FrameReader(stream, check_hash=True, log=lambda _m: None)
        payloads = list(reader)
        self.assertEqual((reader.gaps, reader.lost_frames, reader.hash_errors), (1, 1, 1))
        self.assertEqual(len(payloads), 2)

    def test_rejects_non_iqfr(self) -> None:
        from pi5_hpsdr import FrameReader
        with self.assertRaises(ValueError):
            list(FrameReader(io.BytesIO(b"\x00" * 4176), log=lambda _m: None))


if __name__ == "__main__":
    unittest.main()
