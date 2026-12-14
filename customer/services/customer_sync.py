from __future__ import annotations

from typing import Any

from loguru import logger

from core.services import BaseService
from customer.models import Address, Customer
from microtech.services import MicrotechAdresseService, microtech_connection
from microtech.services.anschrift import MicrotechAnschriftService


def _to_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


class CustomerSyncService(BaseService):
    model = Customer

    def sync_from_microtech(self, erp_nr: str, *, erp: Any | None = None) -> Customer:
        erp_nr = _to_str(erp_nr)
        if not erp_nr:
            raise ValueError("erp_nr is required.")

        if erp is None:
            with microtech_connection() as erp_connection:
                return self.sync_from_microtech(erp_nr, erp=erp_connection)

        address_service = MicrotechAdresseService(erp=erp)
        if not address_service.find(erp_nr):
            raise ValueError(f"Kunde mit AdrNr {erp_nr} nicht in Microtech gefunden.")

        customer_erp_nr = _to_str(address_service.get_field("AdrNr")) or erp_nr
        remote_customer = (erp.request_customer(customer_erp_nr) or {}).get("customer") or {}
        if _to_str(remote_customer.get("customerNumber")) != customer_erp_nr:
            raise ValueError(f"Microtech lieferte keinen eindeutigen Kunden für AdrNr {customer_erp_nr}.")
        contacts_by_address = self._load_contacts_by_address(customer=remote_customer)

        customer, _ = Customer.objects.get_or_create(erp_nr=customer_erp_nr)
        customer.name = _to_str(address_service.get_field("Na1"))
        if not customer.company and customer.name.casefold() == "firma":
            customer.company = _to_str(address_service.get_field("Na2"))
        customer.email = _to_str(address_service.get_field("EMail1"))
        customer.erp_id = _to_int(address_service.get_field("AdrId"))
        customer.save()

        standard_invoice_nr = _to_int(address_service.get_field("ReAnsNr"))
        standard_shipping_nr = _to_int(address_service.get_field("LiAnsNr"))

        anschrift_service = MicrotechAnschriftService(erp=erp)

        seen_local_address_ids: list[int] = []
        selected_role_ids: dict[str, int | None] = {"is_shipping": None, "is_invoice": None}
        has_range = anschrift_service.set_range(
            from_range=[customer_erp_nr, 0],
            to_range=[customer_erp_nr, 999],
        )
        if has_range:
            while not anschrift_service.range_eof():
                ans_id = _to_int(anschrift_service.get_field("ID"))
                ans_nr = _to_int(anschrift_service.get_field("AnsNr"))
                if ans_nr is None:
                    anschrift_service.range_next()
                    continue

                contact_rows = contacts_by_address.get(ans_nr, [])
                if not contact_rows:
                    contact_rows = [self._empty_contact()]
                default_contacts = [contact for contact in contact_rows if contact["is_default"]]
                if len(default_contacts) == 1:
                    selected_asp_nr = default_contacts[0]["asp_nr"]
                elif len(contact_rows) == 1:
                    selected_asp_nr = contact_rows[0]["asp_nr"]
                else:
                    selected_asp_nr = None
                    if ans_nr in (standard_shipping_nr, standard_invoice_nr):
                        logger.warning(
                            "Microtech AdrNr {} AnsNr {} hat keinen eindeutigen Standard-Ansprechpartner; "
                            "Bridge-Standardrollen bleiben ungesetzt.",
                            customer_erp_nr, ans_nr,
                        )

                for contact_data in contact_rows:
                    address_email = _to_str(anschrift_service.get_field("EMail1")) or contact_data["email"]
                    address_defaults = {
                        "erp_nr": _to_int(customer_erp_nr),
                        "erp_ans_id": ans_id,
                        "erp_ans_nr": ans_nr,
                        "erp_asp_id": contact_data["asp_id"],
                        "erp_asp_nr": contact_data["asp_nr"],
                        "name1": _to_str(anschrift_service.get_field("Na1")),
                        "name2": _to_str(anschrift_service.get_field("Na2")),
                        "name3": _to_str(anschrift_service.get_field("Na3")),
                        "department": contact_data["department"],
                        "street": _to_str(anschrift_service.get_field("Str")),
                        "postal_code": _to_str(anschrift_service.get_field("PLZ")),
                        "city": _to_str(anschrift_service.get_field("Ort")),
                        "country_code": _to_str(anschrift_service.get_field("Land")),
                        "email": address_email,
                        "title": contact_data["title"],
                        "first_name": contact_data["first_name"],
                        "last_name": contact_data["last_name"],
                        "phone": contact_data["phone"],
                        "is_shipping": ans_nr == standard_shipping_nr and contact_data["asp_nr"] == selected_asp_nr,
                        "is_invoice": ans_nr == standard_invoice_nr and contact_data["asp_nr"] == selected_asp_nr,
                    }
                    address = self._upsert_local_address(
                        customer=customer,
                        ans_id=ans_id,
                        ans_nr=ans_nr,
                        asp_id=contact_data["asp_id"],
                        asp_nr=contact_data["asp_nr"],
                        defaults=address_defaults,
                    )
                    shared_ids = address.__dict__.get("_shared_mapping_ids", [address.pk])
                    seen_local_address_ids.extend(shared_ids)
                    for role in selected_role_ids:
                        if address_defaults[role]:
                            if len(shared_ids) == 1:
                                selected_role_ids[role] = address.pk
                            else:
                                # One Microtech contact may back two distinct
                                # Shopware address IDs. Preserve the existing
                                # Bridge role owner instead of choosing the
                                # first row returned by the database.
                                prior = list(customer.addresses.filter(
                                    pk__in=shared_ids, **{role: True},
                                ).values_list("pk", flat=True))
                                selected_role_ids[role] = prior[0] if len(prior) == 1 else None
                                if len(prior) != 1:
                                    logger.warning(
                                        "Microtech AdrNr {} AnsNr {} hat mehrere Shopware-Zeilen ohne "
                                        "eindeutige {}-Zuordnung; Bridge-Standardrolle bleibt ungesetzt.",
                                        customer_erp_nr, ans_nr, role,
                                    )
                anschrift_service.range_next()

        if seen_local_address_ids:
            customer.addresses.update(is_shipping=False, is_invoice=False)
            for role, address_id in selected_role_ids.items():
                if address_id is not None:
                    customer.addresses.filter(pk=address_id).update(**{role: True})
            self._delete_stale_addresses(customer, seen_local_address_ids)
        else:
            logger.warning("Kunde {} hat keine Anschriften in Microtech.", customer_erp_nr)

        return customer

    @staticmethod
    def _delete_stale_addresses(customer: Customer, seen_local_address_ids: list[int]) -> int:
        # Deleting an address used by an order silently SET_NULLs its
        # billing/shipping foreign key and blocks a later export.
        from orders.models import Order

        referenced_ids = set(
            Order.objects.filter(billing_address__customer=customer)
            .values_list("billing_address_id", flat=True)
        ) | set(
            Order.objects.filter(shipping_address__customer=customer)
            .values_list("shipping_address_id", flat=True)
        )
        stale = customer.addresses.exclude(
            pk__in=set(seen_local_address_ids) | referenced_ids
        )
        deleted = stale.count()
        if deleted:
            stale.delete()
        return deleted

    def _upsert_local_address(
        self,
        *,
        customer: Customer,
        ans_id: int | None,
        ans_nr: int,
        asp_id: int | None,
        asp_nr: int | None,
        defaults: dict[str, Any],
    ) -> Address:
        qs = Address.objects.filter(customer=customer)
        address = None
        if ans_id is not None and asp_id is not None:
            address = qs.filter(erp_ans_id=ans_id, erp_asp_id=asp_id).first()
        if not address and ans_id is not None and asp_id is None and asp_nr is None:
            address = qs.filter(erp_ans_id=ans_id, erp_asp_id__isnull=True).first()
        if not address and ans_nr is not None and asp_nr is not None:
            address = qs.filter(erp_ans_nr=ans_nr, erp_asp_nr=asp_nr).first()
        if not address and ans_id is not None and asp_id is None and asp_nr is not None:
            address = qs.filter(
                erp_ans_id=ans_id, erp_asp_id__isnull=True, erp_asp_nr__isnull=True,
            ).first()
        if not address:
            address = qs.filter(erp_ans_nr=ans_nr, erp_asp_nr__isnull=True).first()
        if not address:
            address = Address(customer=customer)

        # Separate Shopware billing/shipping IDs can represent one exact
        # postal address and share its ERP key. Keep every Shopware row and
        # its chosen roles; an ERP refresh must not prune the second copy.
        if address.pk and address.api_id:
            shared = list(qs.filter(erp_ans_nr=ans_nr, erp_asp_nr=asp_nr)
                          .exclude(api_id__isnull=True).exclude(api_id=""))
            if len(shared) > 1:
                address._shared_mapping_ids = [row.pk for row in shared]
                defaults = {key: value for key, value in defaults.items() if key.startswith("erp_")}

        if asp_id is None and asp_nr is not None:
            if address.pk and address.erp_asp_id is not None:
                defaults.pop("erp_asp_id", None)
            else:
                defaults["erp_ans_id"] = None
                defaults["erp_combined_id"] = None

        for field_name, field_value in defaults.items():
            setattr(address, field_name, field_value)
        address.save()
        return address

    def _load_contacts_by_address(self, *, customer: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
        """Group the customer's GraphQL contacts, including their default flags."""
        if not isinstance(customer.get("addresses"), list):
            raise ValueError("Microtech lieferte keine vollständige Anschriftenliste.")
        contacts_by_address: dict[int, list[dict[str, Any]]] = {}
        for address in customer["addresses"]:
            if not isinstance(address, dict):
                continue
            ans_nr = _to_int(address.get("addressSubNumber"))
            if ans_nr is None:
                continue
            contacts = address.get("contacts") or []
            if not isinstance(contacts, list):
                raise ValueError(f"Microtech lieferte keine vollständigen Kontakte für AnsNr {ans_nr}.")
            for contact in contacts:
                if not isinstance(contact, dict):
                    continue
                asp_nr = _to_int(contact.get("contactNumber"))
                if asp_nr is None:
                    continue
                contacts_by_address.setdefault(ans_nr, []).append({
                    "asp_id": None,
                    "asp_nr": asp_nr,
                    "is_default": bool(contact.get("isDefault")),
                    "title": _to_str(contact.get("salutation")),
                    "first_name": _to_str(contact.get("firstName")),
                    "last_name": _to_str(contact.get("lastName")),
                    "email": _to_str(contact.get("email")),
                    "phone": _to_str(contact.get("phone")),
                    "department": _to_str(contact.get("department")),
                })
        return contacts_by_address

    @staticmethod
    def _empty_contact() -> dict[str, Any]:
        return {
            "asp_id": None,
            "asp_nr": None,
            "is_default": True,
            "title": "",
            "first_name": "",
            "last_name": "",
            "email": "",
            "phone": "",
            "department": "",
        }
