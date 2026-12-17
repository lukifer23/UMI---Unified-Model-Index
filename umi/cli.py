from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from analysis.claims import calibrate_release_claims
from analysis.compare import common_capability_comparison
from analysis.correlations import benchmark_correlations
from analysis.gaps import pilot_gap_report
from analysis.pareto_metrics import pareto_dimensions
from analysis.pilot_sensitivity import analyze_pilot_sensitivity
from analysis.rankings import rank_results
from analysis.references import reference_observations
from analysis.sensitivity import analyze_sensitivity
from analysis.uncertainty import source_bound_capability_sensitivity
from analysis.value_sensitivity import analyze_value_sensitivity
from umi.adapters import (
    adapt_aa_facts,
    adapt_aa_gdpval_facts,
    adapt_aa_lcr_facts,
    adapt_aa_omniscience_facts,
    adapt_aa_tau3_facts,
    adapt_aa_terminalbench_facts,
    adapt_arena_json,
    adapt_cursorbench_facts,
    adapt_deepswe_facts,
    adapt_epoch_benchmarks_zip,
    adapt_epoch_csv,
    adapt_lab_release_facts,
)
from umi.attempt_ledger import aggregate_attempt_ledger, load_attempt_ledger
from umi.bundle import (
    build_acceptance_manifest,
    load_scoring_bundle,
    validate_scoring_bundle,
)
from umi.certificate import build_comparison_certificate
from umi.config import load_project_config
from umi.controlled_eval import load_run_manifest, load_task_pack, operational_preflight
from umi.loading import load_dataset, load_model_crosswalk, load_source_registry
from umi.scoring import score_bundle, score_dataset
from umi.source_policy import (
    overlap_report,
    source_readiness_matrix,
    validate_crosswalk,
    validate_overlap,
)
from umi.validation import DataValidationError, validate_dataset, validate_source_registry


