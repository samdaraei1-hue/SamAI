const fa = n => new Intl.NumberFormat('fa-IR').format(n || 0);
async function req(url, opt = {}) {
  let key = sessionStorage.getItem('samai_dashboard_key');
  if (!key) {
    key = prompt('کلید دسترسی داشبورد را وارد کنید');
    if (!key) throw Error('کلید داشبورد لازم است');
    sessionStorage.setItem('samai_dashboard_key', key);
  }
  const response = await fetch(url, {
    ...opt,
    headers: { 'Content-Type': 'application/json', ...(opt.headers || {}), Authorization: `Bearer ${key}` },
  });
  if (response.status === 401) {
    sessionStorage.removeItem('samai_dashboard_key');
    throw Error('کلید داشبورد معتبر نیست؛ صفحه را دوباره بارگذاری کنید');
  }
  if (!response.ok) throw Error((await response.json()).detail || 'درخواست ناموفق بود');
  return response.json();
}

function note(message) {
  const notice = document.getElementById('notice');
  if (!notice) return;
  notice.textContent = message;
  setTimeout(() => { notice.textContent = ''; }, 4000);
}

function esc(value) {
  return String(value || '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[char]));
}

function gregorianDate(value) {
  if (!value) return '';
  const normalized = String(value).replace(/([+-]\d{2})(\d{2})$/, '$1:$2');
  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat('de-DE-u-ca-gregory', {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'Europe/Berlin',
  }).format(date);
}

let commentPage = 1;
let dmPage = 1;
let searchTimer;
let dmItemsById = new Map();

function switchInbox(section) {
  const showDMs = section === 'dms';
  document.getElementById('comments-pane').hidden = showDMs;
  document.getElementById('dms-pane').hidden = !showDMs;
  document.getElementById('tab-comments').classList.toggle('active', !showDMs);
  document.getElementById('tab-dms').classList.toggle('active', showDMs);
  document.getElementById('tab-comments').setAttribute('aria-selected', String(!showDMs));
  document.getElementById('tab-dms').setAttribute('aria-selected', String(showDMs));
}

async function refreshInbox() {
  await Promise.all([loadHistory(), loadDirectMessages(false)]);
}

async function refresh() {
  try {
    const data = await req('/api/status');
    document.getElementById('runtime').textContent = data.ready ? 'اتصال پیکربندی شده' : 'تنظیم اعتبارنامه‌ها لازم است';
    document.getElementById('worker').textContent = data.worker.running ? 'در حال اجرا' : 'متوقف';
    document.getElementById('requests').textContent = fa(data.usage_today.requests);
    document.getElementById('tokens').textContent = `${fa(data.usage_today.tokens)} توکن`;
    document.getElementById('published').textContent = fa(data.usage_today.publications);
    const settings = data.settings;
    document.getElementById('cutoff-label').textContent = new Intl.DateTimeFormat('de-DE-u-ca-gregory', {
      dateStyle: 'long', timeZone: 'UTC',
    }).format(new Date(`${settings.comment_cutoff_date}T00:00:00Z`));
    for (const key of ['poll_seconds', 'batch_size', 'max_replies_cycle', 'max_requests_day', 'max_tokens_day', 'max_publications_day', 'max_recent_reels']) {
      document.getElementById(key).value = settings[key];
    }
    for (const key of ['dry_run', 'auto_publish', 'global_pause', 'emergency_stop']) {
      document.getElementById(key).checked = settings[key];
    }
    document.getElementById('mode').innerHTML = settings.dry_run
      ? '<div><b>حالت آزمایشی فعال است</b><p>در این وضعیت پاسخ‌ها فقط پیش‌نویس می‌شوند و چیزی منتشر نمی‌شود.</p></div><span class="badge">DRY RUN</span>'
      : '<div><b>انتشار واقعی فعال است</b><p>سیستم پاسخ‌های واجد شرایط را بدون صف تأیید منتشر می‌کند.</p></div><span class="badge">LIVE</span>';
    document.getElementById('cycle').textContent = data.worker.last_cycle
      ? `آخرین چرخه: ${gregorianDate(new Date(data.worker.last_cycle * 1000).toISOString())}`
      : 'هنوز اجرا نشده';
  } catch (error) { note(error.message); }
}

function statusLabel(status) {
  return ({
    bundled: 'Merged into reply',
    drafted: 'پیش‌نویس', published: 'منتشرشده', skipped: 'ردشده', error: 'خطا', retry: 'تلاش دوباره',
    received: 'دریافت‌شده', drafting: 'در حال آماده‌سازی', unsupported: 'پشتیبانی‌نشده',
    audio_sending: 'در حال ارسال ویس', audio_sent: 'ویس ارسال‌شده', audio_send_error: 'خطای ارسال ویس',
    text_send_error: 'ارسال متن ناموفق', text_send_uncertain: 'نتیجهٔ ارسال متن نامشخص',
    classification_error: 'در انتظار آماده‌سازی پاسخ', classification_permission_error: 'در انتظار آماده‌سازی پاسخ',
    classification_api_error: 'در انتظار آماده‌سازی پاسخ', classification_profile_unavailable: 'در انتظار آماده‌سازی پاسخ',
    ignored_primary: 'در انتظار تنظیم چت', ignored_by_chat: 'نادیده‌گرفته‌شده طبق تنظیم چت',
  })[status] || status || 'نامشخص';
}

function renderPager(elementId, page, pages, total, handler) {
  const start = total ? (page - 1) * Number(document.getElementById(elementId === 'comments-pagination' ? 'comments-page-size' : 'dms-page-size').value) + 1 : 0;
  const size = Number(document.getElementById(elementId === 'comments-pagination' ? 'comments-page-size' : 'dms-page-size').value);
  const end = Math.min(page * size, total);
  document.getElementById(elementId).innerHTML = `<span>${fa(start)} تا ${fa(end)} از ${fa(total)}</span><div><button ${page <= 1 ? 'disabled' : ''} onclick="${handler}(${page - 1})">قبلی</button><span>صفحهٔ ${fa(page)} از ${fa(pages)}</span><button ${page >= pages ? 'disabled' : ''} onclick="${handler}(${page + 1})">بعدی</button></div>`;
}

async function loadHistory() {
  try {
    const query = document.getElementById('search').value.trim();
    const status = document.getElementById('filter').value;
    const limit = Number(document.getElementById('comments-page-size').value);
    const data = await req(`/api/history?q=${encodeURIComponent(query)}&status=${encodeURIComponent(status)}&page=${commentPage}&limit=${limit}`);
    const total = data.comments_total || 0;
    const pages = Math.max(1, Math.ceil(total / limit));
    if (commentPage > pages) { commentPage = pages; return loadHistory(); }
    document.getElementById('comment-count').textContent = fa(total);
    document.getElementById('media-count').textContent = fa(data.media.length);
    document.getElementById('comments').innerHTML = data.comments.map(item => `<article class="comment"><div><small>کامنت · ${gregorianDate(item.source_timestamp || item.updated_at)}</small><div class="comment-text">${esc(item.text)}</div>${item.reply ? `<div class="reply"><b>${item.status === 'drafted' ? 'پاسخ پیشنهادی' : 'پاسخ موجود در اینستاگرام'}:</b> ${esc(item.reply)}</div>` : `<div class="reply">هنوز پاسخی ساخته نشده؛ وضعیت: ${esc(statusLabel(item.status))}</div>`}<div class="meta"><span>رسانه: ${esc(item.caption || item.media_id)}</span>${item.decision ? `<span>${esc(item.decision)}</span>` : ''}</div>${item.reply ? `<button onclick="correctReply('${esc(item.id)}')">اصلاح برای نمونه‌های آینده</button>` : ''}</div><span class="tag ${esc(item.status)}">${esc(statusLabel(item.status))}</span></article>`).join('') || '<p>موردی با این جست‌وجو و فیلتر پیدا نشد.</p>';
    renderPager('comments-pagination', commentPage, pages, total, 'changeCommentPage');
    document.getElementById('media-list').innerHTML = data.media.map(item => `<article class="comment"><div><div class="comment-text">${esc(item.caption || 'بدون کپشن')}</div><div class="meta"><span>${esc(item.media_type || 'رسانه')}</span><span>${gregorianDate(item.timestamp)}</span><span>${esc(item.id)}</span></div></div></article>`).join('') || '<p>رسانه‌ای ثبت نشده است.</p>';
    document.getElementById('errors').innerHTML = data.errors.map(item => `<article class="comment"><div class="comment-text">${esc(item.stage)} · ${esc(item.error)}</div><div class="meta">${gregorianDate(item.created_at)}</div></article>`).join('') || '<p>خطای ثبت‌شده‌ای وجود ندارد.</p>';
  } catch (error) { note(error.message); }
}

function changeCommentPage(page) { commentPage = Math.max(1, page); loadHistory(); }
function changeDMPage(page) { dmPage = Math.max(1, page); loadDirectMessages(false); }

async function exportCsv() {
  try {
    let key = sessionStorage.getItem('samai_dashboard_key');
    if (!key) key = prompt('کلید دسترسی داشبورد را وارد کنید');
    if (!key) return;
    sessionStorage.setItem('samai_dashboard_key', key);
    const response = await fetch('/api/export.csv', { headers: { Authorization: `Bearer ${key}` } });
    if (!response.ok) throw Error('دریافت CSV ناموفق بود');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(await response.blob());
    link.download = 'samai-history.csv'; link.click(); URL.revokeObjectURL(link.href);
  } catch (error) { note(error.message); }
}

async function correctReply(id) {
  const correction = prompt('پاسخ مناسب‌تر را بنویسید؛ این اصلاح به‌عنوان نمونهٔ آموزشی محلی ذخیره می‌شود.');
  if (!correction) return;
  try {
    await req('/api/corrections', { method: 'POST', body: JSON.stringify({ comment_id: id, correction }) });
    note('اصلاح ذخیره شد و برای پاسخ‌های آینده استفاده می‌شود');
  } catch (error) { note(error.message); }
}

async function act(path) {
  try { await req(path, { method: 'POST' }); note('انجام شد'); await refresh(); await loadHistory(); }
  catch (error) { note(error.message); }
}

async function saveSettings() {
  try {
    const values = {};
    for (const key of ['poll_seconds', 'batch_size', 'max_replies_cycle', 'max_requests_day', 'max_tokens_day', 'max_publications_day', 'max_recent_reels']) values[key] = Number(document.getElementById(key).value);
    for (const key of ['dry_run', 'auto_publish', 'global_pause', 'emergency_stop']) values[key] = document.getElementById(key).checked;
    if (values.auto_publish) values.dry_run = false;
    await req('/api/settings', { method: 'PUT', body: JSON.stringify(values) });
    note('تنظیمات ذخیره شد'); await refresh();
  } catch (error) { note(error.message); }
}

async function savePrompt(which) {
  try {
    const key = which === 'personality' ? 'personality' : 'think-tank-prompt';
    await req(`/api/${key}`, { method: 'PUT', body: JSON.stringify({ text: document.getElementById(which).value }) });
    note('ذخیره شد');
  } catch (error) { note(error.message); }
}

async function copyDMReply(id) {
  try {
    const item = dmItemsById.get(id);
    if (!item?.reply) throw Error('متنی برای کپی‌کردن پیدا نشد');
    await navigator.clipboard.writeText(item.reply); note('پاسخ کپی شد');
  } catch (error) { note(error.message); }
}

async function updateDMSenderMode(senderId, mode, gender, control) {
  control.disabled = true;
  try {
    await req(`/api/direct-messages/senders/${encodeURIComponent(senderId)}/settings`, {
      method: 'PUT', body: JSON.stringify({ mode, gender }),
    });
    note('تنظیم چت ذخیره شد؛ پیام‌های معطل‌مانده طبق همین تنظیم پردازش می‌شوند');
  } catch (error) {
    note(error.message);
  } finally {
    await loadDirectMessages(false);
  }
}

async function retryDirectMessage(id) {
  try {
    await req(`/api/direct-messages/${encodeURIComponent(id)}/retry`, { method: 'POST' });
    note('آماده‌سازی پاسخ دوباره در صف قرار گرفت');
  } catch (error) { note(error.message); }
  finally { await loadDirectMessages(false); }
}

async function loadDirectMessages() {
  try {
    const query = document.getElementById('dm-search').value.trim();
    const status = document.getElementById('dm-filter').value;
    const limit = Number(document.getElementById('dms-page-size').value);
    const data = await req(`/api/direct-messages?q=${encodeURIComponent(query)}&status=${encodeURIComponent(status)}&page=${dmPage}&limit=${limit}`);
    const total = data.total || 0;
    const pages = Math.max(1, Math.ceil(total / limit));
    if (dmPage > pages) { dmPage = pages; return loadDirectMessages(false); }
    const items = data.messages || [];
    dmItemsById = new Map(items.map(item => [item.id, item]));
    document.getElementById('dm-count').textContent = fa(total);
    const list = document.getElementById('direct-message-list');
    if (!list.dataset.bound) {
      list.dataset.bound = '1';
      list.addEventListener('change', event => {
        const modeControl = event.target.closest('select[data-action="sender-mode"]');
        const genderControl = event.target.closest('select[data-action="sender-gender"]');
        const row = event.target.closest('article');
        const mode = modeControl ? modeControl.value : row?.querySelector('select[data-action="sender-mode"]')?.value;
        const gender = genderControl ? genderControl.value : row?.querySelector('select[data-action="sender-gender"]')?.value;
        const control = modeControl || genderControl;
        if (control) updateDMSenderMode(control.dataset.sender, mode, gender, control);
      });
      list.addEventListener('click', event => {
        const button = event.target.closest('button[data-action]');
        if (!button) return;
        if (button.dataset.action === 'copy') copyDMReply(button.dataset.id);
        if (button.dataset.action === 'retry') retryDirectMessage(button.dataset.id);
      });
    }
    list.innerHTML = items.map(item => {
      let attachments = [];
      try { attachments = Array.isArray(item.attachments) ? item.attachments : JSON.parse(item.attachments || '[]'); } catch { /* malformed attachment metadata */ }
      const media = attachments.filter(file => file.url && String(file.url).startsWith('https://')).map(file => `<div class="meta"><a href="${esc(file.url)}" target="_blank" rel="noopener">پیوست ورودی ${esc(file.type || 'رسانه')} · پخش/بازکردن</a></div>`).join('');
      const button = item.reply
        ? `<button data-action="copy" data-id="${esc(item.id)}">کپی پاسخ</button>`
        : (['error', 'unsupported', 'classification_error', 'classification_permission_error', 'classification_api_error', 'classification_profile_unavailable', 'ignored_primary'].includes(item.status)) ? `<button data-action="retry" data-id="${esc(item.id)}">تلاش دوباره برای آماده‌سازی پاسخ</button>` : '';
      return `<article class="comment"><div><small>دایرکت ورودی · ${gregorianDate(item.event_timestamp || item.created_at)}</small><div class="comment-text">${esc(item.text || '[پیام صوتی/رسانه‌ای]')}</div>${media}${item.reply ? `<div class="reply"><b>پاسخ پیشنهادی:</b><br>${esc(item.reply)}</div>` : ''}${button}<div class="meta"><label>Mode: <select data-action="sender-mode" data-sender="${esc(item.sender_id)}" aria-label="Chat reply mode"><option value="auto" ${item.sender_mode === "auto" ? "selected" : ""}>&#x62E;&#x648;&#x62F;&#x6A9;&#x627;&#x631; &#x639;&#x645;&#x648;&#x645;&#x6CC;</option><option value="close_friends" ${item.sender_mode === "close_friends" ? "selected" : ""}>&#x62E;&#x648;&#x62F;&#x6A9;&#x627;&#x631; &#x62F;&#x648;&#x633;&#x62A;&#x627;&#x646; &#x646;&#x632;&#x62F;&#x6CC;&#x6A9;</option><option value="ignore" ${item.sender_mode === "ignore" ? "selected" : ""}>&#x646;&#x627;&#x62F;&#x6CC;&#x62F;&#x647; &#x6AF;&#x631;&#x641;&#x62A;&#x646;</option></select></label><label>&#x62C;&#x646;&#x633; &#x62F;&#x648;&#x633;&#x62A;: <select data-action="sender-gender" data-sender="${esc(item.sender_id)}" aria-label="Friend gender"><option value="neutral" ${item.sender_gender === "neutral" ? "selected" : ""}>&#x62E;&#x646;&#x62B;&#x6CC;</option><option value="male" ${item.sender_gender === "male" ? "selected" : ""}>&#x645;&#x631;&#x62F;</option><option value="female" ${item.sender_gender === "female" ? "selected" : ""}>&#x632;&#x646;</option></select></label><span>فرستنده: ${esc(item.sender_id)}</span></div></div><span class="tag ${esc(item.status)}">${esc(statusLabel(item.status))}</span></article>`;
    }).join('') || '<p>موردی با این جست‌وجو و فیلتر پیدا نشد.</p>';
    renderPager('dms-pagination', dmPage, pages, total, 'changeDMPage');
  } catch (error) { note(error.message); }
}

function initInboxControls() {
  document.getElementById('search').addEventListener('input', () => {
    clearTimeout(searchTimer); searchTimer = setTimeout(() => { commentPage = 1; loadHistory(); }, 250);
  });
  document.getElementById('dm-search').addEventListener('input', () => {
    clearTimeout(searchTimer); searchTimer = setTimeout(() => { dmPage = 1; loadDirectMessages(false); }, 250);
  });
  document.getElementById('filter').addEventListener('change', () => { commentPage = 1; loadHistory(); });
  document.getElementById('dm-filter').addEventListener('change', () => { dmPage = 1; loadDirectMessages(false); });
  document.getElementById('comments-page-size').addEventListener('change', () => { commentPage = 1; loadHistory(); });
  document.getElementById('dms-page-size').addEventListener('change', () => { dmPage = 1; loadDirectMessages(false); });
}

async function init() {
  initInboxControls(); switchInbox('comments');
  await refresh(); await loadHistory(); await loadDirectMessages();
  setInterval(() => loadDirectMessages(false), 15000);
  try {
    const prompts = await req('/api/prompts');
    document.getElementById('personality').value = prompts.personality;
    document.getElementById('think_tank').value = prompts.think_tank;
  } catch (error) { note(error.message); }
}

init();
