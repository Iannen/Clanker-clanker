export class BaseComponent extends HTMLElement {
    initialized = false;
    connected = false;
    refs = {};
    listeners = [];
    dataToHtmlMappings = {};

    #values = {};

    async connectedCallback() {
        this.connected = true;
        if (this.className) this.setAttribute('class', this.className);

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

            this.initialized = true;
        }

        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.addEventListener(event, handler);
        }

        for (const propName of Object.keys(this.dataToHtmlMappings)) {
            this.sync(propName);
        }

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

    #pushToHtml(spec, val) {
        const el = this.querySelector(spec.selector);
        if (!el) return;
        el[spec.target] = spec.target === 'hidden' ? Boolean(val) : (val ?? '');
    }

    #resolveTarget(target) {
        if (typeof target !== 'string') return target;
        if (target === 'self') return this;
        if (target === 'document') return document;
        return this[target];
    }
}

export function register(tagName, klass) {
    if (!customElements.get(tagName)) customElements.define(tagName, klass);
}