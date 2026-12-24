// Shared by all four mockups: data, hash router, and the behaviours every design needs. Each design supplies window.D.
{
const $=(s,r=document)=>r.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt()+';');
const T={}; META.forEach(t=>T[t.k]=t);
T.shogun.title='Shōgun';
// tint = flat light field, deep = dark ambient, both picked from each title's artwork
const C={dune2:['#f3c38f','#3a1708'],br2049:['#f0b3a6','#2a0d12'],oppen:['#f5b27c','#2b0f04'],spider:['#d9ccf5','#221040'],inter:['#cbd8e2','#141d28'],madmax:['#f0d489','#0c2b30'],arrival:['#f2bd92','#150d0a'],parasite:['#b9dcd0','#08231f'],poor:['#c5dfe6','#1d2529'],batman:['#f2ac7a','#2a0b05'],eeaao:['#f1aeb2','#31060b'],past:['#c4d5e4','#141d29'],budapest:['#f4c3cd','#33131b'],robot:['#efbdd0','#251321'],flow:['#e0cdb2','#161412'],severance:['#cfe0cc','#152019'],bear:['#efc89b','#20140d'],shogun:['#abd2d0','#0a2526'],arcane:['#f3c1cc','#2b1020'],andor:['#ead0a4','#161a20'],silo:['#dccba6','#141a1c'],fallout:['#bfe0e0','#132628'],tlou:['#d3d3b0','#15170f'],dark:['#e9dd86','#0c1b1b'],chernobyl:['#c3d9cf','#12211c'],slow:['#cbd6cf','#0e1715']};
for(const k in T){T[k].tint=C[k][0];T[k].deep=C[k][1]}
const show=t=>t.t=='series', lib=new Set('tlou silo severance bear dune2 arrival budapest inter shogun madmax dark chernobyl parasite br2049 andor'.split(' '));
const watching=[['silo','S2 E4','31 min left',38],['tlou','S1 E6','12 min left',79],['inter','','1 h 22 min left',51],['severance','S2 E1','44 min left',10],['bear','S3 E2','9 min left',72]];
// where: 0 search, 1 qBittorrent, 2 ADM, 3 library
const Q=[
 {k:'robot',where:1,pct:64,rate:'18.4 MB/s',note:'6 minutes left'},
 {k:'slow',s:'Season 6',where:2,pct:31,rate:'46 KB/s in qBittorrent',note:'Too slow, so ADM is looking for a better copy'},
 {k:'flow',where:1,back:1,pct:22,rate:'310 KB/s',note:'ADM found nothing better and handed it back'},
 {k:'past',where:3,pct:100,rate:'',note:'Filing into Movies'}];
const users=[['Alex','Admin','Watching Silo'],['Deniz','Member','Watching The Bear'],['Mert','Member','Last seen yesterday'],['Elif','Member','Last seen 20 Dec']];
let langs=['Turkish','English'], member=false;
const q=k=>Q.find(x=>x.k==k), arr=t=>show(t)?'Sonarr':'Radarr', nS=t=>Object.keys(t.seasons||{}).length, nE=t=>Object.values(t.seasons||{}).reduce((a,b)=>a+b,0);
const meta=t=>[t.year,show(t)?nS(t)+(nS(t)>1?' seasons':' season'):t.run,t.g.slice(0,2).join(', ')].map(esc).join('<i class=dot></i>');
const I={play:'<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>',down:'<path d="M12 4v11m-5-4.5 5 5 5-5M5 20h14"/>',search:'<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',cc:'<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M10 10.5a2 2 0 1 0 0 3M17 10.5a2 2 0 1 0 0 3"/>',back:'<path d="m14 5-7 7 7 7"/>',check:'<path d="m5 12.5 4.5 4.5L19 7.5"/>',pause:'<path d="M8 5v14M16 5v14" stroke-width="3.5"/>',full:'<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>',plus:'<path d="M12 5v14M5 12h14"/>',vol:'<path d="M4 9.5v5h3.5L12 18V6L7.5 9.5zM15.5 9a4 4 0 0 1 0 6"/>'};
const ico=n=>`<svg class=ico viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${I[n]}</svg>`;
const logo=t=>`<img class=logo src="${t.l}" alt="${esc(t.title)}">`;
const action=t=>{const r=q(t.k);
 if(lib.has(t.k))return `<button class="btn pri" data-go="player-${t.k}">${ico('play')}Play</button>`;
 if(r)return `<button class="btn busy" data-go="title-${t.k}"><i style="width:${r.pct}%"></i><span>${r.where==2?'ADM is looking':r.where==3?'Adding to library':r.where==0?'Searching':'Downloading '+r.pct+'%'}</span></button>`;
 return `<button class="btn pri" data-get="${t.k}">${ico('down')}Download</button>`};
