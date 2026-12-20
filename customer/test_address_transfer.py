from copy import deepcopy
from unittest.mock import patch

from django.test import TestCase

from customer.models import Address, Customer
from customer.services.address_transfer import CustomerAddressTransferService
from customer.services.customer_merge import CustomerSyncDirectionService


class AddressTransferTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(erp_nr="123", name="Stammdaten", company="Muster GmbH",
                                                email="post@example.invalid", api_id="a"*32)
        self.people = [
            {"contactNumber": 0, "isDefault": True, "firstName": "Mia", "lastName": "Nord", "email": "mia@example.invalid"},
            {"contactNumber": 3, "isDefault": False, "firstName": "Max", "lastName": "Süd", "email": "max@example.invalid"},
        ]
        self.postal = {"addressNumber":123, "addressSubNumber":0, "name1":"Firma", "name2":"Muster GmbH",
                       "street":"Weg 1", "zipCode":"12345", "city":"Ulm", "country":"DE", "contacts":self.people,
                       "isDefaultBilling":True, "isDefaultShipping":True}
        self.remote = {"customerNumber":"123", "addresses":[self.postal]}
        conn = self.enterContext(patch("customer.services.address_transfer.microtech_connection"))
        self.client = conn.return_value.__enter__.return_value
        self.client.request_customer.side_effect = lambda _: {"customer":deepcopy(self.remote)}
        def create_contact(n, sub, data):
            contact = {**data, "contactNumber": len(self.people) + 10, "addressNumber":n, "addressSubNumber":sub}
            self.people.append(contact)
            return {"contactPerson": dict(contact)}
        def update_contact(n, sub, asp, data):
            row = next(p for p in self.people if p["contactNumber"] == asp)
            row.update(data)
            return {"contactPerson": {**row, "addressNumber":n, "addressSubNumber":sub}}
        self.client.create_contact_person.side_effect = create_contact
        self.client.update_contact_person.side_effect = update_contact
        self.transfer = CustomerAddressTransferService()

    def pull(self, asp):
        result = self.transfer.import_address("123", 0, asp, can_add_customer=False, can_add_address=True)
        return Address.objects.get(pk=result["address_id"])

    def test_microtech_bridge_shopware_two_contacts_round_trip_and_retry(self):
        first, second = self.pull(0), self.pull(3)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(self.pull(0).pk, first.pk)
        self.assertEqual(first.company, "Muster GmbH")
        self.assertEqual(second.first_name, "Max")
        self.assertEqual(second.email, "max@example.invalid")
        self.assertFalse(first.is_invoice or second.is_invoice)
        shop_rows = []
        sw = self.enterContext(patch("shopware.services.CustomerService")).return_value
        sw.get_by_customer_number.side_effect = lambda _: {"data":[{
            "id":self.customer.api_id, "customerNumber":"123", "addresses":deepcopy(shop_rows),
        }]}
        def submit(path, *, payload):
            if path == "/search/country":
                return {"data":[{"id":"c"*32}]}
            self.assertEqual(path, "/customer-address")
            self.assertNotIn("email",payload)
            shop_rows.append(dict(payload))
            return {}
        sw.request_post.side_effect = submit
        copier = CustomerSyncDirectionService()
        for address in (first,second,first):
            copier.copy_address_to_shopware(erp_nr="123", django_address_id=address.pk)
        self.assertEqual(len(shop_rows),2)
        self.assertEqual({row["firstName"] for row in shop_rows},{"Max","Mia"})
        self.assertEqual(len({row["id"] for row in shop_rows}),2)
        sw.update_customer.assert_not_called()
        sw.get_by_id.side_effect = sw.get_by_customer_number.side_effect
        copier.import_shopware_address(shopware_customer_id=self.customer.api_id, shopware_address_id=shop_rows[1]["id"],
                                       copy_only=True, can_add_customer=False, can_add_address=False)
        self.assertEqual(self.customer.addresses.count(),2)
        self.assertEqual(self.customer.addresses.get(pk=second.pk).email,"max@example.invalid")

    def test_secondary_contact_reuses_postal_and_remote_person_on_retry(self):
        row = self.pull(0)
        row.pk, row.erp_ans_nr, row.erp_asp_nr = None, None, None
        row.first_name = "Ina"
        row.email = "ina@example.invalid"
        row.phone = "12345"
        row.save()
        for _ in range(2):
            self.transfer.export_address("123",row.pk)
        row.refresh_from_db()
        self.assertEqual(row.erp_ans_nr,0)
        self.assertEqual(self.people[-1]["firstName"],"Ina")
        self.assertEqual(self.people[-1]["contactNumber"],row.erp_asp_nr)
        self.assertEqual([p["contactNumber"] for p in self.people if p["isDefault"]],[0])
        self.client.create_contact_person.assert_called_once()
        self.client.create_postal_address.assert_not_called()
        self.client.update_postal_address.assert_not_called()

    def test_mapped_to_other_person_blocks_before_remote_mutation(self):
        row = self.pull(0)
        row.erp_asp_nr = 3
        row.street = "Neue Straße"
        row.save()
        with self.assertRaisesRegex(ValueError, "unterschiedliche Personen"):
            self.transfer.export_address("123", row.pk)
        self.client.update_postal_address.assert_not_called()
        self.client.update_contact_person.assert_not_called()

    def test_no_contact_does_not_import_every_person_or_change_another_row(self):
        with self.assertRaisesRegex(ValueError,"Ansprechpartner"):
            self.pull(None)
        self.assertFalse(self.customer.addresses.exists())
        self.people.clear()
        empty = self.pull(None)
        self.assertIsNone(empty.erp_asp_nr)
        self.assertEqual(empty.company,"Muster GmbH")
        self.assertEqual(self.pull(None).pk,empty.pk)

    def test_ambiguous_names_leave_both_contacts_intact(self):
        row = self.pull(3)
        row.erp_asp_nr = None
        row.save()
        self.people.append({**self.people[1], "contactNumber":8})
        with self.assertRaisesRegex(ValueError,"gleichnamige"):
            self.transfer.export_address("123",row.pk)
        self.client.update_contact_person.assert_not_called()
        self.client.create_contact_person.assert_not_called()

    def test_retry_after_interrupted_remote_create_reuses_new_postal_address_and_person(self):
        row = self.pull(0)
        row.pk, row.erp_ans_nr, row.erp_asp_nr = None, None, None
        row.street = "Anderer Weg 4"
        row.first_name = "Jan"
        row.save()
        def create_postal(number, data):
            new_postal = {**data, "addressNumber":number, "addressSubNumber":4, "contacts":[]}
            self.remote["addresses"].append(new_postal)
            self.people = new_postal["contacts"]
            return {"postalAddress":deepcopy(new_postal)}
        self.client.create_postal_address.side_effect = create_postal
        create = self.client.create_contact_person.side_effect
        def interrupted_create(*args):
            create(*args)
            raise TimeoutError("Antwort verloren")
        self.client.create_contact_person.side_effect = interrupted_create
        with self.assertRaises(TimeoutError):
            self.transfer.export_address("123",row.pk)
        row.refresh_from_db()
        self.assertIsNone(row.erp_ans_nr)
        self.transfer.export_address("123",row.pk)
        self.assertEqual(self.client.create_postal_address.call_count,1)
        self.assertEqual(self.client.create_contact_person.call_count,1)
        row.refresh_from_db()
        self.assertEqual(row.erp_ans_nr,4)
        self.assertEqual(row.erp_asp_nr,self.people[0]["contactNumber"])
