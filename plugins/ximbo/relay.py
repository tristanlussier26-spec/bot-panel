"""Lecture YouTube par yt-dlp, relayée à Lavalink.

Le plugin youtube-source de Lavalink se fait refuser l'audio par YouTube (« No supported audio streams available »,
« This video is unavailable »). yt-dlp, avec deno pour les défis JavaScript de YouTube, y arrive : c'est ce que fait
bot LeQueb. Ximbo trouve donc l'audio avec yt-dlp, puis le relaie à Lavalink par un petit serveur local :
Lavalink lit http://127.0.0.1:<port>/yt/<id> comme un simple fichier audio, et garde filtres, volume et avance rapide.

Les pistes données à Lavalink sont des pistes « http » encodées ici (format lavaplayer), avec le vrai titre, l'artiste
et la durée. Côté bot, la piste garde sa source d'origine (« youtube » + l'identifiant de la vidéo), pour l'autoplay.

C'est la chanson de Spotify (titre, artiste, durée) qui décide de la vidéo, pas l'ordre des résultats de YouTube : voir
match_score. On cherche d'abord dans les chansons de YouTube Music (le catalogue des maisons de disques, avec l'artiste et
la durée), puis dans YouTube au complet, où il y a aussi des covers, du karaoké et des spectacles filmés. La vidéo choisie est gardée sur le disque du bot (VideoMemory) : une playlist rejouée ne refait pas ses
recherches. Et quand YouTube refuse tout (« Sign in to confirm you're not a bot »), on arrête d'insister : YoutubeBlocked.
"""
from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import os
import platform
import re
import shutil
import struct
import sys
import threading
import time
import unicodedata
import zipfile
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp
import wavelink
from aiohttp import web

log = logging.getLogger("plugin.ximbo.relay")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
# Sources sans audio (LavaSrc) : on cherche la même chanson sur YouTube
MIRRORED = {"spotify", "applemusic", "deezer", "yandexmusic", "vkmusic", "tidal", "qobuz"}
# Audio seul, en téléchargement direct (pas de flux HLS/DASH) : webm/opus d'abord, Lavalink le lit sans réencoder
FORMAT = ("bestaudio[ext=webm][protocol=https]/bestaudio[ext=m4a][protocol=https]/"
          "bestaudio[protocol=https]/bestaudio")
PROBES = {"webm": "matroska/webm", "weba": "matroska/webm", "mka": "matroska/webm", "m4a": "mp4", "mp4": "mp4"}
STREAM_TTL = 5 * 3600     # une adresse googlevideo expire après ~6 h
UPDATE_EVERY = 24 * 3600  # YouTube change souvent : un yt-dlp de quelques semaines finit par se faire refuser
UPDATE_BLOCKED = 3600     # pendant que YouTube refuse tout, on guette le correctif de yt-dlp aux heures
BLOCK_RE = re.compile(r"not a bot", re.I)  # « Sign in to confirm you're not a bot » (pas « … your age », propre à une vidéo)
BLOCK_RETRY = 3           # s : le refus est parfois passager, on réessaie une seule fois
BLOCK_MEMORY = 12 * 3600  # après ça sans nouvel essai, on ne sait plus si YouTube refuse encore
# deno (moteur JavaScript pour les défis de YouTube) : téléchargé sur le disque du bot, pas par pip (le /tmp des bots
# de Bot Panel fait 64 Mo, et le paquet pip de deno en pèse 42 : l'installation plantait).
DENO_LATEST = "https://dl.deno.land/release-latest.txt"
DENO_ZIP = "https://dl.deno.land/release/{tag}/deno-{arch}-unknown-linux-gnu.zip"
DENO_GITHUB_LATEST = "https://api.github.com/repos/denoland/deno/releases/latest"
DENO_GITHUB_ZIP = "https://github.com/denoland/deno/releases/download/{tag}/deno-{arch}-unknown-linux-gnu.zip"
DENO_KNOWN = "v2.9.8"  # si on arrive pas à savoir la dernière version
DENO_ARCHES = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
SEARCH_COUNT = 10         # une seule requête, peu importe le nombre
MATCH = 3                 # version du choix de la vidéo (2 = 1.3 à 1.4.1 : prenait un cover si l'original sortait pas sur YouTube)
CACHE_SIZE = 300
MEMORY_FILE = "videos.json"   # la vidéo choisie pour chaque chanson, dans le dossier de données du plugin
MEMORY_SIZE = 5000            # chansons retenues (~350 Ko)
MEMORY_TTL = 90 * 24 * 3600   # une vidéo peut être retirée de YouTube : on recherche après 3 mois


class RelayError(Exception):
    """Une chanson impossible à trouver ou à lire (message pour les membres)."""


class YoutubeBlocked(RelayError):
    """YouTube refuse toutes les vidéos au bot : inutile d'essayer les chansons suivantes."""

    def __init__(self) -> None:
        super().__init__("YouTube demande une connexion et refuse le son au bot en ce moment")


# ---------------------------------------------------------------- pistes lavaplayer
def _java_utf(text: str) -> bytes:
    """DataOutput.writeUTF de Java : UTF-8 « modifié » (paires de substitution, NUL sur 2 octets) précédé de sa taille."""
    data = text.encode("utf-16-be", "surrogatepass")
    out = bytearray()
    for (unit,) in struct.iter_unpack(">H", data):
        if 0x0001 <= unit <= 0x007F:
            out.append(unit)
        elif unit <= 0x07FF:
            out += bytes((0xC0 | unit >> 6, 0x80 | unit & 0x3F))
        else:
            out += bytes((0xE0 | unit >> 12, 0x80 | (unit >> 6) & 0x3F, 0x80 | unit & 0x3F))
    if len(out) > 0xFFFF:
        raise ValueError("texte trop long pour une piste lavaplayer")
    return struct.pack(">H", len(out)) + bytes(out)


