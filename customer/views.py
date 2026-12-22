from __future__ import annotations

import json
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from loguru import logger
from microtech.services.graphql_client import GraphQLMicrotechError

from customer.services.customer_merge import (
    CustomerDeleteService,
    CustomerIdUpdateService,
    CustomerMergeSearchService,
    CustomerSyncDirectionService,
    ShopwareCustomerAddressService,
    ShopwareCustomerMergeService,
    ShopwareMergeError,
)


def _backfill_orders_after_mapping(address_id: int) -> dict:
    """Repair only missing order links that match this Shopware address."""
    from customer.models import Address
    from orders.services.order_address_backfill import OrderAddressBackfillService

    try:
        customer_id = Address.objects.only("customer_id").get(pk=address_id).customer_id
        return OrderAddressBackfillService().reconcile_customer(
            customer_id=customer_id, address_id=address_id,
        )
    except Exception as exc:
        logger.exception("Bestelladressen nach Adresszuordnung nicht abgeglichen: {}", exc)
        return {"error": "Bestelladressen konnten nicht automatisch abgeglichen werden."}


def _with_django_source_cleanup(
    service: ShopwareCustomerMergeService, result: dict,
) -> dict:
    """Mirror a confirmed SW6 source-account deletion in the local database."""
    if result.get("status") != "merged":
        return result
    source_id = result.get("sourceId")
    target_id = result.get("targetId")
    if not isinstance(source_id, str) or not isinstance(target_id, str):
        raise ShopwareMergeError(
            "Shopware hat ein unvollständiges Merge-Ergebnis geliefert; die lokale Bereinigung wurde nicht ausgeführt.",
            code="GC_MERGE_DJANGO_CLEANUP_INVALID", status=502,
        )
    try:
        cleanup = service.cleanup_django_source_after_merge(
            source_sw_id=source_id,
            target_sw_id=target_id,
            source_erp_nr=str(result.get("sourceCustomerNumber") or ""),
            target_erp_nr=str(result.get("targetCustomerNumber") or ""),
        )
    except ShopwareMergeError as exc:
        # The remote merge is already verified. Report an actionable local
        # cleanup issue without misrepresenting the confirmed Shopware result.
        logger.error("Confirmed Shopware merge needs local Django cleanup: {}", exc)
        cleanup = {"status": "failed", "code": exc.code, "message": str(exc)}
    return {**result, "djangoCleanup": cleanup}


def customer_merge_view(request):
    context = {
        **admin.site.each_context(request),
        "title": "Kunden zusammenführen",
    }
    return TemplateResponse(request, "admin/customer_merge.html", context)


def customer_mapping_view(request):
    if not request.user.has_perm("customer.view_customer"):
        raise PermissionDenied
    return TemplateResponse(request, "admin/customer_mapping.html", {
        **admin.site.each_context(request), "title": "Kunden zuordnen",
    })


