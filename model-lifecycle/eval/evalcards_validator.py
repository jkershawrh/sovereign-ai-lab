#!/usr/bin/env python3
"""Pinned copy of the eval-cards reference validator.

Vendored (unmodified except for the schema paths below) from
jkershawrh/eval-cards @ ec7da6cd15ca6b4a755ac9cf3f171c63fc2a8ad0,
evalcards.py. Per the eval-cards standard, producers pin byte-identical
schema copies (upstream-*) and may vendor the reference validator or
implement the same rules. Sole delta from upstream: SCHEMAS points at
the pinned upstream-* files in this directory.

Validates evaluation cards, notarization receipts and construct
statements against the canonical schemas, and verifies the card body
digest. It grants no authority and validates shape and integrity only —
never claim truth.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent
SCHEMAS = {
    "card": ROOT / "schemas" / "upstream-evaluation-card-v1.schema.json",
    "receipt": ROOT / "schemas" / "upstream-evalcard-receipt-v1.schema.json",
    "construct": ROOT / "schemas" / "upstream-construct-statement-v1.schema.json",
}


def canonical(value: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, compact separators, UTF-8, no NaN."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def load(path: str | Path) -> Any:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON field: {key}")
            result[key] = value
        return result

    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


def _schema(kind: str) -> dict[str, Any]:
    path = SCHEMAS[kind]
    if not path.is_file():
        raise FileNotFoundError(f"canonical schema missing: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def validate_card(card: Any) -> list[str]:
    """Schema conformance plus card body digest. Returns error strings."""
    if not isinstance(card, dict):
        return ["card must be a JSON object"]
    errors = [
        f"schema: {error.message} at {list(error.absolute_path) or '<root>'}"
        for error in Draft202012Validator(_schema("card")).iter_errors(card)
    ]
    if "card_sha256" in card:
        body = {key: value for key, value in card.items() if key != "card_sha256"}
        if digest(body) != card["card_sha256"]:
            errors.append("card_sha256 does not match the card body")
    return errors


def validate_receipt(receipt: Any, card: dict[str, Any] | None = None) -> list[str]:
    if not isinstance(receipt, dict):
        return ["receipt must be a JSON object"]
    errors = [
        f"schema: {error.message} at {list(error.absolute_path) or '<root>'}"
        for error in Draft202012Validator(_schema("receipt")).iter_errors(receipt)
    ]
    if card is not None:
        if receipt.get("card_sha256") != card.get("card_sha256"):
            errors.append("receipt does not correspond to the provided card")
        if receipt.get("input_hash") != card.get("card_sha256"):
            errors.append("receipt input_hash does not match the card digest")
    return errors


def validate_construct(construct: Any) -> list[str]:
    if not isinstance(construct, dict):
        return ["construct must be a JSON object"]
    return [
        f"schema: {error.message} at {list(error.absolute_path) or '<root>'}"
        for error in Draft202012Validator(_schema("construct")).iter_errors(construct)
    ]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(prog="evalcards-validator", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    card_parser = sub.add_parser("validate-card")
    card_parser.add_argument("--card", required=True)
    receipt_parser = sub.add_parser("validate-receipt")
    receipt_parser.add_argument("--receipt", required=True)
    receipt_parser.add_argument("--card")
    construct_parser = sub.add_parser("validate-construct")
    construct_parser.add_argument("--construct", required=True)
    args = parser.parse_args()

    if args.command == "validate-card":
        errors = validate_card(load(args.card))
    elif args.command == "validate-receipt":
        card = load(args.card) if args.card else None
        errors = validate_receipt(load(args.receipt), card=card)
    else:
        errors = validate_construct(load(args.construct))
    if errors:
        print(json.dumps({"valid": False, "errors": errors}, indent=2))
        sys.exit(1)
    print(json.dumps({"valid": True}, indent=2))
