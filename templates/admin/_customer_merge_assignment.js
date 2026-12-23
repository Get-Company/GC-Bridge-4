/* One review dialog for the manual controls in both merge views. */
function reviewAssignment({title, note, scope = '', choices = [], selected, explain, warning = true, confirmOnly = false}) {
  const dialog = document.getElementById('assignment-review');
  if (dialog.open) return Promise.resolve(null);
  const buttons = dialog.querySelector('.review-options');
  const submit = dialog.querySelector('[type=submit]');
  dialog.querySelector('fieldset').hidden = confirmOnly;
  dialog.querySelector('h2 span').hidden = confirmOnly;
  dialog.querySelector('h2 span').textContent = warning ? 'warning' : 'link';
  dialog.querySelector('#assignment-title').textContent = title;
  dialog.querySelector('#assignment-note').textContent = note;
  dialog.querySelector('legend').textContent = scope;
  buttons.innerHTML = choices.map((item, index) => `<label class="review-option">
    <input type="radio" name="choice" value="${index}" ${index === selected ? 'checked' : ''}>
    <span class="review-text"><strong>${esc(item.name)}
      ${item.tag ? `<span class="option-label">${esc(item.tag)}</span>` : ''}</strong>
      <small>${esc(item.detail)}</small></span></label>`).join('');
  let chosen = null;
  const refresh = () => {
    chosen = confirmOnly || choices[buttons.querySelector('input:checked')?.value] || null;
    const result = confirmOnly ? {label:'OK'} : chosen ? explain(chosen) : {};
    dialog.querySelector('#assignment-impact').textContent = result.impact || '';
    submit.textContent = result.label || 'Bestätigen';
    submit.disabled = !chosen;
  };
  return new Promise(resolve => {
    let confirmed = null;
    buttons.onchange = refresh;
    dialog.querySelector('form').onsubmit = event => {
      event.preventDefault();
      if (chosen) { confirmed = chosen; dialog.close(); }
    };
    dialog.addEventListener('close', () => {
      buttons.onchange = null;
      dialog.querySelector('form').onsubmit = null;
      resolve(confirmed);
    }, {once:true});
    refresh();
    dialog.showModal();
    (buttons.querySelector('input:checked') || buttons.querySelector('input') || dialog.querySelector('[type=button]')).focus();
  });
}

function showOrderAddressBackfillWarning(data) {
  const backfill = data?.order_address_backfill;
  if (!backfill) return;
  if (backfill.error) {
    alert('Adresse gespeichert. Bestelladressen konnten nicht automatisch abgeglichen werden. Bitte die Bestellliste prüfen.');
    return;
  }
  const pending = [...new Set([...(backfill.errors || []), ...(backfill.unresolved || [])])];
  if (pending.length) {
    alert('Adresse gespeichert. Die Bestelladressen für ' + pending.join(', ') +
      ' konnten nicht eindeutig abgeglichen werden. Bitte diese Bestellungen prüfen.');
  }
}

async function confirmAddressCopy(button, source, target) {
  if (button.disabled || isContactPreview()) return false;
  const card = button.closest('.comparison-address-card');
  const name = card.querySelector('.contact-person strong')?.textContent.trim();
  const note = [
    [name, card.dataset.street].filter(Boolean).join(' · '),
    target === 'Microtech' ? 'Die Postanschrift gilt dort für alle ihre Ansprechpartner.' : '',
  ].filter(Boolean).join('\n');
  const confirmed = await reviewAssignment({
    title: `Adresse wirklich von ${source} nach ${target} kopieren?`,
    note, confirmOnly: true,
  });
  return confirmed && button.isConnected && !button.disabled;
}

function addressCopyKey(action, addressId, contactId) {
  return action + ':' + addressId + (action === 'from-microtech' ? ':' + (contactId ?? '') : '');
}

async function transferMergeAddress(button) {
  const card = button.closest('[data-system][data-address-id]');
  const {erpNr, addressId, contactId} = card.dataset;
  const action = button.dataset.transfer;
  const routes = {
    'from-shopware': ['Shopware', 'GC-Bridge', 'adopt-shopware-address', {erp_nr:erpNr, shopware_customer_id:searchData[erpNr]?.shopware?.id, shopware_address_id:addressId}],
    'to-shopware': ['GC-Bridge', 'Shopware', 'adopt-django-address', {erp_nr:erpNr, django_address_id:Number(addressId)}],
    'from-microtech': ['Microtech', 'GC-Bridge', 'transfer-microtech-address', {direction:'import', erp_nr:erpNr, ans_nr:Number(addressId),
      asp_nr:contactId === '' ? null : Number(contactId)}],
    'to-microtech': ['GC-Bridge', 'Microtech', 'transfer-microtech-address', {direction:'export', erp_nr:erpNr, address_id:Number(addressId)}],
  };
  const [source, target, endpoint, body] = routes[action];
  const copies = customerDraft(erpNr).copies, key = addressCopyKey(action, addressId, contactId);
  if (copies[key]) delete copies[key];
  else if (await confirmAddressCopy(button, source, target)) copies[key] = {endpoint,body};
  else return;
  renderRowCells(erpNr);
}

