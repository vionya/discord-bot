# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2020-present vionya
from __future__ import annotations

import asyncio
import re
from bisect import insort
from collections import defaultdict
from functools import cached_property
from operator import attrgetter
from typing import TYPE_CHECKING, Optional
import logging
from weakref import ReferenceType, ref

import discord
from discord import app_commands, ui

# pyright: enableExperimentalFeatures=true
from typing_extensions import Sentinel

import fuchsia
from fuchsia.classes.containers import TimedSet
from fuchsia.classes.exceptions import (
    UserGenericError,
    UserLimitError,
    UserValueError,
)
from fuchsia.classes.partials import PartialUser
from fuchsia.classes.timer import periodic
from fuchsia.modules import ButtonsMenu
from fuchsia.tools import (
    generate_autocomplete_list,
    is_clear_all,
    is_valid_index,
    send_confirmation,
    shorten,
    user_to_default_avatar,
    chunk_list,
    ab_test,
)
from fuchsia.tools.checks import is_registered_profile_predicate

from .auxiliary.highlight import HighlightsV2Item

if TYPE_CHECKING:
    from fuchsia.classes.containers import FuchsiaUser

log = logging.getLogger(__name__)

MAX_TRIGGERS = 256
CUSTOM_EMOJI = re.compile(r"<a?:[a-zA-Z0-9_]{2,}:\d+>")
SPOILER_PATTERN = re.compile(r"\|\|.*?\|\|")
NO_MEMBERSHIP = Sentinel("NO_MEMBERSHIP")


def format_hl_context(
    message: discord.Message,
    is_trigger=False,
    is_author_blocked=False,
    *,
    use_highlights_v2,
):
    if use_highlights_v2:
        fmt = "{0} **{1.author.display_name} **{1.content}"
    else:
        fmt = (
            "**{0} [{1.author.display_name}]({1.jump_url})** {1.content}"
            if is_trigger
            else "{0} **{1.author.display_name}** {1.content}"
        )
    if is_author_blocked:
        message.content = "[Blocked]"
    else:
        # strip markdown and replace custom emoji
        santitised_content = SPOILER_PATTERN.sub("[Spoiler]", message.content)
        message.content = CUSTOM_EMOJI.sub(
            "❔",
            (
                santitised_content
                if use_highlights_v2
                else discord.utils.escape_markdown(santitised_content)
            ),
        )
        if message.attachments:
            message.content += " [Attachment x{}]".format(len(message.attachments))
        if message.embeds:
            message.content += " [Embed x{}]".format(len(message.embeds))
        if message.stickers:
            message.content += " [Sticker x{}]".format(len(message.stickers))

    return fmt.format(user_to_default_avatar(message.author), message)


