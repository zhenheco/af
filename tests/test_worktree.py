import contextlib
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


class WorktreeCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)
        self.env.pop("AF_CONFIG", None)
        self.repo = self.base / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test User")
        (self.repo / "README.md").write_text("fixture\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "fixture")
        self.checkout_sha = git(self.repo, "rev-parse", "HEAD")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env.get('PATH', '')}"
        self.gh_log = self.base / "gh-args"
        (self.bin / "gh").write_text("#!/bin/sh\n"
                                     f"printf '%s\\n' \"$*\" >> {self.gh_log}\n"
                                     "printf '%s' \"${FAKE_GH_JSON:-}\"\n"
                                     "exit ${FAKE_GH_EXIT:-0}\n")
        (self.bin / "gh").chmod(0o755)

    def tearDown(self):
        self.temp.cleanup()

    def run_af(self, *args):
        return subprocess.run([str(ROOT / "bin" / "af"), *args], env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_create_and_remove_owned_worktree_without_touching_checkout(self):
        created = self.run_af("worktree", "create", "--repo", str(self.repo),
                              "--flow-id", "test-001")
        self.assertEqual(created.returncode, 0, created.stderr)
        record = json.loads(created.stdout)
        worktree = Path(record["path"])
        self.assertEqual(record["branch"], "af/test-001")
        self.assertTrue((worktree / "README.md").is_file())
        self.assertEqual(git(self.repo, "config", "--get", "branch.af/test-001.merge"),
                         git(self.repo, "symbolic-ref", "HEAD"))
        self.assertFalse((self.repo / ".git/.af/worktrees/test-001.json").exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.checkout_sha)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo),
                              "--flow-id", "test-001")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/test-001"), "")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.checkout_sha)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_remove_allows_flow_branch_tip_already_merged_into_base(self):
        flow_id = "merged-flow"
        created = self.run_af("worktree", "create", "--repo", str(self.repo),
                              "--flow-id", flow_id)
        worktree = Path(json.loads(created.stdout)["path"])
        (worktree / "merged.txt").write_text("already in base\n")
        git(worktree, "add", "merged.txt")
        git(worktree, "commit", "-qm", "flow change")
        git(self.repo, "merge", "--ff-only", f"af/{flow_id}")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", flow_id)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", f"af/{flow_id}"), "")

    def merged_flow(self, flow_id, ignore=""):
        created = self.run_af("worktree", "create", "--repo", str(self.repo), "--flow-id", flow_id)
        worktree = Path(json.loads(created.stdout)["path"])
        if ignore:
            (worktree / ".gitignore").write_text(ignore)
            git(worktree, "add", ".gitignore")
            git(worktree, "commit", "-qm", "ignore local files")
            git(self.repo, "merge", "--ff-only", f"af/{flow_id}")
        return worktree

    def assert_kept(self, removed, worktree, flow_id, reason):
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn(reason, removed.stderr)
        self.assertTrue(worktree.is_dir())
        self.assertEqual(git(self.repo, "branch", "--list", "--format=%(refname:short)", f"af/{flow_id}"),
                         f"af/{flow_id}")
        self.assertIn(str(worktree), git(self.repo, "worktree", "list"))

    def merged_flow_with_submodule(self, flow_id, name=".env"):
        sub = self.base / f"{flow_id}-sub-origin"
        sub.mkdir()
        git(sub, "init", "-q")
        git(sub, "-c", "user.email=t@example.invalid", "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "s")
        worktree = self.merged_flow(flow_id)
        git(worktree, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub")
        git(worktree, "commit", "-qm", "add submodule")
        git(self.repo, "merge", "--ff-only", f"af/{flow_id}")
        exclude = Path(git(worktree / "sub", "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(".env\n")
        (worktree / "sub" / name).write_text("SECRET=1\n")
        return worktree

    def assert_submodule_env_kept(self, *extra):
        worktree = self.merged_flow_with_submodule("sub-env")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "sub-env", *extra)
        self.assert_kept(removed, worktree, "sub-env", "has ignored files (e.g. .env); remove manually: sub/.env")
        self.assertEqual((worktree / "sub" / ".env").read_text(), "SECRET=1\n")

    def test_remove_force_keeps_a_worktree_with_untracked_files_in_a_submodule(self):
        worktree = self.merged_flow_with_submodule("sub-notes", "notes.txt")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "sub-notes", "--force")
        self.assert_kept(removed, worktree, "sub-notes", "remove manually: sub/notes.txt")
        self.assertEqual((worktree / "sub" / "notes.txt").read_text(), "SECRET=1\n")

    def test_remove_keeps_a_worktree_with_ignored_files_in_a_submodule(self):
        self.assert_submodule_env_kept()

    def test_remove_force_keeps_a_worktree_with_ignored_files_in_a_submodule(self):
        self.assert_submodule_env_kept("--force")

    def test_remove_keeps_a_worktree_with_ignored_files(self):
        worktree = self.merged_flow("keep-env", ".env\nignored-output/\n")
        (worktree / ".env").write_bytes(b"SECRET=1\r\n")
        (worktree / "ignored-output").mkdir()
        (worktree / "ignored-output" / "bundle.js").write_text("generated\n")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "keep-env")
        self.assert_kept(removed, worktree, "keep-env", "has ignored files (e.g. .env); remove manually")
        self.assertIn(".env", removed.stderr.split("remove manually", 1)[1])
        self.assertEqual((worktree / ".env").read_bytes(), b"SECRET=1\r\n")

    def test_remove_deletes_a_clean_merged_worktree(self):
        worktree = self.merged_flow("clean-flow")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "clean-flow")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertNotIn("ignored_backup", json.loads(removed.stdout))
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/clean-flow"), "")

    def test_remove_deletes_a_clean_worktree_when_untracked_files_are_hidden_by_config(self):
        git(self.repo, "config", "status.showUntrackedFiles", "no")  # makes a bare --ignored=matching exit 128
        worktree = self.merged_flow("hidden-untracked")
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "hidden-untracked")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(worktree.exists())

    def test_remove_keeps_a_locked_worktree(self):
        worktree = self.merged_flow("locked-flow")
        git(self.repo, "worktree", "lock", str(worktree))
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "locked-flow")
        self.assert_kept(removed, worktree, "locked-flow", "locked")

    def test_remove_keeps_the_worktree_when_ignored_file_detection_fails(self):
        worktree = self.merged_flow("detect-fails")
        real_git = shutil.which("git")
        (self.bin / "git").write_text("#!/bin/sh\n"
                                      'case "$*" in *--ignored=matching*) echo "status broke" >&2; exit 1;; esac\n'
                                      f'exec "{real_git}" "$@"\n')
        (self.bin / "git").chmod(0o755)
        removed = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", "detect-fails")
        (self.bin / "git").unlink()
        self.assert_kept(removed, worktree, "detect-fails", "status broke")

    def test_remove_refuses_tracked_changes_and_untracked_nonignored_files(self):
        flow_id = "dirty-flow"
        created = self.run_af("worktree", "create", "--repo", str(self.repo),
                              "--flow-id", flow_id)
        worktree = Path(json.loads(created.stdout)["path"])
        (worktree / "README.md").write_text("modified\n")

        tracked = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", flow_id)

        self.assertNotEqual(tracked.returncode, 0)
        self.assertIn("tracked changes", tracked.stderr)
        self.assertTrue(worktree.exists())
        (worktree / "README.md").write_text("fixture\n")
        (worktree / "untracked.txt").write_text("untracked\n")

        untracked = self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", flow_id)

        self.assertNotEqual(untracked.returncode, 0)
        self.assertIn("untracked non-ignored files", untracked.stderr)
        self.assertTrue(worktree.exists())

    def app_worktree(self, name="app"):
        path = self.base / f"{name}-session"
        git(self.repo, "worktree", "add", "-q", "-b", f"claude/{name}", str(path), "HEAD")
        return path

    def reuse(self, worktree, flow_id):
        return self.run_af("worktree", "create", "--repo", str(worktree), "--flow-id", flow_id,
                           "--reuse-current")

    def commit_in(self, worktree, name):
        (worktree / name).write_text("change\n")
        git(worktree, "add", name)
        git(worktree, "commit", "-qm", f"add {name}")
        return git(worktree, "rev-parse", "HEAD")

    def squash_merge(self, flow_id):
        git(self.repo, "merge", "--squash", f"af/{flow_id}")
        git(self.repo, "commit", "-qm", f"squash {flow_id}")

    def gh_reports(self, state, head):
        self.env["FAKE_GH_JSON"] = json.dumps({"state": state, "headRefOid": head})

    def remove(self, flow_id, *extra):
        return self.run_af("worktree", "remove", "--repo", str(self.repo), "--flow-id", flow_id, *extra)

    def test_reuse_current_switches_the_linked_worktree_to_the_flow_branch(self):
        app = self.app_worktree()
        head = git(app, "rev-parse", "HEAD")
        created = self.reuse(app, "reuse-001")
        self.assertEqual(created.returncode, 0, created.stderr)
        record = json.loads(created.stdout)
        self.assertEqual(record["path"], str(app.resolve()))
        self.assertEqual(record["base_sha"], head)
        self.assertTrue(record["reused"])
        self.assertEqual(record["original_branch"], "claude/app")
        self.assertEqual(git(app, "branch", "--show-current"), "af/reuse-001")
        self.assertFalse((self.base / "project-reuse-001").exists())
        self.assertFalse((self.base / "app-session-reuse-001").exists())

        (self.repo / "af.config.json").write_text("{}\n")
        started = self.run_af("state", "start", "--repo", str(app), "--flow-id", "reuse-001",
                              "--base-sha", head, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        state = json.loads(Path(json.loads(started.stdout)["state_path"]).read_text())
        self.assertTrue(state["reused"])
        self.assertEqual(state["original_branch"], "claude/app")

    def test_reuse_current_refuses_primary_checkout_and_dirty_worktrees(self):
        primary = self.reuse(self.repo, "reuse-primary")
        self.assertNotEqual(primary.returncode, 0)
        self.assertIn("linked worktree", primary.stderr)
        self.assertEqual(git(self.repo, "branch", "--list", "af/reuse-primary"), "")
        app = self.app_worktree()
        (app / "scratch.txt").write_text("not mine\n")
        dirty = self.reuse(app, "reuse-dirty")
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn("clean", dirty.stderr)
        self.assertEqual(git(app, "branch", "--show-current"), "claude/app")

    def test_reuse_current_refuses_a_worktree_held_by_another_active_flow(self):
        app = self.app_worktree()
        self.assertEqual(self.reuse(app, "reuse-a").returncode, 0)
        (self.repo / "af.config.json").write_text("{}\n")
        started = self.run_af("state", "start", "--repo", str(app), "--flow-id", "reuse-a",
                              "--base-sha", git(app, "rev-parse", "HEAD"), "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        on_flow = self.reuse(app, "reuse-b")
        self.assertNotEqual(on_flow.returncode, 0)
        self.assertIn("active flow", on_flow.stderr)
        git(app, "switch", "-q", "claude/app")
        switched_away = self.reuse(app, "reuse-b")
        self.assertNotEqual(switched_away.returncode, 0)
        self.assertIn("active flow reuse-a", switched_away.stderr)

    def test_remove_accepts_squash_merged_pull_request_with_matching_head(self):
        created = self.run_af("worktree", "create", "--repo", str(self.repo), "--flow-id", "squash")
        worktree = Path(json.loads(created.stdout)["path"])
        head = self.commit_in(worktree, "feature.txt")
        self.squash_merge("squash")
        self.gh_reports("MERGED", head)
        removed = self.remove("squash")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/squash"), "")
        self.assertIn("pr view af/squash --json state,headRefOid", self.gh_log.read_text())

    def add_origin(self):
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "push", "-q", "origin", git(self.repo, "branch", "--show-current"))
        return origin

    def merged_flow_with_remote_branch(self, flow_id, push=True):
        worktree = Path(json.loads(self.run_af("worktree", "create", "--repo", str(self.repo),
                                               "--flow-id", flow_id).stdout)["path"])
        head = self.commit_in(worktree, f"{flow_id}.txt")
        if push:
            git(worktree, "push", "-q", "origin", f"af/{flow_id}")
        self.squash_merge(flow_id)
        self.gh_reports("MERGED", head)
        return worktree, head

    def remote_heads(self, origin):
        return git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/af/")

    def test_remove_deletes_the_remote_branch_when_it_sits_at_the_merged_tip(self):
        origin = self.add_origin()
        worktree, _ = self.merged_flow_with_remote_branch("remote-gone")
        self.assertEqual(self.remote_heads(origin), "af/remote-gone")

        removed = self.remove("remote-gone")

        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(removed.stdout)["remote_branch"], "deleted")
        self.assertEqual(self.remote_heads(origin), "")
        self.assertFalse(worktree.exists())

    def test_remove_reports_absent_remote_branch_and_missing_remote(self):
        origin = self.add_origin()
        self.merged_flow_with_remote_branch("remote-absent", push=False)
        removed = self.remove("remote-absent")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(removed.stdout)["remote_branch"], "absent")

        git(self.repo, "remote", "remove", "origin")
        self.merged_flow_with_remote_branch("no-remote", push=False)
        removed = self.remove("no-remote")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(removed.stdout)["remote_branch"], "no remote")

    def test_remove_keeps_a_remote_branch_at_another_sha_or_that_cannot_be_deleted(self):
        origin = self.add_origin()
        self.merged_flow_with_remote_branch("remote-moved", push=False)
        git(self.repo, "push", "-q", "origin", f"{self.checkout_sha}:refs/heads/af/remote-moved")
        removed = self.remove("remote-moved")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(json.loads(removed.stdout)["remote_branch"].startswith("kept: "))
        self.assertEqual(git(origin, "rev-parse", "refs/heads/af/remote-moved"), self.checkout_sha)

        self.merged_flow_with_remote_branch("remote-protected")
        hook = origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho protected >&2\nexit 1\n")
        hook.chmod(0o755)
        removed = self.remove("remote-protected")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(json.loads(removed.stdout)["remote_branch"].startswith("kept: "))
        self.assertIn("af/remote-protected", self.remote_heads(origin))

    def test_pushed_upstream_of_its_own_branch_is_not_a_merge_proof(self):
        origin = self.add_origin()
        for remote in ("origin", "mirror", "custom"):
            with self.subTest(remote=remote):
                flow_id = f"pushed-{remote}"
                if remote == "custom":
                    # The tracking ref name no longer ends with the branch name.
                    git(self.repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/review-*")
                    remote = "origin"
                elif remote != "origin":
                    git(self.repo, "remote", "add", remote, str(origin))
                worktree = Path(json.loads(self.run_af("worktree", "create", "--repo", str(self.repo),
                                                       "--flow-id", flow_id).stdout)["path"])
                head = self.commit_in(worktree, f"{flow_id}.txt")
                git(worktree, "push", "-q", "-u", remote, f"af/{flow_id}")
                self.gh_reports("OPEN", head)

                removed = self.remove(flow_id)

                self.assertNotEqual(removed.returncode, 0)
                self.assertIn("not merged", removed.stderr)
                self.assertTrue(worktree.exists())
                self.assertEqual(git(self.repo, "branch", "--list", f"af/{flow_id}"), f"+ af/{flow_id}")
                self.assertIn(f"af/{flow_id}", self.remote_heads(origin))

    def test_extra_tracking_values_cannot_hide_the_own_branch_upstream(self):
        origin = self.add_origin()
        worktree = Path(json.loads(self.run_af("worktree", "create", "--repo", str(self.repo),
                                               "--flow-id", "multi-track").stdout)["path"])
        head = self.commit_in(worktree, "multi.txt")
        git(worktree, "push", "-q", "-u", "origin", "af/multi-track")
        # --get would return only this last value; @{upstream} uses the first.
        git(worktree, "config", "--add", "branch.af/multi-track.merge", "refs/heads/main")
        self.gh_reports("OPEN", head)

        removed = self.remove("multi-track")

        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("not merged", removed.stderr)
        self.assertTrue(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/multi-track"), "+ af/multi-track")
        self.assertIn("af/multi-track", self.remote_heads(origin))

    def test_remove_keeps_a_remote_branch_that_advances_between_the_check_and_the_delete(self):
        origin = self.add_origin()
        worktree, head = self.merged_flow_with_remote_branch("remote-race")
        self.commit_in(worktree, "late.txt")
        late = git(worktree, "rev-parse", "HEAD")
        git(worktree, "push", "-q", "origin", f"{late}:refs/heads/late-work")
        git(worktree, "reset", "-q", "--hard", head)
        # PATH wrapper: right after ls-remote answers, someone pushes to af/remote-race.
        real_git = shutil.which("git")
        (self.bin / "git").write_text(
            "#!/bin/sh\n"
            f"{real_git} \"$@\"; code=$?\n"
            "for arg in \"$@\"; do [ \"$arg\" = ls-remote ] && "
            f"{real_git} -C {origin} update-ref refs/heads/af/remote-race {late}; done\n"
            "exit $code\n")
        (self.bin / "git").chmod(0o755)

        removed = self.remove("remote-race")

        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(json.loads(removed.stdout)["remote_branch"].startswith("kept: "))
        self.assertEqual(git(origin, "rev-parse", "refs/heads/af/remote-race"), late)

    def test_remove_does_not_delete_a_tip_that_moves_after_the_merge_proof(self):
        origin = self.add_origin()
        worktree, head = self.merged_flow_with_remote_branch("proof-race")
        # B has A's tree, so the worktree stays clean while the branch moves to it.
        git(worktree, "commit", "-q", "--allow-empty", "-m", "late")
        late = git(worktree, "rev-parse", "HEAD")
        git(worktree, "push", "-q", "origin", f"{late}:refs/heads/late-work")
        git(worktree, "reset", "-q", "--hard", head)
        real_git = shutil.which("git")
        # The fake gh proves A merged, but advances af/proof-race to B (locally and on origin) first.
        (self.bin / "gh").write_text(
            "#!/bin/sh\n"
            f"{real_git} -C {self.repo} update-ref refs/heads/af/proof-race {late}\n"
            f"{real_git} -C {origin} update-ref refs/heads/af/proof-race {late}\n"
            f"printf '%s' '{json.dumps({'state': 'MERGED', 'headRefOid': head})}'\n")

        removed = self.remove("proof-race")

        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("moved after its merge was proven", removed.stderr)
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/af/proof-race"), late)
        self.assertEqual(git(origin, "rev-parse", "refs/heads/af/proof-race"), late)

    def test_force_remove_never_touches_the_remote_branch(self):
        origin = self.add_origin()
        worktree = Path(json.loads(self.run_af("worktree", "create", "--repo", str(self.repo),
                                               "--flow-id", "remote-force").stdout)["path"])
        self.commit_in(worktree, "feature.txt")
        git(worktree, "push", "-q", "origin", "af/remote-force")

        removed = self.remove("remote-force", "--force")

        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(json.loads(removed.stdout)["remote_branch"].startswith("kept: "))
        self.assertEqual(self.remote_heads(origin), "af/remote-force")

    def test_remove_fails_closed_unless_github_proves_the_same_head_merged(self):
        created = self.run_af("worktree", "create", "--repo", str(self.repo), "--flow-id", "unproven")
        worktree = Path(json.loads(created.stdout)["path"])
        head = self.commit_in(worktree, "feature.txt")
        self.squash_merge("unproven")
        cases = [("OPEN", head, 0), ("MERGED", "0" * 40, 0), ("MERGED", head, 1)]
        for state, reported, status in cases:
            with self.subTest(state=state, reported=reported, status=status):
                self.gh_reports(state, reported)
                self.env["FAKE_GH_EXIT"] = str(status)
                removed = self.remove("unproven")
                self.assertNotEqual(removed.returncode, 0)
                self.assertIn("not merged", removed.stderr)
                self.assertTrue(worktree.exists())
        (self.bin / "gh").unlink()
        tools = self.base / "no-gh"
        tools.mkdir()
        for name in ("bash", "python3", "git", "dirname", "env"):
            (tools / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(tools)
        missing = self.remove("unproven")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("not merged", missing.stderr)
        self.assertTrue(worktree.exists())

    def test_remove_reused_flow_keeps_the_worktree_and_restores_its_branch(self):
        app = self.app_worktree()
        self.assertEqual(self.reuse(app, "reuse-done").returncode, 0)
        head = self.commit_in(app, "feature.txt")
        self.squash_merge("reuse-done")
        self.gh_reports("MERGED", head)
        removed = self.remove("reuse-done")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(app.is_dir())
        self.assertIn(str(app.resolve()), git(self.repo, "worktree", "list"))
        self.assertEqual(git(app, "branch", "--show-current"), "claude/app")
        self.assertEqual(git(self.repo, "branch", "--list", "af/reuse-done"), "")

    def test_remove_reused_flow_never_overwrites_an_ignored_file_on_restore(self):
        app = self.app_worktree()
        self.commit_in(app, ".env")  # the session branch tracks .env; the flow ignores its own local copy
        self.assertEqual(self.reuse(app, "reuse-env").returncode, 0)
        (app / ".gitignore").write_text(".env\n")
        git(app, "rm", "-q", "--cached", ".env")
        git(app, "add", ".gitignore")
        git(app, "commit", "-qm", "ignore .env")
        head = git(app, "rev-parse", "HEAD")
        (app / ".env").write_text("local secret\n")
        self.squash_merge("reuse-env")
        self.gh_reports("MERGED", head)
        removed = self.remove("reuse-env")
        self.assertNotEqual(removed.returncode, 0)
        self.assertEqual((app / ".env").read_text(), "local secret\n")
        self.assertEqual(git(app, "branch", "--show-current"), "af/reuse-env")

    def set_origin_head(self, name="trunk"):
        git(self.repo, "remote", "add", "origin", str(self.base / "missing.git"))
        git(self.repo, "update-ref", f"refs/remotes/origin/{name}", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{name}")

    def test_reuse_current_bases_the_flow_branch_on_the_origin_default_branch(self):
        self.set_origin_head()
        git(self.repo, "branch", "other", "HEAD")
        app = self.app_worktree()
        git(app, "branch", "--set-upstream-to", "other")
        self.assertEqual(self.reuse(app, "reuse-base").returncode, 0)
        self.assertEqual(git(app, "rev-parse", "--symbolic-full-name", "af/reuse-base@{upstream}"),
                         "refs/remotes/origin/trunk")

    def test_remove_reused_flow_merged_into_origin_default_branch_needs_no_force(self):
        self.set_origin_head()
        app = self.app_worktree()
        self.assertEqual(self.reuse(app, "reuse-ff").returncode, 0)
        tip = self.commit_in(app, "feature.txt")
        git(self.repo, "update-ref", "refs/remotes/origin/trunk", tip)
        removed = self.remove("reuse-ff")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(app.is_dir())
        self.assertEqual(git(app, "branch", "--show-current"), "claude/app")
        self.assertEqual(git(self.repo, "branch", "--list", "af/reuse-ff"), "")

    def test_reuse_current_without_origin_head_keeps_the_original_branch_upstream(self):
        git(self.repo, "remote", "add", "origin", str(self.base / "missing.git"))
        git(self.repo, "branch", "other", "HEAD")
        tracked = self.app_worktree("tracked")
        git(tracked, "branch", "--set-upstream-to", "other")
        self.assertEqual(self.reuse(tracked, "reuse-old").returncode, 0)
        self.assertEqual(git(tracked, "rev-parse", "--symbolic-full-name", "af/reuse-old@{upstream}"),
                         "refs/heads/other")
        bare = self.app_worktree("bare")
        self.assertEqual(self.reuse(bare, "reuse-none").returncode, 0)
        self.assertEqual(git(bare, "for-each-ref", "--format=%(upstream)", "refs/heads/af/reuse-none"), "")

    def test_force_remove_of_reused_flow_never_discards_worktree_changes(self):
        app = self.app_worktree()
        self.assertEqual(self.reuse(app, "reuse-dirty").returncode, 0)
        (app / "work.txt").write_text("unsaved\n")
        removed = self.remove("reuse-dirty", "--force")
        self.assertNotEqual(removed.returncode, 0)
        self.assertTrue((app / "work.txt").is_file())
        self.assertEqual(git(app, "branch", "--show-current"), "af/reuse-dirty")

    def start_sibling(self, flow_id):
        created = self.run_af("worktree", "create", "--repo", str(self.repo), "--flow-id", flow_id)
        worktree = Path(json.loads(created.stdout)["path"])
        (self.repo / "af.config.json").write_text("{}\n")
        started = self.run_af("state", "start", "--repo", str(worktree), "--flow-id", flow_id,
                              "--base-sha", self.checkout_sha, "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        return worktree, Path(json.loads(started.stdout)["state_path"])

    def test_remove_fails_closed_when_record_and_branch_marker_disagree_on_reuse(self):
        worktree, state_path = self.start_sibling("lost-marker")
        record = json.loads(state_path.read_text())
        record.update({"reused": True, "original_branch": "claude/app"})
        state_path.write_text(json.dumps(record))
        removed = self.remove("lost-marker", "--force")
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("disagree", removed.stderr)
        self.assertTrue(worktree.is_dir())
        self.assertEqual(git(worktree, "branch", "--show-current"), "af/lost-marker")

        record.pop("reused"); record.pop("original_branch")
        state_path.write_text(json.dumps(record))
        git(self.repo, "config", "branch.af/lost-marker.afReusedFrom", "claude/app")
        removed = self.remove("lost-marker", "--force")
        self.assertNotEqual(removed.returncode, 0)
        self.assertIn("disagree", removed.stderr)
        self.assertTrue(worktree.is_dir())

    # Where a new flow starts

    def create_flow(self, flow_id, *extra, repo=None):
        return self.run_af("worktree", "create", "--repo", str(repo or self.repo), "--flow-id", flow_id, *extra)

    def created(self, flow_id, *extra, repo=None):
        result = self.create_flow(flow_id, *extra, repo=repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stderr

    def origin_on_main(self):
        """origin's default branch is main, and the primary checkout has it as origin/main and origin/HEAD."""
        git(self.repo, "branch", "-M", "main")
        origin = self.add_origin()
        git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        return origin

    def land(self, origin, name, branch="main"):
        """A commit lands on the remote; nothing in self.repo learns about it."""
        other = self.base / "other-clone"
        if not other.exists():
            git(self.base, "clone", "-q", str(origin), str(other))
            git(other, "config", "user.email", "other@example.invalid")
            git(other, "config", "user.name", "Other")
        sha = self.commit_in(other, name)
        git(other, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    def short(self, sha):
        return git(self.repo, "rev-parse", "--short", sha)

    def local_state(self):
        return (git(self.repo, "for-each-ref", "refs/heads/main"), git(self.repo, "symbolic-ref", "HEAD"),
                git(self.repo, "rev-parse", "HEAD"), git(self.repo, "ls-files", "-s"),
                git(self.repo, "status", "--porcelain", "--ignored"), sorted(path.name for path in self.repo.iterdir()))

    def upstream(self, flow_id):
        return tuple(git(self.repo, "config", "--get-all", f"branch.af/{flow_id}.{key}") for key in ("remote", "merge"))

    def assert_nothing_created(self, flow_id):
        self.assertEqual(git(self.repo, "for-each-ref", f"refs/heads/af/{flow_id}"), "")
        self.assertFalse((self.base / f"project-{flow_id}").exists())
        config = subprocess.run(["git", "-C", str(self.repo), "config", "--get-regexp", rf"^branch\.af/{flow_id}\."],
                                text=True, stdout=subprocess.PIPE)
        self.assertEqual(config.stdout, "")

    def log_network(self):
        """PATH wrapper that logs every ls-remote and fetch."""
        log = self.base / "network-log"
        (self.bin / "git").write_text("#!/bin/sh\n"
                                      f"for arg in \"$@\"; do case \"$arg\" in ls-remote|fetch) echo \"$arg\" >> '{log}';; esac; done\n"
                                      f"exec '{shutil.which('git')}' \"$@\"\n")
        (self.bin / "git").chmod(0o755)
        return log

    def test_create_starts_at_the_fetched_remote_default_branch(self):
        origin = self.origin_on_main()
        landed = self.land(origin, "landed.txt")
        before = self.local_state()
        record, stderr = self.created("fresh")
        worktree = Path(record["path"])
        self.assertEqual((record["base_sha"], record["base_from"]), (landed, "origin/main (fetched)"))
        self.assertEqual((record["flow_id"], record["branch"]), ("fresh", "af/fresh"))
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), landed)
        self.assertTrue((worktree / "landed.txt").is_file())
        self.assertEqual(stderr, "")
        self.assertEqual(self.local_state(), before)
        self.assertEqual(self.upstream("fresh"), ("origin", "refs/heads/main"))

        (self.base / "af.config.json").write_text("{}\n")
        started = self.run_af("state", "start", "--repo", str(worktree), "--flow-id", "fresh", "--config",
                              str(self.base / "af.config.json"), "--base-sha", record["base_sha"], "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual(json.loads(started.stdout)["base_sha"], landed)

    def test_an_empty_flow_is_removed_without_force_while_local_main_is_behind(self):
        origin = self.origin_on_main()
        self.land(origin, "landed.txt")
        (self.base / "af.config.json").write_text("{}\n")
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                flow_id = f"empty-{recorded}".lower()
                record, _ = self.created(flow_id)
                if recorded:
                    started = self.run_af("state", "start", "--repo", record["path"], "--flow-id", flow_id, "--config",
                                          str(self.base / "af.config.json"), "--base-sha", record["base_sha"], "--chain", "tdd")
                    self.assertEqual(started.returncode, 0, started.stderr)
                    path = Path(json.loads(started.stdout)["state_path"])
                    path.write_text(json.dumps({**json.loads(path.read_text()), "status": "complete"}))
                removed = self.remove(flow_id)
                self.assertEqual(removed.returncode, 0, removed.stderr)
                self.assertFalse(Path(record["path"]).exists())

    def test_create_uses_the_only_remote_whatever_its_name(self):
        origin = self.origin_on_main()
        git(self.repo, "remote", "rename", "origin", "upstream")
        landed = self.land(origin, "landed.txt")
        record, _ = self.created("only-remote")
        self.assertEqual((record["base_sha"], record["base_from"]), (landed, "upstream/main (fetched)"))
        self.assertEqual(self.upstream("only-remote"), ("upstream", "refs/heads/main"))

    def test_create_without_a_remote_starts_at_the_primary_head_silently(self):
        git(self.repo, "branch", "-M", "main")
        record, stderr = self.created("no-remote")
        self.assertEqual((record["base_sha"], record["base_from"], stderr), (self.checkout_sha, "HEAD of main", ""))
        self.assertEqual(self.upstream("no-remote"), (".", "refs/heads/main"))
        git(self.repo, "switch", "-q", "--detach")
        record, stderr = self.created("detached")
        self.assertEqual((record["base_sha"], record["base_from"], stderr), (self.checkout_sha, "HEAD (detached)", ""))

    def test_an_unreachable_remote_falls_back_to_the_last_fetched_default_branch(self):
        origin = self.origin_on_main()
        fetched = self.land(origin, "fetched.txt")
        git(self.repo, "fetch", "-q", "origin")
        self.land(origin, "never-seen.txt")
        origin.rename(self.base / "gone.git")
        for flow_id, reuse in (("offline", False), ("offline-reuse", True)):
            with self.subTest(reuse=reuse):
                app = self.app_worktree() if reuse else None
                record, stderr = self.created(flow_id, *(["--reuse-current"] if reuse else []), repo=app)
                self.assertEqual((record["base_sha"], record["base_from"]), (fetched, "origin/main (last fetched; may be old)"))
                self.assertEqual(git(Path(record["path"]), "rev-parse", "HEAD"), fetched)
                self.assertEqual(self.upstream(flow_id), ("origin", "refs/heads/main"))
                self.assertEqual(len(stderr.splitlines()), 1, stderr)
                self.assertTrue(stderr.startswith("af: warning: "), stderr)
                self.assertIn("does not appear to be a git repository", stderr)
                self.assertIn(f"starts at origin/main (last fetched; may be old) {self.short(fetched)}", stderr)

    def test_an_unusable_remote_without_a_known_default_branch_falls_back_to_the_primary_head(self):
        git(self.repo, "branch", "-M", "main")
        empty, detached = self.base / "empty.git", self.base / "detached.git"
        for path in (empty, detached): git(self.base, "init", "-q", "--bare", str(path))
        git(self.repo, "push", "-q", str(detached), "main")
        git(detached, "update-ref", "--no-deref", "HEAD", self.checkout_sha)
        cases = (("missing", {"origin": self.base / "missing.git"}, "does not appear to be a git repository"),
                 ("empty", {"origin": empty}, "origin does not report a default branch"),
                 ("no-default", {"origin": detached}, "origin does not report a default branch"),
                 ("several", {"fork": detached, "upstream": detached}, "several remotes and none is named origin"))
        for flow_id, remotes, reason in cases:
            with self.subTest(flow_id=flow_id):
                for name, path in remotes.items(): git(self.repo, "remote", "add", name, str(path))
                record, stderr = self.created(flow_id)
                for name in remotes: git(self.repo, "remote", "remove", name)
                self.assertEqual((record["base_sha"], record["base_from"]), (self.checkout_sha, "HEAD of main"))
                self.assertEqual(self.upstream(flow_id), (".", "refs/heads/main"))
                self.assertEqual(len(stderr.splitlines()), 1, stderr)
                self.assertTrue(stderr.startswith("af: warning: "), stderr)
                self.assertIn(reason, stderr)
                self.assertIn(f"starts at HEAD of main {self.short(self.checkout_sha)}", stderr)

    def test_a_remote_that_times_out_falls_back_with_a_warning(self):
        self.origin_on_main()
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        import worktree
        real = subprocess.run
        def run(command, **options):
            if "ls-remote" in command: raise subprocess.TimeoutExpired("git ls-remote", 60)
            return real(command, **options)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(worktree.subprocess, "run", run), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            worktree.create(str(self.repo), "slow")
        self.assertEqual(json.loads(out.getvalue())["base_from"], "origin/main (last fetched; may be old)")
        self.assertIn("timed out after 60 seconds", err.getvalue())
        self.assertIn(self.short(self.checkout_sha), err.getvalue())

    def test_base_starts_exactly_there_without_the_network(self):
        origin = self.origin_on_main()
        self.land(origin, "landed.txt")
        git(self.repo, "tag", "v1.2")
        self.commit_in(self.repo, "local.txt")
        app = self.app_worktree()
        stacked = self.commit_in(app, "stacked.txt")
        log = self.log_network()
        for flow_id, base, repo, expected in (("tagged", "v1.2", self.repo, self.checkout_sha), ("stacked", "claude/app", self.repo, stacked),
                                              ("linked", "HEAD", app, stacked)):
            with self.subTest(flow_id=flow_id):
                record, stderr = self.created(flow_id, "--base", base, repo=repo)
                self.assertEqual((record["base_sha"], record["base_from"], stderr), (expected, f"--base {base}", ""))
                self.assertEqual(git(Path(record["path"]), "rev-parse", "HEAD"), expected)
                self.assertEqual(self.upstream(flow_id), ("origin", "refs/heads/main"))
        # Explicit wins for a reused worktree too, even though its HEAD has commits of its own.
        record, stderr = self.created("reused-base", "--reuse-current", "--base", "v1.2", repo=app)
        self.assertEqual((record["base_sha"], record["base_from"], stderr), (self.checkout_sha, "--base v1.2", ""))
        self.assertEqual(git(app, "rev-parse", "HEAD"), self.checkout_sha)
        self.assertEqual(git(self.repo, "rev-parse", "claude/app"), stacked)
        self.assertFalse(log.exists())

    def test_reuse_current_base_refuses_to_leave_commits_on_no_branch_tag_or_remote_branch(self):
        self.origin_on_main()
        app, other = self.app_worktree(), self.app_worktree("other")
        for worktree in (app, other): git(worktree, "switch", "-q", "--detach")
        orphan, other_orphan = self.commit_in(app, "orphan.txt"), self.commit_in(other, "other.txt")
        for stashed in (False, True):
            with self.subTest(stashed=stashed):
                if stashed:
                    (app / "loose.txt").write_text("loose\n")
                    git(app, "stash", "push", "-q", "-u")
                    self.assertEqual(git(app, "for-each-ref", "--format=%(refname)", "--contains", "HEAD"), "refs/stash")
                result = self.create_flow("orphan", "--reuse-current", "--base", "main", repo=app)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"detached HEAD {self.short(orphan)} has commits on no branch, tag or remote branch; "
                              "run git branch <name> first", result.stderr)
                self.assertEqual((git(app, "rev-parse", "HEAD"), git(app, "branch", "--show-current")), (orphan, ""))
                self.assert_nothing_created("orphan")

        for flow_id, ref in (("branch", "refs/heads/keep"), ("tag", "refs/tags/keep"), ("remote", "refs/remotes/fork/keep")):
            with self.subTest(ref=ref):
                git(app, "switch", "-q", "--detach", orphan)
                git(app, "update-ref", ref, orphan)
                record, _ = self.created(flow_id, "--reuse-current", "--base", "main", repo=app)
                self.assertEqual((record["base_sha"], git(app, "rev-parse", ref)), (self.checkout_sha, orphan))
                git(app, "update-ref", "-d", ref)
        # A base that contains HEAD keeps its commits in the flow, so no other ref is needed.
        record, _ = self.created("other", "--reuse-current", "--base", "HEAD", repo=other)
        self.assertEqual(record["base_sha"], other_orphan)

    def test_an_unknown_base_fails_before_anything_is_created(self):
        self.origin_on_main()
        app = self.app_worktree()
        log = self.log_network()
        for base in ("no-such-rev", "", "--all", "HEAD:README.md"):
            for extra, repo in (((), self.repo), (("--reuse-current",), app)):
                with self.subTest(base=base, extra=extra):
                    result = self.create_flow("unknown", f"--base={base}", *extra, repo=repo)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("is not a commit", result.stderr)
                    self.assert_nothing_created("unknown")
                    self.assertEqual(git(app, "branch", "--show-current"), "claude/app")
        self.assertFalse(log.exists())

    def test_a_local_repository_without_commits(self):
        origin = self.origin_on_main()
        project, self.repo = self.repo, self.base / "unborn"
        git(self.base, "init", "-q", "-b", "main", str(self.repo))
        result = self.create_flow("unborn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no commits yet: make a first commit", result.stderr)
        self.assert_nothing_created("unborn")
        self.assertFalse((self.base / "unborn-unborn").exists())

        git(self.repo, "remote", "add", "origin", str(self.base / "missing.git"))
        result = self.create_flow("unborn")
        self.assertIn("no commits yet: make a first commit", result.stderr)
        self.assertIn("does not appear to be a git repository", result.stderr)
        self.assertFalse((self.base / "unborn-unborn").exists())

        git(self.repo, "remote", "set-url", "origin", str(origin))
        record, stderr = self.created("unborn")
        self.assertEqual((record["base_sha"], record["base_from"], stderr), (self.checkout_sha, "origin/main (fetched)", ""))
        self.assertEqual(git(self.repo, "for-each-ref", "refs/heads/main"), "")
        self.assertEqual(sorted(path.name for path in self.repo.iterdir()), [".git"])
        self.repo = project

    def test_create_warns_about_local_commits_it_leaves_out(self):
        origin = self.origin_on_main()
        landed = self.land(origin, "landed.txt")
        local = self.commit_in(self.repo, "local.txt")
        before = self.local_state()
        record, stderr = self.created("ahead")
        self.assertEqual(record["base_sha"], landed)
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertTrue(stderr.startswith("af: warning: HEAD of main has 1 commit"), stderr)
        self.assertIn(f"starts at origin/main (fetched) {self.short(landed)}", stderr)
        self.assertIn("--base HEAD starts from them", stderr)
        self.assertEqual(self.local_state(), before)
        # From a linked worktree --base HEAD would mean that worktree, so the advice names the commit instead.
        _, stderr = self.created("ahead-linked", repo=self.app_worktree())
        self.assertIn(f"--base {self.short(local)} starts from them", stderr)
        self.assertEqual(self.created("ahead-base", "--base", "HEAD")[1], "")

    def test_reuse_current_behind_the_remote_starts_at_the_remote(self):
        origin = self.origin_on_main()
        landed = self.land(origin, "landed.txt")
        app = self.app_worktree()
        before = self.local_state()
        record, stderr = self.created("reuse-behind", "--reuse-current", repo=app)
        self.assertEqual((record["base_sha"], record["base_from"], stderr), (landed, "origin/main (fetched)", ""))
        self.assertEqual((record["reused"], record["original_branch"]), (True, "claude/app"))
        self.assertEqual((git(app, "rev-parse", "HEAD"), git(app, "status", "--porcelain")), (landed, ""))
        self.assertEqual(git(self.repo, "rev-parse", "claude/app"), self.checkout_sha)
        self.assertEqual(self.upstream("reuse-behind"), ("origin", "refs/heads/main"))
        self.assertEqual(self.local_state(), before)

    def test_reuse_current_keeps_a_head_with_its_own_commits(self):
        origin = self.origin_on_main()
        self.land(origin, "landed.txt")
        app = self.app_worktree()
        own = self.commit_in(app, "own.txt")
        record, stderr = self.created("reuse-ahead", "--reuse-current", repo=app)
        self.assertEqual((record["base_sha"], record["base_from"]), (own, "HEAD of claude/app"))
        self.assertEqual((git(app, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "claude/app")), (own, own))
        self.assertEqual(self.upstream("reuse-ahead"), ("origin", "refs/heads/main"))
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertTrue(stderr.startswith("af: warning: HEAD of claude/app has 1 commit"), stderr)
        self.assertIn(f"starts at HEAD of claude/app {self.short(own)}", stderr)

    def test_reuse_current_never_overwrites_an_ignored_file(self):
        origin = self.origin_on_main()
        self.land(origin, ".env")
        app = self.app_worktree()
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text(".env\n")
        (app / ".env").write_text("local secret\n")
        result = self.create_flow("reuse-ignored", "--reuse-current", repo=app)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".env", result.stderr)
        self.assertEqual((app / ".env").read_text(), "local secret\n")
        self.assertEqual((git(app, "branch", "--show-current"), git(app, "rev-parse", "HEAD")), ("claude/app", self.checkout_sha))
        self.assert_nothing_created("reuse-ignored")

    def test_a_single_branch_clone_gets_a_complete_flow(self):
        origin = self.origin_on_main()
        landed = self.land(origin, "landed.txt")
        git(self.repo, "config", "remote.origin.fetch", "+refs/heads/feature:refs/remotes/origin/feature")
        record, stderr = self.created("single")
        self.assertEqual((record["base_sha"], stderr), (landed, ""))
        self.assertEqual(self.upstream("single"), ("origin", "refs/heads/main"))
        reused, _ = self.created("single-reuse", "--reuse-current", repo=self.app_worktree())
        self.assertEqual(reused["base_sha"], landed)
        self.assertEqual(self.upstream("single-reuse"), ("origin", "refs/heads/main"))

    def test_a_mirror_refspec_never_moves_a_local_branch(self):
        origin = self.origin_on_main()
        git(self.repo, "switch", "-q", "-c", "elsewhere")
        git(self.repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
        landed = self.land(origin, "landed.txt")
        before = self.local_state()
        record, _ = self.created("mirror")
        self.assertEqual(record["base_sha"], landed)
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/main"), self.checkout_sha)
        self.assertEqual(self.local_state(), before)

    def test_create_warns_when_the_local_origin_head_is_outdated(self):
        origin = self.origin_on_main()
        landed = self.land(origin, "landed.txt", branch="trunk")
        git(origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        record, stderr = self.created("renamed")
        self.assertEqual((record["base_sha"], record["base_from"]), (landed, "origin/trunk (fetched)"))
        self.assertEqual(self.upstream("renamed"), ("origin", "refs/heads/trunk"))
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertTrue(stderr.startswith("af: warning: "), stderr)
        self.assertIn(self.short(landed), stderr)
        self.assertIn("git remote set-head origin --auto", stderr)
        self.assertEqual(git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD"), "refs/remotes/origin/main")
        # Also when the primary checkout already sits at that commit.
        git(self.repo, "merge", "-q", "--ff-only", "refs/remotes/origin/trunk")
        self.assertIn("git remote set-head origin --auto", self.created("renamed-current")[1])


if __name__ == "__main__":
    unittest.main()
