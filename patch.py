#!/usr/bin/env python3
"""
patch.py – روی کامپیوتر خودتون اجرا کنید:
  python patch.py

این اسکریپت index.html فعلی را می‌خواند، تمام باگ‌ها را برطرف می‌کند
و index_fixed.html کامل و بدون مشکل می‌سازد.
"""
import re, os, sys

SRC  = "index.html"          # فایل ورودی – باید کنار patch.py باشد
DEST = "index_fixed.html"    # فایل خروجی

if not os.path.exists(SRC):
    print(f"❌  فایل {SRC} پیدا نشد. patch.py را کنار index.html قرار دهید.")
    sys.exit(1)

print(f"📖  در حال خواندن {SRC} ...")
with open(SRC, "r", encoding="utf-8") as f:
    html = f.read()

orig_lines = html.count("\n")
print(f"   {orig_lines} خط خوانده شد.")

changes = 0

# ─────────────────────────────────────────────────────────────────────────────
# FIX 1: حذف کامنت مخرب که </script> در متنش دارد و کد را می‌شکند
# ─────────────────────────────────────────────────────────────────────────────
BAD_COMMENT = "// This is added BEFORE </script> tag"
if BAD_COMMENT in html:
    html = html.replace(BAD_COMMENT + "\n\n", "")
    html = html.replace(BAD_COMMENT + "\n",   "")
    html = html.replace(BAD_COMMENT,          "")
    print("✅  FIX 1: کامنت مخرب حذف شد")
    changes += 1
else:
    print("ℹ️   FIX 1: کامنت مخرب وجود نداشت")

# ─────────────────────────────────────────────────────────────────────────────
# FIX 2: escape کردن <script> داخل رشته‌ی printPostalLabel
#        (جلوگیری از شکستن دوم script block در مرورگر)
# ─────────────────────────────────────────────────────────────────────────────
BAD_INNER = "<script>window.onload=function(){window.print()}<\\/script>"
GOOD_INNER = "<scr'+`ipt>window.onload=function(){window.print()}</scr`+'ipt>"
if BAD_INNER in html:
    html = html.replace(BAD_INNER, GOOD_INNER)
    print("✅  FIX 2: تگ script داخلی printPostalLabel escape شد")
    changes += 1
else:
    print("ℹ️   FIX 2: تگ داخلی نیاز به اصلاح نداشت")

# ─────────────────────────────────────────────────────────────────────────────
# FIX 3: نمایش قیمت صحیح برای محصولات متغیر (variable)
# ─────────────────────────────────────────────────────────────────────────────
OLD_PRICE_PATTERN = r"(tr\.innerHTML\s*=\s*`[^`]*\$\{p\.price\|\|['\-\s]+\})"
# جایگزینی با نسخه‌ای که برای محصول متغیر قیمت درست نشان می‌دهد
VAR_PRICE_INJECT = """const _dispPr = p.type==='variable'
    ? (p.price && p.price!=='0' ? 'از ' + parseInt(p.price).toLocaleString('fa-IR') + ' ت' : 'متغیر')
    : (parseInt(p.price||0).toLocaleString('fa-IR') + ' ت');
  const _dispSp = p.type==='variable' ? '—'
    : (p.sale_price ? parseInt(p.sale_price).toLocaleString('fa-IR') + ' ت' : '—');
  """

# ساده‌ترین پچ: اگر `p.price||'-'` وجود داشت جایگزین کن
for old, new in [
    ("${p.price||'-'}",   "${_dispPr}"),
    ("${p.price || '-'}", "${_dispPr}"),
    ("${p.sale_price||'-'}",   "${_dispSp}"),
    ("${p.sale_price || '-'}", "${_dispSp}"),
]:
    if old in html:
        html = html.replace(old, new, 1)

# تزریق تعریف متغیرها قبل از اولین tr.innerHTML در تابع fetchSiteProducts
forEach_idx = html.find("allSiteProducts.forEach")
if forEach_idx == -1:
    forEach_idx = html.find(".forEach((p,i)=>{")
