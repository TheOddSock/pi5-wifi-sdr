# SoapySDR driver for Pi 5 continuous I/Q streams

For use with SoapySDR client software (CubicSDR, SDRangel, GNU Radio's
Soapy blocks, SoapyPower and others). The `pi5wifi` module connects to a TCP
source of IQFR v1 frames, the format defined by
[`tools/frame_protocol.py`](../../tools/frame_protocol.py), and presents them
as one receive channel.

This folder is self-contained: it has its own CMake build, and nothing
elsewhere in the repository builds or uses it. It needs a C++17 compiler,
CMake 3.16 or newer, and the SoapySDR development files (`libsoapysdr-dev`
on Debian and Raspberry Pi OS, `soapysdr` from Homebrew).

## What it does and does not do

- **Receive-only.** There is one RX channel, and no TX.
- **Fixed LO and rate.** Both come from the profile. Requests for another
  frequency or rate are logged once and ignored. The frequency and rate
  ranges are a single point, so applications that read them lock their
  tuning controls.
- **Gaps are reported, not hidden.** Each IQFR sequence gap is returned once
  from `readStream` as `SOAPY_SDR_OVERFLOW` and logged. Payload checksums are
  not verified. Data that is not IQFR v1 ends the stream with
  `SOAPY_SDR_STREAM_ERROR`.
- **Formats.** CS16 (native, full scale 32768) and CF32.
- **Orientation.** `conj(iq)` (`I - jQ`) is applied by default, as in
  `tools/pi5_rtltcp`, so signals above the LO appear to the right of
  centre. Pass `conjugate=false` to disable it.
- **Not a measurement path.** The project's caveats (experimental,
  uncalibrated, capture mode alters normal Wi-Fi operation) apply unchanged.
- **Live TCP only.** To replay a saved recording into a Soapy application,
  serve the file over TCP yourself, for example with `nc -l 9000 < recording.bin`
  (`nc` flags vary by platform). This is not paced: the application reads as fast
  as it can.

## Device arguments

| Argument | Default | Meaning |
|---|---|---|
| `driver=pi5wifi` | required | Discovery never touches the network. See `PI5WIFI_SOAPY_ARGS` below. |
| `host` | `127.0.0.1` | IQFR v1 TCP source |
| `port` | `9000` | |
| `profile` | `2g4` | `2g4`: 20 MHz / 24 = 833,333.33 S/s at 2,412 MHz. `5g2`: 20 MHz / 26 = 769,230.77 S/s at 5,200 MHz. |
| `conjugate` | `true` | `false` passes I/Q through unchanged |

## Build and install

Build outside the repository tree, so that no build output lands in the
checkout:

```sh
cmake -S integrations/soapy -B ~/build/pi5-soapy -DCMAKE_BUILD_TYPE=Release
cmake --build ~/build/pi5-soapy
sudo cmake --install ~/build/pi5-soapy     # into SoapySDR's module directory
```

To try it without installing, set `SOAPY_SDR_PLUGIN_PATH=~/build/pi5-soapy`.

```sh
SoapySDRUtil --probe="driver=pi5wifi,host=pi5.local,port=9000,profile=2g4"
```

In an application that accepts device arguments (CubicSDR's manual entry,
GNU Radio), use `driver=pi5wifi,host=pi5.local,port=9000,profile=2g4`.

Some applications, SDR++ and SDRangel among them, only list devices that
general enumeration discovers. For these, set the arguments in the
environment of the application, and the module lists that one device:

```sh
PI5WIFI_SOAPY_ARGS="host=pi5.local,port=9000,profile=2g4" sdrpp
```

Without the variable, general enumeration lists nothing from this module.

## Offline check

```sh
cmake --build ~/build/pi5-soapy --target check
```

The check runs a synthetic IQFR source on a loopback port and drives the
module through the SoapySDR API. It covers:
- discovery only on request or through `PI5WIFI_SOAPY_ARGS`;
- fixed frequency and rate;
- tone position and level in CF32;
- CS16 conversion;
- one overflow per sequence gap;
- a stream error when the source closes.

It was run on Debian 13 (arm64) with SoapySDR 0.8.1.

## Licence

The code is GPL-2.0-or-later and this README is CC BY 4.0, matching the
project's licences for original software and documentation.
