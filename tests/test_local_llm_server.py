#!/usr/bin/env python3
"""Tests for local_llm_server.py — validates all code paths without downloading models.

Tests:
  1. get_available_models / _find_model for all 5 models
  2. Per-model hyperparameters match shell-script values
  3. _is_gpu_backend() — macOS arm64, Linux CUDA, Linux CPU, Windows CUDA, Windows CPU
  4. _llamacpp_download_url() — every OS/arch/CUDA combo
  5. _build_server_args() — per-model args, GPU vs CPU flag, MTP presence/absence
  6. _server_binary_path() — finds binary in both bin/ and root
  7. _model_dir() — correct path construction
"""

import os
import sys
import unittest
from unittest import mock
from pathlib import Path

# Insert project root so we can import the module
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_engine import local_llm_server as srv


class TestAvailableModels(unittest.TestCase):
    """Model definitions are present and correct."""

    def test_all_models_present(self):
        models = srv.get_available_models()
        keys = [m["key"] for m in models]
        expected = ["ministral", "devstral", "gemma4", "gemma4_small", "gemma4_e2b"]
        self.assertEqual(keys, expected)

    def test_find_model(self):
        for m in srv.get_available_models():
            found = srv._find_model(m["key"])
            self.assertIsNotNone(found)
            self.assertEqual(found["key"], m["key"])

    def test_find_model_unknown(self):
        self.assertIsNone(srv._find_model("nonexistent"))

    def test_model_has_required_keys(self):
        required = ["key", "display", "name", "size", "file", "mmproj", "url",
                     "mmproj_url", "context", "cache_k", "cache_v",
                     "batch_size", "ubatch_size", "temp", "top_p", "top_k",
                     "mtp_file", "mtp_url"]
        for m in srv.get_available_models():
            for k in required:
                self.assertIn(k, m, f"Model {m['key']} missing key '{k}'")


class TestModelHyperparameters(unittest.TestCase):
    """Per-model hyperparameters match the shell-script lookup functions.

    Values verified against llama_server_linux.sh and llama_server_macOs.sh.
    """

    def _check_model(self, key, ctx, cache_k, cache_v, bs, ubs, temp, tp, tk, mtp):
        m = srv._find_model(key)
        self.assertIsNotNone(m, f"Model {key} not found")
        self.assertEqual(m["context"], ctx)
        self.assertEqual(m["cache_k"], cache_k)
        self.assertEqual(m["cache_v"], cache_v)
        self.assertEqual(m["batch_size"], bs)
        self.assertEqual(m["ubatch_size"], ubs)
        self.assertEqual(m["temp"], temp)
        self.assertEqual(m["top_p"], tp)
        self.assertEqual(m["top_k"], tk)
        self.assertEqual(m.get("mtp_file"), mtp)

    def test_ministral(self):
        self._check_model("ministral", 262144, "q8_0", "q8_0", 512, 512, 0.7, 0.8, 30, None)

    def test_devstral(self):
        self._check_model("devstral", 262144, "q8_0", "q8_0", 1024, 1024, 0.7, 0.85, 40, None)

    def test_gemma4(self):
        self._check_model("gemma4", 262144, "q8_0", "q8_0", 1024, 1024, 0.7, 0.9, 50,
                          "mtp-gemma-4-26B-A4B-it.gguf")

    def test_gemma4_small(self):
        self._check_model("gemma4_small", 131072, "q4_0", "q4_0", 256, 256, 0.7, 0.8, 25, None)

    def test_gemma4_e2b(self):
        self._check_model("gemma4_e2b", 131072, "q4_0", "q4_0", 256, 256, 1.0, 0.95, 64, None)


class TestGpuBackendDetection(unittest.TestCase):
    """_is_gpu_backend() returns correct value per platform."""

    def _mock_is_gpu(self, system, machine, has_nvidia_smi=True, nvidia_smi_ok=True):
        with mock.patch.object(srv.platform, 'system', return_value=system):
            with mock.patch.object(srv.platform, 'machine', return_value=machine):
                with mock.patch('shutil.which', return_value='/usr/bin/nvidia-smi' if has_nvidia_smi else None):
                    with mock.patch('subprocess.run') as mock_run:
                        if has_nvidia_smi:
                            mock_run.return_value = mock.Mock(
                                returncode=0,
                                stdout="530.0" if nvidia_smi_ok else "",
                            )
                        else:
                            mock_run.return_value = mock.Mock(returncode=1, stdout="")
                        result = srv._is_gpu_backend()
                        return result

    def test_macos_arm64_gpu(self):
        self.assertTrue(self._mock_is_gpu("Darwin", "arm64"))

    def test_macos_x86_64_cpu(self):
        # macOS x86_64 is NOT treated as GPU (only arm64 is Metal)
        self.assertFalse(self._mock_is_gpu("Darwin", "x86_64"))

    def test_linux_x86_64_cuda(self):
        self.assertTrue(self._mock_is_gpu("Linux", "x86_64"))

    def test_linux_aarch64_cuda(self):
        self.assertTrue(self._mock_is_gpu("Linux", "aarch64"))

    def test_linux_x86_64_cpu(self):
        self.assertFalse(self._mock_is_gpu("Linux", "x86_64", has_nvidia_smi=False))

    def test_linux_aarch64_cpu(self):
        self.assertFalse(self._mock_is_gpu("Linux", "aarch64", has_nvidia_smi=False))

    def test_windows_x86_64_cuda(self):
        self.assertTrue(self._mock_is_gpu("Windows", "AMD64"))

    def test_windows_x86_64_cpu(self):
        self.assertFalse(self._mock_is_gpu("Windows", "AMD64", has_nvidia_smi=False))


