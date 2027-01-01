import argparse
import json
import logging
import os
import time

import yaml

from spam_detection import (
    DEFAULT_QUARANTINE_DESCRIPTION,
    artifact_storage,
    classifier,
    remediation,
    scanner,
    store,
    training_import,
)
from spam_detection.database import check_state_db, initialize_state_db
from spam_detection.config import apply_environment as apply_spam_detection_environment
from spam_detection.quay_db import check_connection


def load_config():
    config_path = os.environ.get("CONFIG_PATH", "config")
    with open(os.path.join(config_path, "config.yaml"), encoding="utf-8") as config_file:
        config = yaml.load(config_file, Loader=yaml.FullLoader)
    apply_spam_detection_environment(config)
    config.setdefault("SPAM_DETECTION_MAX_ARTIFACT_BYTES", classifier.DEFAULT_MAX_ARTIFACT_BYTES)
    config.setdefault("SPAM_DETECTION_BATCH_SIZE", 200)
    config.setdefault("SPAM_DETECTION_SLEEP_BETWEEN_BATCHES", 0.5)
    config.setdefault("SPAM_DETECTION_SCAN_DRY_RUN", True)
    config.setdefault("SPAM_DETECTION_MAX_REPOS", 0)
    config.setdefault("SPAM_DETECTION_API_SCAN_LIMIT", 10000)
    config.setdefault("SPAM_DETECTION_MAX_TRAINING_TEXT_LENGTH", 10000)
    config.setdefault("SPAM_DETECTION_MIN_SPAM_EXAMPLES", classifier.DEFAULT_MIN_SPAM_EXAMPLES)
    config.setdefault("SPAM_DETECTION_MIN_HAM_EXAMPLES", classifier.DEFAULT_MIN_HAM_EXAMPLES)
    config.setdefault("SPAM_DETECTION_INCLUDE_PRIVATE", False)
    config.setdefault(
        "SPAM_DETECTION_QUARANTINE_DESCRIPTION",
        DEFAULT_QUARANTINE_DESCRIPTION,
    )
    return config


DEFAULT_AUTO_QUARANTINE_MIN_SCORE = 0.98
DEFAULT_AUTO_QUARANTINE_SLEEP_SECONDS = 0.2
AUTO_QUARANTINE_OPERATOR = "scheduled-scan"

logger = logging.getLogger("spam_detection_cli")


