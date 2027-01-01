UI_CSS = """
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#0b1220;
color:#e2e8f0;margin:0;padding:0;line-height:1.55}
.wrap{max-width:1040px;margin:0 auto;padding:18px}
nav{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;
background:#162033;border:1px solid #26354d;padding:12px 16px;border-radius:12px;margin-bottom:18px}
.nav-links{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
nav a{color:#cbd5e1;text-decoration:none;font-weight:600;padding:7px 11px;border-radius:8px;
font-size:14px;transition:background .15s}
nav a:hover{background:#24334d;color:#fff}
nav a.active{background:#2563eb;color:#fff;box-shadow:0 0 0 1px #60a5fa}
.card{background:#162033;border:1px solid #26354d;border-radius:12px;padding:18px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;
align-items:stretch;margin-bottom:16px}
.grid .card{margin-bottom:0;display:flex;flex-direction:column;height:100%}
.grid-4{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;align-items:end}
.badge{display:inline-block;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700}
.ok{background:#065f46;color:#d1fae5}.warn{background:#92400e;color:#fef3c7}
.danger{background:#991b1b;color:#fee2e2}.info{background:#1e40af;color:#dbeafe}
button,.btn{background:#2563eb;color:#fff;border:none;border-radius:8px;padding:9px 14px;
font-weight:600;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
button:hover,.btn:hover{filter:brightness(1.1)}
.btn-sm{padding:5px 10px;font-size:12px;border-radius:6px}
.btn-danger{background:#dc2626}.btn-warn{background:#d97706}.btn-ok{background:#059669}
.btn-ghost{background:#334155;color:#e2e8f0}
input:not([type='checkbox']):not([type='radio']),select,textarea{width:100%;padding:9px 11px;
margin:6px 0 12px;border-radius:8px;border:1px solid #3b4f6e;background:#0b1220;color:#f8fafc}
.check-row{display:flex;align-items:center;gap:8px;margin:8px 0;cursor:pointer;font-size:14px}
.check-row input[type='checkbox']{width:18px;height:18px;margin:0;accent-color:#2563eb}
.preset-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;
margin-bottom:16px}
.preset-card{background:#162033;border:2px solid #26354d;border-radius:12px;padding:14px;
cursor:pointer;transition:border-color .15s,background .15s;position:relative}
.preset-card.selected{border-color:#3b82f6;background:#1b2a47}
.preset-badge{display:none;position:absolute;top:10px;right:10px;background:#2563eb;color:#fff;
font-size:11px;padding:2px 8px;border-radius:999px;font-weight:700}
.preset-card.selected .preset-badge{display:inline-block}
.quick-row{display:flex;gap:8px;flex-wrap:wrap;margin:4px 0 12px}
.stepper{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;
margin-top:10px}
.step-item{background:#0f172a;border:1px solid #26354d;border-radius:10px;padding:12px;
text-decoration:none;color:#e2e8f0;display:block}
.step-item:hover{border-color:#3b82f6}
table{width:100%;border-collapse:collapse;font-size:14px}
.table-scroll{overflow-x:auto}
th,td{padding:9px 10px;border-bottom:1px solid #26354d;text-align:left;white-space:nowrap}
.flash{padding:12px 16px;border-radius:8px;margin-bottom:14px;font-weight:600}
.hint{font-size:12px;color:#94a3b8;margin:-8px 0 10px}
.tip-wrap{position:relative;display:inline-flex;align-items:center;margin-left:4px}
.tip-icon{display:inline-flex;align-items:center;justify-content:center;width:17px;height:17px;
border-radius:50%;background:#334155;color:#e2e8f0;font-size:11px;font-weight:700;cursor:help}
.tip-box{display:none;position:absolute;bottom:125%;left:50%;transform:translateX(-50%);
width:240px;background:#020617;color:#f8fafc;border:1px solid #475569;padding:8px 10px;
border-radius:8px;font-size:12px;font-weight:400;z-index:30;box-shadow:0 8px 24px rgba(0,0,0,.5)}
.tip-wrap:hover .tip-box,.tip-wrap:focus-within .tip-box{display:block}
details.dev-details{margin-top:auto;padding-top:10px;border-top:1px dashed #334155;font-size:13px}
details.dev-details summary{cursor:pointer;color:#93c5fd;font-weight:600}
.toast-box{position:fixed;top:18px;right:18px;z-index:100;display:flex;flex-direction:column;
gap:8px;max-width:360px}
.toast{padding:12px 15px;border-radius:10px;font-weight:600;box-shadow:0 10px 30px rgba(0,0,0,.4)}
.modal-bg{display:none;position:fixed;inset:0;background:rgba(2,6,23,.78);z-index:90;
align-items:center;justify-content:center;padding:16px}
.modal-bg.open{display:flex}
.modal-card{background:#162033;border:1px solid #dc2626;border-radius:14px;max-width:440px;
width:100%;padding:20px}
.chart-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.chart-toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0}
.chart-toolbar input,.chart-toolbar select{width:auto;min-width:165px;margin:0;padding:6px 10px}
.tf-group{display:flex;gap:6px;flex-wrap:wrap}
.chart-wrap{width:100%;background:#0b1220;border:1px solid #26354d;border-radius:10px;padding:8px}
#dtc-candle-canvas{display:block;width:100%;height:auto;max-height:320px}
.hud-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;
margin-bottom:16px;align-items:stretch}
.hud-grid .card{margin-bottom:0;display:flex;flex-direction:column;height:100%}
.fgi-gauge-wrap{display:flex;justify-content:center;align-items:center;padding:2px 0}
.dd-track{width:100%;height:14px;background:#0b1220;border:1px solid #26354d;
border-radius:999px;overflow:hidden;margin-top:10px}
.dd-fill{height:100%;border-radius:999px;transition:width .25s}
.dd-fill.ok{background:#10b981}.dd-fill.warn{background:#f59e0b}.dd-fill.danger{background:#ef4444}
.countdown-val{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:26px;
font-weight:700;letter-spacing:.5px;color:#f8fafc;margin-top:10px}
@media(max-width:640px){.wrap{padding:12px}nav{padding:10px}.grid-4{grid-template-columns:1fr}}
"""

