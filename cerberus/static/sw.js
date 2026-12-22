// static/sw.js — Cerberus PWA Service Worker
// Served at /sw.js (see serve_service_worker in app.py) so its scope is the
// whole app; /static/sw.js would be capped to the /static/ scope.
// Strategy:
//   - HTML (navigation): stale-while-revalidate. Instant open from cache,
//     background refresh so the next open has latest HTML.
//   - JS/CSS (/static/*.js|.css): network-first, cache fallback for offline.
//     (So code/style edits show up on a normal reload, no manual cache clear.)
//   - Other static assets (images/fonts/libs): cache-first with bg refresh.
//   - API / non-GET: never cached.
// Bump CACHE_NAME whenever the precache list or SW logic changes.
const CACHE_NAME = 'cerberus-v364-crimson';

// Core shell precached on install so repeat opens are instant without any
// network wait. Keep this list in sync with the <script type="module"> tags
// and <link rel="stylesheet"> in index.html.
const PRECACHE = [
  '/',
  '/static/css/fonts.css',
  '/static/jarvis-v2/tokens.css',
  '/static/css/app/01-base.css',
  '/static/css/app/02-sidebar.css',
  '/static/css/app/03-sidebar-sections.css',
  '/static/css/app/04-welcome-composer.css',
  '/static/css/app/05-composer-menus.css',
  '/static/css/app/06-message-actions.css',
  '/static/css/app/07-windows.css',
  '/static/css/app/08-controls.css',
  '/static/css/app/09-theme-picker.css',
  '/static/css/app/10-compare.css',
  '/static/css/app/11-messages.css',
  '/static/css/app/12-agent-thread.css',
  '/static/css/app/13-markdown-presets.css',
  '/static/css/app/14-memory.css',
  '/static/css/app/15-documents.css',
  '/static/css/app/16-document-review.css',
  '/static/css/app/17-admin.css',
  '/static/css/app/18-library.css',
  '/static/css/app/19-library-cards.css',
  '/static/css/app/20-gallery.css',
  '/static/css/app/21-cookbook.css',
  '/static/css/app/22-cookbook-tasks.css',
  '/static/css/app/23-cookbook-fit.css',
  '/static/css/app/24-settings.css',
  '/static/css/app/25-tasks.css',
  '/static/css/app/26-admin-tools.css',
  '/static/css/app/27-research-report.css',
  '/static/css/app/28-gallery-editor.css',
  '/static/css/app/29-gallery-editor-tools.css',
  '/static/css/app/30-email.css',
  '/static/css/app/31-email-threads.css',
  '/static/css/app/32-notes.css',
  '/static/css/app/33-notes-form.css',
  '/static/css/app/34-calendar.css',
  '/static/css/app/35-assistant.css',
  '/static/css/app/36-research.css',
  '/static/css/app/37-dialogs.css',
  '/static/app.js',
  '/static/js/storage.js',
  '/static/js/ui.js',
  '/static/js/markdown.js',
  '/static/js/dragSort.js',
  '/static/js/sessions.js',
  '/static/js/memory.js',
  '/static/js/skills.js',
  '/static/js/tourHints.js',
  '/static/js/fileHandler.js',
  '/static/js/voiceRecorder.js',
  '/static/js/models.js',
  '/static/js/rag.js',
  '/static/js/presets.js',
  '/static/js/search.js',
  '/static/js/spinner.js',
  '/static/js/tts-ai.js',
  '/static/js/document.js',
  '/static/js/gallery.js',
  '/static/js/chatRenderer.js',
  '/static/js/codeRunner.js',
  '/static/js/chatStream.js',
  '/static/js/chat.js',
  '/static/js/cookbook.js',
  '/static/js/search-chat.js',
  '/static/js/compare/index.js',
  '/static/js/theme.js',
  '/static/js/censor.js',
  '/static/js/settings.js',
  '/static/js/admin.js',
  '/static/js/init.js',
  '/static/js/slashCommands.js',
  '/static/js/emailInbox.js',
  '/static/js/emailLibrary/utils.js',
  '/static/js/emailLibrary/signatureFold.js',
  '/static/js/emailLibrary/state.js',
  '/static/js/notes.js',
  '/static/js/tasks.js',
  '/static/js/calendar.js',
  '/static/js/calendar/utils.js',
  '/static/js/calendar/reminders.js',
  '/static/js/group.js',
  '/static/js/keyboard-shortcuts.js',
  '/static/js/sidebar-layout.js',
  '/static/js/section-management.js',
  '/static/lib/highlight.min.js',
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE_NAME).then(cache =>
      // addAll is atomic — if any item fails, none are cached. Use individual
      // puts so a single 404 can't block the whole install.
      Promise.all(
        PRECACHE.map(url =>
          fetch(url, { cache: 'reload' })
            .then(res => (res.ok && !res.redirected) ? cache.put(url, res) : null)
            .catch(() => null)
        )
      )
    )
  );
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);

  // Never touch API calls or non-GET.
  if (url.pathname.startsWith('/api/') || e.request.method !== 'GET') return;

  // HTML navigation: stale-while-revalidate the app shell — but ONLY for the
  // SPA root. Other navigations (e.g. a deep-linked /static/*.html page) must
  // go to the network/static handlers below; otherwise every navigation was
  // served the app index, replacing the page the user actually asked for.
  if (e.request.mode === 'navigate' && url.pathname === '/') {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const cached = await cache.match('/');
        const network = fetch(e.request).then(res => {
          // Signed out, '/' redirects to /login. Never cache that as the app
          // shell, or the next open would show the login page while signed in.
          if (res && res.ok && !res.redirected) cache.put('/', res.clone());
          return res;
        }).catch(() => cached);
        return cached || network;
      })
    );
    return;
  }

  // JS/CSS: network-first — always try the network so code/style edits show up
  // on a normal reload; fall back to cache only when offline.
  if (url.pathname.startsWith('/static/') && /\.(js|css)(\?|$)/.test(url.pathname + url.search)) {
    e.respondWith(
      fetch(e.request).then(res => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(e.request, copy));
        }
        return res;
      }).catch(() => caches.match(e.request))
    );
    return;
  }

  // Other static assets (images, fonts, libs): cache-first with background refresh.
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const cached = await cache.match(e.request);
        const fetching = fetch(e.request).then(res => {
          if (res && res.ok) cache.put(e.request, res.clone());
          return res;
        }).catch(() => cached);
        return cached || fetching;
      })
    );
    return;
  }
});
