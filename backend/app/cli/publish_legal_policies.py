"""
Controlled deployment-administrator CLI for publishing immutable finalized legal policies.

Requires explicitly finalized JSON policy content files (never publishes unapproved
development drafts merely from CLI flags) and supports future revisions without code edits.

JSON schema per policy file:
{
  "title": "Terms & Conditions",
  "sections": [
    {
      "number": 1,
      "heading": "Introduction and acceptance",
      "blocks": [
        {"type": "paragraph", "text": "..."},
        {"type": "list", "items": ["..."]},
        {"type": "optional_clause", "clause": "governing_law_jurisdiction"}
      ]
    }
  ]
}

Usage:
    python -m backend.app.cli.publish_legal_policies \
        --policy-type both \
        --version 1.0.0 \
        --terms-file /path/to/approved-terms.json \
        --privacy-file /path/to/approved-privacy.json \
        --approved-by "Legal Counsel" \
        --approval-reference "LEGAL-2026-001" \
        --legal-approved \
        --blockers-resolved
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

from backend.app.database import AsyncSessionLocal
from backend.app.services.legal_service import (
    LegalPublicationError,
    publish_legal_policies_bundle,
    publish_legal_policy,
)


def _load_finalized_policy_file(file_path: str) -> Dict[str, Any]:
    path = Path(file_path)
    if not path.is_file():
        raise LegalPublicationError(
            "policy_file_not_found",
            f"Finalized policy content file does not exist: {file_path}",
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise LegalPublicationError(
            "invalid_policy_file_json",
            f"Failed to parse finalized policy JSON '{file_path}': {type(exc).__name__}",
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("sections"), list):
        raise LegalPublicationError(
            "invalid_policy_file_schema",
            f"Finalized policy JSON '{file_path}' must be an object containing a 'sections' array.",
        )
    return data


async def _run_publish(args: argparse.Namespace) -> int:
    try:
        async with AsyncSessionLocal() as db:
            if args.policy_type == "both":
                if not args.terms_file or not args.privacy_file:
                    raise LegalPublicationError(
                        "explicitly_finalized_content_required",
                        "--terms-file and --privacy-file are both required when publishing --policy-type both.",
                    )
                terms_doc = _load_finalized_policy_file(args.terms_file)
                privacy_doc = _load_finalized_policy_file(args.privacy_file)
                bundle: List[Dict[str, Any]] = [
                    {
                        "policy_type": "terms",
                        "version": args.terms_version or args.version,
                        "title": terms_doc.get("title"),
                        "approved_sections": terms_doc.get("sections"),
                    },
                    {
                        "policy_type": "privacy",
                        "version": args.privacy_version or args.version,
                        "title": privacy_doc.get("title"),
                        "approved_sections": privacy_doc.get("sections"),
                    },
                ]
                published = await publish_legal_policies_bundle(
                    db,
                    policies=bundle,
                    approved_by=args.approved_by,
                    approval_reference=args.approval_reference,
                    legal_approved=args.legal_approved,
                    blockers_resolved=args.blockers_resolved,
                    requires_reacceptance=not args.no_reacceptance,
                )
                for pol in published:
                    print(
                        f"Published {pol.policy_type} v{pol.version} (id={pol.id}, "
                        f"effective_date={pol.effective_date}, hash={pol.content_hash[:12]}...)"
                    )
            else:
                target_file = (
                    args.content_file
                    or (args.terms_file if args.policy_type == "terms" else args.privacy_file)
                )
                if not target_file:
                    raise LegalPublicationError(
                        "explicitly_finalized_content_required",
                        f"--content-file (or --{args.policy_type}-file) is required to publish finalized content.",
                    )
                doc = _load_finalized_policy_file(target_file)
                pol = await publish_legal_policy(
                    db,
                    policy_type=args.policy_type,
                    version=args.version,
                    approved_by=args.approved_by,
                    approval_reference=args.approval_reference,
                    approved_sections=doc.get("sections"),
                    title=doc.get("title"),
                    legal_approved=args.legal_approved,
                    blockers_resolved=args.blockers_resolved,
                    requires_reacceptance=not args.no_reacceptance,
                )
                print(
                    f"Published {pol.policy_type} v{pol.version} (id={pol.id}, "
                    f"effective_date={pol.effective_date}, hash={pol.content_hash[:12]}...)"
                )
    except LegalPublicationError as exc:
        print(f"Publication blocked [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish approved Live Workspace legal policy snapshots.")
    parser.add_argument("--policy-type", choices=["terms", "privacy", "both"], required=True)
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--terms-version", default=None)
    parser.add_argument("--privacy-version", default=None)
    parser.add_argument("--content-file", default=None, help="Finalized policy JSON file for single-policy publication.")
    parser.add_argument("--terms-file", default=None, help="Finalized Terms & Conditions JSON file.")
    parser.add_argument("--privacy-file", default=None, help="Finalized Privacy Policy JSON file.")
    parser.add_argument("--approved-by", required=True)
    parser.add_argument("--approval-reference", required=True)
    parser.add_argument("--legal-approved", action="store_true", help="Confirm legal approval has been granted.")
    parser.add_argument("--blockers-resolved", action="store_true", help="Confirm all draft blockers are resolved.")
    parser.add_argument("--no-reacceptance", action="store_true", help="Do not force re-acceptance for prior acceptors.")
    args = parser.parse_args()
    return asyncio.run(_run_publish(args))


if __name__ == "__main__":
    raise SystemExit(main())
