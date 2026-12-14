from . import DEFAULT_QUARANTINE_DESCRIPTION, quay_db, scanner, store


class RemediationError(Exception):
    pass


class QuarantineSkip(RemediationError):
    """An expected condition that makes a record ineligible for quarantine.

    Callers that process records in batches (the scheduled CLI) treat these as
    skips rather than failures, since retrying cannot succeed without a human
    or an external state change.
    """

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def inspect_false_negative(config, namespace_name, repository_name):
    try:
        return scanner.inspect_repository(config, namespace_name, repository_name)
    except (ValueError, scanner.ScanError) as exc:
        raise RemediationError(str(exc)) from exc


def add_false_negative(config, namespace_name, repository_name, reason=None, operator=None):
    reason = (reason or "").strip()
    if not reason:
        raise RemediationError("reason is required")
    if len(reason) > 1000:
        raise RemediationError("reason must be 1000 characters or fewer")

    inspection = inspect_false_negative(config, namespace_name, repository_name)
    if inspection.get("state") != 0:
        raise RemediationError("repository is not active")
    failed_filters = [
        name
        for name, result in inspection["hard_filter_results"].items()
        if not result.get("matched")
    ]
    if failed_filters:
        raise RemediationError(
            f"repository failed required eligibility checks: {', '.join(failed_filters)}"
        )
    try:
        return store.create_manual_flagged_record(
            config,
            inspection,
            reason,
            operator=operator,
        )
    except ValueError as exc:
        raise RemediationError(str(exc)) from exc


def _terminal_fields(config, record, description):
    return {
        "terminal_classifier_snapshot_json": (
            store.active_classifier_snapshot(config)
            or record.get("classifier_snapshot_json")
            or {}
        ),
        "terminal_description_fingerprint": store.description_fingerprint(description),
    }


def quarantine(config, record_uuid, operator=None):
    record = store.get_quarantine_record(config, record_uuid)
    if not record:
        raise QuarantineSkip("record_not_found", "quarantine record not found")
    if record["status"] != "flagged":
        raise QuarantineSkip("not_flagged", "only flagged records can be quarantined")

    policy = store.get_policy(config)
    quarantine_description = (
        record.get("quarantine_description")
        or policy.get("quarantine_description")
        or DEFAULT_QUARANTINE_DESCRIPTION
    )

    with quay_db.write_db(config) as db:
        with db.atomic():
            repository = quay_db.fetch_repository_for_remediation(db, record["repository_id"])
            if not repository:
                raise QuarantineSkip("repository_not_found", "repository row was not found")
            if repository.get("kind_id") != quay_db.IMAGE_REPOSITORY_KIND_ID:
                raise QuarantineSkip(
                    "application_repository",
                    "application repositories cannot be quarantined",
                )
            if not repository["is_empty"]:
                raise QuarantineSkip(
                    "repository_not_empty",
                    "only empty repositories can be quarantined",
                )
            current_description = repository["description"]
            original_description = record.get("original_description") or ""
            needs_update = current_description != quarantine_description
            if needs_update:
                original_description = current_description
            try:
                store.validate_training_feedback(config, original_description)
            except ValueError as exc:
                raise QuarantineSkip("training_feedback_invalid", str(exc)) from exc
            if needs_update:
                store.update_quarantine_fields(
                    config,
                    record["id"],
                    {
                        "original_description": original_description,
                        "quarantine_description": quarantine_description,
                    },
                )
                updated = quay_db.update_repository_description_if_current(
                    db,
                    record["repository_id"],
                    quarantine_description,
                    current_description,
                )
                if updated != 1:
                    raise QuarantineSkip(
                        "description_changed",
                        "repository description changed during quarantine; refresh and retry",
                    )

    return store.update_quarantine_record(
        config,
        record["id"],
        {
            "status": "quarantined",
            "original_description": original_description,
            "quarantine_description": quarantine_description,
        },
        "quarantine",
        operator=operator,
        details={"repository_id": record["repository_id"]},
        training_feedback={"label": "spam", "text": original_description},
    )


def restore(config, record_uuid, operator=None):
    record = store.get_quarantine_record(config, record_uuid)
    if not record:
        raise RemediationError("quarantine record not found")
    if record["status"] != "quarantined":
        raise RemediationError("only quarantined records can be restored")

    with quay_db.write_db(config) as db:
        with db.atomic():
            current_description, found = quay_db.fetch_repository_description(db, record["repository_id"])
            if not found:
                raise RemediationError("repository row was not found")
            original_description = record.get("original_description")
            quarantine_description = record.get("quarantine_description")
            if current_description == original_description:
                pass
            elif current_description == quarantine_description:
                updated = quay_db.update_repository_description_if_current(
                    db,
                    record["repository_id"],
                    original_description,
                    current_description,
                )
                if updated != 1:
                    raise RemediationError("repository description changed during restore; refresh and retry")
            else:
                raise RemediationError("repository description no longer matches quarantine text; refresh and retry")

    fields = {"status": "restored"}
    fields.update(_terminal_fields(config, record, original_description))
    return store.update_quarantine_record(
        config,
        record["id"],
        fields,
        "restore",
        operator=operator,
        details={"repository_id": record["repository_id"]},
        training_feedback={"label": "ham", "text": original_description},
    )


