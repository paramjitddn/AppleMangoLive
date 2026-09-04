import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTANCE_ID = "i-0063b5f53f3925bb5"


class SessionManagerTunnelContractTests(unittest.TestCase):
    def test_launcher_targets_panther_instance_and_port_forwarding_document(self):
        launcher = (ROOT / "scripts" / "start_ssm_tunnel.ps1").read_text(
            encoding="utf-8"
        )

        self.assertIn(INSTANCE_ID, launcher)
        self.assertIn('AWS-StartPortForwardingSession', launcher)
        self.assertIn('[int]$RemotePort = 8000', launcher)
        self.assertIn('[int]$LocalPort = 8000', launcher)
        self.assertIn('describe-instance-information', launcher)
        self.assertIn('$pingStatus -ne "Online"', launcher)

    def test_user_policy_scopes_start_session_to_instance_and_document(self):
        policy = json.loads(
            (
                ROOT
                / "infrastructure"
                / "panther-session-manager-user-policy.json"
            ).read_text(encoding="utf-8")
        )
        statements = {item["Sid"]: item for item in policy["Statement"]}
        start = statements["StartPantherPortForwardingSession"]

        self.assertEqual("Allow", start["Effect"])
        self.assertEqual("ssm:StartSession", start["Action"])
        self.assertIn(
            f"arn:aws:ec2:ap-south-1:433673700955:instance/{INSTANCE_ID}",
            start["Resource"],
        )
        self.assertIn(
            "arn:aws:ssm:ap-south-1::document/AWS-StartPortForwardingSession",
            start["Resource"],
        )
        self.assertNotIn("*", start["Resource"])

    def test_admin_shell_is_scoped_to_panther_instance_and_default_document(self):
        policy = json.loads(
            (
                ROOT
                / "infrastructure"
                / "panther-session-manager-user-policy.json"
            ).read_text(encoding="utf-8")
        )
        statements = {item["Sid"]: item for item in policy["Statement"]}
        start = statements["StartPantherAdministrativeShellSession"]

        self.assertEqual("Allow", start["Effect"])
        self.assertEqual("ssm:StartSession", start["Action"])
        self.assertEqual(
            {
                f"arn:aws:ec2:ap-south-1:433673700955:instance/{INSTANCE_ID}",
                "arn:aws:ssm:ap-south-1:433673700955:document/SSM-SessionManagerRunShell",
            },
            set(start["Resource"]),
        )

    def test_admin_shell_launcher_uses_operator_profile_and_default_document(self):
        launcher = (ROOT / "scripts" / "start_ssm_admin_shell.ps1").read_text(
            encoding="utf-8"
        )

        self.assertIn(INSTANCE_ID, launcher)
        self.assertIn('[string]$Profile = "panther"', launcher)
        self.assertIn('SSM-SessionManagerRunShell', launcher)
        self.assertIn('describe-instance-information', launcher)
        self.assertIn('sudo -u ec2-user', launcher)

    def test_policy_limits_session_management_to_calling_identity(self):
        policy = json.loads(
            (
                ROOT
                / "infrastructure"
                / "panther-session-manager-user-policy.json"
            ).read_text(encoding="utf-8")
        )
        statements = {item["Sid"]: item for item in policy["Statement"]}

        for sid in ("OpenOwnSessionDataChannel", "ManageOwnSessions"):
            self.assertEqual(
                "arn:aws:ssm:ap-south-1:433673700955:session/${aws:userid}-*",
                statements[sid]["Resource"],
            )


if __name__ == "__main__":
    unittest.main()
