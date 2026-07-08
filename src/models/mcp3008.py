"""
MCP3008 ADC — Viam Sensor Model
=================================
10-bit, 8-channel ADC connected via SPI to a Raspberry Pi 5.

Supported SPI modes
--------------------
  Hardware SPI (default):
    Uses the spidev kernel driver at /dev/spidev<bus>.<device>.
    Fastest and most reliable.

  Software SPI (bit-bang):
    Uses lgpio for direct GPIO control.
    Useful when hardware SPI pins are taken by something else.

Wiring reference (hardware SPI, default)
-----------------------------------------
  MCP3008 VDD    → Pi 3.3V (Pin 1)
  MCP3008 VREF   → Pi 3.3V (Pin 1)
  MCP3008 AGND   → Pi GND  (Pin 6)
  MCP3008 CLK    → Pi BCM11 / SCLK (Pin 23)
  MCP3008 DOUT   → Pi BCM9  / MISO (Pin 21)
  MCP3008 DIN    → Pi BCM10 / MOSI (Pin 19)
  MCP3008 CS/SHDN→ Pi BCM8  / CE0  (Pin 24)
  MCP3008 DGND   → Pi GND  (Pin 9)

  INA129 VOUT    → MCP3008 CH0 (analog voltage to digitize)

Readings returned by get_readings()
--------------------------------------
  "channel_0_raw":     number 0–1023   (10-bit count; a float average when
                                         oversampling > 1, else an int)
  "channel_0_voltage": float  0.0–Vref (calculated voltage)
  ... one pair for each channel listed in active_channels

  Plus three diagnostics every reading:
  "board_sample_rate_hz": float  ADC conversions/sec the Pi+MCP3008 achieved
                                  during this reading (channels × oversampling
                                  ÷ time spent reading). The hardware's rate.
  "viam_data_rate_hz":     float  current rate at which complete readings are
                                  delivered to viam-server (how fast Viam is
                                  *receiving* data right now): instantaneous
                                  1/Δt since the last delivery, no smoothing.
  "samples_per_reading":   int    channels × oversampling done this reading

Configuration attributes (set in app.viam CONFIGURE tab)
----------------------------------------------------------
  use_hardware_spi  bool   true (default) / false
  --- Hardware SPI ---
  spi_bus           int    SPI bus number, default 0
  spi_device        int    SPI device (CE number), default 0
  spi_max_speed_hz  int    Clock speed in Hz, default 1000000
  --- Software SPI (use_hardware_spi: false) ---
  clk_pin           int    BCM GPIO number for CLK
  din_pin           int    BCM GPIO number for DIN  (MOSI)
  dout_pin          int    BCM GPIO number for DOUT (MISO)
  cs_pin            int    BCM GPIO number for CS/SHDN
  gpio_chip         int    lgpio chip handle: 4 for RPi5, 0 for RPi4 (default 4)
  --- Common ---
  active_channels   list   Channels to read, e.g. [0,1,2]. Default: [0]
  vref_voltage      float  ADC reference voltage in volts. Default: 3.3
  oversampling      int    Samples averaged per channel per reading. Default 1.

Tuning sampling rate & resolution
----------------------------------
There are two independent knobs:

1. spi_max_speed_hz — raw conversion throughput.
   Each MCP3008 read is ~18 SPI clocks, so a faster clock = faster samples.
   Safe maximums (datasheet): ~1.35 MHz at VDD/VREF = 3.3 V, ~3.6 MHz at 5 V.
   Going above the datasheet max corrupts conversions. Hardware SPI honors this
   directly; software bit-bang is far slower and ignores it. To go faster, raise
   spi_max_speed_hz (e.g. 1350000 at 3.3 V) and prefer hardware SPI.

2. oversampling — trade samples for resolution / lower noise.
   The driver takes `oversampling` readings of each channel and averages them.
   Averaging uncorrelated noise improves the effective number of bits (ENOB) by
   ~0.5 * log2(N), i.e. every 4x of oversampling buys ~1 extra bit and halves
   RMS noise relative to a single sample:
        oversampling   extra bits   effective resolution
             1            +0              10.0 bits
             4            +1              11.0 bits
            16            +2              12.0 bits
            64            +3              13.0 bits
           256            +4              14.0 bits
   Cost: each reading does N conversions, so the per-reading time scales with N
   (and your achievable get_readings rate drops by ~N). Pick the smallest N that
   gives you the noise floor you need. Oversampling only helps when there is at
   least ~1 LSB of noise/dither on the signal; on a perfectly clean, steady DC
   input it just returns the same number.
"""