def print_json(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


def _protected_namespaces(config):
    return {
        namespace.lower()
        for namespace in config.get("authentication", {}).get("protected_namespaces", [])
    }


def quarantine_flagged(config, min_score, sleep_seconds, limit=None, dry_run=False):
    """Quarantine flagged records at or above ``min_score``.

    Protected namespaces and records that ``remediation.quarantine`` reports as
    ineligible (application repositories, non-empty repositories, concurrent
    review changes, oversized training feedback) are skipped and left in the
    review queue. Unexpected errors are reported in the summary and fail the
    run; skips do not.
    """
    if sleep_seconds < 0:
        raise ValueError("sleep_seconds must be zero or greater")
    protected = _protected_namespaces(config)
    records = store.list_flagged_records(config, min_score=min_score, limit=limit)

    summary = {
        "min_score": float(min_score),
        "considered": len(records),
        "quarantined": 0,
        "skipped_protected": 0,
        "skipped_ineligible": 0,
        "skip_reasons": {},
        "failed": 0,
        "failures": [],
    }
    if dry_run:
        summary["dry_run"] = True
        logger.warning(
            "Scan policy has dry-run enabled; no repositories will be quarantined. "
            "Set scan_dry_run=false in the spam policy to enable quarantine."
        )
        return summary

    for index, record in enumerate(records, 1):
        namespace = record.get("namespace_name") or ""
        repository = record.get("repository_name")
        if namespace.lower() in protected:
            summary["skipped_protected"] += 1
            logger.info(
                "Skipping protected namespace record %s/%s (%s)",
                namespace,
                repository,
                record["uuid"],
            )
            continue
        quarantined_now = False
        try:
            remediation.quarantine(config, record["uuid"], operator=AUTO_QUARANTINE_OPERATOR)
            summary["quarantined"] += 1
            quarantined_now = True
        except remediation.QuarantineSkip as exc:
            summary["skipped_ineligible"] += 1
            summary["skip_reasons"][exc.reason] = (
                summary["skip_reasons"].get(exc.reason, 0) + 1
            )
            logger.info(
                "Skipping ineligible record %s/%s (%s): %s (%s)",
                namespace,
                repository,
                record["uuid"],
                exc.reason,
                exc,
            )
        except Exception as exc:
            summary["failed"] += 1
            summary["failures"].append(
                {
                    "uuid": record["uuid"],
                    "namespace": namespace,
                    "repository": repository,
                    "error": str(exc),
                }
            )
            logger.error(
                "Quarantine failed for %s/%s (%s): %s",
                namespace,
                repository,
                record["uuid"],
                exc,
            )
        if index % 50 == 0:
            logger.info("Auto-quarantine progress %s/%s: %s", index, len(records), summary)
        if quarantined_now and index < len(records):
            time.sleep(sleep_seconds)
    return summary


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Quay spam detection service-tool CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init-state-db")
    subparsers.add_parser("healthcheck")

    create_classifier = subparsers.add_parser("create-classifier")
    create_classifier.add_argument("--name", required=True)
    create_classifier.add_argument("--enabled", action="store_true")

    import_artifact = subparsers.add_parser("import-artifact")
    import_artifact.add_argument("--name", required=True)
    import_artifact.add_argument("--path", required=True)
    import_artifact.add_argument("--enabled", action="store_true")

    import_csv = subparsers.add_parser("import-csv")
    import_csv.add_argument("--classifier", required=True)
    import_csv.add_argument("--path", required=True)
    import_csv.add_argument("--source", default="seed_import")

    train = subparsers.add_parser("train")
    train.add_argument("--classifier", required=True)
    train.add_argument("--artifact-version")

    export_artifact = subparsers.add_parser("export-artifact")
    export_artifact.add_argument("--classifier", required=True)
    export_artifact.add_argument("--artifact-version")
    export_artifact.add_argument(
        "--output-path",
        help="Optional exact artifact file path for build jobs that copy the classifier into the Quay image.",
    )

    materialize_promoted = subparsers.add_parser("materialize-promoted-artifact")
    materialize_promoted.add_argument(
        "--output-path",
        required=True,
        help="Exact build output path for the promoted classifier and its .sha256 sidecar.",
    )

    scan = subparsers.add_parser("scan")
    scan.add_argument("--source", default="cli")
    scan.add_argument("--dry-run", action="store_true")
    scan.add_argument("--enforce", action="store_true")
    scan.add_argument("--max-repos", type=int)
    scan.add_argument(
        "--quarantine",
        action="store_true",
        help="Quarantine flagged records at or above --min-score after the scan.",
    )
    scan.add_argument(
        "--min-score",
        type=float,
        default=DEFAULT_AUTO_QUARANTINE_MIN_SCORE,
        help=(
            "Minimum classifier score for automatic quarantine "
            f"(default: {DEFAULT_AUTO_QUARANTINE_MIN_SCORE})."
        ),
    )
    scan.add_argument(
        "--quarantine-sleep",
        type=float,
        default=DEFAULT_AUTO_QUARANTINE_SLEEP_SECONDS,
        help=(
            "Seconds to sleep between quarantine writes "
            f"(default: {DEFAULT_AUTO_QUARANTINE_SLEEP_SECONDS})."
        ),
    )
    scan.add_argument(
        "--quarantine-limit",
        type=int,
        help="Optional maximum number of flagged records to process.",
    )

    args = parser.parse_args()
    config = load_config()

    if args.command == "init-state-db":
        initialize_state_db(config)
        check_state_db(config)
        print_json({"status": "ok"})
        return

    if args.command == "healthcheck":
        check_state_db(config)
        artifact_storage.artifact_storage_healthcheck(config)
        check_connection(config.get("SPAM_DETECTION_READONLY_DB_URI"), read_only=True)
        check_connection(config.get("SPAM_DETECTION_WRITE_DB_URI"))
        print_json({"status": "ok"})
        return

    if args.command == "create-classifier":
        created = store.create_classifier(
            config,
            {"name": args.name, "enabled": args.enabled},
            operator="cli",
        )
        print_json({"classifier": created})
        return

    if args.command == "import-csv":
        result = training_import.import_csv(
            config,
            args.classifier,
            args.path,
            source=args.source,
            operator="cli",
        )
        print_json(result)
        return

    if args.command == "import-artifact":
        with open(args.path, "rb") as artifact_file:
            imported, created = classifier.import_classifier_artifact(
                config,
                args.name,
                artifact_file.read(),
                enabled=args.enabled,
                operator="cli",
            )
        print_json({"classifier": imported, "created": created})
        return

    if args.command == "train":
        updated = classifier.train_classifier(
            config,
            args.classifier,
            artifact_version=args.artifact_version,
        )
        print_json({"classifier": updated})
        return

    if args.command == "export-artifact":
        updated = classifier.export_artifact(
            config,
            args.classifier,
            artifact_version=args.artifact_version,
            output_path=args.output_path,
        )
        print_json({"classifier": updated})
        return

    if args.command == "materialize-promoted-artifact":
        materialized = classifier.materialize_promoted_artifact(config, args.output_path)
        print_json({"artifact": materialized})
        return

    if args.command == "scan":
        if not 0 <= args.min_score <= 1:
            parser.error("--min-score must be between 0 and 1")
        if args.quarantine_sleep < 0:
            parser.error("--quarantine-sleep must be zero or greater")
        if args.quarantine_limit is not None and args.quarantine_limit < 0:
            parser.error("--quarantine-limit must be zero or greater")
        dry_run = True if args.dry_run else None
        if args.enforce:
            dry_run = False
        try:
            run = scanner.run_scan(
                config,
                source=args.source,
                dry_run=dry_run,
                max_repos=args.max_repos,
                operator="cli",
            )
        except store.ScanAlreadyRunning as exc:
            logger.warning("Skipping scan started at %s: %s", args.source, exc)
            print_json(
                {
                    "status": "skipped",
                    "reason": "scan_already_running",
                    "source": args.source,
                    "message": str(exc),
                }
            )
            return
        result = {"run": run}
        if args.quarantine:
            result["quarantine"] = quarantine_flagged(
                config,
                min_score=args.min_score,
                sleep_seconds=args.quarantine_sleep,
                limit=args.quarantine_limit,
                dry_run=bool(run.get("dry_run")),
            )
        print_json(result)
        if result.get("quarantine", {}).get("failed"):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
