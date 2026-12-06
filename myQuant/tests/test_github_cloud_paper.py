from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from myQuant.live.github_cloud_paper import (
    build_cloud_paper_config,
    decode_snapshot,
    encode_snapshot,
    prepare_snapshot,
    start_cloud_paper,
)
from myQuant.utils.contract_snapshot import CONTRACT_SNAPSHOT_SCHEMA


ROOT = Path(__file__).resolve().parents[1]


class _MasterResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def sample_row():
    return {
        "token": "40672",
        "symbol": "NIFTY06OCT2622100PE",
        "name": "NIFTY",
        "expiry": "06OCT2026",
        "strike": "2210000.000000",
        "lotsize": "65",
        "instrumenttype": "OPTIDX",
        "exch_seg": "NFO",
        "tick_size": "5.000000",
    }


def sample_snapshot():
    row = sample_row()
    return {
        "schema_version": CONTRACT_SNAPSHOT_SCHEMA,
        "symbol": row["symbol"],
        "token": row["token"],
        "exchange": row["exch_seg"],
        "lot_size": 65,
        "tick_size": 0.05,
        "instrument_type": row["instrumenttype"],
        "expiry": row["expiry"],
        "master_as_of": datetime.now(timezone.utc).isoformat(),
        "source_row_sha256": "a" * 64,
    }


class GitHubContractPreparationTests(unittest.TestCase):
    @patch("myQuant.live.github_cloud_paper.datetime", wraps=datetime)
    @patch("myQuant.live.github_cloud_paper.requests.get")
    def test_prepare_resolves_and_validates_one_exact_contract(self, get, clock):
        clock.now.return_value = datetime(2026, 10, 1, tzinfo=timezone.utc)
        get.return_value = _MasterResponse([sample_row()])

        with patch("myQuant.utils.clock.now", return_value=clock.now.return_value):
            snapshot, mapping_key = prepare_snapshot("nifty06oct2622100pe")

        self.assertEqual(mapping_key, "NIFTY")
        self.assertEqual(snapshot["symbol"], "NIFTY06OCT2622100PE")
        self.assertEqual(snapshot["token"], "40672")
        self.assertEqual(snapshot["lot_size"], 65)
        self.assertEqual(snapshot["tick_size"], 0.05)
        self.assertEqual(len(snapshot["source_row_sha256"]), 64)
        get.assert_called_once()

    @patch("myQuant.live.github_cloud_paper.requests.get")
    def test_prepare_rejects_duplicate_symbol_rows(self, get):
        get.return_value = _MasterResponse([sample_row(), sample_row()])

        with self.assertRaisesRegex(ValueError, "found 2"):
            prepare_snapshot(sample_row()["symbol"])

    @patch("myQuant.live.github_cloud_paper.requests.get")
    def test_prepare_rejects_an_empty_master(self, get):
        get.return_value = _MasterResponse([])

        with self.assertRaisesRegex(ValueError, "non-empty JSON list"):
            prepare_snapshot(sample_row()["symbol"])

    @patch("myQuant.live.github_cloud_paper.requests.get")
    def test_prepare_rejects_an_expired_derivative(self, get):
        row = sample_row()
        row["expiry"] = "01JAN2000"
        get.return_value = _MasterResponse([row])

        with self.assertRaisesRegex(ValueError, "expired on 2000-01-01"):
            prepare_snapshot(row["symbol"])

    def test_snapshot_transport_round_trip(self):
        snapshot = sample_snapshot()

        encoded = encode_snapshot(snapshot)

        self.assertNotIn("=", encoded)
        self.assertEqual(decode_snapshot(encoded), snapshot)

    def test_cloud_config_is_paper_only_and_uses_snapshot_identity(self):
        config = build_cloud_paper_config(sample_snapshot())

        self.assertEqual(config["run_profile"], "STREAM_PAPER")
        self.assertEqual(config["execution"]["kind"], "PAPER")
        self.assertEqual(config["capital"]["kind"], "DUMMY")
        self.assertEqual(config["data_source"]["kind"], "BROKER_STREAM")
        self.assertEqual(config["instrument"]["instrument_type"], "NIFTY")
        self.assertEqual(config["instrument"]["lot_size"], 65)
        self.assertEqual(config["instrument_mappings"]["NIFTY"]["lot_size"], 65)
        self.assertTrue(config["session"]["auto_stop_enabled"])
        self.assertEqual(config["session"]["max_loss_per_day"], 500.0)