const poster=t=>`<button class=poster data-go="title-${t.k}" aria-label="${esc(t.title)}"><img src="${t.p}" alt="" loading=lazy>${q(t.k)?`<b class=pbar><i style="width:${q(t.k).pct}%"></i></b>`:lib.has(t.k)?`<b class=have>${ico('check')}</b>`:''}</button>`;
const wide=([k,ep,left,p])=>{const t=T[k];return `<button class=wide data-go="player-${k}"><span class=pic><img src="${t.b}" alt="" loading=lazy>${logo(t)}<b class=pbar><i style="width:${p}%"></i></b></span><span class=cap><b>${esc(t.title)}</b><small>${ep?ep+', ':''}${left}</small></span></button>`};
// The route a request takes. This is the part no other app has, so every design shows it.
const route=r=>{const t=T[r.k],st=[arr(t),'qBittorrent','ADM','Library'];
 return `<ol class=route>${st.map((s,i)=>`<li class="${i==r.where?'now':i<r.where&&!(i==2&&r.where==3)?'done':r.back&&i==2?'done tried':''}">${s}</li>`).join('')}</ol>`};
const job=r=>`<article class=job data-go="title-${r.k}"><img src="${T[r.k].p}" alt=""><div><h4>${esc(T[r.k].title)}${r.s?`<small>${r.s}</small>`:''}</h4>${route(r)}<div class=bar><i style="width:${r.pct}%"></i></div><p>${[r.rate,r.note].filter(Boolean).join('. ')}</p></div></article>`;
const jobs=()=>Q.map(job).join('');
const langSel=id=>`<select id=${id} aria-label="Subtitle language">${['Turkish','English','German','Spanish','French','Japanese'].map(l=>`<option>${l}</option>`).join('')}</select>`;
const got=(t,s)=>lib.has(t.k)||(t.k=='slow'&&s<6);
const subs=t=>`<section class="panel subs"><h3>${ico('cc')}Subtitles</h3><p>${langs.join(' and ')} download${langs.length>1?'':'s'} automatically for everything. Need another language?</p><div class=line>${langSel('sublang')}<button class="btn sec" data-subs="${t.k}">${show(t)?`Download for ${nS(t)>1?'all '+nS(t)+' seasons':'the whole season'}`:'Download'}</button></div>${show(t)?`<ul class=cover>${Object.entries(t.seasons).map(([s,n])=>`<li><span>Season ${s}</span><div class=bar><i style="width:${got(t,s)?100:0}%"></i></div><small>${got(t,s)?n:0} of ${n}</small></li>`).join('')}</ul>`:''}</section>`;
const eps=t=>show(t)?`<section class=eps><div class=ehead><h3>Episodes</h3><div class=seas>${Object.keys(t.seasons).map((s,i)=>`<button class="${i?'':'on'}" data-pick>Season ${s}</button>`).join('')}</div></div><ol>${t.eps.map(([n,name,o])=>`<li data-go="player-${t.k}"><span class=n>${n}</span><span class=still><img src="${t.b}" alt="" style="object-position:${(n*37)%100}% 50%;transform:scale(${1.3+(n%4)*.25})"></span><span class=et><b>${esc(name)}</b><small>${esc(o)}${o.length>148?'…':''}</small></span><span class=cc>${ico('cc')}TR, EN</span></li>`).join('')}</ol></section>`:'';
const sw=(id,l,on=1,h='')=>`<label class=sw for=${id}><span>${l}${h?`<small>${h}</small>`:''}</span><input type=checkbox id=${id} ${on?'checked':''}></label>`;
const num=(id,o)=>`<select id=${id} aria-label="${id}">${o.map(x=>`<option>${x}</option>`).join('')}</select>`;
const A={
 services:()=>`<section class="panel services"><h3>Connections</h3><ul>${[['Radarr','Movies','Connected'],['Sonarr','Shows','Connected'],['qBittorrent','3 active','18.8 MB/s'],['ADM','Built in','1 search running']].map(s=>`<li><b>${s[0]}</b><span>${s[1]}</span><small class=ok>${s[2]}</small></li>`).join('')}</ul></section>`,
 queue:()=>`<section class="panel queue"><h3>Downloads</h3><div class=jobs>${jobs()}</div></section>`,
 rules:()=>`<section class="panel rules"><h3>When ADM takes over</h3><p class=sent>If speed stays under ${num('minspeed',['500 KB/s','250 KB/s','1 MB/s','2 MB/s'])} for ${num('mintime',['30 minutes','10 minutes','1 hour'])}, or nothing is found within ${num('notfound',['2 hours','30 minutes','1 day'])}, ADM looks for a better copy.</p>${sw('giveback','Hand back if ADM finds nothing better',1,'The download continues in qBittorrent')}${sw('keepboth','Keep the slow download running meanwhile',1)}</section>`,
 subs:()=>`<section class="panel asubs"><h3>Subtitles for everything</h3><div class=chips>${langs.map(l=>`<button class=chip data-unlang="${l}" aria-label="Remove ${l}">${l}<span>×</span></button>`).join('')}<span class=line>${langSel('addlang')}<button class="btn sec" data-addlang>${ico('plus')}Add</button></span></div>${sw('subnew','Download with every new title')}<button class="btn sec" data-toast="Checking 15 titles for missing subtitles">Fill in the whole library</button></section>`,
 play:()=>`<section class="panel play"><h3>Playback</h3>${sw('gpu','Transcode on the GPU',1,'Intel Quick Sync, 2 streams right now')}${sw('intro','Find intros and credits',1,'Runs when an episode is added')}<label class=sw for=skipmode><span>When an intro starts</span>${num('skipmode',['Show a skip button','Skip automatically','Do nothing'])}</label></section>`,
 people:()=>`<section class="panel people"><h3>People</h3><ul>${users.map(u=>`<li><i class=av>${esc(u[0][0])}</i><b>${esc(u[0])}</b><span>${u[1]}</span><small>${esc(u[2])}</small></li>`).join('')}</ul><form data-adduser><input id=newname placeholder="Username" aria-label="Username" autocomplete=off><input id=newpass type=password placeholder="Password" aria-label="Password" autocomplete=new-password><button class="btn sec">Create account</button></form></section>`};
