# μOnly (myuonly) for the web

**μOnly** means music only, with no ads. A small music player that runs on your own computer and plays in your browser. It plays sound only, with no video.

> **Please read first.** The app gets audio from YouTube without ads. That is against YouTube's Terms of Service, so it
> can stop working at any time. It is meant for personal use. All music belongs to its owners.

## Features

- **Search** songs and films. A film opens as an album and plays through in order before similar songs follow.
- **Library:** playlists, liked songs, history, a queue you can reorder, offline downloads.
- **Player:** lyrics, touch gestures, sleep timer, shuffle and repeat, automatic sound quality.
- **Looks:** light and dark themes, six colours or your own, matching logo, beat lights.

## Requirements

Python 3.10 or newer and a current browser.

## Quick start

On Linux:

```bash
./start.sh
```

Or set it up by hand:

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
.venv/bin/python server.py
```

Then open http://127.0.0.1:8770.

## Use it from other devices

Start it with `--lan`, then open `http://<your computer's address>:8770` on the same home network.

```bash
.venv/bin/python server.py --lan
```

- There is no password. Use this only on a network you trust.
- Never forward this port (8770) to the internet. See below for a guarded way.
- Phones can play 3 songs and are then asked to install the Android app. Put its file beside `server.py` as
  `MusicPlayer.apk`. This is a reminder, not a lock.

## Run it on a spare Android phone

In [Termux](https://termux.dev), with this folder on the phone:

```bash
pkg install python nodejs-lts cloudflared && python -m venv .venv && .venv/bin/pip install -r requirements.txt
```

```bash
bash start-phone.sh
```

It opens a Cloudflare tunnel to port 8771, where every visitor must enter the access code kept in `.access-code`. Share the
code only with people you know. Visitors cannot see or change the downloads. The address is in `.tunnel.log` and changes at
each start. For a fixed one, make a named Cloudflare tunnel to `http://127.0.0.1:8771` and put its token in `.tunnel-token`.

GitHub Pages cannot host this, because the page needs `server.py`.

## Your data

Playlists and settings stay in your browser. Downloads and caches stay beside `server.py`.

## When songs stop playing

```bash
./start.sh --update
```

## Contributing and licence

See [CONTRIBUTING.md](CONTRIBUTING.md). Licensed under [GPL-3.0](LICENSE).
