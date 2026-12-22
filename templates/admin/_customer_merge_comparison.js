function normalize(d, sys) {
  if (!d || d.error) return null;
  if (sys === 'shopware') {
    const name = [d.firstName, d.lastName].filter(Boolean).join(' ');
    return {
      name: d.company || name || '',
      customerNr: d.customerNumber || '',
      customerNrLabel: 'Kundennr.',
      email: d.email || '',
      systemId: d.id || '',
      systemIdLabel: 'SW6-Kunden-ID',
      extra: [
        d.lastLogin ? `Login: ${d.lastLogin}` : '',
      ].filter(Boolean),
      addresses: (d.addresses || []).map(a => {
        const n = [a.salutation, a.title, a.firstName, a.lastName].filter(Boolean).join(' ');
        return {
          id: a.id || '', label: a.company || n,
          contactName: n, personName: [a.firstName, a.lastName].filter(Boolean).join(' '),
          phone: a.phoneNumber || '',
          street: a.street||'', zip: a.zipcode||'', city: a.city||'', country: a.countryIso||'',
          email: a.email||'', isShipping: Boolean(a.is_shipping), isBilling: Boolean(a.is_invoice),
        };
      }),
      orders: [],
    };
  }
  if (sys === 'django') {
    return {
      name: d.name || '',
      customerNr: d.erp_nr || '',
      customerNrLabel: 'AdrNr',
      email: d.email || '',
      systemId: d.api_id || '',
      systemIdLabel: 'SW6-Kunden-ID',
      extra: [
        d.vat_id ? `USt-ID: ${d.vat_id}` : '',
      ].filter(Boolean),
      addresses: (d.addresses || []).map(a => {
        const names = [a.name1, a.name2, a.name3].filter(Boolean);
        if (a.company && !names.some(n => n.trim().toLowerCase() === a.company.trim().toLowerCase())) {
          names.unshift(a.company);
        }
        return {
          id: a.id, apiId: a.api_id || '',
          microtechAddressNumber: a.erp_ans_nr ?? '',
          microtechContactNumber: a.erp_asp_nr ?? '',
          label: names.join(' / '),
          contactName: [a.first_name, a.last_name].filter(Boolean).join(' '),
          street: a.street||'', zip: a.postal_code||'', city: a.city||'', country: a.country_code||'',
          email: a.email||'', phone: a.phone||'',
          isShipping: Boolean(a.is_shipping), isBilling: Boolean(a.is_invoice),
        };
      }),
      orders: (d.orders || []).map(o => ({
        nr: o.order_number||'', total: o.total_price||'', state: o.order_state||'',
        date: o.purchase_date ? new Date(o.purchase_date).toLocaleDateString('de-DE') : '',
      })),
    };
  }
  // microtech
  return {
    name: d.name || '',
    customerNr: d.erp_nr || '',
    customerNrLabel: 'AdrNr',
    email: d.email || '',
    extra: [],
    addresses: (d.addresses || []).map(a => ({
      microtechAddressNumber: a.ans_nr ?? '',
      contacts: (a.contacts || (a.contact_numbers || []).map(asp_nr => ({asp_nr}))).map(contact => ({
        microtechContactNumber: contact.asp_nr ?? '',
        title: contact.title || '',
        name: [contact.first_name, contact.last_name].filter(Boolean).join(' '),
        email: contact.email || '',
        phone: contact.phone || '',
        isDefault: contact.is_default === true,
        changed: Boolean(contact._changed),
        proposedDefault: Boolean(contact._defaultChanged),
      })),
      label: [a.name1, a.name2, a.name3].filter(Boolean).join(' / '),
      street: a.street||'', zip: a.postal_code||'', city: a.city||'',
      country: a.country_code||'', email: a.email||'', phone: a.phone||'',
      isShipping: Boolean(a.is_shipping), isBilling: Boolean(a.is_invoice),
      roleConflicts: a.role_conflicts || [],
    })),
    orders: [],
  };
}

function standardAddressBadges(address) {
  const badges = [];
  if (address.isShipping) {
    const color = 'bg-blue-100 text-blue-700 dark:bg-blue-900/40 dark:text-blue-300';
    badges.push(`<span class="rounded-full px-2 py-0.5 text-[10px] font-semibold ${color}">Lieferadresse</span>`);
  }
  if (address.isBilling) {
    const color = 'bg-violet-100 text-violet-700 dark:bg-violet-900/40 dark:text-violet-300';
    badges.push(`<span class="rounded-full px-2 py-0.5 text-[10px] font-semibold ${color}">Rechnungsadresse</span>`);
  }
  return badges.length ? `<div class="flex flex-wrap gap-1">${badges.join('')}</div>` : '';
}

function localAddressLabel(address) {
  const contact = [address.first_name, address.last_name].filter(Boolean).join(' ');
  const place = [address.street, address.postal_code, address.city].filter(Boolean).join(', ');
  return contact || address.name1 || place || 'Bestehende GC-Bridge-Adresse';
}

function contactRoles(address) {
  return [address.isBilling && 'Rechnung', address.isShipping && 'Lieferung'].filter(Boolean).join(' und ');
}

function contactCardClass(address) {
  return address.contactWarning ? 'contact-conflict' : '';
}

function contactNotice(address) {
  return address.contactWarning
    ? `<div class="contact-warning"><span aria-hidden="true">⚠</span>${esc(address.contactWarning)}</div>` : '';
}

