"""Local audio-only YouTube player. Listens on this computer only (127.0.0.1).
With --lan it also answers other devices on the same home network, never the internet.
With --share it also opens a second door on port 8771 for a tunnel. Everyone coming through it needs the access code."""
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import yt_dlp

HOST, PORT = "127.0.0.1", 8770
SHARE_PORT = 8771  # only a tunnel program on this device should connect here
CODE = Path(__file__).with_name(".access-code")  # delete this file to get a new code, which signs everyone out
PAGE = Path(__file__).with_name("index.html")
CACHE = Path(__file__).with_name(".songs-cache.json")
CHUNK = 1024 * 1024
REUSE_SECONDS = 3 * 3600  # audio links stay valid for about 6 hours
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YDL = {"quiet": True, "no_warnings": True, "js_runtimes": {"node": {}, "deno": {}}, "socket_timeout": 15}
AUDIO = "bestaudio[ext=webm][protocol=https]/bestaudio[ext=m4a][protocol=https]/bestaudio[protocol=https]"
LEVELS = {"low": "worstaudio[ext=webm][protocol=https]/worstaudio[protocol=https]",
          "medium": "bestaudio[ext=webm][protocol=https][abr<=80]/" + AUDIO,
          "high": AUDIO}
SONGS = Path(__file__).with_name("songs")  # downloaded songs, which play without internet
KEPT = SONGS / "index.json"
MOST_KEPT = 500
APP = Path(__file__).with_name("MusicPlayer.apk")
FREE_SONGS = 3  # what a phone may play here before it has to use the app
SAME_SONG = 15 * 60  # seconds in which asking for the same song again is still the same play
DEVICES = Path(__file__).with_name(".devices.json")  # delete this file to give every phone its free songs again
PHONE = re.compile(r"Android|iPhone|iPad|iPod|Mobile")
devices_lock = threading.Lock()

pool = ThreadPoolExecutor(4)
streams = {}  # video id -> (future, started)
lock = threading.Lock()
speed = 0  # thousand bits a second lately received from YouTube, 0 when not yet known
kept_lock = threading.Lock()
songs_paused_until = 0  # set when YouTube says there were too many song searches
try:
    song_cache = {key: kept for key, kept in json.loads(CACHE.read_text()).items() if "page" in kept}
except (OSError, ValueError):
    song_cache = {}


