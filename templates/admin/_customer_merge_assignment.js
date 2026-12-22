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
  if (!await confirmAddressCopy(button, source, target)) return;
  const name = card.querySelector('.contact-person strong')?.textContent.trim();
  const status = document.getElementById('address-transfer-status');
  const idle = button.innerHTML;
  button.disabled = true;
  button.innerHTML = spinner();
  status.textContent = '';
  try {
    await postMergeAssignment(endpoint, body);
    status.textContent = (name || 'Adresse') + ' nach ' + target + ' kopiert.';
  } catch (error) {
    alert(error.message);
  } finally {
    button.disabled = false;
    button.innerHTML = idle;
    await refetchRow(erpNr, erpNr, {reloadShopware:action === 'to-shopware'});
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
      if (source && !source.value.trim()) input.dataset.moveFrom = String(other.id);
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
  if (current === input) {
    if (address && input) {
      button.closest('.shopware-id-field').querySelector('.identifier-status').textContent = 'SW6-Adress-ID bereits gespeichert.';
    }
    return;
  }
  const propose = !address && input && suggested && suggested !== input;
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
      ...(address ? {previous_id:target.api_id || ''} : {}),
    });
    await refetchRow(erpNr, erpNr);
    renderMergeSection();
  } catch (error) {
    const warning = button.closest('.shopware-id-field')?.querySelector('.identifier-warning');
    if (warning) warning.textContent = error.message;
    else alert(error.message);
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

function microtechReviewOptions(postal, local, aspNr, role, addresses = [postal], suggestedPerson = null, direct = false) {
  const contacts = postal.contacts || [];
  const wanted = contacts.find(p => String(p.asp_nr) === String(aspNr)) || suggestedPerson;
  const relevant = !role && (local.is_shipping || local.is_invoice)
    ? addresses.filter(a => local.is_shipping && a.is_shipping || local.is_invoice && a.is_invoice) : [postal];
  direct = Boolean(direct && wanted);
  const required = Boolean(direct || role || local.is_shipping || local.is_invoice || postal.is_shipping || postal.is_invoice);
  const current = required ? relevant.flatMap(a => (a.contacts || []).filter(p=>p.is_default === true)) : [];
  const owners = new Map(addresses.flatMap(a => (a.contacts || []).map(p=>[p,a])));
  const candidates = wanted ? [wanted] : contacts.length ? contacts : [null];
  const options = direct && wanted ? [wanted] : [...new Set([...current, ...candidates])];
  if (!required && contacts.length && aspNr === '') options.push(null);
  const single = current.length === 1;
  const mismatch = required && (!single || current[0] !== wanted);
  const active = local.is_shipping || local.is_invoice ? local : postal;
  const roles = role ? [role === 'billing' ? 'Rechnung' : 'Lieferung'] :
    [active.is_shipping && 'Lieferung',active.is_invoice && 'Rechnung'].filter(Boolean);
  const choices = options.map(person => {
    const owner = owners.get(person) || postal;
    const address = [owner.street, [owner.postal_code,owner.city].filter(Boolean).join(' ')].filter(Boolean).join(', ');
    return {
      person, owner, name:person ? assignmentName(person).join(' ').trim() || 'Ohne Namen' : 'Nur die Anschrift zuordnen',
      detail:'AnsNr ' + owner.ans_nr + (person ? ' · AnspNr ' + person.asp_nr : '') + '\n' + address,
      tag:current.includes(person) ? single ? 'microtech-Std. · Empfohlen' :
        person === wanted ? 'Std. · Deine Auswahl' : 'microtech-Std.' : person && person === suggestedPerson ? (current.length ? 'Passender Name' : 'Passender Name · Empfohlen') : person && person === wanted ? 'Deine Auswahl' : '',
    };
  });
  return {
    title:direct ? 'Ansprechpartner übernehmen' : role ? (role === 'billing' ? 'Rechnungsadresse' : 'Lieferadresse') + ' festlegen' :
      (!contacts.length && !current.length) || !mismatch ? 'Zuordnung bestätigen' : !current.length ? 'Standardkontakt festlegen' :
      single ? 'Abweichender Ansprechpartner' : 'Mehrere Standards',
    scope:!contacts.length ? 'Anschrift' : roles.length ? 'Standard für ' + roles.join(' und ') : 'Zuordnung zur Bridge',
    note:direct ? 'Die Bridge übernimmt für ' + localAddressLabel(local) + ' die AnsNr ' + postal.ans_nr + ' und AnspNr ' + wanted.asp_nr
      + '. Diese Person ist danach Standard dieser Microtech-Anschrift.' :
      role ? (role === 'billing' ? 'Rechnungsadresse' : 'Lieferadresse') + ' in SW6, Bridge und microtech setzen.' :
      !required && contacts.length ? 'Der Standardansprechpartner in Microtech bleibt unverändert.' :
      contacts.length && !current.length ? 'Kein Standard in microtech.' : '',
    choices, warning:contacts.length > 0 && mismatch,
    selected:direct ? 0 : single ? options.indexOf(current[0]) : current.length || (!wanted && contacts.length) ? -1 : 0,
    explain:({person,name,owner}) => {
      const before = owner.contacts.filter(p=>p.is_default);
      const setsDefault = required && person && (before.length !== 1 || person !== before[0]);
      const adopt = person && assignmentName(person).some(Boolean)
        && assignmentName(local).join(' ').toLowerCase() !== assignmentName(person).join(' ').toLowerCase();
      const effect = [];
      if (!role && (local.is_shipping && !owner.is_shipping || local.is_invoice && !owner.is_invoice)) {
        effect.push('Anschrift ' + owner.ans_nr + ' wird Standard für ' + roles.join(' und ') + '.');
      }
      if (setsDefault && before.length) effect.push('Bisherige Standards an Anschrift ' + owner.ans_nr + ' werden abgewählt.');
      if (adopt) effect.push('Die Bridge übernimmt Name und Kontaktdaten von ' + name + '.');
      const label = direct ? 'Übernehmen' : role ? (role === 'billing' ? 'Rechnungsadresse' : 'Lieferadresse') + ' festlegen'
        : setsDefault ? name + ' als Standardkontakt wählen' : 'Zuordnung bestätigen';
      return {impact:effect.join(' '), label};
    },
  };
}

async function confirmMicrotechMapping(control, addressId, ansNr, aspNr, role = '', direct = false) {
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
  const review = microtechReviewOptions(target, local, aspNr, role, mt.addresses, suggestedPerson, direct);
  if (role) {
    const otherField = role === 'billing' ? 'is_shipping' : 'is_invoice';
    const other = searchData[nr].shopware?.addresses?.find(a => a[otherField]);
    if (other?.id && canonicalShopwareId(other.id) === canonicalShopwareId(local.api_id)) {
      review.note = 'Damit gilt diese Adresse für Lieferung und Rechnung in Shopware, Bridge und Microtech.';
    }
  }
  const choice = await reviewAssignment(review);
  if (!choice) return renderRowCells(nr);
  const {person,owner:postal} = choice;
  const confirmation = {
    set_standard_contact:direct && !!person,
    standard_postal:Boolean(postal.is_shipping || postal.is_invoice),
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

async function saveAddressLinks(button) {
  if (isContactPreview() || button.disabled) return;
  const card = button.closest('.comparison-address-card');
  const matrix = card.closest('.comparison-matrix');
  const {erpNr:nr, addressId} = card.dataset;
  const local = searchData[nr].django.addresses.find(a => String(a.id) === addressId);
  const input = card.querySelector('textarea');
  const [ans, asp] = card.querySelectorAll('.microtech-number-field input');
  if (!checkShopwareId(input) || !ans.reportValidity() || !asp.reportValidity()) return;
  const value = canonicalShopwareId(input.value);
  const numbers = {ans_nr:ans.value === '' ? null : Number(ans.value), asp_nr:asp.value === '' ? null : Number(asp.value)};
  const previous = {api_id:local.api_id || '', ans_nr:local.erp_ans_nr ?? null, asp_nr:local.erp_asp_nr ?? null};
  const status = card.querySelector('.identifier-status');
  const moveFrom = input.dataset.moveFrom;
  if (!value && (numbers.ans_nr === null || numbers.asp_nr === null)) {
    status.textContent = 'SW6-ID oder beide Microtech-Nummern angeben. Zum Verschieben die ID in der Zielzeile speichern.';
    return;
  }
  if ([...matrix.querySelectorAll('[data-pending]')].some(e =>
    !card.contains(e) && !(moveFrom && e.dataset.idKey === 'address_id' && e.dataset.idValue === moveFrom && !e.value.trim()))) {
    status.textContent = 'Bitte zuerst die Änderung in der anderen Zeile speichern oder zurücknehmen.';
    return;
  }
  const changedId = value !== canonicalShopwareId(previous.api_id);
  if (!changedId && numbers.ans_nr === previous.ans_nr && numbers.asp_nr === previous.asp_nr) {
    status.textContent = 'Zuordnung bereits gespeichert.';
    return;
  }
  const shared = numbers.ans_nr !== null && numbers.asp_nr !== null && searchData[nr].django.addresses.some(a =>
    a.id !== local.id && a.erp_ans_nr === numbers.ans_nr && a.erp_asp_nr === numbers.asp_nr);
  const note = [
    moveFrom ? 'Die ID wird von Bridge-Adresse ' + moveFrom + ' auf Adresse ' + addressId + ' verschoben.' : '',
    changedId ? 'SW6-ID · ' + (value || 'Zuordnung lösen') : '',
    changedId && previous.api_id ? 'Bisher · ' + previous.api_id : '',
    'AnsNr ' + (numbers.ans_nr ?? '—') + ' · AnspNr ' + (numbers.asp_nr ?? '—'),
    shared ? 'Diese Microtech-Zuordnung wird bereits verwendet. Nur bei gleicher Anschrift und gleichem Ansprechpartner gemeinsam nutzen.' : '',
    'Die Standards in Shopware und Microtech bleiben unverändert.',
  ].filter(Boolean).join('\n');
  if (!await reviewAssignment({title:'Zuordnung in der Bridge speichern?',note,confirmOnly:true})) return;
  button.disabled = true;
  try {
    await postMergeAssignment('update-ids', {action:'save_address_links',address_id:Number(addressId),
      value,numbers,previous,...(moveFrom ? {move_from:Number(moveFrom)} : {})});
    await refetchRow(nr,nr);
    renderMergeSection();
  } catch (error) {
    card.querySelector('.identifier-warning').textContent = error.message;
  } finally { button.disabled = false; }
}

async function updateMicrotechAddressMapping(input) {
  const field = input.closest('.microtech-number-field');
  return saveAddressLinks(field.querySelector('.save-address-links'));
}

async function chooseStandardContact(input) {
  input.checked = input.defaultChecked;
  if (input.disabled || isContactPreview()) return;
  const {erpNr:nr, ansNr, aspNr} = input.dataset;
  const mt = searchData[nr]?.microtech;
  const postal = mt?.addresses?.find(a => String(a.ans_nr) === ansNr);
  const contacts = postal?.contacts || [];
  const person = contacts.find(p => String(p.asp_nr) === aspNr);
  if (!person || String(mt.erp_nr) !== nr) return alert('Ansprechpartner nicht gefunden. Bitte erneut suchen.');
  const current = contacts.filter(p => p.is_default === true);
  const matrix = input.closest('.comparison-matrix');
  const edits = [...matrix.querySelectorAll('[data-pending]')];
  const pending = edits[0]?.closest('.microtech-number-field');
  if (edits.length && (!pending || edits.some(e => !pending.contains(e)) ||
      pending.querySelector('input').value !== ansNr)) {
    return alert('Bitte die andere Änderung zuerst speichern oder mit Escape verwerfen.');
  }
  const targets = bridgeContactTargets(nr, postal);
  const owners = targets.filter(a => a.is_shipping || a.is_invoice);
  const linked = targets.filter(a => String(a.erp_asp_nr ?? '') === aspNr);
  const target = pending ? searchData[nr].django.addresses.find(a => String(a.id) === pending.dataset.addressId)
    : targets.length === 1 ? targets[0] : owners.length === 1 ? owners[0]
    : linked.length === 1 && !owners.length ? linked[0] : null;
  const alreadyDefault = current.length === 1 && current[0] === person;
  const clear = alreadyDefault && !pending && !postal.is_shipping && !postal.is_invoice
    && (!targets.length || linked.some(a => String(a.erp_ans_nr ?? '') === ansNr));
  if (!clear && (pending || targets.length)) {
    if (!target || linked.some(a => a.id !== target.id)) {
      return alert('Mehrere Bridge-Adressen gehören zu dieser Anschrift. Bitte die Zuordnung in der Bridge-Spalte prüfen.');
    }
    const field = pending || [...matrix.querySelectorAll('.microtech-number-field')]
      .find(f => f.dataset.addressId === String(target.id));
    if (!field) return alert('Bitte die zugehörige Bridge-Adresse zuerst einblenden.');
    selectBridgeContact(field, ansNr, aspNr);
    return confirmMicrotechMapping(input, target.id, ansNr, aspNr, '', true);
  }
  if (alreadyDefault && !clear) return;
  const display = p => (assignmentName(p).join(' ').trim() || 'Ohne Namen') + ' · Nr. ' + p.asp_nr;
  const confirmation = {
    confirmed:true, erp_nr:nr, ans_nr:Number(ansNr), asp_nr:Number(aspNr),
    person:assignmentName(person), defaults:current.map(p=>Number(p.asp_nr)).sort((a,b)=>a-b),
    postal:[postal.street,postal.postal_code,postal.city].map(v=>String(v || '').trim()),
  };
  const choice = await reviewAssignment({
    title:clear ? 'Standardmarkierung entfernen' : 'Standardansprechpartner ändern', scope:'Anschrift ' + ansNr + ' · Kunde ' + nr,
    note:clear ? 'Der Ansprechpartner bleibt erhalten. Diese Anschrift hat danach keinen Standardkontakt.'
      : 'Nur der Standardkontakt dieser Microtech-Anschrift ändert sich.',
    choices:[{name:display(person),detail:confirmation.postal.filter(Boolean).join(' ')}],
    selected:0, warning:clear || current.length > 1,
    explain:()=>({label:clear ? 'Markierung entfernen' : 'Als Standard übernehmen', impact:clear ? '' : current.length
      ? 'Bisherige Auswahl · ' + current.map(display).join(', ') : 'Bisher ist kein Standard gesetzt.'}),
  });
  if (!choice) return;
  if (clear) confirmation.clear = true;
  const list = input.closest('.postal-contacts');
  list.setAttribute('aria-busy','true');
  list.querySelectorAll('input').forEach(box=>{ box.disabled = true; });
  try {
    await postMergeAssignment('update-ids', {action:'set_microtech_standard_contact', confirmation});
  } catch (error) {
    alert(error.message);
  } finally {
    await refetchRow(nr,nr);
  }
}

async function selectAddressRole(button) {
  if (button.disabled) return;
  const {erpNr:nr, addressId} = button.closest('.address-role-row').dataset;
  const {role, localOnly} = button.dataset;
  if (button.closest('.comparison-matrix')?.querySelector('[data-pending]')) {
    return alert('Bitte die geänderten Zuordnungen zuerst speichern oder zurücksetzen.');
  }
  const row = searchData[nr];
  const local = row?.django?.addresses?.find(a => String(a.id) === addressId);
  if (!local) return;
  if (localOnly !== 'true') return confirmMicrotechMapping(button, addressId, local.erp_ans_nr, local.erp_asp_nr ?? '', role);

  const field = role === 'shipping' ? 'is_shipping' : 'is_invoice';
  const label = role === 'shipping' ? 'Standardlieferanschrift' : 'Standardrechnungsanschrift';
  const old = row.django.addresses.filter(a => a[field]);
  const choice = await reviewAssignment({
    title:label + ' übernehmen', scope:'Kunde ' + nr, selected:0, warning:!!old.length,
    note:'Shopware und Microtech stimmen überein. Nur die Markierung in der Bridge wird geändert.',
    choices:[{name:localAddressLabel(local), detail:[local.street, local.postal_code, local.city].filter(Boolean).join(' ')}],
    explain:() => ({label:'In der Bridge übernehmen',
      impact:old.length ? 'Ersetzt die bisherige Auswahl für diese Rolle in der Bridge.' : ''}),
  });
  if (!choice) return;
  button.disabled = true;
  try {
    await postMergeAssignment('set-address-default', {
      role:'bridge', django_address_id:Number(addressId),
      confirmation:{confirmed:true, erp_nr:nr, customer_id:row.django.api_id, address_id:local.api_id,
        ans_nr:local.erp_ans_nr, asp_nr:local.erp_asp_nr ?? null, roles:[role],
        previous:{[field]:old.map(a=>a.id).sort((a,b)=>a-b)}},
    });
  } catch (error) {
    alert(error.message);
  } finally {
    await refetchRow(nr,nr,{reloadShopware:true});
  }
}
