# MCP3008 ADC — Viam Sensor Module

A Viam **sensor** module for the MCP3008 10-bit, 8-channel ADC over SPI on a
Raspberry Pi. It reads 1–8 single-ended channels and reports raw 0–1023 counts
and calculated voltages. Supports hardware SPI (`spidev`) and software bit-bang
SPI (`lgpio`, works on the Pi 5).

- **Model:** `yao-chen:mcp3008-sensor:mcp3008`
- **API:** `rdk:component:sensor`

This is a **registry module**: build it once, publish it to the Viam registry,
and any machine that lists it in its config downloads and runs it automatically —
no files on the Pi.

---

## Wiring (hardware SPI, default)

```
MCP3008 VDD    → Pi 3.3V (Pin 1)
MCP3008 VREF   → Pi 3.3V (Pin 1)
MCP3008 AGND   → Pi GND  (Pin 6)
MCP3008 CLK    → Pi BCM11 / SCLK (Pin 23)
MCP3008 DOUT   → Pi BCM9  / MISO (Pin 21)
MCP3008 DIN    → Pi BCM10 / MOSI (Pin 19)
MCP3008 CS/SHDN→ Pi BCM8  / CE0  (Pin 24)
MCP3008 DGND   → Pi GND  (Pin 9)

INA129 VOUT    → MCP3008 CH0 (example analog input)
```

Enable SPI on the Pi: `sudo raspi-config` → Interface Options → SPI.

---

## Configuration

```json
{
  "use_hardware_spi": true,
  "spi_bus": 0,
  "spi_device": 0,
  "spi_max_speed_hz": 1350000,
  "active_channels": [0, 1],
  "vref_voltage": 3.3,
  "oversampling": 16
}
```

| Attribute          | Type  | Default   | Notes |
|--------------------|-------|-----------|-------|
| `use_hardware_spi` | bool  | `true`    | `false` = software bit-bang via lgpio |
| `spi_bus`          | int   | `0`       | hardware SPI bus |
| `spi_device`       | int   | `0`       | hardware SPI device (CE number) |
| `spi_max_speed_hz` | int   | `1000000` | SPI clock; raise for faster samples (see below) |
| `clk_pin`/`din_pin`/`dout_pin`/`cs_pin` | int | — | **required** when `use_hardware_spi` is `false` (BCM GPIO numbers) |
| `gpio_chip`        | int   | `4`       | lgpio chip: `4` for Pi 5, `0` for Pi 4 |
| `active_channels`  | list  | `[0]`     | channels to read, 0–7 |
| `vref_voltage`     | float | `3.3`     | reference voltage |
| `oversampling`     | int   | `1`       | samples averaged per channel (see below) |

`get_readings()` returns `channel_N_raw` (0–1023; a float average when
`oversampling` > 1) and `channel_N_voltage` per active channel.
`DoCommand({"read_channel": N})` reads one channel on demand.

Every reading also includes three live diagnostics so you can see both sampling
rates directly in the app's sensor card / data tab:

| Key | Meaning |
|---|---|
| `board_sample_rate_hz` | ADC conversions/sec the **Pi + MCP3008** achieved this reading (channels × oversampling ÷ read time) — the hardware's rate |
| `viam_reading_rate_hz` | how often **viam-server** is calling `get_readings` — your data-capture / poll rate (`0` on the very first call) |
| `samples_per_reading` | channels × oversampling done in this reading |

Use these to tune: `board_sample_rate_hz` shows the ceiling the SPI clock +
oversampling give you; `viam_reading_rate_hz` shows how fast Viam is actually
asking for data (set by the data-capture frequency or your client's poll loop).

---

## Tuning sampling rate & resolution

Two independent knobs, both editable live in the **CONFIGURE** tab:

### 1. `spi_max_speed_hz` — raw throughput
Each MCP3008 conversion is ~18 SPI clocks, so a faster clock means faster
samples. Datasheet maximums:

| VDD / VREF | Max SPI clock |
|---|---|
| 3.3 V | ~1.35 MHz → set `1350000` |
| 5.0 V | ~3.6 MHz → set `3600000` |

Going **above** the datasheet max corrupts conversions, so don't exceed it.
Hardware SPI honors this directly; software bit-bang is much slower and ignores
it — use hardware SPI when you care about speed. In practice the ceiling on
`get_readings` rate is usually Python/SPI per-call overhead, not the clock, so
the bigger lever for *clean* data is oversampling below.

### 2. `oversampling` — trade samples for resolution & lower noise
The driver takes `oversampling` readings per channel and averages them.
Averaging uncorrelated noise raises the effective number of bits (ENOB) by
about `0.5 × log2(N)` and cuts RMS noise by `√N`:

| `oversampling` | extra bits | effective resolution | per-reading cost |
|---|---|---|---|
| 1   | +0 | 10.0 bits | 1× (default) |
| 4   | +1 | 11.0 bits | 4× slower |
| 16  | +2 | 12.0 bits | 16× slower |
| 64  | +3 | 13.0 bits | 64× slower |
| 256 | +4 | 14.0 bits | 256× slower |

Each reading does N conversions, so your achievable `get_readings` rate drops by
~N — pick the smallest N that gets you to the noise floor you need. Oversampling
only helps when there's at least ~1 LSB of noise/dither on the signal; on a
perfectly clean, steady DC input it just returns the same number. With
`oversampling > 1`, `channel_N_raw` becomes a float (e.g. `512.375`) because the
average carries sub-LSB information.

**Rule of thumb:** want maximum speed → `oversampling: 1`, raise `spi_max_speed_hz`.
Want maximum stability → bump `oversampling` (16–64 is a good start for a noisy
load-cell/INA amp signal).

---

## Publish + use (registry workflow)

All commands run from inside this module folder. First time only:

```bash
viam login
viam module update --module meta.json        # register the module + visibility
```

Build for arm64 in Viam's cloud and publish a version:

```bash
viam module build start --version 0.1.0
viam module build logs --id <ID_IT_PRINTS> --wait
viam module versions list yao-chen:mcp3008-sensor   # confirm linux/arm64
```

> `meta.json` targets `linux/arm64` and the entrypoint is `dist/main` (a
> PyInstaller binary), so the machine needs no Python/venv at runtime. Build in
> the cloud (or via the `git tag v0.1.0` → GitHub Actions path in
> `.github/workflows/deploy.yml`) — don't `viam module upload` a Mac-built
> binary.

Then add it to a machine (**+ Add → search `mcp3008`**, or paste the config):

```json
{
  "modules": [
    { "type": "registry", "name": "mcp3008-sensor", "module_id": "yao-chen:mcp3008-sensor", "version": "0.1.0" }
  ],
  "components": [
    {
      "name": "adc",
      "api": "rdk:component:sensor",
      "model": "yao-chen:mcp3008-sensor:mcp3008",
      "attributes": { "active_channels": [0, 1], "vref_voltage": 3.3 }
    }
  ]
}
```

To ship an update: bump `--version`, rebuild, and bump the version in the machine
config (or use `"latest"`).

> Only **one** component should own the physical ADC. If you also have an older
> local module configured for the same SPI device, remove it — two processes
> driving the same chip will fight and produce wrong readings.

---

## Dev hot-reload (optional)

```bash
viam module reload --part-id <PART_ID>   # build on the Pi + hot-swap, no restart
viam machines part logs --tail
```

## Local smoke test (on the Pi)

```bash
./setup.sh
venv/bin/python src/main.py
```
