"""Ximbo 1.2 : l'audio YouTube vient de yt-dlp (comme bot LeQueb), relayé à Lavalink par un serveur local,
et les liens Spotify/Deezer sont lus sans clé d'API (spotifyscraper, API publique de Deezer).
Ximbo 1.3 : le titre et l'artiste de Spotify décident de la vidéo, les titres écrits passent par Spotify, et la file
est gardée quand YouTube refuse tout (« Sign in to confirm you're not a bot »)."""
import asyncio
import base64
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from pathlib import Path
from aiohttp import web
from aiohttp.test_utils import TestServer

from tests.ngbot import Member, ng_bot

wavelink = pytest.importorskip("wavelink")

from plugins.ximbo import links  # noqa: E402
from plugins.ximbo import relay as R  # noqa: E402
from plugins.ximbo.common import source_label  # noqa: E402

# Produites par un vrai Lavalink 4.2.2 (/v4/loadtracks sur un fichier servi en http) : l'encodeur doit les refaire
LAVALINK_WEBM = ("QAAAhQMADVVua25vd24gdGl0bGUADlVua25vd24gYXJ0aXN0AAAAAAAAF3gAHGh0dHA6Ly8xMjcuMC4wLjE6ODA3Ny9hLndlYm0AAQAc"
                 "aHR0cDovLzEyNy4wLjAuMTo4MDc3L2Eud2VibQAAAARodHRwAA1tYXRyb3NrYS93ZWJtAAAAAAAAAAA=")
LAVALINK_M4A = ("QAAAeQMADVVua25vd24gdGl0bGUADlVua25vd24gYXJ0aXN0AAAAAAAAF4cAG2h0dHA6Ly8xMjcuMC4wLjE6ODA3Ny9hLm00YQABABto"
                "dHRwOi8vMTI3LjAuMC4xOjgwNzcvYS5tNGEAAAAEaHR0cAADbXA0AAAAAAAAAAA=")


def lavasrc_track(source="spotify", ident="5ZhmgObwrdS8l5e2Ft6OzD", *, stream=False, title="Mécaniques générales",
                  author="Patrice Michaud", length=197_000):
    return wavelink.Playable({
        "encoded": "QAAA", "pluginInfo": {}, "userData": {"requester": 5},
        "info": {"identifier": ident, "isSeekable": True, "author": author, "length": length, "isStream": stream,
                 "position": 0, "title": title, "uri": f"https://open.spotify.com/track/{ident}",
                 "artworkUrl": "https://i.scdn.co/image/a", "isrc": "CAUM71500001", "sourceName": source}})


def decode_strings(encoded: str) -> list[str]:
    """Les textes d'une piste lavaplayer (titre, artiste, adresse…), pour vérifier ce qu'on donne à Lavalink."""
    data = base64.b64decode(encoded)
    header = struct.unpack(">i", data[:4])[0]
    assert header >> 30 == 1 and header & 0x3FFFFFFF == len(data) - 4 and data[4] == 3
    pos, out = 5, []

    def utf():
        nonlocal pos
        (n,) = struct.unpack(">H", data[pos:pos + 2])
        raw = data[pos + 2:pos + 2 + n]
        pos += 2 + n
        return raw.replace(b"\xc0\x80", b"\x00").decode("utf-8", "surrogatepass").encode("utf-16", "surrogatepass").decode("utf-16")

    out += [utf(), utf()]
    pos += 8  # durée
    out.append(utf())
    pos += 1  # direct ?
    for _ in range(3):
        present = data[pos]
        pos += 1
        out.append(utf() if present else None)
    out += [utf(), utf()]
    return out


# ---------------------------------------------------------------- pistes lavaplayer
def test_encoder_matches_lavalink():
    url = "http://127.0.0.1:8077/a.webm"
    assert R.encode_http_track(title="Unknown title", author="Unknown artist", length=6008, url=url, uri=url) == LAVALINK_WEBM
    url = "http://127.0.0.1:8077/a.m4a"
    assert R.encode_http_track(title="Unknown title", author="Unknown artist", length=6023, url=url, uri=url,
                               probe="mp4") == LAVALINK_M4A
    # UTF-8 « modifié » de Java : accents normaux, émoji en paire de substitution, NUL sur 2 octets
    assert R._java_utf("é") == b"\x00\x02\xc3\xa9"
    assert R._java_utf("🎸") == b"\x00\x06\xed\xa0\xbc\xed\xbe\xb8"
    assert R._java_utf("a\x00") == b"\x00\x03a\xc0\x80"
    enc = R.encode_http_track(title="Ça 🎸", author="Émilie", length=1, url="http://x/yt/a", isrc="CA1")
    assert decode_strings(enc) == ["Ça 🎸", "Émilie", "http://x/yt/a", None, None, "CA1", "http", "matroska/webm"]


def test_meta_of_and_playables():
    yt = lavasrc_track("youtube", "dQw4w9WgXcQ", title="Vidéo", author="Chaîne")
    assert R.meta_of(yt)["video"] == "dQw4w9WgXcQ"
    sp = R.meta_of(lavasrc_track())
    assert sp["query"] == "Patrice Michaud - Mécaniques générales audio" and sp["length"] == 197_000 and "video" not in sp
    assert R.meta_of(lavasrc_track("soundcloud")) is None          # Lavalink le joue lui-même
    assert R.meta_of(lavasrc_track("youtube", "dQw4w9WgXcQ", stream=True)) is None  # les directs aussi

    meta = links.song("spotify", title="Titre", artists="Artiste", length_ms=180_000, uri="https://open.spotify.com/track/x",
                      ident="x" * 22, artwork="https://img")
    pending = R.pending_playable(meta, port=2334, extras={"requester": 9})
    assert pending.source == "spotify" and pending.title == "Titre" and pending.length == 180_000
    assert pending.extras.requester == 9 and R.meta_of(pending)["query"] == "Artiste - Titre audio"
    assert source_label(pending) == "🟢 Spotify"


def test_pick_and_stream_info():
    entries = [{"id": i, "title": "Patrice Michaud - Mécaniques générales", "duration": d, "live": live}
               for i, d, live in (("aaaaaaaaaaa", 260, False), ("bbbbbbbbbbb", 199, False), ("ccccccccccc", 197, True))]
    song = ("Mécaniques générales", "Patrice Michaud")
    assert R.pick(entries, 197_000, *song) == "bbbbbbbbbbb"      # la bonne durée, pas le premier résultat ni un direct
    assert R.pick(entries, None, *song) == "aaaaaaaaaaa" and R.pick([], 1, *song) is None

    s = R.stream_from_info({"url": "https://rr1---sn.googlevideo.com/videoplayback?expire=2000000000&x=1", "ext": "webm",
                            "protocol": "https", "duration": 197.4, "http_headers": {"User-Agent": "UA"},
                            "title": "T", "channel": "C", "thumbnail": "https://i.ytimg.com/x.jpg"}, now=1_999_990_000)
    assert s.probe == "matroska/webm" and s.length == 197_400 and s.headers == {"User-Agent": "UA"}
    assert s.expires == 2_000_000_000 - 600
    assert R.stream_from_info({"url": "https://g/v", "ext": "m4a"}).probe == "mp4"
    with pytest.raises(R.RelayError, match="direct"):
        R.stream_from_info({"url": "https://g/v", "ext": "webm", "is_live": True})
    with pytest.raises(R.RelayError, match="format"):
        R.stream_from_info({"url": "https://g/m.m3u8", "ext": "mp4", "protocol": "m3u8_native"})


