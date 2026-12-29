import os
import random
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import wavelink

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
LAVALINK_URI = os.getenv("LAVALINK_URI", "http://fi16.bot-hosting.cloud:25357")
LAVALINK_PASSWORD = os.getenv("LAVALINK_PASSWORD", "")

RADIO_TRACKS = [
    "lofi hip hop radio beats to relax study",
    "synthwave chill radio mix",
    "acoustic chill instrumental mix",
    "deep house lounge radio mix",
]


class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.radio_enabled = False

    async def setup_hook(self):
        nodes = [
            wavelink.Node(
                identifier="BOTHOSTING_FI16",
                uri=LAVALINK_URI,
                password=LAVALINK_PASSWORD,
            )
        ]
        await wavelink.Pool.connect(client=self, nodes=nodes)
        await self.tree.sync()

    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        print(f"Lavalink conectado: {payload.node.identifier}")

    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        player = payload.player
        if not player or not bot.radio_enabled:
            return

        if player.queue:
            next_track = player.queue.get()
            await player.play(next_track)
            return

        query = random.choice(RADIO_TRACKS)
        tracks = await wavelink.Playable.search(query)
        if tracks:
            await player.play(tracks[0])


bot = MusicBot()


@bot.tree.command(name="radio", description="Inicia la radio continua en tu canal de voz")
async def radio(interaction: discord.Interaction):
    await interaction.response.defer()

    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send("Entra primero a un canal de voz.")
        return

    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        player = await interaction.user.voice.channel.connect(cls=wavelink.Player)
    elif player.channel != interaction.user.voice.channel:
        await player.move_to(interaction.user.voice.channel)

    bot.radio_enabled = True
    query = random.choice(RADIO_TRACKS)
    tracks = await wavelink.Playable.search(query)
    if not tracks:
        await interaction.followup.send("No se pudo cargar la señal de radio.")
        return

    await player.play(tracks[0])
    await interaction.followup.send(f"Radio encendida: **{tracks[0].title}**")


@bot.tree.command(name="play", description="Añade una canción o búsqueda a la cola de la radio")
@app_commands.describe(query="Nombre de la canción o enlace")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()

    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send("Entra primero a un canal de voz.")
        return

    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        player = await interaction.user.voice.channel.connect(cls=wavelink.Player)
    elif player.channel != interaction.user.voice.channel:
        await player.move_to(interaction.user.voice.channel)

    tracks = await wavelink.Playable.search(query)
    if not tracks:
        await interaction.followup.send("No encontré resultados para esa búsqueda.")
        return

    track = tracks[0]
    if player.playing:
        await player.queue.put_wait(track)
        await interaction.followup.send(f"Añadido a la cola: **{track.title}**")
    else:
        bot.radio_enabled = True
        await player.play(track)
        await interaction.followup.send(f"Reproduciendo: **{track.title}**")


@bot.tree.command(name="skip", description="Salta a la siguiente pista de la radio")
async def skip(interaction: discord.Interaction):
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player or not player.playing:
        await interaction.response.send_message("No hay nada reproduciéndose.", ephemeral=True)
        return

    await player.skip(force=True)
    await interaction.response.send_message("Pasando a la siguiente pista.")


@bot.tree.command(name="stop", description="Apaga la radio y desconecta el bot")
async def stop(interaction: discord.Interaction):
    bot.radio_enabled = False
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        await interaction.response.send_message("No estoy conectado a un canal de voz.", ephemeral=True)
        return

    player.queue.clear()
    await player.disconnect()
    await interaction.response.send_message("Radio apagada y desconectado.")


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
