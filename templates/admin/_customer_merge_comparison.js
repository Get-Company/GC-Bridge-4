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
  if (!address.contacts.length) return '<div class="contact-empty">Kein Ansprechpartner zugeordnet</div>';
  const count = people.filter(p => p.isDefault).length;
  const required = address.contactRequired;
  const postal = searchData[nr]?.microtech?.addresses?.find(a => String(a.ans_nr) === String(ans));
  const targets = postal ? bridgeContactTargets(nr, postal) : [];
  const status = required ? 'Erforderlich' : 'Optional';
  const conflict = count > 1 || (required && count === 0);
  const choices = address.contacts.map(person => {
    const asp = person.microtechContactNumber;
    const active = person.isDefault;
    const name = person.name || 'Ohne Namen';
    const needsLink = targets.length && !targets.some(a =>
      String(a.erp_ans_nr ?? '') === String(ans) && String(a.erp_asp_nr ?? '') === String(asp));
    const locked = (!mergeDrafts.get(nr)?.contacts[ans] && (required || address.roleConflicts.length) && active && !conflict && !needsLink)
      || ans === '' || asp === '' || isRowLoading(nr);
    const title = active && mergeDrafts.get(nr)?.contacts[ans] ? 'Änderung zurücknehmen' : !active || conflict ? 'Als einzigen Standard dieser Anschrift wählen'
      : locked ? 'Aktueller Standard dieser Anschrift' : needsLink ? 'In der Bridge übernehmen' : 'Optionalen Standard entfernen';
    return `<label class="postal-person${active ? ' is-default' : ''}" title="${title}">
      <input type="checkbox" class="postal-person-check" ${active ? 'checked' : ''} ${locked ? 'disabled' : ''}
        data-erp-nr="${esc(nr)}" data-ans-nr="${esc(ans)}" data-asp-nr="${esc(asp)}"
        data-locked="${Boolean(locked)}" aria-label="${esc(name)}, AnspNr ${esc(asp)}, Standard für Anschrift ${esc(ans)}"
        onchange="stageContact(this)">
      <span>${esc(name)}</span><small>AnspNr ${asp === '' ? '—' : esc(asp)}</small>
    </label>`;
  }).join('');
  return `<section class="postal-contacts${conflict ? ' has-conflict' : ''}" data-staged="${Boolean(mergeDrafts.get(nr)?.contacts[ans])}" aria-label="Standardansprechpartner für Anschrift ${esc(ans)}">
    <div class="postal-heading"><strong>Standardansprechpartner</strong><small data-saved="${status}">${status}</small></div>
    ${conflict ? `<p>${count ? 'Mehrere Kontakte markiert.' : 'Kein Standard gesetzt.'} Bitte eine Person wählen.</p>` : ''}
    <div class="postal-people">${choices}</div>
    ${microtechSaveButton(nr, ans, address.contacts[0].microtechContactNumber)}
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

function observeComparisonBars() {
  const results = document.getElementById('results-rows');
  const status = document.getElementById('global-admin-status-bar');
  const suggestions = document.getElementById('customer-ai-inline');
  const update = () => {
    const top = status?.offsetHeight || 0;
    if (suggestions) suggestions.style.top = top + 'px';
    results.style.setProperty('--comparison-top', (top + (suggestions?.offsetHeight || 0)) + 'px');
  };
  update();
  const observer = new ResizeObserver(update);
  if (status) observer.observe(status);
  if (suggestions) observer.observe(suggestions);
}

function comparisonHeader(nr) {
  const labels = {shopware:'Shopware', django:'Bridge', microtech:'Büro+'};
  return `<div class="comparison-head">
    <div class="comparison-matrix-corner">Merkmal</div>
    ${SYSTEMS.map(({key,icon}) => `<div class="comparison-system-header">
      <strong><span class="material-symbols-outlined" aria-hidden="true">${icon}</span>${labels[key]}</strong>
      <span id="column-status-${esc(nr)}-${key}">${columnStatusLabel(nr,key)}</span>
    </div>`).join('')}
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
  const linkedDefaults = new Set();
  for (const {django, microtech: [postal]} of groups) {
    if (!postal?.contacts[0]?.isDefault || postal.defaultConflict || postal.roleConflicts.length ||
        postal.shippingConflict || postal.billingConflict) continue;
    if (django.some(a => (a.isShipping || a.isBilling) && (!postal.isShipping || a.isShipping) &&
        (!postal.isBilling || a.isBilling))) linkedDefaults.add(postal.microtechAddressNumber);
  }
  for (const group of groups) {
    const addresses = [...group.shopware, ...group.django, ...group.microtech];
    if (addresses.some(a => a.isShipping || a.isBilling || a.contactRequired || a.roleConflicts?.length)) {
      for (const address of addresses) address.deleteProtected = true;
      // Another contact at the same postal address is not itself a default.
      // Only offer the unlinked Bridge copy if the default contact stays put.
      const [postal] = group.microtech;
      if (postal?.contacts[0] && !postal.contacts[0].isDefault && linkedDefaults.has(postal.microtechAddressNumber)) {
        for (const a of group.django) {
          if (!a.isShipping && !a.isBilling && !a.apiId) a.deleteProtected = false;
        }
      }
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

function availableAddressIds(nr, sysKey, groups = addressComparisonGroups(nr,{[nr]:projectedCustomer(nr)})) {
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
  return `<div class="comparison-address-actions flex items-center gap-2">
    <label class="flex items-center gap-1.5 text-[10px] text-gray-400 cursor-pointer select-none">
      <input type="checkbox" class="rounded" onchange="toggleAllAddr(this, '${esc(nr)}', '${sysKey}')"
        ${count === available.length ? 'checked' : ''}> Alle Nebenadressen markieren
    </label>
    <span class="text-[10px] text-gray-400">${count}/${available.length}</span>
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
    if (group.django.length > 1) return 'Doppelte Zuordnung in der Bridge prüfen.';
    if (group.shopware.length > 1) return 'Eine Shopware-Adresse auswählen.';
    if (!sw || local.idWarning) return 'Zuerst die passende SW6-Adresse prüfen und ihre Adress-ID in der Bridge speichern.';
    if (!mt) return local.microtechAddressNumber === ''
      ? 'Zuerst die Microtech-Anschrift und den Ansprechpartner zuordnen.'
      : missingMicrotechLink(local,row.microtech.addresses || []);
    if (mt.defaultConflict || !defaults) return 'Zuerst die Zuordnung von Anschrift und Ansprechpartner in Microtech prüfen.';
    if (mt.contactRequired && !contactRoles(mt)) return 'Für diese Rolle zuerst den Kontakt als Standard wählen.';
    return '';
  }
  const problem = blocked();
  const checkbox = (role, label, field) => {
    const checked = !problem && defaults[role];
    const mixed = !checked && [sw, local, mt].some(address => address?.[field]);
    hasMixedRole ||= mixed;
    const localOnly = !problem && !local[field] && sw[field] && mt[field]
      && !mt.defaultConflict && !mt[role + 'Conflict'];
    const reason = problem;
    const staged = local && mergeDrafts.get(nr)?.roles[role] === local.id;
    if (reason) reasons.add(reason);
    const title = staged ? 'Änderung zurücknehmen' : reason || (checked ? 'Zum Wechseln die andere Adresse markieren.'
      : localOnly ? 'Nur in der Bridge übernehmen' : 'Standardadresse prüfen und festlegen');
    return `<button type="button" class="address-role-check" role="checkbox"
      aria-label="${label}" aria-checked="${checked ? 'true' : mixed ? 'mixed' : 'false'}" title="${esc(title)}"
      data-role="${role}" data-local-only="${localOnly}" data-staged="${Boolean(staged)}" ${!staged && (checked || reason) ? 'disabled' : ''}
      onclick="stageAddressRole(this)"><span aria-hidden="true">${checked ? '✓' : mixed ? '−' : ''}</span>${role === 'shipping' ? 'Lieferung' : 'Rechnung'}</button>`;
  };
  const shipping = checkbox('shipping', 'Standardlieferanschrift', 'isShipping');
  const billing = checkbox('billing', 'Standardrechnungsanschrift', 'isBilling');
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
    const key = addressCopyKey(action, source === 'microtech' ? address.microtechAddressNumber : address.id,
      address.contacts?.[0]?.microtechContactNumber);
    const staged = Boolean(mergeDrafts.get(nr)?.copies[key]);
    const label = staged ? 'Kopieren vorgemerkt – zurücknehmen' : [person, address.street, 'Nach ' + target + ' kopieren', disabledReason].filter(Boolean).join(' · ');
    return `<button type="button" class="comparison-address-copy${left ? ' comparison-address-copy-left' : ''}"
      data-transfer="${action}" aria-pressed="${staged}" aria-label="${esc(label)}" title="${esc(label)}"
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
  return `<dl class="merge-identifiers merge-address-identifiers sw-address-id"><div class="merge-identifier">
    <dt>SW6-Adress-ID</dt><dd>${readonlyShopwareId('SW6-Adress-ID', address.id)}</dd></div></dl>`;
}

function comparisonAddressCard(nr, sysKey, address) {
  const groupId = `addr-group-${nr}-${sysKey}`;
  const choiceId = isContactPreview() ? '' : addressChoiceId(sysKey, address);
  const choiceLabel = `Adresse ${choiceId} in ${sysKey === 'django' ? 'GC-Bridge' : 'SW6'} zum Löschen markieren`;
  const markedForDeletion = choiceId !== '' && addressSelection(nr, sysKey).has(choiceId);
  const checkbox = choiceId !== ''
    ? `<input type="checkbox" value="${esc(choiceId)}" class="rounded mt-0.5 addr-cb-${groupId}"
        aria-label="${esc(choiceLabel)}" title="${esc(choiceLabel)}"
        onchange="toggleAddr(this, '${esc(nr)}', '${sysKey}')"
        ${markedForDeletion ? 'checked' : ''} style="flex-shrink:0">`
    : '';
  const mappings = sysKey === 'shopware'
    ? shopwareAddressTools(address)
    : sysKey === 'django'
      ? `<dl class="merge-identifiers merge-address-identifiers">${editableShopwareMapping('SW6-Adress-ID', address.apiId, 'update_shopware_address_id', 'address_id', address.id, nr)}${editableMicrotechMapping(address)}</dl>`
      : '';
  const footer = sysKey === 'microtech' ? defaultContactList(nr, address)
    : `<div class="contact-footer">${mappings}${sysKey === 'django' ? bridgeSaveButton(nr, address.id) : ''}</div>`;
  return `<article class="comparison-address-card ${contactCardClass(address)}${sysKey==='django' && mergeDrafts.get(nr)?.links[address.id] ? ' merge-edited' : ''}" data-system="${esc(sysKey)}"
      data-street="${esc(address.street || '')}" data-address-id="${esc(sysKey === 'microtech' ? address.microtechAddressNumber : address.id)}"
      data-contact-id="${esc(address.contacts?.[0]?.microtechContactNumber ?? '')}" data-erp-nr="${esc(nr)}">
    ${markedForDeletion ? `<div class="address-delete-notice" role="status">
      <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true">
        <circle cx="12" cy="12" r="9.5"/><path d="M5.3 5.3 18.7 18.7"/>
      </svg>Adresse soll gelöscht werden
    </div>` : ''}
    ${addressTransferArrows(nr, sysKey, address)}${contactNotice(address)}
    <div class="contact-content min-w-0">
      ${contactRoleBadges(address)}
      ${contactDetails(address, checkbox, sysKey)}
      ${footer}
    </div>
  </article>`;
}

function missingMicrotechLink(local, postals) {
  const {microtechAddressNumber:ans, microtechContactNumber:asp} = local;
  if (ans === '') return 'AnsNr fehlt in der Bridge.';
  if (!postals.some(a => String(a.ans_nr) === String(ans))) return `AnsNr ${ans} fehlt in Büro+.`;
  if (asp === '') return `AnspNr fehlt für AnsNr ${ans}.`;
  return `AnspNr ${asp} fehlt bei AnsNr ${ans} in Büro+.`;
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
  // Zero is a valid number for both parts of the Microtech key.
  const pairKey = (ans, asp) => JSON.stringify([String(ans), String(asp)]);
  const localsByPair = new Map();
  for (const local of django) {
    if (local.microtechAddressNumber === '') continue;
    const key = pairKey(local.microtechAddressNumber, local.microtechContactNumber);
    if (!localsByPair.has(key)) localsByPair.set(key, []);
    localsByPair.get(key).push(local);
  }
  const usedShopware = new Set();
  const groups = [];
  const bridgeRoles = django.filter(address => contactRoles(address));
  const duplicateRole = field => [shopware, bridgeRoles, microtech].some(rows => rows.filter(row => row[field]).length > 1);
  const duplicateShipping = duplicateRole('isShipping');
  const duplicateBilling = duplicateRole('isBilling');
  bridgeRoles.forEach(address => { address.bridgeSelection = true; });

  const valueForPair = value => value === '' || value === null || value === undefined ? '' : String(value);
  const pairDetail = (ansNr, aspNr, suffix = '') =>
    `AnsNr ${valueForPair(ansNr) || '—'} · AnspNr ${valueForPair(aspNr) || '—'}${suffix}`;
  const shopwareById = new Map();
  shopware.forEach((address, index) => {
    const id = canonicalShopwareId(address.id);
    if (!id) return;
    if (!shopwareById.has(id)) shopwareById.set(id, []);
    shopwareById.get(id).push({address, index});
  });
  const shopwareFor = addresses => {
    const ids = new Set(addresses.map(address => canonicalShopwareId(address.apiId)).filter(Boolean));
    const matches = [];
    ids.forEach(id => (shopwareById.get(id) || []).forEach(entry => {
      if (usedShopware.has(entry.index)) return;
      matches.push(entry.address);
      usedShopware.add(entry.index);
    }));
    return matches;
  };
  function addGroup(label, detail, local, remote) {
    const sw = shopwareFor(local);
    if (local.length > 1) {
      const {microtechAddressNumber:ans, microtechContactNumber:asp} = local[0];
      const warning = asp === ''
        ? `AnsNr ${ans} wird mehrfach ohne AnspNr verwendet.`
        : `AnsNr ${ans} und AnspNr ${asp} werden mehrfach verwendet.`;
      if (remote) remote.contactWarning = warning;
      local.forEach(item => { item.contactWarning = warning; });
    }
    if (remote?.contactWarning) local.filter(item => item.bridgeSelection).forEach(item => {
      item.contactWarning = remote.contactWarning;
    });
    groups.push({label, detail, shopware: sw, django: local, microtech: remote ? [remote] : []});
    return sw;
  }

  for (const address of microtech) {
    const ansNr = address.microtechAddressNumber;
    const contacts = address.contacts;
    const defaults = contacts.filter(c => c.isDefault);
    const standard = defaults.length === 1 ? defaults[0] : null;
    const contactRequired = Boolean(contactRoles(address));
    // Keep postal-level validation and deletion protection, but display each
    // role only on its standard contact (or on a postal without contacts).
    const includePostal = !contacts.length || localsByPair.has(pairKey(ansNr, ''));
    for (const person of includePostal ? [...contacts, null] : contacts) {
      const aspNr = person?.microtechContactNumber ?? '';
      const key = pairKey(ansNr, aspNr);
      const local = localsByPair.get(key) || [];
      localsByPair.delete(key);
      const ownsRoles = !contacts.length || Boolean(person && person === standard);
      const remote = {
        ...address, contacts: person ? [person] : [], contactCount: contacts.length, contactOptions: contacts,
        isShipping: address.isShipping && ownsRoles, isBilling: address.isBilling && ownsRoles,
        suggestedLocal: suggestedByPostal.get(ansNr), contactRequired,
        defaultConflict: defaults.length > 1 || (contactRequired && contacts.length > 0 && !standard),
        contactName: [person?.title, person?.name].filter(Boolean).join(' '),
        shippingConflict: duplicateShipping || address.roleConflicts.includes('Lieferanschrift'),
        billingConflict: duplicateBilling || address.roleConflicts.includes('Rechnungsanschrift'),
      };
      if (address.roleConflicts.length) {
        remote.contactWarning = `Widersprüchliche Angaben zur ${address.roleConflicts.join(' und ')}.`;
      } else if ((remote.isBilling && duplicateBilling) || (remote.isShipping && duplicateShipping)) {
        const roles = [remote.isShipping && duplicateShipping && 'Lieferung',
          remote.isBilling && duplicateBilling && 'Rechnung'].filter(Boolean);
        remote.contactWarning = `Mehrere Standardadressen für ${roles.join(' und ')}.`;
      } else if (defaults.length > 1) {
        remote.contactWarning = `AnsNr ${ansNr} hat ${defaults.length} Standardansprechpartner.`;
      } else if (contactRequired && contacts.length && !standard) {
        remote.contactWarning = `Standardansprechpartner für AnsNr ${ansNr} fehlt.`;
      } else if (!person && contacts.length && local.some(item => item.bridgeSelection)) {
        remote.contactWarning = `Ansprechpartner für AnsNr ${ansNr} auswählen.`;
      } else if (standard && person !== standard && local.some(item => item.bridgeSelection)) {
        remote.contactWarning = `In Büro+ ist ${contactLabel(address, standard.microtechContactNumber, standard.name)} Standard.`;
      }
      const sw = addGroup(`Anschrift ${ansNr}`, pairDetail(ansNr, aspNr), local, remote);
      if (person?.name && contactLabel(address, aspNr, person.name) !== person.name) {
        [...local, ...sw].forEach(item => { item.contactSuffix = `(AnspNr ${aspNr})`; });
      }
    }
  }

  for (const address of django) {
    const ansNr = address.microtechAddressNumber;
    const aspNr = address.microtechContactNumber;
    const key = pairKey(ansNr, aspNr);
    const local = ansNr === '' ? [address] : localsByPair.get(key);
    if (!local) continue;
    localsByPair.delete(key);
    if (microtech.length) local.filter(item => item.bridgeSelection).forEach(item => {
      item.contactWarning = item.contactSuggestion
        ? 'Microtech-Zuordnung noch offen.' : missingMicrotechLink(address, sourceData[nr].microtech.addresses);
    });
    const detail = valueForPair(ansNr) || valueForPair(aspNr)
      ? pairDetail(ansNr, aspNr, ' · nicht in Microtech gefunden')
      : 'noch nicht zugeordnet';
    addGroup(`Adresse ${groups.length + 1}`, detail, local, null);
  }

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
  // Sort whole rows before pagination. A change of default must not move the contact.
  const number = value => valueForPair(value) === '' ? Number.MAX_SAFE_INTEGER : Number(value);
  const ans = group => number((group.microtech[0] ?? group.django[0])?.microtechAddressNumber);
  const asp = group => number(group.microtech[0]?.contacts[0]?.microtechContactNumber ?? group.django[0]?.microtechContactNumber);
  groups.sort((a, b) => ans(a) - ans(b) || asp(a) - asp(b));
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
    if (linkedIds.get(id) > 1) return `SW6-Adress-ID ${id.length > 8 ? '…' : ''}${id.slice(-8)} ist ${linkedIds.get(id)}-mal zugeordnet.`;

    return '';
  };
  for (const group of groups) {
    // Postal fields can differ until the next sync. The explicit SW6 address
    // ID determines the link, independently of street, postcode and city.
    const [sw] = group.shopware, [local] = group.django, [remote] = group.microtech;
    for (const item of group.django) {
      const id = canonicalShopwareId(item.apiId);
      const mapped = byId.get(id);
      const warning = idWarning(item, id, mapped);
      if (mapped && person(mapped) && person(item) && person(mapped) !== person(item)) {
        item.contactWarning ||= `In Shopware ist ${mapped.personName || mapped.contactName} zugeordnet.`;
      }
      if (warning) {
        item.idWarning = warning;
        if (group.django.length === 1) item.contactWarning = warning;
        if (mapped) mapped.contactWarning = warning;
      }
    }
    if (group.django.length !== 1) continue;
    if (remote && person(local) && person(remote) && person(local) !== person(remote)) {
      local.contactWarning ||= `In Büro+ ist ${remote.contactName} zugeordnet.`;
      remote.contactWarning ||= `In der Bridge ist ${local.contactName} zugeordnet.`;
    }
    const linkedShop = group.shopware.length === 1 ? sw : null;
    const differences = new Map();
    for (const [field, label] of [['isShipping', 'Lieferung'], ['isBilling', 'Rechnung']]) {
      const systems = [];
      if (linkedShop && linkedShop[field] !== local[field]) systems.push('Shopware');
      if (remote && remote[field] !== local[field]) systems.push('Büro+');
      if (!systems.length) continue;
      const text = local[field] ? `fehlt in ${systems.join(' und ')}.` : 'fehlt in der Bridge.';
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
    labelDetail: group.detail,
    labelStatus: controls + addressGroupShopwareIdStatus(group),
    labelClass: 'comparison-address-label' + match,
    cellClass: 'comparison-address-cell' + match,
  });
}

function renderContactGroups(nr, groups) {
  return groups.map(group => {
    const cells = SYSTEMS.map(({key}) => comparisonAddressCell(nr, key, group[key]));
    return contactComparisonRow(group, cells, defaultAddressControls(nr, group));
  }).join('');
}