def find_all(node, name):
    """Every value stored under this name, anywhere in YouTube's nested reply."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == name:
                yield value
            else:
                yield from find_all(value, name)
    elif isinstance(node, list):
        for value in node:
            yield from find_all(value, name)


def ask_music(endpoint, body):
    """YouTube Music, which has clean names, albums and square covers."""
    client = {"clientName": "WEB_REMIX", "clientVersion": time.strftime("1.%Y%m%d.01.00"), "hl": "en"}
    request = urllib.request.Request(
        f"https://music.youtube.com/youtubei/v1/{endpoint}?prettyPrint=false",
        json.dumps({"context": {"client": client}, **body}).encode(),
        {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0", "Origin": "https://music.youtube.com"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def read_songs(reply):
    songs = {}
    for item in find_all(reply, "musicResponsiveListItemRenderer"):
        columns = [column["musicResponsiveListItemFlexColumnRenderer"]["text"].get("runs", []) for column in item["flexColumns"]]
        texts = ["".join(run["text"] for run in runs) for runs in columns]
        video_id = item.get("playlistItemData", {}).get("videoId", "")
        fixed = [run["text"] for column in find_all(item.get("fixedColumns"), "runs") for run in column]  # albums keep the length here
        details = (texts[1].split(" • ") if len(texts) > 1 and texts[1] else []) + fixed
        if "GREY_OUT" in item.get("musicItemRendererDisplayPolicy", ""):
            continue  # listed but not playable
        if not VIDEO_ID.fullmatch(video_id) or not details or not re.fullmatch(r"[\d:]+", details[-1]):
            continue
        seconds = 0
        for part in details[-1].split(":"):
            seconds = seconds * 60 + int(part)
        covers = [cover["url"] for group in find_all(item.get("thumbnail"), "thumbnails") for cover in group]
        song = {"id": video_id, "title": texts[0], "channel": details[0] if len(details) > 1 else "", "duration": seconds, "art": covers[-1] if covers else ""}
        for run in (run for runs in columns for run in runs):
            for link in find_all(run, "browseId"):
                if link.startswith("MPREb"):
                    song["album"], song["albumId"] = run["text"], link
        songs.setdefault(video_id, song)
    return list(songs.values())


# Films. A song names its film in its title, as in 'Shararat (From "Dhurandhar")', or through its album.

FILM = re.compile(r"""[(\[](?:from|movie:?|film:?)\s+(?:the (?:movie|film) )?["“”']*([^"“”)\]]+)""", re.I)
ALBUM_END = re.compile(r"\s*[-–|]\s+|\s*[(\[]")
FILLER = set("song songs movie movies film films album all full audio video ost soundtrack jukebox of from hindi tamil telugu malayalam kannada punjabi english".split())


def plain(text):
    return " ".join(re.findall(r"\w+", text.lower()))


def without_notes(text):
    return plain(re.sub(r"[(\[].*", "", text)) or plain(text)


def film_of(song):
    tag = FILM.search(song["title"]) or FILM.search(song.get("album", ""))
    if tag:
        return tag[1].strip()
    album = ALBUM_END.split(song.get("album", ""))[0]
    # A single is named after its song, which says nothing about a film.
    return "" if without_notes(song.get("album", "")) == without_notes(song["title"]) else album.strip()


def nearly(a, b):
    """Whether two names differ by a few letters only, as with a spelling mistake."""
    a, b = a.replace(" ", ""), b.replace(" ", "")
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        last, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            last, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, last + (x != y))
    return row[-1] <= max(len(a), len(b)) // 4


def film_words(query):
    """What is left of a search without words such as "movie songs" and the year, as in "sita ramam 2022"."""
    words = [word for word in plain(query).split() if word not in FILLER]
    return " ".join([word for word in words if not re.fullmatch(r"(19|20)\d\d", word)] or words)


LANGUAGE = re.compile(r"[(\[][^)\]]*\b(hindi|tamil|telugu|malayalam|kannada|punjabi|english|marathi|bengali|gujarati|odia|assamese|bhojpuri)\b", re.I)
EDITION = re.compile(r"\b(deluxe|extended|background score|instrumental|remix|karaoke|jukebox)\b", re.I)
SCORE = re.compile("soundtrack|motion picture|score", re.I)


def read_runs(part):
    return "".join(run["text"] for run in (part or {}).get("runs", []))


def listed_albums(query):
    """Albums on YouTube Music's own list, which says who made them and when."""
    albums = []
    for item in find_all(ask_music("search", {"query": query, "params": "EgWKAQIYAWoKEAkQBRAKEAMQBA=="}), "musicResponsiveListItemRenderer"):  # albums only
        title, about = ([read_runs(column["musicResponsiveListItemFlexColumnRenderer"]["text"]) for column in item["flexColumns"]] + ["", ""])[:2]
        kind, _, rest = about.partition(" • ")
        by, _, year = rest.rpartition(" • ")
        link = next((link for link in find_all(item, "browseId") if link.startswith("MPREb")), None)
        covers = [cover["url"] for group in find_all(item.get("thumbnail"), "thumbnails") for cover in group]
        if link and kind in ("Album", "EP"):
            albums.append({"id": link, "title": title, "by": by, "year": year, "art": covers[-1] if covers else ""})
    return albums


def open_album(album):
    """The album with its songs, and its year when that was not known."""
    reply = ask_music("browse", {"browseId": album["id"]})
    head = next(iter(find_all(reply, "musicResponsiveHeaderRenderer")), {})
    year = re.search(r"\b(19|20)\d\d\b", read_runs(head.get("subtitle")))
    by = read_runs(head.get("straplineTextOne")) or album["by"]
    return {**album, "by": by, "year": year[0] if year else album["year"],
            "songs": [{**song, "art": song["art"] or album["art"], "channel": song["channel"] or by} for song in read_songs(reply)]}


def open_if_possible(album):
    """None for an album that cannot be opened. A refusal from YouTube still stops the search."""
    try:
        opened = open_album(album)
    except urllib.error.HTTPError as error:
        if error.code in (403, 429):
            raise
        return None
    except Exception:
        return None
    return opened if opened["songs"] else None


