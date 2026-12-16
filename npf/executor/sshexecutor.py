import codecs
import multiprocessing
import os
import re
import shlex
import uuid
import threading
import time
from multiprocessing import Queue
from typing import List
import warnings
from cryptography.utils import CryptographyDeprecationWarning

import npf.globals
from npf.tests.eventbus import EventBus
with warnings.catch_warnings():
    warnings.filterwarnings('ignore', category=CryptographyDeprecationWarning)
    import paramiko
from .executor import Executor

from paramiko.buffered_pipe import PipeTimeout
import socket
import stat

class SSHExecutor(Executor):

    def __init__(self, user, addr, path, port):
        super().__init__()
        self.user = user
        self.addr = addr
        if path[-1] == '/':
            self.path = path
        else:
            self.path = path + '/'
        self.port = port
        self.ssh = False
        self.identityfile = None
        self.ssh_config = None
        # Connection parameters that win over ~/.ssh/config (hostname, username, port, identityfile, proxycommand),
        # e.g. the ones enoslib gives ansible for a host. %h, %p and %r in proxycommand are expanded as ssh does.
        self.overrides = {}
        # Scripts run in threads and share one connection, each in its own channel
        self._lock = threading.Lock()
        #Executor should not make any connection in init as parameters can be overwritten afterward

    def __del__(self):
        if self.ssh:
            self.ssh.close()

    def get_connection(self, cache=True):
        """The connection to the node, shared by all its scripts. With cache=False, a new one the caller closes."""
        if not cache:
            return self._connect()
        with self._lock:
            transport = self.ssh.get_transport() if self.ssh else None
            if not transport or not transport.is_active():
                if self.ssh:
                    self.ssh.close()
                self.ssh = self._connect()
                # Keeps it open through gateways and NATs while no script runs
                self.ssh.get_transport().set_keepalive(30)
            return self.ssh

    def _exec_command(self, cmd, pty=False):
        """Runs cmd in a new channel of the shared connection.

        :return: stdin, stdout, stderr, and the connection to close after the command when the shared one could not
                 take another channel (sshd allows MaxSessions channels per connection, 10 by default), else None
        """
        shared = self.get_connection()
        try:
            return shared.exec_command(cmd, get_pty=pty) + (None,)
        except paramiko.ssh_exception.SSHException:
            # A refused channel is not always a ChannelException: threads opening channels at the same time share
            # the error of the transport
            if not shared.get_transport().is_active():
                # The connection died (e.g. the node rebooted), get_connection makes a new one
                return self.get_connection().exec_command(cmd, get_pty=pty) + (None,)
            own = self._connect()
            return own.exec_command(cmd, get_pty=pty) + (own,)

    def _connect(self):
        import paramiko
        ssh = paramiko.SSHClient()

        cfg = {'hostname': self.addr, 'username': self.user, 'port': self.port, 'identityfile': self.identityfile}

        #Inspired by https://gist.github.com/acdha/6064215
        ssh_config=None
        if npf.globals.options.sshconfig:
            ssh_config = paramiko.SSHConfig()
            user_config_file = os.path.expanduser("~/.ssh/config")
            if os.path.exists(user_config_file):
                with open(user_config_file) as f:
                    ssh_config.parse(f)

            user_config = ssh_config.lookup(cfg['hostname'])
            for k in ('hostname', 'username', 'port', 'identityfile', 'proxycommand'):
                if k in user_config:
                    cfg[k] = user_config[k]

        cfg.update({k: v for k, v in self.overrides.items() if v is not None})
        if self.overrides.get('proxycommand'):
            tokens = {'%': '%', 'h': cfg['hostname'], 'p': str(cfg['port']), 'r': cfg['username'] or ''}
            cfg['proxycommand'] = re.sub(r'%([%hpr])', lambda m: tokens[m.group(1)], self.overrides['proxycommand'])
        if cfg.get('proxycommand'):
            # Through a shell, as ssh does: paramiko runs it directly, without $(...), pipes or ~
            cfg['sock'] = paramiko.ProxyCommand(shlex.join(["/bin/sh", "-c", cfg['proxycommand']]))

        keys = cfg["identityfile"]
        if keys and not type(keys) is list:
            keys = [keys]
        self.ssh_config = cfg
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        # paramiko loads any key type itself, and still tries the agent and the default keys
        ssh.connect(cfg["hostname"], username=cfg["username"], port=int(cfg["port"]), sock=cfg.get('sock'),
                    key_filename=[os.path.expanduser(k) for k in keys] if keys else None)
        return ssh


    def exec(self, cmd, bin_paths : List[str] = None,
             queue: Queue = None, options = None,
             stdin = None, timeout=None, sudo=False, testdir=None,
             event=None, title=None, env={}, virt = "", raw = False, nokill = False, hardkill = None):
        if testdir:
            cmd = "mkdir -p " + testdir + " && cd " + testdir + ";\n" + cmd;
        if not title:
            title = self.addr
        else:
            title = self.addr + ' - ' + title
        if not event:
            event = EventBus()
        if bin_paths is None:
            bin_paths = []
        path_list = [p if os.path.isabs(p) else os.path.join(self.path, p) for p in bin_paths]
        if options and options.show_cmd:
            print("Executing on %s%s (PATH+=%s) :\n%s" % (self.addr,(' with sudo' if sudo and self.user != "root" else ''),':'.join(path_list) + (("NS:"  + virt) if virt else ""), cmd.strip()))

        # The pre-command goes into the test folder
        pre = 'cd '+ self.path + ';\n'

        env_str = self.get_env_str(env, options)
        if path_list:
            path_cmd = 'export PATH="%s:$PATH"\n' % (':'.join(path_list))
        else:
            path_cmd = ''

        # Inherited by all the processes of the script, also the ones that leave its session or lose their parent, so
        # that _kill_leftovers() finds them
        marker = uuid.uuid4().hex[:16]
        cmd = "export NPF_SCRIPT_ID=" + marker + "\n" + env_str + cmd
        if sudo and self.user != "root":
            # -n: in the terminal of the script, sudo would wait for a password instead of failing
            cmd = ("sudo -n -E  mkdir -p "+testdir+" && " if testdir else "") + "sudo -n -E " + virt + " bash -c '"+path_cmd + cmd.replace("'", "'\"'\"'") + "'";
        else:
            cmd = virt + " bash -c '" + path_cmd + cmd.replace("'", "'\"'\"'") + "'";

        own = None
        ssh_stdout = None
        try:
            #First echo the pid of the shell, so it can be recovered and killed in case of kill from another script
            #Then launch the pre-command (goes to the right folder)
            #Then the user command, wrapped with sudo and/or bash if needed
            final_command = "echo $$;"+ pre + cmd + " ; retval=$? ; echo '' ; exit $retval"
            # In a terminal, programs flush their output at each line instead of when their buffer is full, so EVENTs
            # are seen when printed. Its echo is disabled before stdin is sent, once the pid is read. stderr goes
            # to the same terminal.
            pty = not raw
            if pty:
                final_command = "stty -echo 2>/dev/null; " + final_command
            ssh_stdin, ssh_stdout, ssh_stderr, own = self._exec_command(final_command, pty)
            if stdin is not None and not pty:
                ssh_stdin.write(stdin)
            channels = [ssh_stdout, ssh_stderr]
            # Lines, joined at the end: appending to a string copies it, which takes minutes for a few MB of output
            output = [[], []]
            buffers = ['','']
            # recv() can split a multi-byte character: decode incrementally
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            rpid = -1
            # EVENTs of the current partial line already posted, see below
            partial_events = 0
            pid = os.getpid()
            step = 0.2
            deadline = time.time() + timeout if timeout is not None else None
            # When the script was asked to stop. It then has hardkill ms to exit, and print its last results.
            stopping = None
            grace = (5000 if hardkill is None else float(hardkill)) / 1000

            def read():
                """Reads what the script printed. :return: whether there was something to read"""
                nonlocal rpid, partial_events
                received = False
                for channel in channels:
                    chan = channel.channel
                    if not chan.recv_ready():
                        continue
                    received = True
                    *lines, buffers[0] = (buffers[0] + decoder.decode(chan.recv(65536))).split("\n")
                    for line in lines:
                        line += "\n"
                        if rpid == -1:
                            rpid = int(line)
                            if stdin is not None and pty:
                                ssh_stdin.write(stdin)
                        else:
                            if options and not options.quiet:
                                self._print(title, line, False)
                            self.searchEvent(line, event, skip=partial_events)
                            partial_events = 0
                            output[0].append(line)
                return received

            while not ssh_stdout.channel.exit_status_ready() or ssh_stdout.channel.recv_ready() or ssh_stderr.channel.recv_ready():
                try:
                    # Waits only when there was nothing to read: a script printing a lot would otherwise be read at a
                    # few kB/s, and block once the SSH window is full
                    if not read():
                        # A line printed without its newline (e.g. printf "EVENT ready"), once the output pauses
                        if buffers[0] and rpid != -1:
                            partial_events = self.searchEvent(buffers[0], event, skip=partial_events)
                        if event.is_terminated():
                            # Returns as soon as the script exited
                            ssh_stdout.channel.status_event.wait(step)
                        else:
                            event.wait_for_termination(step)
                except PipeTimeout:
                    pass
                except socket.timeout:
                    self._print(title, "Interrupted by timeout", True)
                    event.wait_for_termination(step)
                except KeyboardInterrupt:
                    event.terminate()
                    return -1, ''.join(output[0]), ''.join(output[1]), 0
                if deadline is not None and pid != 0 and time.time() > deadline:
                    # Stopped as the other scripts, which the end of the test stops
                    event.terminate()
                    pid = 0
                if event.is_terminated() and (not nokill or pid == 0):
                    if stopping is None:
                        stopping = time.time()
                        if options and options.debug:
                            print("[DEBUG] %s: Interrupting it, it has %gs to exit" % (title, grace))
                        if pty and not ssh_stdin.channel.closed:
                            # Ctrl-C: one SIGINT for the processes of the script, that sudo passes on to its command.
                            # Programs that exit cleanly on a first signal, such as click, die at once on a second.
                            ssh_stdin.channel.send(chr(3))
                        else:
                            stopping -= grace
                    if time.time() - stopping > grace:
                        if options and options.debug:
                            print("[DEBUG] %s: Still running after %gs, killing it" % (title, grace))
                        break

            if stopping is not None and rpid > 1:
                # Kills what is left of it (all of it if it did not exit in time, else what it started in the
                # background), then reads what it printed meanwhile
                self._kill_leftovers(rpid, marker, sudo, title)
                ssh_stdout.channel.status_event.wait(1)
                read()

            if event.is_terminated():
                ret = 0 #Ignore return code because we kill it before completion.
            else:
                ret = ssh_stdout.channel.recv_exit_status()
            return pid, ''.join(output[0]), ''.join(output[1]), ret
        except socket.gaierror as e:
            print("Error while connecting to %s" % self.addr)
            print(e)
            return 0,'','',-1
        except paramiko.ssh_exception.SSHException as e:
            print("Error while connecting to %s" % self.addr)
            print(e)
            return 0,'','',-1
        finally:
            self._close(ssh_stdout, own)

    # The processes of a script: the session of the shell that sshd started (its pid is the id of the session), the
    # ones they started in their own session, such as the command of sudo with use_pty, and the ones with its
    # NPF_SCRIPT_ID, such as that command once sudo died. Killed with SIGTERM, then SIGKILL, each time waiting up to 5 s
    # for them to be gone. It prints the ones that are still there.
    LEFTOVERS = ("procs() { { ps -e -o pid= -o sid= -o ppid= | awk -v s=%d '{ sid[$1] = $2; pp[$1] = $3 } "
                 "END { for (p in sid) { q = p; while (q + 0 > 1) { if (sid[q] + 0 == s) { print p; break }; q = pp[q] } } }'; "
                 "grep -lsxz 'NPF_SCRIPT_ID=%s' /proc/[0-9]*/environ | cut -d/ -f3; } | sort -un; }; "
                 "for sig in TERM KILL; do "
                 "p=$(procs); [ -z \"$p\" ] && exit 0; kill -$sig $p 2>/dev/null; "
                 "for i in $(seq 50); do sleep 0.1; [ -z \"$(procs)\" ] && exit 0; done; "
                 "done; echo $(procs); exit 1")

    def _kill_leftovers(self, rpid, marker, sudo, title):
        """Kills what is left of a script that was asked to stop, and waits for it to be gone, so nothing of a run
        still runs when the next one starts"""
        k = "sh -c " + shlex.quote(self.LEFTOVERS % (rpid, marker))
        if sudo and self.user != "root":
            k = "sudo -n " + k
        _, k_out, _, k_own = self._exec_command(k)
        try:
            if not k_out.channel.status_event.wait(timeout=15):
                self._print(title, "Could not kill the processes of the script", True)
            elif k_out.channel.recv_exit_status() != 0:
                self._print(title, "Could not kill processes %s of the script" % k_out.read().decode().strip(), True)
        finally:
            self._close(k_out, k_own)

    @staticmethod
    def _close(stdout, own):
        """Closes the channel of a command, and its connection if it is not the shared one"""
        if stdout is not None:
            stdout.channel.close()
        if own is not None:
            own.close()

    def writeFile(self,filename,path_to_root,content,sudo=False):
        f = open(filename, "w")
        f.write(content)
        f.close()

        try:
            with paramiko.SSHClient() as ssh:
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                ssh.load_system_host_keys()
                try:
                    ssh = self.get_connection()
                except Exception as e:
                    print("Cannot connect to %s with username %s" % (self.addr,self.user))
                    raise e

                transport = ssh.get_transport()
                with transport.open_channel(kind='session') as channel:
                    channel.exec_command(('sudo ' if sudo else '') + 'mkdir -p %s/%s' % (self.path, path_to_root))
                    if channel.recv_exit_status() != 0:
                        print("Could not create folder %s/%s!" % (self.path, path_to_root))
                        return False
                with transport.open_channel(kind='session') as channel:
                    channel.exec_command('cat - | ' + ('sudo ' if sudo else '') + 'tee %s/%s/%s &> /dev/null' % (self.path,path_to_root,filename))
                    channel.sendall(content)
                    channel.shutdown_write()
                    return channel.recv_exit_status() == 0
        except paramiko.ssh_exception.SSHException as e:
            print("Error while connecting to %s" % self.addr)
            raise e

    @staticmethod
    def _up_to_date(local, remote, remote_build):
        """Whether the copy of a file on the node is the local one, from the size and the date, in seconds with SFTP"""
        if local.st_size != remote.st_size:
            return False
        if remote_build:
            return int(local.st_mtime) <= remote.st_mtime
        # Not only a newer file: an older build may replace a newer one
        return int(local.st_mtime) == remote.st_mtime

    @staticmethod
    def _put(sftp, local, remote, attr, remote_build):
        """Sends a file with its mode and its date, for _up_to_date(). With remote_build, the copy keeps the date it is
        sent at: make would ignore a source that changed before the last build of the node, but was sent after it."""
        sftp.put(local, remote)
        sftp.chmod(remote, attr.st_mode)
        if not remote_build:
            sftp.utime(remote, (attr.st_atime, attr.st_mtime))

    def sendFolder(self, path, local = None, only = None):
        """Sends the files of the local folder path (in local if given) that are missing on the node or have another
        size or date there. If only is given, a set of absolute local paths, only these files are sent.
        :return: the bytes sent, and the bytes already on the node"""
        sftp = None
        debug = getattr(npf.globals.options, "debug", False)
        remote_build = getattr(npf.globals.options, "remote_build", False)
        only_dirs = None
        if only is not None:
            only_dirs = set()
            for f in only:
                d = os.path.dirname(f)
                while d not in only_dirs and d != os.path.dirname(d):
                    only_dirs.add(d)
                    d = os.path.dirname(d)
        first_debug = [True]

        def debug_sent(name, size):
            # The caller printed "Sending ..." without a newline
            print("%s[DEBUG] Sent %s (%d bytes) to %s" % ("\n" if first_debug[0] else "", name, size, self.addr))
            first_debug[0] = False

        try:
            with paramiko.SSHClient() as ssh:
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                ssh.load_system_host_keys()
                try:
                    ssh = self.get_connection()
                except Exception as e:
                    print("Cannot connect to %s with username %s" % (self.addr,self.user))
                    raise e

                transport = ssh.get_transport()

                sftp = paramiko.SFTPClient.from_transport(transport)

                ignored = ['.git', '.vimhistory']
                def _send(path):
                    total = 0
                    skipped = 0
                    try:
                        rlist = sftp.listdir(self.path + path)
                        lpath = path if not local else local + os.sep + path
                        for entry in os.scandir(lpath):
                            if entry.is_file():
                                if only is not None and os.path.abspath(os.path.join(lpath, entry.name)) not in only:
                                    continue
                                remote = self.path + path + '/' + entry.name
                                es = entry.stat()
                                if not entry.name in rlist or not self._up_to_date(es, sftp.stat(remote), remote_build):
                                    try:
                                        self._put(sftp, lpath + '/' + entry.name, remote, es, remote_build)
                                        total += es.st_size
                                        if debug:
                                            debug_sent(os.path.normpath(lpath + '/' + entry.name), es.st_size)
                                    except FileNotFoundError:
                                        sftp.close()
                                        raise(Exception("Could not send %s to %s"  % (path + '/' + entry.name, remote)))
                                    except PermissionError:
                                        # E.g. a perf.data recorded as root in a build folder: the rest is still useful
                                        print("Warning: could not read %s, so it is not sent to %s" %
                                              (lpath + '/' + entry.name, self.addr))
                                else:
                                    skipped += es.st_size
                            else:
                                if entry.name in ignored:
                                    continue
                                if only_dirs is not None and os.path.abspath(os.path.join(lpath, entry.name)) not in only_dirs:
                                    continue
                                if entry.name not in rlist:
                                    sftp.mkdir(self.path + path + '/' + entry.name, mode=0o777 )
                                t, s = _send(path +'/'+entry.name + '/')
                                total += t
                                skipped += s
                        return total, skipped
                    except FileNotFoundError:
                        sftp.close()
                        raise FileNotFoundError("No such file : %s" % (self.path + os.sep + path))
                curpath = ''
                total = 0
                skipped = 0
                for d in path.split('/'):
                    curpath = curpath + d + '/'
                    lcurpath = curpath if not local else local + os.sep + curpath
                    if not os.path.isdir(lcurpath):
                        remote = self.path + path
                        try:
                            lpath = path if not local else local + os.sep + path
                            try:
                                rs = sftp.stat(remote)
                            except FileNotFoundError:
                                rs = None
                            # What is only on the node stays as it is
                            if rs and (not os.path.exists(lpath) or self._up_to_date(os.stat(lpath), rs, remote_build)):
                                skipped += rs.st_size
                            else:
                                es = os.stat(lpath)
                                try:
                                    self._put(sftp, lpath, remote, es, remote_build)
                                except PermissionError as e:
                                    raise PermissionError("[Errno 13] Permission denied when trying to send .access_test to the remote folder '%s' on %s. Do you have the rights?" % (os.path.dirname(remote), self.addr)) from None
                                except FileNotFoundError as e:
                                    raise FileNotFoundError("[Errno 2] No such remote folder on %s: %s, please create it" % (self.addr,os.path.dirname(remote))) from None
                                total += es.st_size
                        finally:
                            sftp.close()
                        return total, skipped
                    try:
                        f = self.path + '/' + curpath
                        sftp.stat(f)
                    except FileNotFoundError:
                        try:
                            sftp.mkdir(f,mode=0o777)
                        except IOError as e:
                            sftp.close()
                            print("Could not make remote folder %s" % f)
                            raise e
                    except PermissionError as e:
                        sftp.close()
                        print("Could not make folder %s" % f)
                        raise e

                t, s = _send(path)
                total += t
                skipped += s

                sftp.close()
                return total, skipped

        except paramiko.ssh_exception.SSHException as e:
            print("Error while connecting to %s" % self.addr)
            if sftp:
                sftp.close()
            raise e


    def deleteFolder(self, path):
        try:
            with paramiko.SSHClient() as ssh:
                ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                ssh.load_system_host_keys()
                try:
                    ssh = self.get_connection()
                except Exception as e:
                    print("Cannot connect to %s with username %s" % (self.addr,self.user))
                    raise e

                transport = ssh.get_transport()

                sftp = paramiko.SFTPClient.from_transport(transport)

                fileattr = sftp.lstat(self.path + path)
                try:
                    if stat.S_ISDIR(fileattr.st_mode):
                        sftp.rmdir(self.path + path)
                    else:
                        sftp.remove(self.path + path)
                except FileNotFoundError:
                    raise FileNotFoundError("Could not find %s, unable to delete it..." % (self.path + path))
                sftp.close()

        except paramiko.ssh_exception.SSHException as e:
            print("Error while connecting to %s" % self.addr)
            raise e