from __future__ import annotations

import math
import threading
import time
from typing import Any, ClassVar, Dict, Mapping, Optional, Sequence, Tuple

from typing_extensions import Self
from viam.components.sensor import Sensor
from viam.proto.app.robot import ComponentConfig
from viam.proto.common import Geometry, ResourceName
from viam.resource.base import ResourceBase
from viam.resource.easy_resource import EasyResource
from viam.resource.types import Model, ModelFamily
from viam.utils import SensorReading, ValueTypes


# ── Constants ──────────────────────────────────────────────────────────────────

ADC_MAX          = 1023.0    # 10-bit ADC: 2^10 - 1
DEFAULT_VREF     = 3.3       # Volts
DEFAULT_SPI_BUS  = 0
DEFAULT_SPI_DEV  = 0
DEFAULT_SPI_HZ   = 1_000_000  # 1 MHz (MCP3008 max at 3.3V is ~1.35 MHz)
DEFAULT_GPIO_CHIP = 4         # gpiochip4 on Raspberry Pi 5
DEFAULT_OVERSAMPLING = 1      # samples averaged per reading (1 = off)
MAX_OVERSAMPLING     = 4096   # guardrail: above this a reading gets very slow


# ── Software SPI (bit-bang via lgpio — works on RPi 5) ─────────────────────────

class _SoftwareSPI:
    """
    Pure-Python bit-banged SPI using lgpio.
    Slower than hardware SPI but works on any 4 GPIO pins.
    """

    def __init__(self, clk: int, din: int, dout: int, cs: int, chip: int):
        try:
            import lgpio as lg
        except ImportError as exc:
            raise ImportError(
                "lgpio not installed. Run: pip install lgpio"
            ) from exc
        self._lg   = lg
        self._h    = lg.gpiochip_open(chip)
        self._clk  = clk
        self._din  = din    # MOSI — data INTO the MCP3008
        self._dout = dout   # MISO — data OUT of the MCP3008
        self._cs   = cs
        # Bit-bang is a long multi-step GPIO sequence; serialize it so two
        # concurrent reads can't interleave their clock/CS toggling.
        self._lock = threading.Lock()
        lg.gpio_claim_output(self._h, clk,  0)
        lg.gpio_claim_output(self._h, din,  0)
        lg.gpio_claim_output(self._h, cs,   1)  # CS high = deselected
        lg.gpio_claim_input(self._h,  dout)

    def read_channel(self, channel: int) -> int:
        """Return 10-bit ADC value (0–1023) for the given channel (0–7)."""
        lg = self._lg
        with self._lock:
            lg.gpio_write(self._h, self._cs, 0)   # Assert CS (active low)

            # MCP3008 framing: 1 start bit + SGL/DIFF bit + 3 channel bits
            # then a null bit, then 10 data bits come back
            command = 0b11000 | channel            # start=1, SGL=1, channel[2:0]
            for bit_pos in range(4, -1, -1):
                lg.gpio_write(self._h, self._din, (command >> bit_pos) & 1)
                lg.gpio_write(self._h, self._clk, 1)
                lg.gpio_write(self._h, self._clk, 0)

            # Read 12 bits (null bit + 10 data bits + 1 extra for safety)
            result = 0
            for _ in range(12):
                lg.gpio_write(self._h, self._clk, 1)
                result = (result << 1) | lg.gpio_read(self._h, self._dout)
                lg.gpio_write(self._h, self._clk, 0)

            lg.gpio_write(self._h, self._cs, 1)   # Deassert CS
        return (result >> 1) & 0x3FF           # Trim to 10 bits

    def close(self):
        try:
            self._lg.gpiochip_close(self._h)
        except Exception:
            pass


