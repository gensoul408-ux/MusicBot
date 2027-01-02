import asyncio
import datetime as dt
import functools
import io
import ipaddress
import math
import os
import random
import re
from urllib.parse import quote, urlsplit

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from pymongo import AsyncMongoClient, ReturnDocument
import wavelink

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
LAVALINK_URI = os.getenv("LAVALINK_URI", "http://lavalink.railway.internal:2333")
LAVALINK_PASSWORD = os.getenv("LAVALINK_PASSWORD", "")
MONGO_URI = os.getenv("MONGO_URI", "")
COLOR = discord.Colour(0xB263F2)

# Links directos de radio
BASE = "http://streaming.exclusive.radio/er"
RADIOS = {
    "Bad Bunny": f"{BASE}/badbunny/icecast.audio",
    "Karol G": f"{BASE}/karolg/icecast.audio",
    "Shakira": f"{BASE}/shakira/icecast.audio",
    "The Weeknd": f"{BASE}/theweeknd/icecast.audio",
    "Drake": f"{BASE}/drake/icecast.audio",
    "Travis Scott": f"{BASE}/travisscott/icecast.audio",
    "Rihanna": f"{BASE}/rihanna/icecast.audio",
    "Taylor Swift": f"{BASE}/taylorswift/icecast.audio",
    "Billie Eilish": f"{BASE}/billyeilish/icecast.audio",
}


MAX_CUSTOM = 10


async def all_stations(guild_id: int) -> dict:
    """Radios fijas más las creadas en este servidor."""
    return {**(await load(guild_id)).get("custom", {}), **RADIOS}


