"""Generate the Postman collection from the live OpenAPI schema.

Generated rather than hand-written so it cannot drift from the API: every operation
in the schema appears, with the same parameters and a body built from the same
examples the documentation uses. Run ``python scripts/build_postman.py`` after
changing a route, and commit the result.

    python scripts/build_postman.py [--out postman/PaySplit.postman_collection.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# The app imports settings at module load; the generator only needs the schema, so
# placeholder values are used and never connected to anything.
os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://placeholder/placeholder")
os.environ.setdefault("JWT_SECRET", "x" * 40)
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("INTERNAL_JOB_SECRET", "placeholder")

from app.main import app  # noqa: E402

FOLDER_ORDER = [
    "System",
    "Auth",
    "Wallets",
    "Beneficiaries",
    "Split rules",
    "KYC",
    "Collection account",
    "Pay cycles",
    "Transfers",
    "Webhooks",
    "Internal",
]

# Path parameters get a collection variable so a user can paste real ids once.
PATH_VARIABLES = {
    "cycle_id": "{{cycle_id}}",
    "wallet_id": "{{wallet_id}}",
    "beneficiary_id": "{{beneficiary_id}}",
    "rule_id": "{{rule_id}}",
}

PROTECTED_HINT = ("/auth/login", "/auth/register", "/auth/refresh", "/webhooks/", "/internal/")


def resolve(schema: dict, spec: dict) -> dict:
    """Follow a $ref, one level at a time, so examples can be built from the model."""
    seen = 0
    while "$ref" in schema and seen < 10:
        name = schema["$ref"].split("/")[-1]
        schema = spec["components"]["schemas"][name]
        seen += 1
    return schema


def example_for(schema: dict, spec: dict, depth: int = 0) -> Any:
    schema = resolve(schema, spec)
    if "examples" in schema and schema["examples"]:
        return schema["examples"][0]
    if "example" in schema:
        return schema["example"]
    if "default" in schema and schema["default"] is not None:
        return schema["default"]
    if "const" in schema:
        return schema["const"]

    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            options = [item for item in schema[key] if item.get("type") != "null"]
            if options:
                return example_for(options[0], spec, depth + 1)
            return None

    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        if depth > 4:
            return {}
        return {
            name: example_for(value, spec, depth + 1)
            for name, value in (schema.get("properties") or {}).items()
        }
    if kind == "array":
        return [example_for(schema.get("items", {}), spec, depth + 1)]
    if kind == "integer":
        return schema.get("minimum", 1) or 1
    if kind == "number":
        return 1.0
    if kind == "boolean":
        return True
    if schema.get("enum"):
        return schema["enum"][0]
    if schema.get("format") == "uuid":
        return str(uuid.UUID(int=0))
    return "<string>"


def folder_for(path: str, method: str) -> str:
    if path.endswith("/health") or path.endswith("/health/ready"):
        return "System"
    if "/auth/" in path:
        return "Auth"
    if "/webhooks/" in path:
        return "Webhooks"
    if "/internal/" in path:
        return "Internal"
    if "/kyc/" in path:
        return "KYC"
    if "/collection-account" in path:
        return "Collection account"
    if "/wallets" in path:
        return "Wallets"
    if "/beneficiaries" in path:
        return "Beneficiaries"
    if "/split-rules" in path:
        return "Split rules"
    if "/pay-cycles" in path:
        return "Pay cycles"
    if "/transfers" in path:
        return "Transfers"
    return "System"


def request_name(method: str, path: str, operation: dict) -> str:
    summary = operation.get("summary") or operation.get("operationId") or path
    return f"{method.upper()} {summary}"


def build_url(path: str, operation: dict, spec: dict) -> dict:
    raw_path = path
    for name, variable in PATH_VARIABLES.items():
        raw_path = raw_path.replace("{" + name + "}", variable)

    query: list[dict] = []
    for parameter in operation.get("parameters", []):
        if parameter.get("in") == "query":
            query.append(
                {
                    "key": parameter["name"],
                    "value": str(example_for(parameter.get("schema", {}), spec)),
                    "description": parameter.get("description", ""),
                }
            )

    query_string = "&".join(f"{q['key']}={q['value']}" for q in query)
    return {
        "raw": "{{base_url}}" + raw_path + ("?" + query_string if query else ""),
        "host": ["{{base_url}}"],
        "path": [segment for segment in raw_path.strip("/").split("/")],
        "query": query,
    }


def build_body(operation: dict, spec: dict) -> dict | None:
    body = operation.get("requestBody")
    if not body:
        return None
    content = body.get("content", {})
    for media, media_spec in content.items():
        if media != "application/json":
            continue
        # A named example written for the docs beats one synthesised from the model.
        named = media_spec.get("examples") or {}
        if named:
            example = next(iter(named.values())).get("value")
        else:
            example = example_for(media_spec.get("schema", {}), spec)
        return {
            "mode": "raw",
            "raw": json.dumps(example, indent=2),
            "options": {"raw": {"language": "json"}},
        }
    return None


def login_test_script() -> list[dict]:
    return [
        {
            "listen": "test",
            "script": {
                "type": "text/javascript",
                "exec": [
                    "// Store the token so every later request is authenticated.",
                    "const data = pm.response.json();",
                    "if (data.access_token) {",
                    "    pm.collectionVariables.set('access_token', data.access_token);",
                    "    pm.collectionVariables.set('refresh_token', data.refresh_token);",
                    "    console.log('access_token stored');",
                    "}",
                    "pm.test('request succeeded', () => pm.response.to.be.success);",
                ],
            },
        }
    ]


def id_capture_script(variable: str) -> list[dict]:
    return [
        {
            "listen": "test",
            "script": {
                "type": "text/javascript",
                "exec": [
                    "const data = pm.response.json();",
                    "const id = Array.isArray(data) ? (data[0] && data[0].id) : data.id;",
                    f"if (id) {{ pm.collectionVariables.set('{variable}', id); }}",
                    "pm.test('request succeeded', () => pm.response.to.be.success);",
                ],
            },
        }
    ]


def build_collection() -> dict:
    spec = app.openapi()
    folders: dict[str, list[dict]] = {name: [] for name in FOLDER_ORDER}

    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in {"get", "post", "patch", "put", "delete"}:
                continue
            folder = folder_for(path, method)
            headers = [{"key": "Accept", "value": "application/json"}]
            if not any(hint in path for hint in PROTECTED_HINT):
                headers.append({"key": "Authorization", "value": "Bearer {{access_token}}"})
            if "/internal/" in path:
                headers.append({"key": "X-Internal-Secret", "value": "{{internal_job_secret}}"})
            if "/webhooks/paystack" in path:
                headers.append(
                    {
                        "key": "X-Paystack-Signature",
                        "value": "{{paystack_signature}}",
                        "description": (
                            "HMAC-SHA512 of the exact request body, keyed with the secret key"
                        ),
                    }
                )
            if "/webhooks/dojah" in path:
                headers.append(
                    {"key": "X-Dojah-Signature", "value": "{{dojah_signature}}"}
                )

            body = build_body(operation, spec)
            if body:
                headers.append({"key": "Content-Type", "value": "application/json"})

            entry: dict[str, Any] = {
                "name": request_name(method, path, operation),
                "request": {
                    "method": method.upper(),
                    "header": headers,
                    "url": build_url(path, operation, spec),
                    "description": (operation.get("description") or "").strip(),
                },
                "response": [],
            }
            if body:
                entry["request"]["body"] = body

            if path.endswith("/auth/login"):
                entry["event"] = login_test_script()
            elif path.endswith("/collection-account") and method == "post":
                entry["event"] = id_capture_script("collection_account_id")
            elif path.endswith("/wallets") and method == "post":
                entry["event"] = id_capture_script("wallet_id")
            elif path.endswith("/beneficiaries") and method == "post":
                entry["event"] = id_capture_script("beneficiary_id")
            elif path.endswith("/split-rules") and method == "post":
                entry["event"] = id_capture_script("rule_id")

            folders[folder].append(entry)

    items = [
        {"name": name, "item": folders[name]} for name in FOLDER_ORDER if folders[name]
    ]

    return {
        "info": {
            "name": "PaySplit API",
            "description": (
                "Salary distribution API. Start with Auth > POST login (or register), which "
                "stores the access token in a collection variable; every other request uses it.\n\n"
                "Order for a full walkthrough: Auth, Collection account, KYC, Beneficiaries, "
                "Split rules, then POST the Paystack webhook to simulate a salary arriving, "
                "then Pay cycles to see the automatic split.\n\n"
                "Provider requests are simulated unless the deployment runs PROVIDER_MODE=live "
                "with sandbox keys. Nothing here proves a live integration."
            ),
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "item": items,
        "variable": [
            {"key": "base_url", "value": "http://localhost:8000"},
            {"key": "access_token", "value": ""},
            {"key": "refresh_token", "value": ""},
            {"key": "internal_job_secret", "value": ""},
            {"key": "paystack_signature", "value": ""},
            {"key": "dojah_signature", "value": ""},
            {"key": "collection_account_id", "value": ""},
            {"key": "wallet_id", "value": ""},
            {"key": "beneficiary_id", "value": ""},
            {"key": "rule_id", "value": ""},
            {"key": "cycle_id", "value": ""},
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--out",
        default="postman/PaySplit.postman_collection.json",
        help="output path",
    )
    args = parser.parse_args()

    collection = build_collection()
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(collection, indent=2) + "\n")

    operations = sum(len(folder["item"]) for folder in collection["item"])
    print(f"wrote {out.relative_to(ROOT)} with {operations} requests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
