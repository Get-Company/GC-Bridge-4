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
function normalizedContactText(value) {
  return String(value ?? '').normalize('NFC').trim().replace(/\s+/g, ' ').toLocaleLowerCase('de');
}

function singleContactSuggestion(nr, local, ansNr = local?.erp_ans_nr) {
  const sources = searchData[nr];
  const mt = sources?.microtech;
  if (!local || local.erp_asp_nr != null || String(mt?.erp_nr) !== String(nr)) return null;
  const hasNumber = ansNr != null && ansNr !== '';
  const matches = (mt.addresses || []).filter(postal => {
    if (hasNumber) return String(postal.ans_nr) === String(ansNr);
    return ['street', 'postal_code', 'city'].every(key => normalizedContactText(local[key])
      && normalizedContactText(local[key]) === normalizedContactText(postal[key]))
      && (!local.country_code || !postal.country_code || normalizedContactText(local.country_code) === normalizedContactText(postal.country_code));
  });
  if (matches.length !== 1) return null;
  const postal = matches[0];
  if (!Array.isArray(postal.contacts) || postal.contacts.length !== 1) return null;
  const person = postal.contacts[0];
  if (![postal.ans_nr, person?.asp_nr].every(n => Number.isSafeInteger(n) && n >= 0)) return null;
  if (!['first_name', 'last_name'].every(key => normalizedContactText(local[key])
    && normalizedContactText(local[key]) === normalizedContactText(person[key]))) return null;
  const claimed = sources.django.addresses.some(other => other.id !== local.id
    && other.erp_ans_nr === postal.ans_nr && other.erp_asp_nr === person.asp_nr);
  return claimed ? null : {postal, person};
}

function bridgeContactTargets(nr, postal) {
  const local = searchData[nr]?.django?.addresses || [];
  const linked = local.filter(a => String(a.erp_ans_nr ?? '') === String(postal.ans_nr));
  if (linked.length) return linked;
  return local.filter(a => a.erp_ans_nr == null &&
    ['street','postal_code','city'].every(key => normalizedContactText(a[key])
      && normalizedContactText(a[key]) === normalizedContactText(postal[key]))
    && (!a.country_code || !postal.country_code || normalizedContactText(a.country_code) === normalizedContactText(postal.country_code)));
}

// Only change the preview. Keep the saved snapshot for cancellation and validation.
function previewContactNumbers(field, selected = false) {
  const matrix = field.closest('.comparison-matrix');
  if (!matrix || isContactPreview()) return;
  const nr = field.closest('[data-erp-nr]').dataset.erpNr;
  const [ans, asp] = field.querySelectorAll('input');
  const pending = selected || field.querySelector('[data-pending]');
  const postal = searchData[nr]?.microtech?.addresses?.find(a => String(a.ans_nr) === ans.value);
  const person = postal?.contacts?.find(p => String(p.asp_nr) === asp.value);
  const hint = field.querySelector('.mapping-enter-hint');
  const valid = pending && person && ans.validity.valid && asp.validity.valid;
  const heading = field.closest('.comparison-address-card').querySelector('.contact-person');
  if (valid) heading.dataset.nextContact = assignmentName(person).join(' ').trim() || 'Ohne Namen';
  else delete heading.dataset.nextContact;
  hint.textContent = valid
    ? 'Enter zum Bestätigen · Esc zum Verwerfen'
    : pending && ans.value && !postal ? 'Anschrift nicht gefunden'
    : pending && asp.value && !person ? 'AnspNr passt nicht zur Anschrift'
    : 'Enter öffnet den Zuordnungsdialog';
  for (const list of matrix.querySelectorAll('.postal-contacts')) {
    const boxes = list.querySelectorAll('.postal-person-check');
    const first = boxes[0];
    if (!first || first.dataset.erpNr !== nr) continue;
    const preview = Boolean(valid && first.dataset.ansNr === ans.value);
    list.classList.toggle('is-preview', preview);
    const status = list.querySelector('.postal-heading small');
    status.textContent = preview ? 'Vorschau' : status.dataset.saved;
    for (const box of boxes) {
      box.checked = preview ? box.dataset.aspNr === asp.value : box.defaultChecked;
      box.closest('.postal-person').classList.toggle('is-default', box.checked);
      box.disabled = preview ? isRowLoading(nr) : box.dataset.locked === 'true';
    }
  }
}

function selectBridgeContact(field, ansNr, aspNr) {
  const [ans, asp] = field.querySelectorAll('input');
  const reset = ansNr === undefined;
  ans.value = reset ? ans.defaultValue : ansNr;
  asp.value = reset ? asp.defaultValue : aspNr;
  const note = field.querySelector('.contact-suggestion');
  note.hidden = !reset || !note.hasAttribute('data-suggested');
  markPendingMapping(ans);
  markPendingMapping(asp);
  previewContactNumbers(field, !reset);
}

function editMicrotechNumbers(input) {
  const field = input.closest('.microtech-number-field');
  const [ans, asp] = field.querySelectorAll('input');
  const note = field.querySelector('.contact-suggestion');
  if (input === ans && (!asp.value || !note.hidden)) {
    const nr = field.closest('[data-erp-nr]').dataset.erpNr;
    const local = searchData[nr]?.django?.addresses?.find(a => String(a.id) === field.dataset.addressId);
    const suggestion = ans.value ? singleContactSuggestion(nr, local, ans.value) : null;
    asp.value = suggestion?.person.asp_nr ?? '';
    note.hidden = !suggestion;
    markPendingMapping(asp);
  } else {
    note.hidden = true;
  }
  markPendingMapping(input);
  if (note.hasAttribute('data-suggested') && !field.querySelector('[data-pending]')) note.hidden = false;
  previewContactNumbers(field);
}

function editableMicrotechMapping(address) {
  const suggestion = address.contactSuggestion;
  return `<div class="merge-identifier"><dt>microtech</dt><dd><div class="microtech-number-field"
      data-address-id="${esc(address.id)}" oninput="editMicrotechNumbers(event.target)"
      onkeydown="if(event.key==='Enter'){event.preventDefault();updateMicrotechAddressMapping(event.target)}
        if(event.key==='Escape'){event.preventDefault();selectBridgeContact(this)}">
      <div class="microtech-pair-title">Microtech-Zuordnung</div>
      <label>AnsNr<input type="number" min="0" value="${esc(suggestion?.postal.ans_nr ?? address.microtechAddressNumber)}" aria-label="microtech AnsNr" autocomplete="off"></label>
      <label>AnspNr<input type="number" min="0" value="${esc(suggestion?.person.asp_nr ?? address.microtechContactNumber)}" aria-label="microtech AnspNr" autocomplete="off"></label>
      <small class="mapping-enter-hint" aria-live="polite">Enter öffnet den Zuordnungsdialog</small>
      <small class="contact-suggestion"${suggestion ? ' data-suggested' : ' hidden'}>Vorschlag · noch nicht gespeichert</small>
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
