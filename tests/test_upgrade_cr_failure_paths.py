"""Failure-path tests for the CR upgrade modules.

  - ``_common_cr.rollback_with_webhook_handling`` / ``handle_downgrade_rollback``:
    return codes are honoured and steps 5-6 always restore the webhook and
    operator once step 2 has deleted the webhook.
  - ``local_cr_version._do_rollback`` / ``external_oci_cr_version._do_rollback``:
    a failed auto-rollback becomes exit 1.
  - ``external_oci_cr_version._do_upgrade_chart``: ``diff`` exit codes and
    ``helm pull`` stderr.

Every kubectl / helm / helmfile / diff call is mocked. Stdlib unittest only.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import load  # noqa: E402

ccr = load("upgrade_core._common_cr")
lcv = load("upgrade_core.local_cr_version")
ecv = load("upgrade_core.external_oci_cr_version")


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


# =============================================================
# rollback_with_webhook_handling
# =============================================================


class RollbackWithWebhookHandlingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.chart_dir = self.tmp / "logging" / "elasticsearch"
        self.chart_dir.mkdir(parents=True)
        operator_dir = self.tmp / "logging" / "eck-operator"
        operator_dir.mkdir(parents=True)
        (operator_dir / "helmfile.yaml").write_text("releases: []\n")
        self.config = {
            "CR_OPERATOR_NS": "elastic-system",
            "CR_OPERATOR_STS": "elastic-operator",
            "CR_WEBHOOK_NAME": "elastic-webhook",
            "COMPONENT_LABEL": "elasticsearch",
            "CR_OPERATOR_CHART_DIR": "eck-operator",
        }
        self.kubectl_rc: dict[str, int] = {}
        self.helmfile_rc: dict[str, int] = {}
        self.release_status = "deployed"
        self.helm_rollback_rc = 0

        patches = [
            mock.patch.dict(os.environ, {"KUBE_CONTEXT": "test-ctx"}),
            mock.patch.object(ccr, "read_helmfile_release_metadata", return_value=("es", "logging")),
            mock.patch.object(ccr, "read_helm_release_status", side_effect=lambda *_: self.release_status),
            mock.patch.object(ccr, "read_last_good_revision", return_value="3"),
            mock.patch.object(ccr, "wait_for_operator_ready", return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.kubectl = self._patch("kubectl_run", side_effect=self._fake_kubectl)
        self.helm = self._patch("helm_run", side_effect=lambda *a, **k: _proc(self.helm_rollback_rc))
        run_patch = mock.patch.object(ccr.subprocess, "run", side_effect=self._fake_helmfile)
        self.run = run_patch.start()
        self.addCleanup(run_patch.stop)
        self.wait_cr = self._patch("wait_for_cr_ready", return_value=True)

    def _patch(self, name: str, **kwargs) -> mock.MagicMock:
        p = mock.patch.object(ccr, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def _fake_kubectl(self, *args: str, **_kwargs) -> subprocess.CompletedProcess:
        key = " ".join(args)
        for needle, rc in self.kubectl_rc.items():
            if needle in key:
                return _proc(rc)
        return _proc(0)

    def _fake_helmfile(self, cmd: list[str], **_kwargs) -> subprocess.CompletedProcess:
        return _proc(self.helmfile_rc.get(cmd[-1], 0))

    def _kubectl_calls(self) -> list[str]:
        return [" ".join(c.args) for c in self.kubectl.call_args_list]

    def _rollback(self) -> tuple[bool, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = ccr.rollback_with_webhook_handling(self.config, self.chart_dir, None)
        return ok, buf.getvalue()

    def test_success_runs_all_seven_steps(self) -> None:
        ok, out = self._rollback()
        self.assertTrue(ok)
        for step in range(1, 8):
            self.assertIn(f"[{step}/7]", out)
        self.assertIn("Rollback complete! Cluster CR has been restored to the backup version.", out)
        self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ["apply", "sync"])
        self.wait_cr.assert_called_once()

    def test_scale_down_failure_never_deletes_the_webhook(self) -> None:
        self.kubectl_rc["--replicas=0"] = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        self.assertIn("ERROR: could not scale down elastic-system/elastic-operator", out)
        self.assertFalse(any("validatingwebhookconfiguration" in c for c in self._kubectl_calls()))
        self.run.assert_not_called()
        self.assertNotIn("Rollback complete!", out)

    def test_operator_pod_that_survives_is_scaled_back_up(self) -> None:
        self.kubectl_rc["--for=delete"] = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        calls = self._kubectl_calls()
        self.assertFalse(any("validatingwebhookconfiguration" in c for c in calls))
        self.assertTrue(calls[-1].endswith("--replicas=1"))
        self.run.assert_not_called()
        self.assertIn("did not terminate within 60s", out)

    def test_apply_failure_still_restores_webhook_and_operator(self) -> None:
        self.helmfile_rc["apply"] = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        self.assertEqual([c.args[0][-1] for c in self.run.call_args_list], ["apply", "sync"])
        self.assertTrue(any(c.endswith("--replicas=1") for c in self._kubectl_calls()))
        ccr.wait_for_operator_ready.assert_called_once()
        self.wait_cr.assert_not_called()
        self.assertIn("ERROR: helmfile apply failed (exit 1).", out)
        self.assertIn("Rollback FAILED", out)
        self.assertNotIn("Rollback complete!", out)
        self.assertNotIn("[7/7]", out)

    def test_helm_rollback_failure_returns_false(self) -> None:
        self.release_status = "failed"
        self.helm_rollback_rc = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        self.assertIn("ERROR: helm rollback to revision 3 failed.", out)
        self.assertIn("helm rollback es 3 -n logging", out)
        self.assertTrue(any(c.endswith("--replicas=1") for c in self._kubectl_calls()))

    def test_helm_rollback_success_keeps_its_message(self) -> None:
        self.release_status = "failed"
        ok, out = self._rollback()
        self.assertTrue(ok)
        self.assertIn("Rolled back to revision 3.", out)

    def test_webhook_sync_failure_fails_as_incomplete(self) -> None:
        self.helmfile_rc["sync"] = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        self.assertIn("ERROR: helmfile sync in", out)
        self.assertIn("Rollback INCOMPLETE", out)
        self.assertTrue(any(c.endswith("--replicas=1") for c in self._kubectl_calls()))
        self.wait_cr.assert_not_called()
        self.assertNotIn("Rollback complete!", out)

    def test_scale_up_failure_fails_as_incomplete(self) -> None:
        self.kubectl_rc["--replicas=1"] = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        self.assertIn("ERROR: scale-up failed.", out)
        self.assertIn("operator scale-up (elastic-system/elastic-operator)", out)
        self.assertNotIn("Rollback complete!", out)

    def test_apply_and_restore_failures_are_all_listed(self) -> None:
        self.helmfile_rc["apply"] = 1
        self.kubectl_rc["--replicas=1"] = 1
        ok, out = self._rollback()
        self.assertFalse(ok)
        self.assertIn("Rollback FAILED", out)
        self.assertIn("operator scale-up (elastic-system/elastic-operator)", out)
        self.assertNotIn("Rollback INCOMPLETE", out)


# =============================================================
# handle_downgrade_rollback return value
# =============================================================


class HandleDowngradeRollbackResultTests(unittest.TestCase):
    CONFIG = {
        "CR_OPERATOR_NS": "elastic-system",
        "CR_OPERATOR_STS": "elastic-operator",
        "CR_WEBHOOK_NAME": "elastic-webhook",
        "COMPONENT_LABEL": "elasticsearch",
    }

    def _handle(self, answer: str, auto_result: bool) -> tuple[bool, mock.MagicMock]:
        with mock.patch("builtins.input", return_value=answer), \
             mock.patch.object(ccr, "rollback_with_webhook_handling", return_value=auto_result) as auto, \
             mock.patch.dict(os.environ, {"KUBE_CONTEXT": ""}), redirect_stdout(io.StringIO()):
            ok = ccr.handle_downgrade_rollback(self.CONFIG, Path("/tmp"), None, "9.5.4", "9.5.1")
        return ok, auto

    def test_auto_result_is_returned(self) -> None:
        for result in (True, False):
            ok, auto = self._handle("y", result)
            self.assertIs(ok, result)
            auto.assert_called_once()

    def test_manual_instructions_return_true(self) -> None:
        ok, auto = self._handle("", False)
        self.assertTrue(ok)
        auto.assert_not_called()


# =============================================================
# Caller exit codes
# =============================================================


class CallerExitCodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.chart_dir = self.tmp / "elasticsearch"
        (self.chart_dir / "values").mkdir(parents=True)
        (self.chart_dir / "values" / "dev.yaml").write_text("version: 9.5.4\n")
        self.backup_dir = self.chart_dir / "backup"
        b = self.backup_dir / "20260101_000000"
        b.mkdir(parents=True)
        (b / "dev.yaml").write_text("version: 9.5.1\n")
        self.config = {"VALUES_FILE": "values/dev.yaml", "VERSION_KEY": "version",
                       "COMPONENT_LABEL": "elasticsearch"}

    def _run(self, module, ok: bool) -> int:
        with mock.patch.object(module, "get_live_cr_version", return_value="9.5.4"), \
             mock.patch.object(module, "handle_downgrade_rollback", return_value=ok) as handler, \
             mock.patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
            code = module._do_rollback(self.config, self.chart_dir, self.backup_dir, None)
        handler.assert_called_once()
        return code

    def test_local_cr_version(self) -> None:
        self.assertEqual(self._run(lcv, True), 0)
        self.assertEqual(self._run(lcv, False), 1)

    def test_external_oci_cr_version(self) -> None:
        self.assertEqual(self._run(ecv, True), 0)
        self.assertEqual(self._run(ecv, False), 1)


# =============================================================
# _do_upgrade_chart — helm pull + diff exit codes
# =============================================================


class UpgradeChartDiffTests(unittest.TestCase):
    CONFIG = {
        "CHART_NAME": "elasticsearch-eck",
        "CHART_SOURCE_REPO": "example/charts",
        "CHART_SOURCE_TYPE": "github-release",
        "COMPONENT_LABEL": "elasticsearch",
        "VALUES_FILE": "values/dev.yaml",
    }

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.pin = self.tmp / "argocd" / "elasticsearch.yaml"
        self.diff = _proc(0)
        self.pull = _proc(0)
        for name, value in (
            ("_chart_pin_current", "0.1.0"),
            ("_chart_pin_url", "oci://example/charts/elasticsearch-eck"),
            ("_chart_pin_release_name", "elasticsearch"),
            ("_find_chart_root", self.tmp),
        ):
            p = mock.patch.object(ecv, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        for p in (
            mock.patch.object(ecv.shutil, "which", return_value="/usr/bin/helm"),
            mock.patch.object(ecv.subprocess, "run", side_effect=self._fake_run),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _fake_run(self, cmd: list[str], **_kwargs) -> subprocess.CompletedProcess:
        if cmd[0] == "diff":
            return self.diff
        if cmd[:2] == ["helm", "pull"]:
            return self.pull
        return _proc(0, stdout="kind: ConfigMap\n")

    def _upgrade(self) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ecv._do_upgrade_chart(
                self.CONFIG, self.tmp, self.tmp / "backup", None, "", self.pin,
                True, "0.2.0", 5,
            )
        return code, buf.getvalue()

    def test_identical_renders(self) -> None:
        code, out = self._upgrade()
        self.assertEqual(code, 0)
        self.assertIn("Rendered manifests are identical", out)

    def test_differences_are_reported(self) -> None:
        self.diff = _proc(1, stdout="--- a\n+++ b\n-x\n+y\n")
        code, out = self._upgrade()
        self.assertEqual(code, 0)
        self.assertIn("Rendered manifest diff (4 lines):", out)
        self.assertIn("  | +y", out)

    def test_diff_error_is_not_identical(self) -> None:
        self.diff = _proc(2, stderr="diff: target-render.yaml: No such file or directory")
        code, out = self._upgrade()
        self.assertEqual(code, 1)
        self.assertIn("ERROR: diff of the rendered manifests failed (exit 2).", out)
        self.assertIn("No such file or directory", out)
        self.assertNotIn("identical", out)
        self.assertNotIn("[Step 4/5]", out)

    def test_helm_pull_failure_surfaces_stderr(self) -> None:
        self.pull = _proc(1, stderr="Error: failed to fetch: 404 Not Found")
        code, out = self._upgrade()
        self.assertEqual(code, 1)
        self.assertIn("ERROR: helm pull failed for oci://example/charts/elasticsearch-eck@0.1.0.", out)
        self.assertIn("    Error: failed to fetch: 404 Not Found", out)


if __name__ == "__main__":
    unittest.main()