def customer_mapping_api(request):
    if request.method not in {"GET", "POST"}:
        return JsonResponse({"error": "GET oder POST erforderlich."}, status=405)
    if request.method == "GET" and not request.user.has_perm("customer.view_customer"):
        return JsonResponse({"error": "Keine Berechtigung zur Kundenansicht."}, status=403)
    if request.method == "POST" and not request.user.has_perm("customer.change_customer"):
        return JsonResponse({"error": "Keine Berechtigung zur Kundenbearbeitung."}, status=403)
    try:
        from customer.services.customer_mapping import CustomerMappingService

        service = CustomerMappingService()
        if request.method == "GET":
            return JsonResponse(service.mappings(int(request.GET.get("customer_id"))))
        if len(request.body) > 4096:
            raise ValueError("Die Anfrage ist zu groß.")
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        action = body.get("action")
        if action == "customer":
            if not request.user.has_perm("customer.add_customer"):
                return JsonResponse({"error": "Keine Berechtigung zum Anlegen von Kunden."}, status=403)
            result = service.link_customer(
                shopware_id=body.get("shopware_id"), erp_nr=body.get("erp_nr"),
                job_id=int(body.get("job_id")), user_id=request.user.pk,
            )
        elif action == "address":
            if not request.user.has_perms(["customer.change_address", "customer.add_address"]):
                return JsonResponse({"error": "Keine Berechtigung zur Adresszuordnung."}, status=403)
            ans_nr = body.get("ans_nr")
            result = service.link_address(
                customer_id=int(body.get("customer_id")),
                shopware_address_id=body.get("shopware_address_id"),
                ans_nr=int(ans_nr),
                job_id=int(body.get("job_id")), user_id=request.user.pk,
            )
            result["order_address_backfill"] = _backfill_orders_after_mapping(result["address_id"])
        elif action == "contact":
            if not request.user.has_perm("customer.change_address"):
                return JsonResponse({"error": "Keine Berechtigung zur Ansprechpartner-Zuordnung."}, status=403)
            result = service.link_contact(
                customer_id=int(body.get("customer_id")),
                shopware_address_id=body.get("shopware_address_id"),
                asp_nr=int(body.get("asp_nr")),
                job_id=int(body.get("job_id")), user_id=request.user.pk,
            )
        elif action == "create_contact":
            if not request.user.has_perm("customer.change_address"):
                return JsonResponse({"error": "Keine Berechtigung zum Anlegen von Ansprechpartnern."}, status=403)
            result = service.create_contact(
                customer_id=int(body.get("customer_id")),
                shopware_address_id=body.get("shopware_address_id"),
                user_id=request.user.pk,
            )
        elif action == "edit_address":
            if not request.user.has_perm("customer.change_address"):
                return JsonResponse({"error": "Keine Berechtigung zur Adressbearbeitung."}, status=403)
            result = service.edit_address(
                customer_id=int(body.get("customer_id")),
                shopware_address_id=body.get("shopware_address_id"),
                fields=body.get("fields"), user_id=request.user.pk,
            )
        elif action == "sync":
            if not request.user.has_perm("customer.change_address"):
                return JsonResponse({"error": "Keine Berechtigung zur Adressübertragung."}, status=403)
            result = service.sync_customer(
                customer_id=int(body.get("customer_id")), user_id=request.user.pk,
            )
        else:
            raise ValueError("Unbekannte Zuordnungsaktion.")
        return JsonResponse({"success": True, **result})
    except (TypeError, ValueError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception:
        logger.exception("Manuelle Kundenzuordnung oder microtech-Übertragung fehlgeschlagen")
        return JsonResponse({"error": "Die Zuordnung oder Übertragung konnte nicht bestätigt werden. Bitte Daten neu laden und prüfen."}, status=503)


def customer_merge_ai_view(request):
    return redirect("admin:customer_merge")


def customer_merge_ai_api(request):
    """Create user-owned analysis/review jobs; never accept client-side plans."""
    from django.urls import reverse
    from customer.services.merge_ai import CustomerMergeAIService

    if not request.user.has_perm("customer.change_customer"):
        return JsonResponse({"error": "Keine Berechtigung zur Kundenbearbeitung."}, status=403)
    if request.method not in {"GET", "POST"}:
        return JsonResponse({"error": "GET oder POST erforderlich."}, status=405)
    try:
        service = CustomerMergeAIService()
        if request.method == "GET":
            if request.GET.get("merge_search_id"):
                return JsonResponse(service.confirmed_merge(owner=request.user.pk, search_id=request.GET["merge_search_id"]))
            if request.GET.get("run_id"):
                return JsonResponse(service.public(service.get(request.GET["run_id"], request.user.pk)))
            providers = service.providers()
            return JsonResponse({
                "providers": [{"id": p.pk, "name": p.name, "model": p.model_name} for p in providers],
                "provider_admin_url": reverse("admin:ai_aiproviderconfig_changelist")
                    if request.user.has_perm("ai.change_aiproviderconfig") else "",
                "can_apply": request.user.has_perm("customer.change_address"),
                "can_merge": request.user.has_perm("customer.delete_customer"),
                "can_create_merge_target": request.user.has_perms(["customer.add_customer", "customer.add_address"]),
                "can_consolidate_addresses": request.user.has_perms(["customer.change_address", "customer.delete_address"]),
                "can_change_order": request.user.has_perm("orders.change_order"),
            })
        if len(request.body) > 16_384:
            raise ValueError("Die Anfrage ist zu groß.")
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        action = body.get("action")
        if action == "analyze":
            result = service.start(
                owner=request.user.pk, numbers=body.get("numbers"), provider_id=body.get("provider_id"),
                mapping_only=body.get("mapping_only", False), search_id=body.get("search_id", ""), separate_accounts=body.get("separate_accounts", False), previous_id=body.get("previous_id", ""), objection=body.get("objection", ""),
            )
        elif action == "merge":
            if not request.user.has_perm("customer.delete_customer"):
                return JsonResponse({"error": "Keine Berechtigung zum Kundenmerge."}, status=403)
            result = service.confirm_merge(owner=request.user.pk, search_id=body.get("search_id"),
                source_ref=body.get("source_ref"), target_ref=body.get("target_ref"),
                allow_create_target=request.user.has_perms(["customer.add_customer", "customer.add_address"]))
        elif action == "merge_status":
            if not request.user.has_perm("customer.delete_customer"):
                return JsonResponse({"error": "Keine Berechtigung zur Merge-Statusprüfung."}, status=403)
            result = service.recover_merge(owner=request.user.pk, run_id=body.get("run_id"))
        elif action == "address_merge_status":
            if not request.user.has_perms(["customer.change_address", "customer.delete_address"]):
                return JsonResponse({"error": "Keine Berechtigung zur Adresszusammenlegung."}, status=403)
            result = service.recover_addresses(owner=request.user.pk, run_id=body.get("run_id"))
        elif action in {"preview", "execute"}:
            state = service.get(body.get("run_id"), request.user.pk)
            index = body.get("index")
            if type(index) is not int or not 0 <= index < len(state.get("proposals", [])):
                raise ValueError("Ungültiger Vorschlag.")
            kinds = {op.get("kind") for op in state["proposals"][index]["operations"]}
            required = ["customer.change_customer"]
            if "merge_shopware" in kinds:
                required.append("customer.delete_customer")
            if kinds - {"merge_shopware", "link_customer"}:
                required.append("customer.change_address")
            if "import_shopware_address" in kinds:
                required.extend(["customer.add_address", "customer.add_customer"])
            if "consolidate_addresses" in kinds:
                from customer.services.address_consolidation import AddressConsolidationService
                required.append("customer.delete_address")
                operation = state["proposals"][index]["operations"][0]
                if AddressConsolidationService.preview(state["snapshot"], operation["target"])["order_count"]:
                    required.append("orders.change_order")
            if not request.user.has_perms(required):
                return JsonResponse({"error": "Keine Berechtigung für diese Änderungen."}, status=403)
            result = service.phase(owner=request.user.pk, run_id=state["id"], index=index,
                                   execute=action == "execute", token=body.get("preview_token", ""))
        else:
            raise ValueError("Unbekannte Aktion.")
        return JsonResponse(result, status=202)
    except (ValueError, TypeError) as exc:
        # Validation messages are locally authored. JSON parsing errors need no raw body.
        message = str(exc) if type(exc) is ValueError else "Die Anfrage ist ungültig."
        return JsonResponse({"error": message}, status=400)
    except Exception:
        return JsonResponse({"error": "Der KI-Auftrag konnte nicht verarbeitet werden. Bitte Warteschlange und Provider prüfen."}, status=503)


def customer_merge_resolve_api(request):
    """Phase 1: resolve matching ERP numbers and queue Microtech searches."""
    criteria = {
        "customer_number": request.GET.get("customer_number", "").strip(),
        "email": request.GET.get("email", "").strip(),
        "first_name": request.GET.get("first_name", "").strip(),
        "last_name": request.GET.get("last_name", "").strip(),
        "company": request.GET.get("company", "").strip(),
        "street": request.GET.get("street", "").strip(),
        "postal_code": request.GET.get("postal_code", "").strip(),
        "city": request.GET.get("city", "").strip(),
        "shopware_customer_id": request.GET.get("shopware_customer_id", "").strip(),
    }
    if any(criteria.values()):
        search_service = CustomerMergeSearchService()
        shopware_id_numbers = (
            search_service.resolve_shopware_customer_id_erp_numbers(
                customer_id=criteria["shopware_customer_id"],
            )
            if criteria["shopware_customer_id"]
            else []
        )
        lookup_criteria = {
            key: value
            for key, value in criteria.items()
            if key != "shopware_customer_id"
        }
        customer_numbers = [
            number.strip()
            for number in lookup_criteria["customer_number"].split(",")
            if number.strip()
        ]
        for number in shopware_id_numbers:
            if number not in customer_numbers:
                customer_numbers.append(number)
        lookup_criteria["customer_number"] = ",".join(customer_numbers)
        resolved_sets: dict[str, list[str]] = {}
        with ThreadPoolExecutor(max_workers=2) as executor:
            future_map = {
                executor.submit(search_service.resolve_shopware_erp_numbers, **lookup_criteria): "shopware",
                executor.submit(search_service.resolve_django_erp_numbers, **lookup_criteria): "django",
            }
            for future in as_completed(future_map):
                system = future_map[future]
                try:
                    resolved_sets[system] = future.result()
                except Exception as exc:
                    logger.error("{} customer resolve error: {}", system, exc)
                    resolved_sets[system] = []

        erp_nrs: list[str] = []
        for number in customer_numbers:
            if number and number not in erp_nrs:
                erp_nrs.append(number)
        for system in ("shopware", "django"):
            for erp_nr in resolved_sets.get(system, []):
                if erp_nr not in erp_nrs:
                    erp_nrs.append(erp_nr)

        microtech_candidates = search_service.microtech_candidate_numbers(erp_nrs)
        microtech_jobs = search_service.start_microtech_resolution_search(
            customer_number=",".join(microtech_candidates),
        )
        payload = {
            "erp_nrs": erp_nrs,
            "resolved_from": {**resolved_sets, "shopware_ids": shopware_id_numbers},
            "microtech_jobs": microtech_jobs,
            "search_summary": {
                "shopware_found": len(resolved_sets.get("shopware", [])),
                "shopware_ids_found": len(shopware_id_numbers),
                "django_found": len(resolved_sets.get("django", [])),
                "microtech_candidates": len(microtech_candidates),
                "microtech_candidate_numbers": microtech_candidates,
                "microtech_search_started": bool(microtech_jobs),
            },
        }
        if request.GET.get("ai_search") == "1":
            if not (request.user.has_perm("customer.view_customer") or request.user.has_perm("customer.change_customer")):
                return JsonResponse({"error": "Keine Berechtigung zur Kundensuche."}, status=403)
            from customer.services.merge_ai import CustomerMergeAIService
            try:
                payload["ai_search"] = CustomerMergeAIService().begin_search(
                    owner=request.user.pk, numbers=erp_nrs, microtech_jobs=microtech_jobs)
            except ValueError as exc:
                return JsonResponse({"error": str(exc)}, status=400)
        return JsonResponse(payload)

    # Compatibility for callers of the former free-text endpoint.
    query_raw = request.GET.get("q", "")
    terms = [t.strip() for t in query_raw.split(",") if t.strip()]
    if not terms:
        return JsonResponse({"error": "Keine Suchbegriffe angegeben."}, status=400)

    search_service = CustomerMergeSearchService()
    resolved_sets: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=4) as executor:
        future_map = {executor.submit(search_service.resolve_query, t): t for t in terms}
        for future in as_completed(future_map):
            term = future_map[future]
            try:
                resolved_sets[term] = future.result()
            except Exception as exc:
                logger.error("Resolve error for '{}': {}", term, exc)
                resolved_sets[term] = []

    # Deduplicate, preserve order
    erp_nrs: list[str] = []
    seen: set[str] = set()
    for term in terms:
        for nr in resolved_sets.get(term, []):
            if nr not in seen:
                erp_nrs.append(nr)
                seen.add(nr)

    microtech_candidates = search_service.microtech_candidate_numbers(erp_nrs)
    microtech_jobs = search_service.start_microtech_resolution_search(
        customer_number=",".join(microtech_candidates),
    )

    return JsonResponse(
        {
            "erp_nrs": erp_nrs,
            "resolved_from": resolved_sets,
            "microtech_jobs": microtech_jobs,
            "search_summary": {
                "microtech_candidates": len(microtech_candidates),
                "microtech_candidate_numbers": microtech_candidates,
            },
        }
    )


