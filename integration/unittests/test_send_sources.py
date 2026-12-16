import argparse
import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import npf.globals
from npf.osutils import git_sources


def _folder(test):
    folder = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, folder)
    return folder


def _write(path, content="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)


class TestGitSources(unittest.TestCase):
    """git_sources() lists what a node needs to build a git repository itself: the tracked files, not the build products"""

    def test_sources(self):
        folder = _folder(self)
        repo = os.path.join(folder, "build", "sw")
        _write(os.path.join(repo, ".gitignore"), "*.o\nbin/\n")
        _write(os.path.join(repo, "src", "a.c"))
        _write(os.path.join(repo, "Makefile"))
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
        _write(os.path.join(repo, "src", "a.c"), "changed")  # A local change: the file is still listed
        _write(os.path.join(repo, "src", "new.c"))  # Untracked and not ignored: often a build product
        _write(os.path.join(repo, "src", "added.c"))
        subprocess.run(git + ["add", "-N", "src/added.c"], check=True)  # A new source, added to git
        _write(os.path.join(repo, "src", "a.o"))  # Ignored build products
        _write(os.path.join(repo, "bin", "sw"))

        files = git_sources(repo)
        self.assertEqual(files, {os.path.join(repo, f) for f in (".gitignore", "Makefile", "src/a.c", "src/added.c")})

    def test_not_git(self):
        folder = _folder(self)
        _write(os.path.join(folder, "a.c"))
        self.assertIsNone(git_sources(folder))


class TestSendFolderOnly(unittest.TestCase):
    """sendFolder(only=...) sends only the given files, and does not walk the folders that have none of them"""

    def setUp(self):
        saved = npf.globals.options
        self.addCleanup(setattr, npf.globals, "options", saved)
        npf.globals.options = argparse.Namespace(color=False, sshconfig=False, quiet=True, show_cmd=False, debug=False)

    def send(self, local, only=None):
        from npf.executor.sshexecutor import SSHExecutor
        sftp = mock.MagicMock()
        sftp.listdir.return_value = []
        sent = []
        sftp.put.side_effect = lambda l, r: sent.append(os.path.normpath(r))
        ex = SSHExecutor("root", "n1", "/remote/", 22)
        out = io.StringIO()
        with mock.patch.object(ex, "get_connection"), \
                mock.patch("paramiko.SFTPClient.from_transport", return_value=sftp), \
                contextlib.redirect_stdout(out):
            ex.sendFolder("build", local=local, only=only)
        made = sorted(os.path.normpath(c.args[0]) for c in sftp.mkdir.call_args_list)
        return sorted(sent), made, out.getvalue()

    def test_only(self):
        folder = _folder(self)
        for f in ("build/src/a.c", "build/src/a.o", "build/Makefile", "build/objs/b.o"):
            _write(os.path.join(folder, f))
        only = {os.path.join(folder, f) for f in ("build/src/a.c", "build/Makefile")}
        sent, made, _ = self.send(folder, only)
        self.assertEqual(sent, ["/remote/build/Makefile", "/remote/build/src/a.c"])
        self.assertNotIn("/remote/build/objs", made, "a folder without sources is not made on the node")

    def test_all(self):
        folder = _folder(self)
        for f in ("build/src/a.c", "build/src/a.o"):
            _write(os.path.join(folder, f))
        sent, _, _ = self.send(folder)
        self.assertEqual(sent, ["/remote/build/src/a.c", "/remote/build/src/a.o"])

    def test_debug(self):
        npf.globals.options.debug = True
        folder = _folder(self)
        _write(os.path.join(folder, "build", "a.c"), "12345")
        _, _, out = self.send(folder)
        self.assertIn("[DEBUG] Sent %s (5 bytes) to n1" % os.path.join(folder, "build", "a.c"), out)
        self.assertTrue(out.startswith("\n"), "the first file starts a new line after 'Sending ...'")


class _FolderSFTP:
    """The SFTP client of a node whose files are in a local folder"""
    listdir, stat, chmod, mkdir = (staticmethod(f) for f in (os.listdir, os.stat, os.chmod, os.mkdir))

    @staticmethod
    def put(local, remote):
        shutil.copyfile(local, remote)

    @staticmethod
    def utime(path, times):
        os.utime(path, tuple(int(t) for t in times))  # SFTP dates are in seconds

    def close(self):
        pass


class TestSendFolderChanged(unittest.TestCase):
    """sendFolder() sends again a file that changed, even when its size is the same"""

    def setUp(self):
        saved = npf.globals.options
        self.addCleanup(setattr, npf.globals, "options", saved)
        npf.globals.options = argparse.Namespace(color=False, sshconfig=False, quiet=True, show_cmd=False)
        self.local = _folder(self)
        self.node = _folder(self)
        self.now = time.time()

    def write(self, content, age):
        """Writes the local file, as if it was age seconds ago"""
        f = os.path.join(self.local, "build", "prog")
        _write(f, content)
        os.utime(f, (self.now - age, self.now - age))

    def sent_at(self, age):
        """Dates the copy of the node as if it was made age seconds ago"""
        os.utime(os.path.join(self.node, "build", "prog"), (self.now - age, self.now - age))

    def send(self, path="build"):
        """:return: the bytes sent, the bytes skipped, and the content on the node"""
        from npf.executor.sshexecutor import SSHExecutor
        ex = SSHExecutor("root", "n1", self.node, 22)
        with mock.patch.object(ex, "get_connection"), \
                mock.patch("paramiko.SSHClient.load_system_host_keys"), \
                mock.patch("paramiko.SFTPClient.from_transport", return_value=_FolderSFTP()):
            sent, skipped = ex.sendFolder(path, local=self.local)
        with open(os.path.join(self.node, "build", "prog")) as f:
            return sent, skipped, f.read()

    def test_same_size(self):
        for path in ("build", "build/prog"):
            with self.subTest(path=path):
                self.write("N=10", age=100.5)
                self.send(path)
                self.assertEqual(self.send(path), (0, 4, "N=10"), "nothing changed")
                self.write("N=20", age=50)
                self.assertEqual(self.send(path), (4, 0, "N=20"))
                self.write("N=30", age=500)
                self.assertEqual(self.send(path), (4, 0, "N=30"), "back to an older build")

    def test_copy_with_the_date_it_was_sent_at(self):
        # From a version of NPF that did not set the date: it may be an old build, so it is sent once more
        self.write("N=10", age=100)
        self.send()
        self.sent_at(50)
        self.assertEqual(self.send()[:2], (4, 0))
        self.assertEqual(self.send()[:2], (0, 4))

    def test_only_on_the_node(self):
        _write(os.path.join(self.node, "build", "prog"), "N=10")
        self.assertEqual(self.send("build/prog"), (0, 4, "N=10"))

    def test_remote_build(self):
        npf.globals.options.remote_build = True
        self.write("N=10", age=100)
        self.send()
        copy = os.path.join(self.node, "build", "prog")
        self.assertGreaterEqual(os.stat(copy).st_mtime, int(self.now), "newer than the builds of the node, for make")
        self.assertEqual(self.send(), (0, 4, "N=10"), "nothing changed")
        # Changed while the node was building the previous copy
        self.sent_at(50)
        self.write("N=20", age=40)
        self.assertEqual(self.send(), (4, 0, "N=20"))
        self.assertGreaterEqual(os.stat(copy).st_mtime, int(self.now))


if __name__ == '__main__':
    unittest.main()