def describe(album):
    language, edition = LANGUAGE.search(album["title"]), EDITION.search(album["title"])
    return {"id": album["id"], "name": ALBUM_END.split(album["title"])[0].strip(), "art": album["art"], "songs": album.get("songs", []),
            "about": ", ".join(part for part in (language[1].title() if language else "", edition[1].capitalize() if edition else "", album["year"], album["by"]) if part)}


def match_films(query, songs, listed):
    """Every film that fits the search, the closest first. Films with the same name are told apart by their album."""
    albums = {album["id"]: {**album, "count": 0} for album in listed}
    for song in songs:
        # A single is named after its song, which says nothing about a film.
        if song.get("albumId") and without_notes(song["album"]) != without_notes(song["title"]) and not FILM.search(song["album"]):
            album = albums.setdefault(song["albumId"], {"id": song["albumId"], "title": song["album"], "by": song["channel"], "year": "", "art": song["art"], "count": 0})
            album["count"] += 1
    tagged = [plain(film_of(song)) if FILM.search(song["title"] + song.get("album", "")) else "" for song in songs]
    words = film_words(query).split()
    # "devara ntr" has a word that is not in the film's name, so it is also tried without its last words.
    for size in range(len(words), 0, -1):
        part, whole = " ".join(words[:size]), size == len(words)
        if not whole and len(part) < 4:
            break
        found = []
        for album in albums.values():
            name = plain(ALBUM_END.split(album["title"])[0])
            count = album["count"] + tagged.count(name)
            if not name or f" {name} " in f" {plain(album['by'])} ":
                continue  # a singer's own collection
            is_film = SCORE.search(album["title"]) or tagged.count(name)
            if name == part or whole and nearly(name, part):
                rank = 0 if is_film or count > 1 else None
            elif f" {part} " in f" {name} " and (whole or name.startswith(part)):
                rank = 1 if is_film or count > 2 and name.startswith(part) else None
            else:
                rank = None
            if rank is not None:
                found.append((rank, bool(EDITION.search(album["title"])), -count, name != part, name, album))
        if found:
            return [(name, album) for *_, name, album in sorted(found, key=lambda one: one[:4])][:8]
    return []


def film_albums(query, songs, listed):
    """The matching films as albums, each with its songs."""
    films = match_films(query, songs, listed)
    if not films:  # songs can name a film that has no album yet
        wanted = film_words(query)
        same = [song for song in songs if FILM.search(song["title"]) and (plain(film_of(song)) == wanted or nearly(plain(film_of(song)), wanted))] if wanted else []
        return [{"id": "", "name": film_of(same[0]), "art": same[0]["art"], "about": "", "songs": same}] if len(same) > 1 else []
    # Every album is opened, so one with nothing to play is never shown.
    with ThreadPoolExecutor(5) as pool:
        opened = list(pool.map(open_if_possible, [album for _, album in films]))
    albums, seen = [], set()
    for (name, _), album in zip(films, opened):
        if album is None:
            continue
        if not albums:
            extra = [song for song in songs if song.get("albumId") == album["id"] or FILM.search(song["title"]) and plain(film_of(song)) == name]
            unique = {}
            for song in album["songs"] + extra:
                unique.setdefault(without_notes(song["title"]), song)
            album = {**album, "songs": list(unique.values())}
        shown = describe(album)
        key = (name, shown["about"])
        if key not in seen:
            seen.add(key)
            albums.append(shown)
    return albums


def pause_songs(error):
    global songs_paused_until
    print(f"song search: {explain(error)}", file=sys.stderr)
    if isinstance(error, urllib.error.HTTPError) and error.code in (403, 429):
        songs_paused_until = time.time() + 30 * 60


def song_page(reply):
    more = [part["continuation"] for part in find_all(reply, "nextContinuationData")]
    return {"albums": [], "songs": read_songs(reply), "more": "songs:" + more[0] if more else None}


