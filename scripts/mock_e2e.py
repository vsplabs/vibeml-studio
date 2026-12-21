"""Dry-run end-to-end smoke: signup -> upload -> audit/split -> plan -> job -> receipt.

Zero GPU spend: VIBEML_RUNNER=mock drives the real RemoteTrainingJob with a
FakeTransport. Usage:  python3 scripts/mock_e2e.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "model-train-agent"))

from tests.conftest import Client
from vibeml_hosted.app import make_server
from vibeml_hosted.config import ROOT, Config


def main() -> int:
    cfg = Config(
        host="127.0.0.1", port=0, db_path=ROOT / "data" / "smoke.db",
        data_dir=ROOT / "data" / "smoke-data", engine_path=ROOT.parent / "model-train-agent",
        secret_key="smoke-secret", runner_mode="mock", autostart_worker=True,
    )
    cfg.ensure_dirs()
    server = make_server(cfg)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(server.server_address[1])
    try:
        token = client.signup(f"smoke-{int(time.time())}@example.com")
        print("signed up, $5 starter granted")
        status, uploaded, _ = client.upload(token, n=20, goal="helpful support agent")
        assert status == 201, uploaded
        print(f"dataset audited: {uploaded['samples']} samples, split overlap="
              f"{uploaded['split'].get('group_overlap')}, plan={uploaded['plan']['gpu']} "
              f"~{uploaded['plan']['estimated_minutes']:.0f} min / {uploaded['plan']['estimated_cost_cents']}c")
        status, job, _ = client.request(
            "POST", "/api/jobs", {"dataset_id": uploaded["dataset_id"], "model_name": "smoke-model"}, token)
        assert status == 201, job
        job_id = job["job_id"]
        deadline = time.time() + 60
        while time.time() < deadline:
            _, data, _ = client.request("GET", f"/api/jobs/{job_id}", token=token)
            if data["job"]["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.5)
        final = data["job"]
        print(f"job {job_id}: {final['status']} markers={json.dumps(final['markers'])}")
        print(f"receipt: {json.dumps(final['receipt'])} metrics={final['metrics']}")
        _, artifacts, _ = client.request("GET", f"/api/jobs/{job_id}/artifacts", token=token)
        print(f"artifacts: {artifacts['artifacts']}")
        assert final["status"] == "succeeded" and "model.gguf" in artifacts["artifacts"]
        print("MOCK E2E OK (no GPU spend)")
        return 0
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
