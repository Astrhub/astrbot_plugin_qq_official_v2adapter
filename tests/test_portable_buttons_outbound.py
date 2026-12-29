"""Portable host action rows become QQ inline keyboards on the real send path."""
import pytest
from aiohttp import web
from astrbot.core.message.components import ActionRow, Button, Json, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.button_interaction import decode_button_callback
from support.host_harness import plugin_module as plugin_module
from support.delivery_fixtures import accept
from support.delivery_fixtures import receiver as receiver
from transport_assembly import MappedSession, upstream


@pytest.fixture
async def button_receiver(receiver):
    owner, instance = receiver
    seen, modes = [], []

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "button-fixture", "expires_in": 7200})
        seen.append((request.method, request.path, await request.json()))
        mode = modes.pop(0) if modes else "ok"
        if mode == "500":
            return web.json_response({"code": 50055001}, status=500)
        return web.json_response({"id": f"qq-button-message-{len(seen)}"})

    async with upstream(handler) as base:
        instance.http._factory = lambda: MappedSession(base)
        instance.sender.is_online = lambda: True
        accept(owner, instance)
        assert instance.consumer.step()
        instance._event_queue.get_nowait().cleanup_temporary_local_files()
        accept(owner, instance, event="C2C_MESSAGE_CREATE", message_id="c2c-button", target="user-one")
        assert instance.consumer.step()
        instance._event_queue.get_nowait().cleanup_temporary_local_files()
        yield owner, instance, seen, modes


def callback(button_id, data=None):
    return Button(id=button_id, label=button_id, action=Button.CallbackAction(data=data))


def jump(button_id, url):
    return Button(id=button_id, label=button_id, action=Button.UrlAction(url=url))


@pytest.mark.asyncio
async def test_portable_rows_send_one_markdown_keyboard(button_receiver):
    _, instance, seen, _ = button_receiver
    route = instance.client.route_for("group", "group-one")
    row = ActionRow(buttons=[
        Button(id="jump", label="打开", style=Button.Style.DEFAULT, action=Button.UrlAction(url="https://example.test/entry")),
        Button(id="primary", label="主要样式按钮超出十个字符", style=Button.Style.PRIMARY,
               action=Button.CallbackAction(data={"page": 1})),
        Button(id="success", label="成功", style=Button.Style.SUCCESS, action=Button.CallbackAction()),
        Button(id="danger", label="危险", style=Button.Style.DANGER, action=Button.CallbackAction(data=["x", 2])),
    ], action_timeout=300)
    result = await instance.client.send(route, MessageChain([Plain("## 菜单"), row]).use_markdown(True))
    assert result["state"] == "sent"
    assert [(method, path) for method, path, _ in seen] == [("POST", "/v2/groups/group-one/messages")]
    body = seen[0][2]
    assert body["msg_type"] == 2 and body["markdown"] == {"content": "## 菜单"}
    buttons = body["keyboard"]["content"]["rows"][0]["buttons"]
    assert [button["id"] for button in buttons] == ["jump", "primary", "success", "danger"]
    assert [button["render_data"]["style"] for button in buttons] == [0, 3, 1, 0]
    assert buttons[0] == {"id": "jump", "render_data": {"label": "打开", "visited_label": "打开", "style": 0},
                          "action": {"type": 0, "permission": {"type": 2}, "data": "https://example.test/entry"}}
    # Labels truncate to the official ten characters, and every action is permission type 2.
    assert buttons[1]["render_data"] == {"label": "主要样式按钮超出十个", "visited_label": "主要样式按钮超出十个", "style": 3}
    assert all(button["action"]["permission"] == {"type": 2} for button in buttons)
    assert decode_button_callback(buttons[1]["action"]["data"]) == ("primary", {"page": 1})
    assert decode_button_callback(buttons[2]["action"]["data"]) == ("success", None)
    assert decode_button_callback(buttons[3]["action"]["data"]) == ("danger", ["x", 2])


@pytest.mark.asyncio
async def test_portable_rows_without_text_use_fallback_then_labels(button_receiver):
    _, instance, seen, _ = button_receiver
    route = instance.client.route_for("c2c", "user-one")
    await instance.client.send(route, MessageChain([ActionRow(buttons=[callback("one"), callback("two")])]).use_markdown(True))
    hinted = ActionRow(buttons=[callback("three")], fallback_text="<b>请选择</b>")
    await instance.client.send(route, MessageChain([hinted]).use_markdown(True))
    assert [body["markdown"]["content"] for _, _, body in seen] == ["one / two", "&lt;b&gt;请选择&lt;/b&gt;"]
    assert [body["msg_type"] for _, _, body in seen] == [2, 2]
    assert [(method, path) for method, path, _ in seen] == [("POST", "/v2/users/user-one/messages")] * 2


