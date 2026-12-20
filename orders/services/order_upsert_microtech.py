from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Any

from loguru import logger

from core.services import BaseService
from customer.services import CustomerUpsertMicrotechService
from microtech.models import MicrotechOrderRuleAction, MicrotechSettings
from microtech.services import (
    MicrotechArtikelService,
    MicrotechGraphQLClientService,
    MicrotechVorgangService,
    microtech_connection,
)
from orders.models import Order, OrderDetail
from orders.services.constants import (
    DEFAULT_ORDER_TYPE_NUMBER,
    DEFAULT_PAYMENT_TYPE_NUMBER,
    DEFAULT_SHIPPING_ERP_NR,
    DEFAULT_SHIPPING_TYPE_NUMBER,
    DEFAULT_UNIT,
)
from microtech.rule_engine.dispatch import resolve_order_rule_with_mode
from microtech.services.graphql_client import GraphQLMicrotechError
from orders.services.order_rule_resolver import (
    ResolvedDatasetAction,
    ResolvedOrderRule,
)
from products.models import Product


@dataclass(slots=True)
class OrderUpsertResult:
    order: Order
    erp_order_id: str
    is_new: bool
    rule_debug: "OrderRuleDebugInfo"


@dataclass(frozen=True, slots=True)
class OrderRuleDebugInfo:
    rule_id: int | None
    rule_name: str
    payment_position_requested: bool
    payment_position_added: bool
    payment_position_reason: str
    payment_position_erp_nr: str
    payment_position_amount: Decimal | None = None
    dataset_actions_total: int = 0
    dataset_actions_applied: int = 0
    dataset_set_field_requested: int = 0
    dataset_set_field_applied: int = 0
    dataset_create_position_requested: int = 0
    dataset_create_position_applied: int = 0
    dataset_created_position_erp_nrs: tuple[str, ...] = ()
    dataset_actions_note: str = ""


@dataclass(frozen=True, slots=True)
class DatasetActionDebugInfo:
    total: int = 0
    applied: int = 0
    set_field_requested: int = 0
    set_field_applied: int = 0
    create_position_requested: int = 0
    create_position_applied: int = 0
    created_position_erp_nrs: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True, slots=True)
class MicrotechOrderDefaults:
    order_type_number: int
    payment_type_number: int
    shipping_type_number: int