function contactLabel(address, number, name) {
  if (!name) return number === '' ? 'Ohne Zuordnung' : `AnspNr ${number}`;
  const duplicate = address.contacts.filter(c => c.name.toLowerCase() === name.toLowerCase()).length > 1;
  return duplicate && number !== '' ? `${name} (AnspNr ${number})` : name;
}

function contactRoleBadges(address) {
  const labels = [address.isShipping && 'Lieferadresse', address.isBilling && 'Rechnungsadresse'].filter(Boolean);
  return `<div class="contact-roles">${labels.length
    ? labels.map(label => `<span class="contact-role active"><span aria-hidden="true">★</span>Std. ${label}</span>`).join('')
    : '<span class="contact-role">Keine Standardadresse</span>'}</div>`;
}

function microtechReferences(address) {
  const number = value => value == null || value === '' ? '—' : esc(value);
  const contacts = (address.contacts || []).map(person => number(person.microtechContactNumber));
  return `<div class="microtech-references"><span>AnsNr ${number(address.microtechAddressNumber)}</span>
    <span>AnspNr ${contacts.join(', ') || '—'}</span></div>`;
}

function contactDetails(address, checkbox = '', system = '') {
  const contact = address.contacts?.[0];
  const name = address.contactName || (contact ? 'Ohne Namen' : address.contacts ? 'Ohne Ansprechpartner' : address.label);
  const company = address.label && address.label !== name ? address.label : '';
  const lines = [company, address.street, [address.zip, address.city, address.country].filter(Boolean).join(' '),
    ...new Set([contact?.email, address.email].filter(Boolean)), ...new Set([contact?.phone, address.phone].filter(Boolean))];
  const note = contact?.proposedDefault
    ? (contact.isDefault ? 'Vorschlag · Neuer Standard' : 'Vorschlag · Standard aufheben')
    : contact?.isDefault && !address.contactOptions && !contactRoles(address) ? '★ Standard dieser Anschrift' : '';
  return `<div class="contact-details">
    <div class="contact-person">${checkbox}<strong>${esc(name) || 'Ohne Bezeichnung'}${address.contactSuffix ? ` <small>${esc(address.contactSuffix)}</small>` : ''}</strong></div>
    ${system === 'microtech' ? microtechReferences(address) : ''}
    ${note ? `<div class="contact-note">${esc(note)}</div>` : ''}
    ${lines.map((line, i) => line ? `<div${i === 0 ? ' class="contact-company"' : ''}>${esc(line)}</div>` : '').join('')}
  </div>`;
}

// Read-only Bridge references in the AI comparison.
function contactNumbers(address) {
  const number = value => value == null || value === '' ? '—' : esc(value);
  return `<small>AnsNr ${number(address.microtechAddressNumber)} · AnspNr ${number(address.microtechContactNumber)}</small>`;
}

function isContactPreview() {
  return typeof customerAIDraft !== 'undefined' && Boolean(customerAIDraft);
}

function defaultContactList(nr, address) {
  const people = address.contactOptions;
  if (isContactPreview() || !people) return '';
  const ans = address.microtechAddressNumber;
  if (!people.length) return '<div class="contact-empty">Keine Ansprechpartner hinterlegt</div>';
  const count = people.filter(p => p.isDefault).length;
  const required = address.contactRequired;
  const postal = searchData[nr]?.microtech?.addresses?.find(a => String(a.ans_nr) === String(ans));
  const targets = postal ? bridgeContactTargets(nr, postal) : [];
  const status = required ? 'Erforderlich' : 'Optional';
  const conflict = count > 1 || (required && count === 0);
  const choices = [...people].sort((a,b) => Number(b.isDefault) - Number(a.isDefault)).map(person => {
    const asp = person.microtechContactNumber;
    const active = person.isDefault;
    const name = person.name || 'Ohne Namen';
    const needsLink = targets.length && !targets.some(a =>
      String(a.erp_ans_nr ?? '') === String(ans) && String(a.erp_asp_nr ?? '') === String(asp));
    const locked = ((required || address.roleConflicts.length) && active && !conflict && !needsLink)
      || ans === '' || asp === '' || isRowLoading(nr);
    const title = !active || conflict ? 'Als einzigen Standard dieser Anschrift wählen'
      : locked ? 'Aktueller Standard dieser Anschrift' : needsLink ? 'In der Bridge übernehmen' : 'Optionalen Standard entfernen';
    return `<label class="postal-person${active ? ' is-default' : ''}" title="${title}">
      <input type="checkbox" class="postal-person-check" ${active ? 'checked' : ''} ${locked ? 'disabled' : ''}
        data-erp-nr="${esc(nr)}" data-ans-nr="${esc(ans)}" data-asp-nr="${esc(asp)}"
        data-locked="${Boolean(locked)}" aria-label="${esc(name)}, AnspNr ${esc(asp)}, Standard für Anschrift ${esc(ans)}"
        onchange="chooseStandardContact(this)">
      <span>${esc(name)}</span><small>AnspNr ${asp === '' ? '—' : esc(asp)}</small>
    </label>`;
  }).join('');
  return `<section class="postal-contacts${conflict ? ' has-conflict' : ''}" aria-label="Standardansprechpartner für Anschrift ${esc(ans)}">
    <div class="postal-heading"><strong>Standardansprechpartner</strong><small data-saved="${status}">${status}</small></div>
    ${conflict ? `<p>${count ? 'Mehrere Kontakte markiert.' : 'Kein Standard gesetzt.'} Bitte eine Person wählen.</p>` : ''}
    <div class="postal-people">${choices}</div>
  </section>`;
}

