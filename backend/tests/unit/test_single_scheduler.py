"""One application, one scheduler, one run of each scheduled job.

`python app.py` used to build the application twice — once at module level ("for
gunicorn") and once inside `main()` — which left the process with two
BackgroundSchedulers holding the same cron jobs. Every scheduled scan therefore
started twice, milliseconds apart, and the maintenance jobs ran twice a night as
well. These tests pin both halves of the fix: `main()` serves the module-level
app, and create_app() refuses to start a second scheduler in one process.
"""
import ast
import os
import pathlib

import pytest

APP_PY = pathlib.Path(__file__).resolve().parents[2] / "app.py"


def _function_named(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name}() not found in app.py")


def _create_app_calls(node):
    return [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Call)
        and isinstance(child.func, ast.Name)
        and child.func.id == "create_app"
    ]


def test_main_does_not_build_a_second_app():
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"))
    assert _create_app_calls(_function_named(tree, "main")) == [], (
        "main() calls create_app() again; the module-level call already built the "
        "app, and a second one gives the process two schedulers"
    )


def test_module_builds_exactly_one_app():
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"))
    module_level = [
        call
        for stmt in tree.body
        for call in _create_app_calls(stmt)
    ]
    assert len(module_level) == 1, (
        f"expected one module-level create_app(), found {len(module_level)}"
    )


class _FakeScheduler:
    """Enough of BackgroundScheduler for create_app's job registration."""

    running = True

    def __init__(self):
        self.jobs = {}

    def add_job(self, func, *args, **kwargs):
        self.jobs[kwargs.get("id")] = kwargs
        return kwargs

    def get_jobs(self, *args, **kwargs):
        return []

    def get_job(self, job_id, *args, **kwargs):
        return None

    def remove_job(self, *args, **kwargs):
        pass

    def shutdown(self, *args, **kwargs):
        self.running = False


@pytest.fixture
def untesting_app_config(tmp_path, monkeypatch, scans_dir):
    """create_app config that leaves TESTING off so the scheduler branch runs."""
    monkeypatch.setenv("SENTINEL_SCANS_DIR", str(scans_dir))
    monkeypatch.setenv("SENTINEL_WHATSUP_CONFIG", "whatsup_config.ci.json")
    return {
        "TESTING": False,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'single-scheduler.db'}",
        "ENABLE_BACKGROUND_SERVICES": False,
    }


def test_second_create_app_reuses_the_running_scheduler(untesting_app_config, monkeypatch):
    import app as app_module

    started = []

    def fake_init_scheduler(*args, **kwargs):
        started.append(_FakeScheduler())
        return started[-1]

    monkeypatch.setattr(app_module, "init_scheduler", fake_init_scheduler)
    monkeypatch.setattr(app_module, "scheduler", None)

    app_module.create_app(dict(untesting_app_config))
    app_module.create_app(dict(untesting_app_config))

    assert len(started) == 1, "a second create_app() started a second scheduler"


def test_scheduler_jobs_are_registered_once(untesting_app_config, monkeypatch):
    import app as app_module

    scheduler = _FakeScheduler()
    registrations = []

    def counting_add_job(func, *args, **kwargs):
        registrations.append(kwargs.get("id"))
        return _FakeScheduler.add_job(scheduler, func, *args, **kwargs)

    scheduler.add_job = counting_add_job
    monkeypatch.setattr(app_module, "init_scheduler", lambda *a, **k: scheduler)
    monkeypatch.setattr(app_module, "scheduler", None)

    app_module.create_app(dict(untesting_app_config))
    after_first = list(registrations)
    app_module.create_app(dict(untesting_app_config))

    assert registrations == after_first, (
        f"second create_app() re-registered jobs: {registrations[len(after_first):]}"
    )
    assert len(set(after_first)) == len(after_first), (
        f"a job id was registered twice in one build: {after_first}"
    )


def test_testing_config_starts_no_scheduler(untesting_app_config, monkeypatch):
    import app as app_module

    started = []
    monkeypatch.setattr(
        app_module, "init_scheduler", lambda *a, **k: started.append(1) or _FakeScheduler()
    )
    monkeypatch.setattr(app_module, "scheduler", None)

    config = dict(untesting_app_config)
    config["TESTING"] = True
    app_module.create_app(config)

    assert started == []
    assert app_module.scheduler is None
