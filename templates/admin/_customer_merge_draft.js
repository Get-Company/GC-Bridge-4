// Unsaved changes belong to one result, independent of pagination and other customers.
const mergeDrafts = new Map();
const savingCustomers = new Map();

// Keep progress outside inert rows, which are replaced while the sources reload.
function showSaveProgress() {
  document.getElementById('merge-save-progress').innerHTML = Array.from(savingCustomers,
    ([nr,message]) => `<div>Kunde ${esc(nr)} · ${esc(message)}</div>`).join('');
}

function startCustomerSave(nr, selector, message) {
  savingCustomers.set(nr,message);
  showSaveProgress();
  const row = document.getElementById('row-' + nr);
  row.inert = true;
  row.setAttribute('aria-busy','true');
  for (const button of row.querySelectorAll(selector)) button.setAttribute('aria-busy','true');
}

async function finishCustomerSave(nr, newNr, refresh, options) {
  try {
    if (refresh) {
      clearCustomerDraft(nr);
      savingCustomers.delete(nr);
      savingCustomers.set(newNr,'Daten werden neu geladen …');
      showSaveProgress();
      await refetchRow(nr,newNr,options);
    }
  } finally {
    savingCustomers.delete(newNr);
    showSaveProgress();
    const row = document.getElementById('row-' + newNr);
    if (row) {
      row.inert = false;
      row.removeAttribute('aria-busy');
      renderRowCells(newNr);
    }
  }
}

function customerDraft(nr) {
  if (!mergeDrafts.has(nr)) mergeDrafts.set(nr, {links:{}, roles:{}, contacts:{}, account:{}, copies:{}});
  return mergeDrafts.get(nr);
}

function hasMergeEdits(nr) {
  const draft = mergeDrafts.get(nr);
  return Boolean(draft && Object.values(draft).some(part => Object.keys(part).length))
    || SYSTEMS.some(({key}) => selectedAddressIds.get(nr + ':' + key)?.size);
}

function saveAllButton(nr) {
  if (isContactPreview()) return '';
  return `<button type="button" class="merge-save-all" data-admin-loader="off" data-erp-nr="${esc(nr)}"
    onclick="saveCustomerDraft(this.dataset.erpNr)" ${!hasMergeEdits(nr) || isRowLoading(nr) || savingCustomers.has(nr) ? 'disabled' : ''}>Alles speichern</button>`;
}

function bridgeCardChanged(nr, key) {
  const draft = mergeDrafts.get(nr);
  if (!draft) return false;
  return key === 'account' ? Object.values(draft.account).some(edit => edit.system === 'django')
    : Boolean(draft.links[key]);
}

function bridgeSaveButton(nr, key) {
  if (isContactPreview()) return '';
  const disabled = !bridgeCardChanged(nr, key) || isRowLoading(nr) || savingCustomers.has(nr);
  const title = key === 'account' ? 'Nur die Bridge-Kontodaten speichern' : 'Nur SW6-Adress-ID, AnsNr und AnspNr dieser Karte speichern';
  return `<div class="bridge-card-save"><small role="status"></small>
    <button type="button" data-admin-loader="off" data-save-card="${esc(key)}" title="${title}"
      onclick="saveBridgeCard(this.closest('[data-erp-nr]').dataset.erpNr, this.dataset.saveCard)"
      ${disabled ? 'disabled' : ''}>${key === 'account' ? 'Konto speichern' : 'speichern'}</button></div>`;
}

function microtechSaveButton(nr, ans, asp) {
  const choice = mergeDrafts.get(nr)?.contacts[ans];
  const disabled = !choice || choice.asp_nr !== asp || isRowLoading(nr) || savingCustomers.has(nr);
  const title = 'Standardansprechpartner in Microtech und die zugehörige Bridge-Zuordnung speichern';
  return `<div class="bridge-card-save"><small role="status"></small>
    <button type="button" data-admin-loader="off" data-save-contact="${esc(ans)}-${esc(asp)}" title="${title}"
      onclick="saveMicrotechCard(this.closest('article').dataset)"
      ${disabled ? 'disabled' : ''}>speichern</button></div>`;
}