def customer_merge_search_cell_api(request):
    """Phase 2: Search a single system for a single ERP number."""
    erp_nr = request.GET.get("erp_nr", "").strip()
    system = request.GET.get("system", "").strip()
    shopware_customer_id = request.GET.get("shopware_customer_id", "").strip()
    if not erp_nr or not system:
        return JsonResponse({"error": "erp_nr und system erforderlich."}, status=400)

    search_service = CustomerMergeSearchService()
    if system == "django":
        data = search_service.search_django(
            erp_nr,
            shopware_customer_id=shopware_customer_id,
        )
    elif system == "shopware":
        data = search_service.search_shopware(erp_nr)
    elif system == "microtech":
        if not search_service.is_microtech_existing_customer_number(erp_nr):
            return JsonResponse({"erp_nr": erp_nr, "system": system, "data": None})
        result = search_service.start_microtech_customer_search(erp_nr)
        if result.get("error"):
            return JsonResponse({"erp_nr": erp_nr, "system": system, "data": result})
        return JsonResponse(
            {
                "erp_nr": erp_nr,
                "system": system,
                "pending": True,
                "microtech_job_id": result["job_id"],
            }
        )
    else:
        return JsonResponse({"error": f"Unbekanntes System: {system}"}, status=400)

    return JsonResponse({"erp_nr": erp_nr, "system": system, "data": data})