def _primitive(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _primitive(value.model_dump(mode="json"))
    if is_dataclass(value) and not isinstance(value, type):
        return _primitive(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _primitive(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_primitive(item) for item in value]
    return value


def _flatten(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    output: dict[str, Any] = {}
    for key, item in value.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if isinstance(item, dict):
            output.update(_flatten(item, full_key))
        elif isinstance(item, list):
            output[full_key] = "|".join(str(part) for part in item)
        else:
            output[full_key] = item
    return output


def _emit(payload: Any, output_format: str, output: str | None) -> None:
    primitive = _primitive(payload)
    destination = Path(output) if output else None
    if output_format == "json":
        rendered = json.dumps(primitive, indent=2, sort_keys=True, allow_nan=False) + "\n"
        if destination:
            destination.write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
        return
    rows = primitive if isinstance(primitive, list) else [primitive]
    flattened = [_flatten(row) for row in rows]
    fieldnames = sorted({key for row in flattened for key in row})
    handle = destination.open("w", newline="", encoding="utf-8") if destination else sys.stdout
    try:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(flattened)
    finally:
        if destination:
            handle.close()


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", default="data/raw")
    parser.add_argument(
        "--config-dir",
        help="Configuration directory; defaults to DATA_DIR/config when present, otherwise config",
    )
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    parser.add_argument("--output")
    parser.add_argument("--source-registry", default="data/sources/registry.yaml")
    parser.add_argument("--crosswalk", default="data/sources/v0.3/crosswalk.yaml")
    parser.add_argument(
        "--allow-unready",
        action="store_true",
        help="Development-only: score unready records provisionally; headlines remain suppressed",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="umi", description="Unified Model Index CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in (
        "validate",
        "rank",
        "estimates",
        "sensitivity",
        "value-sensitivity",
        "references",
        "correlations",
        "pareto",
        "pilot-sensitivity",
        "compare",
        "certificate",
        "uncertainty",
        "claims",
        "gaps",
    ):
        child = subparsers.add_parser(command)
        _add_common(child)
    subparsers.choices["validate"].set_defaults(source_registry=None, crosswalk=None)
    subparsers.choices["compare"].add_argument("--models", nargs="+", required=True)
    subparsers.choices["certificate"].add_argument("--models", nargs="+", required=True)
    sources = subparsers.add_parser("sources")
    source_commands = sources.add_subparsers(dest="sources_command", required=True)
    source_validate = source_commands.add_parser("validate")
    _add_common(source_validate)
    source_validate.add_argument(
        "--strict",
        action="store_true",
        help="Validate the complete audit package, including diagnostic evidence",
    )

    ingest = subparsers.add_parser("ingest")
    ingest.add_argument(
        "--source",
        required=True,
        choices=(
            "aa",
            "aa-hle",
            "aa-gdpval",
            "aa-lcr",
            "aa-omniscience",
            "aa-terminalbench",
            "aa-tau3",
            "cursorbench",
            "epoch",
            "epoch-benchmarks",
            "arena-agent",
            "arena-text",
            "deepswe",
            "lab-anthropic",
            "lab-openai",
            "lab-kimi",
            "lab-zai",
        ),
    )
    ingest.add_argument("--artifact")
    ingest.add_argument("--crosswalk", default="data/sources/v0.3/crosswalk.yaml")
    ingest.add_argument("--format", choices=("json", "csv"), default="json")
    ingest.add_argument("--output")

    crosswalk = subparsers.add_parser("crosswalk")
    crosswalk.add_argument("--data-dir", default="data/pilots/v0.3/raw")
    crosswalk.add_argument("--crosswalk", default="data/sources/v0.3/crosswalk.yaml")
    crosswalk.add_argument("--source-registry", default="data/sources/registry.yaml")
    crosswalk.add_argument("--format", choices=("json", "csv"), default="json")
    crosswalk.add_argument("--output")

    overlap = subparsers.add_parser("overlap")
    overlap.add_argument("--config-dir", default="config")
    overlap.add_argument("--format", choices=("json", "csv"), default="json")
    overlap.add_argument("--output")
    bundle = subparsers.add_parser("bundle")
    bundle_commands = bundle.add_subparsers(dest="bundle_command", required=True)
    bundle_validate = bundle_commands.add_parser("validate")
    _add_common(bundle_validate)
    attempts = subparsers.add_parser("attempts")
    attempt_commands = attempts.add_subparsers(dest="attempts_command", required=True)
    attempt_aggregate = attempt_commands.add_parser("aggregate")
    attempt_aggregate.add_argument("--ledger", required=True)
    attempt_aggregate.add_argument("--format", choices=("json", "csv"), default="json")
    attempt_aggregate.add_argument("--output")
    operational = subparsers.add_parser("operational")
    operational_commands = operational.add_subparsers(dest="operational_command", required=True)
    operational_preflight_parser = operational_commands.add_parser("preflight")
    operational_preflight_parser.add_argument("--task-pack", required=True)
    operational_preflight_parser.add_argument("--run-manifest", required=True)
    operational_preflight_parser.add_argument("--format", choices=("json", "csv"), default="json")
    operational_preflight_parser.add_argument("--output")
    edition = subparsers.add_parser("edition")
    edition.add_argument("--edition", required=True, choices=("v0.3", "v0.4", "v0.5", "v0.6"))
    edition.add_argument("--bundle-dir")
    edition_commands = edition.add_subparsers(dest="edition_command", required=True)
    edition_commands.add_parser("validate")
    edition_commands.add_parser("score")
    edition_commands.add_parser("build")
    edition_dashboard = edition_commands.add_parser("dashboard")
    edition_dashboard.add_argument("--output-dir")
    edition_commands.add_parser("audit")
    edition_commands.add_parser("certificate")
    for command_name in (
        "candidates",
        "freeze",
        "blockers",
        "sensitivity",
        "ablation",
        "stability",
        "bundle",
        "scales",
    ):
        command_parser = edition_commands.add_parser(command_name)
        command_parser.add_argument("--output-dir")
    edition_uncertainty = edition_commands.add_parser("uncertainty")
    edition_uncertainty.add_argument("--draws", type=int, default=2048)
    edition_uncertainty.add_argument("--output-dir")
    edition_report = edition_commands.add_parser("report")
    edition_report.add_argument("--output-dir")
    edition_source_audit = edition_commands.add_parser("source-audit")
    edition_source_audit.add_argument("--output-dir")
    edition_rootcausebench_review = edition_commands.add_parser("rootcausebench-review")
    edition_rootcausebench_review.add_argument("--output-dir")
    edition_score = edition_commands.choices["score"]
    edition_score.add_argument("--format", choices=("json", "csv"), default="json")
    edition_score.add_argument("--output")
    edition_score.add_argument("--output-dir")
    edition_build = edition_commands.choices["build"]
    edition_build.add_argument("--format", choices=("json", "csv"), default="json")
    edition_build.add_argument("--output")
    edition_build.add_argument("--output-dir")
    return parser


def _adapt_source(args: argparse.Namespace) -> Any:
    root = Path("data/sources/v0.3")
    crosswalk = load_model_crosswalk(args.crosswalk)
    defaults = {
        "aa": root / "aa-reviewed-facts-2026-08-14.yaml",
        "aa-hle": root / "aa-hle-reviewed-facts-2026-08-14.yaml",
        "aa-gdpval": root / "aa-gdpval-reviewed-facts-2026-08-15.yaml",
        "aa-lcr": root / "aa-lcr-reviewed-facts-2026-08-15.yaml",
        "aa-omniscience": root / "aa-omniscience-reviewed-facts-2026-08-15.yaml",
        "aa-terminalbench": root / "aa-terminalbench-reviewed-facts-2026-08-15.yaml",
        "aa-tau3": root / "aa-tau3-reviewed-facts-2026-08-15.yaml",
        "cursorbench": root / "cursorbench-reviewed-facts-2026-08-14.yaml",
        "epoch": root / "epoch-eci-benchmarks-2026-08-14.csv",
        "epoch-benchmarks": root / "epoch-benchmark-data-2026-08-14.zip",
        "arena-agent": root / "arena-agent-2026-08-14.json",
        "arena-text": root / "arena-text-style-control-2026-08-14.json",
        "deepswe": root / "deepswe-reviewed-facts-2026-08-13.yaml",
        "lab-anthropic": root / "anthropic-release-facts-2026-08-14.yaml",
        "lab-openai": root / "openai-release-facts-2026-08-14.yaml",
        "lab-kimi": root / "kimi-release-facts-2026-08-14.yaml",
        "lab-zai": root / "zai-release-facts-2026-08-14.yaml",
    }
    artifact = Path(args.artifact) if args.artifact else defaults[args.source]
    if args.source in {"aa", "aa-hle"}:
        return adapt_aa_facts(artifact, crosswalk)
    if args.source == "aa-gdpval":
        return adapt_aa_gdpval_facts(artifact, crosswalk)
    if args.source == "aa-lcr":
        return adapt_aa_lcr_facts(artifact, crosswalk)
    if args.source == "aa-omniscience":
        return adapt_aa_omniscience_facts(artifact, crosswalk)
    if args.source == "aa-terminalbench":
        return adapt_aa_terminalbench_facts(artifact, crosswalk)
    if args.source == "aa-tau3":
        return adapt_aa_tau3_facts(artifact, crosswalk)
    if args.source == "cursorbench":
        return adapt_cursorbench_facts(artifact, crosswalk)
    if args.source == "epoch":
        return adapt_epoch_csv(
            artifact,
            crosswalk,
            source_id="epoch-eci",
            artifact_id="epoch-eci-matrix-2026-08-14",
        )
    if args.source == "epoch-benchmarks":
        return adapt_epoch_benchmarks_zip(
            artifact,
            crosswalk,
            source_id="epoch-benchmarks",
            artifact_id="epoch-benchmark-data-2026-08-14",
        )
    if args.source in {"arena-agent", "arena-text"}:
        return adapt_arena_json(
            artifact,
            crosswalk,
            source_id=args.source,
            artifact_id=f"{args.source}-2026-08-14",
            upstream_revision="08dd89df7a8aa9df2ead3799f6422af4ad2e97a7",
            subset="agent" if args.source == "arena-agent" else "text_style_control",
        )
    if args.source.startswith("lab-"):
        return adapt_lab_release_facts(artifact, crosswalk)
    return adapt_deepswe_facts(artifact, crosswalk)


def run(args: argparse.Namespace) -> int:
    if args.command == "edition":
        from umi.edition import V05_ANALYSIS_SURFACES, load_public_edition_config
        from umi.feasibility import (
            validate_legacy_edition_feasibility,
            validate_public_edition_feasibility,
        )
        from umi.public import score_public_edition, write_public_artifacts

        if args.edition == "v0.3":
            legacy = load_project_config("config")
            if args.edition_command == "validate":
                from umi.feasibility import FeasibilityError

                try:
                    validate_legacy_edition_feasibility(legacy)
                except FeasibilityError as error:
                    _emit(
                        {
                            "valid": False,
                            "edition": "v0.3",
                            "legacy_policy_mode": True,
                            "error": str(error),
                        },
                        "json",
                        None,
                    )
                    return 0
                _emit({"valid": True, "edition": "v0.3"}, "json", None)
                return 0
            raise SystemExit("v0.3 edition score remains the legacy umi estimates path")
        if args.edition == "v0.6":
            from umi.v06_source_audit import validate_v06_source_audit, write_v06_source_audit

            edition_output_dir = (
                Path(args.output_dir) if getattr(args, "output_dir", None) else None
            )
            if args.edition_command == "validate":
                source_audit_report = validate_v06_source_audit()
                _emit(source_audit_report, "json", None)
                return 0 if source_audit_report["valid"] else 1
            if args.edition_command == "source-audit":
                _emit(write_v06_source_audit(edition_output_dir), "json", None)
                return 0
            if args.edition_command == "rootcausebench-review":
                from umi.rootcausebench_review import write_rootcausebench_review

                _emit(write_rootcausebench_review(edition_output_dir), "json", None)
                return 0
            if args.edition_command == "dashboard":
                from analysis.v06_source_audit_dashboard import write_v06_source_audit_dashboard

                source_audit_report = write_v06_source_audit(edition_output_dir)
                _emit(
                    write_v06_source_audit_dashboard(
                        edition_output_dir,
                        report=source_audit_report,
                    ),
                    "json",
                    None,
                )
                return 0
            raise SystemExit(
                "umi-public-v0.6 is a strict public-source audit; only validate, "
                "source-audit, rootcausebench-review, and dashboard are available"
            )
        public_config = load_public_edition_config(
            edition=args.edition, bundle_dir=getattr(args, "bundle_dir", None)
        )
        edition_output_dir = Path(args.output_dir) if getattr(args, "output_dir", None) else None
        governed_only = {
            "certificate",
            "candidates",
            "freeze",
            "blockers",
            "sensitivity",
            "uncertainty",
            "ablation",
            "stability",
            "bundle",
            "scales",
            "report",
        }
        if (
            args.edition_command in governed_only
            and public_config.release_class not in V05_ANALYSIS_SURFACES
        ):
            raise SystemExit(
                f"{public_config.edition_id} is {public_config.release_class}; "
                "the governed certificate, candidate audits, evidence freeze, "
                "blocker report, weight sensitivity, uncertainty, source "
                "ablation, and rank stability belong to umi-public-v0.5"
            )
        if args.edition_command == "validate":
            validate_public_edition_feasibility(public_config)
            _emit({"valid": True, "edition": public_config.edition_id}, "json", None)
            return 0
        if args.edition_command == "dashboard":
            from analysis.public_dashboard import write_public_dashboard

            scores_path = (
                Path("data") / "editions" / args.edition / "processed" / "model-scores.json"
            )
            scores = json.loads(scores_path.read_text(encoding="utf-8"))
            dashboard = write_public_dashboard(scores, edition_output_dir or scores_path.parent)
            _emit(dashboard, "json", None)
            return 0
        if args.edition_command == "report":
            if args.edition != "v0.5":
                raise SystemExit("the publication audit report belongs to umi-public-v0.5")
            from umi.public_audit import write_public_audit_report

            publication_report = write_public_audit_report(
                edition_output_dir,
                edition_name=args.edition,
            )
            _emit(publication_report, "json", None)
            return 0
        if args.edition_command == "audit":
            from umi.public_validate import validate_public_artifacts

            audit = validate_public_artifacts(args.edition)
            _emit(audit, "json", None)
            return 0 if audit["valid"] else 1
        if args.edition_command == "certificate":
            from umi.public_certificate import build_public_certificate

            processed = Path("data") / "editions" / args.edition / "processed"
            scores = json.loads((processed / "model-scores.json").read_text(encoding="utf-8"))
            validation = json.loads((processed / "validation.json").read_text(encoding="utf-8"))
            uncertainty = json.loads((processed / "uncertainty.json").read_text(encoding="utf-8"))
            certificate = build_public_certificate(scores, validation, uncertainty)
            _emit(certificate, "json", None)
            return 0
        if args.edition_command == "candidates":
            from umi.public_candidates import write_candidate_audits

            audits = write_candidate_audits(edition_output_dir)
            _emit(audits, "json", None)
            return 0
        if args.edition_command == "freeze":
            from umi.public_freeze import write_evidence_freeze

            _emit(write_evidence_freeze(output_dir=edition_output_dir), "json", None)
            return 0
        if args.edition_command == "blockers":
            from umi.public_governance import write_governance_artifacts

            governance = write_governance_artifacts(edition_output_dir)
            _emit(governance["blocker_report"], "json", None)
            return 0
        if args.edition_command == "sensitivity":
            from umi.public_sensitivity import write_weight_sensitivity

            _emit(write_weight_sensitivity(edition_output_dir), "json", None)
            return 0
        if args.edition_command == "uncertainty":
            from umi.public_stability import write_rank_stability_artifacts
            from umi.public_uncertainty import write_public_uncertainty

            processed = edition_output_dir or Path("data") / "editions" / args.edition / "processed"
            scores_path = (
                Path("data") / "editions" / args.edition / "processed" / "model-scores.json"
            )
            scores = json.loads(scores_path.read_text(encoding="utf-8"))
            uncertainty = write_public_uncertainty(
                payload=scores,
                output_dir=processed,
                edition_name=args.edition,
                draws=args.draws,
            )
            write_rank_stability_artifacts(
                processed,
                payload=scores,
                uncertainty=uncertainty,
                edition_name=args.edition,
            )
            _emit(uncertainty, "json", None)
            return 0
        if args.edition_command == "ablation":
            from umi.public_stability import write_rank_stability_artifacts

            processed = edition_output_dir or Path("data") / "editions" / args.edition / "processed"
            scores_path = (
                Path("data") / "editions" / args.edition / "processed" / "model-scores.json"
            )
            scores = json.loads(scores_path.read_text(encoding="utf-8"))
            pack = write_rank_stability_artifacts(
                processed,
                payload=scores,
                edition_name=args.edition,
            )
            _emit(pack["source_ablation"], "json", None)
            return 0
        if args.edition_command == "stability":
            from umi.public_stability import write_rank_stability_artifacts

            processed = edition_output_dir or Path("data") / "editions" / args.edition / "processed"
            scores_path = (
                Path("data") / "editions" / args.edition / "processed" / "model-scores.json"
            )
            scores = json.loads(scores_path.read_text(encoding="utf-8"))
            pack = write_rank_stability_artifacts(
                processed,
                payload=scores,
                edition_name=args.edition,
            )
            _emit(pack["rank_stability"], "json", None)
            return 0
        if args.edition_command == "bundle":
            from umi.public_bundle import load_public_scoring_bundle, write_public_scoring_bundle

            _emit(
                write_public_scoring_bundle(
                    load_public_scoring_bundle(edition_name=args.edition),
                    edition_output_dir,
                    edition_name=args.edition,
                ),
                "json",
                None,
            )
            return 0
        if args.edition_command == "scales":
            from umi.public_bundle import load_public_scoring_bundle
            from umi.public_scale import write_public_panels_and_scales

            _emit(
                write_public_panels_and_scales(
                    load_public_scoring_bundle(edition_name=args.edition),
                    public_config,
                    edition_output_dir,
                    edition_name=args.edition,
                ),
                "json",
                None,
            )
            return 0
        bundle_dir = getattr(args, "bundle_dir", None)
        if args.edition_command == "score":
            public_payload = score_public_edition(
                edition_name=args.edition, bundle_dir=bundle_dir
            )
        elif args.edition_command == "build":
            public_payload = write_public_artifacts(
                getattr(args, "output_dir", None),
                edition_name=args.edition,
                bundle_dir=bundle_dir,
            )
        else:
            public_payload = score_public_edition(
                edition_name=args.edition, bundle_dir=bundle_dir
            )
        _emit(public_payload, getattr(args, "format", "json"), getattr(args, "output", None))
        if public_payload.get("certified"):
            return 0
        if args.edition_command in {"score", "build"} and public_payload.get("certified") is False:
            return 0
        return 0
    if args.command == "operational":
        operational_report = operational_preflight(
            load_task_pack(args.task_pack), load_run_manifest(args.run_manifest)
        )
        _emit(operational_report, args.format, args.output)
        return 0 if operational_report["valid"] else 1
    if args.command == "attempts":
        _emit(
            aggregate_attempt_ledger(load_attempt_ledger(args.ledger)),
            args.format,
            args.output,
        )
        return 0
    if args.command == "ingest":
        _emit(_adapt_source(args), args.format, args.output)
        return 0
    if args.command == "crosswalk":
        crosswalk_policy_report = validate_crosswalk(
            load_model_crosswalk(args.crosswalk),
            load_dataset(args.data_dir),
            load_source_registry(args.source_registry),
        )
        _emit(crosswalk_policy_report, args.format, args.output)
        return 0 if crosswalk_policy_report.valid else 1
    if args.command == "overlap":
        config = load_project_config(args.config_dir)
        overlap_policy_report = validate_overlap(config.overlap)
        _emit(
            {
                "valid": overlap_policy_report.valid,
                "errors": overlap_policy_report.errors,
                **overlap_report(config),
            },
            args.format,
            args.output,
        )
        return 0 if overlap_policy_report.valid else 1

    colocated_config = Path(args.data_dir) / "config"
    config_dir = args.config_dir or (colocated_config if colocated_config.is_dir() else "config")
    config = load_project_config(config_dir)
    dataset = load_dataset(args.data_dir)
    if args.command == "bundle":
        bundle = load_scoring_bundle(
            args.data_dir,
            config_dir,
            args.source_registry,
            args.crosswalk,
        )
        _emit(
            {
                "schema_valid": True,
                "scored_inputs_ready": True,
                "strict_audit_valid": None,
                "headline_eligible": None,
                "model_count": len(bundle.dataset.models),
                "scored_audit_fingerprint": bundle.dataset.scored_audit_fingerprint,
                "acceptance_manifest": bundle.acceptance_manifest,
                "warnings": bundle.warnings,
            },
            args.format,
            args.output,
        )
        return 0
    if args.command == "sources":
        registry = load_source_registry(args.source_registry)
        data_report = validate_dataset(dataset, config)
        crosswalk = load_model_crosswalk(args.crosswalk)
        if args.strict:
            registry_report = validate_source_registry(registry, args.source_registry, dataset)
            crosswalk_report = validate_crosswalk(crosswalk, dataset, registry)
            audit_errors = (
                *data_report.errors,
                *registry_report.errors,
                *crosswalk_report.errors,
            )
        else:
            manifest = build_acceptance_manifest(dataset, registry)
            accepted_artifact_ids = set(manifest.accepted_artifact_ids)
            accepted_crosswalk_ids = set(manifest.accepted_crosswalk_entry_ids)
            audit_errors = validate_scoring_bundle(
                dataset, config, registry, args.source_registry, crosswalk
            )
            registry_report = validate_source_registry(
                registry,
                args.source_registry,
                snapshot_ids=accepted_artifact_ids,
            )
            crosswalk_report = validate_crosswalk(
                crosswalk.model_copy(
                    update={
                        "entries": tuple(
                            item for item in crosswalk.entries if item.id in accepted_crosswalk_ids
                        )
                    }
                )
            )
        source_payload = {
            "schema_valid": data_report.schema_valid,
            "scored_inputs_ready": data_report.scored_inputs_ready,
            "strict_audit_valid": not audit_errors if args.strict else None,
            "headline_eligible": None,
            "bundle_valid": not audit_errors,
            "crosswalk_valid": crosswalk_report.valid,
            "source_errors": registry_report.errors,
            "crosswalk_errors": crosswalk_report.errors,
            "audit_errors": tuple(sorted(set(audit_errors))),
            "readiness": source_readiness_matrix(dataset),
        }
        _emit(source_payload, args.format, args.output)
        return 0 if data_report.schema_valid and not audit_errors else 1
    if args.command == "validate":
        validation_report = validate_dataset(dataset, config)
        source_report = None
        if args.source_registry:
            source_report = validate_source_registry(
                load_source_registry(args.source_registry), args.source_registry, dataset
            )
        _emit(
            {
                "schema_valid": validation_report.schema_valid,
                "scored_inputs_ready": validation_report.scored_inputs_ready,
                "strict_audit_valid": None,
                "headline_eligible": None,
                "errors": validation_report.errors,
                "readiness_failures": validation_report.readiness_failures,
                "warnings": validation_report.warnings,
                "source_errors": source_report.errors if source_report is not None else (),
                "source_warnings": source_report.warnings if source_report is not None else (),
            },
            args.format,
            args.output,
        )
        return 0 if validation_report.schema_valid else 1
    real_dataset = any(not model.synthetic for model in dataset.models)
    if real_dataset:
        bundle = load_scoring_bundle(
            args.data_dir,
            config_dir,
            args.source_registry,
            args.crosswalk,
        )
        dataset = bundle.dataset
        config = bundle.config
        results = score_bundle(bundle, allow_unready=args.allow_unready)
    else:
        results = score_dataset(dataset, config, allow_unready=args.allow_unready)
    payload: Any
    if args.command == "references":
        payload = reference_observations(dataset)
    elif args.command == "certificate":
        if not real_dataset:
            raise ValueError("comparison certificates require a governed real-data bundle")
        payload = build_comparison_certificate(bundle, tuple(args.models))
    elif args.command == "compare":
        payload = common_capability_comparison(dataset, config, tuple(args.models))
    elif args.command == "uncertainty":
        payload = source_bound_capability_sensitivity(dataset, config)
    elif args.command == "claims":
        payload = calibrate_release_claims(dataset)
    elif args.command == "gaps":
        payload = pilot_gap_report(dataset, config)
    elif args.command == "rank":
        ranked = rank_results(results)
        payload = [{"rank": item.rank, **item.result.model_dump(mode="json")} for item in ranked]
    elif args.command == "estimates":
        payload = [item.model_dump(mode="json") for item in results]
    elif args.command == "sensitivity":
        payload = analyze_sensitivity(results, config)
    elif args.command == "value-sensitivity":
        payload = analyze_value_sensitivity(results, config)
    elif args.command == "correlations":
        payload = benchmark_correlations(
            dataset, config.normalization.correlation_min_overlap, config
        )
    elif args.command == "pareto":
        payload = pareto_dimensions(dataset, results)
    else:
        payload = analyze_pilot_sensitivity(dataset, config)
    _emit(payload, args.format, args.output)
    return 0


def main() -> int:
    try:
        return run(build_parser().parse_args())
    except (FileNotFoundError, ValueError, ValidationError, DataValidationError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
