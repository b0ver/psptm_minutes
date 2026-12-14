// Current admitted-call controls only. Never use names, chat or historic roster.
(() => {
  if (window.__agentArmOccupancy) return;
  let armed = false, since = null, last = null;
  const excluded = '[role="log"], [role="dialog"], [data-testid="chat-messages"], .yamb-chat';
  const visible = node => node && !node.closest(excluded) &&
    node.getBoundingClientRect().width > 0 && node.getBoundingClientRect().height > 0 &&
    getComputedStyle(node).visibility === 'visible' && !node.disabled &&
    node.getAttribute('aria-disabled') !== 'true';
  function occupancy() {
    if (!armed || document.visibilityState !== 'visible' || navigator.onLine === false) return 'unknown';
    const leave = [...document.querySelectorAll('button[aria-label="Выйти из встречи"]')].filter(visible);
    const totals = [...document.querySelectorAll('button[aria-label="Участники"]')].filter(visible);
    // The admitted guest's live departure control establishes local presence;
    // the call's total must include this guest. Zero/missing/ambiguous != alone.
    if (leave.length !== 1 || totals.length !== 1) return 'unknown';
    const text = totals[0].innerText.trim().replace(/\s+/g, ' ');
    const match = /^(?:Участники\s*)?([1-9]\d{0,3})$/.exec(text);
    if (!match) return 'unknown';
    return Number(match[1]) === 1 ? 'only_bot' : 'occupied';
  }
  function sample() {
    const at = performance.now(), status = occupancy();
    // A suspended/blocked document must rebuild the entire evidence interval.
    if (last === null || at < last || at - last > 2500 || status !== 'only_bot') since = null;
    if (status === 'only_bot' && since === null) since = at;
    last = at;
    return {version: 1, status, seconds: since === null ? 0 : (at - since) / 1000};
  }
  window.__agentArmOccupancy = () => {armed = true; return sample();};
  window.__agentSampleOccupancy = sample;
  // Observe short participant returns between Python polls as well.
  new MutationObserver(sample).observe(document, {subtree: true, childList: true,
    characterData: true, attributes: true});
  setInterval(sample, 500);
})();
