from __future__ import annotations

import json
import re
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from loguru import logger

from django.core.exceptions import PermissionDenied
from django.db import models, transaction

from core.services import BaseService
from customer.models import Address, Customer
from customer.services.webshop_mapping import CustomerWebshopMappingService
from orders.models import Order

_UUID_RE = re.compile(r"^[0-9a-f]{32}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_MICROTECH_SEARCH_SOURCE = "customer_merge_search"
_MICROTECH_SEARCH_LIMIT = 20
_MICROTECH_NEW_CUSTOMER_THRESHOLD = 900_000


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _detach_previous_customer_keys(addresses, target_number: str) -> None:
    """AnsNr and AnspNr are only meaningful under their original AdrNr."""
    if target_number.isdecimal():
        addresses = addresses.exclude(erp_nr=int(target_number))
    addresses.update(
        erp_nr=None, erp_ans_nr=None, erp_asp_nr=None,
        erp_ans_id=None, erp_asp_id=None, erp_combined_id=None,
    )


def _safe_list(value: Any) -> list:
    """Safely coerce a value into a list of dicts."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        data = value.get("data")
        if isinstance(data, list):
            return data
        return list(value.values())
    return []


def _safe_attrs(item: Any) -> dict:
    """Extract attributes from a Shopware entity (handles both flat and JSON:API)."""
    if not isinstance(item, dict):
        return {}
    return item.get("attributes") or item


def _split_terms(value: Any) -> list[str]:
    """Split a comma-separated field into trimmed, non-empty terms."""
    return [term.strip() for term in _to_str(value).split(",") if term.strip()]


def _has_wildcard(value: Any) -> bool:
    """Whether the value uses the ``?`` placeholder (any character sequence)."""
    return "?" in _to_str(value)


def _wildcard_segments(value: Any) -> list[str]:
    """Literal segments of a ``?``-wildcard term, in order, without empties.

    ``"? Insulation ?"`` -> ``["Insulation"]`` (contains), ``"JACKSON ?"`` ->
    ``["JACKSON"]`` (prefix), ``"?@x.de"`` -> ``["@x.de"]`` (suffix). A plain
    term without ``?`` yields itself, so callers can always match per segment.
    """
    return [segment.strip() for segment in _to_str(value).split("?") if segment.strip()]


class CustomerMergeSearchService(BaseService):
    """Searches for customer data across Django, Shopware 6, and Microtech."""

    def resolve_shopware_customer_id_erp_numbers(self, *, customer_id: str = "") -> list[str]:
        """Resolve exact SW6 customer IDs to their customer numbers."""
        customer_ids = [value for value in _split_terms(customer_id) if _UUID_RE.fullmatch(value)]
        if not customer_ids:
            return []

        try:
            from shopware.services import Criteria, CustomerService, EqualsFilter

            service = CustomerService()
        except Exception as exc:
            logger.warning("Shopware ID resolve setup failed: {}", exc)
            return []

        customer_numbers: list[str] = []

        def add_customer_numbers(response: Any) -> None:
            for item in (response or {}).get("data", []) or []:
                number = _to_str(_safe_attrs(item).get("customerNumber"))
                if number and number not in customer_numbers:
                    customer_numbers.append(number)

        for value in customer_ids[:_MICROTECH_SEARCH_LIMIT]:
            try:
                add_customer_numbers(service.get_by_id(value))
            except Exception as exc:
                logger.warning("Shopware customer ID resolve failed: {}", exc)

        return customer_numbers

    def resolve_django_erp_numbers(
        self,
        *,
        customer_number: str = "",
        email: str = "",
        first_name: str = "",
        last_name: str = "",
        company: str = "",
        street: str = "",
        postal_code: str = "",
        city: str = "",
    ) -> list[str]:
        """Resolve matching customer numbers from the GC-Bridge database."""
        customer_number = _to_str(customer_number)
        email = _to_str(email)
        first_name = _to_str(first_name)
        last_name = _to_str(last_name)
        company = _to_str(company)
        street = _to_str(street)
        postal_code = _to_str(postal_code)
        city = _to_str(city)

        numbers = _split_terms(customer_number)
        filters = models.Q()
        used = False
        if numbers:
            used = True
            number_q = models.Q()
            for number in numbers:
                number_q |= models.Q(erp_nr__iexact=number)
            filters &= number_q
        if email:
            used = True
            if _has_wildcard(email):
                for segment in _wildcard_segments(email):
                    filters &= models.Q(email__icontains=segment) | models.Q(
                        addresses__email__icontains=segment
                    )
            else:
                filters &= models.Q(email__iexact=email) | models.Q(addresses__email__iexact=email)
        for segment in _wildcard_segments(first_name):
            used = True
            filters &= models.Q(addresses__first_name__icontains=segment)
        for segment in _wildcard_segments(last_name):
            used = True
            filters &= models.Q(addresses__last_name__icontains=segment)
        for segment in _wildcard_segments(company):
            used = True
            filters &= models.Q(name__icontains=segment) | models.Q(
                addresses__name1__icontains=segment
            )
        for segment in _wildcard_segments(street):
            used = True
            filters &= models.Q(addresses__street__icontains=segment)
        for segment in _wildcard_segments(postal_code):
            used = True
            filters &= models.Q(addresses__postal_code__icontains=segment)
        for segment in _wildcard_segments(city):
            used = True
            filters &= models.Q(addresses__city__icontains=segment)

        if not used:
            return []

        try:
            return list(
                Customer.objects.filter(filters)
                .distinct()
                .order_by("erp_nr")
                .values_list("erp_nr", flat=True)[:_MICROTECH_SEARCH_LIMIT]
            )
        except Exception as exc:
            logger.error("GC-Bridge customer resolve failed: {}", exc)
            return []

    def resolve_shopware_erp_numbers(
        self,
        *,
        customer_number: str = "",
        email: str = "",
        first_name: str = "",
        last_name: str = "",
        company: str = "",
        street: str = "",
        postal_code: str = "",
        city: str = "",
    ) -> list[str]:
        """Resolve matching customer numbers from Shopware 6.

        Supports comma-separated customer numbers, ``?`` wildcards (matched with
        Shopware ``contains`` filters per literal segment) and a company search.
        """
        try:
            from shopware.services import ContainsFilter, Criteria, CustomerService, EqualsFilter
            from lib_shopware6_api_base import MultiFilter

            criteria = Criteria(limit=_MICROTECH_SEARCH_LIMIT)
            numbers = _split_terms(customer_number)
            if len(numbers) == 1:
                criteria.filter.append(EqualsFilter(field="customerNumber", value=numbers[0]))
            elif numbers:
                criteria.filter.append(
                    MultiFilter(
                        operator="or",
                        queries=[EqualsFilter(field="customerNumber", value=n) for n in numbers],
                    )
                )

            email = _to_str(email)
            if email:
                if _has_wildcard(email):
                    for segment in _wildcard_segments(email):
                        criteria.filter.append(ContainsFilter(field="email", value=segment))
                else:
                    criteria.filter.append(EqualsFilter(field="email", value=email))

            for segment in _wildcard_segments(first_name):
                criteria.filter.append(ContainsFilter(field="firstName", value=segment))
            for segment in _wildcard_segments(last_name):
                criteria.filter.append(ContainsFilter(field="lastName", value=segment))
            for segment in _wildcard_segments(company):
                criteria.filter.append(
                    MultiFilter(
                        operator="or",
                        queries=[
                            ContainsFilter(field="company", value=segment),
                            ContainsFilter(field="addresses.company", value=segment),
                        ],
                    )
                )
            for segment in _wildcard_segments(street):
                criteria.filter.append(ContainsFilter(field="addresses.street", value=segment))
            for segment in _wildcard_segments(postal_code):
                criteria.filter.append(ContainsFilter(field="addresses.zipcode", value=segment))
            for segment in _wildcard_segments(city):
                criteria.filter.append(ContainsFilter(field="addresses.city", value=segment))

            if not criteria.filter:
                return []

            response = CustomerService().request_post("/search/customer", payload=criteria)
        except Exception as exc:
            logger.warning("Shopware customer resolve failed: {}", exc)
            return []

        customer_numbers: list[str] = []
        for item in (response or {}).get("data", []) or []:
            resolved = _to_str(_safe_attrs(item).get("customerNumber"))
            if resolved and resolved not in customer_numbers:
                customer_numbers.append(resolved)
        return customer_numbers

    def resolve_query(self, term: str) -> list[str]:
        """Resolve ERP numbers locally and in Shopware.

        Microtech is queried separately through the Sentinel so the admin request
        never performs a blocking dataset read.
        """
        term = term.strip()
        if not term:
            return []

        # 1) Numeric → treat as ERP-Nr directly
        if term.isdigit():
            return [term]

        # 2) UUID → look up in Django and Shopware
        if _UUID_RE.match(term):
            erp_nrs: set[str] = set()
            # Django lookup
            cust = Customer.objects.filter(api_id=term).first()
            if cust:
                erp_nrs.add(cust.erp_nr)
            # Shopware lookup
            try:
                from shopware.services import CustomerService
                service = CustomerService()
                response = service.get_by_id(term)
                for item in (response or {}).get("data", []) or []:
                    attrs = _safe_attrs(item)
                    cn = _to_str(attrs.get("customerNumber"))
                    if cn:
                        erp_nrs.add(cn)
            except Exception as exc:
                logger.warning("Shopware UUID resolve failed for {}: {}", term, exc)
            return sorted(erp_nrs) if erp_nrs else [term]

        # 3) ERP number, customer name or contact person → Django + Shopware
        erp_nrs: set[str] = set()
        for cust in Customer.objects.filter(
            models.Q(erp_nr__iexact=term)
            | models.Q(name__icontains=term)
            | models.Q(email__icontains=term)
            | models.Q(addresses__first_name__icontains=term)
            | models.Q(addresses__last_name__icontains=term)
        ).distinct()[:_MICROTECH_SEARCH_LIMIT]:
            erp_nrs.add(cust.erp_nr)

        try:
            from shopware.services import CustomerService

            service = CustomerService()

            # Shopware 6 customerNumber is an explicit search key. Resolve it
            # before performing the fuzzy first-/last-name search.
            customer_number_response = service.get_by_customer_number(term)
            for item in (customer_number_response or {}).get("data", []) or []:
                attrs = _safe_attrs(item)
                customer_number = _to_str(attrs.get("customerNumber"))
                if customer_number:
                    erp_nrs.add(customer_number)

            response = service.search_by_name(term, limit=_MICROTECH_SEARCH_LIMIT)
            for item in (response or {}).get("data", []) or []:
                attrs = _safe_attrs(item)
                customer_number = _to_str(attrs.get("customerNumber"))
                if customer_number:
                    erp_nrs.add(customer_number)
        except Exception as exc:
            logger.warning("Shopware name resolve failed for '{}': {}", term, exc)
        return sorted(erp_nrs)

    def start_microtech_resolution_search(
        self,
        term: str = "",
        *,
        customer_number: str = "",
        email: str = "",
        first_name: str = "",
        last_name: str = "",
        company: str = "",
    ) -> list[dict[str, Any]]:
        """Queue exact Microtech lookups for known, existing customer numbers only.

        E-mail, company and name criteria are resolved exclusively in SW6 and
        GC-Bridge. Their AdrNr results are handed here as ``customer_number``;
        this prevents wildcard or broad GraphQL searches in Microtech.
        """
        del email, first_name, last_name, company
        numbers = _split_terms(customer_number) or _split_terms(term)
        jobs: list[dict[str, Any]] = []
        for number in self.microtech_candidate_numbers(numbers):
            result = self.start_microtech_customer_search(number, purpose="resolve")
            if not result.get("error") and not result.get("skipped"):
                jobs.append({"job_id": result["job_id"], "search_kind": "customer"})
        return jobs

    @staticmethod
    def is_microtech_existing_customer_number(value: Any) -> bool:
        """Whether an AdrNr can exist in Microtech rather than being a new customer."""
        number = _to_str(value)
        return number.isdigit() and int(number) < _MICROTECH_NEW_CUSTOMER_THRESHOLD

    @classmethod
    def microtech_candidate_numbers(cls, numbers: list[str]) -> list[str]:
        """Return unique existing AdrNr values which may be fetched from Microtech."""
        candidates: list[str] = []
        for number in numbers:
            number = _to_str(number)
            if cls.is_microtech_existing_customer_number(number) and number not in candidates:
                candidates.append(number)
        return candidates

    def _submit_address_records_search(self, term: str) -> list[dict[str, Any]]:
        """Queue a Microtech contains search on AdrNr, names and company (Na1)."""
        term = _to_str(term)
        if not term:
            return []
        try:
            from microtech.models import MicrotechGraphQLJob
            from microtech.services import MicrotechGraphQLClientService, MicrotechJobSentinelService

            client = MicrotechGraphQLClientService()
            job = MicrotechJobSentinelService().submit_wrapper_job(
                kind=MicrotechGraphQLJob.Kind.DATASET_RECORDS,
                operation="searchAddressRecords",
                submit=lambda: client.submit_search_address_records(term, _MICROTECH_SEARCH_LIMIT),
                request_payload={"search_term": term, "limit_per_dataset": _MICROTECH_SEARCH_LIMIT},
                context={
                    "source": _MICROTECH_SEARCH_SOURCE,
                    "purpose": "resolve",
                    "search_kind": "address_records",
                    "search_criteria": {"search_term": term},
                },
                continuation="",
                next_step="Warte auf Microtech-Suche.",
                delete_after_completion=False,
            )
        except Exception as exc:
            logger.warning("Microtech address search submit failed: {}", exc)
            return []
        return [{"job_id": job.pk, "search_kind": "address_records"}]

    @staticmethod
    def _microtech_resolution_requests(term: str) -> list[tuple[str, dict[str, Any]]]:
        """Return indexed DatasetReadInput payloads for a free-form name search."""
        prefix_end = f"{term}\uffff"
        quoted_term = term.replace("'", "''")
        return [
            (
                "suchbegriff",
                {
                    "dataset": "Adressen",
                    "indexField": "SuchBeg",
                    "range": {
                        "fromValues": [term, ""],
                        "toValues": [prefix_end, "\uffff"],
                    },
                    "fields": ["AdrNr", "AdrId", "SuchBeg", "Na1", "EMail1", "Status"],
                    "limit": _MICROTECH_SEARCH_LIMIT,
                },
            ),
            (
                "nachname",
                {
                    "dataset": "Ansprechpartner",
                    "indexField": "NNa",
                    "range": {
                        "fromValues": [term, ""],
                        "toValues": [prefix_end, "\uffff"],
                    },
                    "fields": ["AdrNr", "AnsNr", "AspNr", "VNa", "NNa", "EMail1"],
                    "limit": _MICROTECH_SEARCH_LIMIT,
                },
            ),
            (
                "vorname",
                {
                    "dataset": "Ansprechpartner",
                    "indexField": "NNa",
                    "range": {
                        "fromValues": ["", ""],
                        "toValues": ["\uffff", "\uffff"],
                    },
                    "filter": f"VNa = '{quoted_term}'",
                    "fields": ["AdrNr", "AnsNr", "AspNr", "VNa", "NNa", "EMail1"],
                    "limit": _MICROTECH_SEARCH_LIMIT,
                },
            ),
        ]

    def start_microtech_customer_search(
        self,
        erp_nr: str,
        *,
        purpose: str = "customer",
    ) -> dict[str, Any]:
        """Queue a typed ``requestCustomer`` read through the Sentinel."""
        erp_nr = _to_str(erp_nr)
        if not erp_nr:
            return {"error": "ERP-Nummer erforderlich."}
        if not self.is_microtech_existing_customer_number(erp_nr):
            return {"skipped": True}

        try:
            from microtech.models import MicrotechGraphQLJob
            from microtech.services import MicrotechGraphQLClientService, MicrotechJobSentinelService

            client = MicrotechGraphQLClientService()
            job = MicrotechJobSentinelService().submit_wrapper_job(
                kind=MicrotechGraphQLJob.Kind.CUSTOMER_READ,
                operation="requestCustomer",
                submit=lambda: client.submit_request_customer(erp_nr),
                request_payload={"customerNumber": erp_nr},
                context={
                    "source": _MICROTECH_SEARCH_SOURCE,
                    "purpose": purpose,
                    "erp_nr": erp_nr,
                },
                continuation="",
                next_step="Warte auf Microtech-Kundensuche.",
                delete_after_completion=False,
            )
        except Exception as exc:
            logger.error("Microtech customer search submit failed for {}: {}", erp_nr, exc)
            return {"error": str(exc)}
        return {"job_id": job.pk}

    def get_microtech_search_job_status(self, job_id: int) -> dict[str, Any]:
        """Return a public, merge-search-specific view of a Sentinel job."""
        from microtech.models import MicrotechGraphQLJob

        job = MicrotechGraphQLJob.objects.filter(pk=job_id).first()
        if not job or (job.context or {}).get("source") != _MICROTECH_SEARCH_SOURCE:
            return {"job_id": job_id, "state": "failed", "error": "Microtech-Suchauftrag nicht gefunden."}

        if job.status in {
            MicrotechGraphQLJob.Status.QUEUED,
            MicrotechGraphQLJob.Status.SUBMITTED,
            MicrotechGraphQLJob.Status.RUNNING,
            MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
        }:
            return {
                "job_id": job.pk,
                "state": "pending",
                "message": self._microtech_wait_message(job.status, job.operation),
            }

        if job.status != MicrotechGraphQLJob.Status.SUCCEEDED:
            return {
                "job_id": job.pk,
                "state": "failed",
                "error": job.error_message or "Microtech-Suche fehlgeschlagen.",
                "message": "Die Suche in Microtech konnte nicht abgeschlossen werden.",
            }

        if job.kind == MicrotechGraphQLJob.Kind.DATASET_RECORDS:
            if job.operation == "searchCustomers":
                customers = self._microtech_customers_from_search_result(job.result_payload or {})
                return {
                    "job_id": job.pk,
                    "state": "succeeded",
                    "message": f"{len(customers)} passende Kunden in Microtech gefunden.",
                    "result_count": len(customers),
                    "customers": customers,
                }
            if job.operation == "searchAddressRecords":
                erp_nrs = self._erp_numbers_from_address_search_result(job.result_payload or {})
                return {
                    "job_id": job.pk,
                    "state": "succeeded",
                    "message": f"{len(erp_nrs)} passende Kundennummern in Microtech gefunden.",
                    "result_count": len(erp_nrs),
                    "erp_nrs": erp_nrs,
                }
            erp_nrs = self._erp_numbers_from_dataset_result(job.result_payload or {})
            return {
                "job_id": job.pk,
                "state": "succeeded",
                "message": f"{len(erp_nrs)} passende Kundennummern in Microtech gefunden.",
                "result_count": len(erp_nrs),
                "erp_nrs": erp_nrs,
            }
        if job.kind == MicrotechGraphQLJob.Kind.CUSTOMER_READ:
            customer = self._microtech_customer_from_result(job.result_payload or {})
            if (job.context or {}).get("purpose") == "resolve":
                return {
                    "job_id": job.pk,
                    "state": "succeeded",
                    "message": f"{1 if customer else 0} passende Kunden in Microtech gefunden.",
                    "result_count": 1 if customer else 0,
                    "customers": [customer] if customer else [],
                }
            return {
                "job_id": job.pk,
                "state": "succeeded",
                "message": "Kundendaten aus Microtech geladen.",
                "data": customer,
            }
        return {"job_id": job.pk, "state": "failed", "error": "Ungültiger Microtech-Suchauftrag."}

    @staticmethod
    def _microtech_wait_message(status: str, operation: str) -> str:
        """Explain a running Microtech job without exposing internal job jargon."""
        if operation == "searchCustomers":
            if status == "queued":
                return "Die Suche in Microtech wird vorbereitet."
            if status in {"submitted", "running"}:
                return "Microtech prüft Kundennummer, E-Mail und Namen."
            return (
                "Microtech durchsucht die Kundendaten. Weitere passende Kunden "
                "werden automatisch ergänzt."
            )
        return "Die Kundendaten aus Microtech werden noch geladen."

    @staticmethod
    def _erp_numbers_from_dataset_result(result: dict[str, Any]) -> list[str]:
        erp_nrs: list[str] = []
        for record in result.get("records") or []:
            if not isinstance(record, dict):
                continue
            erp_nr = _to_str(record.get("AdrNr"))
            if erp_nr and erp_nr not in erp_nrs:
                erp_nrs.append(erp_nr)
        return erp_nrs

    @staticmethod
    def _erp_numbers_from_address_search_result(result: dict[str, Any]) -> list[str]:
        """Collect unique AdrNr values from a ``searchAddressRecords`` result."""
        erp_nrs: list[str] = []
        for dataset in result.get("datasets") or []:
            if not isinstance(dataset, dict):
                continue
            for record in dataset.get("records") or []:
                if not isinstance(record, dict):
                    continue
                erp_nr = _to_str(record.get("adrNr") or record.get("AdrNr"))
                if erp_nr and erp_nr not in erp_nrs:
                    erp_nrs.append(erp_nr)
        return erp_nrs

    @staticmethod
    def _microtech_customers_from_search_result(result: dict[str, Any]) -> list[dict[str, Any]]:
        """Normalize all customers from a direct poll or GraphQL webhook payload."""
        customers: list[dict[str, Any]] = []
        seen_erp_numbers: set[str] = set()
        for raw_customer in CustomerMergeSearchService._find_microtech_customers(result):
            customer = CustomerMergeSearchService._microtech_customer_from_result({"customer": raw_customer})
            erp_nr = _to_str((customer or {}).get("erp_nr"))
            if customer is not None and erp_nr and erp_nr not in seen_erp_numbers:
                customers.append(customer)
                seen_erp_numbers.add(erp_nr)
        return customers

    @staticmethod
    def _microtech_postal_roles(customer: dict, address: dict) -> tuple[dict[str, bool], list[str]]:
        """Use the same address roles for display and edits, including AnsNr 0."""
        roles = {}
        conflicts = []
        for role, flag, field, label in (
            ("is_shipping", "isDefaultShipping", "defaultShippingAddressNumber", "Lieferanschrift"),
            ("is_invoice", "isDefaultBilling", "defaultBillingAddressNumber", "Rechnungsanschrift"),
        ):
            number = _to_str(customer.get(field))
            roles[role] = (
                number == _to_str(address.get("addressSubNumber")) if number else bool(address.get(flag))
            )
            if number and flag in address and roles[role] != bool(address[flag]):
                conflicts.append(label)
        return roles, conflicts

    @staticmethod
    def _microtech_customer_from_result(result: dict[str, Any]) -> dict[str, Any] | None:
        customer = CustomerMergeSearchService._find_microtech_customer(result)
        if not isinstance(customer, dict):
            return None

        addresses = []
        for address in customer.get("addresses") or []:
            if not isinstance(address, dict):
                continue
            contacts = [contact for contact in address.get("contacts") or [] if isinstance(contact, dict)]
            defaults = [item for item in contacts if item.get("isDefault") is True]
            contact = defaults[0] if len(defaults) == 1 else contacts[0] if len(contacts) == 1 else {}
            roles, conflicts = CustomerMergeSearchService._microtech_postal_roles(customer, address)
            addresses.append(
                {
                    "ans_id": address.get("addressNumber"),
                    "ans_nr": address.get("addressSubNumber"),
                    "contact_numbers": [item["contactNumber"] for item in contacts if item.get("contactNumber") is not None],
                    "contacts": [
                        {
                            "asp_nr": item.get("contactNumber"),
                            "title": _to_str(item.get("salutation")),
                            "first_name": _to_str(item.get("firstName")),
                            "last_name": _to_str(item.get("lastName")),
                            "email": _to_str(item.get("email")),
                            "phone": _to_str(item.get("phone")),
                            "is_default": item.get("isDefault") is True,
                        }
                        for item in contacts
                    ],
                    "name1": _to_str(address.get("name1")),
                    "name2": _to_str(address.get("name2")),
                    "name3": _to_str(address.get("name3")),
                    "street": _to_str(address.get("street")),
                    "postal_code": _to_str(address.get("zipCode")),
                    "city": _to_str(address.get("city")),
                    "country_code": _to_str(address.get("country")),
                    "email": _to_str(address.get("email")) or (_to_str(contact.get("email")) if len(contacts) == 1 else ""),
                    "firstName": _to_str(contact.get("firstName")),
                    "lastName": _to_str(contact.get("lastName")),
                    "phone": _to_str(address.get("phone")) or (_to_str(contact.get("phone")) if len(contacts) == 1 else ""),
                    **roles,
                    "role_conflicts": conflicts,
                }
            )

        first_name = _to_str(customer.get("firstName"))
        last_name = _to_str(customer.get("lastName"))
        customer_name = _to_str(customer.get("name1"))
        if customer_name.casefold() == "firma":
            customer_name = _to_str(customer.get("name2")) or customer_name
        return {
            "erp_nr": _to_str(customer.get("customerNumber")),
            "name": customer_name or f"{first_name} {last_name}".strip(),
            "email": _to_str(customer.get("email")),
            "erp_id": customer.get("erpAddressNumber"),
            "status": _to_str(customer.get("source")),
            "addresses": addresses,
        }

    @staticmethod
    def _find_microtech_customer(payload: Any) -> dict[str, Any] | None:
        """Find a customer in a direct poll result or a GraphQL webhook payload."""
        if not isinstance(payload, dict):
            return None

        customer = payload.get("customer")
        if isinstance(customer, dict):
            return customer

        for value in payload.values():
            customer = CustomerMergeSearchService._find_microtech_customer(value)
            if customer is not None:
                return customer
        return None

    @staticmethod
    def _find_microtech_customers(payload: Any) -> list[dict[str, Any]]:
        """Find a customer list in a direct poll result or GraphQL webhook payload."""
        if not isinstance(payload, dict):
            return []

        customers = payload.get("customers")
        if isinstance(customers, list):
            return [customer for customer in customers if isinstance(customer, dict)]

        for value in payload.values():
            found = CustomerMergeSearchService._find_microtech_customers(value)
            if found:
                return found
        return []

    def search_django(
        self,
        erp_nr: str,
        *,
        shopware_customer_id: str = "",
    ) -> dict[str, Any] | None:
        """Return the local customer for a comparison row.

        A local customer's ERP number can differ from Shopware's customer
        number while its Shopware ID is still the authoritative mapping.  In
        that case a row initiated from Shopware must be able to show the local
        record after an address import as well.
        """
        try:
            customer = Customer.objects.filter(erp_nr=erp_nr).first()
            if not customer and shopware_customer_id:
                customer = Customer.objects.filter(
                    api_id__iexact=shopware_customer_id.strip(),
                ).first()
            if not customer:
                return None
            addresses = list(
                customer.addresses.all().values(
                    "id", "erp_ans_id", "erp_ans_nr", "company", "name1", "name2", "name3",
                    "street", "postal_code", "city", "country_code", "email",
                    "first_name", "last_name", "phone", "is_shipping", "is_invoice",
                    "api_id", "erp_nr", "erp_combined_id", "erp_asp_id", "erp_asp_nr",
                )
            )
            orders = list(
                customer.orders.all().values(
                    "id", "api_id", "order_number", "total_price", "order_state",
                    "purchase_date",
                )
            )
            return {
                "id": customer.id,
                "erp_nr": customer.erp_nr,
                "erp_id": customer.erp_id,
                "name": customer.name,
                "email": customer.email,
                "api_id": customer.api_id,
                "vat_id": customer.vat_id,
                "is_gross": customer.is_gross,
                "addresses": addresses,
                "orders": orders,
            }
        except Exception as exc:
            logger.error("Django search failed for {}: {}", erp_nr, exc)
            return {"error": str(exc)}

    def search_shopware(self, erp_nr: str) -> dict[str, Any] | None:
        try:
            from shopware.services import CustomerService
            service = CustomerService()
            response = service.get_by_customer_number(erp_nr)
            data = (response or {}).get("data", []) or []
            if not data:
                return None
            customer = data[0]
            attrs = _safe_attrs(customer)
            default_billing_id = _to_str(attrs.get("defaultBillingAddressId"))
            default_shipping_id = _to_str(attrs.get("defaultShippingAddressId"))
            addresses = []
            for addr in _safe_list(attrs.get("addresses")):
                a = _safe_attrs(addr)
                country = _safe_attrs(a.get("country")) if isinstance(a.get("country"), dict) else {}
                country_a = _safe_attrs(country) if country else {}
                salutation = _safe_attrs(a.get("salutation")) if isinstance(a.get("salutation"), dict) else {}
                address_id = _to_str(addr.get("id") or a.get("id"))
                addresses.append({
                    "id": address_id,
                    "salutation": _to_str(salutation.get("displayName")),
                    "title": _to_str(a.get("title")),
                    "firstName": a.get("firstName", ""),
                    "lastName": a.get("lastName", ""),
                    "company": a.get("company", ""),
                    "department": a.get("department", ""),
                    "street": a.get("street", ""),
                    "zipcode": a.get("zipcode", ""),
                    "city": a.get("city", ""),
                    "countryIso": country_a.get("iso", ""),
                    "email": a.get("email") or "",
                    "phoneNumber": a.get("phoneNumber") or "",
                    "phone": a.get("phoneNumber", ""),
                    "is_shipping": address_id == default_shipping_id,
                    "is_invoice": address_id == default_billing_id,
                })

            return {
                "id": customer.get("id") or attrs.get("id", ""),
                "customerNumber": attrs.get("customerNumber", ""),
                "email": attrs.get("email", ""),
                "firstName": attrs.get("firstName", ""),
                "lastName": attrs.get("lastName", ""),
                "company": attrs.get("company", ""),
                "updatedAt": attrs.get("updatedAt", ""),
                "lastLogin": attrs.get("lastLogin", ""),
                "addresses": addresses,
            }
        except Exception as exc:
            logger.error("Shopware search failed for {}: {}", erp_nr, exc)
            return {"error": str(exc)}

class CustomerMergeService(BaseService):
    """Merges two Django customers: moves orders/addresses from source to target."""

    def merge_customers(
        self,
        *,
        target_erp_nr: str,
        source_erp_nr: str,
        address_mapping: dict[str, str | None],
        merge_shopware_orders: bool = True,
    ) -> dict[str, Any]:
        target = Customer.objects.filter(erp_nr=target_erp_nr).first()
        source = Customer.objects.filter(erp_nr=source_erp_nr).first()
        if not target:
            raise ValueError(f"Ziel-Kunde {target_erp_nr} nicht in Django gefunden.")
        if not source:
            raise ValueError(f"Quell-Kunde {source_erp_nr} nicht in Django gefunden.")
        if target.pk == source.pk:
            raise ValueError("Ziel- und Quell-Kunde sind identisch.")

        # An order can already belong to the target while its address still
        # belongs to the source. Deleting that address would silently SET_NULL
        # the order's billing/shipping FK and block the Microtech export.
        referenced_address_ids = set(
            Order.objects.filter(billing_address__customer=source)
            .values_list("billing_address_id", flat=True)
        ) | set(
            Order.objects.filter(shipping_address__customer=source)
            .values_list("shipping_address_id", flat=True)
        )
        mapped_address_ids = {
            str(address_id) for address_id, action in address_mapping.items() if action not in (None, "")
        }
        missing_mapping = sorted({str(address_id) for address_id in referenced_address_ids} - mapped_address_ids)
        if missing_mapping:
            raise ValueError(
                "Quellanschrift ist noch an einer Bestellung verknüpft. "
                "Bitte diese Anschrift beim Merge zuordnen oder als neue Adresse übernehmen: "
                + ", ".join(missing_mapping)
            )

        log = []
        def _log(msg: str) -> None:
            logger.info("MERGE| {}", msg)
            log.append(msg)

        result = {
            "orders_moved": 0,
            "addresses_moved": 0,
            "shopware_orders_moved": 0,
            "password_source": None,
            "errors": [],
            "log": log,
        }

        _log(f"START: target={target_erp_nr} (pk={target.pk}, api_id={target.api_id}), "
             f"source={source_erp_nr} (pk={source.pk}, api_id={source.api_id})")
        _log(f"address_mapping={address_mapping}, merge_shopware_orders={merge_shopware_orders}")

        # Source addresses before merge
        src_addrs = list(source.addresses.all())
        tgt_addrs = list(target.addresses.all())
        _log(f"Source hat {len(src_addrs)} Adressen: {[(a.pk, a.street, a.postal_code, a.city) for a in src_addrs]}")
        _log(f"Target hat {len(tgt_addrs)} Adressen: {[(a.pk, a.street, a.postal_code, a.city) for a in tgt_addrs]}")

        # Determine which Shopware customer has the newer password
        password_winner = self._determine_password_winner(target, source)
        result["password_source"] = password_winner
        _log(f"Password winner: {password_winner}")

        # Move orders in Django
        source_orders = list(Order.objects.filter(customer=source).values_list("pk", flat=True))
        _log(f"Django Orders von source: {source_orders}")
        orders_moved = Order.objects.filter(customer=source).update(customer=target)
        result["orders_moved"] = orders_moved
        _log(f"Django Orders verschoben: {orders_moved}")

        # Move/merge addresses
        _log(f"Starte Adress-Merge mit mapping: {address_mapping}")
        result["addresses_moved"] = self._merge_addresses(
            target=target,
            source=source,
            address_mapping=address_mapping,
            _log=_log,
        )
        _log(f"Adressen verschoben/gemergt: {result['addresses_moved']}")

        # Check addresses after merge
        tgt_addrs_after = list(target.addresses.all())
        _log(f"Target Adressen nach Merge: {len(tgt_addrs_after)} — "
             f"{[(a.pk, a.street, a.postal_code, a.city, a.api_id) for a in tgt_addrs_after]}")
        src_addrs_after = list(source.addresses.all())
        _log(f"Source Adressen nach Merge (sollte leer/reduziert sein): {len(src_addrs_after)} — "
             f"{[(a.pk, a.street, a.postal_code, a.city) for a in src_addrs_after]}")

        # Move orders in Shopware
        if merge_shopware_orders and source.api_id and target.api_id:
            _log(f"Shopware Orders verschieben: source_sw={source.api_id} -> target_sw={target.api_id}")
            sw_moved, sw_errors = self._move_shopware_orders(
                target_sw_id=target.api_id,
                source_sw_id=source.api_id,
            )
            result["shopware_orders_moved"] = sw_moved
            result["errors"].extend(sw_errors)
            _log(f"Shopware Orders verschoben: {sw_moved}, Fehler: {sw_errors}")
        else:
            _log(f"Shopware Orders uebersprungen (merge_sw={merge_shopware_orders}, "
                 f"source.api_id={source.api_id}, target.api_id={target.api_id})")

        # Update Shopware password/email if needed
        if password_winner == "source" and source.api_id and target.api_id:
            _log("Kopiere Shopware-Login von source nach target")
            try:
                self._copy_shopware_login(
                    from_sw_id=source.api_id,
                    to_sw_id=target.api_id,
                )
                _log("Shopware-Login kopiert")
            except Exception as exc:
                result["errors"].append(f"Passwort-Kopie fehlgeschlagen: {exc}")
                _log(f"Shopware-Login Fehler: {exc}")

        _log("Merge abgeschlossen (Loeschen erfolgt manuell)")
        _log(f"FERTIG: result={result}")
        return result

    def _determine_password_winner(self, target: Customer, source: Customer) -> str:
        if not target.api_id or not source.api_id:
            return "target"
        try:
            from shopware.services import CustomerService
            service = CustomerService()
            target_data = service.get_by_id(target.api_id)
            source_data = service.get_by_id(source.api_id)

            def _get_timestamp(resp):
                data = (resp or {}).get("data", []) or []
                if not data:
                    return ""
                attrs = _safe_attrs(data[0])
                return attrs.get("updatedAt") or attrs.get("lastLogin") or ""

            target_ts = _get_timestamp(target_data)
            source_ts = _get_timestamp(source_data)
            return "source" if source_ts > target_ts else "target"
        except Exception as exc:
            logger.warning("Could not determine password winner: {}. Using target.", exc)
            return "target"

    def _merge_addresses(
        self,
        *,
        target: Customer,
        source: Customer,
        address_mapping: dict[str, str | None],
        _log=None,
    ) -> int:
        if _log is None:
            _log = lambda msg: logger.info("MERGE| {}", msg)

        moved = 0
        _log(f"_merge_addresses: mapping hat {len(address_mapping)} Eintraege")
        for src_addr_id_str, action in address_mapping.items():
            _log(f"  Mapping: src_addr_id={src_addr_id_str}, action={action!r}")
            try:
                src_addr = Address.objects.get(pk=int(src_addr_id_str), customer=source)
            except Address.DoesNotExist:
                _log(f"  -> src_addr {src_addr_id_str} nicht gefunden bei source (pk={source.pk})")
                continue

            _log(f"  -> src_addr gefunden: pk={src_addr.pk}, street={src_addr.street}, "
                 f"zip={src_addr.postal_code}, city={src_addr.city}, api_id={src_addr.api_id}")

            if action is None or action == "":
                _log("  -> action=verwerfen, uebersprungen")
                continue
            elif action == "new":
                old_customer_pk = src_addr.customer_id
                moving = Address.objects.filter(pk=src_addr.pk, customer=source)
                _detach_previous_customer_keys(moving, target.erp_nr)
                moving.update(
                    customer=target,
                    is_shipping=src_addr.is_shipping and not target.addresses.filter(is_shipping=True).exists(),
                    is_invoice=src_addr.is_invoice and not target.addresses.filter(is_invoice=True).exists(),
                )
                moved += 1
                _log(f"  -> als neue Adresse verschoben (customer {old_customer_pk} -> {target.pk})")
            else:
                try:
                    tgt_addr = Address.objects.get(pk=int(action), customer=target)
                    _log(f"  -> ueberschreibe target_addr pk={tgt_addr.pk} "
                         f"(street={tgt_addr.street}, zip={tgt_addr.postal_code})")
                    for field in (
                        "company", "name1", "name2", "name3", "department", "street",
                        "postal_code", "city", "country_code", "email",
                        "title", "first_name", "last_name", "phone",
                    ):
                        setattr(tgt_addr, field, getattr(src_addr, field))
                    tgt_addr.save()
                    Order.objects.filter(billing_address=src_addr).update(billing_address=tgt_addr)
                    Order.objects.filter(shipping_address=src_addr).update(shipping_address=tgt_addr)
                    src_addr.delete()
                    moved += 1
                    _log(f"  -> target_addr aktualisiert, src_addr geloescht")
                except Address.DoesNotExist:
                    _log(f"  -> target_addr {action} nicht gefunden bei target (pk={target.pk})")
                    continue
        _log(f"_merge_addresses fertig: {moved} verschoben/gemergt")
        return moved

    def _move_shopware_orders(
        self, *, target_sw_id: str, source_sw_id: str
    ) -> tuple[int, list[str]]:
        moved = 0
        errors = []
        try:
            from shopware.services import Criteria, EqualsFilter, OrderService
            order_service = OrderService()
            criteria = Criteria(limit=500)
            criteria.associations["orderCustomer"] = Criteria()
            criteria.filter.append(
                EqualsFilter(field="orderCustomer.customerId", value=source_sw_id)
            )
            response = order_service.request_post("/search/order", payload=criteria)
            orders = (response or {}).get("data", []) or []

            for order in orders:
                order_id = order.get("id") or _safe_attrs(order).get("id")
                if not order_id:
                    continue
                oc = order.get("orderCustomer") or {}
                if isinstance(oc, dict):
                    oc_data = oc.get("data") or oc
                else:
                    oc_data = {}
                oc_attrs = _safe_attrs(oc_data)
                oc_id = oc_data.get("id") or oc_attrs.get("id")
                if not oc_id:
                    errors.append(f"Order {order_id}: orderCustomer ID nicht gefunden")
                    continue
                try:
                    order_service.request_patch(
                        f"/order-customer/{oc_id}",
                        payload={"customerId": target_sw_id},
                    )
                    moved += 1
                except Exception as exc:
                    errors.append(f"Order {order_id}: {exc}")
        except Exception as exc:
            errors.append(f"Shopware order migration failed: {exc}")
        return moved, errors

    def _copy_shopware_login(self, *, from_sw_id: str, to_sw_id: str) -> None:
        from shopware.services import CustomerService
        service = CustomerService()
        source_resp = service.get_by_id(from_sw_id)
        source_data = (source_resp or {}).get("data", []) or []
        if not source_data:
            raise ValueError("Source Shopware customer not found.")
        source_attrs = _safe_attrs(source_data[0])
        source_email = source_attrs.get("email", "")
        if source_email:
            service.update_customer(to_sw_id, {"email": source_email})
            logger.info("Shopware: copied email {} from {} to {}", source_email, from_sw_id, to_sw_id)


class CustomerDeleteService(BaseService):
    """Deletes a customer from one explicitly selected system."""

    def delete_django(self, erp_nr: str) -> dict[str, Any]:
        customer = Customer.objects.filter(erp_nr=erp_nr).first()
        if not customer:
            raise ValueError(f"Kunde {erp_nr} nicht in Django gefunden.")

        addr_count = customer.addresses.count()
        order_count = customer.orders.count()
        if order_count:
            raise ValueError(
                f"Kunde {erp_nr} hat noch {order_count} Bestellungen in Django. "
                f"Bitte zuerst Bestellungen verschieben (Merge)."
            )

        if Order.objects.filter(
            models.Q(billing_address__customer=customer)
            | models.Q(shipping_address__customer=customer)
        ).exists():
            raise ValueError(
                f"Kunde {erp_nr} hat noch Anschriften, die von Bestellungen verwendet werden. "
                "Bitte zuerst die Rechnungs- und Lieferanschriften der Bestellungen umstellen."
            )

        label = f"{customer.erp_nr} ({customer.name})"
        customer.delete()
        logger.info("Deleted Django customer {} ({} addresses)", label, addr_count)
        return {"deleted": label, "addresses_deleted": addr_count}

    def delete_shopware(self, erp_nr: str) -> dict[str, Any]:
        customer = Customer.objects.filter(erp_nr=erp_nr).first()
        sw_id = customer.api_id if customer else None

        if not sw_id:
            # Try to find directly in Shopware by customerNumber
            from shopware.services import CustomerService
            service = CustomerService()
            response = service.get_by_customer_number(erp_nr)
            data = (response or {}).get("data", []) or []
            if not data:
                raise ValueError(f"Kunde {erp_nr} nicht in Shopware gefunden.")
            sw_id = _to_str(_safe_attrs(data[0]).get("id") or data[0].get("id"))

        if not sw_id:
            raise ValueError(f"Keine Shopware-ID fuer Kunde {erp_nr}.")

        from shopware.services import CustomerService
        service = CustomerService()
        service.request_delete(f"/customer/{sw_id}")

        # Clear api_id in Django if customer exists
        if customer and customer.api_id == sw_id:
            customer.api_id = ""
            customer.save(update_fields=["api_id", "updated_at"])

        logger.info("Deleted Shopware customer {} (sw_id={})", erp_nr, sw_id)
        return {"deleted_sw_id": sw_id}

    def delete_microtech(self, erp_nr: str) -> dict[str, Any]:
        erp_nr = _to_str(erp_nr)
        if not erp_nr:
            raise ValueError("AdrNr erforderlich.")

        from microtech.services import microtech_connection

        with microtech_connection() as client:
            result = client.delete_customer(erp_nr)
        if result.get("deleted") is not True:
            raise ValueError("Microtech hat die Kundenlöschung nicht bestätigt.")

        logger.info("Deleted Microtech customer AdrNr={}", erp_nr)
        return {"deleted_erp_nr": erp_nr}


class CustomerIdUpdateService(BaseService):
    """Updates local customer fields and external identifiers with scoped validation."""

    def update_django_name(self, customer_id: int, new_name: str) -> dict[str, str]:
        """Change only the display name stored in GC-Bridge."""
        customer = Customer.objects.filter(pk=customer_id).first()
        if not customer:
            raise ValueError("Kunde nicht gefunden.")

        new_name = _to_str(new_name)
        if not new_name:
            raise ValueError("Name darf nicht leer sein.")
        if len(new_name) > 255:
            raise ValueError("Name darf höchstens 255 Zeichen lang sein.")

        old_name = customer.name
        customer.name = new_name
        customer.save(update_fields=["name", "updated_at"])
        logger.info("GC-Bridge customer name changed: customer={} {} -> {}", customer.pk, old_name, new_name)
        return {"old_name": old_name, "new_name": new_name}

    def update_shopware_customer_number(
        self, shopware_id: str, new_customer_number: str
    ) -> dict[str, Any]:
        """Change a Shopware customer number without requiring a local Django record."""
        shopware_id = _to_str(shopware_id)
        new_customer_number = _to_str(new_customer_number)
        if not shopware_id:
            raise ValueError("Shopware-ID darf nicht leer sein.")
        if not new_customer_number:
            raise ValueError("Kundennummer darf nicht leer sein.")

        from shopware.services import CustomerService

        service = CustomerService()
        response = service.get_by_customer_number(new_customer_number)
        for item in (response or {}).get("data", []) or []:
            item_id = _to_str(item.get("id") or _safe_attrs(item).get("id"))
            if item_id and item_id != shopware_id:
                raise ValueError(
                    f"Shopware: customerNumber {new_customer_number} wird bereits "
                    f"von Kunde {item_id} verwendet."
                )

        service.update_customer_number(shopware_id, new_customer_number)
        logger.info(
            "Shopware customer number changed: customer={} number={}",
            shopware_id,
            new_customer_number,
        )
        return {
            "shopware_id": shopware_id,
            "new_customer_number": new_customer_number,
        }

    @transaction.atomic
    def update_erp_nr(self, customer_id: int, new_erp_nr: str) -> dict[str, Any]:
        """Relink the local customer without carrying over the old ERP identities."""
        customer = Customer.objects.filter(pk=customer_id).first()
        if not customer:
            raise ValueError("Kunde nicht gefunden.")

        new_erp_nr = _to_str(new_erp_nr)
        if not new_erp_nr:
            raise ValueError("ERP-Nummer darf nicht leer sein.")

        existing = Customer.objects.filter(erp_nr=new_erp_nr).exclude(pk=customer_id).first()
        if existing:
            raise ValueError(f"ERP-Nummer {new_erp_nr} wird bereits von Kunde {existing.name} verwendet.")

        old_erp_nr = customer.erp_nr
        if old_erp_nr != new_erp_nr:
            _detach_previous_customer_keys(customer.addresses.all(), new_erp_nr)
            customer.erp_nr = new_erp_nr
            customer.erp_id = None
            customer.save(update_fields=["erp_nr", "erp_id", "updated_at"])

        logger.info(
            "GC-Bridge AdrNr changed: {} -> {} (customer {})",
            old_erp_nr,
            new_erp_nr,
            customer.pk,
        )
        return {"old_erp_nr": old_erp_nr, "new_erp_nr": new_erp_nr}

    @staticmethod
    def _shopware_uuid(value: Any, label: str, *, allow_empty: bool = False) -> str:
        if isinstance(value, str):
            value = value.strip()
            if not value and allow_empty:
                return ""
            if _UUID_RE.fullmatch(value):
                return value.replace("-", "").lower()
        raise ValueError(f"Ungültige Shopware-{label}. Bitte eine gültige UUID eingeben.")

    @staticmethod
    def _shopware_links(model, api_id: str):
        """Include legacy mappings saved with dashes, spaces or upper-case letters."""
        from django.db.models.functions import Lower, Replace, Trim

        return model.objects.alias(
            sw_uuid=Lower(Replace(Trim("api_id"), models.Value("-"), models.Value("")))
        ).filter(sw_uuid=api_id)

    @classmethod
    def _shopware_mapping_entity(cls, item: Any, *, address: bool = False) -> dict[str, Any]:
        """Check identifiers and type markers before combining flat or JSON:API fields."""
        label = "Adress-ID" if address else "Kunden-ID"
        if not isinstance(item, dict) or not isinstance(item.get("attributes", {}), dict):
            raise ValueError(f"Ungültige Shopware-Antwort zur {label}.")
        attrs = item.get("attributes", {})
        ids = {cls._shopware_uuid(row["id"], label) for row in (item, attrs) if "id" in row}
        if len(ids) != 1:
            raise ValueError(f"Shopware liefert keine eindeutige {label}.")
        markers = [
            row[key] for row in (item, attrs) for key in ("type", "apiAlias", "_entityName") if key in row
        ]
        allowed = ("customer_address", "customer-address") if address else ("customer",)
        if any(marker not in allowed for marker in markers):
            raise ValueError(f"Shopware liefert den falschen Datensatztyp. Bitte die {label} prüfen.")
        data = {**item, **attrs, "id": ids.pop()}
        data.pop("attributes", None)
        if address:
            if "customerNumber" in data:
                raise ValueError("Bitte die Shopware-Adress-ID statt der Kunden-ID verwenden.")
        else:
            number = data.get("customerNumber")
            if "customerId" in data or (not markers and "customerNumber" not in data):
                raise ValueError("Keine eindeutige Shopware-Kunden-ID. Bitte keine Adress-ID verwenden.")
            if "customerNumber" in data and (not isinstance(number, str) or not number.strip()):
                raise ValueError("Shopware liefert keine gültige Kundennummer.")
            if "customerNumber" in item and item["customerNumber"] != number:
                raise ValueError("Shopware liefert widersprüchliche Kundennummern.")
            if "addresses" in item and "addresses" in attrs and item["addresses"] != attrs["addresses"]:
                raise ValueError("Shopware liefert widersprüchliche Adresslisten.")
        return data

    @classmethod
    def _verified_shopware_customer(cls, customer_id: str) -> dict[str, Any]:
        from shopware.services import CustomerService

        try:
            response = CustomerService().get_by_id(customer_id)
        except Exception as exc:
            raise ValueError("Shopware-Kunden-ID konnte nicht überprüft werden.") from exc
        return cls._shopware_customer_result(response, customer_id=customer_id)

    @classmethod
    def _shopware_customer_result(cls, response, *, customer_id: str = "", number: str = "") -> dict[str, Any]:
        rows = response.get("data") if isinstance(response, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or response.get("errors"):
            raise ValueError(
                "Kein eindeutiger Shopware-Kunde gefunden. Bitte die Kunden-ID statt der Adress-ID prüfen."
            )
        meta = response.get("meta", {})
        if not isinstance(meta, dict) or any(str(source.get("total", 1)) != "1" for source in (response, meta)):
            raise ValueError("Shopware liefert keine eindeutige Kundenanzahl.")
        customer = cls._shopware_mapping_entity(rows[0])
        if customer_id and customer["id"] != customer_id:
            raise ValueError("Shopware liefert eine andere als die angefragte Kunden-ID.")
        if number and _to_str(customer.get("customerNumber")) != number:
            raise ValueError("Shopware liefert eine andere als die angefragte Kundennummer.")
        return customer

    @classmethod
    def _shopware_address_index(cls, customer: dict[str, Any]) -> dict[str, dict[str, Any]]:
        addresses = customer.get("addresses")
        if isinstance(addresses, dict):
            addresses = addresses.get("data")
        if not isinstance(addresses, list):
            raise ValueError("Die Shopware-Adressen des Kunden konnten nicht geprüft werden.")
        index = {}
        for item in addresses:
            address = cls._shopware_mapping_entity(item, address=True)
            if address["id"] == customer["id"]:
                raise ValueError("Kunden-ID und Adress-ID dürfen nicht identisch sein.")
            if address["id"] in index:
                raise ValueError("Die Shopware-Adress-ID ist diesem Kunden nicht eindeutig zugeordnet.")
            index[address["id"]] = address
            for source in (item, item.get("attributes", {})):
                if (
                    "customerId" in source
                    and cls._shopware_uuid(source["customerId"], "Kunden-ID") != customer["id"]
                ):
                    raise ValueError("Die Shopware-Adress-ID gehört zu einem anderen Kunden.")
            relationships = address.get("relationships")
            if isinstance(relationships, dict) and "customer" in relationships:
                owner = relationships["customer"]
                if (
                    not isinstance(owner, dict)
                    or cls._shopware_mapping_entity(owner.get("data"))["id"] != customer["id"]
                ):
                    raise ValueError("Die Shopware-Adress-ID gehört zu einem anderen Kunden.")
        return index

    @classmethod
    def _verify_shopware_address(cls, customer: dict[str, Any], address_id: str) -> dict[str, Any]:
        if address_id == customer["id"]:
            raise ValueError("Kunden-ID und Adress-ID dürfen nicht identisch sein.")
        index = cls._shopware_address_index(customer)
        if address_id not in index:
            raise ValueError("Die Shopware-Adress-ID ist diesem Kunden nicht eindeutig zugeordnet.")
        return index[address_id]

    @classmethod
    def _check_customer_link(cls, customer_id: int | None, api_id: str) -> None:
        if cls._shopware_links(Address, api_id).exists():
            raise ValueError("Diese ID ist als Shopware-Adress-ID zugeordnet. Bitte die Kunden-ID prüfen.")
        existing = cls._shopware_links(Customer, api_id).exclude(pk=customer_id).first()
        if existing:
            raise ValueError(f"Shopware-Kunden-ID {api_id} wird bereits von Kunde {existing.erp_nr} verwendet.")

    @classmethod
    def _check_address_link(cls, address_id: int | None, api_id: str) -> None:
        if cls._shopware_links(Customer, api_id).exists():
            raise ValueError("Diese ID ist eine Shopware-Kunden-ID. Bitte die Adress-ID verwenden.")
        if cls._shopware_links(Address, api_id).exclude(pk=address_id).exists():
            raise ValueError("Diese Shopware-Adress-ID ist bereits lokal zugeordnet.")

    def validate_shopware_id(self, customer_id: int | None, new_api_id: str) -> str:
        new_api_id = self._shopware_uuid(new_api_id, "Kunden-ID", allow_empty=True)
        if new_api_id:
            self._check_customer_link(customer_id, new_api_id)
            # The two customer numbers may intentionally differ during a merge.
            self._verified_shopware_customer(new_api_id)
        return new_api_id

    def validate_shopware_address_id(self, address_id: int | None, customer: Customer, new_api_id: str) -> str:
        new_api_id = self._shopware_uuid(new_api_id, "Adress-ID", allow_empty=True)
        if new_api_id:
            if not customer.api_id:
                raise ValueError("Die Shopware-Kunden-ID des zugehörigen Kunden fehlt.")
            customer_id = self._shopware_uuid(customer.api_id, "Kunden-ID")
            self._check_address_link(address_id, new_api_id)
            if self._shopware_links(Customer, customer_id).exclude(pk=customer.pk).exists():
                raise ValueError("Die Shopware-Kunden-ID ist mehreren lokalen Kunden zugeordnet.")
            self._verify_shopware_address(self._verified_shopware_customer(customer_id), new_api_id)
        return new_api_id

    @transaction.atomic
    def update_shopware_id(self, customer_id: int, new_api_id: str) -> dict[str, Any]:
        customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
        if not customer:
            raise ValueError("Kunde nicht gefunden.")

        new_api_id = self.validate_shopware_id(customer_id, new_api_id)
        steps = {"django": "ok", "shopware": "validated" if new_api_id else "skipped"}
        old_api_id = customer.api_id
        customer.api_id = new_api_id
        customer.save(update_fields=["api_id", "updated_at"])

        logger.info("Shopware-ID changed: {} -> {} (customer {}) steps={}", old_api_id, new_api_id, customer.pk, steps)
        return {"old_api_id": old_api_id, "new_api_id": new_api_id, "steps": steps}

    @transaction.atomic
    def update_shopware_address_id(self, address_id: int, new_api_id: str) -> dict[str, Any]:
        """Assign a local address to an existing address of its Shopware customer."""
        address = Address.objects.select_for_update().select_related("customer").filter(pk=address_id).first()
        if not address:
            raise ValueError("Adresse nicht gefunden.")

        new_api_id = self.validate_shopware_address_id(address_id, address.customer, new_api_id)
        old_api_id = address.api_id
        address.api_id = new_api_id
        address.save(update_fields=["api_id", "updated_at"])
        logger.info("Shopware address mapping changed: {} -> {} (address {})", old_api_id, new_api_id, address.pk)
        return {"old_api_id": old_api_id, "new_api_id": new_api_id}

    @staticmethod
    def _check_contact_assignment(address: Address, ans_nr: int | None, asp_nr: int | None) -> None:
        if ans_nr is not None and Address.objects.filter(
            customer=address.customer, erp_ans_nr=ans_nr, erp_asp_nr=asp_nr,
        ).exclude(pk=address.pk).exists():
            raise ValueError(
                f"AnsNr {ans_nr} · AnspNr {asp_nr if asp_nr is not None else '—'} ist bereits zugeordnet."
            )

    @transaction.atomic
    def save_address_link_batch(self, customer_id: int, changes: list, *, deletions: list | None = None) -> list[dict]:
        """Validate one customer's final keys before committing any of its mapping changes."""
        if type(customer_id) is not int or not isinstance(changes, list) or not changes:
            raise ValueError("Kunde oder Adressänderungen fehlen.")
        customer = Customer.objects.select_for_update().filter(pk=customer_id).first()
        if not customer:
            raise ValueError("Kunde nicht gefunden.")
        addresses = {a.pk: a for a in customer.addresses.select_for_update()}
        if deletions is None:
            deletions = []
        if not isinstance(deletions, list):
            raise ValueError("Ungültige Löschliste.")

        def reviewed_address(change):
            if not isinstance(change, dict) or type(change.get("address_id")) is not int:
                raise ValueError("Ungültige Adresse.")
            pk = change["address_id"]
            address = addresses.get(pk)
            if not address:
                raise ValueError("Adresse fehlt oder ist doppelt angegeben.")
            previous = {"api_id": address.api_id, "ans_nr": address.erp_ans_nr, "asp_nr": address.erp_asp_nr}
            if change.get("previous") != previous:
                raise ValueError("Die Zuordnung hat sich geändert. Bitte neu laden.")
            return address

        # Remove only from the locked snapshot until the final assignments pass validation.
        removed = set()
        for deletion in deletions:
            address = reviewed_address(deletion)
            if address.is_shipping or address.is_invoice:
                raise ValueError("Standardliefer- und Standardrechnungsadressen sind geschützt.")
            removed.add(address.pk)
            del addresses[address.pk]
        pending = {}
        for change in changes:
            pk = reviewed_address(change).pk
            if pk in pending:
                raise ValueError("Adresse fehlt oder ist doppelt angegeben.")
            api_id = self._shopware_uuid(change.get("api_id"), "Adress-ID", allow_empty=True)
            if not {"ans_nr", "asp_nr"} <= change.keys():
                raise ValueError("Beide Nummernfelder sind erforderlich.")
            ans, asp = change["ans_nr"], change["asp_nr"]
            if any(n is not None and (type(n) is not int or not 0 <= n <= 2147483647) for n in (ans, asp)):
                raise ValueError("Ungültige AnsNr oder AnspNr.")
            pending[pk] = {"api_id": api_id, "ans_nr": ans, "asp_nr": asp}
        ids = [row["api_id"] for row in pending.values() if row["api_id"]]
        # Check the final pairs so a swap is valid and different contacts can
        # share a postal address. Unchanged rows still reserve their own pair.
        assigned = {
            (a.erp_ans_nr, a.erp_asp_nr) for pk, a in addresses.items() if pk not in pending
        }
        for pk, row in pending.items():
            previous = addresses[pk]
            ans, asp = row["ans_nr"], row["asp_nr"]
            if not row["api_id"] and (ans is None or asp is None):
                moved = (previous.api_id or "").strip().lower().replace("-", "") in ids
                if not moved or (ans, asp) != (previous.erp_ans_nr, previous.erp_asp_nr):
                    raise ValueError("Eine SW6-Adress-ID oder beide Microtech-Nummern müssen gesetzt bleiben.")
            if ans is not None and (ans, asp) in assigned:
                raise ValueError(f"AnsNr {ans} · AnspNr {asp if asp is not None else '—'} ist bereits zugeordnet.")
            assigned.add((ans, asp))
        if len(set(ids)) != len(ids):
            raise ValueError("SW6-Adress-ID mehrfach zugeordnet.")
        # Release only the reviewed keys inside the transaction so swaps work in either order.
        if removed:
            customer.addresses.filter(pk__in=removed).delete()
        customer.addresses.filter(pk__in=pending).update(api_id="")
        for pk in sorted(pending, key=lambda key: pending[key]["api_id"]):
            address, row = addresses[pk], pending[pk]
            if row["api_id"]:
                self._check_manual_address_link(pk, row["api_id"])
            address.api_id = row["api_id"]
            address.save(update_fields=["api_id", "updated_at"])
            if (address.erp_ans_nr, address.erp_asp_nr) != (row["ans_nr"], row["asp_nr"]):
                self._save_microtech_numbers(address, row["ans_nr"], row["asp_nr"])
        return [{"address_id": pk, **row} for pk, row in pending.items()]

    @transaction.atomic
    def save_address_links(
        self, address_id: int, value: str, numbers: dict, previous: dict, *, move_from: int | None = None,
    ) -> dict:
        """Save the three reviewed fields together, without changing either external system."""
        address = Address.objects.select_for_update().select_related("customer").filter(pk=address_id).first()
        if not address:
            raise ValueError("Adresse nicht gefunden.")
        current = {"api_id": address.api_id, "ans_nr": address.erp_ans_nr, "asp_nr": address.erp_asp_nr}
        if current != previous:
            raise ValueError("Die Zuordnung hat sich geändert. Bitte erneut laden.")
        api_id = self._shopware_uuid(value, "Adress-ID", allow_empty=True)
        if not isinstance(numbers, dict) or set(numbers) != {"ans_nr", "asp_nr"} or any(
            n is not None and (type(n) is not int or not 0 <= n <= 2147483647) for n in numbers.values()
        ):
            raise ValueError("Bitte AnsNr und AnspNr prüfen.")
        ans, asp = numbers["ans_nr"], numbers["asp_nr"]
        if not api_id and (ans is None or asp is None):
            raise ValueError("Eine SW6-Adress-ID oder beide Microtech-Nummern müssen gesetzt bleiben.")
        self._check_contact_assignment(address, ans, asp)
        if move_from is not None:
            if type(move_from) is not int or move_from == address_id or not api_id:
                raise ValueError("Ungültige Quelladresse.")
            source = Address.objects.select_for_update().filter(pk=move_from, customer=address.customer).first()
            if not source or self._shopware_uuid(source.api_id, "Adress-ID", allow_empty=True) != api_id:
                raise ValueError("Die bisherige SW6-Zuordnung hat sich geändert. Bitte erneut laden.")
            source.api_id = ""
            source.save(update_fields=["api_id", "updated_at"])
        if api_id:
            self._check_manual_address_link(address_id, api_id)
        if current["api_id"] != api_id:
            address.api_id = api_id
            address.save(update_fields=["api_id", "updated_at"])
        if (ans, asp) != (address.erp_ans_nr, address.erp_asp_nr):
            self._save_microtech_numbers(address, ans, asp)
        return {"previous": current, "saved": {"api_id": api_id, **numbers}, "move_from": move_from}

    @classmethod
    def _check_manual_address_link(cls, address_id: int, api_id: str) -> None:
        from django.db import connection

        # Empty IDs may repeat. Serialize concurrent assignments of the same normalized ID.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [api_id])
        if cls._shopware_links(Customer, api_id).exists():
            raise ValueError("Diese ID ist eine Shopware-Kunden-ID. Bitte die Adress-ID verwenden.")
        other = cls._shopware_links(Address, api_id).exclude(pk=address_id).select_related("customer").first()
        if other:
            raise ValueError(
                f"SW6-Adress-ID bereits vergeben bei Kunde {other.customer.erp_nr}, "
                f"Bridge-Adresse {other.pk} ({other.street}). Bitte zuerst dort die Zuordnung lösen."
            )

    def set_microtech_standard_contact(self, confirmation: dict) -> dict:
        """Change only the default contact of the reviewed Microtech postal address."""
        from customer.services.customer_upsert_microtech import (
            CustomerUpsertMicrotechService as Upsert, _inventory_number,
        )
        from microtech.services import microtech_connection

        if not isinstance(confirmation, dict) or confirmation.get("confirmed") is not True:
            raise ValueError("Bitte den Standardansprechpartner bestätigen.")
        nr, ans, asp = (confirmation.get(k) for k in ("erp_nr", "ans_nr", "asp_nr"))
        if not isinstance(nr, str) or not nr.isascii() or not nr.isdecimal() or len(nr) > 20:
            raise ValueError("Ungültige Kundennummer.")
        if any(type(n) is not int or n < 0 for n in (ans, asp)):
            raise ValueError("Ungültige Anschrift oder Ansprechperson.")
        with microtech_connection() as client:
            remote = Upsert._customer_from_result(client.request_customer(nr))
            if ans not in Upsert._validate_customer_inventory(remote, int(nr)):
                raise ValueError("Microtech-Anschrift nicht gefunden. Bitte erneut suchen.")
            postal = next(a for a in remote["addresses"] if _inventory_number(a["addressSubNumber"]) == ans)
            flags = Upsert._contact_flags(postal.get("contacts"), int(nr), ans)
            if asp not in flags:
                raise ValueError("Ansprechpartner gehört nicht mehr zu dieser Anschrift.")
            person = next(p for p in postal["contacts"] if _inventory_number(p["contactNumber"]) == asp)
            previous = sorted(number for number, active in flags.items() if active)
            if (
                previous != confirmation.get("defaults")
                or [_to_str(postal.get(k)) for k in ("street", "zipCode", "city")] != confirmation.get("postal")
                or [_to_str(person.get(k)) for k in ("firstName", "lastName")] != confirmation.get("person")
            ):
                raise ValueError("Anschrift, Kontakt oder Standard hat sich geändert. Bitte erneut prüfen.")
            clear = confirmation.get("clear") is True
            if clear:
                roles, conflicts = CustomerMergeSearchService._microtech_postal_roles(remote, postal)
                if previous != [asp] or any(roles.values()) or conflicts:
                    raise ValueError("Nur ein optionaler Standardansprechpartner kann abgewählt werden.")
                client.update_contact_person(int(nr), ans, asp, {"isDefault": False})
                verified = Upsert._customer_from_result(client.request_customer(nr))
                if ans not in Upsert._validate_customer_inventory(verified, int(nr)):
                    raise ValueError("Microtech-Anschrift nach der Änderung nicht gefunden.")
                updated = next(a for a in verified["addresses"] if _inventory_number(a["addressSubNumber"]) == ans)
                after = Upsert._contact_flags(updated.get("contacts"), int(nr), ans)
                if after != {**flags, asp: False}:
                    raise ValueError("Microtech hat die Abwahl des Standardkontakts nicht bestätigt.")
            else:
                Upsert.set_contact_defaults(
                    client=client, erp_nr=nr, selected_contacts={ans: asp}, snapshot=remote, force=False,
                )
        return {"erp_nr": nr, "ans_nr": ans, "asp_nr": None if clear else asp, "previous_defaults": previous}

    @transaction.atomic
    def confirm_microtech_assignment(
        self, *, address_id: int, ans_nr: int, asp_nr: int | None, confirmation: dict,
        role: str = "",
    ) -> dict[str, Any]:
        """Commit only the contact and address the operator actually reviewed."""
        from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService as Upsert
        from microtech.services import microtech_connection

        if not isinstance(confirmation, dict) or confirmation.get("confirmed") is not True:
            raise ValueError("Bitte die Zuordnung bestätigen.")
        if role not in ("", "billing", "shipping"):
            raise ValueError("Ungültige Adressrolle.")
        if type(ans_nr) is not int or ans_nr < 0 or (
            asp_nr is not None and (type(asp_nr) is not int or asp_nr < 0)
        ):
            raise ValueError("AnsNr oder AnspNr ungültig.")
        address = Address.objects.select_related("customer").select_for_update().filter(pk=address_id).first()
        if not address:
            raise ValueError("Adresse nicht gefunden.")
        erp_nr = _to_str(address.customer.erp_nr)
        previous = {"ans_nr": address.erp_ans_nr, "asp_nr": address.erp_asp_nr}
        if (
            not erp_nr.isdecimal() or confirmation.get("erp_nr") != erp_nr
            or confirmation.get("previous") != previous
            or (role and ans_nr != address.erp_ans_nr)
        ):
            raise ValueError("Die Bridge-Zuordnung hat sich geändert. Bitte erneut prüfen.")
        self._check_contact_assignment(address, ans_nr, asp_nr)

        with microtech_connection() as client:
            remote = Upsert._customer_from_result(client.request_customer(erp_nr))
            Upsert._validate_customer_inventory(remote, int(erp_nr))
            postal = next((p for p in remote["addresses"] if int(p["addressSubNumber"]) == ans_nr), None)
            if postal is None:
                raise ValueError("Die microtech-Anschrift fehlt. Bitte erneut prüfen.")
            flags = Upsert._contact_flags(postal.get("contacts"), int(erp_nr), ans_nr)
            roles, _ = CustomerMergeSearchService._microtech_postal_roles(remote, postal)
            standard_postal = any(roles.values())
            if "standard_postal" in confirmation and confirmation["standard_postal"] is not standard_postal:
                raise ValueError("Die Standardanschrift hat sich geändert. Bitte erneut prüfen.")
            required = bool(role or address.is_shipping or address.is_invoice or standard_postal)
            if (required and flags and asp_nr is None) or (asp_nr is not None and asp_nr not in flags):
                raise ValueError("Bitte einen Ansprechpartner dieser Anschrift wählen.")
            contact = next((p for p in postal["contacts"] if int(p["contactNumber"]) == asp_nr), None)
            defaults = sorted(nr for nr, active in flags.items() if active)
            if (
                confirmation.get("defaults") != defaults
                or confirmation.get("person") != [_to_str((contact or {}).get(k)) for k in ("firstName", "lastName")]
                or confirmation.get("postal") != [_to_str(postal.get(k)) for k in ("street", "zipCode", "city")]
            ):
                raise ValueError("Die microtech-Auswahl hat sich geändert. Bitte erneut prüfen.")
            contact_only = confirmation.get("contact_only") is True
            if contact_only and previous["ans_nr"] not in (None, ans_nr):
                raise ValueError("Die Anschrift wechselt ebenfalls. Bitte die Zuordnung prüfen und „Alles speichern“ verwenden.")
            if contact_only and (contact is None or confirmation.get("set_standard_contact") is not True):
                raise ValueError("Bitte den Standardansprechpartner bestätigen.")
            move = None if role or contact_only else self._reviewed_role_move(address, remote, ans_nr, asp_nr, confirmation)

            # Validate uniqueness before the first remote mutation. Local changes
            # are committed only after the wrapper confirms the chosen standard.
            result = {"old_mapping": previous, "ans_nr": ans_nr, "asp_nr": asp_nr}
            if previous != {"ans_nr": ans_nr, "asp_nr": asp_nr}:
                result = self.update_microtech_address_mapping(address_id, ans_nr, asp_nr)
            if contact:
                self._adopt_selected_person(address, postal, contact, confirmation)
                if contact_only:
                    result["bridge_contact"] = {
                        key: getattr(address, key)
                        for key in ("first_name", "last_name", "name1", "name2", "email", "phone")
                    }
            if move:
                Upsert.set_default_address_pair(
                    client=client, erp_nr=erp_nr, shipping_ans_nr=move["is_shipping"],
                    billing_ans_nr=move["is_invoice"],
                    selected_contacts={ans_nr: asp_nr} if contact else {}, force=True,
                )
            elif not role and contact and (required or confirmation.get("set_standard_contact") is True):
                Upsert.set_contact_defaults(
                    client=client, erp_nr=erp_nr, selected_contacts={ans_nr: asp_nr},
                    snapshot=remote, force=defaults != [asp_nr],
                )
            result["previous_defaults"] = defaults
        if role:
            CustomerSyncDirectionService().set_address_default(
                erp_nr=erp_nr, django_address_id=address.pk, role=role, expected_defaults=defaults,
            )
        return result

    @staticmethod
    def _reviewed_role_move(address, remote, ans_nr, asp_nr, confirmation):
        """A contact on another AnsNr may move only the roles shown in the dialog."""
        active = [key for key in ("is_shipping", "is_invoice") if getattr(address, key)]
        others = address.customer.addresses.exclude(pk=address.pk)
        if others.filter(models.Q(is_shipping=True) | models.Q(is_invoice=True), erp_ans_nr=ans_nr).exclude(
            erp_asp_nr=asp_nr,
        ).exists():
            raise ValueError("Für diese Anschrift ist bereits ein anderer Standard in der Bridge gewählt.")
        if not active:
            if confirmation.get("role_addresses"):
                raise ValueError("Die Standardanschrift hat sich geändert. Bitte erneut prüfen.")
            return None
        # Use the same priority of customer defaults over postal flags as the cards.
        snapshot = CustomerMergeSearchService._microtech_customer_from_result({"customer": remote})
        roles = {
            key: sorted([
                [int(item["ans_nr"]), sorted(int(c["asp_nr"]) for c in item["contacts"] if c["is_default"])]
                for item in snapshot["addresses"] if item[key]
            ])
            for key in ("is_shipping", "is_invoice")
        }
        if confirmation.get("role_addresses") != {key: roles[key] for key in active}:
            raise ValueError("Die Standardanschrift hat sich geändert. Bitte erneut prüfen.")
        if all([row[0] for row in roles[key]] == [ans_nr] for key in active):
            return None
        pair = {}
        for key, rows in roles.items():
            if key in active:
                if others.filter(**{key: True}).exists():
                    raise ValueError("Mehrere Standardanschriften in der Bridge. Bitte zuerst die Rolle klären.")
                pair[key] = ans_nr
            elif len(rows) == 1 and rows[0][0] != ans_nr:
                pair[key] = rows[0][0]
            else:
                raise ValueError("Die andere Standardanschrift ist nicht eindeutig getrennt zugeordnet.")
        return pair

    @staticmethod
    def _adopt_selected_person(address: Address, postal: dict, contact: dict, confirmation: dict) -> None:
        # Otherwise a later order export would rename the newly linked person
        # in Büro+ with the previous contact's details.
        old = [_to_str(address.first_name), _to_str(address.last_name)]
        selected = [_to_str(contact.get(k)) for k in ("firstName", "lastName")]
        if old != confirmation.get("bridge_person"):
            raise ValueError("Der Bridge-Ansprechpartner hat sich geändert. Bitte erneut prüfen.")
        if not any(selected) or [v.casefold() for v in old] == [v.casefold() for v in selected]:
            return
        if confirmation.get("adopt_person") is not True:
            raise ValueError("Bitte den Wechsel des Bridge-Ansprechpartners bestätigen.")
        address.first_name, address.last_name = selected
        address.title = _to_str(contact.get("salutation"))
        # Keep shared address details when the new contact has no own entry.
        # Never pass another person's private number or email to the new one.
        shared_email = _to_str(address.email).casefold() in {
            _to_str(postal.get("email")).casefold(), _to_str(address.customer.email).casefold(),
        }
        shared_phone = _to_str(address.phone) == _to_str(postal.get("phone"))
        address.email = _to_str(contact.get("email")) or (address.email if shared_email else "")
        address.phone = _to_str(contact.get("phone")) or (address.phone if shared_phone else "")
        fields = ["first_name", "last_name", "title", "email", "phone", "updated_at"]
        old_name = " ".join(old).strip()
        if old_name and _to_str(address.name1).casefold() != "firma":
            for key in ("name1", "name2"):
                if (
                    _to_str(getattr(address, key)).casefold() == old_name.casefold()
                    and old_name.casefold() != _to_str(address.company).casefold()
                ):
                    setattr(address, key, " ".join(selected).strip())
                    fields.append(key)
        address.save(update_fields=fields)

    def update_microtech_address_mapping(
        self,
        address_id: int,
        ans_nr: int,
        asp_nr: int | None,
        *, allow_identical: bool = False,
    ) -> dict[str, Any]:
        """Map an existing Bridge address to a Microtech postal address/contact pair.

        The business keys are AdrNr, AnsNr and AnspNr.  The opaque Microtech
        IDs are deliberately cleared for a manual assignment so a later sync
        resolves the record through the selected business-key pair instead of
        restoring a previous opaque-ID association.
        """
        address = Address.objects.select_related("customer").filter(pk=address_id).first()
        if not address:
            raise ValueError("Adresse nicht gefunden.")
        if ans_nr < 0:
            raise ValueError("AnsNr darf nicht negativ sein.")
        if asp_nr is not None and asp_nr < 0:
            raise ValueError("AnspNr darf nicht negativ sein.")

        candidates = Address.objects.filter(customer=address.customer, erp_ans_nr=ans_nr).exclude(pk=address_id)
        duplicate = (
            candidates.filter(erp_asp_nr=asp_nr).first()
            if asp_nr is not None
            else candidates.filter(erp_asp_nr__isnull=True).first()
        )
        if duplicate:
            from customer.services.address_recommendations import BUSINESS_FIELDS, identical_addresses
            same = allow_identical and all(identical_addresses(
                {k: getattr(address, k) for k in BUSINESS_FIELDS},
                {k: getattr(other, k) for k in BUSINESS_FIELDS}) for other in candidates.filter(erp_asp_nr=asp_nr))
            if not same:
                raise ValueError("Diese microtech-Anschrift/Ansprechpartner-Zuordnung ist bereits vergeben.")

        return self._save_microtech_numbers(address, ans_nr, asp_nr)

    @staticmethod
    def _save_microtech_numbers(address: Address, ans_nr: int | None, asp_nr: int | None) -> dict[str, Any]:
        old_mapping = {"ans_nr": address.erp_ans_nr, "asp_nr": address.erp_asp_nr}
        number = _to_str(address.customer.erp_nr)
        address.erp_nr = int(number) if number.isdecimal() else None
        address.erp_ans_nr = ans_nr
        address.erp_asp_nr = asp_nr
        address.erp_ans_id = None
        address.erp_asp_id = None
        address.erp_combined_id = None
        address.save(
            update_fields=[
                "erp_nr",
                "erp_ans_nr",
                "erp_asp_nr",
                "erp_ans_id",
                "erp_asp_id",
                "erp_combined_id",
                "updated_at",
            ]
        )
        logger.info(
            "Microtech address mapping changed: {} -> AnsNr={} AnspNr={} (address {})",
            old_mapping,
            ans_nr,
            asp_nr,
            address.pk,
        )
        return {"old_mapping": old_mapping, "ans_nr": ans_nr, "asp_nr": asp_nr}


class CustomerSyncDirectionService(BaseService):
    """Syncs a single customer between two systems using existing services."""

    def sync(self, erp_nr: str, direction: str) -> dict[str, Any]:
        dispatch = {
            "shopware_to_django": self._shopware_to_django,
            "django_to_shopware": self._django_to_shopware,
            "microtech_to_django": self._microtech_to_django,
            "django_to_microtech": self._django_to_microtech,
        }
        handler = dispatch.get(direction)
        if not handler:
            raise ValueError(f"Unbekannte Richtung: {direction}")
        return handler(erp_nr)

    @staticmethod
    def _apply_shopware_address(
        address: Address,
        address_data: dict[str, Any],
        *,
        customer: Customer,
        default_billing_id: str,
        default_shipping_id: str,
        use_account_email: bool = True,
    ) -> None:
        """Copy the displayable address fields from a verified SW6 address."""
        api_id = _to_str(address_data.get("id"))
        country = address_data.get("country") or {}
        if isinstance(country, dict):
            country = country.get("attributes") or country
        salutation = address_data.get("salutation") or {}
        if isinstance(salutation, dict):
            salutation = salutation.get("attributes") or salutation
        salutation_name = _to_str(
            salutation.get("displayName") if isinstance(salutation, dict) else ""
        )
        full_name = f"{_to_str(address_data.get('firstName'))} {_to_str(address_data.get('lastName'))}".strip()
        company = _to_str(address_data.get("company"))
        if not company or company.casefold() == "firma":
            # A previous export could write the Microtech salutation "Firma"
            # to SW6. Keep the company already known for this exact address.
            company = CustomerWebshopMappingService.company_name(address=address)
            if not company and _to_str(address_data.get("company")).casefold() == "firma":
                company = customer.company if customer.company.casefold() != "firma" else ""

        address.api_id = api_id
        address.title = salutation_name or address.title
        address.company = company
        address.name1 = company or full_name
        address.name2 = full_name if company else ""
        address.department = _to_str(address_data.get("department"))
        address.street = _to_str(address_data.get("street"))
        address.postal_code = _to_str(address_data.get("zipcode"))
        address.city = _to_str(address_data.get("city"))
        address.country_code = _to_str(country.get("iso")) if isinstance(country, dict) else ""
        address.email = _to_str(address_data.get("email")) or address.email or (customer.email if use_account_email else "")
        address.first_name = _to_str(address_data.get("firstName"))
        address.last_name = _to_str(address_data.get("lastName"))
        address.phone = _to_str(address_data.get("phoneNumber"))
        address.is_invoice = api_id.lower() == default_billing_id
        address.is_shipping = api_id.lower() == default_shipping_id

    @staticmethod
    def _apply_shopware_customer(
        customer: Customer,
        customer_data: dict[str, Any],
        *,
        shopware_customer_id: str,
    ) -> None:
        """Copy the customer fields needed for a local SW6 customer record."""
        vat_ids = customer_data.get("vatIds") or []
        first_name = _to_str(customer_data.get("firstName"))
        last_name = _to_str(customer_data.get("lastName"))
        company = _to_str(customer_data.get("company"))
        customer_group = customer_data.get("group") or {}

        if company and company.casefold() != "firma":
            customer.company = company
        elif customer.company.casefold() == "firma":
            customer.company = ""
        customer.name = customer.company or f"{first_name} {last_name}".strip() or customer.name
        customer.email = _to_str(customer_data.get("email")) or customer.email
        customer.api_id = shopware_customer_id
        if isinstance(customer_group, dict) and "displayGross" in customer_group:
            customer.is_gross = bool(customer_group["displayGross"])
        if isinstance(customer_group, dict):
            customer.shopware_customer_group = (
                _to_str(customer_group.get("name")) or customer.shopware_customer_group
            )
        if vat_ids:
            customer.vat_id = _to_str(vat_ids[0]) or customer.vat_id

    def import_shopware_address(
        self,
        *,
        shopware_customer_id: str,
        shopware_address_id: str,
        copy_only: bool = False, can_add_customer: bool = True, can_add_address: bool = True,
        expected_erp_nr: str = "",
    ) -> dict[str, Any]:
        """Copy exactly one confirmed Shopware address into the matching local customer.

        This deliberately does not run the full customer import: a user clicking
        the comparison-arrow must not have unrelated local address mappings
        changed or removed as a side effect.  If the customer is not yet in the
        Bridge, a local customer is created and linked through the SW6 customer
        ID before the selected address is added.
        """
        from orders.services.order_sync import _normalize_entity

        ids = CustomerIdUpdateService()
        requested_customer_id = ids._shopware_uuid(shopware_customer_id, "Kunden-ID")
        requested_address_id = ids._shopware_uuid(shopware_address_id, "Adress-ID")
        verified = ids._verified_shopware_customer(requested_customer_id)
        address_data = _normalize_entity(ids._verify_shopware_address(verified, requested_address_id))
        address_data["id"] = requested_address_id
        raw = _normalize_entity(verified)
        customer_number = _to_str(raw.get("customerNumber"))
        if not customer_number:
            raise ValueError("Shopware hat keine Kundennummer für den Kunden geliefert.")

        if expected_erp_nr and customer_number != expected_erp_nr:
            raise ValueError("Die Shopware-Adresse gehört zu einer anderen Kundennummer.")

        default_billing_id = _to_str(raw.get("defaultBillingAddressId")).replace("-", "").lower()
        default_shipping_id = _to_str(raw.get("defaultShippingAddressId")).replace("-", "").lower()
        with transaction.atomic():
            customer = ids._shopware_links(Customer, requested_customer_id).select_for_update().first()
            customer_created = False
            if not customer:
                # A record with the same customer number but no SW6 ID can be
                # safely linked. A different existing SW6 ID is never replaced.
                customer = Customer.objects.select_for_update().filter(erp_nr=customer_number).first()
                if customer and customer.api_id:
                    raise ValueError(
                        "Die lokale Shopware-Kunden-ID stimmt nicht mit dem SW6-Kunden überein. "
                        "Bitte zuerst die Kunden-ID prüfen."
                    )
                if not customer:
                    if not can_add_customer:
                        raise PermissionDenied
                    customer = Customer(erp_nr=customer_number)
                    customer_created = True

            if copy_only and customer.erp_nr != customer_number:
                raise ValueError("Der verknüpfte Bridge-Kunde hat eine andere Kundennummer. Bitte die Zuordnung prüfen.")
            ids._check_customer_link(customer.pk, requested_customer_id)
            address = (
                ids._shopware_links(Address, requested_address_id).select_for_update().filter(customer=customer).first()
                if customer.pk else None
            )
            ids._check_address_link(address.pk if address else None, requested_address_id)
            if customer_created or not copy_only:
                self._apply_shopware_customer(customer, raw, shopware_customer_id=requested_customer_id)
                customer.save()
            elif not customer.api_id:
                customer.api_id = requested_customer_id
                customer.save(update_fields=["api_id", "updated_at"])

            if not address and copy_only:
                from customer.services.address_transfer import existing_person_address
                incoming = Address(customer=customer)
                self._apply_shopware_address(incoming, address_data, customer=customer,
                                             default_billing_id="", default_shipping_id="")
                address = existing_person_address(customer.addresses.filter(api_id=""), incoming)
            if not address:
                if not can_add_address:
                    raise PermissionDenied
                address = Address(customer=customer)
            roles = address.is_invoice, address.is_shipping
            self._apply_shopware_address(address, address_data, customer=customer,
                                         default_billing_id=default_billing_id, default_shipping_id=default_shipping_id,
                                         use_account_email=not copy_only)
            if copy_only:
                address.is_invoice, address.is_shipping = roles
            address.save()
            if not copy_only and address.is_invoice:
                customer.addresses.exclude(pk=address.pk).update(is_invoice=False)
            if not copy_only and address.is_shipping:
                customer.addresses.exclude(pk=address.pk).update(is_shipping=False)

        logger.info(
            "Shopware->Django: copied address {} for SW6 customer {} as local address {} (customer_created={})",
            requested_address_id,
            requested_customer_id,
            address.pk,
            customer_created,
        )
        return {
            "message": "Shopware-Adresse nach Django übernommen.",
            "address_id": address.pk,
            "customer_id": customer.pk,
            "customer_created": customer_created,
            "shopware_address_id": requested_address_id,
        }

    @staticmethod
    def _shopware_entity_id(response: Any) -> str:
        """Return the first entity ID from a Shopware search response."""
        data = response.get("data", response) if isinstance(response, dict) else response
        items = [data] if isinstance(data, dict) else _safe_list(data)
        for item in items:
            if not isinstance(item, dict):
                continue
            attrs = _safe_attrs(item)
            entity_id = _to_str(item.get("id")) or _to_str(attrs.get("id"))
            if entity_id:
                return entity_id
        return ""

    def _shopware_country_id(self, service: Any, country_code: str) -> str:
        """Resolve a Django ISO country code to Shopware's required country ID."""
        country_code = _to_str(country_code).upper()
        if not country_code:
            raise ValueError("Die Django-Adresse benötigt einen Ländercode für Shopware.")

        response = service.request_post(
            "/search/country",
            payload={
                "filter": [{"type": "equals", "field": "iso", "value": country_code}],
                "limit": 1,
            },
        )
        country_id = self._shopware_entity_id(response)
        if not country_id:
            raise ValueError(f"Das Land '{country_code}' ist in Shopware nicht vorhanden.")
        return country_id

    def _shopware_salutation_id(self, service: Any, customer_data: dict[str, Any]) -> str:
        """Use the customer's salutation, with Shopware's neutral one as fallback."""
        salutation_id = _to_str(customer_data.get("salutationId"))
        if not salutation_id:
            salutation = customer_data.get("salutation")
            if isinstance(salutation, dict):
                salutation_id = _to_str(salutation.get("id")) or _to_str(
                    _safe_attrs(salutation).get("id")
                )
        if salutation_id:
            return salutation_id

        response = service.request_post(
            "/search/salutation",
            payload={
                "filter": [
                    {"type": "equals", "field": "technicalName", "value": "not_specified"}
                ],
                "limit": 1,
            },
        )
        salutation_id = self._shopware_entity_id(response)
        if not salutation_id:
            raise ValueError("Shopware hat keine verwendbare Anrede für die Adresse.")
        return salutation_id

    @staticmethod
    def _shopware_address_payload(
        address: Address,
        *,
        country_id: str = "",
        salutation_id: str = "",
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Map one Django address to the Shopware customer-address payload."""
        company = CustomerWebshopMappingService.company_name(address=address)
        existing = existing or {}
        payload: dict[str, Any] = {
            "firstName": address.first_name or existing.get("firstName") or (address.name1 if not company else "") or ".",
            "lastName": address.last_name or existing.get("lastName") or (address.name2 if not company else "") or ".",
            "street": address.street or ".",
            "zipcode": address.postal_code or ".",
            "city": address.city or ".",
            "company": company,
        }
        if country_id:
            payload["countryId"] = country_id
        if salutation_id:
            payload["salutationId"] = salutation_id
        if address.department:
            payload["department"] = address.department
        if address.phone:
            payload["phoneNumber"] = address.phone
        return payload

    @staticmethod
    def _generated_shopware_address_id(address: Address) -> str:
        """Return a stable Shopware-compatible ID for one local address.

        Shopware accepts client-generated 32-character hexadecimal IDs.  A
        stable value makes the create operation safely retryable when SW6
        responds successfully without a JSON body.
        """
        return uuid5(
            NAMESPACE_URL,
            f"gc-bridge://shopware/customer-address/{address.customer_id}/{address.pk}",
        ).hex

    @transaction.atomic
    def copy_address_to_shopware(self, *, erp_nr: str, django_address_id: int) -> dict[str, Any]:
        return self.export_django_address(erp_nr=erp_nr, django_address_id=django_address_id, copy_only=True)

    def export_django_address(self, *, erp_nr: str, django_address_id: int, copy_only: bool = False) -> dict[str, Any]:
        """Copy one confirmed Django address to its matching Shopware customer.

        This is deliberately the reverse of :meth:`import_shopware_address`:
        it changes only the selected address and writes it to SW6 immediately,
        instead of running the broader customer synchronisation.
        """
        from orders.services.order_sync import _normalize_entity
        from shopware.services import CustomerService

        erp_nr = _to_str(erp_nr)
        if not erp_nr:
            raise ValueError("ERP-Nummer erforderlich.")
        try:
            django_address_id = int(django_address_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Eine gültige Django-Adresse ist erforderlich.") from exc

        addresses = Address.objects.select_related("customer")
        if copy_only:
            # Concurrent clicks for this person must share the same SW6 address identity.
            addresses = addresses.select_for_update()
        address = addresses.filter(pk=django_address_id).first()
        if not address:
            raise ValueError("Django-Adresse nicht gefunden.")
        customer = address.customer
        if customer.erp_nr != erp_nr:
            raise ValueError("Die ausgewählte Adresse gehört nicht zu diesem Django-Kunden.")

        service = CustomerService()
        response = service.get_by_customer_number(erp_nr)
        ids = CustomerIdUpdateService()
        verified = ids._shopware_customer_result(response, number=erp_nr)
        raw = _normalize_entity(verified)
        shopware_customer_id = verified["id"]
        if customer.api_id and ids._shopware_uuid(customer.api_id, "Kunden-ID") != shopware_customer_id:
            raise ValueError(
                "Die lokale Shopware-Kunden-ID stimmt nicht mit dem SW6-Kunden überein. "
                "Bitte zuerst die Kunden-ID prüfen."
            )
        ids._check_customer_link(customer.pk, shopware_customer_id)
        shopware_by_id = ids._shopware_address_index(verified)
        # The stored SW6 address id is the sole indicator: if it is set we upsert
        # under exactly that id (patch when it still exists in SW6, otherwise
        # insert it with the same id). When it is empty a fresh id is generated
        # and a new address is created. Matching by street/zip is deliberately
        # avoided so unrelated addresses at the same location are never touched.
        shopware_address_id = (
            ids._shopware_uuid(address.api_id, "Adress-ID") if address.api_id
            else self._generated_shopware_address_id(address)
        )
        if shopware_address_id == shopware_customer_id:
            raise ValueError("Kunden-ID und Adress-ID dürfen nicht identisch sein.")
        ids._check_address_link(address.pk, shopware_address_id)
        shopware_address = _normalize_entity(shopware_by_id.get(shopware_address_id)) or {}

        if copy_only and not all(_to_str(getattr(address, field)) for field in ("first_name", "last_name", "city", "street")):
            raise ValueError("Shopware benötigt Vorname, Nachname, Straße und Ort.")
        if copy_only and address.api_id and not shopware_address:
            raise ValueError("Die gespeicherte SW6-Adress-ID fehlt bei diesem Shopkunden. Bitte die Zuordnung prüfen.")
        country_id = self._shopware_country_id(service, address.country_code)
        if copy_only:
            salutation = CustomerWebshopMappingService.translate_salutation_to_de(address.title)
            if salutation in ("Frau", "Herr"):
                response = service.request_post("/search/salutation", payload={
                    "filter": [{"type": "equals", "field": "displayName", "value": salutation}], "limit": 1,
                })
                salutation_id = self._shopware_entity_id(response)
            else:
                salutation_id = _to_str(shopware_address.get("salutationId"))
        else:
            salutation_id = self._shopware_salutation_id(service, raw)
        payload = self._shopware_address_payload(
            address,
            country_id=country_id,
            salutation_id=salutation_id,
            existing=shopware_address,
        )

        if copy_only:
            payload["zipcode"] = address.postal_code

        if shopware_address:
            service.request_patch(f"/customer-address/{shopware_address_id}", payload=payload)
            created = False
        else:
            # A stored SW6 id that no longer exists in SW6 is re-created under the
            # same id; without a stored id a fresh one is generated.
            payload["id"] = shopware_address_id
            payload["customerId"] = shopware_customer_id
            service.request_post("/customer-address", payload=payload)
            created = True

        if copy_only:
            saved_customer = ids._shopware_customer_result(service.get_by_customer_number(erp_nr), number=erp_nr)
            if saved_customer["id"] != shopware_customer_id:
                raise ValueError("Das verknüpfte Shopkonto hat sich geändert. Bitte neu laden.")
            saved = ids._verify_shopware_address(saved_customer, shopware_address_id)
            if any(_to_str(saved.get(k)) != _to_str(v) for k, v in payload.items() if k not in ("id", "customerId")):
                raise ValueError("Shopware hat die Adressdaten nicht vollständig bestätigt. Bitte neu laden.")

        default_updates: dict[str, str] = {}
        if address.is_invoice or not _to_str(raw.get("defaultBillingAddressId")):
            default_updates["defaultBillingAddressId"] = shopware_address_id
        if address.is_shipping or not _to_str(raw.get("defaultShippingAddressId")):
            default_updates["defaultShippingAddressId"] = shopware_address_id
        if default_updates and not copy_only:
            service.update_customer(shopware_customer_id, default_updates)

        with transaction.atomic():
            locked_customer = Customer.objects.select_for_update().filter(pk=customer.pk).first()
            locked_address = Address.objects.select_for_update().filter(
                pk=django_address_id, customer=locked_customer
            ).first()
            if not locked_customer or not locked_address:
                raise ValueError("Django-Kunde oder Adresse wurde zwischenzeitlich geändert.")
            if not locked_customer.api_id:
                locked_customer.api_id = shopware_customer_id
                locked_customer.save(update_fields=["api_id", "updated_at"])
            if locked_address.api_id != shopware_address_id:
                locked_address.api_id = shopware_address_id
                locked_address.save(update_fields=["api_id", "updated_at"])

        logger.info(
            "Django->Shopware: copied local address {} for customer {} as Shopware address {}",
            django_address_id,
            erp_nr,
            shopware_address_id,
        )
        return {
            "message": "Django-Adresse nach Shopware übernommen.",
            "address_id": django_address_id,
            "shopware_address_id": shopware_address_id,
            "created": created,
        }

    def adopt_bridge_defaults(self, *, address_id: int, confirmation: dict, user_id: int) -> dict:
        """Copy verified default flags only. Never write to Shopware or Microtech."""
        from django.contrib.admin.models import CHANGE, LogEntry
        from customer.services.customer_upsert_microtech import (
            CustomerUpsertMicrotechService as Upsert, _inventory_number,
        )
        from microtech.services import microtech_connection
        from shopware.services import CustomerService

        roles = confirmation.get("roles")
        fields = {"shipping": ("is_shipping", "Shipping"), "billing": ("is_invoice", "Billing")}
        if roles not in (["shipping"], ["billing"]):
            raise ValueError("Bitte die zu übernehmenden Adressrollen prüfen.")
        ids = CustomerIdUpdateService
        erp_nr = confirmation.get("erp_nr")
        if not isinstance(erp_nr, str) or not erp_nr.isascii() or not erp_nr.isdigit():
            raise ValueError("Ungültige Kundennummer.")
        customer_id = ids._shopware_uuid(confirmation.get("customer_id"), "Kunden-ID")
        sw_id = ids._shopware_uuid(confirmation.get("address_id"), "Adress-ID")
        ans = _inventory_number(confirmation.get("ans_nr"))
        asp = _inventory_number(confirmation.get("asp_nr"))
        stale = "Die Zuordnung hat sich geändert. Bitte erneut suchen."
        if ans is None or not Address.objects.filter(pk=address_id, customer__erp_nr=erp_nr).exists():
            raise ValueError(stale)

        # No row locks during the two remote reads.
        shop = ids._shopware_customer_result(
            CustomerService().get_by_customer_number(erp_nr), customer_id=customer_id, number=erp_nr,
        )
        ids._verify_shopware_address(shop, sw_id)
        with microtech_connection() as client:
            remote = Upsert._customer_from_result(client.request_customer(erp_nr))
        if ans not in Upsert._validate_customer_inventory(remote, int(erp_nr)):
            raise ValueError(stale)
        postal = next(a for a in remote["addresses"] if _inventory_number(a["addressSubNumber"]) == ans)
        flags = Upsert._contact_flags(postal.get("contacts"), int(erp_nr), ans)
        if (flags and [n for n, active in flags.items() if active] != [asp]) or (not flags and asp is not None):
            raise ValueError("Der Standardkontakt in Microtech ist nicht mehr eindeutig zugeordnet.")
        for role in roles:
            _, key = fields[role]
            number = _inventory_number(remote.get(f"default{key}AddressNumber"))
            flag = f"isDefault{key}"
            marked = [a for a in remote["addresses"] if a.get(flag) is True]
            if (
                ids._shopware_uuid(shop.get(f"default{key}AddressId"), "Adress-ID") != sw_id
                or number not in (None, ans)
                or (number is None and not marked)
                or (marked and marked != [postal])
                or (flag in postal and postal[flag] is not True)
            ):
                raise ValueError("Shopware und Microtech stimmen nicht mehr überein. Bitte erneut suchen.")

        with transaction.atomic():
            customer = Customer.objects.select_for_update().filter(erp_nr=erp_nr).first()
            if not customer or ids._shopware_uuid(customer.api_id, "Kunden-ID") != customer_id:
                raise ValueError(stale)
            addresses = list(customer.addresses.select_for_update())
            target = next((a for a in addresses if a.pk == address_id), None)
            if (
                not target or ids._shopware_uuid(target.api_id, "Adress-ID") != sw_id
                or (target.erp_ans_nr, target.erp_asp_nr) != (ans, asp)
                or target.erp_nr not in (None, int(erp_nr))
                or any(a.pk != address_id and (a.erp_ans_nr, a.erp_asp_nr) == (ans, asp) for a in addresses)
            ):
                raise ValueError(stale)
            ids._check_address_link(address_id, sw_id)
            keys = [fields[role][0] for role in roles]
            previous = {key: sorted(a.pk for a in addresses if getattr(a, key)) for key in keys}
            if previous != confirmation.get("previous") or any(getattr(target, key) for key in keys):
                raise ValueError(stale)
            for key, old_ids in previous.items():
                if old_ids:
                    customer.addresses.filter(pk__in=old_ids).update(**{key: False})
            customer.addresses.filter(pk=address_id).update(**dict.fromkeys(keys, True))
            LogEntry.objects.log_actions(
                user_id=user_id, queryset=Address.objects.filter(pk=address_id), action_flag=CHANGE,
                change_message=f"Standardadressen in die Bridge übernommen. Bisherige Zuordnungen {previous}",
            )
        return {"address_id": address_id, "roles": roles}

    @transaction.atomic
    def save_default_selection(self, *, erp_nr: str, targets: dict, user_id: int) -> dict:
        """Lock and recheck all explicitly selected rows before changing either system."""
        from django.contrib.admin.models import CHANGE, LogEntry

        if not isinstance(erp_nr, str) or not erp_nr.isdecimal() or not isinstance(targets, dict) or not targets:
            raise ValueError("Kunde oder Standardauswahl fehlt.")
        if targets.keys() - {"shipping", "billing"}:
            raise ValueError("Ungültige Adressrolle.")
        customer = Customer.objects.select_for_update().filter(erp_nr=erp_nr).first()
        if not customer:
            raise ValueError("Kunde fehlt.")
        addresses = {a.pk: a for a in customer.addresses.select_for_update()}
        for target in targets.values():
            if not isinstance(target, dict) or type(target.get("address_id")) is not int:
                raise ValueError("Ungültige Adressauswahl.")
            address = addresses.get(target["address_id"])
            if (not address or not isinstance(target.get("defaults"), list)
                    or any(type(n) is not int or n < 0 for n in target["defaults"])
                    or CustomerIdUpdateService._shopware_uuid(target.get("api_id"), "Adress-ID")
                    != CustomerIdUpdateService._shopware_uuid(address.api_id, "Adress-ID")
                    or address.erp_ans_nr is None or target.get("ans_nr") != address.erp_ans_nr
                    or target.get("asp_nr") != address.erp_asp_nr):
                raise ValueError("Die Zuordnung hat sich geändert. Bitte erneut prüfen.")
            CustomerIdUpdateService._check_contact_assignment(address, address.erp_ans_nr, address.erp_asp_nr)
        role = "shipping" if "shipping" in targets else "billing"
        selected = targets[role]
        paired = targets["billing"] if len(targets) == 2 else None
        result = self.set_address_default(
            erp_nr=erp_nr, django_address_id=selected["address_id"], role=role,
            expected_defaults=selected["defaults"], paired=paired,
        )
        LogEntry.objects.log_actions(
            user_id=user_id, queryset=customer.addresses.filter(pk__in=[t["address_id"] for t in targets.values()]),
            action_flag=CHANGE, change_message=json.dumps({"defaults": targets}, ensure_ascii=False),
        )
        return result

    def set_address_default(
        self,
        *,
        erp_nr: str,
        django_address_id: int,
        role: str,
        follow_shopware: bool = False,
        expected_defaults: list[int] | None = None,
        paired: dict | None = None,
    ) -> dict[str, Any]:
        """Set one fully mapped address as billing or shipping in all systems.

        Django is the mapping hub: its address must carry both the Shopware
        address ID and the Microtech address sub-number.  This prevents a
        default selection from being applied to unrelated addresses.
        """
        from microtech.services import microtech_connection
        from shopware.services import CustomerService

        erp_nr = _to_str(erp_nr)
        if not erp_nr:
            raise ValueError("ERP-Nummer erforderlich.")
        try:
            django_address_id = int(django_address_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Eine gültige Django-Adresse ist erforderlich.") from exc

        role_fields = {
            "billing": ("is_invoice", "defaultBillingAddressId"),
            "shipping": ("is_shipping", "defaultShippingAddressId"),
        }
        if role not in role_fields:
            raise ValueError("Rolle muss 'billing' oder 'shipping' sein.")
        django_field, shopware_field = role_fields[role]

        address = Address.objects.select_related("customer").filter(pk=django_address_id).first()
        if not address:
            raise ValueError("Django-Adresse nicht gefunden.")
        customer = address.customer
        if customer.erp_nr != erp_nr:
            raise ValueError("Die ausgewählte Adresse gehört nicht zu diesem Django-Kunden.")
        if not _UUID_RE.fullmatch(_to_str(address.api_id)):
            raise ValueError(
                "Die Adresse ist noch nicht lückenlos mit Shopware verknüpft. "
                "Bitte zuerst die SW6-Adresszuordnung herstellen."
            )
        shopware_address_id = CustomerIdUpdateService._shopware_uuid(address.api_id, "Adress-ID")
        try:
            microtech_address_number = int(address.erp_ans_nr)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Die Adresse ist noch nicht lückenlos mit Microtech verknüpft. "
                "Bitte zuerst die Microtech-Anschrift zuordnen."
            ) from exc
        if microtech_address_number < 0:
            raise ValueError("Die Microtech-AnsNr darf nicht negativ sein.")

        shopware_service = CustomerService()
        response = shopware_service.get_by_customer_number(erp_nr)
        shopware_customer = CustomerIdUpdateService._shopware_customer_result(response, number=erp_nr)
        shopware_customer_id = shopware_customer["id"]
        if not customer.api_id or CustomerIdUpdateService._shopware_uuid(customer.api_id, "Kunden-ID") != shopware_customer_id:
            raise ValueError(
                "Die lokale Shopware-Kunden-ID stimmt nicht mit dem SW6-Kunden überein. "
                "Bitte zuerst die Kunden-ID prüfen."
            )

        shopware_addresses = CustomerIdUpdateService._shopware_address_index(shopware_customer)
        if shopware_address_id not in shopware_addresses:
            raise ValueError("Die SW6-Adresse gehört nicht zu diesem Shopware-Kunden.")
        if follow_shopware and _to_str(shopware_customer.get(shopware_field)).replace("-", "").lower() != shopware_address_id:
            raise ValueError("Die Shopware-Standardadresse wurde geändert. Bitte erneut suchen.")

        from customer.services.customer_upsert_microtech import (
            CustomerUpsertMicrotechService, _to_int as _mt_int,
        )

        contact_service = CustomerUpsertMicrotechService()
        with microtech_connection() as microtech_client:
            remote = contact_service._customer_from_result(microtech_client.request_customer(erp_nr))
            if _to_str(remote.get("customerNumber")) != erp_nr:
                raise ValueError("Microtech lieferte nicht den ausgewählten Kunden.")
            contact_service._validate_customer_inventory(remote, int(erp_nr))
            remote_addresses = remote.get("addresses")
            if not isinstance(remote_addresses, list):
                raise ValueError("Microtech lieferte keine vollständige Anschriftenliste.")
            selected_remote = next(
                (item for item in remote_addresses if isinstance(item, dict)
                 and _mt_int(item.get("addressSubNumber")) == microtech_address_number),
                None,
            )
            if selected_remote is None:
                raise ValueError("Die ausgewählte Microtech-Anschrift existiert nicht mehr.")
            if expected_defaults is not None:
                flags = contact_service._contact_flags(
                    selected_remote.get("contacts"), int(erp_nr), microtech_address_number,
                )
                if sorted(nr for nr, active in flags.items() if active) != expected_defaults:
                    raise ValueError("Der Standard hat sich geändert. Bitte erneut prüfen.")
            other_shopware_field = (
                "defaultShippingAddressId" if role == "billing"
                else "defaultBillingAddressId"
            )
            other_shopware_id = _to_str(shopware_customer.get(other_shopware_field)).lower().replace("-", "")
            other_local = None
            if paired is not None:
                other_local = customer.addresses.filter(pk=paired["address_id"]).first()
                if not other_local:
                    raise ValueError("Die zweite Adresse gehört nicht zu diesem Kunden.")
                other_shopware_id = CustomerIdUpdateService._shopware_uuid(other_local.api_id, "Adress-ID")
                if other_shopware_id not in shopware_addresses:
                    raise ValueError("Die zweite SW6-Adresse gehört nicht zu diesem Kunden.")
                other_remote = next((item for item in remote_addresses
                                     if _mt_int(item["addressSubNumber"]) == other_local.erp_ans_nr), None)
                if not other_remote:
                    raise ValueError("Die zweite Microtech-Anschrift fehlt.")
                flags = contact_service._contact_flags(other_remote.get("contacts"), int(erp_nr), other_local.erp_ans_nr)
                if sorted(n for n, active in flags.items() if active) != paired["defaults"]:
                    raise ValueError("Der zweite Standardkontakt hat sich geändert. Bitte erneut prüfen.")
            elif other_shopware_id in shopware_addresses:
                if other_shopware_id == shopware_address_id:
                    other_local = address
                else:
                    other_candidates = CustomerIdUpdateService._shopware_links(Address, other_shopware_id).filter(customer=customer)
                    other_role = "is_shipping" if role == "billing" else "is_invoice"
                    flagged = other_candidates.filter(**{other_role: True})
                    flagged_count = flagged.count()
                    if flagged_count == 1:
                        other_local = flagged.first()
                    elif flagged_count > 1 or other_candidates.count() > 1:
                        raise ValueError(
                            "Die andere Shopware-Standardadresse hat mehrere lokale Ansprechpartner. "
                            "Bitte die Zuordnung zuerst bereinigen."
                        )
                    else:
                        other_local = other_candidates.first()
            other_number = _mt_int(other_local.erp_ans_nr) if other_local else None
            if other_number == microtech_address_number and other_shopware_id != shopware_address_id:
                raise ValueError("Für dieselbe Microtech-Anschrift bitte eine Shopware-Adresse für beide Standards wählen.")
            if other_number is None or not any(
                isinstance(item, dict) and _mt_int(item.get("addressSubNumber")) == other_number
                for item in remote_addresses
            ):
                raise ValueError(
                    "Die andere Shopware-Standardadresse ist nicht mit einer Microtech-Anschrift zugeordnet."
                )
            shipping_number = other_number if role == "billing" else microtech_address_number
            billing_number = microtech_address_number if role == "billing" else other_number
            selected_contact = _mt_int(address.erp_asp_nr)
            other_contact = _mt_int(other_local.erp_asp_nr)
            if other_contact is None and other_number != microtech_address_number:
                other_remote = next(item for item in remote_addresses
                                    if _mt_int(item["addressSubNumber"]) == other_number)
                flags = contact_service._contact_flags(other_remote.get("contacts"), int(erp_nr), other_number)
                current = [number for number, active in flags.items() if active]
                if flags and len(current) != 1:
                    raise ValueError("Der anderen Standardanschrift fehlt ein eindeutiger Microtech-Ansprechpartner.")
                if current:
                    other_contact = current[0]
            contact_pairs = {
                (sub_number, contact_number)
                for sub_number, contact_number in (
                    (microtech_address_number, selected_contact),
                    (other_number, other_contact),
                )
                if contact_number is not None
            }
            if len({sub for sub, _ in contact_pairs}) != len(contact_pairs):
                raise ValueError("Eine Microtech-Anschrift kann nur einen Standard-Ansprechpartner haben.")
            for sub_number in {microtech_address_number, other_number}:
                matched_addresses = [
                    item for item in remote_addresses if isinstance(item, dict)
                    and _mt_int(item.get("addressSubNumber")) == sub_number
                ]
                if len(matched_addresses) != 1 or not isinstance(matched_addresses[0].get("contacts"), list):
                    raise ValueError("Microtech lieferte keine eindeutige Anschrift mit Ansprechpartnern.")
                contacts = matched_addresses[0]["contacts"]
                contact_number = dict(contact_pairs).get(sub_number)
                if contact_number is None:
                    if contacts:
                        raise ValueError(
                            f"Bitte für AnsNr {sub_number} zuerst den Microtech-Ansprechpartner zuordnen."
                        )
                    continue
                if sum(
                    isinstance(item, dict) and _mt_int(item.get("contactNumber")) == contact_number
                    for item in contacts
                ) != 1:
                    raise ValueError("Ein ausgewählter Microtech-Ansprechpartner ist nicht eindeutig vorhanden.")
                contact_service._contact_flags(contacts, int(erp_nr), sub_number)
            shipping_local = address if role == "shipping" else other_local
            billing_local = address if role == "billing" else other_local
            if shipping_local is None or billing_local is None:
                raise ValueError("Liefer- und Rechnungsanschrift müssen lokal zugeordnet sein.")
            tax_category = contact_service._build_customer_input(
                customer=customer, address=shipping_local, billing_address=billing_local,
            ).get("taxCategory")

            # Compare the complete pair before changing either remote system.
            shop_current = _to_str(shopware_customer.get(shopware_field)).replace("-", "").lower()
            selected = {sub: number for sub, number in contact_pairs if paired is not None or sub == microtech_address_number}
            mt_current = all(
                _mt_int(remote.get(f"default{key}AddressNumber")) == expected
                and all(a.get(f"isDefault{key}") is (_mt_int(a["addressSubNumber"]) == expected)
                        for a in remote_addresses)
                for key, expected in (("Shipping", shipping_number), ("Billing", billing_number))
            ) and not any(
                contact_service.contact_default_changes(remote, sub, number) for sub, number in selected.items()
            )
            updates = {}
            if not follow_shopware and shop_current != shopware_address_id:
                updates[shopware_field] = shopware_address_id
            if paired is not None and _to_str(shopware_customer.get(other_shopware_field)).lower().replace("-", "") != other_shopware_id:
                updates[other_shopware_field] = other_shopware_id
            if updates:
                shopware_service.update_customer(shopware_customer_id, updates)
            if not mt_current:
                contact_service.set_default_address_pair(
                    client=microtech_client, erp_nr=erp_nr,
                    shipping_ans_nr=shipping_number, billing_ans_nr=billing_number,
                    tax_category=tax_category, selected_contacts=selected, force=True,
                )

        with transaction.atomic():
            locked_customer = Customer.objects.select_for_update().filter(pk=customer.pk).first()
            if not locked_customer:
                raise ValueError("Django-Kunde wurde zwischenzeitlich geändert.")
            locked_addresses = locked_customer.addresses
            # The verified pair can resolve both roles to the same contact.
            # Do not keep another contact marked for the second role locally.
            if other_shopware_id == shopware_address_id:
                locked_addresses.update(is_shipping=False, is_invoice=False)
                locked_addresses.filter(pk=django_address_id).update(is_shipping=True, is_invoice=True)
            elif paired is not None:
                locked_addresses.update(is_shipping=False, is_invoice=False)
                locked_addresses.filter(pk=shipping_local.pk).update(is_shipping=True)
                locked_addresses.filter(pk=billing_local.pk).update(is_invoice=True)
            else:
                locked_addresses.update(**{django_field: False})
                locked_addresses.filter(pk=django_address_id).update(**{django_field: True})

        logger.info(
            "Address default synchronized: customer={} role={} django_address={} shopware_address={} microtech_ans_nr={}",
            erp_nr,
            role,
            django_address_id,
            shopware_address_id,
            microtech_address_number,
        )
        return {
            "message": (
                "Rechnungsadresse" if role == "billing" else "Lieferadresse"
            ) + " in SW6, Django und Microtech gesetzt.",
            "role": role,
            "address_id": django_address_id,
            "shopware_address_id": shopware_address_id,
            "microtech_address_number": microtech_address_number,
        }

    @staticmethod
    def _linked_shopware_address(customer: Customer, api_id: str) -> Address | None:
        rows = CustomerIdUpdateService._shopware_links(Address, api_id).filter(customer=customer)
        if rows.count() > 1:
            raise ValueError(
                "Der Shopware-Adresse sind mehrere lokale Ansprechpartner zugeordnet. "
                "Bitte die Zuordnung vor dem Import prüfen."
            )
        return rows.first()

    def _shopware_to_django(self, erp_nr: str) -> dict[str, Any]:
        """Import customer + addresses from Shopware into Django."""
        from orders.services.order_sync import _normalize_entity
        from shopware.services import CustomerService

        ids = CustomerIdUpdateService()
        response = CustomerService().get_by_customer_number(erp_nr)
        verified = ids._shopware_customer_result(response, number=erp_nr)
        customer_id = verified["id"]
        verified["addresses"] = list(ids._shopware_address_index(verified).values())
        customer = Customer.objects.filter(erp_nr=erp_nr).first()
        if customer and customer.api_id and ids._shopware_uuid(customer.api_id, "Kunden-ID") != customer_id:
            raise ValueError("Die lokale Shopware-Kunden-ID stimmt nicht mit dem SW6-Kunden überein.")
        if not customer:
            customer = ids._shopware_links(Customer, customer_id).first() or Customer(erp_nr=erp_nr)
        return self._import_shopware_customer(customer, _normalize_entity(verified), customer_id)

    @transaction.atomic
    def _import_shopware_customer(self, customer: Customer, raw: dict[str, Any], customer_id: str) -> dict[str, Any]:
        CustomerIdUpdateService._check_customer_link(customer.pk, customer_id)
        self._apply_shopware_customer(customer, raw, shopware_customer_id=customer_id)
        customer.save()

        addresses_raw = raw["addresses"]
        default_billing_id = _to_str(raw.get("defaultBillingAddressId")).replace("-", "").lower()
        default_shipping_id = _to_str(raw.get("defaultShippingAddressId")).replace("-", "").lower()
        addr_count = 0
        seen_addr_ids: set[int] = set()

        for addr_data in addresses_raw:
            api_id = addr_data["id"]
            addr = self._linked_shopware_address(customer, api_id)
            CustomerIdUpdateService._check_address_link(addr.pk if addr else None, api_id)
            if not addr:
                # Never borrow the first contact or another SW6 id at the
                # same street. Only an unambiguous person can be linked.
                fields = {
                    "street": _to_str(addr_data.get("street")),
                    "postal_code": _to_str(addr_data.get("zipcode")),
                    "city": _to_str(addr_data.get("city")),
                    "first_name": _to_str(addr_data.get("firstName")),
                    "last_name": _to_str(addr_data.get("lastName")),
                }
                if all(fields.values()):
                    unlinked = customer.addresses.filter(
                        api_id="", **{f"{key}__iexact": value for key, value in fields.items()},
                    )
                    company = _to_str(addr_data.get("company")).casefold()
                    matches = [
                        row for row in unlinked
                        if CustomerWebshopMappingService.company_name(address=row).casefold() == company
                    ]
                    if len(matches) == 1:
                        addr = matches[0]
            if not addr:
                addr = Address(customer=customer)

            self._apply_shopware_address(
                addr,
                addr_data,
                customer=customer,
                default_billing_id=default_billing_id,
                default_shipping_id=default_shipping_id,
            )
            addr.save()
            seen_addr_ids.add(addr.pk)
            addr_count += 1

        # A Microtech contact can legitimately have no Shopware address.
        if seen_addr_ids:
            others = customer.addresses.exclude(id__in=seen_addr_ids)
            others.filter(
                erp_ans_nr__isnull=True, erp_ans_id__isnull=True,
                billing_orders__isnull=True, shipping_orders__isnull=True,
            ).exclude(api_id="").delete()
            others.exclude(api_id="").update(api_id="")
            if default_billing_id:
                others.update(is_invoice=False)
            if default_shipping_id:
                others.update(is_shipping=False)

        logger.info("Shopware->Django: {} synced ({} addresses)", customer.erp_nr, addr_count)
        return {"message": f"Kunde aus Shopware importiert ({addr_count} Adressen)"}

    def _django_to_shopware(self, erp_nr: str) -> dict[str, Any]:
        """Sync Django customer + addresses to Shopware (upsert)."""
        from orders.services.order_sync import _normalize_entity

        customer = Customer.objects.filter(erp_nr=erp_nr).first()
        if not customer:
            self._shopware_to_django(erp_nr)
            customer = Customer.objects.filter(erp_nr=erp_nr).first()
            if not customer:
                raise ValueError(f"Kunde {erp_nr} weder in Django noch in Shopware gefunden.")

        from shopware.services import CustomerService
        service = CustomerService()

        ids = CustomerIdUpdateService()
        if customer.api_id:
            customer_id = ids._shopware_uuid(customer.api_id, "Kunden-ID")
            verified = ids._shopware_customer_result(service.get_by_id(customer_id), customer_id=customer_id)
        else:
            verified = ids._shopware_customer_result(service.get_by_customer_number(erp_nr), number=erp_nr)
            customer_id = verified["id"]
        ids._check_customer_link(customer.pk, customer_id)
        sw_raw = _normalize_entity(verified)
        sw_by_id = _normalize_entity(ids._shopware_address_index(verified))
        default_country_id = ""
        default_salutation_id = ""
        for swa in sw_by_id.values():
            if not default_country_id:
                default_country_id = _to_str(swa.get("countryId"))
            if not default_salutation_id:
                default_salutation_id = _to_str(swa.get("salutationId"))

        if not default_salutation_id:
            default_salutation_id = _to_str(sw_raw.get("salutationId"))

        # Upsert Django addresses into Shopware
        django_addresses = list(customer.addresses.all())
        address_ids = [
            ids._shopware_uuid(addr.api_id, "Adress-ID") if addr.api_id else self._generated_shopware_address_id(addr)
            for addr in django_addresses
        ]
        if len(address_ids) != len(set(address_ids)):
            raise ValueError("Mehrere lokale Ansprechpartner sind derselben Shopware-Adresse zugeordnet.")
        for addr, api_id in zip(django_addresses, address_ids):
            if api_id == customer_id:
                raise ValueError("Kunden-ID und Adress-ID dürfen nicht identisch sein.")
            ids._check_address_link(addr.pk, api_id)
        if customer.api_id != customer_id:
            customer.api_id = customer_id
            customer.save(update_fields=["api_id", "updated_at"])

        addr_count = 0
        for addr, sw_addr_id in zip(django_addresses, address_ids):
            sw_match = sw_by_id.get(sw_addr_id)
            payload = self._shopware_address_payload(addr, existing=sw_match)

            if sw_match:
                # Update existing Shopware address
                service.request_patch(f"/customer-address/{sw_addr_id}", payload=payload)
            else:
                # Create new address in Shopware
                payload["id"] = sw_addr_id
                payload["customerId"] = customer.api_id
                payload["countryId"] = default_country_id
                payload["salutationId"] = default_salutation_id
                service.request_post("/customer-address", payload=payload)
            if not addr.api_id:
                addr.api_id = sw_addr_id
                addr.save(update_fields=["api_id", "updated_at"])
            addr_count += 1

        service.update_customer_number(customer.api_id, erp_nr)
        logger.info("Django->Shopware: {} synced ({} addresses)", erp_nr, addr_count)
        return {"message": f"Shopware verknuepft ({addr_count} Adressen synchronisiert)"}

    def _microtech_to_django(self, erp_nr: str) -> dict[str, Any]:
        """Import customer + addresses from Microtech into Django."""
        from customer.services.customer_sync import CustomerSyncService
        svc = CustomerSyncService()
        customer = svc.sync_from_microtech(erp_nr)
        addr_count = customer.addresses.count()
        logger.info("Microtech->Django: {} synced ({} addresses)", erp_nr, addr_count)
        return {"message": f"Kunde aus Microtech importiert ({addr_count} Adressen)"}

    def _django_to_microtech(self, erp_nr: str) -> dict[str, Any]:
        """Push customer + ALL addresses from Django to Microtech."""
        customer = Customer.objects.filter(erp_nr=erp_nr).first()
        if not customer:
            # Auto-create from Microtech first
            self._microtech_to_django(erp_nr)
            customer = Customer.objects.filter(erp_nr=erp_nr).first()
            if not customer:
                raise ValueError(f"Kunde {erp_nr} weder in Django noch in Microtech gefunden.")

        all_addresses = list(customer.addresses.all())
        if not all_addresses:
            raise ValueError(f"Kunde {erp_nr} hat keine Adressen in Django.")

        from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService
        from microtech.services import microtech_connection

        svc = CustomerUpsertMicrotechService()
        shipping = svc._unique_default_address(customer, "is_shipping")
        billing = svc._unique_default_address(customer, "is_invoice")
        if len(all_addresses) > 1 and (not shipping or not billing):
            raise ValueError("Bitte zuerst Liefer- und Rechnungsanschrift mit eindeutigem Ansprechpartner auswählen.")
        shipping = shipping or all_addresses[0]
        billing = billing or shipping
        with microtech_connection() as client:
            result = svc.upsert_customer(
                customer,
                shipping_address=shipping,
                billing_address=billing,
                erp=client,
            )
            address_number = int(result.erp_nr)
            written_addresses = {result.shipping_ans_nr, result.billing_ans_nr}
            written_pairs = {
                (result.shipping_ans_nr, shipping.erp_asp_nr),
                (result.billing_ans_nr, billing.erp_asp_nr),
            }
            for addr in all_addresses:
                if addr.pk in {shipping.pk, billing.pk}:
                    continue
                if addr.erp_asp_nr is not None and (addr.erp_ans_nr, addr.erp_asp_nr) in written_pairs:
                    continue
                if addr.erp_ans_nr in written_addresses:
                    # Updating the postal address again with both roles false
                    # would undo the defaults just verified for this AnsNr.
                    svc._upsert_contact_person_graphql(
                        client=client, address_number=address_number,
                        address_sub_number=addr.erp_ans_nr, address=addr, make_default=False,
                    )
                else:
                    written_addresses.add(svc._upsert_postal_address_graphql(
                        client=client, address_number=address_number, address=addr,
                        is_shipping=False, is_invoice=False, make_default=False,
                        na1_mode="auto", na1_static_value="",
                        known_address_sub_numbers=result.known_address_sub_numbers,
                        include_email=False,
                    ))
                written_pairs.add((addr.erp_ans_nr, addr.erp_asp_nr))

        addr_count = len(all_addresses)
        msg = f"Kunde nach Microtech uebertragen ({addr_count} Adressen)"
        if result.is_new_customer:
            msg += " [NEU]"
        logger.info("Django->Microtech: {} upserted ({} addresses)", erp_nr, addr_count)
        return {"message": msg}


class ShopwareMergeError(ValueError):
    """Safe plugin/transport failure; never includes a raw upstream response."""

    def __init__(self, message: str, *, code: str, status: int = 502, uncertain: bool = False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.uncertain = uncertain


class ShopwareCustomerMergeService(BaseService):
    """Delegate the complete SW6 merge to the transactional Shopware plugin.

    Django never reads/writes a password hash and never falls back to a series
    of customer/address/order API mutations. The selected target ID survives.
    """

    ENDPOINT = "/_action/gc-customer-merge"
    VERIFIED_FIELDS = ("credentials", "addresses", "orders", "defaults", "identity")
    # Request and return only displayable business fields, never password hashes,
    # recovery/registration tokens or arbitrary extension payloads.
    CUSTOMER_COMPARISON_FIELDS = (
        "id", "customerNumber", "email", "firstName", "lastName", "company", "title",
        "salutationId", "vatIds", "accountType", "birthday", "active", "guest",
        "lastLogin", "firstLogin", "createdAt", "groupId", "salesChannelId", "languageId",
        "lastPaymentMethodId", "requestedGroupId", "affiliateCode", "campaignCode",
        "doubleOptInRegistration", "doubleOptInEmailSentDate", "doubleOptInConfirmDate",
        "defaultBillingAddressId", "defaultShippingAddressId",
    )
    ADDRESS_COMPARISON_FIELDS = (
        "id", "customerId", "salutationId", "title", "firstName", "lastName", "company",
        "department", "street", "additionalAddressLine1", "additionalAddressLine2",
        "zipcode", "city", "countryId", "countryStateId", "phoneNumber",
    )

    def _comparison_snapshot(self, payload: dict) -> dict:
        """Read both customers and every address without truncating large collections."""
        from shopware.services import CustomerService

        service = CustomerService()
        ids = [payload["sourceId"], payload["targetId"]]
        try:
            response = service._request_with_retry("request_post", "/search/customer", payload={
                "ids": ids, "limit": 2,
                "includes": {"customer": list(self.CUSTOMER_COMPARISON_FIELDS)},
            })
            customers = {}
            for item in response["data"]:
                attrs = _safe_attrs(item)
                customer = {field: attrs.get(field) for field in self.CUSTOMER_COMPARISON_FIELDS}
                customer["id"] = self._id(item.get("id") or attrs.get("id"), "Kunde")
                customers[customer["id"]] = {**customer, "addresses": []}
            if set(customers) != set(ids):
                raise ValueError("Unvollständige Kundenansicht")
            page, seen = 1, set()
            while True:
                response = service._request_with_retry("request_post", "/search/customer-address", payload={
                    "filter": [{"type": "equalsAny", "field": "customerId", "value": ids}],
                    "limit": 100, "page": page, "total-count-mode": 1,
                    "sort": [{"field": "id", "order": "ASC"}],
                    "associations": {"country": {}, "countryState": {}, "salutation": {}},
                    "includes": {
                        "customer_address": [*self.ADDRESS_COMPARISON_FIELDS, "country", "countryState", "salutation"],
                        "country": ["iso", "name"], "country_state": ["shortCode", "name"],
                        "salutation": ["displayName"],
                    },
                })
                rows, total = response["data"], response["total"]
                if not isinstance(rows, list) or type(total) is not int or total < 0:
                    raise ValueError("Unvollständige Adressansicht")
                for item in rows:
                    attrs = _safe_attrs(item)
                    address = {field: attrs.get(field) for field in self.ADDRESS_COMPARISON_FIELDS}
                    address["id"] = self._id(item.get("id") or attrs.get("id"), "Adresse")
                    if address["id"] in seen or address["customerId"] not in customers:
                        raise ValueError("Abweichende Adressansicht")
                    seen.add(address["id"])
                    for association, field in (("country", "name"), ("countryState", "name"), ("salutation", "displayName")):
                        value = attrs.get(association)
                        address[association] = _to_str(_safe_attrs(value).get(field)) if isinstance(value, dict) else ""
                    customers[address["customerId"]]["addresses"].append(address)
                if len(seen) == total:
                    break
                if not rows or len(seen) > total:
                    raise ValueError("Unvollständige Adressansicht")
                page += 1
            return {"source": customers[ids[0]], "target": customers[ids[1]]}
        except Exception:
            raise ShopwareMergeError(
                "Die Kunden- und Adressfelder konnten nicht vollständig aus Shopware geladen werden. "
                "Bitte die Vorschau erneut laden. Es wurde kein Merge gestartet.",
                code="GC_MERGE_COMPARISON_UNAVAILABLE",
            ) from None

    @staticmethod
    def _id(value: Any, label: str) -> str:
        value = _to_str(value).lower()
        if not re.fullmatch(r"[0-9a-f]{32}", value):
            raise ValueError(f"{label} muss eine gültige 32-stellige Shopware-ID sein.")
        return value

    def _payload(
        self, *, keep_sw_id: str, delete_sw_id: str,
        default_billing_address_id: str = "", default_shipping_address_id: str = "",
    ) -> dict[str, str]:
        target = self._id(keep_sw_id, "Zielkunde")
        source = self._id(delete_sw_id, "Quellkunde")
        if target == source:
            raise ValueError("Quell- und Zielkunde müssen unterschiedlich sein.")
        payload = {"sourceId": source, "targetId": target}
        for key, value in (
            ("defaultBillingAddressId", default_billing_address_id),
            ("defaultShippingAddressId", default_shipping_address_id),
        ):
            if value:
                payload[key] = self._id(value, "Standardadresse")
        return payload

    @staticmethod
    def _upstream_error(data: Any, status: int, *, uncertain: bool) -> ShopwareMergeError:
        errors = data.get("errors") if isinstance(data, dict) else None
        if isinstance(errors, list):
            for error in errors:
                if not isinstance(error, dict):
                    continue
                code, detail = error.get("code"), error.get("detail")
                if (
                    isinstance(code, str) and re.fullmatch(r"GC_MERGE_[A-Z0-9_]+", code)
                    and isinstance(detail, str) and 0 < len(detail) <= 2000
                ):
                    return ShopwareMergeError(
                        detail, code=code, status=status,
                        uncertain=uncertain and (status >= 500 or code in (
                            "GC_MERGE_OPERATION_CONFLICT", "GC_MERGE_FAILED",
                        )),
                    )
        if status in (401, 403):
            return ShopwareMergeError(
                "Keine Berechtigung für das Shopware-Merge-Plugin. Bitte API-Anmeldung und Merge-ACL prüfen.",
                code="GC_MERGE_ACCESS_DENIED", status=403, uncertain=uncertain,
            )
        if status == 404:
            return ShopwareMergeError(
                "Das Shopware-Plugin GecoCustomerMerge ist nicht erreichbar. Installation und Aktivierung prüfen. "
                "Es wird kein ungesicherter Ersatz-Merge ausgeführt.",
                code="GC_MERGE_PLUGIN_UNAVAILABLE", status=503, uncertain=uncertain,
            )
        return ShopwareMergeError(
            "Shopware hat kein bestätigtes Merge-Ergebnis geliefert. "
            "Bitte den Vorgangsstatus prüfen; nicht mit einer neuen Vorgangs-ID erneut starten."
            if uncertain else "Die Shopware-Merge-Vorschau ist nicht verfügbar. Es wurde kein Merge gestartet.",
            code="GC_MERGE_STATUS_UNKNOWN" if uncertain else "GC_MERGE_PREVIEW_UNAVAILABLE",
            status=502, uncertain=uncertain,
        )

    def _request(self, action: str, *, payload: dict | None = None, operation_id: str = "") -> dict:
        from shopware.services import CustomerService

        service = CustomerService()
        path = f"{self.ENDPOINT}/{action}"
        uncertain = action != "preview"
        try:
            # Bypass the generic wrapper's response/payload debug logging.
            # The existing authenticated transport also retains HTTP error causes.
            if action == "status":
                data = service._request_with_retry("request_get", f"{path}/{operation_id}")
            else:
                data = service._request_with_retry("request_post", path, payload=payload)
        except Exception as exc:
            cause = exc
            for _ in range(6):
                response = getattr(cause, "response", None)
                if response is not None:
                    status = getattr(response, "status_code", 502)
                    try:
                        detail = response.json()
                    except Exception:
                        detail = None
                    raise self._upstream_error(
                        detail, status if isinstance(status, int) else 502, uncertain=uncertain
                    ) from None
                cause = getattr(cause, "__cause__", None)
                if cause is None:
                    break
            # Do not log/return str(exc): external errors may contain credentials.
            raise self._upstream_error(None, 502, uncertain=uncertain) from None
        if not isinstance(data, dict) or data.get("errors"):
            raise self._upstream_error(data, 502, uncertain=uncertain)
        return data

    def _validate_result(
        self, data: dict, *, payload: dict | None = None, operation_id: str = "", preview: bool = False,
    ) -> dict:
        try:
            source = self._id(data.get("sourceId"), "Plugin-Quellkunde")
            target = self._id(data.get("targetId"), "Plugin-Zielkunde")
            credential_source = self._id(data.get("credentialSourceId"), "Login-Quelle")
            if source == target or credential_source not in (source, target):
                raise ValueError("Ungültige Login-Quelle.")
            if payload and (source != payload["sourceId"] or target != payload["targetId"]):
                raise ValueError("Plugin hat Quell- oder Zielkunde vertauscht.")
            copied = data.get("credentialsCopied")
            if not isinstance(copied, bool) or copied != (credential_source == source):
                raise ValueError("Unbestätigte Credential-Übertragung.")
            clean = {
                "sourceId": source, "targetId": target,
                "credentialSourceId": credential_source, "credentialsCopied": copied,
            }
            for field in ("addressesMoved", "ordersMoved"):
                count = data.get(field)
                if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                    raise ValueError("Ungültige Anzahl.")
                clean[field] = count
            for field in ("defaultBillingAddressId", "defaultShippingAddressId"):
                clean[field] = self._id(data.get(field), "Standardadresse")
                if payload and payload.get(field) and clean[field] != payload[field]:
                    raise ValueError("Abweichende Standardadresse.")
            if preview:
                token = data.get("previewToken")
                if not isinstance(token, str) or not token or len(token) > 4096:
                    raise ValueError("Vorschau-Bestätigung fehlt.")
                clean["previewToken"] = token
            else:
                if data.get("status") != "merged" or data.get("sourceDeleted") is not True:
                    raise ValueError("Merge nicht bestätigt.")
                if data.get("operationId") != operation_id:
                    raise ValueError("Abweichende Vorgangs-ID.")
                verified = data.get("verified")
                if not isinstance(verified, dict) or any(verified.get(f) is not True for f in self.VERIFIED_FIELDS):
                    raise ValueError("Merge-Prüfung unvollständig.")
                last_login = data.get("lastLogin")
                if last_login is not None and (not isinstance(last_login, str) or len(last_login) > 80):
                    raise ValueError("Ungültiger Login-Zeitpunkt.")
                clean.update({
                    "status": "merged", "sourceDeleted": True, "operationId": operation_id,
                    "lastLogin": last_login,
                    "verified": {field: True for field in self.VERIFIED_FIELDS},
                })
            # Explicit allowlist: unexpected password/hash fields are never forwarded.
            return clean
        except ValueError:
            raise self._upstream_error(None, 502, uncertain=not preview) from None

    def preview(self, *, include_comparison: bool = False, **selection) -> dict[str, Any]:
        payload = self._payload(**selection)
        before = self._comparison_snapshot(payload) if include_comparison else None
        data = self._request("preview", payload=payload)
        result = self._validate_result(data, payload=payload, preview=True)
        if include_comparison:
            # Bracket the signed plugin preview with fresh reads. Never show stale
            # search-cache fields alongside a newer, authoritative merge plan.
            after = self._comparison_snapshot(payload)
            if before != after or len(after["source"]["addresses"]) != result["addressesMoved"]:
                raise ShopwareMergeError(
                    "Die Kundendaten haben sich während der Vorschau geändert. Bitte die Vorschau erneut laden.",
                    code="GC_MERGE_PREVIEW_STALE", status=409,
                )
            result["comparison"] = after
        return result

    def merge(self, *, operation_id: str, preview_token: str, **selection) -> dict[str, Any]:
        payload = self._payload(**selection)
        operation_id = self._id(operation_id, "Vorgangs-ID")
        if not isinstance(preview_token, str) or not preview_token or len(preview_token) > 4096:
            raise ValueError("Eine aktuelle, bestätigte Shopware-Vorschau ist erforderlich.")
        payload.update({"operationId": operation_id, "previewToken": preview_token})
        # Read both ERP customer numbers while the accounts still exist. The
        # merge deletes the source account, so the local cleanup can only fall
        # back to the ERP number when it was captured beforehand.
        customer_numbers = self._customer_numbers(payload["sourceId"], payload["targetId"])
        data = self._request("execute", payload=payload)
        result = self._validate_result(data, payload=payload, operation_id=operation_id)
        return {**result, **customer_numbers}

    def _customer_numbers(self, source_id: str, target_id: str) -> dict[str, str]:
        """Return ``{sourceCustomerNumber, targetCustomerNumber}`` best effort.

        Only used to help the local cleanup re-find Django customers whose
        stored Shopware id drifted. A failure here must never abort the merge,
        so any problem yields an empty mapping and the cleanup keeps relying on
        ``api_id`` alone.
        """
        from shopware.services import CustomerService

        try:
            response = CustomerService()._request_with_retry(
                "request_post", "/search/customer", payload={
                    "ids": [source_id, target_id], "limit": 2,
                    "includes": {"customer": ["id", "customerNumber"]},
                },
            )
            by_id: dict[str, str] = {}
            for item in (response or {}).get("data", []) or []:
                attrs = _safe_attrs(item)
                cid = _to_str(item.get("id") or attrs.get("id")).lower()
                number = _to_str(attrs.get("customerNumber")).strip()[:64]
                if cid and number:
                    by_id[cid] = number
            numbers: dict[str, str] = {}
            if by_id.get(source_id):
                numbers["sourceCustomerNumber"] = by_id[source_id]
            if by_id.get(target_id):
                numbers["targetCustomerNumber"] = by_id[target_id]
            return numbers
        except Exception:
            return {}

    def status(self, *, operation_id: str) -> dict[str, Any]:
        operation_id = self._id(operation_id, "Vorgangs-ID")
        data = self._request("status", operation_id=operation_id)
        if data.get("status") == "not_found" and data.get("operationId") == operation_id:
            return {"status": "not_found", "operationId": operation_id}
        return self._validate_result(data, operation_id=operation_id)

    def cleanup_django_source_after_merge(
        self, *, source_sw_id: str, target_sw_id: str,
        source_erp_nr: str = "", target_erp_nr: str = "",
    ) -> dict[str, Any]:
        """Remove the local source account after the plugin confirmed its deletion.

        Local orders and addresses are assigned to the surviving local target
        first. The source customer is only deleted once it has neither, mirroring
        the confirmed Shopware merge without losing local address references.

        Customers are matched primarily by their stored Shopware id (``api_id``).
        When that drifted or was never synced, the ERP numbers captured before
        the merge act as a fallback so the source is not silently left behind.
        """
        source_sw_id = self._id(source_sw_id, "Shopware-Quellkunde")
        target_sw_id = self._id(target_sw_id, "Shopware-Zielkunde")
        source_erp_nr = _to_str(source_erp_nr).strip()
        target_erp_nr = _to_str(target_erp_nr).strip()
        if source_sw_id == target_sw_id:
            raise ShopwareMergeError(
                "Die lokale Bereinigung konnte nicht zugeordnet werden: Quelle und Ziel sind identisch.",
                code="GC_MERGE_DJANGO_CLEANUP_INVALID", status=409,
            )

        with transaction.atomic():
            source_customers = list(
                Customer.objects.select_for_update().filter(api_id__iexact=source_sw_id)
            )
            if len(source_customers) > 1:
                raise ShopwareMergeError(
                    "Die lokale Bereinigung wurde nicht ausgeführt: Die Shopware-Quell-ID ist mehrfach in Django hinterlegt.",
                    code="GC_MERGE_DJANGO_CLEANUP_AMBIGUOUS", status=409,
                )
            if not source_customers and source_erp_nr:
                # Stored Shopware id drifted: fall back to the ERP number that
                # was captured before the merge deleted the source account.
                source_customers = list(
                    Customer.objects.select_for_update().filter(erp_nr=source_erp_nr)
                )
            if not source_customers:
                return {"status": "already_removed", "orders_moved": 0, "addresses_moved": 0}

            target_customers = list(
                Customer.objects.select_for_update().filter(api_id__iexact=target_sw_id)
            )
            if len(target_customers) != 1 and target_erp_nr:
                target_customers = list(
                    Customer.objects.select_for_update().filter(erp_nr=target_erp_nr)
                )
            if len(target_customers) != 1:
                raise ShopwareMergeError(
                    "Der Shopware-Merge ist abgeschlossen, aber der lokale Zielkunde ist nicht eindeutig. "
                    "Der Django-Quellkunde wurde deshalb nicht gelöscht.",
                    code="GC_MERGE_DJANGO_CLEANUP_TARGET_MISSING", status=409,
                )

            source = source_customers[0]
            target = target_customers[0]
            if source.pk == target.pk:
                raise ShopwareMergeError(
                    "Die lokale Bereinigung konnte nicht zugeordnet werden: Quelle und Ziel zeigen auf denselben Django-Kunden.",
                    code="GC_MERGE_DJANGO_CLEANUP_INVALID", status=409,
                )

            source_addresses = list(source.addresses.select_for_update())
            target_addresses = list(target.addresses.select_for_update())
            target_shopware_address_ids = {
                address.api_id.lower() for address in target_addresses if address.api_id
            }
            target_microtech_keys = {
                (address.erp_ans_nr, address.erp_asp_nr)
                for address in target_addresses
                if address.erp_ans_nr is not None
            }
            for address in source_addresses:
                if address.api_id and address.api_id.lower() in target_shopware_address_ids:
                    raise ShopwareMergeError(
                        "Die lokale Bereinigung wurde nicht ausgeführt: Eine SW6-Adresse ist bereits beim Django-Zielkunden vorhanden.",
                        code="GC_MERGE_DJANGO_CLEANUP_ADDRESS_CONFLICT", status=409,
                    )
                microtech_key = (address.erp_ans_nr, address.erp_asp_nr)
                if _to_str(address.erp_nr) == target.erp_nr and microtech_key in target_microtech_keys:
                    raise ShopwareMergeError(
                        "Die lokale Bereinigung wurde nicht ausgeführt: Eine Microtech-Adresszuordnung würde beim Zielkunden doppelt sein.",
                        code="GC_MERGE_DJANGO_CLEANUP_ADDRESS_CONFLICT", status=409,
                    )

            source_addresses_query = Address.objects.filter(customer=source)
            _detach_previous_customer_keys(source_addresses_query, target.erp_nr)
            # The Shopware target keeps its own defaults. Do not turn a source
            # default into a second local standard address while moving it.
            if any(address.is_invoice for address in target_addresses) or sum(a.is_invoice for a in source_addresses) > 1:
                source_addresses_query.update(is_invoice=False)
            if any(address.is_shipping for address in target_addresses) or sum(a.is_shipping for a in source_addresses) > 1:
                source_addresses_query.update(is_shipping=False)
            addresses_moved = source_addresses_query.update(customer=target)
            orders_moved = Order.objects.filter(customer=source).update(customer=target)
            source_label = f"{source.erp_nr} ({source.name})"
            source.delete()

        logger.info(
            "SW-MERGE-DJANGO-CLEANUP| moved {} addresses and {} orders from source {} to {}; source removed",
            addresses_moved,
            orders_moved,
            source_label,
            target.erp_nr,
        )
        return {
            "status": "deleted",
            "source": source_label,
            "target_erp_nr": target.erp_nr,
            "orders_moved": orders_moved,
            "addresses_moved": addresses_moved,
        }


class ShopwareCustomerAddressService(BaseService):
    """Deletes explicitly selected non-default Shopware customer addresses."""

    def delete_addresses(self, *, customer_id: str, address_ids: list[str]) -> dict[str, int]:
        customer_id = _to_str(customer_id)
        selected_ids = {_to_str(address_id) for address_id in address_ids if _to_str(address_id)}
        if not customer_id:
            raise ValueError("Shopware-Kunden-ID erforderlich.")
        if not selected_ids:
            raise ValueError("Keine Shopware-Adressen ausgewaehlt.")

        from shopware.services import CustomerService

        service = CustomerService()
        response = service.get_by_id(customer_id)
        data = (response or {}).get("data", []) or []
        if not data:
            raise ValueError(f"Shopware-Kunde {customer_id} nicht gefunden.")

        attrs = _safe_attrs(data[0])
        available_ids = {
            _to_str(address.get("id") or _safe_attrs(address).get("id"))
            for address in _safe_list(attrs.get("addresses"))
        }
        unknown_ids = sorted(selected_ids - available_ids)
        if unknown_ids:
            raise ValueError(
                "Die gewaehlten Adressen gehoeren nicht zum Shopware-Kunden: "
                + ", ".join(unknown_ids)
            )

        default_ids = {
            _to_str(attrs.get("defaultBillingAddressId")),
            _to_str(attrs.get("defaultShippingAddressId")),
        }
        default_ids.discard("")
        protected_ids = sorted(selected_ids & default_ids)
        if protected_ids:
            raise ValueError(
                "Standard-Liefer- oder Rechnungsadressen koennen erst geloescht werden, "
                "wenn vorher eine andere Adresse als Standard gesetzt wurde: "
                + ", ".join(protected_ids)
            )

        for address_id in sorted(selected_ids):
            service.request_delete(f"/customer-address/{address_id}")
        logger.info(
            "SW-ADDRESS-DELETE| {} address(es) deleted for customer {}",
            len(selected_ids),
            customer_id,
        )
        return {"deleted": len(selected_ids)}
