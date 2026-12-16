import argparse
import contextlib
import io
import os
import shutil
import tempfile
import unittest

import npf.cluster.factory as factory
import npf.globals
from npf.tests.test import Test

LOCALHOST = "it runs on localhost. "


class TestRoles(unittest.TestCase):
    """Warnings, when a test is loaded, about its roles that are not in the cluster and the roles of the cluster it does
    not use. TestRoleNotInCluster of test_cluster.py is about the lookup of a role."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.options = argparse.Namespace(show_files=False, quiet=True, debug=False, experiment_folder=self.dir,
                                          search_path=[self.dir], cwd=os.getcwd(), python_inline=False)
        self.addCleanup(setattr, npf.globals, "options", npf.globals.options)
        npf.globals.options = self.options
        saved_roles = dict(npf.globals.roles)
        self.addCleanup(lambda: (npf.globals.roles.clear(), npf.globals.roles.update(saved_roles)))
        factory._warned_roles.clear()
        self.addCleanup(factory._warned_roles.clear)

    def load(self, content, cluster):
        """:return: the role warnings printed while loading a test with the given roles in the cluster"""
        npf.globals.roles.clear()
        for role in ["default"] + cluster:
            npf.globals.roles[role] = [object()]
        path = os.path.join(self.dir, "t.npf")
        with open(path, "w") as f:
            f.write(content)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            Test.expand_folder(path, self.options)
        return [l for l in out.getvalue().splitlines() if l.startswith("Warning: role")]

    def test_no_cluster(self):
        # Without a cluster, all roles run on localhost on purpose
        self.assertEqual(self.load("%script@server\necho\n%script@client\necho ${server:0:ip}\n", []), [])

    def test_all_in_cluster(self):
        self.assertEqual(self.load("%script@server\necho\n%script@client\necho\n", ["client", "server"]), [])

    def test_typo(self):
        content = "%config\nrole_exclude={client+server}\n%script@server\necho\n%script@client\necho\n"
        self.assertEqual(self.load(content, ["client", "sever"]),
                         ["Warning: role server is not in the cluster, which maps client, sever: " + LOCALHOST +
                          "Did you mean sever? Add server=localhost to --cluster to silence this warning."])
        # Once per role, also when the role is looked up to run the test
        self.assertEqual(self.load(content, ["client", "sever"]), [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            factory.nodes_for_role("server")
        self.assertEqual(out.getvalue(), "")

    def test_unused(self):
        self.assertEqual(self.load("%script@server\necho\n%script\necho\n", ["server", "client"]),
                         ["Warning: role client of the cluster is not used by t.npf."])

    def test_skipped(self):
        # A test skipped for its missing tags runs nothing, the cluster is not reported as unused
        self.assertEqual(self.load("%config\nrequire_tags={foo}\n%script@server\necho\n", ["client"]), [])

    def test_files_sendfile_and_import(self):
        os.mkdir(os.path.join(self.dir, "modules"))
        with open(os.path.join(self.dir, "modules", "m.npf"), "w") as f:
            f.write("%script\necho\n")
        self.assertEqual(self.load("%file@a f\nx\n%sendfile@b " + self.dir + "\n%import@c m\n", ["a", "b", "c"]), [])

    def test_references(self):
        # Referenced roles are used, and those not in the cluster are on localhost
        self.assertEqual(self.load("%script@client\necho ${server:0:ip}\n", ["client", "server"]), [])
        self.assertEqual(self.load("%script@client\necho ${self:0:ip}\n", ["client"]), [])
        warnings = self.load("%script@client\necho ${dut:ip}\n", ["client"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("role dut is not in the cluster, which maps client", warnings[0])

    def test_default_role_map(self):
        # References and %exit follow default_role_map
        config = "%config\ndefault_role_map={dut:server}\n"
        self.assertEqual(self.load(config + "%script@client\necho ${dut:0:mac}\n%exit@dut\necho\n",
                                   ["client", "server"]), [])
        warnings = self.load(config + "%script@client\necho ${dut:0:mac}\n", ["client"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("role dut (server) is not in the cluster", warnings[0])
        # %script does not
        factory._warned_roles.clear()
        warnings = self.load(config + "%script@dut\necho\n%script@server\necho\n", ["server"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("role dut is not in the cluster", warnings[0])


if __name__ == '__main__':
    unittest.main()