@pytest.mark.asyncio
async def test_empty_text_atoms_still_take_the_row_fallback(button_receiver):
    _, instance, seen, _ = button_receiver
    route = instance.client.route_for("c2c", "user-one")
    await instance.client.send(route, MessageChain([Plain(""), ActionRow(buttons=[callback("fallback")])]).use_markdown(True))
    assert [body["markdown"]["content"] for _, _, body in seen] == ["fallback"]
    # Whitespace is content for the official adapter too, so no fallback is synthesized for it.
    with pytest.raises(RuntimeError) as blank:
        await instance.client.send(route, MessageChain([Plain(" "), ActionRow(buttons=[callback("spaced")])]).use_markdown(True))
    assert blank.value.code == "invalid_message" and len(seen) == 1


@pytest.mark.asyncio
async def test_row_action_timeout_reaches_the_host_callback_registry(button_receiver):
    _, instance, seen, _ = button_receiver
    route = instance.client.route_for("group", "group-one")
    unlimited = ActionRow(buttons=[callback("forever", {"n": 1})])
    expired = ActionRow(buttons=[callback("elapsed", None)], action_timeout=1e-6)
    await instance.client.send(route, MessageChain([unlimited, expired]).use_markdown(True))
    buttons = [button for row in seen[-1][2]["keyboard"]["content"]["rows"] for button in row["buttons"]]
    assert all(button["action"]["data"].startswith("astrbot:") for button in buttons)
    assert decode_button_callback(buttons[0]["action"]["data"]) == ("forever", {"n": 1})
    with pytest.raises(ValueError):
        decode_button_callback(buttons[1]["action"]["data"])
    # The token identity carries the deadline, so routing can still explain the expiry.
    assert decode_button_callback(buttons[1]["action"]["data"], allow_expired=True) == ("elapsed", None)


@pytest.mark.asyncio
async def test_portable_rows_reject_bad_shapes_without_sending(button_receiver):
    _, instance, seen, _ = button_receiver
    group = instance.client.route_for("group", "group-one")
    card = {"msg_type": 2, "markdown": {"content": "x"}, "keyboard": {"id": "qq-template"}}
    too_long = "https://example.test/" + "中" * 400
    cases = [
        (group, MessageChain([callback("bare")]).use_markdown(True), "invalid_message"),
        (group, MessageChain([ActionRow(buttons=[callback(f"r{index}")]) for index in range(6)]).use_markdown(True),
         "invalid_message"),
        (group, MessageChain([ActionRow(buttons=[callback(f"b{index}") for index in range(6)])]).use_markdown(True),
         "invalid_message"),
        (group, MessageChain([ActionRow(buttons=[callback("same"), callback("same")])]).use_markdown(True), "invalid_message"),
        (group, MessageChain([ActionRow(buttons=[jump("wide", too_long)])]).use_markdown(True), "invalid_message"),
        (group, MessageChain([Json(card), ActionRow(buttons=[callback("card-row")])]), "unsupported"),
        (group, MessageChain([ActionRow(buttons=[callback("plain")])]).use_markdown(False), "unsupported"),
        (instance.client.route_for("channel", "channel-one"), MessageChain([ActionRow(buttons=[callback("chan")])]).use_markdown(True),
         "unsupported"),
        (instance.client.route_for("dm", "guild-one"), MessageChain([ActionRow(buttons=[callback("dm")])]).use_markdown(True),
         "unsupported"),
    ]
    for route, chain, code in cases:
        with pytest.raises(RuntimeError) as error:
            await instance.client.send(route, chain)
        assert error.value.code == code
    assert not seen


@pytest.mark.asyncio
async def test_portable_button_send_binds_operation_and_never_replays(button_receiver):
    owner, instance, seen, modes = button_receiver
    route = instance.client.route_for("group", "group-one")
    chain = MessageChain([ActionRow(buttons=[callback("retry")])]).use_markdown(True)
    first = await instance.client.send(route, chain, operation_id="portable-op")
    retained = await instance.client.send(route, chain, operation_id="portable-op")
    assert retained["message_id"] == first["message_id"] and len(seen) == 1
    modes.append("500")
    with pytest.raises(RuntimeError) as error:
        await instance.client.send(route, chain, operation_id="portable-fail")
    assert error.value.phase == "result_unknown" and len(seen) == 2
    assert owner.messages.operation(instance.identity.robot, "portable-fail")["state"] == "unknown"
    with pytest.raises(RuntimeError) as error:
        await instance.client.send(route, chain, operation_id="portable-fail")
    assert error.value.code == "send_result_unknown" and len(seen) == 2
