import inspect
import unittest

from npf.executor.dockerexecutor import DockerExecutor
from npf.executor.localexecutor import LocalExecutor
from npf.executor.sshexecutor import SSHExecutor

try:
    from npf.executor.enoslibexecutor import EnoslibExecutor
except ImportError:
    EnoslibExecutor = None

REMOTE = [e for e in (SSHExecutor, DockerExecutor, EnoslibExecutor) if e is not None]


class TestExecutorInterface(unittest.TestCase):
    """NPF calls all the executors in the same way: an argument added to one must be accepted by the others"""

    def check(self, method, reference, executors):
        expected = set(inspect.signature(getattr(reference, method)).parameters)
        for executor in executors:
            with self.subTest(executor=executor.__name__):
                self.assertEqual(expected - set(inspect.signature(getattr(executor, method)).parameters), set())

    def test_exec(self):
        self.check("exec", LocalExecutor, REMOTE)

    def test_send_folder(self):
        # The local executor has nothing to send
        self.check("sendFolder", SSHExecutor, REMOTE)

    def test_write_file(self):
        self.check("writeFile", LocalExecutor, REMOTE)


if __name__ == '__main__':
    unittest.main()
