import pytest

import spam_detection_cli as cli


def _record(record_uuid, namespace):
    return {
        "uuid": record_uuid,
        "namespace_name": namespace,
        "repository_name": f"repo-{record_uuid}",
        "classifier_score": 0.99,
    }


def test_quarantine_flagged_skips_protected_and_ineligible(monkeypatch):
    records = [
        _record("protected", "ProtectedNS"),
        _record("skip", "user"),
        _record("ok", "user"),
        _record("fail", "user"),
    ]
    seen = {}
    quarantined = []

    def fake_list(config, min_score=None, limit=None):
        seen["min_score"] = min_score
        seen["limit"] = limit
        return records

    def fake_quarantine(config, record_uuid, operator=None):
        if record_uuid == "skip":
            raise cli.remediation.QuarantineSkip(
                "application_repository", "application repositories cannot be quarantined"
            )
        if record_uuid == "fail":
            raise RuntimeError("boom")
        quarantined.append((record_uuid, operator))

    monkeypatch.setattr(cli.store, "list_flagged_records", fake_list)
    monkeypatch.setattr(cli.remediation, "quarantine", fake_quarantine)

    config = {"authentication": {"protected_namespaces": ["ProtectedNS"]}}
    summary = cli.quarantine_flagged(config, min_score=0.98, sleep_seconds=0)

    assert seen["min_score"] == 0.98
    assert seen["limit"] is None
    assert summary["considered"] == 4
    assert summary["quarantined"] == 1
    assert summary["skipped_protected"] == 1
    assert summary["skipped_ineligible"] == 1
    assert summary["skip_reasons"] == {"application_repository": 1}
    assert summary["failed"] == 1
    assert [failure["uuid"] for failure in summary["failures"]] == ["fail"]
    assert quarantined == [("ok", cli.AUTO_QUARANTINE_OPERATOR)]


def test_quarantine_flagged_dry_run_does_not_write(monkeypatch):
    monkeypatch.setattr(
        cli.store,
        "list_flagged_records",
        lambda config, min_score=None, limit=None: [_record("ok", "user")],
    )

    def fail_quarantine(config, record_uuid, operator=None):
        raise AssertionError("quarantine must not be called in dry-run mode")

    monkeypatch.setattr(cli.remediation, "quarantine", fail_quarantine)

    summary = cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=0, dry_run=True)

    assert summary["dry_run"] is True
    assert summary["considered"] == 1
    assert summary["quarantined"] == 0


def test_quarantine_flagged_passes_limit_to_store(monkeypatch):
    records = [_record(str(index), "user") for index in range(5)]
    seen = {}
    quarantined = []

    def fake_list(config, min_score=None, limit=None):
        seen["limit"] = limit
        return records[:limit] if limit is not None else records

    monkeypatch.setattr(cli.store, "list_flagged_records", fake_list)
    monkeypatch.setattr(
        cli.remediation,
        "quarantine",
        lambda config, record_uuid, operator=None: quarantined.append(record_uuid),
    )

    summary = cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=0, limit=2)

    assert seen["limit"] == 2
    assert summary["considered"] == 2
    assert summary["quarantined"] == 2
    assert quarantined == ["0", "1"]


def test_quarantine_flagged_zero_limit_quarantines_nothing(monkeypatch):
    seen = {}
    quarantined = []

    def fake_list(config, min_score=None, limit=None):
        seen["limit"] = limit
        return []

    monkeypatch.setattr(cli.store, "list_flagged_records", fake_list)
    monkeypatch.setattr(
        cli.remediation,
        "quarantine",
        lambda config, record_uuid, operator=None: quarantined.append(record_uuid),
    )

    summary = cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=0, limit=0)

    assert seen["limit"] == 0
    assert summary["considered"] == 0
    assert summary["quarantined"] == 0
    assert quarantined == []


def test_quarantine_flagged_rejects_negative_sleep():
    with pytest.raises(ValueError):
        cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=-1)


def test_quarantine_flagged_sleeps_only_after_writes(monkeypatch):
    records = [_record(str(index), "user") for index in range(4)]
    sleeps = []

    def fake_quarantine(config, record_uuid, operator=None):
        if record_uuid == "1":
            raise cli.remediation.QuarantineSkip("not_flagged", "no longer flagged")

    monkeypatch.setattr(
        cli.store,
        "list_flagged_records",
        lambda config, min_score=None, limit=None: records,
    )
    monkeypatch.setattr(cli.remediation, "quarantine", fake_quarantine)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: sleeps.append(seconds))

    summary = cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=5)

    assert summary["quarantined"] == 3
    assert summary["skipped_ineligible"] == 1
    assert sleeps == [5, 5]
