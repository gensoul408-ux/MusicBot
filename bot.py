import os
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import wavelink

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
LAVALINK_URI = os.getenv("LAVALINK_URI", "http://fi16.bot-hosting.cloud:25357")
LAVALINK_PASSWORD = os.getenv("LAVALINK_PASSWORD", "")


class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)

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


bot = MusicBot()


@bot.tree.command(name="play", description="Reproduce una canción o búsqueda en tu canal de voz")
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
        await player.play(track)
        await interaction.followup.send(f"Reproduciendo: **{track.title}**")


@bot.tree.command(name="skip", description="Salta la canción actual")
async def skip(interaction: discord.Interaction):
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player or not player.playing:
        await interaction.response.send_message("No hay nada reproduciéndose.", ephemeral=True)
        return

    await player.skip(force=True)
    await interaction.response.send_message("Canción saltada.")


@bot.tree.command(name="stop", description="Detiene la reproducción y desconecta el bot")
async def stop(interaction: discord.Interaction):
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        await interaction.response.send_message("No estoy conectado a un canal de voz.", ephemeral=True)
        return

    player.queue.clear()
    await player.disconnect()
    await interaction.response.send_message("Desconectado y cola limpiada.")


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