/* ── Shared comparison matrix ────────────────────────── */
function comparisonData(nr, sysKey, sourceData = searchData) {
  return normalize(sourceData[nr]?.[sysKey], sysKey);
}

function comparisonUnavailable(nr, sysKey) {
  const raw = searchData[nr]?.[sysKey];
  const state = getCellState(nr, sysKey);
  if (raw?.error || state === 'failed') {
    return '<span class="text-xs text-amber-600 dark:text-amber-400">Nicht verfügbar</span>';
  }
  if (state === 'loading' || state === 'pending') {
    return `<span class="inline-flex items-center gap-1 text-xs text-gray-400">${spinner()} Lädt …</span>`;
  }
  return '<span class="comparison-empty">—</span>';
}

function comparisonValue(value, { mono = false, diff = false, title = '' } = {}) {
  const hasValue = value !== '' && value !== null && value !== undefined;
  const display = hasValue ? esc(value) : '<span class="comparison-empty">—</span>';
  return `<div class="comparison-value ${mono ? 'font-mono text-xs' : ''} ${diff ? 'diff-highlight rounded' : ''}"
    ${title ? `title="${esc(title)}"` : ''}>${display}</div>`;
}

function comparisonDiff(values) {
  const present = values.filter(value => value !== '' && value !== null && value !== undefined);
  return new Set(present).size > 1;
}

function hasComparableValues(values) {
  return values.filter(value => value !== '' && value !== null && value !== undefined).length >= 2;
}

function comparisonIdentityStatus(values, label = '') {
  if (!hasComparableValues(values)) return '';
  const normalized = values
    .filter(value => value !== '' && value !== null && value !== undefined)
    .map(value => String(value).trim().toLowerCase());
  const matches = new Set(normalized).size === 1;
  return `<span class="comparison-identity-status comparison-identity-${matches ? 'match' : 'different'}"
    title="${matches ? 'Alle vorhandenen Kennungen stimmen überein' : 'Vorhandene Kennungen unterscheiden sich'}">
    ${label ? esc(label) + ' ' : ''}${matches ? '✓ identisch' : '≠ unterschiedlich'}
  </span>`;
}

function comparisonRow(label, cells, { labelDetail = '', labelStatus = '', labelClass = '', cellClass = '' } = {}) {
  return `<div class="comparison-label ${labelClass}">${esc(label)}${labelDetail ? `<span class="comparison-label-detail">${esc(labelDetail)}</span>` : ''}${labelStatus}</div>`
    + cells.map(cell => `<div class="comparison-cell ${cellClass}">${cell}</div>`).join('');
}

function comparisonSection(label, detail = '') {
  return `<div class="comparison-section"><h3>${esc(label)}</h3>${detail ? `<span>${esc(detail)}</span>` : ''}</div>`;
}

function comparisonSystemHeader(nr, system) {
  return `<div class="comparison-system-header">
    <span class="text-[10px] font-semibold uppercase tracking-wider text-gray-400 flex items-center gap-1">
      <span class="material-symbols-outlined" style="font-size:12px">${system.icon}</span> ${system.label}
      <span id="column-status-${esc(nr)}-${system.key}">${columnStatusLabel(nr, system.key)}</span>
    </span>
  </div>`;
}

function addressSelection(nr, sysKey) {
  const key = `${nr}:${sysKey}`;
  if (!selectedAddressIds.has(key)) selectedAddressIds.set(key, new Set());
  return selectedAddressIds.get(key);
}
function addressChoiceId(sysKey, address) {
  if (address.deleteProtected || address.isShipping || address.isBilling || address.roleConflicts?.length) return '';
  return sysKey === 'shopware' || sysKey === 'django' ? String(address.id ?? '') : '';
}
// A linked row can already be a default in one system while the others are catching up.
// Microtech deletes an entire postal record, including all its contact rows.
function protectStandardAddresses(groups) {
  const protectedPostals = new Set();
  for (const group of groups) {
    const addresses = [...group.shopware, ...group.django, ...group.microtech];
    if (addresses.some(a => a.isShipping || a.isBilling || a.contactRequired || a.roleConflicts?.length)) {
      for (const address of addresses) address.deleteProtected = true;
    }
    for (const postal of group.microtech) {
      if (postal.deleteProtected) protectedPostals.add(postal.microtechAddressNumber);
    }
  }
  for (const group of groups) {
    for (const postal of group.microtech) {
      if (protectedPostals.has(postal.microtechAddressNumber)) postal.deleteProtected = true;
    }
  }
}

function availableAddressIds(nr, sysKey, groups = addressComparisonGroups(nr)) {
  return [...new Set(groups.flatMap(group => group[sysKey])
    .map(address => addressChoiceId(sysKey, address)).filter(value => value !== ''))];
}

function addressDeletionRow(nr, groups) {
  if (isContactPreview()) return '';
  const cells = SYSTEMS.map(({key}) => {
    const available = availableAddressIds(nr, key, groups);
    const selected = addressSelection(nr, key);
    const allowed = new Set(available);
    for (const id of selected) if (!allowed.has(id)) selected.delete(id);
    return available.length ? comparisonAddressActions(nr, key, available, selected.size) : '';
  });
  return cells.some(Boolean) ? comparisonRow('Zum Löschen', cells, {cellClass:'comparison-address-actions'}) : '';
}

