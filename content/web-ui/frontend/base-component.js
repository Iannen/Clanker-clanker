export class BaseComponent extends HTMLElement {
    initialized = false;
    connected = false;
    refs = {};
    listeners = [];
    boundProps = {};
    hostAttrs = {};
    drawCallbacks = [];

    #boundValues = {};
    #bindingTokens = [];
    #autoBindingTokens = [];
    #patchScheduled = false;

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

            this.#initBindings();

            this.initialized = true;
        }

        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.addEventListener(event, handler);
        }

        for (const { el, event, handler } of this.#autoBindingTokens) {
            el.addEventListener(event, handler);
        }

        this.syncBindings();

        await this.setup();
    }

    disconnectedCallback() {
        this.connected = false;
        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.removeEventListener(event, handler);
        }
        for (const { el, event, handler } of this.#autoBindingTokens) {
            el.removeEventListener(event, handler);
        }
    }

    setup() {}

    schedulePatch() {
        if (this.#patchScheduled) return;
        this.#patchScheduled = true;
        requestAnimationFrame(() => {
            this.#patchScheduled = false;
            this.#patchBindings();
            for (const cb of this.drawCallbacks) {
                cb();
            }
        });
    }

    #initBindings() {
        const combinedSpecs = {};

        const addProp = (name, spec, source) => {
            if (combinedSpecs[name]) {
                console.warn(`Prop collision: "${name}" defined in both ${combinedSpecs[name].source} and ${source}.`);
            }
            combinedSpecs[name] = { ...spec, source };
        };

        if (this.boundProps) {
            for (const [name, spec] of Object.entries(this.boundProps)) {
                addProp(name, spec, 'boundProps');
            }
        }

        if (this.reactiveProps) {
            for (const [name, val] of Object.entries(this.reactiveProps)) {
                addProp(name, { initial: val }, 'reactiveProps');
            }
        }

        if (this.reactiveBindings) {
            for (const [name, val] of Object.entries(this.reactiveBindings)) {
                addProp(name, { initial: val }, 'reactiveBindings');
            }
        }

        if (this.derivedBindings) {
            for (const [name, fn] of Object.entries(this.derivedBindings)) {
                addProp(name, { derive: fn }, 'derivedBindings');
            }
        }

        for (const [propName, spec] of Object.entries(combinedSpecs)) {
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
                    if (this.connected) this.schedulePatch();
                },
            });
        }

        this.#bindingTokens = [];
        for (const el of this.querySelectorAll('[data-bind], [data-bind-attr], [data-bind-html]')) {
            const bind = el.getAttribute('data-bind')?.trim();
            if (bind) this.#bindingTokens.push({ kind: 'bind', prop: bind, el });

            const bindHtml = el.getAttribute('data-bind-html')?.trim();
            if (bindHtml) this.#bindingTokens.push({ kind: 'html', prop: bindHtml, el });

            const bindAttr = el.getAttribute('data-bind-attr')?.trim();
            if (bindAttr) {
                for (const part of bindAttr.split(',')) {
                    const [attr, prop] = part.split(':').map(p => p.trim());
                    if (attr && prop) this.#bindingTokens.push({ kind: 'attr', attr, prop, el });
                }
            }
        }

        this.#autoBindingTokens = [];
        for (const token of this.#bindingTokens) {
            const spec = combinedSpecs[token.prop];
            if (!spec || spec.derive) continue;
            const interactive = this.#interactiveSpecFor(token.el);
            if (!interactive) continue;
            this.#autoBindingTokens.push({
                prop: token.prop,
                el: token.el,
                event: interactive.event,
                handler: () => {
                    const val = interactive.read();
                    if (this[token.prop] !== val) this[token.prop] = val;
                },
            });
        }

        this.#patchBindings();
    }

    #interactiveSpecFor(el) {
        const tag = el.tagName?.toLowerCase();
        if (tag === 'details') {
            return { kind: 'open', event: 'toggle', read: () => el.open, write: (v) => el.toggleAttribute('open', Boolean(v)) };
        }
        if (tag === 'input') {
            const type = (el.type || 'text').toLowerCase();
            if (type === 'checkbox' || type === 'radio') {
                return { kind: 'checked', event: 'change', read: () => el.checked, write: (v) => { el.checked = Boolean(v); } };
            }
            if (type === 'file') return null;
            return { kind: 'value', event: 'input', read: () => el.value, write: (v) => { el.value = v ?? ''; } };
        }
        if (tag === 'textarea') {
            return { kind: 'value', event: 'input', read: () => el.value, write: (v) => { el.value = v ?? ''; } };
        }
        if (tag === 'select') {
            return { kind: 'value', event: 'change', read: () => el.value, write: (v) => { el.value = v ?? ''; } };
        }
        return null;
    }

    #patchBindings() {
        for (const token of this.#bindingTokens) {
            const value = this[token.prop];
            if (token.kind === 'html') {
                token.el.innerHTML = value ?? '';
                continue;
            }
            if (token.kind === 'bind') {
                const interactive = this.#interactiveSpecFor(token.el);
                if (interactive) {
                    interactive.write(value);
                } else {
                    token.el.textContent = value ?? '';
                }
                continue;
            }
            if (token.attr === 'hidden') {
                token.el.hidden = Boolean(value);
            } else if (token.attr === 'open') {
                token.el.toggleAttribute('open', Boolean(value));
            } else if (token.attr === 'disabled') {
                token.el.disabled = Boolean(value);
            } else if (token.attr === 'checked') {
                token.el.checked = Boolean(value);
            } else if (token.attr === 'value') {
                token.el.value = value ?? '';
            } else {
                token.el.setAttribute(token.attr, value ?? '');
            }
        }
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