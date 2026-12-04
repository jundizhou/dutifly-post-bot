// Begin a fresh same-origin navigation after Reddit's cross-site callback.
// Only the server's fixed local return target is accepted; no query is copied.
const returnLink = document.getElementById('oauth-return');
if (returnLink) {
  const target = new URL(returnLink.getAttribute('href'), location.origin);
  if (target.origin === location.origin && target.pathname === '/' && !target.search) {
    history.replaceState(null, '', '/oauth/reddit/callback');
    location.replace(target.href);
  }
}
