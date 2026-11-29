from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase

from customer.models import Address, Customer
from customer.services.customer_upsert_microtech import CustomerUpsertMicrotechService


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
                    "contacts": [{"contactNumber": 1, "isDefault": True}],
                }
            ],
        }

    def request_customer(self, _erp_nr):
        return {
            "customer": self.customer,
        }

    def update_customer(self, customer_number, input_data):
        self.update_customer_calls.append((customer_number, input_data))
        for field in ("defaultShippingAddressNumber", "defaultBillingAddressNumber"):
            if field in input_data:
                self.customer[field] = input_data[field]
        return {"customer": {"customerNumber": customer_number}}

    def update_postal_address(self, address_number, address_sub_number, input_data):
        self.update_postal_calls.append((address_number, address_sub_number, input_data))
        for address in self.customer.get("addresses") or []:
            if address.get("addressSubNumber") != address_sub_number:
                continue
            for field in ("isDefaultShipping", "isDefaultBilling"):
                if field in input_data:
                    address[field] = input_data[field]
                    if input_data[field]:
                        number_field = (
                            "defaultShippingAddressNumber" if field == "isDefaultShipping"
                            else "defaultBillingAddressNumber"
                        )
                        self.customer[number_field] = address_sub_number
        return {"postalAddress": {"addressNumber": address_number, "addressSubNumber": address_sub_number}}

    def create_postal_address(self, address_number, input_data):
        self.create_postal_calls.append((address_number, input_data))
        self.customer.setdefault("addresses", []).append({"addressSubNumber": 3})
        return {"postalAddress": {"addressNumber": address_number, "addressSubNumber": 3}}

    def create_contact_person(self, address_number, address_sub_number, input_data):
        self.create_contact_calls.append((address_number, address_sub_number))
        for address in self.customer["addresses"]:
            if address["addressSubNumber"] == address_sub_number:
                address.setdefault("contacts", []).append({
                    "contactNumber": 1, "isDefault": input_data.get("isDefault", False),
                })
                break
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
        for address in self.customer["addresses"]:
            if address["addressSubNumber"] == address_sub_number:
                for contact in address.get("contacts") or []:
                    if contact["contactNumber"] == contact_number:
                        contact.update(input_data)
                        break
        return {
            "contactPerson": {
                "addressNumber": address_number,
                "addressSubNumber": address_sub_number,
                "contactNumber": contact_number,
            }
        }


