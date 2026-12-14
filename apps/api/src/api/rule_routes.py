from __future__ import annotations

import logging
from typing import Any, cast

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse
from product.logs import emit
from product.rules import latest_rule_versions, normalize_document_type

from api import web_contract as wc


def customer_catalog(store, tenant_id: str) -> wc.AuditCustomerCatalog:
    """Every registered customer with M and both coverage numerators, and the type name table; rule customer names that match no register entry are listed as recorded."""
    from documents.input_formats import DOCUMENT_SUFFIXES, PHOTO_SUFFIXES
    from product import customers as register
    from product import template_library

    rules = [rule for rule in latest_rule_versions(store.list_rules(tenant_id)) if rule.get("kind") == "engine" and isinstance(rule.get("customers"), list)]
    root = template_library.template_root(store.settings)
    rows: list[wc.AuditCustomer] = []
    for customer in register.CUSTOMERS:
        templates = template_library.find_customer(customer.id)
        template_codes = [template.type_code for template, _size in template_library.available(root, templates)] if templates else []
        coverage = cast(wc.CustomerCoverage | None, register.coverage(customer, template_codes, register.rule_type_codes(customer, rules)))
        if coverage is None:
            emit("customer_type_set_missing", level=logging.WARNING, customer_id=customer.id)
        rows.append({"customer_id": customer.id, "name": customer.name, "key": customer.key, "coverage": coverage})
    unregistered: set[str] = set()
    for rule in rules:
        try:
            normalize_document_type(rule.get("type"))
        except ValueError:
            continue
        unregistered.update(value.strip() for value in rule["customers"] if isinstance(value, str) and value.strip() and register.by_key(value) is None)
    return {"document_suffixes": sorted(DOCUMENT_SUFFIXES), "photo_suffixes": sorted(PHOTO_SUFFIXES), "customers": rows, "unregistered": sorted(unregistered), "type_names": register.type_names()}


def register_rule_routes(app: FastAPI, store, principal_of):
    @app.get("/audit-customers", response_model=wc.AuditCustomerCatalog)
    def read_customer_catalog(request: Request):
        headers = {"Cache-Control": "private, no-store"}
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401, headers=headers)
        return JSONResponse(customer_catalog(store, principal.tenant_id), headers=headers)

    @app.get("/audit-customers/default", response_model=wc.AuditCustomerDefault)
    def read_customer_default(request: Request):
        headers = {"Cache-Control": "private, no-store"}
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401, headers=headers)
        try:
            return JSONResponse(store.customer_default(principal), headers=headers)
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403, headers=headers)

    @app.put("/audit-customers/default", response_model=wc.AuditCustomerDefault, openapi_extra=wc.openapi_body(wc.AuditCustomerDefaultRequest))
    def update_customer_default(request: Request, body: Any = Body(...)):
        headers = {"Cache-Control": "private, no-store"}
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401, headers=headers)
        if not isinstance(body, dict) or set(body) != {"customer_preference", "expected_revision", "confirmed"}:
            return JSONResponse({"error": "invalid_customer_default"}, status_code=400, headers=headers)
        try:
            result = store.set_customer_default(principal, body["customer_preference"], body["expected_revision"], body["confirmed"])
            return JSONResponse(result, headers=headers)
        except KeyError:
            return JSONResponse({"error": "access_denied"}, status_code=403, headers=headers)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409 if str(exc) == "customer_default_conflict" else 400, headers=headers)

    @app.get("/rules/{rule_version_id}", response_model=wc.RuleDetail)
    def rules_get(rule_version_id: str, request: Request):
        principal = principal_of(request)
        if not principal:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        result = store.get_rule(principal.tenant_id, rule_version_id)
        if result is None:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        return JSONResponse(result)
