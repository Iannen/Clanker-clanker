export class BaseComponent extends HTMLElement {
    initialized = false;
    connected = false;
    refs = {};
    listeners = [];
    dataToHtmlMappings = {};
    boundProps = {};
    hostAttrs = {};

    #values = {};
    #boundValues = {};
    #bindingTokens = [];

    async connectedCallback() {
        this.connected = true;
        if (this.className) this.setAttribute('class', this.className);
        for (const [key, val] of Object.entries(this.hostAttrs)) {
            this.setAttribute(key, val);
        }

        if (!this.initialized) {
            if (this.html) {
                const template = document.createElement('template');
                template.innerHTML = this.html.trim();
                this.appendChild(template.content.cloneNode(true));
            }

            for (const [propName, selector] of Object.entries(this.refs)) {
                this[propName] = this.querySelector(selector);
            }

            this.#initMappings();
            this.#initBindings();

            this.initialized = true;
        }

        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.addEventListener(event, handler);
        }

        for (const propName of Object.keys(this.dataToHtmlMappings)) {
            this.sync(propName);
        }
        this.syncBindings();

        await this.setup();
    }

    disconnectedCallback() {
        this.connected = false;
        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.removeEventListener(event, handler);
        }
    }

    setup() {}

    sync(propName) {
        const spec = this.dataToHtmlMappings[propName];
        if (!spec || !this.connected) return;
        this.#pushToHtml(spec, this.#values[propName]);
    }

    #initMappings() {
        for (const [propName, spec] of Object.entries(this.dataToHtmlMappings)) {
            if (!spec.target) {
                throw new Error(`Mapping "${propName}" must specify a "target".`);
            }

            const hasPreSet = Object.prototype.hasOwnProperty.call(this, propName);
            const startValue = hasPreSet ? this[propName] : spec.initial;
            if (hasPreSet) delete this[propName];

            this.#values[propName] = startValue;

            Object.defineProperty(this, propName, {
                configurable: true,
                enumerable: true,
                get: () => this.#values[propName],
                set: (val) => {
                    this.#values[propName] = val;
                    if (this.connected) {
                        this.#pushToHtml(spec, val);
                    }
                },
            });
        }
    }

    #initBindings() {
        for (const [propName, spec] of Object.entries(this.boundProps)) {
            if (spec.derive) {
                Object.defineProperty(this, propName, {
                    configurable: true,
                    enumerable: true,
                    get: () => spec.derive.call(this),
                    set: () => {
                        throw new Error(`Cannot set derived bound prop "${propName}"`);
                    },
                });
                continue;
            }

            const hasPreSet = Object.prototype.hasOwnProperty.call(this, propName);
            const startValue = hasPreSet ? this[propName] : spec.initial;
            if (hasPreSet) delete this[propName];

            this.#boundValues[propName] = startValue;

            Object.defineProperty(this, propName, {
                configurable: true,
                enumerable: true,
                get: () => this.#boundValues[propName],
                set: (val) => {
                    this.#boundValues[propName] = val;
                    if (this.connected) this.#patchBindings();
                },
            });
        }

        this.#bindingTokens = [];
        for (const el of this.querySelectorAll('[data-bind], [data-bind-attr]')) {
            const bind = el.getAttribute('data-bind')?.trim();
            if (bind) this.#bindingTokens.push({ kind: 'bind', prop: bind, el });

            const bindAttr = el.getAttribute('data-bind-attr')?.trim();
            if (bindAttr) {
                for (const part of bindAttr.split(',')) {
                    const [attr, prop] = part.split(':').map(p => p.trim());
                    if (attr && prop) this.#bindingTokens.push({ kind: 'attr', attr, prop, el });
                }
            }
        }

        this.#patchBindings();
    }

    #patchBindings() {
        for (const token of this.#bindingTokens) {
            const value = this[token.prop];
            if (token.kind === 'bind') {
                token.el.textContent = value ?? '';
            } else if (token.attr === 'hidden') {
                token.el.hidden = Boolean(value);
            } else if (token.attr === 'open') {
                token.el.toggleAttribute('open', Boolean(value));
            } else if (token.attr === 'disabled') {
                token.el.disabled = Boolean(value);
            } else {
                token.el.setAttribute(token.attr, value ?? '');
            }
        }
    }

    #pushToHtml(spec, val) {
        const el = this.querySelector(spec.selector);
        if (!el) return;
        el[spec.target] = spec.target === 'hidden' ? Boolean(val) : (val ?? '');
    }

    #resolveTarget(target) {
        if (typeof target !== 'string') return target;
        if (target === 'self') return this;
        if (target === 'document') return document;
        if (this[target] instanceof HTMLElement) return this[target];
        return this.querySelector(target);
    }
    syncBindings() {
        if (!this.initialized || !this.connected) return;
        this.#patchBindings();
    }
}

export function register(tagName, klass) {
    if (!customElements.get(tagName)) customElements.define(tagName, klass);
}