"""An experience that passes review becomes a skill in the team's skill library, and goes away again when it is revised.

Approving an experience used to stop at moving it to the team layer: the README said a passed experience becomes a
skill, but nothing wrote one. And when the author revised a passed experience, the new version was written next to the
old one instead of in place of it, because a personal-layer record may not replace a team-layer one. Now approving
publishes a skill file, revising archives the old version and withdraws its skill, and the new version waits for review.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_device_awareness import ADMIN_TOKEN, admin_get, isolated_env, mcp_call, mcp_init  # noqa: E402
from test_linkeemem import LookupPlane, build  # noqa: E402
from test_materials import team  # noqa: E402
from test_model_failures import FlakyLLM  # noqa: E402

from linkeemem import admin_data, experience_skills  # noqa: E402
from linkeemem.memory_port import CrossLayerReplacement  # noqa: E402

SKILL_MD = "---\nname: deploy\ndescription: 何时想起它\nshortcut: 部署服务\n---\n# 部署\n先迁移再发布"
SKILL_FILE = (
    "---\n"
    "name: deploy-service\n"
    "version: \"1.0.0\"\n"
    "description: \"何时想起它\"\n"
    "keywords: [\"部署服务\"]\n"
    "experience_id: exp-1\n"
    "---\n\n"
    "# 部署\n先迁移再发布\n"
)
SUMMARY = '{"summary":"部署","userGoal":"部署服务","keyContext":"","toolUsage":[]}'
CREATE = '{"decision":"experience","action":"create","skillName":"deploy-service","confidence":0.9,"reason":"多步骤"}'
DRAFT = ('{"name":"deploy-service","description":"何时想起它","shortcut":"部署服务",'
         '"skillMd":"---\\nname: deploy-service\\n---\\n# 部署\\n先迁移再发布","scripts":[],"references":[]}')
REVISE = ('{"decision":"experience","action":"update","skillName":"deploy-service","targetId":"%s",'
          '"confidence":0.9,"reason":"步骤变了"}')
REVISED_DRAFT = ('{"name":"deploy-service","description":"部署新版","shortcut":"部署服务",'
                 '"skillMd":"---\\nname: deploy-service\\n---\\n# 部署\\n先检查端口，再迁移","scripts":[],"references":[]}')


def skills_of(data_root: Path, profile: str = "alpha") -> Path:
    """一个库的技能目录：<数据根>/data/profiles/<库>/skills。data_root 是 LINKEE_DATA_ROOT 指向的目录。"""
    return Path(data_root) / "data" / "profiles" / profile / "skills"


def write_skill(directory: Path, text: str) -> None:
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(text, encoding="utf-8")


class SkillFileTests(unittest.TestCase):
    """The files themselves, on a team's skill shelf."""

    def test_an_experience_is_written_as_a_skill_file_the_runtime_can_read(self):
        with isolated_env() as root:
            written = experience_skills.publish(
                "alpha", experience_id="exp-1", name="Deploy Service", description="", body=SKILL_MD,
            )
            self.assertEqual(written, {"published": True, "name": "deploy-service"})
            marker = skills_of(root / "memory") / "deploy-service" / "SKILL.md"
            self.assertEqual(marker.read_text(encoding="utf-8"), SKILL_FILE)
            # What skill_search and skill_get read out of it: the skill's own frontmatter, not the experience's.
            from linkeemem.engine.capabilities.skills.loader import load_skill

            manifest = load_skill(marker)
            self.assertEqual(
                (manifest.name, manifest.description, manifest.keywords, manifest.body),
                ("deploy-service", "何时想起它", ("部署服务",), "# 部署\n先迁移再发布"),
            )

    def test_the_description_and_keywords_come_from_the_experience_when_it_has_them(self):
        with isolated_env() as root:
            experience_skills.publish(
                "alpha", experience_id="exp-1", name="deploy-service",
                description="发布服务时用，用户会说“部署一下”", body="# 部署\n先迁移再发布",
            )
            text = (skills_of(root / "memory") / "deploy-service" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('description: "发布服务时用，用户会说“部署一下”"\nkeywords: []\nexperience_id: exp-1\n', text)
            self.assertTrue(text.endswith("---\n\n# 部署\n先迁移再发布\n"))

    def test_the_name_follows_the_experience_and_never_takes_anothers(self):
        with isolated_env() as root:
            write_skill(root / "memory" / ".claude" / "skills" / "code-review", "---\nname: code-review\n---\n评审")
            free = experience_skills.free_name
            self.assertEqual(free("alpha", experience_id="exp-1", wanted="deploy-service"), "deploy-service")
            # Nothing in the name to make a skill name from.
            self.assertEqual(free("alpha", experience_id="0123456789abcdef", wanted="部署服务"), "experience-01234567")
            # A built-in skill has the name.
            self.assertEqual(free("alpha", experience_id="exp-1", wanted="code-review"), "code-review-exp-1")
            # Another experience already published under it.
            experience_skills.publish("alpha", experience_id="exp-1", name="deploy-service", description="", body=SKILL_MD)
            self.assertEqual(free("alpha", experience_id="exp-2", wanted="Deploy Service"), "deploy-service-exp-2")
            # The same experience keeps the name it has.
            self.assertEqual(free("alpha", experience_id="exp-1", wanted="deploy-service"), "deploy-service")
            # A skill someone wrote by hand under that name.
            write_skill(skills_of(root / "memory") / "release-checklist", "---\nname: release-checklist\n---\n手写的")
            self.assertEqual(free("alpha", experience_id="exp-3", wanted="release-checklist"), "release-checklist-exp-3")

    def test_withdrawing_takes_down_only_the_skill_this_experience_wrote(self):
        with isolated_env() as root:
            experience_skills.publish("alpha", experience_id="exp-1", name="deploy-service", description="", body=SKILL_MD)
            write_skill(skills_of(root / "memory") / "release-checklist", "---\nname: release-checklist\n---\n手写的")
            unpublish = experience_skills.unpublish
            # A hand-written skill, another experience's skill, a name that is no skill name.
            self.assertFalse(unpublish("alpha", "release-checklist", experience_id="exp-1"))
            self.assertFalse(unpublish("alpha", "deploy-service", experience_id="exp-9"))
            self.assertFalse(unpublish("alpha", "../skills", experience_id="exp-1"))
            self.assertTrue((skills_of(root / "memory") / "release-checklist" / "SKILL.md").exists())
            self.assertTrue((skills_of(root / "memory") / "deploy-service" / "SKILL.md").exists())
            self.assertTrue(unpublish("alpha", "deploy-service", experience_id="exp-1"))
            self.assertFalse((skills_of(root / "memory") / "deploy-service").exists())
            self.assertFalse(unpublish("alpha", "deploy-service", experience_id="exp-1"))

    def test_writing_does_not_overwrite_a_skill_that_is_not_this_experiences(self):
        with isolated_env() as root:
            write_skill(skills_of(root / "memory") / "deploy-service", "手写的")
            with self.assertRaisesRegex(ValueError, "占用"):
                experience_skills.write_skill(
                    "alpha", "deploy-service", experience_id="exp-1", description="", body=SKILL_MD,
                )
            self.assertEqual((skills_of(root / "memory") / "deploy-service" / "SKILL.md").read_text(encoding="utf-8"), "手写的")

    def test_a_write_that_cannot_happen_is_reported_not_raised(self):
        with isolated_env() as root:
            blocked = skills_of(root / "memory")
            blocked.parent.mkdir(parents=True)
            blocked.write_text("这不是目录", encoding="utf-8")
            written = experience_skills.publish(
                "alpha", experience_id="exp-1", name="deploy-service", description="", body=SKILL_MD,
            )
            self.assertEqual((written["published"], "reason" in written), (False, True))


@contextmanager
def library(experiences: dict[str, tuple[str, dict]]):
    """A team library holding these experiences, each row the way the engine writes it."""
    with tempfile.TemporaryDirectory() as directory:
        previous = os.environ.get("LINKEE_DATA_ROOT")
        os.environ["LINKEE_DATA_ROOT"] = directory
        try:
            database = Path(directory) / "storage" / "alpha" / "memory.db"
            database.parent.mkdir(parents=True)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "CREATE TABLE memory_v2 (id TEXT PRIMARY KEY, kind TEXT, status TEXT, content TEXT, metadata TEXT, "
                    "layer TEXT, person TEXT, content_key TEXT, terms TEXT, archived_at REAL, "
                    "created_at REAL, updated_at REAL)"
                )
                for item_id, (content, metadata) in experiences.items():
                    connection.execute(
                        "INSERT INTO memory_v2 (id, kind, status, content, metadata, layer, person, created_at, updated_at) "
                        "VALUES (?, 'experience', 'active', ?, ?, ?, ?, 1, 1)",
                        (item_id, content, json.dumps(metadata, ensure_ascii=False),
                         metadata.get("layer", "member"), metadata.get("person", "")),
                    )
            yield database
        finally:
            if previous is None:
                os.environ.pop("LINKEE_DATA_ROOT", None)
            else:
                os.environ["LINKEE_DATA_ROOT"] = previous


