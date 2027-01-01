import asyncio
import os
import random
import re
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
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


async def play_station(player: wavelink.Player, name: str) -> bool:
    """Pone una radio. Cada servidor guarda la suya en su reproductor."""
    try:
        tracks = await wavelink.Playable.search(RADIOS[name])
        if not tracks:
            return False
        await player.play(tracks[0])
    except (wavelink.LavalinkLoadException, wavelink.LavalinkException) as e:
        print("ERROR DE RADIO:", name, e)
        return False
    player.station = name  # type: ignore[attr-defined]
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
    player: wavelink.Player | None = guild.voice_client  # type: ignore[assignment]
    if not player or not player.channel:
        cancel_timer(guild.id)
        await save(guild.id, active=False)
        return "No estaba conectado a ningún canal de voz."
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
    if not interaction.guild:
        return None
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore[assignment]
    user_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
    if not player:
        text = "No estoy conectado. Usa /play."
    elif not user_channel or user_channel != player.channel:
        text = "Entra a mi canal de voz para usar el panel."
    else:
        return player
    await interaction.response.send_message(text, ephemeral=True)
    return None


class StationSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            custom_id="orak:station",
            placeholder="Cambiar estación",
            options=[discord.SelectOption(label=n) for n in RADIOS],
        )

    async def callback(self, interaction: discord.Interaction):
        player = await control_player(interaction)
        if not player or interaction.guild_id is None:
            return
        await interaction.response.defer()
        name = self.values[0]
        if not await play_station(player, name):
            await interaction.followup.send(
                f"La radio de {name} no cargó.", ephemeral=True
            )
            return
        await save(interaction.guild_id, station=name)
        await interaction.edit_original_response(view=Panel(name, player.channel))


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
        if not interaction.guild or interaction.guild_id is None:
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
    def __init__(self, station: str = "-", channel=None):
        super().__init__(timeout=None)
        where = f"Conectado a {channel.mention}" if channel else "Sin conexión"

        box = discord.ui.Container(accent_color=COLOR)
        box.add_item(discord.ui.TextDisplay(f"## Orak Radio\n{where}"))
        box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.TextDisplay(f"**En vivo:** {station}"))
        box.add_item(discord.ui.ActionRow(StationSelect()))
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
        player = interaction.guild.voice_client if interaction.guild else None
        name = getattr(player, "station", None)
        text = f"Sonando: radio de {name}" if name else "No está sonando nada."
        await interaction.response.send_message(text, ephemeral=True)

    async def on_stop(self, interaction: discord.Interaction):
        player = await control_player(interaction)
        if not player or not interaction.guild:
            return
        await interaction.response.defer()
        await interaction.followup.send(view=notice(await leave(interaction.guild)))


async def stream_title(url: str) -> str | None:
    """Lee el nombre de la canción que la radio envía dentro del audio."""
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers={"Icy-MetaData": "1"}) as resp:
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
    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        ValueError,
    ) as e:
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

        apple = (
            details.get("trackViewUrl") or f"https://music.apple.com/search?term={term}"
        )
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
                {
                    "$addToSet": {add: interaction.user.id},
                    "$pull": {remove: interaction.user.id},
                },
                upsert=True,
            )
            data = await votes.find_one({"_id": self.title}) or {}
        except Exception as e:
            print("ERROR DE BASE DE DATOS:", type(e).__name__)
            return await interaction.followup.send(
                "No pude guardar tu voto.", ephemeral=True
            )
        await interaction.followup.send(
            f"Voto guardado. Me gusta: {len(data.get('likes', []))} | "
            f"No me gusta: {len(data.get('dislikes', []))}",
            ephemeral=True,
        )


class OrakRadioBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents.default(),
        )
        self.timers: dict[int, asyncio.Task] = {}
        self.restored = False
        self.db = None
        if MONGO_URI:
            mongo = AsyncMongoClient(MONGO_URI, serverSelectionTimeoutMS=2000)
            self.db = mongo["orak_radio"]["servidores"]

    async def setup_hook(self):
        node = wavelink.Node(uri=LAVALINK_URI, password=LAVALINK_PASSWORD)
        await wavelink.Pool.connect(client=self, nodes=[node])
        self.add_view(Panel())  # los paneles viejos siguen funcionando
        await self.tree.sync()  # borra los comandos que ya no existen

    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        print(f"Lavalink conectado: {payload.node.identifier}")
        if not self.restored:
            self.restored = True
            self.restore_task = asyncio.create_task(self.restore())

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
            guild = getattr(channel, "guild", None)
            if not channel or not guild or guild.voice_client:
                continue
            try:
                player = await channel.connect(cls=wavelink.Player, self_deaf=True)  # type: ignore[union-attr]
                name = data.get("station")
                await play_station(player, name if name in RADIOS else "Bad Bunny")
            except Exception as e:
                print("NO SE PUDO VOLVER AL CANAL:", e)

    async def on_voice_state_update(self, member, before, after):
        # Si mueven o expulsan al bot, se actualiza lo guardado
        if not self.user or member.id != self.user.id or before.channel == after.channel:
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


@bot.tree.command(name="play", description="Conecta Orak Radio a tu canal de voz")
@app_commands.guild_only()
async def play(interaction: discord.Interaction):
    if not interaction.guild or interaction.guild_id is None:
        return
    user_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
    if not user_channel:
        await interaction.response.send_message(
            "Entra a un canal de voz primero.", ephemeral=True
        )
        return
    await interaction.response.defer()

    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore[assignment]
    if not player:
        player = await user_channel.connect(cls=wavelink.Player, self_deaf=True)
    elif player.channel != user_channel:
        await player.move_to(user_channel)

    name = getattr(player, "station", None) or (
        await load(interaction.guild_id)
    ).get("station")
    if name not in RADIOS:
        name = random.choice(list(RADIOS))
    if not await play_station(player, name):
        await interaction.followup.send(f"La radio de {name} no cargó.")
        return
    await save(
        interaction.guild_id, station=name, channel_id=user_channel.id, active=True
    )
    await interaction.followup.send(view=Panel(name, user_channel))


@bot.tree.command(name="stop", description="Desconecta Orak Radio")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    player = await control_player(interaction)
    if not player or not interaction.guild:
        return
    await interaction.response.defer()
    await interaction.followup.send(view=notice(await leave(interaction.guild)))


@bot.tree.command(name="song", description="Muestra la canción que está sonando")
@app_commands.guild_only()
async def song(interaction: discord.Interaction):
    if not interaction.guild:
        return
    player = interaction.guild.voice_client
    station = getattr(player, "station", None)
    if not station or station not in RADIOS:
        await interaction.response.send_message(
            "No está sonando nada. Usa /play.", ephemeral=True
        )
        return
    await interaction.response.defer()
    title = await stream_title(RADIOS[station])
    if not title:
        await interaction.followup.send(
            view=notice(
                f"Radio {station}: la emisora no informa el nombre de la canción."
            )
        )
        return
    details = await song_details(title)
    await interaction.followup.send(view=SongView(title, station, details))


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
