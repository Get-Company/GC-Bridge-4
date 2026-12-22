/* Read-only projections on the existing Bridge comparison matrix. No I/O. */
(() => {
  'use strict';
  const systemKeys={sw:'shopware',dj:'django',mt:'microtech'};
  const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const companyValue=value=>String(value??'').trim().toLowerCase()==='firma'?'':String(value??'').trim();
  function bridgeCompany(address) {
    const person=[address.first_name,address.last_name].filter(Boolean).join(' ').toLowerCase();
    const name=String(address.name1??'').trim();
    const value=companyValue(address.company)||companyValue(name)||(name.toLowerCase()==='firma'?companyValue(address.name2):'');
    return [person,'herr','herrn','frau',String(address.title??'').toLowerCase()].includes(value.toLowerCase())?'':value;
  }
  function postalRoles(customer, postal) {
    const role_conflicts=[];
    function selected(number, flag, label) {
      if(number===null || number===undefined || number==='')return Boolean(flag);
      const current=String(number)===String(postal.addressSubNumber);
      if(typeof flag==='boolean' && current!==flag)role_conflicts.push(label);
      return current;
    }
    return {
      is_shipping:selected(customer.defaultShippingAddressNumber,postal.isDefaultShipping,'Lieferanschrift'),
      is_invoice:selected(customer.defaultBillingAddressNumber,postal.isDefaultBilling,'Rechnungsanschrift'),
      role_conflicts,
    };
  }
  function sources(snapshot) {
    const result={}, records=snapshot?.records||[];
    for(const number of Object.keys(snapshot?.availability||{})) result[number]={shopware:null,django:null,microtech:null};
    for(const record of records.filter(r=>r.kind==='customer')) {
      const f=structuredClone(record.fields), number=record.number;
      result[number] ||= {shopware:null,django:null,microtech:null};
      const addresses=records.filter(r=>r.kind==='address'&&r.parent===record.ref);
      const orders=records.filter(r=>r.kind==='order'&&r.parent===record.ref).map(r=>r.fields);
      let customer;
      if(record.system==='sw') customer={...f,addresses:addresses.map(a=>({...a.fields,
        salutation:a.fields.salutation?.displayName||a.fields.salutation||'',countryIso:a.fields.country?.iso||'',
        is_shipping:a.fields.id===f.defaultShippingAddressId,is_invoice:a.fields.id===f.defaultBillingAddressId,
        email:a.fields.email||f.email||'',_ref:a.ref,_changed:a.changed,_new:a.isNew})),orders};
      else if(record.system==='dj') customer={...f,addresses:addresses.map(a=>({...a.fields,_ref:a.ref,_changed:a.changed,_new:a.isNew})),orders};
      else customer={...f,erp_nr:f.customerNumber||number,name:(f.name1?.toLowerCase()==='firma'?f.name2:'')||f.name1||[f.firstName,f.lastName].filter(Boolean).join(' '),
        addresses:addresses.map(a=>({...a.fields,ans_nr:a.fields.addressSubNumber,postal_code:a.fields.zipCode,country_code:a.fields.country,
          ...postalRoles(f,a.fields),_ref:a.ref,_changed:a.changed,
          contacts:records.filter(r=>r.kind==='contact'&&r.parent===a.ref).map(c=>({...c.fields,asp_nr:c.fields.contactNumber,
            title:c.fields.salutation,first_name:c.fields.firstName,last_name:c.fields.lastName,is_default:c.fields.isDefault,
            _ref:c.ref,_changed:c.changed,_defaultChanged:c.defaultChanged}))}))};
      customer._ref=record.ref;customer._changed=record.changed;customer._mergedInto=record.mergedInto;
      result[number][systemKeys[record.system]]=customer;
    }
    return result;
  }
  function project(snapshot, plan) {
    const output=structuredClone(snapshot), refs=new Map(output.records.map(r=>[r.ref,r]));
    if(!plan||plan.blocked) return output;
    for(const change of plan.changes) {
      const source=refs.get(change.source), target=refs.get(change.target);
      if(!source||!target)continue;
      source.changed=true;target.changed=true;
      if(change.kind.startsWith('link_'))Object.assign(target.fields,change.after);
      if(change.kind==='consolidate_addresses') {
        const after=change.after,deleted=new Set(after['Entfernte Bridge-Adressen']),deletedShop=new Set(after['Entfernte SW6-Adressen']);
        const ids=new Set(output.records.filter(r=>deleted.has(r.ref)).map(r=>r.fields.id));
        Object.assign(target.fields,after['Standardrollen'],after['Microtech-Zuordnung']);
        for(const r of output.records) {
          if(deleted.has(r.ref)||deletedShop.has(r.ref))r.removed=true;
          if(r.system==='dj'&&r.kind==='order')for(const key of ['billing_address_id','shipping_address_id'])if(ids.has(r.fields[key]))r.fields[key]=target.fields.id;
          if(r.system==='sw'&&r.kind==='customer'&&r.number===target.number)Object.assign(r.fields,after['SW6-Standardadressen']);
          if(r.system==='sw'&&r.kind==='address'&&r.fields.id?.toLowerCase()===target.fields.api_id?.toLowerCase())r.changed=true;
        }
      }
      if(['set_billing','set_shipping'].includes(change.kind)) {
        const records=output.records.filter(r=>r.number===source.number);
        const shop=records.find(r=>r.system==='sw'&&r.kind==='customer');
        const selected=source.fields, billing=change.kind==='set_billing';
        const sameAddress=shop?.fields[billing?'defaultShippingAddressId':'defaultBillingAddressId']===selected.api_id;
        const setFlag=(row,key,value)=>{
          row.changed ||= Boolean(row.fields[key])!==value;
          row.fields[key]=value;
        };
        for(const r of records) {
          for(const isBilling of (sameAddress?[true,false]:[billing])) {
            const role=isBilling?'Billing':'Shipping';
            if(r.system==='dj'&&r.kind==='address')setFlag(r,isBilling?'is_invoice':'is_shipping',r.ref===source.ref);
            if(r.system==='sw'&&r.kind==='customer'){r.fields['default'+role+'AddressId']=selected.api_id;r.changed=true;}
            if(r.system==='mt'&&r.kind==='customer')r.fields['default'+role+'AddressNumber']=selected.erp_ans_nr;
            if(r.system==='mt'&&r.kind==='address')setFlag(r,'isDefault'+role,r.fields.addressSubNumber===selected.erp_ans_nr);
          }
          if(r.system==='mt'&&r.kind==='contact'&&selected.erp_asp_nr!=null &&
             r.fields.addressSubNumber===selected.erp_ans_nr) {
            const chosen=r.fields.contactNumber===selected.erp_asp_nr;
            r.defaultChanged ||= Boolean(r.fields.isDefault)!==chosen;
            setFlag(r,'isDefault',chosen);
          }
        }
      }
      if(change.kind==='merge_shopware') {
        source.mergedInto=target.number;
        const sourceTime=Date.parse(source.fields.lastLogin||'')||0,targetTime=Date.parse(target.fields.lastLogin||'')||0;
        if(plan.merge_preview?plan.merge_preview.credentialSourceId===source.fields.id:sourceTime>targetTime) {target.fields.email=source.fields.email;target.fields.lastLogin=source.fields.lastLogin;target.loginFrom=source.number;}
        for(const r of output.records.filter(r=>r.parent===source.ref)){r.parent=target.ref;r.number=target.number;r.changed=true;if(r.kind==='address')r.fields.customerId=target.fields.id;}
        const djSource=output.records.find(r=>r.system==='dj'&&r.kind==='customer'&&r.number===source.number);
        const djTarget=output.records.find(r=>r.system==='dj'&&r.kind==='customer'&&r.number===target.number);
        if(djSource&&djTarget&&djSource.ref!==djTarget.ref) {
          djSource.mergedInto=target.number;djSource.changed=true;djTarget.changed=true;
          const targetAddresses=output.records.filter(r=>r.kind==='address'&&r.parent===djTarget.ref);
          for(const r of output.records.filter(r=>r.parent===djSource.ref)) {
            r.parent=djTarget.ref;r.number=djTarget.number;r.changed=true;
            if(r.kind==='address'){r.fields.customer_id=djTarget.fields.id;
              if(targetAddresses.some(a=>a.fields.is_invoice))r.fields.is_invoice=false;
              if(targetAddresses.some(a=>a.fields.is_shipping))r.fields.is_shipping=false;}
          }
        }
      }
      if(change.kind==='import_shopware_address') {
        let customer=output.records.find(r=>r.system==='dj'&&r.kind==='customer'&&r.number===source.number);
        if(!customer){customer={ref:'preview:customer:'+source.number,number:source.number,system:'dj',kind:'customer',fields:{erp_nr:source.number},changed:true};output.records.push(customer);}
        const f=source.fields,cf=customer.fields,fullName=[target.fields.firstName,target.fields.lastName].filter(Boolean).join(' ');
        cf.company=companyValue(target.fields.company)||companyValue(cf.company);
        Object.assign(cf,{name:cf.company||fullName||cf.name,email:target.fields.email||cf.email,api_id:target.fields.id});
        let address=output.records.find(r=>r.system==='dj'&&r.kind==='address'&&r.parent===customer.ref&&r.fields.api_id?.toLowerCase()===f.id.toLowerCase());
        if(!address){address={ref:'preview:address:'+source.ref,system:'dj',kind:'address',number:source.number,parent:customer.ref,isNew:true,fields:{id:'preview:'+source.ref}};output.records.push(address);}
        const company=companyValue(f.company)||bridgeCompany(address.fields)||(f.company?.toLowerCase()==='firma'?cf.company:'');
        Object.assign(address.fields,{api_id:f.id,company,name1:company||[f.firstName,f.lastName].filter(Boolean).join(' '),name2:company?[f.firstName,f.lastName].filter(Boolean).join(' '):'',
          first_name:f.firstName,last_name:f.lastName,street:f.street,postal_code:f.zipcode,city:f.city,country_code:f.country?.iso,email:f.email||cf.email,
          is_invoice:f.id===target.fields.defaultBillingAddressId,is_shipping:f.id===target.fields.defaultShippingAddressId});address.changed=true;
        for(const other of output.records.filter(r=>r.kind==='address'&&r.parent===customer.ref&&r!==address)) {
          for(const role of ['is_invoice','is_shipping'])if(address.fields[role]&&other.fields[role]){other.fields[role]=false;other.changed=true;}
        }
      }
      if(change.kind==='export_django_address') {
        const customer=output.records.find(r=>r.system==='sw'&&r.kind==='customer'&&r.number===source.number);
        if(customer){const f=source.fields,id=f.api_id||'preview:new-address';
          let address=output.records.find(r=>r.system==='sw'&&r.kind==='address'&&r.parent===customer.ref&&r.fields.id?.toLowerCase()===id.toLowerCase());
          if(!address){address={ref:'preview:address:'+source.ref,system:'sw',kind:'address',number:source.number,parent:customer.ref,isNew:true,fields:{id}};output.records.push(address);}
          const company=bridgeCompany(f);
          Object.assign(address.fields,{company,firstName:f.first_name||address.fields.firstName||(!company&&f.name1)||'.',
            lastName:f.last_name||address.fields.lastName||(!company&&f.name2)||'.',street:f.street||'.',zipcode:f.postal_code||'.',city:f.city||'.',country:{iso:f.country_code}});
          if(f.email)address.fields.email=f.email;address.changed=true;
          f.api_id=id;target.fields.api_id=customer.fields.id;
          if(f.is_invoice||!customer.fields.defaultBillingAddressId)customer.fields.defaultBillingAddressId=id;
          if(f.is_shipping||!customer.fields.defaultShippingAddressId)customer.fields.defaultShippingAddressId=id;
        }
      }
    }
    output.records=output.records.filter(r=>!r.removed);
    return output;
  }
  function contactChanges(plan, number) {
    if(!plan || plan.blocked)return '';
    const changes=new Set();
    for(const change of plan.changes||[]) {
      const selected=change.after?.['Standard-Ansprechpartner'];
      if(!selected || String(change.after['Kundennummer'])!==String(number))continue;
      const previous=change.before['Standard-Ansprechpartner'];
      if(previous.length===1 && previous[0]===selected)continue;
      changes.add(`<div class="customer-ai-merge-flow"><strong>Büro+ · AnsNr ${esc(change.after['Microtech AnsNr'])}</strong><span>Bisher ${esc(previous.join(', ')||'kein Standard')}</span><span>→ Vorschlag ${esc(selected)}</span></div>`);
    }
    return [...changes].join('');
  }
  function render(snapshot, plan, before=false) {
    const projected=before?snapshot:project(snapshot,plan), data=sources(projected), original=sources(snapshot);
    const normal=(number,key)=>normalize(data[number]?.[key],key);
    const value=(value,changed=false)=>`<div class="comparison-value${changed?' customer-ai-changed':''}">${esc(value)||'<span class="comparison-empty">—</span>'}</div>`;
    const addressIndices=new Map(),identityCache=new WeakMap();
    const rawAddress=(number,key,address)=>{
      const scope=JSON.stringify([number,key]);
      if(!addressIndices.has(scope))addressIndices.set(scope,new Map((data[number]?.[key]?.addresses||[]).map(a=>[String(key==='microtech'?a.ans_nr:a.id),a])));
      return addressIndices.get(scope).get(String(key==='microtech'?address.microtechAddressNumber:address.id));
    };
    const clean=value=>String(value??'').trim().replace(/\s+/g,' ').toLocaleLowerCase('de');
    const identity=(number,key,address)=>{
      if(identityCache.has(address))return identityCache.get(address);
      if(!address.street||!address.zip||!address.city||!address.label)return JSON.stringify([key,'incomplete',address.id??address.microtechAddressNumber]);
      const raw=rawAddress(number,key,address)||{};
      const fields=key==='shopware'?['title','salutationId','firstName','lastName','company','department','additionalAddressLine1','additionalAddressLine2','countryId','countryStateId','phoneNumber']:
        key==='django'?['company','name1','name2','name3','department','title','first_name','last_name','phone']:['name1','name2','name3','department','phone'];
      const result=JSON.stringify([key,key==='microtech'?address.microtechAddressNumber:null,...['label','contactName','street','zip','city','country','email','phone'].map(f=>clean(address[f])),...fields.map(f=>clean(raw[f]))]);
      identityCache.set(address,result);return result;
    };
    const contactKey=contact=>JSON.stringify([contact.microtechContactNumber,...['title','name','email','phone'].map(f=>clean(contact[f]))]);
    const uniqueAddresses=(number,key,addresses)=>{
      const unique=new Map();
      for(const address of addresses){
        const id=identity(number,key,address),raw=rawAddress(number,key,address),current=unique.get(id);
        if(!current){unique.set(id,{...address,contacts:[...(address.contacts||[])],members:raw?[raw]:[]});continue;}
        current.isBilling ||= address.isBilling;current.isShipping ||= address.isShipping;
        current.contactWarning ||= address.contactWarning;
        if(raw&&!current.members.some(r=>r._ref===raw._ref))current.members.push(raw);
        for(const contact of address.contacts||[])if(!current.contacts.some(c=>contactKey(c)===contactKey(contact)))current.contacts.push(contact);
      }
      return [...unique.values()];
    };
    const visualGroups=number=>{
      // Split the old renderer's bucket of all unmapped Bridge addresses first.
      // SW6 stays beside the Bridge record only through its actual API mapping.
      const split=addressComparisonGroups(number,data).flatMap(group=>{
        if(group.microtech.length||new Set(group.django.map(a=>identity(number,'django',a))).size<2)return [group];
        const parts=new Map();
        for(const address of group.django){const id=identity(number,'django',address);if(!parts.has(id))parts.set(id,{shopware:[],django:[],microtech:[]});parts.get(id).django.push(address);}
        const partsList=[...parts.values()];
        for(const address of group.shopware){const part=partsList.find(p=>p.django.some(a=>canonicalShopwareId(a.apiId)===canonicalShopwareId(address.id)));if(part)part.shopware.push(address);else partsList.push({shopware:[address],django:[],microtech:[]});}
        return partsList;
      });
      const groups=[];
      for(const group of split){
        const match=groups.find(other=>{
          let shared=false;
          for(const key of ['shopware','django','microtech']){
            if(!group[key].length||!other[key].length)continue;
            const ids=addresses=>[...new Set(addresses.map(a=>identity(number,key,a)))].sort();
            if(JSON.stringify(ids(group[key]))!==JSON.stringify(ids(other[key])))return false;
            if(key==='microtech'){
              const contacts=addresses=>[...new Set(addresses.flatMap(a=>(a.contacts||[]).map(contactKey)))].sort();
              const a=contacts(group[key]),b=contacts(other[key]);
              if(a.length&&b.length&&JSON.stringify(a)!==JSON.stringify(b))return false;
            }
            shared=true;
          }
          return shared;
        });
        if(match){
          match.agreement=false;
          for(const key of ['shopware','django','microtech'])match[key].push(...group[key]);
        }
        else groups.push({...group,shopware:[...group.shopware],django:[...group.django],microtech:[...group.microtech]});
      }
      if(!before){
        const priority=group=>SYSTEMS.some(({key})=>group[key].some(address=>rawAddress(number,key,address)?._changed))?1:0;
        groups.sort((a,b)=>priority(b)-priority(a));
      }
      return groups;
    };
    const cards=(number,key,addresses)=>addresses.length?uniqueAddresses(number,key,addresses).map(address=>{
      const changed=!before&&(address.members.some(r=>r._changed)||address.contacts.some(c=>c.changed));
      const numbers=key==='django' ? contactNumbers(address) : '';
      const details=address.members.length>1?`<details class="customer-ai-records"><summary>${address.members.length} Datensätze</summary>${address.members.map(raw=>`<div>${raw.is_invoice?'Rechnung · ':''}${raw.is_shipping?'Lieferung · ':''}${!before&&raw._changed?'Änderung vorgeschlagen':''}<span>${key==='django'?`Bridge ${esc(raw.id)} · SW6 ${esc(raw.api_id)||'—'}<br>Microtech AnsNr ${esc(raw.erp_ans_nr??'—')} · AnspNr ${esc(raw.erp_asp_nr??'—')}`:key==='microtech'?`Microtech AnsNr ${esc(raw.ans_nr)}`:`SW6 ${esc(raw.id)}`}</span></div>`).join('')}</details>`:'';
      return `<article data-address-count="${address.members.length}" class="comparison-address-card ${contactCardClass(address)}">
        ${contactNotice(address)}
        <div class="contact-content min-w-0">
          ${contactRoleBadges(address)}
          ${contactDetails(address, '', key)}
          ${numbers || changed || details ? `<div class="contact-footer">${numbers}
            ${changed ? `<span class="customer-ai-change-tag customer-ai-changed">${address.members.some(r=>r._new)?'Neu':'Vorgeschlagen'}</span>` : ''}
            ${details}</div>` : ''}
        </div></article>`;
    }).join(''):'<div class="comparison-address-empty">Keine zugeordnete Adresse</div>';
    const merge=plan?.operations?.find(op=>op.kind==='merge_shopware'),refs=new Map((snapshot?.records||[]).map(r=>[r.ref,r]));
    const mergeSummary=!before&&merge?`<div class="customer-ai-merge-flow"><strong>Kunde ${esc(refs.get(merge.source)?.number)} → Kunde ${esc(refs.get(merge.target)?.number)}</strong><span>${esc(plan.merge_preview?.addressesMoved??'—')} Adressen · ${esc(plan.merge_preview?.ordersMoved??'—')} Bestellungen übernehmen</span></div>`:'';
    const consolidation=!before&&!plan?.blocked?plan?.changes?.find(c=>c.kind==='consolidate_addresses'):null;
    const consolidationSummary=consolidation?(()=>{
      const c=consolidation,after=c.after,roles=after.Standardrollen,count=Math.max(after['Entfernte Bridge-Adressen'].length,after['Entfernte SW6-Adressen'].length);
      return `<div class="customer-ai-merge-flow"><strong>${count+1} Adresskopien → 1 Adresse</strong><span>${roles.is_invoice&&roles.is_shipping?'Rechnung & Lieferung':roles.is_invoice?'Rechnung':roles.is_shipping?'Lieferung':'Anschrift'}</span><span>${count} Kopien werden entfernt${after.Bestellverweise?` · ${esc(after.Bestellverweise)} Bestellverweise übernehmen`:''}</span><details class="customer-ai-records"><summary>Details der Zusammenführung</summary><div>Erhalten: ${esc(after.Adresse)}<br>Entfernt: ${[...after['Entfernte Bridge-Adressen'],...after['Entfernte SW6-Adressen']].map(esc).join(' · ')}</div></details></div>`;
    })():'';
    return mergeSummary+consolidationSummary+Object.keys(data).sort().map(number=>{
      const row=(label,fn)=>comparisonRow(label,SYSTEMS.map(system=>fn(system.key,normal(number,system.key),data[number]?.[system.key])));
      const role=(key,customer,billing)=>{
        const addresses=(customer?.addresses||[]).filter(a=>billing?a.isBilling:a.isShipping);
        return [...new Set(addresses.map(a=>[a.label||a.contactName,a.street,[a.zip,a.city].filter(Boolean).join(' ')].filter(Boolean).join(' · ')))].join(' / ');
      };
      const combined=SYSTEMS.every(({key})=>{
        const customer=normal(number,key),roles=billing=>[...new Set((customer?.addresses||[]).filter(a=>billing?a.isBilling:a.isShipping).map(a=>identity(number,key,a)))].sort();
        return JSON.stringify(roles(true))===JSON.stringify(roles(false));
      });
      let html=`<section class="customer-ai-customer"><h4>Kunde ${esc(number)}</h4><div class="comparison-matrix"><div class="comparison-matrix-corner">${before?'Ist-Zustand':'Vorschlag'}</div>${SYSTEMS.map(system=>`<div class="comparison-system-header">${esc(system.label)}</div>`).join('')}`;
      html+=comparisonSection('Konto');
      html+=row('Kunde',(key,c,raw)=>raw?raw._mergedInto?`<span class="customer-ai-removed">Zusammenführen → ${esc(raw._mergedInto)}</span>`:value(c.customerNr):value(''));
      html+=row('Name',(key,c)=>value(c?.name));
      html+=row('E-Mail / Zugang',(key,c)=>value(c?.email,!before&&c?.email!==normalize(original[number]?.[key],key)?.email));
      html+=comparisonSection('Adressen');
      if(combined)html+=row('Rechnung & Lieferung',(key,c)=>value(role(key,c,true),!before&&(role(key,c,true)!==role(key,normalize(original[number]?.[key],key),true)||role(key,c,false)!==role(key,normalize(original[number]?.[key],key),false))));
      else{
        html+=row('Rechnung',(key,c)=>value(role(key,c,true),!before&&role(key,c,true)!==role(key,normalize(original[number]?.[key],key),true)));
        html+=row('Lieferung',(key,c)=>value(role(key,c,false),!before&&role(key,c,false)!==role(key,normalize(original[number]?.[key],key),false)));
      }
      const groups=visualGroups(number);
      html+=groups.map((group,index)=>contactComparisonRow(
        {...group,label:group.microtech.length?group.label:`Adresse ${index+1}`},
        SYSTEMS.map(system=>cards(number,system.key,group[system.key]))
      )).join('');
      return (before?'':contactChanges(plan,number))+html+'</div></section>';
    }).join('');
  }
  window.CustomerMergePreview={sources,project,render,contactChanges};
})();
