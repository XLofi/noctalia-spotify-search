#!/usr/bin/env python3
"""Spotify Web API backend for the Noctalia artwork launcher plugin."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SPOTIFY_DESKTOP = "com.spotify.Client"
SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
PLAYER_CONFIG_PATH = Path.home() / ".config/spotify-player/app.toml"
TOKEN_PATH = Path.home() / ".cache/spotify-player/user_client_token.json"
COVER_CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "noctalia-spotify" / "covers"
COVER_LIMIT_BYTES = 100 * 1024 * 1024
COVER_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
RATE_LIMIT_PATH = COVER_CACHE.parent / "rate-limit.json"
DEVICE_WAIT_SECONDS = 30.0


def rate_limit_deadline(new_deadline: float = 0.0) -> float:
    RATE_LIMIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RATE_LIMIT_PATH.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            retry_at = float(json.loads(RATE_LIMIT_PATH.read_text(encoding="utf-8"))["retry_at"])
            if not math.isfinite(retry_at):
                retry_at = 0.0
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            retry_at = 0.0
        if new_deadline > retry_at:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=RATE_LIMIT_PATH.parent, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump({"retry_at": new_deadline}, temporary)
                temporary.write("\n")
            try:
                temporary_path.replace(RATE_LIMIT_PATH)
            finally:
                temporary_path.unlink(missing_ok=True)
            retry_at = new_deadline
        return retry_at


def check_rate_limit() -> None:
    remaining = math.ceil(rate_limit_deadline() - time.time())
    if remaining > 0:
        raise SpotifyApiError(429, f"Spotify rate limit reached. Try again in {remaining} seconds.")


def rate_limit_error(error: HTTPError) -> SpotifyApiError:
    try:
        seconds = int(error.headers.get("Retry-After", ""))
        if seconds < 0:
            seconds = 30
    except (TypeError, ValueError):
        seconds = 30
    retry_at = rate_limit_deadline(time.time() + max(1, seconds))
    remaining = max(1, math.ceil(retry_at - time.time()))
    return SpotifyApiError(429, f"Spotify rate limit reached. Try again in {remaining} seconds.")


class SpotifyApiError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status


class PlayerConfigError(SpotifyApiError):
    pass


def failure_message(error: Exception, *, playback: bool) -> tuple[str, str]:
    if isinstance(error, PlayerConfigError):
        return "Configure Spotify", "Set client_id in ~/.config/spotify-player/app.toml, then run spotify_player authenticate."
    if isinstance(error, TimeoutError):
        return "Spotify timed out", "Check your connection and try again."
    if isinstance(error, SpotifyApiError):
        if error.status == 429:
            return "Spotify rate limit reached", str(error).removeprefix("Spotify rate limit reached. ")
        if error.status == 401:
            return "Sign in to Spotify", "Run spotify_player authenticate, then try again."
        if error.status == 403:
            if playback:
                return "Playback unavailable", "Check Spotify Premium and your app’s playback permissions."
            return "Spotify access denied", "Check that your account is allowed to use this Spotify app."
        if error.status == 404 and playback:
            return "No active Spotify device", "Open Spotify or start playback on another device."
        if error.status == 400 and not playback:
            return "Spotify couldn’t search for that", "Try a shorter track, artist, or album name."
        if error.status == 0:
            return "Can’t reach Spotify", "Check your connection and try again."
    if isinstance(error, FileNotFoundError) and error.filename in ("pgrep", "gtk-launch"):
        return "Can’t open Spotify", f"Install {error.filename} or open Spotify on another device."
    if playback:
        return "Spotify playback failed", "Check your playback device and try again."
    return "Spotify search unavailable", "Try again in a moment."


def notify(summary: str, body: str) -> None:
    try:
        subprocess.run(
            ["notify-send", "--app-name=Spotify", summary, body],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        # A missing notification service must not prevent playback.
        pass


def display(value: Any) -> str:
    return str(value).replace("\t", " ").replace("\n", " ").strip()


def token_expiring(token: dict[str, Any]) -> bool:
    expires_at = token.get("expires_at")
    if not isinstance(expires_at, str):
        return True
    try:
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return expiry <= datetime.now(timezone.utc) + timedelta(seconds=30)


def save_token(token: dict[str, Any]) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=TOKEN_PATH.parent, delete=False
    ) as temporary:
        json.dump(token, temporary)
        temporary.write("\n")
        temporary.flush()
        os.fchmod(temporary.fileno(), 0o600)
        temporary_path = Path(temporary.name)
    temporary_path.replace(TOKEN_PATH)


def request_timeout(deadline: float | None, maximum: float) -> float:
    if deadline is None:
        return maximum
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SpotifyApiError(408, "Timed out waiting for a Spotify playback device.")
    return min(maximum, remaining)


def player_client_id() -> str:
    try:
        with PLAYER_CONFIG_PATH.open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise PlayerConfigError(
            401, "Could not read Spotify player configuration. Set client_id in ~/.config/spotify-player/app.toml."
        ) from error
    value = config.get("client_id")
    if config.get("client_id_command") is not None or not isinstance(value, str) or not value.strip():
        raise PlayerConfigError(
            401, "Set client_id directly in ~/.config/spotify-player/app.toml, then run spotify_player authenticate."
        )
    return value.strip()


def refresh_token(token: dict[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
    check_rate_limit()
    refresh = token.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise SpotifyApiError(401, "Spotify authorization expired. Run spotify_player authenticate.")
    data = urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": player_client_id(),
        }
    ).encode()
    request = Request(SPOTIFY_TOKEN_URL, data=data, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urlopen(request, timeout=request_timeout(deadline, 15)) as response:
            refreshed = json.load(response)
    except HTTPError as error:
        with error:
            if error.code == 429:
                raise rate_limit_error(error) from error
            status = 401 if error.code == 400 else error.code
            raise SpotifyApiError(status, "Spotify authorization could not be refreshed.") from error
    except TimeoutError:
        request_timeout(deadline, 15)
        raise
    except URLError as error:
        request_timeout(deadline, 15)
        raise SpotifyApiError(0, f"Could not reach Spotify: {error.reason}") from error

    token.update(refreshed)
    token["refresh_token"] = refreshed.get("refresh_token", refresh)
    token["expires_at"] = (
        datetime.now(timezone.utc) + timedelta(seconds=int(token.get("expires_in", 3600)))
    ).isoformat()
    save_token(token)
    return token


def access_token(*, deadline: float | None = None) -> str:
    try:
        token = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SpotifyApiError(401, "Spotify is not authorized. Run spotify_player authenticate.") from error
    if token_expiring(token):
        token = refresh_token(token, deadline=deadline)
    access = token.get("access_token")
    if not isinstance(access, str) or not access:
        raise SpotifyApiError(401, "Spotify is not authorized. Run spotify_player authenticate.")
    return access


def api_request(
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    deadline: float | None = None,
) -> Any:
    check_rate_limit()
    url = SPOTIFY_API + path
    if query:
        url += "?" + urlencode(query)
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {access_token(deadline=deadline)}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        check_rate_limit()
        with urlopen(request, timeout=request_timeout(deadline, 20)) as response:
            result = None if response.status == 204 else json.load(response)
            request_timeout(deadline, 20)
            return result
    except HTTPError as error:
        with error:
            if error.code == 429:
                raise rate_limit_error(error) from error
            raise SpotifyApiError(error.code, "Spotify rejected the request.") from error
    except TimeoutError:
        request_timeout(deadline, 20)
        raise
    except URLError as error:
        request_timeout(deadline, 20)
        raise SpotifyApiError(0, f"Could not reach Spotify: {error.reason}") from error


def cache_cover(album_id: str, image_url: str, *, download: bool = True) -> str | None:
    if not album_id.isalnum() or not image_url.startswith("https://"):
        return None
    destination = COVER_CACHE / f"{album_id}-{hashlib.sha256(image_url.encode()).hexdigest()[:16]}.webp"
    try:
        os.utime(destination, None)
        return str(destination)
    except FileNotFoundError:
        if not download:
            return None
    except OSError:
        return None

    try:
        COVER_CACHE.mkdir(parents=True, exist_ok=True)
        request = Request(image_url, headers={"Accept": "image/webp,image/*"})
        with urlopen(request, timeout=15) as response:
            content = response.read(2 * 1024 * 1024 + 1)
        if not content or len(content) > 2 * 1024 * 1024:
            return None
        with tempfile.NamedTemporaryFile(dir=COVER_CACHE, delete=False) as temporary:
            temporary.write(content)
            temporary_path = Path(temporary.name)
        try:
            temporary_path.replace(destination)
        finally:
            temporary_path.unlink(missing_ok=True)
        return str(destination)
    except HTTPError as error:
        error.close()
        return None
    except (HTTPException, OSError, ValueError):
        return None


def prune_cover_cache() -> None:
    if not COVER_CACHE.exists():
        return
    now = time.time()
    sized = []
    for path in COVER_CACHE.iterdir():
        try:
            metadata = path.stat()
            if not stat.S_ISREG(metadata.st_mode):
                continue
            if now - metadata.st_mtime > COVER_MAX_AGE_SECONDS:
                path.unlink()
                continue
            sized.append((metadata.st_mtime, metadata.st_size, path))
        except OSError:
            continue
    sized.sort(key=lambda item: item[0])
    total = sum(size for _, size, _ in sized)
    for _, size, path in sized:
        if total <= COVER_LIMIT_BYTES:
            break
        try:
            path.unlink()
            total -= size
        except FileNotFoundError:
            total -= size
        except OSError:
            pass


def stream_covers(generation: int, covers: list[dict[str, str]]) -> None:
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = {
            executor.submit(cache_cover, item["album_id"], item["image_url"]): item["id"]
            for item in covers
        }
        for future in as_completed(pending):
            icon = future.result()
            if icon:
                print(json.dumps({"generation": generation, "id": pending[future], "icon": icon}), flush=True)
    prune_cover_cache()


def duration_label(milliseconds: Any) -> str:
    if type(milliseconds) is not int or milliseconds <= 0:
        return ""
    minutes, seconds = divmod(milliseconds // 1000, 60)
    if minutes >= 60:
        return f"{minutes // 60}:{minutes % 60:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}"


def search(query: str) -> list[dict[str, str]]:
    response = api_request(
        "GET",
        "/search",
        query={"q": query, "type": "track", "limit": "10"},
    )
    tracks = response.get("tracks") if isinstance(response, dict) else None
    items = tracks.get("items") if isinstance(tracks, dict) else None
    if not isinstance(items, list):
        raise SpotifyApiError(502, "Invalid Spotify search response.")
    results: list[dict[str, str]] = []
    selected_albums: set[str] = set()
    for track in items:
        if not isinstance(track, dict):
            continue
        album = track.get("album")
        track_id = track.get("id")
        album_id = album.get("id") if isinstance(album, dict) else None
        if (
            not isinstance(track_id, str)
            or not track_id
            or not isinstance(album_id, str)
            or not album_id
            or album_id in selected_albums
        ):
            continue
        selected_albums.add(album_id)
        title = display(track.get("name") or "Unknown track")
        artists = ", ".join(
            display(artist["name"])
            for artist in track.get("artists") or []
            if isinstance(artist, dict) and artist.get("name")
        )
        name = display(album.get("name") or "")
        if name.casefold() == title.casefold():
            name = ""
        parts = (artists, duration_label(track.get("duration_ms")), name)
        result = {
            "id": track_id,
            "title": title,
            "subtitle": " · ".join(part for part in parts if part),
        }
        images = album.get("images")
        if isinstance(images, list) and images and isinstance(images[0], dict):
            image_url = images[0].get("url")
            if isinstance(image_url, str) and image_url.startswith("https://") and album_id.isalnum():
                icon = cache_cover(album_id, image_url, download=False)
                if icon:
                    result["icon"] = icon
                else:
                    result.update(album_id=album_id, image_url=image_url)
        results.append(result)
        if len(results) == 10:
            break
    return results


def choose_playback_device(*, deadline: float | None = None) -> str | None:
    devices = api_request("GET", "/me/player/devices", deadline=deadline).get("devices", [])
    valid = [device for device in devices if isinstance(device, dict) and device.get("id")]
    for device in valid:
        if device.get("is_active"):
            return str(device["id"])
    for device in valid:
        if device.get("type") == "Computer":
            return str(device["id"])
    return str(valid[0]["id"]) if valid else None


def spotify_desktop_running() -> bool:
    return subprocess.run(
        ["pgrep", "-x", "spotify"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def ensure_playback_device() -> str | None:
    deadline = time.monotonic() + DEVICE_WAIT_SECONDS
    try:
        device = choose_playback_device(deadline=deadline)
        if device:
            return device
        if not spotify_desktop_running():
            subprocess.Popen(
                ["gtk-launch", SPOTIFY_DESKTOP],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            notify("Opening Spotify…", "Playback will start when Spotify connects.")
        else:
            notify("Waiting for Spotify…", "Looking for a playback device.")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1, remaining))
            if time.monotonic() >= deadline:
                break
            device = choose_playback_device(deadline=deadline)
            if device:
                return device
    except SpotifyApiError as error:
        if error.status != 408:
            raise
    return None


def play(track_id: str) -> None:
    if not track_id.isalnum():
        raise SpotifyApiError(400, "Invalid Spotify track identifier.")
    device = ensure_playback_device()
    if not device:
        raise SpotifyApiError(404, "No Spotify playback device is available.")
    api_request(
        "PUT",
        "/me/player/play",
        query={"device_id": device},
        payload={"uris": [f"spotify:track:{track_id}"]},
    )


def main(arguments: list[str]) -> int:
    try:
        if len(arguments) == 2 and arguments[0] == "search":
            print(json.dumps(search(arguments[1]), ensure_ascii=False))
            return 0
        if len(arguments) == 3 and arguments[0] == "covers":
            stream_covers(int(arguments[1]), json.loads(arguments[2]))
            return 0
        if len(arguments) == 2 and arguments[0] == "play":
            play(arguments[1])
            return 0
    except (SpotifyApiError, OSError, ValueError) as error:
        title, subtitle = failure_message(error, playback=arguments[0] == "play")
        print(json.dumps({"title": title, "subtitle": subtitle}), file=sys.stderr)
        return 1
    print("Usage: spotify_backend.py {search QUERY|covers GENERATION JSON|play TRACK_ID}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