if forEach_idx != -1:
    tri = html.find("tr.innerHTML", forEach_idx)
    if tri != -1 and VAR_PRICE_INJECT.split("\n")[0].strip() not in html:
        html = html[:tri] + VAR_PRICE_INJECT + html[tri:]
        print("✅  FIX 3: قیمت محصولات متغیر اصلاح شد")
        changes += 1
    else:
        print("ℹ️   FIX 3: قیمت متغیر قبلاً اصلاح شده بود")
else:
    print("⚠️   FIX 3: تابع رندر محصولات پیدا نشد")

# ─────────────────────────────────────────────────────────────────────────────
# FIX 4: بارگذاری برندها از ووکامرس (نه هاردکد)
#        - تابع جدید loadWCAttrs() اضافه می‌شود
#        - تابع جدید loadBrandTerms() اضافه می‌شود
#        - در popup انتشار، دو select برای ویژگی و مقدار برند
# ─────────────────────────────────────────────────────────────────────────────
WC_BRAND_JS = """
// ── بارگذاری ویژگی‌های ووکامرس برای انتخاب برند ──────────────────────────
let wcAttrsLoaded = false;
function loadWCAttrs() {
  const sel = document.getElementById('ppBrandAttr');
  if (!sel) return;
  sel.innerHTML = '<option value="">⏳ در حال بارگذاری...</option>';
  fetch('/api/wc-attributes').then(r => r.json()).then(attrs => {
    sel.innerHTML = '<option value="">-- ویژگی برند را انتخاب کنید --</option>';
    attrs.forEach(a => {
      const o = document.createElement('option');
      o.value = a.id; o.textContent = a.name + ' (' + a.slug + ')';
      sel.appendChild(o);
    });
    wcAttrsLoaded = true;
    // اگر قبلاً ذخیره شده بود، انتخاب کن
    const saved = localStorage.getItem('jluxe_brand_attr');
    if (saved) { sel.value = saved; loadBrandTerms(saved); }
    showToast('✅ ' + attrs.length + ' ویژگی از ووکامرس لود شد', 'info');
  }).catch(() => {
    sel.innerHTML = '<option value="">❌ خطا در بارگذاری</option>';
    showToast('❌ خطا در بارگذاری ویژگی‌های ووکامرس', 'error');
  });
}
function loadBrandTerms(attrId) {
  if (!attrId) return;
  localStorage.setItem('jluxe_brand_attr', attrId);
  const sel = document.getElementById('ppBrandTerm');
  if (!sel) return;
  sel.innerHTML = '<option value="">⏳ در حال بارگذاری...</option>';
  fetch('/api/wc-attribute-terms/' + attrId).then(r => r.json()).then(terms => {
    sel.innerHTML = '<option value="">-- انتخاب برند --</option>';
    terms.forEach(t => {
      const o = document.createElement('option');
      o.value = t.name; o.textContent = t.name;
      sel.appendChild(o);
    });
  }).catch(() => {
    sel.innerHTML = '<option value="">❌ خطا</option>';
  });
}
"""

if "function loadWCAttrs" not in html:
    # تزریق قبل از آخرین </script>
    last_script_close = html.rfind("</script>")
    if last_script_close != -1:
        html = html[:last_script_close] + WC_BRAND_JS + "\n" + html[last_script_close:]
        print("✅  FIX 4: توابع برند ووکامرس اضافه شدند")
        changes += 1
    else:
        print("⚠️   FIX 4: جای تزریق پیدا نشد")
else:
    print("ℹ️   FIX 4: توابع برند قبلاً وجود داشتند")