def customer_merge_microtech_search_status_api(request):
    """Expose and, if due, poll only customer-merge Sentinel jobs."""
    raw_job_ids = request.GET.get("job_ids", "")
    job_ids: list[int] = []
    for raw_job_id in raw_job_ids.split(","):
        try:
            job_id = int(raw_job_id)
        except (TypeError, ValueError):
            continue
        if job_id > 0 and job_id not in job_ids:
            job_ids.append(job_id)
    if not job_ids:
        return JsonResponse({"error": "Mindestens eine gültige Microtech-Job-ID erforderlich."}, status=400)

    # The regular Celery beat performs this polling in production. Polling due
    # jobs here as well keeps an active admin search responsive if it happens
    # between two beat ticks, while still using the Sentinel as the sole route
    # to GraphQL and Microtech.
    from microtech.models import MicrotechGraphQLJob
    from microtech.services import MicrotechJobSentinelService

    now = timezone.now()
    active_statuses = {
        MicrotechGraphQLJob.Status.QUEUED,
        MicrotechGraphQLJob.Status.SUBMITTED,
        MicrotechGraphQLJob.Status.RUNNING,
        MicrotechGraphQLJob.Status.WAITING_WEBHOOK,
    }
    due_jobs = MicrotechGraphQLJob.objects.filter(pk__in=job_ids, status__in=active_statuses).filter(
        next_poll_at__lte=now
    )
    sentinel = MicrotechJobSentinelService()
    for job in due_jobs:
        if (job.context or {}).get("source") != "customer_merge_search":
            continue
        sentinel.poll_job_once(job_id=job.pk)

    search_service = CustomerMergeSearchService()
    jobs = [search_service.get_microtech_search_job_status(job_id) for job_id in job_ids]
    return JsonResponse({"jobs": jobs})


