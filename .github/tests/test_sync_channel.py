from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_channel


class SourceTransferTests(unittest.TestCase):
    def test_source_clone_can_serve_historical_blobs_to_the_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upstream = root / "upstream"
            upstream.mkdir()
            run = sync_channel.run
            run(["git", "init", "--quiet"], cwd=upstream)
            for key, value in (("user.name", "Test"), ("user.email", "test@example.test"),
                               ("uploadpack.allowFilter", "true")):
                run(["git", "config", key, value], cwd=upstream)
            for contents in ("historical", "current"):
                (upstream / "source.txt").write_text(contents, encoding="utf-8")
                run(["git", "add", "source.txt"], cwd=upstream)
                run(["git", "commit", "--quiet", "--no-gpg-sign", "-m", contents], cwd=upstream)
            run(["git", "tag", "nightly"], cwd=upstream)
            candidate = root / "candidate"
            with patch.dict(os.environ, {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{upstream.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/example/server.git",
            }):
                commit = sync_channel.git_init_source(candidate, "example/server", "nightly")

            publisher = root / "publisher"
            publisher.mkdir()
            run(["git", "init", "--quiet"], cwd=publisher)
            run(["git", "fetch", str(candidate), f"{commit}:refs/ha-store-staging/server"], cwd=publisher)
            self.assertEqual(run(["git", "show", f"{commit}^:source.txt"], cwd=publisher), "historical")


class RuntimeSourceTests(unittest.TestCase):
    def test_snapshot_preserves_runtime_files_without_workflows_or_upstream_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            run = sync_channel.run
            run(["git", "init", "--quiet"], cwd=source)
            run(["git", "config", "user.name", "Test"], cwd=source)
            run(["git", "config", "user.email", "test@example.test"], cwd=source)
            workflows = source / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "upstream.yml").write_text("name: Upstream release\n", encoding="utf-8")
            (source / "source.py").write_text("VERSION = 1\n", encoding="utf-8")
            run(["git", "add", "."], cwd=source)
            run(["git", "commit", "--quiet", "--no-gpg-sign", "-m", "upstream"], cwd=source)
            (workflows / "RELEASE_WORKFLOW_GUIDE.md").write_text("Upstream release guide\n", encoding="utf-8")
            (source / "source.py").write_text("VERSION = 2\n", encoding="utf-8")
            run(["git", "add", "."], cwd=source)
            run(["git", "commit", "--quiet", "--no-gpg-sign", "-m", "runtime patch"], cwd=source)
            original = run(["git", "rev-parse", "HEAD"], cwd=source)

            snapshot = sync_channel.snapshot_runtime_source(source)
            self.assertEqual(run(["git", "rev-list", "--parents", "-n", "1", snapshot], cwd=source), snapshot)
            self.assertEqual(run(["git", "ls-tree", "-r", "--name-only", snapshot], cwd=source), "source.py")
            self.assertEqual(run(["git", "show", f"{snapshot}:source.py"], cwd=source), "VERSION = 2")
            self.assertIn(original, run(["git", "show", "-s", "--format=%B", snapshot], cwd=source))
            self.assertEqual(run(["git", "status", "--porcelain"], cwd=source), "")

            run(["git", "checkout", "--quiet", "--detach", original], cwd=source)
            self.assertEqual(sync_channel.snapshot_runtime_source(source), snapshot)

            publisher = Path(directory) / "publisher"
            publisher.mkdir()
            run(["git", "init", "--quiet"], cwd=publisher)
            run(["git", "fetch", str(source), f"{snapshot}:refs/ha-store-staging/server"], cwd=publisher)
            self.assertEqual(run(["git", "rev-list", "--all", "--count"], cwd=publisher), "1")
            self.assertEqual(run(["git", "show", f"{snapshot}:source.py"], cwd=publisher), "VERSION = 2")


class NightlySelectionTests(unittest.TestCase):
    def test_selects_latest_published_nightly_and_ignores_other_releases(self) -> None:
        releases = [
            {"tag_name": "2.11.0", "published_at": "2026-11-15T07:00:00Z", "prerelease": False},
            {"tag_name": "2.11.0.dev2026111403", "published_at": "2026-11-14T03:00:00Z", "prerelease": True},
            {"tag_name": "2.11.0.dev2026111503", "published_at": "2026-11-15T03:00:00Z", "prerelease": True},
            {"tag_name": "2.11.0.dev2026111603", "published_at": "2026-11-16T03:00:00Z", "prerelease": True, "draft": True},
        ]
        self.assertEqual(sync_channel.newest_nightly(releases)["tag_name"], "2.11.0.dev2026111503")

    def test_requires_an_official_nightly(self) -> None:
        with self.assertRaises(sync_channel.SyncError):
            sync_channel.newest_nightly([{"tag_name": "2.11.0", "prerelease": False}])