def encode_http_track(*, title: str, author: str, length: int, url: str, uri: str | None = None,
                      artwork: str | None = None, isrc: str | None = None, probe: str = "matroska/webm") -> str:
    """Piste « http » de lavaplayer (version 3), comme DefaultAudioPlayerManager.encodeTrack la produit."""
    body = bytearray(b"\x03")
    body += _java_utf(title) + _java_utf(author) + struct.pack(">q", int(length)) + _java_utf(url) + b"\x00"
    for value in (uri, artwork, isrc):
        body += (b"\x01" + _java_utf(value)) if value else b"\x00"
    body += _java_utf("http") + _java_utf(probe) + struct.pack(">q", 0)
    return base64.b64encode(struct.pack(">i", len(body) | 1 << 30) + bytes(body)).decode()


def meta_of(track: wavelink.Playable) -> dict | None:
    """Ce qu'il faut pour jouer la piste par yt-dlp, ou None si Lavalink la joue lui-même (SoundCloud, lien direct…)."""
    raw = track.raw_data or {}
    mine = (raw.get("pluginInfo") or {}).get("ximbo")
    if isinstance(mine, dict):
        return dict(mine)
    if track.is_stream:
        return None
    base = {"title": track.title, "author": track.author, "length": track.length, "uri": track.uri,
            "artwork": track.artwork, "isrc": track.isrc, "origin": track.source}
    if track.source == "youtube" and VIDEO_ID_RE.match(track.identifier or ""):
        return {**base, "video": track.identifier}
    if track.source in MIRRORED:
        return {**base, "id": track.identifier, "query": search_query(track.author, track.title)}
    return None


def search_query(author: str | None, title: str | None) -> str:
    return f"{author} - {title} audio" if author else f"{title} audio"


def make_playable(meta: dict, *, url: str, probe: str, source: str, identifier: str,
                  extras: dict | None = None) -> wavelink.Playable:
    title = str(meta.get("title") or "Sans titre")[:300]
    author = str(meta.get("author") or "Inconnu")[:200]
    length = int(meta.get("length") or 0)
    uri, artwork, isrc = meta.get("uri") or None, meta.get("artwork") or None, meta.get("isrc") or None
    return wavelink.Playable({
        "encoded": encode_http_track(title=title, author=author, length=length, url=url, uri=uri, artwork=artwork,
                                     isrc=isrc, probe=probe),
        "info": {"identifier": identifier, "isSeekable": True, "author": author, "length": length, "isStream": False,
                 "position": 0, "title": title, "uri": uri, "artworkUrl": artwork, "isrc": isrc, "sourceName": source},
        "pluginInfo": {"ximbo": meta},
        "userData": dict(extras or {}),
    })


def pending_playable(meta: dict, *, port: int, extras: dict | None = None) -> wavelink.Playable:
    """Une chanson d'une playlist Spotify/Deezer : la vidéo YouTube est cherchée seulement au moment de la jouer."""
    ident = str(meta.get("id") or meta.get("query") or "?")[:200]
    return make_playable(meta, url=f"http://127.0.0.1:{port}/attente", probe="matroska/webm",
                         source=str(meta.get("origin") or "spotify"), identifier=ident, extras=extras)


# ---------------------------------------------------------------- deno et yt-dlp
def add_to_path(folder: str | Path) -> None:
    folder = str(folder)
    if folder not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")


def deno_arch(machine: str | None = None) -> str | None:
    return DENO_ARCHES.get((machine or platform.machine()).lower())


