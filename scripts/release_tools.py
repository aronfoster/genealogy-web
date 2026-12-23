"""Trusted isolated launcher. Install beside the independently verified loader."""

import argparse
import sys
from pathlib import Path

import resume_asset_delivery as loader

COMMON = ("operation_files", "release_documents")
VERIFIER = (
    *COMMON,
    "operator_settings",
    "release_admission",
    "release_review",
    "release_integration",
    "release_qualification",
)
ROLES = {
    "review": VERIFIER,
    "admit": VERIFIER,
    "approve": (*COMMON, "asset_transfer", "release_owner"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("directory", type=Path)
    parser.add_argument("tools_sha256")
    parser.add_argument("package_sha256")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    modules = ROLES[args.role]
    try:
        sources = loader.verify_tools(args.directory, args.tools_sha256, files=modules)
        loader.load_tools(args.directory, sources, args.package_sha256, modules=modules)
    except Exception:
        parser.error("Release installation check failed")
    entry = {"review": "release_review", "admit": "release_admission", "approve": "release_owner"}[
        args.role
    ]
    sys.argv = [entry, *args.arguments]
    sys.modules[entry].main()


if __name__ == "__main__":
    main()
