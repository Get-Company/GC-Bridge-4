from __future__ import annotations

import json
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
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
    contact_sync = None
    if cleanup.get("status") in {"deleted", "already_removed"}:
        try:
            contact_sync = service.reconcile_default_contacts_after_merge(result)
        except ValueError as exc:
            contact_sync = {"status": "needs_mapping", "message": str(exc)}
        except Exception:
            logger.exception("Confirmed Shopware merge needs Microtech default-contact reconciliation")
            contact_sync = {
                "status": "failed",
                "message": "Microtech-Ansprechpartner konnte nicht geprüft werden. Bitte den Status erneut prüfen.",
            }
    return {**result, "djangoCleanup": cleanup, "microtechContactSync": contact_sync}


def customer_merge_view(request):
    context = {
        **admin.site.each_context(request),
        "title": "Kunden Merge",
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


def customer_update_ids_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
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
        elif action == "update_shopware_id":
            if not customer_id:
                return JsonResponse({"error": "customer_id erforderlich."}, status=400)
            result = service.update_shopware_id(int(customer_id), value)
        elif action == "update_shopware_address_id":
            if not address_id:
                return JsonResponse({"error": "address_id erforderlich."}, status=400)
            result = service.update_shopware_address_id(int(address_id), value)
            if value:
                result["order_address_backfill"] = _backfill_orders_after_mapping(int(address_id))
        elif action == "update_microtech_address_mapping":
            if not address_id:
                return JsonResponse({"error": "address_id erforderlich."}, status=400)
            ans_nr = body.get("ans_nr")
            asp_nr = body.get("asp_nr")
            if ans_nr in (None, ""):
                return JsonResponse({"error": "AnsNr erforderlich."}, status=400)
            with transaction.atomic():
                result = service.update_microtech_address_mapping(
                    int(address_id),
                    int(ans_nr),
                    None if asp_nr in (None, "") else int(asp_nr),
                )
                from django.contrib.admin.models import CHANGE, LogEntry
                from customer.models import Address

                LogEntry.objects.log_actions(
                    user_id=request.user.pk,
                    queryset=Address.objects.filter(pk=int(address_id)),
                    action_flag=CHANGE,
                    change_message=json.dumps({
                        "microtech_mapping": {
                            "before": result["old_mapping"],
                            "after": {"ans_nr": result["ans_nr"], "asp_nr": result["asp_nr"]},
                        },
                    }, ensure_ascii=False),
                )
            result["order_address_backfill"] = _backfill_orders_after_mapping(int(address_id))
        else:
            return JsonResponse({"error": f"Unbekannte Aktion: {action}"}, status=400)

        return JsonResponse({"success": True, **result})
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
    try:
        body = json.loads(request.body)
        address_ids = body.get("address_ids", [])
        logger.info("Delete-Django-addresses request: address_ids={}", address_ids)
        if not address_ids:
            return JsonResponse({"error": "Keine Adressen ausgewaehlt."}, status=400)

        from customer.models import Address

        addresses = list(Address.objects.filter(id__in=address_ids))
        logger.info("Delete-Django-addresses: found {} addresses in DB", len(addresses))
        if not addresses:
            return JsonResponse({"error": "Keine Adressen gefunden."}, status=400)

        count = len(addresses)
        logger.info("Delete-Django-addresses: deleting {} addresses in Django", count)
        Address.objects.filter(id__in=address_ids).delete()
        logger.info("Delete-Django-addresses: deleted {} addresses", count)
        return JsonResponse({"success": True, "deleted": count})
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


def customer_adopt_shopware_address_api(request):
    """Copy one selected SW6 address and create its local customer when needed."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        shopware_customer_id = str(body.get("shopware_customer_id") or "").strip()
        shopware_address_id = str(body.get("shopware_address_id") or "").strip()
        result = CustomerSyncDirectionService().import_shopware_address(
            shopware_customer_id=shopware_customer_id,
            shopware_address_id=shopware_address_id,
        )
        return JsonResponse({"success": True, **result})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Shopware address import failed: {}\n{}", exc, traceback.format_exc())
        return JsonResponse({"error": "Die Shopware-Adresse konnte nicht nach Django übernommen werden."}, status=500)


def customer_adopt_django_address_api(request):
    """Copy one selected Django address to its existing SW6 customer."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        erp_nr = str(body.get("erp_nr") or "").strip()
        django_address_id = body.get("django_address_id")
        result = CustomerSyncDirectionService().export_django_address(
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
    """Set one fully mapped address as billing or shipping in all systems."""
    if request.method != "POST":
        return JsonResponse({"error": "POST erforderlich."}, status=405)
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError("Ein JSON-Objekt ist erforderlich.")
        result = CustomerSyncDirectionService().set_address_default(
            erp_nr=str(body.get("erp_nr") or "").strip(),
            django_address_id=body.get("django_address_id"),
            role=str(body.get("role") or "").strip(),
        )
        return JsonResponse({"success": True, **result})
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