def search(query, album):
    """The first results, asking YouTube as rarely as possible: they are kept for a day, and a refusal is respected."""
    key = ("films " if album else "songs ") + " ".join(query.lower().split())
    saved = song_cache.get(key)
    if saved and time.time() - saved["at"] < 24 * 3600:
        return saved["page"]
    if time.time() > songs_paused_until:
        try:
            with ThreadPoolExecutor(1) as pool:
                listed = pool.submit(listed_albums, query) if album else None
                page = song_page(ask_music("search", {"query": query, "params": "EgWKAQIIAWoKEAkQBRAKEAMQBA=="}))  # songs only
            if album:
                try:
                    page["albums"] = film_albums(query, page["songs"], listed.result())
                except (OSError, KeyError, ValueError) as error:  # the songs are still worth showing
                    pause_songs(error)
            if page["songs"]:
                with lock:
                    song_cache.pop(key, None)
                    song_cache[key] = {"at": time.time(), "page": page}
                    while len(song_cache) > 200:
                        del song_cache[next(iter(song_cache))]
                    CACHE.write_text(json.dumps(song_cache))
                return page
        except (OSError, KeyError, ValueError) as error:
            pause_songs(error)
    return saved["page"] if saved else search_videos(query, 1)


def search_more(token):
    """The next results. The token is the "more" of the results before."""
    kind, _, rest = token.partition(":")
    if kind == "videos":
        start, _, query = rest.partition(":")
        return search_videos(query, min(int(start), 181))
    if time.time() < songs_paused_until:
        raise ValueError("YouTube is limiting song searches. Try again later.")
    try:
        return song_page(ask_music("search", {"continuation": rest}))
    except urllib.error.HTTPError as error:
        pause_songs(error)
        raise


def similar(video_id):
    """About 50 songs that go well after this one: the same style, singers and films. Empty while YouTube limits searches."""
    if time.time() < songs_paused_until:
        return []
    try:
        reply = ask_music("next", {"videoId": video_id, "playlistId": "RDAMVM" + video_id, "isAudioOnly": True})
    except urllib.error.HTTPError as error:
        pause_songs(error)
        return []
    songs = []
    for item in find_all(reply, "playlistPanelVideoRenderer"):
        title, by, length = ("".join(run["text"] for run in item.get(name, {}).get("runs", [])) for name in ("title", "longBylineText", "lengthText"))
        seconds = 0
        for part in re.findall(r"\d+", length):
            seconds = seconds * 60 + int(part)
        art = ([cover["url"] for cover in item.get("thumbnail", {}).get("thumbnails", [])] or [""])[-1]
        if VIDEO_ID.fullmatch(item.get("videoId", "")) and 60 <= seconds <= 600:  # no hour-long collections
            songs.append({"id": item["videoId"], "title": title, "channel": by.split(" • ")[0], "duration": seconds, "art": art if "googleusercontent" in art else ""})
    return songs


def search_videos(query, start):
    """Any upload, for when no song matches. These have no album cover."""
    end = start + 19
    with yt_dlp.YoutubeDL({**YDL, "extract_flat": True, "playlist_items": f"{start}-{end}"}) as ydl:
        entries = list(ydl.extract_info(f"ytsearch{end}:{query}", download=False)["entries"])
    songs = [
        {"id": e["id"], "title": e.get("title") or "Untitled", "channel": e.get("channel") or "", "duration": e["duration"], "art": ""}
        for e in entries
        if e.get("duration") and VIDEO_ID.fullmatch(e["id"])  # live streams have no duration
    ]
    return {"albums": [], "songs": songs, "more": f"videos:{end + 1}:{query}" if len(entries) == 20 and end < 200 else None}


def suggest(text):
    words = urlencode({"client": "firefox", "ds": "yt", "ie": "utf8", "oe": "utf8", "q": text})
    with urllib.request.urlopen(f"https://suggestqueries.google.com/complete/search?{words}", timeout=5) as response:
        return json.loads(response.read().decode("utf-8", "replace"))[1][:10]


LANGUAGES = ("tamil", "telugu", "hindi", "malayalam", "kannada", "punjabi", "english")


def read_lyrics(entry):
    """Lines as [seconds, words]. seconds is null when the lyrics carry no times."""
    timed = []
    for row in (entry.get("syncedLyrics") or "").splitlines():
        match = re.fullmatch(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)", row.strip())
        if match:
            timed.append([int(match[1]) * 60 + float(match[2]), match[3].strip()])
    return timed or [[None, row.strip()] for row in (entry.get("plainLyrics") or "").splitlines() if row.strip()]