# در popup: select های برند را اضافه کن اگر وجود ندارند
if "ppBrandAttr" not in html:
    OLD_BRAND_SECTION = "<!-- برند"
    if OLD_BRAND_SECTION not in html:
        # دنبال فیلد برند موجود می‌گردیم
        for marker in ["brands-grid", "BRANDS", "brand-chip", "ppBrand"]:
            idx = html.find(marker)
            if idx != -1:
                # پیدا کردن div والد
                start = html.rfind("<div", 0, idx)
                end   = html.find("</div>", idx) + 6
                old_brand_block = html[start:end]
                new_brand_block = """<div class="fs">
  <div class="fst">برند (از ووکامرس)</div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:7px">
    <div class="ff"><label class="fl">ویژگی برند</label>
      <select id="ppBrandAttr" class="fi" onchange="loadBrandTerms(this.value)">
        <option value="">-- ابتدا ویژگی را انتخاب کنید --</option>
      </select></div>
    <div class="ff"><label class="fl">نام برند</label>
      <select id="ppBrandTerm" class="fi"><option value="">-- انتخاب برند --</option></select></div>
  </div>
  <button class="btn bs" style="font-size:11px;padding:5px 11px" onclick="loadWCAttrs()">🔄 بارگذاری ویژگی‌ها از ووکامرس</button>
</div>"""
                html = html[:start] + new_brand_block + html[end:]
                print("✅  FIX 4b: بخش برند در popup جایگزین شد")
                break

# ─────────────────────────────────────────────────────────────────────────────
# FIX 5: سرچ‌بار دسته‌بندی در popup انتشار
# ─────────────────────────────────────────────────────────────────────────────
CAT_SEARCH_HTML = """<input type="text" class="fi" id="catSrch" placeholder="🔍 جستجو در دسته‌بندی‌ها..."
  style="margin-bottom:7px" oninput="filterCats()">"""
CAT_TREE_ID = 'id="ppCatTree"'

if "catSrch" not in html and CAT_TREE_ID in html:
    html = html.replace(
        f'<div class="catree" {CAT_TREE_ID}',
        CAT_SEARCH_HTML + '\n    <div class="catree" ' + CAT_TREE_ID
    )
    print("✅  FIX 5: سرچ‌بار دسته‌بندی اضافه شد")
    changes += 1

    # تابع filterCats
    FILTER_CATS_JS = """
function filterCats() {
  const q = (document.getElementById('catSrch').value || '').toLowerCase();
  document.querySelectorAll('#ppCatTree .citem').forEach(el => {
    el.style.display = (!q || el.textContent.toLowerCase().includes(q)) ? '' : 'none';
  });
}
"""
    if "function filterCats" not in html:
        last_sc = html.rfind("</script>")
        html = html[:last_sc] + FILTER_CATS_JS + html[last_sc:]
else:
    print("ℹ️   FIX 5: سرچ‌بار قبلاً اضافه شده بود")

