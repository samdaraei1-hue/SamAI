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
let activeDMSender = null;
let dmSelectionGeneration = 0;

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
  await Promise.all([loadHistory(), loadDirectMessages()]);
  if (activeDMSender) await selectDMChat(activeDMSender);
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
    document.getElementById('comments').innerHTML = (data.comments || []).map(item => `<article class="comment"><div><small>&#x6A9;&#x627;&#x645;&#x646;&#x62A; ? ${gregorianDate(item.source_timestamp || item.updated_at)}</small><div class="comment-text">${esc(item.text)}</div>${item.reply ? `<div class="reply"><b>${item.status === 'drafted' ? '&#x67E;&#x627;&#x633;&#x62E; &#x67E;&#x6CC;&#x634;&#x646;&#x647;&#x627;&#x62F;&#x6CC;' : '&#x67E;&#x627;&#x633;&#x62E; &#x645;&#x648;&#x62C;&#x648;&#x62F; &#x62F;&#x631; &#x627;&#x6CC;&#x646;&#x633;&#x62A;&#x627;&#x6AF;&#x631;&#x627;&#x645;'}:</b> ${esc(item.reply)}</div>` : `<div class="reply">&#x647;&#x646;&#x648;&#x632; &#x67E;&#x627;&#x633;&#x62E;&#x6CC; &#x633;&#x627;&#x62E;&#x62A;&#x647; &#x646;&#x634;&#x62F;&#x647; ? ${esc(statusLabel(item.status))}</div>`}<div class="meta"><span>&#x631;&#x633;&#x627;&#x646;&#x647;: ${esc(item.caption || item.media_id)}</span>${item.decision ? `<span>${esc(item.decision)}</span>` : ''}</div>${item.reply ? `<button onclick="correctReply('${esc(item.id)}')">&#x627;&#x635;&#x644;&#x627;&#x62D; &#x628;&#x631;&#x627;&#x6CC; &#x646;&#x645;&#x648;&#x646;&#x647;&#x200C;&#x647;&#x627;&#x6CC; &#x622;&#x6CC;&#x646;&#x62F;&#x647;</button>` : ''}</div><span class="tag ${esc(item.status)}">${esc(statusLabel(item.status))}</span></article>`).join('') || '<p class="dm-empty">&#x6A9;&#x627;&#x645;&#x646;&#x62A;&#x6CC; &#x628;&#x627; &#x627;&#x6CC;&#x646; &#x62C;&#x633;&#x62A;&#x200C;&#x648;&#x62C;&#x648; &#x67E;&#x6CC;&#x62F;&#x627; &#x646;&#x634;&#x62F;.</p>';
    renderPager('comments-pagination', commentPage, pages, total, 'changeCommentPage');
    document.getElementById('media-list').innerHTML = data.media.map(item => `<article class="comment"><div><div class="comment-text">${esc(item.caption || '&#x628;&#x62F;&#x648;&#x646; &#x6A9;&#x67E;&#x634;&#x646;')}</div><div class="meta"><span>${esc(item.media_type || '&#x631;&#x633;&#x627;&#x646;&#x647;')}</span><span>${gregorianDate(item.timestamp)}</span><span>${esc(item.id)}</span></div></div></article>`).join('') || '<p>&#x631;&#x633;&#x627;&#x646;&#x647;&#x200C;&#x627;&#x6CC; &#x62B;&#x628;&#x62A; &#x646;&#x634;&#x62F;&#x647; &#x627;&#x633;&#x62A;.</p>';
    document.getElementById('errors').innerHTML = data.errors.map(item => `<article class="comment"><div class="comment-text">${esc(item.stage)} / ${esc(item.error)}</div><div class="meta">${gregorianDate(item.created_at)}</div></article>`).join('') || '<p>&#x62E;&#x637;&#x627;&#x6CC; &#x62B;&#x628;&#x62A;&#x200C;&#x634;&#x62F;&#x647;&#x200C;&#x627;&#x6CC; &#x648;&#x62C;&#x648;&#x62F; &#x646;&#x62F;&#x627;&#x631;&#x62F;.</p>';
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

const credentialLabels = {
  gemini_api_key: 'Gemini اصلی', gemini_api_key_backup: 'Gemini پشتیبان',
  instagram_access_token: 'توکن اینستاگرام', instagram_user_id: 'شناسه اینستاگرام',
  facebook_page_id: 'شناسهٔ Facebook Page', facebook_page_access_token: 'توکن Facebook Page',
  meta_app_secret: 'Meta App Secret', meta_webhook_verify_token: 'توکن تأیید وب‌هوک',
};

async function loadCredentials() {
  try {
    const data = await req('/api/credentials');
    const noteBox = document.getElementById('credential-encryption-note');
    noteBox.textContent = data.encryption_ready
      ? 'رمزگذاری کلیدها آماده است.'
      : 'برای فعال‌شدن این بخش، کلید اصلی رمزگذاری باید در محیط Vercel و GitHub تنظیم شود.';
    const statusBox = document.getElementById('credential-status');
    statusBox.innerHTML = Object.entries(credentialLabels).map(([key, label]) => {
      const saved = Boolean(data.configured[key]);
      return `<div><span>${esc(label)}: ${saved ? 'تنظیم‌شده' : 'تنظیم‌نشده'}</span>${saved ? `<button type="button" class="credential-clear" data-clear-credential="${key}">پاک‌کردن</button>` : ''}</div>`;
    }).join('');
    document.querySelectorAll('[data-clear-credential]').forEach(button => {
      button.addEventListener('click', () => {
        const marked = button.dataset.marked === 'true';
        button.dataset.marked = String(!marked);
        button.classList.toggle('marked', !marked);
        button.textContent = marked ? 'پاک‌کردن' : 'علامت حذف';
      });
    });
  } catch (error) { note(error.message); }
}

async function saveCredentials() {
  try {
    const values = {};
    document.querySelectorAll('[data-credential]').forEach(input => {
      if (input.value.trim()) values[input.dataset.credential] = input.value.trim();
    });
    const clear = [...document.querySelectorAll('[data-clear-credential][data-marked="true"]')]
      .map(button => button.dataset.clearCredential);
    if (!Object.keys(values).length && !clear.length) {
      note('کلیدی وارد یا برای حذف انتخاب نشده است');
      return;
    }
    if (clear.length && !confirm(`این موارد پاک شوند؟ ${clear.map(key => credentialLabels[key]).join('، ')}`)) return;
    await req('/api/credentials', { method: 'PUT', body: JSON.stringify({ values, clear }) });
    document.querySelectorAll('[data-credential]').forEach(input => { input.value = ''; });
    note('کلیدها ذخیره شدند');
    await loadCredentials();
    await refresh();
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
    if (activeDMSender === senderId) await selectDMChat(senderId);
    else await loadDirectMessages();
  }
}

async function retryDirectMessage(id) {
  try {
    await req(`/api/direct-messages/${encodeURIComponent(id)}/retry`, { method: 'POST' });
    note('آماده‌سازی پاسخ دوباره در صف قرار گرفت');
  } catch (error) { note(error.message); }
  finally { if (activeDMSender) await selectDMChat(activeDMSender); else await loadDirectMessages(); }
}

function dmDisplayName(chat) {
  const profile = chat.sender_profile || {};
  return profile.name ? esc(profile.name) : (profile.username ? `@${esc(profile.username)}` : `&#x641;&#x631;&#x633;&#x62A;&#x646;&#x62F;&#x647; ${esc(chat.sender_id)}`);
}

function dmControls(senderId, mode, gender) {
  return `<div class="dm-settings"><label>&#x646;&#x62D;&#x648;&#x647; &#x67E;&#x627;&#x633;&#x62E; <select data-action="sender-mode" data-sender="${esc(senderId)}"><option value="auto" ${mode === 'auto' ? 'selected' : ''}>&#x62E;&#x648;&#x62F;&#x6A9;&#x627;&#x631; &#x639;&#x645;&#x648;&#x645;&#x6CC;</option><option value="close_friends" ${mode === 'close_friends' ? 'selected' : ''}>&#x62E;&#x648;&#x62F;&#x6A9;&#x627;&#x631; &#x62F;&#x648;&#x633;&#x62A;&#x627;&#x646; &#x646;&#x632;&#x62F;&#x6CC;&#x6A9;</option><option value="ignore" ${mode === 'ignore' ? 'selected' : ''}>&#x646;&#x627;&#x62F;&#x6CC;&#x62F;&#x647; &#x6AF;&#x631;&#x641;&#x62A;&#x646;</option></select></label><label>&#x62C;&#x646;&#x633; &#x628;&#x631;&#x627;&#x6CC; &#x62E;&#x637;&#x627;&#x628; <select data-action="sender-gender" data-sender="${esc(senderId)}"><option value="auto" ${gender === 'auto' ? 'selected' : ''}>&#x62A;&#x634;&#x62E;&#x6CC;&#x635; &#x627;&#x632; &#x631;&#x648;&#x6CC; &#x646;&#x627;&#x645;</option><option value="neutral" ${gender === 'neutral' ? 'selected' : ''}>&#x62E;&#x646;&#x62B;&#x6CC;</option><option value="male" ${gender === 'male' ? 'selected' : ''}>&#x645;&#x631;&#x62F;</option><option value="female" ${gender === 'female' ? 'selected' : ''}>&#x632;&#x646;</option></select></label></div>`;
}

async function selectDMChat(senderId) {
  const generation = ++dmSelectionGeneration;
  activeDMSender = senderId;
  const list = document.getElementById('dm-chat-list');
  list.querySelectorAll('[data-sender]').forEach(row => row.classList.toggle('active', row.dataset.sender === senderId));
  const head = document.getElementById('dm-chat-head');
  const conversation = document.getElementById('dm-conversation');
  if (window.matchMedia('(max-width: 680px)').matches) document.querySelector('.dm-chat-panel').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  const latestChat = dmChats.find(chat => chat.sender_id === senderId) || {};
  const loadingName = dmDisplayName(latestChat.sender_id ? latestChat : {sender_id: senderId});
  head.innerHTML = `<div class="dm-head-identity"><strong>${loadingName}</strong><small>ID: ${esc(senderId)}</small></div><div class="dm-open-hint">&#x6AF;&#x641;&#x62A;&#x200C;&#x648;&#x6AF;&#x648; &#x62F;&#x631; &#x62D;&#x627;&#x644; &#x628;&#x627;&#x632;&#x634;&#x62F;&#x646;...</div>`;
  conversation.innerHTML = '<p class="dm-empty">&#x62F;&#x627;&#x631;&#x645; &#x67E;&#x6CC;&#x627;&#x645;&#x200C;&#x647;&#x627;&#x6CC; &#x686;&#x62A;...</p>';
  try {
    const historyLimit = Number(document.getElementById('dm-history-size').value) || 100;
    const data = await req(`/api/direct-chats/${encodeURIComponent(senderId)}?limit=${historyLimit}`);
    if (generation !== dmSelectionGeneration) return;
    const profile = data.sender_profile || {};
    const name = profile.name ? esc(profile.name) : (profile.username ? `@${esc(profile.username)}` : loadingName);
    head.innerHTML = `<div class="dm-head-identity"><strong>${name}</strong><small>${profile.username ? `@${esc(profile.username)} / ` : ''}ID: ${esc(senderId)}</small></div>${dmControls(senderId, latestChat.sender_mode || 'auto', latestChat.sender_gender || 'auto')}`;
    if (!head.dataset.bound) {
      head.dataset.bound = '1';
      head.addEventListener('change', event => {
        const control = event.target.closest('select[data-action]');
        if (!control) return;
        const mode = head.querySelector('select[data-action="sender-mode"]')?.value || 'auto';
        const gender = head.querySelector('select[data-action="sender-gender"]')?.value || 'auto';
        updateDMSenderMode(control.dataset.sender, mode, gender, control);
      });
    }
    if (!conversation.dataset.bound) {
      conversation.dataset.bound = '1';
      conversation.addEventListener('click', event => {
        const button = event.target.closest('button[data-action]');
        if (!button) return;
        if (button.dataset.action === 'copy') copyDMReply(button.dataset.id);
        if (button.dataset.action === 'retry') retryDirectMessage(button.dataset.id);
      });
    }
    const items = data.messages || [];
    dmItemsById = new Map(items.map(item => [item.id, item]));
    conversation.innerHTML = items.map(item => {
      let attachments = [];
      try { attachments = Array.isArray(item.attachments) ? item.attachments : JSON.parse(item.attachments || '[]'); } catch { /* malformed attachment metadata */ }
      const media = attachments.filter(file => file.url && String(file.url).startsWith('https://')).map(file => `<a class="dm-attachment" href="${esc(file.url)}" target="_blank" rel="noopener">&#x67E;&#x6CC;&#x648;&#x633;&#x62A; ${esc(file.type || '&#x631;&#x633;&#x627;&#x646;&#x647;')} / &#x628;&#x627;&#x632;&#x6A9;&#x631;&#x62F;&#x646;</a>`).join('');
      const incoming = item.text || '[&#x67E;&#x6CC;&#x627;&#x645; &#x635;&#x648;&#x62A;&#x6CC;/&#x631;&#x633;&#x627;&#x646;&#x647;&#x200C;&#x627;&#x6CC;]';
      const action = item.reply ? `<button data-action="copy" data-id="${esc(item.id)}">&#x6A9;&#x67E;&#x6CC; &#x67E;&#x627;&#x633;&#x62E;</button>` : (['error','unsupported','classification_error','classification_permission_error','classification_api_error','classification_profile_unavailable'].includes(item.status) ? `<button data-action="retry" data-id="${esc(item.id)}">&#x62A;&#x644;&#x627;&#x634; &#x62F;&#x648;&#x628;&#x627;&#x631;&#x647;</button>` : '');
      return `<article class="dm-turn"><div class="dm-bubble dm-incoming"><div class="dm-bubble-label">&#x67E;&#x6CC;&#x627;&#x645; &#x62F;&#x631;&#x6CC;&#x627;&#x641;&#x62A;&#x6CC; / ${gregorianDate(item.event_timestamp || item.created_at)}</div><div>${esc(incoming)}</div>${media}</div>${item.reply ? `<div class="dm-bubble dm-outgoing"><div class="dm-bubble-label">&#x67E;&#x627;&#x633;&#x62E; / ${esc(statusLabel(item.status))}</div><div>${esc(item.reply)}</div><div class="dm-actions">${action}<span class="tag ${esc(item.status)}">${esc(statusLabel(item.status))}</span></div></div>` : `<div class="dm-message-status"><span class="tag ${esc(item.status)}">${esc(statusLabel(item.status))}</span>${action}</div>`}</article>`;
    }).join('') || '<p class="dm-empty">&#x647;&#x646;&#x648;&#x632; &#x67E;&#x6CC;&#x627;&#x645;&#x6CC; &#x628;&#x631;&#x627;&#x6CC; &#x646;&#x645;&#x627;&#x6CC;&#x634; &#x646;&#x6CC;&#x633;&#x62A;.</p>';
    conversation.scrollTop = conversation.scrollHeight;
  } catch (error) {
    conversation.innerHTML = `<p class="dm-empty">&#x628;&#x627;&#x632;&#x6A9;&#x631;&#x62F;&#x646; &#x686;&#x62A; &#x646;&#x627;&#x645;&#x648;&#x641;&#x642; &#x628;&#x648;&#x62F;: ${esc(error.message)}</p>`;
    note(error.message);
  }
}

let dmChats = [];
async function loadDirectMessages() {
  try {
    const query = document.getElementById('dm-search').value.trim();
    const limit = Number(document.getElementById('dms-page-size').value);
    const data = await req(`/api/direct-chats?q=${encodeURIComponent(query)}&page=${dmPage}&limit=${limit}`);
    const total = data.total || 0;
    const pages = Math.max(1, Math.ceil(total / limit));
    if (dmPage > pages) { dmPage = pages; return loadDirectMessages(); }
    dmChats = data.chats || [];
    document.getElementById('dm-count').textContent = fa(total);
    const list = document.getElementById('dm-chat-list');
    if (!list.dataset.bound) {
      list.dataset.bound = '1';
      list.addEventListener('click', event => {
        const row = event.target.closest('[data-sender]');
        if (row) selectDMChat(row.dataset.sender);
      });
    }
    list.innerHTML = dmChats.map(chat => {
      const profile = chat.sender_profile || {};
      const name = dmDisplayName(chat);
      const preview = esc((chat.text || (chat.reply ? 'Reply: ' + chat.reply : '[Audio/media message]')).slice(0, 100));
      const avatar = `<span>${esc((profile.name || profile.username || String(chat.sender_id)).slice(0,1).toUpperCase())}</span>`;
      return `<button type="button" class="dm-chat-row ${activeDMSender === chat.sender_id ? 'active' : ''}" data-sender="${esc(chat.sender_id)}"><span class="dm-avatar">${avatar}</span><span class="dm-chat-summary"><strong>${name}</strong><small>${preview}</small><small class="dm-chat-meta">${gregorianDate(chat.event_timestamp || chat.created_at)} / ${fa(chat.message_count)} &#x67E;&#x6CC;&#x627;&#x645;</small></span><i class="dm-mode-dot ${esc(chat.sender_mode)}" title="${esc(chat.sender_mode)}"></i><span class="dm-open-label">&#x628;&#x627;&#x632; &#x6A9;&#x631;&#x62F;&#x646;</span></button>`;
    }).join('') || '<p class="dm-empty">&#x686;&#x62A;&#x6CC; &#x67E;&#x6CC;&#x62F;&#x627; &#x646;&#x634;&#x62F;.</p>';
    renderPager('dms-pagination', dmPage, pages, total, 'changeDMPage');
    if (activeDMSender && !dmChats.some(chat => chat.sender_id === activeDMSender)) {
      activeDMSender = null;
      document.getElementById('dm-chat-head').innerHTML = '<b>&#x6CC;&#x6A9; &#x686;&#x62A; &#x631;&#x627; &#x627;&#x646;&#x62A;&#x62E;&#x627;&#x628; &#x6A9;&#x646;&#x6CC;&#x62F;</b>';
      document.getElementById('dm-conversation').innerHTML = '<p class="dm-empty">&#x627;&#x632; &#x641;&#x647;&#x631;&#x633;&#x62A; &#x6CC;&#x6A9; &#x686;&#x62A; &#x631;&#x627; &#x627;&#x646;&#x62A;&#x62E;&#x627;&#x628; &#x6A9;&#x646;&#x6CC;&#x62F;.</p>';
    }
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
  document.getElementById('comments-page-size').addEventListener('change', () => { commentPage = 1; loadHistory(); });
  document.getElementById('dms-page-size').addEventListener('change', () => { dmPage = 1; loadDirectMessages(); });
  const historySize = document.getElementById('dm-history-size');
  try {
    const savedHistorySize = localStorage.getItem('samai-dm-history-size');
    if (savedHistorySize && [...historySize.options].some(option => option.value === savedHistorySize)) historySize.value = savedHistorySize;
  } catch { /* use default when browser storage is unavailable */ }
  historySize.addEventListener('change', () => {
    try { localStorage.setItem('samai-dm-history-size', historySize.value); } catch { /* keep this page's selection */ }
    if (activeDMSender) selectDMChat(activeDMSender);
  });
}

async function init() {
  initInboxControls(); switchInbox('comments');
  await refresh(); await loadCredentials(); await loadHistory(); await loadDirectMessages();
  setInterval(() => loadDirectMessages(), 15000);
  try {
    const prompts = await req('/api/prompts');
    document.getElementById('personality').value = prompts.personality;
    document.getElementById('think_tank').value = prompts.think_tank;
  } catch (error) { note(error.message); }
}

init();
