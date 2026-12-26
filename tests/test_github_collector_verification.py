import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock

from scripts.github_collector_verification import (
    ConfigurationError,
    DIAGNOSTIC_KEYS,
    HOST,
    PROJECT,
    encrypt_latest_backup,
    run_verification,
    write_credential,
)


class GitHubCollectorVerificationTests(unittest.TestCase):
    def test_credential_is_private_and_pinned_to_expected_role(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "collector.json"
            write_credential(path, "car_analyzer_collector", "test-only-password")
            value = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            self.assertEqual(HOST, value["host"])
            self.assertEqual(5432, value["port"])
            self.assertEqual(f"car_analyzer_collector.{PROJECT}", value["user"])
            self.assertEqual("require", value["sslmode"])

    def test_wrapper_refuses_to_run_outside_github_actions(self):
        runner = Mock()
        with self.assertRaisesRegex(ConfigurationError, "only runs inside GitHub Actions"):
            run_verification("test-image", environ={}, runner=runner)
        runner.assert_not_called()

    def test_collection_requires_manual_dispatch_and_exact_confirmation(self):
        environ = {
            "GITHUB_ACTIONS": "true",
            "COLLECTOR_DB_PASSWORD": "collector-test-only",
            "BACKUP_DB_PASSWORD": "backup-test-only",
        }
        runner = Mock()
        with self.assertRaisesRegex(ConfigurationError, "COLLECT_ONCE"):
            run_verification("test-image", environ=environ, runner=runner, collect=True)
        runner.assert_not_called()

    def test_confirmed_collection_omits_verify_only(self):
        seen = {}

        def runner(command, *, env, check):
            seen.update(command=command, env=env, check=check)
            return SimpleNamespace(returncode=0)

        environ = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "COLLECTOR_SHADOW_CONFIRMATION": "COLLECT_ONCE",
            "COLLECTOR_DB_PASSWORD": "collector-test-only",
            "BACKUP_DB_PASSWORD": "backup-test-only",
            "PATH": os.environ.get("PATH", ""),
        }
        self.assertEqual(0, run_verification(
            "car-analyzer:test", environ=environ, runner=runner, collect=True))
        self.assertNotIn("--verify-only", seen["command"])
        self.assertNotIn("COLLECTOR_DB_PASSWORD", seen["env"])
        self.assertNotIn("BACKUP_DB_PASSWORD", seen["env"])

    def test_market_panel_flag_is_passed_only_with_collection(self):
        commands = []

        def runner(command, *, env, check):
            commands.append(command)
            return SimpleNamespace(returncode=0)

        environ = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "COLLECTOR_SHADOW_CONFIRMATION": "COLLECT_ONCE",
            "COLLECTOR_DB_PASSWORD": "collector-test-only",
            "BACKUP_DB_PASSWORD": "backup-test-only",
            "PATH": os.environ.get("PATH", ""),
        }
        run_verification("car-analyzer:test", environ=environ, runner=runner, collect=True)
        run_verification("car-analyzer:test", environ=environ, runner=runner, collect=True, market_panel=True)
        run_verification("car-analyzer:test", environ=environ, runner=runner, collect=False, market_panel=True)
        self.assertNotIn("--market-panel", commands[0])  # off by default
        self.assertIn("--market-panel", commands[1])
        self.assertNotIn("--market-panel", commands[2])  # verify-only never visits OLX
        self.assertIn("--verify-only", commands[2])

    def test_daily_workflow_may_collect_but_other_workflows_may_not(self):
        base = {
            "GITHUB_ACTIONS": "true",
            "COLLECTOR_DB_PASSWORD": "collector-test-only",
            "BACKUP_DB_PASSWORD": "backup-test-only",
            "COLLECTOR_RUN_MODE": "daily",
            "PATH": os.environ.get("PATH", ""),
        }
        daily_ref = "divljak/caranalyzer/.github/workflows/daily-collect.yml@refs/heads/main"
        for event, ref in [("pull_request", daily_ref), ("workflow_dispatch",
                           "divljak/caranalyzer/.github/workflows/collector-verify.yml@refs/heads/main")]:
            runner = Mock()
            with self.assertRaises(ConfigurationError):
                run_verification("test-image", environ={**base, "GITHUB_EVENT_NAME": event,
                                 "GITHUB_WORKFLOW_REF": ref}, runner=runner, collect=True)
            runner.assert_not_called()

        def runner(command, *, env, check):
            state = Path(command[command.index("--mount", command.index("--mount") + 1) + 1]
                         .split("src=", 1)[1].split(",", 1)[0])
            (state / "latest-direct-attempt.json").write_text(json.dumps({
                "exit_code": 1, "collection": {"status": "failed", "failures": [{"phase": "search", "page": 1}]},
                "before": {"path": "/state/x", "counts": {"car_listings": 7}, "checksums": {"a": "b"}},
            }))
            self.assertNotIn("--verify-only", command)
            return SimpleNamespace(returncode=1)

        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "diag" / "diagnostics.json"
            for event in ("workflow_dispatch", "schedule"):
                self.assertEqual(1, run_verification(
                    "test-image", environ={**base, "GITHUB_EVENT_NAME": event, "GITHUB_WORKFLOW_REF": daily_ref},
                    runner=runner, collect=True, diagnostics=out))
            summary = json.loads(out.read_text())
        self.assertEqual("search", summary["collection"]["failures"][0]["phase"])
        self.assertEqual({"car_listings": 7}, summary["before_counts"])
        self.assertNotIn("before", summary)  # no backup path or checksums in a public artifact

    def test_failed_collection_still_encrypts_completed_after_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recipient = root / "recipient.pub"
            recipient.write_text("ssh-ed25519 test-only\n", encoding="utf-8")
            output = root / "backup.age"
            calls = []

            def runner(command, *, env, check):
                calls.append(command)
                if command[0] == "docker":
                    state_mount = next(
                        command[index + 1] for index, value in enumerate(command)
                        if value == "--mount" and "dst=/state" in command[index + 1])
                    state = Path(state_mount.split(",")[1].removeprefix("src="))
                    (state / "supabase-canonical-20261105-after.json.gz").write_bytes(
                        b"test-only-snapshot")
                    return SimpleNamespace(returncode=1)
                Path(command[command.index("--output") + 1]).write_bytes(
                    b"encrypted-test-only")
                return SimpleNamespace(returncode=0)

            environ = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "COLLECTOR_SHADOW_CONFIRMATION": "COLLECT_ONCE",
                "COLLECTOR_DB_PASSWORD": "collector-test-only",
                "BACKUP_DB_PASSWORD": "backup-test-only",
            }
            self.assertEqual(1, run_verification(
                "car-analyzer:test", environ=environ, runner=runner,
                encrypted_backup=output, recipient_file=recipient, collect=True))
            self.assertTrue(output.is_file())
            self.assertEqual("docker", calls[0][0])
            self.assertEqual("age", calls[1][0])

    def test_verification_uses_files_and_does_not_forward_password_env(self):
        seen = {}

        def runner(command, *, env, check):
            seen.update(command=command, env=env, check=check)
            mounts = [command[index + 1] for index, value in enumerate(command) if value == "--mount"]
            secret_mount = next(value for value in mounts if "dst=/run/car-analyzer-secrets" in value)
            secret_dir = Path(secret_mount.split(",")[1].removeprefix("src="))
            self.assertTrue((secret_dir / "collector.json").is_file())
            self.assertTrue((secret_dir / "backup.json").is_file())
            return SimpleNamespace(returncode=0)

        environ = {
            "GITHUB_ACTIONS": "true",
            "COLLECTOR_DB_PASSWORD": "collector-test-only",
            "BACKUP_DB_PASSWORD": "backup-test-only",
            "PATH": os.environ.get("PATH", ""),
        }
        self.assertEqual(0, run_verification("car-analyzer:test", environ=environ, runner=runner))
        rendered = " ".join(seen["command"])
        self.assertIn("--verify-only", rendered)
        user_index = seen["command"].index("--user")
        self.assertEqual(f"{os.getuid()}:{os.getgid()}", seen["command"][user_index + 1])
        self.assertNotIn("collector-test-only", rendered)
        self.assertNotIn("backup-test-only", rendered)
        self.assertNotIn("COLLECTOR_DB_PASSWORD", seen["env"])
        self.assertNotIn("BACKUP_DB_PASSWORD", seen["env"])
        self.assertFalse(seen["check"])

    def test_verified_after_snapshot_is_encrypted_without_private_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir()
            snapshot = state / "supabase-canonical-20261105-after.json.gz"
            snapshot.write_bytes(b"test-only-snapshot")
            recipient = root / "recipient.pub"
            recipient.write_text("ssh-ed25519 test-only\n", encoding="utf-8")
            output = root / "backup.age"
            seen = {}

            def runner(command, *, env, check):
                seen.update(command=command, env=env, check=check)
                Path(command[command.index("--output") + 1]).write_bytes(b"encrypted-test-only")
                return SimpleNamespace(returncode=0)

            self.assertEqual(0, encrypt_latest_backup(
                state, output, recipient, environ={"PATH": "/test"}, runner=runner))
            self.assertEqual(0o600, output.stat().st_mode & 0o777)
            self.assertEqual("age", seen["command"][0])
            self.assertIn(str(recipient), seen["command"])
            self.assertIn(str(snapshot), seen["command"])
            self.assertFalse(seen["check"])

