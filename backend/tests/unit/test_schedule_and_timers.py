"""Unit tests for schedule_service migration and hunter_timers."""
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from src.services import hunter_timers, schedule_service


def test_migrate_legacy_disabled_object():
    assert schedule_service.migrate_legacy_settings({
        'enabled': False,
        'frequency': 'daily',
        'time': '03:00',
        'scan_type': 'Full TCP',
        'target_network': '172.16.0.0/22',
    }) == []


def test_migrate_legacy_enabled_object():
    jobs = schedule_service.migrate_legacy_settings({
        'enabled': True,
        'frequency': 'daily',
        'time': '03:30',
        'scanType': 'IoT Scan',
        'targetNetwork': '192.168.68.0/22',
    })

    assert len(jobs) == 1
    assert jobs[0]['enabled'] is True
    assert jobs[0]['scanType'] == 'IoT Scan'
    assert jobs[0]['hour'] == '3'
    assert jobs[0]['minute'] == '30'
    assert jobs[0]['targetNetwork'] == '192.168.68.0/22'


def test_migrate_array_passthrough():
    jobs = schedule_service.migrate_legacy_settings([{
        'enabled': True,
        'scanType': 'Discovery Scan',
        'minute': '15',
        'hour': '4',
        'day': '*',
        'month': '*',
        'dayOfWeek': '*',
        'targetNetwork': '172.16.0.0/22',
    }])

    assert len(jobs) == 1
    assert jobs[0]['scanType'] == 'Discovery Scan'
    assert jobs[0]['minute'] == '15'


def test_save_and_load_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / 'scheduled_scans_settings.json'
    monkeypatch.setattr(schedule_service, 'SCHEDULE_SETTINGS_FILE', str(path))

    saved = schedule_service.save_scheduled_jobs([{
        'enabled': True,
        'scanType': 'Full TCP',
        'minute': '0',
        'hour': '2',
        'day': '*',
        'month': '*',
        'dayOfWeek': '*',
        'targetNetwork': '172.16.0.0/22',
    }])

    assert path.exists()
    loaded = schedule_service.load_scheduled_jobs()
    assert loaded[0]['scanType'] == saved[0]['scanType']
    assert loaded[0]['enabled'] is True


def test_hunter_timers_list_mocked():
    def fake_run(args, timeout=15):
        if args[0] == 'is-active':
            return 0, 'active', ''
        if args[0] == 'is-enabled':
            return 0, 'enabled', ''
        if args[0] == 'show':
            return 0, 'ActiveState=active\nUnitFileState=enabled\nNextElapseUSecRealtime=n/a\n', ''
        return 0, '', ''

    with patch.object(hunter_timers, '_run_systemctl', side_effect=fake_run), \
            patch.object(hunter_timers, '_find_unit_file', return_value=None):
        timers = hunter_timers.list_timers()

    assert len(timers) == 3
    assert timers[0]['name'] == 'lab_inventory'
    assert timers[0]['active'] is True
    assert timers[0]['enabled'] is True


def test_hunter_timer_patch_enable():
    with patch.object(hunter_timers, '_run_systemctl', return_value=(0, '', '')), \
            patch.object(hunter_timers, 'get_timer_status', return_value={'name': 'lab_inventory', 'enabled': True}):
        result = hunter_timers.patch_timer('lab_inventory', {'enabled': True})

    assert result['status'] == 'success'


def test_hunter_timer_unknown():
    result = hunter_timers.patch_timer('nope', {'enabled': True})
    assert result['status'] == 'error'


def test_register_nmap_jobs_works_with_real_persistent_scheduler(tmp_path):
    """The nmap job wrapper is a closure; the pickling SQLAlchemy default jobstore
    rejected it, so no schedule ever registered (nextRunTime null). Use a real
    scheduler configured like init_scheduler, not a fake that skips serialization."""
    from flask import Flask
    from src.config import scheduler as scheduler_config

    scheduler = scheduler_config.init_scheduler(jobs_db_path=str(tmp_path / "jobs.sqlite"))
    try:
        app = Flask(__name__)
        app.extensions["scan_runtime"] = object()
        jobs = schedule_service.migrate_legacy_settings([{
            "id": "nightly", "enabled": True, "scanType": "Full TCP",
            "targetNetwork": "172.16.0.0/22", "minute": "0", "hour": "3",
        }])
        assert schedule_service.register_nmap_jobs(scheduler, app, None, jobs) == 1
        enriched = schedule_service.enrich_jobs_with_next_run(scheduler, jobs)
        assert enriched[0]["nextRunTime"] is not None
        assert "T03:00:00" in enriched[0]["nextRunTime"]

        # Re-registering (the POST route, or a restart's hydrate) replaces, not duplicates.
        assert schedule_service.register_nmap_jobs(scheduler, app, None, jobs) == 1
        assert [j.id for j in scheduler.get_jobs() if j.id.startswith("scheduled_scan_")] == ["scheduled_scan_nightly"]
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.parametrize('zone', ['America/Denver', 'Asia/Tokyo'])
def test_scheduled_scan_hour_follows_the_scheduler_timezone(zone):
    """An hour in the schedule means that hour in the scheduler's zone.

    A hand-built CronTrigger does not inherit the scheduler's timezone — APScheduler
    falls back to the host's local zone — so on the UTC backend host the nightly
    "3" fired at 03:00 UTC, 8pm Mountain. Two zones are checked because the host
    running the tests can only be one of them, so the old behaviour fails here on
    any machine.
    """
    from apscheduler.jobstores.memory import MemoryJobStore
    from apscheduler.schedulers.background import BackgroundScheduler
    from flask import Flask

    scheduler = BackgroundScheduler(jobstores={'memory': MemoryJobStore()}, timezone=zone)
    scheduler.start()
    try:
        app = Flask(__name__)
        app.extensions['scan_runtime'] = object()
        assert schedule_service.register_nmap_jobs(scheduler, app, None, [{
            'id': 'nightly', 'enabled': True, 'scanType': 'Full TCP',
            'targetNetwork': '172.16.0.0/22', 'minute': '0', 'hour': '3',
            'day': '*', 'month': '*', 'dayOfWeek': '*',
        }]) == 1

        job = scheduler.get_job('scheduled_scan_nightly')
        assert str(job.trigger.timezone) == zone
    finally:
        scheduler.shutdown(wait=False)


def test_nightly_three_am_is_mountain_and_follows_dst():
    """3am Mountain is 10:00 UTC in winter and 09:00 UTC under DST."""
    from flask import Flask
    from src.config import scheduler as scheduler_config

    scheduler = scheduler_config.init_scheduler(jobs_db_path=':memory:')
    try:
        app = Flask(__name__)
        app.extensions['scan_runtime'] = object()
        schedule_service.register_nmap_jobs(scheduler, app, None, [{
            'id': 'nightly', 'enabled': True, 'scanType': 'Full TCP',
            'targetNetwork': '172.16.0.0/22', 'minute': '0', 'hour': '3',
            'day': '*', 'month': '*', 'dayOfWeek': '*',
        }])
        trigger = scheduler.get_job('scheduled_scan_nightly').trigger

        mountain = ZoneInfo('America/Denver')
        winter = trigger.get_next_fire_time(
            None, datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc))
        summer = trigger.get_next_fire_time(
            None, datetime(2027, 7, 15, 12, 0, tzinfo=timezone.utc))

        assert winter.astimezone(timezone.utc).hour == 10
        assert summer.astimezone(timezone.utc).hour == 9
        assert winter.astimezone(mountain).hour == 3
        assert summer.astimezone(mountain).hour == 3
    finally:
        scheduler.shutdown(wait=False)