def pending(person: str = "zhangsan", **extra) -> tuple[str, dict]:
    metadata = {"name": "deploy-service", "description": "何时想起它", "person": person, "status": "pending", "layer": "member"}
    metadata.update(extra)
    return SKILL_MD, metadata


class ApproveAndPublishTests(unittest.TestCase):
    def test_approving_publishes_the_experience_as_a_team_skill(self):
        with library({"exp-1": pending()}):
            approved = admin_data.approve_experience("alpha", "exp-1")
            self.assertEqual(approved, {
                "id": "exp-1", "status": "approved", "layer": "team",
                "skill": {"published": True, "name": "deploy-service"},
            })
            marker = admin_data.library_root() / "data" / "profiles" / "alpha" / "skills" / "deploy-service" / "SKILL.md"
            self.assertEqual(marker.read_text(encoding="utf-8"), SKILL_FILE)
            self.assertEqual(admin_data.get_experience("alpha", "exp-1")["skillName"], "deploy-service")
            # Approving again keeps the one skill under the same name.
            self.assertEqual(admin_data.approve_experience("alpha", "exp-1")["skill"]["name"], "deploy-service")
            self.assertEqual([path.name for path in marker.parent.parent.iterdir()], ["deploy-service"])

    def test_approving_without_the_skill(self):
        with library({"exp-1": pending()}):
            approved = admin_data.approve_experience("alpha", "exp-1", publish_skill=False)
            self.assertEqual(approved["skill"], {"published": False, "skipped": True})
            self.assertEqual((approved["status"], approved["layer"]), ("approved", "team"))
            self.assertFalse(skills_of(admin_data.library_root()).exists())
            self.assertEqual(admin_data.get_experience("alpha", "exp-1")["skillName"], "")

    def test_a_skill_that_cannot_be_written_does_not_fail_the_approval(self):
        with library({"exp-1": pending()}):
            blocked = skills_of(admin_data.library_root())
            blocked.parent.mkdir(parents=True)
            blocked.write_text("这不是目录", encoding="utf-8")
            approved = admin_data.approve_experience("alpha", "exp-1")
            self.assertEqual((approved["status"], approved["layer"]), ("approved", "team"))
            self.assertEqual((approved["skill"]["published"], "reason" in approved["skill"]), (False, True))
            # Nothing was written, so nothing claims that something was.
            shown = admin_data.get_experience("alpha", "exp-1")
            self.assertEqual((shown["status"], shown["skillName"]), ("approved", ""))

    def test_an_experience_whose_name_is_taken_is_published_under_a_name_of_its_own(self):
        with library({"exp-1": pending()}):
            write_skill(skills_of(admin_data.library_root()) / "deploy-service", "手写的")
            approved = admin_data.approve_experience("alpha", "exp-1")
            self.assertEqual(approved["skill"], {"published": True, "name": "deploy-service-exp-1"})
            self.assertEqual((skills_of(admin_data.library_root()) / "deploy-service" / "SKILL.md").read_text(
                encoding="utf-8"), "手写的")
            self.assertEqual(admin_data.get_experience("alpha", "exp-1")["skillName"], "deploy-service-exp-1")

    def test_the_skill_follows_an_approved_experience_that_is_archived_restored_or_deleted(self):
        with library({"exp-1": pending()}):
            admin_data.approve_experience("alpha", "exp-1")
            marker = skills_of(admin_data.library_root()) / "deploy-service" / "SKILL.md"
            admin_data.set_memory_status("alpha", "exp-1", "archived")
            self.assertFalse(marker.exists())
            admin_data.set_memory_status("alpha", "exp-1", "active")
            self.assertEqual(marker.read_text(encoding="utf-8"), SKILL_FILE)
            admin_data.delete_memory("alpha", "exp-1")
            self.assertFalse(marker.parent.exists())

    def test_the_drawer_sees_which_version_replaced_which(self):
        old = pending(skillName="deploy-service")
        old[1].update({"status": "approved", "layer": "team"})
        with library({"exp-1": old, "exp-2": pending(supersedes="exp-1")}) as database:
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("UPDATE memory_v2 SET status = 'archived' WHERE id = 'exp-1'")
            self.assertEqual(admin_data.get_experience("alpha", "exp-2")["supersedes"], "exp-1")
            retired = admin_data.get_experience("alpha", "exp-1")
            self.assertEqual((retired["recordStatus"], retired["replacedBy"], retired["skillName"]), ("archived", "exp-2", "deploy-service"))


