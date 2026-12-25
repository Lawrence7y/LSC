(() => {
  const $ = (selector) => document.querySelector(selector);
  const all = (selector) => [...document.querySelectorAll(selector)];
  const nav = $('#navigation');
  const menu = $('.menu');
  function setMenu(open) {
    nav.classList.toggle('visible', open);
    menu.setAttribute('aria-expanded', String(open));
    menu.setAttribute('aria-label', open ? '收起导航' : '展开导航');
  }
  menu.addEventListener('click', (event) => {
    const open = !nav.classList.contains('visible');
    setMenu(open);
    if (open && event.detail === 0) nav.querySelector('a').focus();
  });
  matchMedia('(max-width: 780px)').addEventListener('change', () => setMenu(false));
  document.addEventListener('click', (e) => {
    if (!menu.contains(e.target)) setMenu(false);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && nav.classList.contains('visible')) {
      setMenu(false);
      menu.focus();
    }
  });
  document.addEventListener('focusin', (e) => {
    if (!e.target.closest('.top')) setMenu(false);
  });
  const navLinks = all('nav a');
  const sections = all('main > section');
  function updateNav() {
    const active = sections
      .filter((section) => section.getBoundingClientRect().top <= innerHeight * 0.34)
      .pop();
    const atEnd = scrollY + innerHeight >= document.documentElement.scrollHeight - 3;
    for (const link of navLinks) {
      if (!atEnd && link.hash === '#' + active?.id) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
  }
  addEventListener('scroll', updateNav, { passive: true });
  addEventListener('resize', updateNav);
  updateNav();

  for (const list of all('[data-tabs]')) {
    const buttons = [...list.children];
    list.setAttribute('role', 'tablist');
    function select(current) {
      for (const tab of buttons) {
        const panel = document.getElementById(tab.getAttribute('aria-controls'));
        const active = tab === current;
        tab.classList.toggle('selected', active);
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
        panel.hidden = !active;
      }
    }
    for (const [index, tab] of buttons.entries()) {
      const panel = document.getElementById(tab.getAttribute('aria-controls'));
      tab.setAttribute('role', 'tab');
      panel.setAttribute('role', 'tabpanel');
      panel.setAttribute('aria-labelledby', tab.id);
      panel.tabIndex = 0;
      tab.addEventListener('click', () => select(tab));
      tab.addEventListener('keydown', (e) => {
        const keys = {
          ArrowLeft: index - 1,
          ArrowRight: index + 1,
          ArrowDown: index + 1,
          ArrowUp: index - 1,
          Home: 0,
          End: buttons.length - 1,
        };
        if (!(e.key in keys)) return;
        e.preventDefault();
        const next = buttons[(keys[e.key] + buttons.length) % buttons.length];
        select(next);
        next.focus();
      });
    }
    select(list.querySelector('.selected'));
  }

  const viewer = $('dialog'),
    video = viewer.querySelector('video'),
    full = $('#full');
  const imageView = $('.image-view');
  const zoom = imageView.querySelector('button');
  function setZoom(increased) {
    imageView.classList.toggle('zoomed', increased);
    zoom.setAttribute('aria-pressed', String(increased));
    zoom.setAttribute('aria-label', increased ? '还原截图大小' : '放大截图');
  }
  zoom.addEventListener('click', (e) => {
    const rect = full.getBoundingClientRect();
    const x = e.detail ? (e.clientX - rect.x) / rect.width : 0.5;
    const y = e.detail ? (e.clientY - rect.y) / rect.height : 0.5;
    setZoom(!imageView.classList.contains('zoomed'));
    imageView.scrollTo(
      full.width * x - imageView.clientWidth / 2,
      full.height * y - imageView.clientHeight / 2,
    );
  });
  const filmLinks = all('.film-chapters button');
  const showPlayerError = () => {
    if (viewer.open && !video.hidden) $('.video-error').hidden = false;
  };
  video.addEventListener('error', showPlayerError);
  function playFilm() {
    video.play().catch((error) => {
      if (error.name !== 'AbortError' && error.name !== 'NotAllowedError') showPlayerError();
    });
  }
  for (const button of filmLinks) {
    button.addEventListener('click', () => {
      video.currentTime = Number(button.dataset.second);
      playFilm();
    });
  }
  video.addEventListener('timeupdate', () => {
    const active = filmLinks.filter((btn) => Number(btn.dataset.second) <= video.currentTime).pop();
    filmLinks.forEach((btn) => {
      if (btn === active) btn.setAttribute('aria-current', 'time');
      else btn.removeAttribute('aria-current');
    });
  });
  function showViewer(image) {
    imageView.hidden = !image;
    setZoom(false);
    video.hidden = Boolean(image);
    $('.demo-caption').hidden = Boolean(image);
    $('.film-chapters').hidden = Boolean(image);
    $('.video-error').hidden = true;
    document.dispatchEvent(new Event('open-viewer'));
    $('#viewer-title').textContent = image ? image.alt : '一个回合，四路视角';
    viewer.classList.toggle('large', Boolean(image));
    if (image) {
      full.src = image.src;
      full.alt = image.alt;
    }
    viewer.showModal();
    if (!image) {
      video.poster = 'assets/original-poster.webp';
      video.src = video.dataset.file;
      playFilm();
    }
  }
  all('[data-demo]').forEach((button) => button.addEventListener('click', () => showViewer()));
  all('[data-enlarge]').forEach((button) => {
    const image = button.querySelector('img');
    button.setAttribute('aria-label', `放大查看${image.alt}`);
    button.addEventListener('click', () => showViewer(image));
  });
  viewer.querySelector('button').addEventListener('click', () => viewer.close());
  viewer.addEventListener('click', (e) => {
    if (e.target === viewer) viewer.close();
  });
  viewer.addEventListener('close', () => {
    if (video.hasAttribute('src')) {
      video.pause();
      video.removeAttribute('src');
      video.load();
    }
    document.dispatchEvent(new Event('close-viewer'));
  });

  const paths = $('#waves');
  for (let n = 0; n < 24; n++) {
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute(
      'd',
      `M0 ${300 - n * 2} C480 ${330 + n * 2} 570 ${260 - n * 6} 843 ${221 + n * 1.3} S1300 ${339 - n * 7} 1660 ${35 + n * 4}`,
    );
    path.setAttribute('stroke-width', n % 6 ? '.8' : '1.2');
    path.setAttribute('opacity', n % 6 ? '.46' : '.74');
    paths.append(path);
  }
  const observer = new IntersectionObserver((entries) => {
    for (const { target, isIntersecting } of entries) target.classList.toggle('visible', isIntersecting);
  });
  all('[data-animate]').forEach((el) => observer.observe(el));
  const stage = $('.stage');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  stage.addEventListener('pointermove', (e) => {
    if (reduced.matches || e.pointerType !== 'mouse') return;
    const box = stage.getBoundingClientRect();
    stage.style.setProperty('--x', ((e.clientX - box.left) / box.width - 0.5).toFixed(3));
    stage.style.setProperty('--y', ((e.clientY - box.top) / box.height - 0.5).toFixed(3));
  });
  stage.addEventListener('pointerleave', () => {
    stage.style.removeProperty('--x');
    stage.style.removeProperty('--y');
  });
})();
