"""经验正文按对话语言锁定，name 始终要求英文。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from linkeemem.evolution.prompts import skill_prompt


class SkillPromptLanguageTests(unittest.TestCase):
    def test_chinese_conversation_locks_prose_to_chinese(self):
        prompt = skill_prompt(title="部署", summary="先检查环境再发布", conversation="[user] 帮我把服务发布到生产")
        self.assertIn("写作语言：中文", prompt)
        self.assertIn("只有 name 使用英文 kebab-case", prompt)
        self.assertIn("还不能当作可直接使用的技能", prompt)

    def test_english_conversation_locks_prose_to_english(self):
        prompt = skill_prompt(
            title="deploy service",
            summary="check the environment before release",
            conversation="[user] deploy the service to production",
        )
        self.assertIn("写作语言：English", prompt)
        self.assertIn("只有 name 使用英文 kebab-case", prompt)

    def test_a_few_chinese_words_do_not_flip_an_english_record(self):
        conversation = "deploy the service " * 20 + "发布"
        prompt = skill_prompt(title="deploy", summary="release", conversation=conversation)
        self.assertIn("写作语言：English", prompt)

    def test_related_memories_and_old_experience_are_joint_input(self):
        prompt = skill_prompt(
            title="部署",
            summary="先检查环境再发布",
            conversation="[user] 这次还要先跑迁移",
            prior_memories="- [decision] mem-1: 发布前先跑迁移",
            prior_experience="# 部署\n先检查环境",
        )
        self.assertIn("一起作为输入", prompt)
        self.assertIn("发布前先跑迁移", prompt)
        self.assertIn("要修订的旧经验", prompt)
        self.assertIn("先检查环境", prompt)
