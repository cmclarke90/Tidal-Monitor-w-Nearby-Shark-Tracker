# PyPortal Tide & Shark Tracker

A live dashboard running entirely on an [Adafruit PyPortal](https://www.adafruit.com/product/4116) — a 320x240 touchscreen with 192KB of RAM and no operating system — showing real-time NOAA tide predictions for Myrtle Beach, SC, and the nearest currently-tracked shark from [OCEARCH](https://www.ocearch.org/)'s satellite tagging program. A touch button on the side switches between the two.

Built as a gift for my uncle, who lives on the coast and is, in no particular order, obsessed with tides and sharks.

| Tide card | Shark card |
| --- | --- |
| ![Tide card showing Myrtle Beach, SC low tide at 6:44pm and high tide Wednesday at 12:51am](images/tide-card.jpg) | ![Shark card showing nearest shark Jason, a white shark, 96 miles away, last ping 105 days ago](images/shark-card.jpg) |

## Features

- **Tide card** — next high and low tide for any NOAA station, automatically reordered so whichever is coming up sooner is shown first, with a rising/falling indicator and correct EDT/EST handling year-round
- **Shark card** — nearest actively-tracked shark to a home location, refreshed daily
- **Touch toggle** — switch cards by tapping the PyPortal's resistive touchscreen
- Runs unattended: wifi reconnect handling, co-processor recovery from network hiccups, retry/backoff on every external call

## How it works

```mermaid
flowchart LR
    NOAA["NOAA Tides API\n(RSA cert)"] -->|HTTPS| Portal[PyPortal]

    Mapotic["OCEARCH / Mapotic feed\n(ECDSA cert)"] -.->|"TLS handshake fails\non this hardware"| Portal
    Mapotic -->|HTTPS| Action["GitHub Action\n(scheduled daily)"]
    Action -->|"filtered JSON\n(nearest 5 sharks)"| Raw["raw.githubusercontent.com\n(RSA cert)"]
    Raw -->|HTTPS| Portal

    Portal --> Screen["320x240 touchscreen"]
```

The tide card talks to NOAA directly. The shark card can't — see below — so a small [scheduled GitHub Action](https://github.com/cmclarke90/Shark_tracker) fetches the full OCEARCH feed, filters and computes distances server-side, and republishes a tiny JSON file the PyPortal can actually reach.

## Engineering notes

A few of the more interesting problems this project ran into, since the fun part of a project like this is usually the debugging, not the happy path.

### NOAA's `date=today&range=X` silently ignores `range`

The tide card would go blank (`--:--`) every day right after the last high or low tide passed, instead of showing tomorrow's. Root cause, found by testing the exact request URL live against NOAA's API: `date=today` returns exactly one calendar day — midnight to midnight — no matter what `range` is set to. Fixed by switching to explicit `begin_date`/`end_date`, which returns a proper multi-day window.

### A TLS certificate the hardware can't negotiate

The shark feed (served via Mapotic, behind Cloudflare) reliably timed out with `ESP32 not responding`, even after retries, resets, and ruling out memory and timing issues. Inspecting the actual certificate chain (`openssl s_client`) showed why: Mapotic serves an **ECDSA** certificate, while NOAA and Adafruit IO — both of which work fine on this same board — use plain **RSA** certificates. The PyPortal's ESP32 co-processor runs a constrained embedded TLS stack that can't complete a handshake with EC-only servers. Not fixable in application code — worked around by moving the fetch to a GitHub Action and serving the result from `raw.githubusercontent.com`, confirmed RSA, the same certificate family as the hosts that already worked.

### Fitting a 439KB API response in 192KB of RAM

Early on, the shark feed was fetched directly on-device. The raw JSON is ~439KB; the board has 192KB of RAM total. `adafruit_requests`' normal `.json()` buffers the entire response, so that was never going to work. Built a small hand-rolled streaming scanner that tracks JSON brace depth (respecting quoted strings) to pull out one shark record at a time from the response stream, discarding each one after checking it, so peak memory use stays bounded regardless of the feed's total size. Verified correct against the real feed by comparing its output to a full in-memory parse before ever touching hardware. (This code is no longer in the critical path after the TLS finding above moved filtering server-side, but the technique was sound.)

### A shared SPI bus bug between the SD card and the wifi co-processor

The SD card and the ESP32 co-processor share one physical SPI bus. Interleaving SD writes with ESP32 network reads — which the streaming approach above was doing, a chunk at a time — turned out to be a documented bad combination: the SD driver doesn't cleanly release the bus afterward, which can leave the co-processor unresponsive. Fixed by restructuring the fetch so the SD card is only ever touched after the network connection is fully closed, never while it's live. (The SD cache was later removed entirely — the display now needs no SD card.)

### Self-sizing layout

The display layout computes font scale from the actual screen dimensions and font metrics at boot, rather than hardcoded pixel values — so the "how big can the tide time render before it clips" question is answered once, dynamically, and both cards share the same sizing logic.

## Hardware

- [Adafruit PyPortal](https://www.adafruit.com/product/4116) — SAMD51 microcontroller + ESP32 wifi co-processor, 320x240 resistive touchscreen
- [Adafruit PyPortal Desktop Stand Enclosure Kit](https://www.adafruit.com/product/4146) — laser-cut acrylic case and stand

## Getting started

1. Flash [CircuitPython](https://circuitpython.org/board/pyportal/) onto the board.
2. Install the required libraries from the [Adafruit CircuitPython Bundle](https://circuitpython.org/libraries) into `lib/`:
   - `adafruit_connection_manager`
   - `adafruit_ntp`
   - `adafruit_requests`
   - `adafruit_esp32spi` (and its `adafruit_bus_device` dependency)
   - `adafruit_display_text`
   - `adafruit_touchscreen` — included in this repo's `lib/` as plain source rather than compiled bytecode, so it isn't tied to a specific CircuitPython bytecode version
3. Copy `code.py` to the board.
4. Copy `settings.toml.example` to `settings.toml` and fill in your wifi credentials and (optionally) a NOAA station ID.
5. To enable the shark card, deploy the [companion relay](https://github.com/cmclarke90/Shark_tracker) to your own GitHub repo and set `SHARKS_URL` in `settings.toml` to its raw file URL. Leave it blank to run tide-only.

## Related

- [Shark_tracker](https://github.com/cmclarke90/Shark_tracker) — the scheduled GitHub Action that fetches and filters the shark data this project displays

## License

MIT — see [LICENSE](LICENSE).