def lyrics(song, artist, seconds):
    """Lyrics from the free LRCLIB service, matched by name and length."""
    title = re.sub(r"\s*[(\[].*?[)\]]", "", song)
    title = re.sub(rf"\s+-\s+({'|'.join(LANGUAGES)})\s*$", "", title, flags=re.I).strip() or song
    wanted = [name for name in LANGUAGES if name in song.lower()]

    def distance(entry):
        """How far an entry is from this song, or None when it is a different one."""
        name = (entry.get("trackName") or "").lower()
        named = [language for language in LANGUAGES if language in name]
        gap = abs((entry.get("duration") or 0) - seconds)
        # The same song in another language often has the same length, so it is ruled out by name.
        other_language = named and wanted and not set(named) & set(wanted)
        if gap > 3 or title.lower() not in name or other_language or not read_lyrics(entry):
            return None
        return gap + (0 if entry.get("syncedLyrics") else 100) + (10 if wanted and not named else 0)

    for fields in ({"track_name": title, "artist_name": re.split("[,&]", artist)[0].strip()}, {"q": title}):
        request = urllib.request.Request(f"https://lrclib.net/api/search?{urlencode(fields)}", headers={"User-Agent": "MusicPlayer/1.0"})
        with urllib.request.urlopen(request, timeout=15) as response:
            found = [(distance(entry), number, entry) for number, entry in enumerate(json.load(response))]
        found = [match for match in found if match[0] is not None]
        if found:
            return read_lyrics(min(found)[2])
    return []


def level_for_speed():
    """What "automatic" means now. Even high quality needs little, so only a slow connection goes lower."""
    return "low" if 0 < speed < 500 else "medium" if 0 < speed < 1500 else "high"


def resolve(video_id, level):
    with yt_dlp.YoutubeDL({**YDL, "format": LEVELS[level]}) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    stream = {
        "url": info["url"],
        "headers": info["http_headers"],
        "type": "audio/webm" if info["ext"] == "webm" else "audio/mp4",
        # YouTube refuses the link until this moment, a few seconds after it is issued.
        "ready_at": info.get("available_at") or 0,
    }
    stream["level"] = level
    time.sleep(min(max(0, stream["ready_at"] - time.time()), 30))
    _, stream["size"] = fetch(stream, 0, 0)
    return stream


def get_stream(video_id, level="high", refresh=None):
    """Future for a playable stream. Pass a dead stream as refresh to replace it."""
    with lock:
        if level not in LEVELS:
            level = level_for_speed()
        key = video_id, level
        future, started = streams.get(key, (None, 0))
        stale = future is None or time.time() - started > REUSE_SECONDS
        if not stale and future.done():
            stale = future.exception() is not None or (refresh is not None and future.result() is refresh)
        if stale:
            future = pool.submit(resolve, video_id, level)
            streams[key] = (future, time.time())
        return future


def fetch(stream, start, end):
    request = urllib.request.Request(stream["url"], headers={**stream["headers"], "Range": f"bytes={start}-{end}"})
    global speed
    began = time.time()
    with urllib.request.urlopen(request, timeout=15) as response:
        total = int(response.headers["Content-Range"].rsplit("/", 1)[1])
        data = response.read()
    if len(data) >= 256 * 1024:  # small pieces say little about the speed
        now = len(data) * 8 / 1000 / max(time.time() - began, 0.001)
        speed = now if not speed else (speed + now) / 2
    stream["total"] = total
    return data, total


def first_piece(stream):
    """Loads the start of a song ahead of time, so that it begins at once when its turn comes."""
    if "head" not in stream:
        stream["head"] = fetch(stream, 0, min(CHUNK, stream["size"]) - 1)[0]
        with lock:  # only the last few are held in memory
            heads = [f.result() for f, _ in streams.values() if f.done() and not f.exception() and "head" in f.result()]
            for old in heads[:-3]:
                if old is not stream:
                    old.pop("head", None)


def kept_songs():
    try:
        return json.loads(KEPT.read_text())
    except (OSError, ValueError):
        return []


def kept_file(video_id):
    path = SONGS / f"{video_id}.audio"
    return path if path.is_file() else None


