import json
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from customer.models import Address, Customer
from customer.test_customer_upsert_microtech import _FakeMicrotechClient
from customer.views import customer_update_ids_api, customer_set_address_default_api


class MicrotechMappingAuditTest(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(erp_nr="37527", api_id="a"*32, company="Schule")
        self.address = Address.objects.create(
            customer=self.customer, erp_ans_nr=2, erp_asp_nr=1, api_id="b"*32,
            first_name="Ada", last_name="Meyer", name1="Firma", name2="Schule", street="Weg 1",
            is_invoice=True, is_shipping=True,
        )
        self.operator = get_user_model().objects.create_superuser(username="mapping-operator")
        self.client = _FakeMicrotechClient()
        self.people = [
            {"contactNumber": 0, "isDefault": True, "firstName": "Eva", "lastName": "Alt",
             "email": "eva@example.org", "phone": "123", "salutation": "Frau"},
            {"contactNumber": 2, "isDefault": False, "firstName": "Ada", "lastName": "Meyer"},
        ]
        self.client.customer = {
            "customerNumber": "37527", "defaultShippingAddressNumber": 1, "defaultBillingAddressNumber": 1,
            "addresses": [
                {"addressSubNumber": 1, "isDefaultBilling": True, "isDefaultShipping": True,
                 "street": "Weg 1", "contacts": self.people},
                {"addressSubNumber": 2, "isDefaultBilling": False, "isDefaultShipping": False,
                 "contacts": [{"contactNumber": 1, "isDefault": True}]},
            ],
        }
        self.connection = self.enterContext(patch("microtech.services.microtech_connection"))
        self.connection.return_value.__enter__.return_value = self.client
        self.confirmation = {
            "erp_nr":"37527", "confirmed":True, "previous":{"ans_nr":2, "asp_nr":1},
            "defaults":[0], "postal":["Weg 1", "", ""], "person":["Ada","Meyer"],
            "bridge_person":["Ada","Meyer"], "adopt_person":True,
            "role_addresses":{"is_shipping":[[1,[0]]], "is_invoice":[[1,[0]]]},
        }
        self.payload = {
            "action":"update_microtech_address_mapping", "address_id":self.address.pk,
            "ans_nr":1, "asp_nr":2, "confirmation":self.confirmation,
        }

    def send(self, role=""):
        payload = dict(self.payload)
        if role:
            payload.update(django_address_id=self.address.pk, erp_nr=self.customer.erp_nr, role=role)
        request = RequestFactory().post("/", data=json.dumps(payload), content_type="application/json")
        request.user = self.operator
        return (customer_set_address_default_api if role else customer_update_ids_api)(request)

    def test_manual_mapping_records_actor_and_old_and_new_numbers(self):
        response = self.send()
        self.assertEqual(response.status_code, 200, response.content)
        entry = LogEntry.objects.get(user=self.operator, object_id=str(self.address.pk))
        self.assertEqual(json.loads(entry.change_message)["microtech_mapping"], {
            "before": {"ans_nr": 2, "asp_nr": 1}, "after": {"ans_nr": 1, "asp_nr": 2},
        })
        self.assertEqual(self.client.update_contact_inputs, [
            (37527, 1, 0, {"isDefault":False}), (37527, 1, 2, {"isDefault":True}),
        ])

    def test_clears_all_including_selected_before_setting_one_contact(self):
        self.people[1]["isDefault"] = True
        self.confirmation["defaults"] = [0,2]
        self.confirmation["role_addresses"] = {"is_shipping":[[1,[0,2]]], "is_invoice":[[1,[0,2]]]}
        response = self.send()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.update_contact_inputs, [
            (37527,1,0,{"isDefault":False}), (37527,1,2,{"isDefault":False}), (37527,1,2,{"isDefault":True}),
        ])
        self.assertTrue(self.client.customer["addresses"][1]["contacts"][0]["isDefault"])

    def test_move_only_shipping_replaces_defaults_at_new_address_and_preserves_billing(self):
        self.address.is_invoice = False
        self.address.save()
        self.client.customer.update(defaultShippingAddressNumber=2, defaultBillingAddressNumber=3)
        old, shipping = self.client.customer["addresses"]
        old.update(isDefaultShipping=False, isDefaultBilling=False)
        shipping.update(isDefaultShipping=True)
        billing = {"addressSubNumber": 3, "isDefaultShipping": False, "isDefaultBilling": True,
                   "contacts": [{"contactNumber": 9, "isDefault": True}]}
        self.client.customer["addresses"].append(billing)
        self.confirmation["role_addresses"] = {"is_shipping": [[2, [1]]]}
        response = self.send()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.customer["defaultShippingAddressNumber"], 1)
        self.assertEqual(self.client.customer["defaultBillingAddressNumber"], 3)
        self.assertTrue(billing["contacts"][0]["isDefault"])
        self.assertTrue(shipping["contacts"][0]["isDefault"])
        self.assertEqual(self.client.update_contact_inputs, [
            (37527, 1, 0, {"isDefault":False}), (37527, 1, 2, {"isDefault":True}),
        ])

    def test_stale_roles_or_other_contact_for_same_postal_record_block_writes(self):
        self.confirmation["role_addresses"]["is_shipping"] = [[2,[1]]]
        self.assertEqual(self.send().status_code, 400)
        self.confirmation["role_addresses"]["is_shipping"] = [[1,[0]]]
        self.customer.addresses.create(erp_ans_nr=1, erp_asp_nr=0, is_shipping=True)
        self.assertEqual(self.send().status_code, 400)
        self.assertFalse(self.client.update_contact_calls or self.client.update_customer_calls)
        self.address.refresh_from_db()
        self.assertEqual(self.address.erp_ans_nr, 2)

    def test_recommended_contact_uses_its_own_name_and_keeps_company(self):
        self.payload["asp_nr"] = 0
        self.confirmation["person"] = ["Eva","Alt"]
        response = self.send()
        self.assertEqual(response.status_code, 200, response.content)
        self.address.refresh_from_db()
        self.assertEqual((self.address.erp_ans_nr,self.address.erp_asp_nr), (1,0))
        self.assertEqual((self.address.first_name,self.address.last_name,self.address.email), ("Eva","Alt","eva@example.org"))
        self.assertEqual((self.address.name1,self.address.name2,self.address.street), ("Firma","Schule","Weg 1"))
        self.assertFalse(self.client.update_contact_calls)

    def test_confirmation_does_not_apply_to_a_changed_contact_or_address(self):
        for key, value in (("confirmed",False), ("erp_nr","10001"), ("previous",{}), ("defaults",[0,2]),
                           ("person",["Eva","Alt"]), ("postal",["Weg 3","",""]), ("bridge_person",["Eva","Alt"])):
            with self.subTest(key=key):
                self.payload["confirmation"] = dict(self.confirmation, **{key:value})
                self.assertEqual(self.send().status_code, 400)
        self.address.refresh_from_db()
        self.assertEqual((self.address.erp_ans_nr,self.address.erp_asp_nr), (2,1))
        self.assertFalse(LogEntry.objects.exists() or self.client.update_contact_calls)

    def test_change_keeps_shared_company_details_when_new_contact_has_no_own_details(self):
        self.address.first_name = "Eva"
        self.address.last_name = "Alt"
        self.address.email = "sekretariat@example.org"
        self.address.phone = "321"
        self.address.save()
        self.client.customer["addresses"][0].update(email=self.address.email, phone=self.address.phone)
        self.confirmation["bridge_person"] = ["Eva", "Alt"]
        response = self.send()
        self.assertEqual(response.status_code, 200, response.content)
        self.address.refresh_from_db()
        self.assertEqual((self.address.first_name, self.address.last_name), ("Ada", "Meyer"))
        self.assertEqual((self.address.email, self.address.phone), ("sekretariat@example.org", "321"))
        self.assertEqual((self.address.name1, self.address.name2), ("Firma", "Schule"))

    def test_remote_failure_rolls_back_local_changes(self):
        with patch.object(self.client, "update_contact_person", return_value={}):
            self.assertEqual(self.send().status_code, 400)
        self.address.refresh_from_db()
        self.assertEqual((self.address.erp_ans_nr,self.address.erp_asp_nr), (2,1))
        self.assertFalse(LogEntry.objects.exists())

    def test_invalid_assignment_never_writes(self):
        for asp in (True, -1, 99, None, 2.5):
            self.payload["asp_nr"] = asp
            with self.subTest(asp=asp):
                self.assertEqual(self.send().status_code, 400)
        self.assertFalse(self.client.update_contact_calls)

    def test_missing_permission_stops_before_request(self):
        self.operator = get_user_model().objects.create_user(username="viewer")
        self.assertEqual(self.send().status_code, 403)
        self.connection.assert_not_called()

    @patch("shopware.services.CustomerService")
    def test_role_button_uses_the_confirmed_person_for_both_roles(self, shopware):
        self.address.erp_ans_nr, self.address.erp_asp_nr = 1, 2
        self.address.save()
        self.confirmation["previous"] = {"ans_nr":1,"asp_nr":2}
        shopware.return_value.get_by_customer_number.return_value={"data":[{
            "id":self.customer.api_id,"customerNumber":self.customer.erp_nr,"addresses":[{"id":self.address.api_id}],
            "defaultShippingAddressId":self.address.api_id,"defaultBillingAddressId":self.address.api_id,
        }]}
        response = self.send("billing")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.update_contact_inputs, [
            (37527,1,0,{"isDefault":False}), (37527,1,2,{"isDefault":True}),
        ])