class DailyWorkflowPanelTests(unittest.TestCase):
    """The daily workflow turns the market panel on for the VPS dispatch and the schedule fallback."""

    text = (Path(__file__).resolve().parent.parent / ".github/workflows/daily-collect.yml").read_text()

    def test_panel_defaults_on_and_schedule_sets_it(self):
        block = self.text.split("      market_panel:", 1)[1].split("  schedule:", 1)[0]
        self.assertIn("default: true", block)
        self.assertIn("MARKET_PANEL: ${{ github.event_name == 'schedule' && 'true' || inputs.market_panel }}", self.text)

    def test_verify_mode_never_adds_the_panel_flag(self):
        self.assertIn('[[ "${MODE}" == "verify" || "${MARKET_PANEL}" != "true" ]] || collect_flag+=(--market-panel)', self.text)

    def test_timeout_covers_feed_plus_panel_and_health_limit_exceeds_it(self):
        from scripts.collector_health import ACTIONS_UNFINISHED
        minutes = int(self.text.split("timeout-minutes:", 1)[1].split()[0])
        self.assertGreaterEqual(minutes, 90)
        self.assertGreater(ACTIONS_UNFINISHED.total_seconds() / 60, minutes)


    def test_a_failing_collector_fails_the_job_and_only_successful_runs_close_the_day(self):
        # A failed panel makes the collector exit 1; nothing may swallow that or count the run as done.
        self.assertNotIn('continue-on-error', self.text)
        self.assertIn('--status success', self.text)
        self.assertIn("if: failure() && inputs.mode != 'verify'", self.text)