function linkValues(a) {
  return {api_id:a.api_id || '', ans_nr:a.erp_ans_nr ?? null, asp_nr:a.erp_asp_nr ?? null};
}

function setDraftLink(nr, local, values) {
  const d = customerDraft(nr);
  const previous = d.links[local.id]?.previous || linkValues(local);
  if (Object.keys(previous).every(k => previous[k] === values[k])) delete d.links[local.id];
  else d.links[local.id] = {address_id:local.id, previous, ...values};
}

// Project the final state for display only. The server snapshot remains unchanged.
function projectedCustomer(nr, d = mergeDrafts.get(nr)) {
  const original = searchData[nr];
  if (!d || isContactPreview()) return original;
  const row = JSON.parse(JSON.stringify(original));
  const locals = row.django?.addresses || [];
  const postals = row.microtech?.addresses || [];
  for (const local of locals) {
    const link = d.links[local.id];
    if (link) Object.assign(local,{api_id:link.api_id,erp_ans_nr:link.ans_nr,erp_asp_nr:link.asp_nr});
  }
  for (const postal of postals) {
    const choice = d.contacts[postal.ans_nr];
    if (!choice) continue;
    for (const p of postal.contacts) p.is_default = !choice.clear && p.asp_nr === choice.asp_nr;
  }
  for (const [role,id] of Object.entries(d.roles)) {
    const target = locals.find(a => a.id === id);
    if (!target) continue;
    const field = role === 'shipping' ? 'is_shipping' : 'is_invoice';
    for (const a of locals) a[field] = a === target;
    for (const a of row.shopware?.addresses || []) a[field] = canonicalShopwareId(a.id) === canonicalShopwareId(target.api_id);
    for (const a of postals) a[field] = a.ans_nr === target.erp_ans_nr;
  }
  for (const {system,field,value} of Object.values(d.account)) row[system][field] = value;
  return row;
}

function renderComparisonRow(nr) {
  const saved = searchData[nr];
  try {
    searchData[nr] = projectedCustomer(nr);
    return renderCustomerState(nr);
  } finally { searchData[nr] = saved; }
}

function stageMergeField(input, nr) {
  if (input.readOnly || !input.matches('textarea,input:not([type=checkbox])') || isContactPreview()) return;
  const card = input.closest('.comparison-address-card[data-system="django"]');
  const row = searchData[nr], d = customerDraft(nr);
  if (card) {
    const local = row.django.addresses.find(a => String(a.id) === card.dataset.addressId);
    const [ans,asp] = card.querySelectorAll('.microtech-number-field input');
    const api = card.querySelector('textarea');
    const number = field => field.validity.valid ? (field.value === '' ? null : Number(field.value)) : field.value || 'ungültig';
    const values = {api_id:api.value.trim(),ans_nr:number(ans),asp_nr:number(asp)};
    for (const [key,choice] of Object.entries(d.contacts)) {
      if (choice.linkedId !== local.id) continue;
      if (values.ans_nr !== Number(key) || values.asp_nr !== choice.asp_nr) delete d.contacts[key];
      else if (input === api) {
        // Undoing a contact choice must preserve a later, independent SW6 edit.
        choice.oldLink = {...(choice.oldLink || {address_id:local.id,previous:linkValues(local),...linkValues(local)}),
          api_id:values.api_id};
      }
    }
    setDraftLink(nr,local,values);
    const changed = Boolean(d.links[local.id]);
    card.classList.toggle('merge-edited',changed);
    if (changed) card.closest('.comparison-address-cell').classList.remove('contact-agreement');
  } else {
    const system = input.dataset.system || 'django';
    const field = input.dataset.field || (input.dataset.idKey === 'customer_id' ? 'api_id' : 'name');
    const key = system + '.' + field;
    const value = input.value.trim();
    if (value === String(row[system][field] ?? '')) delete d.account[key];
    else d.account[key] = {system,field,value};
    input.toggleAttribute('data-pending',Boolean(d.account[key]));
  }
  const root = document.getElementById('row-' + nr);
  for (const button of root.querySelectorAll('[data-save-card]')) {
    button.disabled = !bridgeCardChanged(nr, button.dataset.saveCard) || isRowLoading(nr) || savingCustomers.has(nr);
    if (!button.disabled) button.previousElementSibling.textContent = '';
  }
  for (const button of root.querySelectorAll('.merge-save-all')) {
    button.disabled = !hasMergeEdits(nr) || isRowLoading(nr) || savingCustomers.has(nr);
  }
}