function comparisonAddressActions(nr, sysKey, available, count) {
  const groupId = `addr-group-${nr}-${sysKey}`;
  return `<div class="comparison-address-actions flex items-center gap-2">
    <label class="flex items-center gap-1.5 text-[10px] text-gray-400 cursor-pointer select-none">
      <input type="checkbox" class="rounded" onchange="toggleAllAddr(this, '${esc(nr)}', '${sysKey}')"
        ${count === available.length ? 'checked' : ''}> Alle Nebenadressen markieren
    </label>
    <span class="text-[10px] text-gray-400">${count}/${available.length}</span>
    <button onclick="deleteSelectedAddresses('${esc(nr)}', '${groupId}', '${sysKey}')"
      class="ml-auto px-2 py-0.5 text-[10px] rounded border border-red-300 dark:border-red-700 text-red-500 hover:bg-red-50 dark:hover:bg-red-900/20 transition flex items-center gap-1 disabled:opacity-30"
      id="del-btn-${groupId}" ${count ? '' : 'disabled'}>
      <span class="material-symbols-outlined" style="font-size:12px">delete</span> Markierte löschen
    </button>
  </div>`;
}

function synchronizedAddressDefaults(group) {
  const django = group.django || [];
  const shopware = group.shopware || [];
  const microtech = group.microtech || [];
  if (django.length !== 1 || shopware.length !== 1 || microtech.length !== 1) return null;

  const djangoAddress = django[0];
  const shopwareAddress = shopware[0];
  const microtechAddress = microtech[0];
  const isFullyMapped = djangoAddress.id && djangoAddress.apiId
    && canonicalShopwareId(djangoAddress.apiId) === canonicalShopwareId(shopwareAddress.id)
    && djangoAddress.microtechAddressNumber !== ''
    && String(djangoAddress.microtechAddressNumber) === String(microtechAddress.microtechAddressNumber);
  if (!isFullyMapped || djangoAddress.idWarning || (microtechAddress.contactCount && !microtechAddress.contacts.length)) return null;

  return {
    billing: Boolean(djangoAddress.isBilling && shopwareAddress.isBilling && microtechAddress.isBilling && !microtechAddress.billingConflict && !microtechAddress.defaultConflict),
    shipping: Boolean(djangoAddress.isShipping && shopwareAddress.isShipping && microtechAddress.isShipping && !microtechAddress.shippingConflict && !microtechAddress.defaultConflict),
  };
}

function defaultAddressControls(nr, group) {
  if (isContactPreview()) return '';
  const row = searchData[nr];
  const [local] = group.django, [sw] = group.shopware, [mt] = group.microtech;
  const defaults = synchronizedAddressDefaults(group);
  const reasons = new Set();
  let hasMixedRole = false;
  function blocked() {
    if (isRowLoading(nr)) return 'Standardadressen werden geprüft …';
    if (!local) return 'Zuerst eine Bridge-Adresse zuordnen.';
    if (getCellState(nr, 'shopware') === 'not_found') return 'Kein Shopkonto vorhanden.';
    if (getCellState(nr, 'microtech') === 'not_found') return 'Microtech-Kunde fehlt. Bitte die Kundennummer prüfen.';
    if (!row?.shopware?.id || !row.microtech || row.microtech.error) return 'Bitte Shopware und Microtech erneut laden.';
    if (canonicalShopwareId(row.django?.api_id) !== canonicalShopwareId(row.shopware.id)) {
      return 'Zuerst die SW6-Kunden-ID in der Bridge prüfen und zuordnen.';
    }
    if (group.django.length !== 1 || group.shopware.length > 1) return 'Bitte Mehrfachzuordnungen prüfen.';
    if (!sw || local.idWarning) return 'Zuerst die passende SW6-Adresse prüfen und ihre Adress-ID in der Bridge speichern.';
    if (!mt) return local.microtechAddressNumber === ''
      ? 'Zuerst die Microtech-Anschrift und den Ansprechpartner zuordnen.'
      : 'Microtech liefert die zugeordnete Anschrift oder den Kontakt nicht. Bitte neu suchen und AnsNr und AnspNr prüfen.';
    if (!defaults) return 'Zuerst die Zuordnung von Anschrift und Ansprechpartner in Microtech prüfen.';
    return '';
  }
  const problem = blocked();
  const checkbox = (role, label, field, otherField, otherLabel) => {
    const checked = !problem && defaults[role];
    const mixed = !checked && [sw, local, mt].some(address => address?.[field]);
    hasMixedRole ||= mixed;
    const localOnly = !problem && !local[field] && sw[field] && mt[field]
      && !mt.defaultConflict && !mt[role + 'Conflict'];
    let reason = problem;
    if (!problem && !checked && !localOnly) {
      // The remote sync validates the other Shopware default as part of the same pair.
      const other = row.shopware.addresses.find(a => a[otherField]);
      if (!other) reason = `Bitte zuerst die SW6-${otherLabel} prüfen.`;
      else if (canonicalShopwareId(other.id) !== canonicalShopwareId(local.apiId)) {
        const links = row.django.addresses.filter(a => canonicalShopwareId(a.api_id) === canonicalShopwareId(other.id));
        if (!links.some(a => a.erp_ans_nr != null && a.erp_ans_nr !== '' &&
            row.microtech.addresses?.some(mt => String(mt.ans_nr) === String(a.erp_ans_nr)))) {
          reason = `Zuerst die SW6-${otherLabel} mit einer vorhandenen Microtech-Anschrift verknüpfen.`;
        }
      }
    }
    if (reason) reasons.add(reason);
    const title = reason || (checked ? 'Zum Wechseln die andere Adresse markieren.'
      : localOnly ? 'Nur in der Bridge übernehmen' : 'Standardadresse prüfen und festlegen');
    return `<button type="button" class="address-role-check" role="checkbox"
      aria-label="${label}" aria-checked="${checked ? 'true' : mixed ? 'mixed' : 'false'}" title="${esc(title)}"
      data-role="${role}" data-local-only="${localOnly}" ${checked || reason ? 'disabled' : ''}
      onclick="selectAddressRole(this)"><span aria-hidden="true">${checked ? '✓' : mixed ? '−' : ''}</span>${role === 'shipping' ? 'Lieferung' : 'Rechnung'}</button>`;
  };
  const shipping = checkbox('shipping', 'Standardlieferanschrift', 'isShipping', 'is_invoice', 'Rechnungsadresse');
  const billing = checkbox('billing', 'Standardrechnungsanschrift', 'isBilling', 'is_shipping', 'Lieferadresse');
  return `<div class="address-role-row" role="group" aria-label="Standards für ${esc(group.label)}"
      data-erp-nr="${esc(nr)}" data-address-id="${esc(local?.id ?? '')}">
    <strong>Standard für</strong>
    ${shipping}${billing}
    ${reasons.size ? `<span class="address-default-hint">${esc([...reasons].join(' '))}</span>`
      : hasMixedRole ? '<small>− Abweichung</small>' : ''}
  </div>`;
}

