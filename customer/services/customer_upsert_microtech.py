from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from typing import Any, Mapping

from core.services import BaseService
from customer.models import Address, Customer
from customer.services.webshop_mapping import CustomerWebshopMappingService
from loguru import logger
from microtech.services import (
    GraphQLMicrotechError,
    MicrotechGraphQLClientService,
    microtech_connection,
)
from shopware.services import CustomerService


# ISO-3166 numeric (only commonly used values in this integration context)
ISO2_TO_NUMERIC = {
    "DE": 276,
    "AT": 40,
    "BE": 56,
    "BG": 100,
    "CH": 756,
    "CY": 196,
    "CZ": 203,
    "DK": 208,
    "EE": 233,
    "ES": 724,
    "FI": 246,
    "FR": 250,
    "GB": 826,
    "GR": 300,
    "HR": 191,
    "HU": 348,
    "IE": 372,
    "IT": 380,
    "LT": 440,
    "LU": 442,
    "LV": 428,
    "MT": 470,
    "NL": 528,
    "PL": 616,
    "PT": 620,
    "RO": 642,
    "SE": 752,
    "SI": 705,
    "SK": 703,
    "US": 840,
}
NOT_FOUND_FRAGMENTS = ("nicht gefunden", "not found", "wurde nicht gefunden")
NEW_BRIDGE_CUSTOMER_NUMBER_MIN = 900_000


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _to_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _inventory_number(value: Any) -> int | None:
    """Do not coerce malformed GraphQL identities (e.g. True or 0.5) to contact 1 or 0."""
    if value is None:
        return None
    text = _to_str(value)
    if not text.isascii() or not text.isdigit():
        raise ValueError("Microtech lieferte eine ungültige Zuordnungsnummer.")
    return int(text)


def is_new_bridge_customer_number(value: Any) -> bool:
    """Bridge numbers from 900000 are provisional, not Microtech AdrNr values."""
    number_text = _to_str(value)
    return number_text.isascii() and number_text.isdigit() and int(number_text) >= NEW_BRIDGE_CUSTOMER_NUMBER_MIN


def _country_numeric(country_code: str) -> int | None:
    code = _to_str(country_code).upper()
    if not code:
        return None
    if code.isdigit():
        return int(code)
    return ISO2_TO_NUMERIC.get(code)


@dataclass(slots=True)
class UpsertResult:
    customer: Customer
    erp_nr: str
    shipping_ans_nr: int
    billing_ans_nr: int
    is_new_customer: bool = False
    shopware_updated: bool = False
    known_address_sub_numbers: set[int] | None = None
    verified_customer: dict[str, Any] | None = None


