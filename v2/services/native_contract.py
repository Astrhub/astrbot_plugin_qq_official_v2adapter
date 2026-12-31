"""AstrBot service declarations for in-process QQ operations."""

from typing import Any, Protocol

from astrbot.api.star import service_contract


@service_contract("qq-native")
class QQNative(Protocol):
    """Named QQ operations scoped by platform_id, generation and optional event source."""

    async def list_instances(self) -> list[dict]:
        """List live instance references with their platform_id and generation."""
        ...

    async def get_status(self, ref: dict) -> dict:
        """Read the referenced instance’s current transport and delivery status."""
        ...

    async def capabilities(self, ref: dict) -> dict:
        """Describe adapter capabilities without claiming account permissions."""
        ...

    async def request(self, ref: dict, spec: dict) -> dict:
        """Use GET/HEAD with path and optional params/json_body; return data, status, trace_id and phase."""
        ...

    async def send(
        self, ref: dict, scene: str, target: str, message: str | dict | list, *,
        markdown: bool | None = None, operation_id: str | None = None,
    ) -> dict:
        """Send text or type/data segments using the instance's media and Markdown settings."""
        ...

    async def send_file(
        self, ref: dict, scene: str, target: str, file: str, *, name: str = 'upload',
        kind: str = 'file', allow_file_fallback: bool = True, operation_id: str | None = None,
    ) -> dict:
        """Send a media URL, local source or base64:// string through the shared media pipeline."""
        ...

    async def streaming_mode(self, ref: dict, scene: str, target: str, *, use_fallback: bool = False) -> str:
        """Return the selected stream mode for this scene without starting a stream."""
        ...

    async def avatar_url(self, ref: dict, openid: str, size: int = 100) -> str:
        """Build the avatar URL for an OpenID in this application."""
        ...

    async def user_avatar_url(self, ref: dict, openid: str, size: int = 100) -> str:
        """Build the user avatar URL for this application."""
        ...

    async def group_avatar_url(self, ref: dict, openid: str, size: int = 100) -> str:
        """Build the group avatar URL for this application."""
        ...

    async def send_status(self, ref: dict, operation_id: str) -> dict:
        """Read the retained delivery receipt for this operation ID."""
        ...

    async def extension_events(self, ref: dict, limit: int = 32) -> list[dict]:
        """Read recent extension event summaries up to the supplied limit."""
        ...

    async def extension_status(self, ref: dict, operation_id: str) -> dict:
        """Read the retained extension operation outcome and context."""
        ...

    async def typing(self, ref: dict, scene: str, target: str, *, seconds: int = 10) -> dict:
        """Start a bounded C2C typing notification using the referenced event source."""
        ...

    async def get_group_info(self, ref: dict, group_openid: str) -> dict:
        """Read the native group response without a OneBot projection."""
        ...

    async def get_group_member_info(self, ref: dict, group_openid: str, member_openid: str) -> dict:
        """Read current QQ member data and merge scoped profile evidence."""
        ...

    async def get_group_member_list(self, ref: dict, group_openid: str, cursor: str = '') -> dict:
        """Read one native member page including its official next_cursor."""
        ...

    async def get_media_images(self, ref: dict, cursor: str | None = None) -> dict:
        """List valid platform images, newest first, one page per call."""
        ...

    async def get_gateway(self, ref: dict) -> dict:
        """Fetch the official general gateway response."""
        ...

    async def get_gateway_bot(self, ref: dict) -> dict:
        """Fetch the discovered bot gateway without changing the receiver."""
        ...

    async def get_ws_url(self, ref: dict) -> dict:
        """Return the target SDK's bot gateway response."""
        ...

    async def me(self, ref: dict) -> dict:
        """Fetch the native current-bot profile."""
        ...

    async def get_user_info(self, ref: dict, user_openid: str) -> dict:
        """Fetch one official C2C user profile without inventing union identifiers."""
        ...

    async def me_guilds(
        self, ref: dict, guild_id: str | None = None, limit: int = 100, desc: bool = False,
    ) -> list:
        """Fetch one guild-membership page with the SDK's before/after convention."""
        ...

    async def get_message(self, ref: dict, channel_id: str, message_id: str) -> dict:
        """Read one channel message using the SDK 1.2.1 compatible endpoint."""
        ...

    async def search_message_history(
        self, ref: dict, group_openid: str, query: str = "", limit: int = 20,
    ) -> dict:
        """Search retained local messages in the current signed group route."""
        ...

    async def get_group_bot_state(self, ref: dict, group_openid: str) -> dict:
        """Fetch the bot's present role inside a group."""
        ...

    async def get_group_restrict_chat_setting(self, ref: dict, group_openid: str) -> dict:
        """Read one group's native mute settings."""
        ...

    async def get_group_member_blacklist(
        self, ref: dict, group_openid: str, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Return one native blacklist page, including next_cursor."""
        ...

    async def get_group_join_requests(
        self, ref: dict, group_openid: str, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Read one application page without inventing approval flags."""
        ...

    async def get_group_announces(
        self, ref: dict, group_openid: str, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Read one announcement page including its official next_cursor."""
        ...

    async def get_join_approval_strategies(
        self, ref: dict, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Read one bot-wide strategy page."""
        ...

    async def get_menu(self, ref: dict) -> dict:
        """Fetch the current native global menu."""
        ...

    async def get_panels(self, ref: dict, scope: str, cursor: str | None = None, limit: int | None = None) -> dict:
        """Read one panel page for an explicit QQ scene."""
        ...

    async def get_panel(self, ref: dict, panel_id: str) -> dict:
        """Fetch one native panel with its version and unknown fields."""
        ...

    async def get_guild(self, ref: dict, guild_id: str) -> dict:
        """Fetch one native guild."""
        ...

    async def get_channels(self, ref: dict, guild_id: str) -> list:
        """Fetch all channels returned by the guild endpoint."""
        ...

    async def get_channel(self, ref: dict, channel_id: str) -> dict:
        """Fetch one native channel."""
        ...

    async def get_guild_members(self, ref: dict, guild_id: str, after: str = '0', limit: int = 1) -> list:
        """Read one guild-member page with SDK-compatible defaults."""
        ...

    async def get_guild_member(self, ref: dict, guild_id: str, user_id: str) -> dict:
        """Fetch one guild member without a OneBot projection."""
        ...

    async def get_guild_role_members(
        self, ref: dict, guild_id: str, role_id: str, start_index: str = '0', limit: int = 1,
    ) -> dict:
        """Read one role-member page with its official next marker."""
        ...

    async def get_voice_members(self, ref: dict, channel_id: str) -> list:
        """Read voice members through the SDK 1.2.1 compatible endpoint."""
        ...

    async def get_channel_online_nums(self, ref: dict, channel_id: str) -> dict:
        """Read a channel's reported online count."""
        ...

    async def get_guild_message_setting(self, ref: dict, guild_id: str) -> dict:
        """Read guild message-frequency settings."""
        ...

    async def get_guild_roles(self, ref: dict, guild_id: str) -> dict:
        """Fetch guild role details without changing IDs."""
        ...

    async def get_channel_user_permissions(self, ref: dict, channel_id: str, user_id: str) -> dict:
        """Fetch explicit member permissions for one channel."""
        ...

    async def get_channel_role_permissions(self, ref: dict, channel_id: str, role_id: str) -> dict:
        """Fetch explicit role permissions for one channel."""
        ...

    async def get_permissions(self, ref: dict, guild_id: str) -> list:
        """Fetch guild API permissions without fabricating account grants."""
        ...

    async def get_pins(self, ref: dict, channel_id: str) -> dict:
        """Read pinned channel messages."""
        ...

    async def get_reaction_users(
        self, ref: dict, channel_id: str, message_id: str, emoji_type: int, emoji_id: str,
        cookie: str | None = None, limit: int = 20,
    ) -> dict:
        """Read one reaction-user page with an optional opaque cookie."""
        ...

    async def get_schedules(self, ref: dict, channel_id: str, since: str | None = None) -> list:
        """Retired by QQ; this compatibility method raises unsupported with status 501."""
        ...

    async def get_schedule(self, ref: dict, channel_id: str, schedule_id: str) -> dict:
        """Retired by QQ; this compatibility method raises unsupported with status 501."""
        ...

    async def get_threads(self, ref: dict, channel_id: str) -> dict:
        """Read the official thread response, retaining its is_finish flag."""
        ...

    async def get_thread_detail(self, ref: dict, channel_id: str, thread_id: str) -> dict:
        """Read one native thread, preserving its content structure."""
        ...

    async def complete_threads(self, ref: dict, channel_id: str) -> list:
        """Return threads only when the native endpoint reports a complete response."""
        ...

    async def post_group_message(
        self, ref: dict, group_openid: str, msg_type: int = 0, content: str | None = None,
        embed: dict | None = None, ark: dict | None = None, message_reference: dict | None = None,
        media: dict | None = None, msg_id: str | None = None, msg_seq: int | None = None,
        event_id: str | None = None, markdown: dict | None = None, keyboard: dict | None = None, *,
        card: dict | None = None, operation_id: str | None = None,
    ) -> dict:
        """Send an exact group body; caller-supplied sources are resolved by QQ."""
        ...

    async def post_c2c_message(
        self, ref: dict, openid: str, msg_type: int = 0, content: str | None = None,
        embed: dict | None = None, ark: dict | None = None, message_reference: dict | None = None,
        media: dict | None = None, msg_id: str | None = None, msg_seq: int | None = None,
        event_id: str | None = None, markdown: dict | None = None, keyboard: dict | None = None, *,
        is_wakeup: bool | None = None, input_notify: dict | None = None, card: dict | None = None,
        operation_id: str | None = None,
    ) -> dict:
        """Send exact C2C fields including input status and wakeup semantics."""
        ...

    async def post_c2c_stream_message(
        self, ref: dict, openid: str, content_raw: str, index: int, *, input_mode: str = 'append',
        input_state: int = 1, content_type: str = 'text', msg_id: str | None = None,
        event_id: str | None = None, msg_seq: int | None = None, stream_msg_id: str | None = None,
        is_wakeup: bool | None = None, operation_id: str | None = None,
    ) -> dict:
        """Write exactly one native fragment; partial streams are never restarted."""
        ...

    async def post_message(
        self, ref: dict, channel_id: str, content: str | None = None, embed: dict | None = None,
        ark: dict | None = None, message_reference: dict | None = None, image: str | None = None,
        file_image: str | None = None, msg_id: str | None = None, event_id: str | None = None,
        markdown: dict | None = None, keyboard: dict | None = None, *, operation_id: str | None = None,
    ) -> dict:
        """Send a channel message; use image for a URL or file_image for a local source or base64:// string."""
        ...

    async def post_keyboard_message(
        self, ref: dict, channel_id: str, keyboard: dict | None = None, markdown: dict | None = None, *,
        operation_id: str | None = None,
    ) -> dict:
        """Send an explicit channel keyboard payload."""
        ...

    async def on_interaction_result(
        self, ref: dict, interaction_id: str, code: int, *, operation_id: str | None = None,
    ) -> dict:
        """ACK one non-managed native interaction through the shared owner."""
        ...

    async def create_dms(self, ref: dict, guild_id: str, user_id: str, *, operation_id: str | None = None) -> dict:
        """Create a DM conversation for one explicit shared-guild member."""
        ...

    async def post_dms(
        self, ref: dict, guild_id: str, content: str | None = None, embed: dict | None = None,
        ark: dict | None = None, message_reference: dict | None = None, image: str | None = None,
        file_image: str | None = None, msg_id: str | None = None, event_id: str | None = None,
        markdown: dict | None = None, keyboard: dict | None = None, *, operation_id: str | None = None,
    ) -> dict:
        """Send into a known DM guild ID without inferring a user OpenID."""
        ...

    async def recall_group_message(
        self, ref: dict, group_openid: str, message_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Recall an explicitly scoped group message."""
        ...

    async def recall_c2c_message(
        self, ref: dict, openid: str, message_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Recall an explicitly scoped C2C message."""
        ...

    async def recall_message(
        self, ref: dict, channel_id: str, message_id: str, hidetip: bool = False, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Recall a channel message with the official hidetip switch."""
        ...

    async def recall_dms(
        self, ref: dict, guild_id: str, message_id: str, hidetip: bool = False, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Recall a DM message without guessing its original target."""
        ...

    async def patch_guild_message(
        self, ref: dict, channel_id: str, patch_msg_id: str, msg_id: str | None = None,
        event_id: str | None = None, markdown: dict | None = None, keyboard: dict | None = None, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Patch a channel message using the SDK 1.2.1 compatible endpoint."""
        ...

    async def post_group_file(
        self, ref: dict, group_openid: str, file_type: int, url: str | None = None,
        srv_send_msg: bool = False, *, file_name: str | None = None, upload_id: str | None = None,
        file_data: str | None = None, operation_id: str | None = None,
    ) -> dict:
        """Upload by URL, upload_id or standard base64 file_data (at most 5 MiB decoded)."""
        ...

    async def post_c2c_file(
        self, ref: dict, openid: str, file_type: int, url: str | None = None,
        srv_send_msg: bool = False, *, file_name: str | None = None, upload_id: str | None = None,
        file_data: str | None = None, operation_id: str | None = None,
    ) -> dict:
        """Upload by URL, upload_id or standard base64 file_data (at most 5 MiB decoded)."""
        ...

    async def post_group_upload_prepare(
        self, ref: dict, group_id: str, file_type: int, file_size: str, file_name: str, md5: str,
        sha1: str, md5_10m: str, *, operation_id: str | None = None,
    ) -> dict:
        """Obtain a group upload task and transient presigned parts."""
        ...

    async def post_c2c_upload_prepare(
        self, ref: dict, user_id: str, file_type: int, file_size: str, file_name: str, md5: str,
        sha1: str, md5_10m: str, *, operation_id: str | None = None,
    ) -> dict:
        """Obtain a C2C upload task and transient presigned parts."""
        ...

    async def post_group_upload_part_finish(
        self, ref: dict, group_id: str, upload_id: str, part_index: int, block_size: str, md5: str, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Acknowledge one original group part index."""
        ...

    async def post_c2c_upload_part_finish(
        self, ref: dict, user_id: str, upload_id: str, part_index: int, block_size: str, md5: str, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Acknowledge one original C2C part index."""
        ...

    async def post_media_image_prepare(
        self, ref: dict, file_name: str, file_size: int, content_type: str, md5: str, sha1: str, *,
        operation_id: str | None = None,
    ) -> dict:
        """Register one platform image upload; the presigned PUT travels outside QQ APIs."""
        ...

    async def post_media_image_complete(
        self, ref: dict, upload_id: str, md5: str, *, operation_id: str | None = None,
    ) -> dict:
        """Finish one upload and receive the qqbot-media reference; preview_url stays transient."""
        ...

    async def delete_media_image(self, ref: dict, image_id: str, *, operation_id: str | None = None) -> dict:
        """Delete one image and release its quota slot."""
        ...

    async def generate_url_link(
        self, ref: dict, callback_data: str = '', *, operation_id: str | None = None,
    ) -> dict:
        """Create a QQ share URL without persisting the returned URL."""
        ...

    async def set_group_restrict_chat_setting(
        self, ref: dict, group_openid: str, members: list[dict], *, operation_id: str | None = None,
    ) -> dict | None:
        """Apply at most twenty explicit mute changes, without requiring member GET permission."""
        ...

    async def batch_remove_group_members(
        self, ref: dict, group_openid: str, member_openids: list[str], *,
        operation_id: str | None = None,
    ) -> dict:
        """Remove at most twenty members in one QQ call; a blacklist change is a separate request."""
        ...

    async def set_group_member_blacklist(
        self, ref: dict, group_openid: str, op: str, member_openids: list[str], *,
        operation_id: str | None = None,
    ) -> dict:
        """Change an explicit group blacklist without kicking members first."""
        ...

    async def approve_group_join_request(
        self, ref: dict, group_openid: str, member_openid: str, op: str,
        join_request_id: str | None = None, reject_reason: str | None = None,
        add_to_member_blacklist: bool | None = None, *, operation_id: str | None = None,
    ) -> dict | None:
        """Submit the official approval fields without inventing an application flag."""
        ...

    async def create_join_approval_strategy(
        self, ref: dict, *, group_openids: list[str] | None = None, group_ids: list[int] | None = None,
        is_enable: str = 'on', expire_at: str | None = None, remark: str | None = None,
        operation_id: str | None = None,
    ) -> dict:
        """Create a robot-level strategy with explicitly supplied group identifiers."""
        ...

    async def update_join_approval_strategy(
        self, ref: dict, strategy_id: str, *, is_enable: str | None = None,
        expire_at: str | None = None, group_action: dict | None = None, remark: str | None = None,
        operation_id: str | None = None,
    ) -> dict | None:
        """Update a strategy with explicit, single-form group actions."""
        ...

    async def delete_join_approval_strategy(
        self, ref: dict, strategy_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Delete an explicit robot-level strategy."""
        ...

    async def execute_join_approval_strategy(
        self, ref: dict, strategy_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Trigger one strategy evaluation through the write ledger."""
        ...

    async def set_join_approval_whitelist(
        self, ref: dict, strategy_id: str, op: str, whitelist_users: list[str], *,
        operation_id: str | None = None,
    ) -> dict:
        """Change up to ten thousand caller-supplied QQ numbers without OpenID conversion."""
        ...

    async def create_channel(
        self, ref: dict, guild_id: str, name: str, type: int, sub_type: int, *,
        operation_id: str | None = None, **fields: Any,
    ) -> dict:
        """Create one channel with every documented optional field, including zero."""
        ...

    async def update_channel(
        self, ref: dict, channel_id: str, *, operation_id: str | None = None, **fields: Any,
    ) -> dict:
        """Update only the official channel fields without truthy filtering."""
        ...

    async def delete_channel(self, ref: dict, channel_id: str, *, operation_id: str | None = None) -> dict | None:
        """Delete one explicit channel via the write ledger."""
        ...

    async def get_delete_member(
        self, ref: dict, guild_id: str, user_id: str, add_blacklist: bool = False,
        delete_history_msg_days: int = 0, *, operation_id: str | None = None,
    ) -> dict | None:
        """Remove a guild member; the SDK's historical get name is a real DELETE."""
        ...

    async def delete_guild_member(
        self, ref: dict, guild_id: str, user_id: str, add_blacklist: bool = False,
        delete_history_msg_days: int = 0, *, operation_id: str | None = None,
    ) -> dict | None:
        """Alias the historic SDK removal name without a second implementation."""
        ...

    async def mute_all(
        self, ref: dict, guild_id: str, mute_end_timestamp: str | None = None,
        mute_seconds: str | None = None, *, operation_id: str | None = None,
    ) -> dict | None:
        """Mute a guild with explicit absolute or relative seconds."""
        ...

    async def cancel_mute_all(self, ref: dict, guild_id: str, *, operation_id: str | None = None) -> dict | None:
        """Cancel guild-wide mute without touching another guild."""
        ...

    async def mute_member(
        self, ref: dict, guild_id: str, user_id: str, mute_end_timestamp: str | None = None,
        mute_seconds: str | None = None, *, operation_id: str | None = None,
    ) -> dict | None:
        """Mute one guild member with a documented time value."""
        ...

    async def mute_multi_member(
        self, ref: dict, guild_id: str, user_ids: list[str], mute_end_timestamp: str | None = None,
        mute_seconds: str | None = None, *, operation_id: str | None = None,
    ) -> dict | None:
        """Mute an explicit bounded guild member list in one request."""
        ...

    async def cancel_mute_multi_member(
        self, ref: dict, guild_id: str, user_ids: list[str], *, operation_id: str | None = None,
    ) -> dict | None:
        """Unmute explicit guild members without silently splitting the batch."""
        ...

    async def create_guild_role(
        self, ref: dict, guild_id: str, *, operation_id: str | None = None, **fields: Any,
    ) -> dict:
        """Create one guild role using official role fields."""
        ...

    async def update_guild_role(
        self, ref: dict, guild_id: str, role_id: str, *, operation_id: str | None = None, **fields: Any,
    ) -> dict:
        """Modify one guild role with a complete explicit patch."""
        ...

    async def delete_guild_role(
        self, ref: dict, guild_id: str, role_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Delete one explicit guild role."""
        ...

    async def create_guild_role_member(
        self, ref: dict, guild_id: str, role_id: str, user_id: str, channel_id: str | None = None, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Bind a guild role, including an optional channel context."""
        ...

    async def delete_guild_role_member(
        self, ref: dict, guild_id: str, role_id: str, user_id: str, channel_id: str | None = None, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Unbind a guild role without inferring a channel."""
        ...

    async def update_channel_user_permissions(
        self, ref: dict, channel_id: str, user_id: str, add: str | int | None = None,
        remove: str | int | None = None, *, operation_id: str | None = None,
    ) -> dict | None:
        """Update an explicit user's channel permission bitmap."""
        ...

    async def update_channel_role_permissions(
        self, ref: dict, channel_id: str, role_id: str, add: str | int | None = None,
        remove: str | int | None = None, *, operation_id: str | None = None,
    ) -> dict | None:
        """Update an explicit role's channel permission bitmap."""
        ...

    async def post_permission_demand(
        self, ref: dict, guild_id: str, channel_id: str, api_identify: dict, desc: str, *,
        operation_id: str | None = None,
    ) -> dict:
        """Request the exact guild API authorization description and channel."""
        ...

    async def create_announce(
        self, ref: dict, guild_id: str, channel_id: str, message_id: str, *,
        operation_id: str | None = None,
    ) -> dict:
        """Set a message announcement in the specified guild."""
        ...

    async def create_recommend_announce(
        self, ref: dict, guild_id: str, announces_type: int, recommend_channels: list[dict], *,
        operation_id: str | None = None,
    ) -> dict:
        """Replace only the explicitly supplied recommended channel list."""
        ...

    async def delete_announce(
        self, ref: dict, guild_id: str, message_id: str = 'all', *, operation_id: str | None = None,
    ) -> dict | None:
        """Delete an exact announcement ID or the official all marker."""
        ...

    async def put_pin(
        self, ref: dict, channel_id: str, message_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Pin a channel message."""
        ...

    async def delete_pin(
        self, ref: dict, channel_id: str, message_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Unpin a channel message."""
        ...

    async def put_reaction(
        self, ref: dict, channel_id: str, message_id: str, emoji_type: int, emoji_id: str, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Add an official channel reaction."""
        ...

    async def delete_reaction(
        self, ref: dict, channel_id: str, message_id: str, emoji_type: int, emoji_id: str, *,
        operation_id: str | None = None,
    ) -> dict | None:
        """Remove an official channel reaction."""
        ...

    async def create_schedule(
        self, ref: dict, channel_id: str, name: str, start_timestamp: str, end_timestamp: str,
        jump_channel_id: str, remind_type: int, *, operation_id: str | None = None,
    ) -> dict:
        """Retired by QQ; this compatibility method raises unsupported with status 501."""
        ...

    async def update_schedule(
        self, ref: dict, channel_id: str, schedule_id: str, name: str, start_timestamp: str,
        end_timestamp: str, jump_channel_id: str, remind_type: int, *, operation_id: str | None = None,
    ) -> dict:
        """Retired by QQ; this compatibility method raises unsupported with status 501."""
        ...

    async def delete_schedule(
        self, ref: dict, channel_id: str, schedule_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Retired by QQ; this compatibility method raises unsupported with status 501."""
        ...

    async def update_audio(
        self, ref: dict, channel_id: str, audio_control: dict, *, operation_id: str | None = None,
    ) -> dict:
        """Send one caller-supplied audio control payload."""
        ...

    async def on_microphone(self, ref: dict, channel_id: str, *, operation_id: str | None = None) -> dict:
        """Put the bot on its audio channel microphone."""
        ...

    async def off_microphone(self, ref: dict, channel_id: str, *, operation_id: str | None = None) -> dict:
        """Remove the bot from its audio channel microphone."""
        ...

    async def post_thread(
        self, ref: dict, channel_id: str, title: str, content: str, format: int, *,
        operation_id: str | None = None,
    ) -> dict:
        """Publish one thread preserving the official format value and task response."""
        ...

    async def delete_thread(
        self, ref: dict, channel_id: str, thread_id: str, *, operation_id: str | None = None,
    ) -> dict | None:
        """Delete a thread explicitly in its channel."""
        ...

    async def put_menu(self, ref: dict, menu: dict, *, operation_id: str | None = None) -> dict:
        """Replace the full official menu under the robot's panel coordinator."""
        ...

    async def create_panel(
        self, ref: dict, scope: str, panel: dict, *, target_type: str = 'all',
        user_openids: list[str] | None = None, group_openids: list[str] | None = None,
        operation_id: str | None = None,
    ) -> dict:
        """Create an independent panel without taking ownership of existing panels."""
        ...

    async def update_panel(
        self, ref: dict, panel_id: str, panel: dict, *, operation_id: str | None = None,
    ) -> dict:
        """Pause managed synchronization before explicitly replacing a panel."""
        ...

    async def delete_panel(self, ref: dict, panel_id: str, *, operation_id: str | None = None) -> dict | None:
        """Delete an explicit panel without searching or deleting other owners' objects."""
        ...

    async def set_panel_target(
        self, ref: dict, panel_id: str, op: str, *, user_openids: list[str] | None = None,
        group_openids: list[str] | None = None, operation_id: str | None = None,
    ) -> dict | None:
        """Change explicitly named panel associations in one bounded request."""
        ...

    async def iter_group_members(self, ref: dict, group_openid: str, *, cursor: str = "") -> dict:
        """Return one get_group_member_list page; pass its continuation on the next call."""
        ...

    async def iter_group_member_blacklist(
        self, ref: dict, group_openid: str, *, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Return one get_group_member_blacklist page; pass its continuation on the next call."""
        ...

    async def iter_group_join_requests(
        self, ref: dict, group_openid: str, *, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Return one get_group_join_requests page; pass its continuation on the next call."""
        ...

    async def iter_group_announces(
        self, ref: dict, group_openid: str, *, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Return one get_group_announces page; pass its continuation on the next call."""
        ...

    async def iter_join_approval_strategies(
        self, ref: dict, *, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Return one get_join_approval_strategies page; pass its continuation on the next call."""
        ...

    async def iter_panels(
        self, ref: dict, scope: str, *, cursor: str | None = None, limit: int | None = None,
    ) -> dict:
        """Return one get_panels page; pass its continuation on the next call."""
        ...

    async def iter_guild_role_members(
        self, ref: dict, guild_id: str, role_id: str, limit: int = 400, *, start_index: str = "0",
    ) -> dict:
        """Return one get_guild_role_members page; pass its continuation on the next call."""
        ...

    async def iter_reaction_users(
        self, ref: dict, channel_id: str, message_id: str, emoji_type: int, emoji_id: str, *,
        cookie: str | None = None, limit: int = 20,
    ) -> dict:
        """Return one get_reaction_users page; pass its continuation on the next call."""
        ...

    async def iter_guild_members(self, ref: dict, guild_id: str, *, limit: int = 400, after: str = "0") -> list:
        """Return one get_guild_members page; use the last user.id as after, stopping on an empty page."""
        ...

    async def iter_me_guilds(
        self, ref: dict, *, limit: int = 100, desc: bool = False, guild_id: str | None = None,
    ) -> list:
        """Return one me_guilds page; use the last guild id as guild_id, stopping on an empty page."""
        ...

    async def group_info(self, ref: dict, group: str) -> dict:
        """Read validated native group information."""
        ...

    async def bot_state(self, ref: dict, group: str, *, refresh: bool = False) -> dict:
        """Read the bot’s cached group role, optionally refreshing it."""
        ...

    async def group_member(self, ref: dict, group: str, user: str) -> dict:
        """Read a validated member of the given group."""
        ...

    async def group_members(self, ref: dict, group: str) -> list[dict]:
        """List group members using bounded complete pagination."""
        ...

    async def group_mutes(self, ref: dict, group: str) -> dict:
        """Read the group’s present mute settings."""
        ...

    async def group_ban(
        self, ref: dict, group: str, user: str, duration: int, *, operation_id: str | None = None,
    ) -> dict:
        """Mute a group member or clear the mute with duration zero."""
        ...

    async def group_kick(
        self, ref: dict, group: str, users: list[str], *, blacklist: bool = False,
        operation_id: str | None = None,
    ) -> dict:
        """Remove the specified group members in one operation."""
        ...

    async def join_requests(self, ref: dict, group: str) -> list[dict]:
        """List retained group applications with approval flags."""
        ...

    async def approve(
        self, ref: dict, flag: str, *, approve: bool, reason: str = '', blacklist: bool = False,
    ) -> dict:
        """Resolve a retained group application using its flag."""
        ...

    async def login_info(self, ref: dict) -> dict:
        """Read the validated bot login identity."""
        ...

    async def share(self, ref: dict, callback_data: str = '', *, operation_id: str | None = None) -> dict:
        """Generate a group share link with optional callback data."""
        ...

    async def delete_message(self, ref: dict, message_id: str, *, operation_id: str | None = None) -> dict:
        """Recall a sent message using its retained delivery route."""
        ...

    async def guild_info(self, ref: dict, guild: str) -> dict:
        """Read validated guild information."""
        ...

    async def channels(self, ref: dict, guild: str) -> list[dict]:
        """List validated channels of the given guild."""
        ...

    async def channel_info(self, ref: dict, channel: str) -> dict:
        """Read the specified channel."""
        ...

    async def channel_create(
        self, ref: dict, guild: str, fields: dict, *, operation_id: str | None = None,
    ) -> dict:
        """Create a guild channel with the supplied fields."""
        ...

    async def channel_update(
        self, ref: dict, channel: str, fields: dict, *, operation_id: str | None = None,
    ) -> dict:
        """Update the supplied fields of one channel."""
        ...

    async def channel_delete(self, ref: dict, channel: str, *, operation_id: str | None = None) -> dict:
        """Delete the specified channel."""
        ...

    async def guild_member(self, ref: dict, guild: str, user: str) -> dict:
        """Read one validated guild member."""
        ...

    async def guild_members(self, ref: dict, guild: str) -> list[dict]:
        """List guild members using bounded complete pagination."""
        ...

    async def guild_kick(
        self, ref: dict, guild: str, user: str, *, blacklist: bool = False,
        delete_history_days: int = 0, operation_id: str | None = None,
    ) -> dict:
        """Remove a guild member with explicit history and blacklist options."""
        ...

    async def guild_mute(
        self, ref: dict, guild: str, user: str, duration: int, *, operation_id: str | None = None,
    ) -> dict:
        """Mute one guild member for the specified duration."""
        ...

    async def guild_mute_batch(
        self, ref: dict, guild: str, users: list[str], duration: int, *,
        operation_id: str | None = None,
    ) -> dict:
        """Mute the specified guild members as one batch."""
        ...

    async def profiles_get_member(
        self, ref: dict, group_openid: str, member_openid: str, *, mode: str = 'prefer_cache',
    ) -> dict:
        """Read a scoped group member profile in the specified cache mode."""
        ...

    async def profiles_refresh_roster(self, ref: dict, group_openid: str, *, with_rows: bool = False) -> dict:
        """Refresh the complete group roster, optionally including member rows."""
        ...

    async def profiles_list_known_members(
        self, ref: dict, group_openid: str, *, cursor: str = '', limit: int = 100,
    ) -> dict:
        """Read one page of known group members and its roster status."""
        ...

    async def profiles_get_roster_status(self, ref: dict, group_openid: str) -> dict:
        """Read the freshness and continuity of the cached group roster."""
        ...

    async def profiles_cached_roster(self, ref: dict, group_openid: str) -> list[dict] | None:
        """Return the fresh complete cached roster, or null if unavailable."""
        ...

    async def profiles_diagnostics(self, ref: dict) -> dict:
        """Read profile storage and roster diagnostics."""
        ...


@service_contract("qq-onebot")
class QQOneBot(Protocol):
    """OneBot v11 OpenID projections; use QQNative for named official operations."""

    async def call_action(self, ref: dict, action: str, params: dict) -> dict | list:
        """Call a supported OneBot or _qq_ action without forwarding arbitrary native names."""
        ...
