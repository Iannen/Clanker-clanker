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
        <keyboard-bar></keyboard-bar>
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

    manualMode = false;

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

        // The tools summary in assistant-message.js advertises this shortcut by
        // name, so the binding has to exist here: `toggleTools()` had no caller
        // anywhere in the tree, which left the interface claiming a key that
        // did nothing. The optional call matches the two cases above — a
        // selected message is the only thing that can toggle a section.
        if (event.ctrlKey && event.key === '3') {
            event.preventDefault();
            this.messagesBox.getSelectedMsg()?.toggleTools();
            return;
        }
    };

    listeners = [
        { target: 'inputBox', event: 'submit', handler: async (e) => {
            const prompt = e.detail;
            this.inputBox.disabled = true;
            try {
                if (this.manualMode) {
                    await this.#handleViaUserTransport(prompt);
                } else {
                    await this.#handleViaApi(prompt);
                }
            } catch (error) {
                this.toast.show('❌ ' + (error.message || 'Turn failed'));
            } finally {
                this.inputBox.disabled = false;
            }
        } },
        { target: 'inputBox', event: 'manual-mode-change', handler: (e) => {
            this.manualMode = Boolean(e.detail);
        } },
        { target: 'keyboardBar', event: 'prompt-selected', handler: (e) => {
            this.messagesBox.clear();
            this.messagesBox.setConversation(e.detail);
            this.keyboardBar.collapsed = true;
            this.messagesBox.hidden = false;
            this.inputBox.hidden = false;
            this.inputBox.focused = true
        } },
        { target: 'keyboardBar', event: 'kb-bar-toggle', handler: () => {
            this.#toggleKeyboardBar();
        } },
        { target: 'keyboardBar', event: 'prompt-copied', handler: (e) => {
            this.toast.show('📋 Prompt copied to clipboard');
        } },
        { target: 'keyboardBar', event: 'kb-bar-error', handler: (e) => {
            this.toast.show(e.detail);
        } },
        { target: 'self', event: 'engage-scroll-lock', handler: () => {
            this.messagesBox.scrollLock = true;
        } },
        { target: 'messagesBox', event: 'focus-input', handler: () => {
            this.inputBox.focused = true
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
        this.inputBox.disabled = true;
        try {
            const bootMap = await apiClient.boot();
            this.keyboardBar.setProjects(bootMap);
            this.messagesBox.welcomeText = "Bootstrap completed successfully";
        } catch (error) {
            this.toast.show('❌ ' + (error.message || 'Boot failed'));
        }
        this.inputBox.disabled = false;
        this.inputBox.focused = true
    }

    #toggleKeyboardBar() {
        let input_selected = this.keyboardBar.collapsed
        this.keyboardBar.collapsed = !input_selected;
        this.messagesBox.hidden = input_selected;
        this.inputBox.hidden = input_selected;
        if (!input_selected) {
            this.inputBox.focused = true
        } else {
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

    async #ingestContent(content, selection, errorCount = 0) {
        if (!content) return null;
        return await apiClient.ingestFileChanges(content, selection, errorCount);
    }

    async #ingestSelected() {
        const msg = this.messagesBox.getSelectedMsg();
        if (!msg || !msg.content) {
            this.toast.show('No message selected');
            return;
        }

        try {
            const data = await this.#ingestContent(msg.content, this.messagesBox.getConversation(), 0);

            if (!data?.harness_reply) {
                this.toast.show('No tool calls in message');
            }
        } catch (error) {
            this.toast.show('❌ ' + (error.message || 'Ingest failed'));
        }
    }

    async #handleViaUserTransport(prompt) {
        const assistantMsg = document.createElement('assistant-message');
        const harnessReply = document.createElement('user-message');
        this.messagesBox.addMessages(assistantMsg, harnessReply);

        assistantMsg.sentChars = 0;
        assistantMsg.onContent(prompt);
        harnessReply.open = false;
        harnessReply.content = 'no harness reply';

        const data = await this.#ingestContent(prompt, this.messagesBox.getConversation(), 0);
        if (data?.harness_reply) harnessReply.content = data.harness_reply;

        try {
            await navigator.clipboard.writeText(harnessReply.content);
            this.toast.show('📋 Harness reply copied to clipboard!');
        } catch (error) {
            this.toast.show('❌ Failed to copy harness reply to clipboard');
        }
    }


    async #handleViaApi(prompt) {
        let userMsg = document.createElement('user-message');
        userMsg.content = prompt;
        let assistantMsg;
        try {
            let errorCount = 0;
            while (true) {
                assistantMsg = document.createElement('assistant-message');

                this.messagesBox.addMessages(userMsg, assistantMsg);
                const base = this.messagesBox.getConversation()?.basemsg ?? null;
                const fullHistory = [...(base ? [base] : []), ...this.messagesBox.getHistory()];
                const totalChars = fullHistory.reduce((sum, m) => sum + (m.content?.length ?? 0), 0);
                assistantMsg.sentChars = totalChars;

                // The request config is in hand here already — it is the same
                // conversation the `base` message above and the ingest call
                // below read — so the completions call carries it rather than
                // leaving the backend to resolve nothing.
                const conversation = this.messagesBox.getConversation() ?? {};

                await apiClient.streamChatCompletion({
                    messages: fullHistory,
                    repo_name: conversation.repo_name,
                    domain: conversation.domain,
                    prompt: conversation.prompt,
                    onContent: (token) => assistantMsg.onContent(token),
                    onReasoning: (reasoningToken) => assistantMsg.onReasoning(reasoningToken),
                    onPrefill: (pp) => assistantMsg.onPrefill(pp),
                    onPerformanceTimings: (t) => assistantMsg.onPerformanceTimings(t),
                    // The sequence, not the aggregate. `sentChars` and the
                    // prefill math stay off fullHistory as they were; this only
                    // gives the bubble something richer than {role, content} to
                    // hand back on the next request.
                    onTurnEntries: (entries) => assistantMsg.onTurnEntries(entries),
                });

                const data = await this.#ingestContent(assistantMsg.content, this.messagesBox.getConversation(), errorCount);

                errorCount = data?.error_count ?? 0;
                if (errorCount >= 3) break;

                if (!data?.harness_reply) break;

                userMsg = document.createElement('user-message');
                userMsg.content = data.harness_reply;
                userMsg.open = false;
            }
        } catch (error) {
            assistantMsg?.appendError(error.message);
            throw error;
        }
    }
}

register('clanker-app', ClankerApp);