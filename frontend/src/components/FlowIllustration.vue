<template>
  <svg class="flow-art" viewBox="0 0 760 560" fill="none" aria-hidden="true" focusable="false">
    <defs>
      <linearGradient id="porcelain" x1="0" y1="0" x2=".8" y2="1">
        <stop stop-color="white" /><stop offset=".65" stop-color="#f9fcff" /><stop offset="1" stop-color="#e7efff" />
      </linearGradient>
      <linearGradient id="edge">
        <stop stop-color="#cad9fb" /><stop offset=".45" stop-color="#e5eeff" /><stop offset=".51" stop-color="#cfdeff" />
        <stop offset=".92" stop-color="#aebff4" /><stop offset="1" stop-color="#c1d3ff" />
      </linearGradient>
      <linearGradient id="blue" x1=".15" y1="0" x2=".72" y2="1">
        <stop stop-color="#71a6ff" /><stop offset=".46" stop-color="#4978ff" /><stop offset="1" stop-color="#304de3" />
      </linearGradient>
      <linearGradient id="deep">
        <stop stop-color="#3055db" /><stop offset=".45" stop-color="#5488ff" /><stop offset=".51" stop-color="#3559f5" />
        <stop offset=".95" stop-color="#253dc9" /><stop offset="1" stop-color="#465ee9" />
      </linearGradient>
      <filter id="soft" x="-50%" y="-80%" width="200%" height="300%">
        <feDropShadow dx="0" dy="14" stdDeviation="13" flood-color="#2148ad" flood-opacity=".18" />
      </filter>
      <filter id="lift" x="-50%" y="-80%" width="200%" height="300%">
        <feDropShadow dx="0" dy="18" stdDeviation="16" flood-color="#1f46e6" flood-opacity=".35" />
      </filter>
      <path id="face" d="M-124-11 -18-70Q0-80 18-70L124-11Q143 0 124 11L18 70Q0 80-18 70L-124 11Q-143 0-124-11Z" />
      <path id="side" d="M-133.5 0V18Q-133 24-124 29L-18 88Q0 98 18 88L124 29Q133 24 133.5 18V0Z" />
      <g id="tile">
        <use href="#side" fill="url(#edge)" />
        <use href="#face" fill="url(#porcelain)" stroke="white" stroke-width="2.4" />
      </g>
      <g id="hub">
        <use href="#face" y="34" stroke="#85a5ff" stroke-width="1.5" stroke-dasharray="6 6" />
        <use href="#tile" filter="url(#soft)" />
      </g>
      <g id="point">
        <ellipse rx="7" ry="4.5" fill="currentColor" />
        <ellipse rx="3.5" ry="2" fill="white" />
      </g>
      <path id="lane" d="M-275-35 -214 0 -275 35M-20-175 0-163 20-175M-20 175 0 163 20 175M275-35 214 0 275 35" />
      <path id="trace" d="M-390-146 -344-120 Q-330-111-316-120L-211-179Q-197-187-183-179L-87-125M-390-10-253-87M-122-285-11-222Q0-216 11-222L122-285M-174-95 -56-161" />
      <path id="wires" d="M160 170 600 418M160 418 600 170" />
    </defs>
    <g stroke="currentColor" stroke-width="1.5" opacity=".43" transform="translate(380 294)">
      <use href="#trace" /><use href="#trace" transform="scale(-1 1)" />
      <use href="#trace" transform="scale(1 -1)" /><use href="#trace" transform="scale(-1)" />
      <use href="#lane" />
      <use href="#face" transform="scale(2.12)" stroke-width=".65" stroke-dasharray="3 4" />
      <use href="#face" transform="scale(2.9)" stroke-width=".6" />
    </g>
    <g fill="currentColor" opacity=".85">
      <use href="#point" x="127" y="207" /><use href="#point" x="633" y="207" />
      <use href="#point" x="293" y="169" /><use href="#point" x="467" y="419" />
      <use href="#point" x="594" y="294" /><use href="#point" x="166" y="294" />
      <use href="#point" x="380" y="73" /><use href="#point" x="380" y="513" />
      <use href="#point" x="127" y="381" /><use href="#point" x="633" y="381" />
    </g>
    <use href="#wires" stroke="currentColor" stroke-width="6" opacity=".18" />
    <use href="#wires" stroke="currentColor" stroke-width="2" />
    <use href="#wires" class="signal" stroke="#486cff" stroke-width="3.5" stroke-linecap="round" stroke-dasharray="9 117" />
    <g stroke-width="4" stroke-linecap="round" stroke-linejoin="round">
      <g transform="translate(160 155)">
        <use href="#hub" transform="scale(.56)" />
        <g transform="matrix(.92 .52 -.92 .52 0 0)" stroke="#4a76ef">
          <path d="M-13-17V12M13-8C13 5 6 11-8 11" />
          <circle cx="-13" cy="17" r="5" /><circle cx="13" cy="-13" r="5" />
        </g>
      </g>
      <g transform="translate(600 155)">
        <use href="#hub" transform="scale(.56)" />
        <g transform="matrix(.92 -.52 .92 .52 0 0)" stroke="#7465ea">
          <path d="m0-21 16 7v12Q16 12 0 21Q-16 12-16-2v-12Z" /><path d="m-6 0 5 5 9-11" />
        </g>
      </g>
      <g transform="translate(160 403)">
        <use href="#hub" transform="scale(.56)" />
        <path transform="matrix(.92 .52 -.92 .52 0 0)" stroke="#3574e8" d="m-11-11-11 11 11 11m22-22 11 11-11 11M5-17-5 17" />
      </g>
      <g transform="translate(600 403)">
        <use href="#hub" transform="scale(.56)" />
        <path transform="matrix(.92 -.52 .92 .52 0 0)" stroke="#199ea7" d="m0-20 18 10v20L0 20l-18-10v-20Zm0 40V0l18-10M0 0l-18-10M-9-15 9-5" />
      </g>
    </g>
    <g transform="translate(380 300)">
      <use href="#face" transform="translate(0 39) scale(1.28)" stroke="currentColor" stroke-width="1.1" stroke-dasharray="5 5" opacity=".65" />
      <use href="#tile" y="19" filter="url(#soft)" />
      <use href="#tile" y="-8" filter="url(#soft)" />
      <g transform="translate(0 -44)" filter="url(#lift)">
        <use href="#side" fill="url(#deep)" />
        <use href="#face" fill="url(#blue)" stroke="#91bbff" stroke-width="1.5" />
        <use href="#face" transform="scale(.93)" stroke="white" opacity=".24" />
        <g transform="matrix(2.2 -1.24 2.2 1.24 -88 0)">
          <path d="M9.5 12 H16.5 C20 12 21.5 20 26.5 20 H30" stroke="#ffffff" stroke-width="3.8" stroke-linecap="round" />
          <path d="M9.5 28 H16.5 C20 28 21.5 20 26.5 20" stroke="#cee5ff" stroke-width="3.8" stroke-linecap="round" />
          <circle cx="9" cy="12" r="3.4" fill="#ffffff" />
          <circle cx="9" cy="28" r="3.4" fill="#cee5ff" />
          <circle cx="31.5" cy="20" r="4" fill="#6ee7b7" />
        </g>
        <path d="m79 45 27-15" stroke="#99d6ff" stroke-linecap="round" stroke-width="4" />
      </g>
      <path d="m-97 39 23 13m-23 13 23 13" stroke="#6897fa" stroke-linecap="round" stroke-width="4" stroke-dasharray="1 8" />
    </g>
  </svg>
</template>

<style scoped>
.flow-art { display: block; color: #85a7fa; width: 100%; }
.signal { animation: transmit 5s linear infinite; }

@keyframes transmit {
  to { stroke-dashoffset: -252; }
}

@media (prefers-reduced-motion: reduce) {
  .signal { animation: none; }
}
</style>
