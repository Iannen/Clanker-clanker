import { EzUI, register } from './ez-ui.js';
import { renderMarkdown } from './markdown-renderer.js';

const html = `
    <details class="reasoning-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60" data-link="open:reasonContentExpand, hidden:reasoningHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-link="textContent:reasoningIcon"></span>, ctrl+1) Reasoning: <span data-link="textContent:reasoningLength"></span> characters
        </summary>
        <div class="reasoning-body px-3 pt-1 pb-3 text-xs leading-relaxed text-[#9ca3af] font-mono whitespace-pre-wrap" data-link="textContent:reasoningRendered"></div>
    </details>

    <details class="content-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60 w-full text-[#f3f4f6] max-w-[70%]" data-link="open:messageContentExpand, hidden:contentHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-link="textContent:contentIcon"></span>, ctrl+2) Content: <span data-link="textContent:contentLength"></span> characters
        </summary>
        <div class="content-body markdown-body text-sm text-[#f3f4f6] w-full text-left leading-[1.6] py-2 px-3" data-link="innerHTML:renderedContent"></div>
    </details>

    <div class="stats-footer w-full px-3 pt-2 mt-2 border-t border-[#1f2937]/50 text-xs leading-relaxed text-[#9ca3af] font-mono" data-link="textContent:statsLine"></div>
`;

const className = 'flex flex-col w-full items-start transition-all duration-200 rounded-xl p-2 my-4';
const hostAttrs = { tabindex: '-1' };

class AssistantMessage extends EzUI {
    html = html;
    className = className;
    hostAttrs = hostAttrs;

    counter = 0;
    sentChars = 0;

    // --- 1. TIMESTAMPS & STATE ---
    #instantiated = performance.now();
      
    #ppStart = null;
    #reasonStart = null;
    #contentStart = null;
    #timingsStart = null;
      
    #phase = 'waitingForData';
    #charsPerToken = 4;

