"""Resolve address output fields (e.g. Na1) from address-write rules.

Evaluates every matching ``address_write`` rule against a single
``customer.Address`` in priority order.  Later actions for the same field
override earlier values; actions for different fields are accumulated.
"""
from __future__ import annotations

from customer.services.webshop_mapping import CustomerWebshopMappingService
from microtech.models import MicrotechOrderRuleAction
from microtech.rule_engine.execution import RuleExecutionService

ADDRESS_WRITE_TASK = "customer.microtech_postal_address"


class _CompanyContext:
    """Expose an imported business name to postal rules without changing DB data.

    Older Bridge addresses carry the business in ``company`` while imported
    Microtech addresses can carry it in ``name1='Firma', name2=<business>``.
    Rules using ``company`` or ``customer__company`` must see the same business
    in both layouts, even when the persisted company columns are empty.
    """

    def __init__(self, source: object, company_name: str):
        self._source = source
        self._company_name = company_name

    def __getattr__(self, name: str):
        if name == "company":
            company = getattr(self._source, name, "") or ""
            if str(company).strip().casefold() == "firma":
                return self._company_name
            return company or self._company_name
        value = getattr(self._source, name)
        if name == "customer":
            return _CompanyContext(value, self._company_name)
        return value


def resolve_address_fields(address, *, audit_mode: str | None = None) -> dict[str, str]:
    company_name = CustomerWebshopMappingService.company_name_for_address(address=address)
    rule_address = _CompanyContext(address, company_name) if company_name else address
    matches = RuleExecutionService().resolve_matching_rules(
        task_name=ADDRESS_WRITE_TASK,
        phase="before",
        root_instance=rule_address,
        audit_mode=audit_mode,
        audit_subject=f"Anschrift #{getattr(address, 'pk', '') or '?'}",
    )
    return {
        action.field_path: action.value
        for match in matches
        for action in match.actions
        if action.action_type == MicrotechOrderRuleAction.ActionType.SET_FIELD and action.field_path
    }


__all__ = ["resolve_address_fields", "ADDRESS_WRITE_TASK"]