UI_JS = """
(function(){
  const dirtyForms=new Set();
  const toastHost=document.getElementById('dtc-toasts');
  function showToast(msg,ok){
    if(!toastHost)return;
    const el=document.createElement('div');
    el.className='toast '+(ok?'ok':'danger');
    el.textContent=msg;
    toastHost.appendChild(el);
    setTimeout(()=>{el.remove();},5000);
  }
  document.querySelectorAll('form').forEach((f)=>{
    f.addEventListener('input',()=>{dirtyForms.add(f);});
  });
  const langBtn=document.getElementById('dtc-lang-switch');
  if(langBtn){
    langBtn.addEventListener('click',(ev)=>{
      const nextLang=langBtn.dataset.nextLang||'id';
      try{localStorage.setItem('dtc_lang',nextLang);}catch(_e){}
      if(dirtyForms.size>0&&!window.confirm(langBtn.dataset.dirtyWarn||'Discard unsaved edits?')){
        ev.preventDefault();
      }
    });
  }
  async function postAjaxForm(form){
    const fd=new FormData(form);
    const body=new URLSearchParams();
    fd.forEach((v,k)=>body.append(k,String(v)));
    const csrf=form.querySelector("input[name='csrf_token']");
    const headers={'Accept':'application/json','X-Requested-With':'fetch'};
    if(csrf)headers['X-CSRF-Token']=csrf.value;
    try{
      const res=await fetch(form.action,{
        method:'POST',headers:headers,body:body,credentials:'same-origin'
      });
      const ct=(res.headers.get('content-type')||'');
      if(ct.includes('application/json')){
        const data=await res.json();
        showToast(data.message||data.error||'Done',res.ok);
        if(res.ok&&data.redirect){setTimeout(()=>{window.location.href=data.redirect;},650);}
        if(res.ok&&data.reload){setTimeout(()=>{window.location.reload();},650);}
        if(res.ok&&data.summary_text){
          const box=document.getElementById('risk-preview-banner');
          if(box)box.textContent=data.summary_text;
        }
        return;
      }
      if(!res.ok){
        const txt=await res.text();
        showToast('Error '+res.status+': '+txt.replace(/<[^>]+>/g,'').slice(0,120),false);
        return;
      }
      window.location.reload();
    }catch(_err){
      showToast('Koneksi lokal terputus / Local connection error',false);
    }
  }
  document.querySelectorAll("form[data-ajax='true']").forEach((form)=>{
    form.addEventListener('submit',(ev)=>{
      ev.preventDefault();
      const confirmMsg=form.dataset.confirm;
      if(confirmMsg&&!window.confirm(confirmMsg))return;
      postAjaxForm(form);
    });
  });
  const killOpen=document.getElementById('btn-open-kill-modal');
  const killModal=document.getElementById('dtc-kill-modal');
  const killCancel=document.getElementById('btn-cancel-kill');
  const killForm=document.getElementById('form-kill-confirm');
  if(killOpen&&killModal){
    killOpen.addEventListener('click',()=>killModal.classList.add('open'));
  }
  if(killCancel&&killModal){
    killCancel.addEventListener('click',()=>killModal.classList.remove('open'));
  }
  if(killForm&&killModal){
    killForm.addEventListener('submit',(ev)=>{
      ev.preventDefault();
      killModal.classList.remove('open');
      postAjaxForm(killForm);
    });
  }
  const copyBtn=document.getElementById('btn-copy-ip');
  const ipCode=document.getElementById('dtc-public-ip');
  if(copyBtn&&ipCode){
    copyBtn.addEventListener('click',async()=>{
      const ipText=(ipCode.dataset.ip||ipCode.textContent||'').trim();
      try{
        await navigator.clipboard.writeText(ipText);
        const orig=copyBtn.textContent;
        copyBtn.textContent=copyBtn.dataset.copied||'Copied!';
        setTimeout(()=>{copyBtn.textContent=orig;},1800);
      }catch(_e){
        showToast(ipText,true);
      }
    });
  }
  const venuesDataEl=document.getElementById('dtc-venues-json');
  const exchSelect=document.getElementById('onboarding-exchange-select');
  if(venuesDataEl&&exchSelect){
    const venuesMap=JSON.parse(venuesDataEl.textContent||'{}');
    const authSel=document.getElementById('onboarding-auth-select');
    const authHint=document.getElementById('onboarding-auth-hint');
    const passWrap=document.getElementById('onboarding-passphrase-wrap');
    const listEl=document.getElementById('onboarding-checklist');
    const titleEl=document.getElementById('onboarding-guide-title');
    function syncVenueUI(){
      const info=venuesMap[exchSelect.value];
      if(!info)return;
      if(titleEl)titleEl.textContent=info.display_name;
      if(listEl){
        listEl.innerHTML='';
        info.checklist.forEach((line)=>{
          const li=document.createElement('li');
          li.textContent=line;
          listEl.appendChild(li);
        });
      }
      if(authSel&&info.recommended_auth)authSel.value=info.recommended_auth;
      if(authHint)authHint.textContent=info.auth_hint||'';
      if(passWrap)passWrap.style.display=info.requires_passphrase?'block':'none';
    }
    exchSelect.addEventListener('change',syncVenueUI);
    syncVenueUI();
  }
  const eqInput=document.getElementById('risk-equity-input');
  const rpInput=document.getElementById('risk-pct-input');
  const levInput=document.getElementById('risk-lev-input');
  const highBox=document.getElementById('risk-high-lev-wrap');
  const liveBox=document.getElementById('risk-preview-banner');
  function updateRiskClientPreview(){
    if(!eqInput||!rpInput||!levInput)return;
    const eq=parseFloat(eqInput.value)||0;
    const pct=parseFloat(rpInput.value)||0;
    const lev=parseFloat(levInput.value)||0;
    const highRisk=(lev>5||pct>3);
    const warnRisk=(lev>3||pct>2);
    if(highBox)highBox.style.display=highRisk?'flex':'none';
    if(liveBox&&eq>0&&pct>0&&lev>0){
      const isId=(document.documentElement.lang||'id').toLowerCase()==='id';
      const loss=(eq*(pct/100)).toFixed(2);
      const idr=Math.round(parseFloat(loss)*16000).toLocaleString('id-ID');
      const liq=(100/lev).toFixed(1);
      if(highRisk){
        liveBox.className='flash danger';
        liveBox.textContent=isId
          ?('RISIKO TINGGI ('+pct+'% / '+lev+'x): Rugi maks $'+loss+' (~Rp'+idr+') | '+
            'gerak ~'+liq+'% bisa likuidasi!')
          :('HIGH RISK ('+pct+'% / '+lev+'x): Est. Max Loss $'+loss+' (~Rp'+idr+') | '+
            '~'+liq+'% move risks liquidation!');
      }else if(warnRisk){
        liveBox.className='flash warn';
        liveBox.textContent=isId
          ?('HATI-HATI ('+pct+'% / '+lev+'x): Rugi maks $'+loss+' (~Rp'+idr+') | '+
            'jarak likuidasi ~'+liq+'%.')
          :('CAUTION ('+pct+'% / '+lev+'x): Est. Max Loss $'+loss+' (~Rp'+idr+') | '+
            '~'+liq+'% approx. liquidation buffer.');
      }else{
        liveBox.className='flash ok';
        liveBox.textContent=isId
          ?('AMAN ('+lev+'x): Rugi maks $'+loss+' (~Rp'+idr+', '+pct+'%).')
          :('SAFE ('+lev+'x): Est. Max Loss $'+loss+' (~Rp'+idr+', '+pct+'%).');
      }
    }
  }
  document.querySelectorAll('.preset-card').forEach((card)=>{
    card.addEventListener('click',()=>{
      document.querySelectorAll('.preset-card').forEach((c)=>c.classList.remove('selected'));
      card.classList.add('selected');
      if(rpInput)rpInput.value=card.dataset.pct||'0.5';
      if(levInput)levInput.value=card.dataset.lev||'3';
      updateRiskClientPreview();
    });
  });
  document.querySelectorAll('.quick-pct-btn').forEach((btn)=>{
    btn.addEventListener('click',()=>{
      if(rpInput)rpInput.value=btn.dataset.val||'0.5';
      updateRiskClientPreview();
    });
  });
  document.querySelectorAll('.quick-lev-btn').forEach((btn)=>{
    btn.addEventListener('click',()=>{
      if(levInput)levInput.value=btn.dataset.val||'3';
      updateRiskClientPreview();
    });
  });
  [eqInput,rpInput,levInput].forEach((el)=>{
    if(el)el.addEventListener('input',updateRiskClientPreview);
  });
  if(highBox&&levInput&&rpInput){
    const initHigh=((parseFloat(levInput.value)||0)>5||(parseFloat(rpInput.value)||0)>3);
    highBox.style.display=initHigh?'flex':'none';
  }
  const runModeSel=document.getElementById('dtc-runner-mode');
  const runMainWrap=document.getElementById('dtc-runner-mainnet-wrap');
  const runBadge=document.getElementById('dtc-runner-badge');
  const runSum=document.getElementById('dtc-runner-summary');
  const runErr=document.getElementById('dtc-runner-err');
  if(runModeSel&&runMainWrap){
    function syncRunnerMode(){
      runMainWrap.style.display=runModeSel.value==='live'?'flex':'none';
    }
    runModeSel.addEventListener('change',syncRunnerMode);
    syncRunnerMode();
  }
  if(runBadge&&runSum){
    async function pollRunnerStatus(){
      try{
        const res=await fetch('/api/runner/status',{credentials:'same-origin'});
        if(!res.ok)return;
        const st=await res.json();
        const isId=(document.documentElement.lang||'id').toLowerCase()==='id';
        runBadge.className='badge '+(st.running?'ok':'info');
        runBadge.textContent=st.running?(isId?'AKTIF':'ACTIVE'):(isId?'SIAP':'IDLE');
        let line=(isId?'Siklus selesai: ':'Cycles completed: ')+(st.cycles_completed||0);
        if(st.last_step){
          const ls=st.last_step;
          const posLen=Array.isArray(ls.open_positions)?ls.open_positions.length:0;
          line+=' | '+ls.symbol+' '+ls.regime+' -> '+ls.action+' (score '+ls.score.toFixed(1)+')'
            +' | filled: '+(ls.filled_orders||0)+' | open_pos: '+posLen;
        }
        runSum.textContent=line;
        if(runErr)runErr.textContent=st.last_error||'';
      }catch(_err){}
    }
    setInterval(pollRunnerStatus,5000);
  }
  const sampleBtn=document.getElementById('btn-load-sample-csv');
  const csvArea=document.getElementById('backtest-csv-input');
  if(sampleBtn&&csvArea){
    sampleBtn.addEventListener('click',()=>{
      const lines=['timestamp,open,high,low,close,volume,funding_rate'];
      let p=50000;
      const start=Date.UTC(2026,5,1,0,0,0);
      for(let i=0;i<120;i++){
        const ts=new Date(start+i*3600000).toISOString();
        const drift=(i%40<30)?125:-85;
        const c=p+drift+Math.sin(i*0.8)*25;
        const h=Math.max(p,c)+75;
        const l=Math.min(p,c)-75;
        lines.push(
          ts+','+p.toFixed(2)+','+h.toFixed(2)+','+l.toFixed(2)+','+c.toFixed(2)+',150,0.0001'
        );
        p=c;
      }
      csvArea.value=lines.join('\\n');
      showToast(sampleBtn.dataset.loaded||'Sample CSV loaded (120 1H bars)!',true);
    });
  }
  document.querySelectorAll('.bt-preset-btn').forEach((btn)=>{
    btn.addEventListener('click',()=>{
      const setVal=(id,val)=>{const el=document.getElementById(id);if(el)el.value=val;};
      setVal('bt-train',btn.dataset.train||'60');
      setVal('bt-gap',btn.dataset.gap||'4');
      setVal('bt-test',btn.dataset.test||'25');
      setVal('bt-seal',btn.dataset.seal||'15');
      showToast('Preset: '+btn.textContent,true);
    });
  });
  const canvas=document.getElementById('dtc-candle-canvas');
  if(canvas&&canvas.getContext){
    const ctx=canvas.getContext('2d');
    const symSel=document.getElementById('dtc-chart-symbol');
    const symList=document.getElementById('dtc-chart-symbols-list');
    const exSel=document.getElementById('dtc-chart-exchange');
    const statusEl=document.getElementById('dtc-chart-status');
    const refreshBtn=document.getElementById('dtc-chart-refresh');
    const overlayEl=document.getElementById('dtc-chart-overlay');
    const gaugeWrap=document.getElementById('dtc-fgi-gauge-wrap');
    const regimeBadge=document.getElementById('dtc-hud-regime-badge');
    const hudAdvice=document.getElementById('dtc-hud-advice');
    const overlay=overlayEl?JSON.parse(overlayEl.textContent||'{}'):{};
    const initOverlaySym=(symSel?symSel.value:'').trim().toUpperCase();
    let activeTf=canvas.dataset.defaultTf||'15m';
    function normSymLocal(s){
      const c=(s||'').trim().toUpperCase().replace(/[_-]/g,'/');
      if(!c)return '';
      if(c.includes(':'))return c;
      if(c.includes('/'))return c+':USDT';
      return (c.endsWith('USDT')&&c.length>4?c.slice(0,-4):c)+'/USDT:USDT';
    }
    function fmtPrice(pv){
      if(pv>=100)return pv.toFixed(1);
      if(pv>=1)return pv.toFixed(3);
      if(pv>=0.01)return pv.toFixed(5);
      return pv.toFixed(8);
    }
    function drawEmpty(msg){
      ctx.fillStyle='#0b1220';
      ctx.fillRect(0,0,canvas.width,canvas.height);
      ctx.fillStyle='#94a3b8';
      ctx.font='13px system-ui,sans-serif';
      ctx.textAlign='center';
      ctx.fillText((msg||'No candle data available').slice(0,95),canvas.width/2,canvas.height/2);
    }
    function drawCandles(candles,errMsg,activeSym){
      const w=canvas.width;const h=canvas.height;
      const padL=12;const padR=88;const padT=18;const padB=24;
      const plotW=w-padL-padR;const plotH=h-padT-padB;
      ctx.fillStyle='#0b1220';
      ctx.fillRect(0,0,w,h);
      if(!candles||!candles.length){drawEmpty(errMsg||'No candle data available');return;}
      let minP=Infinity;let maxP=-Infinity;
      candles.forEach((c)=>{
        if(c.low<minP)minP=c.low;
        if(c.high>maxP)maxP=c.high;
      });
      const showOverlay=(
        !activeSym||!initOverlaySym||normSymLocal(activeSym)===normSymLocal(initOverlaySym)
      );
      const ovKeys=[
        ['entry','#3b82f6','ENTRY'],
        ['tp','#22c55e','TP'],
        ['sl','#ef4444','SL'],
        ['mark_price','#f59e0b','MARK']
      ];
      if(showOverlay){
        ovKeys.forEach(([k])=>{
          const v=overlay[k];
          if(typeof v==='number'&&isFinite(v)&&v>0){
            if(v>=minP*0.8&&v<=maxP*1.2){
              if(v<minP)minP=v;
              if(v>maxP)maxP=v;
            }
          }
        });
      }
      const span=Math.max(maxP-minP,maxP*0.001,1e-12);
      const lo=minP-span*0.08;const hi=maxP+span*0.08;
      const yOf=(p)=>padT+plotH-((p-lo)/(hi-lo))*plotH;
      ctx.strokeStyle='#1e293b';ctx.lineWidth=1;
      ctx.font='11px ui-monospace,monospace';ctx.fillStyle='#94a3b8';ctx.textAlign='left';
      for(let i=0;i<=4;i++){
        const pv=lo+((hi-lo)*i)/4;
        const y=yOf(pv);
        ctx.beginPath();ctx.moveTo(padL,y);ctx.lineTo(w-padR,y);ctx.stroke();
        ctx.fillText(fmtPrice(pv),w-padR+6,y+4);
      }
      const step=plotW/candles.length;
      const bodyW=Math.max(2,step*0.64);
      candles.forEach((c,idx)=>{
        const cx=padL+idx*step+step/2;
        const up=c.close>=c.open;
        const col=up?'#10b981':'#ef4444';
        ctx.strokeStyle=col;ctx.fillStyle=col;ctx.lineWidth=1.2;
        ctx.beginPath();ctx.moveTo(cx,yOf(c.high));ctx.lineTo(cx,yOf(c.low));ctx.stroke();
        const yO=yOf(c.open);const yC=yOf(c.close);
        const top=Math.min(yO,yC);const bh=Math.max(1.5,Math.abs(yC-yO));
        ctx.fillRect(cx-bodyW/2,top,bodyW,bh);
      });
      const lastP=candles[candles.length-1].close;
      const ly=yOf(lastP);
      ctx.save();ctx.setLineDash([4,4]);ctx.strokeStyle='#cbd5e1';
      ctx.beginPath();ctx.moveTo(padL,ly);ctx.lineTo(w-padR,ly);ctx.stroke();
      ctx.restore();
      if(showOverlay){
        ovKeys.forEach(([k,color,label])=>{
          const v=overlay[k];
          if(typeof v!=='number'||!isFinite(v)||v<=0)return;
          const y=Math.max(padT,Math.min(padT+plotH,yOf(v)));
          ctx.save();ctx.setLineDash([6,4]);ctx.strokeStyle=color;ctx.lineWidth=1.5;
          ctx.beginPath();ctx.moveTo(padL,y);ctx.lineTo(w-padR,y);ctx.stroke();
          ctx.restore();
          ctx.fillStyle=color;ctx.fillRect(padL+4,y-14,44,13);
          ctx.fillStyle='#020617';ctx.font='bold 9px system-ui,sans-serif';
          ctx.fillText(label,padL+8,y-4);
        });
      }
      ctx.fillStyle='#64748b';ctx.font='10px ui-monospace,monospace';ctx.textAlign='center';
      const firstTs=new Date(candles[0].timestamp_ms).toISOString().slice(11,16);
      const lastTs=new Date(candles[candles.length-1].timestamp_ms).toISOString().slice(11,16);
      ctx.fillText(firstTs+'Z',padL+24,h-6);
      ctx.fillText(lastTs+'Z',w-padR-24,h-6);
    }
    async function loadHud(rawSym,exch){
      if(!gaugeWrap&&!regimeBadge&&!hudAdvice)return;
      const lang=(document.documentElement.lang||'id').toLowerCase();
      const qs=new URLSearchParams({
        symbol:rawSym,exchange_id:exch,timeframe:activeTf,lang:lang
      });
      try{
        const res=await fetch('/api/market/hud?'+qs.toString(),{credentials:'same-origin'});
        if(!res.ok)return;
        const data=await res.json();
        if(gaugeWrap&&typeof data.gauge_svg==='string'){
          const doc=new DOMParser().parseFromString(data.gauge_svg,'image/svg+xml');
          const svgEl=doc.documentElement;
          if(svgEl&&svgEl.tagName.toLowerCase()==='svg'){
            gaugeWrap.replaceChildren(document.importNode(svgEl,true));
          }
        }
        if(regimeBadge&&data.regime)regimeBadge.textContent=data.regime;
        if(hudAdvice&&data.advice)hudAdvice.textContent=data.advice;
      }catch(_err){}
    }
    async function loadSymbols(){
      if(!symList||!exSel)return;
      const qs=new URLSearchParams({exchange_id:exSel.value||'binanceusdm'});
      try{
        const res=await fetch('/api/market/symbols?'+qs.toString(),{credentials:'same-origin'});
        if(!res.ok)return;
        const data=await res.json();
        const syms=Array.isArray(data.symbols)?data.symbols:[];
        if(!syms.length)return;
        symList.innerHTML='';
        syms.forEach((s)=>{
          const opt=document.createElement('option');
          opt.value=String(s);
          symList.appendChild(opt);
        });
      }catch(_err){}
    }
    async function loadCandles(){
      const rawSym=(symSel?symSel.value:'BTC/USDT:USDT').trim()||'BTC/USDT:USDT';
      const exch=exSel?exSel.value:'binanceusdm';
      const qs=new URLSearchParams({symbol:rawSym,exchange_id:exch,timeframe:activeTf,limit:'80'});
      try{
        const res=await fetch('/api/market/candles?'+qs.toString(),{credentials:'same-origin'});
        if(!res.ok){
          let msg='Unable to load candles';
          try{const errData=await res.json();if(errData.error)msg=errData.error;}catch(_e){}
          if(statusEl){statusEl.className='badge danger';statusEl.textContent='HTTP '+res.status;}
          drawEmpty(msg);
          return;
        }
        const data=await res.json();
        if(symSel&&data.symbol&&document.activeElement!==symSel){symSel.value=data.symbol;}
        drawCandles(data.candles||[],data.error,data.symbol||rawSym);
        if(statusEl){
          const ok=(data.candles||[]).length>0;
          statusEl.className='badge '+(ok?(data.cached?'warn':'ok'):'danger');
          const tag=data.cached?'CACHED':(data.source==='unavailable'?'OFFLINE':'LIVE');
          statusEl.textContent=tag+' ('+activeTf+')';
        }
        loadHud(data.symbol||rawSym,exch);
      }catch(_err){
        if(statusEl){statusEl.className='badge danger';statusEl.textContent='OFFLINE';}
        drawEmpty('Offline - waiting for connection');
      }
    }
    document.querySelectorAll('.tf-btn').forEach((btn)=>{
      btn.addEventListener('click',()=>{
        activeTf=btn.dataset.tf||'15m';
        document.querySelectorAll('.tf-btn').forEach((b)=>{
          b.className='btn-sm tf-btn '+(b===btn?'btn-ok':'btn-ghost');
        });
        loadCandles();
      });
    });
    if(symSel){
      symSel.addEventListener('change',loadCandles);
      symSel.addEventListener('keydown',(ev)=>{
        if(ev.key==='Enter'){ev.preventDefault();loadCandles();}
      });
    }
    if(exSel){
      exSel.addEventListener('change',()=>{loadSymbols();loadCandles();});
    }
    if(refreshBtn)refreshBtn.addEventListener('click',loadCandles);
    loadSymbols();
    loadCandles();
    setInterval(loadCandles,10000);
  }
  const cdEl=document.getElementById('dtc-macro-countdown');
  if(cdEl&&cdEl.dataset.eventUtc){
    const targetMs=Date.parse(cdEl.dataset.eventUtc);
    function tickCountdown(){
      if(!isFinite(targetMs))return;
      const diffSec=Math.max(0,Math.floor((targetMs-Date.now())/1000));
      if(diffSec<=0){cdEl.textContent='LIVE / 00:00:00';return;}
      const d=Math.floor(diffSec/86400);
      const h=Math.floor((diffSec%86400)/3600);
      const m=Math.floor((diffSec%3600)/60);
      const s=diffSec%60;
      const pad=(n)=>String(n).padStart(2,'0');
      cdEl.textContent=(d>0?(d+'d '):'')+pad(h)+':'+pad(m)+':'+pad(s);
    }
    tickCountdown();
    setInterval(tickCountdown,1000);
  }
})();
"""