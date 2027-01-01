import asyncio
import os
import random

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import wavelink

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
LAVALINK_URI = os.getenv("LAVALINK_URI", "http://lavalink.railway.internal:2333")
LAVALINK_PASSWORD = os.getenv("LAVALINK_PASSWORD", "")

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


def cancel_timer(guild_id: int):
    task = bot.timers.pop(guild_id, None)
    if task:
        task.cancel()


async def sleep_then_leave(guild: discord.Guild, minutes: int):
    await asyncio.sleep(minutes * 60)
    bot.timers.pop(guild.id, None)
    if guild.voice_client:
        await guild.voice_client.disconnect(force=False)


async def control_player(interaction: discord.Interaction) -> wavelink.Player | None:
    """Solo quien está en el mismo canal de voz puede usar el panel."""
    if not interaction.guild:
        return None
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore[assignment]
    user_channel = getattr(interaction.user, "voice", None)
    user_channel = getattr(user_channel, "channel", None)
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
        if not player:
            return
        await interaction.response.defer()
        name = self.values[0]
        if not await play_station(player, name):
            await interaction.followup.send(
                f"La radio de {name} no cargó.", ephemeral=True
            )
            return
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

        box = discord.ui.Container(accent_color=discord.Colour(0xB263F2))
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
        if not player or interaction.guild_id is None:
            return
        cancel_timer(interaction.guild_id)
        await interaction.response.send_message("Desconectado.", ephemeral=True)
        await player.disconnect()


class OrakRadioBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=discord.Intents.default(),
        )
        self.timers: dict[int, asyncio.Task] = {}

    async def setup_hook(self):
        node = wavelink.Node(uri=LAVALINK_URI, password=LAVALINK_PASSWORD)
        await wavelink.Pool.connect(client=self, nodes=[node])
        self.add_view(Panel())  # los paneles viejos siguen funcionando
        await self.tree.sync()  # borra los comandos que ya no existen

    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        print(f"Lavalink conectado: {payload.node.identifier}")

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
    if not interaction.guild:
        return
    user_channel = getattr(interaction.user, "voice", None)
    user_channel = getattr(user_channel, "channel", None)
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

    name = getattr(player, "station", None) or random.choice(list(RADIOS))
    if not await play_station(player, name):
        await interaction.followup.send(f"La radio de {name} no cargó.")
        return
    await interaction.followup.send(view=Panel(name, user_channel))


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
