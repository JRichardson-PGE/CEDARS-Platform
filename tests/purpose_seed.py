"""Run purposes for tests. The platform starts with none (calculations migration 0014: a CPUC system administrator sets up the ones
wanted), so tests that need a list make the five an earlier release started with, from migration 0010's own data."""

import importlib

import pytest

from cedars.modules.calculations.models import RunPurpose, RunPurposeVersion

STARTING = importlib.import_module("cedars.modules.calculations.migrations.0010_starting_run_purposes")
FIRST_REASON = "One of the purposes the platform starts with."


def seed():
    """The five purposes migration 0010 added, as it added them (version 1, its reason)."""
    for key, name, kind, position, description, settings in STARTING.STARTING:
        p = RunPurpose.objects.create(key=key, name=name, kind=kind, position=position, description=description)
        RunPurposeVersion.objects.create(purpose=p, number=1, settings={**STARTING.FULL, **settings}, reason=FIRST_REASON)


@pytest.fixture
def example_purposes(db):
    seed()
