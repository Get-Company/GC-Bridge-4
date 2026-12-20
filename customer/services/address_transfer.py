"""Transfer one postal address and its selected contact between Bridge and microtech."""
import json
from contextlib import contextmanager
from uuid import NAMESPACE_URL, uuid5

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q

from core.services import BaseService
from customer.models import Address, Customer
from customer.services.customer_sync import CustomerSyncService
from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService, _inventory_number
from customer.services.webshop_mapping import CustomerWebshopMappingService
from microtech.services import microtech_connection


def clean(value):
    return " ".join(str(value or "").split()).casefold()


def existing_person_address(candidates, address):
    """Reuse an unlinked address only for the same person, company and location."""
    fields = ("street", "postal_code", "city", "first_name", "last_name")
    if not all(clean(getattr(address, field)) for field in fields):
        return None
    company = clean(CustomerWebshopMappingService.company_name(address=address))
    query = {field + "__iexact": getattr(address, field).strip() for field in fields}
    matches = [
        row for row in candidates.filter(**query)
        if clean(CustomerWebshopMappingService.company_name(address=row)) == company
        and (not row.country_code or not address.country_code or clean(row.country_code) == clean(address.country_code))
    ]
    if len(matches) > 1:
        raise ValueError("Mehrere passende Bridge-Adressen. Bitte zuerst die Zuordnung wählen.")
    return matches[0] if matches else None


