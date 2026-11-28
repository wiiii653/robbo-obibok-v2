"""Collection switching and search cog."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from .cog_shared import require_control
from .collection_loader import flip_collection, get_collection, load_raw_paths
from .discord_compat import commands, discord
from .embeds import status_embed

if TYPE_CHECKING:
    from .bot import ObibokBot


class CollectionCog(commands.Cog):
    def __init__(self, bot: ObibokBot) -> None:
        self.bot: ObibokBot = bot

    @commands.command(aliases=["switch", "toggle", "fl"])
    async def flip(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild.id)
        new_id = flip_collection(state.collection_mode)
        await self._switch(ctx, new_id)

    @commands.command(aliases=["mode", "collection"])
    async def status(self, ctx: commands.Context) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild.id)
        col = get_collection(state.collection_mode)
        track_count = len(state.tracks) if state.tracks else 0
        embed = status_embed(
            collection_name=col.name if col else state.collection_mode,
            collection_icon=col.icon if col else "?",
            track_count=track_count,
            is_playing=state.is_playing,
            current_track=state.current_track.rsplit("/", 1)[-1] if state.current_track else "",
        )
        await ctx.send(embed=discord.Embed.from_dict(embed))

    @commands.command()
    async def search(self, ctx: commands.Context, *, query: str) -> None:
        if not ctx.guild:
            return
        state = self.bot.get_state(ctx.guild.id)
        if not state.tracks:
            paths = await asyncio.to_thread(
                load_raw_paths, state.collection_mode, self.bot.root_dir
            )
            if paths:
                state.tracks = paths
        results = await asyncio.to_thread(self.bot.engine.search, query, state)
        if not results:
            return await ctx.send(f"No results for `{query}`.")
        state.search_results = results
        state.search_collection_id = state.collection_mode
        lines = await asyncio.gather(
            *(
                asyncio.to_thread(
                    self.bot.engine.describe_search_result, r, state.collection_mode, i + 1
                )
                for i, r in enumerate(results[:10])
            )
        )
        await ctx.send("\n".join(lines))

    @commands.command(aliases=["c64", "sid"])
    async def hvsc(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "hvsc")

    @commands.command()
    async def asma(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "asma")

    @commands.command(aliases=["modarchive", "modules"])
    async def mod(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "modarchive")

    @commands.command(aliases=["spectrum", "zx"])
    async def ay(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "ay")

    @commands.command(aliases=["atarist"])
    async def ym(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "ym")

    @commands.command(aliases=["tm"])
    async def tiny(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "tiny")

    @commands.command(aliases=["scena", "demoscene", "pouet-demozoo"])
    async def pouet(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "pouet")

    @commands.command(aliases=["keygen", "k"])
    async def kgen(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "kgen")

    @commands.command(aliases=["compo"])
    async def party(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "party")

    @commands.command(aliases=["prywatne", "private"])
    async def priv(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "priv")

    @commands.command(aliases=["historia", "compo-history"])
    async def legacy(self, ctx: commands.Context) -> None:
        await self._switch(ctx, "legacy")

    async def _switch(self, ctx: commands.Context, collection_id: str) -> None:
        if not ctx.guild:
            return
        if not await require_control(self.bot, ctx):
            return
        state = self.bot.get_state(ctx.guild.id)
        active = state.is_playing or bool(ctx.voice_client)
        if active and (not ctx.author.voice or not ctx.author.voice.channel):
            await ctx.send("Join a voice channel before switching active playback.")
            return
        if active and not self.bot.try_acquire_lease(ctx.guild):
            owner = self.bot.playback_lease.owner_guild_name or "another server"
            await ctx.send(f"Music is already playing in **{owner}**.")
            return

        if active:
            await self.bot.engine.stop(state)
            self.bot.stop_stream(ctx.guild.id)
            await self.bot.cancel_monitor(ctx.guild.id)
            if ctx.voice_client:
                await ctx.voice_client.disconnect()

        state.collection_mode = collection_id
        state.tracks = []
        state.queue = []
        state.queue_collection_ids = []
        state.position = 0
        state.current_track = ""
        state.current_collection_id = ""
        state.is_looping = self.bot.default_loop
        state.search_results = []
        state.search_collection_id = ""
        col = get_collection(collection_id)
        await ctx.send(
            f"{col.flip_tag} **Switched to {col.name}**" if col else f"Switched to {collection_id}"
        )
        if not active:
            # Auto-start if user is in a voice channel
            if (
                ctx.author.voice
                and ctx.author.voice.channel
                and self.bot.try_acquire_lease(ctx.guild)
            ):
                try:
                    await ctx.author.voice.channel.connect()
                    state.voice_channel_id = ctx.author.voice.channel.id
                    track = await self.bot.engine.start_radio(
                        state, collection_id=collection_id, user_id=ctx.author.id
                    )
                    if track:
                        cog = self.bot.get_cog("PlaybackCog")
                        if cog:
                            await cog._play_and_monitor(ctx, state)
                    else:
                        self.bot.release_lease(ctx.guild.id)
                except Exception:
                    self.bot.release_lease(ctx.guild.id)
            return
        try:
            await ctx.author.voice.channel.connect()
            state.voice_channel_id = ctx.author.voice.channel.id
            track = await self.bot.engine.start_radio(
                state, collection_id=collection_id, user_id=ctx.author.id
            )
            if not track:
                if ctx.voice_client:
                    await ctx.voice_client.disconnect()
                self.bot.release_lease(ctx.guild.id)
                await ctx.send("No tracks in this collection.")
                return
            cog = self.bot.get_cog("PlaybackCog")
            if cog:
                await cog._play_and_monitor(ctx, state)
        except Exception as exc:
            cog = self.bot.get_cog("PlaybackCog")
            if cog:
                await cog._finish_playback(ctx, state, f"Failed to switch collection: {exc}")
            else:
                self.bot.release_lease(ctx.guild.id)
                await ctx.send(f"Failed to switch collection: {exc}")
