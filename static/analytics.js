(function () {
  'use strict';

  const consentKey = 'vp_analytics_consent';
  const visitorKey = 'vp_analytics_id';
  let panel;

  function createVisitorId() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    const bytes = new Uint8Array(16);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  function recordVisit() {
    try {
      let visitorId = localStorage.getItem(visitorKey);
      if (!visitorId) {
        visitorId = createVisitorId();
        localStorage.setItem(visitorKey, visitorId);
      }
      fetch('/analytics/visit', {
        method: 'POST',
        credentials: 'same-origin',
        keepalive: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ visitor_id: visitorId, consent: 'accepted' })
      }).catch(() => {});
    } catch (_) {
      // Browser storage may be disabled; in that case no visitor identifier is sent.
    }
  }

  function dismissPanel(choice) {
    try { localStorage.setItem(consentKey, choice); } catch (_) {}
    if (panel) panel.remove();
    panel = null;
    if (choice === 'accepted') recordVisit();
  }

  function showPanel(settingsButton) {
    if (panel || !document.body) return;
    panel = document.createElement('section');
    panel.tabIndex = -1;
    panel.setAttribute('aria-label', 'Anonymous visit statistics choice');
    panel.style.cssText = 'box-sizing:border-box;width:calc(100% - 32px);max-width:620px;margin:24px auto;scroll-margin-top:96px;padding:18px 20px;border:1px solid #cbd5e1;border-radius:16px;background:#fff;color:#172033;font:14px/1.5 system-ui,sans-serif;';

    const heading = document.createElement('strong');
    heading.textContent = 'Help us count visits?';
    heading.style.cssText = 'display:block;font-size:15px;margin-bottom:5px;';
    const copy = document.createElement('p');
    copy.textContent = 'Allow anonymous, first-party statistics to count this browser once per day in the private usage dashboard. Your browser keeps a random ID; the server uses a hash for deduplication. Your choice does not change advertising cookies.';
    copy.style.cssText = 'margin:0 0 12px;color:#475569;';
    const policy = document.createElement('a');
    policy.href = '/privacy';
    policy.textContent = 'Privacy details';
    policy.style.cssText = 'color:#2563eb;text-decoration:underline;margin-right:auto;';
    const actions = document.createElement('div');
    actions.style.cssText = 'display:flex;align-items:center;flex-wrap:wrap;gap:9px;';
    const accept = document.createElement('button');
    accept.type = 'button';
    accept.textContent = 'Allow statistics';
    accept.style.cssText = 'border:0;border-radius:9px;background:#2563eb;color:#fff;padding:9px 13px;font:600 13px system-ui,sans-serif;cursor:pointer;';
    accept.addEventListener('click', () => dismissPanel('accepted'));
    const reject = document.createElement('button');
    reject.type = 'button';
    reject.textContent = 'No thanks';
    reject.style.cssText = 'border:1px solid #cbd5e1;border-radius:9px;background:#fff;color:#172033;padding:8px 12px;font:600 13px system-ui,sans-serif;cursor:pointer;';
    reject.addEventListener('click', () => dismissPanel('rejected'));
    actions.append(policy, accept, reject);
    panel.append(heading, copy, actions);
    const settings = settingsButton || document.querySelector('[data-analytics-settings]');
    const anchor = document.querySelector('#studio-guide, .article .related, footer');
    if (settings) settings.after(panel);
    else if (anchor) anchor.before(panel);
    else document.body.appendChild(panel);
    if (settingsButton) panel.focus();
  }

  function initialize() {
    let choice = '';
    try { choice = localStorage.getItem(consentKey) || ''; } catch (_) { return; }
    if (choice === 'accepted') recordVisit();
    else if (choice !== 'rejected') showPanel();
  }

  document.addEventListener('click', function (event) {
    const settingsButton = event.target.closest('[data-analytics-settings]');
    if (!settingsButton) return;
    event.preventDefault();
    try { localStorage.removeItem(consentKey); } catch (_) {}
    if (panel) panel.remove();
    panel = null;
    showPanel(settingsButton);
  });

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, { once: true });
  else initialize();
})();