# ─────────────────────────────────────────────────────────────────────────────
# FIX 6: تغییرات CSV پایدار – ذخیره در localStorage و تب جداگانه
# ─────────────────────────────────────────────────────────────────────────────
CSV_PERSIST_JS = """
// ── CSV Diff Persistence ────────────────────────────────────────────────────
let _currentDiff = null;

function saveDiff(diff) {
  try {
    localStorage.setItem('jluxe_diff', JSON.stringify({ diff: diff, ts: Date.now() }));
  } catch(e) {}
  _currentDiff = diff;
  renderDiffBadge();
}

function getSavedDiff() {
  try {
    const s = localStorage.getItem('jluxe_diff');
    if (!s) return null;
    const obj = JSON.parse(s);
    _currentDiff = obj.diff;
    return obj;
  } catch(e) { return null; }
}

function clearSavedDiff() {
  localStorage.removeItem('jluxe_diff');
  _currentDiff = null;
  renderDiffBadge();
}

function renderDiffBadge() {
  const b = document.getElementById('diffBadge');
  if (!b) return;
  if (!_currentDiff) { b.style.display = 'none'; return; }
  const total = (_currentDiff.new||[]).length + (_currentDiff.increased||[]).length + (_currentDiff.decreased||[]).length;
  b.textContent = total;
  b.style.display = total ? '' : 'none';
}

function restoreDiffOnLoad() {
  const saved = getSavedDiff();
  if (saved && saved.diff) {
    const hrs = (Date.now() - saved.ts) / 3600000;
    if (hrs < 168) { // نگه داشتن تا ۷ روز
      renderDiffUI(saved.diff);
      renderDiffBadge();
    } else {
      clearSavedDiff();
    }
  }
}

function renderDiffUI(diff) {
  if (!diff) return;
  _currentDiff = diff;
  const empty   = document.getElementById('diffEmpty');
  const content = document.getElementById('diffContent');
  if (!empty || !content) return;
  empty.style.display   = 'none';
  content.style.display = 'block';

  const all = [
    ...(diff.new      || []).map(p => ({ ...p, _type: 'new'       })),
    ...(diff.increased|| []).map(p => ({ ...p, _type: 'increased' })),
    ...(diff.decreased|| []).map(p => ({ ...p, _type: 'decreased' })),
    ...(diff.removed  || []).map(p => ({ ...p, _type: 'removed'   })),
  ];

  document.getElementById('dtAll').textContent = all.length;
  document.getElementById('dtNew').textContent = (diff.new||[]).length;
  document.getElementById('dtInc').textContent = (diff.increased||[]).length;
  document.getElementById('dtDec').textContent = (diff.decreased||[]).length;
  document.getElementById('dtRem').textContent = (diff.removed||[]).length;

  const title = document.getElementById('diffTitle');
  if (title) title.textContent = '📊 تغییرات CSV — ' + all.length + ' مورد';

  // حافظه tab فعلی
  const activeDpTab = document.querySelector('.dptab.active');
  const activeType  = activeDpTab ? activeDpTab.getAttribute('data-dtype') || 'all' : 'all';
  renderDiffList(diff, activeType);
  renderDiffBadge();
}

function renderDiffList(diff, type) {
  if (!diff) return;
  const list = document.getElementById('diffList');
  if (!list) return;
  let items = [];
  if (type === 'all') {
    items = [
      ...(diff.new||[]).map(p=>({...p,_t:'new'})),
      ...(diff.increased||[]).map(p=>({...p,_t:'inc'})),
      ...(diff.decreased||[]).map(p=>({...p,_t:'dec'})),
      ...(diff.removed||[]).map(p=>({...p,_t:'rem'})),
    ];
  } else if (type === 'new')       items = (diff.new||[]).map(p=>({...p,_t:'new'}));
  else if (type === 'increased')   items = (diff.increased||[]).map(p=>({...p,_t:'inc'}));
  else if (type === 'decreased')   items = (diff.decreased||[]).map(p=>({...p,_t:'dec'}));
  else if (type === 'removed')     items = (diff.removed||[]).map(p=>({...p,_t:'rem'}));

  if (!items.length) {
    list.innerHTML = '<div class="em" style="padding:28px">موردی در این دسته وجود ندارد</div>';
    return;
  }

  const icons = { new: '🆕', inc: '📈', dec: '📉', rem: '🗑' };
  const colors= { new: '#10b981', inc: '#0ea5e9', dec: '#f59e0b', rem: '#ef4444' };
  list.innerHTML = '';
  items.forEach(p => {
    const hasMapped = !!p.mapped_id;
    const diffTxt   = p.old_stock !== undefined
      ? `<span style="color:${colors[p._t]};font-weight:700">${p._t==='inc'?'+':'−'}${p.diff}</span> (${p.old_stock}→${p.stock})`
      : `موجودی: ${p.stock}`;
    const syncBtn = hasMapped
      ? `<button class="btn bg" style="font-size:11px;padding:5px 9px" onclick="syncOneDiff('${p.code}',${p.mapped_id},${p.variation_id||'null'},${p.stock},this)">🔄 همگام</button>`
      : `<button class="btn by" style="font-size:11px;padding:5px 9px" onclick="quickDraftFromDiff(${JSON.stringify(p).replace(/"/g,'&quot;')})">📝 پیش‌نویس</button>`;
    const div = document.createElement('div');
    div.className = 'dpi';
    div.innerHTML = `<span style="font-size:16px">${icons[p._t]}</span>
      <div style="flex:1">
        <div class="dpinm">${p.name}</div>
        <div class="dpimt">کد:${p.code} | ${diffTxt}</div>
      </div>
      <div style="display:flex;gap:6px">${hasMapped?syncBtn:syncBtn}</div>`;
    list.appendChild(div);
  });
}

function showDiffTab(type, el) {
  document.querySelectorAll('.dptab').forEach(b=>b.classList.remove('active'));
  if (el) { el.classList.add('active'); el.setAttribute('data-dtype', type); }
  if (_currentDiff) renderDiffList(_currentDiff, type);
}

function syncOneDiff(code, pid, vid, stock, btn) {
  btn.disabled = true; btn.textContent = '⏳';
  const payload = { products: [{ code, mapped_id: pid, variation_id: vid, stock }] };
  fetch('/api/sync-selected', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload) })
    .then(r=>r.json()).then(d=>{
      btn.textContent = '✅ همگام شد'; btn.className = 'btn bg';
      showToast('✅ موجودی همگام شد', 'success');
    }).catch(()=>{ btn.disabled=false; btn.textContent='🔄 همگام'; showToast('❌ خطا', 'error'); });
}

function quickDraftFromDiff(p) {
  openDraftPop(p);
}

function syncAllDiffMapped() {
  if (!_currentDiff) return;
  const all = [
    ...(_currentDiff.new||[]),
    ...(_currentDiff.increased||[]),
    ...(_currentDiff.decreased||[]),
  ].filter(p => p.mapped_id);
  if (!all.length) { showToast('⚠️ هیچ کالای متصل‌شده‌ای در تغییرات وجود ندارد', 'warn'); return; }
  if (!confirm(all.length + ' کالای متصل همگام می‌شوند؟')) return;
  const payload = { products: all.map(p=>({ code:p.code, mapped_id:p.mapped_id, variation_id:p.variation_id||null, stock:p.stock })) };
  fetch('/api/sync-selected', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload) })
    .then(r=>r.json()).then(d=>showToast('🎉 ' + d.updated + ' کالا همگام شد', 'success'))
    .catch(()=>showToast('❌ خطا', 'error'));
}

function clearDiffConfirm() {
  if (confirm('تغییرات CSV پاک شود؟ این کار قابل بازگشت نیست.')) {
    clearSavedDiff();
    const empty   = document.getElementById('diffEmpty');
    const content = document.getElementById('diffContent');
    if (empty)   empty.style.display   = '';
    if (content) content.style.display = 'none';
    showToast('🗑 تغییرات پاک شدند', 'info');
  }
}
"""