# ── Hardware SPI (via spidev kernel driver) ─────────────────────────────────────

class _HardwareSPI:
    """
    Hardware SPI through the Linux spidev driver.
    Requires SPI enabled on the Pi: sudo raspi-config → Interface Options → SPI.
    """

    def __init__(self, bus: int, device: int, max_speed_hz: int):
        try:
            import spidev
        except ImportError as exc:
            raise ImportError(
                "spidev not installed. Run: pip install spidev"
            ) from exc
        self._spi = spidev.SpiDev()
        self._spi.open(bus, device)
        self._spi.max_speed_hz = max_speed_hz
        self._spi.mode = 0b00   # SPI mode 0 (CPOL=0, CPHA=0)
        # Serialize transactions so concurrent get_readings calls (live view +
        # data capture, etc.) can't interleave on the shared SPI device.
        self._lock = threading.Lock()

    def read_channel(self, channel: int) -> int:
        """
        Return 10-bit ADC value (0–1023) for the given channel (0–7).

        SPI transaction (3 bytes):
          Byte 0: 0x01             — start bit
          Byte 1: 0x80 | (ch << 4) — single-ended mode + channel select
          Byte 2: 0x00             — don't care; clocks out the result

        Response:
          Byte 1 bits [1:0] = ADC bits [9:8]
          Byte 2            = ADC bits [7:0]
        """
        if not (0 <= channel <= 7):
            raise ValueError(f"channel must be 0–7, got {channel}")
        with self._lock:
            resp = self._spi.xfer2([0x01, 0x80 | (channel << 4), 0x00])
        return ((resp[1] & 0x03) << 8) | resp[2]

    def close(self):
        try:
            self._spi.close()
        except Exception:
            pass


# ── Viam Sensor Model ───────────────────────────────────────────────────────────