def reopen(config, record_uuid, reason=None, operator=None):
    record = store.get_quarantine_record(config, record_uuid)
    if not record:
        raise RemediationError("quarantine record not found")
    if record["status"] not in ("restored", "dismissed"):
        raise RemediationError("only restored or dismissed records can be reopened")
    reason = (reason or "").strip()
    if not reason:
        raise RemediationError("reason is required")
    if len(reason) > 1000:
        raise RemediationError("reason must be 1000 characters or fewer")

    with quay_db.readonly_db(config) as db:
        repository = quay_db.fetch_repository_for_remediation(db, record["repository_id"])
    if not repository:
        raise RemediationError("repository row was not found")
    if repository["state"] != 0:
        raise RemediationError("repository is not active")
    if not repository["is_empty"]:
        raise RemediationError("only empty repositories can be reopened")

    repository_description = repository["description"]
    reviewed_description = (
        record.get("original_description")
        if repository_description == record.get("quarantine_description")
        else repository_description
    )
    fields = {
        "status": "flagged",
        "original_description": reviewed_description,
        "description_fingerprint": store.description_fingerprint(reviewed_description),
        "classifier_snapshot_json": (
            store.active_classifier_snapshot(config)
            or record.get("classifier_snapshot_json")
            or {}
        ),
        "terminal_classifier_snapshot_json": None,
        "terminal_description_fingerprint": None,
    }
    try:
        return store.reopen_terminal_record(
            config,
            record["id"],
            fields,
            operator,
            reason,
        )
    except ValueError as exc:
        raise RemediationError(str(exc)) from exc


def classify(config, record_uuid, label, operator=None):
    record = store.get_quarantine_record(config, record_uuid)
    if not record:
        raise RemediationError("quarantine record not found")
    try:
        return store.classify_quarantine_record(config, record["id"], label, operator)
    except ValueError as exc:
        raise RemediationError(str(exc)) from exc


def dismiss(config, record_uuid, operator=None):
    record = store.get_quarantine_record(config, record_uuid)
    if not record:
        raise RemediationError("quarantine record not found")
    if record["status"] not in ("flagged", "quarantined"):
        raise RemediationError("only flagged or quarantined records can be dismissed")
    with quay_db.readonly_db(config) as db:
        current_description, found = quay_db.fetch_repository_description(db, record["repository_id"])
        if not found:
            raise RemediationError("repository row was not found")
    reviewed_description = (
        record.get("original_description")
        if record["status"] == "quarantined"
        else current_description
    )
    fields = {"status": "dismissed"}
    fields.update(_terminal_fields(config, record, current_description))
    return store.update_quarantine_record(
        config,
        record["id"],
        fields,
        "dismiss",
        operator=operator,
        details={"repository_id": record["repository_id"]},
        training_feedback={"label": "ham", "text": reviewed_description},
    )


def redact(config, record_uuid, redacted_description=None, operator=None):
    record = store.get_quarantine_record(config, record_uuid)
    if not record:
        raise RemediationError("quarantine record not found")
    if record["status"] != "quarantined":
        raise RemediationError("only quarantined records can be redacted")
    if redacted_description is None:
        raise RemediationError("redacted_description is required")

    with quay_db.write_db(config) as db:
        with db.atomic():
            current_description, found = quay_db.fetch_repository_description(db, record["repository_id"])
            if not found:
                raise RemediationError("repository row was not found")
            quarantine_description = record.get("quarantine_description")
            if current_description == redacted_description:
                pass
            elif current_description == quarantine_description:
                updated = quay_db.update_repository_description_if_current(
                    db,
                    record["repository_id"],
                    redacted_description,
                    current_description,
                )
                if updated != 1:
                    raise RemediationError("repository description changed during redaction; refresh and retry")
            else:
                raise RemediationError("repository description no longer matches quarantine text; refresh and retry")

    fields = {"status": "redacted", "redacted_description": redacted_description}
    fields.update(_terminal_fields(config, record, redacted_description))
    return store.update_quarantine_record(
        config,
        record["id"],
        fields,
        "redact",
        operator=operator,
        details={"repository_id": record["repository_id"]},
        training_feedback={"label": "spam", "text": record.get("original_description")},
    )
