const VALID_ATTR_RE = /^[a-zA-Z_][a-zA-Z0-9._-]*$/;

export class EzUI extends HTMLElement {
    initialized = false;
    connected = false;
    refs = {};
    listeners = [];
    props = {};
    bindings = {};
    hostAttrs = {};
    drawCallbacks = [];

    #state = {};
    #links = [];
    #autoLinkListeners = [];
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

            this.#initLinks();
            this.initialized = true;
        }

        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.addEventListener(event, handler);
        }

        for (const { el, event, handler } of this.#autoLinkListeners) {
            el.addEventListener(event, handler);
        }

        this.syncLinks();
        await this.setup();
    }

    disconnectedCallback() {
        this.connected = false;

        for (const { target, event, handler } of this.listeners) {
            this.#resolveTarget(target)?.removeEventListener(event, handler);
        }

        for (const { el, event, handler } of this.#autoLinkListeners) {
            el.removeEventListener(event, handler);
        }
    }

    setup() {}

    schedulePatch() {
        if (this.#patchScheduled || !this.connected) return;
        this.#patchScheduled = true;
        requestAnimationFrame(() => {
            this.#patchScheduled = false;
            if (!this.connected) return;
            this.#patchLinks();
            for (const cb of this.drawCallbacks) {
                cb();
            }
        });
    }

    syncLinks() {
        if (!this.initialized || !this.connected) return;
        this.#patchLinks();
    }

    #ownsLinkElement(el) {
        let curr = el.parentElement;
        while (curr && curr !== this) {
            if (curr instanceof EzUI || curr.tagName.includes('-')) {
                return false;
            }
            curr = curr.parentElement;
        }
        return true;
    }

    #defineReactiveAttr(name, initial) {
        const hasPreSet = Object.prototype.hasOwnProperty.call(this, name);
        const startValue = hasPreSet ? this[name] : initial;
        if (hasPreSet) delete this[name];

        this.#state[name] = startValue;

        Object.defineProperty(this, name, {
            configurable: true,
            enumerable: true,
            get: () => this.#state[name],
            set: (val) => {
                if (Object.is(this.#state[name], val)) return;
                this.#state[name] = val;
                if (this.connected) this.schedulePatch();
            },
        });
    }

    #parseLinks() {
        const tag = this.tagName.toLowerCase();
        const links = [];

        for (const el of this.querySelectorAll('[data-link]')) {
            if (!this.#ownsLinkElement(el)) continue;

            const raw = el.getAttribute('data-link')?.trim();
            if (!raw) continue;

            for (const entry of raw.split(',').map(s => s.trim()).filter(Boolean)) {
                const colonIdx = entry.indexOf(':');
                if (colonIdx <= 0 || colonIdx === entry.length - 1) {
                    throw new Error(
                        `[${tag}] Invalid data-link syntax: "${entry}". Expected "where: what".`
                    );
                }

                const where = entry.slice(0, colonIdx).trim();
                const what = entry.slice(colonIdx + 1).trim();

                if (!where || !what || what.includes(':')) {
                    throw new Error(
                        `[${tag}] Invalid data-link syntax: "${entry}". Expected "where: what".`
                    );
                }

                const kind = where in el ? 'prop' : VALID_ATTR_RE.test(where) ? 'attr' : null;
                if (!kind) {
                    throw new Error(
                        `[${tag}] Invalid link target "${where}" on <${el.tagName.toLowerCase()}>.`
                    );
                }

                links.push({ kind, where, what, el });
            }
        }

        return links;
    }

    #initLinks() {
        const tag = this.tagName.toLowerCase();
        const propEntries = Object.entries(this.props ?? {});
        const bindingEntries = Object.entries(this.bindings ?? {});
        const propKeys = new Set(propEntries.map(([k]) => k));
        const bindingMap = new Map(bindingEntries);

        for (const [key] of bindingEntries) {
            if (propKeys.has(key)) {
                throw new Error(`[${tag}] "${key}" cannot be declared in both props and bindings.`);
            }
            const val = bindingMap.get(key);
            if (typeof val === 'function' && val.prototype !== undefined) {
                throw new Error(
                    `[${tag}] bindings["${key}"] must be an arrow function, not a method or function expression.`
                );
            }
        }

        this.#links = this.#parseLinks();
        const linkedTokens = new Set(this.#links.map(l => l.what));

        for (const token of linkedTokens) {
            if (propKeys.has(token)) {
                throw new Error(`[${tag}] data-link token "${token}" cannot target a key in props.`);
            }
            if (!bindingMap.has(token)) {
                throw new Error(`[${tag}] data-link token "${token}" has no matching entry in bindings.`);
            }
        }

        for (const [key] of bindingEntries) {
            if (!linkedTokens.has(key)) {
                throw new Error(`[${tag}] bindings entry "${key}" has no matching data-link in HTML.`);
            }
        }

        for (const [key, initial] of propEntries) {
            if (typeof initial === 'function') {
                throw new Error(`[${tag}] props["${key}"] cannot be a function.`);
            }
            this.#defineReactiveAttr(key, initial);
        }

        for (const [key, val] of bindingEntries) {
            if (typeof val !== 'function') {
                this.#defineReactiveAttr(key, val);
            }
        }

        this.#autoLinkListeners = [];
        for (const link of this.#links) {
            if (typeof bindingMap.get(link.what) === 'function') continue;

            const event = this.#twoWayEventFor(link.el, link.where);
            if (!event) continue;

            this.#autoLinkListeners.push({
                el: link.el,
                event,
                handler: () => {
                    const next = link.kind === 'prop'
                        ? link.el[link.where]
                        : link.el.hasAttribute(link.where);
                    if (!Object.is(this[link.what], next)) {
                        this[link.what] = next;
                    }
                },
            });
        }

        this.#patchLinks();
    }

    #twoWayEventFor(el, where) {
        const tag = el.tagName?.toLowerCase();
        if (tag === 'details' && where === 'open') return 'toggle';
        if (tag === 'input') {
            const type = (el.type || 'text').toLowerCase();
            if ((type === 'checkbox' || type === 'radio') && where === 'checked') return 'change';
            if (type !== 'file' && where === 'value') return 'input';
        }
        if (tag === 'textarea' && where === 'value') return 'input';
        if (tag === 'select' && where === 'value') return 'change';
        return null;
    }

    #patchLinks() {
        for (const link of this.#links) {
            const binding = this.bindings[link.what];
            const value = typeof binding === 'function'
                ? binding.call(this)
                : this[link.what];

            if (link.kind === 'prop') {
                link.el[link.where] = value ?? '';
            } else if (typeof value === 'boolean') {
                link.el.toggleAttribute(link.where, value);
            } else if (value == null) {
                link.el.removeAttribute(link.where);
            } else {
                link.el.setAttribute(link.where, value);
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
}

export function register(tagName, klass) {
    if (!customElements.get(tagName)) customElements.define(tagName, klass);
}