class CustomerAddressTransferService(BaseService):
    model = Address

    @staticmethod
    @contextmanager
    def _create_request(client, identity, data):
        # A timed-out job may still be running when the operator repeats the arrow.
        previous = client.idempotency_key
        client.idempotency_key = uuid5(NAMESPACE_URL, json.dumps([identity, data], sort_keys=True)).hex
        try:
            yield
        finally:
            client.idempotency_key = previous

    @staticmethod
    def _inventory(client, erp_nr):
        remote = CustomerUpsertMicrotechService._customer_from_result(client.request_customer(erp_nr))
        CustomerUpsertMicrotechService._validate_customer_inventory(remote, int(erp_nr))
        return remote

    @transaction.atomic
    def import_address(self, erp_nr, ans_nr, asp_nr, *, can_add_customer, can_add_address):
        with microtech_connection() as client:
            remote = self._inventory(client, erp_nr)
        sync = CustomerSyncService()
        people = sync._load_contacts_by_address(customer=remote)
        if ans_nr not in people:
            raise ValueError("Diese microtech-Anschrift existiert nicht mehr.")
        contact = next((p for p in people[ans_nr] if p["asp_nr"] == asp_nr), None)
        if not contact and (people[ans_nr] or asp_nr is not None):
            raise ValueError("Bitte einen vorhandenen Ansprechpartner dieser Anschrift wählen.")
        postal = next(p for p in remote["addresses"] if int(p["addressSubNumber"]) == ans_nr)
        customers = Customer.objects.select_for_update()
        if can_add_customer:
            company = remote.get("name2") if clean(remote.get("name1")) == "firma" else ""
            customer, _ = customers.get_or_create(erp_nr=erp_nr, defaults={
                "name": company or remote.get("name1") or "", "company": company or "",
                "email": remote.get("email") or "",
            })
        else:
            customer = customers.filter(erp_nr=erp_nr).first()
            if customer is None:
                raise PermissionDenied
        values = sync.address_values(customer, erp_nr, postal, contact or sync._empty_contact())
        target = Address(customer=customer, **values)
        company = CustomerWebshopMappingService.company_name(address=target)
        if company:
            values["company"] = target.company = company
        rows = customer.addresses.select_for_update()
        linked = list(rows.filter(erp_ans_nr=ans_nr, erp_asp_nr=asp_nr)[:2])
        if len(linked) > 1:
            raise ValueError("Mehrere Bridge-Adressen besitzen diese Zuordnung. Bitte die Zuordnung prüfen.")
        address = linked[0] if linked else existing_person_address(
            rows.filter(Q(erp_ans_nr=None) | Q(erp_ans_nr=ans_nr), erp_asp_nr=None), target,
        )
        if address is None and not can_add_address:
            raise PermissionDenied
        if address is not None:
            if address.erp_nr not in (None, int(erp_nr)):
                raise ValueError("Die Bridge-Adresse besitzt eine andere microtech-Kundennummer.")
            for field, value in values.items():
                if field != "email" or value or not address.email:
                    setattr(address, field, value)
        else:
            address = target
        address.save()
        return {"address_id": address.pk}

    @staticmethod
    def _find_postal(address, postals, payload):
        if address.erp_ans_nr is not None:
            if address.erp_ans_nr not in postals:
                raise ValueError("Die zugeordnete microtech-Anschrift fehlt. Bitte die AnsNr prüfen.")
            return postals[address.erp_ans_nr]
        if address.erp_asp_nr is not None:
            raise ValueError("Zur AnspNr fehlt die AnsNr.")
        location = ("street", "zipCode", "city")
        matches = [p for p in postals.values() if all(clean(p.get(k)) == clean(payload.get(k)) for k in location)
                   and (not p.get("country") or clean(p["country"]) == clean(payload.get("country")))]
        named = [p for p in matches if all(clean(p.get(k)) == clean(payload.get(k)) for k in ("name1", "name2"))]
        if len(named) == 1:
            return named[0]
        if named or any(not p.get("name1") and not p.get("name2") for p in matches):
            raise ValueError("Keine eindeutige microtech-Anschrift. Bitte zuerst die AnsNr zuordnen.")
        return None

    @staticmethod
    def _find_contact(address, contacts, payload):
        by_number = {int(p["contactNumber"]): p for p in contacts}
        if address.erp_asp_nr is not None:
            contact = by_number.get(address.erp_asp_nr)
            if contact is None or not payload:
                raise ValueError("Der zugeordnete Ansprechpartner fehlt. Bitte die AnspNr prüfen.")
            if any(clean(contact.get(k)) != clean(payload.get(k)) for k in ("firstName", "lastName")):
                raise ValueError("Bridge und microtech nennen unterschiedliche Personen. Bitte zuerst die AnspNr prüfen.")
            return address.erp_asp_nr
        if not payload:
            return None
        matches = [n for n, p in by_number.items() if all(clean(p.get(k)) == clean(payload.get(k))
                                                         for k in ("firstName", "lastName"))]
        if len(matches) > 1:
            raise ValueError("Mehrere gleichnamige Ansprechpartner. Bitte zuerst die AnspNr zuordnen.")
        return matches[0] if matches else None

    @transaction.atomic
    def export_address(self, erp_nr, address_id):
        # Serialize arrows for one customer, including a retry after a remote create.
        customer = Customer.objects.select_for_update().filter(erp_nr=erp_nr).first()
        address = Address.objects.select_for_update().filter(customer=customer, pk=address_id).first()
        if not address or address.erp_nr not in (None, int(erp_nr)):
            raise ValueError("Die Adresse gehört nicht zu diesem Kunden.")
        if not all(clean(getattr(address, k)) for k in ("street", "postal_code", "city", "country_code")):
            raise ValueError("Für microtech fehlen Straße, PLZ, Ort oder Land.")
        helper = CustomerUpsertMicrotechService()
        helper._validate_company_name(address)
        person = helper._build_contact_person_input(address=address)
        postal_data = helper._build_postal_address_input(
            address=address, is_shipping=False, is_invoice=False, na1_mode="auto", na1_static_value="",
            include_email=not person,
        )
        for field in ("isDefaultBilling", "isDefaultShipping"):
            postal_data.pop(field, None)
        if person:
            # These belong to the selected person. The postal record is shared with their colleagues.
            for field in ("phone", "department", "email"):
                postal_data.pop(field, None)
            person.pop("isDefault", None)
        with microtech_connection() as client:
            remote = self._inventory(client, erp_nr)
            postals = {int(p["addressSubNumber"]): p for p in remote["addresses"]}
            postal = self._find_postal(address, postals, postal_data)
            number = int(erp_nr)
            if postal is None:
                with self._create_request(client, ["customer-merge-postal", number], postal_data):
                    result = client.create_postal_address(number, postal_data)
                created = result.get("postalAddress") or {}
                ans = _inventory_number(created.get("addressSubNumber"))
                if ans is None or ans in postals or _inventory_number(created.get("addressNumber")) not in (None, number):
                    raise ValueError("microtech hat die neue Anschrift nicht bestätigt.")
                fresh = self._inventory(client, erp_nr)
                postal = next((p for p in fresh["addresses"] if int(p["addressSubNumber"]) == ans), None)
                if postal is None:
                    raise ValueError("Die neue microtech-Anschrift ist noch nicht lesbar.")
            else:
                ans = int(postal["addressSubNumber"])
            helper._contact_flags(postal.get("contacts"), number, ans)
            asp = self._find_contact(address, postal["contacts"], person)
            if customer.addresses.filter(erp_ans_nr=ans, erp_asp_nr=asp).exclude(pk=address_id).exists() and (asp is not None or not person):
                raise ValueError("Diese microtech-Zuordnung gehört bereits zu einer anderen Bridge-Adresse.")
            remote_identity = Address(
                customer=customer, name1=postal.get("name1") or "", name2=postal.get("name2") or "",
                first_name=address.first_name, last_name=address.last_name,
            )
            if (CustomerWebshopMappingService.company_name(address=remote_identity)
                    and not CustomerWebshopMappingService.company_name(address=address)):
                raise ValueError("Die microtech-Anschrift gehört einer Firma. Bitte den Firmennamen in der Bridge prüfen.")
            changes = {k:v for k,v in postal_data.items() if clean(postal.get(k)) != clean(v)}
            if changes:
                result = client.update_postal_address(number, ans, changes)
                confirmed = result.get("postalAddress") or {}
                if _inventory_number(confirmed.get("addressSubNumber")) != ans or _inventory_number(confirmed.get("addressNumber")) not in (None, number):
                    raise ValueError("microtech hat die gewählte Anschrift nicht bestätigt.")
            if person:
                if asp is None:
                    with self._create_request(client, ["customer-merge-contact", number, ans, address_id], person):
                        result = client.create_contact_person(number, ans, {**person, "isDefault": False})
                else:
                    result = client.update_contact_person(number, ans, asp, person)
                confirmed = result.get("contactPerson") or {}
                actual = _inventory_number(confirmed.get("contactNumber"))
                if (actual is None or (asp is not None and actual != asp)
                        or _inventory_number(confirmed.get("addressSubNumber")) != ans
                        or _inventory_number(confirmed.get("addressNumber")) != number
                        or (asp is None and any(int(p["contactNumber"]) == actual for p in postal["contacts"]))):
                    raise ValueError("microtech hat den gewählten Ansprechpartner nicht bestätigt.")
                asp = actual
            verified = self._inventory(client, erp_nr)
            updated = next((p for p in verified["addresses"] if int(p["addressSubNumber"]) == ans), None)
            if updated is None or any(clean(updated.get(k)) != clean(v) for k,v in postal_data.items()):
                raise ValueError("Die Anschriftdaten wurden von microtech nicht bestätigt. Bitte neu laden.")
            helper._contact_flags(updated.get("contacts"), number, ans)
            if person:
                saved = next((p for p in updated["contacts"] if int(p["contactNumber"]) == asp), {})
                if any(clean(saved.get(k)) != clean(v) for k,v in person.items()):
                    raise ValueError("Die Kontaktdaten wurden von microtech nicht bestätigt. Bitte neu laden.")
        address.erp_nr, address.erp_ans_nr, address.erp_asp_nr = number, ans, asp
        address.save(update_fields=["erp_nr", "erp_ans_nr", "erp_asp_nr", "updated_at"])
        return {"address_id": address.pk, "ans_nr": ans, "asp_nr": asp}
