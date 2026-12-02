"""numpy for lag-1 texture: installed by a run, or the estimate's texture instead."""

from __future__ import annotations

import subprocess
import sys
import tomllib
import unittest
import unittest.mock
from pathlib import Path

from autotranscode import config, pydeps

ROOT = Path(__file__).resolve().parent.parent


def _done(code: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, "", stderr)


class TestEnsureTexture(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = config.Config()
        self.assertEqual(self.cfg.grain.texture, "lag1")

    def test_present(self) -> None:
        run = unittest.mock.Mock()
        with unittest.mock.patch.object(pydeps, "have_numpy", return_value=True):
            pydeps.ensure_texture(self.cfg, run)
        run.assert_not_called()
        self.assertEqual(self.cfg.grain.texture, "lag1")

    def test_installed_in_venv(self) -> None:
        run = unittest.mock.Mock(return_value=_done(0))
        with unittest.mock.patch.object(pydeps, "have_numpy", side_effect=[False, True]), \
                unittest.mock.patch.object(pydeps, "in_venv", return_value=True):
            pydeps.ensure_texture(self.cfg, run)
        command = run.call_args.args[0]
        self.assertEqual(command[:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn(pydeps.NUMPY, command)
        self.assertEqual(self.cfg.grain.texture, "lag1")

    def test_pip_fails(self) -> None:
        run = unittest.mock.Mock(return_value=_done(1, "ERROR: no network\n"))
        with unittest.mock.patch.object(pydeps, "have_numpy", return_value=False), \
                unittest.mock.patch.object(pydeps, "in_venv", return_value=True), \
                self.assertLogs("autotranscode", "WARNING") as logs:
            pydeps.ensure_texture(self.cfg, run)
        self.assertEqual(self.cfg.grain.texture, "estimate")
        self.assertIn("ERROR: no network", "\n".join(logs.output))

    def test_no_venv_no_pip(self) -> None:
        run = unittest.mock.Mock()
        with unittest.mock.patch.object(pydeps, "have_numpy", return_value=False), \
                unittest.mock.patch.object(pydeps, "in_venv", return_value=False), \
                self.assertLogs("autotranscode", "WARNING") as logs:
            pydeps.ensure_texture(self.cfg, run)
        run.assert_not_called()
        self.assertEqual(self.cfg.grain.texture, "estimate")
        self.assertIn("python3-numpy", "\n".join(logs.output))

    def test_not_needed(self) -> None:
        run = unittest.mock.Mock()
        for change in ({"mode": "never"}, {"texture": "estimate"}, {"estimator": "svt"}):
            cfg = config.Config()
            for key, value in change.items():
                setattr(cfg.grain, key, value)
            with unittest.mock.patch.object(pydeps, "have_numpy", return_value=False):
                pydeps.ensure_texture(cfg, run)
        run.assert_not_called()


class TestPackaging(unittest.TestCase):
    def test_same_requirement_as_pyproject(self) -> None:
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn(pydeps.NUMPY, project["project"]["dependencies"])

    def test_starts_without_numpy(self) -> None:
        """A checkout updated from 0.4.2 has no numpy until a run installs it."""
        code = ("import sys; sys.modules['numpy'] = None; "
                "import autotranscode.cli, autotranscode.pipeline, autotranscode.regrain")
        done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                              text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
