import os
import random
import sys
import re
import shlex
import socket
import time

import npf
from npf import osutils
from npf.cluster.nic import NIC
from npf.executor.localexecutor import LocalExecutor
from npf.executor.dockerexecutor import DockerExecutor
from npf.executor.sshexecutor import SSHExecutor
from npf.executor.executor import Executor
from npf.models.variables.variable import Variable
from npf.models.units import get_bool

class Node:
    """
    Class representing a node (a host that will run experiments)
    """
    _nodes = {}

    def __init__(self, name, executor : Executor, tags):
        self.executor = executor
        self.name = name
        self._nics = []
        self.tags = []
        self.nfs = True
        self.addr = 'localhost'
        self.ip = None
        self.ip6 = None
        self.port = 22
        self.arch = ''
        self.active_nics = range(32)
        self.multi = None
        self.mode = "bash"

        # Always fill 32 random nics address that will be overwriten by config eventually
        self._gen_random_nics()

        clusterFileName = f'cluster/{name}' + (
            '.node' if not name.endswith(".node") else ""
        )
        try:
            clusterFilePath = osutils.find_local(clusterFileName, critical=False)
            self.path = clusterFilePath
            f = open(clusterFilePath, 'r')
            for i, line in enumerate(f):
                line = line.strip()
                if not line or re.match("^\\s*(#|//)", line):
                    continue
                match = re.match(r'((?P<tag>[a-zA-Z]+[a-zA-Z0-9]*):)?(?P<nic_idx>[0-9]+):(?P<type>' + NIC.TYPES + ')=(?P<val>[a-z0-9:_.-]*)', line,
                                 re.IGNORECASE)
                if match:
                    if match.group('tag') and not match.group('tag') in tags:
                        continue
                    self._nics[int(match.group('nic_idx'))][match.group('type')] = match.group('val')
                    continue
                if re.match(r'env\s*=', line, re.IGNORECASE):
                    match = re.match(r'env\s*=\s*(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)\s*=(?P<val>.*)', line, re.IGNORECASE)
                    if not match:
                        raise Exception("%s:%d : env node config expects env=KEY=VALUE, got %s" % (clusterFilePath, i + 1, line))
                    # $KEY and ${KEY} of the env lines above are replaced, others are left to the shell
                    val = re.sub(r'\$\{([a-zA-Z_][a-zA-Z0-9_]*)\}|\$([a-zA-Z_][a-zA-Z0-9_]*)',
                                 lambda m: executor.env.get(m.group(1) or m.group(2), m.group(0)), match.group('val').strip())
                    executor.env[match.group('key')] = val
                    continue
                match = re.match(r'(?P<var>' + Variable.ALLOWED_NODE_VARS + ')=(?P<val>.*)', line,
                                 re.IGNORECASE)
                if match:
                    val = match.group('val')
                    if match.group('var') == 'nfs':
                        self.nfs = get_bool(val)
                    elif match.group('var') == 'path' and val and not val.endswith('/'):
                        # As the executors' constructors do: the SSH executor appends file names to its path
                        # (sendFolder, the access test), so path=/root/npf-run would look for /root/npf-run.access_test
                        val += '/'
                    setattr(executor, match.group('var'), val)
                    continue
                raise Exception("%s:%d : Unknown node config line %s" % (clusterFilePath, i, line))
            self.parsed = True
        except FileNotFoundError as e:
            print(
                f"{clusterFilePath} could not be found, we will connect to {name} using default parameters"
            )
            self.parsed = False


    def get_nic(self, nic_idx):
        if nic_idx >= len(self.active_nics):
            raise Exception("ERROR: node %s has no nic number %d. Description file %s was used." % (self.name, nic_idx, self.path))

        return self._nics[self.active_nics[nic_idx]]

    def get_name(self):
        return self.name

    def experiment_path(self):
        return (self.executor.path) if self.executor.path else npf.globals.experiment_path()

    @staticmethod
    def _addr_gen():
        mac = [0xAE, 0xAA, 0xAA,
               random.randint(0x01, 0x7f),
               random.randint(0x01, 0xff),
               random.randint(0x01, 0xfe)]
        macaddr = ':'.join(map(lambda x: "%02x" % x, mac))
        ip = [10, mac[3], mac[4], mac[5]]
        mac6 = mac[0:3] + [0xff] + [0xfe] + mac[3:6]
        ip6 = [0x2001] + [0x0db8] + [0x0000]* 2 + [i * 0x100 + j for i,j in zip(mac6[::2], mac6[1::2])]
        ipaddr = '.'.join(map(lambda x: "%d" % x, ip))
        ip6addr = ':'.join((map(lambda x: "%x" % x, ip6)))
        return macaddr, ipaddr, ip6addr

    def _gen_random_nics(self):
        for i in range(32):
            mac, ip, ip6 = self._addr_gen()
            nic = NIC(i, mac, ip, ip6, "eth%d" % i)
            self._nics.append(nic)

    def _find_nics(self):
        if self.parsed:
            return
        print("Looking for NICs on %s..." % self.name)
        if not npf.globals.options.cluster_autosave:
            print(
                f"To avoid this message write down the configuration in cluster/{self.name}.node or run again NPF with --cluster-autosave to create the file automatically."
            )
        pid, out, err, ret = self.executor.exec(cmd="sudo -n lshw -class network -businfo -quiet", title="Listing network devices")
        if ret != 0 or out == "" or out.isspace():
            print(
                f"WARNING: {self.name} has no configuration file and the NICs could not be found automatically. Please refer to the cluster documentation in NPF to define NIC order and addresses."
            )
            print(out)
            return
        eqpos = out.find('====')
        header=out[:eqpos].splitlines()[-1]
        descpos = header.find('Description') - 1
        lines=out[out.find('===='):].splitlines()[1:]
        speeds = {}
        for line in lines:
            line = line[:descpos].strip()
            if not line:
                continue
            words = re.findall(r'\S+', line)
            if len(words) < 3:
                continue

            ifname = words[1]
            cmd = f"echo \"SPEED=$( sudo -n ethtool {ifname} | grep Speed | grep -oE '[0-9]+' )\"\n"
            cmd+= f"echo \"MAC=$(cat /sys/class/net/{ifname}/address)\"\n"
            cmd+= f"echo \"IP=$( (ip -br -4 addr show dev {ifname} | awk '{{print $3}}' | cut -d/ -f1 ) || (sudo -n /sbin/ifconfig {ifname} | grep 'inet addr:' | cut -d: -f2| cut -d' ' -f1 ) )\""
            pid, out, err, ret = self.executor.exec(cmd=cmd, title=f"Getting device {ifname} info")

            res = re.findall("(SPEED|MAC|IP)=(.*)",out)
            vals={}
            for r in res:
                vals[r[0]] = r[1].strip()

            try:
                ip = vals['IP'] or  self._addr_gen()[1]
                mac = vals['MAC']
                speed = int(vals['SPEED'])
            except IndexError:
                print("Cannot find speed of %s" % words[1])
                print(out)
                speed=0
            except ValueError:
                print("Cannot parse speed of %s : %s" % (words[1], res[-3]))
                speed=0
            speeds.setdefault(speed, [])
            nic = NIC(pci=words[0][4:], mac=mac, ip=ip, ip6="", ifname=words[1])
            nic.speed = speed
            speeds[speed].append(nic)
        i = 0
        conf=""
        nl="\n"

        for speed in reversed(sorted(speeds.keys())):
            for n in speeds[speed]:
                self._nics[i] = n
                conf += "%d:pci=%s" % (i, n.pci) + nl
                conf += "%d:ifname=%s" % (i, n.ifname)  + nl
                #print("%d:speed=%s" % (i, n.speed))
                conf += "%d:mac=%s" % (i, n.mac) + nl
                if n.ip:
                    conf += "%d:ip=%s" % (i, n.ip) + nl
                i = i + 1
        print(conf)
        if npf.globals.options.cluster_autosave and len(conf) > 0:
            os.makedirs("cluster", exist_ok=True)
            open("cluster/%s.node" % self.name, 'w').write(conf)


    @classmethod
    def makeLocal(cls, test_access = True):
        options = npf.globals.options
        node = cls._nodes.get('localhost', None)
        if node is None:
            node = Node('localhost', LocalExecutor(), options.tags)
            cls._nodes['localhost'] = node
        node.ip = '127.0.0.1'
        if test_access:
            pid, out, err, ret = node.executor.exec(cmd="pwd && test -e "+node.experiment_path() + ".access_test")
            if ret != 0:
                raise Exception("The local executor could not find the file created at %s. Check your --experiment-path argument! Current folder : %s" % ( node.experiment_path() + ".access_test", out+err) )
        return node

    @classmethod
    def makeDocker(cls, container, host=None, path=None, nfs=None):
        """A node running its scripts with `docker exec` in an existing container, on the local docker daemon or on
        the one at `host` (eg ssh://user@server).

        If the container sees the experiment folder at the same path (bind mount), it is used as a shared (nfs) node.
        Otherwise (nfs=0, or not found while auto-detecting with nfs unset) files are copied in the container, in
        `path` (default: same as the experiment folder), as for an SSH node without nfs."""
        options = npf.globals.options
        exp_path = os.path.abspath(npf.globals.experiment_path())
        dex = DockerExecutor(container, host=host)
        node = Node(container, dex, options.tags)
        node.nfs = nfs != 0
        cls._nodes[container] = node

        if options.do_test and options.do_conntest:
            ret, out = dex.run_raw("echo docker_ok; test -e '%s' && echo access_ok" % os.path.join(exp_path, ".access_test"))
            if "docker_ok" not in out:
                raise Exception(f"Could not run commands in container {container}{' on ' + host if host else ''} "
                                f"(is it running? `docker ps`). It needs a shell and bash.")
            if "access_ok" not in out:
                if nfs == 1:
                    raise Exception(
                        f"Container {container} does not see the experiment folder at {exp_path}. Start it with "
                        f"-v {exp_path}:{exp_path} (same path on both sides) or use nfs=0.")
                node.nfs = False
        if not node.nfs:
            dex.path = os.path.abspath(path) if path else exp_path
            if options.do_test and options.do_conntest:
                ret, out = dex.run_raw("mkdir -p '%s' && echo ok" % dex.path)
                if "ok" not in out:
                    raise Exception(f"Could not create {dex.path} in container {container}")
            print(f"Container {container} does not share the experiment folder, files will be copied to {dex.path}.")
        if options.do_test and options.do_conntest and not node.parsed:
            node._find_docker_nics()
        node.ip = node.ip or node._nics[0].ip
        return node

    def _find_docker_nics(self):
        """Fills the NIC table from the interfaces of the container, eth0 first."""
        ret, out = self.executor.run_raw(
            'for d in /sys/class/net/*; do n=${d##*/}; [ "$n" = lo ] && continue; '
            '[ "$(cat $d/type 2>/dev/null)" = 1 ] || continue; '
            # veth pairs, as made by GNS3, report "unknown"
            'case "$(cat $d/operstate 2>/dev/null)" in up|unknown) ;; *) continue ;; esac; '
            'echo "$n $(cat $d/address) $(ip -4 -o addr show dev $n 2>/dev/null | awk \'{print $4}\' | cut -d/ -f1 | head -n1)"; done')
        nics = [l.split() for l in out.splitlines() if len(l.split()) >= 2]
        for i, f in enumerate(sorted(nics)):
            nic = self._nics[i]
            nic.ifname, nic.mac = f[0], f[1]
            if len(f) > 2:
                nic.ip = f[2]
        if nics:
            if len(nics[0]) < 3:
                # No iproute2 in the container, use what docker knows
                for nic, ip in zip(self._nics, self.executor.inspect_ips()):
                    nic.ip = ip
            self.ip = self._nics[0].ip
            self.parsed = True
        else:
            print(f"WARNING: could not list the interfaces of container {self.name}")
            ips = self.executor.inspect_ips()
            if ips:
                self.ip = ips[0]

    @classmethod
    def makeSSH(cls, user, addr, path, port=22, nfs=None, overrides=None, mkdir=False):
        """overrides: connection parameters that win over ~/.ssh/config, see SSHExecutor.overrides
        mkdir: create path on the node, as ansible does for enoslib hosts, instead of asking for it"""
        options = npf.globals.options
        if path is None:
            path = os.path.abspath(npf.globals.experiment_path())
        node = cls._nodes.get(addr, None)
        sshex = SSHExecutor(user, addr, path, port)
        if overrides:
            sshex.overrides = dict(overrides)

        node = Node(addr, sshex, options.tags)
        if nfs is not None:
            node.nfs = nfs
        cls._nodes[addr] = node

        if options.do_test and options.do_conntest:
            try:
                node.ip = socket.gethostbyname(sshex.addr)
            except Exception as e:
                print(f"Could not resolve hostname '{node.executor.addr}'")
                node.ip = sshex.addr
                #raise(e)
            print(f"Testing connection to {node.executor.addr}...")
            time.sleep(0.01)
            if not node.nfs:
                print("Remote is not shared through nfs... Sending .access_test")
                assert(isinstance(node.executor, SSHExecutor))
                if mkdir:
                    sshex.exec(cmd="mkdir -p " + shlex.quote(sshex.path), raw=True, title="Creating " + sshex.path)
                try:

                    node.executor.sendFolder(".access_test", local=npf.globals.experiment_path())
                except FileNotFoundError as e:
                    print(
                        f"While checking if file .access_test can be sent from local path {npf.globals.experiment_path()} to remote {node.executor.addr}"
                    )
                    raise e

            pid, out, err, ret = sshex.exec(cmd="pwd;test -e " + ".access_test" + " && echo 'access_ok' &&  if sudo -n whoami ; then echo 'sudo_ok' ; else echo 'sudo_fail' ; fi ; echo 'test'", raw=True, title="SSH connection test")
            out = out.strip()
            if not node.nfs:
                node.executor.deleteFolder(".access_test")
            if ret != 0 or "access_ok" not in out:
                #Something was wrong, try first with a more basic test to help the user pinpoint the problem
                pidT, outT, errT, retT = sshex.exec(cmd="echo -n 'test'", raw=True, title="SSH echo test")
                if retT != 0 or outT.strip().split("\n")[-1] != "test":
                    note = ""
                    if npf.globals.options.sshconfig:
                        note += "\n\nNote that you are using an ssh config file, make sure it is correct and that the configuration (%s) is correct or use --no-ssh-config." % str(sshex.ssh_config)
                        if "sock" in sshex.ssh_config:
                            note += "\nParticularly, it seems a jump socket is used. Make sure it is correct."

                    raise Exception(
                        "Could not communicate with%s node %s, got return code %d : %s"
                        % (
                            f" user {sshex.user}" if sshex.user else "",
                            sshex.addr,
                            retT,
                            outT + errT,
                        ) + note
                    )
            if "access_ok" not in out:
                raise Exception(("Could not find the access test file at %s on %s. Verify the path= paramater in the cluster file and that this directory already exists. It must match --experiment-folder on the remote equivalent when nfs is active. If the path is not shared accross clusters, ensure you set nfs=0 in the cluster file.\n\nIf you think the above is not correct, please paste the output of the test script below to the github issues:\n" % (sshex.path, sshex.addr)) + "\n---" + out + err + "\n---")
            if not "sudo_ok" in out:
                print("WARNING : node %s does not seem tu support passwordless sudo." % sshex.addr)
                sshex.sudo = False
            if out.split("\n")[-1] != "test":
                raise Exception("Could not communicate with user %s on node %s, got return code %d : %s" %  (sshex.user, sshex.addr, ret, out + err))

        if options.do_test:
            try:
                node._find_nics()
            except Exception as e:
                print(f"Error while trying to look for NICs on {node.name} : ", e)
        return node


