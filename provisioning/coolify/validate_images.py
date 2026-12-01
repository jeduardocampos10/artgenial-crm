#!/usr/bin/env python3
"""Fail closed unless every homologation application image is immutable."""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

try:  # Supports both ``python path/to/script.py`` and package imports in tests.
    from .hml_release_receipt import COMPONENTS, load_receipt
except ImportError:  # pragma: no cover - exercised by the documented CLI path.
    from hml_release_receipt import COMPONENTS, load_receipt

IMAGE_REPOSITORIES = {
    "AUTH_IMAGE": "auth",
    "CRM_IMAGE": "crm",
    "FRONTEND_IMAGE": "frontend",
    "CORE_IMAGE": "core",
    "PROCESSOR_IMAGE": "processor",
    "BOT_RUNTIME_IMAGE": "bot-runtime",
    "EVOLUTION_API_IMAGE": "evolution-api",
    "FLOW_IMAGE": "flow",
}
IMAGE_VARIABLES = tuple(IMAGE_REPOSITORIES)
if IMAGE_REPOSITORIES != {variable: component for component, variable in COMPONENTS.items()}:
    raise RuntimeError("receipt and image validator component mappings diverged")

# Tags, including full commit tags, are mutable registry pointers. Releases must
# use an OCI digest bound to the exact component repository so, for example, a
# Flow image cannot be configured as the CRM image.
IMMUTABLE_REF = re.compile(
    r"^ghcr\.io/jeduardocampos10/artgenial-hml-([a-z0-9-]+)"
    r"@sha256:[0-9a-f]{64}$"
)


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def validate(values: dict[str, str]) -> list[str]:
    errors = []
    for variable, component in IMAGE_REPOSITORIES.items():
        value = values.get(variable, "")
        match = IMMUTABLE_REF.fullmatch(value)
        if not match or match.group(1) != component:
            errors.append(
                f"{variable} must reference its GHCR component image pinned by sha256 digest"
            )
    return errors


def validate_release(values: dict[str, str], receipt: dict[object, object]) -> list[str]:
    """Fail closed unless the exported values exactly match a valid CI receipt."""
    errors = validate(values)
    try:
        images = receipt["images"]
    except (KeyError, TypeError):
        return errors + ["release receipt has no images"]
    if not isinstance(images, list):
        return errors + ["release receipt images must be a list"]
    by_variable = {
        image.get("variable"): image.get("reference")
        for image in images
        if isinstance(image, dict)
    }
    for variable in IMAGE_VARIABLES:
        if by_variable.get(variable) != values.get(variable):
            errors.append(f"{variable} does not exactly match the release receipt")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", required=True, type=Path, help="non-secret exported image variables")
    parser.add_argument("--receipt", required=True, type=Path, help="CI release receipt JSON")
    args = parser.parse_args()
    values = dict(os.environ)
    try:
        values.update(read_env(args.env))
        receipt = load_receipt(args.receipt)
    except ValueError as exc:
        parser.error(str(exc))
    errors = validate_release(values, receipt)
    if errors:
        parser.error("; ".join(errors))
    print("All homologation image variables exactly match a valid CI release receipt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
