import os
import regex
from npf.cluster.node import Node
from npf.globals import experiment_path, roles


def nodes_for_role(role, self_role=None, self_node=None, default_role_map={}):
    if role is None or role == '':
        role = 'default'
    if role == 'self':
        if self_role:
            role = self_role
            if self_node:
                return [self_node]
        else:
            raise Exception("Using self without a role context. Usually, this happens when self is used in a %file")
    asked = role
    if role not in roles:
        if role in default_role_map:
            role = default_role_map[role]
    if role not in roles:
        warn_not_in_cluster(asked, role)
    return roles.get(role, roles['default'])


_warned_roles = set()


def warn_not_in_cluster(asked, role, suggestion=None):
    """A role that is not in the cluster runs on the default node, localhost. That is what simple tests want, so it is
    silent without --cluster. But when --cluster maps other roles, it is often a typo, in --cluster or in the test."""
    given = sorted(r for r in roles if r != 'default')
    if not given or role in _warned_roles:
        return
    _warned_roles.add(role)
    name = role if asked == role else "%s (%s)" % (asked, role)
    print("Warning: role %s is not in the cluster, which maps %s: it runs on localhost. %s"
          "Add %s=localhost to --cluster to silence this warning." % (
              name, ", ".join(given), "Did you mean %s? " % suggestion if suggestion else "", role))


def warn_unused(role, tests):
    """A role of the cluster that no test uses is often a typo too"""
    if role in _warned_roles:
        return
    _warned_roles.add(role)
    print("Warning: role %s of the cluster is not used by %s." % (role, ", ".join(tests)))


nodePattern = regex.compile(
    "(?P<role>[a-zA-Z0-9]+)=(?P<docker>docker://)?(:?(?P<user>[a-zA-Z0-9]+)@)?(?P<addr>[a-zA-Z0-9._-]+)(:?[:](?P<path>[a-zA-Z0-9_./~-]+))?")


def executor(role, default_role_map):
    """
    Return the executor for a given role as associated by the cluster configuration
    :param role: A role name
    :return: The executor
    """
    return nodes_for_role(role, default_role_map=default_role_map)[0].executor


def create_local(test_access=True):
    if test_access:
        os.close(os.open(experiment_path() + ".access_test" , os.O_CREAT))
    local = Node.makeLocal(test_access=test_access)
    if test_access:
        os.unlink(experiment_path() + ".access_test")
    roles['default'] = [local]
    return local