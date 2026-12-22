"""Focused tests for Catalog website links in READMEs and GitHub Release metadata."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unittest

import yaml


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
README_EN = REPOSITORY_ROOT / "README.md"
README_ZH = REPOSITORY_ROOT / "docs" / "README.zh-CN.md"
RELEASE_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "release.yml"
METADATA_STEP_NAME = "Record release validation metadata"
SKILLS_PORTAL_URL_RE = re.compile(
    r'https?://aigengame\.xyz(?:/[A-Za-z-]+)?/skills[^\s)"\'>]*'
)
EXPECTED_PORTAL_BULLET = (
    "- Catalog website: "
    "[Interactive Skill Mind Map & Catalog](https://aigengame.xyz/skills/)"
)

FAKE_GH_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$FAKE_GH_STATE/calls.log"
cmd="$1"
sub="$2"
shift 2
if [[ "$cmd" != "release" ]]; then
  echo "unexpected gh command: $cmd" >&2
  exit 2
fi
case "$sub" in
  view)
    cat "$FAKE_GH_STATE/body.md"
    ;;
  edit)
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --notes-file)
          cp "$2" "$FAKE_GH_STATE/body.md"
          shift 2
          ;;
        *)
          shift
          ;;
      esac
    done
    ;;
  *)
    echo "unexpected gh release subcommand: $sub" >&2
    exit 2
    ;;
esac
"""


def _load_tagged_release_job() -> dict[str, Any]:
    workflow = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["tagged-release"]


def _metadata_steps(tagged_job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        step
        for step in tagged_job["steps"]
        if step.get("name") == METADATA_STEP_NAME
    ]


def _posix_bash() -> str | None:
    candidates: list[str] = []
    if sys.platform == "win32":
        git_path = shutil.which("git")
        if git_path:
            git_root = Path(git_path).resolve().parents[1]
            for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
                candidate = git_root / rel
                if candidate.is_file():
                    candidates.append(str(candidate))
    which_bash = shutil.which("bash")
    if which_bash and "system32" not in which_bash.lower():
        candidates.append(which_bash)
    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-c", "printf ok"],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except OSError:
            continue
        if probe.returncode == 0 and probe.stdout == "ok":
            return candidate
    return None


class ReadmePortalLinkTests(unittest.TestCase):
    def test_english_and_chinese_readmes_link_to_localized_skills_pages(self) -> None:
        cases = (
            (
                README_EN,
                "https://aigengame.xyz/skills/",
                "**Read this in:** [简体中文](docs/README.zh-CN.md) | "
                "**Catalog website:** "
                "[Interactive Skill Mind Map & Catalog](https://aigengame.xyz/skills/)",
            ),
            (
                README_ZH,
                "https://aigengame.xyz/zh/skills/",
                "**其他语言：** [English](../README.md) · **简体中文** | "
                "**目录网站：** "
                "[交互式 Skill 导图与目录](https://aigengame.xyz/zh/skills/)",
            ),
        )
        for path, expected_url, expected_header_line in cases:
            with self.subTest(readme=path.relative_to(REPOSITORY_ROOT).as_posix()):
                text = path.read_text(encoding="utf-8")
                self.assertIn(expected_header_line, text)
                skills_urls = SKILLS_PORTAL_URL_RE.findall(text)
                self.assertGreaterEqual(len(skills_urls), 1)
                self.assertEqual(
                    {expected_url},
                    {url.split("#", 1)[0] for url in skills_urls},
                )


