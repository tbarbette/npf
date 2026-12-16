import argparse
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import unittest.mock
import uuid

import npf.globals
import npf.parsing
from npf import cmdline
from npf.cluster.factory import nodePattern
from npf.cluster.node import Node
from npf.executor.dockerexecutor import DockerExecutor, SSHDockerSocket
from npf.repo.repository import Repository
from npf.tests.test_driver import Comparator

IMAGE = "debian:bookworm-slim"


def docker_available():
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


class TestDockerPattern(unittest.TestCase):
    def test_docker_scheme(self):
        m = nodePattern.match("client=docker://GNS3.client-1")
        self.assertEqual(m.group("role"), "client")
        self.assertTrue(m.group("docker"))
        self.assertEqual(m.group("addr"), "GNS3.client-1")

    def test_ssh_unchanged(self):
        m = nodePattern.match("server=user@host.example.com:/tmp/npf")
        self.assertFalse(m.group("docker"))
        self.assertEqual(m.group("user"), "user")
        self.assertEqual(m.group("addr"), "host.example.com")
        self.assertEqual(m.group("path"), "/tmp/npf")


# Like python's print, perl's print fills a buffer when stdout is a pipe, but flushes each line in a terminal
BUFFERED_EVENT = "perl -e 'print \"EVENT ready\\n\"; sleep 3'"


def event_delay(ex):
    """Runs BUFFERED_EVENT with ex. :return: how long after the start its EVENT was seen"""
    seen = []
    event = unittest.mock.Mock(is_terminated=unittest.mock.Mock(return_value=False))
    event.post.side_effect = lambda ev: seen.append(time.time())
    start = time.time()
    ex.exec(BUFFERED_EVENT, event=event)
    return seen[0] - start if seen else None


@unittest.skipUnless(docker_available(), "docker daemon not available")
class TestDockerExecutor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "npf-ut-" + uuid.uuid4().hex[:8]
        cwd = os.getcwd()
        r = subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.name, "-v", f"{cwd}:{cwd}", IMAGE, "sleep", "600"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise unittest.SkipTest("could not start %s: %s" % (IMAGE, r.stderr))
        cls.addClassCleanup(subprocess.run, ["docker", "rm", "-f", cls.name], capture_output=True)
        cls.saved_options = npf.globals.options
        npf.globals.options = argparse.Namespace(color=False)
        cls.addClassCleanup(setattr, npf.globals, "options", cls.saved_options)
        cls.ex = DockerExecutor(cls.name)


    def _in_container(self, cmd):
        return subprocess.run(["docker", "exec", self.name, "sh", "-c", cmd], capture_output=True, text=True).stdout

    def test_output_and_cwd(self):
        pid, out, err, ret = self.ex.exec("pwd; echo ERR >&2")
        # In the terminal of docker exec -t, stderr is merged with stdout
        self.assertEqual(out.split(), [os.getcwd(), "ERR"])
        self.assertEqual(ret, 0)

    def test_exit_code(self):
        _, _, _, ret = self.ex.exec("exit 3")
        self.assertEqual(ret, 3)

    def test_event_seen_when_printed(self):
        self.assertLess(event_delay(self.ex), 2)

    def test_env_not_inherited_from_host(self):
        _, out, _, _ = self.ex.exec("echo $MYVAR; echo $PATH", env={"MYVAR": "x y"})
        lines = out.splitlines()
        self.assertEqual(lines[0], "x y")
        self.assertNotIn("/Users", lines[1])

    def test_sudo_as_root(self):
        _, out, _, ret = self.ex.exec("id -u", sudo=True)
        self.assertEqual(out.strip(), "0")
        self.assertEqual(ret, 0)

    def test_timeout_kills_in_container(self):
        marker = "sleep 7%d" % (os.getpid() % 1000 + 100)
        self.ex.exec("echo start; %s" % marker, timeout=2)
        self.assertEqual(self._in_container("for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null; echo; done | grep -c '^%s'" % marker).strip(), "0")


@unittest.skipUnless(docker_available(), "docker daemon not available")
class TestDockerNotShared(unittest.TestCase):
    """A container without the experiment folder, like a GNS3 node"""

    @classmethod
    def setUpClass(cls):
        cls.name = "npf-ut-ns-" + uuid.uuid4().hex[:8]
        r = subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.name, IMAGE, "sleep", "600"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise unittest.SkipTest("could not start %s: %s" % (IMAGE, r.stderr))
        cls.addClassCleanup(subprocess.run, ["docker", "rm", "-f", cls.name], capture_output=True)
        cls.saved_options = npf.globals.options
        npf.globals.options = argparse.Namespace(color=False, cwd=os.getcwd(), experiment_folder="./")
        cls.addClassCleanup(setattr, npf.globals, "options", cls.saved_options)
        cls.root = "/tmp/npf-ut-root"
        cls.ex = DockerExecutor(cls.name, path=cls.root)
        cls.ex.run_raw("mkdir -p " + cls.root)

    def test_not_shared(self):
        self.assertFalse(self.ex.shared)
        _, out, _, _ = self.ex.exec("test -e %s && echo yes || echo no" % os.getcwd())
        self.assertEqual(out.strip(), "no")

    def test_runs_in_remote_root(self):
        _, out, _, ret = self.ex.exec("pwd")
        self.assertEqual(ret, 0)
        self.assertTrue(out.strip().startswith(self.root), out)

    def test_write_file(self):
        self.ex.writeFile("hello.txt", self.root, "hi there\n", sudo=False)
        _, out, _, _ = self.ex.exec("cat %s/hello.txt" % self.root)
        self.assertEqual(out.strip(), "hi there")

    def test_timeout_kills(self):
        marker = "sleep 8%d" % (os.getpid() % 1000 + 100)
        self.ex.exec("echo start; %s" % marker, timeout=2)
        _, out = self.ex.run_raw("for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null; echo; done | grep -c '^%s'" % marker)
        self.assertEqual(out.strip(), "0")


