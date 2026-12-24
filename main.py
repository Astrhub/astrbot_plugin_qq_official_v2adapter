"""Register the independent QQ V2 prototype only while this plugin is active."""

import asyncio
import copy

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.platform.register import (
    platform_cls_map,
    platform_registry,
    register_platform_adapter,
)
from .v2 import PLATFORM_TYPE, PLATFORM_TYPES, PLUGIN_NAME, WEBHOOK_TYPE
from .v2.adapter import DEFAULT_PLATFORM_CONFIG, V2Adapter
from .v2.connection_config import INTENT_BOOL_FIELDS, intent_switches
from .v2.connections import Connections
from .v2.event import V2MessageEvent
from .v2.extensions.keyboard import handle_owned_button
from .v2.extensions.state import ExtensionStore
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



_HOST_READY_MARKER = "_qq_official_v2_host_ready"



INTENT_I18N_RESOURCES = {
    "zh-CN": {
        "qq_v2_scan_login": {"description": "扫码接入", "hint": "请填写 QQ AppID 和 AppSecret，或留空两项并开启扫码接入。启用机器人并保存后，点右上角「查看二维码」（手机端在机器人名称下方）。扫码确认后刷新页面。"},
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
        "qq_v2_scan_login": {"description": "Bind by QR code", "hint": "Enter both QQ AppID and AppSecret, or leave both blank and enable QR login. Enable the bot, save, then open the QR code at the top right or below the bot name on mobile. Refresh after confirming on your phone."},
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
        self.pending_logins = set()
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
        self.catalog_ready = False
        self._restore_pending: set[str] = set()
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
                        "qq_v2_scan_login": {**INTENT_I18N_RESOURCES["zh-CN"]["qq_v2_scan_login"], "type": "bool",
                                             "condition": {"appid": "", "secret": ""}},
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
            self.context.service.provide(*self.plugin_services.registrations())
        except BaseException:
            await self.terminate()
            raise


    @filter.custom_filter(V2Addressed, priority=100)
    async def addressed(self, event: AstrMessageEvent):
        """由真实@事件唤醒，不生成缺失的Bot ID或At结构。"""
        pass

    @filter.button_action()
    async def owned_button(self, event: AstrMessageEvent):
        """自有便携按钮的点击经票据层校验后进入宿主管线。"""
        await handle_owned_button(event)

    @filter.on_astrbot_loaded()
    async def host_ready(self):
        """AstrBot 启动完成后标记指令目录已就绪。"""
        self.catalog_ready = True
        self._restore_pending.clear()
        setattr(self.context.platform_manager, _HOST_READY_MARKER, True)

    @filter.on_plugin_loaded()
    async def catalog_loaded(self, plugin):
        """清理面板目录缓存，仅在宿主启动完成后恢复本插件的实例。"""
        if self.panels:
            self.panels.stable.clear()
        if plugin is not self.context.get_registered_star(PLUGIN_NAME):
            return

        manager = self.context.platform_manager
        loaded = [instance.meta() for instance in manager.get_insts()]
        if not (
            getattr(manager, _HOST_READY_MARKER, False)
            or any(meta.name == "webchat" and meta.id == "webchat" for meta in loaded)
        ):
            self._restore_pending = {
                item["id"]
                for item in self.context.get_config().get("platform", [])
                if item.get("type") in PLATFORM_TYPES
                and item.get("enable") is True
                and isinstance(item.get("id"), str)
            }
            if self._restore_pending:
                logger.warning(
                    "qq-v2 deferred platform restore until host readiness: pending=%d; "
                    "use connection reload after host startup",
                    len(self._restore_pending),
                )
            return

        loaded_ids = {meta.id for meta in loaded}

        for item in self.context.get_config().get("platform", []):
            if item.get("type") not in PLATFORM_TYPES or item.get("enable") is not True:
                continue
            platform_id = item.get("id")
            if platform_id in loaded_ids or any(i.identity.platform_id == platform_id for i in self.instances):
                continue
            try:
                await manager.load_platform(item)
            except Exception as exc:
                error_code = getattr(exc, "code", None)
                if not isinstance(error_code, str) or not error_code:
                    error_code = type(exc).__name__
                logger.error("qq-v2 failed to restore platform %s after plugin reload: %s", platform_id, error_code)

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
        for instance in self.instances | self.pending_logins:
            try:
                async with asyncio.timeout(5):
                    manager = self.context.platform_manager
                    if any(i is instance for i in manager.get_insts()):
                        await manager.terminate_platform(instance.meta().id)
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
