// One click: read the renewal date in a claude.ai tab, send only that date to the local dashboard.
const DASH = 'http://127.0.0.1:4848/api/renewal';

// Runs inside the claude.ai page (serialized, so no outer variables). The endpoint is undocumented.
async function readPlan() {
  const r = await fetch('/api/organizations');
  if (!r.ok) return {error: r.status};
  for (const o of await r.json()) {
    const s = await fetch(`/api/organizations/${o.uuid}/subscription_details`);
    if (!s.ok) continue;
    const {next_charge_at, plan_ending_at} = await s.json();   // nothing else (payment data) leaves this function
    if (next_charge_at || plan_ending_at) return {next_charge_at, plan_ending_at};
  }
  return {error: 'none'};
}

async function update() {
  let [tab] = await chrome.tabs.query({url: 'https://claude.ai/*', status: 'complete'});
  const opened = !tab;
  if (opened) {
    tab = await chrome.tabs.create({url: 'https://claude.ai/settings/billing', active: false});
    for (let i = 0; i < 60 && (await chrome.tabs.get(tab.id)).status !== 'complete'; i++)
      await new Promise(done => setTimeout(done, 500));
  }
  let plan;
  try {
    [{result: plan}] = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: readPlan});
  } finally {
    if (opened) chrome.tabs.remove(tab.id);
  }
  if (!plan || plan.error)
    throw new Error([401, 403].includes(plan?.error) ? 'در claude.ai وارد شوید' : 'تاریخ تمدید از claude.ai خوانده نشد');

  const renewal = plan.plan_ending_at ? null : plan.next_charge_at;   // a cancelled plan clears the date
  const r = await fetch(DASH, {method: 'POST', body: JSON.stringify({renewal})})
    .catch(() => { throw new Error('AI Code Dash باز نیست'); });
  if (!r.ok) throw new Error(`AI Code Dash نپذیرفت (${r.status})؛ برنامه را از نو اجرا کنید`);
  return renewal ? 'تمدید بعدی: ' + new Date(renewal).toLocaleString('fa-IR') : 'پلن تمدید نمی‌شود';
}

chrome.action.onClicked.addListener(async () => {
  const show = (text, color, title) => {
    chrome.action.setBadgeText({text});
    chrome.action.setBadgeBackgroundColor({color});
    chrome.action.setTitle({title});
  };
  show('…', '#7d7c77', 'در حال خواندن…');
  try { show('✓', '#0ca30c', await update()); }
  catch (e) { show('!', '#d03b3b', e.message); }
});