async def is_public_url(url: str) -> bool:
    """Rechaza direcciones internas para proteger tu red de Railway."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme not in ("http", "https") or not host or host.endswith(".internal"):
            return False
        infos = await asyncio.get_running_loop().getaddrinfo(host, parts.port or 80)
        return all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except (OSError, ValueError):
        return False


async def play_station(player: wavelink.Player, name: str) -> bool:
    """Pone una radio. Cada servidor guarda la suya en su reproductor."""
    try:
        data = await load(player.guild.id)
        url = {**data.get("custom", {}), **RADIOS}.get(name)
        if not url:
            return False
        tracks = await wavelink.Playable.search(url)
        if not tracks:
            return False
        await player.play(tracks[0], volume=data.get("volume"))
    except (wavelink.LavalinkLoadException, wavelink.LavalinkException) as e:
        print("ERROR DE RADIO:", name, e)
        return False
    player.station = name
    return True


async def save(guild_id: int, **data):
    """Guarda datos del servidor. Si la base falla, el bot sigue funcionando."""
    if bot.db is None:
        return
    try:
        await bot.db.update_one({"_id": guild_id}, {"$set": data}, upsert=True)
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)


async def load(guild_id: int) -> dict:
    if bot.db is None:
        return {}
    try:
        return await bot.db.find_one({"_id": guild_id}) or {}
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)
        return {}


def notice(text: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView()
    view.add_item(
        discord.ui.Container(discord.ui.TextDisplay(text), accent_color=COLOR)
    )
    return view


async def leave(guild: discord.Guild) -> str:
    """Desconecta y devuelve el aviso."""
    player = guild.voice_client
    channel = player.channel
    cancel_timer(guild.id)
    await save(guild.id, active=False)
    await player.disconnect()
    return f"Me desconecté correctamente de {channel.mention}."


def cancel_timer(guild_id: int):
    task = bot.timers.pop(guild_id, None)
    if task:
        task.cancel()


async def sleep_then_leave(guild: discord.Guild, minutes: int):
    await asyncio.sleep(minutes * 60)
    bot.timers.pop(guild.id, None)
    if guild.voice_client:
        await leave(guild)


async def control_player(interaction: discord.Interaction) -> wavelink.Player | None:
    """Solo quien está en el mismo canal de voz puede usar el panel."""
    player = interaction.guild.voice_client
    if not player:
        text = "No estoy conectado. Usa /play."
    elif not interaction.user.voice or interaction.user.voice.channel != player.channel:
        text = "Entra a mi canal de voz para usar el panel."
    else:
        return player
    await interaction.response.send_message(text, ephemeral=True)
    return None


class StationSelect(discord.ui.Select):
    def __init__(self, names=None, view_type="panel"):
        self.view_type = view_type
        super().__init__(
            custom_id="orak:station",
            placeholder="Cambiar estación",
            options=[discord.SelectOption(label=n) for n in list(names or RADIOS)[:25]],
        )

    async def callback(self, interaction: discord.Interaction):
        player = await control_player(interaction)
        if not player:
            return
        await interaction.response.defer()
        name = self.values[0]
        if not await play_station(player, name):
            return await interaction.followup.send(
                f"La radio de {name} no cargó.", ephemeral=True
            )
        await save(interaction.guild_id, station=name)
        names = await all_stations(interaction.guild_id)
        if self.view_type == "stations":
            await edit_card(interaction, StationView(name, names), "station")
        else:
            await edit_card(interaction, Panel(name, player.channel, names), "play")


class TimerSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label=f"{m} minutos", value=str(m))
            for m in (15, 30, 60, 120)
        ]
        options.append(discord.SelectOption(label="Cancelar temporizador", value="0"))
        super().__init__(
            custom_id="orak:timer",
            placeholder="Temporizador de sueño",
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if not await control_player(interaction):
            return
        minutes = int(self.values[0])
        cancel_timer(interaction.guild_id)
        if minutes:
            bot.timers[interaction.guild_id] = asyncio.create_task(
                sleep_then_leave(interaction.guild, minutes)
            )
            text = f"Me desconectaré en {minutes} minutos."
        else:
            text = "Temporizador cancelado."
        await interaction.response.send_message(text, ephemeral=True)


class Panel(discord.ui.LayoutView):
    def __init__(self, station: str = "-", channel=None, names=None):
        super().__init__(timeout=None)
        where = f"Conectado a {channel.mention}" if channel else "Sin conexión"

        box = discord.ui.Container(accent_color=COLOR)
        box.add_item(discord.ui.TextDisplay(f"## Kyzu Radio\n{where}"))
        box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.TextDisplay(f"**En vivo:** {station}"))
        box.add_item(discord.ui.ActionRow(StationSelect(names)))
        box.add_item(discord.ui.ActionRow(TimerSelect()))

        now = discord.ui.Button(label="Reproduciendo ahora", custom_id="orak:now")
        stop = discord.ui.Button(
            label="Desconectar",
            style=discord.ButtonStyle.danger,
            custom_id="orak:stop",
        )
        now.callback = self.on_now
        stop.callback = self.on_stop
        box.add_item(discord.ui.ActionRow(now, stop))
        self.add_item(box)

    async def on_now(self, interaction: discord.Interaction):
        player = interaction.guild.voice_client
        name = getattr(player, "station", None)
        text = f"Sonando: radio de {name}" if name else "No está sonando nada."
        await interaction.response.send_message(text, ephemeral=True)

    async def on_stop(self, interaction: discord.Interaction):
        player = await control_player(interaction)
        if not player:
            return
        await interaction.response.defer()
        await send_card(interaction, notice(await leave(interaction.guild)), "stop")


async def stream_title(url: str, redirects: bool = True) -> str | None:
    """Lee el nombre de la canción que la radio envía dentro del audio."""
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers={"Icy-MetaData": "1"}, allow_redirects=redirects) as resp:
                step = int(resp.headers.get("icy-metaint", 0))
                if not step:
                    return None
                for _ in range(3):
                    await resp.content.readexactly(step)
                    size = (await resp.content.readexactly(1))[0] * 16
                    if not size:
                        continue
                    data = await resp.content.readexactly(size)
                    text = data.decode("utf-8", errors="replace")
                    found = re.search(r"StreamTitle='(.*?)';", text)
                    if found and found.group(1).strip():
                        return found.group(1).strip()
    except (aiohttp.ClientError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError) as e:
        print("ERROR AL LEER LA CANCIÓN:", type(e).__name__)
    return None


async def song_details(title: str) -> dict:
    """Portada y enlace de Apple Music (búsqueda pública de iTunes)."""
    url = f"https://itunes.apple.com/search?limit=1&entity=song&term={quote(title)}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.get(url) as resp:
                results = (await resp.json(content_type=None)).get("results")
                return results[0] if results else {}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return {}


MAX_FAVORITES = 100


async def favorites(user_id: int) -> list:
    data = await bot.db.database["colecciones"].find_one({"_id": user_id}) or {}
    return data.get("canciones", [])


async def set_favorites(user_id: int, songs: list):
    await bot.db.database["colecciones"].update_one(
        {"_id": user_id}, {"$set": {"canciones": songs}}, upsert=True
    )


async def add_favorite(interaction: discord.Interaction, title: str):
    if bot.db is None:
        return await interaction.response.send_message(
            "La base de datos no está configurada.", ephemeral=True
        )
    await interaction.response.defer(ephemeral=True)
    try:
        songs = await favorites(interaction.user.id)
        if title in songs:
            text = "Ya la tienes en tu colección."
        elif len(songs) >= MAX_FAVORITES:
            text = f"Tu colección está llena ({MAX_FAVORITES})."
        else:
            await set_favorites(interaction.user.id, [*songs, title])
            text = "Guardada. Mírala con /collection."
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)
        text = "No pude guardar la canción."
    await interaction.followup.send(text, ephemeral=True)


class Collection(discord.ui.LayoutView):
    def __init__(self, owner_id: int, songs: list, page: int = 0):
        super().__init__(timeout=900)
        self.owner_id = owner_id
        pages = max(1, -(-len(songs) // PAGE_SIZE))
        self.page = min(max(page, 0), pages - 1)
        start = self.page * PAGE_SIZE
        lines = [
            f"`{number}` {discord.utils.escape_markdown(title)}"
            for number, title in enumerate(songs[start:start + PAGE_SIZE], start + 1)
        ]

        box = discord.ui.Container(accent_color=COLOR)
        box.add_item(discord.ui.TextDisplay("### Colección de canciones favoritas"))
        box.add_item(
            discord.ui.TextDisplay(
                "\n".join(lines) or "*Aún no tienes canciones guardadas.*"
            )
        )
        box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.TextDisplay(f"-# Página {self.page + 1} de {pages}"))

        previous = discord.ui.Button(label="Anterior", disabled=self.page == 0)
        following = discord.ui.Button(label="Siguiente", disabled=self.page >= pages - 1)
        settings = discord.ui.Button(label="Configuración")
        previous.callback = self.on_previous
        following.callback = self.on_next
        settings.callback = self.on_settings
        box.add_item(discord.ui.ActionRow(previous, following, settings))
        self.add_item(box)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Usa /collection para ver la tuya.", ephemeral=True
        )
        return False

    async def show(self, interaction: discord.Interaction, page: int):
        await interaction.response.defer()
        songs = await favorites(self.owner_id)
        await edit_card(
            interaction, Collection(self.owner_id, songs, page), "collection",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def on_previous(self, interaction: discord.Interaction):
        await self.show(interaction, self.page - 1)

    async def on_next(self, interaction: discord.Interaction):
        await self.show(interaction, self.page + 1)

    async def on_settings(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "Configura tu colección. Para borrar, usa el número de la canción.",
            view=CollectionSettings(),
            ephemeral=True,
        )


class AddSong(discord.ui.Modal, title="Añadir canción"):
    nombre = discord.ui.TextInput(label="Artista y canción", max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        await add_favorite(interaction, " ".join(self.nombre.value.split()))


class RemoveSong(discord.ui.Modal, title="Borrar canción"):
    numero = discord.ui.TextInput(label="Número de la canción", max_length=3)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        songs = await favorites(interaction.user.id)
        value = self.numero.value.strip()
        if value.isdecimal() and 1 <= int(value) <= len(songs):
            removed = songs.pop(int(value) - 1)
            await set_favorites(interaction.user.id, songs)
            text = f"Borrada: {discord.utils.escape_markdown(removed)}"
        else:
            text = "Ese número no está en tu colección."
        await interaction.followup.send(text, ephemeral=True)


class CollectionSettings(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="Añadir", style=discord.ButtonStyle.primary)
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddSong())

    @discord.ui.button(label="Borrar una")
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(RemoveSong())

    @discord.ui.button(label="Vaciar todo", style=discord.ButtonStyle.danger)
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Pide un segundo toque antes de borrar
        if button.label == "Vaciar todo":
            button.label = "Confirmar vaciado"
            return await interaction.response.edit_message(view=self)
        await interaction.response.defer()
        await set_favorites(interaction.user.id, [])
        await interaction.edit_original_response(content="Colección vaciada.", view=None)


class SongView(discord.ui.LayoutView):
    def __init__(self, title: str, station: str, details: dict):
        super().__init__(timeout=900)
        self.title = title
        term = quote(title, safe="")

        safe_title = discord.utils.escape_markdown(title)
        text = discord.ui.TextDisplay(
            f"### Reproduciendo ahora\n**{safe_title}**\nRadio {station}"
        )
        box = discord.ui.Container(accent_color=COLOR)
        cover = details.get("artworkUrl100")
        if cover:
            thumb = discord.ui.Thumbnail(cover.replace("100x100", "600x600"))
            box.add_item(discord.ui.Section(text, accessory=thumb))
        else:
            box.add_item(text)
        box.add_item(discord.ui.Separator())

        apple = details.get("trackViewUrl") or f"https://music.apple.com/search?term={term}"
        links = {
            "Spotify": f"https://open.spotify.com/search/{term}",
            "YouTube Music": f"https://music.youtube.com/search?q={term}",
            "Apple Music": apple,
            "SoundCloud": f"https://soundcloud.com/search?q={term}",
            "Deezer": f"https://www.deezer.com/search/{term}",
        }
        box.add_item(
            discord.ui.ActionRow(
                *[discord.ui.Button(label=n, url=u) for n, u in links.items()]
            )
        )

        self.like = discord.ui.Button(label="Me gusta", style=discord.ButtonStyle.success)
        self.dislike = discord.ui.Button(label="No me gusta")
        self.like.callback = self.on_like
        self.dislike.callback = self.on_dislike
        save_button = discord.ui.Button(
            label="Guardar", style=discord.ButtonStyle.primary
        )
        save_button.callback = self.on_save
        box.add_item(discord.ui.ActionRow(self.like, self.dislike, save_button))
        self.add_item(box)

    async def on_save(self, interaction: discord.Interaction):
        await add_favorite(interaction, self.title)

    async def on_like(self, interaction: discord.Interaction):
        await self.vote(interaction, "likes", "dislikes")

    async def on_dislike(self, interaction: discord.Interaction):
        await self.vote(interaction, "dislikes", "likes")

    async def vote(self, interaction: discord.Interaction, add: str, remove: str):
        if bot.db is None:
            return await interaction.response.send_message(
                "Los votos no están disponibles.", ephemeral=True
            )
        await interaction.response.defer(ephemeral=True)
        votes = bot.db.database["votos"]
        try:
            await votes.update_one(
                {"_id": self.title},
                {"$addToSet": {add: interaction.user.id},
                 "$pull": {remove: interaction.user.id}},
                upsert=True,
            )
            data = await votes.find_one({"_id": self.title})
        except Exception as e:
            print("ERROR DE BASE DE DATOS:", type(e).__name__)
            return await interaction.followup.send("No pude guardar tu voto.", ephemeral=True)
        await interaction.followup.send(
            f"Voto guardado. Me gusta: {len(data.get('likes', []))} | "
            f"No me gusta: {len(data.get('dislikes', []))}",
            ephemeral=True,
        )


def can_manage(interaction: discord.Interaction) -> bool:
    return interaction.user.guild_permissions.manage_guild


class NewStation(discord.ui.Modal, title="Nueva estación"):
    nombre = discord.ui.TextInput(label="Nombre", max_length=40)
    enlace = discord.ui.TextInput(
        label="Enlace directo de la radio",
        placeholder="https://...",
        max_length=300,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        name = " ".join(self.nombre.value.split())
        url = self.enlace.value.strip()
        custom = (await load(interaction.guild_id)).get("custom", {})

        error = None
        if not re.fullmatch(r"[\w '\-]{2,40}", name):
            error = "Usa solo letras, números, espacios o guiones en el nombre."
        elif name.lower() in {n.lower() for n in [*RADIOS, *custom]}:
            error = "Ya existe una estación con ese nombre."
        elif len(custom) >= MAX_CUSTOM:
            error = f"Máximo {MAX_CUSTOM} estaciones propias."
        elif not await is_public_url(url):
            error = "Ese enlace no es válido."
        else:
            try:
                if not await wavelink.Playable.search(url):
                    error = "No pude cargar audio desde ese enlace."
            except (wavelink.LavalinkLoadException, wavelink.LavalinkException):
                error = "No pude cargar audio desde ese enlace."
        if not error:
            await save(interaction.guild_id, custom={**custom, name: url})
        await interaction.followup.send(
            error or f"Estación **{name}** creada. Usa /station para elegirla.",
            ephemeral=True,
        )


class DeleteSelect(discord.ui.Select):
    def __init__(self, names):
        super().__init__(
            placeholder="Elige la estación que quieres borrar",
            options=[discord.SelectOption(label=n) for n in names],
        )

    async def callback(self, interaction: discord.Interaction):
        if not can_manage(interaction):
            return
        custom = (await load(interaction.guild_id)).get("custom", {})
        custom.pop(self.values[0], None)
        await save(interaction.guild_id, custom=custom)
        await interaction.response.edit_message(
            content=f"Estación **{self.values[0]}** borrada.", view=None
        )


class StationView(discord.ui.LayoutView):
    def __init__(self, current: str, names):
        super().__init__(timeout=900)
        box = discord.ui.Container(accent_color=COLOR)
        box.add_item(
            discord.ui.TextDisplay(
                f"**Estación actual:** {current}\n-# {len(names)} estaciones disponibles"
            )
        )
        box.add_item(discord.ui.ActionRow(StationSelect(names, "stations")))
        create = discord.ui.Button(
            label="Crear una nueva estación", style=discord.ButtonStyle.primary
        )
        manage = discord.ui.Button(label="Gestionar estaciones")
        create.callback = self.on_create
        manage.callback = self.on_manage
        box.add_item(discord.ui.ActionRow(create, manage))
        self.add_item(box)

    async def allowed(self, interaction: discord.Interaction) -> bool:
        if bot.db is None:
            text = "La base de datos no está configurada."
        elif not can_manage(interaction):
            text = "Necesitas el permiso Gestionar servidor."
        else:
            return True
        await interaction.response.send_message(text, ephemeral=True)
        return False

    async def on_create(self, interaction: discord.Interaction):
        if await self.allowed(interaction):
            await interaction.response.send_modal(NewStation())

    async def on_manage(self, interaction: discord.Interaction):
        if not await self.allowed(interaction):
            return
        custom = (await load(interaction.guild_id)).get("custom", {})
        if not custom:
            return await interaction.response.send_message(
                "Todavía no hay estaciones propias.", ephemeral=True
            )
        view = discord.ui.View(timeout=300)
        view.add_item(DeleteSelect(custom))
        await interaction.response.send_message(view=view, ephemeral=True)


XP_PER_LEVEL = 100  # 1 XP por minuto escuchando
ACCENT = (178, 99, 242)


FRAMES = 30


def draw_card(avatar_bytes: bytes, name: str, minutes: int, rank) -> io.BytesIO:
    """Banner animado en GIF."""
    level, xp = divmod(minutes, XP_PER_LEVEL)
    avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
    mask = Image.new("L", (168, 168), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, 167, 167), fill=255)
    face = ImageOps.fit(avatar, (168, 168))

    white, soft = (255, 255, 255), (205, 188, 232)
    big = ImageFont.load_default(size=38)
    medium = ImageFont.load_default(size=28)
    small = ImageFont.load_default(size=18)
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    while measure.textlength(name, font=big) > 380 and len(name) > 1:
        name = name[:-1]

    base = ImageOps.colorize(
        Image.linear_gradient("L").rotate(90).resize((800, 260)),
        (44, 16, 76), (14, 11, 28),
    ).convert("RGBA")
    fill = max(22, int(520 * xp / XP_PER_LEVEL)) if xp else 0

    frames = []
    for frame in range(FRAMES):
        t = frame / FRAMES
        wave = math.sin(2 * math.pi * t)

        # Luces de fondo que se mueven
        glow = Image.new("RGBA", (200, 65), (0, 0, 0, 0))
        pen = ImageDraw.Draw(glow)
        pen.ellipse((100 + 25 * wave, -20, 175 + 25 * wave, 40), fill=(178, 99, 242, 120))
        pen.ellipse((20 - 15 * wave, 30, 90 - 15 * wave, 85), fill=(90, 70, 230, 100))
        glow = glow.filter(ImageFilter.GaussianBlur(10)).resize((800, 260))
        card = Image.alpha_composite(base, glow)
        draw = ImageDraw.Draw(card)

        # Anillo que gira alrededor del avatar
        draw.ellipse((30, 38, 214, 222), outline=(80, 60, 112), width=6)
        start = 360 * t
        draw.arc((30, 38, 214, 222), start, start + 110, fill=ACCENT, width=6)
        draw.arc((30, 38, 214, 222), start + 180, start + 290, fill=ACCENT, width=6)
        card.paste(face, (38, 46), mask)

        draw.text((244, 62), name, font=big, fill=white, anchor="lm")
        draw.text((244, 108), f"NIVEL {level}", font=medium, fill=ACCENT, anchor="lm")
        details = f"{minutes / 60:.1f} horas    Puesto {'#' + str(rank) if rank else '-'}"
        draw.text((244, 145), details, font=small, fill=soft, anchor="lm")

        # Ecualizador
        for bar in range(8):
            height = 14 + 46 * abs(math.sin(math.pi * (t * 2 + bar * 0.23)))
            x = 662 + bar * 14
            draw.rounded_rectangle((x, 100 - height, x + 8, 100), radius=4, fill=ACCENT)

        # Barra de progreso con brillo
        draw.rounded_rectangle((244, 176, 764, 200), radius=12, fill=(52, 40, 76))
        if fill:
            bar_image = Image.new("RGBA", (fill, 24), ACCENT + (255,))
            shine = int(-60 + (fill + 60) * t)
            ImageDraw.Draw(bar_image).polygon(
                [(shine, 24), (shine + 20, 0), (shine + 44, 0), (shine + 24, 24)],
                fill=(214, 172, 255, 255),
            )
            shape = Image.new("L", (fill, 24), 0)
            ImageDraw.Draw(shape).rounded_rectangle((0, 0, fill - 1, 23), radius=11, fill=255)
            card.paste(bar_image, (244, 176), shape)
        draw.text((764, 224), f"{xp} / {XP_PER_LEVEL} XP", font=small, fill=soft, anchor="rm")
        draw.text((244, 224), "KYZU RADIO", font=small, fill=soft, anchor="lm")

        frames.append(card.convert("RGB").quantize(colors=128))

    output = io.BytesIO()
    frames[0].save(
        output, "GIF", save_all=True, append_images=frames[1:], duration=70, loop=0
    )
    output.seek(0)
    return output


# Banners animados: color oscuro, color principal
BANNERS = {
    "play": ((30, 12, 62), (178, 99, 242)),
    "stop": ((52, 12, 26), (242, 99, 130)),
    "song": ((8, 40, 52), (80, 210, 220)),
    "station": ((12, 24, 66), (99, 140, 242)),
    "volumen": ((10, 46, 32), (90, 220, 150)),
    "sleeping": ((8, 10, 34), (190, 180, 255)),
    "help": ((48, 14, 56), (230, 110, 220)),
    "leaderboard": ((50, 32, 8), (250, 190, 80)),
    "collection": ((58, 10, 40), (255, 110, 170)),
    "personalizar": ((36, 18, 70), (140, 200, 255)),
}


def draw_motif(draw, name: str, t: float, color):
    """Animación propia de cada comando, en la zona derecha."""
    wave = math.sin(2 * math.pi * t)
    if name == "play":
        for i in range(9):
            h = 20 + 110 * abs(math.sin(math.pi * (t * 2 + i * 0.21)))
            draw.rounded_rectangle((520 + i * 26, 185 - h, 536 + i * 26, 185), 8, fill=color)
    elif name == "stop":
        for i in range(4):
            p = (t + i / 4) % 1
            r = 110 * (1 - p) + 20
            draw.ellipse((630 - r, 120 - r, 630 + r, 120 + r), outline=color, width=int(2 + 6 * p))
        draw.rounded_rectangle((608, 98, 652, 142), 8, fill=color)
    elif name == "song":
        for i in range(5):
            x = 530 + i * 55
            y = 130 + 45 * math.sin(2 * math.pi * (t + i * 0.2))
            draw.ellipse((x, y, x + 24, y + 18), fill=color)
            draw.line((x + 22, y + 9, x + 22, y - 45), fill=color, width=5)
            draw.line((x + 22, y - 45, x + 40, y - 30), fill=color, width=6)
    elif name == "station":
        draw.line((630, 120, 630, 210), fill=color, width=8)
        draw.ellipse((618, 108, 642, 132), fill=color)
        for i in range(3):
            r = 25 + 90 * ((t + i / 3) % 1)
            box = (630 - r, 120 - r, 630 + r, 120 + r)
            draw.arc(box, -40, 40, fill=color, width=6)
            draw.arc(box, 140, 220, fill=color, width=6)
    elif name == "volumen":
        level = 5 + 4.4 * wave
        for i in range(10):
            h = 20 + i * 13
            fill = color if i <= level else (50, 80, 66)
            draw.rounded_rectangle((520 + i * 24, 190 - h, 535 + i * 24, 190), 6, fill=fill)
    elif name == "sleeping":
        draw.ellipse((590, 60, 700, 170), fill=color)
        draw.ellipse((625, 45, 735, 155), fill=(14, 16, 44))
        for i in range(3):
            p = (t + i / 3) % 1
            size = 16 + 22 * p
            draw.text((560 - 50 * p, 160 - 120 * p), "Z", font=ImageFont.load_default(size=size), fill=color)
        for i, (x, y) in enumerate(((480, 50), (530, 200), (750, 190), (460, 130))):
            r = 2 + 3 * abs(math.sin(math.pi * (t + i * 0.25)))
            draw.ellipse((x - r, y - r, x + r, y + r), fill=color)
    elif name == "help":
        draw.text((630, 120), "?", font=ImageFont.load_default(size=110), fill=color, anchor="mm")
        for i in range(6):
            angle = 2 * math.pi * (t / 6 + i / 6) * 1
            x, y = 630 + 95 * math.cos(angle), 120 + 80 * math.sin(angle)
            r = 7 + 4 * abs(math.sin(math.pi * (t + i / 6)))
            draw.ellipse((x - r, y - r, x + r, y + r), fill=color)
    elif name == "leaderboard":
        for i, (number, height) in enumerate((("2", 80), ("1", 120), ("3", 55))):
            x = 530 + i * 70
            h = height + 8 * math.sin(2 * math.pi * (t + i / 3))
            draw.rounded_rectangle((x, 200 - h, x + 60, 200), 8, fill=color)
            draw.text((x + 30, 200 - h / 2), number, font=ImageFont.load_default(size=30), fill=(50, 32, 8), anchor="mm")
        r = 14 + 6 * wave
        points = []
        for i in range(10):
            a = math.pi * i / 5 - math.pi / 2
            d = r if i % 2 == 0 else r / 2
            points.append((630 + d * math.cos(a), 40 + d * math.sin(a)))
        draw.polygon(points, fill=color)
    elif name == "personalizar":
        for i, shade in enumerate((color, (178, 99, 242), (255, 110, 170), (250, 190, 80))):
            angle = 2 * math.pi * (t + i / 4)
            x, y = 630 + 70 * math.cos(angle), 120 + 70 * math.sin(angle)
            draw.ellipse((x - 26, y - 26, x + 26, y + 26), fill=shade)
    else:  # collection: corazones que suben
        for i in range(6):
            p = (t + i / 6) % 1
            x = 520 + (i * 47) % 230
            y = 220 - 200 * p
            r = 8 + 10 * math.sin(math.pi * p)
            draw.ellipse((x - r, y - r, x, y), fill=color)
            draw.ellipse((x, y - r, x + r, y), fill=color)
            draw.polygon([(x - r, y - r / 2.5), (x + r, y - r / 2.5), (x, y + r)], fill=color)


@functools.lru_cache(maxsize=None)
def banner_bytes(name: str) -> bytes:
    dark, color = BANNERS[name]
    base = ImageOps.colorize(
        Image.linear_gradient("L").rotate(90).resize((800, 240)), dark, (12, 10, 22)
    )
    frames = []
    for number in range(24):
        t = number / 24
        card = base.copy()
        draw = ImageDraw.Draw(card)
        draw.text((45, 100), name.upper(), font=ImageFont.load_default(size=54), fill=(255, 255, 255), anchor="lm")
        draw.text((48, 150), "KYZU RADIO", font=ImageFont.load_default(size=24), fill=color, anchor="lm")
        line = 48 + 120 + 60 * math.sin(2 * math.pi * t)
        draw.rounded_rectangle((48, 178, line, 186), 4, fill=color)
        draw_motif(draw, name, t, color)
        frames.append(card.quantize(colors=96))
    output = io.BytesIO()
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    return output.getvalue()


async def banner_file(name: str) -> discord.File:
    data = await asyncio.to_thread(banner_bytes, name)
    return discord.File(io.BytesIO(data), f"{name}.gif")


async def with_banner(view: discord.ui.LayoutView, name: str):
    """Pone el banner arriba de la tarjeta y devuelve el archivo a adjuntar."""
    box = view.children[0]
    items = list(box.children)
    box.clear_items()
    box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{name}.gif")))
    for item in items:
        box.add_item(item)
    return await banner_file(name)


async def send_card(interaction, view, name: str, **kwargs):
    file = await with_banner(view, name)
    await interaction.followup.send(view=view, file=file, **kwargs)


async def edit_card(interaction, view, name: str, **kwargs):
    file = await with_banner(view, name)
    await interaction.edit_original_response(view=view, attachments=[file], **kwargs)


PAGE_SIZE = 10
PERIODS = {"total": "Todo el tiempo", "semana": "Esta semana", "mes": "Este mes"}


def listeners():
    return bot.db.database["oyentes"]


def period_key(period: str) -> str:
    today = dt.datetime.now(dt.timezone.utc)
    if period == "semana":
        year, week, _ = today.isocalendar()
        return f"{year}-{week:02d}"
    return f"{today.year}-{today.month:02d}"


def period_field(period: str) -> str:
    if period == "total":
        return "total"
    return f"{'semanas' if period == 'semana' else 'meses'}.{period_key(period)}"


def minutes_of(data: dict, period: str) -> int:
    value = data
    for part in period_field(period).split("."):
        value = value.get(part, 0) if value else 0
    return value or 0


async def leaderboard_view(guild_id: int, period: str = "total", page: int = 0):
    field = period_field(period)
    query = {"guild": guild_id, field: {"$gt": 0}, "privado": {"$ne": True}}
    total = await listeners().count_documents(query)
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    cursor = listeners().find(query).sort(field, -1)
    rows = await cursor.skip(page * PAGE_SIZE).limit(PAGE_SIZE).to_list()
    return Leaderboard(rows, period, page, pages)


class Leaderboard(discord.ui.LayoutView):
    def __init__(self, rows, period: str, page: int, pages: int):
        super().__init__(timeout=900)
        self.period, self.page = period, page

        lines = []
        for number, row in enumerate(rows, page * PAGE_SIZE + 1):
            minutes = minutes_of(row, period)
            lines.append(
                f"`#{number}` <@{row['user']}>  `{minutes} XP`  {minutes / 60:.1f} h"
            )
        box = discord.ui.Container(accent_color=COLOR)
        box.add_item(
            discord.ui.TextDisplay(f"### Clasificación - {PERIODS[period]}")
        )
        box.add_item(discord.ui.Separator())
        box.add_item(
            discord.ui.TextDisplay("\n".join(lines) or "Todavía no hay oyentes.")
        )
        box.add_item(discord.ui.TextDisplay(f"-# Página {page + 1} de {pages}"))

        previous = discord.ui.Button(label="<", disabled=page == 0)
        following = discord.ui.Button(label=">", disabled=page >= pages - 1)
        change = discord.ui.Button(
            label=PERIODS[period], style=discord.ButtonStyle.primary
        )
        settings = discord.ui.Button(label="Configuración")
        previous.callback = self.on_previous
        following.callback = self.on_next
        change.callback = self.on_period
        settings.callback = self.on_settings
        box.add_item(discord.ui.ActionRow(previous, following, change, settings))
        self.add_item(box)

    async def show(self, interaction: discord.Interaction, period: str, page: int):
        await interaction.response.defer()
        view = await leaderboard_view(interaction.guild_id, period, page)
        await edit_card(interaction, view, "leaderboard")

    async def on_previous(self, interaction: discord.Interaction):
        await self.show(interaction, self.period, self.page - 1)

    async def on_next(self, interaction: discord.Interaction):
        await self.show(interaction, self.period, self.page + 1)

    async def on_period(self, interaction: discord.Interaction):
        order = list(PERIODS)
        following = order[(order.index(self.period) + 1) % len(order)]
        await self.show(interaction, following, 0)

    async def on_settings(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        view = await settings_view(interaction.guild_id, interaction.user.id)
        await interaction.followup.send(view=view, ephemeral=True)


async def settings_view(guild_id: int, user_id: int):
    rewards = (await load(guild_id)).get("rewards", {})
    data = await listeners().find_one({"_id": f"{guild_id}:{user_id}"}) or {}
    return Settings(rewards, data.get("privado", False))


class Settings(discord.ui.LayoutView):
    def __init__(self, rewards: dict, private: bool):
        super().__init__(timeout=600)
        roles = "\n".join(
            f"Nivel {level}: <@&{role}>"
            for level, role in sorted(rewards.items(), key=lambda r: int(r[0]))
        )
        box = discord.ui.Container(accent_color=COLOR)
        box.add_item(
            discord.ui.TextDisplay(
                "### Clasificación - Configuración\n"
                f"**Roles de recompensa:** {len(rewards)}\n{roles}\n"
                f"**Privacidad de tu perfil:** {'Privado' if private else 'Público'}"
            )
        )
        reward = discord.ui.Button(label="Roles de recompensa")
        privacy = discord.ui.Button(label="Cambiar privacidad")
        reset = discord.ui.Button(
            label="Restablecer", style=discord.ButtonStyle.danger
        )
        reward.callback = self.on_reward
        privacy.callback = self.on_privacy
        reset.callback = self.on_reset
        box.add_item(discord.ui.ActionRow(reward, privacy, reset))
        self.add_item(box)

    async def on_privacy(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild_id, user_id = interaction.guild_id, interaction.user.id
        key = f"{guild_id}:{user_id}"
        data = await listeners().find_one({"_id": key}) or {}
        await listeners().update_one(
            {"_id": key},
            {"$set": {"guild": guild_id, "user": user_id,
                      "privado": not data.get("privado", False)}},
            upsert=True,
        )
        await interaction.edit_original_response(
            view=await settings_view(guild_id, user_id)
        )

    async def on_reward(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_roles:
            return await interaction.response.send_message(
                "Necesitas el permiso Gestionar roles.", ephemeral=True
            )
        await interaction.response.send_message(
            "Elige el nivel y el rol. Para quitar una recompensa, elige solo el nivel y pulsa Quitar.",
            view=RewardView(),
            ephemeral=True,
        )

    async def on_reset(self, interaction: discord.Interaction):
        if not can_manage(interaction):
            return await interaction.response.send_message(
                "Necesitas el permiso Gestionar servidor.", ephemeral=True
            )
        await interaction.response.send_message(
            "Se borrará el XP de todo el servidor. No se puede deshacer.",
            view=ConfirmReset(),
            ephemeral=True,
        )


class RewardView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        self.level = None

    @discord.ui.select(
        placeholder="Nivel",
        options=[discord.SelectOption(label=str(n)) for n in (1, 5, 10, 20, 30, 50, 75, 100)],
    )
    async def pick_level(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.level = select.values[0]
        await interaction.response.defer()

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Rol")
    async def pick_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role, user = select.values[0], interaction.user
        if not user.guild_permissions.manage_roles:
            return
        if not self.level:
            text = "Primero elige el nivel."
        elif not role.is_assignable():
            text = "No puedo dar ese rol. Pon mi rol por encima y dame Gestionar roles."
        elif user.id != interaction.guild.owner_id and role >= user.top_role:
            text = "Ese rol está igual o por encima del tuyo."
        else:
            rewards = (await load(interaction.guild_id)).get("rewards", {})
            await save(interaction.guild_id, rewards={**rewards, self.level: role.id})
            text = f"Al llegar al nivel {self.level} se dará {role.mention}."
        await interaction.response.send_message(text, ephemeral=True)

    @discord.ui.button(label="Quitar")
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_roles:
            return
        rewards = (await load(interaction.guild_id)).get("rewards", {})
        if rewards.pop(self.level, None) is None:
            text = "Elige un nivel que tenga recompensa."
        else:
            await save(interaction.guild_id, rewards=rewards)
            text = f"Recompensa del nivel {self.level} quitada."
        await interaction.response.send_message(text, ephemeral=True)


class ConfirmReset(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label="Sí, borrar todo", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not can_manage(interaction):
            return
        await interaction.response.defer()
        await listeners().update_many(
            {"guild": interaction.guild_id},
            {"$unset": {"total": "", "semanas": "", "meses": ""}},
        )
        await interaction.edit_original_response(
            content="Clasificación restablecida.", view=None
        )


class OrakRadioBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents.default(),
        )
        self.timers: dict[int, asyncio.Task] = {}
        self.restored = False
        self.command_ids: dict[str, int] = {}
        self.db = None
        if MONGO_URI:
            mongo = AsyncMongoClient(MONGO_URI, serverSelectionTimeoutMS=2000)
            self.db = mongo["orak_radio"]["servidores"]

    async def setup_hook(self):
        node = wavelink.Node(uri=LAVALINK_URI, password=LAVALINK_PASSWORD)
        await wavelink.Pool.connect(client=self, nodes=[node])
        self.add_view(Panel())  # los paneles viejos siguen funcionando
        if self.db is not None:
            self.count_listening.start()
        synced = await self.tree.sync()  # borra los comandos que ya no existen
        self.command_ids = {c.name: c.id for c in synced}

    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        print(f"Lavalink conectado: {payload.node.identifier}")
        if not self.restored:
            self.restored = True
            self.restore_task = asyncio.create_task(self.restore())

    @tasks.loop(minutes=1)
    async def count_listening(self):
        """Suma 1 minuto a quien esté escuchando con el bot."""
        for player in list(self.voice_clients):
            if not getattr(player, "station", None) or not player.playing:
                continue
            for member in player.channel.members:
                voice = member.voice
                if member.bot or not voice or voice.self_deaf or voice.deaf:
                    continue
                try:
                    await self.add_minute(member)
                except Exception as e:
                    print("ERROR AL SUMAR TIEMPO:", type(e).__name__)

    async def add_minute(self, member: discord.Member):
        guild_id = member.guild.id
        data = await listeners().find_one_and_update(
            {"_id": f"{guild_id}:{member.id}"},
            {
                "$set": {"guild": guild_id, "user": member.id},
                "$inc": {
                    "total": 1,
                    f"semanas.{period_key('semana')}": 1,
                    f"meses.{period_key('mes')}": 1,
                },
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        level = data["total"] // XP_PER_LEVEL
        rewards = (await load(guild_id)).get("rewards", {})
        for needed, role_id in rewards.items():
            role = member.guild.get_role(role_id)
            if role and level >= int(needed) and role not in member.roles:
                if role.is_assignable():
                    await member.add_roles(role, reason="Recompensa de Kyzu Radio")

    @count_listening.before_loop
    async def before_count(self):
        await self.wait_until_ready()

    async def restore(self):
        """Tras un reinicio, vuelve a los canales donde estaba sonando."""
        await self.wait_until_ready()
        if self.db is None:
            return
        try:
            saved = await self.db.find({"active": True}).to_list()
        except Exception as e:
            print("ERROR DE BASE DE DATOS:", type(e).__name__)
            return
        for data in saved:
            channel = self.get_channel(data.get("channel_id", 0))
            if not channel or channel.guild.voice_client:
                continue
            try:
                player = await channel.connect(cls=wavelink.Player, self_deaf=True)
                name = data.get("station")
                await play_station(player, name if name in await all_stations(channel.guild.id) else "Bad Bunny")
            except Exception as e:
                print("NO SE PUDO VOLVER AL CANAL:", e)

    async def on_voice_state_update(self, member, before, after):
        # Si mueven o expulsan al bot, se actualiza lo guardado
        if member.id != self.user.id or before.channel == after.channel:
            return
        if after.channel:
            await save(member.guild.id, channel_id=after.channel.id)
        else:
            await save(member.guild.id, active=False)

    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        player = payload.player
        if not player or payload.reason in ("replaced", "loadFailed", "cleanup"):
            return
        # Si la señal se corta, vuelve a conectar la misma radio
        name = getattr(player, "station", None)
        if name and player.connected:
            await asyncio.sleep(3)
            await play_station(player, name)

    async def on_wavelink_track_exception(
        self, payload: wavelink.TrackExceptionEventPayload
    ):
        print("ERROR DE PISTA:", payload.exception)

    async def on_wavelink_websocket_closed(
        self, payload: wavelink.WebsocketClosedEventPayload
    ):
        print("VOZ CERRADA:", payload.code, payload.reason)


bot = OrakRadioBot()


@bot.tree.command(name="play", description="Conecta Kyzu Radio a tu canal de voz")
@app_commands.guild_only()
async def play(interaction: discord.Interaction):
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.response.send_message(
            "Entra a un canal de voz primero.", ephemeral=True
        )
    await interaction.response.defer()

    channel = interaction.user.voice.channel
    player = interaction.guild.voice_client
    if not player:
        player = await channel.connect(cls=wavelink.Player, self_deaf=True)
    elif player.channel != channel:
        await player.move_to(channel)

    name = getattr(player, "station", None) or (
        await load(interaction.guild_id)
    ).get("station")
    if name not in await all_stations(interaction.guild_id):
        name = random.choice(list(RADIOS))
    if not await play_station(player, name):
        return await interaction.followup.send(f"La radio de {name} no cargó.")
    await save(interaction.guild_id, station=name, channel_id=channel.id, active=True)
    view = Panel(name, channel, await all_stations(interaction.guild_id))
    await send_card(interaction, view, "play")


@bot.tree.command(name="stop", description="Desconecta Kyzu Radio")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    player = await control_player(interaction)
    if not player:
        return
    await interaction.response.defer()
    await send_card(interaction, notice(await leave(interaction.guild)), "stop")


@bot.tree.command(name="song", description="Muestra la canción que está sonando")
@app_commands.guild_only()
async def song(interaction: discord.Interaction):
    player = interaction.guild.voice_client
    station = getattr(player, "station", None)
    if not station:
        return await interaction.response.send_message(
            "No está sonando nada. Usa /play.", ephemeral=True
        )
    await interaction.response.defer()
    url = (await all_stations(interaction.guild_id)).get(station)
    title = await stream_title(url, station in RADIOS) if url else None
    if not title:
        text = f"Radio {station}: la emisora no informa el nombre de la canción."
        return await send_card(interaction, notice(text), "song")
    view = SongView(title, station, await song_details(title))
    await send_card(interaction, view, "song")


@bot.tree.command(name="station", description="Elige o crea estaciones")
@app_commands.guild_only()
async def station_command(interaction: discord.Interaction):
    await interaction.response.defer()
    current = getattr(interaction.guild.voice_client, "station", None) or "Ninguna"
    names = await all_stations(interaction.guild_id)
    await send_card(interaction, StationView(current, names), "station")


@bot.tree.command(name="volumen", description="Cambia el volumen (0 a 150)")
@app_commands.describe(nivel="Volumen en porcentaje")
@app_commands.guild_only()
async def volumen(
    interaction: discord.Interaction, nivel: app_commands.Range[int, 0, 150]
):
    player = await control_player(interaction)
    if not player:
        return
    await interaction.response.defer()
    await player.set_volume(nivel)
    await save(interaction.guild_id, volume=nivel)
    await send_card(interaction, notice(f"Volumen ajustado a {nivel}%."), "volumen")


@bot.tree.command(name="sleeping", description="Establece un temporizador de sueño")
@app_commands.describe(minutos="Minutos antes de desconectar (0 para cancelar)")
@app_commands.guild_only()
async def sleeping(
    interaction: discord.Interaction, minutos: app_commands.Range[int, 0, 480]
):
    if not await control_player(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    cancel_timer(interaction.guild_id)
    if minutos:
        bot.timers[interaction.guild_id] = asyncio.create_task(
            sleep_then_leave(interaction.guild, minutos)
        )
        text = f"Me desconectaré en {minutos} minutos."
    else:
        text = "Temporizador cancelado."
    await send_card(interaction, notice(text), "sleeping", ephemeral=True)


@bot.tree.command(name="profile", description="Muestra tu perfil de oyente")
@app_commands.describe(usuario="Ver el perfil de otra persona")
@app_commands.guild_only()
async def profile(
    interaction: discord.Interaction, usuario: discord.Member | None = None
):
    if bot.db is None:
        return await interaction.response.send_message(
            "La base de datos no está configurada.", ephemeral=True
        )
    await interaction.response.defer()
    user = usuario or interaction.user
    guild_id = interaction.guild_id
    try:
        data = await listeners().find_one({"_id": f"{guild_id}:{user.id}"}) or {}
        private = data.get("privado", False)
        if private and user.id != interaction.user.id:
            return await interaction.followup.send("Ese perfil es privado.")
        minutes = data.get("total", 0)
        rank = None
        if minutes and not private:
            rank = 1 + await listeners().count_documents(
                {"guild": guild_id, "total": {"$gt": minutes}, "privado": {"$ne": True}}
            )
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)
        return await interaction.followup.send("No pude leer el perfil.")
    avatar = await user.display_avatar.replace(size=256, static_format="png").read()
    image = await asyncio.to_thread(
        draw_card, avatar, user.display_name, minutes, rank
    )
    await interaction.followup.send(file=discord.File(image, "perfil.gif"))


@bot.tree.command(name="leaderboard", description="Clasificación de oyentes")
@app_commands.guild_only()
async def leaderboard(interaction: discord.Interaction):
    if bot.db is None:
        return await interaction.response.send_message(
            "La base de datos no está configurada.", ephemeral=True
        )
    await interaction.response.defer()
    try:
        view = await leaderboard_view(interaction.guild_id)
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)
        return await interaction.followup.send("No pude leer la clasificación.")
    await send_card(
        interaction, view, "leaderboard",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="collection", description="Tu colección de canciones favoritas")
async def collection(interaction: discord.Interaction):
    if bot.db is None:
        return await interaction.response.send_message(
            "La base de datos no está configurada.", ephemeral=True
        )
    await interaction.response.defer()
    try:
        songs = await favorites(interaction.user.id)
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)
        return await interaction.followup.send("No pude leer tu colección.")
    await send_card(
        interaction, Collection(interaction.user.id, songs), "collection",
        allowed_mentions=discord.AllowedMentions.none(),
    )


MAX_IMAGE = 8 * 1024 * 1024


@bot.tree.command(
    name="bot-personalizar",
    description="Cambia el nombre, logo y banner del bot en este servidor",
)
@app_commands.describe(
    nombre="Nuevo nombre del bot aquí",
    logo="Imagen PNG, JPG o GIF",
    banner="Imagen PNG, JPG o GIF",
    restablecer="Volver al nombre, logo y banner originales",
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def personalizar(
    interaction: discord.Interaction,
    nombre: app_commands.Range[str, 1, 32] | None = None,
    logo: discord.Attachment | None = None,
    banner: discord.Attachment | None = None,
    restablecer: bool = False,
):
    async def reject(text: str):
        await interaction.followup.send(text, ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    if interaction.user.id != interaction.guild.owner_id:
        return await reject("Solo el dueño del servidor puede usar este comando.")

    changes = {}
    if restablecer:
        changes = {"nick": None, "avatar": None, "banner": None}
    else:
        if nombre:
            changes["nick"] = nombre
        for key, file in (("avatar", logo), ("banner", banner)):
            if not file:
                continue
            kind = (file.content_type or "").split(";")[0]
            if kind not in ("image/png", "image/jpeg", "image/gif"):
                return await reject("El logo y el banner deben ser PNG, JPG o GIF.")
            if file.size > MAX_IMAGE:
                return await reject("Cada imagen debe pesar menos de 8 MB.")
            changes[key] = await file.read()
    if not changes:
        return await reject("Elige un nombre, un logo, un banner o restablecer.")

    try:
        await interaction.guild.me.edit(**changes, reason="Pedido por el dueño")
    except (discord.HTTPException, ValueError) as e:
        print("ERROR AL PERSONALIZAR:", e)
        return await reject(
            "Discord no aceptó el cambio. Espera unos minutos o prueba otra imagen."
        )
    text = "Perfil restablecido." if restablecer else "Listo. El cambio es solo en este servidor."
    await send_card(interaction, notice(text), "personalizar", ephemeral=True)


@bot.tree.command(name="help", description="Lista de comandos de Kyzu Radio")
async def help_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(title="Kyzu Radio", description="Comandos", colour=COLOR)
    embed.set_image(url="attachment://help.gif")
    for command in bot.tree.get_commands():
        command_id = bot.command_ids.get(command.name)
        mention = f"</{command.name}:{command_id}>" if command_id else f"/{command.name}"
        embed.add_field(
            name=command.description,
            value=f"{mention}\nID: `{command_id or '-'}`",
            inline=False,
        )
    links = discord.ui.View()
    invite = discord.utils.oauth_url(
        bot.application_id,
        permissions=discord.Permissions(
            view_channel=True, send_messages=True, embed_links=True,
            attach_files=True, connect=True, speak=True,
        ),
    )
    links.add_item(discord.ui.Button(label="Invitar", url=invite))
    await interaction.followup.send(
        embed=embed, view=links, file=await banner_file("help"), ephemeral=True
    )


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
