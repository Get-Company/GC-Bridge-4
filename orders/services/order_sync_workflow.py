from __future__ import annotations

import logging
from typing import Any

from customer.models import Address
from customer.services.customer_upsert_microtech import (
    CustomerUpsertMicrotechService,
    _to_int,
    is_new_bridge_customer_number,
)
from core.services import BaseService
from microtech.models import MicrotechGraphQLJob
from microtech.services import MicrotechJobSentinelService
from microtech.services.graphql_client import MicrotechGraphQLClientService
from orders.models import MicrotechOrderSyncWorkflow, Order
from microtech.rule_engine.dispatch import resolve_order_rule_with_mode
from orders.services.order_upsert_microtech import OrderUpsertMicrotechService

CONTINUATION_NAME = "microtech_order_sync_advance"

logger = logging.getLogger(__name__)

# Fehlermeldungs-Fragmente, die einen Probe-Fehlschlag als fachliches
# "nicht gefunden" (Branch) statt als technischen Fehler kennzeichnen.
NOT_FOUND_FRAGMENTS = ("nicht gefunden", "not found", "wurde nicht gefunden")
MAX_CONTACT_REPAIRS = 20


class OrderSyncWorkflowService(BaseService):
    """Verwaltet den schrittweisen Ablauf der Microtech-Auftrags- und Kundensynchronisierung."""

    model = MicrotechOrderSyncWorkflow

    STEP_ORDER = (
        "write_customer",
        "writeback_adrnr",
        "shipping_address",
        "clear_default_shipping_contact",
        "shipping_contact",
        "billing_address",
        "clear_default_billing_contact",
        "billing_contact",
        "clear_default_shipping_address",
        "clear_default_billing_address",
        "set_default_addresses",
        "clear_shipping_billing_default",
        "set_billing_postal_default",
        "probe_vorgang",
        "verify_default_addresses",
        "repair_default_contacts",
        "verify_repaired_contacts",
        "write_vorgang",
        "verify_vorgang_prices",
    )

    def _completed_steps(self, workflow: MicrotechOrderSyncWorkflow) -> set[str]:
        """Gibt die Menge aller bereits abgeschlossenen Step-Keys zurück."""
        return {
            str(entry.get("step"))
            for entry in (workflow.step_log or [])
            if entry.get("status") == "completed"
        }

    def _is_step_applicable(self, workflow: MicrotechOrderSyncWorkflow, step: str) -> bool:
        """Prüft anhand des Workflow-Zustands, ob ein Step ausgeführt werden soll."""
        state = workflow.state or {}
        if step in (
            "shipping_contact", "billing_contact",
            "clear_default_shipping_contact", "clear_default_billing_contact",
        ):
            role = "shipping" if "shipping" in step else "billing"
            shipping, billing = self._resolve_addresses(workflow.order)
            address = shipping if role == "shipping" else billing
            if state.get(f"{role}_contact_required") is False:
                return False
            if (address.erp_ans_nr is not None and address.erp_asp_nr is None
                    and not address.first_name and not address.last_name):
                # A mapped postal address without a Shopware person carries no
                # instruction to replace the existing microtech contact.
                return False
        if step == "billing_address":
            return not bool(state.get("billing_same_as_shipping"))
        if step in ("billing_contact", "clear_default_billing_contact"):
            # Older persisted workflows only know the address flag.  A new
            # workflow separates postal-address and contact identities, so two
            # different contacts can share one Microtech Anschrift.
            same_contact = state.get("billing_contact_same_as_shipping")
            if same_contact is None:
                same_contact = state.get("billing_same_as_shipping")
            if same_contact:
                return False
        if step in ("clear_default_shipping_contact", "clear_default_billing_contact"):
            role = "shipping" if step == "clear_default_shipping_contact" else "billing"
            return bool(self._pending_default_contact_clear_refs(workflow, role=role))
        if step == "repair_default_contacts":
            return bool(state.get("pending_contact_repairs"))
        if step == "verify_repaired_contacts":
            return bool(state.get("contact_repair_required"))
        if step == "writeback_adrnr":
            # Die GraphQL-Resolution liefert für einen Shopware-Neukunden die
            # echte Microtech-Adressnummer zurück. Diese muss vor der
            # Vorgangsanlage nach Shopware geschrieben werden.
            return bool(state.get("is_new_customer"))
        if step == "probe_vorgang":
            if state.get("force_vorgang_probe"):
                return True
            return not bool(state.get("beleg_nr") or state.get("erp_order_id") or workflow.order.erp_order_id)
        if step == "clear_default_shipping_address":
            return bool(self._pending_default_clear_nrs(workflow, role="shipping"))
        if step == "clear_default_billing_address":
            return bool(self._pending_default_clear_nrs(workflow, role="billing"))
        if step in ("clear_shipping_billing_default", "set_billing_postal_default"):
            shipping_ans_nr, billing_ans_nr = self._target_default_ans_nrs(workflow)
            return shipping_ans_nr is not None and billing_ans_nr is not None and shipping_ans_nr != billing_ans_nr
        return True

    @staticmethod
    def _is_provisional_customer_number(customer_number: object) -> bool:
        """Return whether the Bridge number needs a Microtech AdrNr allocation."""
        return is_new_bridge_customer_number(customer_number)

    def next_step(self, workflow: MicrotechOrderSyncWorkflow) -> str | None:
        """Liefert den nächsten ausstehenden und anwendbaren Step-Key, oder None wenn fertig."""
        done = self._completed_steps(workflow)
        for step in self.STEP_ORDER:
            if step in done:
                continue
            if self._is_step_applicable(workflow, step):
                return step
        return None

    def _resolve_addresses(self, order) -> tuple[Address, Address]:
        """Ermittelt Liefer- und Rechnungsadresse aus den Order-eigenen FKs."""
        # Order trägt shipping_address/billing_address selbst (orders/tests.py:56).
        shipping = order.shipping_address or CustomerUpsertMicrotechService._unique_default_address(
            order.customer, "is_shipping"
        )
        if shipping is None:
            raise ValueError("Order hat keine Lieferadresse zum Synchronisieren.")
        billing = order.billing_address
        if billing is None:
            raise ValueError("Order hat keine Rechnungsadresse zum Synchronisieren.")
        return shipping, billing

    def _address_mappings(self, workflow: MicrotechOrderSyncWorkflow) -> dict[str, dict]:
        shipping, billing = self._resolve_addresses(workflow.order)
        # Both order FKs may point to the same Address while Django keeps two
        # separate, differently aged relation objects in its cache. Read the
        # mapping once from the database so the job snapshot is consistent.
        addresses = Address.objects.in_bulk((shipping.pk, billing.pk))
        return {
            role: {"address_id": address.pk,
                   "ans_nr": _to_int(addresses[address.pk].erp_ans_nr),
                   "asp_nr": _to_int(addresses[address.pk].erp_asp_nr)}
            for role, address in (("shipping", shipping), ("billing", billing))
        }

    def _assert_address_mappings_current(self, workflow, *, job=None) -> None:
        """Never let a paused workflow restore a mapping corrected by an operator."""
        mappings = self._address_mappings(workflow)
        previous = (job.context or {}).get("address_mappings") if job else None
        verified = (workflow.state or {}).get("verified_contact_mappings")
        if (previous is not None and previous != mappings) or (verified is not None and verified != mappings):
            raise ValueError(
                "Die Adresszuordnung wurde seit dem Start dieses Microtech-Schritts geändert. "
                "Die aktuelle Zuordnung bleibt erhalten. Bitte den alten Sync abbrechen "
                "und mit der aktuellen Zuordnung neu starten."
            )
        selected_contacts = (workflow.state or {}).get("selected_contact_numbers") or {}
        for role, expected_contact in selected_contacts.items():
            if role not in ("shipping", "billing"):
                continue
            current_contact = self._contact_number_from_mappings(
                mappings, workflow.state or {}, role=role,
            )
            if current_contact != _to_int(expected_contact):
                raise ValueError(
                    "Der ausgewählte Ansprechpartner wurde seit dem Start dieses "
                    "Microtech-Ablaufs geändert. Bitte den alten Sync abbrechen "
                    "und mit der aktuellen Zuordnung neu starten."
                )
        for role, mapping in mappings.items():
            remembered = _to_int((workflow.state or {}).get(f"{role}_ans_nr"))
            if remembered is not None and mapping["ans_nr"] is not None and remembered != mapping["ans_nr"]:
                raise ValueError(
                    "Die aktuelle Adresszuordnung weicht vom gespeicherten Sync-Ablauf ab. "
                    "Sie wird nicht überschrieben. Bitte den alten Sync abbrechen und neu starten."
                )
        shipping, billing = self._resolve_addresses(workflow.order)
        ship, bill = mappings["shipping"], mappings["billing"]
        if (
            ship["address_id"] != bill["address_id"]
            and ship["ans_nr"] is not None
            and ship["ans_nr"] == bill["ans_nr"]
            and (
                any(
                    str(getattr(shipping, field, "") or "").strip().casefold()
                    != str(getattr(billing, field, "") or "").strip().casefold()
                    for field in ("street", "postal_code", "city", "country_code")
                )
                or (
                    ship["asp_nr"] is not None and ship["asp_nr"] == bill["asp_nr"]
                    and not self._same_address(shipping, billing)
                )
            )
        ):
            raise ValueError(
                "Unterschiedliche Liefer- und Rechnungsanschriften verweisen auf dieselbe "
                "Microtech-Anschrift. Bitte zuerst die Zuordnung korrigieren."
            )

    @staticmethod
    def _same_address(shipping: Address, billing: Address) -> bool:
        """Use the same normalized postal and person fields as the synchronous export."""
        return CustomerUpsertMicrotechService._same_address(shipping, billing)

    def _validate_shared_targets(self, shipping: Address, billing: Address) -> bool:
        # A Vorgang cannot represent two different defaults for one AnsNr.
        # Detect conflicting selections before starting the customer mutation.
        ship_nr, bill_nr = _to_int(shipping.erp_ans_nr), _to_int(billing.erp_ans_nr)
        same_address = self._same_address(shipping, billing)
        if ship_nr is not None and ship_nr == bill_nr and not same_address:
            raise ValueError("Unterschiedliche Anschriften dürfen nicht dieselbe Microtech-Anschrift verwenden.")
        ship_asp, bill_asp = _to_int(shipping.erp_asp_nr), _to_int(billing.erp_asp_nr)
        if same_address and ship_asp is not None and bill_asp is not None and ship_asp != bill_asp:
            raise ValueError(
                "Pro Microtech-Anschrift ist nur ein Standard-Ansprechpartner möglich. "
                "Bitte die Zuordnung für Lieferung und Rechnung prüfen."
            )
        return same_address

    def _target_default_ans_nrs(self, workflow: MicrotechOrderSyncWorkflow) -> tuple[int | None, int | None]:
        """Liefert die Ziel-AnsNr für Standard-Liefer- und Rechnungsanschrift."""
        shipping, billing = self._resolve_addresses(workflow.order)
        state = workflow.state or {}
        shipping_ans_nr = _to_int(state.get("shipping_ans_nr"))
        if shipping_ans_nr is None:
            shipping_ans_nr = _to_int(shipping.erp_ans_nr)
        billing_ans_nr = _to_int(state.get("billing_ans_nr"))
        if billing_ans_nr is None:
            billing_ans_nr = _to_int(billing.erp_ans_nr)
        if billing_ans_nr is None:
            billing_ans_nr = shipping_ans_nr
        return shipping_ans_nr, billing_ans_nr

    @staticmethod
    def _remember_existing_default_ans_nrs(state: dict[str, Any], customer: dict[str, Any]) -> None:
        """Remember every existing default flag for deterministic cleanup."""
        shipping_numbers = {_to_int(customer.get("defaultShippingAddressNumber"))}
        billing_numbers = {_to_int(customer.get("defaultBillingAddressNumber"))}
        flagged_shipping: set[int] = set()
        flagged_billing: set[int] = set()

        for address in customer.get("addresses") or []:
            if not isinstance(address, dict):
                continue
            ans_nr = _to_int(address.get("addressSubNumber"))
            if ans_nr is None:
                continue
            if address.get("isDefaultShipping"):
                shipping_numbers.add(ans_nr)
                flagged_shipping.add(ans_nr)
            if address.get("isDefaultBilling"):
                billing_numbers.add(ans_nr)
                flagged_billing.add(ans_nr)

        shipping_numbers.discard(None)
        billing_numbers.discard(None)
        if shipping_numbers:
            values = sorted(shipping_numbers)
            state["existing_default_shipping_ans_nrs"] = values
            # Kept for already-created workflows and admin displays.
            state["existing_default_shipping_ans_nr"] = min(flagged_shipping) if flagged_shipping else values[0]
        if billing_numbers:
            values = sorted(billing_numbers)
            state["existing_default_billing_ans_nrs"] = values
            # Kept for already-created workflows and admin displays.
            state["existing_default_billing_ans_nr"] = min(flagged_billing) if flagged_billing else values[0]

    @staticmethod
    def _remember_remote_address_sub_numbers(state: dict[str, Any], customer: dict[str, Any]) -> None:
        """Store the authoritative address inventory returned by Microtech."""
        addresses = customer.get("addresses")
        if not isinstance(addresses, list):
            return
        state["remote_address_inventory_known"] = True
        state["remote_address_sub_numbers"] = sorted(
            {
                sub_number
                for address in addresses
                if isinstance(address, dict)
                for sub_number in (_to_int(address.get("addressSubNumber")),)
                if sub_number is not None
            }
        )

    @staticmethod
    def _single_remote_address_sub_number(customer: dict[str, Any]) -> int | None:
        """Return the sole address created implicitly by a new customer upsert.

        ``upsertCustomer`` creates an initial Microtech Anschrift from the
        postal fields in ``CustomerInput``.  It is safe to reuse that
        Anschrift only when the response contains exactly one address.  A
        missing or ambiguous response deliberately falls back to the explicit
        postal-address creation path.
        """
        addresses = customer.get("addresses") if isinstance(customer, dict) else None
        if not isinstance(addresses, list) or len(addresses) != 1:
            return None
        address = addresses[0]
        if not isinstance(address, dict):
            return None
        return _to_int(address.get("addressSubNumber"))

    def _adopt_implicit_customer_address(
        self,
        *,
        workflow: MicrotechOrderSyncWorkflow,
        state: dict[str, Any],
        customer: dict[str, Any],
        customer_input: dict[str, Any],
    ) -> None:
        """Reuse the one address created by ``upsertCustomer`` for shipping/billing.

        A new customer may already have one Anschrift because the customer
        mutation contains the address data.  Persisting that returned AnsNr
        lets the following shipping step update it with the specialised
        PostalAddressInput (and its rules) instead of creating a duplicate.
        """
        if state.get("is_new_customer"):
            sub_number = self._single_remote_address_sub_number(customer)
        else:
            # An unmapped existing customer can also receive an implicit new
            # record. Only reuse a unique, complete match to this request.
            required = ("street", "zipCode", "city", "name2")
            if not all(customer_input.get(field) for field in required):
                return
            matches = [
                postal for postal in customer.get("addresses") or []
                if isinstance(postal, dict) and all(
                    str(postal.get(field) or "").strip().casefold() == str(customer_input[field]).strip().casefold()
                    for field in (*required, "name1", "country") if customer_input.get(field)
                )
            ]
            if len(matches) > 1:
                raise ValueError("Mehrere passende Microtech-Anschriften. Bitte eine AnsNr im Kundenmerge auswählen.")
            sub_number = _to_int(matches[0].get("addressSubNumber")) if matches else None
        if sub_number is None:
            return

        shipping, billing = self._resolve_addresses(workflow.order)
        if not state.get("is_new_customer") and shipping.erp_ans_nr is not None:
            return
        state["shipping_ans_nr"] = sub_number
        if state.get("billing_same_as_shipping"):
            state["billing_ans_nr"] = sub_number
        self._persist_address_sub_number(
            workflow=workflow,
            address=shipping,
            sub_number=sub_number,
            result={
                "customer": customer,
                "postalAddress": {"addressNumber": state.get("address_number")},
            },
        )
        if state.get("billing_same_as_shipping") and billing.pk != shipping.pk:
            self._persist_address_sub_number(
                workflow=workflow,
                address=billing,
                sub_number=sub_number,
                result={
                    "customer": customer,
                    "postalAddress": {"addressNumber": state.get("address_number")},
                },
            )

        contact_number = self._matching_remote_contact_number(
            customer=customer,
            address_sub_number=sub_number,
            address=shipping,
        )
        if contact_number is None:
            return

        # ``upsertCustomer`` can create a first contact together with its
        # implicit address.  Reuse it when it is the same person rather than
        # creating it again in the following shipping-contact step.
        if shipping.erp_asp_nr is None:
            state["shipping_auto_contact_nr"] = contact_number
        elif shipping.erp_asp_nr != contact_number:
            raise ValueError("Die implizite Kontaktzuordnung widerspricht dem ausgewählten Ansprechpartner.")
        self._persist_contact_number(address=shipping, contact_number=contact_number)
        if state.get("billing_contact_same_as_shipping") and billing.pk != shipping.pk:
            self._persist_contact_number(address=billing, contact_number=contact_number)

    @staticmethod
    def _matching_remote_contact_number(
        *,
        customer: dict[str, Any],
        address_sub_number: int,
        address: Address,
    ) -> int | None:
        """Find an implicitly created remote contact with the local identity."""
        expected = CustomerUpsertMicrotechService()._build_contact_person_input(address=address)
        contacts = [
            contact
            for postal in customer.get("addresses") or []
            if isinstance(postal, dict) and _to_int(postal.get("addressSubNumber")) == address_sub_number
            for contact in postal.get("contacts") or []
            if isinstance(contact, dict)
        ]
        number = CustomerUpsertMicrotechService.match_contact_number(contacts, expected)
        if number is not None or len(contacts) != 1:
            return number
        # A sole implicitly created contact can inherit the customer's email.
        # Keep the existing fallback only for matching full name and phone.
        contact = contacts[0]
        if all(
            expected.get(key)
            and str(expected[key]).strip().casefold() == str(contact.get(key) or "").strip().casefold()
            for key in ("firstName", "lastName")
        ) and (not expected.get("phone") or expected["phone"] == contact.get("phone")):
            return _to_int(contact.get("contactNumber"))
        return None

    def _prepare_postal_contact(
        self, workflow: MicrotechOrderSyncWorkflow, state: dict[str, Any], *,
        role: str, sub_number: int, postal: dict[str, Any],
    ) -> None:
        """Use the latest postal mutation, which may have created a contact."""
        shipping, billing = self._resolve_addresses(workflow.order)
        address = shipping if role == "shipping" else billing
        service = self._build_customer_service()
        data = service._build_contact_person_input(
            address=address, customer=workflow.order.customer, shipping_address=shipping,
            billing_address=billing, target_scope=f"{role}_contact",
        )
        selected = self._target_contact_number(workflow, role=role)
        state[f"{role}_contact_required"] = selected is not None or service.has_contact_name(data)
        contacts = postal.get("contacts")
        if not isinstance(contacts, list):
            return
        if selected is not None and not any(
            _to_int(item.get("contactNumber")) == selected for item in contacts if isinstance(item, dict)
        ):
            raise ValueError(f"Ansprechpartner {selected} fehlt an Microtech-Anschrift {sub_number}. Zuordnung prüfen.")
        if selected is None and state[f"{role}_contact_required"]:
            selected = service.match_contact_number(contacts, data)
            if selected is not None:
                state[f"{role}_auto_contact_nr"] = selected
        if selected is not None and state.get(f"{role}_auto_contact_nr") == selected:
            # Only fill an automatically matched person's details after the
            # latest postal read confirms that this is still the same person.
            candidate = [item for item in contacts if _to_int(item.get("contactNumber")) == selected]
            if service.match_contact_number(candidate, data) != selected:
                state.pop(f"{role}_auto_contact_nr", None)
        if role == "shipping" and state.get("billing_contact_same_as_shipping"):
            state["billing_contact_required"] = state["shipping_contact_required"]
        if selected is not None:
            self._persist_contact_number(address=address, contact_number=selected)
            selected_numbers = dict(state.get("selected_contact_numbers") or {})
            selected_numbers[role] = selected
            state["selected_contact_numbers"] = selected_numbers
        if all(isinstance(item, dict) and "isDefault" in item for item in contacts):
            # A freshly read postal record supersedes a previous cleanup queue.
            state.pop(f"pending_default_{role}_clear_contacts", None)
            others = [
                ref for ref in state.get("remote_default_contacts", [])
                if ref["address_sub_number"] != sub_number
            ]
            self._remember_remote_default_contacts(state, {"addresses": [postal]})
            state["remote_default_contacts"].extend(others)

    @staticmethod
    def _default_numbers_from_state(state: dict[str, Any], *, role: str) -> list[int]:
        plural_key = f"existing_default_{role}_ans_nrs"
        singular_key = f"existing_default_{role}_ans_nr"
        raw_values = state.get(plural_key)
        if not isinstance(raw_values, list):
            raw_values = [state.get(singular_key)]
        return sorted({number for value in raw_values if (number := _to_int(value)) is not None})

    def _pending_default_clear_nrs(self, workflow: MicrotechOrderSyncWorkflow, *, role: str) -> list[int]:
        state = workflow.state or {}
        queue_key = f"pending_default_{role}_clear_ans_nrs"
        queued = state.get(queue_key)
        if isinstance(queued, list):
            return sorted({number for value in queued if (number := _to_int(value)) is not None})

        shipping_ans_nr, billing_ans_nr = self._target_default_ans_nrs(workflow)
        target = shipping_ans_nr if role == "shipping" else billing_ans_nr
        return [
            number
            for number in self._default_numbers_from_state(state, role=role)
            if number != target
        ]

    @staticmethod
    def _remember_remote_default_contacts(state: dict[str, Any], customer: dict[str, Any]) -> None:
        """Remember all active flags, including that of the selected person."""
        defaults: list[dict[str, int]] = []
        for address in customer.get("addresses") or []:
            if not isinstance(address, dict):
                continue
            address_sub_number = _to_int(address.get("addressSubNumber"))
            if address_sub_number is None:
                continue
            for contact in address.get("contacts") or []:
                if not isinstance(contact, dict) or not contact.get("isDefault"):
                    continue
                contact_number = _to_int(contact.get("contactNumber"))
                if contact_number is not None:
                    defaults.append(
                        {
                            "address_sub_number": address_sub_number,
                            "contact_number": contact_number,
                        }
                    )
        state["remote_default_contacts"] = defaults

    @staticmethod
    def _contact_number_from_mappings(
        mappings: dict[str, dict], state: dict[str, Any], *, role: str,
    ) -> int | None:
        contact_number = _to_int(mappings[role]["asp_nr"])
        if contact_number is not None:
            return contact_number
        same_contact = state.get("billing_contact_same_as_shipping")
        if same_contact is None:
            same_contact = state.get("billing_same_as_shipping")
        if same_contact:
            other_role = "billing" if role == "shipping" else "shipping"
            return _to_int(mappings[other_role]["asp_nr"])
        return None

    def _target_contact_number(self, workflow: MicrotechOrderSyncWorkflow, *, role: str) -> int | None:
        """Return the contact chosen for one order role, including shared pairs."""
        # Relation objects on a long-running workflow can predate an operator's
        # mapping change. The database row is authoritative for the next job.
        return self._contact_number_from_mappings(
            self._address_mappings(workflow), workflow.state or {}, role=role,
        )

    def _assert_selected_contacts_resolved(self, workflow: MicrotechOrderSyncWorkflow) -> None:
        """Never submit a Vorgang when one address has no selected contact."""
        mappings = self._address_mappings(workflow)
        state = workflow.state or {}
        address_numbers = self._target_default_ans_nrs(workflow)
        selected_by_address: dict[int, int] = {}
        for role, address_sub_number in zip(("shipping", "billing"), address_numbers):
            contact_number = self._contact_number_from_mappings(mappings, state, role=role)
            if contact_number is None and address_sub_number is not None and state.get(f"{role}_contact_required") is False:
                continue
            if address_sub_number is None or contact_number is None:
                label = "Lieferanschrift" if role == "shipping" else "Rechnungsanschrift"
                raise ValueError(
                    f"Für die {label} ist keine vollständige Microtech-AnsNr/AnspNr-Zuordnung "
                    "gespeichert. Der Vorgang wird nicht angelegt."
                )
            previous = selected_by_address.setdefault(address_sub_number, contact_number)
            if previous != contact_number:
                raise ValueError(
                    "Liefer- und Rechnungsanschrift verwenden dieselbe Microtech-Anschrift "
                    "mit verschiedenen Ansprechpartnern."
                )

    def _contact_repairs_for_snapshot(
        self, workflow: MicrotechOrderSyncWorkflow, customer: dict[str, Any],
        expected_address_numbers: tuple[int | None, int | None],
    ) -> list[dict[str, int | bool]]:
        """Plan bounded, idempotent flag updates from a fresh customer read."""
        state = workflow.state or {}
        mappings = self._address_mappings(workflow)
        expected_contacts: dict[int, int] = {}
        for role, address_sub_number in zip(("shipping", "billing"), expected_address_numbers):
            contact_number = self._contact_number_from_mappings(mappings, state, role=role)
            if contact_number is None and address_sub_number is not None and state.get(f"{role}_contact_required") is False:
                continue
            if contact_number is None:
                label = "Lieferanschrift" if role == "shipping" else "Rechnungsanschrift"
                raise ValueError(
                    f"Für die {label} ist keine ausgewählte Microtech-AnspNr gespeichert. "
                    "Der Vorgang wird nicht angelegt."
                )
            previous = expected_contacts.setdefault(address_sub_number, contact_number)
            if previous != contact_number:
                raise ValueError(
                    "Liefer- und Rechnungsanschrift verwenden dieselbe Microtech-Anschrift "
                    "mit verschiedenen Ansprechpartnern."
                )

        repairs: list[dict[str, int | bool]] = []
        for address_sub_number, selected_contact in sorted(expected_contacts.items()):
            changes = CustomerUpsertMicrotechService.contact_default_changes(
                customer, address_sub_number, selected_contact,
            )
            # Preserve the queue format of already persisted workflows.
            repairs.extend({
                "address_sub_number": change["addressSubNumber"],
                "contact_number": change["contactNumber"],
                "is_default": change["input"]["isDefault"],
            } for change in changes)
        if len(repairs) > MAX_CONTACT_REPAIRS:
            raise ValueError("Zu viele widersprüchliche Standard-Ansprechpartner für eine sichere Korrektur.")
        return repairs

    def _target_contact_address_sub_number(
        self,
        workflow: MicrotechOrderSyncWorkflow,
        *,
        role: str,
    ) -> int | None:
        shipping, billing = self._resolve_addresses(workflow.order)
        address = shipping if role == "shipping" else billing
        state = workflow.state or {}
        key = "shipping_ans_nr" if role == "shipping" else "billing_ans_nr"
        return _to_int(state.get(key)) if _to_int(state.get(key)) is not None else _to_int(address.erp_ans_nr)

    def _pending_default_contact_clear_refs(
        self,
        workflow: MicrotechOrderSyncWorkflow,
        *,
        role: str,
    ) -> list[dict[str, int]]:
        """Explicit selection requires clearing *all* flags on this address first."""
        state = workflow.state or {}
        queue_key = f"pending_default_{role}_clear_contacts"
        address_sub_number = self._target_contact_address_sub_number(workflow, role=role)
        if address_sub_number is None:
            return []
        # An empty saved queue means cleanup completed. Never repopulate it
        # from the earlier customer snapshot while advancing a running job.
        queued = state.get(queue_key)
        if not isinstance(queued, list):
            queued = state.get("remote_default_contacts") or []
        return [
            {"address_sub_number": address_sub_number, "contact_number": contact_number}
            for item in queued
            if isinstance(item, dict) and _to_int(item.get("address_sub_number")) == address_sub_number
            if (contact_number := _to_int(item.get("contact_number"))) is not None
        ]

    @staticmethod
    def _beleg_nr_from_vorgang_result(result: dict[str, Any] | None) -> str:
        """Liest die Microtech-BelegNr aus Polling- und Webhook-Payloads."""
        from customer.services.customer_upsert_microtech import _to_str

        def extract(node: Any) -> str:
            if not isinstance(node, dict):
                return ""
            vorgang = node.get("vorgang")
            if isinstance(vorgang, dict):
                beleg = _to_str(vorgang.get("belegNr"))
                if beleg:
                    return beleg
            return _to_str(node.get("belegNr") or node.get("BelegNr"))

        root = result if isinstance(result, dict) else {}
        data = root.get("data") if isinstance(root.get("data"), dict) else {}
        for container in (root, data):
            for key in ("", "vorgangJob", "requestVorgang", "createVorgang", "updateVorgang"):
                node = container if not key else container.get(key)
                beleg = extract(node)
                if beleg:
                    return beleg
            for record in (container.get("records") or container.get("vorgaenge") or []):
                beleg = extract(record)
                if beleg:
                    return beleg
        return ""

    @staticmethod
    def _vorgang_id_from_vorgang_result(result: dict[str, Any] | None) -> str:
        """Liest die unveränderliche Vorgangs-ID aus der Vorgangsbezeichnung."""
        from customer.services.customer_upsert_microtech import _to_str

        def extract(node: Any) -> str:
            if not isinstance(node, dict):
                return ""
            vorgang = node.get("vorgang")
            if isinstance(vorgang, dict):
                value = _to_str(vorgang.get("description") or vorgang.get("Bez"))
                if value:
                    return value
            return _to_str(node.get("Bez") or node.get("description"))

        root = result if isinstance(result, dict) else {}
        data = root.get("data") if isinstance(root.get("data"), dict) else {}
        for container in (root, data):
            for key in ("", "vorgangJob", "requestVorgang", "createVorgang", "updateVorgang"):
                node = container if not key else container.get(key)
                vorgang_id = extract(node)
                if vorgang_id:
                    return vorgang_id
            for record in (container.get("records") or container.get("vorgaenge") or []):
                vorgang_id = extract(record)
                if vorgang_id:
                    return vorgang_id
        return ""

    @staticmethod
    def _vorgangsart_from_vorgang_result(result: dict[str, Any] | None) -> object:
        """Read ``VorgangArt`` from both GraphQL and dataset-record payloads."""

        def extract(node: Any) -> object:
            if not isinstance(node, dict):
                return None
            vorgang = node.get("vorgang")
            if isinstance(vorgang, dict) and vorgang.get("vorgangArt") not in (None, ""):
                return vorgang.get("vorgangArt")
            for key in ("VorgangArt", "vorgangArt"):
                if node.get(key) not in (None, ""):
                    return node.get(key)
            return None

        root = result if isinstance(result, dict) else {}
        data = root.get("data") if isinstance(root.get("data"), dict) else {}
        for container in (root, data):
            for key in ("", "vorgangJob", "requestVorgang", "createVorgang", "updateVorgang"):
                value = extract(container if not key else container.get(key))
                if value is not None:
                    return value
            for record in (container.get("records") or container.get("vorgaenge") or []):
                value = extract(record)
                if value is not None:
                    return value
        return None

    def _build_customer_service(self) -> CustomerUpsertMicrotechService:
        """Erzeugt den bestehenden Customer-Upsert-Service für Payload-Builder-Reuse."""
        return CustomerUpsertMicrotechService()

    def _initial_workflow_state(self, order) -> dict[str, Any]:
        if order.customer is None:
            raise ValueError("Order hat keinen Kunden zum Synchronisieren.")

        shipping, billing = self._resolve_addresses(order)
        shared = self._validate_shared_targets(shipping, billing)
        erp_nr = (order.customer.erp_nr or "").strip()
        address_number = _to_int(erp_nr)
        if address_number is None:
            raise ValueError("Order-Kunde hat keine numerische erp_nr; GraphQL-Upsert erfordert eine Adressnummer.")

        current_addresses = Address.objects.in_bulk((shipping.pk, billing.pk))
        mappings = {
            role: {"asp_nr": _to_int(current_addresses[address.pk].erp_asp_nr)}
            for role, address in (("shipping", shipping), ("billing", billing))
        }
        state = {
            "erp_nr": erp_nr,
            "address_number": address_number,
            "requested_customer_number": erp_nr,
            # Bridge numbers from 900000 are placeholders. GraphQL allocates
            # a Microtech AdrNr, which is written back before order creation.
            "is_new_customer": self._is_provisional_customer_number(erp_nr),
            "billing_same_as_shipping": shared,
            "billing_contact_same_as_shipping": shared,
        }
        state["selected_contact_numbers"] = {
            role: contact_number
            for role in ("shipping", "billing")
            if (contact_number := self._contact_number_from_mappings(
                mappings, state, role=role,
            )) is not None
        }
        return state

    def ensure_pending_for_order(
        self,
        order,
        *,
        allow_reexport: bool = False,
    ) -> tuple[MicrotechOrderSyncWorkflow | None, bool]:
        """Persist the export intent before publishing a Celery task.

        The PENDING row is the durable hand-off between the Shopware import
        transaction and the orders worker.  A failed broker publication can
        therefore be recovered by the independent order reconciler.

        ``allow_reexport`` forces a fresh Microtech probe before an update.
        Existing Beleg references stay intact until that probe has confirmed
        that the remote Vorgang no longer exists. This lets the type guard
        reject a converted document without losing its local reference.
        """
        from django.db import IntegrityError, transaction

        if not order.microtech_export_enabled:
            return None, False
        if (order.erp_order_id or "").strip() and not allow_reexport:
            return None, False

        state = self._initial_workflow_state(order)
        if allow_reexport:
            state["force_vorgang_probe"] = True
        try:
            with transaction.atomic():
                active = (
                    MicrotechOrderSyncWorkflow.objects.select_for_update()
                    .filter(order=order, status__in=MicrotechOrderSyncWorkflow.ACTIVE_STATUSES)
                    .first()
                )
                if active is not None:
                    # Die Belegreferenzen bleiben stehen, solange ein aktiver
                    # Workflow sie noch braucht.
                    return active, False
                workflow = MicrotechOrderSyncWorkflow.objects.create(
                    order=order,
                    status=MicrotechOrderSyncWorkflow.Status.PENDING,
                    state=state,
                )
        except IntegrityError:
            # The conditional unique constraint wins a concurrent importer.
            workflow = MicrotechOrderSyncWorkflow.objects.filter(
                order=order,
                status__in=MicrotechOrderSyncWorkflow.ACTIVE_STATUSES,
            ).first()
            if workflow is None:
                raise
            return workflow, False
        return workflow, True

    def start_pending_workflow(self, *, workflow_id: int) -> MicrotechOrderSyncWorkflow | None:
        """Claim a durable PENDING workflow and submit its first remote step."""
        from django.db import transaction

        with transaction.atomic():
            # ``Order.customer`` and both address relations are nullable.
            # Locking them through ``select_related()`` would create LEFT OUTER
            # JOINs, whose nullable sides PostgreSQL refuses to lock.  Lock
            # only the workflow row; related order data is loaded lazily.
            workflow = (
                MicrotechOrderSyncWorkflow.objects.select_for_update()
                .filter(pk=workflow_id)
                .first()
            )
            if workflow is None or workflow.status != MicrotechOrderSyncWorkflow.Status.PENDING:
                return workflow
            force_vorgang_probe = bool((workflow.state or {}).get("force_vorgang_probe"))
            if (
                ((workflow.order.erp_order_id or "").strip() and not force_vorgang_probe)
                or not workflow.order.microtech_export_enabled
            ):
                workflow.status = MicrotechOrderSyncWorkflow.Status.CANCELLED
                workflow.error_message = workflow.order.microtech_export_exclusion_reason or "Microtech-Export nicht freigegeben."
                workflow.save(update_fields=("status", "error_message", "updated_at"))
                return workflow
            workflow.status = MicrotechOrderSyncWorkflow.Status.RUNNING
            workflow.save(update_fields=("status", "updated_at"))

        logger.info(
            "Order-Sync-Workflow #%s für Bestellung %s gestartet.", workflow.pk, workflow.order_id
        )
        from orders.services.order_price import OrderPriceService

        try:
            snapshot = OrderPriceService().ensure_snapshot(workflow.order)
            workflow.state = {**(workflow.state or {}), "shopware_price_snapshot": snapshot}
            workflow.save(update_fields=("state", "updated_at"))
        except Exception as exc:
            self._mark_step_failed(workflow, "prepare_prices", exc)
            raise
        self._advance(workflow)
        return workflow

    @staticmethod
    def _clear_stale_beleg_references(order) -> None:
        """Entfernt die Microtech-Belegreferenzen vor einem erneuten Export."""
        if not (order.erp_order_id or "").strip() and not (order.erp_vorgang_id or "").strip():
            return
        logger.info(
            "Bestellung %s wird erneut exportiert; BelegNr '%s' wird verworfen.",
            order.pk,
            order.erp_order_id,
        )
        order.erp_order_id = ""
        order.erp_vorgang_id = ""
        order.save(update_fields=("erp_order_id", "erp_vorgang_id", "updated_at"))

    def start_for_order(self, order, *, allow_reexport: bool = True) -> MicrotechOrderSyncWorkflow:
        """Manually create and immediately start a workflow for one order."""
        workflow, created = self.ensure_pending_for_order(order, allow_reexport=allow_reexport)
        if workflow is None:
            reason = order.microtech_export_exclusion_reason or "Kein Grund dokumentiert."
            raise ValueError(f"Bestellung {order.pk} ist nicht für Microtech freigegeben: {reason}")
        if not created:
            raise ValueError(f"Für Bestellung {order.pk} läuft bereits ein Sync-Workflow (#{workflow.pk}).")

        return self.start_pending_workflow(workflow_id=workflow.pk) or workflow

    def start_or_resume_for_order(self, order) -> MicrotechOrderSyncWorkflow:
        """Make the order action idempotent for non-technical users.

        A click never starts a second remote operation while one is still in
        progress.  A durable PENDING workflow is claimed, a FAILED workflow
        resumes its exact failed step, and an already RUNNING/WAITING workflow
        is simply left to the Sentinel.  This keeps the UI to one action while
        preserving the existing safeguards against duplicate orders.
        """
        workflow, created = self.ensure_pending_for_order(order, allow_reexport=True)
        if workflow is None:
            reason = order.microtech_export_exclusion_reason or "Kein Grund dokumentiert."
            raise ValueError(f"Bestellung {order.pk} ist nicht für Microtech freigegeben: {reason}")

        if created or workflow.status == MicrotechOrderSyncWorkflow.Status.PENDING:
            return self.start_pending_workflow(workflow_id=workflow.pk) or workflow

        if workflow.status == MicrotechOrderSyncWorkflow.Status.FAILED:
            self.resume(workflow)

        return workflow

    def recover_missing_remote_job(
        self,
        *,
        workflow_id: int,
        job_id: int,
        error_message: str,
    ) -> bool:
        """Safely recover an unavailable ``createVorgang`` remote job.

        A lost create job is never submitted again blindly.  The workflow first
        submits a new ``AuftrNr`` probe; a found BelegNr turns the next step
        into ``updateVorgang``, while an absent one permits a fresh create.
        """
        from django.db import transaction
        from django.utils import timezone

        with transaction.atomic():
            # See ``start_pending_workflow``: optional order relations must
            # not be joined while acquiring a PostgreSQL row lock.
            workflow = (
                MicrotechOrderSyncWorkflow.objects.select_for_update()
                .filter(pk=workflow_id, current_job_id=job_id, current_step="write_vorgang")
                .first()
            )
            if workflow is None:
                return False

            state = dict(workflow.state or {})
            attempts = int(state.get("write_vorgang_remote_recovery_attempts") or 0)
            if attempts >= 3:
                workflow.status = MicrotechOrderSyncWorkflow.Status.FAILED
                workflow.error_message = "Remote-Jobverlust für Vorgang nach drei Wiederherstellungsversuchen."
                self._log_step(workflow, "write_vorgang", "failed", error=workflow.error_message)
                workflow.save(update_fields=("status", "error_message", "step_log", "updated_at"))
                return False

            job = MicrotechGraphQLJob.objects.select_for_update().filter(pk=job_id).first()
            if job is None:
                return False
            history = list(job.external_job_history or [])
            history.append(
                {
                    "external_job_id": job.external_job_id or "",
                    "at": timezone.now().isoformat(),
                    "reason": "remote_job_not_found",
                    "message": str(error_message),
                }
            )
            job.status = MicrotechGraphQLJob.Status.FAILED
            job.error_message = str(error_message)
            job.next_step = "Remote-Job nicht gefunden; Vorgang wird über AuftrNr geprüft."
            job.next_poll_at = None
            job.completed_at = timezone.now()
            job.external_job_history = history
            job.save(
                update_fields=(
                    "status",
                    "error_message",
                    "next_step",
                    "next_poll_at",
                    "completed_at",
                    "external_job_history",
                    "updated_at",
                )
            )

            state["write_vorgang_remote_recovery_attempts"] = attempts + 1
            workflow.state = state
            workflow.status = MicrotechOrderSyncWorkflow.Status.RUNNING
            workflow.current_step = "probe_vorgang"
            workflow.current_job = None
            workflow.error_message = ""
            self._log_step(workflow, "write_vorgang", "recovery_pending", error=str(error_message))
            workflow.save(
                update_fields=(
                    "state",
                    "status",
                    "current_step",
                    "current_job",
                    "error_message",
                    "step_log",
                    "updated_at",
                )
            )

        try:
            self._submit_order_step(workflow, "probe_vorgang")
        except Exception as exc:
            self._mark_step_failed(workflow, "probe_vorgang", exc)
            return False
        return True

    def abort(self, workflow: MicrotechOrderSyncWorkflow, *, reason: str = "") -> bool:
        """Bricht einen hängenden Workflow lokal ab, ohne auf den Remote-Job zu warten."""
        from django.db import transaction
        from django.utils import timezone

        reason = reason or "Microtech-Sync wurde manuell abgebrochen."
        with transaction.atomic():
            # ``current_job`` is nullable.  Combining select_related() with
            # FOR UPDATE would produce a LEFT OUTER JOIN, which PostgreSQL
            # rejects because it cannot lock the nullable side of that join.
            # Load the job lazily after locking the workflow instead.
            locked = (
                MicrotechOrderSyncWorkflow.objects.select_for_update()
                .filter(pk=workflow.pk)
                .first()
            )
            if locked is None or not locked.is_active:
                return False

            job = locked.current_job
            if job is not None and not job.is_terminal:
                job.status = MicrotechGraphQLJob.Status.CANCELLED
                job.error_message = reason
                job.next_step = "Workflow lokal abgebrochen; Remote-Status wird nicht weiter verfolgt."
                job.next_poll_at = None
                job.completed_at = timezone.now()
                job.save(
                    update_fields=(
                        "status",
                        "error_message",
                        "next_step",
                        "next_poll_at",
                        "completed_at",
                        "updated_at",
                    )
                )

            locked.status = MicrotechOrderSyncWorkflow.Status.CANCELLED
            locked.current_job = None
            locked.error_message = reason
            self._log_step(locked, locked.current_step, "cancelled", error=reason)
            locked.save(
                update_fields=("status", "current_job", "error_message", "step_log", "updated_at")
            )
        logger.warning("Order-Sync-Workflow #%s wurde manuell abgebrochen: %s", workflow.pk, reason)
        return True

    def restart(self, workflow: MicrotechOrderSyncWorkflow) -> MicrotechOrderSyncWorkflow | None:
        """Bricht den aktiven Workflow lokal ab und startet eine neue Kette für dieselbe Bestellung."""
        if not self.abort(
            workflow,
            reason="Microtech-Sync wurde manuell neu gestartet, weil kein Remote-Status verfuegbar war.",
        ):
            return None
        return self.start_for_order(workflow.order)

    # --- Ergebnis-Anwendung -------------------------------------------------

    def _apply_result(
        self,
        workflow: MicrotechOrderSyncWorkflow,
        step: str,
        result: dict[str, Any],
        job: MicrotechGraphQLJob | None = None,
    ) -> None:
        """Überträgt das Job-Ergebnis in den Workflow-Zustand."""
        from customer.services.customer_upsert_microtech import _to_int

        if step in (
            "shipping_address", "billing_address", "shipping_contact", "billing_contact",
            "verify_default_addresses", "repair_default_contacts", "verify_repaired_contacts",
        ) or (step == "write_customer" and job and (job.context or {}).get("address_mappings")):
            self._assert_address_mappings_current(workflow, job=job)
        state = dict(workflow.state or {})
        if step == "probe_customer":
            customer = (result or {}).get("customer") or {}
            found = bool(customer.get("customerNumber"))
            state["is_new_customer"] = not found
            if found:
                state["address_number"] = _to_int(customer.get("erpAddressNumber")) or state.get("address_number")
                self._remember_existing_default_ans_nrs(state, customer)
                self._remember_remote_address_sub_numbers(state, customer)
                self._remember_remote_default_contacts(state, customer)
        elif step == "write_customer":
            customer = (result or {}).get("customer") or {}
            requested_number = str(
                state.get("requested_customer_number") or state.get("erp_nr") or ""
            ).strip()
            resolved_address_number = _to_int(customer.get("erpAddressNumber"))
            resolved_customer_number = str(customer.get("customerNumber") or "").strip()
            resolved_number = str(resolved_address_number or resolved_customer_number).strip()
            if not resolved_number:
                raise ValueError("GraphQL upsertCustomer lieferte keine aufgelöste Microtech-Adressnummer.")
            if (
                requested_number and not self._is_provisional_customer_number(requested_number)
                and _to_int(resolved_number) != _to_int(requested_number)
            ):
                raise ValueError(f"Microtech lieferte Kundennummer {resolved_number} statt {requested_number}.")
            if job and job.operation == "upsertCustomer":
                CustomerUpsertMicrotechService._validate_customer_inventory(customer, int(resolved_number))
            if self._is_provisional_customer_number(requested_number) and resolved_number == requested_number:
                raise ValueError(
                    "GraphQL upsertCustomer hat die vorläufige Shopware-Kundennummer "
                    f"'{requested_number}' unverändert zurückgegeben statt eine freie AdrNr zu vergeben."
                )

            # The resolved AdrNr is the sole customer number for every
            # following workflow step and for the Shopware write-back.
            state["erp_nr"] = resolved_number
            state["address_number"] = resolved_address_number or _to_int(resolved_number) or state.get("address_number")
            self._remember_existing_default_ans_nrs(state, customer)
            self._remember_remote_address_sub_numbers(state, customer)
            self._remember_remote_default_contacts(state, customer)
            self._adopt_implicit_customer_address(
                workflow=workflow,
                state=state,
                customer=customer,
                customer_input=((job.request_payload or {}).get("input") or {}) if job else {},
            )
        elif step in ("shipping_address", "billing_address"):
            shipping, billing = self._resolve_addresses(workflow.order)
            address = shipping if step == "shipping_address" else billing
            sub = self._address_sub_number_from_result(
                result,
                step=step,
                address=address,
                operation=job.operation if job else "",
            )
            key = "shipping_ans_nr" if step == "shipping_address" else "billing_ans_nr"
            if sub is not None:
                requested = _to_int((job.request_payload or {}).get("addressSubNumber")) if job else None
                postal = (result or {}).get("postalAddress") or {}
                if "address_number" in state and _to_int(postal.get("addressNumber")) not in (None, state["address_number"]):
                    raise ValueError("Microtech lieferte die Anschrift eines anderen Kunden.")
                if requested is not None and requested != sub:
                    raise ValueError(f"Microtech lieferte Anschrift {sub} statt {requested}.")
                if job and job.operation in ("createPostalAddress", "updatePostalAddress"):
                    CustomerUpsertMicrotechService._contact_flags(
                        postal.get("contacts"), _to_int(state.get("address_number")), sub,
                    )
                state[key] = sub
                self._persist_address_sub_number(workflow=workflow, address=address, sub_number=sub, result=result)
                self._prepare_postal_contact(
                    workflow, state, role="shipping" if step == "shipping_address" else "billing",
                    sub_number=sub, postal=postal,
                )
            if step == "shipping_address" and state.get("billing_same_as_shipping") and sub is not None:
                state["billing_ans_nr"] = state.get("shipping_ans_nr")
                if billing.pk != shipping.pk:
                    self._persist_address_sub_number(workflow=workflow, address=billing, sub_number=sub, result=result)
        elif step in ("shipping_contact", "billing_contact"):
            role = "shipping" if step == "shipping_contact" else "billing"
            shipping, billing = self._resolve_addresses(workflow.order)
            address = shipping if step == "shipping_contact" else billing
            sub_key = "shipping_ans_nr" if step == "shipping_contact" else "billing_ans_nr"
            address_step = "shipping_address" if step == "shipping_contact" else "billing_address"
            sub = _to_int(state.get(sub_key))
            if sub is None:
                sub = self._address_sub_number_from_result(
                    result,
                    step=address_step,
                    address=address,
                    operation=job.operation if job else "",
                )
            contact = (result or {}).get("contactPerson") or {}
            requested = _to_int((job.request_payload or {}).get("contactNumber")) if job else None
            contact_number = _to_int(contact.get("contactNumber"))
            if requested is not None:
                if contact_number is not None and contact_number != requested:
                    raise ValueError(f"Microtech lieferte Ansprechpartner {contact_number} statt {requested}.")
                contact_number = requested
            elif contact_number is None and (not job or job.operation != "createContactPerson"):
                contact_number = self._contact_number_from_result(result, address_sub_number=sub)
            if sub is None or contact_number is None:
                raise ValueError("Microtech hat keine AnspNr zurückgegeben oder die zugehörige AnsNr fehlt.")
            selected_contact = self._target_contact_number(workflow, role=role)
            if selected_contact is not None and selected_contact != contact_number:
                raise ValueError("Microtech hat einen anderen Ansprechpartner als den ausgewählten zurückgegeben.")
            if _to_int(contact.get("addressSubNumber")) not in (None, sub):
                raise ValueError("Microtech lieferte den Ansprechpartner einer anderen Anschrift.")
            if "address_number" in state and _to_int(contact.get("addressNumber")) not in (None, state["address_number"]):
                raise ValueError("Microtech lieferte den Ansprechpartner eines anderen Kunden.")
            state[sub_key] = sub
            self._persist_address_sub_number(workflow=workflow, address=address, sub_number=sub, result=result)
            self._persist_contact_number(address=address, contact_number=contact_number)
            if step == "shipping_contact" and state.get("billing_contact_same_as_shipping") and billing.pk != shipping.pk:
                self._persist_contact_number(address=billing, contact_number=contact_number)
            mappings = self._address_mappings(workflow)
            selected = dict(state.get("selected_contact_numbers") or {})
            for role in ("shipping", "billing"):
                effective = self._contact_number_from_mappings(mappings, state, role=role)
                if effective is not None:
                    selected[role] = effective
            state["selected_contact_numbers"] = selected
        elif step in ("clear_default_shipping_address", "clear_default_billing_address"):
            if job is None:
                raise ValueError(f"{step} ohne zugehörigen Microtech-Job.")
            role = "shipping" if step == "clear_default_shipping_address" else "billing"
            queue_key = f"pending_default_{role}_clear_ans_nrs"
            submitted_sub_number = _to_int((job.request_payload or {}).get("addressSubNumber"))
            state[queue_key] = [
                number
                for number in self._pending_default_clear_nrs(workflow, role=role)
                if number != submitted_sub_number
            ]
        elif step in ("verify_default_addresses", "verify_repaired_contacts"):
            customer = (result or {}).get("customer") or {}
            expected = self._target_default_ans_nrs(workflow)
            actual = (
                _to_int(customer.get("defaultShippingAddressNumber")),
                _to_int(customer.get("defaultBillingAddressNumber")),
            )
            if actual != expected:
                raise ValueError(
                    "microtech hat die Standardanschriften nicht wie zugeordnet gespeichert: "
                    f"Lieferung/Rechnung {actual}, erwartet {expected}."
                )
            addresses = customer.get("addresses")
            CustomerUpsertMicrotechService._validate_customer_inventory(
                customer, int(state.get("erp_nr") or workflow.order.customer.erp_nr),
            )
            for flag, selected_number in (
                ("isDefaultShipping", expected[0]),
                ("isDefaultBilling", expected[1]),
            ):
                flagged = [
                    _to_int(address.get("addressSubNumber"))
                    for address in addresses if isinstance(address, dict) and address.get(flag)
                ]
                if flagged != [selected_number]:
                    raise ValueError(
                        f"microtech hat {flag} nicht eindeutig auf Anschrift "
                        f"{selected_number} gesetzt."
                    )
            repairs = self._contact_repairs_for_snapshot(workflow, customer, expected)
            state["verified_contact_mappings"] = self._address_mappings(workflow)
            if not repairs:
                state["vorgang_contact_fields"] = OrderUpsertMicrotechService._vorgang_contact_fields(customer)
            if step == "verify_repaired_contacts":
                if repairs:
                    raise ValueError(
                        "microtech hat die Standard-Ansprechpartner nach der Korrektur "
                        "nicht eindeutig übernommen."
                    )
            else:
                state["pending_contact_repairs"] = repairs
                state["contact_repair_required"] = bool(repairs)
        elif step == "repair_default_contacts":
            if job is None:
                raise ValueError("Ansprechpartner-Korrektur ohne zugehörigen Microtech-Job.")
            pending = list(state.get("pending_contact_repairs") or [])
            if not pending:
                raise ValueError("Ansprechpartner-Korrektur ohne offenen Auftrag.")
            payload = job.request_payload or {}
            submitted = {
                "address_sub_number": _to_int(payload.get("addressSubNumber")),
                "contact_number": _to_int(payload.get("contactNumber")),
                "is_default": (payload.get("input") or {}).get("isDefault"),
            }
            if submitted != pending[0]:
                raise ValueError("Ansprechpartner-Korrektur passt nicht mehr zum Workflow-Zustand.")
            state["pending_contact_repairs"] = pending[1:]
        elif step in ("clear_default_shipping_contact", "clear_default_billing_contact"):
            if job is None:
                raise ValueError(f"{step} ohne zugehörigen Microtech-Job.")
            role = "shipping" if step == "clear_default_shipping_contact" else "billing"
            queue_key = f"pending_default_{role}_clear_contacts"
            payload = job.request_payload or {}
            submitted_reference = (
                _to_int(payload.get("addressSubNumber")),
                _to_int(payload.get("contactNumber")),
            )
            state[queue_key] = [
                reference
                for reference in self._pending_default_contact_clear_refs(workflow, role=role)
                if (reference["address_sub_number"], reference["contact_number"]) != submitted_reference
            ]
        elif step == "probe_vorgang":
            beleg = self._beleg_nr_from_vorgang_result(result)
            if beleg:
                records = result.get("records") or result.get("vorgaenge") or []
                for record in records:
                    if isinstance(record, dict) and str(record.get("BelegNr") or "").strip() == beleg:
                        OrderUpsertMicrotechService._assert_vorgang_customer(
                            state.get("erp_nr"), record.get("AdrNr"),
                        )
                remote_vorgangsart_id = self._vorgangsart_from_vorgang_result(result)
                remote_vorgangsart_id = OrderUpsertMicrotechService()._assert_remote_vorgangsart_allows_update(
                    order=workflow.order,
                    remote_vorgangsart_id=remote_vorgangsart_id,
                )
                state["beleg_nr"] = beleg
                state["erp_order_id"] = beleg
                state["remote_vorgangsart_id"] = remote_vorgangsart_id
                state.pop("force_vorgang_probe", None)
                OrderUpsertMicrotechService()._persist_erp_order_id(order=workflow.order, erp_order_id=beleg)
            else:
                self._clear_stale_beleg_references(workflow.order)
                state.pop("beleg_nr", None)
                state.pop("erp_order_id", None)
                state.pop("erp_vorgang_id", None)
                state.pop("remote_vorgangsart_id", None)
                state.pop("force_vorgang_probe", None)
            vorgang_id = self._vorgang_id_from_vorgang_result(result)
            if vorgang_id:
                state["erp_vorgang_id"] = vorgang_id
                OrderUpsertMicrotechService()._persist_erp_vorgang_id(
                    order=workflow.order,
                    erp_vorgang_id=vorgang_id,
                )
        elif step == "verify_vorgang_prices":
            from orders.services.order_price import OrderPriceService

            expected = state.get("expected_prices")
            if not expected:
                raise ValueError("Shopware-Preismanifest fehlt; der Export kann nicht als geprüft gelten.")
            if self._beleg_nr_from_vorgang_result(result) != state.get("beleg_nr"):
                raise ValueError("Preisprüfung lieferte einen anderen Microtech-Beleg.")
            state["price_verification"] = OrderPriceService().verify_export(expected, result)
        elif step == "write_vorgang":
            beleg = self._beleg_nr_from_vorgang_result(result) or state.get("beleg_nr", "")
            state["beleg_nr"] = beleg
            if beleg:
                state["erp_order_id"] = beleg
                OrderUpsertMicrotechService()._persist_erp_order_id(order=workflow.order, erp_order_id=beleg)
            vorgang_id = self._vorgang_id_from_vorgang_result(result)
            if vorgang_id:
                state["erp_vorgang_id"] = vorgang_id
                OrderUpsertMicrotechService()._persist_erp_vorgang_id(
                    order=workflow.order,
                    erp_vorgang_id=vorgang_id,
                )
        workflow.state = state

    # --- Continuation -------------------------------------------------------

    def advance(self, job) -> None:
        """Continuation-Handler: wendet Job-Ergebnis an und treibt die Sync-Kette weiter."""
        from django.db import transaction

        workflow_id = int((job.context or {}).get("workflow_id") or 0)
        step = str((job.context or {}).get("step") or "")
        if not workflow_id or not step:
            return
        with transaction.atomic():
            workflow = (
                MicrotechOrderSyncWorkflow.objects.select_for_update()
                .filter(pk=workflow_id)
                .first()
            )
            if workflow is None or workflow.current_step != step or (
                workflow.current_job_id is not None and workflow.current_job_id != job.pk
            ):
                return
            try:
                self._apply_result(workflow, step, job.result_payload or {}, job=job)
            except Exception as exc:
                self._mark_step_failed(workflow, step, exc)
                return
            cleanup_pending = step in (
                "clear_default_shipping_address",
                "clear_default_billing_address",
                "clear_default_shipping_contact",
                "clear_default_billing_contact",
                "repair_default_contacts",
            ) and self._is_step_applicable(workflow, step)
            self._log_step(workflow, step, "cleanup_pending" if cleanup_pending else "completed")
            workflow.error_message = ""
            workflow.save(update_fields=("state", "step_log", "error_message", "updated_at"))
        self._advance(workflow)

    def _advance(self, workflow: MicrotechOrderSyncWorkflow) -> None:
        """Schleife: lokale Steps inline ausführen, Remote-Steps submitten, sonst SUCCEEDED setzen."""
        while True:
            step = self.next_step(workflow)
            if step is None:
                workflow.status = MicrotechOrderSyncWorkflow.Status.SUCCEEDED
                workflow.current_step = ""
                workflow.current_job = None
                workflow.save(update_fields=("status", "current_step", "current_job", "updated_at"))
                logger.info("Order-Sync-Workflow #%s für Bestellung %s erfolgreich abgeschlossen.", workflow.pk, workflow.order_id)
                return
            if step == "writeback_adrnr":
                try:
                    self._run_local_step(workflow, step)
                except Exception as exc:
                    self._mark_step_failed(workflow, step, exc)
                    raise
                self._log_step(workflow, step, "completed")
                workflow.save(update_fields=("state", "step_log", "updated_at"))
                logger.info("Order-Sync-Workflow #%s: lokaler Schritt '%s' abgeschlossen.", workflow.pk, step)
                continue
            try:
                self.submit_step(workflow, step)
            except Exception as exc:
                self._mark_step_failed(workflow, step, exc)
                raise
            return

    def _mark_step_failed(self, workflow: MicrotechOrderSyncWorkflow, step: str, exc: Exception) -> None:
        """Setzt den Workflow auf FAILED, damit er nicht aktiv hängen bleibt und resumebar ist."""
        logger.exception("Order-Sync-Workflow #%s: Schritt '%s' fehlgeschlagen.", workflow.pk, step)
        workflow.status = MicrotechOrderSyncWorkflow.Status.FAILED
        workflow.current_step = step
        workflow.error_message = str(exc)
        self._log_step(workflow, step, "failed", error=str(exc))
        workflow.save(update_fields=("status", "current_step", "error_message", "step_log", "updated_at"))

    def submit_step(self, workflow: MicrotechOrderSyncWorkflow, step: str) -> MicrotechGraphQLJob:
        """Submittet einen Customer-Remote-Step an den Sentinel."""
        if step in self.STEP_ORDER and step not in ("probe_vorgang", "verify_vorgang_prices"):
            self._assert_address_mappings_current(workflow)
        if step == "write_vorgang":
            self._assert_selected_contacts_resolved(workflow)
        order = workflow.order
        shipping, billing = self._resolve_addresses(order)
        state = workflow.state or {}
        address_number = int(state.get("address_number") or 0)
        customer_service = self._build_customer_service()
        client = MicrotechGraphQLClientService()

        kind = MicrotechGraphQLJob.Kind.CUSTOMER_UPSERT
        if step == "probe_customer":
            kind = MicrotechGraphQLJob.Kind.CUSTOMER_READ
            operation = "requestCustomer"
            submit = lambda: client.submit_request_customer(state["erp_nr"])
            payload = {"customerNumber": state["erp_nr"]}
        elif step in ("verify_default_addresses", "verify_repaired_contacts"):
            kind = MicrotechGraphQLJob.Kind.CUSTOMER_READ
            operation = "requestCustomer"
            submit = lambda: client.submit_request_customer(state["erp_nr"])
            payload = {"customerNumber": state["erp_nr"]}
        elif step == "write_customer":
            self._validate_shared_targets(shipping, billing)
            operation = "upsertCustomer"
            resolved_rule = resolve_order_rule_with_mode(order)
            input_data = customer_service._build_customer_input(
                customer=order.customer,
                address=shipping,
                billing_address=billing,
                include_postal_data=(
                    self._is_provisional_customer_number(state["erp_nr"])
                    or (shipping.erp_ans_nr is None and not (
                        state.get("billing_same_as_shipping") and billing.erp_ans_nr is not None
                    ))
                ),
                input_overrides=OrderUpsertMicrotechService._customer_input_overrides_from_rule(
                    resolved_rule
                ),
            )
            submit = lambda: client.submit_upsert_customer(state["erp_nr"], input_data)
            payload = {"customerNumber": state["erp_nr"], "input": input_data}
        elif step in ("shipping_address", "billing_address"):
            address = shipping if step == "shipping_address" else billing
            is_shipping = step == "shipping_address"
            requested_customer_number = state.get("requested_customer_number")
            bridge_new_customer = (
                self._is_provisional_customer_number(requested_customer_number)
                if requested_customer_number is not None
                else bool(state.get("is_new_customer"))
            )
            sub_number = self._verified_address_sub_number(workflow=workflow, address=address)
            if sub_number is None and is_shipping and state.get("billing_same_as_shipping") and billing.pk != shipping.pk:
                sub_number = self._verified_address_sub_number(workflow=workflow, address=billing)
            shipping_sub_number = _to_int(shipping.erp_ans_nr)
            billing_sub_number = _to_int(billing.erp_ans_nr)
            shared_postal_record = bool(state.get("billing_same_as_shipping")) or (
                shipping_sub_number is not None and shipping_sub_number == billing_sub_number
            )
            input_data = customer_service._build_postal_address_input(
                address=address,
                # Defaults are assigned exactly once in set_default_addresses,
                # after every legacy flag has been removed.
                is_shipping=False,
                is_invoice=False,
                na1_mode="auto",
                na1_static_value="",
                # A shared postal record also serves as the invoice address.
                # Its email may only be initialized with a new customer.
                include_email=bridge_new_customer or (
                    is_shipping and not shared_postal_record
                ),
                customer=order.customer,
                shipping_address=shipping,
                billing_address=billing,
                target_scope=step,
            )
            operation = "updatePostalAddress" if sub_number is not None else "createPostalAddress"
            if sub_number is not None:
                submit = lambda: client.submit_update_postal_address(address_number, sub_number, input_data)
                payload = {"addressNumber": address_number, "addressSubNumber": sub_number, "input": input_data}
            else:
                submit = lambda: client.submit_create_postal_address(address_number, input_data)
                payload = {"addressNumber": address_number, "input": input_data}
        elif step in ("shipping_contact", "billing_contact"):
            address = shipping if step == "shipping_contact" else billing
            role = "shipping" if step == "shipping_contact" else "billing"
            sub_key = "shipping_ans_nr" if step == "shipping_contact" else "billing_ans_nr"
            sub_number = _to_int(state.get(sub_key))
            if sub_number is None:
                sub_number = _to_int(address.erp_ans_nr)
            if sub_number is None:
                address_step = "shipping_address" if step == "shipping_contact" else "billing_address"
                current_job = workflow.current_job
                if current_job is not None:
                    sub_number = self._address_sub_number_from_result(
                        current_job.result_payload or {},
                        step=address_step,
                        address=address,
                        operation=current_job.operation,
                    )
                    if sub_number is not None:
                        state = dict(state)
                        state[sub_key] = sub_number
                        workflow.state = state
                        self._persist_address_sub_number(
                            workflow=workflow,
                            address=address,
                            sub_number=sub_number,
                            result=current_job.result_payload or {},
                        )
                        workflow.save(update_fields=("state", "updated_at"))
            if sub_number is None:
                raise ValueError(
                    f"{step} ohne bekannte Anschrift-Nummer (weder im Workflow-Zustand noch an der Adresse persistiert)."
                )
            contact_number = self._target_contact_number(workflow, role=role)
            # A contact selected in the customer merge is authoritative.  The
            # order sync must select it, not overwrite it with the first
            # Shopware contact's profile data.
            input_data = (
                {"isDefault": True}
                if contact_number is not None and state.get(f"{role}_auto_contact_nr") != contact_number
                else customer_service._build_contact_person_input(
                    address=address,
                    customer=order.customer,
                    shipping_address=shipping,
                    billing_address=billing,
                    target_scope=step,
                )
            )
            if contact_number is None and not customer_service.has_contact_name(input_data):
                raise ValueError("Ein Ansprechpartner ohne Namen darf nicht angelegt werden.")
            input_data["isDefault"] = True
            operation = "updateContactPerson" if contact_number is not None else "createContactPerson"
            if contact_number is not None:
                submit = lambda: client.submit_update_contact_person(
                    address_number,
                    sub_number,
                    contact_number,
                    input_data,
                )
                payload = {
                    "addressNumber": address_number,
                    "addressSubNumber": sub_number,
                    "contactNumber": contact_number,
                    "input": input_data,
                }
            else:
                submit = lambda: client.submit_create_contact_person(address_number, sub_number, input_data)
                payload = {"addressNumber": address_number, "addressSubNumber": sub_number, "input": input_data}
        elif step in ("clear_default_shipping_contact", "clear_default_billing_contact"):
            operation = "updateContactPerson"
            role = "shipping" if step == "clear_default_shipping_contact" else "billing"
            pending = self._pending_default_contact_clear_refs(workflow, role=role)
            reference = pending[0] if pending else None
            if reference is None:
                raise ValueError(f"{step} ohne bekannten alten Standard-Ansprechpartner.")
            state = dict(state)
            state[f"pending_default_{role}_clear_contacts"] = pending
            workflow.state = state
            address_sub_number = reference["address_sub_number"]
            contact_number = reference["contact_number"]
            input_data = {"isDefault": False}
            submit = lambda: client.submit_update_contact_person(
                address_number,
                address_sub_number,
                contact_number,
                input_data,
            )
            payload = {
                "addressNumber": address_number,
                "addressSubNumber": address_sub_number,
                "contactNumber": contact_number,
                "input": input_data,
            }
        elif step == "repair_default_contacts":
            pending = state.get("pending_contact_repairs") or []
            if not isinstance(pending, list) or not pending:
                raise ValueError("Ansprechpartner-Korrektur ohne offenen Auftrag.")
            repair = pending[0]
            address_sub_number = _to_int(repair.get("address_sub_number"))
            contact_number = _to_int(repair.get("contact_number"))
            is_default = repair.get("is_default")
            if address_sub_number is None or contact_number is None or type(is_default) is not bool:
                raise ValueError("Ungültiger Ansprechpartner-Korrekturschritt.")
            operation = "updateContactPerson"
            input_data = {"isDefault": is_default}
            submit = lambda: client.submit_update_contact_person(
                address_number, address_sub_number, contact_number, input_data,
            )
            payload = {
                "addressNumber": address_number,
                "addressSubNumber": address_sub_number,
                "contactNumber": contact_number,
                "input": input_data,
            }
        elif step in ("clear_default_shipping_address", "clear_default_billing_address"):
            operation = "updatePostalAddress"
            role = "shipping" if step == "clear_default_shipping_address" else "billing"
            pending = self._pending_default_clear_nrs(workflow, role=role)
            sub_number = pending[0] if pending else None
            input_data = {"isDefaultShipping" if role == "shipping" else "isDefaultBilling": False}
            if sub_number is None:
                raise ValueError(f"{step} ohne bekannte alte Standard-Anschrift.")
            state = dict(state)
            state[f"pending_default_{role}_clear_ans_nrs"] = pending
            workflow.state = state
            submit = lambda: client.submit_update_postal_address(address_number, sub_number, input_data)
            payload = {"addressNumber": address_number, "addressSubNumber": sub_number, "input": input_data}
        elif step == "set_default_addresses":
            operation = "updateCustomer"
            shipping_ans_nr, billing_ans_nr = self._target_default_ans_nrs(workflow)
            if shipping_ans_nr is None or billing_ans_nr is None:
                raise ValueError(
                    "set_default_addresses ohne bekannte Anschrift-Nummer (weder im Workflow-Zustand "
                    "noch an der Adresse persistiert)."
                )
            input_data = {
                "defaultShippingAddressNumber": shipping_ans_nr,
                "defaultBillingAddressNumber": billing_ans_nr,
            }
            # ``updateCustomer`` writes ``UStKat`` even for a partial update.
            # Retain the category selected for this order instead of allowing
            # the wrapper to recalculate a fallback while only defaults change.
            tax_category_overrides = OrderUpsertMicrotechService._customer_input_overrides_from_rule(
                resolve_order_rule_with_mode(order)
            )
            if "taxCategory" in tax_category_overrides:
                input_data["taxCategory"] = customer_service._coerce_tax_category(
                    tax_category_overrides["taxCategory"]
                )
            submit = lambda: client.submit_update_customer(state["erp_nr"], input_data)
            payload = {"customerNumber": state["erp_nr"], "input": input_data}
        elif step in ("clear_shipping_billing_default", "set_billing_postal_default"):
            operation = "updatePostalAddress"
            shipping_ans_nr, billing_ans_nr = self._target_default_ans_nrs(workflow)
            if shipping_ans_nr is None or billing_ans_nr is None or shipping_ans_nr == billing_ans_nr:
                raise ValueError(f"{step} benötigt zwei verschiedene zugeordnete Anschriften.")
            sub_number = shipping_ans_nr if step == "clear_shipping_billing_default" else billing_ans_nr
            input_data = {"isDefaultBilling": step == "set_billing_postal_default"}
            submit = lambda: client.submit_update_postal_address(address_number, sub_number, input_data)
            payload = {"addressNumber": address_number, "addressSubNumber": sub_number, "input": input_data}
        else:
            return self._submit_order_step(workflow, step)

        job = MicrotechJobSentinelService().submit_wrapper_job(
            kind=kind,
            operation=operation,
            submit=submit,
            request_payload=payload,
            context={"workflow_id": workflow.pk, "step": step,
                     "address_mappings": self._address_mappings(workflow)},
            continuation=CONTINUATION_NAME,
            next_step=f"Microtech {operation} ({step}).",
        )
        workflow.status = MicrotechOrderSyncWorkflow.Status.WAITING
        workflow.current_step = step
        update_fields = ["status", "current_step", "updated_at"]
        if step in (
            "clear_default_shipping_address",
            "clear_default_billing_address",
            "clear_default_shipping_contact",
            "clear_default_billing_contact",
        ):
            update_fields.append("state")
        if isinstance(job, MicrotechGraphQLJob):
            workflow.current_job = job
            update_fields.append("current_job")
        workflow.save(update_fields=update_fields)
        return job

    def _run_local_step(self, workflow: MicrotechOrderSyncWorkflow, step: str) -> None:
        """Führt lokale Workflow-Schritte ohne Sentinel-Job aus."""
        if step == "writeback_adrnr":
            CustomerUpsertMicrotechService()._sync_new_customer_number_to_shopware(
                customer=workflow.order.customer,
                erp_nr=(workflow.state or {}).get("erp_nr", ""),
            )
            return
        raise ValueError(f"Unbekannter lokaler Step: {step}")

    def _submit_order_step(self, workflow: MicrotechOrderSyncWorkflow, step: str) -> MicrotechGraphQLJob:
        """Submittet einen Order-Remote-Step an den Sentinel."""
        order = workflow.order
        state = workflow.state or {}
        client = MicrotechGraphQLClientService()

        if step == "probe_vorgang":
            order_number = (order.order_number or order.api_id or "").strip()
            if not order_number:
                raise ValueError("Vorgangs-Probe ohne Shopware-Bestellnummer.")
            quoted_order_number = order_number.replace("'", "''")
            request_payload = {
                "dataset": "Vorgang",
                "indexField": "BelegNr",
                "range": {"fromValues": [""], "toValues": ["ZZZZZZZZZZZZZZ"]},
                "filter": f"AuftrNr = '{quoted_order_number}'",
                "fields": ["BelegNr", "AuftrNr", "AdrNr", "Bez", "VorgangArt"],
                "limit": 20,
            }
            job = MicrotechJobSentinelService().submit_dataset_records(
                input_data=request_payload,
                context={"workflow_id": workflow.pk, "step": step},
                continuation=CONTINUATION_NAME,
                next_step="Microtech requestDatasetRecords (probe_vorgang).",
            )
        elif step == "verify_vorgang_prices":
            beleg_nr = state.get("beleg_nr")
            if not beleg_nr:
                raise ValueError("Microtech-Belegnummer fehlt für die Preisprüfung.")
            job = MicrotechJobSentinelService().submit_wrapper_job(
                kind=MicrotechGraphQLJob.Kind.ORDER_READ,
                operation="requestVorgang",
                submit=lambda: client.submit_request_vorgang(beleg_nr),
                request_payload={"belegNr": beleg_nr},
                context={"workflow_id": workflow.pk, "step": step},
                continuation=CONTINUATION_NAME,
                next_step="Microtech gespeicherte Bestellpreise prüfen.",
            )
        elif step == "write_vorgang":
            from orders.services.order_price import OrderPriceService

            pricing = OrderPriceService()
            if state.get("shopware_price_snapshot"):
                order.shopware_price_snapshot = state["shopware_price_snapshot"]
            else:
                state = {**state, "shopware_price_snapshot": pricing.ensure_snapshot(order)}
            upsert = OrderUpsertMicrotechService()
            resolved_rule = resolve_order_rule_with_mode(order)
            positions, _rule_debug = upsert._build_graphql_positions(
                order=order,
                resolved_rule=resolved_rule,
                client=client,
                # Die Workflow-Continuation läuft auf der orders-Queue. Für
                # fehlende optionale Artikeltexte/-einheiten reicht der lokale
                # Fallback; HTTP-Nachschlagen gehört ausschließlich in die
                # isolierte GraphQL-Submit-/Poll-Pipeline.
                allow_remote_article_lookup=False,
            )
            state = {**state, "expected_prices": pricing.expected_export(order, positions)}
            workflow.state = state
            defaults = upsert._load_order_defaults()
            order_type_number = upsert._coerce_positive_int(
                resolved_rule.vorgangsart_id,
                defaults.order_type_number,
            )
            kind = MicrotechGraphQLJob.Kind.ORDER_UPSERT
            resolved_customer_number = str(state.get("erp_nr") or "").strip()
            if not resolved_customer_number:
                raise ValueError("Vorgangsanlage ohne aufgelöste Microtech-Kundennummer.")
            input_data, create_input = upsert._build_graphql_order_inputs(
                order=order,
                positions=positions,
                order_type_number=order_type_number,
                customer_number=resolved_customer_number,
                resolved_rule=resolved_rule,
                contact_fields=state.get("vorgang_contact_fields"),
            )
            existing_beleg_nr = str(
                state.get("beleg_nr") or state.get("erp_order_id") or order.erp_order_id or ""
            ).strip()
            if existing_beleg_nr:
                operation = "updateVorgang"
                submit = lambda: client.submit_update_vorgang(existing_beleg_nr, input_data)
                payload = {"belegNr": existing_beleg_nr, "input": input_data}
            else:
                operation = "createVorgang"
                submit = lambda: client.submit_create_vorgang(create_input)
                payload = {"input": create_input}
            job = MicrotechJobSentinelService().submit_wrapper_job(
                kind=kind,
                operation=operation,
                submit=submit,
                request_payload=payload,
                context={"workflow_id": workflow.pk, "step": step},
                continuation=CONTINUATION_NAME,
                next_step=f"Microtech {operation} ({step}).",
            )
        else:
            raise ValueError(f"Unbekannter Order-Step: {step}")
        workflow.status = MicrotechOrderSyncWorkflow.Status.WAITING
        workflow.current_step = step
        update_fields = ["status", "current_step", "state", "updated_at"]
        if isinstance(job, MicrotechGraphQLJob):
            workflow.current_job = job
            update_fields.append("current_job")
        workflow.save(update_fields=update_fields)
        return job

    def _log_step(self, workflow: MicrotechOrderSyncWorkflow, step: str, status: str, error: str = "") -> None:
        """Hängt einen Eintrag an das Step-Log des Workflows an (completed wird dedupliziert)."""
        from django.utils import timezone

        log = list(workflow.step_log or [])
        if status == "completed" and any(
            entry.get("step") == step and entry.get("status") == "completed" for entry in log
        ):
            return
        log.append({"step": step, "status": status, "at": timezone.now().isoformat(), "error": error})
        workflow.step_log = log

    def _apply_probe_not_found(self, workflow: MicrotechOrderSyncWorkflow, step: str) -> None:
        """Wendet das fachliche Nicht-gefunden-Ergebnis eines Probe-Schritts an."""
        state = dict(workflow.state or {})
        if step == "probe_customer":
            state["is_new_customer"] = True
        elif step == "probe_vorgang":
            self._clear_stale_beleg_references(workflow.order)
            state.pop("beleg_nr", None)
            state.pop("erp_order_id", None)
            state.pop("erp_vorgang_id", None)
            state.pop("remote_vorgangsart_id", None)
            state.pop("force_vorgang_probe", None)
        workflow.state = state

    @staticmethod
    def _address_sub_number_from_result(
        result: dict[str, Any],
        *,
        step: str,
        address: Address,
        operation: str = "",
    ) -> int | None:
        postal = (result or {}).get("postalAddress") or {}
        sub = _to_int(postal.get("addressSubNumber"))
        if sub is not None:
            return sub

        contact = (result or {}).get("contactPerson") or {}
        sub = _to_int(contact.get("addressSubNumber"))
        if sub is not None:
            return sub

        addresses = ((result or {}).get("customer") or {}).get("addresses") or []
        flag = "isDefaultShipping" if step == "shipping_address" else "isDefaultBilling"
        for candidate in addresses:
            candidate_sub = _to_int((candidate or {}).get("addressSubNumber"))
            if candidate_sub is not None and candidate.get(flag):
                return candidate_sub
        if len(addresses) == 1:
            candidate_sub = _to_int((addresses[0] or {}).get("addressSubNumber"))
            return candidate_sub if candidate_sub is not None else _to_int(address.erp_ans_nr)
        if operation == "createPostalAddress":
            return None
        return _to_int(address.erp_ans_nr)

    @staticmethod
    def _persist_address_sub_number(
        *,
        workflow: MicrotechOrderSyncWorkflow,
        address: Address,
        sub_number: int,
        result: dict[str, Any],
    ) -> None:
        postal = (result or {}).get("postalAddress") or {}
        contact = (result or {}).get("contactPerson") or {}
        CustomerUpsertMicrotechService()._persist_anschrift_identity(
            erp_nr=str(
                _to_int(postal.get("addressNumber"))
                or _to_int(contact.get("addressNumber"))
                or (workflow.state or {}).get("address_number")
                or address.erp_nr
                or ""
            ),
            address=address,
            ans_id=address.erp_ans_id,
            ans_nr=sub_number,
        )

    @staticmethod
    def _clear_stale_address_identity(address: Address) -> None:
        """Remove an address/contact mapping proven absent from Microtech."""
        fields = ("erp_combined_id", "erp_ans_id", "erp_ans_nr", "erp_asp_id", "erp_asp_nr")
        update_fields = [field for field in fields if getattr(address, field) is not None]
        if not update_fields:
            return
        for field in update_fields:
            setattr(address, field, None)
        address.save(update_fields=(*update_fields, "updated_at"))

    def _verified_address_sub_number(
        self,
        *,
        workflow: MicrotechOrderSyncWorkflow,
        address: Address,
    ) -> int | None:
        """Return a local AnsNr only when the current Microtech snapshot contains it."""
        sub_number = _to_int(address.erp_ans_nr)
        if sub_number is None:
            return None

        state = workflow.state or {}
        if not state.get("remote_address_inventory_known"):
            # Compatibility fallback for older wrapper responses that omitted
            # ``customer.addresses``. A not-found response still receives the
            # guarded recovery below.
            return sub_number

        known_numbers = {
            number
            for value in state.get("remote_address_sub_numbers") or []
            if (number := _to_int(value)) is not None
        }
        if sub_number in known_numbers:
            return sub_number

        logger.warning(
            "Order-Sync-Workflow #%s: lokale AnsNr %s der Adresse %s ist nicht mehr in Microtech vorhanden; "
            "es wird eine neue Anschrift angelegt.",
            workflow.pk,
            sub_number,
            address.pk,
        )
        self._clear_stale_address_identity(address)
        return None

    @staticmethod
    def _contact_number_from_result(result: dict[str, Any], *, address_sub_number: int | None = None) -> int | None:
        contact = (result or {}).get("contactPerson") or {}
        contact_number = _to_int(contact.get("contactNumber"))
        if contact_number is not None:
            return contact_number

        postal = (result or {}).get("postalAddress") or {}
        postal_sub = _to_int(postal.get("addressSubNumber"))
        if address_sub_number is None or postal_sub is None or postal_sub == address_sub_number:
            contact_number = OrderSyncWorkflowService._contact_number_from_contacts(postal.get("contacts") or [])
            if contact_number is not None:
                return contact_number

        addresses = ((result or {}).get("customer") or {}).get("addresses") or []
        for candidate in addresses:
            if address_sub_number is not None and _to_int((candidate or {}).get("addressSubNumber")) != address_sub_number:
                continue
            contact_number = OrderSyncWorkflowService._contact_number_from_contacts((candidate or {}).get("contacts") or [])
            if contact_number is not None:
                return contact_number
        return None

    @staticmethod
    def _contact_number_from_contacts(contacts: list[dict[str, Any]]) -> int | None:
        defaults = [item for item in contacts if isinstance(item, dict) and item.get("isDefault")]
        if len(defaults) == 1:
            return _to_int(defaults[0].get("contactNumber"))
        if len(contacts) == 1:
            return _to_int((contacts[0] or {}).get("contactNumber"))
        return None

    @staticmethod
    def _persist_contact_number(*, address: Address, contact_number: int) -> None:
        CustomerUpsertMicrotechService()._persist_ansprechpartner_identity(
            address=address,
            asp_id=None,  # GraphQL's scoped AspNr is not the AutoInc ID.
            asp_nr=contact_number,
        )

    @staticmethod
    def _looks_like_not_found_error(message: str) -> bool:
        lowered = str(message or "").lower()
        return any(fragment in lowered for fragment in NOT_FOUND_FRAGMENTS)

    def reconcile_failures(self) -> int:
        """Resume manually started workflows and process failed or orphaned ones."""
        from django.db import transaction
        from django.utils import timezone

        changed = 0
        # Bestellungen ohne Workflow werden hier bewusst nicht mehr nachgezogen:
        # der Export startet ausschliesslich manuell ueber ``start_for_order``.
        pending_ids = list(
            MicrotechOrderSyncWorkflow.objects.filter(
                status=MicrotechOrderSyncWorkflow.Status.PENDING,
            ).values_list("pk", flat=True)
        )
        for workflow_id in pending_ids:
            try:
                workflow = self.start_pending_workflow(workflow_id=workflow_id)
                if workflow is not None:
                    changed += 1
            except Exception:
                # _advance marks the workflow as FAILED; continue reconciling
                # independent orders instead of aborting the batch.
                logger.exception("Order-Sync-Reconcile: PENDING Workflow %s konnte nicht gestartet werden.", workflow_id)

        waiting = list(
            MicrotechOrderSyncWorkflow.objects.filter(
                status=MicrotechOrderSyncWorkflow.Status.WAITING,
            ).select_related("current_job")
        )
        for workflow in waiting:
            job = workflow.current_job
            if job is None:
                error_message = "Microtech-Job fehlt; der Workflow kann keinen Status mehr erhalten."
                with transaction.atomic():
                    wf = MicrotechOrderSyncWorkflow.objects.select_for_update().get(pk=workflow.pk)
                    wf.status = MicrotechOrderSyncWorkflow.Status.FAILED
                    wf.error_message = error_message
                    self._log_step(wf, wf.current_step, "failed", error=error_message)
                    wf.save(update_fields=("status", "error_message", "step_log", "updated_at"))
                logger.error("Order-Sync-Workflow #%s: %s", workflow.pk, error_message)
                changed += 1
                continue

            # Ein neuer Sentinel-Job wird zunächst nur dauerhaft in die
            # Submit-Outbox geschrieben. Solange er QUEUED ist, ist das kein
            # Fehlerzustand des Workflows, sondern eine sichtbare Wartephase.
            if job.status == MicrotechGraphQLJob.Status.QUEUED:
                continue

            if not job.external_job_id:
                error_message = "Microtech-Job hat keine externe GraphQL-Job-ID und kann nicht abgefragt werden."
                if not job.is_terminal:
                    job.status = MicrotechGraphQLJob.Status.FAILED
                    job.error_message = error_message
                    job.next_step = "Keine externe Job-ID erhalten."
                    job.next_poll_at = None
                    job.completed_at = timezone.now()
                    job.save(
                        update_fields=(
                            "status",
                            "error_message",
                            "next_step",
                            "next_poll_at",
                            "completed_at",
                            "updated_at",
                        )
                    )
                with transaction.atomic():
                    wf = MicrotechOrderSyncWorkflow.objects.select_for_update().get(pk=workflow.pk)
                    wf.status = MicrotechOrderSyncWorkflow.Status.FAILED
                    wf.error_message = error_message
                    self._log_step(wf, wf.current_step, "failed", error=error_message)
                    wf.save(update_fields=("status", "error_message", "step_log", "updated_at"))
                logger.error("Order-Sync-Workflow #%s: %s", workflow.pk, error_message)
                changed += 1
                continue

            if not job.is_terminal:
                continue
            if job.status == MicrotechGraphQLJob.Status.SUCCEEDED:
                if job.continuation_status != MicrotechGraphQLJob.ContinuationStatus.FAILED:
                    continue
                error_message = job.error_message or "Continuation des erfolgreichen Microtech-Jobs fehlgeschlagen."
                with transaction.atomic():
                    wf = MicrotechOrderSyncWorkflow.objects.select_for_update().get(pk=workflow.pk)
                    wf.status = MicrotechOrderSyncWorkflow.Status.FAILED
                    wf.error_message = error_message
                    self._log_step(wf, wf.current_step, "failed", error=error_message)
                    wf.save(update_fields=("status", "error_message", "step_log", "updated_at"))
                logger.error("Order-Sync-Workflow #%s: %s", workflow.pk, error_message)
                changed += 1
                continue

            step = workflow.current_step
            if step in ("probe_customer", "probe_vorgang") and self._looks_like_not_found_error(job.error_message):
                with transaction.atomic():
                    wf = MicrotechOrderSyncWorkflow.objects.select_for_update().get(pk=workflow.pk)
                    self._apply_probe_not_found(wf, step)
                    self._log_step(wf, step, "completed", error="probe-not-found")
                    wf.save(update_fields=("state", "step_log", "updated_at"))
                logger.info(
                    "Order-Sync-Workflow #%s: Probe '%s' als 'nicht gefunden' verbucht.", workflow.pk, step
                )
                try:
                    self._advance(MicrotechOrderSyncWorkflow.objects.get(pk=workflow.pk))
                except Exception:
                    # _advance hat den Workflow bereits FAILED markiert und geloggt;
                    # die übrigen Workflows sollen trotzdem reconciled werden.
                    pass
                changed += 1
                continue

            if step in ("probe_customer", "probe_vorgang"):
                logger.warning(
                    "Order-Sync-Workflow #%s: Probe-Fehler nicht als 'nicht gefunden' erkennbar, "
                    "Workflow wird FAILED markiert: %s",
                    workflow.pk,
                    job.error_message,
                )

            with transaction.atomic():
                wf = MicrotechOrderSyncWorkflow.objects.select_for_update().get(pk=workflow.pk)
                wf.status = MicrotechOrderSyncWorkflow.Status.FAILED
                wf.error_message = job.error_message or "Microtech-Job fehlgeschlagen."
                self._log_step(wf, step, "failed", error=wf.error_message)
                wf.save(update_fields=("status", "error_message", "step_log", "updated_at"))
            logger.error(
                "Order-Sync-Workflow #%s: Schritt '%s' fehlgeschlagen: %s", workflow.pk, step, wf.error_message
            )
            changed += 1
        if changed:
            logger.info("Order-Sync-Reconcile: %s Workflow(s) verarbeitet.", changed)
        return changed

    def resume(self, workflow: MicrotechOrderSyncWorkflow) -> MicrotechGraphQLJob | None:
        """Startet den aktuellen fehlgeschlagenen Workflow-Schritt erneut."""
        if workflow.status != MicrotechOrderSyncWorkflow.Status.FAILED:
            return None

        step = workflow.current_step
        if step == "prepare_prices":
            from orders.services.order_price import OrderPriceService

            snapshot = OrderPriceService().ensure_snapshot(workflow.order)
            workflow.state = {**(workflow.state or {}), "shopware_price_snapshot": snapshot}
            workflow.error_message = ""
            workflow.save(update_fields=("state", "error_message", "updated_at"))
            self._advance(workflow)
            return workflow.current_job
        if self._is_missing_postal_address_update(workflow=workflow, step=step):
            shipping, billing = self._resolve_addresses(workflow.order)
            address = shipping if step == "shipping_address" else billing
            stale_sub_number = _to_int(address.erp_ans_nr)
            self._clear_stale_address_identity(address)
            state = dict(workflow.state or {})
            state.pop("shipping_ans_nr" if step == "shipping_address" else "billing_ans_nr", None)
            workflow.state = state
            logger.warning(
                "Order-Sync-Workflow #%s: fehlende Anschrift %s wird beim Fortsetzen neu angelegt.",
                workflow.pk,
                stale_sub_number,
            )

        workflow.error_message = ""
        workflow.save(update_fields=("state", "error_message", "updated_at"))
        logger.info("Order-Sync-Workflow #%s wird fortgesetzt (Schritt '%s').", workflow.pk, workflow.current_step)

        # Bereits erledigte oder lokale Steps nicht erneut submitten,
        # sondern die Kette regulär über den Resolver weitertreiben.
        if not step or step in self._completed_steps(workflow) or step == "writeback_adrnr":
            self._advance(workflow)
            return workflow.current_job

        return self.submit_step(workflow, step)

    def _is_missing_postal_address_update(self, *, workflow: MicrotechOrderSyncWorkflow, step: str) -> bool:
        if step not in ("shipping_address", "billing_address"):
            return False
        job = workflow.current_job
        return bool(
            job is not None
            and job.operation == "updatePostalAddress"
            and self._looks_like_not_found_error(workflow.error_message or job.error_message)
        )
