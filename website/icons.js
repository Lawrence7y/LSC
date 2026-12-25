// Each moving part is independent. All icons are decorative, with names on the controls.
// Rendered once at startup by this classic deferred script; choreography lives in icon-effects.css.
(() => {
  const brands = typeof brandPaths === 'object' && brandPaths ? brandPaths : {};
  const brandD = (name) =>
    brands[name] ||
    'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Z';
  let uid = 0;

  // Clapperboard: soft enamel plate, hinged lid with stripe marks, metal pin and sheen sweep.
  const brandArt = () => {
    const id = `lsc-cb-${++uid}`;
    return `
      <defs>
        <linearGradient id="${id}-sheen" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0" stop-color="#fff" stop-opacity="0"/>
          <stop offset=".5" stop-color="#fff" stop-opacity=".8"/>
          <stop offset="1" stop-color="#fff" stop-opacity="0"/>
        </linearGradient>
        <clipPath id="${id}-clip"><rect x="1.9" y="9.3" width="20.2" height="12.6" rx="2.8"/></clipPath>
      </defs>
      <g class="cb-body-g">
        <rect class="cb-plate" x="1.9" y="9.3" width="20.2" height="12.6" rx="2.8" fill="currentColor" fill-opacity=".12" stroke="none"/>
        <rect class="cb-frame" x="1.9" y="9.3" width="20.2" height="12.6" rx="2.8"/>
        <path class="cb-seam" d="M4.8 11.7h14.4" stroke-width=".95" opacity=".24"/>
        <g class="go-wrap">
          <circle class="play-halo" cx="12.1" cy="16.1" r="4.1" stroke-width=".95" stroke-dasharray="2.4 2.4"/>
          <path class="go" d="M10.15 13.55v5.1l4.4-2.55Z" stroke-width="1.15" fill="currentColor"/>
        </g>
        <g clip-path="url(#${id}-clip)" stroke="none">
          <path class="cb-sheen" d="M-12 8.5h5.5l-4.2 14h-5.5Z" fill="url(#${id}-sheen)"/>
        </g>
      </g>
      <g class="lid">
        <path class="lid-plate" d="M2.2 9.25 2.85 5.65h18.4l.6 3.6Z" fill="currentColor" fill-opacity=".15" stroke="none"/>
        <path class="lid-edge" d="M2.2 9.25 2.85 5.65h18.4l.6 3.6Z"/>
        <path class="lid-stripes" d="m6.1 5.75-1.85 3.4M10.5 5.75l-1.85 3.4m7.2-3.4-1.85 3.4m7.2-3.4-1.85 3.4" stroke-width="1.45" opacity=".34"/>
        <path class="lid-glint" d="M3.5 6.35h16.9" stroke="#fff" stroke-width=".8" opacity=".6"/>
      </g>
      <circle class="hinge-pin" cx="3.45" cy="9.25" r="1.1" fill="#fff" stroke-width="1.15"/>`;
  };

  // Six spectral bars: solid rounded columns read cleanly from 20px to 60px.
  // --n drives phase/stagger in CSS; --p is the resting chord pose for selected links.
  const eqHeights = [5.5, 11.5, 18, 9.5, 15.5, 6.5];
  const eqPoses = [0.62, 1.06, 0.82, 1.14, 0.7, 0.96];
  const soundArt = `
    <g class="eq-rig">
      ${eqHeights
        .map((h, n) => {
          const x = (2.5 + 3.8 * n - 1.175).toFixed(3);
          const y = (12 - h / 2).toFixed(2);
          return `<rect class="eq-bar" x="${x}" y="${y}" width="2.35" height="${h}" rx="1.175" fill="currentColor" stroke="none" style="--n:${n};--p:${eqPoses[n]}"/>`;
        })
        .join('')}
      <circle class="sound-pulse" cx="12" cy="12" r="10.4" stroke-width="1.15" fill="none"/>
    </g>`;

  const cutArt = `
    <g class="cut-rig">
      <g class="blade blade-a">
        <circle class="grip" cx="5.5" cy="6.3" r="2.95" fill="currentColor" fill-opacity=".13" stroke="none"/>
        <circle class="bow" cx="5.5" cy="6.3" r="2.95"/>
        <path class="shank" d="M7.65 8.35 19.7 18.5"/>
        <path class="bevel" d="M10.6 11 18.1 17.3" stroke-width=".85" opacity=".42"/>
      </g>
      <g class="blade blade-b">
        <circle class="grip" cx="5.5" cy="17.7" r="2.95" fill="currentColor" fill-opacity=".13" stroke="none"/>
        <circle class="bow" cx="5.5" cy="17.7" r="2.95"/>
        <path class="shank" d="M7.65 15.65 19.7 5.5"/>
        <path class="bevel" d="M10.6 13 18.1 6.7" stroke-width=".85" opacity=".42"/>
      </g>
      <g class="pivot-g">
        <circle class="pivot-cap" cx="11.6" cy="12" r="1.42" fill="#fff" stroke-width="1.15"/>
        <path class="pivot-slot" d="M10.75 12h1.7" stroke-width="1.05"/>
      </g>
      <path class="cut-flash" d="M20.2 10.4v3.2M18.6 12h3.2" stroke-width="1.35"/>
    </g>`;

  // Brand marks decomposed into exact subpaths so each part moves on its own mechanism.
  const platformArt = {
    bilibili: `
      <g class="bl-tv-g">
        <path class="bl-ant bl-ant-l" d="M5.85 2.65 8.6 4.9" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round"/>
        <path class="bl-ant bl-ant-r" d="M18.15 2.65 15.4 4.9" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round"/>
        <path class="bl-body" fill="currentColor" stroke="none" fill-rule="evenodd" d="M5.333 4.653H18.667C20.177 4.707 21.436 5.231 22.44 6.227C23.444 7.222 23.964 8.476 24 9.987L24 17.347C23.964 18.857 23.444 20.116 22.44 21.12S20.178 22.644 18.667 22.68L5.333 22.68C3.823 22.644 2.564 22.124 1.56 21.12S0.036 18.858 0 17.347L0 9.987C0.036 8.476 0.556 7.222 1.56 6.227C2.564 5.231 3.822 4.707 5.333 4.653ZM5.333 7.24C4.587 7.258 3.96 7.516 3.453 8.013C2.947 8.511 2.684 9.143 2.667 9.907L2.667 17.427C2.684 18.191 2.947 18.822 3.453 19.32C3.96 19.818 4.587 20.076 5.333 20.093L18.667 20.093C19.413 20.076 20.04 19.818 20.547 19.32C21.053 18.822 21.316 18.191 21.333 17.427L21.333 9.907C21.316 9.142 21.053 8.511 20.547 8.013C20.04 7.516 19.413 7.258 18.667 7.24Z"/>
        <rect class="bl-eye" x="6.667" y="11.107" width="2.666" height="3.84" rx="1.2" fill="currentColor" stroke="none"/>
        <rect class="bl-eye" x="14.667" y="11.107" width="2.666" height="3.84" rx="1.2" fill="currentColor" stroke="none"/>
      </g>`,
    tiktok: `
      <g class="tk-unit">
        <g class="tk-echo-off"><path class="tk-echo" fill="currentColor" stroke="none" d="${brandD('tiktok')}"/></g>
        <path class="tk-note" fill="currentColor" stroke="none" d="${brandD('tiktok')}"/>
      </g>`,
    huya: `
      <g class="hy-unit">
        <path class="hy-head" fill="currentColor" stroke="none" fill-rule="evenodd" d="M6 5.7L5 2L9 3.5L11 1L13 3.5L17 2L16 5.7L18 5.7C22 6 24 8 23 12L22 17C21.1 21 17.2 22 12 22S2.3 21 1.6 17L1 12C0.4 8 3 6 6 5.7ZM7.2 9.2C2.5 9.2 3.2 17 8.9 17L15.1 17C20.8 17 21.6 9.2 16.8 9.2Z"/>
        <g class="hy-gaze">
          <rect class="hy-eye" x="6.8" y="11" width="2.4" height="4" rx="1.2" fill="currentColor" stroke="none"/>
          <rect class="hy-eye" x="14.8" y="11" width="2.4" height="4" rx="1.2" fill="currentColor" stroke="none"/>
        </g>
      </g>`,
    douyu: `
      <g class="dy-unit">
        <g class="dy-swim">
          <path class="dy-body" fill="currentColor" stroke="none" fill-rule="evenodd" d="M2 11q2-6 9-5l5-4v5l4-4-1 7 5-2-2 6 1 4-5-1C13 23 4 22 1 16l3-1-4-2zM6 12a3.6 3.6 0 1 0 7.2 0A3.6 3.6 0 0 0 6 12Z"/>
          <circle class="dy-iris" cx="9.6" cy="12" r="2.1" fill="currentColor" stroke="none"/>
        </g>
        <g class="dy-bubbles" fill="currentColor" stroke="none">
          <circle class="dy-bubble b1" cx="2.2" cy="9.8" r=".95"/>
          <circle class="dy-bubble b2" cx="3.2" cy="8.4" r=".68"/>
        </g>
      </g>`,
    kuaishou: `
      <g class="ks-unit">
        <path class="ks-body" fill="currentColor" stroke="none" fill-rule="nonzero" d="M18.315 12.264C20.645 12.264 22.533 14.144 22.533 16.464L22.533 19.8C22.533 22.12 20.645 24 18.315 24L12.113 24A4.218 4.218 0 0 1 8.09 21.062L4.414 22.895A2.04 2.04 0 0 1 1.683 21.992A2.015 2.015 0 0 1 1.467 21.085L1.467 15.145A2.03 2.03 0 0 1 3.502 13.121A2.044 2.044 0 0 1 4.421 13.339L8.094 15.189A4.218 4.218 0 0 1 12.114 12.264ZM18.253 14.426L12.175 14.426C11.022 14.426 10.085 15.347 10.085 16.491L10.067 19.738C10.067 20.886 10.992 21.819 12.14 21.838L18.253 21.838C19.406 21.838 20.343 20.916 20.362 19.773L20.362 16.526A2.104 2.104 0 0 0 18.288 14.426ZM4.18 15.72A0.554 0.554 0 0 0 3.625 16.262L3.625 19.996A0.556 0.556 0 0 0 4.423 20.492L4.433 20.488L7.896 18.732L7.896 17.51L4.429 15.78A0.557 0.557 0 0 0 4.18 15.72Z"/>
        <g class="ks-reels-g">
          <path class="ks-reels" fill="currentColor" stroke="none" fill-rule="nonzero" d="M9.28 0A5.667 5.667 0 0 1 14.26 2.965A4.921 4.921 0 0 1 17.62 1.648C20.334 1.648 22.533 3.825 22.533 6.511C22.533 9.197 20.333 11.374 17.621 11.374A4.921 4.921 0 0 1 13.625 9.34A5.651 5.651 0 0 1 9.28 11.374C6.149 11.374 3.61 8.828 3.61 5.687C3.61 2.546 6.149 0 9.28 0ZM17.62 3.926C16.179 3.926 15.01 5.083 15.01 6.511S16.179 9.096 17.62 9.096C19.063 9.096 20.232 7.939 20.232 6.511S19.063 3.926 17.621 3.926ZM9.28 2.287A3.395 3.395 0 0 0 5.89 5.687C5.89 7.564 7.408 9.087 9.28 9.087A3.395 3.395 0 0 0 12.67 5.687C12.67 3.809 11.152 2.287 9.28 2.287Z"/>
          <path class="ks-spoke ks-spoke-l" d="M9.28 3.59v2.1m1.82 1.05-1.82-1.05m-1.82 1.05 1.82-1.05" fill="none" stroke="currentColor" stroke-width=".8" stroke-linecap="round"/>
          <path class="ks-spoke ks-spoke-r" d="M17.62 4.91v1.6m1.375 2.4-1.375-.8m-1.375.8 1.375-.8" fill="none" stroke="currentColor" stroke-width=".75" stroke-linecap="round"/>
        </g>
      </g>`,
    xiaohongshu: `<g class="xhs-flip"><path class="xhs-mark" fill="currentColor" stroke="none" d="${brandD('xiaohongshu')}"/></g>`,
    sinaweibo: `
      <g class="wb-unit">
        <path class="wb-body" fill="currentColor" stroke="none" fill-rule="nonzero" d="M10.098 20.323C6.121 20.714 2.684 18.917 2.426 16.303C2.167 13.694 5.185 11.256 9.166 10.862C13.145 10.468 16.579 12.266 16.837 14.88C17.096 17.48 14.078 19.929 10.1 20.319L10.098 20.323ZM9.05 17.219C8.666 17.835 7.842 18.103 7.221 17.821C6.609 17.542 6.428 16.83 6.815 16.228C7.194 15.633 7.991 15.367 8.608 15.627C9.23 15.89 9.428 16.599 9.05 17.219ZM10.32 15.592C10.179 15.829 9.871 15.945 9.631 15.845C9.395 15.755 9.318 15.484 9.454 15.259C9.592 15.032 9.89 14.913 10.126 15.019C10.365 15.109 10.441 15.379 10.306 15.62L10.32 15.592ZM10.496 12.873C8.603 12.38 6.463 13.323 5.639 14.991C4.803 16.695 5.613 18.582 7.525 19.201C9.508 19.841 11.843 18.86 12.657 17.022C13.457 15.229 12.456 13.38 10.496 12.873ZM18.059 11.649C17.713 11.544 17.489 11.469 17.654 11.034C18.029 10.057 18.074 9.23 17.654 8.63C16.873 7.518 14.739 7.577 12.29 8.6C12.29 8.6 11.524 8.931 11.719 8.329C12.095 7.112 12.034 6.105 11.449 5.52C10.111 4.183 6.58 5.565 3.561 8.6C1.309 10.87 0 13.273 0 15.348C0 19.329 5.099 21.743 10.086 21.743C16.622 21.743 20.974 17.942 20.974 14.923C20.974 13.101 19.427 12.069 18.059 11.639L18.059 11.649Z"/>
        <path class="wb-wave wb-w1" fill="currentColor" stroke="none" d="M19.967 6.557C19.201 5.701 18.059 5.37 17.007 5.595C16.571 5.685 16.301 6.106 16.391 6.527C16.481 6.947 16.902 7.218 17.323 7.129C17.834 7.024 18.39 7.173 18.765 7.594C19.141 8.015 19.231 8.571 19.081 9.067C18.945 9.473 19.17 9.923 19.591 10.059C19.996 10.178 20.448 9.954 20.583 9.547C20.913 8.526 20.703 7.369 19.937 6.512L19.967 6.557Z"/>
        <path class="wb-wave wb-w2" fill="currentColor" stroke="none" d="M22.385 4.362C20.809 2.605 18.48 1.943 16.331 2.394C15.835 2.498 15.519 2.981 15.625 3.475C15.729 3.971 16.211 4.288 16.707 4.182C18.239 3.851 19.892 4.332 21.003 5.565C22.115 6.811 22.432 8.508 21.95 9.981C21.785 10.461 22.056 10.988 22.536 11.138C23.015 11.303 23.527 11.034 23.693 10.552C24.368 8.464 23.934 6.074 22.355 4.317L22.385 4.362Z"/>
      </g>`,
    twitch: `
      <g class="tw-bubble">
        <path class="tw-body" fill="currentColor" stroke="none" fill-rule="evenodd" d="M6 0L1.714 4.286L1.714 19.714L6.857 19.714L6.857 24L11.143 19.714L14.571 19.714L22.286 12L22.286 0ZM20.571 11.143L17.143 14.571L13.714 14.571L10.714 17.571L10.714 14.571L6.857 14.571L6.857 1.714L20.571 1.714Z"/>
        <g class="tw-eyes">
          <rect class="tw-eye tw-e1" x="11.571" y="4.714" width="1.715" height="5.143" fill="currentColor" stroke="none"/>
          <rect class="tw-eye tw-e2" x="16.286" y="4.714" width="1.714" height="5.143" fill="currentColor" stroke="none"/>
        </g>
      </g>`,
    kick: `
      <g class="kk-unit" fill="currentColor" stroke="none">
        <path class="kk-stem" d="M1.333 0h8v24h-8Z"/>
        <path class="kk-up" d="M14.667 0h8v2.667h-8ZM12 2.667h10.667v2.666h-10.667ZM9.333 5.333h13.334v2.667h-13.334ZM9.333 8h10.667v2.667h-10.667Z"/>
        <path class="kk-dn" d="M9.333 10.667h8v8h-8ZM12 18.667h10.667v2.666h-10.667ZM14.667 21.333h8v2.667h-8ZM17.333 13.333h2.667v5.334h-2.667ZM20 16h2.667v2.667h-2.667Z"/>
      </g>`,
  };

  const paths = {
    brand: brandArt,
    cut: cutArt,
    sound: soundArt,
    ...platformArt,
    windows:
      '<g fill="currentColor" stroke="none"><path d="M1 1h10v10H1z"/><path d="M13 1h10v10H13z"/><path d="M1 13h10v10H1z"/><path d="M13 13h10v10H13z"/></g>',
    download:
      '<path d="M3 15v3.5A2.5 2.5 0 0 0 5.5 21h13a2.5 2.5 0 0 0 2.5-2.5V15"/><path class="drop" d="M12 2v13m-5-5 5 5 5-5"/>',
    triangle:
      '<path d="M5 3.7c0-1.65 1.8-2.65 3.2-1.82l13.1 8.3a2.15 2.15 0 0 1 0 3.64l-13.1 8.3C6.8 22.95 5 21.95 5 20.3Z" fill="currentColor" stroke="none"/>',
    play: '<circle class="ring" cx="12" cy="12" r="9.8"/><path class="go" d="M10 8.7v6.6l5.3-3.3Z" stroke-width="1.25" fill="currentColor"/>',
    expand: '<path d="M3 8V3h5M16 3h5v5M21 16v5h-5M8 21H3v-5"/>',
    align: '<g class="apart"><path d="M2 5h13M9 19h13"/></g><path d="M5 12h14M12 2v20"/>',
    grid: `<g class="grid-tiles">${[
      [2, 2],
      [13.5, 2],
      [2, 13.5],
      [13.5, 13.5],
    ]
      .map(([x, y], n) => `<rect class="g-tile gt-${n + 1}" x="${x}" y="${y}" width="8.5" height="8.5" rx="2.15"/>`)
      .join('')}</g>`,
    scan: `
      <path class="scan-corners" d="M2.5 8V5a2.5 2.5 0 0 1 2.5-2.5h2.5M16.5 2.5H19a2.5 2.5 0 0 1 2.5 2.5V8M21.5 16v3a2.5 2.5 0 0 1-2.5 2.5h-2.5M7.5 21.5H5a2.5 2.5 0 0 1-2.5-2.5V16"/>
      <path class="scan-ticks" d="M8 8.5v7m4-7v7m4-7v7" stroke-width="1.5" opacity=".38"/>
      <path class="scan-glow" d="M3.2 12h17.6" stroke-width="4.5" fill="none"/>
      <path class="laser" d="M3.2 12h17.6"/>`,
    export:
      '<path class="launch" d="M12 15.5V2.4m-4.8 4.9L12 2.5l4.8 4.8"/><path class="tray" d="M7.5 9.2H5.2a2.2 2.2 0 0 0-2.2 2.2v7.4a2.2 2.2 0 0 0 2.2 2.2h13.6a2.2 2.2 0 0 0 2.2-2.2v-7.4a2.2 2.2 0 0 0-2.2-2.2h-2.3"/>',
    pause: `
      <g class="pa-unit">
        <rect class="pa-bar pa-a" x="5.6" y="4.4" width="4.4" height="15.2" rx="1.6" fill="currentColor" fill-opacity=".14"/>
        <rect class="pa-bar pa-b" x="14" y="4.4" width="4.4" height="15.2" rx="1.6" fill="currentColor" fill-opacity=".14"/>
      </g>`,
    replay:
      '<g class="rp-spin"><path class="rp-arc" d="M3.2 12a8.8 8.8 0 1 0 2.6-6.3L3.2 8"/><path class="rp-head" d="M3.2 3.2v4.8H8"/></g>',
    check:
      '<g class="check-unit"><path class="check-mark" pathLength="1" d="M4.4 12.7 9.5 17.8 19.7 6.4"/><circle class="check-glint" cx="19.7" cy="5.9" r="1.35" fill="currentColor" stroke="none"/></g>',
    chevron:
      '<g class="chev-unit"><path class="chev-ghost" d="m9.2 5.4 6.6 6.6-6.6 6.6"/><path class="chev-body" d="m9.2 5.4 6.6 6.6-6.6 6.6"/></g>',
    volume: `
      <g class="vol-unit">
        <path class="vol-body" d="M11.2 4.4 6.4 8.5H3.7a1.7 1.7 0 0 0-1.7 1.7v3.6a1.7 1.7 0 0 0 1.7 1.7h2.7l4.8 4.1Z" fill="currentColor" fill-opacity=".14"/>
        <path class="vol-w1" d="M15 8.5a5.2 5.2 0 0 1 0 7"/>
        <path class="vol-w2" d="M18.1 5.6a9.4 9.4 0 0 1 0 12.8"/>
      </g>`,
    record:
      '<circle class="ring" cx="12" cy="12" r="10"/><circle class="blink" cx="12" cy="12" r="4.8" stroke="none" fill="currentColor"/>',
    folder:
      '<path d="M2 19V5a2 2 0 0 1 2-2h5l3 3h8a2 2 0 0 1 2 2v11"/><path class="cover" fill="currentColor" fill-opacity=".22" d="M2 11h20v7a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z"/>',
    movie:
      '<rect x="2" y="3" width="20" height="18" rx="4"/><path class="go" d="M10 8.5v7l5.6-3.5Z" fill="currentColor"/>',
    store:
      '<path d="M3 7h18v13a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 20Z"/><path d="M8.3 7V6a3.7 3.7 0 1 1 7.4 0v1"/><path class="box" stroke="none" fill="currentColor" d="M8 10h3.5v3.5H8zm4.5 0H16v3.5h-3.5zM8 14.5h3.5V18H8zm4.5 0H16V18h-3.5z"/>',
    settings:
      '<path d="m9 4 1-2h4l1 2 2 1 2-.3 2 3.5-1.5 1.8v4l1.5 1.8-2 3.5-2-.3-2 1-1 2h-4l-1-2-2-1-2 .3-2-3.5L4.5 14v-4L3 8.2l2-3.5L7 5Z"/><circle cx="12" cy="12" r="3.6"/>',
    zoom: '<circle cx="10" cy="10" r="7.3"/><path d="m16 16 5.5 5.5M7 10h6m-3-3v6"/>',
    plus: '<path d="M4 12h16"/><path class="vertical" d="M12 4v16"/>',
    close: '<path d="M5 5 19 19M5 19 19 5"/>',
    arrow: '<path d="M3 12h18m-7-7 7 7-7 7"/>',
    external: '<path d="M5 19 19 5M6 5h13v13"/>',
    menu: '<path d="M3 8h18"/><path d="M3 16h18"/>',
  };

  for (const node of document.querySelectorAll('[data-icon]')) {
    if (node.dataset.iconMounted === '1') continue;
    node.dataset.iconMounted = '1';
    const name = node.dataset.icon;
    const entry = paths[name];
    const drawing =
      typeof entry === 'function'
        ? entry()
        : entry ||
          (brands[name]
            ? `<path fill="currentColor" stroke="none" d="${brandD(name)}"/>`
            : '<circle cx="12" cy="12" r="8.5"/>');
    node.setAttribute('aria-hidden', 'true');
    node.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">${drawing}</svg>`;
  }
})();
