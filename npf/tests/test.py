import multiprocessing
import os
import sys
import threading
import time
import random
import shutil
import datetime
import itertools
import string
import difflib
from pathlib import Path
from queue import Empty
from typing import List, Set, Tuple, Dict
import numpy as np
from npf import osutils
from npf.cluster.factory import executor, nodes_for_role
from npf.globals import cwd_path, get_build_path

from npf.models.variables.VariableFactory import VariableFactory
from npf.tests.build import Build
from npf.cluster.nic import NIC
from npf.tests.eventbus import EventBus
from npf.tests.remote_params import RemoteParameters
from npf.repo.repository import Repository
from npf.tests.section import *
from npf.osutils import get_valid_filename
from npf.models.dataset import Run, Dataset
from npf.version import __version__


def _get_nodes(role):
    """Return the list of nodes for a given role. Intended for use in Jinja templates as get_nodes("role")."""
    import npf.globals
    return npf.globals.roles[role]


def _jinja_render(template_str: str, variables: dict, tags, role=None) -> str:
    """Render a Jinja2 template string with the given variables and tags."""
    from jinja2 import Environment, BaseLoader
    env = Environment(loader=BaseLoader)
    template = env.from_string(template_str)
    clean_vars = {k: (v[0] if type(v) is tuple else v) for k, v in variables.items()}
    ctx = dict([(t, True) for t in tags]) | clean_vars
    ctx["get_nodes"] = _get_nodes
    return template.render(**ctx)


from npf.models.units import parseBool
from decimal import *
from functools import reduce

def _parallel_exec(param: RemoteParameters):
    npf.options = param.options
    nodes = param.nodes
    executor = nodes[param.role_id].executor
    for wf in param.waitfor if type(param.waitfor) is list else [param.waitfor]:
        if wf is None:
            continue
        n=1
        #print("Waiting for %s" % wf)
        if wf[0].isdigit():
            n=int(wf[0])
            wf=wf[1:]
        for _ in range(n):
            param.event.listen(wf)

    param.event.wait_for_termination(param.delay)
    if param.event.is_terminated():
        if param.options.debug:
                print("[DEBUG] Script %s killed before its execution" % param.name)
        _keep_output(param, "not started, the run ended before", "", "", time.time())
        return 1, 'Killed before execution', 'Killed before execution', 0, param.script
    start = time.time()
    pid, o, e, c = executor.exec(cmd=param.commands,
                                 stdin=param.stdin,
                                 timeout=param.timeout,
                                 bin_paths=param.bin_paths,
                                 queue=param.queue,
                                 options=param.options,
                                 sudo=param.sudo,
                                 testdir=param.testdir,
                                 event=param.event,
                                 title=param.name,
                                 env=param.env,
                                 virt=param.virt,
                                 nokill=param.nokill,
                                 hardkill=param.hardkill)

    sys.stdout.flush()
    sys.stderr.flush()
    if pid == 0:
        how = "stopped at its timeout"
    elif pid == -1:
        how = "interrupted (Ctrl-C)"
    elif param.event.is_terminated():
        how = "stopped by NPF at the end of the run"
    else:
        how = "exited with code %d" % c
    _keep_output(param, how, o, e, start)

    if pid == 0:
        return False, o, e, c, param.script
    else:
        if param.autokill is not None:
            if param.options.debug:
                print(f"[DEBUG] Script {param.name} finished with exit code {c}, killing all other scripts")
            param.event.c.acquire()
            param.autokill.value = param.autokill.value - 1
            v = param.autokill.value
            param.event.c.release()
            if v == 0:
                Test.killall(param.queue, param.event, param.options.debug)
        elif pid == -1:
            #Keyboard interrupt
            if param.options.debug:
                print(f"[DEBUG] Script {param.name} stopped through keyboard interrupt.")
            Test.killall(param.queue, param.event, param.options.debug)
        else:
            if param.options.debug:
                print(f"[DEBUG] Script {param.name} finished with exit code {c}, autokill=false so it will not terminate the other scripts.")
        if pid == -1:
            return -1, o, e, c, param.script
        return True, o, e, c, param.script


def _keep_output(param, how, o, e, start):
    """With --preserve-temporaries, appends the output of a script to <name>.stdout and <name>.stderr in the test
    folder, after a line telling the run, the node, and how the script ended. --debug prints the same events live."""
    if not param.options or not param.options.preserve_temp or not param.output_name:
        return
    line = "===== %s on %s: %s after %.1f s =====\n" % (param.run_title, param.node_title, how, time.time() - start)
    try:
        for ext, text in (("stdout", o), ("stderr", e)):
            with open("%s.%s" % (param.output_name, ext), "a") as f:
                f.write(line)
                if text:
                    f.write(text if text.endswith("\n") else text + "\n")
    except OSError as err:
        print("Could not keep the output of %s: %s" % (param.name, err))
        return
    if param.options.debug:
        print("[DEBUG] Output of %s appended to %s.stdout and %s.stderr" % (param.name, param.output_name,
                                                                          param.output_name))


class ScriptInitException(Exception):
    pass


