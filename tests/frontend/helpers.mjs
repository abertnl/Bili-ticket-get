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

function createElement() {
  const classes = new Set();
  const listeners = new Map();
  return {
    value: "",
    textContent: "",
    checked: false,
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
  };
}

// Execute the real ES modules with a minimal DOM and explicit network adapters.
export function createBrowserHarness({ mocks = {}, globals = {} } = {}) {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, createElement());
    return elements.get(id);
  };
  const context = createContext({
    console,
    setTimeout,
    clearTimeout,
    document: { getElementById: element, querySelectorAll: () => [] },
    ...globals,
  });
  const modules = new Map();
  const replacements = new Map(Object.entries(mocks).map(([name, exports]) => [
    new URL(name, sourceRoot).href,
    exports,
  ]));

  async function getModule(url) {
    if (modules.has(url)) return modules.get(url);
    const replacement = replacements.get(url);
    const module = replacement
      ? new SyntheticModule(Object.keys(replacement), function () {
        for (const [name, value] of Object.entries(replacement)) this.setExport(name, value);
      }, { context, identifier: url })
      : new SourceTextModule(await readFile(fileURLToPath(url), "utf8"), { context, identifier: url });
    modules.set(url, module);
    await module.link((specifier, parent) => getModule(new URL(specifier, parent.identifier).href));
    return module;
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
