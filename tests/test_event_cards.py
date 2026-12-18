import json
import os
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from test_device_awareness import isolated_env
from test_linkeemem import ScriptedLLM
from linkeemem.admin_data import evolution_database, memory_database
from linkeemem.engine.capabilities.memory.providers.migrations import ensure_library
from linkeemem.event_cards import host_request, queue, run
from linkeemem.evolution.validate import check_card


class EventCardTests(unittest.TestCase):
    def test_refuses_invented_amount_and_foreign_evidence_and_converts_relative_date(self):
        members = {"r1": {"text": "明天支付订单 JD7701 的 268 元", "occurred_at": 1735689600}}
        card = {"title": "订单付款", "summary": "2025-01-02支付订单JD7701，共268元。", "evidence": ["r1"]}
        self.assertTrue(check_card(card, members).ok)
        self.assertFalse(check_card({**card, "summary": "共1268元。"}, members).ok)
        self.assertFalse(check_card({**card, "evidence": ["r2"]}, members).ok)

    def test_card_batches_index_safe_terms_and_do_nothing_when_disabled(self):
        from linkeemem.engine.capabilities.memory.search_text import index_terms
        with isolated_env():
            path = ensure_library("shared")
            with closing(sqlite3.connect(path)) as db, db:
                # 兼容 P2.6 单独开发 P3 卡的工作树和 P3 迁移后真实表。
                db.execute("""CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,person TEXT,layer TEXT,project TEXT,
                       start_at REAL,end_at REAL,member_count INTEGER,card_status TEXT DEFAULT '',card_title TEXT,
                       card_summary TEXT,updated_at REAL,status TEXT DEFAULT 'active')""")
                db.execute("""CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY,source_type TEXT,occurred_at REAL,
                       created_at REAL,person TEXT,layer TEXT,project TEXT,text TEXT,data TEXT,anchors TEXT DEFAULT '[]',
                       content_key TEXT,terms TEXT,status TEXT DEFAULT 'active',expires_at REAL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS event_members(event_id TEXT,record_id TEXT,how TEXT,
                           confidence REAL,revoked_at REAL,revoke_reason TEXT,PRIMARY KEY(event_id,record_id))""")
                from linkeemem.event_cards import setup_card_index
                setup_card_index(db)
                for num in (1,2):
                    event_id = f"evt_{num}"
                    db.execute("""INSERT INTO events(id,person,layer,project,member_count,updated_at)
                                  VALUES (?,'alice','member','',2,1)""", (event_id,))
                    for j in range(2):
                        rid = f"rec_{num}{j}"
                        text = f"订单 JD770{num} 金额 268 元，第{j}次通知"
                        db.execute("""INSERT INTO records(id,source_type,occurred_at,created_at,person,layer,project,
                                                   text,data,content_key,terms)
                                      VALUES (?,'sms',?,1,'alice','member','',?,'{}',?,?)""",
                                   (rid,j+1,text,rid,index_terms(text)))
                        db.execute("INSERT INTO event_members(event_id,record_id,how) VALUES (?,?,'anchor')", (event_id,rid))
            fake = ScriptedLLM([json.dumps({"cards":[
                {"event":"e1","title":"到账回执","summary":"支付268元","evidence":["r1"]},
                {"event":"e2","title":"付款确认","summary":"支付5000元","evidence":["r3"]}]},ensure_ascii=False)])
            with patch.dict(os.environ, {"LINKEE_EVENT_CARDS":"0"}):
                self.assertEqual(run(fake), [])
                self.assertEqual(host_request([]), {})
                self.assertEqual(len(fake.replies), 1)
            with patch.dict(os.environ, {"LINKEE_EVENT_CARDS":"1"}):
                self.assertEqual(queue("shared"),2)
                self.assertEqual(queue("shared"),2)
                results = run(fake)
                self.assertCountEqual([r["status"] for r in results], ["done","rejected"])
                self.assertEqual(fake.replies, [])
                self.assertEqual(run(fake), [])
            with closing(sqlite3.connect(evolution_database())) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM dream_tasks").fetchone()[0],2)
                self.assertTrue(db.execute("SELECT last_error FROM dream_tasks WHERE status='rejected'").fetchone()[0])
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM records WHERE terms LIKE '%到账%'").fetchone()[0],1)
                db.execute("UPDATE events SET card_status='' WHERE card_status='ok'")
                self.assertEqual(db.execute("SELECT count(*) FROM records WHERE terms LIKE '%到账%'").fetchone()[0],0)