class Test:
    __test__ = False

    def get_name(self):
        return self.filename

    def get_scripts(self) -> List[SectionScript]:
        return self.scripts

    def get_pyexits(self) -> List[SectionPyExit]:
        self.pyexits.sort(key=lambda p: f"{p.name}_{p.index}")
        return self.pyexits

    def __init__(self, test_path, options, tags=None, role=None, inline=None):
        loc_path = osutils.find_local(test_path)
        if os.path.exists(loc_path):
            test_path = loc_path
        else:
            loc_path = osutils.find_local(test_path + '.npf')
            if not os.path.exists(loc_path):
                if os.path.exists(osutils.find_local(test_path + '.test')):
                    print("WARNING: .test extension is deprecated, use .npf")
                    test_path = osutils.find_local(test_path + '.test')
                else:
                    raise FileNotFoundError("Could not find test script %s (tried also with .npf and .test extensions, without success)" % test_path)
            else:
                test_path = loc_path

        self.sections = []
        self.files = []
        self.init_files = []
        self.late_variables = []
        self.scripts = []
        self.imports = []
        self.requirements = []
        self.sendfile = {}
        self.filename = os.path.basename(test_path)
        self.path = os.path.dirname(os.path.abspath(test_path))
        self.options = options
        self.tags = tags or []
        self.role = role
        self.pyexits = []

        i = -1
        try:
            section = None
            f = open(test_path, 'r')
            for i, line in enumerate(f):
                if section is None or section.noparse is False:
                    line = re.sub(r'(^|[ ])//.*$', '', line)
                if line.startswith('#') and section is None:
                    print("Warning : comments now use // instead of #. This will be soon deprecated")
                    continue
                if line.strip() == '' and not section:
                    continue

                if line.startswith("%"):
                    #Allow to start a line with a % using %% to indicate it's not a section
                    if line[1] == '%':
                        section.content += line[1:]
                        continue
                    result = line[1:]
                    section = SectionFactory.build(self, result.strip())
                    section.header = result.strip()
                    section.line = i + 1
                    section.source = os.path.relpath(test_path)

                    if not section is SectionNull:
                        self.sections.append(section)
                elif section is None:
                    raise Exception("Bad syntax, file must start by a section. Line %d :\n%s" % (i, line))
                else:
                    if section.name == "variables":  # if the current section is "variables"
                        # then the variable assigned to a value may not contain any '='
                        assert '=' not in line[line.find('=') + 1:], (f"Variables values cannot include a '=' character"
                                                                      f". Please correct this line: {line[:-1]}.")
                    section.content += line
            f.close()

            if not hasattr(self, "info"):
                self.info = Section("info")
                self.info.content = self.filename
                self.sections.append(self.info)

            if not hasattr(self, "stdin"):
                self.stdin = Section("stdin")
                self.sections.append(self.stdin)

            if not hasattr(self, "variables"):
                self.variables = SectionVariable()
                self.sections.append(self.variables)

            if not hasattr(self, "config"):
                self.config = SectionConfig()
                self.sections.append(self.config)

            for section in self.sections:
                section.finish(self)
        except Exception as e:
            if i == -1:
                raise Exception("An exception occured while accessing the file %s" % (test_path)) from e
            else:
                raise Exception("An exception occured while parsing %s at line %d:\n%s" % (test_path, i, e.__str__())) from e

        self.check_python_inline()

        # Create imports tests
        for imp in self.imports:
            from npf.tests.module import Module
            imp.test = Module(imp.module, options, self, imp, self.tags, imp.get_role())
            if len(imp.test.variables.dynamics()) > 0:
                raise Exception("Imports cannot have dynamic variables. Their parents decides what's dynamic.")
            if 'as_init' in imp.params:
                for script in imp.test.scripts:
                    script.init = True
            if 'delay' in imp.params:
                delay = imp.params.setdefault('delay', 0)
                for script in imp.test.scripts:
                    if 'delay' in script.params:
                        script.params['delay'] = float(delay) + float(script.params['delay'])
                    else:
                        script.params['delay'] = float(delay)
                del imp.params['delay']
            if 'waitfor' in imp.params:
                for script in imp.test.scripts:
                    wf = imp.params['waitfor']
                    if type(wf) is not list:
                        wf=[wf]
                    if script.type == SectionScript.TYPE_SCRIPT:
                        if not 'waitfor' in script.params:
                            script.params['waitfor'] = wf
                        else:
                            if type(script.params['waitfor']) is not list:
                                script.params['waitfor'] = [script.params['waitfor']]
                            script.params['waitfor'].extend(wf)
                del imp.params['waitfor']
            if 'autokill' in imp.params:
                for script in imp.test.scripts:
                    if script.type == SectionScript.TYPE_SCRIPT:
                        script.params['autokill'] = imp.params['autokill']
                del imp.params['autokill']
            if 'nokill' in imp.params:
                for script in imp.test.scripts:
                    if script.type == SectionScript.TYPE_SCRIPT:
                        script.params['nokill'] = imp.params['nokill']
                del imp.params['nokill']
            if imp.multi is not None:
                for script in imp.test.scripts:
                    if script.type == SectionScript.TYPE_SCRIPT or script.type == SectionScript.TYPE_INIT:
                        script.multi = imp.multi
            overriden_variables = {}
            for k, v in imp.params.items():
                overriden_variables[k] = VariableFactory.build(k, v, base_path=self.path)
            imp.test.variables.override_all(overriden_variables)
            if "require_tags" in imp.test.config.vlist:
                tags = imp.test.config.vlist["require_tags"].makeValues()
                if tags:
                    tags = reduce(list.__add__,map(lambda x:x.split(','), tags))

                if "import" in tags:
                    tags.remove("import")

                imp.test.config.vlist["require_tags"] = ListVariable(imp.test.config.vlist["require_tags"].name, tags)

            imp.test.config.override_all(self.config.vlist)
            self.config = imp.test.config
            if not imp.is_include:
                for script in imp.test.scripts:
                    if script.get_role():
                        raise Exception('Modules cannot have roles, their importer defines it')
                    script._role = imp.get_role()
                nsendfile = {}
                for role,fpaths in imp.test.sendfile.items():
                    if role and role != 'default':
                        raise Exception('Modules cannot have roles (sendfile has role %s), their importer defines it' % role)
                    nsendfile[imp.get_role()] = fpaths
                imp.test.sendfile = nsendfile

                if hasattr(imp.test, 'exit'):
                    imp.test.exit._role = imp.get_role()
            else: #is include
                self.variables.merge_include(imp.test.variables)

    def python_inline(self, section) -> bool:
        """Whether the $(( )) of a section are Python expressions, evaluated by NPF"""
        return getattr(self.options, 'python_inline', False) or section.python_inline

    # Python that bash arithmetic does not have: strings, floats, lists, calls and keywords
    _PYTHON_ONLY = re.compile(r'''["'\[\].]|//|\b(?:if|else|and|or|not|for|in|is|None|True|False|lambda)\b|\b[a-zA-Z_]\w*\s*\(''')
    _warned_python_inline = set()

    def check_python_inline(self):
        """Warns, when the test is loaded, about the $(( )) that are not evaluated as Python by default anymore"""
        for s in self.sections:
            self.warn_python_inline(s, s.content)

    def warn_python_inline(self, s, content):
        """Warns about the $(( )) of content, the text of section s, that NPF does not evaluate while they need Python.
        In scripts and shell files, the shell evaluates those that are shell arithmetic: only those that look like
        Python (or hold a float once the variables are replaced) are reported. Once per section."""
        if not hasattr(s, 'line') or getattr(s, 'noparse', False) or (s.source, s.line) in Test._warned_python_inline:
            return
        if getattr(s, 'python_inline', True) or getattr(self.options, 'python_inline', False):
            return
        shell = not isinstance(s, SectionFile) or s.filename.endswith('.sh') or s.content.startswith('#!')
        found = [m for m in re.finditer(Variable.MATH_REGEX, content) if not m.group('prefix') and
                 (not shell or self._PYTHON_ONLY.search(re.sub(r'[$]\{[^}]*\}', 'x', m.group('expr'))))]
        if not found:
            return
        Test._warned_python_inline.add((s.source, s.line))
        m = found[0]
        line = s.line + content.count('\n', 0, m.start()) + 1
        what = "looks like Python, but is now left to the shell" if shell else "is not evaluated by NPF anymore"
        more = " (and %d more in this section)" % (len(found) - 1) if len(found) > 1 else ""
        print("WARNING: %s:%d: %s %s%s. Python inline expressions are deprecated in favor of Jinja templates, and are now disabled by default: add python-inline "
              "to the section header (%%%s python-inline), or run with --python-inline."
              % (s.source, line, m.group(0), what, more, s.header))

    def remote_build_skipped(self, repo_obj, repo_under_test):
        """Why repo_obj must not be built on the nodes with --remote-build, or None. As for a local build, the
        dependencies given to --no-build-deps, and the tested repositories with --no-build, are used as they are."""
        if repo_obj.reponame in (getattr(self.options, 'no_build_deps', None) or []):
            return "--no-build-deps names it"
        if getattr(self.options, 'no_build', False) and repo_obj.reponame in [r.reponame for r in repo_under_test]:
            return "--no-build was given"
        return None

    def build_deps(self, repo_under_test: List[Repository], v_internals={}, no_build=False, done=None):
        if done is None:
            done = set()
        # Check for dependencies
        deps = set()
        for script in self.get_scripts():
            deps = deps.union(script.get_deps())
        for dep in deps:
            if dep in [repo.reponame for repo in repo_under_test]:
                continue
            deprepo = Repository.get_instance(dep, self.options)
            if deprepo.url is None or deprepo.reponame in self.options.no_build_deps:
                continue
            if not deprepo.get_last_build().build(force_build=deprepo.reponame in self.options.force_build_deps,
                                                  never_build="--remote-build" if getattr(self.options, 'remote_build', False) else False):
                raise Exception("Could not build dependency %s" % dep)
        #Do the same for the imports
        for imp in self.imports:
            imp.test.build_deps(repo_under_test, v_internals, True, done=done)

        # Send dependencies for nfs=0 nodes
        toSend = set()
        toBuild = set()
        for script in self.get_scripts():
            role = script.get_role()
            nodes = nodes_for_role(role)
            for node in nodes:
                for repo in repo_under_test:
                    if getattr(repo, 'build_role', None) and repo.build_role != role:
                        continue
                    if getattr(self.options, 'remote_build', False):
                        toBuild.add((repo, node))
                    if not node.nfs:
                        if repo.get_build_path() and not no_build:
                            toSend.add((repo,role,node, repo.get_build_path(), repo.get_remote_build_path(node)))
                for dep in script.get_deps():
                    deprepo = Repository.get_instance(dep, self.options)
                    if getattr(self.options, 'remote_build', False):
                        toBuild.add((deprepo, node))
                    if not node.nfs:
                        toSend.add((deprepo,role,node,deprepo.get_build_path(), deprepo.get_remote_build_path(node)))

        sent = {}
        for repo_obj,role,node,bp,rbp in toSend.difference(done):
            repo = repo_obj.reponame
            # A node that builds the software itself only needs its sources, not the local build: it would be sent at
            # each run, as the build of the node differs, and with another architecture, it would break that build
            only = osutils.git_sources(bp) if getattr(self.options, 'remote_build', False) else None
            print("Sending %s %s to %s... " % ("the sources of" if only is not None else "software", repo, role), end ='')
            try:

                #We have to find the local path from which the remote start, so we can advance in the folder at the same point
                local = os.path.normpath(bp)
                r = os.path.normpath(rbp)
                while os.path.basename(local) == os.path.basename(r):
                    local = os.path.dirname(os.path.normpath(local))
                    r = os.path.dirname(os.path.normpath(r))
                t,s = node.executor.sendFolder(rbp,local,only=only)
                sent[(repo, node)] = sent.get((repo, node), 0) + t
            except Exception as e:
                print ("While sending %s (to folder %s) on node %s= " %  (bp, rbp, node.get_name()))
                raise e
            if t > 0 and s > 0:
                print("%d bytes sent / %d bytes already up to date." % (t,s))
            elif t > 0 and s == 0:
                print("%d bytes sent." % (t))
            else:
                print("Already up to date (%d bytes) !" % s)

        done.update(toSend)

        if getattr(self.options, 'remote_build', False):
            built_repos = set()
            for repo_obj, node in toBuild:
                # If NFS is shared, we only need to build once per repo!
                if node.nfs and repo_obj.reponame in built_repos:
                    continue
                if not repo_obj.url:
                    # Nothing to build, such as the local repository
                    continue
                skipped = self.remote_build_skipped(repo_obj, repo_under_test)
                if skipped:
                    if not self.options.quiet_build:
                        print("Not building %s on %s (%s): the test uses the build that is there" %
                              (repo_obj.reponame, node.get_name(), skipped))
                    built_repos.add(repo_obj.reponame)
                    continue
                build = repo_obj.get_last_build()
                # Like a local build, only when the binary is missing or of another version, or if sources changed
                if self.options.force_build or repo_obj.reponame in getattr(self.options, 'force_build_deps', []):
                    reason = "you force the build"
                elif sent.get((repo_obj.reponame, node), 0) > 0:
                    reason = "files were sent"
                else:
                    reason = build.is_remote_compile_needed(node)
                if reason is None:
                    if not self.options.quiet_build:
                        print("%s is up to date on %s" % (repo_obj.reponame, node.get_name()))
                    built_repos.add(repo_obj.reponame)
                    continue
                if not self.options.quiet_build:
                    print("Building %s on %s (because %s)" % (repo_obj.reponame, node.get_name(), reason))
                if not build.compile(quiet=self.options.quiet_build, show_cmd=self.options.show_build_cmd, node=node):
                    raise Exception("Could not compile %s remotely on %s" % (repo_obj.reponame, node.get_name()))
                built_repos.add(repo_obj.reponame)

        st = dict([(f, v.makeValues()[0]) for f, v in self.variables.statics().items()])
        st.update(v_internals)

        for late_variables in self.get_late_variables():
            st.update(late_variables.execute(st, self, fail=False))

        L = [imp.test.sendfile for imp in self.imports]
        for role, fpaths in itertools.chain(self.sendfile.items(), {k: v for d in L for k, v in d.items()}.items()):
            nodes = npf.cluster.factory.nodes_for_role(role)
            for node in nodes:
              if not node.nfs:
                for fpath in fpaths:
                    fpath = replace_variables(st, fpath, role, self_node=node,
                                                              default_role_map=self.config.get_dict("default_role_map"))
