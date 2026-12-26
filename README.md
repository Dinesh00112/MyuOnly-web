# Music Player (web)

A small music player that runs on your own computer and plays the audio of YouTube songs in your browser.

**Before you use it:** it gets audio from YouTube without ads, which is against YouTube's Terms of Service. It can stop
working at any time. It is for personal use, and the music belongs to its owners.

## Run it

You need Python 3.10 or newer.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
.venv/bin/python server.py
```

Then open http://127.0.0.1:8770. Add `--lan` to let other devices on your home network use it. There is no password, so
only do this on a network you trust, and never forward the port to the internet.

GitHub Pages cannot run this: the page needs `server.py`.

## What it does

Search songs and films, playlists, liked songs, lyrics, gestures, a sleep timer, automatic sound quality, offline
downloads, six colours, and light and dark themes.

With `--lan`, phones can play 3 songs and are then asked to install the Android app. Put its file next to `server.py`
as `MusicPlayer.apk`. This is a reminder, not a lock.

## Licence

GPL-3.0
