# emails/admin.py
from __future__ import annotations

import json
import logging
import re
from copy import deepcopy

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, IntegerField, Q, When
from django.forms import PasswordInput
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext_lazy as _
from django_json_widget.widgets import JSONEditorWidget
from jinja2 import TemplateSyntaxError
from unfold.decorators import action
from unfold.enums import ActionVariant
from unfold.forms import BaseDialogForm

logger = logging.getLogger(__name__)

from core.admin import BaseAdmin, BaseStackedInline
from emails.mjml import compile_mjml_to_html, html_to_plain_text, render_campaign_mjml
from emails.models import (
    ArchivedEmailCampaignQueueEntry,
    EmailCampaign,
    EmailCampaignCategory,
    EmailCampaignComponent,
    EmailCampaignProduct,
    EmailCampaignQueueEntry,
    EmailSmtpSettings,
    MjmlComponent,
)
from emails.services import EmailCampaignTestQueueService, EmailSmtpSettingsError, EmailSmtpSettingsService
from emails_v2.variable_parser import extract_variables

_MONOSPACE_STYLE = "font-family: monospace; width: 100%; min-height: 300px;"
_LEGACY_VISUAL_LAYOUT = EmailCampaign.LayoutMode.VISUAL
_PRODUCT_FIELD_EXCLUDES = {
    "id",
    "created_at",
    "updated_at",
    "shopware_image_sync_hash",
}
_PRODUCT_EMAIL_FIELDS = (
    ("product.price", "Listenpreis aus dem passenden Verkaufskanal"),
    ("product.email_special_price", "aktiver Sonderpreis aus dem Produkt"),
    ("product.current_price", "Aktionspreis, sonst Listenpreis"),
    ("product.discount_pct", "Rabatt in Prozent"),
    ("product.shipping_cost_is_free", "kostenloser Versand true/false"),
    ("product.images", "sortierte Produktbilder"),
    ("product.first_image", "erstes Produktbild"),
)
_RECIPIENT_EMAIL_FIELDS = (
    ("recipient.email", "Newsletter-E-Mail-Adresse"),
    ("recipient.salutation_display_name", "Anrede, z. B. Herr/Frau"),
    ("recipient.salutation_letter_name", "Briefanrede aus Shopware"),
    ("recipient.first_name", "Vorname"),
    ("recipient.last_name", "Nachname"),
    ("recipient.full_name", "Titel, Vorname und Nachname"),
    ("recipient.street", "Strasse aus Newsletter-Anmeldung"),
    ("recipient.zip_code", "PLZ aus Newsletter-Anmeldung"),
    ("recipient.city", "Ort aus Newsletter-Anmeldung"),
    ("recipient.erp_nr", "normalisierte ERP-/Adressnummer aus Shopware"),
    ("recipient.status", "Shopware Newsletter-Status"),
    ("recipient.is_customer", "true/false, ob ein Django-Kunde verknuepft wurde"),
    ("recipient.custom_fields", "Shopware Custom Fields"),
)
_RECIPIENT_PROFILE_EMAIL_FIELDS = (
    ("recipient_profile.erp_nr", "ERP-/Adressnummer mit Kunden-Fallback"),
    ("recipient_profile.company", "Firma aus dem verknuepften Kunden"),
    ("recipient_profile.first_name", "Vorname des Newsletter-Empfaengers"),
    ("recipient_profile.last_name", "Nachname des Newsletter-Empfaengers"),
    ("recipient_profile.street", "Kundenadresse, sonst Newsletter-Anmeldung"),
    ("recipient_profile.postal_line", "PLZ und Ort mit Kunden-Fallback"),
    ("recipient_profile.phone", "Telefonnummer der bevorzugten Kundenadresse"),
    ("recipient_profile.email", "Newsletter-E-Mail-Adresse"),
)
_CUSTOMER_EMAIL_FIELDS = (
    ("customer.erp_nr", "ERP-Kundennummer"),
    ("customer.name", "Kundenname"),
    ("customer.email", "Kunden-E-Mail"),
    ("customer.api_id", "Shopware Kunden-ID"),
    ("customer.vat_id", "USt-IdNr"),
    ("customer.is_gross", "Bruttopreise true/false"),
    ("is_customer", "true/false Alias fuer recipient.is_customer"),
)
_CHILDREN_SLOT_RE = re.compile(r"\{\{\s*children\s*\}\}")


def _children_slot_location(markup: str) -> tuple[int, str] | None:
    for line_number, line in enumerate((markup or "").splitlines(), start=1):
        if _CHILDREN_SLOT_RE.search(line):
            return line_number, line.strip()
    return None


def _recipient_customer_context_info_html():
    return format_html(
        "<section><h3 style='margin:0 0 8px;font-weight:600'>Empfaenger- & Kunden-Kontext</h3>"
        "<p>Beim personalisierten Rendern stehen <code>recipient</code>, "
        "<code>newsletter_recipient</code>, <code>customer</code> und <code>is_customer</code> "
        "im Template zur Verfuegung. Ohne konkreten Empfaenger bleiben diese Felder leer.</p>"
        "<h4 style='margin:12px 0 6px;font-weight:600'>Newsletter-Empfaenger</h4><ul>{}</ul>"
        "<h4 style='margin:12px 0 6px;font-weight:600'>Zusammengefuehrtes Empfaengerprofil</h4><ul>{}</ul>"
        "<h4 style='margin:12px 0 6px;font-weight:600'>Kunde</h4><ul>{}</ul>"
        "<p>Beispiel: <code>{{{{ recipient.salutation_display_name }}}} "
        "{{{{ recipient.last_name }}}}</code> oder "
        "<code>{{{{ customer.erp_nr }}}}</code>.</p>"
        "</section>",
        format_html_join(
            "",
            "<li><code>{{{{ {} }}}}</code> <span style='color:#666'>({})</span></li>",
            _RECIPIENT_EMAIL_FIELDS,
        ),
        format_html_join(
            "",
            "<li><code>{{{{ {} }}}}</code> <span style='color:#666'>({})</span></li>",
            _RECIPIENT_PROFILE_EMAIL_FIELDS,
        ),
        format_html_join(
            "",
            "<li><code>{{{{ {} }}}}</code> <span style='color:#666'>({})</span></li>",
            _CUSTOMER_EMAIL_FIELDS,
        ),
    )


def _component_identity(component: EmailCampaignComponent) -> int:
    return getattr(component, "pk", None) or getattr(component, "id", None) or id(component)


def _component_parent_id(component: EmailCampaignComponent) -> int | None:
    parent_id = getattr(component, "parent_id", None)
    if parent_id is not None:
        return parent_id
    parent = getattr(component, "parent", None)
    return _component_identity(parent) if parent is not None else None


