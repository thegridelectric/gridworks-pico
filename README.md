# gridworks-pico

GridWorks micropython code for sensors/actuators running on some variant of the Raspberry Pi RP2040 (Pico) or RP2350 (Pico2) MicroController Units.

## Configuring a new Pico

### 1. Loading Micropython and packages

**Load Micropython**
In all cases, we use the `Thonny` IDE to do the 
- **Wiznet W5500-EVB-Pico2** (built on RP2350)
  - Follow instructions at [firmware/W5500-EVB-Pico2/README.md](firmware/W5500-EVB-Pico2/README.md)
- **Wiznet W5500-EVB-Pico** 
  - Press and hold the bootsel button (**closest to edge of board**)
  - Plug in the Pico to a computer and open Thonny
  - Click the bottom right menu bar, and click "Install Micropython..."
  - Keep MicroPython family as `RP2`
  - From `variant` select `Wiznet *  W5500-EVB-Pico` (bottom of the list)
  - Click Install
- **Wifi Pico** 
  - Plug in the Pico to a computer and open Thonny
  - Select from the Thonny dropdown menus: "Raspberry Pi - Pico W / Pico WH"




**Add urequests** 
In Thonny, click on `Tools/Manage Packages`. Search and load the urequests package


### 2. Loading GridWorks firmware
- Create a new file
- Copy and paste the content of the provided `provisioner.py` in that new file
- Run the file and answer the prompts in Thonny's shell
- Add this Pico to the [device registry](https://docs.google.com/spreadsheets/d/1ciNYkqTFreuF7spXqfPVz5j4dWS9rPG2Zydkkh57mLI/edit?pli=1&gid=167548878#gid=167548878)

### Testing the code
- Option 1: 
  - Unplug the Pico from the computer
  - Plug the Pico to a new power source
- Option 2:
  - Hit the stop button
  - Close all open windows
  - Open `main.py` and run it
- In both cases, the Pico should show up in the `api` tmux session and communicate its parameters


## Reed flow meter on a Gw101

`flow_reed/flow_reed_main.py` runs a two-wire reed flow meter on a Gw101
board. The Gw101 flow terminal block J5 is 3.3 V, GND and signal (GP22);
the reed contact goes across GND and signal and the 3.3 V terminal stays
empty, since the firmware's internal pull-up lets the contact pull the
pin low. Load it by hand in Thonny (`main.py`, `app_config.json`,
`comms_config.json`); it is not in `provisioner.py`. It serves the reed
meters already installed in the field.
