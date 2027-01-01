import asyncio
import io
import ipaddress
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
from pymongo import AsyncMongoClient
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
            view = StationView(name, names)
        else:
            view = Panel(name, player.channel, names)
        await interaction.edit_original_response(view=view)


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
        await interaction.followup.send(view=notice(await leave(interaction.guild)))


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
        box.add_item(discord.ui.ActionRow(self.like, self.dislike))
        self.add_item(box)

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


def draw_card(avatar_bytes: bytes, name: str, minutes: int) -> io.BytesIO:
    level, xp = divmod(minutes, XP_PER_LEVEL)
    avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")

    card = ImageOps.fit(avatar, (900, 280)).filter(ImageFilter.GaussianBlur(28))
    card = card.convert("RGBA")
    card.alpha_composite(Image.new("RGBA", card.size, (10, 8, 18, 170)))
    draw = ImageDraw.Draw(card)

    mask = Image.new("L", (200, 200), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, 199, 199), fill=255)
    draw.ellipse((34, 34, 246, 246), fill=ACCENT)
    card.paste(ImageOps.fit(avatar, (200, 200)), (40, 40), mask)

    big = ImageFont.load_default(size=40)
    small = ImageFont.load_default(size=28)
    white = (255, 255, 255)
    hours = f"{minutes / 60:.1f}"
    draw.text((860, 60), f"HORAS {hours}   NIVEL {level}", font=small, fill=white, anchor="rm")
    while draw.textlength(name, font=big) > 420 and len(name) > 1:
        name = name[:-1]
    draw.text((280, 160), name, font=big, fill=white, anchor="lm")
    draw.text((860, 162), f"{xp} / {XP_PER_LEVEL}", font=small, fill=white, anchor="rm")

    draw.rounded_rectangle((280, 195, 860, 235), radius=20, fill=(60, 55, 75))
    if xp:
        width = max(40, int(580 * xp / XP_PER_LEVEL))
        draw.rounded_rectangle((280, 195, 280 + width, 235), radius=20, fill=ACCENT)

    output = io.BytesIO()
    card.save(output, "PNG")
    output.seek(0)
    return output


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
        profiles = self.db.database["perfiles"]
        for player in list(self.voice_clients):
            if not getattr(player, "station", None) or not player.playing:
                continue
            for member in player.channel.members:
                voice = member.voice
                if member.bot or not voice or voice.self_deaf or voice.deaf:
                    continue
                try:
                    await profiles.update_one(
                        {"_id": member.id}, {"$inc": {"minutos": 1}}, upsert=True
                    )
                except Exception as e:
                    print("ERROR DE BASE DE DATOS:", type(e).__name__)
                    return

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
    await interaction.followup.send(view=Panel(name, channel, await all_stations(interaction.guild_id)))


@bot.tree.command(name="stop", description="Desconecta Kyzu Radio")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    player = await control_player(interaction)
    if not player:
        return
    await interaction.response.defer()
    await interaction.followup.send(view=notice(await leave(interaction.guild)))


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
        return await interaction.followup.send(
            view=notice(f"Radio {station}: la emisora no informa el nombre de la canción.")
        )
    await interaction.followup.send(view=SongView(title, station, await song_details(title)))


@bot.tree.command(name="station", description="Elige o crea estaciones")
@app_commands.guild_only()
async def station_command(interaction: discord.Interaction):
    await interaction.response.defer()
    current = getattr(interaction.guild.voice_client, "station", None) or "Ninguna"
    names = await all_stations(interaction.guild_id)
    await interaction.followup.send(view=StationView(current, names))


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
    await interaction.followup.send(view=notice(f"Volumen ajustado a {nivel}%."))


@bot.tree.command(name="sleeping", description="Establece un temporizador de sueño")
@app_commands.describe(minutos="Minutos antes de desconectar (0 para cancelar)")
@app_commands.guild_only()
async def sleeping(
    interaction: discord.Interaction, minutos: app_commands.Range[int, 0, 480]
):
    if not await control_player(interaction):
        return
    cancel_timer(interaction.guild_id)
    if minutos:
        bot.timers[interaction.guild_id] = asyncio.create_task(
            sleep_then_leave(interaction.guild, minutos)
        )
        text = f"Me desconectaré en {minutos} minutos."
    else:
        text = "Temporizador cancelado."
    await interaction.response.send_message(view=notice(text), ephemeral=True)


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
    try:
        data = await bot.db.database["perfiles"].find_one({"_id": user.id}) or {}
    except Exception as e:
        print("ERROR DE BASE DE DATOS:", type(e).__name__)
        return await interaction.followup.send("No pude leer el perfil.")
    avatar = await user.display_avatar.replace(size=256, static_format="png").read()
    image = await asyncio.to_thread(
        draw_card, avatar, user.display_name, data.get("minutos", 0)
    )
    await interaction.followup.send(file=discord.File(image, "perfil.png"))


@bot.tree.command(name="help", description="Lista de comandos de Kyzu Radio")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(title="Kyzu Radio", description="Comandos", colour=COLOR)
    for command in bot.tree.get_commands():
        command_id = bot.command_ids.get(command.name)
        mention = f"</{command.name}:{command_id}>" if command_id else f"/{command.name}"
        embed.add_field(
            name=command.description,
            value=f"{mention}\nID: `{command_id or '-'}`",
            inline=False,
        )
    await interaction.response.send_message(embed=embed, ephemeral=True)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