def _tree_sorted_component_ids(components: list[EmailCampaignComponent]) -> list[int]:
    component_ids = {_component_identity(component) for component in components}
    children_by_parent: dict[int | None, list[EmailCampaignComponent]] = {}

    for component in components:
        parent_id = _component_parent_id(component)
        if parent_id not in component_ids:
            parent_id = None
        children_by_parent.setdefault(parent_id, []).append(component)

    for siblings in children_by_parent.values():
        siblings.sort(key=lambda component: (getattr(component, "order", 0), _component_identity(component)))

    sorted_ids: list[int] = []
    seen_ids: set[int] = set()

    def visit(component: EmailCampaignComponent) -> None:
        component_id = _component_identity(component)
        if component_id in seen_ids:
            return
        seen_ids.add(component_id)
        sorted_ids.append(component_id)
        for child in children_by_parent.get(component_id, []):
            visit(child)

    for root in children_by_parent.get(None, []):
        visit(root)

    for component in sorted(components, key=lambda item: (getattr(item, "order", 0), _component_identity(item))):
        visit(component)

    return sorted_ids


def _component_tree_depth(component: EmailCampaignComponent) -> int:
    depth = 0
    seen_ids = {_component_identity(component)}
    parent = getattr(component, "parent", None)

    while parent is not None:
        parent_id = _component_identity(parent)
        if parent_id in seen_ids:
            break
        seen_ids.add(parent_id)
        depth += 1
        parent = getattr(parent, "parent", None)

    return depth


def _copy_campaign_products(
    source_campaign: EmailCampaign,
    target_campaign: EmailCampaign,
) -> dict[int, EmailCampaignProduct]:
    copied_products: dict[int, EmailCampaignProduct] = {}

    for source_product in source_campaign.campaign_products.order_by("order", "id"):
        copied_product = EmailCampaignProduct.objects.create(
            campaign=target_campaign,
            product_id=source_product.product_id,
            special_price_override=source_product.special_price_override,
            discount_pct=source_product.discount_pct,
            prices_synced_at=None,
            order=source_product.order,
        )
        copied_products[source_product.pk] = copied_product

    return copied_products


def _copy_component_products_to_simple(
    source_campaign: EmailCampaign,
    target_campaign: EmailCampaign,
) -> int:
    """Preserve legacy component product selections for the simple editor."""
    existing_product_ids = set(
        target_campaign.campaign_products.values_list("product_id", flat=True)
    )
    created = 0
    source_components = (
        source_campaign.components.select_related("campaign_product")
        .filter(enabled=True)
        .order_by("order", "id")
    )

    for component in source_components:
        linked_product = getattr(component, "campaign_product", None)
        product_id = getattr(component, "product_id", None) or getattr(
            linked_product, "product_id", None
        )
        if not product_id or product_id in existing_product_ids:
            continue

        carries_linked_price = (
            linked_product is not None and linked_product.product_id == product_id
        )
        _campaign_product, was_created = EmailCampaignProduct.objects.get_or_create(
            campaign=target_campaign,
            product_id=product_id,
            defaults={
                "special_price_override": (
                    linked_product.special_price_override
                    if carries_linked_price
                    else None
                ),
                "discount_pct": (
                    linked_product.discount_pct if carries_linked_price else None
                ),
                "prices_synced_at": None,
                "order": component.order,
            },
        )
        existing_product_ids.add(product_id)
        created += int(was_created)

    return created


class LenientJSONField(forms.JSONField):
    def to_python(self, value):
        try:
            return super().to_python(value)
        except forms.ValidationError:
            if not isinstance(value, str):
                raise
            return super().to_python(_normalize_json_string_control_chars(value))


def _normalize_json_string_control_chars(value: str) -> str:
    chars: list[str] = []
    in_string = False
    escaped = False
    last_was_space = False

    for char in value:
        if escaped:
            chars.append(char)
            escaped = False
            last_was_space = False
            continue

        if char == "\\":
            chars.append(char)
            escaped = True
            last_was_space = False
            continue

        if char == '"':
            chars.append(char)
            in_string = not in_string
            last_was_space = False
            continue

        if in_string and char in "\r\n\t":
            if not last_was_space:
                chars.append(" ")
                last_was_space = True
            continue

        chars.append(char)
        last_was_space = char == " "

    return "".join(chars)


def _json_variables_field(*, label: str, help_text: str = "") -> LenientJSONField:
    return LenientJSONField(
        label=label,
        required=False,
        help_text=help_text,
        widget=JSONEditorWidget(
            width="100%",
            height="320px",
            options={"modes": ["code", "tree"]},
        ),
    )


def _clean_json_object(value, *, field_name: str):
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise forms.ValidationError(
            _("%(field_name)s muss ein JSON-Objekt sein, z.B. {\"titel\": \"Hallo\"}."),
            params={"field_name": field_name},
        )
    return value


class MjmlComponentAdminForm(forms.ModelForm):
    default_variables = _json_variables_field(
        label=_("Standard-Variablen"),
        help_text=_("JSON-Objekt mit Standardwerten fuer Django/Jinja-Platzhalter."),
    )

    class Meta:
        model = MjmlComponent
        fields = "__all__"

    def clean_default_variables(self):
        return _clean_json_object(
            self.cleaned_data.get("default_variables"),
            field_name=_("Standard-Variablen"),
        )

    def clean(self):
        cleaned_data = super().clean()
        markup = cleaned_data.get("mjml_markup", "")
        rendering_mode = cleaned_data.get(
            "rendering_mode", MjmlComponent.RenderingMode.DJANGO_JINJA
        )

        if rendering_mode == MjmlComponent.RenderingMode.SHOPWARE:
            return cleaned_data

        try:
            extract_variables(markup)
        except TemplateSyntaxError as error:
            self.add_error(
                "mjml_markup",
                forms.ValidationError(
                    _("Ungültige Jinja-Template-Syntax in Zeile %(line)s: %(message)s"),
                    params={"line": error.lineno, "message": error.message},
                ),
            )

        return cleaned_data


class EmailCampaignComponentInlineForm(forms.ModelForm):
    variables = _json_variables_field(
        label=_("Variablen"),
        help_text=_("Nur abweichende Keys setzen. Nicht gesetzte Keys kommen aus der Komponente."),
    )

    class Meta:
        model = EmailCampaignComponent
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        legacy_campaign_product = getattr(self.instance, "campaign_product", None)
        if legacy_campaign_product is None:
            return
        if not getattr(self.instance, "product_id", None):
            self.initial["product"] = legacy_campaign_product.product_id

    def clean_variables(self):
        return _clean_json_object(
            self.cleaned_data.get("variables"),
            field_name=_("Variablen"),
        )


