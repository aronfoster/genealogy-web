from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path

from .database import migrate_database
from .ids import allocate
from .importer import import_corpus
from .input_options import load_publication_inputs, publication_arguments, write_metadata
from .migrations import migrate_corpus
from .model import canonical_bytes
from .name_policy import NamePolicy
from .projection_contract import BASELINE, PROFILES, STORIES, descriptor
from .publication import compile_publication, compile_publications
from .publication_inputs import PublicationInputs
from .stories import review_digest, story_status
from .validation import CorpusInvalid, CorpusValidator


def resolve_publication_inputs(args: argparse.Namespace) -> PublicationInputs:
    # Compatibility is anchored to accepted source, never corpus paths or a data head.
    package = Path(__file__).resolve().parent
    adapter = package.parents[1] / "scripts/publication_legacy.py"
    legacy = None
    if package.parent.name == "src" and adapter.is_file():
        spec = importlib.util.spec_from_file_location(
            "_genealogy_private_publication_adapter", adapter
        )
        if spec is None or spec.loader is None:
            raise ValueError("private publication adapter unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        legacy = module.legacy_inputs
    return load_publication_inputs(args, legacy=legacy)


def main(*, legacy: Callable[[int, NamePolicy | None], PublicationInputs] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="genealogy")
    sub = parser.add_subparsers(dest="command", required=True)
    ids = sub.add_parser("allocate")
    ids.add_argument("type")
    ids.add_argument("count", nargs="?", type=int, default=1)
    validate = sub.add_parser("validate")
    validate.add_argument("corpus", type=Path)
    validate.add_argument("--asset-root", type=Path)
    validate.add_argument(
        "--legacy-visibility",
        action="store_true",
        help="report private record IDs and legacy visibility fields on stderr without edits",
    )
    review = sub.add_parser(
        "story-review", help="print a proposed reviewed record for a private data change"
    )
    review.add_argument("corpus", type=Path)
    review.add_argument("narrative_id")
    review.add_argument("--audience", choices=("public", "family"), required=True)
    migrate = sub.add_parser("migrate")
    migrate.add_argument("corpus", type=Path)
    migrate.add_argument("--from-version", required=True, type=int)
    compile_cmd = sub.add_parser("compile")
    compile_cmd.add_argument("corpus", type=Path)
    compile_cmd.add_argument("output", type=Path)
    compile_cmd.add_argument(
        "--story-status",
        action="store_true",
        help="report private story IDs and dispositions on stderr for stories-v1",
    )
    compile_cmd.add_argument("--audience", choices=("public", "family"), required=True)
    dbm = sub.add_parser("db-migrate")
    dbm.add_argument("database_url")
    compile_cmd.add_argument("--build-year", type=int)
    compile_cmd.add_argument("--asset-root", type=Path)
    compile_cmd.add_argument("--name-policy", type=Path)
    imp = sub.add_parser("import")
    imp.add_argument("corpus", type=Path)
    imp.add_argument("database_url")
    imp.add_argument("--commit", required=True)
    imp.add_argument("--production", action="store_true")
    imp.add_argument("--accepted-branch", default="origin/main")
    imp.add_argument("--asset-root", type=Path)
    imp.add_argument("--build-year", type=int)
    imp.add_argument("--name-policy", type=Path)
    prepare = sub.add_parser("projection-descriptor")
    prepare.add_argument("corpus", type=Path)
    prepare.add_argument("output", type=Path)
    prepare.add_argument("--target-runtime", required=True)
    prepare.add_argument("--portrait-output", type=Path)
    publication_arguments(prepare)
    imp.add_argument("--target-runtime", default="")
    imp.add_argument("--descriptor", type=Path)
    imp.add_argument("--descriptor-sha256", default="")
    for command in (compile_cmd, prepare, imp):
        command.add_argument("--projection-profile", choices=sorted(PROFILES), default=BASELINE)
    publication_arguments(compile_cmd)
    publication_arguments(imp)
    args = parser.parse_args()
    try:
        if args.command == "allocate":
            print("\n".join(allocate(args.type, args.count)))
        elif args.command == "validate":
            validator = CorpusValidator()
            records = validator.validate(args.corpus, args.asset_root)
            for warning in validator.warnings:
                print(f"warning: {warning}", file=sys.stderr)
            if args.legacy_visibility:
                legacy_fields = {}
                for record in records:
                    fields = [
                        key
                        for key in (
                            "visibility",
                            "reader_description_visibility",
                            "transcription_visibility",
                        )
                        if record.get(key) == "admin"
                    ]
                    if fields:
                        legacy_fields[record["id"]] = fields
                print(json.dumps(legacy_fields, sort_keys=True), file=sys.stderr)
            print(
                f"valid: {len(records)} records; {len(validator.unverified_assets)} assets unverified"
            )
        elif args.command == "story-review":
            validator = CorpusValidator()
            records = validator.validate(args.corpus)
            indexed = {r["id"]: r for r in records}
            row = indexed.get(args.narrative_id)
            if not row or "story" not in row or row["retired"]:
                raise ValueError("expected an active narrative with story metadata")
            if row["visibility"] != args.audience:
                raise ValueError("set the narrative visibility to the reviewed audience first")
            for warning in validator.warnings:
                if warning.entity_id == row["id"] and warning.rule_id.startswith("story.figure_"):
                    raise ValueError(str(warning))
            proposal = {**row, "story": dict(row["story"])}
            proposal["story"]["review"] = {
                "audience": args.audience,
                "sha256": review_digest(proposal, args.audience, indexed),
            }
            print(canonical_bytes(proposal).decode(), end="")
        elif args.command == "migrate":
            migrate_corpus(args.corpus, args.from_version)
            CorpusValidator().validate(args.corpus)
        elif args.command in {"compile", "projection-descriptor"}:
            inputs = (
                load_publication_inputs(args, legacy=legacy)
                if legacy
                else resolve_publication_inputs(args)
            )
            if args.asset_root is None:
                raise ValueError("asset root is required")
            validator = CorpusValidator()
            records = validator.validate(args.corpus, args.asset_root, require_bytes=True)
            if args.command == "projection-descriptor":
                public, family, _ = compile_publications(
                    records,
                    inputs=inputs,
                    profile=args.projection_profile,
                    verified_portraits=validator.verified_portraits,
                )
                document = descriptor(
                    public,
                    family,
                    args.projection_profile,
                    args.target_runtime,
                    inputs.metadata()["publication_inputs_digest"],
                )
                if args.portrait_output is not None:
                    from .portrait import stage_portraits

                    stage_portraits(args.portrait_output, args.asset_root, records, public, family)
            else:
                document = compile_publication(
                    records,
                    args.audience,
                    inputs=inputs,
                    profile=args.projection_profile,
                    verified_portraits=validator.verified_portraits,
                )
            if args.command == "compile":
                if args.story_status and args.projection_profile != STORIES:
                    raise ValueError("--story-status requires the stories-v1 projection profile")
                if args.projection_profile == STORIES:
                    statuses = story_status(records, document)
                    withheld = sum(
                        s in {"stale_review", "withheld_ineligible"} for s in statuses.values()
                    )
                    if withheld:
                        print(
                            f"warning: {withheld} reviewed stories withheld; use --story-status for details",
                            file=sys.stderr,
                        )
                    if args.story_status:
                        print(json.dumps(statuses, sort_keys=True), file=sys.stderr)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_bytes(canonical_bytes(document))
        elif args.command == "db-migrate":
            import psycopg

            with psycopg.connect(args.database_url) as connection:
                print(json.dumps(migrate_database(connection)))
        elif args.command == "import":
            inputs = (
                load_publication_inputs(args, legacy=legacy)
                if legacy
                else resolve_publication_inputs(args)
            )
            if args.asset_root is None:
                raise ValueError("asset root is required")
            import psycopg

            with psycopg.connect(args.database_url) as connection:
                print(
                    json.dumps(
                        import_corpus(
                            args.corpus,
                            connection,
                            args.commit,
                            production=args.production,
                            accepted_branch=args.accepted_branch,
                            asset_root=args.asset_root,
                            build_year=args.build_year,
                            publication_inputs=inputs,
                            profile=args.projection_profile,
                            target_runtime=args.target_runtime,
                            descriptor_bytes=args.descriptor.read_bytes()
                            if args.descriptor
                            else None,
                            descriptor_sha256=args.descriptor_sha256,
                            name_policy=inputs.name_policy,
                        ),
                        sort_keys=True,
                    )
                )
        if args.command in {"compile", "import"} and args.input_metadata:
            write_metadata(args.input_metadata, inputs, bytes_verified=True)
    except (CorpusInvalid, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