def customer_merge_search_api(request):
    """Legacy full-search endpoint; Microtech cells are returned as Sentinel jobs."""
    query_raw = request.GET.get("erp_nrs", "")
    erp_nrs = [nr.strip() for nr in query_raw.split(",") if nr.strip()]
    if not erp_nrs:
        return JsonResponse({"error": "Keine Suchbegriffe angegeben."}, status=400)

    search_service = CustomerMergeSearchService()
    results: dict[str, dict] = {}

    def _search(system, nr):
        if system == "django":
            return (system, nr, search_service.search_django(nr))
        elif system == "shopware":
            return (system, nr, search_service.search_shopware(nr))
        else:
            if not search_service.is_microtech_existing_customer_number(nr):
                return (system, nr, None)
            result = search_service.start_microtech_customer_search(nr)
            if result.get("error"):
                return (system, nr, result)
            return (system, nr, {"pending": True, "microtech_job_id": result["job_id"]})

    search_tasks = []
    for nr in erp_nrs:
        results[nr] = {"django": None, "shopware": None, "microtech": None}
        for sys in ("django", "shopware", "microtech"):
            search_tasks.append((sys, nr))

    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(_search, sys, nr) for sys, nr in search_tasks]
        for future in as_completed(futures):
            try:
                system, nr, data = future.result()
                results[nr][system] = data
            except Exception as exc:
                logger.error("Search error: {}", exc)

    return JsonResponse({"results": results})


def _confirmed_contact_change(request, body, *, role=""):
    from django.contrib.admin.models import CHANGE, LogEntry
    from customer.models import Address

    if not request.user.has_perm("customer.change_address"):
        raise PermissionDenied
    address_id = body.get("django_address_id" if role else "address_id")
    if type(address_id) is not int or address_id < 1:
        raise ValueError("Adresse fehlt.")
    confirmation = body.get("confirmation")
    if not isinstance(confirmation, dict) or confirmation.get("confirmed") is not True:
        raise ValueError("Bitte die Zuordnung bestätigen.")
    if role and confirmation.get("erp_nr") != body.get("erp_nr"):
        raise ValueError("Die Anschrift gehört nicht zu diesem Kunden.")
    with transaction.atomic():
        result = CustomerIdUpdateService().confirm_microtech_assignment(
            address_id=address_id, ans_nr=body.get("ans_nr"), asp_nr=body.get("asp_nr"),
            confirmation=confirmation, role=role,
        )
        LogEntry.objects.log_actions(
            user_id=request.user.pk, queryset=Address.objects.filter(pk=address_id), action_flag=CHANGE,
            change_message=json.dumps({
                "microtech_mapping": {
                    "before": result["old_mapping"],
                    "after": {"ans_nr": result["ans_nr"], "asp_nr": result["asp_nr"]},
                },
                "previous_defaults": result["previous_defaults"], "role": role,
            }, ensure_ascii=False),
        )
    result["order_address_backfill"] = _backfill_orders_after_mapping(address_id)
    return result


