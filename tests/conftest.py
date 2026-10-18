"""Every phase test is parametrised over the three gate samples and runs on all three. Phase
tests read a sample's key from samples/<name>/key.json and the phase's artefact from
runs/<name>/."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ["atlas", "northwind", "northstar-dental"]


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path_factory, monkeypatch):
    """No test reads the developer's saved model settings or finds the developer's Claude Code:
    the settings file is a fresh one and the claude command is reported absent, so the defaults
    every test meets are the open models of today."""
    monkeypatch.setenv("RLM_CLAUDE_CODE", "off")
    # The private service's switch and configuration are set by the tests that run as the service.
    monkeypatch.delenv("RLM_SERVICE", raising=False)
    monkeypatch.delenv("RLM_SERVICE_CONFIG", raising=False)
    monkeypatch.setenv("RLM_SETTINGS", str(tmp_path_factory.mktemp("settings") / "settings.json"))
    from rlm import gateway

    gateway.LIVE_PRICES.clear()
    gateway.LIVE_CONTEXT.clear()
    yield
    gateway.LIVE_PRICES.clear()
    gateway.LIVE_CONTEXT.clear()


@pytest.fixture
def earlier_pipeline():
    """Saves the open models of the earlier pipeline, the map and the dossier, as this test's
    settings: a test of that pipeline runs on them, as it did while they were the defaults. The
    defaults are now the levels."""
    from rlm import settings

    settings.save_settings(settings.OPEN_DEFAULTS)


@pytest.fixture(params=SAMPLES)
def sample(request):
    return request.param


@pytest.fixture
def sample_dir(sample):
    return ROOT / "samples" / sample


@pytest.fixture
def run_dir(sample):
    return ROOT / "runs" / sample


def pytest_terminal_summary(terminalreporter):
    """Prints each phase's readout at the end of the session, when that phase's tests ran.

    Every loaded test_phase<N> module that defines readout(terminalreporter) is called, in
    phase order.
    """
    seen = {}
    for name, module in list(sys.modules.items()):
        base = name.rsplit(".", 1)[-1]
        if base.startswith("test_phase") and hasattr(module, "readout"):
            seen[base] = module
    for base in sorted(seen):
        seen[base].readout(terminalreporter)
