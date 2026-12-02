"""Thread-safe in-memory repository for job run state.

Replaces file-based state (status.json, step NNN.json, steps.jsonl) with
an in-memory dict protected by a threading lock.  State survives only for
the lifetime of the process — it is NOT persisted across restarts.

Logging-only file writes (_persist_step) remain in the engine for
observability but are no longer the source of truth.
"""

from __future__ import annotations

import threading
import time
import copy
from typing import Any, Dict, List, Optional, Tuple


class JobState:
    """Mutable state for a single job run.

    Attributes:
        job_id:        Unique job identifier.
        project_id:    Parent project identifier.
        output_dir:    Output directory for this run.
        status:        One of: running, pending_approval, pending_user_input,
                        completed, stopped, error, max_steps_reached.
        step:          Current step count.
        timestamp:     Last update timestamp.
        error:         Error message (if status == "error").
        summary:       Final summary (if status == "completed").
        question:      Pending user-input question.
        step_history:  List of step entries for this run.
        pending_user_input: Dict with "question" key (when pending_user_input).
        pending_live_instruction: Pending live instruction string.
    """

    __slots__ = (
        "job_id", "project_id", "output_dir", "status", "step",
        "timestamp", "error", "summary", "question", "step_history",
        "pending_user_input", "pending_live_instruction",
    )

    def __init__(
        self,
        job_id: str,
        project_id: str = "",
        output_dir: str = "",
    ) -> None:
        self.job_id = job_id
        self.project_id = project_id
        self.output_dir = output_dir
        self.status: str = "running"
        self.step: int = 0
        self.timestamp: float = time.time()
        self.error: str = ""
        self.summary: str = ""
        self.question: str = ""
        self.step_history: List[Dict[str, Any]] = []
        self.pending_user_input: Optional[Dict[str, Any]] = None
        self.pending_live_instruction: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Return a serialisable snapshot of this state."""
        return {
            "job_id": self.job_id,
            "project_id": self.project_id,
            "output_dir": self.output_dir,
            "status": self.status,
            "step": self.step,
            "timestamp": self.timestamp,
            "error": self.error,
            "summary": self.summary,
            "question": self.question,
            "step_history": self.step_history,
            "pending_user_input": self.pending_user_input,
            "pending_live_instruction": self.pending_live_instruction,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "JobState":
        """Reconstruct from a serialised dict."""
        obj = cls(
            job_id=data["job_id"],
            project_id=data.get("project_id", ""),
            output_dir=data.get("output_dir", ""),
        )
        obj.status = data.get("status", "running")
        obj.step = data.get("step", 0)
        obj.timestamp = data.get("timestamp", time.time())
        obj.error = data.get("error", "")
        obj.summary = data.get("summary", "")
        obj.question = data.get("question", "")
        obj.step_history = data.get("step_history", [])
        obj.pending_user_input = data.get("pending_user_input")
        obj.pending_live_instruction = data.get("pending_live_instruction")
        return obj


class JobStateRepository:
    """Thread-safe in-memory repository for job run state.

    This is the single source of truth for the current status of every
    running/resumed/queued job.  All access is protected by a
    threading.RLock.

    Usage:
        repo = JobStateRepository()
        repo.create(job_id="abc", project_id="xyz", output_dir="/tmp/out")
        repo.set_status("abc", "completed", summary="Done")
        state = repo.get("abc")
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: Dict[str, JobState] = {}

    # ------------------------------------------------------------------
    # Create / destroy
    # ------------------------------------------------------------------

    def create(
        self,
        job_id: str,
        project_id: str = "",
        output_dir: str = "",
    ) -> JobState:
        """Create a new job entry.  Overwrites any existing entry."""
        with self._lock:
            state = JobState(job_id, project_id, output_dir)
            self._jobs[job_id] = state
            return state

    def delete(self, job_id: str) -> bool:
        """Remove a job entry.  Returns True if it existed."""
        with self._lock:
            return self._jobs.pop(job_id, None) is not None

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        """Return a *copy* of the state for the given job_id."""
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return None
            return copy.deepcopy(state.to_dict())

    def get_raw(self, job_id: str) -> Optional[JobState]:
        """Return the live JobState object (caller must not mutate)."""
        with self._lock:
            return self._jobs.get(job_id)

    def list_all(self) -> List[Dict[str, Any]]:
        """Return snapshots of all job states."""
        with self._lock:
            return [s.to_dict() for s in self._jobs.values()]

    def has(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._jobs

    def get_by_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        """Return the state dict for the first running job of a project."""
        with self._lock:
            for state in self._jobs.values():
                if state.project_id == project_id and state.status == "running":
                    return state.to_dict()
            return None

    # ------------------------------------------------------------------
    # Status / fields
    # ------------------------------------------------------------------

    def set_status(
        self,
        job_id: str,
        status: str,
        **extra: Any,
    ) -> None:
        """Update status and optional extra fields atomically."""
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.status = status
            state.timestamp = time.time()
            for k, v in extra.items():
                if hasattr(state, k):
                    setattr(state, k, v)

    def increment_step(self, job_id: str) -> int:
        """Increment step counter and return the new value."""
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return 0
            state.step += 1
            state.timestamp = time.time()
            return state.step

    def append_step(self, job_id: str, step_entry: Dict[str, Any]) -> None:
        """Append a step entry to this job's history."""
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.step_history.append(step_entry)

    def set_error(self, job_id: str, error: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.error = error
            state.timestamp = time.time()

    def set_summary(self, job_id: str, summary: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.summary = summary
            state.timestamp = time.time()

    def set_question(self, job_id: str, question: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.question = question
            state.timestamp = time.time()

    def set_pending_user_input(self, job_id: str, question: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.pending_user_input = {"question": question}
            state.timestamp = time.time()

    def clear_pending_user_input(self, job_id: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.pending_user_input = None
            state.timestamp = time.time()

    def consume_pending_user_input(self, job_id: str) -> Optional[str]:
        """Return the answer if present, then clear it.

        The answer is stored by tools in status.json — this method
        provides an in-memory equivalent for the repository path.
        """
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None or not state.pending_user_input:
                return None
            answer = state.pending_user_input.pop("answer", None)
            if not state.pending_user_input:
                state.pending_user_input = None
            return answer

    def set_pending_live_instruction(self, job_id: str, instruction: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            state.pending_live_instruction = instruction
            state.timestamp = time.time()

    def consume_pending_live_instruction(self, job_id: str) -> Optional[str]:
        """Return and clear the pending live instruction."""
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return None
            inst = state.pending_live_instruction
            state.pending_live_instruction = None
            return inst

    # ------------------------------------------------------------------
    # Bulk helpers for app.py migration
    # ------------------------------------------------------------------

    def get_status_for_job(self, job_id: str) -> Optional[str]:
        """Return just the status string, or None."""
        with self._lock:
            state = self._jobs.get(job_id)
            return state.status if state else None

    def get_running_job_ids(self) -> List[str]:
        with self._lock:
            return [s.job_id for s in self._jobs.values() if s.status == "running"]

    def get_running_for_project(self, project_id: str) -> Optional[str]:
        """Return job_id of the running job for a project, or None."""
        with self._lock:
            for state in self._jobs.values():
                if state.project_id == project_id and state.status == "running":
                    return state.job_id
            return None
