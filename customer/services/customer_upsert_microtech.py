from __future__ import annotations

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

        ensure_customer_scope_email_targets_are_distinct_with_mode(
            customer=customer,
            shipping_address=shipping,
            billing_address=billing,
            same_address=self._same_address(shipping, billing),
        )
        shipping_sub_number = _to_int(shipping.erp_ans_nr)
        billing_sub_number = _to_int(billing.erp_ans_nr)
        shared_postal_record = self._same_address(shipping, billing)
        shipping_contact_number = _to_int(shipping.erp_asp_nr)
        billing_contact_number = _to_int(billing.erp_asp_nr)
        if shared_postal_record and shipping is not billing and shipping_contact_number != billing_contact_number:
            raise ValueError(
                "Liefer- und Rechnungsadresse zeigen auf dieselbe microtech-Anschrift, "
                "aber auf unterschiedliche Ansprechpartner. microtech kann dort nur einen "
                "Standard-Ansprechpartner führen. Bitte die Zuordnung prüfen."
            )

        input_data = self._build_customer_input(
            customer=customer,
            address=shipping,
            billing_address=billing,
            input_overrides=input_overrides,
        )
        is_new_customer = False
        existing_customer: dict[str, Any] = {}
        prior_address_numbers: set[int] | None = None
        try:
            result = client.request_customer(erp_nr)
            existing_customer = self._customer_from_result(result)
            prior_address_numbers = self._address_sub_numbers_from_customer(existing_customer)
        except GraphQLMicrotechError as exc:
            if not self._looks_like_not_found_error(str(exc)):
                raise
            is_new_customer = True
            prior_address_numbers = set()
            client.create_customer(erp_nr, input_data)
        else:
            if existing_customer.get("customerNumber"):
                client.update_customer(erp_nr, input_data)
            else:
                is_new_customer = True
                prior_address_numbers = set()
                client.create_customer(erp_nr, input_data)

        address_number = _to_int(erp_nr)
        if address_number is None:
            raise ValueError(f"Customer.erp_nr '{erp_nr}' is not a numeric Microtech address number.")

        # CustomerInput may create a postal address and its first contact.
        # Re-read before creating another postal record for the same address.
        current_customer = self._customer_from_result(client.request_customer(erp_nr))
        known_address_sub_numbers = self._address_sub_numbers_from_customer(current_customer)
        if known_address_sub_numbers is None:
            raise ValueError("Microtech lieferte nach dem Kunden-Upsert keine vollständige Anschriftenliste.")
        auto_postal = self._new_postal_address_for_shipping(
            customer=current_customer, prior_numbers=prior_address_numbers,
            customer_input=input_data,
        ) if shipping.erp_ans_nr is None and prior_address_numbers is not None else None
        auto_sub_number = _to_int(auto_postal.get("addressSubNumber")) if auto_postal else None
        auto_contacts = [
            contact for contact in (auto_postal or {}).get("contacts") or []
            if isinstance(contact, dict) and _to_int(contact.get("contactNumber")) is not None
        ]
        auto_contact_number = (
            _to_int(auto_contacts[0]["contactNumber"]) if len(auto_contacts) == 1 else None
        )
        shipping_ans_nr = self._upsert_postal_address_graphql(
            client=client,
            address_number=address_number,
            address=shipping,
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
        )
        billing_ans_nr = shipping_ans_nr
        if not self._same_address(shipping, billing):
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
            )

        current_customer = self._customer_from_result(client.request_customer(erp_nr))
        if not isinstance(current_customer.get("addresses"), list):
            raise ValueError("Microtech lieferte vor der Ansprechpartnerprüfung keine vollständige Anschriftenliste.")
        if (
            shipping_ans_nr == billing_ans_nr
            and _to_int(shipping.erp_asp_nr) is not None
            and _to_int(billing.erp_asp_nr) is not None
            and _to_int(shipping.erp_asp_nr) != _to_int(billing.erp_asp_nr)
        ):
            raise ValueError("Eine Microtech-Anschrift kann nur einen Standard-Ansprechpartner haben.")

        # A Vorgang is created with only the customer number.  Microtech then
        # resolves the contact from the address's default contact, so a manual
        # customer-merge assignment must replace any older default instead of
        # leaving the first contact active alongside the selected one.
        synced_contact_pairs = {
            (shipping_ans_nr, _to_int(shipping.erp_asp_nr)),
            (billing_ans_nr, _to_int(billing.erp_asp_nr)),
        }
        for address_sub_number, selected_contact_number in synced_contact_pairs:
            if selected_contact_number is None:
                continue
            remote_address = next(
                (address for address in current_customer["addresses"] if isinstance(address, dict)
                 and _to_int(address.get("addressSubNumber")) == address_sub_number),
                None,
            )
            selected_remote_contact = next(
                (contact for contact in (remote_address or {}).get("contacts") or []
                 if isinstance(contact, dict)
                 and _to_int(contact.get("contactNumber")) == selected_contact_number),
                None,
            )
            if selected_remote_contact is None:
                raise ValueError("Der ausgewählte Microtech-Ansprechpartner existiert nicht mehr.")
            self._clear_existing_default_contact_flags(
                client=client,
                address_number=address_number,
                customer=current_customer,
                address_sub_number=address_sub_number,
                selected_contact_number=selected_contact_number,
            )
            if not selected_remote_contact.get("isDefault"):
                client.update_contact_person(
                    address_number, address_sub_number, selected_contact_number,
                    {"isDefault": True},
                )

        verified_customer = self.set_default_address_pair(
            client=client,
            erp_nr=erp_nr,
            shipping_ans_nr=shipping_ans_nr,
            billing_ans_nr=billing_ans_nr,
            tax_category=input_data.get("taxCategory"),
        )
        for sub_number, contact_number in synced_contact_pairs:
            if contact_number is not None:
                self.verify_selected_contact(verified_customer, sub_number, contact_number)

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
        created_postal_record = False
        if address_sub_number is not None and (
            known_address_sub_numbers is None or address_sub_number in known_address_sub_numbers
        ):
            result = client.update_postal_address(address_number, address_sub_number, input_data)
        else:
            created_postal_record = True
            if address_sub_number is not None:
                logger.warning(
                    "Lokale AnsNr {} der Adresse {} ist nicht mehr in Microtech vorhanden; "
                    "neue Anschrift wird angelegt.",
                    address_sub_number,
                    address.pk,
                )
                self._clear_stale_address_identity(address)
            result = client.create_postal_address(address_number, input_data)

        postal_address = result.get("postalAddress") or {}
        resolved_sub_number = _to_int(postal_address.get("addressSubNumber"))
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
            create_if_unmapped=created_postal_record or preferred_address_sub_number is not None,
            preferred_contact_number=preferred_contact_number,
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
        is_default: bool = True,
        create_if_unmapped: bool = False,
        preferred_contact_number: int | None = None,
    ) -> None:
        # An explicitly mapped existing postal address without a selected
        # contact means "postal address only". Do not manufacture a person
        # from the Shopware address or replace a remote default contact.
        if address.erp_ans_nr is not None and address.erp_asp_nr is None and not create_if_unmapped:
            return
        input_data = self._build_contact_person_input(
            address=address,
            customer=customer,
            shipping_address=shipping_address,
            billing_address=billing_address,
            target_scope=target_scope,
        )
        input_data["isDefault"] = is_default
        contact_number = _to_int(address.erp_asp_nr)
        if contact_number is None:
            contact_number = preferred_contact_number
        if contact_number is not None:
            result = client.update_contact_person(address_number, address_sub_number, contact_number, input_data)
        else:
            result = client.create_contact_person(address_number, address_sub_number, input_data)
        contact = result.get("contactPerson") or {}
        resolved_contact_number = _to_int(contact.get("contactNumber"))
        self._persist_ansprechpartner_identity(
            address=address,
            asp_id=resolved_contact_number if resolved_contact_number is not None else address.erp_asp_id,
            asp_nr=resolved_contact_number if resolved_contact_number is not None else contact_number,
        )

    def _build_customer_input(
        self,
        *,
        customer: Customer,
        address: Address,
        billing_address: Address | None = None,
        input_overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if billing_address is None:
            raise ValueError(
                "CustomerInput requires a billing address. Tax category must never fall back to the shipping address."
            )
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
        return self._drop_blank(postal_input)

    def _build_contact_person_input(
        self,
        *,
        address: Address,
        customer: Customer | None = None,
        shipping_address: Address | None = None,
        billing_address: Address | None = None,
        target_scope: str = "",
    ) -> dict[str, Any]:
        first_name = address.first_name or ""
        last_name = address.last_name or ""
        if not first_name and not last_name:
            tokens = (address.name2 or address.name1).split(" ", 1)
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
        return self._drop_blank(contact_input)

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
                address.city.strip().casefold(),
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
    def _address_sub_numbers_from_customer(customer: dict[str, Any]) -> set[int] | None:
        addresses = customer.get("addresses") if isinstance(customer, dict) else None
        if not isinstance(addresses, list):
            return None
        return {
            sub_number
            for address in addresses
            if isinstance(address, dict)
            for sub_number in (_to_int(address.get("addressSubNumber")),)
            if sub_number is not None
        }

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
        # Explicit manual assignments are authoritative, even when two
        # Shopware address cards contain exactly the same postal text.
        shipping_number = _to_int(shipping.erp_ans_nr)
        billing_number = _to_int(billing.erp_ans_nr)
        if shipping_number is not None and billing_number is not None:
            return shipping_number == billing_number
        fields = (
            "name1",
            "name2",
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

    def _clear_existing_default_flags(
        self,
        *,
        client: MicrotechGraphQLClientService,
        address_number: int,
        customer: dict[str, Any],
    ) -> None:
        """Clear every legacy default flag before assigning the final pair."""
        defaults = {
            "shipping": {_to_int(customer.get("defaultShippingAddressNumber"))},
            "billing": {_to_int(customer.get("defaultBillingAddressNumber"))},
        }
        for address in customer.get("addresses") or []:
            if not isinstance(address, dict):
                continue
            sub_number = _to_int(address.get("addressSubNumber"))
            if sub_number is None:
                continue
            if address.get("isDefaultShipping"):
                defaults["shipping"].add(sub_number)
            if address.get("isDefaultBilling"):
                defaults["billing"].add(sub_number)

        for role, numbers in defaults.items():
            field = "isDefaultShipping" if role == "shipping" else "isDefaultBilling"
            for sub_number in sorted(number for number in numbers if number is not None):
                client.update_postal_address(address_number, sub_number, {field: False})

    @classmethod
    def set_default_address_pair(
        cls, *, client: MicrotechGraphQLClientService, erp_nr: str,
        shipping_ans_nr: int, billing_ans_nr: int, tax_category: int | None = None,
    ) -> dict[str, Any]:
        """Write both postal defaults, reconcile all role flags and read back."""
        payload = {
            "defaultShippingAddressNumber": shipping_ans_nr,
            "defaultBillingAddressNumber": billing_ans_nr,
        }
        if tax_category is not None:
            payload["taxCategory"] = tax_category
        client.update_customer(erp_nr, payload)
        snapshot = cls._customer_from_result(client.request_customer(erp_nr))
        addresses = snapshot.get("addresses")
        if not isinstance(addresses, list):
            raise ValueError("Microtech lieferte keine vollständige Anschriftenliste zur Standardprüfung.")
        present = cls._address_sub_numbers_from_customer(snapshot) or set()
        if not {shipping_ans_nr, billing_ans_nr} <= present:
            raise ValueError("Eine ausgewählte Standardanschrift fehlt nach dem Microtech-Upsert.")
        for address in addresses:
            if not isinstance(address, dict):
                continue
            sub_number = _to_int(address.get("addressSubNumber"))
            if sub_number is None:
                continue
            wanted = {
                "isDefaultShipping": sub_number == shipping_ans_nr,
                "isDefaultBilling": sub_number == billing_ans_nr,
            }
            if any(bool(address.get(field)) != value for field, value in wanted.items()):
                client.update_postal_address(int(erp_nr), sub_number, wanted)

        verified = cls._customer_from_result(client.request_customer(erp_nr))
        if (
            _to_int(verified.get("defaultShippingAddressNumber")) != shipping_ans_nr
            or _to_int(verified.get("defaultBillingAddressNumber")) != billing_ans_nr
        ):
            raise ValueError("Microtech hat die beiden Standardanschriften nicht übernommen.")
        verified_addresses = verified.get("addresses")
        if not isinstance(verified_addresses, list):
            raise ValueError("Microtech lieferte keine Anschriften zur Abschlussprüfung.")
        for field, expected in (
            ("isDefaultShipping", shipping_ans_nr),
            ("isDefaultBilling", billing_ans_nr),
        ):
            flagged = [
                _to_int(address.get("addressSubNumber"))
                for address in verified_addresses if isinstance(address, dict) and address.get(field)
            ]
            if flagged != [expected]:
                raise ValueError(f"Microtech hat {field} nicht eindeutig auf AnsNr {expected} gesetzt.")
        return verified

    @staticmethod
    def verify_selected_contact(customer: dict[str, Any], sub_number: int, contact_number: int) -> None:
        address = next(
            (item for item in customer.get("addresses") or []
             if isinstance(item, dict) and _to_int(item.get("addressSubNumber")) == sub_number),
            None,
        )
        if address is None:
            raise ValueError(f"Microtech-Anschrift {sub_number} fehlt bei der Ansprechpartnerprüfung.")
        flagged = [
            _to_int(contact.get("contactNumber"))
            for contact in address.get("contacts") or []
            if isinstance(contact, dict) and contact.get("isDefault")
        ]
        if flagged != [contact_number]:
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
        """Ensure a selected contact is the only default for its address."""
        for remote_address in customer.get("addresses") or []:
            if not isinstance(remote_address, dict):
                continue
            if _to_int(remote_address.get("addressSubNumber")) != address_sub_number:
                continue
            for contact in remote_address.get("contacts") or []:
                if not isinstance(contact, dict) or not contact.get("isDefault"):
                    continue
                contact_number = _to_int(contact.get("contactNumber"))
                if contact_number is None or contact_number == selected_contact_number:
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