class Highlight:
    # Max number of characters in a trigger
    MAX_LEN = 100

    __slots__ = ("content", "user_id", "pattern", "profile_ref")

    content: str
    user_id: int
    pattern: re.Pattern[str]
    profile_ref: ReferenceType[FuchsiaUser]

    def __init__(
        self,
        profile_ref: ReferenceType[FuchsiaUser],
        *,
        content: str,
        user_id: int,
    ):
        self.content = content
        self.user_id = user_id
        self.pattern = re.compile(rf"\b{re.escape(self.content)}\b", re.I)
        self.profile_ref = profile_ref

    def __repr__(self):
        return (
            "<{0.__class__.__name__} user_id={0.user_id!r} " "content={0.content!r}>"
        ).format(self)

    async def predicate(
        self,
        message: discord.Message,
        prefetched_member: discord.Member | NO_MEMBERSHIP | None = None,
    ) -> bool:
        if prefetched_member == NO_MEMBERSHIP:
            log.debug(f"exiting predicate due to NO_MEMBERSHIP ({self!r})")
            return False
        if (profile := self.profile_ref()) is None:
            log.warning(f"exiting predicate due to deref failure ({self!r})")
            return False
        # The bot and the highlight user cannot trigger a highlight
        if any([message.author.id == self.user_id, message.author.bot]):
            return False

        # Don't highlight users who have disabled highlight receipt
        if profile.receive_highlights is False:
            return False

        # If any of the following IDs:
        # - message
        # - guild
        # - channel
        # - author
        # are in the user's ignored list, fail the check
        blacklist = profile.hl_blocks
        if any(
            attrgetter(attr)(message) in blacklist
            for attr in ("id", "guild.id", "channel.id", "author.id")
        ):
            return False

        # Don't highlight users with messages they are mentioned in
        if self.user_id in [m.id for m in message.mentions]:
            return False

        # This lets us update the channel members and make sure the user exists
        if prefetched_member is None:
            try:
                log.debug(
                    f"prefetch unavailable, falling back to member fetch ({self!r})"
                )
                member = await message.guild.fetch_member(self.user_id, cache=True)  # type: ignore
            except discord.NotFound:
                return False
        else:
            member = prefetched_member

        members: list[discord.Member] = []
        channel = message.channel

        match channel:
            # Threads with a forum channel parent
            # Currently untested since they're inaccessible for testing
            case discord.Thread(parent=discord.ForumChannel()):
                if channel.parent.permissions_for(member).read_messages:  # type: ignore
                    members = [member]

            # Threads with a text channel parent
            case discord.Thread(parent=discord.TextChannel()):
                # In private channel, see if we can fetch the member from the thread
                # If yes, deliver highlight
                if channel.is_private():
                    try:
                        await channel.fetch_member(self.user_id)
                        members = [member]
                    except discord.NotFound:
                        # If the member isn't found, the members list remains empty
                        # The check fails
                        pass

                # Otherwise it's a public thread so we can just pull from the
                # parent channel's members
                else:
                    members = channel.parent.members  # type: ignore

            # Same logic as above applies to text channels
            case discord.TextChannel():
                members = channel.members

            # Since voice channel members aren't the same as text channel,
            # we have to run a permissions check to see if the member
            # can connect to the voice channel
            case discord.VoiceChannel():
                if channel.permissions_for(member).connect:
                    members = [member]

            # In any other case, do nothing
            # This leaves the members list empty, so the check fails
            case _:
                pass

        if member not in members:  # Check channel membership
            return False

        return True

    async def to_send_kwargs(
        self, message: discord.Message, later_triggers: set[discord.Message]
    ):
        if (profile := self.profile_ref()) is None:
            raise RuntimeError("profile reference was deleted unexpectedly")
        triggers: dict[int, discord.Message] = {
            m.id: m for m in {message, *later_triggers}
        }  # freeze original messages here to make sure deleted triggers aren't lost
        # Discord introduced a regression with how cv2 notifications are
        # rendered (i.e. they arent) :DDDDDDDDD
        if ab_test("highlights_v2", self.user_id, 0.95, owner_override=True):
            live_messages = {
                m.id: m
                async for m in message.channel.history(limit=7, around=message)
            }
            # merge triggers into live messages to include deletions
            live_messages |= triggers
            messages = [*sorted(live_messages.values(), key=lambda m: m.id)]
            Highlight._balance_msg_lens(messages, 3000, message.id)
            container = ui.Container(
                ui.TextDisplay(
                    "### In {0.guild.name}/#{0.channel.name}".format(message)
                ),
                ui.Separator(visible=False),
                accent_colour=None,
            )
            for i, msg in enumerate(messages):
                is_blocked = msg.author.id in profile.hl_blocks
                formatted = format_hl_context(
                    msg,
                    msg.id in triggers,
                    is_blocked,
                    use_highlights_v2=True,
                )
                if msg.id in triggers and (
                    i == 0 or i > 0 and messages[i - 1].id not in triggers
                ):
                    container.add_item(ui.Separator())
                container.add_item(ui.TextDisplay(formatted))
                if msg.id in triggers and (
                    i == len(messages) - 1
                    or i < len(messages) - 1
                    and messages[i + 1].id not in triggers
                ):
                    container.add_item(ui.Separator())
            container.add_item(ui.Separator(visible=False))
            container.add_item(
                ui.ActionRow(
                    ui.Button(label="Jump to Message", url=message.jump_url),
                    HighlightsV2Item(),  # type: ignore
                )
            )
            view = ui.LayoutView(timeout=0).add_item(container)

            log.debug(f"created HLv2 highlight ({self!r})")
            return {
                "view": view,
                "silent": profile.silence_hl,
            }
        else:
            content = ""
            async for m in message.channel.history(limit=7, around=message):
                if len(content + m.content) > 1500:  # Don't exceed embed limits
                    m.content = "[Omitted due to length]"
                is_blocked = m.author.id in profile.hl_blocks
                formatted = format_hl_context(
                    triggers.get(m.id, m),
                    m.id in triggers,
                    is_blocked,
                    use_highlights_v2=False,
                )
                content = f"{formatted}\n{content}"

            embed = fuchsia.Embed(
                title="In {0.guild.name}/#{0.channel.name}".format(message),
                description=content,
            )

            view = discord.ui.View(timeout=0)
            view.add_item(
                discord.ui.Button(url=message.jump_url, label="Jump to message")
            )

            log.debug(f"created HLv1 highlight ({self!r})")
            return {
                "content": "{0}: {1}".format(
                    message.author,
                    shorten(SPOILER_PATTERN.sub("[Spoiler]", message.content), 75),
                ),
                "embed": embed,
                "view": view,
                "silent": profile.silence_hl,
            }

    def matches(self, other: str):
        return self.pattern.search(other)

    @staticmethod
    def _balance_msg_lens(
        messages: list[discord.Message],
        max_len: int,
        primary_msg_id: int | None = None,
    ) -> None:
        """
        Balances the message lengths of a list of messages, ensuring that the
        sum total length of all message contents does not exceed ``max_len``.
        Prioritises ensuring that the message with id ``primary_msg_id``
        has content if it is provided.
        """
        total_length = 0
        for msg in messages if primary_msg_id else []:
            # first pass ensure the primary message will be preserved
            if msg.id == primary_msg_id:
                msg.content = shorten(msg.content, max_len)
        for msg in messages:
            if (
                len(msg.content) + total_length
            ) > max_len and msg.id != primary_msg_id:
                msg.content = "[Omitted due to length]"
            total_length += len(msg.content)