class CustomerUpsertMicrotechService(BaseService):
    model = Customer

    def upsert_customer(
        self,
        customer: Customer,
        *,
        shipping_address: Address | None = None,
        billing_address: Address | None = None,
        na1_mode: str = "auto",
        na1_static_value: str = "",
        input_overrides: Mapping[str, Any] | None = None,
        erp: Any | None = None,
        preserve_unmapped_contacts: bool = False,
    ) -> UpsertResult:
        if not isinstance(customer, Customer):
            raise TypeError("customer must be an instance of Customer.")

        if shipping_address and shipping_address.customer_id != customer.id:
            raise ValueError("shipping_address does not belong to the customer.")
        if billing_address and billing_address.customer_id != customer.id:
            raise ValueError("billing_address does not belong to the customer.")

        shipping = shipping_address or self._unique_default_address(customer, "is_shipping")
        if shipping is None:
            if customer.addresses.exists():
                raise ValueError(
                    "Customer has no unique shipping contact selected in the Bridge. "
                    "Please select the shipping address and contact before syncing to Microtech."
                )
            raise ValueError("Customer has no address to sync.")

        billing = billing_address or self._unique_default_address(customer, "is_invoice")
        if billing is None:
            raise ValueError(
                "Customer has no billing address to sync. Tax category must always be resolved from the billing address."
            )

        if erp is None:
            with microtech_connection() as erp_connection:
                return self.upsert_customer(
                    customer,
                    shipping_address=shipping_address,
                    billing_address=billing_address,
                    na1_mode=na1_mode,
                    na1_static_value=na1_static_value,
                    input_overrides=input_overrides,
                    erp=erp_connection,
                    preserve_unmapped_contacts=preserve_unmapped_contacts,
                )

        if not isinstance(erp, MicrotechGraphQLClientService):
            raise TypeError("Microtech upsert requires MicrotechGraphQLClientService.")
        return self._upsert_customer_graphql(
            customer=customer,
            shipping=shipping,
            billing=billing,
            na1_mode=na1_mode,
            na1_static_value=na1_static_value,
            input_overrides=input_overrides,
            client=erp,
            preserve_unmapped_contacts=preserve_unmapped_contacts,
        )

    def _upsert_customer_graphql(
        self,
        *,
        customer: Customer,
        shipping: Address,
        billing: Address,
        na1_mode: str,
        na1_static_value: str,
        input_overrides: Mapping[str, Any] | None,
        client: MicrotechGraphQLClientService,
        preserve_unmapped_contacts: bool = False,
    ) -> UpsertResult:
        erp_nr = _to_str(customer.erp_nr)
        if not erp_nr:
            raise ValueError(
                "Customer.erp_nr is required for GraphQL Microtech upsert until the wrapper exposes number allocation."
            )
        bridge_new_customer = is_new_bridge_customer_number(erp_nr)

        # A scoped delivery/billing email rule cannot be fulfilled if both
        # roles collapse to one Microtech postal address.  Validate before the
        # customer master record is written so the upsert stays atomic from the
        # caller's perspective.
        from microtech.rule_engine.dispatch import ensure_customer_scope_email_targets_are_distinct_with_mode

        shared_postal_record = self._same_address(shipping, billing)
        ensure_customer_scope_email_targets_are_distinct_with_mode(
            customer=customer,
            shipping_address=shipping,
            billing_address=billing,
            same_address=shared_postal_record,
        )
        if (
            shipping.erp_ans_nr is not None
            and _to_int(shipping.erp_ans_nr) == _to_int(billing.erp_ans_nr)
            and not shared_postal_record
        ):
            raise ValueError(
                "Unterschiedliche Liefer- und Rechnungsanschriften dürfen nicht dieselbe "
                "Microtech-AnsNr verwenden."
            )
        if (
            shared_postal_record
            and _to_int(shipping.erp_asp_nr) is not None
            and _to_int(billing.erp_asp_nr) is not None
            and _to_int(shipping.erp_asp_nr) != _to_int(billing.erp_asp_nr)
        ):
            raise ValueError(
                "Liefer- und Rechnungsanschrift verwenden unterschiedliche Ansprechpartner. "
                "Eine Microtech-Anschrift kann nur einen Standard-Ansprechpartner haben."
            )

        address_number = _to_int(erp_nr)
        if address_number is None:
            raise ValueError(f"Customer.erp_nr '{erp_nr}' is not a numeric Microtech address number.")
        for address in (shipping, billing):
            if address.erp_nr is not None and address.erp_nr != address_number and address.erp_ans_nr is not None:
                raise ValueError("Die Microtech-Anschrift gehört zu einer anderen Kundennummer. Bitte neu zuordnen.")
            if address.erp_asp_nr is not None and address.erp_ans_nr is None:
                raise ValueError("Ein Ansprechpartner benötigt eine zugeordnete Microtech-Anschrift.")
        # A shared pair can have just one Shopware row with a complete mapping.
        mapped = shipping
        if shared_postal_record and (
            shipping.erp_ans_nr is None or (shipping.erp_asp_nr is None and billing.erp_asp_nr is not None)
        ):
            mapped = billing
        try:
            existing_customer = self._customer_from_result(client.request_customer(erp_nr))
        except GraphQLMicrotechError as exc:
            if not self._looks_like_not_found_error(str(exc)):
                raise
            existing_customer = {}
        is_new_customer = not existing_customer.get("customerNumber")
        prior_address_numbers = (
            set() if is_new_customer else self._validate_customer_inventory(existing_customer, address_number)
        )
        for address in (mapped, billing):
            if address.erp_ans_nr in prior_address_numbers and address.erp_asp_nr is not None:
                # Check the selection before changing even the customer master.
                self.contact_default_changes(existing_customer, address.erp_ans_nr, address.erp_asp_nr)
        input_data = self._build_customer_input(
            customer=customer,
            address=shipping,
            billing_address=billing,
            input_overrides=input_overrides,
            include_postal_data=is_new_customer or mapped.erp_ans_nr is None,
        )
        if is_new_customer:
            client.create_customer(erp_nr, input_data)
        else:
            client.update_customer(erp_nr, input_data)

        # CustomerInput can create a postal address (including its first
        # contact) as a side effect. Re-read the inventory before deciding to
        # create another one for the same Shopware address.
        current_customer = self._customer_from_result(client.request_customer(erp_nr))
        known_address_sub_numbers = self._validate_customer_inventory(current_customer, address_number)
        auto_postal = self._new_postal_address_for_shipping(
            customer=current_customer,
            prior_numbers=prior_address_numbers,
            customer_input=input_data,
        ) if mapped.erp_ans_nr is None else None
        auto_sub_number = _to_int(auto_postal.get("addressSubNumber")) if auto_postal else None
        auto_contacts = [
            contact for contact in (auto_postal or {}).get("contacts") or []
            if isinstance(contact, dict) and _to_int(contact.get("contactNumber")) is not None
        ]
        # A newly allocated, unnamed initial contact is safe to populate.
        # Never choose an unrelated existing person just because they are alone.
        auto_contact_number = (
            _to_int(auto_contacts[0]["contactNumber"])
            if len(auto_contacts) == 1 and not self.has_contact_name(auto_contacts[0])
            and not auto_contacts[0].get("email") else None
        )
        shipping_ans_nr = self._upsert_postal_address_graphql(
            client=client,
            address_number=address_number,
            address=mapped,
            is_shipping=False,
            is_invoice=False,
            na1_mode=na1_mode,
            na1_static_value=na1_static_value,
            known_address_sub_numbers=known_address_sub_numbers,
            # One shared postal record is also the invoice address. Protect
            # its email when synchronizing an existing Microtech customer.
            include_email=(bridge_new_customer and is_new_customer) or not shared_postal_record,
            customer=customer,
            shipping_address=shipping,
            billing_address=billing,
            target_scope="shipping_address",
            preferred_address_sub_number=auto_sub_number,
            preferred_contact_number=auto_contact_number,
            preserve_unmapped_contacts=preserve_unmapped_contacts,
        )
        billing_ans_nr = shipping_ans_nr
        if shared_postal_record and shipping is not billing:
            other = billing if mapped is shipping else shipping
            if other.erp_ans_nr is not None and other.erp_ans_nr != shipping_ans_nr:
                self._clear_stale_address_identity(other)
            self._persist_anschrift_identity(
                erp_nr=erp_nr, address=other, ans_id=None, ans_nr=shipping_ans_nr,
            )
            self._persist_ansprechpartner_identity(address=other, asp_id=None, asp_nr=mapped.erp_asp_nr)
        if not shared_postal_record:
            billing_ans_nr = self._upsert_postal_address_graphql(
                client=client,
                address_number=address_number,
                address=billing,
                is_shipping=False,
                is_invoice=False,
                na1_mode=na1_mode,
                na1_static_value=na1_static_value,
                known_address_sub_numbers=known_address_sub_numbers,
                # The invoice email is initialized only with a newly created
                # Microtech customer. Later syncs must not overwrite it.
                include_email=bridge_new_customer and is_new_customer,
                customer=customer,
                shipping_address=shipping,
                billing_address=billing,
                target_scope="billing_address",
                preserve_unmapped_contacts=preserve_unmapped_contacts,
            )

        # Apply defaults last. Even the final customer or address write can
        # change contact flags, so reconcile against its fresh readback.
        synced_contact_pairs = {
            (shipping_ans_nr, _to_int(shipping.erp_asp_nr)),
            (billing_ans_nr, _to_int(billing.erp_asp_nr)),
        }
        verified_customer = self.set_default_address_pair(
            client=client,
            erp_nr=erp_nr,
            shipping_ans_nr=shipping_ans_nr,
            billing_ans_nr=billing_ans_nr,
            tax_category=input_data.get("taxCategory"),
            selected_contacts={sub: number for sub, number in synced_contact_pairs if number is not None},
        )

        shopware_updated = False
        if is_new_customer:
            shopware_updated = self._sync_new_customer_number_to_shopware(customer=customer, erp_nr=erp_nr)

        return UpsertResult(
            customer=customer,
            erp_nr=erp_nr,
            shipping_ans_nr=shipping_ans_nr,
            billing_ans_nr=billing_ans_nr,
            is_new_customer=is_new_customer,
            shopware_updated=shopware_updated,
            known_address_sub_numbers=known_address_sub_numbers,
            verified_customer=verified_customer,
        )

    def _upsert_postal_address_graphql(
        self,
        *,
        client: MicrotechGraphQLClientService,
        address_number: int,
        address: Address,
        is_shipping: bool,
        is_invoice: bool,
        na1_mode: str,
        na1_static_value: str,
        known_address_sub_numbers: set[int] | None,
        include_email: bool,
        customer: Customer | None = None,
        shipping_address: Address | None = None,
        billing_address: Address | None = None,
        target_scope: str = "",
        preferred_address_sub_number: int | None = None,
        preferred_contact_number: int | None = None,
        make_default: bool = True,
        preserve_unmapped_contacts: bool = False,
    ) -> int:
        input_data = self._build_postal_address_input(
            address=address,
            is_shipping=is_shipping,
            is_invoice=is_invoice,
            na1_mode=na1_mode,
            na1_static_value=na1_static_value,
            include_email=include_email,
            customer=customer,
            shipping_address=shipping_address,
            billing_address=billing_address,
            target_scope=target_scope,
        )
        address_sub_number = _to_int(address.erp_ans_nr)
        if address_sub_number is None:
            address_sub_number = preferred_address_sub_number
        if address_sub_number is not None and (
            known_address_sub_numbers is None or address_sub_number in known_address_sub_numbers
        ):
            created_postal_record = False
            result = client.update_postal_address(address_number, address_sub_number, input_data)
        else:
            if address_sub_number is not None:
                logger.warning(
                    "Lokale AnsNr {} der Adresse {} ist nicht mehr in Microtech vorhanden; "
                    "neue Anschrift wird angelegt.",
                    address_sub_number,
                    address.pk,
                )
                self._clear_stale_address_identity(address)
            created_postal_record = True
            result = client.create_postal_address(address_number, input_data)

        postal_address = result.get("postalAddress") or {}
        resolved_sub_number = _inventory_number(postal_address.get("addressSubNumber"))
        if _inventory_number(postal_address.get("addressNumber")) not in (None, address_number):
            raise ValueError("Microtech meldete eine Anschrift eines anderen Kunden zurück.")
        if (
            address_sub_number is not None and known_address_sub_numbers is not None
            and address_sub_number in known_address_sub_numbers and resolved_sub_number != address_sub_number
        ):
            raise ValueError("Microtech meldete eine andere Anschriftnummer zurück.")
        if resolved_sub_number is None and address_sub_number is not None and known_address_sub_numbers is None:
            resolved_sub_number = address_sub_number
        if resolved_sub_number is None:
            raise ValueError("Microtech lieferte nach dem Anschriften-Upsert keine Anschrift-Nummer.")
        self._persist_anschrift_identity(
            erp_nr=str(address_number),
            address=address,
            # GraphQL's addressNumber is the customer AdrNr, not an Anschrift-ID.
            ans_id=address.erp_ans_id,
            ans_nr=resolved_sub_number,
        )
        if known_address_sub_numbers is not None:
            known_address_sub_numbers.add(resolved_sub_number)
        self._upsert_contact_person_graphql(
            client=client,
            address_number=address_number,
            address_sub_number=resolved_sub_number,
            address=address,
            customer=customer,
            shipping_address=shipping_address,
            billing_address=billing_address,
            target_scope=(
                "shipping_contact" if target_scope == "shipping_address"
                else "billing_contact" if target_scope == "billing_address" else ""
            ),
            preferred_contact_number=preferred_contact_number,
            contacts=postal_address.get("contacts"),
            create_if_unmapped=(
                created_postal_record or preferred_address_sub_number is not None or not preserve_unmapped_contacts
            ),
            make_default=make_default,
        )
        return resolved_sub_number

    def _upsert_contact_person_graphql(
        self,
        *,
        client: MicrotechGraphQLClientService,
        address_number: int,
        address_sub_number: int,
        address: Address,
        customer: Customer | None = None,
        shipping_address: Address | None = None,
        billing_address: Address | None = None,
        target_scope: str = "",
        preferred_contact_number: int | None = None,
        contacts: list[dict[str, Any]] | None = None,
        make_default: bool = True,
        create_if_unmapped: bool = False,
    ) -> None:
        contact_number = _to_int(address.erp_asp_nr)
        if contact_number is None and address.erp_ans_nr is not None and not create_if_unmapped:
            # The mapping board supports linking just the postal address.
            return
        if make_default and contact_number is not None:
            # A manual selection is authoritative. Never overwrite this ERP
            # profile with the name or email of a different Shopware contact.
            input_data = {"isDefault": True}
        else:
            input_data = self._build_contact_person_input(
                address=address,
                customer=customer,
                shipping_address=shipping_address,
                billing_address=billing_address,
                target_scope=target_scope,
            )
        if contact_number is None and not self.has_contact_name(input_data):
            return
        if contacts is None:
            current = self._customer_from_result(client.request_customer(str(address_number)))
            self._validate_customer_inventory(current, address_number)
            postal = next((
                item for item in current.get("addresses") or []
                if _to_int(item.get("addressSubNumber")) == address_sub_number
            ), None)
            if postal is None:
                raise ValueError(f"Microtech-Anschrift {address_sub_number} fehlt bei der Kontaktzuordnung.")
            contacts = postal.get("contacts")
        flags = self._contact_flags(contacts, address_number, address_sub_number)
        if contact_number is None and self.has_contact_name(input_data):
            contact_number = self.match_contact_number(contacts, input_data)
            if contact_number is None:
                contact_number = preferred_contact_number
        if contact_number is not None and contact_number not in flags:
            raise ValueError(
                f"Der zugeordnete Ansprechpartner {contact_number} fehlt an Anschrift {address_sub_number}. "
                "Bitte die Zuordnung im Kundenmerge prüfen."
            )
        if not make_default and not self.has_contact_name(input_data):
            return
        if make_default:
            # The person write below selects the contact, including when
            # Microtech will allocate its number only on create.
            for number, active in flags.items():
                if active:
                    client.update_contact_person(address_number, address_sub_number, number, {"isDefault": False})
            input_data["isDefault"] = True
        elif contact_number is not None:
            # Editing a secondary person's details must never change the selection.
            input_data.pop("isDefault", None)
        else:
            input_data["isDefault"] = contacts == []
        if contact_number is not None:
            result = client.update_contact_person(address_number, address_sub_number, contact_number, input_data)
        else:
            result = client.create_contact_person(address_number, address_sub_number, input_data)
        contact = result.get("contactPerson") or {}
        resolved_contact_number = _inventory_number(contact.get("contactNumber"))
        if (
            resolved_contact_number is None
            or (contact_number is not None and resolved_contact_number != contact_number)
            or _inventory_number(contact.get("addressNumber")) not in (None, address_number)
            or _inventory_number(contact.get("addressSubNumber")) not in (None, address_sub_number)
        ):
            raise ValueError("Microtech hat die ausgewählte Ansprechpartner-Zuordnung nicht bestätigt.")
        if input_data.get("isDefault") is True:
            current = self._customer_from_result(client.request_customer(str(address_number)))
            self._validate_customer_inventory(current, address_number)
            self.verify_selected_contact(current, address_sub_number, resolved_contact_number)
        self._persist_ansprechpartner_identity(
            address=address,
            asp_id=None,  # GraphQL returns an AspNr scoped to the Anschrift, not the database ID.
            asp_nr=resolved_contact_number,
        )

    def _build_customer_input(
        self,
        *,
        customer: Customer,
        address: Address,
        billing_address: Address | None = None,
        input_overrides: Mapping[str, Any] | None = None,
        include_postal_data: bool = True,
    ) -> dict[str, Any]:
        if billing_address is None:
            raise ValueError(
                "CustomerInput requires a billing address. Tax category must never fall back to the shipping address."
            )
        for target in (address, billing_address):
            self._validate_company_name(target)
        tax_address = billing_address
        customer_input = {
                "salutation": self._translate_salutation_to_de(address.title or address.name1),
                "firstName": address.first_name,
                "lastName": address.last_name,
                "name1": address.name1 or customer.name,
                "name2": address.name2,
                "name3": address.name3,
                "street": address.street,
                "zipCode": address.postal_code,
                "city": address.city,
                "phone": address.phone,
                "department": address.department,
                "country": address.country_code,
                "vatId": customer.vat_id,
                "taxCategory": CustomerWebshopMappingService.resolve_tax_category(
                    billing_country_code=tax_address.country_code,
                    vat_id=customer.vat_id,
                    customer_group=customer.shopware_customer_group,
                ),
                "webshopDefaults": CustomerWebshopMappingService().get_microtech_defaults(
                    country_code=address.country_code,
                ),
        }
        from microtech.models import MicrotechOrderRuleAction
        from microtech.rule_engine.mapping_resolver import resolve_customer_mapping_fields

        webshop_defaults = customer_input.pop("webshopDefaults")
        mapped_defaults = resolve_customer_mapping_fields(
            customer=customer,
            shipping_address=address,
            billing_address=billing_address,
            address=address,
            target_scope=MicrotechOrderRuleAction.TargetScope.CUSTOMER_DEFAULTS,
            code_values=webshop_defaults,
        )
        if mapped_defaults:
            webshop_defaults = {
                key: value
                for key, value in mapped_defaults.items()
                if value not in (None, "")
            }
        mapped_input = resolve_customer_mapping_fields(
            customer=customer,
            shipping_address=address,
            billing_address=billing_address,
            address=address,
            target_scope=MicrotechOrderRuleAction.TargetScope.CUSTOMER,
            code_values=customer_input,
        )
        if mapped_input:
            customer_input.update(mapped_input)
        customer_input["webshopDefaults"] = webshop_defaults
        # Conditional business rules overlay the standard mapping only in live
        # mode; off/shadow retain the standard values assembled above.
        from microtech.rule_engine.dispatch import resolve_customer_input_with_mode

        overlay = resolve_customer_input_with_mode(
            customer=customer, address=address, billing_address=billing_address,
            code_values=customer_input,
        )
        if overlay:
            customer_input.update(overlay)
        # An order rule runs with the concrete billing address of this order.
        # It therefore takes precedence over the general customer-write rules
        # above, which may be evaluated outside an order context.
        if input_overrides:
            customer_input.update(input_overrides)
        # Rule action values are rendered as text.  ``Adressen.UStKat`` is an
        # integer in Microtech, and GraphQL does not coerce JSON strings for an
        # ``Int`` input field.  Convert only this typed CustomerInput field
        # after all rules have been overlaid.
        if "taxCategory" in customer_input:
            customer_input["taxCategory"] = self._coerce_tax_category(
                customer_input["taxCategory"]
            )
        if not include_postal_data:
            # Supplying address/person fields on the master mutation lets the
            # wrapper create another Anschrift/AspNr before the targeted writes.
            for key in (
                "salutation", "firstName", "lastName", "name1", "name2", "name3",
                "street", "zipCode", "city", "phone", "email", "department", "country",
                "defaultShippingAddressNumber", "defaultBillingAddressNumber",
            ):
                customer_input.pop(key, None)
        else:
            self._protect_company_name(address, customer_input)
        return self._drop_blank(customer_input)

    def _build_postal_address_input(
        self,
        *,
        address: Address,
        is_shipping: bool,
        is_invoice: bool,
        na1_mode: str,
        na1_static_value: str,
        include_email: bool | None = None,
        customer: Customer | None = None,
        shipping_address: Address | None = None,
        billing_address: Address | None = None,
        target_scope: str = "",
    ) -> dict[str, Any]:
        if include_email is None:
            include_email = is_shipping
        postal_mapping = CustomerWebshopMappingService().get_postal_address_mapping(address=address)
        code_na1 = self._resolve_na1_for_anschrift(
            address=address,
            na1_mode=na1_mode,
            na1_static_value=na1_static_value,
        ) or postal_mapping["name1"]
        postal_input = {
                "isDefaultShipping": bool(is_shipping),
                "isDefaultBilling": bool(is_invoice),
                "name1": code_na1,
                "name2": postal_mapping["name2"],
                "name3": address.name3,
                "street": address.street,
                "zipCode": address.postal_code,
                "city": address.city,
                "email": address.email if include_email else None,
                "phone": address.phone,
                "department": address.department,
                "country": address.country_code,
        }
        # Conditional address rules overlay the precomputed standard values
        # only in live mode.
        from microtech.rule_engine.dispatch import resolve_postal_address_with_mode

        # Older merges left both company fields empty, although Na1/Na2
        # still identify the company. Evaluate rules against that same
        # representation without changing the saved Shopware data.
        company = CustomerWebshopMappingService.company_name(address=address)
        if company:
            address = copy(address)
            address.company = company
            owner = customer or getattr(address, "customer", None)
            if owner is not None and _to_str(owner.company).casefold() in ("", "firma"):
                owner = copy(owner)
                owner.company = company
                address.customer = owner
                if customer is not None:
                    customer = owner
        overlay = resolve_postal_address_with_mode(address, code_values=postal_input)
        if overlay:
            # An existing invoice address, including a shared delivery/invoice
            # record, must not receive an email from a generic address rule.
            if not include_email:
                overlay.pop("email", None)
            postal_input.update(overlay)
        if customer is not None and target_scope:
            from microtech.rule_engine.mapping_resolver import resolve_customer_mapping_fields

            mapped_input = resolve_customer_mapping_fields(
                customer=customer,
                shipping_address=shipping_address,
                billing_address=billing_address,
                address=address,
                target_scope=target_scope,
                code_values=postal_input,
            )
            if mapped_input:
                postal_input.update(mapped_input)

            from microtech.rule_engine.dispatch import resolve_customer_postal_address_with_mode

            scoped_overlay = resolve_customer_postal_address_with_mode(
                customer=customer,
                shipping_address=shipping_address,
                billing_address=billing_address,
                address=address,
                target_scope=target_scope,
                code_values=postal_input,
            )
            if scoped_overlay:
                postal_input.update(scoped_overlay)
        # Keep this as the final safeguard: billing email rules are allowed,
        # but must never write during an existing-customer sync.
        if not include_email:
            postal_input.pop("email", None)
        self._protect_company_name(
            address, postal_input, preserve_name1=na1_mode in ("static", "salutation_only"),
        )
        return self._drop_blank(postal_input)

    @staticmethod
    def _validate_company_name(address: Address) -> None:
        if (
            "firma" in (_to_str(address.name1).casefold(), _to_str(address.company).casefold())
            and not CustomerWebshopMappingService.company_name(address=address)
        ):
            raise ValueError("Zur Anrede Firma fehlt der Firmenname. Bitte die Anschrift im Kundenmerge prüfen.")

    @classmethod
    def _protect_company_name(cls, address: Address, payload: dict[str, Any], *, preserve_name1: bool = False) -> None:
        """A contact or empty rule result must not replace the company in Na2."""
        mapping = CustomerWebshopMappingService
        company = mapping.company_name(address=address)
        if not company:
            cls._validate_company_name(address)
            return
        name1 = _to_str(payload.get("name1"))
        name2 = _to_str(payload.get("name2"))
        person = f"{_to_str(address.first_name)} {_to_str(address.last_name)}".strip()
        if not preserve_name1 and (
            not name1 or mapping.translate_salutation_to_de(name1)
            or name1.casefold() == company.casefold()
        ):
            payload["name1"] = "Firma"
        if name2.casefold() in ("", "firma", person.casefold(), f"{address.title} {person}".strip().casefold()):
            payload["name2"] = company

    def _build_contact_person_input(
        self,
        *,
        address: Address,
        customer: Customer | None = None,
        shipping_address: Address | None = None,
        billing_address: Address | None = None,
        target_scope: str = "",
    ) -> dict[str, Any]:
        first_name = _to_str(address.first_name)
        last_name = _to_str(address.last_name)
        if (
            not first_name and not last_name
            and CustomerWebshopMappingService.translate_salutation_to_de(address.name1)
            and not self._looks_like_company(address=address)
        ):
            tokens = _to_str(address.name2).split(maxsplit=1)
            first_name = tokens[0] if tokens else ""
            last_name = tokens[1] if len(tokens) > 1 else ""
        salutation = CustomerWebshopMappingService.get_contact_person_salutation(address=address)
        display_name = " ".join(part for part in (salutation, first_name, last_name) if part)
        contact_input = {
            "isDefault": True,
            "salutation": salutation,
            "firstName": first_name,
            "lastName": last_name,
            "displayName": display_name,
            "department": address.department,
            "email": address.email,
            "phone": address.phone,
        }
        if customer is not None and target_scope:
            from microtech.rule_engine.mapping_resolver import resolve_customer_mapping_fields

            mapped_input = resolve_customer_mapping_fields(
                customer=customer,
                shipping_address=shipping_address,
                billing_address=billing_address,
                address=address,
                target_scope=target_scope,
                code_values=contact_input,
            )
            if mapped_input:
                contact_input.update(mapped_input)

            from microtech.rule_engine.dispatch import resolve_customer_contact_person_with_mode

            scoped_overlay = resolve_customer_contact_person_with_mode(
                customer=customer,
                shipping_address=shipping_address,
                billing_address=billing_address,
                address=address,
                target_scope=target_scope,
                code_values=contact_input,
            )
            if scoped_overlay:
                contact_input.update(scoped_overlay)
        if not self.has_contact_name(contact_input):
            return {}
        contact_input["isDefault"] = True
        return self._drop_blank(contact_input)

    @staticmethod
    def has_contact_name(contact_input: dict[str, Any]) -> bool:
        return bool(_to_str(contact_input.get("firstName")) or _to_str(contact_input.get("lastName")))

    @staticmethod
    def match_contact_number(contacts: list[dict[str, Any]], contact_input: dict[str, Any]) -> int | None:
        """Resolve an unmapped person within one Anschrift, including AspNr 0."""
        def normalized(person, key):
            return " ".join(_to_str(person.get(key)).split()).casefold()

        if not CustomerUpsertMicrotechService.has_contact_name(contact_input):
            return None
        email = normalized(contact_input, "email")
        # Match both name fields. A shared mailbox alone never identifies a person.
        matches = [
            item for item in contacts
            if isinstance(item, dict) and _to_int(item.get("contactNumber")) is not None
            and all(normalized(item, key) == normalized(contact_input, key) for key in ("firstName", "lastName"))
            and (not email or normalized(item, "email") in ("", email))
        ]
        if email:
            exact = [item for item in matches if normalized(item, "email") == email]
            matches = exact or matches
        if len(matches) > 1:
            defaults = [item for item in matches if item.get("isDefault") is True]
            if len(defaults) != 1:
                raise ValueError("Mehrere passende Ansprechpartner. Bitte die AnspNr im Kundenmerge auswählen.")
            matches = defaults
        return _to_int(matches[0]["contactNumber"]) if matches else None

    @staticmethod
    def _unique_default_address(customer: Customer, role: str) -> Address | None:
        """Reject conflicting Bridge contacts before an implicit export choice."""
        selected = list(customer.addresses.filter(**{role: True}))
        if not selected:
            return None
        identities = {
            (
                address.erp_ans_nr, address.erp_asp_nr,
                address.first_name.strip().casefold(), address.last_name.strip().casefold(),
                address.street.strip().casefold(), address.postal_code.strip().casefold(),
                address.city.strip().casefold(), address.country_code.strip().casefold(),
                CustomerWebshopMappingService.company_name(address=address).casefold(),
                address.email.strip().casefold(),
            )
            for address in selected
        }
        if len(identities) > 1:
            label = "Liefer" if role == "is_shipping" else "Rechnungs"
            raise ValueError(
                f"Mehrere unterschiedliche {label}ansprechpartner sind in der Bridge als Standard markiert. "
                "Bitte die Zuordnung vor dem Microtech-Abgleich bereinigen."
            )
        return selected[0]

    @staticmethod
    def _drop_blank(data: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in data.items() if value not in (None, "")}

    @staticmethod
    def _customer_from_result(result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            return {}
        customer = result.get("customer")
        if isinstance(customer, dict):
            return customer
        for value in result.values():
            customer = CustomerUpsertMicrotechService._customer_from_result(value)
            if customer:
                return customer
        return {}

    @staticmethod
    def _validate_customer_inventory(customer: dict[str, Any], expected_number: int) -> set[int]:
        if (
            not isinstance(customer, dict)
            or _inventory_number(customer.get("customerNumber")) != expected_number
            or _inventory_number(customer.get("erpAddressNumber")) not in (None, expected_number)
        ):
            raise ValueError("Microtech lieferte eine andere oder keine Kundennummer zurück.")
        addresses = customer.get("addresses")
        if not isinstance(addresses, list):
            raise ValueError("Microtech lieferte keine vollständige Anschriftenliste.")
        seen = set()
        for postal in addresses:
            sub = _inventory_number(postal.get("addressSubNumber")) if isinstance(postal, dict) else None
            if (
                sub is None or sub in seen
                or _inventory_number(postal.get("addressNumber")) not in (None, expected_number)
            ):
                raise ValueError("Microtech lieferte eine widersprüchliche Anschriftenliste.")
            seen.add(sub)
        return seen

    @staticmethod
    def _new_postal_address_for_shipping(
        *, customer: dict[str, Any], prior_numbers: set[int], customer_input: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Reuse a postal record created implicitly by the customer write."""
        fields = ("street", "zipCode", "city", "country")
        expected = {field: _to_str(customer_input.get(field)).casefold() for field in fields}
        if not all(expected[field] for field in ("street", "zipCode", "city")):
            return None
        matches = [
            address for address in customer.get("addresses") or []
            if isinstance(address, dict)
            and _to_int(address.get("addressSubNumber")) not in prior_numbers
            and all(
                not expected[field]
                or _to_str(address.get(field)).casefold() == expected[field]
                for field in fields
            )
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _same_address(shipping: Address, billing: Address) -> bool:
        """Keep one Microtech Anschrift for semantically identical addresses."""
        if shipping is billing or (shipping.pk and shipping.pk == billing.pk):
            return True
        if (
            shipping.erp_ans_nr is not None and billing.erp_ans_nr is not None
            and shipping.erp_ans_nr != billing.erp_ans_nr
        ):
            return False
        mapping = CustomerWebshopMappingService()
        ship_names = mapping.get_postal_address_mapping(address=shipping)
        bill_names = mapping.get_postal_address_mapping(address=billing)
        if any(ship_names[key].casefold() != bill_names[key].casefold() for key in ("name1", "name2")):
            return False
        fields = (
            "name3",
            "department",
            "street",
            "postal_code",
            "city",
            "country_code",
            "email",
            "phone",
            "title",
            "first_name",
            "last_name",
        )
        return all(
            str(getattr(shipping, field, "") or "").strip().casefold()
            == str(getattr(billing, field, "") or "").strip().casefold()
            for field in fields
        )

    @staticmethod
    def _looks_like_not_found_error(message: str) -> bool:
        lowered = str(message or "").lower()
        return any(fragment in lowered for fragment in NOT_FOUND_FRAGMENTS)

    @classmethod
    def set_default_address_pair(
        cls, *, client: MicrotechGraphQLClientService, erp_nr: str,
        shipping_ans_nr: int, billing_ans_nr: int, tax_category: int | None = None,
        selected_contacts: dict[int, int] | None = None, force: bool = False,
    ) -> dict[str, Any]:
        """Write both customer defaults and reconcile every postal role flag."""
        payload = {
            "defaultShippingAddressNumber": shipping_ans_nr,
            "defaultBillingAddressNumber": billing_ans_nr,
        }
        if tax_category is not None:
            payload["taxCategory"] = tax_category
        client.update_customer(erp_nr, payload)
        snapshot = cls._customer_from_result(client.request_customer(erp_nr))
        present = cls._validate_customer_inventory(snapshot, int(erp_nr))
        if not {shipping_ans_nr, billing_ans_nr} <= present:
            raise ValueError("Eine ausgewählte Standardanschrift fehlt nach dem Microtech-Upsert.")
        postal_changed = False
        for address in snapshot["addresses"]:
            sub_number = _to_int(address.get("addressSubNumber"))
            wanted = {
                "isDefaultShipping": sub_number == shipping_ans_nr,
                "isDefaultBilling": sub_number == billing_ans_nr,
            }
            if any(bool(address.get(field)) != value for field, value in wanted.items()):
                client.update_postal_address(int(erp_nr), sub_number, wanted)
                postal_changed = True

        verified = cls.set_contact_defaults(
            client=client, erp_nr=erp_nr, selected_contacts=selected_contacts or {}, force=force,
            snapshot=None if postal_changed else snapshot,
        )
        if (
            _to_int(verified.get("defaultShippingAddressNumber")) != shipping_ans_nr
            or _to_int(verified.get("defaultBillingAddressNumber")) != billing_ans_nr
        ):
            raise ValueError("Microtech hat die beiden Standardanschriften nicht übernommen.")
        for field, expected in (
            ("isDefaultShipping", shipping_ans_nr),
            ("isDefaultBilling", billing_ans_nr),
        ):
            flagged = [
                _to_int(address.get("addressSubNumber"))
                for address in verified["addresses"] if address.get(field)
            ]
            if flagged != [expected]:
                raise ValueError(f"Microtech hat {field} nicht eindeutig auf AnsNr {expected} gesetzt.")
        return verified

    @classmethod
    def set_contact_defaults(
        cls, *, client: MicrotechGraphQLClientService, erp_nr: str, selected_contacts: dict[int, int],
        snapshot: dict[str, Any] | None = None, force: bool = True,
    ) -> dict[str, Any]:
        """Confirm explicit choices, or only repair mismatches during final verification."""
        address_number = int(erp_nr)
        if snapshot is None:
            snapshot = cls._customer_from_result(client.request_customer(erp_nr))
        cls._validate_customer_inventory(snapshot, address_number)
        # Materialize the complete plan before changing the first address.
        changes = [
            change for sub, number in selected_contacts.items()
            for change in cls.contact_default_changes(snapshot, sub, number, force=force)
        ]
        if not changes:
            return snapshot
        for change in changes:
            client.update_contact_person(
                address_number, change["addressSubNumber"], change["contactNumber"], change["input"],
            )
        verified = cls._customer_from_result(client.request_customer(erp_nr))
        cls._validate_customer_inventory(verified, address_number)
        for sub, number in selected_contacts.items():
            cls.verify_selected_contact(verified, sub, number)
        return verified

    @classmethod
    def contact_default_changes(
        cls, customer: dict[str, Any], sub_number: int, contact_number: int, *, force: bool = False,
    ) -> list[dict[str, Any]]:
        """Clear all active flags before selecting one person within this postal record."""
        if any(type(number) is not int or number < 0 for number in (sub_number, contact_number)):
            raise ValueError("AnsNr und AnspNr müssen nichtnegative ganze Zahlen sein.")
        addresses = [
            item for item in customer.get("addresses") or []
            if isinstance(item, dict) and _inventory_number(item.get("addressSubNumber")) == sub_number
        ]
        if len(addresses) != 1 or not isinstance(addresses[0].get("contacts"), list):
            raise ValueError(f"Microtech-Anschrift {sub_number} fehlt oder ist nicht eindeutig.")
        flags = cls._contact_flags(addresses[0]["contacts"], _to_int(customer.get("customerNumber")), sub_number)
        if contact_number not in flags:
            raise ValueError(f"Ansprechpartner {contact_number} fehlt an Microtech-Anschrift {sub_number}.")
        active = [number for number, flag in flags.items() if flag]
        if not force and active == [contact_number]:
            return []
        return [
            {"addressSubNumber": sub_number, "contactNumber": number, "input": {"isDefault": False}}
            for number in active
        ] + [{"addressSubNumber": sub_number, "contactNumber": contact_number, "input": {"isDefault": True}}]

    @staticmethod
    def _contact_flags(contacts: Any, address_number: int | None, sub_number: int) -> dict[int, bool]:
        if not isinstance(contacts, list):
            raise ValueError(f"Microtech lieferte keine vollständige Ansprechpartnerliste an Anschrift {sub_number}.")
        flags = {}
        for contact in contacts:
            number = _inventory_number(contact.get("contactNumber")) if isinstance(contact, dict) else None
            if (
                number is None or number in flags
                or not isinstance(contact.get("isDefault"), bool)
                or _inventory_number(contact.get("addressSubNumber")) not in (None, sub_number)
                or _inventory_number(contact.get("addressNumber")) not in (None, address_number)
            ):
                raise ValueError(f"Unvollständige oder widersprüchliche Ansprechpartnerdaten an Anschrift {sub_number}.")
            flags[number] = contact["isDefault"]
        return flags

    @classmethod
    def verify_selected_contact(cls, customer: dict[str, Any], sub_number: int, contact_number: int) -> None:
        if cls.contact_default_changes(customer, sub_number, contact_number):
            raise ValueError(
                f"Microtech hat Ansprechpartner {contact_number} an Anschrift {sub_number} "
                "nicht eindeutig als Standard gesetzt."
            )

    @staticmethod
    def _clear_existing_default_contact_flags(
        *,
        client: MicrotechGraphQLClientService,
        address_number: int,
        customer: dict[str, Any],
        address_sub_number: int,
        selected_contact_number: int | None,
    ) -> None:
        """Clear every standard on the selected address before a subsequent selection."""
        for remote_address in customer.get("addresses") or []:
            if not isinstance(remote_address, dict):
                continue
            if _to_int(remote_address.get("addressSubNumber")) != address_sub_number:
                continue
            for contact in remote_address.get("contacts") or []:
                if not isinstance(contact, dict) or not contact.get("isDefault"):
                    continue
                contact_number = _to_int(contact.get("contactNumber"))
                if contact_number is None:
                    continue
                client.update_contact_person(
                    address_number,
                    address_sub_number,
                    contact_number,
                    {"isDefault": False},
                )

    @staticmethod
    def _clear_stale_address_identity(address: Address) -> None:
        """Discard an Anschrift/contact mapping that Microtech no longer knows."""
        fields = ("erp_combined_id", "erp_ans_id", "erp_ans_nr", "erp_asp_id", "erp_asp_nr")
        update_fields = [field for field in fields if getattr(address, field) is not None]
        if not update_fields:
            return
        for field in update_fields:
            setattr(address, field, None)
        address.save(update_fields=(*update_fields, "updated_at"))

    def _sync_new_customer_number_to_shopware(self, *, customer: Customer, erp_nr: str) -> bool:
        erp_nr = _to_str(erp_nr)
        if not erp_nr:
            raise ValueError("Resolved Microtech customer number is required for Shopware write-back.")
        customer_id = _to_str(customer.api_id)
        if not customer_id:
            raise ValueError(
                "Shopware customer update requires customer.api_id "
                f"for resolved Microtech customer number {erp_nr} (customer_id={customer.id})."
            )

        service = CustomerService()
        existing = service.get_by_customer_number(erp_nr)
        existing_data = (existing or {}).get("data", []) or []

        for item in existing_data:
            item_id = _to_str((item or {}).get("id"))
            if not item_id:
                item_id = _to_str(((item or {}).get("attributes") or {}).get("id"))
            if item_id and item_id != customer_id:
                raise ValueError(
                    f"Shopware customerNumber '{erp_nr}' is already used by customer '{item_id}'."
                )

        service.update_customer_number(customer_id=customer_id, customer_number=erp_nr)
        if customer.erp_nr != erp_nr:
            customer.erp_nr = erp_nr
            customer.save(update_fields=("erp_nr", "updated_at"))
        logger.info(
            "Shopware customer {} updated with new customerNumber {} (local customer_id={}).",
            customer_id,
            erp_nr,
            customer.id,
        )
        return True

    @staticmethod
    def _resolve_ustkat(country_code: str, vat_id: str, customer_group: str = "") -> int:
        """Compatibility helper for callers that previously used this method."""
        return CustomerWebshopMappingService.resolve_tax_category(
            billing_country_code=country_code,
            vat_id=vat_id,
            customer_group=customer_group,
        )

    @staticmethod
    def _coerce_tax_category(value: Any) -> int:
        """Return a GraphQL-compatible integer for ``CustomerInput.taxCategory``."""
        if isinstance(value, bool):
            raise ValueError("CustomerInput.taxCategory must be an integer, not a boolean.")
        if isinstance(value, int):
            return value
        try:
            return int(_to_str(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "CustomerInput.taxCategory must be configured as an integer value."
            ) from exc

    def _persist_anschrift_identity(
        self,
        *,
        erp_nr: str,
        address: Address,
        ans_id: int | None,
        ans_nr: int | None,
    ) -> None:
        update_fields: list[str] = []
        erp_nr_int = _to_int(erp_nr)
        if erp_nr_int is not None and address.erp_nr != erp_nr_int:
            address.erp_nr = erp_nr_int
            update_fields.append("erp_nr")
        if ans_id is not None and address.erp_ans_id != ans_id:
            address.erp_ans_id = ans_id
            update_fields.append("erp_ans_id")
        if ans_nr is not None and address.erp_ans_nr != ans_nr:
            address.erp_ans_nr = ans_nr
            update_fields.append("erp_ans_nr")
        if update_fields:
            address.save(update_fields=[*update_fields, "updated_at"])

    @staticmethod
    def _translate_salutation_to_de(value: Any) -> str:
        return CustomerWebshopMappingService.translate_salutation_to_de(value)

    @staticmethod
    def _looks_like_company(*, address: Address) -> bool:
        return CustomerWebshopMappingService.is_company_address(address=address)

    def _resolve_na1_for_anschrift(
        self,
        *,
        address: Address,
        na1_mode: str = "auto",
        na1_static_value: str = "",
    ) -> str:
        company_candidate = _to_str(address.name1)
        is_company = bool(
            self._looks_like_company(address=address)
            and not self._translate_salutation_to_de(company_candidate)
        )
        mode = _to_str(na1_mode).lower() or "auto"
        translated_salutation = self._translate_salutation_to_de(address.title or address.name1)

        if mode == "static":
            return _to_str(na1_static_value) or _to_str(address.title) or company_candidate
        if mode == "salutation_only":
            return translated_salutation or _to_str(address.title) or company_candidate
        if mode == "firma_or_salutation":
            if is_company:
                return "Firma"
            return translated_salutation or _to_str(address.title) or company_candidate

        return CustomerWebshopMappingService().get_postal_address_mapping(address=address)["name1"]

    def _persist_ansprechpartner_identity(
        self,
        *,
        address: Address,
        asp_id: int | None,
        asp_nr: int | None,
    ) -> None:
        update_fields: list[str] = []
        if asp_id is not None and address.erp_asp_id != asp_id:
            address.erp_asp_id = asp_id
            update_fields.append("erp_asp_id")
        if asp_nr is not None and address.erp_asp_nr != asp_nr:
            address.erp_asp_nr = asp_nr
            update_fields.append("erp_asp_nr")
        if update_fields:
            address.save(update_fields=[*update_fields, "updated_at"])


__all__ = ["CustomerUpsertMicrotechService", "UpsertResult"]
