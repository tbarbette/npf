import argparse
import os
import shutil
import tempfile
import unittest
from collections import OrderedDict

import numpy as np

from npf.models.dataset import Run, process_output_options


class TestOutput(unittest.TestCase):
    def test_web(self):
        from npf.output import web

    def test_notebook(self):
        from npf.output import notebook

    def test_csv_output(self):
        """--output writes one CSV per result type, with the --output-columns of each run."""
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        # As NPF gives them: one array of values (one per run) per result type
        results = OrderedDict()
        for n in (1, 2):
            results[Run(OrderedDict(N=n, STATIC=0))] = {"A": np.array([10 * n, 10 * n + 2]), "B": np.array([0, n])}
        options = argparse.Namespace(output=os.path.join(folder, "res.csv"), graph_filename=None, show_serie=False,
                                     output_columns=["x", "mean", "n", "mean(where(B>0))", "all"])
        process_output_options([(None, None, results)], {"STATIC": 0}, options, list(results.keys()))

        with open(os.path.join(folder, "A.csv")) as f:
            self.assertEqual(f.read().split("\n"), ["1 11.0 2 12.0 10 12", "2 21.0 2 22.0 20 22", ""])
        with open(os.path.join(folder, "B.csv")) as f:
            self.assertEqual(f.read().split("\n"), ["1 0.5 2 1.0 0 1", "2 1.0 2 2.0 0 2", ""])

    def test_barplot_names_follow_bars(self):
        """With one variable on X, the bars are sorted on its labels ({value:Label,...}), and the runs on its values:
        each bar must keep its own name"""
        from unittest import mock
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from npf.output.graph.plots.barplot import do_barplot

        def bars(x, y, values):
            """:return: the height of the bar above each name"""
            graph = mock.Mock()
            graph.format_figure.return_value = False
            graph.configdict.return_value = {}
            graph.config.return_value = None
            graph.config_bool.side_effect = lambda key, default=False: default
            build = mock.Mock(_color="blue")
            build.pretty_name.return_value = "A"
            fig, axis = plt.subplots()
            self.addCleanup(plt.close, fig)
            runs = [Run(OrderedDict(MODE=v)) for v in values]
            do_barplot(graph, axis, runs, ["MODE"], "X", [(x, y, [(v, 0, [v]) for v in y], build)], 0)
            return dict(zip([t.get_text() for t in axis.get_xticklabels()], [p.get_height() for p in axis.patches]))

        # As convert_to_xyeb gives them, sorted on the labels
        self.assertEqual(bars(np.array(["Alpha", "Mike", "Zulu"]), np.array([3, 2, 1]),
                              [("a", "Zulu"), ("b", "Mike"), ("c", "Alpha")]), {"Zulu": 1, "Mike": 2, "Alpha": 3})
        # The names are written as in the test script, also when numpy turns the integers into floats
        self.assertEqual(bars(np.array([0.5, 1, 2]), np.array([1, 2, 3]), [0.5, 1, 2]), {"0.5": 1, "1": 2, "2": 3})

    def test_barplot_labels_prefix(self):
        """Labels of combined variables, when the name of one is the beginning of another one, as MPRQ and
        MPRQ_MEMCPY_LEN: it looped forever"""
        import threading
        from npf.output.graph.plots.barplot import combine_variables_late

        class Graph:
            def var_name(self, k):
                return k

        runs = [Run(OrderedDict(MPRQ=m, MPRQ_MEMCPY_LEN=l, CPU=8)) for m in (0, 1) for l in (0, 128)]
        labels = []
        t = threading.Thread(target=lambda: labels.append(
            combine_variables_late(Graph(), runs, ["MPRQ", "MPRQ_MEMCPY_LEN", "CPU"])), daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "combine_variables_late loops forever")
        # Long labels use the end of the names that other variables do not share
        self.assertEqual(labels[0][1], "MPRQ = 0,_ME = 128,CPU = 8")
