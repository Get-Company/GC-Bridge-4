/* One review dialog for the manual controls in both merge views. */
function reviewAssignment({title, note, scope, choices, selected, explain, warning = true}) {
  const dialog = document.getElementById('assignment-review');
  if (dialog.open) return Promise.resolve(null);
  const buttons = dialog.querySelector('.review-options');
  const submit = dialog.querySelector('[type=submit]');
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
    chosen = choices[buttons.querySelector('input:checked')?.value] || null;
    const result = chosen ? explain(chosen) : {};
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
    (buttons.querySelector('input:checked') || buttons.querySelector('input'))?.focus();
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

function checkShopwareId(input) {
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
  input.setCustomValidity(error);
  input.setAttribute('aria-invalid', String(Boolean(error)));
  wrapper.querySelector('button').disabled = !!error;
  wrapper.querySelector('.identifier-warning').textContent = error ? '⚠ ' + error : '';
  wrapper.classList.toggle('id-match', !!id && !error && id === input.dataset.suggested);
  wrapper.classList.toggle('id-mismatch', !!id && !!input.dataset.suggested && id !== input.dataset.suggested);
  markPendingMapping(input);
  return !error;
}

function shopwareIdChoice(id, address, recommended) {
  const rows = Object.values(searchData).map(row => row.shopware).filter(Boolean);
  const candidates = address ? rows.flatMap(sw => sw.addresses || []) : rows;
  const target = candidates.find(row => canonicalShopwareId(row.id) === id);
  const person = [target?.firstName, target?.lastName].filter(Boolean).join(' ');
  const name = address ? [person, target?.street, target?.city].filter(Boolean).join(' · ')
    : [target?.company || person, target?.customerNumber].filter(Boolean).join(' · ');
  return {
    id, name:name || (id ? 'Eingegebene ID' : 'Zuordnung lösen'),
    detail:id, tag:recommended ? 'SW6 · Empfohlen' : 'Deine Auswahl',
  };
}

async function confirmShopwareId(erpNr, button, address, idValue, input, suggested) {
  const local = searchData[erpNr]?.django;
  const target = address ? local?.addresses?.find(a => String(a.id) === String(idValue)) : local;
  if (!target || !idValue) return alert('Bridge-Datensatz fehlt. Bitte neu suchen.');
  const current = canonicalShopwareId(target.api_id);
  if (current === input) return;
  const propose = input && suggested && suggested !== input;
  const choices = [shopwareIdChoice(input, address, suggested === input && !!input)];
  if (propose) choices.unshift(shopwareIdChoice(suggested, address, true));
  const choice = await reviewAssignment({
    title:address ? 'SW6-Adress-ID prüfen' : 'SW6-Kunden-ID prüfen',
    note:'Bisher in der Bridge · ' + (current || 'Nicht zugeordnet'),
    scope:address ? 'Adresse · ' + localAddressLabel(target) : 'Kundenstamm · ' + erpNr,
    choices, selected:0, warning:!!propose || !input,
    explain:item => ({label:!item.id ? 'Zuordnung lösen' : item.id === current ? 'ID beibehalten' : 'ID übernehmen'}),
  });
  if (!choice || choice.id === current) return renderRowCells(erpNr);
  const idle = button.innerHTML;
  button.disabled = true;
  button.innerHTML = spinner();
  try {
    await postMergeAssignment('update-ids', {
      action:address ? 'update_shopware_address_id' : 'update_shopware_id',
      [address ? 'address_id' : 'customer_id']:Number(idValue), value:choice.id,
    });
    await refetchRow(erpNr, erpNr);
    renderMergeSection();
  } catch (error) {
    alert(error.message);
    renderRowCells(erpNr);
  } finally { button.disabled = false; button.innerHTML = idle; }
}

async function updateShopwareMapping(button, action) {
  const input = button.closest('.shopware-id-field').querySelector('textarea');
  if (!checkShopwareId(input)) return;
  return confirmShopwareId(input.dataset.erpNr, button, action === 'update_shopware_address_id',
    input.dataset.idValue, canonicalShopwareId(input.value), input.dataset.suggested);
}

async function adoptShopwareCustomerId(erpNr, button) {
  const sw = canonicalShopwareId(searchData[erpNr]?.shopware?.id);
  if (!sw) return alert('SW6-Kunden-ID fehlt.');
  return confirmShopwareId(erpNr, button, false, searchData[erpNr]?.django?.id, sw, sw);
}

function assignmentName(person) {
  return [person?.first_name,person?.last_name].map(v=>String(v || '').trim());
}

function currentRoleAddresses(local, addresses) {
  const result = {};
  for (const key of ['is_shipping','is_invoice']) {
    if (!local[key]) continue;
    result[key] = addresses.filter(a => a[key]).map(a => [
      Number(a.ans_nr),
      (a.contacts || []).filter(p => p.is_default === true).map(p=>Number(p.asp_nr)).sort((a,b)=>a-b),
    ]).sort((a,b)=>a[0]-b[0]);
  }
  return result;
}

function microtechReviewOptions(postal, local, aspNr, role, addresses = [postal], suggestedPerson = null) {
  const contacts = postal.contacts || [];
  const wanted = contacts.find(p => String(p.asp_nr) === String(aspNr)) || suggestedPerson;
  const relevant = !role && (local.is_shipping || local.is_invoice)
    ? addresses.filter(a => local.is_shipping && a.is_shipping || local.is_invoice && a.is_invoice) : [postal];
  const current = relevant.flatMap(a => (a.contacts || []).filter(p=>p.is_default === true));
  const owners = new Map(addresses.flatMap(a => (a.contacts || []).map(p=>[p,a])));
  const candidates = wanted ? [wanted] : contacts.length ? contacts : [null];
  const options = [...new Set([...current, ...candidates])];
  const single = current.length === 1;
  const mismatch = !single || current[0] !== wanted;
  const active = local.is_shipping || local.is_invoice ? local : postal;
  const roles = role ? [role === 'billing' ? 'Rechnung' : 'Lieferung'] :
    [active.is_shipping && 'Lieferung',active.is_invoice && 'Rechnung'].filter(Boolean);
  const choices = options.map(person => {
    const owner = owners.get(person) || postal;
    const address = [owner.street, [owner.postal_code,owner.city].filter(Boolean).join(' ')].filter(Boolean).join(', ');
    return {
      person, owner, name:person ? assignmentName(person).join(' ').trim() || 'Ohne Namen' : 'Anschrift ohne Ansprechpartner',
      detail:'AnsNr ' + owner.ans_nr + (person ? ' · AnspNr ' + person.asp_nr : '') + '\n' + address,
      tag:current.includes(person) ? single ? 'microtech-Std. · Empfohlen' :
        person === wanted ? 'Std. · Deine Auswahl' : 'microtech-Std.' : person && person === suggestedPerson ? (current.length ? 'Passender Name' : 'Passender Name · Empfohlen') : person && person === wanted ? 'Deine Auswahl' : '',
    };
  });
  return {
    title:(!contacts.length && !current.length) || !mismatch ? 'Zuordnung bestätigen' : !current.length ? 'Standard festlegen' :
      single ? 'Abweichender Ansprechpartner' : 'Mehrere Standards',
    scope:!contacts.length ? 'Anschrift' : roles.length ? 'Standard für ' + roles.join(' und ') : 'Standard dieser Anschrift',
    note:role ? (role === 'billing' ? 'Rechnungsadresse' : 'Lieferadresse') + ' in SW6, Bridge und microtech setzen.' :
      contacts.length && !current.length ? 'Kein Standard in microtech.' : '',
    choices, warning:contacts.length > 0 && mismatch,
    selected:single ? options.indexOf(current[0]) : current.length || (!wanted && contacts.length) ? -1 : 0,
    explain:({person,name,owner}) => {
      const before = owner.contacts.filter(p=>p.is_default);
      const setsDefault = person && (before.length !== 1 || person !== before[0]);
      const adopt = person && assignmentName(person).some(Boolean)
        && assignmentName(local).join(' ').toLowerCase() !== assignmentName(person).join(' ').toLowerCase();
      const effect = [];
      if (!role && (local.is_shipping && !owner.is_shipping || local.is_invoice && !owner.is_invoice)) {
        effect.push('Anschrift ' + owner.ans_nr + ' wird Standard für ' + roles.join(' und ') + '.');
      }
      if (setsDefault && before.length) effect.push('Bisherige Standards an Anschrift ' + owner.ans_nr + ' werden abgewählt.');
      if (adopt) effect.push('Die Bridge übernimmt Name und Kontaktdaten von ' + name + '.');
      return {impact:effect.join(' '), label:setsDefault ? name + ' als Std. setzen' : 'Zuordnung bestätigen'};
    },
  };
}

async function confirmMicrotechMapping(control, addressId, ansNr, aspNr, role = '') {
  const nr = control.closest('[data-erp-nr]')?.dataset.erpNr || Object.keys(searchData).find(key =>
    searchData[key].django?.addresses?.some(a => String(a.id) === String(addressId)));
  const local = searchData[nr]?.django?.addresses?.find(a=>String(a.id)===String(addressId));
  const mt = searchData[nr]?.microtech;
  const target = mt?.addresses?.find(a=>String(a.ans_nr)===String(ansNr));
  if (!local || !target || !Array.isArray(target.contacts) || String(mt.erp_nr)!==String(nr)) {
    alert('microtech-Anschrift fehlt. AnsNr prüfen oder neu suchen.');
    if (nr) renderRowCells(nr);
    return;
  }
  if (aspNr !== '' && !target.contacts.some(p=>String(p.asp_nr)===String(aspNr))) {
    alert('Diese AnspNr gehört nicht zur gewählten Anschrift.');
    renderRowCells(nr);
    return;
  }
  const suggestion = singleContactSuggestion(nr, local, ansNr);
  const suggestedPerson = suggestion && (aspNr === '' || String(suggestion.person.asp_nr) === String(aspNr))
    ? suggestion.person : null;
  const choice = await reviewAssignment(microtechReviewOptions(target, local, aspNr, role, mt.addresses, suggestedPerson));
  if (!choice) return renderRowCells(nr);
  const {person,owner:postal} = choice;
  const confirmation = {
    confirmed:true, erp_nr:String(nr), previous:{ans_nr:local.erp_ans_nr ?? null,asp_nr:local.erp_asp_nr ?? null},
    defaults:postal.contacts.filter(p=>p.is_default).map(p=>Number(p.asp_nr)).sort((a,b)=>a-b),
    postal:[postal.street,postal.postal_code,postal.city].map(v=>String(v || '').trim()),
    person:assignmentName(person), bridge_person:assignmentName(local), adopt_person:!!person,
    role_addresses:currentRoleAddresses(local,mt.addresses),
  };
  const idle=control.innerHTML;
  control.disabled=true;
  if (control.tagName==='BUTTON') control.innerHTML=spinner();
  try {
    await postMergeAssignment(role?'set-address-default':'update-ids',{
      ...(role ? {role,erp_nr:String(nr),django_address_id:Number(addressId)} :
        {action:'update_microtech_address_mapping',address_id:Number(addressId)}),
      ans_nr:Number(postal.ans_nr),asp_nr:person ? Number(person.asp_nr) : null,confirmation,
    });
  } catch (error) {
    alert(error.message);
  } finally {
    control.disabled=false;
    if (control.tagName==='BUTTON') control.innerHTML=idle;
    await refetchRow(nr,nr,{reloadShopware:!!role});
  }
}

async function updateMicrotechAddressMapping(button) {
  const field = button.closest('.microtech-number-field');
  const [ans, asp] = field.querySelectorAll('input');
  if (!ans.value || !ans.checkValidity() || !asp.checkValidity()) return alert('Bitte AnsNr und AnspNr prüfen.');
  return confirmMicrotechMapping(button, field.dataset.addressId, ans.value, asp.value);
}

async function assignMicrotechMapping(select) {
  if (select.value) return confirmMicrotechMapping(select, select.value, select.dataset.ansNr, select.dataset.aspNr);
}

function chooseStandardContact(button) {
  const {addressId, ansNr, aspNr} = button.dataset;
  return confirmMicrotechMapping(button, addressId, ansNr, aspNr);
}

async function setSynchronizedAddressDefault(erpNr, djangoAddressId, role, button) {
  if (button.dataset.defaultCurrent === 'true') return;
  const local = searchData[erpNr]?.django?.addresses?.find(a=>String(a.id)===String(djangoAddressId));
  if (local) return confirmMicrotechMapping(button, djangoAddressId, local.erp_ans_nr, local.erp_asp_nr ?? '', role);
}