// Rebuild the comparison after editing without removing the next click or tab target.
function finishMergeField(event,nr) {
  if (event.target.readOnly || !event.target.matches('textarea,input:not([type=checkbox])') || !mergeDrafts.has(nr)) return;
  if (event.relatedTarget || !event.target.validity.valid || savingCustomers.has(nr)) return;
  requestAnimationFrame(()=>{
    if (event.target.isConnected && document.activeElement===document.body) renderRowCells(nr);
  });
}

function stageShopwareCustomerId(nr,button) {
  const input = button.closest('.comparison-matrix').querySelector('[data-id-key="customer_id"]');
  if (!input) return;
  input.value = searchData[nr].shopware.id;
  input.dispatchEvent(new Event('input',{bubbles:true}));
  renderRowCells(nr);
}

function stageAddressRole(button) {
  if (button.disabled || isContactPreview()) return;
  const {erpNr:nr,addressId} = button.closest('.address-role-row').dataset;
  const d = customerDraft(nr), role = button.dataset.role;
  const id = Number(addressId);
  if (d.roles[role] === id) delete d.roles[role];
  else d.roles[role] = id;
  renderRowCells(nr);
}

function stageContact(input) {
  const {erpNr:nr,ansNr,aspNr} = input.dataset;
  if (input.disabled || isContactPreview()) return;
  const d = customerDraft(nr);
  const postal = searchData[nr].microtech.addresses.find(a=>String(a.ans_nr)===ansNr);
  const current = postal.contacts.filter(p=>p.is_default);
  const previous = d.contacts[ansNr];
  if (previous?.linkedId) {
    const original = searchData[nr].django.addresses.find(a=>a.id===previous.linkedId);
    const {api_id,ans_nr,asp_nr} = previous.oldLink || linkValues(original);
    setDraftLink(nr,original,{api_id,ans_nr,asp_nr});
  }
  delete d.contacts[ansNr];
  const row = projectedCustomer(nr);
  const candidates = bridgeContactTargets(nr,postal,row);
  const matching = candidates.filter(a => String(a.erp_ans_nr) === ansNr && String(a.erp_asp_nr) === aspNr);
  const linked = matching.length ? matching : candidates;
  const required = row.microtech.addresses.some(a=>String(a.ans_nr)===ansNr && (a.is_shipping || a.is_invoice));
  if (linked.length>1) {
    renderRowCells(nr);
    return alert('Bitte zuerst die Bridge-Adresse für diesen Ansprechpartner eindeutig zuordnen.');
  }
  const target = linked[0];
  const active = current.length===1 && String(current[0].asp_nr)===aspNr;
  const undo = previous && (previous.asp_nr===Number(aspNr) || active);
  if (!undo) {
    const clear = active && !required && (!target || (String(target.erp_ans_nr)===ansNr && String(target.erp_asp_nr)===aspNr));
    const change = {asp_nr:Number(aspNr),clear};
    if (target && !clear) {
      change.linkedId = target.id;
      change.oldLink = d.links[target.id];
      setDraftLink(nr,searchData[nr].django.addresses.find(a=>a.id===target.id),
        {...linkValues(target),ans_nr:Number(ansNr),asp_nr:Number(aspNr)});
    }
    d.contacts[ansNr] = change;
  }
  renderRowCells(nr);
}

function clearCustomerDraft(nr) {
  mergeDrafts.delete(nr);
  for (const {key} of SYSTEMS) {
    selectedAddressIds.get(nr + ':' + key)?.clear();
    selectedAddressIds.delete(nr + ':' + key);
  }
}

