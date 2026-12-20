from copy import deepcopy
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from customer.models import Address, Customer
from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService
from microtech.services import GraphQLMicrotechError


class _FakeMicrotechClient:
    def __init__(self):
        self.update_postal_calls = []
        self.create_postal_calls = []
        self.update_contact_calls = []
        self.update_contact_inputs = []
        self.create_contact_calls = []
        self.update_customer_calls = []
        self.customer = {
            "customerNumber": "54346",
            "erpAddressNumber": 54346,
            "defaultShippingAddressNumber": 1,
            "defaultBillingAddressNumber": 1,
            "addresses": [
                {
                    "addressSubNumber": 1,
                    "isDefaultShipping": True,
                    "isDefaultBilling": True,
                }
            ],
        }

    def request_customer(self, _erp_nr):
        if self.customer is None:
            raise GraphQLMicrotechError("Kunde wurde nicht gefunden")
        return {"customer": deepcopy(self.customer)}

    def create_customer(self, customer_number, input_data):
        self.customer = {
            "customerNumber": customer_number,
            "addresses": [{
                "addressSubNumber": 0,
                "street": input_data.get("street"),
                "zipCode": input_data.get("zipCode"),
                "city": input_data.get("city"),
                "country": input_data.get("country"),
                "isDefaultShipping": True,
                "isDefaultBilling": True,
                "contacts": [{"contactNumber": 0, "isDefault": True}],
            }],
        }
        return {"customer": deepcopy(self.customer)}

    def update_customer(self, customer_number, input_data):
        self.update_customer_calls.append((customer_number, input_data))
        for field in ("defaultShippingAddressNumber", "defaultBillingAddressNumber"):
            if field in input_data:
                self.customer[field] = input_data[field]
        if getattr(self, "create_auto_on_customer_update", False) and "street" in input_data:
            self.create_auto_on_customer_update = False
            self.customer["addresses"].append({
                "addressSubNumber": 3,
                "street": input_data.get("street"),
                "zipCode": input_data.get("zipCode"),
                "city": input_data.get("city"),
                "country": input_data.get("country"),
                "isDefaultShipping": True,
                "isDefaultBilling": True,
                "contacts": [{"contactNumber": 0, "isDefault": True}],
            })
        return {"customer": {"customerNumber": customer_number}}

    def update_postal_address(self, address_number, address_sub_number, input_data):
        self.update_postal_calls.append((address_number, address_sub_number, input_data))
        for address in self.customer["addresses"]:
            if address["addressSubNumber"] == address_sub_number:
                address.update({key: value for key, value in input_data.items() if key in (
                    "isDefaultShipping", "isDefaultBilling", "street", "zipCode", "city", "country",
                )})
                if getattr(self, "create_default_contact_on_postal_update", False):
                    self.create_default_contact_on_postal_update = False
                    address.setdefault("contacts", []).append({"contactNumber": 0, "isDefault": True})
        return {"postalAddress": {"addressNumber": address_number, "addressSubNumber": address_sub_number}}

    def create_postal_address(self, address_number, input_data):
        self.create_postal_calls.append((address_number, input_data))
        sub_number = max((item["addressSubNumber"] for item in self.customer["addresses"]), default=0) + 1
        sub_number = max(sub_number, 3)
        self.customer["addresses"].append({
            "addressSubNumber": sub_number,
            "isDefaultShipping": input_data.get("isDefaultShipping", False),
            "isDefaultBilling": input_data.get("isDefaultBilling", False),
            "contacts": [],
        })
        return {"postalAddress": {"addressNumber": address_number, "addressSubNumber": sub_number}}

    def create_contact_person(self, address_number, address_sub_number, input_data):
        self.create_contact_calls.append((address_number, address_sub_number))
        address = next(item for item in self.customer["addresses"] if item["addressSubNumber"] == address_sub_number)
        address.setdefault("contacts", []).append({"contactNumber": 1, "isDefault": input_data["isDefault"]})
        return {
            "contactPerson": {
                "addressNumber": address_number,
                "addressSubNumber": address_sub_number,
                "contactNumber": 1,
            }
        }

    def update_contact_person(self, address_number, address_sub_number, contact_number, input_data):
        self.update_contact_calls.append((address_number, address_sub_number, contact_number))
        self.update_contact_inputs.append((address_number, address_sub_number, contact_number, input_data))
        address = next(item for item in self.customer["addresses"] if item["addressSubNumber"] == address_sub_number)
        contact = next((item for item in address.setdefault("contacts", []) if item["contactNumber"] == contact_number), None)
        if contact is None:
            contact = {"contactNumber": contact_number}
            address["contacts"].append(contact)
        contact.update(input_data)
        return {
            "contactPerson": {
                "addressNumber": address_number,
                "addressSubNumber": address_sub_number,
                "contactNumber": contact_number,
            }
        }