# Vrais résultats de YouTube (20 déc. 2026) pour les 5 premières chansons de la playlist « All queb » :
# la 1.2 choisissait selon la durée seulement, et jouait « On my way » pour « Take Me Home »
JAY = [("91p2kgz5dMA", "Jay Scøtt - Take Me Home", "JayScott89", 256),
       ("dhL87WAYnqQ", "Gala Adisq 2022 - Jay Scøtt (Take me Home)", "Brazz Official Demonetize Channel", 96),
       ("Wr9n0GpWCpY", "Jay Scøtt - On my way", "JayScott89", 197),
       ("29wHKMPqNYk", "Jay Scøtt - Woodstock", "JayScott89", 182),
       ("uu7j_xljCRY", "John Denver - Take Me Home, Country Roads (Lyrics)", "7clouds", 190),
       ("_ihg1CdSqTo", "Elijah Scott - Take Me Home (Official Music Video)", "Elijah Scott", 143),
       ("jiq7mV9rQQI", "Take me Home Jay scott cover", "Tristan Cyr", 174),
       ("518v2EvKk28", "Jay Scøtt - J'ai besoin d'un break", "JayScott89", 189),
       ("BR-2iQ4at0I", "Jay Scøtt - Broken", "JayScott89", 299),
       ("dWHe6i8Oe1o", "Jay Scøtt - Buzzé (Version karaoké)", "JayScott89", 146),
       ("Y0HoZiGU1Gs", "Jay Scøtt - Buzzé – Poirier - Remix // Visualizer officiel", "JayScott89 and 117 Records", 157),
       ("qjFGFkqHGFQ", "Jay Scøtt - Buzzé", "JayScott89", 134),
       ("QPlzYN_36Ow", "Jay Scøtt - Un peu trop vite (Son Premier Grand Spectacle @ Club Soda)", "JayScott89", 250),
       ("WAdENDrs96g", "Jay Scott - Un peu trop vite (Terrebonne 2025)", "Sam Leblanc", 98)]
JAY = [{"id": i, "title": t, "channel": c, "duration": d, "live": False} for i, t, c, d in JAY]


@pytest.mark.parametrize(("title", "seconds", "video"), [
    ("J'ai besoin d'un break", 189, "518v2EvKk28"), ("Un peu trop vite", 192, "QPlzYN_36Ow"), ("Buzzé", 130, "qjFGFkqHGFQ"),
    ("Woodstock", 178, "29wHKMPqNYk"), ("Take Me Home", 186, "91p2kgz5dMA"), ("On my way", 193, "Wr9n0GpWCpY")])
def test_the_spotify_title_decides(title, seconds, video):
    for results in (JAY, JAY[::-1]):  # peu importe l'ordre de YouTube
        assert R.pick(results, seconds * 1000, title, "Jay Scøtt") == video


def test_never_the_wrong_song():
    def pick(title, author, seconds, *videos):
        return R.pick([{"id": str(n), "title": t, "channel": c, "duration": d} for n, (t, c, d) in enumerate(videos)],
                      seconds * 1000, title, author)
    without = [e for e in JAY if "Take" not in e["title"] or "John" in e["title"] or "Elijah" in e["title"]]
    assert R.pick(without, 186_000, "Take Me Home", "Jay Scøtt") is None  # la vraie manque : on passe, sans jouer John Denver
    assert pick("Désolé", "Jay Scøtt", 173, ("Jay Scott - Desole", "x", 173)) == "0"                   # accents, ø
    assert pick("Hawaiienne", "Les Trois Accords", 149, ("Les Trois Accords - Hawaïenne", "x", 151)) == "0"  # une faute
    assert pick("Passe-Moé La Puck", "Les Colocs", 207, ("PASSE MOE LA PUCK", "LesColocsVEVO", 209)) == "0"
    assert pick("Copilote (feat. Jay Scøtt)", "FouKi", 212, ("FouKi X Jay Scøtt - Copilote", "7ième Ciel", 280)) == "0"
    assert pick("Le but - Remastered 2015", "Loco Locass", 322, ("Loco Locass - Le But", "Audiogram", 325)) == "0"
    assert pick("Julie", "Les Colocs", 248, ("Julie", "Musique d'ici", 248), ("Julie", "Autre groupe", 190)) == "0"
    assert pick("Julie", "Les Colocs", 248, ("Julie", "Autre groupe", 190)) is None       # même titre, autre chanson
    assert pick("Mexico", "Kaïn", 216, ("Kaïn - Mexico (1 heure)", "Kaïn", 3600)) is None  # boucle d'une heure
    assert pick("Mama Sam", "-M-", 200, ("Mama Sam par mes amis", "Chorale", 260)) is None  # « M » : pas dans n'importe quoi
    assert pick("Mexico - Live", "Kaïn", 216, ("Kaïn - Mexico", "Kaïn", 216), ("Kaïn - Mexico (Live)", "Kaïn", 230)) == "1"


def test_ytdlp_format_prefers_direct_opus():
    yt_dlp = pytest.importorskip("yt_dlp")
    formats = [
        {"format_id": "140", "ext": "m4a", "acodec": "mp4a.40.2", "vcodec": "none", "protocol": "https", "abr": 129, "url": "u140"},
        {"format_id": "251", "ext": "webm", "acodec": "opus", "vcodec": "none", "protocol": "https", "abr": 135, "url": "u251"},
        {"format_id": "233", "ext": "mp4", "acodec": "mp4a.40.2", "vcodec": "none", "protocol": "m3u8_native", "abr": 192, "url": "u233"},
    ]
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        chosen = list(ydl.build_format_selector(R.FORMAT)({"formats": formats, "has_merged_format": False}))
    assert chosen[0]["format_id"] == "251"
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        chosen = list(ydl.build_format_selector(R.FORMAT)({"formats": [formats[0], formats[2]], "has_merged_format": False}))
    assert chosen[0]["format_id"] == "140"  # pas de webm : le m4a direct, jamais le HLS


@pytest.fixture(autouse=True)
def no_music(monkeypatch):
    """YouTube Music répond, mais sans résultat (jamais le vrai réseau dans les tests)."""
    async def nothing(self, query):
        return []
    monkeypatch.setattr(R.YoutubeRelay, "_search_music", nothing)


def found(*rows):
    return [{"id": i, "title": t, "channel": c, "duration": d, "live": False} for i, t, c, d in rows]


# Les vrais résultats de YouTube (30 décembre 2026) : l'original y est pas, ou pas en premier
@pytest.mark.parametrize("title, artist, seconds, rows, good", [
    ("Comme dans l'temps", "Kaïn", 167, [("zZU7wTcg698", "Embarque ma belle", "Kaïn", 233),
                                          ("V6ZRxyN45dk", "kaincomme dans l'temps cover", "Keven Nadeau", 175)], None),
    ("Take Me Home", "Jay Scøtt", 186, [("aaaaaaaaaaa", "Take me Home Jay scott cover", "Tristan Cyr ", 174)], None),
    ("DOWN", "Jay Scøtt", 163, [("gBoSpb4gnpg", "JayScott89 - Jay Scøtt - DOWN (Version karaoké)", "JayScott89", 176)], None),
    ("J'te gâte all dressed", "Bleu Jeans Bleu", 246,
     [("bbbbbbbbbbb", "J'te gâte All dressed / What's Up Burma Street Band -  Bleu Jeans Bleu et 4 Non Blondes Cover",
       "Burma Street Band", 263)], None),
    ("Libérez-Nous Des Libéraux", "Loco Locass", 364,
     [("2fUjyldeCKk", "Triton - Libérez-Nous Des Libéraux (Loco Locass)", "Triton Music Band", 355),
      ("azy-dUhf6yo", "Loco Locass - Libérez-nous des libéraux - TRENTE", "Audiogram", 301)], "azy-dUhf6yo"),
    ("Hallelujah (Cover)", "Jay Scøtt", 200, [("ccccccccccc", "Jay Scøtt - Hallelujah (cover)", "JayScott89", 201)], "ccccccccccc"),
])
def test_covers_are_not_the_song(title, artist, seconds, rows, good):
    assert R.pick(found(*rows), seconds * 1000, title, artist) == good


def test_youtube_music_needs_the_right_artist():
    rows = found(("karaokexxxx", "Comme dans l'temps", "Karaoké Québec", 167), ("oMO_v_SWP04", "Comme dans l'temps", "Kaïn", 168),
                 ("nzXequdJJPk", "Adam et Ève", "Kaïn", 200))
    assert R.pick(rows, 167_000, "Comme dans l'temps", "Kaïn", songs=True) == "oMO_v_SWP04"
    assert R.pick(rows[:1], 167_000, "Comme dans l'temps", "Kaïn", songs=True) is None