function confirmCustomerDraft(nr, hasDeletes) {
  const dialog = document.getElementById('merge-save-dialog');
  if (dialog.open) return Promise.resolve('');
  dialog.returnValue = '';
  dialog.querySelector('h2').textContent = hasDeletes
    ? 'Alles speichern und markierte Adressen endgültig löschen?' : 'Alle Änderungen speichern?';
  return new Promise(resolve => {
    dialog.addEventListener('close',()=>resolve(dialog.returnValue),{once:true});
    dialog.showModal();
  });
}

function contactUpdate(nr, ans, choice, local) {
  const postal = searchData[nr].microtech.addresses.find(a=>String(a.ans_nr)===ans);
  const person = postal?.contacts.find(p=>p.asp_nr===choice.asp_nr);
  if (!person) throw Error('Ansprechpartner nicht gefunden. Bitte neu laden.');
  const confirmation = {confirmed:true,erp_nr:nr,ans_nr:Number(ans),asp_nr:choice.asp_nr,
    person:assignmentName(person),defaults:postal.contacts.filter(p=>p.is_default).map(p=>p.asp_nr).sort((a,b)=>a-b),
    postal:[postal.street,postal.postal_code,postal.city].map(v=>String(v||'').trim()),clear:choice.clear};
  if (!choice.linkedId) return {action:'set_microtech_standard_contact',confirmation};
  if (!local) throw Error('Bridge-Adresse nicht gefunden. Bitte neu laden.');
  Object.assign(confirmation,{contact_only:true,set_standard_contact:true,standard_postal:Boolean(postal.is_shipping || postal.is_invoice),
    previous:{ans_nr:local.erp_ans_nr ?? null,asp_nr:local.erp_asp_nr ?? null},bridge_person:assignmentName(local),adopt_person:true});
  return {action:'update_microtech_address_mapping',address_id:local.id,ans_nr:Number(ans),asp_nr:choice.asp_nr,confirmation};
}

function confirmContactChanges(nr, steps) {
  const changes = new Set();
  const label = p => `${assignmentName(p).join(' ').trim() || 'Ohne Namen'} (AnspNr ${p.asp_nr})`;
  function review({ans_nr,asp_nr,clear}) {
    if (clear || asp_nr == null) return;
    const postal = searchData[nr].microtech.addresses.find(a => a.ans_nr === ans_nr);
    const next = postal?.contacts?.find(p => p.asp_nr === asp_nr);
    const previous = postal?.contacts?.filter(p => p.is_default && p.asp_nr !== asp_nr);
    if (!next || !previous?.length) return;
    const address = [postal.street, postal.postal_code, postal.city].filter(Boolean).join(' ');
    changes.add(`AnsNr ${ans_nr}${address ? ' · ' + address : ''}\n${previous.map(label).join(', ')} → ${label(next)}`);
  }
  for (const {endpoint,body} of steps) {
    if (body.action === 'set_microtech_standard_contact' || body.action === 'update_microtech_address_mapping')
      review(body.confirmation);
    if (endpoint === 'set-address-default' && body.role === 'selection')
      Object.values(body.targets).forEach(review);
  }
  return !changes.size || confirm(`Standardansprechpartner in Microtech für Kunde ${nr} wechseln?\n\n${[...changes].join('\n\n')}`);
}

