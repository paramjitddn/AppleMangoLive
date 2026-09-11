from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class GitHubStatusWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (
            ROOT.parent / ".github" / "workflows" / "check-panthergit-status.yml"
        ).read_text(encoding="utf-8")

    def test_workflow_is_manual_and_uses_oidc(self):
        self.assertIn("name: Check PantherGit Status", self.workflow)
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("contents: read", self.workflow)
        self.assertIn("id-token: write", self.workflow)
        self.assertIn(
            "aws-actions/configure-aws-credentials@v6.2.4", self.workflow
        )
        self.assertNotIn("AWS_ACCESS_KEY_ID", self.workflow)

    def test_workflow_contains_no_mutating_runtime_operation(self):
        forbidden = (
            "ec2 start-instances",
            "ec2 stop-instances",
            "ec2 terminate-instances",
            "docker start",
            "docker stop",
            "docker restart",
            "docker rm",
            "docker compose",
            'requests.post(',
            'curl -X POST',
            '"/start"',
            '"/stop"',
        )
        lowered = self.workflow.lower()
        for operation in forbidden:
            self.assertNotIn(operation.lower(), lowered)

    def test_workflow_checks_infrastructure_container_api_and_feed(self):
        required = (
            "ec2 describe-instances",
            "ssm describe-instance-information",
            "ssm send-command",
            "ssm get-command-invocation",
            'container="panther-git-bot"',
            'get("/health")',
            'get("/status")',
            "docker inspect",
            "docker logs",
            "--since 90s",
            "TICK_FILE_AGE_SECONDS",
            "ENGINE HEARTBEAT",
            '"feed_entry=True" in heartbeat',
            '"health_reason=NONE" in heartbeat',
            "STREAM_PAPER",
            '"PAPER"',
        )
        for value in required:
            self.assertIn(value, self.workflow)

    def test_workflow_does_not_publish_runtime_data_as_an_artifact(self):
        self.assertNotIn("actions/upload-artifact", self.workflow)
        self.assertNotIn("actions/cache", self.workflow)

    def test_buffered_tick_file_age_is_not_a_hard_health_gate(self):
        self.assertIn(
            "buffered writes may lag",
            self.workflow,
        )
        self.assertNotIn(
            'failures.append(\n+                      f"tick capture is stale',
            self.workflow,
        )


if __name__ == "__main__":
    unittest.main()