function addressTransferArrows(nr, source, address) {
  if (isContactPreview()) return '';
  const row = searchData[nr] || {};
  const person = address.contactName || address.label || '';
  const arrow = (action, left, target, disabledReason = '') => {
    const label = [person, address.street, 'Nach ' + target + ' kopieren', disabledReason].filter(Boolean).join(' · ');
    return `<button type="button" class="comparison-address-copy${left ? ' comparison-address-copy-left' : ''}"
      data-transfer="${action}" aria-label="${esc(label)}" title="${esc(label)}"
      ${disabledReason ? 'disabled' : ''} onclick="transferMergeAddress(this)">
      <span class="material-symbols-outlined" aria-hidden="true">${left ? 'arrow_back' : 'arrow_forward'}</span>
    </button>`;
  };
  if (source === 'shopware' && address.id) return arrow('from-shopware', false, 'Bridge');
  if (source === 'django' && address.id) {
    const shopMissing = !row.shopware?.id && getCellState(nr, 'shopware') === 'not_found';
    const missingHint = 'Kein Shopkonto vorhanden';
    const shopArrow = arrow('to-shopware', true, 'SW6', row.shopware?.id ? '' : shopMissing ? missingHint : 'SW6 nicht verfügbar');
    const microtechArrow = arrow('to-microtech', false, 'microtech', String(row.microtech?.erp_nr) === String(nr) ? '' : 'microtech-Kunde fehlt.');
    return shopMissing
      ? `<div class="shop-account-hint">${shopArrow}<span>${missingHint}</span></div>${microtechArrow}`
      : shopArrow + microtechArrow;
  }
  if (source === 'microtech' && address.microtechAddressNumber !== '' && (!address.contactCount || address.contacts.length)) {
    return arrow('from-microtech', true, 'Bridge');
  }
  return '';
}

function shopwareAddressTools(address) {
  const active = !isContactPreview() && address.id;
  const copy = active ? `<button type="button" class="sw-copy-id" onclick="copyShopwareAddressId(this)">
      <span class="material-symbols-outlined" aria-hidden="true">content_copy</span><span aria-live="polite">ID kopieren</span></button>` : '';
  return `<dl class="merge-identifiers merge-address-identifiers">${identifierRows([['SW6-Adress-ID', address.id, copy]])}</dl>`;
}

function comparisonAddressCard(nr, sysKey, address) {
  const groupId = `addr-group-${nr}-${sysKey}`;
  const choiceId = isContactPreview() ? '' : addressChoiceId(sysKey, address);
  const choiceLabel = `Adresse ${choiceId} in ${sysKey} markieren`;
  const checkbox = choiceId !== ''
    ? `<input type="checkbox" value="${esc(choiceId)}" class="rounded mt-0.5 addr-cb-${groupId}"
        aria-label="${esc(choiceLabel)}" title="${esc(choiceLabel)}"
        onchange="toggleAddr(this, '${esc(nr)}', '${sysKey}')"
        ${addressSelection(nr, sysKey).has(choiceId) ? 'checked' : ''} style="flex-shrink:0">`
    : '';
  const mappings = sysKey === 'shopware'
    ? shopwareAddressTools(address)
    : sysKey === 'django'
      ? `<dl class="merge-identifiers merge-address-identifiers">${editableShopwareMapping('SW6-Adress-ID', address.apiId, 'update_shopware_address_id', 'address_id', address.id, nr)}${editableMicrotechMapping(address)}</dl>`
      : '';
  const footer = sysKey === 'microtech' ? defaultContactList(nr, address)
    : `<div class="contact-footer">${mappings}</div>`;
  return `<article class="comparison-address-card ${contactCardClass(address)}" data-system="${esc(sysKey)}"
      data-street="${esc(address.street || '')}" data-address-id="${esc(sysKey === 'microtech' ? address.microtechAddressNumber : address.id)}"
      data-contact-id="${esc(address.contacts?.[0]?.microtechContactNumber ?? '')}" data-erp-nr="${esc(nr)}">
    ${addressTransferArrows(nr, sysKey, address)}${contactNotice(address)}
    <div class="contact-content min-w-0">
      ${contactRoleBadges(address)}
      ${contactDetails(address, checkbox, sysKey)}
      ${footer}
    </div>
  </article>`;
}