async function saveMicrotechCard({erpNr:nr, addressId:ans, contactId:asp}) {
  const draft = mergeDrafts.get(nr), choice = draft?.contacts[ans];
  if (!choice || String(choice.asp_nr) !== asp || isContactPreview() || isRowLoading(nr) || savingCustomers.has(nr)) return;
  if (addressSelection(nr,'microtech').has(ans) || (choice.linkedId && addressSelection(nr,'django').has(String(choice.linkedId))))
    return alert('Diese Karte ist zum Löschen markiert. Bitte die Markierung zuerst entfernen.');
  const row = searchData[nr];
  const local = choice.linkedId && row.django.addresses.find(a=>a.id===choice.linkedId);
  const link = draft.links[choice.linkedId];
  const mapping = link || (local && linkValues(local));
  if (choice.linkedId && (mapping?.ans_nr !== Number(ans) || mapping.asp_nr !== choice.asp_nr))
    return alert('Bitte die Ansprechpartnerauswahl für Anschrift ' + ans + ' prüfen.');
  let body;
  try { body = contactUpdate(nr,ans,choice,local); }
  catch (error) { return alert(error.message); }
  if (!confirmContactChanges(nr,[{endpoint:'update-ids',body}])) return;
  return saveSingleCard(nr,`[data-save-contact="${ans}-${asp}"]`,'Microtech speichert den Standardansprechpartner …',async () => {
    // Send the persisted mapping as the concurrency check. No preliminary Bridge write.
    const result = await postMergeAssignment('update-ids',body);
    const postal = row.microtech.addresses.find(a=>String(a.ans_nr)===ans);
    for (const p of postal.contacts) p.is_default = !choice.clear && p.asp_nr === choice.asp_nr;
    if (local) {
      Object.assign(local,result.bridge_contact,{erp_ans_nr:result.ans_nr,erp_asp_nr:result.asp_nr});
      // Rebase any independent SW6 ID edit on the newly saved contact.
      delete draft.links[local.id];
      if (link) setDraftLink(nr,local,{...linkValues(local),api_id:link.api_id});
    }
    delete draft.contacts[ans];
  });
}

