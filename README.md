# Pyrite firmware examples

Run Zephyr firmware against simulated Ethernet devices, drive a BLE peripheral from a phone app, or test how your own firmware handles a faulty sensor.

| Try | Start here |
| --- | --- |
| Industrial Ethernet | [EtherCAT on the NXP S32K344](s32k344/ethercat/) · [Zephyr UDP echo](s32k344/udp-echo/) |
| ESP32 Bluetooth | [ESP Open Radio phone demo](https://github.com/simantic-dev/esp-open-radio/tree/main/tools/phone) · [BLE central and Python client](peers/ble/) |
| Sensor faults | [SPI IMU](peers/spi/) · [I²C sensors](peers/i2c/) · [UART GPS and RC](peers/uart/) |
| Vehicle and board I/O | [CAN](peers/can/) · [Ethernet](peers/eth/) · [WS2812 LEDs](peers/led/) |

## Run EtherCAT without a board

The S32K344 runs SOEM on Zephyr. It discovers three simulated EtherCAT devices, brings them into operation and checks the data they return.

You need [Pyrite](https://simantic.com/docs#installation-options) (`sim` 0.10.11 or newer), a Zephyr workspace with `west` on your PATH, `ZEPHYR_BASE` set and the Zephyr SDK installed. The build downloads SOEM v1.4.0.

```sh
git clone https://github.com/simantic-dev/examples.git
cd examples
s32k344/ethercat/build.sh
sim run --scenario s32k344/ethercat/scenario.yaml --ascii
```

Look for `ecat: RESULT: PASS`. Then try [dropping frames or holding a device in SAFEOP](s32k344/README.md#try-a-failure) and rerun the simulation. Open `s32k344/ethercat/ethercat.pcap` in Wireshark to inspect the exchange.

## Try a sensor fault with Python alone

From the repository root, run the two SPI tests. They check how the simulated IMU answers a device ID read and what happens when its FIFO reports data but returns empty packets. These tests exercise the Python device without booting firmware.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -v tests/test_peer_mocks.py -k icm42688
```

## Test your own firmware

In [the SPI scenario](peers/spi/scenario.yaml), set both machines to your firmware ELF, MCU, SPI bus and chip-select pin. One machine talks to the [working IMU](peers/spi/good_icm42688.py) and the other to the [faulty IMU](peers/spi/faulty_icm42688.py). Compare how your driver handles each response.

```sh
cd peers/spi
sim run --scenario scenario.yaml --timeout 12
```

[All devices and fault modes](peers/README.md) · [Write a Python peer](https://simantic.com/docs#python-peers) · [Configure a scenario](https://simantic.com/docs#scenarios)

Run `python -m pytest tests` from the root for the full suite. The [firmware integration tests](tests/test_peers.py) also need the `simantic` Python package and `FIRMWARE` pointing to a compatible MAVLink ELF.
