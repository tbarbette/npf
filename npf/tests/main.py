import argparse
import npf.cmdline
import npf.osutils
import npf.parsing
from npf.repo.factory import get_default_repository
from npf.tests.test_driver import Comparator
from npf.output import generate_outputs
from npf.tests.regression import *

import multiprocessing



def main():
    """
    The main function for running NPF.
    """
    multiprocessing.set_start_method('forkserver')

    # First, invoke cmdline parsing
    parser = argparse.ArgumentParser(description='NPF cross-repository comparator')

    npf.cmdline.add_verbosity_options(parser)

    #Parsing options specific to this command-line
    parser.add_argument('repos', metavar='repo', type=str, nargs='*', help='names of the repositories to compare. Use a format such as repo+VAR=VAL:Title to overwrite variables and serie name. By default "local" is used, which means no repository is used and therefore versioning is disabled.')
    parser.add_argument('--graph-title', type=str, nargs='?', help='Graph title')

    b = npf.cmdline.add_building_options(parser)
    t = npf.cmdline.add_testing_options(parser)
    t.add_argument('--generate-scripts', metavar='DIR',
                   help='Write the scripts and files for each node to DIR without connecting to nodes or running tests')
    g = npf.cmdline.add_graph_options(parser)

    # Launch the generic parsing
    args = parser.parse_args()

    if args.generate_scripts is not None:
        if not args.generate_scripts:
            parser.error("--generate-scripts needs an output directory")
        if args.gns3:
            parser.error("--generate-scripts cannot discover GNS3 nodes offline. Use --cluster instead.")
        if any(m.lower().startswith("gp") or "zl" in m.lower() or "minacceptable" in m.lower()
               for m in args.design.replace("\n", ";").split(";")):
            parser.error("--generate-scripts needs an experimental design independent of results")
        args.do_test = False

    # Parse the cluster options
    npf.parsing.parse_nodes(args)

    # Parsing repo list and getting last_build
    repo_list = []
    for repo_name in args.repos:
        repo = Repository.get_instance(repo_name, args)
        repo_list.append(repo)
    if not repo_list:
        repo = get_default_repository(args)
        repo_list.append(repo)

    # Comparator will handle the comparison between each repo in the list
    comparator = Comparator(repo_list)

    if args.generate_scripts:
        comparator.generate_scripts(args)
        return

    # Create a proper file name for the output
    filename = npf.build_output_filename(repo_list)

    # Ensure its path exists
    npf.osutils.ensure_folder_exists(filename)

    # Launch the actual runs
    series, time_series = comparator.run(test_name=args.test_files,
                                        tags=args.tags,
                                        options=args,
                                        on_finish=
                                            lambda series,time_series:
                                                generate_outputs(filename,args,series,time_series,options=args) if args.iterative else None
                                        )

    generate_outputs(filename, series, time_series, options=args)