class DefaultContactGuardTest(SimpleTestCase):
    def test_existing_multiple_defaults_are_cleared_before_selected_contact_is_set(self):
        service = CustomerUpsertMicrotechService()
        customer = SimpleNamespace(erp_nr="54346")
        address = Address(pk=1, erp_ans_nr=4, erp_asp_nr=2, first_name="Max")
        remote = {"customerNumber": "54346", "defaultShippingAddressNumber": 4,
                  "defaultBillingAddressNumber": 4, "addresses": [{
                      "addressSubNumber": 4, "contacts": [
                          {"contactNumber": 1, "isDefault": True},
                          {"contactNumber": 2, "isDefault": False},
                          {"contactNumber": 3, "isDefault": True},
                      ],
                  }]}
        client = MagicMock()
        client.request_customer.return_value = {"customer": remote}
        calls = []

        def update_contact(_customer_nr, _ans_nr, contact_nr, values):
            calls.append((contact_nr, values["isDefault"]))
            for contact in remote["addresses"][0]["contacts"]:
                if contact["contactNumber"] == contact_nr:
                    contact["isDefault"] = values["isDefault"]
                    break

        client.update_contact_person.side_effect = update_contact
        with patch(
            "microtech.rule_engine.dispatch.ensure_customer_scope_email_targets_are_distinct_with_mode"
        ), patch.object(service, "_build_customer_input", return_value={"taxCategory": 1}), \
             patch.object(service, "_upsert_postal_address_graphql", return_value=4), \
             patch.object(service, "_clear_existing_default_flags"):
            service._upsert_customer_graphql(
                customer=customer, shipping=address, billing=address,
                na1_mode="auto", na1_static_value="", input_overrides=None,
                client=client,
            )
        self.assertEqual(calls, [(1, False), (3, False), (2, True)])

    def test_remote_com_state_with_two_defaults_is_not_reported_as_success(self):
        service = CustomerUpsertMicrotechService()
        customer = SimpleNamespace(erp_nr="54346")
        address = Address(pk=1, erp_ans_nr=4, erp_asp_nr=2, first_name="Max")
        remote = {"customerNumber": "54346", "defaultShippingAddressNumber": 4,
                  "defaultBillingAddressNumber": 4, "addresses": [{
                      "addressSubNumber": 4, "contacts": [
                          {"contactNumber": 1, "isDefault": True},
                          {"contactNumber": 2, "isDefault": True},
                      ],
                  }]}
        client = MagicMock()
        client.request_customer.return_value = {"customer": remote}
        with patch(
            "microtech.rule_engine.dispatch.ensure_customer_scope_email_targets_are_distinct_with_mode"
        ), patch.object(service, "_build_customer_input", return_value={"taxCategory": 1}), \
             patch.object(service, "_upsert_postal_address_graphql", return_value=4), \
             patch.object(service, "_clear_existing_default_flags"):
            with self.assertRaisesRegex(ValueError, "mehrere oder den falschen"):
                service._upsert_customer_graphql(
                    customer=customer, shipping=address, billing=address,
                    na1_mode="auto", na1_static_value="", input_overrides=None,
                    client=client,
                )

    def test_same_microtech_address_cannot_set_two_different_default_contacts(self):
        service = CustomerUpsertMicrotechService()
        customer = SimpleNamespace(erp_nr="54346")
        shipping = Address(pk=1, erp_ans_nr=4, erp_asp_nr=2,
                           street="Hauptstr. 1", first_name="Max")
        billing = Address(pk=2, erp_ans_nr=4, erp_asp_nr=3,
                          street="Hauptstr. 1", first_name="Mia")
        client = MagicMock()
        with patch(
            "microtech.rule_engine.dispatch.ensure_customer_scope_email_targets_are_distinct_with_mode"
        ):
            with self.assertRaisesRegex(ValueError, "unterschiedliche Ansprechpartner"):
                service._upsert_customer_graphql(
                    customer=customer, shipping=shipping, billing=billing,
                    na1_mode="auto", na1_static_value="", input_overrides=None,
                    client=client,
                )
        client.update_customer.assert_not_called()
        client.update_contact_person.assert_not_called()

    def test_one_contact_number_cannot_receive_two_different_people(self):
        service = CustomerUpsertMicrotechService()
        customer = SimpleNamespace(erp_nr="54346")
        shipping = Address(pk=1, erp_ans_nr=4, erp_asp_nr=2,
                           street="Hauptstr. 1", first_name="Max")
        billing = Address(pk=2, erp_ans_nr=4, erp_asp_nr=2,
                          street="Hauptstr. 1", first_name="Mia")
        client = MagicMock()
        with patch(
            "microtech.rule_engine.dispatch.ensure_customer_scope_email_targets_are_distinct_with_mode"
        ):
            with self.assertRaisesRegex(ValueError, "unterschiedliche Ansprechpartner"):
                service._upsert_customer_graphql(
                    customer=customer, shipping=shipping, billing=billing,
                    na1_mode="auto", na1_static_value="", input_overrides=None,
                    client=client,
                )
        client.update_customer.assert_not_called()


class CustomerUpsertMicrotechServiceTest(TestCase):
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
            "addresses": [{"addressSubNumber": 0, "contacts": [
                {"contactNumber": 0, "isDefault": False},
            ]}],
        }

        result = CustomerUpsertMicrotechService()._upsert_customer_graphql(
            customer=customer,
            shipping=address,
            billing=address,
            na1_mode="auto",
            na1_static_value="",
            client=client,
        )

        address.refresh_from_db()
        self.assertEqual(result.shipping_ans_nr, 0)
        self.assertEqual(result.billing_ans_nr, 0)
        self.assertFalse(client.create_postal_calls)
        self.assertTrue(any(call[1] == 0 for call in client.update_postal_calls))
        self.assertEqual(client.update_contact_calls, [(54346, 0, 0)])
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

        self.assertIn(
            (54346, 1, 1, {"isDefault": False}),
            client.update_contact_inputs,
        )
        self.assertEqual(
            [contact["contactNumber"] for contact in client.customer["addresses"][0]["contacts"]
             if contact.get("isDefault")],
            [3],
        )