#                    if not os.path.isabs(fpath):
#                        fpath = './npf/' + fpath
                    fpath = os.path.relpath(fpath)
                    print("Sending files %s to %s (current %s)... " % (fpath, role, os.getcwd()), end = '')
                    t = node.executor.sendFolder(fpath)
                    if (t[0] > 0):
                        print("{{t}} bytes sent.")
                    else:
                        print("Already up to date !")


        return True

    def test_tags(self):
        missings = []
        for tag in self.config.get_list("require_tags"):
            if not tag in self.tags:
                missings.append(tag)
        return missings

    def build_file_list(self, v, self_role=None, files=None) -> List[Tuple[str, str, str]]:
        """
        Builds a list of files based on the provided variables and role.

        :param v: A dictionary of variables to be used for file creation
        :param self_role: The role associated with the current instance
        :param files: A list of files to process
        :returns: A list of tuples containing the filename, content, and role for each file
        """
        create_list = []
        if files is None:
            files = self.files

        for s in files:
            role = s.get_role() or self_role
            v["NPF_NODE_MAX"] = len(npf.cluster.factory.nodes_for_role(role))
            if not s.noparse:
                filename = replace_variables(v, s.filename, role, default_role_map = self.config.get_dict("default_role_map"))
                p = replace_variables(v, s.content, role,default_role_map = self.config.get_dict("default_role_map"),python_inline=self.python_inline(s))
            else:
                filename, p = s.filename, s.content
            if s.jinja:
                    try:
                        p = _jinja_render(p, v, self.tags, role=role)
                    except Exception as e:
                        print(f"In {s.filename}")
                        if hasattr(e, "lineno"):
                            print(p.splitlines()[e.lineno])
                        raise e
            self.warn_python_inline(s, p)

            create_list.append((filename, p, role))
        return create_list

    def create_files(self, file_list, path_to_root):
        unique_list = {}
        for filename, p, role in file_list:
            if filename in unique_list:
                if unique_list[filename + (role or '')][1] != p:
                    raise Exception(
                        "File name conflict ! Some of your scripts try to create some file with the same name but "
                        "different content (%s) !" % filename)
            else:
                unique_list[filename + (role or '')] = (filename, p, role)

        for _, (filename, p, role) in unique_list.items():
            if self.options.show_files:
                print("File %s:" % filename)
                print(p.strip())
            for node in npf.cluster.factory.nodes_for_role(role):
                if not node.executor.writeFile(filename, path_to_root, p):
                    print(f"Re-trying to write file {filename} with sudo...")
                    if not node.executor.writeFile(filename, path_to_root, p, sudo=True):
                        raise Exception("Could not create file %s on %s" % (filename, node.name))

    def test_require(self, v, build):
        for require in self.requirements + list(itertools.chain.from_iterable([imp.test.requirements for imp in self.imports])):
            p = replace_variables(v, require.content, require.role(),
                                  default_role_map=self.config.get_dict("default_role_map"),
                                  python_inline=self.python_inline(require))
            if require.jinja:
                    p = _jinja_render(p, v, self.tags, role=require.role())
            self.warn_python_inline(require, p)
            pid, output, err, returncode = executor(require.role(), self.config.get_dict("default_role_map")).exec(
                cmd=p, bin_paths=[build.get_local_bin_folder()], options=self.options, event=None, testdir=None)
            if returncode != 0:
                return False, output, err
            continue
        return True, '', ''

    def cleanup(self):
        for s in self.files:
          try:
            path = Path(s.filename)
            if path.is_file():
                path.unlink()
          except:
            print("Could not cleanup file %s" % s.filename)

    @staticmethod
    def killall(queue, event, debug=False):
        event.terminate()
        while not queue.empty():
            try:
                killer = queue.get(block=False)
            except Empty:
                continue
            try:
                killer.kill()
            except OSError:
                pass

            i = 0
            while killer.is_alive() and i < 2000:
                time.sleep(0.010)
                i += 1
            try:
                if debug:
                    print("[DEBUG] It's been long enough... Force killing!")
                killer.force_kill()
            except OSError:
                pass
            if debug:
                print("[DEBUG] Waiting for a script to die...")

    def update_constants(self, v_internals : dict, build : Build, full_test_folder : str, out_path : str = None, node = None):

        bp = ('../' + get_build_path()) if not os.path.isabs(get_build_path()) else get_build_path()
        rp = ('../' + build.build_path()) if not os.path.isabs(build.build_path()) else build.build_path()
        abs_test_folder = full_test_folder if os.path.isabs(full_test_folder) else cwd_path() + os.sep + full_test_folder

        tp = os.path.relpath(self.path, abs_test_folder)

        if node and node.executor.path:
            bp = os.path.relpath(bp, f'{npf.experiment_path()}/testfolder/')
            rp = os.path.relpath(rp, f'{npf.experiment_path()}/testfolder/')
        v_internals.update({
                        'NPF_REPO':get_valid_filename(build.repo.name),
                        'NPF_REPO_PATH': rp,
                        'NPF_VERSION': __version__,
                        'NPF_ROOT': '../', #Deprecated
                        'NPF_ROOT_PATH': os.path.relpath(npf.npf_root_path(), abs_test_folder),
                        'NPF_BUILD_PATH': bp,
                        'NPF_BUILD_ROOT': bp, #Deprecated
                        'NPF_SCRIPT_PATH': tp,
                        'NPF_TEST_PATH': tp, #Deprecated
                        'NPF_TESTIE_PATH': tp, #Deprecated, kept for old test scripts
                        'NPF_RESULT_PATH': os.path.relpath(build.result_folder(), abs_test_folder)})
        if out_path:
            v_internals.update({'NPF_OUTPUT_PATH': os.path.relpath(out_path, abs_test_folder)})

    def parse_results(self, regex_list: str, output: str, new_time_results: dict, new_data_results: dict) -> Tuple[
        bool, bool]:
        has_err = False
        has_values = False
        try:
            for result_regex in regex_list:
                for nr in re.finditer(result_regex, output.strip(), re.IGNORECASE):
                    result_type = nr.group("type")

                    time_ns = nr.group("kind")
                    if time_ns is None:
                        time_ns = "time"
                    time_value = nr.group("time_value")
                    if result_type is None:
                        result_type = ''
                    try:
                        n = float(nr.group("value"))
                    except Exception as e:
                        print(f"ERROR while interpreting {nr.group('value')}", e)
                        continue
                    mult = nr.group("multiplier")
                    unit = ""
                    if nr.group("unit"):
                        unit = nr.group("unit")
                    if unit.lower() == "sec" or unit.lower() == "s":
                        unit = "s"

                    if unit == "s":
                        if mult == "m":
                            n = n / 1000  # Keep all results in seconds
                        elif mult == "u" or mult == "µ":
                            n = n / 1000000
                        elif mult == "n":
                            n = n / 1000000000
                    else:
                        mult = mult.upper()

                    if mult == "K":
                        n *= 1024
                    elif mult == "M":
                        n *= 1024 * 1024
                    elif mult == "G":
                        n *= 1024 * 1024 * 1024
                    if n != 0 or (self.config.match("accept_zero", result_type)) or time_value is not None:
                        result_add = self.config.get_bool_or_in("result_add", result_type)
                        result_append = self.config.get_bool_or_in("result_append", result_type)
                        result_overwrite = self.config.get_bool_or_in("result_overwrite", result_type)
                        if time_value:
                            t = float(time_value)
                            if result_type in new_time_results.setdefault(time_ns,{}).setdefault(t, {}):
                                #Result is already known
                                if result_add:
                                    new_time_results[time_ns][t][result_type] += n
                                elif result_overwrite:
                                    new_time_results[time_ns][t][result_type] = n
                                else:
                                    if not result_append:
                                        print(f"WARNING: There are multiple occurences of metric {result_type} for the same time {t}, please add the metric {result_type} in result_add, result_append or result_overwrite. result_appe d is selected by default, add `result_append={{{result_type}}}` to %config to silent this message.")

                                    if type(new_time_results[time_ns][t][result_type]) is not list:
                                        new_time_results[time_ns][t][result_type] = [new_time_results[time_ns][t][result_type]]

                                    new_time_results[time_ns][t][result_type].append(n)
                            else:
                                new_time_results[time_ns][t][result_type] = n
                        else:
                            if result_append:
                                new_data_results.setdefault(result_type,[]).append(n)
                            elif result_type in new_data_results:
                                if result_add:
                                    new_data_results[result_type] += n
                                else:
                                    if not result_overwrite:
                                        print(f"WARNING: There are multiple occurences of metric {result_type}, please add it in result_add, result_append or result_overwrite. result_overwrite is selected by default, add `result_overwrite={{{result_type}}}` to %config to silent this message.")
                                    new_data_results[result_type] = n
                            else:
                                new_data_results[result_type] = n
                        has_values = True
                    else:
                        print("Result for %s is 0 !" % result_type)
                        has_err = True

        except Exception as e:
            print("Exception while parsing results :")
            has_err = True
            raise e
        return has_err, has_values

    def _name_output(self, param, script, run, i, n_runs, node, i_node=None, i_multi=0):
        """Where _keep_output() keeps the output of a script with --preserve-temporaries, and the line before it"""
        # %init, %exit and %cleanup scripts can have the same name as a %script
        param.output_name = ("" if script.get_type() == SectionScript.TYPE_SCRIPT else script.get_type() + "-") + \
            get_valid_filename(param.name) + ("-%d" % i_node if i_node is not None else "") + \
            ("-%d" % i_multi if i_multi else "")
        title = "%%%s %s" % (script.get_type(), param.name)
        if script.get_type() in (SectionScript.TYPE_SCRIPT, SectionScript.TYPE_EXIT):
            variables = run.format_variables(self.config["var_hide"], maxlen=0) if run.variables else ""
            title += ", %s[run %d/%d]" % (variables + " " if variables else "", i + 1, n_runs)
        param.run_title = title
        param.node_title = getattr(node.executor, "addr", None) or "localhost"

    def execute(self, build, run, v, n_runs=1, n_retry=0, allowed_types=SectionScript.ALL_TYPES_SET, m:multiprocessing.Manager=None, do_imports=True,
                test_folder=None, event=None, v_internals={}, before_test = None) \
            -> Tuple[Dict, Dict, str, str, int]:
        """Executes all repetitions of an experiment for the given set of variables.
        """
        save_path = os.getcwd()
        try:
            return self._execute(build, run, v, n_runs, n_retry, allowed_types, m, do_imports, test_folder, event, v_internals, before_test)
        finally:
            os.chdir(save_path)

    def _warn_no_live_output(self, remote_params):
        """Warns once if scripts wait for events while some run where their output is only read at the end."""
        if getattr(self, "_warned_live_output", False) or not any(p.waitfor for p in remote_params):
            return
        roles = sorted({p.role for p in remote_params if not p.nodes[p.role_id].executor.live_output})
        if not roles:
            return
        self._warned_live_output = True
        print("WARNING: some scripts wait for events (waitfor=), but role(s) %s run through enoslib/ansible, which only "
              "returns the output of a script when it ends. Their EVENTs are only seen then: a script waiting for an "
              "EVENT of a script that runs until it is killed (e.g. a server) only starts when that script reaches "
              "its timeout. Use npf.run(..., enoslib_ssh=True) to run ssh hosts with NPF's SSH executor, or delay= "
              "instead of waitfor=." % ", ".join(roles))

    def _static_variables(self):
        vs = {}
        for k, v in self.variables.statics().items():
            vs[k] = v.makeValues()[0]
        for late_variables in self.get_late_variables():
            vs.update(late_variables.execute(vs, self, fail=False))
        return vs

    def _run_variables(self, root_variables, build, v_internals):
        variables = {}
        # Includes expose their variables to the parent. Modules keep them private.
        for imp in self.get_imports():
            if imp.is_include:
                for k, v in imp.test.variables.statics().items():
                    variables[k] = v.makeValues()[0]

        variables.update(root_variables)
        run = Run(variables)

        run.write_variables().update(build.repo.overriden_variables)
        variables = run.read_variables().copy()

        for late_variables in self.get_late_variables():
            variables.update(late_variables.execute({**variables, **v_internals}, test=self))

        for imp in self.get_imports():
            if imp.is_include:
                for late_variables in imp.test.get_late_variables():
                    variables.update(late_variables.execute({**variables, **v_internals}, imp.test))

        return run, variables

    def _prepare_variables(self, v, v_internals):
        # Get address definition for roles from scripts
        self.parse_script_roles()

        deps_repo = []
        depscripts = [imp.test.scripts for imp in self.imports]

        allscripts = [item for sublist in [self.scripts] + depscripts for item in sublist]
        for script in allscripts:
            deps_repo.extend(script.get_deps_repos(self.options))
        for repo in deps_repo:
            if repo.version is not None:
                v_internals[repo.reponame.upper() + '_VERSION'] = repo.version
        v.update(v_internals)

    def _prepare_files(self, v, allowed_types):
        # Build file list
        file_list = []
        init_or_cleanup = SectionScript.TYPE_INIT in allowed_types or SectionScript.TYPE_CLEANUP in allowed_types
        if init_or_cleanup:
            initv = {}
            for k, vinit in self.variables.statics().items():
                initv[k] = vinit.makeValues()[0]
            file_list.extend(self.build_file_list(initv, self.role, files=self.init_files))
        else:
            file_list.extend(self.build_file_list(v, self.role))

        for imp in self.get_imports():
            imp.test.parse_script_roles()
            imp.imp_v = {}
            for k, val in imp.test.variables.statics().items():
                imp.imp_v[k] = val.makeValues()[0]

            imp.imp_v.update(v)

            for late_variables in imp.test.get_late_variables():
                imp.imp_v.update(late_variables.execute(imp.imp_v, imp.test))

            if init_or_cleanup:
                file_list.extend(imp.test.build_file_list(imp.imp_v, imp.get_role(), files=imp.test.init_files))
            else:
                file_list.extend(imp.test.build_file_list(imp.imp_v, imp.get_role()))

        return file_list

    def _render_scripts(self, build, variables, allowed_types, test_folder, do_imports=True, m=None):
        """Expand each script once per target node and instance, before any executor is involved."""
        tests = [(imp.test, imp.imp_v, imp.get_role()) for imp in self.imports] if do_imports else []
        for t, v, role in tests + [(self, variables, None)]:
            v["NPF_ROLE"] = role
            for script in t.scripts:
                if script.get_type() not in allowed_types:
                    continue
                srole = role or script.get_role()
                nodes = nodes_for_role(srole)
                autokill = m.Value('i', 0) if m and parseBool(script.params.get("autokill", t.config["autokill"])) else None
                v["NPF_NODE_MAX"] = len(nodes)
                for i_node, node in enumerate(nodes):
                    v["NPF_NODE"] = node.get_name()
                    v["NPF_NODE_ID"] = i_node
                    multi = script.multi
                    if multi is None:
                        multi = [0]
                    elif multi == '*':
                        multi = range(1, (node.multi or 1) + 1)
                    elif type(multi) == str:
                        multi = [int(multi)]

                    for i_multi in multi:
                        if autokill is not None:
                            autokill.value += 1
                        param = RemoteParameters()
                        param.sudo = script.params.get("sudo", False)

                        if m is not None:
                            self.update_constants(v, build, os.path.join(node.experiment_path(), test_folder), node=node)
                        v["NPF_MULTI"] = i_multi
                        v["NPF_MULTI_ID"] = i_multi
                        v["NPF_MULTI_MAX"] = node.multi if node.multi is not None else 1
                        v["NPF_ARRAY_ID"] = (i_node * v["NPF_MULTI_MAX"]) + i_multi
                        v["NPF_ARRAY_MAX"] = len(nodes) * v["NPF_MULTI_MAX"]

                        # Only scripts whose ifeq- filters match are sent to the node.
                        if any(v[k[5:]] != value for k, value in script.params.items() if k.startswith("ifeq-")):
                            continue

                        if node.mode == "netns" and i_multi > 0:
                            param.virt = "ip netns exec npfns%d" % i_multi
                            param.sudo = True

                        param.commands = replace_variables(
                            v,
                            script.content,
                            self_role = srole, self_node=node,
                            default_role_map= self.config.get_dict(
                                "default_role_map"),
                            python_inline=self.python_inline(script))

                        if script.jinja:
                            try:
                                param.commands = _jinja_render(param.commands, v, self.tags, role=srole)
                            except Exception as e:
                                print(f"In script {script.get_name()} on role {srole}")
                                if hasattr(e, "lineno"):
                                    print(param.commands.splitlines()[e.lineno])
                                raise e
                        self.warn_python_inline(script, param.commands)
                        param.script = script
                        param.role = srole
                        param.nodes = nodes
                        param.role_id = i_node
                        param.autokill = autokill
                        yield t, param, i_multi

    def _render_exits(self, variables):
        """Exit scripts run once per node, after all parallel scripts have finished."""
        role_map = self.config.get_dict("default_role_map")
        for t, v in [(imp.test, imp.imp_v) for imp in self.imports] + [(self, variables)]:
            for script in t.get_scripts():
                if script.type != SectionScript.TYPE_EXIT:
                    continue
                role = script.get_role()
                nodes = nodes_for_role(role, default_role_map=role_map)
                for i_node, node in enumerate(nodes):
                    v["NPF_NODE"] = node.get_name()
                    v["NPF_NODE_ID"] = i_node
                    param = RemoteParameters()
                    param.script = script
                    param.role = role
                    param.nodes = nodes
                    param.role_id = i_node
                    param.commands = replace_variables(v, script.content, self_role=role, default_role_map=role_map,
                                                       python_inline=self.python_inline(script))
                    self.warn_python_inline(script, param.commands)
                    yield t, param, 0

    def generate_scripts(self, build, folder):
        """Write each distinct run locally. No builds, requirements, executors or result processing."""
        options = self.options
        constants = {}
        # Files and scripts share the same relative paths from every <phase>/<node> directory.
        self.update_constants(constants, build, folder / "run-001" / "localhost", folder)
        if options.do_init:
            self._write_scripts(build, folder / "init", self._static_variables(), constants, {"init"})

        combinations = self.variables.expand(method=options.design, overriden=set(build.repo.overriden_variables))
        for i, root in enumerate(combinations, 1):
            _, variables = self._run_variables(root, build, constants)
            self._write_scripts(build, folder / ("run-%03d" % i), variables, constants, {"script", "exit"})

        if options.do_init and self._has_cleanup():
            self._write_scripts(build, folder / "cleanup", self._static_variables(), constants, {"cleanup"})

    def _write_scripts(self, build, folder, variables, constants, types):
        def node_folder(node):
            name = node.get_name()
            if name in (".", ".."):
                raise ValueError("Invalid node name: %s" % name)
            target = folder / name
            target.mkdir(parents=True, exist_ok=True)
            return target

        self._prepare_variables(variables, constants)
        for filename, content, role in self._prepare_files(variables, types):
            # A substituted %file name must not escape the output directory.
            if not filename or filename in (".", "..") or Path(filename).name != filename:
                raise ValueError("Invalid generated file name: %s" % filename)
            for node in nodes_for_role(role):
                with (node_folder(node) / filename).open("x") as f:
                    f.write(content)

        scripts = self._render_scripts(build, variables, types - {SectionScript.TYPE_EXIT}, folder)
        if SectionScript.TYPE_EXIT in types:
            scripts = itertools.chain(scripts, self._render_exits(variables))
        for index, (_, param, multi) in enumerate(scripts, 1):
            target = node_folder(param.nodes[param.role_id])
            script = param.script
            name = "%02d-%s-%s.sh" % (index, script.type, get_valid_filename(script.get_name(True)))
            with (target / name).open("x") as f:
                f.write("#!/usr/bin/env bash\n")
                params = "".join(" %s=%s" % item for item in script.params.items())
                f.write("# %%%s@%s%s (node %d, instance %d)\n" %
                        (script.type, param.role or "default", params, param.role_id, multi))
                f.write(param.commands)

    def _execute(self, build, run, v, n_runs=1, n_retry=0, allowed_types=SectionScript.ALL_TYPES_SET, m:multiprocessing.Manager=None, do_imports=True,
                test_folder=None, event=None, v_internals={}, before_test = None) \
            -> Tuple[Dict, Dict, str, str, int]:

        self._prepare_variables(v, v_internals)

        if test_folder is None:
            test_folder = self.make_test_folder()
            f_mine = True
        else:
            f_mine = False

        if not os.path.exists(npf.experiment_path() + '/' + test_folder):
            os.mkdir(npf.experiment_path() + '/' + test_folder)
        save_path = os.getcwd()
        os.chdir(npf.experiment_path() + '/' + test_folder)

        n_exec = 0
        n_err = 0
        file_list = self._prepare_files(v, allowed_types)
        self.create_files(file_list, test_folder)

        # Launching the tests in itself
        data_results = OrderedDict()  # dict of result_name -> [val, val, val]
        all_time_results = {}  # dict of kind -> time_value -> {result_name -> [val, val, val]}
        all_output = []
        all_err = []
        for i in range(n_runs):
            for i_try in range(n_retry + 1):
                if i_try > 0 and not self.options.quiet:
                    print("Re-try tests %d/%d..." % (i_try, n_retry + 1))
                output = ''
                err = ''

                if before_test:
                    before_test(i,i_try)

                queue = m.Queue()

                event = EventBus(m)

                remote_params = []
                for t, param, i_multi in self._render_scripts(build, v, allowed_types - {SectionScript.TYPE_EXIT},
                                                               test_folder, do_imports, m):
                    script, nodes, i_node = param.script, param.nodes, param.role_id
                    node = nodes[i_node]
                    nokill = parseBool(script.params.get("nokill", t.config["nokill"]))
                    hardkill = float(script.params.get("hardkill", t.config["hardkill"]))
                    param.options = self.options
                    param.queue = None if nokill else queue
                    param.stdin = t.stdin.content
                    timeout = t.config['timeout']
                    if 'timeout' in script.params:
                        timeout = float(script.params['timeout'])
                    if self.config['timeout'] == -1 or self.config['timeout'] > timeout:
                        timeout = self.config['timeout']
                    if timeout == -1 or timeout == "-1":
                        timeout = None

                    param.timeout = timeout
                    script.timeout = timeout
                    param.default_role_map = self.config.get_dict("default_role_map")
                    param.delay = script.delay()

                    deps_bin_path = [repo.get_remote_bin_folder(node) for repo in script.get_deps_repos(self.options) if
                                     not repo.reponame in self.options.ignore_deps]
                    param.bin_paths = deps_bin_path + [build.get_remote_bin_folder(node)]
                    param.testdir = test_folder
                    param.event = event
                    param.name = script.get_name(True)
                    if self.options.preserve_temp:
                        self._name_output(param, script, run, i, n_runs, node, i_node if len(nodes) > 1 else None,
                                          i_multi)
                    param.nokill = nokill
                    param.hardkill = hardkill
                    param.env = OrderedDict()
                    if self.options.keep_env:
                        param.env.update({key:os.environ[key] for key in self.options.keep_env})
                    param.env.update(v_internals)
                    param.env.update([(k, v.replace('$NPF_BUILD_PATH', build.repo.get_build_path())) for k, v in
                                      build.repo.env.items()])


                    if self.options.rand_env:
                        param.env['RANDENV'] = ''.join(random.choice(string.ascii_lowercase) for i in range(random.randint(0,self.options.rand_env)))
                    if 'waitfor' in script.params:
                        param.waitfor = script.params['waitfor']

                    remote_params.append(param)

                n = len(remote_params)
                n_exec += n
                if n == 0:
                    break
                self._warn_no_live_output(remote_params)
                try:
                    ##### Actual execution ######
                    if self.options.allow_mp:
                        p = multiprocessing.pool.ThreadPool(n)
                        parallel_execs = p.map(_parallel_exec,
                                               remote_params)

                    else:
                        print("Sequential execution...")
                        parallel_execs = []
                        for remoteParam in remote_params:
                            parallel_execs.append(_parallel_exec(remoteParam))

                except KeyboardInterrupt:
                    print("Program is interrupted")
                    if self.options.allow_mp:
                        p.close()
                        p.terminate()

                    if not self.options.preserve_temp:
                        for imp in self.imports:
                            imp.test.cleanup()
                        self.cleanup()
                    os.chdir('..')
                    if not self.options.preserve_temp:
                        shutil.rmtree(test_folder)
                    else:
                        print("Test files have been preserved in :" + test_folder)
                    sys.exit(1)

                if self.options.allow_mp:
                    p.close()
                    p.terminate()
                worked = False
                critical_failed = False

                for iscript, (r, o, e, c, script) in enumerate(parallel_execs):
                    if r == 0:
                        print("Timeout of %d seconds expired for script %s on %s..." % (
                            script.timeout, script.get_name(), script.get_role()))
                        if self.options.quiet:
                            print("stdout:")
                            print(o)
                            print("stderr:")
                            print(e)
                        continue
                    if r == -1:
                        os.chdir('..')
                        if not self.options.preserve_temp and f_mine:
                            shutil.rmtree(test_folder)
                        print("Test failed, exiting...")
                        sys.exit(1)
                    if c != 0:
                        n_err = n_err + 1
                        if parseBool(script.params.get("critical", self.config["critical"])):
                            critical_failed = True
                            print("[ERROR] A critical script failed ! Results will be ignored")
                        if not (c > 128 and event.is_terminated()):
                            print("Bad return code (%d) for script %s on %s ! Something probably went wrong..." % (
                                c, script.get_name(), script.get_role()))
                        if self.options.quiet:
                            print("stdout:")
                            print(o)
                            print("stderr:")
                            print(e)
                        continue

                for iparallel, (r, o, e, c, script) in enumerate(parallel_execs):
                    if len(self.scripts) > 1:
                        output += "stdout of script %s on %s :\n" % (script.get_name(), script.get_role())
                        err += "stderr of script %s on %s :\n" % (script.get_name(), script.get_role())

                    # The output of a script that timed out (r is 0) is parsed too, it may hold results
                    if r or o or e:
                        worked = True
                        output += o
                        err += e

                if SectionScript.TYPE_EXIT in allowed_types:
                    for _, param, _ in self._render_exits(v):
                        script, i_node = param.script, param.role_id
                        node = param.nodes[i_node]
                        # The local executor already runs in the test folder: a relative path made a test folder in it
                        exit_folder = os.path.join(node.experiment_path(), test_folder)
                        ncmd = "mkdir -p " + exit_folder + " && cd " + exit_folder + ";\n" + param.commands
                        start, c = time.time(), -1

                        # Execution of the %exit script
                        try:
                            pid, s_output, s_err, c = node.executor.exec(cmd=ncmd, options=self.options, sudo=script.params.get("sudo", False))
                        except Exception as e:
                            s_output = ""
                            s_err = ""
                            print("An error occured!", e)
                        #print(s_output, s_err)
                        output += s_output
                        err += s_err
                        if self.options.preserve_temp:
                            param.options = self.options
                            param.name = script.get_name(True)
                            self._name_output(param, script, run, i, n_runs, node, i_node if i_node else None)
                            _keep_output(param, "exited with code %d" % c, s_output, s_err, start)


                all_output.append(output)
                all_err.append(err)

                if not worked or critical_failed:
                    continue

                if not self.config["result_regex"]:
                    break

                has_values = False
                has_err = False
                new_data_results = {}
                new_time_results = {}
                new_time_results.setdefault("time", {})
                regex_list = self.config.get_list("result_regex")

                this_has_err, this_has_value = self.parse_results(regex_list, output, new_time_results,
                                                                  new_data_results)

                if this_has_err:
                    has_err = True
                if this_has_value:
                    has_values = True


                all_pyexits = []
                all_pyexits_v = []
                for s,vlist in [(t.test,t.imp_v) for t in self.imports] + [(self, v)]:
                    for p in s.get_pyexits():
                        all_pyexits.append(p)
                        all_pyexits_v.append(vlist)

                if len(all_pyexits) >0 and SectionScript.TYPE_SCRIPT in allowed_types:
                    vs = {'RESULTS': new_data_results,
                          'TIME_RESULTS': new_time_results["time"], #Deprecated
                          'KIND_RESULTS': new_time_results, #Deprecated
                          'NS_RESULTS': new_time_results}
                    vs.update(v)

                    for late_variables in self.get_late_variables():
                        vs.update(late_variables.execute(vs, self, fail=False))

                    try:
                        for p,v in zip(all_pyexits, all_pyexits_v):
                            #print("Executing PyExit script", p.name)
                            exec(p.content, vs)

                    except SystemExit as e:
                        if e.code != 0:
                            print("ERROR WHILE EXECUTING PYEXIT SCRIPT: returned code %d" % e.code)
                        pass
                    except Exception as e:
                        print("ERROR WHILE EXECUTING PYEXIT SCRIPT:")
                        print(e)


                # Handling of time series
                glob_sync = self.config.get_list("glob_sync")
                glob_min = []
                for g in glob_sync:
                    for kind, time_results in new_time_results.items():
                        if kind in glob_sync:
                            mg = min(time_results.keys())
                            glob_min.append(mg)

                for kind, time_results in new_time_results.items():
                  if time_results:
                    all_time_results.setdefault(kind,{})
                    if kind in glob_sync:
                        min_time_value = min(glob_min)
                    else:
                        min_time_value = min(time_results.keys())
                    nonzero = set()
                    update = {}
                    all_result_types = set()
                    nz = False
                    accept_zero = not self.config.match("accept_zero", kind)
                    if accept_zero:
                        nz = False

                    last_val = {}
                    acc = self.config.get_list("time_sync")
                    for time_value, results in sorted(time_results.items()):
                        if not nz: #We still haven't found a non zero time_value
                            for result_type, result in results.items():
                                if result_type in self.config.get_list("var_repeat"):
                                    last_val[result_type] = result

                                if result != 0:
                                    nz = True
                                    if (not acc or result_type in acc) and not kind in glob_sync:
                                        min_time_value = time_value
                            if not nz:
                                continue
                            else:
                                for result_type, result in last_val.items():
                                    results[result_type] = result

                        for result_type, result in results.items():
                            if result_type in self.config.get_dict("var_n_runs") and i >= int(
                                    self.config.get_dict("var_n_runs")[result_type]):
                                continue
                            nonzero.add(result_type)
                            all_result_types.add(result_type)
                            event_t = Decimal(
                                ("%.0" + str(self.config['time_precision']) + "f") % round(float(time_value - (min_time_value if self.config.get_bool_or_in("time_sync", kind) else 0)), int(
                                    self.config['time_precision'])))
                            update.setdefault(event_t, {}).setdefault(result_type, [])
                            update[event_t][result_type].extend(result if type(result) is list else [result])
                            if result_type in self.config.get_list("var_repeat"):
                                # Replicate existing time series for all new incoming time points
                                self.ensure_time(event_t, result_type, all_time_results[kind])

                    # Replicate new results for every time point
                    for event_t, results in update.items():
                        for result_type, result in results.items():
                            if result_type in self.config.get_list("var_repeat"):
                                self.ensure_time(event_t, result_type, update)

                    for time_value, results in update.items():
                        for result_type, result in results.items():
                            all_time_results[kind].setdefault(time_value, {}).setdefault(result_type, []).extend(result)

                    last_v=0
                    for time_value, results in update.items():
                        for result_type, result in results.items():
                            if not result:
                                continue
                            last_v = np.mean(result)

                    diff = all_result_types.difference(nonzero)
                    if diff:
                        print("Result for %s is 0 !" % ', '.join(diff))
                        has_err = True
                for result_type, result in new_data_results.items():
                    data_results.setdefault(result_type, []).extend(result if type(result) == list else [result])
                if has_values:
                    break

                if script.type == SectionScript.TYPE_SCRIPT:
                  for result_type in self.config.get_list('results_expect'):
                    if result_type not in data_results and not result_type in all_time_results:
                        print("Could not find expected result '%s' !" % result_type)
                        has_err = True

                  if len(data_results) + sum([len(r) for k, r in all_time_results.items()]) == 0:
                    print("Could not find any results ! Something probably went wrong, check the output :")

                    has_err = True

                if has_err and self.options.quiet:
                    print("stdout:")
                    print(output)
                    print("stderr:")
                    print(err)

        if not self.options.preserve_temp:
            for imp in self.imports:
                imp.test.cleanup()
            self.cleanup()
        os.chdir(save_path)
        if not self.options.preserve_temp and f_mine:
            try:
                shutil.rmtree(test_folder)
            except FileNotFoundError:
                print("Could not delete folder %s..." % test_folder)
        return data_results, all_time_results, all_output, all_err, n_exec, n_err

    def ensure_time(self, event_t, result_type, update):
        """Handles var_repeat's internal.
        """
        if event_t in update:
            if result_type in update[event_t]:
                return
        else:
            update[event_t] = {}

        # Find the previous point
        prev = None
        mindist = Decimal('Inf')
        for u_t, u_r in update.items():
            if u_t > event_t:
                continue
            if result_type not in u_r:
                continue
            dist = float(event_t) - float(u_t)
            if dist < mindist:
                prev = u_t
                mindist = dist
        if prev is not None:
            update[event_t][result_type] = update[prev][result_type].copy()
        else:
            update[event_t][result_type] = []

    def do_init_all(self, build, options, do_test, allowed_types=SectionScript.ALL_TYPES_SET, test_folder=None,
                    v_internals={}, m: multiprocessing.Manager=None):
        never_build = "--no-build" if options.no_build else "--remote-build" if getattr(options, 'remote_build', False) else False
        if not build.build(options.force_build, never_build, options.quiet_build, options.show_build_cmd):
            raise ScriptInitException()
        if not self.build_deps([build.repo], v_internals=v_internals, no_build=options.no_build):
            raise ScriptInitException()

        if (allowed_types is None or "init" in allowed_types) and options.do_init:
            if not options.quiet:
                print("Executing init scripts...")
            vs = self._static_variables()
            data_results, all_time_results, output, err, num_exec, num_err = self.execute(build, Run(vs), v=vs, n_runs=1,
                                                                                      n_retry=0,
                                                                                      allowed_types={"init"},
                                                                                      do_imports=True,
                                                                                      test_folder=test_folder,
                                                                                      v_internals=v_internals,
                                                                                      m=m)

            if num_err > 0:
                if not options.quiet:
                    print("Aborting as init scripts did not run correctly !")
                    print("Stdout:")
                    print("\n".join(output))
                    print("Stderr:")
                    print("\n".join(err))
                raise ScriptInitException()
            self.init_ran = True

    def _has_cleanup(self):
        return any(script.get_type() == SectionScript.TYPE_CLEANUP
                   for t in [self] + [imp.test for imp in self.imports] for script in t.scripts)

    def do_cleanup_all(self, build, options, test_folder=None, v_internals={}, m: multiprocessing.Manager=None):
        """Run the %cleanup scripts once, after the last run, if the %init scripts ran"""
        if not getattr(self, "init_ran", False):
            return
        self.init_ran = False
        if not self._has_cleanup():
            return
        if not options.quiet:
            print("Executing cleanup scripts...")
        vs = self._static_variables()
        if m is None:
            m = multiprocessing.Manager()
        data_results, all_time_results, output, err, num_exec, num_err = self.execute(build, Run(vs), v=vs, n_runs=1,
                                                                                  n_retry=0,
                                                                                  allowed_types={SectionScript.TYPE_CLEANUP},
                                                                                  do_imports=True,
                                                                                  test_folder=test_folder,
                                                                                  v_internals=v_internals,
                                                                                  m=m)
        if num_err > 0 and not options.quiet:
            print("WARNING: cleanup scripts did not run correctly !")
            print("Stdout:")
            print("\n".join(output))
            print("Stderr:")
            print("\n".join(err))

    def execute_all(self, build, options, prev_results: Dataset = None,
                    do_test=True, on_finish=None,
                    allowed_types=SectionScript.ALL_TYPES_SET,
                    prev_time_results: Dict[str, Dataset] = None,
                    iserie=0,
                    nseries=1) -> Tuple[
        Dataset, Dataset, bool]:
        """Execute script for all variables combinations for this specific build.
        All tools rely on this function for execution of the tests.

        :param allowed_types:Type of scripts allowed to run. Set with either init, scripts or both
        :param do_test: Actually run the tests
        :param options: NPF options object
        :param build: A build object
        :param prev_results: Previous set of result for the same build to update or retrieve
        :return: Dataset(Dict of variables as key and arrays of results as value)
        """
        if not prev_time_results:
            prev_time_results = {}
        print
        init_done = False
        test_folder = self.make_test_folder()
        m = multiprocessing.Manager()

        #All the following paths must be relative to the NPF experiment root folder (that is something like NPF's folder/test1234567/)
        full_test_folder = npf.from_experiment_path(test_folder) + os.sep

        dirname, basename, ext = npf.splitpath(options.output if options.output != 'graph' else options.graph_filename)
        out_path = dirname + os.sep
        v_internals = {}
        self.update_constants(v_internals, build, full_test_folder, out_path)

        if not SectionScript.TYPE_SCRIPT in allowed_types:
            # If scripts is not in allowed_types, we have to run the init by force now

            self.do_init_all(build, options, do_test=do_test, allowed_types=allowed_types, v_internals=v_internals, m=m)
            if not self.options.preserve_temp:
                shutil.rmtree(test_folder)
            return {}, {}, True

        all_data_results = OrderedDict()
        all_time_results = OrderedDict()
        # If one first, we first ensure 1 result per variables then n_runs
        if options.onefirst:
            total_runs = [1, self.config["n_runs"]]
        else:
            total_runs = [self.config["n_runs"]]

        for runs_this_pass in total_runs:  # Number of results to ensure for this run
            n = 0
            overriden = set(build.repo.overriden_variables.keys())
            all_variables = self.variables.expand(method=options.design, overriden=overriden, results=all_data_results)
            n_tests = len(all_variables)
            for root_variables in all_variables:
                n += 1

                run, variables = self._run_variables(root_variables, build, v_internals)

                r_status, r_out, r_err = self.test_require({**variables, **v_internals}, build)
                if not r_status:
                    if not self.options.quiet:
                        print("Requirement not met for %s" % run.format_variables(self.config["var_hide"]))
                        if r_out.strip():
                            print(r_out.strip())
                        if r_err.strip():
                            print(r_err.strip())

                    continue

                if prev_results and prev_results is not None and not (options.force_test or options.force_retest):
                    run_results = prev_results.get(run, None)

                    if run_results is None:
                        run_results = {}
                        if self.options.debug:
                            print(f"[DEBUG] {run} not found in cache ({len(prev_results)} entries)")
                    else:
                        if self.options.debug:
                            print(f"[DEBUG] {run} found in cache ({len(prev_results)} entries) : {run_results}")
                else:
                    run_results = {}

                time_results = {} #kind->(run_with_time -> results))
                time_results["time"] = OrderedDict()
                config_time_kinds = self.config.get_list("time_kinds")
                if prev_time_results and not (options.force_test or options.force_retest):
                    nprev_time_results = {}
                    for kind, prev_kresults in prev_time_results.items():
                        if config_time_kinds and not kind in config_time_kinds:
                            continue
                        nprev_kresults = OrderedDict()
                        time_results.setdefault(kind,OrderedDict())
                        for trun, results in prev_kresults.items():
                            if run.inside(trun):
                                time_results[kind][trun] = results
                            else:
                                nprev_kresults[trun] = results
                        nprev_time_results[kind] = nprev_kresults
                    prev_time_results = nprev_time_results
                if not run_results and options.use_last and build.repo.url:
                    for version in build.repo.method.get_history(build.version, limit=options.use_last):
                        oldb = Build(build.repo, version, options.result_path)
                        r = oldb.load_results(self)
                        if r and run in r:
                            run_results = r[run]
                            break
                if not time_results and options.use_last and build.repo.url:
                    for version in build.repo.method.get_history(build.version, limit=options.use_last):
                        oldb = Build(build.repo, version, options.result_path)
                        r = oldb.load_results(self, kind=True)
                        found = False
                        if r:
                            for kind, kr in r.items():
                              time_results.setdefault(kind, OrderedDict)
                              for r_run, results in kr.items():
                                if run in results:
                                    time_results[kind][r_run] = results[run]
                                    found = True
                        if found:
                            break

                if run_results:
                    expected_results = self.config.get_list('results_expect')
                    for result_type in expected_results:
                        if result_type not in run_results:
                            found = False
                            if prev_time_results:
                                for _, kr in prev_time_results.items():
                                    for _, results in kr.items():
                                        if result_type in results:
                                            found = True
                                            continue
                            if not found:
                                print(f"Missing result type {result_type}, re-doing the run")
                                run_results = {}
                                prev_time_results = {}


                have_new_results = False

                #Compute the minimal number of existing results, so we know how much runs we must do
                l=[]
                dall=True
                n_existing_results=[]
                for result_type, results in run_results.items():
                    if self.config.match("accept_zero", result_type):
                        continue
                    if not results:
                        continue
                    n_existing_results.append(len(results))
                    if len(results) < runs_this_pass:
                        l.append(result_type)
                    else:
                        dall=False

                if len(n_existing_results) == 0:
                    n_existing_results = 0
                else:
                    if options.min_test:
                        n_existing_results = min(n_existing_results)
                    else:
                        n_existing_results = max(n_existing_results)

                n_runs = runs_this_pass - (
                    0 if (options.force_test or options.force_retest) or len(run_results) == 0 else n_existing_results)
                if n_runs > 0 and do_test:
                    if not init_done:
                        self.do_init_all(build, options, do_test, allowed_types=allowed_types, test_folder=test_folder,
                                         v_internals=v_internals, m=m)
                        init_done = True

                    def print_header(i, i_try):
                        pass
                    if not self.options.quiet:
                        if len(run_results) > 0:
                            if not dall:
                                print("Results %s are missing some points..." % ", ".join(l))
                        if n_tests > 0:
                            def print_header(i, i_try):
                                n_try=int(self.config["n_retry"])
                                desc = run.format_variables(self.config["var_hide"], maxlen=-1)
                                if desc:
                                    print(desc, end=' ')
                                str_retry = f"retrying {i_try+1}/{n_try} " if i_try > 0 else ""
                                print(f"[{str_retry}run {i+1}/{n_runs} for test {n}/{all_variables.strlen()}"+(f" of serie {iserie+1}/{nseries}" if nseries > 1 else "")+"]")

                    new_data_results, new_all_time_results, output, err, n_exec, n_err = self.execute(build, run, variables,
                                                                                                  n_runs,
                                                                                                  n_retry=self.config[
                                                                                                      "n_retry"],
                                                                                                  allowed_types={
                                                                                                      SectionScript.TYPE_SCRIPT, SectionScript.TYPE_EXIT},
                                                                                                  test_folder=test_folder,
                                                                                                  v_internals=v_internals, before_test = print_header,
                                                                                                  m=m)
                    if new_data_results:
                        for result_type, values in new_data_results.items():
                            if values is None:
                                continue
                            if options.force_retest:
                                run_results[result_type] = values
                            else:
                                if result_type in run_results and run_results[result_type] is not None:
                                    run_results[result_type].extend(values)
                                else:
                                    run_results[result_type] = values

                            have_new_results = True
                    if new_all_time_results:
                        have_new_results = True
                else:
                    if not self.options.quiet:
                        print(run.format_variables(self.config["var_hide"]))

                if len(run_results) > 0:
                    if not self.options.quiet:
                        if len(run_results) == 1:
                            print(list(run_results.values())[0])
                        else:
                            print(", ".join(['{0}: {1}'.format(k, run_results[k]) for k in sorted(run_results)]))

                    all_data_results[run] = run_results
                else:
                    all_data_results[run] = {}

                if have_new_results and sum([len(r) for kind,r in new_all_time_results.items()]) > 0:
                    for kind, kresults in new_all_time_results.items():
                      time_results.setdefault(kind, OrderedDict())
                      for time, results in sorted(kresults.items()):
                        time_run = Run(run.read_variables().copy())
                        time_run.variables[kind] = time
                        for result_type, result in results.items():
                            rt = time_results[kind].setdefault(time_run, {}).setdefault(result_type, [])
                            if options.force_retest:
                                rt.clear()
                            rt.extend(result)
                for kind, kresults in time_results.items():
                  all_time_results.setdefault(kind, OrderedDict())
                  for result_type, result in kresults.items():
                    all_time_results[kind][result_type] = result

                if self.options.print_time_results:
                    for kind, kresults in all_time_results.items():
                        print("%s:" % kind)
                        print(kresults)

                if on_finish and have_new_results:
                    def call_finish():
                        on_finish(all_data_results, all_time_results)

                    thread = threading.Thread(target=call_finish, args=())
                    thread.daemon = True
                    thread.start()

                # Save results
                if all_data_results and have_new_results:
                    if prev_results or prev_time_results:
                        if all_data_results[run]:
                            if prev_results is None:
                                prev_results = {}
                            prev_results[run] = all_data_results[run]
                        build.writeversion(self, prev_results, allow_overwrite=True)
                        for kind, kr in time_results.items():
                            prev_time_results.setdefault(kind, OrderedDict())
                            prev_time_results[kind].update(time_results[kind])
                        build.writeversion(self, prev_time_results, allow_overwrite=True, kind=True, reload=False)
                    else:
                        build.writeversion(self, all_data_results, allow_overwrite=True)
                        build.writeversion(self, all_time_results, allow_overwrite=True, kind=True)

        if not self.options.preserve_temp:
            try:
                shutil.rmtree(npf.experiment_path() + os.sep + test_folder)
            except (PermissionError, OSError):
                pass
        elif self.options.preserve_temp is True:
            print("Test files have been kept in folder %s" % test_folder)
        else:
            dest = replace_variables(variables, self.options.preserve_temp)
            try:
                os.mkdir(npf.experiment_path() + os.sep + dest)
                shutil.move(npf.experiment_path() + os.sep + test_folder, npf.experiment_path() + os.sep + dest)
                print("Test files have been moved to folder %s" % dest)
            except (PermissionError, OSError) as e:
                print("ERROR: Could not move test files to %s : %s" % (dest,e))

        return all_data_results, all_time_results, init_done

    def get_title(self):
        if "title" in self.config and self.config["title"] is not None:
            title = self.config["title"]
        elif hasattr(self, "info"):
            title = self.info.content.strip().split('\n', 1)[0]
        else:
            title = self.filename
        return title

    def reject_outliers(self, data):
        m = self.config["accept_outliers_mult"]
        mean = np.mean(data)
        std = np.std(data)
        data = data[abs(data - mean) <= m * std]
        return data

    @staticmethod
    def expand_folder(test_path, options, tags=None) -> List['Test']:
        tests = []
        if not os.path.exists(test_path):
            # Try the NPF root folder as a fallback (useful when running from a subdirectory)
            from npf.globals import npf_root_path
            fallback = os.path.join(npf_root_path(), test_path)
            if os.path.exists(fallback):
                test_path = fallback
            else:
                print("The npf script path %s does not exist (also tried %s)" % (test_path, os.path.abspath(test_path)))
                return tests
        if os.path.isfile(test_path):
            test = Test(test_path, options=options, tags=tags)
            tests.append(test)
        else:
            for root, dirs, files in os.walk(test_path):
                for filename in files:
                    if filename.endswith(".test") or filename.endswith(".npf"):
                        try:
                            test = Test(os.path.join(root, filename), options=options, tags=tags)
                            tests.append(test)
                        except Exception as e:
                            print("Error during the parsing of %s :\n%s" % (filename, e))

        filtered_tests = []
        for test in tests:
            missing_tags = test.test_tags()
            if len(missing_tags) > 0:
                if not options.quiet:
                    print(
                        "Passing test %s as it lacks tags %s" % (test.filename, ','.join(missing_tags)))
            else:
                filtered_tests.append(test)

        Test.check_roles(filtered_tests)
        for test in filtered_tests:
            if not test.test_roles_mapping():
                raise Exception(
                    "Roles %s cannot be on the same node ! Please use --cluster argument to set them accross nodes" % ' and '.join(
                       test.config.get_list("role_exclude")))

        return filtered_tests

    def get_roles(self) -> Tuple[Set[str], Set[str]]:
        """
        :return: the roles that the test and its modules run scripts on or send files to, and the ones that follow
                 default_role_map when they are not in the cluster: those of the ${role:...} references, of the %exit
                 scripts and of the imports. The default role is in none of them.
        """
        exits = [s for s in self.scripts if s.type == SectionScript.TYPE_EXIT]
        run = {s.get_role() or self.role for s in self.scripts + self.files + self.init_files if s not in exits}
        run.update(self.sendfile.keys())
        mapped = {s.get_role() for s in exits + self.imports}
        for s in self.sections:
            if not getattr(s, "noparse", False):
                mapped.update(m.group('role') for m in
                              re.finditer(Variable.VARIABLE_NICREF_REGEX, getattr(s, "content", None) or ""))
        for imp in self.imports:
            imp_run, imp_mapped = imp.test.get_roles()
            run |= imp_run
            mapped |= imp_mapped
        return run - {None, '', 'default', 'self'}, mapped - {None, '', 'default', 'self'}

    @staticmethod
    def check_roles(tests: List['Test']):
        """
        Warns, before anything runs, about the roles of the tests that are not in the cluster and the roles of the
        cluster that no test uses: together, they are usually a typo. As in nodes_for_role(), nothing is reported
        without a cluster.
        """
        cluster = set(npf.globals.roles.keys()) - {'default'}
        if not cluster or not tests:
            return
        missing = {}
        used = set()
        for test in tests:
            run, mapped = test.get_roles()
            role_map = test.config.get_dict("default_role_map")
            for asked in run | mapped:
                role = role_map.get(asked, asked) if asked not in run and asked not in cluster else asked
                used.add(role)
                if role not in cluster:
                    missing[asked] = role
        unused = cluster - used
        for asked, role in sorted(missing.items()):
            close = difflib.get_close_matches(asked, sorted(unused), n=1)
            npf.cluster.factory.warn_not_in_cluster(asked, role, suggestion=close[0] if close else None)
            unused.difference_update(close)
        for role in sorted(unused):
            npf.cluster.factory.warn_unused(role, [test.filename for test in tests])

    def test_roles_mapping(self):
        for excludes in self.config.get_list("role_exclude"):
            s = excludes.split('+')
            m = set()
            for role in s:
                nodes = npf.cluster.factory.nodes_for_role(role)
                for node in nodes:
                  if node in m:
                    return False
                  m.add(node)
        return True

    def parse_script_roles(self):
        """
        Look for parameters of scripts and imports for configuration that affects the test, such as NICs parameters like
        the IP address
        """
        for script in (self.scripts + self.imports):
            for k, val in script.params.items():
                nic_match = re.match(r'(?P<nic_idx>[0-9]+)[:](?P<type>' + NIC.TYPES + '+)', k, re.IGNORECASE)
                if nic_match:
                    npf.cluster.factory.nodes_for_role(script.get_role(), default_role_map=self.config.get_dict("default_role_map"))[0].get_nic(
                        int(nic_match.group('nic_idx')))[nic_match.group('type')] = val

    def get_imports(self) -> List[SectionImport]:
        return self.imports

    def get_late_variables(self) -> List[SectionLateVariable]:
        return self.late_variables

    def make_test_folder(self):
        test_folder = "test%s-%05d" % (datetime.datetime.now().strftime("%y%m%d%H%M"), random.randint(1, 2 << 16))
        os.mkdir(npf.experiment_path() + os.sep + test_folder)
        return test_folder
