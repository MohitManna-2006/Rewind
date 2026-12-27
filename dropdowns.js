"use strict";
(() => {
  const all = (selector) => [...document.querySelectorAll(selector)];
  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text != null) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }
  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "ico");
    svg.setAttribute("aria-hidden", "true");
    const p = document.createElementNS(svg.namespaceURI, "path");
    p.setAttribute("d", name === "down" ? "m6 9 6 6 6-6" : "m4 12 5 5L20 6");
    svg.append(p);
    return svg;
  }
  function init() {
    const style = document.createElement("style");
    style.textContent = `/* Dropdown controls and menus */
.picker {
  background: #fff;
  border-color: #dedcea;
  box-shadow: 0 1px 2px #2116570d;
}
.picker:hover {
  background: #fff;
  border-color: #b9adf5;
}
.picker select {
  color: #17182c;
  font-weight: 550;
  text-overflow: ellipsis;
}
.picker:focus-within,
.picker.is-open {
  outline: none;
  border-color: #8b73f5;
  box-shadow: 0 0 0 3px #6d4aff24;
}
.picker:has(.picker-trigger:focus-visible) {
  border-color: #6d4aff;
  box-shadow: 0 0 0 3px #6d4aff40;
}
.picker .picker-trigger,
.picker .picker-trigger:hover,
.picker .picker-trigger:active:not(:disabled) {
  position: absolute;
  inset: 0;
  z-index: 1;
  width: 100%;
  height: 100%;
  min-height: 0;
  padding: 0;
  border: 0;
  border-radius: inherit;
  background: transparent;
  box-shadow: none;
  transform: none;
  outline: none;
}
.picker .ico.picker-chevron {
  transition: transform 0.16s ease, color 0.16s ease;
}
.picker.is-open .ico.picker-chevron {
  transform: rotate(180deg);
  color: #6d4aff;
}
.picker:has(select:disabled) {
  background: #ffffffa6;
  border-color: #e5e1ef;
  box-shadow: none;
}
.picker-menu {
  position: fixed;
  z-index: 1000;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 6px;
  background: #fff;
  color: #17182c;
  border: 1px solid #e3e0ef;
  border-radius: 14px;
  box-shadow:
    0 12px 32px -8px #2116572e,
    0 3px 8px -2px #21165712;
  animation: picker-in 0.14s ease-out;
  transform-origin: top left;
}
.picker-menu[data-placement="top"] {
  transform-origin: bottom left;
}
.picker-heading {
  padding: 7px 10px 6px;
  color: #6b6e84;
  font-size: 0.73rem;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: 0.01em;
}
.picker-options {
  display: grid;
  gap: 2px;
}
.picker-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-height: 38px;
  padding: 8px 10px;
  border-radius: 8px;
  color: #34364b;
  font-size: 0.86rem;
  font-weight: 450;
  line-height: 1.35;
  letter-spacing: -0.01em;
  text-align: left;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  user-select: none;
  -webkit-tap-highlight-color: transparent;
}
.picker-option.active {
  background: #f5f4fa;
  color: #17182c;
}
.picker-option[aria-selected="true"] {
  background: #f0edff;
  color: #5b3ed6;
  font-weight: 600;
}
.picker-option[aria-selected="true"].active {
  background: #eae5ff;
}
.picker-option[aria-disabled="true"] {
  opacity: 0.5;
  cursor: default;
}
.picker-option .ico {
  width: 16px;
  height: 16px;
  stroke-width: 2.2;
  visibility: hidden;
}
.picker-option[aria-selected="true"] .ico {
  visibility: visible;
}
@keyframes picker-in {
  from {
    opacity: 0;
    transform: translateY(-3px) scale(0.985);
  }
  to {
    opacity: 1;
    transform: none;
  }
}
@media (max-width: 700px), (pointer: coarse) {
  .picker-option {
    min-height: 44px;
    font-size: 0.92rem;
  }
}
@media (forced-colors: active) {
  .picker:focus-within {
    outline: 2px solid Highlight;
  }
  .picker-option.active {
    outline: 2px solid Highlight;
    outline-offset: -2px;
  }
}

.picker.standalone-picker {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  max-width: 100%;
  min-width: 150px;
  min-height: 38px;
  padding: 0;
  overflow: hidden;
  border: 1px solid #dedcea;
  border-radius: 10px;
  background: #fff;
  cursor: pointer;
  transition: background 0.16s, box-shadow 0.16s, border-color 0.16s;
}
.picker.standalone-picker > select {
  appearance: none;
  -webkit-appearance: none;
  width: 100%;
  max-width: 100%;
  min-height: 36px;
  padding: 0 35px 0 14px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  font: 550 0.84rem/1.48 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  letter-spacing: -0.015em;
  color: #17182c;
  text-overflow: ellipsis;
  cursor: pointer;
  outline: none;
}
.picker.standalone-picker > select:disabled {
  opacity: 0.55;
  cursor: default;
}
.picker.standalone-picker > svg.picker-chevron {
  position: absolute;
  right: 10px;
  width: 16px;
  height: 16px;
  color: #51556d;
  pointer-events: none;
}
.picker.standalone-picker > .picker-trigger {
  margin: 0;
  cursor: pointer;
}
.picker.standalone-picker > .picker-trigger:disabled {
  cursor: default;
}
.picker-menu,
.picker-menu * {
  box-sizing: border-box;
}
.picker-menu {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  text-align: left;
  color-scheme: light;
}
.picker-menu[hidden] {
  display: none !important;
}
.picker-menu svg.ico,
.picker.standalone-picker > svg.ico {
  display: inline-block;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linejoin: round;
  stroke-linecap: round;
  flex: none;
}
@media (prefers-reduced-motion: reduce) {
  .picker-menu,
  .picker .ico.picker-chevron {
    animation: none !important;
    transition: none !important;
  }
}

@media (min-width: 761px) {
  #market .split-desk .picker > .ico:first-child {
    display: inline-block;
  }
  #market .split-desk .picker .ico + select {
    padding-left: 35px;
  }
}
@media (min-width: 1001px) and (max-height: 790px) {
  #market .split-desk .toolbar {
    gap: 8px;
  }
}
`;
    document.head.append(style);

  // Custom menus keep the native selects as the source of truth.
  let openPicker = null;
  const pickerSync = [];
  for (const select of all("select")) {
    if (select.multiple || select.size > 1) continue;
    let wrapper = select.closest(".picker");
    const label = select.closest("label");
    const name = select.getAttribute("aria-label") ||
      [...(label ? label.childNodes : [])].filter((n) => n.nodeType === Node.TEXT_NODE)
        .map((n) => n.textContent.trim()).filter(Boolean).join(" ") || select.id;
    if (!wrapper) {
      wrapper = el("span", null, "picker standalone-picker");
      select.before(wrapper);
      wrapper.append(select, icon("down"));
    }
    wrapper.querySelector(":scope > .ico:last-child")?.classList.add("picker-chevron");

    const trigger = el("button", null, "picker-trigger");
    trigger.type = "button";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", select.id + "-options");
    wrapper.append(trigger);
    if (wrapper.classList.contains("standalone-picker") && label) {
      trigger.id = select.id + "-trigger";
      label.htmlFor = trigger.id;
    }
    wrapper.classList.add("enhanced-picker");
    select.tabIndex = -1;
    select.setAttribute("aria-hidden", "true");

    const menu = el("div", null, "picker-menu");
    const heading = el("div", name, "picker-heading");
    heading.setAttribute("aria-hidden", "true");
    const list = el("div", null, "picker-options");
    list.id = select.id + "-options";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", name);
    menu.append(heading, list);
    menu.hidden = true;
    document.body.append(menu);

    let active = 0;
    let search = "";
    let searchTime = 0;
    const isOpen = () => openPicker === controller;

    function sync() {
      const selected = select.options[select.selectedIndex];
      trigger.setAttribute("aria-label", name + ": " + (selected ? selected.textContent : ""));
      trigger.disabled = select.disabled;
      if (select.disabled && isOpen()) close();
    }

    function highlight(index, scroll = true) {
      active = index;
      [...list.children].forEach((item, i) => item.classList.toggle("active", i === index));
      const item = list.children[index];
      if (!item) return;
      trigger.setAttribute("aria-activedescendant", item.id);
      if (scroll) {
        const top = item.offsetTop;
        const bottom = top + item.offsetHeight;
        if (top < menu.scrollTop) menu.scrollTop = top;
        else if (bottom > menu.scrollTop + menu.clientHeight)
          menu.scrollTop = bottom - menu.clientHeight;
      }
    }

    function position() {
      if (!isOpen()) return;
      const rect = wrapper.getBoundingClientRect();
      const margin = 8;
      const gap = 6;
      const vw = document.documentElement.clientWidth;
      const vh = window.innerHeight;
      if (!wrapper.getClientRects().length || rect.bottom < 0 || rect.top > vh) {
        close();
        return;
      }
      const minimum = 210;
      const width = Math.min(Math.max(rect.width, minimum), vw - margin * 2);
      menu.style.width = width + "px";
      menu.style.maxHeight = "";
      const natural = menu.scrollHeight + 2;
      const below = vh - rect.bottom - gap - margin;
      const above = rect.top - gap - margin;
      const up = below < natural && above > below;
      const available = Math.max(0, up ? above : below);
      menu.style.maxHeight = available + "px";
      const height = Math.min(natural, available);
      let left = rect.left;
      if (left + width > vw - margin) left = rect.right - width;
      left = Math.max(margin, Math.min(left, vw - margin - width));
      menu.style.left = left + "px";
      menu.style.top = (up ? rect.top - gap - height : rect.bottom + gap) + "px";
      menu.dataset.placement = up ? "top" : "bottom";
    }

    function close() {
      if (!isOpen()) return;
      openPicker = null;
      menu.hidden = true;
      wrapper.classList.remove("is-open");
      trigger.setAttribute("aria-expanded", "false");
      trigger.removeAttribute("aria-activedescendant");
      search = "";
    }

    function choose(index) {
      const option = select.options[index];
      if (!option || option.disabled || select.disabled) return;
      const changed = select.selectedIndex !== index;
      close();
      trigger.focus({ preventScroll: true });
      if (changed) {
        select.selectedIndex = index;
        select.dispatchEvent(new Event("input", { bubbles: true }));
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
      sync();
    }

    function open() {
      if (select.disabled) return;
      if (openPicker) openPicker.close();
      sync();
      list.replaceChildren(
        ...[...select.options].map((option, i) => {
          const item = el("div", null, "picker-option");
          item.id = select.id + "-option-" + i;
          item.setAttribute("role", "option");
          item.setAttribute("aria-selected", String(i === select.selectedIndex));
          if (option.disabled) item.setAttribute("aria-disabled", "true");
          item.append(el("span", option.textContent), icon("check"));
          item.addEventListener("pointermove", () => {
            if (!option.disabled && active !== i) highlight(i, false);
          });
          item.addEventListener("click", () => choose(i));
          return item;
        }),
      );
      openPicker = controller;
      menu.hidden = false;
      wrapper.classList.add("is-open");
      trigger.setAttribute("aria-expanded", "true");
      position();
      highlight(Math.max(0, select.selectedIndex));
    }

    const controller = {
      close,
      position,
      contains: (target) => wrapper.contains(target) || menu.contains(target),
    };

    function move(index, direction) {
      const count = select.options.length;
      for (let i = index; i >= 0 && i < count; i += direction) {
        if (!select.options[i].disabled) {
          highlight(i);
          return;
        }
      }
    }

    trigger.addEventListener("click", () => {
      if (isOpen()) close();
      else open();
    });
    menu.addEventListener("mousedown", (event) => event.preventDefault());
    trigger.addEventListener("blur", close);
    select.addEventListener("change", sync);

    trigger.addEventListener("keydown", (event) => {
      const key = event.key;
      if (event.ctrlKey || event.metaKey) return;
      if (key === "Tab") {
        close();
        return;
      }
      if (key === "Escape") {
        if (isOpen()) {
          event.preventDefault();
          event.stopPropagation();
          close();
        }
        return;
      }
      if (key === "ArrowDown" || key === "ArrowUp") {
        event.preventDefault();
        if (!isOpen()) open();
        else if (event.altKey && key === "ArrowUp") choose(active);
        else move(active + (key === "ArrowDown" ? 1 : -1), key === "ArrowDown" ? 1 : -1);
        return;
      }
      if (key === "Enter" || key === " ") {
        event.preventDefault();
        if (isOpen()) choose(active);
        else open();
        return;
      }
      if (key === "Home" || key === "End") {
        event.preventDefault();
        if (!isOpen()) open();
        if (key === "Home") move(0, 1);
        else move(select.options.length - 1, -1);
        return;
      }
      if (key.length === 1 && !event.altKey) {
        event.preventDefault();
        if (!isOpen()) open();
        const now = Date.now();
        search = (now - searchTime < 700 ? search : "") + key.toLowerCase();
        searchTime = now;
        const options = [...select.options];
        const start = search.length === 1 ? active + 1 : active;
        for (let offset = 0; offset < options.length; offset++) {
          const i = (start + offset) % options.length;
          if (!options[i].disabled && options[i].textContent.toLowerCase().startsWith(search)) {
            highlight(i);
            break;
          }
        }
      }
    });
    trigger.addEventListener("keyup", (event) => {
      if (event.key === " ") event.preventDefault();
    });
    new MutationObserver(sync).observe(select, {
      attributes: true,
      attributeFilter: ["disabled"],
      childList: true,
      subtree: true,
    });
    trigger.addEventListener("focus", sync);
    pickerSync.push(sync);
    sync();
  }
  document.addEventListener("picker-sync", () => pickerSync.forEach((sync) => sync()));
  document.addEventListener("pointerdown", (event) => {
    if (openPicker && !openPicker.contains(event.target)) openPicker.close();
  });
  window.addEventListener("resize", () => openPicker?.position());
  window.addEventListener(
    "scroll",
    (event) => {
      if (openPicker && !(event.target instanceof Element && event.target.classList.contains("picker-menu")))
        openPicker.position();
    },
    true,
  );
  window.addEventListener("hashchange", () => openPicker?.close());


  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