def keep(song):
    """Saves a song in the best quality, to play it later without internet."""
    video_id = song["id"]
    SONGS.mkdir(exist_ok=True)
    if not kept_file(video_id):
        if len(kept_songs()) >= MOST_KEPT:
            raise ValueError(f"There are already {MOST_KEPT} downloads. Remove some first.")
        stream = get_stream(video_id, "high").result()
        part = SONGS / f"{video_id}.{threading.get_ident()}.part"
        try:
            with part.open("wb") as out:
                at = 0
                while at < stream["size"]:
                    stream, data = fetch_retrying(video_id, stream, at, min(at + CHUNK, stream["size"]) - 1)
                    if not data:
                        raise OSError("The connection closed early")
                    out.write(data)
                    at += len(data)
            part.replace(SONGS / f"{video_id}.audio")
        finally:
            part.unlink(missing_ok=True)
    entry = {key: song.get(key) for key in ("id", "title", "channel", "duration", "art")}
    entry["type"] = "audio/webm" if (SONGS / f"{video_id}.audio").open("rb").read(4) == b"\x1aE\xdf\xa3" else "audio/mp4"
    with kept_lock:
        KEPT.write_text(json.dumps([entry] + [one for one in kept_songs() if one["id"] != video_id]))


def remove_kept(video_id):
    with kept_lock:
        (SONGS / f"{video_id}.audio").unlink(missing_ok=True)
        KEPT.write_text(json.dumps([one for one in kept_songs() if one["id"] != video_id]))


def hardware_address(ip):
    """The network card's address of a device on this network, which stays when its IP address changes."""
    try:
        for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
            fields = line.split()
            if len(fields) > 3 and fields[0] == ip and fields[3] != "00:00:00:00:00:00":
                return fields[3]
    except OSError:
        pass
    return None


def this_computer(ip):
    return ip.startswith("127.") or ip in {host.rsplit(":", 1)[0] for host in HOSTS}


def phone_record(ip, agent, says_phone=False, song=None):
    """The record of a phone, or None for anything else. With song, also counts it: record["refused"] says it may not play."""
    if this_computer(ip):
        return None
    with devices_lock:
        try:
            all_devices = json.loads(DEVICES.read_text())
        except (OSError, ValueError):
            all_devices = {}
        mac = hardware_address(ip)
        keys = [key for key in (mac, ip) if key]
        record = next((all_devices[key] for key in keys if key in all_devices), None)
        if record is None:
            if not (says_phone or PHONE.search(agent)):
                return None  # once seen as a phone it stays one, also when it asks for the desktop site
            record = {"songs": [], "at": 0}
        refused = False
        if song:
            again = record["songs"][-1:] == [song] and time.time() - record["at"] < SAME_SONG
            if not again and len(record["songs"]) >= FREE_SONGS:
                refused = True
            elif not again:
                record["songs"].append(song)
                record["at"] = time.time()
        for key in keys:
            all_devices[key] = record
        DEVICES.write_text(json.dumps(all_devices))
        return {**record, "refused": refused}


def fetch_retrying(video_id, stream, start, end):
    for attempt in range(3):
        try:
            return stream, fetch(stream, start, end)[0]
        except OSError as error:
            if attempt == 2:
                raise
            if isinstance(error, urllib.error.HTTPError):
                fresh = get_stream(video_id, stream["level"], refresh=stream).result()
                if (fresh["size"], fresh["type"]) != (stream["size"], stream["type"]):
                    raise  # a different file: its bytes cannot continue this one
                stream = fresh


def parse_range(header, size):
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header or "")
    if not match or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if not first:
        return max(0, size - int(last)), size - 1
    return int(first), min(int(last), size - 1) if last else size - 1


