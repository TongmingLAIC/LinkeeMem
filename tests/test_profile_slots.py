"""画像槽位：同人同层同项目的同名槽位只留一条有效值，按本人 > 团队 > 全局解析。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import isolated_env  # noqa: E402
from test_linkeemem import IdleLLM  # noqa: E402

from linkeemem.evolution.config import Settings  # noqa: E402
from linkeemem.evolution.pipeline import EvolutionService  # noqa: E402
from linkeemem.evolution.store import EvolutionStore  # noqa: E402
from linkeemem.memory_port import CorePlane, SharedMemory  # noqa: E402
from linkeemem.server import Server  # noqa: E402


class ProfileSlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.enterContext(isolated_env({"LINKEE_CORE": "core"}))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        plane = CorePlane()
        memory = SharedMemory(plane, "shared")
        settings = Settings(
            data_dir=Path(self.tmp), llm_base_url="http://llm", llm_api_key="key", llm_model="m",
        )
        self.server = Server(EvolutionService(EvolutionStore(Path(self.tmp)), memory, IdleLLM(), settings),
                             memory, plane, "shared")
        self.addCleanup(self.server.evolution.close)

    def save(self, content: str, person: str, *, layer: str = "member", slot: str = "", **extra) -> dict:
        return self.server.call_tool("memory_save", {
            "content": content, "kind": "preference", "person": person, "layer": layer,
            "project": "望舒", **({"slotKey": slot} if slot else {}), **extra,
        })

    def slots(self, person: str) -> dict:
        return self.server.call_tool("memory_slots", {"person": person, "project": "望舒"})

    def test_new_value_in_same_slot_replaces_old_one(self) -> None:
        first = self.save("沟通风格偏简洁直接", "甲", slot="communication_style")
        second = self.save("沟通风格偏详细，多举例子", "甲", slot="communication_style")
        self.assertEqual(second.get("superseded"), first["id"])
        resolved = self.slots("甲")
        self.assertEqual(resolved["count"], 1)
        entry = resolved["slots"][0]
        self.assertEqual((entry["key"], entry["value"], entry["id"]),
                         ("communication_style", "沟通风格偏详细，多举例子", second["id"]))
        old = self.server.call_tool("memory_get", {"id": first["id"]})
        self.assertEqual(old["item"]["status"], "archived")

    def test_person_slot_overrides_team_default_without_leaking_to_others(self) -> None:
        self.save("默认用中文回复", "乙", layer="team", slot="language")
        self.save("默认用英文回复", "甲", slot="language")
        mine = self.slots("甲")["slots"][0]
        self.assertEqual((mine["value"], mine["layer"], mine["also"]), ("默认用英文回复", "member", 1))
        other = self.slots("乙")["slots"][0]
        self.assertEqual((other["value"], other["layer"]), ("默认用中文回复", "team"))
        # 甲的个人槽位不影响乙，也不改写团队层。
        self.assertEqual(self.slots("丙")["slots"][0]["value"], "默认用中文回复")

    def test_slot_key_is_normalized_and_non_slot_memories_are_ignored(self) -> None:
        self.save("喜欢先看结论", "甲", slot="  Communication Style ")
        self.save("没有槽位名的普通偏好", "甲")
        resolved = self.slots("甲")
        self.assertEqual([s["key"] for s in resolved["slots"]], ["communication_style"])

    def test_slots_only_include_visible_layers(self) -> None:
        self.save("团队默认周报用 Word", "乙", layer="team", slot="weekly_report_tool")
        self.save("甲的周报用 Markdown", "甲", slot="weekly_report_tool")
        keys = [s["id"] for s in self.slots("甲")["slots"]]
        self.assertEqual(len(keys), 1)
        # 团队默认对所有人可见；没有个人槽位的人拿到的是团队值。
        self.assertEqual(self.slots("丁")["slots"][0]["layer"], "team")


if __name__ == "__main__":
    unittest.main()