const tabs=v=>`<nav class=tabs>${['home','discover',...(member?[]:['admin'])].map(x=>`<a href="#${x}" ${v==x?'aria-current=page':''}>${x[0].toUpperCase()+x.slice(1)}</a>`).join('')}</nav>`;
const brand='<a class=brand href="#home">kopyo</a>';
const me=()=>`<button class=me data-who title="Switch between the admin and a member account"><i class=av>${member?'D':'S'}</i><span>${member?'Deniz':'Alex'}</span></button>`;
const search=(p='Search movies and shows')=>`<label class=search for=q>${ico('search')}<input id=q placeholder="${p}" autocomplete=off></label>`;
const player=t=>`<main class=player><img class=bg src="${t.b}" alt=""><header><button class=round data-back aria-label="Back">${ico('back')}</button><div><b>${esc(t.title)}</b><small>${show(t)?'S1 E1, '+esc(t.eps[0][1]):t.year}</small></div></header><button class="btn skip" data-skip>${show(t)?'Skip intro':'Skip recap'}</button><footer><div class=time><span id=now>1:12</span><div class=track><i class=seg style="left:1%;width:4%"></i><i class=seg style="left:93%;width:7%"></i><i class=fill id=fill style="width:2.4%"></i></div><span>${t.run}</span></div><div class=ctl><button class=round data-toggle aria-label="Pause">${ico('pause')}</button><button class=round aria-label="Volume">${ico('vol')}</button><span class=tech>4K to 1080p on the GPU</span><button class="btn sec" data-cc>${ico('cc')}${langs[0]||'Off'}</button><button class=round aria-label="Full screen">${ico('full')}</button></div></footer></main>`;
const setup=()=>`<main class=setup><img class=bg src="${T.dark.b}" alt=""><form data-setup><span class=brand>kopyo</span><h1>Create the admin account</h1><p>You're the first one here, so this account runs the server. You can add everyone else later.</p><label for=su>Username</label><input id=su autocomplete=username value="alex"><label for=sp>Password</label><input id=sp type=password autocomplete=new-password><button class="btn pri">Create account</button></form></main>`;
let tt;const toast=m=>{let e=$('#toast');if(!e){e=document.createElement('div');e.id='toast';e.setAttribute('role','status');document.body.append(e)}e.textContent=m;e.classList.add('on');clearTimeout(tt);tt=setTimeout(()=>e.classList.remove('on'),3200)};
let last='home';
const draw=(keep)=>{let h=location.hash.slice(1)||'home';if(h=='admin'&&member)h='home';const [v,k]=h.split('-'),t=T[k],y=scrollY;
 document.body.dataset.view=v;document.title='Kopyo '+D.name;
 $('#app').innerHTML=v=='player'&&t?player(t):v=='setup'?setup():v=='title'&&t?D.title(t):v=='discover'?D.discover():v=='admin'?D.admin():D.home();
 if(v!='player'&&v!='title')last=h;scrollTo(0,keep===true?y:0);D.after?.(v,t)};
