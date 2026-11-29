import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("resolver", Path(__file__).with_name("resolve-release.py"))
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)


class SourceSelection(unittest.TestCase):
    def setUp(self):
        self.pr = {"merged": True, "base": {"ref": resolver.base},
                   "head": {"sha": "a" * 40, "repo": {"full_name": resolver.repo}}}
        self.run = {"id": 31, "run_attempt": 2, "head_sha": "a" * 40, "conclusion": "success",
                    "pull_requests": [{"number": 5}]}
        self.tree = "b" * 40

    def resolve(self):
        values = [self.pr, {"commit": {"tree": {"sha": self.tree}}}, {"tree": {"sha": "b" * 40}},
                  {"workflow_runs": [self.run]}]
        with patch.object(resolver, "api", side_effect=values):
            return resolver.resolve("5")

    def test_uses_exact_green_merged_tree(self):
        self.assertEqual(self.resolve(), "a" * 40)

    def test_unmerged_or_outdated_tree_is_blocked(self):
        self.pr["merged"] = False
        with self.assertRaises(ValueError):
            self.resolve()
        self.pr["merged"] = True
        self.tree = "c" * 40
        with self.assertRaises(ValueError):
            self.resolve()

    def test_failed_or_unrelated_ci_is_blocked(self):
        self.run["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            self.resolve()
        self.run["conclusion"] = "success"
        self.run["pull_requests"] = [{"number": 15}]
        with self.assertRaises(ValueError):
            self.resolve()

    def test_explicit_green_predecessor_allowed_only_for_single_tracker_edit(self):
        old = "c" * 40
        self.run["head_sha"] = old
        delta = {"status": "ahead", "ahead_by": 1, "behind_by": 0, "total_commits": 1,
                 "files": [{"filename": "v2/docs/V3-implementation.md", "status": "modified"}]}
        def attempt():
            values = [self.pr, {"commit": {"tree": {"sha": self.tree}}}, {"tree": {"sha": "b" * 40}},
                      delta, {"workflow_runs": [self.run]}]
            with patch.object(resolver, "api", side_effect=values):
                return resolver.resolve("5", old)
        self.assertEqual(attempt(), old)
        delta["files"][0]["filename"] = "v2/TaskService/Endpoints.cs"
        with self.assertRaises(ValueError):
            attempt()
        delta["files"][0]["filename"] = "v2/docs/V3-implementation.md"
        delta["ahead_by"] = 2
        with self.assertRaises(ValueError):
            attempt()

    def test_closed_pr_association_can_be_empty_but_origin_must_match(self):
        self.pr["head"]["ref"] = "codex/electrical-feature-control"
        self.run.update({"pull_requests": [], "head_branch": self.pr["head"]["ref"],
                         "event": "pull_request", "head_repository": {"full_name": resolver.repo}})
        self.assertEqual(self.resolve(), "a" * 40)
        self.run["head_repository"]["full_name"] = "unknown/fork"
        with self.assertRaises(ValueError):
            self.resolve()
