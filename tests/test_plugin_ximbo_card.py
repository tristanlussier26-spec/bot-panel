"""Le lecteur en image de Ximbo : dessin, textes impossibles à dessiner, pochettes, et le message du salon."""
import asyncio
import io
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import wavelink
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from plugins.ximbo import card
from tests.ngbot import ng_bot
from tests.test_plugin_ximbo_relay import lavasrc_track


def cover_bytes(color=(200, 60, 90)) -> bytes:
    img = Image.new("RGB", (300, 300), (240, 220, 200))
    img.paste(color, (60, 60, 240, 240))
    out = io.BytesIO()
    img.save(out, "JPEG")
    return out.getvalue()


@pytest.mark.parametrize("info", [
    card.NowPlaying("J'ai besoin d'un break", "Jay Scøtt", cover_bytes(), "Lequeb", 60, 87_000, 189_000,
                    next_up="Un peu trop vite — Jay Scøtt", queued=290, source="Spotify"),
    card.NowPlaying("Un titre vraiment très très long qui doit passer sur deux lignes sans dépasser du tout " * 2,
                    "Artiste " * 20, None, None, 100, 500_000, 400_000, paused=True, effect="Bass boost", loop="File"),
    card.NowPlaying("Radio 24/7", "CHOM", b"pas une image", "Lequeb", 80, 0, 0, live=True),
    card.NowPlaying("夜に駆ける 🎵", "YOASOBI", cover_bytes((30, 90, 200)), "Lequeb 🎮", 5, 1_000, 0),
])
def test_card_draws_every_case(info):
    img = Image.open(io.BytesIO(card.render(info)))
    assert img.format == "JPEG" and img.size == (card.W, card.H)


def test_text_the_font_cannot_draw():
    assert card.fully_drawable("J'ai besoin d'un break — Jay Scøtt, Beyoncé, Мумий Тролль")
    assert not card.fully_drawable("夜に駆ける") and not card.fully_drawable("Lequeb 🎮")
    assert card.clean("Lequeb 🎮  du  Québec") == "Lequeb du Québec" and card.clean("夜に駆ける") == ""
    f = card.font("SemiBold", 27)
    assert card.fit("Un peu trop vite — Jay Scøtt", f, 200).endswith("…") and card.fit("Lequeb", f, 200) == "Lequeb"
    assert len(card.wrap("un deux trois quatre cinq six sept huit neuf dix", f, 150, 2)) == 2
    assert card.fmt(189_000) == "3:09" and card.fmt(3_725_000) == "1:02:05"


def test_accent_comes_from_the_cover():
    red = card.accent_of(Image.open(io.BytesIO(cover_bytes((200, 30, 40)))))
    assert red[0] > 200 and red[1] < 120 and red[2] < 120                 # assez vif pour se lire sur le fond foncé
    assert card.accent_of(None) == card.GREEN
    assert card.accent_of(Image.new("RGB", (50, 50), (128, 128, 128))) == (230, 230, 235)


async def test_covers_downloaded_once():
    hits = []

    async def art(request):
        hits.append(request.path)
        return web.Response(body=cover_bytes(), content_type="image/jpeg") if request.path == "/ok.jpg" else \
            web.Response(status=404)
    app = web.Application()
    app.router.add_get("/{name}", art)
    server = TestServer(app)
    await server.start_server()
    covers = card.Covers(size=2)
    try:
        url = str(server.make_url("/ok.jpg"))
        assert (await covers.get(url))[:2] == b"\xff\xd8" and await covers.get(url) is not None and hits == ["/ok.jpg"]
        assert await covers.get(str(server.make_url("/absent.jpg"))) is None
        assert await covers.get(None) is None and await covers.get("file:///etc/passwd") is None
    finally:
        await covers.close()
        await server.close()