async def test_youtube_music_first_then_youtube(tmp_path):
    meta = links.song("spotify", title="Comme dans l'temps", artists="Kaïn, Invité", length_ms=167_000, uri=None, ident="k" * 22)
    music = found(("oMO_v_SWP04", "Comme dans l'temps", "Kaïn", 168))
    youtube = found(("yyyyyyyyyyy", "Kaïn - Comme dans l'temps", "Kaïn", 168))
    asked = []

    def relay(songs):
        rel = R.YoutubeRelay(tmp_path / str(len(asked)), port=0, auto_update=False)

        async def search_music(query):
            asked.append(("music", query))
            return songs

        async def search_youtube(query):
            asked.append(("youtube", query))
            return youtube
        rel._search_music, rel._search_youtube = search_music, search_youtube
        return rel
    rel = relay(music)
    assert await rel.find(meta) == "oMO_v_SWP04" and asked == [("music", "Kaïn Comme dans l'temps")]
    assert rel.memory.get(R.memory_key(meta)) == "oMO_v_SWP04"
    assert await rel.find({**meta, "id": "z" * 22}, skip="oMO_v_SWP04") == "yyyyyyyyyyy"  # celle-là se lit pas : une autre
    rel = relay([])                                                     # pas dans YouTube Music : YouTube, et on le retient
    assert await rel.find(meta) == "yyyyyyyyyyy" and rel.memory.get(R.memory_key(meta)) == "yyyyyyyyyyy"
    rel = relay(None)                                                   # YouTube Music en panne : on redemandera la prochaine fois
    assert await rel.find(meta) == "yyyyyyyyyyy" and rel.memory.get(R.memory_key(meta)) is None


def test_youtube_music_results_are_read(monkeypatch):
    ytmusicapi = pytest.importorskip("ytmusicapi")

    class Fake:
        def search(self, query, filter, limit):
            assert (query, filter) == ("Kaïn Mexico", "songs")
            return [{"videoId": None, "title": "retirée"},
                    {"videoId": "mmmmmmmmmmm", "title": "Mexico", "artists": [{"name": "Kaïn"}, {"name": "Ami"}], "duration_seconds": 217}]
    monkeypatch.setattr(ytmusicapi, "YTMusic", Fake)
    assert R._search_songs("Kaïn Mexico") == [{"id": "mmmmmmmmmmm", "duration": 217, "title": "Mexico", "channel": "Kaïn, Ami"}]


# ---------------------------------------------------------------- le relais
async def test_prepare_finds_video_and_keeps_metadata(tmp_path):
    rel = R.YoutubeRelay(tmp_path, port=2334, auto_update=False)
    searches = []

    async def fake_search(query, cache_dir, count=10):
        searches.append(query)
        return [{"id": "aaaaaaaaaaa", "title": "Kerosene", "channel": "Patrice Michaud", "duration": 197},
                {"id": "bbbbbbbbbbb", "title": "Mécaniques générales", "channel": "Patrice Michaud", "duration": 198}]
    extract = {"url": "https://g/v?expire=9999999999", "ext": "webm", "protocol": "https", "duration": 198,
               "title": "Vidéo YouTube", "channel": "Chaîne", "thumbnail": "https://i.ytimg.com/b.jpg"}

    def run(func, *args):
        return fake_search(*args) if func is R._search else asyncio.sleep(0, extract)
    orig = asyncio.to_thread
    asyncio.to_thread = run
    try:
        ready = await rel.prepare(lavasrc_track())
        again = await rel.prepare(lavasrc_track())   # recherche et adresse en cache
    finally:
        asyncio.to_thread = orig
    assert searches == ["Patrice Michaud - Mécaniques générales audio"]
    assert ready.source == "youtube" and ready.identifier == "bbbbbbbbbbb"
    assert ready.title == "Mécaniques générales" and ready.author == "Patrice Michaud" and ready.length == 197_000
    assert ready.uri == "https://open.spotify.com/track/5ZhmgObwrdS8l5e2Ft6OzD" and ready.extras.requester == 5
    assert decode_strings(ready.encoded)[2] == "http://127.0.0.1:2334/yt/bbbbbbbbbbb"
    assert source_label(ready) == "🟢 Spotify · audio YouTube"
    assert R.meta_of(ready)["video"] == "bbbbbbbbbbb" and again.identifier == "bbbbbbbbbbb"
    assert await rel.prepare(lavasrc_track("soundcloud")) is None


BOT_CHECK = ("ERROR: [youtube] Wr9n0GpWCpY: Sign in to confirm you’re not a bot. This helps protect our community. "
             "Use --cookies-from-browser or --cookies for the authentication.")


async def test_youtube_refusal_stops_everything(tmp_path, monkeypatch, caplog):
    rel = R.YoutubeRelay(tmp_path, port=0, auto_update=False)
    calls, answers = [], []

    def extract(video_id, cache_dir):
        calls.append(video_id)
        answer = answers.pop(0) if answers else BOT_CHECK
        if isinstance(answer, str):
            raise RuntimeError(answer)
        return answer
    good = {"url": "https://g/v", "ext": "webm", "duration": 10}
    monkeypatch.setattr(R, "_extract", extract)
    monkeypatch.setattr(R, "BLOCK_RETRY", 0)
    with pytest.raises(R.YoutubeBlocked, match="demande une connexion"):
        await rel.stream("Wr9n0GpWCpY")
    assert len(calls) == 2 and rel.blocked and rel._wake.is_set()       # un seul nouvel essai, puis on arrête
    with pytest.raises(R.YoutubeBlocked):
        await rel.stream("29wHKMPqNYk")
    assert len(calls) == 3                                              # déjà refusé : un essai suffit
    await rel.warm(lavasrc_track("youtube", "dQw4w9WgXcQ"))
    assert len(calls) == 3                                              # et rien n'est préparé d'avance
    assert sum("YouTube refuse" in r.message for r in caplog.records) == 1  # une ligne dans la console, pas une par chanson
    answers.append(good)
    assert (await rel.stream("29wHKMPqNYk")).probe == "matroska/webm" and not rel.blocked
    answers += [BOT_CHECK, good]                                        # refus passager : la chanson joue quand même
    assert await rel.stream("Wr9n0GpWCpY") and not rel.blocked
    answers.append("ERROR: [youtube] x: Sign in to confirm your age. This video may be inappropriate for some users.")
    with pytest.raises(R.RelayError) as e:
        await rel.stream("dQw4w9WgXcQ")
    assert not isinstance(e.value, R.YoutubeBlocked) and not rel.blocked  # cette vidéo-là seulement


async def test_old_saved_playlists_get_the_right_video(tmp_path):
    rel = R.YoutubeRelay(tmp_path, port=0, auto_update=False)
    meta = links.song("spotify", title="Take Me Home", artists="Jay Scøtt", length_ms=186_000, uri=None, ident="x" * 22)
    asked = []

    async def search(query):
        asked.append(query)
        return JAY if len(asked) > 1 else []                            # rien avec « audio » : on réessaie sans
    rel._search_youtube = search
    assert await rel._video_of({**meta, "video": "Wr9n0GpWCpY"}) == ("91p2kgz5dMA", False)  # choisie par la 1.2 : on recherche
    assert asked == ["Jay Scøtt - Take Me Home audio", "Jay Scøtt Take Me Home"]
    assert await rel._video_of({**meta, "video": "91p2kgz5dMA", "match": R.MATCH}) == ("91p2kgz5dMA", True)
    assert len(asked) == 2
    assert await rel._video_of({"origin": "youtube", "video": "dQw4w9WgXcQ"}) == ("dQw4w9WgXcQ", True)  # lien YouTube : tel quel