def customer_update_ids_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict) or not isinstance(body.get("value", ""), str):
            raise ValueError("Ungültige Eingabe.")
        action = body.get("action", "")
        customer_id = body.get("customer_id")
        address_id = body.get("address_id")
        shopware_id = body.get("shopware_id")
        value = body.get("value", "").strip()

        service = CustomerIdUpdateService()

        if action == "update_django_name":
            if not customer_id:
                return JsonResponse({"error": "customer_id erforderlich."}, status=400)
            result = service.update_django_name(int(customer_id), value)
        elif action == "update_erp_nr":
            if not customer_id:
                return JsonResponse({"error": "customer_id erforderlich."}, status=400)
            result = service.update_erp_nr(int(customer_id), value)
        elif action == "update_shopware_customer_number":
            if not shopware_id:
                return JsonResponse({"error": "shopware_id erforderlich."}, status=400)
            result = service.update_shopware_customer_number(shopware_id, value)
        elif action in ("update_shopware_id", "update_shopware_address_id"):
            is_address = action == "update_shopware_address_id"
            if not request.user.has_perm("customer.change_address" if is_address else "customer.change_customer"):
                raise PermissionDenied
            target = address_id if is_address else customer_id
            other_key = "customer_id" if is_address else "address_id"
            # Only an explicitly submitted empty value may unlink a record.
            if "value" not in body or other_key in body or type(target) is not int or target < 1:
                raise ValueError("Bitte genau einen Datensatz und die zugehörige SW6-ID angeben.")
            update = service.update_shopware_address_id if is_address else service.update_shopware_id
            result = update(target, value)
            if is_address and value:
                result["order_address_backfill"] = _backfill_orders_after_mapping(target)
        elif action == "save_address_link_batch":
            from django.contrib.admin.models import CHANGE, LogEntry
            from customer.models import Address

            if not request.user.has_perm("customer.change_address"):
                raise PermissionDenied
            changes = body.get("changes")
            deletions = body.get("deletions", [])
            if deletions and not request.user.has_perm("customer.delete_address"):
                raise PermissionDenied
            with transaction.atomic():
                saved = service.save_address_link_batch(customer_id, changes, deletions=deletions)
                audit = {"address_links": changes}
                if deletions:
                    audit["deleted_addresses"] = deletions
                LogEntry.objects.log_actions(
                    user_id=request.user.pk, queryset=Address.objects.filter(pk__in=[r["address_id"] for r in saved]),
                    action_flag=CHANGE, change_message=json.dumps(audit, ensure_ascii=False),
                )
            result = {"saved": saved}
            result["backfills"] = [
                _backfill_orders_after_mapping(row["address_id"])
                for row in saved if row["api_id"] and row["ans_nr"] is not None
            ]
        elif action == "save_address_links":
            from django.contrib.admin.models import CHANGE, LogEntry
            from customer.models import Address

            if not request.user.has_perm("customer.change_address"):
                raise PermissionDenied
            if type(address_id) is not int or address_id < 1 or "value" not in body or "customer_id" in body:
                raise ValueError("Bitte genau eine Bridge-Adresse und ihre Zuordnung angeben.")
            with transaction.atomic():
                result = service.save_address_links(
                    address_id, value, body.get("numbers"), body.get("previous"), move_from=body.get("move_from"),
                )
                LogEntry.objects.log_actions(
                    user_id=request.user.pk, queryset=Address.objects.filter(pk=address_id), action_flag=CHANGE,
                    change_message=json.dumps({"address_links": result}, ensure_ascii=False),
                )
            if value and result["saved"]["ans_nr"] is not None:
                result["order_address_backfill"] = _backfill_orders_after_mapping(address_id)
        elif action == "set_microtech_standard_contact":
            if not request.user.has_perm("customer.change_address"):
                raise PermissionDenied
            result = service.set_microtech_standard_contact(body.get("confirmation"))
            logger.info("Standardkontakt geändert: user={} customer={} ans={} asp={} previous={}",
                        request.user.pk, result["erp_nr"], result["ans_nr"], result["asp_nr"], result["previous_defaults"])
        elif action == "update_microtech_address_mapping":
            result = _confirmed_contact_change(request, body)
        else:
            return JsonResponse({"error": f"Unbekannte Aktion: {action}"}, status=400)

        return JsonResponse({"success": True, **result})
    except PermissionDenied:
        return JsonResponse({"error": "Keine Berechtigung für diese Änderung."}, status=403)
    except GraphQLMicrotechError as exc:
        return JsonResponse({"error": f"microtech hat die Änderung abgelehnt: {exc}"}, status=409)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("ID update failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc)}, status=500)


def customer_delete_microtech_api(request):
    """Delete one complete customer in Microtech only, after explicit UI confirmation."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.delete_customer"):
        return JsonResponse({"error": "Keine Berechtigung zum Löschen von Kunden."}, status=403)
    try:
        body = json.loads(request.body)
        erp_nr = str(body.get("erp_nr") or "").strip()
        if not erp_nr:
            return JsonResponse({"error": "AdrNr erforderlich."}, status=400)
        result = CustomerDeleteService().delete_microtech(erp_nr)
        return JsonResponse({"success": True, **result})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Microtech customer delete failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc)}, status=500)


def customer_delete_django_api(request):
    """Delete one customer from GC-Bridge only, after explicit UI confirmation."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.delete_customer"):
        return JsonResponse({"error": "Keine Berechtigung zum Löschen von Kunden."}, status=403)
    try:
        body = json.loads(request.body)
        erp_nr = str(body.get("erp_nr") or "").strip()
        if not erp_nr:
            return JsonResponse({"error": "AdrNr erforderlich."}, status=400)
        result = CustomerDeleteService().delete_django(erp_nr)
        return JsonResponse({"success": True, **result})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Django customer delete failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc)}, status=500)


