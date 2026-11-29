import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { createContext, SourceTextModule, SyntheticModule } from "node:vm";

const sourceRoot = new URL("../../web/js/", import.meta.url);

export function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function createElement(tagName = "div") {
  const classes = new Set();
  const listeners = new Map();
  const attributes = new Map();
  let value = null;
  let ownText = "";
  const element = {
    tagName: tagName.toUpperCase(),
    children: [],
    parentNode: null,
    dataset: {},
    checked: false,
    disabled: false,
    get value() {
      if (this.tagName === "SELECT") {
        if (value !== null) return this.options.some((option) => option.value === value) ? value : "";
        return this.options[0]?.value || "";
      }
      return value || "";
    },
    set value(next) { value = String(next); },
    get textContent() { return ownText + this.children.map((child) => child.textContent).join(""); },
    set textContent(text) {
      this.replaceChildren();
      ownText = String(text);
    },
    set innerHTML(html) {
      if (html !== "") throw new Error("The test DOM only accepts empty innerHTML; render text with textContent");
      this.replaceChildren();
    },
    get options() { return this.children.filter((child) => child.tagName === "OPTION"); },
    get selectedOptions() { return this.options.filter((option) => option.value === this.value); },
    get className() { return [...classes].join(" "); },
    set className(names) {
      classes.clear();
      String(names).split(/\s+/).filter(Boolean).forEach((name) => classes.add(name));
    },
    classList: {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      contains: (name) => classes.has(name),
      toggle(name, force = !classes.has(name)) {
        if (force) classes.add(name);
        else classes.delete(name);
        return force;
      },
    },
    addEventListener(name, listener) {
      if (!listeners.has(name)) listeners.set(name, []);
      listeners.get(name).push(listener);
    },
    async dispatch(name, event = {}) {
      await Promise.all((listeners.get(name) || []).map((listener) => listener(event)));
    },
    setAttribute(name, content) {
      attributes.set(name, String(content));
      this[name] = String(content);
    },
    getAttribute(name) { return attributes.get(name) ?? null; },
    removeAttribute(name) {
      attributes.delete(name);
      delete this[name];
    },
    appendChild(child) {
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    append(...children) {
      for (const child of children) this.appendChild(child);
    },
    replaceChildren(...children) {
      for (const child of this.children) child.parentNode = null;
      this.children = [];
      ownText = "";
      value = this.tagName === "SELECT" ? null : value;
      this.append(...children);
    },
    querySelectorAll(selector) {
      const matches = [];
      const [tag, pseudo] = selector.split(":");
      function visit(parent) {
        for (const child of parent.children) {
          const matchesTag = tag.startsWith(".")
            ? child.classList.contains(tag.slice(1))
            : child.tagName === tag.toUpperCase();
          if (matchesTag && (pseudo !== "checked" || child.checked)) matches.push(child);
          visit(child);
        }
      }
      visit(this);
      return matches;
    },
  };
  return element;
}

// Execute the real ES modules with a minimal DOM and explicit network adapters.
export function createBrowserHarness({ mocks = {}, globals = {} } = {}) {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, createElement(id.endsWith("Select") ? "select" : "div"));
    return elements.get(id);
  };
  const context = createContext({
    console,
    URL,
    setTimeout,
    clearTimeout,
    document: {
      getElementById: element,
      createElement,
      createTextNode(text) {
        const node = createElement("#text");
        node.textContent = text;
        return node;
      },
      querySelectorAll(selector) {
        const selected = selector.match(/^#([\w-]+)\s+(.+)$/);
        return selected ? element(selected[1]).querySelectorAll(selected[2]) : [];
      },
    },
    ...globals,
  });
  const modules = new Map();
  const replacements = new Map(Object.entries(mocks).map(([name, exports]) => [
    new URL(name, sourceRoot).href,
    exports,
  ]));

  async function getModule(url) {
    if (modules.has(url)) return modules.get(url);
    const loading = (async () => {
      const replacement = replacements.get(url);
      const module = replacement
        ? new SyntheticModule(Object.keys(replacement), function () {
          for (const [name, value] of Object.entries(replacement)) this.setExport(name, value);
        }, { context, identifier: url })
        : new SourceTextModule(await readFile(fileURLToPath(url), "utf8"), { context, identifier: url });
      await module.link((specifier, parent) => getModule(new URL(specifier, parent.identifier).href));
      return module;
    })();
    modules.set(url, loading);
    return loading;
  }

  return {
    element,
    context,
    async loadModule(name) {
      const module = await getModule(new URL(name, sourceRoot).href);
      await module.evaluate();
      return module.namespace;
    },
  };
}