class OrderUpsertMicrotechService(BaseService):
    model = Order

    _SWISS_COUNTRY_CODES = {"CH", "CHE", "SCHWEIZ", "SWITZERLAND", "SUISSE", "SVIZZERA"}
    _INTEGER_FIELD_TYPES = frozenset({"Integer", "Byte", "AutoInc", "Boolean", "SmallInt"})
    _FLOAT_FIELD_TYPES = frozenset({"Float", "Double", "Currency"})
    _TEXT_FIELD_TYPES = frozenset({"Blob", "Info", "Memo"})
    _STRING_FIELD_TYPES = frozenset({"WideString", "String", "UnicodeString", "Date", "DateTime"})

    def refresh_erp_order_id(self, order: Order, *, erp: Any | None = None) -> str:
        if not isinstance(order, Order):
            raise TypeError("order must be an instance of Order.")

        if erp is None:
            with microtech_connection() as erp_connection:
                return self.refresh_erp_order_id(order, erp=erp_connection)

        if isinstance(erp, MicrotechGraphQLClientService):
            return self._refresh_erp_order_id_graphql(
                order=order, client=erp, lookup_by_order_number_first=True,
            )

        vorgang_service = MicrotechVorgangService(erp=erp)
        existing_beleg_nr = (order.erp_order_id or "").strip()
        customer_erp_nr = (order.customer.erp_nr or "").strip() if order.customer else ""
        order_number = (order.order_number or "").strip()

        if existing_beleg_nr and vorgang_service.find(existing_beleg_nr):
            self._persist_erp_order_id(order=order, erp_order_id=existing_beleg_nr)
            self._persist_erp_vorgang_id(
                order=order,
                erp_vorgang_id=str(vorgang_service.get_field("Bez", silent=True) or ""),
            )
            return existing_beleg_nr

        if order_number:
            beleg_nr = self._find_beleg_nr_by_auftr_nr(
                vorgang_service=vorgang_service,
                auftr_nr=order_number,
                customer_erp_nr=customer_erp_nr,
            )
            if beleg_nr:
                logger.info(
                    "Resolved current BelegNr {} for order {} via AuftrNr={}.",
                    beleg_nr,
                    order.order_number,
                    order_number,
                )
                self._persist_erp_order_id(order=order, erp_order_id=beleg_nr)
                if vorgang_service.find(beleg_nr):
                    self._persist_erp_vorgang_id(
                        order=order,
                        erp_vorgang_id=str(vorgang_service.get_field("Bez", silent=True) or ""),
                    )
                return beleg_nr

        self._clear_erp_order_id(order=order)
        return ""

    def upsert_order(self, order: Order, *, erp: Any | None = None) -> OrderUpsertResult:
        if not isinstance(order, Order):
            raise TypeError("order must be an instance of Order.")

        if erp is None:
            with microtech_connection() as erp_connection:
                return self.upsert_order(order, erp=erp_connection)

        if isinstance(erp, MicrotechGraphQLClientService):
            return self._upsert_order_graphql(order=order, client=erp)

        resolved_rule = resolve_order_rule_with_mode(order)
        self._ensure_customer_synced(
            order,
            na1_mode=resolved_rule.na1_mode,
            na1_static_value=resolved_rule.na1_static_value,
            customer_input_overrides=self._customer_input_overrides_from_rule(resolved_rule),
            erp=erp,
        )
        order_defaults = self._load_order_defaults()
        order_type_number = self._coerce_positive_int(
            resolved_rule.vorgangsart_id,
            order_defaults.order_type_number,
        )
        payment_type_number = self._coerce_positive_int(
            resolved_rule.zahlungsart_id,
            order_defaults.payment_type_number,
        )
        shipping_type_number = self._coerce_positive_int(
            resolved_rule.versandart_id,
            order_defaults.shipping_type_number,
        )

        vorgang_service = MicrotechVorgangService(erp=erp)
        so_vorgang = vorgang_service.get_special_object("soVorgang")
        if so_vorgang is None:
            raise ValueError("SpecialObject 'soVorgang' konnte nicht geladen werden.")

        is_new, known_beleg_nr = self._open_or_create_vorgang(
            order=order,
            vorgang_service=vorgang_service,
            so_vorgang=so_vorgang,
            order_type_number=order_type_number,
        )

        self._set_header_fields(
            order=order,
            so_vorgang=so_vorgang,
            payment_type_number=payment_type_number,
            shipping_type_number=shipping_type_number,
            payment_terms_text=resolved_rule.zahlungsbedingung,
        )
        self._add_positions(order=order, so_vorgang=so_vorgang, erp=erp)
        self._add_shipping_position(
            order=order,
            so_vorgang=so_vorgang,
            resolved_rule=resolved_rule,
        )
        dataset_debug = self._apply_rule_dataset_actions(
            order=order,
            so_vorgang=so_vorgang,
            resolved_rule=resolved_rule,
        )
        payment_debug = self._add_payment_position(
            order=order,
            so_vorgang=so_vorgang,
            resolved_rule=resolved_rule,
        )
        rule_debug = replace(
            payment_debug,
            dataset_actions_total=dataset_debug.total,
            dataset_actions_applied=dataset_debug.applied,
            dataset_set_field_requested=dataset_debug.set_field_requested,
            dataset_set_field_applied=dataset_debug.set_field_applied,
            dataset_create_position_requested=dataset_debug.create_position_requested,
            dataset_create_position_applied=dataset_debug.create_position_applied,
            dataset_created_position_erp_nrs=dataset_debug.created_position_erp_nrs,
            dataset_actions_note=dataset_debug.note,
        )
        logger.info(
            "Order {} rule debug: rule_id={}, rule_name='{}', dataset_actions_total={}, "
            "dataset_actions_applied={}, create_position_requested={}, create_position_applied={}, "
            "created_position_erp_nrs='{}', payment_position_requested={}, payment_position_added={}, "
            "payment_position_erp_nr='{}', payment_position_amount='{}', reason='{}'.",
            order.order_number,
            rule_debug.rule_id,
            rule_debug.rule_name,
            rule_debug.dataset_actions_total,
            rule_debug.dataset_actions_applied,
            rule_debug.dataset_create_position_requested,
            rule_debug.dataset_create_position_applied,
            ",".join(rule_debug.dataset_created_position_erp_nrs),
            rule_debug.payment_position_requested,
            rule_debug.payment_position_added,
            rule_debug.payment_position_erp_nr,
            rule_debug.payment_position_amount,
            rule_debug.payment_position_reason,
        )

        so_vorgang.Post()

        erp_order_id = (known_beleg_nr or "").strip()
        if is_new and not erp_order_id:
            erp_order_id = self._get_vorgang_field(so_vorgang=so_vorgang, field_name="BelegNr")
        if not erp_order_id:
            erp_order_id = known_beleg_nr or self._find_existing_beleg_nr(
                order=order,
                vorgang_service=vorgang_service,
            )
        logger.info(
            "Order {} posted as Vorgang BelegNr={} (new={}).",
            order.order_number,
            erp_order_id,
            is_new,
        )

        self._persist_erp_order_id(order=order, erp_order_id=erp_order_id)
        self._persist_erp_vorgang_id(
            order=order,
            erp_vorgang_id=self._get_vorgang_field(so_vorgang=so_vorgang, field_name="Bez"),
        )

        return OrderUpsertResult(
            order=order,
            erp_order_id=erp_order_id,
            is_new=is_new,
            rule_debug=rule_debug,
        )

    def _refresh_erp_order_id_graphql(
        self,
        *,
        order: Order,
        client: MicrotechGraphQLClientService,
        lookup_by_order_number_first: bool = False,
    ) -> str:
        order_number = (order.order_number or "").strip()
        if lookup_by_order_number_first and order_number:
            found = self._find_vorgang_by_auftr_nr_graphql(order=order, client=client)
            if found:
                beleg_nr, vorgang_id = found
                self._persist_erp_order_id(order=order, erp_order_id=beleg_nr)
                self._persist_erp_vorgang_id(order=order, erp_vorgang_id=vorgang_id)
                return beleg_nr

        existing_beleg_nr = (order.erp_order_id or "").strip()
        if existing_beleg_nr:
            try:
                job = client.request_vorgang(existing_beleg_nr)
            except GraphQLMicrotechError as exc:
                if not any(
                    fragment in str(exc).casefold()
                    for fragment in ("nicht gefunden", "not found", "kein vorgang")
                ):
                    raise
                job = {}
            vorgang = job.get("vorgang") or {}
            beleg_nr = str(vorgang.get("belegNr") or "").strip()
            if beleg_nr:
                self._assert_vorgang_customer(
                    order.customer.erp_nr if order.customer else None, vorgang.get("erpAddressNumber"),
                )
                self._persist_erp_order_id(order=order, erp_order_id=beleg_nr)
                self._persist_erp_vorgang_id(
                    order=order,
                    erp_vorgang_id=str(vorgang.get("description") or "").strip(),
                )
                return beleg_nr
            self._clear_erp_order_id(order=order)

        if not order_number:
            return ""

        if not lookup_by_order_number_first:
            found = self._find_vorgang_by_auftr_nr_graphql(order=order, client=client)
            if found:
                beleg_nr, vorgang_id = found
                self._persist_erp_order_id(order=order, erp_order_id=beleg_nr)
                self._persist_erp_vorgang_id(order=order, erp_vorgang_id=vorgang_id)
                return beleg_nr
        return ""

    @staticmethod
    def _find_vorgang_by_auftr_nr_graphql(
        *, order: Order, client: MicrotechGraphQLClientService,
    ) -> tuple[str, str] | None:
        order_number = (order.order_number or "").strip()
        if not order_number:
            return None
        customer_erp_nr = (order.customer.erp_nr or "").strip() if order.customer else ""
        record = OrderUpsertMicrotechService.find_vorgang_by_auftr_nr_graphql(
            order_number=order_number, client=client, customer_erp_nr=customer_erp_nr,
        )
        if record is None:
            return None
        OrderUpsertMicrotechService._assert_vorgang_customer(customer_erp_nr, record.get("AdrNr"))
        return str(record["BelegNr"]).strip(), str(record.get("Bez") or "").strip()

    @staticmethod
    def find_vorgang_by_auftr_nr_graphql(
        *, order_number: str, client: MicrotechGraphQLClientService, customer_erp_nr: str = "",
    ) -> dict[str, Any] | None:
        order_number = order_number.strip()
        if not order_number:
            raise ValueError("Auftragsnummer fehlt.")
        quoted_order_number = order_number.replace("'", "''")
        result = client.poll_dataset_records(
            {
                "dataset": "Vorgang",
                "indexField": "BelegNr",
                "range": {"fromValues": [""], "toValues": ["ZZZZZZZZZZZZZZ"]},
                "filter": f"AuftrNr = '{quoted_order_number}'",
                "fields": ["BelegNr", "AuftrNr", "AdrNr", "Bez"],
                "limit": 20,
            },
            timeout=180,
        )
        records = result.get("records") or result.get("vorgaenge") or []
        candidates = [
            record for record in records
            if isinstance(record, dict)
            and str(record.get("AuftrNr") or "").strip() == order_number
            and str(record.get("BelegNr") or "").strip()
        ]
        if customer_erp_nr:
            customer_matches = [
                record for record in candidates
                if str(record.get("AdrNr") or "").strip() == customer_erp_nr
            ]
            if customer_matches:
                candidates = customer_matches
        by_beleg_nr = {str(record["BelegNr"]).strip(): record for record in candidates}
        if len(by_beleg_nr) > 1 or (by_beleg_nr and result.get("hasMore")):
            raise ValueError(
                f"Mehrere Microtech-Vorgänge zur Auftragsnummer {order_number} gefunden. "
                "Der Zoll-CSV-Export benötigt eine eindeutige Zuordnung."
            )
        if by_beleg_nr:
            return next(iter(by_beleg_nr.values()))
        return None

    @staticmethod
    def _assert_vorgang_customer(expected: object, actual: object) -> None:
        """Do not write a verified contact snapshot into someone else's order."""
        expected = str(expected or "").strip()
        actual = str(actual or "").strip()
        if expected and actual and expected.lstrip("0") != actual.lstrip("0"):
            raise ValueError(f"Der Vorgang gehört zum Kunden {actual} statt {expected}. Bitte die Zuordnung prüfen.")

    def _upsert_order_graphql(self, *, order: Order, client: MicrotechGraphQLClientService) -> OrderUpsertResult:
        from orders.services.order_price import OrderPriceService

        pricing = OrderPriceService()
        resolved_rule = resolve_order_rule_with_mode(order)
        existing_beleg_nr = self._refresh_erp_order_id_graphql(order=order, client=client)
        if existing_beleg_nr:
            remote_vorgangsart_id = self._read_remote_vorgangsart_graphql(
                client=client,
                beleg_nr=existing_beleg_nr,
            )
            self._assert_remote_vorgangsart_allows_update(
                order=order,
                remote_vorgangsart_id=remote_vorgangsart_id,
            )
        pricing.ensure_snapshot(order)
        verified_customer = self._ensure_customer_synced(
            order,
            na1_mode=resolved_rule.na1_mode,
            na1_static_value=resolved_rule.na1_static_value,
            customer_input_overrides=self._customer_input_overrides_from_rule(resolved_rule),
            erp=client,
        )
        order_defaults = self._load_order_defaults()
        order_type_number = self._coerce_positive_int(resolved_rule.vorgangsart_id, order_defaults.order_type_number)
        positions, rule_debug = self._build_graphql_positions(order=order, resolved_rule=resolved_rule, client=client)
        input_data, create_input = self._build_graphql_order_inputs(
            order=order,
            positions=positions,
            order_type_number=order_type_number,
            customer_number=order.customer.erp_nr,
            resolved_rule=resolved_rule,
            contact_fields=self._vorgang_contact_fields(verified_customer),
        )

        expected_prices = pricing.expected_export(order, positions)
        if existing_beleg_nr:
            job = client.update_vorgang(existing_beleg_nr, input_data)
            is_new = False
        else:
            job = client.create_vorgang(create_input)
            is_new = True

        vorgang = job.get("vorgang") or {}
        erp_order_id = str(vorgang.get("belegNr") or existing_beleg_nr or "").strip()
        if erp_order_id:
            self._persist_erp_order_id(order=order, erp_order_id=erp_order_id)
        self._persist_erp_vorgang_id(
            order=order,
            erp_vorgang_id=str(vorgang.get("description") or "").strip(),
        )

        pricing.verify_export(expected_prices, client.request_vorgang(erp_order_id))
        return OrderUpsertResult(
            order=order,
            erp_order_id=erp_order_id,
            is_new=is_new,
            rule_debug=rule_debug,
        )

    @staticmethod
    def _vorgang_contact_fields(customer: dict[str, Any] | None) -> dict[str, str]:
        """Copy the selected people into the Vorgang's independent contact fields.

        COM Append/Edit may retain an older person even if StdKz is correct.
        The Vorgang has no AspNr link. Empty optional values must replace the
        previous person's phone, email, etc. on both create and update.
        """
        from customer.services.customer_upsert_microtech import _to_int

        fields = {}
        if not customer:
            return fields
        for prefix, key in (("ReAsp", "defaultBillingAddressNumber"), ("LiAsp", "defaultShippingAddressNumber")):
            sub = _to_int(customer.get(key))
            if sub is None:
                continue
            contacts = [
                contact for postal in customer.get("addresses") or []
                if isinstance(postal, dict) and _to_int(postal.get("addressSubNumber")) == sub
                for contact in postal.get("contacts") or []
                if isinstance(contact, dict) and contact.get("isDefault")
            ]
            if len(contacts) > 1:
                raise ValueError(f"Mehrere Standard-Ansprechpartner an Microtech-Anschrift {sub}.")
            if not contacts or not CustomerUpsertMicrotechService.has_contact_name(contacts[0]):
                continue
            selected = contacts[0]
            for suffix, source in (
                ("Anr", "salutation"), ("VNa", "firstName"), ("NNa", "lastName"),
                ("Ansp", "displayName"), ("Abt", "department"), ("Tel1", "phone"), ("EMail1", "email"),
            ):
                fields[prefix + suffix] = str(selected.get(source) or "").strip()
        return fields

    def _build_graphql_order_inputs(
        self,
        *,
        order: Order,
        positions: list[dict[str, str]],
        order_type_number: int,
        customer_number: str,
        resolved_rule: ResolvedOrderRule,
        contact_fields: dict[str, str] | None = None,
    ) -> tuple[dict, dict]:
        """Build update/create inputs through the editable Vorgang mapping."""
        code_input = {
            "orderNumber": (order.order_number or "").strip() or (order.api_id or "").strip(),
            "description": order.description or f"Shopware Bestellung {order.order_number}",
            "currency": (getattr(order, "shopware_price_snapshot", {}) or {}).get("currency", "EUR"),
            "vorgangArt": order_type_number,
            "customerNumber": customer_number,
        }
        from microtech.rule_engine.mapping_resolver import resolve_order_mapping_fields

        mapped_input = resolve_order_mapping_fields(order=order, code_values=code_input)
        mapped_input = mapped_input or code_input
        if contact_fields:
            self._assert_vorgang_customer(customer_number, mapped_input.get("customerNumber"))
        if getattr(order, "shopware_price_snapshot", None) and mapped_input.get("currency") != code_input["currency"]:
            raise ValueError("Regel-Mapping verändert die Währung der Shopware-Bestellung.")
        update_input = {
            key: mapped_input[key]
            for key in ("orderNumber", "description", "currency")
            if key in mapped_input
        }
        update_input["positions"] = positions
        create_input = {
            **update_input,
            "vorgangArt": self._coerce_positive_int(
                mapped_input.get("vorgangArt"),
                order_type_number,
            ),
            "customerNumber": mapped_input.get("customerNumber", customer_number),
        }
        dataset_fields = [
            {"name": action.dataset_field_name, "value": action.target_value}
            for action in resolved_rule.dataset_actions
            if action.action_type == MicrotechOrderRuleAction.ActionType.SET_FIELD
            and self._is_vorgang_dataset_action(action)
        ]
        configured_fields = {item["name"].strip().casefold() for item in dataset_fields}
        dataset_fields.extend(
            {"name": name, "value": value}
            for name, value in (contact_fields or {}).items() if name.casefold() not in configured_fields
        )
        if dataset_fields:
            update_input["datasetFields"] = dataset_fields
            create_input["datasetFields"] = dataset_fields
        return update_input, create_input

    @staticmethod
    def _read_remote_vorgangsart_graphql(*, client: MicrotechGraphQLClientService, beleg_nr: str) -> object:
        """Read the current remote type before an existing Vorgang is updated."""
        result = client.request_vorgang(beleg_nr)
        vorgang = (result or {}).get("vorgang") or {}
        return vorgang.get("vorgangArt")

    @classmethod
    def _assert_remote_vorgangsart_allows_update(
        cls,
        *,
        order: Order,
        remote_vorgangsart_id: object,
    ) -> int:
        """Reject updates once the webshop Vorgang has been converted in Microtech.

        A manual re-export may update an existing order-type Vorgang, but must
        never update a document that Microtech has converted to another type
        (for example a Rechnung). The configured webshop order type is the
        single source of truth for this check.
        """
        expected_vorgangsart_id = cls._load_order_defaults().order_type_number
        actual_vorgangsart_id = cls._parse_positive_int(remote_vorgangsart_id)
        if actual_vorgangsart_id is None:
            raise ValueError(
                "Microtech-Vorgangsart konnte vor dem Update nicht gelesen werden; "
                "der Export wird vorsichtshalber abgebrochen."
            )
        if actual_vorgangsart_id != expected_vorgangsart_id:
            raise ValueError(
                f"Bestellung {order.order_number or order.pk} wird nicht erneut exportiert: "
                f"Der Microtech-Vorgang hat Vorgangsart {actual_vorgangsart_id}, "
                f"erwartet wird die konfigurierte Webshop-Vorgangsart {expected_vorgangsart_id}."
            )
        return actual_vorgangsart_id

    def _build_graphql_positions(
        self,
        *,
        order: Order,
        resolved_rule: ResolvedOrderRule,
        client: MicrotechGraphQLClientService,
        allow_remote_article_lookup: bool = True,
    ) -> tuple[list[dict[str, str]], OrderRuleDebugInfo]:
        from orders.services.order_price import OrderPriceService

        pricing = OrderPriceService()
        details = self._sort_order_details(order.details.all())
        artikel_service = MicrotechArtikelService(erp=client) if allow_remote_article_lookup else None
        article_name_cache: dict[str, str] = {}
        article_raw_unit_cache: dict[str, str] = {}
        product_unit_map = self._build_product_unit_map(details)
        product_export_text_map = self._build_product_export_text_map(details)
        append_customs_metadata = self._has_swiss_billing_address(order)
        positions: list[dict[str, str]] = []

        for detail in details:
            erp_nr = (detail.erp_nr or "").strip()
            if not erp_nr:
                continue
            unit = self._resolve_position_unit(
                detail=detail,
                erp_nr=erp_nr,
                artikel_service=artikel_service,
                product_unit_map=product_unit_map,
                article_name_cache=article_name_cache,
                article_raw_unit_cache=article_raw_unit_cache,
            )
            position = {
                "erpNumber": erp_nr,
                "quantity": str(detail.quantity or 1),
                "unit": unit,
                "price": self._format_graphql_decimal(pricing.unit_price(detail)),
            }
            position_name = self._resolve_position_name(
                detail=detail,
                erp_nr=erp_nr,
                artikel_service=artikel_service,
                article_name_cache=article_name_cache,
                product_export_text_map=product_export_text_map,
                append_customs_metadata=append_customs_metadata,
            )
            if position_name:
                position["name"] = position_name

            from microtech.rule_engine.mapping_resolver import resolve_order_position_mapping_fields

            mapped_position = resolve_order_position_mapping_fields(
                detail=detail,
                code_values=position,
            )
            if mapped_position:
                position = {
                    **position,
                    **{key: value for key, value in mapped_position.items() if value not in (None, "")},
                }
            # The GraphQL wrapper accepts an article number or a text name,
            # never both on one position. Article positions keep their number.
            if position.get("erpNumber"):
                position.pop("name", None)
            if getattr(order, "shopware_price_snapshot", None):
                position["priceIsGross"] = pricing.is_gross(order)
                pricing.validate_position(detail, position)
            positions.append(position)

        configured_shipping_erp_nr = self._configured_shipping_erp_nr(resolved_rule=resolved_rule)
        shipping_erp_nr = configured_shipping_erp_nr or DEFAULT_SHIPPING_ERP_NR
        shipping_action_applied = bool(
            configured_shipping_erp_nr
            and order.shipping_costs
            and order.shipping_costs > Decimal("0")
        )
        shipping_price = pricing.shipping_price(order)
        if shipping_price > Decimal("0"):
            positions.append(
                {
                    "erpNumber": shipping_erp_nr,
                    "quantity": "1",
                    "unit": DEFAULT_UNIT,
                    "price": self._format_graphql_decimal(shipping_price),
                    **({"priceIsGross": pricing.is_gross(order)} if getattr(order, "shopware_price_snapshot", None) else {}),
                }
            )

        rule_debug = self._build_graphql_rule_debug(
            order=order,
            resolved_rule=resolved_rule,
            positions=positions,
            shipping_action_applied=shipping_action_applied,
            shipping_erp_nr=configured_shipping_erp_nr or "",
        )
        return positions, rule_debug

    def _build_graphql_rule_debug(
        self,
        *,
        order: Order,
        resolved_rule: ResolvedOrderRule,
        positions: list[dict[str, str]],
        shipping_action_applied: bool = False,
        shipping_erp_nr: str = "",
    ) -> OrderRuleDebugInfo:
        extra_created: list[str] = []
        text_created: list[str] = []
        last_extra_position: dict | None = None
        set_field_requested = 0
        set_field_applied = 0
        notes: list[str] = []
        for action in resolved_rule.dataset_actions:
            if action.action_type == MicrotechOrderRuleAction.ActionType.SET_FIELD:
                set_field_requested += 1
                if self._is_vorgang_dataset_action(action):
                    set_field_applied += 1
                elif self._is_vorgang_position_dataset_action(action):
                    if last_extra_position is None:
                        notes.append("VorgangPosition-Feld ohne Zusatzposition übersprungen.")
                        continue
                    last_extra_position.setdefault("datasetFields", []).append(
                        {"name": action.dataset_field_name, "value": action.target_value}
                    )
                    set_field_applied += 1
                elif not self._is_adressen_dataset_action(action):
                    notes.append(
                        f"Dataset {action.dataset_source_identifier or action.dataset_name} wird nicht unterstützt."
                    )
                continue
            if action.action_type == MicrotechOrderRuleAction.ActionType.CREATE_TEXT_POSITION:
                name = (action.target_value or "").strip()
                if not name:
                    continue
                positions.append(self._build_graphql_text_position(name=name))
                text_created.append(name)
                continue
            if action.action_type != MicrotechOrderRuleAction.ActionType.CREATE_EXTRA_POSITION:
                continue
            erp_nr = (action.target_value or "").strip()
            if not erp_nr or erp_nr in extra_created:
                continue
            positions.append(self._build_graphql_special_position(erp_nr=erp_nr))
            last_extra_position = positions[-1]
            extra_created.append(erp_nr)

        payment_info = self._build_graphql_payment_position(
            order=order,
            resolved_rule=resolved_rule,
            positions=positions,
        )
        if shipping_erp_nr:
            if shipping_action_applied:
                notes.append(f"Versandposition '{shipping_erp_nr}' wurde mit den Versandkosten angelegt.")
            else:
                notes.append(f"Versandposition '{shipping_erp_nr}' konfiguriert, aber keine Versandkosten vorhanden.")
        if text_created:
            notes.append(f"{len(text_created)} Textposition(en) wurden angelegt.")
        return replace(
            payment_info,
            dataset_actions_total=len(resolved_rule.dataset_actions),
            dataset_actions_applied=len(extra_created) + len(text_created) + int(shipping_action_applied) + set_field_applied,
            dataset_set_field_requested=set_field_requested,
            dataset_set_field_applied=set_field_applied,
            dataset_create_position_requested=sum(
                1
                for action in resolved_rule.dataset_actions
                if action.action_type in {
                    MicrotechOrderRuleAction.ActionType.CREATE_EXTRA_POSITION,
                    MicrotechOrderRuleAction.ActionType.CREATE_TEXT_POSITION,
                }
            ),
            dataset_create_position_applied=len(extra_created) + len(text_created),
            dataset_created_position_erp_nrs=tuple(extra_created),
            dataset_actions_note=" ".join(notes),
        )

    def _build_graphql_payment_position(
        self,
        *,
        order: Order,
        resolved_rule: ResolvedOrderRule,
        positions: list[dict[str, str]],
    ) -> OrderRuleDebugInfo:
        rule_id = resolved_rule.rule_id
        rule_name = (resolved_rule.rule_name or "").strip()
        if not resolved_rule.add_payment_position:
            return OrderRuleDebugInfo(
                rule_id=rule_id,
                rule_name=rule_name,
                payment_position_requested=False,
                payment_position_added=False,
                payment_position_reason="Regel fordert keine Zahlungs-Zusatzposition an.",
                payment_position_erp_nr=(resolved_rule.payment_position_erp_nr or "").strip(),
            )
        erp_nr = (resolved_rule.payment_position_erp_nr or "").strip()
        if not erp_nr:
            return OrderRuleDebugInfo(
                rule_id=rule_id,
                rule_name=rule_name,
                payment_position_requested=True,
                payment_position_added=False,
                payment_position_reason="Zahlungs-Zusatzposition aktiviert, aber ERP-Nr ist leer.",
                payment_position_erp_nr="",
            )
        amount = self._resolve_payment_position_amount(order=order, resolved_rule=resolved_rule)
        position = self._build_graphql_special_position(erp_nr=erp_nr)
        if amount is not None:
            position["price"] = self._format_graphql_decimal(amount)
        positions.append(position)
        return OrderRuleDebugInfo(
            rule_id=rule_id,
            rule_name=rule_name,
            payment_position_requested=True,
            payment_position_added=True,
            payment_position_reason=f"Zahlungs-Zusatzposition '{erp_nr}' wurde fuer GraphQL vorgemerkt.",
            payment_position_erp_nr=erp_nr,
            payment_position_amount=amount,
        )

    @staticmethod
    def _build_graphql_special_position(*, erp_nr: str) -> dict[str, str]:
        """Build a rule-generated position with the unit required by the Vorgang API."""
        return {"erpNumber": erp_nr, "quantity": "1", "unit": DEFAULT_UNIT}

    @staticmethod
    def _build_graphql_text_position(*, name: str) -> dict[str, str]:
        """Build a pure text row; the wrapper writes ``name`` only to ``VorgangPosition.Bez``."""
        return {"name": name}

    @staticmethod
    def _format_graphql_decimal(value: Decimal | None) -> str:
        if value is None:
            return ""
        rendered = format(value, "f")
        if "." in rendered:
            whole, fraction = rendered.split(".", 1)
            rendered = whole + "." + fraction.rstrip("0").ljust(2, "0")
        else:
            rendered += ".00"
        return rendered.replace(".", ",")

    def _ensure_customer_synced(
        self,
        order: Order,
        *,
        na1_mode: str = "auto",
        na1_static_value: str = "",
        customer_input_overrides: dict[str, str] | None = None,
        erp: Any | None = None,
    ) -> dict[str, Any] | None:
        customer = order.customer
        if not customer:
            raise ValueError("Order has no customer assigned.")
        if order.billing_address is None:
            raise ValueError("Order has no billing address. Tax category must always use the order billing address.")

        logger.info("Syncing customer {} to Microtech before order upsert.", customer.pk)
        upsert_result = CustomerUpsertMicrotechService().upsert_customer(
            customer,
            shipping_address=order.shipping_address,
            billing_address=order.billing_address,
            na1_mode=na1_mode,
            na1_static_value=na1_static_value,
            input_overrides=customer_input_overrides,
            erp=erp,
        )
        logger.info(
            "Customer {} sync finished before order {}: erp_nr={}, shipping_ans_nr={}, billing_ans_nr={}, "
            "is_new_customer={}, shopware_updated={}.",
            customer.pk,
            order.order_number,
            upsert_result.erp_nr,
            upsert_result.shipping_ans_nr,
            upsert_result.billing_ans_nr,
            upsert_result.is_new_customer,
            upsert_result.shopware_updated,
        )
        customer.refresh_from_db()

        if not customer.erp_nr:
            raise ValueError("Customer ERP number could not be determined after upsert.")
        return upsert_result.verified_customer

    @staticmethod
    def _customer_input_overrides_from_rule(resolved_rule: ResolvedOrderRule) -> dict[str, str]:
        """Translate supported customer-master dataset actions for GraphQL.

        The order trigger has the order's invoice address in scope.  Its
        ``Adressen.UStKat`` action must consequently be written during the
        preceding customer upsert, not to the later ``Vorgang`` payload.
        Other Adressen fields deliberately stay unsupported until the wrapper
        exposes a typed GraphQL input for them.
        """
        overrides: dict[str, str] = {}
        for action in resolved_rule.dataset_actions:
            if action.action_type != MicrotechOrderRuleAction.ActionType.SET_FIELD:
                continue
            if not OrderUpsertMicrotechService._is_adressen_dataset_action(action):
                continue
            if (action.dataset_field_name or "").strip().casefold() != "ustkat":
                logger.warning(
                    "Order rule action for unsupported Adressen field '{}' ignored.",
                    action.dataset_field_name,
                )
                continue
            overrides["taxCategory"] = action.target_value
        return overrides

    @staticmethod
    def _is_adressen_dataset_action(action: ResolvedDatasetAction) -> bool:
        source = (action.dataset_source_identifier or "").strip().casefold()
        name = (action.dataset_name or "").strip().casefold()
        return source == "adressen - adressen" or name == "adressen"

    def _open_or_create_vorgang(
        self,
        *,
        order: Order,
        vorgang_service: MicrotechVorgangService,
        so_vorgang,
        order_type_number: int,
    ) -> tuple[bool, str]:
        existing_beleg_nr = self._find_existing_beleg_nr(order=order, vorgang_service=vorgang_service)
        if existing_beleg_nr:
            so_vorgang.Edit(existing_beleg_nr)
            self._delete_all_positions(so_vorgang)
            logger.info(
                "Reusing existing Vorgang for order {} (BelegNr={}).",
                order.order_number,
                existing_beleg_nr,
            )
            return False, existing_beleg_nr

        so_vorgang.Append(order_type_number, order.customer.erp_nr)
        new_beleg_nr = self._get_vorgang_field(so_vorgang=so_vorgang, field_name="BelegNr")
        if new_beleg_nr:
            self._persist_erp_order_id(order=order, erp_order_id=new_beleg_nr)
            logger.info(
                "Captured Microtech BelegNr {} directly after Append for order {}.",
                new_beleg_nr,
                order.order_number,
            )
        return True, new_beleg_nr

    def _find_existing_beleg_nr(
        self,
        *,
        order: Order,
        vorgang_service: MicrotechVorgangService,
    ) -> str:
        existing_id = (order.erp_order_id or "").strip()
        if existing_id:
            if vorgang_service.find(existing_id):
                return existing_id
            logger.warning(
                "Stored erp_order_id {} for order {} not found in Microtech. "
                "Creating a new Vorgang and replacing obsolete id.",
                existing_id,
                order.order_number,
            )
            self._clear_erp_order_id(order=order)
            return ""

        # Primary business key for fallback search should be order_number.
        # Keep api_id only as backward-compatible fallback for records created before this change.
        auftr_nr_candidates: list[str] = []
        order_number = (order.order_number or "").strip()
        api_id = (order.api_id or "").strip()
        if order_number:
            auftr_nr_candidates.append(order_number)
        if api_id and api_id not in auftr_nr_candidates:
            auftr_nr_candidates.append(api_id)

        customer_erp_nr = (order.customer.erp_nr or "").strip() if order.customer else ""

        for auftr_nr in auftr_nr_candidates:
            beleg_nr = self._find_beleg_nr_by_auftr_nr(
                vorgang_service=vorgang_service,
                auftr_nr=auftr_nr,
                customer_erp_nr=customer_erp_nr,
            )
            if beleg_nr:
                logger.info(
                    "Found existing Vorgang by AuftrNr for order {} (AuftrNr={}, BelegNr={}).",
                    order.order_number,
                    auftr_nr,
                    beleg_nr,
                )
                return beleg_nr

        return ""

    @staticmethod
    def _find_beleg_nr_by_auftr_nr(
        *,
        vorgang_service: MicrotechVorgangService,
        auftr_nr: str,
        customer_erp_nr: str,
    ) -> str:
        if not auftr_nr:
            return ""
        if not vorgang_service.set_filter({"AuftrNr": auftr_nr}):
            return ""

        try:
            dataset = vorgang_service.dataset
            if dataset.RecordCount < 1:
                return ""

            dataset.First()
            first_beleg_nr = ""
            while not dataset.Eof:
                beleg_nr = str(vorgang_service.get_field("BelegNr") or "").strip()
                adr_nr = str(vorgang_service.get_field("AdrNr") or "").strip()
                if beleg_nr and not first_beleg_nr:
                    first_beleg_nr = beleg_nr
                if beleg_nr and customer_erp_nr and adr_nr == customer_erp_nr:
                    return beleg_nr
                dataset.Next()
            return first_beleg_nr
        finally:
            vorgang_service.clear_filter()

    @staticmethod
    def _delete_all_positions(so_vorgang) -> None:
        positionen = so_vorgang.Positionen
        while positionen.DataSet.RecordCount > 0:
            positionen.DataSet.First()
            positionen.DataSet.Delete()

    def _set_header_fields(
        self,
        *,
        order: Order,
        so_vorgang,
        payment_type_number: int,
        shipping_type_number: int,
        payment_terms_text: str = "",
    ) -> None:
        auftr_nr = (order.order_number or "").strip() or (order.api_id or "").strip()
        self._set_vorgang_field(so_vorgang=so_vorgang, field_name="AuftrNr", value=auftr_nr)
        description = order.description or f"Shopware Bestellung {order.order_number}"
        self._set_vorgang_field(so_vorgang=so_vorgang, field_name="Bez", value=description)
        self._set_optional_vorgang_field(
            so_vorgang=so_vorgang,
            field_name="ZahlArt",
            value=payment_type_number,
        )
        self._set_optional_vorgang_field(
            so_vorgang=so_vorgang,
            field_name="VsdArt",
            value=shipping_type_number,
        )
        if (payment_terms_text or "").strip():
            self._set_optional_vorgang_field(
                so_vorgang=so_vorgang,
                field_name="ZahlBed",
                value=payment_terms_text,
            )

    def _add_positions(self, *, order: Order, so_vorgang, erp) -> None:
        details = self._sort_order_details(order.details.all())
        artikel_service = MicrotechArtikelService(erp=erp)
        article_name_cache: dict[str, str] = {}
        article_raw_unit_cache: dict[str, str] = {}
        product_unit_map = self._build_product_unit_map(details)
        product_export_text_map = self._build_product_export_text_map(details)
        append_customs_metadata = self._has_swiss_billing_address(order)

        for detail in details:
            erp_nr = (detail.erp_nr or "").strip()
            if not erp_nr:
                logger.warning(
                    "OrderDetail {} has no erp_nr, skipping position.",
                    detail.pk,
                )
                continue

            unit = self._resolve_position_unit(
                detail=detail,
                erp_nr=erp_nr,
                artikel_service=artikel_service,
                product_unit_map=product_unit_map,
                article_name_cache=article_name_cache,
                article_raw_unit_cache=article_raw_unit_cache,
            )
            quantity = detail.quantity or 1
            position_name = self._resolve_position_name(
                detail=detail,
                erp_nr=erp_nr,
                artikel_service=artikel_service,
                article_name_cache=article_name_cache,
                product_export_text_map=product_export_text_map,
                append_customs_metadata=append_customs_metadata,
            )

            so_vorgang.Positionen.Add(quantity, unit, erp_nr)
            if self._requires_microtech_base_price(unit):
                self._set_position_name(
                    so_vorgang=so_vorgang,
                    position_name=position_name,
                )
            else:
                self._set_position_price(
                    so_vorgang=so_vorgang,
                    price=detail.unit_price,
                    position_name=position_name,
                )

    @staticmethod
    def _build_product_unit_map(details: list[OrderDetail]) -> dict[str, str]:
        erp_nrs = {(detail.erp_nr or "").strip() for detail in details if (detail.erp_nr or "").strip()}
        if not erp_nrs:
            return {}
        rows = (
            Product.objects
            .filter(erp_nr__in=erp_nrs)
            .exclude(unit__isnull=True)
            .exclude(unit="")
            .values_list("erp_nr", "unit")
        )
        return {str(erp_nr).strip(): str(unit).strip() for erp_nr, unit in rows if erp_nr and unit}

    @staticmethod
    def _sort_order_details(details) -> list[OrderDetail]:
        """Sort regular order positions by ERP article number before adding extras."""
        def sort_key(detail: OrderDetail) -> tuple[tuple[tuple[int, int | str], ...], str, int]:
            erp_nr = (detail.erp_nr or "").strip()
            parts = tuple(
                (0, int(part)) if part.isdigit() else (1, part.casefold())
                for part in re.split(r"(\d+)", erp_nr)
            )
            return parts, erp_nr.casefold(), int(detail.pk or 0)

        return sorted(details, key=sort_key)

    @classmethod
    def _build_product_export_text_map(cls, details: list[OrderDetail]) -> dict[str, str]:
        erp_nrs = {(detail.erp_nr or "").strip() for detail in details if (detail.erp_nr or "").strip()}
        if not erp_nrs:
            return {}

        rows = (
            Product.objects
            .filter(erp_nr__in=erp_nrs)
            .values_list("erp_nr", "customs_tariff_number", "weight_gross", "weight_net")
        )
        result: dict[str, str] = {}
        for erp_nr, customs_tariff_number, weight_gross, weight_net in rows:
            if not erp_nr:
                continue
            export_text = cls._build_export_metadata_text(
                customs_tariff_number=customs_tariff_number,
                weight_gross=weight_gross,
                weight_net=weight_net,
            )
            if export_text:
                result[str(erp_nr).strip()] = export_text
        return result

    @staticmethod
    def _resolve_position_unit(
        *,
        detail: OrderDetail,
        erp_nr: str,
        artikel_service: MicrotechArtikelService | None,
        product_unit_map: dict[str, str],
        article_name_cache: dict[str, str],
        article_raw_unit_cache: dict[str, str],
    ) -> str:
        raw_unit = article_raw_unit_cache.get(erp_nr)
        if raw_unit is None:
            raw_unit = ""
            if artikel_service is not None:
                try:
                    found = artikel_service.find(erp_nr, index_field="ArtNr") or artikel_service.find(erp_nr)
                    if found:
                        raw_unit = str(artikel_service.get_unit(raw=True) or "").strip()
                        article_name_cache.setdefault(erp_nr, str(artikel_service.get_name() or "").strip())
                except Exception:
                    logger.exception(
                        "Failed to load raw article unit (Einh) for erp_nr {} while building order positions.",
                        erp_nr,
                    )
            article_raw_unit_cache[erp_nr] = raw_unit

        return raw_unit or product_unit_map.get(erp_nr) or (detail.unit or "").strip() or DEFAULT_UNIT

    @staticmethod
    def _requires_microtech_base_price(unit: str) -> bool:
        normalized = (unit or "").strip().replace(" ", "")
        return normalized.startswith("%")

    @classmethod
    def _has_swiss_billing_address(cls, order: Order) -> bool:
        billing_address = getattr(order, "billing_address", None)
        country_code = str(getattr(billing_address, "country_code", "") or "").strip().upper()
        return country_code in cls._SWISS_COUNTRY_CODES

    @staticmethod
    def _configured_shipping_erp_nr(*, resolved_rule: ResolvedOrderRule) -> str | None:
        for action in resolved_rule.dataset_actions:
            if action.action_type != MicrotechOrderRuleAction.ActionType.CREATE_SHIPPING_POSITION:
                continue
            erp_nr = (action.target_value or "").strip().upper()
            if erp_nr in {"V", "F"}:
                return erp_nr
            logger.warning(
                "Order rule {} ('{}') uses invalid shipping article '{}'; expected V or F.",
                resolved_rule.rule_id,
                resolved_rule.rule_name,
                erp_nr,
            )
        return None

    def _add_shipping_position(
        self,
        *,
        order: Order,
        so_vorgang,
        resolved_rule: ResolvedOrderRule,
    ) -> None:
        if not order.shipping_costs or order.shipping_costs <= Decimal("0"):
            return

        shipping_erp_nr = (
            self._configured_shipping_erp_nr(resolved_rule=resolved_rule)
            or DEFAULT_SHIPPING_ERP_NR
        )
        so_vorgang.Positionen.Add(1, DEFAULT_UNIT, shipping_erp_nr)
        self._set_position_price(
            so_vorgang=so_vorgang,
            price=order.shipping_costs,
        )

    def _apply_rule_dataset_actions(
        self,
        *,
        order: Order,
        so_vorgang,
        resolved_rule: ResolvedOrderRule,
    ) -> DatasetActionDebugInfo:
        if not resolved_rule.dataset_actions:
            return DatasetActionDebugInfo(note="Keine Dataset-Aktionen in der Regel vorhanden.")

        created_extra_position = False
        total = 0
        applied = 0
        set_field_requested = 0
        set_field_applied = 0
        create_position_requested = 0
        create_position_applied = 0
        created_erp_nrs: list[str] = []
        seen_created_erp_nrs: set[str] = set()
        notes: list[str] = []

        for action in resolved_rule.dataset_actions:
            total += 1
            if action.action_type == MicrotechOrderRuleAction.ActionType.CREATE_SHIPPING_POSITION:
                shipping_erp_nr = self._configured_shipping_erp_nr(resolved_rule=resolved_rule)
                if shipping_erp_nr and order.shipping_costs and order.shipping_costs > Decimal("0"):
                    applied += 1
                continue

            if action.action_type == MicrotechOrderRuleAction.ActionType.CREATE_EXTRA_POSITION:
                create_position_requested += 1
                erp_nr = (action.target_value or "").strip()
                if not erp_nr:
                    notes.append("create_extra_position skipped: empty ERP-Nr")
                    continue
                if erp_nr in seen_created_erp_nrs:
                    notes.append(f"duplicate create_extra_position skipped: {erp_nr}")
                    continue
                seen_created_erp_nrs.add(erp_nr)
                so_vorgang.Positionen.Add(1, DEFAULT_UNIT, erp_nr)
                created_extra_position = True
                create_position_applied += 1
                applied += 1
                created_erp_nrs.append(erp_nr)
                logger.info(
                    "Order {}: created extra position with ERP-Nr '{}'.",
                    order.order_number,
                    erp_nr,
                )
                continue

            if action.action_type == MicrotechOrderRuleAction.ActionType.CREATE_TEXT_POSITION:
                create_position_requested += 1
                name = (action.target_value or "").strip()
                if not name:
                    notes.append("create_text_position skipped: empty name")
                    continue
                position_dataset = so_vorgang.Positionen.DataSet
                position_dataset.Append()
                written = self._set_dataset_field(
                    dataset=position_dataset,
                    field_name="Bez",
                    value=name,
                    field_type_hint="Info",
                )
                if not written:
                    position_dataset.Cancel()
                    notes.append("create_text_position failed: VorgangPosition.Bez")
                    logger.warning(
                        "Order {}: failed to create text position with name '{}'.",
                        order.order_number,
                        name,
                    )
                    continue
                position_dataset.Post()
                create_position_applied += 1
                applied += 1
                logger.info(
                    "Order {}: created text position with name '{}'.",
                    order.order_number,
                    name,
                )
                continue

            if action.action_type != MicrotechOrderRuleAction.ActionType.SET_FIELD:
                notes.append(f"unknown action_type={action.action_type}")
                logger.warning(
                    "Order {}: unknown dataset action_type '{}', skipping.",
                    order.order_number,
                    action.action_type,
                )
                continue

            set_field_requested += 1
            if self._is_vorgang_dataset_action(action):
                written = self._set_dataset_field(
                    dataset=so_vorgang.DataSet,
                    field_name=action.dataset_field_name,
                    value=action.target_value,
                    field_type_hint=action.dataset_field_type,
                )
                if not written:
                    notes.append(f"set_field failed: Vorgang.{action.dataset_field_name}")
                    logger.warning(
                        "Order {}: failed to set Vorgang field '{}' to '{}'.",
                        order.order_number,
                        action.dataset_field_name,
                        action.target_value,
                    )
                else:
                    set_field_applied += 1
                    applied += 1
                continue

            if self._is_vorgang_position_dataset_action(action):
                if not created_extra_position:
                    notes.append("VorgangPosition set_field skipped: no extra position created")
                    logger.warning(
                        "Order {}: action on VorgangPosition skipped because no extra position was created.",
                        order.order_number,
                    )
                    continue
                position_dataset = so_vorgang.Positionen.DataSet
                position_dataset.Edit()
                written = self._set_dataset_field(
                    dataset=position_dataset,
                    field_name=action.dataset_field_name,
                    value=action.target_value,
                    field_type_hint=action.dataset_field_type,
                )
                if written:
                    position_dataset.Post()
                    set_field_applied += 1
                    applied += 1
                else:
                    notes.append(f"set_field failed: VorgangPosition.{action.dataset_field_name}")
                    logger.warning(
                        "Order {}: failed to set VorgangPosition field '{}' to '{}'.",
                        order.order_number,
                        action.dataset_field_name,
                        action.target_value,
                    )
                continue

            notes.append(
                f"unsupported dataset: {action.dataset_source_identifier or action.dataset_name}"
            )
            logger.warning(
                "Order {}: dataset action for unsupported dataset '{}' ignored.",
                order.order_number,
                action.dataset_source_identifier or action.dataset_name,
            )

        note = "; ".join(notes[:3]).strip()
        return DatasetActionDebugInfo(
            total=total,
            applied=applied,
            set_field_requested=set_field_requested,
            set_field_applied=set_field_applied,
            create_position_requested=create_position_requested,
            create_position_applied=create_position_applied,
            created_position_erp_nrs=tuple(created_erp_nrs),
            note=note,
        )

    @staticmethod
    def _is_vorgang_dataset_action(action: ResolvedDatasetAction) -> bool:
        source = (action.dataset_source_identifier or "").strip().lower()
        name = (action.dataset_name or "").strip().lower()
        return source == "vorgang - vorgange" or name == "vorgang"

    @staticmethod
    def _is_vorgang_position_dataset_action(action: ResolvedDatasetAction) -> bool:
        source = (action.dataset_source_identifier or "").strip().lower()
        name = (action.dataset_name or "").strip().lower()
        return source == "vorgangposition - vorgangspositionen" or name == "vorgangposition"

    def _add_payment_position(
        self,
        *,
        order: Order,
        so_vorgang,
        resolved_rule: ResolvedOrderRule,
    ) -> OrderRuleDebugInfo:
        rule_id = resolved_rule.rule_id
        rule_name = (resolved_rule.rule_name or "").strip()

        if not resolved_rule.add_payment_position:
            reason = "Regel fordert keine Zahlungs-Zusatzposition an."
            logger.info("Order {}: {}", order.order_number, reason)
            return OrderRuleDebugInfo(
                rule_id=rule_id,
                rule_name=rule_name,
                payment_position_requested=False,
                payment_position_added=False,
                payment_position_reason=reason,
                payment_position_erp_nr=(resolved_rule.payment_position_erp_nr or "").strip(),
            )

        erp_nr = (resolved_rule.payment_position_erp_nr or "").strip()
        if not erp_nr:
            reason = "Zahlungs-Zusatzposition aktiviert, aber ERP-Nr ist leer."
            logger.warning(
                "Rule {} requests payment surcharge position, but payment_position_erp_nr is empty. "
                "Order {} will not receive this position.",
                resolved_rule.rule_name or resolved_rule.rule_id,
                order.order_number,
            )
            return OrderRuleDebugInfo(
                rule_id=rule_id,
                rule_name=rule_name,
                payment_position_requested=True,
                payment_position_added=False,
                payment_position_reason=reason,
                payment_position_erp_nr="",
            )

        amount = self._resolve_payment_position_amount(order=order, resolved_rule=resolved_rule)
        if amount is None:
            so_vorgang.Positionen.Add(1, DEFAULT_UNIT, erp_nr)
            reason = (
                f"Zahlungs-Zusatzposition '{erp_nr}' wurde angelegt "
                "ohne Preisanpassung (Microtech-Standardpreis)."
            )
            logger.info("Order {}: {}", order.order_number, reason)
            return OrderRuleDebugInfo(
                rule_id=rule_id,
                rule_name=rule_name,
                payment_position_requested=True,
                payment_position_added=True,
                payment_position_reason=reason,
                payment_position_erp_nr=erp_nr,
                payment_position_amount=None,
            )

        so_vorgang.Positionen.Add(1, DEFAULT_UNIT, erp_nr)
        self._set_position_price(
            so_vorgang=so_vorgang,
            price=amount,
            position_name=(resolved_rule.payment_position_name or "").strip(),
        )
        reason = f"Zahlungs-Zusatzposition '{erp_nr}' wurde mit Betrag {amount} angelegt."
        logger.info("Order {}: {}", order.order_number, reason)
        return OrderRuleDebugInfo(
            rule_id=rule_id,
            rule_name=rule_name,
            payment_position_requested=True,
            payment_position_added=True,
            payment_position_reason=reason,
            payment_position_erp_nr=erp_nr,
            payment_position_amount=amount,
        )

    @staticmethod
    def _resolve_payment_position_amount(
        *,
        order: Order,
        resolved_rule: ResolvedOrderRule,
    ) -> Decimal | None:
        value = resolved_rule.payment_position_value
        if value is None:
            return None

        if resolved_rule.payment_position_mode == "percent_total":
            base_total = order.total_price or Decimal("0.00")
            amount = (base_total * value) / Decimal("100")
        else:
            amount = value

        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @staticmethod
    def _set_position_price(
        *,
        so_vorgang,
        price: Decimal,
        position_name: str = "",
    ) -> None:
        position_dataset = so_vorgang.Positionen.DataSet
        position_dataset.Edit()
        OrderUpsertMicrotechService._write_position_name(
            dataset=position_dataset,
            position_name=position_name,
        )

        epr = position_dataset.Fields("EPr").GetEditObject(2)
        epr.GesNetto = float(price)
        epr.Save()
        position_dataset.Post()

    @staticmethod
    def _set_position_name(
        *,
        so_vorgang,
        position_name: str,
    ) -> None:
        if not position_name:
            return
        position_dataset = so_vorgang.Positionen.DataSet
        position_dataset.Edit()
        OrderUpsertMicrotechService._write_position_name(
            dataset=position_dataset,
            position_name=position_name,
        )
        position_dataset.Post()

    @staticmethod
    def _write_position_name(*, dataset, position_name: str) -> None:
        if not position_name:
            return
        name_written = (
            OrderUpsertMicrotechService._set_position_field(
                dataset=dataset,
                field_name="Bez",
                value=position_name,
            )
            or OrderUpsertMicrotechService._set_position_field(
                dataset=dataset,
                field_name="KuBez",
                value=position_name,
            )
        )
        if not name_written:
            logger.debug("Position name could not be written (fields Bez/KuBez unavailable).")

    @staticmethod
    def _set_position_field(*, dataset, field_name: str, value: str) -> bool:
        try:
            field = dataset.Fields.Item(field_name)
        except Exception:
            return False

        for attr in ("AsString", "Text"):
            try:
                setattr(field, attr, str(value))
                return True
            except Exception:
                continue
        return False

    @staticmethod
    def _resolve_dataset_write_kind(*, live_field_type: object, field_type_hint: str = "") -> str:
        for raw_type in (live_field_type, field_type_hint):
            field_type = str(raw_type or "").strip()
            if not field_type:
                continue
            if field_type in OrderUpsertMicrotechService._INTEGER_FIELD_TYPES:
                return "integer"
            if field_type in OrderUpsertMicrotechService._FLOAT_FIELD_TYPES:
                return "float"
            if field_type in OrderUpsertMicrotechService._TEXT_FIELD_TYPES:
                return "text"
            if field_type in OrderUpsertMicrotechService._STRING_FIELD_TYPES:
                return "string"
        return "string"

    @staticmethod
    def _set_dataset_field(*, dataset, field_name: str, value: object, field_type_hint: str = "") -> bool:
        try:
            field = dataset.Fields.Item(field_name)
        except Exception:
            return False

        write_kind = OrderUpsertMicrotechService._resolve_dataset_write_kind(
            live_field_type=getattr(field, "FieldType", ""),
            field_type_hint=field_type_hint,
        )
        text_value = str(value)

        try:
            if write_kind == "integer":
                normalized = text_value.strip().lower()
                if normalized in {"1", "true", "yes", "on", "ja"}:
                    field.AsInteger = 1
                    return True
                if normalized in {"0", "false", "no", "off", "nein"}:
                    field.AsInteger = 0
                    return True
                field.AsInteger = int(text_value)
                return True

            if write_kind == "float":
                field.AsFloat = float(text_value.replace(",", "."))
                return True

            if write_kind == "text":
                field.Text = text_value
                return True

            field.AsString = text_value
            return True
        except Exception:
            return False

    @staticmethod
    def _resolve_position_name(
        *,
        detail: OrderDetail,
        erp_nr: str,
        artikel_service: MicrotechArtikelService | None,
        article_name_cache: dict[str, str],
        product_export_text_map: dict[str, str],
        append_customs_metadata: bool,
    ) -> str:
        detail_name = (detail.name or "").strip()
        if detail_name:
            return OrderUpsertMicrotechService._append_export_metadata_to_position_name(
                detail_name,
                product_export_text_map.get(erp_nr, ""),
                append_customs_metadata=append_customs_metadata,
            )

        cached_name = article_name_cache.get(erp_nr)
        if cached_name is not None:
            return OrderUpsertMicrotechService._append_export_metadata_to_position_name(
                cached_name,
                product_export_text_map.get(erp_nr, ""),
                append_customs_metadata=append_customs_metadata,
            )

        article_name = ""
        if artikel_service is not None:
            try:
                found = artikel_service.find(erp_nr, index_field="ArtNr") or artikel_service.find(erp_nr)
                if found:
                    article_name = str(artikel_service.get_name() or "").strip()
            except Exception:
                logger.exception(
                    "Failed to load article name (KuBez5) for erp_nr {} while building order positions.",
                    erp_nr,
                )

        article_name_cache[erp_nr] = article_name
        return OrderUpsertMicrotechService._append_export_metadata_to_position_name(
            article_name,
            product_export_text_map.get(erp_nr, ""),
            append_customs_metadata=append_customs_metadata,
        )

    @staticmethod
    def _append_export_metadata_to_position_name(
        position_name: str,
        export_metadata_text: str,
        *,
        append_customs_metadata: bool,
    ) -> str:
        base_name = (position_name or "").strip()
        metadata = (export_metadata_text or "").strip()
        if not append_customs_metadata or not metadata:
            return base_name
        if not base_name:
            return metadata
        return f"{base_name}\n{metadata}"

    @classmethod
    def _build_export_metadata_text(
        cls,
        *,
        customs_tariff_number: str | None,
        weight_gross: Decimal | None,
        weight_net: Decimal | None,
    ) -> str:
        parts: list[str] = []
        tariff_number = str(customs_tariff_number or "").strip()
        if tariff_number:
            parts.append(f"Statistische Warennummer: {tariff_number}")
        if weight_gross is not None:
            parts.append(f"Gewicht brutto: {cls._format_export_weight(weight_gross)} kg")
        if weight_net is not None:
            parts.append(f"Gewicht netto: {cls._format_export_weight(weight_net)} kg")
        return "\n".join(parts)

    @staticmethod
    def _format_export_weight(value: Decimal) -> str:
        normalized = format(value.normalize(), "f")
        if "." in normalized:
            normalized = normalized.rstrip("0").rstrip(".")
        return normalized.replace(".", ",")

    @staticmethod
    def _set_vorgang_field(*, so_vorgang, field_name: str, value: str | int) -> None:
        if value is None:
            return
        field = so_vorgang.DataSet.Fields.Item(field_name)
        field_type = getattr(field, "FieldType", "")
        if field_type in {"Integer", "Byte", "AutoInc", "Boolean"}:
            field.AsInteger = int(value)
            return
        if field_type in {"Float", "Double"}:
            field.AsFloat = float(value)
            return
        if field_type in {"Blob", "Info"}:
            field.Text = str(value)
            return
        field.AsString = str(value)

    @staticmethod
    def _set_optional_vorgang_field(*, so_vorgang, field_name: str, value: str | int) -> None:
        try:
            OrderUpsertMicrotechService._set_vorgang_field(
                so_vorgang=so_vorgang,
                field_name=field_name,
                value=value,
            )
        except Exception:
            logger.warning(
                "Konnte optionales Feld '{}' nicht setzen (Wert='{}').",
                field_name,
                value,
            )

    @staticmethod
    def _get_vorgang_field(*, so_vorgang, field_name: str) -> str:
        try:
            field = so_vorgang.DataSet.Fields.Item(field_name)
            return str(field.AsString or "")
        except Exception:
            logger.exception("Konnte Feld '{}' aus soVorgang nicht lesen.", field_name)
            return ""

    @staticmethod
    def _persist_erp_order_id(*, order: Order, erp_order_id: str) -> None:
        erp_order_id = (erp_order_id or "").strip()
        if not erp_order_id:
            return
        if order.erp_order_id != erp_order_id:
            order.erp_order_id = erp_order_id
            order.save(update_fields=["erp_order_id", "updated_at"])
        OrderUpsertMicrotechService._sync_erp_order_id_to_shopware(order=order, erp_order_id=erp_order_id)

    @staticmethod
    def _persist_erp_vorgang_id(*, order: Order, erp_vorgang_id: str) -> None:
        erp_vorgang_id = (erp_vorgang_id or "").strip()
        if not erp_vorgang_id or order.erp_vorgang_id == erp_vorgang_id:
            return
        order.erp_vorgang_id = erp_vorgang_id
        order.save(update_fields=["erp_vorgang_id", "updated_at"])

    @staticmethod
    def _sync_erp_order_id_to_shopware(*, order: Order, erp_order_id: str) -> None:
        shopware_order_id = str(order.api_id or "").strip()
        if not shopware_order_id:
            return
        try:
            from shopware.services import OrderService

            OrderService().update_microtech_order_id(
                order_id=shopware_order_id,
                erp_order_id=erp_order_id,
            )
        except Exception:
            logger.exception(
                "Konnte Microtech-BelegNr {} nicht nach Shopware Order {} schreiben.",
                erp_order_id,
                shopware_order_id,
            )

    @staticmethod
    def _clear_erp_order_id(*, order: Order) -> None:
        if not order.erp_order_id:
            return
        order.erp_order_id = ""
        order.save(update_fields=["erp_order_id", "updated_at"])

    @staticmethod
    def _load_order_defaults() -> MicrotechOrderDefaults:
        fallback = MicrotechOrderDefaults(
            order_type_number=DEFAULT_ORDER_TYPE_NUMBER,
            payment_type_number=DEFAULT_PAYMENT_TYPE_NUMBER,
            shipping_type_number=DEFAULT_SHIPPING_TYPE_NUMBER,
        )
        try:
            cfg = MicrotechSettings.load()
        except Exception:
            logger.exception("Konnte MicrotechSettings nicht laden. Nutze Fallback-Standardwerte.")
            return fallback

        return MicrotechOrderDefaults(
            order_type_number=OrderUpsertMicrotechService._coerce_positive_int(
                getattr(cfg, "default_vorgangsart_id", None),
                fallback.order_type_number,
            ),
            payment_type_number=OrderUpsertMicrotechService._coerce_positive_int(
                getattr(cfg, "default_zahlungsart_id", None),
                fallback.payment_type_number,
            ),
            shipping_type_number=OrderUpsertMicrotechService._coerce_positive_int(
                getattr(cfg, "default_versandart_id", None),
                fallback.shipping_type_number,
            ),
        )

    @staticmethod
    def _coerce_positive_int(value: object, default: int) -> int:
        try:
            parsed = int(str(value).strip())
        except (TypeError, ValueError):
            return default
        if parsed <= 0:
            return default
        return parsed

    @staticmethod
    def _parse_positive_int(value: object) -> int | None:
        """Parse a required positive integer without silently applying a fallback."""
        try:
            parsed = int(str(value).strip())
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None


__all__ = ["OrderRuleDebugInfo", "OrderUpsertMicrotechService", "OrderUpsertResult"]