class FrontendDependencyTests(unittest.TestCase):
    def test_resolves_frontend_version_from_the_selected_server_manifest(self) -> None:
        pyproject = '''
[project]
dependencies = [
  "music-assistant-frontend @ https://github.com/music-assistant/frontend/releases/download/2.17.369/music_assistant_frontend-2.17.369-py3-none-any.whl#sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
]
'''
        self.assertEqual(
            sync_channel.parse_frontend_dependency(pyproject),
            ("2.17.369", "a" * 64),
        )

    def test_rejects_a_frontend_url_and_wheel_version_mismatch(self) -> None:
        pyproject = '''
[project]
dependencies = ["music-assistant-frontend @ https://github.com/music-assistant/frontend/releases/download/2.17.369/music_assistant_frontend-2.17.368-py3-none-any.whl#sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
'''
        with self.assertRaises(sync_channel.SyncError):
            sync_channel.parse_frontend_dependency(pyproject)


class ChannelPinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "music_assistant").mkdir()
        (self.root / "music_assistant" / "config.yaml").write_text(
            'name: Music Assistant\nversion: "0.1.0"\n', encoding="utf-8"
        )
        (self.root / "repository.yaml").write_text("name: Store repository\n", encoding="utf-8")
        (self.root / "music_assistant" / "Dockerfile").write_text(
            "FROM ghcr.io/music-assistant/server:dev@sha256:" + "a" * 64 + "\n"
            "ENV SERVER_REPO=KlaysDe/music-assistant-server@" + "b" * 40 + "\n"
            "ENV FRONTEND_REPO=KlaysDe/music-assistant-server@" + "c" * 40 + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_pins_bump_only_the_channel_version_and_three_declared_values(self) -> None:
        updated = sync_channel.update_channel_files(self.root, "2.12.0.dev2026121703", "sha256:" + "d" * 64, "e" * 40, "f" * 40)
        self.assertTrue(updated)
        config = (self.root / "music_assistant" / "config.yaml").read_text(encoding="utf-8")
        dockerfile = (self.root / "music_assistant" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('version: "2.12.0.dev2026121703"', config)
        self.assertIn("FROM ghcr.io/music-assistant/server:dev@sha256:" + "d" * 64, dockerfile)
        self.assertIn("ENV SERVER_REPO=KlaysDe/music-assistant-server@" + "e" * 40, dockerfile)
        self.assertIn("ENV FRONTEND_REPO=KlaysDe/music-assistant-server@" + "f" * 40, dockerfile)
        self.assertEqual((self.root / "repository.yaml").read_text(encoding="utf-8"), "name: Store repository\n")

    def test_repeating_identical_pins_is_a_noop(self) -> None:
        digest = "sha256:" + "a" * 64
        self.assertFalse(sync_channel.update_channel_files(self.root, "2.12.0.dev2026121703", digest, "b" * 40, "c" * 40))
        config = (self.root / "music_assistant" / "config.yaml").read_text(encoding="utf-8")
        self.assertIn('version: "0.1.0"', config)

    def test_a_further_publish_of_the_same_release_counts_up(self) -> None:
        self.assertEqual(sync_channel.next_channel_version("0.1.7", "2.12.0.dev1"), "2.12.0.dev1")
        self.assertEqual(sync_channel.next_channel_version("2.12.0.dev1", "2.12.0.dev1"), "2.12.0.dev1.1")
        self.assertEqual(sync_channel.next_channel_version("2.12.0.dev1.1", "2.12.0.dev1"), "2.12.0.dev1.2")
        self.assertEqual(sync_channel.next_channel_version("2.12.0.dev1.2", "2.12.0.dev2"), "2.12.0.dev2")

    def test_duplicate_dockerfile_pins_fail_closed(self) -> None:
        dockerfile = self.root / "music_assistant" / "Dockerfile"
        dockerfile.write_text(
            dockerfile.read_text(encoding="utf-8")
            + "ENV SERVER_REPO=KlaysDe/music-assistant-server@" + "b" * 40 + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(sync_channel.SyncError):
            sync_channel.update_channel_files(self.root, "2.12.0.dev2026121703", "sha256:" + "d" * 64, "e" * 40, "f" * 40)


class ServerVersionTests(unittest.TestCase):
    def test_stamps_the_project_version_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            run = sync_channel.run
            run(["git", "init", "--quiet"], cwd=source)
            run(["git", "config", "user.name", "Test"], cwd=source)
            run(["git", "config", "user.email", "test@example.test"], cwd=source)
            (source / "pyproject.toml").write_text(
                '[project]\nname = "music-assistant"\nversion = "0.0.0"\n', encoding="utf-8"
            )
            run(["git", "add", "."], cwd=source)
            run(["git", "commit", "--quiet", "--no-gpg-sign", "-m", "upstream"], cwd=source)
            base = run(["git", "rev-parse", "HEAD"], cwd=source)
            first = sync_channel.stamp_server_version(source, "2.12.0.dev1+custom")
            self.assertIn('version = "2.12.0.dev1+custom"', run(["git", "show", f"{first}:pyproject.toml"], cwd=source))
            run(["git", "checkout", "--quiet", "--detach", base], cwd=source)
            self.assertEqual(sync_channel.stamp_server_version(source, "2.12.0.dev1+custom"), first)


class PatchBranchTests(unittest.TestCase):
    """The pinned patch branch is merged into an upstream release that already contains its upstream."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.fork = self.root / "fork"
        self.fork.mkdir()
        self.git(self.fork, "init", "--quiet", "--initial-branch=dev")
        self.commit(self.fork, "upstream.txt", "1", "upstream 1")
        self.upstream = self.git(self.fork, "rev-parse", "HEAD")
        self.git(self.fork, "switch", "--quiet", "-c", "patches")
        self.commit(self.fork, "patch.txt", "ours", "patch")
        self.head = self.git(self.fork, "rev-parse", "HEAD")
        self.git(self.fork, "switch", "--quiet", "dev")
        self.commit(self.fork, "upstream.txt", "2", "upstream 2")
        self.git(self.fork, "tag", "release-new")
        self.git(self.fork, "tag", "release-old", self.upstream)
        self.env = patch.dict(os.environ, {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.fork.as_uri()}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{sync_channel.SERVER_REPOSITORY}.git",
        })
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.directory.cleanup()

    def git(self, cwd: Path, *args: str) -> str:
        return sync_channel.run(["git", *args], cwd=cwd)

    def commit(self, cwd: Path, name: str, contents: str, message: str) -> None:
        for key, value in (("user.name", "Test"), ("user.email", "test@example.test")):
            self.git(cwd, "config", key, value)
        (cwd / name).write_text(contents, encoding="utf-8")
        self.git(cwd, "add", name)
        self.git(cwd, "commit", "--quiet", "--no-gpg-sign", "-m", message)

    def apply(
        self, release: str, *, head: str | None = None, upstream: str | None = None
    ) -> tuple[str, Path]:
        checkout = self.root / f"checkout-{len(list(self.root.iterdir()))}"
        base = sync_channel.git_init_source(checkout, sync_channel.SERVER_REPOSITORY, release)
        return sync_channel.apply_patch_branch(
            checkout,
            release,
            base,
            ref="refs/heads/patches",
            head=head or self.head,
            upstream=upstream or self.upstream,
            name="server",
        ), checkout

    def test_merges_the_pinned_head_into_a_newer_release_deterministically(self) -> None:
        first, checkout = self.apply("release-new")
        second, _ = self.apply("release-new")
        self.assertEqual(first, second)
        self.assertEqual((checkout / "upstream.txt").read_text(encoding="utf-8"), "2")
        self.assertEqual((checkout / "patch.txt").read_text(encoding="utf-8"), "ours")

    def test_a_moved_patch_branch_stops_qualification(self) -> None:
        with self.assertRaisesRegex(sync_channel.SyncError, "Patch branch moved"):
            self.apply("release-new", head="0" * 40)

    def test_a_release_older_than_the_merged_upstream_still_merges(self) -> None:
        self.git(self.fork, "switch", "--quiet", "patches")
        self.git(self.fork, "merge", "--quiet", "--no-edit", "--no-gpg-sign", "release-new")
        head = self.git(self.fork, "rev-parse", "HEAD")
        upstream = self.git(self.fork, "rev-parse", "release-new")
        _, checkout = self.apply("release-old", head=head, upstream=upstream)
        self.assertEqual((checkout / "upstream.txt").read_text(encoding="utf-8"), "2")
        self.assertEqual((checkout / "patch.txt").read_text(encoding="utf-8"), "ours")

    def test_a_release_from_another_line_stops_qualification(self) -> None:
        self.git(self.fork, "switch", "--quiet", "--orphan", "other")
        self.commit(self.fork, "other.txt", "1", "other line")
        self.git(self.fork, "tag", "release-other")
        with self.assertRaisesRegex(sync_channel.SyncError, "not on the line"):
            self.apply("release-other")

    def test_a_conflicting_release_stops_qualification(self) -> None:
        self.git(self.fork, "switch", "--quiet", "patches")
        self.commit(self.fork, "upstream.txt", "ours", "patch upstream file")
        head = self.git(self.fork, "rev-parse", "HEAD")
        with self.assertRaises(sync_channel.SyncError):
            self.apply("release-new", head=head)


if __name__ == "__main__":
    unittest.main()
