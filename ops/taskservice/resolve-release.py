"""Resolve a tested source tree reachable from the integration branch."""
import json
import os
import re
import subprocess

repo = "hsdarestani/taskservice"
base = "codex/taskservice-v2-core"


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/{path}"]))


def resolve(number, validated_revision=None):
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError("A pull request number is required")
    pr = api(f"pulls/{number}")
    if not pr["merged"] or pr["base"]["ref"] != base or pr["head"]["repo"]["full_name"] != repo:
        raise ValueError("The PR must be merged into the TaskService integration branch")
    revision = pr["head"]["sha"]
    merged = api(f"commits/{base}")
    if merged["commit"]["tree"]["sha"] != api(f"git/commits/{revision}")["tree"]["sha"]:
        raise ValueError("The current integration tree differs from the tested PR tree")
    if validated_revision and validated_revision != revision:
        # A handover-only tracker edit does not invalidate an immutable tested build.
        # Never accept arbitrary source differences, diverged history or a truncated comparison.
        if not re.fullmatch(r"[a-f0-9]{40}", validated_revision):
            raise ValueError("Invalid explicitly selected tested revision")
        delta = api(f"compare/{validated_revision}...{revision}")
        files = delta.get("files", [])
        if (delta.get("status") != "ahead" or delta.get("ahead_by") != 1 or delta.get("behind_by") != 0
                or delta.get("total_commits") != 1 or len(files) != 1
                or files[0].get("filename") != "v2/docs/V3-implementation.md"
                or files[0].get("status") != "modified"):
            raise ValueError("The tested revision differs from the merged application source")
        revision = validated_revision
    runs = api(f"actions/workflows/taskservice-v2.yml/runs?head_sha={revision}&event=pull_request&per_page=100")
    def from_pr(run):
        linked = run.get("pull_requests", [])
        if linked:
            return any(p["number"] == int(number) for p in linked)
        # GitHub may omit the PR association after merging. The immutable head,
        # workflow, event, originating repository and PR head branch must match.
        return (run.get("event") == "pull_request"
                and run.get("head_branch") == pr["head"].get("ref")
                and bool(run.get("head_branch"))
                and (run.get("head_repository") or {}).get("full_name") == repo)
    eligible = [run for run in runs["workflow_runs"] if run["head_sha"] == revision and from_pr(run)]
    if not eligible or max(eligible, key=lambda run: (run["id"], run["run_attempt"]))["conclusion"] != "success":
        raise ValueError("The latest validation for this PR revision must pass")
    return revision


if __name__ == "__main__":
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as result:
        print("sha=" + resolve(os.environ["SOURCE_PR"], os.environ.get("SOURCE_VALIDATED_SHA")), file=result)
