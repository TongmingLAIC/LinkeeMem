import tempfile
import unittest
from pathlib import Path

from linkeemem.engine.capabilities.skills.service import build_skills_service
from linkeemem.engine.config import DataSettings
from test_hybrid_recall import FakeEmbedder


class SemanticSkillTests(unittest.IsolatedAsyncioTestCase):
    async def test_semantic_and_catalog_fallback(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            settings = DataSettings(_env_file=None)
            settings.data.base_dir = Path(tmp)
            settings.data.profile = "demo"
            root = settings.data.profile_skills_dir / "deploy"
            root.mkdir(parents=True)
            (root / "SKILL.md").write_text("---\nname: deploy\ndescription: 发布\n---\n发布步骤", encoding="utf8")
            catalog = build_skills_service(settings)
            self.assertEqual(await catalog.search("上线"), [])
            self.assertEqual((await catalog.search("发布"))[0]["name"], "deploy")
            semantic = build_skills_service(settings, embedding=FakeEmbedder())
            hits = await semantic.search("上线")
            self.assertEqual(hits[0]["name"], "deploy")
            self.assertIn("score", hits[0])
            degraded = build_skills_service(settings, embedding=FakeEmbedder(fail=True))
            self.assertEqual((await degraded.search("发布"))[0]["name"], "deploy")