class ReleaseMetadataPortalLinkTests(unittest.TestCase):
    def test_release_workflow_declares_tagged_release_metadata_step(self) -> None:
        tagged_job = _load_tagged_release_job()

        self.assertEqual(["candidate", "release"], tagged_job["needs"])
        self.assertEqual(
            "needs.release.outputs.validate == 'true'",
            tagged_job["if"],
        )
        self.assertEqual({"contents": "write"}, tagged_job["permissions"])

        steps = _metadata_steps(tagged_job)
        self.assertEqual(1, len(steps))
        self.assertIn("https://aigengame.xyz/skills/", steps[0]["run"])

    def test_record_release_validation_metadata_appends_portal_link_idempotently(
        self,
    ) -> None:
        script: str = _metadata_steps(_load_tagged_release_job())[0]["run"]

        bash = _posix_bash()
        if bash is None:
            if sys.platform.startswith("linux"):
                self.fail("POSIX bash is required on Linux CI")
            self.skipTest("requires POSIX bash to execute workflow step")

        with TemporaryDirectory() as temporary_directory:
            tmp_path = Path(temporary_directory)
            fake_bin = tmp_path / "fake-bin"
            fake_bin.mkdir()
            gh_stub = fake_bin / "gh"
            gh_stub.write_bytes(FAKE_GH_SCRIPT.encode("utf-8"))
            gh_stub.chmod(0o755)

            state_dir = tmp_path / "gh-state"
            state_dir.mkdir()
            body_file = state_dir / "body.md"
            calls_log = state_dir / "calls.log"

            bash_dir = str(Path(bash).parent)
            base_path = os.environ.get("PATH", "")
            env = {
                **os.environ,
                "PATH": os.pathsep.join(["./fake-bin", bash_dir, base_path]),
                "FAKE_GH_STATE": "./gh-state",
                "RELEASE_TAG": "v2.1.0",
                "RELEASE_SHA": "0123456789abcdef0123456789abcdef01234567",
                "SKILLS_CLI_VERSION": "1.5.23",
                "GITHUB_REPOSITORY": "aigengame/skills",
            }

            def run_step() -> list[str]:
                calls_log.unlink(missing_ok=True)
                subprocess.run(
                    [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                    cwd=tmp_path,
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return calls_log.read_text(encoding="utf-8").splitlines()

            expected_base_block = (
                "<!-- aigengame-skills-catalog-validation -->\n"
                "## Catalog validation\n\n"
                "- Catalog tag: `v2.1.0`\n"
                "- Catalog revision: `0123456789abcdef0123456789abcdef01234567`\n"
                "- Skills CLI: `skills@1.5.23`\n"
                "- Verified install: `npx skills@1.5.23 add aigengame/skills#v2.1.0`"
            )
            expected_full_block = f"{expected_base_block}\n{EXPECTED_PORTAL_BULLET}"
            expected_view_call = (
                "release view v2.1.0 --repo aigengame/skills "
                "--json body --template {{.body}}"
            )

            # 1. Fresh changelog body appends validation block and Catalog website bullet once.
            core_notes = (
                "## [2.1.0](https://github.com/aigengame/skills/compare/v2.0.1...v2.1.0)\n\n"
                "### Features\n\n"
                f"* mention ``{EXPECTED_PORTAL_BULLET}`` in changelog"
            )
            body_file.write_bytes((core_notes + "\n\n").encode("utf-8"))
            first_calls = run_step()
            expected_stamped = f"{core_notes}\n\n{expected_full_block}\n"
            self.assertEqual(expected_stamped, body_file.read_text(encoding="utf-8"))
            self.assertEqual(2, len(first_calls))
            self.assertEqual(expected_view_call, first_calls[0])
            self.assertTrue(
                first_calls[1].startswith(
                    "release edit v2.1.0 --repo aigengame/skills --notes-file "
                )
            )

            # 2. CRLF rerun performs no `gh release edit`.
            crlf_bytes = expected_stamped.replace("\n", "\r\n").encode("utf-8")
            body_file.write_bytes(crlf_bytes)
            second_calls = run_step()
            self.assertEqual(crlf_bytes, body_file.read_bytes())
            self.assertEqual([expected_view_call], second_calls)

            # 3. Pre-existing standalone Catalog website bullet without marker is not duplicated.
            prelinked_body = f"{core_notes}\n\n{EXPECTED_PORTAL_BULLET}\n"
            body_file.write_bytes(prelinked_body.encode("utf-8"))
            third_calls = run_step()
            self.assertEqual(
                f"{core_notes}\n\n{EXPECTED_PORTAL_BULLET}\n\n{expected_base_block}\n",
                body_file.read_text(encoding="utf-8"),
            )
            self.assertEqual(2, len(third_calls))
            self.assertEqual([expected_view_call], run_step())

            # 4. Empty or whitespace-only release body writes block without leading blank lines.
            body_file.write_bytes(b"  \n")
            empty_calls = run_step()
            self.assertEqual(
                f"{expected_full_block}\n",
                body_file.read_text(encoding="utf-8"),
            )
            self.assertEqual(2, len(empty_calls))


if __name__ == "__main__":
    unittest.main()