function addressComparisonGroups(nr, sourceData = searchData) {
  const sources = Object.fromEntries(SYSTEMS.map(system => [system.key, comparisonData(nr, system.key, sourceData) || {addresses: [], unavailable: true}]));
  const django = sources.django.addresses || [];
  const shopware = sources.shopware.addresses || [];
  const microtech = sources.microtech.addresses || [];
  const suggestedByPostal = new Map();
  if (sourceData === searchData && !isContactPreview()) {
    const locals = new Map((sourceData[nr]?.django?.addresses || []).map(a => [a.id, a]));
    for (const address of django) {
      const local = locals.get(address.id);
      const suggestion = singleContactSuggestion(nr, local);
      if (!suggestion) continue;
      address.contactSuggestion = suggestion;
      const ans = suggestion.postal.ans_nr;
      suggestedByPostal.set(ans, suggestedByPostal.has(ans) ? null : local);
    }
  }
  const usedDjango = new Set();
  const usedShopware = new Set();
  const groups = [];
  const bridgeRoles = django.filter(address => contactRoles(address));
  const duplicateRole = field => [shopware, bridgeRoles, microtech].some(rows => rows.filter(row => row[field]).length > 1);
  const duplicateShipping = duplicateRole('isShipping');
  const duplicateBilling = duplicateRole('isBilling');
  bridgeRoles.forEach(address => { address.bridgeSelection = true; });

  const valueForPair = value => value === '' || value === null || value === undefined ? '' : String(value);
  const pairKey = (ansNr, aspNr) => `${valueForPair(ansNr)}\u0000${valueForPair(aspNr)}`;
  const pairDetail = (ansNr, aspNr, suffix = '') =>
    `AnsNr ${valueForPair(ansNr) || '—'} · AnspNr ${valueForPair(aspNr) || '—'}${suffix}`;
  const djangoByPair = new Map();
  django.forEach((address, index) => {
    const key = pairKey(address.microtechAddressNumber, address.microtechContactNumber);
    if (!djangoByPair.has(key)) djangoByPair.set(key, []);
    djangoByPair.get(key).push({address, index});
  });
  const shopwareById = new Map();
  shopware.forEach((address, index) => {
    const id = canonicalShopwareId(address.id);
    if (!id) return;
    if (!shopwareById.has(id)) shopwareById.set(id, []);
    shopwareById.get(id).push({address, index});
  });
  const djangoForPair = (ansNr, aspNr) => (djangoByPair.get(pairKey(ansNr, aspNr)) || [])
    .filter(entry => !usedDjango.has(entry.index))
    .map(entry => entry.address);
  const shopwareFor = addresses => {
    const ids = new Set(addresses.map(address => canonicalShopwareId(address.apiId)).filter(Boolean));
    const matches = [];
    ids.forEach(id => (shopwareById.get(id) || []).forEach(entry => {
      if (!usedShopware.has(entry.index)) matches.push(entry.address);
    }));
    return matches;
  };
  const djangoIndex = new Map(django.map((address, index) => [address, index]));
  const shopwareIndex = new Map(shopware.map((address, index) => [address, index]));
  const markUsed = (addresses, indexByAddress, used) => addresses.forEach(address => used.add(indexByAddress.get(address)));

  microtech.forEach(address => {
    const ansNr = address.microtechAddressNumber;
    const contacts = address.contacts.length
      ? (djangoByPair.has(pairKey(ansNr, '')) ? [null, ...address.contacts] : address.contacts)
      : [null];
    const defaults = contacts.filter(contact => contact?.isDefault);
    const sameAddress = django.filter(item => String(item.microtechAddressNumber) === String(ansNr));
    const selected = sameAddress.filter(item => item.bridgeSelection);
    const selectedNumbers = new Set(selected.map(item => String(item.microtechContactNumber)));
    const standard = defaults.length === 1 ? defaults[0] : null;
    const defaultName = standard ? contactLabel(address, standard.microtechContactNumber, standard.name) : '';
    const contactRequired = Boolean(contactRoles(address));
    const issue = !address.contacts.length ? ''
      : contactRequired && !defaults.length ? 'Kein Standard in microtech.'
      : defaults.length > 1 ? 'Mehrere Standards in microtech.'
      : '';
    contacts.forEach(contact => {
      const aspNr = contact?.microtechContactNumber ?? '';
      const local = djangoForPair(ansNr, aspNr);
      const sw = shopwareFor(local);
      // The address flags alone say nothing about which contact Büro+ will
      // use. Split the rows only after inspecting the whole contact list.
      const ownsRoles = !address.contacts.length || Boolean(contact?.isDefault);
      const duplicateName = contact?.name && contactLabel(address, aspNr, contact.name) !== contact.name;
      if (duplicateName) [...local, ...sw].forEach(item => { item.contactSuffix = `(AnspNr ${aspNr})`; });
      const remote = {
        ...address, contacts: contact ? [contact] : [], contactCount: address.contacts.length,
        suggestedLocal: contact ? suggestedByPostal.get(ansNr) : null,
        contactRequired, defaultConflict: Boolean(issue),
        contactName: [contact?.title, contact?.name].filter(Boolean).join(' '),
        isShipping: ownsRoles && address.isShipping, isBilling: ownsRoles && address.isBilling,
        shippingConflict: duplicateShipping || address.roleConflicts.includes('Lieferanschrift'),
        billingConflict: duplicateBilling || address.roleConflicts.includes('Rechnungsanschrift'),
      };
      if (contactRequired && address.contacts.length && !contact) {
        remote.contactWarning = 'Bitte einen Ansprechpartner zuordnen.';
      } else if (issue) {
        remote.contactWarning = issue;
      } else if (standard && contact && selectedNumbers.has(String(aspNr)) && contact !== standard) {
        remote.contactWarning = `In microtech ist ${defaultName} Standard.`;
      } else if (contact === standard && contact && selected.some(item => String(item.microtechContactNumber) !== String(aspNr))) {
        const names = [...new Set(selected.map(item => contactLabel(address, item.microtechContactNumber, item.contactName)))];
        remote.contactWarning = `In der Bridge ist ${names.join(', ')} gewählt.`;
      }
      if (address.roleConflicts.length) {
        remote.contactWarning = `Widersprüchliche Angaben zur ${address.roleConflicts.join(' und ')}.`;
      } else if ((remote.isBilling && duplicateBilling) || (remote.isShipping && duplicateShipping)) {
        remote.contactWarning = 'Mehrere Standardanschriften für dieselbe Rolle.';
      }
      local.filter(item => item.bridgeSelection).forEach(item => {
        if (remote.contactWarning) item.contactWarning = remote.contactWarning;
      });
      markUsed(local, djangoIndex, usedDjango);
      markUsed(sw, shopwareIndex, usedShopware);
      groups.push({
        label: `Anschrift ${ansNr}${contact ? ` · Kontakt ${aspNr}` : ''}`,
        detail: pairDetail(ansNr, aspNr),
        shopware: sw,
        django: local,
        microtech: [remote],
      });
    });
  });

  django.forEach((address, index) => {
    if (usedDjango.has(index)) return;
    const ansNr = address.microtechAddressNumber;
    const aspNr = address.microtechContactNumber;
    const local = djangoForPair(ansNr, aspNr);
    const sw = shopwareFor(local);
    if (microtech.length) local.filter(item => item.bridgeSelection).forEach(item => {
      item.contactWarning = item.contactSuggestion
        ? 'Microtech-Zuordnung noch offen.' : 'Keine passende Zuordnung in microtech.';
    });
    markUsed(local, djangoIndex, usedDjango);
    markUsed(sw, shopwareIndex, usedShopware);
    groups.push({
      label: `Adresse ${groups.length + 1}`,
      detail: valueForPair(ansNr) || valueForPair(aspNr)
        ? pairDetail(ansNr, aspNr, ' · nicht in Microtech gefunden')
        : 'noch nicht zugeordnet',
      shopware: sw, django: local, microtech: [],
    });
  });

  shopware.forEach((address, index) => {
    if (usedShopware.has(index)) return;
    groups.push({
      label: `Adresse ${groups.length + 1}`,
      detail: 'noch nicht zugeordnet',
      shopware: [address], django: [], microtech: [],
    });
  });
  compareContactGroups(groups, sources);
  protectStandardAddresses(groups);
  // Keep the selected people and the actual standards on the first page,
  // even when a postal address has many other contacts.
  const priority = group => group.django.some(contactRoles) || group.shopware.some(contactRoles) ? 0
    : group.microtech.some(contactRoles) ? 1 : isSecondaryContactGroup(group) ? 3 : 2;
  groups.sort((a, b) => priority(a) - priority(b));
  // One selector per postal address, even when individual contacts have separate rows.
  // Include all its contacts regardless of pagination or collapsed detail rows.
  const inventories = new Map(microtech.map(a => [a.microtechAddressNumber, a.contacts]));
  for (const group of groups) {
    const remote = group.microtech[0];
    if (!remote || !inventories.has(remote.microtechAddressNumber)) continue;
    remote.contactOptions = inventories.get(remote.microtechAddressNumber);
    inventories.delete(remote.microtechAddressNumber);
  }
  return groups;
}

