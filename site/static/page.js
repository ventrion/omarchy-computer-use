// The project page's three small behaviours: the menu on narrow screens, the table of contents
// following the scroll, and a copy button on every code block. No dependencies, no tracking.
(() => {
  "use strict";

  // -- the menu on narrow screens
  const header = document.querySelector(".site-header");
  const toggle = document.querySelector(".nav-toggle");
  const setMenu = (open) => {
    header.classList.toggle("open", open);
    toggle.setAttribute("aria-expanded", String(open));
  };
  toggle.addEventListener("click", () => setMenu(!header.classList.contains("open")));
  document.querySelectorAll(".site-nav a").forEach((link) => link.addEventListener("click", () => setMenu(false)));

  // -- the table of contents follows the scroll
  const links = [...document.querySelectorAll(".toc a[href^='#']")];
  const known = new Set(links.map((link) => link.getAttribute("href").slice(1)));
  const sections = [...document.querySelectorAll("main section[id]")].filter((section) => known.has(section.id));
  const visible = new Map();
  const mark = (id) => links.forEach((link) => link.classList.toggle("active", link.getAttribute("href") === `#${id}`));
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.set(entry.target.id, entry.boundingClientRect.top);
        else visible.delete(entry.target.id);
      }
      const first = [...visible.entries()].sort((a, b) => a[1] - b[1])[0];
      if (first) mark(first[0]);
    },
    { rootMargin: "-10% 0px -75% 0px" }
  );
  sections.forEach((section) => observer.observe(section));

  // -- a copy button on every code block
  document.querySelectorAll("pre").forEach((pre) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "copy";
    button.setAttribute("aria-label", "Copy to clipboard");
    button.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-copy"/></svg>';
    button.addEventListener("click", async () => {
      const text = (pre.querySelector("code") || pre).innerText;
      let done = false;
      try {
        await navigator.clipboard.writeText(text);
        done = true;
      } catch {
        done = false;
      }
      button.classList.toggle("done", done);
      button.innerHTML = `<svg class="icon" aria-hidden="true"><use href="#i-${done ? "check" : "copy"}"/></svg>`;
      setTimeout(() => {
        button.classList.remove("done");
        button.innerHTML = '<svg class="icon" aria-hidden="true"><use href="#i-copy"/></svg>';
      }, 1600);
    });
    pre.appendChild(button);
  });
})();
