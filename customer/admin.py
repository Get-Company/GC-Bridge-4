from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpResponseRedirect
from django.urls import reverse

from unfold.contrib.filters.admin import (
    BooleanRadioFilter,
    FieldTextFilter,
    RangeDateTimeFilter,
)
from unfold.decorators import action
from unfold.enums import ActionVariant

from core.admin import BaseAdmin, BaseTabularInline
from customer.forms import AddressAdminForm, CustomerAdminForm
from customer.models import Address, Customer
from customer.services import CustomerSyncService, CustomerUpsertMicrotechService
from microtech.services import microtech_connection


class AddressInline(BaseTabularInline):
    model = Address
    fields = (
        "erp_ans_id",
        "name1",
        "name2",
        "street",
        "postal_code",
        "city",
        "country_code",
        "email",
        "is_invoice",
        "is_shipping",
        "created_at",
        "updated_at",
    )


@admin.register(Customer)
class CustomerAdmin(BaseAdmin):
    form = CustomerAdminForm
    list_display = ("erp_nr", "name", "email", "is_gross", "created_at")
    search_fields = ("erp_nr", "name", "email")
    list_filter = [
        ("is_gross", BooleanRadioFilter),
        ("created_at", RangeDateTimeFilter),
    ]
    inlines = (AddressInline,)
    actions = ("sync_from_microtech", "sync_to_microtech")
    actions_detail = ("sync_from_microtech_detail", "sync_to_microtech_detail")

    def _redirect_to_change_page(self, object_id: str) -> HttpResponseRedirect:
        return HttpResponseRedirect(reverse("admin:customer_customer_change", args=(object_id,)))

    @action(
        description="Von Microtech synchronisieren",
        icon="sync",
        variant=ActionVariant.PRIMARY,
    )
    def sync_from_microtech(self, request, queryset):
        synced_count = 0
        error_count = 0

        for customer in queryset:
            if not customer.erp_nr:
                error_count += 1
                continue
            try:
                with microtech_connection() as erp:
                    CustomerSyncService().sync_from_microtech(erp_nr=customer.erp_nr, erp=erp)
                synced_count += 1
            except Exception as exc:
                error_count += 1
                self.message_user(
                    request,
                    f"Sync fehlgeschlagen fuer Kunde {customer.erp_nr}: {exc}",
                    level=messages.ERROR,
                )

        if synced_count:
            self.message_user(request, f"{synced_count} Kunde(n) von Microtech synchronisiert.")
        if error_count:
            self.message_user(request, f"{error_count} Kunde(n) mit Fehlern.", level=messages.ERROR)

    @action(
        description="Nach Microtech übertragen",
        icon="sync",
        variant=ActionVariant.PRIMARY,
    )
    def sync_to_microtech(self, request, queryset):
        synced_count = 0
        error_count = 0

        for customer in queryset:
            try:
                with microtech_connection() as erp:
                    CustomerUpsertMicrotechService().upsert_customer(customer, erp=erp)
                synced_count += 1
            except Exception as exc:
                error_count += 1
                self.message_user(
                    request,
                    f"Upsert nach Microtech fehlgeschlagen fuer Kunde {customer.erp_nr or customer.id}: {exc}",
                    level=messages.ERROR,
                )

        if synced_count:
            self.message_user(request, f"{synced_count} Kunde(n) nach Microtech übertragen.")
        if error_count:
            self.message_user(request, f"{error_count} Kunde(n) mit Fehlern.", level=messages.ERROR)

    @action(
        description="Von Microtech synchronisieren",
        icon="sync",
        variant=ActionVariant.PRIMARY,
    )
    def sync_from_microtech_detail(self, request, object_id: str):
        customer = self.get_object(request, object_id)
        if not customer:
            self.message_user(request, "Kunde nicht gefunden.", level=messages.ERROR)
            return self._redirect_to_change_page(object_id)
        if not customer.erp_nr:
            self.message_user(request, "Der Kunde hat keine ERP-Nummer.", level=messages.ERROR)
            return self._redirect_to_change_page(object_id)

        try:
            with microtech_connection() as erp:
                CustomerSyncService().sync_from_microtech(erp_nr=customer.erp_nr, erp=erp)
            self.message_user(request, f"Kunde {customer.erp_nr} von Microtech synchronisiert.")
        except Exception as exc:
            self.message_user(
                request,
                f"Sync fehlgeschlagen fuer Kunde {customer.erp_nr}: {exc}",
                level=messages.ERROR,
            )

        return self._redirect_to_change_page(object_id)

    @action(
        description="Nach Microtech übertragen",
        icon="sync",
        variant=ActionVariant.PRIMARY,
    )
    def sync_to_microtech_detail(self, request, object_id: str):
        customer = self.get_object(request, object_id)
        if not customer:
            self.message_user(request, "Kunde nicht gefunden.", level=messages.ERROR)
            return self._redirect_to_change_page(object_id)

        try:
            with microtech_connection() as erp:
                CustomerUpsertMicrotechService().upsert_customer(customer, erp=erp)
            self.message_user(
                request,
                f"Kunde {customer.erp_nr or customer.id} erfolgreich nach Microtech übertragen.",
            )
        except Exception as exc:
            self.message_user(
                request,
                f"Upsert fehlgeschlagen fuer Kunde {customer.erp_nr or customer.id}: {exc}",
                level=messages.ERROR,
            )

        return self._redirect_to_change_page(object_id)


@admin.register(Address)
class AddressAdmin(BaseAdmin):
    form = AddressAdminForm
    list_display = ("customer", "erp_ans_id", "name1", "city", "is_invoice", "is_shipping", "created_at")
    search_fields = ("customer__erp_nr", "name1", "name2", "street", "postal_code", "city")
    list_filter = [
        ("is_invoice", BooleanRadioFilter),
        ("is_shipping", BooleanRadioFilter),
        ("country_code", FieldTextFilter),
        ("created_at", RangeDateTimeFilter),
    ]

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not obj.api_id or obj.erp_ans_nr is None:
            return
        if change and not {"api_id", "erp_ans_nr", "erp_asp_nr"}.intersection(form.changed_data):
            return

        def reconcile() -> None:
            from customer.views import _backfill_orders_after_mapping

            result = _backfill_orders_after_mapping(obj.pk)
            if result.get("error") or result.get("errors") or result.get("unresolved"):
                self.message_user(
                    request,
                    "Adresse gespeichert. Einige Bestelladressen konnten nicht eindeutig abgeglichen werden. "
                    "Bitte die Bestellliste prüfen.",
                    level=messages.WARNING,
                )

        transaction.on_commit(reconcile)
