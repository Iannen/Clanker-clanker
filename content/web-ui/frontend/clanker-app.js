import { EzUI, register } from './ez-ui.js';
import { apiClient } from './api-client.js';
import './toast.js';
import './messages-box.js';
import './input-box.js';
import './keyboard-bar.js';
import './sidepanel-left.js';
import './sidepanel-right.js';

const html = `
    <sidepanel-left></sidepanel-left>
    <div class="flex flex-col flex-1 min-h-0">
        <keyboard-bar tabindex="0"></keyboard-bar>
        <messages-box></messages-box>
        <input-box></input-box>
    </div>
    <sidepanel-right></sidepanel-right>
    <toast-notification></toast-notification>
`;

const className = 'flex flex-col h-screen overflow-hidden antialiased lg:grid lg:grid-cols-[260px_1fr_260px] bg-[#030712] text-[#f3f4f6] font-sans';

class ClankerApp extends EzUI {
    html = html;
    className = className;

    refs = {
        inputBox: 'input-box',
        messagesBox: 'messages-box',
        keyboardBar: 'keyboard-bar',
        toast: 'toast-notification',
    };

    #handleGlobalKeydown = (event) => {
        if (event.shiftKey) return;

        if (event.ctrlKey && (event.key === 'I' || event.key === 'i')) {
            event.preventDefault();
            this.#toggleKeyboardBar();
            return;
        }

        if (event.ctrlKey && event.key === 'Enter') {
            event.preventDefault();
            this.#copySelected();
            return;
        }

        if (event.altKey && event.key === 'Enter') {
            event.preventDefault();
            this.#ingestSelected();
            return;
        }

        if (event.ctrlKey && event.key === '1') {
            event.preventDefault();
            this.messagesBox.getSelectedMsg()?.toggleReasoning();
            return;
        }

        if (event.ctrlKey && event.key === '2') {
            event.preventDefault();
            this.messagesBox.getSelectedMsg()?.toggleContent();
            return;
        }
    };

    listeners = [
        { target: 'inputBox', event: 'submit', handler: (e) => { this.#generateResponse(e.detail); } },
        { target: 'keyboardBar', event: 'prompt-selected', handler: () => {
            this.keyboardBar.setExpanded(false);
            this.messagesBox.clear();
            this.messagesBox.classList.remove('hidden');
            this.inputBox.classList.remove('hidden');
            this.inputBox.focus();
        } },
        { target: 'keyboardBar', event: 'kb-bar-toggle', handler: () => {
            this.#toggleKeyboardBar();
        } },
        { target: 'keyboardBar', event: 'prompt-copied', handler: () => {
            this.toast.show('📋 Prompt copied to clipboard');
        } },
        { target: 'keyboardBar', event: 'kb-bar-error', handler: (e) => {
            this.toast.show(e.detail);
        } },
        { target: 'self', event: 'engage-scroll-lock', handler: () => {
            this.messagesBox.scrollLock = true;
        } },
        { target: 'messagesBox', event: 'focus-input', handler: () => {
            this.inputBox.focus();
        } },
        { target: 'inputBox', event: 'focus-message', handler: (e) => {
            if (!this.messagesBox.hasMessages()) {
                this.toast.show('No messages yet');
                return;
            }
            const detail = e.detail;
            if (detail === 'first') {
                this.messagesBox.selectMsg('first');
            } else if (detail === 'last') {
                this.messagesBox.selectMsg('last');
            }
        } },
        { target: 'document', event: 'keydown', handler: this.#handleGlobalKeydown },
    ];

    async setup() {
        this.inputBox.setDisabled(true);
        try {
            const boot = await apiClient.boot();

            if (boot.type === 'terminate') {
                const crits = boot.report?.critical_complaints?.length || 0;
                this.toast.show('❌ Boot failed: ' + crits + ' critical complaint(s)');
            } else if (boot.type === 'clankerize') {
                this.toast.show('⚠️ Workspace needs clankerization');
            } else {
                this.keyboardBar.setDomains(boot.shared_domains, boot.pud_domains);
                this.messagesBox.welcomeText = "Bootstrap completed successfully";
            }
        } catch (error) {
            this.toast.show('❌ ' + (error.message || 'Boot failed'));
        }
        this.inputBox.setDisabled(false);
        this.inputBox.focus();
    }

    #toggleKeyboardBar() {
        if (this.keyboardBar.isExpanded()) {
            this.keyboardBar.setExpanded(false);
            this.messagesBox.classList.remove('hidden');
            this.inputBox.classList.remove('hidden');
            this.inputBox.focus();
        } else {
            this.keyboardBar.setExpanded(true);
            this.messagesBox.classList.add('hidden');
            this.inputBox.classList.add('hidden');
            this.keyboardBar.focus();
        }
    }

    async #copySelected() {
        const msg = this.messagesBox.getSelectedMsg();
        if (!msg || !msg.content) {
            this.toast.show('No message selected');
            return;
        }
        try {
            await navigator.clipboard.writeText(msg.content);
            this.toast.show(`📋 Copied message #${msg.counter + 1} (raw markdown)!`);
        } catch (error) {
            this.toast.show('❌ Failed to copy to clipboard');
        }
    }

    async #ingestContent(content, selection) {
        if (!content) return null;
        return await apiClient.ingestFileChanges(content, selection);
    }

    async #ingestSelected() {
        const msg = this.messagesBox.getSelectedMsg();
        if (!msg || !msg.content) {
            this.toast.show('No message selected');
            return;
        }

        try {
            const data = await this.#ingestContent(msg.content, this.keyboardBar.getSelected());
            await this.keyboardBar.setSelected(data);
        } catch (error) {
            this.toast.show('❌ ' + (error.message || 'Ingest failed'));
        }
    }

    async #generateResponse(prompt) {
        let userMsg = document.createElement('user-message');
        userMsg.content = prompt;
        let assistantMsg;
        try {
            while (true) {
                assistantMsg = document.createElement('assistant-message');

                this.messagesBox.addMessages(userMsg, assistantMsg);
                this.inputBox.setDisabled(true);
                const base = this.keyboardBar.basemsg;
                const fullHistory = [...(base ? [base] : []), ...this.messagesBox.getHistory()];
                const totalChars = fullHistory.reduce((sum, m) => sum + (m.content?.length ?? 0), 0);
                assistantMsg.sentChars = totalChars;

                await apiClient.streamChatCompletion({
                    messages: fullHistory,
                    onContent: (token) => assistantMsg.onContent(token),
                    onReasoning: (reasoningToken) => assistantMsg.onReasoning(reasoningToken),
                    onPrefill: (pp) => assistantMsg.onPrefill(pp),
                    onPerformanceTimings: (t) => assistantMsg.onPerformanceTimings(t),
                });

                const data = await this.#ingestContent(assistantMsg.content, this.keyboardBar.getSelected());
                await this.keyboardBar.setSelected(data);

                if (!data?.harness_reply) break;

                userMsg = document.createElement('user-message');
                userMsg.content = data.harness_reply;
                userMsg.open = false;
            }
        } catch (error) {
            this.toast.show('❌ ' + (error.message || 'Request failed'));
            assistantMsg.appendError(error.message);
        } finally {
            this.inputBox.setDisabled(false);
        }
    }
}

register('clanker-app', ClankerApp);