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

# Links directos de radio
BASE = "http://streaming.exclusive.radio/er"
RADIOS = {
    "Karol G": f"{BASE}/karolg/icecast.audio",
    "Bad Bunny": f"{BASE}/badbunny/icecast.audio",
}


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
        await interaction.response.defer(ephemeral=True)
        if self.bot_ref.modo_radio and not player.queue:
            names = list(RADIOS)
            i = names.index(self.bot_ref.station)
            self.bot_ref.station = names[(i + 1) % len(names)]
            ok = await self.bot_ref.play_station(player)
            text = f"Radio {self.bot_ref.station}" if ok else "Esa radio no cargó"
        else:
            await player.skip(force=True)
            text = "Cambiando pista..."
        await interaction.followup.send(
            view=OrakRadioPanelView(self.bot_ref, text, "Activa"),
            ephemeral=True,
        )

    async def on_toggle(self, interaction: discord.Interaction):
        self.bot_ref.radio_enabled = not self.bot_ref.radio_enabled
        estado = "Activa (24/7)" if self.bot_ref.radio_enabled else "Pausada"
        await interaction.response.send_message(
            view=OrakRadioPanelView(self.bot_ref, "Modo radio actualizado", estado),
            ephemeral=True,
        )

        # Si se activa y no suena nada, arranca una pista
        player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
        if not player:
            return
        if self.bot_ref.radio_enabled and not player.playing:
            await self.bot_ref.play_station(player)
        elif not self.bot_ref.radio_enabled and self.bot_ref.modo_radio:
            await player.skip(force=True)

    async def on_stop(self, interaction: discord.Interaction):
        self.bot_ref.radio_enabled = False
        await interaction.response.send_message(
            view=OrakRadioPanelView(self.bot_ref, "Desconectado", "Apagada"),
            ephemeral=True,
        )
        player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
        if player:
            player.queue.clear()
            await player.disconnect()


class OrakRadioBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.radio_enabled = False
        self.station = "Bad Bunny"
        self.modo_radio = True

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

    async def play_station(self, player: wavelink.Player) -> bool:
        url = RADIOS[self.station]
        try:
            if url.startswith("sc:"):
                tracks = await wavelink.Playable.search(
                    url[3:], source=wavelink.TrackSource.SoundCloud
                )
                # quita los adelantos de 30 segundos y elige una al azar
                tracks = [t for t in tracks if t.length > 60_000]
                random.shuffle(tracks)
            else:
                tracks = await wavelink.Playable.search(url)
        except wavelink.LavalinkLoadException as e:
            print("ERROR DE RADIO:", self.station, e)
            return False
        if not tracks:
            return False
        self.modo_radio = True
        await player.play(tracks[0])
        return True

    async def on_wavelink_node_ready(self, payload: wavelink.NodeReadyEventPayload):
        print(f"Lavalink conectado: {payload.node.identifier}")

    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload):
        player = payload.player
        # "replaced": ya hay otra pista sonando
        # "loadFailed" de una radio: evita un bucle infinito de errores
        if not player or payload.reason == "replaced" or (
            payload.reason == "loadFailed" and self.modo_radio
        ):
            return

        if player.queue:
            await player.play(player.queue.get())
        elif self.radio_enabled:
            await self.play_station(player)

    async def on_wavelink_track_exception(
        self, payload: wavelink.TrackExceptionEventPayload
    ):
        print("ERROR DE PISTA:", payload.exception)

    async def on_wavelink_websocket_closed(
        self, payload: wavelink.WebsocketClosedEventPayload
    ):
        print("VOZ CERRADA:", payload.code, payload.reason)


bot = OrakRadioBot()


async def get_player(interaction: discord.Interaction) -> wavelink.Player | None:
    """Conecta o mueve el bot al canal del usuario."""
    if not interaction.user.voice or not interaction.user.voice.channel:
        return None

    channel = interaction.user.voice.channel
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        player = await channel.connect(cls=wavelink.Player, self_deaf=True)
    elif player.channel != channel:
        await player.move_to(channel)
    return player


