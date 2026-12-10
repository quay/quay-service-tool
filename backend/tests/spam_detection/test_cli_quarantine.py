import spam_detection_cli as cli


def _record(record_uuid, namespace, description):
    return {
        "uuid": record_uuid,
        "namespace_name": namespace,
        "repository_name": f"repo-{record_uuid}",
        "original_description": description,
        "classifier_score": 0.99,
    }


def test_quarantine_flagged_skips_protected_and_oversized(monkeypatch):
    records = [
        _record("protected", "ProtectedNS", "ok"),
        _record("long", "user", "x" * 11),
        _record("ok", "user", "ok"),
        _record("fail", "user", "ok"),
    ]
    seen = {}
    quarantined = []

    def fake_list(config, min_score=None):
        seen["min_score"] = min_score
        return records

    def fake_quarantine(config, record_uuid, operator=None):
        if record_uuid == "fail":
            raise RuntimeError("boom")
        quarantined.append((record_uuid, operator))

    monkeypatch.setattr(cli.store, "list_flagged_records", fake_list)
    monkeypatch.setattr(cli.remediation, "quarantine", fake_quarantine)

    config = {
        "authentication": {"protected_namespaces": ["ProtectedNS"]},
        "SPAM_DETECTION_MAX_TRAINING_TEXT_LENGTH": 10,
    }
    summary = cli.quarantine_flagged(config, min_score=0.98, sleep_seconds=0)

    assert seen["min_score"] == 0.98
    assert summary["considered"] == 4
    assert summary["quarantined"] == 1
    assert summary["skipped_protected"] == 1
    assert summary["skipped_too_long"] == 1
    assert summary["failed"] == 1
    assert [failure["uuid"] for failure in summary["failures"]] == ["fail"]
    assert quarantined == [("ok", cli.AUTO_QUARANTINE_OPERATOR)]


def test_quarantine_flagged_dry_run_does_not_write(monkeypatch):
    monkeypatch.setattr(
        cli.store,
        "list_flagged_records",
        lambda config, min_score=None: [_record("ok", "user", "short")],
    )

    def fail_quarantine(config, record_uuid, operator=None):
        raise AssertionError("quarantine must not be called in dry-run mode")

    monkeypatch.setattr(cli.remediation, "quarantine", fail_quarantine)

    summary = cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=0, dry_run=True)

    assert summary["dry_run"] is True
    assert summary["considered"] == 1
    assert summary["quarantined"] == 0


def test_quarantine_flagged_respects_limit(monkeypatch):
    records = [_record(str(index), "user", "short") for index in range(5)]
    quarantined = []

    monkeypatch.setattr(
        cli.store, "list_flagged_records", lambda config, min_score=None: records
    )
    monkeypatch.setattr(
        cli.remediation,
        "quarantine",
        lambda config, record_uuid, operator=None: quarantined.append(record_uuid),
    )

    summary = cli.quarantine_flagged({}, min_score=0.98, sleep_seconds=0, limit=2)

    assert summary["considered"] == 2
    assert summary["quarantined"] == 2
    assert quarantined == ["0", "1"]
