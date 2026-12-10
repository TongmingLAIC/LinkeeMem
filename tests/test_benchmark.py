"""LongMemEval：隔离、标签隔离、实际工具、离线模型、续跑与安全清理。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from filelock import FileLock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from linkeemem.benchmark import data, models, runner, storage
from linkeemem.benchmark.cli import compare, download


def example(qid="example"):
    return {"question_id": qid, "question_type": "single-session-user", "question": "What is my preferred city?",
            "question_date": "2024/01/03 (Wed) 12:00", "answer": "GOLD-ONLY-ANSWER",
            "haystack_session_ids": ["s1", "s2"], "haystack_dates": ["2024/01/01 (Mon) 12:00", "2024/01/02 (Tue) 12:00"],
            "haystack_sessions": [[{"role": "user", "content": "My preferred city is Paris.", "has_answer": True},
                                    {"role": "assistant", "content": "Your preferred city is Paris."}],
                                   [{"role": "user", "content": "My favorite color is blue."}]], "answer_session_ids": ["s1"]}


class LocalModels(BaseHTTPRequestHandler):
    calls = []
    fail_judge = False

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, payload))
        if self.path == "/v1/embeddings":
            inputs = payload["input"]
            body = {"data": [{"index": i, "embedding": [1.0, 0.2, 0.3]} for i, _ in enumerate(inputs)]}
        else:
            judge = "Correct Answer:" in payload["messages"][-1]["content"]
            if not judge and self.server.block_answer:
                self.server.answer_entered.set()
                self.server.answer_release.wait(20)
                self.server.block_answer = False
            if judge and self.server.fail_judge:
                self.send_response(503)
                self.end_headers()
                return
            body = {"choices": [{"message": {"content": "yes" if judge else "Paris"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 2, "total_tokens": 22}}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args):
        pass


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.dataset = self.base / "dataset.json"
        storage.write(self.dataset, [example()])
        self.runs = self.base / "runs"

    def start_models(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModels)
        server.calls = []
        server.fail_judge = False
        server.block_answer = False
        server.answer_entered = threading.Event()
        server.answer_release = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"BENCH_TEST_KEY": "test-secret-do-not-persist", "NO_PROXY": "127.0.0.1,localhost"}).start()
        model = {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "model": "local-test", "api_key_env": "BENCH_TEST_KEY", "timeout": 5}
        return server, model

    def run_case(self, config=None, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return runner.run_benchmark(self.runs, self.dataset, config, **kwargs)

    def test_public_data_excludes_labels_and_preserves_roles_dates_long_turns(self):
        row = example()
        row["haystack_sessions"][0][0]["content"] = "x" * 9500
        public = data.public_case(row)
        serialized = json.dumps(public)
        for value in ("GOLD-ONLY-ANSWER", "has_answer", "answer_session_ids", "question_type"):
            self.assertNotIn(value, serialized)
        batches = data.batches(public)
        self.assertEqual("".join(item["content"] for item in batches[0]["messages"][:3]), "x" * 9500)
        self.assertTrue(all(len(item["content"]) <= 3800 for batch in batches for item in batch["messages"]))
        self.assertEqual(batches[0]["messages"][3]["role"], "assistant")
        self.assertEqual(data.date(row["question_date"]), "2024-01-03T12:00:00+00:00")
        row["haystack_sessions"][0] *= 60
        self.assertTrue(all(len(batch["messages"]) <= 100 for batch in data.batches(data.public_case(row))))

    def test_sampling_validation_and_abstention(self):
        rows = [example(str(i)) for i in range(12)] + [example("one_abs")]
        self.assertEqual([row["question_id"] for row in data.select(rows, 5, 17)], [row["question_id"] for row in data.select(rows, 5, 17)])
        self.assertIn("one_abs", [row["question_id"] for row in data.select(rows, 5, 17)])
        self.assertIsNone(data.retrieval_metrics(example("one_abs"), [])["evidence_session_coverage"])
        storage.write(self.dataset, [example(), example()])
        with self.assertRaises(ValueError):
            data.load(self.dataset)

    def test_repeated_official_session_ids_keep_both_dates_and_positions(self):
        row = example()
        row["haystack_session_ids"] = ["s1", "s1"]
        row["haystack_sessions"][1] = row["haystack_sessions"][0]
        storage.write(self.dataset, [row])
        data.load(self.dataset)
        batches = data.batches(data.public_case(row))
        first, second = [batch["sources"][0] for batch in batches]
        self.assertEqual([first["session_index"], second["session_index"]], [0, 1])
        self.assertNotEqual(first["date"], second["date"])
        hits = [{"id": "deduplicated", "content": "Paris", "sources": [first, second]}]
        context, _ = models.context(hits, row, 4000)
        self.assertIn(first["date"], context)
        self.assertIn(second["date"], context)
        self.assertEqual(data.retrieval_metrics(row, hits)["evidence_session_coverage"], 1)

    def test_real_keyword_run_isolated_and_success_cleans_only_workspace(self):
        daily = self.base / "daily"
        daily.mkdir()
        (daily / "sentinel").write_text("keep")
        with mock.patch.dict(os.environ, {"LINKEE_DATA_ROOT": str(daily), "SKILL_EVOLUTION_DATA_DIR": str(daily), "LINKEE_TIMING_FILE": str(daily / "timing.jsonl")}):
            run = self.run_case()
        manifest = storage.read(run / "manifest.json")
        self.assertEqual(manifest["status"], "completed")
        self.assertEqual(manifest["workspace"], "cleaned")
        self.assertFalse((run / "work").exists())
        self.assertEqual(list(daily.iterdir()), [daily / "sentinel"])
        summary = storage.read(run / "summary.json")
        self.assertEqual(summary["groups"]["all"]["evidence_session_coverage"], 1)
        self.assertIsNone(summary["groups"]["all"]["qa_accuracy"])
        result = storage.read(run / "results" / (runner.key("example") + ".json"))
        self.assertTrue(result["retrieval"]["trace_summary"]["calls"])
        self.assertTrue((run / "report.md").exists())
        self.assertEqual(storage.list_runs(self.runs)[0]["workspace"], "cleaned")

    def test_answer_judge_and_resume_do_not_repeat_finished_stages(self):
        server, model = self.start_models()
        config = {"answer": model, "judge": model}
        server.fail_judge = True
        run = self.run_case(config)
        self.assertEqual(storage.read(run / "manifest.json")["status"], "failed")
        self.assertTrue((run / "work").exists())
        answer_calls = [body for path, body in server.calls if path.endswith("chat/completions") and "Correct Answer:" not in body["messages"][-1]["content"]]
        self.assertEqual(len(answer_calls), 1)
        self.assertNotIn("GOLD-ONLY-ANSWER", json.dumps(answer_calls))
        self.assertTrue(any("GOLD-ONLY-ANSWER" in json.dumps(body) for _, body in server.calls))
        server.fail_judge = False
        with mock.patch.object(runner, "retrieve", side_effect=AssertionError("retrieval must be cached")):
            self.run_case(config, resume=run.name)
        self.assertEqual(len(server.calls), 3)
        self.assertEqual(storage.read(run / "summary.json")["groups"]["all"]["qa_accuracy"], 1)
        self.assertEqual(storage.read(run / "manifest.json")["model_calls_used"], 3)
        self.assertFalse((run / "work").exists())
        for path in run.rglob("*"):
            if path.is_file():
                self.assertNotIn("test-secret-do-not-persist", path.read_text())

    def test_hybrid_uses_local_embedding_and_has_isolated_vectors(self):
        server, model = self.start_models()
        run = self.run_case({"mode": "hybrid", "embedding": model}, keep_workspace=True)
        self.assertEqual(storage.read(run / "manifest.json")["status"], "completed")
        self.assertTrue(any(path == "/v1/embeddings" for path, _ in server.calls))
        self.assertTrue(list((run / "work").rglob("requests.sqlite3")))
        storage.clean(self.runs, run.name)
        self.assertFalse((run / "work").exists())
        self.assertTrue((run / "summary.json").exists())

    def test_failure_budget_retains_state_and_comparison_checks_protocol(self):
        _server, model = self.start_models()
        run = self.run_case({"answer": model, "model_call_budget": 0})
        self.assertEqual(storage.read(run / "manifest.json")["status"], "failed")
        self.assertEqual(storage.read(run / "summary.json")["model_calls_used"], 0)
        self.assertTrue((run / "work").exists())
        other = self.run_case({"top_k": 5})
        result = compare(self.runs, [run.name, other.name])
        self.assertFalse(result["comparable"])
        self.assertIn("top_k", result["mismatches"])
        with self.assertRaises(ValueError):
            self.run_case({"top_k": 8}, resume=run.name)

    def test_active_and_unowned_workspaces_are_never_cleaned(self):
        run = storage.create(self.runs, {})
        with FileLock(str(run / "run.lock"), timeout=0):
            with self.assertRaises(ValueError):
                storage.clean(self.runs, run.name)
            self.assertTrue(storage.list_runs(self.runs)[0]["active"])
        with FileLock(str(run / "worker.lock"), timeout=0):
            with self.assertRaises(ValueError):
                storage.clean(self.runs, run.name)
        storage.write(run / "work" / ".workspace.json", {"owner": "other"})
        with self.assertRaises(ValueError):
            storage.clean(self.runs, run.name)
        with self.assertRaises(ValueError):
            storage.clean(self.runs, "../daily")

    def test_links_and_modified_dataset_cannot_be_used_for_cleanup_or_resume(self):
        run = self.run_case(keep_workspace=True)
        target = self.base / "outside"
        target.mkdir()
        (target / "keep").write_text("safe")
        try:
            (run / "work" / "unexpected-link").symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(ValueError):
            storage.clean(self.runs, run.name)
        self.assertTrue((target / "keep").exists())
        storage.write(self.dataset, [example("different")])
        with self.assertRaises(ValueError):
            self.run_case(resume=run.name)

    def test_configuration_rejects_secrets_and_context_budget_is_exact(self):
        for config in ({"api_key": "secret"}, {"answer": {"model": "m", "api_key": "secret"}}, {"mode": "hybrid"}):
            with self.assertRaises(ValueError):
                models.validate(config)
        for url in ("https://user:secret@example.com/v1", "https://example.com/v1?key=secret"):
            with self.assertRaises(ValueError):
                models.endpoint(url)
        hits = [{"id": "one", "content": "a" * 20, "sources": [{"session_id": "s1"}]}] * 10
        text, used = models.context(hits, example(), 150)
        self.assertLessEqual(len(text), 150)
        self.assertLess(len(used), 10)

    def test_cli_help_does_not_load_service_settings(self):
        done = subprocess.run([sys.executable, str(ROOT / "scripts/run_benchmark.py"), "--help"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("download", done.stdout)
        self.assertIn("resume", done.stdout)

    def test_download_cache_pins_revision_checks_hash_and_is_separate_from_clean(self):
        revision = "a" * 40
        raw = json.dumps([example()]).encode()
        with mock.patch("urllib.request.urlopen", side_effect=lambda *_args, **_kwargs: io.BytesIO(raw)) as network:
            path = download(self.base / "cache", revision)
            self.assertEqual(data.load(path)[0]["question_id"], "example")
            self.assertEqual(network.call_count, 1)
            self.assertIn(revision, network.call_args.args[0])
            download(self.base / "cache", revision)
            self.assertEqual(network.call_count, 1)
            path.write_text("corrupt")
            download(self.base / "cache", revision)
            self.assertEqual(network.call_count, 2)
        run = self.run_case()
        storage.clean(self.runs, run.name)
        self.assertTrue(path.exists())

    def test_exhausted_budget_can_be_explicitly_increased_on_resume(self):
        server, model = self.start_models()
        run = self.run_case({"answer": model, "model_call_budget": 0})
        self.assertEqual(len(server.calls), 0)
        self.run_case(resume=run.name, model_call_budget=2)
        self.assertEqual(len(server.calls), 1)
        self.assertEqual(storage.read(run / "manifest.json")["status"], "completed")

    @unittest.skipIf(os.name == "nt", "POSIX termination semantics")
    def test_termination_preserves_checkpoints_and_resume_continues(self):
        # 阻塞在答题前；协调进程收到 SIGTERM 后必须释放锁并保留已检索的数据。
        server, model = self.start_models()
        server.block_answer = True
        config = self.base / "config.json"
        storage.write(config, {"answer": model})
        command = [sys.executable, str(ROOT / "scripts/run_benchmark.py"), "run", "--dataset", str(self.dataset), "--root", str(self.runs), "--config", str(config)]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(server.answer_entered.wait(20), "answer stage did not start")
            process.send_signal(signal.SIGTERM)
            output, error = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 130, error)
        finally:
            server.answer_release.set()
            if process.poll() is None:
                process.kill()
                process.communicate()
        interrupted = next(item for item in storage.list_runs(self.runs) if item["status"] == "interrupted")
        run = self.runs / interrupted["run_id"]
        self.assertTrue((run / "work").exists())
        self.assertFalse(interrupted["active"])
        with mock.patch.object(runner, "retrieve", side_effect=AssertionError("retrieval must not repeat")):
            self.run_case(resume=run.name)
        self.assertEqual(storage.read(run / "manifest.json")["status"], "completed")


if __name__ == "__main__":
    unittest.main()
