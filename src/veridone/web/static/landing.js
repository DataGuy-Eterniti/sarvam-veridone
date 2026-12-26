// Landing page. It works without this file: every line and every step is then shown at once.

// Links to results made before this page existed looked like /#run/<id>.
if (location.hash.startsWith("#run/")) location.replace(`/app.html${location.hash}`);

const $ = (id) => document.getElementById(id);
const calm = matchMedia("(prefers-reduced-motion: reduce)");
document.documentElement.classList.add("js");

// The notice: lines are handled one by one, and the sun rises with them.
const lines = [...$("lines").children];
const play = $("play");
let timer = 0;
function handled(count) {
  lines.forEach((line, at) => line.classList.toggle("wait", at >= count));
  $("sun").style.setProperty("--up", count);
}
function run() {
  clearTimeout(timer);
  let count = 0;
  handled(0);
  play.disabled = true;
  const next = () => {
    handled(++count);
    if (count < lines.length) timer = setTimeout(next, 750);
    else { play.disabled = false; play.textContent = "Watch it again"; }
  };
  timer = setTimeout(next, 500);
}
if (!calm.matches) {
  handled(0);
  play.hidden = false;
  play.addEventListener("click", run);
  // Plays once by itself when the notice is in view, so nobody has to find the button.
  const seen = new IntersectionObserver(([entry]) => {
    if (!entry.isIntersecting) return;
    seen.disconnect();
    if (!play.disabled) timer = setTimeout(run, 900);
  }, { threshold: 0.3 });
  seen.observe($("lines"));
}

// Steps.
const tabs = [...document.querySelectorAll("[role=tab]")];
function choose(tab, focus) {
  for (const each of tabs) {
    const on = each === tab;
    each.setAttribute("aria-selected", String(on));
    each.tabIndex = on ? 0 : -1;
    $(each.getAttribute("aria-controls")).hidden = !on;
  }
  if (focus) tab.focus();
}
tabs.forEach((tab, at) => {
  tab.addEventListener("click", () => choose(tab));
  tab.addEventListener("keydown", (event) => {
    const to = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1 }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    choose(tabs[(to + tabs.length) % tabs.length], true);
  });
});
choose(tabs[0]);

// Only promise what this server really offers today.
try {
  const status = await (await fetch("/api/status")).json();
  $("voice").hidden = !status.speech;
  const names = (status.languages || []).map((code) =>
    new Intl.DisplayNames([code], { type: "language" }).of(code.split("-")[0]));
  if (names.length > 1) {
    $("tongues").textContent = `Works in ${new Intl.ListFormat("en").format(names)}.`;
    $("tongues").hidden = false;
  }
} catch { /* The page is complete without it. */ }
