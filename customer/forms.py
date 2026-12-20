from django import forms

from customer.models import Address, Customer
from customer.services import CustomerIdUpdateService


class CustomerAdminForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = "__all__"

    def clean_api_id(self):
        value = self.cleaned_data["api_id"]
        if not self.instance._state.adding and "api_id" not in self.changed_data:
            return value
        try:
            return CustomerIdUpdateService().validate_shopware_id(self.instance.pk, value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


class AddressAdminForm(forms.ModelForm):
    class Meta:
        model = Address
        fields = "__all__"

    def clean(self):
        data = super().clean()
        if not self.instance._state.adding and {"customer", "api_id"}.isdisjoint(self.changed_data):
            return data
        if data.get("customer") and "api_id" in data:
            try:
                data["api_id"] = CustomerIdUpdateService().validate_shopware_address_id(
                    self.instance.pk, data["customer"], data["api_id"],
                )
            except ValueError as exc:
                self.add_error("api_id", str(exc))
        return data