QueuedHighlightsType = defaultdict[
    int, dict[int, tuple[Highlight, discord.Message, set[discord.Message]]]
]


class Highlights(
    fuchsia.Addon,
    app_group=True,
    group_name="highlight",
    group_description="Commands for managing highlights",
):
    """
    Commands for managing highlights

    Highlights will notify you when the word/phrase you add is said in chat.
    ### Notes
    - Highlights will **never** be triggered from private threads that you are not a member of
    - Highlights will **never** be triggered by bots
    - You must be a member of a channel/thread to be highlighted in it
    - Rarely, a highlight may be triggered/not triggered when losing/gaining access to a server or channel. This is due to internal caching reasons, and will resolve itself within 30 seconds
    """

    def __init__(self, bot: fuchsia.Fuchsia):
        self.bot = bot
        self.highlights: defaultdict[int, list[Highlight]] = defaultdict(list)
        self.grace_periods: dict[int, TimedSet[int]] = {}
        self.queued_highlights: QueuedHighlightsType = defaultdict(dict)
        self.membership_cache: dict[int, dict[int, discord.Member | NO_MEMBERSHIP]] = (
            defaultdict(dict)
        )
        asyncio.create_task(self.__ainit__())

    async def __ainit__(self):
        await self.bot.wait_until_ready()

        # fetch reminders ordered by content
        for record in await self.bot.db.fetch(
            "SELECT * FROM highlights ORDER BY content ASC"
        ):
            profile = self.bot.profiles.get(record["user_id"])
            if not profile:
                continue
            self.highlights[record["user_id"]].append(Highlight(ref(profile), **record))

        for profile in self.bot.profiles.values():
            self.grace_periods[profile.user_id] = TimedSet(
                timeout=profile.hl_timeout * 60
            )

        self.send_queued_highlights.start()
        self.clear_membership_cache.start()

    async def cog_unload(self):
        self.send_queued_highlights.shutdown()

    @cached_property  # Cache to avoid being re-computed after every message
    def flat_highlights(self):
        return [hl for hl_list in self.highlights.values() for hl in hl_list]

    def recompute_flattened(self):
        if hasattr(self, "flat_highlights"):
            del self.flat_highlights
        self.flat_highlights

    @fuchsia.Addon.listener("on_message")
    async def listen_for_highlights(self, message: discord.Message):
        if not self.bot.is_ready():
            return  # Return if bot is not ready, so flat_highlights is computed correctly

        # DMs may never trigger highlights
        if message.guild is None:
            return

        # If the server has disallowed highlights, then quit processing
        if message.guild.id in self.bot.configs:
            guild_config = self.bot.configs[message.guild.id]
            if guild_config.allow_highlights is False:
                return

        # If the message was sent by someone with highlights, add the
        # current channel ID to the set of grace periods
        if message.author.id in {hl.user_id for hl in self.flat_highlights}:
            self.grace_periods[message.author.id].add(message.channel.id)

        # If the message author blocked highlight triggering, then quit processing
        if message.author.id in self.bot.profiles:
            author_profile = self.bot.profiles[message.author.id]
            if author_profile.block_highlight_triggering:
                return

        # get all highlights matching the message content, ignoring any
        # whose owners are in a grace period for the channel
        matched_hls = list(
            filter(
                lambda hl: hl.matches(message.content)
                and (message.channel.id not in self.grace_periods.get(hl.user_id, {})),
                self.flat_highlights,
            )
        )

        # query all distinct matched highlight owners who are not already cached
        # to avoid redundant API calls
        distinct_hl_ids = list(
            {
                hl.user_id
                for hl in matched_hls
                if hl.user_id not in self.membership_cache[message.guild.id]
            }
        )
        for id_chunk in chunk_list(
            distinct_hl_ids,
            100,
        ):
            # try to query members directly from the gateway (in chunks of < 100)
            # fallback to fetching each member individually if this fails (ew)
            try:
                queried_members = await message.guild.query_members(
                    user_ids=id_chunk, limit=min(100, len(id_chunk))
                )
                missing_members = set(id_chunk) - set(m.id for m in queried_members)
                self.membership_cache[message.guild.id].update(
                    dict.fromkeys(missing_members, NO_MEMBERSHIP)
                )
            except asyncio.TimeoutError:
                log.warning(
                    "timed out on highlight member query, falling back to HTTP API"
                )
                queried_members = []
                for m_id in id_chunk:
                    try:
                        queried_members.append(await message.guild.fetch_member(m_id))
                    except discord.NotFound:
                        self.membership_cache[message.guild.id][m_id] = NO_MEMBERSHIP
            mem_dict = {m.id: m for m in queried_members}
            # we cache membership for 30 seconds at a time to account for bursty
            # highlight activity. this *can* cause a scenario where a member may
            # have their channel/guild membership status change but still receives
            # a highlight. this isn't ideal but is uncommon enough that it shouldn't
            # be a significant issue in practice. (we disclaim in the highlight
            # description that this can happen, just to be safe)
            # TODO: if this *does* become an issue, may need to enable gateway intents
            # to receive membership change events
            self.membership_cache[message.guild.id].update(mem_dict)

        for hl in matched_hls:
            # highlight predicates accept a nullable discord.Member, so if we
            # are able to provide one from the cache, it can be reused and avoid
            # per-instance API queries (which leads to significant 429s)
            mem = self.membership_cache[message.guild.id].get(hl.user_id, None)
            if not await hl.predicate(message, mem):
                continue
            channel_queue = self.queued_highlights[message.channel.id]
            # If the user has no highlights queued for the message's channel,
            # set their value in the channel to a tuple of the relevant data
            if hl.user_id not in self.queued_highlights[message.channel.id]:
                channel_queue[hl.user_id] = (hl, message, set())
            # If they *are* in the queue, add the message as a "context"
            # message in the tuple's extras set
            else:
                channel_queue[hl.user_id][2].add(message)

    @periodic(5)
    async def send_queued_highlights(self):
        queue = self.queued_highlights.copy()
        self.queued_highlights.clear()
        for hl, message, later_triggers in [
            pair for nested in queue.values() for pair in nested.values()
        ]:
            try:
                await self.bot.get_user(hl.user_id, as_partial=True).send(
                    **await hl.to_send_kwargs(message, later_triggers)
                )
                log.debug(f"successfully delivered highlight ({hl!r})")
            except discord.Forbidden:
                # If a highlight delivery results in a Forbidden response,
                # then disable highlight receipt for that profile to avoid
                # wasting future API calls
                self.bot.profiles[hl.user_id].receive_highlights = False
            except RuntimeError:
                log.warning(f"failed to deref profile in kwarg creation ({hl!r})")
                continue

    @periodic(30)
    async def clear_membership_cache(self):
        self.membership_cache.clear()

    @fuchsia.Addon.recv("user_settings_update")
    async def handle_update_profile(self, user_id: int, profile: FuchsiaUser):
        if self.grace_periods.get(user_id):
            current_timeout = self.grace_periods[user_id].timeout
            if (profile.hl_timeout * 60) == current_timeout:
                return
            self.grace_periods.pop(user_id).clear()

        self.grace_periods[profile.user_id] = TimedSet(timeout=profile.hl_timeout * 60)

    # Need to dynamically account for deleted profiles
    @fuchsia.Addon.recv("profile_delete")
    async def handle_deleted_profile(self, user_id: int):
        if (popped := self.grace_periods.pop(user_id, None)) is not None:
            popped.clear()  # Cleanup TimedSet
        self.highlights.pop(user_id, None)
        self.recompute_flattened()

    async def addon_interaction_check(self, interaction: discord.Interaction) -> bool:
        return await is_registered_profile_predicate(interaction)

    @app_commands.command(name="list")
    async def highlight_list(self, interaction: discord.Interaction):
        """List your highlights"""
        user_highlights = self.highlights.get(interaction.user.id, [])
        formatted_hls = []

        # sort highlights alphabetically
        for hl in sorted(user_highlights, key=lambda h: h.content):
            formatted_hls.append(f"- `{hl.content}`")

        menu = ButtonsMenu.from_iterable(
            formatted_hls or ["No highlights"],
            per_page=10,
            use_container=True,
            template_embed=fuchsia.Embed(
                title=f"{interaction.user}'s highlights"
            ).set_footer(text=f"{len(user_highlights)}/{MAX_TRIGGERS} slots used"),
        )
        await menu.start(interaction)

    @app_commands.command(name="add")
    @app_commands.describe(content="The word or phrase to be highlighted by")
    async def highlight_add(
        self,
        interaction: discord.Interaction,
        content: app_commands.Range[str, 1, Highlight.MAX_LEN],
    ):
        """
        Add a new highlight
        """
        if len(self.highlights.get(interaction.user.id, [])) >= MAX_TRIGGERS:
            raise UserLimitError("You've used up all of your highlight slots!")

        content = content.casefold()
        if content in [
            hl.content.casefold() for hl in self.highlights.get(interaction.user.id, [])
        ]:
            raise UserGenericError(
                "Cannot have multiple highlights with the same content."
            )

        result = await self.bot.db.fetchrow(
            """
            INSERT INTO highlights (
                user_id,
                content
            ) VALUES ( $1, $2 )
            RETURNING *
            """,
            interaction.user.id,
            content,
        )
        # use bisect insort to maintain ordering
        insort(
            self.highlights[interaction.user.id],
            Highlight(ref(self.bot.profiles[interaction.user.id]), **result),
            key=lambda h: h.content,
        )
        self.recompute_flattened()
        await send_confirmation(
            interaction, predicate=f"added `{content}` as a new highlight"
        )

    @app_commands.command(name="remove")
    @app_commands.rename(index="highlight")
    @app_commands.describe(index="A highlight to remove")
    async def highlight_remove(self, interaction: discord.Interaction, index: str):
        """Remove a highlight"""
        if is_clear_all(index):
            highlights = self.highlights.get(interaction.user.id, []).copy()
            self.highlights.pop(interaction.user.id, None)

        elif is_valid_index(index):
            try:
                highlights = [self.highlights[interaction.user.id].pop(int(index) - 1)]
            except IndexError:
                raise UserValueError("One or more of the provided indices is invalid.")

        else:
            raise UserValueError("Invalid input provided.")

        await self.bot.db.execute(
            """
            DELETE FROM
                highlights
            WHERE
                user_id = $1 AND
                content = ANY($2::TEXT[])
            """,
            interaction.user.id,
            [*map(attrgetter("content"), highlights)],
        )
        self.recompute_flattened()
        await send_confirmation(interaction, predicate="removed highlight(s)")

    @highlight_remove.autocomplete("index")
    async def highlight_remove_autocomplete(
        self, interaction: discord.Interaction, current
    ):
        if interaction.user.id not in self.bot.profiles:
            return []

        highlights = [
            highlight.content for highlight in self.highlights[interaction.user.id]
        ]
        return generate_autocomplete_list(highlights, current, insert_wildcard=True)

    def perform_blocklist_action(
        self, *, profile: FuchsiaUser, ids: list[int], action="block"
    ):
        blacklist = {
            *profile.hl_blocks,
        }
        ids_set = {
            *ids,
        }

        if action == "unblock":
            blacklist -= ids_set
        else:
            blacklist |= ids_set

        profile.hl_blocks = [*blacklist]

    @app_commands.command(name="block")
    @app_commands.describe(
        id="The ID of a user, server, or channel to block",
        user="A user to block",
        channel="A channel to block",
    )
    async def highlight_block(
        self,
        interaction: discord.Interaction,
        id: Optional[str] = None,
        user: Optional[discord.User | discord.Member] = None,
        channel: Optional[discord.TextChannel] = None,
    ):
        """Block a target from highlighting you"""
        if not (id or "").isnumeric() and not any([user, channel]):
            raise UserValueError("Please input a valid ID.")

        profile = self.bot.profiles[interaction.user.id]

        ids = [
            *map(
                lambda obj: (
                    obj.id if isinstance(obj, discord.abc.Snowflake) else int(obj)
                ),
                filter(None, [user, channel, id]),
            )
        ]

        self.perform_blocklist_action(profile=profile, ids=ids)
        await send_confirmation(interaction, predicate="updated your blocklist")

    @app_commands.command(name="blocklist")
    async def highlight_block_list(self, interaction: discord.Interaction):
        """
        Manage a blocklist for highlights.
        """
        profile = self.bot.profiles[interaction.user.id]

        def transform_mention(id):
            mention = getattr(
                self.bot.get_guild(id),
                "name",
                getattr(self.bot.get_channel(id), "mention", f"<@{id}>"),
            )  # Yes, this could lead to fake user mentions
            return "`{0}` [{1}]".format(id, mention)

        menu = ButtonsMenu.from_iterable(
            [*map(transform_mention, profile.hl_blocks)] or ["No highlight blocks"],
            per_page=10,
            use_container=True,
            template_embed=fuchsia.Embed().set_author(
                name=f"{interaction.user}'s highlight blocks",
                icon_url=interaction.user.display_avatar,
            ),
        )
        await menu.start(interaction)

    @app_commands.command(name="unblock")
    @app_commands.describe(
        id="The ID of a user, server, or channel to unblock",
        user="A user to unblock",
        channel="A channel to unblock",
    )
    async def highlight_unblock(
        self,
        interaction: discord.Interaction,
        id: Optional[str] = None,
        user: Optional[discord.User | discord.Member] = None,
        channel: Optional[discord.TextChannel] = None,
    ):
        """
        Unblock entities from triggering your highlights

        Servers, users, and channels can all be unblocked via ID

        One *or more* IDs can be provided to this command
        """
        if not (id or "").isnumeric() and not any([user, channel]):
            raise UserValueError("Please input a valid ID.")

        profile = self.bot.profiles[interaction.user.id]

        ids = [
            *map(
                lambda obj: (
                    obj.id if isinstance(obj, discord.abc.Snowflake) else int(obj)
                ),
                filter(None, [user, channel, id]),
            )
        ]

        self.perform_blocklist_action(profile=profile, ids=ids, action="unblock")
        await send_confirmation(interaction, predicate="updated your blocklist")

    @highlight_unblock.autocomplete("id")
    async def highlight_unblock_autocomplete(
        self, interaction: discord.Interaction, current: str
    ):
        profile = self.bot.profiles[interaction.user.id]

        def transform_mention(id):
            mention: Optional[
                discord.Guild | discord.TextChannel | PartialUser | discord.User | str
            ] = getattr(
                self.bot.get_guild(id),
                "name",
                getattr(
                    self.bot.get_channel(id),
                    "name",
                    getattr(self.bot.get_user(id), "name", None),
                ),
            )

            return "{0} [{1}]".format(id, mention or "Unknown")

        return [
            discord.app_commands.Choice(
                name=transform_mention(int(_id)), value=str(_id)
            )
            for _id in filter(
                lambda block: current in block, map(str, profile.hl_blocks)
            )
        ][:25]


async def setup(bot: fuchsia.Fuchsia):
    bot.add_dynamic_items(HighlightsV2Item)
    await bot.add_cog(Highlights(bot))
