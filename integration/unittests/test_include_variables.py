"""Variables of an %include are read as if they came before the including file's own lines, wherever the %include is"""
import argparse
import os
import shutil
import tempfile
import unittest

import npf.globals
from npf.tests.test import Test


class TestIncludeVariables(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.options = argparse.Namespace(show_files=False, quiet=True, debug=False, no_build_deps=[],
                                          force_build_deps=[], ignore_deps=[], keep_env=[], rand_env=0,
                                          allow_mp=False, preserve_temp=False, design="full",
                                          experiment_folder=self.test_dir, search_path=[self.test_dir],
                                          cwd=os.getcwd())
        npf.globals.options = self.options

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def parse(self, main, *includes):
        for i, content in enumerate(includes):
            with open(os.path.join(self.test_dir, 'inc%d.npf' % i), 'w') as f:
                f.write(content)
        path = os.path.join(self.test_dir, 'test.npf')
        with open(path, 'w') as f:
            f.write(main)
        return Test(path, self.options)

    def values(self, main, *includes):
        return {k: [str(x) for x in v.makeValues()] for k, v in self.parse(main, *includes).variables.vlist.items()}

    def test_including_file_sets(self):
        # The including file's = wins over the include's ?= and =, before or after its %include line
        for main in ("%include inc0.npf\n%variables\nNDESC=16384\n", "%variables\nNDESC=16384\n%include inc0.npf\n"):
            for inc in ("%variables\nNDESC?=1024\n", "%variables\nNDESC=1024\n"):
                self.assertEqual(self.values(main, inc)['NDESC'], ['16384'], (main, inc))

    def test_include_gives_what_the_file_does_not(self):
        self.assertEqual(self.values("%include inc0.npf\n", "%variables\nNDESC?=1024\nN=2\n"),
                         {'NDESC': ['1024'], 'N': ['2']})

    def test_including_file_default(self):
        # The including file's ?= keeps the include's value, and applies when no include gives one
        self.assertEqual(self.values("%include inc0.npf\n%variables\nN?=4\n", "%variables\nN=2\n")['N'], ['2'])
        self.assertEqual(self.values("%include inc0.npf\n%variables\nN?=4\n", "%variables\nM=2\n")['N'], ['4'])

    def test_including_file_appends(self):
        test = self.parse("%include inc0.npf\n%variables\nL+=b\n", "%variables\nL=a\n")
        self.assertEqual([str(x) for x in test.variables.vlist['L'].makeValues()], ['ab'])
        # The include's own variable is left alone
        self.assertEqual([str(x) for x in test.imports[0].test.variables.vlist['L'].makeValues()], ['a'])

    def test_between_includes(self):
        main = "%include inc0.npf\n%include inc1.npf\n"
        self.assertEqual(self.values(main, "%variables\nN=10000\n", "%variables\nN=1000\n")['N'], ['1000'])
        self.assertEqual(self.values(main, "%variables\nN=10000\n", "%variables\nN?=1000\n")['N'], ['10000'])

    def test_order(self):
        # The including file's variables first, in its order, then the ones only the include gives
        self.assertEqual(list(self.values("%include inc0.npf\n%variables\nB=1\nA=2\n", "%variables\nC=3\nA=4\n")),
                         ['B', 'A', 'C'])


if __name__ == '__main__':
    unittest.main()