def extract_deno(archive: Path, folder: Path) -> Path:
    """Sort l'exécutable deno de son zip (dans le dossier du bot) et le rend exécutable."""
    target = folder / "deno"
    part = folder / "deno.part"
    with zipfile.ZipFile(archive) as z:
        name = next((n for n in z.namelist() if n.rsplit("/", 1)[-1] == "deno"), None)
        if name is None:
            raise RelayError("archive de deno inattendue")
        with z.open(name) as src, part.open("wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    part.chmod(0o755)
    part.replace(target)
    return target


async def install_deno(folder: Path, http: aiohttp.ClientSession) -> Path | None:
    """deno dans <données>/deno/ (une seule fois, ~45 Mo). None si ce processeur a pas de deno."""
    target = folder / "deno"
    if target.is_file():
        return target
    arch = deno_arch()
    if arch is None:
        log.warning("Pas de deno pour ce processeur (%s) : yt-dlp fera sans", platform.machine())
        return None
    folder.mkdir(parents=True, exist_ok=True)
    tag = await _deno_latest(http)
    log.info("Premier démarrage : téléchargement de deno %s pour yt-dlp (une seule fois)", tag)
    archive = folder / "deno.zip"
    try:
        for template in (DENO_ZIP, DENO_GITHUB_ZIP):  # le site de deno, sinon GitHub
            try:
                async with http.get(template.format(tag=tag, arch=arch)) as r:
                    r.raise_for_status()
                    with archive.open("wb") as f:
                        async for chunk in r.content.iter_chunked(1 << 16):
                            f.write(chunk)
                return await asyncio.to_thread(extract_deno, archive, folder)
            except (aiohttp.ClientError, TimeoutError, zipfile.BadZipFile) as e:
                log.warning("Téléchargement de deno raté (%s) : %s", template.split("/")[2], e)
        raise RelayError("deno introuvable (ni sur dl.deno.land, ni sur GitHub)")
    finally:
        archive.unlink(missing_ok=True)


async def _deno_latest(http: aiohttp.ClientSession) -> str:
    try:
        async with http.get(DENO_LATEST) as r:
            r.raise_for_status()
            tag = (await r.text()).strip()
    except (aiohttp.ClientError, TimeoutError):
        tag = ""
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        try:
            async with http.get(DENO_GITHUB_LATEST, headers={"User-Agent": "Ximbo-BotPanel"}) as r:
                r.raise_for_status()
                tag = str((await r.json()).get("tag_name") or "")
        except (aiohttp.ClientError, TimeoutError, ValueError):
            tag = ""
    return tag if re.fullmatch(r"v\d+\.\d+\.\d+", tag) else DENO_KNOWN


def prepare_deno(folder: Path | None = None) -> bool:
    """Met deno dans le PATH (celui du bot, sinon celui de pip s'il est là) : yt-dlp le trouve tout seul."""
    if folder is not None and (folder / "deno").is_file():
        add_to_path(folder)
        return True
    try:
        import deno  # anciennes versions de Ximbo : installé par pip
        add_to_path(os.path.dirname(deno.find_deno_bin()))
        return True
    except Exception:  # noqa: BLE001
        return shutil.which("deno") is not None


def ytdlp_version() -> str | None:
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version("yt-dlp")
    except PackageNotFoundError:
        return None


def pretty_version(version: str | None) -> str:
    """« 2026.12.22.232701.dev0 » (version nightly, comme pip l'installe) → « 2026.12.22 (nightly) »."""
    if not version:
        return "?"
    nightly = re.fullmatch(r"(\d{4}\.\d{1,2}\.\d{1,2})\.\d+\.?dev\d*", version)
    return f"{nightly.group(1)} (nightly)" if nightly else version


def ytdlp_available() -> bool:
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return False
    return True


def forget_ytdlp() -> None:
    """Oublie le yt-dlp chargé en mémoire : le prochain « import yt_dlp » prend la version qui vient d'être installée."""
    def old(name: str) -> bool:
        return name.partition(".")[0] in ("yt_dlp", "yt_dlp_ejs", "yt_dlp_plugins")
    for name in [n for n in sys.modules if old(n)]:
        del sys.modules[name]
    sys.meta_path[:] = [f for f in sys.meta_path if not old(type(f).__module__)]  # yt-dlp y met son chercheur de plugins
    importlib.invalidate_caches()


class _YtdlpLog:
    """yt-dlp écrivait ses erreurs dans la console en plus des nôtres."""

    cookies_dead_at: float | None = None  # yt-dlp a dit que les cookies du compte se sont plus valides

    def debug(self, message: str) -> None:
        log.debug("yt-dlp : %s", message)

    def warning(self, message: str) -> None:
        if "cookies are no longer valid" in message:
            _YtdlpLog.cookies_dead_at = time.time()
        log.debug("yt-dlp : %s", message)

    info = error = debug


# ---------------------------------------------------------------- le compte Google (cookies.txt)
SIGNED_IN = {"SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"}  # avec LOGIN_INFO : connecté, comme yt-dlp le voit
_problems: dict[tuple[str, float], str | None] = {}


def _cookie_files(cache_dir: Path) -> list[Path]:
    """Les fichiers de cookies téléversés, peu importe leur nom (« www.youtube.com_cookies.txt », « cookies (1).txt »…) :
    dans data/plugins/ximbo (là où /ximbo-compte le met) et à la racine du bot (onglet Fichiers de Bot Panel)."""
    data = cache_dir.parent
    folders = [data]
    if data.name == "ximbo" and data.parent.name == "plugins" and data.parents[1].name == "data":
        folders.append(data.parents[2])  # la racine du bot
    found = []
    for folder in folders:
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        found += [f for f in entries if f.suffix.lower() == ".txt" and "cookie" in f.name.lower() and f.is_file()]
    return found


def account_cookies(cache_dir: Path) -> Path | None:
    """Le fichier de cookies du compte Google : le plus récent qui est bon, sinon le plus récent (pour dire ce qui cloche)."""
    def stamp(f: Path) -> float:
        try:
            return f.stat().st_mtime
        except OSError:
            return 0.0
    files = sorted(_cookie_files(cache_dir), key=stamp, reverse=True)
    return next((f for f in files if cookie_problem(f) is None), files[0] if files else None)


def save_account(cache_dir: Path, data: bytes) -> str | None:
    """Garde le fichier envoyé avec /ximbo-compte (data/plugins/ximbo/cookies.txt), s'il est bon. Sinon : ce qui cloche."""
    folder = cache_dir.parent
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / ".cookies-recu.part"
    part.write_bytes(data)
    part.chmod(0o600)
    _problems.clear()
    if problem := cookie_problem(part):
        part.unlink(missing_ok=True)
        return problem
    part.replace(folder / "cookies.txt")
    return None


def cookie_problem(path: Path) -> str | None:
    """Ce qui cloche dans le fichier, en mots simples ; None s'il est bon."""
    try:
        stamp = path.stat().st_mtime
        if (str(path), stamp) in _problems:
            return _problems[(str(path), stamp)]
        text = path.read_bytes()[:1_000_000].decode("utf-8", "replace").lstrip("\ufeff")
    except OSError as e:
        return f"illisible ({e.strerror or e})"
    problem = None
    if text.lstrip()[:1] in ("[", "{"):
        problem = "c'est du JSON : il faut l'exporter au format « Netscape » (cookies.txt)"
    else:
        names = set()
        for line in text.splitlines():
            line = line.rstrip("\r")
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif not line.strip() or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) == 7 and fields[0].lstrip(".").endswith("youtube.com"):
                names.add(fields[5])
        if not names:
            problem = "aucun cookie de youtube.com dedans : exporte-le pendant que t'es sur youtube.com"
        elif "LOGIN_INFO" not in names or not names & SIGNED_IN:
            problem = "le compte est pas connecté : connecte-toi à YouTube avant d'exporter"
    _problems[(str(path), stamp)] = problem
    return problem