@admin.register(MjmlComponent)
class MjmlComponentAdmin(BaseAdmin):
    form = MjmlComponentAdminForm
    list_display = ("name", "rendering_mode", "placement", "is_default", "order")
    list_filter = ("rendering_mode", "placement", "is_default")
    list_editable = ("is_default", "order")
    search_fields = ("name",)
    readonly_fields = BaseAdmin.readonly_fields + ("component_info",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "mjml_markup" and field is not None:
            field.widget = forms.Textarea(attrs={"style": _MONOSPACE_STYLE})
        return field

    fieldsets = (
        (
            _("Komponente"),
            {
                "fields": ("name", "placement", "is_default", "order"),
            },
        ),
        (
            _("MJML-Markup"),
            {
                "fields": ("rendering_mode", "mjml_markup", "default_variables"),
            },
        ),
        (
            _("Info"),
            {
                "fields": ("component_info",),
                "classes": ("collapse",),
            },
        ),
        (
            _("System"),
            {
                "fields": BaseAdmin.readonly_fields,
                "classes": ("collapse",),
            },
        ),
    )

    @admin.display(description=_("Komponenten-Info"))
    def component_info(self, obj: MjmlComponent):
        from products.models import Product

        product_fields = [
            (f"product.{field.name}", field.verbose_name)
            for field in Product._meta.fields
            if field.name not in _PRODUCT_FIELD_EXCLUDES
        ]
        children_slot = _children_slot_location(getattr(obj, "mjml_markup", ""))
        if children_slot:
            line_number, line = children_slot
            children_info = format_html(
                "<p>Untergeordnete Kampagnen-Komponenten werden exakt an "
                "<code>{{{{ children }}}}</code> eingefuegt.</p>"
                "<p><strong>Fundstelle:</strong> Zeile {}</p>"
                "<pre style='margin:0;white-space:pre-wrap;font-family:monospace'>{}</pre>",
                line_number,
                line,
            )
        else:
            children_info = format_html(
                "<p>Diese Komponente enthaelt keinen <code>{}</code>-Slot.</p>"
                "<p>Wenn im Kampagnen-Inline Children unter diese Komponente gehaengt werden, "
                "werden sie erst ausgegeben, sobald das MJML-Markup den Slot enthaelt.</p>",
                "{{ children }}",
            )

        return format_html(
            "<div style='display:grid;gap:16px'>"
            "<section><h3 style='margin:0 0 8px;font-weight:600'>Verschachtelung</h3>{}</section>"
            "<section><h3 style='margin:0 0 8px;font-weight:600'>Standard-Variablen</h3>"
            "<p>Werte aus <code>default_variables</code> stehen direkt per "
            "<code>{{{{ variablenname }}}}</code> zur Verfuegung und koennen in der Kampagne "
            "ueberschrieben werden.</p></section>"
            "<section><h3 style='margin:0 0 8px;font-weight:600'>Produkt-Kontext</h3>"
            "<p>Wenn eine Kampagnen-Komponente mit einem Produkt verknuepft ist, steht "
            "<code>product</code> im Template zur Verfuegung.</p>"
            "<h4 style='margin:12px 0 6px;font-weight:600'>Direkte Product-Felder</h4><ul>{}</ul>"
            "<h4 style='margin:12px 0 6px;font-weight:600'>E-Mail-spezifische Felder</h4><ul>{}</ul>"
            "<p>Preisformatierung: <code>{{{{ product.price|format_price }}}}</code></p>"
            "</section>"
            "{}"
            "</div>",
            children_info,
            format_html_join(
                "",
                "<li><code>{{{{ {} }}}}</code> <span style='color:#666'>({})</span></li>",
                product_fields,
            ),
            format_html_join(
                "",
                "<li><code>{{{{ {} }}}}</code> <span style='color:#666'>({})</span></li>",
                _PRODUCT_EMAIL_FIELDS,
            ),
            _recipient_customer_context_info_html(),
        )

    product_template_variables = component_info


class EmailCampaignComponentInline(BaseStackedInline):
    model = EmailCampaignComponent
    form = EmailCampaignComponentInlineForm
    tab = False
    fieldsets = (
        (
            None,
            {
                "fields": ("tree_position", "order", "title", "library_component", "variables"),
            },
        ),
        (
            _("Einstellungen"),
            {
                "fields": ("parent", "enabled"),
                "classes": ("collapse",),
            },
        ),
        (
            _("Produkt"),
            {
                "fields": ("product", "current_price_display"),
                "classes": ("collapse",),
            },
        ),
        (
            _("Komponenten-Info"),
            {
                "fields": ("component_default_variables",),
                "classes": ("collapse",),
            },
        ),
    )
    readonly_fields = BaseStackedInline.readonly_fields + (
        "tree_position",
        "current_price_display",
        "component_default_variables",
    )
    autocomplete_fields = ("library_component", "product")
    collapsible = True
    extra = 0

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related(
            "library_component",
            "product",
            "campaign_product__product",
            "parent",
            "parent__parent",
            "parent__parent__parent",
        )
        components = list(queryset)
        sorted_ids = _tree_sorted_component_ids(components)
        if not sorted_ids:
            return queryset
        preserved_order = Case(
            *[When(pk=component_id, then=position) for position, component_id in enumerate(sorted_ids)],
            output_field=IntegerField(),
        )
        return queryset.order_by(preserved_order)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        campaign_id = request.resolver_match.kwargs.get("object_id") if request.resolver_match else None
        if db_field.name == "parent":
            if campaign_id:
                kwargs["queryset"] = (
                    EmailCampaignComponent.objects.filter(campaign_id=campaign_id)
                    .select_related("library_component")
                    .order_by("order", "id")
                )
            else:
                kwargs["queryset"] = EmailCampaignComponent.objects.none()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description=_("Baum"))
    def tree_position(self, obj: EmailCampaignComponent):
        if not getattr(obj, "pk", None):
            return format_html(
                "<h3 style='margin:0;font-size:14px;font-weight:600;color:#6b7280'>{}</h3>",
                _("Neue Komponente"),
            )

        depth = _component_tree_depth(obj)
        prefix = "-" * depth
        component_title = obj.title or getattr(getattr(obj, "library_component", None), "name", str(obj))
        return format_html(
            "<h3 style='margin:0 0 4px {}px;display:flex;align-items:center;gap:8px;"
            "font-size:14px;line-height:20px;font-weight:600;color:#111827'>"
            "<span class='material-symbols-outlined' style='font-size:18px;color:#9ca3af'>drag_indicator</span>"
            "<span style='font-family:monospace;color:#6b7280'>{}</span>"
            "<span style='font-family:monospace;color:#9ca3af'>{}</span>"
            "<span>{}</span>"
            "</h3>",
            depth * 24,
            obj.order,
            prefix,
            component_title,
        )

    @admin.display(description=_("Aktueller Preis"))
    def current_price_display(self, obj: EmailCampaignComponent):
        product = getattr(obj, "product", None)
        if product is None and getattr(obj, "campaign_product", None):
            product = obj.campaign_product.product
        if product is None:
            return "—"
        try:
            from shopware.models import ShopwareSettings
            default_channel = ShopwareSettings.objects.filter(is_default=True, is_active=True).first()
            price_entry = None
            if default_channel:
                price_entry = product.prices.filter(sales_channel=default_channel).first()
            if price_entry is None:
                price_entry = product.prices.order_by("pk").first()
            if price_entry is None:
                return "—"
            price = price_entry.get_current_price(as_float=False)
            return f"{price:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
        except Exception:
            return "—"

    @admin.display(description=_("Komponenten-Info"))
    def component_default_variables(self, obj: EmailCampaignComponent):
        library_component = getattr(obj, "library_component", None)
        default_variables = getattr(library_component, "default_variables", None) or {}
        markup = getattr(library_component, "mjml_markup", "") if library_component else ""
        children_slot = _children_slot_location(markup)

        if children_slot:
            line_number, line = children_slot
            children_info = format_html(
                "<p style='margin:0 0 8px;color:#1f2937'>"
                "Children dieser Komponente werden an <code>{{{{ children }}}}</code> eingefuegt."
                "</p>"
                "<p style='margin:0 0 8px;color:#374151'><strong>Fundstelle:</strong> Zeile {}</p>"
                "<pre style='margin:0;white-space:pre-wrap;font-family:monospace'>{}</pre>",
                line_number,
                line,
            )
        else:
            children_info = format_html(
                "<p style='margin:0;color:#6b7280'>"
                "Diese Komponente enthaelt keinen <code>{}</code>-Slot. "
                "Untergeordnete Komponenten werden deshalb nicht ausgegeben."
                "</p>",
                "{{ children }}",
            )

        if default_variables:
            variables_info = format_html(
                "<p style='margin:0 0 8px;color:#1f2937'>"
                "Diese Werte kommen aus der Komponente. Im Feld Variablen darunter "
                "muessen nur abweichende Keys gesetzt werden."
                "</p>"
                "<pre style='margin:0;white-space:pre-wrap;font-family:monospace'>{}</pre>",
                json.dumps(default_variables, ensure_ascii=False, indent=2),
            )
        else:
            variables_info = format_html(
                "<p style='margin:0;color:#6b7280'>{}</p>",
                _("Diese Komponente setzt keine Standard-Variablen."),
            )

        return format_html(
            "<div style='padding:10px 12px;border:1px solid #bfdbfe;"
            "background:#eff6ff;border-radius:6px;display:grid;gap:12px'>"
            "<section><h4 style='margin:0 0 6px;font-weight:600'>Verschachtelung</h4>{}</section>"
            "<section><h4 style='margin:0 0 6px;font-weight:600'>Standard-Variablen</h4>{}</section>"
            "</div>",
            children_info,
            variables_info,
        )


