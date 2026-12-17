#!/usr/bin/env python3
"""End-to-end test of local_llm_server.start() with real models."""

import sys, logging, os, json, time, subprocess, signal

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)

sys.path.insert(0, "/Users/daniel/Files/source/repos/AI-Builder")
from agent_engine import local_llm_server as srv

# Kill any existing llama-server processes
subprocess.run(["pkill", "-f", "llama-server"], capture_output=True)
time.sleep(1)

import urllib.request, urllib.error


def health_check(port, timeout=5):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode()
            return resp.status, body[:300]
    except Exception as e:
        return None, str(e)


# ===========================================================================
# TEST 1: Direct llama-server invocation with gemma4_e2b
# ===========================================================================
print("=" * 70)
print("TEST 1: Direct llama-server with gemma4_e2b")
print("=" * 70)

server_bin = srv._server_binary_path()
model_file = "/Users/daniel/Files/source/repos/AI-Builder/aib_instance/models/Gemma-4-E2B-it/gemma-4-E2B-it-Q4_K_M.gguf"
mmproj_file = "/Users/daniel/Files/source/repos/AI-Builder/aib_instance/models/Gemma-4-E2B-it/mmproj-F16.gguf"

args = [
    server_bin,
    "-m", model_file,
    "--host", "0.0.0.0",
    "--port", "18888",
    "--jinja",
    "--flash-attn", "on",
    "-c", "131072",
    "-n", "-1",
    "--cache-type-k", "q4_0",
    "--cache-type-v", "q4_0",
    "--batch-size", "256",
    "--ubatch-size", "256",
    "--temp", "1.0",
    "--top-p", "0.95",
    "--top-k", "64",
    "--mmproj", mmproj_file,
    "--n-gpu-layers", "999",
]

print(f"Running with {len(args)} args...")
proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
time.sleep(4)
rc = proc.poll()
if rc is None:
    print("Server running after 4s")
    status, body = health_check(18888)
    print(f"  Health: status={status} body={body}")
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
else:
    print(f"Server exited after 4s with code {rc}")
    proc.wait()
    output = proc.stdout.read()
    for line in output.split("\n"):
        if line.strip() and any(kw in line.lower() for kw in ["error", "fail", "cannot", "abort", "segfault", "signal", "terminate"]):
            print(f"  ERROR: {line}")

# ===========================================================================
# TEST 2: start() with gemma4_e2b (cached)
# ===========================================================================
print("\n" + "=" * 70)
print("TEST 2: start() with gemma4_e2b")
print("=" * 70)

server = srv.LocalLLMServer()
result = server.start("gemma4_e2b")
print(f"start() result: {json.dumps(result)}")
print(f"Status: {server.status}")
print(f"Model: {server.model}")
print(f"Port: {server.port}")

time.sleep(5)

if server._process:
    rc = server._process.poll()
    print(f"Process alive: {rc is None}")
    if rc is not None:
        print(f"Process exited with code: {rc}")

status, body = health_check(server.port)
print(f"Health: status={status} body={body}")

server.stop()
print(f"Status after stop: {server.status}")

# ===========================================================================
# TEST 3: start() with gemma4_small (freshly downloaded)
# ===========================================================================
print("\n" + "=" * 70)
print("TEST 3: start() with gemma4_small")
print("=" * 70)

server2 = srv.LocalLLMServer()
result = server2.start("gemma4_small")
print(f"start() result: {json.dumps(result)}")
print(f"Status: {server2.status}")
print(f"Model: {server2.model}")

time.sleep(5)

if server2._process:
    rc = server2._process.poll()
    print(f"Process alive: {rc is None}")
    if rc is not None:
        print(f"Process exited with code: {rc}")

status, body = health_check(server2.port)
print(f"Health: status={status} body={body}")

server2.stop()
print(f"Status after stop: {server2.status}")

# ===========================================================================
# TEST 4: start() with gemma4 (has MTP)
# ===========================================================================
print("\n" + "=" * 70)
print("TEST 4: start() with gemma4 (has MTP)")
print("=" * 70)

m = srv._find_model("gemma4")
md = srv._model_dir(m)
mf = os.path.join(md, m["file"])
mtp = os.path.join(md, m["mtp_file"]) if m.get("mtp_file") else None
print(f"Model exists: {os.path.exists(mf)} ({os.path.getsize(mf)/(1024*1024):.1f}MB)" if os.path.exists(mf) else f"Model MISSING: {mf}")
if mtp:
    print(f"MTP exists: {os.path.exists(mtp)}")

args = srv._build_server_args(m)
print(f"Has --spec-type: {'--spec-type' in args}")
print(f"Has --spec-draft-model: {'--spec-draft-model' in args}")
print(f"Has --mmproj: {'--mmproj' in args}")

server3 = srv.LocalLLMServer()
result = server3.start("gemma4")
print(f"start() result: {json.dumps(result)}")

time.sleep(5)

if server3._process:
    rc = server3._process.poll()
    print(f"Process alive: {rc is None}")
    if rc is not None:
        print(f"Process exited with code: {rc}")

status, body = health_check(server3.port)
print(f"Health: status={status} body={body}")

server3.stop()
print(f"Status after stop: {server3.status}")

# ===========================================================================
# TEST 5: start() with ministral
# ===========================================================================
print("\n" + "=" * 70)
print("TEST 5: start() with ministral")
print("=" * 70)

m = srv._find_model("ministral")
md = srv._model_dir(m)
mf = os.path.join(md, m["file"])
print(f"Model exists: {os.path.exists(mf)} ({os.path.getsize(mf)/(1024*1024):.1f}MB)" if os.path.exists(mf) else f"Model MISSING: {mf}")

args = srv._build_server_args(m)
print(f"Has --n-gpu-layers: {'--n-gpu-layers' in args}")
print(f"Has --mmproj: {'--mmproj' in args}")
print(f"Has --spec-type: {'--spec-type' in args}")

server4 = srv.LocalLLMServer()
result = server4.start("ministral")
print(f"start() result: {json.dumps(result)}")

time.sleep(5)

if server4._process:
    rc = server4._process.poll()
    print(f"Process alive: {rc is None}")
    if rc is not None:
        print(f"Process exited with code: {rc}")

status, body = health_check(server4.port)
print(f"Health: status={status} body={body}")

server4.stop()
print(f"Status after stop: {server4.status}")

print("\n" + "=" * 70)
print("ALL TESTS COMPLETE")
print("=" * 70)