def _cookie_copy(cache_dir: Path) -> Path | None:
    """Une copie à part du cookies.txt pour cet appel : yt-dlp réécrit le fichier en fermant, et plusieurs appels roulent
    en même temps. Les fins de ligne de Windows sont corrigées (sinon YouTube répond « 400 Bad Request »)."""
    source = account_cookies(cache_dir)
    if source is None or cookie_problem(source):
        return None
    data = source.read_bytes().removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
    if not data.lstrip().startswith((b"# Netscape HTTP Cookie File", b"# HTTP Cookie File")):
        data = b"# Netscape HTTP Cookie File\n" + data
    folder = cache_dir / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    copy = folder / f"cookies-{os.getpid()}-{threading.get_ident()}-{time.monotonic_ns()}.txt"
    copy.write_bytes(data)
    copy.chmod(0o600)
    return copy


def _options(cache_dir: Path, **extra) -> dict:
    return {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True, "logger": _YtdlpLog(),
            "cachedir": str(cache_dir), "source_address": "0.0.0.0", **extra}


@contextmanager
def _ytdl(cache_dir: Path, **extra):
    """yt-dlp, connecté au compte Google s'il y a un cookies.txt."""
    import yt_dlp
    options = _options(cache_dir, **extra)
    copy = _cookie_copy(cache_dir)
    if copy is not None:
        options["cookiefile"] = str(copy)
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            yield ydl
    finally:
        if copy is not None:
            copy.unlink(missing_ok=True)


def _search(query: str, cache_dir: Path, count: int = SEARCH_COUNT) -> list[dict]:
    with _ytdl(cache_dir, extract_flat="in_playlist") as ydl:
        info = ydl.extract_info(f"ytsearch{count}:{query}", download=False) or {}
    found = []
    for e in info.get("entries") or []:
        if e and e.get("id"):
            found.append({"id": e["id"], "duration": e.get("duration"), "title": e.get("title"),
                          "channel": e.get("channel") or e.get("uploader"),
                          "live": e.get("live_status") in ("is_live", "is_upcoming") or bool(e.get("is_live"))})
    return found


def _extract(video_id: str, cache_dir: Path) -> dict:
    with _ytdl(cache_dir, format=FORMAT) as ydl:
        return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False) or {}


def _search_songs(query: str, count: int = SEARCH_COUNT) -> list[dict]:
    """Les chansons (pas les vidéos) de YouTube Music : le vrai enregistrement, avec le nom de l'artiste et la durée."""
    from ytmusicapi import YTMusic
    return [{"id": e["videoId"], "duration": e.get("duration_seconds"), "title": e.get("title"),
             "channel": ", ".join(a["name"] for a in e.get("artists") or () if a.get("name"))}
            for e in YTMusic().search(query, filter="songs", limit=count) if e.get("videoId")]


# ---------------------------------------------------------------- la bonne vidéo
PLAIN = str.maketrans({"ø": "o", "œ": "oe", "æ": "ae", "ß": "ss", "ł": "l", "đ": "d"})  # NFKD ne les décompose pas
# « (feat. X) », « - Remastered 2011 », « - Radio Edit »… : Spotify l'écrit, YouTube presque jamais
EXTRA_RE = re.compile(
    r"\s*[(\[][^)\]]*\b(?:feat|ft|featuring|with|avec)\b[^)\]]*[)\]]|\s+(?:feat|ft|featuring)\b.*$"
    r"|\s*[-–(\[]\s*(?:\d{4}\s+)?(?:remaster(?:ed|isé)?|radio edit|single version|album version|original mix|mono|stereo)\b.*$",
    re.I)
# Une autre version de la chanson : à éviter, sauf si c'est justement celle de Spotify
OTHER_VERSION = {"live", "cover", "karaoke", "instrumental", "remix", "nightcore", "slowed", "sped", "8d", "acoustic",
                 "acoustique", "ukulele", "reaction", "tutorial", "tuto", "parodie", "parody", "mashup", "gala", "concert",
                 "spectacle", "teaser"}
# Jamais l'enregistrement original : on passe la chanson plutôt que de jouer ça (« cover » : sauf par l'artiste lui-même)
NOT_THE_SONG = {"karaoke", "instrumental", "nightcore", "slowed", "sped", "8d", "reaction", "tutorial", "tuto", "parodie",
                "parody", "mashup"}
COVER = {"cover", "covers", "reprise"}
LEAD_RE = re.compile(r"\s+(?:[-–—|]|//)\s+")  # « Artiste - Titre »
NEUTRAL = {"official", "officiel", "officielle", "video", "videoclip", "clip", "music", "audio", "lyric", "lyrics", "paroles",
           "visualizer", "hd", "hq", "4k", "topic", "vevo"}


def plain_words(text: str | None) -> list[str]:
    """Les mots d'un titre sans accents, majuscules ni ponctuation : « Jay Scøtt » et « JAY SCOTT » se ressemblent."""
    text = unicodedata.normalize("NFKD", (text or "").casefold().translate(PLAIN))
    return re.findall(r"[^\W_]+", "".join(c for c in text if not unicodedata.combining(c)))


def _covered(wanted: list[str], found: list[str]) -> float:
    """La part du titre voulu qu'on retrouve dans l'autre (0 à 1), en pardonnant une petite faute par mot."""
    whole = "".join(wanted)
    if len(whole) >= 6 and whole in "".join(found):  # « J'ai » et « Jai », « allô toi » et « Allô, toi »
        return 1.0
    left, hits = list(found), 0
    for word in wanted:
        same = next((f for f in left if f == word), None)
        if same is None and len(word) >= 4:
            same = next((f for f in left if SequenceMatcher(None, word, f).ratio() >= 0.8), None)
        if same is not None:
            left.remove(same)
            hits += len(word)
    return hits / len(whole)


