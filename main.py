"""Register the independent QQ V2 prototype only while this plugin is active."""

import asyncio
import copy
import json
import re

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.platform.register import (
    platform_cls_map,
    platform_registry,
    register_platform_adapter,
)
from astrbot.core.star.filter.command import GreedyStr
from .v2 import PLATFORM_TYPE, PLATFORM_TYPES, PLUGIN_NAME, WEBHOOK_TYPE
from .v2.adapter import DEFAULT_PLATFORM_CONFIG, V2Adapter
from .v2.connection_config import INTENT_BOOL_FIELDS, intent_switches
from .v2.connections import Connections
from .v2.errors import V2Error
from .v2.event import V2MessageEvent
from .v2.extensions.keyboard import handle_owned_button
from .v2.extensions.state import ExtensionStore
from .v2.group_tools import GroupTools
from .v2.help import send_help
from .v2.media.io import BlobPool
from .v2.messaging.delivery import DeliverySlots
from .v2.messaging.history import HistoryStore
from .v2.messaging.store import MessageStore
from .v2.onboarding import Onboarding
from .v2.panels import PanelService
from .v2.profiles.store import ProfileStore
from .v2.services import PluginServices
from .v2.settings import SettingsStore
from .v2.transport.inbox import RawInbox
from .v2.web_api import ControlAPI




INTENT_I18N_RESOURCES = {
    "zh-CN": {
        "appid": {"description": "QQ AppID"},
        "secret": {"description": "QQ AppSecret"},
        "use_markdown": {"description": "主动消息使用 Markdown",
                         "hint": "启用后，机器人主动发送消息默认以 Markdown 模式发送；插件显式调用 use_markdown() 指定行为时不受此配置影响。"},
        "markdown_image_material": {"description": "Markdown 图片转存素材",
                                    "hint": "Markdown 消息里的图片会先上传为素材再内嵌，公网图片同样处理；关闭后这类消息仍按原样拒绝。"},
        "reply_markdown": {"description": "回复消息默认 Markdown",
                           "hint": "直接回复消息（非主动工具）默认以 Markdown 发送；主动工具仍遵循“Markdown 默认发送”。"},
        "intent_guilds": {"description": "频道与子频道变更", "hint": "接收机器人加入或退出频道、频道资料和子频道变更事件。"},
        "intent_guild_members": {"description": "频道成员变更", "hint": "接收频道成员加入、离开或资料变更事件。"},
        "intent_guild_messages": {"description": "私域频道消息", "hint": "接收频道内全部消息及撤回事件，仅限私域机器人。"},
        "intent_guild_message_reactions": {"description": "频道消息表态", "hint": "接收添加或移除表情表态的事件。"},
        "intent_open_forum_event": {"description": "开放论坛动态", "hint": "接收开放论坛的主题、帖子和回复变更。"},
        "intent_audio_or_live_channel_member": {"description": "音视频与直播子频道成员", "hint": "接收成员进入或离开音视频、直播子频道的事件。"},
        "intent_group_member_event": {"description": "群成员事件", "hint": "接收成员入群、退群和入群申请。"},
        "intent_message_audit": {"description": "消息审核结果", "hint": "接收消息审核通过或拒绝的通知。"},
        "intent_forums_event": {"description": "私域论坛动态", "hint": "接收论坛主题、帖子、回复变更及发表审核结果，仅限私域机器人。"},
        "intent_audio_action": {"description": "音频播放与上下麦", "hint": "接收音频播放开始、结束及上下麦事件。"},
        "intent_public_guild_messages": {"description": "公域频道消息",
                                         "hint": "接收公域频道中 @ 机器人的消息。"},
        "intent_interaction": {"description": "按钮与指令互动",
                               "hint": "接收按钮、指令回调等互动事件。"},
        "intent_group_and_c2c_event": {"description": "群聊与单聊消息",
                                       "hint": "接收群聊和单聊消息。"},
        "intent_direct_message": {"description": "频道私信",
                                  "hint": "接收频道私信消息。"},
    },
    "en-US": {
        "appid": {"description": "QQ AppID"},
        "secret": {"description": "QQ AppSecret"},
        "use_markdown": {"description": "Markdown proactive messages by default",
                         "hint": "When enabled, proactive messages default to Markdown unless a plugin explicitly calls use_markdown()."},
        "markdown_image_material": {"description": "Store Markdown images as materials",
                                    "hint": "Images in Markdown messages are uploaded as materials before being inlined, including public URLs; turning this off rejects such messages as before."},
        "reply_markdown": {"description": "Markdown replies by default",
                           "hint": "Direct replies, not the proactive tool, follow this default; the proactive tool keeps the Markdown default setting."},
        "intent_guilds": {"description": "Guild and channel changes",
                          "hint": "Receive guild joins, updates and departures, and channel changes."},
        "intent_guild_members": {"description": "Guild member changes", "hint": "Receive guild member joins, updates and departures."},
        "intent_guild_messages": {"description": "Private guild messages", "hint": "Receive all guild messages and deletions (private bots only)."},
        "intent_guild_message_reactions": {"description": "Guild message reactions", "hint": "Receive reaction additions and removals."},
        "intent_open_forum_event": {"description": "Open forum activity", "hint": "Receive changes to open forum threads, posts and replies."},
        "intent_audio_or_live_channel_member": {"description": "Audio/video and live channel members",
                                                "hint": "Receive member arrivals and departures in audio/video and live channels."},
        "intent_group_member_event": {"description": "Group member events", "hint": "Receive group joins, departures and join requests."},
        "intent_message_audit": {"description": "Message audit results", "hint": "Receive message approvals and rejections."},
        "intent_forums_event": {"description": "Private forum activity",
                                "hint": "Receive forum thread, post and reply changes and publication audit results (private bots only)."},
        "intent_audio_action": {"description": "Audio and microphone activity", "hint": "Receive playback start and finish and microphone on/off events."},
        "intent_public_guild_messages": {"description": "Public guild messages",
                                         "hint": "Receive @-mention messages in public guilds."},
        "intent_interaction": {"description": "Button and command interactions",
                               "hint": "Receive button and command callback events."},
        "intent_group_and_c2c_event": {"description": "Group and direct messages",
                                       "hint": "Receive group and direct messages."},
        "intent_direct_message": {"description": "Guild direct messages",
                                  "hint": "Receive direct messages in guilds."},
    },
}