function buildDraftPlan(nr, cardDraft = null) {
  const d = cardDraft || customerDraft(nr), original = searchData[nr], row = projectedCustomer(nr, d);
  const locals = row.django?.addresses || [], postals = original.microtech?.addresses || [];
  const steps = [], deletions = [], numbers = [];
  const post = (endpoint, body) => steps.push({endpoint,body});
  const update = body => post('update-ids',body);
  const validId = id => !id || /^(?:[\da-f]{32}|[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})$/i.test(id);
  const selected = cardDraft ? new Set() : addressSelection(nr,'django');
  const removing = id => selected.has(String(id));
  const changes = Object.values(d.links).filter(link => !removing(link.address_id));
  // Only release keys needed by this batch. Unrelated deletions (including
  // former defaults) must wait until the other operations have succeeded.
  const sameContact = (link, address) => link.ans_nr != null && link.ans_nr === address.erp_ans_nr
    && link.asp_nr === (address.erp_asp_nr ?? null);
  const release = (original.django?.addresses || []).filter(a => removing(a.id) && changes.some(link =>
    sameContact(link, a) ||
    (link.api_id && canonicalShopwareId(link.api_id) === canonicalShopwareId(a.api_id))));
  if (release.some(a => a.is_shipping || a.is_invoice))
    throw Error('Bitte zuerst die neue Standardadresse speichern. Die bisherige Standardadresse ist noch geschützt.');
  const releaseIds = new Set(release.map(a => a.id));
  if (Object.values(d.contacts).some(choice => removing(choice.linkedId)) ||
      Object.values(d.copies).some(({body}) => removing(body.django_address_id ?? body.address_id)))
    throw Error('Eine zum Löschen markierte Bridge-Adresse ist noch für einen Kontakt oder eine Kopie ausgewählt.');
  for (const link of changes) {
    const id = canonicalShopwareId(link.api_id);
    if (id && Object.values(searchData).some(r=>canonicalShopwareId(r.shopware?.id)===id)) throw Error('Kunden-ID im Adressfeld.');
    if (!validId(link.api_id)) throw Error('Ungültige SW6-Adress-ID.');
    if ([link.ans_nr,link.asp_nr].some(n => n !== null && (!Number.isInteger(n) || n < 0 || n > 2147483647)))
      throw Error('Bitte gültige AnsNr und AnspNr eingeben.');
    if (!id && (link.ans_nr == null || link.asp_nr == null) &&
        !(link.previous.api_id && changes.some(other => canonicalShopwareId(other.api_id) === canonicalShopwareId(link.previous.api_id))
          && link.ans_nr === link.previous.ans_nr && link.asp_nr === link.previous.asp_nr))
      throw Error('Bitte eine SW6-Adress-ID oder beide Microtech-Nummern angeben.');
    for (const other of locals) {
      if (other.id === link.address_id || removing(other.id)) continue;
      if (id && canonicalShopwareId(other.api_id) === id) throw Error('SW6-ID bereits vergeben · Bridge-Adresse ' + other.id);
      if (sameContact(link, other))
        throw Error(`AnsNr ${link.ans_nr} · AnspNr ${link.asp_nr ?? '—'} ist bereits der Bridge-Adresse ${other.id} zugeordnet.`);
    }
  }
  if (changes.length) update({action:'save_address_link_batch',customer_id:row.django.id,changes,
    deletions:release.map(a => ({address_id:a.id,previous:linkValues(a)}))});
  for (const {field,value} of Object.values(d.account)) {
    if (field === 'api_id' && value && Object.values(searchData).some(r=>r.shopware?.addresses?.some(a=>canonicalShopwareId(a.id)===canonicalShopwareId(value))))
      throw Error('Adress-ID im Kundenstamm.');
    if (field === 'api_id' && !validId(value)) throw Error('Ungültige SW6-Kunden-ID.');
    if (field === 'name' && !value) throw Error('Bitte einen Namen angeben.');
    if (field === 'erp_nr' || field === 'customerNumber') {
      if (!value) throw Error('Bitte eine Kundennummer angeben.');
      if (field==='erp_nr' && value!==nr && Object.hasOwn(searchData,value))
        throw Error('Die Ziel-Kundennummer ist bereits geöffnet. Bitte die Zuordnung prüfen.');
      numbers.push(field === 'erp_nr' ? {action:'update_erp_nr',customer_id:row.django.id,value}
        : {action:'update_shopware_customer_number',shopware_id:row.shopware.id,value});
    } else update({action:field === 'name' ? 'update_django_name' : 'update_shopware_id',customer_id:row.django.id,value});
  }
  // A single card never includes external actions or deletions.
  if (cardDraft) {
    numbers.forEach(update);
    return {steps};
  }
  for (const [ans,choice] of Object.entries(d.contacts)) {
    const a = locals.find(a=>a.id===choice.linkedId);
    if (choice.linkedId && (a?.erp_ans_nr !== Number(ans) || a.erp_asp_nr !== choice.asp_nr))
      throw Error('Bitte die Ansprechpartnerauswahl für Anschrift ' + ans + ' prüfen.');
    update(contactUpdate(nr,ans,choice,a));
  }
  const roles = Object.entries(d.roles);
  if (roles.length && canonicalShopwareId(row.django?.api_id) !== canonicalShopwareId(row.shopware?.id))
    throw Error('Bitte die SW6-Kunden-ID vor der Standardauswahl prüfen.');
  if (roles.length) {
    const targets = {};
    let bridgeOnly = true;
    for (const [role,id] of roles) {
      const field = role === 'shipping' ? 'is_shipping' : 'is_invoice';
      const local = locals.find(a=>a.id===id);
      const sw = original.shopware?.addresses?.find(a=>canonicalShopwareId(a.id)===canonicalShopwareId(local?.api_id));
      const postal = row.microtech?.addresses?.find(a=>a.ans_nr===local?.erp_ans_nr);
      if (!sw || !postal || (postal.contacts?.length && !postal.contacts.some(p=>p.asp_nr===local.erp_asp_nr)))
        throw Error('Bitte die Zuordnung für ' + (role==='shipping'?'Lieferung':'Rechnung') + ' prüfen.');
      const current = postals.find(a=>a.ans_nr===local.erp_ans_nr);
      if (!sw[field] || !current[field] || original.django.addresses.find(a=>a.id===id)[field]) bridgeOnly = false;
      targets[role] = {address_id:id,...linkValues(local),defaults:(postal.contacts || []).filter(p=>p.is_default).map(p=>p.asp_nr).sort((a,b)=>a-b)};
    }
    if (bridgeOnly) {
      for (const [role,id] of roles) {
        const a = locals.find(a=>a.id===id), field = role === 'shipping' ? 'is_shipping' : 'is_invoice';
        post('set-address-default',{role:'bridge',django_address_id:id,confirmation:{confirmed:true,erp_nr:nr,
          customer_id:row.django.api_id,address_id:a.api_id,ans_nr:a.erp_ans_nr,asp_nr:a.erp_asp_nr ?? null,roles:[role],
          previous:{[field]:original.django.addresses.filter(a=>a[field]).map(a=>a.id).sort((a,b)=>a-b)}}});
      }
    } else {
      if (roles.length===1) {
        const other = roles[0][0] === 'shipping' ? 'is_invoice' : 'is_shipping';
        const sw = original.shopware.addresses.find(a=>a[other]);
        if (!sw || !locals.some(a=>canonicalShopwareId(a.api_id)===canonicalShopwareId(sw.id) && postals.some(p=>p.ans_nr===a.erp_ans_nr)))
          throw Error('Bitte auch den zweiten Standard auswählen.');
      }
      post('set-address-default',{role:'selection',confirmed:true,erp_nr:nr,targets});
    }
  }
  steps.push(...Object.values(d.copies));
  const groups = addressComparisonGroups(nr,{[nr]:row});
  for (const {key} of SYSTEMS) {
    const ids = [...addressSelection(nr,key)];
    if (!ids.length) continue;
    const available = availableAddressIds(nr,key,groups);
    if (ids.some(id=>!available.includes(id))) throw Error('Eine markierte Adresse ist geschützt. Bitte die Auswahl prüfen.');
    if (key==='shopware') deletions.push({endpoint:'delete-shopware-addresses',body:{customer_id:row.shopware.id,address_ids:ids}});
    if (key==='django') {
      const remaining = ids.map(Number).filter(id => !releaseIds.has(id));
      if (remaining.length) deletions.push({endpoint:'delete-addresses',body:{erp_nr:nr,address_ids:remaining}});
    }
    if (key==='microtech') {
      for (let i=0;i<ids.length;i+=10) deletions.push({endpoint:'delete-microtech-addresses',body:{erp_nr:nr,address_numbers:ids.slice(i,i+10).map(Number)}});
    }
  }
  if (numbers.length && (deletions.length || release.length || (d.account['django.erp_nr'] && (changes.length || roles.length || Object.keys(d.contacts).length || Object.keys(d.copies).length))))
    throw Error('Bitte die Kundennummer separat ändern, damit die Adressen dem richtigen Konto zugeordnet bleiben.');
  numbers.forEach(update);
  return {steps:[...steps,...deletions]};
}