function compareContactGroups(groups, sources) {
  const clean = value => String(value || '').trim().replace(/\s+/g, ' ').toLocaleLowerCase('de');
  const person = a => clean(a.personName ?? a.contacts?.[0]?.name ?? a.contactName);
  const customerId = canonicalShopwareId(sources.shopware.systemId);
  const localCustomerId = canonicalShopwareId(sources.django.systemId);
  const linkedIds = new Map();
  const byId = new Map(sources.shopware.addresses.map(address => [canonicalShopwareId(address.id), address]));
  for (const local of sources.django.addresses) {
    const id = canonicalShopwareId(local.apiId);
    if (id) linkedIds.set(id, (linkedIds.get(id) || 0) + 1);
  }
  const idWarning = (item, id, mapped) => {
    if (!id) return '';
    if (id === customerId || (id === localCustomerId && !mapped)) return 'SW6-Kunden-ID im Feld für die Adress-ID.';
    if (!mapped && !sources.shopware.unavailable) return 'SW6-Adress-ID passt zu keiner Adresse dieses Kunden.';
    if (linkedIds.get(id) > 1) return 'SW6-Adress-ID mehrfach zugeordnet.';
    if (!mapped) return '';
    if (person(mapped) && person(item) && person(mapped) !== person(item)) return 'Ansprechpartner weicht ab. SW6-Adress-ID prüfen.';
    if (['street', 'zip', 'city'].some(field => clean(item[field]) && clean(mapped[field]) && clean(item[field]) !== clean(mapped[field]))) {
      return 'Anschrift weicht ab. SW6-Adress-ID prüfen.';
    }
    return '';
  };
  for (const group of groups) {
    // IDs and names are independent checks. A customer ID pasted into an
    // address field must never produce a green row, even if the labels match.
    const [sw] = group.shopware, [local] = group.django, [remote] = group.microtech;
    for (const item of group.django) {
      const id = canonicalShopwareId(item.apiId);
      const mapped = byId.get(id);
      const warning = idWarning(item, id, mapped);
      if (warning) {
        item.idWarning = warning;
        item.contactWarning = warning;
        if (mapped) mapped.contactWarning = warning;
      }
    }
    if (group.django.length !== 1) continue;
    if (remote && person(local) && person(remote) && person(local) !== person(remote)) {
      local.contactWarning ||= `In microtech ist ${remote.contactName} zugeordnet.`;
      remote.contactWarning ||= `In der Bridge ist ${local.contactName} zugeordnet.`;
    }
    if (remote && ['street','zip','city'].some(k => clean(remote[k]) && clean(local[k]) && clean(remote[k]) !== clean(local[k]))) {
      local.contactWarning ||= 'Anschrift weicht von microtech ab.';
      remote.contactWarning ||= 'Anschrift weicht von der Bridge ab.';
    }
    const linkedShop = group.shopware.length === 1 ? sw : null;
    const differences = new Map();
    for (const [field, label] of [['isShipping', 'Lieferung'], ['isBilling', 'Rechnung']]) {
      const systems = [];
      if (linkedShop && linkedShop[field] !== local[field]) systems.push('Shopware');
      if (remote && remote[field] !== local[field]) systems.push('Microtech');
      if (!systems.length) continue;
      const others = systems.join(' und ');
      const text = local[field]
        ? `in der Bridge gesetzt. In ${others} fehlt die Markierung.`
        : `in ${others} gesetzt. In der Bridge fehlt die Markierung.`;
      if (!differences.has(text)) differences.set(text, []);
      differences.get(text).push(label);
    }
    if (differences.size) local.contactWarning ||= [...differences].map(([text, roles]) =>
      `Standard für ${roles.join(' und ')} ${text}`).join(' ');
    if (!linkedShop || !remote) continue;
    const defaults = synchronizedAddressDefaults(group);
    group.agreement = Boolean((defaults?.shipping || defaults?.billing)
      && customerId === localCustomerId
      && ![sw, local, remote].some(a => a.contactWarning)
      && person(sw) && person(sw) === person(local) && person(local) === person(remote));
  }
}