class V2Only(filter.CustomFilter):
    def filter(self, event, cfg):
        return event.get_platform_name() in PLATFORM_TYPES


def menu_argument(event):
    getter = getattr(event, "get_message_str", None)
    if not callable(getter):
        return None
    text = getter()
    if type(text) is not str:
        return None
    message = re.sub(r"\s+", " ", text.strip())
    if message == "v2menu":
        return ""
    if message.startswith("v2menu "):
        return message[len("v2menu "):]
    return None


class MenuKeyboard(filter.CustomFilter):
    def filter(self, event, cfg):
        query = menu_argument(event)
        return query == "kb" or (type(query) is str and query.startswith("kb "))


class V2Addressed(filter.CustomFilter):
    def filter(self, event, cfg):
        return (type(event) is V2MessageEvent and event.get_platform_name() in PLATFORM_TYPES and
                isinstance(event.raw_data, dict) and
                event.raw_data.get("t") in {"GROUP_AT_MESSAGE_CREATE", "AT_MESSAGE_CREATE"})

class QQOfficialV2(Star):
    def __init__(self, context: Context, config):
        super().__init__(context)
        self.config = config
        self.stopping = True
        self.instances = set()
        self.plugin_services = PluginServices(self)
        self.store = None
        self.control = None
        self.adapter_class = None
        self.adapter_classes = {}
        self.identify_budgets = {}
        self.inbox = None
        self.messages = None
        self.extension_state = None
        self.history = None
        self.profiles = None
        self.media_pool = None
        self.panels = None
        self.group_tools = None
        self.catalog_ready = False
        self.delivery_slots = DeliverySlots()
        self.connections = None
        self.onboarding = None
        self._termination = None

    async def initialize(self):
        self.stopping = False
        try:
            self.store = SettingsStore(StarTools.get_data_dir(PLUGIN_NAME) / "settings.sqlite3")
            self.inbox = RawInbox(StarTools.get_data_dir(PLUGIN_NAME) / "transport.sqlite3")
            self.messages = MessageStore(StarTools.get_data_dir(PLUGIN_NAME) / "messaging.sqlite3")
            self.history = HistoryStore(StarTools.get_data_dir(PLUGIN_NAME) / "history.sqlite3")
            self.extension_state = ExtensionStore(self.messages)
            self.profiles = ProfileStore(StarTools.get_data_dir(PLUGIN_NAME) / "profiles.sqlite3",
                legacy=self.config)
            self.profiles.migrate_identities(self.messages)
            self.media_pool = BlobPool(StarTools.get_data_dir(PLUGIN_NAME) / "media-spool")
            for kind in PLATFORM_TYPES:
                adapter = type("OwnedWebhookAdapter" if kind == WEBHOOK_TYPE else "OwnedAdapter", (V2Adapter,),
                               {"owner": self, "__module__": __name__})
                title = "QQ 官方 V2（Webhook）" if kind == WEBHOOK_TYPE else "QQ 官方 V2（WebSocket）"
                template = {**copy.deepcopy(DEFAULT_PLATFORM_CONFIG), "type": kind, "id": kind,
                            **intent_switches(DEFAULT_PLATFORM_CONFIG["intents"])}
                register_platform_adapter(
                    kind, title, default_config_tmpl=template, adapter_display_name=title,
                    logo_path="assets/qq.png", support_streaming_message=True,
                    i18n_resources=INTENT_I18N_RESOURCES,
                    config_metadata={
                        "secret": {"description": "QQ AppSecret", "type": "string", "secret": True},
                        "appid": {"description": "QQ AppID", "type": "string"},
                        "use_markdown": {"description": "主动消息使用 Markdown", "type": "bool",
                                         "hint": "启用后，机器人主动发送消息默认以 Markdown 模式发送；插件显式调用 use_markdown() 指定行为时不受此配置影响。"},
                        "markdown_image_material": {"description": "Markdown 图片转存素材", "type": "bool",
                                                    "hint": "Markdown 消息里的图片会先上传为素材再内嵌，公网图片同样处理。"},
                        "reply_markdown": {"description": "回复消息默认 Markdown", "type": "bool",
                                           "hint": "直接回复消息默认以 Markdown 发送，主动工具仍按 Markdown 默认发送设置。"},
                        **{name: {**INTENT_I18N_RESOURCES["zh-CN"][name], "type": "bool"} for name in INTENT_BOOL_FIELDS},
                        **{key: {"invisible": True} for key in
                           ("environment", "transport", "intents", "shard", "shard_mode", "logo_token")},
                    },
                )(adapter)
                self.adapter_classes[kind] = adapter
            self.adapter_class = self.adapter_classes[PLATFORM_TYPE]
            self.control = ControlAPI(self)
            self.control.register()
            self.connections = Connections(self)
            self.connections.prepare_webhooks()
            self.onboarding = Onboarding(self)
            self.panels = PanelService(self)
            self.panels.start()
            self.group_tools = GroupTools(self)
            self.context.service.provide(*self.plugin_services.registrations())
        except BaseException:
            await self.terminate()
            raise


    @filter.custom_filter(V2Only)
    @filter.custom_filter(MenuKeyboard)
    @filter.command("v2menu")
    async def menu(self, event: AstrMessageEvent, query: GreedyStr):
        """浏览 QQ V2 指令分类、搜索和参数帮助。"""
        text = query if type(query) is str else ""
        if text != "kb" and not text.startswith("kb "):
            return
        await send_help(self, event, text)

    @filter.custom_filter(V2Addressed, priority=100)
    async def addressed(self, event: AstrMessageEvent):
        """由真实@事件唤醒，不生成缺失的Bot ID或At结构。"""
        pass

    @filter.button_action()
    async def owned_button(self, event: AstrMessageEvent):
        """自有便携按钮的点击经票据层校验后进入宿主管线。"""
        await handle_owned_button(event)

    async def _tool_json(self, event, name, **args):
        if self.group_tools is None:
            raise V2Error("service_stopped", "Group tools are not initialized.", status=503)
        return json.dumps(await self.group_tools.call(event, name, **args), ensure_ascii=False)

    @filter.llm_tool(name="qq_v2_get_group")
    async def tool_get_group(self, event: AstrMessageEvent):
        """Read the current QQ V2 group."""
        return await self._tool_json(event, "get_group")

    @filter.llm_tool(name="qq_v2_get_member")
    async def tool_get_member(self, event: AstrMessageEvent, member_openid: str, refresh: bool = False):
        """Read a current-group member without granting historical roles.

        Args:
            member_openid(string): Exact member OpenID.
            refresh(boolean): Require a live QQ read.
        """
        return await self._tool_json(event, "get_member", member_openid=member_openid, refresh=refresh)

    @filter.llm_tool(name="qq_v2_list_members")
    async def tool_list_members(self, event: AstrMessageEvent, cursor: str = ""):
        """Read one non-atomic current-group member page.

        Args:
            cursor(string): Official next cursor.
        """
        return await self._tool_json(event, "list_members", cursor=cursor)

    @filter.llm_tool(name="qq_v2_find_known_members")
    async def tool_find_known_members(self, event: AstrMessageEvent, query: str):
        """Find same-group historical name candidates without QQ network access.

        Args:
            query(string): Nickname or OpenID fragment.
        """
        return await self._tool_json(event, "find_known_members", query=query)

    @filter.llm_tool(name="qq_v2_list_mutes")
    async def tool_list_mutes(self, event: AstrMessageEvent):
        """Read current-group mute state after checking a live administrator role."""
        return await self._tool_json(event, "list_mutes")

    @filter.llm_tool(name="qq_v2_mute_members")
    async def tool_mute_members(self, event: AstrMessageEvent, member_openids: list[str], duration_seconds: int):
        """Mute up to 20 explicit group members; zero unmutes.

        Args:
            member_openids(list[string]): Exact member OpenIDs.
            duration_seconds(number): Mute seconds or zero.
        """
        return await self._tool_json(event, "mute_members", member_openids=member_openids, duration_seconds=duration_seconds)

    @filter.llm_tool(name="qq_v2_kick_members")
    async def tool_kick_members(self, event: AstrMessageEvent, member_openids: list[str], blacklist: bool = False):
        """Remove explicit group members without replaying partial results.

        Args:
            member_openids(list[string]): Exact member OpenIDs.
            blacklist(boolean): Also request QQ blacklisting.
        """
        return await self._tool_json(event, "kick_members", member_openids=member_openids, blacklist=blacklist)

    @filter.llm_tool(name="qq_v2_list_blacklist")
    async def tool_list_blacklist(self, event: AstrMessageEvent, cursor: str = "", limit: int = 20):
        """Read one current-group blacklist page.

        Args:
            cursor(string): Official next cursor.
            limit(number): Maximum page size.
        """
        return await self._tool_json(event, "list_blacklist", cursor=cursor, limit=limit)

    @filter.llm_tool(name="qq_v2_change_blacklist")
    async def tool_change_blacklist(self, event: AstrMessageEvent, op: str, member_openids: list[str]):
        """Add or remove explicit current-group blacklist members.

        Args:
            op(string): Add or del.
            member_openids(list[string]): Exact member OpenIDs.
        """
        return await self._tool_json(event, "change_blacklist", op=op, member_openids=member_openids)

    @filter.llm_tool(name="qq_v2_list_join_requests")
    async def tool_list_join_requests(self, event: AstrMessageEvent, cursor: str = "", limit: int = 20):
        """Read current-group applications and mint real pending flags.

        Args:
            cursor(string): Official next cursor.
            limit(number): Maximum page size.
        """
        return await self._tool_json(event, "list_join_requests", cursor=cursor, limit=limit)

    @filter.llm_tool(name="qq_v2_approve_join_request")
    async def tool_approve_join_request(self, event: AstrMessageEvent, flag: str, approve: bool,
                                        reason: str = "", blacklist: bool = False):
        """Resolve an observed pending application of this group.

        Args:
            flag(string): Real pending flag from list_join_requests.
            approve(boolean): Accept or decline.
            reason(string): Optional decline reason.
            blacklist(boolean): Blacklist on decline.
        """
        return await self._tool_json(event, "approve_join_request", flag=flag, approve=approve,
                                     reason=reason, blacklist=blacklist)

    @filter.llm_tool(name="qq_v2_list_join_strategies")
    async def tool_list_join_strategies(self, event: AstrMessageEvent, cursor: str = "", limit: int = 20):
        """Read robot-wide strategy summaries for AstrBot administrators.

        Args:
            cursor(string): Official next cursor.
            limit(number): Maximum page size.
        """
        return await self._tool_json(event, "list_join_strategies", cursor=cursor, limit=limit)

    @filter.llm_tool(name="qq_v2_get_operation_status")
    async def tool_get_operation_status(self, event: AstrMessageEvent, operation_id: str):
        """Read only this actor and session's retained group-tool outcome.

        Args:
            operation_id(string): Tool operation ID.
        """
        return await self._tool_json(event, "get_operation_status", operation_id=operation_id)


    @filter.on_astrbot_loaded()
    async def host_ready(self):
        """AstrBot 启动完成后标记指令目录已就绪。"""
        self.catalog_ready = True

    @filter.on_plugin_loaded()
    async def catalog_loaded(self, plugin):
        """插件加载后清理面板稳定目录缓存，并在本插件重载后恢复已启用的 QQ V2 平台实例。"""
        if self.panels:
            self.panels.stable.clear()
        if plugin is not self.context.get_registered_star(PLUGIN_NAME):
            return
        for item in self.context.get_config().get("platform", []):
            if item.get("type") not in PLATFORM_TYPES or item.get("enable") is not True:
                continue
            if any(instance.identity.platform_id == item.get("id") for instance in self.instances):
                continue
            try:
                await self.context.platform_manager.load_platform(item)
            except Exception:
                logger.exception("qq-v2 failed to restore platform %s after plugin reload", item.get("id"))

    @filter.on_plugin_unloaded()
    async def catalog_unloaded(self, plugin):
        """插件卸载后清理面板稳定目录缓存，并回收该插件在各 QQ V2 实例上的事件订阅与归属。"""
        if self.panels:
            self.panels.stable.clear()

        owner = getattr(plugin, "star_cls", None)
        if owner is not None:
            self.plugin_services.revoke_owner(owner)
            for instance in tuple(self.instances):
                instance.client._state.events.close_owner(owner)
                instance.client._state.revoke_owner(owner)

    async def terminate(self):
        self.stopping = True
        if self._termination is None or (self._termination.done() and (self._termination.cancelled() or self._termination.exception() is not None)):
            self._termination = asyncio.create_task(self._terminate_owned(), name="qq-v2-plugin-close")
            self._termination.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        await asyncio.shield(self._termination)

    async def _terminate_owned(self):
        if self.control:
            self.control.close()
        errors = []
        self.delivery_slots.close()
        self.plugin_services.runtime.close()
        for service in (self.plugin_services.events, self.plugin_services.transfers,
                        self.panels, self.onboarding, self.connections):
            if service:
                try:
                    async with asyncio.timeout(5):
                        await service.close()
                except Exception as exc:
                    errors.append(exc)
        for instance in list(self.instances):
            try:
                async with asyncio.timeout(5):
                    manager = self.context.platform_manager
                    if any(i is instance for i in manager.get_insts()):
                        await manager.terminate_platform(instance.identity.platform_id)
                    # Also close instances created before manager ownership was established.
                    await instance.terminate()
            except Exception as exc:
                errors.append(exc)
        for kind, adapter in self.adapter_classes.items():
            if platform_cls_map.get(kind) is adapter:
                del platform_cls_map[kind]
                platform_registry[:] = [m for m in platform_registry if not (m.name == kind and m.module_path == adapter.__module__)]
        self.identify_budgets.clear()
        if self.store:
            self.store.close()
        if self.inbox:
            self.inbox.close()
        if self.extension_state:
            await self.extension_state.close()
        if self.history:
            self.history.close()
        if self.profiles:
            self.profiles.close()
        if self.media_pool:
            self.media_pool.close()
        if self.messages:
            self.messages.close()
        if errors:
            raise ExceptionGroup("QQ V2 resource cleanup failed", errors)