async def test_control_room_shows_the_picture(tmp_path, monkeypatch):
    async with ng_bot(tmp_path, "ximbo") as bot:
        cog = bot.get_cog("Ximbo")
        cogmod = sys.modules[type(cog).__module__]
        edits, sent = [], []

        class Message:
            async def edit(self, **kwargs):
                edits.append(kwargs)

        class Channel:
            id = 77

            def get_partial_message(self, message_id):
                return Message()

            async def send(self, **kwargs):
                sent.append(kwargs)
                return SimpleNamespace(id=999)
        channel = Channel()
        monkeypatch.setattr(cogmod.discord, "TextChannel", Channel)
        member = SimpleNamespace(display_name="Lequeb")
        guild = SimpleNamespace(id=1, get_channel={77: channel}.get, get_member={5: member}.get)
        track = lavasrc_track(title="J'ai besoin d'un break", author="Jay Scøtt")
        track.extras = {"requester": 5}
        player = SimpleNamespace(room_id=77, current=track, volume=60, position=87_000, paused=False, filter_name="Aucun",
                                 autoplay=wavelink.AutoPlayMode.enabled, queue=wavelink.Queue(), channel=None)
        player.queue.mode = wavelink.QueueMode.loop_all
        player.queue.put(lavasrc_track(title="Un peu trop vite", author="Jay Scøtt"))
        monkeypatch.setattr(cog, "player_for", lambda g, room_id: player)
        monkeypatch.setattr(cog, "room", AsyncMock(return_value={"channel_id": 77, "message_id": 555, "owner_id": 5,
                                                                   "volume": 60}))
        cog.covers.get = AsyncMock(return_value=cover_bytes())
        monkeypatch.setattr(cogmod, "ControlsView", lambda p=None: SimpleNamespace(player=p))

        await cog.refresh(guild, 77)
        shown = edits[-1]
        assert shown["embed"] is None and shown["content"] is None and shown["view"].player is player
        picture = Image.open(shown["attachments"][0].fp)
        assert picture.size == (card.W, card.H)
        info = []
        monkeypatch.setattr(cogmod.card, "render", lambda np: info.append(np) or b"jpeg")  # le module chargé par le bot
        await cog.refresh(guild, 77)
        np = info[-1]
        assert (np.requester, np.volume, np.next_up, np.loop, np.queued) == ("Lequeb", 60, "Un peu trop vite — Jay Scøtt", "File", 1)

        player.current = lavasrc_track(title="夜に駆ける", author="YOASOBI")    # la police a pas ces lettres : titre en texte
        await cog.refresh(guild, 77)
        assert edits[-1]["content"] == "▶️ **夜に駆ける** — YOASOBI"

        monkeypatch.setattr(cog, "cfg", lambda guild_id: {"lecteur_image": False})  # option désactivée : lecteur en texte
        await cog.refresh(guild, 77)
        assert edits[-1]["embed"] is not None and edits[-1]["attachments"] == []

        player.current = None                                               # rien ne joue : lecteur en texte
        monkeypatch.setattr(cog, "cfg", lambda guild_id: {})
        await cog.refresh(guild, 77)
        assert edits[-1]["embed"].title == "🎵 Rien en lecture" and edits[-1]["attachments"] == []


async def test_loop_and_autoplay_buttons_light_up(tmp_path):
    async with ng_bot(tmp_path, "ximbo") as bot:
        cogmod = sys.modules[type(bot.get_cog("Ximbo")).__module__]
        player = SimpleNamespace(queue=wavelink.Queue(), autoplay=wavelink.AutoPlayMode.partial)
        view = cogmod.ControlsView(player)
        assert view.loop.style is cogmod.discord.ButtonStyle.secondary and str(view.loop.emoji) == "🔁"
        player.queue.mode, player.autoplay = wavelink.QueueMode.loop, wavelink.AutoPlayMode.enabled
        view = cogmod.ControlsView(player)
        assert view.loop.style is cogmod.discord.ButtonStyle.success and str(view.loop.emoji) == "🔂"
        assert view.autoplay.style is cogmod.discord.ButtonStyle.success
        assert [c.custom_id for c in view.children] == [c.custom_id for c in cogmod.ControlsView().children]
