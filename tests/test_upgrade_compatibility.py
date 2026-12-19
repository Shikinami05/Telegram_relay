import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent


class UpgradeCompatibilityTests(unittest.TestCase):
    def bash(self) -> str:
        if os.name == "nt":
            git_bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
            if git_bash.is_file():
                return str(git_bash)
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("Bash is required for the deployment script tests")
        return bash

    def test_pre_ai_updater_can_compile_the_new_release(self) -> None:
        # This is the validation command still running after v1.6.1 checks out a tag.
        legacy_files = (
            "app.py",
            "scripts/manage_webhook.py",
            "scripts/manage_backup.py",
            "scripts/manage_turnstile.py",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in legacy_files:
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(PROJECT_DIR / name, target)
            result = subprocess.run(
                [sys.executable, "-m", "py_compile", *legacy_files],
                cwd=root, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_removed_turnstile_command_cannot_modify_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env_file = root / ".env"
            original = "BOT_TOKEN=test-token\nAI_MODERATION_ENABLED=false\n"
            env_file.write_text(original, encoding="utf-8")
            for command in ("enable", "disable", "status"):
                with self.subTest(command=command):
                    result = subprocess.run(
                        [sys.executable, str(PROJECT_DIR / "scripts/manage_turnstile.py"), command],
                        cwd=root, capture_output=True, text=True, timeout=30,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("has been removed", result.stderr)
                    self.assertEqual(env_file.read_text(encoding="utf-8"), original)

    def test_installer_ai_opt_in_invokes_one_complete_command(self) -> None:
        bash = self.bash()
        script = (PROJECT_DIR / "scripts/install.sh").read_text(encoding="utf-8")
        opt_in = script.split('case "${AI_CHOICE,,}" in', 1)[1].split("y|yes)", 1)[1].split(";;", 1)[0]
        probe = (
            "set -eu\n"
            "APP_USER=installer-test\n"
            "PROJECT_DIR=/nonexistent-tg-bot-test\n"
            "SCRIPT_DIR=$PROJECT_DIR/scripts\n"
            "runuser() { printf '%s\\0' \"$@\"; }\n"
            + opt_in
        )
        result = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", probe],
            capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(result.stdout.split(b"\0")[:-1], [
            b"-u", b"installer-test", b"--",
            b"/nonexistent-tg-bot-test/venv/bin/python",
            b"/nonexistent-tg-bot-test/scripts/manage_moderation.py", b"enable",
        ])

    def test_rollback_preserves_live_data_before_activation_and_requires_safe_stop(self) -> None:
        script = (PROJECT_DIR / "scripts/update.sh").read_text(encoding="utf-8")
        rollback = "rollback_update() {" + script.split("rollback_update() {", 1)[1].split("\nfinish() {", 1)[0]
        probe = """
set -eu
APP_USER=test
PROJECT_DIR=.
SERVICE_NAME=test
SERVICE_BACKUP=service_backup
SERVICE_FILE=service
PYTHON_BIN=fake_python
BACKUP_HELPER=fake_backup
PREVIOUS_COMMIT=old
PREVIOUS_BRANCH=
PREVIOUS_VERSION=1.10.0
STAGE_DIR=stage
DEPENDENCIES_TOUCHED=${5:-true}
DATABASE_EXISTED=true
ROLLBACK_DB=backup.db
SERVICE_TRANSITION_STARTED=$1
ACTIVATION_ATTEMPTED=$2
stop_ok=$3
restore_ok=$4
systemctl() { printf 'systemctl:%s\\n' "$1"; [[ "$1" != stop || "$stop_ok" == true ]]; }
git_as_app() { printf 'git\\n'; }
runuser() {
    if [[ "$*" == *"fake_backup restore"* ]]; then
        printf 'restore\\n'
        [[ "$restore_ok" == true ]]
    else
        printf 'pip\\n'
    fi
}
install() { printf 'restore-service\\n'; }
wait_for_health() { printf 'health:%s\\n' "$1"; }
: > backup.db
""" + rollback + "\nrollback_update\n"
        for args, code, expected in (
            (("true", "true", "true", "true", "false"), 0,
             ["systemctl:stop", "git", "restore", "restore-service", "systemctl:daemon-reload", "systemctl:start", "health:1.10.0"]),
            (("false", "false", "true", "true"), 0, ["git", "pip", "health:1.10.0"]),
            (("true", "false", "true", "true"), 0,
             ["systemctl:stop", "git", "pip", "restore-service", "systemctl:daemon-reload", "systemctl:start", "health:1.10.0"]),
            (("true", "true", "true", "true"), 0,
             ["systemctl:stop", "git", "pip", "restore", "restore-service", "systemctl:daemon-reload", "systemctl:start", "health:1.10.0"]),
            (("true", "true", "false", "true"), 1, ["systemctl:stop"]),
            (("true", "true", "true", "false"), 1,
             ["systemctl:stop", "git", "pip", "restore", "restore-service", "systemctl:daemon-reload"]),
        ):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as directory:
                (Path(directory) / "requirements.txt").touch()
                result = subprocess.run([self.bash(), "--noprofile", "--norc", "-c", probe, "rollback-test", *args],
                                        cwd=directory, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_preflight_unchanged_requirements_skip_pip_and_strip_inherited_settings(self):
        script = (PROJECT_DIR / "scripts/update.sh").read_text(encoding="utf-8")
        fragment = script[script.index('TEST_PYTHON="$PYTHON_BIN"'):script.index('cd "$PROJECT_DIR"')]
        probe = """
set -eu
PROJECT_DIR=..
APP_USER=test
STAGE_DIR="$PWD"
PYTHON_BIN=python
runuser() {
    shift 3
    if [[ "$1" == env ]]; then
        env -i "${@:3:6}" env
    elif [[ "$*" == *" -m pip "* ]]; then
        echo pip
    fi
}
""" + fragment
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            stage.mkdir()
            (root / "requirements.txt").write_text("same", encoding="ascii")
            for requirements, pip_calls in (("same", 0), ("different", 3)):
                (stage / "requirements.txt").write_text(requirements, encoding="ascii")
                result = subprocess.run([self.bash(), "--noprofile", "--norc", "-c", probe],
                                        cwd=stage, capture_output=True, text=True, timeout=30,
                                        env={**os.environ, "AI_API_KEY": "synthetic-should-not-leak"})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines().count("pip"), pip_calls)
                self.assertIn("TG_BOT_SKIP_DOTENV=1", result.stdout)
                self.assertNotIn("synthetic-should-not-leak", result.stdout)

    def test_cli_failure_does_not_rearm_database_restore(self):
        script = (PROJECT_DIR / "scripts/update.sh").read_text(encoding="utf-8")
        fragment = script[script.index('if ! wait_for_health "$TARGET_VERSION"'):script.index('if ! runuser', script.index('/usr/local/bin/tg-bot'))]
        probe = """
set -eu
TARGET_VERSION=1.0.0
PROJECT_DIR=.
ROLLBACK_ARMED=true
trap 'echo "$ROLLBACK_ARMED"' EXIT
wait_for_health() { return 0; }
install() { return 1; }
""" + fragment
        result = subprocess.run([self.bash(), "--noprofile", "--norc", "-c", probe],
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "false")

    def test_nginx_webhook_env_replacement_is_atomic_and_private(self):
        script = (PROJECT_DIR / "scripts/configure-nginx.sh").read_text(encoding="utf-8")
        fragment = script.split("<<'UPDATE_ENV'\n", 1)[1].split("\nUPDATE_ENV", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            old = "BOT_TOKEN=test\nWEBHOOK_URL=https://old.example\n"
            path.write_bytes(old.encode())
            url = "https://test.example:8443/tg/webhook"
            for fail in (True, False):
                probe = ("mv() { return 1; }\n" if fail else "") + fragment
                result = subprocess.run([self.bash(), "--noprofile", "--norc", "-c", probe, "test", ".env", url],
                                        cwd=directory, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode == 0, not fail, result.stderr)
                self.assertEqual(path.read_text(), old if fail else "BOT_TOKEN=test\nWEBHOOK_URL=" + url + "\n")
                self.assertEqual(list(path.parent.glob(".env.*")), [])
                if not fail and os.name == "posix":
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_health_check_requires_the_expected_running_version(self) -> None:
        common = (PROJECT_DIR / "scripts/common.sh").read_text(encoding="utf-8")
        probe = """
set -eu
curl() {
    [[ "$*" == *" --max-time 2 "* ]] || return 1
    printf '%s\\n' "$PROBE_HEALTH_PAYLOAD"
}
""" + common + '\nbot_health_matches "$1" 1.11.1\n'
        for payload, success in (
            ('{"ok":true,"version":"1.11.1"}', True),
            ('{"ok":true,"version":"1.10.0"}', False),
            ('{"ok":false,"version":"1.11.1"}', False),
            ('{"ok":1,"version":"1.11.1"}', False),
            ('malformed', False),
        ):
            with self.subTest(payload=payload):
                result = subprocess.run([self.bash(), "--noprofile", "--norc", "-c", probe,
                                         "health-test", sys.executable], capture_output=True, text=True, timeout=30,
                                        env={**os.environ, "PROBE_HEALTH_PAYLOAD": payload})
                self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
