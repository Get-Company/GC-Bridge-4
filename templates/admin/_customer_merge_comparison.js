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

function contactRoleBadges(address, actions) {
  const marker = (role, label, icon, active) => {
    const symbol = active ? '<span aria-hidden="true">★</span>'
      : `<span class="material-symbols-outlined" aria-hidden="true">${icon}</span>`;
    const text = symbol + (active ? 'Std. ' : '') + label;
    const style = `class="contact-role${active ? ' active' : ''}"`;
    if (!actions) return `<span ${style}>${text}</span>`;
    return `<button type="button" ${style} data-default-current="${actions.defaults[role]}"
      title="${label} und Standard-Ansprechpartner in SW6, GC-Bridge und Büro+ setzen"
      onclick="setSynchronizedAddressDefault('${esc(actions.nr)}', '${esc(actions.id)}', '${role}', this)">${text}</button>`;
  };
  return `<div class="contact-roles">${marker('shipping', 'Lieferadresse', 'local_shipping', address.isShipping)}
    ${marker('billing', 'Rechnungsadresse', 'receipt_long', address.isBilling)}</div>`;
}

function contactDetails(address, checkbox = '') {
  const contact = address.contacts?.[0];
  const name = address.contactName || (contact ? 'Ohne Namen' : address.contacts ? 'Ohne Ansprechpartner' : address.label);
  const company = address.label && address.label !== name ? address.label : '';
  const lines = [company, address.street, [address.zip, address.city, address.country].filter(Boolean).join(' '),
    ...new Set([contact?.email, address.email].filter(Boolean)), ...new Set([contact?.phone, address.phone].filter(Boolean))];
  const note = contact?.proposedDefault
    ? (contact.isDefault ? 'Vorschlag · Neuer Standard' : 'Vorschlag · Standard aufheben')
    : contact?.isDefault && !contactRoles(address) ? '★ Standard dieser Anschrift' : '';
  return `<div class="contact-details">
    <div class="contact-person">${checkbox}<strong>${esc(name) || 'Ohne Bezeichnung'}${address.contactSuffix ? ` <small>${esc(address.contactSuffix)}</small>` : ''}</strong></div>
    ${note ? `<div class="contact-note">${esc(note)}</div>` : ''}
    ${lines.map((line, i) => line ? `<div${i === 0 ? ' class="contact-company"' : ''}>${esc(line)}</div>` : '').join('')}
  </div>`;
}

function contactNumbers(address) {
  const ans = address.microtechAddressNumber;
  const asp = address.contacts?.[0]?.microtechContactNumber ?? address.microtechContactNumber ?? '';
  return `<div class="microtech-number-pair" aria-label="Microtech-Kennung">
    <span>AnsNr <strong class="microtech-number-value">${ans === '' ? '—' : esc(ans)}</strong></span>
    <span>AnspNr <strong class="microtech-number-value">${asp === '' ? '—' : esc(asp)}</strong></span>
  </div>`;
}

function microtechContactMapping(nr, address, contact) {
  const localAddresses = searchData[nr]?.django?.addresses || [];
  const ansNr = address.microtechAddressNumber;
  const aspNr = contact?.microtechContactNumber ?? '';
  const matches = localAddresses.filter(local => String(local.erp_ans_nr ?? local.microtechAddressNumber) === String(ansNr)
    && String(local.erp_asp_nr ?? local.microtechContactNumber ?? '') === String(aspNr));
  const proposal = contact && !matches.length ? address.suggestedLocal : null;
  const selected = matches.length === 1 ? matches[0] : proposal;
  const labels = localAddresses.map(localAddressLabel);
  const counts = new Map();
  for (const label of labels) counts.set(label, (counts.get(label) || 0) + 1);
  const options = localAddresses.map((local, i) => {
    const detail = counts.get(labels[i]) > 1
      ? ` · AnsNr ${local.erp_ans_nr ?? '—'}, AnspNr ${local.erp_asp_nr ?? '—'} · ID ${local.id}` : '';
    return `<option value="${esc(local.id)}"${selected?.id === local.id ? ' selected' : ''}>${esc((proposal === local ? 'Vorschlag · ' : '') + labels[i] + detail)}</option>`;
  }).join('');
  if (!options) return '<div class="mt-2 text-[10px] text-gray-400">Keine bestehende GC-Bridge-Adresse verfügbar.</div>';
  return `<select class="merge-contact-map" aria-label="Bestehende GC-Bridge-Adresse zuordnen"
      data-ans-nr="${esc(ansNr)}" data-asp-nr="${esc(aspNr)}" onchange="assignMicrotechMapping(this)">
      <option value="">Bestehende GC-Bridge-Adresse zuordnen …</option>${options}
  </select>${proposal ? '<button type="button" class="contact-pick" onclick="assignMicrotechMapping(this.previousElementSibling)">Zuordnung prüfen</button>' : ''}`;
}

