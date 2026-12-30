# Two-way communication

A two-way audio and video call between a PC and an embedded board, over TCP. The interface is a page in Chrome, Python is its backend.

![How it works](call-window.svg)

## Requirements

- Linux and Python 3.9 or newer, no Python package to install
- ffmpeg 5.1 or newer with libopus
- Chrome or Chromium
- draw.io desktop, only to redraw the schematic after editing it

## Call page

    ./call_window.py

This starts the backend and opens http://127.0.0.1:8766/, reachable from this PC only.
"Echo on this PC" runs a call without a board. Each pipeline can be switched off and on
during the call, which closes and reopens its connection.

The board listens on four TCP ports and the PC connects to them:

| Pipeline | Default port | Bytes |
| :--- | :--- | :--- |
| Sound to the board | 5001 | Ogg Opus, 48 kHz stereo, one 10 ms packet per page |
| Video to the board | 5002 | baseline JPEG frames, one after the other |
| Sound from the board | 5003 | raw PCM, 16 or 32 bits little endian, mono or stereo, no header |
| Video from the board | 5004 | JPEG frames, or raw RGB565 (little endian) / YUYV frames, no header |

The address, ports and formats are kept in `call_window.json`. The page writes it, and it
can be edited by hand (reload the page after). It is not part of the repository.

The schematic next to the settings is `call-window.drawio`, exported to
`call-window.svg` by draw.io when it changed. The page fills in the settings and greys
out the pipelines that are off, by cell id: keep the ids when editing the drawing.

## Tests

    ./call_window.py --selftest

## Performance

![Sound packets dropped and time between packets, before and after the timing fix](performance.svg)

Measured on a PC with a stand-in for the board, 640x480 at 15 fps. When the PC is busy, the
sound to the board now catches up instead of dropping packets: while more than 10 wait, they
leave about 6 ms apart instead of 10. Python takes 4 to 7 % of one core and 23 MiB.

## Status

Tested on a PC with the echo mode and with stand-ins for the board. Not yet run against
a real board.

## Author

Trung Hieu Le ([@hieule96](https://github.com/hieule96))