def match_score(entry: dict, title: str, author: str | None, length_ms: int | None, *, songs: bool = False) -> float | None:
    """À quel point cette vidéo est la chanson demandée. None = c'est une autre chanson, ou quelqu'un d'autre qui la chante.

    songs : résultats de YouTube Music, où « channel » est l'artiste de l'enregistrement : il doit être le bon."""
    wanted = plain_words(EXTRA_RE.sub("", title)) or plain_words(title)
    found = plain_words(entry.get("title"))
    if not wanted or not found or (covered := _covered(wanted, found)) < 0.75:
        return None
    names = [name for a in (author or "").split(",") if (name := "".join(plain_words(a)))]
    channel = plain_words(entry.get("channel"))

    def said(words: list[str]) -> bool:  # « JayScott89 » contient « Jay Scøtt », mais « M » doit être un mot à part
        return any(name in ("".join(words) if len(name) > 3 else words) for name in names)
    if songs and names and not said(channel):
        return None
    extra = set(found) - set(plain_words(title))
    if extra & NOT_THE_SONG or (extra & COVER and not said(channel)):
        return None
    by_artist = said(found) or said(channel)
    want, duration = (length_ms or 0) / 1000, float(entry.get("duration") or 0)
    gap = abs(duration - want) if want and duration else None
    if gap is not None and not want * 0.6 <= duration <= want * 2 + 60:
        return None  # extrait filmé dans un show, ou compilation d'une heure
    close = gap is not None and gap <= max(7.0, want * 0.05)
    if not by_artist:  # même titre sans l'artiste (« Take Me Home, Country Roads ») : seulement si tout le reste colle
        rest = [w for w in found if w not in NEUTRAL]
        if not close or sum(w in wanted for w in rest) < 0.6 * len(rest):
            return None
    score = 100 * covered + 30 * by_artist + 10 * said(channel)
    if gap is not None:
        score += 25 if gap <= 3 else 18 if close else 8 if gap <= 20 else 0 if gap <= 90 else -15
    versions = (OTHER_VERSION & set(found)) ^ (OTHER_VERSION & set(plain_words(title)))
    lead = LEAD_RE.split(str(entry.get("title")), maxsplit=1)
    if len(lead) > 1 and not said(channel):  # « Triton - Libérez-nous des libéraux (Loco Locass) » : c'est Triton qui chante
        first = [w for w in plain_words(lead[0]) if w not in NEUTRAL]
        if first and not said(first) and _covered(wanted, first) < 0.5:
            score -= 40
    return score - 25 * min(2, len(versions))


def pick(entries: list[dict], length_ms: int | None, title: str, author: str | None = None, *,
         songs: bool = False) -> str | None:
    """La vidéo de cette chanson, ou None : mieux vaut passer une chanson que jouer la mauvaise."""
    best = None
    for rank, entry in enumerate(e for e in entries if e.get("id") and not e.get("live")):
        score = match_score(entry, title, author, length_ms, songs=songs)
        if score is not None and (best is None or score - rank / 2 > best[0]):
            best = (score - rank / 2, entry["id"])
    return best[1] if best else None


@dataclass
class Stream:
    url: str
    headers: dict
    probe: str
    expires: float
    length: int
    title: str
    author: str
    artwork: str | None


def stream_from_info(info: dict, now: float | None = None) -> Stream:
    now = time.time() if now is None else now
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        raise RelayError("c'est un direct (pas pris en charge)")
    url, ext, protocol = info.get("url"), str(info.get("ext") or ""), str(info.get("protocol") or "https")
    probe = PROBES.get(ext)
    if not url or not probe or protocol not in ("https", "http"):
        raise RelayError(f"format audio pas pris en charge ({ext or '?'}, {protocol})")
    expires = now + STREAM_TTL
    expire = parse_qs(urlsplit(url).query).get("expire", [""])[0]
    if expire.isdigit():
        expires = min(expires, int(expire) - 600)
    return Stream(url=url, headers=dict(info.get("http_headers") or {}), probe=probe, expires=expires,
                  length=int(float(info.get("duration") or 0) * 1000), title=str(info.get("title") or ""),
                  author=str(info.get("channel") or info.get("uploader") or ""), artwork=info.get("thumbnail"))


def _short(e: BaseException) -> str:
    text = str(e).replace("ERROR: ", "").strip()
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)  # couleurs du terminal de yt-dlp
    return text.splitlines()[0][:200] if text else type(e).__name__


# ---------------------------------------------------------------- la mémoire des vidéos
def memory_key(meta: dict) -> str:
    """La chanson elle-même (pour Spotify et Deezer : son identifiant), pour retrouver la vidéo déjà choisie."""
    origin, ident = str(meta.get("origin") or ""), str(meta.get("id") or "")
    if origin in MIRRORED and ident:
        return f"{origin}:{ident}"
    query = str(meta.get("query") or search_query(meta.get("author"), meta.get("title")))
    return f"q:{query.casefold()}|{int(meta.get('length') or 0) // 5000}"


