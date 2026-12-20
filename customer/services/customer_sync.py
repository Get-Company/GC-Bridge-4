from __future__ import annotations

from typing import Any

from django.db import transaction
from loguru import logger

from core.services import BaseService
from customer.models import Address, Customer
from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService, _inventory_number
from customer.services.webshop_mapping import CustomerWebshopMappingService
from microtech.services import microtech_connection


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

        # RequestCustomer returns one coherent snapshot. Dataset lookups for
        # Anschriften/Ansprechpartner are not available on the live wrapper.
        result = erp.request_customer(erp_nr)
        remote = result.get("customer") if isinstance(result, dict) else None
        if not isinstance(remote, dict) or _to_str(remote.get("customerNumber")) != erp_nr:
            raise ValueError(f"Microtech lieferte keinen eindeutigen Kunden für AdrNr {erp_nr}.")
        contacts = self._load_contacts_by_address(customer=remote)
        return self._store_customer(erp_nr=erp_nr, remote=remote, contacts=contacts)

    @staticmethod
    def _default_number(remote: dict[str, Any], number_field: str, flag: str) -> int | None:
        number = _inventory_number(remote.get(number_field))
        if number is not None:
            return number
        numbers = [
            _inventory_number(row["addressSubNumber"]) for row in remote["addresses"] if row.get(flag) is True
        ]
        return numbers[0] if len(numbers) == 1 else None

    @transaction.atomic
    def _store_customer(
        self, *, erp_nr: str, remote: dict[str, Any], contacts: dict[int, list[dict[str, Any]]],
    ) -> Customer:
        customer, _ = Customer.objects.select_for_update().get_or_create(erp_nr=erp_nr)
        name1 = _to_str(remote.get("name1"))
        name2 = _to_str(remote.get("name2"))
        if name1.casefold() == "firma":
            if not customer.company or customer.company.casefold() == "firma":
                customer.company = name2
            customer.name = name2 or customer.company or customer.name
        else:
            customer.name = name1 or name2 or customer.name
        customer.email = _to_str(remote.get("email")) or customer.email
        # GraphQL's erpAddressNumber is AdrNr, not the opaque AdrId.
        customer.save()
        if not remote["addresses"]:
            logger.warning("Kunde {} hat keine Anschriften in Microtech.", erp_nr)
            return customer

        standards = {
            "is_invoice": self._default_number(remote, "defaultBillingAddressNumber", "isDefaultBilling"),
            "is_shipping": self._default_number(remote, "defaultShippingAddressNumber", "isDefaultShipping"),
        }
        if any(number is not None and number not in contacts for number in standards.values()):
            raise ValueError("Microtech lieferte eine Standardanschrift ohne zugehörige Adressdaten.")

        # Only ERP-only rows belonging to this customer are eligible for cleanup.
        seen = set(customer.addresses.exclude(
            erp_nr=int(erp_nr), erp_ans_nr__isnull=False,
        ).values_list("pk", flat=True))
        seen.update(customer.addresses.exclude(api_id__isnull=True).exclude(api_id="").values_list("pk", flat=True))
        selected_role_ids = {}
        for postal in remote["addresses"]:
            ans_nr = int(postal["addressSubNumber"])
            rows = contacts[ans_nr] or [self._empty_contact()]
            defaults = [contact for contact in rows if contact["is_default"]]
            selected = defaults[0] if len(defaults) == 1 else rows[0] if len(rows) == 1 else None
            if selected is None and ans_nr in standards.values():
                logger.warning(
                    "Microtech AdrNr {} AnsNr {} hat keinen eindeutigen Standard-Ansprechpartner. "
                    "Bridge-Standardrollen bleiben ungesetzt.", erp_nr, ans_nr,
                )
            for contact in rows:
                values = self.address_values(customer, erp_nr, postal, contact)
                address = self._upsert_local_address(
                    customer=customer, ans_id=None, ans_nr=ans_nr,
                    asp_id=None, asp_nr=contact["asp_nr"], defaults=values,
                )
                seen.add(address.pk)
                if contact is selected:
                    for role, number in standards.items():
                        if number == ans_nr:
                            owners = getattr(address, "_shared_role_ids", {})
                            selected_role_ids[role] = owners.get(role, address.pk)

        # Keep Shopware and order mappings even when the ERP snapshot omits
        # them. Only replace role flags after all rows have been validated.
        customer.addresses.update(is_shipping=False, is_invoice=False)
        for role, address_id in selected_role_ids.items():
            if address_id is not None:
                customer.addresses.filter(pk=address_id).update(**{role: True})
        self._delete_stale_addresses(customer, list(seen))
        return customer

    @staticmethod
    def address_values(customer, erp_nr, postal, contact):
        ans_nr = int(postal["addressSubNumber"])
        postal_name1 = _to_str(postal.get("name1"))
        postal_name2 = _to_str(postal.get("name2"))
        values = {
            "erp_nr": int(erp_nr),
            "erp_ans_nr": ans_nr,
            "erp_asp_nr": contact["asp_nr"],
            "name1": postal_name1, "name2": postal_name2,
            "name3": _to_str(postal.get("name3")),
            "department": contact["department"] or _to_str(postal.get("department")),
            "street": _to_str(postal.get("street")),
            "postal_code": _to_str(postal.get("zipCode")),
            "city": _to_str(postal.get("city")),
            "country_code": _to_str(postal.get("country")),
            "email": contact["email"] or _to_str(postal.get("email")),
            "title": contact["title"],
            "first_name": contact["first_name"],
            "last_name": contact["last_name"],
            "phone": contact["phone"] or _to_str(postal.get("phone")),
        }
        if postal_name1.casefold() == "firma":
            company = CustomerWebshopMappingService.company_name(
                address=Address(customer=customer, **values),
            )
            if company:
                values["company"] = company
        return values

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
        # Never use the first contact at a matching street or AnsNr. The
        # business-key pair, including zero, is authoritative for GraphQL.
        qs = Address.objects.filter(customer=customer)
        matching = qs.filter(erp_ans_nr=ans_nr, erp_asp_nr=asp_nr)
        shared = list(matching.exclude(api_id__isnull=True).exclude(api_id=""))
        address = shared[0] if shared else matching.first() or Address(customer=customer)
        if ans_id is not None:
            address.erp_ans_id = ans_id
        if asp_id is not None:
            address.erp_asp_id = asp_id

        if len(shared) > 1:
            # Two Shopware ids can intentionally share the same contact.
            # Preserve the unique owner of each role, never infer it by row order.
            address._shared_role_ids = {}
            for role in ("is_shipping", "is_invoice"):
                owners = [row.pk for row in shared if getattr(row, role, False)]
                address._shared_role_ids[role] = owners[0] if len(owners) == 1 else None
            defaults = {key: value for key, value in defaults.items() if key.startswith("erp_")}

        for field_name, field_value in defaults.items():
            setattr(address, field_name, field_value)
        address.save()
        return address

    def _load_contacts_by_address(self, *, customer: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
        """Group the customer's GraphQL contacts, including their default flags."""
        customer_number = _inventory_number(customer.get("customerNumber"))
        if customer_number is None:
            raise ValueError("Microtech lieferte keine Kundennummer.")
        CustomerUpsertMicrotechService._validate_customer_inventory(customer, customer_number)
        contacts_by_address: dict[int, list[dict[str, Any]]] = {}
        for address in customer["addresses"]:
            ans_nr = int(address["addressSubNumber"])
            contacts_by_address[ans_nr] = []
            contacts = address.get("contacts")
            flags = CustomerUpsertMicrotechService._contact_flags(contacts, customer_number, ans_nr)
            for contact in contacts:
                asp_nr = int(contact["contactNumber"])
                contacts_by_address[ans_nr].append({
                    "asp_nr": asp_nr,
                    "is_default": flags[asp_nr],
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
            "asp_nr": None,
            "is_default": True,
            "title": "",
            "first_name": "",
            "last_name": "",
            "email": "",
            "phone": "",
            "department": "",
        }
