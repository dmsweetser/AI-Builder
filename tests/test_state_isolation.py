"""Tests for project state isolation, status accuracy, and repo state.

Validates:
1. Job status reflects real-time in-memory repo state
2. Per-project state isolation (multiple projects don't interfere)
3. Project steps endpoint works correctly
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_engine.tools import get_registry, _reset_registry


class TestJobStatusAccuracy(unittest.TestCase):
    """Tests that project status reflects real-time engine state."""

    def setUp(self):
        from app import app
        self.app = app
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()

    def test_project_status_endpoint_includes_realtime_status(self):
        """The /api/projects/<pid>/status endpoint checks the running engines."""
        import inspect
        source = inspect.getsource(self.app.view_functions['api_project_status'])
        self.assertIn('_running_engines', source)
        self.assertIn('pending_tools', source)


class TestPerProjectStateIsolation(unittest.TestCase):
    """Tests for per-project state isolation."""

    def test_project_state_map_isolation(self):
        """Each project has its own state in _runningProjects."""
        # This is a frontend test, but we can validate the JS logic exists
        js_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "static", "site.js"
        )
        with open(js_path, 'r') as f:
            js_content = f.read()
        # Verify stateless UI: no per-project state maps (all state from backend)
        self.assertNotIn('_runningProjects', js_content)
        self.assertIn('fetchState', js_content)
        self.assertIn('initUI', js_content)

    def test_view_live_checks_status_json(self):
        """VIEW page checks project status for pending states."""
        js_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "templates", "view.html"
        )
        with open(js_path, 'r') as f:
            html_content = f.read()
        # Verify VIEW page polls project status endpoint
        self.assertIn('api/projects/', html_content)
        self.assertIn('pollView', html_content)
        self.assertIn('_viewPollInterval', html_content)


class TestRepoInHistory(unittest.TestCase):
    """Tests that project steps endpoint works correctly."""

    def setUp(self):
        _reset_registry()
        from app import app, PROJECTS_DIR
        self.app = app
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()
        self.tmpdir = tempfile.mkdtemp()
        self.project_id = "test-steps-project"
        self.project_dir = os.path.join(PROJECTS_DIR, self.project_id)
        os.makedirs(self.project_dir, exist_ok=True)
        self.output_dir = os.path.join(self.project_dir, "output")
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(os.path.join(self.project_dir, "tools", "active"), exist_ok=True)
        os.makedirs(os.path.join(self.project_dir, "tools", "pending"), exist_ok=True)
        with open(os.path.join(self.project_dir, "project.json"), 'w') as f:
            json.dump({
                "id": self.project_id,
                "name": "Test Steps Project",
                "rootDirectory": self.project_dir,
                "output_dir": self.output_dir,
                "disabled_tools": [],
            }, f)

    def tearDown(self):
        shutil.rmtree(self.project_dir, ignore_errors=True)
        _reset_registry()

    def test_project_steps_endpoint_returns_empty(self):
        """GET /api/projects/<pid>/steps returns empty when no steps exist."""
        resp = self.client.get(f'/api/projects/{self.project_id}/steps')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["count"], 0)
        self.assertEqual(data["steps"], [])

    def test_project_status_endpoint_returns_idle(self):
        """GET /api/projects/<pid>/status returns idle when not running."""
        resp = self.client.get(f'/api/projects/{self.project_id}/status')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn(data["status"], ["idle", "completed", "stopped", "error"])
        self.assertEqual(data["pid"], self.project_id)


if __name__ == '__main__':
    unittest.main()