class MCP3008(Sensor, EasyResource):
    """
    Viam sensor model for the MCP3008 10-bit 8-channel ADC.

    Registry model triple:  yao-chen:mcp3008-sensor:mcp3008
    """

    MODEL: ClassVar[Model] = Model(
        ModelFamily("yao-chen", "mcp3008-sensor"), "mcp3008"
    )

    # These are set during `new()` and used in `get_readings()`
    _spi: _HardwareSPI | _SoftwareSPI | None
    _active_channels: list[int]
    _vref: float
    _oversampling: int
    _last_delivery_ts: Optional[float]   # perf_counter() of the previous delivery

    # ── Config validation (called before new()) ─────────────────────────────

    @classmethod
    def validate_config(
        cls, config: ComponentConfig
    ) -> Tuple[Sequence[str], Sequence[str]]:
        """
        Viam calls this before creating the resource.
        Raise an exception with a clear message if any config value is wrong.
        Return (required_deps, optional_deps) — empty for this sensor.
        """
        fields = config.attributes.fields

        # Determine SPI mode
        use_hw_field = fields.get("use_hardware_spi")
        use_hw = (use_hw_field is None) or use_hw_field.bool_value  # default True

        if not use_hw:
            # Software SPI requires explicit pin numbers
            for pin_name in ("clk_pin", "din_pin", "dout_pin", "cs_pin"):
                if pin_name not in fields:
                    raise ValueError(
                        f"'{pin_name}' is required when use_hardware_spi is false. "
                        f"Set it to the BCM GPIO number (e.g. 11 for BCM11)."
                    )
                pin_val = int(fields[pin_name].number_value)
                if not (0 <= pin_val <= 40):
                    raise ValueError(
                        f"'{pin_name}' must be a BCM GPIO number 0–40, got {pin_val}"
                    )

        # Validate active_channels list
        if "active_channels" in fields:
            for v in fields["active_channels"].list_value.values:
                ch = int(v.number_value)
                if not (0 <= ch <= 7):
                    raise ValueError(
                        f"Each value in 'active_channels' must be 0–7, got {ch}. "
                        f"The MCP3008 has channels 0 through 7."
                    )

        # Validate Vref
        if "vref_voltage" in fields:
            vref = fields["vref_voltage"].number_value
            if not (1.0 <= vref <= 5.5):
                raise ValueError(
                    f"'vref_voltage' must be between 1.0 and 5.5 V, got {vref}. "
                    f"Typical values: 3.3 (default) or 5.0."
                )

        # Validate oversampling
        if "oversampling" in fields:
            n = int(fields["oversampling"].number_value)
            if not (1 <= n <= MAX_OVERSAMPLING):
                raise ValueError(
                    f"'oversampling' must be between 1 and {MAX_OVERSAMPLING}, got {n}. "
                    f"1 = no oversampling; 4x oversampling adds ~1 effective bit."
                )

        return [], []  # No component dependencies

    # ── Constructor ─────────────────────────────────────────────────────────────

    @classmethod
    def new(
        cls,
        config: ComponentConfig,
        dependencies: Mapping[ResourceName, ResourceBase],
    ) -> Self:
        """
        Called by viam-server when the component is created or reconfigured.
        Reads the config, opens the SPI interface, and returns a ready instance.
        """
        sensor = super().new(config, dependencies)
        fields = config.attributes.fields

        # ── Read common settings ──────────────────────────────────────────────
        sensor._vref = (
            fields["vref_voltage"].number_value
            if "vref_voltage" in fields
            else DEFAULT_VREF
        )

        sensor._oversampling = (
            max(1, int(fields["oversampling"].number_value))
            if "oversampling" in fields
            else DEFAULT_OVERSAMPLING
        )
        sensor._last_delivery_ts = None

        if "active_channels" in fields:
            sensor._active_channels = sorted({
                int(v.number_value)
                for v in fields["active_channels"].list_value.values
            })
        else:
            sensor._active_channels = [0]  # Default: only CH0 (INA129)

        # ── Open SPI interface ────────────────────────────────────────────────
        use_hw_field = fields.get("use_hardware_spi")
        use_hw = (use_hw_field is None) or use_hw_field.bool_value

        if use_hw:
            bus    = int(fields["spi_bus"].number_value)    if "spi_bus"           in fields else DEFAULT_SPI_BUS
            device = int(fields["spi_device"].number_value) if "spi_device"        in fields else DEFAULT_SPI_DEV
            speed  = int(fields["spi_max_speed_hz"].number_value) if "spi_max_speed_hz" in fields else DEFAULT_SPI_HZ
            sensor._spi = _HardwareSPI(bus, device, speed)
            sensor.logger.info(
                "MCP3008: hardware SPI opened — /dev/spidev%d.%d at %d Hz",
                bus, device, speed,
            )
        else:
            clk  = int(fields["clk_pin"].number_value)
            din  = int(fields["din_pin"].number_value)
            dout = int(fields["dout_pin"].number_value)
            cs   = int(fields["cs_pin"].number_value)
            chip = int(fields["gpio_chip"].number_value) if "gpio_chip" in fields else DEFAULT_GPIO_CHIP
            sensor._spi = _SoftwareSPI(clk, din, dout, cs, chip)
            sensor.logger.info(
                "MCP3008: software SPI — CLK=BCM%d DIN=BCM%d DOUT=BCM%d CS=BCM%d chip=%d",
                clk, din, dout, cs, chip,
            )

        eff_bits = 10.0 + 0.5 * math.log2(sensor._oversampling)
        sensor.logger.info(
            "MCP3008 ready — active channels: %s  Vref: %.2fV  "
            "oversampling: %dx (~%.1f effective bits)",
            sensor._active_channels,
            sensor._vref,
            sensor._oversampling,
            eff_bits,
        )
        return sensor

    # ── GetReadings ──────────────────────────────────────────────────────────────

    async def get_readings(
        self,
        *,
        extra: Optional[Mapping[str, Any]] = None,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> Mapping[str, SensorReading]:
        """
        Called by viam-server on every data-capture tick and whenever a
        client calls GetReadings.

        Returns one pair of keys per active channel:
          "channel_N_raw"      — int, 10-bit count 0–1023
          "channel_N_voltage"  — float, calculated voltage = (raw/1023) × Vref

        Example with active_channels=[0,1] and Vref=3.3V:
          {
            "channel_0_raw":     512,
            "channel_0_voltage": 1.6514,
            "channel_1_raw":     0,
            "channel_1_voltage": 0.0
          }
        """
        if self._spi is None:
            raise RuntimeError("SPI interface not initialized")

        results: dict[str, SensorReading] = {}
        n = self._oversampling

        # Board sample rate: actual ADC conversions/sec achieved over SPI during
        # this reading. We time only the conversion work (channels × oversampling).
        conversions = 0
        read_start = time.perf_counter()
        for ch in self._active_channels:
            try:
                if n == 1:
                    raw_val: float = self._spi.read_channel(ch)
                    conversions += 1
                    raw_out: float = int(raw_val)
                else:
                    # Average N conversions. Averaging uncorrelated noise raises
                    # effective resolution by ~0.5*log2(N), and the mean carries
                    # sub-LSB information, so we report it as a float.
                    total = 0
                    for _ in range(n):
                        total += self._spi.read_channel(ch)
                        conversions += 1
                    raw_val = total / n
                    raw_out = round(raw_val, 3)
                voltage = round((raw_val / ADC_MAX) * self._vref, 6)
                results[f"channel_{ch}_raw"]     = raw_out
                results[f"channel_{ch}_voltage"] = voltage
                self.logger.debug(
                    "CH%d: raw=%s  voltage=%.6fV (avg of %d)", ch, raw_out, voltage, n
                )
            except Exception as exc:
                self.logger.error("Failed to read channel %d: %s", ch, exc)
                results[f"channel_{ch}_raw"]     = -1
                results[f"channel_{ch}_voltage"] = -1.0
        read_elapsed = time.perf_counter() - read_start

        board_rate = round(conversions / read_elapsed, 1) if (read_elapsed > 0 and conversions) else 0.0

        # Viam data rate: how fast viam-server is currently getting data —
        # the instantaneous rate from the gap since the last delivery (1/Δt),
        # measured at delivery time. No smoothing, so it reflects the current
        # poll rate immediately.
        now = time.perf_counter()
        if self._last_delivery_ts is not None:
            interval = now - self._last_delivery_ts
            viam_rate = round(1.0 / interval, 3) if interval > 0 else 0.0
        else:
            viam_rate = 0.0   # first delivery — no interval yet
        self._last_delivery_ts = now

        # Diagnostics, returned alongside the channel readings.
        results["board_sample_rate_hz"] = board_rate   # ADC conversions/sec the Pi achieved
        results["viam_data_rate_hz"]    = viam_rate     # readings/sec actually delivered to viam-server
        results["samples_per_reading"]  = conversions   # channels × oversampling

        return results

    # ── do_command — optional manual read ────────────────────────────────────────

    async def do_command(
        self,
        command: Mapping[str, ValueTypes],
        *,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> Mapping[str, ValueTypes]:
        """
        Accepts {"read_channel": N} to read a single channel on demand.
        Useful for quick testing from the app.viam Test tab.

        Example: send {"read_channel": 2} → returns {"channel": 2, "raw": 511, "voltage": 1.648}
        """
        if "read_channel" in command:
            ch = int(command["read_channel"])
            if not (0 <= ch <= 7):
                return {"error": "channel must be 0–7"}
            raw     = self._spi.read_channel(ch)
            voltage = round((raw / ADC_MAX) * self._vref, 4)
            return {"channel": ch, "raw": raw, "voltage": voltage}
        raise NotImplementedError("Supported commands: {'read_channel': 0-7}")

    # ── Lifecycle ─────────────────────────────────────────────────────────────────

    async def close(self) -> None:
        """Called by viam-server when the component is removed or reconfigured."""
        if self._spi is not None:
            try:
                self._spi.close()
                self.logger.info("MCP3008: SPI interface closed cleanly")
            except Exception as exc:
                self.logger.warning("MCP3008: error closing SPI: %s", exc)
            self._spi = None

    async def get_geometries(
        self,
        *,
        extra: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Sequence[Geometry]:
        raise NotImplementedError()
