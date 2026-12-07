import './user-message.js';
import './assistant-message.js';
import { BaseComponent, register } from './base-component.js';

const html = `
    <div class="welcome-text text-[#6b7280] text-center italic mt-10" data-bind="welcomeText" data-bind-attr="hidden:welcomeHidden">
        Type a prompt below to begin chatting...
    </div>
`;

const className = 'flex-1 overflow-y-auto p-6 flex flex-col gap-6 w-full';

class MessagesBox extends BaseComponent {
    html = html;
    className = className;

    boundProps = {
        welcomeHidden: {
            initial: false,
        },
        welcomeText: {
            initial: 'Type a prompt below to begin chatting...',
        },
    };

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
            PageUp: -this.clientHeight * 0.75,
            PageDown: this.clientHeight * 0.75
        };

        const scrollAmount = scrollMap[event.key];
        if (scrollAmount === undefined) return;

        event.preventDefault();
        this.scrollBy({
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

    #handleUnlockScroll = () => {
        this.setScrollLocked(false);
    };

    #handleScroll = () => {
        if (this.scrollTop + this.clientHeight >= this.scrollHeight) {
            this.setScrollLocked(true);
        }
    };

    listeners = [
        { target: 'self', event: 'keydown', handler: this.#handleKeydown },
        { target: 'self', event: 'focusout', handler: this.#handleFocusout },
        { target: 'self', event: 'focusin', handler: this.#handleUnlockScroll },
        { target: 'self', event: 'wheel', handler: this.#handleUnlockScroll },
        { target: 'self', event: 'scroll', handler: this.#handleScroll },
        { target: 'self', event: 'message-updated', handler: () => this.scrollIfLocked() },
    ];

    #messages = [];
    #selectedMsg = null;
    #scrollLocked = true;

    hasMessages() { return this.#messages.length > 0; }

    getSelectedMsg() { return this.#selectedMsg; }

    clear() {
        for (const message of this.#messages) {
            message.remove();
        }
        this.#messages = [];
        this.#selectedMsg = null;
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

    setScrollLocked(locked = undefined) {
        if (locked === undefined) locked = !this.#scrollLocked;
        this.#scrollLocked = locked;
        if (locked) this.scrollToBottom();
    }

    scrollIfLocked() {
        if (this.#scrollLocked) this.scrollToBottom();
    }

    addMessages(userMsg, assistantMsg) {
        this.welcomeHidden = true;

        const base = this.#messages.length;
        userMsg.counter = base;
        assistantMsg.counter = base + 1;

        this.#addMessage(userMsg);
        this.#addMessage(assistantMsg);

        if (this.#selectedMsg) this.#selectedMsg.setSelected(false);
        this.#selectedMsg = assistantMsg;
        assistantMsg.setSelected(true);

        this.setScrollLocked(true);
    }

    scrollToBottom() { this.scrollTop = this.scrollHeight; }

    getHistory() {
        return this.#messages
            .filter(message => !(message.tagName === 'ASSISTANT-MESSAGE' && message.content === ''))
            .map(message => ({ role: message.tagName === 'ASSISTANT-MESSAGE' ? 'assistant' : 'user', content: message.content }));
    }

    #addMessage(message) {
        this.appendChild(message);
        this.#messages.push(message);
    }
}

register('messages-box', MessagesBox);