    // --- 2. THE SELF-TERMINATING HEARTBEAT ---
    // Ticks only while waiting. If disconnected or phase advances, it kills itself.
    #timer = setInterval(() => {
        if (!this.isConnected || this.#phase !== 'waitingForData') {
            clearInterval(this.#timer);
            return;
        }
        this.schedulePatch();
    }, 1000);

    // --- 3. REACTIVE PROPERTIES & BINDINGS ---
    props = { 
        content: '', 
        reasoning: '', 
        prefillData: null,
        timings: null,
        // The ordered sequence this turn produced, in arrival order:
        // {kind:'assistant', content, tool_calls} and
        // {kind:'tool', tool_call_id, name, content}. Empty when the turn
        // asked for no tool, and getHistory() then falls back to `content`.
        entries: []
    };

    refs = {contentBody: '.content-section .content-body',};

    bindings = {
        reasonContentExpand: false,
        messageContentExpand: true,
        reasoningIcon: () => this.reasonContentExpand ? '▼' : '▶',
        contentIcon: () => this.messageContentExpand ? '▼' : '▶',
        reasoningLength: () => this.reasoning?.length ?? 0,
        contentLength: () => this.content?.length ?? 0,
        renderedContent: () => this.content ? renderMarkdown(this.content) : '',
        reasoningRendered: () => this.reasoning ?? '',
        statsLine: () => this.#buildStatsLine(),
        reasoningHidden: () => !this.reasoning,
        contentHidden: () => !this.content
    };

    toggleReasoning() { this.reasonContentExpand = !this.reasonContentExpand; }

    toggleContent() { this.messageContentExpand = !this.messageContentExpand; }
    // --- 4. EVENT HANDLERS ---
    // Note: Mutating reactive props triggers EzUI setters,
    // which automatically call schedulePatch().

    onPrefill(pp) {
        if (!this.#ppStart) this.#ppStart = performance.now();
        this.#phase = 'prefill';
        this.prefillData = pp;
        if (pp.processed > 0) this.#charsPerToken = this.sentChars / pp.processed;
    }

    onReasoning(token) {
        if (!this.#reasonStart) this.#reasonStart = performance.now();
        if (this.#phase !== 'final') this.#phase = 'reasoning';
        this.reasoning += String(token);
        this.dispatchEvent(new CustomEvent('message-updated', { bubbles: true }));
    }

    onContent(token) {
        if (!this.#contentStart) this.#contentStart = performance.now();
        if (this.#phase !== 'final') this.#phase = 'content';
        this.content += String(token);
        this.dispatchEvent(new CustomEvent('message-updated', { bubbles: true }));
    }

    // The sequence arrives as a whole, once the stream ends. `content` stays a
    // pure text aggregate: it is what the file-tool parser reads, so nothing
    // call-shaped is ever merged into it, and nothing here writes back to it.
    onTurnEntries(entries) {
        if (!Array.isArray(entries) || entries.length === 0) return;

        for (const entry of entries) {
            if (!entry || (entry.kind !== 'assistant' && entry.kind !== 'tool')) continue;
            this.entries.push(entry);
        }

        this.dispatchEvent(new CustomEvent('message-updated', { bubbles: true }));
    }

    onPerformanceTimings(t) {
        if (!this.#timingsStart) this.#timingsStart = performance.now();
        this.timings = t;
        this.#phase = 'final';
        this.dispatchEvent(new CustomEvent('message-updated', { bubbles: true }));
    }

    // --- 5. THE FOOTER MATH ---
    #buildStatsLine() {
        const now = performance.now();
        const format = (ms) => ms != null ? `${(ms / 1000).toFixed(1)}s` : '0.0s';

        const elapsed = (start, ...ends) => start != null ? Math.min(...[...ends, now].filter(t => t != null)) - start : null;

        const pd = this.prefillData;
        const cache = pd?.cache ?? 0;
        const curr_pp = Math.max(0, (pd?.processed ?? 0) - cache);
        const total_pp = Math.max(0, (pd?.total ?? 0) - cache);
        const pp_time_ms = pd?.time_ms ?? 0;

        const server_latency = format(elapsed(this.#instantiated, this.#reasonStart, this.#contentStart, this.#timingsStart, now) - (pd?.time_ms ?? 0));

        const pp_pct = total_pp > 0 ? Math.round((curr_pp / total_pp) * 100) : 0;
        const prefill_time = format(pd?.time_ms);

        const pp_tps_raw = this.timings
            ? this.timings.prompt_per_second
            : (pp_time_ms > 0 ? curr_pp / (pp_time_ms / 1000) : null);

        const pp_tps = pp_tps_raw != null ? `${pp_tps_raw.toFixed(1)} tok/s` : '—';

        const reason_time = elapsed(this.#reasonStart, this.#contentStart, now);
        const content_time = elapsed(this.#contentStart, this.#timingsStart, now);

        const reason_tok = Math.round(this.reasoning.length / this.#charsPerToken);
        const content_tok = Math.round(this.content.length / this.#charsPerToken);

        const elapsed_gen_ms = (reason_time ?? 0) + (content_time ?? 0);
        const raw_tps = this.timings?.predicted_per_second
            ?? (elapsed_gen_ms > 0 ? ((reason_tok + content_tok) / elapsed_gen_ms) * 1000 : null);
        const tps = raw_tps != null ? `${raw_tps.toFixed(1)} tok/s` : '—';

        const latency_running_str = `⏳ Waiting for server ... ${server_latency}`;
        const latency_str = `⏳ ${server_latency}`;
        const pp_running_str = `Prefill: ${curr_pp}/${total_pp} tok (${pp_pct}%) · ${prefill_time}  🕛 ${pp_tps}`;
        const pp_str = `Prefill: ${total_pp} tok · ${prefill_time} · ${pp_tps}`;
        const reason_str = `Reasoning: ${reason_tok} tok · ${format(reason_time)}`;
        const content_str = `Content: ${content_tok} tok · ${format(content_time)}`;
        const tps_running_str = `🕛 ${tps}`;
        const tps_str = `· ${tps}`;

        switch (this.#phase) {
            case 'waitingForData':
                return latency_running_str;
            case 'prefill':
                return `${latency_str} │ ${pp_running_str}`;
            case 'reasoning':
                return `${latency_str} │ ${pp_str} │ ${reason_str} ${tps_running_str}`;
            case 'content':
                return `${latency_str} │ ${pp_str} │ ${reason_str} │ ${content_str} ${tps_running_str}`;
            case 'final':
                return `${latency_str} │ ${pp_str} │ ${reason_str} │ ${content_str} | ${tps_str}`;
        }
    }
    appendError(message) {
        this.content += `\n[Error: ${message}]`;
        this.contentBody.classList.remove('text-[#f3f4f6]');
        this.contentBody.classList.add('text-[#f87171]');
    }

    setSelected(selected) {
        this.classList.toggle('bg-[#111827]/80', Boolean(selected));
        this.classList.toggle('shadow-[0_0_01px_#10b981]', Boolean(selected));
    }

    scrollIntoView(options = {}) { super.scrollIntoView({ behavior: 'smooth', block: 'nearest', ...options }); }
}

register('assistant-message', AssistantMessage);