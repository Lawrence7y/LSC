// This demonstration replays real R21 outputs. Analysis and encoding stay in LSC.
(() => {
  const $ = (selector) => document.querySelector(selector);
  const all = (selector) => Array.from(document.querySelectorAll(selector));
  const duration = 18.95;
  const seconds = (t, digits = 2) => `00:${t.toFixed(digits).padStart(3 + digits, '0')}`;
  const clip = (n) => `assets/round21/${n}.mp4`;
  const reduce = matchMedia('(prefers-reduced-motion: reduce)');
  const phone = matchMedia('(max-width: 780px)');
  const clamp = (n, low = 0, high = 1) => Math.min(high, Math.max(low, n));
  const percent = (n) => `${(n * 100) / duration}%`;
  const setLabels = (btn, playing, label) => {
    btn.setAttribute('aria-label', `${playing ? '暂停' : '播放'}${label}`);
    btn.querySelector('[data-icon=triangle]').hidden = playing;
    btn.querySelector('[data-icon=pause]').hidden = !playing;
  };

  function envelope(values) {
    const bars = values.map((v, i) => `M${i * 3 + 1} ${50 - v * 0.47}v${Math.max(2, v * 0.94)}`).join('');
    return `<svg aria-hidden="true" viewBox="0 0 ${values.length * 3} 100" preserveAspectRatio="none"><path d="${bars}" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>`;
  }
  $('.edit-audio').innerHTML = envelope(roundAudio[0]);
  const audio = all('.waveform');
  // The original cuts used 0, 21, 28 and 32 frames at 30fps to compensate for feed offsets.
  const delays = audio.map((wave, i) => {
    const delay = Number(wave.dataset.delay) / 30;
    wave.style.setProperty('--lag-pct', percent(delay));
    wave.innerHTML = envelope(roundAudio[i]);
    return delay;
  });
  const screens = all('video[data-clip]');
  const master = screens[0];
  const slider = $('.transport input');
  const board = $('.audio-board');
  const desk = $('.console');
  const layout = $('.layout-btn');
  const toggle = $('.playback');
  const align = $('.align');
  const soloButton = $('.transport .volume-btn');
  const position = $('.transport time');
  let inView = false,
    aligned = false,
    paused = false,
    playing = false,
    loaded = false,
    manualLayout = false;
  let tickId = 0,
    op = 0;
  function mute(btn, video, description, muted) {
    video.muted = muted;
    btn.setAttribute('aria-pressed', String(!muted));
    btn.setAttribute('aria-label', `${muted ? '打开' : '关闭'}${description}声音`);
  }
  function setLayout(single) {
    desk.classList.toggle('single', single);
    layout.querySelector('span').textContent = single ? '四路预览' : '单路预览';
    layout.setAttribute('aria-pressed', String(single));
  }
  layout.addEventListener('click', () => {
    manualLayout = true;
    setLayout(!desk.classList.contains('single'));
  });
  function clock(t) {
    position.textContent = seconds(t);
    slider.value = t;
    board.style.setProperty('--pos', percent(t));
  }
  function seek(t) {
    screens.forEach((v, i) => {
      const time = clamp(t - (aligned ? 0 : delays[i]), 0, duration);
      v.currentTime = time;
      v.playbackRate = 1;
    });
    clock(t);
  }
  function loadViews() {
    if (loaded) return;
    loaded = true;
    screens.forEach((v, i) => {
      v.src = clip(i);
      v.preload = 'auto';
    });
    seek(Number(slider.value));
  }
  function pauseViews() {
    op++;
    playing = false;
    cancelAnimationFrame(tickId);
    screens.forEach((v) => v.pause());
    setLabels(toggle, false, '回放');
  }
  // Use the official feed as a common clock. Small drift is corrected by rate, not repeated seeks.
  function syncTick(now) {
    if (!playing) return;
    if (master.ended || master.currentTime >= duration - 0.04) {
      seek(1.4);
      playViews();
      return;
    }
    if (!syncTick.last || now - syncTick.last > 90) {
      syncTick.last = now;
      const t = master.currentTime;
      clock(t);
      for (let i = 1; i < screens.length; i++) {
        const video = screens[i];
        if (video.seeking || video.readyState < 2) continue;
        const target = Math.max(0, t - (aligned ? 0 : delays[i]));
        const diff = target - video.currentTime;
        if (Math.abs(diff) > 0.16) {
          video.currentTime = target;
          video.playbackRate = 1;
        } else video.playbackRate = Math.abs(diff) < 0.025 ? 1 : clamp(1 + diff * 0.8, 0.91, 1.09);
      }
    }
    tickId = requestAnimationFrame(syncTick);
  }
  async function playViews() {
    if (document.hidden || $('dialog').open) return;
    pauseCut();
    loadViews();
    const token = ++op;
    cancelAnimationFrame(tickId);
    playing = true;
    setLabels(toggle, true, '回放');
    try {
      await Promise.all(screens.map((v) => v.play()));
      if (token !== op) return;
      $('.play-error').hidden = true;
      tickId = requestAnimationFrame(syncTick);
    } catch (error) {
      if (token !== op) return;
      pauseViews();
      if (!['NotAllowedError', 'AbortError'].includes(error.name)) $('.play-error').hidden = false;
    }
  }
  toggle.addEventListener('click', () => {
    paused = playing;
    if (playing) pauseViews();
    else playViews();
  });
  slider.addEventListener('input', () => {
    loadViews();
    seek(Number(slider.value));
  });
  soloButton.addEventListener('click', () => {
    mute(soloButton, master, '主视角', !master.muted);
    if (!master.muted && !playing) {
      paused = false;
      playViews();
    }
  });
  align.addEventListener('click', () => {
    aligned = !aligned;
    manualLayout = true;
    setLayout(false);
    align.setAttribute('aria-pressed', String(aligned));
    align.querySelector('span').textContent = aligned ? '还原时间差' : '一键对齐';
    board.classList.toggle('synced', aligned);
    desk.classList.toggle('synced', aligned);
    $('#sync-state').textContent = aligned ? '四路已对齐' : '最大时间差 1.07 秒';
    audio.forEach((wave, i) => {
      wave.nextElementSibling.value = aligned || i === 0 ? '0.00 s' : `+${delays[i].toFixed(2)} s`;
    });
    loadViews();
    seek(Number(slider.value));
    if (!paused && !reduce.matches && !playing && inView) playViews();
    if (phone.matches && desk.getBoundingClientRect().top < 65)
      $('#sync').scrollIntoView({ block: 'start' });
  });

  // Replay the recorded scoreboard readings. Do not imply that the browser ran OCR.
  const scan = $('.scan-scene');
  const frames = all('.scan-frame img');
  const result = $('.scan-state');
  const times = ['01:39', '01:34', '01:29'];
  let scanTimers = [];
  function scanFrame(i) {
    frames.forEach((frame, index) => {
      frame.hidden = i !== index;
    });
    $('.clock-read').textContent = times[i];
  }
  function stopScan() {
    scanTimers.forEach(clearTimeout);
    scanTimers = [];
    scan.classList.remove('scanning');
    result.textContent = '已定位交战区间';
  }
  function showScan() {
    stopScan();
    if (reduce.matches) {
      scanFrame(2);
      return;
    }
    scanFrame(0);
    result.textContent = '读取比分与计时器…';
    void scan.offsetWidth;
    scan.classList.add('scanning');
    scanTimers = [
      setTimeout(() => scanFrame(1), 930),
      setTimeout(() => {
        scanFrame(2);
        result.textContent = '排除转播画面…';
      }, 1850),
      setTimeout(stopScan, 3150),
    ];
  }
  $('.replay-scan').addEventListener('click', showScan);

  const editor = $('.editor');
  const preview = $('.cut-preview video');
  const cutAudio = $('.cut-audio');
  const start = $('#start'),
    end = $('#end');
  const cutBtn = $('.play-cut');
  const choices = all('.result-tracks button');
  const modes = all('.output-switch button');
  const draft = $('.make-draft');
  let source = 0,
    cutTick = 0;
  function pauseCut() {
    preview.pause();
    cancelAnimationFrame(cutTick);
    editor.classList.remove('playing');
    setLabels(cutBtn, false, '选区');
  }
  function tickCut() {
    if (preview.paused) return;
    const current = preview.currentTime;
    if (current >= +end.value || preview.ended) {
      pauseCut();
      preview.currentTime = Number(start.value);
      editor.style.setProperty('--frame', percent(+start.value));
      return;
    }
    editor.style.setProperty('--frame', percent(current));
    cutTick = requestAnimationFrame(tickCut);
  }
  function loadCut() {
    if (preview.dataset.source === String(source)) return;
    preview.dataset.source = String(source);
    preview.src = clip(source);
    preview.currentTime = Number(start.value);
  }
  function playCut() {
    pauseViews();
    loadCut();
    if (preview.currentTime < +start.value || preview.currentTime >= +end.value - 0.05)
      preview.currentTime = Number(start.value);
    preview.play().catch((e) => {
      if (e.name === 'AbortError') return;
      pauseCut();
      $('.editor-state').textContent = '无法播放选区，请重新加载页面。';
    });
  }
  preview.addEventListener('play', () => {
    editor.classList.add('playing');
    setLabels(cutBtn, true, '选区');
    cancelAnimationFrame(cutTick);
    cutTick = requestAnimationFrame(tickCut);
  });
  preview.addEventListener('ended', pauseCut);
  cutBtn.addEventListener('click', () => (preview.paused ? playCut() : pauseCut()));
  cutAudio.addEventListener('click', () => {
    mute(cutAudio, preview, '选区', !preview.muted);
    if (!preview.muted && preview.paused) playCut();
  });
  function trim(moved) {
    if (+end.value - +start.value < 0.5) {
      if (moved === start) start.value = +end.value - 0.5;
      else end.value = +start.value + 0.5;
    }
    const from = +start.value,
      to = +end.value;
    const cursor = moved === end ? to : from;
    editor.style.setProperty('--in', percent(from));
    editor.style.setProperty('--out', percent(to));
    editor.style.setProperty('--frame', percent(cursor));
    editor.style.setProperty(
      '--poster',
      `${(Math.min(35, Math.floor((from / duration) * 36)) / 35) * 100}%`,
    );
    $('#duration').value = `${seconds(from)} – ${seconds(to)}`;
    $('#cut-size').value = `${(to - from).toFixed(2)} 秒`;
    start.style.zIndex = from > duration - 1.5 ? '2' : '';
    if (moved) {
      pauseCut();
      loadCut();
      preview.currentTime = cursor;
    }
  }
  trim();
  for (const input of [start, end]) input.addEventListener('input', () => trim(input));
  choices.forEach((btn, i) =>
    btn.addEventListener('click', () => {
      const resume = !preview.paused;
      const time = preview.hasAttribute('src') ? preview.currentTime : Number(start.value);
      pauseCut();
      source = i;
      choices.forEach((c, n) => c.setAttribute('aria-pressed', String(i === n)));
      $('.cut-source').textContent = btn.textContent.trim();
      editor.style.setProperty('--lane', `${(i / 3) * 100}%`);
      preview.poster = `assets/round21/${i}.webp`;
      loadCut();
      preview.currentTime = time;
      if (resume) playCut();
    }),
  );
  function setDraft(enabled) {
    const boxes = choices.map((btn) => btn.getBoundingClientRect());
    editor.classList.toggle('drafting', enabled);
    modes.forEach((btn, i) => btn.setAttribute('aria-pressed', String(Boolean(i) === enabled)));
    draft.querySelector('span').textContent = enabled ? '返回四路视频' : '演示生成剪映草稿';
    $('.editor-state').textContent = enabled
      ? '草稿时间线示意 · 四个视角共用选区，点击轨道切换视角。'
      : '点击缩略图，切换选区的预览视角。';
    if (!reduce.matches)
      choices.forEach((btn, i) => {
        const rect = btn.getBoundingClientRect(),
          before = boxes[i];
        btn.animate(
          [
            {
              transform: `translate(${before.left - rect.left}px,${before.top - rect.top}px) scale(${before.width / rect.width},${before.height / rect.height})`,
              transformOrigin: '0 0',
              opacity: 0.45,
            },
            { transform: 'none', opacity: 1 },
          ],
          { duration: 540, delay: i * 55, easing: 'cubic-bezier(.19,1,.22,1)', fill: 'backwards' },
        );
      });
  }
  modes.forEach((btn, i) => btn.addEventListener('click', () => setDraft(i === 1)));
  draft.addEventListener('click', () => {
    setDraft(!editor.classList.contains('drafting'));
    if (phone.matches || editor.getBoundingClientRect().bottom < 160)
      editor.scrollIntoView({ block: 'center' });
  });

  // Use natural scroll; neither the sticky previews nor their controls intercept wheel events.
  const chapters = all('.chapters a');
  const scenes = chapters.map((a) => $(a.hash));
  const intro = $('.intro');
  const overview = $('#overview'),
    hero = $('.hero-copy'),
    stage = $('.stage'),
    unfoldView = $('.unfold');
  const canUnfold = matchMedia(
    '(min-width: 961px) and (min-height: 670px) and (prefers-reduced-motion: no-preference)',
  );
  function setOpening() {
    overview.classList.toggle('has-unfold', canUnfold.matches);
    const top = overview.getBoundingClientRect().top;
    const distance = overview.offsetHeight - $('.opening').offsetHeight;
    const progress =
      canUnfold.matches && distance > 0 ? clamp(($('.top').offsetHeight - top) / distance) : 0;
    const stageOut = clamp((progress - 0.32) / 0.32);
    intro.style.setProperty('--pass', progress.toFixed(4));
    intro.style.setProperty('--reveal', stageOut.toFixed(4));
    intro.style.setProperty('--labels', clamp((progress - 0.6) / 0.34).toFixed(4));
    hero.inert = progress > 0.35;
    stage.inert = stageOut > 0.5;
    unfoldView.inert = stageOut <= 0.5;
  }
  let scheduled = false,
    activeScene = -1;
  function scrollUpdate() {
    scheduled = false;
    const threshold = phone.matches ? Math.max(415, innerHeight * 0.55) : innerHeight * 0.54;
    const index = Math.max(
      0,
      scenes.findLastIndex((section) => section.getBoundingClientRect().top <= threshold),
    );
    if (index !== activeScene) {
      activeScene = index;
      chapters.forEach((a, i) => {
        if (index === i) a.setAttribute('aria-current', 'step');
        else a.removeAttribute('aria-current');
      });
      if (index === 1) {
        setLayout(false);
        manualLayout = true;
      }
      if (index === 0) manualLayout = false;
    }
    setOpening();
    const box = $('.sequence').getBoundingClientRect();
    if (box.bottom < 0 || box.top > innerHeight) return;
    const unfold = clamp((innerHeight - box.top) / Math.min(innerHeight * 0.65, 450));
    desk.style.setProperty('--fold', reduce.matches ? 0 : (1 - unfold).toFixed(3));
    if (!manualLayout) setLayout(unfold < 0.79 && !reduce.matches);
  }
  function schedule() {
    if (!scheduled) {
      scheduled = true;
      requestAnimationFrame(scrollUpdate);
    }
  }
  addEventListener('scroll', schedule, { passive: true });
  addEventListener('resize', schedule);
  scrollUpdate();
  function autoPlay() {
    if (
      inView &&
      !paused &&
      !reduce.matches &&
      !document.hidden &&
      !$('dialog').open &&
      preview.paused &&
      !playing
    )
      playViews();
  }
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        const showing = entry.intersectionRatio >= 0.35;
        if (entry.target === scan) {
          if (showing) showScan();
          else if (scanTimers.length) stopScan();
        }
        if (entry.target === desk) {
          inView = showing;
          if (showing) autoPlay();
          else {
            pauseViews();
            mute(soloButton, master, '主视角', true);
          }
        }
        if (entry.target === editor && !showing) pauseCut();
      }
    },
    { threshold: [0, 0.35] },
  );
  [desk, scan, editor].forEach((el) => observer.observe(el));
  function suspend() {
    pauseViews();
    pauseCut();
    mute(soloButton, master, '主视角', true);
  }
  document.addEventListener('open-viewer', suspend);
  document.addEventListener('close-viewer', autoPlay);
  document.addEventListener('visibilitychange', () => (document.hidden ? suspend() : autoPlay()));
  reduce.addEventListener('change', () => {
    if (reduce.matches) {
      stopScan();
      suspend();
    } else autoPlay();
    schedule();
  });
})();
