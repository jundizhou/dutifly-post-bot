(mode, expected) => {
  // Extract visible Reddit UI only. No cookies, storage, tokens or page scripts.
  const visible = el => el && el.getClientRects().length > 0;
  const txt = el => el?.textContent?.trim() || '';
  const first = (node, sel) => node?.querySelector(sel);
  const entry = node => Array.from(node?.children || []).find(el => el.classList.contains('entry')) || node;
  const user = first(document, '#header-bottom-right .user a[href*="/user/"]');
  const content = txt(first(document, '.content'));
  const alertText = Array.from(document.querySelectorAll('.error, .status, .infobar, .interstitial, #classy-error, h1, h2')).filter(visible).map(txt).join(' ').toLowerCase();
  let blocked = null;
  if (Array.from(document.querySelectorAll('iframe[src*="captcha"], .g-recaptcha, input[name="captcha"], #captcha')).some(visible) || /verify you are human|complete the captcha|prove you.re human/.test(alertText)) blocked = 'browser_challenge';
  else if (/too many requests|try again in|you.re doing that too much|rate limit/.test(alertText)) blocked = 'rate_limited';
  else if (/account has been suspended|account is suspended/.test(alertText)) blocked = 'browser_account_suspended';
  else if (/you.ve been banned|you have been banned|you are banned from/.test(alertText)) blocked = 'browser_community_banned';
  else if (/blocked by network security|access denied|private community|subreddit is private|community has been banned/.test(alertText)) blocked = 'browser_access_denied';
  const username = user ? new URL(user.href).pathname.split('/').filter(Boolean)[1] : null;
  if (!blocked && !username) blocked = 'browser_login_required';
  if (!blocked && username.toLowerCase() !== expected.account.toLowerCase().replace(/^u\//, '')) blocked = 'browser_account_mismatch';
  const base = {url: location.href, ready: document.readyState === 'complete', username, blocked};
  if (mode === 'status') return base;
  const thingRecord = node => {
    const e = entry(node), id = node.dataset.fullname;
    const root = document.querySelector('.link[data-fullname]');
    const threadId = id?.startsWith('t3_') ? id : root?.dataset.fullname;
    const p = node.parentElement?.closest('.comment[data-fullname]');
    const parent = node.dataset.parentFullname || (p ? p.dataset.fullname : threadId);
    const author = txt(first(e, 'a.author'));
    const rawBody = first(e, 'form[action*="editusertext"] .usertext-edit textarea[name="text"]');
    const body = rawBody ? rawBody.value.trim() : txt(first(e, '.usertext-body .md'));
    const title = id?.startsWith('t3_') ? txt(first(e, 'a.title')) : '';
    const permalink = first(e, 'a.bylink, a.comments');
    const time = first(e, 'time[datetime]')?.getAttribute('datetime');
    return {id, thread_id: threadId, parent_id: id?.startsWith('t3_') ? '' : parent,
      author_id: author || '[deleted]', text: [title, body].filter(Boolean).join('\n\n'), title, body_text: body, markdown_source: !!rawBody,
      url: permalink?.href || location.href, created_at: time, updated_at: time,
      is_own: author.toLowerCase() === expected.account.toLowerCase().replace(/^u\//, ''),
      locked: node.classList.contains('locked') || !!first(e, '.locked-tagline'),
      archived: node.classList.contains('archived') || !!first(e, '.archived-tagline'),
      removed: body === '[removed]' || body === '[deleted]' || node.classList.contains('spam')};
  };
  if (mode === 'thread') return {...base,
    records: Array.from(document.querySelectorAll('.thing.link[data-fullname], .thing.comment[data-fullname]')).map(thingRecord),
    more: Array.from(document.querySelectorAll('.morechildren a, .deepthread a')).filter(visible).length,
    threadReady: !!document.querySelector('.link[data-fullname]') && !!document.querySelector('.commentarea')};
  if (mode === 'links') {
    const paths = Array.from(document.querySelectorAll('a.search-title, .thing.link a.comments, a.bylink')).map(a => a.href);
    return {...base, links: [...new Set(paths)], next: first(document, '.next-button a')?.href || null,
      listingReady: !!document.querySelector('.search-result-listing, .search-result, .searchpane, .listing-page, .sitetable, .search-expando')};
  }
  if (mode === 'inspect') {
    const rules = Array.from(document.querySelectorAll('.subreddit-rule-item')).map(node => ({
      name: txt(first(node, '.subreddit-rule-title')), description: txt(first(node, '.subreddit-rule-description')), applies_to: 'all'}));
    const sidebar = txt(first(document, '.side .usertext-body'));
    return {...base, rules, description: sidebar, communityReady: !!document.querySelector('.side .redditname a, .subreddit-rules-page'),
      private: document.body.classList.contains('private-page')};
  }
  if (mode === 'errors') return {...base, errors: Array.from(document.querySelectorAll('form .error, form .status')).filter(visible).map(txt).filter(Boolean)};
  return base;
}