class QueueMarkedTestRecipientsForm(BaseDialogForm):
    confirm = forms.BooleanField(label="Testversand bestätigen", required=True)
    selection_fingerprint = forms.CharField(widget=forms.HiddenInput, required=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from newsletter.models import NewsletterRecipient

        self.campaign = EmailCampaign.objects.filter(pk=self.object_id).first()
        if self.campaign is None:
            return
        emails = list(
            NewsletterRecipient.objects.filter(is_test_recipient=True)
            .order_by("pk")
            .values_list("email", flat=True)
        )
        if not self.is_bound:
            self.initial["selection_fingerprint"] = (
                EmailCampaignTestQueueService.selection_fingerprint(self.campaign)
            )
        self.fields["confirm"].label = (
            f"„{self.campaign.internal_title}“ an {len(emails)} markierte Testempfänger einreihen"
        )
        if len(emails) <= EmailCampaignTestQueueService.max_recipients:
            self.fields["confirm"].help_text = ", ".join(emails) if emails else "Keine Testempfänger markiert."

    def clean_selection_fingerprint(self):
        if self.campaign is None:
            raise forms.ValidationError("Kampagne nicht gefunden.")
        expected = EmailCampaignTestQueueService.selection_fingerprint(self.campaign)
        if self.cleaned_data["selection_fingerprint"] != expected:
            raise forms.ValidationError("Die Testempfänger oder Kampagne haben sich geändert. Bitte den Dialog neu öffnen.")
        return expected


@admin.register(EmailCampaign)
class EmailCampaignAdmin(BaseAdmin):
    actions_detail = ("open_simple_editor_detail", "queue_marked_test_recipients_detail")
    list_display = (
        "internal_title",
        "editor_link",
        "preview_recipient",
        "category_list",
        "send_at",
        "product_count",
        "status",
        "created_at",
    )
    list_filter = ("categories", "status", "send_at", "created_at")
    search_fields = ("internal_title",)
    list_editable = ("status",)
    inlines = ()
    autocomplete_fields = ("categories", "preview_recipient")

    fieldsets = (
        (
            _("Kampagne"),
            {
                "fields": (
                    "internal_title",
                    "subject",
                    "categories",
                    "preview_recipient",
                    "status",
                    "send_at",
                ),
            },
        ),
        (
            _("Info"),
            {
                "fields": ("campaign_context_info",),
                "classes": ("collapse",),
            },
        ),
        (
            _("System"),
            {
                "fields": BaseAdmin.readonly_fields,
                "classes": ("collapse",),
            },
        ),
    )
    readonly_fields = BaseAdmin.readonly_fields + ("campaign_context_info",)

    @action(description=_("Editor"), icon="edit", variant=ActionVariant.PRIMARY)
    def open_simple_editor_detail(self, request, object_id: str):
        return HttpResponseRedirect(
            reverse("admin:emails_emailcampaign_simple_editor", args=(object_id,))
        )

    @action(
        description="Test-E-Mails an markierte Empfänger einreihen",
        icon="outbox",
        variant=ActionVariant.PRIMARY,
        permissions=("change", "queue_test"),
        dialog={
            "title": "Test-E-Mails an markierte Empfänger einreihen",
            "description": (
                "Nur die in der Empfängerliste als Testempfänger markierten Kontakte "
                "werden über die gemeinsame Versand-Warteschlange angeschrieben "
                "(höchstens 20). Der Serienversand bleibt gesperrt."
            ),
            "form_class": QueueMarkedTestRecipientsForm,
            "form_submit_text": "Test-E-Mails einreihen",
        },
    )
    def queue_marked_test_recipients_detail(
        self, request, form: QueueMarkedTestRecipientsForm, object_id: str
    ):
        campaign = self.get_object(request, object_id)
        redirect = HttpResponseRedirect(reverse("admin:emails_emailcampaign_change", args=(object_id,)))
        if campaign is None or campaign.status != EmailCampaign.Status.DRAFT:
            self.message_user(request, "Testversand erfordert eine Entwurfs-Kampagne.", level=messages.ERROR)
            return redirect
        try:
            summary = EmailCampaignTestQueueService().queue_marked(
                campaign=campaign,
                expected_fingerprint=form.cleaned_data["selection_fingerprint"],
            )
        except (ValueError, EmailSmtpSettingsError) as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
            return redirect
        except Exception:
            logger.exception("Test-Warteschlange für Kampagne %s fehlgeschlagen", campaign.pk)
            self.message_user(request, "Test-E-Mails konnten nicht eingereiht werden.", level=messages.ERROR)
            return redirect

        queued, skipped, failed = (summary[key] for key in ("queued", "skipped", "failed"))
        self.message_user(
            request,
            f"Testversand: {queued} eingereiht, {skipped} übersprungen, {failed} fehlgeschlagen.",
            level=(messages.SUCCESS if queued > 0 and failed == 0 else messages.ERROR),
        )
        if queued:
            try:
                from emails.tasks import send_due_campaign_queue

                send_due_campaign_queue.delay()
            except Exception:
                logger.exception("Sofortiger Start der Test-Warteschlange fehlgeschlagen")
                self.message_user(
                    request,
                    "Test-E-Mails sind eingereiht; der reguläre Worker prüft sie beim nächsten Lauf.",
                    level=messages.WARNING,
                )
        return redirect

    def has_queue_test_permission(self, request, obj=None):
        return request.user.has_perm("newsletter.view_newsletterrecipient")

    @admin.display(description=_("Editor"))
    def editor_link(self, obj):
        url = reverse("admin:emails_emailcampaign_simple_editor", args=[obj.pk])
        return format_html('<a href="{}">Öffnen</a>', url)

    @admin.display(description=_("Editor und Vorschau"))
    def simple_editor_link(self, obj):
        if not obj or not obj.pk:
            return "Nach dem Speichern öffnet sich der einfache Editor."
        recipient_email = (
            getattr(getattr(obj, "preview_recipient", None), "email", "")
            or "Kein Vorschau-Empfänger gewählt"
        )
        url = reverse("admin:emails_emailcampaign_simple_editor", args=[obj.pk])
        return format_html(
            '<div style="display:flex;align-items:center;flex-wrap:wrap;gap:8px">'
            '<a class="button" href="{}">Einfachen Editor öffnen →</a>'
            '<span style="color:#64748b">Vorschau mit: <strong>{}</strong></span>'
            "</div>",
            url,
            recipient_email,
        )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("preview_recipient", "preview_recipient__customer")
            .prefetch_related("categories", "preview_recipient__customer__addresses")
        )

    @admin.display(description=_("Kategorien"))
    def category_list(self, obj: EmailCampaign) -> str:
        return ", ".join(category.name for category in obj.categories.all()) or "—"

    @admin.display(description=_("Produkte"))
    def product_count(self, obj: EmailCampaign) -> int:
        if obj.layout_mode in {EmailCampaign.LayoutMode.SIMPLE, _LEGACY_VISUAL_LAYOUT}:
            return obj.campaign_products.count()
        return obj.components.filter(
            Q(product__isnull=False) | Q(campaign_product__isnull=False)
        ).distinct().count()

    @admin.display(description=_("Kampagnen-Info"))
    def campaign_context_info(self, obj: EmailCampaign):
        return format_html(
            "<div style='display:grid;gap:16px'>{}</div>",
            _recipient_customer_context_info_html(),
        )

    def save_model(self, request, obj, form, change):
        previous_layout = obj.layout_mode
        obj.layout_mode = EmailCampaign.LayoutMode.SIMPLE
        if not change:
            source_id = request.GET.get(self.copy_source_param)
            if source_id:
                source_campaign = self.get_object(request, source_id)
                if source_campaign:
                    if source_campaign.layout_mode in {EmailCampaign.LayoutMode.SIMPLE, _LEGACY_VISUAL_LAYOUT}:
                        obj.editor_content = deepcopy(source_campaign.editor_content or {})
                        obj.editor_content.pop("visual_document", None)
        super().save_model(request, obj, form, change)
        if change:
            if previous_layout == EmailCampaign.LayoutMode.COMPONENTS:
                _copy_component_products_to_simple(obj, obj)
            return

        source_id = request.GET.get(self.copy_source_param)
        if source_id:
            source_campaign = self.get_object(request, source_id)
            if source_campaign is None:
                return
            if not self.has_view_or_change_permission(request, source_campaign):
                raise PermissionDenied
            if source_campaign.layout_mode in {EmailCampaign.LayoutMode.SIMPLE, _LEGACY_VISUAL_LAYOUT}:
                copied_products = _copy_campaign_products(source_campaign, obj)
                id_map = {old_id: item.pk for old_id, item in copied_products.items()}
                content = dict(obj.editor_content or {})
                for heading in content.get("headings") or []:
                    old_id = heading.get("after_product_id")
                    if old_id:
                        heading["after_product_id"] = str(id_map.get(int(old_id), ""))
                obj.editor_content = content
                obj.save(update_fields=["editor_content"])
            elif source_campaign.layout_mode == EmailCampaign.LayoutMode.COMPONENTS:
                _copy_component_products_to_simple(source_campaign, obj)
            return

    def response_add(self, request, obj, post_url_continue=None):
        if obj.layout_mode == EmailCampaign.LayoutMode.SIMPLE and "_addanother" not in request.POST:
            url = reverse("admin:emails_emailcampaign_simple_editor", args=[obj.pk])
            return HttpResponseRedirect(url)
        return super().response_add(request, obj, post_url_continue)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path("<int:campaign_id>/visual-editor/", self.admin_site.admin_view(self.retired_visual_editor_view), name="emails_emailcampaign_visual_editor"),
            path("<int:campaign_id>/editor/", self.admin_site.admin_view(self.simple_editor_view), name="emails_emailcampaign_simple_editor"),
            path("<int:campaign_id>/editor/save/", self.admin_site.admin_view(self.simple_editor_save_view), name="emails_emailcampaign_simple_save"),
            path("<int:campaign_id>/editor/preview/", self.admin_site.admin_view(self.simple_editor_preview_view), name="emails_emailcampaign_simple_preview"),
            path("<int:campaign_id>/editor/search/", self.admin_site.admin_view(self.simple_editor_search_view), name="emails_emailcampaign_simple_search"),
            path("<int:campaign_id>/editor/recipient-search/", self.admin_site.admin_view(self.simple_editor_recipient_search_view), name="emails_emailcampaign_simple_recipient_search"),
            path("<int:campaign_id>/editor/product/add/", self.admin_site.admin_view(self.simple_editor_product_add_view), name="emails_emailcampaign_simple_product_add"),
            path("<int:campaign_id>/editor/product/<int:product_id>/", self.admin_site.admin_view(self.simple_editor_product_view), name="emails_emailcampaign_simple_product"),
            path(
                "<int:campaign_id>/export-html/",
                self.admin_site.admin_view(self.export_html_view),
                name="emails_emailcampaign_export_html",
            ),
        ]
        return custom + urls

    def _ensure_simple_layout(self, campaign: EmailCampaign) -> EmailCampaign:
        if (
            getattr(campaign, "layout_mode", EmailCampaign.LayoutMode.SIMPLE)
            == EmailCampaign.LayoutMode.SIMPLE
        ):
            return campaign
        if campaign.layout_mode == EmailCampaign.LayoutMode.COMPONENTS:
            _copy_component_products_to_simple(campaign, campaign)
        campaign.layout_mode = EmailCampaign.LayoutMode.SIMPLE
        campaign.save(update_fields=["layout_mode"])
        return campaign

    def _editor_campaign(self, request, campaign_id):
        from django.shortcuts import get_object_or_404

        campaign = get_object_or_404(EmailCampaign, pk=campaign_id)
        if not self.has_change_permission(request, campaign):
            raise PermissionDenied
        return self._ensure_simple_layout(campaign)

    def retired_visual_editor_view(self, request, campaign_id):
        self._editor_campaign(request, campaign_id)
        return HttpResponseRedirect(reverse("admin:emails_emailcampaign_simple_editor", args=[campaign_id]))

    def simple_editor_view(self, request, campaign_id):
        from django.shortcuts import render
        from emails.simple_editor import content_for

        campaign = self._editor_campaign(request, campaign_id)
        return render(request, "emails/simple_editor.html", {
            "campaign": campaign,
            "content": {
                key: value for key, value in content_for(campaign).items()
                if key != "visual_document"
            },
            "campaign_products": campaign.campaign_products.select_related("product").order_by("order", "id"),
            "preview_recipient_label": self._recipient_label(campaign.preview_recipient),
        })

    def simple_editor_save_view(self, request, campaign_id):
        from emails.simple_editor import DEFAULT_CONTENT, normalize_headings, valid_media_url

        campaign = self._editor_campaign(request, campaign_id)
        if request.method != "POST":
            return JsonResponse({"error": "POST erforderlich."}, status=405)
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict):
                raise ValueError("Ungültige Daten.")
            content = {**(campaign.editor_content or {})}
            for key in DEFAULT_CONTENT:
                if key in {"product_texts", "headings"}:
                    continue
                if key in payload:
                    content[key] = str(payload[key])[:10000]
            if not valid_media_url(content.get("logo_url", DEFAULT_CONTENT["logo_url"])):
                raise ValueError("Die Logo-URL muss mit http oder https beginnen.")
            if content.get("theme", "orange") not in {"orange", "green"}:
                raise ValueError("Das Farbschema ist ungültig.")
            if content.get("certs_image_url") and not valid_media_url(content["certs_image_url"]):
                raise ValueError("Die Zertifikatsgrafik benötigt eine gültige http- oder https-URL.")
            if content.get("intro_image_url") and not valid_media_url(content["intro_image_url"]):
                raise ValueError("Die Intro-Grafik benötigt eine gültige http- oder https-URL.")
            if "headings" in payload:
                raw_headings = payload["headings"]
                if not isinstance(raw_headings, list) or len(raw_headings) > 30:
                    raise ValueError("Maximal 30 Zwischenüberschriften sind möglich.")
                headings = normalize_headings(raw_headings)
                if len(headings) != len(raw_headings):
                    raise ValueError("Eine Zwischenüberschrift hat eine ungültige Kennung.")
                if any(item.get("image_url") and not valid_media_url(item["image_url"]) for item in raw_headings):
                    raise ValueError("Bild-URLs in Zwischenblöcken müssen mit http oder https beginnen.")
                product_ids = {
                    str(pk) for pk in campaign.campaign_products.values_list("id", flat=True)
                }
                if any(
                    heading["after_product_id"] not in product_ids | {""}
                    for heading in headings
                ):
                    raise ValueError("Die Position einer Zwischenüberschrift ist ungültig.")
                content["headings"] = headings
            product_texts = payload.get("product_texts")
            if isinstance(product_texts, dict):
                allowed_ids = {str(pk) for pk in campaign.campaign_products.values_list("product_id", flat=True)}
                for item in product_texts.values():
                    if not isinstance(item, dict):
                        continue
                    for url in str(item.get("media_urls", "")).splitlines():
                        if url.strip() and not valid_media_url(url):
                            raise ValueError("Produktbilder benötigen eine gültige http- oder https-URL.")
                content["product_texts"] = {
                    key: {
                        field: str(value)[:10000]
                        for field, value in item.items() if field in {"section_heading", "title", "description", "media_urls"}
                    }
                    for key, item in product_texts.items()
                    if key in allowed_ids and isinstance(item, dict)
                }
            campaign.editor_content = content
            update_fields = ["editor_content"]
            if "subject" in payload:
                campaign.subject = str(payload["subject"]).strip()[:255]
                update_fields.append("subject")
            if "status" in payload:
                status = str(payload["status"])
                if status not in EmailCampaign.Status.values:
                    raise ValueError("Der Kampagnenstatus ist ungültig.")
                campaign.status = status
                update_fields.append("status")
            if "preview_recipient_id" in payload:
                from newsletter.models import NewsletterRecipient

                recipient_id = payload["preview_recipient_id"]
                if recipient_id in (None, ""):
                    campaign.preview_recipient = None
                else:
                    try:
                        campaign.preview_recipient = NewsletterRecipient.objects.get(
                            pk=recipient_id,
                            is_present_in_shopware=True,
                        )
                    except (NewsletterRecipient.DoesNotExist, ValueError, TypeError):
                        raise ValueError("Der Vorschau-Empfänger wurde nicht gefunden.") from None
                update_fields.append("preview_recipient")
            if getattr(campaign, "status", EmailCampaign.Status.DRAFT) == EmailCampaign.Status.READY:
                if not getattr(campaign, "subject", "").strip():
                    raise ValueError("Zum Aktivieren ist ein Betreff erforderlich.")
                if getattr(campaign, "send_at", None) is None:
                    raise ValueError("Zum Aktivieren ist ein Sendedatum erforderlich.")
            if getattr(
                campaign, "layout_mode", EmailCampaign.LayoutMode.SIMPLE
            ) != EmailCampaign.LayoutMode.SIMPLE:
                campaign.layout_mode = EmailCampaign.LayoutMode.SIMPLE
                update_fields.append("layout_mode")
            campaign.save(update_fields=list(dict.fromkeys(update_fields)))
            return JsonResponse({
                "saved": True,
                "status": getattr(campaign, "status", EmailCampaign.Status.DRAFT),
                "preview_recipient": self._recipient_label(
                    getattr(campaign, "preview_recipient", None)
                ),
            })
        except (ValueError, TypeError) as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    def simple_editor_preview_view(self, request, campaign_id):
        from emails.simple_editor import build_simple_mjml

        campaign = self._editor_campaign(request, campaign_id)
        if request.method != "POST":
            return JsonResponse({"error": "POST erforderlich."}, status=405)
        try:
            content = json.loads(request.body)
            mjml = build_simple_mjml(
                campaign,
                recipient=campaign.preview_recipient,
                override=content,
            )
            return JsonResponse({"html": compile_mjml_to_html(mjml)})
        except Exception:
            logger.exception("Simple email preview failed for campaign %s", campaign_id)
            return JsonResponse({"error": "Vorschau konnte nicht erstellt werden."}, status=500)

    def simple_editor_search_view(self, request, campaign_id):
        from products.models import Product

        self._editor_campaign(request, campaign_id)
        query = request.GET.get("q", "").strip()[:100]
        if len(query) < 2:
            return JsonResponse({"products": []})
        products = Product.objects.filter(is_archived=False).filter(
            Q(erp_nr__icontains=query) | Q(sku__icontains=query) | Q(name__icontains=query)
        ).order_by("erp_nr")[:12]
        return JsonResponse({"products": [
            {"id": product.pk, "label": f"{product.erp_nr} · {product.name or ''}"}
            for product in products
        ]})

    @staticmethod
    def _recipient_label(recipient) -> str:
        if recipient is None:
            return "Kein Vorschau-Empfänger gewählt"
        customer = getattr(recipient, "customer", None)
        erp_nr = getattr(recipient, "erp_nr", "") or getattr(customer, "erp_nr", "")
        name = getattr(recipient, "full_name", "") or getattr(customer, "name", "")
        email = getattr(recipient, "email", "")
        details = " · ".join(part for part in (erp_nr, name, email) if part)
        return details or str(getattr(recipient, "pk", ""))

    def simple_editor_recipient_search_view(self, request, campaign_id):
        from newsletter.models import NewsletterRecipient

        self._editor_campaign(request, campaign_id)
        query = request.GET.get("q", "").strip()[:100]
        if len(query) < 2:
            return JsonResponse({"recipients": []})
        recipients = (
            NewsletterRecipient.objects.filter(is_present_in_shopware=True)
            .filter(
                Q(email__icontains=query)
                | Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(erp_nr__icontains=query)
                | Q(customer__erp_nr__icontains=query)
                | Q(customer__name__icontains=query)
            )
            .select_related("customer")
            .order_by("email", "pk")[:12]
        )
        return JsonResponse({
            "recipients": [
                {"id": recipient.pk, "label": self._recipient_label(recipient)}
                for recipient in recipients
            ]
        })

    def simple_editor_product_add_view(self, request, campaign_id):
        from products.models import Product

        campaign = self._editor_campaign(request, campaign_id)
        if request.method != "POST":
            return JsonResponse({"error": "POST erforderlich."}, status=405)
        try:
            payload = json.loads(request.body)
            product = Product.objects.get(pk=payload.get("product_id"), is_archived=False)
            campaign_product, _ = EmailCampaignProduct.objects.get_or_create(
                campaign=campaign, product=product,
                defaults={"order": campaign.campaign_products.count()},
            )
            if getattr(
                campaign, "layout_mode", EmailCampaign.LayoutMode.SIMPLE
            ) != EmailCampaign.LayoutMode.SIMPLE:
                campaign.layout_mode = EmailCampaign.LayoutMode.SIMPLE
                campaign.save(update_fields=["layout_mode"])
            return JsonResponse({"id": campaign_product.pk})
        except (Product.DoesNotExist, ValueError, TypeError):
            return JsonResponse({"error": "Produkt nicht gefunden."}, status=400)

    def simple_editor_product_view(self, request, campaign_id, product_id):
        from decimal import Decimal, InvalidOperation

        campaign = self._editor_campaign(request, campaign_id)
        if request.method != "POST":
            return JsonResponse({"error": "POST erforderlich."}, status=405)
        try:
            item = campaign.campaign_products.get(pk=product_id)
            payload = json.loads(request.body)
            action = payload.get("action")
            if action == "remove":
                ordered_items = list(campaign.campaign_products.order_by("order", "id"))
                item_index = next(i for i, row in enumerate(ordered_items) if row.pk == item.pk)
                previous_id = str(ordered_items[item_index - 1].pk) if item_index else ""
                item.delete()
                content = dict(campaign.editor_content or {})
                product_texts = dict(content.get("product_texts") or {})
                product_texts.pop(str(item.product_id), None)
                content["product_texts"] = product_texts
                headings = list(content.get("headings") or [])
                for heading in headings:
                    if heading.get("after_product_id") == str(item.pk):
                        heading["after_product_id"] = previous_id
                content["headings"] = headings
                campaign.editor_content = content
                campaign.save(update_fields=["editor_content"])
            elif action == "price":
                mode = payload.get("mode")
                value = str(payload.get("value", "")).replace(",", ".").strip()
                amount = Decimal(value) if value else None
                if amount is not None and (not amount.is_finite() or amount <= 0):
                    raise ValueError("Der Wert muss größer als 0 sein.")
                if mode == "price":
                    if amount is not None:
                        from emails.mjml import ProductEmailProxy, _campaign_sales_channel_ids

                        list_price = ProductEmailProxy(
                            item.product,
                            sales_channel_ids=_campaign_sales_channel_ids(campaign),
                        ).price
                        if list_price is not None and amount >= list_price:
                            raise ValueError("Der Sonderpreis muss unter dem Listenpreis liegen.")
                    item.special_price_override, item.discount_pct = amount, None
                elif mode == "percent":
                    if amount is not None and amount >= 100:
                        raise ValueError("Rabatt muss unter 100 % liegen.")
                    item.special_price_override, item.discount_pct = None, amount
                elif mode == "none":
                    item.special_price_override = item.discount_pct = None
                else:
                    raise ValueError("Unbekannter Preismodus.")
                item.full_clean()
                item.save(update_fields=["special_price_override", "discount_pct"])
            elif action in {"up", "down"}:
                items = list(campaign.campaign_products.order_by("order", "id"))
                index = next(i for i, row in enumerate(items) if row.pk == item.pk)
                other = index + (-1 if action == "up" else 1)
                if 0 <= other < len(items):
                    items[index], items[other] = items[other], items[index]
                    for position, row in enumerate(items):
                        row.order = position
                    EmailCampaignProduct.objects.bulk_update(items, ["order"])
            else:
                raise ValueError("Unbekannte Aktion.")
            if getattr(
                campaign, "layout_mode", EmailCampaign.LayoutMode.SIMPLE
            ) != EmailCampaign.LayoutMode.SIMPLE:
                campaign.layout_mode = EmailCampaign.LayoutMode.SIMPLE
                campaign.save(update_fields=["layout_mode"])
            return JsonResponse({"saved": True})
        except (EmailCampaignProduct.DoesNotExist, ValueError, InvalidOperation, StopIteration, ValidationError) as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    def export_html_view(self, request, campaign_id: int):
        try:
            campaign = EmailCampaign.objects.get(pk=campaign_id)
        except EmailCampaign.DoesNotExist:
            return JsonResponse({"error": "Kampagne nicht gefunden."}, status=404)

        campaign = self._ensure_simple_layout(campaign)

        try:
            mjml = render_campaign_mjml(campaign, recipient=campaign.preview_recipient)
            html = compile_mjml_to_html(mjml)
            text = html_to_plain_text(html)
        except Exception:
            logger.exception("MJML export failed for campaign %s", campaign_id)
            return JsonResponse({"error": "Fehler beim Rendern der Kampagne."}, status=500)

        if request.GET.get("download"):
            response = HttpResponse(html, content_type="text/html; charset=utf-8")
            safe_title = campaign.internal_title[:40].replace(" ", "_")
            filename = f"email_{campaign.pk}_{safe_title}.html"
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            return response

        return JsonResponse({"html": html, "mjml": mjml, "text": text})


