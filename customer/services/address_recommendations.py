"""Conservative recommendations for existing identifiers; Shopware owns roles."""
from core.services import BaseService

BUSINESS_FIELDS = ('company', 'name1', 'name2', 'name3', 'department', 'street',
                   'postal_code', 'city', 'country_code', 'email', 'title',
                   'first_name', 'last_name', 'phone')


def clean(value):
    return ' '.join(str(value or '').split()).casefold()


def microtech_company(fields):
    # Microtech often stores 'Firma' in Na1 and the company itself in Na2.
    return next((clean(fields.get(k)) for k in ('name1', 'name2', 'name3')
                 if clean(fields.get(k)) and clean(fields.get(k)) not in ('firma', 'herr', 'frau')), '')


def identical_addresses(left, right):
    return (all(clean(left.get(k)) for k in ('street', 'postal_code', 'city'))
            and any(clean(left.get(k)) for k in ('company', 'name1', 'first_name', 'last_name'))
            and all(clean(left.get(k)) == clean(right.get(k)) for k in BUSINESS_FIELDS))


def contact_label(fields):
    name = ' '.join(str(fields.get(key) or '').strip() for key in ('firstName', 'lastName')).strip()
    return f"{name or 'Ohne Namen'} (AnspNr {fields['contactNumber']})"


def matching_person(local, contact):
    return all(clean(local.get(a)) and clean(local.get(a)) == clean(contact.get(b))
               for a, b in [('first_name', 'firstName'), ('last_name', 'lastName')])


def single_contact_links(records, projected):
    """Fill a missing person even when the Bridge address has no shop counterpart."""
    local_addresses = [r for r in records if r['system'] == 'dj' and r['kind'] == 'address']
    postal_addresses = [r for r in records if r['system'] == 'mt' and r['kind'] == 'address']
    candidates_by_contact = {}
    for local in local_addresses:
        fields = projected[local['ref']]
        if fields.get('erp_asp_nr') is not None:
            continue
        ans = fields.get('erp_ans_nr')
        candidates = [r for r in postal_addresses if r['number'] == local['number']]
        if ans is not None:
            candidates = [r for r in candidates if r['fields'].get('addressSubNumber') == ans]
        else:
            candidates = [r for r in candidates if all(
                clean(fields.get(a)) and clean(fields[a]) == clean(r['fields'].get(b))
                for a, b in [('street', 'street'), ('postal_code', 'zipCode'), ('city', 'city')]
            ) and (not fields.get('country_code') or not r['fields'].get('country')
                   or clean(fields['country_code']) == clean(r['fields']['country']))]
        if len(candidates) != 1:
            continue
        postal = candidates[0]
        contacts = [r for r in records if r['kind'] == 'contact' and r['parent'] == postal['ref']]
        if len(contacts) != 1 or not matching_person(fields, contacts[0]['fields']):
            continue
        ans = postal['fields'].get('addressSubNumber')
        asp = contacts[0]['fields'].get('contactNumber')
        if any(type(n) is not int or n < 0 for n in (ans, asp)):
            continue
        if any(r['parent'] == local['parent'] and r['ref'] != local['ref']
               and projected[r['ref']].get('erp_ans_nr') == ans and projected[r['ref']].get('erp_asp_nr') == asp
               for r in local_addresses):
            continue
        candidates_by_contact.setdefault(contacts[0]['ref'], []).append((contacts[0], local))
    for candidates in candidates_by_contact.values():
        if len(candidates) == 1:
            yield candidates[0]