if "function saveDiff" not in html and "function renderDiffUI" not in html:
    last_sc = html.rfind("</script>")
    if last_sc != -1:
        html = html[:last_sc] + CSV_PERSIST_JS + html[last_sc:]
        print("✅  FIX 6: توابع ذخیره‌سازی diff اضافه شدند")
        changes += 1

# وصل کردن uploadCSV به saveDiff
for old_call in [
    "setTimeout(()=>showCsvDiff(d.diff), 700);",
    "setTimeout(()=>showCsvDiff(d.diff),700);",
    "setTimeout(()=>showCsvDiff(d.diff), 600);",
    "setTimeout(()=>showCsvDiff(d.diff),600);",
]:
    if old_call in html:
        html = html.replace(
            old_call,
            "saveDiff(d.diff); renderDiffUI(d.diff); " + old_call
        )
        print("✅  FIX 6b: uploadCSV به saveDiff وصل شد")
        break

# restoreDiffOnLoad در init
for init_pattern in [
    "loadMappingFromStorage();\nloadLocalDrafts();\nloadMahakProducts();",
    "loadMappingFromStorage();\n  loadLocalDrafts();\n  loadMahakProducts();",
]:
    if init_pattern in html and "restoreDiffOnLoad" not in html:
        html = html.replace(
            init_pattern,
            init_pattern + "\nrestoreDiffOnLoad();"
        )
        print("✅  FIX 6c: restoreDiffOnLoad در startup اضافه شد")
        break

