import './user-message.js';
import './assistant-message.js';
import { EzUI, register } from './ez-ui.js';

const html = `
    <div class="messages-box-wrapper" tabindex="-1" data-link="class:wrapperClasses">
        <div class="welcome-text text-[#6b7280] text-center italic mt-10" data-link="textContent:welcomeText, hidden:welcomeHidden">
            Type a prompt below to begin chatting...
        </div>
    </div>
`;

const className = 'contents';

class MessagesBox extends EzUI {
    html = html;
    className = className;

    props = {
        scrollLock: false,
        hidden: false,
    };

    refs = {
        wrapper: '.messages-box-wrapper',
    };

    bindings = {
        welcomeHidden: false,
        welcomeText: 'Type a prompt below to begin chatting...',
        wrapperClasses: () => this.hidden ? 'hidden' : 'flex-1 overflow-y-auto p-6 flex flex-col gap-6 w-full',
    };

    drawCallbacks = [
        () => {
            if (this.scrollLock) { //@Consultant: could this be a binding, setting scrolltop to scrollheight?
                this.wrapper.scrollTop = this.wrapper.scrollHeight;
            }
        }
    ];

    #handleKeydown = (event) => {
        if (event.ctrlKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
            if (this.#messages.length === 0) return;
            event.stopPropagation();
            event.preventDefault();
            const moved = event.key === 'ArrowUp'
                ? this.selectMsg('prev')
                : this.selectMsg('next');
            if (!moved) this.dispatchEvent(new CustomEvent('focus-input'));
            return;
        }

        if (event.key === 'Escape' && !event.ctrlKey && !event.altKey && !event.metaKey) {
            event.stopPropagation();
            event.preventDefault();
            this.dispatchEvent(new CustomEvent('focus-input'));
            return;
        }

        if (event.ctrlKey || event.altKey || event.metaKey) return;

        if (this.#messages.length === 0) return;

        const scrollMap = {
            ArrowUp: -40,
            ArrowDown: 40,
            PageUp: -this.wrapper.clientHeight * 0.75,
            PageDown: this.wrapper.clientHeight * 0.75
        };

        const scrollAmount = scrollMap[event.key];
        if (scrollAmount === undefined) return;

        event.preventDefault();
        this.wrapper.scrollBy({
            top: scrollAmount,
            behavior: event.repeat ? 'auto' : 'smooth'
        });
    };

    #handleFocusout = (event) => {
        if (!this.contains(event.relatedTarget)) {
            if (this.#selectedMsg) this.#selectedMsg.setSelected(false);
            const last = this.#messages.at(-1);
            if (last) {
                this.#selectedMsg = last;
                last.setSelected(true);
            }
        }
    };

    // No 'message-updated' listener here. assistant-message.js used to
    // dispatch that event from onTurnEntries, and this listener was the
    // reason it did not work: a listener on this element patches this
    // element, so it never reached the bubble's own links. The dispatch was
    // removed from the bubble, and this listener went with it. Nothing
    // dispatches the event any more, so keeping it would have left a live
    // listener on a live element that reads as a live path to the next
    // person.
    listeners = [
        { target: 'self', event: 'keydown', handler: this.#handleKeydown },
        { target: 'self', event: 'focusout', handler: this.#handleFocusout },
        { target: 'self', event: 'focusin', handler: () => { this.scrollLock = false; } },
        { target: 'wrapper', event: 'wheel', handler: () => { this.scrollLock = false; } },
    ];

    #messages = [];
    #selectedMsg = null;
    #conversation = null;

    hasMessages() { return this.#messages.length > 0; }

    getSelectedMsg() { return this.#selectedMsg; }

    setConversation({ repo_name, domain, prompt, basemsg }) {
        this.#conversation = { repo_name, domain, prompt, basemsg: basemsg ?? null };
    }

    getConversation() { return this.#conversation; }

    clear() {
        for (const message of this.#messages) {
            message.remove();
        }
        this.#messages = [];
        this.#selectedMsg = null;
        this.#conversation = null;
        this.scrollLock = false;
        this.welcomeHidden = false;
    }

    selectMsg(action) {
        if (!this.hasMessages()) return false;
        let target;
        if (action === 'first') {
            target = this.#messages[0];
        } else if (action === 'last') {
            target = this.#messages.at(-1);
        } else if (action === 'prev') {
            const pos = this.#messages.indexOf(this.#selectedMsg);
            if (pos <= 0) return false;
            target = this.#messages[pos - 1];
        } else if (action === 'next') {
            const pos = this.#messages.indexOf(this.#selectedMsg);
            if (pos >= this.#messages.length - 1) return false;
            target = this.#messages[pos + 1];
        } else {
            return false;
        }
        if (this.#selectedMsg) this.#selectedMsg.setSelected(false);
        this.#selectedMsg = target;
        target.setSelected(true);
        target.focus();
        target.scrollIntoView();
        return true;
    }

    addMessages(first, second) {
        this.welcomeHidden = true;

        if (this.#selectedMsg) {
            this.#selectedMsg.setSelected(false);
            this.#selectedMsg = null;
        }

        for (const message of [first, second]) {
            if (!message) continue;
            message.counter = this.#messages.length;
            this.wrapper.appendChild(message);
            this.#messages.push(message);
            this.#selectedMsg = message;
        }

        if (this.#selectedMsg) this.#selectedMsg.setSelected(true);

        this.schedulePatch();
    }

    scrollToBottom() { this.wrapper.scrollTop = this.wrapper.scrollHeight; }

    // One bubble is not one message. A turn that went text, call A, text,
    // call B, answer is five entries on the wire and five messages here: the
    // sequence a bubble holds is flattened in arrival order, and the bubble's
    // own text is used only when the turn produced no sequence at all.
    getHistory() {
        const history = [];

        for (const message of this.#messages) {
            const isAssistant = message.tagName === 'ASSISTANT-MESSAGE';

            if (isAssistant) {
                const entries = Array.isArray(message.entries) ? message.entries : [];

                if (entries.length > 0) {
                    for (const entry of entries) {
                        if (!entry) continue;

                        if (entry.kind === 'tool') {
                            history.push({
                                role: 'tool',
                                tool_call_id: entry.tool_call_id ?? '',
                                content: entry.content ?? ''
                            });
                            continue;
                        }

                        const assistant = { role: 'assistant', content: entry.content || null };
                        const calls = Array.isArray(entry.tool_calls) ? entry.tool_calls : [];
                        if (calls.length > 0) {
                            assistant.tool_calls = calls.map(call => ({
                                id: call.id ?? '',
                                type: 'function',
                                function: {
                                    name: call.name ?? '',
                                    arguments: call.arguments || '{}'
                                }
                            }));
                        }
                        history.push(assistant);
                    }
                    continue;
                }
            }

            // Dropped when genuinely empty. An assistant message carrying
            // entries is structurally valid even with no text — it is the
            // message that asked for the tool — and the branch above is why it
            // survives rather than being filtered out here.
            if (isAssistant && message.content === '') continue;

            history.push({
                role: isAssistant ? 'assistant' : 'user',
                content: message.content
            });
        }

        return history;
    }
}

register('messages-box', MessagesBox);