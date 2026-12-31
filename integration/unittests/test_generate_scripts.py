import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import npf.globals
from npf.cluster.node import Node
from npf.repo.repository import Repository
from npf.tests.main import main


class TestGenerateScripts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.test = self.root / "sample.npf"
        self.output = self.root / "scripts"
        for state in (npf.globals.roles, Node._nodes, Repository._repo_cache):
            saved = patch.dict(state, clear=True)
            saved.start()
            self.addCleanup(saved.stop)
        for name in ("npf.globals.options", "multiprocessing.set_start_method"):
            saved = patch(name)
            saved.start()
            self.addCleanup(saved.stop)

    def generate(self, *args):
        argv = ["npf", "click-2022", "--test", str(self.test), "--experiment-folder", str(self.root),
                "--generate-scripts", str(self.output), *args]
        with patch("sys.argv", argv):
            main()

    def test_offline(self):
        self.test.write_text("""%variables
N={1,2}
MODE=off
%require
exit 1
%init-file@server start.txt
setup
%init@server
echo start
%file@client input-${N}.txt
value=$N
$NPF_SCRIPT_PATH
%script@client-* delay=2 waitfor=READY sudo=true jinja
echo $NPF_NODE $NPF_NODE_ID $NPF_MULTI {{ N + 1 }} ${server:ip}
%script@server ifeq-MODE=on
echo $MODE ${client:0:ip}
%script@server ifeq-MODE=off
echo skipped
%exit
echo exit $N
%cleanup@server
echo stop
%pyexit
raise AssertionError()
%pypost
raise AssertionError()
""")
        probe = self.root / ".access_test"
        probe.write_text("keep")
        for name in ("npf.executor.localexecutor.LocalExecutor.exec", "npf.executor.sshexecutor.SSHExecutor._connect",
                     "npf.executor.dockerexecutor.DockerExecutor._docker", "socket.gethostbyname",
                     "npf.tests.build.Build.build", "npf.repo.repository.Repository.get_last_build",
                     "npf.tests.test.Test.create_files", "npf.tests.main.generate_outputs"):
            guard = patch(name, side_effect=AssertionError(name))
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)
        self.generate("--cluster", "client=c1.invalid,multi=2", "client=c2.invalid", "server=docker://server1",
                      "--variables", "MODE=on", "--config", "n_runs=3")
        self.assertEqual(probe.read_text(), "keep")
        folder, = self.output.iterdir()
        self.assertEqual((folder / "init/server1/start.txt").read_text(), "setup\n")
        self.assertEqual(len(list(folder.rglob("*.sh"))), 12)
        for i in (1, 2):
            run = folder / ("run-%03d" % i)
            for node, index, multi in (("c1.invalid", 0, 2), ("c2.invalid", 1, 1)):
                value, path = (run / node / ("input-%d.txt" % i)).read_text().splitlines()
                self.assertEqual(value, "value=%d" % i)
                self.assertEqual((run / node / path).resolve(), self.root.resolve())
                scripts = sorted((run / node).glob("*.sh"))
                self.assertEqual(len(scripts), multi)
                for j, script in enumerate(scripts, 1):
                    self.assertIn("delay=2 waitfor=READY sudo=true", script.read_text())
                    self.assertIn("echo %s %d %d %d server1" % (node, index, j, i + 1), script.read_text())
            server, = (run / "server1").glob("*.sh")
            self.assertIn("echo on c1.invalid", server.read_text())
            exit_script, = (run / "localhost").glob("*.sh")
            self.assertIn("echo exit %d" % i, exit_script.read_text())

    def test_import_and_no_init(self):
        module = self.root / "modules"
        module.mkdir()
        (module / "sample.npf").write_text("%init\necho init\n%script\necho $NPF_NODE $X\n")
        self.test.write_text("%variables\nX=ok\n%import@server sample waitfor=READY\n")
        self.generate("--no-init", "--cluster", "server=offline.invalid")
        script, = self.output.rglob("*.sh")
        self.assertIn("echo offline.invalid ok", script.read_text())
        self.assertIn("READY", script.read_text())

    def test_file_cannot_escape(self):
        self.test.write_text("%variables\nNAME=../outside\n%file ${NAME}\noops\n")
        with self.assertRaisesRegex(ValueError, "Invalid generated file name"):
            self.generate()
        self.assertFalse(list(self.output.rglob("outside")))

    def test_no_overwrite(self):
        self.test.write_text("%script\necho original\n")
        self.generate()
        script, = self.output.rglob("*.sh")
        self.test.write_text("%script\necho changed\n")
        with self.assertRaises(FileExistsError):
            self.generate()
        self.assertIn("echo original", script.read_text())

    def test_offline_options(self):
        for args in (("--gns3", "lab", "--gns3-start"), ("--exp-design", "gp(42)")):
            with self.subTest(args=args), patch("npf.cluster.gns3.discover") as discover:
                with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit) as error:
                    self.generate(*args)
                self.assertEqual(error.exception.code, 2)
                discover.assert_not_called()
                self.assertFalse(self.output.exists())
