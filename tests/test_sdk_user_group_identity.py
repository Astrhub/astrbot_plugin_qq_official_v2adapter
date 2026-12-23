"""2026-11-16 chat observation fields, union group id, and OneBot translation."""
from types import SimpleNamespace

import pytest
from test_messaging_state import NOW, chat_payload

from v2.client import ClientState, V2Client
from v2.errors import V2Error
from v2.messaging.convert import convert_chat
from v2.models import InstanceKey, RobotKey
from v2.onebot_profiles import OneBotProfiles, official_member
from v2.protocol import RawEnvelope


def identity():
    return InstanceKey("p", RobotKey("app"))


def test_group_and_c2c_author_fields_enter_observation_without_rerouting():
    group = chat_payload("GROUP_MESSAGE_CREATE", sender="member-one", target="group-one")
    group["d"]["author"]["username"] = "QQ名"
    group["d"]["author"]["member_nickname"] = "群名片"
    group["d"]["author"]["avatar"] = "https://thirdqq.example/a.png"
    group["d"]["author"]["union_openid"] = "UNION-USER"
    group["d"]["union_group_openid"] = "UNION-GROUP"
    chat = convert_chat(identity(), RawEnvelope(group, NOW))
    assert chat.route.target == "group-one"
    assert chat.message.group_id == "group-one"
    assert chat.message.sender.nickname == "群名片"
    observed = chat.observations[0]
    assert observed["nickname"] == "群名片"
    assert observed["avatar_url"] == "https://thirdqq.example/a.png"
    assert observed["union_openid"] == "UNION-USER"

    c2c = chat_payload("C2C_MESSAGE_CREATE", sender="user-one", target="user-one")
    c2c["d"]["author"]["username"] = "单聊名"
    c2c["d"]["author"]["member_nickname"] = "应忽略"
    c2c["d"]["author"]["avatar"] = "https://thirdqq.example/b.png"
    private = convert_chat(identity(), RawEnvelope(c2c, NOW))
    assert private.message.sender.nickname == "单聊名"
    assert private.observations[0]["nickname"] == "单聊名"
    assert private.route.target == "user-one"


def test_onebot_member_projection_carries_union_without_numeric_qq():
    row = official_member("g", {"member_openid": "u", "username": "N", "member_role": "admin", "bot": False,
                               "union_openid": "UNION", "avatar": "https://a.test/x"})
    assert row["user_id"] == "u" and row["nickname"] == "N"
    assert row["_qq"]["union_openid"] == "UNION" and row["_qq"]["avatar"] == "https://a.test/x"
    assert "operator_id" not in row and type(row["user_id"]) is str


async def test_stranger_live_c2c_and_group_use_official_reads():
    key = identity()
    client = V2Client(key, state=ClientState(key))
    calls = []

    async def request(spec, *, before_send=None):
        if before_send:
            before_send()
        calls.append(spec.path)
        if spec.path.endswith("/info"):
            return SimpleNamespace(data={"username": "C2C", "avatar": "https://a.test/c.png",
                                         "allow_proactive_msg": True, "union_openid": "U1"})
        return SimpleNamespace(data={"member_openid": "001", "username": "群员", "member_role": "member",
                                     "bot": False, "union_openid": "U2"})

    client._state.http = SimpleNamespace(request=request)

    class Reads:
        async def get_group_member_info(self, group, member, *, guard=None):
            if guard:
                guard()
            return {"member_openid": member, "username": "群员", "member_role": "member", "bot": False,
                    "union_openid": "U2"}

    client._state.reads = Reads()
    compat = OneBotProfiles(client)
    c2c = await compat.stranger_live("peer", "user_openid", "c2c:peer")
    assert c2c["nickname"] == "C2C" and c2c["_qq"]["avatar"] == "https://a.test/c.png"
    assert c2c["_qq"]["union_openid"] == "U1" and c2c["_qq"]["allow_proactive_msg"] is True
    assert c2c["source"] == "official_query"
    with pytest.raises(V2Error) as mismatch:
        await compat.stranger_live("other", "user_openid", "c2c:peer")
    assert mismatch.value.code == "identity_mismatch"
    group = await compat.stranger_live("001", "member_openid", "group:g")
    assert group["nickname"] == "群员" and group["_qq"]["union_openid"] == "U2"
    assert group["scope"] == "group:g" and group["source"] == "official_query"