function bridgeCardDraft(nr, key) {
  const d = customerDraft(nr);
  const card = {links:{},account:{},contacts:{},roles:{},copies:{}};
  if (key === 'account') {
    for (const [name, edit] of Object.entries(d.account)) {
      if (edit.system === 'django') card.account[name] = edit;
    }
    // Changing the ERP number reloads the customer and detaches old links.
    if (card.account['django.erp_nr'] && (Object.keys(d.account).length !== Object.keys(card.account).length ||
        [d.links,d.contacts,d.roles,d.copies].some(part => Object.keys(part).length) ||
        SYSTEMS.some(({key}) => addressSelection(nr,key).size))) {
      throw Error('Bitte die übrigen Änderungen vor dem Wechsel der Kundennummer speichern oder verwerfen.');
    }
  } else {
    if (addressSelection(nr,'django').has(String(key)))
      throw Error('Diese Karte ist zum Löschen markiert. Bitte die Markierung zuerst entfernen.');
    if (Object.values(d.contacts).some(choice => String(choice.linkedId) === String(key)))
      throw Error('Bitte den Standardansprechpartner in der Microtech-Spalte speichern oder „Alles speichern“ verwenden.');
    card.links[key] = d.links[key];
  }
  return card;
}

async function saveBridgeCard(nr, key) {
  if (isContactPreview() || !bridgeCardChanged(nr,key) || isRowLoading(nr) || savingCustomers.has(nr)) return;
  const draft = customerDraft(nr), customer = searchData[nr].django;
  let plan;
  try {
    plan = buildDraftPlan(nr, bridgeCardDraft(nr,key));
  } catch (error) {
    alert(error.message);
    return;
  }
  if (key === 'account' && draft.account['django.erp_nr'] &&
      !confirm('Die Kundennummer ändern und die bisherigen ERP-Zuordnungen lösen?')) return;
  return saveSingleCard(nr,`[data-save-card="${key}"]`,'Bridge speichert die Änderungen …',async () => {
    for (const {endpoint,body} of plan.steps) {
      const result = await postMergeAssignment(endpoint,body);
      if (body.action === 'save_address_link_batch') {
        const link = result.saved?.find(item => String(item.address_id) === String(key));
        const address = customer.addresses.find(item => String(item.id) === String(key));
        if (!link || !address) throw Error('Gespeicherte Zuordnung fehlt. Bitte neu suchen.');
        Object.assign(address,{api_id:link.api_id,erp_ans_nr:link.ans_nr,erp_asp_nr:link.asp_nr});
        delete draft.links[key];
        for (const warning of result.backfills || []) showOrderAddressBackfillWarning({order_address_backfill:warning});
      } else {
        const field = {update_django_name:'name',update_shopware_id:'api_id',update_erp_nr:'erp_nr'}[body.action];
        customer[field] = result['new_' + field] ?? body.value;
        delete draft.account['django.' + field];
        if (field === 'erp_nr') return customer.erp_nr;
      }
    }
  });
}