def customer_delete_addresses_api(request):
    """Delete explicitly selected addresses from GC-Bridge only."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.delete_address"):
        return JsonResponse({"error": "Keine Berechtigung zum Löschen von Adressen."}, status=403)
    try:
        body = json.loads(request.body)
        erp_nr = str(body.get("erp_nr") or "").strip()
        address_ids = body.get("address_ids")
        if not erp_nr or not isinstance(address_ids, list) or not address_ids or any(
            type(address_id) is not int or address_id <= 0 for address_id in address_ids
        ):
            return JsonResponse({"error": "Kunde und gültige Adress-IDs erforderlich."}, status=400)

        from customer.models import Address

        # Lock the selected rows until deletion so a concurrent role change
        # cannot turn a checked secondary address into a default in between.
        with transaction.atomic():
            addresses = Address.objects.filter(customer__erp_nr=erp_nr, id__in=set(address_ids))
            roles = list(addresses.select_for_update().values_list("is_shipping", "is_invoice"))
            count = len(roles)
            if count != len(set(address_ids)):
                return JsonResponse({"error": "Adressen gehören nicht zum Kunden oder sind nicht mehr vorhanden. Bitte neu laden."}, status=400)
            if any(shipping or billing for shipping, billing in roles):
                return JsonResponse({
                    "error": "Standardliefer- und Standardrechnungsadressen sind geschützt. Es wurde keine Adresse gelöscht.",
                }, status=400)
            addresses.delete()
        logger.info("Deleted {} GC-Bridge addresses for AdrNr={}", count, erp_nr)
        return JsonResponse({"success": True, "deleted": count})
    except (ValueError, TypeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Address delete failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc)}, status=500)


def customer_merge_shopware_api(request):
    """Preview, execute or recover the transactional Shopware-only merge."""
    if request.method not in ("POST", "GET"):
        return JsonResponse({"error": "GET oder POST erforderlich."}, status=405)
    if not request.user.has_perms(("customer.change_customer", "customer.delete_customer")):
        return JsonResponse({"error": "Keine Berechtigung zum Zusammenführen und Löschen von Kunden."}, status=403)
    try:
        service = ShopwareCustomerMergeService()
        if request.method == "GET":
            if request.GET.get("action") != "status":
                return JsonResponse({"error": "GET ist nur für die Statusabfrage erlaubt."}, status=400)
            result = service.status(operation_id=request.GET.get("operation_id", ""))
            result = _with_django_source_cleanup(service, result)
            return JsonResponse({"success": True, **result})

        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        selection = {
            "keep_sw_id": body.get("keep_sw_id", ""),
            "delete_sw_id": body.get("delete_sw_id", ""),
            "default_billing_address_id": body.get("default_billing_address_id", ""),
            "default_shipping_address_id": body.get("default_shipping_address_id", ""),
        }
        if body.get("action") == "preview":
            result = service.preview(include_comparison=True, **selection)
        elif body.get("action") == "execute":
            result = service.merge(
                **selection, operation_id=body.get("operation_id", ""),
                preview_token=body.get("preview_token", ""),
            )
            result = _with_django_source_cleanup(service, result)
        else:
            raise ValueError("Bitte zuerst eine Vorschau abrufen und anschließend ausdrücklich bestätigen.")
        return JsonResponse({"success": True, **result})
    except ShopwareMergeError as exc:
        return JsonResponse(
            {"error": str(exc), "code": exc.code, "uncertain": exc.uncertain}, status=exc.status
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception:
        # Never expose raw upstream responses or tracebacks from credential operations.
        logger.error("Shopware merge request failed without a confirmed result")
        return JsonResponse({
            "error": "Kein bestätigtes Shopware-Ergebnis verfügbar. Bitte den Vorgangsstatus prüfen.",
            "code": "GC_MERGE_STATUS_UNKNOWN", "uncertain": True,
        }, status=502)


def customer_delete_shopware_addresses_api(request):
    """Delete explicitly selected non-default addresses from one SW6 customer."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.delete_address"):
        return JsonResponse({"error": "Keine Berechtigung zum Löschen von Adressen."}, status=403)
    try:
        body = json.loads(request.body)
        customer_id = str(body.get("customer_id", "")).strip()
        address_ids = body.get("address_ids", [])
        if not isinstance(address_ids, list):
            return JsonResponse({"error": "address_ids muss eine Liste sein."}, status=400)

        result = ShopwareCustomerAddressService().delete_addresses(
            customer_id=customer_id,
            address_ids=[str(address_id) for address_id in address_ids],
        )
        return JsonResponse({"success": True, **result})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Shopware address delete failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc)}, status=500)


def customer_sync_direction_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
        erp_nr = body.get("erp_nr", "").strip()
        direction = body.get("direction", "").strip()

        if not erp_nr:
            return JsonResponse({"error": "erp_nr erforderlich."}, status=400)
        if not direction:
            return JsonResponse({"error": "direction erforderlich."}, status=400)

        service = CustomerSyncDirectionService()
        result = service.sync(erp_nr, direction)
        return JsonResponse({"success": True, **result})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Sync direction failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": str(exc)}, status=500)