def explain(error):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(error)).removeprefix("ERROR: ")
    return text.split("\n")[0][:300]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def end_headers(self):
        # No other page may show this one in a frame, guess a file's type, or learn this computer's address from a link.
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def do_GET(self):
        # Refuse other host names, so a web page cannot reach this server through DNS tricks.
        if not self.allowed():
            return
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        try:
            if url.path == "/":
                return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/device":
                record = self.phone(says_phone="phone" in query)
                return self.reply(200, {"phone": record is not None, "limit": FREE_SONGS,
                                        "used": len(record["songs"]) if record else 0, "app": APP.is_file()})
            if url.path == "/app.apk" and APP.is_file():
                return self.send_app()
            if url.path == "/api/downloads":
                return self.reply(200, self.downloads())
            if url.path == "/api/search":
                text = query.get("q", [""])[0].strip()[:200]
                return self.reply(200, search(text, "album" in query) if text else {"albums": [], "songs": [], "more": None})
            if url.path == "/api/more":
                return self.reply(200, search_more(query.get("token", [""])[0]))
            if url.path == "/api/suggest":
                text = query.get("q", [""])[0].strip()[:200]
                return self.reply(200, suggest(text) if text else [])
            if url.path == "/api/lyrics":
                title, artist, seconds = (query.get(name, [""])[0][:200] for name in ("title", "artist", "seconds"))
                return self.reply(200, lyrics(title, artist, float(seconds)))
            route, _, video_id = url.path.rpartition("/")
            if url.path == "/api/album" and re.fullmatch(r"MPREb[\w-]+", album_id := query.get("id", [""])[0]):
                return self.reply(200, open_album({"id": album_id, "by": "", "year": "", "art": ""})["songs"])
            if route == "/api/similar" and VIDEO_ID.fullmatch(video_id):
                return self.reply(200, similar(video_id))
            if route in ("/api/prepare", "/audio") and VIDEO_ID.fullmatch(video_id):
                level = query.get("q", ["high"])[0]
                record = self.phone(song=video_id if route == "/audio" else None)
                used_up = record and len(record["songs"]) >= FREE_SONGS and record["songs"][-1] != video_id
                if record and (record["refused"] or route == "/api/prepare" and used_up):
                    return self.reply(403, {"error": "Your free songs on this phone are used up. Install the app to go on.", "limit": True})
                if route == "/audio":
                    return self.audio(video_id, level)
                if not kept_file(video_id):
                    stream = get_stream(video_id, level).result()
                    if "head" in query:
                        first_piece(stream)
                return self.reply(200, {"ok": True})
            self.reply(404, {"error": "Not found"})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the browser skipped or seeked
        except Exception as error:
            print(f"{url.path}: {explain(error)}", file=sys.stderr)
            self.reply(502, {"error": self.tell(error)})

    def allowed(self):
        """Whether to go on with this request. When not, the reply is already sent."""
        if self.headers.get("Host") in HOSTS:
            return True
        self.reply(403, {"error": "Forbidden"})
        return False

    def downloads(self):
        return kept_songs()

    def tell(self, error):
        return explain(error)

    def phone(self, **more):
        return phone_record(self.client_address[0], self.headers.get("User-Agent", ""), **more)

    def send_app(self):
        data = APP.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.android.package-archive")
        self.send_header("Content-Disposition", 'attachment; filename="muOnly.apk"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        # Changes are accepted only as JSON from the player's own page: another web site cannot send that here.
        if self.headers.get("Host") not in HOSTS or self.headers.get_content_type() != "application/json":
            self.close_connection = True
            return self.reply(403, {"error": "Forbidden"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 4096:
                self.close_connection = True
                return self.reply(400, {"error": "Bad request"})
            song = json.loads(self.rfile.read(length))
            if not VIDEO_ID.fullmatch(str(song.get("id"))):
                return self.reply(400, {"error": "Bad request"})
            if self.phone():
                return self.reply(403, {"error": "Downloads are in the app."})
            if self.path == "/api/download":
                keep(song)
            elif self.path == "/api/remove":
                remove_kept(song["id"])
            else:
                return self.reply(404, {"error": "Not found"})
            self.reply(200, kept_songs())
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as error:
            print(f"{self.path}: {explain(error)}", file=sys.stderr)
            self.reply(502, {"error": explain(error)})

    def audio(self, video_id, level):
        kept = kept_file(video_id)
        if kept:
            whole = kept.read_bytes()
            size = len(whole)
            kind = next((one["type"] for one in kept_songs() if one["id"] == video_id), "audio/webm")
            stream = {"type": kind}
        else:
            stream = get_stream(video_id, level).result()
            size = stream["size"]
        wanted = parse_range(self.headers.get("Range"), size)
        start, end = wanted or (0, size - 1)
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        # Get the first piece before replying, so a failure is still a clean error.
        if kept:
            data = whole[start:end + 1]
        elif start == 0 and "head" in stream:
            data = stream["head"][:end + 1]
        else:
            stream, data = fetch_retrying(video_id, stream, start, min(start + CHUNK - 1, end))
        self.send_response(206 if wanted else 200)
        self.send_header("Content-Type", stream["type"])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-store")
        if wanted:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            while data:
                self.wfile.write(data)
                start += len(data)
                if start > end:
                    return
                stream, data = fetch_retrying(video_id, stream, start, min(start + CHUNK - 1, end))
        except Exception as error:
            if not isinstance(error, (BrokenPipeError, ConnectionResetError)):
                print(f"/audio/{video_id}: {explain(error)}", file=sys.stderr)
        self.close_connection = True

    def reply(self, status, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


HOSTS = {f"{HOST}:{PORT}", f"localhost:{PORT}"}

SIGN_IN = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="robots" content="noindex"><title>μOnly</title>
<style>body{{font:18px system-ui;display:grid;place-items:center;min-height:90vh;margin:0;background:#111;color:#eee}}
form{{display:grid;gap:14px;width:min(300px,85vw)}}input,button{{font:inherit;padding:12px;border-radius:10px;border:1px solid #555}}
input{{background:#222;color:#eee}}button{{background:#eee;color:#111}}</style>
<form method="post" action="/enter"><h1>μOnly</h1><label for="code">Access code</label>
<input id="code" name="code" required autofocus autocapitalize="none" autocomplete="off"><button>Enter</button><p role="alert">{}</p></form></html>"""


def access_code():
    try:
        code = CODE.read_text().strip()
    except OSError:
        code = ""
    if len(code) < 10:
        code = "-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4)) for _ in range(3))
        CODE.write_text(code)
        CODE.chmod(0o600)
    return code


class SharedHandler(Handler):
    """For visitors from the internet. They sign in with the access code, and cannot see or change this device's downloads."""
    timeout = 60
    code = ""

    def sign(self, visitor):
        return hmac.new(self.code.encode(), visitor.encode(), hashlib.sha256).hexdigest()

    def visitor(self):
        """A random name kept in the visitor's browser, or None before signing in."""
        match = re.search(r"(?:^|;\s*)muonly=([0-9a-f]{32})\.([0-9a-f]{64})(?:;|$)", self.headers.get("Cookie", ""))
        return match[1] if match and hmac.compare_digest(match[2], self.sign(match[1])) else None

    def allowed(self):
        if self.visitor():
            return True
        if urlsplit(self.path).path == "/":
            self.reply(200, SIGN_IN.format("").encode(), "text/html; charset=utf-8")
        else:
            self.reply(401, {"error": "Open the page again and enter the access code."})
        return False

    def downloads(self):
        return []

    def tell(self, error):
        return "This did not work. Try again, or try another song."

    def phone(self, **more):
        if not APP.is_file():
            return None  # without the app's file here there is nothing to send a phone to
        return phone_record("web-" + self.visitor(), self.headers.get("User-Agent", ""), **more)

    def do_POST(self):
        self.close_connection = True
        if self.path != "/enter":
            return self.reply(403, {"error": "Downloads are not available on the shared site."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= 500:
            return self.reply(400, {"error": "Bad request"})
        given = parse_qs(self.rfile.read(length).decode("utf-8", "replace")).get("code", [""])[0].strip().lower()
        if not hmac.compare_digest(given.encode(), self.code.encode()):
            time.sleep(1)
            return self.reply(403, SIGN_IN.format("That code is not right.").encode(), "text/html; charset=utf-8")
        visitor = secrets.token_hex(16)
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", f"muonly={visitor}.{self.sign(visitor)}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Lax")
        self.send_header("Content-Length", "0")
        self.end_headers()


class Server(ThreadingHTTPServer):
    daemon_threads = True


def home_address():
    """This computer's address on the home network, or None when it has no private one."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # picks the route; nothing is sent
        except OSError:
            return None
        address = probe.getsockname()[0]
    return address if ipaddress.ip_address(address).is_private else None


if __name__ == "__main__":
    servers = [Server((HOST, PORT), Handler)]
    print(f"Music player: http://{HOST}:{PORT}  (Ctrl+C to stop)")
    if "--lan" in sys.argv:
        address = home_address()
        if address:
            servers.append(Server((address, PORT), Handler))
            HOSTS.add(f"{address}:{PORT}")
            print(f"Other devices on this network: http://{address}:{PORT}", flush=True)
            threading.Thread(target=servers[1].serve_forever, daemon=True).start()
        else:
            print("No home network address was found, so only this computer can use it.")
    if "--share" in sys.argv:
        SharedHandler.code = access_code()
        threading.Thread(target=Server((HOST, SHARE_PORT), SharedHandler).serve_forever, daemon=True).start()
        print(f"For a tunnel: http://{HOST}:{SHARE_PORT}  The access code is in {CODE.name}", flush=True)
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
