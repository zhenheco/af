import fcntl
import json
import hashlib
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import cleanup as cleanup_module
import cloud_writer
from state import edit_flow
from worktree import flow_path


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


class CleanupCommandTests(unittest.TestCase):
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
        self.common_dir = Path(git(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.flows = self.common_dir / ".af" / "flows"
        self.flows.mkdir(parents=True)
        self.config = self.base / "af.config.json"
        self.config.write_text(json.dumps({"record_retention": {
            "archive_after_days": 30, "archive_dir": "archive", "delete_after_days": 180
        }}))

    def tearDown(self):
        self.temp.cleanup()

    def write_record(self, flow_id, age_days):
        created = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
        path = self.flows / f"{flow_id}.json"
        path.write_text(json.dumps({"version": 1, "flow_id": flow_id, "created_at": created,
                                    "updated_at": created, "status": "complete", "steps": []}))
        return path

    def write_logs(self, flow_id, base):
        folder = base / flow_id
        folder.mkdir(parents=True)
        out = folder / "tdd-1-20261015T000000.000000Z.out.log"
        err = folder / "tdd-1-20261015T000000.000000Z.err.log"
        out.write_text("worker output\n")
        err.write_text("worker error\n")
        return out, err

    def run_af(self, *args):
        return subprocess.run([str(ROOT / "bin" / "af"), *args], cwd=self.repo, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_archives_after_threshold_and_deletes_after_retention(self):
        archiveable = self.write_record("archive-me", 40)
        expired = self.write_record("delete-me", 181)
        recent = self.write_record("keep-me", 5)
        repo_key = f"project-{hashlib.sha256(str(self.common_dir.resolve()).encode()).hexdigest()[:12]}"
        already_archived = self.common_dir / ".af" / "archive" / repo_key / "delete-archived.json"
        already_archived.parent.mkdir(parents=True)
        expired_at = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
        already_archived.write_text(json.dumps({"version": 1, "flow_id": "delete-archived",
                                                "status": "complete", "steps": [],
                                                "created_at": expired_at, "updated_at": expired_at}))
        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        archive = self.common_dir / ".af" / "archive" / repo_key / "archive-me.json"
        self.assertEqual(record["moved"], ["archive-me"])
        self.assertEqual(set(record["deleted"]), {"delete-me", "delete-archived"})
        self.assertTrue(archive.is_file())
        self.assertFalse(archiveable.exists())
        self.assertFalse(expired.exists())
        self.assertFalse(already_archived.exists())
        self.assertTrue(recent.is_file())

    def test_no_archive_directory_keeps_records_until_delete_age(self):
        old_config = self.base / "no-archive.json"
        old_config.write_text(json.dumps({"record_retention": {
            "archive_after_days": 10, "archive_dir": None, "delete_after_days": 90
        }}))
        keep = self.write_record("keep-unarchived", 40)
        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(old_config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["moved"], [])
        self.assertTrue(keep.is_file())

    def test_cleanup_never_archives_or_deletes_an_expired_active_record(self):
        active = self.write_record("expired-active", 200)
        record = json.loads(active.read_text())
        record["status"] = "active"
        active.write_text(json.dumps(record))
        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertNotIn("expired-active", report["moved"])
        self.assertNotIn("expired-active", report["deleted"])
        self.assertNotIn("skipped", report)
        self.assertTrue(active.is_file())

    def test_cleanup_archives_and_deletes_flow_logs_with_their_records(self):
        archiveable = self.write_record("archive-with-logs", 40)
        archived_logs = self.write_logs("archive-with-logs", self.common_dir / ".af" / "logs")
        expired = self.write_record("delete-with-logs", 181)
        expired_logs = self.write_logs("delete-with-logs", self.common_dir / ".af" / "logs")

        active = self.write_record("active-with-logs", 181)
        active_logs = self.write_logs("active-with-logs", self.common_dir / ".af" / "logs")
        record = json.loads(active.read_text())
        record["status"] = "active"
        active.write_text(json.dumps(record))

        result = self.run_af("cleanup", "--repo", self.repo, "--config", self.config)
        self.assertEqual(result.returncode, 0, result.stderr)
        key = f"project-{hashlib.sha256(str(self.common_dir.resolve()).encode()).hexdigest()[:12]}"
        archive = self.common_dir / ".af" / "archive" / key
        self.assertTrue((archive / "archive-with-logs.json").is_file())
        saved_logs = archive / "archive-with-logs.logs"
        self.assertTrue((saved_logs / archived_logs[0].name).is_file())
        self.assertFalse((self.common_dir / ".af" / "logs" / "archive-with-logs").exists())
        self.assertFalse(expired.exists())
        self.assertFalse((self.common_dir / ".af" / "logs" / "delete-with-logs").exists())
        self.assertTrue(active.exists())
        self.assertTrue((self.common_dir / ".af" / "logs" / "active-with-logs" /
                         active_logs[0].name).is_file())

    def test_cleanup_archives_and_deletes_flow_evidence_with_their_records(self):
        evidence = self.common_dir / ".af" / "evidence"
        self.write_record("archive-evidence", 40)
        self.write_logs("archive-evidence", evidence)
        self.write_record("delete-evidence", 181)
        self.write_logs("delete-evidence", evidence)
        result = self.run_af("cleanup", "--repo", self.repo, "--config", self.config)
        self.assertEqual(result.returncode, 0, result.stderr)
        key = f"project-{hashlib.sha256(str(self.common_dir.resolve()).encode()).hexdigest()[:12]}"
        archive = self.common_dir / ".af" / "archive" / key
        self.assertTrue((archive / "archive-evidence.evidence").is_dir())
        self.assertFalse((evidence / "archive-evidence").exists())
        self.assertFalse((evidence / "delete-evidence").exists())

    def flow_worktree(self, flow_id, status, age_days=1):
        created = self.run_af("worktree", "create", "--repo", str(self.repo), "--flow-id", flow_id)
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = Path(json.loads(created.stdout)["path"])
        (worktree / f"{flow_id}.txt").write_text("change\n")
        git(worktree, "add", ".")
        git(worktree, "commit", "-qm", flow_id)
        record = json.loads(self.write_record(flow_id, age_days).read_text())
        record.update({"status": status, "worktree_path": str(worktree)})
        (self.flows / f"{flow_id}.json").write_text(json.dumps(record))
        return worktree

    def fake_merged_gh(self, *branches):
        bin_dir = self.base / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "gh").write_text("#!/bin/sh\n"
                                    "case \" $FAKE_GH_MERGED \" in *\" $3 \"*) state=MERGED ;; *) state=OPEN ;; esac\n"
                                    "printf '{\"state\":\"%s\",\"headRefOid\":\"%s\"}' \"$state\" "
                                    "\"$(git rev-parse \"refs/heads/$3\")\"\n")
        (bin_dir / "gh").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        self.env["FAKE_GH_MERGED"] = " ".join(branches)
        return bin_dir

    def cleanup_worktrees(self, repo=None):
        result = self.run_af("cleanup", "--repo", str(repo or self.repo), "--config", str(self.config),
                             "--worktrees")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_worktrees_flag_removes_only_completed_flows_proven_merged(self):
        self.fake_merged_gh("af/merged-done")
        merged = self.flow_worktree("merged-done", "complete")
        open_pr = self.flow_worktree("open-done", "complete")
        active = self.flow_worktree("open-active", "active")

        plain = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config))
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("worktrees", json.loads(plain.stdout))
        self.assertTrue(merged.exists())

        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config),
                             "--worktrees")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)["worktrees"]
        self.assertEqual(report["removed"], ["merged-done"])
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["open-done"])
        self.assertIn("not merged", report["skipped"][0]["reason"])
        self.assertFalse(merged.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/merged-done"), "")
        self.assertTrue(open_pr.exists())
        self.assertTrue(active.exists())

        again = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config),
                            "--worktrees")
        self.assertEqual(json.loads(again.stdout)["worktrees"]["removed"], [])

    def test_worktrees_flag_deletes_the_remote_branch_of_merged_flows_only(self):
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        self.fake_merged_gh("af/merged-remote")
        merged = self.flow_worktree("merged-remote", "complete")
        open_pr = self.flow_worktree("open-remote", "complete")
        for worktree, flow_id in ((merged, "merged-remote"), (open_pr, "open-remote")):
            git(worktree, "push", "-q", "origin", f"af/{flow_id}")

        report = self.cleanup_worktrees()["worktrees"]

        self.assertEqual(report["removed"], ["merged-remote"])
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["open-remote"])
        self.assertEqual(git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/af/"),
                         "af/open-remote")

    def test_worktrees_flag_skips_a_pushed_unmerged_flow_and_keeps_its_remote_branch(self):
        origin = self.base / "origin.git"
        git(self.base, "init", "-q", "--bare", str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        self.fake_merged_gh()
        worktree = self.flow_worktree("pushed-open", "complete")
        git(worktree, "push", "-q", "-u", "origin", "af/pushed-open")

        report = self.cleanup_worktrees()["worktrees"]

        self.assertEqual(report["removed"], [])
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["pushed-open"])
        self.assertTrue(worktree.exists())
        self.assertEqual(git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/af/"),
                         "af/pushed-open")

    def test_worktrees_flag_keeps_expired_records_of_skipped_flows_for_retry(self):
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / "gh").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        worktree = self.flow_worktree("offline", "complete", age_days=200)
        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config),
                             "--worktrees")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([item["flow_id"] for item in report["worktrees"]["skipped"]], ["offline"])
        self.assertNotIn("offline", report["deleted"])
        self.assertTrue((self.flows / "offline.json").is_file())
        self.assertTrue(worktree.exists())

    def test_worktrees_flag_skips_records_whose_content_names_another_flow(self):
        self.fake_merged_gh("af/in-use")
        worktree = self.flow_worktree("in-use", "complete", age_days=200)
        record = json.loads((self.flows / "in-use.json").read_text())
        record["flow_id"] = "someone-else"
        (self.flows / "in-use.json").write_text(json.dumps(record))
        report = self.cleanup_worktrees()
        self.assertEqual(report["worktrees"]["removed"], [])
        self.assertEqual([item["flow_id"] for item in report["worktrees"]["skipped"]], ["in-use"])
        self.assertTrue(worktree.exists())
        self.assertTrue((self.flows / "in-use.json").is_file())

    def test_worktrees_flag_skips_flows_whose_branch_lookup_errors(self):
        bin_dir = self.fake_merged_gh("af/ref-error")
        worktree = self.flow_worktree("ref-error", "complete", age_days=200)
        real_git = shutil.which("git")
        (bin_dir / "git").write_text("#!/bin/sh\n"
                                     "for arg in \"$@\"; do [ \"$arg\" = show-ref ] && exit 128; done\n"
                                     f"exec {real_git} \"$@\"\n")
        (bin_dir / "git").chmod(0o755)
        report = self.cleanup_worktrees()
        self.assertEqual([item["flow_id"] for item in report["worktrees"]["skipped"]], ["ref-error"])
        self.assertTrue((self.flows / "ref-error.json").is_file())
        self.assertTrue(worktree.exists())

    def test_worktrees_flag_works_when_run_from_the_removed_flow_worktree(self):
        self.fake_merged_gh("af/from-inside")
        worktree = self.flow_worktree("from-inside", "complete")
        report = self.cleanup_worktrees(repo=worktree)
        self.assertEqual(report["worktrees"]["removed"], ["from-inside"])
        self.assertFalse(worktree.exists())

    def test_worktrees_flag_skips_a_flow_with_ignored_files_on_every_run(self):
        self.fake_merged_gh("af/expired-env")
        worktree = self.flow_worktree("expired-env", "complete", age_days=200)
        with open(self.common_dir / "info" / "exclude", "a") as exclude: exclude.write(".env\n")
        (worktree / ".env").write_text("SECRET=1\n")
        for _ in range(2):
            report = self.cleanup_worktrees()
            self.assertEqual(report["worktrees"]["removed"], [])
            [skipped] = [item for item in report["worktrees"]["skipped"] if item["flow_id"] == "expired-env"]
            self.assertIn("has ignored files (e.g. .env); remove manually", skipped["reason"])
            self.assertEqual((worktree / ".env").read_text(), "SECRET=1\n")
        self.assertIn(str(worktree), git(self.repo, "worktree", "list"))

    def test_worktrees_flag_keeps_skipped_records_past_the_archive_threshold(self):
        self.fake_merged_gh()
        self.flow_worktree("open-archive", "complete", age_days=40)
        report = self.cleanup_worktrees()
        self.assertEqual([item["flow_id"] for item in report["worktrees"]["skipped"]], ["open-archive"])
        self.assertNotIn("open-archive", report["moved"])
        self.assertTrue((self.flows / "open-archive.json").is_file())

    def record_status(self, flow_id):
        return json.loads((self.flows / f"{flow_id}.json").read_text())

    def test_worktrees_flag_closes_and_removes_an_active_flow_proven_merged(self):
        self.fake_merged_gh("af/merged-active")
        worktree = self.flow_worktree("merged-active", "active")
        tip = git(self.repo, "rev-parse", "refs/heads/af/merged-active")  # the commit is the PR-merged tip (fake gh reports it)
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(report["closed"], ["merged-active"])
        self.assertEqual(report["removed"], ["merged-active"])
        self.assertFalse(worktree.exists())
        self.assertEqual(git(self.repo, "branch", "--list", "af/merged-active"), "")
        # Not asserted: reachability. A merged-and-removed branch keeps no ref by design; cleanup only does not prune the object.
        git(self.repo, "cat-file", "-e", f"{tip}^{{commit}}")
        record = self.record_status("merged-active")
        self.assertEqual(record["status"], "complete")
        self.assertIn("closed_by_cleanup_at", record)

    def test_worktrees_flag_closes_and_removes_a_merged_flow_at_its_recorded_non_sibling_path(self):
        # Orca creates worktrees outside <repo>-<flow>; the sweep must use the record's worktree_path.
        self.fake_merged_gh("af/orca-path")
        worktree = self.base / "workspaces" / "repo-x" / "orca-path"
        worktree.parent.mkdir(parents=True)
        git(self.repo, "worktree", "add", "-q", "-b", "af/orca-path", str(worktree))
        (worktree / "orca-path.txt").write_text("change\n")
        git(worktree, "add", ".")
        git(worktree, "commit", "-qm", "orca-path")
        record = json.loads(self.write_record("orca-path", 1).read_text())
        record.update({"status": "active", "worktree_path": str(worktree)})
        (self.flows / "orca-path.json").write_text(json.dumps(record))
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(report["closed"], ["orca-path"], report)
        self.assertEqual(report["removed"], ["orca-path"], report)
        self.assertFalse(worktree.exists())
        self.assertEqual(self.record_status("orca-path")["status"], "complete")

    def test_worktrees_flag_ignores_a_non_string_recorded_path_and_uses_the_sibling(self):
        # A hand-edited record must not crash the sweep; like cleanup's lookup, fall back to <repo>-<flow>.
        self.fake_merged_gh("af/bad-path")
        worktree = self.flow_worktree("bad-path", "complete")
        record = json.loads((self.flows / "bad-path.json").read_text())
        record["worktree_path"] = 123
        (self.flows / "bad-path.json").write_text(json.dumps(record))
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(report["removed"], ["bad-path"], report)
        self.assertFalse(worktree.exists())

    def test_worktrees_flag_skips_a_flow_whose_status_fails_and_cleans_the_next(self):
        self.fake_merged_gh("af/a-corrupt", "af/b-fine")
        corrupt = self.flow_worktree("a-corrupt", "active")
        fine = self.flow_worktree("b-fine", "active")
        Path(git(corrupt, "rev-parse", "--path-format=absolute", "--git-path", "index")).write_bytes(b"garbage")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["a-corrupt"])
        self.assertEqual(report["removed"], ["b-fine"])
        self.assertTrue(corrupt.is_dir())
        self.assertFalse(fine.exists())

    def test_worktrees_flag_skips_a_flow_with_a_non_utf8_path_and_cleans_the_next(self):
        self.fake_merged_gh("af/a-active", "af/b-complete", "af/c-fine")
        bad = [self.flow_worktree("a-active", "active"), self.flow_worktree("b-complete", "complete")]
        fine = self.flow_worktree("c-fine", "active")
        for worktree in bad:  # an index entry whose name is not UTF-8 (macOS refuses such file names on disk)
            blob = subprocess.run(["git", "-C", str(worktree), "hash-object", "-w", "--stdin"], input=b"x",
                                  stdout=subprocess.PIPE, check=True).stdout.strip()
            subprocess.run([b"git", b"-C", os.fsencode(worktree), b"update-index", b"--add", b"--cacheinfo",
                            b"100644," + blob + b",bad\xff.txt"], check=True)
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(sorted(item["flow_id"] for item in report["skipped"]), ["a-active", "b-complete"])
        self.assertEqual(report["removed"], ["c-fine"])
        self.assertTrue(all(worktree.is_dir() for worktree in bad))
        self.assertFalse(fine.exists())

    def test_worktrees_flag_skips_a_merged_active_flow_whose_worktree_is_detached(self):
        self.fake_merged_gh("af/merged-detached")
        worktree = self.flow_worktree("merged-detached", "active")
        (worktree / "scratch.txt").write_text("uncommitted\n")
        git(worktree, "checkout", "-q", "--detach", "HEAD~1")
        before = (self.flows / "merged-detached.json").read_text()
        head = git(worktree, "rev-parse", "HEAD")
        tip = git(self.repo, "rev-parse", "refs/heads/af/merged-detached")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["merged-detached"])
        self.assertIn("not on the flow branch", report["skipped"][0]["reason"])
        self.assertTrue((worktree / "scratch.txt").exists())
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "rev-parse", "refs/heads/af/merged-detached"), tip)
        self.assertEqual((self.flows / "merged-detached.json").read_text(), before)

    def test_worktrees_flag_leaves_an_unmerged_active_flow_untouched(self):
        self.fake_merged_gh()
        worktree = self.flow_worktree("open-active", "active")
        before = (self.flows / "open-active.json").read_text()
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(report["closed"], [])
        self.assertEqual(report["removed"], [])
        self.assertTrue(worktree.exists())
        self.assertIn("af/open-active", git(self.repo, "branch", "--list", "af/open-active"))
        self.assertEqual((self.flows / "open-active.json").read_text(), before)

    def fresh_active_flow(self, flow_id):
        created = self.run_af("worktree", "create", "--repo", str(self.repo), "--flow-id", flow_id)
        self.assertEqual(created.returncode, 0, created.stderr)
        worktree = Path(json.loads(created.stdout)["path"])
        record = json.loads(self.write_record(flow_id, 1).read_text())
        record.update({"status": "active", "worktree_path": str(worktree)})
        (self.flows / f"{flow_id}.json").write_text(json.dumps(record))
        return worktree

    def assert_flow_untouched(self, flow_id, worktree, before):
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual((report["closed"], report["removed"], report["skipped"]), ([], [], []))
        self.assertTrue(worktree.exists())
        self.assertIn(f"af/{flow_id}", git(self.repo, "branch", "--list", f"af/{flow_id}"))
        self.assertEqual((self.flows / f"{flow_id}.json").read_text(), before)

    def test_worktrees_flag_leaves_a_just_started_active_flow_untouched(self):
        self.fake_merged_gh()
        worktree = self.fresh_active_flow("just-started")
        self.assert_flow_untouched("just-started", worktree, (self.flows / "just-started.json").read_text())

    def test_worktrees_flag_leaves_an_active_flow_fast_forwarded_locally_without_a_merged_pr(self):
        self.fake_merged_gh()
        worktree = self.flow_worktree("ff-local", "active")
        git(self.repo, "merge", "--ff-only", "af/ff-local")
        self.assert_flow_untouched("ff-local", worktree, (self.flows / "ff-local.json").read_text())

    def proof_gh(self, proven, action):
        # gh answers "MERGED at proven" on every call; the first call also runs `action` (cleanup's own proof lookup).
        bin_dir = self.base / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "gh").write_text(
            "#!/bin/sh\n"
            f"printf '{{\"state\":\"MERGED\",\"headRefOid\":\"%s\"}}' {proven}\n"
            f"[ -e '{self.base}/seen' ] && exit 0\n"
            f"touch '{self.base}/seen'\n"
            f"{action}\n")
        (bin_dir / "gh").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"

    def test_worktrees_flag_does_not_close_a_flow_whose_tip_moves_during_the_proof_call(self):
        worktree = self.flow_worktree("raced", "active")
        proven = git(self.repo, "rev-parse", "refs/heads/af/raced")
        self.proof_gh(proven, f"git -C '{worktree}' commit -q --allow-empty -m late")
        report = self.cleanup_worktrees()["worktrees"]
        late = git(self.repo, "rev-parse", "refs/heads/af/raced")
        self.assertNotEqual(late, proven)
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertTrue(worktree.exists())
        # The commit made during the call is still on the branch and in the worktree.
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), late)
        git(self.repo, "merge-base", "--is-ancestor", late, "refs/heads/af/raced")  # raises unless reachable
        self.assertEqual(self.record_status("raced")["status"], "active")

    def test_worktrees_flag_does_not_close_a_flow_that_turns_dirty_during_the_proof_call(self):
        worktree = self.flow_worktree("late-dirty", "active")
        proven = git(self.repo, "rev-parse", "refs/heads/af/late-dirty")
        self.proof_gh(proven, f"echo x > '{worktree}/scratch.txt'")
        for _ in range(2):
            report = self.cleanup_worktrees()["worktrees"]
            self.assertEqual((report["closed"], report["removed"]), ([], []))
            self.assertEqual([item["flow_id"] for item in report["skipped"]], ["late-dirty"])
            self.assertTrue((worktree / "scratch.txt").exists())
            self.assertEqual(git(worktree, "rev-parse", "HEAD"), proven)
            self.assertEqual(git(self.repo, "rev-parse", "refs/heads/af/late-dirty"), proven)
            self.assertEqual(self.record_status("late-dirty")["status"], "active")

    def test_worktrees_flag_does_not_close_a_flow_whose_branch_reappears_during_the_lookup(self):
        self.active_flow_with_branch_gone("gone-race")
        bin_dir = self.base / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "gh").write_text("#!/bin/sh\n"
                                    "printf '{\"state\":\"MERGED\",\"headRefName\":\"af/gone-race\"}'\n"
                                    f"git -C '{self.repo}' branch af/gone-race HEAD\n")
        (bin_dir / "gh").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(report["closed"], [])
        self.assertIn("af/gone-race", git(self.repo, "branch", "--list", "af/gone-race"))
        self.assertEqual(self.record_status("gone-race")["status"], "active")

    def test_worktrees_flag_reports_a_merged_active_flow_that_cannot_be_removed(self):
        self.fake_merged_gh("af/merged-dirty")
        worktree = self.flow_worktree("merged-dirty", "active")
        (worktree / "scratch.txt").write_text("uncommitted\n")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["merged-dirty"])
        self.assertTrue(worktree.exists())
        self.assertEqual(self.record_status("merged-dirty")["status"], "active")

    def gone_branch_gh(self, state, head):
        bin_dir = self.base / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "gh").write_text("#!/bin/sh\n"
                                    f"printf '{{\"state\":\"{state}\",\"headRefName\":\"{head}\"}}'\n")
        (bin_dir / "gh").chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"

    def active_flow_with_branch_gone(self, flow_id):
        self.write_record(flow_id, 1)
        record = self.record_status(flow_id)
        record["status"] = "active"
        (self.flows / f"{flow_id}.json").write_text(json.dumps(record))

    def test_worktrees_flag_closes_an_active_flow_whose_branch_is_gone_when_the_pr_merged(self):
        self.gone_branch_gh("MERGED", "af/gone-merged")
        self.active_flow_with_branch_gone("gone-merged")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual(report["closed"], ["gone-merged"])
        self.assertEqual(self.record_status("gone-merged")["status"], "complete")

    def cleanup_with_change_while_waiting(self, change):
        """Run cleanup in-process; `change` happens after the pre-lock work, just before the record lock is taken."""
        def edit_after_change(repo, flow_id):
            change()
            return edit_flow(repo, flow_id)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(cleanup_module, "edit_flow", edit_after_change):
            return cleanup_module.cleanup_worktrees(self.repo)

    def test_a_file_added_while_cleanup_waits_for_the_lock_keeps_the_flow_active(self):
        self.fake_merged_gh("af/late-file")
        worktree = self.flow_worktree("late-file", "active")
        report = self.cleanup_with_change_while_waiting(lambda: (worktree / "late.txt").write_text("keep me\n"))
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["late-file"])
        self.assertIn("has changes", report["skipped"][0]["reason"])
        self.assertEqual(self.record_status("late-file")["status"], "active")
        self.assertEqual((worktree / "late.txt").read_text(), "keep me\n")

    def test_a_worktree_registered_while_cleanup_waits_keeps_a_gone_branch_flow_active(self):
        self.gone_branch_gh("MERGED", "af/late-wt")
        self.active_flow_with_branch_gone("late-wt")
        target = flow_path(self.repo, "late-wt")
        report = self.cleanup_with_change_while_waiting(
            lambda: git(self.repo, "worktree", "add", "-q", "--detach", str(target)))
        self.assertEqual(report["closed"], [])
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["late-wt"])
        self.assertIn("worktree still exists", report["skipped"][0]["reason"])
        self.assertEqual(self.record_status("late-wt")["status"], "active")

    def test_worktrees_flag_does_not_close_a_gone_branch_flow_with_a_leftover_worktree(self):
        self.gone_branch_gh("MERGED", "af/gone-wt")
        worktree = self.flow_worktree("gone-wt", "active")
        (worktree / "scratch.txt").write_text("uncommitted\n")
        # Detach the worktree and drop the branch: it is gone, but the worktree is still registered.
        git(worktree, "checkout", "-q", "--detach")
        git(self.repo, "branch", "-D", "af/gone-wt")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["gone-wt"])
        self.assertIn("worktree still exists", report["skipped"][0]["reason"])
        self.assertTrue((worktree / "scratch.txt").exists())
        self.assertEqual(self.record_status("gone-wt")["status"], "active")

    def detached_reused_flow(self, flow_id):
        """An active flow made with --reuse-current, then detached: neither the sibling path nor on the flow branch."""
        app = self.base / f"app-{flow_id}"
        git(self.repo, "worktree", "add", "-q", "-b", f"feature-{flow_id}", str(app))
        created = self.run_af("worktree", "create", "--repo", str(app), "--flow-id", flow_id, "--reuse-current")
        self.assertEqual(created.returncode, 0, created.stderr)
        started = self.run_af("state", "start", "--repo", str(app), "--flow-id", flow_id,
                              "--base-sha", git(app, "rev-parse", "HEAD"), "--config", str(self.config),
                              "--chain", "tdd")
        self.assertEqual(started.returncode, 0, started.stderr)
        (app / "scratch.txt").write_text("uncommitted\n")
        git(app, "checkout", "-q", "--detach")
        return app

    def test_worktrees_flag_skips_a_merged_flow_whose_reused_worktree_was_detached(self):
        self.fake_merged_gh("af/reuse-kept")
        app = self.detached_reused_flow("reuse-kept")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["reuse-kept"])
        self.assertTrue((app / "scratch.txt").exists())
        self.assertEqual(self.record_status("reuse-kept")["status"], "active")

    def test_worktrees_flag_does_not_close_a_gone_branch_flow_whose_reused_worktree_is_listed(self):
        self.gone_branch_gh("MERGED", "af/reuse-gone")
        app = self.detached_reused_flow("reuse-gone")
        git(self.repo, "branch", "-D", "af/reuse-gone")
        report = self.cleanup_worktrees()["worktrees"]
        self.assertEqual((report["closed"], report["removed"]), ([], []))
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["reuse-gone"])
        self.assertIn("worktree still exists", report["skipped"][0]["reason"])
        self.assertTrue((app / "scratch.txt").exists())
        self.assertEqual(self.record_status("reuse-gone")["status"], "active")

    def test_worktrees_flag_keeps_an_active_flow_whose_pr_lookup_does_not_prove_a_merge(self):
        for flow_id, state, head in (("gone-open", "OPEN", "af/gone-open"),
                                     ("gone-closed", "CLOSED", "af/gone-closed"),
                                     ("gone-other", "MERGED", "af/another-head")):
            self.gone_branch_gh(state, head)
            self.active_flow_with_branch_gone(flow_id)
            self.assertEqual(self.cleanup_worktrees()["worktrees"]["closed"], [])
            self.assertEqual(self.record_status(flow_id)["status"], "active")
        (self.base / "bin" / "gh").write_text("#!/bin/sh\nexit 1\n")
        self.active_flow_with_branch_gone("gone-error")
        self.assertEqual(self.cleanup_worktrees()["worktrees"]["closed"], [])
        self.assertEqual(self.record_status("gone-error")["status"], "active")

    def cloud_lock(self, flow_id, status="complete"):
        """The flow's cloud folder with the empty lock a local writer dispatch leaves behind."""
        if status:
            record = json.loads(self.write_record(flow_id, 1).read_text())
            (self.flows / f"{flow_id}.json").write_text(json.dumps({**record, "status": status}))
        folder = self.common_dir / ".af" / "cloud" / flow_id
        folder.mkdir(parents=True)
        (folder / "lock").touch()
        return folder

    def cleanup_report(self):
        result = self.run_af("cleanup", "--repo", self.repo, "--config", self.config)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cleanup_cloud_locks(self):
        """Run cleanup next to a removable control flow, so that "nothing removed" cannot pass without the feature."""
        control = self.cloud_lock("control")
        report = self.cleanup_report().get("cloud_locks", {})
        self.assertEqual(report.get("removed"), ["control"])
        self.assertFalse(control.exists())
        return report["skipped"]

    def test_cleanup_removes_the_empty_cloud_lock_of_a_closed_flow(self):
        folder = self.cloud_lock("closed-lock")
        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout).get("cloud_locks"), {"removed": ["closed-lock"], "skipped": []})
        self.assertFalse(folder.exists())
        self.assertTrue(folder.parent.is_dir())
        again = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("cloud_locks", json.loads(again.stdout))

    def test_cleanup_removes_the_cloud_lock_before_the_record_expires(self):
        folder = self.cloud_lock("expired-lock")
        self.write_record("expired-lock", 181)
        result = self.run_af("cleanup", "--repo", str(self.repo), "--config", str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["deleted"], ["expired-lock"])
        self.assertFalse(folder.exists())

    def test_worktrees_flag_removes_the_cloud_lock_of_a_flow_closed_in_the_same_run(self):
        self.gone_branch_gh("MERGED", "af/closed-now")
        folder = self.cloud_lock("closed-now", "active")
        report = self.cleanup_worktrees()
        self.assertEqual(report["worktrees"]["closed"], ["closed-now"])
        self.assertEqual(report.get("cloud_locks"), {"removed": ["closed-now"], "skipped": []})
        self.assertFalse(folder.exists())

    def test_cleanup_keeps_the_cloud_lock_of_a_flow_that_is_not_closed(self):
        folders = [self.cloud_lock("open-lock", "active"), self.cloud_lock("stopped-lock", "stopped")]
        self.assertEqual(self.cleanup_cloud_locks(), [])
        for folder in folders: self.assertTrue((folder / "lock").is_file())

    def test_cleanup_keeps_a_cloud_lock_without_a_valid_flow_record(self):
        folders = [self.cloud_lock("no-record", None), self.cloud_lock("wrong-id")]
        path = self.flows / "wrong-id.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "flow_id": "another"}))
        self.assertEqual(self.cleanup_cloud_locks(), [])
        for folder in folders: self.assertTrue((folder / "lock").is_file())

    def check_writer_after_cleanup(self, recreate):
        folder = self.cloud_lock("stale-lock")
        path = folder / "lock"
        flock = fcntl.flock
        stale_locked = False

        def cleanup_before_flock(fd, flags):
            nonlocal stale_locked
            self.assertTrue(os.path.samestat(os.fstat(fd), path.stat()))
            # Wait for the cleanup subprocess to finish while the writer's fd is still open.
            self.assertEqual(self.cleanup_report()["cloud_locks"]["removed"], ["stale-lock"])
            self.assertFalse(folder.exists())
            if recreate:
                folder.mkdir()
                replacement = path.open("w")
                self.addCleanup(replacement.close)
                flock(replacement, fcntl.LOCK_EX | fcntl.LOCK_NB)
            flock(fd, flags)
            stale_locked = True

        with mock.patch.object(fcntl, "flock", cleanup_before_flock), self.assertRaises(cloud_writer.Stop) as stop:
            with cloud_writer.lock(path, cloud_writer.BUSY):
                self.fail("writer entered with the unlinked lock")
        self.assertTrue(stale_locked)
        self.assertEqual(stop.exception.status, "busy")

    def test_writer_refuses_a_cloud_lock_removed_before_flock(self):
        self.check_writer_after_cleanup(recreate=False)

    def test_writer_refuses_a_cloud_lock_recreated_before_flock(self):
        self.check_writer_after_cleanup(recreate=True)

    def test_cleanup_keeps_a_cloud_lock_filled_before_flock(self):
        path = self.cloud_lock("filled-lock") / "lock"
        flock = fcntl.flock

        def fill_before_flock(fd, flags):
            path.write_bytes(b"keep")
            flock(fd, flags)

        with mock.patch.object(fcntl, "flock", fill_before_flock):
            report = cleanup_module.cleanup_cloud_locks(self.repo)
        self.assertEqual(report["removed"], [])
        self.assertEqual([item["flow_id"] for item in report["skipped"]], ["filled-lock"])
        self.assertEqual(path.read_bytes(), b"keep")

    def test_cleanup_keeps_a_cloud_lock_held_by_another_process(self):
        folder = self.cloud_lock("held-lock")
        holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl, sys; f = open(sys.argv[1], 'r+'); fcntl.flock(f, fcntl.LOCK_EX); "
                                   "print('held', flush=True); sys.stdin.read()", str(folder / "lock")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline(), "held\n")
            skipped = self.cleanup_cloud_locks()
        finally:
            holder.communicate()
        self.assertEqual([item["flow_id"] for item in skipped], ["held-lock"])
        self.assertTrue((folder / "lock").is_file())

    def test_cleanup_retries_held_cloud_locks_before_archiving_or_deleting_records(self):
        archive = self.cloud_lock("archive-held")
        expired = self.cloud_lock("delete-held")
        nonempty = self.cloud_lock("nonempty") / "lock"
        nonempty.write_bytes(b"keep")
        archive_record = self.write_record("archive-held", 40)
        expired_record = self.write_record("delete-held", 181)
        self.write_record("nonempty", 181)

        with cloud_writer.lock(archive / "lock", cloud_writer.BUSY):
            with cloud_writer.lock(expired / "lock", cloud_writer.BUSY):
                first = self.cleanup_report()
        self.assertEqual((first["moved"], first["deleted"]), ([], ["nonempty"]))
        self.assertTrue(archive_record.is_file())
        self.assertTrue(expired_record.is_file())
        self.assertEqual(nonempty.read_bytes(), b"keep")

        retry = self.cleanup_report()
        self.assertEqual(retry["cloud_locks"], {"removed": ["archive-held", "delete-held"], "skipped": []})
        self.assertEqual(retry["moved"], ["archive-held"])
        self.assertEqual(retry["deleted"], ["delete-held"])
        self.assertFalse(archive.exists())
        self.assertFalse(expired.exists())

    def test_cleanup_keeps_a_cloud_folder_with_anything_besides_the_lock(self):
        for name in ("job.json", ".hidden"):
            (self.cloud_lock(f"with-{name.strip('.')}") / name).write_text("{}")
        self.assertEqual(self.cleanup_cloud_locks(), [])
        for name in ("job.json", ".hidden"):
            folder = self.common_dir / ".af" / "cloud" / f"with-{name.strip('.')}"
            self.assertEqual(sorted(os.listdir(folder)), sorted([name, "lock"]))

    def test_cleanup_keeps_a_cloud_lock_that_is_a_symlink(self):
        folder = self.cloud_lock("linked-lock")
        target = self.base / "elsewhere"
        target.touch()
        (folder / "lock").unlink()
        (folder / "lock").symlink_to(target)
        self.assertEqual([item["flow_id"] for item in self.cleanup_cloud_locks()], ["linked-lock"])
        self.assertTrue((folder / "lock").is_symlink())
        self.assertTrue(target.is_file())

    def test_cleanup_keeps_a_cloud_folder_that_is_a_symlink(self):
        folder = self.cloud_lock("linked-folder")
        target = self.base / "real-folder"
        folder.rename(target)
        folder.symlink_to(target)
        self.assertEqual([item["flow_id"] for item in self.cleanup_cloud_locks()], ["linked-folder"])
        self.assertTrue(folder.is_symlink())
        self.assertTrue((target / "lock").is_file())



if __name__ == "__main__":
    unittest.main()
