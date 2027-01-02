"""deploy/deploy.sh against a real git remote and a stub docker."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent

# Tags are files holding the image they point to. A call matching $FAIL_ON fails.
DOCKER = r'''#!/usr/bin/env bash
echo "$*" >> "$TAGS/../docker.calls"
[ -n "${FAIL_ON:-}" ] && [[ "$*" == *"$FAIL_ON"* ]] && exit 1
case "$1" in
  build) while [ $# -gt 0 ]; do [ "$1" = -t ] && echo "$2" > "$TAGS/$2"; shift; done ;;
  tag) cat "$TAGS/$2" > "$TAGS/$3.new" && mv "$TAGS/$3.new" "$TAGS/$3" ;;
  image) [ -f "$TAGS/$3" ] ;;
esac
'''


class Server:
    def __init__(self, tmp: Path):
        self.home, self.app, self.tags, self.origin = (tmp / d for d in ("home", "app", "tags", "origin"))
        for d in (self.home, self.app, self.tags, tmp / "bin"):
            d.mkdir()
        (tmp / "bin/docker").write_text(DOCKER)
        (tmp / "bin/docker").chmod(0o755)
        self.calls = tmp / "docker.calls"
        self.env = {
            "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(self.home), "TAGS": str(self.tags),
            "DIGEST_APP_DIR": str(self.app), "FAIL_COOLDOWN_SECS": "0",
            **{f"GIT_{who}_{k}": "t@t" for who in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")},
        }
        (self.tags / "telegram-ai-digest:prod").write_text("old")
        self.git(tmp, "init", "-q", "-b", "main", str(self.origin))
        self.commit("deploy/run.sh", "echo run")
        self.state = self.home / ".telegram-ai-digest"
        self.git(tmp, "clone", "-q", str(self.origin), str(self.state / "repo"))

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, path: str, text: str) -> str:
        f = self.origin / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-qm", path)
        return self.git(self.origin, "rev-parse", "HEAD")[:7]

    def deploy(self, *args, **env):
        return subprocess.run(["bash", str(ROOT / "deploy/deploy.sh"), *args],
                              env={**self.env, **env}, capture_output=True, text=True)

    def prod(self, tag="prod") -> str:
        return (self.tags / f"telegram-ai-digest:{tag}").read_text().strip()

    def log(self) -> list[str]:
        f = self.state / "deploy.log"
        return [line.split(" ", 1)[1] for line in f.read_text().splitlines()] if f.exists() else []


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_a_new_commit_goes_live_once(server):
    sha = server.commit("a", "1")
    assert server.deploy().returncode == 0
    assert server.prod() == f"telegram-ai-digest:{sha}"
    assert server.prod("prod-previous") == "old"
    assert server.log() == [f"deploying {sha} (was none)", f"deployed {sha} ok"]
    assert (server.app / "run.sh").read_text() == "echo run"
    server.deploy()
    assert len(server.log()) == 2


@pytest.mark.parametrize("broken, reason", [
    ("build", "build of"), ("pytest", "tests failed"), ("--dry-run", "dry run failed"),
    ("load_config", "production .env is not valid"), ("send.js", "WhatsApp script check failed"),
])
def test_a_failed_check_keeps_the_old_image(server, broken, reason):
    assert server.deploy(FAIL_ON=broken).returncode == 1
    assert server.prod() == "old"
    assert server.log()[-1].startswith(reason)
    assert not (server.app / "run.sh").exists()


def test_a_failing_commit_is_given_up_on_until_a_newer_one(server):
    for _ in range(5):
        server.deploy(FAIL_ON="pytest")
    assert sum("tests failed" in line for line in server.log()) == 3
    sha = server.commit("a", "fixed")
    server.deploy()
    assert server.prod() == f"telegram-ai-digest:{sha}"
    assert not (server.state / "deploy.failed").exists()


def test_checks_that_run_the_digest_have_no_network(server):
    server.deploy()
    runs = [c for c in server.calls.read_text().splitlines() if c.startswith("run ")]
    assert len(runs) == 4 and all("--network none" in c for c in runs)


def test_a_rollback_is_not_undone_by_the_next_pass(server):
    server.deploy()
    (server.tags / "telegram-ai-digest:prod").write_text("old")
    server.deploy()
    assert server.prod() == "old"


def test_an_automatic_step_runs_once(server):
    server.commit("deploy/steps/56-nav.sh", 'echo "$IMAGE" >> "$APP_DIR/ran"')
    server.deploy()
    sha = server.commit("a", "1")
    server.deploy()
    assert server.prod() == f"telegram-ai-digest:{sha}"
    assert len((server.app / "ran").read_text().splitlines()) == 1


def test_a_failed_step_stops_the_deploy_and_the_steps_after_it(server):
    server.commit("deploy/steps/1-bad.sh", "exit 1")
    server.commit("deploy/steps/2-next.sh", 'touch "$APP_DIR/ran"')
    assert server.deploy().returncode == 1
    assert server.prod() == "old"
    assert server.log()[-1].startswith("step 1-bad.sh failed")
    assert not (server.app / "ran").exists()


def test_a_manual_step_stops_the_deploy_until_recorded(server):
    sha = server.commit("deploy/steps/9-token.manual.md", "Set the token.")
    assert server.deploy().returncode == 1
    server.deploy()
    assert server.prod() == "old"
    assert sum("manual step needed" in line for line in server.log()) == 1
    assert server.deploy("--step-done", "typo.manual.md").returncode == 1
    assert server.deploy("--step-done", "9-token.manual.md").returncode == 0
    server.deploy()
    assert server.prod() == f"telegram-ai-digest:{sha}"
