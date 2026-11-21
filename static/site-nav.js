(() => {
  const root = document.documentElement;
  const nav = document.querySelector('.site-nav');
  if (!nav) return;

  const readTheme = () => {
    try { return localStorage.getItem('theme') === 'dark' ? 'dark' : 'light'; }
    catch (_) { return root.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'; }
  };
  const applyTheme = (theme) => {
    root.setAttribute('data-theme', theme);
    nav.querySelectorAll('[data-theme-toggle]').forEach((button) => {
      const icon = button.querySelector('i');
      if (icon) icon.className = theme === 'dark' ? 'fa-solid fa-sun' : 'fa-solid fa-moon';
      button.setAttribute('aria-label', theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
    });
  };

  applyTheme(readTheme());
  nav.addEventListener('click', (event) => {
    const themeButton = event.target.closest('[data-theme-toggle]');
    if (!themeButton) return;
    const next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('theme', next); } catch (_) { /* Keep the choice for this page view. */ }
    applyTheme(next);
  });

  const dropdown = nav.querySelector('.site-nav__dropdown');
  const dropdownTrigger = nav.querySelector('.site-nav__dropdown-trigger');
  const closeDropdown = () => {
    if (!dropdown || !dropdownTrigger) return;
    dropdown.open = false;
  };
  if (dropdown) {
    dropdown.addEventListener('toggle', () => dropdownTrigger?.setAttribute('aria-expanded', String(dropdown.open)));
    document.addEventListener('click', (event) => {
      if (!dropdown.contains(event.target)) closeDropdown();
    });
  }

  const desktop = nav.querySelector('.site-nav__desktop');
  const menu = nav.querySelector('#site-mobile-menu');
  const overflowLinks = nav.querySelector('#site-nav-overflow-links');
  const menuLabel = nav.querySelector('.site-nav__mobile-label');
  const mobileTrigger = nav.querySelector('.site-nav__mobile-trigger');
  const navItems = desktop ? Array.from(desktop.querySelectorAll(':scope > [data-nav-item]')) : [];

  const closeMobile = (restoreFocus = false) => {
    if (!menu || !mobileTrigger) return;
    menu.hidden = true;
    mobileTrigger.setAttribute('aria-expanded', 'false');
    mobileTrigger.setAttribute('aria-label', 'Open navigation menu');
    const icon = mobileTrigger.querySelector('i');
    if (icon) icon.className = 'fa-solid fa-bars';
    if (restoreFocus) mobileTrigger.focus();
  };

  const makeToolLink = (tool) => {
    const link = document.createElement('a');
    link.href = tool.getAttribute('href') || '/';
    link.className = 'site-nav__mobile-link';
    const icon = tool.querySelector('.site-nav__tool-icon i');
    if (icon) link.append(icon.cloneNode(true));
    const title = tool.querySelector('strong');
    link.append(document.createTextNode(title ? title.textContent.trim() : tool.textContent.trim()));
    return link;
  };

  const makeOverflowLink = (item) => {
    if (item.matches('.site-nav__dropdown')) {
      return Array.from(item.querySelectorAll('.site-nav__tool')).map(makeToolLink);
    }
    const link = item.cloneNode(true);
    link.removeAttribute('id');
    link.removeAttribute('data-nav-item');
    link.removeAttribute('data-nav-priority');
    link.classList.remove('is-overflowed', 'site-nav__link');
    link.classList.add('site-nav__mobile-link');
    return [link];
  };

  const renderOverflow = (items) => {
    if (!overflowLinks) return;
    const fragment = document.createDocumentFragment();
    const seenHrefs = new Set();
    items.forEach((item) => {
      makeOverflowLink(item).forEach((link) => {
        const href = new URL(link.href, window.location.href).pathname + new URL(link.href, window.location.href).search + new URL(link.href, window.location.href).hash;
        if (seenHrefs.has(href)) return;
        seenHrefs.add(href);
        fragment.appendChild(link);
      });
    });
    overflowLinks.replaceChildren(fragment);
    const eligibleCount = navItems.filter((item) => item.classList.contains('is-overflowed') || getComputedStyle(item).display !== 'none').length;
    if (menuLabel) menuLabel.textContent = items.length === eligibleCount ? 'All navigation' : 'More navigation';
  };

  let lastOverflowSignature = null;
  let layoutQueued = false;
  const layoutNavigation = () => {
    layoutQueued = false;
    if (!desktop || !mobileTrigger || !menu) return;

    // Keep the menu button reserved while measuring so its appearance never
    // pushes one more link onto a second row after the first layout pass.
    mobileTrigger.hidden = false;
    navItems.forEach((item) => item.classList.remove('is-overflowed'));

    const candidates = [...navItems].sort((a, b) => Number(a.dataset.navPriority || 0) - Number(b.dataset.navPriority || 0));
    const requiredWidth = () => {
      const visibleItems = navItems.filter((item) => getComputedStyle(item).display !== 'none');
      const gap = Number.parseFloat(getComputedStyle(desktop).columnGap) || 0;
      return visibleItems.reduce((width, item) => width + item.getBoundingClientRect().width, 0) + Math.max(0, visibleItems.length - 1) * gap;
    };
    while (requiredWidth() > desktop.clientWidth + 1 && candidates.length) {
      candidates.shift().classList.add('is-overflowed');
    }

    const overflowed = navItems.filter((item) => item.classList.contains('is-overflowed'));
    if (dropdown && dropdown.classList.contains('is-overflowed')) closeDropdown();
    const signature = overflowed.map((item) => `${item.dataset.navPriority || ''}:${item.getAttribute('href') || item.id || item.className}`).join('|');
    if (signature !== lastOverflowSignature) {
      renderOverflow(overflowed);
      lastOverflowSignature = signature;
    }
    mobileTrigger.hidden = overflowed.length === 0;
    if (!overflowed.length) closeMobile();
  };

  const scheduleLayout = () => {
    if (layoutQueued) return;
    layoutQueued = true;
    window.requestAnimationFrame(layoutNavigation);
  };

  if (desktop && menu && mobileTrigger) {
    mobileTrigger.addEventListener('click', () => {
      if (mobileTrigger.hidden) return;
      const open = menu.hidden;
      menu.hidden = !open;
      mobileTrigger.setAttribute('aria-expanded', String(open));
      mobileTrigger.setAttribute('aria-label', open ? 'Close navigation menu' : 'Open navigation menu');
      const icon = mobileTrigger.querySelector('i');
      if (icon) icon.className = open ? 'fa-solid fa-xmark' : 'fa-solid fa-bars';
    });

    menu.addEventListener('click', (event) => {
      if (event.target.closest('a, button')) closeMobile();
    });
    document.addEventListener('click', (event) => {
      if (!menu.hidden && !menu.contains(event.target) && !mobileTrigger.contains(event.target)) closeMobile();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        closeMobile(true);
        closeDropdown();
      }
    });

    window.addEventListener('voicepro:pwa-install-state', scheduleLayout);
    scheduleLayout();
    window.addEventListener('resize', scheduleLayout, { passive: true });
    if ('ResizeObserver' in window) new ResizeObserver(scheduleLayout).observe(nav.querySelector('.site-nav__bar'));
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(scheduleLayout);
  }
})();
