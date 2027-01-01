"""Inventory-only routing with no imports of the target workload."""
import copy
import unittest

from agentboost.image import select_image


class ImageSelectionTest(unittest.TestCase):
    def setUp(self):
        self.base = dict(schema=1, arch="aarch64", executable="/opt/bin/python", python="3.11.6",
                         package="acme_table_reader", version="3.1.5", sources_sha256="b"*64,
                         modules=356, missing_before=279, compiled=0, mode="base", parallel_tools=[],
                         image_digest="sha256:"+"c"*64, parent_digest="sha256:"+"a"*64,
                         ready=True, verified=True)
        self.candidate = dict(self.base, mode="pyc", compiled=279, image_digest="sha256:"+"d"*64)
        self.packages = ["unrelated", "acme_table_reader"]

    def test_first_compatible_sibling_without_side_effects(self):
        choices = [None, dict(self.candidate, ready=False), self.candidate,
                   dict(self.candidate, image_digest="sha256:"+"e"*64)]
        before = copy.deepcopy((self.base, choices, self.packages))
        picked, reason = select_image(self.base, choices, packages=self.packages)
        self.assertIs(picked, self.candidate)
        self.assertEqual(reason, "verified_pyc")
        self.assertEqual(before, (self.base, choices, self.packages))

    def test_explicit_package_required(self):
        for packages in ([], None, "acme_table_reader", ["acme_table"], ["acme_table_reader", None]):
            picked, reason = select_image(self.base, [self.candidate], packages=packages)
            self.assertIs(picked, self.base)
            self.assertEqual(reason, "package_not_requested")

    def test_baseline_needs_a_cache_gap(self):
        for changes, expected in ((dict(missing_before=0), "cache_current"),
                                  (dict(sources_sha256=None), "invalid_baseline"),
                                  (dict(mode="pyc", compiled=279), "invalid_baseline")):
            baseline = dict(self.base, **changes)
            picked, reason = select_image(baseline, [self.candidate], packages=self.packages)
            self.assertIs(picked, baseline)
            self.assertEqual(reason, expected)

    def test_invalid_or_unavailable_candidates(self):
        invalid = dict(ready=1, verified=False, mode="base", sources_sha256="e"*64,
                       parent_digest="sha256:"+"f"*64, image_digest="c"*64, schema=True,
                       arch="x86_64", executable="/bin/python", python="3.12.1",
                       package="a", version="4", compiled=278, modules=357,
                       missing_before=280, parallel_tools=["other"])
        for key, value in invalid.items():
            with self.subTest(field=key):
                candidate = dict(self.candidate, **{key: value})
                picked, reason = select_image(self.base, [candidate], packages=self.packages)
                self.assertIs(picked, self.base)
                self.assertEqual(reason, "no_compatible_image")
        for candidates in ([], [None], [dict(self.candidate, image_digest="tag")]):
            picked, reason = select_image(self.base, candidates, packages=self.packages)
            self.assertIs(picked, self.base)
            self.assertEqual(reason, "no_compatible_image")
