#!/usr/bin/env python3
"""Create and validate non-secret homologation image release receipts.

The receipt binds Coolify's eight digest-pinned image variables to one CI source
identity and to the GitHub attestation IDs created for those exact images. It is
not a substitute for ``gh attestation verify``: callers must verify the signed
attestation before changing a Coolify resource.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

REPOSITORY = "jeduardocampos10/artgenial-crm"
REF = "refs/heads/develop"
WORKFLOW_PATH = ".github/workflows/hml-publish.yml"
SCHEMA_VERSION = 1

COMPONENTS = {
    "auth": "AUTH_IMAGE",
    "crm": "CRM_IMAGE",
    "frontend": "FRONTEND_IMAGE",
    "core": "CORE_IMAGE",
    "processor": "PROCESSOR_IMAGE",
    "bot-runtime": "BOT_RUNTIME_IMAGE",
    "evolution-api": "EVOLUTION_API_IMAGE",
    "flow": "FLOW_IMAGE",
}

_SHA = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_RUN_NUMBER = re.compile(r"^[1-9][0-9]*$")
_ATTESTATION_URL = re.compile(
    rf"^https://github\.com/{re.escape(REPOSITORY)}/attestations/[1-9][0-9]*$"
)


def image_reference(component: str, digest: str) -> str:
    return f"ghcr.io/jeduardocampos10/artgenial-hml-{component}@{digest}"


def component_receipt(
    *,
    component: str,
    digest: str,
    attestation_id: str,
    attestation_url: str,
    commit: str,
    run_id: str,
    run_attempt: str,
) -> dict[str, Any]:
    """Create one component receipt and reject malformed CI outputs."""
    if component not in COMPONENTS:
        raise ValueError(f"unknown component: {component}")
    if not _DIGEST.fullmatch(digest):
        raise ValueError("digest must be a lowercase sha256 digest")
    if not _RUN_NUMBER.fullmatch(attestation_id):
        raise ValueError("attestation ID must be a positive decimal integer")
    if not _ATTESTATION_URL.fullmatch(attestation_url):
        raise ValueError("attestation URL is not for the expected repository")
    if not _SHA.fullmatch(commit):
        raise ValueError("commit must be a lowercase 40-character SHA")
    if not _RUN_NUMBER.fullmatch(run_id) or not _RUN_NUMBER.fullmatch(run_attempt):
        raise ValueError("run identity must contain positive decimal integers")

    return {
        "component": component,
        "variable": COMPONENTS[component],
        "reference": image_reference(component, digest),
        "digest": digest,
        "attestation_id": attestation_id,
        "attestation_url": attestation_url,
        "source": {
            "repository": REPOSITORY,
            "ref": REF,
            "commit": commit,
            "workflow_path": WORKFLOW_PATH,
            "run_id": run_id,
            "run_attempt": run_attempt,
        },
    }


def _validate_component(item: Any, expected_component: str, source: dict[str, Any]) -> list[str]:
    if not isinstance(item, dict):
        return [f"{expected_component}: receipt image must be an object"]
    errors: list[str] = []
    expected = COMPONENTS[expected_component]
    if item.get("component") != expected_component:
        errors.append(f"{expected_component}: component mismatch")
    if item.get("variable") != expected:
        errors.append(f"{expected_component}: variable mismatch")
    digest = item.get("digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        errors.append(f"{expected_component}: invalid digest")
    elif item.get("reference") != image_reference(expected_component, digest):
        errors.append(f"{expected_component}: reference does not bind component and digest")
    attestation_id = item.get("attestation_id")
    if not isinstance(attestation_id, str) or not _RUN_NUMBER.fullmatch(attestation_id):
        errors.append(f"{expected_component}: invalid attestation ID")
    attestation_url = item.get("attestation_url")
    if not isinstance(attestation_url, str) or not _ATTESTATION_URL.fullmatch(attestation_url):
        errors.append(f"{expected_component}: invalid attestation URL")
    elif attestation_url.rsplit("/", 1)[1] != attestation_id:
        errors.append(f"{expected_component}: attestation URL does not match ID")
    if item.get("source") != source:
        errors.append(f"{expected_component}: source identity mismatch")
    return errors


def validate_receipt(receipt: Any) -> list[str]:
    """Validate receipt structure before it is bound to exported image values."""
    if not isinstance(receipt, dict):
        return ["receipt must be an object"]
    errors: list[str] = []
    if receipt.get("schema_version") != SCHEMA_VERSION:
        errors.append("unsupported receipt schema version")
    source = receipt.get("source")
    if not isinstance(source, dict):
        return errors + ["receipt source must be an object"]
    expected_source = {
        "repository": REPOSITORY,
        "ref": REF,
        "workflow_path": WORKFLOW_PATH,
        "commit": source.get("commit"),
        "run_id": source.get("run_id"),
        "run_attempt": source.get("run_attempt"),
    }
    if not _SHA.fullmatch(str(source.get("commit", ""))):
        errors.append("receipt source commit must be a lowercase 40-character SHA")
    if not _RUN_NUMBER.fullmatch(str(source.get("run_id", ""))):
        errors.append("receipt source run_id must be a positive decimal integer")
    if not _RUN_NUMBER.fullmatch(str(source.get("run_attempt", ""))):
        errors.append("receipt source run_attempt must be a positive decimal integer")
    if source != expected_source:
        errors.append("receipt source is not the expected repository, develop ref, and workflow")

    images = receipt.get("images")
    if not isinstance(images, list):
        return errors + ["receipt images must be a list"]
    seen: set[str] = set()
    for item in images:
        component = item.get("component") if isinstance(item, dict) else None
        if component not in COMPONENTS:
            errors.append(f"unknown receipt component: {component!r}")
            continue
        if component in seen:
            errors.append(f"duplicate receipt component: {component}")
            continue
        seen.add(component)
        errors.extend(_validate_component(item, component, source))
    missing = set(COMPONENTS) - seen
    if missing:
        errors.append("receipt missing components: " + ", ".join(sorted(missing)))
    return errors


def assemble(component_receipts: list[dict[str, Any]]) -> dict[str, Any]:
    """Assemble one deterministic release receipt from the eight CI outputs."""
    if len(component_receipts) != len(COMPONENTS):
        raise ValueError("expected exactly one receipt for every component")
    sources = [item.get("source") for item in component_receipts if isinstance(item, dict)]
    if len(sources) != len(COMPONENTS) or any(source != sources[0] for source in sources):
        raise ValueError("component receipts must share one source identity")
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "source": sources[0],
        "images": sorted(component_receipts, key=lambda item: item["component"]),
    }
    errors = validate_receipt(receipt)
    if errors:
        raise ValueError("invalid release receipt: " + "; ".join(errors))
    return receipt


def load_receipt(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read receipt: {exc}") from exc
    errors = validate_receipt(value)
    if errors:
        raise ValueError("invalid release receipt: " + "; ".join(errors))
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    component = subcommands.add_parser("component", help="write one component receipt")
    component.add_argument("--component", required=True)
    component.add_argument("--digest", required=True)
    component.add_argument("--attestation-id", required=True)
    component.add_argument("--attestation-url", required=True)
    component.add_argument("--commit", required=True)
    component.add_argument("--run-id", required=True)
    component.add_argument("--run-attempt", required=True)
    component.add_argument("--output", required=True, type=Path)
    assemble_parser = subcommands.add_parser("assemble", help="combine component receipts")
    assemble_parser.add_argument("--output", required=True, type=Path)
    assemble_parser.add_argument("receipts", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "component":
            result = component_receipt(
                component=args.component,
                digest=args.digest,
                attestation_id=args.attestation_id,
                attestation_url=args.attestation_url,
                commit=args.commit,
                run_id=args.run_id,
                run_attempt=args.run_attempt,
            )
        else:
            raw_receipts = []
            for path in args.receipts:
                raw_receipts.append(json.loads(path.read_text(encoding="utf-8")))
            result = assemble(raw_receipts)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