// A request walks the whole route on a fast clock so the hand-over can be seen.
const get=k=>{const t=T[k],r={k,s:show(t)?'All seasons':'',where:0,pct:0,rate:'',note:`Sent to ${arr(t)}`};Q.unshift(r);toast(`${t.title} sent to ${arr(t)}`);draw(true);
 const S=[[1800,{where:1,pct:6,rate:'5.2 MB/s',note:'Downloading'}],[3600,{pct:11,rate:'38 KB/s',note:'Slowing down'}],[5800,{where:2,note:'Too slow, so ADM is looking for a better copy',rate:''}],[9000,{pct:58,note:'ADM found a faster copy',rate:'22 MB/s'}],[11500,{where:3,pct:100,rate:'',note:'Filing into your library'}]];
 S.forEach(([ms,p])=>setTimeout(()=>{Object.assign(r,p);if(p.where==2)toast('Too slow in qBittorrent. ADM is taking over');if(!/player|setup/.test(location.hash)&&!/INPUT|SELECT/.test(document.activeElement?.tagName))draw(true)},ms));
 setTimeout(()=>{Q.splice(Q.indexOf(r),1);lib.add(k);toast(`${t.title} is ready to watch`);if(!/player|setup/.test(location.hash))draw(true)},14000)};
document.addEventListener('click',e=>{const b=e.target.closest('[data-get],[data-subs],[data-addlang],[data-unlang],[data-toast],[data-who],[data-pick],[data-skip],[data-back],[data-toggle],[data-cc],[data-go]');if(!b)return;const d=b.dataset;
 if(d.get)get(d.get);else if(d.subs)toast(`Getting ${$('#sublang').value} subtitles for ${show(T[d.subs])?nE(T[d.subs])+' episodes':T[d.subs].title}`);
 else if('addlang'in d){const l=$('#addlang').value;if(!langs.includes(l))langs.push(l);draw(true);toast(`${l} will download for every title`)}
 else if(d.unlang){langs=langs.filter(l=>l!=d.unlang);draw(true)}
 else if(d.toast)toast(d.toast);else if('who'in d){member=!member;toast(member?'Viewing as Deniz, a member. No Admin tab':'Viewing as Alex, the admin');draw()}
 else if('pick'in d){for(const x of b.parentNode.children)x.classList.toggle('on',x==b);D.pick?.(b)}
 else if('skip'in d){$('#fill').style.width='5%';$('#now').textContent='2:41';b.remove()}
 else if('back'in d)location.hash=last;else if('toggle'in d){const p=b.innerHTML.includes('M8 5');b.innerHTML=ico(p?'play':'pause')}
 else if('cc'in d){const o=[...langs,'Off'];b.innerHTML=ico('cc')+o[(o.indexOf(b.textContent)+1)%o.length]}
 else if(d.go)location.hash=d.go});
document.addEventListener('submit',e=>{e.preventDefault();if('adduser'in e.target.dataset){const n=$('#newname').value.trim();if(!n)return toast('Enter a username');if($('#newpass').value.length<8)return toast('Use a password of at least 8 characters');users.push([n,'Member','Not signed in yet']);draw(true);toast(`Account created for ${n}`)}else{location.hash='home'}});
document.addEventListener('input',e=>{if(e.target.id!='q')return;const v=e.target.value.toLowerCase();document.querySelectorAll('[data-t]').forEach(x=>x.hidden=!T[x.dataset.t].title.toLowerCase().includes(v));document.body.classList.toggle('searching',!!v)});
addEventListener('hashchange',draw);
window.K={T,Q,lib,watching,show,meta,action,poster,wide,job,jobs,route,subs,eps,A,tabs,brand,me,search,ico,logo,esc,q,arr,nS,nE,all:Object.values(T),movies:Object.values(T).filter(t=>!show(t)),shows:Object.values(T).filter(show),inLib:()=>Object.values(T).filter(t=>lib.has(t.k)),out:()=>Object.values(T).filter(t=>!lib.has(t.k)),start:draw,$};
}