class ReviewPlane(LookupPlane):
    """LookupPlane that also tells how an experience stands in review and which skill it published."""

    def lookup_memory(self, profile, item_id):
        found = super().lookup_memory(profile, item_id)
        if not found:
            return None
        metadata = next(item.get("metadata") or {} for item in self.saved if item["id"] == item_id)
        return {**found, "reviewStatus": str(metadata.get("status") or ""), "skillName": str(metadata.get("skillName") or "")}


class RevisionRuleTests(unittest.TestCase):
    """What happens in the library when a model revises an experience, without a real store in the way."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.plane = ReviewPlane()
        self.server, self.plane = build(self._tmp.name, FlakyLLM([]), rounds=1, plane=self.plane)

    def tearDown(self):
        self.server.evolution.close()
        self._tmp.cleanup()

    def commit(self, target: str = "") -> dict:
        draft = {"name": "deploy-service", "description": "部署", "skillMd": "---\nname: deploy-service\n---\n# 部署\n先迁移再发布"}
        return self.server.evolution._commit_experience(
            draft, session_key="s1", agent_id="WorkBuddy",
            payload={"action": "update" if target else "create", "targetId": target, "confidence": 0.9},
        )

    def item(self, item_id: str) -> dict:
        return self.server.call_tool("memory_get", {"id": item_id})["item"]

    def approve(self, item_id: str, skill: str = "deploy-service") -> None:
        metadata = self.plane.saved[[item["id"] for item in self.plane.saved].index(item_id)]["metadata"]
        metadata.update({"status": "approved", "layer": "team", "skillName": skill})

    def test_the_author_revising_a_passed_experience_replaces_it_and_withdraws_its_skill(self):
        with isolated_env() as root:
            first = self.commit("")
            self.approve(first["id"])
            experience_skills.publish("shared", experience_id=first["id"], name="deploy-service", description="", body="# 部署")
            marker = skills_of(root / "memory", "shared") / "deploy-service" / "SKILL.md"
            self.assertTrue(marker.exists())

            second = self.commit(first["id"])

            self.assertEqual(second["action"], "update")
            old, new = self.item(first["id"]), self.item(second["id"])
            # The old version is put away but can still be read by its id.
            self.assertEqual((old["status"], old["layer"]), ("archived", "team"))
            # The new version is the author's own and waits for review.
            self.assertEqual((new["status"], new["layer"], new["supersedes"]), ("active", "member", first["id"]))
            self.assertFalse(marker.exists())

    def test_another_members_passed_experience_is_left_as_it_was(self):
        with isolated_env() as root:
            first = self.commit("")
            self.approve(first["id"])
            self.plane.saved[0]["metadata"]["person"] = "李四"
            experience_skills.publish("shared", experience_id=first["id"], name="deploy-service", description="", body="# 部署")
            marker = skills_of(root / "memory", "shared") / "deploy-service" / "SKILL.md"

            second = self.commit(first["id"])

            # What this conversation worked out becomes the author's own new experience instead.
            self.assertEqual(second["action"], "create")
            self.assertEqual(self.item(first["id"])["status"], "active")
            self.assertEqual(self.item(second["id"]).get("supersedes", ""), "")
            self.assertTrue(marker.exists())

    def test_a_revision_that_would_cross_layers_for_no_good_reason_is_reported_not_duplicated(self):
        first = self.commit("")
        # The same person's experience in the team layer that was never passed.
        self.plane.saved[0]["metadata"]["layer"] = "team"
        with self.assertRaises(CrossLayerReplacement):
            self.commit(first["id"])
        self.assertEqual(len(self.plane.saved), 1)
        self.assertEqual(self.item(first["id"])["status"], "active")


class TeamFlowTests(unittest.TestCase):
    """The whole of it on a team server: settle, approve, search the skill, revise, approve again."""

    def test_an_approved_experience_becomes_a_team_skill_until_it_is_revised(self):
        with team([SUMMARY, CREATE, DRAFT]) as world:
            session = mcp_init(world.transport, world.member, {"name": "KeeCo", "version": "1.0"})

            def call(tool, arguments):
                return mcp_call(world.transport, world.member, session, tool, arguments)

            def approve(item_id, **extra):
                raw = json.dumps({"workspace": "alpha", "id": item_id, **extra}).encode("utf-8")
                response = world.transport.handle(
                    "POST",
                    "/admin/experiences/approve",
                    {"Authorization": f"Bearer {ADMIN_TOKEN}", "Content-Type": "application/json", "Content-Length": str(len(raw))},
                    raw,
                )
                self.assertEqual(response.status, 200, response.body)
                return json.loads(response.body)

            def search(query):
                read = call("operation_begin", {"mode": "read", "pin_workspace": False})["operation_id"]
                try:
                    return call("skill_search", {"operation_id": read, "query": query})
                finally:
                    call("operation_close", {"operation_id": read})

            marker = skills_of(world.root / "memory") / "deploy-service" / "SKILL.md"
            turns = [{"role": "user", "content": "帮我部署服务"}]

            # Nothing is published before the review.
            settled = call("evolution_run", {"sessionKey": "task-1", "messages": turns})
            first = settled["outcome"]["id"]
            self.assertEqual(search("部署")["results"], [])

            self.assertEqual(approve(first)["skill"], {"published": True, "name": "deploy-service"})
            found = search("部署")
            self.assertEqual([hit["name"] for hit in found["results"]], ["deploy-service"])
            read = call("operation_begin", {"mode": "read", "pin_workspace": False})["operation_id"]
            whole = call("skill_get", {"operation_id": read, "name": "deploy-service"})
            call("operation_close", {"operation_id": read})
            self.assertEqual(whole["body"], "# 部署\n先迁移再发布")

            # The author's next conversation works out a better procedure and names the experience to revise.
            world.server.evolution.llm.script = [SUMMARY, REVISE % first, REVISED_DRAFT]
            revised = call("evolution_run", {"sessionKey": "task-2", "messages": [{"role": "user", "content": "部署失败了"}]})
            second = revised["outcome"]["id"]
            self.assertEqual(revised["outcome"]["action"], "update")
            self.assertFalse(marker.exists())
            self.assertEqual(search("部署")["results"], [])
            old, new = admin_data.get_experience("alpha", first), admin_data.get_experience("alpha", second)
            self.assertEqual((old["recordStatus"], old["replacedBy"]), ("archived", second))
            self.assertEqual((new["status"], new["layer"], new["supersedes"]), ("pending", "member", first))

            # Once the new version passes, the skill is back with the new steps.
            self.assertEqual(approve(second)["skill"], {"published": True, "name": "deploy-service"})
            self.assertIn("先检查端口", marker.read_text(encoding="utf-8"))

            # The platform can pass an experience without making it a skill.
            world.server.evolution.llm.script = [SUMMARY, CREATE.replace("deploy-service", "release-service"), DRAFT.replace("deploy", "release")]
            third = call("evolution_run", {"sessionKey": "task-3", "messages": [{"role": "user", "content": "帮我发布服务"}]})["outcome"]["id"]
            self.assertEqual(approve(third, publishSkill=False)["skill"], {"published": False, "skipped": True})
            self.assertEqual([path.name for path in marker.parent.parent.iterdir()], ["deploy-service"])


if __name__ == "__main__":
    unittest.main()