async def test_videos_are_remembered_across_restarts(tmp_path, monkeypatch):
    import json
    import time

    meta = links.song("spotify", title="Take Me Home", artists="Jay Scøtt", length_ms=186_000, uri=None, ident="a" * 22)
    asked = []

    async def search(query):
        asked.append(query)
        return JAY

    def relay():
        rel = R.YoutubeRelay(tmp_path, port=0, auto_update=False)
        rel._search_youtube = search
        return rel
    assert await relay().find(meta) == "91p2kgz5dMA" and len(asked) == 1
    saved = json.loads((tmp_path / "videos.json").read_text())
    assert saved == {"match": R.MATCH, "videos": {"spotify:" + "a" * 22: ["91p2kgz5dMA", saved["videos"]["spotify:" + "a" * 22][1]]}}
    again = relay()                                                     # le bot redémarre : aucune nouvelle recherche
    assert await again._video_of(meta) == ("91p2kgz5dMA", True) and len(asked) == 1 and len(again.memory) == 1
    saved["match"] = R.MATCH - 1                                        # choisies par une autre version : on recherche
    (tmp_path / "videos.json").write_text(json.dumps(saved))
    assert await relay()._video_of(meta) == ("91p2kgz5dMA", False) and len(asked) == 2
    (tmp_path / "videos.json").write_text("{abîmé")                     # fichier abîmé : on repart à zéro, sans planter
    assert len(R.VideoMemory(tmp_path / "videos.json")) == 0
    memory = R.VideoMemory(tmp_path / "autre.json")
    memory.put("vieille", "91p2kgz5dMA")
    memory._items["vieille"] = ("91p2kgz5dMA", time.time() - R.MEMORY_TTL - 1)
    assert memory.get("vieille") is None                                # trois mois plus tard : on revérifie
    monkeypatch.setattr(R, "MEMORY_SIZE", 3)
    for n in range(5):
        memory.put(f"chanson{n}", "91p2kgz5dMA")
    assert len(memory) == 3 and memory.get("chanson0") is None and memory.get("chanson4") == "91p2kgz5dMA"
    await memory.save()
    assert list(json.loads((tmp_path / "autre.json").read_text())["videos"]) == ["chanson2", "chanson3", "chanson4"]
    assert not (tmp_path / "autre.json.part").exists()


async def test_removed_video_is_searched_again(tmp_path, monkeypatch):
    rel = R.YoutubeRelay(tmp_path, port=2334, auto_update=False)
    meta = links.song("spotify", title="Take Me Home", artists="Jay Scøtt", length_ms=186_000, uri=None, ident="b" * 22)
    rel.memory.put(R.memory_key(meta), "Wr9n0GpWCpY")                   # trouvée la semaine passée, retirée depuis
    searched, extracted = [], []

    async def search(query):
        searched.append(query)
        return JAY

    def extract(video_id, cache_dir):
        extracted.append(video_id)
        if video_id in ("Wr9n0GpWCpY", "dQw4w9WgXcQ"):
            raise RuntimeError(f"ERROR: [youtube] {video_id}: Video unavailable. This video has been removed by the uploader")
        return {"url": "https://g/v?expire=9999999999", "ext": "webm", "protocol": "https", "duration": 186}
    rel._search_youtube = search
    monkeypatch.setattr(R, "_extract", extract)
    ready = await rel.prepare(R.pending_playable(meta, port=2334))
    assert ready.identifier == "91p2kgz5dMA" and extracted == ["Wr9n0GpWCpY", "91p2kgz5dMA"] and len(searched) == 1
    assert rel.memory.get(R.memory_key(meta)) == "91p2kgz5dMA"
    with pytest.raises(R.RelayError, match="unavailable"):              # lien YouTube direct : rien à chercher à la place
        await rel.prepare(lavasrc_track("youtube", "dQw4w9WgXcQ"))
    assert len(searched) == 1


COOKIES = ("# Netscape HTTP Cookie File\r\n"
           "# This is a generated file! Do not edit.\r\n\r\n"
           ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tLOGIN_INFO\tAFmmF2swRQIhAJ\r\n"
           ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tSAPISID\tabcDEF/ghiJKL\r\n"
           "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1830000000\t__Secure-3PSID\tg.a000xyz\r\n"
           ".youtube.com\tTRUE\t/\tTRUE\t1830000000\tPREF\tf6=40000000&tz=America.Toronto\r\n")


def bot_folders(tmp_path):
    root = tmp_path / "bot"
    cache = root / "data" / "plugins" / "ximbo" / "yt-dlp"
    cache.mkdir(parents=True)
    return root, cache


def test_google_account_cookies_are_found_and_checked(tmp_path):
    root, cache = bot_folders(tmp_path)
    import os
    import time

    assert R.account_cookies(cache) is None
    (root / "notes.txt").write_text(COOKIES, newline="")                # pas un nom de fichier de cookies : ignoré
    assert R.account_cookies(cache) is None
    exported = root / "www.youtube.com_cookies.txt"                    # le nom que l'extension donne : pas à renommer
    exported.write_text(COOKIES, newline="")
    os.utime(exported, (time.time() - 100, time.time() - 100))
    assert R.account_cookies(cache) == exported and R.cookie_problem(exported) is None
    broken = cache.parent / "Cookies (1).TXT"                          # plus récent, mais pas bon : on garde le bon
    broken.write_text('[{"name": "SID"}]')
    assert R.account_cookies(cache) == exported
    newer = cache.parent / "cookies.txt"
    newer.write_text(COOKIES, newline="")
    assert R.account_cookies(cache) == newer                            # le plus récent qui est bon
    exported.unlink()
    newer.unlink()
    assert R.account_cookies(cache) == broken                           # rien de bon : celui-là, pour dire ce qui cloche
    broken.unlink()
    bad = tmp_path / "x.txt"
    for text, why in (('[{"domain": ".youtube.com", "name": "SID"}]', "JSON"),
                      ("# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t0\tSID\tx\n", "youtube.com"),
                      ("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tPREF\tf6=4\n", "pas connecté")):
        bad.write_text(text)
        bad.touch()
        assert why in R.cookie_problem(bad)
    assert R.account_cookies(tmp_path / "ailleurs" / "yt-dlp") is None   # pas un dossier de bot : on cherche pas plus haut


def test_each_ytdlp_call_gets_its_own_clean_copy(tmp_path):
    import yt_dlp

    root, cache = bot_folders(tmp_path)
    (root / "cookies.txt").write_bytes(b"\xef\xbb\xbf" + COOKIES.split("\r\n", 1)[1].encode())  # BOM, sans en-tête, Windows
    with R._ytdl(cache) as one, R._ytdl(cache) as two:
        first, second = Path(one.params["cookiefile"]), Path(two.params["cookiefile"])
        assert first != second and first.parent == cache / "tmp" and oct(first.stat().st_mode)[-3:] == "600"
        data = first.read_bytes()
        assert data.startswith(b"# Netscape HTTP Cookie File\n") and b"\r" not in data and b"\xef\xbb\xbf" not in data
        youtube = one.get_info_extractor("Youtube")
        assert youtube._has_auth_cookies                                   # yt-dlp se voit connecté au compte
    assert not first.exists() and not second.exists()                     # copies effacées après l'appel
    assert (root / "cookies.txt").read_bytes().startswith(b"\xef\xbb\xbf")  # le fichier téléversé reste tel quel
    (root / "cookies.txt").unlink()
    with R._ytdl(cache) as ydl:
        assert "cookiefile" not in ydl.params                              # sans compte : comme avant
        assert yt_dlp.YoutubeDL is type(ydl)


