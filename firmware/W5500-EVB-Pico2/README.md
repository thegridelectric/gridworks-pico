# W5500-EVB-Pico2 MicroPython Firmware

Custom MicroPython firmware for the Wiznet W5500-EVB-Pico2 board (RP2350-based) with integrated Ethernet support.
You will need a usbc - usbc data chord.

## Quick Start

All from a terminal, with a USB-C data cable. `picotool` is in the
one-time laptop setup in the repo README.

1. `cd` to this directory in an up-to-date checkout.
2. Hold BOOTSEL (the button closer to the USB-C) while plugging the Pico2
   into USB.
3. Confirm the drive appeared: `ls /Volumes` shows `RP2350`.
4. Load the image:

   ```
   picotool load Wiz-Pico2_2aaf30.uf2
   ```

5. Unplug and plug back in, then check the banner names this board:

   ```
   mpremote connect auto exec "import os; print(os.uname().machine)"
   ```

   prints `W5500-EVB-Pico2 with RP2350`. A stock Pico 2 or Pico 2 W image
   boots on this board, since the chip is the same, and has no `WIZNET5K`.

The pico is now ready for `scripts/provision.py` (repo README, "Loading
GridWorks firmware"), which installs `requests` and `urequests` itself.

## Features

 - MicroPython v1.27.0-preview.85 (build 2aaf309)
 - Network module with WIZNET5K support
 - Pre-configured for W5500-EVB-Pico2 hardware
 - 20MHz SPI for optimal Ethernet performance

## Usage

```
import network
import urequests
from machine import Pin, SPI

# Option 1: Use default pins (if board detection works)
nic = network.WIZNET5K()

# Option 2: Explicit configuration
spi = SPI(0, baudrate=20_000_000, sck=Pin(18), mosi=Pin(19), miso=Pin(16))
nic = network.WIZNET5K(spi, Pin(17), Pin(20))  # spi, cs, rst

# Activate and configure
nic.active(True)
nic.ifconfig('dhcp')  
```

## Building From Source

### Prerequisites
ARM GNU Toolchain, CMake 3.13+, Python 3.8+, Git

For a mac:
1. Command line tools (for make, etc)
```
xcode-select --install
```
2. CMake + ARM embedded compiler

```
brew install cmake
brew install --cask gcc-arm-embedded
```

Verify:
```
cmake --version   # if this errors, do: brew install cmake
arm-none-eabi-gcc --version  # if this errors, do: brew install arm-none-eabi-gcc
make --version
python --version
picotool version
```
### Build Instructions

1. Clone MicroPython and prepare environment

```
git clone --recurse-submodules https://github.com/micropython/micropython.git
cd micropython
make -C mpy-cross
make -C ports/rp2 submodules BOARD=RPI_PICO2
```

2. Create board configuration

```
cd ports/rp2/boards
cp RPI_PICO2 W5500_EVB_PICO2
```

Replace the following files with the versions in this `board_config` folder:
1. `ports/rp2/boards/W5500_EVB_PICO2/mpconfigboard.cmake`
2. `ports/rp2/boards/W5500_EVB_PICO2/mpconfigboard.h`
3. `extmod/network_wiznet5k.c`
4. `ports/rp2/CMakeLists.txt`

3. Build the firmware

Go to the `ports/rp2/boards` directory

```
rm -rf build-W5500_EVB_PICO2
make BOARD=W5500_EVB_PICO2 clean
make BOARD=W5500_EVB_PICO2 submodules
make BOARD=W5500_EVB_PICO2 -j8
```
The firmware will be at `build-W5500_EVB_PICO2/firmware.uf2`

### Differences from Standard Pico2 Build
 - Network module enabled
 - WIZNET5K driver included
 - Default pins for W5500
 - Optimized SPI speed (20 MHz)