class BrandStockWrapperTests(unittest.TestCase):
    ENV = {'GITHUB_ACTIONS': 'true', 'COLLECTOR_DB_PASSWORD': 'x', 'BACKUP_DB_PASSWORD': 'y',
           'GITHUB_EVENT_NAME': 'schedule', 'COLLECTOR_RUN_MODE': 'brand-stock',
           'GITHUB_WORKFLOW_REF': 'divljak/caranalyzer/.github/workflows/brand-stock.yml@refs/heads/main'}

    def run_it(self, env=None, **kwargs):
        runner = Mock(return_value=SimpleNamespace(returncode=0))
        status = run_verification('img', environ={**self.ENV, **(env or {})}, runner=runner, **kwargs)
        return status, runner

    def test_brand_stock_workflow_may_collect_and_the_flag_reaches_the_container(self):
        status, runner = self.run_it(collect=True, brand_stock=True)
        self.assertEqual(0, status)
        command = runner.call_args.args[0]
        self.assertIn('--brand-stock', command)
        self.assertNotIn('--market-panel', command)
        self.assertNotIn('--verify-only', command)

    def test_other_workflows_cannot_start_it(self):
        daily = {'GITHUB_WORKFLOW_REF': 'divljak/caranalyzer/.github/workflows/daily-collect.yml@refs/heads/main',
                 'COLLECTOR_RUN_MODE': 'daily'}
        with self.assertRaises(ConfigurationError):
            self.run_it(daily, collect=True, brand_stock=True)
        with self.assertRaises(ConfigurationError):  # right workflow file, wrong run mode
            self.run_it({'COLLECTOR_RUN_MODE': 'daily'}, collect=True, brand_stock=True)
        with self.assertRaises(ConfigurationError):  # brand-stock mode from another file
            self.run_it({'GITHUB_WORKFLOW_REF': 'divljak/caranalyzer/.github/workflows/other.yml@refs/heads/main'},
                        collect=True, brand_stock=True)
        with self.assertRaises(ConfigurationError):  # without --collect
            self.run_it(brand_stock=True)
        with self.assertRaises(ConfigurationError):  # never combined with the panel
            self.run_it(collect=True, brand_stock=True, market_panel=True)

    def test_diagnostics_keep_the_brand_summary(self):
        self.assertIn('brand_stock', DIAGNOSTIC_KEYS)


class BrandStockWorkflowTests(unittest.TestCase):
    text = (Path(__file__).resolve().parent.parent / '.github/workflows/brand-stock.yml').read_text(encoding='utf-8')

    def test_the_schedule_needs_the_opt_in_variable_and_a_manual_run_does_not(self):
        self.assertIn("if: github.event_name != 'schedule' || vars.BRAND_STOCK_ENABLED == 'true'", self.text)
        self.assertIn('workflow_dispatch:', self.text)
        self.assertIn('cron: "30 12 * * 0"', self.text)  # Sunday

    def test_timeout_covers_the_run_and_it_shares_the_collector_concurrency_group(self):
        self.assertIn('timeout-minutes: 75', self.text)
        self.assertIn('group: car-analyzer-collector', self.text)
        self.assertIn('cancel-in-progress: false', self.text)
        self.assertIn('COLLECTOR_RUN_MODE: brand-stock', self.text)
        self.assertIn('--collect --brand-stock', self.text)
        self.assertNotIn('--market-panel', self.text)

    def test_daily_workflow_never_runs_it(self):
        daily = (Path(__file__).resolve().parent.parent / '.github/workflows/daily-collect.yml').read_text(encoding='utf-8')
        self.assertNotIn('brand', daily.lower())

    def test_expected_runtime_fits_the_limit(self):
        # 137 brands + the brand list, 15 s apart, ~1 s per response, plus build and two backups.
        minutes = 138 * 16 / 60 + 3 + 3
        self.assertLess(minutes, 75)
        self.assertGreater(minutes, 30)