async function postMergeAssignment(endpoint, payload) {
  const response = await fetch('/admin/customer-merge/api/' + endpoint + '/', {
    method:'POST', headers:{'Content-Type':'application/json','X-CSRFToken':CSRF}, body:JSON.stringify(payload),
  });
  const result = await response.json();
  if (!response.ok || result.error) throw new Error(result.error || 'Zuordnung konnte nicht gespeichert werden.');
  showOrderAddressBackfillWarning(result);
  return result;
}

// Comparison badges describe saved links only. Suspend them while a field
// is being edited, including on the opposite side of the comparison.
function markPendingMapping(input) {
  const matrix = input.closest('.comparison-matrix');
  if (!matrix) return;
  const unchanged = input.value.trim() === input.defaultValue.trim();
  input.toggleAttribute('data-pending', !unchanged);
  const customerPending = !!matrix.querySelector('[data-id-key="customer_id"][data-pending]');
  for (const badge of matrix.querySelectorAll('.merge-customer-identifiers .merge-identifier:has(.shopware-id-field) .comparison-identity-status')) {
    badge.hidden = customerPending;
  }
  for (const label of matrix.querySelectorAll(':scope > .comparison-address-label')) {
    const cells = [label];
    for (let cell = label.nextElementSibling; cell?.classList.contains('comparison-address-cell'); cell = cell.nextElementSibling) {
      cells.push(cell);
    }
    const badge = label.querySelector('.comparison-identity-status');
    if (badge) badge.hidden = cells.some(cell => cell.querySelector('[data-id-key="address_id"][data-pending]'));
    const pending = customerPending || cells.some(cell => cell.querySelector('[data-pending]'));
    for (const cell of cells) {
      if (pending) cell.classList.replace('contact-agreement', 'agreement-pending');
      else cell.classList.replace('agreement-pending', 'contact-agreement');
    }
  }
}

function checkShopwareId(input, refreshOthers = true) {
  const wrapper = input.closest('.shopware-id-field');
  const id = canonicalShopwareId(input.value);
  const address = input.dataset.idKey === 'address_id';
  const all = Object.values(searchData).map(row => row.shopware).filter(Boolean);
  let error = '';
  if (input.value.trim() && !/^(?:[\da-f]{32}|[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})$/i.test(input.value.trim())) {
    error = 'Ungültige SW6-ID.';
  } else if (id && address && all.some(sw => canonicalShopwareId(sw.id) === id)) {
    error = 'Kunden-ID im Adressfeld. Bitte Adress-ID wählen.';
  } else if (id && !address && all.some(sw => sw.addresses?.some(a => canonicalShopwareId(a.id) === id))) {
    error = 'Adress-ID im Kundenstamm. Bitte Kunden-ID wählen.';
  }
  delete input.dataset.moveFrom;
  if (address && id && !error) {
    const other = searchData[input.dataset.erpNr]?.django?.addresses?.find(a =>
      String(a.id) !== input.dataset.idValue && canonicalShopwareId(a.api_id) === id);
    if (other) {
      const where = [other.street, other.city].filter(Boolean).join(', ') || localAddressLabel(other);
      const source = input.closest('.comparison-matrix')?.querySelector('[data-id-key="address_id"][data-id-value="' + other.id + '"]');
      if (source && canonicalShopwareId(source.value) !== id) input.dataset.moveFrom = String(other.id);
      else error = 'SW6-ID bereits vergeben · ' + where + ' (Bridge-Adresse ' + other.id + '). Zum Verschieben zuerst dort die ID entfernen.';
    }
  }
  input.setCustomValidity(error);
  input.setAttribute('aria-invalid', String(Boolean(error)));
  const save = wrapper.querySelector('button') || input.closest('.comparison-address-card')?.querySelector('.save-address-links');
  if (save) save.disabled = !!error;
  wrapper.querySelector('.identifier-warning').textContent = error ? '⚠ ' + error : '';
  if (address) wrapper.querySelector('.identifier-status').textContent = input.dataset.moveFrom
    ? 'Die ID wird beim Speichern von Bridge-Adresse ' + input.dataset.moveFrom + ' hierher verschoben.' : '';
  const matches = address ? matchesShopwareAddressId(input.dataset.erpNr, id) : id && id === input.dataset.suggested;
  wrapper.classList.toggle('id-match', Boolean(!error && matches));
  wrapper.classList.toggle('id-mismatch', !!id && !!input.dataset.suggested && id !== input.dataset.suggested);
  markPendingMapping(input);
  if (address && refreshOthers) {
    const matrix = input.closest('.comparison-matrix');
    for (const other of matrix?.querySelectorAll('[data-id-key="address_id"][data-pending]') || []) {
      if (other !== input) checkShopwareId(other, false);
    }
  }
  return !error;
}

function assignmentName(person) {
  return [person?.first_name,person?.last_name].map(v=>String(v || '').trim());
}
