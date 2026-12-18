"""Trusted isolated launcher. Install beside the independently verified loader."""

import argparse
import sys
from pathlib import Path

import resume_asset_delivery as loader

COMMON = ("operation_files", "release_documents")
ROLES = {
    "review": (*COMMON, "operator_settings", "release_admission", "release_review"),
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
    sys.argv = [modules[-1], *args.arguments]
    sys.modules[modules[-1]].main()


if __name__ == "__main__":
    main()