class TestLlamacppDownloadUrl(unittest.TestCase):
    """_llamacpp_download_url() returns correct URLs per platform/CUDA combo."""

    def _mock_download_url(self, system, machine, has_cuda=True, cuda_version=None):
        """Helper to mock the full platform detection chain."""
        with mock.patch.object(srv.platform, 'system', return_value=system):
            with mock.patch.object(srv.platform, 'machine', return_value=machine):
                with mock.patch('shutil.which', return_value='/usr/bin/nvidia-smi' if has_cuda else None):
                    with mock.patch('subprocess.run') as mock_run:
                        if has_cuda:
                            mock_run.return_value = mock.Mock(returncode=0, stdout="530.0")
                        else:
                            mock_run.return_value = mock.Mock(returncode=1, stdout="")
                        with mock.patch.object(srv, '_detect_cuda', return_value=has_cuda):
                            with mock.patch.object(srv, '_detect_cuda_version', return_value=cuda_version):
                                return srv._llamacpp_download_url()

    def test_macos_arm64(self):
        url, cudart = self._mock_download_url("Darwin", "arm64")
        self.assertIn("macos-arm64", url)
        self.assertIsNone(cudart)

    def test_linux_x86_64_cuda13(self):
        url, cudart = self._mock_download_url("Linux", "x86_64", has_cuda=True, cuda_version=13)
        self.assertIn("cuda-13.5", url)
        self.assertIsNotNone(cudart)
        self.assertIn("cuda-13.5", cudart)

    def test_linux_x86_64_cuda12(self):
        url, cudart = self._mock_download_url("Linux", "x86_64", has_cuda=True, cuda_version=12)
        self.assertIn("cuda-12.8", url)
        self.assertIsNotNone(cudart)

    def test_linux_x86_64_cpu(self):
        url, cudart = self._mock_download_url("Linux", "x86_64", has_cuda=False)
        self.assertIn("ubuntu-x64", url)
        self.assertIsNone(cudart)

    def test_linux_aarch64_cuda13(self):
        url, cudart = self._mock_download_url("Linux", "aarch64", has_cuda=True, cuda_version=13)
        self.assertIn("cuda-13.5-arm64", url)
        self.assertIsNotNone(cudart)

    def test_linux_aarch64_cpu(self):
        url, cudart = self._mock_download_url("Linux", "aarch64", has_cuda=False)
        self.assertIn("ubuntu-arm64", url)
        self.assertIsNone(cudart)

    def test_windows_cuda13(self):
        url, cudart = self._mock_download_url("Windows", "AMD64", has_cuda=True, cuda_version=13)
        self.assertIn("win-cuda-13.5-x64", url)
        self.assertIsNotNone(cudart)

    def test_windows_cuda12(self):
        url, cudart = self._mock_download_url("Windows", "AMD64", has_cuda=True, cuda_version=12)
        self.assertIn("win-cuda-12.4-x64", url)
        self.assertIsNotNone(cudart)

    def test_windows_cpu(self):
        url, cudart = self._mock_download_url("Windows", "AMD64", has_cuda=False)
        self.assertIn("win-cpu-x64", url)
        self.assertIsNone(cudart)


