"""Tests for the in-memory JobStateRepository and its integration with AgentEngine."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_engine.job_state import JobStateRepository, JobState
from agent_engine import get_job_state_repo, JobStateRepository as JSR


# ====================================================================
# JobStateRepository unit tests
# ====================================================================

class TestJobStateRepository(unittest.TestCase):
    """Tests for the in-memory JobStateRepository."""

    def setUp(self):
        # Reset the global singleton so each test gets a fresh repo
        import agent_engine as ae
        ae._job_state_repo = None

    def test_singleton_returns_same_instance(self):
        repo1 = get_job_state_repo()
        repo2 = get_job_state_repo()
        self.assertIs(repo1, repo2)

    def test_create_and_get(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1", project_id="p1", output_dir="/tmp/out")
        state = repo.get("j1")
        self.assertIsNotNone(state)
        self.assertEqual(state["job_id"], "j1")
        self.assertEqual(state["project_id"], "p1")
        self.assertEqual(state["output_dir"], "/tmp/out")
        self.assertEqual(state["status"], "running")

    def test_get_nonexistent_returns_none(self):
        repo = get_job_state_repo()
        self.assertIsNone(repo.get("nonexistent"))

    def test_delete(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        self.assertTrue(repo.delete("j1"))
        self.assertFalse(repo.delete("j1"))  # already gone
        self.assertIsNone(repo.get("j1"))

    def test_has(self):
        repo = get_job_state_repo()
        self.assertFalse(repo.has("j1"))
        repo.create(job_id="j1")
        self.assertTrue(repo.has("j1"))

    def test_set_status(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        repo.set_status("j1", "completed", summary="Done")
        state = repo.get("j1")
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["summary"], "Done")

    def test_increment_step(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        self.assertEqual(repo.increment_step("j1"), 1)
        self.assertEqual(repo.increment_step("j1"), 2)
        state = repo.get("j1")
        self.assertEqual(state["step"], 2)

    def test_append_step(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        repo.append_step("j1", {"tool": "list_directory", "step": 1})
        repo.append_step("j1", {"tool": "read_file", "step": 2})
        state = repo.get("j1")
        self.assertEqual(len(state["step_history"]), 2)
        self.assertEqual(state["step_history"][0]["tool"], "list_directory")

    def test_pending_user_input(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        repo.set_pending_user_input("j1", "What is your name?")
        state = repo.get("j1")
        self.assertEqual(state["pending_user_input"]["question"], "What is your name?")
        # Consume it
        answer = repo.consume_pending_user_input("j1")
        self.assertIsNone(answer)  # no answer stored yet
        # Clear it
        repo.clear_pending_user_input("j1")
        state = repo.get("j1")
        self.assertIsNone(state["pending_user_input"])

    def test_pending_live_instruction(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        repo.set_pending_live_instruction("j1", "New instruction")
        inst = repo.consume_pending_live_instruction("j1")
        self.assertEqual(inst, "New instruction")
        # Should be consumed
        inst2 = repo.consume_pending_live_instruction("j1")
        self.assertIsNone(inst2)

    def test_list_all(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        repo.create(job_id="j2")
        all_states = repo.list_all()
        self.assertEqual(len(all_states), 2)
        job_ids = {s["job_id"] for s in all_states}
        self.assertEqual(job_ids, {"j1", "j2"})

    def test_get_running_job_ids(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        repo.create(job_id="j2")
        repo.set_status("j2", "completed")
        running = repo.get_running_job_ids()
        self.assertEqual(running, ["j1"])

    def test_get_running_for_project(self):
        repo = get_job_state_repo()
        repo.create(job_id="j1", project_id="p1")
        repo.create(job_id="j2", project_id="p1")
        repo.set_status("j2", "completed")
        job_id = repo.get_running_for_project("p1")
        self.assertEqual(job_id, "j1")
        # No running job for other project
        self.assertIsNone(repo.get_running_for_project("p99"))

    def test_thread_safety(self):
        """Multiple threads read/write the same repo concurrently."""
        repo = get_job_state_repo()
        n_threads = 10
        n_ops = 100
        errors = []

        def worker(tid):
            try:
                for i in range(n_ops):
                    jid = f"j_{tid}_{i}"
                    repo.create(job_id=jid, project_id=f"p_{tid}")
                    repo.set_status(jid, "running")
                    repo.increment_step(jid)
                    repo.append_step(jid, {"tool": f"tool_{i}"})
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Errors: {errors}")
        # Should have all jobs
        all_states = repo.list_all()
        self.assertEqual(len(all_states), n_threads * n_ops)

    def test_deep_copy_returns_independent_state(self):
        """repo.get() returns a copy that can be mutated without affecting the repo."""
        repo = get_job_state_repo()
        repo.create(job_id="j1")
        state1 = repo.get("j1")
        state1["status"] = "modified"
        state2 = repo.get("j1")
        self.assertEqual(state2["status"], "running")  # unchanged

    def test_job_state_to_dict_roundtrip(self):
        state = JobState("j1", "p1", "/tmp/out")
        state.status = "completed"
        state.step = 5
        state.summary = "Done"
        state.step_history.append({"tool": "list_directory"})
        d = state.to_dict()
        restored = JobState.from_dict(d)
        self.assertEqual(restored.job_id, "j1")
        self.assertEqual(restored.status, "completed")
        self.assertEqual(restored.step, 5)
        self.assertEqual(restored.summary, "Done")
        self.assertEqual(len(restored.step_history), 1)


# ====================================================================
# AgentEngine integration tests
# ====================================================================

class TestEngineUsesJobStateRepo(unittest.TestCase):
    """Tests that AgentEngine uses the JobStateRepository."""

    def setUp(self):
        import agent_engine as ae
        ae._job_state_repo = None

    def tearDown(self):
        import agent_engine as ae
        ae._job_state_repo = None

    def _make_engine(self, tmpdir, max_steps=3):
        from agent_engine.config import set_global_settings
        set_global_settings({
            "max_steps": str(max_steps),
            "max_context_tokens": "0",
            "max_tool_result_length": "10000",
        })
        return AgentEngine({
            "id": "test_proj",
            "rootDirectory": tmpdir,
            "instructions": "Test",
        }, output_dir=tmpdir)

    def test_engine_has_repo(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = self._make_engine(tmpdir)
            self.assertTrue(hasattr(engine, '_job_state_repo'))
            self.assertIsInstance(engine._job_state_repo, JobStateRepository)
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_engine_creates_repo_entry(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = self._make_engine(tmpdir)
            repo = get_job_state_repo()
            self.assertTrue(repo.has(engine.job_id))
            state = repo.get(engine.job_id)
            self.assertEqual(state["status"], "running")
            self.assertEqual(state["project_id"], "test_proj")
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_update_status_writes_to_repo(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = self._make_engine(tmpdir)
            engine._update_status("completed", summary="All done")
            repo = get_job_state_repo()
            state = repo.get(engine.job_id)
            self.assertEqual(state["status"], "completed")
            self.assertEqual(state["summary"], "All done")
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_update_status_includes_step_count(self):
        tmpdir = tempfile.mkdtemp()
        try:
            engine = self._make_engine(tmpdir)
            engine.step_count = 5
            engine._update_status("completed", summary="All done")
            repo = get_job_state_repo()
            state = repo.get(engine.job_id)
            self.assertEqual(state["status"], "completed")
            self.assertEqual(state["summary"], "All done")
            # step_count is also written via extra
            self.assertEqual(state["step"], 5)
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)


# Import AgentEngine for the integration tests
from agent_engine.engine import AgentEngine
from agent_engine import get_job_state_repo


if __name__ == '__main__':
    unittest.main()