class ContactDefaultSelectionTest(SimpleTestCase):
    def setUp(self):
        self.client = _FakeMicrotechClient()
        self.customer = self.client.customer
        self.customer["addresses"] = [
            {"addressSubNumber": 0, "isDefaultShipping": True, "isDefaultBilling": False, "contacts": [
                {"contactNumber": 0, "isDefault": False},
                {"contactNumber": 1, "isDefault": True},
                {"contactNumber": 2, "isDefault": True},
            ]},
            {"addressSubNumber": 1, "isDefaultShipping": False, "isDefaultBilling": True, "contacts": [
                {"contactNumber": 1, "isDefault": True},
                {"contactNumber": 2, "isDefault": False},
            ]},
        ]
        self.service = CustomerUpsertMicrotechService

    def select(self, selected, **kwargs):
        return self.service.set_contact_defaults(
            client=self.client, erp_nr="54346", selected_contacts=selected, **kwargs,
        )

    def test_repairs_clear_even_the_selected_default_and_read_back_only_active_person(self):
        original = deepcopy(self.customer)
        expected = [
            {"addressSubNumber": 0, "contactNumber": 1, "input": {"isDefault": False}},
            {"addressSubNumber": 0, "contactNumber": 2, "input": {"isDefault": False}},
            {"addressSubNumber": 0, "contactNumber": 1, "input": {"isDefault": True}},
        ]
        self.assertEqual(self.service.contact_default_changes(original, 0, 1), expected)
        with patch.object(self.client, "request_customer", wraps=self.client.request_customer) as read:
            verified = self.select({0: 1}, snapshot=original, force=False)
            read.assert_called_once_with("54346")
        self.assertEqual(self.client.update_contact_inputs, [
            (54346, 0, 1, {"isDefault": False}),
            (54346, 0, 2, {"isDefault": False}),
            (54346, 0, 1, {"isDefault": True}),
        ])
        self.assertEqual(verified["addresses"][1], original["addresses"][1])
        self.assertEqual([c["isDefault"] for c in verified["addresses"][0]["contacts"]], [False, True, False])
        self.assertEqual(self.service.contact_default_changes(verified, 0, 1), [])
        self.assertFalse(self.client.update_customer_calls or self.client.update_postal_calls)

    def test_explicit_choice_reapplies_the_single_default_but_verification_does_not(self):
        verified = self.select({1: 1})
        self.assertEqual(self.client.update_contact_inputs, [
            (54346, 1, 1, {"isDefault": False}),
            (54346, 1, 1, {"isDefault": True}),
        ])
        self.client.update_contact_inputs.clear()
        with patch.object(self.client, "request_customer") as read:
            self.assertEqual(self.select({1: 1}, snapshot=verified, force=False), verified)
            read.assert_not_called()
        self.assertEqual(self.client.update_contact_inputs, [])

    def test_address_pair_confirmation_only_sets_explicit_contact_and_final_check_skips_it(self):
        for force in (True, False):
            self.service.set_default_address_pair(
                client=self.client, erp_nr="54346", shipping_ans_nr=0,
                billing_ans_nr=1, selected_contacts={1: 1}, force=force,
            )
        self.assertEqual(self.client.update_contact_inputs, [
            (54346, 1, 1, {"isDefault": False}),
            (54346, 1, 1, {"isDefault": True}),
        ])

    def test_no_default_selects_zero_without_writing_any_other_person(self):
        for contact in self.customer["addresses"][0]["contacts"]:
            contact["isDefault"] = False
        self.select({0: 0}, force=False)
        self.assertEqual(self.client.update_contact_inputs, [(54346, 0, 0, {"isDefault": True})])

    def test_invalid_second_choice_aborts_before_first_mutation(self):
        for selected in ({0: 1, 1: 99}, {0: 1, 99: 1}, {0: 1, 1: True}, {0: 1, 1: -1}):
            with self.subTest(selected=selected), self.assertRaises(ValueError):
                self.select(selected)
        self.customer["addresses"][1]["contacts"][0]["isDefault"] = None
        with self.assertRaisesRegex(ValueError, "Ansprechpartnerdaten"):
            self.select({0: 1, 1: 1})
        self.assertEqual(self.client.update_contact_inputs, [])

    def test_snapshot_for_a_different_customer_cannot_trigger_mutations(self):
        with self.assertRaisesRegex(ValueError, "Kundennummer"):
            self.select({0: 0}, snapshot={**self.customer, "customerNumber": "12345"})
        self.assertEqual(self.client.update_contact_inputs, [])

    def test_malformed_remote_identifiers_must_not_alias_a_real_person(self):
        for bad in ({"contactNumber": True}, {"addressSubNumber": 1.5}, {"addressNumber": "unknown"}):
            snapshot = deepcopy(self.customer)
            snapshot["addresses"][1]["contacts"][0].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.select({0: 1, 1: 1}, snapshot=snapshot)
        self.assertEqual(self.client.update_contact_inputs, [])

    def test_snapshot_after_write_must_confirm_every_selected_contact(self):
        original = self.client.update_contact_person

        def update(number, sub, person, data):
            result = original(number, sub, person, data)
            if sub == 1 and data["isDefault"]:
                self.customer["addresses"][0]["contacts"][2]["isDefault"] = True
            return result

        with patch.object(self.client, "update_contact_person", side_effect=update):
            with self.assertRaisesRegex(ValueError, "nicht eindeutig als Standard"):
                self.select({0: 1, 1: 2})


