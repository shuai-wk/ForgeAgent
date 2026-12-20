"""Runs only inside the disposable test container."""

import contextlib
import json
import os
import sys

import pytest


class Results:
    def __init__(self):
        self.collected = []
        self.events = []
        self.errors = False

    def pytest_collection_finish(self, session):
        self.collected = [item.nodeid for item in session.items]

    def pytest_collectreport(self, report):
        if not report.passed:
            self.errors = True

    def pytest_runtest_logreport(self, report):
        self.events.append(
            dict(
                node=report.nodeid,
                when=report.when,
                outcome="skipped" if hasattr(report, "wasxfail") else report.outcome,
                failure=str(report.longrepr)[-1024:] if report.failed else "",
            )
        )


if __name__ == "__main__":
    plugin = Results()
    with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
        status = pytest.main(
            ["-p", "no:cacheprovider", "-p", "no:terminal", "--capture=no", "test_inventory.py"],
            plugins=[plugin],
        )
    print(json.dumps(vars(plugin)))
    sys.exit(int(status))
