import { createApp } from 'vue'
import App from './App.vue'
import './style.css'

// Touch devices: the browser's :hover sticks to the last tapped spot, which made
// an untouched R1 option look pre-selected. CSS media queries cover honest
// browsers; this runtime flag also covers ones that misreport themselves as
// "fine pointer / hover" devices (some Android WebViews). Once any real touch
// happens, hover decoration is disabled for the rest of the session — the very
// first word and every word after it.
function flagTouchMode() {
  document.documentElement.classList.add('touch-mode')
}
if (window.matchMedia('(pointer: coarse)').matches) flagTouchMode()
window.addEventListener('touchstart', flagTouchMode, { once: true, passive: true })

createApp(App).mount('#app')