class CustomerUpsertMicrotechServiceTest(TestCase):
    def test_conflicting_bridge_default_contacts_are_not_chosen_by_row_order(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        Address.objects.create(
            customer=customer, erp_ans_nr=1, erp_asp_nr=1,
            first_name="Gabriele", is_shipping=True, is_invoice=True,
        )
        Address.objects.create(
            customer=customer, erp_ans_nr=1, erp_asp_nr=2,
            first_name="Ramona", is_shipping=True,
        )

        with self.assertRaisesRegex(ValueError, "Mehrere unterschiedliche Lieferansprechpartner"):
            CustomerUpsertMicrotechService().upsert_customer(customer)

    def test_new_customer_reuses_implicit_postal_address_and_contact(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        address = Address.objects.create(
            customer=customer, street="Testweg 1", postal_code="99999", city="Teststadt",
            country_code="DE", first_name="Anna", last_name="Beispiel",
            is_shipping=True, is_invoice=True,
        )
        client = _FakeMicrotechClient()
        client.customer = None

        with patch.object(CustomerUpsertMicrotechService, "_sync_new_customer_number_to_shopware", return_value=False):
            result = CustomerUpsertMicrotechService()._upsert_customer_graphql(
                customer=customer, shipping=address, billing=address,
                na1_mode="auto", na1_static_value="", input_overrides=None, client=client,
            )

        address.refresh_from_db()
        self.assertEqual((result.shipping_ans_nr, result.billing_ans_nr), (0, 0))
        self.assertEqual((address.erp_ans_nr, address.erp_asp_nr), (0, 0))
        self.assertEqual(client.create_postal_calls, [])
        self.assertEqual(client.create_contact_calls, [])
        self.assertEqual(len(client.customer["addresses"]), 1)

    def test_after_merge_reuses_postal_address_created_by_master_update(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        shipping = Address.objects.create(
            customer=customer, street="Testweg 3", postal_code="99999", city="Teststadt",
            country_code="DE", first_name="Clara", last_name="Beispiel", is_shipping=True,
        )
        billing = Address.objects.create(
            customer=customer, erp_ans_nr=2, erp_asp_nr=0,
            street="Testweg 4", postal_code="99999", city="Teststadt",
            country_code="DE", first_name="Dora", last_name="Beispiel", is_invoice=True,
        )
        client = _FakeMicrotechClient()
        client.customer["addresses"].append({
            "addressSubNumber": 2, "isDefaultShipping": False,
            "isDefaultBilling": True,
            "contacts": [{"contactNumber": 0, "isDefault": True}],
        })
        client.create_auto_on_customer_update = True

        result = CustomerUpsertMicrotechService()._upsert_customer_graphql(
            customer=customer, shipping=shipping, billing=billing,
            na1_mode="auto", na1_static_value="", input_overrides=None, client=client,
        )

        shipping.refresh_from_db()
        self.assertEqual((result.shipping_ans_nr, result.billing_ans_nr), (3, 2))
        self.assertEqual((shipping.erp_ans_nr, shipping.erp_asp_nr), (3, 0))
        self.assertEqual(client.create_postal_calls, [])
        self.assertEqual(client.create_contact_calls, [])
        self.assertEqual(
            [a["addressSubNumber"] for a in client.customer["addresses"] if a["isDefaultShipping"]],
            [3],
        )
        self.assertEqual(
            [a["addressSubNumber"] for a in client.customer["addresses"] if a["isDefaultBilling"]],
            [2],
        )

    def test_different_contacts_on_one_postal_address_are_rejected_before_write(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        shipping = Address.objects.create(customer=customer, erp_ans_nr=1, erp_asp_nr=1,
                                          street="Testweg 1", first_name="Anna", is_shipping=True)
        billing = Address.objects.create(customer=customer, erp_ans_nr=1, erp_asp_nr=2,
                                         street="Testweg 1", first_name="Anna", is_invoice=True)
        client = _FakeMicrotechClient()

        with self.assertRaisesRegex(ValueError, "nur einen Standard-Ansprechpartner"):
            CustomerUpsertMicrotechService()._upsert_customer_graphql(
                customer=customer, shipping=shipping, billing=billing,
                na1_mode="auto", na1_static_value="", input_overrides=None, client=client,
            )
        self.assertEqual(client.update_customer_calls, [])

    def test_different_addresses_cannot_share_one_microtech_postal_number(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        shipping = Address.objects.create(customer=customer, erp_ans_nr=1, erp_asp_nr=1,
                                          street="Testweg 1", first_name="Anna", is_shipping=True)
        billing = Address.objects.create(customer=customer, erp_ans_nr=1, erp_asp_nr=1,
                                         street="Testweg 2", first_name="Anna", is_invoice=True)
        client = _FakeMicrotechClient()

        with self.assertRaisesRegex(ValueError, "dieselbe Microtech-AnsNr"):
            CustomerUpsertMicrotechService()._upsert_customer_graphql(
                customer=customer, shipping=shipping, billing=billing,
                na1_mode="auto", na1_static_value="", input_overrides=None, client=client,
            )
        self.assertEqual(client.update_customer_calls, [])

    def test_stale_ans_nr_creates_a_new_postal_address_and_preserves_no_false_ans_id(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        address = Address.objects.create(
            customer=customer,
            erp_nr=54346,
            erp_ans_id=99,
            erp_ans_nr=2,
            erp_asp_id=5,
            erp_asp_nr=5,
            first_name="Max",
            last_name="Mustermann",
            country_code="DE",
            is_shipping=True,
            is_invoice=True,
        )
        client = _FakeMicrotechClient()

        result = CustomerUpsertMicrotechService()._upsert_customer_graphql(
            customer=customer,
            shipping=address,
            billing=address,
            na1_mode="auto",
            na1_static_value="",
            input_overrides=None,
            client=client,
        )

        address.refresh_from_db()
        self.assertEqual(result.shipping_ans_nr, 3)
        self.assertEqual(result.billing_ans_nr, 3)
        self.assertEqual(client.create_postal_calls[0][0], 54346)
        self.assertFalse(any(call[1] == 2 for call in client.update_postal_calls))
        self.assertIsNone(address.erp_combined_id)
        self.assertIsNone(address.erp_ans_id)
        self.assertEqual(address.erp_ans_nr, 3)
        self.assertEqual(
            client.update_customer_calls[-1],
            (
                "54346",
                {
                    "defaultShippingAddressNumber": 3,
                    "defaultBillingAddressNumber": 3,
                    "taxCategory": 1,
                },
            ),
        )

    def test_zero_address_and_contact_numbers_are_updated_in_place(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        address = Address.objects.create(
            customer=customer,
            erp_nr=54346,
            erp_ans_id=99,
            erp_ans_nr=0,
            erp_asp_id=0,
            erp_asp_nr=0,
            first_name="Max",
            last_name="Mustermann",
            country_code="DE",
            is_shipping=True,
            is_invoice=True,
        )
        client = _FakeMicrotechClient()
        client.customer = {
            "customerNumber": "54346",
            "erpAddressNumber": 54346,
            "addresses": [{"addressSubNumber": 0, "contacts": [{"contactNumber": 0, "isDefault": True}]}],
        }

        result = CustomerUpsertMicrotechService()._upsert_customer_graphql(
            customer=customer,
            shipping=address,
            billing=address,
            na1_mode="auto",
            na1_static_value="",
            input_overrides=None,
            client=client,
        )

        address.refresh_from_db()
        self.assertEqual(result.shipping_ans_nr, 0)
        self.assertEqual(result.billing_ans_nr, 0)
        self.assertFalse(client.create_postal_calls)
        self.assertTrue(any(call[1] == 0 for call in client.update_postal_calls))
        self.assertEqual(client.update_contact_calls, [(54346, 0, 0), (54346, 0, 0)])
        self.assertEqual([data["isDefault"] for *_, data in client.update_contact_inputs], [False, True])
        self.assertFalse(client.create_contact_calls)
        self.assertEqual(address.erp_ans_nr, 0)
        self.assertEqual(address.erp_asp_nr, 0)

    def test_selected_contact_replaces_an_older_default_contact(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        address = Address.objects.create(
            customer=customer,
            erp_nr=54346,
            erp_ans_nr=1,
            erp_asp_id=3,
            erp_asp_nr=3,
            first_name="Max",
            last_name="Mustermann",
            country_code="DE",
            is_shipping=True,
            is_invoice=True,
        )
        client = _FakeMicrotechClient()
        client.customer["addresses"][0]["contacts"] = [
            {"contactNumber": 1, "isDefault": True},
            {"contactNumber": 3, "isDefault": False},
        ]

        CustomerUpsertMicrotechService()._upsert_customer_graphql(
            customer=customer,
            shipping=address,
            billing=address,
            na1_mode="auto",
            na1_static_value="",
            input_overrides=None,
            client=client,
        )

        self.assertEqual(client.update_contact_inputs[0], (54346, 1, 1, {"isDefault": False}))
        self.assertEqual(client.update_contact_calls, [(54346, 1, 1), (54346, 1, 3)])
        self.assertIs(client.update_contact_inputs[1][-1]["isDefault"], True)

    def test_selected_contact_replaces_default_created_during_postal_update(self):
        customer = Customer.objects.create(erp_nr="54346", name="Testkunde")
        address = Address.objects.create(
            customer=customer, erp_nr=54346, erp_ans_nr=1, erp_asp_nr=3,
            first_name="Gabriele", last_name="Neutz", country_code="DE",
            is_shipping=True, is_invoice=True,
        )
        client = _FakeMicrotechClient()
        client.customer["addresses"][0]["contacts"] = [
            {"contactNumber": 3, "isDefault": False},
        ]
        client.create_default_contact_on_postal_update = True

        CustomerUpsertMicrotechService()._upsert_customer_graphql(
            customer=customer, shipping=address, billing=address,
            na1_mode="auto", na1_static_value="", input_overrides=None, client=client,
        )

        self.assertIn((54346, 1, 0, {"isDefault": False}), client.update_contact_inputs)
        self.assertEqual(
            [contact["contactNumber"] for contact in client.customer["addresses"][0]["contacts"]
             if contact.get("isDefault")],
            [3],
        )


class CustomerContactRegressionTest(TestCase):
    def setUp(self):
        self.service = CustomerUpsertMicrotechService()
        self.customer = Customer.objects.create(erp_nr="54346", name="Firma")
        self.address = Address.objects.create(
            customer=self.customer, erp_nr=54346, erp_ans_nr=0, erp_asp_nr=0,
            name1="Firma", name2="Beispiel GmbH", title="Frau", first_name="Ada", last_name="Berg",
            email="ada@example.test", street="Weg 5", city="Köln", postal_code="50733",
            country_code="DE", is_invoice=True, is_shipping=True,
        )
        self.client = _FakeMicrotechClient()
        self.contacts = [
            {"contactNumber": 0, "isDefault": False, "firstName": "Ada", "lastName": "Berg",
             "email": "ada@example.test"},
            {"contactNumber": 2, "isDefault": True, "firstName": "Eva", "lastName": "Beispiel"},
        ]
        self.client.customer["addresses"] = [{
            "addressSubNumber": 0, "contacts": self.contacts, "isDefaultBilling": True, "isDefaultShipping": True,
        }]

    def sync(self, *, shipping=None, billing=None):
        return self.service._upsert_customer_graphql(
            customer=self.customer, shipping=shipping or self.address, billing=billing or self.address,
            na1_mode="auto", na1_static_value="", input_overrides=None, client=self.client,
        )

    def test_existing_company_after_merge_is_not_replaced_by_live_private_rule(self):
        from microtech.models import (
            MicrotechOrderRule, MicrotechOrderRuleAction, MicrotechOrderRuleCondition,
            MicrotechOrderRuleConditionGroup, MicrotechSettings, RuleEngineExecutionLog, RuleTrigger,
        )
        settings = MicrotechSettings.load()
        settings.rule_engine_address_mode = MicrotechSettings.EngineMode.LIVE
        settings.save()
        trigger, _ = RuleTrigger.objects.get_or_create(
            code="address_write",
            defaults={"label": "Anschrift", "task_name": "customer.microtech_postal_address",
                      "context_root": "customer.Address"},
        )
        rule = MicrotechOrderRule.objects.create(name="Privat", trigger=trigger, engine_enabled=True)
        group = MicrotechOrderRuleConditionGroup.objects.create(rule=rule, logic="all")
        for field in ("customer__company", "company"):
            MicrotechOrderRuleCondition.objects.create(
                rule=rule, group=group, django_field_path=field, operator_code="empty",
            )
        for field, value in (("name1", "{{ @anrede }}"), ("name2", "{{ first_name }} {{ last_name }}")):
            MicrotechOrderRuleAction.objects.create(
                rule=rule, graphql_field=f"PostalAddressInput.{field}", target_value=value,
            )
        with patch("microtech.rule_engine.execution.get_operator_engine_map", return_value={"empty": "is_empty"}):
            result = self.sync()
            private = Address(customer=self.customer, title="Frau", first_name="Test", last_name="Privat")
            self.service._build_postal_address_input(
                address=private, is_shipping=True, is_invoice=True, na1_mode="auto", na1_static_value="",
            )
        self.assertEqual(list(RuleEngineExecutionLog.objects.filter(rule=rule).order_by("pk").values_list(
            "outcome", flat=True,
        )), ["skipped_conditions", "applied"])
        self.assertEqual(self.address.company, "")
        self.assertEqual(self.customer.company, "")
        master = self.client.update_customer_calls[0][1]
        self.assertFalse({"street", "name1", "name2", "firstName", "lastName", "phone"} & master.keys())
        self.assertEqual(master["taxCategory"], 1)
        postal = self.client.update_postal_calls[0][2]
        self.assertEqual((postal["name1"], postal["name2"]), ("Firma", "Beispiel GmbH"))
        self.assertEqual(self.client.create_contact_calls, [])
        self.assertEqual(self.client.create_postal_calls, [])
        self.assertEqual([p["isDefault"] for p in self.contacts], [True, False])
        self.assertEqual(result.verified_customer["addresses"][0]["contacts"][0]["firstName"], "Ada")

    def test_new_company_uses_same_name_layout_in_both_mutations(self):
        self.address.name1, self.address.name2 = "Beispiel GmbH", "Ada Berg"
        data = self.service._build_customer_input(
            customer=self.customer, address=self.address, billing_address=self.address,
        )
        self.assertEqual((data["name1"], data["name2"]), ("Firma", "Beispiel GmbH"))
        self.assertEqual((data["firstName"], data["lastName"]), ("Ada", "Berg"))

    def test_company_marker_with_only_a_contact_is_not_exported_as_private(self):
        self.address.name2 = "Ada Berg"
        with self.assertRaisesRegex(ValueError, "Firmenname"):
            self.sync()
        self.assertFalse(self.client.update_customer_calls or self.client.update_postal_calls)

    def test_missing_contact_inventory_does_not_allow_a_blind_update(self):
        self.client.customer["addresses"][0].pop("contacts")
        with self.assertRaisesRegex(ValueError, "fehlt oder ist nicht eindeutig"):
            self.sync()
        self.assertFalse(self.client.update_customer_calls or self.client.update_postal_calls)
        self.assertFalse(self.client.create_contact_calls or self.client.update_contact_calls)

    def test_wrong_customer_inventory_cannot_be_used_to_repair_flags(self):
        self.client.customer["customerNumber"] = "90001"
        with self.assertRaisesRegex(ValueError, "Kundennummer"):
            self.service.set_default_address_pair(
                client=self.client, erp_nr="54346", shipping_ans_nr=0,
                billing_ans_nr=0, selected_contacts={0: 0},
            )
        self.assertFalse(self.client.update_contact_calls or self.client.update_postal_calls)

    def test_second_shopware_row_reuses_billing_mapping_and_zero_numbers(self):
        shipping = Address.objects.get(pk=self.address.pk)
        shipping.pk = shipping.erp_ans_nr = shipping.erp_asp_nr = None
        shipping.name1, shipping.name2 = "Beispiel GmbH", "Ada Berg"
        shipping.company = "Beispiel GmbH"
        shipping.save()
        self.sync(shipping=shipping)
        shipping.refresh_from_db()
        self.assertEqual((shipping.erp_ans_nr, shipping.erp_asp_nr), (0, 0))
        self.assertFalse(self.client.create_postal_calls or self.client.create_contact_calls)
        self.assertEqual(len([c for c in self.client.update_contact_calls if c[-1] == 0]), 1)

    def test_same_name_and_mail_wins_over_default_duplicate_without_mail(self):
        self.address.erp_asp_nr = None
        self.contacts[1].update(firstName="Ada", lastName="Berg")
        self.sync()
        self.address.refresh_from_db()
        self.assertEqual(self.address.erp_asp_nr, 0)
        self.assertIsNone(self.address.erp_asp_id)
        self.assertFalse(self.client.create_contact_calls)
        self.assertEqual([p["isDefault"] for p in self.contacts], [True, False])

    def test_ambiguous_match_never_picks_by_row_order(self):
        same = {"firstName": "Ada", "lastName": "Berg", "isDefault": True}
        people = [dict(same, contactNumber=n) for n in (2, 0)]
        with self.assertRaisesRegex(ValueError, "Mehrere passende"):
            self.service.match_contact_number(people, same)
        self.assertIsNone(self.service.match_contact_number(people, {"email": "info@example.test"}))

    def test_company_only_does_not_create_a_contact_from_the_company_name(self):
        self.address.first_name = self.address.last_name = ""
        self.address.erp_asp_nr = None
        self.sync()
        self.assertFalse(self.client.create_contact_calls or self.client.update_contact_calls)
        self.assertEqual([p["isDefault"] for p in self.contacts], [False, True])

    def test_editing_another_contact_keeps_the_existing_standard(self):
        self.service._upsert_contact_person_graphql(
            client=self.client, address_number=54346, address_sub_number=0, address=self.address,
            contacts=self.contacts, make_default=False,
        )
        self.assertNotIn("isDefault", self.client.update_contact_inputs[0][-1])
        self.assertEqual([p["isDefault"] for p in self.contacts], [False, True])

    def test_sync_clears_all_active_flags_before_updating_the_selected_person_once(self):
        self.contacts[0]["isDefault"] = True
        self.sync()
        self.assertEqual(self.client.update_contact_inputs[:2], [
            (54346, 0, 0, {"isDefault": False}),
            (54346, 0, 2, {"isDefault": False}),
        ])
        self.assertEqual(self.client.update_contact_calls, [(54346, 0, 0), (54346, 0, 2), (54346, 0, 0)])
        selected = self.client.update_contact_inputs[-1][-1]
        self.assertEqual(selected, {"isDefault": True})

    def test_manually_selected_contact_is_not_renamed_by_the_shopware_person(self):
        self.address.erp_asp_nr = 2
        self.sync()
        self.assertEqual(self.client.update_contact_inputs, [
            (54346, 0, 2, {"isDefault": False}),
            (54346, 0, 2, {"isDefault": True}),
        ])
        self.assertEqual(self.contacts[1]["firstName"], "Eva")
        self.assertEqual(self.contacts[1]["lastName"], "Beispiel")

    def test_manual_postal_only_mapping_preserves_the_existing_remote_contact(self):
        self.address.erp_asp_nr = None
        self.service._upsert_customer_graphql(
            customer=self.customer, shipping=self.address, billing=self.address,
            na1_mode="auto", na1_static_value="", input_overrides=None, client=self.client,
            preserve_unmapped_contacts=True,
        )
        self.assertFalse(self.client.create_contact_calls or self.client.update_contact_calls)
        self.assertEqual([contact["isDefault"] for contact in self.contacts], [False, True])

    def test_new_contact_is_created_as_standard_only_after_old_standards_are_cleared(self):
        self.address.erp_asp_nr = None
        self.address.first_name = "Neue"
        self.contacts[0]["isDefault"] = True
        create = self.client.create_contact_person

        def check_create(address_number, sub, data):
            self.assertEqual([p["isDefault"] for p in self.contacts], [False, False])
            self.assertIs(data["isDefault"], True)
            return create(address_number, sub, data)

        with patch.object(self.client, "create_contact_person", side_effect=check_create):
            self.sync()
        self.assertEqual(self.address.erp_asp_nr, 1)
        self.assertEqual([p["isDefault"] for p in self.contacts], [False, False, True])

    def test_invalid_fallback_contact_does_not_clear_any_default(self):
        self.address.erp_asp_nr = None
        self.address.first_name = "Neue"
        with self.assertRaisesRegex(ValueError, "Ansprechpartner 9 fehlt"):
            self.service._upsert_contact_person_graphql(
                client=self.client, address_number=54346, address_sub_number=0, address=self.address,
                contacts=self.contacts, preferred_contact_number=9, create_if_unmapped=True,
            )
        self.assertEqual(self.client.update_contact_calls, [])

    def test_default_restored_by_last_customer_update_is_repaired_and_read_back(self):
        original = self.client.update_customer

        def update(number, data):
            if "defaultShippingAddressNumber" in data:
                self.contacts[0]["isDefault"] = False
                self.contacts[1]["isDefault"] = True
            return original(number, data)

        with patch.object(self.client, "update_customer", side_effect=update):
            result = self.sync()
        self.assertEqual([p["isDefault"] for p in result.verified_customer["addresses"][0]["contacts"]], [True, False])

    def test_invalid_confirmation_does_not_replace_selected_identifier(self):
        with patch.object(self.client, "update_contact_person", return_value={"contactPerson": {
            "contactNumber": 2, "addressSubNumber": 0,
        }}), self.assertRaisesRegex(ValueError, "nicht bestätigt"):
            self.sync()
        self.address.refresh_from_db()
        self.assertEqual(self.address.erp_asp_nr, 0)

    def test_contact_repairs_require_one_complete_inventory_for_the_correct_address(self):
        for bad in ({"contactNumber": 0, "isDefault": False},
                    {"contactNumber": 3, "isDefault": True, "addressSubNumber": 1},
                    {"contactNumber": 3, "isDefault": "false"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.service.contact_default_changes(
                    {"addresses": [{"addressSubNumber": 0, "contacts": [*self.contacts, bad]}]}, 0, 0,
                )
