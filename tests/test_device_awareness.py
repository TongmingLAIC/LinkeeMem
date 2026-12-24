"""多端设备感知、历史旧数据兼容、团队隐私边界与知识图谱投影测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.auth import AccessGate, AccessStore, generate_keypair, sign_rs256
from linkeemem.device import (
    DeviceContext,
    current_device,
    parse_client_info,
    parse_headers_device,
    reset_registry_cache,
    resolve_device,
)
from linkeemem.evolution.config import Settings
from linkeemem.evolution.pipeline import EvolutionService
from linkeemem.evolution.store import EvolutionStore
from linkeemem.http_transport import HttpTransport
from linkeemem.memory_port import EnginePlane, SharedMemory
from linkeemem.server import Server

PERSONAL_TOKEN = "personal-token-0123456789abcdef"
ADMIN_TOKEN = "admin-token-0123456789abcdef"


class _ScriptedLLM:
    configured = True

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)

    def complete(self, prompt: str, *, max_tokens: int = 1500) -> str:
        del prompt, max_tokens
        return self._replies.pop(0)


@contextmanager
def isolated_env(extra: dict[str, str] | None = None):
    keys = (
        "LINKEE_DATA_ROOT",
        "SKILL_EVOLUTION_DATA_DIR",
        "LINKEE_PROFILE",
        "LINKEE_DEFAULT_PERSON",
        "LINKEE_TEAM_GRAPH_DEVICES",
        "LINKEE_DEVICE_ID",
        "LINKEE_DEVICE_TYPE",
        "LINKEE_DEVICE_NAME",
        "LINKEE_DEVICE_PLATFORM",
        "LINKEE_AUTH_PUBLIC_KEY",
        "LINKEE_AUTH_PUBLIC_KEY_FILE",
        "LINKEE_ADMIN_TOKEN",
        "LINKEE_MEMORY_EMBEDDING_PROVIDER",
        "LINKEE_LLM_BASE_URL",
        "LINKEE_LLM_API_KEY",
        "LINKEE_LLM_MODEL",
        "LINKEE_CORE",
    )
    previous = {k: os.environ.get(k) for k in keys}
    reset_registry_cache()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        for k in keys:
            os.environ.pop(k, None)
        os.environ["LINKEE_DATA_ROOT"] = str(root / "memory")
        os.environ["SKILL_EVOLUTION_DATA_DIR"] = str(root / "evolution")
        os.environ["LINKEE_PROFILE"] = "shared"
        os.environ["LINKEE_MEMORY_EMBEDDING_PROVIDER"] = "none"
        os.environ["LINKEE_CORE"] = "legacy"
        if extra:
            os.environ.update(extra)
        try:
            yield root
        finally:
            reset_registry_cache()
            for k, val in previous.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val


def make_server(root: Path, profile: str = "shared", llm=None) -> Server:
    plane = EnginePlane()
    memory = SharedMemory(plane, profile)
    settings = Settings(
        data_dir=root / "evolution",
        llm_base_url="http://llm" if llm else "",
        llm_api_key="key" if llm else "",
        llm_model="m" if llm else "",
        accumulate_rounds=1,
        history_threshold=0,  # 此夹具用单轮对话验证审批与权限。
    )
    if llm is None:
        from linkeemem.evolution.llm import ChatClient

        llm = ChatClient("", "", "")
    evolution = EvolutionService(EvolutionStore(root / "evolution"), memory, llm, settings)
    evolution.configure_dream({"idleSeconds": 0})
    return Server(evolution, memory, plane, profile)


def mcp_init(transport: HttpTransport, token: str, client_info: dict, headers: dict[str, str] | None = None) -> str:
    req_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        **(headers or {}),
    }
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": client_info,
            },
        }
    ).encode("utf-8")
    req_headers["Content-Length"] = str(len(body))
    res = transport.handle("POST", "/mcp", req_headers, body)
    assert res.status == 200, (res.status, res.body)
    session_id = res.headers.get("Mcp-Session-Id") or res.headers.get("mcp-session-id")
    assert session_id
    return session_id


def mcp_call(
    transport: HttpTransport,
    token: str,
    session_id: str,
    tool: str,
    arguments: dict,
    headers: dict[str, str] | None = None,
) -> dict:
    req_headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Mcp-Session-Id": session_id,
        **(headers or {}),
    }
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req_headers["Content-Length"] = str(len(body))
    res = transport.handle("POST", "/mcp", req_headers, body)
    assert res.status == 200, (res.status, res.body)
    payload = json.loads(res.body.decode("utf-8"))
    result = payload["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


def admin_get(transport: HttpTransport, token: str, path: str) -> dict:
    res = transport.handle("GET", path, {"Authorization": f"Bearer {token}"}, b"")
    assert res.status == 200, (res.status, res.body)
    return json.loads(res.body.decode("utf-8"))


class DeviceParsingTests(unittest.TestCase):
    def test_headers_decode_utf8_name_and_normalize_type(self):
        dev, agent = parse_headers_device(
            {
                "X-Linkee-Device-Id": "watch-s4",
                "X-Linkee-Device-Type": "SmartWatch",
                "X-Linkee-Device-Name": quote("林岚的手表"),
                "X-Linkee-Device-Platform": "vela",
                "X-Linkee-Agent": "XiaoAi",
            }
        )
        self.assertIsNotNone(dev)
        self.assertEqual((dev.id, dev.type, dev.name, dev.platform), ("watch-s4", "watch", "林岚的手表", "vela"))
        self.assertEqual(agent, "XiaoAi")

    def test_unknown_device_type_is_lenient(self):
        dev, _ = parse_headers_device({"X-Linkee-Device-Id": "glass-01", "X-Linkee-Device-Type": "smart-glasses"})
        self.assertIsNotNone(dev)
        self.assertEqual(dev.type, "unknown")

    def test_client_info_prefix_and_structured_and_plain(self):
        dev1, agent1 = parse_client_info({"name": "watch:小米手表S4/XiaoAi", "version": "1.0"})
        self.assertEqual((dev1.type, dev1.name, agent1), ("watch", "小米手表S4", "XiaoAi"))

        dev2, agent2 = parse_client_info({"name": "phone/XiaoAi"})
        self.assertEqual((dev2.type, agent2), ("phone", "XiaoAi"))

        dev3, agent3 = parse_client_info(
            {"name": "MyApp", "device": {"id": "pad-01", "type": "ipad", "name": "工作平板", "platform": "ipados"}}
        )
        self.assertEqual((dev3.id, dev3.type, dev3.name, dev3.platform, agent3), ("pad-01", "tablet", "工作平板", "ipados", "MyApp"))

        dev4, agent4 = parse_client_info({"name": "WorkBuddy", "version": "1.0"})
        self.assertIsNone(dev4)
        self.assertEqual(agent4, "WorkBuddy")

    def test_jwt_locked_device_cannot_be_spoofed_by_headers(self):
        from linkeemem.auth import AuthContext

        jwt_dev = DeviceContext(id="watch-jwt", type="watch", name="林岚手表", layer="member", verified=True, source="jwt")
        auth = AuthContext("alpha", "linlan", "member", "xiaoai-watch", frozenset({"*"}), "jti-1", device=jwt_dev)
        resolved, _ = resolve_device(
            auth=auth,
            headers={
                "X-Linkee-Device-Id": "spoofed-pc",
                "X-Linkee-Device-Type": "pc",
                "X-Linkee-Device-Platform": "vela",
            },
        )
        self.assertEqual((resolved.id, resolved.type, resolved.verified), ("watch-jwt", "watch", True))
        # 非身份字段缺失时允许补充
        self.assertEqual(resolved.platform, "vela")


class PersonalDeviceAwarenessTests(unittest.TestCase):
    def test_personal_multi_device_dedup_supersedes_recall_and_graph(self):
        with isolated_env({"LINKEE_DEFAULT_PERSON": "林岚"}) as root:
            server = make_server(root)
            transport = HttpTransport(server, PERSONAL_TOKEN)
            try:
                watch_headers = {
                    "X-Linkee-Device-Id": "watch-s4-01",
                    "X-Linkee-Device-Type": "watch",
                    "X-Linkee-Device-Name": quote("小米手表 S4"),
                    "X-Linkee-Device-Platform": "vela",
                }
                watch_sid = mcp_init(transport, PERSONAL_TOKEN, {"name": "XiaoAi", "version": "1.0"}, watch_headers)
                phone_sid = mcp_init(transport, PERSONAL_TOKEN, {"name": "phone:小米15/XiaoAi", "version": "1.0"})

                # 1. 手表写一条偏好
                w1 = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    watch_sid,
                    "memory_save",
                    {"content": "林岚晨跑习惯喝无糖美式", "kind": "preference"},
                    watch_headers,
                )
                self.assertEqual(w1["person"], "林岚")
                self.assertEqual(w1["device"]["id"], "watch-s4-01")
                self.assertEqual(w1["device"]["type"], "watch")

                # 2. 手机写完全相同的话 -> 同人跨端自动去重
                p_dup = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    phone_sid,
                    "memory_save",
                    {"content": "林岚晨跑习惯喝无糖美式。", "kind": "preference"},
                )
                self.assertTrue(p_dup.get("deduplicated"))
                self.assertEqual(p_dup["id"], w1["id"])

                # 3. 手机用 supersedes 替换手表写的偏好 -> 成功跨端更新
                p2 = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    phone_sid,
                    "memory_save",
                    {"content": "林岚晨跑改喝温盐水", "kind": "preference", "supersedes": w1["id"]},
                )
                self.assertEqual(p2["superseded"], w1["id"])
                self.assertEqual(p2["device"]["type"], "phone")

                # 4. 手表再记一条独立事实
                mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    watch_sid,
                    "memory_save",
                    {"content": "今天手表测得静息心率 58", "kind": "fact"},
                    watch_headers,
                )

                # 5. 按 deviceType 筛选召回，并验证返回 currentDevice 与每条的 device
                only_watch = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    phone_sid,
                    "memory_recall",
                    {"query": "心率 晨跑", "deviceType": "watch"},
                )
                self.assertEqual(only_watch["currentDevice"]["type"], "phone")
                self.assertEqual(only_watch["count"], 1)
                self.assertIn("心率", only_watch["results"][0]["content"])
                self.assertEqual(only_watch["results"][0]["device"]["id"], "watch-s4-01")

                # 6. device_list 返回两台设备
                listed = mcp_call(transport, PERSONAL_TOKEN, phone_sid, "device_list", {})
                self.assertEqual(listed["count"], 2)
                by_id = {d["id"]: d for d in listed["items"]}
                self.assertIn("watch-s4-01", by_id)
                self.assertEqual(by_id["watch-s4-01"]["type"], "watch")
                self.assertIn("XiaoAi", by_id["watch-s4-01"]["agents"])
                self.assertEqual(by_id["watch-s4-01"]["memoryCount"], 1)

                # 7. 个人模式知识图谱已自动投影 人-设备-智能体 三元组
                graph_path = root / "memory" / "storage" / "shared" / "graph.json"
                self.assertTrue(graph_path.exists())
                graph_doc = json.loads(graph_path.read_text(encoding="utf-8"))
                edges = {(e["src"], e["rel"], e["dst"]) for e in graph_doc["edges"]}
                self.assertIn(("person:林岚", "uses_device", "device:watch-s4-01"), edges)
                self.assertIn(("agent:XiaoAi", "runs_on", "device:watch-s4-01"), edges)
                self.assertIn(("person:林岚", "uses_agent", "agent:XiaoAi"), edges)

                # 8. 管理只读接口 /admin/devices 和 /admin/memories?device=...
                admin_devs = admin_get(transport, PERSONAL_TOKEN, "/admin/devices")
                self.assertEqual(len(admin_devs["items"]), 2)
                filtered_mems = admin_get(transport, PERSONAL_TOKEN, "/admin/memories?device=watch-s4-01")
                self.assertEqual(len(filtered_mems["items"]), 1)
                self.assertEqual(filtered_mems["items"][0]["device"]["id"], "watch-s4-01")
            finally:
                server.evolution.close()

    def test_legacy_personal_records_compatible_with_new_devices_and_migration(self):
        with isolated_env() as root:
            server = make_server(root)
            transport = HttpTransport(server, PERSONAL_TOKEN)
            try:
                # 1. 模拟旧客户端（无设备信息、未传 person）写入：person 被记成了旧客户端名 "OldWatch"
                old_saved = server.call_tool("memory_save", {"content": "旧记录：喜欢喝龙井茶", "kind": "preference"}, "OldWatch")
                self.assertEqual(old_saved["person"], "OldWatch")
                self.assertNotIn("device", old_saved)

                # 同时写一条明确指向他人的记录，确保不会被误判为遗留记录
                other_saved = server.call_tool(
                    "memory_save", {"content": "同事张三喜欢黑咖啡", "kind": "preference", "person": "张三"}, "OldWatch"
                )

                # 2. 新版手机接入（走统一归属人 owner）
                phone_headers = {
                    "X-Linkee-Device-Id": "phone-new",
                    "X-Linkee-Device-Type": "phone",
                    "X-Linkee-Device-Name": "NewPhone",
                }
                phone_sid = mcp_init(transport, PERSONAL_TOKEN, {"name": "XiaoAi", "version": "2.0"}, phone_headers)

                # 2a. 写与旧记录相同内容 -> 兼容去重命中旧记录
                dup = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    phone_sid,
                    "memory_save",
                    {"content": "旧记录：喜欢喝龙井茶", "kind": "preference"},
                    phone_headers,
                )
                self.assertTrue(dup.get("deduplicated"))
                self.assertEqual(dup["id"], old_saved["id"])

                # 2b. 按 device="OldWatch" 过滤召回 -> 兼容命中旧记录
                recalled_old = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    phone_sid,
                    "memory_recall",
                    {"query": "龙井茶", "device": "OldWatch"},
                    phone_headers,
                )
                self.assertEqual(recalled_old["count"], 1)
                self.assertEqual(recalled_old["results"][0]["id"], old_saved["id"])

                # 2c. 新手机用 supersedes 替换旧记录 -> 兼容成功并给出说明
                replaced = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    phone_sid,
                    "memory_save",
                    {"content": "现在改喝乌龙茶", "kind": "preference", "supersedes": old_saved["id"]},
                    phone_headers,
                )
                self.assertEqual(replaced["superseded"], old_saved["id"])
                self.assertIn("兼容替换", replaced.get("note", ""))

                # 2d. 明确归属“张三”的记录不能被无 person 跨人替换
                with self.assertRaises(ValueError):
                    server.call_tool(
                        "memory_save",
                        {"content": "改了", "kind": "preference", "supersedes": other_saved["id"], "device": {"id": "phone-new", "type": "phone"}},
                        "XiaoAi",
                    )

                # 3. 写入另一条遗留记录并测试 migrate_devices dry-run 与实际迁移
                legacy2 = server.call_tool("memory_save", {"content": "老电脑上的备忘录", "kind": "fact"}, "LegacyPC")
                sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
                from data_admin import migrate_devices

                preview = migrate_devices("shared", "林岚", dry_run=True)
                self.assertGreaterEqual(preview["matched"], 1)
                self.assertEqual(preview["migrated"], 0)
                self.assertIn("LegacyPC", preview["devices"])

                applied = migrate_devices("shared", "林岚", dry_run=False)
                self.assertGreaterEqual(applied["migrated"], 1)
                got = server.call_tool("memory_get", {"id": legacy2["id"]})
                self.assertEqual(got["item"]["person"], "林岚")
                self.assertEqual(got["item"]["device"]["id"], "LegacyPC")
            finally:
                server.evolution.close()


class TeamDevicePrivacyTests(unittest.TestCase):
    def test_team_mode_hides_member_devices_from_public_graph_and_other_members(self):
        with isolated_env() as root:
            private_key, _priv_pem, pub_pem = generate_keypair()
            os.environ["LINKEE_AUTH_PUBLIC_KEY"] = pub_pem
            os.environ["LINKEE_ADMIN_TOKEN"] = ADMIN_TOKEN
            gate = AccessGate(private_key.public_key(), ADMIN_TOKEN, AccessStore.open(root / "policy.json"))
            server = make_server(root, profile="alpha")
            transport = HttpTransport(server, "", gate=gate)
            now = int(time.time())

            def issue(person: str, role: str, client: str, device: dict | None = None) -> str:
                claims: dict = {
                    "sub": person,
                    "ws": "alpha",
                    "role": role,
                    "client": client,
                    "jti": uuid.uuid4().hex,
                    "iat": now,
                    "exp": now + 3600,
                }
                if device is not None:
                    claims["device"] = device
                return sign_rs256(private_key, claims)

            linlan_watch_jwt = issue(
                "linlan",
                "member",
                "xiaoai-watch",
                {"id": "watch-linlan", "type": "watch", "name": "林岚手表", "platform": "vela", "layer": "member"},
            )
            zhouzhou_jwt = issue("zhouzhou", "member", "keeco-phone")
            bot_jwt = issue(
                "meeting-bot",
                "team_bot",
                "room-screen",
                {"id": "room-screen-01", "type": "server", "name": "会议室大屏", "layer": "team"},
            )
            admin_jwt = issue("boss", "admin", "boss-pc", {"id": "boss-pc", "type": "pc", "name": "Boss电脑", "layer": "member"})

            try:
                # 林岚用 JWT 绑定的手表写个人记忆
                l_sid = mcp_init(transport, linlan_watch_jwt, {"name": "XiaoAi", "version": "1.0"})
                l_saved = mcp_call(
                    transport,
                    linlan_watch_jwt,
                    l_sid,
                    "memory_save",
                    {"content": "林岚周三约了牙医复查", "kind": "fact"},
                )
                self.assertEqual(l_saved["device"]["id"], "watch-linlan")
                self.assertTrue(l_saved["device"]["verified"])

                # 周舟用未绑定设备的 JWT + HTTP Header 报手机写个人记忆
                z_headers = {
                    "X-Linkee-Device-Id": "phone-zhouzhou",
                    "X-Linkee-Device-Type": "phone",
                    "X-Linkee-Device-Name": quote("周舟手机"),
                }
                z_sid = mcp_init(transport, zhouzhou_jwt, {"name": "KeeCo", "version": "1.0"}, z_headers)
                z_saved = mcp_call(
                    transport,
                    zhouzhou_jwt,
                    z_sid,
                    "memory_save",
                    {"content": "周舟准备周五发布版本", "kind": "fact"},
                    z_headers,
                )
                self.assertEqual(z_saved["device"]["id"], "phone-zhouzhou")
                self.assertFalse(z_saved["device"]["verified"])

                # 团队机器人接入（layer="team" 设备）
                b_sid = mcp_init(transport, bot_jwt, {"name": "RoomBot", "version": "1.0"})
                b_devs = mcp_call(transport, bot_jwt, b_sid, "device_list", {})
                self.assertEqual([d["id"] for d in b_devs["items"]], ["room-screen-01"])

                # 1. 隐私边界：林岚看不到周舟的手机，只能看到自己的手表和团队大屏
                l_devs = mcp_call(transport, linlan_watch_jwt, l_sid, "device_list", {})
                self.assertEqual({d["id"] for d in l_devs["items"]}, {"watch-linlan", "room-screen-01"})

                # 2. 隐私边界：周舟看不到林岚的手表，也召回不到林岚手表里的私密记忆
                z_devs = mcp_call(transport, zhouzhou_jwt, z_sid, "device_list", {}, z_headers)
                self.assertEqual({d["id"] for d in z_devs["items"]}, {"phone-zhouzhou", "room-screen-01"})
                z_recall = mcp_call(
                    transport,
                    zhouzhou_jwt,
                    z_sid,
                    "memory_recall",
                    {"query": "牙医", "device": "watch-linlan"},
                    z_headers,
                )
                self.assertEqual(z_recall["count"], 0)

                # 3. 管理员能看到全团队设备
                a_sid = mcp_init(transport, admin_jwt, {"name": "DSH", "version": "1.0"})
                a_devs = mcp_call(transport, admin_jwt, a_sid, "device_list", {})
                self.assertEqual(
                    {d["id"] for d in a_devs["items"]},
                    {"watch-linlan", "phone-zhouzhou", "room-screen-01", "boss-pc"},
                )

                # 4. 知识图谱隐私保护：团队公共 graph.json 里只有 layer="team" 的会议室大屏，没有成员私有设备
                graph_path = root / "memory" / "storage" / "alpha" / "graph.json"
                self.assertTrue(graph_path.exists())
                graph_doc = json.loads(graph_path.read_text(encoding="utf-8"))
                node_ids = {n["id"] for n in graph_doc["nodes"]}
                self.assertIn("device:room-screen-01", node_ids)
                self.assertNotIn("device:watch-linlan", node_ids)
                self.assertNotIn("device:phone-zhouzhou", node_ids)
                self.assertNotIn("device:boss-pc", node_ids)
            finally:
                server.evolution.close()


class EvolutionDevicePersistenceTests(unittest.TestCase):
    def test_background_dream_preserves_device_metadata(self):
        with isolated_env({"LINKEE_DEFAULT_PERSON": "林岚"}) as root:
            llm = _ScriptedLLM(
                [
                    '{"hasExperience": true, "reason": "有可复用步骤"}',
                    json.dumps(
                        {
                            "name": "watch-morning-routine",
                            "description": "晨间手表快捷提醒流程",
                            "shortcut": "晨间提醒",
                            "skillMd": "---\nname: watch-morning-routine\n---\n# 晨间提醒\n1. 查看天气\n2. 播报日程",
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            server = make_server(root, llm=llm)
            transport = HttpTransport(server, PERSONAL_TOKEN)
            try:
                watch_headers = {
                    "X-Linkee-Device-Id": "watch-s4-dream",
                    "X-Linkee-Device-Type": "watch",
                    "X-Linkee-Device-Name": "WatchS4",
                }
                sid = mcp_init(transport, PERSONAL_TOKEN, {"name": "XiaoAi", "version": "1.0"}, watch_headers)
                mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    sid,
                    "evolution_ingest",
                    {
                        "sessionKey": "morning-1",
                        "messages": [
                            {"role": "user", "content": "帮我按晨间流程播报天气和日程"},
                            {"role": "assistant", "content": "已查询天气并播报今日三场会议日程"},
                        ],
                    },
                    watch_headers,
                )
                server.evolution.dream_once()
                recalled = mcp_call(
                    transport,
                    PERSONAL_TOKEN,
                    sid,
                    "memory_recall",
                    {"query": "晨间流程", "device": "watch-s4-dream", "include": ["records"]},
                    watch_headers,
                )
                self.assertGreaterEqual(recalled["count"], 1)
                self.assertTrue(
                    any(hit.get("deviceId") == "watch-s4-dream" for hit in recalled["results"])
                )
            finally:
                server.evolution.close()


if __name__ == "__main__":
    unittest.main()