def customer_transfer_microtech_address_api(request):
    from customer.services.address_transfer import CustomerAddressTransferService

    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.change_address"):
        raise PermissionDenied
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ungültige Übertragung.")
        erp_nr = body.get("erp_nr")
        if not isinstance(erp_nr, str) or not erp_nr.isascii() or not erp_nr.isdecimal():
            raise ValueError("Gültige microtech-Kundennummer erforderlich.")
        transfer = CustomerAddressTransferService()
        if body.get("direction") == "import":
            ans, asp = body.get("ans_nr"), body.get("asp_nr")
            if type(ans) is not int or ans < 0 or "asp_nr" not in body or (asp is not None and (type(asp) is not int or asp < 0)):
                raise ValueError("Bitte Anschrift und Ansprechpartner prüfen.")
            result = transfer.import_address(
                erp_nr, ans, asp, can_add_customer=request.user.has_perm("customer.add_customer"),
                can_add_address=request.user.has_perm("customer.add_address"),
            )
        elif body.get("direction") == "export" and type(body.get("address_id")) is int:
            result = transfer.export_address(erp_nr, body["address_id"])
        else:
            raise ValueError("Ungültige Übertragungsrichtung oder Adresse.")
        return JsonResponse({"success": True, **result})
    except PermissionDenied:
        raise
    except (ValueError, GraphQLMicrotechError) as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    except Exception:
        logger.exception("Einzelübertragung zwischen Bridge und microtech fehlgeschlagen")
        return JsonResponse({"error": "Übertragung nicht bestätigt. Bitte den neu geladenen Stand prüfen."}, status=503)


def customer_adopt_shopware_address_api(request):
    """Copy one selected SW6 address and create its local customer when needed."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.change_address"):
        raise PermissionDenied
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        shopware_customer_id = str(body.get("shopware_customer_id") or "").strip()
        shopware_address_id = str(body.get("shopware_address_id") or "").strip()
        result = CustomerSyncDirectionService().import_shopware_address(
            shopware_customer_id=shopware_customer_id,
            shopware_address_id=shopware_address_id, copy_only=True, expected_erp_nr=str(body.get("erp_nr") or "").strip(),
            can_add_customer=request.user.has_perm("customer.add_customer"),
            can_add_address=request.user.has_perm("customer.add_address"),
        )
        return JsonResponse({"success": True, **result})
    except PermissionDenied:
        raise
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Shopware address import failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": "Die Shopware-Adresse konnte nicht nach Django übernommen werden."}, status=500)


def customer_adopt_django_address_api(request):
    """Copy one selected Django address to its existing SW6 customer."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    if not request.user.has_perm("customer.change_address"):
        raise PermissionDenied
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        erp_nr = str(body.get("erp_nr") or "").strip()
        django_address_id = body.get("django_address_id")
        result = CustomerSyncDirectionService().copy_address_to_shopware(
            erp_nr=erp_nr,
            django_address_id=django_address_id,
        )
        return JsonResponse({"success": True, **result})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Django address export failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": "Die Django-Adresse konnte nicht nach Shopware übernommen werden."}, status=500)


def customer_set_address_default_api(request):
    """Adopt agreed defaults locally or explicitly synchronize one role."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        role = body.get("role")
        if role == "selection":
            if not request.user.has_perm("customer.change_address"):
                raise PermissionDenied
            if body.get("confirmed") is not True:
                raise ValueError("Bitte die Übernahme bestätigen.")
            result = CustomerSyncDirectionService().save_default_selection(
                erp_nr=body.get("erp_nr"), targets=body.get("targets"), user_id=request.user.pk,
            )
            return JsonResponse({"success": True, **result})
        if role == "bridge":
            if not request.user.has_perm("customer.change_address"):
                raise PermissionDenied
            address_id = body.get("django_address_id")
            confirmation = body.get("confirmation")
            if type(address_id) is not int or address_id < 1:
                raise ValueError("Adresse fehlt.")
            if not isinstance(confirmation, dict) or confirmation.get("confirmed") is not True:
                raise ValueError("Bitte die Übernahme bestätigen.")
            result = CustomerSyncDirectionService().adopt_bridge_defaults(
                address_id=address_id, confirmation=confirmation, user_id=request.user.pk,
            )
            return JsonResponse({"success": True, **result})
        if role not in ("billing", "shipping"):
            raise ValueError("Ungültige Adressrolle.")
        result = _confirmed_contact_change(request, body, role=role)
        return JsonResponse({"success": True, **result})
    except PermissionDenied:
        return JsonResponse({"error": "Keine Berechtigung für diese Änderung."}, status=403)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except GraphQLMicrotechError as exc:
        # Microtech returns an actionable message when the customer record is
        # open and therefore locked.  Preserve that upstream business error so
        # the admin user knows which record to close before retrying.
        return JsonResponse(
            {"error": f"Microtech hat die Änderung abgelehnt: {exc}"},
            status=409,
        )
    except Exception as exc:
        logger.error("Address default synchronization failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": "Die Standardadresse konnte nicht synchronisiert werden."}, status=500)