class GitHubCloudStartTests(unittest.TestCase):
    @patch("myQuant.live.github_cloud_paper._http_json")
    def test_same_paper_symbol_is_an_idempotent_success(self, request_json):
        request_json.side_effect = [
            {"status": "ok", "engine_running": True},
            {
                "status": "running",
                "params": {
                    "run_profile": "STREAM_PAPER",
                    "execution": {"kind": "PAPER"},
                    "instrument": {"symbol": sample_row()["symbol"]},
                },
                "cloud_run": {"run_id": "run-123"},
            },
        ]

        result = start_cloud_paper(sample_snapshot())

        self.assertEqual(result["result"], "already_running")
        self.assertEqual(result["run_id"], "run-123")
        self.assertEqual(request_json.call_count, 2)

    @patch("myQuant.live.github_cloud_paper._http_json")
    def test_different_active_session_is_not_replaced(self, request_json):
        request_json.side_effect = [
            {"status": "ok", "engine_running": True},
            {
                "status": "running",
                "params": {
                    "run_profile": "STREAM_PAPER",
                    "execution": {"kind": "PAPER"},
                    "instrument": {"symbol": "NIFTY06OCT2622200PE"},
                },
            },
        ]

        with self.assertRaisesRegex(RuntimeError, "different Panther session"):
            start_cloud_paper(sample_snapshot())


class GitHubWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (
            ROOT.parent / ".github" / "workflows" / "start-cloud-paper.yml"
        ).read_text(encoding="utf-8")
        cls.override = (ROOT / "compose.panthergit.yaml").read_text(
            encoding="utf-8"
        )
        cls.activation = (
            ROOT / "scripts" / "activate_panthergit.sh"
        ).read_text(encoding="utf-8")
        cls.trust_policy = json.loads(
            (
                ROOT
                / "infrastructure"
                / "panther-github-actions-trust-policy.json"
            ).read_text(encoding="utf-8")
        )
        cls.permissions = json.loads(
            (
                ROOT
                / "infrastructure"
                / "panther-github-actions-permissions.json"
            ).read_text(encoding="utf-8")
        )

    def test_workflow_is_manual_oidc_and_read_only(self):
        self.assertIn("workflow_dispatch:", self.workflow)
        self.assertIn("actions/checkout@v5.1.0", self.workflow)
        self.assertIn("actions/setup-python@v7.0.0", self.workflow)
        self.assertIn(
            "aws-actions/configure-aws-credentials@v6.2.4", self.workflow
        )
        self.assertIn("contents: read", self.workflow)
        self.assertIn("id-token: write", self.workflow)
        self.assertNotIn("AWS_ACCESS_KEY_ID", self.workflow)
        self.assertNotIn("actions/upload-artifact", self.workflow)

    def test_workflow_validates_before_starting_ec2(self):
        validation = self.workflow.index("Download master and validate contract")
        start_ec2 = self.workflow.index("Start EC2 if necessary")
        self.assertLess(validation, start_ec2)
        self.assertIn("validation_only", self.workflow)
        self.assertIn("cancel-in-progress: false", self.workflow)
        self.assertIn("for attempt in $(seq 1 120)", self.workflow)

    def test_panthergit_runtime_names_are_isolated(self):
        self.assertIn("container_name: panther-git-bot", self.override)
        self.assertIn("name: panther-git-data", self.override)
        self.assertIn("name: panther-git-artifacts", self.override)
        self.assertNotIn("ports:", self.override)

    def test_panthergit_is_a_read_only_shared_session_consumer(self):
        self.assertIn('MYQUANT_SHARED_SESSION_REQUIRED: "1"', self.override)
        self.assertIn(
            "MYQUANT_SESSION_FILE: /shared-session/session.json",
            self.override,
        )
        self.assertIn("smartapi-session:/shared-session:ro", self.override)
        self.assertIn("external: true", self.override)
        self.assertIn("SMARTAPI_SHARED_SESSION_VOLUME", self.override)

    def test_workflow_requires_neutral_smartapi_authority_file(self):
        self.assertIn("SMARTAPI_EC2_AUTH_ENV_FILE", self.workflow)
        self.assertIn("SMARTAPI_AUTH_ENV_FILE", self.workflow)
        self.assertIn(
            "Repository variable SMARTAPI_EC2_AUTH_ENV_FILE is required",
            self.workflow,
        )

    def test_activation_issues_once_and_fails_closed_while_active(self):
        self.assertIn('[[ ! -f "$auth_env_file" ]]', self.activation)
        self.assertIn(
            'readlink -f "$auth_env_file"',
            self.activation,
        )
        self.assertIn('docker volume create "$session_volume"', self.activation)
        self.assertIn("myQuant.live.shared_smartapi_session ensure", self.activation)
        self.assertIn("reuse_only=(--reuse-only)", self.activation)
        self.assertIn("container_uses_shared_session", self.activation)
        self.assertIn('mount.get("Name") == expected_volume', self.activation)
        self.assertIn('mount.get("RW") is False', self.activation)
        self.assertIn("refusing token issuance", self.activation)

        production_stop = self.activation.index(
            'docker stop --time 120 "$production_container"'
        )
        authority = self.activation.index(
            "python -m myQuant.live.shared_smartapi_session ensure"
        )
        self.assertLess(production_stop, authority)

    def test_activation_refuses_to_stop_an_active_production_engine(self):
        self.assertIn('current_engine="$(engine_running)"', self.activation)
        self.assertIn("Production Panther is actively trading", self.activation)
        self.assertIn('docker stop --time 120 "$production_container"', self.activation)
        self.assertNotIn("docker compose down", self.activation)
        self.assertNotIn("docker volume rm", self.activation)

    def test_activation_preflights_test_runtime_before_stopping_production(self):
        credential_check = self.activation.index('[[ ! -f "$credential_file" ]]')
        image_check = self.activation.index('docker image inspect "$test_image"')
        compose_check = self.activation.index("config --quiet")
        production_stop = self.activation.index(
            'docker stop --time 120 "$production_container"'
        )
        self.assertLess(credential_check, production_stop)
        self.assertLess(image_check, production_stop)
        self.assertLess(compose_check, production_stop)

    def test_oidc_trust_is_restricted_to_both_immutable_main_subjects(self):
        condition = self.trust_policy["Statement"][0]["Condition"][
            "StringEquals"
        ]
        self.assertCountEqual(
            condition["token.actions.githubusercontent.com:sub"],
            [
                "repo:paramjitddn@273244456/pantherGit@1363446602:ref:refs/heads/main",
                "repo:paramjitddn@273244456/Janus@1365700921:ref:refs/heads/main",
            ],
        )
        self.assertEqual(
            condition["token.actions.githubusercontent.com:aud"],
            "sts.amazonaws.com",
        )

    def test_aws_permissions_cannot_stop_or_terminate_ec2(self):
        actions = []
        for statement in self.permissions["Statement"]:
            raw = statement["Action"]
            actions.extend(raw if isinstance(raw, list) else [raw])
        self.assertIn("ec2:StartInstances", actions)
        self.assertIn("ssm:SendCommand", actions)
        self.assertNotIn("ec2:StopInstances", actions)
        self.assertNotIn("ec2:TerminateInstances", actions)
        self.assertNotIn("ec2:*", actions)
        self.assertNotIn("ssm:*", actions)


if __name__ == "__main__":
    unittest.main()