# Runs the command of `docker exec` on this machine, to test what NPF does around docker without a daemon
STAND_IN = """#!/bin/bash
[ "$1" = exec ] || exit 0
shift
while [[ "$1" == -* ]]; do shift; done
shift
exec "$@"
"""

# The client reads a %file and ends the run. The server must then be killed in the container. The client has a delay
# rather than a waitfor=, with which this test would hang, not fail, if the server could not start.
NPF_TEST = """%config
n_runs=1
n_retry=0
timeout=20

%variables
N={1,2}

%file@client value.txt
value $N

%script@server autokill=false
echo $$ >> PIDS
sleep 100

%script@client delay=1
pwd >> PIDS.cwd
echo RESULT-VALUE $(grep -o '[0-9]*' value.txt)
"""


class TestDockerStandIn(unittest.TestCase):
    """A whole NPF run on docker:// nodes. Here docker is a script that runs the commands on this machine."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="npf-ut-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.folder = os.path.join(self.dir, "experiment")
        os.mkdir(self.folder)
        for saved in (npf.globals.roles, Node._nodes):
            self.addCleanup(lambda d, content: (d.clear(), d.update(content)), saved, dict(saved))
            saved.clear()
        self.addCleanup(setattr, npf.globals, "options", npf.globals.options)
        npf.globals.options = argparse.Namespace(color=False)
        self.start()

    def start(self):
        """Sets self.name, the container, and self.root, a folder that it does not share with the host"""
        os.mkdir(os.path.join(self.dir, "bin"))
        docker = os.path.join(self.dir, "bin", "docker")
        with open(docker, "w") as f:
            f.write(STAND_IN)
        os.chmod(docker, 0o755)
        path = unittest.mock.patch.dict(os.environ, PATH=os.path.dirname(docker) + ":" + os.environ["PATH"])
        path.start()
        self.addCleanup(path.stop)
        self.name = "stand-in"
        self.root = os.path.join(self.dir, "container")

    def run_npf(self, options):
        """Runs NPF_TEST with the client and the server in the container. :return: VALUE for each N"""
        pids = self.root + ".pids"
        script = os.path.join(self.dir, "t.npf")
        with open(script, "w") as f:
            f.write(NPF_TEST.replace("PIDS", pids))
        parser = argparse.ArgumentParser()
        cmdline.add_verbosity_options(parser)
        cmdline.add_building_options(parser)
        cmdline.add_testing_options(parser, regression=False)
        cmdline.add_graph_options(parser)
        node = "docker://%s%s" % (self.name, options)
        args = parser.parse_args(["--test", script, "--force-retest", "--experiment-folder", self.folder,
                                  "--cluster", "client=" + node, "server=" + node])
        npf.parsing.parse_nodes(args)
        series, _ = Comparator([Repository.get_instance("local", options=args)]).run(
            test_name=args.test_files, tags=args.tags, options=args)
        container = DockerExecutor(self.name)
        self.cwd = container.run_raw("cat %s.cwd" % pids)[1].split()
        left = container.run_raw("for p in $(cat %s); do echo run; kill -0 $p && echo alive; done" % pids)[1]
        self.assertEqual(left.split(), ["run", "run"], "a server per run, killed at its end")
        return {run.read_variables()["N"]: results["VALUE"] for run, results in series[0][2].items()}

    def test_shared(self):
        self.assertEqual(self.run_npf(",nfs=1"), {1: [1.0], 2: [2.0]})
        for cwd in self.cwd:
            self.assertEqual(os.path.dirname(cwd), os.path.realpath(self.folder))

    def test_not_shared(self):
        self.assertEqual(self.run_npf(",nfs=0,path=" + self.root), {1: [1.0], 2: [2.0]})
        for cwd in self.cwd:
            self.assertEqual(os.path.realpath(os.path.dirname(cwd)), os.path.realpath(self.root))

    def test_send_folder(self):
        local = os.path.join(self.dir, "local")
        os.makedirs(os.path.join(local, "build", "src"))
        for f in ("build/configure", "build/src/a file.c", "build/src/a.o"):
            with open(os.path.join(local, f), "w") as fd:
                fd.write("x")
        os.chmod(os.path.join(local, "build/configure"), 0o755)
        ex = DockerExecutor(self.name, path=self.root)

        def files():
            return sorted(ex.run_raw("cd %s && find build -type f" % self.root)[1].splitlines())

        # With --remote-build, only the sources are sent. A file of git that was deleted locally is skipped.
        self.assertEqual(ex.sendFolder("build", local, only=set()), (0, 0))
        sources = {os.path.join(local, f) for f in ("build/configure", "build/src/a file.c", "build/deleted.c")}
        self.assertGreater(ex.sendFolder("build", local, only=sources)[0], 0)
        self.assertEqual(files(), ["build/configure", "build/src/a file.c"])
        self.assertEqual(ex.run_raw("test -x %s/build/configure" % self.root)[0], 0)
        ex.sendFolder("build", local)
        self.assertEqual(files(), ["build/configure", "build/src/a file.c", "build/src/a.o"])


@unittest.skipUnless(docker_available(), "docker daemon not available")
class TestDockerRun(TestDockerStandIn):
    """The same in a real container, that shares the experiment folder"""

    def start(self):
        self.name = "npf-ut-run-" + uuid.uuid4().hex[:8]
        self.root = "/tmp/npf-ut-root"
        r = subprocess.run(["docker", "run", "-d", "--rm", "--name", self.name, "-v", f"{self.folder}:{self.folder}",
                            IMAGE, "sleep", "600"], capture_output=True, text=True)
        if r.returncode != 0:
            self.skipTest("could not start %s: %s" % (IMAGE, r.stderr))
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", self.name], capture_output=True)


class TestSSHDockerSocket(unittest.TestCase):
    def test_command(self):
        cmd = SSHDockerSocket.command("ssh://bob@lab.example.com:2222", "/tmp/x/docker.sock", "/var/run/docker.sock")
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("-N", cmd)
        self.assertEqual(cmd[cmd.index("-L") + 1], "/tmp/x/docker.sock:/var/run/docker.sock")
        self.assertEqual(cmd[cmd.index("-p") + 1], "2222")
        self.assertEqual(cmd[-2:], ["--", "bob@lab.example.com"])
        self.assertNotIn("-p", SSHDockerSocket.command("ssh://lab", "/tmp/x", "/y"))

    def test_unreachable_falls_back(self):
        SSHDockerSocket._tunnels.pop("ssh://nonexistent.invalid", None)
        self.addCleanup(SSHDockerSocket._tunnels.pop, "ssh://nonexistent.invalid", None)
        with unittest.mock.patch("builtins.print"):
            self.assertEqual(SSHDockerSocket.endpoint("ssh://nonexistent.invalid"), "ssh://nonexistent.invalid")


def ssh_localhost_available():
    if not shutil.which("ssh"):
        return False
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "localhost", "true"],
                          capture_output=True).returncode == 0


@unittest.skipUnless(docker_available() and ssh_localhost_available(), "needs docker and passwordless ssh to localhost")
class TestDockerOverSSH(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "npf-ut-ssh-" + uuid.uuid4().hex[:8]
        r = subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.name, IMAGE, "sleep", "600"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise unittest.SkipTest("could not start %s: %s" % (IMAGE, r.stderr))
        cls.addClassCleanup(subprocess.run, ["docker", "rm", "-f", cls.name], capture_output=True)
        cls.saved_options = npf.globals.options
        npf.globals.options = argparse.Namespace(color=False, cwd=os.getcwd(), experiment_folder="./")
        cls.addClassCleanup(setattr, npf.globals, "options", cls.saved_options)
        SSHDockerSocket._tunnels.pop("ssh://localhost", None)

    def test_one_shared_connection(self):
        a = DockerExecutor(self.name, host="ssh://localhost", path="/tmp/npf-ut-ssh")
        b = DockerExecutor(self.name, host="ssh://localhost", path="/tmp/npf-ut-ssh")
        for ex in (a, b, a):
            _, out, _, ret = ex.exec("echo hello")
            self.assertEqual((out.strip(), ret), ("hello", 0))
        tunnel = SSHDockerSocket._tunnels["ssh://localhost"]
        self.assertIsNotNone(tunnel, "forwarding failed, fell back to docker's ssh transport")
        self.assertIsNone(tunnel.proc.poll())
        self.assertEqual(a._docker("ps")[1:3], ["-H", "unix://" + tunnel.sock])
        self.assertEqual(oct(os.stat(tunnel.dir).st_mode & 0o777), "0o700")

    def test_tunnel_removed_at_close(self):
        tunnel = SSHDockerSocket._tunnels.get("ssh://localhost") or SSHDockerSocket("ssh://localhost")
        d = tunnel.dir
        tunnel.close()
        self.assertFalse(os.path.exists(d))
        SSHDockerSocket._tunnels.pop("ssh://localhost", None)


if __name__ == '__main__':
    unittest.main()