@admin.register(EmailSmtpSettings)
class EmailSmtpSettingsAdmin(BaseAdmin):
    actions_detail = ("test_smtp_connection",)
    readonly_fields = BaseAdmin.readonly_fields + ("configuration_status",)
    fieldsets = (
        (
            _("Status"),
            {
                "fields": ("is_active", "configuration_status"),
            },
        ),
        (
            _("SMTP-Verbindung"),
            {
                "fields": ("host", "port", "security", "username", "password", "timeout"),
            },
        ),
        (
            _("Absender"),
            {
                "fields": ("sender_name", "sender_email", "reply_to_email"),
            },
        ),
        (
            _("System"),
            {
                "fields": BaseAdmin.readonly_fields,
                "classes": ("collapse",),
            },
        ),
    )

    def changelist_view(self, request, extra_context=None):
        configuration = self.model.load()
        url = reverse("admin:emails_emailsmtpsettings_change", args=(configuration.pk,))
        return HttpResponseRedirect(url)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "password":
            kwargs["widget"] = PasswordInput(render_value=True)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(boolean=True, description=_("Vollständig eingerichtet"))
    def configuration_status(self, obj: EmailSmtpSettings) -> bool:
        return obj.smtp_is_configured

    @action(
        description=_("SMTP-Verbindung testen"),
        icon="wifi_tethering",
        variant=ActionVariant.PRIMARY,
    )
    def test_smtp_connection(self, request, object_id: str):
        configuration = self.get_object(request, object_id)
        if configuration is None:
            self.message_user(request, _("SMTP-Einstellungen nicht gefunden."), level=messages.ERROR)
            return self._redirect_to_changelist()
        try:
            EmailSmtpSettingsService().test_connection(configuration)
        except Exception as exc:
            self.message_user(
                request,
                _("SMTP-Verbindung fehlgeschlagen: %(error)s") % {"error": exc},
                level=messages.ERROR,
            )
        else:
            self.message_user(
                request,
                _("SMTP-Verbindung und Anmeldung waren erfolgreich."),
                level=messages.SUCCESS,
            )
        return HttpResponseRedirect(request.path)