class TestServerArgs(unittest.TestCase):
    """_build_server_args produces correct command for each model/backend."""

    def _mock_args(self, model_key, has_gpu=True):
        """Build args with mocked environment."""
        with mock.patch.object(srv, '_server_binary_path', return_value="/fake/llama-server"):
            with mock.patch.object(srv, '_is_gpu_backend', return_value=has_gpu):
                with mock.patch('os.path.isfile', return_value=True):
                    args = srv._build_server_args(srv._find_model(model_key))
                    return args

    def _assert_contains(self, args, *expected_flags):
        args_str = " ".join(args)
        for flag in expected_flags:
            self.assertIn(flag, args_str, f"Expected '{flag}' in args")

    def _assert_not_contains(self, args, *unexpected_flags):
        args_str = " ".join(args)
        for flag in unexpected_flags:
            self.assertNotIn(flag, args_str, f"Unexpected '{flag}' in args")

    # --- GPU (Metal / CUDA) builds ---
    def test_ministral_gpu_args(self):
        args = self._mock_args("ministral", has_gpu=True)
        self._assert_contains(args, "-m", "/fake/llama-server", "--host", "0.0.0.0",
                              "--port", "8090", "--n-gpu-layers", "999",
                              "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
                              "--batch-size", "512", "--ubatch-size", "512",
                              "--temp", "0.7", "--top-p", "0.8", "--top-k", "30",
                              "--jinja", "--flash-attn", "on", "-c", "262144", "-n", "-1")

    def test_devstral_gpu_args(self):
        args = self._mock_args("devstral", has_gpu=True)
        self._assert_contains(args, "--batch-size", "1024", "--ubatch-size", "1024",
                              "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
                              "--n-gpu-layers", "999")

    def test_gemma4_gpu_args_with_mtp(self):
        args = self._mock_args("gemma4", has_gpu=True)
        self._assert_contains(args, "--spec-type", "draft-mtp",
                              "--spec-draft-model", "mtp-gemma-4-26B-A4B-it.gguf",
                              "--n-gpu-layers", "999")

    def test_gemma4_small_gpu_args(self):
        args = self._mock_args("gemma4_small", has_gpu=True)
        self._assert_contains(args, "-c", "131072", "--cache-type-k", "q4_0",
                              "--cache-type-v", "q4_0", "--batch-size", "256",
                              "--n-gpu-layers", "999")

    def test_gemma4_e2b_gpu_args(self):
        args = self._mock_args("gemma4_e2b", has_gpu=True)
        self._assert_contains(args, "--temp", "1.0", "--top-p", "0.95", "--top-k", "64",
                              "--n-gpu-layers", "999")

    # --- CPU builds (no --n-gpu-layers) ---
    def test_ministral_cpu_args(self):
        args = self._mock_args("ministral", has_gpu=False)
        self._assert_contains(args, "--cache-type-k", "q8_0", "-c", "262144")
        self._assert_not_contains(args, "--n-gpu-layers")

    def test_gemma4_cpu_args(self):
        args = self._mock_args("gemma4", has_gpu=False)
        # MTP should still be included (file existence is mocked True)
        self._assert_contains(args, "--spec-type", "draft-mtp")
        self._assert_not_contains(args, "--n-gpu-layers")

    def test_gemma4_small_cpu_args(self):
        args = self._mock_args("gemma4_small", has_gpu=False)
        self._assert_not_contains(args, "--n-gpu-layers")


class TestServerBinaryPath(unittest.TestCase):
    """_server_binary_path finds the binary in the right location."""

    def test_finds_binary_in_bin(self):
        with mock.patch.object(srv, '_get_base_dirs', return_value=("/fake/lc", "/fake/models")):
            with mock.patch('os.path.isfile', return_value=False):
                with mock.patch('os.access', return_value=True):
                    # Only bin/llama-server exists
                    def fake_isfile(path):
                        return path == "/fake/lc/bin/llama-server"
                    with mock.patch('os.path.isfile', side_effect=fake_isfile):
                        result = srv._server_binary_path()
                        self.assertEqual(result, "/fake/lc/bin/llama-server")

    def test_finds_binary_in_root(self):
        with mock.patch.object(srv, '_get_base_dirs', return_value=("/fake/lc", "/fake/models")):
            def fake_isfile(path):
                return path == "/fake/lc/llama-server"
            def fake_access(path, mode):
                return path == "/fake/lc/llama-server"
            with mock.patch('os.path.isfile', side_effect=fake_isfile):
                with mock.patch('os.access', side_effect=fake_access):
                    result = srv._server_binary_path()
                    self.assertEqual(result, "/fake/lc/llama-server")

    def test_returns_empty_when_missing(self):
        with mock.patch.object(srv, '_get_base_dirs', return_value=("/fake/lc", "/fake/models")):
            with mock.patch('os.path.isfile', return_value=False):
                result = srv._server_binary_path()
                self.assertEqual(result, "")


class TestModelDir(unittest.TestCase):
    """_model_dir constructs correct path."""

    def test_model_dir(self):
        with mock.patch.object(srv, '_get_base_dirs', return_value=("/fake/lc", "/fake/models")):
            m = srv._find_model("ministral")
            self.assertEqual(srv._model_dir(m), "/fake/models/Ministral-3-14B")

    def test_model_dir_gemma4(self):
        with mock.patch.object(srv, '_get_base_dirs', return_value=("/fake/lc", "/fake/models")):
            m = srv._find_model("gemma4")
            self.assertEqual(srv._model_dir(m), "/fake/models/Gemma-4-26B-A4B-it")


class TestServerLifecycle(unittest.TestCase):
    """LocalLLMServer.start() returns error when model unknown or binary missing."""

    def test_start_unknown_model(self):
        server = srv.LocalLLMServer()
        result = server.start("nonexistent")
        self.assertEqual(result["status"], "error")
        self.assertIn("Unknown model", result["message"])

    def test_start_no_binary(self):
        server = srv.LocalLLMServer()
        with mock.patch.object(srv, '_server_binary_path', return_value=""):
            with mock.patch.object(srv, '_install_llamacpp', return_value=False):
                result = server.start("ministral")
                self.assertEqual(result["status"], "error")
                self.assertIn("Failed to install", result["message"])

    def test_stop_not_running(self):
        server = srv.LocalLLMServer()
        result = server.stop()
        self.assertEqual(result["status"], "stopped")


if __name__ == "__main__":
    unittest.main(verbosity=2)
