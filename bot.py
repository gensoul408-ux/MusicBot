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


class OrakRadioPanelView(discord.ui.LayoutView):
    def __init__(self, bot_ref: "OrakRadioBot", title: str, status_text: str):
        super().__init__(timeout=None)
        self.bot_ref = bot_ref

        container = discord.ui.Container(accent_color=discord.Colour.blurple())
        container.add_item(
            discord.ui.TextDisplay(
                f"## Orak Radio\n"
                f"**Estado:** {status_text}\n"
                f"**Señal actual:** {title}"
            )
        )
        container.add_item(discord.ui.Separator())

        btn_next = discord.ui.Button(
            label="Siguiente",
            style=discord.ButtonStyle.primary,
            custom_id="orak_radio_skip",
        )
        btn_toggle = discord.ui.Button(
            label="Radio On/Off",
            style=discord.ButtonStyle.secondary,
            custom_id="orak_radio_toggle",
        )
        btn_stop = discord.ui.Button(
            label="Desconectar",
            style=discord.ButtonStyle.danger,
            custom_id="orak_radio_stop",
        )

        btn_next.callback = self.on_skip
        btn_toggle.callback = self.on_toggle
        btn_stop.callback = self.on_stop

        container.add_item(discord.ui.ActionRow(btn_next, btn_toggle, btn_stop))
        self.add_item(container)

    async def on_skip(self, interaction: discord.Interaction):
        player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
        if not player or not player.playing:
            await interaction.response.send_message(
                view=OrakRadioPanelView(self.bot_ref, "Sin pista activa", "En espera"),
                ephemeral=True,
            )
            return
        await player.skip(force=True)
        await interaction.response.send_message(
            view=OrakRadioPanelView(self.bot_ref, "Cambiando pista...", "Activa"),
            ephemeral=True,
        )

    async def on_toggle(self, interaction: discord.Interaction):
        self.bot_ref.radio_enabled = not self.bot_ref.radio_enabled
        estado = "Activa (24/7)" if self.bot_ref.radio_enabled else "Pausada"
        await interaction.response.send_message(
            view=OrakRadioPanelView(self.bot_ref, "Modo radio actualizado", estado),
            ephemeral=True,
        )

    async def on_stop(self, interaction: discord.Interaction):
        self.bot_ref.radio_enabled = False
        player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
        if player:
            player.queue.clear()
            await player.disconnect()
        await interaction.response.send_message(
            view=OrakRadioPanelView(self.bot_ref, "Desconectado", "Apagada"),
            ephemeral=True,
        )


class OrakRadioBot(commands.Bot):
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
        if not player or not self.radio_enabled:
            return

        if player.queue:
            next_track = player.queue.get()
            await player.play(next_track)
            return

        query = random.choice(RADIO_TRACKS)
        tracks = await wavelink.Playable.search(query)
        if tracks:
            await player.play(tracks[0])


bot = OrakRadioBot()


@bot.tree.command(name="radio", description="Inicia Orak Radio en tu canal de voz")
async def radio(interaction: discord.Interaction):
    await interaction.response.defer()

    if not interaction.user.voice or not interaction.user.voice.channel:
        view = OrakRadioPanelView(bot, "Sin canal de voz", "Error")
        await interaction.followup.send(view=view)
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
        view = OrakRadioPanelView(bot, "Sin resultados en Lavalink", "Revisa el nodo")
        await interaction.followup.send(view=view)
        return

    track = tracks[0]
    await player.play(track)
    view = OrakRadioPanelView(bot, track.title, "Transmitiendo")
    await interaction.followup.send(view=view)


@bot.tree.command(name="play", description="Añade una canción o búsqueda a Orak Radio")
@app_commands.describe(query="Nombre de la canción o enlace")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()

    if not interaction.user.voice or not interaction.user.voice.channel:
        view = OrakRadioPanelView(bot, "Entra a un canal de voz primero", "En espera")
        await interaction.followup.send(view=view)
        return

    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        player = await interaction.user.voice.channel.connect(cls=wavelink.Player)
    elif player.channel != interaction.user.voice.channel:
        await player.move_to(interaction.user.voice.channel)

    tracks = await wavelink.Playable.search(query)
    if not tracks:
        view = OrakRadioPanelView(bot, f"Sin resultados para: {query}", "Error")
        await interaction.followup.send(view=view)
        return

    track = tracks[0]
    if player.playing:
        await player.queue.put_wait(track)
        view = OrakRadioPanelView(bot, f"En cola: {track.title}", "Transmitiendo")
    else:
        bot.radio_enabled = True
        await player.play(track)
        view = OrakRadioPanelView(bot, track.title, "Transmitiendo")

    await interaction.followup.send(view=view)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