@admin.register(EmailCampaignCategory)
class EmailCampaignCategoryAdmin(BaseAdmin):
    list_display = ("name", "created_at", "updated_at")
    search_fields = ("name",)
    ordering = ("name",)


@admin.register(EmailCampaignQueueEntry)
class EmailCampaignQueueEntryAdmin(BaseAdmin):
    _archived_state = False
    list_display = ("email", "campaign", "delivery_mode", "recipient", "customer", "status", "attempt_count", "queued_at", "sent_at")
    list_filter = ("status", "campaign", "queued_at", "sent_at")

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if self._archived_state:
            return queryset.filter(status=EmailCampaignQueueEntry.Status.SENT)
        return queryset.exclude(status=EmailCampaignQueueEntry.Status.SENT)

    @admin.display(description="Versandart")
    def delivery_mode(self, obj: EmailCampaignQueueEntry) -> str:
        return "Test" if obj.test_batch else "Serie"
    search_fields = (
        "email",
        "subject",
        "campaign__internal_title",
        "recipient__email",
        "recipient__first_name",
        "recipient__last_name",
        "recipient__erp_nr",
        "customer__erp_nr",
        "customer__name",
        "customer__email",
    )
    autocomplete_fields = ("campaign", "recipient", "customer")
    readonly_fields = BaseAdmin.readonly_fields + (
        "campaign",
        "test_batch",
        "recipient",
        "customer",
        "email",
        "subject",
        "status",
        "attempt_count",
        "last_attempt_at",
        "next_attempt_at",
        "sent_at",
        "error_message",
        "rendered_html_preview",
        "queued_at",
    )
    fieldsets = (
        (
            _("Warteschlange"),
            {
                "fields": ("campaign", "test_batch", "recipient", "customer", "email", "subject", "status"),
            },
        ),
        (
            _("Versand"),
            {
                "fields": ("queued_at", "last_attempt_at", "next_attempt_at", "attempt_count", "sent_at", "error_message"),
            },
        ),
        (
            _("E-Mail Vorschau"),
            {
                "fields": ("rendered_html_preview",),
            },
        ),
        (
            _("System"),
            {
                "fields": BaseAdmin.readonly_fields,
                "classes": ("collapse",),
            },
        ),
    )

    @admin.display(description=_("Gerenderte HTML E-Mail"))
    def rendered_html_preview(self, obj: EmailCampaignQueueEntry):
        if not obj.rendered_html:
            return "—"
        return format_html(
            '<iframe sandbox="" srcdoc="{}" '
            'style="width:100%;min-height:720px;border:1px solid #d1d5db;'
            'border-radius:6px;background:#fff;"></iframe>',
            obj.rendered_html,
        )


@admin.register(ArchivedEmailCampaignQueueEntry)
class ArchivedEmailCampaignQueueEntryAdmin(EmailCampaignQueueEntryAdmin):
    _archived_state = True
    ordering = ("-sent_at", "-pk")

    def has_view_permission(self, request, obj=None):
        return (
            request.user.has_perm("emails.view_emailcampaignqueueentry")
            or request.user.has_perm("emails.change_emailcampaignqueueentry")
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
