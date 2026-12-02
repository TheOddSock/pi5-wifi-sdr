# OpenHPSDR Protocol 1 server for Pi 5 continuous I/Q streams

For use with OpenHPSDR client software (piHPSDR, Thetis, SparkSDR, linHPSDR).
`pi5_hpsdr.py` reads IQFR v1 frames, the format defined by
[`tools/frame_protocol.py`](../../tools/frame_protocol.py), and presents them
to an OpenHPSDR Protocol 1 client as a single-ADC Hermes-class receiver.

This folder is self-contained: nothing elsewhere in the repository imports
it, and it imports nothing from the rest of the repository. It needs Python
3.11 or newer and NumPy.

## What it does and does not do

- **Receive-only.** Transmit, PTT and TX audio from the client are ignored.
- **Fixed LO.** The upstream capture sets the LO and sample rate. Frequency
  commands from the client are ignored. See the client setup below.
- **Bandwidth.** Protocol 1 tops out at 384 kS/s, so the client sees the
  central part of the stream: about 46% of the 833.33 kS/s 2.4 GHz stream,
  or 50% of the 769.23 kS/s 5.2 GHz stream. The pass band is flat to about
  ±0.3 × the client rate, -6 dB at ±0.45 ×, and anything that would alias is
  at least 70 dB down.
- **Not a measurement path.** Resampling is a windowed-sinc low-pass
  followed by linear interpolation. The project's caveats (experimental,
  uncalibrated, capture mode alters normal Wi-Fi operation) apply unchanged.
- **Gaps are reported, not hidden.** IQFR sequence gaps are logged and
  bridged without filling. Payload checksums are verified with
  `--check-hash`. That is pure Python and costs CPU, so leave it off for
  sustained live use on a Pi.
- **Orientation.** `conj(iq)` (`I - jQ`) is applied, as in
  `tools/pi5_rtltcp`, so signals above the LO appear to the right of
  centre. `--no-conjugate` disables it.

## Profiles

| `--profile` | Upstream rate | LO |
|---|---|---|
| `2g4` | 20 MHz / 24 = 833,333.33 S/s | 2,412 MHz |
| `5g2` | 20 MHz / 26 = 769,230.77 S/s | 5,200 MHz |

## Usage

Run from the repository root:

```sh
# Replay a saved IQFR v1 recording in real time
python integrations/openhpsdr/pi5_hpsdr.py --input-file recording.bin --profile 2g4 --loop

# Live stream from the Pi
python integrations/openhpsdr/pi5_hpsdr.py --upstream-tcp pi5.local:9000 --profile 2g4

# Frames piped in
... | python integrations/openhpsdr/pi5_hpsdr.py --stdin --profile 5g2
```

The server listens on UDP port 1024 at `127.0.0.1` by default. To serve
other machines on the LAN, pass `--bind 0.0.0.0`. The server has no
authentication.

## Client setup (piHPSDR as the example)

1. **Discovery.** Broadcast discovery does not reach a server bound to
   `127.0.0.1`. Enter the server's IP address in the client's discovery
   dialog (piHPSDR: the IP address field on the discovery screen). The
   server appears as a Hermes radio.
2. **Transverter band.** HPSDR clients only accept HF frequencies. Create an
   XVTR band whose LO is 10 MHz below the stream LO: 2,402 MHz for `2g4`,
   5,190 MHz for `5g2`. Tune that band to exactly 2,412.000 MHz (or
   5,200.000 MHz). The client then sends a 10 MHz frequency, which the server
   ignores.
3. **CTUN on.** Turn on CTUN (centre-tune) so the panadapter centre stays on
   the LO, and tune by clicking within the panadapter. Without CTUN,
   moving the VFO relabels the display without moving the hardware, and the
   frequency scale becomes wrong.
4. **Sample rate.** Pick 384 kHz for the widest view. Lower rates show a
   narrower central slice.

## Offline check

With NumPy installed, run from the repository root:

```sh
python integrations/openhpsdr/check_hpsdr.py -v
```

It checks:
- the discovery reply;
- EP6 packet layout and sequence numbers;
- tone position and level for both profiles, and for one and two receivers;
- sequence-gap counting, checksum rejection, and refusal of data that is not
  IQFR.

The file is named `check_*.py` so that test runners do not collect it.

## Licence

The code is GPL-2.0-or-later and this README is CC BY 4.0, matching the
project's licences for original software and documentation.
