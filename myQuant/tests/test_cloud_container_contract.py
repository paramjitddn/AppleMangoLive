import asyncio
from pathlib import Path
import unittest

from myQuant.main import get_health, state


class CloudContainerContractTests(unittest.TestCase):
    def test_health_is_independent_of_trading_lifecycle(self) -> None:
        with state.lock:
            original_status = state.lifecycle_status
            original_running = state.is_running
            state.lifecycle_status = "stopped"
            state.is_running = False
        try:
            response = asyncio.run(get_health())
        finally:
            with state.lock:
                state.lifecycle_status = original_status
                state.is_running = original_running

        self.assertEqual(response["status"], "ok")
        self.assertEqual(response["service"], "panther-cloud")
        self.assertEqual(response["lifecycle_status"], "stopped")
        self.assertFalse(response["engine_running"])

    def test_compose_persists_data_and_artifact_spools(self) -> None:
        project_dir = Path(__file__).resolve().parents[1]
        compose = (project_dir / "compose.yaml").read_text(encoding="utf-8")

        self.assertIn("panther-data:/data", compose)
        self.assertIn("panther-artifacts:/exports", compose)
        self.assertIn("MYQUANT_CHECKPOINT_DIR: /data/checkpoints", compose)
        self.assertIn('"127.0.0.1:8000:8000"', compose)
        self.assertIn("restart: unless-stopped", compose)
        self.assertIn("stop_grace_period: 120s", compose)

    def test_image_healthcheck_uses_process_health_endpoint(self) -> None:
        project_dir = Path(__file__).resolve().parents[1]
        dockerfile = (project_dir / "Dockerfile").read_text(encoding="utf-8")

        self.assertIn("mkdir -p /data/checkpoints", dockerfile)
        self.assertIn("MYQUANT_CHECKPOINT_DIR=/data/checkpoints", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("http://127.0.0.1:8000/health", dockerfile)


if __name__ == "__main__":
    unittest.main()