async function saveSingleCard(nr, selector, message, save) {
  startCustomerSave(nr,selector,message);
  let newNr = nr, saved = false;
  try {
    newNr = (await save()) ?? nr;
    saved = true;
  } catch (error) {
    alert(error.message);
  } finally {
    await finishCustomerSave(nr,newNr,newNr !== nr);
    if (saved && newNr === nr) {
      const button = document.getElementById('row-' + nr).querySelector?.(selector);
      if (button) button.previousElementSibling.textContent = 'Gespeichert';
    }
  }
}

async function saveCustomerDraft(nr) {
  if (isContactPreview() || !hasMergeEdits(nr) || isRowLoading(nr) || savingCustomers.has(nr)) return;
  const hasDeletes = SYSTEMS.some(({key})=>addressSelection(nr,key).size);
  const choice = await confirmCustomerDraft(nr,hasDeletes);
  if (choice==='discard') {
    clearCustomerDraft(nr);
    return renderRowCells(nr);
  }
  if (choice!=='save' || savingCustomers.has(nr)) return;
  let plan;
  try { plan = buildDraftPlan(nr); }
  catch (error) { alert(error.message); return; }
  if (!confirmContactChanges(nr,plan.steps)) return;
  startCustomerSave(nr,'.merge-save-all','Änderungen werden gespeichert …');
  let completed = 0, newNr = nr, refresh = false, keepShopware = false;
  try {
    for (const {endpoint,body} of plan.steps) {
      if (plan.steps.length > 1) {
        savingCustomers.set(nr,`Speichern · Schritt ${completed + 1} von ${plan.steps.length} …`);
        showSaveProgress();
      }
      const result = await postMergeAssignment(endpoint,body);
      completed++;
      if (body.action==='update_erp_nr') newNr = result.new_erp_nr || body.value;
      if (body.action==='update_shopware_customer_number') {
        searchData[nr].shopware.customerNumber = result.new_customer_number || body.value;
        keepShopware = true;
      }
      if (result.errors?.length) throw Error(result.errors.join('\n'));
      if (typeof showOrderAddressBackfillWarning === 'function') {
        for (const warning of result.backfills || []) showOrderAddressBackfillWarning({order_address_backfill:warning});
      }
    }
    refresh = true;
  } catch (error) {
    refresh = completed > 0 || plan.steps[completed]?.endpoint !== 'update-ids' || Boolean(plan.steps[completed]?.body.confirmation);
    const note = completed ? completed + ' Speicherschritt(e) ausgeführt. ' : 'Änderungen können bereits übernommen sein. ';
    alert((refresh ? 'Speichern unterbrochen. ' + note + 'Der aktuelle Stand wird neu geladen. ' : '') + error.message);
  } finally {
    await finishCustomerSave(nr,newNr,refresh,{reloadShopware:!keepShopware && newNr===nr});
  }
}
