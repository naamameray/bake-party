// Keeps the place on a page: after a refresh the same filters and the same scroll position come back.
// Saved per browser tab (sessionStorage), when the page is left or hidden.
(() => {
  const nav = (performance.getEntriesByType && performance.getEntriesByType('navigation')[0]) || {};
  const refreshed = nav.type === 'reload' || nav.type === 'back_forward';
  let target = null;       // the position still being restored
  window.keepPlace = {
    // What was saved. Only after a refresh or "back", unless always is set
    read(key, always) {
      if (!always && !refreshed) return null;
      try { return JSON.parse(sessionStorage.getItem(key)); } catch (e) { return null; }
    },
    // state() returns what to save besides the scroll position
    track(key, state) {
      const save = () => { try { sessionStorage.setItem(key, JSON.stringify({ ...state(), y: target ?? Math.round(window.scrollY) })); } catch (e) {} };
      window.addEventListener('pagehide', save);
      document.addEventListener('visibilitychange', () => { if (document.hidden) save(); });
    },
    // Lists arrive after the page, so keep going back to y until the page is long enough and has settled.
    // Stops as soon as the user scrolls or taps.
    scroll(y) {
      if (!y) return;
      target = y; history.scrollRestoration = 'manual';
      const start = Date.now(), events = ['wheel', 'touchstart', 'pointerdown', 'keydown'];
      const stop = () => { clearInterval(timer); target = null; history.scrollRestoration = 'auto'; events.forEach(e => window.removeEventListener(e, stop)); };
      const step = () => {
        if (Math.abs(window.scrollY - y) > 1) window.scrollTo({ top: y, behavior: 'instant' });
        const t = Date.now() - start, there = Math.abs(window.scrollY - y) <= 1;
        if (t > 8000 || (there && t > 1500)) stop();
      };
      const timer = setInterval(step, 100);
      events.forEach(e => window.addEventListener(e, stop, { passive: true }));
      step();
    }
  };
})();
