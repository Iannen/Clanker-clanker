import { EzUI, register } from './ez-ui.js';
import { renderMarkdown } from './markdown-renderer.js';

// How much of one tool result the collapsed body shows. A git reading can run
// to hundreds of lines, and the section is collapsed by default precisely so
// the raw payload does not dominate the bubble.
const TOOL_RESULT_PREVIEW = 600;

// Every bindings key must be targeted by a data-link token somewhere in this
// markup: #initLinks throws for a binding with no token, and because that check
// runs before the props loop calls #defineReactiveAttr, the throw leaves every
// prop undefined — the heartbeat then reads `undefined.length` on a one-second
// interval. The content section below is what makes the five content bindings
// real; it is not decoration for an unused prop.
const html = `
    <details class="reasoning-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60 w-full" data-link="open:reasonContentExpand, hidden:reasoningHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-link="textContent:reasoningIcon"></span>, ctrl+1) Reasoning: <span data-link="textContent:reasoningLength"></span> characters
        </summary>
        <div class="reasoning-body px-3 pt-1 pb-3 text-xs leading-relaxed text-[#9ca3af] font-mono whitespace-pre-wrap" data-link="textContent:reasoningRendered"></div>
    </details>

    <details class="content-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60 w-full" data-link="open:messageContentExpand, hidden:contentHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-link="textContent:contentIcon"></span>, ctrl+2) Answer: <span data-link="textContent:contentLength"></span> characters
        </summary>
        <div class="content-body px-3 pt-1 pb-3 text-sm leading-relaxed text-[#f3f4f6]" data-link="innerHTML:renderedContent"></div>
    </details>

    <details class="tools-section mb-2 rounded-lg border border-[#1f2937] bg-[#030712]/60 w-full" data-link="open:toolsExpand, hidden:toolsHidden">
        <summary tabindex="-1" class="cursor-pointer select-none px-3 py-2 text-xs font-mono text-[#6ee7b7] list-none">
            (<span data-link="textContent:toolsIcon"></span>, ctrl+3) Tools: <span data-link="textContent:toolsCount"></span> entries
        </summary>
        <div class="tools-body px-3 pt-1 pb-3 text-xs leading-relaxed text-[#9ca3af] font-mono whitespace-pre-wrap" data-link="innerHTML:toolsRendered"></div>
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

    // `toolsRendered`, `toolsCount` and `toolsHidden` all read `this.entries`,
    // which is why none of them is named `entries`: a data-link token may not
    // target a prop key, and #initLinks throws for one that does. The arrow
    // functions read the prop at patch time instead.
    //
    // Each key here needs a matching data-link token in `html`, or #initLinks
    // throws on connect. That includes the content bindings: `renderedContent`
    // is bound as innerHTML on the content section's body, which is also what
    // `refs.contentBody` and `appendError()` resolve against.
    bindings = {
        reasonContentExpand: false,
        messageContentExpand: true,
        // Collapsed by default. The section holds raw payloads, and one turn
        // can carry every round of it — up to MAX_TOOL_ROUNDS entries — so an
        // open section would push the answer off screen.
        toolsExpand: false,
        reasoningIcon: () => this.reasonContentExpand ? '▼' : '▶',
        contentIcon: () => this.messageContentExpand ? '▼' : '▶',
        toolsIcon: () => this.toolsExpand ? '▼' : '▶',
        reasoningLength: () => this.reasoning?.length ?? 0,
        contentLength: () => this.content?.length ?? 0,
        toolsCount: () => this.entries?.length ?? 0,
        renderedContent: () => this.content ? renderMarkdown(this.content) : '',
        reasoningRendered: () => this.reasoning ?? '',
        toolsRendered: () => this.#renderEntries(),
        statsLine: () => this.#buildStatsLine(),
        reasoningHidden: () => !this.reasoning,
        contentHidden: () => !this.content,
        toolsHidden: () => !this.entries || this.entries.length === 0
    };

    toggleReasoning() { this.reasonContentExpand = !this.reasonContentExpand; }

    toggleContent() { this.messageContentExpand = !this.messageContentExpand; }

    toggleTools() { this.toolsExpand = !this.toolsExpand; }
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
        this.schedulePatch();
    }

    onContent(token) {
        if (!this.#contentStart) this.#contentStart = performance.now();
        if (this.#phase !== 'final') this.#phase = 'content';
        this.content += String(token);
        this.schedulePatch();
    }

    // The sequence arrives as a whole, once the stream ends. `content` stays a
    // pure text aggregate: it is what the file-tool parser reads, so nothing
    // call-shaped is ever merged into it, and nothing here writes back to it.
    //
    // A new array is assigned rather than pushed onto. #defineReactiveAttr's
    // setter compares with Object.is, so mutating the array in place leaves the
    // reference identical and the setter returns without ever scheduling a
    // patch — the sequence would sit in the prop and never reach the section.
    onTurnEntries(entries) {
        if (!Array.isArray(entries) || entries.length === 0) return;

        const accepted = entries.filter(
            entry => entry && (entry.kind === 'assistant' || entry.kind === 'tool')
        );
        if (accepted.length === 0) return;

        this.entries = [...this.entries, ...accepted];

        // The bubble patches itself. The 'message-updated' event used to be
        // dispatched here, but messages-box listens for it and patches
        // messages-box — a listener on this element is what renders this
        // element's links, so it does not reach them.
        this.schedulePatch();
    }

    onPerformanceTimings(t) {
        if (!this.#timingsStart) this.#timingsStart = performance.now();
        this.timings = t;
        this.#phase = 'final';
        this.schedulePatch();
    }

    // --- 5. THE TOOL SEQUENCE ---
    // The flat sequence in arrival order: assistant entries carrying their
    // calls, then the tool entries that follow them. One bubble holds every
    // round of the turn, so the count can exceed the calls of any single round.
    //
    // Collapsed per turn rather than per entry: a dozen raw results behind one
    // summary line cannot balloon the bubble, and per-entry rows would need
    // each tool_call_id matched back to the preceding assistant entry's call id
    // to be labelled, for a correlation the summary already conveys.
    //
    // A call is read in the flat shape api-client.js builds — {id, name,
    // arguments} — and not in the OpenAI wire shape. The fold flattens the SSE
    // deltas into that form, so `call.function` is always undefined here and
    // reading through it rendered every call as '(unnamed)()'. getHistory()
    // reads the flat form too; only this path was wrong, which is why the
    // conversation was correct throughout.
    //
    // `call.id` is deliberately not surfaced. It is the only key tying a call
    // to the tool entry that answers it, and this renderer's subject is the
    // per-turn sequence rather than that correlation.
    #renderEntries() {
        if (!this.entries || this.entries.length === 0) return '';

        const rows = this.entries.map((entry, index) => {
            if (entry.kind === 'tool') {
                const name = entry.name ? ` ${entry.name}` : '';
                const body = this.#preview(entry.content ?? '');
                return `${index + 1}. result${name}\n${body}`;
            }

            const calls = Array.isArray(entry.tool_calls) ? entry.tool_calls : [];
            const text = entry.content ? ` ${this.#preview(entry.content)}` : '';
            if (calls.length === 0) return `${index + 1}. assistant${text}`;

            const named = calls
                .map(call => {
                    // Empty arguments render as `name()`: the fallback is on the
                    // name only, so an omitted argument never prints as
                    // `name(undefined)`.
                    const args = call.arguments ? ` ${call.arguments}` : '';
                    return `${call.name || '(unnamed)'}(${String(args).trim()})`;
                })
                .join(', ');
            return `${index + 1}. assistant calls: ${named}${text}`;
        });

        return this.#escape(rows.join('\n\n'));
    }

    #preview(text) {
        const flat = String(text).replace(/\s+/g, ' ').trim();
        return flat.length > TOOL_RESULT_PREVIEW
            ? `${flat.slice(0, TOOL_RESULT_PREVIEW)}… (${flat.length - TOOL_RESULT_PREVIEW} more characters)`
            : flat;
    }

    // The body is rendered with innerHTML, so every payload character is
    // escaped. A tool result is whatever the server sent back; treating it as
    // markup would let a file the model read write into this bubble.
    #escape(text) {
        return String(text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    // --- 6. THE FOOTER MATH ---
    // Both lengths are read defensively. The heartbeat can tick before
    // connectedCallback has finished initializing — and if #initLinks throws for
    // any reason it never reaches #defineReactiveAttr at all, leaving every prop
    // undefined — so a missing prop must not turn the stats line into an
    // uncaught TypeError on a one-second interval.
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

        const reason_tok = Math.round((this.reasoning?.length ?? 0) / this.#charsPerToken);
        const content_tok = Math.round((this.content?.length ?? 0) / this.#charsPerToken);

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
        return '';
    }
    appendError(message) {
        this.content += `\n[Error: ${message}]`;
        if (!this.contentBody) return;
        this.contentBody.classList.remove('text-[#f3f4f6]');
        this.contentBody.classList.add('text-[#f87171]');
        this.schedulePatch();
    }

    setSelected(selected) {
        this.classList.toggle('bg-[#111827]/80', Boolean(selected));
        this.classList.toggle('shadow-[0_0_01px_#10b981]', Boolean(selected));
    }

    scrollIntoView(options = {}) { super.scrollIntoView({ behavior: 'smooth', block: 'nearest', ...options }); }
}

register('assistant-message', AssistantMessage);