@bot.tree.command(name="radio", description="Pon una radio en vivo")
@app_commands.describe(estacion="Elige una radio")
@app_commands.choices(
    estacion=[app_commands.Choice(name=n, value=n) for n in RADIOS]
)
@app_commands.guild_only()
async def radio(interaction: discord.Interaction, estacion: app_commands.Choice[str]):
    await interaction.response.defer()

    async def reply(title: str, status: str):
        await interaction.followup.send(view=OrakRadioPanelView(bot, title, status))

    player = await get_player(interaction)
    if not player:
        return await reply("Entra a un canal de voz primero", "En espera")

    bot.station = estacion.value
    bot.radio_enabled = True
    player.queue.clear()
    if not await bot.play_station(player):
        return await reply(f"{bot.station} no cargó", "Error")
    await reply(f"Radio {bot.station}", "Transmitiendo")


@bot.tree.command(name="play", description="Pide una canción")
@app_commands.describe(cancion="Nombre y artista, o un enlace")
@app_commands.guild_only()
async def play(interaction: discord.Interaction, cancion: str):
    await interaction.response.defer()

    async def reply(title: str, status: str):
        await interaction.followup.send(view=OrakRadioPanelView(bot, title, status))

    player = await get_player(interaction)
    if not player:
        return await reply("Entra a un canal de voz primero", "En espera")

    try:
        if cancion.startswith(("http://", "https://")):
            tracks = await wavelink.Playable.search(cancion)
        else:
            tracks = await wavelink.Playable.search(
                cancion, source=wavelink.TrackSource.SoundCloud
            )
            # quita los adelantos de 30 segundos
            tracks = [t for t in tracks if t.length > 60_000]
    except wavelink.LavalinkLoadException as e:
        print("ERROR DE BÚSQUEDA:", e)
        tracks = []
    if not tracks:
        return await reply(f"Sin resultados para: {cancion}", "Error")

    track = tracks[0]
    # Si suena una radio se reemplaza; si suena un pedido, va a la cola
    if player.playing and not bot.modo_radio:
        await player.queue.put_wait(track)
        return await reply(f"En cola: {track.title}", "Transmitiendo")

    bot.modo_radio = False
    await player.play(track)
    await reply(track.title, "Transmitiendo")


@bot.tree.command(name="stop", description="Detiene la música y sale del canal")
@app_commands.guild_only()
async def stop(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        return await interaction.followup.send("No estoy en un canal de voz.")
    bot.radio_enabled = False
    player.queue.clear()
    await player.disconnect()
    await interaction.followup.send("Desconectado.")


@bot.tree.command(name="volume", description="Cambia el volumen (0 a 200)")
@app_commands.guild_only()
async def volume(
    interaction: discord.Interaction, nivel: app_commands.Range[int, 0, 200]
):
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player:
        return await interaction.response.send_message(
            "No estoy en un canal de voz.", ephemeral=True
        )
    await interaction.response.defer()
    await player.set_volume(nivel)
    await interaction.followup.send(f"Volumen: {nivel}%")


@bot.tree.command(name="nowplaying", description="Muestra lo que está sonando")
@app_commands.guild_only()
async def nowplaying(interaction: discord.Interaction):
    player: wavelink.Player | None = interaction.guild.voice_client  # type: ignore
    if not player or not player.current:
        return await interaction.response.send_message(
            "No está sonando nada.", ephemeral=True
        )
    track = player.current
    if not bot.modo_radio:
        titulo = track.title
    elif track.is_stream:
        titulo = f"Radio {bot.station}"
    else:
        titulo = f"Radio {bot.station}: {track.title}"
    await interaction.response.send_message(
        view=OrakRadioPanelView(bot, titulo, "Transmitiendo")
    )


@bot.tree.command(name="help", description="Lista de comandos")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "`/radio` pone una radio en vivo\n"
        "`/play` pide una canción\n"
        "`/stop` detiene y sale\n"
        "`/volume` cambia el volumen\n"
        "`/nowplaying` muestra lo que suena",
        ephemeral=True,
    )


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Falta DISCORD_TOKEN en el archivo .env")
    if not LAVALINK_PASSWORD:
        raise RuntimeError("Falta LAVALINK_PASSWORD en el archivo .env")
    bot.run(DISCORD_TOKEN)
