from copy import deepcopy
from unittest.mock import patch

from django.test import TestCase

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
            "addresses": [{"addressSubNumber": 0}],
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