class AddressRecommendationService(BaseService):
    """Suggest only unambiguous existing matches, without reading or writing I/O."""

    @staticmethod
    def proposals(snapshot):
        records = snapshot['records']
        operations, evidence = [], []
        projected = {r['ref']: dict(r['fields']) for r in records}
        def add(kind, source, target, reason):
            operations.append(dict(kind=kind, source=source['ref'], target=target['ref'], reason=reason))
            field = next(k for k in ('street', 'contactNumber', 'addressSubNumber', 'id') if k in source['fields'])
            evidence.append(dict(ref=source['ref'], field=field, finding=reason))
        for customer in (r for r in records if r['system'] == 'sw' and r['kind'] == 'customer'):
            number = customer['number']
            local = next((r for r in records if r['system'] == 'dj' and r['kind'] == 'customer' and r['number'] == number), None)
            if not local:
                continue
            if not local['fields'].get('api_id'):
                add('link_customer', customer, local, 'Vorhandenes Shopkonto zuordnen.')
            elif clean(local['fields']['api_id']) != clean(customer['fields']['id']):
                continue
            addresses = [r for r in records if r['system'] == 'dj' and r['kind'] == 'address' and r['parent'] == local['ref']]
            shops = [r for r in records if r['system'] == 'sw' and r['kind'] == 'address' and r['parent'] == customer['ref']]
            defaults = {customer['fields'].get(k) for k in ('defaultBillingAddressId', 'defaultShippingAddressId')}
            # Selected Shopware records take precedence over identical spare rows.
            addresses.sort(key=lambda r: (r['fields'].get('api_id') not in defaults, r['ref']))
            for address in addresses:
                f = projected[address['ref']]
                shop = next((r for r in shops if clean(r['fields']['id']) == clean(f.get('api_id'))), None)
                if not shop and not f.get('api_id'):
                    matches = [r for r in shops if all(clean(f.get(a)) == clean(r['fields'].get(b)) and clean(f.get(a))
                        for a, b in [('street','street'),('postal_code','zipcode'),('city','city'),('first_name','firstName'),('last_name','lastName')])
                        and clean(f.get('company')) == clean(r['fields'].get('company'))
                        and not any(clean(x.get('api_id')) == clean(r['fields']['id']) for x in projected.values())]
                    if len(matches) == 1:
                        shop = matches[0]; f['api_id'] = shop['fields']['id']
                        add('link_shopware_address', shop, address, 'Vorhandene Anschrift und Person stimmen überein.')
                if not shop:
                    continue
                # A matching ID alone does not prove unchanged business fields.
                if any(not clean(f.get(a)) or clean(f.get(a)) != clean(shop['fields'].get(b))
                       for a,b in [('street','street'),('postal_code','zipcode'),('city','city'),('first_name','firstName'),('last_name','lastName')]):
                    continue
                if clean(f.get('company')) != clean(shop['fields'].get('company')):
                    continue
                is_standard = shop['fields']['id'] in defaults
                if not is_standard and any(other['ref'] != address['ref'] and other['fields'].get('api_id') in defaults
                                           and identical_addresses(f, other['fields']) for other in addresses):
                    continue
                current_mt = next((r for r in records if r['system']=='mt' and r['kind']=='address' and r['number']==number and r['fields'].get('addressSubNumber')==f.get('erp_ans_nr')), None)
                current_matches = current_mt and all(clean(f.get(a)) == clean(current_mt['fields'].get(b))
                    for a,b in [('street','street'),('postal_code','zipCode'),('city','city')])
                if not current_matches or (f.get('erp_asp_nr') is None and any(
                    r['kind'] == 'contact' and r['parent'] == current_mt['ref'] for r in records
                )):
                    matches = [r for r in records if r['system'] == 'mt' and r['kind'] == 'address' and r['number'] == number
                        and all(clean(f.get(a)) == clean(r['fields'].get(b)) and clean(f.get(a))
                                for a, b in [('street','street'),('postal_code','zipCode'),('city','city')])
                        and clean(f.get('company') or f.get('name1')) == microtech_company(r['fields'])
                        and (not r['fields'].get('country') or clean(f.get('country_code')) == clean(r['fields']['country']))
                        and clean(f.get('department')) == clean(r['fields'].get('department'))]
                    if len(matches) == 1:
                        mt = matches[0]
                        contacts = [r for r in records if r['kind'] == 'contact' and r['parent'] == mt['ref']]
                        person = [r for r in contacts if matching_person(f, r['fields'])]
                        source = person[0] if len(person) == 1 else mt if not contacts else None
                        if source:
                            ans, asp = mt['fields']['addressSubNumber'], source['fields'].get('contactNumber')
                            collisions = [r for r in addresses if r['ref'] != address['ref'] and projected[r['ref']].get('erp_ans_nr') == ans and projected[r['ref']].get('erp_asp_nr') == asp]
                            if all(identical_addresses(f, r['fields']) for r in collisions):
                                f.update(erp_ans_nr=ans, erp_asp_nr=asp)
                                add('link_microtech_address', source, address, 'Passende vorhandene Microtech-Anschrift und Person zuordnen.')
                if not is_standard or f.get('erp_ans_nr') is None:
                    continue
                mt = next((r for r in records if r['system'] == 'mt' and r['kind'] == 'address' and r['number'] == number and r['fields'].get('addressSubNumber') == f['erp_ans_nr']), None)
                if not mt or not all(clean(f.get(a)) == clean(mt['fields'].get(b))
                                     for a,b in [('street','street'),('postal_code','zipCode'),('city','city')]):
                    continue
                contacts = [r['fields'] for r in records if r['kind'] == 'contact' and r['parent'] == mt['ref']]
                selected = [c for c in contacts if c.get('contactNumber') == f.get('erp_asp_nr')]
                if contacts or f.get('erp_asp_nr') is not None:
                    if len(selected) != 1 or f.get('erp_asp_nr') is None or not matching_person(f, selected[0]):
                        continue
                old = [c for c in contacts if c.get('isDefault') is True]
                change_contact = bool(selected and old != selected)
                for role, swfield, djfield, mtfield in [('set_billing','defaultBillingAddressId','is_invoice','isDefaultBilling'),('set_shipping','defaultShippingAddressId','is_shipping','isDefaultShipping')]:
                    if shop['fields']['id'] != customer['fields'].get(swfield):
                        continue
                    if change_contact or not f.get(djfield) or not mt['fields'].get(mtfield):
                        reason = ('Standard-Ansprechpartner in Büro+ auf ' + contact_label(selected[0]) + ' setzen.'
                                  if change_contact else 'Rechnungs-/Lieferauswahl aus Shopware nach GC-Bridge und Microtech übernehmen.')
                        add(role, address, local, reason)
        for contact, address in single_contact_links(records, projected):
            add('link_microtech_address', contact, address,
                f"Einziger Ansprechpartner mit gleichem Namen: {contact_label(contact['fields'])}.")
        if not operations or len(operations) > 24:
            return []
        # A role change validates both Shopware defaults, so link both first.
        operations.sort(key=lambda operation: operation['kind'].startswith('set_'))
        title = ('Ansprechpartner zuordnen' if all(op['kind'] == 'link_microtech_address' for op in operations)
                 else 'Shopware-Zuordnungen übernehmen')
        return [dict(title=title, reason='', certainty='clear', questions=[], evidence=evidence, operations=operations)]
