function editableCustomerNumberField(erpNr, sysKey, customer) {
  return `<div class="customer-number-field">
      <input type="text" value="${esc(customer.customerNr)}" aria-label="${esc(customer.customerNrLabel)}"
        autocomplete="off">
      <button type="button" data-erp-nr="${esc(erpNr)}" onclick="updateCustomerNumber(this.dataset.erpNr, '${sysKey}', this)">
        Speichern
      </button>
  </div>`;
}
function editableBridgeCustomerName(erpNr, raw, customer) {
  return `<div class="customer-number-field">
      <input type="text" value="${esc(customer.name)}" aria-label="Name GC-Bridge" autocomplete="off"
        data-erp-nr="${esc(erpNr)}" data-customer-id="${esc(raw.id)}">
      <button type="button" onclick="updateBridgeCustomerName(this)">Speichern</button>
  </div>`;
}
function identifierLabel(label, status = '') {
  return `${esc(label)}${status}`;
}
function identifierRows(entries) {
  return entries.map(([label, value, status = '']) => `<div class="merge-identifier"><dt>${identifierLabel(label, status)}</dt><dd>${esc(value ?? '—') || '—'}</dd></div>`).join('');
}
function canonicalShopwareId(value) {
  return String(value || '').trim().toLowerCase().replaceAll('-', '');
}
function suggestedShopwareId(nr, key, id) {
  const sources = searchData[nr];
  if (!sources?.shopware?.id) return '';
  if (key === 'customer_id') return canonicalShopwareId(sources.shopware.id);
  const local = sources.django?.addresses?.find(row => String(row.id) === String(id));
  if (!local) return '';
  const norm = value => String(value || '').trim().toLowerCase();
  const matches = (sources.shopware.addresses || []).filter(sw =>
    ['street','postal_code','city'].every(k => norm(local[k]) && norm(local[k]) === norm(sw[k === 'postal_code' ? 'zipcode' : k]))
    && norm(local.first_name) === norm(sw.firstName) && norm(local.last_name) === norm(sw.lastName)
    && (norm(local.last_name) || norm(local.first_name) || (norm(local.company) && norm(local.company) === norm(sw.company))));
  return matches.length === 1 ? canonicalShopwareId(matches[0].id) : '';
}

function editableShopwareMapping(label, value, action, idKey, idValue, erpNr, status = '') {
  const suggested = suggestedShopwareId(erpNr, idKey, idValue);
  const current = canonicalShopwareId(value);
  const isCustomer = idKey === 'customer_id';
  const sw = searchData[erpNr]?.shopware;
  const swapped = !!current && (isCustomer ? sw?.addresses?.some(addr => canonicalShopwareId(addr.id) === current)
    : canonicalShopwareId(sw?.id) === current);
  const warning = !swapped ? '' : isCustomer ? '⚠ Adress-ID im Kundenstamm.' : '⚠ Kunden-ID im Adressfeld.';
  const state = swapped || (suggested && current && current !== suggested) ? ' id-mismatch'
    : current && current === suggested ? ' id-match' : '';
  return `<div class="merge-identifier"><dt>${identifierLabel(label, status)}</dt><dd><div class="customer-number-field shopware-id-field${state}">
      <textarea rows="2" aria-label="${esc(label)}" autocomplete="off" spellcheck="false"
        data-erp-nr="${esc(erpNr)}" data-id-key="${esc(idKey)}" data-id-value="${esc(idValue)}"
        data-suggested="${esc(suggested)}" oninput="checkShopwareId(this)" aria-invalid="${Boolean(swapped)}">${esc(value)}</textarea>
      <button type="button" onclick="updateShopwareMapping(this, '${esc(action)}')" ${swapped ? 'disabled' : ''}>Speichern</button>
      <span class="identifier-warning" role="alert">${esc(warning)}</span>
  </div></dd></div>`;
}
function editableMicrotechMapping(address) {
  return `<div class="merge-identifier"><dt>microtech</dt><dd><div class="microtech-number-field"
      data-address-id="${esc(address.id)}" oninput="markPendingMapping(event.target)"
      onkeydown="if(event.key==='Enter'){event.preventDefault();this.querySelector('button').click()}">
      <div class="microtech-pair-title">Microtech-Zuordnung</div>
      <label>AnsNr<input type="number" min="0" value="${esc(address.microtechAddressNumber)}" aria-label="microtech AnsNr" autocomplete="off"></label>
      <label>AnspNr<input type="number" min="0" value="${esc(address.microtechContactNumber)}" aria-label="microtech AnspNr" autocomplete="off"></label>
      <button type="button" onclick="updateMicrotechAddressMapping(this)">Zuordnung prüfen</button>
  </div></dd></div>`;
}
function shopwareCustomerMapping(nr, raw, status = '') {
  const target = searchData[nr]?.django;
  const transfer = target?.id
    ? `<button type="button" data-erp-nr="${esc(nr)}" onclick="adoptShopwareCustomerId(this.dataset.erpNr, this)">Zu GC-Bridge übernehmen</button>`
    : '';
  return `<div class="merge-identifier"><dt>${identifierLabel('SW6-Kunden-ID', status)}</dt><dd><div class="customer-number-field shopware-id-field">
      <span class="shopware-id-value">${esc(raw.id || '—')}</span>${transfer}
  </div></dd></div>`;
}
function customerIdentifiers(nr, sysKey, raw, customer, { customerNumberStatus = '', shopwareCustomerIdStatus = '' } = {}) {
  const number = sysKey === 'microtech' ? esc(customer.customerNr) || '—' : editableCustomerNumberField(nr, sysKey, customer);
  const ids = sysKey === 'django'
    ? editableShopwareMapping('SW6-Kunden-ID', raw.api_id || '', 'update_shopware_id', 'customer_id', raw.id, nr, shopwareCustomerIdStatus)
    : sysKey === 'shopware' ? shopwareCustomerMapping(nr, raw, shopwareCustomerIdStatus) : [];
  const deleteDjango = sysKey === 'django'
    ? `<div class="mt-2 flex justify-end"><button type="button" onclick="deleteDjangoCustomer('${esc(nr)}', this)"
        class="inline-flex items-center gap-1 text-xs text-red-600 hover:text-red-700 dark:text-red-400 dark:hover:text-red-300">
        <span class="material-symbols-outlined" style="font-size:14px">delete</span>GC-Bridge-Kunde löschen
      </button></div>`
    : '';
  return `<dl class="merge-identifiers merge-customer-identifiers" aria-label="Kennungen ${esc(sysKey === 'django' ? 'GC-Bridge' : sysKey)}">
    <div class="merge-identifier"><dt>${identifierLabel(customer.customerNrLabel, customerNumberStatus)}</dt><dd>${number}</dd></div>${Array.isArray(ids) ? identifierRows(ids) : ids}</dl>${deleteDjango}`;
}