def test_account_state_for_the_panel(tmp_path, monkeypatch):
    import time

    root, cache = bot_folders(tmp_path)
    rel = R.YoutubeRelay(cache, port=0, auto_update=False)
    assert rel.account() == ("aucun", "sans compte Google")
    (root / "cookies.txt").write_text('[{"name": "SID"}]')
    assert rel.account()[0] == "problème" and "JSON" in rel.account()[1]
    (root / "cookies.txt").write_text(COOKIES, newline="")
    import os
    os.utime(root / "cookies.txt", (time.time() - 60, time.time() - 60))
    assert rel.account() == ("ok", "compte Google connecté (« cookies.txt »)")
    monkeypatch.setattr(R._YtdlpLog, "cookies_dead_at", None)
    R._YtdlpLog().warning("The provided YouTube account cookies are no longer valid. They have likely been rotated")
    assert rel.account()[0] == "expiré"                                    # yt-dlp l'a dit : refaire l'export
    os.utime(root / "cookies.txt")                                         # nouveau cookies.txt téléversé
    assert rel.account()[0] == "ok"


async def test_account_sent_in_discord_is_kept_and_tested(tmp_path, monkeypatch):
    import sys

    root, cache = bot_folders(tmp_path)
    assert "JSON" in R.save_account(cache, b'[{"name": "SID"}]') and not list(cache.parent.glob("*cookie*"))
    assert R.save_account(cache, COOKIES.encode()) is None
    kept = cache.parent / "cookies.txt"
    assert kept.read_bytes() == COOKIES.encode() and oct(kept.stat().st_mode)[-3:] == "600"

    rel = R.YoutubeRelay(cache, port=0, auto_update=False)
    refused = RuntimeError("ERROR: [youtube] jNQXAC9IVRw: Sign in to confirm you’re not a bot.")
    answers = iter([refused, refused,                                    # le relais réessaie une fois de lui-même
                    {"url": "https://g/v?expire=9999999999", "ext": "webm", "protocol": "https", "duration": 19}])

    def extract(video_id, cache_dir):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(R, "_extract", extract)
    monkeypatch.setattr(R, "BLOCK_RETRY", 0)
    assert await rel.try_youtube() == "YouTube refuse encore, même avec ce compte"
    assert await rel.try_youtube() is None and not rel.blocked

    async with ng_bot(tmp_path / "bot2", "ximbo") as bot:                # la commande /ximbo-compte
        cog = bot.get_cog("Ximbo")
        cogmod = sys.modules[type(cog).__module__]
        cog.relay = SimpleNamespace(running=True, cache_dir=cache, account=lambda: ("aucun", "sans compte Google"),
                                    try_youtube=AsyncMock(return_value=None), stop=AsyncMock())
        said = []

        class Interaction:
            def __init__(self):
                self.done = False
                self.response = SimpleNamespace(is_done=lambda: self.done, defer=self.defer, send_message=self.say)
                self.followup = SimpleNamespace(send=self.say)

            async def defer(self, **kwargs):
                self.done = True

            async def say(self, content=None, **kwargs):
                said.append(content)

        class File:
            def __init__(self, data):
                self.data, self.size = data, len(data)

            async def read(self):
                return self.data
        kept.unlink()
        await cog.compte.callback(cog, Interaction(), None)               # sans fichier : l'état et les étapes
        assert said[-1].startswith("➖ sans compte Google") and "Get cookies.txt LOCALLY" in said[-1]
        await cog.compte.callback(cog, Interaction(), File(b"pas des cookies"))
        assert said[-1].startswith("❌ Fichier pas gardé") and not kept.exists()
        human = SimpleNamespace(bot=False)
        player = SimpleNamespace(refused=True)
        monkeypatch.setattr(cog, "retry_candidates", lambda: [player])
        cog.restart_queue = AsyncMock()
        await cog.compte.callback(cog, Interaction(), File(COOKIES.encode()))
        assert kept.exists() and said[-1] == "✅ Compte Google connecté : YouTube donne le son. Les files qui attendaient repartent."
        await asyncio.sleep(0)
        cog.restart_queue.assert_awaited_with(player, auto=True)          # la musique repart sans ⏯️
        cog.relay.try_youtube = AsyncMock(return_value="YouTube refuse encore, même avec ce compte")
        await cog.compte.callback(cog, Interaction(), File(COOKIES.encode()))
        assert said[-1].startswith("⚠️ Compte gardé, mais YouTube refuse encore") and human


def test_nightly_version_shown_plainly():
    assert R.pretty_version("2026.12.22.232701.dev0") == "2026.12.22 (nightly)"
    assert R.pretty_version("2026.12.22.232701dev") == "2026.12.22 (nightly)"   # comme importlib.metadata la donne
    assert R.pretty_version("2026.12.12") == "2026.12.12" and R.pretty_version(None) == "?"


async def test_deno_is_downloaded_to_the_bot_disk(tmp_path, monkeypatch):
    import io
    import os
    import zipfile

    real_arch = R.deno_arch
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("deno", b"#!/bin/sh\necho deno 2.9.8\n")
    asked = []

    async def dl(request):
        asked.append(request.path)
        if request.path == "/release-latest.txt":
            return web.Response(text="v2.9.8\n")
        if request.path == "/panne":
            return web.Response(status=503)
        return web.Response(body=archive.getvalue())
    app = web.Application()
    app.router.add_get("/{tail:.*}", dl)
    async with TestServer(app) as server:
        monkeypatch.setattr(R, "DENO_LATEST", str(server.make_url("/release-latest.txt")))
        monkeypatch.setattr(R, "DENO_ZIP", f"http://{server.host}:{server.port}/release/{{tag}}/deno-{{arch}}-unknown-linux-gnu.zip")
        monkeypatch.setattr(R, "deno_arch", lambda machine=None: "x86_64")
        async with aiohttp.ClientSession() as http:
            exe = await R.install_deno(tmp_path / "deno", http)
            assert exe == tmp_path / "deno" / "deno" and os.access(exe, os.X_OK)
            assert asked == ["/release-latest.txt", "/release/v2.9.8/deno-x86_64-unknown-linux-gnu.zip"]
            assert await R.install_deno(tmp_path / "deno", http) == exe and len(asked) == 2  # une seule fois
            # le site de deno répond pas : la version connue, depuis GitHub
            exe.unlink()
            monkeypatch.setattr(R, "DENO_LATEST", str(server.make_url("/panne")))
            monkeypatch.setattr(R, "DENO_GITHUB_LATEST", str(server.make_url("/panne")))
            monkeypatch.setattr(R, "DENO_ZIP", str(server.make_url("/panne")))
            monkeypatch.setattr(R, "DENO_GITHUB_ZIP", f"http://{server.host}:{server.port}/gh/{{tag}}/{{arch}}.zip")
            assert await R.install_deno(tmp_path / "deno", http) == exe
            assert asked[-1] == f"/gh/{R.DENO_KNOWN}/x86_64.zip"
    assert not (tmp_path / "deno" / "deno.zip").exists()
    monkeypatch.setenv("PATH", "/usr/bin")
    assert R.prepare_deno(tmp_path / "deno") and os.environ["PATH"].startswith(str(tmp_path / "deno"))
    assert real_arch("AMD64") == "x86_64" and real_arch("arm64") == "aarch64" and real_arch("riscv64") is None


async def test_ytdlp_updates_itself_once_a_day(tmp_path, monkeypatch):
    rel = R.YoutubeRelay(tmp_path, port=0)
    rel.version = "2026.01.01"
    commands = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_exec(*args, **kwargs):
        commands.append(args)
        assert kwargs["env"]["TMPDIR"] == str(tmp_path / "tmp") and (tmp_path / "tmp").is_dir()
        return Proc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(R, "ytdlp_version", lambda: "2026.11.20")
    assert await rel.update_ytdlp() == "2026.11.20"
    assert commands[0][1:3] == ("-m", "pip") and "-U" in commands[0] and commands[0][-1] == "yt-dlp[default]"
    assert "--pre" in commands[0]  # la version nightly : les correctifs pour YouTube y arrivent en premier
    assert rel.version == "2026.11.20"  # la nouvelle version sert tout de suite
    assert not (tmp_path / "tmp").exists()  # pip a travaillé sur le disque du bot, pas dans le petit /tmp


