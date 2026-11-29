"""--remote-build honours --no-build-deps, and --no-build for the tested repositories, like a local build"""
import unittest
from unittest import mock

from npf.tests.test import Test


class TestRemoteBuildSkipped(unittest.TestCase):
    def skipped(self, name, no_build_deps=(), no_build=False, under_test=()):
        test = mock.Mock(options=mock.Mock(no_build_deps=list(no_build_deps), no_build=no_build))
        return Test.remote_build_skipped(test, mock.Mock(reponame=name), [mock.Mock(reponame=r) for r in under_test])

    def test_no_build_deps(self):
        self.assertEqual(self.skipped("fastclick-rtc", no_build_deps=["fastclick-rtc"]), "--no-build-deps names it")
        self.assertIsNone(self.skipped("fastclick-dynlink", no_build_deps=["fastclick-rtc"]))

    def test_no_build(self):
        self.assertEqual(self.skipped("click", no_build=True, under_test=["click"]), "--no-build was given")
        # --no-build is about the tested repositories, not their dependencies
        self.assertIsNone(self.skipped("dpdk", no_build=True, under_test=["click"]))

    def test_default(self):
        self.assertIsNone(self.skipped("click", under_test=["click"]))
        self.assertIsNone(self.skipped("dpdk", under_test=["click"]))

    def test_options_without_the_attributes(self):
        test = mock.Mock(options=object())
        self.assertIsNone(Test.remote_build_skipped(test, mock.Mock(reponame="click"), []))


if __name__ == '__main__':
    unittest.main()