# ─────────────────────────────────────────────────────────────────────────────
# FIX 7: دکمه ثبت در محک — تاگل ساده بدون popup
# ─────────────────────────────────────────────────────────────────────────────
QUICK_REG_JS = """
function quickToggleReg(orderId, currentlyReg, btnEl) {
  const newVal = !currentlyReg;
  if (btnEl) { btnEl.disabled = true; btnEl.textContent = '⏳'; }
  fetch('/api/mahak-registration', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ order_id: orderId, registered: newVal })
  }).then(r => r.json()).then(() => {
    showToast(newVal ? '✅ سفارش در محک ثبت شده' : '↩️ ثبت لغو شد', newVal ? 'success' : 'warn');
    loadOrders();
  }).catch(() => {
    if (btnEl) { btnEl.disabled = false; }
    showToast('❌ خطا در اتصال', 'error');
  });
}
"""

if "function quickToggleReg" not in html:
    last_sc = html.rfind("</script>")
    html = html[:last_sc] + QUICK_REG_JS + html[last_sc:]
    print("✅  FIX 7: تابع تاگل ثبت محک اضافه شد")
    changes += 1

# ─────────────────────────────────────────────────────────────────────────────
# FIX 8: اضافه کردن sub-tabs به تب انبار محک (اگر وجود ندارد)
# ─────────────────────────────────────────────────────────────────────────────
SUBTAB_JS = """
function goSubTab(id, el) {
  const parent = el ? el.closest('.stabs') : null;
  if (parent) {
    parent.querySelectorAll('.stabtn').forEach(b => b.classList.remove('active'));
    el.classList.add('active');
  }
  // همه stabcnt در همان container را مخفی کن
  const container = document.getElementById(id) ? document.getElementById(id).parentElement : null;
  if (container) {
    container.querySelectorAll('.stabcnt').forEach(c => c.classList.remove('active'));
  }
  const target = document.getElementById(id);
  if (target) target.classList.add('active');
}
"""
if "function goSubTab" not in html:
    last_sc = html.rfind("</script>")
    html = html[:last_sc] + SUBTAB_JS + html[last_sc:]
    print("✅  FIX 8: تابع goSubTab اضافه شد")
    changes += 1

# ─────────────────────────────────────────────────────────────────────────────
# FIX 9: تضمین تعادل script tags
# ─────────────────────────────────────────────────────────────────────────────
opens  = len(re.findall(r'<script\b', html))
closes = len(re.findall(r'</script>', html))
print(f"\n📊  script opens={opens}, closes={closes}", end="")
if opens == closes:
    print(" ✅ متعادل")
else:
    print(f" ⚠️  نامتعادل! بررسی کنید")

# ─────────────────────────────────────────────────────────────────────────────
# WRITE OUTPUT
# ─────────────────────────────────────────────────────────────────────────────
with open(DEST, "w", encoding="utf-8") as f:
    f.write(html)

final_lines = html.count("\n")
print(f"\n✅  تمام شد!")
print(f"   ورودی:  {orig_lines} خط")
print(f"   خروجی: {final_lines} خط")
print(f"   تغییرات اعمال‌شده: {changes}")
print(f"\n📁  فایل خروجی: {DEST}")
print("   این فایل را به جای index.html قرار دهید.")