def test_new_ytdlp_is_used_without_restart(tmp_path, monkeypatch):
    import sys

    pytest.importorskip("yt_dlp")
    before = {n: m for n, m in sys.modules.items() if n.partition(".")[0].startswith("yt_dlp")}
    finders = list(sys.meta_path)
    fake = tmp_path / "yt_dlp"                                          # pip vient d'installer une autre version
    fake.mkdir()
    (fake / "__init__.py").write_text("""class YoutubeDL:
    def __init__(self, options): self.options = options
    def __enter__(self): return self
    def __exit__(self, *e): return False
    def extract_info(self, url, download): return {"url": "nouvelle version", "asked": url}
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        R.forget_ytdlp()
        assert not any(n.partition(".")[0] == "yt_dlp" for n in sys.modules)
        assert not any(type(f).__module__.startswith("yt_dlp") for f in sys.meta_path)
        assert R._extract("dQw4w9WgXcQ", tmp_path)["url"] == "nouvelle version"
    finally:
        R.forget_ytdlp()
        sys.modules.update(before)
        sys.meta_path[:] = finders


async def test_relay_serves_ranges_and_renews_expired_urls(tmp_path):
    audio = bytes(range(256)) * 400
    hits = []

    async def googlevideo(request):
        hits.append((request.match_info["name"], request.headers.get("Range"), request.headers.get("User-Agent")))
        if request.match_info["name"] == "expiree":
            return web.Response(status=403)
        start = int(request.headers["Range"].split("=")[1].rstrip("-"))
        return web.Response(status=206, body=audio[start:], content_type="audio/webm",
                            headers={"Content-Range": f"bytes {start}-{len(audio) - 1}/{len(audio)}"})
    app = web.Application()
    app.router.add_get("/{name}", googlevideo)
    async with TestServer(app) as upstream:
        rel = R.YoutubeRelay(tmp_path, port=0, auto_update=False)
        calls = []

        async def stream(video_id, *, refresh=False):
            calls.append(refresh)
            name = "expiree" if not refresh and len(calls) == 1 else "bonne"
            return R.stream_from_info({"url": str(upstream.make_url(f"/{name}")), "ext": "webm",
                                       "http_headers": {"User-Agent": "yt-dlp-UA"}})
        rel.stream = stream
        rel._streams["dQw4w9WgXcQ"] = "adresse refusée"
        rel.port = upstream.port + 1
        for _ in range(20):  # un port libre près de celui du faux YouTube
            try:
                await rel.start()
                break
            except OSError:
                rel.port += 1
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(rel.url_for("dQw4w9WgXcQ")) as r:   # ce que Lavalink demande en premier
                    body = await r.read()
                    assert r.status == 200 and body == audio and r.headers["Accept-Ranges"] == "bytes"
                assert calls == [False, True]  # adresse refusée (403) : yt-dlp en redonne une
                async with http.get(rel.url_for("dQw4w9WgXcQ"), headers={"Range": "bytes=1000-"}) as r:  # avance rapide
                    assert r.status == 206 and await r.read() == audio[1000:]
                    assert r.headers["Content-Range"] == f"bytes 1000-{len(audio) - 1}/{len(audio)}"
                async with http.get(f"http://127.0.0.1:{rel.port}/yt/pas-valide") as r:
                    assert r.status == 404
            assert hits[0] == ("expiree", "bytes=0-", "yt-dlp-UA") and hits[-1][1] == "bytes=1000-"
            assert "dQw4w9WgXcQ" not in rel._streams                    # l'adresse refusée est oubliée
        finally:
            await rel.stop()


async def test_player_skips_unplayable_songs(tmp_path, monkeypatch):
    from plugins.ximbo.cog import RelayError, XimboPlayer  # le même module que le cog (les tests le rechargent)

    played = []

    async def base_play(self, track, **kwargs):
        played.append(track.title)
        return track
    monkeypatch.setattr(wavelink.Player, "play", base_play)
    good, bad = lavasrc_track(title="Bonne"), lavasrc_track(title="Introuvable")
    relay = SimpleNamespace(running=True)

    async def prepare(track):
        if track.title == "Introuvable":
            raise RelayError("rien trouvé sur YouTube")
        return track
    relay.prepare = prepare
    cog = SimpleNamespace(relay=relay, announce=AsyncMock(), refresh=AsyncMock())
    player = object.__new__(XimboPlayer)
    player.client = SimpleNamespace(get_cog=lambda name: cog)
    player.queue = wavelink.Queue()
    player._guild, player.room_id = None, 77
    player.queue.put(good)
    assert (await player.play(bad)).title == "Bonne" and played == ["Bonne"]
    assert "Introuvable" in cog.announce.call_args.args[1]
    assert await player.play(bad) is None and played == ["Bonne"]  # file vide : on s'arrête là
    relay.running = False
    await player.play(bad)
    assert played == ["Bonne", "Introuvable"]  # sans relais : Lavalink comme avant


async def test_refusal_keeps_the_queue(tmp_path, monkeypatch):
    from plugins.ximbo.cog import XimboPlayer, YoutubeBlocked, player_embed

    played, answers = [], []

    async def base_play(self, track, **kwargs):
        played.append(track.title)
        return track

    async def prepare(track):
        if not answers or not answers.pop(0):
            raise YoutubeBlocked()
        return track
    monkeypatch.setattr(wavelink.Player, "play", base_play)
    cog = SimpleNamespace(relay=SimpleNamespace(running=True, prepare=prepare), announce=AsyncMock(), refresh=AsyncMock(),
                          youtube_refused=AsyncMock())
    player = object.__new__(XimboPlayer)
    player.client = SimpleNamespace(get_cog=lambda name: cog)
    player.queue, player._guild, player.room_id, player.refused = wavelink.Queue(), None, 77, False
    player._current, player.channel = None, SimpleNamespace(name="voc-5")
    for n in range(1, 86):
        player.queue.put(lavasrc_track(title=f"Chanson {n}"))
    assert await player.play(player.queue.get()) is None and played == []
    assert len(player.queue) == 85 and player.queue[0].title == "Chanson 1"  # rien de perdu, et dans le même ordre
    cog.youtube_refused.assert_awaited_once()
    cog.announce.assert_not_awaited()                                        # plus d'erreur en anglais par chanson
    embed = player_embed({"channel_id": 77, "owner_id": 5, "volume": 60}, player)
    assert "YouTube refuse" in embed.title and embed.fields[0].value == "85 titre(s)"
    answers.append(True)                                                     # YouTube répond de nouveau
    await player.play(player.queue.get())
    assert played == ["Chanson 1"] and len(player.queue) == 84 and player.refused is False
    player.queue.mode = wavelink.QueueMode.loop                              # boucle sur un titre : pas de doublon
    player.queue.loaded = looped = lavasrc_track(title="En boucle")
    await player.play(player.queue.get())
    assert player.queue.loaded is looped and len(player.queue) == 84


# ---------------------------------------------------------------- liens Spotify / Deezer
def test_link_detection():
    assert links.is_link("https://open.spotify.com/playlist/6ilsrg2otbHiOGgHyI1chD?si=c55ac0e3fc7b4ed1")
    assert links.is_link("https://open.spotify.com/intl-fr/album/6ilsrg2otbHiOGgHyI1chD")
    assert links.is_link("spotify:track:6ilsrg2otbHiOGgHyI1chD") and links.is_link("https://spotify.link/AbCdEf")
    assert links.is_link("https://www.deezer.com/fr/playlist/908622995") and links.is_link("https://link.deezer.com/s/30x")
    assert not links.is_link("https://www.youtube.com/watch?v=dQw4w9WgXcQ") and not links.is_link("les cowboys fringants")


async def test_spotify_playlist_without_api_key(monkeypatch):
    import spotify_scraper

    img = SimpleNamespace(url="https://i.scdn.co/image/pl", width=640, height=640)

    def t(name, artists, ms, tid):
        return SimpleNamespace(name=name, artists=tuple(SimpleNamespace(name=a) for a in artists), duration_ms=ms,
                               id=tid, share_url=None, images=(), album=None)
    asked = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_playlist(self, url, max_tracks=100):
            asked.append((url, max_tracks))
            return SimpleNamespace(name="All queb", images=(img,), tracks=(
                SimpleNamespace(track=t("J'ai besoin d'un break", ["Jay Scott"], 189_000, "a" * 22)),
                SimpleNamespace(track=None),
                SimpleNamespace(track=t("Un peu trop vite", ["Jay Scott", "Lil Tom"], 193_000, "b" * 22))))
    monkeypatch.setattr(spotify_scraper, "AsyncSpotifyClient", Client)
    result = await links.resolve("https://open.spotify.com/playlist/6ilsrg2otbHiOGgHyI1chD?si=x", limit=500)
    assert asked == [("https://open.spotify.com/playlist/6ilsrg2otbHiOGgHyI1chD", 500)]
    assert (result.platform, result.kind, result.name) == ("spotify", "playlist", "All queb")
    first, second = result.tracks
    assert first["query"] == "Jay Scott - J'ai besoin d'un break audio" and first["length"] == 189_000
    assert first["uri"] == "https://open.spotify.com/track/" + "a" * 22 and first["artwork"] == "https://i.scdn.co/image/pl"
    assert second["author"] == "Jay Scott, Lil Tom"

    class Broken(Client):
        async def get_playlist(self, url, max_tracks=100):
            raise RuntimeError("404")
    monkeypatch.setattr(spotify_scraper, "AsyncSpotifyClient", Broken)
    with pytest.raises(links.LinkError, match="publique"):
        await links.resolve("spotify:playlist:6ilsrg2otbHiOGgHyI1chD")
    assert await links.resolve("pas un lien") is None


async def test_deezer_album(monkeypatch):
    pages = {
        "https://api.deezer.com/album/302127": {
            "title": "Discovery", "artist": {"name": "Daft Punk"}, "cover_xl": "https://cdn/cover.jpg",
            "tracks": {"data": [{"id": 1, "title": "One More Time", "duration": 320, "artist": {"name": "Daft Punk"},
                                 "link": "https://www.deezer.com/track/1", "album": {}}],
                       "next": "https://api.deezer.com/album/302127/tracks?index=1"}},
        "https://api.deezer.com/album/302127/tracks?index=1": {
            "data": [{"id": 2, "title": "Aerodynamic", "duration": 207, "artist": {"name": "Daft Punk"}, "album": {}}]},
    }

    async def fake_json(http, url):
        return pages[url]
    monkeypatch.setattr(links, "_deezer_json", fake_json)
    result = await links.resolve("https://www.deezer.com/fr/album/302127")
    assert result.name == "Discovery — Daft Punk" and [s["title"] for s in result.tracks] == ["One More Time", "Aerodynamic"]
    assert result.tracks[0]["length"] == 320_000 and result.tracks[1]["artwork"] == "https://cdn/cover.jpg"


# ---------------------------------------------------------------- dans le cog
async def test_spotify_link_queues_songs_found_at_play_time(tmp_path, monkeypatch):
    import sys

    from tests.test_plugin_ximbo_on import Channel, FakePlayer, make_guild

    async with ng_bot(tmp_path, "ximbo") as bot:
        cog = bot.get_cog("Ximbo")
        cogmod = sys.modules[type(cog).__module__]  # les modules que ce cog utilise vraiment
        voice, room_channel = Channel(500), Channel(77)
        guild = make_guild({500: voice, 77: room_channel})
        owner = Member(5, guild)
        owner.voice = SimpleNamespace(channel=voice)
        await cog.db.run("INSERT INTO rooms (channel_id, guild_id, owner_id, message_id, volume) VALUES (77, 1, 5, 88, 60)")
        cog.rooms[77] = 1
        room = await cog.room(77)
        player = FakePlayer(voice, 77)
        cog.node_status = "prêt"
        cog.ensure_player = AsyncMock(return_value=player)
        cog.refresh, cog.refresh_card = AsyncMock(), AsyncMock()
        cog.relay = SimpleNamespace(running=True)
        songs = [links.song("spotify", title=f"Chanson {n}", artists="Jay Scott", length_ms=180_000, uri=None,
                            ident=str(n) * 22) for n in range(3)]
        monkeypatch.setattr(cogmod.links, "resolve",
                            AsyncMock(return_value=cogmod.links.LinkResult("spotify", "playlist", "All queb", songs)))
        msg = await cog.enqueue(owner, room, "https://open.spotify.com/playlist/6ilsrg2otbHiOGgHyI1chD")
        assert msg.startswith("🟢 Spotify · 📃 **All queb** ajoutée : **3** titres")
        assert player.current.title == "Chanson 0" and player.current.extras.requester == 5
        assert R.meta_of(player.current)["query"] == "Jay Scott - Chanson 0 audio"
        assert [t.title for t in player.queue] == ["Chanson 1", "Chanson 2"]


async def test_play_button_restarts_a_waiting_queue(tmp_path):
    import sys

    from tests.test_plugin_ximbo_on import Channel, FakePlayer, make_guild

    async with ng_bot(tmp_path, "ximbo") as bot:
        cog = bot.get_cog("Ximbo")
        cogmod = sys.modules[type(cog).__module__]
        voice, room_channel = Channel(500), Channel(77)
        make_guild({500: voice, 77: room_channel})
        player = FakePlayer(voice, 77)
        player.starting, player.pause = False, AsyncMock()
        player.queue.put([lavasrc_track(title="Première"), lavasrc_track(title="Deuxième")])
        await cog.player_action(player, "pause", None)      # rien joue, la file attend : ⏯️ repart la musique
        await asyncio.gather(*cog._tasks)
        assert player.current.title == "Première" and len(player.queue) == 1 and player.starting is False
        await cog.player_action(player, "pause", None)      # quelque chose joue : ⏯️ met sur pause
        player.pause.assert_awaited_once_with(True)
        player.current, player.starting = None, True
        with pytest.raises(cogmod.UserError, match="déjà"):
            await cog.player_action(player, "pause", None)

        # YouTube coupe une chanson en pleine lecture : elle retourne dans la file, une seule fois
        player.guild, player.requeued = SimpleNamespace(get_channel=lambda cid: room_channel), None
        player.__class__ = type("P", (FakePlayer, cogmod.XimboPlayer), {"guild": player.guild, "current": None})
        cog.relay = SimpleNamespace(blocked=True, running=True, version="2026.12.12", stop=AsyncMock())
        player.queue.loaded = lavasrc_track(ident="coupée", title="Coupée")   # celle qu'on jouait, avec ses infos de Spotify
        payload = SimpleNamespace(player=player, track=lavasrc_track("http", title="refaite par Lavalink"))
        await cog.on_wavelink_track_exception(payload)
        assert player.queue[0].title == "Coupée" and len(player.queue) == 2 and not room_channel.sent
        await cog.on_wavelink_track_exception(payload)
        assert len(player.queue) == 2 and "Lecture impossible" in room_channel.sent[0].args[0]
        assert "YouTube refuse" in dict(cog.panel_info(1))["Lecture YouTube"]


def waiting_players(cogmod, bot, *rooms):
    """Des lecteurs Ximbo (avec leur vraie méthode play) dans des vocaux, sans Discord ni Lavalink."""
    class Player(cogmod.XimboPlayer):
        current = guild = None
        paused = False
    players = []
    for room_id, members in rooms:
        p = object.__new__(Player)
        p.client, p.room_id, p.channel = bot, room_id, SimpleNamespace(members=list(members))
        p.guild = SimpleNamespace(id=1, get_channel=lambda cid: None)
        p.queue, p.refused, p.starting, p.retrying, p.retry_at, p.requeued, p.empty_since = \
            wavelink.Queue(), False, False, False, None, None, None
        for n in range(3):
            p.queue.put(lavasrc_track(title=f"Salon {room_id} - {n}"))
        players.append(p)
    return players


async def test_ximbo_retries_by_itself_when_youtube_refuses(tmp_path, monkeypatch):
    import sys
    import time
    from unittest.mock import PropertyMock, patch

    async with ng_bot(tmp_path, "ximbo") as bot:
        cog = bot.get_cog("Ximbo")
        cogmod = sys.modules[type(cog).__module__]
        human, robot = SimpleNamespace(bot=False), SimpleNamespace(bot=True)
        p1, p2, alone = waiting_players(cogmod, bot, (77, [human]), (78, [human, robot]), (79, [robot]))
        tries, blocked = [], [True]

        async def prepare(track):
            tries.append((track.title, time.monotonic()))
            if blocked[0]:
                raise cogmod.YoutubeBlocked()
            return track

        async def base_play(self, track, **kwargs):
            self.current = track
            return track
        monkeypatch.setattr(wavelink.Player, "play", base_play)
        monkeypatch.setattr(cogmod, "RETRY_FIRST", 0.05)
        monkeypatch.setattr(cogmod, "RETRY_MAX", 0.2)
        cog.relay = SimpleNamespace(running=True, prepare=prepare, blocked=True, version="2026.12.12", stop=AsyncMock())
        cog.announce, cog.refresh, cog.refresh_card = AsyncMock(), AsyncMock(), AsyncMock()
        room = {"channel_id": 77, "owner_id": 5, "volume": 60}
        with patch.object(type(bot), "voice_clients", new_callable=PropertyMock, return_value=[p1, p2, alone]):
            for p in (p1, p2, alone):
                await p.play(p.queue.get())                                  # YouTube refuse : chaque file attend
            assert all(p.refused and p.current is None and len(p.queue) == 3 for p in (p1, p2, alone))
            assert cog.announce.await_count == 3 and "je réessaie tout seul <t:" in cog.announce.call_args.args[1]
            assert cog.retry_candidates() == [p1, p2]                        # vocal 79 sans personne : on y touche pas
            assert "Je réessaie tout seul <t:" in cogmod.player_embed(room, p1).description
            assert "cookies.txt" not in cogmod.player_embed(room, p1).description  # relais sans compte connu : rien
            cog.relay.account = lambda: ("aucun", "sans compte Google")
            await cog.youtube_refused(p1)
            assert "compte Google avec **/ximbo-compte**" in cogmod.player_embed(room, p1).description
            assert ("Compte Google pour YouTube", "➖ sans compte Google (si YouTube refuse : /ximbo-compte)") \
                in cog.panel_info(1)
            cog.end_session = AsyncMock()
            await cog.on_wavelink_inactive_player(p1)        # « quitter après 5 min sans musique » : pas quand ça attend YouTube
            await cog.on_wavelink_inactive_player(alone)     # vocal vide : il part comme avant
            assert cog.end_session.await_count == 1 and cog.end_session.call_args.args[2] is alone

            while len(tries) < 6:                                            # toujours refusé : 3 essais automatiques
                await asyncio.sleep(0.01)
            auto = tries[3:]
            assert {title for title, _ in auto} == {"Salon 77 - 0"}          # une file à la fois : un appel par essai
            gaps = [b - a for (_, a), (_, b) in zip(auto, auto[1:])]
            assert gaps[1] > gaps[0] * 1.5                                    # de plus en plus espacé
            assert cog.announce.await_count == 4                             # pas de message à chaque essai
            assert p1.retry_at and p2.retry_at == p1.retry_at > time.time() - 1  # le lecteur montre le prochain essai

            blocked[0] = False                                               # YouTube redonne le son
            await asyncio.wait_for(cog._retrier, 2)
            assert p1.current.title == "Salon 77 - 0" and p2.current.title == "Salon 78 - 0"
            assert alone.current is None and len(alone.queue) == 3
            assert not p1.refused and p1.retry_at is None and cog.retry_at is None

            # ⏯️ marche dans un salon : l'autre file repart aussitôt, sans attendre son prochain essai
            monkeypatch.setattr(cogmod, "RETRY_FIRST", 60)
            p1.current = p2.current = None
            blocked[0] = True
            await p1.play(p1.queue.get())
            await p2.play(p2.queue.get())
            assert cog.retry_at - time.time() > 50
            blocked[0] = False
            await cog.player_action(p2, "pause", None)
            await asyncio.wait_for(cog._retrier, 2)
            assert p1.current.title == "Salon 77 - 1" and p2.current.title == "Salon 78 - 1"

            # option désactivée dans la page Ximbo : comme avant, ⏯️ seulement
            monkeypatch.setattr(cog, "cfg", lambda guild_id: {"reessai_auto": False})
            p1.current, blocked[0] = None, True
            await p1.play(p1.queue.get())
            assert cog.retry_candidates() == [] and cog._retrier.done()
            assert cog.announce.call_args.args[1].endswith("**⏯️** pour réessayer.")
            assert "Je réessaie" not in cogmod.player_embed(room, p1).description
            await cog.on_wavelink_inactive_player(p1)        # sans réessai automatique : il part après X minutes, comme avant
            assert cog.end_session.await_count == 2

            # du monde revient dans un vocal où la file attend : les essais reprennent
            monkeypatch.setattr(cog, "cfg", lambda guild_id: {})
            alone.channel.members.append(human)
            await cog.ticker()
            assert not cog._retrier.done() and alone.retry_at == p1.retry_at == cog.retry_at
            assert "prochain essai automatique dans 1 min" in cog.youtube_status()
            cog._retrier.cancel()


async def test_typed_titles_go_through_spotify_first(tmp_path, monkeypatch):
    import sys

    import spotify_scraper
    from spotify_scraper.api.parse_entities import parse_search_results

    # Une vraie réponse de la recherche Spotify, réduite à ce que la librairie lit
    answer = {"tracksV2": {"totalCount": 1, "items": [{"item": {"data": {
        "id": "a" * 22, "uri": "spotify:track:" + "a" * 22, "name": "Take Me Home", "duration": {"totalMilliseconds": 186_000},
        "playability": {"playable": True}, "artists": {"items": [{"uri": "spotify:artist:" + "b" * 22,
                                                                  "profile": {"name": "Jay Scøtt"}}]},
        "albumOfTrack": {"uri": "spotify:album:" + "c" * 22, "name": "Ses plus grands succès",
                         "coverArt": {"sources": [{"url": "https://i.scdn.co/image/x", "width": 640, "height": 640}]}}}}}]}}
    made, asked = [], []

    class Client:
        def __init__(self, **kw):
            made.append(kw)

        async def search(self, query, *, types, limit):
            asked.append((query, types))
            if query == "panne":
                raise RuntimeError("503")
            return parse_search_results(answer if "take" in query else {}, query=query)

        async def aclose(self):
            made.append("fermé")
    monkeypatch.setattr(spotify_scraper, "AsyncSpotifyClient", Client)
    async with ng_bot(tmp_path, "ximbo") as bot:
        cog = bot.get_cog("Ximbo")
        cogmod = sys.modules[type(cog).__module__]
        cog.relay = SimpleNamespace(running=True, blocked=False, stop=AsyncMock())
        youtube = AsyncMock(return_value=[lavasrc_track("youtube", "dQw4w9WgXcQ")])
        monkeypatch.setattr(cogmod.wavelink.Playable, "search", youtube)
        song = (await cog.search("take me home jay scott", 1))[0]
        assert (song.title, song.author, song.length, song.source) == ("Take Me Home", "Jay Scøtt", 186_000, "spotify")
        assert song.uri == "https://open.spotify.com/track/" + "a" * 22 and song.artwork == "https://i.scdn.co/image/x"
        youtube.assert_not_awaited()
        for query in ("chanson inconnue", "panne"):             # Spotify trouve rien ou répond pas : YouTube Music
            assert (await cog.search(query, 1))[0].source == "youtube"
        assert len(made) == 1 and asked[0] == ("take me home jay scott", ("track",))  # un seul client (et un seul jeton)
        await cog.search("https://www.youtube.com/watch?v=dQw4w9WgXcQ", 1)
        assert len(asked) == 3                                  # un lien passe pas par la recherche
    assert made[-1] == "fermé"