function isContactPreview() {
  return typeof customerAIDraft !== 'undefined' && Boolean(customerAIDraft);
}

function microtechContacts(nr, address) {
  if (isContactPreview()) return `<div class="contact-footer">${contactNumbers(address)}</div>`;
  const contact = address.contacts[0];
  const target = address.contactTarget;
  const roles = target && [target.isShipping && 'shipping', target.isBilling && 'billing'].filter(Boolean).join(',');
  const canChoose = target?.id && contact && contact.microtechContactNumber !== '' && address.microtechAddressNumber !== '';
  const selected = canChoose && String(target.microtechContactNumber) === String(contact.microtechContactNumber);
  const consistent = contact?.isDefault && !address.defaultConflict
    && (!roles || (target.isShipping === address.isShipping && target.isBilling === address.isBilling));
  const action = canChoose && (!consistent || !selected)
    ? `<button type="button" class="contact-pick" onclick="chooseStandardContact(this)"
        data-erp-nr="${esc(nr)}" data-address-id="${esc(target.id)}" data-ans-nr="${esc(address.microtechAddressNumber)}"
        data-asp-nr="${esc(contact.microtechContactNumber)}" data-roles="${roles}">${selected ? 'Als Std. wählen' : 'Auswählen'} <span aria-hidden="true">›</span></button>`
    : consistent && contactRoles(address) ? '<span class="contact-match">✓ Standard</span>' : '';
  return `<div class="contact-footer">
    <div class="contact-choices">${contactNumbers(address)}${action}</div>
    ${microtechContactMapping(nr, address, contact)}
  </div>`;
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
  return `<div class="comparison-section"><strong>${esc(label)}</strong>${detail ? `<span>${esc(detail)}</span>` : ''}</div>`;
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
  return sysKey === 'shopware' || sysKey === 'django' ? String(address.id ?? '') : '';
}
function availableAddressIds(nr, sysKey) {
  return [...new Set((comparisonData(nr, sysKey)?.addresses || [])
    .map(address => addressChoiceId(sysKey, address)).filter(value => value !== ''))];
}
function comparisonAddressActions(nr, sysKey, addresses) {
  if (sysKey === 'microtech' || !addresses.length) return '<div class="comparison-empty">—</div>';
  const groupId = `addr-group-${nr}-${sysKey}`;
  const available = availableAddressIds(nr, sysKey);
  const selected = addressSelection(nr, sysKey);
  const count = available.filter(id => selected.has(id)).length;
  return `<div class="comparison-address-actions flex items-center gap-2">
    <label class="flex items-center gap-1.5 text-[10px] text-gray-400 cursor-pointer select-none">
      <input type="checkbox" class="rounded" onchange="toggleAllAddr(this, '${esc(nr)}', '${sysKey}')"
        ${count === available.length && available.length ? 'checked' : ''}> Alle Adressen markieren
    </label>
    <span class="text-[10px] text-gray-400">${count}/${available.length}</span>
    <button onclick="deleteSelectedAddresses('${esc(nr)}', '${groupId}', '${sysKey}')"
      class="ml-auto px-2 py-0.5 text-[10px] rounded border border-red-300 dark:border-red-700 text-red-500 hover:bg-red-50 dark:hover:bg-red-900/20 transition flex items-center gap-1 disabled:opacity-30"
      id="del-btn-${groupId}">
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

function synchronizedDefaultActions(nr, group) {
  const defaults = synchronizedAddressDefaults(group);
  return defaults && !isContactPreview()
    ? {nr, id: group.django[0].id, defaults} : null;
}

function addressTransferArrows(nr, source, address) {
  if (isContactPreview()) return '';
  const row = searchData[nr] || {};
  const person = address.contactName || address.label || '';
  const arrow = (action, left, target, disabledReason = '') => {
    const label = [person, address.street, 'Nach ' + target + ' übernehmen', disabledReason].filter(Boolean).join(' · ');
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

function comparisonAddressCard(nr, sysKey, address, defaultActions = null) {
  const groupId = `addr-group-${nr}-${sysKey}`;
  const choiceId = addressChoiceId(sysKey, address);
  const choiceLabel = `Adresse ${choiceId} in ${sysKey} markieren`;
  const checkbox = choiceId !== ''
    ? `<input type="checkbox" value="${esc(choiceId)}" class="rounded mt-0.5 addr-cb-${groupId}"
        aria-label="${esc(choiceLabel)}" title="${esc(choiceLabel)}"
        onchange="toggleAddr(this, '${esc(nr)}', '${sysKey}')"
        ${addressSelection(nr, sysKey).has(choiceId) ? 'checked' : ''} style="flex-shrink:0">`
    : '';
  const mappings = sysKey === 'shopware'
    ? `<dl class="merge-identifiers merge-address-identifiers">${identifierRows([['SW6-Adress-ID', address.id]])}</dl>`
    : sysKey === 'django'
      ? `<dl class="merge-identifiers merge-address-identifiers">${editableShopwareMapping('SW6-Adress-ID', address.apiId, 'update_shopware_address_id', 'address_id', address.id, nr)}${editableMicrotechMapping(address)}</dl>`
      : '';
  const agreement = isContactPreview() ? 'Nach Übernahme stimmen alle drei überein' : 'Alle drei stimmen überein';
  const addressInfo = sysKey === 'shopware' && address.agreement
    ? `<div class="contact-match">✓ ${agreement}</div>` : '';
  const footer = sysKey === 'microtech' ? microtechContacts(nr, address)
    : `<div class="contact-footer">${mappings}${addressInfo}</div>`;
  return `<article class="comparison-address-card ${contactCardClass(address)}" data-system="${esc(sysKey)}"
      data-address-id="${esc(sysKey === 'microtech' ? address.microtechAddressNumber : address.id)}"
      data-contact-id="${esc(address.contacts?.[0]?.microtechContactNumber ?? '')}" data-erp-nr="${esc(nr)}">
    ${addressTransferArrows(nr, sysKey, address)}${contactNotice(address)}
    <div class="contact-content min-w-0">
      ${contactRoleBadges(address, defaultActions)}
      ${contactDetails(address, checkbox)}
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
    const issue = !address.contacts.length ? ''
      : !defaults.length ? 'Kein Standard in microtech.'
      : defaults.length > 1 ? 'Mehrere Standards in microtech.'
      : '';
    contacts.forEach(contact => {
      const aspNr = contact?.microtechContactNumber ?? '';
      const local = djangoForPair(ansNr, aspNr);
      const sw = shopwareFor(local);
      // The address flags alone say nothing about which contact Büro+ will
      // use. Split the rows only after inspecting the whole contact list.
      const ownsRoles = !address.contacts.length || Boolean(contact?.isDefault);
      const targets = local.length ? local : selected.length ? selected : sameAddress;
      const duplicateName = contact?.name && contactLabel(address, aspNr, contact.name) !== contact.name;
      if (duplicateName) [...local, ...sw].forEach(item => { item.contactSuffix = `(AnspNr ${aspNr})`; });
      const remote = {
        ...address, contacts: contact ? [contact] : [], contactCount: address.contacts.length,
        suggestedLocal: contact ? suggestedByPostal.get(ansNr) : null,
        contactTarget: targets.length === 1 ? targets[0] : null, defaultConflict: Boolean(issue),
        contactName: [contact?.title, contact?.name].filter(Boolean).join(' '),
        contactSuffix: duplicateName ? `(AnspNr ${aspNr})` : '',
        isShipping: ownsRoles && address.isShipping, isBilling: ownsRoles && address.isBilling,
        shippingConflict: duplicateShipping || address.roleConflicts.includes('Lieferanschrift'),
        billingConflict: duplicateBilling || address.roleConflicts.includes('Rechnungsanschrift'),
      };
      if (address.contacts.length && !contact) {
        remote.contactWarning = 'Bitte einen Ansprechpartner zuordnen.';
      } else if (issue) {
        remote.contactWarning = issue;
      } else if (contact && selectedNumbers.has(String(aspNr)) && contact !== standard) {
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
        else if ((item.isBilling && !remote.isBilling) || (item.isShipping && !remote.isShipping)) {
          item.contactWarning = 'Büro+ verwendet dafür eine andere Standardanschrift.';
        }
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
      item.contactWarning = 'Keine passende Zuordnung in microtech.';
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
  // Keep the selected people and the actual standards on the first page,
  // even when a postal address has many other contacts.
  const priority = group => group.django.some(contactRoles) || group.shopware.some(contactRoles) ? 0
    : group.microtech.some(contactRoles) ? 1 : 2;
  return groups.sort((a, b) => priority(a) - priority(b));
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
    if (remote && contactRoles(local) !== contactRoles(remote)) {
      const warning = 'Bridge und microtech verwenden unterschiedliche Standards.';
      remote.contactWarning ||= warning;
      local.contactWarning ||= remote.contactWarning;
    }
    if (group.shopware.length !== 1) continue;
    if (contactRoles(sw) !== contactRoles(local)) {
      const warning = 'SW6 und Bridge verwenden unterschiedliche Standardadressen.';
      sw.contactWarning ||= warning;
      local.contactWarning ||= warning;
    }
    if (!remote) continue;
    const defaults = synchronizedAddressDefaults(group);
    group.agreement = Boolean((defaults?.shipping || defaults?.billing)
      && customerId === localCustomerId
      && ![sw, local, remote].some(a => a.contactWarning)
      && person(sw) && person(sw) === person(local) && person(local) === person(remote));
    sw.agreement = group.agreement;
  }
}

function comparisonAddressCell(nr, sysKey, addresses, defaultActions = null) {
  if (!addresses.length) return '<div class="comparison-address-empty">Keine zugeordnete Adresse</div>';
  return addresses.map(address => comparisonAddressCard(nr, sysKey, address, defaultActions)).join('');
}

function addressGroupShopwareIdStatus(group) {
  const shopwareAddress = group.shopware?.length === 1 ? group.shopware[0] : null;
  const djangoAddress = group.django?.length === 1 ? group.django[0] : null;
  if (djangoAddress?.idWarning) return '<span class="comparison-identity-status comparison-identity-different">SW6-Adress-ID prüfen</span>';
  return comparisonIdentityStatus([shopwareAddress?.id, djangoAddress?.apiId].map(canonicalShopwareId), 'SW6-Adress-ID');
}

function contactComparisonRow(group, cells) {
  const match = group.agreement ? ' contact-agreement' : '';
  return comparisonRow(group.label, cells, {
    labelDetail: group.microtech.length ? '' : group.detail,
    labelStatus: addressGroupShopwareIdStatus(group),
    labelClass: 'comparison-address-label' + match,
    cellClass: 'comparison-address-cell' + match,
  });
}

function renderContactGroups(nr, groups) {
  const render = group => {
    const actions = synchronizedDefaultActions(nr, group);
    return contactComparisonRow(group, SYSTEMS.map(({key}) => comparisonAddressCell(nr, key, group[key], actions)));
  };
  const main = [], extra = [];
  for (const group of groups) {
    const [remote] = group.microtech;
    const secondary = !group.shopware.length && !group.django.length && remote?.contacts.length
      && !remote.suggestedLocal && !remote.contactWarning && !remote.contacts[0].isDefault && !remote.contacts[0].proposedDefault;
    (secondary ? extra : main).push(group);
  }
  if (!main.length || !extra.length || isContactPreview()) return groups.map(render).join('');
  return main.map(render).join('') + `<details class="contact-more">
    <summary>Weitere microtech-Kontakte (${extra.length})</summary>
    <div class="comparison-matrix">${extra.map(render).join('')}</div>
  </details>`;
}