class VideoMemory:
    """La vidéo YouTube choisie pour chaque chanson de Spotify ou Deezer, gardée sur le disque du bot.

    Une playlist rejouée, même après un redémarrage, refait pas une recherche YouTube par chanson : il reste juste la
    demande qui donne l'adresse du son. La moitié moins de demandes à YouTube, donc moins de chances qu'il refuse.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._items: OrderedDict[str, tuple[str, float]] = OrderedDict()  # chanson -> (vidéo, quand elle a été choisie)
        self._loaded = False
        self._saving = asyncio.Lock()

    def __len__(self) -> int:
        self._load()
        return len(self._items)

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return  # pas encore de fichier (ou abîmé) : on repart à zéro
        if not isinstance(data, dict) or data.get("match") != MATCH or not isinstance(data.get("videos"), dict):
            return  # vidéos choisies par une autre version de Ximbo : on cherche de nouveau
        now = time.time()
        for key, item in data["videos"].items():
            if (isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and VIDEO_ID_RE.match(item[0])
                    and isinstance(item[1], (int, float)) and now - item[1] < MEMORY_TTL):
                self._items[str(key)] = (item[0], float(item[1]))

    def get(self, key: str) -> str | None:
        self._load()
        item = self._items.get(key)
        if item is None or time.time() - item[1] >= MEMORY_TTL:
            return None
        return item[0]

    def put(self, key: str, video: str) -> None:
        self._load()
        self._items.pop(key, None)
        self._items[key] = (video, time.time())
        while len(self._items) > MEMORY_SIZE:
            self._items.popitem(last=False)  # les plus vieilles d'abord

    def forget(self, key: str) -> bool:
        self._load()
        return self._items.pop(key, None) is not None

    def _write(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_name(self.path.name + ".part")
        part.write_text(text, "utf-8")
        part.replace(self.path)  # d'un coup : un arrêt en plein milieu abîme pas le fichier

    async def save(self) -> None:
        self._load()
        async with self._saving:
            text = json.dumps({"match": MATCH, "videos": {k: [v, int(t)] for k, (v, t) in self._items.items()}},
                              separators=(",", ":"))
            try:
                await asyncio.to_thread(self._write, text)
            except OSError as e:
                log.warning("Mémoire des vidéos pas enregistrée : %s", e)


# ---------------------------------------------------------------- le relais
class YoutubeRelay:
    def __init__(self, cache_dir: Path, *, port: int = 2334, workers: int = 2, auto_update: bool = True) -> None:
        self.cache_dir = cache_dir
        self.auto_update = auto_update
        self.port = port
        self.running = False
        self._streams: OrderedDict[str, Stream] = OrderedDict()
        self.memory = VideoMemory(cache_dir / MEMORY_FILE)
        self._locks: dict[str, asyncio.Lock] = {}
        self._slots = workers
        self._workers = asyncio.Semaphore(workers)  # yt-dlp + deno prennent de la mémoire : pas trop à la fois
        self._blocked_at: float | None = None       # dernier refus de YouTube (None = il répond)
        self._wake = asyncio.Event()                # réveille la mise à jour de yt-dlp dès que YouTube refuse
        self._runner: web.AppRunner | None = None
        self._http: aiohttp.ClientSession | None = None
        self._updater: asyncio.Task | None = None
        self._deno: asyncio.Task | None = None
        self.version = ytdlp_version()

    def url_for(self, video_id: str) -> str:
        return f"http://127.0.0.1:{self.port}/yt/{video_id}"

    @property
    def blocked(self) -> bool:
        """YouTube a refusé le dernier essai (pour toutes les vidéos, pas juste une)."""
        return self._blocked_at is not None and time.time() - self._blocked_at < BLOCK_MEMORY

    @property
    def deno_folder(self) -> Path:
        return self.cache_dir / "deno"

    async def try_youtube(self, video_id: str = "jNQXAC9IVRw") -> str | None:
        """Un essai tout de suite (une vidéo courte qui bouge pas) : None si YouTube donne le son, sinon pourquoi."""
        self._streams.pop(video_id, None)
        try:
            await self.stream(video_id)
        except YoutubeBlocked:
            return "YouTube refuse encore, même avec ce compte"
        except RelayError as e:
            return str(e)
        return None

    def account(self) -> tuple[str, str]:
        """Le compte Google pour YouTube : (« ok », « aucun », « problème » ou « expiré », une phrase pour le panel)."""
        path = account_cookies(self.cache_dir)
        if path is None:
            return "aucun", "sans compte Google"
        if problem := cookie_problem(path):
            return "problème", f"« {path.name} » pas utilisé : {problem}"
        dead = _YtdlpLog.cookies_dead_at
        try:
            if dead and dead > path.stat().st_mtime:
                return "expiré", f"le compte Google de « {path.name} » est plus connecté : refais l'export"
        except OSError:
            pass
        return "ok", f"compte Google connecté (« {path.name} »)"

    async def start(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        app = web.Application()
        app.router.add_get("/yt/{vid}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, "127.0.0.1", self.port).start()
        except OSError:
            await self._runner.cleanup()
            self._runner = None
            raise
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)
        self._http = aiohttp.ClientSession(timeout=timeout, auto_decompress=False)
        self.running = True
        if not prepare_deno(self.deno_folder):
            self._deno = asyncio.create_task(self._install_deno())
        if self.auto_update:
            self._updater = asyncio.create_task(self._keep_fresh())
        log.info("Lecture YouTube par yt-dlp %s, %s : relais prêt sur 127.0.0.1:%d", pretty_version(self.version),
                 self.account()[1], self.port)

    async def stop(self) -> None:
        self.running = False
        for task in (self._updater, self._deno):
            if task is not None:
                task.cancel()
        self._updater = self._deno = None
        if self._http is not None:
            await self._http.close()
            self._http = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _install_deno(self) -> None:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600, sock_connect=20)) as http:
                if await install_deno(self.deno_folder, http):
                    prepare_deno(self.deno_folder)
                    log.info("deno prêt : yt-dlp peut répondre aux défis de YouTube")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  (sans deno, yt-dlp marche quand même, moins bien)
            log.warning("deno pas installé (%s) : yt-dlp fera sans, certaines vidéos pourraient échouer", e)

    async def _deno_ready(self) -> None:
        """La première extraction attend deno (téléchargé au démarrage), deux minutes au plus."""
        if self._deno is not None and not self._deno.done():
            await asyncio.wait({self._deno}, timeout=120)

    async def _keep_fresh(self) -> None:
        """Une fois par jour, ou aux heures quand YouTube refuse tout : la dernière version de yt-dlp."""
        stamp = self.cache_dir / "derniere-mise-a-jour-nightly"  # nouveau nom (1.3.1) : passe à la nightly dès le démarrage
        while True:
            every = UPDATE_BLOCKED if self.blocked else UPDATE_EVERY
            try:
                if not stamp.exists() or time.time() - stamp.stat().st_mtime > every:
                    await self.update_ytdlp()
                    stamp.touch()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  (pas de réseau, pip absent… on réessaiera)
                log.debug("Mise à jour de yt-dlp ratée : %s", e)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), UPDATE_BLOCKED if self.blocked else 6 * 3600)
            except TimeoutError:
                pass

    async def update_ytdlp(self) -> str | None:
        """La version « nightly » de yt-dlp (--pre) : yt-dlp la recommande, et ses correctifs pour YouTube arrivent là des
        jours avant la version normale. Seul yt-dlp en profite : pip touche à ses dépendances seulement si elles sont trop
        vieilles. Au redémarrage, Bot Panel la garde (elle respecte requirements.txt)."""
        tmp = self.cache_dir / "tmp"  # pas /tmp : 64 Mo seulement dans Bot Panel
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pip", "install", "--user", "--disable-pip-version-check", "--no-warn-script-location",
                "-q", "-U", "--pre", "yt-dlp[default]", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "TMPDIR": str(tmp)})
            _, err = await asyncio.wait_for(proc.communicate(), 600)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if proc.returncode:
            log.warning("Mise à jour de yt-dlp ratée : %s", err.decode(errors="replace").strip()[-300:])
            return None
        new = ytdlp_version()
        if new and new != self.version:
            for _ in range(self._slots):  # on attend la fin des extractions en cours
                await self._workers.acquire()
            try:
                forget_ytdlp()
            finally:
                for _ in range(self._slots):
                    self._workers.release()
            log.info("yt-dlp mis à jour : %s → %s (déjà utilisé, pas besoin de redémarrer)", pretty_version(self.version),
                     pretty_version(new))
            self.version = new
        return new

    # ---- recherche et extraction (avec cache) ----
    def _lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            if len(self._locks) > CACHE_SIZE * 2:
                for k in [k for k, lock in self._locks.items() if not lock.locked()]:
                    del self._locks[k]
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def _refused(self, what: str) -> YoutubeBlocked:
        if not self.blocked:  # une seule ligne dans la console, pas une par chanson
            state, account = self.account()
            hint = ("" if state == "ok" else " Pour régler ça : un cookies.txt d'un compte Google dans le dossier du bot "
                                             "(voir le README de Ximbo).")
            log.warning("YouTube refuse le son au bot (« Sign in to confirm you're not a bot »), à partir de %s. La file est "
                        "gardée ; yt-dlp %s, %s.%s", what, pretty_version(self.version), account, hint)
            self._wake.set()
        self._blocked_at = time.time()
        return YoutubeBlocked()

    async def _search_youtube(self, query: str) -> list[dict]:
        async with self._workers:
            try:
                return await asyncio.to_thread(_search, query, self.cache_dir)
            except Exception as e:  # noqa: BLE001  (yt-dlp lève toutes sortes d'erreurs)
                if BLOCK_RE.search(str(e)):
                    raise self._refused(f"la recherche {query!r}") from e
                log.warning("Recherche YouTube ratée pour %r : %s", query, _short(e))
                raise RelayError(f"recherche YouTube ratée ({_short(e)})") from e

    async def _search_music(self, query: str) -> list[dict] | None:
        """Les chansons de YouTube Music. None = il répond pas en ce moment (on cherche sur YouTube, sans le retenir)."""
        async with self._workers:
            try:
                return await asyncio.to_thread(_search_songs, query)
            except Exception as e:  # noqa: BLE001  (réseau, page changée, librairie absente…)
                log.warning("Recherche YouTube Music ratée pour %r : %s", query, _short(e))
                return None

    async def find(self, meta: dict, *, skip: str | None = None) -> str:
        """La vidéo YouTube de cette chanson (titre, artiste et durée de Spotify ou Deezer) : déjà choisie, sinon cherchée.

        skip : une vidéo qui se lit pas, à pas reprendre."""
        key = memory_key(meta)
        if video := self.memory.get(key):
            return video
        async with self._lock("q:" + key):
            if video := self.memory.get(key):
                return video
            title, author, length_ms = str(meta.get("title") or ""), meta.get("author") or None, meta.get("length") or None
            query = str(meta.get("query") or search_query(author, title))
            music = await self._search_music(f"{(author or '').split(',')[0]} {title}".strip())
            if video := pick([e for e in music or [] if e["id"] != skip], length_ms, title, author, songs=True):
                self.memory.put(key, video)
                await self.memory.save()
                return video
            await self._deno_ready()
            for attempt in dict.fromkeys((query, f"{author or ''} {title}".strip())):  # sans « audio » si rien ne colle
                found = [e for e in await self._search_youtube(attempt) if e.get("id") != skip]
                video = pick(found, length_ms, title, author)
                if video is not None:
                    break
            if video is None:
                raise RelayError("pas trouvée sur YouTube")
            if music is not None:  # sinon, on redemandera à YouTube Music la prochaine fois
                self.memory.put(key, video)
                await self.memory.save()
            return video

    async def _extract_info(self, video_id: str) -> dict:
        for last in ((True,) if self.blocked else (False, True)):
            async with self._workers:
                try:
                    info = await asyncio.to_thread(_extract, video_id, self.cache_dir)
                except Exception as e:  # noqa: BLE001
                    if not BLOCK_RE.search(str(e)):
                        log.warning("yt-dlp n'a pas pu lire %s : %s", video_id, _short(e))
                        raise RelayError(_short(e)) from e
                    if last:
                        raise self._refused(video_id) from e
                else:
                    if self.blocked:
                        log.info("YouTube redonne le son")
                    self._blocked_at = None
                    return info
            await asyncio.sleep(BLOCK_RETRY)
        raise AssertionError("jamais atteint")

    async def stream(self, video_id: str, *, refresh: bool = False) -> Stream:
        if not VIDEO_ID_RE.match(video_id):
            raise RelayError("vidéo YouTube invalide")
        async with self._lock("v:" + video_id):
            cached = self._streams.get(video_id)
            if cached and not refresh and cached.expires > time.time():
                self._streams.move_to_end(video_id)
                return cached
            await self._deno_ready()
            stream = stream_from_info(await self._extract_info(video_id))
            self._streams[video_id] = stream
            while len(self._streams) > CACHE_SIZE:
                self._streams.popitem(last=False)
            return stream

    async def _video_of(self, meta: dict) -> tuple[str, bool]:
        """La vidéo de la chanson, et si elle avait été choisie avant (playlist sauvée, mémoire du bot) plutôt qu'à l'instant."""
        video = meta.get("video")
        if video and (meta.get("origin", "youtube") == "youtube" or meta.get("match") == MATCH):
            return video, True
        if remembered := self.memory.get(memory_key(meta)):
            return remembered, True
        return await self.find(meta), False  # pas encore cherchée, ou choisie par une vieille version (playlist sauvée)

    async def prepare(self, track: wavelink.Playable) -> wavelink.Playable | None:
        """La piste à donner à Lavalink (relayée), ou None s'il la joue lui-même. Lève RelayError."""
        meta = meta_of(track)
        if meta is None:
            return None
        video, _ = await self._video_of(meta)
        try:
            stream = await self.stream(video)
        except YoutubeBlocked:
            raise
        except RelayError as e:
            if meta.get("origin") not in MIRRORED:
                raise
            # vidéo retirée de YouTube, privée ou bloquée ici : on en cherche une autre
            log.info("La vidéo %s de « %s » se lit plus (%s) : nouvelle recherche", video, meta.get("title"), e)
            if self.memory.get(key := memory_key(meta)) == video:
                self.memory.forget(key)
            video = await self.find(meta, skip=video)
            stream = await self.stream(video)
        meta["video"], meta["match"] = video, MATCH
        meta["length"] = meta.get("length") or stream.length
        meta["title"] = meta.get("title") or stream.title
        meta["author"] = meta.get("author") or stream.author
        meta["artwork"] = meta.get("artwork") or stream.artwork
        meta["uri"] = meta.get("uri") or f"https://www.youtube.com/watch?v={video}"
        meta.setdefault("origin", "youtube")
        return make_playable(meta, url=self.url_for(video), probe=stream.probe, source="youtube", identifier=video,
                             extras=dict(track.extras))

    async def warm(self, track: wavelink.Playable) -> None:
        """Prépare la prochaine chanson pendant que la courante joue (sinon ~3 s de silence entre les deux)."""
        try:
            meta = meta_of(track)
            if meta is None or self.blocked:  # quand YouTube refuse, on n'insiste pas
                return
            video, _ = await self._video_of(meta)
            await self.stream(video)
        except Exception as e:  # noqa: BLE001  (on réessaiera au moment de la jouer)
            log.debug("Préparation de %s ratée : %s", track.title, e)

    # ---- le serveur que Lavalink lit ----
    async def _handle(self, request: web.Request) -> web.StreamResponse:
        video_id = request.match_info["vid"]
        if not VIDEO_ID_RE.match(video_id) or self._http is None:
            return web.Response(status=404)
        wanted = request.headers.get("Range")
        for attempt in range(2):
            try:
                stream = await self.stream(video_id, refresh=attempt > 0)
            except RelayError as e:
                return web.Response(status=502, text=str(e))
            headers = {**stream.headers, "Range": wanted or "bytes=0-", "Accept-Encoding": "identity"}
            try:
                upstream = await self._http.get(stream.url, headers=headers)
            except (aiohttp.ClientError, TimeoutError) as e:
                log.warning("YouTube ne répond pas pour %s : %s", video_id, e)
                return web.Response(status=502)
            if upstream.status in (401, 403, 404, 410) and attempt == 0:
                upstream.release()  # adresse expirée ou refusée : on l'oublie et on en redemande une
                self._streams.pop(video_id, None)
                continue
            if upstream.status not in (200, 206):
                log.warning("YouTube répond HTTP %d pour %s", upstream.status, video_id)
                upstream.release()
                return web.Response(status=502)
            response = web.StreamResponse(status=upstream.status if wanted else 200)
            response.headers["Content-Type"] = upstream.headers.get("Content-Type", "application/octet-stream")
            response.headers["Accept-Ranges"] = "bytes"
            if wanted and upstream.headers.get("Content-Range"):
                response.headers["Content-Range"] = upstream.headers["Content-Range"]
            if (size := upstream.headers.get("Content-Length", "")).isdigit():
                response.content_length = int(size)
            try:
                await response.prepare(request)
                async for chunk in upstream.content.iter_chunked(1 << 16):
                    await response.write(chunk)
            except (ConnectionError, aiohttp.ClientError, TimeoutError):
                pass  # Lavalink a fermé (titre passé, avance rapide) ou YouTube a coupé : Lavalink se reconnecte
            finally:
                upstream.release()
            return response
        return web.Response(status=502)