function comparisonAddressCell(nr, sysKey, addresses) {
  if (!addresses.length) return '<div class="comparison-address-empty">Keine zugeordnete Adresse</div>';
  return addresses.map(address => comparisonAddressCard(nr, sysKey, address)).join('');
}

function addressGroupShopwareIdStatus(group) {
  const shopwareAddress = group.shopware?.length === 1 ? group.shopware[0] : null;
  const djangoAddress = group.django?.length === 1 ? group.django[0] : null;
  if (djangoAddress?.idWarning) return '<span class="comparison-identity-status comparison-identity-different">SW6-Adress-ID prüfen</span>';
  return comparisonIdentityStatus([shopwareAddress?.id, djangoAddress?.apiId].map(canonicalShopwareId), 'SW6-Adress-ID');
}

function contactComparisonRow(group, cells, controls = '') {
  const match = group.agreement ? ' contact-agreement' : '';
  return comparisonRow(group.label, cells, {
    labelDetail: group.microtech.length ? '' : group.detail,
    labelStatus: controls + addressGroupShopwareIdStatus(group),
    labelClass: 'comparison-address-label' + match,
    cellClass: 'comparison-address-cell' + match,
  });
}

function isSecondaryContactGroup(group) {
  const [remote] = group.microtech;
  return !group.shopware.length && !group.django.length && remote?.contacts.length && !remote.contactOptions
    && !remote.suggestedLocal && !remote.contactWarning && !remote.contacts[0].isDefault && !remote.contacts[0].proposedDefault;
}

function renderContactGroups(nr, groups) {
  const render = group => {
    const cells = SYSTEMS.map(({key}) => comparisonAddressCell(nr, key, group[key]));
    return contactComparisonRow(group, cells, defaultAddressControls(nr, group));
  };
  const main = [], extra = [];
  for (const group of groups) {
    (isSecondaryContactGroup(group) ? extra : main).push(group);
  }
  if (!main.length || !extra.length || isContactPreview()) return groups.map(render).join('');
  return main.map(render).join('') + `<details class="contact-more">
    <summary>Weitere microtech-Kontakte (${extra.length})</summary>
    <div class="comparison-matrix">${extra.map(render).join('')}</div>
  </details>`;
}
